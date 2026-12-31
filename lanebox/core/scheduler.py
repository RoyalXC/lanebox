"""Multi-node memory-aware container scheduler and live resource probing."""

from __future__ import annotations

from collections.abc import Callable
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

from ..config import ClusterNodeConfig, LaneBoxConfig

_MEM_AVAIL_RE = re.compile(r"^MemAvailable:\s*(\d+)\s*kB", re.M)
_MEM_TOTAL_RE = re.compile(r"^MemTotal:\s*(\d+)\s*kB", re.M)
_SWAP_TOTAL_RE = re.compile(r"^SwapTotal:\s*(\d+)(?:\s*kB)?", re.M)
_SWAP_FREE_RE = re.compile(r"^SwapFree:\s*(\d+)(?:\s*kB)?", re.M)
_VM_PAGE_SIZE_RE = re.compile(r"page size of (\d+) bytes", re.I)
_VM_STAT_LINE_RE = re.compile(r"^Pages\s+(free|inactive|speculative):\s*(\d+)", re.M)

_PROC_MEMINFO = Path("/proc/meminfo")
_PROC_STAT = Path("/proc/stat")
_PROC_LOADAVG = Path("/proc/loadavg")

_CPU_FIRST_SAMPLE_DELAY_SEC = 0.1
_CPU_STAT_LOCK = threading.Lock()
# (source_key, total_jiffies, idle_jiffies, last_percent)
_LAST_CPU_STAT: tuple[str, int, int, float] | None = None


def _reset_cpu_stat_cache() -> None:
    """Clear the cached `/proc/stat` CPU sample (used by tests)."""
    global _LAST_CPU_STAT
    with _CPU_STAT_LOCK:
        _LAST_CPU_STAT = None


def _parse_proc_stat_cpu(text: str) -> tuple[int, int] | None:
    """Parse aggregate `cpu ` jiffies as `(total, idle_all)` from `/proc/stat` text."""
    for line in text.splitlines():
        parts = line.split()
        if not parts or parts[0] != "cpu":
            continue
        if len(parts) < 5:
            return None
        try:
            vals = [int(x) for x in parts[1:9]]
        except ValueError:
            return None
        if any(v < 0 for v in vals):
            return None
        idle_all = vals[3] + (vals[4] if len(vals) > 4 else 0)
        return (sum(vals), idle_all)
    return None


def _calc_cpu_percent(prev: tuple[int, int], cur: tuple[int, int]) -> float | None:
    d_total = cur[0] - prev[0]
    d_idle = cur[1] - prev[1]
    if d_total <= 0:
        return None
    busy = max(0, min(d_total, d_total - max(0, d_idle)))
    return round(busy * 100.0 / d_total, 1)


def _read_proc_stat_sample(stat_path: Path) -> tuple[int, int] | None:
    if not stat_path.is_file():
        return None
    try:
        return _parse_proc_stat_cpu(stat_path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None


def _read_local_cpu_percent(
    *,
    stat_path: Path | None = None,
    sample_delay_sec: float | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    read_stat_fn: Callable[[], tuple[int, int] | None] | None = None,
) -> float:
    """Read host CPU usage percentage using cached `/proc/stat` deltas when available."""
    global _LAST_CPU_STAT
    path = stat_path if stat_path is not None else _PROC_STAT
    source_key = f"<injected:{id(read_stat_fn)}>" if read_stat_fn is not None else str(path)
    reader = read_stat_fn if read_stat_fn is not None else (lambda: _read_proc_stat_sample(path))
    delay = _CPU_FIRST_SAMPLE_DELAY_SEC if sample_delay_sec is None else max(0.0, float(sample_delay_sec))
    sleeper = sleep_fn if sleep_fn is not None else time.sleep

    with _CPU_STAT_LOCK:
        cached = _LAST_CPU_STAT if (_LAST_CPU_STAT is not None and _LAST_CPU_STAT[0] == source_key) else None

    if cached is not None:
        cur = reader()
        if cur is None:
            return 0.0
        with _CPU_STAT_LOCK:
            latest = (
                _LAST_CPU_STAT
                if (_LAST_CPU_STAT is not None and _LAST_CPU_STAT[0] == source_key)
                else cached
            )
            _, prev_total, prev_idle, prev_pct = latest
            if cur[0] > prev_total:
                pct = _calc_cpu_percent((prev_total, prev_idle), cur)
                pct_val = 0.0 if pct is None else pct
                _LAST_CPU_STAT = (source_key, cur[0], cur[1], pct_val)
                return pct_val
            if cur[0] == prev_total:
                return prev_pct
            _LAST_CPU_STAT = (source_key, cur[0], cur[1], 0.0)
            return 0.0

    first = reader()
    if first is None:
        return 0.0
    if delay > 0:
        sleeper(delay)
    second = reader()
    if second is None:
        with _CPU_STAT_LOCK:
            _LAST_CPU_STAT = (source_key, first[0], first[1], 0.0)
        return 0.0
    pct = _calc_cpu_percent(first, second)
    pct_val = 0.0 if pct is None else pct
    with _CPU_STAT_LOCK:
        _LAST_CPU_STAT = (source_key, second[0], second[1], pct_val)
    return pct_val


def _parse_loadavg_text(text: str) -> tuple[float, float, float]:
    parts = text.split()
    out: list[float] = []
    for idx in range(3):
        if idx >= len(parts):
            out.append(0.0)
            continue
        try:
            val = float(parts[idx])
            out.append(max(0.0, round(val, 2)) if math.isfinite(val) else 0.0)
        except ValueError:
            out.append(0.0)
    return (out[0], out[1], out[2])


def _read_local_loadavg(loadavg_path: Path | None = None) -> tuple[float, float, float]:
    try:
        vals = os.getloadavg()
        out: list[float] = []
        for idx in range(3):
            raw = float(vals[idx])
            out.append(max(0.0, round(raw, 2)) if math.isfinite(raw) else 0.0)
        return (out[0], out[1], out[2])
    except (AttributeError, OSError, ValueError, IndexError):
        pass

    path = loadavg_path if loadavg_path is not None else _PROC_LOADAVG
    if path.is_file():
        try:
            return _parse_loadavg_text(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            pass
    return (0.0, 0.0, 0.0)


def _read_local_disk_usage(disk_path: str | os.PathLike[str] | None = "/") -> tuple[float, float, float]:
    target = "/"
    if disk_path:
        cand = os.fspath(disk_path).strip()
        if cand and Path(cand).exists():
            target = cand
    candidates = (target, "/") if target != "/" else ("/",)
    for probe_target in candidates:
        try:
            du = shutil.disk_usage(probe_target)
            return (
                round(du.total / (1024**3), 1),
                round(du.used / (1024**3), 1),
                round(du.free / (1024**3), 1),
            )
        except OSError:
            continue
    return (0.0, 0.0, 0.0)


def _read_local_free_mem_mb(fallback_mb: int) -> int:
    return int(_read_local_system_metrics(fallback_mb)["mem_available_mb"])


def _read_local_system_metrics(
    fallback_avail_mb: int = 0,
    disk_path: str | os.PathLike[str] | None = "/",
) -> dict[str, Any]:
    mem_avail_mb = int(fallback_avail_mb)
    mem_total_mb = 0
    swap_total_mb = 0
    swap_free_mb = 0
    swap_used_mb = 0
    if _PROC_MEMINFO.is_file():
        try:
            text = _PROC_MEMINFO.read_text(encoding="utf-8", errors="replace")
            m_avail = _MEM_AVAIL_RE.search(text)
            if m_avail:
                mem_avail_mb = max(0, int(m_avail.group(1)) // 1024)
            m_tot = _MEM_TOTAL_RE.search(text)
            if m_tot:
                mem_total_mb = max(0, int(m_tot.group(1)) // 1024)
            m_swap_tot = _SWAP_TOTAL_RE.search(text)
            if m_swap_tot:
                swap_total_mb = max(0, int(m_swap_tot.group(1)) // 1024)
            m_swap_free = _SWAP_FREE_RE.search(text)
            if m_swap_free:
                swap_free_mb = max(0, int(m_swap_free.group(1)) // 1024)
            swap_used_mb = max(0, swap_total_mb - swap_free_mb)
        except OSError:
            pass
    elif sys.platform == "darwin":
        try:
            vm = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=3, check=False)
            if vm.returncode == 0 and vm.stdout:
                ps_m = _VM_PAGE_SIZE_RE.search(vm.stdout)
                page_size = int(ps_m.group(1)) if ps_m else 4096
                pages = sum(int(m.group(2)) for m in _VM_STAT_LINE_RE.finditer(vm.stdout))
                if pages > 0:
                    mem_avail_mb = max(0, (pages * page_size) // (1024 * 1024))
        except Exception:
            pass
        try:
            hw = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=2, check=False)
            if hw.returncode == 0 and hw.stdout.strip().isdigit():
                mem_total_mb = max(0, int(hw.stdout.strip()) // (1024 * 1024))
        except Exception:
            pass

    disk_total_gb, disk_used_gb, disk_free_gb = _read_local_disk_usage(disk_path)
    cpu_cores = os.cpu_count() or 1
    load1, load5, load15 = _read_local_loadavg()
    cpu_percent = _read_local_cpu_percent()

    return {
        "mem_available_mb": mem_avail_mb,
        "mem_total_mb": mem_total_mb,
        "swap_total_mb": swap_total_mb,
        "swap_free_mb": swap_free_mb,
        "swap_used_mb": swap_used_mb,
        "disk_total_gb": disk_total_gb,
        "disk_used_gb": disk_used_gb,
        "disk_free_gb": disk_free_gb,
        "cpu_cores": cpu_cores,
        "cpu_percent": cpu_percent,
        "load1": load1,
        "load5": load5,
        "load15": load15,
    }


def _build_remote_probe_script(prefix: str, disk_path: str = "/") -> str:
    disk_target = str(disk_path or "/").strip() or "/"
    if disk_target == "/":
        disk_cmd = "df -Pk / 2>/dev/null | awk 'NR==2{print $2,$3,$4}'"
    else:
        q_disk = shlex.quote(disk_target)
        disk_cmd = (
            f"_d={q_disk}; [ -e \"$_d\" ] || _d=/; "
            "(df -Pk \"$_d\" 2>/dev/null || df -Pk / 2>/dev/null) | awk 'NR==2{print $2,$3,$4}'"
        )
    cpu_cmd = (
        "(LC_ALL=C awk '/^cpu /{t=0; for(i=2;i<=9 && i<=NF;i++) t+=$i; printf \"%.0f %.0f\\n\", t, $5+$6; exit}' /proc/stat; "
        "sleep 0.1 2>/dev/null || sleep 1; "
        "LC_ALL=C awk '/^cpu /{t=0; for(i=2;i<=9 && i<=NF;i++) t+=$i; printf \"%.0f %.0f\\n\", t, $5+$6; exit}' /proc/stat) 2>/dev/null "
        "| LC_ALL=C awk 'NR==1{t1=$1;i1=$2} NR==2{dt=$1-t1; di=$2-i1; "
        "if(dt>0){b=dt-(di>0?di:0); if(b<0) b=0; if(b>dt) b=dt; printf \"%.1f\\n\", b*100.0/dt} "
        "else print \"0.0\"} END{if(NR<2) print \"0.0\"}'"
    )
    return (
        "awk '/^MemAvailable:/{print int($2/1024)}' /proc/meminfo 2>/dev/null; "
        "echo '---'; "
        f"(docker ps -q --filter name=^{prefix}- 2>/dev/null | wc -l) || echo 0; "
        "echo '---'; "
        "awk '/^MemTotal:/{print int($2/1024)}' /proc/meminfo 2>/dev/null; "
        "echo '---'; "
        f"{disk_cmd}; "
        "echo '---'; "
        "(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN 2>/dev/null || echo 1); "
        "echo '---'; "
        "(awk '{print $1,$2,$3}' /proc/loadavg 2>/dev/null || echo '0 0 0'); "
        "echo '---'; "
        "(awk '/^SwapTotal:/{t=int($2/1024)} /^SwapFree:/{f=int($2/1024)} "
        "END{u=t-f; if(u<0) u=0; print t+0, f+0, u+0}' /proc/meminfo 2>/dev/null || echo '0 0 0'); "
        "echo '---'; "
        f"{cpu_cmd}"
    )


def _parse_remote_probe_output(stdout: str, snap: dict[str, Any]) -> dict[str, Any]:
    parts = (stdout or "").split("---")
    try:
        if parts[0].strip():
            snap["mem_available_mb"] = max(0, int(parts[0].strip().splitlines()[0]))
    except ValueError:
        pass
    try:
        if len(parts) > 1 and parts[1].strip():
            snap["container_count"] = max(0, int(parts[1].strip().splitlines()[0]))
    except ValueError:
        pass
    try:
        if len(parts) > 2 and parts[2].strip():
            snap["mem_total_mb"] = max(0, int(parts[2].strip().splitlines()[0]))
    except ValueError:
        pass
    try:
        if len(parts) > 3 and parts[3].strip():
            cols = parts[3].strip().splitlines()[0].split()
            if len(cols) >= 3:
                kb_per_gb = 1024.0 * 1024.0
                snap["disk_total_gb"] = max(0.0, round(int(cols[0]) / kb_per_gb, 1))
                snap["disk_used_gb"] = max(0.0, round(int(cols[1]) / kb_per_gb, 1))
                snap["disk_free_gb"] = max(0.0, round(int(cols[2]) / kb_per_gb, 1))
    except (ValueError, IndexError):
        pass
    try:
        if len(parts) > 4 and parts[4].strip():
            snap["cpu_cores"] = max(1, int(parts[4].strip().splitlines()[0]))
    except ValueError:
        pass
    if len(parts) > 5 and parts[5].strip():
        load1, load5, load15 = _parse_loadavg_text(parts[5].strip().splitlines()[0])
        snap["load1"] = load1
        snap["load5"] = load5
        snap["load15"] = load15
    if len(parts) > 6 and parts[6].strip():
        cols = parts[6].strip().splitlines()[0].split()
        if cols:
            swap_total_mb = snap["swap_total_mb"]
            swap_free_mb = snap["swap_free_mb"]
            try:
                swap_total_mb = max(0, int(cols[0]))
            except ValueError:
                pass
            if len(cols) >= 2:
                try:
                    swap_free_mb = max(0, int(cols[1]))
                except ValueError:
                    pass
            swap_used_mb = max(0, swap_total_mb - swap_free_mb)
            if len(cols) >= 3:
                try:
                    swap_used_mb = max(0, int(cols[2]))
                except ValueError:
                    swap_used_mb = max(0, swap_total_mb - swap_free_mb)
            snap["swap_total_mb"] = swap_total_mb
            snap["swap_free_mb"] = swap_free_mb
            snap["swap_used_mb"] = swap_used_mb
    if len(parts) > 7 and parts[7].strip():
        try:
            raw_cpu = float(parts[7].strip().splitlines()[0])
            if math.isfinite(raw_cpu):
                snap["cpu_percent"] = round(min(100.0, max(0.0, raw_cpu)), 1)
        except ValueError:
            pass
    return snap


class NodeScheduler:
    """Selects worker nodes based on live free memory, container headroom, and optional pin."""

    def __init__(
        self,
        cfg: LaneBoxConfig,
        *,
        cache_ttl_sec: float = 15.0,
        disk_path: str | os.PathLike[str] | None = None,
    ) -> None:
        self.cfg = cfg
        self.cache_ttl_sec = float(cache_ttl_sec)
        self._disk_path = os.fspath(disk_path).strip() if disk_path else ""
        self._lock = threading.Lock()
        self._cache: dict[str, dict[str, Any]] = {}
        self._cache_ts: float = 0.0

    def _resolve_disk_path(self) -> str:
        if self._disk_path:
            return self._disk_path
        proj_work_dir = str(getattr(getattr(self.cfg, "project", None), "work_dir", "") or "").strip()
        return proj_work_dir or "/"

    def probe_node(self, node: ClusterNodeConfig, runtime: Any = None) -> dict[str, Any]:
        """Collect free memory (MB), host telemetry, and running container count for one node."""
        min_mb = self.cfg.cluster.min_free_mem_mb
        prefix = str(self.cfg.cluster.container_prefix or "lanebox").strip() or "lanebox"
        disk_path = self._resolve_disk_path()
        base_snap: dict[str, Any] = {
            "node_id": node.id,
            "mode": node.mode,
            "ip": node.ip,
            "healthy": True,
            "mem_available_mb": min_mb,
            "mem_total_mb": 0,
            "swap_total_mb": 0,
            "swap_free_mb": 0,
            "swap_used_mb": 0,
            "disk_total_gb": 0.0,
            "disk_used_gb": 0.0,
            "disk_free_gb": 0.0,
            "cpu_cores": 1,
            "cpu_percent": 0.0,
            "load1": 0.0,
            "load5": 0.0,
            "load15": 0.0,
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
            script = _build_remote_probe_script(prefix, disk_path=disk_path)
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
            return _parse_remote_probe_output(proc.stdout or "", base_snap)

        # Local node probe: read OS memory, swap, disk, CPU, load & matching container count.
        base_snap.update(_read_local_system_metrics(min_mb, disk_path=disk_path))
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
