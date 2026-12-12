"""Pure-stdlib XXL-JOB executor protocol client and JVM `.class` @XxlJob bytecode scanner."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import re
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib

XXL_SYNTHETIC_LOG_ID_BASE = 8_000_000_000_000_000
XXL_JOB_ID_BASE = 900_000_000
XXL_BLOCK_STRATEGIES = ("SERIAL_EXECUTION", "DISCARD_LATER", "COVER_EARLY")
HANDLER_NAME_RE = re.compile(r"^[A-Za-z0-9_.:/\-]{1,128}$")

_HANDLE_RESULT_RE = re.compile(r"result:\s*handleCode=(\d+),\s*handleMsg=(.*)$")
_SIMPLE_EVAL_TAGS = frozenset({"B", "C", "D", "F", "I", "J", "S", "Z", "s"})


def handler_to_job_id(handler: str) -> int:
    """Deterministically map a handler name to a positive 32-bit jobId."""
    clean = str(handler or "").strip()
    crc = zlib.crc32(clean.encode("utf-8")) & 0xFFFFFFFF
    return XXL_JOB_ID_BASE + (crc % 1_000_000_000)


def make_synthetic_log_id(run_id: int, now_sec: int | None = None) -> int:
    """Create a high-range synthetic logId for local proxy interception."""
    sec = int(time.time()) if now_sec is None else int(now_sec)
    return XXL_SYNTHETIC_LOG_ID_BASE + (sec % 10_000_000) * 100_000 + (int(run_id) % 100_000)


def is_synthetic_log_id(log_id: int | str | None) -> bool:
    try:
        return int(log_id or 0) >= XXL_SYNTHETIC_LOG_ID_BASE
    except (TypeError, ValueError):
        return False


def sanitize_xxl_error(message: str, access_token: str = "") -> str:
    txt = str(message or "").strip()
    if access_token and access_token in txt:
        txt = txt.replace(access_token, "***")
    return txt[:300]


def _decode_mutf8(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")


def _skip_attributes(data: bytes, pos: int, count: int) -> int:
    total = len(data)
    for _ in range(count):
        if pos + 6 > total:
            raise ValueError("truncated attribute header")
        attr_len = struct.unpack_from(">I", data, pos + 2)[0]
        pos += 6 + attr_len
        if pos > total:
            raise ValueError("truncated attribute body")
    return pos


def _parse_element_value(data: bytes, pos: int, cp: dict[int, object]) -> tuple[object, int]:
    if pos >= len(data):
        raise ValueError("truncated element_value")
    tag = chr(data[pos])
    pos += 1
    if tag in _SIMPLE_EVAL_TAGS:
        idx = struct.unpack_from(">H", data, pos)[0]
        pos += 2
        if tag == "s":
            val = cp.get(idx)
            return (val if isinstance(val, str) else None), pos
        return None, pos
    if tag == "e":
        return None, pos + 4
    if tag == "c":
        return None, pos + 2
    if tag == "@":
        _, _, pos = _parse_annotation(data, pos, cp)
        return None, pos
    if tag == "[":
        num_vals = struct.unpack_from(">H", data, pos)[0]
        pos += 2
        for _ in range(num_vals):
            _, pos = _parse_element_value(data, pos, cp)
        return None, pos
    raise ValueError(f"unsupported element_value tag: {tag!r}")


def _parse_annotation(data: bytes, pos: int, cp: dict[int, object]) -> tuple[str, dict[str, str], int]:
    type_idx, num_pairs = struct.unpack_from(">HH", data, pos)
    pos += 4
    type_desc = str(cp.get(type_idx) or "")
    vals: dict[str, str] = {}
    for _ in range(num_pairs):
        name_idx = struct.unpack_from(">H", data, pos)[0]
        pos += 2
        val, pos = _parse_element_value(data, pos, cp)
        key = str(cp.get(name_idx) or "")
        if key and isinstance(val, str):
            vals[key] = val
    return type_desc, vals, pos


def _is_xxl_job_annotation(type_desc: str) -> bool:
    return type_desc == "Lcom/xxl/job/core/handler/annotation/XxlJob;" or type_desc.endswith("/XxlJob;")


def parse_xxl_jobs_from_class_bytes(data: bytes) -> list[dict[str, str]]:
    """Extract `@XxlJob` annotated methods from raw JVM `.class` bytes."""
    if len(data) < 12 or data[:4] != b"\xca\xfe\xba\xbe":
        return []
    if b"XxlJob;" not in data:
        return []

    total = len(data)
    cp_count = struct.unpack_from(">H", data, 8)[0]
    pos = 10
    cp: dict[int, object] = {}
    idx = 1
    while idx < cp_count:
        if pos >= total:
            return []
        tag = data[pos]
        pos += 1
        if tag == 1:  # Utf8
            slen = struct.unpack_from(">H", data, pos)[0]
            pos += 2
            cp[idx] = _decode_mutf8(data[pos : pos + slen])
            pos += slen
        elif tag in (3, 4):  # Integer / Float
            pos += 4
        elif tag in (5, 6):  # Long / Double (consumes 2 CP slots)
            pos += 8
            idx += 1
        elif tag == 7:  # Class
            cp[idx] = ("class", struct.unpack_from(">H", data, pos)[0])
            pos += 2
        elif tag in (8, 16, 19, 20):
            pos += 2
        elif tag in (9, 10, 11, 12, 17, 18):
            pos += 4
        elif tag == 15:
            pos += 3
        else:
            return []
        idx += 1

    try:
        _, this_class_idx, _, interfaces_count = struct.unpack_from(">HHHH", data, pos)
        pos += 8 + interfaces_count * 2
        class_desc_slot = cp.get(this_class_idx)
        class_name = ""
        if isinstance(class_desc_slot, tuple) and class_desc_slot[0] == "class":
            class_name = str(cp.get(class_desc_slot[1]) or "").replace("/", ".")

        fields_count = struct.unpack_from(">H", data, pos)[0]
        pos += 2
        for _ in range(fields_count):
            attr_cnt = struct.unpack_from(">H", data, pos + 6)[0]
            pos = _skip_attributes(data, pos + 8, attr_cnt)

        methods_count = struct.unpack_from(">H", data, pos)[0]
        pos += 2
        results: list[dict[str, str]] = []
        for _ in range(methods_count):
            _, name_idx, _, attr_cnt = struct.unpack_from(">HHHH", data, pos)
            pos += 8
            method_name = str(cp.get(name_idx) or "")
            for _ in range(attr_cnt):
                attr_name_idx, attr_len = struct.unpack_from(">HI", data, pos)
                attr_start = pos + 6
                attr_name = str(cp.get(attr_name_idx) or "")
                if attr_name == "RuntimeVisibleAnnotations" and attr_len >= 2:
                    n_ann = struct.unpack_from(">H", data, attr_start)[0]
                    apos = attr_start + 2
                    for _a in range(n_ann):
                        tdesc, vals, apos = _parse_annotation(data, apos, cp)
                        if _is_xxl_job_annotation(tdesc):
                            handler = (vals.get("value") or method_name).strip()
                            if handler:
                                results.append(
                                    {
                                        "handler": handler,
                                        "class_name": class_name,
                                        "simple_class": class_name.split(".")[-1] if class_name else "",
                                        "method": method_name,
                                        "init": vals.get("init", ""),
                                        "destroy": vals.get("destroy", ""),
                                    }
                                )
                pos = attr_start + attr_len
        return results
    except Exception:
        return []


_SKIP_LIB_JAR_PREFIXES = (
    "spring-",
    "tomcat-",
    "netty-",
    "jackson-",
    "jakarta.",
    "javax.",
    "commons-",
    "slf4j-",
    "logback-",
    "log4j-",
    "guava-",
    "mybatis-",
    "nacos-",
    "dubbo-",
    "rocketmq-",
    "xxl-job-",
    "mysql-",
    "lettuce-",
    "redisson-",
    "poi-",
    "hutool-",
    "fastjson",
    "protobuf-",
    "grpc-",
    "aws-",
    "aliyun-",
    "kotlin-",
    "reactor-",
    "micrometer-",
    "junit-",
    "mockito-",
    "byte-buddy-",
    "asm-",
    "bcprov-",
    "okhttp",
    "okio",
    "hibernate-",
    "caffeine-",
    "snakeyaml-",
    "swagger-",
    "springdoc-",
    "sentinel-",
    "seata-",
    "antlr",
    "javassist",
    "cglib",
    "lombok",
    "lucene-",
    "elasticsearch-",
)


def _should_skip_lib_jar(name: str) -> bool:
    base = Path(name).name.lower()
    return any(base.startswith(pfx) for pfx in _SKIP_LIB_JAR_PREFIXES)


def _scan_nested_jar_bytes(jar_bytes: bytes, add_fn: Any) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(jar_bytes), "r") as sub_zf:
            for sub_name in sub_zf.namelist():
                if sub_name.endswith(".class"):
                    raw = sub_zf.read(sub_name)
                    if b"XxlJob" in raw:
                        add_fn(parse_xxl_jobs_from_class_bytes(raw))
    except (OSError, zipfile.BadZipFile):
        return


def scan_artifact_xxl_handlers(artifact_path: Path) -> list[dict[str, str]]:
    """Scan a compiled classes directory, unpacked Spring Boot dir, or fat/library JAR for `@XxlJob` handlers."""
    handlers: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()

    def _add(found: list[dict[str, str]]) -> None:
        for item in found:
            key = (item["handler"], item["class_name"], item["method"])
            if key not in seen:
                seen.add(key)
                handlers.append(item)

    if artifact_path.is_dir():
        for cls_file in artifact_path.rglob("*.class"):
            try:
                raw = cls_file.read_bytes()
                if b"XxlJob" in raw:
                    _add(parse_xxl_jobs_from_class_bytes(raw))
            except OSError:
                continue
        lib_dir = artifact_path / "BOOT-INF" / "lib"
        if lib_dir.is_dir():
            for lib_jar in lib_dir.glob("*.jar"):
                if _should_skip_lib_jar(lib_jar.name):
                    continue
                try:
                    _scan_nested_jar_bytes(lib_jar.read_bytes(), _add)
                except OSError:
                    continue
    elif artifact_path.is_file() and artifact_path.suffix == ".jar":
        try:
            with zipfile.ZipFile(artifact_path, "r") as zf:
                for name in zf.namelist():
                    if name.endswith(".class"):
                        raw = zf.read(name)
                        if b"XxlJob" in raw:
                            _add(parse_xxl_jobs_from_class_bytes(raw))
                    elif name.startswith("BOOT-INF/lib/") and name.endswith(".jar"):
                        if _should_skip_lib_jar(name):
                            continue
                        _scan_nested_jar_bytes(zf.read(name), _add)
        except (OSError, zipfile.BadZipFile):
            pass

    handlers.sort(key=lambda x: (x["handler"], x["class_name"], x["method"]))
    return handlers


def xxl_http_post(host: str, port: int, action: str, payload: dict, *, access_token: str = "", timeout: float = 5.0) -> tuple[int, dict]:
    url = f"http://{host}:{int(port)}/{action.lstrip('/')}"
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if access_token:
        headers["XXL-JOB-ACCESS-TOKEN"] = access_token
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(65536).decode("utf-8", errors="replace")
            return int(resp.status), json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read(8192).decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {"code": exc.code, "msg": raw[:200]}
        return int(exc.code), parsed
    except Exception as exc:
        return 0, {"code": 500, "msg": str(exc)[:200]}


def probe_executor_beat(host: str, port: int, *, access_token: str = "", timeout: float = 2.0) -> bool:
    code, body = xxl_http_post(host, port, "beat", {}, access_token=access_token, timeout=timeout)
    return code == 200 and isinstance(body, dict) and int(body.get("code") or 0) == 200


def trigger_executor_run(
    host: str,
    port: int,
    *,
    job_id: int,
    handler: str,
    params: str = "",
    block_strategy: str = "SERIAL_EXECUTION",
    timeout_sec: int = 0,
    log_id: int = 1,
    log_date_time: int | None = None,
    broadcast_index: int = 0,
    broadcast_total: int = 1,
    access_token: str = "",
    http_timeout: float = 6.0,
) -> tuple[int, dict]:
    ts_ms = int(time.time() * 1000) if log_date_time is None else int(log_date_time)
    payload = {
        "jobId": int(job_id),
        "executorHandler": str(handler),
        "executorParams": str(params or ""),
        "executorBlockStrategy": str(block_strategy or "SERIAL_EXECUTION"),
        "executorTimeout": max(0, int(timeout_sec or 0)),
        "logId": int(log_id),
        "logDateTime": ts_ms,
        "glueType": "BEAN",
        "glueSource": "",
        "glueUpdatetime": ts_ms,
        "broadcastIndex": max(0, int(broadcast_index or 0)),
        "broadcastTotal": max(1, int(broadcast_total or 1)),
    }
    return xxl_http_post(host, port, "run", payload, access_token=access_token, timeout=http_timeout)


def fetch_executor_log(
    host: str,
    port: int,
    *,
    log_id: int,
    log_date_time: int,
    from_line_num: int = 1,
    access_token: str = "",
    http_timeout: float = 4.0,
) -> tuple[int, dict]:
    payload = {
        "logDateTim": int(log_date_time),  # matches upstream xxl-job-core LogParam field name
        "logId": int(log_id),
        "fromLineNum": max(1, int(from_line_num or 1)),
    }
    return xxl_http_post(host, port, "log", payload, access_token=access_token, timeout=http_timeout)


def probe_executor_idle(host: str, port: int, *, job_id: int, access_token: str = "", http_timeout: float = 3.0) -> tuple[int, dict]:
    return xxl_http_post(host, port, "idleBeat", {"jobId": int(job_id)}, access_token=access_token, timeout=http_timeout)


def kill_executor_job(host: str, port: int, *, job_id: int, access_token: str = "", http_timeout: float = 5.0) -> tuple[int, dict]:
    return xxl_http_post(host, port, "kill", {"jobId": int(job_id)}, access_token=access_token, timeout=http_timeout)


def parse_xxl_log_outcome(log_content: str) -> tuple[str | None, int | None, str]:
    """Infer final status, handleCode, and handleMsg from xxl-job-core execution log tail."""
    lines = (log_content or "").splitlines()
    fallback: tuple[str, int, str] | None = None
    for raw_line in reversed(lines):
        line = raw_line.strip()
        if not line:
            continue
        m = _HANDLE_RESULT_RE.search(line)
        if m:
            code = int(m.group(1))
            msg = m.group(2).strip()
            if msg.lower() == "null":
                msg = ""
            if code == 200:
                return "succeeded", 200, msg
            if code == 502:
                return "timeout", 502, msg
            return "failed", code, msg
        if "xxl-job job handle fail:" in line or "JobThread Exception:" in line:
            return "failed", 500, line[-300:]
        if "xxl-job job execute timeout" in line and fallback is None:
            fallback = ("timeout", 502, "execution timeout")
        elif "xxl-job job execute end(finish)" in line and fallback is None:
            fallback = ("succeeded", 200, "")
    if fallback is not None:
        return fallback
    return None, None, ""


def find_listening_tcp_ports_for_pid(pid: int) -> list[int]:
    """Resolve listening TCP ports owned by `pid` (and child tasks) on Linux via `/proc`."""
    if pid <= 0 or not Path(f"/proc/{pid}").exists():
        return []
    inodes: set[str] = set()
    queue = [int(pid)]
    visited: set[int] = set()
    while queue:
        cur = queue.pop(0)
        if cur in visited or cur <= 0:
            continue
        visited.add(cur)
        fd_dir = Path(f"/proc/{cur}/fd")
        try:
            for fd_entry in fd_dir.iterdir():
                try:
                    target = os.readlink(fd_entry)
                except OSError:
                    continue
                if target.startswith("socket:[") and target.endswith("]"):
                    inodes.add(target[8:-1])
        except OSError:
            pass
        task_dir = Path(f"/proc/{cur}/task")
        try:
            for t_entry in task_dir.iterdir():
                children_file = t_entry / "children"
                try:
                    for raw_cid in children_file.read_text(encoding="utf-8", errors="ignore").split():
                        if raw_cid.isdigit():
                            queue.append(int(raw_cid))
                except OSError:
                    continue
        except OSError:
            pass
    if not inodes:
        return []
    ports: set[int] = set()
    for tcp_file in (Path("/proc/net/tcp"), Path("/proc/net/tcp6")):
        try:
            lines = tcp_file.read_text(encoding="utf-8", errors="ignore").splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            cols = line.split()
            if len(cols) < 10:
                continue
            local_addr = cols[1]
            state = cols[3].upper()
            inode = cols[9]
            if state != "0A" or inode not in inodes or ":" not in local_addr:
                continue
            try:
                pnum = int(local_addr.rsplit(":", 1)[1], 16)
                if 1 <= pnum <= 65535:
                    ports.add(pnum)
            except ValueError:
                continue
    return sorted(ports)
