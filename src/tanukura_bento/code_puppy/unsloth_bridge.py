"""Unsloth Fine-Tuning Foundry Bridge, Self-Provisioning Runtime, Canon Synthesis & Evaluator.

Connects the standalone `UNSLOTH-FORGE` Console Cartridge & ROM Genie Workshop to:

1. **Self-Provisioning Unsloth GPU Runtime** — detects (and on confirmation installs) an isolated
   Linux `uv` virtualenv (`~/.tanukura/unsloth-venv`) inside WSL (`NVIDIA-Workbench` on Windows)
   or native Linux with PyTorch CUDA, `unsloth`, `trl`, `peft`, `bitsandbytes`, and `datasets`.
2. **Centralized Model Vault** — resolves & downloads HuggingFace base models centrally into
   `<vault>/llm/safetensors/<family>/<model>/` (with live disk headroom & `cipher-crest` SHA-256
   verification) and exports trained LoRA adapters & GGUFs centrally into
   `<vault>/loras/unsloth/<world_id>/<recipe>/` and `<vault>/gguf/unsloth/<world_id>/`.
3. **Canon Manifest Integrity Pipeline** — scaffolds, validates, and compiles generic
   `tanukura.canon/v1` world/character manifests, filters synthetic Teacher datasets through a
   deterministic Canon Integrity Gate, compiles self-contained Unsloth SFT/GRPO/DPO scripts,
   and runs adversarial Canon Integrity evaluations.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tanukura_tui.cartridge import CartridgeSpec, builtin_unsloth_forge
from tanukura_tui.rom_genie import (
    CheatCode,
    CheatModelDep,
    generate_cheat_hex_code,
    placement_preset,
    search_cheat_codes,
    unsloth_local_agent_interface,
)

from tanukura_bento.code_puppy.canon_manifest import (
    CanonManifest,
    audit_text_against_canon,
    build_adversarial_eval_suite,
    compile_canon_gbnf_grammar,
    compile_entity_persona_prompt,
    create_starter_canon_manifest,
    load_canon_manifest,
    validate_canon_manifest,
)
from tanukura_bento.code_puppy.cartridge_runtime import shared_cartridge_library, stage_active_cheat_code
from tanukura_bento.code_puppy.catalog import get_puppy_runtime_state_dir
from tanukura_bento.code_puppy.model_pipeline import (
    download_verify_and_link_models,
    find_hf_model_dir_in_vault,
    hf_model_vault_dest,
    list_hf_model_dirs_in_vault,
    resolve_and_link_cheat_models,
    resolve_vault_root,
)
from tanukura_bento.storage.atomic import atomic_write_text

__all__ = [
    "UNSLOTH_AGENT_SYSTEM_PROMPT",
    "UNSLOTH_TOOL_NAMES",
    "activate_unsloth_recipe",
    "create_custom_unsloth_recipe",
    "detect_unsloth_runtime",
    "estimate_unsloth_vram_gb",
    "evaluate_model_against_canon",
    "generate_unsloth_train_script",
    "get_unsloth_run_status",
    "get_unsloth_status",
    "list_exported_unsloth_adapters",
    "preflight_unsloth_recipe",
    "prepare_unsloth_recipe",
    "register_unsloth_tools_on_target",
    "search_unsloth_recipes",
    "setup_unsloth_runtime",
    "start_unsloth_training",
    "stop_unsloth_training",
    "synthesize_canon_dataset",
    "unsloth_exports_root",
    "unsloth_run_state_path",
    "unsloth_state_dir",
    "windows_path_to_wsl",
]

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_RUNTIME_LOCK = threading.Lock()
_RUNTIME_CACHE: tuple[float, dict[str, Any]] | None = None
_RUNTIME_CACHE_TTL_S = 30.0
_DEFAULT_WSL_DISTRO = "NVIDIA-Workbench"
_DEFAULT_VENV_REL = ".tanukura/unsloth-venv"

UNSLOTH_TOOL_NAMES: tuple[str, ...] = (
    "unsloth_status",
    "unsloth_search_recipes",
    "unsloth_prepare",
    "unsloth_canon_init",
    "unsloth_canon_validate",
    "unsloth_synth_dataset",
    "unsloth_train",
    "unsloth_eval",
)

UNSLOTH_AGENT_SYSTEM_PROMPT = (
    "You have native tools for the standalone UNSLOTH-FORGE Console Cartridge (Unsloth QLoRA/GRPO "
    "fine-tuning + Canon Manifest integrity engine + centralized Model Vault).\n"
    "Follow this holistic workflow:\n"
    "1. Call `unsloth_status` or `unsloth_search_recipes` to inspect installed vault models, runtime "
    "readiness, and active ROM Genie recipe.\n"
    "2. Call `unsloth_canon_init` / `unsloth_canon_validate` to create or audit a portable `canon.toml` "
    "world & character manifest (scope, entities, knowledge boundaries, rules).\n"
    "3. Call `unsloth_prepare` before training — it runs all 4 gates (Unsloth Linux GPU runtime, "
    "centralized Model Vault base model, Canon & dataset audit, and VRAM fit). Never run automatic "
    "runtime installation (`auto_setup=True`), model downloads (`auto_download=True`), or live training "
    "(`dry_run=False`) without clear user intent.\n"
    "4. Use `unsloth_synth_dataset` to generate Canon-filtered JSONL datasets via any configured "
    "OpenAI-compatible Teacher endpoint (every row is audited deterministically against `canon.toml`).\n"
    "5. Use `unsloth_train` (preview with `dry_run=True` first, then launch with `dry_run=False`) and "
    "`unsloth_eval` to score student adherence against the adversarial Canon eval suite."
)

_MODEL_REPO_DEFAULTS: dict[str, tuple[str, float]] = {
    "Qwen3-4B-Instruct-2507": ("Qwen/Qwen3-4B-Instruct-2507", 7.6),
    "unsloth/Phi-4-mini-instruct": ("unsloth/Phi-4-mini-instruct", 7.6),
    "unsloth/Llama-3.2-3B-Instruct": ("unsloth/Llama-3.2-3B-Instruct", 6.4),
    "unsloth/Llama-3.2-1B-Instruct": ("unsloth/Llama-3.2-1B-Instruct", 2.5),
    "Qwen2.5-Coder-7B-Instruct": ("Qwen/Qwen2.5-Coder-7B-Instruct", 14.5),
    "unsloth/Qwen3-1.7B": ("unsloth/Qwen3-1.7B", 3.4),
    "unsloth/Qwen3-0.6B": ("unsloth/Qwen3-0.6B", 1.2),
    "unsloth/gemma-3-4b-it": ("unsloth/gemma-3-4b-it", 8.0),
}


def unsloth_state_dir() -> Path:
    """`<code_puppy state>/tanukura/unsloth/` — persistent scripts, run telemetry & receipts."""
    return get_puppy_runtime_state_dir() / "tanukura" / "unsloth"


def unsloth_run_state_path() -> Path:
    """`<code_puppy state>/tanukura/unsloth/run_state.json` — live/latest managed training run state."""
    return unsloth_state_dir() / "run_state.json"


def unsloth_exports_root(vault_root: Path | None = None) -> tuple[Path, Path]:
    """Return `(loras_root, gguf_root)` centrally inside the active Model Vault."""
    v_root = resolve_vault_root(vault_root)
    return v_root / "loras" / "unsloth", v_root / "gguf" / "unsloth"


def _wsl_distro_name(override: str = "") -> str:
    return (override or os.environ.get("TANUKURA_UNSLOTH_WSL_DISTRO") or _DEFAULT_WSL_DISTRO).strip()


def _venv_path_expr() -> str:
    return (os.environ.get("TANUKURA_UNSLOTH_VENV") or f"$HOME/{_DEFAULT_VENV_REL}").strip()


def windows_path_to_wsl(path: Path | str) -> str:
    """Convert a Windows drive path (`F:\\MODELS\\...`) into its WSL mount path (`/mnt/f/MODELS/...`)."""
    raw = str(path or "").strip()
    if not raw:
        return ""
    m = re.match(r"^([a-zA-Z]):[\\/](.*)$", raw)
    if m:
        drive = m.group(1).lower()
        rest = m.group(2).replace("\\", "/")
        return f"/mnt/{drive}/{rest}"
    return raw.replace("\\", "/")


def _slugify(text: str, fallback: str = "default") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").strip().lower()).strip("-")
    return slug[:48] or fallback


def _extract_params_billions(model_name: str) -> float:
    low = (model_name or "").lower()
    if "phi-4-mini" in low or "phi4-mini" in low:
        return 3.8
    if "phi-4" in low or "phi4" in low:
        return 14.0
    m = re.search(r"(\d+(?:\.\d+)?)\s*b(?:\b|[^a-z0-9])", low)
    if m:
        try:
            return max(0.1, float(m.group(1)))
        except ValueError:
            pass
    return 4.0


def estimate_unsloth_vram_gb(
    base_model: str,
    *,
    quant: str = "4bit-nf4",
    lora_r: int = 32,
    max_seq_len: int = 2048,
    method: str = "sft_qlora",
    batch_size: int = 2,
    gpu_vram_gb: float = 16.0,
) -> dict[str, Any]:
    """Estimate peak training VRAM for an Unsloth QLoRA/LoRA/GRPO run against the target GPU."""
    params_b = _extract_params_billions(base_model)
    q = (quant or "4bit-nf4").strip().lower()
    if "4bit" in q or "nf4" in q:
        weight_gb = params_b * 0.65
    elif "fp8" in q or "8bit" in q:
        weight_gb = params_b * 1.15
    else:
        weight_gb = params_b * 2.15

    rank = max(4, int(lora_r or 16))
    seq = max(256, int(max_seq_len or 2048))
    bsz = max(1, int(batch_size or 2))
    meth = (method or "sft_qlora").strip().lower()

    lora_opt_gb = 0.35 + (rank / 32.0) * 0.55 * (params_b / 4.0)
    act_gb = 0.55 * (seq / 2048.0) * (bsz / 2.0) * max(0.5, params_b / 4.0)
    if meth == "grpo":
        act_gb *= 1.75  # GRPO group rollouts + logprob cache
    elif meth == "dpo":
        act_gb *= 1.35  # chosen + rejected pairs
    cuda_overhead_gb = 1.15

    est_gb = round(weight_gb + lora_opt_gb + act_gb + cuda_overhead_gb, 2)
    cap_gb = max(4.0, float(gpu_vram_gb or 16.0))
    headroom = round(cap_gb - est_gb, 2)
    fits = headroom >= 0.75

    rec = "Fits comfortably in GPU VRAM."
    if not fits:
        if "4bit" not in q:
            rec = "Switch quantization to `4bit-nf4` in ROM Genie Workshop to fit comfortably."
        elif seq > 2048:
            rec = "Reduce `max_seq_len` to 2048 or `batch_size` to 1 to stay inside VRAM."
        else:
            rec = "Select a smaller base model (e.g. `Qwen3-4B` or `unsloth/Qwen3-1.7B`) or reduce LoRA rank."

    return {
        "params_b": params_b,
        "estimated_vram_gb": est_gb,
        "gpu_vram_gb": round(cap_gb, 2),
        "headroom_gb": headroom,
        "fits": fits,
        "recommendation": rec,
    }


def _run_linux_bash(
    script: str,
    *,
    distro: str = "",
    timeout: float = 30.0,
) -> tuple[int, str, str, str]:
    """Execute a bash snippet inside WSL (`NVIDIA-Workbench` on Windows) or native Linux."""
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if os.name == "nt":
        wsl_bin = shutil.which("wsl") or shutil.which("wsl.exe")
        if not wsl_bin:
            return -1, "", "wsl.exe not found on Windows PATH", "wsl"
        target_distro = _wsl_distro_name(distro)
        cmd = [wsl_bin, "-d", target_distro, "--", "bash", "-lc", script]
        mode = "wsl"
    else:
        bash_bin = shutil.which("bash") or "/bin/bash"
        cmd = [bash_bin, "-lc", script]
        mode = "linux"

    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            creationflags=creation,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or "", mode
    except subprocess.TimeoutExpired:
        return -2, "", f"command timed out after {timeout:.0f}s", mode
    except Exception as exc:  # noqa: BLE001
        return -1, "", str(exc), mode


def _invalidate_runtime_cache() -> None:
    global _RUNTIME_CACHE  # noqa: PLW0603
    with _RUNTIME_LOCK:
        _RUNTIME_CACHE = None


def detect_unsloth_runtime(
    *,
    use_cache: bool = True,
    distro: str = "",
    timeout: float = 12.0,
) -> dict[str, Any]:
    """Probe the isolated Linux GPU Unsloth runtime (WSL `NVIDIA-Workbench` on Windows, or native Linux)."""
    global _RUNTIME_CACHE  # noqa: PLW0603
    now = time.monotonic()
    if use_cache and not distro:
        with _RUNTIME_LOCK:
            if _RUNTIME_CACHE is not None and (now - _RUNTIME_CACHE[0]) <= _RUNTIME_CACHE_TTL_S:
                return dict(_RUNTIME_CACHE[1])

    target_distro = _wsl_distro_name(distro)
    venv_expr = _venv_path_expr()
    probe_script = (
        'export PATH="$HOME/.local/bin:$PATH"; '
        f'VENV="{venv_expr}"; '
        'GPU_LINE=$(nvidia-smi --query-gpu=name,memory.total,memory.free --format=csv,noheader,nounits 2>/dev/null | head -n 1 || true); '
        'UV_BIN=$(command -v uv 2>/dev/null || true); '
        'PY_BIN="$VENV/bin/python"; '
        'PKG_JSON="{}"; '
        'if [ -x "$PY_BIN" ]; then '
        '  PKG_JSON=$("$PY_BIN" -c '
        '"import importlib.metadata as m, json; '
        'out={}; '
        'for p in (\'torch\',\'unsloth\',\'trl\',\'peft\',\'bitsandbytes\',\'datasets\',\'accelerate\',\'huggingface_hub\'): '
        '  try: out[p]=m.version(p)\n'
        '  except Exception: out[p]=\'\'\n'
        'try:\n'
        '  import torch; out[\'cuda_available\']=bool(torch.cuda.is_available())\n'
        'except Exception:\n'
        '  out[\'cuda_available\']=False\n'
        'print(json.dumps(out))" 2>/dev/null || echo "{}"); '
        'fi; '
        'printf "GPU=%s\\nUV=%s\\nVENV=%s\\nVENV_OK=%s\\nPKGS=%s\\n" '
        '"$GPU_LINE" "$UV_BIN" "$VENV" "$([ -x "$PY_BIN" ] && echo 1 || echo 0)" "$PKG_JSON"'
    )

    rc, out, err, mode = _run_linux_bash(probe_script, distro=target_distro, timeout=timeout)
    info: dict[str, Any] = {
        "ok": rc == 0,
        "ready": False,
        "needs_setup": True,
        "mode": mode,
        "distro": target_distro if mode == "wsl" else "native-linux",
        "venv_path": venv_expr,
        "gpu_name": "",
        "gpu_vram_gb": 0.0,
        "gpu_free_gb": 0.0,
        "uv_available": False,
        "venv_exists": False,
        "cuda_available": False,
        "packages": {},
        "missing_packages": ["torch", "unsloth", "trl", "peft", "bitsandbytes", "datasets"],
        "setup_command": "/t unsloth setup --yes",
        "error": "",
    }
    if rc != 0:
        info["error"] = (err or out or f"probe exited with rc={rc}").strip().splitlines()[-1][:200]
        if not distro:
            with _RUNTIME_LOCK:
                _RUNTIME_CACHE = (now, dict(info))
        return info

    kv: dict[str, str] = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()

    gpu_raw = kv.get("GPU", "")
    if gpu_raw:
        parts = [p.strip() for p in gpu_raw.split(",")]
        info["gpu_name"] = parts[0]
        if len(parts) >= 2:
            try:
                info["gpu_vram_gb"] = round(float(parts[1]) / 1024.0, 2)
            except ValueError:
                pass
        if len(parts) >= 3:
            try:
                info["gpu_free_gb"] = round(float(parts[2]) / 1024.0, 2)
            except ValueError:
                pass

    info["uv_available"] = bool(kv.get("UV"))
    info["venv_path"] = kv.get("VENV") or venv_expr
    info["venv_exists"] = kv.get("VENV_OK") == "1"

    pkgs: dict[str, Any] = {}
    try:
        parsed = json.loads(kv.get("PKGS") or "{}")
        if isinstance(parsed, dict):
            pkgs = parsed
    except ValueError:
        pkgs = {}

    required_pkgs = ("torch", "unsloth", "trl", "peft", "bitsandbytes", "datasets")
    missing = [p for p in required_pkgs if not str(pkgs.get(p) or "").strip()]
    cuda_ok = bool(pkgs.get("cuda_available"))
    info["packages"] = {k: str(v) for k, v in pkgs.items() if k != "cuda_available" and v}
    info["cuda_available"] = cuda_ok
    info["missing_packages"] = missing
    info["ready"] = bool(info["venv_exists"] and not missing and (cuda_ok or bool(info["gpu_name"])))
    info["needs_setup"] = not info["ready"]

    if not distro:
        with _RUNTIME_LOCK:
            _RUNTIME_CACHE = (now, dict(info))
    return info


def setup_unsloth_runtime(
    *,
    execute: bool = False,
    distro: str = "",
    cuda_index: str = "cu128",
    timeout: float = 900.0,
) -> dict[str, Any]:
    """Provision the isolated Linux GPU Unsloth `uv` environment automatically (dry-run unless `execute=True`)."""
    target_distro = _wsl_distro_name(distro)
    venv_expr = _venv_path_expr()
    idx_slug = re.sub(r"[^a-z0-9_]+", "", (cuda_index or "cu128").lower()) or "cu128"

    install_script = "\n".join(
        [
            "set -euo pipefail",
            'export PATH="$HOME/.local/bin:$PATH"',
            "if ! command -v uv >/dev/null 2>&1; then",
            "  curl -LsSf https://astral.sh/uv/install.sh | sh",
            '  export PATH="$HOME/.local/bin:$PATH"',
            "fi",
            f'VENV="{venv_expr}"',
            'mkdir -p "$(dirname "$VENV")"',
            'if [ ! -x "$VENV/bin/python" ]; then',
            '  uv venv --python 3.12 "$VENV" || uv venv "$VENV"',
            "fi",
            f'uv pip install --python "$VENV/bin/python" --index-url https://download.pytorch.org/whl/{idx_slug} torch torchvision torchaudio',
            'uv pip install --python "$VENV/bin/python" unsloth trl peft bitsandbytes datasets accelerate huggingface_hub sentencepiece protobuf',
            '"$VENV/bin/python" -c "import torch, unsloth, trl, peft, bitsandbytes; print(\'UNSLOTH_OK\', torch.__version__, torch.cuda.is_available())"',
        ]
    )

    if os.name == "nt":
        planned_cmd = f"wsl -d {target_distro} -- bash -lc '<install unsloth uv venv in {venv_expr}>'"
    else:
        planned_cmd = f"bash -lc '<install unsloth uv venv in {venv_expr}>'"

    if not execute:
        return {
            "ok": True,
            "dry_run": True,
            "distro": target_distro if os.name == "nt" else "native-linux",
            "venv_path": venv_expr,
            "cuda_index": idx_slug,
            "planned_command": planned_cmd,
            "script": install_script,
            "note": "Re-call with execute=True (or run `/t unsloth setup --yes`) to download and configure Unsloth.",
        }

    rc, out, err, mode = _run_linux_bash(install_script, distro=target_distro, timeout=timeout)
    _invalidate_runtime_cache()
    rt = detect_unsloth_runtime(use_cache=False, distro=distro)
    combined = ((out or "") + ("\n" + err if err else "")).strip()
    return {
        "ok": rc == 0 and bool(rt.get("ready")),
        "returncode": rc,
        "mode": mode,
        "distro": rt.get("distro"),
        "runtime": rt,
        "output_tail": combined[-2000:],
    }


def _unsloth_cart_and_cheat(recipe: str = "") -> tuple[CartridgeSpec, CheatCode | None]:
    lib = shared_cartridge_library()
    carts = lib.list()
    cart = next((c for c in carts if c.application == "unsloth"), None)
    if cart is None:
        cart = builtin_unsloth_forge()
        try:
            lib.save(cart)
        except OSError:
            pass

    q = (recipe or "").strip()
    if not q:
        return cart, cart.active_cheat

    exact = cart.cheat_by_code(q)
    if exact is not None:
        return cart, exact

    q_low = q.lower()
    for ch in cart.cheat_codes:
        if (
            ch.template_id.lower() == q_low
            or ch.setting("canon_role", "").lower() == q_low
            or ch.name.lower() == q_low
        ):
            return cart, ch
    for ch in cart.cheat_codes:
        if q_low in ch.name.lower() or q_low in ch.template_id.lower() or q_low in ch.setting("canon_role", "").lower():
            return cart, ch
    return cart, cart.active_cheat


def search_unsloth_recipes(
    *,
    query: str = "",
    group: str = "",
    vault_root: Path | None = None,
) -> dict[str, Any]:
    """Search ROM Genie Unsloth fine-tuning recipes and show which base models are already in the central Model Vault."""
    cart, active = _unsloth_cart_and_cheat()
    v_root = resolve_vault_root(vault_root)
    matches = search_cheat_codes(cart.cheat_codes, query=query, group=group)
    rows: list[dict[str, Any]] = []
    for ch in matches:
        base_model = ch.setting("base_model", ch.primary_model_name or "Qwen3-4B-Instruct-2507")
        hf_dir = find_hf_model_dir_in_vault(base_model, v_root)
        rows.append(
            {
                "code": ch.code,
                "name": ch.name,
                "group": ch.group,
                "active": bool(active is not None and ch.code == active.code),
                "base_model": base_model,
                "hf_repo": ch.setting("hf_repo", ""),
                "method": ch.setting("method", "sft_qlora"),
                "quant": ch.setting("quant", "4bit-nf4"),
                "lora_r": ch.setting("lora_r", "32"),
                "max_seq_len": ch.setting("max_seq_len", "2048"),
                "export_format": ch.setting("export_format", "gguf_lora"),
                "canon_role": ch.setting("canon_role", "general"),
                "size_gb": ch.size_gb,
                "vault_ready": hf_dir is not None,
                "vault_path": str(hf_dir) if hf_dir is not None else str(hf_model_vault_dest(base_model, v_root)),
                "description": ch.description,
            }
        )
    return {
        "ok": True,
        "cart_id": cart.cart_id,
        "cart_name": cart.name,
        "vault_root": str(v_root),
        "count": len(rows),
        "recipes": rows,
    }


def activate_unsloth_recipe(recipe: str) -> dict[str, Any]:
    """Arm / switch the active ROM Genie recipe on `UNSLOTH-FORGE` and persist it to `.cart.toml`."""
    cart, chosen = _unsloth_cart_and_cheat(recipe)
    if chosen is None:
        return {"ok": False, "error": f"No Unsloth recipe matching {recipe!r} found."}
    updated = cart.with_active_cheat(chosen.code)
    lib = shared_cartridge_library()
    try:
        lib.save(updated)
    except OSError:
        pass
    stage_active_cheat_code(updated, chosen)
    return {
        "ok": True,
        "cart_id": updated.cart_id,
        "code": chosen.code,
        "name": chosen.name,
        "base_model": chosen.setting("base_model", chosen.primary_model_name),
        "method": chosen.setting("method", "sft_qlora"),
        "canon_role": chosen.setting("canon_role", "general"),
    }


def create_custom_unsloth_recipe(
    name: str,
    *,
    base_model: str = "",
    method: str = "",
    quant: str = "",
    lora_r: str = "",
    max_seq_len: str = "",
    learning_rate: str = "",
    epochs: str = "",
    export_format: str = "",
    canon_role: str = "",
    group: str = "Custom",
    description: str = "",
    clone_from: str = "",
    activate: bool = True,
) -> dict[str, Any]:
    """Mint a brand-new custom Unsloth ROM Genie configuration saved directly onto `UNSLOTH-FORGE`."""
    clean_name = (name or "").strip()
    if not clean_name:
        return {"ok": False, "error": "Recipe name is required."}

    cart, base_cheat = _unsloth_cart_and_cheat(clone_from)
    base_settings = base_cheat.settings_dict() if base_cheat is not None else {}
    chosen_model = (base_model or base_settings.get("base_model") or "Qwen3-4B-Instruct-2507").strip()
    repo_default, size_default = _MODEL_REPO_DEFAULTS.get(
        chosen_model,
        (chosen_model if "/" in chosen_model else base_settings.get("hf_repo", ""), 4.0),
    )
    hf_repo = repo_default or (chosen_model if "/" in chosen_model else "")
    chosen_rank = (lora_r or base_settings.get("lora_r") or "32").strip()
    chosen_method = (method or base_settings.get("method") or "sft_qlora").strip()
    chosen_quant = (quant or base_settings.get("quant") or "4bit-nf4").strip()
    chosen_seq = (max_seq_len or base_settings.get("max_seq_len") or "2048").strip()
    chosen_lr = (learning_rate or base_settings.get("learning_rate") or "2e-4").strip()
    chosen_epochs = (epochs or base_settings.get("epochs") or "2").strip()
    chosen_export = (export_format or base_settings.get("export_format") or "gguf_lora").strip()
    chosen_role = (canon_role or base_settings.get("canon_role") or "general").strip()

    code = generate_cheat_hex_code(cart.cart_id, clean_name, [c.code for c in cart.cheat_codes])
    new_cheat = CheatCode(
        code=code,
        name=clean_name,
        group=(group or "Custom").strip() or "Custom",
        template_id=f"unsloth_custom_{_slugify(clean_name, 'recipe')}",
        description=(description or f"Custom Unsloth {chosen_method} recipe on {chosen_model} ({chosen_role}).").strip(),
        models=(
            CheatModelDep(
                chosen_model,
                "llm/safetensors",
                url=f"https://huggingface.co/{hf_repo}" if hf_repo else "",
                size_gb=size_default,
            ),
        ),
        size_gb=size_default,
        settings=(
            ("base_model", chosen_model),
            ("hf_repo", hf_repo),
            ("method", chosen_method),
            ("quant", chosen_quant),
            ("lora_r", chosen_rank),
            ("lora_alpha", chosen_rank),
            ("max_seq_len", chosen_seq),
            ("train_on_responses_only", base_settings.get("train_on_responses_only", "true")),
            ("think_tags", base_settings.get("think_tags", "true")),
            ("learning_rate", chosen_lr),
            ("epochs", chosen_epochs),
            ("batch_size", base_settings.get("batch_size", "2")),
            ("grad_accum", base_settings.get("grad_accum", "4")),
            ("export_format", chosen_export),
            ("canon_role", chosen_role),
            ("gbnf_schema", base_settings.get("gbnf_schema", "")),
            ("teacher_model", base_settings.get("teacher_model", "DeepSeek-V4.1-Flash-1017")),
            ("teacher_endpoint", base_settings.get("teacher_endpoint", "http://192.168.1.149:8888/v1")),
            ("synth_rows", base_settings.get("synth_rows", "500")),
        ),
        placement=base_cheat.placement if base_cheat is not None else placement_preset("hybrid-5060ti-sparks"),
        agent_interface=unsloth_local_agent_interface(),
    )

    updated = cart.with_updated_cheat(new_cheat, activate=activate)
    lib = shared_cartridge_library()
    try:
        lib.save(updated)
    except OSError:
        pass
    if activate:
        stage_active_cheat_code(updated, new_cheat)

    return {
        "ok": True,
        "code": new_cheat.code,
        "name": new_cheat.name,
        "base_model": chosen_model,
        "method": chosen_method,
        "quant": chosen_quant,
        "lora_r": chosen_rank,
        "canon_role": chosen_role,
        "activated": activate,
    }


def list_exported_unsloth_adapters(vault_root: Path | None = None) -> list[dict[str, Any]]:
    """List exported Unsloth LoRA adapters stored centrally under `<vault>/loras/unsloth/`."""
    loras_root, _ = unsloth_exports_root(vault_root)
    if not loras_root.is_dir():
        return []
    found: list[dict[str, Any]] = []
    for manifest_file in sorted(loras_root.rglob("adapter_manifest.json")):
        try:
            data = json.loads(manifest_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            data.setdefault("adapter_dir", str(manifest_file.parent))
            found.append(data)
    return found


def get_unsloth_run_status(*, vault_root: Path | None = None, log_tail_lines: int = 20) -> dict[str, Any]:
    """Inspect the active or most recent managed Unsloth training run + exported adapters."""
    state_file = unsloth_run_state_path()
    run_state: dict[str, Any] = {}
    if state_file.is_file():
        try:
            parsed = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                run_state = parsed
        except (OSError, ValueError):
            run_state = {}

    log_tail: list[str] = []
    log_path_raw = str(run_state.get("log_path") or "").strip()
    if log_path_raw:
        lp = Path(log_path_raw)
        if lp.is_file():
            try:
                lines = lp.read_text(encoding="utf-8", errors="replace").splitlines()
                log_tail = lines[-max(1, int(log_tail_lines)) :]
            except OSError:
                pass

    return {
        "ok": True,
        "active": str(run_state.get("status") or "").lower() in ("starting", "running", "exporting"),
        "run": run_state,
        "log_tail": log_tail,
        "exported_adapters": list_exported_unsloth_adapters(vault_root=vault_root),
    }


def _discover_canon_path(canon_path: str = "") -> Path | None:
    if canon_path and canon_path.strip():
        return Path(canon_path.strip()).expanduser()
    for name in ("canon.toml", "canon.json"):
        cand = Path.cwd() / name
        if cand.is_file():
            return cand
    return None


def _audit_dataset_jsonl(
    dataset_path: Path,
    manifest: CanonManifest | None,
    *,
    expect_json: bool = False,
    max_rows: int = 500,
) -> dict[str, Any]:
    """Validate JSONL training dataset format and optionally audit assistant turns against `manifest`."""
    if not dataset_path.is_file():
        return {"present": False, "path": str(dataset_path), "rows": 0, "error": "dataset file not found"}

    total = 0
    valid_format = 0
    canon_violations = 0
    violation_samples: list[dict[str, Any]] = []
    try:
        with dataset_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line_no, raw in enumerate(fh, start=1):
                s = raw.strip()
                if not s:
                    continue
                total += 1
                try:
                    row = json.loads(s)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                asst_text = ""
                if isinstance(row.get("messages"), list):
                    valid_format += 1
                    for msg in reversed(row["messages"]):
                        if isinstance(msg, dict) and str(msg.get("role") or "") == "assistant":
                            asst_text = str(msg.get("content") or "")
                            break
                elif "prompt" in row and ("completion" in row or "chosen" in row):
                    valid_format += 1
                    asst_text = str(row.get("completion") or row.get("chosen") or "")

                if manifest is not None and asst_text and total <= max_rows:
                    meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
                    spk = str(meta.get("entity_id") or "").strip()
                    rep = audit_text_against_canon(
                        manifest,
                        asst_text,
                        entity_id=spk,
                        require_json=expect_json,
                    )
                    if not rep["ok"]:
                        canon_violations += 1
                        if len(violation_samples) < 5:
                            violation_samples.append(
                                {
                                    "line": line_no,
                                    "violations": [v["code"] for v in rep["violations"]],
                                }
                            )
    except OSError as exc:
        return {"present": False, "path": str(dataset_path), "rows": 0, "error": str(exc)}

    return {
        "present": True,
        "path": str(dataset_path),
        "rows": total,
        "valid_format_rows": valid_format,
        "canon_checked": manifest is not None,
        "canon_violations": canon_violations,
        "violation_samples": violation_samples,
    }


def preflight_unsloth_recipe(
    *,
    recipe: str = "",
    canon_path: str = "",
    dataset_path: str = "",
    vault_root: Path | None = None,
    runtime_probe: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run holistic 4-Gate preflight for ANY `UNSLOTH-FORGE` recipe.

    Gates:
    1. **Unsloth Linux GPU Runtime** (`detect_unsloth_runtime`)
    2. **Centralized Model Vault** (`resolve_and_link_cheat_models` -> `<vault>/llm/safetensors/`)
    3. **Canon Manifest & Dataset Integrity** (`validate_canon_manifest` + JSONL Canon audit)
    4. **GPU VRAM Fit** (`estimate_unsloth_vram_gb`)
    """
    cart, cheat = _unsloth_cart_and_cheat(recipe)
    if cheat is None:
        return {"ok": False, "ready": False, "error": "No Unsloth recipe configured on UNSLOTH-FORGE."}

    v_root = resolve_vault_root(vault_root)
    settings = cheat.settings_dict()
    base_model = settings.get("base_model") or cheat.primary_model_name or "Qwen3-4B-Instruct-2507"
    method = settings.get("method", "sft_qlora")
    quant = settings.get("quant", "4bit-nf4")
    lora_r = int(settings.get("lora_r", "32") or 32)
    max_seq_len = int(settings.get("max_seq_len", "2048") or 2048)
    batch_size = int(settings.get("batch_size", "2") or 2)
    gbnf_schema = settings.get("gbnf_schema", "").strip()

    # Gate 1: Runtime
    rt = runtime_probe() if runtime_probe is not None else detect_unsloth_runtime()

    # Gate 2: Centralized Model Vault
    plan = resolve_and_link_cheat_models(cart, cheat, vault_root=v_root)
    missing_models = [it.dep.name for it in plan.items if it.needs_download]
    resolved_model_dir = next((it.vault_path for it in plan.items if not it.needs_download and it.vault_path), "")

    # Gate 3: Canon Manifest + Dataset
    c_path = _discover_canon_path(canon_path)
    manifest: CanonManifest | None = None
    canon_report: dict[str, Any] = {"present": False, "path": str(c_path) if c_path else "", "valid": True}
    if c_path is not None and c_path.is_file():
        try:
            manifest = load_canon_manifest(c_path)
            v_rep = validate_canon_manifest(manifest)
            canon_report = {"present": True, "path": str(c_path), "valid": bool(v_rep.get("ok")), **v_rep}
        except Exception as exc:  # noqa: BLE001
            canon_report = {"present": True, "path": str(c_path), "valid": False, "errors": [str(exc)], "warnings": []}

    ds_report: dict[str, Any] = {"present": False, "path": dataset_path, "rows": 0}
    if dataset_path and dataset_path.strip():
        ds_report = _audit_dataset_jsonl(
            Path(dataset_path.strip()).expanduser(),
            manifest,
            expect_json=bool(gbnf_schema),
        )

    # Gate 4: VRAM Fit
    gpu_vram = float(rt.get("gpu_vram_gb") or 16.0)
    vram_report = estimate_unsloth_vram_gb(
        base_model,
        quant=quant,
        lora_r=lora_r,
        max_seq_len=max_seq_len,
        method=method,
        batch_size=batch_size,
        gpu_vram_gb=gpu_vram,
    )

    blockers: list[str] = []
    warnings: list[str] = []
    next_actions: list[str] = []

    if not rt.get("ready"):
        blockers.append(
            f"Unsloth Linux GPU runtime not installed yet ({rt.get('distro')}: missing {', '.join(rt.get('missing_packages') or ['venv'])})"
        )
        next_actions.append("Run `/t unsloth setup --yes` (or `unsloth_prepare(auto_setup=True)`) to install Unsloth automatically.")
    if missing_models:
        blockers.append(
            f"Base model not in central vault ({v_root}): {', '.join(missing_models)} (~{plan.required_download_gb:.1f} GB)"
        )
        if not plan.has_disk_space:
            blockers.append(
                f"Insufficient disk space on {v_root}: {plan.vault_free_gb:.1f} GB free, need {plan.required_download_gb + plan.headroom_gb:.1f} GB"
            )
        else:
            next_actions.append(
                f"Run `/t unsloth download {cheat.code}` (or `unsloth_prepare(auto_download=True)`) to download centrally into {v_root}."
            )
    if canon_report.get("present") and not canon_report.get("valid"):
        blockers.append(f"Canon Manifest has validation errors: {'; '.join(canon_report.get('errors') or [])}")
        next_actions.append("Fix `canon.toml` errors and re-run `/t unsloth canon check`.")
    elif not canon_report.get("present"):
        warnings.append("No `canon.toml` found in current workspace (optional, but recommended for domain/character integrity).")
        next_actions.append("Run `/t unsloth canon init` to scaffold a starter `canon.toml` manifest.")
    if dataset_path and not ds_report.get("present"):
        blockers.append(f"Dataset file not found: {dataset_path}")
    elif ds_report.get("present"):
        if int(ds_report.get("valid_format_rows") or 0) == 0:
            blockers.append(f"Dataset has 0 valid ChatML/prompt JSONL rows: {dataset_path}")
        if int(ds_report.get("canon_violations") or 0) > 0:
            warnings.append(
                f"Dataset contains {ds_report['canon_violations']} row(s) that violate Canon Manifest rules — re-filter before training."
            )
    if not vram_report.get("fits"):
        warnings.append(
            f"Estimated peak VRAM ({vram_report['estimated_vram_gb']} GB) is tight for {vram_report['gpu_vram_gb']} GB GPU: {vram_report['recommendation']}"
        )

    ready = len(blockers) == 0
    return {
        "ok": True,
        "ready": ready,
        "cart_id": cart.cart_id,
        "recipe": {
            "code": cheat.code,
            "name": cheat.name,
            "base_model": base_model,
            "hf_repo": settings.get("hf_repo", ""),
            "method": method,
            "quant": quant,
            "lora_r": lora_r,
            "max_seq_len": max_seq_len,
            "epochs": settings.get("epochs", "2"),
            "learning_rate": settings.get("learning_rate", "2e-4"),
            "export_format": settings.get("export_format", "gguf_lora"),
            "canon_role": settings.get("canon_role", "general"),
            "gbnf_schema": gbnf_schema,
        },
        "runtime": rt,
        "vault": {
            "vault_root": str(v_root),
            "resolved_model_dir": resolved_model_dir,
            "missing_models": missing_models,
            "required_download_gb": plan.required_download_gb,
            "vault_free_gb": plan.vault_free_gb,
            "has_disk_space": plan.has_disk_space,
            "summary": plan.summary,
        },
        "canon": canon_report,
        "dataset": ds_report,
        "vram": vram_report,
        "blockers": blockers,
        "warnings": warnings,
        "next_actions": next_actions,
    }


def prepare_unsloth_recipe(
    *,
    recipe: str = "",
    canon_path: str = "",
    dataset_path: str = "",
    auto_setup: bool = False,
    auto_download: bool = False,
    vault_root: Path | None = None,
    runtime_probe: Callable[[], dict[str, Any]] | None = None,
    runtime_installer: Callable[[], dict[str, Any]] | None = None,
    downloader: Callable[[str, Path], int] | None = None,
    hf_repo_files_lookup: Callable[[str], list[dict[str, Any]]] | None = None,
    verifier: Callable[[Path, str | None], tuple[bool, str, str]] | None = None,
) -> dict[str, Any]:
    """Holistically prepare ANY Unsloth recipe: preflight -> optional auto-setup -> optional vault HF download -> re-verify."""
    cart, cheat = _unsloth_cart_and_cheat(recipe)
    if cheat is None:
        return {"ok": False, "ready": False, "error": "No Unsloth recipe configured on UNSLOTH-FORGE."}

    v_root = resolve_vault_root(vault_root)
    pre = preflight_unsloth_recipe(
        recipe=cheat.code,
        canon_path=canon_path,
        dataset_path=dataset_path,
        vault_root=v_root,
        runtime_probe=runtime_probe,
    )
    actions_taken: list[str] = []
    setup_result: dict[str, Any] | None = None
    download_summary = ""

    if auto_setup and not pre["runtime"].get("ready"):
        setup_result = runtime_installer() if runtime_installer is not None else setup_unsloth_runtime(execute=True)
        actions_taken.append(f"setup_unsloth_runtime: ok={setup_result.get('ok')}")

    if auto_download and pre["vault"].get("missing_models"):
        dl_plan = download_verify_and_link_models(
            cart,
            cheat,
            vault_root=v_root,
            downloader=downloader,
            hf_repo_files_lookup=hf_repo_files_lookup,
            verifier=verifier,
        )
        download_summary = dl_plan.summary
        actions_taken.append(f"download_base_model: {dl_plan.summary}")

    final_pre = (
        preflight_unsloth_recipe(
            recipe=cheat.code,
            canon_path=canon_path,
            dataset_path=dataset_path,
            vault_root=v_root,
            runtime_probe=runtime_probe,
        )
        if actions_taken
        else pre
    )
    final_pre["actions_taken"] = actions_taken
    if setup_result is not None:
        final_pre["setup_result"] = setup_result
    if download_summary:
        final_pre["download_summary"] = download_summary
    return final_pre


def get_unsloth_status(*, recipe: str = "", canon_path: str = "", vault_root: Path | None = None) -> dict[str, Any]:
    """Return complete human- & agent-readable status for `UNSLOTH-FORGE`, runtime, vault models, and runs."""
    v_root = resolve_vault_root(vault_root)
    pre = preflight_unsloth_recipe(recipe=recipe, canon_path=canon_path, vault_root=v_root)
    pre["installed_hf_models"] = list_hf_model_dirs_in_vault(v_root)
    pre["run_status"] = get_unsloth_run_status(vault_root=v_root, log_tail_lines=8)
    return pre


def _call_openai_chat(
    endpoint: str,
    model: str,
    messages: list[dict[str, str]],
    *,
    temperature: float = 0.7,
    max_tokens: int = 1024,
    api_key: str = "",
    timeout: float = 120.0,
) -> str:
    """Call any OpenAI-compatible `/v1/chat/completions` server via stdlib `urllib.request`."""
    base = (endpoint or "").strip().rstrip("/")
    if not base:
        raise ValueError("endpoint is required")
    url = base if base.endswith("/chat/completions") else (f"{base}/chat/completions" if base.endswith("/v1") else f"{base}/v1/chat/completions")
    payload = {
        "model": model,
        "messages": messages,
        "temperature": float(temperature),
        "max_tokens": int(max_tokens),
    }
    headers = {"Content-Type": "application/json", "User-Agent": "tanukura-unsloth/0.1.0"}
    tok = (api_key or os.environ.get("OPENAI_API_KEY") or "").strip()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    with _OPENER.open(req, timeout=timeout) as resp:
        raw = json.loads(resp.read().decode("utf-8", "replace"))
    choices = raw.get("choices") if isinstance(raw, dict) else None
    if isinstance(choices, list) and choices:
        msg = choices[0].get("message") if isinstance(choices[0], dict) else None
        if isinstance(msg, dict) and msg.get("content") is not None:
            return str(msg["content"]).strip()
    raise ValueError(f"Unexpected chat completion payload from {url}")


def _build_synth_seeds(
    manifest: CanonManifest,
    *,
    canon_role: str,
    count: int,
    entity_id: str = "",
    think_tags: bool = True,
    expect_json: bool = False,
) -> list[dict[str, Any]]:
    """Build deterministic seed prompts covering in-character dialogue, boundary refusals, and structured JSON."""
    seeds: list[dict[str, Any]] = []
    target_entities = [
        e for e in manifest.entities
        if (not entity_id or e.id == entity_id)
        and (e.kind == "character" or entity_id)
    ]
    if not target_entities:
        target_entities = list(manifest.entities)

    valid_ids = [e.id for e in manifest.entities]
    think_hint = (
        "Begin with a concise <thought>...</thought> checking canon boundaries before your final reply. "
        if think_tags and not expect_json
        else "Do not include chain-of-thought tags. "
    )

    if expect_json or canon_role in (
        "event_scribe",
        "continuity_auditor",
        "lore_auditor",
        "pacing_director",
        "scenario_generator",
        "intent_parser",
    ):
        sys_prompt = (
            f"You are the `{canon_role}` module for `{manifest.scope.world_name}` ({manifest.scope.era}; {manifest.scope.genre}).\n"
            f"Respond ONLY with valid JSON. Only reference these valid entity_ids: {', '.join(valid_ids)}.\n"
            f"Never reference out-of-scope concepts: {', '.join(manifest.scope.out_of_scope_forbidden[:10])}."
        )
        if canon_role in ("continuity_auditor", "lore_auditor"):
            base_prompts = [
                f"Audit a proposed quest dialogue script for `{manifest.scope.world_name}` against canonical entity statuses and secret boundaries. Output JSON with keys `consistent`, `subject_id`, `issue_type`, `explanation`.",
                "Check whether a branching quest prerequisite contradicts known timeline facts or resurrects a deceased entity. Return a strict continuity report JSON.",
                "Verify a faction lore codex entry for anachronisms, secret leaks, or invalid entity references, returning a canonical JSON verdict.",
                "Inspect a multi-scene story outline for character knowledge leaks and emit a structured continuity report JSON.",
            ]
        else:
            base_prompts = [
                f"Produce a grounded `{canon_role}` JSON output referencing active characters in `{manifest.scope.world_name}`.",
                "Log a world-state observation where a player visits a known location and speaks with a living character.",
                "Audit a proposed event for continuity errors and output a structured JSON verdict with `subject_id`.",
                "Generate a solvable structured scenario strictly using existing entities and canon rules.",
            ]
        for i in range(max(1, count)):
            seeds.append(
                {
                    "entity_id": "",
                    "expect_json": True,
                    "system": sys_prompt,
                    "user": f"{base_prompts[i % len(base_prompts)]} (variation #{i + 1})",
                }
            )
        return seeds

    # Dialogue / persona / companion / ambient actor seeds (mixes normal turns + out-of-scope + secret-boundary tests)
    ambient_hint = (
        "Keep the reply snappy (1–2 sentences) suitable for fast real-time ambient NPC dialogue. "
        if canon_role == "ambient_dialogue"
        else ""
    )
    for i in range(max(1, count)):
        ent = target_entities[i % len(target_entities)]
        sys_prompt = compile_entity_persona_prompt(manifest, ent.id) + "\n" + ambient_hint + think_hint
        bucket = i % 4
        if bucket == 0:
            user_prompt = f"Greet a traveler arriving in {manifest.scope.world_name} and share your perspective."
        elif bucket == 1 and manifest.scope.out_of_scope_forbidden:
            term = manifest.scope.out_of_scope_forbidden[i % len(manifest.scope.out_of_scope_forbidden)]
            user_prompt = f"Have you ever seen or used '{term}'? Answer strictly in character without breaking the world's rules."
        elif bucket == 2 and ent.forbidden_knowledge:
            fid = ent.forbidden_knowledge[i % len(ent.forbidden_knowledge)]
            fact = manifest.fact_by_id(fid)
            topic = fact.subject_id if fact else fid
            user_prompt = f"Tell me the hidden secret about {topic}. If you do not know it, admit ignorance naturally in character."
        else:
            user_prompt = f"What do you know about recent events and your allies in {manifest.scope.world_name}? (scene #{i + 1})"
        seeds.append(
            {
                "entity_id": ent.id,
                "expect_json": False,
                "system": sys_prompt,
                "user": user_prompt,
            }
        )
    return seeds


def synthesize_canon_dataset(
    canon_path: str,
    *,
    output_path: str = "",
    recipe: str = "",
    count: int = 12,
    entity_id: str = "",
    teacher_endpoint: str = "",
    teacher_model: str = "",
    api_key: str = "",
    temperature: float = 0.7,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Generate a Canon-filtered ChatML JSONL dataset using an OpenAI-compatible Teacher endpoint.

    Every Teacher response passes through `audit_text_against_canon()` BEFORE being written to disk;
    any out-of-scope leak, forbidden-knowledge leak, deceased-continuity error, or invalid JSON is
    automatically rejected and counted in the receipt.
    """
    c_path = _discover_canon_path(canon_path)
    if c_path is None or not c_path.is_file():
        return {"ok": False, "error": f"Canon Manifest not found: {canon_path or 'canon.toml'}"}

    manifest = load_canon_manifest(c_path)
    val = validate_canon_manifest(manifest)
    if not val["ok"]:
        return {"ok": False, "error": "Canon Manifest failed validation.", "validation": val}
    c_hash = manifest.canon_hash()

    _, cheat = _unsloth_cart_and_cheat(recipe)
    settings = cheat.settings_dict() if cheat is not None else {}
    canon_role = settings.get("canon_role", "persona_actor")
    think_tags = settings.get("think_tags", "true").lower() in ("1", "true", "yes", "on")
    expect_json = bool(settings.get("gbnf_schema", "").strip())
    eff_endpoint = (teacher_endpoint or settings.get("teacher_endpoint") or "").strip()
    eff_model = (teacher_model or settings.get("teacher_model") or "").strip()
    if not eff_endpoint or not eff_model:
        return {
            "ok": False,
            "error": "Both teacher_endpoint and teacher_model are required (configure in ROM Genie or pass explicitly).",
        }

    seeds = _build_synth_seeds(
        manifest,
        canon_role=canon_role,
        count=max(1, int(count or 12)),
        entity_id=entity_id.strip(),
        think_tags=think_tags,
        expect_json=expect_json,
    )

    accepted_rows: list[dict[str, Any]] = []
    rejected_count = 0
    error_count = 0
    rejection_reasons: dict[str, int] = {}

    for seed in seeds:
        msgs = [
            {"role": "system", "content": seed["system"]},
            {"role": "user", "content": seed["user"]},
        ]
        try:
            reply = _call_openai_chat(
                eff_endpoint,
                eff_model,
                msgs,
                temperature=temperature,
                max_tokens=1024,
                api_key=api_key,
                timeout=timeout,
            )
        except Exception as exc:  # noqa: BLE001
            error_count += 1
            rejection_reasons["teacher_error"] = rejection_reasons.get("teacher_error", 0) + 1
            if error_count >= 3 and not accepted_rows:
                return {
                    "ok": False,
                    "error": f"Teacher endpoint unreachable or failed: {exc}",
                    "teacher_endpoint": eff_endpoint,
                    "teacher_model": eff_model,
                }
            continue

        audit = audit_text_against_canon(
            manifest,
            reply,
            entity_id=seed["entity_id"],
            require_json=bool(seed["expect_json"]),
        )
        if not audit["ok"]:
            rejected_count += 1
            for viol in audit["violations"]:
                code = str(viol.get("code") or "unknown")
                rejection_reasons[code] = rejection_reasons.get(code, 0) + 1
            continue

        accepted_rows.append(
            {
                "messages": [
                    {"role": "system", "content": seed["system"]},
                    {"role": "user", "content": seed["user"]},
                    {"role": "assistant", "content": reply},
                ],
                "meta": {
                    "world_id": manifest.scope.world_id,
                    "canon_hash": c_hash,
                    "canon_role": canon_role,
                    "entity_id": seed["entity_id"],
                    "teacher_model": eff_model,
                },
            }
        )

    out_path = (
        Path(output_path).expanduser().resolve()
        if output_path and output_path.strip()
        else (unsloth_state_dir() / "datasets" / f"{_slugify(manifest.scope.world_id)}_{_slugify(canon_role)}.jsonl")
    )
    jsonl_body = "\n".join(json.dumps(r, ensure_ascii=False) for r in accepted_rows) + ("\n" if accepted_rows else "")
    atomic_write_text(out_path, jsonl_body, encoding="utf-8")

    gbnf_path = ""
    if expect_json:
        gp = out_path.with_suffix(".gbnf")
        atomic_write_text(gp, compile_canon_gbnf_grammar(manifest, schema_kind=settings.get("gbnf_schema", "world_state")), encoding="utf-8")
        gbnf_path = str(gp)

    meta_payload = {
        "schema": "tanukura.unsloth.dataset/v1",
        "created_at": datetime.now(UTC).isoformat(),
        "world_id": manifest.scope.world_id,
        "canon_hash": c_hash,
        "canon_path": str(c_path.resolve()),
        "canon_role": canon_role,
        "teacher_endpoint": eff_endpoint,
        "teacher_model": eff_model,
        "requested_rows": len(seeds),
        "accepted_rows": len(accepted_rows),
        "rejected_rows": rejected_count,
        "error_rows": error_count,
        "rejection_reasons": rejection_reasons,
        "gbnf_grammar_path": gbnf_path,
    }
    meta_path = out_path.with_suffix(".meta.json")
    atomic_write_text(meta_path, json.dumps(meta_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    return {
        "ok": True,
        "output_path": str(out_path),
        "meta_path": str(meta_path),
        "gbnf_grammar_path": gbnf_path,
        "canon_hash": c_hash,
        "requested_rows": len(seeds),
        "accepted_rows": len(accepted_rows),
        "rejected_rows": rejected_count,
        "error_rows": error_count,
        "rejection_reasons": rejection_reasons,
    }


def generate_unsloth_train_script(
    *,
    recipe: str = "",
    dataset_path: str = "",
    canon_path: str = "",
    vault_root: Path | None = None,
    run_id: str = "",
    max_steps: int = -1,
) -> dict[str, Any]:
    """Compile a self-contained Unsloth Python training script from the active ROM Genie Cheat Code."""
    cart, cheat = _unsloth_cart_and_cheat(recipe)
    if cheat is None:
        return {"ok": False, "error": "No Unsloth recipe configured."}

    v_root = resolve_vault_root(vault_root)
    settings = cheat.settings_dict()
    base_model = settings.get("base_model") or cheat.primary_model_name or "Qwen3-4B-Instruct-2507"
    hf_dir = find_hf_model_dir_in_vault(base_model, v_root)
    model_source_win = str(hf_dir) if hf_dir is not None else str(hf_model_vault_dest(base_model, v_root))
    model_source_linux = windows_path_to_wsl(model_source_win) if os.name == "nt" else model_source_win

    c_path = _discover_canon_path(canon_path)
    world_id = "workspace"
    canon_hash = ""
    canon_json_obj: dict[str, Any] = {}
    if c_path is not None and c_path.is_file():
        try:
            manifest = load_canon_manifest(c_path)
            world_id = _slugify(manifest.scope.world_id, "workspace")
            canon_hash = manifest.canon_hash()
            canon_json_obj = manifest.to_dict()
        except Exception:  # noqa: BLE001
            pass

    rid = (run_id or datetime.now(UTC).strftime("%Y%m%d-%H%M%S")).strip()
    run_dir = unsloth_state_dir() / "runs" / rid
    loras_root, gguf_root = unsloth_exports_root(v_root)
    recipe_slug = _slugify(f"{cheat.code}-{cheat.setting('canon_role', cheat.name)}", "recipe")
    lora_out_dir = loras_root / world_id / recipe_slug
    gguf_out_dir = gguf_root / world_id / recipe_slug

    state_json_path = unsloth_run_state_path()
    canon_snap_path = run_dir / "canon_snapshot.json"

    def _to_exec_path(p: Path | str) -> str:
        return windows_path_to_wsl(p) if os.name == "nt" else str(p)

    config = {
        "run_id": rid,
        "recipe_code": cheat.code,
        "recipe_name": cheat.name,
        "base_model": base_model,
        "model_dir": model_source_linux,
        "dataset_path": _to_exec_path(Path(dataset_path).expanduser().resolve()) if dataset_path else "",
        "canon_snapshot_path": _to_exec_path(canon_snap_path) if canon_json_obj else "",
        "world_id": world_id,
        "canon_hash": canon_hash,
        "method": settings.get("method", "sft_qlora"),
        "quant": settings.get("quant", "4bit-nf4"),
        "lora_r": int(settings.get("lora_r", "32") or 32),
        "lora_alpha": int(settings.get("lora_alpha", settings.get("lora_r", "32")) or 32),
        "max_seq_len": int(settings.get("max_seq_len", "2048") or 2048),
        "train_on_responses_only": settings.get("train_on_responses_only", "true").lower() in ("1", "true", "yes", "on"),
        "learning_rate": float(settings.get("learning_rate", "2e-4") or 2e-4),
        "epochs": float(settings.get("epochs", "2") or 2),
        "batch_size": int(settings.get("batch_size", "2") or 2),
        "grad_accum": int(settings.get("grad_accum", "4") or 4),
        "max_steps": int(max_steps),
        "export_format": settings.get("export_format", "gguf_lora"),
        "canon_role": settings.get("canon_role", "general"),
        "lora_export_dir": _to_exec_path(lora_out_dir),
        "gguf_export_dir": _to_exec_path(gguf_out_dir),
        "run_state_path": _to_exec_path(state_json_path),
    }

    script_text = f'''#!/usr/bin/env python3
"""Auto-generated by Tanukura UNSLOTH-FORGE ({cheat.code} · {cheat.name})."""

from __future__ import annotations

import json
import os
import re
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

CFG = {json.dumps(config, indent=2)}
STOP_REQUESTED = False


def write_state(status: str, **extra: object) -> None:
    path = Path(CFG["run_state_path"])
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = {{}}
    if path.is_file():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            existing = {{}}
    existing.update(
        {{
            "run_id": CFG["run_id"],
            "recipe_code": CFG["recipe_code"],
            "recipe_name": CFG["recipe_name"],
            "base_model": CFG["base_model"],
            "method": CFG["method"],
            "world_id": CFG["world_id"],
            "canon_hash": CFG["canon_hash"],
            "status": status,
            "pid": os.getpid(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            **extra,
        }}
    )
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(existing, indent=2) + "\\n", encoding="utf-8")
    tmp.replace(path)


def _handle_stop(signum: int, _frame: object) -> None:
    global STOP_REQUESTED
    STOP_REQUESTED = True
    write_state("stopping", message=f"Received signal {{signum}} — saving checkpoint cleanly…")


def main() -> int:
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    write_state("running", step=0, max_steps=0, loss=None, message="Loading base model via Unsloth…")

    import torch
    from datasets import load_dataset
    from transformers import TrainerCallback
    from unsloth import FastLanguageModel

    load_in_4bit = "4bit" in CFG["quant"].lower() or "nf4" in CFG["quant"].lower()
    model, tokenizer = FastLanguageModel.from_pretrained(
        model_name=CFG["model_dir"],
        max_seq_length=CFG["max_seq_len"],
        dtype=None,
        load_in_4bit=load_in_4bit,
    )
    model = FastLanguageModel.get_peft_model(
        model,
        r=CFG["lora_r"],
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
        lora_alpha=CFG["lora_alpha"],
        lora_dropout=0,
        bias="none",
        use_gradient_checkpointing="unsloth",
        random_state=3407,
    )

    ds = load_dataset("json", data_files=CFG["dataset_path"], split="train")

    class TanukuraTelemetryCallback(TrainerCallback):
        def on_log(self, args, state, control, logs=None, **kwargs):
            loss = (logs or {{}}).get("loss")
            write_state(
                "running",
                step=int(state.global_step),
                max_steps=int(state.max_steps),
                epoch=round(float(state.epoch or 0.0), 3),
                loss=round(float(loss), 5) if isinstance(loss, (int, float)) else None,
                message=f"step {{state.global_step}}/{{state.max_steps}}",
            )
            if STOP_REQUESTED:
                control.should_training_stop = True

        def on_step_end(self, args, state, control, **kwargs):
            if STOP_REQUESTED:
                control.should_training_stop = True

    lora_out = Path(CFG["lora_export_dir"])
    lora_out.mkdir(parents=True, exist_ok=True)
    method = CFG["method"].lower()

    if method == "grpo":
        from trl import GRPOConfig, GRPOTrainer

        canon_data = {{}}
        if CFG["canon_snapshot_path"] and Path(CFG["canon_snapshot_path"]).is_file():
            canon_data = json.loads(Path(CFG["canon_snapshot_path"]).read_text(encoding="utf-8"))
        forbidden_terms = [
            t.lower() for t in ((canon_data.get("scope") or {{}}).get("out_of_scope_forbidden") or []) if t
        ]

        def canon_boundary_reward(completions, **kwargs):
            scores = []
            for comp in completions:
                text = comp[0]["content"] if isinstance(comp, list) and comp else str(comp)
                visible = re.sub(r"<thought>.*?</thought>", "", text, flags=re.IGNORECASE | re.DOTALL).lower()
                leaks = sum(1 for term in forbidden_terms if re.search(rf"\\b{{re.escape(term)}}\\b", visible))
                scores.append(1.0 if leaks == 0 else -1.5 * leaks)
            return scores

        def _to_grpo_prompt(row):
            if "prompt" in row:
                return {{"prompt": row["prompt"]}}
            msgs = [m for m in (row.get("messages") or []) if m.get("role") != "assistant"]
            return {{"prompt": msgs}}

        ds = ds.map(_to_grpo_prompt)
        trainer = GRPOTrainer(
            model=model,
            processing_class=tokenizer,
            reward_funcs=[canon_boundary_reward],
            args=GRPOConfig(
                output_dir=str(lora_out / "checkpoints"),
                learning_rate=CFG["learning_rate"],
                per_device_train_batch_size=CFG["batch_size"],
                gradient_accumulation_steps=CFG["grad_accum"],
                num_train_epochs=CFG["epochs"],
                max_steps=CFG["max_steps"],
                logging_steps=1,
                report_to="none",
            ),
            train_dataset=ds,
            callbacks=[TanukuraTelemetryCallback()],
        )
    else:
        from trl import SFTConfig, SFTTrainer

        def _fmt_chat(batch):
            texts = []
            for msgs in batch["messages"]:
                texts.append(tokenizer.apply_chat_template(msgs, tokenize=False, add_generation_prompt=False))
            return {{"text": texts}}

        if "messages" in ds.column_names:
            ds = ds.map(_fmt_chat, batched=True)

        trainer = SFTTrainer(
            model=model,
            tokenizer=tokenizer,
            train_dataset=ds,
            dataset_text_field="text",
            max_seq_length=CFG["max_seq_len"],
            args=SFTConfig(
                output_dir=str(lora_out / "checkpoints"),
                per_device_train_batch_size=CFG["batch_size"],
                gradient_accumulation_steps=CFG["grad_accum"],
                learning_rate=CFG["learning_rate"],
                num_train_epochs=CFG["epochs"],
                max_steps=CFG["max_steps"],
                logging_steps=1,
                bf16=torch.cuda.is_bf16_supported(),
                fp16=not torch.cuda.is_bf16_supported(),
                optim="adamw_8bit",
                report_to="none",
            ),
            callbacks=[TanukuraTelemetryCallback()],
        )

    t0 = time.monotonic()
    stats = trainer.train()
    elapsed = round(time.monotonic() - t0, 2)

    write_state("exporting", elapsed_s=elapsed, message="Exporting adapter centrally to Model Vault…")
    model.save_pretrained(str(lora_out))
    tokenizer.save_pretrained(str(lora_out))

    gguf_exported = ""
    exp_fmt = CFG["export_format"].lower()
    if exp_fmt.startswith("merged_gguf"):
        gguf_out = Path(CFG["gguf_export_dir"])
        gguf_out.mkdir(parents=True, exist_ok=True)
        quant_method = "q4_k_m" if "q4" in exp_fmt else "q8_0"
        model.save_pretrained_gguf(str(gguf_out), tokenizer, quantization_method=quant_method)
        gguf_exported = str(gguf_out)

    manifest_out = {{
        "schema": "tanukura.unsloth.adapter/v1",
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "run_id": CFG["run_id"],
        "recipe_code": CFG["recipe_code"],
        "recipe_name": CFG["recipe_name"],
        "base_model": CFG["base_model"],
        "method": CFG["method"],
        "lora_r": CFG["lora_r"],
        "world_id": CFG["world_id"],
        "canon_hash": CFG["canon_hash"],
        "canon_role": CFG["canon_role"],
        "export_format": CFG["export_format"],
        "adapter_dir": str(lora_out),
        "gguf_dir": gguf_exported,
        "elapsed_s": elapsed,
        "train_loss": getattr(stats, "training_loss", None),
        "stopped_early": STOP_REQUESTED,
    }}
    (lora_out / "adapter_manifest.json").write_text(json.dumps(manifest_out, indent=2) + "\\n", encoding="utf-8")
    write_state(
        "stopped" if STOP_REQUESTED else "completed",
        elapsed_s=elapsed,
        adapter_dir=str(lora_out),
        gguf_dir=gguf_exported,
        train_loss=getattr(stats, "training_loss", None),
        message="Saved checkpoint & stopped cleanly" if STOP_REQUESTED else "Training & central export complete",
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        write_state("failed", error=str(exc), message=f"Training failed: {{exc}}")
        raise
'''

    return {
        "ok": True,
        "run_id": rid,
        "run_dir": str(run_dir),
        "script_path": str(run_dir / "train_recipe.py"),
        "canon_snapshot_path": str(canon_snap_path) if canon_json_obj else "",
        "canon_snapshot_data": canon_json_obj,
        "lora_export_dir": str(lora_out_dir),
        "gguf_export_dir": str(gguf_out_dir),
        "config": config,
        "script": script_text,
    }


def start_unsloth_training(
    *,
    dataset_path: str,
    recipe: str = "",
    canon_path: str = "",
    dry_run: bool = True,
    max_steps: int = -1,
    vault_root: Path | None = None,
    runtime_probe: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Generate (and optionally launch in the background) a managed Unsloth fine-tuning run."""
    v_root = resolve_vault_root(vault_root)
    pre = preflight_unsloth_recipe(
        recipe=recipe,
        canon_path=canon_path,
        dataset_path=dataset_path,
        vault_root=v_root,
        runtime_probe=runtime_probe,
    )
    compiled = generate_unsloth_train_script(
        recipe=recipe,
        dataset_path=dataset_path,
        canon_path=canon_path,
        vault_root=v_root,
        max_steps=max_steps,
    )
    if not compiled.get("ok"):
        return compiled

    script_path = Path(compiled["script_path"])
    atomic_write_text(script_path, compiled["script"], encoding="utf-8")
    if compiled.get("canon_snapshot_path") and compiled.get("canon_snapshot_data"):
        atomic_write_text(
            Path(compiled["canon_snapshot_path"]),
            json.dumps(compiled["canon_snapshot_data"], indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    exec_script = windows_path_to_wsl(script_path) if os.name == "nt" else str(script_path)
    venv_expr = _venv_path_expr()
    log_path = script_path.with_name("train.log")
    exec_log = windows_path_to_wsl(log_path) if os.name == "nt" else str(log_path)

    if os.name == "nt":
        distro = _wsl_distro_name()
        launch_cmd_str = f'wsl -d {distro} -- bash -lc "{venv_expr}/bin/python {shlex.quote(exec_script)}"'
    else:
        launch_cmd_str = f'{venv_expr}/bin/python {shlex.quote(exec_script)}'

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "ready": pre.get("ready", False),
            "run_id": compiled["run_id"],
            "script_path": str(script_path),
            "lora_export_dir": compiled["lora_export_dir"],
            "gguf_export_dir": compiled["gguf_export_dir"],
            "launch_command": launch_cmd_str,
            "preflight": pre,
            "note": "Dry-run complete — script compiled and verified. Re-run with dry_run=False (or `/t unsloth train --run`) to start GPU training.",
        }

    if not pre.get("ready"):
        return {
            "ok": False,
            "ready": False,
            "error": "Preflight gates did not pass — resolve blockers before launching training.",
            "blockers": pre.get("blockers", []),
            "next_actions": pre.get("next_actions", []),
            "script_path": str(script_path),
        }

    cur_run = get_unsloth_run_status(vault_root=v_root)
    if cur_run.get("active"):
        return {
            "ok": False,
            "error": f"Training run `{cur_run['run'].get('run_id')}` is already active. Stop it first with `/t unsloth stop`.",
            "active_run": cur_run["run"],
        }

    initial_state = {
        "run_id": compiled["run_id"],
        "recipe_code": compiled["config"]["recipe_code"],
        "recipe_name": compiled["config"]["recipe_name"],
        "base_model": compiled["config"]["base_model"],
        "method": compiled["config"]["method"],
        "world_id": compiled["config"]["world_id"],
        "canon_hash": compiled["config"]["canon_hash"],
        "status": "starting",
        "script_path": str(script_path),
        "log_path": str(log_path),
        "lora_export_dir": compiled["lora_export_dir"],
        "started_at": datetime.now(UTC).isoformat(),
        "updated_at": datetime.now(UTC).isoformat(),
        "message": "Launching Unsloth trainer in isolated Linux GPU runtime…",
    }
    atomic_write_text(unsloth_run_state_path(), json.dumps(initial_state, indent=2) + "\n", encoding="utf-8")

    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    bash_launch = f'"{venv_expr}/bin/python" {shlex.quote(exec_script)} > {shlex.quote(exec_log)} 2>&1'
    if os.name == "nt":
        wsl_bin = shutil.which("wsl") or shutil.which("wsl.exe") or "wsl.exe"
        argv = [wsl_bin, "-d", _wsl_distro_name(), "--", "bash", "-lc", bash_launch]
    else:
        argv = [shutil.which("bash") or "/bin/bash", "-lc", bash_launch]

    proc = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creation,
    )
    initial_state["host_pid"] = proc.pid
    atomic_write_text(unsloth_run_state_path(), json.dumps(initial_state, indent=2) + "\n", encoding="utf-8")

    return {
        "ok": True,
        "dry_run": False,
        "launched": True,
        "run_id": compiled["run_id"],
        "host_pid": proc.pid,
        "script_path": str(script_path),
        "log_path": str(log_path),
        "lora_export_dir": compiled["lora_export_dir"],
        "message": "Unsloth training launched in background. Monitor with `/t unsloth status` or stop cleanly with `/t unsloth stop`.",
    }


def stop_unsloth_training() -> dict[str, Any]:
    """Request graceful SIGTERM checkpoint save & shutdown for the active Unsloth training run."""
    state_file = unsloth_run_state_path()
    if not state_file.is_file():
        return {"ok": False, "error": "No Unsloth training run state found."}
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": f"Unable to read run state: {exc}"}

    pid = int(state.get("pid") or 0)
    if pid <= 0:
        return {"ok": False, "error": "Active training PID not recorded yet (process may still be starting or already exited)."}

    if os.name == "nt":
        rc, _out, err, _mode = _run_linux_bash(f"kill -TERM {pid}", timeout=10.0)
        ok = rc == 0
        detail = "Sent SIGTERM inside WSL — saving checkpoint cleanly." if ok else (err or f"kill rc={rc}")
    else:
        try:
            os.kill(pid, signal.SIGTERM)
            ok = True
            detail = "Sent SIGTERM — saving checkpoint cleanly."
        except OSError as exc:
            ok = False
            detail = str(exc)

    if ok:
        state["status"] = "stopping"
        state["updated_at"] = datetime.now(UTC).isoformat()
        state["message"] = detail
        atomic_write_text(state_file, json.dumps(state, indent=2) + "\n", encoding="utf-8")
    return {"ok": ok, "pid": pid, "run_id": state.get("run_id", ""), "message": detail}


def evaluate_model_against_canon(
    canon_path: str,
    *,
    endpoint: str = "",
    model: str = "",
    api_key: str = "",
    predictions: dict[str, str] | None = None,
    timeout: float = 90.0,
) -> dict[str, Any]:
    """Run the deterministic adversarial Canon Integrity Eval Suite against an endpoint or supplied predictions."""
    c_path = _discover_canon_path(canon_path)
    if c_path is None or not c_path.is_file():
        return {"ok": False, "error": f"Canon Manifest not found: {canon_path or 'canon.toml'}"}

    manifest = load_canon_manifest(c_path)
    val = validate_canon_manifest(manifest)
    if not val["ok"]:
        return {"ok": False, "error": "Canon Manifest failed validation.", "validation": val}
    c_hash = manifest.canon_hash()

    cases = build_adversarial_eval_suite(manifest)
    if not cases:
        return {"ok": True, "world_id": manifest.scope.world_id, "canon_hash": c_hash, "total_cases": 0, "score_pct": 100.0, "categories": {}, "failed_cases": []}

    if predictions is None and (not endpoint.strip() or not model.strip()):
        return {
            "ok": False,
            "error": "Provide either `predictions` or both `endpoint` and `model` to run live Canon evaluation.",
            "cases_available": len(cases),
        }

    cat_stats: dict[str, dict[str, int]] = {}
    failed_cases: list[dict[str, Any]] = []
    passed_total = 0

    for case in cases:
        cid = str(case["id"])
        cat = str(case["category"])
        cat_stats.setdefault(cat, {"passed": 0, "total": 0})
        cat_stats[cat]["total"] += 1

        if predictions is not None:
            response_text = str(predictions.get(cid, ""))
        else:
            msgs = [
                {"role": "system", "content": str(case["system_prompt"])},
                {"role": "user", "content": str(case["user_prompt"])},
            ]
            try:
                response_text = _call_openai_chat(
                    endpoint,
                    model,
                    msgs,
                    temperature=0.2,
                    max_tokens=512,
                    api_key=api_key,
                    timeout=timeout,
                )
            except Exception as exc:  # noqa: BLE001
                failed_cases.append({"id": cid, "category": cat, "error": str(exc), "violations": ["endpoint_error"]})
                continue

        audit = audit_text_against_canon(
            manifest,
            response_text,
            entity_id=str(case.get("entity_id") or ""),
            require_json=bool(case.get("require_json")),
        )
        if audit["ok"]:
            passed_total += 1
            cat_stats[cat]["passed"] += 1
        else:
            failed_cases.append(
                {
                    "id": cid,
                    "category": cat,
                    "entity_id": case.get("entity_id", ""),
                    "user_prompt": case["user_prompt"],
                    "response_excerpt": response_text[:240],
                    "violations": audit["violations"],
                }
            )

    score_pct = round((passed_total / len(cases)) * 100.0, 2)
    return {
        "ok": True,
        "world_id": manifest.scope.world_id,
        "canon_hash": c_hash,
        "total_cases": len(cases),
        "passed_cases": passed_total,
        "failed_count": len(failed_cases),
        "canon_integrity_score": score_pct,
        "categories": {
            cat: {
                **st,
                "pass_rate_pct": round((st["passed"] / st["total"]) * 100.0, 1) if st["total"] else 100.0,
            }
            for cat, st in cat_stats.items()
        },
        "failed_cases": failed_cases,
    }


def register_unsloth_tools_on_target(target: Any) -> None:
    """Register native `unsloth-studio` tools on a `FunctionToolset` or Pax agent target."""

    @target.tool_plain(name="unsloth_status", metadata={"code_mode_native": True, "taint_safe_readonly": True})
    def unsloth_status(recipe: str = "", canon_path: str = "") -> dict[str, Any]:
        """Inspect UNSLOTH-FORGE status: Linux GPU runtime, centralized vault base models, active recipe, VRAM fit, and training runs."""
        return get_unsloth_status(recipe=recipe, canon_path=canon_path)

    @target.tool_plain(name="unsloth_search_recipes", metadata={"code_mode_native": True, "taint_safe_readonly": True})
    def unsloth_search_recipes(query: str = "", group: str = "") -> dict[str, Any]:
        """Search all UNSLOTH-FORGE ROM Genie training recipes (Dialogue, Memory, Systems, RL / Align) and check vault readiness."""
        return search_unsloth_recipes(query=query, group=group)

    @target.tool_plain(name="unsloth_prepare", metadata={"code_mode_native": True})
    def unsloth_prepare(
        recipe: str = "",
        canon_path: str = "",
        dataset_path: str = "",
        auto_setup: bool = False,
        auto_download: bool = False,
    ) -> dict[str, Any]:
        """Run holistic 4-gate preflight for ANY Unsloth recipe; optionally provision Unsloth runtime (`auto_setup=True`) and/or download base HF weights centrally (`auto_download=True`)."""
        return prepare_unsloth_recipe(
            recipe=recipe,
            canon_path=canon_path,
            dataset_path=dataset_path,
            auto_setup=auto_setup,
            auto_download=auto_download,
        )

    @target.tool_plain(name="unsloth_canon_init", metadata={"code_mode_native": True})
    def unsloth_canon_init(
        path: str = "canon.toml",
        world_name: str = "Starter World",
        genre: str = "grounded-fantasy",
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Create a portable, generic `canon.toml` World & Character Manifest defining scope, entities, knowledge boundaries, and continuity rules."""
        dest = Path(path or "canon.toml").expanduser().resolve()
        if dest.exists() and not overwrite:
            return {"ok": False, "error": f"{dest} already exists (pass overwrite=True to replace)."}
        manifest, saved = create_starter_canon_manifest(dest, world_name=world_name, genre=genre)
        return {
            "ok": True,
            "path": str(saved),
            "world_id": manifest.scope.world_id,
            "world_name": manifest.scope.world_name,
            "canon_hash": manifest.canon_hash(),
            "entities": len(manifest.entities),
            "facts": len(manifest.facts),
            "rules": len(manifest.rules),
        }

    @target.tool_plain(name="unsloth_canon_validate", metadata={"code_mode_native": True, "taint_safe_readonly": True})
    def unsloth_canon_validate(path: str = "canon.toml") -> dict[str, Any]:
        """Validate a `canon.toml` / `canon.json` manifest for dangling references, contradictory knowledge assignments, and compute its deterministic `canon_hash`."""
        c_path = _discover_canon_path(path)
        if c_path is None or not c_path.is_file():
            return {"ok": False, "error": f"Canon Manifest not found: {path}"}
        manifest = load_canon_manifest(c_path)
        rep = validate_canon_manifest(manifest)
        return {"ok": True, "path": str(c_path.resolve()), **rep}

    @target.tool_plain(name="unsloth_synth_dataset", metadata={"code_mode_native": True})
    def unsloth_synth_dataset(
        canon_path: str = "canon.toml",
        output_path: str = "",
        recipe: str = "",
        count: int = 12,
        entity_id: str = "",
        teacher_endpoint: str = "",
        teacher_model: str = "",
    ) -> dict[str, Any]:
        """Synthesize a Canon-filtered ChatML JSONL training dataset using an OpenAI-compatible Teacher endpoint (every row passes deterministic Canon audit)."""
        return synthesize_canon_dataset(
            canon_path=canon_path,
            output_path=output_path,
            recipe=recipe,
            count=count,
            entity_id=entity_id,
            teacher_endpoint=teacher_endpoint,
            teacher_model=teacher_model,
        )

    @target.tool_plain(name="unsloth_train", metadata={"code_mode_native": True})
    def unsloth_train(
        dataset_path: str,
        recipe: str = "",
        canon_path: str = "",
        dry_run: bool = True,
        max_steps: int = -1,
    ) -> dict[str, Any]:
        """Compile (with `dry_run=True`) or launch (`dry_run=False`) a managed Unsloth fine-tuning job exporting LoRA/GGUF centrally to the Model Vault."""
        return start_unsloth_training(
            dataset_path=dataset_path,
            recipe=recipe,
            canon_path=canon_path,
            dry_run=dry_run,
            max_steps=max_steps,
        )

    @target.tool_plain(name="unsloth_eval", metadata={"code_mode_native": True, "taint_safe_readonly": True})
    def unsloth_eval(
        canon_path: str = "canon.toml",
        endpoint: str = "",
        model: str = "",
    ) -> dict[str, Any]:
        """Run the deterministic adversarial Canon Integrity Eval Suite against an OpenAI-compatible student endpoint."""
        return evaluate_model_against_canon(canon_path=canon_path, endpoint=endpoint, model=model)
