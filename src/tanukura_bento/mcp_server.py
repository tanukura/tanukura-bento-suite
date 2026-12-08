"""Canonical `bento mcp` Server (Stdio + Streamable HTTP) with dynamic TUI Loadout hot-reload.

Capabilities:
- Speaks MCP `2025-03-26` and `2024-11-05` cleanly with zero external `mcp` SDK churn.
- Reads the exact same Tanukura · Bento TUI loadout (`load_config()`):
  - Exposes ONLY the tools belonging to currently `ENABLED` cartridges (+ 1 lightweight
    `tanukura_bento_loadout` control tool so any agent can inspect/switch presets on request).
  - Watches the loadout file on disk and pushes `notifications/tools/list_changed` +
    `notifications/prompts/list_changed` live whenever you hit `Space` or apply a Preset in `bento tui`!
- Preserves multimodal closed-loop visual feedback (`image/png` Base64 `ImageContent`) across
  Chroma Canon, Layout Lens, Sonic Synthesis, Folio Forge, Mesh Marshal, Cipher Crest & VM Vanguard.
- Supports both **Stdio** (`uv run bento mcp`) and **Streamable HTTP** (`POST /mcp` on Bento Hub `:8760/mcp`
  or `uv run bento mcp --transport http`).
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import secrets
import sys
import threading
from pathlib import Path
from typing import IO, Any

from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

from tanukura_bento.auth import require_bento_token
from tanukura_bento.code_puppy.catalog import (
    CARTRIDGE_BY_ID,
    CARTRIDGES,
    apply_loadout_preset,
    get_suite_token_summary,
    list_ordered_presets,
    load_cartridge_plugin_module,
    load_config,
    loadout_mtime_token,
    resolve_cartridge_id,
    set_cartridge_enabled,
)
from tanukura_bento.code_puppy.commands import dispatch_studio_subcommand
from tanukura_bento.fastapi_kit import (
    LOOPBACK_ORIGIN_REGEX,
    is_allowed_loopback_host,
    loopback_allowed_hosts,
    loopback_allowed_origins,
)
from tanukura_bento.manifest import BENTO_VERSION
from tanukura_bento.runtime import (
    RegisteredCartridgeTool,
    collect_all_cartridge_tools,
    discover_runtime_python,
    extract_tool_output_and_images,
    invoke_tool_via_isolated_worker,
)

SUPPORTED_MCP_VERSIONS: tuple[str, ...] = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_MCP_VERSION = "2025-03-26"
MAX_FRAME_BYTES = 16 * 1024 * 1024
BENTO_ERR_PROTOCOL_CORRUPTION = -32090

LOADOUT_META_TOOL_NAME = "tanukura_bento_loadout"
MCP_LOG_LEVELS: tuple[str, ...] = (
    "debug",
    "info",
    "notice",
    "warning",
    "error",
    "critical",
    "alert",
    "emergency",
)
_READ_ONLY_TOOL_TOKENS: tuple[str, ...] = (
    "inspect",
    "audit",
    "validate",
    "standards",
    "info",
    "list",
    "status",
    "diff",
    "contrast",
    "feedback",
    "heatmap",
    "verify",
    "digest",
    "ontology",
    "doctor",
    "query",
    "preview",
)
_DESTRUCTIVE_TOOL_TOKENS: tuple[str, ...] = (
    "delete",
    "destroy",
    "remove",
    "kill",
    "stop",
    "exec",
    "run",
    "reset",
    "wipe",
)


def _infer_tool_annotations(tool_name: str, cartridge_id: str) -> dict[str, Any]:
    """Derive MCP 2025-03-26+ `ToolAnnotations` conservatively from tool name & domain."""
    low = tool_name.lower()
    is_destructive = any(tok in low for tok in _DESTRUCTIVE_TOOL_TOKENS)
    is_read_only = (not is_destructive) and any(tok in low for tok in _READ_ONLY_TOOL_TOKENS)
    title = tool_name.replace("_", " ").title()
    return {
        "title": title,
        "readOnlyHint": is_read_only,
        "destructiveHint": is_destructive,
        "idempotentHint": is_read_only,
        "openWorldHint": cartridge_id == "vm-vanguard" and not is_read_only,
    }


def _protocol_error_obj(message: str, req_id: Any = None) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {
            "code": BENTO_ERR_PROTOCOL_CORRUPTION,
            "message": message,
            "data": {
                "error_code": "BENTO_ERR_PROTOCOL_CORRUPTION",
                "max_frame_bytes": MAX_FRAME_BYTES,
            },
        },
    }

_LOADOUT_META_TOOL_SCHEMA: dict[str, Any] = {
    "name": LOADOUT_META_TOOL_NAME,
    "title": "Tanukura · Bento & TTS Control Plane",
    "description": (
        "[Tanukura · Bento & TTS Control Plane] Inspect live TTS Console Cartridges & ROM Genie Cheat Codes "
        "(`tts_status`, `tts_list`, `comfyui_status`, `unsloth_status`, `guidance` — e.g. COMFYUI, UNSLOTH-FORGE, "
        "FORMA-FORGE, SAMURAI-KATANA, DSF-V4.1-1017 x2), skim the grouped Tanukura tool manifest (`manifest`), route canonical workflows "
        "(`workflows`, `workflow_next`), query the native Rust Python repo-map (`repo_map`), inspect redacted "
        "`key-keep` OAuth 2.0 connections (`oauth_providers`, `oauth_status`), run or inspect durable Podman "
        "`/sandbox` (`sandbox_doctor`, `sandbox_run`), and inspect/switch the 9 Bento MCP Tool Packs & presets "
        "(`status`, `apply_preset`, `enable`, `disable`). Note: TTS Console Cartridges (like COMFYUI) are "
        "SEPARATE from the 9 Bento MCP Tool Packs."
    ),
    "annotations": {
        "title": "Tanukura · Bento & TTS Control Plane",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "status",
                    "tts_status",
                    "tts_list",
                    "comfyui_status",
                    "unsloth_status",
                    "guidance",
                    "manifest",
                    "list_presets",
                    "apply_preset",
                    "enable",
                    "disable",
                    "doctor",
                    "workflows",
                    "workflow_next",
                    "repo_map",
                    "oauth_providers",
                    "oauth_status",
                    "oauth_discover",
                    "oauth_scopes",
                    "synergy_check",
                    "sandbox_doctor",
                    "sandbox_run",
                    "imre_run",
                    "imre_benchmark",
                    "api_scan",
                    "api_list",
                ],
                "description": (
                    "Operation to perform: `status` (both Bento MCP Tool Packs AND live TTS Console Cartridges), "
                    "`tts_status` (detailed live TTS Console Deck seated cart, power state, ROM Genie Cheat Code & "
                    "ComfyUI probe), `tts_list` (all installed .cart.toml TTS Console Cartridges), `comfyui_status` "
                    "(live ComfyUI worker/GUI status, active Cheat Code & comfy-cli status), `unsloth_status` "
                    "(UNSLOTH-FORGE Linux GPU runtime, centralized Model Vault HF models, active recipe & runs), `guidance` (canonical "
                    "Tanukura cartridge taxonomy), `imre_run` / `imre_benchmark` (AOT-compile & execute typed Python "
                    "algorithms at native -O3 speed via F:\\REPOS\\imre inside /sandbox with SHA-256 binary caching), "
                    "or Bento Tool Pack loadout / manifest / workflows / repo_map / OAuth / synergy / sandbox / API Atlas."
                ),
                "default": "status",
            },
            "target": {
                "type": "string",
                "description": (
                    "`skim`, `<group>`, `<subgroup>`, or `search:<keywords>` for `manifest`; "
                    "preset ID/name for `apply_preset` (`visual`, `minimal`, `full`); "
                    "cartridge ID/alias for `enable`/`disable`; "
                    "optional workflow ID for `workflows`; intent / `workflow:step:outcome` for `workflow_next`; "
                    "`<repo>` / `<repo>:<query>` / `<repo>:callers:<sym>` / `<repo>:audit` for `repo_map`; "
                    "optional provider ID for `oauth_status`/`oauth_scopes`; domain/URL for `oauth_discover`; "
                    "short description of a new tool/feature for `synergy_check`; "
                    "shell command string for `sandbox_run`; "
                    "host `.py` script path OR inline typed Python source for `imre_run`/`imre_benchmark`; "
                    "remote URL (`<url>` or `<api_id>=<url>`) for `api_scan`; or optional `<api_id>` for `api_list`."
                ),
            },
            "args": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional CLI argument list passed to the compiled binary for `imre_run` / `imre_benchmark`.",
            },
            "save": {
                "type": "boolean",
                "description": "For `oauth_discover`: set true to save the discovered provider into key-keep oauth_profiles.json.",
            },
            "provider_id": {
                "type": "string",
                "description": "Optional custom provider slug for `oauth_discover`.",
            },
            "scopes": {
                "type": "array",
                "items": {"type": "string"},
                "description": "For `oauth_scopes`: optional list of scopes to save for `target` provider (omit to read).",
            },
            "allow_localhost": {
                "type": "boolean",
                "description": "For `oauth_discover` / `api_scan`: allow loopback URLs in local dev/test environments.",
            },
        },
    },
}


class BentoMCPDispatcher:
    """Stateful JSON-RPC 2.0 MCP protocol dispatcher backed by live Tanukura · Bento loadout config."""

    def __init__(
        self,
        *,
        puppy_home: Path | None = None,
        control_plane_only: bool = False,
    ) -> None:
        self._puppy_home = puppy_home
        self._control_plane_only = bool(control_plane_only)
        self._all_tools_cache: dict[str, RegisteredCartridgeTool] | None = None
        self._lock = threading.Lock()
        self._log_level = "info"
        self._protocol_version = DEFAULT_MCP_VERSION

    def _all_tools(self) -> dict[str, RegisteredCartridgeTool]:
        with self._lock:
            if self._all_tools_cache is None:
                self._all_tools_cache = collect_all_cartridge_tools(
                    puppy_home=self._puppy_home,
                    only_enabled=False,
                )
            return self._all_tools_cache

    def active_tools_map(self) -> dict[str, RegisteredCartridgeTool]:
        """Return the subset of cartridge tools enabled right now in `load_config()`."""
        cfg = load_config(self._puppy_home)
        enabled_map = cfg.get("enabled_cartridges", {})
        all_t = self._all_tools()
        return {
            name: reg
            for name, reg in all_t.items()
            if enabled_map.get(reg.cartridge_id, CARTRIDGE_BY_ID[reg.cartridge_id].default_enabled)
        }

    def list_mcp_tools(self) -> list[dict[str, Any]]:
        """Build the MCP `tools/list` array (always-on control tool + enabled cartridges' tools)."""
        tools_list: list[dict[str, Any]] = [_LOADOUT_META_TOOL_SCHEMA]
        if self._control_plane_only:
            return tools_list
        for reg in self.active_tools_map().values():
            annotations = _infer_tool_annotations(reg.name, reg.cartridge_id)
            tools_list.append(
                {
                    "name": reg.name,
                    "title": annotations["title"],
                    "description": reg.description,
                    "inputSchema": reg.input_schema,
                    "annotations": annotations,
                }
            )
        return tools_list

    def _execute_loadout_meta_tool(self, arguments: dict[str, Any]) -> dict[str, Any]:
        action = str(arguments.get("action") or "status").strip().lower()
        target = str(arguments.get("target") or "").strip()

        if action == "tts_status":
            from tanukura_bento.code_puppy.guidance import get_tts_console_snapshot

            return get_tts_console_snapshot(probe_live=True)

        if action == "tts_list":
            from tanukura_bento.code_puppy.guidance import get_tts_console_snapshot

            snap = get_tts_console_snapshot(probe_live=False)
            return {
                "ok": True,
                "schema": "tanukura.tts_cartridges/v1",
                "seated_cartridge": snap.get("seated_cartridge"),
                "cartridges": snap.get("installed_tts_cartridges", []),
                "count": snap.get("installed_count", 0),
            }

        if action == "comfyui_status":
            from tanukura_bento.code_puppy.comfyui_bridge import get_comfyui_status

            return get_comfyui_status()

        if action == "unsloth_status":
            from tanukura_bento.code_puppy.unsloth_bridge import get_unsloth_status

            return get_unsloth_status(recipe=target)

        if action == "guidance":
            from tanukura_bento.code_puppy.guidance import explain_cartridge_taxonomy

            return explain_cartridge_taxonomy(puppy_home=self._puppy_home, probe_live=True)

        if action == "list_presets":
            return {
                "ok": True,
                "presets": list_ordered_presets(puppy_home=self._puppy_home),
            }

        if action == "apply_preset":
            if not target:
                return {"ok": False, "error": "Missing `target` preset ID (e.g. 'visual', 'minimal', 'full')."}
            try:
                res = apply_loadout_preset(target, puppy_home=self._puppy_home, reload_agent=False)
                summary = get_suite_token_summary(puppy_home=self._puppy_home)
                return {"ok": True, "applied_preset": res, "token_summary": summary}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        if action in ("enable", "disable"):
            cid = resolve_cartridge_id(target)
            if cid is None:
                from tanukura_bento.code_puppy.guidance import is_tts_console_cartridge_query

                valid = ", ".join(c.id for c in CARTRIDGES)
                tts_hit = is_tts_console_cartridge_query(target)
                if tts_hit is not None:
                    return {
                        "ok": False,
                        "error": (
                            f"`{target}` is a TTS Console Cartridge (compute/engine ROM seated in the [TTS] deck "
                            f"& enhanced by ROM Genie), NOT one of the 9 Bento MCP Tool Packs toggled by "
                            f"`enable`/`disable`. Use `action='tts_status'` or `action='comfyui_status'` to inspect "
                            f"it, load capability `comfyui-studio` to generate on ComfyUI, or seat/boot it in the "
                            f"[TTS] tab. Valid Bento Tool Pack IDs: {valid}"
                        ),
                        "matched_tts_cartridge": tts_hit,
                    }
                return {"ok": False, "error": f"Unknown Bento Tool Pack {target!r}. Valid IDs: {valid}"}
            enable_flag = action == "enable"
            set_cartridge_enabled(cid, enable_flag, puppy_home=self._puppy_home, reload_agent=False)
            summary = get_suite_token_summary(puppy_home=self._puppy_home)
            return {
                "ok": True,
                "cartridge": cid,
                "enabled": enable_flag,
                "token_summary": summary,
            }

        if action == "doctor":
            rt = discover_runtime_python()
            rt["total_registered_tools"] = len(self._all_tools())
            rt["active_mcp_tools"] = len(self.list_mcp_tools())
            return {"ok": True, "runtime": rt, "token_summary": get_suite_token_summary(puppy_home=self._puppy_home)}

        if action == "workflows":
            from tanukura_bento.code_puppy.workflows import export_workflow_manifest, get_workflow

            if target:
                wf_doc = get_workflow(target)
                if wf_doc is None:
                    return {"ok": False, "error": f"Unknown workflow {target!r}."}
                return {"ok": True, **wf_doc}
            return {"ok": True, **export_workflow_manifest()}

        if action == "workflow_next":
            from tanukura_bento.code_puppy.workflows import recommend_next_step

            return {"ok": True, "recommendation": recommend_next_step(target, resolve_code=True)}

        if action == "repo_map":
            from tanukura_bento.code_puppy.repo_map import (
                list_known_repos,
                map_audit,
                map_callers,
                map_overview,
                map_query,
            )

            if not target:
                return {"ok": True, "repos": list_known_repos()}
            try:
                if ":" in target:
                    repo_tok, rest_tok = target.split(":", 1)
                    rest_tok = rest_tok.strip()
                    if rest_tok.lower() == "audit":
                        return {"ok": True, **map_audit(repo_tok.strip())}
                    if rest_tok.lower().startswith("callers:"):
                        return {"ok": True, **map_callers(repo_tok.strip(), rest_tok.split(":", 1)[1].strip())}
                    return {"ok": True, **map_query(repo_tok.strip(), rest_tok)}
                return {"ok": True, **map_overview(target)}
            except (FileNotFoundError, RuntimeError) as exc:
                return {"ok": False, "error": str(exc)}

        if action == "oauth_providers":
            from tanukura_bento.code_puppy.oauth_command import list_oauth_providers

            return list_oauth_providers()

        if action == "oauth_status":
            from tanukura_bento.code_puppy.oauth_command import get_oauth_status

            return get_oauth_status(target)

        if action == "oauth_discover":
            from tanukura_bento.code_puppy.oauth_command import discover_oauth_endpoint

            if not target:
                return {"ok": False, "error": "Missing `target` domain or URL for `oauth_discover`."}
            return discover_oauth_endpoint(
                target,
                provider_id=str(arguments.get("provider_id") or "").strip(),
                save=bool(arguments.get("save", False)),
                allow_localhost=bool(arguments.get("allow_localhost", False)),
            )

        if action == "oauth_scopes":
            from tanukura_bento.code_puppy.oauth_command import (
                get_oauth_provider_config,
                update_oauth_provider_config,
            )

            if not target:
                return {"ok": False, "error": "Missing `target` provider ID for `oauth_scopes`."}
            raw_scopes = arguments.get("scopes")
            if isinstance(raw_scopes, list):
                return update_oauth_provider_config(target, scopes=[str(s) for s in raw_scopes])
            return get_oauth_provider_config(target)

        if action == "synergy_check":
            from tanukura_bento.code_puppy.tool_manifest import suggest_ecosystem_synergies

            return suggest_ecosystem_synergies(target)

        if action == "manifest":
            from tanukura_bento.code_puppy.tool_manifest import (
                TOOL_GROUP_BY_ID,
                TOOL_GROUPS,
                export_tool_manifest,
                format_manifest_skim,
            )

            low = target.lower()
            if not low or low == "skim":
                skim_txt = format_manifest_skim()
                return {
                    "ok": True,
                    "schema": "tanukura.manifest/v1",
                    "groups": [
                        {"id": g.id, "title": g.title, "subgroups": list(g.subgroups)}
                        for g in TOOL_GROUPS
                    ],
                    "skim": skim_txt,
                    "hint": "Pass target='<group>', target='search:<kw>', or target='full' for detailed JSON.",
                }
            if low == "full":
                return export_tool_manifest()
            if low.startswith("search:"):
                return export_tool_manifest(query=target.split(":", 1)[1].strip())
            if low in TOOL_GROUP_BY_ID:
                return export_tool_manifest(group=low)
            all_subs = {s for g in TOOL_GROUPS for s in g.subgroups}
            if low in all_subs:
                return export_tool_manifest(subgroup=low)
            return export_tool_manifest(query=target)

        if action == "sandbox_doctor":
            import io

            sbx_src = Path(__file__).resolve().parents[3] / "tanukura-tools" / "tanukura-sandbox" / "src"
            if sbx_src.is_dir() and str(sbx_src) not in sys.path:
                sys.path.insert(0, str(sbx_src))
            try:
                from tanukura_sandbox.cli import main as sandbox_main
            except ImportError as exc:
                return {"ok": False, "error": f"tanukura-sandbox unavailable: {exc}"}
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                sandbox_main(["doctor", "--json"])
            raw = buf.getvalue().strip()
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"output": raw}
            return {"ok": True, "sandbox": parsed}

        if action == "sandbox_run":
            import io

            if not target:
                return {"ok": False, "error": "Missing `target` Linux shell command for `sandbox_run`."}
            sbx_src = Path(__file__).resolve().parents[3] / "tanukura-tools" / "tanukura-sandbox" / "src"
            if sbx_src.is_dir() and str(sbx_src) not in sys.path:
                sys.path.insert(0, str(sbx_src))
            try:
                from tanukura_sandbox.runner import _encode_bash_script, run_sandbox
            except ImportError as exc:
                return {"ok": False, "error": f"tanukura-sandbox unavailable: {exc}"}
            res = run_sandbox(_encode_bash_script(target), label="mcp-sandbox-run")
            return {"ok": res.returncode == 0, "returncode": res.returncode, "sandbox": res.to_dict()}

        if action in ("imre_run", "imre_benchmark"):
            if not target:
                return {
                    "ok": False,
                    "error": f"Missing `target` (host `.py` path or inline typed Python source) for `{action}`.",
                }
            sbx_src = Path(__file__).resolve().parents[3] / "tanukura-tools" / "tanukura-sandbox" / "src"
            if sbx_src.is_dir() and str(sbx_src) not in sys.path:
                sys.path.insert(0, str(sbx_src))
            try:
                from tanukura_sandbox.runner import run_imre_algo
            except ImportError as exc:
                return {"ok": False, "error": f"tanukura-sandbox unavailable: {exc}"}
            raw_args = arguments.get("args")
            script_args = [str(a) for a in raw_args] if isinstance(raw_args, list) else []
            cand_path = Path(target).expanduser()
            is_file_target = ("\n" not in target) and cand_path.is_file()
            mode = "benchmark" if action == "imre_benchmark" else "run"
            return run_imre_algo(
                script_path=cand_path if is_file_target else None,
                code="" if is_file_target else target,
                script_args=script_args,
                mode=mode,
            )

        if action in ("api_scan", "api_list"):
            atlas_src = Path(__file__).resolve().parents[3] / "tanukura-tools" / "api-atlas" / "src"
            if atlas_src.is_dir() and str(atlas_src) not in sys.path:
                sys.path.insert(0, str(atlas_src))
            try:
                from api_atlas.scanner import AtlasError, list_atlases, load_atlas, scan_remote_api
            except ImportError as exc:
                return {"ok": False, "error": f"api-atlas unavailable: {exc}"}
            if action == "api_list":
                if target:
                    try:
                        atlas = load_atlas(target)
                    except AtlasError as exc:
                        return {"ok": False, "error": str(exc)}
                    if atlas is None:
                        return {"ok": False, "error": f"Unknown scanned API {target!r}."}
                    return {"ok": True, **atlas.to_dict()}
                items = list_atlases()
                return {"ok": True, "count": len(items), "apis": items}
            if not target:
                return {"ok": False, "error": "Missing `target` URL (or `<api_id>=<url>`) for `api_scan`."}
            api_name, scan_url = ("", target)
            if "=" in target and not target.lower().startswith(("http://", "https://")):
                api_name, scan_url = target.split("=", 1)
            allow_loc = bool(arguments.get("allow_localhost", False))
            try:
                atlas = scan_remote_api(scan_url.strip(), api_id=api_name.strip(), allow_localhost=allow_loc)
                return {"ok": True, **atlas.to_dict()}
            except AtlasError as exc:
                return {"ok": False, "error": str(exc)}

        # Default: `status` — returns BOTH Bento MCP Tool Packs AND live TTS Console Cartridges!
        cfg = load_config(self._puppy_home)
        summary = get_suite_token_summary(cfg, self._puppy_home)
        tts_console: dict[str, Any] = {}
        try:
            from tanukura_bento.code_puppy.guidance import get_tts_console_snapshot

            tts_snap = get_tts_console_snapshot(probe_live=True, probe_timeout=0.35)
            tts_console = {
                "seated_cartridge": tts_snap.get("seated_cartridge"),
                "comfyui_live": tts_snap.get("comfyui_live"),
                "installed_tts_cartridges": [
                    {
                        "cart_id": c["cart_id"],
                        "name": c["name"],
                        "application": c["application"],
                        "seated": c["seated"],
                        "active_cheat_code": c["active_cheat_code"],
                        "active_cheat_name": c["active_cheat_name"],
                        "cheat_count": c["cheat_count"],
                        "api_base": c["api_base"],
                    }
                    for c in (tts_snap.get("installed_tts_cartridges") or [])
                ],
            }
        except Exception:  # noqa: BLE001
            tts_console = {}
        return {
            "ok": True,
            "cartridge_terminology_note": (
                "Tanukura has TWO cartridge layers: `tts_console` holds live TTS Console Cartridges "
                "(compute/engine ROMs like COMFYUI, FORMA-FORGE, SAMURAI-KATANA + ROM Genie Cheat Codes); "
                "`enabled_cartridges` holds the 9 static Bento MCP Tool Packs toggled for LLM token budgets."
            ),
            "tts_console": tts_console,
            "enabled_cartridges": cfg["enabled_cartridges"],
            "token_summary": summary,
            "presets": [
                {"id": p["id"], "name": p["name"], "tool_count": p["tool_count"]}
                for p in list_ordered_presets(cfg, self._puppy_home)
            ],
            "tui_command": "uv run bento tui",
        }

    def call_mcp_tool(self, name: str, arguments: dict[str, Any] | None) -> tuple[dict[str, Any], bool]:
        """Execute an MCP `tools/call` and return `(mcp_result_payload, loadout_mutated)`."""
        args = dict(arguments or {})

        if name == LOADOUT_META_TOOL_NAME:
            with contextlib.redirect_stdout(sys.stderr):
                meta_out = self._execute_loadout_meta_tool(args)
            mutated = args.get("action") in ("apply_preset", "enable", "disable") and bool(meta_out.get("ok"))
            return (
                {
                    "content": [{"type": "text", "text": json.dumps(meta_out, indent=2, ensure_ascii=False)}],
                    "structuredContent": meta_out,
                    "isError": not bool(meta_out.get("ok", True)),
                },
                mutated,
            )

        all_tools = self._all_tools()
        reg = all_tools.get(name)
        if reg is None:
            return (
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {
                                    "ok": False,
                                    "error": f"Unknown tool {name!r}. Call `{LOADOUT_META_TOOL_NAME}` to inspect available cartridges.",
                                }
                            ),
                        }
                    ],
                    "isError": True,
                },
                False,
            )

        # Enforce loadout boundary: if a cartridge was disabled, guide the caller cleanly
        active = self.active_tools_map()
        if name not in active:
            return (
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {
                                    "ok": False,
                                    "error": (
                                        f"Tool `{name}` belongs to cartridge `{reg.cartridge_id}` ({reg.cartridge_name}), "
                                        f"which is currently STANDBY/OFF in Tanukura · Bento. "
                                        f"Enable it in `bento tui` or call `{LOADOUT_META_TOOL_NAME}` with "
                                        f"`action='enable', target='{reg.cartridge_id}'`."
                                    ),
                                }
                            ),
                        }
                    ],
                    "isError": True,
                },
                False,
            )

        try:
            rt_info = discover_runtime_python()
            with contextlib.redirect_stdout(sys.stderr):
                if rt_info.get("in_process_abi_match", True):
                    raw_res = reg.func(**args)
                    json_val, images = extract_tool_output_and_images(raw_res)
                    if (
                        isinstance(json_val, dict)
                        and json_val.get("ok") is False
                        and json_val.get("error_type") in ("ImportError", "ModuleNotFoundError")
                    ):
                        json_val, images = invoke_tool_via_isolated_worker(name, args, puppy_home=self._puppy_home)
                else:
                    json_val, images = invoke_tool_via_isolated_worker(name, args, puppy_home=self._puppy_home)

            text_str = json_val if isinstance(json_val, str) else json.dumps(json_val, ensure_ascii=False)
            content_blocks: list[dict[str, Any]] = [{"type": "text", "text": text_str}]
            for img_bytes, mime_type in images:
                content_blocks.append(
                    {
                        "type": "image",
                        "data": base64.b64encode(img_bytes).decode("ascii"),
                        "mimeType": mime_type,
                    }
                )
            is_err = isinstance(json_val, dict) and json_val.get("ok") is False and "error" in json_val
            payload: dict[str, Any] = {"content": content_blocks, "isError": is_err}
            if isinstance(json_val, dict):
                payload["structuredContent"] = json_val
            return payload, False
        except Exception as exc:
            err_payload = {
                "ok": False,
                "tool": name,
                "error_type": type(exc).__name__,
                "error": str(exc),
            }
            return (
                {
                    "content": [{"type": "text", "text": json.dumps(err_payload, ensure_ascii=False)}],
                    "isError": True,
                },
                False,
            )

    def list_mcp_prompts(self) -> list[dict[str, Any]]:
        cfg = load_config(self._puppy_home)
        enabled = cfg.get("enabled_cartridges", {})
        prompts: list[dict[str, Any]] = [
            {
                "name": "tanukura",
                "description": "狸 Tanukura · Bento active cartridge instructions & closed-loop visual feedback guide",
            }
        ]
        for spec in CARTRIDGES:
            if enabled.get(spec.id, spec.default_enabled):
                prompts.append(
                    {
                        "name": f"tanukura-{spec.id}",
                        "description": f"狸 {spec.name} ({spec.domain}) studio instructions",
                    }
                )
        return prompts

    def get_mcp_prompt(self, name: str) -> dict[str, Any]:
        cfg = load_config(self._puppy_home)
        enabled = cfg.get("enabled_cartridges", {})

        if name.startswith("tanukura-") and name[len("tanukura-") :] in CARTRIDGE_BY_ID:
            cid = name[len("tanukura-") :]
            spec = CARTRIDGE_BY_ID[cid]
            mod = load_cartridge_plugin_module(spec)
            p_txt = str(getattr(mod, "AGENT_SYSTEM_PROMPT", spec.domain))
            return {
                "description": f"狸 {spec.name} Studio Instructions",
                "messages": [{"role": "user", "content": {"type": "text", "text": p_txt}}],
            }

        sections: list[str] = [
            "# 狸 Tanukura · Bento Active Studio Loadout",
            "Use closed-loop visual feedback tools whenever rendering or validating SVGs, layouts, audio, documents, 3D meshes, cryptography, or MicroVMs.",
        ]
        for spec in CARTRIDGES:
            if not enabled.get(spec.id, spec.default_enabled):
                continue
            with contextlib.suppress(Exception):
                mod = load_cartridge_plugin_module(spec)
                p_txt = str(getattr(mod, "AGENT_SYSTEM_PROMPT", "")).strip()
                if p_txt:
                    sections.append(f"## {spec.name} (`{spec.id}`)\n{p_txt}")
        return {
            "description": "狸 Tanukura · Bento Active Loadout Instructions",
            "messages": [{"role": "user", "content": {"type": "text", "text": "\n\n".join(sections)}}],
        }

    def list_mcp_resources(self) -> list[dict[str, Any]]:
        resources: list[dict[str, Any]] = [
            {
                "uri": "bento://manifest",
                "name": "Tanukura Grouped Tool Manifest (tanukura.manifest/v1)",
                "mimeType": "application/json",
                "description": "High-level grouped index of every Tanukura tool, cartridge & platform service with sub-groups, triggers, and safety tiers.",
            },
            {
                "uri": "bento://manifest/skim",
                "name": "Tanukura Tool Manifest — Compact Agent Skim View",
                "mimeType": "text/plain",
                "description": "Ultra-low-token grouped cheat sheet of every Tanukura tool for rapid agent skimming.",
            },
            {
                "uri": "bento://loadout/status",
                "name": "Tanukura Bento Active Loadout & Token Budget",
                "mimeType": "application/json",
                "description": "Current enabled/disabled state of all 8 cartridges, presets, and token savings.",
            },
            {
                "uri": "bento://workflows/manifest",
                "name": "Tanukura Canonical Tool-Chaining Workflows",
                "mimeType": "application/json",
                "description": "Machine-readable workflow registry, step transitions, entrypoints, and invariants.",
            },
            {
                "uri": "bento://map/tanukura-bento-suite",
                "name": "Rust Python Repo Map — tanukura-bento-suite",
                "mimeType": "application/json",
                "description": "Fast Tier-1 symbol & import map generated by tanukura-map (supports any bento://map/<repo>).",
            },
            {
                "uri": "bento://oauth/status",
                "name": "Tanukura key-keep OAuth 2.0 Connections (Redacted)",
                "mimeType": "application/json",
                "description": "Redacted metadata for stored key-keep OAuth 2.0 connections (never exposes raw tokens).",
            },
            {
                "uri": "bento://oauth/providers",
                "name": "Tanukura key-keep OAuth 2.0 Provider Presets",
                "mimeType": "application/json",
                "description": "Built-in RFC 8628 Device Flow & RFC 7636 Loopback PKCE OAuth provider specifications.",
            },
            {
                "uri": "bento://atlas/apis",
                "name": "Tanukura API Atlas — Scanned External APIs",
                "mimeType": "application/json",
                "description": "Summary of all remote OpenAPI/OIDC/MCP APIs scanned by api-atlas.",
            },
        ]
        for spec in CARTRIDGES:
            resources.append(
                {
                    "uri": f"bento://standards/{spec.id}",
                    "name": f"Governing Standards — {spec.name}",
                    "mimeType": "application/json",
                    "description": f"{spec.domain}: {spec.standards_summary}",
                }
            )
        return resources

    def list_mcp_resource_templates(self) -> list[dict[str, Any]]:
        """Advertise RFC 6570 URI templates (`resources/templates/list` — MCP 2024-11-05+)."""
        return [
            {
                "uriTemplate": "bento://manifest/{group}",
                "name": "Tanukura Tool Manifest by Functional Group",
                "title": "Tanukura Manifest Group",
                "description": "Filtered manifest for one high-level functional group (visual_and_3d, security_and_identity, web_and_networking, compute_and_sandboxing, media_and_documents, code_and_governance).",
                "mimeType": "application/json",
            },
            {
                "uriTemplate": "bento://workflows/{workflow_id}",
                "name": "Canonical Tanukura Workflow Playbook",
                "title": "Tanukura Workflow Playbook",
                "description": "Exact ordered tool steps, entrypoints, and rollback invariants for a workflow ID.",
                "mimeType": "application/json",
            },
            {
                "uriTemplate": "bento://map/{repo}",
                "name": "Native Rust Python Repo Map",
                "title": "Tanukura Rust Repo Map",
                "description": "Tier-1 module exports, typed signatures, and line coordinates for a TANUKURA repo.",
                "mimeType": "application/json",
            },
            {
                "uriTemplate": "bento://oauth/{provider}",
                "name": "Redacted key-keep OAuth Connection Status",
                "title": "key-keep OAuth Provider Status",
                "description": "Redacted metadata for a single stored OAuth provider (never exposes raw tokens).",
                "mimeType": "application/json",
            },
            {
                "uriTemplate": "bento://atlas/{api_id}",
                "name": "Scanned External API Capability Atlas",
                "title": "API Atlas Entry",
                "description": "Full discovered operations, JSON Schemas, OIDC endpoints, and drift report for a scanned external API.",
                "mimeType": "application/json",
            },
            {
                "uriTemplate": "bento://standards/{cartridge_id}",
                "name": "Cartridge Governing Standards",
                "title": "Cartridge Standards Registry",
                "description": "Governing ISO/IETF/W3C/NIST/Ecma standards for a Bento studio cartridge.",
                "mimeType": "application/json",
            },
        ]

    def complete_mcp_argument(self, ref: dict[str, Any], argument: dict[str, Any]) -> dict[str, Any]:
        """Handle MCP `completion/complete` for resource URI templates and prompt names."""
        ref_type = str(ref.get("type") or "")
        arg_name = str(argument.get("name") or "").strip()
        prefix = str(argument.get("value") or "").strip().lower()
        candidates: list[str] = []

        if ref_type == "ref/resource":
            uri_tpl = str(ref.get("uri") or "")
            if arg_name == "group" or "bento://manifest/" in uri_tpl:
                from tanukura_bento.code_puppy.tool_manifest import TOOL_GROUPS

                candidates = [g.id for g in TOOL_GROUPS]
            elif arg_name == "workflow_id" or "bento://workflows/" in uri_tpl:
                from tanukura_bento.code_puppy.workflows import WORKFLOW_REGISTRY

                candidates = [wf.id for wf in WORKFLOW_REGISTRY]
            elif arg_name == "repo" or "bento://map/" in uri_tpl:
                from tanukura_bento.code_puppy.repo_map import list_known_repos

                candidates = list_known_repos()
            elif arg_name == "provider" or "bento://oauth/" in uri_tpl:
                from tanukura_bento.code_puppy.oauth_command import list_oauth_providers

                prov_doc = list_oauth_providers()
                candidates = [str(p["id"]) for p in prov_doc.get("providers", []) if isinstance(p, dict) and p.get("id")]
            elif arg_name == "cartridge_id" or "bento://standards/" in uri_tpl:
                candidates = [spec.id for spec in CARTRIDGES]
            elif arg_name == "api_id" or "bento://atlas/" in uri_tpl:
                atlas_src = Path(__file__).resolve().parents[3] / "tanukura-tools" / "api-atlas" / "src"
                if atlas_src.is_dir() and str(atlas_src) not in sys.path:
                    sys.path.insert(0, str(atlas_src))
                with contextlib.suppress(ImportError):
                    from api_atlas.scanner import list_atlases

                    candidates = [str(a["api_id"]) for a in list_atlases() if a.get("api_id")]
        elif ref_type == "ref/prompt":
            candidates = [p["name"] for p in self.list_mcp_prompts()]

        matched = [c for c in candidates if not prefix or c.lower().startswith(prefix)]
        total = len(matched)
        limited = matched[:100]
        return {
            "completion": {
                "values": limited,
                "total": total,
                "hasMore": total > len(limited),
            }
        }

    def set_log_level(self, level: str) -> None:
        """Validate and apply RFC 5424 MCP logging level (`logging/setLevel`)."""
        norm = (level or "").strip().lower()
        if norm not in MCP_LOG_LEVELS:
            raise KeyError(f"Invalid MCP log level {level!r}; expected one of: {', '.join(MCP_LOG_LEVELS)}")
        self._log_level = norm

    def read_mcp_resource(self, uri: str) -> dict[str, Any]:
        if uri == "bento://manifest":
            from tanukura_bento.code_puppy.tool_manifest import export_tool_manifest

            return {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(export_tool_manifest(), indent=2, ensure_ascii=False),
                    }
                ]
            }
        if uri == "bento://manifest/skim":
            from tanukura_bento.code_puppy.tool_manifest import format_manifest_skim

            return {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "text/plain",
                        "text": format_manifest_skim(),
                    }
                ]
            }
        if uri.startswith("bento://manifest/"):
            from tanukura_bento.code_puppy.tool_manifest import export_tool_manifest

            grp = uri.split("bento://manifest/", 1)[1].strip("/")
            doc = export_tool_manifest(group=grp)
            if not doc.get("ok"):
                raise KeyError(str(doc.get("error") or f"Unknown manifest group {grp!r}"))
            return {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(doc, indent=2, ensure_ascii=False),
                    }
                ]
            }
        if uri == "bento://loadout/status":
            status_obj = self._execute_loadout_meta_tool({"action": "status"})
            return {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(status_obj, indent=2, ensure_ascii=False),
                    }
                ]
            }
        if uri == "bento://workflows/manifest":
            from tanukura_bento.code_puppy.workflows import export_workflow_manifest

            return {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(export_workflow_manifest(), indent=2, ensure_ascii=False),
                    }
                ]
            }
        if uri.startswith("bento://workflows/"):
            from tanukura_bento.code_puppy.workflows import get_workflow

            wf_id = uri.split("bento://workflows/", 1)[1].strip("/")
            wf_doc = get_workflow(wf_id)
            if wf_doc is not None:
                return {
                    "contents": [
                        {
                            "uri": uri,
                            "mimeType": "application/json",
                            "text": json.dumps(wf_doc, indent=2, ensure_ascii=False),
                        }
                    ]
                }
        if uri.startswith("bento://map/"):
            from tanukura_bento.code_puppy.repo_map import map_overview

            repo_id = uri.split("bento://map/", 1)[1].strip("/")
            try:
                overview = map_overview(repo_id)
            except FileNotFoundError as exc:
                raise KeyError(str(exc)) from None
            return {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(overview, indent=2, ensure_ascii=False),
                    }
                ]
            }
        if uri == "bento://oauth/status":
            from tanukura_bento.code_puppy.oauth_command import get_oauth_status

            return {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(get_oauth_status(), indent=2, ensure_ascii=False),
                    }
                ]
            }
        if uri == "bento://oauth/providers":
            from tanukura_bento.code_puppy.oauth_command import list_oauth_providers

            return {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(list_oauth_providers(), indent=2, ensure_ascii=False),
                    }
                ]
            }
        if uri.startswith("bento://oauth/"):
            from tanukura_bento.code_puppy.oauth_command import get_oauth_status

            prov = uri.split("bento://oauth/", 1)[1].strip("/")
            st = get_oauth_status(prov)
            if not st.get("ok"):
                raise KeyError(str(st.get("error") or f"Invalid OAuth provider {prov!r}"))
            return {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(st, indent=2, ensure_ascii=False),
                    }
                ]
            }
        if uri == "bento://atlas/apis":
            res = self._execute_loadout_meta_tool({"action": "api_list"})
            return {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(res, indent=2, ensure_ascii=False),
                    }
                ]
            }
        if uri.startswith("bento://atlas/"):
            aid = uri.split("bento://atlas/", 1)[1].strip("/")
            res = self._execute_loadout_meta_tool({"action": "api_list", "target": aid})
            if not res.get("ok"):
                raise KeyError(str(res.get("error") or f"Unknown scanned API {aid!r}"))
            return {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(res, indent=2, ensure_ascii=False),
                    }
                ]
            }
        if uri.startswith("bento://standards/"):
            cid = uri.split("bento://standards/", 1)[1].strip("/")
            spec = CARTRIDGE_BY_ID.get(cid)
            if spec is not None:
                first_cmd = spec.slash_commands[0]
                act = "ontology" if first_cmd == "vm" else "standards"
                with contextlib.redirect_stdout(sys.stderr):
                    raw_std = dispatch_studio_subcommand(first_cmd, [act])
                return {
                    "contents": [
                        {
                            "uri": uri,
                            "mimeType": "application/json",
                            "text": raw_std,
                        }
                    ]
                }
        raise KeyError(f"Unknown Bento resource URI: {uri!r}")

    def handle_jsonrpc_message(
        self,
        msg: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """Process a single JSON-RPC 2.0 request/notification.

        Returns `(response_or_none, extra_notifications_to_push)`.
        """
        method = str(msg.get("method") or "")
        req_id = msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        # Notifications carry no `id` and expect no response
        if "id" not in msg:
            return None, []

        try:
            if method == "initialize":
                client_ver = str(params.get("protocolVersion") or DEFAULT_MCP_VERSION)
                negotiated = client_ver if client_ver in SUPPORTED_MCP_VERSIONS else SUPPORTED_MCP_VERSIONS[0]
                self._protocol_version = negotiated
                return (
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": negotiated,
                            "capabilities": {
                                "tools": {"listChanged": True},
                                "prompts": {"listChanged": True},
                                "resources": {"subscribe": False, "listChanged": False},
                                "logging": {},
                                "completions": {},
                            },
                            "serverInfo": {
                                "name": "tanukura-bento",
                                "title": "Tanukura · Bento Platform MCP",
                                "version": BENTO_VERSION,
                            },
                            "instructions": (
                                "狸 Tanukura · Bento Platform MCP server (MCP 2025-06-18 / 2025-03-26). "
                                "START HERE when unsure which tool to use: read `bento://manifest/skim` or call "
                                "`tanukura_bento_loadout(action='manifest', target='skim')` for the grouped map of every "
                                "Tanukura tool (visual_and_3d, security_and_identity, web_and_networking, compute_and_sandboxing, "
                                "media_and_documents, code_and_governance). "
                                "Use `tanukura_bento_loadout` to: "
                                "(1) route multi-tool tasks (`action='workflow_next'`, `action='workflows'`), "
                                "(2) query the native Rust Python AST repo-map (`action='repo_map'`, target='<repo>:<query>' or '<repo>:callers:<sym>' or '<repo>:audit'), "
                                "(3) inspect, discover (.well-known / RFC 8414 / 9728), or configure `key-keep` OAuth 2.0 providers & scopes (`action='oauth_providers'` / `'oauth_status'` / `'oauth_discover'` / `'oauth_scopes'`), "
                                "(4) inspect or run commands in durable Podman `/sandbox` (`action='sandbox_doctor'` / `action='sandbox_run'`), "
                                "(5) scan external APIs (`action='api_scan'` / `'api_list'`), or "
                                "(6) enable/disable cartridges and switch presets (`action='apply_preset'` / `'enable'` / `'disable'`). "
                                "MANDATORY SYNERGY CHECK: Whenever designing or building any new tool or service for Tanukura, call "
                                "`tanukura_bento_loadout(action='synergy_check', target='<what you are building>')` and inspect `bento://manifest/skim` "
                                "to identify practical integrations with existing tools, workflows, MCP resources, `key-keep`, `api-atlas`, and the Bento Hub GUI before finalizing. "
                                "Never request raw passwords or secrets — guide humans to `/t oauth login`."
                            ),
                        },
                    },
                    [],
                )

            if method == "ping":
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}, []

            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self.list_mcp_tools()}}, []

            if method == "tools/call":
                tool_name = str(params.get("name") or "")
                tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
                call_res, mutated = self.call_mcp_tool(tool_name, tool_args)
                notifs: list[dict[str, Any]] = []
                if mutated:
                    notifs.append({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
                    notifs.append({"jsonrpc": "2.0", "method": "notifications/prompts/list_changed"})
                return {"jsonrpc": "2.0", "id": req_id, "result": call_res}, notifs

            if method == "prompts/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": self.list_mcp_prompts()}}, []

            if method == "prompts/get":
                p_name = str(params.get("name") or "tanukura")
                return {"jsonrpc": "2.0", "id": req_id, "result": self.get_mcp_prompt(p_name)}, []

            if method == "resources/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": self.list_mcp_resources()}}, []

            if method == "resources/templates/list":
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"resourceTemplates": self.list_mcp_resource_templates()},
                }, []

            if method == "resources/read":
                uri = str(params.get("uri") or "")
                return {"jsonrpc": "2.0", "id": req_id, "result": self.read_mcp_resource(uri)}, []

            if method == "completion/complete":
                ref = params.get("ref") if isinstance(params.get("ref"), dict) else {}
                arg = params.get("argument") if isinstance(params.get("argument"), dict) else {}
                return {"jsonrpc": "2.0", "id": req_id, "result": self.complete_mcp_argument(ref, arg)}, []

            if method == "logging/setLevel":
                self.set_log_level(str(params.get("level") or ""))
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}, []

            return (
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                },
                [],
            )
        except KeyError as exc:
            return (
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": str(exc)},
                },
                [],
            )
        except Exception as exc:
            return (
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32603, "message": f"{type(exc).__name__}: {exc}"},
                },
                [],
            )


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(0x00100000 | 0x0400, False, int(pid))  # SYNCHRONIZE | PROCESS_QUERY_INFORMATION
            if not h:
                return False
            try:
                code = ctypes.c_uint32(0)
                if k32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return int(code.value) == 259  # STILL_ACTIVE
                return True
            finally:
                k32.CloseHandle(h)
        except Exception:  # noqa: BLE001
            return True
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _stdio_host_ancestor_pid() -> int | None:
    """Walk past Windows uv venv trampolines (`python.exe`) to find the real host CLI/Code Puppy PID."""
    if os.name != "nt":
        return os.getppid() or None
    try:
        import ctypes

        class _PE32(ctypes.Structure):
            _fields_ = [
                ("dwSize", ctypes.c_uint32),
                ("cntUsage", ctypes.c_uint32),
                ("th32ProcessID", ctypes.c_uint32),
                ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", ctypes.c_uint32),
                ("cntThreads", ctypes.c_uint32),
                ("th32ParentProcessID", ctypes.c_uint32),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", ctypes.c_uint32),
                ("szExeFile", ctypes.c_wchar * 260),
            ]

        k32 = ctypes.windll.kernel32
        snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
        if snap in (0, -1, ctypes.c_void_p(-1).value):
            return os.getppid() or None
        parents: dict[int, tuple[int, str]] = {}
        try:
            entry = _PE32()
            entry.dwSize = ctypes.sizeof(_PE32)
            if k32.Process32FirstW(snap, ctypes.byref(entry)):
                while True:
                    parents[int(entry.th32ProcessID)] = (int(entry.th32ParentProcessID), entry.szExeFile.lower())
                    if not k32.Process32NextW(snap, ctypes.byref(entry)):
                        break
        finally:
            k32.CloseHandle(snap)

        cur = os.getpid()
        for _ in range(4):
            info = parents.get(cur)
            if not info:
                break
            ppid, _ = info
            if ppid <= 0:
                break
            pinfo = parents.get(ppid)
            if not pinfo:
                return ppid
            if pinfo[1] in ("python.exe", "pythonw.exe"):
                cur = ppid
                continue
            return ppid
        return cur if cur != os.getpid() else (os.getppid() or None)
    except Exception:  # noqa: BLE001
        return os.getppid() or None


def _start_stdio_parent_watchdog(stop_event: threading.Event, *, poll_s: float = 2.0) -> None:
    """Exit cleanly if the hosting CLI/Code Puppy dies without closing stdin (prevents leaked python.exe)."""
    watch_pid = _stdio_host_ancestor_pid()
    if not watch_pid or watch_pid == os.getpid():
        return

    def _watch() -> None:
        while not stop_event.wait(poll_s):
            if not _pid_alive(watch_pid):
                os._exit(0)

    threading.Thread(target=_watch, name="bento-mcp-parent-watch", daemon=True).start()


def run_stdio_mcp_server(
    *,
    puppy_home: Path | None = None,
    stdin: IO[str] | None = None,
    stdout: IO[str] | None = None,
    watch_interval_sec: float = 1.0,
    control_plane_only: bool = False,
) -> int:
    """Run the `tanukura-bento` MCP server over Stdio with live loadout file-watch notifications."""
    in_stream = stdin if stdin is not None else sys.stdin
    in_bytes_stream = getattr(in_stream, "buffer", None)
    if in_bytes_stream is not None and not callable(getattr(in_bytes_stream, "readline", None)):
        in_bytes_stream = None

    saved_stdout: IO[str] | None = None
    protocol_fd: int | None = None
    protocol_out: IO[bytes] | None = None
    out_stream: IO[str] | None = None

    if stdout is None:
        # Isolate OS fd 1 so native C extensions / prints cannot corrupt the protocol stream.
        saved_stdout = sys.stdout
        protocol_fd = os.dup(1)
        os.dup2(2, 1)
        sys.stdout = sys.stderr
        protocol_out = os.fdopen(protocol_fd, "wb", buffering=0, closefd=False)
    else:
        out_stream = stdout
        if hasattr(out_stream, "reconfigure"):
            with contextlib.suppress(Exception):
                out_stream.reconfigure(encoding="utf-8", newline="\n", line_buffering=True)  # type: ignore[union-attr]

    dispatcher = BentoMCPDispatcher(puppy_home=puppy_home, control_plane_only=control_plane_only)
    write_lock = threading.Lock()
    stop_event = threading.Event()
    initialized = threading.Event()
    use_content_length = False

    def _send_obj(payload: dict[str, Any] | list[dict[str, Any]]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False)
        raw_bytes = encoded.encode("utf-8")
        if len(raw_bytes) > MAX_FRAME_BYTES:
            req_id = payload.get("id") if isinstance(payload, dict) else None
            err_payload = _protocol_error_obj(
                f"Outbound MCP frame exceeds {MAX_FRAME_BYTES} bytes ({len(raw_bytes)} bytes)",
                req_id=req_id,
            )
            encoded = json.dumps(err_payload, ensure_ascii=False)
            raw_bytes = encoded.encode("utf-8")

        with write_lock:
            if protocol_out is not None:
                if use_content_length:
                    hdr = f"Content-Length: {len(raw_bytes)}\r\n\r\n".encode("ascii")
                    protocol_out.write(hdr + raw_bytes)
                else:
                    protocol_out.write(raw_bytes + b"\n")
                protocol_out.flush()
            elif out_stream is not None:
                if use_content_length:
                    out_stream.write(f"Content-Length: {len(raw_bytes)}\r\n\r\n{encoded}")
                else:
                    out_stream.write(encoded + "\n")
                out_stream.flush()

    def _read_line_bytes() -> tuple[bytes, bool]:
        if in_bytes_stream is not None:
            raw = in_bytes_stream.readline(MAX_FRAME_BYTES + 1)
        else:
            txt = in_stream.readline(MAX_FRAME_BYTES + 1)
            raw = txt.encode("utf-8")
        if not raw:
            return b"", False
        if len(raw) > MAX_FRAME_BYTES and not raw.endswith(b"\n"):
            return raw, True
        if len(raw.rstrip(b"\r\n")) > MAX_FRAME_BYTES:
            return raw, True
        return raw, False

    def _read_exact_bytes(length: int) -> bytes:
        if in_bytes_stream is not None:
            chunks: list[bytes] = []
            remaining = length
            while remaining > 0:
                chunk = in_bytes_stream.read(remaining)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            return b"".join(chunks)
        chunks_txt: list[bytes] = []
        total = 0
        while total < length:
            ch = in_stream.read(1)
            if not ch:
                break
            b = ch.encode("utf-8")
            chunks_txt.append(b)
            total += len(b)
        return b"".join(chunks_txt)

    last_token = [loadout_mtime_token(puppy_home)]

    def _config_watcher() -> None:
        while not stop_event.wait(watch_interval_sec):
            if not initialized.is_set():
                continue
            cur_tok = loadout_mtime_token(puppy_home)
            if cur_tok != last_token[0]:
                last_token[0] = cur_tok
                with contextlib.suppress(Exception):
                    _send_obj({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
                    _send_obj({"jsonrpc": "2.0", "method": "notifications/prompts/list_changed"})

    if watch_interval_sec > 0:
        watcher = threading.Thread(target=_config_watcher, name="bento-mcp-watcher", daemon=True)
        watcher.start()

    # Exit automatically if the hosting CLI/Code Puppy process dies (even past uv venv trampolines on Windows).
    if stdin is None and not os.environ.get("PYTEST_CURRENT_TEST"):
        _start_stdio_parent_watchdog(stop_event)

    try:
        while True:
            raw_line, too_long = _read_line_bytes()
            if too_long:
                _send_obj(_protocol_error_obj(f"Incoming MCP frame exceeds {MAX_FRAME_BYTES} byte limit"))
                break
            if not raw_line:
                break
            stripped_bytes = raw_line.strip()
            if not stripped_bytes:
                continue

            # Support both standard MCP newline-delimited JSON and LSP-style Content-Length framing
            lower_line = stripped_bytes.lower()
            if lower_line.startswith((b"content-length:", b"content-type:")):
                use_content_length = True
                headers: dict[bytes, bytes] = {}
                cur_line = stripped_bytes
                header_count = 0
                header_error = False
                while True:
                    header_count += 1
                    if header_count > 64 or b":" not in cur_line:
                        _send_obj(_protocol_error_obj("Malformed Content-Length framing header"))
                        header_error = True
                        break
                    k, v = cur_line.split(b":", 1)
                    headers[k.strip().lower()] = v.strip()
                    nxt, nxt_too_long = _read_line_bytes()
                    if nxt_too_long:
                        _send_obj(_protocol_error_obj("Framing header line exceeds maximum size"))
                        header_error = True
                        break
                    if not nxt or not nxt.strip():
                        break
                    cur_line = nxt.strip()
                if header_error:
                    break
                raw_len_bytes = headers.get(b"content-length")
                if raw_len_bytes is None:
                    _send_obj(_protocol_error_obj("Missing Content-Length header in framed message"))
                    break
                try:
                    length = int(raw_len_bytes.decode("ascii"))
                except (UnicodeDecodeError, ValueError):
                    _send_obj(_protocol_error_obj(f"Invalid Content-Length header: {raw_len_bytes!r}"))
                    break
                if length < 0 or length > MAX_FRAME_BYTES:
                    _send_obj(
                        _protocol_error_obj(f"Content-Length {length} out of bounds (0..{MAX_FRAME_BYTES})")
                    )
                    break
                body_bytes = _read_exact_bytes(length)
                if len(body_bytes) != length:
                    _send_obj(
                        _protocol_error_obj(
                            f"Truncated Content-Length frame: expected {length} bytes, got {len(body_bytes)}"
                        )
                    )
                    break
            elif use_content_length:
                _send_obj(_protocol_error_obj("Protocol framing corruption: expected Content-Length header"))
                break
            else:
                body_bytes = stripped_bytes

            try:
                body_text = body_bytes.decode("utf-8")
                parsed = json.loads(body_text)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                _send_obj(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Parse error: {exc}"},
                    }
                )
                continue

            batch = parsed if isinstance(parsed, list) else [parsed]
            responses: list[dict[str, Any]] = []
            pending_notifs: list[dict[str, Any]] = []

            for item in batch:
                if not isinstance(item, dict):
                    continue
                if item.get("method") in ("initialize", "notifications/initialized"):
                    initialized.set()
                resp, notifs = dispatcher.handle_jsonrpc_message(item)
                if resp is not None:
                    responses.append(resp)
                if notifs:
                    last_token[0] = loadout_mtime_token(puppy_home)
                    pending_notifs.extend(notifs)

            if isinstance(parsed, list) and responses:
                _send_obj(responses)
            else:
                for r in responses:
                    _send_obj(r)
            for n in pending_notifs:
                _send_obj(n)
    finally:
        stop_event.set()
        if protocol_out is not None:
            with contextlib.suppress(Exception):
                protocol_out.flush()
            with contextlib.suppress(Exception):
                protocol_out.close()
        if protocol_fd is not None:
            with contextlib.suppress(OSError):
                os.dup2(protocol_fd, 1)
            with contextlib.suppress(OSError):
                os.close(protocol_fd)
        if saved_stdout is not None:
            sys.stdout = saved_stdout

    return 0


def mount_mcp_http_routes(
    app: FastAPI,
    *,
    puppy_home: Path | None = None,
    control_plane_only: bool = False,
) -> APIRouter:
    """Mount MCP `2025-06-18` / `2025-03-26` Streamable HTTP routes (`/mcp`) onto a FastAPI app."""
    router = APIRouter(tags=["mcp"])
    dispatcher = BentoMCPDispatcher(puppy_home=puppy_home, control_plane_only=control_plane_only)
    sessions_lock = threading.Lock()
    active_sessions: dict[str, str] = {}

    def _mcp_headers(session_id: str | None = None, protocol_version: str | None = None) -> dict[str, str]:
        hdrs = {"MCP-Protocol-Version": protocol_version or dispatcher._protocol_version}
        if session_id:
            hdrs["Mcp-Session-Id"] = session_id
        return hdrs

    @router.post("/mcp", dependencies=[Depends(require_bento_token)])
    async def handle_mcp_post(request: Request) -> Response:
        req_session = (request.headers.get("mcp-session-id") or "").strip()
        req_proto = (request.headers.get("mcp-protocol-version") or "").strip()
        if req_proto and req_proto not in SUPPORTED_MCP_VERSIONS:
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {
                        "code": -32600,
                        "message": f"Unsupported MCP-Protocol-Version {req_proto!r}; supported: {', '.join(SUPPORTED_MCP_VERSIONS)}",
                    },
                },
                status_code=400,
                headers=_mcp_headers(),
            )

        raw_cl = request.headers.get("content-length")
        if raw_cl is not None:
            try:
                if int(raw_cl) > MAX_FRAME_BYTES:
                    return JSONResponse(
                        _protocol_error_obj(f"MCP request exceeds {MAX_FRAME_BYTES} byte limit"),
                        status_code=413,
                    )
            except ValueError:
                return JSONResponse(
                    _protocol_error_obj(f"Invalid Content-Length header: {raw_cl!r}"),
                    status_code=400,
                )

        raw_body = await request.body()
        if len(raw_body) > MAX_FRAME_BYTES:
            return JSONResponse(
                _protocol_error_obj(f"MCP request exceeds {MAX_FRAME_BYTES} byte limit ({len(raw_body)} bytes)"),
                status_code=413,
            )

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except Exception as exc:
            return JSONResponse(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Invalid JSON: {exc}"}},
                status_code=400,
            )

        is_initialize = isinstance(payload, dict) and payload.get("method") == "initialize"
        if req_session and not is_initialize:
            with sessions_lock:
                if req_session not in active_sessions:
                    return JSONResponse(
                        {"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "Unknown or expired Mcp-Session-Id"}},
                        status_code=404,
                        headers=_mcp_headers(),
                    )

        if isinstance(payload, list):
            batch_out: list[dict[str, Any]] = []
            for item in payload:
                if isinstance(item, dict):
                    resp, _ = dispatcher.handle_jsonrpc_message(item)
                    if resp is not None:
                        batch_out.append(resp)
            hdrs = _mcp_headers(session_id=req_session or None, protocol_version=req_proto or None)
            if not batch_out:
                return Response(status_code=202, headers=hdrs)
            return JSONResponse(batch_out, headers=hdrs)

        if not isinstance(payload, dict):
            return JSONResponse(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}},
                status_code=400,
            )

        resp, _ = dispatcher.handle_jsonrpc_message(payload)
        issued_session = req_session or None
        negotiated_ver = req_proto or dispatcher._protocol_version
        if is_initialize and resp is not None and "result" in resp:
            negotiated_ver = str(resp["result"].get("protocolVersion") or negotiated_ver)
            issued_session = secrets.token_urlsafe(24)
            with sessions_lock:
                active_sessions[issued_session] = negotiated_ver

        hdrs = _mcp_headers(session_id=issued_session, protocol_version=negotiated_ver)
        if resp is None:
            return Response(status_code=202, headers=hdrs)
        return JSONResponse(resp, headers=hdrs)

    @router.delete("/mcp", dependencies=[Depends(require_bento_token)])
    async def handle_mcp_delete(request: Request) -> Response:
        req_session = (request.headers.get("mcp-session-id") or "").strip()
        if not req_session:
            return JSONResponse({"detail": "Missing Mcp-Session-Id header"}, status_code=400)
        with sessions_lock:
            existed = active_sessions.pop(req_session, None) is not None
        if not existed:
            return JSONResponse({"detail": "Unknown Mcp-Session-Id"}, status_code=404)
        return Response(status_code=204, headers=_mcp_headers())

    @router.get("/mcp")
    async def handle_mcp_info(request: Request) -> Response:
        accept = (request.headers.get("accept") or "").lower()
        info_payload = {
            "server": "tanukura-bento",
            "title": "Tanukura · Bento Platform MCP",
            "version": BENTO_VERSION,
            "transport": "streamable-http",
            "protocolVersions": list(SUPPORTED_MCP_VERSIONS),
            "activeToolCount": len(dispatcher.list_mcp_tools()),
            "capabilities": {
                "tools": True,
                "prompts": True,
                "resources": True,
                "resourceTemplates": True,
                "completions": True,
                "logging": True,
                "sessions": True,
            },
        }
        if "text/event-stream" in accept:
            event_body = (
                "retry: 5000\n"
                "event: endpoint\n"
                f"data: {json.dumps(info_payload, ensure_ascii=False)}\n\n"
            )
            return StreamingResponse(
                iter([event_body]),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    **_mcp_headers(),
                },
            )
        return JSONResponse(info_payload, headers=_mcp_headers())

    app.include_router(router)
    return router


def create_standalone_mcp_http_app(
    *,
    puppy_home: Path | None = None,
    host: str = "127.0.0.1",
    port: int | None = None,
    control_plane_only: bool = False,
) -> FastAPI:
    """Create a hardened FastAPI server hosting Streamable HTTP MCP at `/mcp`."""
    app = FastAPI(title="Tanukura · Bento MCP Server", version=BENTO_VERSION)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=loopback_allowed_origins(host, port),
        allow_origin_regex=LOOPBACK_ORIGIN_REGEX if port is None else None,
        allow_credentials=True,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Content-Type", "X-Bento-Token", "Mcp-Session-Id", "MCP-Protocol-Version", "Accept"],
        expose_headers=["Mcp-Session-Id", "MCP-Protocol-Version"],
    )

    pinned_hosts = loopback_allowed_hosts(host, port)

    @app.middleware("http")
    async def _pin_host_header(request: Request, call_next):
        host_header = (request.headers.get("host") or "").lower()
        if not is_allowed_loopback_host(
            host_header,
            pinned_hosts=pinned_hosts,
            allow_any_port=(port is None),
        ):
            return JSONResponse({"detail": "untrusted Host header"}, status_code=403)
        return await call_next(request)

    mount_mcp_http_routes(app, puppy_home=puppy_home, control_plane_only=control_plane_only)
    return app
