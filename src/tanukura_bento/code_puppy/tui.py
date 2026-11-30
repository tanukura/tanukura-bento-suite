"""Interactive 3-Box `Tab`-navigable TUI Control Center & Settings (`狸 Tanukura · Bento`)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import shlex
import textwrap
import time
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tanukura_bento.code_puppy.bento_editor import held_pax_screen
from tanukura_bento.code_puppy.bento_ui import (
    BORDER_ZINC,
    DEFAULT_LOOK_STYLE_ID,
    DEFAULT_RAIN_INTENSITY,
    DEFAULT_WAVE_COUNT,
    LOOK_STYLE_ORDER,
    LOOK_STYLES,
    RAIN_INTENSITY_ORDER,
    SHIPPO_RAIN_LEVELS,
    STATUS_GREEN,
    STATUS_GREY,
    STATUS_RED,
    STATUS_YELLOW,
    TEXT_SECONDARY,
    WAVE_COUNT_ORDER,
    compute_responsive_list_width,
    fg_hex,
    format_branded_heading,
    format_cartridge_row_label,
    format_fixed_footer_bar,
    format_icon_row_label,
    format_status_dot,
    get_active_background_id,
    get_active_look_id,
    get_active_look_style,
    get_active_theme,
    paint,
    render_appearance_bento_card,
    render_bento_header_box,
)
from tanukura_bento.code_puppy.catalog import (
    CARTRIDGE_BY_ID,
    CARTRIDGES,
    SUBCOMMANDS,
    TOKEN_CEILING_CHOICES,
    CartridgeSpec,
    apply_loadout_preset,
    create_or_update_custom_preset,
    create_or_update_custom_theme,
    delete_custom_preset,
    delete_custom_theme,
    get_cartridge_stats,
    get_suite_token_summary,
    launch_or_open_bento_hub,
    list_all_themes,
    list_look_styles,
    list_ordered_presets,
    list_wagara_backgrounds,
    load_config,
    probe_bento_services,
    read_recent_bento_events,
    reload_active_puppy_agent,
    reorder_preset,
    set_active_background_style,
    set_active_theme,
    set_look_style,
    sync_all_cartridges_to_uc,
    sync_appearance_from_config,
    toggle_cartridge,
    update_suite_setting,
)
from tanukura_bento.code_puppy.commands import dispatch_studio_subcommand, handle_bento_subcommand
from tanukura_bento.code_puppy.standards_view import (
    render_formatted_standards,
    render_highlighted_json,
)
from tanukura_bento.code_puppy.themes import (
    DEFAULT_BACKGROUND_ID,
    DEFAULT_THEME_ID,
    WAGARA_BACKGROUNDS,
    BentoTheme,
    build_custom_theme_from_dict,
    normalize_hex_color,
)
from tanukura_bento.code_puppy.vt_tui import (
    BentoMenu,
    BentoMenuItem,
    BentoMenuResult,
    BentoPager,
    BentoPagerResult,
    BentoSection,
    BentoSectionMenu,
    BentoTextInput,
    BentoTextInputResult,
    bento_terminal_session,
    get_terminal_size,
)

_ACT_TOGGLE = "__toggle__"
_ACT_STANDARDS = "__standards__"
_ACT_SETTINGS = "__settings__"
_ACT_THEMES = "__themes__"
_ACT_DASHBOARD = "__dashboard__"
_ACT_WEB = "__web__"
_ACT_BACK = "__back__"
_ACT_EXIT_ALL = "__exit_all__"
_ACT_NEW_PRESET = "__new_preset__"
_ACT_MOVE_UP = "__move_up__"
_ACT_MOVE_DOWN = "__move_down__"
_ACT_DELETE_PRESET = "__delete_preset__"
_ACT_NEW_THEME = "__new_theme__"
_ACT_EDIT_THEME = "__edit_theme__"
_ACT_DELETE_THEME = "__delete_theme__"

_SLOTS_ROOT_CARTRIDGE = frozenset({"tab", "move", "select", "toggle", "standards", "settings", "web", "exit"})
_SLOTS_ROOT_FUNCTIONS = frozenset({"tab", "move", "select", "settings", "web", "exit"})
_SLOTS_ROOT_PRESETS = frozenset({"tab", "move", "select", "toggle", "settings", "web", "exit"})
_SLOTS_STUDIO_MENU = frozenset({"move", "select", "toggle", "standards", "back", "exit"})
_SLOTS_SETTINGS_PRESETS = frozenset({"tab", "move", "select", "back", "exit"})
_SLOTS_SETTINGS_ENV = frozenset({"tab", "move", "select", "toggle", "back", "exit"})
_SLOTS_THEME_STUDIO = frozenset({"tab", "move", "select", "toggle", "back", "exit"})
_SLOTS_CHECKLIST = frozenset({"move", "select", "toggle", "back", "exit"})
_SLOTS_TEXT_INPUT = frozenset({"select", "back", "exit"})
_SLOTS_PAGER_PLAIN = frozenset({"move", "back", "exit"})
_SLOTS_PAGER_JSON_TOGGLE = frozenset({"move", "json", "back", "exit"})


@dataclass
class ControlCenterResult:
    """Result summary emitted after the TUI session closes."""

    loadout_changed: bool = False
    messages: list[tuple[str, str]] = field(default_factory=list)


def _current_terminal_cols(size_override: Callable[[], tuple[int, int]] | None = None) -> int:
    if callable(size_override):
        try:
            return int(size_override()[0])
        except Exception:
            pass
    return get_terminal_size()[0]


def _border_color_for_health(health: str) -> str:
    if health == "ok":
        return STATUS_GREEN
    if health == "warning":
        return STATUS_YELLOW
    if health == "error":
        return STATUS_RED
    return BORDER_ZINC


def _main_section_for_item(item: BentoMenuItem | None, sec_idx: int) -> tuple[str, Collection[str]]:
    val = getattr(item, "value", None) if item is not None else None
    if isinstance(val, tuple) and len(val) == 2 and val[0] in (
        _ACT_TOGGLE,
        _ACT_STANDARDS,
        _ACT_SETTINGS,
        _ACT_THEMES,
        _ACT_DASHBOARD,
        _ACT_WEB,
        _ACT_EXIT_ALL,
    ):
        val = val[1]
    if isinstance(val, tuple) and len(val) == 2:
        kind, target = val
        if kind == "cartridge":
            spec = CARTRIDGE_BY_ID.get(target)
            return (f"Cartridge · {spec.name}" if spec else "Cartridge", _SLOTS_ROOT_CARTRIDGE)
        if kind == "function":
            labels = {
                "open_dashboard": "Functions · Command Center",
                "bento_web": "Functions · Web Hub",
                "bento_services": "Functions · Bento Mesh",
                "sync_uc": "Functions · UC Sync",
                "open_themes": "Functions · Theme Studio",
                "open_settings": "Functions · Settings",
            }
            return (labels.get(str(target), "Functions"), _SLOTS_ROOT_FUNCTIONS)
        if kind == "preset":
            return (f"Preset · {target}", _SLOTS_ROOT_PRESETS)
    fallback_slots = (_SLOTS_ROOT_CARTRIDGE, _SLOTS_ROOT_FUNCTIONS, _SLOTS_ROOT_PRESETS)
    return ("Control Center", fallback_slots[min(sec_idx, 2)])


def _render_token_meter_lines(summary: dict[str, Any]) -> list[str]:
    thm = get_active_theme()
    tok_str = f"~{summary['active_tokens']:,} tok active (saving ~{summary['saved_tokens']:,} tok)"
    ceiling = summary.get("token_ceiling", 0)
    if summary.get("over_ceiling"):
        budget_line = (
            f"  {paint(STATUS_YELLOW, '●')} Token Budget : "
            f"{paint(STATUS_YELLOW, f'{tok_str} [OVER {ceiling:,} CAP]')}"
        )
    elif ceiling > 0:
        budget_line = f"  Token Budget : {tok_str} · cap {ceiling:,}"
    else:
        budget_line = f"  Token Budget : {tok_str}"
    return [
        paint(thm.cream, "Context Loadout Meter:", bold=True),
        (
            f"  Suite Active : {summary['active_cartridges']}/{summary['total_cartridges']} cartridges · "
            f"{summary['active_tools']}/{summary['total_tools']} tools"
        ),
        budget_line,
    ]


def render_cartridge_preview(
    spec: CartridgeSpec,
    cfg: dict[str, Any],
    puppy_home: Path | None = None,
) -> str:
    """Render the right-hand Hanko preview pane for a Tanukura cartridge."""
    thm = get_active_theme()
    st = get_cartridge_stats(spec, cfg, puppy_home)
    summary = get_suite_token_summary(cfg, puppy_home)
    health = st["health"]

    lines = render_bento_header_box(
        "TANUKURA · BENTO CARTRIDGE",
        spec.name,
        spec.cli_alias,
        border_color=_border_color_for_health(health),
    )

    dot = format_status_dot(health)
    if health == "ok":
        tube_state = f"{dot} {paint(STATUS_GREEN, 'ACTIVE · HEALTHY', bold=True)}"
    elif health == "warning":
        tube_state = f"{dot} {paint(STATUS_YELLOW, 'ACTIVE · ISSUE DETECTED', bold=True)}"
    elif health == "error":
        tube_state = f"{dot} {paint(STATUS_RED, 'ACTIVE · NOT WORKING', bold=True)}"
    else:
        tube_state = f"{dot} {paint(STATUS_GREY, 'STANDBY (0 LLM tokens · CLI ready)')}"

    uc_str = (
        paint(thm.focus, f"Synced ({', '.join(spec.uc_files)})")
        if st["uc_synced"]
        else paint(STATUS_YELLOW, "Not synced (run Sync UC in Functions)")
    )

    lines.extend(
        [
            f"{paint(TEXT_SECONDARY, 'Tube State :')} {tube_state}",
            f"{paint(TEXT_SECONDARY, 'UC Bento   :')} {uc_str}",
        ]
    )
    if st["issues"]:
        issue_color = STATUS_RED if health == "error" else STATUS_YELLOW
        for issue in st["issues"]:
            lines.append(paint(issue_color, f"  ! {issue}"))

    lines.extend(["", *_render_token_meter_lines(summary)])
    lines.append(f"  This Module  : {st['tool_count']} native tools (~{st['est_tokens']:,} tok)")
    lines.extend(["", paint(thm.cream, "Slash CLI (always active):", bold=True)])
    for cmd_name in spec.slash_commands:
        sub_spec = SUBCOMMANDS[cmd_name]
        acts = "|".join(a.name for a in sub_spec.actions)
        lines.append(paint(thm.focus, f"  /t {cmd_name} <{acts}>"))

    lines.extend(["", paint(thm.cream, "Domain & Governing Standards:", bold=True)])
    lines.append(f"  {spec.domain}")
    for w in textwrap.wrap(spec.standards_summary, width=52):
        lines.append(paint(TEXT_SECONDARY, f"  {w}"))

    lines.extend(["", paint(thm.cream, "Closed-Loop Visual Feedback:", bold=True)])
    for w in textwrap.wrap(spec.visual_feedback, width=52):
        lines.append(paint(TEXT_SECONDARY, f"  {w}"))

    if st["tool_names"]:
        lines.extend(["", paint(thm.cream, f"Agent Tools ({st['tool_count']}):", bold=True)])
        for t_name in st["tool_names"][:6]:
            lines.append(paint(STATUS_GREY, f"  • {t_name}"))
        if len(st["tool_names"]) > 6:
            lines.append(paint(STATUS_GREY, f"  • ... +{len(st['tool_names']) - 6} more"))

    return "\n".join(lines)


def render_platform_preview(
    row_kind: str,
    bento_cache: list[dict[str, Any]],
    cfg: dict[str, Any],
    puppy_home: Path | None = None,
    *,
    card_width: int = 66,
) -> str:
    """Render the right-hand preview pane for Functions and Presets."""
    thm = get_active_theme()
    summary = get_suite_token_summary(cfg, puppy_home)
    any_online = any(s["online"] for s in bento_cache)

    if row_kind == "open_themes":
        bg_id = get_active_background_id()
        bg_spec = WAGARA_BACKGROUNDS.get(bg_id, WAGARA_BACKGROUNDS[DEFAULT_BACKGROUND_ID])
        card_lines = render_appearance_bento_card(
            thm,
            bg_spec,
            card_width=card_width,
            card_height=42,
            is_active=True,
            is_default=(thm.id == DEFAULT_THEME_ID and bg_spec.id == DEFAULT_BACKGROUND_ID),
            focus_mode="theme",
        )
        return "\n".join(card_lines)

    if row_kind.startswith("preset:"):
        preset_id = row_kind.split(":", 1)[1]
        ordered = list_ordered_presets(cfg, puppy_home)
        p_meta = next((p for p in ordered if p["id"] == preset_id), None)
        p_title = p_meta["name"] if p_meta else preset_id
        badge = "BUILT-IN" if (p_meta and p_meta["builtin"]) else "CUSTOM"
        lines = render_bento_header_box(
            "TANUKURA · LOADOUT PRESET",
            p_title,
            badge,
            border_color=thm.secondary,
        )
        lines.extend(_render_token_meter_lines(summary))
        if p_meta:
            lines.extend(["", paint(thm.cream, f"Preset Summary ({p_meta['tool_count']} tools · ~{p_meta['est_tokens']:,} tok):", bold=True)])
            for w in textwrap.wrap(p_meta["description"], width=50):
                lines.append(paint(TEXT_SECONDARY, f"  {w}"))
            lines.extend(["", paint(thm.cream, "Cartridges Enabled by Preset:", bold=True)])
            if not p_meta["cartridges"]:
                lines.append(paint(STATUS_GREY, "  ○ None (0 LLM context tokens; all /t CLI tools stay ready)"))
            else:
                for cid in p_meta["cartridges"]:
                    c_spec = CARTRIDGE_BY_ID[cid]
                    lines.append(
                        f"  {format_status_dot('ok')} {paint(thm.primary, '狸')} "
                        f"{paint(thm.cream, c_spec.name)} {paint(STATUS_GREY, f'({cid})')}"
                    )
        lines.extend(
            [
                "",
                paint(thm.secondary, f"◆ Enter / Space: Apply '{p_title}' loadout"),
                paint(STATUS_GREY, "  Press 'i' to add, edit, or reorder presets in Settings"),
            ]
        )
        return "\n".join(lines)

    lines = render_bento_header_box(
        "TANUKURA · BENTO PLATFORM",
        "Local-First AI Control Plane",
        "v0.0.1",
        border_color=STATUS_GREEN if any_online else BORDER_ZINC,
    )
    lines.extend([*_render_token_meter_lines(summary), ""])

    if row_kind in ("bento_web", "bento_services"):
        lines.append(paint(thm.cream, "Bento Localhost Mesh (8760..8775):", bold=True))
        for svc in bento_cache:
            if svc["online"]:
                svc_health = "warning" if svc["latency_ms"] > 500 else "ok"
                svc_dot = format_status_dot(svc_health)
                svc_col = STATUS_YELLOW if svc_health == "warning" else STATUS_GREEN
                online_txt = f"ONLINE ({svc['latency_ms']}ms)"
                badge = f"{svc_dot} {paint(svc_col, online_txt)}"
            else:
                badge = f"{format_status_dot('off')} {paint(STATUS_GREY, 'offline')}"
            lines.append(f"  :{svc['port']}  {svc['app_id']:<15} {badge}")

        events = read_recent_bento_events(limit=5)
        lines.extend(["", paint(thm.cream, "Recent BentoEventBus Activity:", bold=True)])
        if not events:
            lines.append(paint(STATUS_GREY, "  No events recorded yet in events.db."))
        else:
            for ev in events:
                ts = ev["timestamp"][11:19] if len(ev["timestamp"]) >= 19 else ev["timestamp"]
                lines.append(paint(TEXT_SECONDARY, f"  [{ts}] {ev['topic']} <- {ev['source_app']}"))

        hub_port = cfg.get("settings", {}).get("bento_hub_port", 8760)
        lines.extend(
            [
                "",
                paint(
                    thm.action if row_kind == "bento_web" else thm.focus,
                    f"▸ Enter / w: Launch & open Bento Web GUI (http://127.0.0.1:{hub_port})"
                    if row_kind == "bento_web"
                    else "≡ Enter: Open full Bento Services, Ports & Event Bus viewer",
                ),
            ]
        )
        return "\n".join(lines)

    if row_kind == "sync_uc":
        from tanukura_bento.installer import inspect_harness_installations

        audit = inspect_harness_installations(puppy_home=puppy_home)
        rt = audit["runtime"]
        lines.extend(
            [
                paint(thm.cream, "Multi-Harness & Runtime Synchronization:", bold=True),
                paint(
                    TEXT_SECONDARY,
                    f"  Runtime ABI : Python {rt['runtime_abi']} ({rt['source']}) · host {rt['host_abi']}",
                ),
            ]
        )
        for h_item in audit["harnesses"]:
            if not h_item["detected_on_system"] and not h_item["installed"]:
                continue
            h_dot = format_status_dot("ok" if h_item["installed"] else "off")
            h_state = paint(STATUS_GREEN, "installed") if h_item["installed"] else paint(STATUS_YELLOW, "detected (not yet wired)")
            lines.append(f"  {h_dot} {h_item['harness']:<13} {h_state}")
        lines.extend(
            [
                "",
                paint(thm.action, "↻ Enter: Sync `bento mcp`, skills & UC wrappers across detected harnesses"),
            ]
        )
        return "\n".join(lines)

    if row_kind == "open_dashboard":
        online_cnt = sum(1 for s in bento_cache if s["online"])
        lines.extend(
            [
                paint(thm.cream, "2D Command Center Dashboard ('d' or '/t dash'):", bold=True),
                paint(TEXT_SECONDARY, "  • View 1 (監視) : KPI Strip · Token Trajectory · Meters · Cartridges · Event Tail"),
                paint(TEXT_SECONDARY, f"  • View 2 (構成) : Bento Mesh ({online_cnt}/{len(bento_cache)} online) · AI Harness Matrix"),
                paint(TEXT_SECONDARY, "  • Live Controls : Tab tile · Space toggle · z zoom · p pause · r refresh · t look"),
                "",
                paint(thm.primary, "◈ Enter / d: Launch Live Command Center Dashboard in this terminal", bold=True),
            ]
        )
        return "\n".join(lines)

    if row_kind == "open_settings":
        ordered = list_ordered_presets(cfg, puppy_home)
        custom_cnt = sum(1 for p in ordered if not p["builtin"])
        lines.extend(
            [
                paint(thm.cream, "Settings & Preset Studio ('i'):", bold=True),
                paint(TEXT_SECONDARY, f"  • Configured Presets : {len(ordered)} ({custom_cnt} custom, 3 protected built-ins)"),
                paint(TEXT_SECONDARY, f"  • Active Appearance  : {thm.kanji} {thm.name} · {get_active_background_id()}"),
                paint(TEXT_SECONDARY, f"  • Startup Loadout    : {cfg.get('settings', {}).get('startup_preset', 'remember_last')}"),
                paint(TEXT_SECONDARY, f"  • Token Ceiling      : {cfg.get('settings', {}).get('token_budget_ceiling', 4000) or 'Off'}"),
                paint(TEXT_SECONDARY, f"  • Standards View     : {cfg.get('settings', {}).get('standards_default_view', 'formatted')}"),
                "",
                paint(thm.action, "▸ Enter / i: Open Settings & Custom Preset Builder"),
                paint(thm.secondary, "◆ Press 't' anytime to open Theme & Wagara Bento Card Studio"),
            ]
        )
        return "\n".join(lines)

    return "\n".join(lines)


def build_tanukura_menu(
    cfg: dict[str, Any],
    bento_cache: list[dict[str, Any]],
    *,
    puppy_home: Path | None = None,
    initial_index: int = 0,
    initial_section: int = 0,
    initial_cursors: list[int] | None = None,
    clock: Callable[[], float] = time.monotonic,
    **overrides: Any,
) -> BentoSectionMenu:
    """Build the 3-container `Tab`-navigable `狸 Tanukura · Bento Control Center`."""
    thm, bg_spec = sync_appearance_from_config(cfg)

    cartridge_items: list[BentoMenuItem] = []
    for spec in CARTRIDGES:
        st = get_cartridge_stats(spec, cfg, puppy_home)
        cmds = ", ".join(f"/t {c}" for c in spec.slash_commands)
        cartridge_items.append(
            BentoMenuItem(
                format_cartridge_row_label(spec.name, st["health"]),
                value=("cartridge", spec.id),
                description=f"{cmds} · {spec.domain}",
            )
        )

    hub_port = cfg.get("settings", {}).get("bento_hub_port", 8760)
    hub_online = any(s["app_id"] == "bento-hub" and s["online"] for s in bento_cache)
    hub_tag = f"ONLINE :{hub_port}" if hub_online else f"launch :{hub_port}"
    function_items: list[BentoMenuItem] = [
        BentoMenuItem(
            format_icon_row_label("◈", thm.primary, "Command Center Dashboard"),
            value=("function", "open_dashboard"),
            description="Live 2D telemetry, token gauges, mesh & harnesses ('d')",
        ),
        BentoMenuItem(
            format_icon_row_label("▸", thm.action, f"Bento Web Hub GUI ({hub_tag})"),
            value=("function", "bento_web"),
            description="Launch/open web control plane",
        ),
        BentoMenuItem(
            format_icon_row_label("≡", thm.focus, "Bento Services & Event Bus"),
            value=("function", "bento_services"),
            description="Inspect :8760..:8775 & events.db",
        ),
        BentoMenuItem(
            format_icon_row_label("↻", thm.action, "Sync Harnesses, MCP & UC Tools"),
            value=("function", "sync_uc"),
            description="Wire detected harnesses & bento.*",
        ),
        BentoMenuItem(
            format_icon_row_label(
                "彩",
                thm.primary,
                f"Theme, Look & Wagara Studio ({get_active_look_style().kanji}·{thm.kanji}·{bg_spec.kanji})",
            ),
            value=("function", "open_themes"),
            description="Look modes (Bento/Urushi/Wagara/Shōji), themes & shaders ('t')",
        ),
        BentoMenuItem(
            format_icon_row_label("▸", thm.action, "Settings & Custom Presets"),
            value=("function", "open_settings"),
            description="Manage presets, order & suite prefs (or 'i')",
        ),
    ]

    preset_items: list[BentoMenuItem] = []
    for p in list_ordered_presets(cfg, puppy_home):
        preset_items.append(
            BentoMenuItem(
                format_icon_row_label("◆", thm.secondary, f"Preset: {p['name']}"),
                value=("preset", p["id"]),
                description=p["description"],
            )
        )

    sections = [
        BentoSection("薬莢", "BENTO CARTRIDGES", cartridge_items),
        BentoSection("関数", "FUNCTIONS", function_items),
        BentoSection("初期設定", "PRESETS", preset_items),
    ]

    size_fn = overrides.pop("size", None)
    output_stream = overrides.pop("output", None)
    key_src = overrides.pop("key_source", None)
    overrides.pop("alt_screen", None)
    cols = _current_terminal_cols(size_fn)
    responsive_width = overrides.pop("list_width", compute_responsive_list_width(cols))
    right_card_w = max(50, min(68, cols - responsive_width - 8))

    def _preview(item: BentoMenuItem, _sec_idx: int) -> str:
        val = item.value
        if isinstance(val, tuple) and len(val) == 2 and val[0] in (
            _ACT_TOGGLE,
            _ACT_STANDARDS,
            _ACT_SETTINGS,
            _ACT_THEMES,
            _ACT_DASHBOARD,
            _ACT_WEB,
            _ACT_EXIT_ALL,
        ):
            val = val[1]
        if isinstance(val, tuple) and len(val) == 2:
            kind, target = val
            if kind == "cartridge":
                return render_cartridge_preview(CARTRIDGE_BY_ID[target], cfg, puppy_home)
            if kind == "function":
                return render_platform_preview(
                    str(target),
                    bento_cache,
                    cfg,
                    puppy_home,
                    card_width=right_card_w,
                )
            if kind == "preset":
                return render_platform_preview(
                    f"preset:{target}",
                    bento_cache,
                    cfg,
                    puppy_home,
                    card_width=right_card_w,
                )
        return format_branded_heading("Tanukura · Bento")

    def _hotkey(sentinel: str) -> Callable[[BentoSectionMenu, BentoMenuItem], BentoMenuResult]:
        def _handler(_menu: BentoSectionMenu, item: BentoMenuItem) -> BentoMenuResult:
            return BentoMenuResult(item=BentoMenuItem("", value=(sentinel, item.value)))

        return _handler

    def _footer(item: BentoMenuItem | None, sec_idx: int, elapsed: float) -> str:
        sec_name, slots = _main_section_for_item(item, sec_idx)
        return format_fixed_footer_bar(sec_name, slots, elapsed_sec=elapsed)

    cursors = list(initial_cursors) if initial_cursors is not None else [initial_index, 0, 0]

    return BentoSectionMenu(
        format_branded_heading("Tanukura · Bento Control Center"),
        sections,
        footer_fn=_footer,
        list_width=responsive_width,
        initial_section=initial_section,
        initial_cursors=cursors,
        preview=_preview,
        key_handlers={
            " ": _hotkey(_ACT_TOGGLE),
            "e": _hotkey(_ACT_TOGGLE),
            "s": _hotkey(_ACT_STANDARDS),
            "i": _hotkey(_ACT_SETTINGS),
            "t": _hotkey(_ACT_THEMES),
            "d": _hotkey(_ACT_DASHBOARD),
            "w": _hotkey(_ACT_WEB),
            "q": lambda _m, _it: BentoMenuResult(cancelled=True),
            "ctrl-q": lambda _m, _it: BentoMenuResult(cancelled=True),
        },
        output=output_stream,
        key_source=key_src,
        size=size_fn,
        clock=clock,
    )


def _is_json_document(text: str) -> bool:
    stripped = text.strip()
    if not stripped or stripped[0] not in ("{", "["):
        return False
    try:
        json.loads(stripped)
        return True
    except Exception:
        return False


def _show_pager(
    section_label: str,
    heading_text: str,
    content: str,
    *,
    parent_name: str = "Control Center",
    is_standards: bool = False,
    cartridge_name: str = "",
    puppy_home: Path | None = None,
    clock: Callable[[], float] = time.monotonic,
    **overrides: Any,
) -> bool:
    """Display scrollable `BentoPager` (with Formatted <-> `j` Raw JSON toggle for standards/JSON!)."""
    del parent_name
    overrides.pop("alt_screen", None)
    size_fn = overrides.pop("size", None)
    cols = _current_terminal_cols(size_fn)

    has_json_toggle = is_standards or _is_json_document(content)
    json_lines: list[str] | None = None
    start_in_json = False

    if has_json_toggle:
        cfg = load_config(puppy_home)
        start_in_json = bool(is_standards and cfg.get("settings", {}).get("standards_default_view") == "json")
        formatted_lines = render_formatted_standards(
            cartridge_name or heading_text,
            content,
            width=max(56, cols - 6),
        )
        json_lines = render_highlighted_json(cartridge_name or heading_text, content)
    else:
        formatted_lines = content.splitlines() or ["(empty)"]

    active_slots = _SLOTS_PAGER_JSON_TOGGLE if has_json_toggle else _SLOTS_PAGER_PLAIN

    def _footer(elapsed: float, in_json: bool) -> str:
        lbl = f"{section_label} (JSON)" if (has_json_toggle and in_json) else section_label
        return format_fixed_footer_bar(lbl, active_slots, elapsed_sec=elapsed)

    res = BentoPager(
        format_branded_heading(heading_text),
        formatted_lines,
        json_lines=json_lines,
        start_in_json=start_in_json,
        footer_fn=_footer,
        key_handlers={
            "x": lambda _p: BentoPagerResult(key=_ACT_EXIT_ALL),
            "ctrl-q": lambda _p: BentoPagerResult(key=_ACT_EXIT_ALL),
        },
        output=overrides.pop("output", None),
        key_source=overrides.pop("key_source", None),
        size=size_fn,
        clock=clock,
    ).run()
    return res.key == _ACT_EXIT_ALL


def _prompt_args(
    cartridge_name: str,
    command_title: str,
    placeholder: str,
    *,
    initial: str = "",
    clock: Callable[[], float] = time.monotonic,
    **overrides: Any,
) -> tuple[str | None, bool]:
    overrides.pop("alt_screen", None)
    sec_label = f"Input · {cartridge_name}"
    res = BentoTextInput(
        format_branded_heading(f"{cartridge_name} · {command_title}"),
        footer_fn=lambda elapsed: format_fixed_footer_bar(sec_label, _SLOTS_TEXT_INPUT, elapsed_sec=elapsed),
        initial=initial,
        placeholder=placeholder,
        key_handlers={
            "ctrl-q": lambda _ti: BentoTextInputResult(cancelled=True, key=_ACT_EXIT_ALL),
        },
        output=overrides.pop("output", None),
        key_source=overrides.pop("key_source", None),
        size=overrides.pop("size", None),
        clock=clock,
    ).run()
    if res.key == _ACT_EXIT_ALL:
        return None, True
    if res.cancelled:
        return None, False
    return (res.value or "").strip(), False


def _run_preset_cartridge_checklist(
    preset_name: str,
    initial_cartridges: Sequence[str],
    *,
    preset_id: str | None = None,
    puppy_home: Path | None = None,
) -> bool:
    """Interactive checklist (`Space` toggles cartridges, `Enter` saves custom preset); returns `exit_all`."""
    selected_ids = set(initial_cartridges)
    cursor = 0

    while True:
        thm = get_active_theme()
        items: list[BentoMenuItem] = []
        for spec in CARTRIDGES:
            on = spec.id in selected_ids
            items.append(
                BentoMenuItem(
                    format_cartridge_row_label(spec.name, "ok" if on else "off"),
                    value=("flip", spec.id),
                    description=spec.domain,
                )
            )
        items.append(
            BentoMenuItem(
                format_icon_row_label("▸", STATUS_GREEN, f"Save Preset '{preset_name}'"),
                value=("save", ""),
                description=f"Save with {len(selected_ids)} active cartridges",
            )
        )
        items.append(
            BentoMenuItem(
                format_icon_row_label("←", thm.focus, "Cancel"),
                value=("cancel", ""),
                description="Discard changes and return to Settings",
            )
        )

        snap_sel = frozenset(selected_ids)

        def _preview(_it: BentoMenuItem, _sel: frozenset[str] = snap_sel, _thm: BentoTheme = thm) -> str:
            lines = render_bento_header_box(
                "CUSTOM PRESET BUILDER",
                preset_name,
                f"{len(_sel)}/8 ON",
                border_color=_thm.secondary,
            )
            lines.extend(
                [
                    paint(_thm.cream, "Instructions:", bold=True),
                    paint(TEXT_SECONDARY, "  • Press Space to include/exclude cartridges"),
                    paint(TEXT_SECONDARY, "  • Press Enter on 'Save Preset' (or press 's') to save"),
                    paint(TEXT_SECONDARY, "  • Press Esc to cancel"),
                    "",
                    paint(_thm.cream, "Included Cartridges:", bold=True),
                ]
            )
            if not _sel:
                lines.append(paint(STATUS_GREY, "  ○ None selected (0 LLM tokens)"))
            else:
                for c in CARTRIDGES:
                    if c.id in _sel:
                        lines.append(f"  {format_status_dot('ok')} {paint(_thm.primary, '狸')} {paint(_thm.cream, c.name)}")
            return "\n".join(lines)

        cols = _current_terminal_cols()
        picker = BentoMenu(
            format_branded_heading(f"Define Preset · {preset_name}"),
            items,
            box_kanji="選択",
            box_heading="SELECT CARTRIDGES FOR PRESET",
            footer_fn=lambda _it, el: format_fixed_footer_bar(f"Preset · {preset_name}", _SLOTS_CHECKLIST, elapsed_sec=el),
            list_width=compute_responsive_list_width(cols),
            initial_index=cursor,
            preview=_preview,
            key_handlers={
                " ": lambda _m, it: BentoMenuResult(item=BentoMenuItem("", value=("space_flip", it.value))),
                "s": lambda _m, _it: BentoMenuResult(item=BentoMenuItem("", value=("save", ""))),
                "ctrl-q": lambda _m, _it: BentoMenuResult(item=BentoMenuItem("", value=(_ACT_EXIT_ALL, ""))),
            },
        )
        res = picker.run()
        cursor = res.cursor_index
        if res.cancelled or res.item is None:
            return False

        val = res.item.value
        if val[0] == _ACT_EXIT_ALL:
            return True
        if val[0] == "cancel":
            return False
        if val[0] == "space_flip":
            inner = val[1]
            if isinstance(inner, tuple) and inner[0] == "flip":
                cid = inner[1]
                if cid in selected_ids:
                    selected_ids.remove(cid)
                else:
                    selected_ids.add(cid)
            continue
        if val[0] == "flip":
            cid = val[1]
            if cid in selected_ids:
                selected_ids.remove(cid)
            else:
                selected_ids.add(cid)
            continue
        if val[0] == "save":
            ordered_sel = [c.id for c in CARTRIDGES if c.id in selected_ids]
            create_or_update_custom_preset(
                preset_name,
                ordered_sel,
                preset_id=preset_id,
                puppy_home=puppy_home,
            )
            return False


def _run_custom_theme_editor(
    theme_name: str,
    *,
    base_theme: BentoTheme | None = None,
    theme_id: str | None = None,
    puppy_home: Path | None = None,
    **overrides: Any,
) -> tuple[BentoTheme | None, bool]:
    """Interactive Custom Theme Builder with live 42-line Bento Card preview on the right pane."""
    seed = base_theme or get_active_theme()
    draft: dict[str, str] = {
        "name": theme_name.strip() or "Custom Craft Theme",
        "kanji": seed.kanji if theme_id else "自定",
        "primary": seed.primary,
        "cream": seed.cream,
        "secondary": seed.secondary,
        "focus": seed.focus,
        "action": seed.action,
        "canvas_grey": seed.canvas_grey,
    }
    cursor = 0
    err_notice = ""

    size_fn = overrides.get("size")
    out_stream = overrides.get("output")
    key_src = overrides.get("key_source")

    slot_specs = (
        ("name", "Theme Name", "Display title in Theme Studio"),
        ("kanji", "Kanji Seal (2 chars)", "2-kanji hanko crest"),
        ("primary", "Primary Frame & Seal", "Structural lines, active Bento & 狸 seal"),
        ("cream", "Washi Heading Cream", "Header, active titles & keycaps"),
        ("secondary", "Preset Accent", "Preset diamonds & highlights"),
        ("focus", "Focus Pointer", "Active row '>' & focus badges"),
        ("action", "Action Icon", "Function & action glyphs"),
        ("canvas_grey", "Wagara Canvas Tint", "Open-space background pattern shade"),
    )

    while True:
        preview_theme = build_custom_theme_from_dict(theme_id or "draft-custom", draft)
        bg_spec = WAGARA_BACKGROUNDS.get(get_active_background_id(), WAGARA_BACKGROUNDS[DEFAULT_BACKGROUND_ID])

        items: list[BentoMenuItem] = []
        for field_key, label_txt, desc_txt in slot_specs:
            cur_val = draft[field_key]
            swatch = f"{fg_hex(cur_val)}██\x1b[0m " if cur_val.startswith("#") and len(cur_val) == 7 else "✎  "
            items.append(
                BentoMenuItem(
                    f"{swatch}{paint(preview_theme.cream, f'{label_txt}:')} {paint(TEXT_SECONDARY, cur_val)}",
                    value=("edit_field", field_key, label_txt),
                    description=desc_txt,
                )
            )
        items.append(
            BentoMenuItem(
                format_icon_row_label("▸", STATUS_GREEN, f"Save & Activate '{draft['name']}'"),
                value=("save", "", ""),
                description="Persist custom palette & apply live ('s')",
            )
        )
        items.append(
            BentoMenuItem(
                format_icon_row_label("←", preview_theme.focus, "Cancel"),
                value=("cancel", "", ""),
                description="Discard draft and return to Theme Studio",
            )
        )

        cols = _current_terminal_cols(size_fn)
        lw = compute_responsive_list_width(cols)
        card_w = max(50, min(68, cols - lw - 8))

        def _preview(_it: BentoMenuItem, _pt: BentoTheme = preview_theme, _bg: Any = bg_spec, _err: str = err_notice, _cw: int = card_w) -> str:
            card = render_appearance_bento_card(
                _pt,
                _bg,
                card_width=_cw,
                card_height=42,
                is_active=False,
                is_default=False,
                focus_mode="theme",
            )
            if _err:
                return f"{paint(STATUS_YELLOW, f'  ! {_err}')}\n" + "\n".join(card)
            return "\n".join(card)

        editor = BentoMenu(
            format_branded_heading(f"Custom Theme Builder · {draft['name']}"),
            items,
            box_kanji="調色",
            box_heading="CUSTOM PALETTE SLOTS (#RRGGBB)",
            footer_fn=lambda _it, el: format_fixed_footer_bar("Theme · Custom Builder", _SLOTS_CHECKLIST, elapsed_sec=el),
            list_width=lw,
            initial_index=min(cursor, len(items) - 1),
            preview=_preview,
            key_handlers={
                "s": lambda _m, _it: BentoMenuResult(item=BentoMenuItem("", value=("save", "", ""))),
                "ctrl-q": lambda _m, _it: BentoMenuResult(item=BentoMenuItem("", value=(_ACT_EXIT_ALL, "", ""))),
            },
            output=out_stream,
            key_source=key_src,
            size=size_fn,
        )
        res = editor.run()
        cursor = res.cursor_index
        err_notice = ""

        if res.cancelled or res.item is None:
            return None, False

        act, f_key, f_lbl = res.item.value
        if act == _ACT_EXIT_ALL:
            return None, True
        if act == "cancel":
            return None, False
        if act == "edit_field":
            raw_in, exit_all = _prompt_args(
                "Custom Theme",
                f"{f_lbl} ({'hex #RRGGBB' if f_key not in ('name', 'kanji') else 'text'})",
                draft[f_key],
                initial=draft[f_key],
                size=size_fn,
                output=out_stream,
                key_source=key_src,
            )
            if exit_all:
                return None, True
            if raw_in:
                if f_key in ("name", "kanji"):
                    draft[f_key] = raw_in[:24] if f_key == "name" else raw_in[:4]
                else:
                    try:
                        draft[f_key] = normalize_hex_color(raw_in)
                    except ValueError as exc:
                        err_notice = str(exc)
            continue
        if act == "save":
            saved = create_or_update_custom_theme(
                draft["name"],
                primary=draft["primary"],
                cream=draft["cream"],
                secondary=draft["secondary"],
                focus=draft["focus"],
                action=draft["action"],
                canvas_grey=draft["canvas_grey"],
                kanji=draft["kanji"],
                theme_id=theme_id,
                activate=True,
                puppy_home=puppy_home,
            )
            return saved, False


def run_theme_studio_screen(
    *,
    puppy_home: Path | None = None,
    result_acc: ControlCenterResult | None = None,
    menu_observer: Callable[[BentoSectionMenu], None] | None = None,
    **overrides: Any,
) -> bool:
    """Open the 3-box `狸 Tanukura · Theme, Look & Wagara Studio` with 42-line scrollable Bento Cards."""
    del result_acc
    sec_idx = 0
    cursors = [1, 0, 0]  # Start directly on active/default theme (`Urushi Vermilion`)!
    notice = ""
    first_pass = True

    size_fn = overrides.get("size")
    out_stream = overrides.get("output")
    key_src = overrides.get("key_source")

    while True:
        cfg = load_config(puppy_home)
        active_thm, active_bg = sync_appearance_from_config(cfg)
        active_look_id = get_active_look_id()
        all_themes = list_all_themes(cfg, puppy_home)
        all_bgs = list_wagara_backgrounds()
        all_looks = list_look_styles()

        if first_pass:
            first_pass = False
            for idx_t, t_item in enumerate(all_themes):
                if t_item.id == active_thm.id:
                    cursors[0] = idx_t + 1
                    break
            for idx_b, b_item in enumerate(all_bgs):
                if b_item.id == active_bg.id:
                    cursors[1] = idx_b + 3
                    break
            for idx_l, l_item in enumerate(all_looks):
                if l_item.id == active_look_id:
                    cursors[2] = idx_l
                    break

        theme_rows: list[BentoMenuItem] = [
            BentoMenuItem(
                format_icon_row_label("+", STATUS_GREEN, "Create Custom Theme..."),
                value=("new_theme", ""),
                description="Craft custom palette ('n')",
            )
        ]
        for t_obj in all_themes:
            is_on = t_obj.id == active_thm.id
            tag = "DEFAULT" if t_obj.id == DEFAULT_THEME_ID else ("BUILT-IN" if t_obj.builtin else "CUSTOM")
            label_str = f"{format_cartridge_row_label(f'{t_obj.kanji} {t_obj.name}', 'ok' if is_on else 'off')}"
            theme_rows.append(
                BentoMenuItem(
                    label_str,
                    value=("theme_row", t_obj.id),
                    description=f"[{tag}] {t_obj.primary}",
                )
            )

        wave_anim_on = bool(cfg.get("settings", {}).get("wave_animation", True))
        wave_cnt = int(cfg.get("settings", {}).get("wave_count", DEFAULT_WAVE_COUNT))
        if wave_cnt not in WAVE_COUNT_ORDER:
            wave_cnt = DEFAULT_WAVE_COUNT
        wave_cnt_lbl = (
            f"{wave_cnt} {'row' if wave_cnt == 1 else 'rows'}{' [Default]' if wave_cnt == DEFAULT_WAVE_COUNT else ''}"
            if wave_anim_on
            else f"{wave_cnt} rows (muted)"
        )
        rain_id = str(cfg.get("settings", {}).get("rain_intensity", DEFAULT_RAIN_INTENSITY))
        rain_meta = SHIPPO_RAIN_LEVELS.get(rain_id, SHIPPO_RAIN_LEVELS[DEFAULT_RAIN_INTENSITY])
        rain_icon_col = STATUS_RED if rain_id == "downpour" else active_thm.focus

        bg_rows: list[BentoMenuItem] = [
            BentoMenuItem(
                format_cartridge_row_label("波動 Wagara Canvas Animation", "ok" if wave_anim_on else "off"),
                value=("toggle_anim", ""),
                description="Ocean wave / diamond prism / raindrop motion ('a')",
            ),
            BentoMenuItem(
                format_icon_row_label(
                    "≈",
                    active_thm.focus,
                    f"波数 Seigaiha Wave Rows: {wave_cnt_lbl}",
                ),
                value=("cycle_waves", ""),
                description="1 → 2 [Default] → 3 → 4 random rows @ 0.5–8s ('w')",
            ),
            BentoMenuItem(
                format_icon_row_label(
                    "◈",
                    rain_icon_col,
                    f"雨量 Shippō Rain Intensity: {rain_meta['kanji']} {rain_meta['label']}",
                ),
                value=("cycle_rain", ""),
                description="Mist → Sprinkles [Default] → Shower → Storm → Red Downpour ('r')",
            ),
        ]
        for b_obj in all_bgs:
            is_on = b_obj.id == active_bg.id
            tag = "DEFAULT" if b_obj.id == DEFAULT_BACKGROUND_ID else "WAGARA"
            label_str = format_cartridge_row_label(f"{b_obj.kanji} {b_obj.name}", "ok" if is_on else "off")
            bg_rows.append(
                BentoMenuItem(
                    label_str,
                    value=("bg_row", b_obj.id),
                    description=f"[{tag}] {b_obj.subtitle}",
                )
            )

        look_rows: list[BentoMenuItem] = []
        for l_obj in all_looks:
            is_on = l_obj.id == active_look_id
            tag = "DEFAULT" if l_obj.id == DEFAULT_LOOK_STYLE_ID else "LOOK"
            look_rows.append(
                BentoMenuItem(
                    format_cartridge_row_label(f"{l_obj.kanji} {l_obj.name}", "ok" if is_on else "off"),
                    value=("look_row", l_obj.id),
                    description=f"[{tag}] {l_obj.subtitle}",
                )
            )

        sections = [
            BentoSection("色彩", "COLOR THEMES (Space apply · n new · e edit/clone · Del remove)", theme_rows),
            BentoSection("和柄", "WAGARA BACKGROUNDS (Space/Enter apply · PgDn/←/→ scroll card)", bg_rows),
            BentoSection("様式", "LOOK & FRAME STYLES (Space apply · 'l' cycle: Bento · Urushi · Wagara · Shōji)", look_rows),
        ]

        cols = _current_terminal_cols(size_fn)
        lw = compute_responsive_list_width(cols)
        card_w = max(50, min(70, cols - lw - 16))
        themes_by_id = {t.id: t for t in all_themes}

        def _preview(
            item: BentoMenuItem,
            _s_i: int,
            _act_thm: BentoTheme = active_thm,
            _act_bg: Any = active_bg,
            _act_look_id: str = active_look_id,
            _t_map: dict[str, BentoTheme] = themes_by_id,
            _notice: str = notice,
            _cw: int = card_w,
        ) -> str:
            val = item.value
            if isinstance(val, tuple) and len(val) == 2 and val[0] in (
                "space",
                "cycle_look_hotkey",
                "toggle_anim_hotkey",
                "cycle_waves_hotkey",
                "cycle_rain_hotkey",
                _ACT_NEW_THEME,
                _ACT_EDIT_THEME,
                _ACT_DELETE_THEME,
                _ACT_EXIT_ALL,
            ):
                val = val[1]
            kind, target = val if isinstance(val, tuple) and len(val) == 2 else ("", "")

            if kind == "look_row" and target in LOOK_STYLES:
                cand_look = LOOK_STYLES[target]
                card_lines = render_appearance_bento_card(
                    _act_thm,
                    _act_bg,
                    card_width=_cw,
                    card_height=42,
                    is_active=(cand_look.id == _act_look_id),
                    is_default=(cand_look.id == DEFAULT_LOOK_STYLE_ID),
                    focus_mode="look",
                    look_spec=cand_look,
                )
            elif kind == "bg_row" and target in WAGARA_BACKGROUNDS:
                cand_bg = WAGARA_BACKGROUNDS[target]
                card_lines = render_appearance_bento_card(
                    _act_thm,
                    cand_bg,
                    card_width=_cw,
                    card_height=42,
                    is_active=(cand_bg.id == _act_bg.id),
                    is_default=(cand_bg.id == DEFAULT_BACKGROUND_ID),
                    focus_mode="background",
                )
            elif kind == "theme_row" and target in _t_map:
                cand_thm = _t_map[target]
                card_lines = render_appearance_bento_card(
                    cand_thm,
                    _act_bg,
                    card_width=_cw,
                    card_height=42,
                    is_active=(cand_thm.id == _act_thm.id),
                    is_default=(cand_thm.id == DEFAULT_THEME_ID),
                    focus_mode="theme",
                )
            else:
                card_lines = render_appearance_bento_card(
                    _act_thm,
                    _act_bg,
                    card_width=_cw,
                    card_height=42,
                    is_active=True,
                    is_default=(_act_thm.id == DEFAULT_THEME_ID),
                    focus_mode="theme",
                )

            if _notice:
                return f"{paint(STATUS_YELLOW, f'  ★ {_notice}')}\n" + "\n".join(card_lines)
            return "\n".join(card_lines)

        def _footer(_it: BentoMenuItem | None, s_i: int, el: float) -> str:
            lbl = ("Studio · Color Themes", "Studio · Wagara Canvas", "Studio · Look Styles")[min(s_i, 2)]
            return format_fixed_footer_bar(lbl, _SLOTS_THEME_STUDIO, elapsed_sec=el)

        def _wrap_key(act: str) -> Callable[[BentoSectionMenu, BentoMenuItem], BentoMenuResult]:
            return lambda _m, it: BentoMenuResult(item=BentoMenuItem("", value=(act, it.value)))

        t_menu = BentoSectionMenu(
            format_branded_heading("Tanukura · Theme, Look & Wagara Studio"),
            sections,
            footer_fn=_footer,
            list_width=lw,
            initial_section=sec_idx,
            initial_cursors=cursors,
            preview=_preview,
            key_handlers={
                " ": _wrap_key("space"),
                "l": _wrap_key("cycle_look_hotkey"),
                "a": _wrap_key("toggle_anim_hotkey"),
                "w": _wrap_key("cycle_waves_hotkey"),
                "r": _wrap_key("cycle_rain_hotkey"),
                "n": _wrap_key(_ACT_NEW_THEME),
                "e": _wrap_key(_ACT_EDIT_THEME),
                "delete": _wrap_key(_ACT_DELETE_THEME),
                "x": _wrap_key(_ACT_DELETE_THEME),
                "b": lambda _m, _it: BentoMenuResult(cancelled=True),
                "q": lambda _m, _it: BentoMenuResult(cancelled=True),
                "ctrl-q": _wrap_key(_ACT_EXIT_ALL),
            },
            output=out_stream,
            key_source=key_src,
            size=size_fn,
        )
        if menu_observer is not None:
            menu_observer(t_menu)

        res = t_menu.run()
        sec_idx = res.section_index
        cursors = t_menu.cursors
        notice = ""

        if res.cancelled or res.item is None:
            return False

        raw_val = res.item.value
        act = "enter"
        target_val = raw_val
        if isinstance(raw_val, tuple) and len(raw_val) == 2 and raw_val[0] in (
            "space",
            "cycle_look_hotkey",
            "toggle_anim_hotkey",
            "cycle_waves_hotkey",
            "cycle_rain_hotkey",
            _ACT_NEW_THEME,
            _ACT_EDIT_THEME,
            _ACT_DELETE_THEME,
            _ACT_EXIT_ALL,
        ):
            act, target_val = raw_val

        if act == _ACT_EXIT_ALL:
            return True

        if act == "cycle_look_hotkey":
            cur_l = LOOK_STYLE_ORDER.index(active_look_id) if active_look_id in LOOK_STYLE_ORDER else 0
            nxt_look = LOOK_STYLE_ORDER[(cur_l + 1) % len(LOOK_STYLE_ORDER)]
            chosen_look = set_look_style(nxt_look, puppy_home=puppy_home)
            cursors[2] = LOOK_STYLE_ORDER.index(nxt_look)
            notice = f"Look & Frame Style -> {chosen_look.kanji} {chosen_look.name}"
            continue

        if act == "toggle_anim_hotkey" or (act in ("enter", "space") and target_val == ("toggle_anim", "")):
            nxt_anim = not wave_anim_on
            update_suite_setting("wave_animation", nxt_anim, puppy_home=puppy_home)
            notice = f"Wagara Canvas Animation: {'ENABLED' if nxt_anim else 'DISABLED'}"
            continue

        if act == "cycle_waves_hotkey" or (act in ("enter", "space") and target_val == ("cycle_waves", "")):
            cur_wi = WAVE_COUNT_ORDER.index(wave_cnt) if wave_cnt in WAVE_COUNT_ORDER else 1
            nxt_waves = WAVE_COUNT_ORDER[(cur_wi + 1) % len(WAVE_COUNT_ORDER)]
            update_suite_setting("wave_count", nxt_waves, puppy_home=puppy_home)
            if not wave_anim_on:
                update_suite_setting("wave_animation", True, puppy_home=puppy_home)
            notice = f"Seigaiha Wave Rows -> {nxt_waves} (random 0.5–8s intervals)"
            continue

        if act == "cycle_rain_hotkey" or (act in ("enter", "space") and target_val == ("cycle_rain", "")):
            cur_i = RAIN_INTENSITY_ORDER.index(rain_id) if rain_id in RAIN_INTENSITY_ORDER else 1
            nxt_rain = RAIN_INTENSITY_ORDER[(cur_i + 1) % len(RAIN_INTENSITY_ORDER)]
            update_suite_setting("rain_intensity", nxt_rain, puppy_home=puppy_home)
            nxt_m = SHIPPO_RAIN_LEVELS[nxt_rain]
            notice = f"Shippō Rain Intensity -> {nxt_m['kanji']} {nxt_m['label']}"
            continue

        if act == _ACT_NEW_THEME or (act in ("enter", "space") and target_val == ("new_theme", "")):
            new_name, exit_all = _prompt_args(
                "Theme Studio",
                "New Custom Theme Name",
                "e.g. Kyoto Dawn",
                size=size_fn,
                output=out_stream,
                key_source=key_src,
            )
            if exit_all:
                return True
            if new_name:
                saved_thm, exit_ed = _run_custom_theme_editor(
                    new_name,
                    base_theme=active_thm,
                    puppy_home=puppy_home,
                    size=size_fn,
                    output=out_stream,
                    key_source=key_src,
                )
                if exit_ed:
                    return True
                if saved_thm is not None:
                    notice = f"Saved & activated custom theme '{saved_thm.name}' ({saved_thm.primary})"
            continue

        if isinstance(target_val, tuple) and target_val[0] == "theme_row":
            tid = str(target_val[1])
            t_meta = themes_by_id.get(tid)
            if t_meta is None:
                continue

            if act == _ACT_DELETE_THEME:
                try:
                    delete_custom_theme(tid, puppy_home=puppy_home)
                    cursors[0] = max(1, cursors[0] - 1)
                    notice = f"Deleted custom theme '{t_meta.name}'"
                except ValueError as exc:
                    notice = str(exc)
                continue

            if act == _ACT_EDIT_THEME:
                if t_meta.builtin:
                    clone_name, exit_all = _prompt_args(
                        "Clone Built-in Theme",
                        f"Built-in '{t_meta.name}' is protected — enter name to clone as custom",
                        f"{t_meta.name} Custom",
                        size=size_fn,
                        output=out_stream,
                        key_source=key_src,
                    )
                    if exit_all:
                        return True
                    if clone_name:
                        saved_thm, exit_ed = _run_custom_theme_editor(
                            clone_name,
                            base_theme=t_meta,
                            puppy_home=puppy_home,
                            size=size_fn,
                            output=out_stream,
                            key_source=key_src,
                        )
                        if exit_ed:
                            return True
                        if saved_thm is not None:
                            notice = f"Cloned & activated '{saved_thm.name}'"
                else:
                    saved_thm, exit_ed = _run_custom_theme_editor(
                        t_meta.name,
                        base_theme=t_meta,
                        theme_id=tid,
                        puppy_home=puppy_home,
                        size=size_fn,
                        output=out_stream,
                        key_source=key_src,
                    )
                    if exit_ed:
                        return True
                    if saved_thm is not None:
                        notice = f"Updated custom theme '{saved_thm.name}'"
                continue

            if act in ("enter", "space"):
                chosen = set_active_theme(tid, puppy_home=puppy_home)
                notice = f"Activated theme: {chosen.kanji} {chosen.name} ({chosen.primary})"
                continue

        if isinstance(target_val, tuple) and target_val[0] == "bg_row":
            sid = str(target_val[1])
            if act in ("enter", "space"):
                chosen_bg = set_active_background_style(sid, puppy_home=puppy_home)
                notice = f"Activated Wagara background: {chosen_bg.kanji} {chosen_bg.name}"
                continue

        if isinstance(target_val, tuple) and target_val[0] == "look_row":
            lid = str(target_val[1])
            if act in ("enter", "space"):
                chosen_look = set_look_style(lid, puppy_home=puppy_home)
                notice = f"Activated Look & Frame Style: {chosen_look.kanji} {chosen_look.name}"
                continue


_run_theme_studio_screen = run_theme_studio_screen


def _render_settings_preview(item: BentoMenuItem, cfg: dict[str, Any], notice: str, puppy_home: Path | None) -> str:
    thm = get_active_theme()
    val = item.value
    kind, target = val if isinstance(val, tuple) and len(val) == 2 else ("", "")

    if kind in ("preset_row", "new_preset"):
        ordered = list_ordered_presets(cfg, puppy_home)
        p_meta = next((p for p in ordered if p["id"] == target), None)
        title = p_meta["name"] if p_meta else "Create Custom Preset"
        badge = ("LOCKED DEFAULT" if p_meta["builtin"] else "CUSTOM") if p_meta else "NEW"
        border = thm.primary if (p_meta and p_meta["builtin"]) else thm.secondary

        lines = render_bento_header_box("TANUKURA · PRESET STUDIO", title, badge, border_color=border)
        if notice:
            lines.append(paint(STATUS_YELLOW, f"  ! {notice}"))
            lines.append("")

        if p_meta:
            prot_txt = (
                paint(STATUS_YELLOW, "Built-in Tanukura default (cannot be deleted; can be reordered)")
                if p_meta["builtin"]
                else paint(STATUS_GREEN, "User-defined preset (editable, reorderable & deletable)")
            )
            lines.append(f"  Status : {prot_txt}")
            lines.append(f"  Tools  : {p_meta['tool_count']} native tools (~{p_meta['est_tokens']:,} tok)")
            lines.extend(["", paint(thm.cream, "Included Cartridges:", bold=True)])
            if not p_meta["cartridges"]:
                lines.append(paint(STATUS_GREY, "    ○ None (0 LLM tokens)"))
            else:
                for cid in p_meta["cartridges"]:
                    lines.append(f"    {format_status_dot('ok')} {paint(thm.primary, '狸')} {paint(thm.cream, CARTRIDGE_BY_ID[cid].name)}")
        else:
            lines.extend(
                [
                    paint(TEXT_SECONDARY, "  Build a custom named cartridge preset that appears right"),
                    paint(TEXT_SECONDARY, "  inside the 初期設定 PRESETS box and `/t preset <name>`."),
                ]
            )

        lines.extend(
            [
                "",
                paint(thm.cream, "Preset Studio Controls:", bold=True),
                paint(TEXT_SECONDARY, "  • n          Create a new custom preset"),
                paint(TEXT_SECONDARY, "  • u / d      Move highlighted preset Up / Down in order"),
                paint(TEXT_SECONDARY, "  • Enter      Edit custom preset (or clone built-in preset)"),
                paint(TEXT_SECONDARY, "  • Del / x    Delete custom preset (built-ins are protected)"),
            ]
        )
        return "\n".join(lines)

    # Suite settings preview
    settings = cfg.get("settings", {})
    lines = render_bento_header_box("TANUKURA · SUITE SETTINGS", "Environment & Preferences", "CONFIG", border_color=thm.focus)
    if notice:
        lines.append(paint(STATUS_GREEN, f"  ✓ {notice}"))
        lines.append("")

    descriptions: dict[str, tuple[str, str]] = {
        "open_themes": (
            "Theme, Look & Japanese Wagara Studio",
            f"Browse 4 Look/Frame modes (Bento, Urushi, Wagara, Shōji), 5 protected craft themes, custom palettes, and Wagara canvas patterns in 42-line Bento Cards (Active: {get_active_look_style().name} · {thm.name} · {get_active_background_id()}).",
        ),
        "look_style": (
            "Architectural Look & Frame Style (Bento · Urushi · Wagara · Shōji)",
            "Changes structural box-drawing geometry, T-junction rules & toggle pills independently of Color Themes and Wagara canvas patterns.",
        ),
        "wave_animation": (
            "Wagara Canvas Animation (Seigaiha / Asanoha / Shippō / Kikkō / Kagome)",
            "Animates the background canvas—single-horizon Ocean Wave sweeps, Asanoha prismatic diamond cascades, Shippō continuous colliding raindrops, Kikkō kintsugi trails, and Kagome firefly slats.",
        ),
        "rain_intensity": (
            "Shippō Raindrop Intensity (Mist → Light Sprinkles → Downpour)",
            "Controls rain density & wave-collision energy on the 七宝 Shippō background. Defaults to Light Sprinkles; on Downpour, droplets and colliding wave crests blaze Vermilion Red from the kinetic intensity.",
        ),
        "sync_uc_tools": (
            "Auto-Sync Universal Constructor (`bento.*`)",
            "Automatically mirrors cartridge ON/OFF states to ~/.code_puppy/plugins/universal_constructor/bento/*.py.",
        ),
        "startup_preset": (
            "Startup Loadout Mode",
            "Choose 'remember_last' to restore your last active switches on boot, or pin any built-in/custom preset as your clean session baseline.",
        ),
        "token_budget_ceiling": (
            "Context Token Budget Ceiling",
            "Displays an amber warning in the Context Loadout Meter whenever enabled cartridges exceed your target LLM context budget.",
        ),
        "standards_default_view": (
            "Standards Viewer Default Format",
            "Open governing standards ('s') in structured Specification Cards or syntax-highlighted Raw JSON (press 'j' anytime to flip).",
        ),
        "bento_auto_open_browser": (
            "Bento Web Hub Auto-Open Browser",
            "Automatically open your default browser when launching the Bento Web Hub via 'w'.",
        ),
        "bento_hub_port": (
            "Bento Web Hub Localhost Port",
            f"Port used by the Tanukura Bento Hub web control plane (currently :{settings.get('bento_hub_port', 8760)}).",
        ),
    }
    st_title, st_desc = descriptions.get(str(target), ("Suite Setting", "Configure Tanukura · Bento behavior."))
    lines.append(paint(thm.cream, f"  {st_title}", bold=True))
    for w in textwrap.wrap(st_desc, width=50):
        lines.append(paint(TEXT_SECONDARY, f"  {w}"))
    lines.extend(["", paint(thm.focus, "  Press Space or Enter to open / toggle this setting.")])
    return "\n".join(lines)


def _run_settings_screen(
    *,
    puppy_home: Path | None = None,
    result_acc: ControlCenterResult,
) -> bool:
    """Open the 2-box `Tab`-navigable `狸 Tanukura · Bento Settings & Presets` screen (`i`)."""
    sec_idx = 0
    cursors = [0, 0]
    notice = ""

    while True:
        cfg = load_config(puppy_home)
        thm, bg_spec = sync_appearance_from_config(cfg)
        settings = cfg.get("settings", {})
        ordered_presets = list_ordered_presets(cfg, puppy_home)

        preset_rows: list[BentoMenuItem] = [
            BentoMenuItem(
                format_icon_row_label("+", STATUS_GREEN, "Create New Custom Preset..."),
                value=("new_preset", ""),
                description="Name & pick cartridges (or press 'n')",
            )
        ]
        for idx, p in enumerate(ordered_presets):
            tag = "BUILT-IN" if p["builtin"] else "CUSTOM"
            preset_rows.append(
                BentoMenuItem(
                    format_icon_row_label("◆", thm.secondary, f"#{idx + 1} {p['name']}"),
                    value=("preset_row", p["id"]),
                    description=f"[{tag}] {p['description']}",
                )
            )

        sync_on = bool(cfg.get("sync_uc_tools", True))
        wave_on = bool(settings.get("wave_animation", True))
        rain_val = str(settings.get("rain_intensity", DEFAULT_RAIN_INTENSITY))
        rain_lbl = f"{SHIPPO_RAIN_LEVELS.get(rain_val, SHIPPO_RAIN_LEVELS[DEFAULT_RAIN_INTENSITY])['kanji']} {SHIPPO_RAIN_LEVELS.get(rain_val, SHIPPO_RAIN_LEVELS[DEFAULT_RAIN_INTENSITY])['label']}"
        auto_browser = bool(settings.get("bento_auto_open_browser", True))
        startup_val = str(settings.get("startup_preset", "remember_last"))
        ceiling_val = int(settings.get("token_budget_ceiling", 4000) or 0)
        ceiling_lbl = f"{ceiling_val:,} tok" if ceiling_val > 0 else "Off (unlimited)"
        std_view_val = str(settings.get("standards_default_view", "formatted"))
        hub_port_val = int(settings.get("bento_hub_port", 8760) or 8760)

        env_rows: list[BentoMenuItem] = [
            BentoMenuItem(
                format_icon_row_label("彩", thm.primary, f"Theme & Wagara: {thm.name} · {bg_spec.kanji}"),
                value=("setting", "open_themes"),
                description="Open 42-line Bento Card Theme Studio",
            ),
            BentoMenuItem(
                format_icon_row_label("様式", thm.secondary, f"Look & Frame Style: {get_active_look_style().name}"),
                value=("setting", "look_style"),
                description="Cycle Bento [Default] → Urushi → Wagara → Shōji",
            ),
            BentoMenuItem(
                format_cartridge_row_label("Wagara Canvas Animation", "ok" if wave_on else "off"),
                value=("setting", "wave_animation"),
                description="Horizon ocean waves, diamond prism & raindrops",
            ),
            BentoMenuItem(
                format_icon_row_label("◈", STATUS_RED if rain_val == "downpour" else thm.focus, f"Shippō Rain Intensity: {rain_lbl}"),
                value=("setting", "rain_intensity"),
                description="Cycle Mist → Sprinkles → Shower → Storm → Downpour",
            ),
            BentoMenuItem(
                format_cartridge_row_label("Auto-Sync UC Bento Tools", "ok" if sync_on else "off"),
                value=("setting", "sync_uc_tools"),
                description="Mirror ON/OFF to bento.* UC files",
            ),
            BentoMenuItem(
                format_icon_row_label("▸", thm.focus, f"Startup Loadout: {startup_val}"),
                value=("setting", "startup_preset"),
                description="Space/Enter cycles presets",
            ),
            BentoMenuItem(
                format_icon_row_label("▸", thm.secondary, f"Token Ceiling: {ceiling_lbl}"),
                value=("setting", "token_budget_ceiling"),
                description="Context budget warning cap",
            ),
            BentoMenuItem(
                format_icon_row_label("▸", thm.action, f"Standards View: {std_view_val}"),
                value=("setting", "standards_default_view"),
                description="Formatted cards vs Raw JSON",
            ),
            BentoMenuItem(
                format_cartridge_row_label("Bento Web Auto-Browser", "ok" if auto_browser else "off"),
                value=("setting", "bento_auto_open_browser"),
                description="Open browser on 'w' launch",
            ),
            BentoMenuItem(
                format_icon_row_label("▸", thm.action, f"Bento Hub Port: {hub_port_val}"),
                value=("setting", "bento_hub_port"),
                description="Enter to set localhost port",
            ),
        ]

        sections = [
            BentoSection("初期設定", "PRESET MANAGER (u/d reorder · n new · Del remove)", preset_rows),
            BentoSection("環境設定", "SUITE & CONTEXT SETTINGS", env_rows),
        ]

        def _footer(_it: BentoMenuItem | None, s_i: int, el: float) -> str:
            if s_i == 0:
                return format_fixed_footer_bar("Settings · Presets", _SLOTS_SETTINGS_PRESETS, elapsed_sec=el)
            return format_fixed_footer_bar("Settings · Suite", _SLOTS_SETTINGS_ENV, elapsed_sec=el)

        def _wrap_key(act: str) -> Callable[[BentoSectionMenu, BentoMenuItem], BentoMenuResult]:
            return lambda _m, it: BentoMenuResult(item=BentoMenuItem("", value=(act, it.value)))

        cols = _current_terminal_cols()
        s_menu = BentoSectionMenu(
            format_branded_heading("Tanukura · Bento Settings & Preset Studio"),
            sections,
            footer_fn=_footer,
            list_width=compute_responsive_list_width(cols),
            initial_section=sec_idx,
            initial_cursors=cursors,
            preview=lambda it, _si, _cfg=cfg, _nt=notice: _render_settings_preview(it, _cfg, _nt, puppy_home),
            key_handlers={
                " ": _wrap_key("space"),
                "n": _wrap_key(_ACT_NEW_PRESET),
                "u": _wrap_key(_ACT_MOVE_UP),
                "[": _wrap_key(_ACT_MOVE_UP),
                "d": _wrap_key(_ACT_MOVE_DOWN),
                "]": _wrap_key(_ACT_MOVE_DOWN),
                "delete": _wrap_key(_ACT_DELETE_PRESET),
                "x": _wrap_key(_ACT_DELETE_PRESET),
                "b": lambda _m, _it: BentoMenuResult(cancelled=True),
                "ctrl-q": _wrap_key(_ACT_EXIT_ALL),
            },
        )
        res = s_menu.run()
        sec_idx = res.section_index
        cursors = s_menu.cursors
        notice = ""

        if res.cancelled or res.item is None:
            return False

        raw_val = res.item.value
        act = "enter"
        target_val = raw_val
        if isinstance(raw_val, tuple) and len(raw_val) == 2 and raw_val[0] in (
            "space",
            _ACT_NEW_PRESET,
            _ACT_MOVE_UP,
            _ACT_MOVE_DOWN,
            _ACT_DELETE_PRESET,
            _ACT_EXIT_ALL,
        ):
            act, target_val = raw_val

        if act == _ACT_EXIT_ALL:
            return True

        if act == _ACT_NEW_PRESET or (act in ("enter", "space") and target_val == ("new_preset", "")):
            new_name, exit_all = _prompt_args("Preset Studio", "New Custom Preset Name", "e.g. Docs & Data Studio")
            if exit_all:
                return True
            if new_name:
                enabled_now = [c.id for c, on in ((c, cfg["enabled_cartridges"].get(c.id, False)) for c in CARTRIDGES) if on]
                if _run_preset_cartridge_checklist(new_name, enabled_now, puppy_home=puppy_home):
                    return True
                notice = f"Saved custom preset '{new_name}'"
            continue

        if isinstance(target_val, tuple) and target_val[0] == "preset_row":
            pid = str(target_val[1])
            p_meta = next((p for p in ordered_presets if p["id"] == pid), None)
            if p_meta is None:
                continue

            if act in (_ACT_MOVE_UP, _ACT_MOVE_DOWN):
                delta = -1 if act == _ACT_MOVE_UP else 1
                new_order = reorder_preset(pid, delta, puppy_home=puppy_home)
                cursors[0] = 1 + new_order.index(pid)
                notice = f"Moved '{p_meta['name']}' {'up' if delta < 0 else 'down'}"
                continue

            if act == _ACT_DELETE_PRESET:
                try:
                    delete_custom_preset(pid, puppy_home=puppy_home)
                    cursors[0] = max(0, cursors[0] - 1)
                    notice = f"Deleted custom preset '{p_meta['name']}'"
                except ValueError as exc:
                    notice = str(exc)
                continue

            if act in ("enter", "space"):
                if p_meta["builtin"]:
                    clone_name, exit_all = _prompt_args(
                        "Clone Built-in Preset",
                        f"Built-in '{p_meta['name']}' is protected — enter name to clone as custom",
                        f"{p_meta['name']} Custom",
                    )
                    if exit_all:
                        return True
                    if clone_name:
                        if _run_preset_cartridge_checklist(clone_name, p_meta["cartridges"], puppy_home=puppy_home):
                            return True
                        notice = f"Created custom clone '{clone_name}'"
                else:
                    if _run_preset_cartridge_checklist(
                        p_meta["name"],
                        p_meta["cartridges"],
                        preset_id=pid,
                        puppy_home=puppy_home,
                    ):
                        return True
                    notice = f"Updated preset '{p_meta['name']}'"
                continue

        if isinstance(target_val, tuple) and target_val[0] == "setting":
            s_key = str(target_val[1])
            if s_key == "open_themes":
                if run_theme_studio_screen(puppy_home=puppy_home, result_acc=result_acc):
                    return True
                continue
            if s_key == "look_style":
                cur_lid = get_active_look_id()
                cur_li = LOOK_STYLE_ORDER.index(cur_lid) if cur_lid in LOOK_STYLE_ORDER else 0
                nxt_lid = LOOK_STYLE_ORDER[(cur_li + 1) % len(LOOK_STYLE_ORDER)]
                chosen_l = set_look_style(nxt_lid, puppy_home=puppy_home)
                notice = f"Look & Frame Style -> {chosen_l.kanji} {chosen_l.name}"
                continue
            if s_key == "wave_animation":
                update_suite_setting("wave_animation", not wave_on, puppy_home=puppy_home)
                notice = f"Wagara Canvas Animation: {'ON' if not wave_on else 'OFF'}"
                continue
            if s_key == "rain_intensity":
                cur_r = RAIN_INTENSITY_ORDER.index(rain_val) if rain_val in RAIN_INTENSITY_ORDER else 1
                nxt_r = RAIN_INTENSITY_ORDER[(cur_r + 1) % len(RAIN_INTENSITY_ORDER)]
                update_suite_setting("rain_intensity", nxt_r, puppy_home=puppy_home)
                notice = f"Shippō Rain Intensity -> {SHIPPO_RAIN_LEVELS[nxt_r]['label']}"
                continue
            if s_key == "sync_uc_tools":
                update_suite_setting("sync_uc_tools", not sync_on, puppy_home=puppy_home)
                notice = f"Auto-Sync UC Tools: {'ON' if not sync_on else 'OFF'}"
            elif s_key == "bento_auto_open_browser":
                update_suite_setting("bento_auto_open_browser", not auto_browser, puppy_home=puppy_home)
                notice = f"Auto-Open Browser: {'ON' if not auto_browser else 'OFF'}"
            elif s_key == "standards_default_view":
                nxt_view = "json" if std_view_val == "formatted" else "formatted"
                update_suite_setting("standards_default_view", nxt_view, puppy_home=puppy_home)
                notice = f"Standards Default View -> {nxt_view}"
            elif s_key == "token_budget_ceiling":
                cur_idx = TOKEN_CEILING_CHOICES.index(ceiling_val) if ceiling_val in TOKEN_CEILING_CHOICES else 0
                nxt_cap = TOKEN_CEILING_CHOICES[(cur_idx + 1) % len(TOKEN_CEILING_CHOICES)]
                update_suite_setting("token_budget_ceiling", nxt_cap, puppy_home=puppy_home)
                notice = f"Token Ceiling -> {f'{nxt_cap:,} tok' if nxt_cap else 'Off'}"
            elif s_key == "startup_preset":
                choices = ["remember_last", *[p["id"] for p in ordered_presets]]
                c_i = choices.index(startup_val) if startup_val in choices else 0
                nxt_st = choices[(c_i + 1) % len(choices)]
                update_suite_setting("startup_preset", nxt_st, puppy_home=puppy_home)
                notice = f"Startup Loadout -> {nxt_st}"
            elif s_key == "bento_hub_port":
                raw_p, exit_all = _prompt_args(
                    "Suite Settings",
                    "Bento Web Hub Localhost Port (1024..65535)",
                    str(hub_port_val),
                    initial=str(hub_port_val),
                )
                if exit_all:
                    return True
                if raw_p:
                    try:
                        p_num = int(raw_p)
                        if 1024 <= p_num <= 65535:
                            update_suite_setting("bento_hub_port", p_num, puppy_home=puppy_home)
                            notice = f"Bento Hub Port -> {p_num}"
                        else:
                            notice = "Port must be between 1024 and 65535"
                    except ValueError:
                        notice = f"Invalid port number: {raw_p!r}"
            result_acc.loadout_changed = True


def _run_cartridge_studio_submenu(
    spec: CartridgeSpec,
    *,
    puppy_home: Path | None = None,
    result_acc: ControlCenterResult,
    pager_fn: Callable[..., bool] = _show_pager,
) -> bool:
    cursor = 0
    while True:
        cfg = load_config(puppy_home)
        thm, _ = sync_appearance_from_config(cfg)
        st = get_cartridge_stats(spec, cfg, puppy_home)
        is_on = st["enabled"]
        dot = format_status_dot(st["health"], reset=False)
        toggle_text = "Disable in LLM Agent Loadout" if is_on else "Enable in LLM Agent Loadout"

        items: list[BentoMenuItem] = [
            BentoMenuItem(
                f"{dot} {paint(thm.cream, toggle_text)}",
                value=("toggle", spec.id),
                description="Space/Enter toggles prompt & agent tools",
            )
        ]
        for sub_name in spec.slash_commands:
            sub_spec = SUBCOMMANDS[sub_name]
            for act in sub_spec.actions:
                hint = f" {act.args_hint}" if act.args_hint else ""
                items.append(
                    BentoMenuItem(
                        format_icon_row_label("▸", thm.action, f"/t {sub_name} {act.name}{hint}"),
                        value=("exec", sub_name, act.name, act.args_hint),
                        description=act.description,
                    )
                )
        items.append(
            BentoMenuItem(
                format_icon_row_label("←", thm.focus, "Back to Control Center"),
                value=("back", ""),
                description="Return to Tanukura Control Center",
            )
        )

        cols = _current_terminal_cols()
        sub_menu = BentoMenu(
            format_branded_heading(f"{spec.name} Studio ({spec.cli_alias})"),
            items,
            box_kanji="工房",
            box_heading=f"{spec.name.upper()} STUDIO",
            footer_fn=lambda _it, elapsed, _nm=spec.name: format_fixed_footer_bar(
                f"Studio · {_nm}", _SLOTS_STUDIO_MENU, elapsed_sec=elapsed
            ),
            list_width=compute_responsive_list_width(cols, min_right_cols=48),
            initial_index=min(cursor, len(items) - 1),
            preview=lambda _it, _cfg=cfg: render_cartridge_preview(spec, _cfg, puppy_home),
            key_handlers={
                " ": lambda _m, _it: BentoMenuResult(item=BentoMenuItem("", value=("toggle", spec.id))),
                "e": lambda _m, _it: BentoMenuResult(item=BentoMenuItem("", value=("toggle", spec.id))),
                "b": lambda _m, _it: BentoMenuResult(item=BentoMenuItem("", value=(_ACT_BACK, ""))),
                "backspace": lambda _m, _it: BentoMenuResult(item=BentoMenuItem("", value=(_ACT_BACK, ""))),
                "s": lambda _m, _it: BentoMenuResult(item=BentoMenuItem("", value=(_ACT_STANDARDS, spec.id))),
                "q": lambda _m, _it: BentoMenuResult(item=BentoMenuItem("", value=(_ACT_EXIT_ALL, ""))),
                "x": lambda _m, _it: BentoMenuResult(item=BentoMenuItem("", value=(_ACT_EXIT_ALL, ""))),
                "ctrl-q": lambda _m, _it: BentoMenuResult(item=BentoMenuItem("", value=(_ACT_EXIT_ALL, ""))),
            },
        )

        sub_res = sub_menu.run()
        cursor = sub_res.cursor_index
        if sub_res.cancelled or sub_res.item is None:
            return False

        val = sub_res.item.value
        if val[0] == _ACT_EXIT_ALL:
            return True
        if val[0] in ("back", _ACT_BACK):
            return False
        if val[0] == "toggle":
            new_state = toggle_cartridge(spec.id, puppy_home=puppy_home, reload_agent=False)
            result_acc.loadout_changed = True
            result_acc.messages.append(
                ("info", f"狸 {spec.name}: {'ENABLED' if new_state else 'DISABLED'}")
            )
            continue
        if val[0] == _ACT_STANDARDS:
            first_cmd = spec.slash_commands[0]
            std_action = "ontology" if first_cmd == "vm" else "standards"
            out = dispatch_studio_subcommand(first_cmd, [std_action])
            if pager_fn(
                f"Standards · {spec.name}",
                f"Governing Standards — {spec.name}",
                out,
                parent_name=f"{spec.name} Studio",
                is_standards=True,
                cartridge_name=spec.name,
                puppy_home=puppy_home,
            ):
                return True
            continue
        if val[0] == "exec":
            _, sub_name, act_name, args_hint = val
            is_std_cmd = act_name in ("standards", "ontology")
            required = "<" in args_hint
            extra_tokens: list[str] = []
            if args_hint:
                prompt_lbl = f"/t {sub_name} {act_name} {args_hint}"
                raw, exit_all = _prompt_args(spec.name, prompt_lbl, args_hint or "optional filter")
                if exit_all:
                    return True
                if raw is None:
                    continue
                if not raw and required:
                    if pager_fn(
                        f"Usage · {spec.name}",
                        f"Missing Argument — /t {sub_name} {act_name}",
                        f"Argument required: {args_hint}\nExample usage: /t {sub_name} {act_name} {args_hint}",
                        parent_name=f"{spec.name} Studio",
                        puppy_home=puppy_home,
                    ):
                        return True
                    continue
                if raw:
                    try:
                        extra_tokens = shlex.split(raw, posix=(False if "\\" in raw else True))
                    except ValueError:
                        extra_tokens = raw.split()
            output_text = dispatch_studio_subcommand(sub_name, [act_name, *extra_tokens])
            if pager_fn(
                f"{'Standards' if is_std_cmd else 'Output'} · {spec.name}",
                f"{spec.name} · /t {sub_name} {act_name}",
                output_text,
                parent_name=f"{spec.name} Studio",
                is_standards=is_std_cmd,
                cartridge_name=spec.name,
                puppy_home=puppy_home,
            ):
                return True


def run_control_center_flow(
    *,
    puppy_home: Path | None = None,
    menu_factory: Callable[..., Any] = build_tanukura_menu,
    pager_fn: Callable[..., bool] = _show_pager,
    open_browser: bool | None = None,
) -> ControlCenterResult:
    """Interactive browse & toggle loop for the 3-Box `狸 Tanukura · Bento Control Center`."""
    res = ControlCenterResult()
    sec_idx = 0
    cursors = [0, 0, 0]
    bento_cache = probe_bento_services(puppy_home=puppy_home)

    while True:
        cfg = load_config(puppy_home)
        menu = menu_factory(
            cfg,
            bento_cache,
            puppy_home=puppy_home,
            initial_index=cursors[0],
            initial_section=sec_idx,
            initial_cursors=cursors,
        )
        menu_res = menu.run()
        sec_idx = getattr(menu_res, "section_index", sec_idx)
        if hasattr(menu, "cursors"):
            cursors = menu.cursors

        if menu_res.cancelled or menu_res.item is None:
            break

        raw_val = menu_res.item.value
        action = "enter"
        target_val = raw_val
        if (
            isinstance(raw_val, tuple)
            and len(raw_val) == 2
            and raw_val[0] in (_ACT_TOGGLE, _ACT_STANDARDS, _ACT_SETTINGS, _ACT_THEMES, _ACT_DASHBOARD, _ACT_WEB, _ACT_EXIT_ALL)
        ):
            action, target_val = raw_val

        if action == _ACT_EXIT_ALL:
            break

        if action == _ACT_DASHBOARD:
            from tanukura_bento.code_puppy.dashboard import run_code_puppy_dashboard

            if run_code_puppy_dashboard(puppy_home=puppy_home, use_terminal_session=False, open_browser=bool(open_browser)):
                res.loadout_changed = True
            bento_cache = probe_bento_services(puppy_home=puppy_home)
            continue

        if action == _ACT_THEMES:
            if run_theme_studio_screen(puppy_home=puppy_home, result_acc=res):
                break
            continue

        if action == _ACT_SETTINGS:
            if _run_settings_screen(puppy_home=puppy_home, result_acc=res):
                break
            bento_cache = probe_bento_services(puppy_home=puppy_home)
            continue

        if action == _ACT_TOGGLE:
            if isinstance(target_val, tuple) and target_val[0] == "cartridge":
                cid = target_val[1]
                new_state = toggle_cartridge(cid, puppy_home=puppy_home, reload_agent=False)
                res.loadout_changed = True
                res.messages.append(
                    ("info", f"狸 {CARTRIDGE_BY_ID[cid].name}: {'ENABLED' if new_state else 'DISABLED'}")
                )
            elif isinstance(target_val, tuple) and target_val[0] == "preset":
                p_res = apply_loadout_preset(str(target_val[1]), puppy_home=puppy_home, reload_agent=False)
                res.loadout_changed = True
                res.messages.append(("success", f"狸 Applied preset '{target_val[1]}': {p_res['label']}"))
            continue

        if action == _ACT_STANDARDS:
            if isinstance(target_val, tuple) and target_val[0] == "cartridge":
                spec = CARTRIDGE_BY_ID[target_val[1]]
                first_cmd = spec.slash_commands[0]
                std_action = "ontology" if first_cmd == "vm" else "standards"
                out = dispatch_studio_subcommand(first_cmd, [std_action])
                if pager_fn(
                    f"Standards · {spec.name}",
                    f"Governing Standards — {spec.name}",
                    out,
                    parent_name="Control Center",
                    is_standards=True,
                    cartridge_name=spec.name,
                    puppy_home=puppy_home,
                ):
                    break
            continue

        if action == _ACT_WEB:
            hub_res = launch_or_open_bento_hub(open_browser=open_browser, puppy_home=puppy_home)
            bento_cache = probe_bento_services(puppy_home=puppy_home)
            if pager_fn(
                "Bento Web Hub",
                "Tanukura Bento Hub",
                hub_res["message"],
                parent_name="Control Center",
                puppy_home=puppy_home,
            ):
                break
            continue

        # Standard Enter key on highlighted row in whichever container is selected
        if isinstance(target_val, tuple) and len(target_val) == 2:
            kind, target = target_val
            if kind == "cartridge":
                if _run_cartridge_studio_submenu(
                    CARTRIDGE_BY_ID[target],
                    puppy_home=puppy_home,
                    result_acc=res,
                    pager_fn=pager_fn,
                ):
                    break
                continue

            if kind == "function":
                if target == "open_dashboard":
                    from tanukura_bento.code_puppy.dashboard import run_code_puppy_dashboard

                    if run_code_puppy_dashboard(puppy_home=puppy_home, use_terminal_session=False, open_browser=bool(open_browser)):
                        res.loadout_changed = True
                    bento_cache = probe_bento_services(puppy_home=puppy_home)
                elif target == "bento_web":
                    hub_res = launch_or_open_bento_hub(open_browser=open_browser, puppy_home=puppy_home)
                    bento_cache = probe_bento_services(puppy_home=puppy_home)
                    if pager_fn(
                        "Bento Web Hub",
                        "Tanukura Bento Hub",
                        hub_res["message"],
                        parent_name="Control Center",
                        puppy_home=puppy_home,
                    ):
                        break
                elif target == "bento_services":
                    bento_cache = probe_bento_services(puppy_home=puppy_home)
                    status_txt = handle_bento_subcommand(["status"])
                    ports_txt = handle_bento_subcommand(["ports"])
                    events_txt = handle_bento_subcommand(["events", "15"])
                    if pager_fn(
                        "Bento Mesh",
                        "Tanukura Bento Services & Event Bus",
                        f"{status_txt}\n\n{ports_txt}\n\n{events_txt}",
                        parent_name="Control Center",
                        puppy_home=puppy_home,
                    ):
                        break
                elif target == "sync_uc":
                    if puppy_home is not None:
                        sync_info = sync_all_cartridges_to_uc(puppy_home)
                        msg_body = (
                            f"Synced {sync_info['installed_count']} bento.* tool wrappers.\n\n"
                            + "\n".join(f"  • {p}" for p in sync_info["installed_files"])
                        )
                    else:
                        from tanukura_bento.installer import install_into_harnesses

                        inst_res = install_into_harnesses(["auto"])
                        h_lines = [
                            f"  • {h['display_name']} ({h['mechanism']}) -> {h['config_file']}"
                            for h in inst_res["installed_harnesses"]
                        ]
                        msg_body = (
                            f"Runtime Python : {inst_res['runtime']['python']} (ABI {inst_res['runtime']['abi']})\n"
                            f"MCP Launcher   : {inst_res['runtime']['mcp_entry']}\n\n"
                            f"Installed / Refreshed Harnesses ({len(h_lines)}):\n"
                            + "\n".join(h_lines)
                        )
                    if pager_fn(
                        "Harness & MCP Sync",
                        "Multi-Harness & UC Sync Complete",
                        msg_body,
                        parent_name="Control Center",
                        puppy_home=puppy_home,
                    ):
                        break
                elif target == "open_themes":
                    if run_theme_studio_screen(puppy_home=puppy_home, result_acc=res):
                        break
                elif target == "open_settings":
                    if _run_settings_screen(puppy_home=puppy_home, result_acc=res):
                        break
                    bento_cache = probe_bento_services(puppy_home=puppy_home)
                continue

            if kind == "preset":
                p_res = apply_loadout_preset(str(target), puppy_home=puppy_home, reload_agent=False)
                res.loadout_changed = True
                res.messages.append(("success", f"狸 Applied preset '{target}': {p_res['label']}"))

    return res


@contextlib.contextmanager
def _host_or_standalone_session() -> Iterator[None]:
    """Use Code Puppy 0.0.x `menu_session()` when available, else Bento's own VT session.

    A host that knows pax holds the editor itself. Bento's own session takes the alternate
    screen directly, so pax is stepped off it first: a plugin command runs with the editor
    released, not held, and pax would otherwise diff its next frame onto the scrollback the
    menu left behind.
    """
    set_awaiting: Callable[[bool], None] | None = None
    try:
        from code_puppy.tools.command_runner import set_awaiting_user_input

        set_awaiting = set_awaiting_user_input
    except Exception:
        set_awaiting = None

    host_menu_session: Callable[[], Any] | None = None
    try:
        from code_puppy.command_line.menu_session import menu_session

        host_menu_session = menu_session
    except Exception:
        host_menu_session = None

    if set_awaiting is not None:
        with contextlib.suppress(Exception):
            set_awaiting(True)
    try:
        if host_menu_session is not None:
            with host_menu_session():
                yield
        else:
            with held_pax_screen(), bento_terminal_session():
                yield
    finally:
        if set_awaiting is not None:
            with contextlib.suppress(Exception):
                set_awaiting(False)


def run_standalone_tui(puppy_home: Path | None = None) -> ControlCenterResult:
    """Launch the full-screen `狸 Tanukura · Bento` TUI standalone (e.g. `uv run bento tui`)."""
    with bento_terminal_session():
        return run_control_center_flow(puppy_home=puppy_home)


def run_control_center_tui(puppy_home: Path | None = None) -> ControlCenterResult:
    """Run the interactive `狸 Tanukura · Bento` Control Center TUI synchronously in a host or VT session."""
    with _host_or_standalone_session():
        return run_control_center_flow(puppy_home=puppy_home)


async def interactive_tanukura_control_center(puppy_home: Path | None = None) -> ControlCenterResult:
    """Run the full-screen `狸 Tanukura · Bento` TUI inside any Code Puppy version (0.0.x or 1.0+)."""
    with _host_or_standalone_session():
        res = await asyncio.to_thread(run_control_center_flow, puppy_home=puppy_home)

    if res.loadout_changed and puppy_home is None:
        reload_active_puppy_agent()
    return res
