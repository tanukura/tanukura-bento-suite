"""Version-resilient & Python-ABI-hardened Code Puppy plugin owned by `tanukura-bento-suite`.

Supports BOTH:
- Code Puppy 0.0.x (`@register_command` + `register_completion_provider` + per-turn `register_agent_tools`)
- Code Puppy 1.0+ (`pydantic-ai-pax` compat `custom_command` / `custom_command_help` + native `Plugin`)

Python ABI Hardening:
- Never injects foreign `.venv` `site-packages` into Code Puppy's process unless Python `(major, minor)`
  matches `sys.version_info[:2]`.
- Automatically delegates tool execution to the isolated Tanukura Runtime subprocess (`runtime.py`)
  whenever Python minor versions differ or a compiled native wheel (`resvg_py`, `Pillow`, `cryptography`)
  is absent in the host interpreter—rehydrating multimodal `BinaryContent(image/png)` seamlessly!
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import functools
import hashlib
import inspect
import json
import shlex
import shutil
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tanukura_bento.code_puppy.catalog import (
    CARTRIDGES,
    apply_loadout_preset,
    detect_code_puppy_target_version,
    ensure_monorepo_paths,
    get_bento_suite_root,
    get_monorepo_root,
    get_puppy_home,
    get_suite_token_summary,
    load_cartridge_plugin_module,
    load_config,
    save_config,
    sync_all_cartridges_to_uc,
)
from tanukura_bento.code_puppy.commands import handle_tanukura_command
from tanukura_bento.code_puppy.completer import TanukuraCompleter
from tanukura_bento.runtime import (
    discover_runtime_python,
    invoke_tool_via_isolated_worker,
    read_venv_python_abi,
    venv_site_packages_dirs,
)
from tanukura_bento.storage.atomic import atomic_write_text

_REGISTERED = False


def _emit_message(level: str, text: str) -> None:
    """Emit output safely across Code Puppy 0.0.x, 1.0, or standalone CLI."""
    try:
        from code_puppy import messaging

        fn = getattr(messaging, f"emit_{level}", None) or getattr(messaging, "emit_info", None)
        if callable(fn):
            fn(text)
            return
    except Exception:
        pass
    print(text)


def _rehydrate_host_vision_return(json_val: Any, images: list[tuple[bytes, str]]) -> Any:
    """Re-wrap isolated worker output into host `pydantic_ai.ToolReturn` + `BinaryContent` when images exist."""
    if not images:
        return json_val
    try:
        from pydantic_ai import BinaryContent, ToolReturn

        contents = [BinaryContent(data=img_bytes, media_type=mime) for img_bytes, mime in images]
        return ToolReturn(return_value=json_val, content=contents)
    except Exception:
        return json_val


def _wrap_abi_resilient_callable(tool_name: str, raw_fn: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap `raw_fn` so ABI mismatches or missing native wheels transparently run in the isolated worker."""
    sig = inspect.signature(raw_fn)
    rt_info = discover_runtime_python()
    abi_matches = bool(rt_info.get("in_process_abi_match", True))

    @functools.wraps(raw_fn)
    def _resilient_wrapper(*args: Any, **kwargs: Any) -> Any:
        if abi_matches:
            try:
                res = raw_fn(*args, **kwargs)
                # Also catch structured error dicts caused by missing C-extension DLLs in host venv
                if not (
                    isinstance(res, dict)
                    and res.get("ok") is False
                    and res.get("error_type") in ("ImportError", "ModuleNotFoundError")
                ):
                    return res
            except (ImportError, ModuleNotFoundError):
                pass

        bound = sig.bind_partial(*args, **kwargs)
        bound.apply_defaults()
        val, imgs = invoke_tool_via_isolated_worker(tool_name, dict(bound.arguments))
        return _rehydrate_host_vision_return(val, imgs)

    _resilient_wrapper.__signature__ = sig  # type: ignore[attr-defined]
    return _resilient_wrapper


def _collect_cartridge_tool_registrars(*, only_enabled: bool = False) -> list[dict[str, Any]]:
    """Collect lazy ABI-resilient tool registrars across cartridges."""
    ensure_monorepo_paths()
    cfg = load_config() if only_enabled else {}
    enabled_map = cfg.get("enabled_cartridges", {})
    registrars: list[dict[str, Any]] = []
    seen: set[str] = set()

    for spec in CARTRIDGES:
        if only_enabled and not enabled_map.get(spec.id, spec.default_enabled):
            continue
        try:
            mod = load_cartridge_plugin_module(spec)
        except Exception:
            continue

        tool_names = tuple(getattr(mod, "TOOL_NAMES", ()))
        reg_fn = getattr(mod, "register_tools_on_target", None)
        tool_fns_dict = getattr(mod, "TOOL_FUNCTIONS", None)

        if callable(reg_fn):
            for t_name in tool_names:
                if t_name in seen:
                    continue
                seen.add(t_name)

                def _make_via_target(fn_reg: Callable[[Any], dict[str, Any]], target_tool: str) -> Callable[[Any], Any]:
                    def _register_one(agent_or_toolset: Any) -> Any:
                        class _SingleCapture:
                            def __init__(self) -> None:
                                self.captured: tuple[Any, dict[str, Any] | None] | None = None

                            def tool_plain(self, *, name: str, metadata: dict[str, Any] | None = None) -> Callable[[Any], Any]:
                                def _dec(f: Any) -> Any:
                                    if name == target_tool:
                                        self.captured = (f, metadata)
                                    return f

                                return _dec

                        cap = _SingleCapture()
                        fn_reg(cap)
                        if cap.captured is not None:
                            raw_fn, meta = cap.captured
                            safe_fn = _wrap_abi_resilient_callable(target_tool, raw_fn)
                            if meta:
                                return agent_or_toolset.tool_plain(name=target_tool, metadata=meta)(safe_fn)
                            return agent_or_toolset.tool_plain(name=target_tool)(safe_fn)
                        return None

                    return _register_one

                registrars.append({"name": t_name, "register_func": _make_via_target(reg_fn, t_name)})
        elif isinstance(tool_fns_dict, dict):
            for t_name, raw_fn in tool_fns_dict.items():
                if t_name in seen:
                    continue
                seen.add(t_name)
                is_native = not t_name.endswith(("_standards_info", "_ontology_and_standards"))

                def _make_direct(name_str: str, func: Callable[..., Any], native: bool) -> Callable[[Any], Any]:
                    def _reg_direct(agent_or_toolset: Any) -> Any:
                        safe_fn = _wrap_abi_resilient_callable(name_str, func)
                        if native:
                            return agent_or_toolset.tool_plain(name=name_str, metadata={"code_mode_native": True})(safe_fn)
                        return agent_or_toolset.tool_plain(name=name_str)(safe_fn)

                    return _reg_direct

                registrars.append({"name": t_name, "register_func": _make_direct(t_name, raw_fn, is_native)})

    return registrars


def _register_tool_banners(tool_names: list[str]) -> None:
    with contextlib.suppress(Exception):
        from code_puppy.banners import BannerDef, register_banner_def  # type: ignore[attr-defined]

        for t_name in tool_names:
            register_banner_def(BannerDef(name=t_name, label=f"狸 {t_name}"))


def _open_tui_blocking() -> None:
    from tanukura_bento.code_puppy.tui import interactive_tanukura_control_center

    try:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is not None and loop.is_running():
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                res = pool.submit(asyncio.run, interactive_tanukura_control_center()).result()
        else:
            res = asyncio.run(interactive_tanukura_control_center())

        if res.loadout_changed:
            summary = get_suite_token_summary()
            _emit_message(
                "success",
                f"狸 Tanukura loadout updated: {summary['active_cartridges']}/{summary['total_cartridges']} "
                f"cartridges active ({summary['active_tools']} tools, ~{summary['active_tokens']:,} tok, "
                f"saving ~{summary['saved_tokens']:,} tok)",
            )
        else:
            _emit_message("info", "狸 Exited Tanukura · Bento Control Center")
    except Exception as exc:
        _emit_message("error", f"Failed to open Tanukura Control Center TUI: {exc}")


def _open_dashboard_blocking() -> None:
    from tanukura_bento.code_puppy.dashboard import run_code_puppy_dashboard
    from tanukura_bento.code_puppy.tui import _host_or_standalone_session

    def _run_dash() -> bool:
        with _host_or_standalone_session():
            return run_code_puppy_dashboard(use_terminal_session=False, reload_agent=True, open_browser=True)

    try:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is not None and loop.is_running():
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                changed = pool.submit(_run_dash).result()
        else:
            changed = _run_dash()

        if changed:
            summary = get_suite_token_summary()
            _emit_message(
                "success",
                f"狸 Command Center updated loadout: {summary['active_cartridges']}/{summary['total_cartridges']} "
                f"cartridges active ({summary['active_tools']} tools, ~{summary['active_tokens']:,} tok)",
            )
        else:
            _emit_message("info", "狸 Exited Tanukura · Bento Command Center")
    except Exception as exc:
        _emit_message("error", f"Failed to open Tanukura Command Center Dashboard: {exc}")


def handle_code_puppy_slash(command: str) -> bool:
    """Primary slash command handler for `/tanukura`, `/t`, and `/狸`."""
    raw = command.strip()
    try:
        tokens = shlex.split(raw, posix=(False if "\\" in raw else True)) if raw else []
    except ValueError:
        tokens = raw.split()

    rest = tokens[1:] if len(tokens) > 1 else []
    if rest and rest[0].lower() in ("dash", "dashboard"):
        sub_flags = [tok.lower() for tok in rest[1:]]
        if any(f in ("--once", "--snapshot", "snapshot", "--plain", "plain") for f in sub_flags):
            output = handle_tanukura_command(rest)
            _emit_message("info", output)
            return True
        _open_dashboard_blocking()
        return True

    if not rest or rest[0].lower() in ("tui", "settings", "themes"):
        if rest and rest[0].lower() == "settings":
            from tanukura_bento.code_puppy.tui import (
                ControlCenterResult,
                _host_or_standalone_session,
                _run_settings_screen,
            )

            res = ControlCenterResult()
            with _host_or_standalone_session():
                _run_settings_screen(result_acc=res)
            if res.loadout_changed:
                from tanukura_bento.code_puppy.catalog import reload_active_puppy_agent

                reload_active_puppy_agent()
            return True
        if rest and rest[0].lower() == "themes":
            from tanukura_bento.code_puppy.tui import (
                ControlCenterResult,
                _host_or_standalone_session,
                _run_theme_studio_screen,
            )

            res = ControlCenterResult()
            with _host_or_standalone_session():
                _run_theme_studio_screen(result_acc=res)
            return True
        _open_tui_blocking()
        return True

    output = handle_tanukura_command(rest)
    _emit_message("info", output)
    return True


def register_code_puppy_plugin() -> bool:
    """Register `/tanukura` (`/t`, `/狸`), completer, and cartridge toolsets across 0.0.x and 1.0+."""
    global _REGISTERED
    if _REGISTERED:
        return True

    try:
        from code_puppy.callbacks import register_callback
    except ImportError:
        return False

    ensure_monorepo_paths()

    with contextlib.suppress(Exception):
        boot_cfg = load_config()
        startup_p = str(boot_cfg.get("settings", {}).get("startup_preset", "remember_last"))
        if startup_p and startup_p != "remember_last":
            apply_loadout_preset(startup_p, reload_agent=False)

    has_0x_registry = False
    try:
        from code_puppy.command_line.command_registry import register_command

        register_command(
            name="tanukura",
            description="狸 Tanukura Bento Suite — TUI control center & studio tools",
            usage="/tanukura [tui|image|svg|layout|audio|schema|folio|mesh|cipher|vm|bento|status|enable|disable]",
            aliases=["t", "狸"],
            category="tools",
            detailed_help=(
                "Run bare `/tanukura` (or `/t` or `/狸`) to open the interactive TUI Control Center, "
                "or pass a subcommand such as `/t image`, `/t svg`, `/t layout`, `/t audio`, `/t schema`, "
                "`/t folio`, `/t mesh`, `/t cipher`, `/t vm`, or `/t bento`."
            ),
            interactive=True,
        )(handle_code_puppy_slash)
        has_0x_registry = True
    except ImportError:
        def _custom_help() -> list[tuple[str, str]]:
            return [
                ("tanukura", "狸 Tanukura Bento Suite — TUI control center & studio tools"),
                ("t", "狸 Alias for /tanukura — TUI control center & studio tools"),
            ]

        def _custom_command(command: str, name: str) -> bool | None:
            if name not in ("tanukura", "t", "狸"):
                return None
            return handle_code_puppy_slash(command)

        with contextlib.suppress(Exception):
            register_callback("custom_command_help", _custom_help)
            register_callback("custom_command", _custom_command)

    if has_0x_registry:
        def _completion_provider() -> TanukuraCompleter:
            return TanukuraCompleter()

        with contextlib.suppress(Exception):
            register_callback("register_completion_provider", _completion_provider)

    cached_registrars: list[dict[str, Any]] | None = None

    def _register_tools() -> list[dict[str, Any]]:
        nonlocal cached_registrars
        if not has_0x_registry:
            return _collect_cartridge_tool_registrars(only_enabled=True)
        if cached_registrars is None:
            cached_registrars = _collect_cartridge_tool_registrars(only_enabled=False)
            _register_tool_banners([r["name"] for r in cached_registrars])
        return cached_registrars

    def _register_agent_tools(agent_name: str | None = None) -> list[str]:
        del agent_name
        cfg = load_config()
        enabled_map = cfg.get("enabled_cartridges", {})
        active_names: list[str] = []
        for spec in CARTRIDGES:
            if not enabled_map.get(spec.id, spec.default_enabled):
                continue
            try:
                mod = load_cartridge_plugin_module(spec)
                active_names.extend(getattr(mod, "TOOL_NAMES", ()))
            except Exception:
                continue
        return active_names

    def _load_prompt() -> str | None:
        cfg = load_config()
        enabled_map = cfg.get("enabled_cartridges", {})
        prompts: list[str] = []
        for spec in CARTRIDGES:
            if not enabled_map.get(spec.id, spec.default_enabled):
                continue
            try:
                mod = load_cartridge_plugin_module(spec)
                p_text = str(getattr(mod, "AGENT_SYSTEM_PROMPT", "")).strip()
                if p_text:
                    prompts.append(p_text)
            except Exception:
                continue
        return "\n\n".join(prompts) if prompts else None

    with contextlib.suppress(Exception):
        register_callback("register_tools", _register_tools)
    if has_0x_registry:
        with contextlib.suppress(Exception):
            register_callback("register_agent_tools", _register_agent_tools)
    with contextlib.suppress(Exception):
        register_callback("load_prompt", _load_prompt)

    with contextlib.suppress(Exception):
        from code_puppy.command_line.completers import _slash_catalog_cache

        _slash_catalog_cache.clear()

    _REGISTERED = True
    return True


def _approve_project_file_v1(puppy_home: Path, file_path: Path) -> bool:
    """Record SHA-256 file approval in Code Puppy 1.0 `config.db` (`approved_files` table)."""
    resolved = file_path.resolve()
    digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
    db_path = puppy_home / "config.db"
    try:
        from pydantic_ai_pax.config.settings_store import SettingsStore

        store = SettingsStore(db_path)
        store.approve_files({resolved: digest})
        return True
    except Exception:
        pass

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=5)
    try:
        with conn:
            conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value_json TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS plugins (id TEXT PRIMARY KEY, declaration TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS model_settings (model TEXT PRIMARY KEY, settings_json TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS models (name TEXT PRIMARY KEY)")
            conn.execute("CREATE TABLE IF NOT EXISTS kept_worktrees (path TEXT PRIMARY KEY, checkout TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS plugin_requirements (id TEXT PRIMARY KEY, requirements_json TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS approved_files (path TEXT PRIMARY KEY, sha256 TEXT NOT NULL)")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS approved_project_settings "
                "(root TEXT NOT NULL, key TEXT NOT NULL, value_json TEXT NOT NULL, PRIMARY KEY (root, key))"
            )
            conn.execute("CREATE TABLE IF NOT EXISTS model_chains (name TEXT PRIMARY KEY, models_json TEXT NOT NULL)")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS accounts "
                "(provider TEXT NOT NULL, profile TEXT NOT NULL, label TEXT, plugin_login TEXT, position INTEGER NOT NULL, "
                "PRIMARY KEY (provider, profile))"
            )
            conn.execute("CREATE TABLE IF NOT EXISTS workspace_trust (path TEXT PRIMARY KEY, trusted INTEGER NOT NULL)")
            conn.execute("PRAGMA user_version = 1")
            conn.execute(
                "INSERT INTO approved_files VALUES (?, ?) ON CONFLICT(path) DO UPDATE SET sha256 = excluded.sha256",
                (str(resolved), digest),
            )
        return True
    except Exception:
        return False
    finally:
        conn.close()


def _remove_tanukura_from_mcp_store(puppy_home: Path) -> bool:
    """Remove duplicate `tanukura-bento` entry from Code Puppy 1.0 `mcp.json` (`MCPStore`)."""
    mcp_path = puppy_home / "mcp.json"
    if not mcp_path.is_file():
        return False
    try:
        from pydantic_ai_pax.mcp.store import MCPStore

        return bool(MCPStore(puppy_home).delete("tanukura-bento"))
    except Exception:
        pass
    try:
        raw = json.loads(mcp_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return False
        removed = False
        for key in ("servers", "mcpServers"):
            bucket = raw.get(key)
            if isinstance(bucket, dict) and "tanukura-bento" in bucket:
                del bucket["tanukura-bento"]
                removed = True
        if removed:
            atomic_write_text(mcp_path, json.dumps(raw, indent=2) + "\n")
        return removed
    except Exception:
        return False


def _cleanup_stale_uc_wrappers(puppy_home: Path) -> list[str]:
    """Remove stale 0.0.x Universal Constructor `bento/*.py` wrappers when installing for 1.0."""
    removed: list[str] = []
    for sub_dir in (
        puppy_home / "plugins" / "universal_constructor" / "bento",
        puppy_home / "tools" / "bento",
    ):
        if not sub_dir.is_dir():
            continue
        for spec in CARTRIDGES:
            for uc_name in spec.uc_files:
                candidate = sub_dir / uc_name
                if candidate.is_file():
                    with contextlib.suppress(OSError):
                        candidate.unlink()
                        removed.append(str(candidate))
        with contextlib.suppress(OSError):
            if not any(sub_dir.iterdir()):
                sub_dir.rmdir()
    return removed


def _bootstrap_preamble(
    *,
    bento_src: str,
    tui_src: str,
    tools_root: Path,
    tools_sites: list[str],
    tools_abi: tuple[int, int] | None,
) -> str:
    return f"""from __future__ import annotations

import json
import os
import sys
from pathlib import Path

_BENTO_SUITE_SRC = {bento_src!r}
_TANUKURA_TUI_SRC = {tui_src!r}
_TANUKURA_TOOLS_ROOT = {str(tools_root)!r}
_TANUKURA_TOOLS_SITES = {tools_sites!r}
_TANUKURA_TOOLS_ABI = {tools_abi!r}


def _resolve_meta() -> dict[str, str]:
    override = os.environ.get("TANUKURA_BENTO_HOME", "").strip()
    if override:
        base = Path(override)
    elif os.name == "nt":
        base = Path(os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")) / "tanukura" / "bento"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")) / "tanukura" / "bento"
    meta_file = base / "installation.json"
    if meta_file.exists():
        try:
            raw = json.loads(meta_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {{str(k): str(v) for k, v in raw.items() if isinstance(v, str)}}
        except Exception:
            pass
    return {{}}


def _resolve_bento_src() -> str:
    if Path(_BENTO_SUITE_SRC).exists():
        return _BENTO_SUITE_SRC
    meta = _resolve_meta()
    if meta.get("bento_suite_root"):
        cand = str(Path(meta["bento_suite_root"]) / "src")
        if Path(cand).exists():
            return cand
    return _BENTO_SUITE_SRC


def _resolve_tui_src() -> str:
    if Path(_TANUKURA_TUI_SRC).exists():
        return _TANUKURA_TUI_SRC
    meta = _resolve_meta()
    if meta.get("tanukura_tui_root"):
        cand = str(Path(meta["tanukura_tui_root"]) / "src")
        if Path(cand).exists():
            return cand
    return _TANUKURA_TUI_SRC


def _resolve_tools_root() -> str:
    if Path(_TANUKURA_TOOLS_ROOT).exists():
        return _TANUKURA_TOOLS_ROOT
    meta = _resolve_meta()
    if meta.get("tools_root"):
        cand = str(Path(meta["tools_root"]))
        if Path(cand).exists():
            return cand
    return _TANUKURA_TOOLS_ROOT


_active_tui_src = _resolve_tui_src()
if _active_tui_src not in sys.path and Path(_active_tui_src).exists():
    sys.path.insert(0, _active_tui_src)

_active_bento_src = _resolve_bento_src()
if _active_bento_src not in sys.path and Path(_active_bento_src).exists():
    sys.path.insert(0, _active_bento_src)

_active_tools_root = _resolve_tools_root()
os.environ.setdefault("TANUKURA_TOOLS_ROOT", _active_tools_root)

# ABI Guard: Only add foreign `.venv` site-packages in-process when Python `(major, minor)` matches!
# When host Python upgrades to another version, `tanukura_bento.runtime` isolates C-extensions in a worker.
if _TANUKURA_TOOLS_ABI is not None and sys.version_info[:2] == tuple(_TANUKURA_TOOLS_ABI):
    _maj, _min = _TANUKURA_TOOLS_ABI
    _venv_dir = Path(_active_tools_root) / ".venv"
    _candidates = [
        *_TANUKURA_TOOLS_SITES,
        str((_venv_dir / "Lib" / "site-packages").resolve()),
        str((_venv_dir / "lib" / f"python{{_maj}}.{{_min}}" / "site-packages").resolve()),
    ]
    for _site in _candidates:
        if _site not in sys.path and Path(_site).exists():
            sys.path.append(_site)
"""


def install_into_code_puppy(
    puppy_home: str | Path | None = None,
    *,
    project_root: str | Path | None = None,
    tools_root: str | Path | None = None,
    sync_uc: bool = True,
    clean_legacy_bridges: bool = True,
    target_version: str = "auto",
) -> dict[str, Any]:
    """Install the canonical ABI-hardened `tanukura-bento-suite` Code Puppy plugin (`1.0` Pax or `0.0.x` legacy).

    Supports both Code Puppy 1.0+ (`pup` / `pydantic-ai-pax` native `Plugin`) and Code Puppy 0.0.x
    (`register_callbacks.py` + Universal Constructor wrappers), including `$XDG_CONFIG_HOME/code_puppy`
    and project-scoped plugins (`<project_root>/.code_puppy/plugins/tanukura` with SHA-256 approval).
    """
    proj_dir: Path | None = None
    if project_root is not None:
        raw_proj = Path(project_root)
        if not raw_proj.exists():
            raise FileNotFoundError(f"Project root does not exist: {raw_proj}")
        if not raw_proj.is_dir():
            raise NotADirectoryError(f"Project root is not a directory: {raw_proj}")
        proj_dir = raw_proj.resolve()

    home = get_puppy_home(Path(puppy_home) if puppy_home is not None else None)
    mode = detect_code_puppy_target_version(home, target_version=target_version)

    plugins_dir = (proj_dir / ".code_puppy" / "plugins") if proj_dir is not None else (home / "plugins")
    tanukura_plugin_dir = plugins_dir / "tanukura"
    tanukura_plugin_dir.mkdir(parents=True, exist_ok=True)

    bento_root = get_bento_suite_root()
    bento_src = str((bento_root / "src").resolve())
    tui_src = str((bento_root.parent / "tanukura-tui" / "src").resolve())
    resolved_tools_root = Path(tools_root).resolve() if tools_root is not None else get_monorepo_root()
    tools_venv_dir = resolved_tools_root / ".venv"
    tools_abi = read_venv_python_abi(tools_venv_dir)
    tools_sites = [str(p.resolve()) for p in venv_site_packages_dirs(tools_venv_dir, tools_abi)]

    preamble = _bootstrap_preamble(
        bento_src=bento_src,
        tui_src=tui_src,
        tools_root=resolved_tools_root,
        tools_sites=tools_sites,
        tools_abi=tools_abi,
    )

    removed_uc_files: list[str] = []
    removed_mcp_duplicate = False
    uc_result: dict[str, Any] = {}
    project_trusted: bool | None = None
    init_path = tanukura_plugin_dir / "__init__.py"
    reg_path = tanukura_plugin_dir / "register_callbacks.py"

    if mode == "1.0":
        init_code = (
            '"""Canonical 狸 Tanukura · Bento Suite native Code Puppy 1.0 (pydantic-ai-pax) plugin."""\n\n'
            + preamble
            + "\n"
            + "from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin  # noqa: E402\n\n\n"
            + "class TanukuraPlugin(TanukuraBentoPlugin):\n"
            + '    """狸 Tanukura · Bento Suite native Code Puppy 1.0 (pydantic-ai-pax) plugin."""\n\n\n'
            + '__all__ = ["TanukuraBentoPlugin", "TanukuraPlugin"]\n'
        )
        atomic_write_text(init_path, init_code)
        # Code Puppy 1.0 `is_legacy_plugin` hides any folder containing `register_callbacks.py`!
        if reg_path.exists():
            reg_path.unlink()

        if proj_dir is not None:
            for pycache in list(tanukura_plugin_dir.rglob("__pycache__")):
                if pycache.is_dir():
                    shutil.rmtree(pycache)
            for pyc in list(tanukura_plugin_dir.rglob("*.pyc")):
                pyc.unlink(missing_ok=True)
            project_trusted = _approve_project_file_v1(home, init_path)
        else:
            removed_uc_files = _cleanup_stale_uc_wrappers(home)
            removed_mcp_duplicate = _remove_tanukura_from_mcp_store(home)
        uc_result = {"skipped": "code-puppy-1.0", "installed_count": 0}
    else:
        init_code = '"""Canonical 狸 Tanukura · Bento Suite Code Puppy Plugin."""\n'
        reg_code = (
            '"""Auto-generated ABI-safe Code Puppy drop-in plugin from `tanukura-bento-suite`."""\n\n'
            + preamble
            + "\n"
            + "from tanukura_bento.code_puppy.plugin import register_code_puppy_plugin  # noqa: E402\n\n"
            + "register_code_puppy_plugin()\n"
        )
        atomic_write_text(init_path, init_code)
        atomic_write_text(reg_path, reg_code)

        if proj_dir is not None:
            pycache_dir = tanukura_plugin_dir / "__pycache__"
            if pycache_dir.exists():
                shutil.rmtree(pycache_dir)
            project_trusted = False
            with contextlib.suppress(Exception):
                from code_puppy.plugins import trust as cp_trust

                project_trusted = bool(cp_trust.trust_plugin(proj_dir, "tanukura", tanukura_plugin_dir))

        if sync_uc and proj_dir is None:
            uc_result = sync_all_cartridges_to_uc(home, tools_root=resolved_tools_root)

    removed_legacy: list[str] = []
    if clean_legacy_bridges and proj_dir is None:
        for legacy_name in (
            "chroma_canon",
            "layout_lens",
            "sonic_synthesis",
            "schema_smith",
            "folio_forge",
            "mesh_marshal",
            "cipher_crest",
            "vm_vanguard",
        ):
            legacy_dir = plugins_dir / legacy_name
            if legacy_dir.exists() and legacy_dir.is_dir():
                shutil.rmtree(legacy_dir)
                removed_legacy.append(str(legacy_dir))

    cfg = load_config(home)
    cfg_path = save_config(cfg, home)

    return {
        "installed": True,
        "owner": "tanukura-bento-suite",
        "target_version": mode,
        "scope": "project" if proj_dir is not None else "user",
        "project_trusted": project_trusted,
        "bento_suite_src": bento_src,
        "tanukura_tui_src": tui_src,
        "tools_root": str(resolved_tools_root),
        "plugin_dir": str(tanukura_plugin_dir),
        "config_path": str(cfg_path),
        "removed_legacy_bridges": removed_legacy,
        "removed_uc_files": removed_uc_files,
        "removed_mcp_duplicate": removed_mcp_duplicate,
        "uc_sync": uc_result,
    }
