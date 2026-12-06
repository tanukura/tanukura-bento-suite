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
import sys
import threading
from pathlib import Path
from typing import IO, Any

from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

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

SUPPORTED_MCP_VERSIONS: tuple[str, ...] = ("2025-03-26", "2024-11-05", "2025-06-18")
DEFAULT_MCP_VERSION = "2024-11-05"
MAX_FRAME_BYTES = 16 * 1024 * 1024
BENTO_ERR_PROTOCOL_CORRUPTION = -32090

LOADOUT_META_TOOL_NAME = "tanukura_bento_loadout"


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
    "description": (
        "[Tanukura · Bento Control Plane] Inspect active Bento cartridges & LLM token budget, "
        "list built-in/custom presets, or dynamically enable/disable cartridges and apply presets."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "status",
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
                ],
                "description": (
                    "Operation to perform on the shared Tanukura Bento loadout, workflow registry, "
                    "Rust repo map, or redacted key-keep OAuth connection status."
                ),
                "default": "status",
            },
            "target": {
                "type": "string",
                "description": (
                    "Preset ID/name for `apply_preset` (e.g. `visual`, `minimal`, `full`, or custom preset), "
                    "cartridge ID/alias for `enable`/`disable` (e.g. `chroma-canon`, `layout-lens`, `audio`, `folio`, `mesh`, `cipher`, `vm`), "
                    "optional workflow ID for `workflows`, intent / `workflow:step:outcome` query for `workflow_next`, "
                    "`<repo>` / `<repo>:<query>` for `repo_map`, or optional provider ID for `oauth_status`."
                ),
            },
        },
    },
}


class BentoMCPDispatcher:
    """Stateful JSON-RPC 2.0 MCP protocol dispatcher backed by live Tanukura · Bento loadout config."""

    def __init__(self, *, puppy_home: Path | None = None) -> None:
        self._puppy_home = puppy_home
        self._all_tools_cache: dict[str, RegisteredCartridgeTool] | None = None
        self._lock = threading.Lock()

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
        for reg in self.active_tools_map().values():
            tools_list.append(
                {
                    "name": reg.name,
                    "description": reg.description,
                    "inputSchema": reg.input_schema,
                }
            )
        return tools_list

    def _execute_loadout_meta_tool(self, arguments: dict[str, Any]) -> dict[str, Any]:
        action = str(arguments.get("action") or "status").strip().lower()
        target = str(arguments.get("target") or "").strip()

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
                valid = ", ".join(c.id for c in CARTRIDGES)
                return {"ok": False, "error": f"Unknown cartridge {target!r}. Valid IDs: {valid}"}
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

        # Default: `status`
        cfg = load_config(self._puppy_home)
        summary = get_suite_token_summary(cfg, self._puppy_home)
        return {
            "ok": True,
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
            return {"content": content_blocks, "isError": is_err}, False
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

    def read_mcp_resource(self, uri: str) -> dict[str, Any]:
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
                return (
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": negotiated,
                            "capabilities": {
                                "tools": {"listChanged": True},
                                "prompts": {"listChanged": True},
                                "resources": {"listChanged": False},
                            },
                            "serverInfo": {
                                "name": "tanukura-bento",
                                "version": BENTO_VERSION,
                            },
                            "instructions": (
                                "狸 Tanukura · Bento Suite MCP server. Active tools follow your Bento TUI loadout "
                                "(`uv run bento tui`). Call `tanukura_bento_loadout` to inspect or switch presets."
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

            if method == "resources/read":
                uri = str(params.get("uri") or "")
                return {"jsonrpc": "2.0", "id": req_id, "result": self.read_mcp_resource(uri)}, []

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


def run_stdio_mcp_server(
    *,
    puppy_home: Path | None = None,
    stdin: IO[str] | None = None,
    stdout: IO[str] | None = None,
    watch_interval_sec: float = 1.0,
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

    dispatcher = BentoMCPDispatcher(puppy_home=puppy_home)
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


def mount_mcp_http_routes(app: FastAPI, *, puppy_home: Path | None = None) -> APIRouter:
    """Mount MCP `2025-03-26` Streamable HTTP routes (`/mcp`) onto a FastAPI app (e.g. Bento Hub `:8760/mcp`)."""
    router = APIRouter(tags=["mcp"])
    dispatcher = BentoMCPDispatcher(puppy_home=puppy_home)

    @router.post("/mcp", dependencies=[Depends(require_bento_token)])
    async def handle_mcp_post(request: Request) -> Response:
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

        if isinstance(payload, list):
            batch_out: list[dict[str, Any]] = []
            for item in payload:
                if isinstance(item, dict):
                    resp, _ = dispatcher.handle_jsonrpc_message(item)
                    if resp is not None:
                        batch_out.append(resp)
            if not batch_out:
                return Response(status_code=202)
            return JSONResponse(batch_out)

        if not isinstance(payload, dict):
            return JSONResponse(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}},
                status_code=400,
            )

        resp, _ = dispatcher.handle_jsonrpc_message(payload)
        if resp is None:
            return Response(status_code=202)
        return JSONResponse(resp)

    @router.get("/mcp")
    async def handle_mcp_info() -> dict[str, Any]:
        return {
            "server": "tanukura-bento",
            "version": BENTO_VERSION,
            "transport": "streamable-http",
            "protocolVersions": list(SUPPORTED_MCP_VERSIONS),
            "activeToolCount": len(dispatcher.list_mcp_tools()),
        }

    app.include_router(router)
    return router


def create_standalone_mcp_http_app(
    *,
    puppy_home: Path | None = None,
    host: str = "127.0.0.1",
    port: int | None = None,
) -> FastAPI:
    """Create a hardened FastAPI server hosting Streamable HTTP MCP at `/mcp`."""
    app = FastAPI(title="Tanukura · Bento MCP Server", version=BENTO_VERSION)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=loopback_allowed_origins(host, port),
        allow_origin_regex=LOOPBACK_ORIGIN_REGEX if port is None else None,
        allow_credentials=True,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "X-Bento-Token"],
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

    mount_mcp_http_routes(app, puppy_home=puppy_home)
    return app
