"""Orchestrates XXL-JOB discovery, direct execution, log polling, and loopback proxy callbacks."""

from __future__ import annotations

from http import HTTPStatus
import json
from pathlib import Path
import time
from typing import Any
import urllib.request

from ..config import LaneBoxConfig
from ..plugins.jobs import (
    HANDLER_NAME_RE,
    fetch_executor_log,
    handler_to_job_id,
    is_synthetic_log_id,
    kill_executor_job,
    make_synthetic_log_id,
    parse_xxl_log_outcome,
    probe_executor_beat,
    probe_executor_idle,
    sanitize_xxl_error,
    scan_artifact_xxl_handlers,
    trigger_executor_run,
)
from ..store.instances_repo import InstancesRepo
from ..store.sqlite_store import SQLiteStore, now_iso
from .smoke_probe import TAG_SAFE_RE


class XxlJobCoordinator:
    """Bridges LaneBox API, SQLite runs/executors, artifact scanning, and executor HTTP calls."""

    def __init__(self, cfg: LaneBoxConfig, store: SQLiteStore, instances: InstancesRepo) -> None:
        self.cfg = cfg
        self.store = store
        self.instances = instances

    def _resolve_executor(self, service: str, tag: str) -> tuple[bool, str, int, str]:
        inst = self.instances.read()
        meta = (inst.get("backend") or {}).get(f"{service}:{tag}") or {}
        host = str(meta.get("xxl_host") or meta.get("executor_host") or "127.0.0.1")
        port = int(meta.get("xxl_port") or 0)
        source = "instance" if port else ""
        if port <= 0:
            rec = self.store.get_xxl_executor(service, tag)
            if rec and int(rec.get("port") or 0) > 0:
                host = str(rec.get("host") or host)
                port = int(rec["port"])
                source = "proxy"
        online = port > 0 and probe_executor_beat(host, port)
        return online, host, port, source

    def list_handlers(self, service: str, tag: str, *, q: str = "") -> tuple[int, dict[str, Any]]:
        if not TAG_SAFE_RE.fullmatch(tag) or tag == "baseline":
            return int(HTTPStatus.BAD_REQUEST), {"error": f"invalid tag: {tag}"}
        inst = self.instances.read()
        meta = (inst.get("backend") or {}).get(f"{service}:{tag}")
        if not isinstance(meta, dict):
            return int(HTTPStatus.NOT_FOUND), {"error": f"instance not found: {service}:{tag}"}

        online, host, port, source = self._resolve_executor(service, tag)
        artifact_raw = str(meta.get("artifact_path") or "").strip()
        handlers = scan_artifact_xxl_handlers(Path(artifact_raw)) if artifact_raw else []
        ql = q.strip().lower()
        filtered = [
            h
            for h in handlers
            if not ql
            or ql in h["handler"].lower()
            or ql in h["class_name"].lower()
            or ql in h["method"].lower()
        ]
        runs = self.store.list_xxl_job_runs(service, tag, limit=20)
        return int(HTTPStatus.OK), {
            "ok": True,
            "service": service,
            "tag": tag,
            "executor": {"online": online, "host": host, "port": port, "source": source},
            "handlers": filtered,
            "total_handlers": len(handlers),
            "recent_runs": runs,
        }

    def trigger_job(self, service: str, tag: str, body: dict[str, Any], *, operator: str, auth_source: str) -> tuple[int, dict[str, Any]]:
        handler = str(body.get("handler") or "").strip()
        if not handler or not HANDLER_NAME_RE.fullmatch(handler):
            return int(HTTPStatus.BAD_REQUEST), {"error": f"invalid handler: {handler!r}"}
        online, host, port, _ = self._resolve_executor(service, tag)
        if not online or port <= 0:
            return int(HTTPStatus.SERVICE_UNAVAILABLE), {"error": f"XXL-JOB executor offline for {service}:{tag}"}

        job_id = handler_to_job_id(handler)
        params = str(body.get("params") or "")
        strategy = str(body.get("block_strategy") or "SERIAL_EXECUTION")
        timeout_sec = max(0, int(body.get("timeout") or 0))
        log_id = make_synthetic_log_id(int(time.time() * 1000) % 100_000)
        run = self.store.create_xxl_job_run(service, tag, handler, log_id, params=params, operator=operator)
        log_dt_ms = int(time.time() * 1000)
        http_code, resp_body = trigger_executor_run(
            host,
            port,
            job_id=job_id,
            handler=handler,
            params=params,
            block_strategy=strategy,
            timeout_sec=timeout_sec,
            log_id=int(run["log_id"]),
            log_date_time=log_dt_ms,
        )
        resp_code = int((resp_body or {}).get("code") or 0) if isinstance(resp_body, dict) else 0
        if http_code == 200 and resp_code == 200:
            self.store.record_audit(operator, "xxl_job_trigger", target=f"{service}:{handler}", tag=tag, detail=f"run_id={run['run_id']}", auth_source=auth_source)
            return int(HTTPStatus.OK), {"ok": True, "run": run}

        err_msg = sanitize_xxl_error(str((resp_body or {}).get("msg") or f"trigger failed (http={http_code}, code={resp_code})"))
        updated = self.store.update_xxl_job_run(int(run["run_id"]), status="failed", handle_code=500, handle_msg=err_msg, finished_at=now_iso())
        return int(HTTPStatus.BAD_GATEWAY), {"error": err_msg, "run": updated or run}

    def get_run_log(self, service: str, tag: str, run_id: int, *, from_line: int = 1) -> tuple[int, dict[str, Any]]:
        runs = self.store.list_xxl_job_runs(service, tag, limit=100)
        run = next((r for r in runs if int(r["run_id"]) == int(run_id)), None)
        if run is None:
            return int(HTTPStatus.NOT_FOUND), {"error": f"run_id {run_id} not found"}

        online, host, port, _ = self._resolve_executor(service, tag)
        content = ""
        to_line = from_line
        next_line = from_line
        is_end = run["status"] != "running"
        log_warning = ""
        if online and port > 0:
            hcode, body = fetch_executor_log(host, port, log_id=int(run["log_id"]), log_date_time=int(time.time() * 1000), from_line_num=from_line)
            if hcode == 200 and isinstance(body, dict) and int(body.get("code") or 0) == 200:
                c = body.get("content") or {}
                content = str(c.get("logContent") or "")
                to_line = int(c.get("toLineNum") or from_line)
                next_line = max(from_line, to_line + 1) if content else from_line
                if c.get("isEnd"):
                    is_end = True
            else:
                log_warning = str((body or {}).get("msg") or "failed to fetch log")

            if run["status"] == "running":
                idle_code, idle_body = probe_executor_idle(host, port, job_id=handler_to_job_id(run["handler"]))
                if idle_code == 200 and isinstance(idle_body, dict) and int(idle_body.get("code") or 0) == 200:
                    st, hcode_res, hmsg = parse_xxl_log_outcome(content)
                    run = self.store.update_xxl_job_run(
                        run_id,
                        status=st or "succeeded",
                        handle_code=hcode_res or 200,
                        handle_msg=hmsg,
                        finished_at=now_iso(),
                    ) or run
                    is_end = True

        return int(HTTPStatus.OK), {
            "ok": True,
            "run": run,
            "from_line_num": from_line,
            "to_line_num": to_line,
            "next_from_line": next_line,
            "log_content": content,
            "is_end": is_end,
            "executor_online": online,
            "log_warning": log_warning,
        }

    def kill_job(self, service: str, tag: str, body: dict[str, Any], *, operator: str, auth_source: str) -> tuple[int, dict[str, Any]]:
        handler = str(body.get("handler") or "").strip()
        run_id = int(body.get("run_id") or 0)
        if not handler and run_id <= 0:
            return int(HTTPStatus.BAD_REQUEST), {"error": "handler or run_id is required"}
        if not handler and run_id > 0:
            for r in self.store.list_xxl_job_runs(service, tag, limit=100):
                if int(r["run_id"]) == run_id:
                    handler = str(r["handler"])
                    break
        online, host, port, _ = self._resolve_executor(service, tag)
        if not online or port <= 0:
            return int(HTTPStatus.SERVICE_UNAVAILABLE), {"error": f"XXL-JOB executor offline for {service}:{tag}"}
        job_id = handler_to_job_id(handler)
        hcode, rbody = kill_executor_job(host, port, job_id=job_id)
        rcode = int((rbody or {}).get("code") or 0) if isinstance(rbody, dict) else 0
        if hcode == 200 and rcode == 200:
            if run_id > 0:
                updated = self.store.update_xxl_job_run(run_id, status="killed", handle_code=500, handle_msg="killed", finished_at=now_iso())
            else:
                updated = self.store.mark_latest_running_xxl_run_killed(service, tag, handler)
            self.store.record_audit(operator, "xxl_job_kill", target=f"{service}:{handler}", tag=tag, auth_source=auth_source)
            return int(HTTPStatus.OK), {"ok": True, "handler": handler, "job_id": job_id, "run": updated}
        return int(HTTPStatus.BAD_GATEWAY), {"error": sanitize_xxl_error(str((rbody or {}).get("msg") or "kill failed"))}

    def handle_proxy_request(self, service: str, tag: str, action: str, payload: Any) -> tuple[int, dict[str, Any]]:
        """Handle loopback `/internal/xxl-proxy/<svc>/<tag>/api/<action>` calls cleanly."""
        if action == "registry" and isinstance(payload, dict):
            reg_val = str(payload.get("registryValue") or "")
            appname = str(payload.get("registryKey") or "")
            if ":" in reg_val:
                try:
                    raw_hp = reg_val.split("://")[-1].split("/")[0]
                    h_part, p_part = raw_hp.rsplit(":", 1)
                    port_num = int(p_part)
                    if 1 <= port_num <= 65535:
                        self.store.upsert_xxl_executor(service, tag, h_part or "127.0.0.1", port_num, appname)
                except ValueError:
                    pass
        elif action == "registryRemove":
            self.store.delete_xxl_executor(service, tag)
        elif action == "callback" and isinstance(payload, list):
            non_synthetic: list[Any] = []
            for item in payload:
                if isinstance(item, dict) and is_synthetic_log_id(item.get("logId")):
                    code_val = int(item.get("handleCode") or 200)
                    st = "succeeded" if code_val == 200 else ("timeout" if code_val == 502 else "failed")
                    self.store.update_xxl_job_run_by_log_id(
                        int(item["logId"]),
                        status=st,
                        handle_code=code_val,
                        handle_msg=str(item.get("handleMsg") or ""),
                        finished_at=now_iso(),
                    )
                else:
                    non_synthetic.append(item)
            if not non_synthetic:
                return int(HTTPStatus.OK), {"code": 200, "msg": "intercepted by lanebox"}
            payload = non_synthetic

        admin_up = str((self.cfg.adapters.get("xxl_job") or {}).get("admin_upstream") or "").strip().rstrip("/")
        if not admin_up:
            return int(HTTPStatus.OK), {"code": 200, "msg": "ok"}
        try:
            req = urllib.request.Request(
                f"{admin_up}/api/{action}",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json; charset=utf-8"},
            )
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                raw = resp.read(8192).decode("utf-8", errors="replace")
                return int(resp.status), json.loads(raw) if raw.strip() else {"code": 200}
        except Exception as exc:
            return int(HTTPStatus.OK), {"code": 200, "msg": f"upstream forward skipped: {str(exc)[:120]}"}
