"""Drop-in FastAPI integration helpers so any Bento app joins the platform in 2 lines."""

from __future__ import annotations

import ipaddress
import logging
import os
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, FastAPI

from tanukura_bento.auth import require_bento_token
from tanukura_bento.manifest import BentoAppManifest, BentoEvent
from tanukura_bento.registry import BentoRegistry

_LOG = logging.getLogger(__name__)
LOOPBACK_ORIGIN_REGEX = r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]"})
_HOST_LABEL_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)


def _split_host_and_port(authority: str) -> tuple[str, str | None] | None:
    if not authority or "@" in authority or any(ch.isspace() for ch in authority):
        return None
    if authority.startswith("["):
        end = authority.find("]")
        if end == -1:
            return None
        host_part = authority[: end + 1]
        rest = authority[end + 1 :]
        if not rest:
            return host_part, None
        if rest.startswith(":"):
            return host_part, rest[1:]
        return None
    if ":" in authority:
        if authority.count(":") != 1:
            return None
        host_part, port_str = authority.split(":", 1)
        return host_part, port_str
    return authority, None


def _is_valid_tcp_port(port_str: str) -> bool:
    if not (port_str and port_str.isascii() and port_str.isdigit()):
        return False
    port_num = int(port_str)
    return 1 <= port_num <= 65535


def _format_host_for_authority(host: str) -> str:
    cleaned = host.strip()
    if ":" in cleaned and not cleaned.startswith("["):
        return f"[{cleaned}]"
    return cleaned


def _sanitize_allowed_host(raw: str) -> str | None:
    """Validate and normalize a `host[:port]` authority entry; reject wildcards and unspecified addresses."""
    entry = raw.strip().lower()
    if (
        not entry
        or "*" in entry
        or not entry.isascii()
        or any(ch.isspace() for ch in entry)
        or any(ch in entry for ch in ("@", "/", "\\", "?", "#"))
    ):
        return None

    port_str: str | None = None
    if entry.startswith("["):
        end = entry.find("]")
        if end == -1:
            return None
        host_part = entry[: end + 1]
        inner_ipv6 = entry[1:end]
        rest = entry[end + 1 :]
        try:
            addr = ipaddress.IPv6Address(inner_ipv6)
        except ValueError:
            return None
        if addr.is_unspecified:
            return None
        if rest:
            if not rest.startswith(":") or len(rest) == 1:
                return None
            port_str = rest[1:]
    else:
        if "]" in entry:
            return None
        if ":" in entry:
            if entry.count(":") != 1:
                return None
            host_part, port_str = entry.split(":", 1)
        else:
            host_part = entry
        if not host_part or host_part in ("null", "0.0.0.0"):
            return None
        try:
            ipv4 = ipaddress.IPv4Address(host_part)
        except ValueError:
            if not _HOST_LABEL_RE.fullmatch(host_part):
                return None
        else:
            if ipv4.is_unspecified:
                return None

    if port_str is not None:
        if not _is_valid_tcp_port(port_str):
            return None
        return f"{host_part}:{int(port_str)}"
    return host_part


def _sanitize_allowed_origin(raw: str) -> str | None:
    """Validate and normalize an HTTP(S) origin; reject wildcards, credentials, paths, queries, and fragments."""
    entry = raw.strip()
    if (
        not entry
        or "*" in entry
        or not entry.isascii()
        or any(ch.isspace() for ch in entry)
        or any(ch in entry for ch in ("@", "?", "#", "\\"))
        or entry.lower() == "null"
    ):
        return None
    try:
        parsed = urlsplit(entry)
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    if not parsed.netloc or parsed.username is not None or parsed.password is not None:
        return None
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    sanitized_netloc = _sanitize_allowed_host(parsed.netloc)
    if sanitized_netloc is None:
        return None
    return f"{scheme}://{sanitized_netloc}"


def _sanitized_bind_host(host: str) -> str | None:
    sanitized = _sanitize_allowed_host(_format_host_for_authority(host))
    if sanitized is None:
        return None
    parsed = _split_host_and_port(sanitized)
    if parsed is None:
        return None
    return parsed[0]


def loopback_allowed_origins(host: str = "127.0.0.1", port: int | None = None) -> list[str]:
    """Exact loopback origins only (`127.0.0.1`, `localhost`, `[::1]`, plus `BENTO_ALLOWED_ORIGINS`)."""
    candidates: list[str] = []
    bind_host = _sanitized_bind_host(host)
    if bind_host is not None:
        candidates.append(bind_host)
    candidates.extend(("127.0.0.1", "localhost", "[::1]"))
    origins: list[str] = []
    for loopback in dict.fromkeys(candidates):
        origin = f"http://{loopback}:{port}" if port is not None else f"http://{loopback}"
        if origin not in origins:
            origins.append(origin)
    extra = os.environ.get("BENTO_ALLOWED_ORIGINS", "")
    for item in extra.split(","):
        sanitized = _sanitize_allowed_origin(item)
        if sanitized is not None:
            if sanitized not in origins:
                origins.append(sanitized)
        elif item.strip():
            _LOG.warning("Ignoring invalid BENTO_ALLOWED_ORIGINS entry: %r", item.strip())
    return origins


def loopback_allowed_hosts(host: str = "127.0.0.1", port: int | None = None) -> set[str]:
    """`Host` header allowlist -- blocks DNS rebinding (`Host: evil.com`)."""
    candidates: list[str] = []
    bind_host = _sanitized_bind_host(host)
    if bind_host is not None:
        candidates.append(bind_host)
    candidates.extend(("127.0.0.1", "localhost", "[::1]"))
    if port is not None:
        hosts = {f"{h}:{port}" for h in candidates}
    else:
        hosts = set(candidates)
    extra = os.environ.get("BENTO_ALLOWED_HOSTS", "")
    for item in extra.split(","):
        sanitized = _sanitize_allowed_host(item)
        if sanitized is not None:
            hosts.add(sanitized)
        elif item.strip():
            _LOG.warning("Ignoring invalid BENTO_ALLOWED_HOSTS entry: %r", item.strip())
    return hosts


def is_allowed_loopback_host(
    host_header: str,
    *,
    pinned_hosts: set[str] | None = None,
    allow_any_port: bool = False,
) -> bool:
    """Return True only when `host_header` matches pinned hosts (or loopback hosts when `allow_any_port`)."""
    normalized = host_header.strip().lower()
    if not normalized or "@" in normalized or any(ch.isspace() for ch in normalized):
        return False
    if pinned_hosts and normalized in pinned_hosts:
        return True
    if allow_any_port:
        parsed = _split_host_and_port(normalized)
        if parsed is None:
            return False
        host_only, port_str = parsed
        if port_str is not None and not _is_valid_tcp_port(port_str):
            return False
        if host_only in _LOOPBACK_HOSTS:
            return True
        if pinned_hosts and host_only in pinned_hosts:
            return True
    return False


def create_bento_router(
    manifest: BentoAppManifest,
    registry: BentoRegistry | None = None,
    on_event: Callable[[BentoEvent], Any] | None = None,
) -> APIRouter:
    """Create the standard /api/bento/* router every Tanukura Bento box exposes."""
    reg = registry or BentoRegistry()
    router = APIRouter(prefix="/api/bento", tags=["bento"])

    @router.get("/manifest")
    def get_manifest() -> dict[str, Any]:
        return manifest.model_dump()

    @router.get("/peers")
    def get_peers(verify: bool = True) -> list[dict[str, Any]]:
        return [
            p.model_dump()
            for p in reg.discover_peers(verify_health=verify, exclude_app_id=manifest.app_id)
        ]

    # `PM-002`: event ingest mutates the bus and fires governance reactions, so
    # it is a capability-gated route. There is deliberately no opt-out flag --
    # the Horizon 0 exit gate is "0 unauthenticated mutating routes".
    @router.post("/events", dependencies=[Depends(require_bento_token)])
    def receive_event(evt: BentoEvent) -> dict[str, Any]:
        if on_event is not None:
            on_event(evt)
        return {"accepted": True, "event_id": evt.id, "topic": evt.topic}

    return router


@asynccontextmanager
async def bento_lifespan(
    _app: FastAPI,
    manifest: BentoAppManifest,
    registry: BentoRegistry | None = None,
) -> AsyncIterator[None]:
    """Register the app on startup and cleanly unregister on shutdown."""
    reg = registry or BentoRegistry()
    reg.register(manifest)
    try:
        yield
    finally:
        reg.unregister(manifest.app_id)
