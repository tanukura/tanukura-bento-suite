"""Universal durable installer (`bento install`) across Code Puppy & MCP AI coding harnesses.

Supported harnesses (`ALL_HARNESS_IDS`):
- `code-puppy`  : Native `/tanukura` (`/t`, `/狸`) TUI plugin + ABI-isolated tools + UC `bento.*` wrappers
- `antigravity` : `~/.gemini/config/mcp_config.json` + `~/.gemini/config/skills/tanukura-bento/SKILL.md`
- `gemini-cli`  : `~/.gemini/settings.json` (`mcpServers.tanukura-bento`)
- `claude-code` : `~/.claude.json` (`mcpServers.tanukura-bento`) + `~/.claude/commands/{tanukura,t}.md`
- `cursor`      : `~/.cursor/mcp.json` (`mcpServers.tanukura-bento`) + `~/.cursor/skills/tanukura-bento/SKILL.md`
- `opencode`    : `~/.config/opencode/opencode.jsonc` (`mcp.tanukura-bento` with JSONC trailing-comma support)
- `codex`       : `~/.codex/config.toml` (`[mcp_servers.tanukura_bento]`) + `~/.codex/skills/tanukura-bento/SKILL.md`
- `windsurf`    : `~/.codeium/windsurf/mcp_config.json` (`mcpServers.tanukura-bento`)

All harness integrations read the exact same Tanukura · Bento loadout (`bento tui`), and run tools
inside the dedicated Tanukura Runtime Python process so host Python upgrades never break `.pyd` wheels.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tanukura_bento.code_puppy.catalog import (
    CARTRIDGES,
    canonical_loadout_path,
    detect_code_puppy_target_version,
    get_bento_suite_root,
    get_monorepo_root,
    load_config,
    save_config,
)
from tanukura_bento.code_puppy.plugin import _remove_tanukura_from_mcp_store, install_into_code_puppy
from tanukura_bento.manifest import BENTO_VERSION, get_bento_home
from tanukura_bento.pup_alias import install_pup_alias
from tanukura_bento.runtime import (
    discover_runtime_python,
    installation_metadata_path,
)
from tanukura_bento.storage.atomic import atomic_write_text

MCP_SERVER_KEY = "tanukura-bento"
CODEX_MCP_TABLE = "mcp_servers.tanukura_bento"

ALL_HARNESS_IDS: tuple[str, ...] = (
    "code-puppy",
    "antigravity",
    "gemini-cli",
    "claude-code",
    "cursor",
    "opencode",
    "codex",
    "windsurf",
)


@dataclass(frozen=True)
class HarnessPaths:
    """Resolved config and skill/command file locations for a single harness."""

    harness_id: str
    display_name: str
    root_dir: Path
    config_file: Path
    skill_or_cmd_files: tuple[Path, ...]
    detected: bool


# ---------------------------------------------------------------------------
# Tolerant JSON / JSONC & Atomic File Helpers
# ---------------------------------------------------------------------------


def strip_jsonc_comments_and_trailing_commas(text: str) -> str:
    """Parse-safe normalizer for JSONC files (preserves strings containing `//` or `/*` such as URLs!)."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_str = False
    esc = False

    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            i += 1
            continue

        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue

        # Line comment `// ...`
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] not in ("\n", "\r"):
                i += 1
            continue

        # Block comment `/* ... */`
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue

        out.append(ch)
        i += 1

    no_comments = "".join(out)

    # Second pass: strip trailing commas before `}` or `]` outside strings
    cleaned: list[str] = []
    j = 0
    m = len(no_comments)
    in_s2 = False
    esc2 = False
    while j < m:
        c = no_comments[j]
        if in_s2:
            cleaned.append(c)
            if esc2:
                esc2 = False
            elif c == "\\":
                esc2 = True
            elif c == '"':
                in_s2 = False
            j += 1
            continue
        if c == '"':
            in_s2 = True
            cleaned.append(c)
            j += 1
            continue
        if c == ",":
            k = j + 1
            while k < m and no_comments[k] in (" ", "\t", "\r", "\n"):
                k += 1
            if k < m and no_comments[k] in ("}", "]"):
                j += 1
                continue
        cleaned.append(c)
        j += 1

    return "".join(cleaned)


def load_json_or_jsonc_file(path: Path) -> dict[str, Any]:
    """Read a JSON or JSONC file safely (returning `{}` for missing or 0-byte empty files)."""
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8-sig")
    if not raw.strip():
        return {}
    normalized = strip_jsonc_comments_and_trailing_commas(raw)
    if not normalized.strip():
        return {}
    parsed = json.loads(normalized)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected top-level JSON object in {path}, got {type(parsed).__name__}")
    return parsed


def _atomic_write_text(path: Path, content: str, *, create_backup_once: bool = True) -> None:
    """Atomically write `content` to `path`, creating a one-time `.tanukura.bak` if modifying existing content."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if create_backup_once and path.exists():
        existing = path.read_text(encoding="utf-8", errors="replace")
        bak = path.with_name(f"{path.name}.tanukura.bak")
        if existing.strip() and not bak.exists():
            atomic_write_text(bak, existing)
    atomic_write_text(path, content)


# ---------------------------------------------------------------------------
# Self-Healing `bento_mcp_entry.py` Bootstrap & CLI Shims
# ---------------------------------------------------------------------------


def _build_mcp_bootstrap_source() -> str:
    return '''#!/usr/bin/env python3
"""Self-healing Tanukura · Bento MCP launcher shim (`bento install`).

Resolves workspace paths from `../installation.json`, self-heals via `uv` or sibling `.venv`
if the host Python environment ever changes, and runs `tanukura_bento.mcp_server`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


def _find_venv_python(venv_dir: Path) -> Path | None:
    candidates = (
        [venv_dir / "Scripts" / "python.exe", venv_dir / "bin" / "python"]
        if os.name == "nt"
        else [venv_dir / "bin" / "python", venv_dir / "Scripts" / "python.exe"]
    )
    for c in candidates:
        if c.exists():
            return c.resolve()
    return None


def _read_meta() -> dict:
    meta_file = Path(__file__).resolve().parent.parent / "installation.json"
    if not meta_file.exists():
        return {}
    try:
        return json.loads(meta_file.read_text(encoding="utf-8"))
    except Exception:
        return {}


def main() -> int:
    meta = _read_meta()
    bento_root = Path(os.environ.get("TANUKURA_BENTO_ROOT") or meta.get("bento_suite_root") or "")
    tools_root = Path(os.environ.get("TANUKURA_TOOLS_ROOT") or meta.get("tools_root") or "")

    # If invoked under an unexpected system Python lacking dependencies, re-exec into the dedicated runtime venv!
    if not os.environ.get("_TANUKURA_MCP_REEXEC"):
        preferred_py = (
            _find_venv_python(tools_root / ".venv")
            or _find_venv_python(bento_root / ".venv")
        )
        cur_py = Path(sys.executable).resolve()
        if preferred_py is not None and preferred_py != cur_py:
            env = dict(os.environ)
            env["_TANUKURA_MCP_REEXEC"] = "1"
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            proc = subprocess.run([str(preferred_py), str(Path(__file__).resolve()), *sys.argv[1:]], env=env)
            return int(proc.returncode)

        if preferred_py is None and tools_root.exists():
            uv_bin = shutil.which("uv")
            if uv_bin:
                env = dict(os.environ)
                env["_TANUKURA_MCP_REEXEC"] = "1"
                env["PYTHONUTF8"] = "1"
                proc = subprocess.run(
                    [uv_bin, "run", "--directory", str(tools_root), "python", str(Path(__file__).resolve()), *sys.argv[1:]],
                    env=env,
                )
                return int(proc.returncode)

    if bento_root.exists():
        b_src = str((bento_root / "src").resolve())
        if b_src not in sys.path:
            sys.path.insert(0, b_src)
    if tools_root.exists():
        os.environ.setdefault("TANUKURA_TOOLS_ROOT", str(tools_root.resolve()))
        for child in sorted(tools_root.iterdir()):
            c_src = child / "src"
            if child.is_dir() and c_src.exists():
                s = str(c_src.resolve())
                if s not in sys.path:
                    sys.path.insert(0, s)

    from tanukura_bento.mcp_server import run_stdio_mcp_server

    cp_only = "--control-plane-only" in sys.argv[1:]
    return run_stdio_mcp_server(control_plane_only=cp_only)


if __name__ == "__main__":
    raise SystemExit(main())
'''


def write_bento_runtime_shims(
    *,
    bento_home: Path | None = None,
    bento_root: Path | None = None,
    tools_root: Path | None = None,
) -> dict[str, Any]:
    """Write `installation.json`, `bin/bento_mcp_entry.py`, `bin/bento-mcp.cmd`, and `bin/bento-mcp`."""
    home = (bento_home or get_bento_home()).resolve()
    b_root = (bento_root or get_bento_suite_root()).resolve()
    t_root = (tools_root or get_monorepo_root()).resolve()
    tui_root = (b_root.parent / "tanukura-tui").resolve()

    rt = discover_runtime_python(bento_root=b_root, tools_root=t_root)
    py_exe = str(rt["python_executable"])

    bin_dir = home / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)

    entry_py = bin_dir / "bento_mcp_entry.py"
    _atomic_write_text(entry_py, _build_mcp_bootstrap_source(), create_backup_once=False)

    tui_cmd = bin_dir / "bento-tui.cmd"
    dash_cmd = bin_dir / "bento-dash.cmd"
    mcp_cmd = bin_dir / "bento-mcp.cmd"
    _atomic_write_text(
        mcp_cmd,
        f'@echo off\r\n"{py_exe}" "{entry_py}" %*\r\n',
        create_backup_once=False,
    )
    _atomic_write_text(
        tui_cmd,
        f'@echo off\r\nset "PYTHONPATH={tui_root / "src"};{b_root / "src"};%PYTHONPATH%"\r\n"{py_exe}" -c "from tanukura_bento.code_puppy.tui import run_standalone_tui; run_standalone_tui()" %*\r\n',
        create_backup_once=False,
    )
    _atomic_write_text(
        dash_cmd,
        f'@echo off\r\nset "PYTHONPATH={tui_root / "src"};{b_root / "src"};%PYTHONPATH%"\r\n"{py_exe}" -c "from tanukura_bento.code_puppy.dashboard import run_code_puppy_dashboard; run_code_puppy_dashboard(use_terminal_session=True)" %*\r\n',
        create_backup_once=False,
    )

    mcp_sh = bin_dir / "bento-mcp"
    _atomic_write_text(
        mcp_sh,
        f'#!/usr/bin/env sh\nexec "{py_exe}" "{entry_py}" "$@"\n',
        create_backup_once=False,
    )
    with os.scandir(bin_dir):
        pass
    try:
        mcp_sh.chmod(mcp_sh.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        entry_py.chmod(entry_py.stat().st_mode | stat.S_IXUSR)
    except OSError:
        pass

    meta = {
        "version": BENTO_VERSION,
        "installed_at": dt.datetime.now(dt.UTC).isoformat(),
        "bento_suite_root": str(b_root),
        "tanukura_tui_root": str(tui_root),
        "tools_root": str(t_root),
        "runtime_python": py_exe,
        "runtime_source": rt["source"],
        "runtime_abi": rt["runtime_abi"],
        "mcp_entry_script": str(entry_py),
        "mcp_cmd_shim": str(mcp_cmd),
        "tui_cmd_shim": str(tui_cmd),
        "dash_cmd_shim": str(dash_cmd),
        "pup_shim": install_pup_shim(bento_home=home, bento_root=b_root),
        "pup_alias": install_pup_alias(),
    }
    meta_path = installation_metadata_path(home)
    _atomic_write_text(meta_path, json.dumps(meta, indent=2) + "\n", create_backup_once=False)
    return meta


def _uv_tool_dir() -> Path | None:
    """Where `uv tool` keeps its venvs, asked from uv itself so it honours `UV_TOOL_DIR`."""
    override = os.environ.get("UV_TOOL_DIR")
    if override:
        return Path(override)
    try:
        done = subprocess.run(
            ["uv", "tool", "dir"], capture_output=True, text=True, timeout=15, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = done.stdout.strip()
    return Path(text) if done.returncode == 0 and text else None


def _find_code_puppy_python() -> Path | None:
    """The interpreter behind the `pup` shim, if Code Puppy is installed.

    uv puts the `pup` shim in `~/.local/bin` and the venv under `uv tool dir`, so the
    interpreter is either a sibling of the shim or `code-puppy`'s own venv python.
    """
    pup = shutil.which("pup")
    if not pup:
        return None
    sibling = Path(pup).resolve().parent / ("python.exe" if os.name == "nt" else "python")
    if sibling.exists():
        return sibling
    tool_dir = _uv_tool_dir()
    if tool_dir is None:
        return None
    venv = tool_dir / "code-puppy"
    for candidate in (venv / "Scripts" / "python.exe", venv / "bin" / "python"):
        if candidate.exists():
            return candidate
    return None


def _shim_dir(bento_home: Path) -> Path:
    """Next to `pup` when we may write there (so it lands on PATH), else the Bento bin."""
    pup = shutil.which("pup")
    if pup:
        candidate = Path(pup).resolve().parent
        if os.access(candidate, os.W_OK):
            return candidate
    return bento_home / "bin"


def install_pup_shim(
    *,
    bento_home: Path | None = None,
    bento_root: Path | None = None,
    bin_dir: Path | None = None,
) -> dict[str, Any]:
    """Write `tanukura-pup{,.cmd}`: Code Puppy with the Tanukura splash takeover.

    The shim runs `pup_entry.py` as a script with Code Puppy's own interpreter, so the
    splash is patched before Code Puppy's entry point builds it. Best effort: without
    Code Puppy there is nothing to wrap.
    """
    pup_python = _find_code_puppy_python()
    if pup_python is None:
        return {"installed": False, "reason": "Code Puppy (`pup`) not found on PATH"}

    home = (bento_home or get_bento_home()).resolve()
    b_root = (bento_root or get_bento_suite_root()).resolve()
    entry_py = b_root / "src" / "tanukura_bento" / "code_puppy" / "pup_entry.py"
    target = (bin_dir or _shim_dir(home)).resolve()
    target.mkdir(parents=True, exist_ok=True)

    cmd_shim = target / "tanukura-pup.cmd"
    _atomic_write_text(
        cmd_shim,
        f'@echo off\r\n"{pup_python}" "{entry_py}" %*\r\n',
        create_backup_once=False,
    )
    sh_shim = target / "tanukura-pup"
    _atomic_write_text(
        sh_shim,
        f'#!/usr/bin/env sh\nexec "{pup_python}" "{entry_py}" "$@"\n',
        create_backup_once=False,
    )
    try:
        sh_shim.chmod(sh_shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass

    return {
        "installed": True,
        "code_puppy_python": str(pup_python),
        "entry_script": str(entry_py),
        "cmd_shim": str(cmd_shim),
        "sh_shim": str(sh_shim),
    }


# ---------------------------------------------------------------------------
# Skill & Slash Command Markdown Templates
# ---------------------------------------------------------------------------


def _build_skill_markdown(bento_root: Path) -> str:
    cartridge_bullets = "\n".join(
        f"- **`{c.id}`** (*{c.name}*): {c.domain} — {c.standards_summary}"
        for c in CARTRIDGES
    )
    return f"""---
name: tanukura-bento
description: >-
  Use when working with TTS Console Cartridges (ComfyUI, Forma-Forge, Samurai-Katana, Spark TP2, ROM Genie Cheat Codes),
  or with SVGs, raster images, WCAG/CSS/TUI layouts, audio/MIDI waveforms, wire schemas, PDF/Office documents,
  3D CAD/meshes, cryptographic envelopes, isolated MicroVMs, or Tanukura Bento tool packs and presets.
---

# 狸 Tanukura · Bento & TTS Console Guide

Tanukura has **two distinct cartridge layers** — do not confuse them:

## 1. TTS Console Cartridges (`[TTS]` Deck + `ROM GENIE` + `[EMULATOR]`)
Executable compute/application ROM recipes (`.cart.toml`) seated into the Tanukura Tensor System (`TTS`) console deck (e.g. **`COMFYUI`**, **`FORMA-FORGE`**, **`SAMURAI-KATANA`**, **`DSF-V4.1-1017 x2 (GB10)`**, **`EASEL-COMFYUI`**, plus custom blasted carts), each paired with a permanently seated **ROM Genie** (workflow/template Cheat Codes `XXXX-XXXX`, model manifests, and local HTTP/API endpoints):
- Call `tanukura_bento_loadout(action="tts_status")` or `action="tts_list"` to inspect the live seated TTS Console Cartridge, power state, active ROM Genie Cheat Code, and available TTS carts.
- Call `tanukura_bento_loadout(action="comfyui_status")` or load capability **`comfyui-studio`** (`comfyui_status`, `comfyui_active_workflow`, `comfyui_generate`, `comfyui_run_workflow`, `comfyui_list_outputs`, `comfyui_view_output`, `comfyui_install_nodes`) to generate on the ComfyUI cart and pop open the TUI Output Viewer.
- Call `tanukura_bento_loadout(action="guidance")` for the full live Tanukura architecture & cartridge taxonomy.

## 2. Bento MCP Tool Packs (`enabled_cartridges` Loadout)
Only Bento tool packs enabled in the user's Bento TUI (`uv run --directory "{bento_root}" bento tui`) are loaded into MCP `tools/list` to keep LLM token usage lean:
- Call `tanukura_bento_loadout(action="status")` to check BOTH live TTS Console Cartridges and active Bento tool packs/presets.
- Call `tanukura_bento_loadout(action="apply_preset", target="visual" | "minimal" | "full")` or `action="enable" | "disable"` when the user asks to change Bento tool pack loadouts.

### Available Bento MCP Tool Packs

{cartridge_bullets}
"""


def _build_claude_slash_command_markdown(bento_root: Path) -> str:
    return f"""---
description: 狸 Tanukura · Bento Suite — inspect status, switch cartridge presets, or run studio tools
argument-hint: [status | list_presets | preset <name> | enable <cartridge> | disable <cartridge>]
---

Use the `tanukura_bento_loadout` MCP tool from the `tanukura-bento` server to fulfill `$ARGUMENTS` (defaulting to `action="status"` if no arguments were passed).

Remind the user they can also launch the interactive full-screen **狸 Tanukura · Bento Control Center TUI** in any terminal with:
`uv run --directory "{bento_root}" bento tui`
"""


# ---------------------------------------------------------------------------
# Harness Discovery & Per-Harness Config Updaters
# ---------------------------------------------------------------------------


def resolve_harness_paths(
    user_home: Path | None = None,
    *,
    puppy_home: Path | None = None,
) -> dict[str, HarnessPaths]:
    """Resolve standard configuration paths & detection flags across all 8 supported harnesses."""
    home = (user_home or Path.home()).resolve()
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    default_cp = (Path(xdg_cfg) / "code_puppy") if (xdg_cfg and user_home is None) else (home / ".code_puppy")
    cp_root = (puppy_home or default_cp).resolve()

    appdata = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
    opencode_dir = home / ".config" / "opencode"
    if not opencode_dir.exists() and os.name == "nt" and (appdata / "opencode").exists():
        opencode_dir = appdata / "opencode"
    opencode_cfg = (
        opencode_dir / "opencode.jsonc"
        if (opencode_dir / "opencode.jsonc").exists() or not (opencode_dir / "opencode.json").exists()
        else opencode_dir / "opencode.json"
    )

    gemini_root = home / ".gemini"
    agy_root = gemini_root / "config"
    claude_dir = home / ".claude"
    cursor_dir = home / ".cursor"
    codex_dir = home / ".codex"
    windsurf_dir = home / ".codeium" / "windsurf"

    cp_mode = detect_code_puppy_target_version(cp_root, inspect_existing=True)
    cp_config_file = (
        cp_root / "plugins" / "tanukura" / "__init__.py"
        if cp_mode == "1.0"
        else cp_root / "plugins" / "tanukura" / "register_callbacks.py"
    )

    return {
        "code-puppy": HarnessPaths(
            harness_id="code-puppy",
            display_name="Code Puppy (`pup` 1.0 & `code-puppy` 0.0.x)",
            root_dir=cp_root,
            config_file=cp_config_file,
            skill_or_cmd_files=(),
            detected=(
                cp_root.exists()
                or shutil.which("pup") is not None
                or shutil.which("code-puppy") is not None
            ),
        ),
        "antigravity": HarnessPaths(
            harness_id="antigravity",
            display_name="Google Antigravity",
            root_dir=agy_root,
            config_file=agy_root / "mcp_config.json",
            skill_or_cmd_files=(agy_root / "skills" / "tanukura-bento" / "SKILL.md",),
            detected=agy_root.exists() or (gemini_root / "antigravity-cli").exists() or (gemini_root / "antigravity").exists(),
        ),
        "gemini-cli": HarnessPaths(
            harness_id="gemini-cli",
            display_name="Gemini CLI",
            root_dir=gemini_root,
            config_file=gemini_root / "settings.json",
            skill_or_cmd_files=(),
            detected=(gemini_root / "settings.json").exists() or shutil.which("gemini") is not None,
        ),
        "claude-code": HarnessPaths(
            harness_id="claude-code",
            display_name="Claude Code",
            root_dir=claude_dir,
            config_file=home / ".claude.json",
            skill_or_cmd_files=(
                claude_dir / "commands" / "tanukura.md",
                claude_dir / "commands" / "t.md",
            ),
            detected=claude_dir.exists() or (home / ".claude.json").exists() or shutil.which("claude") is not None,
        ),
        "cursor": HarnessPaths(
            harness_id="cursor",
            display_name="Cursor",
            root_dir=cursor_dir,
            config_file=cursor_dir / "mcp.json",
            skill_or_cmd_files=(cursor_dir / "skills" / "tanukura-bento" / "SKILL.md",),
            detected=cursor_dir.exists() or shutil.which("cursor") is not None,
        ),
        "opencode": HarnessPaths(
            harness_id="opencode",
            display_name="OpenCode",
            root_dir=opencode_dir,
            config_file=opencode_cfg,
            skill_or_cmd_files=(),
            detected=opencode_dir.exists() or shutil.which("opencode") is not None,
        ),
        "codex": HarnessPaths(
            harness_id="codex",
            display_name="OpenAI Codex CLI",
            root_dir=codex_dir,
            config_file=codex_dir / "config.toml",
            skill_or_cmd_files=(codex_dir / "skills" / "tanukura-bento" / "SKILL.md",),
            detected=codex_dir.exists() or shutil.which("codex") is not None,
        ),
        "windsurf": HarnessPaths(
            harness_id="windsurf",
            display_name="Windsurf",
            root_dir=windsurf_dir,
            config_file=windsurf_dir / "mcp_config.json",
            skill_or_cmd_files=(),
            detected=windsurf_dir.exists(),
        ),
    }


def _standard_mcp_stdio_entry(py_exe: str, entry_py: str, *, include_type: bool = False) -> dict[str, Any]:
    node: dict[str, Any] = {}
    if include_type:
        node["type"] = "stdio"
    node["command"] = py_exe
    node["args"] = [entry_py]
    node["env"] = {"PYTHONUTF8": "1"}
    return node


def _upsert_mcp_servers_json(path: Path, server_entry: dict[str, Any]) -> None:
    doc = load_json_or_jsonc_file(path)
    mcp_servers = doc.get("mcpServers")
    if not isinstance(mcp_servers, dict):
        mcp_servers = {}
    mcp_servers[MCP_SERVER_KEY] = server_entry
    doc["mcpServers"] = mcp_servers
    _atomic_write_text(path, json.dumps(doc, indent=2) + "\n")


def _upsert_opencode_config(path: Path, py_exe: str, entry_py: str) -> None:
    doc = load_json_or_jsonc_file(path)
    if "$schema" not in doc:
        doc["$schema"] = "https://opencode.ai/config.json"
    mcp_map = doc.get("mcp")
    if not isinstance(mcp_map, dict):
        mcp_map = {}
    mcp_map[MCP_SERVER_KEY] = {
        "type": "local",
        "command": [py_exe, entry_py],
        "enabled": True,
        "environment": {"PYTHONUTF8": "1"},
    }
    doc["mcp"] = mcp_map
    _atomic_write_text(path, json.dumps(doc, indent=2) + "\n")


_CODEX_SECTION_RE = re.compile(
    r"(?ms)^\[mcp_servers\.tanukura_bento\]\s*\n.*?(?=^\[|\Z)"
)


def _upsert_codex_toml(path: Path, py_exe: str, entry_py: str) -> None:
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    py_escaped = json.dumps(py_exe)
    entry_escaped = json.dumps(entry_py)
    block = (
        f"[{CODEX_MCP_TABLE}]\n"
        f"command = {py_escaped}\n"
        f"args = [{entry_escaped}]\n"
        f'env = {{ PYTHONUTF8 = "1" }}\n'
    )
    if _CODEX_SECTION_RE.search(existing):
        updated = _CODEX_SECTION_RE.sub(block + "\n", existing)
    else:
        sep = "" if (not existing or existing.endswith("\n\n")) else ("\n" if existing.endswith("\n") else "\n\n")
        updated = f"{existing}{sep}{block}"
    _atomic_write_text(path, updated)


# ---------------------------------------------------------------------------
# Public Multi-Harness `install_into_harnesses` / `inspect` / `uninstall`
# ---------------------------------------------------------------------------


def _upsert_code_puppy_mcp_json(puppy_home: Path, py_exe: str, entry_py: str) -> Path:
    """Upsert `tanukura-bento` (--control-plane-only) into `~/.code_puppy/mcp.json` without touching sibling servers."""
    mcp_path = puppy_home / "mcp.json"
    doc = load_json_or_jsonc_file(mcp_path)
    servers = doc.get("servers")
    if not isinstance(servers, dict):
        servers = {}
        doc["servers"] = servers
    servers[MCP_SERVER_KEY] = {
        "description": (
            "Tanukura Bento & TTS Control Plane MCP: live TTS Console Cartridges & ROM Genie Cheat Codes "
            "(COMFYUI, FORMA-FORGE, SAMURAI-KATANA, Spark TP2), grouped tool manifest, canonical workflows, "
            "Rust repo-map, redacted key-keep OAuth status, Podman /sandbox, and Bento tool pack loadout control"
        ),
        "defer_loading": False,
        "type": "stdio",
        "command": py_exe,
        "args": [entry_py, "--control-plane-only"],
        "env": {
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
        },
    }
    _atomic_write_text(mcp_path, json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    return mcp_path


def install_into_harnesses(
    targets: Sequence[str] | None = None,
    *,
    user_home: Path | None = None,
    bento_home: Path | None = None,
    puppy_home: Path | None = None,
    bento_root: Path | None = None,
    tools_root: Path | None = None,
    sync_uc: bool = True,
    target_version: str = "auto",
) -> dict[str, Any]:
    """Install Tanukura · Bento across Code Puppy and MCP harnesses (`auto`, `all`, or explicit list)."""
    b_root = (bento_root or get_bento_suite_root()).resolve()
    t_root = (tools_root or get_monorepo_root()).resolve()

    shim_meta = write_bento_runtime_shims(
        bento_home=bento_home,
        bento_root=b_root,
        tools_root=t_root,
    )
    py_exe = shim_meta["runtime_python"]
    entry_py = shim_meta["mcp_entry_script"]

    # Ensure shared canonical loadout exists right away
    cfg = load_config(puppy_home)
    save_config(cfg, puppy_home)

    paths_map = resolve_harness_paths(user_home, puppy_home=puppy_home)

    requested = [t.strip().lower() for t in (targets or ["auto"]) if t.strip()]
    if not requested or requested == ["auto"]:
        selected_ids = [hid for hid, hp in paths_map.items() if hp.detected]
        if not selected_ids:
            selected_ids = ["code-puppy"]
    elif "all" in requested:
        selected_ids = list(ALL_HARNESS_IDS)
    else:
        unknown = [t for t in requested if t not in paths_map]
        if unknown:
            valid = ", ".join(["auto", "all", *ALL_HARNESS_IDS])
            raise ValueError(f"Unknown harness target(s): {', '.join(unknown)}. Valid targets: {valid}")
        selected_ids = list(dict.fromkeys(requested))

    skill_md = _build_skill_markdown(b_root)
    claude_cmd_md = _build_claude_slash_command_markdown(b_root)

    installed_reports: list[dict[str, Any]] = []

    for hid in selected_ids:
        hp = paths_map[hid]
        if hid == "code-puppy":
            cp_res = install_into_code_puppy(
                puppy_home=hp.root_dir,
                tools_root=t_root,
                sync_uc=sync_uc,
                clean_legacy_bridges=True,
                target_version=target_version,
            )
            cp_mode = str(cp_res.get("target_version", "1.0"))
            cp_mcp_file = _upsert_code_puppy_mcp_json(hp.root_dir, py_exe, entry_py)
            cp_cfg_file = (
                Path(cp_res["plugin_dir"]) / "__init__.py"
                if cp_mode == "1.0"
                else Path(cp_res["plugin_dir"]) / "register_callbacks.py"
            )
            mechanism = (
                "native-pax-plugin + control-plane-mcp + abi-worker"
                if cp_mode == "1.0"
                else "native-plugin + control-plane-mcp + abi-worker + uc-bento"
            )
            installed_reports.append(
                {
                    "harness": hid,
                    "display_name": hp.display_name,
                    "mechanism": mechanism,
                    "target_version": cp_mode,
                    "config_file": str(cp_cfg_file),
                    "extra_files": [cp_res["config_path"], str(cp_mcp_file)],
                    "uc_synced": cp_res.get("uc_sync", {}).get("installed_count", 0),
                }
            )
            continue

        if hid in ("antigravity", "gemini-cli", "cursor", "windsurf"):
            _upsert_mcp_servers_json(hp.config_file, _standard_mcp_stdio_entry(py_exe, entry_py))
        elif hid == "claude-code":
            _upsert_mcp_servers_json(hp.config_file, _standard_mcp_stdio_entry(py_exe, entry_py, include_type=True))
        elif hid == "opencode":
            _upsert_opencode_config(hp.config_file, py_exe, entry_py)
        elif hid == "codex":
            _upsert_codex_toml(hp.config_file, py_exe, entry_py)

        written_extras: list[str] = []
        for extra_file in hp.skill_or_cmd_files:
            body = claude_cmd_md if hid == "claude-code" else skill_md
            _atomic_write_text(extra_file, body, create_backup_once=False)
            written_extras.append(str(extra_file))

        installed_reports.append(
            {
                "harness": hid,
                "display_name": hp.display_name,
                "mechanism": "mcp-stdio + skill" if written_extras else "mcp-stdio",
                "config_file": str(hp.config_file),
                "extra_files": written_extras,
            }
        )

    return {
        "ok": True,
        "owner": "tanukura-bento-suite",
        "version": BENTO_VERSION,
        "runtime": {
            "python": py_exe,
            "abi": shim_meta["runtime_abi"],
            "source": shim_meta["runtime_source"],
            "mcp_entry": entry_py,
            "loadout_path": str(canonical_loadout_path() if puppy_home is None else (puppy_home / "tanukura" / "config.json")),
        },
        "installed_harnesses": installed_reports,
        "skipped_harnesses": [
            hid for hid in ALL_HARNESS_IDS if hid not in selected_ids
        ],
    }


def _code_puppy_plugin_dirs(puppy_home: Path, project_root: str | Path | None) -> list[Path]:
    """Where a Tanukura plugin can live: project scope first, then user scope."""
    dirs = [puppy_home / "plugins" / "tanukura"]
    if project_root is not None:
        dirs.insert(0, Path(project_root) / ".code_puppy" / "plugins" / "tanukura")
    return dirs


def _installed_plugin_dir(candidates: Sequence[Path]) -> Path | None:
    """The first plugin directory whose module actually references `tanukura_bento`."""
    for plugin_dir in candidates:
        reg_py = plugin_dir / "register_callbacks.py"
        init_py = plugin_dir / "__init__.py"
        try:
            if reg_py.is_file():
                if "tanukura_bento" in reg_py.read_text(encoding="utf-8"):
                    return plugin_dir
            elif init_py.is_file():
                txt = init_py.read_text(encoding="utf-8")
                if any(tok in txt for tok in ("TanukuraBentoPlugin", "TanukuraPlugin", "tanukura_bento")):
                    return plugin_dir
        except Exception:  # noqa: BLE001 - an unreadable plugin dir is simply not installed
            continue
    return None


def inspect_harness_installations(
    *,
    user_home: Path | None = None,
    puppy_home: Path | None = None,
    project_root: str | Path | None = None,
) -> dict[str, Any]:
    """Audit Python runtime ABI health and installation status across all 8 harnesses."""
    rt = discover_runtime_python()
    paths_map = resolve_harness_paths(user_home, puppy_home=puppy_home)
    statuses: list[dict[str, Any]] = []

    for hid in ALL_HARNESS_IDS:
        hp = paths_map[hid]
        configured = False
        if hid == "code-puppy":
            configured = _installed_plugin_dir(_code_puppy_plugin_dirs(hp.root_dir, project_root)) is not None
        elif hp.config_file.exists():
            try:
                if hid == "codex":
                    configured = f"[{CODEX_MCP_TABLE}]" in hp.config_file.read_text(encoding="utf-8")
                elif hid == "opencode":
                    doc = load_json_or_jsonc_file(hp.config_file)
                    configured = MCP_SERVER_KEY in (doc.get("mcp") or {})
                else:
                    doc = load_json_or_jsonc_file(hp.config_file)
                    configured = MCP_SERVER_KEY in (doc.get("mcpServers") or {})
            except Exception:
                configured = False

        statuses.append(
            {
                "harness": hid,
                "display_name": hp.display_name,
                "detected_on_system": hp.detected,
                "installed": configured,
                "config_file": str(hp.config_file),
            }
        )

    return {
        "runtime": rt,
        "harnesses": statuses,
    }


def _delete_tanukura_from_config_db(puppy_home: Path) -> bool:
    db_path = puppy_home / "config.db"
    if not db_path.is_file():
        return False
    with contextlib.suppress(Exception):
        from pydantic_ai_pax.config.settings_store import SettingsStore

        store = SettingsStore(db_path)
        if any(p.id == "tanukura" for p in store.plugins()):
            store.delete_plugin("tanukura")
            return True
        return False
    try:
        conn = sqlite3.connect(db_path, timeout=5)
        try:
            with conn:
                cur = conn.execute("DELETE FROM plugins WHERE id = ?", ("tanukura",))
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("DELETE FROM plugin_requirements WHERE id = ?", ("tanukura",))
                return cur.rowcount > 0
        finally:
            conn.close()
    except Exception:
        return False


def _revoke_approved_files(puppy_home: Path, paths: Sequence[Path]) -> list[str]:
    """Drop Code Puppy 1.0 SHA-256 approvals for plugin files that are being deleted."""
    db_path = puppy_home / "config.db"
    wanted = [str(p.resolve()) for p in paths]
    if not wanted or not db_path.is_file():
        return []
    store = None
    with contextlib.suppress(Exception):
        from pydantic_ai_pax.config.settings_store import SettingsStore

        store = SettingsStore(db_path)
    revoke = getattr(store, "revoke_files", None) if store is not None else None
    if revoke is not None:
        with contextlib.suppress(Exception):
            revoke(wanted)
            return wanted
    try:
        conn = sqlite3.connect(db_path, timeout=5)
        try:
            placeholders = ",".join("?" * len(wanted))
            with conn:
                cur = conn.execute(f"DELETE FROM approved_files WHERE path IN ({placeholders})", wanted)
                return wanted if cur.rowcount else []
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - a missing table means nothing was approved
        return []


def uninstall_from_harnesses(
    targets: Sequence[str] | None = None,
    *,
    user_home: Path | None = None,
    puppy_home: Path | None = None,
    project_root: str | Path | None = None,
) -> dict[str, Any]:
    """Cleanly remove `tanukura-bento` from specified (or all) harnesses without touching other settings.

    Pass ``project_root`` to also remove a project-scoped plugin
    (``<project>/.code_puppy/plugins/tanukura``) and the SHA-256 approval recorded for it.
    """
    paths_map = resolve_harness_paths(user_home, puppy_home=puppy_home)
    selected = (
        list(ALL_HARNESS_IDS) if not targets or "all" in targets else [t.lower() for t in targets if t.lower() in paths_map]
    )
    removed: list[str] = []
    removed_paths: list[str] = []
    revoked_approvals: list[str] = []

    for hid in selected:
        hp = paths_map[hid]
        if hid == "code-puppy":
            did_remove = False
            approved: list[Path] = []
            for plugin_dir in _code_puppy_plugin_dirs(hp.root_dir, project_root):
                if not plugin_dir.is_dir():
                    continue
                approved.extend(
                    p for p in (plugin_dir / "__init__.py", plugin_dir / "register_callbacks.py") if p.is_file()
                )
                shutil.rmtree(plugin_dir)
                removed_paths.append(str(plugin_dir))
                did_remove = True
            revoked_approvals.extend(_revoke_approved_files(hp.root_dir, approved))
            if _delete_tanukura_from_config_db(hp.root_dir):
                did_remove = True
            if _remove_tanukura_from_mcp_store(hp.root_dir):
                did_remove = True
            if did_remove:
                removed.append(hid)
            continue

        if hp.config_file.exists():
            if hid == "codex":
                txt = hp.config_file.read_text(encoding="utf-8")
                if _CODEX_SECTION_RE.search(txt):
                    _atomic_write_text(hp.config_file, _CODEX_SECTION_RE.sub("", txt), create_backup_once=False)
                    removed.append(hid)
            elif hid == "opencode":
                doc = load_json_or_jsonc_file(hp.config_file)
                if isinstance(doc.get("mcp"), dict) and MCP_SERVER_KEY in doc["mcp"]:
                    del doc["mcp"][MCP_SERVER_KEY]
                    _atomic_write_text(hp.config_file, json.dumps(doc, indent=2) + "\n", create_backup_once=False)
                    removed.append(hid)
            else:
                doc = load_json_or_jsonc_file(hp.config_file)
                if isinstance(doc.get("mcpServers"), dict) and MCP_SERVER_KEY in doc["mcpServers"]:
                    del doc["mcpServers"][MCP_SERVER_KEY]
                    _atomic_write_text(hp.config_file, json.dumps(doc, indent=2) + "\n", create_backup_once=False)
                    removed.append(hid)

        for extra_file in hp.skill_or_cmd_files:
            if extra_file.exists():
                extra_file.unlink()

    return {
        "ok": True,
        "removed_from": removed,
        "removed_paths": removed_paths,
        "revoked_approvals": revoked_approvals,
    }
