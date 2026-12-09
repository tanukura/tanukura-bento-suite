"""pax's editor, wearing the Bento title bar with the drawer down the right-hand side.

`BentoEditorMixin` deliberately does *not* define `frame()` or `paint()`. pax's own layout
is what wraps a tall draft, scrolls it so the cursor stays on screen, opens the `/`
completion popup, takes bracketed paste, and turns each keystroke into a few changed cells.
A screen we draw ourselves cannot do any of that — painting the whole terminal from here is
exactly what broke completion, scrolling and paste before.

So the takeover is chrome only:

- the title bar owns the terminal's **first** row. pax pins its frame to the bottom of the
  alternate screen and fills the rows above it with the transcript, so a row handed to the
  `panel` slot lands just above the editor, near the bottom of the screen. The takeover
  therefore draws pax's transcript one row lower and stamps the wordmark over the row that
  is left, after every paint;
- while the drawer is out the screen splits. pax is told the chat's width — `output.size`
  reports it, and `frame()` gets a console of that width for the length of one call — so its
  transcript, draft and footer stay in the left pane, and the takeover stamps the gutter, the
  divider and the drawer down the right-hand columns after every paint. Closing the drawer
  hands pax the whole width back, which is a size change, so `render_diff` repaints the
  screen and no glyph of the drawer survives;
- on a terminal too narrow to split, the drawer falls back to pax's `panel` slot — the rows
  pinned above the queue — where it always fits;
- one key is ours: `Ctrl+D` on an empty prompt toggles the drawer, which is what the status
  row has been promising all along. With text in the prompt it stays pax's forward delete;
- the drawer's other chords are chords too: `alt+←`/`alt+→` narrow and widen it, and one
  chord per section turns that section on or off. Plain `+`/`-` would be typed into the
  prompt before any screen of ours saw them, so they resize nothing;
- a screenshot on the clipboard is named in the status row, because Windows Terminal eats
  `Ctrl+V` when there is no text to paste: `alt+v` is the chord that reaches pax's own
  clipboard-image paste;
- `held_pax_screen()` is the other seam: a Bento menu that takes the alternate screen for
  itself holds pax's surface first, so pax clears and repaints the whole screen on its way
  back instead of diffing onto whatever the scrollback was showing.

Both seams are on this editor's own surface; pax's classes are untouched, and its painter
still does the diffing. Everything else the user types, pastes, completes or cancels stays
pax's.
"""

from __future__ import annotations

import atexit
import json
import os
import socket
import subprocess
import threading
import time
import traceback
import urllib.request
import weakref
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from tanukura_tui.compute import ComputePanel
from tanukura_tui.console_deck import ConsoleDeckState, TtsPanel
from tanukura_tui.drawer import DRAWER_NARROW_KEYS, DRAWER_TOGGLE_KEY, DRAWER_WIDEN_KEYS, Drawer, drawer_key
from tanukura_tui.emulator_view import EmulatorPanel
from tanukura_tui.engine import ANIM_FRAME_S, truncate_ansi_cells
from tanukura_tui.pax import apply_theme_to_pax
from tanukura_tui.rom_genie_view import RomGeniePanel
from tanukura_tui.tui_config_view import TuiConfigPanel
from tanukura_tui.ui import get_active_theme

from tanukura_bento.code_puppy.banner_takeover import clear_terminal_scrollback
from tanukura_bento.code_puppy.cartridge_runtime import (
    _find_tensor_cli,
    audit_cheat_models_across_hosts,
    boot_cartridge_async,
    discover_catalog_models_and_targets,
    hotswap_cheat_code_async,
    persist_tts_deck_state,
    refresh_remote_host_models_async,
    shared_cartridge_library,
    shutdown_cartridge_async,
    stage_active_cheat_code,
)
from tanukura_bento.code_puppy.catalog import load_config, save_config, stop_spawned_hubs
from tanukura_bento.code_puppy.chat_tui import ChatFrame
from tanukura_bento.code_puppy.clipboard_image import clipboard_image_waiting
from tanukura_bento.code_puppy.drawer_panels import (
    DRAWER_PANELS,
    load_active_panel,
    load_drawer_ratio,
    save_active_panel,
    save_drawer_ratio,
)
from tanukura_bento.code_puppy.model_pipeline import (
    download_verify_and_link_models_async,
    probe_system_storage,
    resolve_and_link_cheat_models,
)
from tanukura_bento.code_puppy.telemetry import (
    compute_reading,
    install_status_telemetry,
    mark_prompt_sent,
    reset_all_time_cart_avg,
    stop_telemetry,
)
from tanukura_bento.code_puppy.template_preview import (
    build_cheat_braille_preview,
    build_output_viewer_preview,
)
from tanukura_bento.code_puppy.tensor_panel import TensorPanel  # background tensor_feed for Spark metrics
from tanukura_bento.code_puppy.ui_sfx import shutdown_sfx

__all__ = [
    "BentoEditorMixin",
    "bento_editor_class",
    "current_editor",
    "current_frame",
    "current_tensor_panel",
    "held_pax_screen",
    "install_tui_takeover",
    "set_frame",
    "shutdown_runtime",
]

_SAVE_CURSOR = "\x1b7"
_RESTORE_CURSOR = "\x1b8"
"""DECSC/DECRC: the chrome stamps write over pax's cells, so the caret goes back where pax left it."""

_CLIPBOARD_POLL_S = 0.5
"""How often the clipboard is asked whether a screenshot is waiting; the probe never opens it."""
_DRAWER_ANIM_INTERVAL_S = 0.10
"""Right-drawer background animation cadence (~10 FPS) to keep typing lag-free on ConPTY."""
_TYPING_QUIET_WINDOW_S = 0.16
"""Pause background drawer re-renders briefly while the user is actively typing in chat."""

_CLIPBOARD_HINT = "clipboard image · alt+v"

_STATE: dict[str, Any] = {"frame": None, "editor": None, "tensor": None}
_SHUTDOWN_LOCK = threading.Lock()
_LOCAL_TENSOR_PORTS = (8765, 8766)


def _port_listening(port: int, timeout: float = 0.15) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _other_tensor_clients_active(status_port: int = 8765) -> bool:
    """Return True if another live Code Puppy window still holds a lease on `serve-status`."""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{status_port}/clients", timeout=0.35) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace") or "{}")
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    my_pid = os.getpid()
    for entry in data.values():
        if isinstance(entry, dict):
            pid = entry.get("pid")
            if pid is None or pid != my_pid:
                return True
    return False


def _post_loopback_shutdown(port: int, timeout: float = 0.45) -> bool:
    """Ask a local `tanukura-tensor` HTTP daemon (`serve-bridge` / `serve-status`) to bow out cleanly."""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(f"http://127.0.0.1:{port}/shutdown", data=b"{}", method="POST")
        with opener.open(req, timeout=timeout):
            return True
    except OSError:
        return False


def _stop_local_tensor_services_if_last_client() -> bool:
    """Stop local `tanukura-tensor` Python services (`serve-status` & `serve-bridge`) when last window exits.

    Strictly local Windows services only — never touches the remote GB10 TensorFold cluster or LM Studio.
    """
    status_env = (os.environ.get("TANUKURA_TENSOR_STATUS_URL") or "").strip().lower()
    if status_env in ("off", "0", "false", "none") or os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    if _other_tensor_clients_active(8765):
        return False
    if not any(_port_listening(p) for p in _LOCAL_TENSOR_PORTS):
        return False

    # Fast path (~50ms, works even inside Windows CTRL_CLOSE_EVENT's 5-second window without spawning python.exe):
    # ask serve-bridge (8766) then serve-status (8765) to shut down cleanly over loopback HTTP.
    asked = False
    for port in (8766, 8765):
        if _port_listening(port):
            asked = _post_loopback_shutdown(port) or asked
    if asked:
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            if not any(_port_listening(p) for p in _LOCAL_TENSOR_PORTS):
                return True
            time.sleep(0.05)
        if not any(_port_listening(p) for p in _LOCAL_TENSOR_PORTS):
            return True

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    commands: list[tuple[list[str], str | None]] = []
    cli = _find_tensor_cli()
    if cli:
        commands.append(([cli, "services", "stop", "--heal"], None))
    try:
        from tanukura_tui import tensor_addon

        addon_dir = tensor_addon.default_dir()
        addon_py = tensor_addon.venv_python(addon_dir)
        if addon_py is not None:
            commands.append(([str(addon_py), "-m", "tanukura_tensor.cli", "services", "stop", "--heal"], str(addon_dir)))
    except Exception:  # noqa: BLE001
        pass

    stopped_any = asked
    for argv, cwd in commands:
        if not any(_port_listening(p) for p in _LOCAL_TENSOR_PORTS):
            return True
        try:
            proc = subprocess.run(
                argv,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=12.0,
                check=False,
                creationflags=creationflags,
            )
            if proc.returncode != 0 and "--heal" in argv:
                proc = subprocess.run(
                    [a for a in argv if a != "--heal"],
                    cwd=cwd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=12.0,
                    check=False,
                    creationflags=creationflags,
                )
            if proc.returncode == 0:
                stopped_any = True
                if not any(_port_listening(p) for p in _LOCAL_TENSOR_PORTS):
                    break
        except (OSError, subprocess.SubprocessError):
            pass
    return stopped_any


def shutdown_runtime(*, stop_local_services: bool = True) -> None:
    """Gracefully stop background threads, SFX/hub children, and local tensor services on exit.

    Idempotent and fast-bounded; invoked on Pax `on_session_end` (`/exit`), `pup_entry.py` exit,
    and interpreter `atexit` so no stray Python processes linger after exiting Code Puppy.
    """
    with _SHUTDOWN_LOCK:
        stop_telemetry()
        tensor = _STATE.get("tensor")
        if tensor is not None:
            try:
                if hasattr(tensor, "stop_services"):
                    tensor.stop_services()
                else:
                    tensor.feed.stop()
            except Exception:  # noqa: BLE001
                pass
        try:
            from tanukura_tui import tensor_supervisor

            sup = tensor_supervisor.current()
            if sup is not None:
                sup.stop()
        except Exception:  # noqa: BLE001
            pass
        shutdown_sfx()
        stop_spawned_hubs()
        if stop_local_services:
            _stop_local_tensor_services_if_last_client()


atexit.register(shutdown_runtime)


def set_frame(frame: ChatFrame) -> None:
    """Choose the frame whose drawer owns the right-hand column of every Bento editor."""
    _STATE["frame"] = frame


def _persist_tui_appearance(state: dict[str, Any]) -> None:
    """Persist live edits from the `TUI CONFIGURATIONS` tab to `config.json` and sync Pax."""
    try:
        # Read disk config WITHOUT re-syncing appearance, so live in-memory edits are never reverted!
        try:
            cfg = load_config(sync_appearance=False)
        except TypeError:
            cfg = load_config()
        cfg["look_style"] = str(state["look_style"])
        cfg["theme"] = str(state["theme"])
        cfg["background_style"] = str(state["background_style"])
        settings = cfg.get("settings")
        if not isinstance(settings, dict):
            settings = {}
            cfg["settings"] = settings
        settings["wave_animation"] = bool(state["wave_animation"])
        settings["wave_count"] = int(state["wave_count"])
        settings["rain_intensity"] = str(state["rain_intensity"])
        if "reflective_surface" in state:
            settings["reflective_surface"] = bool(state["reflective_surface"])
        if "extended_edge_fade" in state:
            settings["extended_edge_fade"] = bool(state["extended_edge_fade"])
        if "acrylic_material" in state:
            settings["acrylic_material"] = bool(state["acrylic_material"])
        if "acrylic_opacity" in state:
            settings["acrylic_opacity"] = int(state["acrylic_opacity"])
        if "bento_spacing" in state:
            settings["bento_spacing"] = str(state["bento_spacing"])
        if "tensor_legend_enabled" in state:
            settings["tensor_legend_enabled"] = bool(state["tensor_legend_enabled"])
        if isinstance(state.get("tensor_bento_order"), list):
            settings["tensor_bento_order"] = [str(bid) for bid in state["tensor_bento_order"]]
        if isinstance(state.get("tensor_bento_enabled"), dict):
            settings["tensor_bento_enabled"] = {
                str(k): bool(v) for k, v in state["tensor_bento_enabled"].items()
            }
        save_config(cfg)
    except Exception:  # noqa: BLE001 - a read-only config must never block live appearance preview
        pass
    try:
        apply_theme_to_pax(get_active_theme())
    except Exception:  # noqa: BLE001 - Pax may be absent in standalone/headless runs
        pass


_THREAD_HOOK_INSTALLED = False


def _install_quiet_thread_excepthook() -> None:
    """Redirect background-thread tracebacks to a log file while the full-screen TUI is active.

    Prevents daemon threads (such as Python's internal `subprocess._readerthread`) from writing raw
    red tracebacks directly to `sys.stderr` mid-ANSI-frame and corrupting Puppy's split screen.
    """
    global _THREAD_HOOK_INSTALLED  # noqa: PLW0603
    if _THREAD_HOOK_INSTALLED or os.environ.get("PYTEST_CURRENT_TEST"):
        return
    _THREAD_HOOK_INSTALLED = True
    prev_hook = threading.excepthook

    def _quiet_hook(args: threading.ExceptHookArgs) -> None:
        if current_editor() is None:
            prev_hook(args)
            return
        try:
            from tanukura_bento.code_puppy.catalog import get_puppy_runtime_state_dir

            log_path = get_puppy_runtime_state_dir() / "tanukura" / "tui_threads.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            tname = getattr(args.thread, "name", "unknown")
            tb = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
            with log_path.open("a", encoding="utf-8", errors="replace") as fh:
                fh.write(f"--- thread {tname} ---\n{tb}\n")
        except Exception:  # noqa: BLE001
            pass

    threading.excepthook = _quiet_hook


_CONSOLE_CLOSE_HANDLER_REF: Any = None


def _install_windows_console_close_handler() -> None:
    """Run `shutdown_runtime()` on Windows `CTRL_CLOSE_EVENT` (clicking terminal X) where `atexit` does not fire."""
    global _CONSOLE_CLOSE_HANDLER_REF  # noqa: PLW0603
    if os.name != "nt" or _CONSOLE_CLOSE_HANDLER_REF is not None or os.environ.get("PYTEST_CURRENT_TEST"):
        return
    try:
        import ctypes

        handler_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_uint)

        def _on_ctrl(ctrl_type: int) -> bool:
            # 2 = CTRL_CLOSE_EVENT, 5 = CTRL_LOGOFF_EVENT, 6 = CTRL_SHUTDOWN_EVENT
            if ctrl_type in (2, 5, 6):
                try:
                    shutdown_runtime()
                except Exception:  # noqa: BLE001
                    pass
            return False  # allow Windows to finish closing the console immediately

        cb = handler_type(_on_ctrl)
        if ctypes.windll.kernel32.SetConsoleCtrlHandler(cb, True):
            _CONSOLE_CLOSE_HANDLER_REF = cb
    except Exception:  # noqa: BLE001
        pass


def current_frame() -> ChatFrame:
    """The frame every Bento editor shares, created on first use, wired to the real telemetry."""
    _install_quiet_thread_excepthook()
    _install_windows_console_close_handler()
    if _STATE["frame"] is None:
        saved_ratio = load_drawer_ratio()
        library = shared_cartridge_library()
        models, targets = discover_catalog_models_and_targets()
        deck: ConsoleDeckState
        rom_genie: RomGeniePanel

        def _on_start_download_job(cart: Any, cheat: Any, job: Any) -> None:
            def _progress(msg: str) -> None:
                rom_genie.status_message = msg

            def _done(res: Any) -> None:
                rom_genie.last_pipeline_plan = res
                rom_genie.status_message = res.summary
                deck.cheat_status = res.summary
                try:
                    staged = stage_active_cheat_code(cart, cheat)
                    raw_warns = staged.get("warnings")
                    deck.host_warnings = tuple(str(w) for w in raw_warns) if isinstance(raw_warns, list) else ()
                    if not deck.host_warnings and deck.booted and deck.inserted is not None and deck.inserted.cart_id == cart.cart_id:
                        present = int(staged.get("models_present") or 0)
                        total = int(staged.get("models_total") or 0)
                        if total > 0:
                            deck.set_boot_result(True, "ok", f"{cart.name} ONLINE · {present}/{total} models · {cheat.code}")
                except Exception:  # noqa: BLE001
                    pass

            download_verify_and_link_models_async(
                cart,
                cheat,
                job.plan,
                job=job,
                on_progress=_progress,
                on_complete=_done,
            )

        def _open_output_file(file_path: str) -> None:
            p = Path(file_path)
            if not p.is_file():
                return
            try:
                if os.name == "nt":
                    os.startfile(str(p))  # type: ignore[attr-defined]
                else:
                    import webbrowser

                    webbrowser.open(p.as_uri())
            except Exception:  # noqa: BLE001
                pass

        deck = ConsoleDeckState(
            library,
            on_boot=boot_cartridge_async,
            on_shutdown=shutdown_cartridge_async,
            on_cheat_swap=hotswap_cheat_code_async,
            on_resolve_models=resolve_and_link_cheat_models,
            on_start_download=_on_start_download_job,
            on_open_output_file=_open_output_file,
            on_state_change=persist_tts_deck_state,
        )
        tts = TtsPanel(
            deck,
            preview_provider=build_cheat_braille_preview,
            output_preview_provider=build_output_viewer_preview,
        )

        def _on_download_models(cart: Any, cheat: Any, plan: Any) -> str:
            from tanukura_tui.rom_genie import ModelDownloadJob

            job = ModelDownloadJob.from_plan(cart.cart_id, cart.name, cheat.code, cheat.name, plan)
            deck.download_job = job
            _on_start_download_job(cart, cheat, job)
            return f"★ Downloading {len(plan.missing_items)} model(s) -> cipher-crest SHA-256 -> hard-link…"

        rom_genie = RomGeniePanel(
            deck,
            models=models,
            audit_provider=audit_cheat_models_across_hosts,
            on_refresh_hosts=refresh_remote_host_models_async,
            disk_provider=lambda: probe_system_storage()[0],
            on_resolve_models=resolve_and_link_cheat_models,
            on_download_models=_on_download_models,
            preview_provider=build_cheat_braille_preview,
            output_preview_provider=build_output_viewer_preview,
        )
        emulator = EmulatorPanel(library, models=models, targets=targets)
        tui_config = TuiConfigPanel(
            on_change=_persist_tui_appearance,
            on_reset_cart_avg=reset_all_time_cart_avg,
        )
        remembered = load_active_panel()
        initial_tab = remembered if remembered in DRAWER_PANELS else DRAWER_PANELS[0]
        _STATE["frame"] = ChatFrame(
            drawer=Drawer(ratio=saved_ratio) if saved_ratio is not None else Drawer(),
            compute=ComputePanel(console_deck=deck),
            compute_source=compute_reading,
            tts=tts,
            rom_genie=rom_genie,
            emulator=emulator,
            tui_config=tui_config,
            active_panel=initial_tab,
        )
        # Keep TensorPanel's background feed running so Spark SSH/GPU metrics populate TENSOR Bentos,
        # without adding a duplicate old Tensor tab — tabs are [TENSOR] | TTS | ROM GENIE | EMULATOR | TUI CONFIGURATIONS.
        _STATE["tensor"] = TensorPanel()
        _STATE["tensor"].start_services()
        _STATE["tensor"].feed.start()
        try:
            from tanukura_tui import tensor_supervisor

            sup = tensor_supervisor.current()
            if sup is not None:
                sup.install_exit_hooks()
        except Exception:  # noqa: BLE001
            pass
    return _STATE["frame"]


def current_tensor_panel() -> TensorPanel | None:
    """The drawer's tensor section, once a frame exists (`/t tensor temp` updates it live)."""
    return _STATE.get("tensor")


def current_editor() -> Any | None:
    """The Bento editor pax built last, while it is still alive; `None` before the first one."""
    reference = _STATE["editor"]
    return reference() if reference is not None else None


@contextmanager
def held_pax_screen() -> Iterator[None]:
    """Step pax off the alternate screen while a menu of ours takes the terminal.

    A menu that enters and leaves the alternate screen behind pax's back leaves pax believing
    it still owns one: its next paint writes a diff onto the main screen, over whatever the
    scrollback was showing, and the chrome lands on top of that. Holding the surface first
    makes pax leave its screen and forget its last frame, so it clears and repaints everything
    on its way back — the conversation where it was, the title bar back on row 1. This is what
    pax's own menus do for themselves (`full_terminal`); a plugin command gets no such hold.
    """
    output = getattr(current_editor(), "output", None)
    held = getattr(output, "held", None)
    if not callable(held):
        yield  # no live editor, or a surface that does not hold: nothing to step out of
        return
    with held():
        yield


class _NarrowConsole:
    """The console pax's `frame()` sees while the drawer holds the right-hand side.

    `frame()` reads `self.console.size` for the rows it builds, so a width is all it takes
    for the draft to wrap and the cursor to scroll inside the left pane. Everything else —
    `file`, and whatever else pax asks of its console — goes to the real one.
    """

    def __init__(self, console: Any, width: int) -> None:
        object.__setattr__(self, "_console", console)
        object.__setattr__(self, "_width", width)

    @property
    def size(self) -> tuple[int, int]:
        console = object.__getattribute__(self, "_console")
        return object.__getattribute__(self, "_width"), int(console.size[1])

    def __getattr__(self, name: str) -> Any:
        return getattr(object.__getattribute__(self, "_console"), name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name.startswith("_"):
            object.__setattr__(self, name, value)
        else:
            setattr(object.__getattribute__(self, "_console"), name, value)


class BentoEditorMixin:
    """Add the Bento title bar, drawer column and Ctrl+D to a `LivePrompt` without taking its screen away."""

    def __init__(self, **kwargs: Any) -> None:
        kwargs_with_fs = dict(kwargs)
        kwargs_with_fs["full_screen"] = True
        try:
            super().__init__(**kwargs_with_fs)
        except TypeError:
            # Fail-open if a future pydantic-ai-pax removes or renames `full_screen`.
            super().__init__(**kwargs)
        _STATE["editor"] = weakref.ref(self)
        self.bento = current_frame()
        # Every new editor session starts with a clean chat pane and cleared prior terminal scrollback.
        self.bento.transcript.clear()
        self.bento.scroll = 0
        if getattr(self.console, "is_terminal", False):
            clear_terminal_scrollback(getattr(self.console, "file", None))
        if getattr(self, "output", None) is not None:
            with suppress(Exception):
                self.output.full_screen = True
        self._terminal = self.console  # the real console: pax may only ever see a narrowed size
        self._pax_panel = getattr(self, "panel", None)
        if callable(self._pax_panel):
            self.panel = self._bento_panel
        self._drawer_dirty = True
        self._drawer_cache_key: tuple[Any, ...] | None = None
        self._drawer_last_lines: list[str] = []
        self._drawer_last_left_w: int = -1
        self._drawer_rendered_at: float = -1.0
        self._typing_until: float = -1.0
        self._stamped_this_tick: bool = False
        self._header_row = self._install_header_row()
        self._install_frame_split()
        self._pax_feed = getattr(self, "feed", None)
        if callable(self._pax_feed):
            self.feed = self._bento_feed
            keys = getattr(self, "keys", None)
            if getattr(keys, "feed", None) is not None:
                keys.feed = self._bento_feed

    # -- the panel slot ------------------------------------------------------

    def _bento_panel(self, glyph: str) -> tuple[str, ...]:
        """Bento's status row, then whatever pax wanted in its panel.

        The drawer gets its own column whenever the screen can split; on a narrow terminal
        it rides above the editor instead, where it always fits. `glyph` is pax's own
        spinner frame: it goes straight back to pax's rows and is never drawn on Bento's,
        which spins Tanukura's motif instead of a second spinner. The title bar stays out
        unless the top row could not be taken for it, and the hint drops the `+/- width`
        chords, which type as text here rather than resize anything.
        """
        pax_rows = tuple(self._pax_panel(glyph)) if self._pax_panel else ()
        try:
            width = self._terminal_size()[0]
            if self._splits():
                bento_rows = tuple(self.bento.status_rows(width))
            else:
                bento_rows = tuple(self.bento.panel_rows(width, title=not self._header_row))
        except Exception:  # noqa: BLE001 - a pretty drawer is never worth a broken prompt
            return pax_rows
        return (*bento_rows, *pax_rows)

    # -- the takeover's own cells -------------------------------------------

    def _install_header_row(self) -> bool:
        """Take the terminal's first row for the title bar; `False` when the surface cannot spare it.

        pax draws the transcript into `frame.region(Rect(0, 0, width, bottom))` and pins its
        own rows below that. Wrapping this editor's view to draw one row lower leaves row 1
        blank, and wrapping this editor's `_paint` stamps the wordmark there — and the
        drawer's column — once the diff has been written, so both survive scrolling,
        resizes and full repaints alike.
        """
        output = self.output
        paint = getattr(output, "_paint", None)
        view = getattr(output, "view", None)
        draw = getattr(view, "draw", None)
        if not callable(paint) or not callable(draw) or getattr(output, "_bento_header", False):
            return False

        def draw_below_header(region: Any, focused: bool) -> None:
            rect = region.rect
            if rect.height > 1:
                # The same kind of rect, one row down and one row shorter: row 1 is ours.
                region = region.buffer.region(type(rect)(rect.x, rect.y + 1, rect.width, rect.height - 1))
            draw(region, focused)

        def paint_with_chrome(*, modes: bool = False) -> None:
            was_screen = bool(getattr(output, "_screen", False))
            had_prev = getattr(output, "_previous", None) is not None
            paint(modes=modes)
            # Pax passes `modes=True` on every `PromptSurface.paint()` (even single-char chat edits!).
            # Only an alt-screen re-entry (`not was_screen`) or reset (`_previous is None`) wipes the right pane.
            full_redraw = (not was_screen) or (hasattr(output, "_previous") and not had_prev)
            self._stamped_this_tick = True
            self._stamp_chrome(full=full_redraw)

        view.draw = draw_below_header
        output._paint = paint_with_chrome
        output._bento_header = True
        self._dedupe_transcript_banner()
        return True

    def _dedupe_transcript_banner(self) -> None:
        """Drop any leading `TANUKURA · BENTO` banner line from pax's transcript once Row 1 owns the title."""
        transcript = getattr(self.output, "transcript", None)
        if transcript is None:
            transcript = getattr(getattr(self.console, "file", None), "transcript", None)
        items = getattr(transcript, "_items", None)
        if not items:
            return
        while items:
            head = items[0]
            plain = ""
            text_obj = getattr(head, "text", head)
            if hasattr(text_obj, "plain"):
                plain = str(text_obj.plain)
            else:
                plain = str(text_obj)
            stripped = plain.strip()
            if not stripped or "TANUKURA · BENTO" in stripped:
                items.popleft()
                if "TANUKURA · BENTO" in stripped:
                    break
            else:
                break

    def _install_frame_split(self) -> bool:
        """Let pax lay itself out in the chat's columns, without replacing `frame()`.

        `frame()` builds its rows from `self.console.size`, so the wrapper hands pax a
        console that reports the narrowed width for the length of one call: the draft wraps
        and the cursor scrolls inside the left pane, and every row stays pax's own.
        `output.size` is narrowed the same way, which is what makes the surface paint the
        transcript into the left pane in the first place.
        """
        pax_frame = getattr(self, "frame", None)
        if not callable(pax_frame):
            return False

        def frame_in_the_left_pane() -> tuple[str, ...]:
            width, _ = self._bento_size()
            if width >= self._terminal_size()[0]:
                return pax_frame()
            console, self.console = self.console, _NarrowConsole(self._terminal, width)
            try:
                return pax_frame()
            finally:
                self.console = console

        self.frame = frame_in_the_left_pane
        self.output.size = self._bento_size
        return True

    def _now_ts(self) -> float:
        clk = getattr(self, "clock", None)
        if callable(clk):
            try:
                return float(clk())
            except Exception:  # noqa: BLE001
                pass
        return time.monotonic()

    def _stamp_chrome(self, *, full: bool = False) -> None:
        """Restore the takeover's own cells after pax's diff: the title bar, then changed drawer rows.

        The stamps leave the terminal's cursor wherever the last cell was written — the drawer's
        bottom-right corner, blinking there until the next frame — so the caret is saved before
        them and restored after, back where pax drew it.
        """
        output = self.output
        stream = getattr(output, "output", None)
        if stream is None or not getattr(output, "_screen", False):
            return  # inline panel: the launch banner already owns the top of the scrollback
        header = self._header_row_payload()
        column = self._column_payload(full=full)
        if not header and not column:
            return
        payload = f"{_SAVE_CURSOR}{header}{column}{_RESTORE_CURSOR}"
        stream.write(payload)
        stream.flush()

    def _header_row_payload(self) -> str:
        """The title bar, positioned on the terminal's first row; empty when there is no row to take."""
        try:
            width = max(1, int(self._terminal.size[0]))
            row = truncate_ansi_cells(self.bento.title_bar(width), width)
        except Exception:  # noqa: BLE001 - a pretty header is never worth a broken prompt
            return ""
        return f"\x1b[?2026h\x1b[1;1H{row}\x1b[0m\x1b[K\x1b[?2026l"

    def _column_payload(self, *, full: bool = False) -> str:
        """The drawer down the right-hand columns; cached & row-diffed to keep typing lag-free."""
        try:
            width, rows = self._terminal_size()
            if not self._splits():
                self._drawer_cache_key = None
                self._drawer_last_lines = []
                self._drawer_last_left_w = -1
                return ""  # drawer closed, no title row to sit under, or terminal too narrow

            now = self._now_ts()
            drawer = self.bento.drawer
            cache_key = (
                width,
                rows,
                self.bento.active_panel,
                bool(drawer.visible),
                round(float(drawer.ratio), 4),
                bool(self.bento.drawer_focus),
            )
            geometry_or_mode_changed = (
                full
                or self._drawer_dirty
                or cache_key != self._drawer_cache_key
                or not self._drawer_last_lines
            )
            anim_due = (
                now >= self._typing_until
                and (
                    self._drawer_rendered_at < 0.0
                    or (now - self._drawer_rendered_at) >= _DRAWER_ANIM_INTERVAL_S
                )
            )

            if not geometry_or_mode_changed and not anim_due:
                # Chat-only incremental paint or between drawer animation frames: pax only touched
                # columns 1..left_width, so the right-hand drawer on screen is already up to date!
                return ""

            split = self.bento.split_column(width, rows - 1)
            if split is None:
                self._drawer_cache_key = None
                self._drawer_last_lines = []
                self._drawer_last_left_w = -1
                return ""
            left_width, lines = split
            prev_lines = self._drawer_last_lines
            force_all = (
                geometry_or_mode_changed
                or left_width != self._drawer_last_left_w
                or len(prev_lines) != len(lines)
            )

            self._drawer_cache_key = cache_key
            self._drawer_last_lines = list(lines)
            self._drawer_last_left_w = left_width
            self._drawer_rendered_at = now
            self._drawer_dirty = False
        except Exception:  # noqa: BLE001 - a pretty drawer is never worth a broken prompt
            return ""

        changed = [
            (row, line)
            for row, line in enumerate(lines)
            if force_all or prev_lines[row] != line
        ]
        if not changed:
            return ""
        payload = ["\x1b[?2026h"]
        payload.extend(f"\x1b[{row + 2};{left_width + 1}H{line}\x1b[0m" for row, line in changed)
        payload.append("\x1b[?2026l")
        return "".join(payload)

    # -- the frame clock -----------------------------------------------------

    def tick(self) -> float:
        """Run pax's refresh loop on Tanukura's frame clock, not pax's idle one.

        pax repaints once a second when nothing is happening (`IDLE_REPAINT`), which is why
        anything counted in frames — the spinner, the drawer's Wagara canvas — crawled the
        moment nobody typed. Keeping `_animated_at` fresh puts the editor on pax's animated
        cadence, the short wait makes that cadence Tanukura's, and the chrome is stamped every
        frame so the canvas moves even when pax's own rows are identical and it skips the diff.
        A suspended editor stays pax's business: nothing of ours is on screen to animate.
        """
        if getattr(self, "_suspended", False):
            return super().tick()
        self._animated_at = self.clock()
        self._stamped_this_tick = False
        wait = super().tick()
        self._poll_clipboard()
        if not self._stamped_this_tick:
            self._stamp_chrome()
        return min(wait, ANIM_FRAME_S)

    def _poll_clipboard(self) -> None:
        """Name the chord that attaches a copied screenshot, while one is waiting.

        Windows Terminal pastes the clipboard's text itself and sends nothing at all for an
        image, so `Ctrl+V` never reaches pax with a screenshot and the prompt stays empty.
        `alt+v` does reach it, and pax's own clipboard-image paste runs on that — so the
        status row says so instead of leaving the user to guess. The probe only asks whether
        an image format is on the clipboard, which needs no clipboard lock and no decode.
        """
        now = self.clock()
        if now - getattr(self, "_clipboard_polled_at", -_CLIPBOARD_POLL_S) < _CLIPBOARD_POLL_S:
            return
        self._clipboard_polled_at = now
        waiting = clipboard_image_waiting()
        if waiting != getattr(self, "_clipboard_waiting", False):
            self._clipboard_waiting = waiting
            self.bento.notice = _CLIPBOARD_HINT if waiting else ""

    # -- geometry ------------------------------------------------------------

    def _terminal_size(self) -> tuple[int, int]:
        """The real terminal, `(width, rows)`, whatever pax's frame is being told."""
        width, rows = self._terminal.size
        return max(1, int(width)), max(1, int(rows))

    def _splits(self) -> bool:
        """Whether the drawer takes a column beside the chat, rather than the panel slot above it."""
        width, _ = self._terminal_size()
        return self._chat_width() < width

    def _chat_width(self) -> int:
        """Columns the chat keeps: the drawer's side is taken off while it is out."""
        width, _ = self._terminal_size()
        if not self._header_row:
            return width  # no title row to sit under, so the drawer stays in the panel slot
        return self.bento.split_width(width)

    def _bento_size(self) -> tuple[int, int]:
        """The size pax should lay itself out in: the chat's columns, the terminal's rows."""
        width, rows = self._terminal_size()
        try:
            return self._chat_width(), rows
        except Exception:  # noqa: BLE001 - a broken drawer is never worth a broken prompt
            return width, rows

    # -- keys ----------------------------------------------------------------

    def _bento_feed(self, key: str, data: str = "") -> None:
        """pax's key routing, with the drawer's chords taken out of it first.

        pax's `Ctrl+D` deletes forward, and raises `EOFError` when there is nothing to delete,
        which quits the session. That is a poor fit for a screen whose status row offers
        `ctrl+d drawer`, so an empty prompt toggles the drawer instead. Anything typed into
        the prompt keeps pax's forward delete.

        The rest are chords the prompt has no use for: `alt+←`/`alt+→` resize the drawer, and
        the tab chords select, cycle and jump panels — the choice is remembered for the next
        session. Plain `+`/`-` are left alone, because they are text.
        """
        if key == DRAWER_TOGGLE_KEY and not self._draft_text():
            self.bento.drawer.toggle()
            if not self.bento.drawer.visible:
                self.bento.set_drawer_focus(False)
            self._drawer_dirty = True
            self.paint()
            return
        if key in (*DRAWER_NARROW_KEYS, *DRAWER_WIDEN_KEYS):
            drawer_key(self.bento.drawer, key)
            save_drawer_ratio(self.bento.drawer.ratio)
            self._drawer_dirty = True
            self.paint()
            return
        if self.bento.panel_key(key):
            save_active_panel(self.bento.active_panel)
            self._drawer_dirty = True
            self.paint()
            return
        if self.bento.drawer_focus:
            self.bento.handle_drawer_focus_key(key, data)
            self._drawer_dirty = True
            self.paint()
            return
        # Normal chat keystroke: pause background drawer animation briefly so typing feels instant
        self._typing_until = self._now_ts() + _TYPING_QUIET_WINDOW_S
        if key == "enter":
            draft = self._draft_text().strip()
            if draft:
                mark_prompt_sent()
        if key == "paste" and not data and clipboard_image_waiting():
            # Some terminals send an empty paste for a clipboard image instead of nothing at
            # all. pax's own clipboard-image path is what attaches it, notices and all.
            paste = getattr(self, "paste", None)
            if callable(paste):
                paste(None)
                return
        self._pax_feed(key, data)

    def _draft_text(self) -> str:
        """What the user has typed, as far as the editor will say."""
        return getattr(getattr(self, "buffer", None), "text", "") or ""


def bento_editor_class(base: type) -> type:
    """`BentoEditorMixin` over `base`, so tests can drive it with a stand-in editor."""
    return type("BentoEditor", (BentoEditorMixin, base), {"__module__": __name__})


def install_tui_takeover(frame: ChatFrame | None = None) -> bool:
    """Point pax's `Terminal` at the Bento editor; `False` when pax is not installed.

    Set ``TANUKURA_NO_TUI_TAKEOVER`` to keep Code Puppy's own chat screen.
    """
    if os.environ.get("TANUKURA_NO_TUI_TAKEOVER"):
        return False
    install_status_telemetry()  # the drawer's compute counters come from pax's own status row
    if frame is not None:
        set_frame(frame)
    try:
        from pydantic_ai_pax.ui.prompt import terminal as pax_terminal
        from pydantic_ai_pax.ui.prompt.live_prompt import LivePrompt

        base = getattr(pax_terminal, "LivePrompt", LivePrompt)
        if not isinstance(base, type) or issubclass(base, BentoEditorMixin):
            return False
        pax_terminal.LivePrompt = bento_editor_class(base)
        return True
    except Exception:  # noqa: BLE001 - Code Puppy's own runtime may be absent or refactored
        return False
