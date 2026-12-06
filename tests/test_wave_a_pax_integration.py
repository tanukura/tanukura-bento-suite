"""Wave A regression & integration tests (`WA-01`..`WA-07`) for `tanukura-bento-suite`."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import sys
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import anyio
import pytest

from tanukura_bento.bus import BentoEventBus
from tanukura_bento.code_puppy import (
    CARTRIDGES,
    TanukuraBentoPlugin,
    TanukuraPluginSettings,
    detect_code_puppy_target_version,
    get_cartridge_stats,
    get_pax_workspaces_dir,
    get_puppy_runtime_state_dir,
    install_into_code_puppy,
    list_pax_workspaces,
    load_config,
    read_recent_bento_events,
    reload_active_puppy_agent,
    resolve_pax_workspace_registry_dir,
    run_control_center_tui,
)
from tanukura_bento.code_puppy import pax_plugin as pax_mod
from tanukura_bento.code_puppy._tui_bridge import ensure_tanukura_tui_on_path
from tanukura_bento.code_puppy.commands import handle_tanukura_command
from tanukura_bento.installer import (
    inspect_harness_installations,
    install_into_harnesses,
    uninstall_from_harnesses,
)

SUITE_ROOT = Path(__file__).resolve().parents[1]


def test_wa03_read_recent_bento_events_uses_payload_column_and_unwraps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bento_home = tmp_path / "bento_home"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))

    bus = BentoEventBus(db_path=bento_home / "events.db")
    bus.publish("model.verified", "model-mapper", {"model": "qwen3", "ok": True}, push_to_peers=False)
    bus.publish("pr.reviewed", "pr-proctor", {"pr": 42}, push_to_peers=False)

    assert read_recent_bento_events(0) == []
    assert read_recent_bento_events(-3) == []

    events = read_recent_bento_events(limit=10)
    assert len(events) == 2
    assert [e["topic"] for e in events] == ["model.verified", "pr.reviewed"]
    assert events[0]["source_app"] == "model-mapper"
    assert events[0]["payload"] == {"model": "qwen3", "ok": True}
    assert events[1]["payload"] == {"pr": 42}

    rendered = handle_tanukura_command(["bento", "events", "5"])
    assert "model.verified" in rendered
    assert "qwen3" in rendered


def test_wa06_cross_platform_paths_uc_gate_and_pax_workspaces(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. `_tui_bridge` honors `TANUKURA_BENTO_HOME` -> `installation.json`
    bento_home = tmp_path / "xdg_data" / "tanukura" / "bento"
    bento_home.mkdir(parents=True)
    custom_tui = tmp_path / "custom_tui"
    (custom_tui / "src").mkdir(parents=True)
    (bento_home / "installation.json").write_text(
        json.dumps({"tanukura_tui_root": str(custom_tui)}),
        encoding="utf-8",
    )
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))
    monkeypatch.delitem(sys.modules, "tanukura_tui", raising=False)
    ensure_tanukura_tui_on_path()
    # Function runs cleanly without APPDATA error
    assert (bento_home / "installation.json").is_file()

    # 2. `get_cartridge_stats(spec=None)` returns all 8 with "warnings" & gates UC warnings on 1.0
    v1_home = tmp_path / "cp_v1"
    install_into_code_puppy(puppy_home=v1_home, sync_uc=False, target_version="1.0")
    all_stats_v1 = get_cartridge_stats(None, puppy_home=v1_home)
    assert isinstance(all_stats_v1, list) and len(all_stats_v1) == len(CARTRIDGES)
    chroma_v1 = next(s for s in all_stats_v1 if s["id"] == "chroma-canon")
    assert chroma_v1["health"] == "ok"
    assert chroma_v1["warnings"] == []

    v0_home = tmp_path / "cp_v0"
    install_into_code_puppy(puppy_home=v0_home, sync_uc=False, target_version="0.0.x")
    chroma_v0 = get_cartridge_stats(CARTRIDGES[0], puppy_home=v0_home)
    assert chroma_v0["health"] == "warning"
    assert any("Missing UC wrapper" in w for w in chroma_v0["warnings"])

    # 3. Pax workspace registry resolution & safe reading
    xdg_state = tmp_path / "xdg_state"
    monkeypatch.setenv("XDG_STATE_HOME", str(xdg_state))
    monkeypatch.delenv("TANUKURA_PUPPY_HOME", raising=False)
    assert get_puppy_runtime_state_dir() == (xdg_state / "code_puppy").resolve()
    reg_dir = resolve_pax_workspace_registry_dir()
    assert reg_dir == get_pax_workspaces_dir()
    assert reg_dir == (xdg_state / "code_puppy" / "workspaces" / "registry").resolve()

    ws_good = reg_dir / "ws-001"
    ws_good.mkdir(parents=True)
    (ws_good / "workspace.json").write_text(
        json.dumps({"id": "ws-001", "kind": "worktree", "branch": "feat/pax"}),
        encoding="utf-8",
    )
    ws_bad = reg_dir / "ws-bad"
    ws_bad.mkdir(parents=True)
    (ws_bad / "workspace.json").write_text("{corrupt", encoding="utf-8")

    workspaces = list_pax_workspaces()
    assert workspaces == [{"id": "ws-001", "kind": "worktree", "branch": "feat/pax"}]


def test_wa02_dual_installer_v1_cleanup_mcp_store_and_project_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Guard find_spec against sys.modules["pydantic_ai_pax"] = None
    monkeypatch.setitem(sys.modules, "pydantic_ai_pax", None)  # type: ignore[arg-type]
    monkeypatch.delenv("TANUKURA_CODE_PUPPY_TARGET", raising=False)
    assert detect_code_puppy_target_version(tmp_path / "cp", target_version="0.0.x") == "0.0.x"
    assert detect_code_puppy_target_version(tmp_path / "cp", target_version="1.0") == "1.0"

    # Project validation upfront
    with pytest.raises(FileNotFoundError):
        install_into_code_puppy(puppy_home=tmp_path / "cp", project_root=tmp_path / "does_not_exist")
    not_dir = tmp_path / "file.txt"
    not_dir.write_text("x", encoding="utf-8")
    with pytest.raises(NotADirectoryError):
        install_into_code_puppy(puppy_home=tmp_path / "cp", project_root=not_dir)

    # User-scope 1.0 install removes stale register_callbacks.py, stale UC files, and duplicate mcp.json entry
    cp_home = tmp_path / "cp_user"
    bento_home = tmp_path / "bento_home"
    plugin_dir = cp_home / "plugins" / "tanukura"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "register_callbacks.py").write_text("# stale 0.0.x", encoding="utf-8")
    uc_bento = cp_home / "plugins" / "universal_constructor" / "bento"
    uc_bento.mkdir(parents=True)
    (uc_bento / "chroma_canon.py").write_text("# stale uc", encoding="utf-8")
    (cp_home / "mcp.json").write_text(
        json.dumps({"servers": {"tanukura-bento": {"command": "old"}, "other": {"command": "keep"}}}),
        encoding="utf-8",
    )

    inst = install_into_harnesses(
        ["code-puppy"],
        user_home=tmp_path,
        bento_home=bento_home,
        puppy_home=cp_home,
        target_version="1.0",
    )
    assert inst["ok"] is True
    rep = inst["installed_harnesses"][0]
    assert rep["mechanism"] == "native-pax-plugin + control-plane-mcp + abi-worker"
    assert rep["uc_synced"] == 0
    assert not (plugin_dir / "register_callbacks.py").exists()
    assert not (uc_bento / "chroma_canon.py").exists()

    init_text = (plugin_dir / "__init__.py").read_text(encoding="utf-8")
    assert "TANUKURA_BENTO_HOME" in init_text
    assert "_TANUKURA_TOOLS_SITES" in init_text
    assert "class TanukuraPlugin(TanukuraBentoPlugin):" in init_text

    mcp_after = json.loads((cp_home / "mcp.json").read_text(encoding="utf-8"))
    assert "tanukura-bento" in mcp_after["servers"]
    assert "--control-plane-only" in mcp_after["servers"]["tanukura-bento"]["args"]
    assert "other" in mcp_after["servers"]

    audit = inspect_harness_installations(user_home=tmp_path, puppy_home=cp_home)
    cp_status = next(h for h in audit["harnesses"] if h["harness"] == "code-puppy")
    assert cp_status["installed"] is True

    # Project-scope 1.0 install records SHA-256 in config.db approved_files and writes zero .pyc
    proj_repo = tmp_path / "repo"
    proj_repo.mkdir()
    proj_res = install_into_code_puppy(
        puppy_home=cp_home,
        project_root=proj_repo,
        target_version="1.0",
    )
    assert proj_res["project_trusted"] is True
    proj_init = proj_repo / ".code_puppy" / "plugins" / "tanukura" / "__init__.py"
    assert proj_init.is_file()
    assert list((proj_repo / ".code_puppy").rglob("*.pyc")) == []

    expected_sha = hashlib.sha256(proj_init.read_bytes()).hexdigest()
    conn = sqlite3.connect(cp_home / "config.db")
    try:
        row = conn.execute("SELECT sha256 FROM approved_files WHERE path = ?", (str(proj_init.resolve()),)).fetchone()
    finally:
        conn.close()
    assert row is not None and row[0] == expected_sha

    # Audit sees the project-scoped plugin, not just the user-scoped one
    proj_audit = inspect_harness_installations(user_home=tmp_path, puppy_home=cp_home, project_root=proj_repo)
    assert next(h for h in proj_audit["harnesses"] if h["harness"] == "code-puppy")["installed"] is True

    # `--project` removes the project-scoped plugin and revokes its SHA-256 approval
    rem = uninstall_from_harnesses(["code-puppy"], user_home=tmp_path, puppy_home=cp_home, project_root=proj_repo)
    assert "code-puppy" in rem["removed_from"]
    assert not plugin_dir.exists()
    assert not proj_init.parent.exists()
    assert str(proj_init.parent) in rem["removed_paths"]
    assert str(proj_init.resolve()) in rem["revoked_approvals"]

    conn = sqlite3.connect(cp_home / "config.db")
    try:
        left = conn.execute("SELECT 1 FROM approved_files WHERE path = ?", (str(proj_init.resolve()),)).fetchone()
    finally:
        conn.close()
    assert left is None


def test_wa01_and_wa05_pax_plugin_commands_capabilities_hooks_and_reload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TANUKURA_PUPPY_HOME", str(tmp_path / ".code_puppy"))
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(tmp_path / "bento_home"))

    # Install fake pydantic_ai_pax & pydantic_ai modules to exercise create_pax_plugin_class()
    class _FakePlugin[S, D]:
        scope = "session"
        settings_type = TanukuraPluginSettings

        def __class_getitem__(cls, item: Any) -> Any:
            return cls

        def __init__(self, host: Any, settings: Any) -> None:
            self.host = host
            self._settings = settings

        @property
        def settings(self) -> Any:
            return self._settings

        @classmethod
        def from_host(cls, host: Any) -> Any:
            return cls(host, host.settings(cls.settings_type))

    class _FakeCommand:
        def __init__(self, **kw: Any) -> None:
            for k, v in kw.items():
                setattr(self, k, v)

    class _FakeFieldRow:
        def __init__(self, **kw: Any) -> None:
            for k, v in kw.items():
                setattr(self, k, v)

    class _FakeSettingsMenu:
        def __init__(self, **kw: Any) -> None:
            for k, v in kw.items():
                setattr(self, k, v)

    class _FakeSkip(Exception):
        pass

    class _FakeFT:
        def __init__(self, *, id: str | None = None, instructions: str | None = None) -> None:
            self.id = id
            self.instructions = instructions
            self.tools: dict[str, Any] = {}

        def tool_plain(self, *, name: str, metadata: dict[str, Any] | None = None) -> Any:
            def _dec(fn: Any) -> Any:
                self.tools[name] = SimpleNamespace(name=name, function=fn, metadata=dict(metadata or {}))
                return fn

            return _dec

    class _FakeToolset:
        def __init__(self, toolset: Any, *, id: str | None = None, description: str | None = None, defer_loading: bool = False) -> None:
            self.toolset = toolset
            self.id = id
            self.description = description
            self.defer_loading = defer_loading

    class _FakeHooks:
        def __init__(self, *, id: str | None = None) -> None:
            self.id = id
            self._before: list[Any] = []
            self._after: list[Any] = []
            outer = self

            class _On:
                def before_tool_execute(self, fn: Any) -> Any:
                    outer._before.append(fn)
                    return fn

                def after_tool_execute(self, fn: Any) -> Any:
                    outer._after.append(fn)
                    return fn

            self.on = _On()

        async def before_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any) -> Any:
            cur = args
            for fn in self._before:
                cur = await fn(ctx, call=call, tool_def=tool_def, args=cur)
            return cur

        async def after_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, result: Any) -> Any:
            cur = result
            for fn in self._after:
                cur = await fn(ctx, call=call, tool_def=tool_def, args=args, result=cur)
            return cur

    fake_pax = ModuleType("pydantic_ai_pax")
    fake_pax_plugins = ModuleType("pydantic_ai_pax.plugins")
    fake_pax_plugins.Plugin = _FakePlugin  # type: ignore[attr-defined]
    fake_pax_plugins.PluginHost = object  # type: ignore[attr-defined]
    fake_pax_plugins.PluginScope = str  # type: ignore[attr-defined]
    fake_pax_menus = ModuleType("pydantic_ai_pax.plugins.menus")
    fake_pax_menus.FieldRow = _FakeFieldRow  # type: ignore[attr-defined]
    fake_pax_menus.FieldSource = object  # type: ignore[attr-defined]
    fake_pax_menus.SettingsMenu = _FakeSettingsMenu  # type: ignore[attr-defined]
    fake_pax_cmds = ModuleType("pydantic_ai_pax.commands")
    fake_pax_cmds.Command = _FakeCommand  # type: ignore[attr-defined]

    fake_pai = ModuleType("pydantic_ai")
    fake_pai_caps = ModuleType("pydantic_ai.capabilities")
    fake_pai_caps.Hooks = _FakeHooks  # type: ignore[attr-defined]
    fake_pai_caps.Toolset = _FakeToolset  # type: ignore[attr-defined]
    fake_pai_exc = ModuleType("pydantic_ai.exceptions")
    fake_pai_exc.SkipToolExecution = _FakeSkip  # type: ignore[attr-defined]
    fake_pai_ts = ModuleType("pydantic_ai.toolsets")
    fake_pai_ft = ModuleType("pydantic_ai.toolsets.function")
    fake_pai_ft.FunctionToolset = _FakeFT  # type: ignore[attr-defined]

    for mod_name, mod_obj in (
        ("pydantic_ai_pax", fake_pax),
        ("pydantic_ai_pax.plugins", fake_pax_plugins),
        ("pydantic_ai_pax.plugins.menus", fake_pax_menus),
        ("pydantic_ai_pax.commands", fake_pax_cmds),
        ("pydantic_ai", fake_pai),
        ("pydantic_ai.capabilities", fake_pai_caps),
        ("pydantic_ai.exceptions", fake_pai_exc),
        ("pydantic_ai.toolsets", fake_pai_ts),
        ("pydantic_ai.toolsets.function", fake_pai_ft),
    ):
        monkeypatch.setitem(sys.modules, mod_name, mod_obj)

    reload_calls: list[str] = []
    saved_payloads: list[Any] = []

    class _FakePluginsCatalog:
        async def reload(self, name: str) -> None:
            reload_calls.append(name)

    class _FakeHost:
        name = "tanukura"
        plugins = _FakePluginsCatalog()
        settings_database = None
        _settings = TanukuraPluginSettings()

        def settings(self, model_cls: type[Any]) -> Any:
            return model_cls()

        def save_settings(self, val: Any) -> None:
            saved_payloads.append(val)
            self._settings = val

    plugin_cls = pax_mod.create_pax_plugin_class()
    assert plugin_cls.scope == "process"
    assert plugin_cls.settings_model is TanukuraPluginSettings
    assert TanukuraBentoPlugin.scope == "process"
    assert callable(run_control_center_tui)

    host = _FakeHost()
    plugin = plugin_cls.from_host(host)

    async def _exercise() -> None:
        await plugin.prepare()

        # Commands: /tanukura, /t, /狸 + completion + reload on preset change
        cmds = {c.name: c for c in plugin.get_commands()}
        assert set(cmds.keys()) == {"tanukura", "t", "狸"}
        assert cmds["狸"].complete(["image", ""]) == ["inspect", "validate", "convert", "diff", "standards"]

        # The screens are menus a streaming turn cannot observe, so pax opens them over it
        for name in ("tanukura", "t", "狸"):
            assert cmds[name].during_turn is True
            assert set(cmds[name].during_turn_subcommands) == {"tui", "settings", "themes"}

        out = await cmds["狸"].handler(["preset", "minimal"])
        assert "minimal" in out.lower()
        assert reload_calls == ["tanukura"]

        # Capabilities reflect new minimal loadout (cipher-crest + vm-vanguard) with defer_loading=True
        caps = plugin.get_capabilities()
        toolsets = [c for c in caps if isinstance(c, _FakeToolset)]
        assert {ts.id for ts in toolsets} == {"cipher-crest", "vm-vanguard"}
        for ts in toolsets:
            assert ts.defer_loading is True
            for tool in ts.toolset.tools.values():
                assert tool.metadata.get("code_mode_native") is True

        # Hooks block UNTRUSTED_EXTERNAL taint on egress tools
        hooks_cap = next(c for c in caps if isinstance(c, _FakeHooks))
        with pytest.raises(_FakeSkip):
            await hooks_cap.before_tool_execute(
                SimpleNamespace(deps=SimpleNamespace(taint_level="UNTRUSTED_EXTERNAL")),
                call=SimpleNamespace(tool_name="bento_egress_post"),
                tool_def=SimpleNamespace(name="bento_egress_post", metadata={}),
                args={"url": "https://example.com"},
            )
        ok_args = await hooks_cap.before_tool_execute(
            SimpleNamespace(deps=None),
            call=SimpleNamespace(tool_name="svg_validate"),
            tool_def=SimpleNamespace(name="svg_validate", metadata={}),
            args={"svg": "<svg/>"},
        )
        assert ok_args == {"svg": "<svg/>"}

        # SettingsMenu exposes preset + 6 TUI rows + sync row with choices and persistence
        menu = plugin.settings_menu()
        rows = {r.key: r for r in menu.source.rows()}
        assert {"preset", "look_style", "theme", "background_style", "wave_animation", "wave_count", "rain_intensity", "apply_theme_to_pax_host"}.issubset(rows.keys())
        for r in rows.values():
            assert len(r.choices) >= 2
            assert r.allow_custom is False
        assert menu.source.problem(rows["preset"], "") is not None
        msg = menu.source.apply(rows["preset"], "visual")
        assert isinstance(msg, str) and "Visual" in msg
        assert load_config()["enabled_cartridges"]["chroma-canon"] is True
        assert saved_payloads

    asyncio.run(_exercise())

    # Out-of-band reload_active_puppy_agent() triggers active Pax host reload
    reload_calls.clear()
    assert reload_active_puppy_agent() is True
    assert reload_calls == ["tanukura"]

    # After session end, host is unregistered
    asyncio.run(plugin.on_session_end(SimpleNamespace(reason="exit")))
    assert reload_active_puppy_agent() is False


def test_wa04_and_wa07_pyproject_pins_and_sole_entry_point() -> None:
    pyproject_text = (SUITE_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"pydantic>=2.10"' in pyproject_text
    assert '"pydantic-ai-pax>=0.75.0"' in pyproject_text
    assert '"pydantic-ai-slim>=2.69.0"' in pyproject_text
    assert "[tool.uv.sources]" in pyproject_text
    assert "tanukura-tui" in pyproject_text
    assert 'tanukura = "tanukura_bento.code_puppy.pax_plugin:TanukuraBentoPlugin"' in pyproject_text


def test_bento_puppy_install_cli_runner_regression(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typer.testing import CliRunner

    from tanukura_bento.cli import app

    puppy_home = tmp_path / "iso_puppy"
    bento_home = tmp_path / "iso_bento"
    monkeypatch.setenv("TANUKURA_PUPPY_HOME", str(puppy_home))
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))
    monkeypatch.setenv("TANUKURA_CODE_PUPPY_TARGET", "1.0")

    runner = CliRunner()
    res = runner.invoke(app, ["puppy", "install"])
    assert res.exit_code == 0, res.output
    assert "1.0" in res.output
    assert "skipped (Code Puppy 1.0 native Pax plugin)" in res.output
    assert (puppy_home / "plugins" / "tanukura" / "__init__.py").is_file()
    assert not (puppy_home / "plugins" / "tanukura" / "register_callbacks.py").exists()


def test_settings_source_apply_and_reset_preserves_appearance_with_puppy_home_and_host_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tanukura_bento.code_puppy.catalog import default_config, save_config

    # Case 1: TANUKURA_PUPPY_HOME + TANUKURA_BENTO_HOME both isolated with host
    iso_puppy = tmp_path / "iso_puppy"
    iso_bento = tmp_path / "iso_bento"
    monkeypatch.setenv("TANUKURA_PUPPY_HOME", str(iso_puppy))
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(iso_bento))

    init_cfg = default_config()
    save_config(init_cfg, puppy_home=iso_puppy)

    applied_themes: list[str] = []
    monkeypatch.setattr(pax_mod, "apply_theme_to_pax", lambda thm: applied_themes.append(getattr(thm, "id", str(thm))))

    class _FakeHost:
        name = "tanukura"
        settings_database = None
        _settings = TanukuraPluginSettings()

        def save_settings(self, val: Any) -> None:
            self._settings = val

    src_host = pax_mod.TanukuraBentoSettingsSource(
        _FakeHost(),
        sync_host_theme=True,
        settings_model=TanukuraPluginSettings,
    )
    rows = {r["key"] if isinstance(r, dict) else r.key: r for r in src_host.rows()}

    try:
        msg_look = src_host.apply(rows["look_style"], "urushi")
        assert "Urushi" in msg_look
        assert src_host.current(rows["look_style"]) == "urushi"

        msg_theme = src_host.apply(rows["theme"], "kinpaku-gold")
        assert "Kinpaku" in msg_theme
        assert src_host.current(rows["theme"]) == "kinpaku-gold"
        assert "kinpaku-gold" in applied_themes

        src_host.apply(rows["wave_count"], "0")
        assert src_host.current(rows["wave_count"]) == "0"
        assert src_host.current(rows["wave_animation"]) == "false"

        src_host.apply(rows["preset"], "minimal")
        assert src_host.current(rows["preset"]) == "minimal"

        # Verify config.json and loadout.json stay synchronized
        cfg_disk = json.loads((iso_puppy / "tanukura" / "config.json").read_text(encoding="utf-8"))
        loadout_disk = json.loads((iso_bento / "loadout.json").read_text(encoding="utf-8"))
        assert cfg_disk["look_style"] == "urushi"
        assert loadout_disk["look_style"] == "urushi"
        assert cfg_disk["theme"] == "kinpaku-gold"
        assert loadout_disk["theme"] == "kinpaku-gold"
        assert cfg_disk["enabled_cartridges"] == loadout_disk["enabled_cartridges"]

        # Reset restores canonical defaults and re-syncs host theme
        src_host.reset(rows["look_style"])
        assert src_host.current(rows["look_style"]) == "bento"
        src_host.reset(rows["theme"])
        assert src_host.current(rows["theme"]) == "urushi-vermilion"
        assert applied_themes[-1] == "urushi-vermilion"
        src_host.reset(rows["wave_animation"])
        assert src_host.current(rows["wave_animation"]) == "true"

        loadout_after_reset = json.loads((iso_bento / "loadout.json").read_text(encoding="utf-8"))
        assert loadout_after_reset["look_style"] == "bento"
        assert loadout_after_reset["theme"] == "urushi-vermilion"

        # Case 2: TANUKURA_PUPPY_HOME set while TANUKURA_BENTO_HOME is unset must NOT touch APPDATA loadout.json
        sentinel_bento = tmp_path / "sentinel_appdata" / "tanukura" / "bento"
        sentinel_bento.mkdir(parents=True)
        sentinel_loadout = sentinel_bento / "loadout.json"
        sentinel_loadout.write_text('{"look_style": "shoji"}\n', encoding="utf-8")
        monkeypatch.setenv("APPDATA", str(tmp_path / "sentinel_appdata"))
        monkeypatch.delenv("TANUKURA_BENTO_HOME", raising=False)
        monkeypatch.delenv("TANUKURA_TUI_LOADOUT_PATH", raising=False)

        src_isolated_puppy = pax_mod.TanukuraBentoSettingsSource(
            _FakeHost(),
            sync_host_theme=False,
            settings_model=TanukuraPluginSettings,
        )
        iso_rows = {r["key"] if isinstance(r, dict) else r.key: r for r in src_isolated_puppy.rows()}
        src_isolated_puppy.apply(iso_rows["look_style"], "wagara")
        assert src_isolated_puppy.current(iso_rows["look_style"]) == "wagara"
        assert json.loads(sentinel_loadout.read_text(encoding="utf-8")) == {"look_style": "shoji"}

        # Case 3: bare host=None without TANUKURA_PUPPY_HOME or TANUKURA_BENTO_HOME
        bare_home = tmp_path / "bare_home"
        bare_appdata = tmp_path / "bare_appdata"
        bare_home.mkdir()
        bare_appdata.mkdir()
        monkeypatch.setenv("HOME", str(bare_home))
        monkeypatch.setenv("USERPROFILE", str(bare_home))
        monkeypatch.setenv("APPDATA", str(bare_appdata))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(bare_home / ".config"))
        monkeypatch.delenv("TANUKURA_PUPPY_HOME", raising=False)
        monkeypatch.delenv("TANUKURA_BENTO_HOME", raising=False)

        src_bare = pax_mod.TanukuraBentoSettingsSource(host=None, sync_host_theme=False)
        assert getattr(src_bare._tui_source, "_loadout_path", None) is None
        bare_rows = {r["key"] if isinstance(r, dict) else r.key: r for r in src_bare.rows()}

        src_bare.apply(bare_rows["look_style"], "shoji")
        assert src_bare.current(bare_rows["look_style"]) == "shoji"
        src_bare.apply(bare_rows["theme"], "kinpaku-gold")
        assert src_bare.current(bare_rows["theme"]) == "kinpaku-gold"
        src_bare.reset(bare_rows["look_style"])
        assert src_bare.current(bare_rows["look_style"]) == "bento"
        src_bare.reset(bare_rows["theme"])
        assert src_bare.current(bare_rows["theme"]) == "urushi-vermilion"
    finally:
        from tanukura_bento.code_puppy.bento_ui import (
            set_active_appearance,
            set_wave_animation_enabled,
            set_wave_count,
        )
        from tanukura_bento.code_puppy.themes import BUILTIN_THEMES

        set_wave_animation_enabled(True)
        set_wave_count(2)
        set_active_appearance(BUILTIN_THEMES["urushi-vermilion"], "seigaiha", "bento")


def test_get_bento_home_empty_env_vars_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    from tanukura_bento import manifest as manifest_mod

    fake_home = tmp_path / "user_home"
    fake_home.mkdir()
    monkeypatch.delenv("TANUKURA_BENTO_HOME", raising=False)
    monkeypatch.setattr(manifest_mod.Path, "home", classmethod(lambda cls: fake_home))

    if os.name == "nt":
        monkeypatch.setenv("APPDATA", "")
        expected_nt = fake_home / "AppData" / "Roaming" / "tanukura" / "bento"
        assert manifest_mod.get_bento_home() == expected_nt
        assert expected_nt.is_dir()

    # Also exercise POSIX XDG_DATA_HOME="" branch explicitly without mutating global stdlib os.name
    monkeypatch.setattr(
        manifest_mod,
        "os",
        SimpleNamespace(name="posix", environ=os.environ, getpid=os.getpid),
    )
    monkeypatch.setenv("XDG_DATA_HOME", "")
    expected_posix = fake_home / ".local" / "share" / "tanukura" / "bento"
    assert manifest_mod.get_bento_home() == expected_posix
    assert expected_posix.is_dir()


def _install_fake_pax_modules_for_reload_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakePlugin[S, D]:
        scope = "session"
        settings_type = TanukuraPluginSettings

        def __class_getitem__(cls, item: Any) -> Any:
            return cls

        def __init__(self, host: Any, settings: Any) -> None:
            self.host = host
            self._settings = settings

        @property
        def settings(self) -> Any:
            return self._settings

        @classmethod
        def from_host(cls, host: Any) -> Any:
            return cls(host, host.settings(cls.settings_type))

    class _FakeCommand:
        def __init__(self, **kw: Any) -> None:
            for k, v in kw.items():
                setattr(self, k, v)

    class _FakeFieldRow:
        def __init__(self, **kw: Any) -> None:
            for k, v in kw.items():
                setattr(self, k, v)

    class _FakeSettingsMenu:
        def __init__(self, **kw: Any) -> None:
            for k, v in kw.items():
                setattr(self, k, v)

    class _FakeSkip(Exception):
        pass

    class _FakeFT:
        def __init__(self, *, id: str | None = None, instructions: str | None = None) -> None:
            self.id = id
            self.instructions = instructions
            self.tools: dict[str, Any] = {}

        def tool_plain(self, *, name: str, metadata: dict[str, Any] | None = None) -> Any:
            def _dec(fn: Any) -> Any:
                self.tools[name] = SimpleNamespace(name=name, function=fn, metadata=dict(metadata or {}))
                return fn

            return _dec

    class _FakeToolset:
        def __init__(self, toolset: Any, *, id: str | None = None, description: str | None = None, defer_loading: bool = False) -> None:
            self.toolset = toolset
            self.id = id
            self.description = description
            self.defer_loading = defer_loading

    class _FakeHooks:
        def __init__(self, *, id: str | None = None) -> None:
            self.id = id
            self.on = SimpleNamespace(
                before_tool_execute=lambda fn: fn,
                after_tool_execute=lambda fn: fn,
            )

    fake_pax = ModuleType("pydantic_ai_pax")
    fake_pax_plugins = ModuleType("pydantic_ai_pax.plugins")
    fake_pax_plugins.Plugin = _FakePlugin  # type: ignore[attr-defined]
    fake_pax_plugins.PluginHost = object  # type: ignore[attr-defined]
    fake_pax_plugins.PluginScope = str  # type: ignore[attr-defined]
    fake_pax_menus = ModuleType("pydantic_ai_pax.plugins.menus")
    fake_pax_menus.FieldRow = _FakeFieldRow  # type: ignore[attr-defined]
    fake_pax_menus.FieldSource = object  # type: ignore[attr-defined]
    fake_pax_menus.SettingsMenu = _FakeSettingsMenu  # type: ignore[attr-defined]
    fake_pax_cmds = ModuleType("pydantic_ai_pax.commands")
    fake_pax_cmds.Command = _FakeCommand  # type: ignore[attr-defined]

    fake_pai = ModuleType("pydantic_ai")
    fake_pai_caps = ModuleType("pydantic_ai.capabilities")
    fake_pai_caps.Hooks = _FakeHooks  # type: ignore[attr-defined]
    fake_pai_caps.Toolset = _FakeToolset  # type: ignore[attr-defined]
    fake_pai_exc = ModuleType("pydantic_ai.exceptions")
    fake_pai_exc.SkipToolExecution = _FakeSkip  # type: ignore[attr-defined]
    fake_pai_ts = ModuleType("pydantic_ai.toolsets")
    fake_pai_ft = ModuleType("pydantic_ai.toolsets.function")
    fake_pai_ft.FunctionToolset = _FakeFT  # type: ignore[attr-defined]

    for mod_name, mod_obj in (
        ("pydantic_ai_pax", fake_pax),
        ("pydantic_ai_pax.plugins", fake_pax_plugins),
        ("pydantic_ai_pax.plugins.menus", fake_pax_menus),
        ("pydantic_ai_pax.commands", fake_pax_cmds),
        ("pydantic_ai", fake_pai),
        ("pydantic_ai.capabilities", fake_pai_caps),
        ("pydantic_ai.exceptions", fake_pai_exc),
        ("pydantic_ai.toolsets", fake_pai_ts),
        ("pydantic_ai.toolsets.function", fake_pai_ft),
    ):
        monkeypatch.setitem(sys.modules, mod_name, mod_obj)


def test_slash_preset_triggers_single_reload_and_immediate_followup_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TANUKURA_PUPPY_HOME", str(tmp_path / ".code_puppy"))
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(tmp_path / "bento_home"))
    _install_fake_pax_modules_for_reload_tests(monkeypatch)

    reload_calls: list[str] = []
    cmd_registry: dict[str, Any] = {}
    plugin_holder: dict[str, Any] = {}

    class _YieldingPluginsCatalog:
        async def reload(self, name: str) -> None:
            reload_calls.append(name)
            # Simulate real SessionPlugins.reload(): unregister commands, yield, re-register
            cmd_registry.clear()
            await asyncio.sleep(0)
            for cmd in plugin_holder["plugin"].get_commands():
                cmd_registry[cmd.name] = cmd

    class _FakeHost:
        name = "tanukura"
        plugins = _YieldingPluginsCatalog()
        settings_database = None
        _settings = TanukuraPluginSettings()

        def settings(self, model_cls: type[Any]) -> Any:
            return model_cls()

    plugin_cls = pax_mod.create_pax_plugin_class()
    host = _FakeHost()
    plugin = plugin_cls.from_host(host)
    plugin_holder["plugin"] = plugin

    async def _run() -> None:
        try:
            await plugin.prepare()
            for cmd in plugin.get_commands():
                cmd_registry[cmd.name] = cmd

            out_preset = await cmd_registry["狸"].handler(["preset", "minimal"])
            assert "minimal" in out_preset.lower()
            assert reload_calls == ["tanukura"]
            assert pax_mod.get_pending_reload_count() == 0

            # Immediate follow-up on next loop turn must not encounter an orphaned background reload
            (out_status,) = await asyncio.gather(cmd_registry["t"].handler(["status"]))
            assert "Control Center Status" in out_status
            await asyncio.sleep(0.01)
            assert reload_calls == ["tanukura"]
            assert pax_mod.get_pending_reload_count() == 0
        finally:
            await plugin.on_session_end(SimpleNamespace(reason="exit"))

    asyncio.run(_run())


def test_worker_thread_reload_marshals_onto_owner_event_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tanukura_bento.code_puppy.catalog import set_cartridge_enabled

    monkeypatch.setenv("TANUKURA_PUPPY_HOME", str(tmp_path / ".code_puppy"))
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(tmp_path / "bento_home"))
    _install_fake_pax_modules_for_reload_tests(monkeypatch)

    reload_calls: list[str] = []
    reload_threads: list[int] = []
    worker_threads: list[int] = []

    async def _run() -> None:
        loop_thread_id = threading.get_ident()
        reload_done = asyncio.Event()

        class _TrackingPluginsCatalog:
            async def reload(self, name: str) -> None:
                reload_calls.append(name)
                reload_threads.append(threading.get_ident())
                reload_done.set()

        class _FakeHost:
            name = "tanukura"
            plugins = _TrackingPluginsCatalog()
            settings_database = None
            _settings = TanukuraPluginSettings()

            def settings(self, model_cls: type[Any]) -> Any:
                return model_cls()

        plugin_cls = pax_mod.create_pax_plugin_class()
        plugin = plugin_cls.from_host(_FakeHost())
        try:
            await plugin.prepare()

            def _worker_mutate() -> None:
                worker_threads.append(threading.get_ident())
                set_cartridge_enabled("chroma-canon", False, reload_agent=True)

            await anyio.to_thread.run_sync(_worker_mutate)
            await asyncio.wait_for(reload_done.wait(), timeout=2.0)
            await asyncio.sleep(0)

            assert len(worker_threads) == 1
            assert worker_threads[0] != loop_thread_id
            assert reload_calls == ["tanukura"]
            assert reload_threads == [loop_thread_id]
            assert pax_mod.get_pending_reload_count() == 0
        finally:
            await plugin.on_session_end(SimpleNamespace(reason="exit"))

    asyncio.run(_run())


def test_worker_thread_tui_inside_handle_suppresses_double_reload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tanukura_bento.code_puppy.catalog import set_cartridge_enabled
    from tanukura_bento.code_puppy.tui import ControlCenterResult

    monkeypatch.setenv("TANUKURA_PUPPY_HOME", str(tmp_path / ".code_puppy"))
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(tmp_path / "bento_home"))
    _install_fake_pax_modules_for_reload_tests(monkeypatch)

    reload_calls: list[str] = []
    reload_threads: list[int] = []

    def _fake_tui() -> ControlCenterResult:
        set_cartridge_enabled("chroma-canon", False, reload_agent=True)
        return ControlCenterResult(loadout_changed=True)

    monkeypatch.setattr(pax_mod, "run_control_center_tui", _fake_tui)

    async def _run() -> None:
        loop_thread_id = threading.get_ident()

        class _TrackingPluginsCatalog:
            async def reload(self, name: str) -> None:
                reload_calls.append(name)
                reload_threads.append(threading.get_ident())
                await asyncio.sleep(0)

        class _FakeHost:
            name = "tanukura"
            plugins = _TrackingPluginsCatalog()
            settings_database = None
            _settings = TanukuraPluginSettings()

            def settings(self, model_cls: type[Any]) -> Any:
                return model_cls()

        plugin_cls = pax_mod.create_pax_plugin_class()
        plugin = plugin_cls.from_host(_FakeHost())
        try:
            await plugin.prepare()
            cmds = {c.name: c for c in plugin.get_commands()}
            out = await cmds["t"].handler([])
            await asyncio.sleep(0.02)

            assert "updated" in out.lower()
            assert reload_calls == ["tanukura"]
            assert reload_threads == [loop_thread_id]
            assert pax_mod.get_pending_reload_count() == 0
        finally:
            await plugin.on_session_end(SimpleNamespace(reason="exit"))

    asyncio.run(_run())
