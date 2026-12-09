"""Native `pydantic-ai-pax` (`code_puppy` 1.0+) Plugin for `tanukura-bento-suite`.

Implements `TanukuraBentoPlugin(Plugin[TanukuraPluginSettings, Any])` with:
- `scope = "process"` across all live Pax sessions
- Slash commands `/tanukura`, `/t`, and `/狸` with `TanukuraCompleter` tab-completion
  and non-blocking `anyio.to_thread.run_sync(...)` TUI / Command Center execution
- Per-cartridge ABI-resilient `FunctionToolset` capabilities wrapped in deferred
  `pydantic_ai.capabilities.Toolset(..., defer_loading=True)` with `code_mode_native: True`
- `pydantic_ai.capabilities.Hooks` (`before_tool_execute` / `after_tool_execute`) including
  `UNTRUSTED_EXTERNAL` taint blocking via `SkipToolExecution`
- Declarative `SettingsMenu` combining loadout preset selection + `tanukura-tui`
  `TanukuraTuiSettingsSource` (`FieldRow(choices=...)`, persistent `host.save_settings` /
  `SettingsStore` / `loadout.json` / `config.json`, and `apply_theme_to_pax`)
- Live `await self.host.plugins.reload("tanukura")` hot-reload when loadouts change

Safe to import even in environments without `pydantic-ai-pax` / `pydantic-ai-slim` installed
(such as `tanukura-bento-suite/.venv`), while exposing the genuine `Plugin` subclass
whenever `pydantic_ai_pax` is importable.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import importlib.util
import json
import os
import sys
import threading
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import anyio
from pydantic import BaseModel, ConfigDict, Field

from tanukura_bento.code_puppy._tui_bridge import ensure_tanukura_tui_on_path
from tanukura_bento.code_puppy.banner_takeover import install_banner_takeover
from tanukura_bento.code_puppy.bento_editor import install_tui_takeover
from tanukura_bento.code_puppy.bento_ui import (
    DEFAULT_RAIN_INTENSITY,
    DEFAULT_WAVE_COUNT,
)
from tanukura_bento.code_puppy.catalog import (
    CARTRIDGES,
    apply_loadout_preset,
    canonical_loadout_path,
    ensure_monorepo_paths,
    list_ordered_presets,
    load_cartridge_plugin_module,
    load_config,
    save_config,
    sync_appearance_from_config,
)
from tanukura_bento.code_puppy.commands import handle_tanukura_command
from tanukura_bento.code_puppy.completer import TanukuraCompleter
from tanukura_bento.code_puppy.plugin import _wrap_abi_resilient_callable
from tanukura_bento.code_puppy.splash_takeover import install_splash_takeover
from tanukura_bento.code_puppy.themes import (
    DEFAULT_BACKGROUND_ID,
    DEFAULT_LOOK_STYLE_ID,
    DEFAULT_THEME_ID,
)
from tanukura_bento.code_puppy.tui import (
    ControlCenterResult,
    _host_or_standalone_session,
    _run_settings_screen,
    _run_theme_studio_screen,
    run_control_center_tui,
)
from tanukura_bento.storage.atomic import atomic_write_text

ensure_tanukura_tui_on_path()

# The splash is already painting by the time plugins load, so patch it live: its
# next frame swaps in the Tanukura finale, and the launch ends on the Bento TUI.
# Guarded on the module, so importing the plugin in tests patches nothing.
if "code_puppy.splash" in sys.modules:
    install_splash_takeover()

# `tanukura-pup` patched the banner before Code Puppy printed it; this covers `/clear`
# and every session that starts after the first banner, on a plain `pup` launch too.
install_banner_takeover()

try:
    from tanukura_tui.pax import (
        TanukuraTuiSettingsSource,
        apply_theme_to_pax,
    )
except Exception:  # pragma: no cover - fallback only if tanukura-tui is unavailable
    TanukuraTuiSettingsSource = None  # type: ignore[assignment,misc]

    def apply_theme_to_pax(*args: Any, **kwargs: Any) -> Any:  # type: ignore[misc]
        return None


def _sync_host_pax_theme(active_theme: Any) -> bool:
    """Best-effort `apply_theme_to_pax`: a host without `pydantic-ai-pax` keeps its own palette."""
    try:
        apply_theme_to_pax(active_theme)
        return True
    except Exception:  # pragma: no cover - host without pydantic-ai-pax installed
        return False


def _safe_module_available(module_name: str) -> bool:
    if module_name in sys.modules:
        return sys.modules[module_name] is not None
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ValueError):
        return False


def _load_pax_runtime() -> dict[str, Any] | None:
    if not (_safe_module_available("pydantic_ai_pax") and _safe_module_available("pydantic_ai")):
        return None
    try:
        from pydantic_ai import capabilities as pai_caps
        from pydantic_ai.capabilities import Hooks, Toolset
        from pydantic_ai.exceptions import SkipToolExecution
        from pydantic_ai.toolsets.function import FunctionToolset
        from pydantic_ai_pax.commands import Command
        from pydantic_ai_pax.plugins import Plugin, PluginHost, PluginScope
        from pydantic_ai_pax.plugins.menus import FieldRow, FieldSource, SettingsMenu

        return {
            "Plugin": Plugin,
            "PluginHost": PluginHost,
            "PluginScope": PluginScope,
            "Command": Command,
            "FieldRow": FieldRow,
            "FieldSource": FieldSource,
            "SettingsMenu": SettingsMenu,
            "FunctionToolset": FunctionToolset,
            "Toolset": Toolset,
            "Hooks": Hooks,
            "AbstractCapability": getattr(pai_caps, "AbstractCapability", None),
            "SkipToolExecution": SkipToolExecution,
        }
    except Exception:
        return None


_PAX_RT = _load_pax_runtime()
PAX_AVAILABLE = _PAX_RT is not None


class _StubPlugin[SettingsT: BaseModel, DepsT]:
    """Lightweight fallback base used only when `pydantic-ai-pax` is absent."""

    settings_type: ClassVar[type[BaseModel]]
    scope: ClassVar[str] = "process"

    def __init__(self, host: Any, settings: SettingsT) -> None:
        self.host = host
        self._settings = settings

    @property
    def settings(self) -> SettingsT:
        return self._settings

    @classmethod
    def from_host(cls, host: Any) -> _StubPlugin[Any, Any]:
        settings_cls = getattr(cls, "settings_type", TanukuraPluginSettings)
        raw = host.settings(settings_cls) if hasattr(host, "settings") else settings_cls()
        return cls(host, raw)

    async def prepare(self) -> None:
        return None

    def get_capabilities(self) -> Sequence[Any]:
        return ()

    def get_commands(self) -> Sequence[Any]:
        return ()

    def settings_menu(self) -> Any:
        return None

    async def on_session_start(self, event: Any) -> None:
        return None

    async def on_session_end(self, event: Any) -> None:
        return None


@dataclass(frozen=True, kw_only=True)
class _StubCommand:
    name: str
    description: str
    handler: Callable[[list[str]], str | Awaitable[str]]
    complete: Callable[[list[str]], Iterable[str]] = lambda _: ()
    during_turn: bool = False
    """pax's flag: open the bare command's menu as soon as it is entered, even mid-turn."""
    during_turn_subcommands: tuple[str, ...] = ()
    """Subcommands whose bare form also opens its menu mid-turn."""


@dataclass(frozen=True, kw_only=True)
class _StubFieldRow:
    key: str
    description: str
    default: str
    choices: tuple[str, ...] = ()
    label: str = ""
    choice_labels: Mapping[str, str] = field(default_factory=dict)
    allow_custom: bool = True


@dataclass(frozen=True, kw_only=True)
class _StubSettingsMenu:
    source: Any
    actions: Mapping[str, Any] = field(default_factory=dict)
    menus: Mapping[str, Any] = field(default_factory=dict)
    searchable: bool = True


class _StubSkipToolExecution(Exception):
    pass


class _StubFunctionToolset:
    def __init__(self, *, id: str | None = None, instructions: str | None = None, **kwargs: Any) -> None:
        del kwargs
        self.id = id
        self.instructions = instructions
        self.tools: dict[str, Any] = {}

    def tool_plain(
        self,
        *,
        name: str | None = None,
        metadata: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        del kwargs

        def _dec(fn: Callable[..., Any]) -> Callable[..., Any]:
            t_name = name or fn.__name__
            self.tools[t_name] = SimpleNamespace(name=t_name, function=fn, metadata=dict(metadata or {}))
            return fn

        return _dec


class _StubToolset:
    def __init__(
        self,
        toolset: Any,
        *,
        id: str | None = None,
        description: str | None = None,
        defer_loading: bool = False,
    ) -> None:
        self.toolset = toolset
        self.id = id
        self.description = description
        self.defer_loading = defer_loading


class _StubGuidanceCapability:
    """Fallback always-on guidance capability when `pydantic_ai.capabilities.AbstractCapability` is absent."""

    id: str = "tanukura-guidance"
    description: str = "Always-on Tanukura architecture & live TTS Console Cartridge guidance"
    defer_loading: bool = False

    def __init__(self, instructions_fn: Callable[[Any], str]) -> None:
        self._instructions_fn = instructions_fn

    def get_instructions(self) -> Callable[[Any], str]:
        return self._instructions_fn


def _build_guidance_capability(abstract_cap_cls: Any | None) -> Any:
    """Construct an always-on (`defer_loading=False`) capability injecting live TTS Cartridge guidance."""
    from tanukura_bento.code_puppy.guidance import build_tanukura_agent_guidance

    def _dynamic_instructions(_ctx: Any) -> str:
        try:
            return build_tanukura_agent_guidance(probe_live=True)
        except Exception:  # noqa: BLE001
            return ""

    if abstract_cap_cls is None:
        return _StubGuidanceCapability(_dynamic_instructions)

    class _TanukuraGuidanceCapability(abstract_cap_cls):  # type: ignore[valid-type,misc]
        id = "tanukura-guidance"
        description = "Always-on Tanukura architecture & live TTS Console Cartridge guidance"
        defer_loading = False

        def get_instructions(self) -> Callable[[Any], str]:
            return _dynamic_instructions

    return _TanukuraGuidanceCapability()


class _StubHooks:
    def __init__(self, *, id: str | None = None, description: str | None = None) -> None:
        self.id = id
        self.description = description
        self._before_tool_execute: list[Callable[..., Any]] = []
        self._after_tool_execute: list[Callable[..., Any]] = []

        outer = self

        class _On:
            def before_tool_execute(self, fn: Callable[..., Any]) -> Callable[..., Any]:
                outer._before_tool_execute.append(fn)
                return fn

            def after_tool_execute(self, fn: Callable[..., Any]) -> Callable[..., Any]:
                outer._after_tool_execute.append(fn)
                return fn

        self.on = _On()

    async def before_tool_execute(
        self,
        ctx: Any,
        *,
        call: Any,
        tool_def: Any = None,
        args: Any = None,
    ) -> Any:
        cur = args if args is not None else getattr(call, "args", None)
        for fn in self._before_tool_execute:
            cur = await fn(ctx, call=call, tool_def=tool_def, args=cur)
        return cur

    async def after_tool_execute(
        self,
        ctx: Any,
        *,
        call: Any,
        tool_def: Any = None,
        args: Any = None,
        result: Any = None,
    ) -> Any:
        cur = result
        for fn in self._after_tool_execute:
            cur = await fn(ctx, call=call, tool_def=tool_def, args=args, result=cur)
        return cur


class TanukuraPluginSettings(BaseModel):
    """Settings model for `TanukuraBentoPlugin` (loadout + `tanukura-tui` appearance)."""

    model_config = ConfigDict(extra="allow", frozen=True)

    enabled_cartridges: dict[str, bool] = Field(
        default_factory=lambda: {c.id: c.default_enabled for c in CARTRIDGES}
    )
    preset: str = "visual"
    startup_preset: str = "remember_last"
    token_budget_ceiling: int = 4000
    look_style: str = DEFAULT_LOOK_STYLE_ID
    theme: str = DEFAULT_THEME_ID
    background_style: str = DEFAULT_BACKGROUND_ID
    wave_animation: bool = True
    wave_count: int = DEFAULT_WAVE_COUNT
    rain_intensity: str = DEFAULT_RAIN_INTENSITY
    apply_theme_to_pax_host: bool = True


_HOSTS_LOCK = threading.RLock()
_ACTIVE_PAX_HOSTS: dict[int, tuple[Any, asyncio.AbstractEventLoop | None]] = {}
_SUPPRESSED_RELOAD_HOSTS: dict[int, int] = {}
_PENDING_RELOAD_TASKS: set[asyncio.Task[Any]] = set()
_PENDING_RELOAD_FUTURES: set[concurrent.futures.Future[Any]] = set()
_TOOL_AUDIT_LOG: list[dict[str, Any]] = []
_STARTUP_PRESET_APPLIED = False


def _current_running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _discard_pending_task(task: asyncio.Task[Any]) -> None:
    with _HOSTS_LOCK:
        _PENDING_RELOAD_TASKS.discard(task)


def _discard_pending_future(future: concurrent.futures.Future[Any]) -> None:
    with _HOSTS_LOCK:
        _PENDING_RELOAD_FUTURES.discard(future)


@contextlib.contextmanager
def _suppress_host_reload(host: Any) -> Iterator[None]:
    if host is None:
        yield
        return
    hid = id(host)
    with _HOSTS_LOCK:
        _SUPPRESSED_RELOAD_HOSTS[hid] = _SUPPRESSED_RELOAD_HOSTS.get(hid, 0) + 1
    try:
        yield
    finally:
        with _HOSTS_LOCK:
            remaining = _SUPPRESSED_RELOAD_HOSTS.get(hid, 0) - 1
            if remaining > 0:
                _SUPPRESSED_RELOAD_HOSTS[hid] = remaining
            else:
                _SUPPRESSED_RELOAD_HOSTS.pop(hid, None)


# public-api: https://tanukura.dev/bento/code-puppy#get_pending_reload_count
def get_pending_reload_count() -> int:
    """Return the count of active (non-done) background Pax host reload tasks/futures."""
    with _HOSTS_LOCK:
        _PENDING_RELOAD_TASKS.difference_update({t for t in _PENDING_RELOAD_TASKS if t.done()})
        _PENDING_RELOAD_FUTURES.difference_update({f for f in _PENDING_RELOAD_FUTURES if f.done()})
        return len(_PENDING_RELOAD_TASKS) + len(_PENDING_RELOAD_FUTURES)


def register_active_host(host: Any) -> None:
    """Register an active Pax `PluginHost` and its owning event loop for out-of-band reloads."""
    if host is None:
        return
    running_loop = _current_running_loop()
    with _HOSTS_LOCK:
        hid = id(host)
        prev = _ACTIVE_PAX_HOSTS.get(hid)
        prev_loop = prev[1] if prev is not None else None
        if running_loop is not None:
            eff_loop: asyncio.AbstractEventLoop | None = running_loop
        elif prev_loop is not None and not prev_loop.is_closed():
            eff_loop = prev_loop
        else:
            eff_loop = None
        _ACTIVE_PAX_HOSTS[hid] = (host, eff_loop)


def unregister_active_host(host: Any) -> None:
    """Unregister a Pax `PluginHost` when its session/plugin ends."""
    if host is None:
        return
    with _HOSTS_LOCK:
        hid = id(host)
        _ACTIVE_PAX_HOSTS.pop(hid, None)
        _SUPPRESSED_RELOAD_HOSTS.pop(hid, None)


def dispatch_host_input(text: str) -> bool:
    """Thread-safely send a command (e.g. `/model openai:tanukura-tensor`) to the active Pax host."""
    cmd = (text or "").strip()
    if not cmd:
        return False
    with _HOSTS_LOCK:
        entries = list(_ACTIVE_PAX_HOSTS.values())
    sent = False
    for host, owner_loop in entries:
        send_fn = getattr(host, "send_input", None)
        if not callable(send_fn):
            continue
        try:
            if owner_loop is not None and not owner_loop.is_closed():
                owner_loop.call_soon_threadsafe(send_fn, cmd)
                sent = True
            else:
                send_fn(cmd)
                sent = True
        except Exception:  # noqa: BLE001 - headless/test host without prompt input
            continue
    return sent


def reload_active_pax_hosts(plugin_name: str = "tanukura") -> bool:
    """Trigger `host.plugins.reload(plugin_name)` across active Pax hosts, if any."""
    with _HOSTS_LOCK:
        entries = [
            (hid, host, owner_loop)
            for hid, (host, owner_loop) in _ACTIVE_PAX_HOSTS.items()
            if getattr(getattr(host, "plugins", None), "reload", None)
        ]
        suppressed_ids = {hid for hid, count in _SUPPRESSED_RELOAD_HOSTS.items() if count > 0}

    if not entries:
        return False

    reloaded_any = False
    current_loop = _current_running_loop()

    for hid, host, owner_loop in entries:
        if hid in suppressed_ids:
            # `_handle` on this host owns the single awaited `await self._reload_self()`.
            reloaded_any = True
            continue

        plugins_obj = getattr(host, "plugins", None)
        reload_fn = getattr(plugins_obj, "reload", None)
        if not callable(reload_fn):
            continue
        target_name = getattr(host, "name", None) or plugin_name

        async def _run_reload(
            fn: Callable[[str], Awaitable[Any]] = reload_fn,
            name: str = target_name,
        ) -> None:
            with contextlib.suppress(LookupError, KeyError, ValueError):
                await fn(name)

        if owner_loop is not None and owner_loop.is_running():
            if current_loop is owner_loop:
                task = owner_loop.create_task(_run_reload())
                with _HOSTS_LOCK:
                    _PENDING_RELOAD_TASKS.add(task)
                task.add_done_callback(_discard_pending_task)
                reloaded_any = True
            else:
                coro = _run_reload()
                try:
                    future = asyncio.run_coroutine_threadsafe(coro, owner_loop)
                except RuntimeError:
                    coro.close()
                    with contextlib.suppress(LookupError, KeyError, ValueError):
                        asyncio.run(_run_reload())
                        reloaded_any = True
                else:
                    with _HOSTS_LOCK:
                        _PENDING_RELOAD_FUTURES.add(future)
                    future.add_done_callback(_discard_pending_future)
                    reloaded_any = True
        elif current_loop is not None and current_loop.is_running():
            task = current_loop.create_task(_run_reload())
            with _HOSTS_LOCK:
                _PENDING_RELOAD_TASKS.add(task)
            task.add_done_callback(_discard_pending_task)
            reloaded_any = True
        else:
            with contextlib.suppress(LookupError, KeyError, ValueError):
                asyncio.run(_run_reload())
                reloaded_any = True
    return reloaded_any


def _extract_mapping_or_attr(source: Any, *keys: str) -> Any:
    if source is None:
        return None
    if isinstance(source, Mapping):
        for k in keys:
            if k in source and source[k] is not None:
                return source[k]
    else:
        for k in keys:
            val = getattr(source, k, None)
            if val is not None:
                return val
    return None


def _extract_trusted_ctx_value(ctx: Any, tool_def: Any, *keys: str) -> Any:
    """Read trusted security/config attributes strictly from `ctx.deps`, `ctx.metadata`, `tool_def.metadata`, and `ctx`."""
    for src in (
        getattr(ctx, "deps", None),
        getattr(ctx, "metadata", None),
        getattr(tool_def, "metadata", None),
        ctx,
    ):
        val = _extract_mapping_or_attr(src, *keys)
        if val is not None:
            return val
    return None


def _extract_taint_level(ctx: Any, tool_def: Any, args: Any) -> str:
    """Join trusted context taint with any taint in `args` monotonically (args can only elevate, never downgrade)."""
    from tanukura_bento.policy.taint import TaintLevel, coerce_taint_level, join_taint

    levels: list[TaintLevel] = []

    def _collect(src: Any) -> None:
        raw = _extract_mapping_or_attr(src, "taint_level", "taint")
        if raw is None:
            return
        val = getattr(raw, "value", raw)
        if isinstance(val, str) and not val.strip():
            return
        try:
            levels.append(coerce_taint_level(raw))
        except ValueError:
            levels.append(TaintLevel.UNTRUSTED_EXTERNAL)

    for src in (
        getattr(ctx, "deps", None),
        getattr(ctx, "metadata", None),
        getattr(tool_def, "metadata", None),
        ctx,
    ):
        _collect(src)

    if isinstance(args, Mapping):
        _collect(args)

    if not levels:
        return ""
    joined = levels[0]
    for lvl in levels[1:]:
        joined = join_taint(joined, lvl)
    return joined.value


def _extract_result_taint(result: Any, *, _depth: int = 0) -> str | None:
    """Extract and monotonically join taint from Mapping or object tool results (`taint_level`, `taint`, `metadata`, `return_value`)."""
    if result is None or _depth > 3:
        return None
    from tanukura_bento.policy.taint import TaintLevel, coerce_taint_level, join_taint

    levels: list[TaintLevel] = []

    def _collect(raw: Any) -> None:
        if raw is None:
            return
        val = getattr(raw, "value", raw)
        if isinstance(val, str) and not val.strip():
            return
        try:
            levels.append(coerce_taint_level(raw))
        except ValueError:
            levels.append(TaintLevel.UNTRUSTED_EXTERNAL)

    _collect(_extract_mapping_or_attr(result, "taint_level", "taint"))
    meta = result.get("metadata") if isinstance(result, Mapping) else getattr(result, "metadata", None)
    if meta is not None:
        _collect(_extract_mapping_or_attr(meta, "taint_level", "taint"))
    ret_val = result.get("return_value") if isinstance(result, Mapping) else getattr(result, "return_value", None)
    if ret_val is not None and ret_val is not result:
        sub = _extract_result_taint(ret_val, _depth=_depth + 1)
        if sub is not None:
            _collect(sub)

    if not levels:
        return None
    joined = levels[0]
    for lvl in levels[1:]:
        joined = join_taint(joined, lvl)
    return joined.value


def _is_egress_tool(tool_name: str, tool_def: Any) -> bool:
    low = tool_name.lower()
    if any(tok in low for tok in ("egress", "http_post", "webhook", "network_post", "upload", "fetch_external")):
        return True
    meta = getattr(tool_def, "metadata", None)
    if isinstance(meta, Mapping) and (meta.get("egress") or meta.get("network_egress")):
        return True
    return False


def _matching_preset_id(cfg: Mapping[str, Any]) -> str | None:
    enabled_map = cfg.get("enabled_cartridges", {})
    if not isinstance(enabled_map, Mapping):
        return None
    active_set = {c.id for c in CARTRIDGES if bool(enabled_map.get(c.id, c.default_enabled))}
    for preset in list_ordered_presets(dict(cfg)):
        if set(preset["cartridges"]) == active_set:
            return str(preset["id"])
    return None


class TanukuraBentoSettingsSource:
    """Declarative `SettingsMenu` source combining cartridge loadout presets and `tanukura-tui` appearance."""

    title = "Tanukura · Bento Suite"

    def __init__(
        self,
        host: Any = None,
        *,
        sync_host_theme: bool = False,
        settings_model: type[Any] | None = None,
    ) -> None:
        self.host = host
        self.sync_host_theme = bool(sync_host_theme)
        self._settings_model = settings_model or TanukuraPluginSettings
        persist_loadout: bool | None = None
        if (
            os.environ.get("TANUKURA_PUPPY_HOME", "").strip()
            and not os.environ.get("TANUKURA_BENTO_HOME", "").strip()
            and not os.environ.get("TANUKURA_TUI_LOADOUT_PATH", "").strip()
        ):
            persist_loadout = False
        self._tui_source = (
            TanukuraTuiSettingsSource(
                host,
                sync_host_theme=self.sync_host_theme,
                persist_loadout=persist_loadout,
                settings_model=self._settings_model,
            )
            if TanukuraTuiSettingsSource is not None
            else None
        )

    def _row_cls(self) -> Any:
        rt = _load_pax_runtime()
        return rt["FieldRow"] if rt is not None else _StubFieldRow

    def rows(self) -> tuple[Any, ...]:
        row_cls = self._row_cls()
        presets = list_ordered_presets()
        preset_choices = tuple(str(p["id"]) for p in presets) or ("visual", "minimal", "full")
        preset_labels = {str(p["id"]): f"{p['name']} ({p['tool_count']} tools)" for p in presets}
        preset_row = row_cls(
            key="preset",
            label="Cartridge Preset",
            description="Active Tanukura cartridge loadout preset",
            default="visual",
            choices=preset_choices,
            choice_labels=preset_labels,
            allow_custom=False,
        )
        tui_rows: tuple[Any, ...] = self._tui_source.rows() if self._tui_source is not None else ()
        pax_theme_row = row_cls(
            key="apply_theme_to_pax_host",
            label="Sync Host Pax Theme",
            description="Propagate active Tanukura palette to Code Puppy host UI",
            default="true",
            choices=("false", "true"),
            choice_labels={"false": "Off", "true": "On"},
            allow_custom=False,
        )
        return (preset_row, *tui_rows, pax_theme_row)

    def _row_key(self, row: Any) -> str:
        return str(row["key"] if isinstance(row, dict) else row.key)

    def _read_host_dict(self) -> dict[str, Any]:
        if self.host is None:
            return {}
        raw = getattr(self.host, "_settings", None)
        if isinstance(raw, Mapping):
            return dict(raw)
        if hasattr(raw, "model_dump"):
            with contextlib.suppress(Exception):
                return dict(raw.model_dump())
        return {}

    def _persist_host_fields(self, updates: Mapping[str, Any]) -> None:
        if self.host is None:
            return
        cur = self._read_host_dict()
        cur.update(updates)
        saved_dict: dict[str, Any] = dict(cur)
        validated: Any = None
        with contextlib.suppress(Exception):
            validated = self._settings_model.model_validate(cur)
            saved_dict = validated.model_dump(mode="json", by_alias=True)

        save_fn = getattr(self.host, "save_settings", None)
        if callable(save_fn):
            try:
                if validated is not None:
                    save_fn(validated)
                else:
                    save_fn(saved_dict)
            except Exception:
                with contextlib.suppress(Exception):
                    save_fn(saved_dict)

        db_path = getattr(self.host, "settings_database", None)
        if db_path:
            with contextlib.suppress(Exception):
                from pydantic_ai_pax.config.settings_store import PluginSettings, SettingsStore

                plugin_id = getattr(self.host, "name", None) or "tanukura"
                store = SettingsStore(Path(db_path))
                existing = next((p for p in store.plugins() if p.id == plugin_id), None)
                if existing is not None:
                    merged = dict(existing.settings) if isinstance(existing.settings, Mapping) else {}
                    merged.update(saved_dict)
                    store.save_plugin(existing.model_copy(update={"settings": merged}))
                else:
                    store.save_plugin(
                        PluginSettings(
                            id=plugin_id,
                            factory="tanukura",
                            settings=dict(saved_dict),
                        )
                    )

    def current(self, row: Any) -> str:
        key = self._row_key(row)
        if key == "preset":
            cfg = load_config()
            matched = _matching_preset_id(cfg)
            if matched is not None:
                return matched
            host_preset = self._read_host_dict().get("preset")
            if isinstance(host_preset, str) and host_preset:
                return host_preset
            return "visual"
        if key == "apply_theme_to_pax_host":
            val = self._read_host_dict().get("apply_theme_to_pax_host", self.sync_host_theme)
            return "true" if bool(val) else "false"
        if self._tui_source is not None:
            return self._tui_source.current(row)
        return ""

    def problem(self, row: Any, text: str) -> str | None:
        key = self._row_key(row)
        cleaned = text.strip()
        if not cleaned:
            return "Value cannot be empty."
        if key == "preset":
            valid = [str(p["id"]) for p in list_ordered_presets()]
            return None if cleaned.lower() in {v.lower() for v in valid} else f"Expected one of: {', '.join(valid)}"
        if key == "apply_theme_to_pax_host":
            return (
                None
                if cleaned.lower() in ("true", "false", "1", "0", "on", "off")
                else "Expected true or false"
            )
        if self._tui_source is not None:
            return self._tui_source.problem(row, text)
        return None

    def _sync_loadout_file(self, cfg: Mapping[str, Any]) -> None:
        if self._tui_source is None:
            return
        loadout_path = getattr(self._tui_source, "_loadout_path", None)
        if loadout_path is None:
            return
        target = Path(loadout_path)
        if (
            os.environ.get("TANUKURA_PUPPY_HOME", "").strip()
            or target.resolve() != canonical_loadout_path().resolve()
        ):
            with contextlib.suppress(OSError):
                atomic_write_text(target, json.dumps(dict(cfg), indent=2) + "\n")

    def apply(self, row: Any, raw: str) -> str:
        key = self._row_key(row)
        err = self.problem(row, raw)
        if err is not None:
            raise ValueError(err)

        if key == "preset":
            res = apply_loadout_preset(raw.strip(), reload_agent=False)
            self._persist_host_fields(
                {
                    "preset": res["preset"],
                    "enabled_cartridges": dict(res["config"]["enabled_cartridges"]),
                }
            )
            self._sync_loadout_file(res["config"])
            return f"Preset set to {res['label']}."

        if key == "apply_theme_to_pax_host":
            enabled = raw.strip().lower() in ("true", "1", "on")
            self.sync_host_theme = enabled
            if self._tui_source is not None:
                self._tui_source.sync_host_theme = enabled
            self._persist_host_fields({"apply_theme_to_pax_host": enabled})
            if enabled:
                cfg = load_config()
                active_theme, _ = sync_appearance_from_config(cfg)
                _sync_host_pax_theme(active_theme)
            return f"Host Pax theme sync {'enabled' if enabled else 'disabled'}."

        if self._tui_source is not None:
            cfg = load_config()
            msg = self._tui_source.apply(row, raw)
            # Keep `config.json` / `loadout.json` / in-memory state synchronized cleanly
            val_lower = raw.strip().lower()
            if key == "look_style":
                cfg["look_style"] = val_lower
            elif key == "theme":
                cfg["theme"] = val_lower
            elif key == "background_style":
                cfg["background_style"] = val_lower
            elif key == "wave_animation":
                enabled = val_lower in ("true", "1", "on")
                settings_map = cfg.setdefault("settings", {})
                settings_map["wave_animation"] = enabled
                if enabled and settings_map.get("wave_count") not in (1, 2, 3, 4):
                    settings_map["wave_count"] = DEFAULT_WAVE_COUNT
            elif key == "wave_count":
                settings_map = cfg.setdefault("settings", {})
                if val_lower in ("0", "off"):
                    settings_map["wave_animation"] = False
                else:
                    settings_map["wave_count"] = int(val_lower)
                    settings_map["wave_animation"] = True
            elif key == "rain_intensity":
                cfg.setdefault("settings", {})["rain_intensity"] = val_lower
            save_config(cfg)
            self._sync_loadout_file(cfg)
            active_theme, _ = sync_appearance_from_config(cfg)
            if self.sync_host_theme and key == "theme":
                _sync_host_pax_theme(active_theme)
            return msg

        return f"Updated {key}."

    def reset(self, row: Any) -> str:
        key = self._row_key(row)
        if key == "preset":
            return self.apply(row, "visual")
        if key == "apply_theme_to_pax_host":
            return self.apply(row, "false")
        if self._tui_source is not None:
            cfg = load_config()
            msg = self._tui_source.reset(row)
            if key == "look_style":
                cfg["look_style"] = DEFAULT_LOOK_STYLE_ID
            elif key == "theme":
                cfg["theme"] = DEFAULT_THEME_ID
            elif key == "background_style":
                cfg["background_style"] = DEFAULT_BACKGROUND_ID
            elif key == "wave_animation":
                settings_map = cfg.setdefault("settings", {})
                settings_map["wave_animation"] = True
                if settings_map.get("wave_count") not in (1, 2, 3, 4):
                    settings_map["wave_count"] = DEFAULT_WAVE_COUNT
            elif key == "wave_count":
                settings_map = cfg.setdefault("settings", {})
                settings_map["wave_count"] = DEFAULT_WAVE_COUNT
                settings_map["wave_animation"] = True
            elif key == "rain_intensity":
                cfg.setdefault("settings", {})["rain_intensity"] = DEFAULT_RAIN_INTENSITY
            save_config(cfg)
            self._sync_loadout_file(cfg)
            active_theme, _ = sync_appearance_from_config(cfg)
            if self.sync_host_theme and key == "theme":
                _sync_host_pax_theme(active_theme)
            return msg
        return f"Reset {key}."


def _format_cartridge_capability_description(spec: Any, tool_names: Sequence[str] = ()) -> str:
    """Build an explicit, keyword-rich deferred capability description for a Bento Tool Pack."""
    parts = [f"{spec.name}: {spec.domain}"]
    when_to_use = ""
    with contextlib.suppress(Exception):
        from tanukura_bento.code_puppy.tool_manifest import TOOL_ENTRIES

        entry = next((t for t in TOOL_ENTRIES if t.id == spec.id), None)
        if entry is not None:
            when_to_use = str(entry.when_to_use or "").strip()
    if when_to_use:
        parts.append(when_to_use)
    standards = str(getattr(spec, "standards_summary", "") or "").strip()
    if standards:
        parts.append(f"formats/standards: {standards}")
    names = [str(n).strip() for n in tool_names if str(n).strip()]
    if names:
        parts.append(f"tools: {', '.join(names)}")
    return " — ".join(parts)


def _build_cartridge_function_toolset(
    spec: Any,
    *,
    function_toolset_cls: Any,
) -> Any | None:
    try:
        mod = load_cartridge_plugin_module(spec)
    except Exception:
        return None

    prompt_text = str(getattr(mod, "AGENT_SYSTEM_PROMPT", "") or "").strip() or None
    ft = function_toolset_cls(id=f"tanukura_{spec.id.replace('-', '_')}", instructions=prompt_text)

    tool_names = tuple(getattr(mod, "TOOL_NAMES", ()))
    reg_fn = getattr(mod, "register_tools_on_target", None)
    tool_fns_dict = getattr(mod, "TOOL_FUNCTIONS", None)
    added = 0

    if callable(reg_fn):
        class _Capture:
            def __init__(self) -> None:
                self.captured: list[tuple[str, Callable[..., Any], dict[str, Any] | None]] = []

            def tool_plain(
                self,
                *,
                name: str,
                metadata: dict[str, Any] | None = None,
            ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
                def _dec(fn: Callable[..., Any]) -> Callable[..., Any]:
                    self.captured.append((name, fn, metadata))
                    return fn

                return _dec

        cap = _Capture()
        try:
            reg_fn(cap)
        except Exception:
            cap.captured = []

        seen: set[str] = set()
        for t_name, raw_fn, meta in cap.captured:
            if tool_names and t_name not in tool_names:
                continue
            if t_name in seen:
                continue
            seen.add(t_name)
            safe_fn = _wrap_abi_resilient_callable(t_name, raw_fn)
            eff_meta = dict(meta) if isinstance(meta, Mapping) else {}
            eff_meta.setdefault("code_mode_native", True)
            ft.tool_plain(name=t_name, metadata=eff_meta)(safe_fn)
            added += 1
    elif isinstance(tool_fns_dict, Mapping):
        for t_name, raw_fn in tool_fns_dict.items():
            safe_fn = _wrap_abi_resilient_callable(str(t_name), raw_fn)
            ft.tool_plain(name=str(t_name), metadata={"code_mode_native": True})(safe_fn)
            added += 1

    return ft if added > 0 else None


def create_pax_plugin_class() -> type[Any]:
    """Construct `TanukuraBentoPlugin` subclassing `pydantic_ai_pax.plugins.Plugin` (or stub if absent)."""
    rt = _load_pax_runtime()
    base_plugin = rt["Plugin"] if rt is not None else _StubPlugin
    scope_val = "process"

    class _TanukuraBentoPlugin(base_plugin[TanukuraPluginSettings, Any]):  # type: ignore[valid-type]
        """狸 Tanukura · Bento Suite native Code Puppy 1.0 (`pydantic-ai-pax`) plugin."""

        scope: ClassVar[Any] = scope_val
        settings_model: ClassVar[type[TanukuraPluginSettings]] = TanukuraPluginSettings
        settings_type: ClassVar[type[BaseModel]] = TanukuraPluginSettings

        def __init__(self, host: Any, settings: TanukuraPluginSettings | None = None) -> None:
            if settings is None:
                settings = TanukuraPluginSettings()
            super().__init__(host, settings)
            self._tool_audit_log: list[dict[str, Any]] = _TOOL_AUDIT_LOG
            self._policy_engines: dict[str, Any] = {}
            self._receipt_ledgers: dict[str, Any] = {}
            register_active_host(host)

        def _get_receipt_ledger(self, bento_home: Any = None) -> Any:
            from tanukura_bento.manifest import get_bento_home
            from tanukura_bento.receipts.ledger import ReceiptLedger

            resolved = str(Path(bento_home).resolve()) if bento_home is not None else str(get_bento_home())
            ledger = self._receipt_ledgers.get(resolved)
            if ledger is None:
                ledger = ReceiptLedger(bento_home=resolved)
                self._receipt_ledgers[resolved] = ledger
            return ledger

        def _get_policy_engine(self, bento_home: Any = None) -> Any:
            from tanukura_bento.manifest import get_bento_home
            from tanukura_bento.policy.port import PolicyEngine

            resolved = str(Path(bento_home).resolve()) if bento_home is not None else str(get_bento_home())
            eng = self._policy_engines.get(resolved)
            if eng is None:
                ledger = self._get_receipt_ledger(resolved)
                eng = PolicyEngine(bento_home=resolved, receipt_ledger=ledger)
                self._policy_engines[resolved] = eng
            return eng

        async def prepare(self) -> None:
            global _STARTUP_PRESET_APPLIED
            ensure_monorepo_paths()
            register_active_host(self.host)

            # Auto-renew the local self-signed default `.celbundle.jws` on startup ONLY if its Ed25519
            # signature is valid, it is the default local bundle, and it solely expired past TTL.
            # Tampered, untrusted, or custom bundles continue to fail closed untouched.
            with contextlib.suppress(Exception):
                from tanukura_bento.policy.cel_engine import DEFAULT_BUNDLE_ID
                from tanukura_bento.policy.port import verify_jws_eddsa

                eng = self._get_policy_engine()
                ok_bundle, err_msg = eng._ensure_active_bundle()
                if not ok_bundle and err_msg and "expired past max_staleness_ttl_hours" in err_msg:
                    bpath = eng.default_bundle_path
                    pub_path = eng.bento_home / "policy" / "public_key.jwk.json"
                    if bpath.is_file() and pub_path.is_file():
                        ver = verify_jws_eddsa(
                            bpath.read_text(encoding="utf-8").strip(),
                            json.loads(pub_path.read_text(encoding="utf-8")),
                        )
                        payload = ver.get("payload") if ver.get("valid") else None
                        if isinstance(payload, dict) and payload.get("bundle_id") == DEFAULT_BUNDLE_ID:
                            next_epoch = max(1, eng.get_min_accepted_bundle_epoch() + 1)
                            eng.load_signed_bundle(eng.build_signed_test_bundle(bundle_epoch=next_epoch))

            # Swap pax's editor for the Bento chat screen before the first prompt.
            with contextlib.suppress(Exception):
                install_tui_takeover()

            cfg = load_config()
            if not _STARTUP_PRESET_APPLIED:
                _STARTUP_PRESET_APPLIED = True
                startup_p = str(
                    cfg.get("settings", {}).get("startup_preset")
                    or getattr(self.settings, "startup_preset", "remember_last")
                )
                if startup_p and startup_p != "remember_last":
                    with contextlib.suppress(Exception):
                        cfg = apply_loadout_preset(startup_p, reload_agent=False)["config"]

            active_theme, _ = sync_appearance_from_config(cfg)
            if getattr(self.settings, "apply_theme_to_pax_host", False):
                _sync_host_pax_theme(active_theme)

        async def on_session_start(self, event: Any) -> None:
            del event
            register_active_host(self.host)
            with contextlib.suppress(Exception):
                from tanukura_bento.code_puppy.telemetry import reset_live_status

                reset_live_status()

        async def on_session_end(self, event: Any) -> None:
            del event
            unregister_active_host(self.host)
            with contextlib.suppress(Exception):
                from tanukura_bento.code_puppy.bento_editor import shutdown_runtime

                shutdown_runtime()

        async def _reload_self(self) -> bool:
            plugins_obj = getattr(self.host, "plugins", None)
            reload_fn = getattr(plugins_obj, "reload", None)
            if not callable(reload_fn):
                return False
            plugin_id = getattr(self.host, "name", None) or "tanukura"
            try:
                await reload_fn(plugin_id)
                return True
            except (LookupError, KeyError, ValueError):
                return False

        def get_capabilities(self) -> tuple[Any, ...]:
            rt_now = _load_pax_runtime() or rt
            ft_cls = rt_now["FunctionToolset"] if rt_now is not None else _StubFunctionToolset
            ts_cls = rt_now["Toolset"] if rt_now is not None else _StubToolset
            hooks_cls = rt_now["Hooks"] if rt_now is not None else _StubHooks
            abstract_cap_cls = rt_now.get("AbstractCapability") if isinstance(rt_now, dict) else None
            skip_exc = rt_now["SkipToolExecution"] if rt_now is not None else _StubSkipToolExecution

            ensure_monorepo_paths()
            cfg = load_config()
            enabled_map = cfg.get("enabled_cartridges", {})

            capabilities: list[Any] = []
            # Always-on architecture & live TTS Console Cartridge guidance (defer_loading=False)
            # so Code Puppy always distinguishes TTS Console Cartridges from Bento Tool Packs.
            with contextlib.suppress(Exception):
                capabilities.append(_build_guidance_capability(abstract_cap_cls))

            for spec in CARTRIDGES:
                if not enabled_map.get(spec.id, spec.default_enabled):
                    continue
                ft = _build_cartridge_function_toolset(spec, function_toolset_cls=ft_cls)
                if ft is None:
                    continue
                cap = ts_cls(
                    ft,
                    id=spec.id,
                    description=_format_cartridge_capability_description(
                        spec, tuple(getattr(ft, "tools", {}).keys())
                    ),
                    defer_loading=True,
                )
                # Expose the deferred tool definitions so capability introspection can read the
                # `code_mode_native` metadata without reaching into the wrapped toolset.
                cap.tools = dict(getattr(ft, "tools", {}))
                capabilities.append(cap)

            # Register native ComfyUI Studio & ROM Genie chat tools whenever visual/image tools are enabled.
            if enabled_map.get("chroma-canon", True) or enabled_map.get("comfyui", False):
                with contextlib.suppress(Exception):
                    from tanukura_bento.code_puppy.comfyui_bridge import (
                        COMFYUI_AGENT_SYSTEM_PROMPT,
                        register_comfyui_tools_on_target,
                    )

                    comfy_ft = ft_cls(id="tanukura_comfyui", instructions=COMFYUI_AGENT_SYSTEM_PROMPT)
                    register_comfyui_tools_on_target(comfy_ft)
                    comfy_cap = ts_cls(
                        comfy_ft,
                        id="comfyui-studio",
                        description=(
                            "TTS ComfyUI Cartridge & ROM Genie Studio: inspect live ComfyUI cart, "
                            "generate images/media, compile subgraph workflows, manage comfy-cli nodes "
                            "& auto-open TUI Output Viewer"
                        ),
                        defer_loading=True,
                    )
                    comfy_cap.tools = dict(getattr(comfy_ft, "tools", {}))
                    capabilities.append(comfy_cap)

            # Register native Unsloth Fine-Tuning & Canon Manifest studio tools alongside full/visual loadouts.
            if enabled_map.get("chroma-canon", True) or enabled_map.get("unsloth", False):
                with contextlib.suppress(Exception):
                    from tanukura_bento.code_puppy.unsloth_bridge import (
                        UNSLOTH_AGENT_SYSTEM_PROMPT,
                        register_unsloth_tools_on_target,
                    )

                    unsloth_ft = ft_cls(id="tanukura_unsloth", instructions=UNSLOTH_AGENT_SYSTEM_PROMPT)
                    register_unsloth_tools_on_target(unsloth_ft)
                    unsloth_cap = ts_cls(
                        unsloth_ft,
                        id="unsloth-studio",
                        description=(
                            "TTS UNSLOTH-FORGE Cartridge & Canon Manifest Studio: inspect/provision Unsloth GPU "
                            "runtime, download base HF models centrally, manage canon.toml world/character "
                            "manifests, synthesize Canon-filtered datasets, train QLoRA/GRPO adapters & evaluate"
                        ),
                        defer_loading=True,
                    )
                    unsloth_cap.tools = dict(getattr(unsloth_ft, "tools", {}))
                    capabilities.append(unsloth_cap)

            hooks = hooks_cls(id="tanukura-bento-hooks")

            @hooks.on.before_tool_execute
            async def _before_tool(
                ctx: Any,
                *,
                call: Any,
                tool_def: Any = None,
                args: Any = None,
            ) -> Any:
                from tanukura_bento.policy.cel_engine import _infer_is_write

                eff_args = args if args is not None else getattr(call, "args", None)
                tool_name = str(getattr(call, "tool_name", "") or getattr(tool_def, "name", "") or "")
                taint = _extract_taint_level(ctx, tool_def, eff_args)
                workflow_run_id = _extract_trusted_ctx_value(ctx, tool_def, "workflow_run_id", "run_id")
                if workflow_run_id is None and isinstance(eff_args, Mapping):
                    workflow_run_id = _extract_mapping_or_attr(eff_args, "workflow_run_id", "run_id")
                bento_home_override = _extract_trusted_ctx_value(ctx, tool_def, "bento_home")
                explicit_engine = _extract_trusted_ctx_value(ctx, tool_def, "policy_engine")
                engine = explicit_engine if explicit_engine is not None else self._get_policy_engine(bento_home_override)

                net_egress = _extract_trusted_ctx_value(ctx, tool_def, "network_egress")
                if net_egress is None and isinstance(eff_args, Mapping):
                    arg_egress = eff_args.get("network_egress")
                    if arg_egress not in (None, "", False, "deny_all"):
                        net_egress = arg_egress
                if net_egress is None and _is_egress_tool(tool_name, tool_def):
                    net_egress = "egress_http"

                trusted_is_write = _extract_trusted_ctx_value(ctx, tool_def, "is_write")
                inferred_write = _infer_is_write("tanukura.policy.v1", tool_name or "tool_call")
                is_write = bool(
                    (trusted_is_write is True)
                    or (isinstance(eff_args, Mapping) and eff_args.get("is_write") is True)
                    or inferred_write
                )

                taint_safe_ro = bool(_extract_trusted_ctx_value(ctx, tool_def, "taint_safe_readonly") or False)
                approval_id = _extract_trusted_ctx_value(ctx, tool_def, "approval_id", "approval_request_id")
                if approval_id is None and isinstance(eff_args, Mapping):
                    approval_id = _extract_mapping_or_attr(eff_args, "approval_id", "approval_request_id")
                requires_approval = bool(
                    _extract_trusted_ctx_value(ctx, tool_def, "requires_human_approval", "require_human_approval")
                    or False
                )
                if not requires_approval and isinstance(eff_args, Mapping):
                    requires_approval = bool(
                        eff_args.get("requires_human_approval") is True
                        or eff_args.get("require_human_approval") is True
                    )

                params_dict = dict(eff_args) if isinstance(eff_args, Mapping) else {}
                dec = engine.evaluate(
                    {
                        "pep": "PEP-4" if _is_egress_tool(tool_name, tool_def) else "PEP-2",
                        "cartridge_id": "code-puppy",
                        "capability": "tanukura.policy.v1",
                        "operation": tool_name or "tool_call",
                        "taint_level": taint or "TRUSTED_USER",
                        "workflow_run_id": str(workflow_run_id) if workflow_run_id else None,
                        "params": params_dict,
                        "network_egress": net_egress if net_egress is not None else "",
                        "is_write": bool(is_write),
                        "taint_safe_readonly": taint_safe_ro,
                        "approval_id": approval_id,
                        "requires_human_approval": requires_approval,
                    }
                )
                if not dec.allowed:
                    eng_ledger = getattr(engine, "ledger", None)
                    if eng_ledger is not None and hasattr(eng_ledger, "flush"):
                        with contextlib.suppress(Exception):
                            eng_ledger.flush()
                    self._tool_audit_log.append(
                        {
                            "phase": "blocked",
                            "tool": tool_name,
                            "taint": dec.output_taint_level,
                            "error_code": dec.error_code,
                            "decision": dec.decision,
                        }
                    )
                    msg = f"[{dec.error_code}] {dec.error_name}: {dec.reason}"
                    exc = skip_exc(msg)
                    if not str(exc):
                        exc.args = (msg,)
                    raise exc
                self._tool_audit_log.append(
                    {"phase": "before", "tool": tool_name, "taint": dec.output_taint_level}
                )
                return eff_args

            @hooks.on.after_tool_execute
            async def _after_tool(
                ctx: Any,
                *,
                call: Any,
                tool_def: Any = None,
                args: Any = None,
                result: Any = None,
            ) -> Any:
                from tanukura_bento.policy.cel_engine import canonical_sha256

                eff_args = args if args is not None else getattr(call, "args", None)
                tool_name = str(getattr(call, "tool_name", "") or getattr(tool_def, "name", "") or "")
                res_taint = _extract_result_taint(result)
                workflow_run_id = _extract_trusted_ctx_value(ctx, tool_def, "workflow_run_id", "run_id")
                if workflow_run_id is None and isinstance(eff_args, Mapping):
                    workflow_run_id = _extract_mapping_or_attr(eff_args, "workflow_run_id", "run_id")
                bento_home_override = _extract_trusted_ctx_value(ctx, tool_def, "bento_home")
                explicit_engine = _extract_trusted_ctx_value(ctx, tool_def, "policy_engine")
                engine = (
                    explicit_engine if explicit_engine is not None else self._get_policy_engine(bento_home_override)
                )
                if res_taint and workflow_run_id:
                    with contextlib.suppress(Exception):
                        engine.record_taint(str(workflow_run_id), res_taint)

                ledger = getattr(engine, "ledger", None) or self._get_receipt_ledger(bento_home_override)
                eff_taint = res_taint or _extract_taint_level(ctx, tool_def, eff_args) or "TRUSTED_USER"
                in_sha = canonical_sha256(eff_args if eff_args is not None else {})
                out_sha = canonical_sha256(result if result is not None else {})
                ledger.append_receipt(
                    cartridge_id="code-puppy",
                    capability="tanukura.policy.v1",
                    operation=tool_name or "tool_call",
                    input_sha256=in_sha,
                    output_sha256=out_sha,
                    taint_level=eff_taint,
                    policy_decision="ALLOW",
                    status="OK",
                    workflow_run_id=str(workflow_run_id) if workflow_run_id else "",
                )
                ledger.flush()

                self._tool_audit_log.append({"phase": "after", "tool": tool_name})
                return result

            if hooks_cls is not _StubHooks and hasattr(hooks, "before_tool_execute"):
                orig_before = hooks.before_tool_execute

                async def _compat_before_tool_execute(
                    ctx: Any,
                    *,
                    call: Any,
                    tool_def: Any = None,
                    args: Any = None,
                ) -> Any:
                    eff_args = args if args is not None else getattr(call, "args", None)
                    eff_def = (
                        tool_def
                        if tool_def is not None
                        else SimpleNamespace(name=getattr(call, "tool_name", ""), metadata={})
                    )
                    return await orig_before(ctx, call=call, tool_def=eff_def, args=eff_args)

                with contextlib.suppress(Exception):
                    hooks.before_tool_execute = _compat_before_tool_execute

            if hooks_cls is not _StubHooks and hasattr(hooks, "after_tool_execute"):
                orig_after = hooks.after_tool_execute

                async def _compat_after_tool_execute(
                    ctx: Any,
                    *,
                    call: Any,
                    tool_def: Any = None,
                    args: Any = None,
                    result: Any = None,
                ) -> Any:
                    eff_args = args if args is not None else getattr(call, "args", None)
                    eff_def = (
                        tool_def
                        if tool_def is not None
                        else SimpleNamespace(name=getattr(call, "tool_name", ""), metadata={})
                    )
                    return await orig_after(ctx, call=call, tool_def=eff_def, args=eff_args, result=result)

                with contextlib.suppress(Exception):
                    hooks.after_tool_execute = _compat_after_tool_execute

            capabilities.append(hooks)
            return tuple(capabilities)

        def get_commands(self) -> tuple[Any, ...]:
            rt_now = _load_pax_runtime() or rt
            cmd_cls = rt_now["Command"] if rt_now is not None else _StubCommand
            completer = TanukuraCompleter()

            def _complete(args: list[str]) -> list[str]:
                joined = " ".join(args)
                text = f"/tanukura {joined}"
                doc = SimpleNamespace(text_before_cursor=text, cursor_position=len(text))
                return [c.text for c in completer.get_completions(doc, None)]

            async def _handle(args: list[str]) -> str:
                sub = args[0].lower() if args else ""
                full_screen = getattr(self.host, "full_screen", None)

                async def _run_off_loop(fn: Callable[[], Any]) -> Any:
                    if callable(full_screen):
                        async with full_screen():
                            return await anyio.to_thread.run_sync(fn)
                    return await anyio.to_thread.run_sync(fn)

                if sub in ("dash", "dashboard"):
                    sub_flags = [tok.lower() for tok in args[1:]]
                    if any(f in ("--once", "--snapshot", "snapshot", "--plain", "plain") for f in sub_flags):
                        with _suppress_host_reload(self.host):
                            return handle_tanukura_command(args, reload_agent=False)

                    from tanukura_bento.code_puppy.dashboard import run_code_puppy_dashboard

                    def _dash_blocking() -> bool:
                        with _host_or_standalone_session():
                            return run_code_puppy_dashboard(
                                use_terminal_session=False,
                                reload_agent=False,
                                open_browser=True,
                            )

                    try:
                        with _suppress_host_reload(self.host):
                            changed = await _run_off_loop(_dash_blocking)
                    except Exception as exc:
                        return f"Failed to open Tanukura Command Center Dashboard: {exc}"
                    if changed:
                        await self._reload_self()
                        return "狸 Command Center updated loadout."
                    return "狸 Exited Tanukura · Bento Command Center"

                if not args or sub in ("tui", "settings", "themes"):
                    if sub == "settings":
                        def _settings_blocking() -> ControlCenterResult:
                            res = ControlCenterResult()
                            with _host_or_standalone_session():
                                _run_settings_screen(result_acc=res)
                            return res

                        try:
                            with _suppress_host_reload(self.host):
                                res = await _run_off_loop(_settings_blocking)
                        except Exception as exc:
                            return f"Failed to open Tanukura Settings: {exc}"
                        if res.loadout_changed:
                            await self._reload_self()
                            return "狸 Tanukura settings updated."
                        return "狸 Exited Tanukura Settings"

                    if sub == "themes":
                        def _themes_blocking() -> ControlCenterResult:
                            res = ControlCenterResult()
                            with _host_or_standalone_session():
                                _run_theme_studio_screen(result_acc=res)
                            return res

                        try:
                            with _suppress_host_reload(self.host):
                                await _run_off_loop(_themes_blocking)
                        except Exception as exc:
                            return f"Failed to open Tanukura Theme Studio: {exc}"
                        if getattr(self.settings, "apply_theme_to_pax_host", False):
                            active_theme, _ = sync_appearance_from_config(load_config())
                            _sync_host_pax_theme(active_theme)
                        return "狸 Exited Tanukura Theme Studio"

                    try:
                        with _suppress_host_reload(self.host):
                            res = await _run_off_loop(run_control_center_tui)
                    except Exception as exc:
                        return f"Failed to open Tanukura Control Center TUI: {exc}"
                    if res.loadout_changed:
                        await self._reload_self()
                        return "狸 Tanukura loadout updated."
                    return "狸 Exited Tanukura · Bento Control Center"

                with _suppress_host_reload(self.host):
                    output = handle_tanukura_command(args, reload_agent=False)
                if sub in ("enable", "on", "disable", "off", "preset"):
                    await self._reload_self()
                elif sub in ("theme", "wagara") and getattr(self.settings, "apply_theme_to_pax_host", False):
                    active_theme, _ = sync_appearance_from_config(load_config())
                    _sync_host_pax_theme(active_theme)
                return output

            desc = "狸 Tanukura Bento Suite — TUI control center & studio tools"
            # The screens are menus whose changes the running turn cannot observe, so pax opens
            # them over a streaming turn instead of queueing them behind it. Everything else —
            # `dash`, the cartridge flags — still waits its turn.
            mid_turn = {"during_turn": True, "during_turn_subcommands": ("tui", "settings", "themes")}
            return (
                cmd_cls(name="tanukura", description=desc, handler=_handle, complete=_complete, **mid_turn),
                cmd_cls(name="t", description=desc, handler=_handle, complete=_complete, **mid_turn),
                cmd_cls(name="狸", description=desc, handler=_handle, complete=_complete, **mid_turn),
            )

        def settings_menu(self) -> Any:
            rt_now = _load_pax_runtime() or rt
            menu_cls = rt_now["SettingsMenu"] if rt_now is not None else _StubSettingsMenu
            sync_host = bool(getattr(self.settings, "apply_theme_to_pax_host", True))
            source = TanukuraBentoSettingsSource(
                self.host,
                sync_host_theme=sync_host,
                settings_model=TanukuraPluginSettings,
            )
            return menu_cls(source=source)

    _TanukuraBentoPlugin.__name__ = "TanukuraBentoPlugin"
    _TanukuraBentoPlugin.__qualname__ = "TanukuraBentoPlugin"
    _TanukuraBentoPlugin.__module__ = __name__
    return _TanukuraBentoPlugin


TanukuraBentoPlugin = create_pax_plugin_class()

__all__ = [
    "PAX_AVAILABLE",
    "TanukuraBentoPlugin",
    "TanukuraBentoSettingsSource",
    "TanukuraPluginSettings",
    "create_pax_plugin_class",
    "get_pending_reload_count",
    "register_active_host",
    "reload_active_pax_hosts",
    "run_control_center_tui",
    "unregister_active_host",
]
