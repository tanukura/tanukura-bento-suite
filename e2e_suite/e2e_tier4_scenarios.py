"""Tier 4 End-to-End Real-World Application Scenarios (S01..S12) for the Tanukura Bento Ecosystem.

Covers all 22 features (`WA-01`..`WD-04`) across Waves A-D via opaque-box CLI,
HTTP, `tanukura-wire/v1` IPC, SQLite `STRICT` stores, Pax doubles, and gated
capability fallbacks.

CRITICAL PYTEST RULE:
Top-level imports MUST remain limited to Python stdlib, `pytest`, and
`e2e_suite.e2e_harness`. Target-repo and Wave A-D modules are imported lazily
inside test bodies so `--collect-only` works cleanly regardless of concurrent
milestone state while unimplemented or broken features fail loudly at runtime.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import time
import tomllib
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from e2e_suite.e2e_harness import (
    ALL_12_REPOS,
    TOOLS_ROOT,
    ExternalCapabilities,
    FakePaxHost,
    FakeSettingsStore,
    IsolatedBentoEnv,
    assert_host_pinned,
    assert_loopback_cors,
    audit_all_git_boundaries,
    code_puppy_1_0_python,
    find_free_port,
    headless_qt_env,
    http_request,
    is_legacy_plugin_dir,
    make_bento_meta,
    make_test_client,
    mock_lean_verifier,
    mock_llm_provider,
    mock_smolvm_sandbox,
    parse_framed_messages,
    pax_env_pythonpath,
    repo_python_executable,
    resolve_repo_path,
    resolve_tool_path,
    run_async,
    run_cli,
)

pytestmark = pytest.mark.e2e_tier4


# ---------------------------------------------------------------------------
# Local E2E Scenario Helpers (stdlib + harness only)
# ---------------------------------------------------------------------------
@contextlib.contextmanager
def _temp_sys_path(*paths: Path) -> Iterator[None]:
    """Temporarily prepend `paths` to `sys.path` and restore on exit."""
    added: list[str] = []
    for p in reversed(paths):
        s = str(p)
        if s not in sys.path:
            sys.path.insert(0, s)
            added.append(s)
    try:
        yield
    finally:
        for s in added:
            with contextlib.suppress(ValueError):
                sys.path.remove(s)


def _terminate_process_tree(proc: subprocess.Popen[Any]) -> None:
    """Forcefully terminate a spawned subprocess tree and close pipes."""
    try:
        if proc.poll() is None:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    timeout=5.0,
                    check=False,
                )
            else:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
            with contextlib.suppress(Exception):
                proc.wait(timeout=2.0)
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(Exception):
                    stream.close()


def _wait_for_http_ok(
    base_url: str,
    path: str = "/api/health",
    *,
    token: str | None = None,
    include_auth: bool = False,
    timeout: float = 12.0,
    proc: subprocess.Popen[Any] | None = None,
) -> dict[str, Any]:
    """Poll a loopback HTTP endpoint until HTTP 200 or fail loudly."""
    deadline = time.monotonic() + timeout
    last_err: str = "no response"
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            out = proc.stdout.read() if proc.stdout else ""
            err = proc.stderr.read() if proc.stderr else ""
            raise AssertionError(
                f"Subprocess exited prematurely with code {proc.returncode} while waiting for {base_url}{path}\n"
                f"stdout: {out}\nstderr: {err}"
            )
        try:
            resp = http_request(
                base_url,
                "GET",
                path,
                token=token,
                include_auth=include_auth,
                timeout=1.5,
            )
            if resp.status_code == 200:
                return dict(resp.json())
            last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
        time.sleep(0.15)
    raise AssertionError(f"Timed out waiting for {base_url}{path}: {last_err}")


def _spawn_loopback_uvicorn(
    *,
    python_exe: Path,
    app_factory: str,
    port: int,
    env: Mapping[str, str],
    cwd: Path,
    extra_sys_paths: Sequence[Path] = (),
    factory_kwargs: Mapping[str, Any] | None = None,
) -> subprocess.Popen[str]:
    """Spawn an isolated uvicorn server bound to `127.0.0.1:<port>` for cross-venv FastAPI tests."""
    mod_name, _, fn_name = app_factory.partition(":")
    kwargs_json = json.dumps({"host": "127.0.0.1", "port": port, **(factory_kwargs or {})})
    paths_json = json.dumps([str(p) for p in extra_sys_paths])
    boot_code = (
        "import importlib, json, sys, uvicorn\n"
        f"for p in json.loads({paths_json!r}):\n"
        "    if p not in sys.path: sys.path.insert(0, p)\n"
        f"mod = importlib.import_module({mod_name!r})\n"
        f"fn = getattr(mod, {fn_name!r})\n"
        f"app = fn(**json.loads({kwargs_json!r}))\n"
        f"uvicorn.run(app, host='127.0.0.1', port={port}, log_level='warning')\n"
    )
    run_env = dict(env)
    run_env["PYTHONUTF8"] = "1"
    run_env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.Popen(
        [str(python_exe), "-c", boot_code],
        cwd=str(cwd),
        env=run_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _find_pyqt5_python(external_caps: ExternalCapabilities) -> Path:
    """Locate a Python interpreter capable of importing `PyQt5`."""
    candidates: list[Path] = []
    if external_caps.has_pyqt5:
        candidates.append(Path(sys.executable))
    sockets_py = repo_python_executable("tanukura-sockets")
    if sockets_py not in candidates:
        candidates.append(sockets_py)
    sys_py = shutil.which("python")
    if sys_py:
        sys_py_path = Path(sys_py)
        if sys_py_path not in candidates:
            candidates.append(sys_py_path)

    for candidate in candidates:
        if not candidate.is_file():
            continue
        probe = subprocess.run(
            [str(candidate), "-c", "import PyQt5.QtWidgets; print('OK')"],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
        if probe.returncode == 0 and "OK" in probe.stdout:
            return candidate

    raise AssertionError(
        "No Python interpreter with PyQt5 installed was found for S11 TanukuraConsole verification "
        f"(checked {[str(c) for c in candidates]})"
    )


def _parse_yaml_with_any_python(yaml_path: Path) -> dict[str, Any]:
    """Parse a YAML file using `yaml` if installed or via a workspace venv carrying `PyYAML`."""
    try:
        import yaml  # type: ignore[import-not-found]

        loaded = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        assert isinstance(loaded, dict)
        return loaded
    except ImportError:
        py = repo_python_executable("model-mapper")
        res = subprocess.run(
            [
                str(py),
                "-c",
                "import json, pathlib, sys, yaml; "
                "print(json.dumps(yaml.safe_load(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))))",
                str(yaml_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10.0,
            check=False,
        )
        assert res.returncode == 0, f"Failed to parse YAML {yaml_path}: {res.stderr}"
        parsed = json.loads(res.stdout)
        assert isinstance(parsed, dict)
        return parsed


def _parse_json_output(raw_stdout: str) -> dict[str, Any]:
    """Parse JSON from CLI stdout, tolerating leading status lines if present."""
    stripped = raw_stdout.strip()
    assert stripped, "Expected JSON output on stdout, got empty string"
    try:
        obj = json.loads(stripped)
        assert isinstance(obj, dict)
        return obj
    except json.JSONDecodeError:
        brace_idx = stripped.find("{")
        assert brace_idx != -1, f"Could not locate JSON object in CLI output: {stripped[:400]}"
        obj = json.loads(stripped[brace_idx:])
        assert isinstance(obj, dict)
        return obj


def _assert_cli_domain_failure(
    res: Any,
    *,
    label: str,
    required_any_tokens: tuple[str, ...],
) -> str:
    """Fail loudly if a negative CLI check returns 0, empty output, or Click/Typer usage rc=2."""
    combined = f"{res.stdout}\n{res.stderr}".strip()
    assert res.returncode not in (0, 2), (
        f"{label} must fail with domain exit code (not 0 or CLI usage rc=2), "
        f"got rc={res.returncode}: {combined}"
    )
    assert combined != "", f"{label} produced empty output on domain failure"
    for usage_err in (
        "No such command",
        "Missing option",
        "Missing argument",
        "No such option",
        "invalid choice",
        "unexpected extra argument",
        "Got unexpected extra argument",
    ):
        assert usage_err not in combined, f"CLI usage/missing-command error masked {label}: {combined}"
    upper_combined = combined.upper()
    assert any(tok.upper() in upper_combined for tok in required_any_tokens), (
        f"Expected one of {required_any_tokens!r} in {label} output: {combined}"
    )
    return combined


def _extract_png_dimensions(png_bytes: bytes) -> tuple[int, int]:
    """Validate PNG signature and extract `(width, height)` from the `IHDR` chunk."""
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n"), "Output bytes lack PNG magic signature"
    assert len(png_bytes) >= 24, f"PNG too short: {len(png_bytes)} bytes"
    chunk_type = png_bytes[12:16]
    assert chunk_type == b"IHDR", f"Expected IHDR chunk, got {chunk_type!r}"
    width, height = struct.unpack(">II", png_bytes[16:24])
    assert width > 0 and height > 0, f"Invalid PNG dimensions: {width}x{height}"
    return width, height


def _find_flagship_worker_cmd(repo_name: str, cartridge_doc: Mapping[str, Any]) -> list[str]:
    """Resolve the Python command to start a flagship `tanukura-wire/v1` worker."""
    py = repo_python_executable(repo_name)
    runtime_cfg = cartridge_doc.get("runtime", {})
    entrypoint = runtime_cfg.get("entrypoint") if isinstance(runtime_cfg, Mapping) else None
    if isinstance(entrypoint, list) and entrypoint:
        pkg = repo_name.replace("-", "_")
        if entrypoint[0] in (repo_name, pkg):
            return [str(py), "-m", pkg, *[str(x) for x in entrypoint[1:]]]
        if entrypoint[0] in ("python", "python3"):
            return [str(py), *[str(x) for x in entrypoint[1:]]]
    pkg = repo_name.replace("-", "_")
    return [str(py), "-m", pkg, "serve-worker"]


# ---------------------------------------------------------------------------
# S01 — End-to-End `code_puppy` 1.0 Install & `/狸` Workflow
# ---------------------------------------------------------------------------
@pytest.mark.e2e_tier4
@pytest.mark.wave_a
@pytest.mark.feature("WA-01")
@pytest.mark.feature("WA-02")
@pytest.mark.feature("WA-04")
@pytest.mark.feature("WA-05")
@pytest.mark.feature("WA-06")
@pytest.mark.feature("WA-07")
def test_s01_code_puppy_1_0_install_and_tanuki_workflow(
    isolated_env: IsolatedBentoEnv,
    fake_pax_host: FakePaxHost,
    fake_settings_store: FakeSettingsStore,
) -> None:
    """S01: Clean `bento install` on Code Puppy 1.0, `/狸` completion, loadout reload & theme propagation."""
    from tanukura_tui.pax import TanukuraTuiSettingsSource

    from tanukura_bento.code_puppy.catalog import CARTRIDGES, get_puppy_home, load_config
    from tanukura_bento.code_puppy.completer import TanukuraCompleter
    from tanukura_bento.manifest import get_bento_home
    from tanukura_bento.runtime import installation_metadata_path, venv_site_packages_dirs

    # 1. Entry-point deduplication (WA-04) & dependency pins (WA-07)
    suite_pyproject = tomllib.loads(
        (resolve_repo_path("tanukura-bento-suite") / "pyproject.toml").read_text(encoding="utf-8")
    )
    suite_eps = suite_pyproject.get("project", {}).get("entry-points", {})
    assert "code_puppy.plugins" in suite_eps, "tanukura-bento-suite must own code_puppy.plugins entry point"

    suite_deps = " ".join(suite_pyproject.get("project", {}).get("dependencies", []))
    assert re.search(r"pydantic\s*>=\s*2\.(?:1\d|[2-9]\d)", suite_deps), (
        f"Expected pydantic>=2.10 pin in tanukura-bento-suite/pyproject.toml, got {suite_deps!r}"
    )

    def _collect_all_deps(pp: dict[str, Any]) -> list[str]:
        proj = pp.get("project", {})
        deps = list(proj.get("dependencies", []))
        for group_deps in proj.get("optional-dependencies", {}).values():
            deps.extend(group_deps)
        return [str(d).strip() for d in deps]

    def _assert_pins(pkg_label: str, deps_list: list[str]) -> int:
        slim_count = 0
        for dep in deps_list:
            if re.match(r"^pydantic(?:\[[^\]]+\])?\s*>=", dep, re.IGNORECASE):
                assert re.match(
                    r"^pydantic(?:\[[^\]]+\])?\s*>=\s*(?:2\.(?:1\d|[2-9]\d)|[3-9]\.)",
                    dep,
                    re.IGNORECASE,
                ), f"{pkg_label} has weak pydantic pin {dep!r} (expected >=2.10)"
            elif re.match(r"^pydantic-ai-slim(?:\[[^\]]+\])?\s*>=", dep, re.IGNORECASE):
                assert re.match(
                    r"^pydantic-ai-slim(?:\[[^\]]+\])?\s*>=\s*(?:2\.(?:69|[7-9]\d|\d{3,})|[3-9]\.)",
                    dep,
                    re.IGNORECASE,
                ), f"{pkg_label} has weak pydantic-ai-slim pin {dep!r} (expected >=2.69.0)"
                slim_count += 1
        return slim_count

    slim_pins_checked = _assert_pins("tanukura-bento-suite", _collect_all_deps(suite_pyproject))
    tui_pp = tomllib.loads((resolve_repo_path("tanukura-tui") / "pyproject.toml").read_text(encoding="utf-8"))
    slim_pins_checked += _assert_pins("tanukura-tui", _collect_all_deps(tui_pp))

    for tool_name in (
        "tanukura-hub",
        "chroma-canon",
        "cipher-crest",
        "folio-forge",
        "layout-lens",
        "mesh-marshal",
        "schema-smith",
        "sonic-synthesis",
        "vm-vanguard",
    ):
        tool_pp = tomllib.loads((resolve_tool_path(tool_name) / "pyproject.toml").read_text(encoding="utf-8"))
        tool_eps = tool_pp.get("project", {}).get("entry-points", {})
        assert "code_puppy.plugins" not in tool_eps, (
            f"Competing code_puppy.plugins entry point must be removed from {tool_name}/pyproject.toml"
        )
        slim_pins_checked += _assert_pins(tool_name, _collect_all_deps(tool_pp))

    assert slim_pins_checked >= 8, (
        f"Expected pydantic-ai-slim>=2.69.0 declarations across tool manifests, checked {slim_pins_checked}"
    )

    # 2. Clean install into isolated Code Puppy 1.0 home (WA-02, WA-06)
    legacy_dir = isolated_env.puppy_home / "plugins" / "tanukura"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / "register_callbacks.py").write_text("# stale 0.0.x bridge\n", encoding="utf-8")
    mcp_json_path = isolated_env.puppy_home / "mcp.json"
    mcp_json_path.write_text(json.dumps({"servers": {}}), encoding="utf-8")

    install_res = run_cli(["bento", "install", "code-puppy", "--json"], env=isolated_env.env)
    assert install_res.returncode == 0, f"bento install failed:\n{install_res.stdout}\n{install_res.stderr}"

    assert get_bento_home().resolve() == isolated_env.bento_home.resolve()
    assert get_puppy_home().resolve() == isolated_env.puppy_home.resolve()
    assert installation_metadata_path().is_file()
    assert (legacy_dir / "__init__.py").is_file()
    assert is_legacy_plugin_dir(legacy_dir) is False, "Code Puppy 1.0 install must not retain register_callbacks.py"

    mcp_data = json.loads(mcp_json_path.read_text(encoding="utf-8"))
    assert "tanukura-bento" not in mcp_data.get("servers", {}), (
        "Code Puppy 1.0 must not register duplicate MCPStore entry alongside native plugin"
    )
    assert venv_site_packages_dirs(TOOLS_ROOT / ".venv"), "Expected cross-platform venv_site_packages_dirs discovery"

    # 3. Real Code Puppy 1.0 discovery check (WA-01, WA-02)
    cp_py = code_puppy_1_0_python()
    assert cp_py is not None, "Expected code-puppy==1.0.0 uv tool interpreter on host"
    probe_code = (
        "import importlib.util, pathlib, sys\n"
        "from code_puppy.distribution import is_legacy_plugin\n"
        "from pydantic_ai_pax.plugins import Plugin\n"
        f"pdir = pathlib.Path({str(legacy_dir)!r})\n"
        "assert is_legacy_plugin(pdir) is False, 'Code Puppy 1.0 detected plugin as legacy'\n"
        "spec = importlib.util.spec_from_file_location('tanukura_installed_plugin', pdir / '__init__.py')\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "plugin_cls = getattr(mod, 'TanukuraBentoPlugin', None)\n"
        "assert plugin_cls is not None and issubclass(plugin_cls, Plugin)\n"
        "print('PAX_DISCOVERY_OK')\n"
    )
    cp_probe = subprocess.run(
        [str(cp_py), "-c", probe_code],
        env=isolated_env.env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20.0,
        check=False,
    )
    assert cp_probe.returncode == 0 and "PAX_DISCOVERY_OK" in cp_probe.stdout, (
        f"Code Puppy 1.0 native plugin discovery failed:\n{cp_probe.stdout}\n{cp_probe.stderr}"
    )

    # 4. In-process TanukuraBentoPlugin commands, `/狸` completion & live reload (WA-01, WA-05)
    pax_sp = pax_env_pythonpath()
    assert pax_sp is not None, "Expected pydantic-ai-pax site-packages directory"
    with _temp_sys_path(pax_sp):
        import pydantic_ai_pax.ui.rendering.theme as pax_theme
        from pydantic_ai_pax.plugins import Plugin
        from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin

        assert issubclass(TanukuraBentoPlugin, Plugin)
        plugin = TanukuraBentoPlugin(fake_pax_host)
        if hasattr(plugin, "prepare"):
            prep = plugin.prepare()
            if hasattr(prep, "__await__"):
                run_async(prep)

        cmds = fake_pax_host.validate_commands(plugin)
        cmd_names = {c.name for c in cmds}
        assert {"tanukura", "t", "狸"}.issubset(cmd_names), f"Missing slash triggers in {cmd_names}"

        tanuki_top = fake_pax_host.complete_command(plugin, "/狸 ")
        for expected_sub in ("status", "preset", "enable", "disable"):
            assert any(expected_sub in item for item in tanuki_top), (
                f"Missing {expected_sub!r} completion in {tanuki_top}"
            )
        assert any("preset" in item for item in fake_pax_host.complete_command(plugin, "/狸 pre"))

        completer = TanukuraCompleter()

        class _Doc:
            def __init__(self, text: str) -> None:
                self.text_before_cursor = text

        enable_completions = [c.text for c in completer.get_completions(_Doc("/狸 enable "), object())]
        assert any("cipher-crest" in c for c in enable_completions), f"Missing cipher-crest in {enable_completions}"

        run_async(fake_pax_host.run_command(plugin, "/狸 status"))
        run_async(fake_pax_host.run_command(plugin, "/t preset minimal"))
        run_async(fake_pax_host.run_command(plugin, "/tanukura enable cipher-crest"))

        cfg = load_config(isolated_env.puppy_home)
        assert cfg["enabled_cartridges"]["cipher-crest"] is True
        assert cfg["enabled_cartridges"]["sonic-synthesis"] is False
        assert "tanukura" in fake_pax_host.plugins.reloaded_names, (
            "Expected await self.host.plugins.reload('tanukura') on loadout change"
        )

        caps = list(plugin.get_capabilities())
        assert caps, "TanukuraBentoPlugin.get_capabilities() must expose toolsets and hooks"
        tool_metas: list[dict[str, Any]] = []
        for cap in caps:
            tools_map = getattr(cap, "tools", None)
            if isinstance(tools_map, Mapping):
                for tool_obj in tools_map.values():
                    meta = getattr(tool_obj, "metadata", None)
                    if isinstance(meta, dict):
                        tool_metas.append(meta)
        assert any(m.get("code_mode_native") is True for m in tool_metas), (
            "Expected code_mode_native=True on vision/native cartridge tools"
        )

        # 5. Cartridge `_custom_command` non-prompt invariant & SettingsMenu + Theme propagation (WA-06, WA-07)
        run_async(fake_pax_host.run_command(plugin, "/t schema help"))
        assert fake_pax_host.submitted_prompts == [], "Slash commands must never fall through as LLM prompts"

        # Verify cartridge `_custom_command` handlers emit info and return True (not str) across all 8 cartridges
        tools_src_paths = [resolve_tool_path(c.id) / "src" for c in CARTRIDGES]
        with _temp_sys_path(*tools_src_paths):
            import importlib
            import types

            captured_cbs: dict[str, Any] = {}
            fake_cp_pkg = types.ModuleType("code_puppy")
            fake_cb_mod = types.ModuleType("code_puppy.callbacks")
            fake_msg_mod = types.ModuleType("code_puppy.messaging")
            emitted_msgs: list[str] = []

            def _reg_cb(event: str, fn: Any) -> None:
                captured_cbs[event] = fn

            def _emit_info(msg: Any) -> None:
                emitted_msgs.append(str(msg))

            fake_cb_mod.register_callback = _reg_cb  # type: ignore[attr-defined]
            fake_msg_mod.emit_info = _emit_info  # type: ignore[attr-defined]
            fake_cp_pkg.callbacks = fake_cb_mod  # type: ignore[attr-defined]
            fake_cp_pkg.messaging = fake_msg_mod  # type: ignore[attr-defined]

            saved_cp_mods = {
                name: sys.modules.get(name)
                for name in ("code_puppy", "code_puppy.callbacks", "code_puppy.messaging")
            }
            sys.modules["code_puppy"] = fake_cp_pkg
            sys.modules["code_puppy.callbacks"] = fake_cb_mod
            sys.modules["code_puppy.messaging"] = fake_msg_mod
            try:
                for spec in CARTRIDGES:
                    captured_cbs.clear()
                    emitted_msgs.clear()
                    c_mod = importlib.import_module(spec.module)
                    reg_fn = getattr(c_mod, "register_legacy_callbacks", None)
                    assert callable(reg_fn), f"Missing register_legacy_callbacks on {spec.module}"
                    assert reg_fn() is True
                    cmd_cb = captured_cbs.get("custom_command")
                    assert callable(cmd_cb), f"Missing custom_command callback on {spec.module}"
                    cmd_name = spec.slash_commands[0]
                    ret = cmd_cb(f"/{cmd_name}", cmd_name)
                    assert ret is True, (
                        f"Cartridge {spec.id} _custom_command must return True (not {type(ret).__name__}: {ret!r})"
                    )
                    assert emitted_msgs, f"Cartridge {spec.id} _custom_command must emit via messaging.emit_info"
            finally:
                for name, prev in saved_cp_mods.items():
                    if prev is None:
                        sys.modules.pop(name, None)
                    else:
                        sys.modules[name] = prev

        menu = plugin.settings_menu()
        assert menu is not None, "TanukuraBentoPlugin.settings_menu() must return a SettingsMenu"
        space_ok = fake_pax_host.check_settings_menu_space_cycling(menu)
        expected_rows = {
            "look_style",
            "theme",
            "background_style",
            "wave_animation",
            "wave_count",
            "rain_intensity",
        }
        assert expected_rows.issubset(space_ok.keys()), f"Missing SettingsMenu rows: {expected_rows - set(space_ok)}"
        assert all(space_ok[k] for k in expected_rows), (
            f"All TanukuraTuiSettingsSource rows must support Space cycling: {space_ok}"
        )

        assert isinstance(menu.source, TanukuraTuiSettingsSource) or hasattr(menu.source, "apply")
        theme_row = next(r for r in menu.source.rows() if (r["key"] if isinstance(r, dict) else r.key) == "theme")
        before_accent = getattr(pax_theme, "ACCENT", None)
        menu.source.apply(theme_row, "aizome-indigo")
        after_accent = getattr(pax_theme, "ACCENT", None)
        assert after_accent != before_accent, (
            f"Expected menu.source.apply(theme_row, 'aizome-indigo') to propagate theme to pax_theme "
            f"(before ACCENT={before_accent!r}, after ACCENT={after_accent!r})"
        )
        assert "aizome" in str(menu.source.current(theme_row)).lower()
        assert fake_settings_store.plugins() or load_config(isolated_env.puppy_home).get("appearance")


# ---------------------------------------------------------------------------
# S02 — `bentod` Lifecycle, Crash Recovery & Strangler Proxy
# ---------------------------------------------------------------------------
@pytest.mark.e2e_tier4
@pytest.mark.wave_b
@pytest.mark.wave_c
@pytest.mark.wave_d
@pytest.mark.feature("WB-01")
@pytest.mark.feature("WB-02")
@pytest.mark.feature("WC-02")
@pytest.mark.feature("WD-04")
def test_s02_bentod_lifecycle_crash_recovery_and_strangler_proxy(
    isolated_env: IsolatedBentoEnv,
    free_port: int,
    wire_client: Any,
) -> None:
    """S02: `bento up`, `bentod.lock` fencing, 6 SQLite STRICT DBs, `/c/*` proxy, `bento recover`."""
    from tanukura_bento.spec import CartridgeManifest

    from tanukura_bento.storage.atomic import atomic_write_text

    bento_py = repo_python_executable("tanukura-bento-suite")
    bento_suite_dir = resolve_repo_path("tanukura-bento-suite")

    # Validate signed flagship cartridge.yaml before booting
    pr_dir = resolve_repo_path("pr-proctor")
    assert (pr_dir / "cartridge.yaml").is_file(), "pr-proctor/cartridge.yaml missing"
    assert (pr_dir / "cartridge.sig").is_file(), "pr-proctor/cartridge.sig missing"
    assert (pr_dir / "sbom.cdx.json").is_file(), "pr-proctor/sbom.cdx.json missing"
    pr_doc = _parse_yaml_with_any_python(pr_dir / "cartridge.yaml")
    CartridgeManifest.model_validate(pr_doc)

    # 1. Start bentod via `bento up`
    proc1 = subprocess.Popen(
        [str(bento_py), "-m", "tanukura_bento.cli", "up", "--host", "127.0.0.1", "--port", str(free_port)],
        cwd=str(bento_suite_dir),
        env=isolated_env.env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    proc2: subprocess.Popen[str] | None = None
    try:
        base_url_1 = f"http://127.0.0.1:{free_port}"
        health1 = _wait_for_http_ok(base_url_1, "/api/health", proc=proc1, timeout=12.0)
        assert health1.get("status") == "ok"

        lock_path = isolated_env.bento_home / "state" / "bentod.lock"
        endpoint_path = isolated_env.bento_home / "state" / "gateway.endpoint"
        assert lock_path.is_file(), "DUR-01 bentod.lock missing"
        assert endpoint_path.is_file(), "state/gateway.endpoint missing"
        assert f"127.0.0.1:{free_port}" in endpoint_path.read_text(encoding="utf-8")

        # Secondary `bento up` must respect active `bentod.lock` instead of binding a second daemon
        second_port = find_free_port()
        dup_res = run_cli(
            ["bento", "up", "--host", "127.0.0.1", "--port", str(second_port)],
            env=isolated_env.env,
            timeout=10.0,
        )
        assert f"127.0.0.1:{free_port}" in endpoint_path.read_text(encoding="utf-8"), (
            f"Secondary bento up overwrote active gateway.endpoint (dup stdout={dup_res.stdout!r})"
        )

        # 2. Verify SQLite STRICT stores & immutability triggers
        hub_db = isolated_env.bento_home / "control" / "hub.db"
        receipts_db = isolated_env.bento_home / "receipts" / "receipts.db"
        runtime_db = isolated_env.bento_home / "state" / "runtime_registry.db"
        telemetry_db = isolated_env.bento_home / "telemetry" / "telemetry.db"
        for db_file in (hub_db, receipts_db, runtime_db, telemetry_db):
            assert db_file.is_file(), f"Missing bentod SQLite store: {db_file}"
            ro_conn = sqlite3.connect(f"file:{db_file.as_posix()}?mode=ro", uri=True, timeout=5.0)
            try:
                jm = ro_conn.execute("PRAGMA journal_mode").fetchone()[0]
                qc = ro_conn.execute("PRAGMA quick_check").fetchone()[0]
                assert str(jm).lower() == "wal", f"{db_file.name} journal_mode={jm!r}"
                assert str(qc).lower() == "ok", f"{db_file.name} quick_check={qc!r}"
            finally:
                ro_conn.close()

        # Verify receipts.db blocks DELETE/UPDATE via BEFORE trigger
        rw_rcpt = sqlite3.connect(str(receipts_db), timeout=5.0)
        try:
            tables = [
                r[0]
                for r in rw_rcpt.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            ]
            assert tables, "receipts.db has no tables"
            target_tbl = "receipts" if "receipts" in tables else tables[0]
            triggers = rw_rcpt.execute(
                "SELECT name, COALESCE(sql, '') FROM sqlite_master WHERE type='trigger' AND tbl_name=?",
                (target_tbl,),
            ).fetchall()
            trigger_sql = "\n".join(str(sql).upper() for _, sql in triggers)
            assert "BEFORE DELETE" in trigger_sql, (
                f"Expected BEFORE DELETE trigger on {target_tbl}, found triggers={triggers!r}"
            )
            assert "BEFORE UPDATE" in trigger_sql, (
                f"Expected BEFORE UPDATE trigger on {target_tbl}, found triggers={triggers!r}"
            )
            row_count = int(rw_rcpt.execute(f"SELECT COUNT(*) FROM {target_tbl}").fetchone()[0])
            assert row_count > 0, (
                f"Expected >=1 row in {target_tbl} after bentod boot so BEFORE DELETE trigger is exercised"
            )
            with pytest.raises(sqlite3.DatabaseError):
                rw_rcpt.execute(f"DELETE FROM {target_tbl}")
                rw_rcpt.commit()
        finally:
            rw_rcpt.close()

        hub_conn = sqlite3.connect(f"file:{hub_db.as_posix()}?mode=ro", uri=True, timeout=5.0)
        try:
            epoch_row = hub_conn.execute(
                "SELECT value FROM metadata WHERE key='boot_epoch'"
            ).fetchone()
            assert epoch_row is not None, "Expected boot_epoch in control/hub.db"
            boot_epoch_1 = int(epoch_row[0])
        finally:
            hub_conn.close()

        # 3. `tanukura-wire/v1` 3-step handshake against flagship worker
        worker_cmd = _find_flagship_worker_cmd("pr-proctor", pr_doc)
        client = wire_client.spawn(worker_cmd, env=isolated_env.env, cwd=pr_dir)
        init_res = client.handshake(cartridge_id="pr-proctor")
        assert init_res["selected_wire_version"] == "1.0"
        assert "tanukura.sandbox.v1" in init_res.get("provided_capabilities", [])
        pong = client.ping()
        assert pong["result"]["status"] in ("HEALTHY", "BUSY")

        # 4. Strangler Reverse Proxy `/c/<cartridge-id>/*` (WB-01, WC-02)
        unauth = http_request(base_url_1, "GET", "/c/pr-proctor/api/health", include_auth=False)
        assert unauth.status_code in (401, 403), f"Expected 401/403 without token, got {unauth.status_code}"
        rebound = http_request(
            base_url_1,
            "GET",
            "/c/pr-proctor/api/health",
            token=isolated_env.token,
            host_header="evil.example",
        )
        assert rebound.status_code == 403, f"Expected 403 on untrusted Host, got {rebound.status_code}"

        proxied = http_request(base_url_1, "GET", "/c/pr-proctor/api/health", token=isolated_env.token)
        assert proxied.status_code == 200, f"Strangler proxy /c/pr-proctor/api/health failed: {proxied.text}"
        assert proxied.json().get("app") == "pr-proctor"

        # 5. Force-kill crash + plant debris + `bento recover` (WB-02, WC-02)
        _terminate_process_tree(proc1)

        stale_tmp = isolated_env.bento_home / "state" / "stale.tmp"
        atomic_write_text(stale_tmp, "partial-crash-state")
        stale_sock = isolated_env.bento_home / "state" / "workers" / "stale.sock"
        stale_sock.parent.mkdir(parents=True, exist_ok=True)
        stale_sock.write_text("stale", encoding="utf-8")

        rt_conn = sqlite3.connect(str(runtime_db), timeout=5.0)
        try:
            rt_conn.execute(
                "INSERT INTO workers (cartridge_id, pid, create_time_ns, transport_uri, status) "
                "VALUES (?, ?, ?, ?, ?)",
                ("dead-worker", 99999999, 123456789, "stdio://dead", "RUNNING"),
            )
            rt_conn.commit()
        finally:
            rt_conn.close()

        rec_res = run_cli(["bento", "recover", "--json"], env=isolated_env.env)
        assert rec_res.returncode == 0, f"bento recover failed:\n{rec_res.stdout}\n{rec_res.stderr}"
        rec_json = _parse_json_output(rec_res.stdout)
        assert rec_json.get("recovered") is True or rec_json.get("ok") is True
        assert not stale_tmp.exists(), "bento recover must prune state/*.tmp"
        assert not stale_sock.exists(), "bento recover must prune stale worker sockets"

        # Restart bentod on fresh port and confirm boot_epoch incremented
        port2 = find_free_port()
        proc2 = subprocess.Popen(
            [str(bento_py), "-m", "tanukura_bento.cli", "up", "--host", "127.0.0.1", "--port", str(port2)],
            cwd=str(bento_suite_dir),
            env=isolated_env.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        health2 = _wait_for_http_ok(f"http://127.0.0.1:{port2}", "/api/health", proc=proc2, timeout=12.0)
        assert health2.get("status") == "ok"

        hub_conn2 = sqlite3.connect(f"file:{hub_db.as_posix()}?mode=ro", uri=True, timeout=5.0)
        try:
            epoch_row2 = hub_conn2.execute(
                "SELECT value FROM metadata WHERE key='boot_epoch'"
            ).fetchone()
            assert epoch_row2 is not None
            assert int(epoch_row2[0]) > boot_epoch_1
        finally:
            hub_conn2.close()
    finally:
        _terminate_process_tree(proc1)
        if proc2 is not None:
            _terminate_process_tree(proc2)


# ---------------------------------------------------------------------------
# S03 — Unauthenticated / Rebound / Cross-Origin Attack Blockade
# ---------------------------------------------------------------------------
@pytest.mark.e2e_tier4
@pytest.mark.wave_b
@pytest.mark.wave_c
@pytest.mark.feature("WB-01")
@pytest.mark.feature("WC-02")
def test_s03_unauthenticated_rebound_and_cors_attack_blockade(
    isolated_env: IsolatedBentoEnv,
) -> None:
    """S03: 5-vector auth, DNS-rebinding (`Host`), and CORS attack matrix across all 6 HTTP surfaces."""
    from tanukura_bento.bus import BentoEventBus
    from tanukura_bento.governance import BentoHubStore
    from tanukura_bento.hub_api import create_hub_app
    from tanukura_bento.mcp_server import create_standalone_mcp_http_app
    from tanukura_bento.registry import BentoRegistry

    pr_src = resolve_repo_path("pr-proctor") / "src"
    ss_src = resolve_repo_path("stream-steward") / "src"
    mm_src = resolve_repo_path("model-mapper") / "src"
    vm_src = resolve_repo_path("tanukura-tools") / "vm-vanguard" / "src"

    with _temp_sys_path(pr_src, ss_src):
        from pr_proctor.api import create_app as create_pr_proctor_app
        from pr_proctor.db import ProctorStore
        from stream_steward.api import create_app as create_stream_steward_app
        from stream_steward.db import StewardStore

        p_hub = find_free_port()
        p_mcp = find_free_port()
        p_pr = find_free_port()
        p_ss = find_free_port()
        p_mm = find_free_port()
        p_vm = find_free_port()

        reg = BentoRegistry(registry_path=isolated_env.bento_home / "registry.json")
        bus = BentoEventBus(db_path=isolated_env.bento_home / "events.db", registry=reg)

        hub_app = create_hub_app(
            store=BentoHubStore(db_path=isolated_env.bento_home / "s03_hub.db"),
            registry=reg,
            event_bus=bus,
            port=p_hub,
            register_bento=False,
        )
        mcp_app = create_standalone_mcp_http_app(puppy_home=isolated_env.puppy_home, port=p_mcp)
        pr_app = create_pr_proctor_app(
            store=ProctorStore(db_path=isolated_env.bento_home / "s03_pr.db"),
            start_worker=False,
            port=p_pr,
            register_bento=False,
        )
        ss_app = create_stream_steward_app(
            store=StewardStore(db_path=isolated_env.bento_home / "s03_ss.db"),
            port=p_ss,
            register_bento=False,
        )

        # Spawn model-mapper and vm-vanguard in their own venvs (need yaml / PIL)
        mm_proc = _spawn_loopback_uvicorn(
            python_exe=repo_python_executable("model-mapper"),
            app_factory="model_mapper.api.app:create_app",
            port=p_mm,
            env=isolated_env.env,
            cwd=resolve_repo_path("model-mapper"),
            extra_sys_paths=(mm_src,),
            factory_kwargs={"register_bento": False},
        )
        vm_proc = _spawn_loopback_uvicorn(
            python_exe=repo_python_executable("tanukura-tools"),
            app_factory="vm_vanguard.bento_bridge:create_vm_vanguard_app",
            port=p_vm,
            env=isolated_env.env,
            cwd=resolve_repo_path("tanukura-tools"),
            extra_sys_paths=(vm_src,),
            factory_kwargs={"register_bento": False},
        )
        try:
            mm_url = f"http://127.0.0.1:{p_mm}"
            vm_url = f"http://127.0.0.1:{p_vm}"
            _wait_for_http_ok(mm_url, "/api/health", proc=mm_proc, timeout=12.0)
            _wait_for_http_ok(vm_url, "/api/health", proc=vm_proc, timeout=12.0)

            with (
                make_test_client(hub_app, port=p_hub) as hub_client,
                make_test_client(mcp_app, port=p_mcp) as mcp_client,
                make_test_client(pr_app, port=p_pr) as pr_client,
                make_test_client(ss_app, port=p_ss) as ss_client,
            ):
                surfaces: list[tuple[str, Any, int, str, str, dict[str, Any], str]] = [
                    (
                        "bento-hub",
                        hub_client,
                        p_hub,
                        "POST",
                        "/api/hub/signals",
                        {
                            "id": "atk-1",
                            "title": "Blocked Attack Signal",
                            "category": "protocol_standard",
                            "summary": "Must never persist",
                            "domain_leverage": 3,
                            "market_blindspot": 3,
                        },
                        "/api/bento/manifest",
                    ),
                    (
                        "mcp-http",
                        mcp_client,
                        p_mcp,
                        "POST",
                        "/mcp",
                        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                        "/mcp",
                    ),
                    (
                        "pr-proctor",
                        pr_client,
                        p_pr,
                        "PUT",
                        "/api/settings",
                        {"poll_interval_seconds": 90},
                        "/api/bento/manifest",
                    ),
                    (
                        "stream-steward",
                        ss_client,
                        p_ss,
                        "PUT",
                        "/api/settings",
                        {"publish_bento_events": False},
                        "/api/bento/manifest",
                    ),
                    (
                        "model-mapper",
                        mm_url,
                        p_mm,
                        "POST",
                        "/api/logs/verbose",
                        {"verbose": True},
                        "/api/bento/manifest",
                    ),
                    (
                        "vm-vanguard",
                        vm_url,
                        p_vm,
                        "POST",
                        "/api/vms/memory/reclaim",
                        {"reason": "e2e", "only_auto_yieldable": True},
                        "/api/bento/manifest",
                    ),
                ]

                for name, target, port, method, mut_path, body, read_path in surfaces:
                    # 1. Missing token
                    r_no_tok = http_request(target, method, mut_path, include_auth=False, json=body)
                    assert r_no_tok.status_code == 403, f"[{name}] missing token returned {r_no_tok.status_code}"

                    # 2. Wrong token
                    r_bad_tok = http_request(target, method, mut_path, token="evil-forged-token", json=body)
                    assert r_bad_tok.status_code == 403, f"[{name}] wrong token returned {r_bad_tok.status_code}"

                    # 3. DNS Rebinding (`Host: evil.example` WITH valid token)
                    r_rebind = http_request(
                        target,
                        method,
                        mut_path,
                        token=isolated_env.token,
                        host_header="evil.example",
                        json=body,
                    )
                    assert r_rebind.status_code == 403, f"[{name}] DNS rebind Host returned {r_rebind.status_code}"
                    assert_host_pinned(
                        target,
                        read_path,
                        evil_host="evil.example",
                        trusted_host=f"127.0.0.1:{port}",
                        token=isolated_env.token,
                    )

                    # 4. Cross-Origin Drive-By CORS check + OPTIONS preflight
                    assert_loopback_cors(
                        target,
                        read_path,
                        allowed_origin=f"http://127.0.0.1:{port}",
                        disallowed_origin="https://evil.example",
                    )
                    r_opt = http_request(
                        target,
                        "OPTIONS",
                        read_path,
                        include_auth=False,
                        origin="https://evil.example",
                        headers={"Access-Control-Request-Method": method},
                    )
                    acao_opt = r_opt.headers.get("access-control-allow-origin")
                    assert acao_opt not in ("*", "https://evil.example"), (
                        f"[{name}] OPTIONS preflight leaked ACAO={acao_opt!r}"
                    )

                # 5. Non-mutation check + positive control
                sig_ids = [s["id"] for s in http_request(hub_client, "GET", "/api/hub/signals").json()]
                assert "atk-1" not in sig_ids, "Blocked attack mutated bento-hub state!"

                for name, target, _port, method, mut_path, body, _read in surfaces:
                    r_ok = http_request(target, method, mut_path, token=isolated_env.token, json=body)
                    assert r_ok.status_code == 200, f"[{name}] valid positive control failed: {r_ok.status_code} {r_ok.text}"
        finally:
            _terminate_process_tree(mm_proc)
            _terminate_process_tree(vm_proc)


# ---------------------------------------------------------------------------
# S04 — Untrusted Taint Elevation & Secret Brokering Chain
# ---------------------------------------------------------------------------
@pytest.mark.e2e_tier4
@pytest.mark.wave_b
@pytest.mark.wave_c
@pytest.mark.feature("WB-04")
@pytest.mark.feature("WC-01")
@pytest.mark.feature("WC-03")
@pytest.mark.feature("WC-04")
def test_s04_untrusted_taint_elevation_and_secret_brokering_chain(
    isolated_env: IsolatedBentoEnv,
    fake_pax_host: FakePaxHost,
    free_port: int,
) -> None:
    """S04: `key-keep` brokering, fail-closed CEL `PolicyPort`, `-32012` taint block in IPC & Hooks, PEP-5 TOCTOU."""
    from tanukura_bento.policy import PolicyEngine  # type: ignore[import-not-found]
    from tanukura_bento.receipts import ReceiptLedger  # type: ignore[import-not-found]
    from tanukura_bento.spec import ExecutionReceipt, PolicyDecision, TaintLevel

    kk_src = resolve_repo_path("key-keep") / "src"
    pax_sp = pax_env_pythonpath()
    assert pax_sp is not None, "Expected pydantic-ai-pax site-packages"

    secret_val = "ghp_e2e_secret_999"
    kk_env = dict(isolated_env.env)
    kk_env["KEY_KEEP_MASTER_KEY"] = "e2e-s04-master-key"

    with _temp_sys_path(kk_src, pax_sp):
        import importlib.util

        from key_keep.store import KeyringVault
        from pydantic_ai.capabilities import Hooks
        from pydantic_ai.exceptions import SkipToolExecution
        from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin

        has_crypto = importlib.util.find_spec("cryptography") is not None

        # 1. Store secret in isolated `code-puppy-v1` keyring via key-keep (`use_os_native=False`)
        vault = KeyringVault(
            service="code-puppy-v1",
            os_secrets_dir=isolated_env.bento_home / "kk_os",
            shared_vault_dir=isolated_env.bento_home / "kk_shared",
            use_os_native=False,
            allow_env=False,
            require_vetted_aead=has_crypto,
        )
        old_mk = os.environ.get("KEY_KEEP_MASTER_KEY")
        os.environ["KEY_KEEP_MASTER_KEY"] = kk_env["KEY_KEEP_MASTER_KEY"]
        try:
            res_set = vault.set("GITHUB_TOKEN", secret_val)
        finally:
            if old_mk is None:
                os.environ.pop("KEY_KEEP_MASTER_KEY", None)
            else:
                os.environ["KEY_KEEP_MASTER_KEY"] = old_mk
        assert res_set.ok, f"KeyringVault.set failed: {res_set.error}"

        chk_args = [
            "key-keep",
            "--service",
            "code-puppy-v1",
            "--no-native",
            "--no-env",
        ]
        if not has_crypto:
            chk_args.append("--allow-stdlib-aead")
        chk_args.extend(["check", "--keys", "GITHUB_TOKEN"])
        chk_res = run_cli(
            chk_args,
            env=kk_env,
        )
        assert chk_res.returncode == 0
        assert secret_val not in chk_res.stdout and secret_val not in chk_res.stderr

        # 2. Fail-closed PEP-3 when policy bundle is missing/expired (-32011)
        ledger = ReceiptLedger(isolated_env.bento_home / "receipts")
        engine_no_bundle = PolicyEngine(bundle_path=isolated_env.bento_home / "missing.celbundle.jws", ledger=ledger)
        fail_closed = engine_no_bundle.broker_secret(
            key_name="GITHUB_TOKEN",
            vault=vault,
            taint_level=TaintLevel.TRUSTED_USER,
            cartridge_id="pr-proctor",
        )
        assert fail_closed.decision == "DENY"
        assert fail_closed.error_code == "BENTO_ERR_POLICY_FAIL_CLOSED" or fail_closed.jsonrpc_code == -32011
        assert getattr(fail_closed, "secret_value", None) is None

        # 3. Load valid signed policy bundle: TRUSTED_USER succeeds, UNTRUSTED_EXTERNAL denied (-32012)
        engine = PolicyEngine.default_local(bento_home=isolated_env.bento_home, ledger=ledger)
        trusted_broker = engine.broker_secret(
            key_name="GITHUB_TOKEN",
            vault=vault,
            taint_level=TaintLevel.TRUSTED_USER,
            cartridge_id="pr-proctor",
        )
        assert trusted_broker.decision == "ALLOW"

        # Untrusted taint elevation in workflow_run_id
        wfr = "wfr_s04_taint"
        engine.record_taint(wfr, TaintLevel.UNTRUSTED_EXTERNAL)
        tainted_eval = engine.evaluate(
            cartridge_id="pr-proctor",
            operation="github.pr.approve",
            target_resource="https://api.github.com/repos/org/repo/pulls/1",
            taint_level=TaintLevel.UNTRUSTED_EXTERNAL,
            workflow_run_id=wfr,
            secrets_requested=["GITHUB_TOKEN"],
        )
        PolicyDecision.model_validate(
            tainted_eval.model_dump() if hasattr(tainted_eval, "model_dump") else tainted_eval
        )
        assert tainted_eval.decision == "DENY"
        assert tainted_eval.jsonrpc_code == -32012 or tainted_eval.error_code == "BENTO_ERR_TAINT_VIOLATION"
        assert secret_val not in json.dumps(tainted_eval.model_dump() if hasattr(tainted_eval, "model_dump") else tainted_eval)

        # Verify denial ExecutionReceipt in receipts.db
        receipts = ledger.list_receipts(limit=20)
        denial_receipts = [
            r for r in receipts if r.predicate.governance.policy_decision == "DENY"
        ]
        assert denial_receipts, "Expected DENY ExecutionReceipt appended to ReceiptLedger"
        ExecutionReceipt.model_validate(denial_receipts[-1].model_dump(by_alias=True))

        # 4. Dual enforcement inside TanukuraBentoPlugin Hooks
        plugin = TanukuraBentoPlugin(fake_pax_host)
        hooks_caps = [c for c in plugin.get_capabilities() if isinstance(c, Hooks)]
        assert hooks_caps, "TanukuraBentoPlugin must expose pydantic_ai.capabilities.Hooks"
        hooks = hooks_caps[0]

        before_hook = getattr(hooks, "before_tool_execute", None)
        assert callable(before_hook), "Hooks capability missing before_tool_execute"
        with pytest.raises(SkipToolExecution) as exc_info:
            run_async(
                before_hook(
                    ctx=type("Ctx", (), {"deps": {"taint_level": "UNTRUSTED_EXTERNAL", "workflow_run_id": wfr}})(),
                    call=type("Call", (), {"tool_name": "github.pr.approve", "args": {"pr": 1}})(),
                )
            )
        assert "-32012" in str(exc_info.value) or "TAINT" in str(exc_info.value).upper()

        # 5. PEP-5 TOCTOU-proof human approval gate (-32015 + b64/sha256 binding)
        canonical_params = {"repo": "tanukura/pr-proctor", "pr_number": 42}
        approval_req = engine.evaluate(
            cartridge_id="pr-proctor",
            operation="github.pr.approve",
            target_resource="tanukura/pr-proctor#42",
            taint_level=TaintLevel.TRUSTED_USER,
            params=canonical_params,
        )
        assert approval_req.decision == "ALLOW_WITH_APPROVAL"
        assert approval_req.jsonrpc_code == -32015 or approval_req.error_code == "BENTO_ERR_APPROVAL_REQUIRED"
        approval_id = approval_req.approval_token_id
        assert approval_id

        hub_conn = sqlite3.connect(
            f"file:{(isolated_env.bento_home / 'control' / 'hub.db').as_posix()}?mode=ro",
            uri=True,
            timeout=5.0,
        )
        try:
            row = hub_conn.execute(
                "SELECT approved_params_sha256 FROM pending_approvals WHERE id = ?",
                (approval_id,),
            ).fetchone()
            assert row is not None and len(str(row[0])) == 64
        finally:
            hub_conn.close()

        app_res = run_cli(["bento", "approve", str(approval_id)], env=isolated_env.env)
        assert app_res.returncode == 0, f"bento approve failed: {app_res.stderr}"

        # Parameter-swap TOCTOU attack MUST fail
        swapped = engine.verify_approval(approval_id, params={"repo": "tanukura/pr-proctor", "pr_number": 999})
        assert swapped is False, "TOCTOU parameter-swap must be rejected by PEP-5"
        exact = engine.verify_approval(approval_id, params=canonical_params)
        assert exact is True, "Exact canonical params must pass PEP-5 approval verification"


# ---------------------------------------------------------------------------
# S05 — Merkle Receipt Batching & Offline Verification
# ---------------------------------------------------------------------------
@pytest.mark.e2e_tier4
@pytest.mark.wave_b
@pytest.mark.wave_c
@pytest.mark.feature("WB-02")
@pytest.mark.feature("WC-01")
@pytest.mark.feature("WC-04")
def test_s05_merkle_receipt_batching_and_offline_verification(
    isolated_env: IsolatedBentoEnv,
    fake_pax_host: FakePaxHost,
) -> None:
    """S05: 260 receipts -> RFC 6962 Merkle batching, HLC monotonicity, `.jsonl.zst` segments & tamper rejection."""
    from tanukura_bento.receipts import ReceiptLedger  # type: ignore[import-not-found]
    from tanukura_bento.spec import ExecutionReceipt

    receipts_dir = isolated_env.bento_home / "receipts"
    ledger = ReceiptLedger(
        receipts_dir,
        max_batch_size=256,
        max_batch_window_ms=10,
    )

    for idx in range(260):
        ledger.append_receipt(
            operation="tanukura.sandbox.v1/run_tests",
            cartridge_id="pr-proctor",
            cartridge_version="0.2.0",
            input_sha256=hashlib.sha256(f"in-{idx}".encode()).hexdigest(),
            output_sha256=hashlib.sha256(f"out-{idx}".encode()).hexdigest(),
            taint_level="TRUSTED_USER",
            policy_decision="ALLOW",
            idempotency_key=f"idem_s05_{idx}",
        )

    # Allow 10ms batch window to seal remaining 4 receipts and flush zstd segment
    time.sleep(0.05)
    ledger.flush_and_seal()

    receipts = ledger.list_receipts(limit=300)
    assert len(receipts) >= 260

    def _rcpt_seq(item: Any) -> int:
        if isinstance(item, Mapping):
            return int(item["predicate"]["seq"])
        return int(item.predicate.seq)

    sorted_receipts = sorted(receipts, key=_rcpt_seq)

    batch_ids: set[str] = set()
    prev_hlc: tuple[int, int] | None = None
    for idx, rcpt in enumerate(sorted_receipts[:260], start=1):
        raw_rcpt = dict(rcpt) if isinstance(rcpt, Mapping) else rcpt.model_dump(by_alias=True)
        validated = ExecutionReceipt.model_validate(raw_rcpt)
        pred = validated.predicate
        assert pred.seq == idx
        hlc_key = (pred.hlc.wall_epoch_ms, pred.hlc.logical)
        if prev_hlc is not None:
            assert hlc_key > prev_hlc, f"DUR-09 HLC regression at seq={idx}: {hlc_key} <= {prev_hlc}"
        prev_hlc = hlc_key
        assert len(pred.merkle_batch.merkle_inclusion_proof) <= 8
        batch_ids.add(pred.merkle_batch.batch_id)
        assert validated.signatures.host_attestation.alg == "EdDSA"

    assert len(batch_ids) >= 2, f"Expected >=2 Merkle batches for 260 receipts, got {batch_ids}"

    segments = list((receipts_dir / "segments").rglob("*.jsonl.zst"))
    assert segments, "Expected sealed .jsonl.zst segment under receipts/segments/"
    leftover_tmps = list(receipts_dir.rglob("*.tmp"))
    assert not leftover_tmps, f"WB-02 atomic writer left temporary files behind: {leftover_tmps}"

    trust_root = receipts_dir / "trust_root.jws"
    assert trust_root.is_file()

    # Offline verification with zero daemon running
    ver_res = run_cli(
        [
            "bento",
            "receipts",
            "verify",
            "--ledger",
            str(receipts_dir),
            "--trust-root",
            str(trust_root),
            "--json",
        ],
        env=isolated_env.env,
    )
    assert ver_res.returncode == 0, f"bento receipts verify failed:\n{ver_res.stdout}\n{ver_res.stderr}"
    ver_json = _parse_json_output(ver_res.stdout)
    assert ver_json.get("verified") is True
    assert int(ver_json.get("receipt_count", 0)) >= 260

    # Tamper rejection
    tampered_dir = isolated_env.tmp_dir / "tampered_receipts"
    shutil.copytree(receipts_dir, tampered_dir)
    tampered_seg = next((tampered_dir / "segments").rglob("*.jsonl.zst"))
    raw = bytearray(tampered_seg.read_bytes())
    raw[-1] ^= 0xFF
    tampered_seg.write_bytes(bytes(raw))

    tamper_res = run_cli(
        [
            "bento",
            "receipts",
            "verify",
            "--ledger",
            str(tampered_dir),
            "--trust-root",
            str(tampered_dir / "trust_root.jws"),
            "--json",
        ],
        env=isolated_env.env,
    )
    combined_tamper = _assert_cli_domain_failure(
        tamper_res,
        label="S05 tampered ledger offline verify",
        required_any_tokens=(
            "VERIFY_ERR",
            "tamper",
            "corrupt",
            "invalid",
            "mismatch",
            "hash",
            "signature",
            "zstd",
            '"verified": false',
            '"verified":false',
        ),
    )
    if tamper_res.stdout.strip().startswith("{"):
        assert _parse_json_output(tamper_res.stdout).get("verified") is False, combined_tamper


# ---------------------------------------------------------------------------
# S06 — `key-keep` & `web-weaver` Rename Compatibility Workflow
# ---------------------------------------------------------------------------
@pytest.mark.e2e_tier4
@pytest.mark.wave_b
@pytest.mark.wave_c
@pytest.mark.feature("WB-04")
@pytest.mark.feature("WC-03")
def test_s06_key_keep_and_web_weaver_rename_compatibility_workflow(
    isolated_env: IsolatedBentoEnv,
) -> None:
    """S06: `key-keep`/`savage-keys` and `web-weaver`/`savage-web` shims, deduplicated vault & dry-run deploy."""
    kk_repo = resolve_repo_path("key-keep")
    ww_repo = resolve_repo_path("web-weaver")
    assert (kk_repo / "src" / "key_keep").is_dir()
    assert (ww_repo / "src" / "web_weaver").is_dir()
    assert not (ww_repo / "src" / "web_weaver" / "credentials").exists()
    assert not (ww_repo / "src" / "savage_web" / "credentials").exists()
    assert not (ww_repo / "src" / "savage_web.egg-info").exists()

    with _temp_sys_path(kk_repo / "src", ww_repo / "src"):
        import importlib.util

        import key_keep
        import savage_keys
        import savage_web
        import web_weaver
        from key_keep import CredentialPolicyStore, KeyringVault, authorize_ai_credential_use
        from web_weaver.vault import default_web_vault

        has_crypto = importlib.util.find_spec("cryptography") is not None

        assert savage_keys.KeyringVault is key_keep.KeyringVault
        assert web_weaver.vault.KeyringVault is key_keep.KeyringVault
        assert savage_web.ui.server.SavageWebApp is web_weaver.ui.server.WebWeaverApp
        assert savage_web.cli.main is web_weaver.cli.main

        secret_val = "cf_e2e_secret_s06"
        ww_state = isolated_env.root / "ww_state"
        kk_env = dict(isolated_env.env)
        kk_env["KEY_KEEP_MASTER_KEY"] = "e2e-s06-master-key"
        kk_env["WEB_WEAVER_STATE_DIR"] = str(ww_state)

        # Canonical `key-keep` set + legacy `savage-keys` check
        set_args = ["key-keep", "--no-native"]
        if not has_crypto:
            set_args.append("--allow-stdlib-aead")
        set_args.extend(["set", "CF_API_TOKEN", "--stdin"])
        res_set = run_cli(set_args, env=kk_env, stdin_text=secret_val + "\n")
        assert res_set.returncode == 0, f"key-keep set failed: {res_set.stdout}\n{res_set.stderr}"
        assert _parse_json_output(res_set.stdout)["ok"] is True

        chk_args = ["savage-keys", "--no-native", "--no-env"]
        if not has_crypto:
            chk_args.append("--allow-stdlib-aead")
        chk_args.extend(["check", "--keys", "CF_API_TOKEN"])
        res_chk = run_cli(chk_args, env=kk_env)
        assert res_chk.returncode == 0, f"savage-keys check failed: {res_chk.stdout}\n{res_chk.stderr}"
        chk_json = _parse_json_output(res_chk.stdout)
        assert chk_json["all_present"] is True
        assert secret_val not in res_chk.stdout and secret_val not in res_chk.stderr

        # Isolated `web-weaver` / `savage-web` workspace workflow
        ww_root = isolated_env.workspace / "ww_site"
        ww_root.mkdir(parents=True, exist_ok=True)
        (ww_root / "pyproject.toml").write_text("[project]\nname='ww-e2e'\nversion='0.1.0'\n", encoding="utf-8")
        ww_templates_src = ww_repo / "templates"
        if ww_templates_src.is_dir():
            shutil.copytree(ww_templates_src, ww_root / "templates", dirs_exist_ok=True)
        else:
            (ww_root / "templates").mkdir(parents=True, exist_ok=True)
            (ww_root / "templates" / "cloudflare-worker.js").write_text(
                "export default { fetch() { return new Response('ok'); } };\n",
                encoding="utf-8",
            )

        res_init = run_cli(["web-weaver", "--root", str(ww_root), "init", "--json"], env=kk_env)
        assert res_init.returncode == 0, f"web-weaver init failed: {res_init.stderr}"

        res_reg = run_cli(
            [
                "savage-web",
                "--root",
                str(ww_root),
                "assets",
                "register",
                "--id",
                "e2e-static",
                "--name",
                "E2E Static",
                "--type",
                "web-site",
                "--role",
                "web",
                "--repo",
                "https://example.invalid/site.git",
                "--domain",
                "e2e.example.com",
                "--credentials",
                "CF_API_TOKEN",
                "--json",
            ],
            env=kk_env,
        )
        assert res_reg.returncode == 0, f"savage-web assets register failed: {res_reg.stderr}"

        res_plan = run_cli(
            ["web-weaver", "--root", str(ww_root), "pipeline", "plan", "e2e-static", "--json"],
            env=kk_env,
        )
        assert res_plan.returncode == 0, f"web-weaver pipeline plan failed: {res_plan.stderr}"
        plan_json = _parse_json_output(res_plan.stdout)
        assert plan_json["asset_id"] == "e2e-static"
        assert plan_json["cloudflare"]["domain"] == "e2e.example.com"

        res_dep = run_cli(
            ["savage-web", "--root", str(ww_root), "pipeline", "deploy", "e2e-static", "--dry-run", "--json"],
            env=kk_env,
        )
        assert res_dep.returncode == 0, f"savage-web pipeline deploy --dry-run failed: {res_dep.stderr}"
        dep_json = _parse_json_output(res_dep.stdout)
        assert dep_json["dry_run"] is True
        assert secret_val not in res_dep.stdout
        dep_log = ww_state / "deployments.jsonl"
        if dep_log.is_file():
            assert secret_val not in dep_log.read_text(encoding="utf-8")

        # In-process vault + AI credential governance check (WC-03)
        old_mk = os.environ.get("KEY_KEEP_MASTER_KEY")
        os.environ["KEY_KEEP_MASTER_KEY"] = "e2e-s06-master-key"
        try:
            writer_vault = KeyringVault(
                service="web-weaver",
                os_secrets_dir=isolated_env.bento_home / "ww_os",
                shared_vault_dir=isolated_env.bento_home / "ww_shared",
                use_os_native=False,
                allow_env=False,
                require_vetted_aead=has_crypto,
            )
            assert writer_vault.set("CF_API_TOKEN", secret_val).ok
            vault = default_web_vault(
                os_secrets_dir=isolated_env.bento_home / "ww_os",
                shared_vault_dir=isolated_env.bento_home / "ww_shared",
                use_os_native=False,
                allow_env=False,
            )
            assert vault.get("CF_API_TOKEN") == secret_val
        finally:
            if old_mk is None:
                os.environ.pop("KEY_KEEP_MASTER_KEY", None)
            else:
                os.environ["KEY_KEEP_MASTER_KEY"] = old_mk

        pol_store = CredentialPolicyStore(isolated_env.bento_home / "ww_policies.json")
        pol = pol_store.upsert(
            "CF_API_TOKEN",
            scope_type="asset",
            owner_id="tanukura",
            asset_id="e2e-static",
            ai_access="deploy_with_approval",
            allowed_actions=["verify", "status", "plan", "dry_run", "deploy"],
            require_human_approval=True,
        )
        cross_asset = authorize_ai_credential_use(
            pol, target_owner_id="tanukura", target_asset_id="other-site", action="deploy"
        )
        assert cross_asset.allowed is False
        unapproved = authorize_ai_credential_use(
            pol, target_owner_id="tanukura", target_asset_id="e2e-static", action="deploy", human_approved=False
        )
        assert unapproved.allowed is False and unapproved.requires_approval is True
        approved = authorize_ai_credential_use(
            pol, target_owner_id="tanukura", target_asset_id="e2e-static", action="deploy", human_approved=True
        )
        assert approved.allowed is True


# ---------------------------------------------------------------------------
# S07 — Clean-Room Open-Core Release Audit
# ---------------------------------------------------------------------------
@pytest.mark.e2e_tier4
@pytest.mark.wave_b
@pytest.mark.wave_d
@pytest.mark.feature("WB-05")
@pytest.mark.feature("WB-06")
@pytest.mark.feature("WD-01")
def test_s07_clean_room_open_core_release_audit(
    isolated_env: IsolatedBentoEnv,
) -> None:
    """S07: Clean-room `governance.py` seeds, `.gitignore` hygiene, protective licensing split & 4-layer `bento guard`."""
    from tanukura_bento import governance

    suite_root = resolve_repo_path("tanukura-bento-suite")
    private_root = resolve_repo_path("tanukura-suite-private")

    # 1. Clean-room seeds & .gitignore hygiene (WB-05)
    gitignore_txt = (suite_root / ".gitignore").read_text(encoding="utf-8")
    assert "big-brain-concepts" not in gitignore_txt, "big-brain-concepts/ breadcrumb must be removed from .gitignore"

    hub_store = governance.BentoHubStore(db_path=isolated_env.bento_home / "hub_s07.db")
    seed_dump = json.dumps(
        {
            "products": [p.model_dump() for p in governance.SEED_PRODUCTS],
            "knowledge": [k.model_dump() for k in governance.SEED_KNOWLEDGE],
            "signals": [s.model_dump() for s in governance.SEED_SIGNALS],
            "risks": [r.model_dump() for r in governance.SEED_RISKS],
            "ideas": [i.model_dump() for i in governance.SEED_IDEAS],
            "db_products": [p.model_dump() for p in hub_store.list_products()],
            "db_knowledge": [k.model_dump() for k in hub_store.list_knowledge()],
        }
    )
    for forbidden_marker in ("Samuri-Ronin", "big-brain-concepts", "$500K", "tanukura-suite-private", "dgx-spark"):
        assert forbidden_marker not in seed_dump, f"Founder-private marker {forbidden_marker!r} leaked in governance seeds"

    private_exports = list(private_root.rglob("*seed*")) + list((private_root / "playbooks").glob("*.md"))
    assert any(
        "SEED_PRODUCTS" in p.read_text(encoding="utf-8", errors="ignore")
        for p in private_exports
        if p.is_file()
    ), "Founder SEED_* exports must exist in tanukura-suite-private"

    # 2. Protective licensing split & Playbook 05/06 notes (WB-06)
    expected_licenses = {
        "tanukura-sockets": "Apache-2.0",
        "tanukura-tui": "MIT",
        "tanukura-bento-suite": "AGPL-3.0-only",
        "tanukura-tools": "AGPL-3.0-only",
        "model-mapper": "AGPL-3.0-only",
        "pr-proctor": "AGPL-3.0-only",
        "stream-steward": "AGPL-3.0-only",
        "key-keep": "Proprietary",
        "web-weaver": "Proprietary",
    }
    for repo_name, expected_lic in expected_licenses.items():
        pp = tomllib.loads((resolve_repo_path(repo_name) / "pyproject.toml").read_text(encoding="utf-8"))
        lic = pp.get("project", {}).get("license", {})
        lic_val = lic.get("text") if isinstance(lic, dict) else lic
        assert lic_val == expected_lic, f"{repo_name} expected license {expected_lic!r}, got {lic_val!r}"

    # Verify tanukura-spec carries Apache-2.0
    spec_dir = suite_root / "src" / "tanukura_bento" / "spec"
    assert spec_dir.is_dir(), "tanukura_bento/spec package missing"
    spec_texts = "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in spec_dir.rglob("*.py"))
    assert "Apache-2.0" in spec_texts, "tanukura-spec files must carry Apache-2.0 SPDX/header"

    pb05 = (private_root / "playbooks" / "05_enterprise_commercialization_and_licensing.md").read_text(encoding="utf-8")
    pb06 = (private_root / "playbooks" / "06_execution_roadmap_and_strangler_refactor.md").read_text(encoding="utf-8")
    for pb_text in (pb05, pb06):
        assert "Apache-2.0" in pb_text and "AGPL-3.0-only" in pb_text

    # 3. 4-layer `bento guard scan-all` positive & adversarial rejection (WD-01)
    guard_ok = run_cli(["bento", "guard", "scan-all", "--path", str(suite_root), "--json"], env=isolated_env.env)
    assert guard_ok.returncode == 0, f"bento guard scan-all failed on clean suite:\n{guard_ok.stdout}\n{guard_ok.stderr}"
    guard_json = _parse_json_output(guard_ok.stdout)
    assert guard_json.get("passed") is True or guard_json.get("ok") is True

    leaky_repo = isolated_env.workspace / "leaky_repo"
    leaky_repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(leaky_repo), "init"], capture_output=True, check=True)
    (leaky_repo / ".gitignore").write_text("big-brain-concepts/\n", encoding="utf-8")
    (leaky_repo / "leak.py").write_text(
        'FAKE_PEM = "-----BEGIN RSA PRIVATE KEY-----"\n'
        'FAKE_KEY = "sk_'
        'live_99aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789"\n'
        "class EnterpriseMoatExporter:\n"
        "    def export_moat(self) -> str:\n"
        "        return 'internal'\n",
        encoding="utf-8",
    )
    guard_bad = run_cli(["bento", "guard", "scan-all", "--path", str(leaky_repo), "--json"], env=isolated_env.env)
    combined_bad = _assert_cli_domain_failure(
        guard_bad,
        label="S07 leaky repo guard scan-all",
        required_any_tokens=("GUARD_ERR_GITIGNORE_BREADCRUMB",),
    )
    for code in (
        "GUARD_ERR_GITIGNORE_BREADCRUMB",
        "GUARD_ERR_SECRET_DETECTED",
        "GUARD_ERR_UNREFERENCED_STUB",
    ):
        assert code in combined_bad, f"Expected {code} in guard failure output:\n{combined_bad}"


# ---------------------------------------------------------------------------
# S08 — `axiom-arbiter` End-to-End Scientific Verification & Audit Card
# ---------------------------------------------------------------------------
@pytest.mark.e2e_tier4
@pytest.mark.wave_c
@pytest.mark.wave_d
@pytest.mark.feature("WC-01")
@pytest.mark.feature("WC-03")
@pytest.mark.feature("WC-04")
@pytest.mark.feature("WD-03")
def test_s08_axiom_arbiter_scientific_verification_and_audit_card(
    isolated_env: IsolatedBentoEnv,
    external_caps: ExternalCapabilities,
) -> None:
    """S08: `axiom-arbiter` Lean 4 comparator + seeded tensor sandbox + 4-panel PNG Audit Card + signed receipt."""
    from tanukura_bento.spec import ExecutionReceipt

    arbiter_dir = resolve_tool_path("axiom-arbiter")
    assert arbiter_dir.is_dir(), "tanukura-tools/axiom-arbiter must exist"

    case_dir = isolated_env.workspace / "science_case"
    case_dir.mkdir(parents=True, exist_ok=True)
    challenge_lean = case_dir / "Challenge.lean"
    solution_lean = case_dir / "Solution.lean"
    bad_solution_lean = case_dir / "BadSolution.lean"
    tensor_script = case_dir / "tensor_check.py"

    challenge_src = "theorem additive_comm (a b : Nat) : a + b = b + a := by sorry\n"
    solution_src = "theorem additive_comm (a b : Nat) : a + b = b + a := Nat.add_comm a b\n"
    bad_src = "axiom cheat : False\ntheorem additive_comm (a b : Nat) : a + b = b + a := by sorry\n"
    tensor_src = (
        "import json, os, random\n"
        "random.seed(20261126)\n"
        "vals = [round(random.random(), 6) for _ in range(4)]\n"
        "print(json.dumps({'seed': 20261126, 'vals': vals, "
        "'egress': os.environ.get('TANUKURA_SANDBOX_NETWORK_EGRESS'), "
        "'taint': os.environ.get('TANUKURA_TAINT_LEVEL')}))\n"
    )
    challenge_lean.write_text(challenge_src, encoding="utf-8")
    solution_lean.write_text(solution_src, encoding="utf-8")
    bad_solution_lean.write_text(bad_src, encoding="utf-8")
    tensor_script.write_text(tensor_src, encoding="utf-8")

    # Track A & B gated fallbacks ONLY when real binaries are absent
    if external_caps.lean is None or external_caps.lake is None:
        ok_lean = mock_lean_verifier(challenge_src, solution_src, caps=external_caps)
        assert ok_lean.verified is True and ok_lean.is_stub is True
        bad_lean = mock_lean_verifier(challenge_src, bad_src, caps=external_caps)
        assert bad_lean.verified is False
        assert any("forbidden_token:sorry" in v for v in bad_lean.violations)
        assert any("forbidden_token:axiom" in v for v in bad_lean.violations)

    if external_caps.smolvm is None and external_caps.docker is None:
        sb_res = mock_smolvm_sandbox(
            [sys.executable, str(tensor_script)],
            network_egress="deny_all",
            taint_level="UNTRUSTED_EXTERNAL",
            caps=external_caps,
        )
        assert sb_res.returncode == 0, f"mock_smolvm_sandbox failed: {sb_res.stderr}"
        sb_data = json.loads(sb_res.stdout)
        assert sb_data["seed"] == 20261126
        assert sb_data["egress"] == "deny_all"
        assert sb_data["taint"] == "UNTRUSTED_EXTERNAL"

    # Execute real `axiom-arbiter` verification pipeline in `tanukura-tools` venv
    tools_py = repo_python_executable("tanukura-tools")
    card_out = case_dir / "audit_card.png"
    receipt_out = case_dir / "science_receipt.json"
    receipts_dir = isolated_env.bento_home / "receipts"

    arbiter_driver = (
        "import json, pathlib, sys\n"
        f"sys.path.insert(0, {str(arbiter_dir / 'src')!r})\n"
        f"sys.path.insert(0, {str(resolve_repo_path('tanukura-bento-suite') / 'src')!r})\n"
        "from axiom_arbiter.code_puppy_plugin import tool_axiom_verify\n"
        "res = tool_axiom_verify(\n"
        f"    challenge_path={str(challenge_lean)!r},\n"
        f"    solution_path={str(solution_lean)!r},\n"
        f"    numerical_script_path={str(tensor_script)!r},\n"
        "    seed=20261126,\n"
        f"    save_audit_card_path={str(card_out)!r},\n"
        f"    receipts_dir={str(receipts_dir)!r},\n"
        ")\n"
        "if hasattr(res, 'return_value'):\n"
        "    summary = res.return_value\n"
        "else:\n"
        "    summary = res\n"
        f"pathlib.Path({str(receipt_out)!r}).write_text(json.dumps(summary, indent=2, default=str), encoding='utf-8')\n"
        "print('AXIOM_OK')\n"
    )
    arb_proc = subprocess.run(
        [str(tools_py), "-c", arbiter_driver],
        env=isolated_env.env,
        cwd=str(arbiter_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30.0,
        check=False,
    )
    assert arb_proc.returncode == 0 and "AXIOM_OK" in arb_proc.stdout, (
        f"axiom-arbiter verification failed:\n{arb_proc.stdout}\n{arb_proc.stderr}"
    )

    assert card_out.is_file(), "Expected 4-panel Verification Audit Card PNG"
    png_bytes = card_out.read_bytes()
    _extract_png_dimensions(png_bytes)

    summary = json.loads(receipt_out.read_text(encoding="utf-8"))
    rcpt_obj = summary.get("receipt", summary)
    ExecutionReceipt.model_validate(rcpt_obj)

    serialized = json.dumps(summary)
    assert hashlib.sha256(challenge_src.encode()).hexdigest() in serialized
    assert hashlib.sha256(solution_src.encode()).hexdigest() in serialized
    assert hashlib.sha256(tensor_src.encode()).hexdigest() in serialized
    assert hashlib.sha256(png_bytes).hexdigest() in serialized
    assert "20261126" in serialized

    trust_root = receipts_dir / "trust_root.jws"
    ver_res = run_cli(
        ["bento", "receipts", "verify", "--ledger", str(receipts_dir), "--trust-root", str(trust_root), "--json"],
        env=isolated_env.env,
    )
    assert ver_res.returncode == 0, f"Offline receipt verify failed: {ver_res.stderr}"


# ---------------------------------------------------------------------------
# S09 — Cartridge Quarantine, Conformance & Certification Pipeline
# ---------------------------------------------------------------------------
@pytest.mark.e2e_tier4
@pytest.mark.wave_c
@pytest.mark.wave_d
@pytest.mark.feature("WC-01")
@pytest.mark.feature("WD-02")
@pytest.mark.feature("WD-04")
def test_s09_cartridge_quarantine_conformance_and_certification(
    isolated_env: IsolatedBentoEnv,
    external_caps: ExternalCapabilities,
) -> None:
    """S09: `bento wrap` quarantine, unsigned refusal, approve/sign, `bento conform` C-01..C-14, graph & eval."""
    from tanukura_bento.spec import CartridgeManifest

    draft_bin = isolated_env.workspace / "draft_cart" / "echo_tool.py"
    draft_bin.parent.mkdir(parents=True, exist_ok=True)
    draft_bin.write_text("import json, sys; print(json.dumps({'ok': True, 'args': sys.argv[1:]}))\n", encoding="utf-8")

    cart_dir = isolated_env.workspace / "e2e_draft_cartridge"
    wrap_res = run_cli(
        [
            "bento",
            "wrap",
            "cli",
            "--name",
            "e2e-draft-tool",
            "--bin",
            str(draft_bin),
            "--out",
            str(cart_dir),
            "--deny-network",
        ],
        env=isolated_env.env,
    )
    assert wrap_res.returncode == 0, f"bento wrap cli failed:\n{wrap_res.stdout}\n{wrap_res.stderr}"

    manifest_path = cart_dir / "cartridge.yaml"
    assert manifest_path.is_file()
    wrapped_doc = _parse_yaml_with_any_python(manifest_path)
    assert wrapped_doc["lifecycle"]["status"] == "quarantined_draft"
    assert wrapped_doc["lifecycle"]["sunset_date"]
    assert wrapped_doc["permissions"]["network_egress"]["mode"] == "deny_all"
    golden_yaml = cart_dir / "evals" / "golden.yaml"
    assert golden_yaml.is_file()

    # Unapproved quarantined_draft cartridge MUST be refused by supervisor validation
    refuse_res = run_cli(
        ["bento", "cartridge", "verify-trust", "--path", str(cart_dir), "--json"],
        env=isolated_env.env,
    )
    _assert_cli_domain_failure(
        refuse_res,
        label="S09 quarantined/unsigned verify-trust",
        required_any_tokens=("BENTO_ERR_CARTRIDGE_UNTRUSTED",),
    )

    # Approve & sign
    approve_res = run_cli(
        ["bento", "cartridge", "approve-manifest", "e2e-draft-tool", "--path", str(cart_dir)],
        env=isolated_env.env,
    )
    assert approve_res.returncode == 0, f"approve-manifest failed:\n{approve_res.stdout}\n{approve_res.stderr}"
    sign_res = run_cli(
        ["bento", "cartridge", "sign", "--path", str(cart_dir)],
        env=isolated_env.env,
    )
    assert sign_res.returncode == 0, f"cartridge sign failed:\n{sign_res.stdout}\n{sign_res.stderr}"
    assert (cart_dir / "cartridge.sig").is_file()
    assert (cart_dir / "sbom.cdx.json").is_file()

    signed_doc = _parse_yaml_with_any_python(manifest_path)
    assert signed_doc["lifecycle"]["status"] != "quarantined_draft"
    CartridgeManifest.model_validate(signed_doc)

    # Conformance C-01..C-14
    conform_res = run_cli(["bento", "conform", str(cart_dir), "--json"], env=isolated_env.env)
    assert conform_res.returncode == 0, f"bento conform failed:\n{conform_res.stdout}\n{conform_res.stderr}"
    conform_json = _parse_json_output(conform_res.stdout)
    checks = conform_json.get("checks", {})
    for idx in range(1, 15):
        cid = f"C-{idx:02d}"
        assert cid in checks, f"Missing conformance check {cid} in {list(checks)}"
        status = checks[cid].get("status") if isinstance(checks[cid], dict) else checks[cid]
        assert str(status).upper() == "PASS", f"Check {cid} did not PASS: {checks[cid]}"

    # Platform Dependency Graph check
    graph_res = run_cli(["bento", "graph", "--check", "--json"], env=isolated_env.env)
    assert graph_res.returncode == 0, f"bento graph --check failed:\n{graph_res.stdout}\n{graph_res.stderr}"
    graph_json = _parse_json_output(graph_res.stdout)
    assert graph_json.get("ok") is True or graph_json.get("passed") is True

    # Statistical Eval Certification (Wilson 95% CI >= 0.90, N >= 30)
    eval_env = dict(isolated_env.env)
    if not external_caps.has_llm_key:
        stub_llm = mock_llm_provider(["PASS"], seed=42, caps=external_caps)
        assert stub_llm.is_stub is True
        eval_env["TANUKURA_LLM_MODE"] = "stub"
        eval_env["TANUKURA_LLM_SEED"] = "42"

    eval_res = run_cli(
        ["bento", "eval", "--certify", "--suite", str(golden_yaml), "--json"],
        env=eval_env,
        timeout=60.0,
    )
    assert eval_res.returncode == 0, f"bento eval --certify failed:\n{eval_res.stdout}\n{eval_res.stderr}"
    eval_json = _parse_json_output(eval_res.stdout)
    assert int(eval_json["trials"]) >= 30
    assert float(eval_json["wilson_lower_bound"]) >= 0.90
    assert float(eval_json["flake_rate"]) <= 0.03
    assert eval_json.get("drift_canary_passed") is True, (
        f"Expected explicit drift_canary_passed=True in eval --certify output, got {eval_json!r}"
    )


# ---------------------------------------------------------------------------
# S10 — Flagship Auto-Yield Under Deadline Pressure
# ---------------------------------------------------------------------------
@pytest.mark.e2e_tier4
@pytest.mark.wave_a
@pytest.mark.wave_b
@pytest.mark.wave_c
@pytest.mark.wave_d
@pytest.mark.feature("WA-03")
@pytest.mark.feature("WB-02")
@pytest.mark.feature("WC-02")
@pytest.mark.feature("WC-04")
@pytest.mark.feature("WD-04")
def test_s10_flagship_auto_yield_under_deadline_pressure(
    isolated_env: IsolatedBentoEnv,
    wire_client: Any,
) -> None:
    """S10: Flagship signed manifests, `<250ms` `Auto-Yield` atomic checkpoint/resume, receipts & `BentoEventBus`."""
    from tanukura_bento.spec import CartridgeManifest

    from tanukura_bento.bus import BentoEventBus
    from tanukura_bento.code_puppy.catalog import read_recent_bento_events

    # 1. Verify signed flagship manifests + SBOM + eval suites across all 3 flagship cartridges
    expected_contracts = {
        "model-mapper": "tanukura.vault.v1",
        "pr-proctor": "tanukura.sandbox.v1",
        "stream-steward": "tanukura.drift.v1",
    }
    pr_doc: dict[str, Any] = {}
    for repo_name, expected_contract in expected_contracts.items():
        repo_dir = resolve_repo_path(repo_name)
        for req_file in ("cartridge.yaml", "cartridge.sig", "sbom.cdx.json", "evals/golden.yaml"):
            assert (repo_dir / req_file).is_file(), f"Missing {repo_name}/{req_file}"
        doc = _parse_yaml_with_any_python(repo_dir / "cartridge.yaml")
        CartridgeManifest.model_validate(doc)
        provides = [p.get("contract") for p in doc.get("capabilities", {}).get("provides", [])]
        assert expected_contract in provides, f"{repo_name} missing {expected_contract} in {provides}"
        if repo_name == "pr-proctor":
            pr_doc = doc

    # 2. Spawn pr-proctor worker over tanukura-wire/v1 and trigger `<250ms` Auto-Yield preemption
    cart_data_dir = isolated_env.bento_home / "cartridges" / "pr-proctor" / "data"
    worker_env = {**isolated_env.env, "CARTRIDGE_DATA_DIR": str(cart_data_dir)}
    worker_cmd = _find_flagship_worker_cmd("pr-proctor", pr_doc)
    client = wire_client.spawn(worker_cmd, env=worker_env, cwd=resolve_repo_path("pr-proctor"))
    client.handshake(cartridge_id="pr-proctor")

    job_id = "job_s10_yield"
    idem_key = "idem_s10_yield"
    req_id = client.send_request(
        "tanukura.inference.v1/auto_yield_complete",
        {
            "job_id": job_id,
            "priority": "background_yield",
            "max_tokens": 2048,
        },
        bento_meta=make_bento_meta(idempotency_key=idem_key),
        wait=False,
    )
    t_cancel_start = time.monotonic_ns()
    client.cancel(req_id, reason="AUTO_YIELD_PREEMPT")
    cancel_resp = client.wait_response(req_id, timeout=2.0)
    elapsed_ms = (time.monotonic_ns() - t_cancel_start) / 1_000_000.0
    assert elapsed_ms < 250.0, f"Auto-Yield preemption took {elapsed_ms:.1f}ms (budget < 250ms)"
    assert "result" in cancel_resp or "error" in cancel_resp

    ckpt_path = cart_data_dir / "checkpoints" / f"{job_id}.ckpt.zst"
    assert ckpt_path.is_file(), f"Expected atomic checkpoint at {ckpt_path}"
    assert not list(ckpt_path.parent.glob("*.tmp")), "Atomic checkpoint left *.tmp behind"

    # 3. Clean resume with same job_id / idempotency_key
    resume_resp = client.send_request(
        "tanukura.inference.v1/auto_yield_complete",
        {
            "job_id": job_id,
            "resume_checkpoint": str(ckpt_path),
            "priority": "background_yield",
            "max_tokens": 2048,
        },
        bento_meta=make_bento_meta(idempotency_key=idem_key),
        wait=True,
        timeout=5.0,
    )
    assert "result" in resume_resp, f"Resume failed: {resume_resp}"

    # Verify receipts ledger integrity unconditionally (WC-04)
    receipts_dir = isolated_env.bento_home / "receipts"
    trust_root_path = receipts_dir / "trust_root.jws"
    assert trust_root_path.is_file(), (
        f"Expected WC-04 trust_root.jws at {trust_root_path} after Auto-Yield execution"
    )
    ver = run_cli(
        [
            "bento",
            "receipts",
            "verify",
            "--ledger",
            str(receipts_dir),
            "--trust-root",
            str(trust_root_path),
            "--json",
        ],
        env=isolated_env.env,
    )
    assert ver.returncode == 0, f"bento receipts verify failed: {ver.stderr}"

    # 4. WA-03 `payload_json` -> `payload` BentoEventBus + `read_recent_bento_events` + `bento events`
    bus = BentoEventBus(db_path=isolated_env.bento_home / "events.db")
    bus.publish("cluster.busy", source_app="pr-proctor", payload={"job_id": job_id, "reason": "AUTO_YIELD_PREEMPT"})
    bus.publish("cluster.idle", source_app="pr-proctor", payload={"job_id": job_id, "resumed": True})

    recent = read_recent_bento_events(limit=25)
    topics = {evt["topic"]: evt["payload"] for evt in recent}
    assert topics.get("cluster.busy", {}).get("reason") == "AUTO_YIELD_PREEMPT"
    assert topics.get("cluster.idle", {}).get("resumed") is True

    ev_cli = run_cli(["bento", "events", "--limit", "10"], env=isolated_env.env)
    assert ev_cli.returncode == 0
    assert "cluster.busy" in ev_cli.stdout and "cluster.idle" in ev_cli.stdout


# ---------------------------------------------------------------------------
# S11 — Live Telemetry Console & `bento dash` Spark Integration
# ---------------------------------------------------------------------------
@pytest.mark.e2e_tier4
@pytest.mark.wave_a
@pytest.mark.wave_c
@pytest.mark.feature("WA-03")
@pytest.mark.feature("WC-02")
@pytest.mark.feature("WC-05")
def test_s11_live_telemetry_console_and_bento_dash_spark(
    isolated_env: IsolatedBentoEnv,
    free_port: int,
    external_caps: ExternalCapabilities,
) -> None:
    """S11: `--tanukura-seal-on-dark`, `tanukura_gui.py` retirement, `bento dash` Spark & `TanukuraConsole`."""
    from tanukura_bento.bus import BentoEventBus
    from tanukura_bento.code_puppy.dashboard import render_code_puppy_dashboard_snapshot

    suite_root = resolve_repo_path("tanukura-bento-suite")
    sockets_root = resolve_repo_path("tanukura-sockets")

    # 1. Brand token + legacy GUI retirement (WC-05)
    tokens_css = (suite_root / "brand" / "tokens.css").read_text(encoding="utf-8")
    assert re.search(r"--tanukura-seal-on-dark\s*:\s*#e03e26", tokens_css, re.IGNORECASE), (
        "Expected --tanukura-seal-on-dark: #e03e26 in brand/tokens.css"
    )

    legacy_gui = sockets_root / "tanukura_gui.py"
    if legacy_gui.exists():
        legacy_txt = legacy_gui.read_text(encoding="utf-8", errors="replace")
        assert "TanukuraConsole" in legacy_txt or "DeprecationWarning" in legacy_txt or "retired" in legacy_txt.lower(), (
            "tanukura_gui.py must be removed or explicitly retired/redirecting to TanukuraConsole"
        )
    main_py = (sockets_root / "main.py").read_text(encoding="utf-8")
    assert "TanukuraConsole" in main_py

    # 2. Live bentod telemetry + BentoEventBus + `bento dash` Spark view (WA-03, WC-02, WC-05)
    bento_py = repo_python_executable("tanukura-bento-suite")
    proc = subprocess.Popen(
        [str(bento_py), "-m", "tanukura_bento.cli", "up", "--host", "127.0.0.1", "--port", str(free_port)],
        cwd=str(suite_root),
        env=isolated_env.env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        base_url = f"http://127.0.0.1:{free_port}"
        _wait_for_http_ok(base_url, "/api/health", proc=proc, timeout=12.0)

        bus = BentoEventBus(db_path=isolated_env.bento_home / "events.db")
        bus.publish(
            "benchmark.recorded",
            source_app="pr-proctor",
            payload={
                "node_id": "e2e-spark-live-01",
                "model": "qwen3-coder-32b",
                "decode_tps": 80.17,
                "prefill_tps": 1420.5,
            },
        )

        # Render Spark view (view_index=2) and `bento dash --snapshot --plain`
        spark_txt = render_code_puppy_dashboard_snapshot(
            puppy_home=isolated_env.puppy_home,
            view_index=2,
            plain=True,
        )
        assert spark_txt.strip(), "render_code_puppy_dashboard_snapshot returned empty frame"
        assert "Samuri-Ronin" not in spark_txt, "Static Samuri-Ronin demo placeholder must not appear in Spark view"
        assert "e2e-spark-live-01" in spark_txt or "80.17" in spark_txt or "qwen3-coder-32b" in spark_txt

        dash_cli = run_cli(["bento", "dash", "--snapshot", "--plain"], env=isolated_env.env)
        assert dash_cli.returncode == 0 and dash_cli.stdout.strip()

        # 3. Live TanukuraConsole Qt verification (offscreen ONLY when display is absent)
        pyqt_py = _find_pyqt5_python(external_caps)
        if not external_caps.has_display:
            qt_env = headless_qt_env(isolated_env.env, caps=external_caps).env
        else:
            qt_env = dict(isolated_env.env)
        qt_env["PYTHONPATH"] = os.pathsep.join(
            [str(sockets_root), str(suite_root / "src"), qt_env.get("PYTHONPATH", "")]
        ).strip(os.pathsep)

        qt_script = (
            "import sys, time\n"
            "from PyQt5.QtWidgets import QApplication, QWidget\n"
            "from tanukura.window import TanukuraConsole\n"
            "from tanukura.theme import qss\n"
            "def _collect_widget_texts(root):\n"
            "    texts = []\n"
            "    for w in [root, *root.findChildren(QWidget)]:\n"
            "        for attr in (\n"
            "            'text', 'toPlainText', 'placeholderText', 'toolTip',\n"
            "            'windowTitle', 'accessibleName', 'accessibleDescription', 'objectName',\n"
            "        ):\n"
            "            fn = getattr(w, attr, None)\n"
            "            if callable(fn):\n"
            "                val = fn()\n"
            "                if isinstance(val, str) and val.strip():\n"
            "                    texts.append(val.strip())\n"
            "        for priv in ('_english', '_kanji', '_japanese', '_label', '_caption'):\n"
            "            val = getattr(w, priv, None)\n"
            "            if isinstance(val, str) and val.strip():\n"
            "                texts.append(val.strip())\n"
            "        chars = getattr(w, '_chars', None)\n"
            "        if isinstance(chars, (list, tuple)):\n"
            "            joined = ''.join(str(c) for c in chars).strip()\n"
            "            if joined:\n"
            "                texts.append(joined)\n"
            "        entry = getattr(w, '_entry', None)\n"
            "        if entry is not None:\n"
            "            for e_attr in ('source', 'message', 'level', 'stamp'):\n"
            "                val = getattr(entry, e_attr, None)\n"
            "                if isinstance(val, str) and val.strip():\n"
            "                    texts.append(val.strip())\n"
            "        entries = getattr(w, '_entries', None)\n"
            "        if isinstance(entries, (list, tuple)):\n"
            "            for item in entries:\n"
            "                for e_attr in ('source', 'message', 'level', 'stamp'):\n"
            "                    val = getattr(item, e_attr, None)\n"
            "                    if isinstance(val, str) and val.strip():\n"
            "                        texts.append(val.strip())\n"
            "    return texts\n"
            "app = QApplication(sys.argv)\n"
            "app.setStyleSheet(qss())\n"
            "console = TanukuraConsole()\n"
            "console.show()\n"
            "app.processEvents()\n"
            "for bay in ('接続', '弁当', '結線', '模型', '記録'):\n"
            "    console._on_tube_selected(bay)\n"
            "    app.processEvents()\n"
            "deadline = time.monotonic() + 1.0\n"
            "while time.monotonic() < deadline:\n"
            "    app.processEvents()\n"
            "    joined_now = '\\n'.join(_collect_widget_texts(console)).lower()\n"
            "    if 'e2e-spark-live-01' in joined_now or 'qwen3-coder-32b' in joined_now:\n"
            "        break\n"
            "    time.sleep(0.05)\n"
            "collected = _collect_widget_texts(console)\n"
            "all_text_lower = '\\n'.join(collected).lower()\n"
            "for forbidden in ('llama-3.3-70b', 'qwen-2.5', 'module 04'):\n"
            "    assert forbidden not in all_text_lower, (\n"
            "        f'Static demo placeholder {forbidden!r} found in TanukuraConsole: {collected}'\n"
            "    )\n"
            "assert 'e2e-spark-live-01' in all_text_lower or 'qwen3-coder-32b' in all_text_lower, (\n"
            "    f'Expected live bentod/benchmark.recorded telemetry in TanukuraConsole, got: {collected}'\n"
            ")\n"
            "console.close()\n"
            "print('QT_CONSOLE_OK')\n"
        )
        qt_res = subprocess.run(
            [str(pyqt_py), "-c", qt_script],
            env=qt_env,
            cwd=str(sockets_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20.0,
            check=False,
        )
        assert qt_res.returncode == 0 and "QT_CONSOLE_OK" in qt_res.stdout, (
            f"TanukuraConsole Qt check failed:\n{qt_res.stdout}\n{qt_res.stderr}"
        )
    finally:
        _terminate_process_tree(proc)


# ---------------------------------------------------------------------------
# S12 — Cross-Platform Workspace & R5 Boundary Integrity
# ---------------------------------------------------------------------------
@pytest.mark.e2e_tier4
@pytest.mark.wave_a
@pytest.mark.wave_b
@pytest.mark.wave_c
@pytest.mark.feature("WA-06")
@pytest.mark.feature("WB-03")
@pytest.mark.feature("WC-02")
def test_s12_cross_platform_workspace_and_r5_boundary_integrity(
    isolated_env: IsolatedBentoEnv,
) -> None:
    """S12: Cross-platform paths, Pax `workspaces/registry/<ID>/workspace.json`, `DUR-05/06`, `stdio` FD & R5 git."""
    from tanukura_bento.manifest import get_bento_home
    from tanukura_bento.registry import _pid_alive
    from tanukura_bento.runtime import (
        BENTO_ERR_PROTOCOL_CORRUPTION,
        MAX_FRAME_BYTES,
        installation_metadata_path,
        is_venv_abi_compatible,
        run_contained_subprocess,
        scrub_worker_env,
        validate_worker_argv,
        venv_site_packages_dirs,
    )

    # 1. Cross-platform `get_bento_home()`, `installation.json` & `.venv` discovery (WA-06)
    assert get_bento_home().resolve() == isolated_env.bento_home.resolve()
    assert installation_metadata_path().resolve() == (isolated_env.bento_home / "installation.json").resolve()

    posix_venv = isolated_env.root / "posix_venv"
    (posix_venv / "lib" / "python3.13" / "site-packages").mkdir(parents=True, exist_ok=True)
    (posix_venv / "pyvenv.cfg").write_text("version = 3.13.18\n", encoding="utf-8")

    win_venv = isolated_env.root / "win_venv"
    (win_venv / "Lib" / "site-packages").mkdir(parents=True, exist_ok=True)
    (win_venv / "pyvenv.cfg").write_text("version = 3.13.18\n", encoding="utf-8")

    assert venv_site_packages_dirs(posix_venv, abi=(3, 13))
    assert venv_site_packages_dirs(win_venv, abi=(3, 13))
    assert is_venv_abi_compatible(posix_venv, host_abi=(3, 13)) is True
    assert is_venv_abi_compatible(posix_venv, host_abi=(3, 12)) is False

    # 2. Pax `workspaces/registry/<ID>/workspace.json` target check (WA-06)
    ws_id = "e2e-ws-01"
    ws_reg_file = isolated_env.xdg_state / "code_puppy" / "workspaces" / "registry" / ws_id / "workspace.json"
    ws_reg_file.parent.mkdir(parents=True, exist_ok=True)
    ws_record = {
        "id": ws_id,
        "kind": "local-worktree",
        "backend": "local-worktree",
        "repo": str(isolated_env.workspace),
        "ref": "HEAD",
        "branch": "main",
        "path": str(isolated_env.workspace),
        "root": str(isolated_env.workspace),
        "created": "2026-11-28T10:00:00Z",
        "teardown": "remove",
        "conversation": None,
    }
    ws_reg_file.write_text(json.dumps(ws_record), encoding="utf-8")

    cp_py = code_puppy_1_0_python()
    assert cp_py is not None
    ws_probe = subprocess.run(
        [
            str(cp_py),
            "-c",
            (
                "import pathlib\n"
                "from pydantic_ai_pax.builtin_plugins.workspaces.registry import Registry\n"
                f"reg = Registry(pathlib.Path({str(ws_reg_file.parent.parent)!r}))\n"
                f"ws = reg.get({ws_id!r})\n"
                "assert ws is not None and ws.id == 'e2e-ws-01'\n"
                "print('PAX_WS_OK')\n"
            ),
        ],
        env=isolated_env.env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15.0,
        check=False,
    )
    assert ws_probe.returncode == 0 and "PAX_WS_OK" in ws_probe.stdout, (
        f"Pax workspace registry check failed:\n{ws_probe.stdout}\n{ws_probe.stderr}"
    )

    # 3. DUR-05 env scrubbing & argv secret check (WB-03)
    scrubbed = scrub_worker_env(
        {
            "PATH": os.environ.get("PATH", ""),
            "OPENAI_API_KEY": "sk-secret-123",
            "BENTO_TOKEN": "tok-secret",
            "AWS_SECRET_ACCESS_KEY": "aws-secret",
        }
    )
    for forbidden in ("OPENAI_API_KEY", "BENTO_TOKEN", "AWS_SECRET_ACCESS_KEY"):
        assert forbidden not in scrubbed

    with pytest.raises(ValueError):
        validate_worker_argv(["worker", "--token=secret"])

    # 4. DUR-06 process-tree containment kills grandchildren on timeout (WB-03)
    gc_pid_file = isolated_env.tmp_dir / "grandchild.pid"
    spawn_tree_code = (
        "import pathlib, subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"pathlib.Path({str(gc_pid_file)!r}).write_text(str(p.pid), encoding='utf-8')\n"
        "time.sleep(30)\n"
    )
    with pytest.raises(subprocess.TimeoutExpired):
        run_contained_subprocess(
            [sys.executable, "-c", spawn_tree_code],
            env=scrub_worker_env(isolated_env.env),
            timeout_sec=0.6,
        )
    assert gc_pid_file.is_file(), "Child did not spawn grandchild before timeout"
    gc_pid = int(gc_pid_file.read_text(encoding="utf-8").strip())
    time.sleep(0.15)
    assert _pid_alive(gc_pid) is False, f"DUR-06 containment leaked grandchild PID {gc_pid}"

    # 5. stdio FD isolation & 16 MiB frame cap (WB-03, WC-02)
    bento_py = repo_python_executable("tanukura-bento-suite")
    worker_stdio_code = (
        "import types\n"
        "import tanukura_bento.runtime as rt\n"
        "def _noisy_tool(**kwargs):\n"
        "    print('NOISE_ON_STDOUT')\n"
        "    return {'ok': True, 'echo': kwargs}\n"
        "def _fake_collect(only_enabled=False):\n"
        "    return {'noisy': types.SimpleNamespace(func=_noisy_tool)}\n"
        "rt.collect_all_cartridge_tools = _fake_collect\n"
        "raise SystemExit(rt._run_worker_call_cli())\n"
    )
    noisy_payload = json.dumps({"tool": "noisy", "arguments": {"x": 1}}).encode("utf-8")
    framed_req = f"Content-Length: {len(noisy_payload)}\r\n\r\n".encode("ascii") + noisy_payload
    worker_res = subprocess.run(
        [str(bento_py), "-c", worker_stdio_code],
        input=framed_req,
        env=isolated_env.env,
        capture_output=True,
        timeout=15.0,
        check=False,
    )
    assert worker_res.returncode == 0
    assert b"NOISE_ON_STDOUT" not in worker_res.stdout, "stdout FD leaked tool print() into protocol frame!"
    assert b"NOISE_ON_STDOUT" in worker_res.stderr, "Expected redirected stdout noise on stderr"
    parsed_msgs, remainder = parse_framed_messages(worker_res.stdout)
    assert not remainder and len(parsed_msgs) == 1
    assert parsed_msgs[0]["result"] == {"ok": True, "echo": {"x": 1}}

    oversized_body = b"x" * (MAX_FRAME_BYTES + 128)
    over_res = subprocess.run(
        [str(bento_py), "-m", "tanukura_bento.runtime", "--worker-call"],
        input=oversized_body,
        env=isolated_env.env,
        capture_output=True,
        timeout=15.0,
        check=False,
    )
    assert str(BENTO_ERR_PROTOCOL_CORRUPTION) in over_res.stdout.decode("utf-8", errors="replace"), (
        f"Expected {BENTO_ERR_PROTOCOL_CORRUPTION} on >16 MiB frame, got {over_res.stdout!r}"
    )

    # 6. R5 Repository & Git Commit Boundary Audit
    report = audit_all_git_boundaries(include_code_puppy_ref=True)
    assert "code_puppy_ref" in report
    assert report["code_puppy_ref"].dirty_files == (), (
        f"R5 violation: code_puppy/repo/ modified: {report['code_puppy_ref'].dirty_files}"
    )
    for repo_name in ALL_12_REPOS:
        ahead = report[repo_name].ahead_of_origin_main
        assert ahead in (0, None), f"R5 violation: {repo_name} has {ahead} unpushed local commits"
