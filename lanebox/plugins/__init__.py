"""Plugin contracts for LaneBox extension slots."""

from .base import (
    AuthProvider,
    BuildRunner,
    Identity,
    Notifier,
    RegistryConfigAdapter,
    RuntimeDriver,
    WorkbenchPlugin,
)

__all__ = [
    "AuthProvider",
    "BuildRunner",
    "Identity",
    "Notifier",
    "RegistryConfigAdapter",
    "RuntimeDriver",
    "WorkbenchPlugin",
]
