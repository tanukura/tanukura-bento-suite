"""ComfyUI Chat-to-Generation Bridge, Subgraph API Compiler, `comfy-cli` Integration & Output Viewer Hook.

Bridges Code Puppy's conversational LLM agent, ROM Genie Cheat Codes, `tanukura-easel` GPU workers,
optional `comfy-cli` (`Comfy-Org/comfy-cli`), and the interactive `tanukura-tui` Output Viewer:

1. **Inspect** live ComfyUI worker/GUI status, VRAM, active ROM Genie Cheat Code manifest, and `comfy-cli`.
2. **Compile** any official ComfyUI UI + Subgraph workflow JSON (`definitions.subgraphs[]`) into an
   executable `/prompt` API graph using live `/object_info` schemas, resolving static `ComfySwitchNode`
   branches, pruning dead branches, and substituting compatible installed vault weights automatically.
3. **Execute** generations against the active ComfyUI worker (`:8189` / `:8188` / Spark), poll `/history`,
   persist a receipt in `<code_puppy state>/tanukura/generated_outputs.json`, and **auto-open the result
   inside the TUI Output Viewer (`映 GENERATED OUTPUT VIEWER`)**.
4. **Manage Custom Nodes** via `comfy-cli` (`comfy node install-deps` / `comfy node install`) when available.
"""

from __future__ import annotations

import copy
import json
import random
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tanukura_tui.cartridge import CartridgeSpec
from tanukura_tui.rom_genie import CheatCode, GeneratedOutput, model_display_alias

from tanukura_bento.code_puppy.cartridge_runtime import (
    _core_weight_tokens,
    _easel_comfyui_dir,
    _index_local_comfyui_template_jsons,
    _probe_comfyui,
    _run_easel_comfyui,
    active_cheat_manifest_path,
    audit_cheat_models_across_hosts,
    resolve_effective_cheat_models,
    shared_cartridge_library,
)
from tanukura_bento.code_puppy.catalog import get_puppy_runtime_state_dir
from tanukura_bento.code_puppy.model_pipeline import resolve_and_link_cheat_models
from tanukura_bento.storage.atomic import atomic_write_text

__all__ = [
    "COMFYUI_AGENT_SYSTEM_PROMPT",
    "COMFYUI_TOOL_NAMES",
    "comfy_cli_status",
    "compile_ui_workflow_to_api_prompt",
    "execute_comfyui_generation",
    "execute_comfyui_workflow_file",
    "get_active_comfyui_context",
    "get_comfyui_status",
    "install_workflow_custom_nodes",
    "list_generated_outputs",
    "open_output_in_tui_viewer",
    "register_comfyui_tools_on_target",
    "resolve_comfyui_endpoint",
]

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_GIB = float(1024**3)
_SKIP_UI_TYPES = frozenset({"MarkdownNote", "Note", "PrimitiveNode"})
_CONTROL_AFTER_GEN_VALS = frozenset({"fixed", "increment", "decrement", "randomize"})
_SOCKET_TYPES = frozenset(
    {
        "MODEL",
        "CLIP",
        "VAE",
        "CONDITIONING",
        "LATENT",
        "IMAGE",
        "MASK",
        "AUDIO",
        "VIDEO",
        "CONTROL_NET",
        "CLIP_VISION",
        "CLIP_VISION_OUTPUT",
        "STYLE_MODEL",
        "GLIGEN",
        "UPSCALE_MODEL",
        "SIGMAS",
        "SAMPLER",
        "NOISE",
        "GUIDER",
        "MESH",
        "VOXEL",
        "TRIMESH",
        "LORA_MODEL",
        "HOOKS",
        "TIMESTEPS_RANGE",
        "PHOTOMAKER",
        "WEBCAM",
        "*",
    }
)
_OUTPUT_CLASS_TYPES = frozenset(
    {
        "SaveImage",
        "PreviewImage",
        "SaveAnimatedWEBP",
        "SaveAnimatedPNG",
        "SaveVideo",
        "SaveAudio",
        "SaveAudioMP3",
        "SaveAudioOpus",
        "SaveGLB",
        "SaveOBJ",
        "VHS_VideoCombine",
    }
)
_FALLBACK_WIDGET_ORDERS: dict[str, tuple[str, ...]] = {
    "UNETLoader": ("unet_name", "weight_dtype"),
    "CLIPLoader": ("clip_name", "type", "device"),
    "VAELoader": ("vae_name",),
    "CheckpointLoaderSimple": ("ckpt_name",),
    "LoraLoaderModelOnly": ("lora_name", "strength_model"),
    "LoraLoader": ("lora_name", "strength_model", "strength_clip"),
    "CLIPTextEncode": ("text",),
    "EmptyLatentImage": ("width", "height", "batch_size"),
    "EmptySD3LatentImage": ("width", "height", "batch_size"),
    "KSampler": ("seed", "steps", "cfg", "sampler_name", "scheduler", "denoise"),
    "SaveImage": ("filename_prefix",),
    "PrimitiveInt": ("value",),
    "PrimitiveFloat": ("value",),
    "PrimitiveBoolean": ("value",),
    "PrimitiveString": ("value",),
    "ComfySwitchNode": ("switch",),
    "ModelSamplingAuraFlow": ("shift",),
}

COMFYUI_TOOL_NAMES: tuple[str, ...] = (
    "comfyui_status",
    "comfyui_active_workflow",
    "comfyui_generate",
    "comfyui_run_workflow",
    "comfyui_list_outputs",
    "comfyui_view_output",
    "comfyui_install_nodes",
)

COMFYUI_AGENT_SYSTEM_PROMPT = (
    "Tanukura ComfyUI Studio & ROM Genie Workflow:\n"
    "When the user asks to generate, draw, paint, render, or iterate on images/anime/3D/video with ComfyUI:\n"
    "1. Call `comfyui_active_workflow()` first to see the active ROM Genie Cheat Code (e.g., Anima, Z-Image-Turbo, "
    "Ming-Image, TRELLIS.2), its installed weights, and its default prompt style.\n"
    "2. Craft a rich, model-appropriate prompt:\n"
    "   - Anima (`image_anima_*`): combine crisp anime quality/style tags (`masterpiece, best quality, score_7, anime`) "
    "with vivid subject, pose, lighting, and atmosphere + clean negative quality tags.\n"
    "   - Z-Image-Turbo (`image_z_image_turbo`): detailed natural-language visual description (fast 8 steps, cfg 1.0).\n"
    "   - Ming-Image (`image_ming_*`): explicit typography, layout, color palette, and design composition.\n"
    "3. Call `comfyui_generate(prompt=..., negative_prompt=...)`. It compiles the template's subgraphs, maps compatible "
    "installed vault weights automatically, executes on the live ComfyUI GPU worker, and automatically opens the result "
    "in the TUI Output Viewer (`映 GENERATED OUTPUT VIEWER`).\n"
    "4. Report the output file path, seed, dimensions, and elapsed time, and offer quick refinements (seed re-roll, "
    "composition/lighting tweaks, or switching Cheat Codes). If custom nodes are missing, use `comfyui_install_nodes`."
)


def generated_outputs_log_path() -> Path:
    """`<code_puppy state>/tanukura/generated_outputs.json` — rolling gallery of ComfyUI generations."""
    return get_puppy_runtime_state_dir() / "tanukura" / "generated_outputs.json"


def _http_get_json(url: str, *, timeout: float = 5.0) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with _OPENER.open(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    return data if isinstance(data, dict) else {}


def _http_post_json(url: str, payload: dict[str, Any], *, timeout: float = 15.0) -> dict[str, Any]:
    raw = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=raw,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} from {url}: {body[:600]}") from exc


def _http_get_bytes(url: str, *, timeout: float = 15.0) -> bytes:
    req = urllib.request.Request(url)
    with _OPENER.open(req, timeout=timeout) as resp:
        return resp.read()


def _find_comfy_cli() -> str:
    """Locate `comfy` (`Comfy-Org/comfy-cli`) on PATH or inside ComfyUI's Python venv."""
    on_path = shutil.which("comfy")
    if on_path:
        return on_path
    cdir = _easel_comfyui_dir()
    if cdir is not None:
        for rel in (
            Path("venv") / "Scripts" / "comfy.exe",
            Path(".venv") / "Scripts" / "comfy.exe",
            Path("venv") / "bin" / "comfy",
        ):
            cand = cdir / rel
            if cand.is_file():
                return str(cand)
    return ""


def comfy_cli_status() -> dict[str, Any]:
    """Check whether `Comfy-Org/comfy-cli` is installed locally and return its version/capabilities."""
    exe = _find_comfy_cli()
    if not exe:
        return {
            "installed": False,
            "path": "",
            "version": "",
            "install_hint": "uv pip install comfy-cli  (or pip install comfy-cli inside ComfyUI venv)",
            "features_native_already": [
                "UI+Subgraph workflow compilation & execution (/prompt + /object_info)",
                "Model manifest vault hard-linking + HTTP Range download + cipher-crest SHA-256",
                "TUI Generated Output Viewer (Truecolor half-block & Braille)",
            ],
            "features_unlocked_by_comfy_cli": [
                "comfy node install-deps --workflow <json> (auto-install missing custom nodes)",
                "comfy node install / update / save-snapshot / bisect",
            ],
        }
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    ver = ""
    try:
        proc = subprocess.run(
            [exe, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
            check=False,
            creationflags=creation,
        )
        ver = (proc.stdout or proc.stderr or "").strip().splitlines()[0] if (proc.stdout or proc.stderr) else ""
    except Exception:  # noqa: BLE001
        ver = ""
    return {
        "installed": True,
        "path": exe,
        "version": ver,
    }


def _active_cart_and_cheat(cheat_code: str = "") -> tuple[CartridgeSpec | None, CheatCode | None]:
    """Resolve the active ComfyUI cartridge & Cheat Code (live TUI deck -> active_cheat_code.json -> library)."""
    spec: CartridgeSpec | None = None
    cheat: CheatCode | None = None
    try:
        from tanukura_bento.code_puppy.bento_editor import _STATE

        frame = _STATE.get("frame")
        tts = getattr(frame, "tts", None)
        deck = getattr(tts, "deck", None)
        ins = getattr(deck, "inserted", None)
        if ins is not None and getattr(ins, "application", "") == "comfyui":
            spec = ins
    except Exception:  # noqa: BLE001
        pass

    lib = shared_cartridge_library()
    if spec is None:
        mpath = active_cheat_manifest_path()
        if mpath.is_file():
            try:
                manifest = json.loads(mpath.read_text(encoding="utf-8"))
                cid = str(manifest.get("cart_id") or "").strip()
                if cid:
                    cand = lib.get(cid)
                    if cand is not None and cand.application == "comfyui":
                        spec = cand
            except (OSError, ValueError):
                pass
    if spec is None:
        carts = lib.list()
        spec = next((c for c in carts if c.application == "comfyui"), None)
    if spec is None:
        return None, None

    wanted = (cheat_code or "").strip()
    if wanted:
        cheat = spec.cheat_by_code(wanted)
        if cheat is None:
            low = wanted.lower()
            cheat = next(
                (
                    c
                    for c in spec.cheat_codes
                    if c.template_id.lower() == low or low in c.name.lower()
                ),
                None,
            )
    if cheat is None:
        cheat = spec.active_cheat
    return spec, cheat


def resolve_comfyui_endpoint(
    spec: CartridgeSpec | None = None,
    cheat: CheatCode | None = None,
    *,
    auto_start: bool = False,
) -> tuple[str, bool, dict[str, Any]]:
    """Find the live ComfyUI execution endpoint (`:8189` CUDA worker preferred, then `:8188` or Spark)."""
    candidates: list[str] = []
    if cheat is not None and cheat.agent_interface.api_base:
        candidates.append(cheat.agent_interface.api_base.rstrip("/"))
    if spec is not None:
        for role in spec.roles:
            if (role.engine or "").lower() == "comfyui" and role.endpoint:
                ep = role.endpoint.rstrip("/")
                if "8189" in ep and ep not in candidates:
                    candidates.insert(0, ep)
                elif ep not in candidates:
                    candidates.append(ep)
    for fallback in ("http://127.0.0.1:8189", "http://127.0.0.1:8188"):
        if fallback not in candidates:
            candidates.append(fallback)

    for ep in candidates:
        up, stats = _probe_comfyui(ep, timeout=1.5)
        if up:
            return ep, True, stats

    if auto_start:
        _run_easel_comfyui("start", "worker", timeout=90.0)
        for ep in candidates:
            up, stats = _probe_comfyui(ep, timeout=3.0)
            if up:
                return ep, True, stats

    return candidates[0], False, {}


def _is_api_prompt_format(workflow: dict[str, Any]) -> bool:
    if "nodes" in workflow and isinstance(workflow["nodes"], list):
        return False
    if not workflow:
        return False
    return all(isinstance(v, dict) and "class_type" in v for v in workflow.values())


def _combo_choices(spec_entry: Any) -> list[str]:
    if not isinstance(spec_entry, list) or not spec_entry:
        return []
    first = spec_entry[0]
    if isinstance(first, list):
        return [str(x) for x in first]
    if first == "COMBO" and len(spec_entry) > 1 and isinstance(spec_entry[1], dict):
        opts = spec_entry[1].get("options")
        if isinstance(opts, list):
            return [str(x) for x in opts]
    return []


def _widget_specs_for_class(
    class_type: str,
    object_info: dict[str, Any],
) -> list[tuple[str, Any]]:
    """Return ordered `(input_name, spec_entry)` widget inputs for `class_type` from `/object_info`."""
    info = object_info.get(class_type)
    if isinstance(info, dict):
        inp = info.get("input") or {}
        ordered: list[tuple[str, Any]] = []
        for bucket in ("required", "optional"):
            section = inp.get(bucket)
            if not isinstance(section, dict):
                continue
            for name, spec_entry in section.items():
                if not isinstance(spec_entry, list) or not spec_entry:
                    continue
                first = spec_entry[0]
                if isinstance(first, list):
                    ordered.append((name, spec_entry))
                elif isinstance(first, str) and first.upper() not in _SOCKET_TYPES:
                    ordered.append((name, spec_entry))
        if ordered:
            return ordered
    return [(name, ["STRING", {}]) for name in _FALLBACK_WIDGET_ORDERS.get(class_type, ())]


def _has_control_after_generate(
    class_type: str,
    input_name: str,
    spec_entry: Any,
    wv: list[Any],
    next_idx: int,
) -> bool:
    if next_idx >= len(wv):
        return False
    nxt = wv[next_idx]
    if not isinstance(nxt, str) or nxt not in _CONTROL_AFTER_GEN_VALS:
        return False
    if isinstance(spec_entry, list) and len(spec_entry) > 1 and isinstance(spec_entry[1], dict):
        if spec_entry[1].get("control_after_generate"):
            return True
    if input_name in ("seed", "noise_seed") or class_type == "PrimitiveInt":
        return True
    return False


def _match_combo_choice(wanted: str, choices: list[str]) -> tuple[str, bool]:
    """Match a template weight filename against ComfyUI's live `/object_info` combo list (exact, then compatible)."""
    if not choices or not wanted:
        return wanted, False
    if wanted in choices:
        return wanted, False
    low = wanted.lower()
    for ch in choices:
        if ch.lower() == low or Path(ch).name.lower() == Path(low).name:
            return ch, ch != wanted
    want_core = set(_core_weight_tokens(wanted))
    if len(want_core) >= 2:
        for ch in choices:
            cand_core = _core_weight_tokens(ch)
            if len(cand_core) >= 2 and set(cand_core) == want_core:
                return ch, True
    return wanted, False


def _flatten_ui_graph(
    workflow: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[tuple[str, int], tuple[str, int]]]:
    """Flatten UI-format ComfyUI workflow (including `definitions.subgraphs[]`) into flat nodes + input links.

    Returns:
        `flat_nodes`: `{node_id_str: node_dict}`
        `input_links`: `{(target_node_id, target_slot): (origin_node_id, origin_slot)}`
    """
    subgraphs: dict[str, dict[str, Any]] = {}
    for sg in (workflow.get("definitions") or {}).get("subgraphs") or []:
        if isinstance(sg, dict) and sg.get("id"):
            subgraphs[str(sg["id"])] = sg

    flat_nodes: dict[str, dict[str, Any]] = {}
    input_links: dict[tuple[str, int], tuple[str, int]] = {}

    def _parse_links(raw_links: list[Any]) -> dict[int, tuple[int, int, int, int]]:
        out: dict[int, tuple[int, int, int, int]] = {}
        for lk in raw_links or []:
            if isinstance(lk, list) and len(lk) >= 5:
                out[int(lk[0])] = (int(lk[1]), int(lk[2]), int(lk[3]), int(lk[4]))
            elif isinstance(lk, dict) and "id" in lk:
                out[int(lk["id"])] = (
                    int(lk["origin_id"]),
                    int(lk["origin_slot"]),
                    int(lk["target_id"]),
                    int(lk["target_slot"]),
                )
        return out

    def _expand(
        nodes_list: list[dict[str, Any]],
        raw_links: list[Any],
        prefix: str,
        outer_in_map: dict[int, tuple[str, int]],
    ) -> dict[int, tuple[str, int]]:
        """Expand one graph level and return `{out_slot: (origin_node_id, origin_slot)}` for `-20` outputs."""
        links_by_id = _parse_links(raw_links)
        nodes_by_int = {int(n["id"]): n for n in nodes_list if isinstance(n, dict) and "id" in n}

        # Pre-expand nested subgraph nodes first so we know their output endpoints
        sg_outputs: dict[int, dict[int, tuple[str, int]]] = {}
        sg_deferred: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
        for nid, node in nodes_by_int.items():
            ntype = str(node.get("type") or "")
            if ntype in subgraphs:
                sg_deferred.append((nid, node, subgraphs[ntype]))

        # First register ordinary (non-subgraph) nodes at this level
        for nid, node in nodes_by_int.items():
            ntype = str(node.get("type") or "")
            if ntype in subgraphs or ntype in _SKIP_UI_TYPES:
                continue
            if int(node.get("mode") or 0) == 2:  # muted
                continue
            flat_nodes[f"{prefix}{nid}"] = node

        # Resolve outer inputs into each subgraph node, then recursively expand it
        for nid, node, sg_def in sg_deferred:
            sub_in: dict[int, tuple[str, int]] = {}
            for slot_idx, inp in enumerate(node.get("inputs") or []):
                lid = inp.get("link") if isinstance(inp, dict) else None
                if lid is not None and int(lid) in links_by_id:
                    orig_id, orig_slot, _, _ = links_by_id[int(lid)]
                    if orig_id == -10 and orig_slot in outer_in_map:
                        sub_in[slot_idx] = outer_in_map[orig_slot]
                    elif orig_id in sg_outputs and orig_slot in sg_outputs[orig_id]:
                        sub_in[slot_idx] = sg_outputs[orig_id][orig_slot]
                    elif orig_id >= 0:
                        sub_in[slot_idx] = (f"{prefix}{orig_id}", orig_slot)
            sg_outputs[nid] = _expand(
                sg_def.get("nodes") or [],
                sg_def.get("links") or [],
                f"{prefix}{nid}:",
                sub_in,
            )

        level_outputs: dict[int, tuple[str, int]] = {}
        for orig_id, orig_slot, tgt_id, tgt_slot in links_by_id.values():
            # Resolve source endpoint
            if orig_id == -10:
                if orig_slot not in outer_in_map:
                    continue
                src_ep = outer_in_map[orig_slot]
            elif orig_id in sg_outputs:
                if orig_slot not in sg_outputs[orig_id]:
                    continue
                src_ep = sg_outputs[orig_id][orig_slot]
            else:
                src_key = f"{prefix}{orig_id}"
                if src_key not in flat_nodes:
                    continue
                src_ep = (src_key, orig_slot)

            # Resolve destination endpoint
            if tgt_id == -20:
                level_outputs[tgt_slot] = src_ep
            elif tgt_id in sg_outputs:
                # Already passed via `sub_in` above
                continue
            else:
                tgt_key = f"{prefix}{tgt_id}"
                if tgt_key in flat_nodes:
                    input_links[(tgt_key, tgt_slot)] = src_ep

        return level_outputs

    _expand(workflow.get("nodes") or [], workflow.get("links") or [], "", {})
    return flat_nodes, input_links


def compile_ui_workflow_to_api_prompt(
    workflow: dict[str, Any],
    object_info: dict[str, Any] | None = None,
    *,
    prompt: str | None = None,
    negative_prompt: str | None = None,
    width: int | None = None,
    height: int | None = None,
    steps: int | None = None,
    cfg: float | None = None,
    seed: int | None = None,
    filename_prefix: str | None = None,
    use_turbo: bool | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Compile a ComfyUI UI/Subgraph (or API) workflow JSON into an executable `/prompt` graph.

    Automatically resolves static `ComfySwitchNode` toggles, substitutes compatible installed vault
    weights against live `/object_info` lists, prunes unreachable dead branches (like an un-enabled
    optional LoRA), and applies user prompt / negative_prompt / size / steps / cfg / seed overrides.
    """
    obj_info = object_info or {}
    meta: dict[str, Any] = {
        "substitutions": [],
        "pruned_nodes": [],
        "applied_prompt": "",
        "applied_negative_prompt": "",
        "applied_seed": -1,
        "width": 0,
        "height": 0,
        "steps": 0,
        "cfg": 0.0,
        "primary_model": "",
    }

    if _is_api_prompt_format(workflow):
        api_graph: dict[str, dict[str, Any]] = copy.deepcopy(workflow)
    else:
        flat_nodes, input_links = _flatten_ui_graph(workflow)

        # Pass through Reroute and bypassed (mode == 4) nodes cleanly
        passthrough: dict[str, tuple[str, int]] = {}
        for nid, node in list(flat_nodes.items()):
            ntype = str(node.get("type") or "")
            if ntype == "Reroute" or int(node.get("mode") or 0) == 4:
                for slot_i in range(len(node.get("inputs") or [])):
                    if (nid, slot_i) in input_links:
                        passthrough[nid] = input_links[(nid, slot_i)]
                        break

        def _resolve_ep(ep: tuple[str, int]) -> tuple[str, int]:
            seen: set[str] = set()
            cur = ep
            while cur[0] in passthrough and cur[0] not in seen:
                seen.add(cur[0])
                cur = passthrough[cur[0]]
            return cur

        api_graph = {}
        for nid, node in flat_nodes.items():
            if nid in passthrough:
                continue
            ctype = str(node.get("type") or "")
            wv = list(node.get("widgets_values") or [])
            widget_specs = _widget_specs_for_class(ctype, obj_info)

            inputs_dict: dict[str, Any] = {}
            wi = 0
            for inp_name, spec_entry in widget_specs:
                if wi < len(wv):
                    inputs_dict[inp_name] = wv[wi]
                    wi += 1
                    if _has_control_after_generate(ctype, inp_name, spec_entry, wv, wi):
                        wi += 1

            # Overlay incoming node links (exact input socket name from UI node's `inputs` list)
            for slot_idx, inp_def in enumerate(node.get("inputs") or []):
                if not isinstance(inp_def, dict):
                    continue
                if (nid, slot_idx) in input_links:
                    orig_id, orig_slot = _resolve_ep(input_links[(nid, slot_idx)])
                    inp_name = str(inp_def.get("name") or "")
                    if inp_name:
                        inputs_dict[inp_name] = [orig_id, orig_slot]

            api_graph[nid] = {"class_type": ctype, "inputs": inputs_dict}

    # Optional override for `PrimitiveBoolean` / `ComfySwitchNode` turbo LoRA toggles
    if use_turbo is not None:
        for node_api in api_graph.values():
            if node_api.get("class_type") == "PrimitiveBoolean":
                node_api["inputs"]["value"] = bool(use_turbo)
            elif node_api.get("class_type") == "ComfySwitchNode" and not isinstance(node_api["inputs"].get("switch"), list):
                node_api["inputs"]["switch"] = bool(use_turbo)

    # Statically fold `ComfySwitchNode` when `switch` is a literal bool or linked `PrimitiveBoolean`
    def _static_bool(val: Any) -> bool | None:
        if isinstance(val, bool):
            return val
        if isinstance(val, list) and len(val) == 2:
            src = api_graph.get(str(val[0]))
            if src and src.get("class_type") == "PrimitiveBoolean":
                b = src.get("inputs", {}).get("value")
                if isinstance(b, bool):
                    return b
        return None

    switch_rewire: dict[str, Any] = {}
    for nid, node_api in list(api_graph.items()):
        if node_api.get("class_type") == "ComfySwitchNode":
            inps = node_api.get("inputs") or {}
            flag = _static_bool(inps.get("switch"))
            if flag is not None:
                chosen = inps.get("on_true") if flag else inps.get("on_false")
                if chosen is not None:
                    switch_rewire[nid] = chosen

    if switch_rewire:
        for node_api in api_graph.values():
            inps = node_api.get("inputs") or {}
            for k, v in list(inps.items()):
                if isinstance(v, list) and len(v) == 2 and str(v[0]) in switch_rewire:
                    inps[k] = switch_rewire[str(v[0])]

    # Apply prompt / negative_prompt / width / height / steps / cfg / seed / filename_prefix overrides
    pos_clip_ids: set[str] = set()
    neg_clip_ids: set[str] = set()
    for node_api in api_graph.values():
        inps = node_api.get("inputs") or {}
        for key, bucket in (("positive", pos_clip_ids), ("negative", neg_clip_ids)):
            ref = inps.get(key)
            if isinstance(ref, list) and len(ref) == 2:
                bucket.add(str(ref[0]))

    # Fallback if sampler links were indirect
    if not pos_clip_ids:
        clip_nodes = [nid for nid, n in api_graph.items() if n.get("class_type") == "CLIPTextEncode"]
        if clip_nodes:
            pos_clip_ids.add(clip_nodes[0])
            if len(clip_nodes) > 1:
                neg_clip_ids.add(clip_nodes[1])

    if prompt is not None and prompt.strip():
        clean_p = prompt.strip()
        for cid in pos_clip_ids:
            if cid in api_graph and "text" in api_graph[cid].get("inputs", {}):
                api_graph[cid]["inputs"]["text"] = clean_p
                meta["applied_prompt"] = clean_p
    else:
        for cid in pos_clip_ids:
            txt = (api_graph.get(cid) or {}).get("inputs", {}).get("text")
            if isinstance(txt, str):
                meta["applied_prompt"] = txt
                break

    if negative_prompt is not None and negative_prompt.strip():
        clean_n = negative_prompt.strip()
        for cid in neg_clip_ids:
            if cid in api_graph and "text" in api_graph[cid].get("inputs", {}):
                api_graph[cid]["inputs"]["text"] = clean_n
                meta["applied_negative_prompt"] = clean_n
    else:
        for cid in neg_clip_ids:
            txt = (api_graph.get(cid) or {}).get("inputs", {}).get("text")
            if isinstance(txt, str):
                meta["applied_negative_prompt"] = txt
                break

    eff_seed = random.randint(1, 2**50 - 1) if (seed is None or seed < 0) else int(seed)
    for node_api in api_graph.values():
        ctype = str(node_api.get("class_type") or "")
        inps = node_api.get("inputs") or {}
        if ctype in ("EmptyLatentImage", "EmptySD3LatentImage", "EmptyFlux2LatentImage", "EmptyLTXVLatentVideo"):
            if width and width > 0:
                inps["width"] = int(width)
            if height and height > 0:
                inps["height"] = int(height)
            w_val = inps.get("width")
            h_val = inps.get("height")
            if isinstance(w_val, int):
                meta["width"] = w_val
            if isinstance(h_val, int):
                meta["height"] = h_val
        elif ctype in ("KSampler", "KSamplerAdvanced"):
            if "seed" in inps:
                inps["seed"] = eff_seed
                meta["applied_seed"] = eff_seed
            elif "noise_seed" in inps:
                inps["noise_seed"] = eff_seed
                meta["applied_seed"] = eff_seed
            if steps and steps > 0:
                inps["steps"] = int(steps)
            if cfg and cfg > 0.0:
                inps["cfg"] = float(cfg)
            st_val = inps.get("steps")
            cfg_val = inps.get("cfg")
            if isinstance(st_val, int):
                meta["steps"] = st_val
            elif isinstance(st_val, list) and len(st_val) == 2:
                src = api_graph.get(str(st_val[0]))
                if src and isinstance(src.get("inputs", {}).get("value"), int):
                    meta["steps"] = int(src["inputs"]["value"])
            if isinstance(cfg_val, (int, float)):
                meta["cfg"] = float(cfg_val)
            elif isinstance(cfg_val, list) and len(cfg_val) == 2:
                src = api_graph.get(str(cfg_val[0]))
                if src and isinstance(src.get("inputs", {}).get("value"), (int, float)):
                    meta["cfg"] = float(src["inputs"]["value"])
        elif ctype == "SaveImage" and filename_prefix:
            inps["filename_prefix"] = str(filename_prefix)

    # Prune dead / unreachable nodes (e.g. un-selected LoraLoaderModelOnly when ComfySwitchNode is False!)
    out_roots: list[str] = []
    for nid, node_api in api_graph.items():
        ctype = str(node_api.get("class_type") or "")
        info = obj_info.get(ctype)
        is_out = ctype in _OUTPUT_CLASS_TYPES or (isinstance(info, dict) and bool(info.get("output_node")))
        if is_out:
            out_roots.append(nid)
    if out_roots:
        reachable: set[str] = set()
        stack = list(out_roots)
        while stack:
            cur = stack.pop()
            if cur in reachable or cur not in api_graph:
                continue
            reachable.add(cur)
            for v in (api_graph[cur].get("inputs") or {}).values():
                if isinstance(v, list) and len(v) == 2:
                    stack.append(str(v[0]))
        for dead_id in list(api_graph.keys()):
            if dead_id not in reachable:
                meta["pruned_nodes"].append(f"{dead_id}:{api_graph[dead_id].get('class_type')}")
                del api_graph[dead_id]

    # Resolve compatible installed models against live `/object_info` COMBO choices
    for _nid, node_api in api_graph.items():
        ctype = str(node_api.get("class_type") or "")
        inps = node_api.get("inputs") or {}
        if ctype in ("UNETLoader", "CheckpointLoaderSimple"):
            raw_m = inps.get("unet_name") or inps.get("ckpt_name")
            if isinstance(raw_m, str) and not meta["primary_model"]:
                meta["primary_model"] = raw_m
        if not obj_info or ctype not in obj_info:
            continue
        for inp_name, spec_entry in _widget_specs_for_class(ctype, obj_info):
            val = inps.get(inp_name)
            if not isinstance(val, str):
                continue
            choices = _combo_choices(spec_entry)
            if not choices:
                continue
            matched, changed = _match_combo_choice(val, choices)
            if changed:
                inps[inp_name] = matched
                meta["substitutions"].append(f"{ctype}.{inp_name}: {val} -> {matched}")
                if ctype in ("UNETLoader", "CheckpointLoaderSimple"):
                    meta["primary_model"] = matched

    return api_graph, meta


def _record_generated_output(item: GeneratedOutput) -> None:
    """Append `item` to `<code_puppy state>/tanukura/generated_outputs.json` (most recent first)."""
    path = generated_outputs_log_path()
    rows: list[dict[str, Any]] = []
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                rows = [r for r in loaded if isinstance(r, dict)]
        except (OSError, ValueError):
            rows = []
    rec = {
        "file_path": item.file_path,
        "cheat_code": item.cheat_code,
        "cheat_name": item.cheat_name,
        "prompt": item.prompt,
        "negative_prompt": item.negative_prompt,
        "seed": item.seed,
        "width": item.width,
        "height": item.height,
        "steps": item.steps,
        "cfg": item.cfg,
        "elapsed_s": round(item.elapsed_s, 2),
        "model_name": item.model_name,
        "created_at": item.created_at or datetime.now(UTC).isoformat(),
    }
    rows = [r for r in rows if r.get("file_path") != item.file_path]
    rows.insert(0, rec)
    rows = rows[:64]
    try:
        atomic_write_text(path, json.dumps(rows, indent=2), encoding="utf-8")
    except OSError:
        pass


def list_generated_outputs(limit: int = 12) -> list[dict[str, Any]]:
    """List recently generated ComfyUI outputs (combining recorded receipts + `ComfyUI/output/`)."""
    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    path = generated_outputs_log_path()
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                for r in loaded:
                    fp = str((r or {}).get("file_path") or "").strip()
                    if fp and Path(fp).is_file() and fp.lower() not in seen:
                        seen.add(fp.lower())
                        items.append(dict(r))
        except (OSError, ValueError):
            pass

    cdir = _easel_comfyui_dir()
    out_dir = (cdir / "output") if cdir is not None else None
    if out_dir is not None and out_dir.is_dir():
        img_files = sorted(
            (p for p in out_dir.iterdir() if p.is_file() and p.suffix.lower() in (".png", ".webp", ".jpg", ".jpeg")),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for p in img_files:
            if str(p).lower() in seen:
                continue
            seen.add(str(p).lower())
            items.append(
                {
                    "file_path": str(p),
                    "cheat_code": "",
                    "cheat_name": "",
                    "prompt": "",
                    "seed": -1,
                    "created_at": datetime.fromtimestamp(p.stat().st_mtime, tz=UTC).isoformat(),
                }
            )
    return items[: max(1, int(limit))]


def open_output_in_tui_viewer(
    item: GeneratedOutput | str,
    *,
    switch_to_tts_if_needed: bool = True,
) -> bool:
    """Push a generated output directly into the live Tanukura Bento TUI Output Viewer."""
    if isinstance(item, str):
        p = Path(item).resolve()
        if not p.is_file():
            return False
        width = height = 0
        try:
            from PIL import Image

            with Image.open(p) as im:
                width, height = im.size
        except Exception:  # noqa: BLE001
            pass
        out_obj = GeneratedOutput(
            file_path=str(p),
            width=width,
            height=height,
            created_at=datetime.now(UTC).isoformat(),
        )
    else:
        out_obj = item

    try:
        from tanukura_bento.code_puppy.bento_editor import _STATE

        frame = _STATE.get("frame")
        if frame is None:
            return False
        tts = getattr(frame, "tts", None)
        deck = getattr(tts, "deck", None)
        if deck is None:
            return False
        deck.show_generated_output(out_obj, open_viewer=True)
        # Ensure drawer is visible and on a tab that displays the viewer (`tts` or `rom_genie`)
        drawer = getattr(frame, "drawer", None)
        if drawer is not None and not getattr(drawer, "visible", True):
            drawer.visible = True
        if switch_to_tts_if_needed and getattr(frame, "active_panel", "") not in ("tts", "rom_genie"):
            frame.select_panel("tts")
        return True
    except Exception:  # noqa: BLE001
        return False


def _save_or_locate_output_file(
    base_url: str,
    entry: dict[str, Any],
    comfyui_dir: Path | None,
) -> Path | None:
    filename = str(entry.get("filename") or "").strip()
    subfolder = str(entry.get("subfolder") or "").strip()
    ftype = str(entry.get("type") or "output").strip()
    if not filename:
        return None
    if comfyui_dir is not None and ftype == "output":
        local = (comfyui_dir / "output" / subfolder / filename) if subfolder else (comfyui_dir / "output" / filename)
        if local.is_file() and local.stat().st_size > 0:
            return local
    # Remote worker (e.g. Spark) or temp output -> download via `GET /view` into local outputs dir
    qs = urllib.parse.urlencode({"filename": filename, "subfolder": subfolder, "type": ftype})
    raw = _http_get_bytes(f"{base_url}/view?{qs}", timeout=30.0)
    dest_dir = get_puppy_runtime_state_dir() / "tanukura" / "outputs"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / filename
    dest.write_bytes(raw)
    return dest


def _flatten_history_outputs(outputs: dict[str, Any]) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    for node_id, node_out in (outputs or {}).items():
        if not isinstance(node_out, dict):
            continue
        for kind in ("images", "gifs", "videos", "audio", "files"):
            for item in node_out.get(kind) or []:
                if isinstance(item, dict) and item.get("filename"):
                    files.append(
                        {
                            "node": str(node_id),
                            "kind": kind,
                            "filename": str(item["filename"]),
                            "subfolder": str(item.get("subfolder") or ""),
                            "type": str(item.get("type") or "output"),
                        }
                    )
    return files


def _submit_and_wait(
    base_url: str,
    api_prompt: dict[str, dict[str, Any]],
    *,
    timeout_s: float = 300.0,
    poll_s: float = 0.75,
) -> tuple[str, list[dict[str, Any]]]:
    """Submit compiled API prompt to `POST /prompt` and poll `/history/{id}` until finished."""
    resp = _http_post_json(f"{base_url}/prompt", {"prompt": api_prompt, "client_id": "tanukura-code-puppy"})
    if resp.get("node_errors"):
        raise RuntimeError(f"ComfyUI node validation errors: {json.dumps(resp['node_errors'])[:600]}")
    prompt_id = str(resp.get("prompt_id") or "").strip()
    if not prompt_id:
        raise RuntimeError(f"ComfyUI /prompt returned no prompt_id: {resp}")

    deadline = time.monotonic() + max(10.0, float(timeout_s))
    while time.monotonic() < deadline:
        try:
            hist = _http_get_json(f"{base_url}/history/{prompt_id}", timeout=5.0)
        except Exception:  # noqa: BLE001
            hist = {}
        entry = hist.get(prompt_id) if isinstance(hist, dict) else None
        if isinstance(entry, dict):
            status = entry.get("status") or {}
            if status.get("status_str") == "error":
                raise RuntimeError(f"ComfyUI execution failed: {json.dumps(status.get('messages'))[:600]}")
            if status.get("completed") or entry.get("outputs"):
                return prompt_id, _flatten_history_outputs(entry.get("outputs") or {})
        time.sleep(poll_s)
    raise RuntimeError(f"ComfyUI prompt {prompt_id} timed out after {timeout_s:.0f}s on {base_url}")


def get_comfyui_status() -> dict[str, Any]:
    """Return live ComfyUI endpoints, GPU VRAM, active ROM Genie Cheat Code, manifest readiness, and `comfy-cli`."""
    spec, cheat = _active_cart_and_cheat()
    ep, online, stats = resolve_comfyui_endpoint(spec, cheat, auto_start=False)
    gpu_info: dict[str, Any] = {}
    devices = stats.get("devices") if isinstance(stats, dict) else None
    if isinstance(devices, list) and devices:
        dev = next((d for d in devices if isinstance(d, dict) and d.get("type") == "cuda"), devices[0])
        if isinstance(dev, dict):
            gpu_info = {
                "name": str(dev.get("name") or ""),
                "vram_free_gb": round(float(dev.get("vram_free") or 0) / _GIB, 2),
                "vram_total_gb": round(float(dev.get("vram_total") or 0) / _GIB, 2),
            }
    audits = audit_cheat_models_across_hosts(spec, cheat) if (spec is not None and cheat is not None) else ()
    return {
        "online": online,
        "endpoint": ep,
        "comfyui_version": str((stats.get("system") or {}).get("comfyui_version") or "") if isinstance(stats, dict) else "",
        "gpu": gpu_info,
        "active_cart": spec.name if spec is not None else "",
        "active_cheat": (
            {
                "code": cheat.code,
                "name": cheat.name,
                "group": cheat.group,
                "template_id": cheat.template_id,
                "placement": cheat.placement.label,
            }
            if cheat is not None
            else None
        ),
        "model_audits": [
            {
                "host": a.display_host,
                "present": a.present,
                "total": a.total,
                "missing": list(a.missing),
                "summary": a.summary_line(),
            }
            for a in audits
        ],
        "comfy_cli": comfy_cli_status(),
    }


def get_active_comfyui_context(cheat_code: str = "") -> dict[str, Any]:
    """Inspect the active (or specified) ROM Genie Cheat Code workflow template, models, and default parameters."""
    spec, cheat = _active_cart_and_cheat(cheat_code)
    if spec is None or cheat is None:
        return {"ok": False, "error": "No ComfyUI cartridge or Cheat Code found."}

    cdir = _easel_comfyui_dir()
    deps = resolve_effective_cheat_models(cheat, comfyui_dir=cdir)
    plan = resolve_and_link_cheat_models(spec, cheat, comfyui_dir=cdir)
    tpl_path = _index_local_comfyui_template_jsons(cdir).get((cheat.template_id or "").lower()) if cdir else None

    defaults: dict[str, Any] = {}
    if tpl_path is not None and tpl_path.is_file():
        try:
            wf = json.loads(tpl_path.read_text(encoding="utf-8", errors="replace"))
            _, meta = compile_ui_workflow_to_api_prompt(wf, None)
            defaults = {
                "default_prompt": meta.get("applied_prompt", ""),
                "default_negative_prompt": meta.get("applied_negative_prompt", ""),
                "width": meta.get("width", 0),
                "height": meta.get("height", 0),
                "steps": meta.get("steps", 0),
                "cfg": meta.get("cfg", 0.0),
                "primary_model": meta.get("primary_model", ""),
            }
        except (OSError, ValueError):
            pass

    ep, online, _ = resolve_comfyui_endpoint(spec, cheat, auto_start=False)
    return {
        "ok": True,
        "online": online,
        "endpoint": ep,
        "cart_id": spec.cart_id,
        "cheat_code": cheat.code,
        "cheat_name": cheat.name,
        "group": cheat.group,
        "template_id": cheat.template_id,
        "template_json": str(tpl_path) if tpl_path else "",
        "description": cheat.description,
        "placement": cheat.placement.label,
        "defaults": defaults,
        "manifest": [
            {
                "name": it.dep.name,
                "directory": it.dep.directory,
                "status": it.status,
                "message": it.message,
                "url": it.dep.url,
            }
            for it in plan.items
        ],
        "missing_models": [it.dep.name for it in plan.missing_items],
        "custom_nodes": list(cheat.custom_nodes),
        "models_total": len(deps),
    }


def execute_comfyui_generation(
    prompt: str,
    *,
    negative_prompt: str = "",
    width: int = 0,
    height: int = 0,
    steps: int = 0,
    cfg: float = 0.0,
    seed: int = -1,
    cheat_code: str = "",
    use_turbo: bool = False,
    auto_start: bool = True,
    auto_open_viewer: bool = True,
    timeout_s: float = 300.0,
) -> dict[str, Any]:
    """Execute the active (or specified) ComfyUI ROM Genie Cheat Code end-to-end and open result in TUI Viewer."""
    spec, cheat = _active_cart_and_cheat(cheat_code)
    if spec is None or cheat is None:
        return {"ok": False, "error": "No ComfyUI cartridge or active Cheat Code seated."}

    cdir = _easel_comfyui_dir()
    tpl_path = _index_local_comfyui_template_jsons(cdir).get((cheat.template_id or "").lower()) if cdir else None
    if tpl_path is None or not tpl_path.is_file():
        return {
            "ok": False,
            "error": f"Local ComfyUI workflow JSON not found for template '{cheat.template_id}' ({cheat.code}).",
        }

    # Auto-link any vault hits before running!
    plan = resolve_and_link_cheat_models(spec, cheat, comfyui_dir=cdir)
    # Note: optional LoRAs on a disabled ComfySwitchNode (like anima-turbo-lora when use_turbo=False) don't block!
    blocking_missing = [
        it.dep.name
        for it in plan.missing_items
        if not (not use_turbo and it.dep.directory.lower() == "loras" and "turbo" in it.dep.name.lower())
    ]
    if blocking_missing:
        # Trigger the interactive TUI download prompt automatically so user can press [Y] right away!
        try:
            from tanukura_bento.code_puppy.bento_editor import _STATE

            frame = _STATE.get("frame")
            deck = getattr(getattr(frame, "tts", None), "deck", None)
            if deck is not None:
                deck.check_active_manifest(spec=spec, cheat=cheat, force=True)
        except Exception:  # noqa: BLE001
            pass
        return {
            "ok": False,
            "error": f"Missing required model(s) for {cheat.code} ({cheat.name}): {', '.join(blocking_missing)}. "
            "Opened download prompt in the TUI (press [Y] on TTS/ROM GENIE to download).",
            "missing_models": blocking_missing,
        }

    ep, online, _ = resolve_comfyui_endpoint(spec, cheat, auto_start=auto_start)
    if not online:
        return {
            "ok": False,
            "error": f"ComfyUI worker at {ep} is offline. Boot the COMFYUI cartridge on the TTS tab (or run `/t comfy start`).",
        }

    t0 = time.monotonic()
    wf = json.loads(tpl_path.read_text(encoding="utf-8", errors="replace"))
    obj_info = _http_get_json(f"{ep}/object_info", timeout=15.0)
    prefix = f"Tanukura_{cheat.template_id or cheat.code}"
    api_prompt, meta = compile_ui_workflow_to_api_prompt(
        wf,
        obj_info,
        prompt=prompt,
        negative_prompt=negative_prompt or None,
        width=width or None,
        height=height or None,
        steps=steps or None,
        cfg=cfg or None,
        seed=seed,
        filename_prefix=prefix,
        use_turbo=use_turbo,
    )

    prompt_id, raw_outputs = _submit_and_wait(ep, api_prompt, timeout_s=timeout_s)
    elapsed_s = time.monotonic() - t0

    saved_paths: list[str] = []
    first_item: GeneratedOutput | None = None
    for entry in raw_outputs:
        saved = _save_or_locate_output_file(ep, entry, cdir)
        if saved is None:
            continue
        saved_paths.append(str(saved))
        w_out, h_out = int(meta.get("width") or 0), int(meta.get("height") or 0)
        if (w_out <= 0 or h_out <= 0) and saved.suffix.lower() in (".png", ".webp", ".jpg", ".jpeg"):
            try:
                from PIL import Image

                with Image.open(saved) as im:
                    w_out, h_out = im.size
            except Exception:  # noqa: BLE001
                pass
        out_item = GeneratedOutput(
            file_path=str(saved),
            cheat_code=cheat.code,
            cheat_name=cheat.name,
            prompt=str(meta.get("applied_prompt") or prompt),
            negative_prompt=str(meta.get("applied_negative_prompt") or negative_prompt),
            seed=int(meta.get("applied_seed", seed)),
            width=w_out,
            height=h_out,
            steps=int(meta.get("steps") or steps),
            cfg=float(meta.get("cfg") or cfg),
            elapsed_s=round(elapsed_s, 2),
            model_name=model_display_alias(str(meta.get("primary_model") or "")),
            created_at=datetime.now(UTC).isoformat(),
        )
        _record_generated_output(out_item)
        if first_item is None:
            first_item = out_item

    viewer_opened = False
    if auto_open_viewer and first_item is not None:
        viewer_opened = open_output_in_tui_viewer(first_item)

    return {
        "ok": True,
        "prompt_id": prompt_id,
        "endpoint": ep,
        "cheat_code": cheat.code,
        "cheat_name": cheat.name,
        "template_id": cheat.template_id,
        "files": saved_paths,
        "primary_file": saved_paths[0] if saved_paths else "",
        "viewer_opened": viewer_opened,
        "seed": meta.get("applied_seed", -1),
        "width": first_item.width if first_item else meta.get("width", 0),
        "height": first_item.height if first_item else meta.get("height", 0),
        "steps": meta.get("steps", 0),
        "cfg": meta.get("cfg", 0.0),
        "model": meta.get("primary_model", ""),
        "substitutions": meta.get("substitutions", []),
        "elapsed_s": round(elapsed_s, 2),
    }


def execute_comfyui_workflow_file(
    workflow_path: str,
    *,
    prompt: str = "",
    negative_prompt: str = "",
    seed: int = -1,
    auto_start: bool = True,
    auto_open_viewer: bool = True,
    timeout_s: float = 300.0,
) -> dict[str, Any]:
    """Execute any local ComfyUI workflow JSON (UI+Subgraph or API format) and open output in TUI Viewer."""
    wf_path = Path(workflow_path).expanduser()
    if not wf_path.is_file():
        return {"ok": False, "error": f"Workflow file not found: {wf_path}"}
    spec, cheat = _active_cart_and_cheat()
    ep, online, _ = resolve_comfyui_endpoint(spec, cheat, auto_start=auto_start)
    if not online:
        return {"ok": False, "error": f"ComfyUI worker at {ep} is offline."}

    t0 = time.monotonic()
    wf = json.loads(wf_path.read_text(encoding="utf-8", errors="replace"))
    obj_info = _http_get_json(f"{ep}/object_info", timeout=15.0)
    api_prompt, meta = compile_ui_workflow_to_api_prompt(
        wf,
        obj_info,
        prompt=prompt or None,
        negative_prompt=negative_prompt or None,
        seed=seed,
    )
    prompt_id, raw_outputs = _submit_and_wait(ep, api_prompt, timeout_s=timeout_s)
    elapsed_s = time.monotonic() - t0
    cdir = _easel_comfyui_dir()
    saved_paths: list[str] = []
    first_item: GeneratedOutput | None = None
    for entry in raw_outputs:
        saved = _save_or_locate_output_file(ep, entry, cdir)
        if saved is None:
            continue
        saved_paths.append(str(saved))
        out_item = GeneratedOutput(
            file_path=str(saved),
            cheat_name=wf_path.stem,
            prompt=str(meta.get("applied_prompt") or prompt),
            seed=int(meta.get("applied_seed", seed)),
            width=int(meta.get("width") or 0),
            height=int(meta.get("height") or 0),
            steps=int(meta.get("steps") or 0),
            cfg=float(meta.get("cfg") or 0.0),
            elapsed_s=round(elapsed_s, 2),
            model_name=model_display_alias(str(meta.get("primary_model") or "")),
            created_at=datetime.now(UTC).isoformat(),
        )
        _record_generated_output(out_item)
        if first_item is None:
            first_item = out_item
    viewer_opened = bool(auto_open_viewer and first_item is not None and open_output_in_tui_viewer(first_item))
    return {
        "ok": True,
        "prompt_id": prompt_id,
        "endpoint": ep,
        "workflow": str(wf_path),
        "files": saved_paths,
        "primary_file": saved_paths[0] if saved_paths else "",
        "viewer_opened": viewer_opened,
        "seed": meta.get("applied_seed", -1),
        "elapsed_s": round(elapsed_s, 2),
    }


def install_workflow_custom_nodes(
    *,
    packages: str = "",
    workflow_path: str = "",
    execute: bool = False,
) -> dict[str, Any]:
    """Inspect or install missing ComfyUI custom nodes via `Comfy-Org/comfy-cli` (dry-run unless `execute=True`)."""
    cli_info = comfy_cli_status()
    exe = str(cli_info.get("path") or "")
    pkg_list = [p.strip() for p in packages.replace(",", " ").split() if p.strip()]
    if not pkg_list and not workflow_path:
        _, cheat = _active_cart_and_cheat()
        if cheat is not None:
            pkg_list = list(cheat.custom_nodes)

    if workflow_path:
        cmd = [exe or "comfy", "node", "install-deps", f"--workflow={workflow_path}"]
    elif pkg_list:
        cmd = [exe or "comfy", "node", "install", *pkg_list]
    else:
        return {
            "ok": True,
            "message": "Active workflow declares no missing custom nodes.",
            "comfy_cli": cli_info,
        }

    if not exe:
        return {
            "ok": False,
            "error": "comfy-cli is not installed yet.",
            "planned_command": " ".join(cmd),
            "install_comfy_cli": "F:\\REPOS\\ComfyUI\\venv\\Scripts\\python.exe -m pip install comfy-cli",
        }
    if not execute:
        return {
            "ok": True,
            "dry_run": True,
            "planned_command": " ".join(cmd),
            "note": "Re-call with execute=True to install custom nodes via comfy-cli.",
        }

    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    cdir = _easel_comfyui_dir()
    proc = subprocess.run(
        cmd,
        cwd=str(cdir) if cdir is not None else None,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300.0,
        check=False,
        creationflags=creation,
    )
    out = (proc.stdout or proc.stderr or "").strip()
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "command": " ".join(cmd),
        "output": out[-1200:],
    }


def register_comfyui_tools_on_target(target: Any) -> None:
    """Register native ComfyUI chat tools on a `FunctionToolset` or capture target."""

    @target.tool_plain(name="comfyui_status", metadata={"code_mode_native": True, "taint_safe_readonly": True})
    def comfyui_status() -> dict[str, Any]:
        """Check live ComfyUI worker health, GPU VRAM, active ROM Genie Cheat Code, models, and comfy-cli."""
        return get_comfyui_status()

    @target.tool_plain(name="comfyui_active_workflow", metadata={"code_mode_native": True, "taint_safe_readonly": True})
    def comfyui_active_workflow(cheat_code: str = "") -> dict[str, Any]:
        """Inspect the active (or specified) ComfyUI ROM Genie Cheat Code manifest, defaults, and model readiness."""
        return get_active_comfyui_context(cheat_code=cheat_code)

    @target.tool_plain(name="comfyui_generate", metadata={"code_mode_native": True})
    def comfyui_generate(
        prompt: str,
        negative_prompt: str = "",
        width: int = 0,
        height: int = 0,
        steps: int = 0,
        cfg: float = 0.0,
        seed: int = -1,
        cheat_code: str = "",
        use_turbo: bool = False,
        auto_open_viewer: bool = True,
    ) -> dict[str, Any]:
        """Generate an image/media using the active ROM Genie ComfyUI Cheat Code and open it in the TUI Output Viewer."""
        return execute_comfyui_generation(
            prompt,
            negative_prompt=negative_prompt,
            width=width,
            height=height,
            steps=steps,
            cfg=cfg,
            seed=seed,
            cheat_code=cheat_code,
            use_turbo=use_turbo,
            auto_open_viewer=auto_open_viewer,
        )

    @target.tool_plain(name="comfyui_run_workflow", metadata={"code_mode_native": True})
    def comfyui_run_workflow(
        workflow_path: str,
        prompt: str = "",
        negative_prompt: str = "",
        seed: int = -1,
        auto_open_viewer: bool = True,
    ) -> dict[str, Any]:
        """Run any local ComfyUI workflow JSON (UI+Subgraph or API format) and pull up the output in the TUI Viewer."""
        return execute_comfyui_workflow_file(
            workflow_path,
            prompt=prompt,
            negative_prompt=negative_prompt,
            seed=seed,
            auto_open_viewer=auto_open_viewer,
        )

    @target.tool_plain(name="comfyui_list_outputs", metadata={"code_mode_native": True, "taint_safe_readonly": True})
    def comfyui_list_outputs(limit: int = 12) -> dict[str, Any]:
        """List recently generated ComfyUI output files with prompts, seeds, and paths."""
        return {"ok": True, "outputs": list_generated_outputs(limit=limit)}

    @target.tool_plain(name="comfyui_view_output", metadata={"code_mode_native": True})
    def comfyui_view_output(file_path: str = "") -> dict[str, Any]:
        """Open a generated image (or the most recent ComfyUI output if omitted) in the TUI Output Viewer."""
        target_path = (file_path or "").strip()
        if not target_path:
            recent = list_generated_outputs(limit=1)
            if not recent:
                return {"ok": False, "error": "No generated ComfyUI outputs found yet."}
            target_path = str(recent[0].get("file_path") or "")
        ok = open_output_in_tui_viewer(target_path)
        return {"ok": ok, "file_path": target_path, "viewer_opened": ok}

    @target.tool_plain(name="comfyui_install_nodes", metadata={"code_mode_native": True})
    def comfyui_install_nodes(packages: str = "", workflow_path: str = "", execute: bool = False) -> dict[str, Any]:
        """Check or install missing ComfyUI custom nodes via comfy-cli (dry-run unless execute=True)."""
        return install_workflow_custom_nodes(packages=packages, workflow_path=workflow_path, execute=execute)
