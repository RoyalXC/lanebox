"""Protocol contracts defining LaneBox's pluggable extension slots."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol


@dataclass(frozen=True)
class Identity:
    """Authenticated caller identity."""

    user_id: str
    operator: str
    role: str = "member"
    auth_source: str = "local_token"


class AuthProvider(Protocol):
    """Slot 1: Extracts and verifies request identity."""

    def authenticate(self, headers: Mapping[str, str]) -> Identity | None:
        ...


class BuildRunner(Protocol):
    """Slot 2: Produces runnable build artifacts for a branch/commit."""

    name: str

    def build(self, *, service: str, branch: str, workspace_dir: str, force_clean: bool = False) -> dict[str, Any]:
        ...


class RuntimeDriver(Protocol):
    """Slot 3: Manages container lifecycle (start, stop, sleep, wake, stats)."""

    def sleep(self, service: str, tag: str, node_id: str) -> dict[str, Any]:
        ...

    def wake(self, service: str, tag: str, node_id: str) -> dict[str, Any]:
        ...


class RegistryConfigAdapter(Protocol):
    """Slot 4: Rewrites upstream config/registry coordinates for isolated lanes."""

    name: str

    def rewrite_properties(self, properties: dict[str, str], *, service: str, tag: str) -> dict[str, str]:
        ...


class WorkbenchPlugin(Protocol):
    """Slot 5: Registers developer tools in the in-page overlay and CLI."""

    plugin_id: str

    def describe(self) -> dict[str, str]:
        ...


class Notifier(Protocol):
    """Slot 6: Sends deduplicated alert cards for lifecycle & resource events."""

    provider_type: str

    def is_configured(self) -> bool:
        ...

    def send_event(
        self,
        *,
        event: str,
        title: str,
        lines: list[str],
        dedup_key: str = "",
        cooldown_sec: int = 0,
        color: str = "blue",
    ) -> dict[str, Any]:
        ...


class MergeDetector(Protocol):
    """Slot 7: Detects whether a branch or commit has been merged into the target base branch."""

    name: str

    def is_merged(
        self,
        *,
        service: str,
        branch: str,
        commit_sha: str,
        base_branch: str = "main",
        worktree_dir: str = "",
    ) -> dict[str, Any]:
        ...


class ContainerHook(Protocol):
    """Slot 8: Mutates container arguments or environment before runtime execution."""

    name: str

    def before_run(
        self,
        *,
        service: str,
        tag: str,
        node: Any,
        cmd: list[str],
        env_vars: dict[str, str],
    ) -> None:
        ...


ExtRouteHandler = Callable[[str, str, dict[str, list[str]], Any, Identity, Any], tuple[int, dict[str, Any]]]
