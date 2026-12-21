"""Trusted filesystem paths for deployed frontend versions."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any


FRONTEND_TAG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,53}[a-z0-9])?$")


def frontend_versions_root(workspace_root: Path, service_config: Any) -> Path:
    """Resolve the service's configured static root, defaulting to LaneBox workspace."""
    configured = str(getattr(service_config, "frontend_versions_root", "") or "").strip()
    root = Path(configured).expanduser() if configured else workspace_root / "frontends"
    if not root.is_absolute():
        root = workspace_root / root
    return root.resolve()


def frontend_version_path(workspace_root: Path, service_config: Any, tag: str, *, allow_baseline: bool = False) -> Path:
    """Return a direct, normalized tag child of the trusted configured root."""
    clean_tag = str(tag or "")
    if not FRONTEND_TAG_RE.fullmatch(clean_tag) or (clean_tag == "baseline" and not allow_baseline):
        raise ValueError("invalid or protected frontend tag")
    return frontend_versions_root(workspace_root, service_config) / clean_tag
