"""Local bearer / header token authentication provider."""

from __future__ import annotations

import hmac
import os
from typing import Mapping

from ..plugins.base import Identity
from ..store.sqlite_store import SQLiteStore


class LocalTokenAuthProvider:
    """Validates `Authorization: Bearer ...` or `X-LaneBox-Token` against admin env or SQLite personal tokens."""

    def __init__(self, store: SQLiteStore, *, admin_token_env: str = "LANEBOX_ADMIN_TOKEN") -> None:
        self.store = store
        self.admin_token_env = admin_token_env

    @staticmethod
    def _extract_token(headers: Mapping[str, str]) -> str:
        lower = {str(k).lower(): str(v).strip() for k, v in headers.items()}
        custom = lower.get("x-lanebox-token", "")
        if custom:
            return custom
        auth = lower.get("authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return ""

    def authenticate(self, headers: Mapping[str, str]) -> Identity | None:
        token = self._extract_token(headers)
        if not token:
            return None

        admin_secret = str(os.environ.get(self.admin_token_env) or "").strip()
        if admin_secret and hmac.compare_digest(token.encode("utf-8"), admin_secret.encode("utf-8")):
            lower = {str(k).lower(): str(v).strip() for k, v in headers.items()}
            op = lower.get("x-lanebox-operator", "").strip() or "admin"
            return Identity(user_id="admin", operator=op, role="admin", auth_source="admin_token")

        rec = self.store.verify_personal_token(token)
        if rec is not None:
            return Identity(
                user_id=str(rec["token_id"]),
                operator=str(rec["operator"]),
                role="member",
                auth_source="personal_token",
            )
        return None
