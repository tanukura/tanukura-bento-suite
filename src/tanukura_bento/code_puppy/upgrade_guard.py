"""Code Puppy 1.0 / `pydantic-ai-pax` Upgrade Guard, Seam Doctor, and Snapshot Vault.

Gives Tanukura a repeatable, one-command safety workflow around every Code Puppy upgrade:
1. `create_upgrade_snapshot()` — captures a SHA-256-verified backup of `~/.code_puppy` configs
   (using online `sqlite3.Connection.backup()` for `config.db`), Tanukura Bento state, PowerShell
   profiles, exact `code-puppy` venv package versions, Tanukura repo git SHAs, and a baseline
   10-seam compatibility probe + copy-paste rollback sheet.
2. `run_puppy_seam_check()` — probes all 10 integration seams directly inside `code-puppy`'s
   Python interpreter (launcher, Pax plugin API, Bento editor/LivePrompt takeover, splash takeover,
   banner takeover, status telemetry, Pax theme sync, SettingsStore/MCPStore/config.db,
   menu_session, and shims/plugin stub) with instant bypass env vars and fix hints for any drift.
3. `restore_upgrade_snapshot()` — verifies SHA-256 digests, saves a safety pre-restore copy of
   current configs, and restores backed-up Code Puppy + Tanukura configs cleanly.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from tanukura_bento.code_puppy.catalog import (
    get_bento_suite_root,
    get_monorepo_root,
    get_puppy_home,
)
from tanukura_bento.manifest import get_bento_home
from tanukura_bento.runtime import installation_metadata_path
from tanukura_bento.storage.atomic import atomic_write_text

__all__ = [
    "create_upgrade_snapshot",
    "discover_code_puppy_python",
    "format_seam_check_text",
    "format_snapshot_text",
    "handle_doctor_subcommand",
    "list_upgrade_snapshots",
    "restore_upgrade_snapshot",
    "run_puppy_seam_check",
]

_KEY_PACKAGES: tuple[str, ...] = (
    "code-puppy",
    "pydantic-ai-pax",
    "pydantic-ai-slim",
    "pydantic-ai",
    "pydantic",
    "mcp",
    "rich",
    "prompt-toolkit",
    "textual",
)

_TANUKURA_REPO_NAMES: tuple[str, ...] = (
    "tanukura-bento-suite",
    "tanukura-tui",
    "tanukura-tools",
    "tanukura-tensor",
    "tanukura-easel",
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _backup_sqlite(src: Path, dst: Path) -> None:
    """Safely snapshot a live SQLite database (WAL-safe via SQLite online backup API)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=5.0)
    try:
        dst_conn = sqlite3.connect(str(dst))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    finally:
        src_conn.close()


def _snapshots_root(bento_home: Path | None = None) -> Path:
    root = Path(bento_home) if bento_home is not None else get_bento_home()
    return root / "backups" / "code-puppy-upgrades"


def discover_code_puppy_python(bento_home: Path | None = None) -> Path | None:
    """Locate the Python interpreter hosting the installed `code-puppy` tool environment."""
    # 1. Recorded in Bento `installation.json`
    meta_file = (Path(bento_home) / "installation.json") if bento_home is not None else installation_metadata_path()
    if meta_file.is_file():
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            cand = str((meta.get("pup_shim") or {}).get("code_puppy_python") or "").strip()
            if cand and Path(cand).is_file():
                return Path(cand).resolve()
        except Exception:  # noqa: BLE001
            pass

    # 2. Standard `uv tool` install locations
    home = Path.home()
    candidates: list[Path] = []
    if os.name == "nt":
        appdata = Path(os.environ.get("APPDATA") or str(home / "AppData" / "Roaming"))
        candidates.extend(
            [
                appdata / "uv" / "tools" / "code-puppy" / "Scripts" / "python.exe",
                home / ".local" / "share" / "uv" / "tools" / "code-puppy" / "Scripts" / "python.exe",
            ]
        )
    else:
        xdg = Path(os.environ.get("XDG_DATA_HOME") or str(home / ".local" / "share"))
        candidates.append(xdg / "uv" / "tools" / "code-puppy" / "bin" / "python")

    for c in candidates:
        if c.is_file():
            return c.resolve()

    # 3. Parse `~/.local/bin/tanukura-pup.cmd` if present
    cmd_shim = home / ".local" / "bin" / "tanukura-pup.cmd"
    if cmd_shim.is_file():
        try:
            for line in cmd_shim.read_text(encoding="utf-8", errors="replace").splitlines():
                s = line.strip()
                if s.startswith('"') and "python" in s.lower():
                    exe = s.split('"', 2)[1]
                    if Path(exe).is_file():
                        return Path(exe).resolve()
        except Exception:  # noqa: BLE001
            pass

    return None


def _collect_repo_git_inventory() -> list[dict[str, Any]]:
    """Collect branch, short SHA, and dirty file counts across sibling Tanukura repos."""
    bento_root = get_bento_suite_root()
    parent = bento_root.parent
    out: list[dict[str, Any]] = []
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    for name in _TANUKURA_REPO_NAMES:
        repo_dir = parent / name
        if not (repo_dir / ".git").exists():
            continue
        try:
            br = subprocess.run(
                ["git", "-C", str(repo_dir), "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
                creationflags=creation,
            ).stdout.strip()
            sha = subprocess.run(
                ["git", "-C", str(repo_dir), "rev-parse", "--short", "HEAD"],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
                creationflags=creation,
            ).stdout.strip()
            porc = subprocess.run(
                ["git", "-C", str(repo_dir), "status", "--porcelain"],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
                creationflags=creation,
            ).stdout.splitlines()
            out.append(
                {
                    "repo": name,
                    "path": str(repo_dir),
                    "branch": br or "unknown",
                    "head": sha or "unknown",
                    "dirty_count": len([ln for ln in porc if ln.strip()]),
                }
            )
        except Exception:  # noqa: BLE001
            out.append({"repo": name, "path": str(repo_dir), "branch": "error", "head": "error", "dirty_count": -1})
    return out


def _powershell_profile_paths() -> list[Path]:
    if os.name != "nt":
        return []
    docs = Path.home() / "Documents"
    return [
        docs / "WindowsPowerShell" / "Microsoft.PowerShell_profile.ps1",
        docs / "PowerShell" / "Microsoft.PowerShell_profile.ps1",
    ]


# Inline probe executed inside `code-puppy`'s exact Python interpreter (read-only, zero side effects).
_REMOTE_SEAM_PROBE_CODE = r"""
import importlib
import importlib.metadata
import inspect
import json
import os
import sqlite3
import sys
from pathlib import Path

payload = json.loads(sys.argv[1])
bento_src = payload["bento_src"]
tui_src = payload["tui_src"]
puppy_home = Path(payload["puppy_home"])
bento_home = Path(payload["bento_home"])
tools_abi = tuple(payload["tools_abi"]) if payload.get("tools_abi") else None

for p in (tui_src, bento_src):
    if p and Path(p).is_dir() and p not in sys.path:
        sys.path.insert(0, p)

installed_pkgs = {}
for dist in importlib.metadata.distributions():
    name = (dist.metadata.get("Name") or "").strip().lower()
    if name:
        installed_pkgs[name] = dist.version

key_pkgs = {
    k: installed_pkgs.get(k)
    for k in (
        "code-puppy",
        "pydantic-ai-pax",
        "pydantic-ai-slim",
        "pydantic-ai",
        "pydantic",
        "mcp",
        "rich",
        "prompt-toolkit",
        "textual",
    )
    if k in installed_pkgs
}

seams = []

def add_seam(seam_id, status, detail, *, owner_file="", bypass_env="", fix_hint=""):
    seams.append({
        "id": seam_id,
        "status": status,
        "detail": detail,
        "owner_file": owner_file,
        "bypass_env": bypass_env,
        "fix_hint": fix_hint,
    })

# 1. Launcher & Python ABI
try:
    cp_main = importlib.import_module("code_puppy.main")
    entry = getattr(cp_main, "main_entry", None)
    cur_abi = tuple(sys.version_info[:2])
    if callable(entry):
        if tools_abi and cur_abi != tools_abi:
            add_seam(
                "launcher",
                "warn",
                f"code_puppy.main:main_entry OK, but Python ABI {cur_abi[0]}.{cur_abi[1]} != tanukura-tools ABI {tools_abi[0]}.{tools_abi[1]}",
                owner_file="tanukura_bento/code_puppy/pup_entry.py",
                fix_hint="Run `bento install --only code-puppy` (or rebuild tanukura-tools/.venv on matching Python) so C-extensions load in-process.",
            )
        else:
            add_seam(
                "launcher",
                "pass",
                f"Python {sys.version.split()[0]} (ABI {cur_abi[0]}.{cur_abi[1]}) · code_puppy.main:main_entry callable",
                owner_file="tanukura_bento/code_puppy/pup_entry.py",
            )
    else:
        add_seam(
            "launcher",
            "fail",
            "code_puppy.main.main_entry missing or not callable",
            owner_file="tanukura_bento/code_puppy/pup_entry.py",
            fix_hint="Update pup_entry.py entrypoint lookup to match new code_puppy CLI main function.",
        )
except Exception as exc:
    add_seam(
        "launcher",
        "fail",
        f"Failed to import code_puppy.main: {exc}",
        owner_file="tanukura_bento/code_puppy/pup_entry.py",
        fix_hint="Verify `uv tool list` has code-puppy installed and re-run `bento install --only code-puppy`.",
    )

# 2. Pax Plugin API + TanukuraBentoPlugin instantiation
try:
    from pydantic_ai import capabilities as pai_caps
    from pydantic_ai.capabilities import Hooks, Toolset
    from pydantic_ai.exceptions import SkipToolExecution
    from pydantic_ai.toolsets.function import FunctionToolset
    from pydantic_ai_pax.commands import Command
    from pydantic_ai_pax.plugins import Plugin, PluginHost, PluginScope
    from pydantic_ai_pax.plugins.menus import FieldRow, FieldSource, SettingsMenu

    cmd_sig = inspect.signature(Command)
    missing_cmd_fields = [k for k in ("name", "description", "handler", "complete", "during_turn", "during_turn_subcommands") if k not in cmd_sig.parameters]
    ts_sig = inspect.signature(Toolset)
    missing_ts_fields = [k for k in ("id", "description", "defer_loading") if k not in ts_sig.parameters]
    abs_cap = getattr(pai_caps, "AbstractCapability", None)

    from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin

    inst = TanukuraBentoPlugin(host=None)
    caps = inst.get_capabilities()
    cmds = inst.get_commands()
    cap_ids = [getattr(c, "id", type(c).__name__) for c in caps]
    cmd_names = [getattr(c, "name", "") for c in cmds]
    issues = []
    if missing_cmd_fields:
        issues.append(f"Command missing {missing_cmd_fields}")
    if missing_ts_fields:
        issues.append(f"Toolset missing {missing_ts_fields}")
    if abs_cap is None:
        issues.append("AbstractCapability absent")
    if issues:
        add_seam(
            "pax_plugin_api",
            "warn",
            "; ".join(issues) + f" (caps={len(caps)}, cmds={cmd_names})",
            owner_file="tanukura_bento/code_puppy/pax_plugin.py",
            fix_hint="Align pax_plugin.py Command/Toolset kwargs with upgraded pydantic-ai-pax.",
        )
    else:
        add_seam(
            "pax_plugin_api",
            "pass",
            f"Plugin/Command/Toolset/Hooks/AbstractCapability OK · {len(caps)} caps ({', '.join(cap_ids[:5])}) · cmds {cmd_names}",
            owner_file="tanukura_bento/code_puppy/pax_plugin.py",
        )
except Exception as exc:
    add_seam(
        "pax_plugin_api",
        "fail",
        f"Pax plugin API mismatch: {type(exc).__name__}: {exc}",
        owner_file="tanukura_bento/code_puppy/pax_plugin.py",
        fix_hint="Inspect breaking pydantic-ai / pydantic-ai-pax API change in pax_plugin.py.",
    )

# 3. Bento Editor / LivePrompt TUI Takeover (highest-risk seam!)
try:
    from pydantic_ai_pax.ui.prompt import terminal as pax_terminal
    from pydantic_ai_pax.ui.prompt.live_prompt import LivePrompt

    base = getattr(pax_terminal, "LivePrompt", LivePrompt)
    if not isinstance(base, type):
        add_seam(
            "bento_editor",
            "fail",
            f"pax_terminal.LivePrompt is {type(base).__name__}, expected class",
            owner_file="tanukura_bento/code_puppy/bento_editor.py",
            bypass_env="TANUKURA_NO_TUI_TAKEOVER=1",
            fix_hint="Set TANUKURA_NO_TUI_TAKEOVER=1 to launch immediately; adapt bento_editor.py to new LivePrompt factory.",
        )
    else:
        init_sig = inspect.signature(base.__init__)
        has_fs = "full_screen" in init_sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in init_sig.parameters.values()
        )
        req_methods = [m for m in ("tick", "feed", "frame") if not hasattr(base, m)]
        # Also inspect `PromptSurface` (`pydantic_ai_pax.ui.prompt.prompt_surface`) which owns `_paint` & `held`
        out_missing = []
        try:
            ps_mod = importlib.import_module("pydantic_ai_pax.ui.prompt.prompt_surface")
            surf = getattr(ps_mod, "PromptSurface", None)
            if isinstance(surf, type):
                for attr in ("_paint", "held"):
                    if not hasattr(surf, attr):
                        out_missing.append(f"PromptSurface.{attr}")
            else:
                out_missing.append("PromptSurface class")
        except Exception as ps_exc:
            out_missing.append(f"prompt_surface import ({ps_exc})")
        problems = []
        if not has_fs:
            problems.append("LivePrompt.__init__ missing full_screen kwarg")
        if req_methods:
            problems.append(f"LivePrompt missing methods: {req_methods}")
        if out_missing:
            problems.append(f"PromptSurface missing: {out_missing}")
        if problems:
            add_seam(
                "bento_editor",
                "fail" if (req_methods or out_missing) else "warn",
                "; ".join(problems),
                owner_file="tanukura_bento/code_puppy/bento_editor.py",
                bypass_env="TANUKURA_NO_TUI_TAKEOVER=1",
                fix_hint="Set $env:TANUKURA_NO_TUI_TAKEOVER='1' to keep coding while updating BentoEditorMixin hooks.",
            )
        else:
            add_seam(
                "bento_editor",
                "pass",
                f"LivePrompt (full_screen/tick/feed/frame) + PromptSurface (_paint/held) OK",
                owner_file="tanukura_bento/code_puppy/bento_editor.py",
                bypass_env="TANUKURA_NO_TUI_TAKEOVER=1",
            )
except Exception as exc:
    add_seam(
        "bento_editor",
        "fail",
        f"LivePrompt/terminal seam broken: {type(exc).__name__}: {exc}",
        owner_file="tanukura_bento/code_puppy/bento_editor.py",
        bypass_env="TANUKURA_NO_TUI_TAKEOVER=1",
        fix_hint="Set $env:TANUKURA_NO_TUI_TAKEOVER='1' to bypass split-pane takeover safely.",
    )

# 4. Splash Takeover
try:
    from code_puppy import colors as cp_colors
    from code_puppy import splash as cp_splash
    from code_puppy.splash import scenes as cp_scenes

    sp_cls = getattr(cp_splash, "Splash", None)
    missing_sp = []
    if not isinstance(sp_cls, type):
        missing_sp.append("Splash class")
    else:
        for attr in ("frame", "stop"):
            if not hasattr(sp_cls, attr):
                missing_sp.append(f"Splash.{attr}")
    if not hasattr(cp_scenes, "CAPTION_ROWS"):
        missing_sp.append("scenes.CAPTION_ROWS")
    if missing_sp:
        add_seam(
            "splash_takeover",
            "fail",
            f"Missing splash symbols: {', '.join(missing_sp)}",
            owner_file="tanukura_bento/code_puppy/splash_takeover.py",
            bypass_env="TANUKURA_NO_SPLASH_TAKEOVER=1",
            fix_hint="Set $env:TANUKURA_NO_SPLASH_TAKEOVER='1' (pup_entry auto-skips on error).",
        )
    else:
        add_seam(
            "splash_takeover",
            "pass",
            "code_puppy.splash.Splash (frame/stop) + scenes.CAPTION_ROWS + colors OK",
            owner_file="tanukura_bento/code_puppy/splash_takeover.py",
            bypass_env="TANUKURA_NO_SPLASH_TAKEOVER=1",
        )
except Exception as exc:
    add_seam(
        "splash_takeover",
        "fail",
        f"Splash module changed: {type(exc).__name__}: {exc}",
        owner_file="tanukura_bento/code_puppy/splash_takeover.py",
        bypass_env="TANUKURA_NO_SPLASH_TAKEOVER=1",
        fix_hint="Set $env:TANUKURA_NO_SPLASH_TAKEOVER='1' to use vanilla splash.",
    )

# 5. Banner Takeover
try:
    from code_puppy import branding as cp_branding

    if callable(getattr(cp_branding, "print_banner", None)):
        add_seam(
            "banner_takeover",
            "pass",
            "code_puppy.branding.print_banner callable",
            owner_file="tanukura_bento/code_puppy/banner_takeover.py",
            bypass_env="TANUKURA_NO_BANNER_TAKEOVER=1",
        )
    else:
        add_seam(
            "banner_takeover",
            "fail",
            "code_puppy.branding.print_banner missing",
            owner_file="tanukura_bento/code_puppy/banner_takeover.py",
            bypass_env="TANUKURA_NO_BANNER_TAKEOVER=1",
            fix_hint="Update banner_takeover.py to target new code_puppy banner symbol.",
        )
except Exception as exc:
    add_seam(
        "banner_takeover",
        "fail",
        f"code_puppy.branding unavailable: {type(exc).__name__}: {exc}",
        owner_file="tanukura_bento/code_puppy/banner_takeover.py",
        bypass_env="TANUKURA_NO_BANNER_TAKEOVER=1",
    )

# 6. Status Telemetry Seam
try:
    from pydantic_ai_pax.ui.rendering import status as pax_status

    sl = getattr(pax_status, "StatusLine", None)
    st = getattr(pax_status, "Status", None)
    if isinstance(sl, type) and callable(getattr(sl, "__init__", None)):
        add_seam(
            "status_telemetry",
            "pass",
            f"StatusLine.__init__ hookable (Status={st.__name__ if isinstance(st, type) else 'dynamic'})",
            owner_file="tanukura_bento/code_puppy/telemetry.py",
        )
    else:
        add_seam(
            "status_telemetry",
            "warn",
            "pydantic_ai_pax.ui.rendering.status.StatusLine missing (live token counter degraded)",
            owner_file="tanukura_bento/code_puppy/telemetry.py",
            fix_hint="Update install_status_telemetry() in telemetry.py for new StatusLine class.",
        )
except Exception as exc:
    add_seam(
        "status_telemetry",
        "warn",
        f"Status telemetry import changed: {type(exc).__name__}: {exc}",
        owner_file="tanukura_bento/code_puppy/telemetry.py",
    )

# 7. Pax Theme Sync Seam
try:
    pax_theme = importlib.import_module("pydantic_ai_pax.ui.rendering.theme")
    from tanukura_tui.pax import to_pax_palette

    spec = to_pax_palette()
    matched = sum(1 for k in (*spec.shades.keys(), *spec.roles.keys()) if hasattr(pax_theme, k))
    total = len(spec.shades) + len(spec.roles)
    if matched > 0:
        add_seam(
            "pax_theme",
            "pass",
            f"pydantic_ai_pax.ui.rendering.theme OK ({matched}/{total} palette symbols matched)",
            owner_file="tanukura_tui/pax.py",
        )
    else:
        add_seam(
            "pax_theme",
            "warn",
            f"Theme module loaded, but 0/{total} expected palette symbols matched",
            owner_file="tanukura_tui/pax.py",
            fix_hint="Update palette symbol map in tanukura_tui/pax.py.",
        )
except Exception as exc:
    add_seam(
        "pax_theme",
        "warn",
        f"Pax theme module unavailable: {type(exc).__name__}: {exc}",
        owner_file="tanukura_tui/pax.py",
    )

# 8. SettingsStore, MCPStore, config.db & mcp.json
try:
    from pydantic_ai_pax.config.settings_store import PluginSettings, SettingsStore
    from pydantic_ai_pax.mcp.store import MCPStore

    cfg_db = puppy_home / "config.db"
    mcp_json = puppy_home / "mcp.json"
    notes = []
    status = "pass"
    if cfg_db.is_file():
        conn = sqlite3.connect(f"file:{cfg_db}?mode=ro", uri=True, timeout=3.0)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "settings" in tables:
                cnt = conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0]
                notes.append(f"config.db ({cnt} settings)")
            else:
                status = "warn"
                notes.append("config.db missing settings table")
        finally:
            conn.close()
    else:
        status = "warn"
        notes.append("config.db absent")

    if mcp_json.is_file():
        mcp_data = json.loads(mcp_json.read_text(encoding="utf-8"))
        servers = list((mcp_data.get("servers") or mcp_data.get("mcpServers") or {}).keys())
        if "tanukura-bento" in servers:
            notes.append(f"mcp.json ({', '.join(servers)})")
        else:
            status = "warn"
            notes.append(f"mcp.json missing tanukura-bento (has: {servers})")
    else:
        status = "warn"
        notes.append("mcp.json absent")

    add_seam(
        "stores_and_mcp",
        status,
        "SettingsStore/MCPStore OK · " + " · ".join(notes),
        owner_file="tanukura_bento/code_puppy/plugin.py",
        fix_hint="Run `bento install --only code-puppy` or `bento puppy-doctor restore` if config/mcp drifted.",
    )
except Exception as exc:
    add_seam(
        "stores_and_mcp",
        "fail",
        f"Store/config seam failed: {type(exc).__name__}: {exc}",
        owner_file="tanukura_bento/code_puppy/plugin.py",
        fix_hint="Restore config.db/mcp.json from pre-upgrade snapshot or update SettingsStore imports.",
    )

# 9. Screen Hold / TUI Modal Handoff (`PromptSurface.held` for 1.0, or legacy 0.x `menu_session`)
try:
    from pydantic_ai_pax.ui.prompt.prompt_surface import PromptSurface

    held_fn = getattr(PromptSurface, "held", None)
    if callable(held_fn):
        add_seam(
            "screen_hold",
            "pass",
            "PromptSurface.held() available for clean Bento TUI modal handoff",
            owner_file="tanukura_bento/code_puppy/bento_editor.py",
        )
    else:
        add_seam(
            "screen_hold",
            "warn",
            "PromptSurface.held() missing (Bento modal overlays may not release Pax alt-screen cleanly)",
            owner_file="tanukura_bento/code_puppy/bento_editor.py",
            fix_hint="Update held_pax_screen() in bento_editor.py for new PromptSurface hold method.",
        )
except Exception as exc:
    add_seam(
        "screen_hold",
        "warn",
        f"PromptSurface screen-hold seam unavailable: {type(exc).__name__}: {exc}",
        owner_file="tanukura_bento/code_puppy/bento_editor.py",
    )

# 10. Installed Shims & Plugin Stub
try:
    plugin_stub = puppy_home / "plugins" / "tanukura" / "__init__.py"
    cmd_shim = Path.home() / ".local" / "bin" / ("tanukura-pup.cmd" if os.name == "nt" else "tanukura-pup")
    meta_file = bento_home / "installation.json"
    missing_items = []
    if not plugin_stub.is_file():
        missing_items.append(str(plugin_stub))
    if not cmd_shim.is_file():
        missing_items.append(str(cmd_shim))
    if not meta_file.is_file():
        missing_items.append(str(meta_file))
    if missing_items:
        add_seam(
            "shims_and_plugin",
            "fail",
            f"Missing installed wiring: {', '.join(missing_items)}",
            owner_file="tanukura_bento/installer.py",
            fix_hint="Run `bento install --only code-puppy` to regenerate plugin stub and tanukura-pup shim.",
        )
    else:
        add_seam(
            "shims_and_plugin",
            "pass",
            "plugin stub, tanukura-pup shim, and installation.json intact",
            owner_file="tanukura_bento/installer.py",
        )
except Exception as exc:
    add_seam(
        "shims_and_plugin",
        "fail",
        f"Shim verification error: {exc}",
        owner_file="tanukura_bento/installer.py",
    )

print(json.dumps({
    "ok": all(s["status"] != "fail" for s in seams),
    "python": sys.executable,
    "python_version": sys.version.split()[0],
    "python_abi": list(sys.version_info[:2]),
    "packages": key_pkgs,
    "all_packages": installed_pkgs,
    "seams": seams,
}))
"""


def _latest_snapshot_meta(bento_home: Path | None = None) -> dict[str, Any] | None:
    snaps = list_upgrade_snapshots(bento_home=bento_home)
    if not snaps:
        return None
    snap_json = Path(snaps[0]["path"]) / "snapshot.json"
    if not snap_json.is_file():
        return None
    try:
        return json.loads(snap_json.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _compute_version_deltas(
    current_pkgs: dict[str, str],
    baseline_pkgs: dict[str, str],
) -> list[dict[str, str]]:
    deltas: list[dict[str, str]] = []
    for k in _KEY_PACKAGES:
        before = baseline_pkgs.get(k)
        after = current_pkgs.get(k)
        if before != after and (before is not None or after is not None):
            deltas.append({"package": k, "before": before or "—", "after": after or "—"})
    return deltas


def run_puppy_seam_check(
    *,
    code_puppy_python: Path | str | None = None,
    puppy_home: Path | None = None,
    bento_home: Path | None = None,
    timeout: float = 25.0,
) -> dict[str, Any]:
    """Run the 10-seam compatibility probe inside `code-puppy`'s exact Python interpreter."""
    b_home = Path(bento_home) if bento_home is not None else get_bento_home()
    p_home = Path(puppy_home) if puppy_home is not None else get_puppy_home()
    cp_py = Path(code_puppy_python) if code_puppy_python is not None else discover_code_puppy_python(b_home)

    if cp_py is None or not cp_py.is_file():
        return {
            "ok": False,
            "error": "Could not locate `code-puppy` Python interpreter (is `code-puppy` installed via `uv tool`?).",
            "python": "",
            "packages": {},
            "seams": [],
            "summary": {"pass": 0, "warn": 0, "fail": 1},
        }

    bento_src = str((get_bento_suite_root() / "src").resolve())
    tui_src = str((get_bento_suite_root().parent / "tanukura-tui" / "src").resolve())

    tools_abi: list[int] | None = None
    meta_file = b_home / "installation.json"
    if meta_file.is_file():
        try:
            raw_abi = str(json.loads(meta_file.read_text(encoding="utf-8")).get("runtime_abi") or "")
            parts = raw_abi.split(".")
            if len(parts) == 2 and all(p.isdigit() for p in parts):
                tools_abi = [int(parts[0]), int(parts[1])]
        except Exception:  # noqa: BLE001
            pass

    probe_arg = json.dumps(
        {
            "bento_src": bento_src,
            "tui_src": tui_src,
            "puppy_home": str(p_home),
            "bento_home": str(b_home),
            "tools_abi": tools_abi,
        }
    )

    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [str(cp_py), "-c", _REMOTE_SEAM_PROBE_CODE, probe_arg],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout,
            check=False,
            creationflags=creation,
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": f"Failed to execute seam probe: {exc}",
            "python": str(cp_py),
            "packages": {},
            "seams": [],
            "summary": {"pass": 0, "warn": 0, "fail": 1},
        }

    if proc.returncode != 0 or not proc.stdout.strip():
        return {
            "ok": False,
            "error": (proc.stderr or proc.stdout or f"probe rc={proc.returncode}").strip()[:500],
            "python": str(cp_py),
            "packages": {},
            "seams": [],
            "summary": {"pass": 0, "warn": 0, "fail": 1},
        }

    last_line = proc.stdout.strip().splitlines()[-1]
    result = json.loads(last_line)
    seams = list(result.get("seams") or [])
    result["summary"] = {
        "pass": sum(1 for s in seams if s.get("status") == "pass"),
        "warn": sum(1 for s in seams if s.get("status") == "warn"),
        "fail": sum(1 for s in seams if s.get("status") == "fail"),
    }
    result["checked_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    result["repos"] = _collect_repo_git_inventory()

    # Diff against latest saved snapshot if present
    latest = _latest_snapshot_meta(b_home)
    if latest:
        base_pkgs = dict((latest.get("seam_baseline") or {}).get("packages") or {})
        result["baseline_snapshot_id"] = latest.get("snapshot_id", "")
        result["version_deltas"] = _compute_version_deltas(dict(result.get("packages") or {}), base_pkgs)
    else:
        result["baseline_snapshot_id"] = ""
        result["version_deltas"] = []

    return result


def create_upgrade_snapshot(
    *,
    bento_home: Path | None = None,
    puppy_home: Path | None = None,
    code_puppy_python: Path | str | None = None,
    label: str = "",
) -> dict[str, Any]:
    """Create a timestamped, SHA-256-verified pre-upgrade snapshot & rollback bundle."""
    b_home = Path(bento_home) if bento_home is not None else get_bento_home()
    p_home = Path(puppy_home) if puppy_home is not None else get_puppy_home()

    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    safe_lbl = "".join(ch if (ch.isalnum() or ch in "-_") else "-" for ch in label.strip())[:32].strip("-_")
    snap_id = f"puppy-upgrade-{stamp}" + (f"-{safe_lbl}" if safe_lbl else "")
    snap_dir = _snapshots_root(b_home) / snap_id
    files_dir = snap_dir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)

    backed_up: list[dict[str, Any]] = []

    def _copy_one(src: Path, rel_key: str, *, sqlite_mode: bool = False) -> None:
        if not src.is_file():
            return
        dst = files_dir / rel_key
        dst.parent.mkdir(parents=True, exist_ok=True)
        if sqlite_mode:
            _backup_sqlite(src, dst)
        else:
            shutil.copy2(src, dst)
        backed_up.append(
            {
                "rel_path": rel_key.replace("\\", "/"),
                "source_path": str(src),
                "size_bytes": dst.stat().st_size,
                "sha256": _sha256_file(dst),
                "sqlite": sqlite_mode,
            }
        )

    # 1. Code Puppy user state & wiring
    _copy_one(p_home / "config.db", "code_puppy/config.db", sqlite_mode=True)
    _copy_one(p_home / "mcp.json", "code_puppy/mcp.json")
    _copy_one(p_home / "tanukura" / "config.json", "code_puppy/tanukura/config.json")
    _copy_one(p_home / "plugins" / "tanukura" / "__init__.py", "code_puppy/plugins/tanukura/__init__.py")

    state_dir = p_home / "state" / "tanukura"
    if state_dir.is_dir():
        for item in sorted(state_dir.rglob("*")):
            if item.is_file() and item.stat().st_size <= 5 * 1024 * 1024:
                rel = item.relative_to(state_dir).as_posix()
                _copy_one(item, f"code_puppy/state/tanukura/{rel}")

    # 2. Bento home installation & loadout metadata
    _copy_one(b_home / "installation.json", "bento/installation.json")
    _copy_one(b_home / "loadout.json", "bento/loadout.json")
    _copy_one(b_home / "bin" / "bento_mcp_entry.py", "bento/bin/bento_mcp_entry.py")

    # 3. Shims & PowerShell profiles
    local_bin = Path.home() / ".local" / "bin"
    _copy_one(local_bin / "tanukura-pup.cmd", "shims/tanukura-pup.cmd")
    _copy_one(local_bin / "tanukura-pup", "shims/tanukura-pup")
    for idx, prof in enumerate(_powershell_profile_paths()):
        _copy_one(prof, f"profiles/pwsh_profile_{idx}.ps1")

    # 4. Run live baseline seam probe
    baseline = run_puppy_seam_check(
        code_puppy_python=code_puppy_python,
        puppy_home=p_home,
        bento_home=b_home,
    )
    cp_ver = str((baseline.get("packages") or {}).get("code-puppy") or "unknown")
    pax_ver = str((baseline.get("packages") or {}).get("pydantic-ai-pax") or "unknown")
    pai_ver = str((baseline.get("packages") or {}).get("pydantic-ai-slim") or "unknown")

    manifest: dict[str, Any] = {
        "schema": "tanukura.puppy_upgrade_snapshot/v1",
        "snapshot_id": snap_id,
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "label": label,
        "puppy_home": str(p_home),
        "bento_home": str(b_home),
        "bento_suite_root": str(get_bento_suite_root()),
        "monorepo_root": str(get_monorepo_root()),
        "code_puppy_version": cp_ver,
        "pydantic_ai_pax_version": pax_ver,
        "pydantic_ai_slim_version": pai_ver,
        "files": backed_up,
        "repos": _collect_repo_git_inventory(),
        "seam_baseline": baseline,
    }
    atomic_write_text(snap_dir / "snapshot.json", json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")

    # 5. Copy-paste rollback & fast-triage sheet
    rollback_txt = "\n".join(
        [
            f"# Tanukura · Code Puppy Pre-Upgrade Rollback Sheet ({snap_id})",
            f"Captured: {manifest['created_at']}",
            f"Baseline: code-puppy=={cp_ver} | pydantic-ai-pax=={pax_ver} | pydantic-ai-slim=={pai_ver}",
            "",
            "## 1. Immediately after upgrading Code Puppy, run:",
            f'  uv run --directory "{get_bento_suite_root()}" bento puppy-doctor check',
            "",
            "## 2. If a visual takeover seam breaks, launch immediately in safe bypass mode:",
            '  $env:TANUKURA_NO_TUI_TAKEOVER = "1"      # disable split-pane Bento editor only',
            '  $env:TANUKURA_NO_SPLASH_TAKEOVER = "1"   # disable custom splash only',
            '  $env:TANUKURA_NO_BANNER_TAKEOVER = "1"   # disable custom banner only',
            "  pup",
            "",
            "## 3. If Python ABI or plugin/MCP wiring drifted, re-sync:",
            f'  uv run --directory "{get_bento_suite_root()}" bento install --only code-puppy',
            "",
            "## 4. Full rollback to this exact baseline:",
            f"  uv tool install code-puppy=={cp_ver} --force",
            f'  uv run --directory "{get_bento_suite_root()}" bento puppy-doctor restore {snap_id}',
            "",
        ]
    )
    atomic_write_text(snap_dir / "ROLLBACK.txt", rollback_txt)

    return {
        "ok": True,
        "snapshot_id": snap_id,
        "snapshot_dir": str(snap_dir),
        "rollback_file": str(snap_dir / "ROLLBACK.txt"),
        "file_count": len(backed_up),
        "code_puppy_version": cp_ver,
        "pydantic_ai_pax_version": pax_ver,
        "pydantic_ai_slim_version": pai_ver,
        "seam_summary": baseline.get("summary") or {},
        "seam_ok": bool(baseline.get("ok")),
    }


def list_upgrade_snapshots(*, bento_home: Path | None = None) -> list[dict[str, Any]]:
    """Return saved Code Puppy upgrade snapshots sorted newest-first."""
    root = _snapshots_root(bento_home)
    if not root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for child in sorted(root.iterdir(), reverse=True):
        meta_p = child / "snapshot.json"
        if not child.is_dir() or not meta_p.is_file():
            continue
        try:
            m = json.loads(meta_p.read_text(encoding="utf-8"))
            out.append(
                {
                    "snapshot_id": str(m.get("snapshot_id") or child.name),
                    "created_at": str(m.get("created_at") or ""),
                    "code_puppy_version": str(m.get("code_puppy_version") or "?"),
                    "pydantic_ai_pax_version": str(m.get("pydantic_ai_pax_version") or "?"),
                    "file_count": len(m.get("files") or []),
                    "path": str(child),
                }
            )
        except Exception:  # noqa: BLE001
            continue
    return out


def restore_upgrade_snapshot(
    snapshot_ref: str,
    *,
    bento_home: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Verify SHA-256 checksums and restore backed-up Code Puppy + Tanukura configs from a snapshot."""
    b_home = Path(bento_home) if bento_home is not None else get_bento_home()
    cand = Path(snapshot_ref)
    if not cand.is_dir():
        cand = _snapshots_root(b_home) / snapshot_ref
    meta_p = cand / "snapshot.json"
    if not meta_p.is_file():
        return {"ok": False, "error": f"Snapshot not found: {snapshot_ref}"}

    manifest = json.loads(meta_p.read_text(encoding="utf-8"))
    files_dir = cand / "files"
    entries = list(manifest.get("files") or [])

    # 1. Verify every backed-up file SHA-256 BEFORE overwriting anything
    for entry in entries:
        src = files_dir / entry["rel_path"]
        if not src.is_file():
            return {"ok": False, "error": f"Snapshot file missing: {entry['rel_path']}"}
        actual = _sha256_file(src)
        if actual != entry.get("sha256"):
            return {
                "ok": False,
                "error": f"Checksum mismatch for {entry['rel_path']} (expected {entry.get('sha256')[:12]}, got {actual[:12]})",
            }

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "snapshot_id": manifest.get("snapshot_id"),
            "verified_files": len(entries),
            "targets": [e["source_path"] for e in entries],
        }

    # 2. Save quick safety copies of current live files before restoring
    pre_dir = _snapshots_root(b_home) / f"pre-restore-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}"
    restored: list[str] = []
    for entry in entries:
        src = files_dir / entry["rel_path"]
        dst = Path(entry["source_path"])
        if dst.is_file():
            saf = pre_dir / entry["rel_path"]
            saf.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dst, saf)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        restored.append(str(dst))

    return {
        "ok": True,
        "dry_run": False,
        "snapshot_id": manifest.get("snapshot_id"),
        "restored_count": len(restored),
        "pre_restore_backup": str(pre_dir),
        "code_puppy_version": manifest.get("code_puppy_version"),
    }


def format_seam_check_text(report: dict[str, Any]) -> str:
    """Format a `run_puppy_seam_check()` dict for terminal / `/t doctor` output."""
    if report.get("error"):
        return f"狸 Code Puppy Seam Doctor FAILED: {report['error']}"
    pkgs = report.get("packages") or {}
    summary = report.get("summary") or {}
    lines = [
        "狸 Tanukura · Code Puppy Upgrade Seam Doctor",
        f"  Python:   {report.get('python')} ({report.get('python_version')})",
        (
            f"  Packages: code-puppy {pkgs.get('code-puppy', '?')} · "
            f"pydantic-ai-pax {pkgs.get('pydantic-ai-pax', '?')} · "
            f"pydantic-ai-slim {pkgs.get('pydantic-ai-slim', '?')} · "
            f"mcp {pkgs.get('mcp', '?')}"
        ),
        f"  Summary:  {summary.get('pass', 0)} PASS · {summary.get('warn', 0)} WARN · {summary.get('fail', 0)} FAIL",
    ]
    deltas = report.get("version_deltas") or []
    if deltas:
        lines.append(f"  Version Changes vs {report.get('baseline_snapshot_id', 'baseline')}:")
        for d in deltas:
            lines.append(f"    • {d['package']}: {d['before']} -> {d['after']}")

    lines.append("")
    badge_map = {"pass": "✅ PASS", "warn": "⚠️ WARN", "fail": "❌ FAIL"}
    for s in report.get("seams") or []:
        st = badge_map.get(s.get("status", ""), s.get("status", "?"))
        lines.append(f"  {st:<8} {s['id']:<18} {s['detail']}")
        if s.get("status") != "pass":
            if s.get("owner_file"):
                lines.append(f"           file:   {s['owner_file']}")
            if s.get("bypass_env"):
                lines.append(f"           bypass: {s['bypass_env']}")
            if s.get("fix_hint"):
                lines.append(f"           fix:    {s['fix_hint']}")
    return "\n".join(lines)


def format_snapshot_text(res: dict[str, Any]) -> str:
    """Format a `create_upgrade_snapshot()` dict cleanly."""
    if not res.get("ok"):
        return f"狸 Snapshot failed: {res.get('error', 'unknown error')}"
    sm = res.get("seam_summary") or {}
    return "\n".join(
        [
            f"狸 Pre-Upgrade Snapshot Created: {res['snapshot_id']}",
            f"  Location: {res['snapshot_dir']}",
            f"  Baseline: code-puppy {res['code_puppy_version']} · pydantic-ai-pax {res['pydantic_ai_pax_version']} · pydantic-ai-slim {res['pydantic_ai_slim_version']}",
            f"  Files:    {res['file_count']} verified (SHA-256 + SQLite online backup)",
            f"  Seams:    {sm.get('pass', 0)} PASS · {sm.get('warn', 0)} WARN · {sm.get('fail', 0)} FAIL",
            f"  Rollback: {res['rollback_file']}",
        ]
    )


def handle_doctor_subcommand(args: Sequence[str], *, puppy_home: Path | None = None) -> str:
    """Handle `/t doctor [check|snapshot [label]|list|restore <id>]`."""
    tokens = [a.strip() for a in args if a.strip()]
    act = tokens[0].lower() if tokens else "check"
    if act in ("check", "seams", "status"):
        return format_seam_check_text(run_puppy_seam_check(puppy_home=puppy_home))
    if act in ("snapshot", "backup", "save"):
        label = tokens[1] if len(tokens) >= 2 else ""
        return format_snapshot_text(create_upgrade_snapshot(puppy_home=puppy_home, label=label))
    if act in ("list", "snapshots", "ls"):
        snaps = list_upgrade_snapshots()
        if not snaps:
            return "狸 No Code Puppy upgrade snapshots yet. Run `/t doctor snapshot` before upgrading."
        lines = [f"狸 Code Puppy Upgrade Snapshots ({len(snaps)}):"]
        for s in snaps[:10]:
            lines.append(
                f"  • {s['snapshot_id']}  (code-puppy {s['code_puppy_version']} · pax {s['pydantic_ai_pax_version']} · {s['file_count']} files)"
            )
        return "\n".join(lines)
    if act == "restore":
        if len(tokens) < 2:
            return "Usage: /t doctor restore <snapshot-id> [--dry-run]"
        dry = "--dry-run" in tokens[2:]
        res = restore_upgrade_snapshot(tokens[1], dry_run=dry)
        if not res.get("ok"):
            return f"狸 Restore failed: {res.get('error')}"
        if dry:
            return f"狸 Dry-run OK: verified {res['verified_files']} files in {res['snapshot_id']}."
        return (
            f"狸 Restored {res['restored_count']} files from {res['snapshot_id']} "
            f"(safety copy saved at {res['pre_restore_backup']})."
        )
    return "Usage: /t doctor [check | snapshot [label] | list | restore <snapshot-id> [--dry-run]]"
