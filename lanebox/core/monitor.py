"""Periodic background supervisor for container health sync, TTL expiry reaping, and memory alerts."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
import shutil
import subprocess
import threading
from typing import Any

from ..config import LaneBoxConfig
from ..plugins.base import Notifier
from ..plugins.vcs import GitLocalMergeDetector, GitSSHMergeDetector
from ..store.instances_repo import InstancesRepo
from ..store.sqlite_store import SQLiteStore
from .artifact_gc import prune_artifacts
from .frontend_paths import FRONTEND_TAG_RE, frontend_version_path
from .lane_lifecycle import _parse_iso
from .runtime_driver import DockerRuntimeDriver
from .scheduler import NodeScheduler

logger = logging.getLogger(__name__)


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
        merge_dry_run: bool = False,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.instances = instances
        self.runtime = runtime
        self.scheduler = scheduler
        self.notifiers = list(notifiers or [])
        self.merge_detectors = list(merge_detectors) if merge_detectors is not None else [GitLocalMergeDetector()]
        self.artifacts_root = artifacts_root
        self.interval_sec = max(1.0, float(interval_sec or 30.0))
        self.work_dir = work_dir
        self.merge_dry_run = bool(merge_dry_run)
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
                ssh_detectors = [det for det in self.merge_detectors if isinstance(det, GitSSHMergeDetector)]
                ssh_detector = bool(ssh_detectors)
                csha = str(meta.get("deployed_commit_sha") if ssh_detector else meta.get("commit") or "").strip()
                br_name = str(meta.get("branch") or "").strip()
                merged_res: dict[str, Any] = {}
                detectors_to_run = ssh_detectors if ssh_detector else self.merge_detectors
                for det in detectors_to_run:
                    try:
                        cand = det.is_merged(
                            service=svc,
                            branch=br_name,
                            commit_sha=csha,
                            worktree_dir=wt_raw,
                        )
                    except Exception as exc:
                        logger.warning("merge detector failed service=%s detector=%s error=%s", svc, getattr(det, "name", "unknown"), type(exc).__name__)
                        cand = {}
                    if isinstance(cand, dict) and cand.get("reason") and not cand.get("merged"):
                        logger.info("merge check inconclusive service=%s detector=%s reason=%s", svc, getattr(det, "name", "unknown"), cand.get("reason"))
                    if (
                        isinstance(cand, dict)
                        and cand.get("merged")
                        and (not ssh_detector or cand.get("source") == "git_ssh")
                    ):
                        merged_res = cand
                        break

                if ssh_detector and not merged_res and (meta.get("merged_detected_at") or meta.get("merged_detected_deployment_id")):
                    scanned_deployment_id = f"{csha}:{meta.get('deployed_at') or ''}"

                    def _clear_stale_confirmation(doc: dict[str, Any], k: str = key, did: str = scanned_deployment_id) -> None:
                        current = (doc.get("backend") or {}).get(k)
                        if not isinstance(current, dict):
                            return
                        current_id = f"{str(current.get('deployed_commit_sha') or '').strip()}:{current.get('deployed_at') or ''}"
                        if current_id == did:
                            current.pop("merged_detected_at", None)
                            current.pop("merged_detected_deployment_id", None)

                    self.instances.update(_clear_stale_confirmation)

                if merged_res.get("merged"):
                    grace_min = int(self.cfg.cluster.merged_grace_minutes or 0)
                    deployment_id = f"{csha}:{meta.get('deployed_at') or ''}"
                    should_reap_now = True
                    if grace_min > 0:
                        stored_id = str(meta.get("merged_detected_deployment_id") or "")
                        merged_at_dt = None if merged_res.get("source") == "git_ssh" else _parse_iso(str(merged_res.get("merged_at") or ""))
                        if stored_id == deployment_id:
                            merged_at_dt = merged_at_dt or _parse_iso(str(meta.get("merged_detected_at") or ""))
                        if merged_at_dt is None:
                            det_iso = cur_now.isoformat(timespec="seconds")

                            def _mark_detected(doc: dict[str, Any], k: str = key, ts: str = det_iso, did: str = deployment_id) -> None:
                                m = (doc.get("backend") or {}).get(k)
                                if isinstance(m, dict) and str(m.get("deployed_commit_sha") if ssh_detector else m.get("commit") or "").strip() == csha:
                                    m["merged_detected_at"] = ts
                                    m["merged_detected_deployment_id"] = did

                            self.instances.update(_mark_detected)
                            should_reap_now = False
                        elif (cur_now - merged_at_dt) < timedelta(minutes=grace_min):
                            if not meta.get("merged_detected_at"):
                                det_iso = merged_at_dt.isoformat(timespec="seconds")

                                def _save_merged_ts(doc: dict[str, Any], k: str = key, ts: str = det_iso) -> None:
                                    m = (doc.get("backend") or {}).get(k)
                                    if isinstance(m, dict):
                                        m["merged_detected_at"] = ts
                                        m["merged_detected_deployment_id"] = deployment_id

                                self.instances.update(_save_merged_ts)
                            should_reap_now = False

                    if self.merge_dry_run:
                        logger.info("merge dry-run candidate service=%s tag=%s sha=%s", svc, tag, csha[:12])
                        should_reap_now = False
                    if should_reap_now:
                        # Re-read immediately before teardown so a redeploy cannot inherit an old confirmation.
                        latest = (self.instances.read().get("backend") or {}).get(key)
                        latest_sha = str((latest or {}).get("deployed_commit_sha") if ssh_detector else (latest or {}).get("commit") or "").strip()
                        latest_id = f"{latest_sha}:{(latest or {}).get('deployed_at') or ''}"
                        if not isinstance(latest, dict) or latest_id != deployment_id:
                            logger.info("merge teardown cancelled after deployment changed service=%s tag=%s", svc, tag)
                            continue
                        sc, _ = self.runtime.teardown_service(
                            svc,
                            tag,
                            operator="system-merge-reaper",
                            work_dir=self.work_dir,
                            expected_metadata=meta,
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
        frontend_merge_handled: set[str] = set()
        ssh_detectors = [det for det in self.merge_detectors if isinstance(det, GitSSHMergeDetector)]
        if self.cfg.cluster.auto_teardown_merged and auto_reap and ssh_detectors:
            # Frontend state is keyed by lane tag, so include service in every confirmation
            # identity and only use the explicit SSH repository map for that service.
            for tag, meta in list(frontend.items()):
                if not isinstance(meta, dict) or not tag or tag == "baseline" or meta.get("demo_static"):
                    continue
                service = str(meta.get("service") or "").strip()
                sha = str(meta.get("deployed_commit_sha") or "").strip().lower()
                deployed_at = str(meta.get("deployed_at") or "")
                deployment_id = f"{service}:{tag}:{sha}:{meta.get('deployment_id') or deployed_at}"
                if not service or not FRONTEND_TAG_RE.fullmatch(tag) or not sha or len(sha) != 40:
                    continue

                # Metadata is not a path trust boundary. A deployment must still point at
                # the full SHA currently checked out in its deployment worktree.
                worktree = str(meta.get("worktree_dir") or "").strip()
                try:
                    head = subprocess.run(
                        ["git", "-C", worktree, "rev-parse", "--verify", "HEAD^{commit}"],
                        capture_output=True, text=True, timeout=10, check=False,
                    ) if worktree else None
                except (OSError, subprocess.TimeoutExpired):
                    head = None
                if head is None or head.returncode != 0 or head.stdout.strip().lower() != sha:
                    if meta.get("merged_detected_deployment_id"):
                        def clear_conflicted_frontend(doc: dict[str, Any], t: str = tag, did: str = deployment_id) -> None:
                            current = (doc.get("frontend") or {}).get(t)
                            current_id = (f"{current.get('service', '')}:{t}:{current.get('deployed_commit_sha', '')}:"
                                          f"{current.get('deployment_id') or current.get('deployed_at', '')}") if isinstance(current, dict) else ""
                            if current_id == did:
                                current.pop("merged_detected_at", None)
                                current.pop("merged_detected_deployment_id", None)
                        self.instances.update(clear_conflicted_frontend)
                    continue
                merged_res: dict[str, Any] = {}
                for detector in ssh_detectors:
                    try:
                        candidate = detector.is_merged(
                            service=service, branch=str(meta.get("branch") or ""),
                            commit_sha=sha, worktree_dir=str(meta.get("worktree_dir") or ""),
                        )
                    except Exception as exc:
                        logger.warning("frontend merge detector failed service=%s error=%s", service, type(exc).__name__)
                        candidate = {}
                    if isinstance(candidate, dict) and candidate.get("merged") and candidate.get("source") == "git_ssh":
                        merged_res = candidate
                        break
                if not merged_res:
                    if meta.get("merged_detected_deployment_id"):
                        def clear_frontend(doc: dict[str, Any], t: str = tag, did: str = deployment_id) -> None:
                            current = (doc.get("frontend") or {}).get(t)
                            current_id = (f"{current.get('service', '')}:{t}:{current.get('deployed_commit_sha', '')}:"
                                          f"{current.get('deployment_id') or current.get('deployed_at', '')}") if isinstance(current, dict) else ""
                            if current_id == did:
                                current.pop("merged_detected_at", None)
                                current.pop("merged_detected_deployment_id", None)
                        self.instances.update(clear_frontend)
                    continue

                # Do not let stale TTL snapshot cleanup bypass merge cleanup's job,
                # identity or output guards (or re-delete a newly deployed frontend).
                frontend_merge_handled.add(tag)
                stored_id = str(meta.get("merged_detected_deployment_id") or "")
                detected_at = _parse_iso(str(meta.get("merged_detected_at") or "")) if stored_id == deployment_id else None
                if detected_at is None:
                    detected_at = cur_now
                    detected_iso = cur_now.isoformat(timespec="seconds")
                    def mark_frontend(doc: dict[str, Any], t: str = tag, did: str = deployment_id, ts: str = detected_iso) -> None:
                        current = (doc.get("frontend") or {}).get(t)
                        current_id = (f"{current.get('service', '')}:{t}:{current.get('deployed_commit_sha', '')}:"
                                      f"{current.get('deployment_id') or current.get('deployed_at', '')}") if isinstance(current, dict) else ""
                        if current_id == did:
                            current["merged_detected_at"] = ts
                            current["merged_detected_deployment_id"] = did
                    self.instances.update(mark_frontend)
                grace_minutes = max(0, int(self.cfg.cluster.merged_grace_minutes or 0))
                if self.merge_dry_run or (grace_minutes > 0 and cur_now - detected_at < timedelta(minutes=grace_minutes)):
                    continue
                # Validate the configured root and remove output before unregistering. If
                # deletion fails, keep the registration and record a failed audit result.
                removed: dict[str, Any] = {}
                failure: list[str] = []
                def remove_frontend(doc: dict[str, Any], t: str = tag, did: str = deployment_id) -> None:
                    current = (doc.get("frontend") or {}).get(t)
                    current_id = (f"{current.get('service', '')}:{t}:{current.get('deployed_commit_sha', '')}:"
                                  f"{current.get('deployment_id') or current.get('deployed_at', '')}") if isinstance(current, dict) else ""
                    if current_id != did or current.get("merged_detected_deployment_id") != did:
                        return
                    try:
                        latest_head = subprocess.run(
                            ["git", "-C", str(current.get("worktree_dir") or ""), "rev-parse", "--verify", "HEAD^{commit}"],
                            capture_output=True, text=True, timeout=10, check=False,
                        )
                    except (OSError, subprocess.TimeoutExpired):
                        return
                    if latest_head.returncode != 0 or latest_head.stdout.strip().lower() != sha:
                        return
                    service_cfg = self.cfg.frontend_services.get(service)
                    if service_cfg is None:
                        failure.append("frontend_service_not_configured")
                        return
                    try:
                        target = frontend_version_path(self.work_dir or Path.cwd(), service_cfg, t)
                        root = target.parent.resolve()
                        if target.is_symlink():
                            raise ValueError("frontend_output_is_symlink")
                        resolved_target = target.resolve(strict=False)
                        try:
                            resolved_target.relative_to(root)
                        except ValueError as exc:
                            raise ValueError("frontend_output_outside_configured_root") from exc
                        try:
                            recorded_dist = Path(str(current.get("dist_path") or "")).resolve(strict=False)
                        except ValueError as exc:
                            raise ValueError("frontend_output_path_invalid") from exc
                        if not current.get("dist_path") or recorded_dist != resolved_target:
                            raise ValueError("frontend_output_path_mismatch")
                        shared = any(
                            key != t and isinstance(other, dict) and other.get("dist_path")
                            and Path(str(other.get("dist_path"))).resolve(strict=False) == resolved_target
                            for key, other in (doc.get("frontend") or {}).items()
                        )
                        if shared:
                            raise ValueError("frontend_output_is_shared")
                        if target.exists():
                            if not target.is_dir():
                                raise ValueError("frontend_output_not_directory")
                            shutil.rmtree(target)
                    except (OSError, ValueError, RuntimeError) as exc:
                        failure.append(str(exc) if isinstance(exc, ValueError) else f"frontend_output_cleanup_failed:{type(exc).__name__}")
                        return
                    removed.update(current)
                    (doc.get("frontend") or {}).pop(t, None)
                try:
                    active_job_absent, _ = self.store.run_if_no_active_job(
                        kind="frontend", service=service, tag=tag,
                        operation=lambda: self.instances.update(remove_frontend),
                    )
                except Exception as exc:
                    removed.clear()
                    failure.append(f"frontend_reap_state_update_failed:{type(exc).__name__}")
                    active_job_absent = True
                if not active_job_absent:
                    continue
                if not removed:
                    if failure:
                        reason = failure[0][:300]
                        logger.error("frontend merge cleanup failed service=%s tag=%s reason=%s", service, tag, reason)
                        self.store.record_audit("system-merge-reaper", "frontend_merge_teardown", target=service,
                                                tag=tag, result="failed", detail=f"commit={sha} reason={reason}")
                    continue
                self.store.record_audit("system-merge-reaper", "frontend_merge_teardown", target=service, tag=tag,
                                        detail=f"commit={sha}")
                reaped.append(f"frontend:{service}:{tag}")

        for tag, fmeta in list(frontend.items()):
            if not isinstance(fmeta, dict) or not tag or tag == "baseline":
                continue
            if tag in frontend_merge_handled:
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
