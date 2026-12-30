"""SSRF-guarded local ingress smoke probe with trace, header, Prometheus, and log verification."""

from __future__ import annotations

from http import HTTPStatus
import json
from pathlib import Path
import re
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

TAG_SAFE_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,62}$")

_SENSITIVE_RESPONSE_HEADERS = frozenset(
    {
        "set-cookie",
        "set-cookie2",
        "authorization",
        "proxy-authorization",
        "www-authenticate",
        "proxy-authenticate",
        "x-api-key",
        "x-auth-token",
        "x-access-token",
        "x-csrf-token",
        "x-xsrf-token",
    }
)
_PROM_METRIC_PREFIX = "http_server_requests_seconds_count{"
_PROM_LABEL_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*"((?:[^"\\]|\\.)*)"')
_SENTINEL_URIS = frozenset({"", "UNKNOWN", "REDIRECTION", "NOT_FOUND", "/**", "root"})


def _is_sensitive_response_header(key: str) -> bool:
    lk = key.strip().lower()
    return (
        lk in _SENSITIVE_RESPONSE_HEADERS
        or "cookie" in lk
        or "secret" in lk
        or "password" in lk
        or lk.endswith("-token")
    )


def _unescape_prom_label(val: str) -> str:
    return val.replace(r"\\", "\x00").replace(r"\"", '"').replace(r"\n", "\n").replace("\x00", "\\")


def _normalize_uri_path(raw_path: str) -> str:
    parsed = urllib.parse.urlsplit(str(raw_path or "").strip())
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    return path or "/"


def _template_to_regex(template: str) -> re.Pattern[str]:
    parts: list[str] = []
    idx = 0
    length = len(template)
    while idx < length:
        ch = template[idx]
        if ch == "{":
            end = template.find("}", idx + 1)
            if end != -1:
                inner = template[idx + 1 : end]
                if inner.startswith("*"):
                    parts.append(".+")
                else:
                    parts.append("[^/]+")
                idx = end + 1
                continue
        elif ch == "*":
            if idx + 1 < length and template[idx + 1] == "*":
                parts.append(".*")
                idx += 2
                continue
            parts.append("[^/]+")
            idx += 1
            continue
        parts.append(re.escape(ch))
        idx += 1
    return re.compile("^" + "".join(parts) + "$")


def match_prometheus_uri(metric_uri: str, request_path: str) -> int:
    """Match a Prometheus `uri` label against `request_path`. Returns tier: 3=exact, 2=template, 1=prefix-stripped, 0=none."""
    m_uri = str(metric_uri or "").strip()
    if m_uri in _SENTINEL_URIS:
        return 0
    if len(m_uri) > 1 and m_uri.endswith("/"):
        m_uri = m_uri.rstrip("/")
    if m_uri in _SENTINEL_URIS:
        return 0
    req_uri = _normalize_uri_path(request_path)
    if m_uri == req_uri:
        return 3
    has_wildcard = "{" in m_uri or "*" in m_uri
    tpl_rx = _template_to_regex(m_uri) if has_wildcard else None
    if tpl_rx is not None and tpl_rx.fullmatch(req_uri):
        return 2

    if m_uri == "/" or m_uri.startswith("/actuator"):
        return 0
    segs = [s for s in req_uri.split("/") if s]
    for drop in (1, 2):
        if len(segs) <= drop:
            continue
        suffix = "/" + "/".join(segs[drop:])
        if m_uri == suffix:
            return 1
        if tpl_rx is not None and tpl_rx.fullmatch(suffix):
            return 1
    return 0


def parse_prometheus_http_samples(metrics_text: str) -> list[dict[str, Any]]:
    """Parse `http_server_requests_seconds_count{...}` lines from Prometheus text exposition."""
    entries: list[dict[str, Any]] = []
    for raw_line in str(metrics_text or "").splitlines():
        line = raw_line.strip()
        if not line.startswith(_PROM_METRIC_PREFIX):
            continue
        brace_end = line.rfind("}")
        if brace_end <= len(_PROM_METRIC_PREFIX) - 1:
            continue
        labels_raw = line[len(_PROM_METRIC_PREFIX) : brace_end]
        tail = line[brace_end + 1 :].strip()
        if not tail:
            continue
        val_tok = tail.split()[0]
        try:
            val = float(val_tok)
        except ValueError:
            continue
        labels: dict[str, str] = {}
        for lm in _PROM_LABEL_RE.finditer(labels_raw):
            labels[lm.group(1)] = _unescape_prom_label(lm.group(2))
        entries.append(
            {
                "method": str(labels.get("method") or "").upper(),
                "uri": str(labels.get("uri") or ""),
                "status": str(labels.get("status") or ""),
                "value": val,
                "raw": line,
            }
        )
    return entries


def _series_matches(
    entry: dict[str, Any],
    *,
    method_upper: str,
    path: str,
    status_str: str,
) -> int:
    if method_upper and entry.get("method") != method_upper:
        return 0
    if status_str and entry.get("status") != status_str:
        return 0
    if path:
        return match_prometheus_uri(str(entry.get("uri") or ""), path)
    return 3


def snapshot_prometheus_http_count(
    metrics_url: str,
    *,
    method: str = "",
    path: str = "",
    status: str | int | None = None,
    timeout: float = 2.0,
) -> dict[str, Any] | None:
    """Scrape a Prometheus endpoint and parse HTTP request counters; returns `None` on failure."""
    url = str(metrics_url or "").strip()
    if not url:
        return None
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None

    timeout_sec = max(0.2, min(10.0, float(timeout or 2.0)))
    req = urllib.request.Request(url, headers={"Accept": "text/plain; version=0.0.4, */*"}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            code = int(getattr(resp, "status", 200) or 200)
            if not (200 <= code < 300):
                return None
            ctype = str(resp.headers.get("Content-Type") or "").lower()
            body = resp.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
    except Exception:
        return None

    if "text/html" in ctype and "http_server_requests_seconds_count" not in body:
        return None

    entries = parse_prometheus_http_samples(body)
    m_up = str(method or "").strip().upper()
    st_str = "" if status is None else str(status).strip()
    total = 0.0
    matched_raw: list[str] = []
    for entry in entries:
        if _series_matches(entry, method_upper=m_up, path=path, status_str=st_str) > 0:
            total += float(entry["value"])
            if len(matched_raw) < 10:
                matched_raw.append(str(entry["raw"]))
    return {"url": url, "count": total, "samples": matched_raw, "entries": entries}


def compute_prometheus_http_delta(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    *,
    method: str,
    path: str,
    status: str | int | None = None,
) -> dict[str, Any]:
    """Compute HTTP counter increment between two Prometheus snapshots for a given request."""
    if before is None or after is None:
        return {"metrics_matched": None, "metrics_delta": None, "metrics_sample": []}

    m_up = str(method or "").strip().upper()
    st_str = "" if status is None else str(status).strip()

    before_map: dict[tuple[str, str, str], float] = {}
    after_map: dict[tuple[str, str, str], float] = {}
    after_raw: dict[tuple[str, str, str], list[str]] = {}
    key_tiers: dict[tuple[str, str, str], int] = {}

    for entry in before.get("entries") or []:
        tier = _series_matches(entry, method_upper=m_up, path=path, status_str=st_str)
        if tier <= 0:
            continue
        key = (str(entry["method"]), str(entry["uri"]), str(entry["status"]))
        before_map[key] = before_map.get(key, 0.0) + float(entry["value"])
        key_tiers[key] = max(key_tiers.get(key, 0), tier)

    for entry in after.get("entries") or []:
        tier = _series_matches(entry, method_upper=m_up, path=path, status_str=st_str)
        if tier <= 0:
            continue
        key = (str(entry["method"]), str(entry["uri"]), str(entry["status"]))
        after_map[key] = after_map.get(key, 0.0) + float(entry["value"])
        after_raw.setdefault(key, []).append(str(entry["raw"]))
        key_tiers[key] = max(key_tiers.get(key, 0), tier)

    if not key_tiers:
        return {"metrics_matched": False, "metrics_delta": 0, "metrics_sample": []}

    tier_positive: dict[int, list[tuple[str, str, str]]] = {}
    tier_all: dict[int, list[tuple[str, str, str]]] = {}
    for key, tier in key_tiers.items():
        tier_all.setdefault(tier, []).append(key)
        if after_map.get(key, 0.0) - before_map.get(key, 0.0) > 0:
            tier_positive.setdefault(tier, []).append(key)

    chosen_tier = max(tier_positive) if tier_positive else max(tier_all)
    chosen_keys = tier_positive.get(chosen_tier) if tier_positive else tier_all.get(chosen_tier, [])
    delta_sum = sum(max(0.0, after_map.get(k, 0.0) - before_map.get(k, 0.0)) for k in chosen_keys)
    delta_int = max(0, int(round(delta_sum)))
    samples: list[str] = []
    for k in chosen_keys:
        for line in after_raw.get(k) or []:
            if len(samples) < 10:
                samples.append(line)
    return {
        "metrics_matched": delta_int > 0,
        "metrics_delta": delta_int,
        "metrics_sample": samples,
    }


def summarize_smoke_verification(log_matched: bool, metrics_matched: bool | None) -> tuple[bool, str]:
    """Combine log and Prometheus metric outcomes into `(route_verified, verification_method)`."""
    lm = bool(log_matched)
    mm = metrics_matched is True
    if lm and mm:
        return True, "log+metrics"
    if lm:
        return True, "log"
    if mm:
        return True, "metrics"
    return False, "none"


def verify_smoke_log(
    runtime: Any,
    service: str,
    tag: str,
    trace_id: str,
    *,
    lines: int = 120,
    since: str = "2m",
    sources: list[str] | tuple[str, ...] | None = None,
    retries: int = 3,
    retry_delay: float = 0.6,
    log_dir: Path | str | None = None,
    log_files: dict[str, Path | str] | None = None,
    sleep_fn: Callable[[float], Any] = time.sleep,
) -> dict[str, Any]:
    """Verify `trace_id` appears in service logs across stdout and file sources with bounded retries."""
    clean_tid = str(trace_id or "").strip()
    if not clean_tid:
        return {
            "service": service,
            "trace_id": "",
            "matched": False,
            "sample": "",
            "source": "",
            "source_file": "",
            "attempts": 0,
        }

    candidates: list[str] = []
    if sources:
        for src in sources:
            s = str(src or "").strip()
            if s and s not in candidates:
                candidates.append(s)
    else:
        candidates.append("stdout")
        list_fn = getattr(runtime, "list_log_sources", None)
        if callable(list_fn):
            try:
                scode, spayload = list_fn(service, tag, log_dir=log_dir, log_files=log_files)
            except Exception:
                scode, spayload = 500, {}
            if scode < 400 and isinstance(spayload, dict):
                file_names = [
                    str(item.get("name") or "")
                    for item in (spayload.get("sources") or [])
                    if isinstance(item, dict) and item.get("kind") == "file" and item.get("name") != "stdout"
                ]
                if file_names:
                    candidates.append("all")
                    for fname in file_names:
                        if fname not in candidates and len(candidates) < 6:
                            candidates.append(fname)

    max_attempts = max(1, int(retries or 1))
    delay_sec = max(0.0, float(retry_delay or 0.0))
    needle = clean_tid.lower()

    for attempt in range(1, max_attempts + 1):
        for src in candidates:
            lcode, lpay = runtime.fetch_logs(
                service,
                tag,
                lines=lines,
                since=since,
                q=clean_tid,
                source=src,
                log_dir=log_dir,
                log_files=log_files,
            )
            if lcode >= 400 or not isinstance(lpay, dict):
                continue
            text = str(lpay.get("logs") or "")
            if text and needle in text.lower():
                return {
                    "service": service,
                    "trace_id": clean_tid,
                    "matched": True,
                    "sample": text[:500],
                    "source": str(lpay.get("source") or src),
                    "source_file": str(lpay.get("source_file") or ""),
                    "attempts": attempt,
                }
        if attempt < max_attempts and delay_sec > 0:
            sleep_fn(delay_sec)

    return {
        "service": service,
        "trace_id": clean_tid,
        "matched": False,
        "sample": "",
        "source": "",
        "source_file": "",
        "attempts": max_attempts,
    }


def run_smoke_probe(
    *,
    ingress_base: str,
    base_domain: str,
    tag: str,
    path: str,
    lane_header: str = "X-Lane-Tag",
    method: str = "GET",
    req_headers: dict[str, str] | None = None,
    req_body: Any = None,
    timeout: float = 15.0,
    metrics_url: str = "",
    metrics_timeout: float = 2.0,
) -> tuple[int, dict[str, Any]]:
    """Send a smoke HTTP request strictly to `ingress_base` with controlled Host, lane headers, and optional Prometheus delta."""
    clean_tag = str(tag or "").strip()
    if not clean_tag or not TAG_SAFE_RE.fullmatch(clean_tag):
        return int(HTTPStatus.BAD_REQUEST), {"error": f"invalid tag: {clean_tag}"}

    clean_path = str(path or "").strip()
    if (
        not clean_path.startswith("/")
        or clean_path.startswith("//")
        or len(clean_path) > 1024
        or "://" in clean_path
        or any(ch.isspace() for ch in clean_path)
    ):
        return int(HTTPStatus.BAD_REQUEST), {
            "error": "path must start with single '/', without scheme, '//', or whitespace"
        }

    parsed = urllib.parse.urlsplit(clean_path)
    if parsed.scheme or parsed.netloc or ".." in parsed.path.split("/"):
        return int(HTTPStatus.BAD_REQUEST), {"error": "path cannot target external host or contain '..'"}

    m = str(method or "GET").strip().upper()
    if m not in {"GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS"}:
        return int(HTTPStatus.BAD_REQUEST), {"error": f"unsupported HTTP method: {m}"}

    target_host = f"{clean_tag}.{base_domain.strip().lower().lstrip('.')}"
    base = str(ingress_base or "http://127.0.0.1:80").rstrip("/")
    req_url = f"{base}{clean_path}"

    headers: dict[str, str] = {
        "Host": target_host,
        lane_header: clean_tag,
        "Accept": "application/json, text/plain, */*",
    }
    forbidden = {
        "host",
        "connection",
        "content-length",
        "x-forwarded-for",
        "x-real-ip",
        lane_header.lower(),
    }
    if isinstance(req_headers, dict):
        for rk, rv in req_headers.items():
            k = str(rk or "").strip()
            if not k or k.lower() in forbidden or "\r" in k or "\n" in k:
                continue
            headers[k] = str(rv or "").replace("\r", "").replace("\n", "")

    data_bytes: bytes | None = None
    if req_body is not None and m in {"POST", "PUT", "DELETE"}:
        data_bytes = (
            req_body.encode("utf-8")
            if isinstance(req_body, str)
            else json.dumps(req_body, ensure_ascii=False).encode("utf-8")
        )
        if "content-type" not in {k.lower() for k in headers}:
            headers["Content-Type"] = "application/json; charset=utf-8"

    before_snap: dict[str, Any] | None = None
    if metrics_url:
        before_snap = snapshot_prometheus_http_count(metrics_url, timeout=metrics_timeout)

    timeout_sec = max(1.0, min(30.0, float(timeout or 15.0)))
    req = urllib.request.Request(req_url, data=data_bytes, method=m, headers=headers)
    t0 = time.monotonic()
    http_status = 0
    resp_headers: dict[str, str] = {}
    body_bytes = b""
    req_error = ""

    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            http_status = int(getattr(resp, "status", 200) or 200)
            resp_headers = {k: v for k, v in resp.headers.items()}
            body_bytes = resp.read(16384)
    except urllib.error.HTTPError as exc:
        http_status = int(exc.code)
        resp_headers = {k: v for k, v in exc.headers.items()} if exc.headers else {}
        body_bytes = exc.read(16384) if exc.fp else b""
    except Exception as exc:
        req_error = str(exc)[:300]

    latency_ms = max(1, round((time.monotonic() - t0) * 1000))
    body_text = body_bytes.decode("utf-8", errors="replace") if body_bytes else ""
    hdr_lower = {k.lower(): v for k, v in resp_headers.items()}
    safe_response_headers = {
        k: v for k, v in hdr_lower.items() if not _is_sensitive_response_header(k)
    }
    trace_id = hdr_lower.get("x-trace-id") or hdr_lower.get("trace-id") or hdr_lower.get("x-b3-traceid") or ""
    if not trace_id and body_text.lstrip().startswith("{"):
        try:
            parsed_json = json.loads(body_text)
            if isinstance(parsed_json, dict):
                trace_id = str(parsed_json.get("traceId") or parsed_json.get("requestId") or "")
        except ValueError:
            pass

    if metrics_url and not req_error and before_snap is not None:
        after_snap = snapshot_prometheus_http_count(metrics_url, timeout=metrics_timeout)
        metrics_info = compute_prometheus_http_delta(
            before_snap,
            after_snap,
            method=m,
            path=clean_path,
            status=http_status,
        )
    else:
        metrics_info = {"metrics_matched": None, "metrics_delta": None, "metrics_sample": []}

    code = HTTPStatus.OK if not req_error else HTTPStatus.BAD_GATEWAY
    return int(code), {
        "ok": bool(not req_error and 200 <= http_status < 500),
        "tag": clean_tag,
        "host": target_host,
        "lane_header": lane_header,
        "url": f"https://{target_host}{clean_path}",
        "method": m,
        "path": clean_path,
        "http_status": http_status,
        "latency_ms": latency_ms,
        "content_type": hdr_lower.get("content-type", ""),
        "response_headers": safe_response_headers,
        "trace_id": trace_id,
        "body_preview": body_text[:2048],
        "body_truncated": len(body_text) > 2048,
        "metrics_matched": metrics_info["metrics_matched"],
        "metrics_delta": metrics_info["metrics_delta"],
        "metrics_sample": metrics_info["metrics_sample"],
        "error": req_error,
    }
