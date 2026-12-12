#!/usr/bin/env python3
"""Pure-stdlib JSON-RPC 2.0 Stdio MCP server exposing LaneBox tools to AI Coding Agents."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from cli.lanectl import _detect_local_git_plan, api_call, normalize_tag
from lanebox import __version__

PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "lane_health",
        "description": "Check LaneBox control plane health and metadata (read-only).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "lane_plan",
        "description": "Inspect a local Git repository for branch status, lane tag normalization, and SQL/migration diffs (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "Local Git repo path (defaults to cwd)"},
                "tag": {"type": "string", "description": "Optional custom lane tag"},
            },
        },
    },
    {
        "name": "lane_status",
        "description": "Fetch overall swimlane summary and running backend instances (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {"tag": {"type": "string", "description": "Optional tag filter"}},
        },
    },
    {
        "name": "lane_matrix",
        "description": "Fetch service-by-service routing matrix (lane hit vs baseline fallback) for a tag (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {"tag": {"type": "string", "description": "Lane tag or baseline"}},
            "required": ["tag"],
        },
    },
    {
        "name": "lane_smoke",
        "description": "Send an SSRF-guarded HTTP smoke probe through the local edge ingress for a lane.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tag": {"type": "string"},
                "path": {"type": "string", "description": "Must start with '/'"},
                "method": {"type": "string", "enum": ["GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS"]},
                "body": {"type": "string"},
                "verify_service": {"type": "string", "description": "Optional backend service to verify trace_id in container logs"},
            },
            "required": ["tag", "path"],
        },
    },
    {
        "name": "lane_logs_summary",
        "description": "Summarize container ERROR/WARN counts and Top error signatures (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "service": {"type": "string"},
                "tag": {"type": "string"},
            },
            "required": ["service", "tag"],
        },
    },
    {
        "name": "lane_logs_query",
        "description": "Query filtered recent container log lines (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "service": {"type": "string"},
                "tag": {"type": "string"},
                "level": {"type": "string", "enum": ["ERROR", "WARN"]},
                "q": {"type": "string"},
                "lines": {"type": "integer", "minimum": 1, "maximum": 500},
            },
            "required": ["service", "tag"],
        },
    },
    {
        "name": "lane_xxl_list",
        "description": "List discovered @XxlJob handlers and executor online status for a lane service (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "service": {"type": "string"},
                "tag": {"type": "string"},
                "q": {"type": "string"},
            },
            "required": ["service", "tag"],
        },
    },
    {
        "name": "lane_xxl_trigger",
        "description": "Trigger a @XxlJob handler directly against a lane container executor.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "service": {"type": "string"},
                "tag": {"type": "string"},
                "handler": {"type": "string"},
                "params": {"type": "string"},
            },
            "required": ["service", "tag", "handler"],
        },
    },
    {
        "name": "lane_sleep",
        "description": "Stop container(s) in a lane to reclaim memory while keeping artifacts and ports.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tag": {"type": "string"},
                "service": {"type": "string"},
            },
            "required": ["tag"],
        },
    },
    {
        "name": "lane_wake",
        "description": "Start previously sleeping container(s) in a lane after memory headroom check.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tag": {"type": "string"},
                "service": {"type": "string"},
                "force": {"type": "boolean"},
            },
            "required": ["tag"],
        },
    },
    {
        "name": "lane_renew",
        "description": "Extend lane TTL expiration by N days (1-14).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tag": {"type": "string"},
                "days": {"type": "integer", "minimum": 1, "maximum": 14},
                "service": {"type": "string"},
            },
            "required": ["tag"],
        },
    },
    {
        "name": "lane_deploy",
        "description": "Submit a Git -> Build -> Container/Static deployment job into a swimlane.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "service": {"type": "string"},
                "branch": {"type": "string"},
                "kind": {"type": "string", "enum": ["backend", "frontend"]},
                "tag": {"type": "string"},
                "jvm_xmx": {"type": "string"},
                "if_running": {"type": "string", "enum": ["queue", "reject", "supersede"]},
                "force_clean": {"type": "boolean"},
            },
            "required": ["service", "branch"],
        },
    },
    {
        "name": "lane_teardown",
        "description": "Tear down a single service container or an entire swimlane.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tag": {"type": "string"},
                "service": {"type": "string"},
            },
            "required": ["tag"],
        },
    },
    {
        "name": "lane_nodes",
        "description": "Probe cluster worker node free memory and running container counts (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {"refresh": {"type": "boolean"}},
        },
    },
    {
        "name": "lane_routes",
        "description": "Fetch live dynamic service-to-lane route table for downstream fallback routers (read-only).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "lane_job_log",
        "description": "Read persistent build/startup log lines for a deployment job ID (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string"},
                "lines": {"type": "integer", "minimum": 1, "maximum": 2000},
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "lane_plugins",
        "description": "List built-in workbench plugins, dynamic extension modules, and custom builders (read-only).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "lane_config_get",
        "description": "Read per-(service, tag) Spring Cloud Config overrides stored in LaneBox (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "service": {"type": "string"},
                "tag": {"type": "string"},
            },
            "required": ["service", "tag"],
        },
    },
    {
        "name": "lane_config_set",
        "description": "Set or clear per-(service, tag) Spring Cloud Config overrides (YAML or flattened key-value map).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "service": {"type": "string"},
                "tag": {"type": "string"},
                "yaml": {"type": "string", "description": "Optional YAML overrides document"},
                "overrides": {"type": "object", "description": "Optional flat key-value string map"},
                "clear": {"type": "boolean", "description": "Delete overrides when true"},
            },
            "required": ["service", "tag"],
        },
    },
]


def _conn() -> tuple[str, str]:
    base = (os.environ.get("LANEBOX_URL") or "http://127.0.0.1:18099").strip().rstrip("/")
    tok = (os.environ.get("LANEBOX_TOKEN") or "").strip()
    return base, tok


def dispatch_tool(name: str, args: dict[str, Any] | None) -> dict[str, Any]:
    """Execute one MCP tool call and return JSON-serializable result."""
    p = args or {}
    base, tok = _conn()

    if name == "lane_health":
        return api_call(base, "", "GET", "/api/v1/health")
    if name == "lane_plan":
        repo_dir = Path(str(p.get("repo") or ".")).expanduser().resolve()
        return _detect_local_git_plan(repo_dir, p.get("tag"))
    if name == "lane_status":
        q = f"?tag={urllib.parse.quote(normalize_tag(p['tag']))}" if p.get("tag") else ""
        return api_call(base, tok, "GET", f"/api/v1/status{q}")
    if name == "lane_matrix":
        t = str(p.get("tag") or "baseline")
        clean = "baseline" if t == "baseline" else normalize_tag(t)
        return api_call(base, tok, "GET", f"/api/v1/lanes?tag={urllib.parse.quote(clean)}")
    if name == "lane_smoke":
        smoke_body: dict[str, Any] = {
            "tag": normalize_tag(str(p["tag"])),
            "path": str(p["path"]),
            "method": str(p.get("method") or "GET"),
            "body": p.get("body"),
        }
        if p.get("verify_service"):
            smoke_body["verify_service"] = str(p["verify_service"])
        return api_call(base, tok, "POST", "/api/v1/smoke", body=smoke_body)
    if name == "lane_logs_summary":
        svc, tag = str(p["service"]), normalize_tag(str(p["tag"]))
        return api_call(base, tok, "GET", f"/api/v1/logs/{urllib.parse.quote(svc)}/{urllib.parse.quote(tag)}/summary")
    if name == "lane_logs_query":
        svc, tag = str(p["service"]), normalize_tag(str(p["tag"]))
        qp: dict[str, Any] = {"lines": int(p.get("lines") or 120)}
        if p.get("level"):
            qp["level"] = p["level"]
        if p.get("q"):
            qp["q"] = p["q"]
        return api_call(
            base,
            tok,
            "GET",
            f"/api/v1/logs/{urllib.parse.quote(svc)}/{urllib.parse.quote(tag)}?{urllib.parse.urlencode(qp)}",
        )
    if name == "lane_xxl_list":
        svc, tag = str(p["service"]), normalize_tag(str(p["tag"]))
        q = f"?q={urllib.parse.quote(str(p['q']))}" if p.get("q") else ""
        return api_call(base, tok, "GET", f"/api/v1/xxl/{urllib.parse.quote(svc)}/{urllib.parse.quote(tag)}/handlers{q}")
    if name == "lane_xxl_trigger":
        svc, tag = str(p["service"]), normalize_tag(str(p["tag"]))
        return api_call(
            base,
            tok,
            "POST",
            f"/api/v1/xxl/{urllib.parse.quote(svc)}/{urllib.parse.quote(tag)}/trigger",
            body={"handler": str(p["handler"]), "params": str(p.get("params") or "")},
        )
    if name == "lane_sleep":
        tag = normalize_tag(str(p["tag"]))
        svc = str(p.get("service") or "").strip()
        path = f"/api/v1/services/{urllib.parse.quote(svc)}/{urllib.parse.quote(tag)}/sleep" if svc else f"/api/v1/lanes/{urllib.parse.quote(tag)}/sleep"
        return api_call(base, tok, "POST", path, body={})
    if name == "lane_wake":
        tag = normalize_tag(str(p["tag"]))
        svc = str(p.get("service") or "").strip()
        path = f"/api/v1/services/{urllib.parse.quote(svc)}/{urllib.parse.quote(tag)}/wake" if svc else f"/api/v1/lanes/{urllib.parse.quote(tag)}/wake"
        return api_call(base, tok, "POST", path, body={"force": bool(p.get("force"))})
    if name == "lane_renew":
        tag = normalize_tag(str(p["tag"]))
        body: dict[str, Any] = {"days": int(p.get("days") or 3)}
        if p.get("service"):
            body["service"] = str(p["service"])
        return api_call(base, tok, "POST", f"/api/v1/lanes/{urllib.parse.quote(tag)}/renew", body=body)
    if name == "lane_deploy":
        deploy_body: dict[str, Any] = {
            "kind": str(p.get("kind") or "backend"),
            "service": str(p["service"]),
            "branch": str(p["branch"]),
            "if_running": str(p.get("if_running") or "queue"),
            "force_clean": bool(p.get("force_clean")),
        }
        if p.get("tag"):
            deploy_body["tag"] = normalize_tag(str(p["tag"]))
        if p.get("jvm_xmx"):
            deploy_body["jvm_xmx"] = str(p["jvm_xmx"])
        return api_call(base, tok, "POST", "/api/v1/deploy", body=deploy_body)
    if name == "lane_teardown":
        tag = normalize_tag(str(p["tag"]))
        svc = str(p.get("service") or "").strip()
        path = f"/api/v1/services/{urllib.parse.quote(svc)}/{urllib.parse.quote(tag)}" if svc else f"/api/v1/lanes/{urllib.parse.quote(tag)}"
        return api_call(base, tok, "DELETE", path, timeout=60)
    if name == "lane_nodes":
        q = "?refresh=1" if p.get("refresh") else ""
        return api_call(base, tok, "GET", f"/api/v1/nodes{q}")
    if name == "lane_routes":
        return api_call(base, tok, "GET", "/api/v1/routes")
    if name == "lane_job_log":
        jid = urllib.parse.quote(str(p["job_id"]))
        lines = int(p.get("lines") or 200)
        return api_call(base, tok, "GET", f"/api/v1/jobs/{jid}/log?lines={lines}")
    if name == "lane_plugins":
        return api_call(base, tok, "GET", "/api/v1/plugins")
    if name == "lane_config_get":
        svc = urllib.parse.quote(str(p["service"]))
        tag = urllib.parse.quote(normalize_tag(str(p["tag"])))
        return api_call(base, tok, "GET", f"/api/v1/config/{svc}/{tag}")
    if name == "lane_config_set":
        svc = urllib.parse.quote(str(p["service"]))
        tag = urllib.parse.quote(normalize_tag(str(p["tag"])))
        if p.get("clear"):
            return api_call(base, tok, "DELETE", f"/api/v1/config/{svc}/{tag}")
        cfg_body: dict[str, Any] = {}
        if p.get("yaml") is not None:
            cfg_body["yaml"] = str(p["yaml"])
        if isinstance(p.get("overrides"), dict):
            cfg_body["overrides"] = p["overrides"]
        return api_call(base, tok, "POST", f"/api/v1/config/{svc}/{tag}", body=cfg_body)

    raise ValueError(f"Unknown tool: {name}")


def handle_rpc_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 request/notification dict and return optional response dict."""
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "notifications/initialized":
        return None
    if msg_id is None:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "lanebox-mcp", "version": __version__},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        tname = str(params.get("name") or "")
        targs = params.get("arguments")
        try:
            res = dispatch_tool(tname, targs if isinstance(targs, dict) else {})
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": f"Tool error: {exc}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> int:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError as exc:
            err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            sys.stdout.write(json.dumps(err) + "\n")
            sys.stdout.flush()
            continue
        if isinstance(msg, dict):
            resp = handle_rpc_message(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
