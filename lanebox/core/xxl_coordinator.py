"""Orchestrates XXL-JOB discovery, direct execution, log polling, and loopback proxy callbacks."""

from __future__ import annotations

from http import HTTPStatus
import json
import os
from pathlib import Path
import threading
import time
from typing import Any
import urllib.parse
import urllib.request

from ..config import ClusterNodeConfig, LaneBoxConfig
from ..plugins.jobs import (
    HANDLER_NAME_RE,
    fetch_executor_log,
    find_listening_tcp_ports_for_pid,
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

    def __init__(
        self,
        cfg: LaneBoxConfig,
        store: SQLiteStore,
        instances: InstancesRepo,
        *,
        runtime: Any = None,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.instances = instances
        self.runtime = runtime
        self._token_lock = threading.Lock()
        self._access_tokens: dict[tuple[str, str], str] = {}
        self._token_neg_cache: dict[tuple[str, str], float] = {}

    def cache_access_token(self, service: str, tag: str, token: str) -> None:
        tok = str(token or "").strip()
        if not tok:
            return
        with self._token_lock:
            self._access_tokens[(service, tag)] = tok

    def _resolve_access_token(self, service: str, tag: str) -> str:
        with self._token_lock:
            cached = self._access_tokens.get((service, tag), "")
        if cached:
            return cached
        xxl_cfg = self.cfg.adapters.get("xxl_job") or {}
        env_name = str(xxl_cfg.get("access_token_env") or "").strip()
        if env_name:
            val = str(os.environ.get(env_name) or "").strip()
            if val:
                return val
        static_tok = str(xxl_cfg.get("access_token") or "").strip()
        if static_tok:
            return static_tok

        # Cold-start fallback: query upstream config center once (with 60s negative cache on miss/error)
        cp_cfg = self.cfg.adapters.get("config_proxy") or {}
        if not bool(cp_cfg.get("enabled", False)):
            return ""
        upstream = str(cp_cfg.get("upstream_url") or "").strip().rstrip("/")
        if not upstream:
            return ""
        now_m = time.monotonic()
        with self._token_lock:
            neg_ts = self._token_neg_cache.get((service, tag), 0.0)
        if neg_ts and (now_m - neg_ts) < 60.0:
            return ""
        profile = str(cp_cfg.get("default_profile") or "test").strip() or "test"
        url = f"{upstream}/{urllib.parse.quote(service)}/{urllib.parse.quote(profile)}"
        raw_keys = xxl_cfg.get("access_token_keys") or ["xxl.job.accessToken", "xxl-job.accessToken"]
        token_keys = {str(k).strip().lower() for k in raw_keys if str(k).strip()}
        try:
            with urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=5.0) as resp:
                payload = json.loads(resp.read(1048576).decode("utf-8", errors="replace") or "{}")
            if isinstance(payload, dict) and isinstance(payload.get("propertySources"), list):
                for src in payload["propertySources"]:
                    kv = src.get("source") if isinstance(src, dict) else None
                    if not isinstance(kv, dict):
                        continue
                    for k, v in kv.items():
                        if str(k).strip().lower() in token_keys and str(v or "").strip():
                            tok = str(v).strip()
                            self.cache_access_token(service, tag, tok)
                            return tok
        except Exception:
            pass
        with self._token_lock:
            self._token_neg_cache[(service, tag)] = time.monotonic()
        return ""

    def _discover_port_by_pid(self, service: str, tag: str, meta: dict[str, Any], access_token: str) -> tuple[str, int]:
        if self.runtime is None or meta.get("sleeping"):
            return "", 0
        node_id = str(meta.get("node_id") or meta.get("node") or "node-1")
        nodes = list(self.cfg.cluster.nodes) or [ClusterNodeConfig(id="node-1")]
        node = next((n for n in nodes if n.id == node_id), nodes[0])
        is_remote = node.mode == "ssh" and node.ip and node.ip not in ("127.0.0.1", "localhost")
        host = node.ip if is_remote else "127.0.0.1"
        cname = self.runtime.resolve_container_name(service, tag, meta)
        try:
            proc = self.runtime.run_on_node(node, ["docker", "inspect", "--format", "{{.State.Pid}}", cname], timeout=6)
        except Exception:
            return "", 0
        if proc.returncode != 0:
            return "", 0
        raw_pid = (proc.stdout or "").strip()
        if not raw_pid.isdigit() or int(raw_pid) <= 0:
            return "", 0
        pid = int(raw_pid)
        ports: list[int] = []
        if not is_remote:
            ports = find_listening_tcp_ports_for_pid(pid)
        http_port = int(meta.get("http_port") or 0)
        ordered = sorted(
            [p for p in ports if p != http_port],
            key=lambda p: (0 if 9999 <= p <= 10100 else 1, p),
        )
        for p in ordered:
            if probe_executor_beat(host, p, access_token=access_token, timeout=1.5):
                self.store.upsert_xxl_executor(service, tag, host, p, service)
                return host, p
        return "", 0

    def _resolve_executor(self, service: str, tag: str, *, refresh: bool = False) -> tuple[bool, str, int, str]:
        inst = self.instances.read()
        meta = (inst.get("backend") or {}).get(f"{service}:{tag}") or {}
        host = str(meta.get("xxl_host") or meta.get("executor_host") or "127.0.0.1")
        port = int(meta.get("xxl_port") or 0)
        source = "instance" if port else ""
        if port <= 0 and not refresh:
            rec = self.store.get_xxl_executor(service, tag)
            if rec and int(rec.get("port") or 0) > 0:
                host = str(rec.get("host") or host)
                port = int(rec["port"])
                source = "proxy"
        tok = self._resolve_access_token(service, tag)
        online = port > 0 and probe_executor_beat(host, port, access_token=tok)
        if (not online or refresh) and isinstance(meta, dict):
            d_host, d_port = self._discover_port_by_pid(service, tag, meta, tok)
            if d_port > 0:
                host, port, source, online = d_host, d_port, "pid_probe", True
        return online, host, port, source

    def list_handlers(self, service: str, tag: str, *, q: str = "", refresh: bool = False) -> tuple[int, dict[str, Any]]:
        if not TAG_SAFE_RE.fullmatch(tag) or tag == "baseline":
            return int(HTTPStatus.BAD_REQUEST), {"error": f"invalid tag: {tag}"}
        inst = self.instances.read()
        meta = (inst.get("backend") or {}).get(f"{service}:{tag}")
        if not isinstance(meta, dict):
            return int(HTTPStatus.NOT_FOUND), {"error": f"instance not found: {service}:{tag}"}

        online, host, port, source = self._resolve_executor(service, tag, refresh=refresh)
        artifact_raw = str(meta.get("artifact_path") or "").strip()
        art_path: Path | None = Path(artifact_raw) if artifact_raw else None
        if art_path is None or not art_path.exists():
            xxl_cfg = self.cfg.adapters.get("xxl_job") or {}
            roots = xxl_cfg.get("artifact_roots") or ()
            if isinstance(roots, (list, tuple)):
                for tmpl in roots:
                    cand = str(tmpl or "").replace("{service}", service).replace("{tag}", tag).strip()
                    if cand:
                        cp = Path(cand)
                        if cp.exists():
                            art_path = cp
                            break
        handlers = scan_artifact_xxl_handlers(art_path) if (art_path is not None and art_path.exists()) else []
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

        tok = self._resolve_access_token(service, tag)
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
            access_token=tok,
        )
        resp_code = int((resp_body or {}).get("code") or 0) if isinstance(resp_body, dict) else 0
        if http_code == 200 and resp_code == 200:
            self.store.record_audit(operator, "xxl_job_trigger", target=f"{service}:{handler}", tag=tag, detail=f"run_id={run['run_id']}", auth_source=auth_source)
            return int(HTTPStatus.OK), {"ok": True, "run": run}

        err_msg = sanitize_xxl_error(str((resp_body or {}).get("msg") or f"trigger failed (http={http_code}, code={resp_code})"), access_token=tok)
        updated = self.store.update_xxl_job_run(int(run["run_id"]), status="failed", handle_code=500, handle_msg=err_msg, finished_at=now_iso())
        return int(HTTPStatus.BAD_GATEWAY), {"error": err_msg, "run": updated or run}

    def get_run_log(self, service: str, tag: str, run_id: int, *, from_line: int = 1) -> tuple[int, dict[str, Any]]:
        runs = self.store.list_xxl_job_runs(service, tag, limit=100)
        run = next((r for r in runs if int(r["run_id"]) == int(run_id)), None)
        if run is None:
            return int(HTTPStatus.NOT_FOUND), {"error": f"run_id {run_id} not found"}

        tok = self._resolve_access_token(service, tag)
        online, host, port, _ = self._resolve_executor(service, tag)
        content = ""
        to_line = from_line
        next_line = from_line
        is_end = run["status"] != "running"
        log_warning = ""
        if online and port > 0:
            hcode, body = fetch_executor_log(
                host,
                port,
                log_id=int(run["log_id"]),
                log_date_time=int(time.time() * 1000),
                from_line_num=from_line,
                access_token=tok,
            )
            if hcode == 200 and isinstance(body, dict) and int(body.get("code") or 0) == 200:
                c = body.get("content") or {}
                content = str(c.get("logContent") or "")
                to_line = int(c.get("toLineNum") or from_line)
                next_line = max(from_line, to_line + 1) if content else from_line
                if c.get("isEnd"):
                    is_end = True
            else:
                log_warning = sanitize_xxl_error(str((body or {}).get("msg") or "failed to fetch log"), access_token=tok)

            if run["status"] == "running":
                idle_code, idle_body = probe_executor_idle(host, port, job_id=handler_to_job_id(run["handler"]), access_token=tok)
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
        tok = self._resolve_access_token(service, tag)
        online, host, port, _ = self._resolve_executor(service, tag)
        if not online or port <= 0:
            return int(HTTPStatus.SERVICE_UNAVAILABLE), {"error": f"XXL-JOB executor offline for {service}:{tag}"}
        job_id = handler_to_job_id(handler)
        hcode, rbody = kill_executor_job(host, port, job_id=job_id, access_token=tok)
        rcode = int((rbody or {}).get("code") or 0) if isinstance(rbody, dict) else 0
        if hcode == 200 and rcode == 200:
            if run_id > 0:
                updated = self.store.update_xxl_job_run(run_id, status="killed", handle_code=500, handle_msg="killed", finished_at=now_iso())
            else:
                updated = self.store.mark_latest_running_xxl_run_killed(service, tag, handler)
            self.store.record_audit(operator, "xxl_job_kill", target=f"{service}:{handler}", tag=tag, auth_source=auth_source)
            return int(HTTPStatus.OK), {"ok": True, "handler": handler, "job_id": job_id, "run": updated}
        return int(HTTPStatus.BAD_GATEWAY), {"error": sanitize_xxl_error(str((rbody or {}).get("msg") or "kill failed"), access_token=tok)}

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
