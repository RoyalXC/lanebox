"""Nacos discovery metadata adapter for microservice swimlane registration."""

from __future__ import annotations

import json
import time
from typing import Callable
import urllib.parse
import urllib.request


class NacosRegistryAdapter:
    """Produces Spring Cloud Alibaba Nacos discovery properties, JVM flags, and readiness checks."""

    name = "nacos"

    def __init__(self, *, server_addr: str = "", namespace: str = "", lane_header: str = "X-Lane-Tag") -> None:
        self.server_addr = server_addr
        self.namespace = namespace
        self.lane_header = lane_header

    def rewrite_properties(self, properties: dict[str, str], *, service: str, tag: str) -> dict[str, str]:
        _ = service
        out = dict(properties)
        out["spring.cloud.nacos.discovery.metadata.lane"] = tag
        out["spring.cloud.nacos.discovery.metadata.lane-header"] = self.lane_header
        out["spring.cloud.nacos.discovery.ephemeral"] = "true"
        if self.server_addr:
            out["spring.cloud.nacos.discovery.server-addr"] = self.server_addr
        if self.namespace:
            out["spring.cloud.nacos.discovery.namespace"] = self.namespace
        return out

    def build_jvm_flags(self, *, service: str, tag: str) -> list[str]:
        props = self.rewrite_properties({}, service=service, tag=tag)
        return [f"-D{k}={v}" for k, v in sorted(props.items())]

    def wait_instance_ready(
        self,
        *,
        service: str,
        ip: str,
        port: int,
        tag: str = "",
        timeout_sec: float = 15.0,
        soak_sec: float = 0.0,
        http_opener: Callable[..., object] = urllib.request.urlopen,
    ) -> tuple[bool, str]:
        """Poll Nacos instance list until `(ip, port)` appears healthy, then wait optional soak duration."""
        addr = str(self.server_addr or "").strip()
        if not addr:
            return False, "nacos server_addr is not configured"
        base = addr if addr.startswith(("http://", "https://")) else f"http://{addr}"
        qs: dict[str, str] = {"serviceName": service, "healthyOnly": "true"}
        if self.namespace:
            qs["namespaceId"] = self.namespace
        url = f"{base.rstrip('/')}/nacos/v1/ns/instance/list?{urllib.parse.urlencode(qs)}"

        deadline = time.monotonic() + max(0.2, float(timeout_sec))
        last_err = "instance not yet registered in Nacos"
        while True:
            try:
                with http_opener(url, timeout=3.0) as resp:  # type: ignore[attr-defined]
                    payload = json.loads(resp.read().decode("utf-8", errors="replace"))
                for host in payload.get("hosts") or []:
                    if not isinstance(host, dict):
                        continue
                    if str(host.get("ip") or "") != str(ip) or int(host.get("port") or 0) != int(port):
                        continue
                    if not host.get("healthy", True) or not host.get("enabled", True):
                        continue
                    meta = host.get("metadata") or {}
                    if tag and isinstance(meta, dict) and meta.get("lane") and str(meta.get("lane")) != tag:
                        continue
                    if soak_sec > 0:
                        time.sleep(min(10.0, float(soak_sec)))
                    return True, f"{ip}:{port} healthy in Nacos"
            except Exception as exc:
                last_err = str(exc)[:200]
            if time.monotonic() >= deadline:
                return False, last_err
            time.sleep(0.3)
