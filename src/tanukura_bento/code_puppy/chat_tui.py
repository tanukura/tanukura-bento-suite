"""The Bento chat screen: header, conversation, collapsible drawer, spinner footer.

This is the screen `tanukura-tui` owns once it takes over Code Puppy's chat: the
conversation stops on the footer's first row, which is the Japanese spinner line,
and the drawer on the right graphs whatever the host pushes into it (GPUs, tokens).

The drawer is a stack of sections: a section is registered the first time it has something
to say, and its chord turns it off without touching the others. What is off is remembered
per user, not per session. The chord list lives on the drawer's own bottom row.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from tanukura_tui.canvas import default_role_sgr
from tanukura_tui.drawer import Drawer, drawer_key, key_label
from tanukura_tui.engine import (
    Key,
    compose_framed_screen,
    join_two_columns,
    truncate_ansi_cells,
)
from tanukura_tui.gpu import GpuPanel, GpuSample, GpuSource
from tanukura_tui.spinners import DEFAULT_SPINNER, resolve_spinner, spinner_frame
from tanukura_tui.tokens import TokenPanel, TokenSample, TokenSource
from tanukura_tui.ui import (
    ANSI_BOLD,
    ANSI_RESET,
    compute_pane_gutter,
    fg_hex,
    format_branded_heading,
    get_active_theme,
    pane_divider,
    render_wagara_canvas,
    visual_cell_width,
)

from tanukura_bento.code_puppy.banner_takeover import SUBTITLE, WORDMARK
from tanukura_bento.code_puppy.drawer_panels import DRAWER_PANELS, PANEL_CHORDS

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
    hidden: set[str] = field(default_factory=set)
    """Drawer sections the user turned off; a section shows until it is named here."""
    spinner: str = DEFAULT_SPINNER
    status: str = "ready"
    prompt: str = ""
    gpu: GpuPanel | None = None
    gpu_source: GpuSource | None = None
    tokens: TokenPanel | None = None
    token_source: TokenSource | None = None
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

    def push_gpu(self, *samples: GpuSample) -> None:
        """Feed the drawer's GPU panel; a no-op until one is attached."""
        if self.gpu is None or not samples:
            return
        self.gpu.push(*samples)
        self._sync_gpu_panel()

    def push_tokens(self, sample: TokenSample | None) -> None:
        """Feed the drawer's token panel; a no-op until one is attached."""
        if self.tokens is None:
            return
        self.tokens.push(sample)
        self._sync_token_panel()

    def toggle_panel(self, panel_id: str) -> bool:
        """Show or hide one drawer section; report whether it is on now."""
        if panel_id in self.hidden:
            self.hidden.discard(panel_id)
        else:
            self.hidden.add(panel_id)
        self._sync_gpu_panel()
        self._sync_token_panel()
        return panel_id not in self.hidden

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
            return "drawer"
        for chord, panel_id in PANEL_CHORDS:
            if key == chord:
                self.toggle_panel(panel_id)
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
        right_text = self.notice or self.drawer.hint()
        right = f"{default_role_sgr('muted')}{right_text}{ANSI_RESET}"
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
        self._poll_gpu()
        self._poll_tokens()

    def _poll_gpu(self) -> None:
        """Fetch fresh samples, and show the drawer once there is something to graph."""
        if self.gpu is None:
            return
        self.gpu.poll(self.gpu_source)
        self._sync_gpu_panel()

    def _poll_tokens(self) -> None:
        """Read the live counters, and show the token section once there is a reading."""
        if self.tokens is None:
            return
        self.tokens.poll(self.token_source)
        self._sync_token_panel()

    def _sync_gpu_panel(self) -> None:
        """Register the GPU drawer on its first sample: until then the drawer is pure canvas."""
        if self.gpu is not None and self.gpu.devices() and not any(p.id == "gpu" for p in self.panels):
            self.add_panel(DrawerPanel("gpu", "GPU · sparks", self.gpu.render))

    def _sync_token_panel(self) -> None:
        """Register the token drawer on its first reading, the same way."""
        if self.tokens is not None and self.tokens.latest() is not None and not any(p.id == "tokens" for p in self.panels):
            self.add_panel(DrawerPanel("tokens", "tokens · context", self.tokens.render))

    def _drawer_content(self, width: int, height: int) -> list[str]:
        """Sections stacked in the drawer, each given the room that is left."""
        if not self.drawer.visible or height <= 0:
            return []
        heading = f"{default_role_sgr('focus')}{ANSI_BOLD}"
        rows: list[str] = []
        # DRAWER_PANELS order, not insertion order: gpu/tokens are added lazily on their first
        # sample, and the greedy tensor section must stay last so it only takes what is left.
        order = {pid: i for i, pid in enumerate(DRAWER_PANELS)}
        for panel in sorted(self.panels, key=lambda p: order.get(p.id, len(order))):
            if panel.id in self.hidden:
                continue
            room = height - len(rows)
            if room <= 0:
                break
            rows.append(f"{heading}{panel.title}{ANSI_RESET}")
            if panel.render_at is not None:
                dx, dy = self._drawer_origin
                body = panel.render_at(width, max(0, room - 1), (dx, dy + len(rows) - self.drawer_scroll))
            else:
                body = panel.render(width, max(0, room - 1))
            rows.extend(list(body)[: room - 1])
            if len(rows) < height:
                rows.append("")
        return rows

    def drawer_hint_row(self, width: int) -> str:
        """The drawer's own chord list, on its bottom row, shedding whole items until it fits."""
        parts = [*self.drawer.key_parts(), *(f"{key_label(chord)} {panel}" for chord, panel in PANEL_CHORDS)]
        text = " · ".join(parts)
        while len(parts) > 1 and visual_cell_width(text) > width:
            parts.pop()
            text = " · ".join(parts)
        return _pad(truncate_ansi_cells(f"{default_role_sgr('muted')}{text}{ANSI_RESET}", width), width)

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
        canvas = render_wagara_canvas(width, body, now_ts=self.clock(), origin=self._drawer_origin)
        sections = self.drawer_lines(width, body)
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
