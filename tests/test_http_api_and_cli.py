from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from cli import lanectl
from lanebox.api.server import create_http_server
from lanebox.app import build_context

REPO_ROOT = Path(__file__).resolve().parent.parent


class HttpApiAndCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lanebox-api-")
        self.data_dir = Path(self._tmp.name)
        self.ctx = build_context(REPO_ROOT / "lanebox.example.yaml", self.data_dir)
        self.ctx.instances.update(
            lambda d: d["backend"].__setitem__(
                "order-service:feat-web",
                {
                    "service": "order-service",
                    "tag": "feat-web",
                    "branch": "feat/web",
                    "commit": "deadbeef",
                    "operator": "bob",
                    "container_status": "Up 5m",
                    "expires_at": "2026-01-01T00:00:00+00:00",
                },
            )
        )
        self.httpd = create_http_server(self.ctx, host="127.0.0.1", port=0)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._tmp.cleanup()

    def _get(self, path: str, token: str = "") -> tuple[int, bytes]:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        req = urllib.request.Request(f"{self.base_url}{path}", headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def test_static_health_auth_and_routes(self) -> None:
        st_home, body_home = self._get("/")
        self.assertEqual(st_home, 200)
        self.assertIn(b"LaneBox Control Plane", body_home)

        st_trav, _ = self._get("/assets/../lanebox.example.yaml")
        self.assertEqual(st_trav, 403)

        st_hlth, body_hlth = self._get("/api/v1/health")
        self.assertEqual(st_hlth, 200)
        self.assertTrue(json.loads(body_hlth)["ok"])

        st_unauth, _ = self._get("/api/v1/status")
        self.assertEqual(st_unauth, 401)

        admin_tok = "test-admin-secret"
        with patch.dict(os.environ, {"LANEBOX_ADMIN_TOKEN": admin_tok, "LANEBOX_URL": self.base_url, "LANEBOX_TOKEN": admin_tok}, clear=False):
            # Issue personal token over HTTP
            req = urllib.request.Request(
                f"{self.base_url}/api/v1/tokens",
                data=json.dumps({"operator": "carol", "label": "local"}).encode("utf-8"),
                headers={"Authorization": f"Bearer {admin_tok}", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                tok_resp = json.loads(r.read().decode("utf-8"))
            member_tok = tok_resp["token_info"]["token"]
            self.assertTrue(member_tok.startswith("lbt_"))

            # Verify CLI works cleanly against live test server with issued member token
            with patch.dict(os.environ, {"LANEBOX_TOKEN": member_tok}, clear=False):
                self.assertEqual(lanectl.main(["health", "--json"]), 0)
                self.assertEqual(lanectl.main(["status", "--json"]), 0)
                self.assertEqual(lanectl.main(["lanes", "--tag", "feat-web", "--json"]), 0)
                self.assertEqual(lanectl.main(["renew", "--tag", "feat-web", "--days", "4", "--json"]), 0)
                self.assertEqual(lanectl.main(["plan", "--repo", str(REPO_ROOT), "--json"]), 0)

            audits = self.ctx.store.list_audit(limit=10)
            actions = [a["action"] for a in audits]
            self.assertIn("token_issue", actions)
            self.assertIn("ttl_renew", actions)
