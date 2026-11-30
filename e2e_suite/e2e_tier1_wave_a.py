"""Tier 1 E2E Feature Coverage Tests — Wave A (`WA-01..WA-07`).

Covers native `TanukuraBentoPlugin` (`pydantic_ai_pax`), dual `code-puppy` 1.0 vs 0.0.x
installer, and all 7 Wave A integration bug fixes across `tanukura-bento-suite`,
`tanukura-tools`, and `tanukura-tui`.

All target package imports are intentionally lazy (inside test function bodies) so
`pytest --collect-only` remains clean during concurrent milestone implementation while
tests fail loudly at runtime if any requirement is unimplemented or broken.
"""

from __future__ import annotations

import inspect
import json
import os
import sqlite3
import subprocess
import sys
import threading
import tomllib
import types
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from e2e_suite.e2e_harness import (
    COMMAND_NAME_RE,
    FakePaxHost,
    FakeSettingsStore,
    IsolatedBentoEnv,
    code_puppy_1_0_python,
    is_legacy_plugin_dir,
    pax_env_pythonpath,
    repo_python_executable,
    resolve_repo_path,
    resolve_tool_path,
    run_async,
    run_cli,
)

pytestmark = [pytest.mark.e2e_tier1, pytest.mark.wave_a]

_WAVE_A_CARTRIDGE_DIRS: tuple[str, ...] = (
    "chroma-canon",
    "cipher-crest",
    "folio-forge",
    "layout-lens",
    "mesh-marshal",
    "schema-smith",
    "sonic-synthesis",
    "vm-vanguard",
)

_CARTRIDGE_COMMAND_SAMPLES: tuple[tuple[str, str, tuple[tuple[str, str], ...]], ...] = (
    ("chroma_canon", "chroma-canon", (("/svg", "svg"), ("/image", "image"))),
    ("cipher_crest", "cipher-crest", (("/cipher", "cipher"),)),
    ("folio_forge", "folio-forge", (("/folio", "folio"),)),
    ("layout_lens", "layout-lens", (("/layout", "layout"),)),
    ("mesh_marshal", "mesh-marshal", (("/mesh", "mesh"),)),
    ("schema_smith", "schema-smith", (("/schema", "schema"),)),
    ("sonic_synthesis", "sonic-synthesis", (("/audio", "audio"),)),
    ("vm_vanguard", "vm-vanguard", (("/vm", "vm"),)),
)


@contextmanager
def _with_pax_syspath() -> Iterator[None]:
    """Temporarily prepend `code-puppy`'s `site-packages` (`pydantic_ai_pax` / `pydantic_ai`) with cleanup."""
    pax_sp = pax_env_pythonpath()
    orig_sys_path = list(sys.path)
    try:
        if pax_sp is not None and str(pax_sp) not in sys.path:
            sys.path.insert(0, str(pax_sp))
        yield
    finally:
        sys.path[:] = orig_sys_path


def _run_code_puppy_python(
    code: str,
    *,
    env: dict[str, str],
    extra_pythonpath: list[Path] | None = None,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    cp_py = code_puppy_1_0_python()
    assert cp_py is not None and cp_py.is_file(), (
        "code-puppy==1.0.0 uv tool interpreter not found on host; Wave A integration requires it"
    )
    run_env = dict(env)
    paths = [str(p) for p in (extra_pythonpath or [])]
    if run_env.get("PYTHONPATH"):
        paths.append(run_env["PYTHONPATH"])
    if paths:
        run_env["PYTHONPATH"] = os.pathsep.join(paths)
    run_env["PYTHONUTF8"] = "1"
    run_env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [str(cp_py), "-c", code],
        env=run_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _parse_version_tuple(raw: str) -> tuple[int, ...]:
    nums: list[int] = []
    for part in raw.strip().split("."):
        digits = ""
        for ch in part:
            if ch.isdigit():
                digits += ch
            else:
                break
        if digits:
            nums.append(int(digits))
        else:
            break
    return tuple(nums)


# ---------------------------------------------------------------------------
# WA-01: Native TanukuraBentoPlugin (`pydantic_ai_pax.plugins.Plugin`)
# ---------------------------------------------------------------------------


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-01")
def test_wa01_pax_plugin_subclasses_plugin_with_process_scope(isolated_env: IsolatedBentoEnv) -> None:
    """WA-01: `TanukuraBentoPlugin` subclasses `pydantic_ai_pax.plugins.Plugin` with `scope == 'process'`."""
    bento_src = resolve_repo_path("tanukura-bento-suite") / "src"
    tui_src = resolve_repo_path("tanukura-tui") / "src"
    script = """
import json
from pydantic_ai_pax.plugins import Plugin
from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin

print(json.dumps({
    "is_subclass": issubclass(TanukuraBentoPlugin, Plugin),
    "scope": getattr(TanukuraBentoPlugin, "scope", None),
}))
"""
    proc = _run_code_puppy_python(script, env=isolated_env.env, extra_pythonpath=[bento_src, tui_src])
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["is_subclass"] is True
    assert payload["scope"] == "process"


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-01")
def test_wa01_pax_plugin_registers_slash_commands_and_completer(fake_pax_host: FakePaxHost) -> None:
    """WA-01: `TanukuraBentoPlugin` registers `/tanukura`, `/t`, `/狸` commands with `TanukuraCompleter`."""
    with _with_pax_syspath():
        from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin, TanukuraPluginSettings

        settings = fake_pax_host.settings(TanukuraPluginSettings)
        plugin = TanukuraBentoPlugin(fake_pax_host, settings)
        cmds = fake_pax_host.validate_commands(plugin)
        names = {c.name for c in cmds}
        assert {"tanukura", "t", "狸"}.issubset(names)
        for cmd in cmds:
            assert callable(cmd.handler)
            assert callable(cmd.complete)

        tan_completions = fake_pax_host.complete_command(plugin, "/tanukura ")
        tanuki_completions = fake_pax_host.complete_command(plugin, "/狸 ")
        for expected in ("status", "preset", "tui"):
            assert expected in tan_completions
            assert expected in tanuki_completions


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-01")
def test_wa01_pax_plugin_runs_status_and_offloads_tui_via_anyio(
    fake_pax_host: FakePaxHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WA-01: `/tanukura status` works and interactive TUI execution offloads off the event loop via `anyio`."""
    with _with_pax_syspath():
        from tanukura_bento.code_puppy import pax_plugin as pax_mod

        settings = fake_pax_host.settings(pax_mod.TanukuraPluginSettings)
        plugin = pax_mod.TanukuraBentoPlugin(fake_pax_host, settings)

        status_out = run_async(fake_pax_host.run_command(plugin, "/tanukura status"))
        alias_out = run_async(fake_pax_host.run_command(plugin, "/t status"))
        combined = f"{status_out}\n{fake_pax_host.console_output}"
        assert "Tanukura" in combined
        assert "Loadout" in combined
        assert "Loadout" in f"{alias_out}\n{fake_pax_host.console_output}"

        caller_thread_id = threading.get_ident()
        observed: list[int] = []

        def _fake_tui_runner(*_args: Any, **_kwargs: Any) -> bool:
            observed.append(threading.get_ident())
            return False

        # Patch whichever launcher symbol `pax_plugin` or `tui` exposes
        if hasattr(pax_mod, "run_control_center_tui"):
            monkeypatch.setattr(pax_mod, "run_control_center_tui", _fake_tui_runner)
        else:
            from tanukura_bento.code_puppy import tui as tui_mod

            monkeypatch.setattr(tui_mod, "run_control_center_tui", _fake_tui_runner)

        run_async(fake_pax_host.run_command(plugin, "/t tui"))
        assert len(observed) == 1
        assert observed[0] != caller_thread_id, "Interactive TUI must run in an anyio worker thread, not the event loop"


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-01")
def test_wa01_pax_plugin_capabilities_deferred_toolsets_and_hooks(fake_pax_host: FakePaxHost) -> None:
    """WA-01: `get_capabilities()` yields deferred `Toolset` capabilities (`code_mode_native`) and `Hooks`."""
    with _with_pax_syspath():
        from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin, TanukuraPluginSettings

        settings = fake_pax_host.settings(TanukuraPluginSettings)
        plugin = TanukuraBentoPlugin(fake_pax_host, settings)
        caps = list(plugin.get_capabilities())
        assert len(caps) >= 2

        hooks_caps = [c for c in caps if type(c).__name__ == "Hooks"]
        assert hooks_caps, f"Expected a `Hooks` capability in {caps!r}"
        hook = hooks_caps[0]
        assert hasattr(hook, "before_tool_execute")
        assert hasattr(hook, "after_tool_execute")

        toolset_caps = [c for c in caps if getattr(c, "defer_loading", None) is True or hasattr(c, "toolset")]
        assert toolset_caps, f"Expected at least one deferred Toolset capability in {caps!r}"
        assert any(getattr(tc, "defer_loading", False) is True for tc in toolset_caps)

        found_code_mode_native = False
        for tc in toolset_caps:
            inner = getattr(tc, "toolset", tc)
            tools = getattr(inner, "tools", {})
            if isinstance(tools, dict):
                for tool in tools.values():
                    meta = getattr(tool, "metadata", None) or {}
                    if meta.get("code_mode_native") is True:
                        found_code_mode_native = True
                        break
        assert found_code_mode_native is True


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-01")
def test_wa01_pax_plugin_settings_menu_choices_persistence_and_reload(
    fake_pax_host: FakePaxHost,
    fake_settings_store: FakeSettingsStore,
) -> None:
    """WA-01: `settings_menu()` has choice-driven `FieldRow`s, persists updates, and reloads `tanukura`."""
    with _with_pax_syspath():
        from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin, TanukuraPluginSettings

        settings = fake_pax_host.settings(TanukuraPluginSettings)
        plugin = TanukuraBentoPlugin(fake_pax_host, settings)
        menu = plugin.settings_menu()
        assert menu is not None

        space_rules = FakePaxHost.check_settings_menu_space_cycling(menu)
        assert space_rules, "SettingsMenu must expose rows"
        assert any(space_rules.values()), f"Expected choice-driven rows supporting Space cycling: {space_rules}"

        rows = list(menu.source.rows())
        choice_row = next(r for r in rows if len(getattr(r, "choices", ()) or ()) >= 2)
        current_val = menu.source.current(choice_row)
        next_val = next(c for c in choice_row.choices if c != current_val)

        msg = menu.source.apply(choice_row, next_val)
        assert msg
        assert menu.source.current(choice_row) == next_val
        assert "tanukura" in fake_pax_host.plugins.reloaded_names
        assert fake_settings_store.plugins() or fake_pax_host._settings


# ---------------------------------------------------------------------------
# WA-02: Dual `code_puppy` 1.0 vs 0.0.x Installer
# ---------------------------------------------------------------------------


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-02")
def test_wa02_v1_user_install_omits_register_callbacks_and_mcp_store(isolated_env: IsolatedBentoEnv) -> None:
    """WA-02: Installing into `code_puppy` 1.0 writes native `__init__.py`, omits `register_callbacks.py` & MCPStore."""
    res = run_cli(
        ["bento", "install-puppy", "--puppy-home", str(isolated_env.puppy_home), "--json"],
        env=isolated_env.env,
    )
    assert res.returncode == 0, f"stderr={res.stderr}"
    summary = json.loads(res.stdout)
    assert summary["installed"] is True

    plugin_dir = isolated_env.puppy_home / "plugins" / "tanukura"
    init_file = plugin_dir / "__init__.py"
    assert init_file.is_file()
    assert "TanukuraBentoPlugin" in init_file.read_text(encoding="utf-8")
    assert not (plugin_dir / "register_callbacks.py").exists()
    assert is_legacy_plugin_dir(plugin_dir) is False

    mcp_json = isolated_env.puppy_home / "mcp.json"
    if mcp_json.is_file():
        mcp_data = json.loads(mcp_json.read_text(encoding="utf-8"))
        assert "tanukura-bento" not in mcp_data.get("servers", {})


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-02")
def test_wa02_v1_project_install_no_pyc_and_scope_project(isolated_env: IsolatedBentoEnv) -> None:
    """WA-02: Project-scoped `bento install-puppy --project` creates source-only plugin with zero `.pyc` files."""
    res = run_cli(
        [
            "bento",
            "install-puppy",
            "--puppy-home",
            str(isolated_env.puppy_home),
            "--project",
            str(isolated_env.workspace),
            "--json",
        ],
        env=isolated_env.env,
    )
    assert res.returncode == 0, f"stderr={res.stderr}"
    summary = json.loads(res.stdout)
    assert summary["scope"] == "project"

    proj_plugin = isolated_env.workspace / ".code_puppy" / "plugins" / "tanukura"
    assert (proj_plugin / "__init__.py").is_file()
    assert "TanukuraBentoPlugin" in (proj_plugin / "__init__.py").read_text(encoding="utf-8")
    assert not (proj_plugin / "register_callbacks.py").exists()
    assert list(proj_plugin.rglob("*.pyc")) == []


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-02")
def test_wa02_v1_upgrade_removes_stale_register_callbacks(isolated_env: IsolatedBentoEnv) -> None:
    """WA-02: Upgrading an existing `0.0.x` plugin directory to `1.0` removes stale `register_callbacks.py`."""
    from tanukura_bento.code_puppy.plugin import install_into_code_puppy

    plugin_dir = isolated_env.puppy_home / "plugins" / "tanukura"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    stale_legacy = plugin_dir / "register_callbacks.py"
    stale_legacy.write_text("# stale 0.0.x legacy callbacks\n", encoding="utf-8")

    result = install_into_code_puppy(puppy_home=isolated_env.puppy_home)
    assert result["installed"] is True
    assert not stale_legacy.exists()
    assert is_legacy_plugin_dir(plugin_dir) is False
    assert "TanukuraBentoPlugin" in (plugin_dir / "__init__.py").read_text(encoding="utf-8")


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-02")
def test_wa02_0x_legacy_install_writes_register_callbacks_and_uc(
    isolated_env: IsolatedBentoEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WA-02: Targeting `code-puppy` 0.0.x writes `register_callbacks.py` and UC wrappers."""
    from tanukura_bento.code_puppy import plugin as plugin_mod

    monkeypatch.setattr(plugin_mod, "_detect_code_puppy_target_version", lambda *a, **kw: "0.0.x", raising=False)
    monkeypatch.setenv("TANUKURA_CODE_PUPPY_TARGET", "0.0.x")
    # Ensure `pydantic_ai_pax` appears unavailable in-process if installer probes importlib
    monkeypatch.setitem(sys.modules, "pydantic_ai_pax", None)

    install_kwargs: dict[str, Any] = {"puppy_home": isolated_env.puppy_home, "sync_uc": True}
    sig_params = inspect.signature(plugin_mod.install_into_code_puppy).parameters
    for param_name, param_val in (
        ("target_version", "0.0.x"),
        ("code_puppy_version", "0.0.x"),
        ("target", "0.0.x"),
        ("legacy", True),
    ):
        if param_name in sig_params:
            install_kwargs[param_name] = param_val
            break

    result = plugin_mod.install_into_code_puppy(**install_kwargs)
    assert result["installed"] is True

    plugin_dir = isolated_env.puppy_home / "plugins" / "tanukura"
    assert (plugin_dir / "register_callbacks.py").is_file()
    assert is_legacy_plugin_dir(plugin_dir) is True
    uc_dir = isolated_env.puppy_home / "plugins" / "universal_constructor" / "bento"
    assert uc_dir.is_dir() and any(uc_dir.glob("*.py"))


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-02")
def test_wa02_real_code_puppy_1_0_discovers_installed_tanukura_plugin(isolated_env: IsolatedBentoEnv) -> None:
    """WA-02: Real `code-puppy==1.0.0` runtime discovers the installed native `tanukura` plugin as non-legacy."""
    res = run_cli(
        ["bento", "install-puppy", "--puppy-home", str(isolated_env.puppy_home), "--json"],
        env=isolated_env.env,
    )
    assert res.returncode == 0, f"stderr={res.stderr}"

    script = f"""
import json
from pathlib import Path
from code_puppy.distribution import is_legacy_plugin

plugin_dir = Path({str(isolated_env.puppy_home / "plugins" / "tanukura")!r})
init_file = plugin_dir / "__init__.py"
ns = {{}}
exec(compile(init_file.read_text(encoding="utf-8"), str(init_file), "exec"), ns)
from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin
print(json.dumps({{
    "is_legacy": is_legacy_plugin(init_file),
    "exports_plugin": "TanukuraBentoPlugin" in ns,
    "same_cls": ns.get("TanukuraBentoPlugin") is TanukuraBentoPlugin,
}}))
"""
    proc = _run_code_puppy_python(script, env=isolated_env.env)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["is_legacy"] is False
    assert data["exports_plugin"] is True
    assert data["same_cls"] is True


# ---------------------------------------------------------------------------
# WA-03: Bug 1 (`payload_json` -> `payload` in `catalog.py:1423`)
# ---------------------------------------------------------------------------


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-03")
def test_wa03_read_recent_bento_events_unwraps_payload(isolated_env: IsolatedBentoEnv) -> None:
    """WA-03: `read_recent_bento_events()` reads `bento_events.payload` and unwraps nested event payload."""
    from tanukura_bento.bus import BentoEventBus
    from tanukura_bento.code_puppy.catalog import read_recent_bento_events

    bus = BentoEventBus(db_path=isolated_env.bento_home / "events.db")
    bus.publish("model.verified", source_app="model-mapper", payload={"sha256": "deadbeef", "size_gb": 4.2})

    events = read_recent_bento_events(limit=5)
    assert len(events) == 1
    assert events[0]["topic"] == "model.verified"
    assert events[0]["source_app"] == "model-mapper"
    assert events[0]["payload"]["sha256"] == "deadbeef"
    assert events[0]["payload"]["size_gb"] == 4.2


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-03")
def test_wa03_slash_bento_events_displays_real_events(isolated_env: IsolatedBentoEnv) -> None:
    """WA-03: `/tanukura bento events` renders real recorded events instead of empty fallback text."""
    from tanukura_bento.bus import BentoEventBus
    from tanukura_bento.code_puppy.commands import handle_tanukura_command

    bus = BentoEventBus(db_path=isolated_env.bento_home / "events.db")
    bus.publish("pr.reviewed", source_app="pr-proctor", payload={"pr": 42})
    bus.publish("stream.drift_detected", source_app="stream-steward", payload={"stream": "main"})

    out = handle_tanukura_command(["bento", "events", "10"], puppy_home=isolated_env.puppy_home)
    assert "No events recorded yet" not in out
    assert "pr.reviewed" in out
    assert "stream.drift_detected" in out


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-03")
def test_wa03_cli_bento_events_returns_published_rows(isolated_env: IsolatedBentoEnv) -> None:
    """WA-03: `bento events --limit 5` prints published events from `events.db`."""
    from tanukura_bento.bus import BentoEventBus

    bus = BentoEventBus(db_path=isolated_env.bento_home / "events.db")
    bus.publish("vm.started", source_app="vm-vanguard", payload={"vm_id": "vm-101"})

    res = run_cli(["bento", "events", "--limit", "5"], env=isolated_env.env)
    assert res.returncode == 0, f"stderr={res.stderr}"
    assert "vm.started" in res.stdout
    assert "vm-vanguard" in res.stdout


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-03")
def test_wa03_events_db_schema_has_payload_column_and_chronological_tail(isolated_env: IsolatedBentoEnv) -> None:
    """WA-03: `bento_events` table uses `payload` column and `read_recent_bento_events` returns chronological tail."""
    from tanukura_bento.bus import BentoEventBus
    from tanukura_bento.code_puppy.catalog import read_recent_bento_events

    db_path = isolated_env.bento_home / "events.db"
    bus = BentoEventBus(db_path=db_path)
    for idx in range(5):
        bus.publish(f"evt.{idx}", source_app="bento-hub", payload={"seq_idx": idx})

    with sqlite3.connect(db_path) as conn:
        cols = [row[1] for row in conn.execute("PRAGMA table_info(bento_events)").fetchall()]
    assert "payload" in cols
    assert "payload_json" not in cols

    tail = read_recent_bento_events(limit=3)
    assert [e["topic"] for e in tail] == ["evt.2", "evt.3", "evt.4"]


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-03")
def test_wa03_read_recent_bento_events_preserves_utf8_and_nested_dict(isolated_env: IsolatedBentoEnv) -> None:
    """WA-03: `read_recent_bento_events()` preserves Unicode (`狸`) and nested dict payload structure."""
    from tanukura_bento.bus import BentoEventBus
    from tanukura_bento.code_puppy.catalog import read_recent_bento_events

    bus = BentoEventBus(db_path=isolated_env.bento_home / "events.db")
    bus.publish("signal.scored", source_app="bento-hub", payload={"glyph": "狸", "meta": {"score": 9}})

    events = read_recent_bento_events(limit=1)
    assert len(events) == 1
    assert events[0]["payload"] == {"glyph": "狸", "meta": {"score": 9}}


# ---------------------------------------------------------------------------
# WA-04: Bug 2 (Entry-Point Deduplication)
# ---------------------------------------------------------------------------


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-04")
def test_wa04_pyproject_entry_points_sole_owner_is_bento_suite() -> None:
    """WA-04: `tanukura-bento-suite` is the sole owner of `code_puppy.plugins`; `tanukura-hub` & 8 tools omit it."""
    suite_toml = tomllib.loads(
        (resolve_repo_path("tanukura-bento-suite") / "pyproject.toml").read_text(encoding="utf-8")
    )
    suite_eps = suite_toml.get("project", {}).get("entry-points", {}).get("code_puppy.plugins", {})
    assert "tanukura" in suite_eps

    for tool_name in ("tanukura-hub", *_WAVE_A_CARTRIDGE_DIRS):
        tool_toml = tomllib.loads((resolve_tool_path(tool_name) / "pyproject.toml").read_text(encoding="utf-8"))
        eps = tool_toml.get("project", {}).get("entry-points", {})
        assert "code_puppy.plugins" not in eps, (
            f"{tool_name}/pyproject.toml still declares competing code_puppy.plugins entry-points: {eps}"
        )


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-04")
def test_wa04_no_register_legacy_callbacks_entry_points_anywhere() -> None:
    """WA-04: Zero `register_legacy_callbacks` entries exist in any `pyproject.toml` `code_puppy.plugins` table."""
    for pkg_dir in (
        resolve_repo_path("tanukura-bento-suite"),
        resolve_tool_path("tanukura-hub"),
        *[resolve_tool_path(name) for name in _WAVE_A_CARTRIDGE_DIRS],
    ):
        data = tomllib.loads((pkg_dir / "pyproject.toml").read_text(encoding="utf-8"))
        cp_eps = data.get("project", {}).get("entry-points", {}).get("code_puppy.plugins", {})
        for ep_name, target in cp_eps.items():
            assert "register_legacy_callbacks" not in str(target), (
                f"Competing legacy entry point {ep_name}={target!r} found in {pkg_dir}"
            )


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-04")
def test_wa04_install_cleans_legacy_cartridge_plugin_dirs(isolated_env: IsolatedBentoEnv) -> None:
    """WA-04: `install_into_code_puppy()` cleans all 8 legacy per-cartridge plugin directories."""
    from tanukura_bento.code_puppy.plugin import install_into_code_puppy

    plugins_dir = isolated_env.puppy_home / "plugins"
    legacy_names = (
        "chroma_canon",
        "layout_lens",
        "sonic_synthesis",
        "schema_smith",
        "folio_forge",
        "mesh_marshal",
        "cipher_crest",
        "vm_vanguard",
    )
    for name in legacy_names:
        d = plugins_dir / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "__init__.py").write_text("# legacy\n", encoding="utf-8")

    install_into_code_puppy(puppy_home=isolated_env.puppy_home)
    for name in legacy_names:
        assert not (plugins_dir / name).exists()
    assert (plugins_dir / "tanukura").is_dir()


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-04")
def test_wa04_minimal_loadout_does_not_dump_disabled_cartridges(
    isolated_env: IsolatedBentoEnv,
    fake_pax_host: FakePaxHost,
) -> None:
    """WA-04: Applying `minimal` preset prevents disabled cartridges from appearing in `TanukuraBentoPlugin`."""
    with _with_pax_syspath():
        from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin, TanukuraPluginSettings

        from tanukura_bento.code_puppy.catalog import apply_loadout_preset

        apply_loadout_preset("minimal", puppy_home=isolated_env.puppy_home)
        settings = fake_pax_host.settings(TanukuraPluginSettings)
        plugin = TanukuraBentoPlugin(fake_pax_host, settings)

        exposed_tool_names: set[str] = set()
        exposed_ids: set[str] = set()
        for cap in plugin.get_capabilities():
            cid = getattr(cap, "id", None)
            if cid:
                exposed_ids.add(str(cid))
            inner = getattr(cap, "toolset", cap)
            tools = getattr(inner, "tools", {})
            if isinstance(tools, dict):
                exposed_tool_names.update(tools.keys())

        assert exposed_ids or exposed_tool_names, "Expected minimal loadout to expose enabled toolsets"
        assert exposed_tool_names, "Expected enabled minimal tools in exposed_tool_names"
        assert "vm-vanguard" not in exposed_ids
        assert "sonic-synthesis" not in exposed_ids
        assert not any(name.startswith("vm_") or name.startswith("audio_") for name in exposed_tool_names)


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-04")
def test_wa04_bento_install_json_declares_single_owner(isolated_env: IsolatedBentoEnv) -> None:
    """WA-04: `bento install --harness code-puppy --json` succeeds and reports single plugin owner."""
    res = run_cli(
        ["bento", "install", "--harness", "code-puppy", "--json"],
        env=isolated_env.env,
    )
    assert res.returncode == 0, f"stderr={res.stderr}"
    payload = json.loads(res.stdout)
    assert payload.get("ok") is True or payload.get("installed") is True
    assert payload.get("owner") == "tanukura-bento-suite" or any(
        h.get("harness") == "code-puppy" for h in payload.get("installed_harnesses", [])
    )


# ---------------------------------------------------------------------------
# WA-05: Bugs 3 & 4 (Live Reload + `/狸` & `TanukuraCompleter`)
# ---------------------------------------------------------------------------


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-05")
def test_wa05_tanuki_unicode_command_registered_and_dispatched(fake_pax_host: FakePaxHost) -> None:
    """WA-05: Unicode `/狸` command passes Pax name regex, registers, and dispatches `/狸 status`."""
    with _with_pax_syspath():
        from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin, TanukuraPluginSettings

        assert COMMAND_NAME_RE.fullmatch("狸") is not None
        settings = fake_pax_host.settings(TanukuraPluginSettings)
        plugin = TanukuraBentoPlugin(fake_pax_host, settings)
        cmds = {c.name: c for c in fake_pax_host.validate_commands(plugin)}
        assert {"tanukura", "t", "狸"}.issubset(cmds.keys())

        out = run_async(fake_pax_host.run_command(plugin, "/狸 status"))
        combined = f"{out}\n{fake_pax_host.console_output}"
        assert "Agent Loadout:" in combined or "Loadout" in combined


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-05")
def test_wa05_tanukura_completer_covers_all_3_triggers_and_stages(fake_pax_host: FakePaxHost) -> None:
    """WA-05: `TanukuraCompleter` and plugin command completion cover `/tanukura`, `/t`, `/狸` across stages."""
    with _with_pax_syspath():
        from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin, TanukuraPluginSettings

        from tanukura_bento.code_puppy.completer import TRIGGERS, TanukuraCompleter

        assert TRIGGERS == ("/tanukura", "/t", "/狸")
        completer = TanukuraCompleter()
        doc_cls = types.SimpleNamespace
        stage1 = [c.text for c in completer.get_completions(doc_cls(text_before_cursor="/狸 "), None)]
        for expected in ("tui", "status", "preset", "image", "bento"):
            assert expected in stage1

        stage2_img = [c.text for c in completer.get_completions(doc_cls(text_before_cursor="/狸 image "), None)]
        assert {"inspect", "validate"}.issubset(set(stage2_img))

        settings = fake_pax_host.settings(TanukuraPluginSettings)
        plugin = TanukuraBentoPlugin(fake_pax_host, settings)
        assert {"visual", "minimal", "full"}.issubset(set(fake_pax_host.complete_command(plugin, "/t preset ")))
        assert {"all", "chroma-canon"}.issubset(set(fake_pax_host.complete_command(plugin, "/tanukura enable ")))


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-05")
def test_wa05_loadout_mutation_calls_host_plugins_reload(fake_pax_host: FakePaxHost) -> None:
    """WA-05: Mutating loadout via `/t enable sonic-synthesis` triggers `host.plugins.reload('tanukura')`."""
    with _with_pax_syspath():
        from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin, TanukuraPluginSettings

        settings = fake_pax_host.settings(TanukuraPluginSettings)
        plugin = TanukuraBentoPlugin(fake_pax_host, settings)
        run_async(fake_pax_host.run_command(plugin, "/t enable sonic-synthesis"))
        assert "tanukura" in fake_pax_host.plugins.reloaded_names


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-05")
def test_wa05_reload_active_puppy_agent_avoids_deleted_agent_manager(
    fake_pax_host: FakePaxHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WA-05: `reload_active_puppy_agent()` works without `code_puppy.agents.agent_manager`."""
    with _with_pax_syspath():
        from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin, TanukuraPluginSettings

        from tanukura_bento.code_puppy.catalog import reload_active_puppy_agent

        monkeypatch.setitem(sys.modules, "code_puppy.agents.agent_manager", None)

        settings = fake_pax_host.settings(TanukuraPluginSettings)
        _plugin = TanukuraBentoPlugin(fake_pax_host, settings)

        reloaded = reload_active_puppy_agent()
        assert isinstance(reloaded, bool)
        assert reloaded is True or "tanukura" in fake_pax_host.plugins.reloaded_names


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-05")
def test_wa05_real_pax_command_accepts_tanuki_and_completes(isolated_env: IsolatedBentoEnv) -> None:
    """WA-05: Real `pydantic_ai_pax.commands.Command` accepts `name='狸'` and registers in `CommandRegistry`."""
    bento_src = resolve_repo_path("tanukura-bento-suite") / "src"
    tui_src = resolve_repo_path("tanukura-tui") / "src"
    script = """
import json
from pydantic_ai_pax.commands import Command, CommandRegistry
from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin

async def _noop(ctx):
    return None

cmd = Command(name="狸", description="Tanukura", handler=_noop, complete=lambda args: ["status", "preset"])
reg = CommandRegistry()
reg.register(cmd)
print(json.dumps({
    "registered": "狸" in reg,
    "completed": list(cmd.complete([])),
    "has_get_commands": hasattr(TanukuraBentoPlugin, "get_commands"),
}))
"""
    proc = _run_code_puppy_python(script, env=isolated_env.env, extra_pythonpath=[bento_src, tui_src])
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["registered"] is True
    assert data["completed"] == ["status", "preset"]
    assert data["has_get_commands"] is True


# ---------------------------------------------------------------------------
# WA-06: Bugs 5 & 6 (`_custom_command`, Paths, UC Gating, Pax Workspace)
# ---------------------------------------------------------------------------


def _run_tools_python(
    code: str,
    *,
    env: dict[str, str],
    extra_pythonpath: list[Path] | None = None,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    tools_py = repo_python_executable("tanukura-tools")
    run_env = dict(env)
    paths = [str(p) for p in (extra_pythonpath or [])]
    if run_env.get("PYTHONPATH"):
        paths.append(run_env["PYTHONPATH"])
    if paths:
        run_env["PYTHONPATH"] = os.pathsep.join(paths)
    run_env["PYTHONUTF8"] = "1"
    run_env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [str(tools_py), "-c", code],
        env=run_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-06")
def test_wa06_all_8_cartridges_custom_command_emit_info_and_return_true(
    isolated_env: IsolatedBentoEnv,
) -> None:
    """WA-06: All 8 cartridges' `_custom_command` emit via `messaging.emit_info` and return `True`, never `str`."""
    samples = [
        (pkg, str(resolve_tool_path(d) / "src"), [list(pair) for pair in cases])
        for pkg, d, cases in _CARTRIDGE_COMMAND_SAMPLES
    ]
    script = f"""
import importlib, json, sys, types

captured_callbacks = []
emitted_infos = []

fake_callbacks = types.ModuleType("code_puppy.callbacks")
fake_callbacks.register_callback = lambda event, fn: captured_callbacks.append(fn) if event == "custom_command" else None
fake_messaging = types.ModuleType("code_puppy.messaging")
fake_messaging.emit_info = lambda msg, **kw: emitted_infos.append(str(msg))
fake_cp = types.ModuleType("code_puppy")
fake_cp.callbacks = fake_callbacks
fake_cp.messaging = fake_messaging

sys.modules["code_puppy"] = fake_cp
sys.modules["code_puppy.callbacks"] = fake_callbacks
sys.modules["code_puppy.messaging"] = fake_messaging

for pkg_name, tool_src, cmd_cases in {json.dumps(samples)}:
    if tool_src not in sys.path:
        sys.path.insert(0, tool_src)
    mod = importlib.import_module(f"{{pkg_name}}.code_puppy_plugin")
    captured_callbacks.clear()
    mod.register_legacy_callbacks()
    assert captured_callbacks, f"{{pkg_name}} registered no custom_command callback"
    handler = captured_callbacks[-1]
    for raw_cmd, cmd_name in cmd_cases:
        emitted_infos.clear()
        res = handler(raw_cmd, cmd_name)
        assert res is True, f"{{pkg_name}} _custom_command({{raw_cmd!r}}) returned {{res!r}}, expected True"
        assert emitted_infos and emitted_infos[0].strip(), f"{{pkg_name}} did not emit info for {{raw_cmd!r}}"
"""
    proc = _run_tools_python(script, env=isolated_env.env)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-06")
def test_wa06_all_8_cartridges_custom_command_ignore_other_names(
    isolated_env: IsolatedBentoEnv,
) -> None:
    """WA-06: All 8 cartridges' `_custom_command` return `None` and emit nothing for unrelated commands."""
    samples = [
        (pkg, str(resolve_tool_path(d) / "src"))
        for pkg, d, _ in _CARTRIDGE_COMMAND_SAMPLES
    ]
    script = f"""
import importlib, json, sys, types

captured_callbacks = []
emitted_infos = []

fake_callbacks = types.ModuleType("code_puppy.callbacks")
fake_callbacks.register_callback = lambda event, fn: captured_callbacks.append(fn) if event == "custom_command" else None
fake_messaging = types.ModuleType("code_puppy.messaging")
fake_messaging.emit_info = lambda msg, **kw: emitted_infos.append(str(msg))
fake_cp = types.ModuleType("code_puppy")
fake_cp.callbacks = fake_callbacks
fake_cp.messaging = fake_messaging

sys.modules["code_puppy"] = fake_cp
sys.modules["code_puppy.callbacks"] = fake_callbacks
sys.modules["code_puppy.messaging"] = fake_messaging

for pkg_name, tool_src in {json.dumps(samples)}:
    if tool_src not in sys.path:
        sys.path.insert(0, tool_src)
    mod = importlib.import_module(f"{{pkg_name}}.code_puppy_plugin")
    captured_callbacks.clear()
    emitted_infos.clear()
    mod.register_legacy_callbacks()
    assert captured_callbacks, f"{{pkg_name}} registered no custom_command callback"
    handler = captured_callbacks[-1]
    assert handler("/unrelated_cmd", "unrelated_cmd") is None
    assert emitted_infos == []
"""
    proc = _run_tools_python(script, env=isolated_env.env)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-06")
def test_wa06_generated_bootstrap_uses_get_bento_home_cross_platform(isolated_env: IsolatedBentoEnv) -> None:
    """WA-06: Generated plugin bootstrap resolves `installation.json` via `get_bento_home()` conventions."""
    from tanukura_bento.code_puppy.plugin import install_into_code_puppy
    from tanukura_bento.installer import write_bento_runtime_shims

    write_bento_runtime_shims(bento_home=isolated_env.bento_home)
    install_into_code_puppy(puppy_home=isolated_env.puppy_home)

    init_text = (isolated_env.puppy_home / "plugins" / "tanukura" / "__init__.py").read_text(encoding="utf-8")
    assert 'Path.home() / ".config"' not in init_text
    assert "XDG_DATA_HOME" in init_text or "get_bento_home" in init_text


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-06")
def test_wa06_cross_platform_venv_site_packages_and_abi_check(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    """WA-06: `venv_site_packages_dirs` + ABI check work on POSIX & Windows venv layouts and bootstrap code."""
    from tanukura_bento.code_puppy.plugin import install_into_code_puppy
    from tanukura_bento.runtime import is_venv_abi_compatible, read_venv_python_abi, venv_site_packages_dirs

    venv_posix = tmp_path / "venv_posix"
    posix_sp = venv_posix / "lib" / "python3.13" / "site-packages"
    posix_sp.mkdir(parents=True)
    (venv_posix / "pyvenv.cfg").write_text("home = /usr/bin\nversion = 3.13.18\n", encoding="utf-8")

    assert read_venv_python_abi(venv_posix) == (3, 13)
    assert posix_sp in venv_site_packages_dirs(venv_posix, (3, 13))
    assert is_venv_abi_compatible(venv_posix, (3, 13)) is True
    assert is_venv_abi_compatible(venv_posix, (3, 11)) is False

    install_into_code_puppy(puppy_home=isolated_env.puppy_home)
    init_text = (isolated_env.puppy_home / "plugins" / "tanukura" / "__init__.py").read_text(encoding="utf-8")
    assert "venv_site_packages_dirs" in init_text or "site-packages" in init_text


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-06")
def test_wa06_uc_missing_warnings_gated_for_code_puppy_1_0(isolated_env: IsolatedBentoEnv) -> None:
    """WA-06: `get_cartridge_stats()` does not report `Missing UC wrapper` warnings on `code_puppy` 1.0."""
    from tanukura_bento.code_puppy.catalog import CARTRIDGE_BY_ID, get_cartridge_stats, load_config
    from tanukura_bento.code_puppy.plugin import install_into_code_puppy

    install_into_code_puppy(puppy_home=isolated_env.puppy_home)
    cfg = load_config(isolated_env.puppy_home)
    spec = CARTRIDGE_BY_ID["chroma-canon"]
    st = get_cartridge_stats(spec, cfg, isolated_env.puppy_home)
    assert st["health"] == "ok"
    assert not any("Missing UC wrapper" in issue for issue in st["issues"])


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-06")
def test_wa06_pax_workspace_registry_targets_runtime_state_dir(isolated_env: IsolatedBentoEnv) -> None:
    """WA-06: Tanukura workspace discovery targets Pax `<runtime_state_dir>/workspaces/registry/<ID>/workspace.json`."""
    ws_dir = isolated_env.xdg_state / "code_puppy" / "workspaces" / "registry" / "ws_test_01"
    ws_dir.mkdir(parents=True, exist_ok=True)
    ws_file = ws_dir / "workspace.json"
    ws_file.write_text(
        json.dumps(
            {
                "id": "ws_test_01",
                "kind": "task",
                "backend": "local-worktree",
                "repo": str(isolated_env.workspace),
                "ref": "HEAD",
                "branch": "main",
                "path": str(isolated_env.workspace),
                "root": str(isolated_env.workspace),
                "created": "2026-11-28T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    from tanukura_bento.code_puppy import catalog as catalog_mod

    resolver = getattr(catalog_mod, "resolve_pax_workspace_registry_dir", None) or getattr(
        catalog_mod, "get_pax_workspaces_dir", None
    )
    assert callable(resolver), "Expected Pax workspace registry resolver in tanukura_bento.code_puppy.catalog"
    resolved_dir = Path(resolver())
    assert resolved_dir == (isolated_env.xdg_state / "code_puppy" / "workspaces" / "registry")
    assert (resolved_dir / "ws_test_01" / "workspace.json").is_file()

    # Cross-check against real code_puppy.identity.runtime_state_dir()
    script = """
import json
from code_puppy.identity import runtime_state_dir
print(json.dumps({"runtime_state_dir": str(runtime_state_dir())}))
"""
    proc = _run_code_puppy_python(script, env=isolated_env.env)
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    rt_dir = Path(json.loads(proc.stdout.strip().splitlines()[-1])["runtime_state_dir"])
    assert resolved_dir == rt_dir / "workspaces" / "registry"


# ---------------------------------------------------------------------------
# WA-07: Bug 7 (Dependency Pins + `tanukura_tui/pax.py`)
# ---------------------------------------------------------------------------


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-07")
def test_wa07_pyproject_pins_pydantic_2_10_and_pydantic_ai_slim_2_69() -> None:
    """WA-07: `tanukura-bento-suite`, `tanukura-hub`, and all 8 tools pin `pydantic>=2.10` & `pydantic-ai-slim>=2.69.0`."""
    pkg_dirs = [
        resolve_repo_path("tanukura-bento-suite"),
        resolve_tool_path("tanukura-hub"),
        *[resolve_tool_path(name) for name in _WAVE_A_CARTRIDGE_DIRS],
    ]
    checked_pydantic = 0
    checked_slim = 0
    for pkg_dir in pkg_dirs:
        data = tomllib.loads((pkg_dir / "pyproject.toml").read_text(encoding="utf-8"))
        project = data.get("project", {})
        all_deps: list[str] = list(project.get("dependencies", []))
        for group_deps in project.get("optional-dependencies", {}).values():
            all_deps.extend(group_deps)
        for dep in all_deps:
            cleaned = dep.strip()
            if cleaned.startswith("pydantic>="):
                ver = _parse_version_tuple(cleaned.split(">=", 1)[1].split(",")[0])
                assert ver >= (2, 10), f"{pkg_dir.name} pins {cleaned!r}, expected >=2.10"
                checked_pydantic += 1
            elif cleaned.startswith("pydantic-ai-slim>="):
                ver = _parse_version_tuple(cleaned.split(">=", 1)[1].split(",")[0])
                assert ver >= (2, 69, 0), f"{pkg_dir.name} pins {cleaned!r}, expected >=2.69.0"
                checked_slim += 1

    assert checked_pydantic >= len(pkg_dirs)
    assert checked_slim >= len(_WAVE_A_CARTRIDGE_DIRS)


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-07")
def test_wa07_tui_pax_field_rows_declare_choices_for_space_cycling(
    fake_pax_host: FakePaxHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WA-07: `TanukuraTuiSettingsSource.rows()` exposes `choices` on all 6 setting keys for Space cycling."""
    tui_src = resolve_repo_path("tanukura-tui") / "src"
    monkeypatch.syspath_prepend(str(tui_src))
    from tanukura_tui.pax import TanukuraTuiSettingsSource

    source = TanukuraTuiSettingsSource(fake_pax_host)
    rows = list(source.rows())
    row_by_key = {(r["key"] if isinstance(r, dict) else r.key): r for r in rows}
    expected_keys = ("look_style", "theme", "background_style", "wave_animation", "wave_count", "rain_intensity")
    assert set(row_by_key.keys()) >= set(expected_keys)

    for key in expected_keys:
        row = row_by_key[key]
        choices = tuple(row["choices"] if isinstance(row, dict) else (getattr(row, "choices", ()) or ()))
        assert len(choices) >= 2, f"Row {key!r} must declare >=2 choices for Space cycling, got {choices!r}"

    wave_anim_choices = tuple(
        row_by_key["wave_animation"]["choices"]
        if isinstance(row_by_key["wave_animation"], dict)
        else row_by_key["wave_animation"].choices
    )
    assert set(wave_anim_choices) >= {"true", "false"}

    wave_cnt_choices = tuple(
        row_by_key["wave_count"]["choices"]
        if isinstance(row_by_key["wave_count"], dict)
        else row_by_key["wave_count"].choices
    )
    assert set(wave_cnt_choices) >= {"0", "1", "2", "3", "4"}


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-07")
def test_wa07_tui_pax_settings_source_persists_apply_and_reset(
    fake_pax_host: FakePaxHost,
    fake_settings_store: FakeSettingsStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WA-07: `TanukuraTuiSettingsSource.apply()` and `.reset()` persist settings changes via host/store."""
    tui_src = resolve_repo_path("tanukura-tui") / "src"
    monkeypatch.syspath_prepend(str(tui_src))
    from tanukura_tui.pax import TanukuraTuiSettingsSource

    source = TanukuraTuiSettingsSource(fake_pax_host)
    rows = {r["key"] if isinstance(r, dict) else r.key: r for r in source.rows()}

    source.apply(rows["theme"], "kinpaku-gold")
    source.apply(rows["look_style"], "urushi")
    assert source.current(rows["theme"]) == "kinpaku-gold"
    assert source.current(rows["look_style"]) == "urushi"

    persisted_plugins = fake_settings_store.plugins()
    assert persisted_plugins or fake_pax_host._settings
    fresh_source = TanukuraTuiSettingsSource(fake_pax_host)
    assert fresh_source.current(rows["theme"]) == "kinpaku-gold"

    source.reset(rows["theme"])
    assert source.current(rows["theme"]) == "urushi-vermilion"


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-07")
def test_wa07_apply_theme_to_pax_propagates_across_sys_modules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WA-07: `apply_theme_to_pax()` updates already-imported `pydantic_ai_pax.*` bindings in `sys.modules`."""
    tui_src = resolve_repo_path("tanukura-tui") / "src"
    monkeypatch.syspath_prepend(str(tui_src))
    from tanukura_tui.pax import apply_theme_to_pax

    old_accent = "bold #111111"
    old_error = "#222222"
    old_lithium = "#333333"
    old_sugar = "#444444"

    pax_pkg = types.ModuleType("pydantic_ai_pax")
    ui_pkg = types.ModuleType("pydantic_ai_pax.ui")
    rend_pkg = types.ModuleType("pydantic_ai_pax.ui.rendering")
    theme_mod = types.ModuleType("pydantic_ai_pax.ui.rendering.theme")
    theme_mod.ACCENT = old_accent  # type: ignore[attr-defined]
    theme_mod.ERROR = old_error  # type: ignore[attr-defined]
    theme_mod.LITHIUM = old_lithium  # type: ignore[attr-defined]
    theme_mod.SUGAR = old_sugar  # type: ignore[attr-defined]
    theme_mod._SLOTS = {}  # type: ignore[attr-defined]
    theme_mod._BASIC = {}  # type: ignore[attr-defined]

    widgets_mod = types.ModuleType("pydantic_ai_pax.ui.widgets")
    widgets_mod.ACCENT = old_accent  # type: ignore[attr-defined]
    widgets_mod.LITHIUM = old_lithium  # type: ignore[attr-defined]

    for name, mod in (
        ("pydantic_ai_pax", pax_pkg),
        ("pydantic_ai_pax.ui", ui_pkg),
        ("pydantic_ai_pax.ui.rendering", rend_pkg),
        ("pydantic_ai_pax.ui.rendering.theme", theme_mod),
        ("pydantic_ai_pax.ui.widgets", widgets_mod),
    ):
        monkeypatch.setitem(sys.modules, name, mod)

    spec = apply_theme_to_pax("aizome-indigo")
    assert theme_mod.LITHIUM == spec.shades["LITHIUM"].colour
    assert widgets_mod.LITHIUM == spec.shades["LITHIUM"].colour
    assert widgets_mod.ACCENT == spec.roles["ACCENT"]


@pytest.mark.e2e_tier1
@pytest.mark.wave_a
@pytest.mark.feature("WA-07")
def test_wa07_tanukura_tui_plugin_loads_and_cycles_in_real_pax_env(isolated_env: IsolatedBentoEnv) -> None:
    """WA-07: Real `pydantic_ai_pax` runtime loads `TanukuraTuiPlugin`, validates `FieldRow.choices`, & syncs theme."""
    tui_src = resolve_repo_path("tanukura-tui") / "src"
    pax_sp = pax_env_pythonpath()
    assert pax_sp is not None

    script = """
import json
import pydantic_ai_pax.ui.rendering.theme as pax_theme
from pydantic_ai_pax.plugins.menus import FieldRow
from tanukura_tui.pax import TanukuraTuiSettingsSource, apply_theme_to_pax, create_pax_plugin_class

plugin_cls = create_pax_plugin_class()
source = TanukuraTuiSettingsSource()
rows = source.rows()
all_field_rows = all(isinstance(r, FieldRow) for r in rows)
all_have_choices = all(len(r.choices) >= 2 for r in rows)
spec = apply_theme_to_pax("matcha-moss")
print(json.dumps({
    "plugin_cls": plugin_cls.__name__,
    "all_field_rows": all_field_rows,
    "all_have_choices": all_have_choices,
    "lithium_matches": pax_theme.LITHIUM == spec.shades["LITHIUM"].colour,
}))
"""
    proc = _run_code_puppy_python(script, env=isolated_env.env, extra_pythonpath=[tui_src])
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["all_field_rows"] is True
    assert data["all_have_choices"] is True
    assert data["lithium_matches"] is True
