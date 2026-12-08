"""ROM Genie -> model-mapper -> Disk Space Bento -> Hugging Face -> cipher-crest pipeline (`tanukura-bento-suite`).

Orchestrates the end-to-end model lifecycle when a ROM Genie Cheat Code (e.g. ComfyUI) needs weights:

1. **Detect missing model links** in the target app's models folder (e.g. reinstalled ComfyUI).
2. **Query `model-mapper` central vault** (`F:\\MODELS` or active `model-mapper` vault):
   - If the weight already exists in the vault, create a zero-copy NTFS **hard link** immediately.
3. **Check disk headroom** via `probe_system_storage()` (also powers the `盤 SYSTEM & STORAGE` Bento):
   - Verify free bytes on the vault volume >= required download size + safety headroom before downloading.
4. **Download & validate with `cipher-crest`** (only after explicit user confirmation):
   - Download into a `.part` staging file inside the central vault.
   - Fetch authoritative SHA-256 from Hugging Face Xet/LFS pointer metadata.
   - Validate the downloaded bytes through `cipher-crest` (`compute_artifact_digests` / CLI).
   - On exact SHA-256 match: promote atomically to vault master + hard-link into ComfyUI.
   - On SHA-256 mismatch: discard `.part` immediately and never link unverified weights.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tanukura_tui.cartridge import CartridgeSpec
from tanukura_tui.compute import DiskVolume
from tanukura_tui.rom_genie import (
    CheatCode,
    CheatModelDep,
    ModelDownloadJob,
    ModelPipelinePlan,
    ModelResolutionItem,
)

from tanukura_bento.code_puppy.cartridge_runtime import (
    _core_weight_tokens,
    _easel_comfyui_dir,
    _vault_model_roots,
    resolve_effective_cheat_models,
)
from tanukura_bento.code_puppy.catalog import get_puppy_runtime_state_dir
from tanukura_bento.storage.atomic import atomic_promote_file, atomic_write_text

__all__ = [
    "DEFAULT_HEADROOM_GB",
    "MODEL_PIPELINE_CONTRACT",
    "download_verify_and_link_models",
    "download_verify_and_link_models_async",
    "fetch_hf_expected_sha256",
    "fetch_hf_repo_files",
    "find_hf_model_dir_in_vault",
    "find_in_model_vault",
    "get_pipeline_workflow_contract",
    "hf_model_vault_dest",
    "infer_llm_family_dir",
    "link_vault_file_to_target",
    "list_hf_model_dirs_in_vault",
    "parse_hf_file_url",
    "parse_hf_repo_id",
    "pipeline_state_path",
    "probe_system_storage",
    "resolve_and_link_cheat_models",
    "resolve_comfyui_models_dir",
    "resolve_vault_root",
    "verify_file_with_cipher_crest",
]

DEFAULT_HEADROOM_GB = 2.0
_GIB = float(1024**3)
_DOWNLOAD_CHUNK_BYTES = 256 * 1024  # 256 KiB chunks -> sub-20ms pause/cancel responsiveness & smooth % bar
_VAULT_SUBDIR_MAP: dict[str, str] = {
    "diffusion_models": "diffusion/models",
    "unet": "diffusion/models",
    "checkpoints": "diffusion/sdxl",
    "text_encoders": "encoders",
    "clip": "encoders",
    "upscale_models": "upscalers",
    "vae": "vae",
    "loras": "loras",
    "controlnet": "controlnet",
    "embeddings": "embeddings",
    "clip_vision": "clip_vision",
    "background_removal": "background_removal",
    "geometry_estimation": "geometry_estimation",
    "model_patches": "model_patches",
}


class _DownloadCancelledError(Exception):
    """Raised internally when the user cancels an active `ModelDownloadJob`."""


def _vault_subdir_for_comfy_dir(directory: str, vault_root: Path | None = None) -> Path:
    """Map a ComfyUI `models/<dir>` onto `model-mapper`'s vault taxonomy when present, else keep `<dir>`."""
    clean = (directory or "diffusion_models").strip().strip("/\\").lower()
    use_mm = vault_root is not None and (
        (vault_root / "model-mapper.yaml").is_file() or (vault_root / "diffusion").is_dir()
    )
    if use_mm:
        mapped = _VAULT_SUBDIR_MAP.get(clean, clean or "diffusion/models")
        return Path(*mapped.split("/"))
    return Path(clean or "diffusion_models")
_HF_URL_RE = re.compile(
    r"^https?://(?:www\.)?huggingface\.co/([^/]+/[^/]+)/(?:resolve|blob)/([^/]+)/(.+?)(?:\?.*)?$",
    re.IGNORECASE,
)
_HF_REPO_URL_RE = re.compile(
    r"^https?://(?:www\.)?huggingface\.co/([^/?#]+/[^/?#]+)(?:/(?:tree|resolve|blob)/[^/?#]+)?/?(?:\?.*)?$",
    re.IGNORECASE,
)
_HF_WEIGHT_EXTS: tuple[str, ...] = (".safetensors", ".bin", ".gguf")
_HF_SNAPSHOT_INCLUDE_EXTS: tuple[str, ...] = (".safetensors", ".json", ".txt", ".model", ".jinja", ".tiktoken", ".py")
_HF_SNAPSHOT_SKIP_PREFIXES: tuple[str, ...] = ("original/", ".git", "onnx/", "openvino/")

MODEL_PIPELINE_CONTRACT: dict[str, Any] = {
    "schema": "tanukura.model_pipeline/v1",
    "description": (
        "Deterministic model resolution flow connecting ROM Genie, model-mapper, "
        "System Storage Bento, Hugging Face Hub, and cipher-crest."
    ),
    "steps": [
        {
            "step": 1,
            "id": "rom_genie.audit",
            "tool": "tanukura-tui / rom_genie",
            "action": "Check target app models directory (e.g. ComfyUI) for each CheatModelDep.",
            "next_on_missing": "model_mapper.lookup_and_hardlink",
        },
        {
            "step": 2,
            "id": "model_mapper.lookup_and_hardlink",
            "tool": "tanukura-tools/model-mapper",
            "action": "Search central Model Vault; if found, create zero-copy NTFS hard link into target app.",
            "next_on_missing": "bento.disk_headroom_check",
        },
        {
            "step": 3,
            "id": "bento.disk_headroom_check",
            "tool": "tanukura-bento-suite / system_storage",
            "action": "Verify vault drive free_gb >= required_download_gb + safety headroom; ask user before downloading.",
            "next_on_confirmed": "hf.download_to_vault",
        },
        {
            "step": 4,
            "id": "hf.download_to_vault",
            "tool": "model_pipeline.downloader",
            "action": "Stream missing weights from Hugging Face into a .part staging file inside the central vault.",
            "next": "cipher_crest.sha256_verify",
        },
        {
            "step": 5,
            "id": "cipher_crest.sha256_verify",
            "tool": "tanukura-tools/cipher-crest",
            "action": "Compute streaming NIST FIPS 180-4 SHA-256 and compare against Hugging Face LFS/Xet pointer SHA-256.",
            "next_on_pass": "model_mapper.promote_and_hardlink",
            "next_on_fail": "quarantine_delete_part",
        },
    ],
}

_STORAGE_CACHE_LOCK = threading.Lock()
_STORAGE_CACHE: tuple[float, tuple[DiskVolume, ...], float, float] | None = None
_STORAGE_CACHE_TTL_S = 5.0
_PIPELINE_LOCK = threading.Lock()


def get_pipeline_workflow_contract() -> dict[str, Any]:
    """Return a copy of the machine-readable Tanukura model-pipeline contract for agents and tools."""
    return json.loads(json.dumps(MODEL_PIPELINE_CONTRACT))


def pipeline_state_path() -> Path:
    """`<code_puppy state>/tanukura/model_pipeline_state.json` — latest pipeline audit/download receipt."""
    return get_puppy_runtime_state_dir() / "tanukura" / "model_pipeline_state.json"


def _read_model_mapper_active_vault() -> Path | None:
    """Read active vault path from `model-mapper`'s persisted settings if present."""
    candidates: list[Path] = []
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        localapp = os.environ.get("LOCALAPPDATA")
        if appdata:
            candidates.append(Path(appdata) / "model-mapper" / "settings.json")
            candidates.append(Path(appdata) / "Tanukura" / "model-mapper" / "settings.json")
        if localapp:
            candidates.append(Path(localapp) / "model-mapper" / "settings.json")
    candidates.append(Path.home() / ".model-mapper" / "settings.json")
    candidates.append(Path.home() / ".config" / "model-mapper" / "settings.json")
    for cfg in candidates:
        if not cfg.is_file():
            continue
        try:
            raw = json.loads(cfg.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        vault = str((raw or {}).get("active_vault") or "").strip()
        if vault:
            p = Path(vault)
            if p.is_dir():
                return p
    return None


def resolve_vault_root(vault_override: Path | None = None) -> Path:
    """Resolve the active central Model Vault root (`override` -> `model-mapper` -> env -> `F:\\MODELS`)."""
    if vault_override is not None:
        return Path(vault_override).resolve()
    mm_vault = _read_model_mapper_active_vault()
    if mm_vault is not None:
        return mm_vault.resolve()
    roots = _vault_model_roots()
    if roots:
        return roots[0].resolve()
    env_vault = (os.environ.get("TANUKURA_MODEL_VAULT") or "").strip()
    if env_vault:
        return Path(env_vault).resolve()
    return Path(r"F:\MODELS") if os.name == "nt" else (Path.home() / "models")


def resolve_comfyui_models_dir(comfyui_dir: Path | None = None) -> Path | None:
    """Locate ComfyUI's `models/` directory across `easel.toml`, env override, or `model-mapper` adapters."""
    if comfyui_dir is not None:
        base = Path(comfyui_dir)
        return base if base.name.lower() == "models" else (base / "models")
    env_dir = (os.environ.get("TANUKURA_COMFYUI_DIR") or "").strip()
    if env_dir:
        p = Path(env_dir)
        if p.is_dir():
            return p if p.name.lower() == "models" else (p / "models")
    easel_dir = _easel_comfyui_dir()
    if easel_dir is not None:
        return easel_dir / "models"
    # Fall back to model-mapper ComfyUI adapter discovery if sibling repo is present.
    for root in (
        Path(r"C:\ComfyUI"),
        Path(r"D:\ComfyUI"),
        Path(r"F:\ComfyUI"),
        Path.home() / "ComfyUI",
        Path.home() / "AppData" / "Local" / "Programs" / "@comfyorgcomfyui-electron" / "resources" / "ComfyUI",
    ):
        if (root / "models").is_dir():
            return root / "models"
    return None


def _drive_key(path: Path) -> str:
    drive, _ = os.path.splitdrive(os.path.abspath(str(path)))
    if drive:
        return drive.upper() + "\\"
    return "/"


def _read_host_ram_gb() -> tuple[float, float]:
    """Read `(used_gb, total_gb)` of host system RAM via stdlib (`ctypes` on Windows, `/proc/meminfo` on Linux)."""
    if os.name == "nt":
        try:
            class _MemStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemStatusEx()
            stat.dwLength = ctypes.sizeof(_MemStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                total = stat.ullTotalPhys / _GIB
                avail = stat.ullAvailPhys / _GIB
                return max(0.0, total - avail), max(0.0, total)
        except Exception:  # noqa: BLE001
            return 0.0, 0.0
    else:
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            try:
                vals: dict[str, int] = {}
                for line in meminfo.read_text(encoding="utf-8").splitlines():
                    parts = line.split(":")
                    if len(parts) == 2:
                        num = parts[1].strip().split()[0]
                        if num.isdigit():
                            vals[parts[0].strip()] = int(num)
                if "MemTotal" in vals:
                    total = vals["MemTotal"] / (1024.0 * 1024.0)
                    avail = vals.get("MemAvailable", vals.get("MemFree", 0)) / (1024.0 * 1024.0)
                    return max(0.0, total - avail), max(0.0, total)
            except OSError:
                pass
    return 0.0, 0.0


def probe_system_storage(
    *,
    vault_root: Path | None = None,
    comfyui_models_dir: Path | None = None,
    use_cache: bool = True,
) -> tuple[tuple[DiskVolume, ...], float, float]:
    """Probe live host storage volumes (`DiskVolume`) and system RAM `(used_gb, total_gb)`.

    Always prioritizes the central Model Vault drive first so both the `盤 SYSTEM & STORAGE` Bento
    and ROM Genie download checks report exact model-install headroom.
    """
    global _STORAGE_CACHE  # noqa: PLW0603
    now = time.monotonic()
    if use_cache and vault_root is None and comfyui_models_dir is None:
        with _STORAGE_CACHE_LOCK:
            if _STORAGE_CACHE is not None and (now - _STORAGE_CACHE[0]) <= _STORAGE_CACHE_TTL_S:
                return _STORAGE_CACHE[1], _STORAGE_CACHE[2], _STORAGE_CACHE[3]

    v_root = resolve_vault_root(vault_root)
    c_models = resolve_comfyui_models_dir(comfyui_models_dir)

    targets: list[tuple[Path, str, bool]] = [(v_root, "vault", True)]
    if c_models is not None:
        targets.append((c_models, "comfyui", False))
    sys_root = Path(os.environ.get("SystemDrive", "C:") + "\\") if os.name == "nt" else Path("/")
    targets.append((sys_root, "system", False))

    seen_drives: set[str] = set()
    volumes: list[DiskVolume] = []
    for path_cand, label, is_vault in targets:
        probe_path = path_cand
        while not probe_path.exists() and probe_path.parent != probe_path:
            probe_path = probe_path.parent
        drive = _drive_key(probe_path)
        if drive in seen_drives:
            continue
        try:
            usage = shutil.disk_usage(probe_path)
        except OSError:
            continue
        seen_drives.add(drive)
        mount = drive.rstrip("\\") if os.name == "nt" else drive
        volumes.append(
            DiskVolume(
                mount=mount,
                label=label,
                path=str(path_cand),
                used_gb=round(usage.used / _GIB, 2),
                free_gb=round(usage.free / _GIB, 2),
                total_gb=round(usage.total / _GIB, 2),
                model_vault=is_vault,
            )
        )

    ram_used, ram_total = _read_host_ram_gb()
    result_vols = tuple(volumes)
    if use_cache and vault_root is None and comfyui_models_dir is None:
        with _STORAGE_CACHE_LOCK:
            _STORAGE_CACHE = (now, result_vols, ram_used, ram_total)
    return result_vols, ram_used, ram_total


def find_in_model_vault(
    filename: str,
    vault_root: Path,
    *,
    allow_compatible: bool = True,
) -> Path | None:
    """Locate an existing non-empty master model file inside `vault_root` (exact match, then compatible revision)."""
    needle = (filename or "").strip().lower()
    if not needle or not vault_root.is_dir():
        return None
    want_core = set(_core_weight_tokens(needle)) if allow_compatible else set()
    compat_match: Path | None = None
    for root, dirs, files in os.walk(vault_root):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d.lower() != ".quarantine"]
        for fname in files:
            low = fname.lower()
            if low == needle:
                cand = Path(root) / fname
                try:
                    if cand.is_file() and cand.stat().st_size > 0:
                        return cand
                except OSError:
                    continue
            elif compat_match is None and len(want_core) >= 2:
                cand_core = _core_weight_tokens(low)
                if len(cand_core) >= 2 and set(cand_core) == want_core:
                    cand = Path(root) / fname
                    try:
                        if cand.is_file() and cand.stat().st_size > 0:
                            compat_match = cand
                    except OSError:
                        continue
    return compat_match


def infer_llm_family_dir(model_name: str) -> str:
    """Map an LLM model slug or HF repo ID onto the central vault's `llm/safetensors/<family>/` folder."""
    slug = (model_name or "").strip().rsplit("/", 1)[-1]
    low = slug.lower()
    if low.startswith("qwen3.5") or low.startswith("qwen3_5"):
        return "Qwen3.5"
    if low.startswith("qwen3"):
        return "Qwen3"
    if low.startswith("qwen2.5") or low.startswith("qwen2_5"):
        return "Qwen2.5"
    if low.startswith("qwen"):
        return "Qwen"
    if "llama" in low:
        return "Llama"
    if "gemma-3" in low or "gemma3" in low:
        return "Gemma3"
    if "gemma" in low:
        return "Gemma"
    if "olmo-3" in low or "olmo3" in low:
        return "Olmo3"
    if "deepseek" in low:
        return "DeepSeek"
    if "mistral" in low or "ministral" in low:
        return "Mistral"
    if "phi-" in low or low.startswith("phi"):
        return "Phi"
    head = re.split(r"[\-_.\s]+", slug)[0] if slug else ""
    return head[:24] if head else "Other"


def hf_model_vault_dest(model_name: str, vault_root: Path, directory: str = "llm/safetensors") -> Path:
    """Compute canonical central Model Vault folder for a HuggingFace LLM model directory."""
    clean_dir = (directory or "llm/safetensors").strip().strip("/\\")
    base = vault_root / Path(*clean_dir.replace("\\", "/").split("/")) if clean_dir else (vault_root / "llm" / "safetensors")
    slug = (model_name or "model").strip().rsplit("/", 1)[-1]
    slug = re.sub(r'[<>:"|?*]+', "_", slug).strip(" .") or "model"
    return base / infer_llm_family_dir(slug) / slug


def _is_valid_hf_model_dir(path: Path) -> bool:
    """True when `path` is a non-empty HuggingFace model directory (`config.json` + weight shard(s))."""
    if not path.is_dir() or not (path / "config.json").is_file():
        return False
    try:
        for child in path.iterdir():
            if child.is_file() and child.name.lower().endswith(_HF_WEIGHT_EXTS):
                if child.stat().st_size > 0:
                    return True
    except OSError:
        return False
    return False


def _dir_size_bytes(path: Path) -> int:
    total = 0
    if not path.is_dir():
        return 0
    try:
        for root, dirs, files in os.walk(path):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for fn in files:
                if fn.endswith(".part"):
                    continue
                try:
                    total += (Path(root) / fn).stat().st_size
                except OSError:
                    continue
    except OSError:
        pass
    return total


def _norm_hf_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (text or "").strip().lower())


def find_hf_model_dir_in_vault(model_name: str, vault_root: Path) -> Path | None:
    """Locate an installed HuggingFace base model directory inside `<vault>/llm/safetensors/` (or `<vault>/llm/`)."""
    raw = (model_name or "").strip()
    if not raw or not vault_root.is_dir():
        return None
    slug = raw.rsplit("/", 1)[-1].strip()
    candidates_exact = {raw.lower(), slug.lower(), raw.replace("/", "__").lower()}
    candidates_norm = {_norm_hf_key(raw), _norm_hf_key(slug)}

    search_roots = [
        vault_root / "llm" / "safetensors",
        vault_root / "llm",
    ]
    best_norm: Path | None = None
    seen_roots: set[Path] = set()
    for sroot in search_roots:
        if not sroot.is_dir():
            continue
        res = sroot.resolve()
        if res in seen_roots:
            continue
        seen_roots.add(res)
        base_depth = len(sroot.parts)
        for root, dirs, _files in os.walk(sroot):
            cur = Path(root)
            depth = len(cur.parts) - base_depth
            dirs[:] = [d for d in dirs if not d.startswith(".") and d.lower() != ".quarantine"]
            if depth >= 3:
                dirs.clear()
            if cur != sroot and _is_valid_hf_model_dir(cur):
                low_name = cur.name.lower()
                if low_name in candidates_exact:
                    return cur
                if best_norm is None and _norm_hf_key(cur.name) in candidates_norm:
                    best_norm = cur
    return best_norm


def list_hf_model_dirs_in_vault(vault_root: Path | None = None) -> list[dict[str, Any]]:
    """List all valid HuggingFace base model directories stored centrally in `<vault>/llm/safetensors/`."""
    v_root = resolve_vault_root(vault_root)
    sroot = v_root / "llm" / "safetensors"
    if not sroot.is_dir():
        return []
    found: list[dict[str, Any]] = []
    base_depth = len(sroot.parts)
    for root, dirs, _files in os.walk(sroot):
        cur = Path(root)
        depth = len(cur.parts) - base_depth
        dirs[:] = [d for d in dirs if not d.startswith(".") and d.lower() != ".quarantine"]
        if depth >= 3:
            dirs.clear()
        if cur != sroot and _is_valid_hf_model_dir(cur):
            weight_files = sorted(
                child.name
                for child in cur.iterdir()
                if child.is_file() and child.name.lower().endswith(_HF_WEIGHT_EXTS)
            )
            found.append(
                {
                    "name": cur.name,
                    "family": cur.parent.name if cur.parent != sroot else "",
                    "path": str(cur),
                    "size_gb": round(_dir_size_bytes(cur) / _GIB, 2),
                    "weight_files": weight_files,
                }
            )
    return sorted(found, key=lambda item: (str(item["family"]).lower(), str(item["name"]).lower()))


def parse_hf_repo_id(url_or_repo: str) -> str:
    """Extract a HuggingFace `org/repo` identifier from a repo URL or shorthand slug, or `""`."""
    raw = (url_or_repo or "").strip()
    if not raw:
        return ""
    m = _HF_REPO_URL_RE.match(raw)
    if m:
        return m.group(1).strip()
    if "://" not in raw and "/" in raw:
        parts = [p.strip() for p in raw.split("/") if p.strip()]
        if len(parts) == 2:
            return f"{parts[0]}/{parts[1]}"
    return ""


def fetch_hf_repo_files(
    repo_id: str,
    *,
    revision: str = "main",
    timeout: float = 20.0,
) -> list[dict[str, Any]]:
    """Query HuggingFace Hub API for the essential snapshot files (`config`, tokenizer, `.safetensors`) of `repo_id`."""
    clean_repo = parse_hf_repo_id(repo_id)
    if not clean_repo:
        return []
    headers = {"User-Agent": "tanukura-rom-genie/0.1.0", "Accept": "application/json"}
    tok = _hf_token()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    enc_repo = urllib.parse.quote(clean_repo, safe="/")
    enc_rev = urllib.parse.quote(revision, safe="")
    tree_url = f"https://huggingface.co/api/models/{enc_repo}/tree/{enc_rev}?recursive=true"
    req = urllib.request.Request(tree_url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        rows = json.loads(resp.read().decode("utf-8"))
    if not isinstance(rows, list):
        return []

    files: list[dict[str, Any]] = []
    has_safetensors = any(
        isinstance(item, dict) and str(item.get("path") or "").lower().endswith(".safetensors")
        for item in rows
    )
    for item in rows:
        if not isinstance(item, dict) or item.get("type") != "file":
            continue
        rel = str(item.get("path") or "").strip().lstrip("/")
        if not rel:
            continue
        low = rel.lower()
        if any(low.startswith(pref) for pref in _HF_SNAPSHOT_SKIP_PREFIXES):
            continue
        if low.endswith((".gguf", ".onnx", ".msgpack", ".h5", ".ot", ".tflite")):
            continue
        if low.endswith(".bin") and has_safetensors:
            continue
        if not (low.endswith(_HF_SNAPSHOT_INCLUDE_EXTS) or (low.endswith(".bin") and not has_safetensors)):
            continue
        lfs = item.get("lfs") if isinstance(item.get("lfs"), dict) else {}
        sha = str(lfs.get("oid") or "").strip().lower()
        sz = int(lfs.get("size") or item.get("size") or 0)
        dl_url = f"https://huggingface.co/{clean_repo}/resolve/{revision}/{urllib.parse.quote(rel, safe='/')}"
        files.append(
            {
                "path": rel,
                "size": sz,
                "sha256": sha,
                "url": dl_url,
                "is_weight": low.endswith(_HF_WEIGHT_EXTS),
            }
        )
    # Download small metadata/config files first, then weight shards.
    return sorted(files, key=lambda f: (1 if f["is_weight"] else 0, str(f["path"]).lower()))


def _publish_bento_model_event(topic: str, payload: dict[str, Any]) -> None:
    """Fail-open publish to the shared `tanukura_bento` event bus when available."""
    try:
        from tanukura_bento import BentoEventBus

        BentoEventBus().publish(topic, source_app="rom-genie", payload=payload, push_to_peers=False, async_push=True)
    except Exception:  # noqa: BLE001
        pass


def link_vault_file_to_target(vault_file: Path, target_path: Path) -> tuple[bool, str]:
    """Create a zero-copy hard link (same drive) or symlink (cross-drive) from `vault_file` -> `target_path`."""
    src = Path(vault_file).resolve()
    dst = Path(target_path)
    if not src.is_file():
        return False, f"vault source missing: {src}"

    if dst.exists():
        try:
            if os.path.samefile(src, dst):
                return True, "already hard-linked"
        except OSError:
            pass
        return True, "target already exists"

    dst.parent.mkdir(parents=True, exist_ok=True)
    same_drive = _drive_key(src) == _drive_key(dst)
    if same_drive:
        try:
            os.link(str(src), str(dst))
            _publish_bento_model_event(
                "model.linked",
                {"source": str(src), "target": str(dst), "link_type": "hardlink"},
            )
            return True, "hard-linked from model vault"
        except OSError as exc:
            # Fall through to symlink if filesystem doesn't support hard links.
            hardlink_err = str(exc)
    else:
        hardlink_err = "cross-drive"

    try:
        os.symlink(str(src), str(dst))
        _publish_bento_model_event(
            "model.linked",
            {"source": str(src), "target": str(dst), "link_type": "symlink"},
        )
        return True, f"symlinked from model vault ({hardlink_err})"
    except OSError as exc:
        return False, f"link failed ({hardlink_err}; symlink: {exc})"


def parse_hf_file_url(url: str) -> tuple[str, str, str] | None:
    """Extract `(repo_id, revision, file_path)` from a Hugging Face `resolve`/`blob` URL, or `None`."""
    m = _HF_URL_RE.match((url or "").strip())
    if not m:
        return None
    repo_id, rev, fpath = m.group(1), m.group(2), urllib.parse.unquote(m.group(3))
    return repo_id, rev, fpath


def _hf_token() -> str | None:
    tok = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")
    if tok and tok.strip():
        return tok.strip()
    token_file = Path.home() / ".cache" / "huggingface" / "token"
    if token_file.is_file():
        try:
            val = token_file.read_text(encoding="utf-8").strip()
            if val:
                return val
        except OSError:
            pass
    return None


def fetch_hf_expected_sha256(
    url: str,
    *,
    filename: str = "",
    timeout: float = 20.0,
) -> tuple[str, int]:
    """Fetch authoritative `(expected_sha256, remote_size_bytes)` from Hugging Face Hub for `url`."""
    parsed = parse_hf_file_url(url)
    if parsed is None:
        return "", 0
    repo_id, revision, rel_path = parsed
    headers = {"User-Agent": "tanukura-rom-genie/0.1.0", "Accept": "application/json"}
    tok = _hf_token()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    enc_repo = urllib.parse.quote(repo_id, safe="/")
    enc_rev = urllib.parse.quote(revision, safe="")
    tree_url = f"https://huggingface.co/api/models/{enc_repo}/tree/{enc_rev}?recursive=true"
    try:
        req = urllib.request.Request(tree_url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            rows = json.loads(resp.read().decode("utf-8"))
        if isinstance(rows, list):
            wanted_rel = rel_path.lower()
            wanted_name = (filename or Path(rel_path).name).lower()
            fallback_match: tuple[str, int] = ("", 0)
            for item in rows:
                if not isinstance(item, dict) or item.get("type") != "file":
                    continue
                p = str(item.get("path") or "")
                lfs = item.get("lfs") if isinstance(item.get("lfs"), dict) else {}
                sha = str(lfs.get("oid") or "").strip().lower()
                sz = int(lfs.get("size") or item.get("size") or 0)
                if p.lower() == wanted_rel:
                    return sha, sz
                if Path(p).name.lower() == wanted_name and not fallback_match[0]:
                    fallback_match = (sha, sz)
            if fallback_match[0] or fallback_match[1]:
                return fallback_match
    except Exception:  # noqa: BLE001
        pass

    # Fallback: HEAD request for X-Linked-Etag (HF returns 64-hex SHA-256 on LFS blobs)
    try:
        req = urllib.request.Request(url, headers=headers, method="HEAD")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            etag = (resp.headers.get("X-Linked-Etag") or resp.headers.get("ETag") or "").strip().strip('"')
            clen = int(resp.headers.get("Content-Length") or 0)
            if re.fullmatch(r"[0-9a-fA-F]{64}", etag):
                return etag.lower(), clen
            return "", clen
    except Exception:  # noqa: BLE001
        return "", 0


def _find_cipher_crest_python() -> Path | None:
    """Locate `tanukura-tools/.venv` Python containing `cipher_crest`."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        for rel in (
            Path("tanukura-tools") / ".venv" / "Scripts" / "python.exe",
            Path("tanukura-tools") / ".venv" / "bin" / "python",
        ):
            cand = parent / rel
            if cand.is_file():
                return cand
    return None


def verify_file_with_cipher_crest(
    file_path: Path,
    expected_sha256: str | None = None,
    *,
    timeout: float = 600.0,
) -> tuple[bool, str, str]:
    """Validate `file_path` via `cipher-crest` NIST FIPS 180-4 SHA-256 engine.

    Returns `(ok, actual_sha256, detail)`.
    - When `expected_sha256` is supplied, `ok` is True ONLY on exact constant-time match.
    - Prefers direct import of `cipher_crest.engine.compute_artifact_digests` (with streaming chunks),
      falling back to invoking `tanukura-tools/.venv` `cipher_crest.cli hash --verify` subprocess.
    """
    target = Path(file_path).resolve()
    if not target.is_file():
        return False, "", f"file not found: {target}"
    exp = (expected_sha256 or "").strip() or None

    # 1. Try direct import first (fast, zero subprocess overhead when installed in current venv)
    try:
        from cipher_crest.engine import compute_artifact_digests

        rep = compute_artifact_digests(target, verify_expected=exp)
        if exp is None:
            return True, rep.sha256, "cipher-crest SHA-256 computed"
        if rep.verified:
            return True, rep.sha256, f"cipher-crest verified ({rep.matched_algorithm or 'sha256'})"
        return False, rep.sha256, f"cipher-crest SHA-256 MISMATCH (expected {exp[:12]}…, got {rep.sha256[:12]}…)"
    except ImportError:
        pass

    # 2. Subprocess bridge into sibling `tanukura-tools/.venv` `cipher_crest` engine
    tools_py = _find_cipher_crest_python()
    if tools_py is not None:
        code = (
            "import json, sys; from pathlib import Path; "
            "from cipher_crest.engine import compute_artifact_digests; "
            "exp = sys.argv[2] or None; "
            "rep = compute_artifact_digests(Path(sys.argv[1]), verify_expected=exp); "
            "print(json.dumps({'sha256': rep.sha256, 'verified': rep.verified, 'alg': rep.matched_algorithm}))"
        )
        creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                [str(tools_py), "-c", code, str(target), exp or ""],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
                creationflags=creation,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                parsed = json.loads(proc.stdout.strip().splitlines()[-1])
                actual = str(parsed.get("sha256") or "")
                verified = parsed.get("verified")
                if exp is None:
                    return bool(actual), actual, "cipher-crest SHA-256 computed (tools venv)"
                if verified is True:
                    return True, actual, f"cipher-crest verified ({parsed.get('alg') or 'sha256'})"
                return False, actual, f"cipher-crest SHA-256 MISMATCH (expected {exp[:12]}…, got {actual[:12]}…)"
        except Exception:  # noqa: BLE001
            pass

    # 3. Pure-stdlib FIPS 180-4 streaming fallback if cipher-crest venv is unavailable
    import hashlib
    import hmac

    h = hashlib.sha256()
    with target.open("rb") as fh:
        while True:
            buf = fh.read(8 * 1024 * 1024)
            if not buf:
                break
            h.update(buf)
    actual = h.hexdigest()
    if exp is None:
        return True, actual, "SHA-256 computed (stdlib fallback)"
    cleaned = exp.split(":", 1)[1].strip().lower() if ":" in exp else exp.lower()
    if hmac.compare_digest(actual.lower(), cleaned):
        return True, actual, "SHA-256 verified (stdlib fallback)"
    return False, actual, f"SHA-256 MISMATCH (expected {cleaned[:12]}…, got {actual[:12]}…)"


def _persist_pipeline_receipt(plan: ModelPipelinePlan, *, stage: str, state_path: Path | None = None) -> None:
    """Persist structured JSON receipt atomically (`AP-DUR-001`) so agents & TUI share exact state."""
    dest = state_path if state_path is not None else pipeline_state_path()
    payload = {
        "schema": MODEL_PIPELINE_CONTRACT["schema"],
        "updated_at": datetime.now(UTC).isoformat(),
        "stage": stage,
        "cart_id": plan.cart_id,
        "cheat_code": plan.cheat_code,
        "comfyui_models_dir": plan.comfyui_models_dir,
        "vault_root": plan.vault_root,
        "vault_free_gb": plan.vault_free_gb,
        "vault_total_gb": plan.vault_total_gb,
        "required_download_gb": plan.required_download_gb,
        "headroom_gb": plan.headroom_gb,
        "has_disk_space": plan.has_disk_space,
        "summary": plan.summary,
        "items": [
            {
                "name": it.dep.name,
                "directory": it.dep.directory,
                "url": it.dep.url,
                "status": it.status,
                "target_path": it.target_path,
                "vault_path": it.vault_path,
                "expected_sha256": it.expected_sha256,
                "actual_sha256": it.actual_sha256,
                "size_gb": it.size_gb,
                "message": it.message,
            }
            for it in plan.items
        ],
    }
    try:
        atomic_write_text(dest, json.dumps(payload, indent=2), encoding="utf-8")
    except OSError:
        pass


def resolve_and_link_cheat_models(
    spec: CartridgeSpec,
    cheat: CheatCode,
    *,
    comfyui_dir: Path | None = None,
    vault_root: Path | None = None,
    headroom_gb: float = DEFAULT_HEADROOM_GB,
    state_path: Path | None = None,
) -> ModelPipelinePlan:
    """Stage 1: Check ComfyUI -> query `model-mapper` vault & auto-hard-link -> check disk space for any missing."""
    v_root = resolve_vault_root(vault_root)
    c_models = resolve_comfyui_models_dir(comfyui_dir)
    vols, _, _ = probe_system_storage(vault_root=v_root, comfyui_models_dir=c_models, use_cache=False)
    vault_vol = next((v for v in vols if v.model_vault), vols[0] if vols else None)
    free_gb = vault_vol.free_gb if vault_vol is not None else 0.0
    total_gb = vault_vol.total_gb if vault_vol is not None else 0.0

    items: list[ModelResolutionItem] = []
    req_download_gb = 0.0
    eff_comfy_root = (
        c_models.parent
        if (c_models is not None and c_models.name.lower() == "models")
        else comfyui_dir
    )
    effective_deps = resolve_effective_cheat_models(cheat, comfyui_dir=eff_comfy_root)

    for dep in effective_deps:
        is_hf_dir_dep = spec.application == "unsloth" or dep.directory.strip().lower().startswith("llm")
        if is_hf_dir_dep:
            hf_dir = find_hf_model_dir_in_vault(dep.name, v_root)
            if hf_dir is not None:
                items.append(
                    ModelResolutionItem(
                        dep=dep,
                        status="linked",
                        target_path=str(hf_dir),
                        vault_path=str(hf_dir),
                        size_gb=round(_dir_size_bytes(hf_dir) / _GIB, 2),
                        message=f"present in central vault ({hf_dir.parent.name}/{hf_dir.name})",
                    )
                )
                continue
            est_gb = dep.size_gb if dep.size_gb > 0.0 else 0.0
            req_download_gb += est_gb
            dest_dir = hf_model_vault_dest(dep.name, v_root, dep.directory)
            items.append(
                ModelResolutionItem(
                    dep=dep,
                    status="missing",
                    target_path=str(dest_dir),
                    vault_path=str(dest_dir),
                    size_gb=est_gb,
                    message="not in vault — HF model snapshot download required",
                )
            )
            continue

        target = (c_models / Path(dep.rel_path)) if c_models is not None else Path(dep.rel_path)
        if c_models is not None and target.is_file() and target.stat().st_size > 0:
            items.append(
                ModelResolutionItem(
                    dep=dep,
                    status="linked",
                    target_path=str(target),
                    size_gb=round(target.stat().st_size / _GIB, 2),
                    message="present in ComfyUI models",
                )
            )
            continue

        vault_match = find_in_model_vault(dep.name, v_root, allow_compatible=True)
        if vault_match is not None:
            is_compat = vault_match.name.lower() != dep.name.lower()
            link_target = (target.parent / vault_match.name) if is_compat else target
            if c_models is not None:
                if link_target.is_file() and link_target.stat().st_size > 0:
                    items.append(
                        ModelResolutionItem(
                            dep=dep,
                            status="linked",
                            target_path=str(link_target),
                            vault_path=str(vault_match),
                            size_gb=round(link_target.stat().st_size / _GIB, 2),
                            message=(
                                f"compatible in ComfyUI ({vault_match.name})"
                                if is_compat
                                else "present in ComfyUI models"
                            ),
                        )
                    )
                    continue
                ok_link, note = link_vault_file_to_target(vault_match, link_target)
                if ok_link and is_compat:
                    note = f"hard-linked compatible ({vault_match.name})"
                items.append(
                    ModelResolutionItem(
                        dep=dep,
                        status="newly_linked" if ok_link else "error",
                        target_path=str(link_target),
                        vault_path=str(vault_match),
                        size_gb=round(vault_match.stat().st_size / _GIB, 2),
                        message=note,
                    )
                )
            else:
                items.append(
                    ModelResolutionItem(
                        dep=dep,
                        status="linked",
                        vault_path=str(vault_match),
                        size_gb=round(vault_match.stat().st_size / _GIB, 2),
                        message=(
                            f"compatible in vault ({vault_match.name})"
                            if is_compat
                            else "present in vault (ComfyUI dir unconfigured)"
                        ),
                    )
                )
            continue

        est_gb = dep.size_gb if dep.size_gb > 0.0 else 0.0
        req_download_gb += est_gb
        items.append(
            ModelResolutionItem(
                dep=dep,
                status="missing",
                target_path=str(target) if c_models is not None else "",
                vault_path=str(v_root / _vault_subdir_for_comfy_dir(dep.directory, v_root) / dep.name),
                size_gb=est_gb,
                message="not in vault — download required",
            )
        )

    req_download_gb = round(req_download_gb, 2)
    has_space = vault_vol.fits(req_download_gb, headroom_gb=headroom_gb) if vault_vol is not None else False

    newly = sum(1 for i in items if i.status == "newly_linked")
    missing = [i for i in items if i.needs_download]
    if not items:
        summary = f"✓ {cheat.code}: no external models required"
    elif not missing:
        if newly > 0:
            summary = f"✓ Hard-linked {newly} model(s) from vault ({len(items)}/{len(items)} ready)"
        else:
            summary = f"✓ All {len(items)}/{len(items)} models already linked & ready"
    elif not has_space:
        summary = (
            f"⚠ INSUFFICIENT DISK SPACE on {v_root}: need ~{req_download_gb:.1f}G (+{headroom_gb:.0f}G buffer), "
            f"only {free_gb:.1f}G free"
        )
    else:
        linked_prefix = f"Linked {newly} from vault · " if newly else ""
        summary = (
            f"{linked_prefix}{len(missing)} missing (~{req_download_gb:.1f}G) · "
            f"{free_gb:.1f}G free — confirm download?"
        )

    plan = ModelPipelinePlan(
        cart_id=spec.cart_id,
        cheat_code=cheat.code,
        comfyui_models_dir=str(c_models) if c_models is not None else "",
        vault_root=str(v_root),
        vault_free_gb=free_gb,
        vault_total_gb=total_gb,
        required_download_gb=req_download_gb,
        headroom_gb=headroom_gb,
        has_disk_space=has_space,
        items=tuple(items),
        summary=summary,
    )
    _persist_pipeline_receipt(plan, stage="resolved", state_path=state_path)
    return plan


def _stream_download_url(
    url: str,
    part_path: Path,
    *,
    timeout: float = 60.0,
    job: ModelDownloadJob | None = None,
    file_index: int = 0,
    expected_bytes: int = 0,
    bytes_offset: int = 0,
    batch_total_bytes: int = 0,
    label: str = "",
) -> int:
    """Download `url` to `part_path` in 256 KiB chunks with live `%`, speed, HTTP Range resume on pause, and instant cancel."""
    part_path.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    total_bytes = max(0, int(expected_bytes or 0))
    ewma_bps = 0.0
    last_ts = time.monotonic()
    last_bytes = 0
    msg_dl = f"downloading {label}…" if label else "downloading…"

    def _report_total() -> int:
        return batch_total_bytes if batch_total_bytes > 0 else total_bytes

    while True:
        if job is not None:
            if job.is_cancelled:
                raise _DownloadCancelledError("cancelled by user")
            if not job.wait_if_paused():
                raise _DownloadCancelledError("cancelled while paused")

        headers = {"User-Agent": "tanukura-rom-genie/0.1.0"}
        tok = _hf_token()
        if tok and "huggingface.co" in url.lower():
            headers["Authorization"] = f"Bearer {tok}"

        resume_from = written if (written > 0 and part_path.is_file()) else 0
        if resume_from > 0:
            headers["Range"] = f"bytes={resume_from}-"

        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status_code = int(getattr(resp, "status", 200) or 200)
            clen = int(resp.headers.get("Content-Length") or 0)
            if resume_from > 0 and status_code == 206:
                mode = "ab"
                if clen > 0:
                    total_bytes = max(total_bytes, resume_from + clen)
            else:
                mode = "wb"
                written = 0
                if clen > 0:
                    total_bytes = clen

            if job is not None:
                job.update_file(
                    file_index,
                    stage="downloading",
                    status="downloading",
                    bytes_done=bytes_offset + written,
                    bytes_total=_report_total(),
                    speed_bps=ewma_bps,
                    message=msg_dl,
                )

            last_ts = time.monotonic()
            last_bytes = written
            paused_mid_stream = False

            with part_path.open(mode) as out:
                while True:
                    if job is not None:
                        if job.is_cancelled:
                            raise _DownloadCancelledError("cancelled by user")
                        if job.is_paused:
                            out.flush()
                            job.update_file(
                                file_index,
                                bytes_done=bytes_offset + written,
                                bytes_total=_report_total(),
                                speed_bps=0.0,
                                message="paused — resume via HTTP Range",
                            )
                            paused_mid_stream = True
                            break
                    chunk = resp.read(_DOWNLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    out.write(chunk)
                    written += len(chunk)
                    now = time.monotonic()
                    dt = now - last_ts
                    if dt >= 0.12 or (total_bytes > 0 and written >= total_bytes):
                        inst_bps = (written - last_bytes) / max(dt, 1e-3)
                        ewma_bps = inst_bps if ewma_bps <= 0.0 else (0.35 * inst_bps + 0.65 * ewma_bps)
                        last_ts = now
                        last_bytes = written
                        if job is not None:
                            job.update_file(
                                file_index,
                                stage="downloading",
                                status="downloading",
                                bytes_done=bytes_offset + written,
                                bytes_total=_report_total(),
                                speed_bps=ewma_bps,
                                message=msg_dl,
                            )
            if paused_mid_stream:
                # Close socket cleanly while paused; on Resume the outer loop reopens with HTTP Range!
                continue
            return written


def _download_hf_repo_snapshot(
    dep: CheatModelDep,
    dest_dir: Path,
    *,
    vault_root: Path,
    comfyui_models_dir: Path | None,
    headroom_gb: float,
    idx: int,
    downloader: Callable[[str, Path], int] | None,
    hf_repo_files_lookup: Callable[[str], list[dict[str, Any]]] | None,
    verify_fn: Callable[[Path, str | None], tuple[bool, str, str]],
    on_progress: Callable[[str], None] | None,
    job: ModelDownloadJob | None,
) -> ModelResolutionItem:
    """Download an entire HuggingFace model snapshot centrally into `dest_dir` with live progress & cipher-crest SHA-256."""
    repo_id = parse_hf_repo_id(dep.url) or parse_hf_repo_id(dep.name)
    if not repo_id:
        msg = f"cannot parse HuggingFace repo ID from {dep.url or dep.name!r}"
        if job is not None:
            job.update_file(idx, status="error", message=msg, detail=f"⚠ {dep.name}: {msg}")
        return ModelResolutionItem(dep=dep, status="error", target_path=str(dest_dir), vault_path=str(dest_dir), size_gb=dep.size_gb, message=msg)

    if on_progress is not None:
        on_progress(f"Querying HuggingFace snapshot manifest for {repo_id}…")
    if job is not None:
        job.update_file(
            idx,
            stage="downloading",
            status="downloading",
            message=f"listing {repo_id}…",
            detail=f"Fetching HuggingFace snapshot manifest for {repo_id}…",
        )

    tree_fn = hf_repo_files_lookup if hf_repo_files_lookup is not None else fetch_hf_repo_files
    try:
        files = tree_fn(repo_id)
    except Exception as exc:  # noqa: BLE001
        msg = f"HF manifest fetch failed for {repo_id}: {exc}"
        if job is not None:
            job.update_file(idx, status="error", message=msg, detail=f"⚠ {dep.name}: {msg}")
        return ModelResolutionItem(dep=dep, status="error", target_path=str(dest_dir), vault_path=str(dest_dir), size_gb=dep.size_gb, message=msg)

    if not files:
        msg = f"no downloadable model files found in {repo_id}"
        if job is not None:
            job.update_file(idx, status="error", message=msg, detail=f"⚠ {dep.name}: {msg}")
        return ModelResolutionItem(dep=dep, status="error", target_path=str(dest_dir), vault_path=str(dest_dir), size_gb=dep.size_gb, message=msg)

    total_bytes = sum(max(0, int(f.get("size") or 0)) for f in files)
    remote_gb = (total_bytes / _GIB) if total_bytes > 0 else dep.size_gb
    live_vols, _, _ = probe_system_storage(vault_root=vault_root, comfyui_models_dir=comfyui_models_dir, use_cache=False)
    live_v = next((v for v in live_vols if v.model_vault), live_vols[0] if live_vols else None)
    if remote_gb > 0.0 and live_v is not None and not live_v.fits(remote_gb, headroom_gb=headroom_gb):
        msg = f"insufficient disk space ({live_v.free_gb:.1f}G free < {remote_gb + headroom_gb:.1f}G)"
        if job is not None:
            job.update_file(idx, status="insufficient_space", message=msg, detail=f"⚠ {dep.name}: {msg}")
        return ModelResolutionItem(
            dep=dep,
            status="insufficient_space",
            target_path=str(dest_dir),
            vault_path=str(dest_dir),
            size_gb=round(remote_gb, 2),
            message=msg,
        )

    dest_dir.mkdir(parents=True, exist_ok=True)
    completed_bytes = 0
    last_sha = ""
    last_expected_sha = ""
    verified_weights = 0

    for f_entry in files:
        if job is not None and (job.is_cancelled or not job.wait_if_paused()):
            return ModelResolutionItem(
                dep=dep,
                status="cancelled",
                target_path=str(dest_dir),
                vault_path=str(dest_dir),
                size_gb=round(remote_gb, 2),
                message="cancelled by user",
            )
        rel_path = str(f_entry.get("path") or "").strip().lstrip("/")
        if not rel_path or ".." in Path(rel_path).parts:
            continue
        f_url = str(f_entry.get("url") or "").strip()
        f_size = max(0, int(f_entry.get("size") or 0))
        f_sha = str(f_entry.get("sha256") or "").strip().lower()
        is_weight = bool(f_entry.get("is_weight")) or rel_path.lower().endswith(_HF_WEIGHT_EXTS)
        target_file = dest_dir / Path(*rel_path.split("/"))

        # Resume cleanly across sessions: skip already-materialized files with matching size.
        if target_file.is_file() and target_file.stat().st_size > 0 and (f_size == 0 or target_file.stat().st_size == f_size):
            completed_bytes += target_file.stat().st_size
            if job is not None:
                job.update_file(
                    idx,
                    stage="downloading",
                    status="downloading",
                    bytes_done=completed_bytes,
                    bytes_total=max(total_bytes, completed_bytes),
                    message=f"cached {Path(rel_path).name}",
                )
            continue

        part_path = target_file.with_name(f".{target_file.name}.part")
        if on_progress is not None:
            on_progress(f"Downloading {repo_id}/{rel_path}…")
        try:
            if downloader is not None:
                if job is not None and (job.is_cancelled or not job.wait_if_paused()):
                    raise _DownloadCancelledError("cancelled by user")
                dl_bytes = downloader(f_url, part_path)
                if job is not None:
                    job.update_file(
                        idx,
                        bytes_done=completed_bytes + dl_bytes,
                        bytes_total=max(total_bytes, completed_bytes + dl_bytes),
                        message=f"downloaded {Path(rel_path).name}",
                    )
            else:
                dl_bytes = _stream_download_url(
                    f_url,
                    part_path,
                    job=job,
                    file_index=idx,
                    expected_bytes=f_size,
                    bytes_offset=completed_bytes,
                    batch_total_bytes=total_bytes,
                    label=Path(rel_path).name,
                )
        except _DownloadCancelledError:
            part_path.unlink(missing_ok=True)
            return ModelResolutionItem(
                dep=dep,
                status="cancelled",
                target_path=str(dest_dir),
                vault_path=str(dest_dir),
                size_gb=round(remote_gb, 2),
                message="cancelled by user",
            )
        except Exception as exc:  # noqa: BLE001
            part_path.unlink(missing_ok=True)
            msg = f"download failed ({rel_path}): {exc}"
            if job is not None:
                job.update_file(idx, status="error", message=msg, detail=f"⚠ {dep.name}: {msg}")
            return ModelResolutionItem(
                dep=dep,
                status="error",
                target_path=str(dest_dir),
                vault_path=str(dest_dir),
                size_gb=round(remote_gb, 2),
                message=msg,
            )

        if is_weight or f_sha:
            if on_progress is not None:
                on_progress(f"Validating {Path(rel_path).name} SHA-256 via cipher-crest…")
            if job is not None:
                job.update_file(
                    idx,
                    stage="verifying",
                    status="verifying",
                    bytes_done=completed_bytes + dl_bytes,
                    bytes_total=max(total_bytes, completed_bytes + dl_bytes),
                    speed_bps=0.0,
                    message=f"verifying {Path(rel_path).name} (cipher-crest)…",
                    detail=f"⛨ Validating {Path(rel_path).name} via cipher-crest…",
                    verify_done=0,
                    verify_total=dl_bytes,
                )
            ok_hash, actual_sha, hash_detail = verify_fn(part_path, f_sha or None)
            if not ok_hash:
                part_path.unlink(missing_ok=True)
                if job is not None:
                    job.update_file(
                        idx,
                        status="hash_mismatch",
                        message=hash_detail,
                        sha256_prefix=actual_sha[:12],
                        detail=f"⚠ {Path(rel_path).name}: {hash_detail}",
                    )
                _publish_bento_model_event(
                    "model.quarantined",
                    {"name": f"{repo_id}/{rel_path}", "expected_sha256": f_sha, "actual_sha256": actual_sha, "reason": hash_detail},
                )
                return ModelResolutionItem(
                    dep=dep,
                    status="hash_mismatch",
                    target_path=str(dest_dir),
                    vault_path=str(dest_dir),
                    expected_sha256=f_sha,
                    actual_sha256=actual_sha,
                    size_gb=round(dl_bytes / _GIB, 2),
                    message=f"{Path(rel_path).name}: {hash_detail}",
                )
            last_sha = actual_sha
            last_expected_sha = f_sha
            verified_weights += 1

        atomic_promote_file(part_path, target_file)
        completed_bytes += dl_bytes

    final_bytes = _dir_size_bytes(dest_dir)
    _publish_bento_model_event(
        "model.verified",
        {
            "name": repo_id,
            "vault_path": str(dest_dir),
            "sha256": last_sha,
            "files": len(files),
            "verifier": "cipher-crest",
        },
    )
    note = f"centralized HF snapshot ({len(files)} files · {verified_weights} cipher-crest verified)"
    if job is not None:
        job.update_file(
            idx,
            status="downloaded_verified",
            bytes_done=max(final_bytes, completed_bytes),
            bytes_total=max(final_bytes, completed_bytes),
            sha256_prefix=last_sha[:12],
            message=note,
            verify_done=final_bytes,
            verify_total=final_bytes,
        )
    return ModelResolutionItem(
        dep=dep,
        status="downloaded_verified",
        target_path=str(dest_dir),
        vault_path=str(dest_dir),
        expected_sha256=last_expected_sha,
        actual_sha256=last_sha,
        size_gb=round(final_bytes / _GIB, 2),
        message=note,
    )


def download_verify_and_link_models(
    spec: CartridgeSpec,
    cheat: CheatCode,
    plan: ModelPipelinePlan | None = None,
    *,
    comfyui_dir: Path | None = None,
    vault_root: Path | None = None,
    headroom_gb: float = DEFAULT_HEADROOM_GB,
    downloader: Callable[[str, Path], int] | None = None,
    hf_sha_lookup: Callable[[str, str], tuple[str, int]] | None = None,
    hf_repo_files_lookup: Callable[[str], list[dict[str, Any]]] | None = None,
    verifier: Callable[[Path, str | None], tuple[bool, str, str]] | None = None,
    on_progress: Callable[[str], None] | None = None,
    job: ModelDownloadJob | None = None,
    state_path: Path | None = None,
) -> ModelPipelinePlan:
    """Stage 2 (after user confirms): check disk -> download to vault -> `cipher-crest` SHA256 -> hard-link.

    Supports live `ModelDownloadJob` byte-level progress, Pause/Resume (HTTP Range), and instant Cancel.
    """
    active_plan = (
        plan
        if plan is not None
        else resolve_and_link_cheat_models(
            spec,
            cheat,
            comfyui_dir=comfyui_dir,
            vault_root=vault_root,
            headroom_gb=headroom_gb,
            state_path=state_path,
        )
    )
    v_root = Path(active_plan.vault_root) if active_plan.vault_root else resolve_vault_root(vault_root)
    c_models = (
        Path(active_plan.comfyui_models_dir)
        if active_plan.comfyui_models_dir
        else resolve_comfyui_models_dir(comfyui_dir)
    )

    sha_fn = (
        hf_sha_lookup
        if hf_sha_lookup is not None
        else (lambda u, fn: fetch_hf_expected_sha256(u, filename=fn))
    )
    verify_fn = verifier if verifier is not None else verify_file_with_cipher_crest

    # Re-verify live disk space before writing a single byte!
    vols, _, _ = probe_system_storage(vault_root=v_root, comfyui_models_dir=c_models, use_cache=False)
    vault_vol = next((v for v in vols if v.model_vault), vols[0] if vols else None)
    free_gb = vault_vol.free_gb if vault_vol is not None else 0.0
    total_gb = vault_vol.total_gb if vault_vol is not None else 0.0

    if vault_vol is None or not vault_vol.fits(active_plan.required_download_gb, headroom_gb=headroom_gb):
        blocked_items = tuple(
            ModelResolutionItem(
                dep=it.dep,
                status="insufficient_space" if it.needs_download else it.status,
                target_path=it.target_path,
                vault_path=it.vault_path,
                size_gb=it.size_gb,
                message=(
                    f"blocked: need {active_plan.required_download_gb:.1f}G (+{headroom_gb:.0f}G), {free_gb:.1f}G free"
                    if it.needs_download
                    else it.message
                ),
            )
            for it in active_plan.items
        )
        blocked = ModelPipelinePlan(
            cart_id=active_plan.cart_id,
            cheat_code=active_plan.cheat_code,
            comfyui_models_dir=str(c_models) if c_models is not None else "",
            vault_root=str(v_root),
            vault_free_gb=free_gb,
            vault_total_gb=total_gb,
            required_download_gb=active_plan.required_download_gb,
            headroom_gb=headroom_gb,
            has_disk_space=False,
            items=blocked_items,
            summary=f"⚠ Download blocked: insufficient space ({free_gb:.1f}G free < {active_plan.required_download_gb + headroom_gb:.1f}G)",
        )
        _persist_pipeline_receipt(blocked, stage="insufficient_space", state_path=state_path)
        if job is not None:
            job.finish("insufficient_space", blocked.summary, result_plan=blocked)
        return blocked

    updated: list[ModelResolutionItem] = []
    verified_count = 0
    failed_count = 0
    cancelled = False

    for idx, item in enumerate(active_plan.items):
        if not item.needs_download:
            updated.append(item)
            continue

        if job is not None and (job.is_cancelled or not job.wait_if_paused()):
            cancelled = True
            updated.append(
                ModelResolutionItem(
                    dep=item.dep,
                    status="cancelled",
                    target_path=item.target_path,
                    vault_path=item.vault_path,
                    size_gb=item.size_gb,
                    message="cancelled by user",
                )
            )
            continue

        dep: CheatModelDep = item.dep
        is_hf_dir_dep = (
            spec.application == "unsloth" or dep.directory.strip().lower().startswith("llm")
        ) and parse_hf_file_url(dep.url) is None
        if is_hf_dir_dep:
            dest_dir = Path(item.vault_path) if item.vault_path else hf_model_vault_dest(dep.name, v_root, dep.directory)
            res_item = _download_hf_repo_snapshot(
                dep,
                dest_dir,
                vault_root=v_root,
                comfyui_models_dir=c_models,
                headroom_gb=headroom_gb,
                idx=idx,
                downloader=downloader,
                hf_repo_files_lookup=hf_repo_files_lookup,
                verify_fn=verify_fn,
                on_progress=on_progress,
                job=job,
            )
            updated.append(res_item)
            if res_item.status == "downloaded_verified":
                verified_count += 1
            elif res_item.status == "cancelled":
                cancelled = True
            else:
                failed_count += 1
            continue

        if not dep.url:
            failed_count += 1
            msg = "no download URL declared in template"
            if job is not None:
                job.update_file(idx, status="error", message=msg, detail=f"⚠ {dep.name}: {msg}")
            updated.append(
                ModelResolutionItem(
                    dep=dep,
                    status="error",
                    target_path=item.target_path,
                    vault_path=item.vault_path,
                    size_gb=item.size_gb,
                    message=msg,
                )
            )
            continue

        vault_dest = v_root / _vault_subdir_for_comfy_dir(dep.directory, v_root) / dep.name
        part_path = vault_dest.with_name(f".{vault_dest.name}.part")
        if on_progress is not None:
            on_progress(f"Querying HF SHA-256 & downloading {dep.name}…")
        if job is not None:
            job.update_file(
                idx,
                stage="downloading",
                status="downloading",
                message="fetching HF metadata…",
                detail=f"Fetching Hugging Face SHA-256 & size for {dep.name}…",
            )

        expected_sha, remote_bytes = sha_fn(dep.url, dep.name)
        remote_gb = (remote_bytes / _GIB) if remote_bytes > 0 else dep.size_gb
        if job is not None and remote_bytes > 0:
            job.update_file(
                idx,
                bytes_total=remote_bytes,
                sha256_prefix=expected_sha[:12],
                detail=f"Downloading {dep.name}…",
            )

        # Per-file live space guard (handles templates where size_gb was 0 in metadata!)
        live_vols, _, _ = probe_system_storage(vault_root=v_root, comfyui_models_dir=c_models, use_cache=False)
        live_v = next((v for v in live_vols if v.model_vault), live_vols[0] if live_vols else None)
        if remote_gb > 0.0 and live_v is not None and not live_v.fits(remote_gb, headroom_gb=headroom_gb):
            failed_count += 1
            msg = f"insufficient disk space ({live_v.free_gb:.1f}G free < {remote_gb + headroom_gb:.1f}G)"
            if job is not None:
                job.update_file(idx, status="insufficient_space", message=msg, detail=f"⚠ {dep.name}: {msg}")
            updated.append(
                ModelResolutionItem(
                    dep=dep,
                    status="insufficient_space",
                    target_path=item.target_path,
                    vault_path=str(vault_dest),
                    expected_sha256=expected_sha,
                    size_gb=round(remote_gb, 2),
                    message=msg,
                )
            )
            continue

        try:
            if downloader is not None:
                if job is not None and (job.is_cancelled or not job.wait_if_paused()):
                    raise _DownloadCancelledError("cancelled by user")
                dl_bytes = downloader(dep.url, part_path)
                if job is not None:
                    if job.is_cancelled:
                        raise _DownloadCancelledError("cancelled by user")
                    job.update_file(
                        idx,
                        bytes_done=dl_bytes,
                        bytes_total=max(remote_bytes, dl_bytes),
                        message="downloaded",
                    )
            else:
                dl_bytes = _stream_download_url(
                    dep.url,
                    part_path,
                    job=job,
                    file_index=idx,
                    expected_bytes=remote_bytes,
                )
        except _DownloadCancelledError:
            part_path.unlink(missing_ok=True)
            cancelled = True
            updated.append(
                ModelResolutionItem(
                    dep=dep,
                    status="cancelled",
                    target_path=item.target_path,
                    vault_path=str(vault_dest),
                    expected_sha256=expected_sha,
                    size_gb=item.size_gb,
                    message="cancelled by user",
                )
            )
            continue
        except Exception as exc:  # noqa: BLE001
            part_path.unlink(missing_ok=True)
            failed_count += 1
            msg = f"download failed: {exc}"
            if job is not None:
                job.update_file(idx, status="error", message=msg, detail=f"⚠ {dep.name}: {msg}")
            updated.append(
                ModelResolutionItem(
                    dep=dep,
                    status="error",
                    target_path=item.target_path,
                    vault_path=str(vault_dest),
                    expected_sha256=expected_sha,
                    size_gb=item.size_gb,
                    message=msg,
                )
            )
            continue

        if job is not None and job.is_cancelled:
            part_path.unlink(missing_ok=True)
            cancelled = True
            updated.append(
                ModelResolutionItem(
                    dep=dep,
                    status="cancelled",
                    target_path=item.target_path,
                    vault_path=str(vault_dest),
                    expected_sha256=expected_sha,
                    size_gb=item.size_gb,
                    message="cancelled by user",
                )
            )
            continue

        if on_progress is not None:
            on_progress(f"Validating {dep.name} SHA-256 via cipher-crest…")
        if job is not None:
            job.update_file(
                idx,
                stage="verifying",
                status="verifying",
                bytes_done=dl_bytes,
                bytes_total=max(remote_bytes, dl_bytes),
                speed_bps=0.0,
                message="verifying SHA-256 (cipher-crest)…",
                detail=f"⛨ Validating {dep.name} SHA-256 via cipher-crest…",
                verify_done=0,
                verify_total=dl_bytes,
            )

        ok_hash, actual_sha, hash_detail = verify_fn(part_path, expected_sha or None)
        if job is not None and job.is_cancelled:
            part_path.unlink(missing_ok=True)
            cancelled = True
            updated.append(
                ModelResolutionItem(
                    dep=dep,
                    status="cancelled",
                    target_path=item.target_path,
                    vault_path=str(vault_dest),
                    expected_sha256=expected_sha,
                    size_gb=item.size_gb,
                    message="cancelled by user",
                )
            )
            continue
        if not ok_hash:
            part_path.unlink(missing_ok=True)
            failed_count += 1
            if job is not None:
                job.update_file(
                    idx,
                    status="hash_mismatch",
                    message=hash_detail,
                    sha256_prefix=actual_sha[:12],
                    detail=f"⚠ {dep.name}: {hash_detail}",
                )
            _publish_bento_model_event(
                "model.quarantined",
                {
                    "name": dep.name,
                    "expected_sha256": expected_sha,
                    "actual_sha256": actual_sha,
                    "reason": hash_detail,
                },
            )
            updated.append(
                ModelResolutionItem(
                    dep=dep,
                    status="hash_mismatch",
                    target_path=item.target_path,
                    vault_path=str(vault_dest),
                    expected_sha256=expected_sha,
                    actual_sha256=actual_sha,
                    size_gb=round(dl_bytes / _GIB, 2),
                    message=hash_detail,
                )
            )
            continue

        # Promote verified .part atomically into central vault master & hard-link into ComfyUI!
        atomic_promote_file(part_path, vault_dest)
        _publish_bento_model_event(
            "model.verified",
            {
                "name": dep.name,
                "vault_path": str(vault_dest),
                "sha256": actual_sha,
                "verifier": "cipher-crest",
            },
        )

        link_note = hash_detail
        status_out = "downloaded_verified"
        if c_models is not None:
            target = c_models / Path(dep.rel_path)
            ok_link, lnote = link_vault_file_to_target(vault_dest, target)
            if not ok_link:
                status_out = "error"
                failed_count += 1
                link_note = f"{hash_detail}; {lnote}"
            else:
                verified_count += 1
                link_note = f"{hash_detail} · {lnote}"
        else:
            verified_count += 1

        if job is not None:
            job.update_file(
                idx,
                status=status_out,
                bytes_done=vault_dest.stat().st_size,
                bytes_total=vault_dest.stat().st_size,
                sha256_prefix=actual_sha[:12],
                message=link_note,
                verify_done=dl_bytes,
                verify_total=dl_bytes,
            )

        updated.append(
            ModelResolutionItem(
                dep=dep,
                status=status_out,
                target_path=str(c_models / Path(dep.rel_path)) if c_models is not None else "",
                vault_path=str(vault_dest),
                expected_sha256=expected_sha,
                actual_sha256=actual_sha,
                size_gb=round(vault_dest.stat().st_size / _GIB, 2),
                message=link_note,
            )
        )

    final_vols, _, _ = probe_system_storage(vault_root=v_root, comfyui_models_dir=c_models, use_cache=False)
    final_v = next((v for v in final_vols if v.model_vault), final_vols[0] if final_vols else None)
    final_free = final_v.free_gb if final_v is not None else free_gb

    if cancelled:
        summary = f"✕ Download cancelled · {verified_count} completed before cancel"
        stage_out = "cancelled"
    elif failed_count == 0 and verified_count > 0:
        summary = f"★ Downloaded, cipher-crest SHA-256 verified & hard-linked {verified_count} model(s)"
        stage_out = "completed"
    elif failed_count > 0:
        first_err = next((i.message for i in updated if i.status in ("hash_mismatch", "insufficient_space", "error")), "")
        summary = f"⚠ {verified_count} verified · {failed_count} failed ({first_err})"
        stage_out = "failed"
    else:
        summary = "✓ All models already linked & verified"
        stage_out = "completed"

    result = ModelPipelinePlan(
        cart_id=active_plan.cart_id,
        cheat_code=active_plan.cheat_code,
        comfyui_models_dir=str(c_models) if c_models is not None else "",
        vault_root=str(v_root),
        vault_free_gb=final_free,
        vault_total_gb=total_gb,
        required_download_gb=0.0,
        headroom_gb=headroom_gb,
        has_disk_space=True,
        items=tuple(updated),
        summary=summary,
    )
    _persist_pipeline_receipt(result, stage=stage_out, state_path=state_path)
    if job is not None:
        job.finish(stage_out, summary, result_plan=result)
    return result


def download_verify_and_link_models_async(
    spec: CartridgeSpec,
    cheat: CheatCode,
    plan: ModelPipelinePlan,
    *,
    job: ModelDownloadJob | None = None,
    on_progress: Callable[[str], None] | None = None,
    on_complete: Callable[[ModelPipelinePlan], None] | None = None,
) -> ModelDownloadJob:
    """Run Stage 2 download + `cipher-crest` SHA-256 verification + hard-linking off the TUI thread."""
    active_job = (
        job
        if job is not None
        else ModelDownloadJob.from_plan(spec.cart_id, spec.name, cheat.code, cheat.name, plan)
    )
    active_job.begin_download()

    def _worker() -> None:
        with _PIPELINE_LOCK:
            res = download_verify_and_link_models(
                spec,
                cheat,
                plan,
                on_progress=on_progress,
                job=active_job,
            )
            if on_complete is not None:
                on_complete(res)

    threading.Thread(target=_worker, name="tanukura-model-pipeline", daemon=True).start()
    return active_job
