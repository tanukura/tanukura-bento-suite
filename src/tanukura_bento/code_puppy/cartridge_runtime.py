"""Live Cartridge Library storage, catalog discovery, and real Boot/Shutdown runtime (`tanukura-bento-suite`).

Connects `tanukura-tui`'s pure `CartridgeSpec` / `ConsoleDeckState` / `EmulatorPanel` to the live
host machine:
- Stores blasted `.cart.toml` recipes under `<code_puppy state>/tanukura/cartridges/` (auto-seeding
  the flagship built-in `SAMURAI-KATANA` 3-tier hybrid coding stack).
- Reads `tanukura-tensor/tensor.toml` via stdlib `tomllib` to populate model/target pickers in
  `EMULATOR` without requiring `tanukura_tensor` in this venv.
- Executes real **Boot** (`tanukura-tensor services ensure` + endpoint health checks) and
  **Shutdown** (`tanukura-tensor services stop`, local services only) off the UI thread — strictly
  preserving the warm GB10 TensorFold cluster per `tanukura-tensor/SUMMARY.md`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import tomllib
import urllib.request
from pathlib import Path

from tanukura_tui.cartridge import (
    CartridgeLibrary,
    CartridgeRole,
    CartridgeSpec,
    CheatCode,
    CheatModelDep,
    HostModelAudit,
    builtin_dsf_v41_gb10,
    builtin_easel_comfyui,
    builtin_forma_forge,
    builtin_samurai_katana,
    builtin_unsloth_forge,
)
from tanukura_tui.console_deck import ConsoleDeckState
from tanukura_tui.rom_genie import LLM_HOST_ENDPOINTS

from tanukura_bento.code_puppy.catalog import get_puppy_runtime_state_dir
from tanukura_bento.code_puppy.telemetry import _api_root, _tensor_toml_candidates
from tanukura_bento.storage.atomic import atomic_write_text

__all__ = [
    "activate_cartridge_in_code_puppy",
    "active_cheat_manifest_path",
    "audit_cheat_models_across_hosts",
    "boot_cartridge_async",
    "cartridge_code_puppy_target",
    "cartridges_dir",
    "discover_catalog_models_and_targets",
    "hotswap_cheat_code_async",
    "persist_tts_deck_state",
    "preboot_provision_role",
    "read_bridge_activity",
    "read_bridge_perf",
    "read_tts_deck_state",
    "model_deps_for_host_under_placement",
    "refresh_remote_host_models_async",
    "refresh_remote_host_models_sync",
    "spark_ssh_host",
    "reset_bridge_perf",
    "resolve_effective_cheat_models",
    "shared_cartridge_library",
    "shutdown_cartridge_async",
    "stage_active_cheat_code",
    "sync_bridge_repo",
    "sync_deck_activity",
    "tts_deck_state_path",
    "verify_cheat_code_models",
]

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_LIB_LOCK = threading.Lock()
_SERVICE_LOCK = threading.Lock()
_HOST_CACHE_LOCK = threading.Lock()
_LIBRARY: CartridgeLibrary | None = None
# Per-host cached model filename sets: host -> (monotonic_ts, reachable, frozenset[lowercase_filename], note)
_HOST_MODEL_CACHE: dict[str, tuple[float, bool, frozenset[str], str]] = {}
_HOST_CACHE_TTL_S = 120.0
_HOST_REFRESH_INFLIGHT: set[str] = set()
# Endpoint served-model cache: (endpoint, engine) -> (monotonic_ts, reachable, tuple[served_model_id, ...])
_SERVED_CACHE: dict[tuple[str, str], tuple[float, bool, tuple[str, ...]]] = {}
_SERVED_CACHE_TTL_S = 30.0

_DEFAULT_SPARK_SSH: dict[str, str] = {
    "spark-a": "hot-stuff-aa24",
    "spark-b": "stud-muffin-c82a",
}

_HOST_COMFY_ENDPOINTS: dict[str, str] = {
    "spire-gpu": "http://127.0.0.1:8189",
    "spark-a": "http://192.168.1.149:8190",
    "spark-b": "http://192.168.1.119:8190",
}


def cartridges_dir() -> Path:
    """`<code_puppy state>/tanukura/cartridges/` — persistent user cartridge library."""
    return get_puppy_runtime_state_dir() / "tanukura" / "cartridges"


def _backfill_builtin_cheat_settings(lib: CartridgeLibrary, built: CartridgeSpec) -> None:
    """Safely seed missing default template settings onto existing built-in Cheat Codes without clobbering edits."""
    existing = lib.get(built.cart_id)
    if existing is None:
        try:
            lib.save(built)
        except OSError:
            pass
        return
    if built.application == "comfyui":
        return
    by_code = {c.code: c for c in built.cheat_codes}
    existing_codes = {c.code for c in existing.cheat_codes}
    changed = False
    updated_spec = existing
    for cur in existing.cheat_codes:
        ref = by_code.get(cur.code)
        if ref is None:
            continue
        # Upgrade untouched v1 Continuity Auditor preset (`1337-A0D1`) to Phi-4-mini (3.8B, 128K ctx).
        if (
            built.application == "unsloth"
            and cur.code == "1337-A0D1"
            and cur.name == "Continuity & Canon Auditor"
            and cur.setting("base_model") == "Qwen3-4B-Instruct-2507"
        ):
            updated_spec = updated_spec.with_updated_cheat(ref, activate=False)
            changed = True
            continue
        cur_s = cur.settings_dict()
        missing = {k: v for k, v in ref.settings if k not in cur_s}
        if missing:
            updated_spec = updated_spec.with_updated_cheat(cur.with_settings(missing), activate=False)
            changed = True
    # Also append any newly added built-in recipes (e.g. Phi-4-mini / Llama 3.2 presets) without clobbering edits.
    for ref in built.cheat_codes:
        if ref.code not in existing_codes:
            updated_spec = updated_spec.with_updated_cheat(ref, activate=False)
            changed = True
    if changed:
        try:
            lib.save(updated_spec)
        except OSError:
            pass


def shared_cartridge_library() -> CartridgeLibrary:
    """Singleton `CartridgeLibrary` shared by the `TTS` Console Deck, `TENSOR` callout, and `EMULATOR` tab."""
    global _LIBRARY  # noqa: PLW0603
    with _LIB_LOCK:
        if _LIBRARY is None:
            lib = CartridgeLibrary(cartridges_dir())
            # Seed built-in application & cluster cartridges once into the live user library if absent,
            # and gently backfill newly added default template settings on existing built-in cheats.
            # Never re-seed duplicate `easel-comfyui` or `unsloth-forge` when the user already has one!
            existing_carts = lib.list()
            has_comfyui_cart = any(c.application == "comfyui" for c in existing_carts)
            has_unsloth_cart = any(c.application == "unsloth" for c in existing_carts)
            builtins: list[CartridgeSpec] = [
                builtin_samurai_katana(),
                builtin_dsf_v41_gb10(),
                builtin_forma_forge(),
            ]
            if not has_comfyui_cart:
                builtins.append(builtin_easel_comfyui())
            if not has_unsloth_cart or lib.get("unsloth-forge") is not None:
                builtins.append(builtin_unsloth_forge())
            for built in builtins:
                _backfill_builtin_cheat_settings(lib, built)
            _LIBRARY = lib
        return _LIBRARY


def active_cheat_manifest_path() -> Path:
    """`<code_puppy state>/tanukura/active_cheat_code.json` — machine-readable contract for agents & Sparks."""
    return get_puppy_runtime_state_dir() / "tanukura" / "active_cheat_code.json"


def tts_deck_state_path() -> Path:
    """`<code_puppy state>/tanukura/tts_deck_state.json` — live seated TTS Console Cartridge & power state."""
    return get_puppy_runtime_state_dir() / "tanukura" / "tts_deck_state.json"


def persist_tts_deck_state(deck: ConsoleDeckState) -> Path | None:
    """Atomically persist the live TTS Console Deck state so agents & MCP servers see the seated cart."""
    try:
        snap = deck.deck_state_dict()
        snap["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        snap["pid"] = os.getpid()
        path = tts_deck_state_path()
        atomic_write_text(path, json.dumps(snap, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return path
    except Exception:  # noqa: BLE001
        return None


def read_tts_deck_state() -> dict[str, object]:
    """Read the last persisted live TTS Console Deck state (empty dict if none recorded yet)."""
    path = tts_deck_state_path()
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def discover_catalog_models_and_targets() -> tuple[list[str], list[str]]:
    """Read served model names and hardware targets from `tanukura-tensor/tensor.toml` via `tomllib`."""
    models: list[str] = []
    targets: list[str] = []
    for path in _tensor_toml_candidates():
        if not path.is_file():
            continue
        try:
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for entry in (raw.get("models") or {}).values():
            if isinstance(entry, dict):
                served = str(entry.get("served_name") or "").strip()
                if served and served not in models:
                    models.append(served)
        for name, entry in (raw.get("targets") or {}).items():
            if isinstance(entry, dict) and str(name) not in targets:
                targets.append(str(name))
        if models or targets:
            break
    return models, targets


def _find_tensor_cli() -> str | None:
    """Locate `tanukura-tensor` CLI in sibling venv or PATH without importing `tanukura_tensor`."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        for rel in (
            Path("tanukura-tensor") / ".venv" / "Scripts" / "tanukura-tensor.exe",
            Path("tanukura-tensor") / ".venv" / "bin" / "tanukura-tensor",
        ):
            candidate = parent / rel
            if candidate.is_file():
                return str(candidate)
    return shutil.which("tanukura-tensor")


def _probe_served_models(endpoint: str, *, engine: str = "", timeout: float = 1.2) -> tuple[bool, list[str]]:
    """Query `/v1/models` and return `(reachable, served_model_ids)` without hitting LM Studio `/health`."""
    if not endpoint:
        return False, []
    root = _api_root(endpoint)
    try:
        with _OPENER.open(root + "/v1/models", timeout=timeout) as resp:
            if 200 <= getattr(resp, "status", 200) < 400:
                ids: list[str] = []
                read_fn = getattr(resp, "read", None)
                if callable(read_fn):
                    try:
                        raw = json.loads(read_fn().decode("utf-8", "replace"))
                        data = raw.get("data") if isinstance(raw, dict) else []
                        ids = [
                            str(item.get("id") or "")
                            for item in (data or [])
                            if isinstance(item, dict) and item.get("id")
                        ]
                    except Exception:  # noqa: BLE001
                        ids = []
                return True, ids
    except Exception:  # noqa: BLE001
        pass
    if engine.strip().lower() != "lmstudio" and ":1234" not in root:
        try:
            with _OPENER.open(root + "/health", timeout=timeout) as resp:
                if 200 <= getattr(resp, "status", 200) < 400:
                    return True, []
        except Exception:  # noqa: BLE001
            pass
    return False, []


def _model_matches(wanted: str, served_ids: list[str]) -> bool:
    """True when `wanted` model is already loaded (exact or trailing name match, case-insensitive)."""
    w = (wanted or "").strip().lower()
    if not w:
        return bool(served_ids)
    w_short = w.rsplit("/", 1)[-1]
    for sid in served_ids:
        s = sid.strip().lower()
        if s == w or s.rsplit("/", 1)[-1] == w_short:
            return True
    return False


def _probe_endpoint(endpoint: str, *, engine: str = "", timeout: float = 0.9) -> bool:
    """Health-check an inference endpoint without triggering LM Studio's `GET /health` error."""
    ok, _ = _probe_served_models(endpoint, engine=engine, timeout=timeout)
    return ok


def _endpoint_for_host(spec: CartridgeSpec, host: str) -> str:
    """Resolve the OpenAI-compatible inference endpoint for a logical VRAM host (`spire-gpu`, `spark-a`, `spark-b`, `spark-tp2`)."""
    h = (host or "").strip().lower()
    if not h:
        return ""
    for role in spec.roles:
        if (role.target or "").strip().lower() == h and role.endpoint:
            return role.endpoint.strip()
    raw = _load_tensor_toml_raw()
    targets = raw.get("targets") if isinstance(raw.get("targets"), dict) else {}
    entry = targets.get(h) if isinstance(targets, dict) else None
    if isinstance(entry, dict):
        ep = str(entry.get("endpoint") or "").strip()
        if ep:
            return ep
    return LLM_HOST_ENDPOINTS.get(h, "")


def cartridge_code_puppy_target(spec: CartridgeSpec) -> tuple[str, str]:
    """Return `(model_name, base_url)` Code Puppy should route requests to for `spec`.

    Honors the active ROM Genie Cheat Code's `primary_model`, `primary_host`, and `placement.mode`
    when configured, falling back to the cartridge's Bridge (`3-tier-hybrid`) or primary role.
    Always uses `openai-chat:` (`OpenAIChatModel` -> `POST /v1/chat/completions`) because local
    inference servers (tanukura-tensor Bridge, LM Studio, TensorFold, vLLM) serve Chat Completions
    rather than OpenAI's `/v1/responses` endpoint (`openai:`).
    """
    cheat = spec.active_cheat
    cheat_settings = cheat.settings_dict() if cheat is not None else {}

    if spec.workflow == "3-tier-hybrid":
        mode = cheat.placement.mode if cheat is not None else "hybrid-5060ti-sparks"
        if mode == "hybrid-5060ti-sparks":
            model_id = (spec.router.bridge_model_id or "tanukura-tensor").strip()
            return f"openai-chat:{model_id}", (spec.router.bridge_endpoint or "http://127.0.0.1:8766/v1").strip()

    if spec.application in ("comfyui", "unsloth"):
        return "", ""

    if cheat is not None and spec.application not in ("comfyui", "unsloth"):
        if cheat.placement.mode == "hybrid-5060ti-sparks" and spec.router.bridge_endpoint:
            model_id = (spec.router.bridge_model_id or "tanukura-tensor").strip()
            return f"openai-chat:{model_id}", spec.router.bridge_endpoint.strip()
        prim_model = cheat_settings.get("primary_model", "").strip()
        prim_host = cheat_settings.get("primary_host", "").strip().lower()
        if prim_model or prim_host:
            fallback_role = spec.roles[0] if spec.roles else None
            model_id = prim_model or (fallback_role.model if fallback_role is not None else "")
            host = prim_host or cheat.placement.diffusion_host
            endpoint = (
                _endpoint_for_host(spec, host)
                or (cheat.agent_interface.api_base if cheat.agent_interface.protocol == "openai-http" else "")
                or (fallback_role.endpoint if fallback_role is not None else "")
            )
            if model_id:
                return f"openai-chat:{model_id}", endpoint

    primary = spec.roles[0] if spec.roles else None
    if primary is not None and primary.model:
        return f"openai-chat:{primary.model}", primary.endpoint
    return "", ""


_VALID_REASONING_EFFORTS: frozenset[str] = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})


def _cartridge_model_settings(spec: CartridgeSpec) -> tuple[dict[str, object], set[str]]:
    """Derive strict `ModelSettingsForm`-compatible settings & clear-keys from cart + active ROM Genie Cheat Code."""
    if spec.application in ("comfyui", "unsloth"):
        return {}, set()

    cheat = spec.active_cheat
    cheat_settings = cheat.settings_dict() if cheat is not None else {}
    primary = spec.roles[0] if spec.roles else None
    eng = (primary.engine or "").strip().lower() if primary is not None else ""

    updates: dict[str, object] = {}
    clear_keys: set[str] = set()
    custom_params: dict[str, object] = {}

    # 1. Thinking toggle -> chat_template_kwargs.enable_thinking / thinking (works on TensorFold, vLLM, llama.cpp, LM Studio)
    raw_think = cheat_settings.get("enable_thinking")
    if raw_think is not None and raw_think.strip() != "":
        thinking = raw_think.strip().lower() in ("1", "true", "yes", "on")
        custom_params["chat_template_kwargs.enable_thinking"] = thinking
        custom_params["chat_template_kwargs.thinking"] = thinking
    elif spec.workflow != "3-tier-hybrid" and primary is not None and eng in ("tensorfold", "vllm"):
        extras = dict(primary.extra_params)
        if "enable_thinking" in extras:
            thinking = str(extras["enable_thinking"]).strip().lower() in ("1", "true", "yes", "on")
        else:
            thinking = bool(primary.thinking)
        custom_params["chat_template_kwargs.enable_thinking"] = thinking
        custom_params["chat_template_kwargs.thinking"] = thinking

    # 2. Reasoning effort
    raw_effort = cheat_settings.get("reasoning_effort", "").strip().lower()
    if raw_effort == "auto":
        clear_keys.add("openai_reasoning_effort")
    elif raw_effort in _VALID_REASONING_EFFORTS:
        updates["openai_reasoning_effort"] = raw_effort
        custom_params["reasoning_effort"] = raw_effort

    # 3. Max tokens (strict int > 0)
    raw_max = cheat_settings.get("max_tokens", "").strip().lower()
    if raw_max == "auto":
        clear_keys.add("max_tokens")
    elif raw_max.isdigit() and int(raw_max) > 0:
        updates["max_tokens"] = int(raw_max)

    # 4. Temperature (strict float 0.0..2.0)
    raw_temp = cheat_settings.get("temperature", "").strip().lower()
    if raw_temp == "auto":
        clear_keys.add("temperature")
    elif raw_temp:
        try:
            temp_val = float(raw_temp)
            if 0.0 <= temp_val <= 2.0:
                updates["temperature"] = temp_val
        except ValueError:
            pass

    # 5. Top-p (strict float (0.0, 1.0])
    raw_top_p = cheat_settings.get("top_p", "").strip().lower()
    if raw_top_p == "auto":
        clear_keys.add("top_p")
    elif raw_top_p:
        try:
            top_p_val = float(raw_top_p)
            if 0.0 < top_p_val <= 1.0:
                updates["top_p"] = top_p_val
        except ValueError:
            pass

    if custom_params:
        updates["custom_params"] = custom_params
    return updates, clear_keys


def _cartridge_model_custom_params(spec: CartridgeSpec) -> dict[str, object]:
    """Derive Code Puppy `custom_params` (e.g. `chat_template_kwargs.enable_thinking`) from cart + active cheat."""
    updates, _ = _cartridge_model_settings(spec)
    cp = updates.get("custom_params")
    return dict(cp) if isinstance(cp, dict) else {}


def _merge_model_settings_dict(
    existing: object,
    base_url: str,
    model_settings: dict[str, object] | None,
    custom_params: dict[str, object] | None,
    clear_keys: set[str] | None,
) -> dict[str, object]:
    merged = dict(existing) if isinstance(existing, dict) else {}
    if base_url:
        merged["base_url"] = base_url
    for k in clear_keys or ():
        merged.pop(k, None)
        if k == "openai_reasoning_effort" and isinstance(merged.get("custom_params"), dict):
            cp_clean = dict(merged["custom_params"])
            cp_clean.pop("reasoning_effort", None)
            if cp_clean:
                merged["custom_params"] = cp_clean
            else:
                merged.pop("custom_params", None)
    combined_cp: dict[str, object] = {}
    if isinstance(merged.get("custom_params"), dict):
        combined_cp.update(merged["custom_params"])
    if model_settings:
        for k, v in model_settings.items():
            if k == "custom_params" and isinstance(v, dict):
                combined_cp.update(v)
            else:
                merged[k] = v
    if custom_params:
        combined_cp.update(custom_params)
    if combined_cp:
        merged["custom_params"] = combined_cp
    return merged


def _register_model_in_config_db(
    model_name: str,
    base_url: str,
    *,
    custom_params: dict[str, object] | None = None,
    model_settings: dict[str, object] | None = None,
    clear_keys: set[str] | None = None,
    db_path: Path | None = None,
) -> bool:
    """Ensure `model_name`, `base_url`, and active Cheat Code model settings exist in Code Puppy's `config.db`."""
    if not model_name:
        return False
    path = db_path if db_path is not None else (Path.home() / ".code_puppy" / "config.db")
    if not path.is_file():
        return False
    has_updates = bool(base_url or custom_params or model_settings or clear_keys)
    try:
        from pydantic_ai_pax.config.settings_store import SettingsStore

        store = SettingsStore(path)
        store.add_model(name=model_name)
        if has_updates:
            existing = store.model_settings(model_name) or {}
            merged = _merge_model_settings_dict(existing, base_url, model_settings, custom_params, clear_keys)
            store.save_model_settings(model_name, merged)
        return True
    except Exception:  # noqa: BLE001 - fallback when pydantic_ai_pax isn't in this venv
        pass
    try:
        with sqlite3.connect(path, timeout=2.0) as con:
            con.execute("INSERT OR IGNORE INTO models (name) VALUES (?)", (model_name,))
            if has_updates:
                row = con.execute(
                    "SELECT settings_json FROM model_settings WHERE model = ?",
                    (model_name,),
                ).fetchone()
                existing = json.loads(row[0]) if (row and row[0]) else {}
                merged = _merge_model_settings_dict(existing, base_url, model_settings, custom_params, clear_keys)
                con.execute(
                    "INSERT INTO model_settings (model, settings_json) VALUES (?, ?) "
                    "ON CONFLICT(model) DO UPDATE SET settings_json = excluded.settings_json",
                    (model_name, json.dumps(merged)),
                )
            con.commit()
        return True
    except Exception:  # noqa: BLE001
        return False


def activate_cartridge_in_code_puppy(spec: CartridgeSpec, *, db_path: Path | None = None) -> tuple[bool, str]:
    """Register the cartridge's endpoint + full ROM Genie Cheat Code model settings in Code Puppy and activate."""
    model_name, base_url = cartridge_code_puppy_target(spec)
    if not model_name:
        return False, ""
    model_settings, clear_keys = _cartridge_model_settings(spec)
    _register_model_in_config_db(
        model_name,
        base_url,
        model_settings=model_settings,
        clear_keys=clear_keys,
        db_path=db_path,
    )
    switched = False
    try:
        from tanukura_bento.code_puppy.pax_plugin import dispatch_host_input

        switched = dispatch_host_input(f"/model {model_name}")
    except Exception:  # noqa: BLE001
        switched = False
    return switched, model_name


def _effective_role_for_cheat(role: CartridgeRole, spec: CartridgeSpec) -> CartridgeRole:
    """Overlay active ROM Genie Cheat Code model/context/concurrency/batch overrides onto a `CartridgeRole`."""
    cheat = spec.active_cheat
    if cheat is None or spec.application == "comfyui":
        return role
    s = cheat.settings_dict()
    if not s:
        return role

    prim_host = s.get("primary_host", "").strip().lower()
    sec_host = s.get("secondary_host", "").strip().lower()
    role_target = (role.target or "").strip().lower()
    is_primary = (spec.roles and role == spec.roles[0]) or (prim_host and role_target == prim_host)
    is_secondary = (len(spec.roles) > 1 and role == spec.roles[1]) or (sec_host and role_target == sec_host)

    updates: dict[str, object] = dict(role.__dict__)
    extras = dict(role.extra_params)

    if is_primary and s.get("primary_model"):
        updates["model"] = s["primary_model"].strip()
    elif is_secondary and s.get("secondary_model"):
        updates["model"] = s["secondary_model"].strip()

    if is_primary or (role.engine or "").strip().lower() == "lmstudio":
        raw_ctx = s.get("context_length", "").strip()
        if raw_ctx.isdigit() and int(raw_ctx) >= 4096:
            # Never force 128k context onto a 16GB RTX 5060 Ti executor when hybrid; only apply <=32k unless single-host
            ctx_val = int(raw_ctx)
            if (role.engine or "").strip().lower() == "lmstudio" and spec.workflow == "3-tier-hybrid":
                ctx_val = min(ctx_val, 32768)
            updates["context_length"] = ctx_val
        raw_max = s.get("max_tokens", "").strip()
        if raw_max.isdigit() and int(raw_max) > 0:
            updates["max_tokens"] = int(raw_max)
        raw_par = s.get("concurrency", "").strip()
        if raw_par.isdigit() and int(raw_par) >= 1:
            updates["concurrency"] = int(raw_par)
        raw_think = s.get("enable_thinking", "").strip().lower()
        if raw_think in ("true", "false", "1", "0", "on", "off"):
            updates["thinking"] = raw_think in ("true", "1", "on")
        raw_struct = s.get("structured_output", "").strip().lower()
        if raw_struct in ("true", "false", "1", "0", "on", "off"):
            updates["structured_output"] = raw_struct in ("true", "1", "on")
        raw_batch = s.get("eval_batch_size", "").strip()
        if raw_batch and raw_batch != "auto":
            extras["eval_batch_size"] = raw_batch

    updates["extra_params"] = tuple(extras.items())
    return CartridgeRole(**updates)  # type: ignore[arg-type]


def _tensor_repo_dir() -> Path | None:
    """Locate sibling `tanukura-tensor/` checkout directory if present."""
    for path in _tensor_toml_candidates():
        if path.is_file():
            return path.parent
    return None


def _active_workspace_dir() -> str:
    """Resolve the active Code Puppy workspace directory (Pax host workspace or CWD)."""
    try:
        from tanukura_bento.code_puppy import pax_plugin

        with pax_plugin._HOSTS_LOCK:
            for host, _ in pax_plugin._ACTIVE_PAX_HOSTS.values():
                ws = getattr(host, "workspace", None)
                if ws:
                    p = Path(str(ws))
                    if p.is_dir():
                        return str(p)
    except Exception:  # noqa: BLE001
        pass
    try:
        cwd = Path.cwd()
        if cwd.is_dir():
            return str(cwd)
    except OSError:
        pass
    return ""


def sync_bridge_repo(bridge_endpoint: str, repo_dir: str | None = None) -> str:
    """Inform the live `tanukura-tensor` bridge of the active workspace so Sparks compile real repos."""
    target = (repo_dir or _active_workspace_dir()).strip()
    if not target or not Path(target).is_dir():
        return ""
    tensor_dir = _tensor_repo_dir()
    if tensor_dir is not None:
        try:
            active_file = tensor_dir / "state" / "active_repo.txt"
            atomic_write_text(active_file, target, encoding="utf-8")
        except OSError:
            pass
    if bridge_endpoint:
        root = _api_root(bridge_endpoint)
        try:
            data = json.dumps({"repo": target}).encode("utf-8")
            req = urllib.request.Request(
                root + "/repo",
                data=data,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with _OPENER.open(req, timeout=1.0):
                pass
        except Exception:  # noqa: BLE001
            pass
    return target


def read_bridge_activity() -> tuple[str, str]:
    """Read the latest `(route_summary, compile_summary)` from `tanukura-tensor/state/activity.json`."""
    tensor_dir = _tensor_repo_dir()
    if tensor_dir is None:
        return "", ""
    act_file = tensor_dir / "state" / "activity.json"
    if not act_file.is_file():
        return "", ""
    try:
        data = json.loads(act_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", ""
    if not isinstance(data, dict):
        return "", ""
    route_entry = data.get("route") if isinstance(data.get("route"), dict) else {}
    comp_entry = data.get("compile") if isinstance(data.get("compile"), dict) else {}
    decision = str(route_entry.get("decision") or "").strip()
    if decision == "cluster-pack":
        route_str = "cluster-pack (Sparks → 5060 Ti)"
    elif decision == "sparks-analyze":
        route_str = "sparks-analyze (Sparks ⇄ 5060 Ti)"
    elif decision == "sparks-summarize":
        route_str = "sparks-summarize (Sparks ⇄ 5060 Ti)"
    elif decision == "memo":
        route_str = "memo (cached pack → 5060 Ti)"
    elif decision:
        route_str = f"{decision} (5060 Ti)"
    else:
        route_str = ""

    compile_str = ""
    if comp_entry:
        repo_name = str(comp_entry.get("repo") or "").strip()
        chunks = comp_entry.get("chunks")
        status = str(comp_entry.get("status") or "").strip()
        mode = str(comp_entry.get("mode") or "").strip()
        parts = [
            p
            for p in (
                repo_name,
                mode if mode else (f"{chunks} chunks" if chunks else ""),
                status if status and status != "ok" else "",
            )
            if p
        ]
        compile_str = " · ".join(parts)
    return route_str, compile_str


def read_bridge_perf() -> dict[str, object]:
    """Read live + average per-tier and overall Cart tok/s from `tanukura-tensor/state/activity.json`."""
    tensor_dir = _tensor_repo_dir()
    if tensor_dir is None:
        return {}
    act_file = tensor_dir / "state" / "activity.json"
    if not act_file.is_file():
        return {}
    try:
        data = json.loads(act_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    perf = data.get("perf") if isinstance(data, dict) else None
    return perf if isinstance(perf, dict) else {}


def reset_bridge_perf(bridge_endpoint: str) -> None:
    """Reset rolling Cart tok/s counters when booting a fresh cartridge."""
    if not bridge_endpoint:
        return
    root = _api_root(bridge_endpoint)
    try:
        req = urllib.request.Request(root + "/perf/reset", data=b"{}", method="POST")
        with _OPENER.open(req, timeout=0.8):
            pass
    except Exception:  # noqa: BLE001
        pass


def sync_deck_activity(deck: ConsoleDeckState | None) -> None:
    """Refresh live route/compile visibility on the `TENSOR` Console Deck (zero network I/O)."""
    if deck is None:
        return
    route_str, compile_str = read_bridge_activity()
    if route_str:
        deck.last_route = route_str
    if compile_str:
        deck.last_compile = compile_str


def _find_lms_exe() -> str | None:
    lms = shutil.which("lms")
    if lms:
        return lms
    cand = Path.home() / ".lmstudio" / "bin" / ("lms.exe" if os.name == "nt" else "lms")
    return str(cand) if cand.is_file() else None


def _ensure_lmstudio_server(timeout: float = 10.0) -> bool:
    """Best-effort `lms server start` when an LM Studio role is offline at cartridge boot."""
    lms = _find_lms_exe()
    if not lms:
        return False
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [lms, "server", "start"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            creationflags=creation,
        )
        return proc.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _load_tensor_toml_raw() -> dict[str, object]:
    for path in _tensor_toml_candidates():
        if not path.is_file():
            continue
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            continue
    return {}


def _resolve_catalog_model_key(raw: dict[str, object], wanted: str) -> str:
    """Resolve a served model name (e.g. `prism-ml/bonsai-27b`) to its `tensor.toml` model key if present."""
    w = (wanted or "").strip().lower()
    models = raw.get("models")
    if isinstance(models, dict):
        for key, entry in models.items():
            if str(key).lower() == w:
                return str(key)
            if isinstance(entry, dict):
                served = str(entry.get("served_name") or "").strip().lower()
                if served == w or (served and served.rsplit("/", 1)[-1] == w.rsplit("/", 1)[-1]):
                    return str(key)
    return wanted


def _lms_loaded_models(timeout: float = 5.0) -> list[dict[str, object]]:
    """Query `lms ps --json` to inspect live loaded LM Studio models (`parallel`, `contextLength`, `status`)."""
    lms = _find_lms_exe()
    if not lms:
        return []
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [lms, "ps", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            creationflags=creation,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        parsed = json.loads(proc.stdout)
        return [item for item in parsed if isinstance(item, dict)] if isinstance(parsed, list) else []
    except Exception:  # noqa: BLE001
        return []


def _find_lms_entry(wanted: str, entries: list[dict[str, object]]) -> dict[str, object] | None:
    w = (wanted or "").strip().lower()
    if not w:
        return entries[0] if entries else None
    w_short = w.rsplit("/", 1)[-1]
    for item in entries:
        for field in ("identifier", "modelKey", "path"):
            val = str(item.get(field) or "").strip().lower()
            if val and (val == w or val.rsplit("/", 1)[-1] == w_short):
                return item
    return None


def _ensure_lmstudio_model(
    role: CartridgeRole, *, reload_if_loaded: bool = False, timeout: float = 90.0
) -> tuple[bool, str]:
    """Load (or optimally tune-reload) `role.model` in LM Studio with `--gpu max`, `--parallel`, and `--context-length`."""
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    lms = _find_lms_exe()
    target_ctx = max(4096, int(role.context_length or 16384))
    target_par = max(1, int(role.concurrency or 1))

    if lms:
        if reload_if_loaded:
            try:
                subprocess.run(
                    [lms, "unload", role.model],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15.0,
                    check=False,
                    creationflags=creation,
                )
            except Exception:  # noqa: BLE001
                pass
        argv = [
            lms,
            "load",
            role.model,
            "--gpu",
            "max",
            "--context-length",
            str(target_ctx),
            "--parallel",
            str(target_par),
            "--identifier",
            role.model,
            "-y",
        ]
        if "mtp" in (role.model or "").lower():
            argv.append("--speculative-draft-mtp")
        try:
            proc = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
                creationflags=creation,
            )
            if proc.returncode == 0:
                return True, f"loaded {role.model} (ctx {target_ctx // 1024}k · par {target_par})"
        except Exception:  # noqa: BLE001
            pass

    cli = _find_tensor_cli()
    raw = _load_tensor_toml_raw()
    model_key = _resolve_catalog_model_key(raw, role.model)
    if cli and role.target:
        try:
            proc = subprocess.run(
                [
                    cli,
                    "load",
                    role.target,
                    model_key,
                    "--context-length",
                    str(target_ctx),
                    "--execute",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
                creationflags=creation,
            )
            if proc.returncode == 0:
                return True, f"loaded {role.model}"
        except Exception:  # noqa: BLE001
            pass
    return False, "lms load failed"


def _start_tensorfold_cluster(role: CartridgeRole) -> tuple[bool, str]:
    """Launch TensorFold TP2 on the Sparks head node via `[engines.tensorfold]` in `tensor.toml`."""
    raw = _load_tensor_toml_raw()
    engines = raw.get("engines") if isinstance(raw.get("engines"), dict) else {}
    tf_cfg = engines.get("tensorfold") if isinstance(engines, dict) else None
    targets = raw.get("targets") if isinstance(raw.get("targets"), dict) else {}

    head_ssh = ""
    start_cmd = ""
    timeout_s = 300.0
    if isinstance(tf_cfg, dict):
        head_name = str(tf_cfg.get("head") or "spark-a")
        start_cmd = str(tf_cfg.get("start_cmd") or "").strip()
        timeout_s = min(600.0, max(60.0, float(tf_cfg.get("ready_timeout_s") or 300.0)))
        head_entry = targets.get(head_name) if isinstance(targets, dict) else None
        if isinstance(head_entry, dict):
            head_ssh = str(head_entry.get("ssh") or "").strip()

    if not head_ssh or not start_cmd:
        return _run_tensor_cli_swap(role, timeout=timeout_s)

    ssh_bin = shutil.which("ssh")
    if not ssh_bin:
        return False, "ssh not found"
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [ssh_bin, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", head_ssh, start_cmd],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            creationflags=creation,
        )
        if proc.returncode == 0:
            return True, f"{role.model} live on {role.target}"
        lines = (proc.stderr or proc.stdout or "").strip().splitlines()
        return False, (lines[-1][:64] if lines else f"start.sh rc={proc.returncode}")
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[:64]


def _find_easel_repo() -> Path | None:
    """Locate sibling `tanukura-easel/` checkout next to `tanukura-bento-suite`."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        cand = parent / "tanukura-easel"
        if (cand / "easel.toml").is_file() or (cand / "scripts" / "comfyui.ps1").is_file():
            return cand
    return None


def _easel_comfyui_dir() -> Path | None:
    """Read `[comfyui] dir` from `tanukura-easel/easel.toml` (single source of truth)."""
    candidates: list[Path] = []
    env_cfg = (os.environ.get("TANUKURA_EASEL_CONFIG") or "").strip()
    if env_cfg:
        candidates.append(Path(env_cfg))
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidates.append(Path(local_app) / "Tanukura" / "easel" / "easel.toml")
    repo = _find_easel_repo()
    if repo is not None:
        candidates.append(repo / "easel.toml")
    for cfg_path in candidates:
        if not cfg_path.is_file():
            continue
        try:
            raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        c_dir = str((raw.get("comfyui") or {}).get("dir") or "").strip()
        if c_dir:
            p = Path(c_dir)
            if p.is_dir():
                return p
    return None


def _probe_comfyui(endpoint: str, *, timeout: float = 1.5) -> tuple[bool, dict[str, object]]:
    """Probe a ComfyUI instance via `GET /system_stats`."""
    if not endpoint:
        return False, {}
    root = endpoint.rstrip("/")
    try:
        with _OPENER.open(root + "/system_stats", timeout=timeout) as resp:
            if 200 <= getattr(resp, "status", 200) < 400:
                read_fn = getattr(resp, "read", None)
                if callable(read_fn):
                    try:
                        data = json.loads(read_fn().decode("utf-8", "replace"))
                        if isinstance(data, dict):
                            return True, data
                    except Exception:  # noqa: BLE001
                        pass
                return True, {}
    except Exception:  # noqa: BLE001
        pass
    return False, {}


def _unload_all_lmstudio(timeout: float = 15.0) -> bool:
    """Free RTX 5060 Ti VRAM held by LM Studio before booting the ComfyUI GPU worker."""
    lms = _find_lms_exe()
    if not lms:
        return False
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [lms, "unload", "--all"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            creationflags=creation,
        )
        return proc.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _free_comfyui_vram(endpoint: str, *, timeout: float = 3.0) -> None:
    """Ask a running ComfyUI worker to unload models and free CUDA memory before shutdown."""
    if not endpoint:
        return
    root = endpoint.rstrip("/")
    try:
        req = urllib.request.Request(
            root + "/free",
            data=json.dumps({"unload_models": True, "free_memory": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with _OPENER.open(req, timeout=timeout):
            pass
    except Exception:  # noqa: BLE001
        pass


def _run_easel_comfyui(command: str, easel_role: str, *, timeout: float = 120.0) -> tuple[bool, str]:
    """Start or stop a ComfyUI role (`server` or `worker`) via `tanukura-easel/scripts/comfyui.ps1`."""
    repo = _find_easel_repo()
    if repo is None:
        return False, "tanukura-easel repo not found"
    script = repo / "scripts" / "comfyui.ps1"
    if not script.is_file():
        return False, "comfyui.ps1 not found"
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if not ps:
        return False, "powershell not found"
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), command, "-Role", easel_role],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            creationflags=creation,
        )
        if proc.returncode == 0:
            return True, f"comfyui {easel_role} {command} ok"
        lines = (proc.stderr or proc.stdout or "").strip().splitlines()
        return False, (lines[-1][:64] if lines else f"comfyui.ps1 rc={proc.returncode}")
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[:64]


def _vault_model_roots() -> list[Path]:
    """Candidate shared model vaults (e.g. `F:\\MODELS`) checked alongside `<comfyui>/models`."""
    roots: list[Path] = []
    env_vault = (os.environ.get("TANUKURA_MODEL_VAULT") or "").strip()
    if env_vault:
        p = Path(env_vault)
        if p.is_dir():
            roots.append(p)
    default_vault = Path(r"F:\MODELS")
    if default_vault.is_dir() and default_vault not in roots:
        roots.append(default_vault)
    return roots


def verify_cheat_code_models(
    cheat: CheatCode | None,
    *,
    comfyui_dir: Path | None = None,
    vault_roots: list[Path] | None = None,
) -> tuple[int, int, list[str]]:
    """Verify every model declared by a ROM Genie `CheatCode` exists in `<comfyui>/models` or local Model Vault."""
    deps = resolve_effective_cheat_models(cheat, comfyui_dir=comfyui_dir)
    if cheat is None or not deps:
        return 0, 0, []
    root = comfyui_dir if comfyui_dir is not None else _easel_comfyui_dir()
    models_root = (root / "models") if root is not None else None
    vaults = vault_roots if vault_roots is not None else _vault_model_roots()

    # Build a recursive filename lookup across ComfyUI models, extra_model_paths.yaml, and shared vaults.
    inventory: set[str] = set()
    if root is not None:
        inventory.update(_walk_model_filenames(root / "models"))
        for extra_root in _extra_comfyui_model_roots(root):
            inventory.update(_walk_model_filenames(extra_root))
    for v_root in vaults:
        inventory.update(_walk_model_filenames(v_root))

    present = 0
    missing: list[str] = []
    for dep in deps:
        found = False
        if models_root is not None:
            cand = models_root / Path(dep.rel_path)
            if cand.is_file() and cand.stat().st_size > 0:
                found = True
        if not found and _model_dep_matches_inventory(dep.name, inventory):
            found = True
        if found:
            present += 1
        else:
            missing.append(dep.name)
    return present, len(deps), missing


def _spark_ssh_host(target_name: str) -> str:
    """Resolve `spark-a` / `spark-b` SSH hostname from `tensor.toml` (falling back to NVIDIA Sync aliases)."""
    raw = _load_tensor_toml_raw()
    targets = raw.get("targets") if isinstance(raw.get("targets"), dict) else {}
    entry = targets.get(target_name) if isinstance(targets, dict) else None
    if isinstance(entry, dict):
        ssh_val = str(entry.get("ssh") or "").strip()
        if ssh_val:
            return ssh_val
    return _DEFAULT_SPARK_SSH.get(target_name, "")


spark_ssh_host = _spark_ssh_host


def _probe_remote_host_models_sync(host: str, *, timeout: float = 8.0) -> tuple[bool, frozenset[str], str]:
    """Run a fast single SSH scan of model weights on a Spark (`~/easel/ComfyUI/models`, `~/models`, `~/ComfyUI/models`, `~/ComfyData/models`)."""
    ssh_target = _spark_ssh_host(host)
    ssh_bin = shutil.which("ssh")
    if not ssh_target or not ssh_bin:
        return False, frozenset(), "ssh target unconfigured"
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    cmd = (
        "find ~/easel/ComfyUI/models ~/ComfyUI/models ~/ComfyData/models ~/models ~/.cache/huggingface/hub "
        "-maxdepth 5 -type f \\( -name '*.safetensors' -o -name '*.ckpt' -o -name '*.gguf' -o -name '*.pt' -o -name '*.onnx' \\) "
        "2>/dev/null | xargs -r -n1 basename"
    )
    try:
        proc = subprocess.run(
            [ssh_bin, "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", ssh_target, cmd],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            creationflags=creation,
        )
        if proc.returncode != 0 and not proc.stdout.strip():
            err = (proc.stderr or "").strip().splitlines()
            return False, frozenset(), (err[-1][:48] if err else f"ssh rc={proc.returncode}")
        names = frozenset(line.strip().lower() for line in proc.stdout.splitlines() if line.strip())
        return True, names, f"{len(names)} files indexed"
    except Exception as exc:  # noqa: BLE001
        return False, frozenset(), str(exc)[:48]


def refresh_remote_host_models_async(hosts: tuple[str, ...] = ("spark-a", "spark-b"), *, force: bool = True) -> None:
    """Asynchronously refresh remote Spark model inventories off the UI thread (never pauses TUI)."""
    now = time.monotonic()
    to_scan: list[str] = []
    with _HOST_CACHE_LOCK:
        for host in hosts:
            if host in _HOST_REFRESH_INFLIGHT:
                continue
            cached = _HOST_MODEL_CACHE.get(host)
            if force or cached is None or (now - cached[0]) > _HOST_CACHE_TTL_S:
                _HOST_REFRESH_INFLIGHT.add(host)
                to_scan.append(host)
    if not to_scan:
        return

    def _worker() -> None:
        for host in to_scan:
            try:
                ok, names, note = _probe_remote_host_models_sync(host)
                with _HOST_CACHE_LOCK:
                    _HOST_MODEL_CACHE[host] = (time.monotonic(), ok, names, note)
            finally:
                with _HOST_CACHE_LOCK:
                    _HOST_REFRESH_INFLIGHT.discard(host)

    threading.Thread(target=_worker, name="tanukura-host-model-audit", daemon=True).start()


def refresh_remote_host_models_sync(hosts: tuple[str, ...] = ("spark-a", "spark-b")) -> None:
    """Synchronously refresh cached Spark model inventories (called off-UI after syncing models to Sparks)."""
    for host in hosts:
        if host == "spire-gpu":
            continue
        ok, names, note = _probe_remote_host_models_sync(host)
        with _HOST_CACHE_LOCK:
            _HOST_MODEL_CACHE[host] = (time.monotonic(), ok, names, note)


def _warm_remote_hosts_for_cheat(cheat: CheatCode | None) -> None:
    """Populate stale/missing remote Spark inventories synchronously (safe on background boot/hotswap threads)."""
    if cheat is None:
        return
    now = time.monotonic()
    stale: list[str] = []
    for host in cheat.placement.target_hosts:
        if host == "spire-gpu":
            continue
        with _HOST_CACHE_LOCK:
            entry = _HOST_MODEL_CACHE.get(host)
        if entry is None or (now - entry[0]) > _HOST_CACHE_TTL_S:
            stale.append(host)
    if stale:
        refresh_remote_host_models_sync(tuple(stale))


_WEIGHT_EXTS: tuple[str, ...] = (".safetensors", ".ckpt", ".gguf", ".pt", ".pth", ".bin", ".onnx")
_SKIP_WALK_DIRS: frozenset[str] = frozenset({".cache", ".git", "__pycache__", ".model-mapper-backups"})
_VARIANT_NOISE_RE = re.compile(
    r"^(?:v\d+(?:\.\d+)*|0\.\d+|preview\d*|beta\d*|alpha\d*|rc\d*|fp\d+|bf\d+|int\d+|q\d(?:_[a-z0-9]+)?|e\d+m\d+(?:fn)?|pruned|convrot|scaled|comfyui|official)$"
)
_TEMPLATE_DEPS_CACHE_LOCK = threading.Lock()
_TEMPLATE_DEPS_CACHE: dict[tuple[str, str], tuple[CheatModelDep, ...]] = {}
_TEMPLATE_JSON_INDEX_CACHE: dict[str, dict[str, Path]] = {}


def _index_local_comfyui_template_jsons(comfyui_dir: Path | None) -> dict[str, Path]:
    """Index `<comfyui>/venv/Lib/site-packages/comfyui_workflow_templates_*/templates/*.json` by stem."""
    if comfyui_dir is None:
        return {}
    key = str(comfyui_dir.resolve()).lower()
    with _TEMPLATE_DEPS_CACHE_LOCK:
        cached = _TEMPLATE_JSON_INDEX_CACHE.get(key)
    if cached is not None:
        return cached
    index: dict[str, Path] = {}
    sp_candidates = [
        comfyui_dir / "venv" / "Lib" / "site-packages",
        comfyui_dir / ".venv" / "Lib" / "site-packages",
    ]
    for sp in sp_candidates:
        if not sp.is_dir():
            continue
        for pkg in sorted(sp.glob("comfyui_workflow_templates_*")):
            if "media" in pkg.name.lower():
                continue
            tdir = pkg / "templates"
            if not tdir.is_dir():
                continue
            for jf in tdir.glob("*.json"):
                stem = jf.stem.lower()
                if stem not in index:
                    index[stem] = jf
    with _TEMPLATE_DEPS_CACHE_LOCK:
        _TEMPLATE_JSON_INDEX_CACHE[key] = index
    return index


def _extract_models_from_template_obj(obj: object, out: list[CheatModelDep], seen: set[str]) -> None:
    """Recursively extract ComfyUI `properties.models` entries (including `definitions.subgraphs`)."""
    if isinstance(obj, dict):
        props = obj.get("properties")
        if isinstance(props, dict):
            models = props.get("models")
            if isinstance(models, list):
                for m in models:
                    if not isinstance(m, dict):
                        continue
                    name = str(m.get("name") or "").strip()
                    if not name:
                        continue
                    k = name.lower()
                    if k in seen:
                        continue
                    seen.add(k)
                    directory = str(m.get("directory") or "diffusion_models").strip() or "diffusion_models"
                    url = str(m.get("url") or "").strip()
                    out.append(CheatModelDep(name=name, directory=directory, url=url))
        for val in obj.values():
            _extract_models_from_template_obj(val, out, seen)
    elif isinstance(obj, list):
        for item in obj:
            _extract_models_from_template_obj(item, out, seen)


def resolve_effective_cheat_models(
    cheat: CheatCode | None,
    *,
    comfyui_dir: Path | None = None,
) -> tuple[CheatModelDep, ...]:
    """Return the complete holistic `CheatModelDep` manifest for `cheat`.

    Merges static `cheat.models` with EVERY `properties.models` entry declared inside the local
    ComfyUI template JSON (including `definitions.subgraphs[]`), filling missing download URLs and
    appending any template-declared weights missing from static catalog metadata (e.g. `MoGe` /
    `Pixal3D` in TRELLIS.2).
    """
    if cheat is None:
        return ()
    has_concrete = bool(cheat.models and any("." in (m.name or "") for m in cheat.models))
    tid = (cheat.template_id or "").strip().lower()
    if not tid:
        return cheat.models
    root = comfyui_dir if comfyui_dir is not None else _easel_comfyui_dir()
    if root is None:
        return cheat.models
    cache_key = (str(root.resolve()).lower(), tid)
    with _TEMPLATE_DEPS_CACHE_LOCK:
        cached = _TEMPLATE_DEPS_CACHE.get(cache_key)
    if cached is None:
        jpath = _index_local_comfyui_template_jsons(root).get(tid)
        extracted: list[CheatModelDep] = []
        if jpath is not None and jpath.is_file():
            try:
                raw = json.loads(jpath.read_text(encoding="utf-8", errors="replace"))
                _extract_models_from_template_obj(raw, extracted, set())
            except (OSError, ValueError):
                extracted = []
        cached = tuple(extracted)
        with _TEMPLATE_DEPS_CACHE_LOCK:
            _TEMPLATE_DEPS_CACHE[cache_key] = cached

    if not has_concrete:
        return cached if cached else cheat.models
    if not cached:
        return cheat.models

    # The local template JSON (`properties.models` across top-level + subgraphs) is the authoritative
    # source of truth for real filenames and download URLs. Inherit estimated `size_gb` from any
    # matching catalog entries without keeping stale catalog placeholder filenames absent from the JSON.
    cat_by_name = {m.name.lower(): m for m in cheat.models}
    authoritative: list[CheatModelDep] = []
    seen: set[str] = set()
    for tpl in cached:
        key = tpl.name.lower()
        if key in seen:
            continue
        seen.add(key)
        cat = cat_by_name.get(key)
        authoritative.append(
            CheatModelDep(
                name=tpl.name,
                directory=tpl.directory or (cat.directory if cat else "diffusion_models"),
                url=tpl.url or (cat.url if cat else ""),
                size_gb=(cat.size_gb if cat and cat.size_gb > 0 else tpl.size_gb),
            )
        )
    return tuple(authoritative)


def _walk_model_filenames(root: Path, *, max_depth: int = 5) -> set[str]:
    """Collect lowercase non-empty filenames recursively under `root` (bounded depth, skips caches)."""
    names: set[str] = set()
    if not root.is_dir():
        return names
    base_depth = len(root.parts)
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            cur = Path(dirpath)
            depth = len(cur.parts) - base_depth
            dirnames[:] = [d for d in dirnames if d not in _SKIP_WALK_DIRS and not d.startswith(".")]
            if depth >= max_depth:
                dirnames.clear()
            for fname in filenames:
                low = fname.lower()
                if not low.endswith(_WEIGHT_EXTS):
                    continue
                try:
                    if (cur / fname).stat().st_size > 0:
                        names.add(low)
                except OSError:
                    continue
    except OSError:
        pass
    return names


def _extra_comfyui_model_roots(comfyui_dir: Path | None) -> list[Path]:
    """Read any configured paths from `<comfyui>/extra_model_paths.yaml` using stdlib only."""
    if comfyui_dir is None:
        return []
    yaml_path = comfyui_dir / "extra_model_paths.yaml"
    if not yaml_path.is_file():
        return []
    roots: list[Path] = []
    base: Path | None = None
    try:
        for raw_line in yaml_path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = raw_line.split("#", 1)[0].strip()
            if not stripped or ":" not in stripped:
                continue
            key, val = stripped.split(":", 1)
            key = key.strip().lower()
            val = val.strip().strip("\"'")
            if not val:
                continue
            if key == "base_path":
                cand = Path(val)
                base = cand
                if cand.is_dir() and cand not in roots:
                    roots.append(cand)
            elif key != "is_default":
                cand = Path(val)
                if not cand.is_absolute() and base is not None:
                    cand = base / cand
                if cand.is_dir() and cand not in roots:
                    roots.append(cand)
    except OSError:
        pass
    return roots


def _core_weight_tokens(filename: str) -> tuple[str, ...]:
    """Extract stable model-identity tokens from a weight filename, stripping version/quant suffixes."""
    low = Path(filename.strip()).name.lower()
    stem = low
    for ext in _WEIGHT_EXTS:
        if stem.endswith(ext):
            stem = stem[: -len(ext)]
            break
    else:
        return ()
    parts = [tok for tok in re.split(r"[\s_\-]+", stem) if tok]
    return tuple(tok for tok in parts if not _VARIANT_NOISE_RE.match(tok))


def _model_dep_matches_inventory(dep_name: str, inventory: set[str] | frozenset[str]) -> bool:
    """True when exact filename, family index name, or compatible revision/quant variant is present."""
    needle = dep_name.strip().lower()
    if not needle:
        return True
    if needle in inventory:
        return True
    # High-level template index entries sometimes list family names (e.g. "Z-Image-Turbo"); match normalized stem.
    if "." not in needle:
        norm = needle.replace(" ", "_").replace("-", "_")
        tokens = [t for t in norm.split("_") if len(t) >= 2]
        if tokens and any(all(tok in fn.replace("-", "_") for tok in tokens[:2]) for fn in inventory):
            return True
        return False
    # Exact-family revision/precision match (e.g. `anima-base-v1.0.safetensors` <-> `anima-preview3-base.safetensors`).
    core = _core_weight_tokens(needle)
    if len(core) >= 2:
        core_set = set(core)
        for fn in inventory:
            cand_core = _core_weight_tokens(fn)
            if len(cand_core) >= 2 and set(cand_core) == core_set:
                return True
    return False


def model_deps_for_host_under_placement(
    cheat: CheatCode,
    host: str,
    *,
    comfyui_dir: Path | None = None,
) -> list[CheatModelDep]:
    """Determine which of `cheat`'s effective `CheatModelDep` entries belong on `host` according to `cheat.placement`."""
    deps = resolve_effective_cheat_models(cheat, comfyui_dir=comfyui_dir)
    plc = cheat.placement
    if plc.mode in ("local-5060ti", "spark-a", "spark-b", "sparks-tp"):
        return [m for m in deps if m.name]

    assigned: list[CheatModelDep] = []
    for dep in deps:
        d = dep.directory.lower()
        if d.startswith("llm"):
            owner = plc.diffusion_host
        elif d in ("text_encoders", "clip", "clip_vision"):
            owner = plc.encoder_host
        elif d in ("vae", "background_removal", "controlnet", "upscale_models", "geometry_estimation"):
            owner = plc.aux_host
        else:
            owner = plc.diffusion_host
        if owner == host or (owner == "spark-tp2" and host in ("spark-a", "spark-b")):
            assigned.append(dep)
    return assigned


def _models_for_host_under_placement(
    cheat: CheatCode,
    host: str,
    *,
    comfyui_dir: Path | None = None,
) -> list[str]:
    """Determine which of `cheat`'s effective model deps belong on `host` according to `cheat.placement`."""
    return [m.name for m in model_deps_for_host_under_placement(cheat, host, comfyui_dir=comfyui_dir)]


def _served_models_for_host(spec: CartridgeSpec, host: str) -> tuple[str, ...]:
    """Return cached live served LLM model IDs on endpoints backing `host` (never blocks TUI)."""
    now = time.monotonic()
    served_all: list[str] = []
    endpoints_to_check: list[tuple[str, str]] = []
    for role in spec.roles:
        eng = (role.engine or "").strip().lower()
        if eng not in ("tensorfold", "vllm", "lmstudio") or not role.endpoint:
            continue
        target = (role.target or "").strip().lower()
        matches_host = (
            target == host
            or (target == "spark-tp2" and host in ("spark-a", "spark-b"))
            or (not target and host == "spire-gpu" and eng == "lmstudio")
        )
        if matches_host:
            pair = (role.endpoint.strip(), eng)
            if pair not in endpoints_to_check:
                endpoints_to_check.append(pair)
    if not endpoints_to_check and spec.application != "comfyui":
        ep = _endpoint_for_host(spec, host)
        if ep:
            eng = "lmstudio" if host == "spire-gpu" else "tensorfold"
            endpoints_to_check.append((ep, eng))
    for ep, eng in endpoints_to_check:
        key = (ep, eng)
        with _HOST_CACHE_LOCK:
            cached = _SERVED_CACHE.get(key)
        if cached is not None and (now - cached[0]) <= _SERVED_CACHE_TTL_S:
            ok, models = cached[1], cached[2]
        else:
            ok, found = _probe_served_models(ep, engine=eng, timeout=0.6)
            models = tuple(found)
            with _HOST_CACHE_LOCK:
                _SERVED_CACHE[key] = (now, ok, models)
        if ok and models:
            served_all.extend(models)
    return tuple(served_all)


def audit_cheat_models_across_hosts(
    spec: CartridgeSpec,
    cheat: CheatCode | None = None,
    *,
    comfyui_dir: Path | None = None,
    vault_roots: list[Path] | None = None,
    remote_inventories: dict[str, tuple[bool, frozenset[str], str]] | None = None,
) -> tuple[HostModelAudit, ...]:
    """Audit required models across EVERY VRAM host assigned by `cheat.placement` (`5060 Ti`, `spark-a`, `spark-b`).

    Never blocks the TUI: reads local `<comfyui>/models` + `F:\\MODELS` fast, recognizes live served
    LLM models on `tensorfold`/`vllm`/`lmstudio` endpoints, and uses cached Spark inventories.
    """
    active = cheat if cheat is not None else spec.active_cheat
    if active is None:
        return ()

    audits: list[HostModelAudit] = []
    stale_remote: list[str] = []
    now = time.monotonic()

    for host in active.placement.target_hosts:
        needed = _models_for_host_under_placement(active, host, comfyui_dir=comfyui_dir)
        if not needed:
            audits.append(HostModelAudit(host=host, present=0, total=0, missing=(), reachable=True))
            continue

        # If an LLM inference endpoint for this host is already serving the model live, satisfy it immediately!
        live_served = _served_models_for_host(spec, host) if remote_inventories is None else ()
        if live_served:
            still_needed = [n for n in needed if not _model_matches(n, list(live_served))]
            if not still_needed:
                audits.append(
                    HostModelAudit(
                        host=host,
                        present=len(needed),
                        total=len(needed),
                        missing=(),
                        reachable=True,
                        note=f"live: {live_served[0]}",
                    )
                )
                continue

        if host == "spire-gpu":
            if spec.application == "unsloth":
                from tanukura_bento.code_puppy.model_pipeline import find_hf_model_dir_in_vault, resolve_vault_root

                v_roots = vault_roots if vault_roots is not None else [resolve_vault_root()]
                missing_hf = tuple(
                    n for n in needed if not any(find_hf_model_dir_in_vault(n, vr) is not None for vr in v_roots)
                )
                audits.append(
                    HostModelAudit(
                        host=host,
                        present=len(needed) - len(missing_hf),
                        total=len(needed),
                        missing=missing_hf,
                        reachable=True,
                        note="central HF vault",
                    )
                )
                continue
            # Build local inventory recursively across `<comfyui>/models`, `extra_model_paths.yaml`, and vaults (`F:\MODELS`).
            root = comfyui_dir if comfyui_dir is not None else _easel_comfyui_dir()
            local_names: set[str] = set()
            if root is not None:
                local_names.update(_walk_model_filenames(root / "models"))
                for extra_root in _extra_comfyui_model_roots(root):
                    local_names.update(_walk_model_filenames(extra_root))
            for v_root in (vault_roots if vault_roots is not None else _vault_model_roots()):
                local_names.update(_walk_model_filenames(v_root))
            missing = tuple(n for n in needed if not _model_dep_matches_inventory(n, local_names))
            audits.append(
                HostModelAudit(
                    host=host,
                    present=len(needed) - len(missing),
                    total=len(needed),
                    missing=missing,
                    reachable=True,
                )
            )
        else:
            if remote_inventories is not None and host in remote_inventories:
                reachable, inv, note = remote_inventories[host]
            else:
                with _HOST_CACHE_LOCK:
                    entry = _HOST_MODEL_CACHE.get(host)
                if entry is None:
                    stale_remote.append(host)
                    audits.append(
                        HostModelAudit(
                            host=host,
                            present=0,
                            total=len(needed),
                            missing=(),
                            reachable=True,
                            note="scanning…",
                        )
                    )
                    continue
                ts, reachable, inv, note = entry
                if (now - ts) > _HOST_CACHE_TTL_S:
                    stale_remote.append(host)
            if not reachable:
                audits.append(
                    HostModelAudit(
                        host=host,
                        present=0,
                        total=len(needed),
                        missing=tuple(needed),
                        reachable=False,
                        note=note,
                    )
                )
            else:
                missing = tuple(n for n in needed if not _model_dep_matches_inventory(n, inv))
                audits.append(
                    HostModelAudit(
                        host=host,
                        present=len(needed) - len(missing),
                        total=len(needed),
                        missing=missing,
                        reachable=True,
                        note=note,
                    )
                )

    if stale_remote and remote_inventories is None:
        refresh_remote_host_models_async(tuple(stale_remote), force=False)
    return tuple(audits)


def stage_active_cheat_code(
    spec: CartridgeSpec,
    cheat: CheatCode | None = None,
    *,
    manifest_path: Path | None = None,
    comfyui_dir: Path | None = None,
    remote_inventories: dict[str, tuple[bool, frozenset[str], str]] | None = None,
) -> dict[str, object]:
    """Persist the active Cartridge + ROM Genie Cheat Code + multi-host Spark/5060 Ti placement + local API/MCP contract."""
    active = cheat if cheat is not None else spec.active_cheat
    audits = audit_cheat_models_across_hosts(
        spec,
        active,
        comfyui_dir=comfyui_dir,
        remote_inventories=remote_inventories,
    )
    present = sum(a.present for a in audits)
    total = sum(a.total for a in audits)
    missing: list[str] = []
    warnings: list[str] = []
    for a in audits:
        for m in a.missing:
            if m not in missing:
                missing.append(m)
        if a.has_warning:
            warnings.append(a.summary_line())

    missing_custom_nodes: list[str] = []
    if active is not None and active.custom_nodes and spec.application == "comfyui":
        c_dir = comfyui_dir if comfyui_dir is not None else _easel_comfyui_dir()
        cn_root = (c_dir / "custom_nodes") if c_dir is not None else None
        existing_cn = {p.name.lower() for p in cn_root.iterdir()} if (cn_root and cn_root.is_dir()) else set()
        for pkg in active.custom_nodes:
            if pkg.lower() not in existing_cn:
                missing_custom_nodes.append(pkg)

    payload: dict[str, object] = {
        "cart_id": spec.cart_id,
        "cart_name": spec.name,
        "workflow": spec.workflow,
        "application": spec.application,
        "cheat_code": None,
        "models_present": present,
        "models_total": total,
        "missing_models": missing,
        "missing_custom_nodes": missing_custom_nodes,
        "warnings": warnings,
        "host_audits": [
            {
                "host": a.host,
                "reachable": a.reachable,
                "present": a.present,
                "total": a.total,
                "missing": list(a.missing),
                "warning": a.summary_line() if a.has_warning else "",
            }
            for a in audits
        ],
        "host_endpoints": dict(_HOST_COMFY_ENDPOINTS),
    }
    if active is not None:
        ai = active.agent_interface
        plc = active.placement
        payload["cheat_code"] = {
            "code": active.code,
            "name": active.name,
            "group": active.group,
            "template_id": active.template_id,
            "template_url": active.template_url,
            "description": active.description,
            "size_gb": active.size_gb,
            "models": [
                {"name": m.name, "directory": m.directory, "rel_path": m.rel_path, "url": m.url, "size_gb": m.size_gb}
                for m in active.models
            ],
            "custom_nodes": list(active.custom_nodes),
            "node_types": list(active.node_types),
            "node_count": active.node_count,
            "link_count": active.link_count,
            "min_app_version": active.min_app_version,
            "settings": dict(active.settings),
            "placement": {
                "mode": plc.mode,
                "label": plc.label,
                "diffusion_host": plc.diffusion_host,
                "encoder_host": plc.encoder_host,
                "aux_host": plc.aux_host,
                "target_hosts": list(plc.target_hosts),
                "role_map": plc.role_map_summary(),
                "spark_env_vars": plc.spark_env_vars(),
                "spark_cli_flags": list(plc.spark_cli_flags()),
            },
            "agent_interface": {
                "protocol": ai.protocol,
                "scope": ai.scope,
                "api_base": ai.api_base,
                "endpoints": list(ai.endpoints),
                "mcp_command": ai.mcp_command,
                "mcp_url": ai.mcp_url,
                "auth_mode": ai.auth_mode,
                "callers": ai.callers,
                "docs": list(ai.docs),
            },
        }

    dest = manifest_path if manifest_path is not None else active_cheat_manifest_path()
    try:
        atomic_write_text(dest, json.dumps(payload, indent=2), encoding="utf-8")
    except OSError:
        pass
    return payload


def _verify_comfyui_models(
    role: CartridgeRole,
    *,
    spec: CartridgeSpec | None = None,
    comfyui_dir: Path | None = None,
) -> tuple[int, int, list[str]]:
    """Verify required models for the active ROM Genie Cheat Code (or role `required_models` fallback)."""
    if spec is not None and spec.active_cheat is not None and spec.active_cheat.models:
        return verify_cheat_code_models(spec.active_cheat, comfyui_dir=comfyui_dir)
    extras = dict(role.extra_params)
    req_raw = extras.get("required_models", "")
    required = [m.strip() for m in req_raw.split(",") if m.strip()]
    if not required:
        return 0, 0, []
    root = comfyui_dir if comfyui_dir is not None else _easel_comfyui_dir()
    if root is None:
        return 0, len(required), required
    models_root = root / "models"
    missing: list[str] = []
    present = 0
    for rel in required:
        p = models_root / Path(rel)
        if p.is_file() and p.stat().st_size > 0:
            present += 1
        else:
            missing.append(Path(rel).name)
    return present, len(required), missing


def _run_tensor_cli_swap(role: CartridgeRole, *, timeout: float = 300.0) -> tuple[bool, str]:
    """Launch a remote model on Sparks via `tanukura-tensor swap <target> <model> --execute`."""
    cli = _find_tensor_cli()
    if not cli:
        return False, "tanukura-tensor CLI not found"
    raw = _load_tensor_toml_raw()
    model_key = _resolve_catalog_model_key(raw, role.model)
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [
                cli,
                "swap",
                role.target,
                model_key,
                "--context-length",
                str(max(4096, int(role.context_length or 32768))),
                "--execute",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            creationflags=creation,
            env={**os.environ, "PYTHONUTF8": "1"},
        )
        if proc.returncode == 0:
            return True, f"{role.model} live on {role.target}"
        lines = (proc.stderr or proc.stdout or "").strip().splitlines()
        return False, (lines[-1][:64] if lines else f"swap rc={proc.returncode}")
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[:64]


def preboot_provision_role(
    role: CartridgeRole,
    spec: CartridgeSpec,
    deck: ConsoleDeckState | None = None,
) -> tuple[bool, str]:
    """Pre-boot health check + real provisioning for one Cartridge role.

    - If the endpoint is already reachable AND serving `role.model`, leaves it warm and returns immediately.
    - If offline (or missing `role.model`), actually launches the engine & loads the blasted model:
      - `lmstudio`: `lms server start` + `tanukura-tensor load` / `lms load`
      - `tensorfold`: SSH head `start_cmd` (`~/dsv41/start.sh`) to bring up both Sparks in TP2
      - `vllm`: `tanukura-tensor swap <target> <model> --execute`
    """
    if not role.endpoint:
        return False, "no endpoint configured"

    role = _effective_role_for_cheat(role, spec)
    eng = role.engine.strip().lower()
    role_extras = dict(role.extra_params)

    if role_extras.get("read_only_inference", "").strip().lower() == "true":
        return True, f"{role.role} standby (read-only)"

    def _status(msg: str) -> None:
        if deck is not None and deck.inserted is not None and deck.inserted.cart_id == spec.cart_id:
            deck.set_boot_result(False, "ready", msg)

    if eng == "unsloth":
        from tanukura_bento.code_puppy.model_pipeline import find_hf_model_dir_in_vault, resolve_vault_root
        from tanukura_bento.code_puppy.unsloth_bridge import detect_unsloth_runtime

        _status("PRE-BOOT · checking Unsloth Linux GPU runtime & central Model Vault…")
        rt = detect_unsloth_runtime()
        cheat = spec.active_cheat
        base_m = (cheat.setting("base_model", "") if cheat is not None else "") or role.model
        hf_dir = find_hf_model_dir_in_vault(base_m, resolve_vault_root()) if base_m else None
        model_note = f"{base_m} in vault" if hf_dir is not None else f"missing {base_m}"
        if rt.get("ready"):
            return True, f"unsloth ready · {model_note}"
        return True, f"needs setup (/t unsloth setup --yes) · {model_note}"

    if eng == "forma":
        extras = dict(role.extra_params)
        cli_bin = extras.get("cli_bin", "")
        if cli_bin and Path(cli_bin).is_file():
            return True, "forma native CLI + MCP ready"
        up, _ = _probe_served_models(role.endpoint, engine="forma", timeout=1.0)
        return (True, "forma-server live") if up else (True, "forma CPU/MCP ready")

    if eng == "comfyui":
        extras = dict(role.extra_params)
        easel_role = (extras.get("easel_role") or role.role or "server").strip().lower()
        if easel_role not in ("server", "worker"):
            easel_role = "worker" if "8189" in role.endpoint else "server"
        if extras.get("unload_local_llm", "").lower() == "true":
            _status("PRE-BOOT · freeing RTX 5060 Ti VRAM (unloading local LLM)…")
            _unload_all_lmstudio()

        up, _stats = _probe_comfyui(role.endpoint, timeout=1.5)
        if not up:
            _status(f"PRE-BOOT · launching ComfyUI {easel_role} ({role.endpoint})…")
            ok_launch, note_launch = _run_easel_comfyui("start", easel_role)
            up, _stats = _probe_comfyui(role.endpoint, timeout=3.0)
            if not up:
                return False, note_launch or f"comfyui {easel_role} unreachable"

        present, total, missing = _verify_comfyui_models(role, spec=spec)
        cheat = spec.active_cheat
        cheat_tag = f" · {cheat.code}" if cheat is not None else ""
        if total > 0:
            if missing:
                return True, f"{present}/{total} models (missing: {missing[0]}){cheat_tag}"
            return True, f"{present}/{total} models{cheat_tag}"
        return True, f"comfyui {easel_role} live{cheat_tag}"

    reachable, served = _probe_served_models(role.endpoint, engine=eng, timeout=1.5)

    if reachable and _model_matches(role.model, served):
        # For LM Studio, verify live `--parallel` matches the cartridge's concurrency (e.g. par=1 for
        # zero-stutter ITL on RTX 5060 Ti). If idle and suboptimal, self-tune automatically!
        if eng == "lmstudio":
            loaded = _find_lms_entry(role.model, _lms_loaded_models())
            want_par = max(1, int(role.concurrency or 1))
            want_ctx = max(4096, int(role.context_length or 16384))
            if loaded is not None and str(loaded.get("status") or "").lower() == "idle":
                cur_par = int(loaded.get("parallel") or want_par)
                cur_ctx = int(loaded.get("contextLength") or want_ctx)
                if cur_par != want_par or cur_ctx != want_ctx:
                    tuned_role = CartridgeRole(**{**role.__dict__, "context_length": want_ctx, "concurrency": want_par})
                    _status(f"PRE-BOOT · tuning {role.model} (par {want_par} · ctx {want_ctx // 1024}k)…")
                    ok_tune, note_tune = _ensure_lmstudio_model(tuned_role, reload_if_loaded=True)
                    if ok_tune:
                        return True, note_tune
        return True, "already warm"

    if eng == "lmstudio":
        if not reachable:
            _status(f"PRE-BOOT · starting LM Studio for {role.model}…")
            _ensure_lmstudio_server()
            reachable, served = _probe_served_models(role.endpoint, engine=eng, timeout=2.0)
        if reachable and _model_matches(role.model, served):
            return True, "lmstudio started"
        if reachable:
            _status(f"PRE-BOOT · loading {role.model} on {role.target or 'local GPU'}…")
            ok_load, note = _ensure_lmstudio_model(role)
            reachable, served = _probe_served_models(role.endpoint, engine=eng, timeout=2.5)
            if reachable and _model_matches(role.model, served):
                return True, note
            return reachable, note
        return False, "LM Studio unreachable"

    # Remote cluster roles (`tensorfold` / `vllm`):
    # If a *different* model is currently warm and the cartridge explicitly guards warm clusters, don't stomp it.
    if reachable and served and not _model_matches(role.model, served) and spec.safety.preserve_warm_cluster:
        return False, f"warm cluster serving {served[0]} (guard on)"

    if eng == "tensorfold":
        _status(f"PRE-BOOT · launching {role.model} TP on {role.target or 'sparks'}…")
        ok_start, note = _start_tensorfold_cluster(role)
        reachable, served = _probe_served_models(role.endpoint, engine=eng, timeout=3.0)
        if reachable and (not role.model or _model_matches(role.model, served) or ok_start):
            return True, note
        return False, note

    if eng == "vllm":
        _status(f"PRE-BOOT · launching {role.model} on {role.target or 'cluster'} (vllm)…")
        ok_swap, note = _run_tensor_cli_swap(role)
        reachable, served = _probe_served_models(role.endpoint, engine=eng, timeout=3.0)
        if reachable and (not role.model or _model_matches(role.model, served) or ok_swap):
            return True, note
        return False, note

    return reachable, "endpoint reachable" if reachable else "endpoint unreachable"


def _run_tensor_services(*subargs: str, timeout: float = 15.0) -> tuple[bool, str]:
    cli = _find_tensor_cli()
    if not cli:
        return False, "tanukura-tensor CLI not found"
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [cli, "services", *subargs],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            creationflags=creation,
            env={**os.environ, "PYTHONUTF8": "1"},
        )
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)
    out = (proc.stdout or proc.stderr or "").strip().splitlines()
    summary = out[-1][:64] if out else f"services {' '.join(subargs)} rc={proc.returncode}"
    return proc.returncode == 0, summary


def boot_cartridge_async(spec: CartridgeSpec, deck: ConsoleDeckState) -> None:
    """Real live pre-boot check + auto-launch + boot on a serialized daemon thread (never blocks UI)."""

    def _worker() -> None:
        with _SERVICE_LOCK:
            if deck.inserted is None or deck.inserted.cart_id != spec.cart_id:
                return  # cartridge was ejected or swapped while waiting for prior shutdown

            deck.set_boot_result(False, "ready", f"PRE-BOOT · verifying {spec.name} stack…")

            # 1. Pre-boot health check + auto-provision EVERY role declared in the cartridge!
            #    If Sparks TP or LM Studio is offline / missing its blasted model, actually launch it.
            role_checks: list[tuple[str, bool, str]] = []
            for role in spec.roles:
                if deck.inserted is None or deck.inserted.cart_id != spec.cart_id:
                    return
                if role.endpoint:
                    ok, note = preboot_provision_role(role, spec, deck)
                    role_checks.append((role.target or role.role, ok, note))

            if deck.inserted is None or deck.inserted.cart_id != spec.cart_id:
                return

            # 2. Ensure local bridge/status services in client-lease (`--heal`, NOT `--persistent`) mode
            #    so stale bridge PIDs are replaced AND idle shutdown reaps them automatically if Puppy exits.
            svc_ok = True
            svc_note = ""
            if spec.workflow == "3-tier-hybrid":
                deck.set_boot_result(False, "ready", f"PRE-BOOT · starting/healing bridge for {spec.name}…")
                svc_ok, svc_note = _run_tensor_services("ensure", "--heal")

            bridge_ok = True
            if spec.workflow == "3-tier-hybrid" and spec.router.bridge_endpoint:
                bridge_ok = _probe_endpoint(spec.router.bridge_endpoint, engine="bridge")
                if not bridge_ok and svc_ok:
                    bridge_ok = _probe_endpoint(spec.router.bridge_endpoint, engine="bridge", timeout=1.5)

            if deck.inserted is None or deck.inserted.cart_id != spec.cart_id:
                return

            alive = [name for name, ok, _ in role_checks if ok]
            dead = [(name, note) for name, ok, note in role_checks if not ok]

            # 3. Stage the active ROM Genie Cheat Code + multi-host VRAM audit + local API/MCP contract.
            _warm_remote_hosts_for_cheat(spec.active_cheat)
            staged = stage_active_cheat_code(spec, spec.active_cheat)
            raw_warns = staged.get("warnings")
            deck.host_warnings = tuple(str(w) for w in raw_warns) if isinstance(raw_warns, list) else ()
            if spec.application in ("comfyui", "unsloth") and spec.active_cheat is not None:
                deck.check_active_manifest(spec=spec, cheat=spec.active_cheat, force=False)

            # 4. Sync active workspace repo to the Bridge + reset stale Cart/stream counters + route Code Puppy.
            try:
                from tanukura_bento.code_puppy.telemetry import reset_stream_metrics

                reset_stream_metrics()
            except Exception:  # noqa: BLE001
                pass
            is_comfy = spec.application == "comfyui"
            is_app_cart = spec.application in ("comfyui", "unsloth")
            if spec.workflow == "3-tier-hybrid" and bridge_ok:
                sync_bridge_repo(spec.router.bridge_endpoint)
                activate_cartridge_in_code_puppy(spec)
            elif spec.workflow != "3-tier-hybrid" and not is_app_cart and alive:
                activate_cartridge_in_code_puppy(spec)

            if role_checks and not dead and bridge_ok:
                if is_comfy:
                    model_note = next((n for _, ok, n in role_checks if ok and "models" in n), "")
                    suffix = f" · {model_note}" if model_note else ""
                    deck.set_boot_result(True, "ok", f"{spec.name} ONLINE · :8188 + :8189{suffix}")
                elif spec.application == "unsloth":
                    trainer_note = next((n for _, ok, n in role_checks if ok and n), "ready")
                    lvl = "warn" if ("needs setup" in trainer_note or "missing " in trainer_note) else "ok"
                    deck.set_boot_result(True, lvl, f"{spec.name} ONLINE · {trainer_note}")
                else:
                    deck.set_boot_result(True, "ok", f"{spec.name} ONLINE · {' + '.join(alive)}")
            elif (spec.workflow == "3-tier-hybrid" and bridge_ok) or (spec.workflow != "3-tier-hybrid" and alive):
                dead_str = ", ".join(f"{n} ({m})" if m else n for n, m in dead)
                miss = f" · waiting: {dead_str}" if dead_str else (f" · {svc_note}" if svc_note and not svc_ok else "")
                deck.set_boot_result(True, "warn", f"{spec.name} ONLINE (degraded){miss}")
            else:
                dead_str = ", ".join(f"{n} ({m})" if m else n for n, m in dead)
                reason = svc_note or (f"failed: {dead_str}" if dead_str else "bridge not reachable")
                deck.set_boot_result(False, "crit", f"{spec.name} boot failed · {reason}")

    threading.Thread(target=_worker, name="tanukura-cart-boot", daemon=True).start()


def hotswap_cheat_code_async(spec: CartridgeSpec, cheat: CheatCode, deck: ConsoleDeckState) -> None:
    """Live hot-swap a ROM Genie Cheat Code on a booted cartridge without restarting the host app.

    - For `application == "comfyui"`: flushes the previous template's weights from the RTX 5060 Ti
      CUDA worker via `POST /free` (`unload_models=true, free_memory=true`), verifies the new
      Cheat Code's model/custom-node dependencies, and writes the updated local API/MCP manifest
      without restarting `:8188` or `:8189`.
    - For `forma` / LLM carts: updates `active_cheat_code.json` immediately while strictly leaving
      warm GB10 Sparks untouched.
    """

    def _worker() -> None:
        with _SERVICE_LOCK:
            if deck.inserted is None or deck.inserted.cart_id != spec.cart_id:
                return
            if spec.application == "comfyui":
                for role in spec.roles:
                    if role.engine == "comfyui":
                        extras = dict(role.extra_params)
                        easel_role = (extras.get("easel_role") or role.role or "").strip().lower()
                        if easel_role == "worker" or "8189" in role.endpoint:
                            _free_comfyui_vram(role.endpoint)
            _warm_remote_hosts_for_cheat(cheat)
            staged = stage_active_cheat_code(spec, cheat)
            active_spec = spec.with_active_cheat(cheat.code)
            if spec.application not in ("comfyui", "unsloth"):
                activate_cartridge_in_code_puppy(active_spec)
                # If a local LM Studio role is idle and Cheat Code changed its context/parallel, tune it live!
                for role in active_spec.roles:
                    if (role.engine or "").strip().lower() == "lmstudio" and role.endpoint:
                        eff_role = _effective_role_for_cheat(role, active_spec)
                        loaded = _find_lms_entry(eff_role.model, _lms_loaded_models())
                        if loaded is not None and str(loaded.get("status") or "").lower() == "idle":
                            want_par = max(1, int(eff_role.concurrency or 1))
                            want_ctx = max(4096, int(eff_role.context_length or 16384))
                            cur_par = int(loaded.get("parallel") or want_par)
                            cur_ctx = int(loaded.get("contextLength") or want_ctx)
                            if cur_par != want_par or cur_ctx != want_ctx:
                                _ensure_lmstudio_model(eff_role, reload_if_loaded=True)
            raw_warns = staged.get("warnings")
            deck.host_warnings = tuple(str(w) for w in raw_warns) if isinstance(raw_warns, list) else ()
            if spec.application in ("comfyui", "unsloth"):
                deck.check_active_manifest(spec=active_spec, cheat=cheat, force=False)
            present = int(staged.get("models_present") or 0)
            total = int(staged.get("models_total") or 0)
            params_tag = cheat.llm_params_summary() if spec.application not in ("comfyui", "unsloth") else ""
            params_part = f" · {params_tag}" if params_tag else ""
            if deck.host_warnings:
                deck.set_boot_result(True, "warn", f"HOT-SWAP {cheat.code} · {deck.host_warnings[0]}")
            elif total > 0:
                deck.set_boot_result(
                    True,
                    "ok",
                    f"HOT-SWAP ✓ {cheat.code} · {cheat.name} [{cheat.placement.label}]{params_part} ({present}/{total} models)",
                )
            else:
                deck.set_boot_result(
                    True,
                    "ok",
                    f"HOT-SWAP ✓ {cheat.code} · {cheat.name} [{cheat.placement.label}]{params_part}",
                )

    threading.Thread(target=_worker, name="tanukura-cheat-swap", daemon=True).start()


def shutdown_cartridge_async(spec: CartridgeSpec, deck: ConsoleDeckState) -> None:
    """Shut down local bridge/status services serialized off-thread (NEVER stops warm GB10 TensorFold)."""

    def _worker() -> None:
        with _SERVICE_LOCK:
            if spec.workflow == "3-tier-hybrid":
                _run_tensor_services("stop", "--heal")
            if spec.application == "comfyui":
                # Free GPU worker VRAM first, then stop worker and CPU GUI server cleanly.
                for role in reversed(spec.roles):
                    if role.engine == "comfyui":
                        extras = dict(role.extra_params)
                        easel_role = (extras.get("easel_role") or role.role or "server").strip().lower()
                        if easel_role == "worker":
                            _free_comfyui_vram(role.endpoint)
                        if easel_role in ("server", "worker"):
                            _run_easel_comfyui("stop", easel_role, timeout=30.0)
            if spec.application == "unsloth":
                try:
                    from tanukura_bento.code_puppy.unsloth_bridge import get_unsloth_run_status, stop_unsloth_training

                    if get_unsloth_run_status().get("active"):
                        stop_unsloth_training()
                except Exception:  # noqa: BLE001
                    pass
            if deck.inserted is not None and deck.inserted.cart_id == spec.cart_id:
                note = "warm Sparks preserved" if spec.safety.preserve_warm_cluster else "stopped"
                deck.set_boot_result(False, "ready", f"{spec.name} powered down · {note}")

    threading.Thread(target=_worker, name="tanukura-cart-stop", daemon=True).start()
