"""Pure-stdlib HTTP API server for the LaneBox control plane and web dashboard."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import html
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import mimetypes
from pathlib import Path
import re
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from .. import __version__
from ..config import SERVICE_NAME_RE, ClusterNodeConfig, LaneBoxConfig, service_default_xmx_map
from ..core.artifact_gc import prune_artifacts
from ..core.deploy_pipeline import DeployPipeline
from ..core.lane_lifecycle import build_lane_matrix, build_lanes_summary, renew_lane_ttl
from ..core.runtime_driver import DockerRuntimeDriver, LogStreamError, mask_secrets
from ..core.scheduler import NodeScheduler
from ..core.smoke_probe import (
    TAG_SAFE_RE,
    run_smoke_probe,
    summarize_smoke_verification,
    verify_smoke_log,
)
from ..core.xxl_coordinator import XxlJobCoordinator
from ..plugins.base import AuthProvider, Identity
from ..plugins.mq.rocketmq import RocketMqWorkbenchPlugin
from ..plugins.registries.config_proxy import SpringConfigProxyAdapter, flat_dict_to_yaml, flatten_config_dict
from ..plugins.registries.nacos import NacosRegistryAdapter
from ..plugins.registry import PluginRegistry
from ..store.instances_repo import InstancesRepo
from ..store.sqlite_store import SQLiteStore
from ..yaml_lite import parse_yaml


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
    job_logs_dir: Path | None = None
    artifacts_root: Path | None = None
    plugin_registry: PluginRegistry | None = None
    config_proxy: SpringConfigProxyAdapter | None = None
    nacos: NacosRegistryAdapter | None = None
    notifiers: list[Any] | None = None

    def __post_init__(self) -> None:
        if self.plugin_registry is None:
            self.plugin_registry = PluginRegistry()
        if self.runtime is None:
            self.runtime = DockerRuntimeDriver(
                self.cfg,
                self.instances,
                self.store,
                container_hooks=self.plugin_registry.container_hooks,
            )
        if self.scheduler is None:
            self.scheduler = NodeScheduler(self.cfg)
        if self.pipeline is None:
            self.pipeline = DeployPipeline(self.cfg, self.store)
        if self.xxl is None:
            self.xxl = XxlJobCoordinator(self.cfg, self.store, self.instances, runtime=self.runtime)
        if self.mq_plugin is None:
            self.mq_plugin = RocketMqWorkbenchPlugin(self.cfg)
        if self.artifacts_root is None and self.work_dir is not None:
            self.artifacts_root = self.work_dir / "artifacts"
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
            node = nodes_by_id.get(str(meta.get("node_id") or meta.get("node") or ""))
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


_SENSITIVE_KEY_RE = re.compile(
    r"(password|passwd|secret|token|private[_-]?key|access[_-]?key|api[_-]?key)",
    re.I,
)


def _fetch_upstream_baseline_yaml(ctx: LaneBoxContext, service: str) -> tuple[str, str]:
    """Fetch upstream Spring Cloud Config properties, mask secrets, and render sorted YAML."""
    cp_cfg = ctx.cfg.adapters.get("config_proxy") or {}
    upstream = str(cp_cfg.get("upstream_url") or "").strip().rstrip("/")
    if not upstream:
        return "", "config_proxy.upstream_url not configured"
    profile = str(cp_cfg.get("default_profile") or "default").strip() or "default"
    target_url = f"{upstream}/{urllib.parse.quote(service, safe='')}/{urllib.parse.quote(profile, safe='')}"
    try:
        with urllib.request.urlopen(urllib.request.Request(target_url, method="GET"), timeout=5.0) as resp:
            payload = json.loads(resp.read(1048576).decode("utf-8", errors="replace"))
    except Exception as exc:
        return "", f"upstream baseline fetch failed: {str(exc)[:180]}"
    if not isinstance(payload, dict):
        return "", "upstream config response must be a JSON object"

    sources = payload.get("propertySources")
    if not isinstance(sources, list):
        return "", ""
    merged: dict[str, str] = {}
    for src in reversed(sources):
        if not isinstance(src, dict):
            continue
        kv = src.get("source")
        if not isinstance(kv, dict):
            continue
        for raw_k, raw_v in kv.items():
            k = str(raw_k).strip()
            if not k or raw_v is None:
                continue
            val = "******" if _SENSITIVE_KEY_RE.search(k) else str(raw_v)
            merged[k] = val
    return flat_dict_to_yaml(merged), ""


def _parse_bool_qs(qs: dict[str, list[str]], key: str, default: bool = False) -> bool:
    if key not in qs or not qs[key]:
        return default
    return str(qs[key][0]).strip().lower() in {"1", "true", "yes", "on"}


def _resolve_backend_http_target(ctx: LaneBoxContext, service: str, tag: str) -> tuple[str, int, str]:
    inst = ctx.instances.read()
    meta = (inst.get("backend") or {}).get(f"{service}:{tag}")
    if not isinstance(meta, dict) or meta.get("sleeping"):
        return "", 0, "service not running"
    port = int(meta.get("http_port") or 0)
    if port <= 0:
        return "", 0, "service http_port unavailable"
    node_id = str(meta.get("node_id") or meta.get("node") or "")
    nodes_by_id = {n.id: n for n in ctx.cfg.cluster.nodes}
    node = nodes_by_id.get(node_id)
    host = node.ip if (node is not None and node.mode == "ssh" and node.ip not in ("", "127.0.0.1", "localhost")) else "127.0.0.1"
    return host, port, ""


def _trigger_actuator_refresh(ctx: LaneBoxContext, service: str, tag: str) -> dict[str, Any]:
    host, port, err = _resolve_backend_http_target(ctx, service, tag)
    if err:
        return {"ok": True, "refreshed": False, "detail": err}
    url = f"http://{host}:{port}/actuator/refresh"
    req = urllib.request.Request(
        url,
        data=b"{}",
        headers={"Accept": "application/json", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            raw = resp.read(8192).decode("utf-8", errors="replace").strip()
            return {"ok": True, "refreshed": 200 <= resp.status < 300, "http_status": int(resp.status), "detail": raw[:300]}
    except urllib.error.HTTPError as exc:
        raw = exc.read(4096).decode("utf-8", errors="replace").strip()
        return {"ok": True, "refreshed": False, "http_status": int(exc.code), "detail": raw[:300] or f"HTTP {exc.code}"}
    except Exception as exc:
        return {"ok": True, "refreshed": False, "detail": str(exc)[:200]}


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
            if resolved.suffix.lower() == ".svg":
                ctype = "image/svg+xml"
            elif not ctype:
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

        def _send_dashboard_html(self) -> None:
            index_file = (ctx.web_dir / "index.html").resolve()
            if not index_file.is_file():
                self._send_json(int(HTTPStatus.NOT_FOUND), {"error": "dashboard not found"})
                return
            scripts = tuple(getattr(ctx.cfg.plugins, "extra_dashboard_scripts", ()) or ())
            if not scripts:
                self._send_file(index_file)
                return
            raw_html = index_file.read_text(encoding="utf-8")
            tags = "\n  ".join(f'<script src="{html.escape(s, quote=True)}"></script>' for s in scripts if s)
            if "</body>" in raw_html:
                raw_html = raw_html.replace("</body>", f"  {tags}\n</body>", 1)
            else:
                raw_html = f"{raw_html}\n{tags}\n"
            body = raw_html.encode("utf-8")
            self.send_response(int(HTTPStatus.OK))
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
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
            client_ip = str(self.client_address[0] or "")
            try:
                ident = ctx.auth.authenticate(self.headers, client_ip=client_ip)  # type: ignore[call-arg]
            except TypeError:
                ident = ctx.auth.authenticate(self.headers)
            if ident is None:
                self._send_json(
                    int(HTTPStatus.UNAUTHORIZED),
                    {"error": "authentication required (Bearer token or X-LaneBox-Token)"},
                )
                return None
            return ident

        def _send_sse_headers(self) -> None:
            self.send_response(int(HTTPStatus.OK))
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()

        def _write_sse_event(self, event_name: str, data_obj: Any) -> bool:
            chunk = f"event: {event_name}\ndata: {json.dumps(data_obj, ensure_ascii=False)}\n\n".encode("utf-8")
            try:
                self.wfile.write(chunk)
                self.wfile.flush()
                return True
            except (BrokenPipeError, ConnectionResetError, OSError):
                return False

        def _read_job_log_lines(self, job_id: str, *, lines: int = 200) -> list[str]:
            if ctx.job_logs_dir is None:
                return []
            base = ctx.job_logs_dir.resolve()
            candidate = (base / f"{job_id}.log").resolve()
            try:
                candidate.relative_to(base)
            except ValueError:
                return []
            if not candidate.is_file():
                return []
            raw = candidate.read_text(encoding="utf-8", errors="replace").splitlines()
            masked = [mask_secrets(ln) for ln in raw]
            return masked[-max(1, min(2000, lines)):]

        def _handle_ext_route(
            self,
            method: str,
            path: str,
            qs: dict[str, list[str]],
            body: Any,
            ident: Identity,
        ) -> bool:
            if not path.startswith("/api/v1/ext/"):
                return False
            assert ctx.plugin_registry is not None
            rel = path.removeprefix("/api/v1/ext/")
            seg_parts = rel.split("/", 1)
            plugin_id = urllib.parse.unquote(seg_parts[0]).strip().lower()
            subpath = "/" + urllib.parse.unquote(seg_parts[1]).lstrip("/") if len(seg_parts) > 1 else "/"
            handler = ctx.plugin_registry.ext_routes.get(plugin_id)
            if handler is None:
                self._send_json(int(HTTPStatus.NOT_FOUND), {"error": f"extension route not registered: {plugin_id}"})
                return True
            try:
                code, payload = handler(method, subpath, qs, body, ident, ctx)
            except Exception as exc:
                self._send_json(int(HTTPStatus.INTERNAL_SERVER_ERROR), {"error": f"extension error: {str(exc)[:200]}"})
                return True
            self._send_json(int(code), payload if isinstance(payload, dict) else {"ok": True, "data": payload})
            return True

        def _handle_config_proxy(self, path: str, query: str) -> None:
            if not self._is_internal_trusted():
                self._send_json(int(HTTPStatus.FORBIDDEN), {"error": "trusted internal proxy only"})
                return
            prefix = "/internal/config-proxy-svc/" if path.startswith("/internal/config-proxy-svc/") else "/internal/config-proxy/"
            rel = path.removeprefix(prefix)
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
            ov_rec = ctx.store.get_config_override(service, tag)
            ov_map = ov_rec.get("overrides") or {}
            if ov_map:
                rewritten = ctx.config_proxy.inject_overrides(rewritten, service=service, tag=tag, overrides=ov_map)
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

        def _try_http_overrides(self, method: str, path: str) -> bool:
            reg = ctx.plugin_registry
            if reg is None:
                return False
            for matcher, handler_fn in reg.http_overrides:
                if matcher(method, path):
                    handler_fn(self, method, ctx)
                    return True
            return False

        def _try_http_fallbacks(self, method: str) -> bool:
            reg = ctx.plugin_registry
            if reg is None:
                return False
            for handler_fn in reg.http_fallbacks:
                if handler_fn(self, method, ctx):
                    return True
            return False

        def do_HEAD(self) -> None:  # noqa: N802
            self.do_GET()

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            match_method = "GET"

            if self._try_http_overrides(match_method, path):
                return

            if path in ("/", "/index.html", "/lanebox", "/lanebox/"):
                self._send_dashboard_html()
                return

            if path in ("/favicon.svg", "/favicon.ico"):
                self._send_file(ctx.web_dir / "favicon.svg")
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

            if path.startswith("/internal/config-proxy/") or path.startswith("/internal/config-proxy-svc/"):
                self._handle_config_proxy(path, parsed.query)
                return

            if path == "/internal/routes":
                if not self._is_internal_trusted():
                    self._send_json(int(HTTPStatus.FORBIDDEN), {"error": "trusted internal proxy only"})
                    return
                self._send_json(int(HTTPStatus.OK), build_routes_snapshot(ctx))
                return

            if not path.startswith("/api/v1/"):
                if self._try_http_fallbacks(match_method):
                    return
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
                override_counts = {
                    f"{rec['service']}:{rec['tag']}": len(rec.get("overrides") or {})
                    for rec in ctx.store.list_config_overrides()
                    if rec.get("overrides")
                }
                all_backends = [b for b in (inst.get("backend") or {}).values() if isinstance(b, dict)]
                run_cnt = sum(1 for b in all_backends if str(b.get("container_status") or "").lower().startswith("up"))
                slp_cnt = sum(1 for b in all_backends if bool(b.get("sleeping")) and not str(b.get("container_status") or "").lower().startswith("up"))
                abn_cnt = len(all_backends) - run_cnt - slp_cnt
                active_jobs = len(ctx.store.list_jobs(status="running", limit=100))
                queued_jobs = len(ctx.store.list_jobs(status="queued", limit=100))
                cutoff_24h = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds")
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
                        "override_counts": override_counts,
                        "overview_summary": {
                            "running_backends": run_cnt,
                            "sleeping_backends": slp_cnt,
                            "abnormal_backends": abn_cnt,
                            "active_jobs": active_jobs,
                            "queued_jobs": queued_jobs,
                            "deploy_stats_24h": ctx.store.count_jobs_since(cutoff_24h),
                        },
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
                assert ctx.mq_plugin is not None and ctx.plugin_registry is not None
                xxl_enabled = bool((ctx.cfg.adapters.get("xxl_job") or {}).get("enabled", False))
                plugins_list: list[dict[str, Any]] = [
                    {"plugin_id": "routing_matrix", "name": "Routing Matrix", "enabled": True, "kind": "builtin"},
                    {"plugin_id": "logs", "name": "Quick Logs", "enabled": True, "kind": "builtin"},
                    {"plugin_id": "xxl_job", "name": "XXL-JOB Trigger", "enabled": xxl_enabled, "kind": "builtin"},
                    {
                        **ctx.mq_plugin.describe(),
                        "enabled": ctx.mq_plugin.is_enabled(),
                        "kind": "builtin",
                    },
                ]
                plugins_list.extend(ctx.plugin_registry.describe_plugins())
                self._send_json(
                    int(HTTPStatus.OK),
                    {
                        "ok": True,
                        "plugins": plugins_list,
                        "loaded_modules": list(ctx.plugin_registry.loaded_modules),
                    },
                )
                return

            if path == "/api/v1/mq/topics":
                assert ctx.mq_plugin is not None
                code, payload = ctx.mq_plugin.list_topics()
                self._send_json(code, payload)
                return

            if path.startswith("/api/v1/ext/"):
                self._handle_ext_route("GET", path, qs, None, ident)
                return

            if path == "/api/v1/jobs":
                st_f = (qs.get("status") or [""])[0].strip()
                svc_f = (qs.get("service") or [""])[0].strip()
                tag_f = (qs.get("tag") or [""])[0].strip()
                kind_f = (qs.get("kind") or [""])[0].strip()
                op_f = (qs.get("operator") or [""])[0].strip()
                q_f = (qs.get("q") or [""])[0].strip()
                if any(k in qs for k in ("page", "page_size", "q", "kind", "operator")):
                    try:
                        pg = max(1, int((qs.get("page") or ["1"])[0]))
                    except ValueError:
                        pg = 1
                    try:
                        ps = max(1, min(100, int((qs.get("page_size") or ["10"])[0])))
                    except ValueError:
                        ps = 10
                    rows, pg_meta = ctx.store.query_jobs_paginated(
                        page=pg,
                        page_size=ps,
                        q=q_f,
                        kind=kind_f,
                        status=st_f,
                        service=svc_f,
                        tag=tag_f,
                        operator=op_f,
                    )
                    self._send_json(int(HTTPStatus.OK), {"ok": True, "jobs": rows, "pagination": pg_meta})
                    return
                try:
                    lim = max(1, min(2000, int((qs.get("limit") or ["200"])[0])))
                except ValueError:
                    lim = 200
                self._send_json(
                    int(HTTPStatus.OK),
                    {"ok": True, "jobs": ctx.store.list_jobs(status=st_f, service=svc_f, tag=tag_f, limit=lim)},
                )
                return

            if path.startswith("/api/v1/jobs/"):
                rel_job = path.removeprefix("/api/v1/jobs/")
                parts = [urllib.parse.unquote(seg).strip() for seg in rel_job.split("/")]
                if len(parts) == 2 and parts[1] == "log":
                    jid = parts[0]
                    job = ctx.store.get_job(jid)
                    if job is None:
                        self._send_json(int(HTTPStatus.NOT_FOUND), {"error": f"job not found: {jid}"})
                        return
                    try:
                        nlines = int((qs.get("lines") or ["200"])[0])
                    except ValueError:
                        nlines = 200
                    lines_out = self._read_job_log_lines(jid, lines=nlines)
                    self._send_json(
                        int(HTTPStatus.OK),
                        {
                            "ok": True,
                            "job": job,
                            "logs": "\n".join(lines_out),
                            "lines": len(lines_out),
                        },
                    )
                    return

                if len(parts) == 2 and parts[1] == "stream":
                    jid = parts[0]
                    job = ctx.store.get_job(jid)
                    if job is None:
                        self._send_json(int(HTTPStatus.NOT_FOUND), {"error": f"job not found: {jid}"})
                        return
                    try:
                        max_wait = max(0.5, min(300.0, float((qs.get("max_wait") or ["60"])[0])))
                    except ValueError:
                        max_wait = 60.0
                    self._send_sse_headers()
                    deadline = time.monotonic() + max_wait
                    sent_count = 0
                    while True:
                        all_lines = self._read_job_log_lines(jid, lines=2000)
                        while sent_count < len(all_lines):
                            if not self._write_sse_event("log", {"line": all_lines[sent_count]}):
                                return
                            sent_count += 1
                        cur_job = ctx.store.get_job(jid) or job
                        if cur_job.get("status") in {"succeeded", "failed", "cancelled"} or time.monotonic() >= deadline:
                            self._write_sse_event(
                                "done",
                                {"status": cur_job.get("status"), "stage": cur_job.get("stage")},
                            )
                            return
                        time.sleep(0.25)

                jid = urllib.parse.unquote(rel_job).strip("/")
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
                        nlines = int((qs.get("lines") or ["200"])[0])
                    except ValueError:
                        nlines = 200
                    try:
                        max_bytes = int((qs.get("max_bytes") or ["65536"])[0])
                    except ValueError:
                        max_bytes = 65536
                    try:
                        context_n = int((qs.get("context") or ["0"])[0])
                    except ValueError:
                        context_n = 0
                    code, payload = ctx.runtime.fetch_logs(
                        parts[0],
                        parts[1],
                        lines=nlines,
                        level=(qs.get("level") or [""])[0],
                        q=(qs.get("q") or [""])[0],
                        max_bytes=max_bytes,
                        since=(qs.get("since") or [""])[0],
                        until=(qs.get("until") or [""])[0],
                        source=(qs.get("source") or ["stdout"])[0],
                        regex=_parse_bool_qs(qs, "regex", False),
                        context=context_n,
                        timestamps=_parse_bool_qs(qs, "timestamps", False),
                    )
                    self._send_json(code, payload)
                    return
                if len(parts) == 3 and parts[2] == "sources":
                    code, payload = ctx.runtime.list_log_sources(parts[0], parts[1])
                    self._send_json(code, payload)
                    return
                if len(parts) == 3 and parts[2] == "summary":
                    try:
                        nlines = int((qs.get("lines") or ["500"])[0])
                    except ValueError:
                        nlines = 500
                    try:
                        max_bytes = int((qs.get("max_bytes") or ["262144"])[0])
                    except ValueError:
                        max_bytes = 262144
                    code, payload = ctx.runtime.summarize_logs(
                        parts[0],
                        parts[1],
                        lines=nlines,
                        since=(qs.get("since") or [""])[0],
                        until=(qs.get("until") or [""])[0],
                        source=(qs.get("source") or ["stdout"])[0],
                        max_bytes=max_bytes,
                    )
                    self._send_json(code, payload)
                    return
                if len(parts) == 3 and parts[2] == "stream":
                    try:
                        max_wait = max(0.2, min(300.0, float((qs.get("max_wait") or ["30"])[0])))
                    except ValueError:
                        max_wait = 30.0
                    try:
                        heartbeat = max(1.0, min(60.0, float((qs.get("heartbeat") or ["15"])[0])))
                    except ValueError:
                        heartbeat = 15.0
                    try:
                        nlines = max(1, min(500, int((qs.get("lines") or ["100"])[0])))
                    except ValueError:
                        nlines = 100
                    try:
                        stream_iter = ctx.runtime.stream_logs(
                            parts[0],
                            parts[1],
                            lines=nlines,
                            level=(qs.get("level") or [""])[0],
                            q=(qs.get("q") or [""])[0],
                            since=(qs.get("since") or [""])[0],
                            until=(qs.get("until") or [""])[0],
                            source=(qs.get("source") or ["stdout"])[0],
                            regex=_parse_bool_qs(qs, "regex", False),
                            timestamps=_parse_bool_qs(qs, "timestamps", False),
                            max_wait=max_wait,
                            heartbeat_interval=heartbeat,
                        )
                    except LogStreamError as exc:
                        self._send_json(exc.status_code, {"error": exc.error})
                        return
                    self._send_sse_headers()
                    try:
                        for event in stream_iter:
                            ev_name = str(event.get("event") or "log")
                            ev_data = {k: v for k, v in event.items() if k != "event"}
                            if not self._write_sse_event(ev_name, ev_data):
                                return
                    finally:
                        close_fn = getattr(stream_iter, "close", None)
                        if callable(close_fn):
                            close_fn()
                    return
                self._send_json(
                    int(HTTPStatus.BAD_REQUEST),
                    {"error": "expected /api/v1/logs/<service>/<tag>[/summary|stream|sources]"},
                )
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

            if path == "/api/v1/config":
                svc_q = (qs.get("service") or [""])[0].strip()
                tag_q = (qs.get("tag") or [""])[0].strip()
                self._send_json(int(HTTPStatus.OK), {"ok": True, "items": ctx.store.list_config_overrides(service=svc_q, tag=tag_q)})
                return

            if path.startswith("/api/v1/config/"):
                parts = [urllib.parse.unquote(seg).strip() for seg in path.removeprefix("/api/v1/config/").split("/")]
                if len(parts) == 3 and parts[2] == "refresh":
                    svc, clean_tag = parts[0], parts[1]
                    if not SERVICE_NAME_RE.fullmatch(svc) or not TAG_SAFE_RE.fullmatch(clean_tag) or clean_tag == "baseline":
                        self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "invalid service or tag"})
                        return
                    res = _trigger_actuator_refresh(ctx, svc, clean_tag)
                    ctx.store.record_audit(
                        ident.operator,
                        "config_actuator_refresh",
                        target=svc,
                        tag=clean_tag,
                        result="succeeded" if res.get("refreshed") else "skipped",
                        detail=str(res.get("detail") or "")[:200],
                        auth_source=ident.auth_source,
                    )
                    self._send_json(int(HTTPStatus.OK), res)
                    return
                if len(parts) != 2 or not parts[0] or not parts[1]:
                    self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "expected /api/v1/config/<service>/<tag>[/refresh]"})
                    return
                svc, clean_tag = parts
                if not SERVICE_NAME_RE.fullmatch(svc) or not TAG_SAFE_RE.fullmatch(clean_tag) or clean_tag == "baseline":
                    self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "invalid service or tag"})
                    return
                rec = ctx.store.get_config_override(svc, clean_tag)
                out_cfg: dict[str, Any] = {"ok": True, **rec}
                if qs.get("include_baseline") == ["1"]:
                    b_yaml, b_err = _fetch_upstream_baseline_yaml(ctx, svc)
                    out_cfg["baseline_yaml"] = b_yaml
                    out_cfg["baseline_error"] = b_err
                self._send_json(int(HTTPStatus.OK), out_cfg)
                return

            if path == "/api/v1/tokens":
                op_filter = "" if ident.role == "admin" else ident.operator
                self._send_json(int(HTTPStatus.OK), {"ok": True, "tokens": ctx.store.list_personal_tokens(op_filter)})
                return

            if path == "/api/v1/audit":
                if any(k in qs for k in ("page", "page_size", "q", "operator", "action", "result")):
                    try:
                        pg = max(1, int((qs.get("page") or ["1"])[0]))
                    except ValueError:
                        pg = 1
                    try:
                        ps = max(1, min(100, int((qs.get("page_size") or ["10"])[0])))
                    except ValueError:
                        ps = 10
                    rows, pg_meta = ctx.store.query_audit_paginated(
                        page=pg,
                        page_size=ps,
                        q=(qs.get("q") or [""])[0].strip(),
                        operator=(qs.get("operator") or [""])[0].strip(),
                        action=(qs.get("action") or [""])[0].strip(),
                        result=(qs.get("result") or [""])[0].strip(),
                    )
                    self._send_json(int(HTTPStatus.OK), {"ok": True, "items": rows, "pagination": pg_meta})
                    return
                lim_raw = (qs.get("limit") or ["50"])[0]
                try:
                    limit = max(1, min(1000, int(lim_raw)))
                except ValueError:
                    limit = 50
                self._send_json(int(HTTPStatus.OK), {"ok": True, "items": ctx.store.list_audit(limit=limit)})
                return

            if self._try_http_fallbacks(match_method):
                return
            self._send_json(int(HTTPStatus.NOT_FOUND), {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            if self._try_http_overrides("POST", path):
                return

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
                if self._try_http_fallbacks("POST"):
                    return
                self._send_json(int(HTTPStatus.NOT_FOUND), {"error": "not found"})
                return

            ident = self._require_auth()
            if ident is None:
                return

            body = self._read_json()
            if body is None:
                return

            if path == "/api/v1/mq/query":
                assert ctx.mq_plugin is not None
                code, payload = ctx.mq_plugin.query_messages(
                    str(body.get("topic") or ""),
                    tag=str(body.get("tag") or ""),
                    limit=int(body.get("limit") or 20),
                )
                self._send_json(code, payload)
                return

            if path == "/api/v1/mq/replay":
                assert ctx.mq_plugin is not None
                topic_val = str(body.get("topic") or "")
                tag_val = str(body.get("tag") or "")
                code, payload = ctx.mq_plugin.replay_message(
                    topic_val,
                    tag=tag_val,
                    msg_id=str(body.get("msg_id") or ""),
                    body=str(body.get("body") or ""),
                    properties=body.get("properties") if isinstance(body.get("properties"), dict) else None,
                )
                if code < 400:
                    ctx.store.record_audit(
                        ident.operator,
                        "mq_replay",
                        target=topic_val,
                        tag=tag_val,
                        detail=f"msg_id={str(body.get('msg_id') or '')[:64]}",
                        auth_source=ident.auth_source,
                    )
                self._send_json(code, payload)
                return

            if path == "/api/v1/gc":
                if ident.role != "admin":
                    self._send_json(int(HTTPStatus.FORBIDDEN), {"error": "admin role required for garbage collection"})
                    return
                art_root = ctx.artifacts_root or (ctx.work_dir / "artifacts" if ctx.work_dir else None)
                if art_root is None:
                    self._send_json(int(HTTPStatus.OK), {"ok": True, "removed": [], "freed_bytes": 0, "remaining_bytes": 0})
                    return
                inst = ctx.instances.read()
                active_paths = [
                    str(m.get("artifact_path") or "")
                    for m in (inst.get("backend") or {}).values()
                    if isinstance(m, dict) and m.get("artifact_path")
                ]
                gc_res = prune_artifacts(
                    art_root,
                    active_paths=active_paths,
                    max_per_service=ctx.cfg.cluster.artifact_max_per_service,
                    max_total_mb=ctx.cfg.cluster.artifact_max_total_mb,
                )
                ctx.store.record_audit(
                    ident.operator,
                    "artifact_gc",
                    detail=f"removed={len(gc_res['removed'])} freed_bytes={gc_res['freed_bytes']}",
                    auth_source=ident.auth_source,
                )
                self._send_json(int(HTTPStatus.OK), gc_res)
                return

            if path.startswith("/api/v1/ext/"):
                qs = urllib.parse.parse_qs(parsed.query)
                self._handle_ext_route("POST", path, qs, body, ident)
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
                    options=body.get("options") if isinstance(body.get("options"), dict) else None,
                )
                self._send_json(code, payload)
                return

            if path.startswith("/api/v1/jobs/") and path.endswith("/cancel"):
                assert ctx.pipeline is not None
                jid = urllib.parse.unquote(path.removeprefix("/api/v1/jobs/").removesuffix("/cancel")).strip("/")
                code, payload = ctx.pipeline.cancel_job(jid, operator=ident.operator)
                self._send_json(code, payload)
                return

            if path.startswith("/api/v1/jobs/") and path.endswith("/retry"):
                assert ctx.pipeline is not None
                jid = urllib.parse.unquote(path.removeprefix("/api/v1/jobs/").removesuffix("/retry")).strip("/")
                job = ctx.store.get_job(jid)
                if job is None:
                    self._send_json(int(HTTPStatus.NOT_FOUND), {"error": f"job not found: {jid}"})
                    return
                if str(job.get("status") or "") in {"queued", "running", "cancelling"}:
                    self._send_json(int(HTTPStatus.CONFLICT), {"error": f"job {jid} is already active"})
                    return
                code, payload = ctx.pipeline.submit(
                    kind=str(job.get("kind") or "backend"),
                    service=str(job.get("service") or ""),
                    branch=str(job.get("branch") or ""),
                    tag=str(job.get("tag") or ""),
                    operator=ident.operator,
                    node_id=str(job.get("node_id") or ""),
                    if_running="queue",
                )
                if code < 400:
                    new_job = payload.get("job") if isinstance(payload, dict) else {}
                    ctx.store.record_audit(
                        ident.operator,
                        "job_retry",
                        target=str(job.get("service") or ""),
                        tag=str(job.get("tag") or ""),
                        detail=f"from={jid} new_job_id={(new_job or {}).get('job_id', '')}",
                        auth_source=ident.auth_source,
                    )
                self._send_json(code, payload)
                return

            if path.startswith("/api/v1/services/"):
                assert ctx.runtime is not None and ctx.scheduler is not None
                parts = [urllib.parse.unquote(seg).strip() for seg in path.removeprefix("/api/v1/services/").split("/")]
                if len(parts) != 3 or parts[2] not in {"sleep", "wake", "restart", "teardown"}:
                    self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "expected /api/v1/services/<service>/<tag>/(sleep|wake|restart|teardown)"})
                    return
                svc, tag, act = parts
                if act == "sleep":
                    code, payload = ctx.runtime.sleep_service(svc, tag, operator=ident.operator)
                elif act == "restart":
                    code, payload = ctx.runtime.restart_service(svc, tag, operator=ident.operator)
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
                req_tag = str(body.get("tag") or "").strip()
                verify_svc = str(body.get("verify_service") or "").strip()
                verify_metrics = bool(body["verify_metrics"]) if "verify_metrics" in body else bool(verify_svc)
                metrics_url = ""
                if verify_svc and verify_metrics:
                    if not SERVICE_NAME_RE.fullmatch(verify_svc):
                        self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": f"invalid verify_service: {verify_svc}"})
                        return
                    raw_mpath = body.get("metrics_path")
                    if raw_mpath is not None:
                        m_path = str(raw_mpath).strip()
                        if (
                            not m_path.startswith("/")
                            or "://" in m_path
                            or any(ch.isspace() for ch in m_path)
                            or ".." in m_path.split("/")
                        ):
                            self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": f"invalid metrics_path: {m_path!r}"})
                            return
                    else:
                        svc_cfg = ctx.cfg.backend_services.get(verify_svc)
                        m_path = str(getattr(svc_cfg, "metrics_path", "") or "/actuator/prometheus").strip()
                    m_host, m_port, m_err = _resolve_backend_http_target(ctx, verify_svc, req_tag)
                    if not m_err and m_host and m_port > 0:
                        metrics_url = f"http://{m_host}:{m_port}{m_path}"

                code, payload = run_smoke_probe(
                    ingress_base=ctx.cfg.project.smoke_ingress_base,
                    base_domain=ctx.cfg.project.base_domain,
                    tag=req_tag,
                    path=str(body.get("path") or ""),
                    lane_header=ctx.cfg.routing.lane_header,
                    method=str(body.get("method") or "GET"),
                    req_headers=body.get("headers") if isinstance(body.get("headers"), dict) else None,
                    req_body=body.get("body"),
                    timeout=timeout_val,
                    metrics_url=metrics_url,
                )
                if code == int(HTTPStatus.BAD_REQUEST):
                    self._send_json(code, payload)
                    return

                log_matched = False
                if verify_svc and ctx.runtime is not None and code < 400:
                    try:
                        retries_val = max(1, min(5, int(body.get("verify_log_retries") if body.get("verify_log_retries") is not None else 3)))
                    except (TypeError, ValueError):
                        retries_val = 3
                    try:
                        delay_val = max(0.0, min(2.0, float(body.get("verify_log_delay") if body.get("verify_log_delay") is not None else 0.6)))
                    except (TypeError, ValueError):
                        delay_val = 0.6
                    try:
                        v_lines = max(20, min(500, int(body.get("verify_log_lines") if body.get("verify_log_lines") is not None else 120)))
                    except (TypeError, ValueError):
                        v_lines = 120
                    v_since = str(body.get("verify_log_since") or "2m").strip() or "2m"
                    v_src_raw = str(body.get("verify_log_source") or "").strip()
                    v_sources = [v_src_raw] if v_src_raw else None
                    lv = verify_smoke_log(
                        ctx.runtime,
                        verify_svc,
                        str(payload.get("tag") or req_tag),
                        str(payload.get("trace_id") or "").strip(),
                        lines=v_lines,
                        since=v_since,
                        sources=v_sources,
                        retries=retries_val,
                        retry_delay=delay_val,
                    )
                    log_matched = bool(lv.get("matched"))
                    payload["log_verification"] = lv

                route_verified, verification_method = summarize_smoke_verification(
                    log_matched,
                    payload.get("metrics_matched"),
                )
                payload["log_matched"] = log_matched
                payload["route_verified"] = route_verified
                payload["verification_method"] = verification_method
                self._send_json(code, payload)
                return

            if path.startswith("/api/v1/config/"):
                parts = [urllib.parse.unquote(seg).strip() for seg in path.removeprefix("/api/v1/config/").split("/")]
                if len(parts) == 3 and parts[2] == "refresh":
                    svc, clean_tag = parts[0], parts[1]
                    if not SERVICE_NAME_RE.fullmatch(svc) or not TAG_SAFE_RE.fullmatch(clean_tag) or clean_tag == "baseline":
                        self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "invalid service or tag"})
                        return
                    res = _trigger_actuator_refresh(ctx, svc, clean_tag)
                    ctx.store.record_audit(
                        ident.operator,
                        "config_actuator_refresh",
                        target=svc,
                        tag=clean_tag,
                        result="succeeded" if res.get("refreshed") else "skipped",
                        detail=str(res.get("detail") or "")[:200],
                        auth_source=ident.auth_source,
                    )
                    self._send_json(int(HTTPStatus.OK), res)
                    return
                if len(parts) != 2 or not parts[0] or not parts[1]:
                    self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "expected /api/v1/config/<service>/<tag>[/refresh]"})
                    return
                svc, clean_tag = parts
                if not SERVICE_NAME_RE.fullmatch(svc) or not TAG_SAFE_RE.fullmatch(clean_tag) or clean_tag == "baseline":
                    self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "invalid service or tag"})
                    return
                merged: dict[str, str] = {}
                raw_yaml = str(body.get("yaml") or body.get("raw_yaml") or "")
                if raw_yaml.strip():
                    try:
                        parsed_yaml = parse_yaml(raw_yaml)
                    except Exception as exc:
                        self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": f"invalid YAML: {exc}"})
                        return
                    if parsed_yaml is not None and not isinstance(parsed_yaml, dict):
                        self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "YAML root must be a key-value mapping"})
                        return
                    merged.update(flatten_config_dict(parsed_yaml or {}))
                raw_ov = body.get("overrides")
                if isinstance(raw_ov, dict):
                    for k, v in raw_ov.items():
                        ks = str(k).strip()
                        if ks:
                            merged[ks] = "" if v is None else str(v)
                saved = ctx.store.set_config_override(svc, clean_tag, merged, raw_yaml=raw_yaml, operator=ident.operator)
                ctx.store.record_audit(
                    ident.operator,
                    "config_override_set" if merged else "config_override_delete",
                    target=svc,
                    tag=clean_tag,
                    detail=f"keys={len(merged)}",
                    auth_source=ident.auth_source,
                )
                self._send_json(int(HTTPStatus.OK), {"ok": True, **saved})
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

            if self._try_http_fallbacks("POST"):
                return
            self._send_json(int(HTTPStatus.NOT_FOUND), {"error": "not found"})

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            if self._try_http_overrides("DELETE", path):
                return

            if not path.startswith("/api/v1/"):
                if self._try_http_fallbacks("DELETE"):
                    return
                self._send_json(int(HTTPStatus.NOT_FOUND), {"error": "not found"})
                return

            ident = self._require_auth()
            if ident is None:
                return

            if path.startswith("/api/v1/ext/"):
                qs = urllib.parse.parse_qs(parsed.query)
                self._handle_ext_route("DELETE", path, qs, None, ident)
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

            if path.startswith("/api/v1/config/"):
                parts = [urllib.parse.unquote(seg).strip() for seg in path.removeprefix("/api/v1/config/").split("/")]
                if len(parts) != 2 or not parts[0] or not parts[1]:
                    self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "expected DELETE /api/v1/config/<service>/<tag>"})
                    return
                svc, clean_tag = parts
                if not SERVICE_NAME_RE.fullmatch(svc) or not TAG_SAFE_RE.fullmatch(clean_tag) or clean_tag == "baseline":
                    self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "invalid service or tag"})
                    return
                deleted = ctx.store.delete_config_override(svc, clean_tag)
                ctx.store.record_audit(
                    ident.operator,
                    "config_override_delete",
                    target=svc,
                    tag=clean_tag,
                    detail=f"deleted={deleted}",
                    auth_source=ident.auth_source,
                )
                self._send_json(int(HTTPStatus.OK), {"ok": True, "service": svc, "tag": clean_tag, "deleted": deleted})
                return

            if path.startswith("/api/v1/tokens/"):
                tid = urllib.parse.unquote(path.removeprefix("/api/v1/tokens/")).strip("/")
                if not tid:
                    self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "token_id is required"})
                    return
                self._handle_revoke_token(tid, ident)
                return

            if self._try_http_fallbacks("DELETE"):
                return
            self._send_json(int(HTTPStatus.NOT_FOUND), {"error": "not found"})

    return ThreadingHTTPServer((host, int(port)), _Handler)
