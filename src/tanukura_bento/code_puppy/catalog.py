"""Canonical Tanukura · Bento cartridge catalog, presets, settings, UC sync, and Bento service probes."""

from __future__ import annotations

import concurrent.futures
import importlib
import importlib.util
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, overload

from tanukura_bento.code_puppy._tui_bridge import ensure_tanukura_tui_on_path
from tanukura_bento.code_puppy.bento_ui import (
    BENTO_SPACING_SPECS,
    DEFAULT_ACRYLIC_OPACITY,
    DEFAULT_BENTO_SPACING,
    DEFAULT_RAIN_INTENSITY,
    DEFAULT_TENSOR_BENTO_ORDER,
    DEFAULT_WAVE_COUNT,
    SHIPPO_RAIN_LEVELS,
    WAVE_COUNT_ORDER,
    set_acrylic_material_enabled,
    set_acrylic_opacity,
    set_active_appearance,
    set_bento_spacing,
    set_extended_edge_fade_enabled,
    set_rain_intensity,
    set_reflective_surface_enabled,
    set_tensor_bento_enabled_map,
    set_tensor_bento_order,
    set_tensor_legend_enabled,
    set_wave_animation_enabled,
    set_wave_count,
)
from tanukura_bento.code_puppy.themes import (
    BUILTIN_THEMES,
    DEFAULT_BACKGROUND_ID,
    DEFAULT_LOOK_STYLE_ID,
    DEFAULT_THEME_ID,
    LOOK_STYLES,
    WAGARA_BACKGROUNDS,
    BentoTheme,
    LookStyleSpec,
    WagaraBackgroundSpec,
    build_custom_theme_from_dict,
    normalize_hex_color,
)
from tanukura_bento.manifest import BENTO_PORTS, get_bento_home
from tanukura_bento.storage.atomic import atomic_write_text


@dataclass(frozen=True)
class ActionSpec:
    """Metadata for a second-stage subcommand action (e.g. `/t image inspect <path>`)."""

    name: str
    args_hint: str
    description: str
    takes_path: bool = False


@dataclass(frozen=True)
class SubcommandSpec:
    """Metadata for a first-stage `/tanukura` studio subcommand."""

    name: str
    cartridge_id: str
    handler_attr: str
    description: str
    actions: tuple[ActionSpec, ...]


@dataclass(frozen=True)
class CartridgeSpec:
    """Canonical metadata for one of the 9 `tanukura-tools` cartridges."""

    id: str
    name: str
    cli_alias: str
    module: str
    slash_commands: tuple[str, ...]
    uc_files: tuple[str, ...]
    domain: str
    standards_summary: str
    visual_feedback: str
    default_enabled: bool = False


@dataclass(frozen=True)
class BentoServiceSpec:
    """Canonical localhost control-plane service in `tanukura-bento-suite`."""

    app_id: str
    name: str
    port: int
    role: str


CARTRIDGES: tuple[CartridgeSpec, ...] = (
    CartridgeSpec(
        id="chroma-canon",
        name="Chroma Canon",
        cli_alias="ccanon",
        module="chroma_canon.code_puppy_plugin",
        slash_commands=("image", "svg"),
        uc_files=("chroma_canon.py", "svg_studio.py", "image_canon.py"),
        domain="2D Vector & Universal Imaging",
        standards_summary="W3C SVG 2, W3C PNG 3, ISO JPEG, WebP, AVIF, GIF89a, TIFF 6.0, PDF",
        visual_feedback="Sub-10ms resvg PNG + viewBox coordinate grid + 3-panel pixel diff",
        default_enabled=True,
    ),
    CartridgeSpec(
        id="layout-lens",
        name="Layout Lens",
        cli_alias="llens",
        module="layout_lens.code_puppy_plugin",
        slash_commands=("layout",),
        uc_files=("layout_lens.py",),
        domain="Web/TUI Box-Geometry & Accessibility",
        standards_summary="W3C WCAG 2.2 AA/AAA, WAI-ARIA 1.2, WHATWG HTML, CSS Box, ECMA-48 TUI",
        visual_feedback="Diagnostic PNG heatmap for box collisions, overflow & WCAG contrast",
        default_enabled=True,
    ),
    CartridgeSpec(
        id="sonic-synthesis",
        name="Sonic Synthesis",
        cli_alias="ssynth",
        module="sonic_synthesis.code_puppy_plugin",
        slash_commands=("audio",),
        uc_files=("sonic_synthesis.py",),
        domain="Audio, Waveform, Synthesis & Loudness",
        standards_summary="RIFF/BWF WAVE, RFC 9639 FLAC, Ogg/Opus, AIFF, MIDI 1/2, ITU-R BS.1770-5",
        visual_feedback="3-panel Audio Sheet PNG (Waveform, DFT Spectrogram, LUFS timeline)",
        default_enabled=False,
    ),
    CartridgeSpec(
        id="schema-smith",
        name="Schema Smith",
        cli_alias="ssmith",
        module="schema_smith.code_puppy_plugin",
        slash_commands=("schema",),
        uc_files=("schema_smith.py",),
        domain="Data Contracts, Wire Schemas & SQL",
        standards_summary="Pydantic v2, JSON Schema 2020-12, OpenAPI 3.1, ISO SQL DDL, Protobuf, Zod",
        visual_feedback="Cross-format schema translator, SQL query planner & ER Diagram PNG",
        default_enabled=False,
    ),
    CartridgeSpec(
        id="folio-forge",
        name="Folio Forge",
        cli_alias="fforge",
        module="folio_forge.code_puppy_plugin",
        slash_commands=("folio",),
        uc_files=("folio_forge.py",),
        domain="Documents, Typesetting & Office Archives",
        standards_summary="ISO 32000-2 PDF 2.0, OOXML (.docx/.xlsx/.pptx), ODF, EPUB 3.3, GFM",
        visual_feedback="Multi-page Contact-Sheet PNG with margin guides & cross-format redlines",
        default_enabled=False,
    ),
    CartridgeSpec(
        id="mesh-marshal",
        name="Mesh Marshal",
        cli_alias="mmarshal",
        module="mesh_marshal.code_puppy_plugin",
        slash_commands=("mesh",),
        uc_files=("mesh_marshal.py",),
        domain="3D Geometry, CAD, PCB & Spatial Assets",
        standards_summary="Khronos glTF 2.0/.glb, OBJ, STL, 3MF, OpenUSD .usda, ISO STEP, Gerber",
        visual_feedback="4-panel Spatial Contact-Sheet PNG (Front, Right, Top, Isometric 3D)",
        default_enabled=False,
    ),
    CartridgeSpec(
        id="cipher-crest",
        name="Cipher Crest",
        cli_alias="ccrest",
        module="cipher_crest.code_puppy_plugin",
        slash_commands=("cipher",),
        uc_files=("cipher_crest.py",),
        domain="Cryptographic Envelopes, PKI & SBOMs",
        standards_summary="IETF JOSE (JWS/JWK/JWT), ITU-T X.509, OpenSSH, NIST FIPS, SPDX/CycloneDX",
        visual_feedback="Cryptographic Posture & SBOM Audit Card PNG with secret redaction",
        default_enabled=False,
    ),
    CartridgeSpec(
        id="vm-vanguard",
        name="VM Vanguard",
        cli_alias="vvanguard",
        module="vm_vanguard.code_puppy_plugin",
        slash_commands=("vm",),
        uc_files=("vm_vanguard.py",),
        domain="Hardware-Isolated MicroVMs & Single-Binary K8s",
        standards_summary="SmolVM MicroVM (WHPX/KVM/HVF), OCI 1.1, OASIS VIRTIO 1.2, K3s & K0s",
        visual_feedback="VM Fleet & Model-RAM Topology Card PNG with 0-MB stopped VM reclaim",
        default_enabled=False,
    ),    CartridgeSpec(
        id="axiom-arbiter",
        name="Axiom Arbiter",
        cli_alias="aarbiter",
        module="axiom_arbiter.code_puppy_plugin",
        slash_commands=("axiom",),
        uc_files=(),
        domain="Formal Proofs & Empirical Claim Verification",
        standards_summary="Lean 4 kernel axioms (propext, Classical.choice, Quot.sound), seeded numerical sandbox",
        visual_feedback="4-panel Proof & Verification Audit Card PNG (DAG, axioms, convergence, provenance)",
        default_enabled=False,
    ),
)

CARTRIDGE_BY_ID: dict[str, CartridgeSpec] = {c.id: c for c in CARTRIDGES}

SUBCOMMANDS: dict[str, SubcommandSpec] = {
    "image": SubcommandSpec(
        name="image",
        cartridge_id="chroma-canon",
        handler_attr="handle_image_command",
        description="狸 Chroma Canon · Universal standards-governed image engine",
        actions=(
            ActionSpec("inspect", "<path>", "Inspect image structure, Exif/ICC & color palette", True),
            ActionSpec("validate", "<path>", "Validate binary structure against governing standard", True),
            ActionSpec("convert", "<src> <dst>", "Convert between vector, raster, icon & PDF formats", True),
            ActionSpec("diff", "<a> <b> [out.png]", "Compute pixel PSNR/MAE diff & visual heatmap", True),
            ActionSpec("standards", "[format]", "Show organizing body & specification details", False),
        ),
    ),
    "svg": SubcommandSpec(
        name="svg",
        cartridge_id="chroma-canon",
        handler_attr="handle_svg_command",
        description="狸 Chroma Canon · W3C SVG 2 visual feedback, validation & optimization",
        actions=(
            ActionSpec("view", "<path>", "Render SVG with coordinate grid & bounding boxes", True),
            ActionSpec("validate", "<path>", "Validate SVG against W3C SVG 2 & Path BNF grammar", True),
            ActionSpec("optimize", "<path>", "Prune unused defs, round floats & upgrade hrefs", True),
            ActionSpec("fit", "<path>", "Auto-fit SVG viewBox to computed content bounds", True),
        ),
    ),
    "layout": SubcommandSpec(
        name="layout",
        cartridge_id="layout-lens",
        handler_attr="handle_layout_command",
        description="狸 Layout Lens · W3C WCAG 2.2, WAI-ARIA 1.2, CSS Box & ECMA-48 TUI auditor",
        actions=(
            ActionSpec("standards", "[id]", "Show WCAG 2.2, WAI-ARIA 1.2, HTML, CSS & ECMA-48 specs", False),
            ActionSpec("contrast", "<fg> <bg>", "Compute WCAG 2.2 contrast ratio & accessible hex fix", False),
            ActionSpec("html", "<path>", "Audit HTML/CSS for accessibility, contrast & collisions", True),
            ActionSpec("boxes", "<path.json>", "Audit 2D UI boxes JSON for collisions & overflow", True),
            ActionSpec("tui", "<path.ansi>", "Audit ECMA-48 ANSI terminal screen for width & CJK", True),
        ),
    ),
    "audio": SubcommandSpec(
        name="audio",
        cartridge_id="sonic-synthesis",
        handler_attr="handle_audio_command",
        description="狸 Sonic Synthesis · Audio analysis, LUFS loudness & 3-panel spectrogram",
        actions=(
            ActionSpec("standards", "[format]", "Show RIFF/FLAC/Opus/MIDI/BS.1770 rules", False),
            ActionSpec("inspect", "<path>", "Analyze Peak/RMS dBFS, LUFS, dominant Hz & silence", True),
            ActionSpec("validate", "<path>", "Validate audio binary headers against spec", True),
            ActionSpec("render", "<path> [out.png]", "Render 3-panel Waveform + Spectrogram + LUFS PNG", True),
        ),
    ),
    "schema": SubcommandSpec(
        name="schema",
        cartridge_id="schema-smith",
        handler_attr="handle_schema_command",
        description="狸 Schema Smith · Schema validation, translation, diff, SQL plan & ER diagram",
        actions=(
            ActionSpec("standards", "[format]", "Show Pydantic, JSON Schema, OpenAPI, SQL & Protobuf rules", False),
            ActionSpec("validate", "<path> [fmt]", "Validate schema against governing standard", True),
            ActionSpec("translate", "<src> <fmt> [out]", "Translate across Pydantic/JSON Schema/OpenAPI/SQL/Proto/TS", True),
            ActionSpec("diff", "<old> <new>", "Cross-format breaking-change & drift analyzer", True),
            ActionSpec("plan", "<ddl.sql> <query>", "Run SQLite EXPLAIN QUERY PLAN & index advisor", True),
            ActionSpec("diagram", "<src> [out.png]", "Render Entity-Relationship (ER) diagram PNG", True),
        ),
    ),
    "folio": SubcommandSpec(
        name="folio",
        cartridge_id="folio-forge",
        handler_attr="handle_folio_command",
        description="狸 Folio Forge · Universal document studio & multi-page contact-sheet verifier",
        actions=(
            ActionSpec("standards", "[format]", "Show PDF 2.0, OOXML, ODF, EPUB 3.3 & GFM rules", False),
            ActionSpec("validate", "<path>", "Validate document archive & structure", True),
            ActionSpec("inspect", "<path>", "Extract headings, paragraphs, tables & warnings", True),
            ActionSpec("convert", "<src> <dst>", "Convert between .md, .docx, .xlsx, .pptx, .odt, .epub, .pdf", True),
            ActionSpec("redline", "<a> <b>", "Cross-format clause-by-clause redline diff", True),
            ActionSpec("sheet", "<path> [out.png]", "Render multi-page visual contact-sheet PNG", True),
        ),
    ),
    "mesh": SubcommandSpec(
        name="mesh",
        cartridge_id="mesh-marshal",
        handler_attr="handle_mesh_command",
        description="狸 Mesh Marshal · 3D mesh, CAD & Gerber validator + 4-view orthographic studio",
        actions=(
            ActionSpec("standards", "[format]", "Show glTF 2.0, OBJ, STL, 3MF, OpenUSD, STEP & Gerber specs", False),
            ActionSpec("render", "<path> [out.png]", "Render 4-view orthographic + isometric contact sheet", True),
            ActionSpec("topology", "<path>", "Analyze manifoldness, Euler characteristic & bounds", True),
            ActionSpec("validate", "<path>", "Validate 3D mesh/CAD/Gerber file against spec", True),
            ActionSpec("create", "<primitive> <out>", "Create primitive 3D mesh (cube, sphere, torus, cylinder)", True),
            ActionSpec("convert", "<src> <dst>", "Convert between 3D mesh formats", True),
        ),
    ),
    "cipher": SubcommandSpec(
        name="cipher",
        cartridge_id="cipher-crest",
        handler_attr="handle_cipher_command",
        description="狸 Cipher Crest · JWT/JWK/SSH/PEM inspector, FIPS hasher & SBOM auditor",
        actions=(
            ActionSpec("standards", "[id]", "Show JOSE, X.509, OpenSSH, FIPS & SPDX/CycloneDX specs", False),
            ActionSpec("jwt", "<token>", "Inspect & validate RFC 7515/7519/8725 JWT", False),
            ActionSpec("jwk", "<path-or-json>", "Inspect JWK/JWKS, compute thumbprint & redact secrets", True),
            ActionSpec("ssh", "<path-or-line>", "Inspect OpenSSH wire format & SHA256 fingerprint", True),
            ActionSpec("pem", "<path>", "Inspect PEM / X.509 DER & block private keys", True),
            ActionSpec("hash", "<path> [expected]", "Compute SHA-256/512, SHA3, BLAKE2b & W3C SRI digests", True),
            ActionSpec("sbom", "<dir-or-file> [fmt]", "Generate or audit CycloneDX 1.5 / SPDX 2.3 SBOM", True),
        ),
    ),
    "vm": SubcommandSpec(
        name="vm",
        cartridge_id="vm-vanguard",
        handler_attr="handle_vm_command",
        description="狸 VM Vanguard · SmolVM microVMs, persistent K3s/K0s & model-RAM reclaim",
        actions=(
            ActionSpec("ontology", "[id]", "Show SmolVM, OCI 1.1, VIRTIO 1.2 & K3s/K0s specs", False),
            ActionSpec("list", "", "List active and stopped SmolVM microVMs", False),
            ActionSpec("ephemeral", "<cmd...>", "Run command in hardware-isolated ephemeral microVM", False),
            ActionSpec("provision", "<preset> [name]", "Provision persistent DB/web/K8s microVM", False),
            ActionSpec("start", "<name>", "Boot persistent microVM", False),
            ActionSpec("stop", "<name>", "Stop microVM & reclaim host RAM (0 MB)", False),
            ActionSpec("exec", "<name> <cmd...>", "Execute command inside persistent microVM", False),
            ActionSpec("k8s", "<name> [k3s|k0s]", "Bootstrap single-binary Kubernetes inside microVM", False),
            ActionSpec("reclaim", "", "Stop idle VMs to reclaim unified RAM for local LLMs", False),
        ),
    ),
}

BENTO_SERVICES: tuple[BentoServiceSpec, ...] = (
    BentoServiceSpec(
        app_id="bento-hub",
        name="Tanukura Bento Hub (Web GUI)",
        port=BENTO_PORTS["bento-hub"],
        role="Control plane webapp, Weak-Signal Radar, ADRs & Event Bus Dogfood Lab",
    ),
    BentoServiceSpec(
        app_id="model-mapper",
        name="Model Mapper",
        port=BENTO_PORTS["model-mapper"],
        role="Zero-copy Model Vault, SHA-256 validator & visual Node Map",
    ),
    BentoServiceSpec(
        app_id="pr-proctor",
        name="PR Proctor",
        port=BENTO_PORTS["pr-proctor"],
        role="Automated PR reviews, Spark Auto-Yield & tok/s benchmarking",
    ),
    BentoServiceSpec(
        app_id="stream-steward",
        name="Stream Steward",
        port=BENTO_PORTS["stream-steward"],
        role="Upstream drift analyzer & wrapper sync pipeliner",
    ),
    BentoServiceSpec(
        app_id="vm-vanguard",
        name="VM Vanguard Mesh",
        port=BENTO_PORTS["vm-vanguard"],
        role="SmolVM microVM fleet orchestrator & model-RAM reclamation",
    ),
)

# Protected default presets shipped with Tanukura (cannot be deleted; can be reordered alongside custom presets)
BUILTIN_PRESETS: dict[str, dict[str, Any]] = {
    "visual": {
        "id": "visual",
        "name": "Visual Web/UI Studio",
        "description": "Chroma Canon + Layout Lens (~2.4k tok)",
        "cartridges": ("chroma-canon", "layout-lens"),
        "builtin": True,
    },
    "minimal": {
        "id": "minimal",
        "name": "Minimal (Security + VM)",
        "description": "Cipher Crest + VM Vanguard (14 tools)",
        "cartridges": ("cipher-crest", "vm-vanguard"),
        "builtin": True,
    },
    "full": {
        "id": "full",
        "name": "Full Tanukura Arsenal",
        "description": "Enable all 8 cartridges (56 tools)",
        "cartridges": tuple(c.id for c in CARTRIDGES),
        "builtin": True,
    },
}

# Backwards-compatible mapping of built-in presets
LOADOUT_PRESETS: dict[str, tuple[str, tuple[str, ...]]] = {
    k: (f"{v['name']} — {v['description']}", tuple(v["cartridges"]))
    for k, v in BUILTIN_PRESETS.items()
}

DEFAULT_SETTINGS: dict[str, Any] = {
    "startup_preset": "remember_last",     # "remember_last" or any preset_id
    "token_budget_ceiling": 4000,          # 0 = off, or target token cap (e.g. 2500, 4000, 6000, 8500)
    "standards_default_view": "formatted", # "formatted" | "json"
    "bento_auto_open_browser": True,
    "bento_hub_port": 8760,
    "wave_animation": True,                # Animate Wagara canvas patterns
    "wave_count": DEFAULT_WAVE_COUNT,      # 1..4 concurrent Seigaiha wave rows (default 2, random 0.5-8s)
    "rain_intensity": DEFAULT_RAIN_INTENSITY,  # "mist" | "sprinkles" | "shower" | "storm" | "downpour"
    "reflective_surface": False,           # Mirror bottom canvas rows on a reflective lacquer floor
    "extended_edge_fade": False,           # Wider smooth vignette fade on all 4 canvas edges
    "acrylic_material": False,             # Translucent frosted glass inside Bento boxes
    "acrylic_opacity": DEFAULT_ACRYLIC_OPACITY,  # 50..95% opaqueness (higher = subtler bleed-through)
    "bento_spacing": DEFAULT_BENTO_SPACING,  # "compact" | "normal" | "relaxed" | "airy"
    "tensor_legend_enabled": True,         # Enable Legend Bento & alt+l toggle on TENSOR tab
    "tensor_bento_order": list(DEFAULT_TENSOR_BENTO_ORDER),
    "tensor_bento_enabled": {bid: True for bid in DEFAULT_TENSOR_BENTO_ORDER},
    "active_drawer_panel": "gpu",             # the drawer tab picked with ctrl+pgdn / ctrl+1..9
}

TOKEN_CEILING_CHOICES: tuple[int, ...] = (0, 2500, 4000, 6000, 8500)


def get_bento_suite_root() -> Path:
    """Return the canonical `tanukura-bento-suite` workspace directory (with relocation fallback)."""
    for env_key in ("TANUKURA_BENTO_SUITE_ROOT", "TANUKURA_BENTO_ROOT"):
        override = os.environ.get(env_key, "").strip()
        if override and Path(override).exists():
            return Path(override).resolve()
    here = Path(__file__).resolve().parents[3]
    if (here / "pyproject.toml").exists():
        return here
    from tanukura_bento.runtime import read_installation_metadata

    saved = read_installation_metadata().get("bento_suite_root", "")
    if saved and Path(saved).exists():
        return Path(saved).resolve()
    return here


def get_monorepo_root() -> Path:
    """Return the sibling `tanukura-tools` cartridge monorepo directory (with relocation fallback)."""
    override = os.environ.get("TANUKURA_TOOLS_ROOT", "").strip()
    if override and Path(override).exists():
        return Path(override).resolve()
    sibling = get_bento_suite_root().parent / "tanukura-tools"
    if sibling.exists():
        return sibling
    from tanukura_bento.runtime import read_installation_metadata

    saved = read_installation_metadata().get("tools_root", "")
    if saved and Path(saved).exists():
        return Path(saved).resolve()
    return sibling


def ensure_monorepo_paths(monorepo_root: Path | None = None) -> Path:
    """Ensure pure-Python `src/` trees are importable, adding `.venv` `site-packages` ONLY when ABI-compatible."""
    from tanukura_bento.runtime import is_venv_abi_compatible, venv_site_packages_dirs

    ensure_tanukura_tui_on_path()
    bento_src = str((get_bento_suite_root() / "src").resolve())
    if bento_src not in sys.path and Path(bento_src).exists():
        sys.path.insert(0, bento_src)

    root = (monorepo_root or get_monorepo_root()).resolve()
    for spec in CARTRIDGES:
        src_dir = str(root / spec.id / "src")
        if src_dir not in sys.path and Path(src_dir).exists():
            sys.path.insert(0, src_dir)

    tools_venv = root / ".venv"
    if is_venv_abi_compatible(tools_venv):
        for site_candidate in venv_site_packages_dirs(tools_venv):
            site_str = str(site_candidate)
            if site_str not in sys.path:
                sys.path.append(site_str)
    return root


def get_puppy_home(puppy_home: Path | None = None) -> Path:
    """Return Code Puppy's config directory (matching Code Puppy 1.0 `XDG_CONFIG_HOME/code_puppy` or `~/.code_puppy`)."""
    if puppy_home is not None:
        return Path(puppy_home).resolve()
    override = os.environ.get("TANUKURA_PUPPY_HOME", "").strip()
    if override:
        return Path(override).resolve()
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg_cfg:
        return (Path(xdg_cfg) / "code_puppy").resolve()
    return (Path.home() / ".code_puppy").resolve()


def _safe_has_module(module_name: str) -> bool:
    """Safely test whether `module_name` is available without failing on `sys.modules[name] = None`."""
    if module_name in sys.modules:
        return sys.modules[module_name] is not None
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ValueError):
        return False


def detect_code_puppy_target_version(
    puppy_home: Path | None = None,
    *,
    target_version: str = "auto",
    inspect_existing: bool = False,
) -> Literal["1.0", "0.0.x"]:
    """Detect whether to target Code Puppy 1.0 (native Pax) or 0.0.x (legacy `register_callbacks.py`)."""
    raw = str(target_version or "auto").strip().lower()
    if raw in ("1.0", "1", "v1", "pax"):
        return "1.0"
    if raw in ("0.0.x", "0", "0.0", "legacy"):
        return "0.0.x"
    if raw != "auto":
        raise ValueError(f"Unsupported target_version {target_version!r}; expected 'auto', '1.0', or '0.0.x'.")

    env_target = os.environ.get("TANUKURA_CODE_PUPPY_TARGET", "").strip().lower()
    if env_target in ("1.0", "1", "v1", "pax"):
        return "1.0"
    if env_target in ("0.0.x", "0", "0.0", "legacy"):
        return "0.0.x"

    home = get_puppy_home(puppy_home)
    if inspect_existing:
        tanukura_dir = home / "plugins" / "tanukura"
        reg_file = tanukura_dir / "register_callbacks.py"
        init_file = tanukura_dir / "__init__.py"
        if reg_file.is_file():
            return "0.0.x"
        if init_file.is_file():
            try:
                init_txt = init_file.read_text(encoding="utf-8", errors="replace")
                if "TanukuraBentoPlugin" in init_txt or "TanukuraPlugin" in init_txt:
                    return "1.0"
            except OSError:
                pass

    has_pax = _safe_has_module("pydantic_ai_pax")
    has_0x_cmd_reg = _safe_has_module("code_puppy.command_line.command_registry")
    if has_0x_cmd_reg and not has_pax:
        return "0.0.x"
    if has_pax:
        return "1.0"
    if shutil.which("pup") is not None:
        return "1.0"
    if (home / "config.db").is_file():
        return "1.0"
    return "0.0.x"


def is_code_puppy_v1(
    puppy_home: Path | None = None,
    *,
    target_version: str = "auto",
    inspect_existing: bool = False,
) -> bool:
    """Return `True` when targeting Code Puppy 1.0 (`pydantic-ai-pax` / `pup`)."""
    return (
        detect_code_puppy_target_version(
            puppy_home,
            target_version=target_version,
            inspect_existing=inspect_existing,
        )
        == "1.0"
    )


def get_puppy_runtime_state_dir(puppy_home: Path | None = None) -> Path:
    """Return Code Puppy 1.0's runtime state dir (`$XDG_STATE_HOME/code_puppy` or `<puppy_home>/state`).

    `TANUKURA_PUPPY_HOME` points at the *config* home (`$XDG_CONFIG_HOME/code_puppy`), so an explicit
    `XDG_STATE_HOME` wins: Code Puppy keeps mutable state (workspaces, sessions) out of config.
    """
    if puppy_home is not None:
        return (Path(puppy_home).resolve() / "state").resolve()
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    if xdg_state:
        return (Path(xdg_state) / "code_puppy").resolve()
    override = os.environ.get("TANUKURA_PUPPY_HOME", "").strip()
    if override:
        return (Path(override).resolve() / "state").resolve()
    return (get_puppy_home() / "state").resolve()


def resolve_pax_workspace_registry_dir(puppy_home: Path | None = None) -> Path:
    """Return Pax's workspace registry path (`<runtime_state_dir>/workspaces/registry`)."""
    return get_puppy_runtime_state_dir(puppy_home) / "workspaces" / "registry"


def get_pax_workspaces_dir(puppy_home: Path | None = None) -> Path:
    """Alias for `resolve_pax_workspace_registry_dir()`."""
    return resolve_pax_workspace_registry_dir(puppy_home)


def list_pax_workspaces(puppy_home: Path | None = None) -> list[dict[str, Any]]:
    """Read Pax workspace records from `<runtime_state_dir>/workspaces/registry/<ID>/workspace.json`."""
    reg_dir = resolve_pax_workspace_registry_dir(puppy_home)
    if not reg_dir.is_dir():
        return []
    records: list[dict[str, Any]] = []
    for child in sorted(reg_dir.iterdir(), key=lambda p: p.name):
        if not child.is_dir():
            continue
        ws_file = child / "workspace.json"
        if not ws_file.is_file():
            continue
        try:
            parsed = json.loads(ws_file.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                records.append(parsed)
        except Exception:
            continue
    return records


def config_file_path(puppy_home: Path | None = None) -> Path:
    """Return `~/.code_puppy/tanukura/config.json`."""
    return get_puppy_home(puppy_home) / "tanukura" / "config.json"


def default_config() -> dict[str, Any]:
    """Return default Tanukura Control Center configuration."""
    return {
        "version": 2,
        "enabled_cartridges": {c.id: c.default_enabled for c in CARTRIDGES},
        "preset_order": list(BUILTIN_PRESETS.keys()),
        "custom_presets": {},
        "look_style": DEFAULT_LOOK_STYLE_ID,
        "theme": DEFAULT_THEME_ID,
        "background_style": DEFAULT_BACKGROUND_ID,
        "custom_themes": {},
        "sync_uc_tools": True,
        "settings": {
            **DEFAULT_SETTINGS,
            "tensor_bento_order": list(DEFAULT_TENSOR_BENTO_ORDER),
            "tensor_bento_enabled": {bid: True for bid in DEFAULT_TENSOR_BENTO_ORDER},
        },
    }


def _normalize_preset_order(order_raw: Any, custom_presets: dict[str, Any]) -> list[str]:
    valid_ids = set(BUILTIN_PRESETS.keys()) | set(custom_presets.keys())
    normalized: list[str] = []
    if isinstance(order_raw, list):
        for pid in order_raw:
            if isinstance(pid, str) and pid in valid_ids and pid not in normalized:
                normalized.append(pid)
    # Guarantee all built-in presets and all custom presets appear in the list
    for bid in BUILTIN_PRESETS:
        if bid not in normalized:
            normalized.append(bid)
    for cid in custom_presets:
        if cid not in normalized:
            normalized.append(cid)
    return normalized


def canonical_loadout_path() -> Path:
    """Return the harness-agnostic Bento loadout path (`%APPDATA%/tanukura/bento/loadout.json`)."""
    return get_bento_home() / "loadout.json"


def _resolve_active_config_read_path(puppy_home: Path | None = None) -> Path:
    """Choose the freshest config file when `puppy_home` is default `None` (shared across all harnesses)."""
    cp_path = config_file_path(puppy_home)
    if puppy_home is not None or os.environ.get("TANUKURA_PUPPY_HOME", "").strip():
        return cp_path
    bento_path = canonical_loadout_path()
    if bento_path.exists() and cp_path.exists():
        try:
            return bento_path if bento_path.stat().st_mtime_ns >= cp_path.stat().st_mtime_ns else cp_path
        except OSError:
            return cp_path
    if bento_path.exists():
        return bento_path
    return cp_path


def loadout_mtime_token(puppy_home: Path | None = None) -> tuple[int, int]:
    """Return `(mtime_ns, size)` fingerprint for live `bento mcp` tool-list hot reload."""
    p = _resolve_active_config_read_path(puppy_home)
    try:
        st = p.stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return 0, 0


def load_config(puppy_home: Path | None = None, *, sync_appearance: bool = True) -> dict[str, Any]:
    """Load shared Tanukura · Bento loadout config with graceful migration and fallback to defaults."""
    path = _resolve_active_config_read_path(puppy_home)
    base = default_config()
    if not path.exists():
        if sync_appearance:
            sync_appearance_from_config(base)
        return base
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            enabled_raw = raw.get("enabled_cartridges", {})
            if isinstance(enabled_raw, dict):
                for c in CARTRIDGES:
                    if c.id in enabled_raw and isinstance(enabled_raw[c.id], bool):
                        base["enabled_cartridges"][c.id] = enabled_raw[c.id]
            if isinstance(raw.get("sync_uc_tools"), bool):
                base["sync_uc_tools"] = raw["sync_uc_tools"]

            custom_raw = raw.get("custom_presets", {})
            if isinstance(custom_raw, dict):
                cleaned_custom: dict[str, dict[str, Any]] = {}
                for pid, pval in custom_raw.items():
                    if not isinstance(pid, str) or pid in BUILTIN_PRESETS or not isinstance(pval, dict):
                        continue
                    c_list = [
                        c for c in pval.get("cartridges", [])
                        if isinstance(c, str) and c in CARTRIDGE_BY_ID
                    ]
                    cleaned_custom[pid] = {
                        "id": pid,
                        "name": str(pval.get("name") or pid),
                        "description": str(pval.get("description") or ""),
                        "cartridges": c_list,
                    }
                base["custom_presets"] = cleaned_custom

            base["preset_order"] = _normalize_preset_order(raw.get("preset_order"), base["custom_presets"])

            custom_themes_raw = raw.get("custom_themes", {})
            if isinstance(custom_themes_raw, dict):
                cleaned_themes: dict[str, dict[str, Any]] = {}
                for tid, tval in custom_themes_raw.items():
                    if not isinstance(tid, str) or tid in BUILTIN_THEMES or not isinstance(tval, dict):
                        continue
                    hydrated = build_custom_theme_from_dict(tid, tval)
                    cleaned_themes[tid] = {
                        "id": tid,
                        "name": hydrated.name,
                        "kanji": hydrated.kanji,
                        "subtitle": hydrated.subtitle,
                        "lore": hydrated.lore,
                        "primary": hydrated.primary,
                        "cream": hydrated.cream,
                        "secondary": hydrated.secondary,
                        "focus": hydrated.focus,
                        "action": hydrated.action,
                        "canvas_grey": hydrated.canvas_grey,
                    }
                base["custom_themes"] = cleaned_themes

            raw_look = raw.get("look_style")
            if isinstance(raw_look, str) and raw_look in LOOK_STYLES:
                base["look_style"] = raw_look

            raw_theme = raw.get("theme")
            if isinstance(raw_theme, str) and (raw_theme in BUILTIN_THEMES or raw_theme in base["custom_themes"]):
                base["theme"] = raw_theme

            raw_bg = raw.get("background_style")
            if isinstance(raw_bg, str) and raw_bg in WAGARA_BACKGROUNDS:
                base["background_style"] = raw_bg

            settings_raw = raw.get("settings", {})
            if isinstance(settings_raw, dict):
                if isinstance(settings_raw.get("startup_preset"), str):
                    base["settings"]["startup_preset"] = settings_raw["startup_preset"]
                if isinstance(settings_raw.get("token_budget_ceiling"), int):
                    base["settings"]["token_budget_ceiling"] = max(0, settings_raw["token_budget_ceiling"])
                if settings_raw.get("standards_default_view") in ("formatted", "json"):
                    base["settings"]["standards_default_view"] = settings_raw["standards_default_view"]
                if isinstance(settings_raw.get("bento_auto_open_browser"), bool):
                    base["settings"]["bento_auto_open_browser"] = settings_raw["bento_auto_open_browser"]
                if isinstance(settings_raw.get("wave_animation"), bool):
                    base["settings"]["wave_animation"] = settings_raw["wave_animation"]
                if isinstance(settings_raw.get("wave_count"), int) and settings_raw["wave_count"] in WAVE_COUNT_ORDER:
                    base["settings"]["wave_count"] = settings_raw["wave_count"]
                if settings_raw.get("rain_intensity") in SHIPPO_RAIN_LEVELS:
                    base["settings"]["rain_intensity"] = settings_raw["rain_intensity"]
                if isinstance(settings_raw.get("reflective_surface"), bool):
                    base["settings"]["reflective_surface"] = settings_raw["reflective_surface"]
                if isinstance(settings_raw.get("extended_edge_fade"), bool):
                    base["settings"]["extended_edge_fade"] = settings_raw["extended_edge_fade"]
                if isinstance(settings_raw.get("acrylic_material"), bool):
                    base["settings"]["acrylic_material"] = settings_raw["acrylic_material"]
                raw_op = settings_raw.get("acrylic_opacity")
                if not isinstance(raw_op, bool) and isinstance(raw_op, int) and 0 <= raw_op <= 100:
                    base["settings"]["acrylic_opacity"] = raw_op
                raw_sp = settings_raw.get("bento_spacing")
                if isinstance(raw_sp, str) and raw_sp.strip().lower() in BENTO_SPACING_SPECS:
                    base["settings"]["bento_spacing"] = raw_sp.strip().lower()
                if isinstance(settings_raw.get("tensor_legend_enabled"), bool):
                    base["settings"]["tensor_legend_enabled"] = settings_raw["tensor_legend_enabled"]
                raw_order = settings_raw.get("tensor_bento_order")
                if isinstance(raw_order, list):
                    valid_set = set(DEFAULT_TENSOR_BENTO_ORDER)
                    cleaned_order: list[str] = []
                    for item in raw_order:
                        s_item = str(item).strip().lower()
                        if s_item in valid_set and s_item not in cleaned_order:
                            cleaned_order.append(s_item)
                    for bid in DEFAULT_TENSOR_BENTO_ORDER:
                        if bid not in cleaned_order:
                            cleaned_order.append(bid)
                    base["settings"]["tensor_bento_order"] = cleaned_order
                raw_enabled = settings_raw.get("tensor_bento_enabled")
                if isinstance(raw_enabled, dict):
                    merged_en = dict(base["settings"]["tensor_bento_enabled"])
                    for bid in DEFAULT_TENSOR_BENTO_ORDER:
                        if bid in raw_enabled and isinstance(raw_enabled[bid], bool):
                            merged_en[bid] = raw_enabled[bid]
                    base["settings"]["tensor_bento_enabled"] = merged_en
                if isinstance(settings_raw.get("bento_hub_port"), int) and 1024 <= settings_raw["bento_hub_port"] <= 65535:
                    base["settings"]["bento_hub_port"] = settings_raw["bento_hub_port"]
                if isinstance(settings_raw.get("active_drawer_panel"), str) and settings_raw["active_drawer_panel"]:
                    base["settings"]["active_drawer_panel"] = settings_raw["active_drawer_panel"]
                raw_ratio = settings_raw.get("drawer_width_ratio")
                if not isinstance(raw_ratio, bool) and isinstance(raw_ratio, (int, float)) and raw_ratio > 0:
                    base["settings"]["drawer_width_ratio"] = float(raw_ratio)
                # Keep other persisted drawer/plugin keys (e.g. tensor_temp_unit) across load/save cycles.
                for key, value in settings_raw.items():
                    if key not in DEFAULT_SETTINGS and key != "drawer_width_ratio":
                        base["settings"][key] = value
    except Exception:
        fallback = default_config()
        if sync_appearance:
            sync_appearance_from_config(fallback)
        return fallback
    if sync_appearance:
        sync_appearance_from_config(base)
    return base


def save_config(cfg: dict[str, Any], puppy_home: Path | None = None) -> Path:
    """Atomically write `config.json` (and mirror to canonical `%APPDATA%/tanukura/bento/loadout.json` on host)."""
    serialized = json.dumps(cfg, indent=2) + "\n"
    path = config_file_path(puppy_home)
    atomic_write_text(path, serialized)

    if puppy_home is None and not os.environ.get("TANUKURA_PUPPY_HOME", "").strip():
        try:
            bento_path = canonical_loadout_path()
            atomic_write_text(bento_path, serialized)
        except OSError:
            pass
    return path


def resolve_cartridge_id(query: str) -> str | None:
    """Resolve a cartridge ID from ID, snake_case name, CLI alias, or slash subcommand."""
    q = query.strip().lower()
    if not q:
        return None
    q_hyphen = q.replace("_", "-")
    if q_hyphen in CARTRIDGE_BY_ID:
        return q_hyphen
    for spec in CARTRIDGES:
        if q in (spec.cli_alias.lower(), spec.name.lower()) or q in spec.slash_commands:
            return spec.id
    matches = [c.id for c in CARTRIDGES if c.id.startswith(q_hyphen)]
    if len(matches) == 1:
        return matches[0]
    return None


def _slugify_preset_id(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return slug or "custom-preset"


def list_ordered_presets(
    cfg: dict[str, Any] | None = None,
    puppy_home: Path | None = None,
) -> list[dict[str, Any]]:
    """Return all presets (built-in + user custom) in user-configured `preset_order`."""
    active_cfg = cfg if cfg is not None else load_config(puppy_home)
    custom_map = active_cfg.get("custom_presets", {})
    order = _normalize_preset_order(active_cfg.get("preset_order"), custom_map)

    items: list[dict[str, Any]] = []
    for pid in order:
        if pid in BUILTIN_PRESETS:
            b = BUILTIN_PRESETS[pid]
            c_ids = list(b["cartridges"])
            desc = b["description"]
            name = b["name"]
            is_builtin = True
        elif pid in custom_map:
            c = custom_map[pid]
            c_ids = [cid for cid in c.get("cartridges", []) if cid in CARTRIDGE_BY_ID]
            name = str(c.get("name") or pid)
            desc = str(c.get("description") or "")
            is_builtin = False
        else:
            continue

        total_tools = 0
        total_tok = 0
        for cid in c_ids:
            t_names, t_tok, _ = _cartridge_tool_and_prompt_meta(CARTRIDGE_BY_ID[cid])
            total_tools += len(t_names)
            total_tok += t_tok

        if not desc:
            if not c_ids:
                desc = "0 LLM tools · /t CLI subcommands active"
            else:
                short_names = " + ".join(CARTRIDGE_BY_ID[cid].name for cid in c_ids[:2])
                if len(c_ids) > 2:
                    short_names += f" +{len(c_ids) - 2}"
                desc = f"{short_names} ({total_tools} tools)"

        items.append(
            {
                "id": pid,
                "name": name,
                "description": desc,
                "cartridges": c_ids,
                "builtin": is_builtin,
                "tool_count": total_tools,
                "est_tokens": total_tok,
            }
        )
    return items


def create_or_update_custom_preset(
    name: str,
    cartridge_ids: Sequence[str],
    *,
    preset_id: str | None = None,
    description: str = "",
    puppy_home: Path | None = None,
) -> dict[str, Any]:
    """Create or update a user-defined preset. Built-in presets are immutable and protected."""
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("Preset name cannot be empty.")

    cfg = load_config(puppy_home)
    custom_map = cfg.setdefault("custom_presets", {})

    if preset_id is not None:
        pid = preset_id.strip().lower()
        if pid in BUILTIN_PRESETS:
            raise ValueError(f"Built-in Tanukura preset {pid!r} cannot be modified.")
    else:
        base_slug = _slugify_preset_id(clean_name)
        if base_slug in BUILTIN_PRESETS:
            base_slug = f"custom-{base_slug}"
        pid = base_slug
        suffix = 2
        while pid in BUILTIN_PRESETS:
            pid = f"{base_slug}-{suffix}"
            suffix += 1

    valid_cartridges = [c.id for c in CARTRIDGES if c.id in set(cartridge_ids)]
    entry = {
        "id": pid,
        "name": clean_name,
        "description": description.strip(),
        "cartridges": valid_cartridges,
    }
    custom_map[pid] = entry
    order = _normalize_preset_order(cfg.get("preset_order"), custom_map)
    if pid not in order:
        order.append(pid)
    cfg["preset_order"] = order
    save_config(cfg, puppy_home)
    return entry


def delete_custom_preset(
    preset_id: str,
    *,
    puppy_home: Path | None = None,
) -> dict[str, Any]:
    """Delete a custom user preset. Raises `ValueError` if `preset_id` is a built-in Tanukura preset."""
    pid = preset_id.strip().lower()
    if pid in BUILTIN_PRESETS:
        raise ValueError(f"Built-in Tanukura preset '{BUILTIN_PRESETS[pid]['name']}' cannot be deleted.")

    cfg = load_config(puppy_home)
    custom_map = cfg.get("custom_presets", {})
    if pid not in custom_map:
        raise ValueError(f"Custom preset {preset_id!r} not found.")

    removed = custom_map.pop(pid)
    cfg["preset_order"] = [x for x in _normalize_preset_order(cfg.get("preset_order"), custom_map) if x != pid]
    if cfg.get("settings", {}).get("startup_preset") == pid:
        cfg["settings"]["startup_preset"] = "remember_last"
    save_config(cfg, puppy_home)
    return removed


def reorder_preset(
    preset_id: str,
    direction: int,
    *,
    puppy_home: Path | None = None,
) -> list[str]:
    """Move `preset_id` up (`direction = -1`) or down (`direction = +1`) in `preset_order`."""
    cfg = load_config(puppy_home)
    order = _normalize_preset_order(cfg.get("preset_order"), cfg.get("custom_presets", {}))
    if preset_id not in order:
        return order
    idx = order.index(preset_id)
    new_idx = max(0, min(len(order) - 1, idx + (-1 if direction < 0 else 1)))
    if new_idx != idx:
        order[idx], order[new_idx] = order[new_idx], order[idx]
        cfg["preset_order"] = order
        save_config(cfg, puppy_home)
    return order


def sync_appearance_from_config(cfg: dict[str, Any]) -> tuple[BentoTheme, WagaraBackgroundSpec]:
    """Synchronize `bento_ui` runtime theme & Wagara background from `cfg`."""
    theme_id = str(cfg.get("theme") or DEFAULT_THEME_ID)
    custom_themes = cfg.get("custom_themes", {})
    if theme_id in BUILTIN_THEMES:
        theme = BUILTIN_THEMES[theme_id]
    elif isinstance(custom_themes, dict) and theme_id in custom_themes:
        theme = build_custom_theme_from_dict(theme_id, custom_themes[theme_id])
    else:
        theme = BUILTIN_THEMES[DEFAULT_THEME_ID]

    bg_id = str(cfg.get("background_style") or DEFAULT_BACKGROUND_ID)
    if bg_id not in WAGARA_BACKGROUNDS:
        bg_id = DEFAULT_BACKGROUND_ID
    bg_spec = WAGARA_BACKGROUNDS[bg_id]
    look_id = str(cfg.get("look_style") or DEFAULT_LOOK_STYLE_ID)
    if look_id not in LOOK_STYLES:
        look_id = DEFAULT_LOOK_STYLE_ID
    set_active_appearance(theme, bg_id, look_id)
    wave_on = bool(cfg.get("settings", {}).get("wave_animation", True))
    set_wave_animation_enabled(wave_on)
    wave_cnt = cfg.get("settings", {}).get("wave_count", DEFAULT_WAVE_COUNT)
    if isinstance(wave_cnt, int) and wave_cnt in WAVE_COUNT_ORDER:
        set_wave_count(wave_cnt)
    rain_lvl = str(cfg.get("settings", {}).get("rain_intensity", DEFAULT_RAIN_INTENSITY))
    if rain_lvl in SHIPPO_RAIN_LEVELS:
        set_rain_intensity(rain_lvl)
    settings_map = cfg.get("settings", {})
    if isinstance(settings_map, dict):
        set_reflective_surface_enabled(bool(settings_map.get("reflective_surface", False)))
        set_extended_edge_fade_enabled(bool(settings_map.get("extended_edge_fade", False)))
        set_acrylic_material_enabled(bool(settings_map.get("acrylic_material", False)))
        raw_op = settings_map.get("acrylic_opacity", DEFAULT_ACRYLIC_OPACITY)
        if not isinstance(raw_op, bool) and isinstance(raw_op, int):
            set_acrylic_opacity(raw_op)
        raw_sp = str(settings_map.get("bento_spacing", DEFAULT_BENTO_SPACING)).strip().lower()
        if raw_sp in BENTO_SPACING_SPECS:
            set_bento_spacing(raw_sp)
        set_tensor_legend_enabled(bool(settings_map.get("tensor_legend_enabled", True)))
        raw_order = settings_map.get("tensor_bento_order")
        if isinstance(raw_order, list):
            set_tensor_bento_order(raw_order)
        raw_en = settings_map.get("tensor_bento_enabled")
        if isinstance(raw_en, dict):
            set_tensor_bento_enabled_map({str(k): bool(v) for k, v in raw_en.items() if isinstance(v, bool)})
    return theme, bg_spec


def list_look_styles() -> list[LookStyleSpec]:
    """Return all architectural Look / Frame Styles (`bento` default, `urushi`, `wagara`, `shoji`)."""
    return list(LOOK_STYLES.values())


def set_look_style(
    look_id: str,
    *,
    puppy_home: Path | None = None,
) -> LookStyleSpec:
    """Persist and immediately activate a Look / Frame Style (`bento`, `urushi`, `wagara`, `shoji`)."""
    lid = look_id.strip().lower()
    if lid not in LOOK_STYLES:
        valid = ", ".join(LOOK_STYLES.keys())
        raise ValueError(f"Unknown look style {look_id!r}. Available styles: {valid}")
    cfg = load_config(puppy_home)
    cfg["look_style"] = lid
    save_config(cfg, puppy_home)
    sync_appearance_from_config(cfg)
    return LOOK_STYLES[lid]


def list_all_themes(
    cfg: dict[str, Any] | None = None,
    puppy_home: Path | None = None,
) -> list[BentoTheme]:
    """Return the 5 protected built-in themes followed by all user custom themes."""
    active_cfg = cfg if cfg is not None else load_config(puppy_home)
    items: list[BentoTheme] = list(BUILTIN_THEMES.values())
    custom_map = active_cfg.get("custom_themes", {})
    if isinstance(custom_map, dict):
        for tid, raw_t in custom_map.items():
            if tid not in BUILTIN_THEMES and isinstance(raw_t, dict):
                items.append(build_custom_theme_from_dict(tid, raw_t))
    return items


def list_wagara_backgrounds() -> list[WagaraBackgroundSpec]:
    """Return all built-in Japanese Wagara background styles (`seigaiha` default first)."""
    return list(WAGARA_BACKGROUNDS.values())


def set_active_theme(
    theme_id: str,
    *,
    puppy_home: Path | None = None,
) -> BentoTheme:
    """Persist and immediately activate `theme_id` (built-in or custom)."""
    tid = theme_id.strip().lower()
    cfg = load_config(puppy_home)
    custom_map = cfg.get("custom_themes", {})
    if tid not in BUILTIN_THEMES and tid not in custom_map:
        valid = ", ".join([*BUILTIN_THEMES.keys(), *custom_map.keys()])
        raise ValueError(f"Unknown theme {theme_id!r}. Available themes: {valid}")
    cfg["theme"] = tid
    save_config(cfg, puppy_home)
    theme, _ = sync_appearance_from_config(cfg)
    return theme


def set_active_background_style(
    style_id: str,
    *,
    puppy_home: Path | None = None,
) -> WagaraBackgroundSpec:
    """Persist and immediately activate a Japanese Wagara background style."""
    sid = style_id.strip().lower()
    if sid not in WAGARA_BACKGROUNDS:
        valid = ", ".join(WAGARA_BACKGROUNDS.keys())
        raise ValueError(f"Unknown Wagara background {style_id!r}. Available styles: {valid}")
    cfg = load_config(puppy_home)
    cfg["background_style"] = sid
    save_config(cfg, puppy_home)
    _, bg_spec = sync_appearance_from_config(cfg)
    return bg_spec


def create_or_update_custom_theme(
    name: str,
    *,
    primary: str,
    cream: str = "#F4E3C1",
    secondary: str = "#FB923C",
    focus: str = "#22D3EE",
    action: str = "#60A5FA",
    canvas_grey: str = "#23232A",
    kanji: str = "自定",
    subtitle: str = "User Custom Tanukura Palette",
    lore: str = "Bespoke user-crafted truecolor palette with automatic 3-step Wagara fade.",
    theme_id: str | None = None,
    activate: bool = True,
    puppy_home: Path | None = None,
) -> BentoTheme:
    """Create or update a user-defined color theme. Built-in themes are immutable and protected."""
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("Theme name cannot be empty.")

    norm_primary = normalize_hex_color(primary)
    norm_cream = normalize_hex_color(cream)
    norm_secondary = normalize_hex_color(secondary)
    norm_focus = normalize_hex_color(focus)
    norm_action = normalize_hex_color(action)
    norm_canvas = normalize_hex_color(canvas_grey)

    cfg = load_config(puppy_home)
    custom_map = cfg.setdefault("custom_themes", {})

    if theme_id is not None:
        tid = theme_id.strip().lower()
        if tid in BUILTIN_THEMES:
            raise ValueError(f"Built-in Tanukura theme {tid!r} cannot be modified.")
    else:
        base_slug = re.sub(r"[^a-z0-9]+", "-", clean_name.lower()).strip("-") or "custom-theme"
        if base_slug in BUILTIN_THEMES:
            base_slug = f"custom-{base_slug}"
        tid = base_slug
        suffix = 2
        while tid in BUILTIN_THEMES:
            tid = f"{base_slug}-{suffix}"
            suffix += 1

    entry = {
        "id": tid,
        "name": clean_name,
        "kanji": (kanji.strip() or "自定")[:4],
        "subtitle": subtitle.strip() or "User Custom Tanukura Palette",
        "lore": lore.strip() or "Bespoke user-crafted truecolor palette with automatic 3-step Wagara fade.",
        "primary": norm_primary,
        "cream": norm_cream,
        "secondary": norm_secondary,
        "focus": norm_focus,
        "action": norm_action,
        "canvas_grey": norm_canvas,
    }
    custom_map[tid] = entry
    if activate:
        cfg["theme"] = tid
    save_config(cfg, puppy_home)
    sync_appearance_from_config(cfg)
    return build_custom_theme_from_dict(tid, entry)


def delete_custom_theme(
    theme_id: str,
    *,
    puppy_home: Path | None = None,
) -> dict[str, Any]:
    """Delete a user custom theme. Raises `ValueError` if `theme_id` is one of the 5 built-in themes."""
    tid = theme_id.strip().lower()
    if tid in BUILTIN_THEMES:
        raise ValueError(f"Built-in Tanukura theme '{BUILTIN_THEMES[tid].name}' cannot be deleted.")

    cfg = load_config(puppy_home)
    custom_map = cfg.get("custom_themes", {})
    if tid not in custom_map:
        raise ValueError(f"Custom theme {theme_id!r} not found.")

    removed = custom_map.pop(tid)
    if cfg.get("theme") == tid:
        cfg["theme"] = DEFAULT_THEME_ID
    save_config(cfg, puppy_home)
    sync_appearance_from_config(cfg)
    return removed


def update_suite_setting(
    key: str,
    value: Any,
    *,
    puppy_home: Path | None = None,
) -> dict[str, Any]:
    """Update a persistent Tanukura suite setting in `config.json`."""
    cfg = load_config(puppy_home)
    if key == "sync_uc_tools":
        cfg["sync_uc_tools"] = bool(value)
        if cfg["sync_uc_tools"]:
            sync_uc_enabled_flags(cfg, puppy_home)
    else:
        cfg.setdefault("settings", dict(DEFAULT_SETTINGS))[key] = value
        if key == "wave_animation":
            set_wave_animation_enabled(bool(value))
        elif key == "wave_count" and isinstance(value, int) and value in WAVE_COUNT_ORDER:
            set_wave_count(value)
        elif key == "rain_intensity" and str(value) in SHIPPO_RAIN_LEVELS:
            set_rain_intensity(str(value))
    save_config(cfg, puppy_home)
    return cfg


def _rewrite_uc_enabled_flag(file_path: Path, enabled: bool) -> bool:
    if not file_path.exists():
        return False
    content = file_path.read_text(encoding="utf-8")
    pattern = r'(["\']enabled["\']\s*:\s*)(True|False)'
    new_content, count = re.subn(pattern, lambda m: f"{m.group(1)}{enabled}", content, count=1)
    if count == 0:
        return False
    if new_content != content:
        atomic_write_text(file_path, new_content)
    return True


def _uc_bento_dirs(puppy_home: Path | None = None) -> list[Path]:
    home = get_puppy_home(puppy_home)
    return [
        home / "plugins" / "universal_constructor" / "bento",
        home / "tools" / "bento",
    ]


def sync_uc_enabled_flags(cfg: dict[str, Any], puppy_home: Path | None = None) -> list[str]:
    """Update `TOOL_META['enabled']` across UC `bento/*.py` files to match `cfg` (0.0.x only)."""
    uc_dirs = _uc_bento_dirs(puppy_home)
    if is_code_puppy_v1(puppy_home, inspect_existing=True) and not any(d.exists() for d in uc_dirs):
        return []

    updated: list[str] = []
    enabled_map = cfg.get("enabled_cartridges", {})
    for spec in CARTRIDGES:
        is_on = bool(enabled_map.get(spec.id, spec.default_enabled))
        for bento_dir in uc_dirs:
            for uc_file in spec.uc_files:
                target = bento_dir / uc_file
                if _rewrite_uc_enabled_flag(target, is_on):
                    updated.append(str(target))

    if puppy_home is None and not is_code_puppy_v1(puppy_home, inspect_existing=True):
        try:
            from code_puppy.universal_constructor_provider import (
                get_universal_constructor_provider,
            )

            provider = get_universal_constructor_provider()
            if provider is not None:
                provider.reload()
        except Exception:
            pass
    return updated


def reload_active_puppy_agent() -> bool:
    """Reload active Pax plugin hosts (1.0) or legacy Code Puppy agent (0.0.x)."""
    try:
        from tanukura_bento.code_puppy.pax_plugin import reload_active_pax_hosts

        if reload_active_pax_hosts():
            return True
    except Exception:
        pass
    try:
        from code_puppy.agents.agent_manager import get_current_agent

        agent = get_current_agent()
        if agent is not None and hasattr(agent, "reload_code_generation_agent"):
            agent.reload_code_generation_agent()
            return True
    except Exception:
        pass
    return False


def set_cartridge_enabled(
    cartridge_id: str,
    enabled: bool,
    *,
    puppy_home: Path | None = None,
    reload_agent: bool = True,
) -> dict[str, Any]:
    """Enable or disable one cartridge (or `'all'`), persist config, and sync UC wrappers."""
    cfg = load_config(puppy_home)
    if cartridge_id.strip().lower() == "all":
        for spec in CARTRIDGES:
            cfg["enabled_cartridges"][spec.id] = enabled
        targets = [c.id for c in CARTRIDGES]
    else:
        resolved = resolve_cartridge_id(cartridge_id)
        if resolved is None:
            raise ValueError(f"Unknown Tanukura cartridge: {cartridge_id!r}")
        cfg["enabled_cartridges"][resolved] = enabled
        targets = [resolved]

    save_config(cfg, puppy_home)
    if cfg.get("sync_uc_tools", True):
        sync_uc_enabled_flags(cfg, puppy_home)
    if reload_agent and puppy_home is None:
        reload_active_puppy_agent()
    return {"updated": targets, "enabled": enabled, "config": cfg}


def apply_loadout_preset(
    preset_name: str,
    *,
    puppy_home: Path | None = None,
    reload_agent: bool = True,
) -> dict[str, Any]:
    """Apply a built-in or user-defined cartridge preset by ID or name."""
    cfg = load_config(puppy_home)
    ordered = list_ordered_presets(cfg, puppy_home)
    q = preset_name.strip().lower()
    matched = next(
        (p for p in ordered if p["id"].lower() == q or p["name"].lower() == q),
        None,
    )
    if matched is None:
        avail = ", ".join(p["id"] for p in ordered)
        raise ValueError(f"Unknown preset {preset_name!r}. Choose from: {avail}")

    enabled_set = set(matched["cartridges"])
    for spec in CARTRIDGES:
        cfg["enabled_cartridges"][spec.id] = spec.id in enabled_set
    save_config(cfg, puppy_home)
    if cfg.get("sync_uc_tools", True):
        sync_uc_enabled_flags(cfg, puppy_home)
    if reload_agent and puppy_home is None:
        reload_active_puppy_agent()
    return {
        "preset": matched["id"],
        "label": f"{matched['name']} — {matched['description']}",
        "enabled_ids": list(matched["cartridges"]),
        "config": cfg,
    }


def toggle_cartridge(
    cartridge_id: str,
    *,
    puppy_home: Path | None = None,
    reload_agent: bool = True,
) -> bool:
    """Flip a cartridge's enabled boolean and return the new state."""
    resolved = resolve_cartridge_id(cartridge_id)
    if resolved is None:
        raise ValueError(f"Unknown Tanukura cartridge: {cartridge_id!r}")
    cfg = load_config(puppy_home)
    current = bool(cfg["enabled_cartridges"].get(resolved, False))
    new_state = not current
    set_cartridge_enabled(resolved, new_state, puppy_home=puppy_home, reload_agent=reload_agent)
    return new_state


def load_cartridge_plugin_module(spec: CartridgeSpec, *, tools_root: Path | None = None) -> Any:
    """Import and return a cartridge's `code_puppy_plugin` module."""
    ensure_monorepo_paths(tools_root)
    return importlib.import_module(spec.module)


def sync_all_cartridges_to_uc(
    puppy_home: Path | None = None,
    *,
    tools_root: Path | None = None,
) -> dict[str, Any]:
    """Install/refresh all 8 cartridges' `bento/*.py` UC tools and apply `enabled` states."""
    ensure_monorepo_paths(tools_root)
    home = get_puppy_home(puppy_home)
    tools_bento = home / "tools" / "bento"
    uc_bento = home / "plugins" / "universal_constructor" / "bento"
    tools_bento.mkdir(parents=True, exist_ok=True)
    uc_bento.mkdir(parents=True, exist_ok=True)

    installed_files: list[str] = []
    errors: dict[str, str] = {}
    for spec in CARTRIDGES:
        try:
            mod = load_cartridge_plugin_module(spec, tools_root=tools_root)
            installer = getattr(mod, "install_into_code_puppy", None)
            if callable(installer):
                installer(target_dir=tools_bento)
                for uc_name in spec.uc_files:
                    src_file = tools_bento / uc_name
                    if src_file.exists():
                        dst_file = uc_bento / uc_name
                        atomic_write_text(dst_file, src_file.read_text(encoding="utf-8"))
                        installed_files.append(str(dst_file))
        except Exception as exc:
            errors[spec.id] = str(exc)

    cfg = load_config(puppy_home)
    sync_uc_enabled_flags(cfg, puppy_home)
    return {
        "installed_count": len(installed_files),
        "installed_files": installed_files,
        "errors": errors,
    }


_MODULE_META_CACHE: dict[str, tuple[tuple[str, ...], int, str | None]] = {}


def _cartridge_tool_and_prompt_meta(spec: CartridgeSpec) -> tuple[tuple[str, ...], int, str | None]:
    if spec.id in _MODULE_META_CACHE:
        return _MODULE_META_CACHE[spec.id]
    try:
        mod = load_cartridge_plugin_module(spec)
        tool_names = tuple(getattr(mod, "TOOL_NAMES", ()))
        prompt_text = str(getattr(mod, "AGENT_SYSTEM_PROMPT", ""))
        if not tool_names:
            res: tuple[tuple[str, ...], int, str | None] = ((), 0, "Cartridge exported 0 tools")
        else:
            est_tokens = max(1, (len(prompt_text) // 4) + (len(tool_names) * 135))
            res = (tool_names, est_tokens, None)
    except Exception as exc:
        res = ((), 0, str(exc))
    _MODULE_META_CACHE[spec.id] = res
    return res


def _check_uc_file_health(uc_path: Path, expected_enabled: bool) -> list[str]:
    if not uc_path.exists():
        return [f"Missing UC wrapper: {uc_path.name}"]
    issues: list[str] = []
    try:
        content = uc_path.read_text(encoding="utf-8")
        m = re.search(r'["\']enabled["\']\s*:\s*(True|False)', content)
        if m is not None and (m.group(1) == "True") != expected_enabled:
            issues.append(f"UC {uc_path.name} enabled={m.group(1)} (out of sync)")
    except Exception as exc:
        issues.append(f"Unreadable UC {uc_path.name}: {exc}")
    return issues


@overload
def get_cartridge_stats(
    spec: CartridgeSpec,
    cfg: dict[str, Any] | None = None,
    puppy_home: Path | None = None,
) -> dict[str, Any]: ...


@overload
def get_cartridge_stats(
    spec: None = None,
    cfg: dict[str, Any] | None = None,
    puppy_home: Path | None = None,
) -> list[dict[str, Any]]: ...


def get_cartridge_stats(
    spec: CartridgeSpec | None = None,
    cfg: dict[str, Any] | None = None,
    puppy_home: Path | None = None,
) -> dict[str, Any] | list[dict[str, Any]]:
    """Compute live cartridge status, deterministic health (`ok|warning|error|off`), and token weight."""
    active_cfg = cfg if cfg is not None else load_config(puppy_home)
    if spec is None:
        return [get_cartridge_stats(s, active_cfg, puppy_home) for s in CARTRIDGES]

    enabled = bool(active_cfg.get("enabled_cartridges", {}).get(spec.id, spec.default_enabled))
    tool_names, est_tokens, load_error = _cartridge_tool_and_prompt_meta(spec)

    home = get_puppy_home(puppy_home)
    uc_dir = home / "plugins" / "universal_constructor" / "bento"
    uc_present = all((uc_dir / f).exists() for f in spec.uc_files)
    is_v1 = is_code_puppy_v1(puppy_home, inspect_existing=True)

    issues: list[str] = []
    if not enabled:
        health = "off"
    elif load_error is not None:
        health = "error"
        issues.append(load_error)
    else:
        # Universal Constructor wrappers belong to Code Puppy 0.0.x only; do not warn on 1.0 (Pax).
        if not is_v1 and active_cfg.get("sync_uc_tools", True):
            for f in spec.uc_files:
                issues.extend(_check_uc_file_health(uc_dir / f, expected_enabled=True))
        health = "warning" if issues else "ok"

    return {
        "id": spec.id,
        "name": spec.name,
        "cli_alias": spec.cli_alias,
        "enabled": enabled,
        "health": health,
        "issues": issues,
        "warnings": list(issues),
        "slash_commands": spec.slash_commands,
        "uc_files": spec.uc_files,
        "uc_synced": uc_present,
        "tool_names": tool_names,
        "tool_count": len(tool_names),
        "est_tokens": est_tokens,
        "domain": spec.domain,
        "standards_summary": spec.standards_summary,
        "visual_feedback": spec.visual_feedback,
    }


def get_suite_token_summary(
    cfg: dict[str, Any] | None = None,
    puppy_home: Path | None = None,
) -> dict[str, Any]:
    """Aggregate active vs. total cartridges, tools, estimated tokens, and ceiling budget status."""
    active_cfg = cfg if cfg is not None else load_config(puppy_home)
    active_cartridges = 0
    active_tools = 0
    total_tools = 0
    active_tokens = 0
    total_tokens = 0

    for spec in CARTRIDGES:
        st = get_cartridge_stats(spec, active_cfg, puppy_home)
        total_tools += st["tool_count"]
        total_tokens += st["est_tokens"]
        if st["enabled"]:
            active_cartridges += 1
            active_tools += st["tool_count"]
            active_tokens += st["est_tokens"]

    ceiling = int(active_cfg.get("settings", {}).get("token_budget_ceiling", 4000) or 0)
    over_ceiling = ceiling > 0 and active_tokens > ceiling

    return {
        "active_cartridges": active_cartridges,
        "total_cartridges": len(CARTRIDGES),
        "active_tools": active_tools,
        "total_tools": total_tools,
        "active_tokens": active_tokens,
        "total_tokens": total_tokens,
        "saved_tokens": max(0, total_tokens - active_tokens),
        "token_ceiling": ceiling,
        "over_ceiling": over_ceiling,
    }


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _probe_single_bento(svc: BentoServiceSpec, timeout_sec: float) -> dict[str, Any]:
    base_url = f"http://127.0.0.1:{svc.port}"
    manifest_url = f"{base_url}/api/bento/manifest"
    t0 = time.perf_counter()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(min(0.06, timeout_sec))
            if sock.connect_ex(("127.0.0.1", svc.port)) != 0:
                raise ConnectionRefusedError(svc.port)
        req = urllib.request.Request(manifest_url, headers={"Accept": "application/json"})
        with _NO_PROXY_OPENER.open(req, timeout=timeout_sec) as resp:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
            return {
                "app_id": svc.app_id,
                "name": payload.get("name", svc.name),
                "port": svc.port,
                "url": base_url,
                "online": True,
                "latency_ms": latency_ms,
                "version": payload.get("version", "0.1.0"),
                "role": svc.role,
            }
    except urllib.error.HTTPError as http_err:
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "app_id": svc.app_id,
            "name": svc.name,
            "port": svc.port,
            "url": base_url,
            "online": http_err.code < 500,
            "latency_ms": latency_ms,
            "version": "—",
            "role": svc.role,
        }
    except Exception:
        return {
            "app_id": svc.app_id,
            "name": svc.name,
            "port": svc.port,
            "url": base_url,
            "online": False,
            "latency_ms": 0.0,
            "version": "—",
            "role": svc.role,
        }


def probe_bento_services(timeout_sec: float = 0.18, *, puppy_home: Path | None = None) -> list[dict[str, Any]]:
    """Concurrently probe all 5 reserved Tanukura Bento localhost ports."""
    cfg = load_config(puppy_home)
    hub_port = int(cfg.get("settings", {}).get("bento_hub_port", 8760) or 8760)
    services = [
        BentoServiceSpec(s.app_id, s.name, hub_port if s.app_id == "bento-hub" else s.port, s.role)
        for s in BENTO_SERVICES
    ]
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(services)) as pool:
        futures = [pool.submit(_probe_single_bento, svc, timeout_sec) for svc in services]
        return [f.result() for f in futures]


def read_recent_bento_events(limit: int = 10) -> list[dict[str, Any]]:
    """Read recent cross-app events from Bento's SQLite WAL `events.db`."""
    if limit <= 0:
        return []
    db_path = get_bento_home() / "events.db"
    if not db_path.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=0.5)
        try:
            cur = conn.execute(
                "SELECT topic, source_app, timestamp, payload FROM bento_events ORDER BY seq DESC LIMIT ?",
                (int(limit),),
            )
            rows = cur.fetchall()
        finally:
            conn.close()
        events: list[dict[str, Any]] = []
        for topic, source_app, timestamp, raw_payload in reversed(rows):
            try:
                parsed = json.loads(raw_payload) if raw_payload else {}
                if isinstance(parsed, dict) and "payload" in parsed and isinstance(parsed["payload"], dict):
                    payload: dict[str, Any] = parsed["payload"]
                elif isinstance(parsed, dict):
                    payload = parsed
                else:
                    payload = {"raw": str(raw_payload)}
            except Exception:
                payload = {"raw": str(raw_payload)}
            events.append(
                {
                    "topic": str(topic),
                    "source_app": str(source_app),
                    "timestamp": str(timestamp),
                    "payload": payload,
                }
            )
        return events
    except Exception:
        return []


_SPAWNED_HUB_PROCS: list[subprocess.Popen[Any]] = []


def stop_spawned_hubs() -> None:
    """Gracefully terminate any Bento Hub subprocesses spawned during this session."""
    procs = list(_SPAWNED_HUB_PROCS)
    _SPAWNED_HUB_PROCS.clear()
    for proc in procs:
        try:
            if proc.poll() is not None:
                continue
            proc.terminate()
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.kill()
        except Exception:  # noqa: BLE001 - best-effort cleanup on exit
            pass


def launch_or_open_bento_hub(
    *,
    open_browser: bool | None = None,
    port: int | None = None,
    puppy_home: Path | None = None,
) -> dict[str, Any]:
    """Ensure the Tanukura Bento Hub web GUI is running and optionally open it in a browser."""
    cfg = load_config(puppy_home)
    settings = cfg.get("settings", {})
    effective_port = int(port if port is not None else settings.get("bento_hub_port", 8760))
    should_open = bool(settings.get("bento_auto_open_browser", True) if open_browser is None else open_browser)

    hub_spec = BentoServiceSpec("bento-hub", "Tanukura Bento Hub", effective_port, "Control plane webapp")
    status = _probe_single_bento(hub_spec, timeout_sec=0.25)
    url = f"http://127.0.0.1:{effective_port}"
    started_background = False

    if not status["online"]:
        bento_root = get_bento_suite_root()
        if not bento_root.exists():
            return {
                "ok": False,
                "online": False,
                "url": url,
                "message": f"Bento Hub is offline and workspace was not found at {bento_root}",
            }
        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
                subprocess, "DETACHED_PROCESS", 0
            )
        try:
            proc = subprocess.Popen(
                ["uv", "run", "--project", str(bento_root), "bento", "hub", "--port", str(effective_port), "--no-browser"],
                cwd=str(bento_root),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                creationflags=creationflags,
            )
            _SPAWNED_HUB_PROCS.append(proc)
            started_background = True
            for _ in range(12):
                time.sleep(0.25)
                status = _probe_single_bento(hub_spec, timeout_sec=0.25)
                if status["online"]:
                    break
        except Exception as exc:
            return {
                "ok": False,
                "online": False,
                "url": url,
                "message": f"Failed to launch Bento Hub via uv: {exc}",
            }

    if should_open:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    return {
        "ok": True,
        "online": bool(status["online"]),
        "started_background": started_background,
        "url": url,
        "message": (
            f"Started Tanukura Bento Hub in background and opened {url}"
            if started_background and should_open
            else f"Opened Tanukura Bento Hub at {url}"
            if should_open
            else f"Tanukura Bento Hub ready at {url}"
        ),
    }
