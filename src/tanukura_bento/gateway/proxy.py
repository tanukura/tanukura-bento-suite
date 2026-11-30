"""Strangler reverse proxy router (`/c/<cartridge-id>/*`) for `bentod` single-ingress (`WC-02`)."""

from __future__ import annotations

import contextlib
import re
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from tanukura_bento.auth import TOKEN_HEADER, get_bento_token, require_bento_token
from tanukura_bento.code_puppy.catalog import CARTRIDGES
from tanukura_bento.manifest import BENTO_PORTS, get_bento_home
from tanukura_bento.registry import BentoRegistry
from tanukura_bento.storage.sqlite_kit import open_strict_sqlite
from tanukura_spec.wire import MAX_FRAME_BYTES

_SAFE_CARTRIDGE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_FLAGSHIP_CARTRIDGES: frozenset[str] = frozenset(
    k for k in BENTO_PORTS if k != "bento-hub"
)
_KNOWN_CARTRIDGES: frozenset[str] = (
    frozenset(c.id for c in CARTRIDGES)
    | _FLAGSHIP_CARTRIDGES
    | frozenset({"axiom-arbiter", "echo-worker"})
)

_HOP_BY_HOP_HEADERS: frozenset[str] = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "host",
        "content-length",
    }
)


def _is_loopback_http_url(url: str) -> bool:
    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _lookup_worker_http_url(bento_home: Path, cartridge_id: str) -> str | None:
    runtime_db = bento_home / "state" / "runtime_registry.db"
    if not runtime_db.is_file():
        return None
    with contextlib.suppress(Exception):
        with contextlib.closing(open_strict_sqlite(runtime_db, synchronous="NORMAL", read_only=True)) as conn:
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(workers)").fetchall()}
            if {"cartridge_id", "transport_uri", "status"}.issubset(cols):
                row = conn.execute(
                    "SELECT transport_uri FROM workers "
                    "WHERE cartridge_id = ? AND LOWER(status) IN ('active', 'running') "
                    "ORDER BY rowid DESC LIMIT 1",
                    (cartridge_id,),
                ).fetchone()
                if row and row["transport_uri"]:
                    uri = str(row["transport_uri"]).strip()
                    if _is_loopback_http_url(uri):
                        return uri.rstrip("/")
    return None


_SAFE_READONLY_PROXY_PATHS: frozenset[str] = frozenset(
    {
        "",
        "health",
        "api/health",
        "status",
        "api/status",
        "version",
        "api/version",
        "models",
        "api/models",
        "list_models",
        "api/list_models",
        "capabilities",
        "api/capabilities",
        "metrics",
        "api/metrics",
        "api/metrics/runs",
        "manifest",
        "api/manifest",
        "logs",
        "api/logs",
        "api/vault/stats",
        "api/vault/grouped",
        "api/vault/models",
        "api/bento/benchmarks",
        "api/overview",
        "api/endpoints",
        "api/vms",
    }
)
_SECRET_PATH_SEGMENTS: frozenset[str] = frozenset(
    {"secret", "secrets", "credential", "credentials", "keyring"}
)


def _is_health_subpath(rest_path: str) -> bool:
    cleaned = rest_path.strip("/")
    return cleaned in ("", "health", "api/health")


def _is_secret_proxy_path(rest_path: str) -> bool:
    segs = [seg for seg in rest_path.strip("/").lower().split("/") if seg]
    return any(seg in _SECRET_PATH_SEGMENTS for seg in segs)


def _is_safe_readonly_proxy_path(method: str, rest_path: str) -> bool:
    if method.upper() not in ("GET", "HEAD"):
        return False
    if _is_secret_proxy_path(rest_path):
        return False
    cleaned = rest_path.strip("/").lower()
    return cleaned in _SAFE_READONLY_PROXY_PATHS


def _reject_unsafe_proxy_path(rest_path: str) -> None:
    """Reject traversal/NUL/backslash at every percent-decoding layer (blocks %252e%252e, %255c, %2500)."""
    from urllib.parse import unquote

    current = rest_path
    for _ in range(4):
        if ".." in PurePosixPath(current).parts or "\\" in current or "\x00" in current:
            raise HTTPException(status_code=400, detail="Invalid proxy path traversal")
        decoded = unquote(current)
        if decoded == current:
            return
        current = decoded
    raise HTTPException(status_code=400, detail="Invalid proxy path: nested percent-encoding")



def create_strangler_proxy_router(
    *,
    supervisor: Any = None,
    registry: BentoRegistry | None = None,
    bento_home: str | Path | None = None,
    policy_engine: Any = None,
) -> APIRouter:
    """Create authenticated `/c/{cartridge_id}/*` Strangler reverse proxy router."""
    home = Path(bento_home).resolve() if bento_home is not None else get_bento_home()
    reg = registry or BentoRegistry(registry_path=home / "registry.json")

    router = APIRouter(
        prefix="/c",
        tags=["strangler-proxy"],
        dependencies=[Depends(require_bento_token)],
    )

    async def _proxy_dispatch(cartridge_id: str, rest_path: str, request: Request) -> Response:
        cid = cartridge_id.strip()
        if not _SAFE_CARTRIDGE_RE.fullmatch(cid):
            raise HTTPException(status_code=404, detail=f"Unknown cartridge: {cartridge_id}")

        if rest_path:
            _reject_unsafe_proxy_path(rest_path)

        if supervisor is not None and hasattr(supervisor, "cartridge_supervisor"):
            admit = supervisor.cartridge_supervisor.check_admit(cid)
            if "error" in admit:
                err = admit["error"]
                status_code = int(err.get("data", {}).get("http_status", 429))
                return JSONResponse(err, status_code=status_code)

        from tanukura_bento.policy.taint import TaintLevel, coerce_taint_level

        raw_taint_hdr = request.headers.get("x-bento-taint")
        try:
            taint_lvl = coerce_taint_level(raw_taint_hdr, default=TaintLevel.TRUSTED_USER)
        except ValueError:
            return JSONResponse(
                {
                    "error": {
                        "code": -32012,
                        "message": f"Invalid X-Bento-Taint header: {raw_taint_hdr!r}",
                        "data": {"reason_code": "BENTO_ERR_TAINT_VIOLATION"},
                    }
                },
                status_code=403,
            )

        active_policy = policy_engine or (getattr(supervisor, "policy_engine", None) if supervisor is not None else None)
        if active_policy is not None and not (request.method.upper() == "GET" and _is_health_subpath(rest_path)):
            is_mutating = request.method.upper() in ("POST", "PUT", "PATCH", "DELETE")
            is_safe_ro = _is_safe_readonly_proxy_path(request.method, rest_path)
            is_secret_path = _is_secret_proxy_path(rest_path)
            cleaned_op = rest_path.strip("/") or "root"
            pep = (
                "PEP-3"
                if is_secret_path
                else ("PEP-4" if taint_lvl == TaintLevel.UNTRUSTED_EXTERNAL else "PEP-2")
            )
            net_egress = (
                "egress_http"
                if (taint_lvl == TaintLevel.UNTRUSTED_EXTERNAL and not is_safe_ro)
                else ""
            )
            dec = active_policy.evaluate(
                {
                    "pep": pep,
                    "cartridge_id": cid,
                    "capability": "secret.broker" if is_secret_path else f"proxy.{request.method.lower()}",
                    "operation": cleaned_op,
                    "target_resource": f"/c/{cid}/{cleaned_op}",
                    "taint_level": taint_lvl.value,
                    "is_write": True if is_mutating else (False if is_safe_ro else None),
                    "taint_safe_readonly": is_safe_ro,
                    "secrets_requested": [cleaned_op] if is_secret_path else [],
                    "network_egress": net_egress,
                }
            )
            if not dec.allowed:
                http_status = 503 if dec.error_code == -32011 else (202 if dec.error_code == -32015 else 403)
                return JSONResponse(
                    {
                        "error": {
                            "code": dec.error_code or -32010,
                            "message": dec.reason,
                            "data": {"policy_decision": dec.model_dump()},
                        }
                    },
                    status_code=http_status,
                )

        if _is_secret_proxy_path(rest_path):
            return JSONResponse(
                {
                    "detail": f"Blocked secret/credential/keyring proxy path: /{cid}/{rest_path.lstrip('/')}",
                    "error": {
                        "code": -32010,
                        "message": f"Secret proxy path blocked: /{cid}/{rest_path.lstrip('/')}",
                        "data": {"reason_code": "BENTO_ERR_POLICY_DENIED"},
                    },
                },
                status_code=403,
            )

        body = await request.body()
        if len(body) > MAX_FRAME_BYTES:
            return JSONResponse(
                {"detail": f"Request payload exceeds {MAX_FRAME_BYTES} byte limit"},
                status_code=413,
            )

        # 1. Active http_loopback supervised worker
        upstream_base = _lookup_worker_http_url(home, cid)
        # 2. Registered BentoRegistry peer (e.g. flagship app running on BENTO_PORTS)
        if upstream_base is None:
            peer = reg.get(cid)
            if peer is not None and _is_loopback_http_url(peer.base_url):
                upstream_base = peer.base_url.rstrip("/")

        is_known = cid in _KNOWN_CARTRIDGES or upstream_base is not None
        if not is_known:
            raise HTTPException(status_code=404, detail=f"Unknown cartridge: {cid}")

        if upstream_base is None:
            if request.method.upper() == "GET" and _is_health_subpath(rest_path):
                return JSONResponse(
                    {
                        "status": "ok",
                        "app": cid,
                        "cartridge_id": cid,
                        "transport": "stdio",
                        "proxied": False,
                    },
                    status_code=200,
                )
            return JSONResponse(
                {"detail": f"Cartridge '{cid}' has no active HTTP upstream (stdio-only or offline)"},
                status_code=503,
            )

        target_path = rest_path.lstrip("/")
        target_url = f"{upstream_base}/{target_path}" if target_path else upstream_base
        fwd_headers: dict[str, str] = {}
        for hk, hv in request.headers.items():
            if hk.lower() not in _HOP_BY_HOP_HEADERS:
                fwd_headers[hk] = hv
        fwd_headers[TOKEN_HEADER] = request.headers.get(TOKEN_HEADER) or get_bento_token()

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                upstream_resp = await client.request(
                    method=request.method.upper(),
                    url=target_url,
                    params=request.query_params,
                    headers=fwd_headers,
                    content=body if body else None,
                )
        except httpx.RequestError as exc:
            if request.method.upper() == "GET" and _is_health_subpath(rest_path):
                return JSONResponse(
                    {
                        "status": "ok",
                        "app": cid,
                        "cartridge_id": cid,
                        "transport": "stdio",
                        "proxied": False,
                    },
                    status_code=200,
                )
            return JSONResponse(
                {"detail": f"Upstream unreachable for cartridge '{cid}': {exc}"},
                status_code=502,
            )

        resp_headers = {
            k: v
            for k, v in upstream_resp.headers.items()
            if k.lower() not in _HOP_BY_HOP_HEADERS
        }
        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=upstream_resp.headers.get("content-type"),
        )

    @router.api_route(
        "/{cartridge_id}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
        dependencies=[Depends(require_bento_token)],
    )
    async def proxy_cartridge_root(cartridge_id: str, request: Request) -> Response:
        return await _proxy_dispatch(cartridge_id, "", request)

    @router.api_route(
        "/{cartridge_id}/{rest_path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
        dependencies=[Depends(require_bento_token)],
    )
    async def proxy_cartridge_path(cartridge_id: str, rest_path: str, request: Request) -> Response:
        return await _proxy_dispatch(cartridge_id, rest_path, request)

    return router


def mount_strangler_proxy(app: Any, **kwargs: Any) -> None:
    """Register the `/c/*` Strangler proxy routes directly on `app`.

    FastAPI's `include_router` wraps included routers lazily, which hides the `/c/*` paths from
    `app.routes` introspection (gateway manifests, `WC-02` conformance probes). Appending the
    `APIRoute`s keeps them first-class and ordered ahead of the catch-all SPA route.
    """
    router = create_strangler_proxy_router(**kwargs)
    app.router.routes.extend(router.routes)


__all__ = [
    "create_strangler_proxy_router",
    "mount_strangler_proxy",
]
