"""Drop-in FastAPI integration helpers so any Bento app joins the platform in 2 lines."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import APIRouter, Depends, FastAPI

from tanukura_bento.auth import require_bento_token
from tanukura_bento.manifest import BentoAppManifest, BentoEvent
from tanukura_bento.registry import BentoRegistry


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
