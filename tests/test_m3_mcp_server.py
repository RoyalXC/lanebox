from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from lanebox.api.server import create_http_server
from lanebox.app import build_context

REPO_ROOT = Path(__file__).resolve().parent.parent


class McpStdioServerTests(unittest.TestCase):
    def test_mcp_stdio_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lanebox-mcp-") as tmp:
            data_dir = Path(tmp)
            ctx = build_context(REPO_ROOT / "lanebox.example.yaml", data_dir)
            ctx.instances.update(
                lambda d: d["backend"].__setitem__(
                    "order-service:feat-mcp",
                    {
                        "service": "order-service",
                        "tag": "feat-mcp",
                        "branch": "feat/mcp",
                        "commit": "abc123",
                        "operator": "alice",
                        "container_status": "Up 1m",
                        "expires_at": "2026-01-01T00:00:00+00:00",
                    },
                )
            )
            httpd = create_http_server(ctx, host="127.0.0.1", port=0)
            port = httpd.server_address[1]
            threading.Thread(target=httpd.serve_forever, daemon=True).start()

            try:
                messages = [
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "lane_health", "arguments": {}}},
                    {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "lane_matrix", "arguments": {"tag": "feat-mcp"}}},
                    {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "lane_plan", "arguments": {"repo": str(REPO_ROOT)}}},
                    {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "lane_renew", "arguments": {"tag": "feat-mcp", "days": 3}}},
                    {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "lane_nodes", "arguments": {}}},
                    {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "lane_deploy", "arguments": {"service": "order-service", "branch": "feat/mcp-queued", "tag": "feat-mcp-q"}}},
                    {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "lane_teardown", "arguments": {"tag": "feat-mcp"}}},
                    {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "lane_routes", "arguments": {}}},
                    {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "lane_plugins", "arguments": {}}},
                ]
                stdin_payload = "\n".join(json.dumps(m) for m in messages) + "\n"
                env = {
                    **os.environ,
                    "LANEBOX_URL": f"http://127.0.0.1:{port}",
                    "LANEBOX_TOKEN": "mcp-test-admin",
                    "LANEBOX_ADMIN_TOKEN": "mcp-test-admin",
                    "PYTHONPATH": str(REPO_ROOT),
                }
                with patch.dict(os.environ, {"LANEBOX_ADMIN_TOKEN": "mcp-test-admin"}, clear=False):
                    # Replace worker_fn so test deploy stays queued without cloning remote example-org URL
                    assert ctx.pipeline is not None
                    ctx.pipeline._worker_fn = None
                    proc = subprocess.run(
                        [sys.executable, "-m", "mcp.server"],
                        input=stdin_payload,
                        capture_output=True,
                        text=True,
                        env=env,
                        cwd=str(REPO_ROOT),
                        timeout=15,
                        check=True,
                    )
                responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
                by_id = {r["id"]: r for r in responses}
                from lanebox import __version__
                self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "lanebox-mcp")
                self.assertEqual(by_id[1]["result"]["serverInfo"]["version"], __version__)
                tool_names = [t["name"] for t in by_id[2]["result"]["tools"]]
                self.assertEqual(len(tool_names), 20)
                for expected in (
                    "lane_smoke",
                    "lane_xxl_trigger",
                    "lane_deploy",
                    "lane_teardown",
                    "lane_nodes",
                    "lane_routes",
                    "lane_job_log",
                    "lane_plugins",
                    "lane_config_get",
                    "lane_config_set",
                ):
                    self.assertIn(expected, tool_names)

                for req_id in (3, 4, 5, 6, 7, 8, 9, 10, 11):
                    self.assertFalse(by_id[req_id]["result"]["isError"], by_id[req_id])

                mat = json.loads(by_id[4]["result"]["content"][0]["text"])
                modes = {s["service"]: s["route_mode"] for s in mat["services_matrix"]}
                self.assertEqual(modes["order-service"], "lane")
                self.assertEqual(modes["auth-service"], "baseline")
            finally:
                httpd.shutdown()
                httpd.server_close()
