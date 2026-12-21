"""Asynchronous deployment queue and lifecycle state machine (`queued` -> `running` -> terminal)."""

from __future__ import annotations

from http import HTTPStatus
import secrets
import threading
from typing import Any, Callable

from ..config import JVM_MEM_RE, LaneBoxConfig, default_xmx_for_service
from ..plugins.base import Notifier
from ..store.sqlite_store import SQLiteStore
from .deploy_worker import validate_branch_name
from .git_inspector import normalize_tag


class DeployPipeline:
    """Manages build/deploy job queueing, conflict policies (`queue|reject|supersede`), and alerts."""

    def __init__(
        self,
        cfg: LaneBoxConfig,
        store: SQLiteStore,
        *,
        notifiers: list[Notifier] | None = None,
        worker_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.notifiers = list(notifiers or [])
        self._worker_fn = worker_fn
        self._lock = threading.Lock()

    def submit(
        self,
        *,
        kind: str,
        service: str,
        branch: str,
        tag: str = "",
        operator: str,
        node_id: str = "",
        if_running: str = "queue",
        jvm_xmx: str = "",
        force_clean: bool = False,
        force_mem: bool = False,
        allow_main: bool = False,
        allow_baseline: bool = False,
        run_async: bool = True,
        options: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        if kind == "backend" and self.cfg.backend_services and service not in self.cfg.backend_services:
            return int(HTTPStatus.BAD_REQUEST), {"error": f"unknown backend service: {service}"}
        if kind == "frontend" and self.cfg.frontend_services and service not in self.cfg.frontend_services:
            return int(HTTPStatus.BAD_REQUEST), {"error": f"unknown frontend service: {service}"}
        if if_running not in ("queue", "reject", "supersede"):
            return int(HTTPStatus.BAD_REQUEST), {"error": f"invalid if_running policy: {if_running}"}

        ok_br, err_br = validate_branch_name(branch, allow_main=allow_main)
        if not ok_br:
            return int(HTTPStatus.BAD_REQUEST), {"error": err_br}
        try:
            clean_tag = normalize_tag(tag or branch)
        except ValueError as exc:
            return int(HTTPStatus.BAD_REQUEST), {"error": str(exc)}
        if clean_tag == "baseline" and not (allow_baseline and kind == "frontend"):
            return int(HTTPStatus.BAD_REQUEST), {"error": "tag 'baseline' is protected"}

        eff_xmx = (jvm_xmx or "").strip() or (default_xmx_for_service(self.cfg, service) if kind == "backend" else "")
        if kind == "backend" and eff_xmx and not JVM_MEM_RE.fullmatch(eff_xmx):
            return int(HTTPStatus.BAD_REQUEST), {"error": f"invalid jvm_xmx: {eff_xmx!r}"}

        with self._lock:
            active = [
                j
                for j in self.store.list_jobs(limit=100)
                if j["kind"] == kind and j["service"] == service and j["tag"] == clean_tag and j["status"] in ("queued", "running")
            ]
            if active and if_running == "reject":
                return int(HTTPStatus.CONFLICT), {"error": f"job already active: {active[0]['job_id']}", "active": active[0]}
            superseded: list[str] = []
            if active and if_running == "supersede":
                for aj in active:
                    if aj["status"] == "queued":
                        self.store.upsert_job(
                            aj["job_id"],
                            status="cancelled",
                            stage="superseded",
                            failure_summary=f"superseded by newer request from {operator}",
                        )
                        superseded.append(aj["job_id"])

            job_id = f"job-{secrets.token_hex(6)}"
            job = self.store.upsert_job(
                job_id,
                kind=kind,
                service=service,
                branch=branch,
                tag=clean_tag,
                node_id=node_id,
                operator=operator,
                status="queued",
                stage="queued",
            )
            self.store.record_audit(
                operator,
                f"deploy_{kind}",
                target=service,
                tag=clean_tag,
                node_id=node_id,
                detail=f"job_id={job_id} branch={branch} xmx={eff_xmx}",
            )

        if self._worker_fn is not None:
            payload = dict(
                job,
                jvm_xmx=eff_xmx,
                force_clean=force_clean,
                force_mem=force_mem,
                allow_main=allow_main,
                allow_baseline=allow_baseline and kind == "frontend",
                options=dict(options) if isinstance(options, dict) else {},
            )
            if run_async:
                t = threading.Thread(target=self._execute_job, args=(payload,), daemon=True)
                t.start()
            else:
                self._execute_job(payload)
                job = self.store.get_job(job_id) or job

        return int(HTTPStatus.ACCEPTED), {"ok": True, "job": job, "superseded_job_ids": superseded, "jvm_xmx": eff_xmx}

    def cancel_job(self, job_id: str, *, operator: str = "unknown") -> tuple[int, dict[str, Any]]:
        """Cancel a queued deployment job before it starts running."""
        with self._lock:
            job = self.store.get_job(job_id)
            if job is None:
                return int(HTTPStatus.NOT_FOUND), {"error": f"job not found: {job_id}"}
            if job.get("status") != "queued":
                return int(HTTPStatus.CONFLICT), {"error": f"job {job_id} is {job.get('status')}, only queued jobs can be cancelled"}
            updated = self.store.upsert_job(
                job_id,
                status="cancelled",
                stage="cancelled",
                failure_summary=f"cancelled by {operator}",
            )
            self.store.record_audit(
                operator,
                "deploy_cancel",
                target=str(job.get("service") or ""),
                tag=str(job.get("tag") or ""),
                detail=f"job_id={job_id}",
            )
            return int(HTTPStatus.OK), {"ok": True, "job": updated}

    def _execute_job(self, payload: dict[str, Any]) -> None:
        job_id = str(payload["job_id"])
        latest = self.store.get_job(job_id)
        if latest and latest.get("status") == "cancelled":
            return
        self.store.upsert_job(job_id, status="running", stage="building")
        try:
            assert self._worker_fn is not None
            res = self._worker_fn(payload) or {}
            if res.get("ok"):
                self.store.upsert_job(
                    job_id,
                    status="succeeded",
                    stage="done",
                    commit_sha=str(res.get("commit_sha") or ""),
                )
            else:
                summary = str(res.get("failure_summary") or "deployment failed")[:400]
                self.store.upsert_job(job_id, status="failed", stage=str(res.get("stage") or "failed"), failure_summary=summary)
                self._notify_failure(payload, stage=str(res.get("stage") or "failed"), summary=summary)
        except Exception as exc:
            summary = str(exc)[:400]
            self.store.upsert_job(job_id, status="failed", stage="exception", failure_summary=summary)
            self._notify_failure(payload, stage="exception", summary=summary)

    def _notify_failure(self, job: dict[str, Any], *, stage: str, summary: str) -> None:
        for n in self.notifiers:
            if not n.is_configured():
                continue
            n.send_event(
                event="deploy_failed",
                title=f"Deploy Failed · {job.get('service')} [{job.get('tag')}]",
                lines=[
                    f"**Service**: `{job.get('service')}`",
                    f"**Tag / Branch**: `{job.get('tag')}` / `{job.get('branch')}`",
                    f"**Operator**: {job.get('operator')} | **Stage**: `{stage}`",
                    f"**Summary**: {summary}",
                ],
                dedup_key=f"deploy_failed:{job.get('job_id')}",
                cooldown_sec=86400,
                color="red",
            )
