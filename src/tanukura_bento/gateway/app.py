"""`bentod` single-ingress FastAPI gateway app (`WC-02`, `AP-SEC-002`)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from tanukura_bento.auth import require_bento_token
from tanukura_bento.bus import BentoEventBus
from tanukura_bento.fastapi_kit import (
    bento_lifespan,
    is_allowed_loopback_host,
    loopback_allowed_hosts,
    loopback_allowed_origins,
)
from tanukura_bento.gateway.auth import project_compat_registry_snapshot
from tanukura_bento.gateway.proxy import create_strangler_proxy_router
from tanukura_bento.governance import BentoHubStore
from tanukura_bento.hub_api import DEFAULT_HUB_PORT, build_hub_manifest, mount_hub_routes
from tanukura_bento.manifest import BENTO_VERSION, get_bento_home
from tanukura_bento.registry import BentoRegistry
from tanukura_bento.storage.sqlite_kit import initialize_host_stores
from tanukura_bento.supervisor.breaker import BentodSupervisor


def create_gateway_app(
    *,
    bento_home: str | Path | None = None,
    store: BentoHubStore | None = None,
    registry: BentoRegistry | None = None,
    event_bus: BentoEventBus | None = None,
    supervisor: BentodSupervisor | None = None,
    host: str = "127.0.0.1",
    port: int = DEFAULT_HUB_PORT,
    register_bento: bool = True,
) -> FastAPI:
    """Build the unified `bentod` single-ingress FastAPI gateway (Hub + `/mcp` + `/c/*`)."""
    home = Path(bento_home).resolve() if bento_home is not None else get_bento_home()
    initialize_host_stores(home)

    db = store or BentoHubStore(db_path=home / "control" / "hub.db")
    reg = registry or BentoRegistry(registry_path=home / "registry.json")
    bus = event_bus or BentoEventBus(db_path=home / "events.db", registry=reg)
    sup = supervisor or BentodSupervisor(bento_home=home, host=host, port=port)
    manifest = build_hub_manifest(host=host, port=port)

    # Project compat_v0_bridge registry.json snapshot immediately on gateway construction
    project_compat_registry_snapshot(home, registry=reg)

    @asynccontextmanager
    async def lifespan(app_inst: FastAPI):
        if register_bento:
            async with bento_lifespan(app_inst, manifest, registry=reg):
                yield
        else:
            yield

    app = FastAPI(title="Tanukura Bento Gateway (bentod)", version=BENTO_VERSION, lifespan=lifespan)
    app.state.bento_home = home
    app.state.store = db
    app.state.registry = reg
    app.state.event_bus = bus
    app.state.supervisor = sup
    app.state.manifest = manifest

    app.add_middleware(
        CORSMiddleware,
        allow_origins=loopback_allowed_origins(host, port),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Content-Type", "X-Bento-Token"],
    )

    pinned_hosts = loopback_allowed_hosts(host, port)

    @app.middleware("http")
    async def _pin_host_header(request: Request, call_next):
        host_header = (request.headers.get("host") or "").strip().lower()
        if not is_allowed_loopback_host(host_header, pinned_hosts=pinned_hosts):
            return JSONResponse({"detail": "untrusted Host header"}, status_code=403)
        return await call_next(request)

    @app.post("/api/gateway/wire", dependencies=[Depends(require_bento_token)])
    def gateway_wire_dispatch(payload: dict[str, Any]) -> dict[str, Any]:
        return sup.dispatch_wire_message(payload)

    mount_hub_routes(
        app,
        store=db,
        registry=reg,
        event_bus=bus,
        manifest=manifest,
        supervisor=sup,
        bento_home=home,
    )
    return app


__all__ = [
    "create_gateway_app",
    "create_strangler_proxy_router",
]
