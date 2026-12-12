"""Periodic background supervisor for container health sync, TTL expiry reaping, and memory alerts."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import threading
from typing import Any

from ..config import LaneBoxConfig
from ..plugins.base import Notifier
from ..plugins.vcs import GitLocalMergeDetector
from ..store.instances_repo import InstancesRepo
from ..store.sqlite_store import SQLiteStore
from .artifact_gc import prune_artifacts
from .lane_lifecycle import _parse_iso
from .runtime_driver import DockerRuntimeDriver
from .scheduler import NodeScheduler


class LaneMonitor:
    """Runs health checks, TTL expiration warnings/cleanup, and low-memory alert checks."""

    def __init__(
        self,
        cfg: LaneBoxConfig,
        store: SQLiteStore,
        instances: InstancesRepo,
        runtime: DockerRuntimeDriver,
        scheduler: NodeScheduler,
        *,
        notifiers: list[Notifier] | None = None,
        merge_detectors: list[Any] | None = None,
        artifacts_root: Path | None = None,
        interval_sec: float = 30.0,
        work_dir: Path | None = None,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.instances = instances
        self.runtime = runtime
        self.scheduler = scheduler
        self.notifiers = list(notifiers or [])
        self.merge_detectors = list(merge_detectors) if merge_detectors else [GitLocalMergeDetector()]
        self.artifacts_root = artifacts_root
        self.interval_sec = max(1.0, float(interval_sec or 30.0))
        self.work_dir = work_dir
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None

    def _emit(
        self,
        *,
        event: str,
        title: str,
        lines: list[str],
        dedup_key: str,
        cooldown_sec: int,
        color: str = "orange",
    ) -> None:
        for n in self.notifiers:
            if not n.is_configured():
                continue
            n.send_event(
                event=event,
                title=title,
                lines=lines,
                dedup_key=dedup_key,
                cooldown_sec=cooldown_sec,
                color=color,
            )

    def run_once(self, *, auto_reap: bool = True, now: datetime | None = None) -> dict[str, Any]:
        """Execute one full monitor sweep across container health, TTLs, and cluster memory."""
        cur_now = now or datetime.now(timezone.utc)
        inst = self.instances.read()
        backend = dict(inst.get("backend") or {})
        frontend = dict(inst.get("frontend") or {})

        abnormal_found: list[str] = []
        ttl_warned: list[str] = []
        reaped: list[str] = []
        low_mem_nodes: list[str] = []

        # 1. Container health sync + backend TTL check
        warn_window = timedelta(hours=self.cfg.notifications.warn_ttl_hours)
        for key, meta in list(backend.items()):
            if not isinstance(meta, dict):
                continue
            svc = str(meta.get("service") or "")
            tag = str(meta.get("tag") or "")
            if not svc or not tag or tag == "baseline":
                continue

            if self.cfg.cluster.auto_teardown_merged and auto_reap and not meta.get("demo_static"):
                wt_raw = str(meta.get("worktree_dir") or "").strip()
                csha = str(meta.get("commit") or "").strip()
                br_name = str(meta.get("branch") or "").strip()
                merged_res: dict[str, Any] = {}
                for det in self.merge_detectors:
                    try:
                        cand = det.is_merged(
                            service=svc,
                            branch=br_name,
                            commit_sha=csha,
                            worktree_dir=wt_raw,
                        )
                    except Exception:
                        cand = {}
                    if isinstance(cand, dict) and cand.get("merged"):
                        merged_res = cand
                        break

                if merged_res.get("merged"):
                    grace_min = int(self.cfg.cluster.merged_grace_minutes or 0)
                    should_reap_now = True
                    if grace_min > 0:
                        merged_at_dt = _parse_iso(str(merged_res.get("merged_at") or "")) or _parse_iso(
                            str(meta.get("merged_detected_at") or "")
                        )
                        if merged_at_dt is None:
                            det_iso = cur_now.isoformat(timespec="seconds")

                            def _mark_detected(doc: dict[str, Any], k: str = key, ts: str = det_iso) -> None:
                                m = (doc.get("backend") or {}).get(k)
                                if isinstance(m, dict) and not m.get("merged_detected_at"):
                                    m["merged_detected_at"] = ts

                            self.instances.update(_mark_detected)
                            should_reap_now = False
                        elif (cur_now - merged_at_dt) < timedelta(minutes=grace_min):
                            if not meta.get("merged_detected_at"):
                                det_iso = merged_at_dt.isoformat(timespec="seconds")

                                def _save_merged_ts(doc: dict[str, Any], k: str = key, ts: str = det_iso) -> None:
                                    m = (doc.get("backend") or {}).get(k)
                                    if isinstance(m, dict):
                                        m["merged_detected_at"] = ts

                                self.instances.update(_save_merged_ts)
                            should_reap_now = False

                    if should_reap_now:
                        sc, _ = self.runtime.teardown_service(
                            svc,
                            tag,
                            operator="system-merge-reaper",
                            work_dir=self.work_dir,
                        )
                        if sc < 400:
                            reaped.append(key)
                            self._emit(
                                event="merged_auto_teardown",
                                title=f"Merged Branch Auto-Teardown · {svc} [{tag}]",
                                lines=[
                                    f"**Service**: `{svc}`",
                                    f"**Lane**: `{tag}`",
                                    f"**Commit**: `{csha}` merged into base branch",
                                ],
                                dedup_key=f"merged_reap:{key}:{csha}",
                                cooldown_sec=86400,
                                color="green",
                            )
                        continue

            exp_str = str(meta.get("expires_at") or "").strip()
            exp_dt = _parse_iso(exp_str)
            if exp_dt is not None and not meta.get("demo_static"):
                if exp_dt <= cur_now:
                    if auto_reap:
                        sc, _ = self.runtime.teardown_service(
                            svc,
                            tag,
                            operator="system-ttl-reaper",
                            work_dir=self.work_dir,
                        )
                        if sc < 400:
                            reaped.append(key)
                            self._emit(
                                event="ttl_expiring",
                                title=f"TTL Expired & Reaped · {svc} [{tag}]",
                                lines=[
                                    f"**Service**: `{svc}`",
                                    f"**Lane**: `{tag}`",
                                    f"**Expired At**: `{exp_str}`",
                                    "**Action**: Container removed automatically by TTL reaper.",
                                ],
                                dedup_key=f"ttl_reap:backend:{key}:{exp_str}",
                                cooldown_sec=86400,
                                color="orange",
                            )
                    continue
                if (exp_dt - cur_now) <= warn_window:
                    ttl_warned.append(key)
                    self._emit(
                        event="ttl_expiring",
                        title=f"TTL Expiring Soon · {svc} [{tag}]",
                        lines=[
                            f"**Service**: `{svc}`",
                            f"**Lane**: `{tag}`",
                            f"**Expires At**: `{exp_str}`",
                            "Use `lanectl renew --tag ...` or Dashboard to extend.",
                        ],
                        dedup_key=f"ttl_warn:backend:{key}:{exp_str}",
                        cooldown_sec=max(3600, self.cfg.notifications.warn_ttl_hours * 3600),
                        color="orange",
                    )

            if meta.get("sleeping") or meta.get("demo_static") or meta.get("log_file"):
                continue

            state = self.runtime.inspect_container_state(svc, tag, meta)
            if not state.get("reachable"):
                continue
            st = str(state.get("status") or "")
            oom = bool(state.get("oom_killed"))
            exit_code = int(state.get("exit_code") or 0)
            if st in {"exited", "dead", "missing"} or oom:
                abnormal_found.append(key)
                label = f"OOMKilled (exit={exit_code})" if oom else f"{st} (exit={exit_code})"

                def _mark_abn(doc: dict[str, Any], k: str = key, msg: str = label) -> None:
                    cur = (doc.get("backend") or {}).get(k)
                    if isinstance(cur, dict):
                        cur["container_status"] = msg
                        cur["failure_snippet"] = f"container detected abnormal by monitor: {msg}"

                self.instances.update(_mark_abn)
                self._emit(
                    event="container_abnormal",
                    title=f"Container Abnormal · {svc} [{tag}]",
                    lines=[
                        f"**Service**: `{svc}`",
                        f"**Lane**: `{tag}`",
                        f"**State**: `{label}`",
                    ],
                    dedup_key=f"abnormal:{key}:{label}",
                    cooldown_sec=3600,
                    color="red",
                )

        # 2. Frontend TTL check
        for tag, fmeta in list(frontend.items()):
            if not isinstance(fmeta, dict) or not tag or tag == "baseline":
                continue
            exp_str = str(fmeta.get("expires_at") or "").strip()
            exp_dt = _parse_iso(exp_str)
            if exp_dt is None:
                continue
            if exp_dt <= cur_now and auto_reap:
                def _rm_fe(doc: dict[str, Any], t: str = tag) -> None:
                    (doc.get("frontend") or {}).pop(t, None)

                self.instances.update(_rm_fe)
                if self.work_dir is not None:
                    wroot = self.work_dir.resolve()
                    fe_dir = (wroot / "frontends" / tag).resolve()
                    try:
                        fe_dir.relative_to(wroot)
                        if fe_dir.is_dir():
                            shutil.rmtree(fe_dir, ignore_errors=True)
                    except ValueError:
                        pass
                reaped.append(f"frontend:{tag}")
                self.store.record_audit("system-ttl-reaper", "frontend_ttl_reap", target=tag, tag=tag)
            elif (exp_dt - cur_now) <= warn_window:
                ttl_warned.append(f"frontend:{tag}")
                self._emit(
                    event="ttl_expiring",
                    title=f"Frontend TTL Expiring Soon · [{tag}]",
                    lines=[f"**Lane**: `{tag}`", f"**Expires At**: `{exp_str}`"],
                    dedup_key=f"ttl_warn:frontend:{tag}:{exp_str}",
                    cooldown_sec=max(3600, self.cfg.notifications.warn_ttl_hours * 3600),
                    color="orange",
                )

        # 3. Node memory check
        probes = self.scheduler.probe_all_nodes(self.runtime, force_refresh=True)
        for nid, snap in probes.items():
            if snap.get("healthy") and int(snap.get("mem_available_mb", 0)) < self.cfg.cluster.min_free_mem_mb:
                low_mem_nodes.append(nid)
                self._emit(
                    event="host_resource_low",
                    title=f"Low Free Memory on {nid}",
                    lines=[
                        f"**Node**: `{nid}` ({snap.get('ip')})",
                        f"**Available RAM**: {snap.get('mem_available_mb')} MB (threshold: {self.cfg.cluster.min_free_mem_mb} MB)",
                        f"**Containers**: {snap.get('container_count')}/{snap.get('max_containers')}",
                    ],
                    dedup_key=f"host_mem_low:{nid}",
                    cooldown_sec=self.cfg.notifications.resource_cooldown_sec,
                    color="orange",
                )

        gc_summary: dict[str, Any] = {"ok": True, "removed": [], "freed_bytes": 0, "remaining_bytes": 0}
        art_root = self.artifacts_root or ((self.work_dir / "artifacts") if self.work_dir and (self.work_dir / "artifacts").is_dir() else None)
        if auto_reap and art_root is not None and art_root.is_dir():
            active_inst = self.instances.read()
            active_paths = [
                str(m.get("artifact_path") or "")
                for m in (active_inst.get("backend") or {}).values()
                if isinstance(m, dict) and m.get("artifact_path")
            ]
            gc_summary = prune_artifacts(
                art_root,
                active_paths=active_paths,
                max_per_service=self.cfg.cluster.artifact_max_per_service,
                max_total_mb=self.cfg.cluster.artifact_max_total_mb,
            )

        return {
            "abnormal": abnormal_found,
            "ttl_warned": ttl_warned,
            "reaped": reaped,
            "low_mem_nodes": low_mem_nodes,
            "gc": gc_summary,
        }

    def _loop(self) -> None:
        while not self._stop_evt.wait(self.interval_sec):
            try:
                self.run_once(auto_reap=True)
            except Exception:
                continue

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, name="lanebox-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)
