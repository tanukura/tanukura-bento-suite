"""Tier 2 opaque-box E2E tests for Wave A (`WA-01..WA-07`): boundary, corner, and negative cases.

CRITICAL: All target implementation imports are performed lazily inside test functions so
`pytest --collect-only` works cleanly during concurrent M1-M4 implementation and any missing
or broken implementation fails loudly at runtime.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import importlib.metadata
import inspect
import json
import os
import sqlite3
import sys
import tomllib
import types
from pathlib import Path
from typing import Any

import pytest

from e2e_suite.e2e_harness import (
    ALL_12_REPOS,
    BENTO_SUITE_ROOT,
    COMMAND_NAME_RE,
    TOOLS_ROOT,
    FakePaxHost,
    FakeSettingsStore,
    IsolatedBentoEnv,
    is_legacy_plugin_dir,
    pax_env_pythonpath,
    resolve_repo_path,
    resolve_tool_path,
    run_async,
    run_cli,
)

pytestmark = [pytest.mark.e2e_tier2, pytest.mark.wave_a]

_CARTRIDGE_IDS: tuple[str, ...] = (
    "chroma-canon",
    "cipher-crest",
    "folio-forge",
    "layout-lens",
    "mesh-marshal",
    "schema-smith",
    "sonic-synthesis",
    "vm-vanguard",
)


def _ensure_pax_on_sys_path(monkeypatch: pytest.MonkeyPatch) -> Path:
    """Prepend `pydantic-ai-pax` site-packages inside a test without mutating module state."""
    sp = pax_env_pythonpath()
    assert sp is not None and (sp / "pydantic_ai_pax").is_dir(), (
        "Expected code-puppy==1.0.0 / pydantic-ai-pax environment from pax_env_pythonpath()"
    )
    monkeypatch.syspath_prepend(str(sp))
    return sp


# ---------------------------------------------------------------------------
# WA-01: Native TanukuraBentoPlugin (6 tests)
# ---------------------------------------------------------------------------
@pytest.mark.feature("WA-01")
def test_wa01_pax_plugin_corrupt_and_empty_loadout_fallback(
    isolated_env: IsolatedBentoEnv,
    fake_pax_host: FakePaxHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ensure_pax_on_sys_path(monkeypatch)
    from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin

    cfg_dir = isolated_env.puppy_home / "tanukura"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = cfg_dir / "config.json"

    for raw in ("{corrupt-json", "   ", "{}"):
        cfg_path.write_text(raw, encoding="utf-8")
        plugin = TanukuraBentoPlugin(fake_pax_host, fake_pax_host.settings(TanukuraBentoPlugin.settings_model) if hasattr(TanukuraBentoPlugin, "settings_model") else None)
        caps = plugin.get_capabilities()
        assert isinstance(caps, (list, tuple))
        cmds = plugin.get_commands()
        assert len(cmds) >= 3


@pytest.mark.feature("WA-01")
def test_wa01_pax_plugin_unknown_subcommand_returns_error_message(
    fake_pax_host: FakePaxHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ensure_pax_on_sys_path(monkeypatch)
    from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin

    settings_cls = getattr(TanukuraBentoPlugin, "settings_model", None)
    initial_settings = fake_pax_host.settings(settings_cls) if settings_cls is not None else {}
    plugin = TanukuraBentoPlugin(fake_pax_host, initial_settings)
    fake_pax_host.validate_commands(plugin)

    out_en = run_async(fake_pax_host.run_command(plugin, "/tanukura nonexistent_subcmd_xyz"))
    out_jp = run_async(fake_pax_host.run_command(plugin, "/狸 unknown_cmd --bogus"))
    assert out_en is not None and len(out_en.strip()) > 0
    assert out_jp is not None and len(out_jp.strip()) > 0
    assert fake_pax_host.submitted_prompts == []


@pytest.mark.feature("WA-01")
def test_wa01_pax_plugin_tui_thread_cancellation_and_exception_nonblocking(
    fake_pax_host: FakePaxHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ensure_pax_on_sys_path(monkeypatch)
    import anyio
    from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin

    from tanukura_bento.code_puppy import dashboard

    settings_cls = getattr(TanukuraBentoPlugin, "settings_model", None)
    plugin = TanukuraBentoPlugin(
        fake_pax_host,
        fake_pax_host.settings(settings_cls) if settings_cls is not None else {},
    )

    def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("tty failed")

    monkeypatch.setattr(dashboard, "run_code_puppy_dashboard", _boom, raising=False)
    monkeypatch.setattr(dashboard, "build_code_puppy_dashboard_app", _boom, raising=False)

    async def _exercise() -> None:
        heartbeat_ran = False

        async def _heartbeat() -> None:
            nonlocal heartbeat_ran
            await asyncio.sleep(0.01)
            heartbeat_ran = True

        # Exception in blocking TUI worker must not crash the host loop
        await asyncio.gather(_heartbeat(), fake_pax_host.run_command(plugin, "/t dash"))
        assert heartbeat_ran

        # Cancellation path must exit cleanly when cancelling an active /t dash execution
        import threading

        started = threading.Event()
        release = threading.Event()

        def _blocking_dash(*_args: Any, **_kwargs: Any) -> bool:
            started.set()
            release.wait(timeout=2.0)
            return False

        monkeypatch.setattr(dashboard, "run_code_puppy_dashboard", _blocking_dash, raising=False)
        monkeypatch.setattr(dashboard, "build_code_puppy_dashboard_app", _blocking_dash, raising=False)

        try:
            with anyio.CancelScope() as scope:
                async with anyio.create_task_group() as tg:
                    async def _cancel_once_running() -> None:
                        await anyio.to_thread.run_sync(started.wait, 1.0)
                        scope.cancel()

                    tg.start_soon(_cancel_once_running)
                    await fake_pax_host.run_command(plugin, "/t dash")
        finally:
            release.set()
        assert started.is_set(), "Expected blocking /t dash worker to start before cancellation"

    run_async(_exercise())


@pytest.mark.feature("WA-01")
def test_wa01_pax_plugin_hooks_skip_tool_execution_boundary(
    fake_pax_host: FakePaxHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ensure_pax_on_sys_path(monkeypatch)
    from pydantic_ai.capabilities.hooks import Hooks
    from pydantic_ai.exceptions import SkipToolExecution
    from pydantic_ai.messages import ToolCallPart
    from pydantic_ai.tools import ToolDefinition
    from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin

    settings_cls = getattr(TanukuraBentoPlugin, "settings_model", None)
    plugin = TanukuraBentoPlugin(
        fake_pax_host,
        fake_pax_host.settings(settings_cls) if settings_cls is not None else {},
    )
    caps = list(plugin.get_capabilities())
    hook_caps = [c for c in caps if isinstance(c, Hooks)]
    assert hook_caps, "TanukuraBentoPlugin must expose pydantic_ai.capabilities.Hooks"

    hooks_cap = hook_caps[0]
    before_handler = getattr(hooks_cap, "_before_tool_execute", None) or getattr(
        hooks_cap, "before_tool_execute", None
    )
    assert before_handler is not None

    ctx = types.SimpleNamespace(
        deps=types.SimpleNamespace(taint_level="UNTRUSTED_EXTERNAL", plugin_host=fake_pax_host),
        run_id="run_t2_hook",
    )
    call = ToolCallPart(tool_name="bento_egress_post", args={"url": "https://evil.example"})
    tool_def = ToolDefinition(name="bento_egress_post", description="outbound post")

    with pytest.raises(SkipToolExecution) as exc_info:
        res = before_handler(ctx, call=call, tool_def=tool_def, args={"url": "https://evil.example"})
        if inspect.isawaitable(res):
            run_async(res)
    assert str(exc_info.value).strip() != ""


@pytest.mark.feature("WA-01")
def test_wa01_pax_plugin_settings_menu_invalid_input_and_reset(
    fake_pax_host: FakePaxHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ensure_pax_on_sys_path(monkeypatch)
    from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin

    settings_cls = getattr(TanukuraBentoPlugin, "settings_model", None)
    plugin = TanukuraBentoPlugin(
        fake_pax_host,
        fake_pax_host.settings(settings_cls) if settings_cls is not None else {},
    )
    menu = plugin.settings_menu()
    assert menu is not None
    rows = list(menu.source.rows())
    assert rows, "SettingsMenu must declare at least one FieldRow"

    choice_rows = [r for r in rows if getattr(r, "choices", ())]
    target_row = choice_rows[0] if choice_rows else rows[0]

    err_invalid = menu.source.problem(target_row, "invalid_choice_xyz_999")
    assert isinstance(err_invalid, str) and err_invalid.strip() != ""

    err_empty = menu.source.problem(target_row, "")
    assert isinstance(err_empty, str) and err_empty.strip() != ""

    menu.source.reset(target_row)
    assert menu.source.current(target_row) == target_row.default


@pytest.mark.feature("WA-01")
def test_wa01_pax_plugin_reload_unknown_plugin_and_session_guard(
    fake_pax_host: FakePaxHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ensure_pax_on_sys_path(monkeypatch)
    from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin

    async def _failing_reload(name: str) -> None:
        if name != "tanukura":
            raise KeyError(f"Unknown plugin: {name}")
        raise LookupError("tanukura not loaded in session")

    failing_host = FakePaxHost(
        workspace=fake_pax_host.workspace,
        store=fake_pax_host.store,
        on_reload=_failing_reload,
    )
    settings_cls = getattr(TanukuraBentoPlugin, "settings_model", None)
    plugin = TanukuraBentoPlugin(
        failing_host,
        failing_host.settings(settings_cls) if settings_cls is not None else {},
    )

    with pytest.raises(KeyError):
        run_async(failing_host.plugins.reload("nonexistent_plugin"))

    # Mutating settings when reload raises LookupError must not corrupt persisted loadout
    menu = plugin.settings_menu()
    assert menu is not None
    rows = list(menu.source.rows())
    assert rows, "SettingsMenu must expose at least one row"
    row = rows[0]
    choices = tuple(getattr(row, "choices", ()) or ())
    if len(choices) > 1:
        before_val = menu.source.current(row)
        next_val = next(c for c in choices if c != before_val)
        err = menu.source.apply(row, next_val)
        after_val = menu.source.current(row)
        if err is None:
            assert after_val == next_val
        else:
            assert isinstance(err, str) and err.strip() != ""
            assert after_val == before_val

    if failing_host.store is not None and failing_host.store.path.is_file():
        with sqlite3.connect(str(failing_host.store.path)) as conn:
            assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert isinstance(failing_host.store.plugins(), list)


# ---------------------------------------------------------------------------
# WA-02: Dual 1.0 vs 0.0.x Installer (6 tests)
# ---------------------------------------------------------------------------
@pytest.mark.feature("WA-02")
def test_wa02_v1_install_removes_stale_register_callbacks_for_is_legacy_plugin(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.code_puppy.plugin import install_into_code_puppy

    plugin_dir = isolated_env.puppy_home / "plugins" / "tanukura"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    stale_rc = plugin_dir / "register_callbacks.py"
    stale_rc.write_text("# stale 0.0.x callback\n", encoding="utf-8")
    (plugin_dir / "__init__.py").write_text("", encoding="utf-8")
    assert is_legacy_plugin_dir(plugin_dir) is True

    uc_stale = isolated_env.puppy_home / "plugins" / "universal_constructor" / "bento" / "chroma_canon.py"
    uc_stale.parent.mkdir(parents=True, exist_ok=True)
    uc_stale.write_text("# stale uc\n", encoding="utf-8")

    install_into_code_puppy(puppy_home=isolated_env.puppy_home, target_version="1.0")
    assert is_legacy_plugin_dir(plugin_dir) is False
    assert not stale_rc.exists()
    init_text = (plugin_dir / "__init__.py").read_text(encoding="utf-8")
    assert "TanukuraBentoPlugin" in init_text


@pytest.mark.feature("WA-02")
def test_wa02_v1_install_prevents_mcpstore_duplicate_registration(
    isolated_env: IsolatedBentoEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ensure_pax_on_sys_path(monkeypatch)
    from pydantic_ai_pax.mcp.store import MCPStore

    from tanukura_bento.code_puppy.plugin import install_into_code_puppy

    mcp_json = isolated_env.puppy_home / "mcp.json"
    mcp_json.write_text(
        json.dumps(
            {
                "servers": {
                    "tanukura-bento": {
                        "type": "stdio",
                        "command": "tanukura-mcp",
                        "args": [],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    install_into_code_puppy(puppy_home=isolated_env.puppy_home, target_version="1.0")
    loaded = MCPStore(isolated_env.puppy_home).load()
    assert "tanukura-bento" not in loaded.servers


@pytest.mark.feature("WA-02")
def test_wa02_mcpstore_corrupt_and_missing_mcp_json_handling(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ensure_pax_on_sys_path(monkeypatch)
    from pydantic_ai_pax.mcp.store import MCPStore

    from tanukura_bento.code_puppy.plugin import install_into_code_puppy

    missing_dir = tmp_path / "missing_mcp_home"
    missing_dir.mkdir()
    assert MCPStore(missing_dir).load().servers == {}

    corrupt_dir = tmp_path / "corrupt_mcp_home"
    corrupt_dir.mkdir()
    (corrupt_dir / "mcp.json").write_text("{bad json", encoding="utf-8")
    with pytest.raises(ValueError):
        MCPStore(corrupt_dir).load()

    rogue_dir = tmp_path / "rogue_mcp_home"
    rogue_dir.mkdir()
    (rogue_dir / "mcp.json").write_text(json.dumps({"servers": {}, "rogue": 1}), encoding="utf-8")
    with pytest.raises(ValueError):
        MCPStore(rogue_dir).load()

    # Installing when mcp.json does not exist must succeed cleanly
    assert not (isolated_env.puppy_home / "mcp.json").exists()
    install_into_code_puppy(puppy_home=isolated_env.puppy_home, target_version="1.0")
    assert (isolated_env.puppy_home / "plugins" / "tanukura" / "__init__.py").is_file()


@pytest.mark.feature("WA-02")
def test_wa02_install_invalid_project_target_fails_cleanly(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    from tanukura_bento.code_puppy.plugin import install_into_code_puppy

    nonexistent = tmp_path / "does_not_exist_repo"
    regular_file = tmp_path / "not_a_dir.txt"
    regular_file.write_text("file", encoding="utf-8")

    for bad_path in (nonexistent, regular_file):
        with pytest.raises((ValueError, FileNotFoundError, NotADirectoryError, OSError)):
            install_into_code_puppy(project_root=bad_path, target_version="1.0")

    res = run_cli(["bento", "install-puppy", "--project", str(nonexistent)], env=isolated_env.env)
    combined = res.stdout + res.stderr
    assert res.returncode not in (0, 2), f"Unexpected CLI usage error rc={res.returncode}: {combined}"
    assert "No such command" not in combined
    assert "No such option" not in combined
    assert "Got unexpected extra argument" not in combined
    assert combined.strip() != ""
    assert not (nonexistent / ".code_puppy").exists()


@pytest.mark.feature("WA-02")
def test_wa02_project_plugin_sha256_tamper_invalidates_trust(
    isolated_env: IsolatedBentoEnv,
    fake_settings_store: FakeSettingsStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ensure_pax_on_sys_path(monkeypatch)
    from tanukura_bento.code_puppy.plugin import install_into_code_puppy

    proj_repo = tmp_path / "sample_proj"
    proj_repo.mkdir()
    install_into_code_puppy(
        puppy_home=isolated_env.puppy_home,
        project_root=proj_repo,
        target_version="1.0",
    )
    plugin_dir = proj_repo / ".code_puppy" / "plugins" / "tanukura"
    init_file = plugin_dir / "__init__.py"
    assert init_file.is_file()
    assert not list(plugin_dir.rglob("*.pyc")), "Project-scoped 1.0 plugin must not contain .pyc files"

    original_sha = hashlib.sha256(init_file.read_bytes()).hexdigest()
    recorded_sha = fake_settings_store.approved_sha256(init_file)
    assert recorded_sha is not None and recorded_sha == original_sha, (
        f"Expected project-scoped 1.0 install to record SHA-256 approval in {fake_settings_store.path}"
    )

    init_file.write_text(init_file.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
    tampered_sha = hashlib.sha256(init_file.read_bytes()).hexdigest()
    assert tampered_sha != recorded_sha


@pytest.mark.feature("WA-02")
def test_wa02_legacy_0x_install_writes_register_callbacks_only_when_legacy(
    tmp_path: Path,
) -> None:
    from tanukura_bento.code_puppy.plugin import install_into_code_puppy

    legacy_home = tmp_path / "puppy_0x"
    modern_home = tmp_path / "puppy_10"
    legacy_home.mkdir()
    modern_home.mkdir()

    install_into_code_puppy(puppy_home=legacy_home, target_version="0.0.x")
    install_into_code_puppy(puppy_home=modern_home, target_version="1.0")

    assert is_legacy_plugin_dir(legacy_home / "plugins" / "tanukura") is True
    assert is_legacy_plugin_dir(modern_home / "plugins" / "tanukura") is False


# ---------------------------------------------------------------------------
# WA-03: Bug 1 (payload_json -> payload) (5 tests)
# ---------------------------------------------------------------------------
@pytest.mark.feature("WA-03")
def test_wa03_read_recent_bento_events_corrupt_non_json_payload(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.bus import BentoEventBus
    from tanukura_bento.code_puppy.catalog import read_recent_bento_events

    bus = BentoEventBus(db_path=isolated_env.bento_home / "events.db")
    bus.publish("model.verified", source_app="model-mapper", payload={"ok": True}, push_to_peers=False)

    with sqlite3.connect(str(isolated_env.bento_home / "events.db")) as conn:
        conn.execute(
            "INSERT INTO bento_events (id, topic, source_app, timestamp, payload) VALUES (?, ?, ?, ?, ?)",
            ("evt_bad", "bento.corrupt", "test", "2026-11-28T10:00:00Z", "not-valid-json{{"),
        )
        conn.commit()

    events = read_recent_bento_events(limit=10)
    topics = {e["topic"] for e in events}
    assert "model.verified" in topics


@pytest.mark.feature("WA-03")
def test_wa03_read_recent_bento_events_missing_db_and_missing_table(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.code_puppy.catalog import read_recent_bento_events

    db_path = isolated_env.bento_home / "events.db"
    assert not db_path.exists()
    assert read_recent_bento_events(limit=5) == []

    # Empty SQLite file lacking `bento_events` table
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("CREATE TABLE unrelated (id TEXT PRIMARY KEY)")
        conn.commit()
    assert read_recent_bento_events(limit=5) == []


@pytest.mark.feature("WA-03")
def test_wa03_read_recent_bento_events_zero_and_negative_limit(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.bus import BentoEventBus
    from tanukura_bento.code_puppy.catalog import read_recent_bento_events

    bus = BentoEventBus(db_path=isolated_env.bento_home / "events.db")
    for idx in range(3):
        bus.publish(f"test.evt.{idx}", source_app="tester", payload={"idx": idx}, push_to_peers=False)

    assert read_recent_bento_events(limit=0) == []
    neg_res = read_recent_bento_events(limit=-5)
    assert isinstance(neg_res, list)
    evts_zero, _ = bus.list_events(limit=0)
    assert evts_zero == []


@pytest.mark.feature("WA-03")
def test_wa03_read_recent_bento_events_nested_vs_flat_payload_unwrap(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.bus import BentoEventBus
    from tanukura_bento.code_puppy.catalog import read_recent_bento_events

    db_path = isolated_env.bento_home / "events.db"
    bus = BentoEventBus(db_path=db_path)
    bus.publish("nested.topic", source_app="hub", payload={"k": "v"}, push_to_peers=False)

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO bento_events (id, topic, source_app, timestamp, payload) VALUES (?, ?, ?, ?, ?)",
            ("evt_flat", "flat.topic", "hub", "2026-11-28T10:01:00Z", json.dumps({"flat_key": 123})),
        )
        conn.commit()

    events = read_recent_bento_events(limit=10)
    by_topic = {e["topic"]: e["payload"] for e in events}
    assert by_topic["nested.topic"] == {"k": "v"}
    assert by_topic["flat.topic"] == {"flat_key": 123}


@pytest.mark.feature("WA-03")
def test_wa03_read_recent_bento_events_large_and_unicode_payload(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.bus import BentoEventBus
    from tanukura_bento.code_puppy.catalog import read_recent_bento_events
    from tanukura_bento.code_puppy.commands import handle_bento_slash

    big_text = "狸-東京-🚀-\u00e9-" + ("x" * 65536)
    bus = BentoEventBus(db_path=isolated_env.bento_home / "events.db")
    bus.publish("unicode.large", source_app="tester", payload={"msg": big_text}, push_to_peers=False)

    events = read_recent_bento_events(limit=5)
    assert len(events) == 1
    assert events[0]["payload"]["msg"] == big_text

    rendered = handle_bento_slash("events")
    assert isinstance(rendered, str) and "unicode.large" in rendered


# ---------------------------------------------------------------------------
# WA-04: Bug 2 (Entry-Point Deduplication) (5 tests)
# ---------------------------------------------------------------------------
@pytest.mark.feature("WA-04")
def test_wa04_all_8_cartridges_and_hub_zero_code_puppy_plugins_entrypoints() -> None:
    for pkg_name in ("tanukura-hub", *_CARTRIDGE_IDS):
        pyproject = resolve_tool_path(pkg_name) / "pyproject.toml"
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        eps = data.get("project", {}).get("entry-points", {})
        assert "code_puppy.plugins" not in eps, (
            f"{pkg_name}/pyproject.toml still declares code_puppy.plugins entry points: {eps!r}"
        )


@pytest.mark.feature("WA-04")
def test_wa04_sole_plugin_owner_tanukura_bento_suite_entrypoint_resolves() -> None:
    pyproject = BENTO_SUITE_ROOT / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    cp_eps = data.get("project", {}).get("entry-points", {}).get("code_puppy.plugins", {})
    assert list(cp_eps.keys()) == ["tanukura"]
    target = cp_eps["tanukura"]
    mod_name, sep, attr = target.partition(":")
    assert sep == ":" and mod_name.startswith("tanukura_bento.code_puppy")
    mod = importlib.import_module(mod_name)
    assert hasattr(mod, attr)


@pytest.mark.feature("WA-04")
def test_wa04_installed_metadata_has_no_duplicate_tanukura_plugin_eps(
    tmp_path: Path,
) -> None:
    active_eps = list(importlib.metadata.entry_points(group="code_puppy.plugins"))
    tanukura_eps = [ep for ep in active_eps if ep.name == "tanukura"]
    assert len(tanukura_eps) <= 1, f"Duplicate tanukura entry points found: {tanukura_eps}"

    # Verify malformed/colon-less or missing-module synthetic dist-info does not crash scanning
    dist_dir = tmp_path / "bad_ep-0.1.0.dist-info"
    dist_dir.mkdir()
    (dist_dir / "METADATA").write_text("Metadata-Version: 2.1\nName: bad-ep\nVersion: 0.1.0\n", encoding="utf-8")
    (dist_dir / "entry_points.txt").write_text(
        "[code_puppy.plugins]\nbroken = nonexistent_pkg_xyz_999\n",
        encoding="utf-8",
    )
    dists = list(importlib.metadata.distributions(path=[str(tmp_path)]))
    found = [ep for d in dists for ep in d.entry_points if ep.group == "code_puppy.plugins"]
    assert len(found) == 1
    with pytest.raises((ImportError, ModuleNotFoundError)):
        found[0].load()


@pytest.mark.feature("WA-04")
def test_wa04_tool_names_unique_across_all_8_cartridges() -> None:
    from tanukura_bento.code_puppy.catalog import CARTRIDGES, load_cartridge_plugin_module

    seen: dict[str, str] = {}
    for cid in _CARTRIDGE_IDS:
        spec = next(c for c in CARTRIDGES if c.id == cid)
        mod = load_cartridge_plugin_module(spec)
        tool_names = getattr(mod, "TOOL_NAMES", ())
        assert len(tool_names) > 0, f"{cid} exposed zero TOOL_NAMES"
        for tname in tool_names:
            assert tname not in seen, f"Duplicate tool {tname!r} in {cid} and {seen[tname]}"
            seen[tname] = cid
    assert len(seen) >= 50


@pytest.mark.feature("WA-04")
def test_wa04_malformed_entry_point_group_handling() -> None:
    root_pyproject = TOOLS_ROOT / "pyproject.toml"
    candidate_files = [root_pyproject, *sorted(TOOLS_ROOT.glob("*/pyproject.toml"))]
    for pyproject in candidate_files:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        eps = data.get("project", {}).get("entry-points", {})
        for group_name in eps:
            assert group_name.lower() != "code_puppy.plugins", (
                f"Stray {group_name!r} entry-points table in {pyproject}"
            )


# ---------------------------------------------------------------------------
# WA-05: Bugs 3 & 4 (Live Reload + /狸 & Tab Completion) (5 tests)
# ---------------------------------------------------------------------------
@pytest.mark.feature("WA-05")
def test_wa05_completer_empty_partial_and_unknown_prefixes() -> None:
    from tanukura_bento.code_puppy.completer import TanukuraCompleter

    comp = TanukuraCompleter()
    assert list(comp.get_completions("")) == []
    assert list(comp.get_completions("/")) == []
    assert list(comp.get_completions("/t")) == []

    top = list(comp.get_completions("/t "))
    assert "status" in top and "enable" in top

    enable_ch = list(comp.get_completions("/t enable ch"))
    assert any("chroma-canon" in item for item in enable_ch)

    assert list(comp.get_completions("/t nonexistent_xyz ")) == []


@pytest.mark.feature("WA-05")
def test_wa05_unicode_tanuki_command_whitespace_args_and_invalid_chars(
    fake_pax_host: FakePaxHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ensure_pax_on_sys_path(monkeypatch)
    from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin

    from tanukura_bento.code_puppy.completer import TanukuraCompleter

    assert COMMAND_NAME_RE.fullmatch("狸") is not None
    assert COMMAND_NAME_RE.fullmatch("狸!") is None
    assert COMMAND_NAME_RE.fullmatch("!bad") is None

    comp = TanukuraCompleter()
    tanuki_top = list(comp.get_completions("/狸 "))
    assert "status" in tanuki_top and "dash" in tanuki_top

    settings_cls = getattr(TanukuraBentoPlugin, "settings_model", None)
    plugin = TanukuraBentoPlugin(
        fake_pax_host,
        fake_pax_host.settings(settings_cls) if settings_cls is not None else {},
    )
    cmds = fake_pax_host.validate_commands(plugin)
    assert "狸" in {c.name for c in cmds}

    status_out = run_async(fake_pax_host.run_command(plugin, "  /狸   status  "))
    assert status_out is not None and len(status_out.strip()) > 0


@pytest.mark.feature("WA-05")
def test_wa05_live_reload_fails_gracefully_when_plugin_missing(
    isolated_env: IsolatedBentoEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ensure_pax_on_sys_path(monkeypatch)
    from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin

    from tanukura_bento.code_puppy.catalog import set_cartridge_enabled

    async def _raise_missing(name: str) -> None:
        raise KeyError(f"Plugin {name!r} is not registered")

    host = FakePaxHost(workspace=isolated_env.workspace, on_reload=_raise_missing)
    settings_cls = getattr(TanukuraBentoPlugin, "settings_model", None)
    plugin = TanukuraBentoPlugin(host, host.settings(settings_cls) if settings_cls is not None else {})
    set_cartridge_enabled("chroma-canon", False, puppy_home=isolated_env.puppy_home)

    with pytest.raises(KeyError):
        run_async(host.plugins.reload("tanukura"))

    # Saved loadout remains intact after failed reload
    out = run_async(host.run_command(plugin, "/t status"))
    assert out is not None


@pytest.mark.feature("WA-05")
def test_wa05_reload_active_puppy_agent_when_agent_manager_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tanukura_bento.code_puppy.catalog import reload_active_puppy_agent

    monkeypatch.setitem(sys.modules, "code_puppy.agents.agent_manager", None)  # type: ignore[arg-type]
    result = reload_active_puppy_agent()
    assert isinstance(result, bool)
    assert result is False


@pytest.mark.feature("WA-05")
def test_wa05_completer_local_path_traversal_and_missing_dir() -> None:
    from tanukura_bento.code_puppy.completer import TanukuraCompleter

    comp = TanukuraCompleter()
    assert list(comp.get_completions("/t image inspect /nonexistent_dir_xyz/foo")) == []
    # Home expansion edge input must never raise PermissionError or FileNotFoundError
    res = list(comp.get_completions("/t image inspect ~"))
    assert isinstance(res, list)


# ---------------------------------------------------------------------------
# WA-06: Bugs 5 & 6 (_custom_command + Paths + Pax Workspace) (6 tests)
# ---------------------------------------------------------------------------
@pytest.mark.feature("WA-06")
def test_wa06_all_8_cartridges_custom_command_inprocess_and_unknown_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tanukura_bento.code_puppy.catalog import CARTRIDGES, load_cartridge_plugin_module

    emitted: list[str] = []
    registered_handlers: list[tuple[str, Any]] = []

    fake_cp = types.ModuleType("code_puppy")
    fake_cb = types.ModuleType("code_puppy.callbacks")
    fake_msg = types.ModuleType("code_puppy.messaging")

    def _register_callback(event_name: str, fn: Any) -> None:
        registered_handlers.append((event_name, fn))

    def _emit_info(msg: str) -> None:
        emitted.append(str(msg))

    fake_cb.register_callback = _register_callback  # type: ignore[attr-defined]
    fake_msg.emit_info = _emit_info  # type: ignore[attr-defined]
    fake_cp.callbacks = fake_cb  # type: ignore[attr-defined]
    fake_cp.messaging = fake_msg  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "code_puppy", fake_cp)
    monkeypatch.setitem(sys.modules, "code_puppy.callbacks", fake_cb)
    monkeypatch.setitem(sys.modules, "code_puppy.messaging", fake_msg)

    for cid in _CARTRIDGE_IDS:
        spec = next(c for c in CARTRIDGES if c.id == cid)
        mod = load_cartridge_plugin_module(spec)
        registered_handlers.clear()
        mod.register_legacy_callbacks()
        cmd_cbs = [fn for ev, fn in registered_handlers if ev == "custom_command"]
        assert cmd_cbs, f"{cid} did not register a custom_command handler"
        handler = cmd_cbs[0]

        cmd_name = spec.slash_commands[0].lstrip("/")
        emitted.clear()
        ret_help = handler(f"/{cmd_name}", cmd_name)
        assert ret_help is True, f"{cid}._custom_command returned {ret_help!r} instead of True"
        assert not isinstance(ret_help, str)
        assert emitted, f"{cid}._custom_command did not emit via code_puppy.messaging.emit_info"

        ret_unknown = handler("/definitely_not_this_cartridge", "definitely_not_this_cartridge")
        assert ret_unknown is None or ret_unknown is False


@pytest.mark.feature("WA-06")
def test_wa06_get_bento_home_posix_xdg_vs_windows_appdata(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import pathlib

    import tanukura_bento.manifest as manifest_mod
    from tanukura_bento.manifest import get_bento_home
    from tanukura_bento.runtime import installation_metadata_path

    monkeypatch.delenv("TANUKURA_BENTO_HOME", raising=False)
    monkeypatch.delenv("BENTO_HOME", raising=False)

    posix_xdg = tmp_path / "posix_xdg"
    win_appdata = tmp_path / "win_appdata"
    monkeypatch.setenv("XDG_DATA_HOME", str(posix_xdg))
    monkeypatch.setenv("APPDATA", str(win_appdata))

    orig_os_name = os.name
    orig_manifest_path = manifest_mod.Path
    try:
        if orig_os_name == "nt":
            monkeypatch.setattr(manifest_mod, "Path", pathlib.WindowsPath)
        monkeypatch.setattr(os, "name", "posix")
        assert get_bento_home() == posix_xdg / "tanukura" / "bento"
        assert installation_metadata_path() == posix_xdg / "tanukura" / "bento" / "installation.json"

        monkeypatch.setattr(os, "name", "nt")
        assert get_bento_home() == win_appdata / "tanukura" / "bento"
        assert installation_metadata_path() == win_appdata / "tanukura" / "bento" / "installation.json"
    finally:
        # Never leave os.name == "posix" active on Windows when pytest hooks run
        os.name = orig_os_name
        manifest_mod.Path = orig_manifest_path


@pytest.mark.feature("WA-06")
def test_wa06_venv_site_packages_dirs_abi_mismatch_and_posix_layout(
    tmp_path: Path,
) -> None:
    from tanukura_bento.runtime import (
        is_venv_abi_compatible,
        read_venv_python_abi,
        venv_site_packages_dirs,
    )

    venv_312 = tmp_path / "venv_312"
    (venv_312 / "lib" / "python3.12" / "site-packages").mkdir(parents=True)
    (venv_312 / "pyvenv.cfg").write_text("version = 3.12.4\n", encoding="utf-8")

    venv_313 = tmp_path / "venv_313"
    posix_sp = venv_313 / "lib" / "python3.13" / "site-packages"
    posix_sp.mkdir(parents=True)
    (venv_313 / "pyvenv.cfg").write_text("version = 3.13.18\n", encoding="utf-8")

    assert read_venv_python_abi(venv_312) == (3, 12)
    assert is_venv_abi_compatible(venv_312, host_abi=(3, 13)) is False
    assert is_venv_abi_compatible(venv_313, host_abi=(3, 13)) is True
    assert venv_site_packages_dirs(venv_312, host_abi=(3, 13)) == []
    assert posix_sp in venv_site_packages_dirs(venv_313, host_abi=(3, 13))


@pytest.mark.feature("WA-06")
def test_wa06_uc_warnings_gated_to_legacy_0x_not_1_0(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.code_puppy.catalog import get_cartridge_stats
    from tanukura_bento.code_puppy.plugin import install_into_code_puppy

    install_into_code_puppy(puppy_home=isolated_env.puppy_home, target_version="1.0")
    stats_v1 = get_cartridge_stats(puppy_home=isolated_env.puppy_home)
    for row in stats_v1:
        warnings = " ".join(str(w) for w in row.get("warnings", ()))
        assert "Missing UC wrapper" not in warnings
        assert row.get("health") == "ok"


@pytest.mark.feature("WA-06")
def test_wa06_pax_workspace_registry_missing_and_malformed_json(
    isolated_env: IsolatedBentoEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ensure_pax_on_sys_path(monkeypatch)
    from pydantic_ai_pax.builtin_plugins.workspaces.registry import WorkspaceRegistry

    reg_dir = isolated_env.xdg_state / "code_puppy" / "workspaces" / "registry"
    assert WorkspaceRegistry(reg_dir).list_workspaces() == []

    bad_ws = reg_dir / "ws_corrupt"
    bad_ws.mkdir(parents=True)
    (bad_ws / "workspace.json").write_text("{corrupt", encoding="utf-8")

    # Reading corrupt workspace entry must either skip cleanly or raise JSONDecodeError/ValueError, never hang
    try:
        items = WorkspaceRegistry(reg_dir).list_workspaces()
        assert isinstance(items, list)
    except (ValueError, json.JSONDecodeError):
        pass


@pytest.mark.feature("WA-06")
def test_wa06_cartridge_custom_command_invalid_flags_never_returns_str(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tanukura_bento.code_puppy.catalog import CARTRIDGES, load_cartridge_plugin_module

    emitted: list[str] = []
    handlers: list[Any] = []

    fake_cp = types.ModuleType("code_puppy")
    fake_cb = types.ModuleType("code_puppy.callbacks")
    fake_msg = types.ModuleType("code_puppy.messaging")
    fake_cb.register_callback = lambda ev, fn: handlers.append(fn) if ev == "custom_command" else None  # type: ignore[attr-defined]
    fake_msg.emit_info = lambda msg: emitted.append(str(msg))  # type: ignore[attr-defined]
    fake_cp.callbacks = fake_cb  # type: ignore[attr-defined]
    fake_cp.messaging = fake_msg  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "code_puppy", fake_cp)
    monkeypatch.setitem(sys.modules, "code_puppy.callbacks", fake_cb)
    monkeypatch.setitem(sys.modules, "code_puppy.messaging", fake_msg)

    spec = next(c for c in CARTRIDGES if c.id == "chroma-canon")
    mod = load_cartridge_plugin_module(spec)
    mod.register_legacy_callbacks()
    handler = handlers[0]

    ret = handler("/svg 'unclosed --invalid-flag", "svg")
    assert ret is True
    assert not isinstance(ret, str)


# ---------------------------------------------------------------------------
# WA-07: Bug 7 (Dependency Pins + tanukura_tui/pax.py) (5 tests)
# ---------------------------------------------------------------------------
@pytest.mark.feature("WA-07")
def test_wa07_pydantic_and_pydantic_ai_slim_lower_bound_pins() -> None:
    from packaging.requirements import Requirement
    from packaging.version import Version

    checked_pyprojects = [
        BENTO_SUITE_ROOT / "pyproject.toml",
        *[resolve_tool_path(cid) / "pyproject.toml" for cid in _CARTRIDGE_IDS],
    ]
    for repo in ALL_12_REPOS:
        candidate = resolve_repo_path(repo) / "pyproject.toml"
        if candidate.is_file() and candidate not in checked_pyprojects:
            checked_pyprojects.append(candidate)

    for pyproject in checked_pyprojects:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        proj = data.get("project", {})
        all_deps = list(proj.get("dependencies", []))
        for opt_deps in proj.get("optional-dependencies", {}).values():
            all_deps.extend(opt_deps)
        for dep_str in all_deps:
            req = Requirement(dep_str)
            norm = req.name.lower().replace("_", "-")
            if norm == "pydantic":
                assert Version("2.9.0") not in req.specifier, f"{pyproject} allows pydantic 2.9.0: {dep_str}"
                assert Version("2.10.0") in req.specifier, f"{pyproject} excludes pydantic 2.10.0: {dep_str}"
            elif norm == "pydantic-ai-slim":
                assert Version("2.68.0") not in req.specifier, (
                    f"{pyproject} allows pydantic-ai-slim <2.69.0: {dep_str}"
                )
                assert Version("2.69.0") in req.specifier, f"{pyproject} excludes pydantic-ai-slim 2.69.0: {dep_str}"


@pytest.mark.feature("WA-07")
def test_wa07_settings_menu_space_cycling_trap_all_rows_have_multiple_choices_no_conflict(
    fake_pax_host: FakePaxHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ensure_pax_on_sys_path(monkeypatch)
    from tanukura_tui.pax import TanukuraTuiPlugin, TanukuraTuiSettingsSource

    source = TanukuraTuiSettingsSource()
    rows = list(source.rows())
    assert rows, "TanukuraTuiSettingsSource.rows() must not be empty"
    for row in rows:
        choices = tuple(getattr(row, "choices", ()) or ())
        assert len(choices) > 1, f"FieldRow {row.key!r} must define >1 choices for Space cycling"

    plugin = TanukuraTuiPlugin(fake_pax_host, fake_pax_host.settings(TanukuraTuiPlugin.settings_model) if hasattr(TanukuraTuiPlugin, "settings_model") else None)
    menu = plugin.settings_menu()
    space_rules = fake_pax_host.check_settings_menu_space_cycling(menu)
    assert space_rules and all(space_rules.values()), f"Space-cycling rule violated: {space_rules}"


@pytest.mark.feature("WA-07")
def test_wa07_tanukura_tui_pax_rejects_invalid_choice_and_unknown_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ensure_pax_on_sys_path(monkeypatch)
    from tanukura_tui.pax import (
        TanukuraTuiSettingsSource,
        apply_pax_setting,
        validate_pax_setting,
    )

    source = TanukuraTuiSettingsSource()
    rows = {r.key: r for r in source.rows()}
    assert "theme" in rows
    err = source.problem(rows["theme"], "nonexistent_theme_xyz")
    assert isinstance(err, str) and err.strip() != ""

    assert validate_pax_setting("theme", "nonexistent") is not None
    assert validate_pax_setting("wave_count", "99") is not None
    with pytest.raises(ValueError):
        apply_pax_setting("unknown_key_xyz", "x")


@pytest.mark.feature("WA-07")
def test_wa07_tanukura_tui_pax_persistence_roundtrip_corrupt_and_missing_loadout(
    isolated_env: IsolatedBentoEnv,
    fake_pax_host: FakePaxHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ensure_pax_on_sys_path(monkeypatch)
    from tanukura_tui.pax import TanukuraTuiSettingsSource

    loadout_path = isolated_env.puppy_home / "tanukura" / "loadout.json"
    loadout_path.parent.mkdir(parents=True, exist_ok=True)
    loadout_path.write_text("{corrupt-json", encoding="utf-8")

    source = TanukuraTuiSettingsSource(host=fake_pax_host)
    rows = {r.key: r for r in source.rows()}
    theme_row = rows["theme"]
    alt_theme = next(c for c in theme_row.choices if c != theme_row.default)

    err = source.apply(theme_row, alt_theme)
    assert err is None
    assert source.current(theme_row) == alt_theme

    source_reloaded = TanukuraTuiSettingsSource(host=fake_pax_host)
    assert source_reloaded.current(theme_row) == alt_theme

    source_reloaded.reset(theme_row)
    assert source_reloaded.current(theme_row) == theme_row.default


@pytest.mark.feature("WA-07")
def test_wa07_apply_theme_to_pax_propagates_to_preimported_sys_modules_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tanukura_tui.pax import apply_theme_to_pax

    orig_accent = ("#000001",)
    fake_pkg = types.ModuleType("pydantic_ai_pax")
    fake_ui = types.ModuleType("pydantic_ai_pax.ui")
    fake_rend = types.ModuleType("pydantic_ai_pax.ui.rendering")
    fake_theme = types.ModuleType("pydantic_ai_pax.ui.rendering.theme")
    fake_banner = types.ModuleType("pydantic_ai_pax.ui.rendering.banner")

    fake_theme.ACCENT = orig_accent  # type: ignore[attr-defined]
    fake_banner.ACCENT = orig_accent  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "pydantic_ai_pax", fake_pkg)
    monkeypatch.setitem(sys.modules, "pydantic_ai_pax.ui", fake_ui)
    monkeypatch.setitem(sys.modules, "pydantic_ai_pax.ui.rendering", fake_rend)
    monkeypatch.setitem(sys.modules, "pydantic_ai_pax.ui.rendering.theme", fake_theme)
    monkeypatch.setitem(sys.modules, "pydantic_ai_pax.ui.rendering.banner", fake_banner)

    apply_theme_to_pax("kinpaku-gold", theme_module=fake_theme)
    assert fake_theme.ACCENT is not orig_accent
    assert fake_banner.ACCENT == fake_theme.ACCENT
