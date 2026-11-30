"""Single-ingress HTTP gateway, Strangler proxy (`/c/*`), and `compat_v0_bridge`."""

from tanukura_bento.gateway.app import create_gateway_app
from tanukura_bento.gateway.auth import (
    project_compat_registry_snapshot,
    require_bento_token,
)
from tanukura_bento.gateway.proxy import create_strangler_proxy_router, mount_strangler_proxy

__all__ = [
    "create_gateway_app",
    "create_strangler_proxy_router",
    "mount_strangler_proxy",
    "project_compat_registry_snapshot",
    "require_bento_token",
]
