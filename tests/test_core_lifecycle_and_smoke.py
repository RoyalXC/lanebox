from __future__ import annotations

import http.server
import json
import os
from pathlib import Path
import socketserver
import subprocess
import tempfile
import threading
import unittest

from lanebox.config import load_config
from lanebox.core.git_inspector import detect_sql_changes, normalize_tag
from lanebox.core.lane_lifecycle import build_lane_matrix, build_lanes_summary, renew_lane_ttl
from lanebox.core.smoke_probe import run_smoke_probe
from lanebox.store.instances_repo import InstancesRepo
from lanebox.store.sqlite_store import SQLiteStore

REPO_ROOT = Path(__file__).resolve().parent.parent


class _SmokeUpstream(http.server.BaseHTTPRequestHandler):
    seen: list[dict] = []

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        hdrs = {k.lower(): v for k, v in self.headers.items()}
        self.__class__.seen.append({"path": self.path, "headers": hdrs})
        payload = json.dumps({"ok": True, "traceId": "trace-demo-42"}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Trace-Id", "trace-demo-42")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class _TestHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class CoreLifecycleAndSmokeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lanebox-core-")
        self.root = Path(self._tmp.name)
        self.cfg = load_config(REPO_ROOT / "lanebox.example.yaml")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_normalize_tag_and_git_sql_detection(self) -> None:
        self.assertEqual(normalize_tag("Feat/Order_123"), "feat-order-123")
        long_tag = normalize_tag("feature-" + "x" * 70)
        self.assertLessEqual(len(long_tag), 55)
        with self.assertRaises(ValueError):
            normalize_tag("///")

        git_repo = self.root / "sample-repo"
        git_repo.mkdir()
        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test User",
            "GIT_AUTHOR_EMAIL": "tester@example.com",
            "GIT_COMMITTER_NAME": "Test User",
            "GIT_COMMITTER_EMAIL": "tester@example.com",
        }
        subprocess.run(["git", "init", "-b", "main", str(git_repo)], check=True, capture_output=True)
        (git_repo / "README.md").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(git_repo), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(git_repo), "commit", "-m", "init"], check=True, capture_output=True, env=git_env)

        subprocess.run(["git", "-C", str(git_repo), "checkout", "-b", "feat/add-table"], check=True, capture_output=True)
        (git_repo / "db" / "migration").mkdir(parents=True)
        (git_repo / "db" / "migration" / "V2__orders.sql").write_text("SELECT 1;\n", encoding="utf-8")
        (git_repo / "OrderController.java").write_text("class OrderController {}\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(git_repo), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(git_repo), "commit", "-m", "add migration"], check=True, capture_output=True, env=git_env)

        sql_files = detect_sql_changes(git_repo, base_branch="main")
        self.assertEqual(sql_files, ["db/migration/V2__orders.sql"])

    def test_lane_matrix_and_ttl_renew(self) -> None:
        store = SQLiteStore(self.root / "lanebox.db")
        repo = InstancesRepo(self.root / "instances.json")
        repo.update(
            lambda d: (
                d["backend"].__setitem__(
                    "order-service:feat-a",
                    {
                        "service": "order-service",
                        "tag": "feat-a",
                        "branch": "feat/a",
                        "commit": "abc12345",
                        "operator": "alice",
                        "container_status": "Up 10m",
                        "expires_at": "2026-01-01T00:00:00+00:00",
                    },
                ),
                d["frontend"].__setitem__(
                    "feat-a",
                    {"service": "web-console", "tag": "feat-a", "branch": "feat/a", "expires_at": "2026-01-01T00:00:00+00:00"},
                ),
            )
        )
        inst = repo.read()
        lanes = build_lanes_summary(self.cfg, inst)
        self.assertEqual(len(lanes), 1)
        self.assertEqual(lanes[0]["running_count"], 1)

        matrix = build_lane_matrix(self.cfg, inst, "feat-a")
        modes = {r["service"]: r["route_mode"] for r in matrix["services_matrix"]}
        self.assertEqual(modes["order-service"], "lane")
        self.assertEqual(modes["auth-service"], "baseline")
        self.assertEqual(matrix["frontend"]["source"], "version")

        store.mark_notification_sent("ttl_expiring:feat-a:order-service", "warned")
        c_bad, _ = renew_lane_ttl(self.cfg, repo, store, "baseline", days=3)
        self.assertEqual(c_bad, 400)
        c_ok, res = renew_lane_ttl(self.cfg, repo, store, "feat-a", days=5, operator="alice")
        self.assertEqual(c_ok, 200)
        self.assertEqual(len(res["renewed"]), 2)
        self.assertTrue(store.should_send_notification("ttl_expiring:feat-a:order-service", cooldown_sec=0))

    def test_smoke_probe_ssrf_and_headers(self) -> None:
        for bad in ("https://evil.example.com/a", "//evil.example.com/a", "relative/path", "/a/../etc/passwd", "/a b"):
            code, err = run_smoke_probe(
                ingress_base="http://127.0.0.1:1",
                base_domain="lane.example.test",
                tag="feat-a",
                path=bad,
            )
            self.assertEqual(code, 400, f"expected 400 for {bad!r}, got {code}: {err}")

        _SmokeUpstream.seen = []
        srv = _TestHTTPServer(("127.0.0.1", 0), _SmokeUpstream)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            port = srv.server_address[1]
            code, payload = run_smoke_probe(
                ingress_base=f"http://127.0.0.1:{port}",
                base_domain="lane.example.test",
                tag="feat-a",
                path="/api/orders?id=1",
                lane_header="X-Lane-Tag",
                req_headers={"X-Lane-Tag": "spoofed", "X-Custom": "ok"},
            )
            self.assertEqual(code, 200)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["trace_id"], "trace-demo-42")
            cap = _SmokeUpstream.seen[0]
            self.assertEqual(cap["headers"].get("host"), "feat-a.lane.example.test")
            self.assertEqual(cap["headers"].get("x-lane-tag"), "feat-a")
            self.assertEqual(cap["headers"].get("x-custom"), "ok")
        finally:
            srv.shutdown()
            srv.server_close()
