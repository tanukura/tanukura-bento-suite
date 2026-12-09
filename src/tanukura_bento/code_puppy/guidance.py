"""Canonical Tanukura Architecture & Cartridge Guidance for agents, Code Puppy, and MCP callers.

Solves the semantic collision between the two distinct concepts in Tanukura:

1. **TTS Console Cartridges** ("carts" / ROM cartridges seated in the `[TTS]` Console Deck + `ROM GENIE`):
   Live compute & application workload recipes (`.cart.toml` in `<state>/tanukura/cartridges/`) such as
   `COMFYUI`, `EASEL-COMFYUI`, `FORMA-FORGE`, `SAMURAI-KATANA`, `DSF-V4.1-1017 x2 (GB10)`, plus any
   custom cartridges blasted in `[EMULATOR]`. Each cart defines compute host placement (`spire-gpu`
   5060 Ti, `spark-a`, `spark-b`, `spark-tp2`), power state (`online` / `seated_off` / `empty`),
   local API endpoints, and an active **ROM Genie Cheat Code** (`XXXX-XXXX` workflow/template + model manifest).

2. **Bento Tool Packs** (the 9 token-budgeted MCP / Pax studio toolsets in `config.json`):
   `chroma-canon`, `layout-lens`, `sonic-synthesis`, `schema-smith`, `folio-forge`, `mesh-marshal`,
   `cipher-crest`, `vm-vanguard`, and `axiom-arbiter`, toggled via `tanukura_bento_loadout` presets
   (`visual`, `minimal`, `full`).

This module provides:
- `get_tts_console_snapshot()` — unified live readout of the seated TTS Console Cartridge, active
  ROM Genie Cheat Code, live local worker probe (e.g. ComfyUI `:8188`/`:8189`), and full TTS cart roster.
- `build_tanukura_agent_guidance()` — concise, always-on dynamic system prompt block injected by
  `TanukuraGuidanceCapability` so Code Puppy never confuses TTS Console Cartridges with Bento Tool Packs.
- `explain_cartridge_taxonomy()` — structured JSON ontology returned by `tanukura_bento_loadout(action="guidance")`.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from tanukura_bento.code_puppy.cartridge_runtime import (
    active_cheat_manifest_path,
    read_tts_deck_state,
    shared_cartridge_library,
)
from tanukura_bento.code_puppy.catalog import CARTRIDGES, load_config

__all__ = [
    "CARTRIDGE_TAXONOMY_SUMMARY",
    "build_tanukura_agent_guidance",
    "explain_cartridge_taxonomy",
    "get_tts_console_snapshot",
    "is_tts_console_cartridge_query",
]

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

CARTRIDGE_TAXONOMY_SUMMARY = (
    "Tanukura has TWO distinct cartridge layers — NEVER confuse them:\n"
    "1. TTS Console Cartridges (what the user means by 'cart' / 'cartridge' / 'loaded cart' / 'ROM' / "
    "'ROM Genie' / 'Cheat Code' / 'ComfyUI cart' / 'Unsloth cart' / 'Forma cart' / 'Samurai cart'): live compute & engine "
    "ROM recipes (.cart.toml) seated into the [TTS] Console Deck, enhanced by a permanently seated ROM Genie "
    "(Cheat Codes like `1991-001E Anima: Anime Text to Image` or `1991-A100 Multi-Persona Character Actor`), with power state (ONLINE/OFFLINE), host "
    "placement (spire-gpu 5060 Ti, spark-a, spark-b, spark-tp2), model manifests, and live local APIs.\n"
    "2. Bento Tool Packs (the 9 static MCP/Pax studio toolsets in `enabled_cartridges`): chroma-canon, "
    "layout-lens, sonic-synthesis, schema-smith, folio-forge, mesh-marshal, cipher-crest, vm-vanguard, "
    "axiom-arbiter — toggled via presets (`visual`, `minimal`, `full`) purely to budget LLM tool tokens."
)


def _live_inprocess_deck_state() -> dict[str, Any]:
    """Read the live in-process `ConsoleDeckState` when running inside the Code Puppy Bento TUI."""
    try:
        from tanukura_bento.code_puppy.bento_editor import _STATE

        frame = _STATE.get("frame")
        tts = getattr(frame, "tts", None) if frame is not None else None
        deck = getattr(tts, "deck", None) if tts is not None else None
        if deck is not None and hasattr(deck, "deck_state_dict"):
            snap = deck.deck_state_dict()
            if isinstance(snap, dict):
                snap["source"] = "live_inprocess_deck"
                return snap
    except Exception:  # noqa: BLE001
        pass
    return {}


def _read_active_cheat_manifest() -> dict[str, Any]:
    path = active_cheat_manifest_path()
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _quick_probe_http(url: str, *, timeout: float = 0.4) -> bool:
    try:
        req = urllib.request.Request(url, method="GET")
        with _OPENER.open(req, timeout=timeout) as resp:
            return 200 <= int(getattr(resp, "status", 200) or 200) < 500
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _probe_comfyui_ports(timeout: float = 0.4) -> dict[str, Any]:
    worker_url = "http://127.0.0.1:8189"
    gui_url = "http://127.0.0.1:8188"
    worker_up = _quick_probe_http(f"{worker_url}/system_stats", timeout=timeout)
    gui_up = _quick_probe_http(f"{gui_url}/system_stats", timeout=timeout)
    active_endpoint = worker_url if worker_up else (gui_url if gui_up else worker_url)
    return {
        "online": bool(worker_up or gui_up),
        "worker_8189_online": worker_up,
        "gui_8188_online": gui_up,
        "active_endpoint": active_endpoint,
    }


def _summarize_cartridge_spec(spec: Any, *, seated_cart_id: str = "") -> dict[str, Any]:
    cheat = getattr(spec, "active_cheat", None)
    iface = getattr(cheat, "agent_interface", None) if cheat is not None else None
    roles = [
        {
            "role": getattr(r, "role", ""),
            "model": getattr(r, "model", ""),
            "target": getattr(r, "target", ""),
            "engine": getattr(r, "engine", ""),
            "endpoint": getattr(r, "endpoint", ""),
        }
        for r in (getattr(spec, "roles", ()) or ())
    ]
    return {
        "cart_id": str(getattr(spec, "cart_id", "")),
        "name": str(getattr(spec, "name", "")),
        "workflow": str(getattr(spec, "workflow", "")),
        "application": str(getattr(spec, "application", "")),
        "description": str(getattr(spec, "description", "")),
        "seated": bool(seated_cart_id and str(getattr(spec, "cart_id", "")).lower() == seated_cart_id.lower()),
        "cheat_count": len(getattr(spec, "cheat_codes", ()) or ()),
        "active_cheat_code": str(getattr(cheat, "code", "") or getattr(spec, "active_cheat_code", "")),
        "active_cheat_name": str(getattr(cheat, "name", "")),
        "active_template_id": str(getattr(cheat, "template_id", "")),
        "api_base": str(getattr(iface, "api_base", "") if iface is not None else ""),
        "roles": roles,
    }


def get_tts_console_snapshot(*, probe_live: bool = True, probe_timeout: float = 0.4) -> dict[str, Any]:
    """Return the unified live state of the **Tanukura Tensor System (`TTS`) Console Deck** & all TTS carts.

    Combines:
    1. Live in-process `ConsoleDeckState` (if inside Code Puppy Bento TUI),
    2. Persisted `tts_deck_state.json` (shared across processes / MCP servers),
    3. Persisted `active_cheat_code.json` (active ROM Genie Cheat Code & model audit),
    4. All installed `.cart.toml` TTS Console Cartridges from `shared_cartridge_library()`,
    5. Fast local probe of ComfyUI `:8189` / `:8188` when `probe_live=True`.
    """
    live = _live_inprocess_deck_state()
    persisted = read_tts_deck_state() if not live else {}
    deck = live or persisted
    manifest = _read_active_cheat_manifest()

    comfy_probe = _probe_comfyui_ports(timeout=probe_timeout) if probe_live else None

    seated_id = str(deck.get("cart_id") or "").strip() if deck.get("seated") else ""
    power_state = str(deck.get("power_state") or "empty").strip()
    source = str(deck.get("source") or ("tts_deck_state.json" if persisted else "active_cheat_code.json"))

    # If deck state hasn't been written yet (e.g. fresh session before touching TTS tab),
    # surface the last staged ROM Genie manifest cart as `staged` (or `online` if ComfyUI is responding!).
    manifest_cart_id = str(manifest.get("cart_id") or "").strip()
    manifest_cheat = manifest.get("cheat_code") if isinstance(manifest.get("cheat_code"), dict) else {}
    effective_cart_id = seated_id or manifest_cart_id
    if not seated_id and manifest_cart_id:
        if comfy_probe and comfy_probe.get("online") and str(manifest.get("application") or "").lower() == "comfyui":
            power_state = "online"
        else:
            power_state = "staged"

    lib_carts: list[dict[str, Any]] = []
    try:
        lib = shared_cartridge_library()
        for spec in lib.list():
            lib_carts.append(_summarize_cartridge_spec(spec, seated_cart_id=effective_cart_id))
    except Exception:  # noqa: BLE001
        pass

    active_spec = next(
        (c for c in lib_carts if c["cart_id"].lower() == effective_cart_id.lower()),
        None,
    ) if effective_cart_id else None

    active_cheat_code = str(
        deck.get("active_cheat_code")
        or manifest_cheat.get("code")
        or (active_spec.get("active_cheat_code") if active_spec else "")
    )
    active_cheat_name = str(
        deck.get("active_cheat_name")
        or manifest_cheat.get("name")
        or (active_spec.get("active_cheat_name") if active_spec else "")
    )
    active_template_id = str(
        deck.get("active_template_id")
        or manifest_cheat.get("template_id")
        or (active_spec.get("active_template_id") if active_spec else "")
    )
    api_base = str(
        deck.get("api_base")
        or (manifest_cheat.get("agent_interface") or {}).get("api_base")
        or (active_spec.get("api_base") if active_spec else "")
    )

    if (
        comfy_probe
        and comfy_probe.get("online")
        and (
            (active_spec and active_spec.get("application") == "comfyui")
            or str(deck.get("application") or manifest.get("application") or "").lower() == "comfyui"
        )
    ):
        power_state = "online"
        api_base = str(comfy_probe.get("active_endpoint") or api_base)

    seated_summary: dict[str, Any] | None = None
    if effective_cart_id:
        seated_summary = {
            "cart_id": effective_cart_id,
            "cart_name": str(
                deck.get("cart_name")
                or manifest.get("cart_name")
                or (active_spec.get("name") if active_spec else effective_cart_id.upper())
            ),
            "workflow": str(deck.get("workflow") or manifest.get("workflow") or (active_spec.get("workflow") if active_spec else "")),
            "application": str(deck.get("application") or manifest.get("application") or (active_spec.get("application") if active_spec else "")),
            "seated_in_deck": bool(deck.get("seated")),
            "power_state": power_state,
            "status_line": str(deck.get("status_line") or ""),
            "active_cheat_code": active_cheat_code,
            "active_cheat_name": active_cheat_name,
            "active_template_id": active_template_id,
            "api_base": api_base,
            "models_present": manifest.get("models_present"),
            "models_total": manifest.get("models_total"),
            "missing_models": list(manifest.get("missing_models") or []),
            "warnings": list(deck.get("host_warnings") or manifest.get("warnings") or []),
        }

    return {
        "ok": True,
        "schema": "tanukura.tts_console/v1",
        "source": source,
        "seated_cartridge": seated_summary,
        "comfyui_live": comfy_probe,
        "installed_tts_cartridges": lib_carts,
        "installed_count": len(lib_carts),
        "agent_notes": (
            "These are TTS Console Cartridges (compute/engine ROM recipes seated in the [TTS] tab & enhanced by "
            "ROM Genie Cheat Codes). They are SEPARATE from the 9 Bento MCP Tool Packs in `enabled_cartridges`."
        ),
    }


def is_tts_console_cartridge_query(name: str) -> dict[str, Any] | None:
    """If `name` matches an installed TTS Console Cartridge (or alias like `comfyui`), return its summary."""
    needle = str(name or "").strip().lower()
    if not needle:
        return None
    try:
        lib = shared_cartridge_library()
        for spec in lib.list():
            aliases = {
                spec.cart_id.lower(),
                spec.name.lower(),
                spec.application.lower(),
                spec.cart_id.lower().replace("-", "_"),
            }
            if needle in aliases or needle in spec.cart_id.lower() or needle in spec.name.lower():
                return _summarize_cartridge_spec(spec)
    except Exception:  # noqa: BLE001
        pass
    if needle in ("comfy", "comfyui", "easel", "unsloth", "unsloth-forge", "forma", "samurai", "katana", "dsf", "tts"):
        return {"cart_id": needle, "name": needle.upper(), "application": needle}
    return None


def explain_cartridge_taxonomy(*, puppy_home: Path | None = None, probe_live: bool = True) -> dict[str, Any]:
    """Return the complete structured Tanukura Cartridge Architecture guide for agents & MCP callers."""
    cfg = load_config(puppy_home)
    enabled_map = cfg.get("enabled_cartridges", {})
    bento_packs = [
        {
            "id": c.id,
            "name": c.name,
            "domain": c.domain,
            "enabled": bool(enabled_map.get(c.id, c.default_enabled)),
        }
        for c in CARTRIDGES
    ]
    tts = get_tts_console_snapshot(probe_live=probe_live)
    return {
        "ok": True,
        "schema": "tanukura.guidance/v1",
        "summary": CARTRIDGE_TAXONOMY_SUMMARY,
        "terminology_rules": [
            "When the user says 'cart', 'cartridge', 'loaded cart', 'ROM', 'ROM Genie', 'Cheat Code', 'ComfyUI', 'Unsloth', 'Forma', 'Samurai', or 'Spark cart', check `tts_console` FIRST — NEVER say a TTS cart does not exist just because it is not one of the 9 Bento Tool Packs.",
            "TTS Console Cartridges live in `[TTS]` / `[ROM GENIE]` / `[EMULATOR]` as `.cart.toml` compute recipes and are inspected via `tanukura_bento_loadout(action='tts_status')`, `action='comfyui_status'`, or `action='unsloth_status'`.",
            "Bento Tool Packs (`chroma-canon`, `layout-lens`, `sonic-synthesis`, `schema-smith`, `folio-forge`, `mesh-marshal`, `cipher-crest`, `vm-vanguard`, `axiom-arbiter`) are MCP/Pax studio toolsets toggled via `tanukura_bento_loadout(action='apply_preset'|'enable'|'disable')`.",
            "To generate images/media or run workflows on the ComfyUI TTS Cartridge, load the `comfyui-studio` capability or use `/t comfy ...`. Generated outputs auto-open in the TUI Output Viewer.",
            "To fine-tune small models (QLoRA/GRPO), manage portable `canon.toml` world/character manifests, synthesize Canon-filtered datasets, or evaluate student models on the `UNSLOTH-FORGE` TTS Cartridge, load the `unsloth-studio` capability or use `/t unsloth ...`.",
        ],
        "tts_console": tts,
        "bento_tool_packs": bento_packs,
    }


def _format_bento_pack_catalog_lines(enabled_map: dict[str, Any]) -> list[str]:
    """Render a compact, always-on directory of all 9 Bento Tool Packs with triggers & load instructions."""
    manifest_by_id: dict[str, Any] = {}
    try:
        from tanukura_bento.code_puppy.tool_manifest import TOOL_ENTRIES

        manifest_by_id = {entry.id: entry for entry in TOOL_ENTRIES}
    except Exception:  # noqa: BLE001
        manifest_by_id = {}

    lines: list[str] = []
    for spec in CARTRIDGES:
        is_enabled = bool(enabled_map.get(spec.id, spec.default_enabled))
        entry = manifest_by_id.get(spec.id)
        when_to_use = str(getattr(entry, "when_to_use", "") or spec.domain).strip()
        standards = str(getattr(spec, "standards_summary", "") or "").strip()
        status_tag = (
            f"[READY -> `load_capability(id='{spec.id}')`]"
            if is_enabled
            else f"[OFF -> `tanukura_bento_loadout(action='enable', target='{spec.id}')`]"
        )
        std_part = f" ({standards})" if standards else ""
        lines.append(f"- `{spec.id}` {status_tag}: {when_to_use}{std_part}")
    return lines


def build_tanukura_agent_guidance(*, puppy_home: Path | None = None, probe_live: bool = True) -> str:
    """Render a compact, always-on dynamic system prompt block for Code Puppy (`TanukuraGuidanceCapability`)."""
    tts = get_tts_console_snapshot(probe_live=probe_live, probe_timeout=0.35)
    cfg = load_config(puppy_home)
    enabled_map = cfg.get("enabled_cartridges", {})
    enabled_packs = [c.id for c in CARTRIDGES if enabled_map.get(c.id, c.default_enabled)]
    pack_catalog_block = "\n".join(_format_bento_pack_catalog_lines(enabled_map))

    seated = tts.get("seated_cartridge")
    comfy = tts.get("comfyui_live") or {}
    installed_names = [
        f"{c['cart_id']} ({c['active_cheat_code']})" if c.get("active_cheat_code") else c["cart_id"]
        for c in (tts.get("installed_tts_cartridges") or [])
    ]

    if isinstance(seated, dict):
        cheat_part = (
            f" · ROM Genie Cheat `{seated['active_cheat_code']}` ({seated['active_cheat_name']})"
            if seated.get("active_cheat_code")
            else ""
        )
        api_part = f" · API `{seated['api_base']}`" if seated.get("api_base") else ""
        models_part = ""
        if seated.get("models_total"):
            models_part = f" · models {seated.get('models_present', 0)}/{seated['models_total']}"
            if seated.get("missing_models"):
                models_part += f" (missing: {', '.join(seated['missing_models'])})"
        seated_line = (
            f"- **Active TTS Cartridge:** `{seated['cart_id']}` ({seated['cart_name']}) "
            f"[{str(seated.get('power_state') or 'unknown').upper()}]{cheat_part}{api_part}{models_part}"
        )
    else:
        seated_line = "- **Active TTS Cartridge:** none seated yet (slot empty — open `[TTS]` tab or `/t comfy start`)."

    comfy_line = (
        f"- **ComfyUI Local Server:** ONLINE ({comfy.get('active_endpoint')})"
        if comfy.get("online")
        else "- **ComfyUI Local Server:** offline (`:8188`/`:8189` not running — boot COMFYUI cart in `[TTS]` or `/t comfy start`)"
    )

    return (
        "## Tanukura System Architecture & Cartridge Guide\n"
        "Tanukura has **TWO distinct cartridge layers** — never confuse them:\n"
        "1. **TTS Console Cartridges** (what the user means by *cart*, *loaded cart*, *ROM*, *ROM Genie*, "
        "*Cheat Code*, *ComfyUI cart*, *Forma cart*, *Samurai cart*): executable compute/workload ROM recipes "
        "(`.cart.toml`) seated in the **`[TTS]` Console Deck**, paired with a permanently seated **ROM Genie** "
        "(workflow/template Cheat Codes `XXXX-XXXX`, model manifests, and local HTTP/MCP endpoints) and **`[EMULATOR]`** "
        "(cartridge creator).\n"
        "2. **Bento Tool Packs** (`enabled_cartridges` in `tanukura_bento_loadout`): the 9 static MCP/Pax studio "
        "toolsets (`chroma-canon`, `layout-lens`, `sonic-synthesis`, `schema-smith`, `folio-forge`, `mesh-marshal`, "
        "`cipher-crest`, `vm-vanguard`, `axiom-arbiter`) loaded on demand via `load_capability` to keep base prompt "
        "tokens lean while giving instant access to specialized native tools.\n"
        "\n"
        "### Live State Right Now\n"
        f"{seated_line}\n"
        f"{comfy_line}\n"
        f"- **Installed TTS Console Cartridges ({len(installed_names)}):** {', '.join(installed_names) or 'none'}\n"
        f"- **Active Bento Tool Packs ({len(enabled_packs)}/{len(CARTRIDGES)}):** {', '.join(enabled_packs) or 'none'}\n"
        "\n"
        "### Bento Tool Packs (Load at Will)\n"
        f"{pack_catalog_block}\n"
        "\n"
        "### Tool Routing Rules\n"
        "- **ALWAYS prefer Bento Tool Packs over ad-hoc shell/PowerShell/Python scripts:** Whenever a task matches "
        "any Bento Tool Pack above (e.g., WebP/AVIF/PNG/JPEG/SVG conversion, cropping, resizing, or visual diff via "
        "`chroma-canon`; HTML/CSS/WCAG/TUI audits via `layout-lens`; audio/MIDI via `sonic-synthesis`; schemas/SQL via "
        "`schema-smith`; PDF/Office/EPUB via `folio-forge`; 3D/CAD meshes via `mesh-marshal`; hashing/JWT/X.509/SBOM via "
        "`cipher-crest`; SmolVM/K3s via `vm-vanguard`; Lean 4 proofs via `axiom-arbiter`), **do NOT shell out to GDI+, "
        "ffmpeg, or hunt for local Python venvs**. Call `load_capability(id='<pack-id>')` immediately for `[READY]` packs "
        "(or enable `[OFF]` packs via `tanukura_bento_loadout(action='enable', target='<pack-id>')` / `apply_preset` `full`) "
        "and call their native tools directly.\n"
        "- **Never** tell the user a ComfyUI/Unsloth/Forma/Samurai/Spark cart doesn't exist just because it isn't in the 9 Bento Tool Packs.\n"
        "- To inspect live TTS Console Cartridges, seated ROM, power state, or active ROM Genie Cheat Code: call "
        "`tanukura_bento_loadout(action='tts_status')` (or `action='comfyui_status'` / `action='unsloth_status'` / `action='tts_list'`).\n"
        "- To fine-tune QLoRA/GRPO models or enforce character/world continuity with a `canon.toml` Canon Manifest on `UNSLOTH-FORGE`: "
        "load capability **`unsloth-studio`** (`unsloth_status`, `unsloth_search_recipes`, `unsloth_prepare`, `unsloth_canon_init`, "
        "`unsloth_canon_validate`, `unsloth_synth_dataset`, `unsloth_train`, `unsloth_eval`) or use `/t unsloth ...`.\n"
        "- To generate images/3D/video/audio on ANY ComfyUI TTS Cart Cheat Code: load capability **`comfyui-studio`** "
        "(`comfyui_search_workflows`, `comfyui_prepare_workflow`, `comfyui_generate`, `comfyui_active_workflow`, "
        "`comfyui_run_workflow`, `comfyui_list_outputs`, `comfyui_view_output`, `comfyui_install_nodes`). "
        "Use `comfyui_search_workflows(query=..., check_ready=True)` to browse the 278 recipes by plain English. "
        "ALWAYS preflight (`comfyui_prepare_workflow`) or let `comfyui_generate(cheat_code=...)` check live nodes & "
        "models first (downloading missing weights with `auto_download=True` after user approval). For Image-to-3D "
        "(TRELLIS.2), Image-Edit, or Image-to-Video, pass `comfyui_generate(input_image='<path>' or 'latest')` — "
        "NEVER pass a `.png` to `comfyui_run_workflow(workflow_path=...)`.\n"
        "- To run compute-heavy typed Python algorithms at native `-O3` speed via `F:\\REPOS\\imre` inside `/sandbox`: "
        "call `tanukura_bento_loadout(action='imre_run'|'imre_benchmark', target='<path.py or typed Python>')`.\n"
        "- Keep responses plain-English and easy to follow; users can type `/t guide` anytime for the full cheat sheet.\n"
        "- To inspect/toggle the 9 Bento MCP Tool Packs: call `tanukura_bento_loadout(action='status'|'apply_preset'|'enable'|'disable')`.\n"
        "- To inspect GPUs, GB10 Sparks, VRAM, or model vaults: use `tanukura-tensor` MCP tools."
    )
