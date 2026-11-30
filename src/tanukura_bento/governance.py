"""Platform Governance, Weak-Signal Radar, Idea Accelerator, Institutional Memory, and Risk Register store."""

from __future__ import annotations

import sqlite3
import threading
import uuid
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, Field

from tanukura_bento.manifest import get_bento_home, utc_now_iso
from tanukura_bento.storage.sqlite_kit import ensure_strict_table_migration, open_strict_sqlite


class SignalCategory(StrEnum):
    PROTOCOL_STANDARD = "protocol_standard"
    MODEL_RUNTIME = "model_runtime"
    DEV_FRICTION = "dev_friction"
    REGULATORY_PRICING = "regulatory_pricing"
    HARDWARE_EDGE = "hardware_edge"


class SignalStatus(StrEnum):
    NEW = "new"
    WATCHING = "watching"
    SPIKE_READY = "spike_ready"
    PROMOTED = "promoted"
    DISMISSED = "dismissed"


class IdeaStage(StrEnum):
    SPARK = "spark"
    COMPILED_V3 = "compiled_v3"
    SPIKE_48H = "spike_48h"
    ACTIVE_BOX = "active_box"
    RETIRED = "retired"


class KnowledgeKind(StrEnum):
    ADR = "adr"
    POSTMORTEM = "postmortem"
    ANTI_PATTERN = "anti_pattern"
    BLUEPRINT = "blueprint"


class RiskCategory(StrEnum):
    CONTRACT_DRIFT = "contract_drift"
    VERSION_SPRAWL = "version_sprawl"
    UX_INCONSISTENCY = "ux_inconsistency"
    BLAST_RADIUS = "blast_radius"


class SignalItem(BaseModel):
    """Weak-Signal Intelligence Radar entry scored on Domain Leverage + Market Blindspot (out of 10)."""

    id: str = Field(default_factory=lambda: f"sig_{uuid.uuid4().hex[:10]}")
    title: str
    category: SignalCategory = SignalCategory.MODEL_RUNTIME
    source_url: str = ""
    summary: str = ""
    domain_leverage: int = Field(default=3, ge=1, le=5)
    market_blindspot: int = Field(default=3, ge=1, le=5)
    target_port: str = ""  # Which Bento Port/Adapter absorbs this shift
    status: SignalStatus = SignalStatus.NEW
    promoted_idea_id: str = ""
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)

    @property
    def combined_score(self) -> int:
        return self.domain_leverage + self.market_blindspot


class IdeaItem(BaseModel):
    """Zero-to-One Idea Accelerator entry compiled straight to a battle-hardened V3 blueprint."""

    id: str = Field(default_factory=lambda: f"idea_{uuid.uuid4().hex[:10]}")
    title: str
    raw_pitch: str = ""
    stage: IdeaStage = IdeaStage.SPARK
    tier: str = "tier3_product"  # tier1_kernel | tier2_cartridge | tier3_product
    source_signal_id: str = ""
    irreducible_core: str = ""  # The 5% net-new meat
    platform_leverage: list[str] = Field(default_factory=list)  # The 95% existing Bento reuse
    premortem_guardrails: list[str] = Field(default_factory=list)
    golden_eval_criteria: list[str] = Field(default_factory=list)
    target_manifest_yaml: str = ""
    compiled_prompt: str = ""
    sunset_date: str = ""  # Anti-bloat expiration date for experimental ideas
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)


class KnowledgeRecord(BaseModel):
    """Institutional Memory: ADRs, Postmortems, Anti-Patterns, and Proven Blueprints."""

    id: str = Field(default_factory=lambda: f"know_{uuid.uuid4().hex[:10]}")
    code: str  # e.g. ADR-001, PM-001, AP-001, BP-001
    kind: KnowledgeKind
    title: str
    context: str = ""
    decision_or_lesson: str = ""
    guardrail: str = ""
    applies_to: list[str] = Field(default_factory=lambda: ["all"])
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)


class RiskItem(BaseModel):
    """Cross-Product Risk Register entry (PLATFORM_RISK_REGISTER)."""

    id: str = Field(default_factory=lambda: f"RISK-{uuid.uuid4().hex[:4].upper()}")
    title: str
    affected_products: list[str] = Field(default_factory=lambda: ["all"])
    shared_contract: str = ""
    category: RiskCategory = RiskCategory.CONTRACT_DRIFT
    blast_radius: str = "medium"  # critical | high | medium | low
    mitigation: str = ""
    fallback_adapter: str = ""
    owner: str = "Platform Core"
    review_cadence: str = "Monthly"
    status: str = "open"  # open | mitigated | retired
    updated_at: str = Field(default_factory=utc_now_iso)


class ProductTrack(BaseModel):
    """Tracks each Tanukura Bento product's tier, port, 6-phase modular refactor progress, and sunset health."""

    app_id: str
    name: str
    repo: str = ""
    visibility: str = "public"  # public | private
    tier: str = "tier3_product"
    port: int = 0
    status: str = "active"  # experimental | active | deprecated
    refactor_phase: int = Field(default=1, ge=1, le=6)
    golden_eval_ready: bool = False
    bento_sdk_wired: bool = False
    sunset_date: str = ""
    notes: str = ""
    updated_at: str = Field(default_factory=utc_now_iso)


SEED_PRODUCTS: list[ProductTrack] = [
    ProductTrack(
        app_id="example-hub",
        name="Example Control Hub",
        repo="example/example-hub",
        visibility="public",
        tier="tier1_kernel",
        port=8780,
        status="active",
        refactor_phase=4,
        golden_eval_ready=True,
        bento_sdk_wired=True,
        notes="Example Tier 1 local control plane, registry discovery, and SQLite WAL event bus.",
    ),
    ProductTrack(
        app_id="example-catalog",
        name="Example Catalog Service",
        repo="example/example-catalog",
        visibility="public",
        tier="tier3_product",
        port=8781,
        status="active",
        refactor_phase=3,
        golden_eval_ready=True,
        bento_sdk_wired=True,
        notes="Example local asset catalog and SHA-256 verification service.",
    ),
    ProductTrack(
        app_id="example-reviewer",
        name="Example Review Worker",
        repo="example/example-reviewer",
        visibility="public",
        tier="tier3_product",
        port=8782,
        status="active",
        refactor_phase=3,
        golden_eval_ready=True,
        bento_sdk_wired=True,
        notes="Example local code-review and throughput benchmark worker.",
    ),
    ProductTrack(
        app_id="example-sync",
        name="Example Sync Cartridge",
        repo="example/example-sync",
        visibility="public",
        tier="tier2_cartridge",
        port=8783,
        status="experimental",
        refactor_phase=2,
        golden_eval_ready=False,
        bento_sdk_wired=True,
        sunset_date="2027-01-31",
        notes="Example Tier 2 cartridge tracking configuration drift and sync tasks.",
    ),
    ProductTrack(
        app_id="example-sandbox",
        name="Example Sandbox Runner",
        repo="example/example-sandbox",
        visibility="public",
        tier="tier2_cartridge",
        port=8784,
        status="active",
        refactor_phase=4,
        golden_eval_ready=True,
        bento_sdk_wired=True,
        notes="Example isolated command runner and resource cleanup cartridge.",
    ),
]

SEED_KNOWLEDGE: list[KnowledgeRecord] = [
    KnowledgeRecord(
        id="know_adr_001",
        code="ADR-001",
        kind=KnowledgeKind.ADR,
        title="Local-First Discovery and SQLite WAL Event Bus",
        context="Local developer tools should coordinate on loopback without external message brokers.",
        decision_or_lesson="Use an atomic JSON registry file plus a SQLite WAL event log with optional HTTP push.",
        guardrail="All services must degrade gracefully and operate standalone when peers are offline.",
        applies_to=["all"],
    ),
    KnowledgeRecord(
        id="know_adr_002",
        code="ADR-002",
        kind=KnowledgeKind.ADR,
        title="Isolate External Dependencies Behind Thin Adapter Modules",
        context="Editing third-party dependency checkouts directly complicates upgrades and testing.",
        decision_or_lesson="Keep external dependencies untouched and configure them via explicit adapter contracts.",
        guardrail="Require a documented adapter boundary and schema check on every integration wrapper.",
        applies_to=["example-reviewer", "example-sync"],
    ),
    KnowledgeRecord(
        id="know_pm_001",
        code="PM-001",
        kind=KnowledgeKind.POSTMORTEM,
        title="Cross-Platform Process Liveness Probe Safety",
        context="Sending signal 0 to a process ID behaves differently across POSIX and Windows consoles.",
        decision_or_lesson="Avoid signal-based liveness checks on Windows; query OS process status APIs instead.",
        guardrail="Use platform-appropriate process status APIs rather than os.kill signal 0 on Windows.",
        applies_to=["all"],
    ),
    KnowledgeRecord(
        id="know_ap_001",
        code="AP-001",
        kind=KnowledgeKind.ANTI_PATTERN,
        title="Hardcoded Workstation Paths, Private IPs, or Credentials in Defaults",
        context="Prototype scripts often embed machine-specific paths, private network hosts, or tokens in source.",
        decision_or_lesson="Read machine-specific configuration from environment variables or local state stores only.",
        guardrail="Run automated clean-room and secret checks before publishing any repository change.",
        applies_to=["all"],
    ),
    KnowledgeRecord(
        id="know_bp_001",
        code="BP-001",
        kind=KnowledgeKind.BLUEPRINT,
        title="Safe-Start Automation with Explicit Approval Gates",
        context="Background workers should not trigger side effects automatically immediately upon startup.",
        decision_or_lesson="Default background dispatchers to paused/dry-run mode and require explicit enablement.",
        guardrail="Every autonomous worker must expose a dry-run preview and an explicit kill switch.",
        applies_to=["example-reviewer", "example-sync"],
    ),
]

SEED_SIGNALS: list[SignalItem] = [
    SignalItem(
        id="sig_seed_001",
        title="Standardized Local Runtime Telemetry Metrics",
        category=SignalCategory.MODEL_RUNTIME,
        summary="Expose consistent latency, throughput, and memory-utilization metrics across local backends.",
        domain_leverage=5,
        market_blindspot=4,
        target_port="TelemetryPort",
        status=SignalStatus.SPIKE_READY,
    ),
    SignalItem(
        id="sig_seed_002",
        title="Isolated Execution Sandboxes for Untrusted Tool Runs",
        category=SignalCategory.HARDWARE_EDGE,
        summary="Execute untrusted build and test commands inside short-lived isolated sandboxes.",
        domain_leverage=5,
        market_blindspot=4,
        target_port="SandboxPort",
        status=SignalStatus.WATCHING,
    ),
]

SEED_RISKS: list[RiskItem] = [
    RiskItem(
        id="RISK-001",
        title="Local Compute Contention During Interactive Sessions",
        affected_products=["example-reviewer", "example-sync"],
        shared_contract="InferencePort / cluster.busy",
        category=RiskCategory.BLAST_RADIUS,
        blast_radius="high",
        mitigation="Pause background worker queues when interactive sessions emit busy status events.",
        fallback_adapter="Deterministic local triage / SQLite durable backlog",
        owner="Platform Core",
        review_cadence="Monthly",
    ),
    RiskItem(
        id="RISK-002",
        title="External Schema or CLI Surface Drift",
        affected_products=["example-reviewer"],
        shared_contract="AdapterContract",
        category=RiskCategory.CONTRACT_DRIFT,
        blast_radius="medium",
        mitigation="Run contract parity checks against pinned dependency versions before upgrading.",
        fallback_adapter="Pinned adapter version fallback",
        owner="Example Sync",
        review_cadence="Weekly",
    ),
]

SEED_IDEAS: list[IdeaItem] = [
    IdeaItem(
        id="idea_seed_001",
        title="Cross-App Verified Latency Badges (example-catalog <-> example-reviewer)",
        raw_pitch="Display recorded throughput metrics from example-reviewer alongside verified catalog entries.",
        stage=IdeaStage.COMPILED_V3,
        tier="tier2_cartridge",
        irreducible_core="Bi-directional event subscription between asset.verified and benchmark.recorded.",
        platform_leverage=["BentoEventBus (SQLite WAL)", "BentoRegistry", "Existing SQLite schemas"],
        premortem_guardrails=[
            "Fail-open if sibling app is offline (ADR-001)",
            "Communicate strictly via BentoEventBus without cross-app SQLite reads",
        ],
        golden_eval_criteria=[
            "example-catalog starts with 0 errors when example-reviewer is offline",
            "benchmark.recorded event updates catalog badge within 2s when both services run",
        ],
        sunset_date="2027-02-01",
    )
]


class BentoHubStore:
    """SQLite WAL store for the Tanukura Bento Control Plane (signals, ideas, knowledge, risks, products)."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path else (get_bento_home() / "hub.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        return open_strict_sqlite(self.db_path, synchronous="FULL")

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            ensure_strict_table_migration(
                conn,
                "signals",
                "CREATE TABLE IF NOT EXISTS signals (id TEXT PRIMARY KEY, payload TEXT NOT NULL) STRICT",
                "id, payload",
            )
            ensure_strict_table_migration(
                conn,
                "ideas",
                "CREATE TABLE IF NOT EXISTS ideas (id TEXT PRIMARY KEY, payload TEXT NOT NULL) STRICT",
                "id, payload",
            )
            ensure_strict_table_migration(
                conn,
                "knowledge",
                "CREATE TABLE IF NOT EXISTS knowledge (id TEXT PRIMARY KEY, payload TEXT NOT NULL) STRICT",
                "id, payload",
            )
            ensure_strict_table_migration(
                conn,
                "risks",
                "CREATE TABLE IF NOT EXISTS risks (id TEXT PRIMARY KEY, payload TEXT NOT NULL) STRICT",
                "id, payload",
            )
            ensure_strict_table_migration(
                conn,
                "products",
                "CREATE TABLE IF NOT EXISTS products (app_id TEXT PRIMARY KEY, payload TEXT NOT NULL) STRICT",
                "app_id, payload",
            )
            conn.commit()
            if conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0:
                for p in SEED_PRODUCTS:
                    conn.execute("INSERT INTO products(app_id, payload) VALUES(?, ?)", (p.app_id, p.model_dump_json()))
            if conn.execute("SELECT COUNT(*) FROM knowledge").fetchone()[0] == 0:
                for k in SEED_KNOWLEDGE:
                    conn.execute("INSERT INTO knowledge(id, payload) VALUES(?, ?)", (k.id, k.model_dump_json()))
            if conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0] == 0:
                for s in SEED_SIGNALS:
                    conn.execute("INSERT INTO signals(id, payload) VALUES(?, ?)", (s.id, s.model_dump_json()))
            if conn.execute("SELECT COUNT(*) FROM risks").fetchone()[0] == 0:
                for r in SEED_RISKS:
                    conn.execute("INSERT INTO risks(id, payload) VALUES(?, ?)", (r.id, r.model_dump_json()))
            if conn.execute("SELECT COUNT(*) FROM ideas").fetchone()[0] == 0:
                for i in SEED_IDEAS:
                    conn.execute("INSERT INTO ideas(id, payload) VALUES(?, ?)", (i.id, i.model_dump_json()))

    # --- Signals ---
    def list_signals(self) -> list[SignalItem]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT payload FROM signals").fetchall()
        items = [SignalItem.model_validate_json(r["payload"]) for r in rows]
        items.sort(key=lambda s: (-s.combined_score, s.updated_at), reverse=False)
        return items

    def get_signal(self, signal_id: str) -> SignalItem | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT payload FROM signals WHERE id=?", (signal_id,)).fetchone()
            return SignalItem.model_validate_json(row["payload"]) if row else None

    def upsert_signal(self, item: SignalItem) -> SignalItem:
        item.updated_at = utc_now_iso()
        if item.status == SignalStatus.NEW and item.combined_score >= 8:
            item.status = SignalStatus.SPIKE_READY
        with self._lock, self._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO signals(id, payload) VALUES(?, ?)", (item.id, item.model_dump_json()))
        return item

    def delete_signal(self, signal_id: str) -> bool:
        with self._lock, self._connect() as conn:
            return conn.execute("DELETE FROM signals WHERE id=?", (signal_id,)).rowcount > 0

    # --- Ideas ---
    def list_ideas(self) -> list[IdeaItem]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT payload FROM ideas").fetchall()
        items = [IdeaItem.model_validate_json(r["payload"]) for r in rows]
        items.sort(key=lambda i: i.updated_at, reverse=True)
        return items

    def get_idea(self, idea_id: str) -> IdeaItem | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT payload FROM ideas WHERE id=?", (idea_id,)).fetchone()
            return IdeaItem.model_validate_json(row["payload"]) if row else None

    def upsert_idea(self, item: IdeaItem) -> IdeaItem:
        item.updated_at = utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO ideas(id, payload) VALUES(?, ?)", (item.id, item.model_dump_json()))
        return item

    def delete_idea(self, idea_id: str) -> bool:
        with self._lock, self._connect() as conn:
            return conn.execute("DELETE FROM ideas WHERE id=?", (idea_id,)).rowcount > 0

    # --- Knowledge ---
    def list_knowledge(self) -> list[KnowledgeRecord]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT payload FROM knowledge").fetchall()
        items = [KnowledgeRecord.model_validate_json(r["payload"]) for r in rows]
        items.sort(key=lambda k: (k.kind.value, k.code))
        return items

    def upsert_knowledge(self, item: KnowledgeRecord) -> KnowledgeRecord:
        item.updated_at = utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO knowledge(id, payload) VALUES(?, ?)", (item.id, item.model_dump_json()))
        return item

    def delete_knowledge(self, kid: str) -> bool:
        with self._lock, self._connect() as conn:
            return conn.execute("DELETE FROM knowledge WHERE id=?", (kid,)).rowcount > 0

    # --- Risks ---
    def list_risks(self) -> list[RiskItem]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT payload FROM risks").fetchall()
        order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
        items = [RiskItem.model_validate_json(r["payload"]) for r in rows]
        items.sort(key=lambda r: (r.status == "retired", order.get(r.blast_radius, 9), r.id))
        return items

    def upsert_risk(self, item: RiskItem) -> RiskItem:
        item.updated_at = utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO risks(id, payload) VALUES(?, ?)", (item.id, item.model_dump_json()))
        return item

    def delete_risk(self, rid: str) -> bool:
        with self._lock, self._connect() as conn:
            return conn.execute("DELETE FROM risks WHERE id=?", (rid,)).rowcount > 0

    # --- Products ---
    def list_products(self) -> list[ProductTrack]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT payload FROM products").fetchall()
        tier_rank = {"tier1_kernel": 0, "tier2_cartridge": 1, "tier3_product": 2}
        items = [ProductTrack.model_validate_json(r["payload"]) for r in rows]
        items.sort(key=lambda p: (tier_rank.get(p.tier, 9), p.port))
        return items

    def upsert_product(self, item: ProductTrack) -> ProductTrack:
        item.updated_at = utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO products(app_id, payload) VALUES(?, ?)",
                (item.app_id, item.model_dump_json()),
            )
        return item

    # --- Idea-to-Architecture Compiler ---
    def compile_idea_brief(self, idea: IdeaItem) -> IdeaItem:
        """Compile a raw idea into a battle-hardened V3 Architecture Prompt using live institutional memory."""
        knowledge = self.list_knowledge()
        risks = [r for r in self.list_risks() if r.status != "retired"]
        products = self.list_products()

        prod_lines = "\n".join(
            f"- `{p.app_id}` ({p.tier}, port {p.port}, phase {p.refactor_phase}/6): {p.notes}" for p in products
        )
        know_lines = "\n".join(
            f"- **{k.code} [{k.kind.value.upper()}] {k.title}**: {k.guardrail or k.decision_or_lesson}"
            for k in knowledge
        )
        risk_lines = "\n".join(
            f"- **{r.id} ({r.blast_radius.upper()}) {r.title}**: {r.mitigation}" for r in risks
        )

        prompt = (
            "You are the Principal Platform Architect for the Tanukura Bento Suite.\n"
            "Compile this raw idea into a battle-hardened V3 modular architecture on the first pass.\n\n"
            f"### RAW IDEA: {idea.title}\n{idea.raw_pitch or '(describe pitch)'}\n\n"
            f"### EXISTING BENTO PLATFORM TOPOLOGY\n{prod_lines}\n\n"
            f"### INSTITUTIONAL MEMORY (ADRs, POSTMORTEMS, ANTI-PATTERNS)\n{know_lines}\n\n"
            f"### ACTIVE PLATFORM RISK REGISTER\n{risk_lines}\n\n"
            "Produce a structured **Idea Compilation Brief** with 5 sections:\n"
            "1. **The Irreducible Core (5% Net-New Meat)**\n"
            "2. **Existing Bento Platform Leverage (95% Reuse)**\n"
            "3. **Pre-Mortem & Scar-Tissue Guardrails** (cite applicable ADRs/PMs/APs above)\n"
            "4. **Target `BentoAppManifest` / `module.yaml` & Event Topics** (including `sunset_date` & `fallback_adapter`)\n"
            "5. **Day-1 Golden Eval Criteria** (5-10 concrete input/output cases & latency/cost ceilings)\n"
        )
        idea.compiled_prompt = prompt
        if idea.stage == IdeaStage.SPARK:
            idea.stage = IdeaStage.COMPILED_V3
        if not idea.platform_leverage:
            idea.platform_leverage = [
                "tanukura-bento-suite (BentoRegistry + BentoEventBus)",
                "Standard /api/bento/* router & ModalOverlay UX contract",
            ]
        if not idea.premortem_guardrails:
            idea.premortem_guardrails = [f"{k.code}: {k.guardrail}" for k in knowledge[:3] if k.guardrail]
        return self.upsert_idea(idea)
