"""Platform Governance, Weak-Signal Radar, Idea Accelerator, Institutional Memory, and Risk Register store."""

from __future__ import annotations

import sqlite3
import threading
import uuid
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, Field

from tanukura_bento.manifest import BENTO_PORTS, get_bento_home, utc_now_iso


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
        app_id="tanukura-bento-suite",
        name="Tanukura Bento Hub & SDK",
        repo="tanukura/tanukura-bento-suite",
        visibility="private",
        tier="tier1_kernel",
        port=BENTO_PORTS["bento-hub"],
        status="active",
        refactor_phase=4,
        golden_eval_ready=True,
        bento_sdk_wired=True,
        notes="Tier 1 platform kernel, local discovery, SQLite WAL event bus, and dogfooded Control Plane.",
    ),
    ProductTrack(
        app_id="model-mapper",
        name="Model Mapper",
        repo="tanukura/model-mapper",
        visibility="public",
        tier="tier3_product",
        port=BENTO_PORTS["model-mapper"],
        status="active",
        refactor_phase=3,
        golden_eval_ready=True,
        bento_sdk_wired=True,
        notes="Standalone zero-copy Model Vault, SHA-256 validator & XYFlow Node Map (Bento SDK wired).",
    ),
    ProductTrack(
        app_id="pr-proctor",
        name="PR Proctor",
        repo="tanukura/pr-proctor",
        visibility="public",
        tier="tier3_product",
        port=BENTO_PORTS["pr-proctor"],
        status="active",
        refactor_phase=3,
        golden_eval_ready=True,
        bento_sdk_wired=True,
        notes="Mission Control for Prism PR reviews, DGX Spark Auto-Yield, tok/s tracking & SmolVM (Bento SDK wired).",
    ),
    ProductTrack(
        app_id="stream-steward",
        name="Stream Steward",
        repo="tanukura/stream-steward",
        visibility="private",
        tier="tier2_cartridge",
        port=BENTO_PORTS["stream-steward"],
        status="experimental",
        refactor_phase=4,
        golden_eval_ready=True,
        bento_sdk_wired=True,
        sunset_date="2027-01-31",
        notes="First Bento box built natively on tanukura-bento-suite: 3-stage upstream drift & worktree sync.",
    ),
    ProductTrack(
        app_id="vm-vanguard",
        name="VM Vanguard",
        repo="tanukura/vm-vanguard",
        visibility="private",
        tier="tier2_cartridge",
        port=BENTO_PORTS["vm-vanguard"],
        status="active",
        refactor_phase=4,
        golden_eval_ready=True,
        bento_sdk_wired=True,
        notes="SmolVM microVM orchestrator & Pydantic AI SmolvmCliBackend: ephemeral sandboxes, persistent DB/web/K3s/K0s VMs & model-RAM reclaim.",
    ),
]

SEED_KNOWLEDGE: list[KnowledgeRecord] = [
    KnowledgeRecord(
        id="know_adr_001",
        code="ADR-001",
        kind=KnowledgeKind.ADR,
        title="Zero-Daemon Local Discovery + SQLite WAL Event Bus",
        context="Local-first desktop/workstation AI tools must communicate without requiring Docker, Redis, or cloud brokers.",
        decision_or_lesson="Use atomic registry.json + SQLite WAL events.db with optional localhost HTTP push.",
        guardrail="All Bento boxes must degrade gracefully and operate 100% standalone when no peers are online.",
        applies_to=["all"],
    ),
    KnowledgeRecord(
        id="know_adr_002",
        code="ADR-002",
        kind=KnowledgeKind.ADR,
        title="Clean Upstream Engine Bridge (Never Patch Upstream Repos)",
        context="Modifying third-party git checkouts blocks clean git pull updates and creates silent drift.",
        decision_or_lesson="Keep upstream checkouts untouched; wrap via operator configs, env vars, and Stream Steward contracts.",
        guardrail="Require .upstream-sync.json and WRAPPER_MANIFEST.md on every wrapper repository.",
        applies_to=["pr-proctor", "stream-steward"],
    ),
    KnowledgeRecord(
        id="know_pm_001",
        code="PM-001",
        kind=KnowledgeKind.POSTMORTEM,
        title="Windows os.kill(pid, 0) Broadcasts CTRL_C_EVENT to Console Group",
        context="Running pytest on Windows killed the parent CLI session when _pid_alive() called POSIX os.kill(pid, 0).",
        decision_or_lesson="On Windows, signal 0 equals CTRL_C_EVENT rather than a harmless process existence probe.",
        guardrail="Always use kernel32.OpenProcess + GetExitCodeProcess on os.name == 'nt'; ban os.kill(pid, 0) on Windows.",
        applies_to=["all"],
    ),
    KnowledgeRecord(
        id="know_ap_001",
        code="AP-001",
        kind=KnowledgeKind.ANTI_PATTERN,
        title="Hardcoded Personal Paths, LAN IPs, or Secrets in Tracked Source",
        context="Fast local prototyping tends to embed C:\\Users\\... paths or 192.168.x.x cluster IPs directly in defaults.",
        decision_or_lesson="Keep personal runtime values strictly in local SQLite state or env vars; keep repo defaults generic.",
        guardrail="Run automated privacy grep before publishing any public Bento repository.",
        applies_to=["all"],
    ),
    KnowledgeRecord(
        id="know_bp_001",
        code="BP-001",
        kind=KnowledgeKind.BLUEPRINT,
        title="Safe-Start Mission Control + Human-in-the-Loop Approval Gate",
        context="Automated GPU/GitHub agents can burn compute or submit unwanted approvals if enabled immediately on boot.",
        decision_or_lesson="Start dispatchers OFF (backlog-only), default public repos to auto-approve OFF, and expose 1-click manual overrides.",
        guardrail="Every autonomous actuator must provide dry-run preview and an explicit master kill switch.",
        applies_to=["pr-proctor", "stream-steward"],
    ),
]

SEED_SIGNALS: list[SignalItem] = [
    SignalItem(
        id="sig_seed_001",
        title="OpenAI-Compatible Local Cluster Native Telemetry Standardization",
        category=SignalCategory.MODEL_RUNTIME,
        summary="Expose uniform live connections, prefill/decode tok/s, and VRAM metrics across Spark, vLLM, and llama.cpp.",
        domain_leverage=5,
        market_blindspot=4,
        target_port="TelemetryPort / InferencePort",
        status=SignalStatus.SPIKE_READY,
    ),
    SignalItem(
        id="sig_seed_002",
        title="Hardware-Isolated MicroVMs (SmolVM / KVM) for Untrusted Agent Execution",
        category=SignalCategory.HARDWARE_EDGE,
        summary="Run external PR tests and spike prototypes inside sub-second microVMs rather than host shells.",
        domain_leverage=5,
        market_blindspot=4,
        target_port="SandboxPort",
        status=SignalStatus.WATCHING,
    ),
]

SEED_RISKS: list[RiskItem] = [
    RiskItem(
        id="RISK-001",
        title="Primary Local LLM Cluster Contention During Interactive Sessions",
        affected_products=["pr-proctor", "stream-steward"],
        shared_contract="InferencePort / cluster.busy",
        category=RiskCategory.BLAST_RADIUS,
        blast_radius="high",
        mitigation="Smart Auto-Yield pauses background dispatch on external traffic + broadcasts cluster.busy on BentoEventBus.",
        fallback_adapter="Deterministic zero-token triage / SQLite durable backlog",
        owner="Platform Core",
        review_cadence="Monthly",
    ),
    RiskItem(
        id="RISK-002",
        title="Upstream Engine CLI / Schema Drift",
        affected_products=["pr-proctor"],
        shared_contract="WRAPPER_MANIFEST.md / .upstream-sync.json",
        category=RiskCategory.CONTRACT_DRIFT,
        blast_radius="medium",
        mitigation="Stream Steward monitors upstream public_surface_globs and stages worktree parity PRs before upgrading.",
        fallback_adapter="Pinned upstream SHA in .upstream-sync.json",
        owner="Stream Steward",
        review_cadence="Weekly",
    ),
]

SEED_IDEAS: list[IdeaItem] = [
    IdeaItem(
        id="idea_seed_001",
        title="Cross-App Verified Model Speed Badges (model-mapper <-> pr-proctor)",
        raw_pitch="Surface real-world DGX Spark decode/prefill tok/s from pr-proctor directly inside model-mapper's Vault Browser, and tag SHA-256 verified weights inside pr-proctor.",
        stage=IdeaStage.COMPILED_V3,
        tier="tier2_cartridge",
        irreducible_core="Bi-directional event subscription between model.verified and benchmark.recorded on BentoEventBus.",
        platform_leverage=["BentoEventBus (SQLite WAL)", "BentoRegistry (:8761 & :8765)", "Existing SQLite schemas"],
        premortem_guardrails=[
            "Fail-open if sibling app is offline (ADR-001)",
            "Zero cross-app SQLite file reads — communicate strictly via BentoEventBus",
        ],
        golden_eval_criteria=[
            "model-mapper boots with 0 errors when pr-proctor is offline",
            "benchmark.recorded event updates model speed badge within 2s when both run",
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
        conn = sqlite3.connect(str(self.db_path), timeout=20.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS signals (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS ideas (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS knowledge (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS risks (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS products (app_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                """
            )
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
