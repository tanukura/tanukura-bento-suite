"""Tests for Code Puppy Command Center Dashboard (`/t dash`) & Code Puppy 1.0 (`pup`) installer compatibility."""

from __future__ import annotations

import io
import sys
from pathlib import Path
from types import ModuleType

import pytest

from tanukura_bento.code_puppy import plugin as cp_plugin
from tanukura_bento.code_puppy.catalog import get_puppy_home, load_config
from tanukura_bento.code_puppy.commands import format_help_overview, handle_tanukura_command
from tanukura_bento.code_puppy.dashboard import (
    build_code_puppy_dashboard_app,
    render_code_puppy_dashboard_snapshot,
)
from tanukura_bento.installer import (
    install_into_harnesses,
    resolve_harness_paths,
    write_bento_runtime_shims,
)


def test_code_puppy_command_center_snapshot_and_interactive_toggle(tmp_path: Path) -> None:
    """Verify `/t dash` renders both dashboard views and toggles cartridges interactively."""
    puppy_home = tmp_path / ".code_puppy"
    help_txt = format_help_overview()
    assert "/t dash" in help_txt

    # 1. Headless snapshot via `/t dash --plain` (View 1 & View 2)
    snap_v1 = handle_tanukura_command(["dash", "--plain"], puppy_home=puppy_home)
    assert "CODE PUPPY · BENTO TELEMETRY" in snap_v1
    assert "CARTRIDGE LOADOUT" in snap_v1
    assert "Chroma Canon" in snap_v1

    snap_v2 = render_code_puppy_dashboard_snapshot(puppy_home=puppy_home, plain=True, view_index=1)
    assert "BENTO LOCALHOST MESH" in snap_v2
    assert "AI CODING HARNESS INSTALLATIONS" in snap_v2

    bento_empty = tmp_path / "bento_empty"
    snap_v3 = render_code_puppy_dashboard_snapshot(
        puppy_home=puppy_home,
        bento_home=bento_empty,
        plain=True,
        view_index=2,
    )
    assert "SPARK" in snap_v3.upper()
    assert "Samuri-Ronin" not in snap_v3
    assert "dgx-spark-01" not in snap_v3
    assert "(no samples yet)" in snap_v3

    from tanukura_bento.bus import BentoEventBus
    from tanukura_bento.telemetry import record_spark_telemetry

    bento_live = tmp_path / "bento_live"
    record_spark_telemetry(
        bento_home=bento_live,
        node_name="spark-node-01",
        model_id="qwen-live-32b",
        decode_tok_s=1337.5,
        prefill_tok_s=42100.0,
    )
    BentoEventBus(db_path=bento_live / "events.db").publish(
        "benchmark.recorded",
        source_app="spark-bench",
        payload={"node_id": "spark-node-02", "model": "codestral-live", "decode_tps": 80.17, "prefill_tps": 1420.5},
    )
    snap_v3_live = render_code_puppy_dashboard_snapshot(
        puppy_home=puppy_home,
        bento_home=bento_live,
        plain=True,
        view_index=2,
    )
    assert "spark-node-01" in snap_v3_live
    assert "1,337.5" in snap_v3_live
    assert "80.17" in snap_v3_live

    # 2. Interactive session: Tab from `tok_chart` -> `cartridges`, press Space to toggle Chroma Canon, switch to View 2, exit
    buf = io.StringIO()
    keys = iter(["tab", " ", "2", "q"])
    app, tracker = build_code_puppy_dashboard_app(
        puppy_home=puppy_home,
        size=lambda: (148, 36),
        output=buf,
        key_source=lambda: next(keys),
    )
    before_cfg = load_config(puppy_home)
    before_chroma = bool(before_cfg["enabled_cartridges"]["chroma-canon"])

    app.run()

    after_cfg = load_config(puppy_home)
    assert tracker["loadout_changed"] is True
    assert bool(after_cfg["enabled_cartridges"]["chroma-canon"]) is (not before_chroma)


def test_code_puppy_1_0_xdg_pup_detection_and_zero_inert_hooks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify compatibility with Mike's Code Puppy 1.0 (`pup`, `XDG_CONFIG_HOME`, project plugins & supported hooks)."""
    xdg_dir = tmp_path / "xdg_cfg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_dir))
    monkeypatch.delenv("TANUKURA_PUPPY_HOME", raising=False)

    # 1. XDG_CONFIG_HOME/code_puppy matches `code_puppy.identity.config_dir()`
    assert get_puppy_home() == (xdg_dir / "code_puppy").resolve()
    paths = resolve_harness_paths()
    assert paths["code-puppy"].root_dir == (xdg_dir / "code_puppy").resolve()

    # 2. `pup` binary detection works even before `~/.code_puppy` exists
    fake_home = tmp_path / "fresh_user"
    fake_home.mkdir()
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr("shutil.which", lambda cmd: "/usr/local/bin/pup" if cmd == "pup" else None)
    detected_paths = resolve_harness_paths(fake_home)
    assert detected_paths["code-puppy"].detected is True

    # 3. Shims & user-scope install record `tanukura_tui_root`, `_TANUKURA_TUI_SRC`, and `bento-dash.cmd`
    bento_home = tmp_path / "bento_home"
    shims = write_bento_runtime_shims(bento_home=bento_home)
    assert Path(shims["tanukura_tui_root"]).name == "tanukura-tui"
    assert Path(shims["dash_cmd_shim"]).exists()

    cp_home = tmp_path / "cp_user"
    inst = install_into_harnesses(
        ["code-puppy"],
        bento_home=bento_home,
        puppy_home=cp_home,
        sync_uc=False,
        target_version="1.0",
    )
    assert inst["ok"] is True
    init_py = cp_home / "plugins" / "tanukura" / "__init__.py"
    init_src = init_py.read_text(encoding="utf-8")
    assert not (cp_home / "plugins" / "tanukura" / "register_callbacks.py").exists()
    assert "_TANUKURA_TUI_SRC" in init_src
    assert "_resolve_tui_src" in init_src
    assert "TanukuraBentoPlugin" in init_src
    assert "class TanukuraPlugin(TanukuraBentoPlugin):" in init_src

    # 4. Project-scope install (`<repo>/.code_puppy/plugins/tanukura`) leaves zero `.pyc` files and approves SHA-256
    repo_dir = tmp_path / "sample_repo"
    repo_dir.mkdir()
    proj_res = cp_plugin.install_into_code_puppy(
        puppy_home=cp_home,
        project_root=repo_dir,
        sync_uc=False,
        target_version="1.0",
    )
    proj_plugin_dir = repo_dir / ".code_puppy" / "plugins" / "tanukura"
    assert proj_res["scope"] == "project"
    assert proj_res["project_trusted"] is True
    assert (proj_plugin_dir / "__init__.py").is_file()
    assert not (proj_plugin_dir / "register_callbacks.py").exists()
    assert list(proj_plugin_dir.rglob("*.pyc")) == []

    # 5. Simulate Code Puppy 1.0 (`code_puppy.callbacks` present, NO `code_puppy.command_line.command_registry`)
    #    and verify ONLY 1.0-supported hooks are registered (zero inert-hook warnings in `/puppy-plugins`!)
    registered_phases: list[str] = []
    fake_cp = ModuleType("code_puppy")
    fake_cb = ModuleType("code_puppy.callbacks")
    fake_cb.register_callback = lambda phase, fn, fail_closed=False: registered_phases.append(phase)  # type: ignore[attr-defined]
    fake_cp.callbacks = fake_cb  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "code_puppy", fake_cp)
    monkeypatch.setitem(sys.modules, "code_puppy.callbacks", fake_cb)
    monkeypatch.delitem(sys.modules, "code_puppy.command_line", raising=False)
    monkeypatch.delitem(sys.modules, "code_puppy.command_line.command_registry", raising=False)
    monkeypatch.setattr(cp_plugin, "_REGISTERED", False)

    assert cp_plugin.register_code_puppy_plugin() is True
    supported_1_0 = {
        "startup",
        "shutdown",
        "session_end",
        "custom_command",
        "custom_command_help",
        "load_prompt",
        "pre_tool_call",
        "post_tool_call",
        "run_shell_command",
        "register_tools",
        "user_prompt_submit",
        "agent_run_start",
        "agent_run_end",
        "interactive_turn_end",
        "interactive_turn_cancel",
    }
    assert set(registered_phases).issubset(supported_1_0)
    assert "register_agent_tools" not in registered_phases
    assert "register_completion_provider" not in registered_phases
