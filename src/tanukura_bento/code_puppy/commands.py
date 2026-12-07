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


def format_help_overview() -> str:
    """Return the branded `狸 Tanukura · Bento` slash command overview (alphabetical)."""
    control_entries = sorted(
        (
            ("api", "  /t api [delete|invoke|list|scan <url>|show <id>]  External API capability scanner & translator (api-atlas)"),
            ("bento", "  /t bento [events|open|ports|status]  Inspect Bento peers or launch Web Hub (:8760)"),
            ("comfy", "  /t comfy [status|gen <prompt>|view [path]|outputs|nodes|start|stop]  ComfyUI ROM Genie runner & TUI Output Viewer"),
            ("dash", "  /t dash [--once]           Open live 2D Command Center Dashboard (or print snapshot with --once)"),
            ("disable", "  /t disable <id|all>        Disable a cartridge's LLM tools to save context tokens"),
            ("enable", "  /t enable <id|all>         Enable a cartridge's LLM tools & prompt (e.g. /t enable audio)"),
            ("manifest", "  /t manifest [group|search <q>|skim] [--json]  Grouped Tanukura tool manifest for instant skimming"),
            ("map", "  /t map <repo> [audit|callers <sym>|query <q>] [--json]  Native Rust Python repo-map & AST audit"),
            ("next", "  /t next <intent|id:step:outcome> [--resolve-code] [--json]  Route next tool & live code coordinates"),
            ("oauth", "  /t oauth [discover|login|logout|providers|refresh|scopes|status]  OAuth 2.0 discovery, scopes & OS vault via key-keep"),
            ("preset", "  /t preset <full|minimal|visual>  Switch active LLM cartridge loadout preset"),
            ("sandbox", "  /t sandbox [build|cleanup|doctor|run|stop ...]  Standalone rootless Podman Linux /sandbox (graceful SIGTERM)"),
            ("status", "  /t status                  Show cartridge loadout, token savings & Bento localhost health"),
            ("sync", "  /t sync                    Install/refresh all bento.* Universal Constructor tools"),
            ("tensor", "  /t tensor [models|plan|status|swap|temp c|f|unload]  Cluster & local GPU models (dry-run unless --execute)"),
            ("theme", "  /t theme [bg <id>|list|set <id>] Switch Japanese craft theme or Wagara background"),
            ("workflow", "  /t workflow <id> [--json]  Inspect exact steps, entrypoints & rollback rules for a workflow"),
            ("workflows", "  /t workflows [--json]      List canonical Tanukura tool-chaining workflows"),
        ),
        key=lambda item: item[0],
    )
    lines = [
        "狸 Tanukura · Bento Suite — Unified Control Center & Studio CLI",
        "  Triggers: /tanukura  |  /t  |  /狸",
        "",
        "Control Center & Agent Loadout:",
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
    """Format a complete text status report of cartridges, token budget, and Bento services."""
    cfg = load_config(puppy_home)
    summary = get_suite_token_summary(cfg, puppy_home)

    lines = [
        "狸 Tanukura · Bento Control Center Status",
        (
            f"Agent Loadout: {summary['active_cartridges']}/{summary['total_cartridges']} cartridges · "
            f"{summary['active_tools']}/{summary['total_tools']} native tools · "
            f"~{summary['active_tokens']:,} tok active (saving ~{summary['saved_tokens']:,} tok)"
        ),
        "",
        "Cartridges (toggle in `/t` TUI or via `/t enable <id>` / `/t disable <id>`):",
    ]
    for spec in CARTRIDGES:
        st = get_cartridge_stats(spec, cfg, puppy_home)
        badge = "[● ON ]" if st["enabled"] else "[○ OFF]"
        cmds = ", ".join(f"/t {c}" for c in spec.slash_commands)
        lines.append(
            f"  {badge} {spec.id:<16} ({st['tool_count']:>2} tools, ~{st['est_tokens']:>4} tok)  {cmds} — {spec.domain}"
        )

    if probe_bento:
        lines.append("")
        lines.append("Bento Localhost Control Plane (8760..8775):")
        for svc in probe_bento_services():
            state = f"ONLINE ({svc['latency_ms']}ms)" if svc["online"] else "offline"
            lines.append(f"  :{svc['port']}  {svc['app_id']:<16} {state:<18} {svc['url']}")
    return "\n".join(lines)


def handle_comfy_subcommand(args: Sequence[str]) -> str:
    """Handle `/t comfy [status|gen <prompt>|view [path]|outputs|nodes|start|stop]`."""
    from tanukura_bento.code_puppy.cartridge_runtime import _run_easel_comfyui
    from tanukura_bento.code_puppy.comfyui_bridge import (
        execute_comfyui_generation,
        get_comfyui_status,
        install_workflow_custom_nodes,
        list_generated_outputs,
        open_output_in_tui_viewer,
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
            else "  GPU: (worker offline)"
        )
        ac = st.get("active_cheat")
        cheat_line = (
            f"  ROM Genie: {ac['code']} · {ac['name']} [{ac['placement']}] ({ac['template_id']})"
            if isinstance(ac, dict)
            else "  ROM Genie: (none armed)"
        )
        cli = st.get("comfy_cli") or {}
        cli_line = (
            f"  comfy-cli: ● {cli.get('version') or 'installed'} ({cli.get('path')})"
            if cli.get("installed")
            else "  comfy-cli: ○ not installed (optional for `comfy node install-deps`)"
        )
        lines = [
            f"狸 ComfyUI Studio — {state}",
            gpu_line,
            cheat_line,
            cli_line,
        ]
        for a in st.get("model_audits") or []:
            lines.append(f"  Models: {a.get('summary', '')}")
        return "\n".join(lines)

    if sub in ("gen", "generate", "prompt", "run"):
        prompt_text = " ".join(rest).strip()
        if not prompt_text:
            return "Usage: /t comfy gen <prompt text>  (runs active ROM Genie Cheat Code & opens TUI Output Viewer)"
        res = execute_comfyui_generation(prompt_text, auto_open_viewer=True)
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
        "狸 ComfyUI Commands:\n"
        "  /t comfy status               Check live GPU worker, active ROM Genie Cheat Code & comfy-cli\n"
        "  /t comfy gen <prompt>         Generate with active Cheat Code & pull up in TUI Output Viewer\n"
        "  /t comfy view [file]          Open latest (or specific) generated image in TUI Output Viewer\n"
        "  /t comfy outputs              List recently generated ComfyUI outputs\n"
        "  /t comfy nodes [--execute]    Check/install custom nodes via comfy-cli\n"
        "  /t comfy start | stop         Start or stop the local RTX 5060 Ti ComfyUI worker"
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
