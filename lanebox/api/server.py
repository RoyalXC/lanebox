"""Pure-stdlib HTTP API server for the LaneBox control plane and web dashboard."""

from __future__ import annotations

from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import mimetypes
from pathlib import Path
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from .. import __version__
from ..config import ClusterNodeConfig, LaneBoxConfig, service_default_xmx_map
from ..core.deploy_pipeline import DeployPipeline
from ..core.lane_lifecycle import build_lane_matrix, build_lanes_summary, renew_lane_ttl
from ..core.runtime_driver import DockerRuntimeDriver
from ..core.scheduler import NodeScheduler
from ..core.smoke_probe import TAG_SAFE_RE, run_smoke_probe
from ..core.xxl_coordinator import XxlJobCoordinator
from ..plugins.base import AuthProvider, Identity
from ..plugins.mq.rocketmq import RocketMqWorkbenchPlugin
from ..plugins.registries.config_proxy import SpringConfigProxyAdapter
from ..plugins.registries.nacos import NacosRegistryAdapter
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
    work_dir: Path | None = None
    config_proxy: SpringConfigProxyAdapter | None = None
    nacos: NacosRegistryAdapter | None = None
    notifiers: list[Any] | None = None

    def __post_init__(self) -> None:
        if self.runtime is None:
            self.runtime = DockerRuntimeDriver(self.cfg, self.instances, self.store)
        if self.scheduler is None:
            self.scheduler = NodeScheduler(self.cfg)
        if self.pipeline is None:
            self.pipeline = DeployPipeline(self.cfg, self.store)
        if self.xxl is None:
            self.xxl = XxlJobCoordinator(self.cfg, self.store, self.instances, runtime=self.runtime)
        if self.mq_plugin is None:
            self.mq_plugin = RocketMqWorkbenchPlugin(self.cfg)
        if self.config_proxy is None:
            xxl_cfg = self.cfg.adapters.get("xxl_job") or {}
            self.config_proxy = SpringConfigProxyAdapter(xxl_proxy_enabled=bool(xxl_cfg.get("enabled", True)))
        if self.nacos is None:
            n_cfg = self.cfg.adapters.get("nacos") or {}
            if n_cfg.get("enabled"):
                self.nacos = NacosRegistryAdapter(
                    server_addr=str(n_cfg.get("server_addr") or ""),
                    namespace=str(n_cfg.get("namespace") or ""),
                    lane_header=self.cfg.routing.lane_header,
                )


def build_routes_snapshot(ctx: LaneBoxContext) -> dict[str, Any]:
    """Build dynamic `{service: {tag: base_url}}` routing map from active non-sleeping backends."""
    inst = ctx.instances.read()
    nodes_by_id: dict[str, ClusterNodeConfig] = {n.id: n for n in ctx.cfg.cluster.nodes}
    routes: dict[str, dict[str, str]] = {}
    for meta in (inst.get("backend") or {}).values():
        if not isinstance(meta, dict) or meta.get("sleeping"):
            continue
        svc = str(meta.get("service") or "").strip()
        tag = str(meta.get("tag") or "").strip()
        port = int(meta.get("http_port") or meta.get("xxl_port") or 0)
        if not svc or not tag or tag == "baseline" or port <= 0:
            continue
        host = str(meta.get("xxl_host") or "").strip()
        if not host:
            node = nodes_by_id.get(str(meta.get("node_id") or ""))
            if node is not None and node.mode == "ssh" and node.ip not in ("", "127.0.0.1", "localhost"):
                host = node.ip
            else:
                host = "127.0.0.1"
        routes.setdefault(svc, {})[tag] = f"http://{host}:{port}"
    return {
        "ok": True,
        "lane_header": ctx.cfg.routing.lane_header,
        "routes": routes,
    }


def create_http_server(ctx: LaneBoxContext, host: str = "127.0.0.1", port: int = 18099) -> ThreadingHTTPServer:
    """Create a configured `ThreadingHTTPServer` bound to `(host, port)`."""
    resolved_web = ctx.web_dir.resolve()
    trusted_nets = []
    for raw_cidr in ctx.cfg.security.trusted_internal_cidrs:
        try:
            trusted_nets.append(ipaddress.ip_network(raw_cidr, strict=False))
        except ValueError:
            continue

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

        def _is_internal_trusted(self) -> bool:
            if self.headers.get("X-Forwarded-For") or self.headers.get("X-Real-IP"):
                return False
            addr = str(self.client_address[0] or "")
            if addr in {"127.0.0.1", "::1", "::ffff:127.0.0.1"}:
                return True
            clean_addr = addr[7:] if addr.startswith("::ffff:") else addr
            try:
                ip_obj = ipaddress.ip_address(clean_addr)
            except ValueError:
                return False
            return any(ip_obj in net for net in trusted_nets)

        def _require_auth(self) -> Identity | None:
            ident = ctx.auth.authenticate(self.headers)
            if ident is None:
                self._send_json(
                    int(HTTPStatus.UNAUTHORIZED),
                    {"error": "authentication required (Bearer token or X-LaneBox-Token)"},
                )
                return None
            return ident

        def _handle_config_proxy(self, path: str, query: str) -> None:
            if not self._is_internal_trusted():
                self._send_json(int(HTTPStatus.FORBIDDEN), {"error": "trusted internal proxy only"})
                return
            rel = path.removeprefix("/internal/config-proxy/")
            parts = [urllib.parse.unquote(seg).strip() for seg in rel.split("/", 2)]
            if len(parts) < 3 or not parts[0] or not parts[1] or not parts[2]:
                self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "expected /internal/config-proxy/<svc>/<tag>/<path>"})
                return
            service, tag, rest_path = parts[0], parts[1], parts[2].lstrip("/")
            if ".." in rest_path.split("/"):
                self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "invalid config path"})
                return
            cp_cfg = ctx.cfg.adapters.get("config_proxy") or {}
            upstream = str(cp_cfg.get("upstream_url") or "").strip().rstrip("/")
            if not upstream:
                self._send_json(int(HTTPStatus.SERVICE_UNAVAILABLE), {"error": "config_proxy.upstream_url not configured"})
                return
            target_url = f"{upstream}/{rest_path}" + (f"?{query}" if query else "")
            try:
                with urllib.request.urlopen(urllib.request.Request(target_url, method="GET"), timeout=8.0) as resp:
                    raw_body = resp.read(1048576).decode("utf-8", errors="replace")
                    payload = json.loads(raw_body)
            except urllib.error.HTTPError as exc:
                self._send_json(int(exc.code), {"error": f"upstream config error HTTP {exc.code}"})
                return
            except Exception as exc:
                self._send_json(int(HTTPStatus.BAD_GATEWAY), {"error": f"upstream config unavailable: {str(exc)[:180]}"})
                return
            if not isinstance(payload, dict):
                self._send_json(int(HTTPStatus.BAD_GATEWAY), {"error": "upstream config response must be a JSON object"})
                return

            assert ctx.config_proxy is not None and ctx.xxl is not None
            rewritten = ctx.config_proxy.rewrite_property_sources(payload, service=service, tag=tag)
            xxl_cfg = ctx.cfg.adapters.get("xxl_job") or {}
            raw_keys = xxl_cfg.get("access_token_keys") or ["xxl.job.accessToken", "xxl-job.accessToken"]
            token_keys = {str(k).strip().lower() for k in raw_keys if str(k).strip()}

            sources = rewritten.get("propertySources")
            if isinstance(sources, list):
                new_sources = []
                for src in sources:
                    if not isinstance(src, dict):
                        new_sources.append(src)
                        continue
                    src_copy = dict(src)
                    kv = src_copy.get("source")
                    if isinstance(kv, dict):
                        for k, v in kv.items():
                            if str(k).strip().lower() in token_keys and str(v or "").strip():
                                ctx.xxl.cache_access_token(service, tag, str(v).strip())
                        if ctx.nacos is not None:
                            str_kv = {str(k): str(v) for k, v in kv.items() if v is not None}
                            src_copy["source"] = ctx.nacos.rewrite_properties(str_kv, service=service, tag=tag)
                    new_sources.append(src_copy)
                rewritten["propertySources"] = new_sources
            self._send_json(int(HTTPStatus.OK), rewritten)

        def _handle_revoke_token(self, token_id: str, ident: Identity) -> None:
            rec = ctx.store.get_personal_token(token_id)
            if rec is None:
                self._send_json(int(HTTPStatus.NOT_FOUND), {"error": f"token not found: {token_id}"})
                return
            if ident.role != "admin" and rec.get("operator") != ident.operator:
                self._send_json(int(HTTPStatus.FORBIDDEN), {"error": "cannot revoke another operator's token"})
                return
            revoked = ctx.store.revoke_personal_token(token_id)
            ctx.store.record_audit(
                ident.operator,
                "token_revoke",
                target=str(rec.get("operator") or ""),
                detail=f"token_id={token_id} prefix={rec.get('token_prefix')}",
                auth_source=ident.auth_source,
            )
            self._send_json(int(HTTPStatus.OK), {"ok": True, "token_id": token_id, "revoked": revoked})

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

            if path.startswith("/internal/config-proxy/"):
                self._handle_config_proxy(path, parsed.query)
                return

            if path == "/internal/routes":
                if not self._is_internal_trusted():
                    self._send_json(int(HTTPStatus.FORBIDDEN), {"error": "trusted internal proxy only"})
                    return
                self._send_json(int(HTTPStatus.OK), build_routes_snapshot(ctx))
                return

            if not path.startswith("/api/v1/"):
                self._send_json(int(HTTPStatus.NOT_FOUND), {"error": "not found"})
                return

            ident = self._require_auth()
            if ident is None:
                return

            if path == "/api/v1/status":
                assert ctx.scheduler is not None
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
                node_snaps = list(ctx.scheduler.probe_all_nodes(ctx.runtime).values())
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
                        "configured_backend_services": sorted(ctx.cfg.backend_services.keys()),
                        "configured_frontend_services": sorted(ctx.cfg.frontend_services.keys()),
                        "nodes": node_snaps,
                        "operator": ident.operator,
                        "lanes": lanes,
                        "backend": backend_items,
                        "frontend": frontend_items,
                    },
                )
                return

            if path == "/api/v1/nodes":
                assert ctx.scheduler is not None
                force_ref = qs.get("refresh") == ["1"]
                snaps = list(ctx.scheduler.probe_all_nodes(ctx.runtime, force_refresh=force_ref).values())
                self._send_json(int(HTTPStatus.OK), {"ok": True, "nodes": snaps})
                return

            if path == "/api/v1/routes":
                self._send_json(int(HTTPStatus.OK), build_routes_snapshot(ctx))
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
                    code, payload = ctx.xxl.list_handlers(
                        parts[0],
                        parts[1],
                        q=(qs.get("q") or [""])[0],
                        refresh=(qs.get("refresh") == ["1"]),
                    )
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

            if path == "/api/v1/tokens":
                op_filter = "" if ident.role == "admin" else ident.operator
                self._send_json(int(HTTPStatus.OK), {"ok": True, "tokens": ctx.store.list_personal_tokens(op_filter)})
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
                if not self._is_internal_trusted():
                    self._send_json(int(HTTPStatus.FORBIDDEN), {"error": "trusted internal proxy only"})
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
                    node_id=str(body.get("node_id") or ""),
                    if_running=str(body.get("if_running") or "queue"),
                    jvm_xmx=str(body.get("jvm_xmx") or ""),
                    force_clean=bool(body.get("force_clean")),
                    force_mem=bool(body.get("force_mem")),
                    allow_main=bool(body.get("allow_main")),
                )
                self._send_json(code, payload)
                return

            if path.startswith("/api/v1/jobs/") and path.endswith("/cancel"):
                assert ctx.pipeline is not None
                jid = urllib.parse.unquote(path.removeprefix("/api/v1/jobs/").removesuffix("/cancel")).strip("/")
                code, payload = ctx.pipeline.cancel_job(jid, operator=ident.operator)
                self._send_json(code, payload)
                return

            if path.startswith("/api/v1/services/"):
                assert ctx.runtime is not None and ctx.scheduler is not None
                parts = [urllib.parse.unquote(seg).strip() for seg in path.removeprefix("/api/v1/services/").split("/")]
                if len(parts) != 3 or parts[2] not in {"sleep", "wake", "teardown"}:
                    self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "expected /api/v1/services/<service>/<tag>/(sleep|wake|teardown)"})
                    return
                svc, tag, act = parts
                if act == "sleep":
                    code, payload = ctx.runtime.sleep_service(svc, tag, operator=ident.operator)
                elif act == "teardown":
                    code, payload = ctx.runtime.teardown_service(svc, tag, operator=ident.operator, work_dir=ctx.work_dir)
                else:
                    inst = ctx.instances.read()
                    meta = (inst.get("backend") or {}).get(f"{svc}:{tag}") or {}
                    nid = str((meta if isinstance(meta, dict) else {}).get("node_id") or "node-1")
                    probes = ctx.scheduler.probe_all_nodes(ctx.runtime)
                    ok_mem, reason = ctx.scheduler.check_wake_memory(nid, probes, force=bool(body.get("force")))
                    if not ok_mem:
                        self._send_json(int(HTTPStatus.TOO_MANY_REQUESTS), {"error": reason})
                        return
                    code, payload = ctx.runtime.wake_service(svc, tag, operator=ident.operator)
                self._send_json(code, payload)
                return

            if path.startswith("/api/v1/lanes/"):
                parts = [urllib.parse.unquote(seg).strip() for seg in path.removeprefix("/api/v1/lanes/").split("/")]
                if len(parts) != 2 or not parts[0] or parts[1] not in {"renew", "sleep", "wake", "teardown"}:
                    self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "expected /api/v1/lanes/<tag>/(renew|sleep|wake|teardown)"})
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
                if action == "teardown":
                    code, payload = ctx.runtime.teardown_lane(tag_arg, operator=ident.operator, work_dir=ctx.work_dir)
                    self._send_json(code, payload)
                    return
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
                verify_svc = str(body.get("verify_service") or "").strip()
                if verify_svc and ctx.runtime is not None:
                    tr_id = str(payload.get("trace_id") or "").strip()
                    matched = ""
                    if tr_id:
                        lcode, lpay = ctx.runtime.fetch_logs(
                            verify_svc,
                            str(payload.get("tag") or ""),
                            lines=80,
                            q=tr_id,
                        )
                        if lcode < 400:
                            matched = str(lpay.get("logs") or "")
                    payload["log_verification"] = {
                        "service": verify_svc,
                        "trace_id": tr_id,
                        "matched": bool(matched),
                        "sample": matched[:500],
                    }
                self._send_json(code, payload)
                return

            if path == "/api/v1/tokens":
                op = (
                    str(body.get("operator") or ident.operator).strip() or ident.operator
                    if ident.role == "admin"
                    else ident.operator
                )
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

            if path.startswith("/api/v1/tokens/") and path.endswith("/revoke"):
                tid = urllib.parse.unquote(path.removeprefix("/api/v1/tokens/").removesuffix("/revoke")).strip("/")
                self._handle_revoke_token(tid, ident)
                return

            self._send_json(int(HTTPStatus.NOT_FOUND), {"error": "not found"})

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            if not path.startswith("/api/v1/"):
                self._send_json(int(HTTPStatus.NOT_FOUND), {"error": "not found"})
                return

            ident = self._require_auth()
            if ident is None:
                return

            assert ctx.runtime is not None
            if path.startswith("/api/v1/services/"):
                parts = [urllib.parse.unquote(seg).strip() for seg in path.removeprefix("/api/v1/services/").split("/")]
                if len(parts) != 2 or not parts[0] or not parts[1]:
                    self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "expected DELETE /api/v1/services/<service>/<tag>"})
                    return
                code, payload = ctx.runtime.teardown_service(parts[0], parts[1], operator=ident.operator, work_dir=ctx.work_dir)
                self._send_json(code, payload)
                return

            if path.startswith("/api/v1/lanes/"):
                tag_arg = urllib.parse.unquote(path.removeprefix("/api/v1/lanes/")).strip("/")
                code, payload = ctx.runtime.teardown_lane(tag_arg, operator=ident.operator, work_dir=ctx.work_dir)
                self._send_json(code, payload)
                return

            if path.startswith("/api/v1/tokens/"):
                tid = urllib.parse.unquote(path.removeprefix("/api/v1/tokens/")).strip("/")
                if not tid:
                    self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "token_id is required"})
                    return
                self._handle_revoke_token(tid, ident)
                return

            self._send_json(int(HTTPStatus.NOT_FOUND), {"error": "not found"})

    return ThreadingHTTPServer((host, int(port)), _Handler)
