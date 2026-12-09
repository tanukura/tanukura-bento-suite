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
import mimetypes
import random
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tanukura_tui.cartridge import CartridgeSpec
from tanukura_tui.rom_genie import CheatCode, GeneratedOutput, ModelDownloadJob, model_display_alias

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
    stage_active_cheat_code,
)
from tanukura_bento.code_puppy.catalog import get_puppy_runtime_state_dir
from tanukura_bento.code_puppy.model_pipeline import (
    download_verify_and_link_models,
    resolve_and_link_cheat_models,
)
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
    "preflight_comfyui_workflow",
    "prepare_comfyui_workflow",
    "register_comfyui_tools_on_target",
    "resolve_comfyui_endpoint",
    "search_comfyui_workflows",
    "upload_media_to_comfyui",
]

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_GIB = float(1024**3)
_OBJ_INFO_LOCK = threading.Lock()
_OBJ_INFO_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_OBJ_INFO_TTL_S = 20.0
_SKIP_UI_TYPES = frozenset({"MarkdownNote", "Note", "PrimitiveNode"})
_CONTROL_AFTER_GEN_VALS = frozenset({"fixed", "increment", "decrement", "randomize"})
_PRIMITIVE_WIDGET_TYPES = frozenset(
    {
        "INT",
        "FLOAT",
        "STRING",
        "BOOLEAN",
        "COMBO",
        "LOAD3D",
        "LOAD3D_ANIMATION",
        "LOAD3D_CAMERA",
        "IMAGEUPLOAD",
    }
)
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"})
_MESH_EXTS = frozenset({".glb", ".gltf", ".obj", ".ply", ".stl", ".fbx", ".usdz", ".splat"})
_VIDEO_EXTS = frozenset({".mp4", ".webm", ".mkv", ".mov", ".avi"})
_AUDIO_EXTS = frozenset({".wav", ".flac", ".mp3", ".ogg", ".opus", ".m4a"})
_MODEL_LOADER_INPUT_KEYS = frozenset(
    {
        "unet_name",
        "ckpt_name",
        "clip_name",
        "clip_name1",
        "clip_name2",
        "clip_name3",
        "vae_name",
        "lora_name",
        "model_name",
        "control_net_name",
        "style_model_name",
        "gligen_name",
        "upscale_model",
    }
)
_OUTPUT_CLASS_TYPES = frozenset(
    {
        "SaveImage",
        "PreviewImage",
        "MaskPreview",
        "SaveAnimatedWEBP",
        "SaveAnimatedPNG",
        "SaveVideo",
        "SaveWEBM",
        "SaveAudio",
        "SaveAudioMP3",
        "SaveAudioOpus",
        "SaveAudioFLAC",
        "SaveAudioWAV",
        "SaveGLB",
        "SaveOBJ",
        "Save3D",
        "Save3DAdvanced",
        "SaveGaussianSplat",
        "SavePointCloud",
        "Preview3D",
        "Preview3DAdvanced",
        "VHS_VideoCombine",
    }
)
_FALLBACK_WIDGET_ORDERS: dict[str, tuple[str, ...]] = {
    "UNETLoader": ("unet_name", "weight_dtype"),
    "CLIPLoader": ("clip_name", "type", "device"),
    "DualCLIPLoader": ("clip_name1", "clip_name2", "type", "device"),
    "VAELoader": ("vae_name",),
    "CLIPVisionLoader": ("clip_name",),
    "CheckpointLoaderSimple": ("ckpt_name",),
    "LoraLoaderModelOnly": ("lora_name", "strength_model"),
    "LoraLoader": ("lora_name", "strength_model", "strength_clip"),
    "LoadBackgroundRemovalModel": ("model_name",),
    "LoadMoGeModel": ("model_name",),
    "ControlNetLoader": ("control_net_name",),
    "UpscaleModelLoader": ("model_name",),
    "LoadImage": ("image",),
    "LoadImageMask": ("image", "channel"),
    "LoadAudio": ("audio",),
    "LoadVideo": ("file",),
    "CLIPTextEncode": ("text",),
    "EmptyLatentImage": ("width", "height", "batch_size"),
    "EmptySD3LatentImage": ("width", "height", "batch_size"),
    "EmptyTrellis2LatentStructure": ("batch_size",),
    "KSampler": ("seed", "steps", "cfg", "sampler_name", "scheduler", "denoise"),
    "SaveImage": ("filename_prefix",),
    "SaveGLB": ("filename_prefix",),
    "Save3DAdvanced": ("filename_prefix", "viewport_state", "width", "height"),
    "SaveVideo": ("filename_prefix",),
    "SaveAudio": ("filename_prefix",),
    "PrimitiveInt": ("value",),
    "PrimitiveFloat": ("value",),
    "PrimitiveBoolean": ("value",),
    "PrimitiveString": ("value",),
    "PrimitiveStringMultiline": ("value",),
    "ComfySwitchNode": ("switch",),
    "ModelSamplingAuraFlow": ("shift",),
    "ModelSamplingSD3": ("shift",),
}

COMFYUI_TOOL_NAMES: tuple[str, ...] = (
    "comfyui_status",
    "comfyui_search_workflows",
    "comfyui_active_workflow",
    "comfyui_prepare_workflow",
    "comfyui_generate",
    "comfyui_run_workflow",
    "comfyui_list_outputs",
    "comfyui_view_output",
    "comfyui_install_nodes",
)

COMFYUI_AGENT_SYSTEM_PROMPT = (
    "Tanukura Holistic ComfyUI Studio & ROM Genie Workflow (ALL modalities: Image, Image-Edit, Image-to-3D, Video, Audio):\n"
    "Follow this universal 4-step workflow for ANY of the 278 ComfyUI ROM Genie Cheat Codes:\n"
    "1. **PREFLIGHT & CHECK** — Call `comfyui_prepare_workflow(cheat_code=...)` (or `comfyui_active_workflow(cheat_code=...)`) "
    "to verify ALL live `/object_info` nodes (missing custom nodes), ALL active model tensors (top-level + subgraphs), "
    "disk space, and required inputs (`prompt`, `input_image`, `input_audio`, `input_video`).\n"
    "2. **PROVISION IF MISSING** — If `missing_models` is non-empty, ask the user before downloading, then call "
    "`comfyui_prepare_workflow(cheat_code=..., auto_download=True)` to stream with live TUI `%` progress, HTTP Range "
    "pause/resume, `cipher-crest` SHA-256 verification, and `F:\\MODELS` hard-linking. If `missing_node_types` is non-empty, "
    "use `comfyui_install_nodes`.\n"
    "3. **EXECUTE ANY MODALITY** — Call `comfyui_generate(...)`:\n"
    "   - Text-to-Image / Video / Audio: pass `prompt=...` (tailored to architecture: anime booru tags for Anima, natural "
    "language for Z-Image-Turbo/Flux/Video, typography/layout for Ming-Image) and optional `negative_prompt`, `width`, `height`, `steps`, `cfg`, `seed`.\n"
    "   - **Image-to-3D (TRELLIS.2, Pixal3D, HY3D, MoGe) / Image-to-Image / Image-Edit / Image-to-Video**: pass the local "
    "image path as **`input_image=\"...\"`** (and optional `input_image_2`, `input_audio`, `input_video`) to `comfyui_generate`! "
    "NEVER pass a `.png`/`.jpg` file to `comfyui_run_workflow(workflow_path=...)` — `workflow_path` is ONLY for `.json` workflow files.\n"
    "   - You can pass `cheat_code=...` directly to `comfyui_generate` to target any Cheat Code in one call without extra round-trips.\n"
    "4. **REPORT & ITERATE** — Images auto-open in the TUI Output Viewer (`映 GENERATED OUTPUT VIEWER`). Report saved file paths "
    "(PNG/GLB/MP4/WAV), seed, model, elapsed time, and offer quick refinements."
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


def _invalidate_object_info_cache(base_url: str = "") -> None:
    with _OBJ_INFO_LOCK:
        if base_url:
            _OBJ_INFO_CACHE.pop(base_url.rstrip("/"), None)
        else:
            _OBJ_INFO_CACHE.clear()


def _get_object_info_cached(base_url: str, *, force_refresh: bool = False, timeout: float = 15.0) -> dict[str, Any]:
    """Fetch `GET /object_info` with a short 20s TTL cache to keep chained tool turns snappy."""
    key = base_url.rstrip("/")
    now = time.monotonic()
    if not force_refresh:
        with _OBJ_INFO_LOCK:
            hit = _OBJ_INFO_CACHE.get(key)
            if hit is not None and (now - hit[0]) <= _OBJ_INFO_TTL_S:
                return hit[1]
    data = _http_get_json(f"{key}/object_info", timeout=timeout)
    with _OBJ_INFO_LOCK:
        _OBJ_INFO_CACHE[key] = (now, data)
    return data


def upload_media_to_comfyui(
    base_url: str,
    file_path: str | Path,
    *,
    subfolder: str = "",
    overwrite: bool = True,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Upload a local image/audio/video file to ComfyUI's input dir via `POST /upload/image` (pure stdlib multipart)."""
    src = Path(file_path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Input media file not found: {src}")
    boundary = f"----TanukuraBoundary{uuid.uuid4().hex}"
    mime = mimetypes.guess_type(src.name)[0] or "application/octet-stream"
    file_bytes = src.read_bytes()

    parts: list[bytes] = []
    fields = {"type": "input", "overwrite": "true" if overwrite else "false"}
    if subfolder:
        fields["subfolder"] = subfolder
    for k, v in fields.items():
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
        )
    parts.append(
        (
            f"--{boundary}\r\n"
            f"Content-Disposition: form-data; name=\"image\"; filename=\"{src.name}\"\r\n"
            f"Content-Type: {mime}\r\n\r\n"
        ).encode()
        + file_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)

    url = f"{base_url.rstrip('/')}/upload/image"
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            parsed = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} uploading {src.name} to {url}: {err_body[:400]}") from exc
    if not isinstance(parsed, dict) or not parsed.get("name"):
        raise RuntimeError(f"Unexpected ComfyUI /upload/image response for {src.name}: {parsed}")
    uploaded_name = str(parsed["name"])
    sub = str(parsed.get("subfolder") or "").strip()
    comfy_ref = f"{sub}/{uploaded_name}" if sub else uploaded_name
    return {"ok": True, "name": uploaded_name, "subfolder": sub, "comfy_ref": comfy_ref, "source_path": str(src)}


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
            tokens = [t for t in low.replace("-", " ").replace("_", " ").replace(".", " ").split() if t]
            cheat = next(
                (c for c in spec.cheat_codes if c.template_id.lower() == low),
                None,
            )
            if cheat is None:
                cheat = next(
                    (c for c in spec.cheat_codes if low in c.name.lower() or low in c.template_id.lower()),
                    None,
                )
            if cheat is None and tokens:
                def _hay(c: CheatCode) -> str:
                    return f"{c.code} {c.name} {c.group} {c.template_id} {c.description}".lower().replace("_", " ").replace("-", " ")

                cheat = next((c for c in spec.cheat_codes if all(t in _hay(c) for t in tokens)), None)
    if cheat is None:
        cheat = spec.active_cheat
    return spec, cheat


def search_comfyui_workflows(
    query: str = "",
    *,
    group: str = "",
    limit: int = 12,
    check_ready: bool = False,
) -> dict[str, Any]:
    """Search the 278 ComfyUI ROM Genie workflows by plain English (e.g. '3d', 'anime', 'video', 'edit', 'audio')."""
    spec, active = _active_cart_and_cheat()
    if spec is None:
        return {"ok": False, "error": "No ComfyUI cartridge found.", "matches": []}

    q = (query or "").strip().lower()
    grp = (group or "").strip().lower()
    tokens = [t for t in q.replace("-", " ").replace("_", " ").replace(".", " ").split() if t]
    cdir = _easel_comfyui_dir()

    matches: list[CheatCode] = []
    for c in spec.cheat_codes:
        if grp and grp != "all" and grp not in c.group.lower():
            continue
        if tokens:
            hay = f"{c.code} {c.name} {c.group} {c.template_id} {c.description}".lower().replace("_", " ").replace("-", " ")
            if not all(t in hay for t in tokens):
                continue
        matches.append(c)

    # Prefer active cheat / exact-ish name hits first
    if q:
        matches.sort(
            key=lambda c: (
                0 if (q in c.name.lower()) else 1,
                0 if (active is not None and c.code == active.code) else 1,
                c.name.lower(),
            )
        )

    out_rows: list[dict[str, Any]] = []
    for c in matches[: max(1, min(30, int(limit)))]:
        row: dict[str, Any] = {
            "code": c.code,
            "name": c.name,
            "group": c.group,
            "template_id": c.template_id,
            "placement": c.placement.label,
            "active": bool(active is not None and c.code == active.code),
        }
        if check_ready:
            plan = resolve_and_link_cheat_models(spec, c, comfyui_dir=cdir)
            row["ready"] = len(plan.missing_items) == 0
            row["models_ready"] = plan.ready_count
            row["models_total"] = len(plan.items)
            row["missing_count"] = len(plan.missing_items)
        out_rows.append(row)

    groups = sorted({c.group for c in spec.cheat_codes if c.group})
    return {
        "ok": True,
        "query": query,
        "total_matches": len(matches),
        "shown": len(out_rows),
        "available_groups": groups,
        "matches": out_rows,
    }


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


def _is_widget_input_spec(spec_entry: Any) -> bool:
    """Return True if an `/object_info` input spec represents a serialized `widgets_values` widget (not a pure link socket)."""
    if not isinstance(spec_entry, list) or not spec_entry:
        return False
    opts = spec_entry[1] if len(spec_entry) > 1 and isinstance(spec_entry[1], dict) else {}
    if opts.get("forceInput") is True:
        return False
    first = spec_entry[0]
    if isinstance(first, list):
        return True
    if isinstance(first, str):
        up = first.upper()
        if up in _PRIMITIVE_WIDGET_TYPES:
            return True
        if any(k in opts for k in ("options", "default", "multiline", "min", "max", "image_upload", "audio_upload", "video_upload")):
            return True
    return False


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
                if _is_widget_input_spec(spec_entry):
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
    input_image: str | None = None,
    input_image_2: str | None = None,
    input_audio: str | None = None,
    input_video: str | None = None,
    width: int | None = None,
    height: int | None = None,
    steps: int | None = None,
    cfg: float | None = None,
    seed: int | None = None,
    filename_prefix: str | None = None,
    use_turbo: bool | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Compile ANY ComfyUI UI/Subgraph (or API) workflow JSON into an executable `/prompt` graph.

    Works holistically across Text-to-Image, Image-to-3D (TRELLIS.2, Pixal3D, HY3D, MoGe),
    Image-Edit, Video, Audio, and ControlNet workflows:
    - Expands `definitions.subgraphs[]` recursively and resolves `Reroute` / bypassed nodes.
    - Statically folds `ComfySwitchNode` branches and prunes unreachable dead branches.
    - Detects required inputs (`LoadImage`, `LoadAudio`, `LoadVideo`, `CLIPTextEncode`) and
      wires uploaded `input_image` / `input_image_2` / `input_audio` / `input_video`.
    - Validates every active node against live `/object_info` (`missing_node_types`, `missing_node_packages`)
      and every active model loader against live `/object_info` COMBO choices (`substitutions`,
      `missing_combo_models`, `active_models`).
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
        "load_image_nodes": [],
        "load_audio_nodes": [],
        "load_video_nodes": [],
        "has_prompt_node": False,
        "output_modalities": [],
        "missing_node_types": [],
        "missing_node_packages": [],
        "missing_combo_models": [],
        "active_models": [],
    }
    node_pkg_map: dict[str, str] = {}

    if _is_api_prompt_format(workflow):
        api_graph: dict[str, dict[str, Any]] = copy.deepcopy(workflow)
    else:
        flat_nodes, input_links = _flatten_ui_graph(workflow)

        # Record custom-node package hints (`cnr_id` / `aux_id`) before compiling
        for nid, node in flat_nodes.items():
            props = node.get("properties") if isinstance(node.get("properties"), dict) else {}
            pkg = str(props.get("cnr_id") or props.get("aux_id") or "").strip()
            if pkg and pkg.lower() != "comfy-core":
                node_pkg_map[nid] = pkg

        # Pass through Reroute and bypassed (mode == 4) nodes cleanly.
        # Bypassed source nodes with NO incoming links (e.g. Flux Kontext's optional second
        # LoadImage node 191) are omitted so optional downstream sockets like ImageStitch.image2
        # stay unwired unless the caller explicitly supplied `input_image_2`.
        active_load_imgs = sum(
            1
            for n in flat_nodes.values()
            if str(n.get("type") or "") in ("LoadImage", "LoadImageMask")
            and int(n.get("mode") or 0) == 0
        )
        unbypass_extra_img = bool(input_image_2) and active_load_imgs == 1
        unbypassed_img_count = 0

        passthrough: dict[str, tuple[str, int]] = {}
        omitted_bypassed: set[str] = set()
        for nid, node in list(flat_nodes.items()):
            ntype = str(node.get("type") or "")
            is_bypassed = int(node.get("mode") or 0) == 4
            if ntype == "Reroute" or is_bypassed:
                if (
                    is_bypassed
                    and ntype in ("LoadImage", "LoadImageMask")
                    and unbypass_extra_img
                    and unbypassed_img_count == 0
                ):
                    unbypassed_img_count += 1
                    continue
                linked_in: tuple[str, int] | None = None
                for slot_i in range(len(node.get("inputs") or [])):
                    if (nid, slot_i) in input_links:
                        linked_in = input_links[(nid, slot_i)]
                        break
                if linked_in is not None:
                    passthrough[nid] = linked_in
                elif is_bypassed:
                    omitted_bypassed.add(nid)

        def _resolve_ep(ep: tuple[str, int]) -> tuple[str, int]:
            seen: set[str] = set()
            cur = ep
            while cur[0] in passthrough and cur[0] not in seen:
                seen.add(cur[0])
                cur = passthrough[cur[0]]
            return cur

        api_graph = {}
        for nid, node in flat_nodes.items():
            if nid in passthrough or nid in omitted_bypassed:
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
                    if orig_id in omitted_bypassed:
                        continue
                    inp_name = str(inp_def.get("name") or "")
                    if inp_name:
                        inputs_dict[inp_name] = [orig_id, orig_slot]

            api_graph[nid] = {"class_type": ctype, "inputs": inputs_dict}

    # Optional override for `PrimitiveBoolean` / `ComfySwitchNode` ONLY when explicitly requested (`use_turbo is not None`)
    # and ONLY on workflows that actually contain a LoRA / turbo branch (never clobbering unrelated 3D/model switches!).
    if use_turbo is not None:
        has_lora_branch = any(
            "lora" in str(n.get("class_type") or "").lower() for n in api_graph.values()
        )
        if has_lora_branch:
            for node_api in api_graph.values():
                if node_api.get("class_type") == "PrimitiveBoolean":
                    node_api["inputs"]["value"] = bool(use_turbo)
                elif node_api.get("class_type") == "ComfySwitchNode" and not isinstance(
                    node_api["inputs"].get("switch"), list
                ):
                    node_api["inputs"]["switch"] = bool(use_turbo)

    # Statically fold `ComfySwitchNode` (multi-pass for chained switches) when `switch` is a literal bool or `PrimitiveBoolean`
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

    for _pass in range(4):
        switch_rewire: dict[str, Any] = {}
        for nid, node_api in list(api_graph.items()):
            if node_api.get("class_type") == "ComfySwitchNode":
                inps = node_api.get("inputs") or {}
                flag = _static_bool(inps.get("switch"))
                if flag is not None:
                    chosen = inps.get("on_true") if flag else inps.get("on_false")
                    if chosen is not None:
                        switch_rewire[nid] = chosen
        if not switch_rewire:
            break
        changed_any = False
        for node_api in api_graph.values():
            inps = node_api.get("inputs") or {}
            for k, v in list(inps.items()):
                if isinstance(v, list) and len(v) == 2 and str(v[0]) in switch_rewire:
                    inps[k] = switch_rewire[str(v[0])]
                    changed_any = True
        if not changed_any:
            break

    # Apply prompt / negative_prompt / input_image / input_audio / input_video / size / steps / cfg / seed / prefix
    # Follow indirect prompt links (e.g. CLIPTextEncode.text -> PrimitiveStringMultiline),
    # multi-encoder Flux nodes (`CLIPTextEncodeFlux` clip_l + t5xxl), and conditioning wrappers
    # (`FluxGuidance`, `ReferenceLatent`, `FluxKontextMultiReferenceLatentMethod`,
    # `InstructPixToPixConditioning`, `InpaintModelConditioning`, `BasicGuider`, `CFGGuider`, etc.).
    _PROMPT_KEYS = ("text", "prompt", "tags", "caption")

    def _is_prompt_node(node: dict[str, Any] | None) -> bool:
        if not node:
            return False
        ctype = str(node.get("class_type") or "")
        inps = node.get("inputs") or {}
        if ctype == "CLIPTextEncodeFlux" and ("clip_l" in inps or "t5xxl" in inps):
            return True
        return any(k in inps for k in _PROMPT_KEYS)

    def _trace_prompt_nodes(start_ids: set[str], *, polarity: str) -> set[str]:
        """Walk upstream through conditioning/guider wrappers to find actual prompt-encoding nodes."""
        found: set[str] = set()
        visited: set[str] = set()
        queue: list[str] = list(start_ids)
        cond_keys = (
            ("positive", "conditioning", "conditioning_1", "conditioning_2", "conditioning_to", "conditioning_from", "cond")
            if polarity == "positive"
            else ("negative", "conditioning", "conditioning_1", "conditioning_2", "conditioning_to", "conditioning_from", "cond")
        )
        while queue:
            cid = queue.pop(0)
            if cid in visited:
                continue
            visited.add(cid)
            node = api_graph.get(cid)
            if not node:
                continue
            ctype = str(node.get("class_type") or "")
            if polarity == "negative" and ctype == "ConditioningZeroOut":
                # ConditioningZeroOut zeros out the positive prompt — never treat its upstream as negative!
                continue
            if _is_prompt_node(node):
                found.add(cid)
                continue
            inps = node.get("inputs") or {}
            # If a wrapper exposes both positive & negative (e.g. InpaintModelConditioning / InstructPixToPixConditioning),
            # only follow the matching polarity socket so positive and negative prompts never cross-wire!
            if "positive" in inps and "negative" in inps:
                ref = inps.get(polarity)
                if isinstance(ref, list) and len(ref) == 2:
                    queue.append(str(ref[0]))
                continue
            for ck in cond_keys:
                ref = inps.get(ck)
                if isinstance(ref, list) and len(ref) == 2:
                    queue.append(str(ref[0]))
        return found

    pos_roots: set[str] = set()
    neg_roots: set[str] = set()
    for node_api in api_graph.values():
        ctype = str(node_api.get("class_type") or "")
        inps = node_api.get("inputs") or {}
        for key, bucket in (("positive", pos_roots), ("negative", neg_roots)):
            ref = inps.get(key)
            if isinstance(ref, list) and len(ref) == 2:
                bucket.add(str(ref[0]))
        if ctype == "BasicGuider":
            ref = inps.get("conditioning")
            if isinstance(ref, list) and len(ref) == 2:
                pos_roots.add(str(ref[0]))
        elif "guider" in inps:
            ref = inps.get("guider")
            if isinstance(ref, list) and len(ref) == 2:
                gnode = api_graph.get(str(ref[0]))
                if gnode:
                    ginps = gnode.get("inputs") or {}
                    for gk, gbucket in (("positive", pos_roots), ("conditioning", pos_roots), ("negative", neg_roots)):
                        gref = ginps.get(gk)
                        if isinstance(gref, list) and len(gref) == 2:
                            gbucket.add(str(gref[0]))

    pos_clip_ids = _trace_prompt_nodes(pos_roots, polarity="positive")
    neg_clip_ids = _trace_prompt_nodes(neg_roots, polarity="negative") - pos_clip_ids

    if not pos_clip_ids:
        clip_nodes = [
            nid
            for nid, n in api_graph.items()
            if n.get("class_type") == "CLIPTextEncode"
            or "textencode" in str(n.get("class_type") or "").lower()
        ]
        if clip_nodes:
            pos_clip_ids.add(clip_nodes[0])
            if len(clip_nodes) > 1 and not neg_clip_ids:
                neg_clip_ids.add(clip_nodes[1])
        else:
            # Fallback for non-CLIP prompt-driven nodes (e.g. local `TextGenerateV2` LLM templates or
            # direct API generator nodes with a `prompt`/`text` widget and no KSampler/CLIPTextEncode).
            _NON_PROMPT_NODES = {
                "PreviewAny",
                "ShowText",
                "ShowText|pysssss",
                "MarkdownNote",
                "Note",
                "PrimitiveString",
                "PrimitiveStringMultiline",
                "SaveText",
            }
            direct_prompt_nodes = [
                nid
                for nid, n in api_graph.items()
                if "prompt" in (n.get("inputs") or {})
                and str(n.get("class_type") or "") not in _NON_PROMPT_NODES
            ]
            if not direct_prompt_nodes:
                direct_prompt_nodes = [
                    nid
                    for nid, n in api_graph.items()
                    if any(k in (n.get("inputs") or {}) for k in ("text", "tags", "caption"))
                    and str(n.get("class_type") or "") not in _NON_PROMPT_NODES
                ]
            if direct_prompt_nodes:
                pos_clip_ids.add(direct_prompt_nodes[0])

    def _set_or_read_text(node_id: str, new_val: str | None) -> str:
        node = api_graph.get(node_id)
        if not node:
            return ""
        inps = node.get("inputs") or {}
        if str(node.get("class_type") or "") == "CLIPTextEncodeFlux" and ("clip_l" in inps or "t5xxl" in inps):
            if new_val is not None:
                for fk in ("clip_l", "t5xxl"):
                    if fk in inps:
                        cur = inps[fk]
                        if isinstance(cur, list) and len(cur) == 2:
                            src = api_graph.get(str(cur[0]))
                            if src and "value" in (src.get("inputs") or {}):
                                src["inputs"]["value"] = new_val
                                continue
                        inps[fk] = new_val
                return new_val
            for fk in ("t5xxl", "clip_l"):
                val = inps.get(fk)
                if isinstance(val, str) and val.strip():
                    return val
            return ""
        for pkey in _PROMPT_KEYS:
            if pkey in inps:
                cur = inps[pkey]
                if isinstance(cur, list) and len(cur) == 2:
                    src = api_graph.get(str(cur[0]))
                    if src and "value" in (src.get("inputs") or {}):
                        if new_val is not None:
                            src["inputs"]["value"] = new_val
                            return new_val
                        return str(src["inputs"].get("value") or "")
                if new_val is not None:
                    inps[pkey] = new_val
                    return new_val
                return str(cur) if isinstance(cur, str) else ""
        return ""

    if pos_clip_ids:
        meta["has_prompt_node"] = any(_is_prompt_node(api_graph.get(cid)) for cid in pos_clip_ids)

    if prompt is not None and prompt.strip():
        clean_p = prompt.strip()
        for cid in pos_clip_ids:
            val = _set_or_read_text(cid, clean_p)
            if val:
                meta["applied_prompt"] = val
    else:
        for cid in pos_clip_ids:
            val = _set_or_read_text(cid, None)
            if val:
                meta["applied_prompt"] = val
                break

    if negative_prompt is not None and negative_prompt.strip():
        clean_n = negative_prompt.strip()
        for cid in neg_clip_ids:
            val = _set_or_read_text(cid, clean_n)
            if val:
                meta["applied_negative_prompt"] = val
    else:
        for cid in neg_clip_ids:
            val = _set_or_read_text(cid, None)
            if val:
                meta["applied_negative_prompt"] = val
                break

    # Wire multi-modal media inputs (`LoadImage`, `LoadImageMask`, `LoadAudio`, `LoadVideo`)
    img_inputs = [v for v in (input_image, input_image_2) if v]
    img_idx = 0
    for _nid, node_api in api_graph.items():
        ctype = str(node_api.get("class_type") or "")
        inps = node_api.get("inputs") or {}
        if ctype in ("LoadImage", "LoadImageMask"):
            if img_idx < len(img_inputs):
                inps["image"] = img_inputs[img_idx]
                img_idx += 1
        elif ctype in ("LoadAudio",) and input_audio:
            inps["audio"] = input_audio
        elif ctype in ("LoadVideo", "VHS_LoadVideo") and input_video:
            if "file" in inps or ctype == "LoadVideo":
                inps["file"] = input_video
            else:
                inps["video"] = input_video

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
        elif ctype in ("SaveImage", "SaveGLB", "Save3DAdvanced", "SaveVideo", "SaveAudio", "SaveAudioMP3", "SaveAudioFLAC", "SaveAudioWAV") and filename_prefix:
            inps["filename_prefix"] = str(filename_prefix)

    # Prune dead / unreachable nodes (e.g. un-selected LoraLoaderModelOnly or inactive branch on ComfySwitchNode!)
    out_roots: list[str] = []
    out_mods: set[str] = set()
    for nid, node_api in api_graph.items():
        ctype = str(node_api.get("class_type") or "")
        info = obj_info.get(ctype)
        is_out = ctype in _OUTPUT_CLASS_TYPES or (isinstance(info, dict) and bool(info.get("output_node")))
        if is_out:
            out_roots.append(nid)
            low_c = ctype.lower()
            if any(k in low_c for k in ("3d", "glb", "obj", "mesh", "splat", "pointcloud")):
                out_mods.add("3d_mesh")
            elif any(k in low_c for k in ("video", "webm", "animated")):
                out_mods.add("video")
            elif "audio" in low_c:
                out_mods.add("audio")
            elif any(k in low_c for k in ("image", "mask")):
                out_mods.add("image")
    meta["output_modalities"] = sorted(out_mods)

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

    # Collect active media input nodes, active model references, missing node types, & compatible substitutions
    missing_nodes_seen: set[str] = set()
    missing_pkgs_seen: set[str] = set()
    active_models_seen: set[str] = set()
    for nid, node_api in api_graph.items():
        ctype = str(node_api.get("class_type") or "")
        inps = node_api.get("inputs") or {}
        if ctype in ("LoadImage", "LoadImageMask"):
            meta["load_image_nodes"].append({"node": nid, "class_type": ctype, "image": str(inps.get("image") or "")})
        elif ctype == "LoadAudio":
            meta["load_audio_nodes"].append({"node": nid, "class_type": ctype, "audio": str(inps.get("audio") or "")})
        elif ctype in ("LoadVideo", "VHS_LoadVideo"):
            meta["load_video_nodes"].append({"node": nid, "class_type": ctype, "file": str(inps.get("file") or inps.get("video") or "")})

        if ctype in ("UNETLoader", "CheckpointLoaderSimple"):
            raw_m = inps.get("unet_name") or inps.get("ckpt_name")
            if isinstance(raw_m, str) and not meta["primary_model"]:
                meta["primary_model"] = raw_m

        for inp_k, inp_v in inps.items():
            if isinstance(inp_v, str) and (
                inp_k in _MODEL_LOADER_INPUT_KEYS
                or inp_v.lower().endswith((".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".gguf", ".onnx"))
            ):
                base_m = Path(inp_v).name
                if base_m and base_m.lower() not in active_models_seen:
                    active_models_seen.add(base_m.lower())
                    meta["active_models"].append(base_m)

        if obj_info and ctype not in obj_info:
            if ctype not in missing_nodes_seen:
                missing_nodes_seen.add(ctype)
                meta["missing_node_types"].append(ctype)
            pkg = node_pkg_map.get(nid)
            if pkg and pkg not in missing_pkgs_seen:
                missing_pkgs_seen.add(pkg)
                meta["missing_node_packages"].append(pkg)
            continue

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
            elif val not in choices and inp_name in _MODEL_LOADER_INPUT_KEYS:
                meta["missing_combo_models"].append({"node": ctype, "input": inp_name, "wanted": val})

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


def _classify_output_modality(filename: str, kind: str = "") -> str:
    ext = Path(filename).suffix.lower()
    if ext in _MESH_EXTS or kind.lower() in ("3d", "mesh", "meshes", "models", "result"):
        return "3d_mesh"
    if ext in _VIDEO_EXTS or kind.lower() in ("videos", "gifs"):
        return "video"
    if ext in _AUDIO_EXTS or kind.lower() == "audio":
        return "audio"
    if ext in _IMAGE_EXTS or kind.lower() == "images":
        return "image"
    return "file"


def _flatten_history_outputs(outputs: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect ALL saved outputs from ComfyUI `/history` across images, 3D meshes (`Save3DAdvanced`/`SaveGLB`), videos, & audio."""
    files: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for node_id, node_out in (outputs or {}).items():
        if not isinstance(node_out, dict):
            continue
        for kind, val in node_out.items():
            if not isinstance(val, list):
                continue
            for item in val:
                if not isinstance(item, dict) or not item.get("filename"):
                    continue
                fname = str(item["filename"])
                sub = str(item.get("subfolder") or "")
                ftype = str(item.get("type") or "output")
                dedupe_key = (ftype, sub, fname)
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                files.append(
                    {
                        "node": str(node_id),
                        "kind": str(kind),
                        "modality": _classify_output_modality(fname, str(kind)),
                        "filename": fname,
                        "subfolder": sub,
                        "type": ftype,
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


def _load_workflow_json_safely(wf_path: Path) -> tuple[dict[str, Any] | None, str]:
    """Read and parse a ComfyUI workflow JSON safely — never crashing with raw JSONDecodeError on media files."""
    if not wf_path.is_file():
        return None, f"Workflow file not found: {wf_path}"
    ext = wf_path.suffix.lower()
    if ext in _IMAGE_EXTS:
        return (
            None,
            f"'{wf_path.name}' is an image file ({ext}), NOT a ComfyUI workflow `.json`! "
            "To feed this image into the active workflow (e.g. TRELLIS.2 Image-to-3D, Image-Edit, Image-to-Video), "
            f"call `comfyui_generate(input_image={str(wf_path)!r}, ...)` instead.",
        )
    if ext in _VIDEO_EXTS or ext in _AUDIO_EXTS or ext in _MESH_EXTS:
        return (
            None,
            f"'{wf_path.name}' is a media/3D file ({ext}), NOT a ComfyUI workflow `.json`! "
            "Pass it via `input_video` / `input_audio` to `comfyui_generate(...)` instead.",
        )
    try:
        raw = json.loads(wf_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return None, f"Invalid ComfyUI workflow JSON '{wf_path.name}': {exc}"
    if not isinstance(raw, dict):
        return None, f"Workflow JSON '{wf_path.name}' must be a JSON object, got {type(raw).__name__}."
    return raw, ""


def _sync_active_cheat_to_deck(spec: CartridgeSpec, cheat: CheatCode) -> None:
    """Keep live TUI deck & `active_cheat_code.json` synchronized when an agent targets a specific Cheat Code."""
    try:
        updated = spec.with_active_cheat(cheat.code)
        shared_cartridge_library().save(updated)
        stage_active_cheat_code(updated, cheat)
    except Exception:  # noqa: BLE001
        pass
    try:
        from tanukura_bento.code_puppy.bento_editor import _STATE

        frame = _STATE.get("frame")
        deck = getattr(getattr(frame, "tts", None), "deck", None)
        if deck is not None and deck.inserted is not None and deck.inserted.application == "comfyui":
            cur = deck.inserted.active_cheat
            if cur is None or cur.code.upper() != cheat.code.upper():
                deck.select_cheat_code(cheat.code)
    except Exception:  # noqa: BLE001
        pass


def preflight_comfyui_workflow(
    *,
    cheat_code: str = "",
    workflow_path: str = "",
    use_turbo: bool | None = None,
    force_refresh_object_info: bool = False,
) -> dict[str, Any]:
    """Holistic universal preflight for ANY of the 278 ComfyUI templates or arbitrary `.json` workflows.

    Checks ALL four gates before execution:
    1. Live ComfyUI endpoint reachability & `/object_info` schema.
    2. EVERY active node `class_type` against live `/object_info` (missing custom nodes & `cnr_id`/`aux_id`).
    3. EVERY active model dependency (static + subgraph `properties.models` + loader widgets) against
       `F:\\MODELS` vault (auto-hard-linking vault hits!) and live `/object_info` COMBO choices.
    4. Workflow modality, required inputs (`prompt`, `input_image`, `input_audio`, `input_video`),
       and expected output modalities (`image`, `3d_mesh`, `video`, `audio`).
    """
    cdir = _easel_comfyui_dir()
    spec: CartridgeSpec | None = None
    cheat: CheatCode | None = None
    wf: dict[str, Any] | None = None
    tpl_path: Path | None = None

    if workflow_path:
        tpl_path = Path(workflow_path).expanduser()
        wf, err = _load_workflow_json_safely(tpl_path)
        if wf is None:
            return {"ok": False, "ready": False, "error": err}
        spec, cheat = _active_cart_and_cheat()
    else:
        spec, cheat = _active_cart_and_cheat(cheat_code)
        if spec is None or cheat is None:
            return {"ok": False, "ready": False, "error": "No ComfyUI cartridge or Cheat Code found."}
        tpl_path = _index_local_comfyui_template_jsons(cdir).get((cheat.template_id or "").lower()) if cdir else None
        if tpl_path is None or not tpl_path.is_file():
            return {
                "ok": False,
                "ready": False,
                "cheat_code": cheat.code,
                "cheat_name": cheat.name,
                "template_id": cheat.template_id,
                "error": f"Local ComfyUI workflow JSON not found for template '{cheat.template_id}' ({cheat.code}).",
            }
        wf, err = _load_workflow_json_safely(tpl_path)
        if wf is None:
            return {"ok": False, "ready": False, "error": err}

    # Gate A: Auto-link any vault hits from F:\MODELS into ComfyUI before compiling
    plan = resolve_and_link_cheat_models(spec, cheat, comfyui_dir=cdir) if (spec and cheat and not workflow_path) else None
    newly_linked = [it.dep.name for it in (plan.items if plan else ()) if it.status == "newly_linked"]
    if newly_linked:
        _invalidate_object_info_cache()

    ep, online, _ = resolve_comfyui_endpoint(spec, cheat, auto_start=False)
    obj_info: dict[str, Any] = {}
    if online:
        try:
            obj_info = _get_object_info_cached(ep, force_refresh=force_refresh_object_info or bool(newly_linked))
        except Exception:  # noqa: BLE001
            obj_info = {}

    api_prompt, meta = compile_ui_workflow_to_api_prompt(wf, obj_info or None, use_turbo=use_turbo)

    # Distinguish active blocking missing models from optional pruned-branch models (e.g. disabled Turbo LoRA)
    active_model_names = {m.lower() for m in meta.get("active_models") or ()}
    missing_models: list[dict[str, Any]] = []
    optional_missing: list[dict[str, Any]] = []
    seen_missing: set[str] = set()
    if plan is not None:
        for it in plan.missing_items:
            low = it.dep.name.lower()
            entry = {
                "name": it.dep.name,
                "directory": it.dep.directory,
                "size_gb": it.size_gb or it.dep.size_gb,
                "url": it.dep.url,
            }
            if active_model_names and low not in active_model_names:
                optional_missing.append(entry)
            else:
                seen_missing.add(low)
                missing_models.append(entry)

    # Also catch any active loader COMBO choice missing from live `/object_info` even if absent from `properties.models`!
    for miss_combo in meta.get("missing_combo_models") or ():
        wanted = Path(str(miss_combo.get("wanted") or "")).name
        if wanted and wanted.lower() not in seen_missing:
            seen_missing.add(wanted.lower())
            missing_models.append(
                {
                    "name": wanted,
                    "directory": miss_combo.get("node", ""),
                    "size_gb": 0.0,
                    "url": "",
                    "from_live_object_info": True,
                }
            )

    missing_nodes = list(meta.get("missing_node_types") or [])
    missing_pkgs = list(meta.get("missing_node_packages") or [])
    if cheat is not None:
        for pkg in cheat.custom_nodes:
            if pkg and pkg not in missing_pkgs and missing_nodes:
                missing_pkgs.append(pkg)

    load_imgs = list(meta.get("load_image_nodes") or [])
    load_auds = list(meta.get("load_audio_nodes") or [])
    load_vids = list(meta.get("load_video_nodes") or [])
    out_mods = list(meta.get("output_modalities") or [])
    has_prompt = bool(meta.get("has_prompt_node"))

    inputs_needed: list[str] = []
    if has_prompt:
        inputs_needed.append("prompt")
    if load_imgs:
        inputs_needed.append("input_image")
        if len(load_imgs) > 1:
            inputs_needed.append("input_image_2")
    if load_auds:
        inputs_needed.append("input_audio")
    if load_vids:
        inputs_needed.append("input_video")

    if "3d_mesh" in out_mods and load_imgs:
        modality = "image_to_3d"
    elif "video" in out_mods and load_imgs:
        modality = "image_to_video"
    elif "video" in out_mods:
        modality = "text_to_video"
    elif "audio" in out_mods:
        modality = "audio"
    elif load_imgs and has_prompt:
        modality = "image_edit_or_i2i"
    elif load_imgs:
        modality = "image_processing"
    else:
        modality = "text_to_image"

    ready = (not missing_models) and (not missing_nodes)
    next_actions: list[str] = []
    if not online:
        next_actions.append("ComfyUI server is offline — boot COMFYUI cart in [TTS] or `/t comfy start` (or `auto_start=True`).")
    if missing_nodes:
        next_actions.append(
            f"Missing {len(missing_nodes)} node type(s) on live ComfyUI: {', '.join(missing_nodes[:6])}. "
            "Run `comfyui_install_nodes` (or update ComfyUI)."
        )
    if missing_models:
        names = ", ".join(m["name"] for m in missing_models[:6])
        next_actions.append(
            f"Missing {len(missing_models)} active model(s): {names}. "
            "Ask user to approve download, then call `comfyui_prepare_workflow(auto_download=True)` (or press [Y] in TUI)."
        )
    if ready:
        arg_hint = ", ".join(f"{k}=..." for k in inputs_needed) or "prompt=..."
        next_actions.append(f"Ready to run! Call `comfyui_generate({arg_hint})` directly.")

    return {
        "ok": True,
        "ready": ready,
        "online": online,
        "endpoint": ep,
        "cheat_code": cheat.code if cheat else "",
        "cheat_name": cheat.name if cheat else (tpl_path.stem if tpl_path else ""),
        "template_id": cheat.template_id if cheat else "",
        "template_json": str(tpl_path) if tpl_path else "",
        "modality": modality,
        "inputs_needed": inputs_needed,
        "output_modalities": out_mods,
        "compiled_node_count": len(api_prompt),
        "active_models": list(meta.get("active_models") or []),
        "newly_linked_from_vault": newly_linked,
        "substitutions": list(meta.get("substitutions") or []),
        "missing_models": missing_models,
        "optional_missing_models": optional_missing,
        "missing_node_types": missing_nodes,
        "missing_custom_node_packages": missing_pkgs,
        "has_disk_space": plan.has_disk_space if plan is not None else True,
        "required_download_gb": plan.required_download_gb if plan is not None else 0.0,
        "vault_free_gb": plan.vault_free_gb if plan is not None else 0.0,
        "defaults": {
            "prompt": meta.get("applied_prompt", ""),
            "negative_prompt": meta.get("applied_negative_prompt", ""),
            "width": meta.get("width", 0),
            "height": meta.get("height", 0),
            "steps": meta.get("steps", 0),
            "cfg": meta.get("cfg", 0.0),
            "primary_model": meta.get("primary_model", ""),
            "default_input_images": [n["image"] for n in load_imgs if n.get("image")],
        },
        "next_actions": next_actions,
    }


def prepare_comfyui_workflow(
    *,
    cheat_code: str = "",
    workflow_path: str = "",
    auto_download: bool = False,
    install_missing_nodes: bool = False,
    use_turbo: bool | None = None,
) -> dict[str, Any]:
    """Holistic workflow preparation: preflight -> stage Cheat Code -> download missing weights -> install nodes -> re-verify."""
    spec, cheat = _active_cart_and_cheat(cheat_code)
    if cheat_code and spec is not None and cheat is not None:
        _sync_active_cheat_to_deck(spec, cheat)

    pre = preflight_comfyui_workflow(
        cheat_code=cheat_code,
        workflow_path=workflow_path,
        use_turbo=use_turbo,
    )
    if not pre.get("ok"):
        return pre

    # 1. Handle missing models via the canonical streaming + cipher-crest SHA-256 + vault hard-link pipeline
    if pre.get("missing_models") and spec is not None and cheat is not None and not workflow_path:
        cdir = _easel_comfyui_dir()
        plan = resolve_and_link_cheat_models(spec, cheat, comfyui_dir=cdir)
        if not auto_download:
            # Surface interactive [Y] download confirmation bento in the live TUI right away!
            try:
                from tanukura_bento.code_puppy.bento_editor import _STATE

                frame = _STATE.get("frame")
                deck = getattr(getattr(frame, "tts", None), "deck", None)
                if deck is not None:
                    deck.check_active_manifest(spec=spec, cheat=cheat, force=True)
            except Exception:  # noqa: BLE001
                pass
            pre["tui_download_prompt_opened"] = True
        else:
            if not plan.has_disk_space:
                return {
                    **pre,
                    "ok": False,
                    "ready": False,
                    "error": plan.summary,
                }
            job = ModelDownloadJob.from_plan(spec.cart_id, spec.name, cheat.code, cheat.name, plan)
            job.begin_download()
            try:
                from tanukura_bento.code_puppy.bento_editor import _STATE

                frame = _STATE.get("frame")
                deck = getattr(getattr(frame, "tts", None), "deck", None)
                if deck is not None:
                    deck.download_job = job
            except Exception:  # noqa: BLE001
                pass
            dl_plan = download_verify_and_link_models(spec, cheat, plan, comfyui_dir=cdir, job=job)
            _invalidate_object_info_cache()
            pre = preflight_comfyui_workflow(
                cheat_code=cheat_code,
                workflow_path=workflow_path,
                use_turbo=use_turbo,
                force_refresh_object_info=True,
            )
            pre["download_result"] = {
                "summary": dl_plan.summary,
                "items": [
                    {"name": it.dep.name, "status": it.status, "sha256": it.actual_sha256[:12], "message": it.message}
                    for it in dl_plan.items
                ],
            }

    # 2. Handle missing custom nodes if requested
    if pre.get("missing_node_types") and install_missing_nodes:
        pkgs = " ".join(pre.get("missing_custom_node_packages") or [])
        node_res = install_workflow_custom_nodes(
            packages=pkgs,
            workflow_path=str(pre.get("template_json") or workflow_path),
            execute=True,
        )
        pre["custom_node_install"] = node_res

    return pre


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
    """Inspect the active (or specified) ROM Genie Cheat Code with holistic preflight (nodes, models, inputs & outputs)."""
    spec, cheat = _active_cart_and_cheat(cheat_code)
    if spec is None or cheat is None:
        return {"ok": False, "error": "No ComfyUI cartridge or Cheat Code found."}

    cdir = _easel_comfyui_dir()
    deps = resolve_effective_cheat_models(cheat, comfyui_dir=cdir)
    plan = resolve_and_link_cheat_models(spec, cheat, comfyui_dir=cdir)
    pre = preflight_comfyui_workflow(cheat_code=cheat_code)

    return {
        "ok": True,
        "ready": bool(pre.get("ready", False)),
        "online": bool(pre.get("online", False)),
        "endpoint": str(pre.get("endpoint") or ""),
        "cart_id": spec.cart_id,
        "cheat_code": cheat.code,
        "cheat_name": cheat.name,
        "group": cheat.group,
        "template_id": cheat.template_id,
        "template_json": str(pre.get("template_json") or ""),
        "description": cheat.description,
        "placement": cheat.placement.label,
        "modality": str(pre.get("modality") or ""),
        "inputs_needed": list(pre.get("inputs_needed") or []),
        "output_modalities": list(pre.get("output_modalities") or []),
        "defaults": pre.get("defaults") or {},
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
        "missing_models": pre.get("missing_models") or [],
        "optional_missing_models": pre.get("optional_missing_models") or [],
        "missing_node_types": pre.get("missing_node_types") or [],
        "missing_custom_node_packages": pre.get("missing_custom_node_packages") or [],
        "substitutions": pre.get("substitutions") or [],
        "models_total": len(deps),
        "next_actions": pre.get("next_actions") or [],
    }


def _upload_optional_inputs(
    ep: str,
    *,
    input_image: str = "",
    input_image_2: str = "",
    input_audio: str = "",
    input_video: str = "",
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Upload any supplied local host media files to ComfyUI's input directory and return `{slot: comfy_ref}`."""
    refs: dict[str, str] = {}
    uploaded: list[dict[str, Any]] = []
    for key, raw_path in (
        ("input_image", input_image),
        ("input_image_2", input_image_2),
        ("input_audio", input_audio),
        ("input_video", input_video),
    ):
        clean = (raw_path or "").strip()
        if not clean:
            continue
        if key == "input_image" and clean.lower() in ("latest", "last", "recent"):
            recent_imgs = [
                it for it in list_generated_outputs(limit=12)
                if Path(str(it.get("file_path") or "")).suffix.lower() in _IMAGE_EXTS
            ]
            if not recent_imgs:
                raise FileNotFoundError("No recent generated image found for `input_image='latest'`.")
            clean = str(recent_imgs[0]["file_path"])
        p = Path(clean).expanduser()
        if p.is_file():
            up = upload_media_to_comfyui(ep, p)
            refs[key] = up["comfy_ref"]
            uploaded.append({"slot": key, **up})
        else:
            # Allow passing an already-present filename inside ComfyUI's input/ folder directly
            refs[key] = clean
    return refs, uploaded


def _collect_and_record_outputs(
    ep: str,
    raw_outputs: list[dict[str, Any]],
    cdir: Path | None,
    *,
    cheat_code: str = "",
    cheat_name: str = "",
    prompt: str = "",
    negative_prompt: str = "",
    meta: dict[str, Any],
    seed: int = -1,
    steps: int = 0,
    cfg: float = 0.0,
    elapsed_s: float = 0.0,
    auto_open_viewer: bool = True,
) -> dict[str, Any]:
    """Save/locate ALL output modalities (images, 3D meshes, videos, audio) and auto-open images in the TUI Viewer."""
    saved_paths: list[str] = []
    image_files: list[str] = []
    mesh_files: list[str] = []
    video_files: list[str] = []
    audio_files: list[str] = []
    first_image_item: GeneratedOutput | None = None
    first_any_item: GeneratedOutput | None = None

    for entry in raw_outputs:
        saved = _save_or_locate_output_file(ep, entry, cdir)
        if saved is None:
            continue
        s_str = str(saved)
        saved_paths.append(s_str)
        modality = _classify_output_modality(saved.name, str(entry.get("kind") or ""))
        if modality == "3d_mesh":
            mesh_files.append(s_str)
        elif modality == "video":
            video_files.append(s_str)
        elif modality == "audio":
            audio_files.append(s_str)
        elif modality == "image":
            image_files.append(s_str)

        w_out, h_out = int(meta.get("width") or 0), int(meta.get("height") or 0)
        if (w_out <= 0 or h_out <= 0) and saved.suffix.lower() in _IMAGE_EXTS:
            try:
                from PIL import Image

                with Image.open(saved) as im:
                    w_out, h_out = im.size
            except Exception:  # noqa: BLE001
                pass

        out_item = GeneratedOutput(
            file_path=s_str,
            cheat_code=cheat_code,
            cheat_name=cheat_name,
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
        if first_any_item is None:
            first_any_item = out_item
        if modality == "image" and first_image_item is None:
            first_image_item = out_item

    viewer_opened = False
    if auto_open_viewer and first_image_item is not None:
        viewer_opened = open_output_in_tui_viewer(first_image_item)

    primary = (
        mesh_files[0]
        if mesh_files
        else (video_files[0] if video_files else (audio_files[0] if audio_files else (saved_paths[0] if saved_paths else "")))
    )
    return {
        "files": saved_paths,
        "primary_file": primary,
        "image_files": image_files,
        "mesh_files": mesh_files,
        "video_files": video_files,
        "audio_files": audio_files,
        "viewer_opened": viewer_opened,
        "width": (first_image_item.width if first_image_item else (first_any_item.width if first_any_item else meta.get("width", 0))),
        "height": (first_image_item.height if first_image_item else (first_any_item.height if first_any_item else meta.get("height", 0))),
    }


def execute_comfyui_generation(
    prompt: str = "",
    *,
    negative_prompt: str = "",
    input_image: str = "",
    input_image_2: str = "",
    input_audio: str = "",
    input_video: str = "",
    width: int = 0,
    height: int = 0,
    steps: int = 0,
    cfg: float = 0.0,
    seed: int = -1,
    cheat_code: str = "",
    use_turbo: bool | None = None,
    auto_download: bool = False,
    auto_start: bool = True,
    auto_open_viewer: bool = True,
    timeout_s: float = 600.0,
) -> dict[str, Any]:
    """Holistically prepare and execute ANY ComfyUI ROM Genie Cheat Code (T2I, I2I, Image-to-3D, Video, Audio)."""
    spec, cheat = _active_cart_and_cheat(cheat_code)
    if spec is None or cheat is None:
        return {"ok": False, "error": "No ComfyUI cartridge or active Cheat Code seated."}

    if cheat_code:
        _sync_active_cheat_to_deck(spec, cheat)

    # Run holistic preflight (auto-links vault hits, checks live nodes & active models, optionally downloads if approved)
    pre = prepare_comfyui_workflow(
        cheat_code=cheat.code,
        auto_download=auto_download,
        use_turbo=use_turbo,
    )
    if not pre.get("ok"):
        return pre
    if not pre.get("ready"):
        return {
            "ok": False,
            "needs_prepare": True,
            "cheat_code": cheat.code,
            "cheat_name": cheat.name,
            "missing_models": pre.get("missing_models") or [],
            "missing_node_types": pre.get("missing_node_types") or [],
            "missing_custom_node_packages": pre.get("missing_custom_node_packages") or [],
            "error": "Workflow preflight failed — missing required models or custom nodes. "
            + " ".join(pre.get("next_actions") or []),
            "next_actions": pre.get("next_actions") or [],
        }

    ep, online, _ = resolve_comfyui_endpoint(spec, cheat, auto_start=auto_start)
    if not online:
        return {
            "ok": False,
            "error": f"ComfyUI worker at {ep} is offline. Boot the COMFYUI cartridge on the TTS tab (or run `/t comfy start`).",
        }

    tpl_path = Path(str(pre["template_json"]))
    cdir = _easel_comfyui_dir()
    t0 = time.monotonic()

    # Upload any supplied local input image / audio / video to ComfyUI's input directory
    try:
        media_refs, uploaded_media = _upload_optional_inputs(
            ep,
            input_image=input_image,
            input_image_2=input_image_2,
            input_audio=input_audio,
            input_video=input_video,
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"Failed uploading input media to ComfyUI: {exc}"}

    # Guard: if workflow needs `input_image` and none was passed, verify whether default image even exists in input/
    if "input_image" in (pre.get("inputs_needed") or []) and not media_refs.get("input_image"):
        def_imgs = (pre.get("defaults") or {}).get("default_input_images") or []
        has_def_on_disk = bool(cdir and def_imgs and (cdir / "input" / def_imgs[0]).is_file())
        if not has_def_on_disk:
            return {
                "ok": False,
                "error": (
                    f"Workflow {cheat.code} ({cheat.name}) requires an input image (`LoadImage`), "
                    "and none was passed. Call `comfyui_generate(input_image='<path/to/image.png>', ...)`."
                ),
                "inputs_needed": pre.get("inputs_needed"),
            }

    wf, err = _load_workflow_json_safely(tpl_path)
    if wf is None:
        return {"ok": False, "error": err}

    obj_info = _get_object_info_cached(ep, timeout=15.0)
    prefix = f"Tanukura_{cheat.template_id or cheat.code}"
    api_prompt, meta = compile_ui_workflow_to_api_prompt(
        wf,
        obj_info,
        prompt=prompt or None,
        negative_prompt=negative_prompt or None,
        input_image=media_refs.get("input_image"),
        input_image_2=media_refs.get("input_image_2"),
        input_audio=media_refs.get("input_audio"),
        input_video=media_refs.get("input_video"),
        width=width or None,
        height=height or None,
        steps=steps or None,
        cfg=cfg or None,
        seed=seed,
        filename_prefix=prefix,
        use_turbo=use_turbo,
    )

    if meta.get("missing_node_types"):
        return {
            "ok": False,
            "needs_prepare": True,
            "missing_node_types": meta["missing_node_types"],
            "missing_custom_node_packages": meta.get("missing_node_packages") or [],
            "error": f"ComfyUI is missing required node type(s): {', '.join(meta['missing_node_types'])}.",
        }

    try:
        prompt_id, raw_outputs = _submit_and_wait(ep, api_prompt, timeout_s=timeout_s)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "endpoint": ep, "cheat_code": cheat.code}

    elapsed_s = time.monotonic() - t0
    collected = _collect_and_record_outputs(
        ep,
        raw_outputs,
        cdir,
        cheat_code=cheat.code,
        cheat_name=cheat.name,
        prompt=prompt,
        negative_prompt=negative_prompt,
        meta=meta,
        seed=seed,
        steps=steps,
        cfg=cfg,
        elapsed_s=elapsed_s,
        auto_open_viewer=auto_open_viewer,
    )

    return {
        "ok": True,
        "prompt_id": prompt_id,
        "endpoint": ep,
        "cheat_code": cheat.code,
        "cheat_name": cheat.name,
        "template_id": cheat.template_id,
        "modality": pre.get("modality", ""),
        "uploaded_inputs": uploaded_media,
        **collected,
        "seed": meta.get("applied_seed", -1),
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
    input_image: str = "",
    input_image_2: str = "",
    input_audio: str = "",
    input_video: str = "",
    seed: int = -1,
    auto_start: bool = True,
    auto_open_viewer: bool = True,
    timeout_s: float = 600.0,
) -> dict[str, Any]:
    """Execute any local ComfyUI workflow `.json` (UI+Subgraph or API format) with safe validation & multi-modal I/O."""
    wf_path = Path(workflow_path).expanduser()
    wf, err = _load_workflow_json_safely(wf_path)
    if wf is None:
        return {"ok": False, "error": err}

    spec, cheat = _active_cart_and_cheat()
    ep, online, _ = resolve_comfyui_endpoint(spec, cheat, auto_start=auto_start)
    if not online:
        return {"ok": False, "error": f"ComfyUI worker at {ep} is offline."}

    t0 = time.monotonic()
    try:
        media_refs, uploaded_media = _upload_optional_inputs(
            ep,
            input_image=input_image,
            input_image_2=input_image_2,
            input_audio=input_audio,
            input_video=input_video,
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"Failed uploading input media to ComfyUI: {exc}"}

    obj_info = _get_object_info_cached(ep, timeout=15.0)
    api_prompt, meta = compile_ui_workflow_to_api_prompt(
        wf,
        obj_info,
        prompt=prompt or None,
        negative_prompt=negative_prompt or None,
        input_image=media_refs.get("input_image"),
        input_image_2=media_refs.get("input_image_2"),
        input_audio=media_refs.get("input_audio"),
        input_video=media_refs.get("input_video"),
        seed=seed,
    )
    if meta.get("missing_node_types"):
        return {
            "ok": False,
            "needs_prepare": True,
            "missing_node_types": meta["missing_node_types"],
            "missing_custom_node_packages": meta.get("missing_node_packages") or [],
            "error": f"ComfyUI is missing required node type(s): {', '.join(meta['missing_node_types'])}.",
        }
    try:
        prompt_id, raw_outputs = _submit_and_wait(ep, api_prompt, timeout_s=timeout_s)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "endpoint": ep, "workflow": str(wf_path)}

    elapsed_s = time.monotonic() - t0
    cdir = _easel_comfyui_dir()
    collected = _collect_and_record_outputs(
        ep,
        raw_outputs,
        cdir,
        cheat_name=wf_path.stem,
        prompt=prompt,
        negative_prompt=negative_prompt,
        meta=meta,
        seed=seed,
        elapsed_s=elapsed_s,
        auto_open_viewer=auto_open_viewer,
    )
    return {
        "ok": True,
        "prompt_id": prompt_id,
        "endpoint": ep,
        "workflow": str(wf_path),
        "uploaded_inputs": uploaded_media,
        **collected,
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
    _invalidate_object_info_cache()
    out = (proc.stdout or proc.stderr or "").strip()
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "command": " ".join(cmd),
        "output": out[-1200:],
    }


def register_comfyui_tools_on_target(target: Any) -> None:
    """Register native holistic ComfyUI chat tools on a `FunctionToolset` or capture target."""

    @target.tool_plain(name="comfyui_status", metadata={"code_mode_native": True, "taint_safe_readonly": True})
    def comfyui_status() -> dict[str, Any]:
        """Check live ComfyUI worker health, GPU VRAM, active ROM Genie Cheat Code, models, and comfy-cli."""
        return get_comfyui_status()

    @target.tool_plain(name="comfyui_search_workflows", metadata={"code_mode_native": True, "taint_safe_readonly": True})
    def comfyui_search_workflows(query: str = "", group: str = "", limit: int = 12, check_ready: bool = False) -> dict[str, Any]:
        """Search all 278 ComfyUI ROM Genie workflows by plain English (e.g. '3d', 'anime', 'video', 'edit', 'audio') and optionally check which ones have all models ready right now."""
        return search_comfyui_workflows(query=query, group=group, limit=limit, check_ready=check_ready)

    @target.tool_plain(name="comfyui_active_workflow", metadata={"code_mode_native": True, "taint_safe_readonly": True})
    def comfyui_active_workflow(cheat_code: str = "") -> dict[str, Any]:
        """Inspect the active (or specified) ComfyUI ROM Genie Cheat Code with live node/model preflight and required inputs."""
        return get_active_comfyui_context(cheat_code=cheat_code)

    @target.tool_plain(name="comfyui_prepare_workflow", metadata={"code_mode_native": True})
    def comfyui_prepare_workflow(
        cheat_code: str = "",
        workflow_path: str = "",
        auto_download: bool = False,
        install_missing_nodes: bool = False,
    ) -> dict[str, Any]:
        """Holistically preflight ANY ComfyUI workflow (check live nodes + models + disk + required inputs) and optionally download missing weights (`auto_download=True`) or install custom nodes (`install_missing_nodes=True`)."""
        return prepare_comfyui_workflow(
            cheat_code=cheat_code,
            workflow_path=workflow_path,
            auto_download=auto_download,
            install_missing_nodes=install_missing_nodes,
        )

    @target.tool_plain(name="comfyui_generate", metadata={"code_mode_native": True})
    def comfyui_generate(
        prompt: str = "",
        negative_prompt: str = "",
        input_image: str = "",
        input_image_2: str = "",
        input_audio: str = "",
        input_video: str = "",
        width: int = 0,
        height: int = 0,
        steps: int = 0,
        cfg: float = 0.0,
        seed: int = -1,
        cheat_code: str = "",
        use_turbo: bool | None = None,
        auto_download: bool = False,
        auto_open_viewer: bool = True,
    ) -> dict[str, Any]:
        """Generate image/3D-mesh/video/audio on ANY ComfyUI ROM Genie Cheat Code (auto-uploads `input_image`/`input_audio`/`input_video`, runs holistic preflight, compiles subgraphs, and opens images in the TUI Output Viewer)."""
        return execute_comfyui_generation(
            prompt,
            negative_prompt=negative_prompt,
            input_image=input_image,
            input_image_2=input_image_2,
            input_audio=input_audio,
            input_video=input_video,
            width=width,
            height=height,
            steps=steps,
            cfg=cfg,
            seed=seed,
            cheat_code=cheat_code,
            use_turbo=use_turbo,
            auto_download=auto_download,
            auto_open_viewer=auto_open_viewer,
        )

    @target.tool_plain(name="comfyui_run_workflow", metadata={"code_mode_native": True})
    def comfyui_run_workflow(
        workflow_path: str,
        prompt: str = "",
        negative_prompt: str = "",
        input_image: str = "",
        input_image_2: str = "",
        input_audio: str = "",
        input_video: str = "",
        seed: int = -1,
        auto_open_viewer: bool = True,
    ) -> dict[str, Any]:
        """Run a ComfyUI workflow `.json` file (UI+Subgraph or API format — NOT a PNG/media file; pass images via `input_image`)."""
        return execute_comfyui_workflow_file(
            workflow_path,
            prompt=prompt,
            negative_prompt=negative_prompt,
            input_image=input_image,
            input_image_2=input_image_2,
            input_audio=input_audio,
            input_video=input_video,
            seed=seed,
            auto_open_viewer=auto_open_viewer,
        )

    @target.tool_plain(name="comfyui_list_outputs", metadata={"code_mode_native": True, "taint_safe_readonly": True})
    def comfyui_list_outputs(limit: int = 12) -> dict[str, Any]:
        """List recently generated ComfyUI output files (PNG, GLB, MP4, WAV) with prompts, seeds, and paths."""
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
