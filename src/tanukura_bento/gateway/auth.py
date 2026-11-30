"""Gateway auth, loopback pinning, & `compat_v0_bridge` snapshot helpers (`WC-02`)."""

from __future__ import annotations

from pathlib import Path

from tanukura_bento.auth import TOKEN_HEADER, get_bento_token, require_bento_token, verify_bento_token
from tanukura_bento.fastapi_kit import (
    is_allowed_loopback_host,
    loopback_allowed_hosts,
    loopback_allowed_origins,
)
from tanukura_bento.registry import BentoRegistry, sync_compat_registry_snapshot


def project_compat_registry_snapshot(
    bento_home: str | Path | None = None,
    *,
    registry: BentoRegistry | None = None,
) -> Path:
    """Project the read-only `registry.json` snapshot via `compat_v0_bridge`."""
    return sync_compat_registry_snapshot(bento_home, registry=registry)


__all__ = [
    "TOKEN_HEADER",
    "get_bento_token",
    "is_allowed_loopback_host",
    "loopback_allowed_hosts",
    "loopback_allowed_origins",
    "project_compat_registry_snapshot",
    "require_bento_token",
    "verify_bento_token",
]
