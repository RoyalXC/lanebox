"""Multi-node memory-aware container scheduler and live resource probing."""

from __future__ import annotations

from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any

from ..config import ClusterNodeConfig, LaneBoxConfig

_MEM_AVAIL_RE = re.compile(r"^MemAvailable:\s*(\d+)\s*kB", re.M)
_VM_PAGE_SIZE_RE = re.compile(r"page size of (\d+) bytes", re.I)
_VM_STAT_LINE_RE = re.compile(r"^Pages\s+(free|inactive|speculative):\s*(\d+)", re.M)


def _read_local_free_mem_mb(fallback_mb: int) -> int:
    proc_mem = Path("/proc/meminfo")
    if proc_mem.is_file():
        try:
            text = proc_mem.read_text(encoding="utf-8", errors="replace")
            m = _MEM_AVAIL_RE.search(text)
            if m:
                return max(0, int(m.group(1)) // 1024)
        except OSError:
            pass
    if sys.platform == "darwin":
        try:
            vm = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=3, check=False)
            if vm.returncode == 0 and vm.stdout:
                ps_m = _VM_PAGE_SIZE_RE.search(vm.stdout)
                page_size = int(ps_m.group(1)) if ps_m else 4096
                pages = sum(int(m.group(2)) for m in _VM_STAT_LINE_RE.finditer(vm.stdout))
                if pages > 0:
                    return max(0, (pages * page_size) // (1024 * 1024))
        except Exception:
            pass
    return int(fallback_mb)


class NodeScheduler:
    """Selects worker nodes based on live free memory, container headroom, and optional pin."""

    def __init__(self, cfg: LaneBoxConfig, *, cache_ttl_sec: float = 15.0) -> None:
        self.cfg = cfg
        self.cache_ttl_sec = float(cache_ttl_sec)
        self._lock = threading.Lock()
        self._cache: dict[str, dict[str, Any]] = {}
        self._cache_ts: float = 0.0

    def probe_node(self, node: ClusterNodeConfig, runtime: Any = None) -> dict[str, Any]:
        """Collect free memory (MB) and running `lanebox-*` container count for one node."""
        min_mb = self.cfg.cluster.min_free_mem_mb
        base_snap: dict[str, Any] = {
            "node_id": node.id,
            "mode": node.mode,
            "ip": node.ip,
            "healthy": True,
            "mem_available_mb": min_mb,
            "container_count": 0,
            "max_containers": node.max_containers,
            "min_free_mem_mb": min_mb,
        }

        is_remote = node.mode == "ssh" and node.ip and node.ip not in ("127.0.0.1", "localhost")
        if is_remote:
            if runtime is None:
                base_snap["healthy"] = False
                base_snap["error"] = "runtime unavailable for remote SSH probe"
                return base_snap
            script = (
                "awk '/^MemAvailable:/{print int($2/1024)}' /proc/meminfo; "
                "echo '---'; "
                "(docker ps -q --filter name=^lanebox- 2>/dev/null | wc -l) || echo 0"
            )
            try:
                proc = runtime.run_on_node(node, ["sh", "-c", script], timeout=6)
            except Exception as exc:
                base_snap["healthy"] = False
                base_snap["error"] = str(exc)[:200]
                return base_snap
            if proc.returncode != 0:
                base_snap["healthy"] = False
                base_snap["error"] = (proc.stderr or "ssh probe failed").strip()[:200]
                return base_snap
            parts = (proc.stdout or "").split("---")
            try:
                if parts[0].strip():
                    base_snap["mem_available_mb"] = int(parts[0].strip().splitlines()[0])
            except ValueError:
                pass
            try:
                if len(parts) > 1 and parts[1].strip():
                    base_snap["container_count"] = int(parts[1].strip().splitlines()[0])
            except ValueError:
                pass
            return base_snap

        # Local node probe: read OS free RAM + count local containers matching container_prefix.
        base_snap["mem_available_mb"] = _read_local_free_mem_mb(min_mb)
        prefix = str(self.cfg.cluster.container_prefix or "lanebox").strip() or "lanebox"
        try:
            if runtime is not None:
                proc = runtime.run_on_node(node, ["docker", "ps", "-q", "--filter", f"name=^{prefix}-"], timeout=4)
            else:
                proc = subprocess.run(
                    ["docker", "ps", "-q", "--filter", f"name=^{prefix}-"],
                    capture_output=True,
                    text=True,
                    timeout=4,
                    check=False,
                )
            if proc.returncode == 0:
                base_snap["container_count"] = len([ln for ln in (proc.stdout or "").splitlines() if ln.strip()])
        except Exception:
            base_snap["container_count"] = 0
        return base_snap

    def probe_all_nodes(self, runtime: Any = None, *, force_refresh: bool = False) -> dict[str, dict[str, Any]]:
        """Probe all configured cluster nodes with a short TTL cache."""
        with self._lock:
            now = time.monotonic()
            if not force_refresh and self._cache and (now - self._cache_ts) < self.cache_ttl_sec:
                return {k: dict(v) for k, v in self._cache.items()}

        nodes = list(self.cfg.cluster.nodes) or [ClusterNodeConfig(id="node-1")]
        fresh: dict[str, dict[str, Any]] = {}
        for node in nodes:
            fresh[node.id] = self.probe_node(node, runtime=runtime)

        with self._lock:
            self._cache = {k: dict(v) for k, v in fresh.items()}
            self._cache_ts = time.monotonic()
        return fresh

    def select_node(
        self,
        probes: dict[str, dict[str, Any]],
        *,
        preferred_node: str = "",
        force: bool = False,
    ) -> tuple[ClusterNodeConfig | None, str]:
        nodes = list(self.cfg.cluster.nodes) or [ClusterNodeConfig(id="node-1")]
        if preferred_node:
            match = next((n for n in nodes if n.id == preferred_node), None)
            if match is None:
                return None, f"unknown node: {preferred_node}"
            nodes = [match]

        best: ClusterNodeConfig | None = None
        best_score = -10**9
        reasons: list[str] = []
        for n in nodes:
            p = probes.get(n.id) or {}
            if not p.get("healthy", True):
                reasons.append(f"{n.id}: offline")
                continue
            avail = int(p.get("mem_available_mb", self.cfg.cluster.min_free_mem_mb))
            cnt = int(p.get("container_count", 0))
            if not force and avail < self.cfg.cluster.min_free_mem_mb:
                reasons.append(f"{n.id}: low_mem ({avail}MB < {self.cfg.cluster.min_free_mem_mb}MB)")
                continue
            if cnt >= n.max_containers:
                reasons.append(f"{n.id}: full ({cnt}/{n.max_containers})")
                continue
            score = avail - cnt * 512
            if score > best_score:
                best_score = score
                best = n
        if best is None:
            return None, "; ".join(reasons) or "no eligible worker node"
        return best, ""

    def check_wake_memory(
        self,
        node_id: str,
        probes: dict[str, dict[str, Any]],
        *,
        force: bool = False,
    ) -> tuple[bool, str]:
        if force:
            return True, ""
        p = probes.get(node_id) or {}
        if not p.get("healthy", True):
            return False, f"node {node_id} is unreachable"
        avail = int(p.get("mem_available_mb", self.cfg.cluster.min_free_mem_mb))
        if avail < self.cfg.cluster.min_free_mem_mb:
            return (
                False,
                f"node {node_id} free memory {avail}MB is below min_free_mem_mb={self.cfg.cluster.min_free_mem_mb}MB",
            )
        return True, ""
