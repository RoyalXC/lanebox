from __future__ import annotations

import http.server
import json
import os
from pathlib import Path
import socketserver
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from lanebox.api.server import create_http_server
from lanebox.app import build_context
from lanebox.config import ClusterNodeConfig
from lanebox.core.scheduler import NodeScheduler
from lanebox.store.sqlite_store import SQLiteStore


class _Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class M9V060DashboardAndApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lanebox-m9-")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_cfg(self, extra_yaml: str = "") -> Path:
        cfg_file = self.root / "lanebox.yaml"
        cfg_file.write_text(
            f"""
project:
  name: m9-demo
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
  admin_token_env: M9_ADMIN_TOKEN
  trusted_internal_cidrs: ["127.0.0.1/32"]
cluster:
  container_prefix: m9-lane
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
    user-service:
      repo_url: https://example.com/user.git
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

    def test_sqlite_store_pagination_audit_cap_and_24h_counts(self) -> None:
        store = SQLiteStore(self.root / "lanebox.db")
        for idx in range(230):
            store.record_audit(
                "alice" if idx % 2 == 0 else "bob",
                "deploy_backend" if idx % 3 == 0 else "sleep_service",
                target=f"svc-{idx % 5}",
                tag=f"feat-{idx % 7}",
                detail=f"entry #{idx}",
            )

        all_audit = store.list_audit(limit=300)
        self.assertEqual(len(all_audit), 230)

        a_rows, a_meta = store.query_audit_paginated(page=2, page_size=15, action="deploy_backend", operator="alice")
        self.assertEqual(a_meta["total"], 230)
        self.assertGreater(a_meta["filtered_total"], 20)
        self.assertEqual(a_meta["page"], 2)
        self.assertEqual(len(a_rows), 15)
        self.assertEqual(a_meta["operators"], ["alice", "bob"])
        self.assertIn("deploy_backend", a_meta["actions"])

        for idx in range(12):
            st = "failed" if idx % 3 == 0 else "succeeded"
            store.upsert_job(
                f"job-{idx:03d}",
                kind="backend",
                service="order-service" if idx % 2 == 0 else "user-service",
                branch=f"feat/b-{idx}",
                tag=f"feat-{idx}",
                operator="alice" if idx < 7 else "bob",
                status=st,
                stage="done",
            )
        j_rows, j_meta = store.query_jobs_paginated(page=1, page_size=3, status="failed", q="order-service")
        self.assertEqual(j_meta["total"], 12)
        self.assertEqual(j_meta["page_size"], 3)
        self.assertTrue(all(r["status"] == "failed" and r["service"] == "order-service" for r in j_rows))

        stats_24h = store.count_jobs_since("")
        self.assertEqual(stats_24h["total"], 12)
        self.assertEqual(stats_24h["failed"], 4)
        self.assertEqual(stats_24h["succeeded"], 8)
        self.assertEqual(stats_24h["success_rate"], 66.7)

    def test_node_scheduler_telemetry_fields(self) -> None:
        cfg_path = self._write_cfg()
        ctx = build_context(cfg_path, self.root / "data")
        snap = NodeScheduler(ctx.cfg).probe_node(ClusterNodeConfig(id="node-1"))
        for key in ("mem_available_mb", "mem_total_mb", "disk_total_gb", "disk_used_gb", "disk_free_gb", "cpu_cores", "load1"):
            self.assertIn(key, snap)
        self.assertGreaterEqual(int(snap["cpu_cores"]), 1)
        self.assertIsInstance(snap["disk_total_gb"], float)

    def test_v060_http_dashboard_pagination_retry_matrix_and_config_baseline(self) -> None:
        actuator_hits: list[str] = []

        class _MockRemote(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                if self.path.startswith("/config/order-service/"):
                    body = json.dumps(
                        {
                            "name": "order-service",
                            "propertySources": [
                                {
                                    "name": "order-test.yml",
                                    "source": {
                                        "feature.batchSize": "200",
                                        "spring.datasource.password": "topsecret-pw",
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
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:  # noqa: N802
                if self.path == "/actuator/refresh":
                    actuator_hits.append(self.path)
                    body = b'["feature.rateLimit"]'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        remote_srv = _Srv(("127.0.0.1", 0), _MockRemote)
        remote_port = remote_srv.server_address[1]
        threading.Thread(target=remote_srv.serve_forever, daemon=True).start()

        cfg_path = self._write_cfg(
            f"""
adapters:
  config_proxy:
    enabled: true
    upstream_url: http://127.0.0.1:{remote_port}/config
    default_profile: test
"""
        )
        old_tok = os.environ.get("M9_ADMIN_TOKEN")
        os.environ["M9_ADMIN_TOKEN"] = "m9-admin-secret"
        ctx = build_context(cfg_path, self.root / "data")
        ctx.store.upsert_job(
            "job-fail-1",
            kind="backend",
            service="order-service",
            branch="feat/v6",
            tag="feat-v6",
            operator="alice",
            status="failed",
            stage="build",
        )
        ctx.store.upsert_job(
            "job-run-1",
            kind="backend",
            service="user-service",
            branch="feat/run",
            tag="feat-run",
            operator="bob",
            status="running",
            stage="start",
        )
        for idx in range(215):
            ctx.store.record_audit("alice", "deploy_backend", target="order-service", tag="feat-v6", detail=f"a-{idx}")
        ctx.store.set_config_override("order-service", "feat-v6", {"feature.rateLimit": "50"}, raw_yaml="feature:\n  rateLimit: 50\n", operator="alice")
        ctx.instances.update(
            lambda doc: doc["backend"].__setitem__(
                "order-service:feat-v6",
                {
                    "service": "order-service",
                    "tag": "feat-v6",
                    "branch": "feat/v6",
                    "http_port": remote_port,
                    "container_status": "Up 1 minute",
                    "sleeping": False,
                },
            )
        )

        srv = create_http_server(ctx, host="127.0.0.1", port=0)
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            hdrs = {"Authorization": "Bearer m9-admin-secret"}

            with urllib.request.urlopen(f"{base}/favicon.svg", timeout=5) as r_fav:
                self.assertEqual(r_fav.status, 200)
                self.assertIn("image/svg+xml", r_fav.headers.get("Content-Type", ""))
                self.assertIn("<svg", r_fav.read().decode("utf-8"))

            for p_ui in ("/", "/lanebox"):
                with urllib.request.urlopen(f"{base}{p_ui}", timeout=5) as r_ui:
                    html_txt = r_ui.read().decode("utf-8")
                    for marker in ("job-dialog", "matrix-dialog", "row-action-popover", "config-dialog", "mq-dialog", "toast-region", 'closedby="any"'):
                        self.assertIn(marker, html_txt)

            with urllib.request.urlopen(urllib.request.Request(f"{base}/api/v1/status", headers=hdrs), timeout=5) as r_st:
                st = json.loads(r_st.read().decode("utf-8"))
                self.assertIn("overview_summary", st)
                self.assertEqual((st.get("override_counts") or {}).get("order-service:feat-v6"), 1)

            with urllib.request.urlopen(urllib.request.Request(f"{base}/api/v1/jobs?page=1&page_size=1&q=order", headers=hdrs), timeout=5) as r_jb:
                jb = json.loads(r_jb.read().decode("utf-8"))
                self.assertEqual(len(jb["jobs"]), 1)
                self.assertEqual(jb["pagination"]["total"], 2)
                self.assertEqual(jb["pagination"]["filtered_total"], 1)

            # Retry failed job succeeds
            with urllib.request.urlopen(
                urllib.request.Request(
                    f"{base}/api/v1/jobs/job-fail-1/retry",
                    data=b"{}",
                    headers={**hdrs, "Content-Type": "application/json"},
                    method="POST",
                ),
                timeout=5,
            ) as r_rt:
                rt = json.loads(r_rt.read().decode("utf-8"))
                self.assertTrue(rt["ok"])
                retried_jid = str((rt.get("job") or {}).get("job_id") or "")
                self.assertTrue(retried_jid.startswith("job-"))
                for _ in range(40):
                    rjob = ctx.store.get_job(retried_jid) or {}
                    if rjob.get("status") in ("succeeded", "failed", "cancelled"):
                        break
                    threading.Event().wait(0.05)

            # Retry active running job rejected with 409
            with self.assertRaises(urllib.error.HTTPError) as ctx_err:
                urllib.request.urlopen(
                    urllib.request.Request(
                        f"{base}/api/v1/jobs/job-run-1/retry",
                        data=b"{}",
                        headers={**hdrs, "Content-Type": "application/json"},
                        method="POST",
                    ),
                    timeout=5,
                )
            self.assertEqual(ctx_err.exception.code, 409)

            # Audit pagination and lifted limit
            with urllib.request.urlopen(urllib.request.Request(f"{base}/api/v1/audit?limit=300", headers=hdrs), timeout=5) as r_au_all:
                au_all = json.loads(r_au_all.read().decode("utf-8"))
                self.assertGreater(len(au_all["items"]), 205)

            with urllib.request.urlopen(
                urllib.request.Request(f"{base}/api/v1/audit?page=2&page_size=10&action=deploy_backend", headers=hdrs),
                timeout=5,
            ) as r_au_pg:
                au_pg = json.loads(r_au_pg.read().decode("utf-8"))
                self.assertEqual(len(au_pg["items"]), 10)
                self.assertEqual(au_pg["pagination"]["page"], 2)

            # Config baseline with secret masking + Actuator refresh
            with urllib.request.urlopen(
                urllib.request.Request(f"{base}/api/v1/config/order-service/feat-v6?include_baseline=1", headers=hdrs),
                timeout=5,
            ) as r_cfg:
                cfg_pay = json.loads(r_cfg.read().decode("utf-8"))
                self.assertIn("feature.batchSize: 200", cfg_pay.get("baseline_yaml") or "")
                self.assertNotIn("topsecret-pw", cfg_pay.get("baseline_yaml") or "")
                self.assertIn("******", cfg_pay.get("baseline_yaml") or "")

            with urllib.request.urlopen(
                urllib.request.Request(
                    f"{base}/api/v1/config/order-service/feat-v6/refresh",
                    data=b"{}",
                    headers={**hdrs, "Content-Type": "application/json"},
                    method="POST",
                ),
                timeout=5,
            ) as r_ref:
                ref_pay = json.loads(r_ref.read().decode("utf-8"))
                self.assertTrue(ref_pay["refreshed"])
                self.assertEqual(len(actuator_hits), 1)
        finally:
            srv.shutdown()
            srv.server_close()
            remote_srv.shutdown()
            remote_srv.server_close()
            if old_tok is None:
                os.environ.pop("M9_ADMIN_TOKEN", None)
            else:
                os.environ["M9_ADMIN_TOKEN"] = old_tok
