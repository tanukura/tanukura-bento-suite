"""Tanukura Bento Suite SDK — local app discovery, typed inter-app RPC, and SQLite WAL event bus."""

from tanukura_bento.bus import BentoClient, BentoEventBus
from tanukura_bento.fastapi_kit import bento_lifespan, create_bento_router
from tanukura_bento.manifest import (
    BENTO_PORTS,
    BENTO_VERSION,
    BentoAppManifest,
    BentoEvent,
    BentoPeerStatus,
)
from tanukura_bento.registry import BentoRegistry

__all__ = [
    "BENTO_PORTS",
    "BENTO_VERSION",
    "BentoAppManifest",
    "BentoClient",
    "BentoEvent",
    "BentoEventBus",
    "BentoPeerStatus",
    "BentoRegistry",
    "bento_lifespan",
    "create_bento_router",
]

__version__ = BENTO_VERSION
