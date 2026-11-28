"""Loopback capability-token authentication for Bento apps (`PM-002`, Horizon 0).

Every Bento box exposes ``POST /api/bento/events``, which mutates shared state
(the event bus) and triggers governance reactions. In ``v0.0.1`` that route was
open to any process on the machine -- and, via wildcard CORS, to any web page
the user happened to have open. This module closes that hole with a single
shared secret scoped to the local Bento home directory.

Resolution order for the token:

1. ``BENTO_TOKEN`` environment variable (containers/CI where a file is awkward).
2. ``<bento_home>/auth.token``, created on first use with owner-only permissions.

The token is compared with :func:`hmac.compare_digest` so a timing oracle cannot
recover it byte by byte.

Threat model note: this is *local capability* authentication, not a substitute
for ``PolicyPort`` / ``PEP-1..5`` (Playbook 04). It stops the two things that
actually bite a localhost app -- CSRF from a browser tab and event spoofing by
an unrelated process -- and nothing more.
"""

from __future__ import annotations

import hmac
import os
import secrets
import tempfile
from pathlib import Path

from fastapi import Header, HTTPException, status

from tanukura_bento.manifest import get_bento_home

TOKEN_HEADER = "X-Bento-Token"
TOKEN_ENV = "BENTO_TOKEN"
TOKEN_FILENAME = "auth.token"

# 32 bytes -> 43 chars of urlsafe base64. Same entropy as a UUID4, which is
# plenty for a token that never leaves the machine.
_MIN_TOKEN_BYTES = 32

# Keyed by absolute token path so tests that relocate ``TANUKURA_BENTO_HOME``
# do not inherit a stale token from a previous test.
_cache: dict[str, str] = {}


def token_path() -> Path:
    """Absolute path of the shared loopback token file."""
    return get_bento_home() / TOKEN_FILENAME


def get_bento_token() -> str:
    """Return the shared capability token, creating it on first use.

    Safe to call from any process; concurrent first-use is resolved by writing
    through a temp file and ``os.replace``, then re-reading the winner.
    """
    env_token = os.environ.get(TOKEN_ENV, "").strip()
    if env_token:
        return env_token

    path = token_path()
    key = str(path)
    cached = _cache.get(key)
    if cached:
        return cached

    token = _read_token(path)
    if not token:
        token = _create_token(path)
    _cache[key] = token
    return token


def _read_token(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except (FileNotFoundError, PermissionError, OSError):
        return ""


def _create_token(path: Path) -> str:
    """Atomically create the token file, owner-read/write only."""
    token = secrets.token_urlsafe(_MIN_TOKEN_BYTES)
    path.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(prefix=".auth-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token + "\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except OSError:
        Path(tmp_name).unlink(missing_ok=True)
        raise

    # Another process may have won the race; trust whatever is on disk now so
    # every caller in every process converges on one token.
    return _read_token(path) or token


def verify_bento_token(candidate: str | None) -> bool:
    """Constant-time comparison of a presented token against the real one."""
    if not candidate or not candidate.strip():
        return False
    return hmac.compare_digest(candidate.strip(), get_bento_token())


def require_bento_token(
    x_bento_token: str | None = Header(default=None, alias=TOKEN_HEADER),
) -> None:
    """FastAPI dependency: reject mutating requests without a valid token."""
    if not verify_bento_token(x_bento_token):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"missing or invalid {TOKEN_HEADER}",
        )


def auth_headers() -> dict[str, str]:
    """Headers a Bento client must send when calling a mutating peer route."""
    return {TOKEN_HEADER: get_bento_token()}
