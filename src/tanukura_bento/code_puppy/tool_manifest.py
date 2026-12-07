"""Canonical Grouped Tool Manifest (`tanukura.manifest/v1`) for agent skimming & pre-scanning.

Designed for two consumers:
1. **AI agents skimming over MCP / `/t manifest` / Hub HTTP:** High-level functional groups
   (e.g. `visual_and_3d`, `security_and_identity`, `web_and_networking`) with granular sub-groups,
   `when_to_use` triggers, exact entry surfaces, safety tiers, platforms, and linked workflows.
2. **Fast pre-scanners (`imre`, `tanukura-map`, static tooling):** Deterministic JSON export
   (`tanukura-tools/MANIFEST.json`) that can be read in sub-milliseconds without booting Python.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MANIFEST_SCHEMA_VERSION = "tanukura.manifest/v1"


@dataclass(frozen=True)
class ToolEntry:
    """Single discoverable tool, cartridge, or platform service in the Tanukura ecosystem."""

    id: str
    name: str
    group: str
    subgroup: str
    kind: str  # "cartridge" | "tool" | "platform_service"
    repo_path: str
    summary: str
    when_to_use: str
    keywords: tuple[str, ...]
    slash_command: str = ""
    cli: str = ""
    mcp_surface: str = ""
    http_surface: str = ""
    resource_uri: str = ""
    loadout_cartridge_id: str | None = None
    safety_tier: str = "read_only"  # read_only | local_write | network_egress | privileged_exec | human_confirm_required
    platforms: tuple[str, ...] = ("windows", "macos", "linux")
    workflows: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "group": self.group,
            "subgroup": self.subgroup,
            "kind": self.kind,
            "repo_path": self.repo_path,
            "summary": self.summary,
            "when_to_use": self.when_to_use,
            "keywords": list(self.keywords),
            "entry_surface": {
                "slash": self.slash_command,
                "cli": self.cli,
                "mcp": self.mcp_surface,
                "http": self.http_surface,
                "resource_uri": self.resource_uri,
            },
            "loadout_cartridge_id": self.loadout_cartridge_id,
            "safety_tier": self.safety_tier,
            "platforms": list(self.platforms),
            "workflows": list(self.workflows),
        }

    def to_skim_line(self) -> str:
        gate = f"[cartridge:{self.loadout_cartridge_id}]" if self.loadout_cartridge_id else "[always-on]"
        entry = self.slash_command or self.mcp_surface or self.cli or self.http_surface or self.repo_path
        return f"    - {self.id:<18} ({self.subgroup}) {gate} · {self.when_to_use} -> {entry}"


@dataclass(frozen=True)
class ToolGroupSpec:
    """High-level functional domain grouping for fast top-down agent skimming."""

    id: str
    title: str
    summary: str
    subgroups: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "summary": self.summary,
            "subgroups": list(self.subgroups),
        }


TOOL_GROUPS: tuple[ToolGroupSpec, ...] = (
    ToolGroupSpec(
        id="visual_and_3d",
        title="3D, Imaging, Vector & Layout Tools",
        summary="Raster/SVG creation & visual diff, HTML/TUI/WCAG layout auditing, 3D CAD/meshes, and ComfyUI generative studio.",
        subgroups=("imaging_and_vector", "layout_and_wcag", "3d_and_cad", "generative_studio"),
    ),
    ToolGroupSpec(
        id="security_and_identity",
        title="Security, Cryptography, Secrets & OAuth Tools",
        summary="Streaming SHA-256/JWT/PEM/SBOM verification, cross-platform OS vaults (Win/Mac/Linux/Android/iOS), and human-in-the-loop OAuth 2.0.",
        subgroups=("cryptography_and_integrity", "secrets_and_oauth"),
    ),
    ToolGroupSpec(
        id="web_and_networking",
        title="Web, Networking, Sockets & Live Stream Tools",
        summary="External API capability scanning/translation, browser automation, web portal UI, real-time WebSockets, and stream drift monitoring.",
        subgroups=("api_bridging", "web_and_browser", "sockets_and_rpc", "stream_monitoring"),
    ),
    ToolGroupSpec(
        id="compute_and_sandboxing",
        title="Compute, GPU Cluster, Model Vault & Sandboxing",
        summary="Local GPU + GB10 Spark cluster orchestration, zero-copy model vault deduplication, MicroVMs, and durable rootless Linux /sandbox.",
        subgroups=("gpu_and_llm_cluster", "model_vault", "microvm_and_sandbox"),
    ),
    ToolGroupSpec(
        id="media_and_documents",
        title="Audio, Documents & Wire Schema Tools",
        summary="Audio/MIDI synthesis & waveform rendering, PDF/Office document generation & inspection, and Protobuf/JSON/OpenAPI schema authoring.",
        subgroups=("audio_and_midi", "documents_and_pdf", "schemas_and_contracts"),
    ),
    ToolGroupSpec(
        id="code_and_governance",
        title="Code Intelligence, PR Review, Formal Proofs & Platform Hub",
        summary="Native Rust Python AST repo-map, automated PR auditing, Lean 4 / formal verification, and the Bento Control Plane & TUI.",
        subgroups=("repo_intelligence", "code_review", "formal_verification", "hub_and_tui"),
    ),
)

TOOL_GROUP_BY_ID: dict[str, ToolGroupSpec] = {g.id: g for g in TOOL_GROUPS}

TOOL_MANIFEST_ENTRIES: tuple[ToolEntry, ...] = (
    # --- 1. visual_and_3d ---
    ToolEntry(
        id="chroma-canon",
        name="Chroma Canon",
        group="visual_and_3d",
        subgroup="imaging_and_vector",
        kind="cartridge",
        repo_path="tanukura-tools/chroma-canon",
        summary="SVG authoring/validation/rendering, raster image creation/editing/conversion, and visual diff.",
        when_to_use="Create, edit, convert, validate, or visually inspect SVGs and PNG/JPG/WebP images.",
        keywords=("svg", "png", "image", "raster", "icon", "logo", "render", "visual diff", "chroma"),
        slash_command="/t image | /t svg",
        cli="chroma-canon",
        mcp_surface="svg_create, svg_edit, svg_validate, svg_render_feedback, image_create, image_edit, image_inspect, image_convert, image_visual_diff",
        resource_uri="bento://standards/chroma-canon",
        loadout_cartridge_id="chroma-canon",
        safety_tier="local_write",
        workflows=("visual-asset-loop", "comfyui-easel-dispatch"),
    ),
    ToolEntry(
        id="layout-lens",
        name="Layout Lens",
        group="visual_and_3d",
        subgroup="layout_and_wcag",
        kind="cartridge",
        repo_path="tanukura-tools/layout-lens",
        summary="WCAG contrast audits, HTML/CSS box collision checks, TUI layout audits, and attention heatmaps.",
        when_to_use="Audit HTML, email, CSS boxes, TUI panels, or color contrast against WCAG AA/AAA.",
        keywords=("layout", "wcag", "contrast", "css", "html", "email", "tui", "heatmap", "overlap", "accessibility"),
        slash_command="/t layout",
        cli="layout-lens",
        mcp_surface="layout_audit_html, layout_audit_boxes, layout_audit_tui, layout_wcag_contrast, layout_render_heatmap",
        resource_uri="bento://standards/layout-lens",
        loadout_cartridge_id="layout-lens",
        safety_tier="read_only",
        workflows=("visual-asset-loop",),
    ),
    ToolEntry(
        id="mesh-marshal",
        name="Mesh Marshal",
        group="visual_and_3d",
        subgroup="3d_and_cad",
        kind="cartridge",
        repo_path="tanukura-tools/mesh-marshal",
        summary="3D mesh/CAD inspection, manifold validation, format conversion (STL/OBJ/glTF/STEP), and previews.",
        when_to_use="Inspect, repair, validate, convert, or preview 3D models, CAD meshes, or glTF/STL/OBJ assets.",
        keywords=("3d", "mesh", "cad", "stl", "obj", "gltf", "glb", "manifold", "geometry", "model"),
        slash_command="/t mesh",
        cli="mesh-marshal",
        mcp_surface="mesh_* (enable cartridge `mesh-marshal`)",
        resource_uri="bento://standards/mesh-marshal",
        loadout_cartridge_id="mesh-marshal",
        safety_tier="local_write",
    ),
    ToolEntry(
        id="tanukura-easel",
        name="TTS ComfyUI Cartridge & Studio",
        group="visual_and_3d",
        subgroup="generative_studio",
        kind="platform_service",
        repo_path="tanukura-easel",
        summary=(
            "TTS Console Cartridge for ComfyUI (:8188 GUI / :8189 CUDA Worker / :18190) paired with "
            "278 ROM Genie Cheat Codes, subgraph API compilation, comfy-cli node bridge, and TUI Output Viewer."
        ),
        when_to_use=(
            "Inspect the seated ComfyUI TTS Console Cartridge, compile & execute active ROM Genie Cheat Codes "
            "(Anima, Z-Image-Turbo, Flux, video), or view generated images in the TUI Output Viewer."
        ),
        keywords=(
            "comfyui",
            "comfy",
            "cart",
            "tts",
            "rom genie",
            "easel",
            "anima",
            "z-image",
            "flux",
            "diffusion",
            "checkpoint",
            "lora",
            "cheat code",
            "generative",
        ),
        slash_command="/t comfy",
        mcp_surface="comfyui_* (capability `comfyui-studio`) & tanukura_bento_loadout(action='tts_status'|'comfyui_status')",
        http_surface="http://127.0.0.1:8188 | :8189 | :18190",
        safety_tier="local_write",
        workflows=("comfyui-generate", "comfyui-easel-dispatch"),
    ),
    # --- 2. security_and_identity ---
    ToolEntry(
        id="cipher-crest",
        name="Cipher Crest",
        group="security_and_identity",
        subgroup="cryptography_and_integrity",
        kind="cartridge",
        repo_path="tanukura-tools/cipher-crest",
        summary="Streaming 8 MiB SHA-256/SRI hashing, JWT/JWS/PEM inspection, CycloneDX SBOM checks, and AEAD envelopes.",
        when_to_use="Verify SHA-256 digests on multi-GB weights/artifacts, inspect JWTs/PEM certs, or audit SBOMs.",
        keywords=("sha256", "hash", "checksum", "sri", "jwt", "jws", "pem", "tls", "sbom", "crypto", "signature"),
        slash_command="/t cipher",
        cli="cipher-crest",
        mcp_surface="cipher_* (enable cartridge `cipher-crest`)",
        resource_uri="bento://standards/cipher-crest",
        loadout_cartridge_id="cipher-crest",
        safety_tier="read_only",
        workflows=("artifact-integrity-audit", "model-provision"),
    ),
    ToolEntry(
        id="key-keep",
        name="Key Keep",
        group="security_and_identity",
        subgroup="secrets_and_oauth",
        kind="tool",
        repo_path="tanukura-tools/key-keep",
        summary="Zero-dependency OS credential vault (Win/Mac/Linux/Android/iOS) + OAuth 2.0 Device Flow (RFC 8628) & Loopback PKCE (RFC 7636).",
        when_to_use="Check OAuth status, connect to external sites via human-approved Device Flow/PKCE, or inject vault secrets without ever reading raw tokens.",
        keywords=("oauth", "login", "secret", "vault", "keychain", "keystore", "token", "github", "google", "pkce", "device flow", "android", "ios", "credentials"),
        slash_command="/t oauth [providers|login|status|refresh|logout]",
        cli="key-keep | bento oauth | tanukura-hub oauth",
        mcp_surface="tanukura_bento_loadout(action='oauth_providers'|'oauth_status')",
        http_surface="GET /api/hub/oauth/{providers,status,status/{provider}}",
        resource_uri="bento://oauth/status",
        safety_tier="human_confirm_required",
        platforms=("windows", "macos", "linux", "android", "ios"),
        workflows=("agent-oauth-connect",),
    ),
    # --- 3. web_and_networking ---
    ToolEntry(
        id="api-atlas",
        name="API Atlas",
        group="web_and_networking",
        subgroup="api_bridging",
        kind="tool",
        repo_path="tanukura-tools/api-atlas",
        summary="FastAPI external API capability scanner (OpenAPI 3.x/Swagger, OIDC RFC 8414, MCP), drift detector, and schema-validated payload translator.",
        when_to_use="Scan an external API to learn its exact operations/schemas, detect upstream drift, or translate external JSON cleanly into Tanukura.",
        keywords=("api", "openapi", "swagger", "fastapi", "scan", "bridge", "translate", "atlas", "drift", "external", "oidc", "schema"),
        slash_command="/t api [scan|list|show|invoke]",
        cli="api-atlas",
        mcp_surface="tanukura_bento_loadout(action='api_scan'|'api_list')",
        http_surface="GET/POST /api/hub/atlas/{apis,scan,translate,invoke}",
        resource_uri="bento://atlas/apis",
        safety_tier="network_egress",
    ),
    ToolEntry(
        id="web-weaver",
        name="Web Weaver",
        group="web_and_networking",
        subgroup="web_and_browser",
        kind="tool",
        repo_path="tanukura-tools/web-weaver",
        summary="Structured web crawling, authenticated fetching (backed by key-keep), and content extraction.",
        when_to_use="Fetch, crawl, extract, or automate web pages using scoped credentials from key-keep.",
        keywords=("web", "http", "crawl", "scrape", "fetch", "browser", "url", "site"),
        cli="web-weaver",
        safety_tier="network_egress",
    ),
    ToolEntry(
        id="tanukura-web",
        name="Tanukura Web",
        group="web_and_networking",
        subgroup="web_and_browser",
        kind="platform_service",
        repo_path="tanukura-web",
        summary="Public & studio web frontend / portal for the Tanukura ecosystem.",
        when_to_use="Work on the Tanukura website, landing pages, or web portal UI.",
        keywords=("website", "frontend", "web", "portal", "docs", "ui"),
        safety_tier="local_write",
    ),
    ToolEntry(
        id="tanukura-sockets",
        name="Tanukura Sockets",
        group="web_and_networking",
        subgroup="sockets_and_rpc",
        kind="platform_service",
        repo_path="tanukura-sockets",
        summary="Permissive MIT real-time socket/WebSocket live client and console telemetry bridge.",
        when_to_use="Stream live events, inspect real-time socket telemetry, or connect desktop/console clients.",
        keywords=("socket", "websocket", "realtime", "stream", "network", "rpc", "telemetry", "live"),
        safety_tier="network_egress",
    ),
    ToolEntry(
        id="stream-steward",
        name="Stream Steward",
        group="web_and_networking",
        subgroup="stream_monitoring",
        kind="tool",
        repo_path="tanukura-tools/stream-steward",
        summary="Signed Tier-3 cartridge (:8770) for real-time stream drift detection and telemetry stewardship.",
        when_to_use="Monitor live data/inference streams for drift, anomalies, or quality regressions.",
        keywords=("stream", "drift", "monitor", "anomaly", "events", "steward", "8770"),
        cli="stream-steward",
        http_surface="http://127.0.0.1:8770",
        safety_tier="read_only",
    ),
    # --- 4. compute_and_sandboxing ---
    ToolEntry(
        id="tanukura-tensor",
        name="Tanukura Tensor",
        group="compute_and_sandboxing",
        subgroup="gpu_and_llm_cluster",
        kind="platform_service",
        repo_path="tanukura-tensor",
        summary="Hybrid GB10 Spark cluster + local 5060 Ti GPU orchestration, dry-run swap planning, and ContextPack compiler.",
        when_to_use="Inspect GPU VRAM/thermals, list loaded cluster models, plan safe local GPU swaps, or compile ContextPacks.",
        keywords=("gpu", "vram", "gb10", "spark", "tensor", "vllm", "llm", "swap", "cluster", "contextpack", "5060"),
        slash_command="/t tensor [status|models|plan|swap|unload|temp]",
        cli="tanukura-tensor",
        mcp_surface="tanukura-tensor MCP (`serve-mcp`)",
        http_surface="http://127.0.0.1:8766",
        safety_tier="human_confirm_required",
        workflows=("cartridge-boot-hybrid",),
    ),
    ToolEntry(
        id="model-mapper",
        name="Model Mapper",
        group="compute_and_sandboxing",
        subgroup="model_vault",
        kind="tool",
        repo_path="tanukura-tools/model-mapper",
        summary="Signed Tier-3 cartridge for zero-copy NTFS/POSIX hard-linking and adopting weights into the central Model Vault (F:\\MODELS).",
        when_to_use="Resolve, adopt, deduplicate, or hard-link safetensors/GGUF/ckpt model weights with zero disk duplication.",
        keywords=("model", "weights", "safetensors", "gguf", "hardlink", "dedup", "adopt", "vault", "huggingface", "comfyui"),
        cli="model-mapper",
        safety_tier="local_write",
        workflows=("model-provision", "model-dedup-adopt"),
    ),
    ToolEntry(
        id="vm-vanguard",
        name="VM Vanguard",
        group="compute_and_sandboxing",
        subgroup="microvm_and_sandbox",
        kind="cartridge",
        repo_path="tanukura-tools/vm-vanguard",
        summary="Isolated MicroVM provisioning, snapshotting, and ontology-governed execution sandboxes.",
        when_to_use="Provision or manage isolated MicroVMs for high-isolation untrusted workloads.",
        keywords=("vm", "microvm", "firecracker", "isolation", "hypervisor", "vanguard"),
        slash_command="/t vm",
        cli="vm-vanguard",
        mcp_surface="vm_* (enable cartridge `vm-vanguard`)",
        resource_uri="bento://standards/vm-vanguard",
        loadout_cartridge_id="vm-vanguard",
        safety_tier="privileged_exec",
    ),
    ToolEntry(
        id="tanukura-sandbox",
        name="Tanukura Sandbox",
        group="compute_and_sandboxing",
        subgroup="microvm_and_sandbox",
        kind="tool",
        repo_path="tanukura-tools/tanukura-sandbox",
        summary="Durable rootless Podman Linux /sandbox with tini PID 1 graceful SIGTERM, clang 18, atomic leases, and :ro host mounts.",
        when_to_use="Run Linux-only builds, C/C++/Rust/Python AOT tests (e.g. imre, flare-heliopause, nccl), or isolated shell checks on Windows/macOS.",
        keywords=("sandbox", "podman", "linux", "container", "clang", "imre", "build", "isolated", "tini", "sigterm"),
        slash_command="/t sandbox [doctor|build|run|stop|cleanup]",
        cli="tanukura-sandbox | tanukura-hub sandbox",
        mcp_surface="tanukura_bento_loadout(action='sandbox_doctor'|'sandbox_run')",
        safety_tier="privileged_exec",
    ),
    # --- 5. media_and_documents ---
    ToolEntry(
        id="sonic-synthesis",
        name="Sonic Synthesis",
        group="media_and_documents",
        subgroup="audio_and_midi",
        kind="cartridge",
        repo_path="tanukura-tools/sonic-synthesis",
        summary="Audio/MIDI synthesis, loudness/LUFS analysis, spectrogram/waveform rendering, and format conversion.",
        when_to_use="Generate, analyze, inspect, convert, or visually plot WAV/MP3/FLAC audio or MIDI files.",
        keywords=("audio", "midi", "sound", "wav", "waveform", "spectrogram", "lufs", "tts", "music", "sonic"),
        slash_command="/t audio",
        cli="sonic-synthesis",
        mcp_surface="audio_* (enable cartridge `sonic-synthesis`)",
        resource_uri="bento://standards/sonic-synthesis",
        loadout_cartridge_id="sonic-synthesis",
        safety_tier="local_write",
    ),
    ToolEntry(
        id="folio-forge",
        name="Folio Forge",
        group="media_and_documents",
        subgroup="documents_and_pdf",
        kind="cartridge",
        repo_path="tanukura-tools/folio-forge",
        summary="PDF, DOCX, XLSX, PPTX, and typographic document authoring, rendering, and page inspection.",
        when_to_use="Create, inspect, render, or audit PDFs, Word docs, spreadsheets, slide decks, or reports.",
        keywords=("pdf", "docx", "xlsx", "pptx", "office", "document", "report", "folio", "slides"),
        slash_command="/t folio",
        cli="folio-forge",
        mcp_surface="folio_* (enable cartridge `folio-forge`)",
        resource_uri="bento://standards/folio-forge",
        loadout_cartridge_id="folio-forge",
        safety_tier="local_write",
    ),
    ToolEntry(
        id="schema-smith",
        name="Schema Smith",
        group="media_and_documents",
        subgroup="schemas_and_contracts",
        kind="cartridge",
        repo_path="tanukura-tools/schema-smith",
        summary="JSON Schema, OpenAPI, Protobuf, and wire-contract validation, diffing, and code generation.",
        when_to_use="Design, validate, diff, or compile JSON Schema, OpenAPI, Protobuf, or wire schemas.",
        keywords=("schema", "jsonschema", "openapi", "protobuf", "proto3", "contract", "wire", "zod", "wit"),
        slash_command="/t schema",
        cli="schema-smith",
        mcp_surface="schema_* (enable cartridge `schema-smith`)",
        resource_uri="bento://standards/schema-smith",
        loadout_cartridge_id="schema-smith",
        safety_tier="read_only",
    ),
    # --- 6. code_and_governance ---
    ToolEntry(
        id="tanukura-map",
        name="Tanukura Map",
        group="code_and_governance",
        subgroup="repo_intelligence",
        kind="tool",
        repo_path="tanukura-tools/tanukura-map",
        summary="Native Rust semantic Python AST indexer: module exports, typed signatures, line ranges, reverse callers, and AP-DUR-001 audits.",
        when_to_use="Find symbols, signatures, callers, or durability issues across any TANUKURA repo in milliseconds before reading raw files.",
        keywords=("map", "ast", "rust", "symbol", "callers", "index", "search", "audit", "ap-dur-001", "repo"),
        slash_command="/t map <repo|all> [query|callers|audit] [--json]",
        cli="tanukura-map | tanukura-hub map",
        mcp_surface="tanukura_bento_loadout(action='repo_map')",
        http_surface="GET /api/hub/map/{repo}[/query|/callers|/audit]",
        resource_uri="bento://map/{repo}",
        safety_tier="read_only",
    ),
    ToolEntry(
        id="pr-proctor",
        name="PR Proctor",
        group="code_and_governance",
        subgroup="code_review",
        kind="tool",
        repo_path="tanukura-tools/pr-proctor",
        summary="Signed Tier-3 cartridge (:8765) for automated PR review, patch verification, and diff governance.",
        when_to_use="Review pull requests, verify patches, or run automated PR quality gates.",
        keywords=("pr", "pull request", "review", "diff", "patch", "proctor", "8765"),
        cli="pr-proctor",
        http_surface="http://127.0.0.1:8765",
        safety_tier="read_only",
    ),
    ToolEntry(
        id="axiom-arbiter",
        name="Axiom Arbiter",
        group="code_and_governance",
        subgroup="formal_verification",
        kind="cartridge",
        repo_path="tanukura-tools/axiom-arbiter",
        summary="Lean 4 kernel formal verification, mathematical proof checking, and seeded numerical invariants.",
        when_to_use="Verify formal proofs, check Lean 4 theorems, or audit mathematical invariants.",
        keywords=("lean", "proof", "axiom", "formal", "math", "theorem", "verify", "arbiter"),
        slash_command="/axiom",
        cli="axiom-arbiter",
        mcp_surface="axiom_* (enable cartridge `axiom-arbiter`)",
        resource_uri="bento://standards/axiom-arbiter",
        loadout_cartridge_id="axiom-arbiter",
        safety_tier="read_only",
    ),
    ToolEntry(
        id="tanukura-hub",
        name="Tanukura Hub",
        group="code_and_governance",
        subgroup="hub_and_tui",
        kind="tool",
        repo_path="tanukura-tools/tanukura-hub",
        summary="Zero-port standalone CLI (`tanukura-hub` / `thub`) routing `/t` commands, workflows, repo-map, sandbox, and OAuth.",
        when_to_use="Run any `/t` hub command directly from a terminal or automation script.",
        keywords=("hub", "thub", "cli", "slash", "router", "workflows"),
        slash_command="/t | /tanukura | /狸",
        cli="tanukura-hub | thub",
        safety_tier="read_only",
    ),
    ToolEntry(
        id="tanukura-bento-suite",
        name="Tanukura Bento Suite",
        group="code_and_governance",
        subgroup="hub_and_tui",
        kind="platform_service",
        repo_path="tanukura-bento-suite",
        summary="Platform control plane: MCP 2025-06-18 server, canonical workflows (`tanukura.workflows/v1`), Bento Hub (:8760), conformance (`bento conform`), and multi-harness installer.",
        when_to_use="Orchestrate multi-tool workflows, switch cartridge loadouts, verify cartridge conformance/signatures, or install into AI harnesses.",
        keywords=("bento", "mcp", "workflow", "loadout", "preset", "conform", "sign", "guard", "install", "manifest"),
        slash_command="/t workflows | /t next | /t manifest | /t preset | /t bento",
        cli="bento | tanukura-mcp",
        mcp_surface="tanukura_bento_loadout",
        http_surface="http://127.0.0.1:8760/api/hub/* | /mcp",
        resource_uri="bento://manifest",
        safety_tier="local_write",
        workflows=("model-provision", "model-dedup-adopt", "cartridge-boot-hybrid", "comfyui-easel-dispatch", "artifact-integrity-audit", "visual-asset-loop", "agent-oauth-connect"),
    ),
    ToolEntry(
        id="tanukura-tui",
        name="Tanukura TUI",
        group="code_and_governance",
        subgroup="hub_and_tui",
        kind="platform_service",
        repo_path="tanukura-tui",
        summary="Japanese craft terminal UI engine: Bento cards, Wagara themes, Compute & Storage Bento, ROM Genie panel, and live telemetry pills.",
        when_to_use="Build or customize interactive terminal dashboards, Bento widgets, themes, or telemetry panels.",
        keywords=("tui", "terminal", "theme", "wagara", "dashboard", "rom genie", "bento card"),
        slash_command="/t tui | /t dash | /t theme",
        safety_tier="read_only",
    ),
)

TOOL_BY_ID: dict[str, ToolEntry] = {t.id: t for t in TOOL_MANIFEST_ENTRIES}


def export_tool_manifest(
    *,
    group: str = "",
    subgroup: str = "",
    query: str = "",
) -> dict[str, Any]:
    """Return the canonical grouped tool manifest (`tanukura.manifest/v1`), optionally filtered."""
    grp = (group or "").strip().lower()
    sub = (subgroup or "").strip().lower()
    q = (query or "").strip().lower()

    if grp and grp not in TOOL_GROUP_BY_ID:
        valid = ", ".join(g.id for g in TOOL_GROUPS)
        return {
            "ok": False,
            "schema": MANIFEST_SCHEMA_VERSION,
            "error": f"Unknown manifest group {group!r}. Valid groups: {valid}",
        }

    entries = list(TOOL_MANIFEST_ENTRIES)
    if grp:
        entries = [e for e in entries if e.group == grp]
    if sub:
        entries = [e for e in entries if e.subgroup == sub]
    if q:
        q_tokens = [tok for tok in q.replace("-", " ").split() if tok]
        filtered: list[ToolEntry] = []
        for e in entries:
            hay = " ".join([e.id, e.name, e.group, e.subgroup, e.summary, e.when_to_use, *e.keywords]).lower()
            if all(tok in hay for tok in q_tokens):
                filtered.append(e)
        entries = filtered

    groups_out: list[dict[str, Any]] = []
    for gspec in TOOL_GROUPS:
        if grp and gspec.id != grp:
            continue
        g_entries = [e for e in entries if e.group == gspec.id]
        if (sub or q) and not g_entries:
            continue
        sub_map: dict[str, list[dict[str, Any]]] = {}
        for e in g_entries:
            sub_map.setdefault(e.subgroup, []).append(e.to_dict())
        groups_out.append(
            {
                **gspec.to_dict(),
                "tool_count": len(g_entries),
                "subgroups_detail": [
                    {"id": sg_id, "tools": sg_tools}
                    for sg_id, sg_tools in sub_map.items()
                ],
            }
        )

    return {
        "ok": True,
        "schema": MANIFEST_SCHEMA_VERSION,
        "total_groups": len(groups_out),
        "total_tools": len(entries),
        "group_ids": [g.id for g in TOOL_GROUPS],
        "groups": groups_out,
    }


def format_manifest_skim(*, group: str = "", subgroup: str = "", query: str = "") -> str:
    """Render an ultra-compact agent-skimmable summary of all Tanukura tools by high-level group."""
    doc = export_tool_manifest(group=group, subgroup=subgroup, query=query)
    if not doc.get("ok"):
        return f"狸 Manifest error: {doc.get('error', 'unknown')}"

    lines = [
        f"狸 Tanukura Tool Manifest ({MANIFEST_SCHEMA_VERSION} · {doc['total_tools']} tools across {doc['total_groups']} groups)",
        "  Tip: `/t manifest <group> --json` or MCP `bento://manifest/<group>` for full schemas.",
    ]
    for grp_obj in doc["groups"]:
        lines.append(f"\n[{grp_obj['id']}] {grp_obj['title']} ({grp_obj['tool_count']})")
        for sg in grp_obj["subgroups_detail"]:
            for t_dict in sg["tools"]:
                entry = TOOL_BY_ID[t_dict["id"]]
                lines.append(entry.to_skim_line())
    return "\n".join(lines)


def write_static_tools_manifest(target_path: Path | None = None) -> Path:
    """Write deterministic `tanukura-tools/MANIFEST.json` for zero-import pre-scanning (`imre`/`tanukura-map`)."""
    from tanukura_bento.storage.atomic import atomic_write_text

    if target_path is None:
        workspace_root = Path(__file__).resolve().parents[4]
        target_path = workspace_root / "tanukura-tools" / "MANIFEST.json"
    doc = export_tool_manifest()
    doc["skim_index"] = format_manifest_skim()
    atomic_write_text(target_path, json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    return target_path


def suggest_ecosystem_synergies(description: str = "") -> dict[str, Any]:
    """Cross-reference a proposed new tool/feature against every Tanukura tool, workflow & surface for practical synergies."""
    from tanukura_bento.code_puppy.workflows import WORKFLOW_REGISTRY

    raw = (description or "").strip()
    tokens = {tok for tok in raw.lower().replace("-", " ").replace("_", " ").split() if len(tok) >= 3}

    matched_tools: list[dict[str, Any]] = []
    for entry in TOOL_MANIFEST_ENTRIES:
        hay = " ".join([entry.id, entry.name, entry.group, entry.subgroup, entry.summary, entry.when_to_use, *entry.keywords]).lower()
        hits = sorted(tok for tok in tokens if tok in hay)
        if hits:
            matched_tools.append(
                {
                    "tool_id": entry.id,
                    "name": entry.name,
                    "group": entry.group,
                    "subgroup": entry.subgroup,
                    "matched_keywords": hits,
                    "how_it_connects": entry.when_to_use,
                    "entry_surface": {
                        "slash": entry.slash_command,
                        "cli": entry.cli,
                        "mcp": entry.mcp_surface,
                        "http": entry.http_surface,
                    },
                }
            )
    matched_tools.sort(key=lambda item: (-len(item["matched_keywords"]), item["tool_id"]))

    matched_workflows: list[dict[str, Any]] = []
    for wf in WORKFLOW_REGISTRY:
        hay = " ".join([wf.id, wf.title, wf.summary, wf.category, *wf.triggers, *(s.tool for s in wf.steps)]).lower()
        hits = sorted(tok for tok in tokens if tok in hay)
        if hits:
            matched_workflows.append(
                {
                    "workflow_id": wf.id,
                    "title": wf.title,
                    "matched_keywords": hits,
                    "summary": wf.summary,
                }
            )
    matched_workflows.sort(key=lambda item: (-len(item["matched_keywords"]), item["workflow_id"]))

    integration_checklist = [
        {"surface": "Tool Manifest (`MANIFEST.json` / `tool_manifest.py`)", "check": "Register tool in its high-level group + subgroup so agents discover it via `bento://manifest/skim`."},
        {"surface": "MCP Control Plane (`tanukura-bento` MCP)", "check": "Expose read-only resources/actions or cartridge tools with proper `ToolAnnotations` and `structuredContent`."},
        {"surface": "Vault & OAuth (`key-keep`)", "check": "Store any credentials/tokens in `KeyringVault` or OAuth 2.0 profiles (`oauth_discover` / `oauth_scopes`) — zero plaintext secrets."},
        {"surface": "External APIs (`api-atlas`)", "check": "If talking to a third-party HTTP/OIDC/MCP service, scan it with `api-atlas` for drift detection & schema validation."},
        {"surface": "Workflow Registry (`workflows.py`)", "check": "Add or extend a canonical multi-tool workflow if this chains with other Tanukura tools."},
        {"surface": "User Surfaces (`/t` CLI + Bento Web Hub `:8760` + `tanukura-tui`)", "check": "Expose `/t` alphabetical completions and a Web Hub GUI or TUI drawer control where human configuration helps."},
        {"surface": "Integrity & Events (`cipher-crest` / `BentoEventBus`)", "check": "Emit structured events on SQLite WAL `BentoEventBus` or verify downloaded artifacts with streaming SHA-256."},
    ]

    return {
        "ok": True,
        "schema": "tanukura.synergy/v1",
        "subject": raw or "(general new Tanukura development)",
        "matched_tools": matched_tools[:10],
        "matched_workflows": matched_workflows[:6],
        "integration_checklist": integration_checklist,
    }


def handle_manifest_subcommand(args: Sequence[str]) -> str:
    """Handle `/t manifest [group|skim|search <q>|synergy <desc>] [--json]`."""
    tokens = list(args)
    want_json = "--json" in tokens
    cleaned = [t for t in tokens if t != "--json"]

    group = ""
    subgroup = ""
    query = ""
    if cleaned:
        first = cleaned[0].lower()
        if first in ("help", "-h", "--help"):
            return (
                "狸 Tanukura Tool Manifest (`tanukura.manifest/v1`)\n"
                "  /t manifest [--json]                   Skim all tools grouped by high-level function\n"
                "  /t manifest <group> [--json]           Filter to one group: "
                + ", ".join(g.id for g in TOOL_GROUPS)
                + "\n  /t manifest search <keywords> [--json] Search tools by capability/keyword"
                + "\n  /t manifest synergy <desc> [--json]    Check cross-tool synergies for a new feature or tool"
            )
        if first == "skim":
            return format_manifest_skim()
        if first == "synergy":
            desc = " ".join(cleaned[1:]).strip()
            syn = suggest_ecosystem_synergies(desc)
            if want_json:
                return json.dumps(syn, indent=2, ensure_ascii=False)
            lines = [f"狸 Tanukura Cross-Tool Synergy Check — {syn['subject']}:"]
            if syn["matched_tools"]:
                lines.append("  Existing tools with direct synergy:")
                for mt in syn["matched_tools"][:6]:
                    lines.append(f"    - {mt['tool_id']} [{mt['group']}] — {mt['how_it_connects']}")
            if syn["matched_workflows"]:
                lines.append("  Related canonical workflows:")
                for mw in syn["matched_workflows"][:4]:
                    lines.append(f"    - {mw['workflow_id']}: {mw['title']}")
            lines.append("  Integration checklist:")
            for item in syn["integration_checklist"]:
                lines.append(f"    [ ] {item['surface']}: {item['check']}")
            return "\n".join(lines)
        if first == "search":
            query = " ".join(cleaned[1:]).strip()
        elif first in TOOL_GROUP_BY_ID:
            group = first
            if len(cleaned) > 1:
                subgroup = cleaned[1].lower()
        else:
            # Check if user passed a subgroup or free-text search
            all_subs = {s for g in TOOL_GROUPS for s in g.subgroups}
            if first in all_subs:
                subgroup = first
            else:
                query = " ".join(cleaned).strip()

    if want_json:
        return json.dumps(export_tool_manifest(group=group, subgroup=subgroup, query=query), indent=2, ensure_ascii=False)
    return format_manifest_skim(group=group, subgroup=subgroup, query=query)


__all__ = [
    "MANIFEST_SCHEMA_VERSION",
    "TOOL_BY_ID",
    "TOOL_GROUPS",
    "TOOL_GROUP_BY_ID",
    "TOOL_MANIFEST_ENTRIES",
    "ToolEntry",
    "ToolGroupSpec",
    "export_tool_manifest",
    "format_manifest_skim",
    "handle_manifest_subcommand",
    "suggest_ecosystem_synergies",
    "write_static_tools_manifest",
]
