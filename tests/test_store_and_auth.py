from __future__ import annotations

import base64
import hashlib
import hmac
import http.server
import json
import os
from pathlib import Path
import socketserver
import tempfile
import threading
import unittest
from unittest.mock import patch

from lanebox.auth.local_token import LocalTokenAuthProvider
from lanebox.config import NotifierProviderConfig
from lanebox.plugins.notifiers.webhook import WebhookNotifier, sign_feishu_hmac
from lanebox.store.instances_repo import InstancesRepo
from lanebox.store.sqlite_store import SQLiteStore


class _WebhookCatcher(http.server.BaseHTTPRequestHandler):
    received: list[dict] = []

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def do_POST(self) -> None:  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        self.__class__.received.append(body)
        resp = json.dumps({"code": 0, "msg": "ok"}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self.end_headers()
        self.wfile.write(resp)


class _TestHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class StoreAuthAndNotifierTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lanebox-store-")
        self.root = Path(self._tmp.name)
        self.store = SQLiteStore(self.root / "lanebox.db")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_audit_and_personal_token_auth(self) -> None:
        issued = self.store.create_personal_token("alice", label="ci")
        self.assertTrue(issued["token"].startswith("lbt_"))
        self.store.record_audit("alice", "deploy", target="order-service", tag="feat-1", detail="ok")
        audits = self.store.list_audit(limit=10)
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["operator"], "alice")

        auth = LocalTokenAuthProvider(self.store, admin_token_env="LANEBOX_TEST_ADMIN")
        with patch.dict(os.environ, {"LANEBOX_TEST_ADMIN": "admin-secret-value"}, clear=False):
            id_admin = auth.authenticate({"Authorization": "Bearer admin-secret-value", "X-LaneBox-Operator": "ops"})
            self.assertIsNotNone(id_admin)
            assert id_admin is not None
            self.assertEqual((id_admin.role, id_admin.operator), ("admin", "ops"))

            id_member = auth.authenticate({"X-LaneBox-Token": issued["token"]})
            self.assertIsNotNone(id_member)
            assert id_member is not None
            self.assertEqual((id_member.role, id_member.operator), ("member", "alice"))

            self.assertIsNone(auth.authenticate({"Authorization": "Bearer wrong-token"}))
            self.assertTrue(self.store.revoke_personal_token(issued["token_id"]))
            self.assertIsNone(auth.authenticate({"X-LaneBox-Token": issued["token"]}))

    def test_instances_repo_atomic_update(self) -> None:
        repo = InstancesRepo(self.root / "instances.json")
        repo.update(lambda d: d["backend"].__setitem__("svc:t1", {"service": "svc", "tag": "t1"}))
        loaded = repo.read()
        self.assertIn("svc:t1", loaded["backend"])

    def test_dedup_and_webhook_notifier(self) -> None:
        self.assertTrue(self.store.should_send_notification("k1", cooldown_sec=0))
        self.store.mark_notification_sent("k1", "sent")
        self.assertFalse(self.store.should_send_notification("k1", cooldown_sec=0))
        self.assertEqual(self.store.clear_notification_dedup_prefix("k"), 1)
        self.assertTrue(self.store.should_send_notification("k1", cooldown_sec=0))

        self.store.mark_notification_sent("cool", "now")
        self.assertFalse(self.store.should_send_notification("cool", cooldown_sec=3600))
        with self.store._connect() as conn:
            conn.execute("UPDATE notify_dedup SET sent_at = '2020-01-01T00:00:00+00:00' WHERE dedup_key = 'cool'")
            conn.commit()
        self.assertTrue(self.store.should_send_notification("cool", cooldown_sec=3600))

        ts, sec = "1700000000", "signing-secret"
        expected = base64.b64encode(hmac.new(f"{ts}\n{sec}".encode("utf-8"), b"", hashlib.sha256).digest()).decode()
        self.assertEqual(sign_feishu_hmac(ts, sec), expected)

        cfg = NotifierProviderConfig(
            type="feishu",
            webhook_url_env="LANEBOX_TEST_HOOK",
            secret_env="LANEBOX_TEST_SEC",
            events=("deploy_failed",),
        )
        notifier = WebhookNotifier(cfg, self.store, dashboard_url="https://deploy.lane.example.test")

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LANEBOX_TEST_HOOK", None)
            self.assertFalse(notifier.is_configured())
            res_none = notifier.send_event(event="deploy_failed", title="fail", lines=["details"], dedup_key="j1")
            self.assertEqual(res_none["reason"], "not_configured")

        _WebhookCatcher.received = []
        srv = _TestHTTPServer(("127.0.0.1", 0), _WebhookCatcher)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            port = srv.server_address[1]
            with patch.dict(
                os.environ,
                {"LANEBOX_TEST_HOOK": f"http://127.0.0.1:{port}/hook", "LANEBOX_TEST_SEC": sec},
                clear=False,
            ):
                self.assertTrue(notifier.is_configured())
                r1 = notifier.send_event(event="deploy_failed", title="Build Failed", lines=["stage=mvn"], dedup_key="j1")
                self.assertTrue(r1["sent"])
                r2 = notifier.send_event(event="deploy_failed", title="Build Failed", lines=["stage=mvn"], dedup_key="j1")
                self.assertEqual(r2["reason"], "deduplicated")
                self.assertEqual(len(_WebhookCatcher.received), 1)
                msg = _WebhookCatcher.received[0]
                self.assertEqual(msg["msg_type"], "interactive")
                self.assertEqual(msg["sign"], sign_feishu_hmac(msg["timestamp"], sec))
        finally:
            srv.shutdown()
            srv.server_close()
