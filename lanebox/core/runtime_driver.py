"""Node-pool container runtime driver (`sleep`, `wake`, `logs`, `logs-summary`)."""

from __future__ import annotations

from collections import deque
from http import HTTPStatus
from pathlib import Path
import re
import subprocess
from typing import Any, Callable

from ..config import ClusterNodeConfig, LaneBoxConfig, SERVICE_NAME_RE
from ..store.instances_repo import InstancesRepo
from ..store.sqlite_store import SQLiteStore
from .smoke_probe import TAG_SAFE_RE

_SECRET_MASK_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.I), r"\1***"),
    (re.compile(r"((?:password|passwd|secret|access_token|token|apikey)\s*[=:]\s*)[^\s,;'\"]+", re.I), r"\1***"),
]
_ERROR_RE = re.compile(r"\bERROR\b|\bException\b|\bFatal\b|Caused by:", re.I)
_WARN_RE = re.compile(r"\bWARN\b", re.I)
_CONTAINER_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")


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
        container_prefix: str = "lanebox",
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self.cfg = cfg
        self.instances = instances
        self.store = store
        self.container_prefix = container_prefix
        self._runner = runner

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
        node = self._find_node(str(meta.get("node_id") or "node-1"))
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
        node = self._find_node(str(meta.get("node_id") or "node-1"))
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

    def fetch_logs(
        self,
        service: str,
        tag: str,
        *,
        lines: int = 120,
        level: str = "",
        q: str = "",
        max_bytes: int = 65536,
    ) -> tuple[int, dict[str, Any]]:
        err = self._validate_target(service, tag)
        if err:
            return err
        inst = self.instances.read()
        meta = (inst.get("backend") or {}).get(f"{service}:{tag}") or {}
        node = self._find_node(str((meta if isinstance(meta, dict) else {}).get("node_id") or "node-1"))
        assert node is not None
        has_custom_cname = isinstance(meta, dict) and bool(str(meta.get("container_name") or "").strip()) and bool(_CONTAINER_NAME_RE.fullmatch(str(meta.get("container_name") or "").strip()))
        cname = self.resolve_container_name(service, tag, meta)
        tail_n = max(1, min(2000, int(lines or 120)))
        log_file_raw = str(meta.get("log_file") or "").strip() if isinstance(meta, dict) else ""
        raw: list[str] | None = None
        if log_file_raw:
            lp = Path(log_file_raw).expanduser()
            if lp.is_file():
                with lp.open("r", encoding="utf-8", errors="replace") as fh:
                    raw = [ln.rstrip("\r\n") for ln in deque(fh, maxlen=tail_n)]
                if not has_custom_cname:
                    cname = lp.name
        if raw is None:
            try:
                proc = self.run_on_node(node, ["docker", "logs", "--tail", str(tail_n), cname], timeout=15)
            except FileNotFoundError as exc:
                return int(HTTPStatus.NOT_FOUND), {"error": f"docker unavailable and no log_file configured ({exc})"}
            if proc.returncode != 0:
                return int(HTTPStatus.NOT_FOUND), {"error": proc.stderr.strip() or f"container {cname} logs unavailable"}
            raw = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).splitlines()
        lvl = level.strip().upper()
        kw = q.strip().lower()
        filtered: list[str] = []
        for ln in raw:
            if lvl == "ERROR" and not _ERROR_RE.search(ln):
                continue
            if lvl == "WARN" and not (_WARN_RE.search(ln) or _ERROR_RE.search(ln)):
                continue
            if kw and kw not in ln.lower():
                continue
            filtered.append(ln)
        kept = filtered[-tail_n:]
        joined = mask_secrets("\n".join(kept))
        encoded = joined.encode("utf-8", errors="replace")
        truncated = False
        if len(encoded) > max_bytes:
            truncated = True
            joined = encoded[-max_bytes:].decode("utf-8", errors="ignore")
        return int(HTTPStatus.OK), {
            "ok": True,
            "container": cname,
            "node_id": node.id,
            "returned_lines": len(joined.splitlines()) if joined else 0,
            "truncated": truncated,
            "logs": joined,
        }

    def summarize_logs(self, service: str, tag: str, *, lines: int = 500) -> tuple[int, dict[str, Any]]:
        code, payload = self.fetch_logs(service, tag, lines=lines)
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
            "error_count": err_cnt,
            "warn_count": warn_cnt,
            "top_errors": top,
        }
