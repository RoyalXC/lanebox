"""Dynamic Python module plugin loader and extension registry for LaneBox."""

from __future__ import annotations

import importlib
import re
from typing import Any, Callable, Iterable

from .base import ExtRouteHandler

EXT_PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


class PluginRegistry:
    """Collects third-party or enterprise-private extensions without modifying LaneBox core."""

    def __init__(self) -> None:
        self.auth_providers: list[Any] = []
        self.builders: dict[str, Any] = {}
        self.merge_detectors: list[Any] = []
        self.container_hooks: list[Any] = []
        self.workbench_plugins: list[Any] = []
        self.ext_routes: dict[str, ExtRouteHandler] = {}
        self.http_overrides: list[tuple[Callable[[str, str], bool], Callable[[Any, str, Any], None]]] = []
        self.http_fallbacks: list[Callable[[Any, str, Any], bool]] = []
        self.startup_hooks: list[Callable[[Any], None]] = []
        self.deploy_executor: Callable[[dict[str, Any], Any], dict[str, Any]] | None = None
        self.loaded_modules: list[str] = []

    def register_auth_provider(self, provider: Any) -> None:
        if provider is None:
            raise ValueError("auth provider cannot be None")
        self.auth_providers.append(provider)

    def register_builder(self, name: str, builder_or_factory: Any) -> None:
        clean = str(name or "").strip()
        if not clean:
            raise ValueError("builder name cannot be empty")
        if builder_or_factory is None:
            raise ValueError(f"builder for {clean!r} cannot be None")
        self.builders[clean] = builder_or_factory

    def register_merge_detector(self, detector: Any) -> None:
        if detector is None:
            raise ValueError("merge detector cannot be None")
        self.merge_detectors.append(detector)

    def register_container_hook(self, hook: Any) -> None:
        if hook is None:
            raise ValueError("container hook cannot be None")
        self.container_hooks.append(hook)

    def register_workbench_plugin(self, plugin: Any) -> None:
        if plugin is None:
            raise ValueError("workbench plugin cannot be None")
        self.workbench_plugins.append(plugin)

    def register_ext_route(self, plugin_id: str, handler: ExtRouteHandler) -> None:
        clean = str(plugin_id or "").strip().lower()
        if not EXT_PLUGIN_ID_RE.fullmatch(clean):
            raise ValueError(f"invalid extension route plugin_id: {plugin_id!r}")
        if not callable(handler):
            raise ValueError(f"extension route handler for {clean!r} must be callable")
        self.ext_routes[clean] = handler

    def register_http_override(
        self,
        matcher: Callable[[str, str], bool],
        handler: Callable[[Any, str, Any], None],
    ) -> None:
        if not callable(matcher) or not callable(handler):
            raise ValueError("http_override matcher and handler must be callable")
        self.http_overrides.append((matcher, handler))

    def register_http_fallback(self, handler: Callable[[Any, str, Any], bool]) -> None:
        if not callable(handler):
            raise ValueError("http_fallback handler must be callable")
        self.http_fallbacks.append(handler)

    def register_startup_hook(self, fn: Callable[[Any], None]) -> None:
        if not callable(fn):
            raise ValueError("startup_hook must be callable")
        self.startup_hooks.append(fn)

    def register_deploy_executor(self, fn: Callable[[dict[str, Any], Any], dict[str, Any]]) -> None:
        if not callable(fn):
            raise ValueError("deploy_executor must be callable")
        self.deploy_executor = fn

    def describe_plugins(self) -> list[dict[str, Any]]:
        """Return structured descriptors for workbench plugins and registered extension hooks."""
        out: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for wp in self.workbench_plugins:
            desc = wp.describe() if callable(getattr(wp, "describe", None)) else {}
            pid = str(desc.get("plugin_id") or getattr(wp, "plugin_id", "") or "").strip()
            if not pid:
                continue
            seen_ids.add(pid)
            out.append(
                {
                    "plugin_id": pid,
                    "name": str(desc.get("name") or pid),
                    "enabled": str(desc.get("enabled") or "true").lower() != "false",
                    "kind": "workbench",
                }
            )
        for pid in sorted(self.ext_routes):
            if pid not in seen_ids:
                out.append(
                    {
                        "plugin_id": pid,
                        "name": pid,
                        "enabled": True,
                        "kind": "ext_route",
                    }
                )
        for bname in sorted(self.builders):
            out.append({"plugin_id": f"builder:{bname}", "name": bname, "enabled": True, "kind": "builder"})
        return out


def load_plugin_modules(module_names: Iterable[str], cfg: Any) -> PluginRegistry:
    """Import configured dotted Python modules and invoke `register_lanebox_plugin(registry, cfg)`."""
    registry = PluginRegistry()
    for raw_mod in module_names:
        mod_name = str(raw_mod or "").strip()
        if not mod_name:
            continue
        mod = importlib.import_module(mod_name)
        register_fn = getattr(mod, "register_lanebox_plugin", None)
        if not callable(register_fn):
            raise RuntimeError(
                f"Plugin module {mod_name!r} must define callable register_lanebox_plugin(registry, cfg)"
            )
        register_fn(registry, cfg)
        registry.loaded_modules.append(mod_name)
    return registry
