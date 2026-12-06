"""Multi-stage Tab completer for `/tanukura`, `/t`, and `/狸` in Code Puppy."""

from __future__ import annotations

import os
from collections.abc import Iterable
from typing import Any

from tanukura_bento.code_puppy.catalog import CARTRIDGES, SUBCOMMANDS, list_ordered_presets

try:
    from termflow.tui.completion import Completer as _BaseCompleter
    from termflow.tui.completion import Completion
except ImportError:

    class _BaseCompleter:  # type: ignore[no-redef]
        pass

    class Completion:  # type: ignore[no-redef]
        def __init__(
            self,
            text: str,
            start_position: int = 0,
            display: str | None = None,
            display_meta: str = "",
        ) -> None:
            self.text = text
            self.start_position = start_position
            self.display = display or text
            self.display_meta = display_meta


TRIGGERS: tuple[str, ...] = ("/tanukura", "/t", "/狸")

_TOP_LEVEL_ITEMS: tuple[tuple[str, str], ...] = (
    ("tui", "狸 Open interactive Tanukura · Bento Control Center TUI"),
    ("image", SUBCOMMANDS["image"].description),
    ("svg", SUBCOMMANDS["svg"].description),
    ("layout", SUBCOMMANDS["layout"].description),
    ("audio", SUBCOMMANDS["audio"].description),
    ("schema", SUBCOMMANDS["schema"].description),
    ("folio", SUBCOMMANDS["folio"].description),
    ("mesh", SUBCOMMANDS["mesh"].description),
    ("cipher", SUBCOMMANDS["cipher"].description),
    ("vm", SUBCOMMANDS["vm"].description),
    ("bento", "狸 Bento Suite · Local service health, ports, Event Bus & Web Hub (:8760)"),
    ("workflows", "狸 List canonical Tanukura tool-chaining workflows (--json)"),
    ("workflow", "狸 Inspect steps, entrypoints & rollback rules for a workflow ID"),
    ("next", "狸 Recommend next tool/step for an intent or workflow:step:outcome"),
    ("manifest", "狸 Grouped Tanukura tool manifest by function (skim, group, or search)"),
    ("map", "狸 Fast native Rust Python repo-map, symbol query, callers & AST audit"),
    ("sandbox", "狸 Standalone rootless Podman Linux /sandbox (durable leases & graceful shutdown)"),
    ("oauth", "狸 OAuth 2.0 Device Flow (RFC 8628) & Loopback PKCE into key-keep OS vault"),
    ("api", "狸 External API capability scanner (OpenAPI/OIDC/MCP) & lossless translator (api-atlas)"),
    ("status", "狸 Show active cartridge loadout, token savings & Bento peer health"),
    ("enable", "狸 Enable a Tanukura cartridge (or 'all') for the active LLM agent"),
    ("disable", "狸 Disable a Tanukura cartridge (or 'all') to save context tokens"),
    ("preset", "狸 Apply an agent loadout preset (visual, minimal, full, or custom)"),
    ("theme", "狸 Switch Japanese color theme or Wagara background style"),
    ("themes", "狸 Open interactive Theme & Wagara Bento Card Studio TUI"),
    ("settings", "狸 Open Tanukura Settings & Custom Preset Studio"),
    ("sync", "狸 Sync/install all 8 cartridges' bento.* UC tools"),
    ("help", "狸 Show Tanukura · Bento slash command cheat sheet"),
)

_BENTO_SUBITEMS: tuple[tuple[str, str], ...] = (
    ("status", "Probe running Bento apps on localhost (:8760..:8775)"),
    ("open", "Start (if needed) and open Bento Hub Web GUI (:8760)"),
    ("ports", "Display reserved localhost port allocation table"),
    ("events", "Tail recent SQLite WAL BentoEventBus cross-app events"),
)


def _match_trigger(stripped_text: str) -> str | None:
    for trig in TRIGGERS:
        if stripped_text.startswith(trig + " "):
            return trig
        if stripped_text.lower().startswith(trig.lower() + " "):
            return stripped_text[: len(trig)]
    return None


def _complete_local_paths(partial_path: str) -> Iterable[Completion]:
    start_pos = -len(partial_path)
    try:
        lookup = "~/" if partial_path == "~" else partial_path
        expanded = os.path.expanduser(lookup)
        if lookup.endswith(("/", os.sep)):
            search_dir = expanded or "."
            name_prefix = ""
            typed_dir = partial_path
        else:
            search_dir = os.path.dirname(expanded) or "."
            name_prefix = os.path.basename(expanded)
            raw_dir = os.path.dirname(partial_path)
            typed_dir = (raw_dir + os.sep) if raw_dir else ""

        if not os.path.isdir(search_dir):
            return

        entries = sorted(os.listdir(search_dir), key=lambda s: (not os.path.isdir(os.path.join(search_dir, s)), s.lower()))
        for entry in entries:
            if entry.startswith(".") and not name_prefix.startswith("."):
                continue
            if not entry.lower().startswith(name_prefix.lower()):
                continue
            full_entry = os.path.join(search_dir, entry)
            is_dir = os.path.isdir(full_entry)
            suffix = os.sep if is_dir else ""
            suggestion = f"{typed_dir}{entry}{suffix}"
            yield Completion(
                suggestion,
                start_position=start_pos,
                display=f"{entry}{suffix}",
                display_meta="Directory" if is_dir else "File",
            )
    except Exception:
        return


class TanukuraCompleter(_BaseCompleter):
    """Cascading 3-stage Tab completer for `/tanukura`, `/t`, and `/狸`."""

    def get_completions(self, document: Any, complete_event: object) -> Iterable[Completion]:
        del complete_event
        text_before = document.text_before_cursor
        stripped = text_before.lstrip()

        trig = _match_trigger(stripped)
        if trig is None:
            return

        after_trigger = stripped[len(trig) + 1 :]
        after_lstripped = after_trigger.lstrip()

        if " " not in after_lstripped:
            partial = after_lstripped
            start_pos = -len(partial)
            partial_low = partial.lower()
            for cmd_name, meta in _TOP_LEVEL_ITEMS:
                if cmd_name.startswith(partial_low):
                    yield Completion(
                        cmd_name,
                        start_position=start_pos,
                        display=cmd_name,
                        display_meta=meta,
                    )
            return

        subcmd, remainder = after_lstripped.split(" ", 1)
        subcmd_low = subcmd.lower()
        rem_lstripped = remainder.lstrip()

        if " " not in rem_lstripped:
            partial = rem_lstripped
            start_pos = -len(partial)
            partial_low = partial.lower()

            if subcmd_low in SUBCOMMANDS:
                for act in SUBCOMMANDS[subcmd_low].actions:
                    if act.name.startswith(partial_low):
                        hint = f" {act.args_hint}" if act.args_hint else ""
                        yield Completion(
                            act.name,
                            start_position=start_pos,
                            display=f"{act.name}{hint}",
                            display_meta=act.description,
                        )
                return

            if subcmd_low == "bento":
                for b_name, b_meta in _BENTO_SUBITEMS:
                    if b_name.startswith(partial_low):
                        yield Completion(
                            b_name,
                            start_position=start_pos,
                            display=b_name,
                            display_meta=b_meta,
                        )
                return

            if subcmd_low in ("enable", "disable", "on", "off"):
                yield_items = [("all", "All 8 Tanukura cartridges")] + [
                    (c.id, f"{c.name} ({', '.join('/t ' + s for s in c.slash_commands)}) — {c.domain}")
                    for c in CARTRIDGES
                ]
                for c_id, c_meta in yield_items:
                    if c_id.startswith(partial_low):
                        yield Completion(
                            c_id,
                            start_position=start_pos,
                            display=c_id,
                            display_meta=c_meta,
                        )
                return

            if subcmd_low == "preset":
                for p in list_ordered_presets():
                    p_name = p["id"]
                    if p_name.startswith(partial_low):
                        yield Completion(
                            p_name,
                            start_position=start_pos,
                            display=p_name,
                            display_meta=f"{p['name']} — {p['description']}",
                        )
                return

            if subcmd_low in ("workflow", "next"):
                from tanukura_bento.code_puppy.workflows import WORKFLOW_REGISTRY

                for wf in WORKFLOW_REGISTRY:
                    if wf.id.startswith(partial_low):
                        yield Completion(
                            wf.id,
                            start_position=start_pos,
                            display=wf.id,
                            display_meta=f"[{wf.category}] {wf.title}",
                        )
                return

            if subcmd_low == "map":
                from tanukura_bento.code_puppy.repo_map import list_known_repos

                for repo_name in ("all", *list_known_repos()):
                    if repo_name.lower().startswith(partial_low):
                        meta = (
                            "All TANUKURA workspace Python repos (parallel cross-repo search)"
                            if repo_name == "all"
                            else "Python repo (tanukura-map Rust indexer)"
                        )
                        yield Completion(
                            repo_name,
                            start_position=start_pos,
                            display=repo_name,
                            display_meta=meta,
                        )
                return

            if subcmd_low == "sandbox":
                for act, desc in (
                    ("doctor", "Inspect Podman backend, image readiness & managed containers"),
                    ("build", "Build localhost/tanukura-sandbox:latest from Containerfile"),
                    ("run", "Run a Linux command inside the durable /sandbox with graceful SIGTERM"),
                    ("cleanup", "Reap orphaned managed containers & stale leases"),
                    ("stop", "Gracefully stop a managed sandbox container (or 'all')"),
                ):
                    if act.startswith(partial_low):
                        yield Completion(
                            act,
                            start_position=start_pos,
                            display=act,
                            display_meta=desc,
                        )
                return

            if subcmd_low == "oauth":
                for act, desc in (
                    ("providers", "List built-in OAuth 2.0 provider presets (github, microsoft, google, cloudflare, linear)"),
                    ("login", "Run human-approved Device Flow or Loopback PKCE and store token in OS vault"),
                    ("status", "Show redacted OAuth vault connection metadata (never raw tokens)"),
                    ("refresh", "Silently refresh an existing stored OAuth token"),
                    ("logout", "Delete a stored OAuth token bundle from the vault"),
                ):
                    if act.startswith(partial_low):
                        yield Completion(
                            act,
                            start_position=start_pos,
                            display=act,
                            display_meta=desc,
                        )
                return

            if subcmd_low == "manifest":
                from tanukura_bento.code_puppy.tool_manifest import TOOL_GROUPS

                opts = [
                    ("skim", "Ultra-compact agent-skimmable overview of all Tanukura tools"),
                    ("search", "Search tools across all groups by capability or keyword"),
                    *[(g.id, g.title) for g in TOOL_GROUPS],
                ]
                for opt, desc in opts:
                    if opt.startswith(partial_low):
                        yield Completion(
                            opt,
                            start_position=start_pos,
                            display=opt,
                            display_meta=desc,
                        )
                return

            if subcmd_low == "api":
                for act, desc in (
                    ("scan", "Scan a remote OpenAPI/OIDC/MCP URL and cache its capability atlas"),
                    ("list", "List all scanned remote APIs and safety summaries"),
                    ("show", "Inspect discovered operations & schemas for a scanned API ID"),
                    ("invoke", "Pre-flight validate & invoke (dry-run default) a scanned operation"),
                    ("delete", "Remove a cached remote API atlas"),
                ):
                    if act.startswith(partial_low):
                        yield Completion(
                            act,
                            start_position=start_pos,
                            display=act,
                            display_meta=desc,
                        )
                return
            return

        if subcmd_low == "oauth":
            act_token, arg_tail = rem_lstripped.split(" ", 1)
            if act_token.lower() in ("login", "status", "refresh", "logout") and " " not in arg_tail.lstrip():
                prov_partial = arg_tail.lstrip()
                prov_low = prov_partial.lower()
                prov_start = -len(prov_partial)
                for prov, desc in (
                    ("github", "GitHub (RFC 8628 Device Flow)"),
                    ("microsoft", "Microsoft Entra / Graph (RFC 8628 Device Flow)"),
                    ("google", "Google / GCP / Workspace (RFC 7636 Loopback PKCE)"),
                    ("cloudflare", "Cloudflare (RFC 7636 Loopback PKCE)"),
                    ("linear", "Linear (RFC 7636 Loopback PKCE)"),
                ):
                    if prov.startswith(prov_low):
                        yield Completion(
                            prov,
                            start_position=prov_start,
                            display=prov,
                            display_meta=desc,
                        )
            return

        if subcmd_low in SUBCOMMANDS:
            act_token, arg_tail = rem_lstripped.split(" ", 1)
            act_low = act_token.lower()
            matched_act = next(
                (a for a in SUBCOMMANDS[subcmd_low].actions if a.name == act_low),
                None,
            )
            if matched_act is not None and matched_act.takes_path:
                last_space = arg_tail.rfind(" ")
                current_token = arg_tail[last_space + 1 :] if last_space >= 0 else arg_tail
                yield from _complete_local_paths(current_token)
