"""Registry and config-center adapters for LaneBox."""

from .config_proxy import SpringConfigProxyAdapter
from .nacos import NacosRegistryAdapter

__all__ = ["NacosRegistryAdapter", "SpringConfigProxyAdapter"]
