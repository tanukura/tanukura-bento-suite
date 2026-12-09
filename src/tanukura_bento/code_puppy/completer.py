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

_TOP_LEVEL_ITEMS: tuple[tuple[str, str], ...] = tuple(
    sorted(
        (
            ("api", "狸 External API capability scanner (OpenAPI/OIDC/MCP) & lossless translator (api-atlas)"),
            ("audio", SUBCOMMANDS["audio"].description),
            ("bento", "狸 Bento Suite · Local service health, ports, Event Bus & Web Hub (:8760)"),
            ("cart", "狸 Manage [TTS] Console Cartridges (status, list, seat, cheat, check, start, stop)"),
            ("cipher", SUBCOMMANDS["cipher"].description),
            ("comfy", "狸 ComfyUI Studio (find, use, check, download, gen, 3d, view, start, stop)"),
            ("dash", "狸 Open live 2D Command Center Dashboard (or print snapshot with --once)"),
            ("doctor", "狸 Code Puppy Upgrade Guard: probe all 10 Pax seams, snapshot before upgrade, or restore"),
            ("disable", "狸 Disable a Bento Tool Pack (or 'all') to save context tokens"),
            ("enable", "狸 Enable a Bento Tool Pack (or 'all') for the active LLM agent"),
            ("folio", SUBCOMMANDS["folio"].description),
            ("guide", "狸 Plain-English everyday quickstart, examples & TUI hotkey cheat sheet"),
            ("help", "狸 Show Tanukura · Bento slash command cheat sheet"),
            ("image", SUBCOMMANDS["image"].description),
            ("imre", "狸 Compile & run typed Python algorithms at native -O3 speed via Imre in /sandbox"),
            ("layout", SUBCOMMANDS["layout"].description),
            ("manifest", "狸 Grouped Tanukura tool manifest by function (skim, group, or search)"),
            ("map", "狸 Fast native Rust Python repo-map, symbol query, callers & AST audit"),
            ("mesh", SUBCOMMANDS["mesh"].description),
            ("next", "狸 Recommend next tool/step for an intent or workflow:step:outcome"),
            ("oauth", "狸 OAuth 2.0 Device Flow (RFC 8628) & Loopback PKCE into key-keep OS vault"),
            ("preset", "狸 Apply an agent loadout preset (visual, minimal, full, or custom)"),
            ("sandbox", "狸 Standalone rootless Podman Linux /sandbox (durable leases & graceful shutdown)"),
            ("schema", SUBCOMMANDS["schema"].description),
            ("settings", "狸 Open Tanukura Settings & Custom Preset Studio"),
            ("status", "狸 Show active cartridge loadout, token savings & Bento peer health"),
            ("svg", SUBCOMMANDS["svg"].description),
            ("sync", "狸 Sync/install all 8 cartridges' bento.* UC tools"),
            ("tensor", "狸 Cluster & local GPU model status, plan, swap, unload & temp unit"),
            ("theme", "狸 Switch Japanese color theme or Wagara background style"),
            ("themes", "狸 Open interactive Theme & Wagara Bento Card Studio TUI"),
            ("tui", "狸 Open interactive Tanukura · Bento Control Center TUI"),
            ("unsloth", "狸 UNSLOTH-FORGE Fine-Tuning & Canon Manifest Studio (setup, recipes, canon, synth, train, eval)"),
            ("vm", SUBCOMMANDS["vm"].description),
            ("workflow", "狸 Inspect steps, entrypoints & rollback rules for a workflow ID"),
            ("workflows", "狸 List canonical Tanukura tool-chaining workflows (--json)"),
        ),
        key=lambda item: item[0].lower(),
    )
)

_BENTO_SUBITEMS: tuple[tuple[str, str], ...] = (
    ("events", "Tail recent SQLite WAL BentoEventBus cross-app events"),
    ("open", "Start (if needed) and open Bento Hub Web GUI (:8760)"),
    ("ports", "Display reserved localhost port allocation table"),
    ("status", "Probe running Bento apps on localhost (:8760..:8775)"),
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
                for act in sorted(SUBCOMMANDS[subcmd_low].actions, key=lambda a: a.name.lower()):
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

            if subcmd_low in ("cart", "carts", "tts"):
                for k_name, k_meta in (
                    ("cheat", "Switch active ROM Genie recipe by plain English name or code"),
                    ("check", "Check if all required models & nodes are ready before running"),
                    ("list", "List all installed [TTS] Console Cartridges"),
                    ("seat", "Load/seat a Console Cartridge into the [TTS] deck"),
                    ("start", "Start local 5060 Ti ComfyUI worker"),
                    ("status", "Show active Console Cartridge, recipe, and installed carts"),
                    ("stop", "Stop local 5060 Ti ComfyUI worker cleanly"),
                ):
                    if k_name.startswith(partial_low):
                        yield Completion(
                            k_name,
                            start_position=start_pos,
                            display=k_name,
                            display_meta=k_meta,
                        )
                return

            if subcmd_low == "imre":
                for i_name, i_meta in (
                    ("bench", "Benchmark CPython 3 vs Imre -O3 native speed inside /sandbox"),
                    ("build", "Compile & cache a typed Python file as a native -O3 binary"),
                    ("run", "AOT-compile (cached!) and run a typed Python script in /sandbox"),
                    ("status", "Check /sandbox & cached Imre compiler readiness"),
                ):
                    if i_name.startswith(partial_low):
                        yield Completion(
                            i_name,
                            start_position=start_pos,
                            display=i_name,
                            display_meta=i_meta,
                        )
                return

            if subcmd_low in ("comfy", "comfyui"):
                for c_name, c_meta in (
                    ("3d", "Turn your latest image (or a PNG) into a 3D .glb with TRELLIS.2"),
                    ("check", "Verify all models & nodes are ready before running a recipe"),
                    ("download", "Download missing models (live %, Pause/Resume, SHA-256)"),
                    ("find", "Search 278 ComfyUI recipes by plain English (e.g. 3d, anime, video)"),
                    ("gen", "Generate with active recipe & open in TUI Output Viewer"),
                    ("nodes", "Check or install missing custom nodes via comfy-cli (--execute)"),
                    ("outputs", "List recently generated ComfyUI output files"),
                    ("start", "Start the local RTX 5060 Ti ComfyUI GPU worker"),
                    ("status", "Show live GPU worker status, active recipe & comfy-cli"),
                    ("stop", "Stop the local ComfyUI GPU worker"),
                    ("use", "Switch active recipe by plain English name or code"),
                    ("view", "Open latest (or specific) generated output in TUI Output Viewer"),
                ):
                    if c_name.startswith(partial_low):
                        yield Completion(
                            c_name,
                            start_position=start_pos,
                            display=c_name,
                            display_meta=c_meta,
                        )
                return

            if subcmd_low in ("unsloth", "unsloth-forge"):
                for u_name, u_meta in (
                    ("canon", "Create, validate, or compile GBNF grammar from a canon.toml manifest"),
                    ("check", "Run 4-gate preflight (runtime, central vault, Canon/dataset, VRAM fit)"),
                    ("download", "Download missing base HF model centrally into F:\\MODELS (cipher-crest verified)"),
                    ("eval", "Score a student model against the adversarial Canon Integrity Eval Suite"),
                    ("new", "Mint a custom Unsloth ROM Genie config saved to unsloth-forge.cart.toml"),
                    ("recipes", "Search UNSLOTH-FORGE ROM Genie training recipes & vault readiness"),
                    ("setup", "Preview or auto-install Unsloth Linux GPU venv (--yes to install)"),
                    ("status", "Show Unsloth runtime, vault HF models, active recipe & training runs"),
                    ("stop", "Gracefully save checkpoint & stop active Unsloth training run"),
                    ("synth", "Synthesize a Canon-filtered JSONL dataset via Teacher endpoint"),
                    ("train", "Compile (dry-run) or launch (--run) managed Unsloth training"),
                    ("use", "Switch active UNSLOTH-FORGE ROM Genie recipe by code or name"),
                ):
                    if u_name.startswith(partial_low):
                        yield Completion(
                            u_name,
                            start_position=start_pos,
                            display=u_name,
                            display_meta=u_meta,
                        )
                return

            if subcmd_low == "doctor":
                for d_name, d_meta in (
                    ("check", "Probe all 10 Code Puppy / Pax integration seams & show version deltas"),
                    ("list", "List saved pre-upgrade snapshots"),
                    ("restore", "Verify SHA-256 checksums and restore a saved pre-upgrade snapshot"),
                    ("snapshot", "Create a verified pre-upgrade backup + ROLLBACK.txt sheet"),
                ):
                    if d_name.startswith(partial_low):
                        yield Completion(
                            d_name,
                            start_position=start_pos,
                            display=d_name,
                            display_meta=d_meta,
                        )
                return

            if subcmd_low == "tensor":
                for t_name, t_meta in (
                    ("models", "List loaded/available local & Spark GPU models"),
                    ("plan", "Dry-run swap plan for a target model"),
                    ("status", "Show live local GPU & Spark cluster status"),
                    ("swap", "Switch active cluster/local model (--execute)"),
                    ("temp", "Switch temperature readout unit (c | f)"),
                    ("unload", "Unload local GPU model weights (--execute)"),
                ):
                    if t_name.startswith(partial_low):
                        yield Completion(
                            t_name,
                            start_position=start_pos,
                            display=t_name,
                            display_meta=t_meta,
                        )
                return

            if subcmd_low in ("enable", "disable", "on", "off"):
                yield_items = sorted(
                    [("all", "All 8 Tanukura cartridges")]
                    + [
                        (c.id, f"{c.name} ({', '.join('/t ' + s for s in c.slash_commands)}) — {c.domain}")
                        for c in CARTRIDGES
                    ],
                    key=lambda item: item[0].lower(),
                )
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
                for p in sorted(list_ordered_presets(), key=lambda item: str(item["id"]).lower()):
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

                for wf in sorted(WORKFLOW_REGISTRY, key=lambda w: w.id.lower()):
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

                for repo_name in sorted(("all", *list_known_repos()), key=str.lower):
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
                    ("build", "Build localhost/tanukura-sandbox:latest from Containerfile"),
                    ("cleanup", "Reap orphaned managed containers & stale leases"),
                    ("doctor", "Inspect Podman backend, image readiness & managed containers"),
                    ("run", "Run a Linux command inside the durable /sandbox with graceful SIGTERM"),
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
                    ("discover", "Auto-discover OAuth 2.0 / OIDC endpoints & scopes via .well-known (RFC 8414 / 9728)"),
                    ("login", "Run human-approved Device Flow or Loopback PKCE and store token in OS vault"),
                    ("logout", "Delete a stored OAuth token bundle from the vault"),
                    ("providers", "List built-in & discovered OAuth 2.0 provider presets"),
                    ("refresh", "Silently refresh an existing stored OAuth token"),
                    ("scopes", "View or customize saved OAuth scopes & public client_id for a provider"),
                    ("status", "Show redacted OAuth vault connection metadata (never raw tokens)"),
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

                opts = sorted(
                    [
                        ("search", "Search tools across all groups by capability or keyword"),
                        ("skim", "Ultra-compact agent-skimmable overview of all Tanukura tools"),
                        ("synergy", "Check cross-tool synergies for any proposed new tool or feature"),
                        *[(g.id, g.title) for g in TOOL_GROUPS],
                    ],
                    key=lambda item: item[0].lower(),
                )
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
                    ("delete", "Remove a cached remote API atlas"),
                    ("invoke", "Pre-flight validate & invoke (dry-run default) a scanned operation"),
                    ("list", "List all scanned remote APIs and safety summaries"),
                    ("scan", "Scan a remote OpenAPI/OIDC/MCP URL and cache its capability atlas"),
                    ("show", "Inspect discovered operations & schemas for a scanned API ID"),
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

        if subcmd_low in ("cart", "carts", "tts"):
            act_token, arg_tail = rem_lstripped.split(" ", 1)
            if act_token.lower() in ("seat", "load", "use", "insert") and " " not in arg_tail.lstrip():
                c_partial = arg_tail.lstrip()
                c_low = c_partial.lower()
                c_start = -len(c_partial)
                try:
                    from tanukura_bento.code_puppy.cartridge_runtime import shared_cartridge_library

                    for spec in shared_cartridge_library().list():
                        if spec.cart_id.lower().startswith(c_low):
                            yield Completion(
                                spec.cart_id,
                                start_position=c_start,
                                display=spec.cart_id,
                                display_meta=f"{spec.name} ({len(spec.cheat_codes)} recipes)",
                            )
                except Exception:  # noqa: BLE001
                    pass
            return

        if subcmd_low == "imre":
            act_token, arg_tail = rem_lstripped.split(" ", 1)
            if act_token.lower() in ("run", "bench", "benchmark", "build"):
                last_space = arg_tail.rfind(" ")
                current_token = arg_tail[last_space + 1 :] if last_space >= 0 else arg_tail
                yield from _complete_local_paths(current_token)
            return

        if subcmd_low in ("comfy", "comfyui"):
            act_token, arg_tail = rem_lstripped.split(" ", 1)
            if act_token.lower() in ("3d", "view", "viewer", "show"):
                last_space = arg_tail.rfind(" ")
                current_token = arg_tail[last_space + 1 :] if last_space >= 0 else arg_tail
                yield from _complete_local_paths(current_token)
            return

        if subcmd_low == "oauth":
            act_token, arg_tail = rem_lstripped.split(" ", 1)
            if act_token.lower() in ("login", "logout", "refresh", "scopes", "status") and " " not in arg_tail.lstrip():
                prov_partial = arg_tail.lstrip()
                prov_low = prov_partial.lower()
                prov_start = -len(prov_partial)
                from tanukura_bento.code_puppy.oauth_command import list_oauth_providers

                prov_doc = list_oauth_providers()
                prov_rows = [
                    (str(p["id"]), f"[{p.get('category', 'oauth')}] {p['name']} ({p.get('default_flow', 'pkce').upper()})")
                    for p in prov_doc.get("providers", [])
                ]
                if not prov_rows:
                    prov_rows = [
                        ("apple", "Apple (Sign in with Apple / iOS)"),
                        ("battlenet", "Battle.net (Blizzard)"),
                        ("cloudflare", "Cloudflare"),
                        ("discord", "Discord"),
                        ("epic", "Epic Games"),
                        ("github", "GitHub"),
                        ("google", "Google (Android Play / GCP / Workspace)"),
                        ("huggingface", "Hugging Face Hub"),
                        ("linear", "Linear"),
                        ("microsoft", "Microsoft Entra / 365 / Graph"),
                        ("quickbooks", "QuickBooks Online"),
                        ("ramp", "Ramp Business Banking"),
                        ("stripe", "Stripe Connect"),
                        ("truelayer", "TrueLayer Open Banking"),
                        ("xero", "Xero Accounting"),
                    ]
                for prov, desc in sorted(prov_rows, key=lambda item: item[0].lower()):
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
