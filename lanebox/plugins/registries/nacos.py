"""Nacos discovery metadata adapter for microservice swimlane registration."""

from __future__ import annotations


class NacosRegistryAdapter:
    """Produces Spring Cloud Alibaba Nacos discovery properties and JVM flags."""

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
