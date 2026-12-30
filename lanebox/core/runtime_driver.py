"""Node-pool container runtime driver (`sleep`, `wake`, `logs`, `logs-summary`)."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
import json
from pathlib import Path
import queue
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Iterator
import urllib.error
import urllib.request

from ..config import ClusterNodeConfig, JVM_MEM_RE, LaneBoxConfig, SERVICE_NAME_RE
from ..store.instances_repo import InstancesRepo
from ..store.sqlite_store import SQLiteStore
from .smoke_probe import TAG_SAFE_RE

_SECRET_MASK_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.I), r"\1***"),
    (re.compile(r"((?:password|passwd|secret|access_token|token|apikey)\s*[=:]\s*)[^\s,;'\"]+", re.I), r"\1***"),
]
_ERROR_RE = re.compile(r"\bERROR\b|\bException\b|\bFatal\b|Caused by:", re.I)
_WARN_RE = re.compile(r"\bWARN\b", re.I)
_INFO_RE = re.compile(r"\bINFO\b", re.I)
_DEBUG_RE = re.compile(r"\bDEBUG\b", re.I)
_CONTAINER_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
_LOG_SOURCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_DURATION_PART_RE = re.compile(r"(\d+)([smhd])", re.I)
_FULL_DURATION_RE = re.compile(r"^(?:\d+[smhd])+$", re.I)
_EPOCH_RE = re.compile(r"^\d{9,13}(?:\.\d+)?$")
_LINE_TS_RE = re.compile(r"^\s*\[?(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d{1,9})?(?:Z|[+-]\d{2}:?\d{2})?)\]?")
_TZ_SUFFIX_RE = re.compile(r"(?:Z|[+-]\d{2}:?\d{2})$", re.I)
_MIN_MAX_BYTES = 1024
_MAX_MAX_BYTES = 1048576
_DEFAULT_MAX_BYTES = 65536
_FILTER_SCAN_MAX_LINES = 20000
_FILE_FILTER_READ_BYTES = 16 * 1024 * 1024
_MAIN_LOG_CANDIDATES = ("all.log", "application.log", "app.log", "spring.log", "service.log", "main.log", "info.log")
_DEFAULT_LOG_MOUNT_TARGETS = ("/app/logs", "/var/log/app", "/logs")


class LogStreamError(ValueError):
    """Structured error raised before log streaming starts (maps cleanly to HTTP status)."""

    def __init__(self, status_code: int, error: str) -> None:
        super().__init__(error)
        self.status_code = int(status_code)
        self.error = str(error)


def _local_tz() -> Any:
    return datetime.now().astimezone().tzinfo or timezone.utc


def _normalize_iso_timestamp(raw: str) -> str:
    s = str(raw or "").strip()
    s = re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{1,9})", r"\1.\2", s)
    s = re.sub(r"(\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?)\s+(\d{2}:\d{2})$", r"\1+\2", s)
    s = re.sub(r"\.(\d{1,9})", lambda m: "." + (m.group(1) + "000000")[:6], s)
    if s.endswith(("z", "Z")):
        s = s[:-1] + "+00:00"
    else:
        s = re.sub(r"([+-])(\d{2})(\d{2})$", r"\1\2:\3", s)
    return s


def parse_time_spec(raw: str, *, now: datetime | None = None) -> tuple[datetime, str]:
    """Parse a duration (e.g. `5m`, `1d`), epoch seconds, or ISO-8601 timestamp into `(utc_dt, docker_arg)`."""
    s = str(raw or "").strip()
    if not s or s.startswith("-") or any(ord(ch) < 32 for ch in s):
        raise ValueError(f"invalid timestamp or duration: {raw!r}")

    if _FULL_DURATION_RE.fullmatch(s):
        total_sec = 0
        hours = 0
        minutes = 0
        seconds = 0
        for num_str, unit in _DURATION_PART_RE.findall(s):
            val = int(num_str)
            u = unit.lower()
            if u == "d":
                hours += val * 24
                total_sec += val * 86400
            elif u == "h":
                hours += val
                total_sec += val * 3600
            elif u == "m":
                minutes += val
                total_sec += val * 60
            elif u == "s":
                seconds += val
                total_sec += val
        if total_sec <= 0:
            raise ValueError(f"invalid timestamp or duration: {raw!r}")
        ref = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
        parts: list[str] = []
        if hours:
            parts.append(f"{hours}h")
        if minutes:
            parts.append(f"{minutes}m")
        if seconds:
            parts.append(f"{seconds}s")
        return ref - timedelta(seconds=total_sec), "".join(parts)

    if _EPOCH_RE.fullmatch(s):
        try:
            dt = datetime.fromtimestamp(float(s), tz=timezone.utc)
        except (OSError, OverflowError, ValueError) as exc:
            raise ValueError(f"invalid timestamp or duration: {raw!r}") from exc
        return dt, s

    norm = _normalize_iso_timestamp(s)
    has_tz = bool(_TZ_SUFFIX_RE.search(re.sub(r"(\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?)\s+(\d{2}:\d{2})$", r"\1+\2", s)))
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError as exc:
        raise ValueError(f"invalid timestamp or duration: {raw!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_local_tz())
    utc_dt = dt.astimezone(timezone.utc)
    if has_tz:
        docker_arg = dt.isoformat().replace("+00:00", "Z") if s.upper().endswith("Z") else dt.isoformat()
    else:
        docker_arg = dt.isoformat()
    return utc_dt, docker_arg


def extract_line_timestamp(line: str) -> datetime | None:
    """Extract a leading ISO-8601 or `YYYY-MM-DD HH:MM:SS[.SSS]` timestamp normalized to UTC."""
    m = _LINE_TS_RE.match(line or "")
    if not m:
        return None
    norm = _normalize_iso_timestamp(m.group(1))
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_local_tz())
    return dt.astimezone(timezone.utc)


def _terminate_and_reap(proc: Any) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2.0)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        else:
            try:
                proc.wait(timeout=1.0)
            except (OSError, subprocess.TimeoutExpired):
                pass
    except Exception:
        pass


def _read_file_tail_lines(path: Path, *, max_lines: int, max_read_bytes: int) -> list[str]:
    size = path.stat().st_size
    start = max(0, size - max(1024, int(max_read_bytes)))
    with path.open("rb") as fh:
        if start > 0:
            fh.seek(start)
        data = fh.read()
    if start > 0:
        nl = data.find(b"\n")
        if nl >= 0:
            data = data[nl + 1 :]
    all_lines = data.decode("utf-8", errors="replace").splitlines()
    return all_lines[-max(1, int(max_lines)) :]


def _filter_lines_by_time(
    lines: list[str],
    path: Path | None,
    since_dt: datetime | None,
    until_dt: datetime | None,
) -> list[str]:
    if since_dt is None and until_dt is None:
        return list(lines)
    parsed_ts = [extract_line_timestamp(ln) for ln in lines]
    if not any(ts is not None for ts in parsed_ts):
        if path is not None:
            try:
                mtime_dt = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
                if since_dt is not None and mtime_dt < since_dt:
                    return []
            except OSError:
                pass
        return list(lines)

    out: list[str] = []
    last_in_win = False
    for ln, ts in zip(lines, parsed_ts):
        if ts is not None:
            in_win = (since_dt is None or ts >= since_dt) and (until_dt is None or ts <= until_dt)
            last_in_win = in_win
            if in_win:
                out.append(ln)
        elif last_in_win:
            out.append(ln)
    return out


def _compile_filter(level: str, q: str, regex: bool) -> tuple[str, re.Pattern[str] | None, str]:
    lvl = str(level or "").strip().upper()
    raw_q = str(q or "")
    if regex and raw_q:
        try:
            return lvl, re.compile(raw_q, re.IGNORECASE), ""
        except re.error as exc:
            raise LogStreamError(int(HTTPStatus.BAD_REQUEST), f"invalid regex: {exc}") from exc
    return lvl, None, raw_q.strip().lower()


def _line_matches_filter(
    line: str,
    *,
    lvl: str,
    compiled_rx: re.Pattern[str] | None,
    kw_lower: str,
) -> bool:
    if lvl == "ERROR" and not _ERROR_RE.search(line):
        return False
    if lvl == "WARN" and not (_WARN_RE.search(line) or _ERROR_RE.search(line)):
        return False
    if lvl == "INFO" and not _INFO_RE.search(line):
        return False
    if lvl == "DEBUG" and not _DEBUG_RE.search(line):
        return False
    if compiled_rx is not None and not compiled_rx.search(line):
        return False
    if kw_lower and kw_lower not in line.lower():
        return False
    return True


def _apply_filter_and_context(
    raw: list[str],
    *,
    lvl: str,
    compiled_rx: re.Pattern[str] | None,
    kw_lower: str,
    context_n: int,
) -> list[str]:
    if not lvl and compiled_rx is None and not kw_lower:
        return list(raw)
    matched_idxs = [
        idx
        for idx, ln in enumerate(raw)
        if _line_matches_filter(ln, lvl=lvl, compiled_rx=compiled_rx, kw_lower=kw_lower)
    ]
    if not matched_idxs:
        return []
    if context_n <= 0:
        return [raw[i] for i in matched_idxs]
    last_idx = len(raw) - 1
    merged: list[list[int]] = []
    for idx in matched_idxs:
        lo = max(0, idx - context_n)
        hi = min(last_idx, idx + context_n)
        if merged and lo <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    out: list[str] = []
    for lo, hi in merged:
        out.extend(raw[lo : hi + 1])
    return out


def _combine_process_output(stdout: str | None, stderr: str | None) -> list[str]:
    out = stdout or ""
    err = stderr or ""
    if out and err:
        sep = "" if out.endswith(("\n", "\r")) else "\n"
        return (out + sep + err).splitlines()
    return (out or err).splitlines()


def _file_entry_info(name: str, path: Path) -> dict[str, Any]:
    st = path.stat()
    updated = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(timespec="seconds")
    return {
        "name": name,
        "filename": path.name,
        "kind": "file",
        "path": str(path),
        "size_bytes": int(st.st_size),
        "updated_at": updated,
    }


def mask_secrets(text: str) -> str:
    """Redact common bearer tokens and credential pairs from log output."""
    out = str(text or "")
    for rx, repl in _SECRET_MASK_PATTERNS:
        out = rx.sub(repl, out)
    return out


class DockerRuntimeDriver:
    """Executes container actions locally (`docker`) or over SSH on configured worker nodes."""

    def __init__(
        self,
        cfg: LaneBoxConfig,
        instances: InstancesRepo,
        store: SQLiteStore,
        *,
        container_prefix: str | None = None,
        container_hooks: list[Any] | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        popen_runner: Callable[..., Any] = subprocess.Popen,
    ) -> None:
        self.cfg = cfg
        self.instances = instances
        self.store = store
        self.container_prefix = str(container_prefix or cfg.cluster.container_prefix or "lanebox").strip() or "lanebox"
        self.container_hooks = list(container_hooks or [])
        self._runner = runner
        self._popen_runner = popen_runner

    def container_name(self, service: str, tag: str) -> str:
        return f"{self.container_prefix}-{service}-{tag}"

    def resolve_container_name(self, service: str, tag: str, meta: Any = None) -> str:
        if isinstance(meta, dict):
            custom = str(meta.get("container_name") or "").strip()
            if custom and _CONTAINER_NAME_RE.fullmatch(custom):
                return custom
        return self.container_name(service, tag)

    def _find_node(self, node_id: str) -> ClusterNodeConfig | None:
        for node in self.cfg.cluster.nodes:
            if node.id == node_id:
                return node
        return self.cfg.cluster.nodes[0] if self.cfg.cluster.nodes else ClusterNodeConfig(id="node-1")

    def run_on_node(self, node: ClusterNodeConfig, cmd: list[str], *, timeout: int = 30) -> subprocess.CompletedProcess[str]:
        if node.mode == "ssh" and node.ip and node.ip not in ("127.0.0.1", "localhost"):
            full_cmd = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", node.ip, *cmd]
        else:
            full_cmd = cmd
        return self._runner(full_cmd, capture_output=True, text=True, timeout=timeout, check=False)

    def _validate_target(self, service: str, tag: str) -> tuple[int, dict[str, Any]] | None:
        if not SERVICE_NAME_RE.fullmatch(service) or (self.cfg.backend_services and service not in self.cfg.backend_services):
            return int(HTTPStatus.BAD_REQUEST), {"error": f"unknown or invalid service: {service}"}
        if not TAG_SAFE_RE.fullmatch(tag) or tag == "baseline":
            return int(HTTPStatus.BAD_REQUEST), {"error": f"invalid or protected tag: {tag}"}
        return None

    def sleep_service(self, service: str, tag: str, *, operator: str = "unknown") -> tuple[int, dict[str, Any]]:
        err = self._validate_target(service, tag)
        if err:
            return err
        inst = self.instances.read()
        meta = (inst.get("backend") or {}).get(f"{service}:{tag}")
        if not isinstance(meta, dict):
            return int(HTTPStatus.NOT_FOUND), {"error": f"instance not found: {service}:{tag}"}
        node = self._find_node(str(meta.get("node_id") or meta.get("node") or "node-1"))
        assert node is not None
        cname = self.resolve_container_name(service, tag, meta)
        self.run_on_node(node, ["docker", "update", "--restart=no", cname], timeout=10)
        proc = self.run_on_node(node, ["docker", "stop", "-t", "10", cname], timeout=25)
        if proc.returncode != 0:
            return int(HTTPStatus.INTERNAL_SERVER_ERROR), {"error": proc.stderr.strip() or "docker stop failed"}

        def _mark(d: dict[str, Any]) -> None:
            m = (d.get("backend") or {}).get(f"{service}:{tag}")
            if isinstance(m, dict):
                m["sleeping"] = True
                m["container_status"] = "Exited (sleeping)"

        self.instances.update(_mark)
        self.store.record_audit(operator, "service_sleep", target=service, tag=tag, node_id=node.id, detail="container stopped keeping artifacts")
        return int(HTTPStatus.OK), {"ok": True, "service": service, "tag": tag, "container": cname, "sleeping": True}

    def wake_service(self, service: str, tag: str, *, operator: str = "unknown") -> tuple[int, dict[str, Any]]:
        err = self._validate_target(service, tag)
        if err:
            return err
        inst = self.instances.read()
        meta = (inst.get("backend") or {}).get(f"{service}:{tag}")
        if not isinstance(meta, dict):
            return int(HTTPStatus.NOT_FOUND), {"error": f"instance not found: {service}:{tag}"}
        node = self._find_node(str(meta.get("node_id") or meta.get("node") or "node-1"))
        assert node is not None
        cname = self.resolve_container_name(service, tag, meta)
        proc = self.run_on_node(node, ["docker", "start", cname], timeout=30)
        if proc.returncode != 0:
            return int(HTTPStatus.INTERNAL_SERVER_ERROR), {"error": proc.stderr.strip() or "docker start failed"}
        self.run_on_node(node, ["docker", "update", "--restart=unless-stopped", cname], timeout=10)

        def _clear(d: dict[str, Any]) -> None:
            m = (d.get("backend") or {}).get(f"{service}:{tag}")
            if isinstance(m, dict):
                m.pop("sleeping", None)
                m["container_status"] = "Up (waking)"

        self.instances.update(_clear)
        self.store.record_audit(operator, "service_wake", target=service, tag=tag, node_id=node.id, detail="container started")
        return int(HTTPStatus.OK), {"ok": True, "service": service, "tag": tag, "container": cname, "sleeping": False}

    def restart_service(self, service: str, tag: str, *, operator: str = "unknown") -> tuple[int, dict[str, Any]]:
        err = self._validate_target(service, tag)
        if err:
            return err
        inst = self.instances.read()
        meta = (inst.get("backend") or {}).get(f"{service}:{tag}")
        if not isinstance(meta, dict):
            return int(HTTPStatus.NOT_FOUND), {"error": f"instance not found: {service}:{tag}"}
        node = self._find_node(str(meta.get("node_id") or meta.get("node") or "node-1"))
        assert node is not None
        cname = self.resolve_container_name(service, tag, meta)
        proc = self.run_on_node(node, ["docker", "restart", "-t", "10", cname], timeout=45)
        if proc.returncode != 0:
            return int(HTTPStatus.INTERNAL_SERVER_ERROR), {"error": proc.stderr.strip() or "docker restart failed"}

        def _mark(d: dict[str, Any]) -> None:
            m = (d.get("backend") or {}).get(f"{service}:{tag}")
            if isinstance(m, dict):
                m.pop("sleeping", None)
                m["container_status"] = "Up (restarted)"

        self.instances.update(_mark)
        self.store.record_audit(operator, "service_restart", target=service, tag=tag, node_id=node.id, detail="container restarted")
        return int(HTTPStatus.OK), {"ok": True, "service": service, "tag": tag, "container": cname, "restarted": True}

    def _is_remote_node(self, node: ClusterNodeConfig) -> bool:
        return node.mode == "ssh" and bool(node.ip) and node.ip not in ("127.0.0.1", "localhost")

    def _validate_source_name(self, source: str) -> tuple[str | None, tuple[int, dict[str, Any]] | None]:
        clean = str(source or "").strip()
        if not clean:
            return "stdout", None
        if "/" in clean or "\\" in clean or "\x00" in clean or ".." in clean or not _LOG_SOURCE_RE.fullmatch(clean):
            return None, (int(HTTPStatus.BAD_REQUEST), {"error": f"invalid log source: {source!r}"})
        return clean, None

    def _effective_mount_targets(
        self,
        service: str,
        mount_targets: tuple[str, ...] | list[str] | None = None,
    ) -> tuple[str, ...]:
        targets: list[str] = []
        if mount_targets:
            for item in mount_targets:
                s = str(item or "").strip().rstrip("/")
                if s and s not in targets:
                    targets.append(s)
        svc_cfg = self.cfg.backend_services.get(service)
        svc_target = str(getattr(svc_cfg, "log_mount_target", "") or "").strip().rstrip("/") if svc_cfg else ""
        if svc_target and svc_target not in targets:
            targets.append(svc_target)
        cfg_targets = getattr(self.cfg.cluster, "log_mount_targets", _DEFAULT_LOG_MOUNT_TARGETS) or _DEFAULT_LOG_MOUNT_TARGETS
        for item in cfg_targets:
            s = str(item or "").strip().rstrip("/")
            if s and s not in targets:
                targets.append(s)
        return tuple(targets or _DEFAULT_LOG_MOUNT_TARGETS)

    def _inspect_log_mount_dir(
        self,
        node: ClusterNodeConfig,
        cname: str,
        mount_targets: tuple[str, ...],
    ) -> Path | None:
        if self._is_remote_node(node):
            return None
        try:
            proc = self.run_on_node(node, ["docker", "inspect", "--format", "{{json .Mounts}}", cname], timeout=5)
        except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0:
            return None
        try:
            mounts = json.loads((proc.stdout or "").strip() or "[]")
        except ValueError:
            return None
        if not isinstance(mounts, list):
            return None

        target_rank = {t.rstrip("/"): idx for idx, t in enumerate(mount_targets)}
        best_rank: int | None = None
        best_path: Path | None = None
        fallback_path: Path | None = None
        for m in mounts:
            if not isinstance(m, dict):
                continue
            mtype = str(m.get("Type") or "").strip().lower()
            src = str(m.get("Source") or "").strip()
            dst = str(m.get("Destination") or "").strip().rstrip("/")
            if not src or not dst or (mtype and mtype != "bind"):
                continue
            cand = Path(src).expanduser().resolve()
            if not cand.is_dir():
                continue
            if dst in target_rank:
                rank = target_rank[dst]
                if best_rank is None or rank < best_rank:
                    best_rank = rank
                    best_path = cand
            elif fallback_path is None and Path(dst).name.lower() in {"logs", "log"}:
                fallback_path = cand
        return best_path or fallback_path

    def _resolve_log_locations(
        self,
        service: str,
        tag: str,
        meta: dict[str, Any],
        node: ClusterNodeConfig,
        cname: str,
        *,
        log_dir: Path | str | None = None,
        log_files: dict[str, Path | str] | None = None,
        mount_targets: tuple[str, ...] | list[str] | None = None,
        allow_docker_inspect: bool = True,
    ) -> tuple[Path | None, dict[str, Path], Path | None]:
        eff_targets = self._effective_mount_targets(service, mount_targets)
        svc_cfg = self.cfg.backend_services.get(service)
        resolved_dir: Path | None = None

        dir_candidates: list[str] = []
        if log_dir is not None and str(log_dir).strip():
            dir_candidates.append(str(log_dir).strip())
        meta_dir = str(meta.get("log_dir") or "").strip()
        if meta_dir:
            dir_candidates.append(meta_dir)
        cfg_log_dir = str(getattr(svc_cfg, "log_dir", "") or "").strip() if svc_cfg else ""
        if cfg_log_dir:
            expanded = cfg_log_dir.replace("{service}", service).replace("{tag}", tag)
            if ".." not in Path(expanded).parts:
                dir_candidates.append(expanded)

        for raw_d in dir_candidates:
            try:
                p = Path(raw_d).expanduser().resolve()
            except (OSError, ValueError):
                continue
            if p.is_dir():
                resolved_dir = p
                break

        if resolved_dir is None and svc_cfg and svc_cfg.volumes:
            target_set = {t.rstrip("/") for t in eff_targets}
            for vol in svc_cfg.volumes:
                parts = str(vol or "").split(":")
                if len(parts) < 2:
                    continue
                src, dst = parts[0].strip(), parts[1].strip().rstrip("/")
                if src and dst in target_set:
                    try:
                        vp = Path(src).expanduser().resolve()
                    except (OSError, ValueError):
                        continue
                    if vp.is_dir():
                        resolved_dir = vp
                        break

        if resolved_dir is None and allow_docker_inspect:
            resolved_dir = self._inspect_log_mount_dir(node, cname, eff_targets)

        resolved_files: dict[str, Path] = {}
        merged_file_specs: dict[str, Any] = {}
        if isinstance(meta.get("log_files"), dict):
            merged_file_specs.update(meta["log_files"])
        if isinstance(log_files, dict):
            merged_file_specs.update(log_files)
        for key, raw_fp in merged_file_specs.items():
            k = str(key or "").strip()
            if not k or not _LOG_SOURCE_RE.fullmatch(k) or ".." in k:
                continue
            fp_str = str(raw_fp or "").strip()
            if not fp_str or "\x00" in fp_str:
                continue
            raw_path = Path(fp_str).expanduser()
            if ".." in raw_path.parts:
                continue
            try:
                if not raw_path.is_absolute():
                    if resolved_dir is None:
                        continue
                    cand = (resolved_dir / raw_path).resolve()
                    cand.relative_to(resolved_dir)
                else:
                    cand = raw_path.resolve()
            except (OSError, ValueError):
                continue
            resolved_files[k] = cand

        meta_log_file: Path | None = None
        log_file_raw = str(meta.get("log_file") or "").strip()
        if log_file_raw and "\x00" not in log_file_raw:
            try:
                lp = Path(log_file_raw).expanduser().resolve()
                if lp.is_file():
                    meta_log_file = lp
            except (OSError, ValueError):
                meta_log_file = None

        return resolved_dir, resolved_files, meta_log_file

    def _safe_dir_log_files(self, log_dir: Path) -> list[Path]:
        found: list[Path] = []
        try:
            entries = sorted(log_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            return []
        for entry in entries:
            if entry.suffix.lower() != ".log":
                continue
            try:
                resolved = entry.resolve()
                resolved.relative_to(log_dir)
            except (OSError, ValueError):
                continue
            if resolved.is_file():
                found.append(resolved)
        return found

    def _resolve_source_target(
        self,
        service: str,
        tag: str,
        meta: dict[str, Any],
        node: ClusterNodeConfig,
        cname: str,
        *,
        source: str = "stdout",
        log_dir: Path | str | None = None,
        log_files: dict[str, Path | str] | None = None,
        mount_targets: tuple[str, ...] | list[str] | None = None,
    ) -> tuple[dict[str, Any] | None, tuple[int, dict[str, Any]] | None]:
        clean_source, src_err = self._validate_source_name(source)
        if src_err:
            return None, src_err
        assert clean_source is not None

        allow_inspect = clean_source != "stdout"
        resolved_dir, resolved_files, meta_log_file = self._resolve_log_locations(
            service,
            tag,
            meta,
            node,
            cname,
            log_dir=log_dir,
            log_files=log_files,
            mount_targets=mount_targets,
            allow_docker_inspect=allow_inspect,
        )

        if clean_source == "stdout":
            explicit_stdout = resolved_files.get("stdout")
            if explicit_stdout is not None and explicit_stdout.is_file():
                return {
                    "mode": "file",
                    "path": explicit_stdout,
                    "source": "stdout",
                    "requested_source": "stdout",
                    "fallback": False,
                    "meta_log_file": meta_log_file,
                }, None
            if meta_log_file is not None:
                return {
                    "mode": "file",
                    "path": meta_log_file,
                    "source": "stdout",
                    "requested_source": "stdout",
                    "fallback": False,
                    "meta_log_file": meta_log_file,
                }, None
            return {
                "mode": "docker",
                "path": None,
                "source": "stdout",
                "requested_source": "stdout",
                "fallback": False,
                "meta_log_file": None,
            }, None

        explicit = resolved_files.get(clean_source)
        if explicit is not None and explicit.is_file():
            return {
                "mode": "file",
                "path": explicit,
                "source": clean_source,
                "requested_source": clean_source,
                "fallback": False,
                "meta_log_file": meta_log_file,
            }, None

        if resolved_dir is not None:
            names_to_try = [clean_source]
            if not clean_source.lower().endswith(".log"):
                names_to_try.append(f"{clean_source}.log")
            for name in names_to_try:
                raw_cand = resolved_dir / name
                try:
                    resolved_cand = raw_cand.resolve()
                    resolved_cand.relative_to(resolved_dir)
                except ValueError:
                    return None, (
                        int(HTTPStatus.BAD_REQUEST),
                        {"error": f"log source escapes log directory: {clean_source}"},
                    )
                except OSError:
                    continue
                if resolved_cand.is_file():
                    return {
                        "mode": "file",
                        "path": resolved_cand,
                        "source": clean_source,
                        "requested_source": clean_source,
                        "fallback": False,
                        "meta_log_file": meta_log_file,
                    }, None

        if clean_source == "all":
            if resolved_dir is not None:
                for cand_name in (*_MAIN_LOG_CANDIDATES, f"{service}.log"):
                    raw_cand = resolved_dir / cand_name
                    try:
                        resolved_cand = raw_cand.resolve()
                        resolved_cand.relative_to(resolved_dir)
                    except (OSError, ValueError):
                        continue
                    if resolved_cand.is_file():
                        return {
                            "mode": "file",
                            "path": resolved_cand,
                            "source": "all",
                            "requested_source": "all",
                            "fallback": False,
                            "meta_log_file": meta_log_file,
                        }, None
                dir_logs = self._safe_dir_log_files(resolved_dir)
                if dir_logs:
                    non_error = [p for p in dir_logs if p.stem.lower() != "error"]
                    pool = non_error or dir_logs
                    chosen = max(pool, key=lambda p: p.stat().st_mtime)
                    return {
                        "mode": "file",
                        "path": chosen,
                        "source": "all",
                        "requested_source": "all",
                        "fallback": False,
                        "meta_log_file": meta_log_file,
                    }, None
            if meta_log_file is not None:
                return {
                    "mode": "file",
                    "path": meta_log_file,
                    "source": "all",
                    "requested_source": "all",
                    "fallback": False,
                    "meta_log_file": meta_log_file,
                }, None
            return {
                "mode": "docker",
                "path": None,
                "source": "stdout",
                "requested_source": "all",
                "fallback": True,
                "meta_log_file": None,
            }, None

        return None, (int(HTTPStatus.NOT_FOUND), {"error": f"log source not found: {clean_source}"})

    def list_log_sources(
        self,
        service: str,
        tag: str,
        *,
        log_dir: Path | str | None = None,
        log_files: dict[str, Path | str] | None = None,
        mount_targets: tuple[str, ...] | list[str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Discover available log sources (`stdout` and safe mounted/configured `.log` files)."""
        err = self._validate_target(service, tag)
        if err:
            return err
        inst = self.instances.read()
        meta_raw = (inst.get("backend") or {}).get(f"{service}:{tag}")
        meta = meta_raw if isinstance(meta_raw, dict) else {}
        node = self._find_node(str(meta.get("node_id") or meta.get("node") or "node-1"))
        assert node is not None
        cname = self.resolve_container_name(service, tag, meta)
        resolved_dir, resolved_files, meta_log_file = self._resolve_log_locations(
            service,
            tag,
            meta,
            node,
            cname,
            log_dir=log_dir,
            log_files=log_files,
            mount_targets=mount_targets,
            allow_docker_inspect=True,
        )

        sources: list[dict[str, Any]] = []
        files_map: dict[str, str] = {}
        seen_names: set[str] = set()

        if meta_log_file is not None:
            info = _file_entry_info("stdout", meta_log_file)
            sources.append(info)
            files_map["stdout"] = str(meta_log_file)
        else:
            sources.append(
                {
                    "name": "stdout",
                    "filename": "docker-stdout",
                    "kind": "stdout",
                    "path": "docker-stdout",
                    "size_bytes": None,
                    "updated_at": None,
                }
            )
        seen_names.add("stdout")

        for logical_name, fpath in sorted(resolved_files.items()):
            if logical_name in seen_names or not fpath.is_file():
                continue
            try:
                info = _file_entry_info(logical_name, fpath)
            except OSError:
                continue
            sources.append(info)
            files_map[logical_name] = str(fpath)
            seen_names.add(logical_name)

        if resolved_dir is not None:
            for fpath in self._safe_dir_log_files(resolved_dir):
                files_map.setdefault(fpath.name, str(fpath))
                files_map.setdefault(fpath.stem, str(fpath))
                if fpath.name in seen_names:
                    continue
                try:
                    info = _file_entry_info(fpath.name, fpath)
                except OSError:
                    continue
                sources.append(info)
                seen_names.add(fpath.name)

        return int(HTTPStatus.OK), {
            "ok": True,
            "service": service,
            "tag": tag,
            "container": cname,
            "node_id": node.id,
            "log_dir": str(resolved_dir) if resolved_dir is not None else "",
            "sources": sources,
            "files": files_map,
        }

    def fetch_logs(
        self,
        service: str,
        tag: str,
        *,
        lines: int = 200,
        level: str = "",
        q: str = "",
        max_bytes: int = _DEFAULT_MAX_BYTES,
        since: str = "",
        until: str = "",
        source: str = "stdout",
        regex: bool = False,
        context: int = 0,
        timestamps: bool = False,
        log_dir: Path | str | None = None,
        log_files: dict[str, Path | str] | None = None,
        mount_targets: tuple[str, ...] | list[str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        err = self._validate_target(service, tag)
        if err:
            return err

        tail_n = max(1, min(5000, int(lines or 200)))
        eff_max_bytes = max(_MIN_MAX_BYTES, min(_MAX_MAX_BYTES, int(max_bytes or _DEFAULT_MAX_BYTES)))
        context_n = max(0, min(50, int(context or 0)))

        since_str = str(since or "").strip()
        until_str = str(until or "").strip()
        since_dt: datetime | None = None
        until_dt: datetime | None = None
        docker_since = ""
        docker_until = ""
        if since_str:
            try:
                since_dt, docker_since = parse_time_spec(since_str)
            except ValueError as exc:
                return int(HTTPStatus.BAD_REQUEST), {"error": f"invalid since: {exc}"}
        if until_str:
            try:
                until_dt, docker_until = parse_time_spec(until_str)
            except ValueError as exc:
                return int(HTTPStatus.BAD_REQUEST), {"error": f"invalid until: {exc}"}
        if since_dt is not None and until_dt is not None and since_dt > until_dt:
            return int(HTTPStatus.BAD_REQUEST), {"error": "since must be earlier than or equal to until"}

        try:
            lvl, compiled_rx, kw_lower = _compile_filter(level, q, bool(regex))
        except LogStreamError as exc:
            return exc.status_code, {"error": exc.error}

        inst = self.instances.read()
        meta_raw = (inst.get("backend") or {}).get(f"{service}:{tag}")
        meta = meta_raw if isinstance(meta_raw, dict) else {}
        node = self._find_node(str(meta.get("node_id") or meta.get("node") or "node-1"))
        assert node is not None
        raw_custom_cname = str(meta.get("container_name") or "").strip()
        has_custom_cname = bool(raw_custom_cname and _CONTAINER_NAME_RE.fullmatch(raw_custom_cname))
        cname = self.resolve_container_name(service, tag, meta)

        target, target_err = self._resolve_source_target(
            service,
            tag,
            meta,
            node,
            cname,
            source=source,
            log_dir=log_dir,
            log_files=log_files,
            mount_targets=mount_targets,
        )
        if target_err:
            return target_err
        assert target is not None

        has_filter = bool(lvl or compiled_rx is not None or kw_lower or context_n > 0)
        actual_source = str(target["source"])
        requested_source = str(target["requested_source"])
        fallback = bool(target["fallback"])
        source_file = "docker-stdout"

        if target["mode"] == "file":
            chosen_path: Path = target["path"]
            meta_log_file: Path | None = target["meta_log_file"]
            scan_lines = _FILTER_SCAN_MAX_LINES if (has_filter or since_dt or until_dt) else tail_n
            scan_bytes = _FILE_FILTER_READ_BYTES if (has_filter or since_dt or until_dt) else max(eff_max_bytes * 4, tail_n * 1024, 1_048_576)
            try:
                raw = _read_file_tail_lines(chosen_path, max_lines=scan_lines, max_read_bytes=scan_bytes)
            except OSError as exc:
                return int(HTTPStatus.NOT_FOUND), {"error": f"log file unreadable: {exc}"}
            if since_dt is not None or until_dt is not None:
                raw = _filter_lines_by_time(raw, chosen_path, since_dt, until_dt)
            if not has_custom_cname and meta_log_file is not None and chosen_path == meta_log_file:
                cname = chosen_path.name
            source_file = str(chosen_path)
        else:
            cmd: list[str] = ["docker", "logs"]
            if not docker_until:
                docker_tail = max(tail_n, _FILTER_SCAN_MAX_LINES) if has_filter else tail_n
                cmd.extend(["--tail", str(docker_tail)])
            if docker_since:
                cmd.extend(["--since", docker_since])
            if docker_until:
                cmd.extend(["--until", docker_until])
            if timestamps:
                cmd.append("--timestamps")
            cmd.append(cname)
            try:
                proc = self.run_on_node(node, cmd, timeout=20)
            except FileNotFoundError as exc:
                return int(HTTPStatus.NOT_FOUND), {"error": f"docker unavailable and no log_file configured ({exc})"}
            if proc.returncode != 0:
                return int(HTTPStatus.NOT_FOUND), {"error": proc.stderr.strip() or f"container {cname} logs unavailable"}
            raw = _combine_process_output(proc.stdout, proc.stderr)
            source_file = "docker-stdout"

        filtered = _apply_filter_and_context(
            raw,
            lvl=lvl,
            compiled_rx=compiled_rx,
            kw_lower=kw_lower,
            context_n=context_n,
        )
        kept = filtered[-tail_n:]
        joined = mask_secrets("\n".join(kept))
        encoded = joined.encode("utf-8", errors="replace")
        truncated = False
        if len(encoded) > eff_max_bytes:
            truncated = True
            joined = encoded[-eff_max_bytes:].decode("utf-8", errors="ignore")
        line_cnt = len(joined.splitlines()) if joined else 0
        return int(HTTPStatus.OK), {
            "ok": True,
            "container": cname,
            "node_id": node.id,
            "returned_lines": line_cnt,
            "lines_returned": line_cnt,
            "line_count": line_cnt,
            "max_bytes": eff_max_bytes,
            "truncated": truncated,
            "source": actual_source,
            "requested_source": requested_source,
            "source_file": source_file,
            "fallback": fallback,
            "since": since_str,
            "until": until_str,
            "timestamps": bool(timestamps) if target["mode"] == "docker" else False,
            "regex": bool(regex),
            "context": context_n,
            "logs": joined,
        }

    def summarize_logs(
        self,
        service: str,
        tag: str,
        *,
        lines: int = 500,
        since: str = "",
        until: str = "",
        source: str = "stdout",
        max_bytes: int = 262144,
        log_dir: Path | str | None = None,
        log_files: dict[str, Path | str] | None = None,
        mount_targets: tuple[str, ...] | list[str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        code, payload = self.fetch_logs(
            service,
            tag,
            lines=lines,
            max_bytes=max_bytes,
            since=since,
            until=until,
            source=source,
            log_dir=log_dir,
            log_files=log_files,
            mount_targets=mount_targets,
        )
        if code >= 400:
            return code, payload
        raw_lines = (payload.get("logs") or "").splitlines()
        err_cnt = 0
        warn_cnt = 0
        sigs: dict[str, dict[str, Any]] = {}
        ring: deque[str] = deque(maxlen=4)
        for ln in raw_lines:
            ring.append(ln)
            if _ERROR_RE.search(ln):
                err_cnt += 1
                sig = re.sub(r"\d+", "<N>", ln.strip())[:140]
                bucket = sigs.setdefault(sig, {"signature": sig, "count": 0, "sample": ""})
                bucket["count"] += 1
                bucket["sample"] = "\n".join(ring)
            elif _WARN_RE.search(ln):
                warn_cnt += 1
        top = sorted(sigs.values(), key=lambda x: x["count"], reverse=True)[:10]
        return int(HTTPStatus.OK), {
            "ok": True,
            "container": payload["container"],
            "node_id": payload.get("node_id", ""),
            "source": payload.get("source", "stdout"),
            "requested_source": payload.get("requested_source", source),
            "source_file": payload.get("source_file", ""),
            "fallback": bool(payload.get("fallback", False)),
            "since": payload.get("since", ""),
            "until": payload.get("until", ""),
            "lines_scanned": payload.get("line_count", len(raw_lines)),
            "truncated": bool(payload.get("truncated", False)),
            "error_count": err_cnt,
            "warn_count": warn_cnt,
            "top_errors": top,
        }

    def stream_logs(
        self,
        service: str,
        tag: str,
        *,
        lines: int = 100,
        level: str = "",
        q: str = "",
        since: str = "",
        until: str = "",
        source: str = "stdout",
        regex: bool = False,
        timestamps: bool = False,
        max_wait: float = 60.0,
        heartbeat_interval: float = 15.0,
        poll_interval: float = 0.25,
        log_dir: Path | str | None = None,
        log_files: dict[str, Path | str] | None = None,
        mount_targets: tuple[str, ...] | list[str] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Stream log events (`log`, `heartbeat`, `done`) from Docker follow or file tail; validates eagerly."""
        err = self._validate_target(service, tag)
        if err:
            raise LogStreamError(err[0], str(err[1].get("error") or "invalid target"))

        tail_n = max(1, min(2000, int(lines or 100)))
        eff_max_wait = max(0.1, min(300.0, float(max_wait or 60.0)))
        eff_hb = max(0.05, min(60.0, float(heartbeat_interval or 15.0)))
        eff_poll = max(0.02, min(2.0, float(poll_interval or 0.25)))

        since_str = str(since or "").strip()
        until_str = str(until or "").strip()
        since_dt: datetime | None = None
        until_dt: datetime | None = None
        docker_since = ""
        docker_until = ""
        if since_str:
            try:
                since_dt, docker_since = parse_time_spec(since_str)
            except ValueError as exc:
                raise LogStreamError(int(HTTPStatus.BAD_REQUEST), f"invalid since: {exc}") from exc
        if until_str:
            try:
                until_dt, docker_until = parse_time_spec(until_str)
            except ValueError as exc:
                raise LogStreamError(int(HTTPStatus.BAD_REQUEST), f"invalid until: {exc}") from exc
        if since_dt is not None and until_dt is not None and since_dt > until_dt:
            raise LogStreamError(int(HTTPStatus.BAD_REQUEST), "since must be earlier than or equal to until")

        lvl, compiled_rx, kw_lower = _compile_filter(level, q, bool(regex))

        inst = self.instances.read()
        meta_raw = (inst.get("backend") or {}).get(f"{service}:{tag}")
        meta = meta_raw if isinstance(meta_raw, dict) else {}
        node = self._find_node(str(meta.get("node_id") or meta.get("node") or "node-1"))
        assert node is not None
        cname = self.resolve_container_name(service, tag, meta)

        target, target_err = self._resolve_source_target(
            service,
            tag,
            meta,
            node,
            cname,
            source=source,
            log_dir=log_dir,
            log_files=log_files,
            mount_targets=mount_targets,
        )
        if target_err:
            raise LogStreamError(target_err[0], str(target_err[1].get("error") or "log source error"))
        assert target is not None

        actual_source = str(target["source"])
        if target["mode"] == "file":
            chosen_path: Path = target["path"]
            if not chosen_path.is_file():
                raise LogStreamError(int(HTTPStatus.NOT_FOUND), f"log file not found: {chosen_path.name}")
            src_label = str(chosen_path)

            def _file_iter() -> Iterator[dict[str, Any]]:
                deadline = time.monotonic() + eff_max_wait
                last_emit = time.monotonic()
                try:
                    st_init = chosen_path.stat()
                    inode = st_init.st_ino
                    offset = st_init.st_size
                    init_raw = _read_file_tail_lines(
                        chosen_path,
                        max_lines=_FILTER_SCAN_MAX_LINES if (lvl or compiled_rx is not None or kw_lower or since_dt or until_dt) else tail_n,
                        max_read_bytes=_FILE_FILTER_READ_BYTES,
                    )
                except OSError as exc:
                    yield {"event": "done", "service": service, "tag": tag, "reason": f"error:{exc}", "source": actual_source, "source_file": src_label}
                    return

                if since_dt is not None or until_dt is not None:
                    init_raw = _filter_lines_by_time(init_raw, chosen_path, since_dt, until_dt)
                init_kept = [
                    ln for ln in init_raw if _line_matches_filter(ln, lvl=lvl, compiled_rx=compiled_rx, kw_lower=kw_lower)
                ][-tail_n:]
                for ln in init_kept:
                    yield {"event": "log", "line": mask_secrets(ln), "source": actual_source, "source_file": src_label}
                    last_emit = time.monotonic()

                pending = ""
                last_in_win = True
                while True:
                    now_m = time.monotonic()
                    if now_m >= deadline:
                        yield {"event": "done", "service": service, "tag": tag, "reason": "timeout", "source": actual_source, "source_file": src_label}
                        return
                    try:
                        st = chosen_path.stat()
                        if st.st_ino != inode or st.st_size < offset:
                            inode = st.st_ino
                            offset = 0
                            pending = ""
                        chunk = b""
                        if st.st_size > offset:
                            with chosen_path.open("rb") as fh:
                                fh.seek(offset)
                                chunk = fh.read()
                                offset = fh.tell()
                    except OSError:
                        chunk = b""

                    if chunk:
                        text_chunk = pending + chunk.decode("utf-8", errors="replace")
                        parts = text_chunk.splitlines(keepends=True)
                        complete_lines: list[str] = []
                        pending = ""
                        for part in parts:
                            if part.endswith(("\n", "\r")):
                                complete_lines.append(part.rstrip("\r\n"))
                            else:
                                pending = part
                        for ln in complete_lines:
                            if since_dt is not None or until_dt is not None:
                                ts = extract_line_timestamp(ln)
                                if ts is not None:
                                    last_in_win = (since_dt is None or ts >= since_dt) and (until_dt is None or ts <= until_dt)
                                if not last_in_win:
                                    continue
                            if _line_matches_filter(ln, lvl=lvl, compiled_rx=compiled_rx, kw_lower=kw_lower):
                                yield {"event": "log", "line": mask_secrets(ln), "source": actual_source, "source_file": src_label}
                                last_emit = time.monotonic()
                    elif (time.monotonic() - last_emit) >= eff_hb:
                        yield {
                            "event": "heartbeat",
                            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                            "source": actual_source,
                            "source_file": src_label,
                        }
                        last_emit = time.monotonic()

                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        yield {"event": "done", "service": service, "tag": tag, "reason": "timeout", "source": actual_source, "source_file": src_label}
                        return
                    time.sleep(min(eff_poll, remaining))

            return _file_iter()

        cmd: list[str] = ["docker", "logs", "-f"]
        if not docker_until:
            cmd.extend(["--tail", str(tail_n)])
        if docker_since:
            cmd.extend(["--since", docker_since])
        if docker_until:
            cmd.extend(["--until", docker_until])
        if timestamps:
            cmd.append("--timestamps")
        cmd.append(cname)
        full_cmd = (
            ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", node.ip, *cmd]
            if self._is_remote_node(node)
            else cmd
        )
        try:
            proc = self._popen_runner(
                full_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
        except FileNotFoundError as exc:
            raise LogStreamError(int(HTTPStatus.NOT_FOUND), f"docker unavailable and no log_file configured ({exc})") from exc
        except OSError as exc:
            raise LogStreamError(int(HTTPStatus.BAD_GATEWAY), f"failed to start log stream: {exc}") from exc

        line_q: queue.Queue[str | None] = queue.Queue(maxsize=1024)
        stop_event = threading.Event()

        def _pump() -> None:
            stream_out = getattr(proc, "stdout", None)
            try:
                if stream_out is not None:
                    while not stop_event.is_set():
                        raw_ln = stream_out.readline()
                        if not raw_ln:
                            break
                        cleaned = raw_ln.rstrip("\r\n")
                        while not stop_event.is_set():
                            try:
                                line_q.put(cleaned, timeout=0.1)
                                break
                            except queue.Full:
                                continue
            except Exception:
                pass
            finally:
                while not stop_event.is_set():
                    try:
                        line_q.put(None, timeout=0.1)
                        break
                    except queue.Full:
                        continue

        reader = threading.Thread(target=_pump, daemon=True)
        reader.start()

        def _docker_iter() -> Iterator[dict[str, Any]]:
            deadline = time.monotonic() + eff_max_wait
            last_emit = time.monotonic()
            reason = "timeout"
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        reason = "timeout"
                        break
                    hb_wait = max(0.02, eff_hb - (time.monotonic() - last_emit))
                    try:
                        item = line_q.get(timeout=min(remaining, hb_wait, eff_poll))
                    except queue.Empty:
                        if (time.monotonic() - last_emit) >= eff_hb:
                            yield {
                                "event": "heartbeat",
                                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                "source": actual_source,
                                "source_file": "docker-stdout",
                            }
                            last_emit = time.monotonic()
                        continue
                    if item is None:
                        reason = "eof"
                        break
                    if _line_matches_filter(item, lvl=lvl, compiled_rx=compiled_rx, kw_lower=kw_lower):
                        yield {"event": "log", "line": mask_secrets(item), "source": actual_source, "source_file": "docker-stdout"}
                        last_emit = time.monotonic()
                yield {"event": "done", "service": service, "tag": tag, "reason": reason, "source": actual_source, "source_file": "docker-stdout"}
            finally:
                stop_event.set()
                _terminate_and_reap(proc)
                reader.join(timeout=1.0)
                stream_out = getattr(proc, "stdout", None)
                if stream_out is not None:
                    try:
                        stream_out.close()
                    except Exception:
                        pass
                stream_err = getattr(proc, "stderr", None)
                if stream_err is not None:
                    try:
                        stream_err.close()
                    except Exception:
                        pass

        return _docker_iter()

    def inspect_container_state(self, service: str, tag: str, meta: dict[str, Any] | None = None) -> dict[str, Any]:
        """Inspect container running status, OOMKilled flag, and ExitCode via docker inspect."""
        node = self._find_node(str((meta or {}).get("node_id") or (meta or {}).get("node") or "node-1"))
        assert node is not None
        cname = self.resolve_container_name(service, tag, meta)
        try:
            proc = self.run_on_node(
                node,
                ["docker", "inspect", "--format", "{{.State.Status}}|{{.State.OOMKilled}}|{{.State.ExitCode}}", cname],
                timeout=8,
            )
        except FileNotFoundError:
            return {"reachable": False, "status": "unknown", "oom_killed": False, "exit_code": 0}
        if proc.returncode != 0:
            err_txt = (proc.stderr or "").lower()
            if "no such object" in err_txt or "no such container" in err_txt:
                return {"reachable": True, "status": "missing", "oom_killed": False, "exit_code": 0}
            return {"reachable": False, "status": "unknown", "oom_killed": False, "exit_code": 0}
        raw = (proc.stdout or "").strip()
        parts = raw.split("|")
        if len(parts) != 3:
            return {"reachable": False, "status": "unknown", "oom_killed": False, "exit_code": 0}
        status, oom_raw, exit_raw = parts
        try:
            exit_code = int(exit_raw)
        except ValueError:
            exit_code = 0
        return {
            "reachable": True,
            "status": status.strip().lower(),
            "oom_killed": oom_raw.strip().lower() == "true",
            "exit_code": exit_code,
        }

    def deploy_backend_container(
        self,
        *,
        service: str,
        tag: str,
        node: ClusterNodeConfig,
        artifact_path: Path | str,
        host_port: int,
        container_port: int = 8080,
        jvm_xmx: str = "1024m",
        env_vars: dict[str, str] | None = None,
        java_opts_extra: list[str] | None = None,
        image: str = "eclipse-temurin:17-jre-alpine",
        network_mode: str = "bridge",
        dns_servers: tuple[str, ...] | list[str] = (),
        extra_hosts: tuple[str, ...] | list[str] = (),
        volumes: tuple[str, ...] | list[str] = (),
        health_path: str = "/actuator/health",
        health_timeout: int = 30,
    ) -> tuple[bool, dict[str, Any]]:
        """Launch or replace a backend container on local or remote SSH `node` and optionally poll health."""
        err = self._validate_target(service, tag)
        if err:
            return False, {"error": err[1]["error"]}
        xmx = str(jvm_xmx or "1024m").strip()
        if not JVM_MEM_RE.fullmatch(xmx):
            return False, {"error": f"invalid jvm_xmx: {xmx!r}"}
        hport = int(host_port)
        cport = int(container_port)
        if not (1 <= hport <= 65535 and 1 <= cport <= 65535):
            return False, {"error": "invalid port range"}
        nmode = str(network_mode or "bridge").strip().lower()
        if nmode not in {"bridge", "host"}:
            return False, {"error": f"unsupported network_mode: {network_mode!r}"}
        art = Path(artifact_path).expanduser().resolve()
        if not art.exists():
            return False, {"error": f"artifact not found: {art}"}

        is_remote = node.mode == "ssh" and node.ip not in ("", "127.0.0.1", "localhost")
        mount_src = str(art)
        if is_remote:
            remote_dir = f"/opt/lanebox/artifacts/{service}/{tag}"
            remote_art = f"{remote_dir}/{art.name}"
            mk = self.run_on_node(node, ["mkdir", "-p", remote_dir], timeout=15)
            if mk.returncode != 0:
                return False, {"error": f"remote mkdir failed: {(mk.stderr or mk.stdout).strip()[:200]}"}
            scp_proc = self._runner(
                ["scp", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", str(art), f"{node.ip}:{remote_art}"],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if scp_proc.returncode != 0:
                return False, {"error": f"scp artifact sync failed: {(scp_proc.stderr or scp_proc.stdout).strip()[:200]}"}
            mount_src = remote_art

        cname = self.container_name(service, tag)
        self.run_on_node(node, ["docker", "rm", "-f", cname], timeout=15)

        eff_cport = hport if nmode == "host" else cport
        xms_num = max(128, int(int(xmx[:-1]) * (1024 if xmx.lower().endswith("g") else 1) // 2))
        java_opts_parts = [f"-Xms{xms_num}m", f"-Xmx{xmx}", "-XX:+UseSerialGC", f"-Dserver.port={eff_cport}"]
        for flag in java_opts_extra or []:
            s = str(flag or "").strip()
            if s and "\n" not in s and "\r" not in s:
                java_opts_parts.append(s)

        merged_env: dict[str, str] = {
            "LANEBOX_TAG": tag,
            "SERVER_PORT": str(eff_cport),
            "JAVA_OPTS": " ".join(java_opts_parts),
        }
        for ek, ev in (env_vars or {}).items():
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(ek)):
                merged_env[str(ek)] = str(ev)

        cmd: list[str] = ["docker", "run", "-d", "--name", cname, "--restart", "unless-stopped"]
        if nmode == "host":
            cmd.extend(["--network", "host"])
        else:
            bind_ip = node.ip if is_remote else "127.0.0.1"
            cmd.extend(
                [
                    "-p",
                    f"{bind_ip}:{hport}:{cport}",
                    "--add-host=host.docker.internal:host-gateway",
                ]
            )
        is_jar = art.suffix.lower() == ".jar"
        container_art = "/app/app.jar" if is_jar else "/app/service-bin"
        for dns in dns_servers:
            s_dns = str(dns or "").strip()
            if s_dns:
                cmd.extend(["--dns", s_dns])
        for eh in extra_hosts:
            s_eh = str(eh or "").strip()
            if s_eh:
                cmd.extend(["--add-host", s_eh])
        cmd.extend(["-v", f"{mount_src}:{container_art}:ro"])
        for vol in volumes:
            s_vol = str(vol or "").strip()
            if s_vol:
                cmd.extend(["-v", s_vol])
        for hook in self.container_hooks:
            hook.before_run(service=service, tag=tag, node=node, cmd=cmd, env_vars=merged_env)
        for ek, ev in sorted(merged_env.items()):
            cmd.extend(["-e", f"{ek}={ev}"])
        if is_jar:
            cmd.extend([image, "sh", "-c", "exec java $JAVA_OPTS -jar /app/app.jar"])
        else:
            cmd.extend([image, "sh", "-c", "cp /app/service-bin /tmp/lane-svc && chmod +x /tmp/lane-svc && exec /tmp/lane-svc"])

        try:
            proc = self.run_on_node(node, cmd, timeout=45)
        except FileNotFoundError as exc:
            return False, {"container_name": cname, "http_port": hport, "error": f"docker unavailable: {exc}"}
        if proc.returncode != 0:
            return False, {
                "container_name": cname,
                "http_port": hport,
                "error": (proc.stderr or proc.stdout or "docker run failed").strip()[:400],
            }

        if health_timeout > 0:
            probe_host = "127.0.0.1" if node.ip in ("", "127.0.0.1", "localhost") else node.ip
            hpath = health_path if str(health_path).startswith("/") else f"/{health_path}"
            probe_url = f"http://{probe_host}:{hport}{hpath}"
            deadline = time.monotonic() + float(health_timeout)
            healthy = False
            last_err = ""
            while time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen(probe_url, timeout=2.0) as resp:
                        if 200 <= int(getattr(resp, "status", 200)) < 400:
                            healthy = True
                            break
                except Exception as exc:
                    last_err = str(exc)[:200]
                time.sleep(0.5)
            if not healthy:
                return False, {
                    "container_name": cname,
                    "http_port": hport,
                    "error": f"health check timed out on {probe_url}: {last_err}",
                }

        return True, {"container_name": cname, "http_port": hport, "node_id": node.id, "network_mode": nmode}

    def teardown_service(
        self,
        service: str,
        tag: str,
        *,
        operator: str = "unknown",
        work_dir: Path | None = None,
        expected_metadata: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Remove a service; automatic callers may fence against redeploys and active jobs."""
        err = self._validate_target(service, tag)
        if err:
            return err
        result: dict[str, Any] = {}
        identity_fields = (
            "service", "tag", "deployed_commit_sha", "commit", "deployed_at", "deployment_id",
            "branch", "node_id", "node", "container_name", "container", "worktree_dir", "artifact_path",
        )

        def _remove(doc: dict[str, Any]) -> None:
            meta = (doc.get("backend") or {}).get(f"{service}:{tag}")
            if not isinstance(meta, dict):
                result.update(status=HTTPStatus.NOT_FOUND, error="instance not found")
                return
            if expected_metadata is not None and any(meta.get(k) != expected_metadata.get(k) for k in identity_fields):
                result.update(status=HTTPStatus.CONFLICT, error="deployment changed")
                return
            node = self._find_node(str(meta.get("node_id") or meta.get("node") or "node-1"))
            if node is None:
                result.update(status=HTTPStatus.CONFLICT, error="deployment node not found")
                return
            cname = self.resolve_container_name(service, tag, meta)
            try:
                proc = self.run_on_node(node, ["docker", "rm", "-f", cname], timeout=20)
                if proc.returncode != 0:
                    result.update(status=HTTPStatus.BAD_GATEWAY, error="container removal failed")
                    return
                if node.mode == "ssh" and node.ip not in ("", "127.0.0.1", "localhost"):
                    self.run_on_node(node, ["rm", "-rf", f"/opt/lanebox/artifacts/{service}/{tag}"], timeout=15)
            except (OSError, subprocess.TimeoutExpired):
                result.update(status=HTTPStatus.BAD_GATEWAY, error="container removal unavailable")
                return

            if work_dir is not None:
                wroot = work_dir.resolve()
                wt = (wroot / "worktrees" / service / tag).resolve()
                try:
                    wt.relative_to(wroot)
                    if wt.is_dir():
                        shutil.rmtree(wt, ignore_errors=True)
                except ValueError:
                    pass
            (doc.get("backend") or {}).pop(f"{service}:{tag}", None)
            result.update(status=HTTPStatus.OK, container=cname, node_id=node.id)

        def operation() -> None:
            # Hold the instance lock through resource removal and unregistering, not
            # just the identity read. Job insertion is also excluded for auto-reaping.
            self.instances.update(_remove)
            if result.get("status") == HTTPStatus.OK:
                # Also fence ancillary registrations and the success audit: a new
                # deployment must not lose its freshly registered XXL executor.
                self.store.delete_xxl_executor(service, tag)
                self.store.record_audit(
                    operator, "service_teardown", target=service, tag=tag,
                    node_id=result["node_id"],
                    detail=f"container={result['container']}" + (
                        f" commit={expected_metadata.get('deployed_commit_sha') or expected_metadata.get('commit') or ''}"
                        if expected_metadata is not None else ""
                    ),
                )

        if expected_metadata is not None:
            allowed, _ = self.store.run_if_no_active_job(
                kind="backend", service=service, tag=tag, operation=operation,
            )
            if not allowed:
                return int(HTTPStatus.CONFLICT), {"error": "deployment job active"}
        else:
            operation()
        status = int(result.get("status", HTTPStatus.CONFLICT))
        if status >= 400:
            if status == HTTPStatus.BAD_GATEWAY:
                self.store.record_audit(operator, "service_teardown", target=service, tag=tag,
                                        result="failed", detail=result["error"])
            return status, {"error": result.get("error", "teardown cancelled")}
        cname = result["container"]
        return int(HTTPStatus.OK), {"ok": True, "service": service, "tag": tag, "container": cname}

    def teardown_lane(
        self,
        tag: str,
        *,
        operator: str = "unknown",
        work_dir: Path | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Teardown all backend containers and frontend registration belonging to `tag`."""
        clean_tag = str(tag or "").strip()
        if not TAG_SAFE_RE.fullmatch(clean_tag) or clean_tag == "baseline":
            return int(HTTPStatus.BAD_REQUEST), {"error": f"invalid or protected tag: {tag}"}

        inst = self.instances.read()
        svcs = sorted(
            {
                str(m.get("service"))
                for m in (inst.get("backend") or {}).values()
                if isinstance(m, dict) and m.get("tag") == clean_tag and m.get("service")
            }
        )
        has_frontend = isinstance((inst.get("frontend") or {}).get(clean_tag), dict)
        if not svcs and not has_frontend:
            return int(HTTPStatus.NOT_FOUND), {"error": f"lane not found: {clean_tag}"}

        removed_services: list[str] = []
        for svc in svcs:
            sc, _ = self.teardown_service(svc, clean_tag, operator=operator, work_dir=work_dir)
            if sc < 400:
                removed_services.append(svc)

        if has_frontend:
            def _rm_fe(doc: dict[str, Any]) -> None:
                (doc.get("frontend") or {}).pop(clean_tag, None)

            self.instances.update(_rm_fe)
            if work_dir is not None:
                wroot = work_dir.resolve()
                fe_dir = (wroot / "frontends" / clean_tag).resolve()
                try:
                    fe_dir.relative_to(wroot)
                    if fe_dir.is_dir():
                        shutil.rmtree(fe_dir, ignore_errors=True)
                except ValueError:
                    pass

        self.store.record_audit(
            operator,
            "lane_teardown",
            target=clean_tag,
            tag=clean_tag,
            detail=f"services={','.join(removed_services) or '-'} frontend={has_frontend}",
        )
        return int(HTTPStatus.OK), {
            "ok": True,
            "tag": clean_tag,
            "removed_services": removed_services,
            "removed_frontend": has_frontend,
        }
