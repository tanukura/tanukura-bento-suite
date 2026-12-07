"""Tests for canonical Code Puppy TUI, `/tanukura` (`/t` / `/狸`) hub, and `install_into_code_puppy` in `tanukura-bento-suite`."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from typer.testing import CliRunner

from tanukura_bento import install_into_code_puppy
from tanukura_bento.cli import app
from tanukura_bento.code_puppy import (
    CARTRIDGES,
    ICON_ORANGE,
    TanukuraCompleter,
    format_fixed_footer_bar,
    format_marquee_container_text,
    handle_tanukura_command,
    render_bento_header_box,
    render_platform_preview,
    set_cartridge_enabled,
    strip_ansi,
    visual_cell_width,
)
from tanukura_bento.code_puppy.bento_ui import SLOT_DISABLED, fg_hex


def test_bento_suite_install_into_code_puppy_and_cli(tmp_path: Path) -> None:
    puppy_home = tmp_path / ".code_puppy"
    legacy_cc = puppy_home / "plugins" / "chroma_canon"
    legacy_cc.mkdir(parents=True)
    (legacy_cc / "register_callbacks.py").write_text("# legacy", encoding="utf-8")

    # 1. Explicit 0.0.x legacy install writes register_callbacks.py & UC wrappers
    res = install_into_code_puppy(
        puppy_home=puppy_home,
        sync_uc=True,
        clean_legacy_bridges=True,
        target_version="0.0.x",
    )
    assert res["installed"] is True
    assert res["owner"] == "tanukura-bento-suite"
    assert res["target_version"] == "0.0.x"
    assert not legacy_cc.exists()

    reg_file = puppy_home / "plugins" / "tanukura" / "register_callbacks.py"
    assert reg_file.exists()
    reg_source = reg_file.read_text(encoding="utf-8")
    assert "from tanukura_bento.code_puppy.plugin import register_code_puppy_plugin" in reg_source

    # Toggle cartridge updates UC `enabled` flag in 0.0.x
    set_cartridge_enabled("sonic-synthesis", True, puppy_home=puppy_home, reload_agent=False)
    ss_uc = (puppy_home / "plugins" / "universal_constructor" / "bento" / "sonic_synthesis.py").read_text(encoding="utf-8")
    assert '"enabled": True' in ss_uc

    # 2. Upgrading same puppy_home to 1.0 removes stale register_callbacks.py & UC wrappers
    res_v1 = install_into_code_puppy(
        puppy_home=puppy_home,
        sync_uc=True,
        clean_legacy_bridges=True,
        target_version="1.0",
    )
    assert res_v1["installed"] is True
    assert res_v1["target_version"] == "1.0"
    assert not reg_file.exists()
    init_file = puppy_home / "plugins" / "tanukura" / "__init__.py"
    assert init_file.exists()
    init_src = init_file.read_text(encoding="utf-8")
    assert "TanukuraBentoPlugin" in init_src
    assert "class TanukuraPlugin(TanukuraBentoPlugin):" in init_src
    assert not (puppy_home / "plugins" / "universal_constructor" / "bento" / "sonic_synthesis.py").exists()

    # Verify CLI `bento install-puppy --json`
    runner = CliRunner()
    cli_home = tmp_path / ".code_puppy_cli"
    cli_res = runner.invoke(app, ["install-puppy", "--puppy-home", str(cli_home), "--no-uc-sync", "--json"])
    assert cli_res.exit_code == 0
    assert '"owner": "tanukura-bento-suite"' in cli_res.stdout

    # Verify CLI `bento puppy help`
    help_res = runner.invoke(app, ["puppy", "help"])
    assert help_res.exit_code == 0
    assert "/tanukura" in help_res.stdout and "/t" in help_res.stdout and "/狸" in help_res.stdout


def test_bento_ui_standard_orange_preset_and_marquee(tmp_path: Path) -> None:
    # 1. Orange preset diamond (`ICON_ORANGE = "#FB923C"`)
    preview = render_platform_preview("preset:visual", [], {"enabled_cartridges": {}}, tmp_path)
    assert fg_hex(ICON_ORANGE) in preview
    assert "◆" in strip_ansi(preview)

    # 2. Exact visual cell width across all 3 lines of every cartridge Bento box
    for spec in CARTRIDGES:
        box = render_bento_header_box("TANUKURA · BENTO CARTRIDGE", spec.name, spec.cli_alias)
        assert len({visual_cell_width(line) for line in box}) == 1
        assert f"({spec.cli_alias})" in strip_ansi(box[1])

    # 3. Continuous wraparound scroll when overflowing `[]` (no dead pause; static when fitting)
    assert format_marquee_container_text("Cartridge · Mesh Marshal", 5.0) == "Cartridge · Mesh Marshal"
    sec = "Cartridge · Novel Nomenclature"
    assert format_marquee_container_text(sec, 0.0, step_sec=0.18) == "Cartridge · Novel Nomenc"
    assert format_marquee_container_text(sec, 0.19, step_sec=0.18) == "Cartridge · ovel Nomencl"
    assert format_marquee_container_text(sec, 0.37, step_sec=0.18) == "Cartridge · vel Nomencla"
    assert format_marquee_container_text(sec, 1.09, step_sec=0.18) == "Cartridge · Nomenclature"
    # Wraps seamlessly across the 3-space gap back into "Novel..."
    assert format_marquee_container_text(sec, 1.81, step_sec=0.18) == "Cartridge · nclature   N"

    # 4. Fixed X positions across sections & dark-greyed unavailable slots
    b1 = format_fixed_footer_bar("Cartridge · Mesh Marshal", {"tab", "move", "select", "toggle", "standards", "settings", "web", "exit"})
    b2 = format_fixed_footer_bar("Functions · Web Hub", {"tab", "move", "select", "settings", "web", "exit"})
    assert f"{fg_hex(SLOT_DISABLED)}Space toggle" in b2
    p1, p2 = strip_ansi(b1), strip_ansi(b2)
    for tok in ("Tab section", "↑/↓ move", "Enter open", "Space toggle", "s specs", "j json", "i settings", "w web", "Esc back", "Ctrl+Q exit"):
        assert visual_cell_width(p1[: p1.index(tok)]) == visual_cell_width(p2[: p2.index(tok)])

    # 5. Completer works across /tanukura, /t, /狸 in alphabetical order
    comp = TanukuraCompleter()
    top_doc = SimpleNamespace(text_before_cursor="/t ", cursor_position=len("/t "))
    top_items = [c.text for c in comp.get_completions(top_doc, None)]
    assert top_items == sorted(top_items, key=str.lower)
    assert {"api", "bento", "dash", "image", "manifest", "oauth", "sandbox", "tensor", "tui", "workflows"}.issubset(top_items)

    doc = SimpleNamespace(text_before_cursor="/狸 image ", cursor_position=len("/狸 image "))
    assert [c.text for c in comp.get_completions(doc, None)] == ["convert", "diff", "inspect", "standards", "validate"]

    for sub in ("api", "bento", "enable", "manifest", "oauth", "preset", "sandbox", "tensor", "workflow"):
        sub_txt = f"/t {sub} "
        sub_doc = SimpleNamespace(text_before_cursor=sub_txt, cursor_position=len(sub_txt))
        sub_items = [c.text for c in comp.get_completions(sub_doc, None)]
        assert sub_items == sorted(sub_items, key=str.lower), f"/t {sub} completions not alphabetical: {sub_items}"

    out = handle_tanukura_command(["help"], puppy_home=tmp_path)
    assert "/t image" in out
    help_subcmds = [
        line.strip().split()[1]
        for line in out.splitlines()
        if line.startswith("  /t ") and len(line.strip().split()) >= 2 and not line.strip().startswith("/t   ")
    ]
    # Control section (before Studio section) and Studio section are each strictly alphabetical
    studio_start = help_subcmds.index("audio")
    assert help_subcmds[:studio_start] == sorted(help_subcmds[:studio_start])
    assert help_subcmds[studio_start:] == sorted(help_subcmds[studio_start:])


def test_durability_zero_termflow_and_code_puppy_1_0_compat(tmp_path: Path, monkeypatch: object) -> None:
    """Prove the TUI & plugin work with ZERO `termflow` and ZERO `code_puppy.command_line` (1.0 compat)."""
    import io
    import sys
    from types import ModuleType

    import tanukura_bento.code_puppy.plugin as cp_plugin
    from tanukura_bento.code_puppy.tui import build_tanukura_menu, run_control_center_flow

    # 1. Run full interactive TUI flow in Bento's own Python env (where `termflow` is NOT installed!)
    assert "termflow" not in sys.modules
    puppy_home = tmp_path / ".code_puppy"
    buf = io.StringIO()
    keys = iter(["e", "escape"])

    def _factory(c: dict, b: list, **kw: object) -> object:
        return build_tanukura_menu(
            c,
            b,
            size=lambda: (145, 30),
            output=buf,
            key_source=lambda: next(keys),
            **kw,
        )

    res = run_control_center_flow(puppy_home=puppy_home, menu_factory=_factory, open_browser=False)
    assert res.loadout_changed is True
    assert "TANUKURA · BENTO CARTRIDGE" in buf.getvalue()

    # 2. Simulate Code Puppy 1.0 (`code_puppy.callbacks` ONLY — `code_puppy.command_line` removed!)
    hooks: dict[str, list[object]] = {}
    fake_cp = ModuleType("code_puppy")
    fake_cb = ModuleType("code_puppy.callbacks")

    def _reg_cb(hook: str, fn: object) -> None:
        hooks.setdefault(hook, []).append(fn)

    fake_cb.register_callback = _reg_cb  # type: ignore[attr-defined]
    fake_cp.callbacks = fake_cb  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "code_puppy", fake_cp)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "code_puppy.callbacks", fake_cb)  # type: ignore[attr-defined]
    monkeypatch.setattr(cp_plugin, "_REGISTERED", False)  # type: ignore[attr-defined]

    assert cp_plugin.register_code_puppy_plugin() is True
    assert "custom_command" in hooks and "custom_command_help" in hooks
    help_entries = hooks["custom_command_help"][0]()  # type: ignore[operator]
    assert ("tanukura", "狸 Tanukura Bento Suite — TUI control center & studio tools") in help_entries


def test_three_containers_tab_red_outline_space_toggle_and_custom_presets(tmp_path: Path) -> None:
    """Verify 3-box Tab navigation, red/grey outlines, Space toggle, j JSON standards view, and custom presets."""
    import io

    import pytest

    from tanukura_bento.code_puppy import (
        TANUKURA_RED,
        apply_loadout_preset,
        build_tanukura_menu,
        create_or_update_custom_preset,
        delete_custom_preset,
        list_ordered_presets,
        load_config,
        render_formatted_standards,
        render_highlighted_json,
        reorder_preset,
        run_control_center_flow,
        update_suite_setting,
    )
    from tanukura_bento.code_puppy.commands import dispatch_studio_subcommand
    from tanukura_bento.code_puppy.vt_tui import BentoPager

    puppy_home = tmp_path / ".code_puppy"

    # 1. Protected built-in presets CANNOT be deleted; custom presets can be created, reordered & deleted
    for builtin_id in ("visual", "minimal", "full"):
        with pytest.raises(ValueError, match="cannot be deleted"):
            delete_custom_preset(builtin_id, puppy_home=puppy_home)

    created = create_or_update_custom_preset(
        "Docs & Audio Lab",
        ["folio-forge", "sonic-synthesis"],
        puppy_home=puppy_home,
    )
    assert created["id"] == "docs-audio-lab"

    # Move custom preset all the way to #1 in preset_order
    reorder_preset("docs-audio-lab", -1, puppy_home=puppy_home)
    reorder_preset("docs-audio-lab", -1, puppy_home=puppy_home)
    reorder_preset("docs-audio-lab", -1, puppy_home=puppy_home)
    ordered = list_ordered_presets(puppy_home=puppy_home)
    assert ordered[0]["id"] == "docs-audio-lab"

    apply_loadout_preset("docs-audio-lab", puppy_home=puppy_home, reload_agent=False)
    cfg = load_config(puppy_home)
    assert cfg["enabled_cartridges"]["folio-forge"] is True
    assert cfg["enabled_cartridges"]["sonic-synthesis"] is True
    assert cfg["enabled_cartridges"]["chroma-canon"] is False

    # 2. Space bar toggles cartridge ON/OFF & Tab switches between 3 containers (Red active, Dark-Grey inactive)
    frames_captured: list[list[str]] = []
    # Tab -> Box 1 (Functions), Tab -> Box 2 (Presets), Tab -> Box 0 (Cartridges), Space -> toggle Chroma Canon ON!
    keys = iter(["tab", "tab", "tab", " ", "escape"])
    buf = io.StringIO()

    def _factory(c: dict, b: list, **kw: object) -> object:
        menu_obj = build_tanukura_menu(
            c,
            b,
            size=lambda: (154, 34),
            output=buf,
            key_source=lambda: (frames_captured.append(menu_obj._frame()), next(keys))[1],
            **kw,
        )
        return menu_obj

    res = run_control_center_flow(puppy_home=puppy_home, menu_factory=_factory, open_browser=False)
    assert res.loadout_changed is True
    assert load_config(puppy_home)["enabled_cartridges"]["chroma-canon"] is True

    # Frame 0: Box 0 (薬莢 BENTO CARTRIDGES) has TANUKURA_RED outline; Box 1 & 2 have SLOT_DISABLED dark grey
    # Also verify red T-junction rules (`───┬───` on row 1, continuous red `│`, `───┴───` on row -2),
    # warm TANUKURA_CREAM header, 2-col left Bento alignment (`╭─ 薬莢` over `│> [`), and Seigaiha fade!
    from tanukura_bento.code_puppy.bento_ui import (
        CANVAS_CIRCLE_GREY,
        CANVAS_CIRCLE_NEAR_BLACK,
        TANUKURA_CREAM,
        compute_pane_gutter,
    )

    f0 = frames_captured[0]
    f0_joined = "\n".join(f0)
    assert "薬莢" in strip_ansi(f0_joined)
    assert "関数" in strip_ansi(f0_joined)
    assert "初期設定" in strip_ansi(f0_joined)

    # Row 0: Cream title (`Tanukura · Bento Control Center`) with zero Braille pattern
    assert f"{fg_hex(TANUKURA_CREAM)}Tanukura · Bento Control Center" in f0[0]
    assert not any(0x2800 <= ord(ch) <= 0x28FF for ch in strip_ansi(f0[0]))
    # Row -1: Pinned footer bar with zero Braille pattern
    assert not any(0x2800 <= ord(ch) <= 0x28FF for ch in strip_ansi(f0[-1]))

    # Row 1 & Row -2: Full-width Hanko Red horizontal rules connected by `┬` and `┴` to continuous red `│`
    assert f0[1].startswith(f"{fg_hex(TANUKURA_RED)}─") and "┬" in strip_ansi(f0[1])
    assert f0[-2].startswith(f"{fg_hex(TANUKURA_RED)}─") and "┴" in strip_ansi(f0[-2])
    j_col = strip_ansi(f0[1]).index("┬")
    assert strip_ansi(f0[-2]).index("┴") == j_col
    for body_row in f0[2:-2]:
        # Every body row from top to bottom has the continuous red `│` at exact column `j_col`!
        plain_body = strip_ansi(body_row)
        assert visual_cell_width(plain_body) >= j_col
        assert f"{fg_hex(TANUKURA_RED)}│" in body_row

    # Bento left alignment: `╭─ 薬莢` and `│> [` (no extra space before `>`, `[` aligned under `薬`)
    cart_top_f0 = next(ln for ln in f0 if "BENTO CARTRIDGES" in ln)
    cart_row1_f0 = next(ln for ln in f0 if "Chroma Canon" in ln)
    func_top_f0 = next(ln for ln in f0 if "FUNCTIONS" in ln)
    assert f"{fg_hex(TANUKURA_RED)}╭─ " in cart_top_f0
    assert f"{fg_hex(SLOT_DISABLED)}╭─ " in func_top_f0
    plain_top = strip_ansi(cart_top_f0)
    plain_r1 = strip_ansi(cart_row1_f0)
    expected_margin = compute_pane_gutter(153)
    assert plain_top.index("╭") == expected_margin and plain_top[expected_margin:].startswith("╭─ 薬莢")
    assert plain_r1.index("│") == expected_margin and plain_r1[expected_margin:].startswith("│> [")
    # Zero Braille background inside Bento interior, and right wall `╮` is NEVER clipped!
    assert "╮" in plain_top
    l_wall = plain_r1.index("│")
    r_wall = plain_r1.index("│", l_wall + 1)
    r_wall_col = visual_cell_width(plain_r1[:r_wall])
    assert j_col - r_wall_col - 1 == expected_margin  # Symmetric left & right visual column margins!
    bento_inner = plain_r1[l_wall + 1 : r_wall]
    assert not any(0x2800 <= ord(ch) <= 0x28FF for ch in bento_inner)

    # Open blank space has dark-dark-grey Seigaiha circles AND 1-char fade to almost-black!
    assert fg_hex(CANVAS_CIRCLE_GREY) in f0_joined
    assert fg_hex(CANVAS_CIRCLE_NEAR_BLACK) in f0_joined

    # Frame 1 (after first Tab): Box 1 (FUNCTIONS) now has TANUKURA_RED outline; Box 0 is dark grey!
    cart_top_f1 = next(ln for ln in frames_captured[1] if "BENTO CARTRIDGES" in ln)
    func_top_f1 = next(ln for ln in frames_captured[1] if "FUNCTIONS" in ln)
    assert f"{fg_hex(SLOT_DISABLED)}╭─ " in cart_top_f1
    assert f"{fg_hex(TANUKURA_RED)}╭─ " in func_top_f1

    # 3. Beautiful Standards view + 'j' live toggle to Raw JSON inside BentoPager!
    raw_svg_std = dispatch_studio_subcommand("image", ["standards"])
    formatted_lines = render_formatted_standards("Chroma Canon", raw_svg_std)
    json_lines = render_highlighted_json("Chroma Canon", raw_svg_std)
    assert any("Formatted Specification View" in strip_ansi(ln) for ln in formatted_lines)
    assert any("Normative Rules & Invariants:" in strip_ansi(ln) for ln in formatted_lines)

    p_modes: list[bool] = []
    p_keys = iter(["j", "j", "q"])
    p_buf = io.StringIO()
    pager = BentoPager(
        "Standards",
        formatted_lines,
        json_lines=json_lines,
        footer_fn=lambda el, in_j: format_fixed_footer_bar("Standards", {"move", "json", "back", "exit"}, elapsed_sec=el),
        output=p_buf,
        size=lambda: (140, 30),
        key_source=lambda: (p_modes.append(pager.in_json_mode), next(p_keys))[1],
    )
    pager.run()
    assert p_modes == [False, True, False]

    # 4. Delete custom preset & update suite settings cleanly
    delete_custom_preset("docs-audio-lab", puppy_home=puppy_home)
    assert all(p["id"] != "docs-audio-lab" for p in list_ordered_presets(puppy_home=puppy_home))
    update_suite_setting("token_budget_ceiling", 2500, puppy_home=puppy_home)
    assert load_config(puppy_home)["settings"]["token_budget_ceiling"] == 2500


