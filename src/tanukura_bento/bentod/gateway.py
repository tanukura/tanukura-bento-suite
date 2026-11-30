"""Thin re-export facade for `gateway`."""

from tanukura_bento.gateway.app import create_gateway_app
from tanukura_bento.gateway.auth import project_compat_registry_snapshot, require_bento_token
from tanukura_bento.gateway.proxy import create_strangler_proxy_router

create_bentod_gateway_app = create_gateway_app

__all__ = [
    "create_bentod_gateway_app",
    "create_gateway_app",
    "create_strangler_proxy_router",
    "project_compat_registry_snapshot",
    "require_bento_token",
]
