"""Canonical Tanukura Bento manifest, port allocation, and event schemas."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

BENTO_VERSION = "0.0.1"

# Deterministic localhost port registry so Bento boxes never collide.
BENTO_PORTS: dict[str, int] = {
    "bento-hub": 8760,       # Future unified Tanukura Bento tray/launcher & dashboard
    "model-mapper": 8761,    # Zero-copy Model Vault & Node Map
    "pr-proctor": 8765,      # Automated PR Review & Spark Auto-Yield Mission Control
    "stream-steward": 8770,  # Upstream Drift Analyzer & Wrapper Sync Pipeliner
    "vm-vanguard": 8775,     # SmolVM MicroVM Orchestrator, Pydantic AI SmolvmCliBackend & Model-RAM Reclamation
    # 8776 - 8799 reserved for upcoming Bento boxes
}


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def get_bento_home() -> Path:
    """Return shared local Bento state directory (zero cloud dependency, cross-platform)."""
    override = os.environ.get("TANUKURA_BENTO_HOME", "").strip()
    if override:
        p = Path(override).resolve()
    elif os.name == "nt":
        base = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
        p = base / "tanukura" / "bento"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share")))
        p = base / "tanukura" / "bento"
    p.mkdir(parents=True, exist_ok=True)
    return p


class BentoAppManifest(BaseModel):
    """Standard identity & capability card exposed by every Bento app at GET /api/bento/manifest."""

    app_id: str  # kebab-case e.g. "model-mapper", "pr-proctor"
    name: str  # Human display name e.g. "PR Proctor"
    version: str = "0.1.0"
    bento_version: str = BENTO_VERSION
    tier: str = "tier3_product"  # tier1_kernel | tier2_cartridge | tier3_product
    status: str = "active"  # experimental | active | deprecated
    sunset_date: str = ""  # Required for experimental cartridges (anti-bloat discipline)
    description: str = ""
    base_url: str  # e.g. http://127.0.0.1:8765
    port: int
    pid: int = Field(default_factory=os.getpid)
    provides: list[str] = Field(default_factory=list)  # e.g. ["models.vault", "models.sha256"]
    consumes: list[str] = Field(default_factory=list)  # e.g. ["llm.telemetry", "pr.reviews"]
    event_topics: list[str] = Field(default_factory=list)  # topics this app publishes
    event_subscriptions: list[str] = Field(default_factory=list)  # topics this app wants pushed
    permissions: dict[str, bool] = Field(
        default_factory=lambda: {"network_egress": False, "pii_access": False}
    )
    fallback_adapter: str = ""
    started_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)


class BentoPeerStatus(BaseModel):
    """Live health-checked view of a discovered sibling Bento app."""

    manifest: BentoAppManifest
    online: bool = False
    latency_ms: float = 0.0
    error: str = ""
    checked_at: str = Field(default_factory=utc_now_iso)


class BentoEvent(BaseModel):
    """Standardized cross-app event envelope shared over the local Bento Event Bus."""

    id: str = Field(default_factory=lambda: f"evt_{uuid.uuid4().hex[:14]}")
    topic: str  # dot-namespaced e.g. "model.verified", "pr.reviewed", "cluster.busy"
    source_app: str  # app_id of producer
    timestamp: str = Field(default_factory=utc_now_iso)
    payload: dict[str, Any] = Field(default_factory=dict)
    correlation_id: str = ""
