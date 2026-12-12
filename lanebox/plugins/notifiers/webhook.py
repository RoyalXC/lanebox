"""Webhook and Feishu interactive card notifier with HMAC signing and SQLite deduplication."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from typing import Any
import urllib.error
import urllib.request

from ...config import NotifierProviderConfig
from ...store.sqlite_store import SQLiteStore


def sign_feishu_hmac(timestamp: str, secret: str) -> str:
    """Compute Feishu custom-bot HMAC-SHA256 base64 signature."""
    payload = f"{timestamp}\n{secret}".encode("utf-8")
    digest = hmac.new(payload, b"", digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


class WebhookNotifier:
    """Implements the `Notifier` protocol for Feishu cards and generic JSON webhooks."""

    def __init__(self, cfg: NotifierProviderConfig, store: SQLiteStore | None = None, *, dashboard_url: str = "") -> None:
        self.cfg = cfg
        self.provider_type = cfg.type
        self.store = store
        self.dashboard_url = dashboard_url

    def _creds(self) -> tuple[str, str]:
        url = str(os.environ.get(self.cfg.webhook_url_env) or "").strip()
        secret = str(os.environ.get(self.cfg.secret_env) or "").strip() if self.cfg.secret_env else ""
        return url, secret

    def is_configured(self) -> bool:
        url, _ = self._creds()
        return bool(url and url.startswith(("https://", "http://")))

    def send_event(
        self,
        *,
        event: str,
        title: str,
        lines: list[str],
        dedup_key: str = "",
        cooldown_sec: int = 0,
        color: str = "blue",
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        if self.cfg.events and event not in self.cfg.events and event != "test":
            return {"ok": False, "sent": False, "reason": "event_disabled"}
        url, secret = self._creds()
        if not url or not url.startswith(("https://", "http://")):
            return {"ok": False, "sent": False, "reason": "not_configured"}

        if dedup_key and self.store is not None:
            if not self.store.should_send_notification(dedup_key, cooldown_sec=cooldown_sec):
                return {"ok": True, "sent": False, "reason": "deduplicated"}

        body = self._build_payload(event=event, title=title, lines=lines, color=color, secret=secret)
        req = urllib.request.Request(
            url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(4096).decode("utf-8", errors="replace")
                parsed = json.loads(raw) if raw.strip().startswith("{") else {}
                code = parsed.get("code", parsed.get("StatusCode", 0)) if isinstance(parsed, dict) else 0
                if resp.status < 300 and int(code or 0) == 0:
                    if dedup_key and self.store is not None:
                        self.store.mark_notification_sent(dedup_key, detail=title[:120])
                    return {"ok": True, "sent": True, "status": resp.status}
                return {"ok": False, "sent": False, "status": resp.status, "error": raw[:200]}
        except urllib.error.HTTPError as exc:
            err = exc.read(512).decode("utf-8", errors="replace")
            return {"ok": False, "sent": False, "status": exc.code, "error": err[:200]}
        except Exception as exc:
            return {"ok": False, "sent": False, "error": str(exc)[:200]}

    def _build_payload(
        self,
        *,
        event: str,
        title: str,
        lines: list[str],
        color: str,
        secret: str,
    ) -> dict[str, Any]:
        if self.provider_type == "feishu":
            elements: list[dict[str, Any]] = [
                {
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": "\n".join(ln for ln in lines if ln)},
                }
            ]
            if self.dashboard_url:
                elements.append(
                    {
                        "tag": "action",
                        "actions": [
                            {
                                "tag": "button",
                                "text": {"tag": "plain_text", "content": "Open Dashboard"},
                                "type": "default",
                                "url": self.dashboard_url,
                            }
                        ],
                    }
                )
            payload: dict[str, Any] = {
                "msg_type": "interactive",
                "card": {
                    "config": {"wide_screen_mode": True},
                    "header": {"template": color, "title": {"tag": "plain_text", "content": title[:120]}},
                    "elements": elements,
                },
            }
            if secret:
                ts = str(int(time.time()))
                payload["timestamp"] = ts
                payload["sign"] = sign_feishu_hmac(ts, secret)
            return payload

        return {
            "event": event,
            "title": title,
            "color": color,
            "lines": [ln for ln in lines if ln],
            "dashboard_url": self.dashboard_url,
        }
