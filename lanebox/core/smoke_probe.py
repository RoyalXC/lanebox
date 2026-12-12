"""SSRF-guarded local ingress smoke probe with trace extraction."""

from __future__ import annotations

from http import HTTPStatus
import json
import re
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

TAG_SAFE_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,62}$")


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
) -> tuple[int, dict[str, Any]]:
    """Send a smoke HTTP request strictly to `ingress_base` with controlled Host and lane headers."""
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
    trace_id = hdr_lower.get("x-trace-id") or hdr_lower.get("trace-id") or hdr_lower.get("x-b3-traceid") or ""
    if not trace_id and body_text.lstrip().startswith("{"):
        try:
            parsed_json = json.loads(body_text)
            if isinstance(parsed_json, dict):
                trace_id = str(parsed_json.get("traceId") or parsed_json.get("requestId") or "")
        except ValueError:
            pass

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
        "trace_id": trace_id,
        "body_preview": body_text[:2048],
        "body_truncated": len(body_text) > 2048,
        "error": req_error,
    }
