"""Pure-stdlib HTTP API server for the LaneBox control plane and web dashboard."""

from __future__ import annotations

from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
from typing import Any
import urllib.parse

from .. import __version__
from ..config import LaneBoxConfig, service_default_xmx_map
from ..core.deploy_pipeline import DeployPipeline
from ..core.lane_lifecycle import build_lane_matrix, build_lanes_summary, renew_lane_ttl
from ..core.runtime_driver import DockerRuntimeDriver
from ..core.scheduler import NodeScheduler
from ..core.smoke_probe import TAG_SAFE_RE, run_smoke_probe
from ..core.xxl_coordinator import XxlJobCoordinator
from ..plugins.base import AuthProvider, Identity
from ..plugins.mq.rocketmq import RocketMqWorkbenchPlugin
from ..store.instances_repo import InstancesRepo
from ..store.sqlite_store import SQLiteStore


@dataclass
class LaneBoxContext:
    """Shared server state injected into request handlers."""

    cfg: LaneBoxConfig
    store: SQLiteStore
    instances: InstancesRepo
    auth: AuthProvider
    web_dir: Path
    runtime: DockerRuntimeDriver | None = None
    scheduler: NodeScheduler | None = None
    pipeline: DeployPipeline | None = None
    xxl: XxlJobCoordinator | None = None
    mq_plugin: RocketMqWorkbenchPlugin | None = None

    def __post_init__(self) -> None:
        if self.runtime is None:
            self.runtime = DockerRuntimeDriver(self.cfg, self.instances, self.store)
        if self.scheduler is None:
            self.scheduler = NodeScheduler(self.cfg)
        if self.pipeline is None:
            self.pipeline = DeployPipeline(self.cfg, self.store)
        if self.xxl is None:
            self.xxl = XxlJobCoordinator(self.cfg, self.store, self.instances)
        if self.mq_plugin is None:
            self.mq_plugin = RocketMqWorkbenchPlugin(self.cfg)


def create_http_server(ctx: LaneBoxContext, host: str = "127.0.0.1", port: int = 18099) -> ThreadingHTTPServer:
    """Create a configured `ThreadingHTTPServer` bound to `(host, port)`."""
    resolved_web = ctx.web_dir.resolve()

    class _Handler(BaseHTTPRequestHandler):
        server_version = f"LaneBox/{__version__}"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(raw)

        def _send_file(self, file_path: Path) -> None:
            try:
                resolved = file_path.resolve()
                resolved.relative_to(resolved_web)
            except ValueError:
                self._send_json(int(HTTPStatus.FORBIDDEN), {"error": "forbidden asset path"})
                return
            if not resolved.is_file():
                self._send_json(int(HTTPStatus.NOT_FOUND), {"error": "asset not found"})
                return
            ctype, _ = mimetypes.guess_type(str(resolved))
            if not ctype:
                ctype = "application/octet-stream"
            if ctype.startswith("text/") or "javascript" in ctype:
                ctype = f"{ctype}; charset=utf-8"
            body = resolved.read_bytes()
            self.send_response(int(HTTPStatus.OK))
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _read_json_any(self, max_bytes: int = 131072) -> Any | None:
            raw_len = self.headers.get("Content-Length") or "0"
            try:
                length = int(raw_len)
            except ValueError:
                self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "invalid Content-Length"})
                return None
            if length < 0 or length > max_bytes:
                self._send_json(int(HTTPStatus.REQUEST_ENTITY_TOO_LARGE), {"error": "payload too large"})
                return None
            if length == 0:
                return {}
            try:
                return json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "invalid JSON body"})
                return None

        def _read_json(self, max_bytes: int = 131072) -> dict[str, Any] | None:
            parsed = self._read_json_any(max_bytes=max_bytes)
            if parsed is None:
                return None
            if not isinstance(parsed, dict):
                self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "JSON body must be an object"})
                return None
            return parsed

        def _is_loopback_direct(self) -> bool:
            if self.headers.get("X-Forwarded-For") or self.headers.get("X-Real-IP"):
                return False
            addr = str(self.client_address[0] or "")
            return addr in {"127.0.0.1", "::1", "::ffff:127.0.0.1"}

        def _require_auth(self) -> Identity | None:
            ident = ctx.auth.authenticate(self.headers)
            if ident is None:
                self._send_json(
                    int(HTTPStatus.UNAUTHORIZED),
                    {"error": "authentication required (Bearer token or X-LaneBox-Token)"},
                )
                return None
            return ident

        def do_HEAD(self) -> None:  # noqa: N802
            self.do_GET()

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                self._send_file(ctx.web_dir / "index.html")
                return

            if path.startswith("/assets/"):
                rel = urllib.parse.unquote(path.removeprefix("/assets/")).lstrip("/")
                self._send_file(ctx.web_dir / rel)
                return

            if path == "/api/v1/health":
                self._send_json(
                    int(HTTPStatus.OK),
                    {
                        "ok": True,
                        "version": __version__,
                        "project": ctx.cfg.project.name,
                        "base_domain": ctx.cfg.project.base_domain,
                        "lane_header": ctx.cfg.routing.lane_header,
                    },
                )
                return

            if not path.startswith("/api/v1/"):
                self._send_json(int(HTTPStatus.NOT_FOUND), {"error": "not found"})
                return

            ident = self._require_auth()
            if ident is None:
                return

            if path == "/api/v1/status":
                inst = ctx.instances.read()
                lanes = build_lanes_summary(ctx.cfg, inst)
                tag_filter = (qs.get("tag") or [""])[0].strip()
                if tag_filter and not TAG_SAFE_RE.fullmatch(tag_filter):
                    self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "invalid tag filter"})
                    return
                if tag_filter:
                    lanes = [ln for ln in lanes if ln["tag"] == tag_filter]
                backend_items = list((inst.get("backend") or {}).values())
                frontend_items = list((inst.get("frontend") or {}).values())
                if tag_filter:
                    backend_items = [b for b in backend_items if isinstance(b, dict) and b.get("tag") == tag_filter]
                    frontend_items = [f for f in frontend_items if isinstance(f, dict) and f.get("tag") == tag_filter]
                self._send_json(
                    int(HTTPStatus.OK),
                    {
                        "ok": True,
                        "project": ctx.cfg.project.name,
                        "base_domain": ctx.cfg.project.base_domain,
                        "lane_header": ctx.cfg.routing.lane_header,
                        "ttl_days": ctx.cfg.project.ttl_days,
                        "min_free_mem_mb": ctx.cfg.cluster.min_free_mem_mb,
                        "service_default_xmx": service_default_xmx_map(ctx.cfg),
                        "operator": ident.operator,
                        "lanes": lanes,
                        "backend": backend_items,
                        "frontend": frontend_items,
                    },
                )
                return

            if path == "/api/v1/lanes":
                inst = ctx.instances.read()
                tag_q = (qs.get("tag") or [""])[0].strip()
                if tag_q:
                    if tag_q.lower() != "baseline" and not TAG_SAFE_RE.fullmatch(tag_q):
                        self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "invalid tag"})
                        return
                    self._send_json(int(HTTPStatus.OK), build_lane_matrix(ctx.cfg, inst, tag_q))
                else:
                    self._send_json(
                        int(HTTPStatus.OK),
                        {
                            "ok": True,
                            "base_domain": ctx.cfg.project.base_domain,
                            "lane_header": ctx.cfg.routing.lane_header,
                            "lanes": build_lanes_summary(ctx.cfg, inst),
                        },
                    )
                return

            if path == "/api/v1/plugins":
                assert ctx.mq_plugin is not None
                xxl_enabled = bool((ctx.cfg.adapters.get("xxl_job") or {}).get("enabled", False))
                self._send_json(
                    int(HTTPStatus.OK),
                    {
                        "ok": True,
                        "plugins": [
                            {"plugin_id": "routing_matrix", "name": "Routing Matrix", "enabled": True},
                            {"plugin_id": "logs", "name": "Quick Logs", "enabled": True},
                            {"plugin_id": "xxl_job", "name": "XXL-JOB Trigger", "enabled": xxl_enabled},
                            {
                                "plugin_id": ctx.mq_plugin.plugin_id,
                                "name": "MQ Replay",
                                "enabled": ctx.mq_plugin.is_enabled(),
                            },
                        ],
                    },
                )
                return

            if path == "/api/v1/jobs":
                st_f = (qs.get("status") or [""])[0].strip()
                svc_f = (qs.get("service") or [""])[0].strip()
                tag_f = (qs.get("tag") or [""])[0].strip()
                self._send_json(
                    int(HTTPStatus.OK),
                    {"ok": True, "jobs": ctx.store.list_jobs(status=st_f, service=svc_f, tag=tag_f)},
                )
                return

            if path.startswith("/api/v1/jobs/"):
                jid = urllib.parse.unquote(path.removeprefix("/api/v1/jobs/")).strip("/")
                job = ctx.store.get_job(jid)
                if job is None:
                    self._send_json(int(HTTPStatus.NOT_FOUND), {"error": f"job not found: {jid}"})
                else:
                    self._send_json(int(HTTPStatus.OK), {"ok": True, "job": job})
                return

            if path.startswith("/api/v1/logs/"):
                assert ctx.runtime is not None
                parts = [urllib.parse.unquote(seg).strip() for seg in path.removeprefix("/api/v1/logs/").split("/")]
                if len(parts) == 2:
                    try:
                        nlines = int((qs.get("lines") or ["120"])[0])
                    except ValueError:
                        nlines = 120
                    code, payload = ctx.runtime.fetch_logs(
                        parts[0],
                        parts[1],
                        lines=nlines,
                        level=(qs.get("level") or [""])[0],
                        q=(qs.get("q") or [""])[0],
                    )
                    self._send_json(code, payload)
                    return
                if len(parts) == 3 and parts[2] == "summary":
                    code, payload = ctx.runtime.summarize_logs(parts[0], parts[1])
                    self._send_json(code, payload)
                    return
                self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "expected /api/v1/logs/<service>/<tag>[/summary]"})
                return

            if path.startswith("/api/v1/xxl/"):
                assert ctx.xxl is not None
                parts = [urllib.parse.unquote(seg).strip() for seg in path.removeprefix("/api/v1/xxl/").split("/")]
                if len(parts) == 3 and parts[2] == "handlers":
                    code, payload = ctx.xxl.list_handlers(parts[0], parts[1], q=(qs.get("q") or [""])[0])
                    self._send_json(code, payload)
                    return
                if len(parts) == 5 and parts[2] == "runs" and parts[4] == "log":
                    try:
                        rid = int(parts[3])
                        fl = max(1, int((qs.get("from_line") or ["1"])[0]))
                    except ValueError:
                        self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "invalid run_id or from_line"})
                        return
                    code, payload = ctx.xxl.get_run_log(parts[0], parts[1], rid, from_line=fl)
                    self._send_json(code, payload)
                    return
                self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "invalid xxl path"})
                return

            if path == "/api/v1/audit":
                lim_raw = (qs.get("limit") or ["50"])[0]
                try:
                    limit = max(1, min(200, int(lim_raw)))
                except ValueError:
                    limit = 50
                self._send_json(int(HTTPStatus.OK), {"ok": True, "items": ctx.store.list_audit(limit=limit)})
                return

            self._send_json(int(HTTPStatus.NOT_FOUND), {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            if path.startswith("/internal/xxl-proxy/"):
                if not self._is_loopback_direct():
                    self._send_json(int(HTTPStatus.FORBIDDEN), {"error": "loopback internal proxy only"})
                    return
                parts = [urllib.parse.unquote(seg).strip() for seg in path.removeprefix("/internal/xxl-proxy/").split("/")]
                if len(parts) != 4 or parts[2] != "api" or parts[3] not in {"registry", "registryRemove", "callback"}:
                    self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "expected /internal/xxl-proxy/<svc>/<tag>/api/<action>"})
                    return
                raw_payload = self._read_json_any()
                if raw_payload is None:
                    return
                assert ctx.xxl is not None
                code, res = ctx.xxl.handle_proxy_request(parts[0], parts[1], parts[3], raw_payload)
                self._send_json(code, res)
                return

            if not path.startswith("/api/v1/"):
                self._send_json(int(HTTPStatus.NOT_FOUND), {"error": "not found"})
                return

            ident = self._require_auth()
            if ident is None:
                return

            body = self._read_json()
            if body is None:
                return

            if path == "/api/v1/deploy":
                assert ctx.pipeline is not None
                code, payload = ctx.pipeline.submit(
                    kind=str(body.get("kind") or "backend"),
                    service=str(body.get("service") or ""),
                    branch=str(body.get("branch") or ""),
                    tag=str(body.get("tag") or ""),
                    operator=ident.operator,
                    node_id=str(body.get("node_id") or "node-1"),
                    if_running=str(body.get("if_running") or "queue"),
                    jvm_xmx=str(body.get("jvm_xmx") or ""),
                )
                self._send_json(code, payload)
                return

            if path.startswith("/api/v1/services/"):
                assert ctx.runtime is not None and ctx.scheduler is not None
                parts = [urllib.parse.unquote(seg).strip() for seg in path.removeprefix("/api/v1/services/").split("/")]
                if len(parts) != 3 or parts[2] not in {"sleep", "wake"}:
                    self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "expected /api/v1/services/<service>/<tag>/(sleep|wake)"})
                    return
                svc, tag, act = parts
                if act == "sleep":
                    code, payload = ctx.runtime.sleep_service(svc, tag, operator=ident.operator)
                else:
                    inst = ctx.instances.read()
                    meta = (inst.get("backend") or {}).get(f"{svc}:{tag}") or {}
                    nid = str((meta if isinstance(meta, dict) else {}).get("node_id") or "node-1")
                    ok_mem, reason = ctx.scheduler.check_wake_memory(nid, {}, force=bool(body.get("force")))
                    if not ok_mem:
                        self._send_json(int(HTTPStatus.TOO_MANY_REQUESTS), {"error": reason})
                        return
                    code, payload = ctx.runtime.wake_service(svc, tag, operator=ident.operator)
                self._send_json(code, payload)
                return

            if path.startswith("/api/v1/lanes/"):
                parts = [urllib.parse.unquote(seg).strip() for seg in path.removeprefix("/api/v1/lanes/").split("/")]
                if len(parts) != 2 or not parts[0] or parts[1] not in {"renew", "sleep", "wake"}:
                    self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "expected /api/v1/lanes/<tag>/(renew|sleep|wake)"})
                    return
                tag_arg, action = parts
                if action == "renew":
                    code, payload = renew_lane_ttl(
                        ctx.cfg,
                        ctx.instances,
                        ctx.store,
                        tag_arg,
                        days=body.get("days") or ctx.cfg.project.ttl_days,
                        service=body.get("service"),
                        operator=ident.operator,
                        auth_source=ident.auth_source,
                    )
                    self._send_json(code, payload)
                    return
                assert ctx.runtime is not None and ctx.scheduler is not None
                inst = ctx.instances.read()
                svcs = sorted(
                    {
                        str(m.get("service"))
                        for m in (inst.get("backend") or {}).values()
                        if isinstance(m, dict) and m.get("tag") == tag_arg and m.get("service")
                    }
                )
                if not svcs:
                    self._send_json(int(HTTPStatus.NOT_FOUND), {"error": f"no backend services in lane {tag_arg}"})
                    return
                results: list[dict[str, Any]] = []
                errors: list[str] = []
                for svc in svcs:
                    if action == "sleep":
                        sc, sp = ctx.runtime.sleep_service(svc, tag_arg, operator=ident.operator)
                    else:
                        sc, sp = ctx.runtime.wake_service(svc, tag_arg, operator=ident.operator)
                    if sc < 400:
                        results.append({"service": svc, "ok": True})
                    else:
                        errors.append(f"{svc}: {sp.get('error', 'failed')}")
                        results.append({"service": svc, "ok": False, "error": sp.get("error", "failed")})
                self._send_json(
                    int(HTTPStatus.OK if not errors or len(errors) < len(svcs) else HTTPStatus.INTERNAL_SERVER_ERROR),
                    {"ok": not errors, "tag": tag_arg, "results": results, "errors": errors},
                )
                return

            if path.startswith("/api/v1/xxl/"):
                assert ctx.xxl is not None
                parts = [urllib.parse.unquote(seg).strip() for seg in path.removeprefix("/api/v1/xxl/").split("/")]
                if len(parts) != 3 or parts[2] not in {"trigger", "kill"}:
                    self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "expected /api/v1/xxl/<service>/<tag>/(trigger|kill)"})
                    return
                if parts[2] == "trigger":
                    code, payload = ctx.xxl.trigger_job(parts[0], parts[1], body, operator=ident.operator, auth_source=ident.auth_source)
                else:
                    code, payload = ctx.xxl.kill_job(parts[0], parts[1], body, operator=ident.operator, auth_source=ident.auth_source)
                self._send_json(code, payload)
                return

            if path == "/api/v1/smoke":
                try:
                    timeout_val = float(body.get("timeout") or 15.0)
                except (TypeError, ValueError):
                    self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "invalid timeout"})
                    return
                code, payload = run_smoke_probe(
                    ingress_base=ctx.cfg.project.smoke_ingress_base,
                    base_domain=ctx.cfg.project.base_domain,
                    tag=str(body.get("tag") or ""),
                    path=str(body.get("path") or ""),
                    lane_header=ctx.cfg.routing.lane_header,
                    method=str(body.get("method") or "GET"),
                    req_headers=body.get("headers") if isinstance(body.get("headers"), dict) else None,
                    req_body=body.get("body"),
                    timeout=timeout_val,
                )
                self._send_json(code, payload)
                return

            if path == "/api/v1/tokens":
                op = str(body.get("operator") or ident.operator).strip() or ident.operator
                label = str(body.get("label") or "").strip()
                issued = ctx.store.create_personal_token(op, label=label)
                ctx.store.record_audit(
                    ident.operator,
                    "token_issue",
                    target=op,
                    result="succeeded",
                    detail=f"prefix={issued['token_prefix']} label={label[:40]}",
                    auth_source=ident.auth_source,
                )
                self._send_json(int(HTTPStatus.CREATED), {"ok": True, "token_info": issued})
                return

            self._send_json(int(HTTPStatus.NOT_FOUND), {"error": "not found"})

    return ThreadingHTTPServer((host, int(port)), _Handler)
