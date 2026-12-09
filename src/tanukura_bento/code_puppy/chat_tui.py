"""The Bento chat screen: header, conversation, collapsible drawer, spinner footer.

This is the screen `tanukura-tui` owns once it takes over Code Puppy's chat: the
conversation stops on the footer's first row, which is the Japanese spinner line,
and the drawer on the right graphs whatever the host pushes into it (the cluster, the box).

The drawer is a tab strip with one panel behind it: a panel is registered the first time it
has something to say, and its chord selects it. Cycling and jump chords pick a tab without
the prompt seeing them, so the drawer is switched from the chat rather than through `/t`.
The tab that was last picked is remembered per user, not per session. The chord list lives
on the drawer's own bottom row.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from tanukura_tui.canvas import default_role_sgr
from tanukura_tui.compute import ComputePanel, ComputeSample, ComputeSource
from tanukura_tui.console_deck import TtsPanel
from tanukura_tui.drawer import Drawer, drawer_key, key_label
from tanukura_tui.emulator_view import EmulatorPanel
from tanukura_tui.engine import (
    Key,
    compose_framed_screen,
    join_two_columns,
    truncate_ansi_cells,
)
from tanukura_tui.rom_genie_view import RomGeniePanel
from tanukura_tui.spinners import DEFAULT_SPINNER, resolve_spinner, spinner_frame
from tanukura_tui.tui_config_view import TuiConfigPanel
from tanukura_tui.ui import (
    ANSI_RESET,
    compute_pane_gutter,
    fg_hex,
    format_branded_heading,
    get_active_theme,
    is_tensor_legend_enabled,
    pane_divider,
    render_wagara_canvas,
    toggle_tensor_legend_visible,
    visual_cell_width,
)

from tanukura_bento.code_puppy.banner_takeover import SUBTITLE, WORDMARK
from tanukura_bento.code_puppy.drawer_panels import (
    DRAWER_FOCUS_KEYS,
    DRAWER_PANELS,
    FAVORITE_TOGGLE_KEYS,
    LEGEND_TOGGLE_KEYS,
    PANEL_CHORDS,
    PANEL_CYCLE_BACK_KEYS,
    PANEL_CYCLE_KEYS,
    PANEL_JUMP_KEYS,
    PANEL_TABS,
    format_hotkey_hint,
    panel_after,
    panel_at,
    render_tab_strip,
    tab_order,
)
from tanukura_bento.code_puppy.ui_sfx import play_drawer_result_sfx, play_sfx

__all__ = ["ChatFrame", "DrawerPanel", "MIN_SPLIT_COLUMNS", "ROLE_GLYPHS"]

ROLE_GLYPHS: dict[str, str] = {
    "user": "▸",
    "assistant": "狸",
    "tool": "⚙",
    "system": "·",
}

_ROLE_COLOURS: dict[str, str] = {
    "user": "action",
    "assistant": "focus",
    "tool": "secondary",
    "system": "muted",
}

_ANSI = re.compile(r"\x1b\[[0-9;]*m")

SCROLL_STEP = 3
"""Rows a wheel notch or a drawer page moves."""

MIN_SPLIT_COLUMNS = 60
"""Narrower than this the chat pane is not worth the drawer's side, so the drawer takes the panel slot instead."""


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - visual_cell_width(text))


def _pad_between(left: str, right: str, width: int) -> str:
    gap = max(1, width - visual_cell_width(left) - visual_cell_width(right))
    return f"{left}{' ' * gap}{right}"


DRAWER_TOP_ROW = 1  # 0-based terminal row of the drawer's first line: right under the title bar


@dataclass(frozen=True)
class DrawerPanel:
    """One drawer section: a title and a `(width, height) -> lines` renderer."""

    id: str
    title: str
    render: Callable[[int, int], Sequence[str]]
    # Optional `(width, height, origin)` renderer for sections that paint their own wagara;
    # `origin` pins it to the terminal's top-right corner (`tanukura_tui.ui.top_right_origin`).
    render_at: Callable[[int, int, tuple[int, int]], Sequence[str]] | None = None


@dataclass
class ChatFrame:
    """Everything the Bento chat screen needs to draw itself, and the hooks to feed it."""

    title: str = WORDMARK
    subtitle: str = SUBTITLE
    transcript: list[str] = field(default_factory=list)
    drawer: Drawer = field(default_factory=Drawer)
    panels: list[DrawerPanel] = field(default_factory=list)
    _drawer_origin: tuple[int, int] = field(default=(0, DRAWER_TOP_ROW), repr=False)  # set by drawer_rows
    active_panel: str = DRAWER_PANELS[0]
    """The tab the drawer shows; a remembered one that no longer exists falls back to the first."""
    spinner: str = DEFAULT_SPINNER
    status: str = "ready"
    prompt: str = ""
    compute: ComputePanel | None = None
    compute_source: ComputeSource | None = None
    tts: TtsPanel | None = None
    rom_genie: RomGeniePanel | None = None
    emulator: EmulatorPanel | None = None
    tui_config: TuiConfigPanel | None = None
    drawer_focus: bool = False
    """True when `alt+t` has routed keyboard navigation onto the drawer."""
    footer_hint: str = "enter send · ctrl+c cancel · wheel scroll · pgup/pgdn drawer"
    notice: str = ""
    """A transient hint that outranks the drawer's in the status row, such as a waiting screenshot."""
    max_transcript: int = 2000
    tick: int = 0
    """Animation tick, counted on the wall clock from `epoch` rather than per repaint."""
    epoch: float = field(default_factory=time.monotonic)
    """Wall-clock start of the animation; `tick` is measured from here."""
    clock: Callable[[], float] = time.monotonic
    """Time source for the animation, injectable so tests can drive it."""
    scroll: int = 0
    """Lines scrolled back from the newest transcript row; 0 follows new output."""
    drawer_scroll: int = 0
    """Rows scrolled down inside the drawer, for the rare panel taller than the pane."""
    _last_compute_poll: float = field(default=-1.0, repr=False)

    def __post_init__(self) -> None:
        """Give the drawer every tab it will ever need, from the very first frame.

        A panel used to be registered only once it had a sample. On login the remembered tab
        could then be missing, and `_drawer_content`'s fallback landed on whichever panel
        happened to register first — tensor, because it is added eagerly by the host. That is
        why the main screen looked gone and no chord could get back to it. Each panel draws
        its own empty state ("no compute reading yet"), so an eager tab is a placeholder,
        not a blank, and the fallback can only ever fire for a panel that was never installed.
        """
        if self.compute is not None and not any(panel.id == "tensor" for panel in self.panels):
            self.add_panel(
                DrawerPanel(
                    "tensor",
                    "TENSOR",
                    self.compute.render,
                    render_at=self.compute.render_at,
                )
            )
        if self.tts is None and self.compute is not None and self.compute.console_deck is not None:
            self.tts = TtsPanel(self.compute.console_deck, clock=self.clock)
        if self.tts is not None and not any(panel.id == "tts" for panel in self.panels):
            self.add_panel(
                DrawerPanel(
                    "tts",
                    "TTS",
                    self.tts.render,
                    render_at=self.tts.render_at,
                )
            )
        if self.rom_genie is None and self.tts is not None:
            self.rom_genie = RomGeniePanel(self.tts.deck, clock=self.clock)
        if self.rom_genie is not None and not any(panel.id == "rom_genie" for panel in self.panels):
            self.add_panel(
                DrawerPanel(
                    "rom_genie",
                    "ROM GENIE",
                    self.rom_genie.render,
                    render_at=self.rom_genie.render_at,
                )
            )
        if self.emulator is not None and not any(panel.id == "emulator" for panel in self.panels):
            self.add_panel(
                DrawerPanel(
                    "emulator",
                    "EMULATOR",
                    self.emulator.render,
                    render_at=self.emulator.render_at,
                )
            )
        if self.tui_config is not None and not any(panel.id == "tui_config" for panel in self.panels):
            self.add_panel(
                DrawerPanel(
                    "tui_config",
                    "TUI CONFIGURATIONS",
                    self.tui_config.render,
                    render_at=self.tui_config.render_at,
                )
            )

    # -- hooks ---------------------------------------------------------------

    def append(self, text: str, role: str = "assistant") -> None:
        """Add a message to the transcript, prefixed by its role glyph."""
        glyph = ROLE_GLYPHS.get(role, "·")
        colour = default_role_sgr(_ROLE_COLOURS.get(role, "muted"))
        lines = text.splitlines() or [""]
        self.transcript.append(f"{colour}{glyph}{ANSI_RESET} {lines[0]}")
        self.transcript.extend(f"  {line}" for line in lines[1:])
        self.scroll = 0  # new output pulls the view back to the newest row
        if len(self.transcript) > self.max_transcript:
            del self.transcript[: len(self.transcript) - self.max_transcript]

    def add_panel(self, panel: DrawerPanel) -> None:
        self.panels.append(panel)

    def set_panels(self, *panels: DrawerPanel) -> None:
        self.panels = list(panels)

    def push_compute(self, sample: ComputeSample | None) -> None:
        """Feed the drawer's compute panel; a no-op until one is attached."""
        if self.compute is None:
            return
        self.compute.push(sample)

    def available_panels(self) -> tuple[str, ...]:
        """The panels the drawer can show, in tab order."""
        return tab_order(panel.id for panel in self.panels)

    def _sync_focus_flags(self) -> None:
        deck = self.tts.deck if self.tts is not None else (self.compute.console_deck if self.compute is not None else None)
        if deck is not None:
            deck.focused = self.drawer_focus and self.active_panel == "tts"
        if self.rom_genie is not None:
            self.rom_genie.focused = self.drawer_focus and self.active_panel == "rom_genie"
        if self.emulator is not None:
            self.emulator.focused = self.drawer_focus and self.active_panel == "emulator"
        if self.tui_config is not None:
            self.tui_config.focused = self.drawer_focus and self.active_panel == "tui_config"

    def set_drawer_focus(self, focused: bool) -> bool:
        """Route keyboard navigation between Code Puppy chat and the active drawer tab."""
        self.drawer_focus = bool(focused)
        if self.drawer_focus:
            self.drawer.visible = True
        self._sync_focus_flags()
        return self.drawer_focus

    def toggle_drawer_focus(self) -> bool:
        """Toggle interactive keyboard focus between chat and the drawer (`alt+t`)."""
        return self.set_drawer_focus(not self.drawer_focus)

    def handle_drawer_focus_key(self, key: str, data: str = "") -> bool:
        """Deliver a key to the focused drawer `TTS`, `ROM GENIE`, or `EMULATOR`; `Esc` returns to chat."""
        if not self.drawer_focus:
            return False
        self._sync_focus_flags()
        result: str | None = None
        if self.active_panel == "emulator" and self.emulator is not None:
            result = self.emulator.handle_key(key, data)
        elif self.active_panel == "tui_config" and self.tui_config is not None:
            result = self.tui_config.handle_key(key, data)
        elif self.active_panel == "rom_genie" and self.rom_genie is not None:
            result = self.rom_genie.handle_key(key, data)
        elif self.active_panel == "tts" and self.tts is not None:
            result = self.tts.handle_key(key, data)
        elif key.lower() in ("escape", "esc"):
            result = "unfocus"
        if result == "unfocus":
            play_drawer_result_sfx(result)
            self.set_drawer_focus(False)
            return True
        if result == "open-emulator" and "emulator" in self.available_panels():
            play_drawer_result_sfx(result)
            self.select_panel("emulator")
            self.set_drawer_focus(True)
            return True
        play_drawer_result_sfx(result)
        return True

    def select_panel(self, panel_id: str) -> bool:
        """Show one panel behind the tab strip; `False` when the drawer has no such panel."""
        if panel_id not in self.available_panels():
            return False
        self.active_panel = panel_id
        self.drawer_scroll = 0  # a tab that was scrolled starts again from its top
        self._sync_focus_flags()
        return True

    def cycle_panel(self, step: int = 1) -> str | None:
        """Move `step` tabs along, wrapping; `None` when the drawer has no tabs at all."""
        chosen = panel_after(self.available_panels(), self.active_panel, step)
        if chosen is None:
            return None
        self.select_panel(chosen)
        return chosen

    def jump_panel(self, index: int) -> str | None:
        """Select tab `index` (0-based); `None` when there is no such tab."""
        chosen = panel_at(self.available_panels(), index)
        if chosen is None:
            return None
        self.select_panel(chosen)
        return chosen

    def panel_key(self, key: str) -> bool:
        """Apply a drawer chord (`alt+t` toggles chat/drawer focus, `Tab` cycles top tabs while focused).

        Consumed chords never fall through to pax as prompt text and open the drawer so the
        effect is immediately visible.
        """
        if key in DRAWER_FOCUS_KEYS:
            focused = self.toggle_drawer_focus()
            play_sfx("select" if focused else "back")
            return True
        if key in LEGEND_TOGGLE_KEYS:
            if not is_tensor_legend_enabled():
                return False
            shown = toggle_tensor_legend_visible()
            self.drawer.visible = True
            play_sfx("select" if shown else "back")
            return True
        if key in FAVORITE_TOGGLE_KEYS:
            if self.active_panel == "rom_genie" and self.rom_genie is not None:
                res = self.rom_genie.handle_key(key)
                self.drawer.visible = True
                play_drawer_result_sfx(res)
                return True
            if self.active_panel == "tts" and self.tts is not None and self.tts.focus_zone == "cheats":
                res = self.tts.handle_key(key)
                self.drawer.visible = True
                play_drawer_result_sfx(res)
                return True
            return False
        handled = False
        for chord, panel_id in PANEL_CHORDS:
            if key == chord:
                self.select_panel(panel_id)
                handled = True
                break
        if not handled:
            if self.drawer_focus and key in PANEL_CYCLE_KEYS:
                self.cycle_panel(1)
                handled = True
            elif self.drawer_focus and key in PANEL_CYCLE_BACK_KEYS:
                self.cycle_panel(-1)
                handled = True
            elif key in PANEL_JUMP_KEYS:
                self.jump_panel(PANEL_JUMP_KEYS.index(key))
                handled = True
        if handled:
            self.drawer.visible = True
            self._sync_focus_flags()
            play_sfx("nav")
        return handled

    def tab_strip(self, width: int) -> str:
        """The drawer's tab row: each available panel's short name, the active one bracketed.

        A panel the table does not know yet is named by its own title, so a host or a
        cartridge gets a readable tab without editing `drawer_panels`.
        """
        labels = {panel.id: panel.title for panel in self.panels if panel.id not in PANEL_TABS and panel.title}
        return render_tab_strip(self.available_panels(), self.active_panel, width, labels)

    def set_status(self, status: str) -> None:
        self.status = status

    def set_spinner(self, name: str) -> None:
        self.spinner = resolve_spinner(name).name

    def take_prompt(self) -> str:
        """Hand over what was typed and clear the input line."""
        text, self.prompt = self.prompt, ""
        return text

    # -- scrolling -----------------------------------------------------------

    def scroll_back(self, lines: int = SCROLL_STEP) -> int:
        """Scroll the conversation towards older output, pinned at the top."""
        self.scroll = max(0, self.scroll + max(1, lines))
        return self.scroll

    def scroll_forward(self, lines: int = SCROLL_STEP) -> int:
        """Scroll back towards the newest output; reaching the end follows again."""
        self.scroll = max(0, self.scroll - max(1, lines))
        return self.scroll

    def scroll_drawer(self, rows: int = SCROLL_STEP) -> int:
        """Page the drawer when a panel is taller than the pane."""
        self.drawer_scroll = max(0, self.drawer_scroll + rows)
        return self.drawer_scroll

    # -- keys ----------------------------------------------------------------

    def handle_key(self, key: str) -> str | None:
        """Apply a key; return a command name when it means something to the host.

        Every drawer chord is a chord — `ctrl+d` toggles, `alt+←`/`alt+→` resize, and one
        chord per section turns that section on or off. Plain characters stay text.
        """
        if drawer_key(self.drawer, key):
            if not self.drawer.visible:
                self.set_drawer_focus(False)
            return "drawer"
        if self.panel_key(key):
            return "panel"
        if self.drawer_focus:
            self.handle_drawer_focus_key(key)
            return "panel"
        if key == Key.SCROLL_UP:
            self.scroll_back()
            return "scroll"
        if key == Key.SCROLL_DOWN:
            self.scroll_forward()
            return "scroll"
        if key == Key.PAGE_UP:
            self.scroll_drawer(-SCROLL_STEP)
            return "drawer-scroll"
        if key == Key.PAGE_DOWN:
            self.scroll_drawer(SCROLL_STEP)
            return "drawer-scroll"
        if key == "enter":
            return "submit"
        if key == "ctrl-c":
            return "cancel"
        if key == "escape":
            return "dismiss"
        if key == "backspace":
            self.prompt = self.prompt[:-1]
            return None
        if len(key) == 1 and key.isprintable():
            self.prompt += key
            self.scroll = 0
        return None

    # -- drawing -------------------------------------------------------------

    def title_bar(self, width: int) -> str:
        """`狸 TANUKURA · BENTO · code puppy` on one styled row, cut to `width`."""
        return truncate_ansi_cells(format_branded_heading(f"{self.title} · {self.subtitle}"), width)

    def _status_line(self, width: int) -> str:
        """Tanukura's own motif, its label and the status, cut to `width`."""
        theme = get_active_theme()
        spec = resolve_spinner(self.spinner)
        status = f"{self.status} · ↑{self.scroll}" if self.scroll else self.status
        motif = spinner_frame(spec, self.tick)
        return truncate_ansi_cells(f"{motif} {fg_hex(theme.cream)}{spec.label}{ANSI_RESET}  {status}", width)

    def spinner_row(self, width: int) -> str:
        """The footer's first row: the spinner, the status, and the drawer's state — or the notice."""
        if self.notice:
            right = f"{default_role_sgr('muted')}{self.notice}{ANSI_RESET}"
        elif not self.drawer.visible:
            right = format_hotkey_hint("ctrl+d", "Open Drawer")
        else:
            right = format_hotkey_hint("ctrl+d", f"drawer {self.drawer.percent}%")
        return truncate_ansi_cells(_pad_between(self._status_line(width), right, width), width)

    def status_rows(self, width: int) -> list[str]:
        """Bento's own panel row: Tanukura's motif, the status and the drawer's state.

        pax hands its own spinner frame to the `panel` callback; this draws Tanukura's
        motif instead, so the same spinner is never shown twice on one row. The motif is
        read off the wall clock, so it spins at the same speed however often the row is drawn.
        """
        total = max(24, int(width))
        self._advance()
        self._poll_sources()
        return [self.spinner_row(total)]

    def panel_rows(self, width: int, rows: int = 4, *, title: bool = True) -> list[str]:
        """Rows for pax's panel slot: the title bar, the status line, then the drawer.

        pax pins these above the queue, at the bottom of the screen, which is how the
        drawer rides above the editor on a terminal too narrow to give it a column.

        `title=False` leaves the title bar out, for the takeover, which owns the
        terminal's top row instead of settling for the one above the editor.
        """
        total = max(24, int(width))
        lines = [self.title_bar(total)] if title else []
        lines.extend(self.status_rows(total))
        if self.drawer.visible:
            lines.extend(self.drawer_rows(total, max(0, rows - 1)))
        return lines

    def _advance(self) -> None:
        """Move the animation to the wall-clock tick.

        `render` and `status_rows` both call this and pax can land both in the same frame,
        so the tick is derived from the clock instead of counted: it is idempotent within a
        frame, and the motif spins at `SPINNER_FPS` however rarely the screen repaints.
        """
        self.tick = resolve_spinner(self.spinner).tick_at(self.clock(), self.epoch)

    def _poll_sources(self) -> None:
        """Fetch whatever the drawer graphs; a source that fails is simply skipped."""
        if self.compute is None:
            return
        self.compute.poll(self.compute_source)
        if self.compute.console_deck is not None:
            try:
                from tanukura_bento.code_puppy.cartridge_runtime import sync_deck_activity

                sync_deck_activity(self.compute.console_deck)
            except Exception:  # noqa: BLE001 - activity readout must never disturb the drawer
                pass

    def _drawer_content(self, width: int, height: int) -> list[str]:
        """The tab strip, then the active panel's body in whatever room is left.

        The strip *is* the heading — naming the panel twice would cost the row its own
        sparklines need on a narrow terminal, where the drawer is 22 cells and the panel
        slot is three rows tall. One panel at a time, not a stack: that is what keeps a
        fourth panel readable. Tab order is `DRAWER_PANELS` first so `tensor` and
        `compute` keep their places however the host registered them.
        """
        if not self.drawer.visible or height <= 0:
            return []
        order = self.available_panels()
        if not order:
            return []
        if self.active_panel not in order:
            # Self-healing for a stale `config.json`, not a race: the host registers every tab
            # eagerly, so a panel can only be missing here when it was never installed. Reading
            # a panel that is merely still empty as "missing" is what used to steal the tab back
            # to whichever panel sampled first, and made every chord look dead.
            self.active_panel = order[0]
        panel = next((candidate for candidate in self.panels if candidate.id == self.active_panel), None)
        if panel is None:
            return []
        rows: list[str] = [self.tab_strip(width)]
        room = height - 1
        if room <= 0:
            return rows[:height]
        if panel.render_at is not None:
            dx, dy = self._drawer_origin
            body = panel.render_at(width, room, (dx, dy + len(rows) - self.drawer_scroll))
        else:
            body = panel.render(width, room)
        rows.extend(list(body)[:room])
        return rows[:height]

    def drawer_hint_row(self, width: int) -> str:
        """The drawer's own chord list on its bottom row: hotkeys in cream, actions in red."""
        if self.drawer_focus:
            items: list[tuple[str, str]] = [
                (key_label(DRAWER_FOCUS_KEYS[0]), "chat"),
                (key_label(PANEL_CYCLE_KEYS[0]), "tabs"),
                ("shift+tab", "bento"),
                ("↑/↓", "move"),
                ("enter", "select"),
            ]
            if self.active_panel == "rom_genie":
                items.append((key_label(FAVORITE_TOGGLE_KEYS[0]), "fav"))
        else:
            items = [
                ("ctrl+d", "drawer"),
                (key_label(DRAWER_FOCUS_KEYS[0]), "focus"),
                ("alt←/→", "width"),
            ]
            if self.active_panel == "rom_genie":
                items.append((key_label(FAVORITE_TOGGLE_KEYS[0]), "fav"))
            if self.active_panel == "tensor" and is_tensor_legend_enabled():
                items.append((key_label(LEGEND_TOGGLE_KEYS[0]), "show/hide legend"))
        sep = f"{default_role_sgr('muted')} · {ANSI_RESET}"
        styled = [format_hotkey_hint(k, act) for k, act in items]
        text = sep.join(styled)
        while len(styled) > 1 and visual_cell_width(text) > width:
            styled.pop()
            text = sep.join(styled)
        return _pad(truncate_ansi_cells(text, width), width)

    def drawer_lines(self, width: int, height: int) -> list[str]:
        """The drawer windowed by `drawer_scroll`; panels compact to fit, so it rarely scrolls."""
        content = self._drawer_content(width, height + self.drawer_scroll)
        self.drawer_scroll = max(0, min(self.drawer_scroll, max(0, len(content) - height)))
        return content[self.drawer_scroll : self.drawer_scroll + height]

    def _prompt_row(self, width: int) -> str:
        caret = "█" if self.prompt else ""
        row = f"{default_role_sgr('action')}▸{ANSI_RESET} {self.prompt}{caret}"
        return truncate_ansi_cells(row, width)

    def _left_lines(self, width: int, height: int) -> list[str]:
        room = max(0, height - 1)
        self.scroll = max(0, min(self.scroll, max(0, len(self.transcript) - room)))
        end = len(self.transcript) - self.scroll
        window = self.transcript[max(0, end - room) : end] if room else []
        lines = [truncate_ansi_cells(line, width) for line in window]
        lines += [""] * max(0, room - len(lines))
        lines.append(self._prompt_row(width))
        return lines

    def _with_tab(self, lines: list[str], width: int) -> list[str]:
        """Poke the drawer's tab out of the right edge while it is closed."""
        if not lines:
            return lines
        middle = len(lines) // 2
        tab = f"{default_role_sgr('secondary')}{self.drawer.tab}{ANSI_RESET}"
        lines[middle] = f"{_pad(lines[middle], width - 1)}{tab}"
        return lines

    def drawer_columns(self, total_width: int) -> int:
        """Columns the drawer takes while it is out, even before a panel has anything to show."""
        return self.drawer.columns(total_width)

    def pane_widths(self, width: int) -> tuple[int, int]:
        """`(left_width, drawer_width)`: how the screen splits while the drawer is out.

        The drawer's width and the two gutters around the divider come off the left pane,
        so `left_width + 2 * gutter + 1 + drawer_width` is the whole screen.
        """
        total = max(24, int(width))
        drawer_w = self.drawer_columns(total)
        if not drawer_w:
            return total, 0
        gutter = compute_pane_gutter(total)
        left_width = max(0, total - drawer_w - 2 * gutter - 1)
        return left_width, max(0, total - left_width - 2 * gutter - 1)

    def pane_geometry(self, width: int, height: int) -> tuple[int, int]:
        """`(left_width, body_height)`: how much room the conversation gets once the drawer is out."""
        left_width, _ = self.pane_widths(width)
        return left_width, max(0, max(5, int(height)) - 5)  # header, top rule, bottom rule, spinner row, footer

    def splits(self, width: int) -> bool:
        """Whether the drawer takes a column beside the chat, rather than the panel slot above it."""
        total = int(width)
        return total >= MIN_SPLIT_COLUMNS and bool(self.drawer_columns(total))

    def split_width(self, width: int) -> int:
        """Columns the chat keeps: everything but the drawer's side, or all of it while it is closed."""
        total = int(width)
        if not self.splits(total):
            return total
        left_width, _ = self.pane_widths(total)
        return left_width

    def drawer_column(self, width: int, height: int) -> list[str]:
        """`height` rows of drawer at `width` cells, the chord row pinned to the bottom."""
        return self.drawer_rows(width, height)

    def drawer_rows(self, width: int, height: int) -> list[str]:
        """The drawer's column: its sections over the Wagara canvas, then the chord row.

        The canvas is drawn for the whole body every time and the sections are laid over its
        top rows, so adding or removing a section covers background rather than resizing it:
        the pattern underneath keeps its place from frame to frame and from section to section,
        and the chord row stays pinned to the bottom.
        """
        if width <= 0 or height <= 0:
            return []
        body = max(0, height - 1)
        # The drawer always ends at the terminal's right edge, `DRAWER_TOP_ROW` rows down, so this
        # pins the wagara to the terminal's top-right corner: resizing either keeps it in place.
        self._drawer_origin = (width, DRAWER_TOP_ROW)
        sections = self.drawer_lines(width, body)
        # Only compute the fallback Wagara canvas when `sections` does not already fill `body`
        # (e.g. TTS/Tensor/ROM Genie panels already compose their own Wagara background over all `body` rows).
        canvas = (
            render_wagara_canvas(width, body, now_ts=self.clock(), origin=self._drawer_origin)
            if len(sections) < body
            else []
        )
        rows: list[str] = []
        for index in range(body):
            if index < len(sections):
                rows.append(sections[index])
            elif index < len(canvas):
                rows.append(canvas[index])
            else:
                rows.append("")
        rows.append(self.drawer_hint_row(width))
        return [_pad(truncate_ansi_cells(line, width), width) for line in rows[:height]]

    def split_column(self, width: int, height: int) -> tuple[int, list[str]] | None:
        """The takeover's right-hand column: `(left_width, rows)` of gutter, divider and drawer.

        Each row is exactly `width - left_width` cells, so it can be written at column
        `left_width + 1` over the columns pax was told not to use. `None` while the drawer
        is tucked away or the terminal is too narrow to split, which leaves pax the whole
        width and the drawer to the panel slot.
        """
        total = int(width)
        if height <= 0 or not self.splits(total):
            return None
        now = self.clock()
        if self._last_compute_poll < 0.0 or (now - self._last_compute_poll) >= 0.4:
            self._last_compute_poll = now
            self._poll_sources()
        left_width, drawer_w = self.pane_widths(total)
        divider = pane_divider(total)
        return left_width, [f"{divider}{row}" for row in self.drawer_column(drawer_w, height)]

    def render(self, width: int, height: int) -> list[str]:
        """The whole screen, `width` × `height`, ready for `write_pinned_frame`."""
        total = max(24, int(width))
        rows = max(5, int(height))
        self._advance()
        self._poll_sources()

        drawer_w = self.drawer_columns(total)
        left_width, body_height = self.pane_geometry(total, rows)

        left = self._left_lines(left_width, body_height)
        if drawer_w:
            right = self.drawer_rows(drawer_w, body_height)
            body, divider_col = join_two_columns(left, right, left_width, total, body_height=body_height)
            # The conversation and its gutter stay calm; the drawer's text rows too,
            # leaving the wagara to the drawer's spare rows.
            protected = [(0, 0, divider_col, body_height)]
            protected.extend(
                (divider_col + 1, row, total - divider_col - 1, 1)
                for row, line in enumerate(right[:body_height])
                if _strip(line).strip()
            )
        else:
            body, divider_col = self._with_tab(left, total), None
            protected = [(0, 0, total, body_height)]

        return compose_framed_screen(
            self.title_bar(total),
            body,
            self.footer_hint,
            usable_cols=total,
            rows_avail=rows,
            divider_col=divider_col,
            protected_rects=protected,
            footer_lines=[self.spinner_row(total)],
        )


def _strip(line: str) -> str:
    """The line without its colour codes, for content checks."""
    return _ANSI.sub("", line)
