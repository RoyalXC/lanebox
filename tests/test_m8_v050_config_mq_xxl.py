from __future__ import annotations

import http.server
import io
import json
import os
from pathlib import Path
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import zipfile

from cli import lanectl
from lanebox.api.server import create_http_server
from lanebox.app import LaneBoxContext, build_context
from lanebox.config import load_config
from lanebox.core.deploy_pipeline import DeployPipeline
from lanebox.core.runtime_driver import DockerRuntimeDriver
from lanebox.core.xxl_coordinator import XxlJobCoordinator
from lanebox.plugins.jobs.xxl_job import scan_artifact_xxl_handlers
from lanebox.plugins.registries.config_proxy import (
    ConfigRewriteRule,
    SpringConfigProxyAdapter,
    flatten_config_dict,
)
from lanebox.plugins.registry import PluginRegistry
from lanebox.store.instances_repo import InstancesRepo
from lanebox.store.sqlite_store import SQLiteStore
from mcp import server as mcp_server
from tests.test_m2_plugins_and_runtime import _build_synthetic_xxl_class_bytes


class _Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class M8V050FeatureTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lanebox-m8-")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_cfg(self, extra_yaml: str = "") -> Path:
        cfg_file = self.root / "lanebox.yaml"
        cfg_file.write_text(
            f"""
project:
  name: m8-demo
  base_domain: lane.example.test
  upstream_gateway: http://127.0.0.1:8080
  smoke_ingress_base: http://127.0.0.1:8080
  default_entry_path: /
  ttl_days: 3
routing:
  lane_header: X-Lane-Tag
  tag_sources: [subdomain, header, cookie]
security:
  auth_mode: local_token
  admin_token_env: M8_ADMIN_TOKEN
  trusted_internal_cidrs: ["127.0.0.1/32"]
cluster:
  container_prefix: m8-lane
  min_free_mem_mb: 256
  nodes:
    - id: node-1
      mode: local
      ip: 127.0.0.1
      max_containers: 8
services:
  backend:
    order-service:
      repo_url: https://example.com/order.git
      default_xmx: 512m
  frontend:
    web-app:
      repo_url: https://example.com/web.git
{extra_yaml}
""".strip()
            + "\n",
            encoding="utf-8",
        )
        return cfg_file

    def test_store_config_overrides_crud_and_flatten(self) -> None:
        store = SQLiteStore(self.root / "lanebox.db")
        empty = store.get_config_override("order-service", "feat-a")
        self.assertEqual(empty["overrides"], {})
        self.assertEqual(empty["raw_yaml"], "")

        flat = flatten_config_dict(
            {
                "feature": {"enabled": True, "timeout_ms": 1500},
                "endpoints": ["http://a", "http://b"],
            }
        )
        self.assertEqual(
            flat,
            {
                "feature.enabled": "true",
                "feature.timeout_ms": "1500",
                "endpoints[0]": "http://a",
                "endpoints[1]": "http://b",
            },
        )

        saved = store.set_config_override(
            "order-service",
            "feat-a",
            flat,
            raw_yaml="feature:\n  enabled: true\n",
            operator="alice",
        )
        self.assertEqual(saved["updated_by"], "alice")
        self.assertEqual(saved["overrides"]["feature.enabled"], "true")

        items = store.list_config_overrides(service="order-service")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["tag"], "feat-a")

        self.assertTrue(store.delete_config_override("order-service", "feat-a"))
        self.assertFalse(store.delete_config_override("order-service", "feat-a"))

        base_payload = {"name": "order-service", "propertySources": [{"name": "upstream", "source": {"k": "v"}}]}
        injected = SpringConfigProxyAdapter.inject_overrides(
            base_payload,
            service="order-service",
            tag="feat-a",
            overrides={"feature.enabled": "true"},
        )
        self.assertEqual(injected["propertySources"][0]["name"], "lanebox-override:order-service:feat-a")
        self.assertEqual(injected["propertySources"][0]["source"]["feature.enabled"], "true")

    def test_config_api_config_proxy_svc_rules_and_extra_dashboard_scripts(self) -> None:
        upstream_hits: list[str] = []

        class _UpstreamCfgHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                upstream_hits.append(self.path)
                body = json.dumps(
                    {
                        "name": "order-service",
                        "profiles": ["test"],
                        "propertySources": [
                            {
                                "name": "configserver:order-service-test.yml",
                                "source": {
                                    "xxl-job.adminAddresses": "http://xxl-admin.internal:8080/xxl-job-admin",
                                    "xxl-job.accessToken": "secret-tok-123",
                                    "custom.target": "http://old-target:9000",
                                },
                            }
                        ],
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        up_srv = _Srv(("127.0.0.1", 0), _UpstreamCfgHandler)
        up_port = up_srv.server_address[1]
        up_t = threading.Thread(target=up_srv.serve_forever, daemon=True)
        up_t.start()

        cfg_path = self._write_cfg(
            f"""
adapters:
  config_proxy:
    enabled: true
    upstream_url: http://127.0.0.1:{up_port}/config
    default_profile: test
    rules:
      - match_key_regex: '^custom\\.target$'
        rewrite: http://127.0.0.1:${{CONTROL_PORT}}/custom/${{SERVICE}}/${{TAG}}
  xxl_job:
    enabled: true
plugins:
  extra_dashboard_scripts:
    - /__custom/overlay.js
"""
        )

        old_tok = os.environ.get("M8_ADMIN_TOKEN")
        os.environ["M8_ADMIN_TOKEN"] = "m8-admin-secret"
        ctx = build_context(cfg_path, self.root / "data", control_port=18123)
        srv = create_http_server(ctx, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        srv_t = threading.Thread(target=srv.serve_forever, daemon=True)
        srv_t.start()
        base = f"http://127.0.0.1:{port}"
        try:
            # Verify dashboard HTML script injection on / and /lanebox
            for p in ("/", "/lanebox"):
                with urllib.request.urlopen(f"{base}{p}", timeout=5) as resp:
                    html_txt = resp.read().decode("utf-8")
                    self.assertIn('<script src="/__custom/overlay.js"></script>', html_txt)
                    self.assertIn("config-dialog", html_txt)
                    self.assertIn("mq-dialog", html_txt)
            with urllib.request.urlopen(f"{base}/assets/js/app.js", timeout=5) as resp:
                self.assertIn("openConfigModal", resp.read().decode("utf-8"))

            # Set per-(service, tag) overrides via HTTP API (YAML + overrides dict)
            req = urllib.request.Request(
                f"{base}/api/v1/config/order-service/feat-cfg",
                data=json.dumps(
                    {
                        "yaml": "feature:\n  gray_flag: true\n",
                        "overrides": {"feature.note": "hello"},
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": "Bearer m8-admin-secret"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                saved = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(saved["ok"])
                self.assertEqual(saved["overrides"]["feature.gray_flag"], "true")
                self.assertEqual(saved["overrides"]["feature.note"], "hello")

            # List via GET /api/v1/config
            req_ls = urllib.request.Request(
                f"{base}/api/v1/config?service=order-service",
                headers={"Authorization": "Bearer m8-admin-secret"},
            )
            with urllib.request.urlopen(req_ls, timeout=5) as resp:
                listed = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(len(listed["items"]), 1)

            # Verify /internal/config-proxy-svc/ rewrites rules + xxl-admin + injects overrides + caches token
            with urllib.request.urlopen(
                f"{base}/internal/config-proxy-svc/order-service/feat-cfg/order-service/test",
                timeout=5,
            ) as resp:
                cp = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(cp["propertySources"][0]["name"], "lanebox-override:order-service:feat-cfg")
                self.assertEqual(cp["propertySources"][0]["source"]["feature.gray_flag"], "true")
                upstream_src = cp["propertySources"][1]["source"]
                self.assertEqual(
                    upstream_src["xxl-job.adminAddresses"],
                    "http://127.0.0.1:18123/internal/xxl-proxy/order-service/feat-cfg",
                )
                self.assertEqual(
                    upstream_src["custom.target"],
                    "http://127.0.0.1:18123/custom/order-service/feat-cfg",
                )
            self.assertEqual(upstream_hits[-1], "/config/order-service/test")

            assert ctx.xxl is not None
            self.assertEqual(ctx.xxl._resolve_access_token("order-service", "feat-cfg"), "secret-tok-123")

            # Delete config override
            req_del = urllib.request.Request(
                f"{base}/api/v1/config/order-service/feat-cfg",
                headers={"Authorization": "Bearer m8-admin-secret"},
                method="DELETE",
            )
            with urllib.request.urlopen(req_del, timeout=5) as resp:
                self.assertTrue(json.loads(resp.read().decode("utf-8"))["deleted"])

            # Verify lanectl config CLI round-trip
            yaml_file = self.root / "ov.yaml"
            yaml_file.write_text("demo:\n  retries: 5\n", encoding="utf-8")
            with patch.dict(os.environ, {"LANEBOX_URL": base, "LANEBOX_TOKEN": "m8-admin-secret"}):
                rc_set = lanectl.main(
                    [
                        "--url",
                        base,
                        "config",
                        "--service",
                        "order-service",
                        "--tag",
                        "feat-cli",
                        "--yaml-file",
                        str(yaml_file),
                        "--set",
                        "demo.mode=strict",
                        "--json",
                    ]
                )
                self.assertEqual(rc_set, 0)
                self.assertEqual(
                    ctx.store.get_config_override("order-service", "feat-cli")["overrides"],
                    {"demo.mode": "strict", "demo.retries": "5"},
                )
                rc_clr = lanectl.main(
                    [
                        "--url",
                        base,
                        "config",
                        "--service",
                        "order-service",
                        "--tag",
                        "feat-cli",
                        "--clear",
                        "--json",
                    ]
                )
                self.assertEqual(rc_clr, 0)
                self.assertEqual(ctx.store.get_config_override("order-service", "feat-cli")["overrides"], {})
        finally:
            srv.shutdown()
            srv.server_close()
            up_srv.shutdown()
            up_srv.server_close()
            if old_tok is None:
                os.environ.pop("M8_ADMIN_TOKEN", None)
            else:
                os.environ["M8_ADMIN_TOKEN"] = old_tok

    def test_unpacked_nested_lib_jar_scan_and_cold_start_token_and_artifact_roots(self) -> None:
        biz_cls = _build_synthetic_xxl_class_bytes("com/example/order/BillingJob", "syncInvoices", "billingSyncJob")
        skipped_cls = _build_synthetic_xxl_class_bytes("org/springframework/IgnoredJob", "run", "shouldNotAppear")

        def _make_jar_bytes(entry_name: str, cls_bytes: bytes) -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr(entry_name, cls_bytes)
            return buf.getvalue()

        # 1. Unpacked directory with BOOT-INF/lib/*.jar
        unpacked = self.root / "artifacts" / "order-service" / "feat-xxl" / "app-unpacked"
        (unpacked / "BOOT-INF" / "classes").mkdir(parents=True, exist_ok=True)
        (unpacked / "BOOT-INF" / "lib").mkdir(parents=True, exist_ok=True)
        (unpacked / "BOOT-INF" / "lib" / "order-biz-1.0.jar").write_bytes(
            _make_jar_bytes("com/example/order/BillingJob.class", biz_cls)
        )
        (unpacked / "BOOT-INF" / "lib" / "spring-boot-starter-3.0.jar").write_bytes(
            _make_jar_bytes("org/springframework/IgnoredJob.class", skipped_cls)
        )

        found_unpacked = scan_artifact_xxl_handlers(unpacked)
        self.assertEqual([h["handler"] for h in found_unpacked], ["billingSyncJob"])

        # 2. Fat JAR containing BOOT-INF/lib/*.jar
        fat_jar = self.root / "app.jar"
        with zipfile.ZipFile(fat_jar, "w") as zf:
            zf.writestr("BOOT-INF/lib/order-biz-1.0.jar", _make_jar_bytes("com/example/order/BillingJob.class", biz_cls))
            zf.writestr("BOOT-INF/lib/guava-33.0.jar", _make_jar_bytes("org/springframework/IgnoredJob.class", skipped_cls))
        found_fat = scan_artifact_xxl_handlers(fat_jar)
        self.assertEqual([h["handler"] for h in found_fat], ["billingSyncJob"])

        # 3. Cold-start config-center token resolution (hit & negative cache) + artifact_roots fallback
        hits: list[str] = []

        class _CfgSrv(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                hits.append(self.path)
                if self.path == "/order-service/test":
                    payload = {"propertySources": [{"name": "app", "source": {"xxl.job.accessToken": "cold-tok-999"}}]}
                    raw = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                else:
                    raw = json.dumps({"propertySources": []}).encode("utf-8")
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = _Srv(("127.0.0.1", 0), _CfgSrv)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            art_tmpl = str(self.root / "artifacts" / "{service}" / "{tag}" / "app-unpacked")
            cfg_path = self._write_cfg(
                f"""
adapters:
  config_proxy:
    enabled: true
    upstream_url: http://127.0.0.1:{port}
    default_profile: test
  xxl_job:
    enabled: true
    artifact_roots:
      - "{art_tmpl}"
"""
            )
            cfg = load_config(cfg_path)
            store = SQLiteStore(self.root / "xxl.db")
            inst = InstancesRepo(self.root / "instances.json")
            # Intentionally omit artifact_path so artifact_roots template fallback triggers
            inst.update(
                lambda d: d["backend"].__setitem__(
                    "order-service:feat-xxl",
                    {"service": "order-service", "tag": "feat-xxl", "branch": "feat/xxl", "http_port": 18080},
                )
            )
            coord = XxlJobCoordinator(cfg, store, inst)
            code, res = coord.list_handlers("order-service", "feat-xxl")
            self.assertEqual(code, 200)
            self.assertEqual([h["handler"] for h in res["handlers"]], ["billingSyncJob"])

            tok = coord._resolve_access_token("order-service", "feat-xxl")
            self.assertEqual(tok, "cold-tok-999")
            # Miss populates negative cache so repeated lookups don't hammer config center
            self.assertEqual(coord._resolve_access_token("missing-svc", "feat-xxl"), "")
            self.assertEqual(coord._resolve_access_token("missing-svc", "feat-xxl"), "")
            self.assertEqual(hits.count("/missing-svc/test"), 1)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_restart_service_pipeline_options_and_mcp_config_tools(self) -> None:
        cfg_path = self._write_cfg()
        cfg = load_config(cfg_path)
        store = SQLiteStore(self.root / "rt.db")
        inst = InstancesRepo(self.root / "rt-instances.json")
        inst.update(
            lambda d: d["backend"].__setitem__(
                "order-service:feat-r",
                {
                    "service": "order-service",
                    "tag": "feat-r",
                    "node_id": "node-1",
                    "sleeping": True,
                    "container_status": "Stopped",
                },
            )
        )
        cmds: list[list[str]] = []

        def _fake_run(cmd, capture_output=True, text=True, timeout=30, check=False):  # noqa: ANN001
            cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        driver = DockerRuntimeDriver(cfg, inst, store, runner=_fake_run)
        old_tok = os.environ.get("M8_ADMIN_TOKEN")
        os.environ["M8_ADMIN_TOKEN"] = "m8-admin-secret"
        captured_options: list[dict] = []

        def _exec_job(payload: dict) -> dict:
            captured_options.append(dict(payload.get("options") or {}))
            return {"ok": True, "commit_sha": "abc1234"}

        pipeline = DeployPipeline(cfg, store, worker_fn=_exec_job)
        ctx = LaneBoxContext(
            cfg=cfg,
            store=store,
            instances=inst,
            auth=build_context(cfg_path, self.root / "auth-data").auth,
            web_dir=Path(__file__).resolve().parent.parent / "lanebox" / "web",
            runtime=driver,
            pipeline=pipeline,
            plugin_registry=PluginRegistry(),
        )
        srv = create_http_server(ctx, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{port}"
        try:
            # 1. Restart service via HTTP endpoint
            req = urllib.request.Request(
                f"{base}/api/v1/services/order-service/feat-r/restart",
                data=b"{}",
                headers={"Content-Type": "application/json", "Authorization": "Bearer m8-admin-secret"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(body["ok"])
            self.assertEqual(cmds, [["docker", "restart", "-t", "10", "m8-lane-order-service-feat-r"]])
            meta = (inst.read().get("backend") or {}).get("order-service:feat-r") or {}
            self.assertFalse(meta.get("sleeping"))
            self.assertEqual(meta["container_status"], "Up (restarted)")

            # 2. DeployPipeline options passthrough via /api/v1/deploy
            req_dep = urllib.request.Request(
                f"{base}/api/v1/deploy",
                data=json.dumps(
                    {
                        "kind": "backend",
                        "service": "order-service",
                        "branch": "feat/mq-opt",
                        "tag": "feat-mq-opt",
                        "options": {"mq_mode": "GRAY", "entry_path": "/orders"},
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": "Bearer m8-admin-secret"},
                method="POST",
            )
            with urllib.request.urlopen(req_dep, timeout=5) as resp:
                self.assertEqual(resp.status, 202)
            for _ in range(30):
                if captured_options:
                    break
                threading.Event().wait(0.05)
            self.assertEqual(captured_options, [{"mq_mode": "GRAY", "entry_path": "/orders"}])

            # 3. MCP lane_config_set & lane_config_get tools
            with patch.dict(os.environ, {"LANEBOX_URL": base, "LANEBOX_TOKEN": "m8-admin-secret"}):
                set_res = mcp_server.dispatch_tool(
                    "lane_config_set",
                    {
                        "service": "order-service",
                        "tag": "feat-r",
                        "overrides": {"feature.x": "1"},
                        "yaml": "feature:\n  y: 2\n",
                    },
                )
                self.assertTrue(set_res["ok"])
                self.assertEqual(set_res["overrides"], {"feature.y": "2", "feature.x": "1"})

                get_res = mcp_server.dispatch_tool(
                    "lane_config_get",
                    {"service": "order-service", "tag": "feat-r"},
                )
                self.assertEqual(get_res["overrides"], {"feature.y": "2", "feature.x": "1"})
        finally:
            srv.shutdown()
            srv.server_close()
            if old_tok is None:
                os.environ.pop("M8_ADMIN_TOKEN", None)
            else:
                os.environ["M8_ADMIN_TOKEN"] = old_tok


if __name__ == "__main__":
    unittest.main()
