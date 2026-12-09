"""Unified `/tanukura` (`/t` and `/狸`) command router and formatter."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from pathlib import Path

from tanukura_bento.code_puppy.catalog import (
    CARTRIDGE_BY_ID,
    CARTRIDGES,
    SUBCOMMANDS,
    apply_loadout_preset,
    get_cartridge_stats,
    get_suite_token_summary,
    launch_or_open_bento_hub,
    list_all_themes,
    list_look_styles,
    list_ordered_presets,
    list_wagara_backgrounds,
    load_cartridge_plugin_module,
    load_config,
    probe_bento_services,
    read_recent_bento_events,
    set_active_background_style,
    set_active_theme,
    set_cartridge_enabled,
    set_look_style,
    sync_all_cartridges_to_uc,
    update_suite_setting,
)

_LEGACY_CMD_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_])/(image|svg|layout|audio|schema|folio|mesh|cipher|vm)\b"
)


def rewrite_legacy_slash_hints(text: str, prefix: str = "/t") -> str:
    """Rewrite legacy `/image` or `/layout` help hints into `/t image` / `/t layout`."""
    return _LEGACY_CMD_PATTERN.sub(lambda m: f"{prefix} {m.group(1)}", text)


def format_guide_overview() -> str:
    """Return a plain-English quickstart guide for everyday human use of Tanukura."""
    return "\n".join(
        [
            "狸 Tanukura — Everyday Plain-English Quick Guide",
            "",
            "HOW IT FITS TOGETHER (2 concepts, no jargon):",
            "  1. Console Carts (`[TTS]` tab + ROM Genie) — your runnable engines:",
            "     • COMFYUI (images, 3D models, video, audio via 278 ROM Genie recipes)",
            "     • UNSLOTH-FORGE (fine-tuning QLoRA/GRPO models + Canon Manifest continuity engine)",
            "     • FORMA-FORGE (3D CAD & print), SAMURAI-KATANA (coding), DSF-V4.1 (LLM)",
            "  2. Tool Packs (`enabled_cartridges`) — the 9 small helper toolsets Code Puppy",
            "     can toggle on/off to save prompt tokens (chroma-canon, layout-lens, etc.).",
            "",
            "JUST TALK TO CODE PUPPY IN PLAIN ENGLISH:",
            '  • "generate a cyberpunk samurai in anime style"     (runs Anima -> opens TUI Viewer)',
            '  • "take that image and make it 3D with TRELLIS.2"   (uploads latest PNG -> builds .glb)',
            '  • "what video or 3D workflows do we have?"          (searches all 278 recipes)',
            '  • "check if Qwen Image Edit is ready and download"  (checks models/nodes -> downloads %)',
            '  • "create a canon manifest and fine-tune a character LoRA" (UNSLOTH-FORGE + Canon Guard)',
            '  • "benchmark F:\\path\\algo.py with Imre in /sandbox" (AOT-compiles Python at -O3 speed)',
            "",
            "SIMPLE SLASH COMMANDS (zero memorization needed):",
            "  /t status                  See your active Console Cart, ComfyUI, & Tool Packs at a glance",
            "  /t cart                    See/switch Console Carts (`list`, `seat <name>`, `cheat <name>`, `check`)",
            "  /t comfy find <word>       Search 278 ComfyUI recipes by plain English (e.g. `3d`, `anime`, `video`)",
            "  /t comfy use <name>        Switch active recipe (e.g. `/t comfy use trellis` or `/t comfy use anima`)",
            "  /t comfy check [name]      Check if all models & nodes are ready (shows sizes if anything is missing)",
            "  /t comfy download [name]   Download missing weights (live %, Pause/Resume, SHA-256 verified -> F:\\MODELS)",
            "  /t comfy gen <prompt>      Generate an image & pop it open in the TUI Output Viewer",
            "  /t comfy 3d [image.png]    Turn your latest image (or a specific PNG) into a 3D .glb with TRELLIS.2",
            "  /t comfy start | stop      Start or stop local 5060 Ti ComfyUI cleanly",
            "  /t unsloth status|recipes  Check Unsloth GPU runtime, vault models & ROM Genie training recipes",
            "  /t unsloth setup [--yes]   Automatically download & configure Unsloth in isolated Linux GPU venv",
            "  /t unsloth canon init      Create a portable `canon.toml` character/world continuity manifest",
            "  /t imre run|bench <file>   Compile & run typed Python algorithms at native -O3 speed in /sandbox",
            "",
            "TUI DRAWER HOTKEYS:",
            "  Alt+T / Ctrl+D   Toggle right-hand Bento Drawer     Tab        Switch drawer tabs (TENSOR/TTS/ROM GENIE/...)",
            "  Downloads:       [Y] Download missing weights · [P] Pause/Resume · [C] Cancel",
            "  Output Viewer:   [M] Truecolor/Braille · [←/→] Gallery · [O] Open full-res · [Esc] Close · [V] Reopen",
        ]
    )


def format_help_overview() -> str:
    """Return the branded `狸 Tanukura · Bento` slash command overview (alphabetical, pointing to `/t guide`)."""
    control_entries = sorted(
        (
            ("api", "  /t api [delete|invoke|list|scan <url>|show <id>]  External API capability scanner & translator (api-atlas)"),
            ("bento", "  /t bento [events|open|ports|status]  Inspect Bento peers or launch Web Hub (:8760)"),
            ("cart", "  /t cart [status|list|seat <cart>|cheat <name>|check|start|stop]  Manage your [TTS] Console Carts"),
            ("comfy", "  /t comfy [status|find|use|check|download|gen|3d|view|outputs|nodes|start|stop]  ComfyUI studio & Output Viewer"),
            ("dash", "  /t dash [--once]           Open live 2D Command Center Dashboard (or print snapshot with --once)"),
            ("disable", "  /t disable <id|all>        Disable a Bento Tool Pack's LLM tools to save context tokens"),
            ("enable", "  /t enable <id|all>         Enable a Bento Tool Pack's LLM tools & prompt (e.g. /t enable audio)"),
            ("guide", "  /t guide                   Plain-English everyday quickstart, chat examples & TUI hotkey cheat sheet"),
            ("imre", "  /t imre [status|run <file.py>|bench <file.py>|build <file.py>]  Native -O3 Python algos via Imre in /sandbox"),
            ("manifest", "  /t manifest [group|search <q>|skim] [--json]  Grouped Tanukura tool manifest for instant skimming"),
            ("map", "  /t map <repo> [audit|callers <sym>|query <q>] [--json]  Native Rust Python repo-map & AST audit"),
            ("next", "  /t next <intent|id:step:outcome> [--resolve-code] [--json]  Route next tool & live code coordinates"),
            ("oauth", "  /t oauth [discover|login|logout|providers|refresh|scopes|status]  OAuth 2.0 discovery, scopes & OS vault via key-keep"),
            ("preset", "  /t preset <full|minimal|visual>  Switch active Bento Tool Pack loadout preset"),
            ("sandbox", "  /t sandbox [build|cleanup|doctor|imre|run|stop ...]  Standalone rootless Podman Linux /sandbox (graceful SIGTERM)"),
            ("status", "  /t status                  All-in-one status: active Console Cart, ComfyUI, & Bento Tool Packs"),
            ("sync", "  /t sync                    Install/refresh all bento.* Universal Constructor tools"),
            ("tensor", "  /t tensor [models|plan|status|swap|temp c|f|unload]  Cluster & local GPU models (dry-run unless --execute)"),
            ("theme", "  /t theme [bg <id>|list|set <id>] Switch Japanese craft theme or Wagara background"),
            ("unsloth", "  /t unsloth [status|setup|recipes|use|new|check|download|canon|synth|train|stop|eval]  Unsloth Fine-Tuning & Canon Studio"),
            ("workflow", "  /t workflow <id> [--json]  Inspect exact steps, entrypoints & rollback rules for a workflow"),
            ("workflows", "  /t workflows [--json]      List canonical Tanukura tool-chaining workflows"),
        ),
        key=lambda item: item[0],
    )
    lines = [
        "狸 Tanukura · Bento Suite — Unified Control Center & Studio CLI",
        "  Triggers: /tanukura  |  /t  |  /狸  ·  New here? Run `/t guide` for a plain-English quickstart!",
        "",
        "Control Center, Console Carts & Tool Packs:",
        "  /t                         Open interactive 狸 Tanukura · Bento TUI Control Center",
        *(line for _, line in control_entries),
        "",
        "Standards-Governed Studio Subcommands (always available, 0 LLM tokens):",
    ]
    for name in sorted(SUBCOMMANDS.keys()):
        spec = SUBCOMMANDS[name]
        actions_str = "|".join(sorted(a.name for a in spec.actions))
        lines.append(f"  /t {name:<7} <{actions_str}>")
    return "\n".join(lines)


def format_status_report(puppy_home: Path | None = None, *, probe_bento: bool = True) -> str:
    """Format a clear plain-English status report covering Console Carts, ComfyUI, Tool Packs, and Bento services."""
    cfg = load_config(puppy_home)
    summary = get_suite_token_summary(cfg, puppy_home)

    lines = [
        "狸 Tanukura Control Center Status  (tip: run `/t guide` for a 30-second cheat sheet)",
        "",
        "1. Console Cartridges ([TTS] Deck & ROM Genie):",
    ]
    try:
        from tanukura_bento.code_puppy.guidance import get_tts_console_snapshot

        tts = get_tts_console_snapshot(probe_live=True, probe_timeout=0.35)
        seated = tts.get("seated_cartridge")
        comfy_live = tts.get("comfyui_live") or {}
        if isinstance(seated, dict):
            pwr = str(seated.get("power_state") or "staged").upper()
            cheat_part = (
                f" · Recipe: {seated['active_cheat_code']} ({seated['active_cheat_name']})"
                if seated.get("active_cheat_code")
                else ""
            )
            lines.append(f"  Active Cart: {seated['cart_name']} [{pwr}]{cheat_part}")
        else:
            lines.append("  Active Cart: none seated (use `/t cart seat comfyui` or open `[TTS]` tab)")
        c_badge = f"● ONLINE ({comfy_live.get('active_endpoint')})" if comfy_live.get("online") else "○ offline (`/t comfy start`)"
        lines.append(f"  ComfyUI 5060 Ti: {c_badge}")
        installed = tts.get("installed_tts_cartridges") or []
        if installed:
            names = ", ".join(f"{c['cart_id']} ({c['cheat_count']} recipes)" for c in installed)
            lines.append(f"  Installed Carts ({len(installed)}): {names}")
    except Exception:  # noqa: BLE001
        lines.append("  (TTS console state unavailable)")

    lines.extend(
        [
            "",
            (
                f"2. Bento Tool Packs ({summary['active_cartridges']}/{summary['total_cartridges']} ON · "
                f"{summary['active_tools']}/{summary['total_tools']} tools · "
                f"~{summary['active_tokens']:,} tok, saving ~{summary['saved_tokens']:,} tok):"
            ),
        ]
    )
    for spec in CARTRIDGES:
        st = get_cartridge_stats(spec, cfg, puppy_home)
        badge = "[● ON ]" if st["enabled"] else "[○ OFF]"
        cmds = ", ".join(f"/t {c}" for c in spec.slash_commands)
        lines.append(
            f"  {badge} {spec.id:<16} ({st['tool_count']:>2} tools, ~{st['est_tokens']:>4} tok)  {cmds} — {spec.domain}"
        )

    if probe_bento:
        lines.append("")
        lines.append("3. Bento Localhost Services (8760..8775):")
        for svc in probe_bento_services():
            state = f"ONLINE ({svc['latency_ms']}ms)" if svc["online"] else "offline"
            lines.append(f"  :{svc['port']}  {svc['app_id']:<16} {state:<18} {svc['url']}")
    return "\n".join(lines)


def _format_preflight_human(pre: dict) -> str:
    """Format a `preflight_comfyui_workflow` / `prepare_comfyui_workflow` dict into clear plain English."""
    if not pre.get("ok"):
        return f"狸 Check failed: {pre.get('error', 'unknown error')}"
    ready_badge = "✅ READY TO RUN" if pre.get("ready") else "⚠️ NEEDS SETUP BEFORE RUNNING"
    srv = f"● ONLINE ({pre.get('endpoint')})" if pre.get("online") else "○ offline (`/t comfy start`)"
    inputs = ", ".join(pre.get("inputs_needed") or []) or "none"
    outs = ", ".join(pre.get("output_modalities") or []) or "image"
    lines = [
        f"狸 {pre.get('cheat_code')} · {pre.get('cheat_name')} — {ready_badge}",
        f"  Type: {pre.get('modality')} · Needs: {inputs} -> Produces: {outs} · Server: {srv}",
    ]
    newly = pre.get("newly_linked_from_vault") or []
    if newly:
        lines.append(f"  Auto-linked from F:\\MODELS: {', '.join(newly)}")
    subs = pre.get("substitutions") or []
    if subs:
        lines.append(f"  Compatible weights mapped: {', '.join(subs)}")
    missing_nodes = pre.get("missing_node_types") or []
    if missing_nodes:
        pkgs = pre.get("missing_custom_node_packages") or []
        pkg_hint = f" (packages: {', '.join(pkgs)})" if pkgs else ""
        lines.append(f"  Missing ComfyUI nodes ({len(missing_nodes)}): {', '.join(missing_nodes[:8])}{pkg_hint}")
    missing_models = pre.get("missing_models") or []
    if missing_models:
        gb = float(pre.get("required_download_gb") or 0.0)
        free_gb = float(pre.get("vault_free_gb") or 0.0)
        lines.append(f"  Missing models ({len(missing_models)}, ~{gb:.1f} GB needed · {free_gb:.1f} GB free in F:\\MODELS):")
        for m in missing_models[:10]:
            sz = f" (~{m['size_gb']:.2f} GB)" if m.get("size_gb") else ""
            lines.append(f"    • {m['name']}  [{m.get('directory') or '?'}]{sz}")
        lines.append(f"  Next step: run `/t comfy download {pre.get('cheat_code')}` (or press [Y] in the TUI)")
    else:
        lines.append(f"  Models: all {len(pre.get('active_models') or [])} required weights present ✅")
        if pre.get("modality") == "image_to_3d":
            lines.append("  Next step: run `/t comfy 3d` (uses your latest image) or `/t comfy 3d <path/to/image.png>`")
        elif "input_image" in (pre.get("inputs_needed") or []):
            lines.append("  Next step: run `/t comfy gen --image <path/to/image.png> <prompt>`")
        else:
            lines.append("  Next step: run `/t comfy gen <your prompt>` (or just describe what you want in chat!)")
    return "\n".join(lines)


def handle_cart_subcommand(args: Sequence[str]) -> str:
    """Handle plain-English `/t cart [status|list|seat <cart>|cheat <name/code>|check [name/code]|start|stop]`."""
    from tanukura_bento.code_puppy.cartridge_runtime import (
        _run_easel_comfyui,
        persist_tts_deck_state,
        shared_cartridge_library,
        stage_active_cheat_code,
    )
    from tanukura_bento.code_puppy.comfyui_bridge import (
        _active_cart_and_cheat,
        _sync_active_cheat_to_deck,
        preflight_comfyui_workflow,
    )
    from tanukura_bento.code_puppy.guidance import get_tts_console_snapshot

    sub = args[0].lower() if args else "status"
    rest = list(args[1:])

    if sub in ("status", "info"):
        tts = get_tts_console_snapshot(probe_live=True, probe_timeout=0.4)
        seated = tts.get("seated_cartridge")
        comfy = tts.get("comfyui_live") or {}
        lines = ["狸 Console Cartridges ([TTS] Deck):"]
        if isinstance(seated, dict):
            pwr = str(seated.get("power_state") or "staged").upper()
            lines.append(f"  Active Cart: {seated['cart_name']} (`{seated['cart_id']}`) [{pwr}]")
            if seated.get("active_cheat_code"):
                lines.append(f"  Active Recipe: {seated['active_cheat_code']} · {seated['active_cheat_name']}")
            if seated.get("api_base"):
                lines.append(f"  Local API: {seated['api_base']}")
        else:
            lines.append("  Active Cart: none seated — run `/t cart seat comfyui`")
        lines.append(
            f"  ComfyUI 5060 Ti: {'● ONLINE (' + str(comfy.get('active_endpoint')) + ')' if comfy.get('online') else '○ offline (`/t cart start`)'}"
        )
        lines.append("")
        lines.append("  Installed Carts (run `/t cart seat <id>` to switch):")
        for c in tts.get("installed_tts_cartridges") or []:
            mark = "★" if c.get("seated") else "·"
            lines.append(
                f"    {mark} {c['cart_id']:<24} {c['name']:<24} ({c['cheat_count']} recipes · active: {c['active_cheat_code']})"
            )
        return "\n".join(lines)

    if sub in ("list", "ls"):
        lib = shared_cartridge_library()
        carts = lib.list()
        lines = [f"狸 Installed TTS Console Cartridges ({len(carts)}):"]
        for c in carts:
            ac = c.active_cheat
            ac_txt = f"{ac.code} ({ac.name})" if ac else "none"
            lines.append(f"  • {c.cart_id:<24} {c.name:<24} [{c.workflow}] — {len(c.cheat_codes)} recipes · active: {ac_txt}")
        return "\n".join(lines)

    if sub in ("seat", "load", "use", "insert"):
        query = " ".join(rest).strip().lower()
        if not query:
            return "Usage: /t cart seat <cart-id>  (e.g. `/t cart seat comfyui` or `/t cart seat forma-forge`)"
        lib = shared_cartridge_library()
        chosen = lib.get(query)
        if chosen is None:
            chosen = next(
                (c for c in lib.list() if query in c.cart_id.lower() or query in c.name.lower()),
                None,
            )
        if chosen is None:
            avail = ", ".join(c.cart_id for c in lib.list())
            return f"狸 No Console Cart matched {query!r}. Available: {avail}"
        if chosen.active_cheat is not None:
            stage_active_cheat_code(chosen, chosen.active_cheat)
        try:
            from tanukura_bento.code_puppy.bento_editor import _STATE

            frame = _STATE.get("frame")
            deck = getattr(getattr(frame, "tts", None), "deck", None)
            if deck is not None:
                deck.insert(chosen)
                persist_tts_deck_state(deck)
        except Exception:  # noqa: BLE001
            pass
        ac = chosen.active_cheat
        ac_hint = f" · Recipe: {ac.code} ({ac.name})" if ac else ""
        return f"狸 Seated Console Cart: {chosen.name} (`{chosen.cart_id}`){ac_hint}"

    if sub in ("cheat", "recipe", "swap"):
        query = " ".join(rest).strip()
        if not query:
            return "Usage: /t cart cheat <name or code>  (e.g. `/t cart cheat trellis`, `/t cart cheat anima`, `/t cart cheat 1337-6581`)"
        spec, cheat = _active_cart_and_cheat(query)
        if spec is None or cheat is None:
            return f"狸 Could not find a matching ROM Genie recipe for {query!r}."
        _sync_active_cheat_to_deck(spec, cheat)
        pre = preflight_comfyui_workflow(cheat_code=cheat.code)
        return _format_preflight_human(pre)

    if sub in ("check", "preflight", "ready"):
        query = " ".join(rest).strip()
        pre = preflight_comfyui_workflow(cheat_code=query)
        return _format_preflight_human(pre)

    if sub in ("start", "boot"):
        ok_w, note_w = _run_easel_comfyui("start", "worker", timeout=90.0)
        return f"狸 Local 5060 Ti ComfyUI: {'● ONLINE' if ok_w else 'failed'} ({note_w})"

    if sub in ("stop", "shutdown"):
        ok_w, note_w = _run_easel_comfyui("stop", "worker", timeout=30.0)
        return f"狸 Local 5060 Ti ComfyUI: {'stopped cleanly' if ok_w else 'failed'} ({note_w})"

    return (
        "狸 Console Cart Commands (`/t cart` or `/t tts`):\n"
        "  /t cart                     Show active Console Cart, recipe, & all installed carts\n"
        "  /t cart list                List all installed Console Carts\n"
        "  /t cart seat <name>         Load/seat a Console Cart (e.g. `comfyui`, `forma-forge`)\n"
        "  /t cart cheat <name|code>   Switch active ROM Genie recipe by plain English (e.g. `trellis`, `anima`)\n"
        "  /t cart check [name|code]   Verify all models & nodes are ready before running\n"
        "  /t cart start | stop        Start or stop local 5060 Ti ComfyUI cleanly"
    )


def handle_imre_subcommand(args: Sequence[str]) -> str:
    """Handle plain-English `/t imre [status|run <file.py>|bench <file.py>|build <file.py>]` inside `/sandbox`."""
    import sys

    sbx_src = Path(__file__).resolve().parents[4] / "tanukura-tools" / "tanukura-sandbox" / "src"
    if sbx_src.is_dir() and str(sbx_src) not in sys.path:
        sys.path.insert(0, str(sbx_src))
    try:
        from tanukura_sandbox.runner import DEFAULT_IMRE_REPO, doctor_report, run_imre_algo
    except ImportError as exc:
        return f"狸 tanukura-sandbox unavailable: {exc}"

    sub = args[0].lower() if args else "status"
    rest = list(args[1:])

    if sub in ("status", "info", "doctor"):
        doc = doctor_report()
        be = doc.get("backend") or {}
        sbx_badge = f"● READY ({be.get('version', 'podman')}, image ready)" if doc.get("image_ready") else "○ image not built (`/t sandbox build`)"
        repo_ok = DEFAULT_IMRE_REPO.is_dir()
        return "\n".join(
            [
                "狸 Imre AOT Python Compiler (via Podman `/sandbox`)",
                f"  Linux /sandbox: {sbx_badge}",
                f"  Imre Repo:      {DEFAULT_IMRE_REPO} ({'present ✅' if repo_ok else 'not found'})",
                "  Binary Cache:   persistent `/cache/cargo/imre-target/release/imre` + SHA-256 ELF cache",
                "  Usage:",
                "    /t imre run <script.py> [args...]    Compile (cached!) & run at native -O3 speed",
                "    /t imre bench <script.py> [args...]  Compare CPython 3 vs Imre -O3 speedup",
                "    /t imre build <script.py>            Compile & cache the native -O3 binary",
            ]
        )

    if sub in ("run", "bench", "benchmark", "build"):
        if not rest:
            return f"Usage: /t imre {sub} <path/to/script.py> [script args...]"
        script = rest[0]
        s_args = rest[1:]
        mode = "benchmark" if sub in ("bench", "benchmark") else sub
        res = run_imre_algo(script_path=script, script_args=s_args, mode=mode)
        if not res.get("ok"):
            detail = res.get("error") or res.get("stderr") or res.get("stdout") or "failed"
            return f"狸 Imre {mode} failed (rc={res.get('returncode')}):\n{detail}"
        cache_txt = "cache hit ⚡" if res.get("cache_hit") else "compiled -O3"
        if mode == "benchmark":
            hdr = (
                f"狸 Imre Benchmark ({cache_txt} · CPython {res.get('cpython_ms')} ms -> "
                f"Imre {res.get('imre_ms')} ms · **{res.get('speedup')}× faster**):"
            )
            return f"{hdr}\n{res.get('stdout', '')}"
        if mode == "build":
            return f"狸 Imre Build OK ({cache_txt} · sha256:{res.get('sha256_prefix')} · {res.get('elapsed_s')}s)\n{res.get('stdout', '')}"
        return f"狸 Imre Run OK ({cache_txt} · {res.get('imre_ms')} ms native · total {res.get('elapsed_s')}s):\n{res.get('stdout', '')}"

    return (
        "狸 Imre AOT Algorithm Commands (runs cleanly inside Linux `/sandbox`):\n"
        "  /t imre status                       Check /sandbox & cached Imre compiler readiness\n"
        "  /t imre run <script.py> [args...]    AOT-compile (cached) & run typed Python at -O3 speed\n"
        "  /t imre bench <script.py> [args...]  Benchmark CPython 3 vs Imre -O3 native speed\n"
        "  /t imre build <script.py>            Compile & cache native binary without running"
    )


def handle_comfy_subcommand(args: Sequence[str]) -> str:
    """Handle `/t comfy [status|find|use|check|download|gen|3d|view|outputs|nodes|start|stop]`."""
    from tanukura_bento.code_puppy.cartridge_runtime import _run_easel_comfyui
    from tanukura_bento.code_puppy.comfyui_bridge import (
        _active_cart_and_cheat,
        _sync_active_cheat_to_deck,
        execute_comfyui_generation,
        get_comfyui_status,
        install_workflow_custom_nodes,
        list_generated_outputs,
        open_output_in_tui_viewer,
        preflight_comfyui_workflow,
        prepare_comfyui_workflow,
        search_comfyui_workflows,
    )

    sub = args[0].lower() if args else "status"
    rest = list(args[1:])

    if sub in ("status", "info"):
        st = get_comfyui_status()
        state = f"● ONLINE ({st['endpoint']})" if st["online"] else f"○ offline ({st['endpoint']})"
        gpu = st.get("gpu") or {}
        gpu_line = (
            f"  GPU: {gpu.get('name', '?')} ({gpu.get('vram_free_gb', 0):.1f}/{gpu.get('vram_total_gb', 0):.1f} GB free)"
            if gpu
            else "  GPU: (worker offline — run `/t comfy start`)"
        )
        ac = st.get("active_cheat")
        cheat_line = (
            f"  Active Recipe: {ac['code']} · {ac['name']} [{ac['placement']}]"
            if isinstance(ac, dict)
            else "  Active Recipe: (none armed)"
        )
        cli = st.get("comfy_cli") or {}
        cli_line = (
            f"  comfy-cli: ● {cli.get('version') or 'installed'}"
            if cli.get("installed")
            else "  comfy-cli: ○ optional (not needed for built-in templates)"
        )
        lines = [
            f"狸 ComfyUI Studio — {state}",
            gpu_line,
            cheat_line,
            cli_line,
        ]
        for a in st.get("model_audits") or []:
            lines.append(f"  Models: {a.get('summary', '')}")
        lines.append("  Tip: `/t comfy check` · `/t comfy find <word>` · `/t comfy gen <prompt>` · `/t comfy 3d`")
        return "\n".join(lines)

    if sub in ("find", "search", "recipes"):
        query = " ".join(rest).strip()
        res = search_comfyui_workflows(query, limit=12, check_ready=False)
        rows = res.get("matches") or []
        if not rows:
            return f"狸 No ComfyUI recipes matched {query!r}. Groups: {', '.join(res.get('available_groups') or [])}"
        hdr = f"狸 ComfyUI Recipes matching {query!r} ({res['shown']}/{res['total_matches']}):" if query else f"狸 ComfyUI Recipes ({res['shown']}/{res['total_matches']}):"
        lines = [hdr]
        for r in rows:
            mark = "★" if r.get("active") else "·"
            lines.append(f"  {mark} {r['code']}  [{r['group']:<10}]  {r['name']}")
        lines.append("  Switch with `/t comfy use <name or code>` · Check readiness with `/t comfy check <name or code>`")
        return "\n".join(lines)

    if sub in ("use", "swap", "select"):
        query = " ".join(rest).strip()
        if not query:
            return "Usage: /t comfy use <name or code>  (e.g. `/t comfy use trellis`, `/t comfy use anima`, `/t comfy use z-image`)"
        spec, cheat = _active_cart_and_cheat(query)
        if spec is None or cheat is None:
            return f"狸 No ComfyUI recipe matched {query!r}. Try `/t comfy find {query}`."
        _sync_active_cheat_to_deck(spec, cheat)
        pre = preflight_comfyui_workflow(cheat_code=cheat.code)
        return _format_preflight_human(pre)

    if sub in ("check", "preflight", "ready"):
        query = " ".join(rest).strip()
        pre = preflight_comfyui_workflow(cheat_code=query)
        return _format_preflight_human(pre)

    if sub in ("download", "prepare", "install-models"):
        query = " ".join(rest).strip()
        res = prepare_comfyui_workflow(cheat_code=query, auto_download=True)
        return _format_preflight_human(res)

    if sub in ("3d", "trellis", "mesh"):
        img_arg = " ".join(rest).strip() or "latest"
        res = execute_comfyui_generation(
            "",
            input_image=img_arg,
            cheat_code="1337-6581",
            auto_open_viewer=True,
        )
        if not res.get("ok"):
            return f"狸 TRELLIS.2 3D: {res.get('error', '3D generation failed')}"
        meshes = res.get("mesh_files") or []
        imgs = res.get("image_files") or []
        lines = [f"狸 ★ 3D Model Generated ({res.get('cheat_code')} · {res.get('elapsed_s')}s)"]
        if meshes:
            lines.append(f"  3D Mesh (.glb): {meshes[0]}")
        elif res.get("primary_file"):
            lines.append(f"  Output: {res.get('primary_file')}")
        if imgs:
            lines.append(f"  Preview: {imgs[0]}")
        return "\n".join(lines)

    if sub in ("gen", "generate", "prompt", "run"):
        # Support optional `--image <path>` (or `--image latest`) cleanly!
        img_path = ""
        prompt_tokens: list[str] = []
        i = 0
        while i < len(rest):
            if rest[i] in ("--image", "-i") and i + 1 < len(rest):
                img_path = rest[i + 1]
                i += 2
            else:
                prompt_tokens.append(rest[i])
                i += 1
        prompt_text = " ".join(prompt_tokens).strip()
        if not prompt_text and not img_path:
            return "Usage: /t comfy gen [--image <path|latest>] <prompt text>  (or `/t comfy 3d [image.png]`)"
        res = execute_comfyui_generation(prompt_text, input_image=img_path, auto_open_viewer=True)
        if not res.get("ok"):
            return f"狸 ComfyUI: {res.get('error', 'generation failed')}"
        subs = res.get("substitutions") or []
        sub_note = f"\n  Auto-mapped vault weight: {', '.join(subs)}" if subs else ""
        v_note = " · opened in TUI Output Viewer ([M] mode, [O] open full-res, [Esc] close)" if res.get("viewer_opened") else ""
        return (
            f"狸 ★ Generated ({res.get('cheat_code')} · {res.get('elapsed_s')}s · seed {res.get('seed')}){v_note}\n"
            f"  File: {res.get('primary_file')}{sub_note}"
        )

    if sub in ("view", "viewer", "show"):
        target = " ".join(rest).strip()
        if not target:
            recent = list_generated_outputs(limit=1)
            if not recent:
                return "狸 No generated ComfyUI outputs found yet. Run `/t comfy gen <prompt>` first."
            target = str(recent[0].get("file_path") or "")
        ok = open_output_in_tui_viewer(target)
        return f"狸 Opened in TUI Output Viewer: {target}" if ok else f"狸 Could not open {target} in TUI viewer."

    if sub in ("outputs", "gallery", "list"):
        items = list_generated_outputs(limit=12)
        if not items:
            return "狸 No generated ComfyUI outputs recorded yet."
        lines = [f"狸 Recent ComfyUI Outputs ({len(items)}):"]
        for i, it in enumerate(items, 1):
            code = f"[{it['cheat_code']}] " if it.get("cheat_code") else ""
            lines.append(f"  {i:>2}. {code}{Path(it['file_path']).name}  ({it['file_path']})")
        return "\n".join(lines)

    if sub in ("nodes", "node"):
        do_exec = "--execute" in rest
        pkgs = " ".join(t for t in rest if t != "--execute")
        res = install_workflow_custom_nodes(packages=pkgs, execute=do_exec)
        if not res.get("ok"):
            hint = f"\n  Install comfy-cli: {res['install_comfy_cli']}" if res.get("install_comfy_cli") else ""
            return f"狸 ComfyUI Nodes: {res.get('error', 'failed')}{hint}"
        if res.get("dry_run"):
            return f"狸 Dry-run: `{res.get('planned_command')}` (add `--execute` to install)"
        return f"狸 ComfyUI Nodes: {res.get('message') or res.get('output') or 'done'}"

    if sub == "start":
        ok_w, note_w = _run_easel_comfyui("start", "worker", timeout=90.0)
        return f"狸 ComfyUI worker start: {'ONLINE' if ok_w else 'failed'} ({note_w})"

    if sub == "stop":
        ok_w, note_w = _run_easel_comfyui("stop", "worker", timeout=30.0)
        return f"狸 ComfyUI worker stop: {'stopped' if ok_w else 'failed'} ({note_w})"

    return (
        "狸 ComfyUI Studio Commands:\n"
        "  /t comfy status                     Live GPU worker, active recipe & model summary\n"
        "  /t comfy find <word>                Search 278 recipes by plain English (e.g. `3d`, `anime`, `video`)\n"
        "  /t comfy use <name|code>            Switch active recipe (e.g. `trellis`, `anima`, `z-image`)\n"
        "  /t comfy check [name|code]          Verify all required models & nodes before running\n"
        "  /t comfy download [name|code]       Download missing models (live %, Pause/Resume, SHA-256)\n"
        "  /t comfy gen [--image <p>] <prompt> Generate image/video/audio & open in TUI Output Viewer\n"
        "  /t comfy 3d [image.png]             Turn your latest image (or a file) into 3D .glb with TRELLIS.2\n"
        "  /t comfy view [file]                Open latest (or specific) generated image in TUI Viewer\n"
        "  /t comfy outputs                    List recent generated files\n"
        "  /t comfy nodes [--execute]          Check/install custom nodes via comfy-cli\n"
        "  /t comfy start | stop               Start or stop local RTX 5060 Ti ComfyUI worker"
    )


def handle_bento_subcommand(args: Sequence[str], *, open_browser: bool = True) -> str:
    """Handle `/t bento [status|ports|events|hub|open]`."""
    sub = args[0].lower() if args else "status"
    if sub in ("status", "peers"):
        services = probe_bento_services()
        lines = ["狸 Tanukura Bento Localhost Services:"]
        for svc in services:
            mark = f"● ONLINE ({svc['latency_ms']} ms)" if svc["online"] else "○ offline"
            lines.append(f"  {svc['app_id']:<16} {svc['url']:<24} {mark} — {svc['role']}")
        return "\n".join(lines)

    if sub == "ports":
        services = probe_bento_services(timeout_sec=0.05)
        lines = ["狸 Tanukura Bento Reserved Port Registry:"]
        for svc in services:
            lines.append(f"  :{svc['port']}  {svc['app_id']:<16} {svc['url']}  ({svc['role']})")
        lines.append("  :8776-8799  future-boxes     Reserved for upcoming Tanukura Bento cartridges")
        return "\n".join(lines)

    if sub == "events":
        limit = 12
        if len(args) > 1:
            try:
                limit = max(1, min(50, int(args[1])))
            except ValueError:
                pass
        events = read_recent_bento_events(limit=limit)
        if not events:
            return "狸 Bento Event Bus: No events recorded yet in events.db."
        lines = [f"狸 Bento Event Bus (last {len(events)} events):"]
        for ev in events:
            ts = ev["timestamp"][11:19] if len(ev["timestamp"]) >= 19 else ev["timestamp"]
            payload_preview = json.dumps(ev["payload"])[:90]
            lines.append(f"  [{ts}] {ev['topic']:<22} <- {ev['source_app']:<14} {payload_preview}")
        return "\n".join(lines)

    if sub in ("hub", "open", "web", "gui"):
        res = launch_or_open_bento_hub(open_browser=open_browser)
        return f"狸 {res['message']}"

    return (
        "狸 Bento Commands:\n"
        "  /t bento status       Probe running Bento boxes (:8760..:8775)\n"
        "  /t bento ports        Show reserved localhost port registry\n"
        "  /t bento events [n]   Tail recent SQLite WAL BentoEventBus events\n"
        "  /t bento open         Start (if offline) and open Bento Hub Web GUI (:8760)"
    )


def _format_unsloth_preflight_human(pre: dict) -> str:
    """Format an `unsloth_bridge` preflight / status dict into clear plain English."""
    if not pre.get("ok"):
        return f"狸 Unsloth check failed: {pre.get('error', 'unknown error')}"
    rec = pre.get("recipe") or {}
    rt = pre.get("runtime") or {}
    vault = pre.get("vault") or {}
    canon = pre.get("canon") or {}
    vram = pre.get("vram") or {}
    ready_badge = "✅ READY TO TRAIN" if pre.get("ready") else "⚠️ NEEDS SETUP"
    rt_badge = (
        f"✅ READY ({rt.get('gpu_name') or 'GPU'} · {rt.get('distro')})"
        if rt.get("ready")
        else f"○ not installed ({rt.get('distro')}; run `/t unsloth setup --yes`)"
    )
    lines = [
        f"狸 UNSLOTH-FORGE · {rec.get('code', '')} {rec.get('name', '')} — {ready_badge}",
        f"  Config: base={rec.get('base_model')} · method={rec.get('method')} · quant={rec.get('quant')} · r={rec.get('lora_r')} · seq={rec.get('max_seq_len')} · export={rec.get('export_format')}",
        f"  Runtime: {rt_badge}",
    ]
    if vault.get("missing_models"):
        lines.append(
            f"  Vault ({vault.get('vault_root')}): missing {', '.join(vault['missing_models'])} "
            f"(~{float(vault.get('required_download_gb') or 0.0):.1f} GB · {float(vault.get('vault_free_gb') or 0.0):.1f} GB free)"
        )
    else:
        lines.append(f"  Vault ({vault.get('vault_root')}): ✅ {vault.get('resolved_model_dir') or 'base model present'}")

    if vram:
        v_mark = "✅" if vram.get("fits") else "⚠️"
        lines.append(
            f"  VRAM Fit: {v_mark} ~{vram.get('estimated_vram_gb')} GB est / {vram.get('gpu_vram_gb')} GB GPU ({vram.get('recommendation')})"
        )
    if canon.get("present"):
        c_mark = "✅" if canon.get("valid") else "⚠️"
        lines.append(
            f"  Canon Manifest: {c_mark} {canon.get('path')} "
            f"(hash {str(canon.get('canon_hash') or '')[:12]} · {canon.get('entity_count', 0)} entities, {canon.get('fact_count', 0)} facts)"
        )
    else:
        lines.append("  Canon Manifest: none in workspace (optional — run `/t unsloth canon init`)")

    installed_hf = pre.get("installed_hf_models") or []
    if installed_hf:
        names = ", ".join(f"{m['name']} ({m['size_gb']}G)" for m in installed_hf[:6])
        lines.append(f"  Central Vault HF Models ({len(installed_hf)}): {names}")

    run_st = (pre.get("run_status") or {}).get("run") or {}
    if run_st:
        lines.append(
            f"  Latest Run: `{run_st.get('run_id', '')}` [{str(run_st.get('status') or '').upper()}] "
            f"{run_st.get('message') or ''}"
        )

    for act in pre.get("next_actions") or []:
        lines.append(f"  Next: {act}")
    return "\n".join(lines)


def handle_unsloth_subcommand(args: Sequence[str]) -> str:
    """Handle `/t unsloth [status|setup|recipes|use|new|check|download|canon|synth|train|stop|eval]`."""
    from tanukura_bento.code_puppy.canon_manifest import (
        compile_canon_gbnf_grammar,
        create_starter_canon_manifest,
        load_canon_manifest,
        validate_canon_manifest,
    )
    from tanukura_bento.code_puppy.unsloth_bridge import (
        activate_unsloth_recipe,
        create_custom_unsloth_recipe,
        evaluate_model_against_canon,
        get_unsloth_status,
        preflight_unsloth_recipe,
        prepare_unsloth_recipe,
        search_unsloth_recipes,
        setup_unsloth_runtime,
        start_unsloth_training,
        stop_unsloth_training,
        synthesize_canon_dataset,
    )

    sub = args[0].lower() if args else "status"
    rest = list(args[1:])

    def _pop_flag_val(tokens: list[str], *names: str) -> str:
        for i, tok in enumerate(tokens):
            for nm in names:
                if tok == nm and i + 1 < len(tokens):
                    val = tokens[i + 1]
                    del tokens[i : i + 2]
                    return val
                if tok.startswith(nm + "="):
                    val = tok.split("=", 1)[1]
                    del tokens[i]
                    return val
        return ""

    if sub in ("status", "info"):
        recipe = rest[0] if rest else ""
        return _format_unsloth_preflight_human(get_unsloth_status(recipe=recipe))

    if sub == "setup":
        do_exec = any(t.lower() in ("--yes", "--execute", "-y") for t in rest)
        res = setup_unsloth_runtime(execute=do_exec)
        if not do_exec:
            return (
                "狸 Unsloth Auto-Setup Plan (dry-run — no changes made yet):\n"
                f"  Target: {res.get('distro')} · venv `{res.get('venv_path')}` · CUDA `{res.get('cuda_index')}`\n"
                "  Installs: uv -> Python 3.12 venv -> PyTorch CUDA + unsloth + trl + peft + bitsandbytes + datasets\n"
                "  Run `/t unsloth setup --yes` to download and configure Unsloth automatically."
            )
        if res.get("ok"):
            rt = res.get("runtime") or {}
            return (
                f"狸 ✅ Unsloth GPU runtime installed & verified on {rt.get('distro')}!\n"
                f"  GPU: {rt.get('gpu_name')} ({rt.get('gpu_vram_gb')} GB) · packages: {rt.get('packages')}"
            )
        return f"狸 ⚠️ Unsloth setup failed (rc={res.get('returncode')}):\n{str(res.get('output_tail') or '')[-600:]}"

    if sub in ("recipes", "list", "find"):
        query = " ".join(rest).strip()
        res = search_unsloth_recipes(query=query)
        rows = res.get("recipes") or []
        if not rows:
            return f"狸 No Unsloth recipes matching {query!r}. Run `/t unsloth recipes` to list all."
        lines = [f"狸 UNSLOTH-FORGE ROM Genie Recipes ({len(rows)} · vault {res.get('vault_root')}):"]
        for r in rows:
            star = "★" if r.get("active") else " "
            v_mark = "✅ in vault" if r.get("vault_ready") else f"↓ ~{r.get('size_gb', 0):.1f}G"
            lines.append(
                f"  {star} {r['code']}  [{r['group']:<10}] {r['name']} — {r['base_model']} ({r['method']}, r={r['lora_r']}) [{v_mark}]"
            )
        lines.append("  Tip: `/t unsloth use <code|name>` · `/t unsloth new <name> --model ...` · edit knobs in `[ROM GENIE]` tab")
        return "\n".join(lines)

    if sub == "use":
        if not rest:
            return "Usage: /t unsloth use <code|name>  (e.g. `/t unsloth use 1991-A100` or `/t unsloth use scribe`)"
        res = activate_unsloth_recipe(" ".join(rest))
        if not res.get("ok"):
            return f"狸 {res.get('error')}"
        return (
            f"狸 ★ Armed UNSLOTH-FORGE recipe `{res['code']}` — {res['name']}\n"
            f"  Base model: {res['base_model']} · method: {res['method']} · role: {res['canon_role']}\n"
            "  Next: `/t unsloth check` to verify runtime, vault weights, Canon & VRAM."
        )

    if sub == "new":
        toks = list(rest)
        base_model = _pop_flag_val(toks, "--model", "--base")
        method = _pop_flag_val(toks, "--method")
        quant = _pop_flag_val(toks, "--quant")
        lora_r = _pop_flag_val(toks, "--rank", "--r")
        max_seq_len = _pop_flag_val(toks, "--seq", "--max-seq-len")
        lr = _pop_flag_val(toks, "--lr")
        epochs = _pop_flag_val(toks, "--epochs")
        export_fmt = _pop_flag_val(toks, "--export")
        canon_role = _pop_flag_val(toks, "--role")
        clone_from = _pop_flag_val(toks, "--clone")
        name = " ".join(toks).strip()
        if not name:
            return "Usage: /t unsloth new <Recipe Name> [--model Qwen3-4B-Instruct-2507] [--method sft_qlora|grpo] [--rank 32] [--role persona_actor]"
        res = create_custom_unsloth_recipe(
            name,
            base_model=base_model,
            method=method,
            quant=quant,
            lora_r=lora_r,
            max_seq_len=max_seq_len,
            learning_rate=lr,
            epochs=epochs,
            export_format=export_fmt,
            canon_role=canon_role,
            clone_from=clone_from,
        )
        if not res.get("ok"):
            return f"狸 {res.get('error')}"
        return (
            f"狸 ★ Minted custom ROM Genie recipe `{res['code']}` — {res['name']} (saved to unsloth-forge.cart.toml)\n"
            f"  base={res['base_model']} · method={res['method']} · quant={res['quant']} · r={res['lora_r']} · role={res['canon_role']}"
        )

    if sub == "check":
        toks = list(rest)
        canon_p = _pop_flag_val(toks, "--canon")
        ds_p = _pop_flag_val(toks, "--dataset")
        rec = " ".join(toks).strip()
        return _format_unsloth_preflight_human(preflight_unsloth_recipe(recipe=rec, canon_path=canon_p, dataset_path=ds_p))

    if sub == "download":
        rec = " ".join(rest).strip()
        res = prepare_unsloth_recipe(recipe=rec, auto_download=True)
        head = f"狸 Download result: {res.get('download_summary') or 'base model already present in central Model Vault ✅'}"
        return head + "\n" + _format_unsloth_preflight_human(res)

    if sub == "canon":
        c_act = rest[0].lower() if rest else "check"
        c_rest = list(rest[1:])
        if c_act == "init":
            overwrite = any(t.lower() in ("--force", "--overwrite") for t in c_rest)
            c_rest = [t for t in c_rest if t.lower() not in ("--force", "--overwrite")]
            world_name = _pop_flag_val(c_rest, "--title", "--world") or "Starter World"
            genre = _pop_flag_val(c_rest, "--genre") or "grounded-fantasy"
            dest = Path(c_rest[0]).expanduser().resolve() if c_rest else (Path.cwd() / "canon.toml")
            if dest.exists() and not overwrite:
                return f"狸 `{dest}` already exists (pass `--force` to overwrite)."
            manifest, saved = create_starter_canon_manifest(dest, world_name=world_name, genre=genre)
            return (
                f"狸 ✅ Created portable Canon Manifest at `{saved}`\n"
                f"  world_id={manifest.scope.world_id} · canon_hash={manifest.canon_hash()[:12]} · "
                f"{len(manifest.entities)} entities, {len(manifest.facts)} facts, {len(manifest.rules)} rules\n"
                "  Edit this file with your world scope, characters, voice traits & knowledge boundaries, then run `/t unsloth canon check`."
            )
        if c_act in ("check", "validate"):
            target = Path(c_rest[0]).expanduser() if c_rest else (Path.cwd() / "canon.toml")
            if not target.is_file():
                return f"狸 Canon Manifest not found at `{target}`. Create one with `/t unsloth canon init`."
            manifest = load_canon_manifest(target)
            rep = validate_canon_manifest(manifest)
            badge = "✅ VALID" if rep["ok"] else "⚠️ INVALID"
            lines = [
                f"狸 Canon Manifest `{target}` — {badge}",
                f"  world={rep['world_id']} · canon_hash={rep['canon_hash'][:16]} · entities={rep['entity_count']} · facts={rep['fact_count']} · rules={rep['rule_count']}",
            ]
            for e in rep["errors"]:
                lines.append(f"  ❌ {e}")
            for w in rep["warnings"]:
                lines.append(f"  ⚠️ {w}")
            return "\n".join(lines)
        if c_act == "gbnf":
            target = Path(c_rest[0]).expanduser() if c_rest else (Path.cwd() / "canon.toml")
            if not target.is_file():
                return f"狸 Canon Manifest not found at `{target}`."
            manifest = load_canon_manifest(target)
            gbnf = compile_canon_gbnf_grammar(manifest)
            if len(c_rest) >= 2:
                out_g = Path(c_rest[1]).expanduser().resolve()
                out_g.write_text(gbnf, encoding="utf-8")
                return f"狸 ✅ Wrote entity-grounded GBNF grammar to `{out_g}` ({len(manifest.entities)} valid entity IDs)."
            return gbnf
        return "Usage: /t unsloth canon [init [canon.toml] [--world id] [--title Name] | check [canon.toml] | gbnf [canon.toml] [out.gbnf]]"

    if sub == "synth":
        toks = list(rest)
        out_p = _pop_flag_val(toks, "--out", "-o")
        rec = _pop_flag_val(toks, "--recipe")
        ent = _pop_flag_val(toks, "--entity")
        ep = _pop_flag_val(toks, "--endpoint")
        mdl = _pop_flag_val(toks, "--model")
        cnt_raw = _pop_flag_val(toks, "--count", "-n")
        cnt = int(cnt_raw) if cnt_raw.isdigit() else 12
        canon_p = toks[0] if toks else "canon.toml"
        res = synthesize_canon_dataset(
            canon_p,
            output_path=out_p,
            recipe=rec,
            count=cnt,
            entity_id=ent,
            teacher_endpoint=ep,
            teacher_model=mdl,
        )
        if not res.get("ok"):
            return f"狸 Synth failed: {res.get('error')}"
        return (
            f"狸 ✅ Canon-filtered dataset written to `{res['output_path']}`\n"
            f"  accepted={res['accepted_rows']}/{res['requested_rows']} · rejected={res['rejected_rows']} · canon_hash={str(res['canon_hash'])[:12]}\n"
            f"  rejection breakdown: {res.get('rejection_reasons') or {}}"
        )

    if sub == "train":
        toks = list(rest)
        do_run = any(t.lower() in ("--run", "--execute") for t in toks)
        toks = [t for t in toks if t.lower() not in ("--run", "--execute")]
        rec = _pop_flag_val(toks, "--recipe")
        canon_p = _pop_flag_val(toks, "--canon")
        steps_raw = _pop_flag_val(toks, "--steps", "--max-steps")
        max_steps = int(steps_raw) if steps_raw.isdigit() else -1
        if not toks:
            return "Usage: /t unsloth train <dataset.jsonl> [--recipe code] [--canon canon.toml] [--steps N] [--run]"
        ds_p = toks[0]
        res = start_unsloth_training(
            dataset_path=ds_p,
            recipe=rec,
            canon_path=canon_p,
            dry_run=not do_run,
            max_steps=max_steps,
        )
        if not res.get("ok"):
            blockers = "\n  • ".join(res.get("blockers") or [])
            return f"狸 Train blocked: {res.get('error')}" + (f"\n  • {blockers}" if blockers else "")
        if res.get("dry_run"):
            return (
                f"狸 Unsloth Training Script Compiled (dry-run · run_id `{res['run_id']}`):\n"
                f"  Script: `{res['script_path']}`\n"
                f"  Central LoRA Export: `{res['lora_export_dir']}`\n"
                f"  Ready to launch: {'✅ YES' if res.get('ready') else '⚠️ Resolve preflight blockers first'}\n"
                "  Re-run with `--run` to launch background GPU training."
            )
        return (
            f"狸 ★ Launched Unsloth training run `{res['run_id']}` (PID {res.get('host_pid')})\n"
            f"  Log: `{res['log_path']}`\n"
            f"  Central Export: `{res['lora_export_dir']}`\n"
            "  Monitor with `/t unsloth status` · Stop cleanly (saves checkpoint) with `/t unsloth stop`."
        )

    if sub == "stop":
        res = stop_unsloth_training()
        if not res.get("ok"):
            return f"狸 {res.get('error')}"
        return f"狸 ✅ {res.get('message')} (run `{res.get('run_id')}`, PID {res.get('pid')})"

    if sub == "eval":
        toks = list(rest)
        ep = _pop_flag_val(toks, "--endpoint")
        mdl = _pop_flag_val(toks, "--model")
        canon_p = toks[0] if toks else "canon.toml"
        res = evaluate_model_against_canon(canon_p, endpoint=ep, model=mdl)
        if not res.get("ok"):
            return f"狸 Eval failed: {res.get('error')}"
        lines = [
            f"狸 Canon Integrity Score: {res['canon_integrity_score']}% ({res['passed_cases']}/{res['total_cases']} passed · hash {str(res['canon_hash'])[:12]})",
        ]
        for cat, st in (res.get("categories") or {}).items():
            lines.append(f"  • {cat:<28} {st['passed']}/{st['total']} ({st['pass_rate_pct']}%)")
        return "\n".join(lines)

    return (
        "狸 UNSLOTH-FORGE Commands:\n"
        "  /t unsloth status                     Inspect GPU runtime, vault base models, active recipe & runs\n"
        "  /t unsloth setup [--yes]              Dry-run or auto-install Unsloth in isolated Linux GPU venv\n"
        "  /t unsloth recipes [query]            Browse ROM Genie training recipes & vault readiness\n"
        "  /t unsloth use <code|name>            Switch active training recipe\n"
        "  /t unsloth new <name> [--model ...]   Mint a custom ROM Genie config saved to unsloth-forge.cart.toml\n"
        "  /t unsloth check [recipe]             Run 4-gate preflight (runtime, vault, Canon/dataset, VRAM)\n"
        "  /t unsloth download [recipe]          Download missing base HF model centrally into F:\\MODELS\n"
        "  /t unsloth canon [init|check|gbnf]    Create/validate portable canon.toml & compile GBNF grammar\n"
        "  /t unsloth synth <canon.toml> [...]   Synthesize Canon-filtered JSONL via Teacher endpoint\n"
        "  /t unsloth train <data.jsonl> [--run] Compile (dry-run) or launch managed Unsloth training\n"
        "  /t unsloth stop                       Gracefully save checkpoint & stop active run\n"
        "  /t unsloth eval <canon.toml> --endpoint <url> --model <id>  Grade student Canon adherence"
    )


def dispatch_studio_subcommand(sub_name: str, rest_args: Sequence[str]) -> str:
    """Dispatch `/t <image|svg|layout|audio|schema|folio|mesh|cipher|vm> ...` to its cartridge."""
    spec = SUBCOMMANDS[sub_name]
    cartridge = CARTRIDGE_BY_ID[spec.cartridge_id]
    mod = load_cartridge_plugin_module(cartridge)
    handler = getattr(mod, spec.handler_attr)
    raw_output = str(handler(list(rest_args)))
    return rewrite_legacy_slash_hints(raw_output, prefix="/t")


def handle_tanukura_command(
    args: Sequence[str],
    *,
    puppy_home: Path | None = None,
    reload_agent: bool = True,
) -> str:
    """Execute non-TUI `/tanukura` (`/t` / `/狸`) subcommands and return display text."""
    if not args:
        return format_status_report(puppy_home)

    sub = args[0].strip().lower()
    rest = list(args[1:])

    if sub in ("help", "-h", "--help", "?"):
        return format_help_overview()

    if sub in ("guide", "quickstart", "cheatsheet"):
        return format_guide_overview()

    if sub == "status":
        return format_status_report(puppy_home)

    if sub in ("dash", "dashboard"):
        from tanukura_bento.code_puppy.dashboard import render_code_puppy_dashboard_snapshot

        plain = any(tok.lower() in ("--plain", "plain") for tok in rest)
        view_idx = (
            2
            if any(tok.lower() in ("spark", "sparks", "dgx", "tp", "3") for tok in rest)
            else (1 if any(tok.lower() in ("mesh", "harnesses", "2") for tok in rest) else 0)
        )
        return render_code_puppy_dashboard_snapshot(puppy_home=puppy_home, plain=plain, view_index=view_idx)

    if sub in ("enable", "on"):
        if not rest:
            return "Usage: /t enable <cartridge-id|all>  (e.g., `/t enable audio` or `/t enable all`)"
        try:
            res = set_cartridge_enabled(rest[0], True, puppy_home=puppy_home, reload_agent=reload_agent)
            summary = get_suite_token_summary(res["config"], puppy_home)
            joined = ", ".join(res["updated"])
            return (
                f"狸 Enabled: {joined} · Active loadout now "
                f"{summary['active_cartridges']}/{summary['total_cartridges']} cartridges "
                f"({summary['active_tools']} tools, ~{summary['active_tokens']:,} tok)"
            )
        except ValueError as exc:
            return f"狸 {exc}"

    if sub in ("disable", "off"):
        if not rest:
            return "Usage: /t disable <cartridge-id|all>  (e.g., `/t disable vm` or `/t disable all`)"
        try:
            res = set_cartridge_enabled(rest[0], False, puppy_home=puppy_home, reload_agent=reload_agent)
            summary = get_suite_token_summary(res["config"], puppy_home)
            joined = ", ".join(res["updated"])
            return (
                f"狸 Disabled: {joined} · Active loadout now "
                f"{summary['active_cartridges']}/{summary['total_cartridges']} cartridges "
                f"({summary['active_tools']} tools, ~{summary['active_tokens']:,} tok, saving ~{summary['saved_tokens']:,} tok)"
            )
        except ValueError as exc:
            return f"狸 {exc}"

    if sub == "preset":
        if not rest:
            ordered = list_ordered_presets(puppy_home=puppy_home)
            opts = ", ".join(f"{p['id']} ({p['name']})" for p in ordered)
            return f"Usage: /t preset <id>\n  Available presets: {opts}"
        try:
            res = apply_loadout_preset(rest[0], puppy_home=puppy_home, reload_agent=reload_agent)
            summary = get_suite_token_summary(res["config"], puppy_home)
            return (
                f"狸 Applied preset '{res['preset']}': {res['label']}\n"
                f"Active loadout: {summary['active_cartridges']}/{summary['total_cartridges']} cartridges "
                f"({summary['active_tools']} tools, ~{summary['active_tokens']:,} tok)"
            )
        except ValueError as exc:
            return f"狸 {exc}"

    if sub == "sync":
        sync_res = sync_all_cartridges_to_uc(puppy_home)
        err_note = f" (errors: {sync_res['errors']})" if sync_res["errors"] else ""
        return f"狸 Synced {sync_res['installed_count']} Universal Constructor bento.* tool files{err_note}."

    if sub in ("theme", "wagara"):
        cfg = load_config(puppy_home)
        if not rest or rest[0].lower() in ("status", "list"):
            looks = list_look_styles()
            themes = list_all_themes(cfg, puppy_home)
            bgs = list_wagara_backgrounds()
            lines = [
                (
                    f"狸 Tanukura Appearance · Active Look='{cfg.get('look_style', 'bento')}' · "
                    f"Theme='{cfg.get('theme')}' · Wagara='{cfg.get('background_style')}'"
                ),
                "",
                "Look & Frame Styles (`/t theme look <id>`):",
            ]
            for lk in looks:
                mark = "[● ON ]" if lk.id == cfg.get("look_style", "bento") else "[○ OFF]"
                lines.append(f"  {mark} {lk.id:<12} {lk.kanji} {lk.name:<30} — {lk.subtitle}")
            lines.extend(["", "Color Themes (`/t theme set <id>`):"])
            for thm in themes:
                mark = "[● ON ]" if thm.id == cfg.get("theme") else "[○ OFF]"
                kind = "DEFAULT" if thm.id == "urushi-vermilion" else ("BUILT-IN" if thm.builtin else "CUSTOM")
                lines.append(f"  {mark} {thm.id:<18} {thm.kanji} {thm.name:<22} ({thm.primary}, {kind})")
            lines.append("")
            lines.append("Japanese Wagara Backgrounds (`/t theme bg <id>`):")
            for bg in bgs:
                mark = "[● ON ]" if bg.id == cfg.get("background_style") else "[○ OFF]"
                lines.append(f"  {mark} {bg.id:<12} {bg.kanji} {bg.name} — {bg.subtitle}")
            return "\n".join(lines)

        t_act = rest[0].lower()
        if t_act in ("look", "frame", "style"):
            from tanukura_bento.code_puppy.bento_ui import LOOK_STYLE_ORDER

            cur_l = str(cfg.get("look_style", "bento"))
            if len(rest) >= 2:
                try:
                    chosen_lk = set_look_style(rest[1], puppy_home=puppy_home)
                    return f"狸 Activated Look & Frame Style '{chosen_lk.id}': {chosen_lk.kanji} {chosen_lk.name}"
                except ValueError as exc:
                    return f"狸 {exc}"
            idx_l = LOOK_STYLE_ORDER.index(cur_l) if cur_l in LOOK_STYLE_ORDER else 0
            nxt_l = LOOK_STYLE_ORDER[(idx_l + 1) % len(LOOK_STYLE_ORDER)]
            chosen_lk = set_look_style(nxt_l, puppy_home=puppy_home)
            return f"狸 Activated Look & Frame Style '{chosen_lk.id}': {chosen_lk.kanji} {chosen_lk.name}"
        if t_act == "set" and len(rest) >= 2:
            try:
                chosen = set_active_theme(rest[1], puppy_home=puppy_home)
                return f"狸 Activated theme '{chosen.id}': {chosen.kanji} {chosen.name} ({chosen.primary})"
            except ValueError as exc:
                return f"狸 {exc}"
        if t_act in ("bg", "background", "wagara") and len(rest) >= 2:
            try:
                chosen_bg = set_active_background_style(rest[1], puppy_home=puppy_home)
                return f"狸 Activated Wagara background '{chosen_bg.id}': {chosen_bg.kanji} {chosen_bg.name}"
            except ValueError as exc:
                return f"狸 {exc}"
        if t_act in ("anim", "wave", "animation"):
            cur_anim = bool(cfg.get("settings", {}).get("wave_animation", True))
            if len(rest) >= 2 and rest[1].lower() in ("on", "true", "1", "enable"):
                nxt_anim = True
            elif len(rest) >= 2 and rest[1].lower() in ("off", "false", "0", "disable"):
                nxt_anim = False
            else:
                nxt_anim = not cur_anim
            update_suite_setting("wave_animation", nxt_anim, puppy_home=puppy_home)
            return f"狸 Ocean Wave Horizon Animation: {'ON' if nxt_anim else 'OFF'}"
        if t_act in ("waves", "rows", "wave-rows"):
            from tanukura_bento.code_puppy.bento_ui import DEFAULT_WAVE_COUNT, WAVE_COUNT_ORDER

            cur_w = int(cfg.get("settings", {}).get("wave_count", DEFAULT_WAVE_COUNT))
            if len(rest) >= 2:
                arg_w = rest[1].strip().lower()
                if arg_w in ("0", "off", "none", "false"):
                    update_suite_setting("wave_animation", False, puppy_home=puppy_home)
                    return "狸 Seigaiha Wave Animation: OFF"
                if arg_w.isdigit() and int(arg_w) in WAVE_COUNT_ORDER:
                    nxt_w = int(arg_w)
                    update_suite_setting("wave_count", nxt_w, puppy_home=puppy_home)
                    update_suite_setting("wave_animation", True, puppy_home=puppy_home)
                    return f"狸 Seigaiha Wave Rows: {nxt_w} (random 0.5–8s intervals, never overlapping unfinished rows)"
                return "狸 Expected wave row count 1..4 (default 2) or 0/off."
            idx_w = WAVE_COUNT_ORDER.index(cur_w) if cur_w in WAVE_COUNT_ORDER else 1
            nxt_w = WAVE_COUNT_ORDER[(idx_w + 1) % len(WAVE_COUNT_ORDER)]
            update_suite_setting("wave_count", nxt_w, puppy_home=puppy_home)
            update_suite_setting("wave_animation", True, puppy_home=puppy_home)
            return f"狸 Seigaiha Wave Rows: {nxt_w} (random 0.5–8s intervals)"
        if t_act in ("rain", "raindrops"):
            from tanukura_bento.code_puppy.bento_ui import (
                DEFAULT_RAIN_INTENSITY,
                RAIN_INTENSITY_ORDER,
                SHIPPO_RAIN_LEVELS,
            )

            cur_r = str(cfg.get("settings", {}).get("rain_intensity", DEFAULT_RAIN_INTENSITY))
            if len(rest) >= 2 and rest[1].lower() in SHIPPO_RAIN_LEVELS:
                nxt_r = rest[1].lower()
            elif len(rest) >= 2:
                opts = ", ".join(RAIN_INTENSITY_ORDER)
                return f"狸 Unknown rain level {rest[1]!r}. Choose from: {opts}"
            else:
                idx_r = RAIN_INTENSITY_ORDER.index(cur_r) if cur_r in RAIN_INTENSITY_ORDER else 1
                nxt_r = RAIN_INTENSITY_ORDER[(idx_r + 1) % len(RAIN_INTENSITY_ORDER)]
            update_suite_setting("rain_intensity", nxt_r, puppy_home=puppy_home)
            rm = SHIPPO_RAIN_LEVELS[nxt_r]
            return f"狸 Shippō Raindrop Intensity: {rm['kanji']} {rm['label']} ({nxt_r})"
        return "Usage: /t theme [list | set <theme-id> | bg <seigaiha|asanoha|shippo|kikko|kagome|muji> | anim <on|off> | rain <mist|sprinkles|shower|storm|downpour>]"

    if sub == "bento":
        return handle_bento_subcommand(rest)

    if sub in ("comfy", "comfyui"):
        return handle_comfy_subcommand(rest)

    if sub in ("cart", "carts", "tts"):
        return handle_cart_subcommand(rest)

    if sub == "imre":
        return handle_imre_subcommand(rest)

    if sub in ("doctor", "puppy-doctor", "upgrade-guard"):
        from tanukura_bento.code_puppy.upgrade_guard import handle_doctor_subcommand

        return handle_doctor_subcommand(rest, puppy_home=puppy_home)

    if sub in ("unsloth", "unsloth-forge"):
        return handle_unsloth_subcommand(rest)

    if sub in ("workflows", "workflow", "next"):
        from tanukura_bento.code_puppy.workflows import handle_workflows_subcommand

        return handle_workflows_subcommand(sub, rest)

    if sub == "manifest":
        from tanukura_bento.code_puppy.tool_manifest import handle_manifest_subcommand

        return handle_manifest_subcommand(rest)

    if sub == "map":
        from tanukura_bento.code_puppy.repo_map import handle_map_subcommand

        return handle_map_subcommand(rest)

    if sub == "sandbox":
        import io
        import sys
        from contextlib import redirect_stdout

        sbx_src = Path(__file__).resolve().parents[4] / "tanukura-tools" / "tanukura-sandbox" / "src"
        if sbx_src.is_dir() and str(sbx_src) not in sys.path:
            sys.path.insert(0, str(sbx_src))
        try:
            from tanukura_sandbox.cli import main as sandbox_main
        except ImportError as exc:
            return f"狸 tanukura-sandbox unavailable: {exc}"
        buf = io.StringIO()
        with redirect_stdout(buf):
            sandbox_main(list(rest))
        return buf.getvalue().rstrip()

    if sub == "oauth":
        from tanukura_bento.code_puppy.oauth_command import handle_oauth_subcommand

        return handle_oauth_subcommand(rest)

    if sub == "api":
        import io
        import sys
        from contextlib import redirect_stdout

        atlas_src = Path(__file__).resolve().parents[4] / "tanukura-tools" / "api-atlas" / "src"
        if atlas_src.is_dir() and str(atlas_src) not in sys.path:
            sys.path.insert(0, str(atlas_src))
        try:
            from api_atlas.cli import main as atlas_main
        except ImportError as exc:
            return f"狸 api-atlas unavailable: {exc}"
        tokens = list(rest) or ["list"]
        buf = io.StringIO()
        try:
            with redirect_stdout(buf):
                atlas_main(tokens)
        except SystemExit:
            pass
        return buf.getvalue().rstrip()

    if sub == "tensor":  # tanukura-tensor (tensor_feed + its CLI); see tensor_command.py
        from tanukura_bento.code_puppy.tensor_command import handle_tensor_command

        def _live_unit(unit: str) -> None:
            from tanukura_bento.code_puppy.bento_editor import current_tensor_panel

            panel = current_tensor_panel()
            if panel is not None:
                panel.unit = unit

        return handle_tensor_command(rest, on_unit=_live_unit)

    if sub in SUBCOMMANDS:
        return dispatch_studio_subcommand(sub, rest)

    return f"狸 Unknown `/tanukura` subcommand {sub!r}. Run `/t help` for options or `/t` to open the TUI."
