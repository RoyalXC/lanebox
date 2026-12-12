from __future__ import annotations

import http.server
import json
import os
from pathlib import Path
import socketserver
import struct
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cli import lanectl
from lanebox.api.server import create_http_server
from lanebox.app import build_context
from lanebox.config import load_config
from lanebox.core.deploy_pipeline import DeployPipeline
from lanebox.core.runtime_driver import DockerRuntimeDriver
from lanebox.core.scheduler import NodeScheduler
from lanebox.plugins.builders.maven import MavenBuildRunner, build_maven_command, find_target_jar
from lanebox.plugins.builders.node_pnpm import PnpmBuildRunner, should_install_deps
from lanebox.plugins.jobs.xxl_job import (
    parse_xxl_jobs_from_class_bytes,
    parse_xxl_log_outcome,
    scan_artifact_xxl_handlers,
)
from lanebox.plugins.registries.config_proxy import ConfigRewriteRule, SpringConfigProxyAdapter
from lanebox.plugins.registries.nacos import NacosRegistryAdapter

REPO_ROOT = Path(__file__).resolve().parent.parent


def _build_synthetic_xxl_class_bytes(class_internal_name: str, method_name: str, handler_value: str) -> bytes:
    """Build minimal valid JVM classfile bytes containing `@XxlJob(value=...)` on `method_name`."""
    cp_entries: list[bytes] = []

    def add_utf8(s: str) -> int:
        raw = s.encode("utf-8")
        cp_entries.append(b"\x01" + struct.pack(">H", len(raw)) + raw)
        return len(cp_entries)

    def add_class(name_idx: int) -> int:
        cp_entries.append(b"\x07" + struct.pack(">H", name_idx))
        return len(cp_entries)

    c_name_utf8 = add_utf8(class_internal_name)
    this_cls = add_class(c_name_utf8)
    super_utf8 = add_utf8("java/lang/Object")
    super_cls = add_class(super_utf8)
    m_name = add_utf8(method_name)
    m_desc = add_utf8("()V")
    rva_utf8 = add_utf8("RuntimeVisibleAnnotations")
    ann_desc = add_utf8("Lcom/xxl/job/core/handler/annotation/XxlJob;")
    val_key = add_utf8("value")
    val_str = add_utf8(handler_value)

    ann_bytes = (
        struct.pack(">HH", 1, ann_desc)
        + struct.pack(">HH", 1, val_key)
        + b"s"
        + struct.pack(">H", val_str)
    )
    # Remove redundant wrapping: annotation format inside RuntimeVisibleAnnotations:
    # u2 num_annotations; { u2 type_index; u2 num_element_value_pairs; { u2 elem_name_idx; u1 tag; u2 const_idx } }
    ann_bytes = (
        struct.pack(">H", 1)
        + struct.pack(">HH", ann_desc, 1)
        + struct.pack(">H", val_key)
        + b"s"
        + struct.pack(">H", val_str)
    )
    method_attr = struct.pack(">HI", rva_utf8, len(ann_bytes)) + ann_bytes
    methods = struct.pack(">H", 1) + struct.pack(">HHHH", 0x0001, m_name, m_desc, 1) + method_attr
    header = b"\xca\xfe\xba\xbe" + struct.pack(">HHH", 0, 61, len(cp_entries) + 1)
    body = struct.pack(">HHHH", 0x0021, this_cls, super_cls, 0) + struct.pack(">H", 0) + methods + struct.pack(">H", 0)
    return header + b"".join(cp_entries) + body


class _MockXxlExecutorHandler(http.server.BaseHTTPRequestHandler):
    log_calls: int = 0
    killed: bool = False

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def do_POST(self) -> None:  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        if self.path == "/beat":
            resp = {"code": 200, "msg": "alive"}
        elif self.path == "/run":
            resp = {"code": 200, "msg": "ok"}
        elif self.path == "/log":
            self.__class__.log_calls += 1
            resp = {
                "code": 200,
                "content": {
                    "fromLineNum": body.get("fromLineNum", 1),
                    "toLineNum": 2,
                    "logContent": "step 1\n----------- xxl-job job execute end(finish) -----------\n----------- result: handleCode=200, handleMsg=done",
                    "isEnd": True,
                },
            }
        elif self.path == "/idleBeat":
            resp = {"code": 200, "msg": "idle"}
        elif self.path == "/kill":
            self.__class__.killed = True
            resp = {"code": 200, "msg": "killed"}
        else:
            resp = {"code": 404}
        raw = json.dumps(resp).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class _MockAdminCatcher(http.server.BaseHTTPRequestHandler):
    forwarded: list[tuple[str, object]] = []

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def do_POST(self) -> None:  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        self.__class__.forwarded.append((self.path, body))
        raw = json.dumps({"code": 200, "msg": "upstream-ok"}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class _TestSrv(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class M2PluginsAndRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lanebox-m2-")
        self.root = Path(self._tmp.name)
        self.cfg = load_config(REPO_ROOT / "lanebox.example.yaml")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_builders_and_registry_adapters(self) -> None:
        self.assertNotIn("clean", build_maven_command(changed_files=["src/A.java"]))
        self.assertIn("clean", build_maven_command(changed_files=["order-app/pom.xml"]))
        self.assertIn("clean", build_maven_command(force_clean=True))

        ws = self.root / "mvn-ws"
        tgt = ws / "app" / "target"
        tgt.mkdir(parents=True)
        (tgt / "original-app.jar").write_bytes(b"small")
        (tgt / "app-1.0.jar").write_bytes(b"large-boot-jar-content")
        self.assertEqual(find_target_jar(ws, "-pl app -am"), tgt / "app-1.0.jar")

        mv = MavenBuildRunner(
            build_args="-pl app -am",
            runner=lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="ok", stderr=""),
        )
        res_mv = mv.build(service="order-service", branch="feat/a", workspace_dir=str(ws))
        self.assertTrue(res_mv["ok"])
        self.assertTrue(res_mv["artifact_path"].endswith("app-1.0.jar"))

        fe_ws = self.root / "fe-ws"
        fe_ws.mkdir()
        (fe_ws / "package.json").write_text('{"name":"demo"}', encoding="utf-8")
        (fe_ws / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
        need1, h1 = should_install_deps(fe_ws)
        self.assertTrue(need1)
        (fe_ws / "node_modules").mkdir()
        need2, _ = should_install_deps(fe_ws, prev_hash=h1)
        self.assertFalse(need2)
        pbr = PnpmBuildRunner(runner=lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="built", stderr=""))
        self.assertTrue(pbr.build(service="web-console", branch="main", workspace_dir=str(fe_ws))["ok"])

        proxy = SpringConfigProxyAdapter(
            control_port=19000,
            rules=[ConfigRewriteRule(r"^app\.custom\.url$", "http://127.0.0.1:${CONTROL_PORT}/${SERVICE}/${TAG}")],
        )
        rewritten = proxy.rewrite_property_sources(
            {
                "propertySources": [
                    {
                        "name": "app",
                        "source": {
                            "xxl.job.admin.addresses": "http://job-admin:8098",
                            "app.custom.url": "http://old",
                            "other.key": "keep",
                        },
                    }
                ]
            },
            service="order-service",
            tag="feat-x",
        )
        src_kv = rewritten["propertySources"][0]["source"]
        self.assertEqual(src_kv["xxl.job.admin.addresses"], "http://127.0.0.1:19000/internal/xxl-proxy/order-service/feat-x")
        self.assertEqual(src_kv["app.custom.url"], "http://127.0.0.1:19000/order-service/feat-x")
        self.assertEqual(src_kv["other.key"], "keep")

        nacos = NacosRegistryAdapter(server_addr="127.0.0.1:8848", lane_header="X-Lane-Tag")
        flags = nacos.build_jvm_flags(service="order-service", tag="feat-x")
        self.assertIn("-Dspring.cloud.nacos.discovery.metadata.lane=feat-x", flags)

    def test_scheduler_pipeline_and_runtime_driver(self) -> None:
        sched = NodeScheduler(self.cfg)
        n, err = sched.select_node({"node-1": {"healthy": True, "mem_available_mb": 4096, "container_count": 2}})
        self.assertIsNotNone(n)
        self.assertEqual(err, "")
        n_low, _ = sched.select_node({"node-1": {"healthy": True, "mem_available_mb": 200, "container_count": 0}})
        self.assertIsNone(n_low)
        self.assertFalse(sched.check_wake_memory("node-1", {"node-1": {"healthy": True, "mem_available_mb": 200}}, force=False)[0])
        self.assertTrue(sched.check_wake_memory("node-1", {"node-1": {"healthy": True, "mem_available_mb": 200}}, force=True)[0])

        ctx = build_context(REPO_ROOT / "lanebox.example.yaml", self.root / "data")
        notified: list[tuple] = []

        class _FakeNotifier:
            provider_type = "feishu"
            def is_configured(self) -> bool: return True
            def send_event(self, **kw): notified.append(kw); return {"ok": True, "sent": True}

        pipe = DeployPipeline(
            self.cfg,
            ctx.store,
            notifiers=[_FakeNotifier()],
            worker_fn=lambda job: {"ok": False, "stage": "maven_build", "failure_summary": "compile failed"},
        )
        c1, r1 = pipe.submit(kind="backend", service="order-service", branch="feat/a", tag="feat-a", operator="alice", run_async=False)
        self.assertEqual(c1, 202)
        self.assertEqual(ctx.store.get_job(r1["job"]["job_id"])["status"], "failed")
        self.assertEqual(len(notified), 1)

        # Sleep / wake / logs / logs-summary with mocked subprocess
        ctx.instances.update(
            lambda d: d["backend"].__setitem__(
                "order-service:feat-a",
                {"service": "order-service", "tag": "feat-a", "node_id": "node-1", "container_status": "Up 5m"},
            )
        )
        fake_logs = "INFO ok\nAuthorization: Bearer secret-tok-12345\nERROR NullPointerException at line 10\nWARN slow query\n"
        drv = DockerRuntimeDriver(
            self.cfg,
            ctx.instances,
            ctx.store,
            runner=lambda cmd, **kw: SimpleNamespace(returncode=0, stdout=fake_logs if cmd[1] == "logs" else "ok", stderr=""),
        )
        sc, _ = drv.sleep_service("order-service", "feat-a", operator="alice")
        self.assertEqual(sc, 200)
        self.assertTrue(ctx.instances.read()["backend"]["order-service:feat-a"]["sleeping"])
        wc, _ = drv.wake_service("order-service", "feat-a", operator="alice")
        self.assertEqual(wc, 200)
        self.assertFalse(ctx.instances.read()["backend"]["order-service:feat-a"].get("sleeping", False))

        lc, lp = drv.fetch_logs("order-service", "feat-a", level="ERROR")
        self.assertEqual(lc, 200)
        self.assertIn("NullPointerException", lp["logs"])
        _, lall = drv.fetch_logs("order-service", "feat-a")
        self.assertNotIn("secret-tok-12345", lall["logs"])
        self.assertIn("Bearer ***", lall["logs"])

        sc_sum, sum_p = drv.summarize_logs("order-service", "feat-a")
        self.assertEqual(sc_sum, 200)
        self.assertEqual((sum_p["error_count"], sum_p["warn_count"]), (1, 1))

    def test_xxl_bytecode_scanner_and_http_proxy_and_executor(self) -> None:
        cls_bytes = _build_synthetic_xxl_class_bytes("io/lanebox/demo/SyncJob", "syncOrders", "demoSyncJob")
        parsed = parse_xxl_jobs_from_class_bytes(cls_bytes)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["handler"], "demoSyncJob")
        self.assertEqual(parsed[0]["class_name"], "io.lanebox.demo.SyncJob")

        classes_dir = self.root / "classes" / "io" / "lanebox" / "demo"
        classes_dir.mkdir(parents=True)
        (classes_dir / "SyncJob.class").write_bytes(cls_bytes)
        scanned = scan_artifact_xxl_handlers(self.root / "classes")
        self.assertEqual([h["handler"] for h in scanned], ["demoSyncJob"])
        self.assertEqual(parse_xxl_log_outcome("----------- result: handleCode=200, handleMsg=done"), ("succeeded", 200, "done"))

        _MockXxlExecutorHandler.killed = False
        _MockAdminCatcher.forwarded = []
        exec_srv = _TestSrv(("127.0.0.1", 0), _MockXxlExecutorHandler)
        admin_srv = _TestSrv(("127.0.0.1", 0), _MockAdminCatcher)
        threading.Thread(target=exec_srv.serve_forever, daemon=True).start()
        threading.Thread(target=admin_srv.serve_forever, daemon=True).start()
        exec_port = exec_srv.server_address[1]
        admin_port = admin_srv.server_address[1]

        ctx = build_context(REPO_ROOT / "lanebox.example.yaml", self.root / "api-data")
        ctx.cfg.adapters["xxl_job"]["admin_upstream"] = f"http://127.0.0.1:{admin_port}"
        ctx.instances.update(
            lambda d: d["backend"].__setitem__(
                "order-service:feat-job",
                {
                    "service": "order-service",
                    "tag": "feat-job",
                    "node_id": "node-1",
                    "artifact_path": str(self.root / "classes"),
                    "container_status": "Up 2m",
                },
            )
        )
        httpd = create_http_server(ctx, host="127.0.0.1", port=0)
        api_port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base_url = f"http://127.0.0.1:{api_port}"

        try:
            import urllib.error
            import urllib.request

            # 1. X-Forwarded-For rejected with 403 on loopback proxy
            req_xff = urllib.request.Request(
                f"{base_url}/internal/xxl-proxy/order-service/feat-job/api/registry",
                data=b"{}",
                headers={"Content-Type": "application/json", "X-Forwarded-For": "10.0.0.1"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req_xff, timeout=5)
            self.assertEqual(cm.exception.code, 403)

            # 2. Direct loopback /api/registry records dynamic executor port and forwards upstream
            reg_req = urllib.request.Request(
                f"{base_url}/internal/xxl-proxy/order-service/feat-job/api/registry",
                data=json.dumps({"registryKey": "order-service", "registryValue": f"http://127.0.0.1:{exec_port}/"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(reg_req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
            self.assertEqual(len(_MockAdminCatcher.forwarded), 1)

            # 3. Authenticated CLI xxl-list, xxl-trigger --wait, and xxl-kill
            admin_tok = "m2-admin-secret"
            with patch.dict(os.environ, {"LANEBOX_ADMIN_TOKEN": admin_tok, "LANEBOX_URL": base_url, "LANEBOX_TOKEN": admin_tok}, clear=False):
                self.assertEqual(lanectl.main(["xxl-list", "--service", "order-service", "--tag", "feat-job", "--json"]), 0)
                self.assertEqual(
                    lanectl.main(["xxl-trigger", "--service", "order-service", "--tag", "feat-job", "--handler", "demoSyncJob", "--wait", "--json"]),
                    0,
                )
                # Synthetic callback intercepted locally without hitting upstream admin
                runs = ctx.store.list_xxl_job_runs("order-service", "feat-job", limit=5)
                cb_req = urllib.request.Request(
                    f"{base_url}/internal/xxl-proxy/order-service/feat-job/api/callback",
                    data=json.dumps([{"logId": runs[0]["log_id"], "handleCode": 200, "handleMsg": "ok"}]).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(cb_req, timeout=5) as cb_r:
                    self.assertEqual(cb_r.status, 200)
                self.assertEqual(len(_MockAdminCatcher.forwarded), 1)

                # Non-synthetic Admin callback forwarded cleanly
                real_cb = urllib.request.Request(
                    f"{base_url}/internal/xxl-proxy/order-service/feat-job/api/callback",
                    data=json.dumps([{"logId": 1001, "handleCode": 200, "handleMsg": "admin"}]).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                urllib.request.urlopen(real_cb, timeout=5).read()
                self.assertEqual(len(_MockAdminCatcher.forwarded), 2)

                self.assertEqual(lanectl.main(["xxl-kill", "--service", "order-service", "--tag", "feat-job", "--handler", "demoSyncJob", "--json"]), 0)
                self.assertTrue(_MockXxlExecutorHandler.killed)

                # Verify /api/v1/plugins endpoint
                p_req = urllib.request.Request(f"{base_url}/api/v1/plugins", headers={"Authorization": f"Bearer {admin_tok}"})
                plugins = json.loads(urllib.request.urlopen(p_req, timeout=5).read().decode("utf-8"))
                self.assertEqual({p["plugin_id"]: p["enabled"] for p in plugins["plugins"]}["rocketmq"], False)
        finally:
            httpd.shutdown()
            httpd.server_close()
            exec_srv.shutdown()
            exec_srv.server_close()
            admin_srv.shutdown()
            admin_srv.server_close()
