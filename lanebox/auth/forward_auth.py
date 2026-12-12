"""Forward-Auth identity provider and composite multi-provider auth chain."""

from __future__ import annotations

import ipaddress
from typing import Any, Mapping

from ..plugins.base import Identity

_LOOPBACK_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
)


class ForwardAuthProvider:
    """Trusts reverse-proxy `X-Forwarded-User` / `X-Forwarded-Role` headers strictly from trusted CIDRs."""

    def __init__(
        self,
        *,
        trusted_cidrs: tuple[str, ...] = (),
        user_header: str = "X-Forwarded-User",
        role_header: str = "X-Forwarded-Role",
        admin_users: tuple[str, ...] = (),
    ) -> None:
        self.user_header = user_header.lower()
        self.role_header = role_header.lower()
        self.admin_users = {str(u).strip() for u in admin_users if str(u).strip()}
        self._trusted_nets = list(_LOOPBACK_NETS)
        for raw in trusted_cidrs:
            s = str(raw or "").strip()
            if not s:
                continue
            self._trusted_nets.append(ipaddress.ip_network(s, strict=False))

    def is_trusted_client(self, client_ip: str) -> bool:
        ip_str = str(client_ip or "").strip()
        if not ip_str:
            return False
        try:
            addr = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        return any(addr in net for net in self._trusted_nets)

    def authenticate(self, headers: Mapping[str, str], *, client_ip: str = "") -> Identity | None:
        if not self.is_trusted_client(client_ip):
            return None
        lower = {str(k).lower(): str(v).strip() for k, v in headers.items()}
        user = lower.get(self.user_header, "").strip()
        if not user or any(ch.isspace() or ch in "\r\n" for ch in user):
            return None
        raw_role = lower.get(self.role_header, "").strip().lower()
        if user in self.admin_users or raw_role == "admin":
            role = "admin"
        else:
            role = "member"
        return Identity(
            user_id=user,
            operator=user,
            role=role,
            auth_source="forward_auth",
        )


class CompositeAuthProvider:
    """Evaluates an ordered chain of `AuthProvider` instances until one returns an `Identity`."""

    def __init__(self, providers: list[Any]) -> None:
        self.providers = [p for p in providers if p is not None]

    def authenticate(self, headers: Mapping[str, str], *, client_ip: str = "") -> Identity | None:
        for prov in self.providers:
            try:
                ident = prov.authenticate(headers, client_ip=client_ip)
            except TypeError:
                ident = prov.authenticate(headers)
            if ident is not None:
                return ident
        return None
