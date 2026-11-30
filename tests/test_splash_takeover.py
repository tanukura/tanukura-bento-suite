"""Tests for the Code Puppy splash takeover: the glitch, the cut, and the TANUKURA fly-in."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

from tanukura_bento.code_puppy import splash_takeover as takeover


class FakeCanvas:
    """The bits of `code_puppy.splash.canvas.Canvas` a scene is allowed to use."""

    def __init__(self, width: int, height: int) -> None:
        self.width = width
        self.height = height
        self.cells: dict[tuple[int, int], tuple[str, str]] = {}

    def put(self, x: int, y: int, glyph: str, colour: str) -> None:
        if glyph != " " and 0 <= x < self.width and 0 <= y < self.height:
            self.cells[(x, y)] = (glyph, colour)

    def sprite(self, x: int, y: int, rows: tuple[str, ...], colour: str) -> None:
        for offset, row in enumerate(rows):
            for column, glyph in enumerate(row):
                self.put(x + column, y + offset, glyph, colour)

    def plain(self) -> list[str]:
        grid = [[" "] * self.width for _ in range(self.height)]
        for (x, y), (glyph, _) in self.cells.items():
            grid[y][x] = glyph
        return ["".join(row) for row in grid]


@pytest.fixture(autouse=True)
def _fresh_state():
    """The caption swap is module state; every test starts before the finale."""
    takeover._STATE["finale"] = False
    takeover._STATE["caption"] = None
    yield
    takeover._STATE["finale"] = False
    takeover._STATE["caption"] = None


@pytest.mark.parametrize("size", [(79, 24), (46, 22), (120, 40), (12, 6), (47, 8)])
def test_every_finale_frame_stays_on_the_stage(size: tuple[int, int]) -> None:
    width, height = size
    for tick in range(takeover.FINALE_TICKS + 8):
        canvas = FakeCanvas(width, height)
        takeover.tanukura_finale(canvas, tick)
        stage = takeover._stage_height(canvas)
        assert all(0 <= x < width and 0 <= y < stage for x, y in canvas.cells), tick


def test_the_finale_is_the_sum_of_its_phases() -> None:
    assert takeover.FINALE_TICKS == (
        takeover.GLITCH_TICKS
        + takeover.SLASH_TICKS
        + takeover.CONVERGE_TICKS
        + takeover.HOLD_TICKS
    )


def test_the_blade_cuts_across_the_stage() -> None:
    canvas = FakeCanvas(79, 24)
    takeover.tanukura_finale(canvas, takeover.GLITCH_TICKS + 3)
    assert any(glyph == "╲" for glyph, _ in canvas.cells.values())


def test_the_wordmark_settles_in_position() -> None:
    canvas = FakeCanvas(79, 24)
    takeover.tanukura_finale(canvas, takeover.FINALE_TICKS - 1)
    rows = canvas.plain()
    mark = takeover._wordmark(canvas)
    assert mark is not None
    for row in range(takeover.LETTER_HEIGHT):
        expected = "".join(mark.glyphs[letter][row] + " " * mark.gap for letter in takeover.WORD)
        assert rows[mark.top + row][mark.left : mark.left + len(expected)] == expected


def test_the_wordmark_is_underlined_once_settled() -> None:
    canvas = FakeCanvas(79, 24)
    takeover.tanukura_finale(canvas, takeover.FINALE_TICKS - 1)
    mark = takeover._wordmark(canvas)
    assert mark is not None
    row = canvas.plain()[mark.top + takeover.LETTER_HEIGHT + 1]
    assert row[mark.left : mark.left + mark.width] == "─" * mark.width


def test_frames_are_deterministic() -> None:
    for tick in (0, 9, 21, 33, 47, 61, 79):
        first, second = FakeCanvas(79, 24), FakeCanvas(79, 24)
        takeover.tanukura_finale(first, tick)
        takeover.tanukura_finale(second, tick)
        assert first.cells == second.cells, tick


def test_the_font_shrinks_to_fit_the_terminal() -> None:
    wide = takeover._wordmark(FakeCanvas(79, 24))
    narrow = takeover._wordmark(FakeCanvas(46, 22))
    tight = takeover._wordmark(FakeCanvas(38, 22))
    assert wide is not None and wide.glyphs is takeover.WIDE_GLYPHS and wide.gap == 1
    assert narrow is not None and narrow.glyphs is takeover.COMPACT_GLYPHS and narrow.gap == 1
    assert tight is not None and tight.glyphs is takeover.COMPACT_GLYPHS and tight.gap == 0
    assert takeover._wordmark(FakeCanvas(30, 22)) is None
    assert takeover._wordmark(FakeCanvas(79, 6)) is None


def test_the_wall_tick_keeps_the_scene_on_time() -> None:
    """The splash waits `FRAME_SECONDS` *after* painting, so its frames run slower than 30 fps.

    Counting ticks on the clock keeps the scenes — and the finale's length — on time, while a
    splash that happens to run ahead of the clock is never rewound.
    """
    now = [100.0]
    splash = types.SimpleNamespace()

    # The first frame adopts the splash's own count, so patching mid-animation never restarts it.
    assert takeover._wall_tick(splash, 12, clock=lambda: now[0]) == 12
    # Half a second later the clock is 15 ticks on, even though the thread painted once.
    now[0] += 0.5
    assert takeover._wall_tick(splash, 13, clock=lambda: now[0]) == 27
    # A thread ahead of the clock keeps its own count: ticks never go backwards.
    assert takeover._wall_tick(splash, 99, clock=lambda: now[0]) == 99


def test_the_caption_keeps_code_puppys_until_the_finale() -> None:
    painted: list[int] = []
    takeover._STATE["caption"] = lambda canvas, tick: painted.append(tick)
    canvas = FakeCanvas(79, 24)

    takeover.tanukura_caption(canvas, 5)
    assert painted == [5]
    assert not canvas.cells

    takeover._STATE["finale"] = True
    takeover.tanukura_caption(canvas, 5)
    assert painted == [5]
    assert "".join(canvas.plain()[canvas.height - 2]).strip() == takeover.CAPTION


def test_install_patches_the_splash_and_plays_the_finale(monkeypatch: pytest.MonkeyPatch) -> None:
    frames: list[int] = []

    class FakeSplash:
        def __init__(self, *, enabled: bool = True, scene=None) -> None:
            self._scene = scene or (lambda canvas, tick: None)
            self._thread = None
            self.stopped = False

        def frame(self, tick: int, columns: int, lines: int) -> str:
            canvas = FakeCanvas(columns, lines)
            self._scene(canvas, tick)
            frames.append(tick)
            return ""

        def stop(self) -> None:
            self.stopped = True

    fake = types.ModuleType("code_puppy.splash")
    fake.Splash = FakeSplash
    fake.caption = lambda canvas, tick: None
    package = types.ModuleType("code_puppy")
    package.splash = fake
    monkeypatch.setitem(sys.modules, "code_puppy", package)
    monkeypatch.setitem(sys.modules, "code_puppy.splash", fake)

    assert takeover.install_splash_takeover(intro_ticks=2, min_intro_ticks=2) is True
    assert takeover.install_splash_takeover() is True  # idempotent

    splash = FakeSplash()
    for tick in range(6):
        splash.frame(tick, 79, 24)

    assert splash._tanukura_intro is not None
    assert takeover._STATE["finale"] is True
    splash.stop()
    assert splash.stopped is True


@pytest.mark.skipif(
    importlib.util.find_spec("code_puppy") is not None,
    reason="Code Puppy is installed, so the splash really is importable",
)
def test_install_is_a_no_op_without_code_puppy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, "code_puppy", raising=False)
    monkeypatch.delitem(sys.modules, "code_puppy.splash", raising=False)
    assert takeover.install_splash_takeover() is False


def test_the_pup_entry_patches_before_code_puppy_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    from tanukura_bento.code_puppy import pup_entry

    started: list[list[str]] = []

    class FakeSplash:
        def __init__(self, *, enabled: bool = True, scene=None) -> None:
            self._scene = scene or (lambda canvas, tick: None)
            self._thread = None

        def frame(self, tick: int, columns: int, lines: int) -> str:
            self._scene(FakeCanvas(columns, lines), tick)
            return ""

        def stop(self) -> None:
            pass

    splash_module = types.ModuleType("code_puppy.splash")
    splash_module.Splash = FakeSplash
    splash_module.caption = lambda canvas, tick: None
    main_module = types.ModuleType("code_puppy.main")
    main_module.main_entry = lambda: started.append(list(sys.argv))
    package = types.ModuleType("code_puppy")
    package.splash = splash_module
    package.main = main_module
    for name, module in (
        ("code_puppy", package),
        ("code_puppy.splash", splash_module),
        ("code_puppy.main", main_module),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(pup_entry, "_TAKEOVER", "tanukura_splash_takeover_test")
    monkeypatch.setattr(sys, "argv", ["pup_entry.py", "--version"])

    pup_entry.main()

    assert started == [["pup", "--version"]]
    assert FakeSplash._tanukura_takeover is True


def test_the_pup_shim_wraps_code_puppys_own_interpreter(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tanukura_bento import installer

    monkeypatch.setattr(installer, "_find_code_puppy_python", lambda: Path(sys.executable))
    home, root = tmp_path / "home", tmp_path / "root"

    meta = installer.install_pup_shim(
        bento_home=home, bento_root=root, bin_dir=tmp_path / "bin"
    )

    assert meta["installed"] is True
    assert meta["code_puppy_python"] == sys.executable
    assert "pup_entry.py" in Path(meta["cmd_shim"]).read_text(encoding="utf-8")
    assert sys.executable in Path(meta["sh_shim"]).read_text(encoding="utf-8")


def test_the_pup_shim_skips_itself_without_code_puppy(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tanukura_bento import installer

    monkeypatch.setattr(installer, "_find_code_puppy_python", lambda: None)
    meta = installer.install_pup_shim(
        bento_home=tmp_path / "home", bento_root=tmp_path / "root", bin_dir=tmp_path / "bin"
    )

    assert meta == {"installed": False, "reason": "Code Puppy (`pup`) not found on PATH"}
