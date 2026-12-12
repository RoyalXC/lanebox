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
from ..core.lane_lifecycle import build_lane_matrix, build_lanes_summary, renew_lane_ttl
from ..core.smoke_probe import TAG_SAFE_RE, run_smoke_probe
from ..plugins.base import AuthProvider, Identity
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

        def _read_json(self, max_bytes: int = 131072) -> dict[str, Any] | None:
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
                parsed = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "invalid JSON body"})
                return None
            if not isinstance(parsed, dict):
                self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "JSON body must be an object"})
                return None
            return parsed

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
            if not path.startswith("/api/v1/"):
                self._send_json(int(HTTPStatus.NOT_FOUND), {"error": "not found"})
                return

            ident = self._require_auth()
            if ident is None:
                return

            body = self._read_json()
            if body is None:
                return

            if path.startswith("/api/v1/lanes/") and path.endswith("/renew"):
                middle = urllib.parse.unquote(path.removeprefix("/api/v1/lanes/").removesuffix("/renew")).strip("/")
                if not middle or "/" in middle:
                    self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "expected /api/v1/lanes/<tag>/renew"})
                    return
                code, payload = renew_lane_ttl(
                    ctx.cfg,
                    ctx.instances,
                    ctx.store,
                    middle,
                    days=body.get("days") or ctx.cfg.project.ttl_days,
                    service=body.get("service"),
                    operator=ident.operator,
                    auth_source=ident.auth_source,
                )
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
