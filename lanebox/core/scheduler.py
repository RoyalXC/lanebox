"""Multi-node memory-aware container scheduler."""

from __future__ import annotations

from typing import Any

from ..config import ClusterNodeConfig, LaneBoxConfig


class NodeScheduler:
    """Selects worker nodes based on free memory, container headroom, and optional pin."""

    def __init__(self, cfg: LaneBoxConfig) -> None:
        self.cfg = cfg

    def select_node(
        self,
        probes: dict[str, dict[str, Any]],
        *,
        preferred_node: str = "",
        force: bool = False,
    ) -> tuple[ClusterNodeConfig | None, str]:
        nodes = list(self.cfg.cluster.nodes) or [ClusterNodeConfig(id="node-1")]
        if preferred_node:
            match = next((n for n in nodes if n.id == preferred_node), None)
            if match is None:
                return None, f"unknown node: {preferred_node}"
            nodes = [match]

        best: ClusterNodeConfig | None = None
        best_score = -10**9
        reasons: list[str] = []
        for n in nodes:
            p = probes.get(n.id) or {}
            if not p.get("healthy", True):
                reasons.append(f"{n.id}: offline")
                continue
            avail = int(p.get("mem_available_mb", self.cfg.cluster.min_free_mem_mb))
            cnt = int(p.get("container_count", 0))
            if not force and avail < self.cfg.cluster.min_free_mem_mb:
                reasons.append(f"{n.id}: low_mem ({avail}MB < {self.cfg.cluster.min_free_mem_mb}MB)")
                continue
            if cnt >= n.max_containers:
                reasons.append(f"{n.id}: full ({cnt}/{n.max_containers})")
                continue
            score = avail - cnt * 512
            if score > best_score:
                best_score = score
                best = n
        if best is None:
            return None, "; ".join(reasons) or "no eligible worker node"
        return best, ""

    def check_wake_memory(
        self,
        node_id: str,
        probes: dict[str, dict[str, Any]],
        *,
        force: bool = False,
    ) -> tuple[bool, str]:
        if force:
            return True, ""
        p = probes.get(node_id) or {}
        if not p.get("healthy", True):
            return False, f"node {node_id} is unreachable"
        avail = int(p.get("mem_available_mb", self.cfg.cluster.min_free_mem_mb))
        if avail < self.cfg.cluster.min_free_mem_mb:
            return (
                False,
                f"node {node_id} free memory {avail}MB is below min_free_mem_mb={self.cfg.cluster.min_free_mem_mb}MB",
            )
        return True, ""
