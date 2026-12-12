"""Config-gated RocketMQ workbench plugin metadata & descriptor."""

from __future__ import annotations

from ...config import LaneBoxConfig


class RocketMqWorkbenchPlugin:
    """Implements `WorkbenchPlugin` for optional MQ inspection/replay integration."""

    plugin_id = "rocketmq"

    def __init__(self, cfg: LaneBoxConfig) -> None:
        self.cfg = cfg

    def is_enabled(self) -> bool:
        raw = self.cfg.adapters.get("rocketmq") or {}
        return bool(raw.get("enabled", False))

    def describe(self) -> dict[str, str]:
        return {
            "plugin_id": self.plugin_id,
            "name": "MQ Replay",
            "enabled": "true" if self.is_enabled() else "false",
        }
