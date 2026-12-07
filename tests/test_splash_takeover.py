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
    takeover._STATE["finale_tick"] = None
    yield
    takeover._STATE["finale"] = False
    takeover._STATE["caption"] = None
    takeover._STATE["finale_tick"] = None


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
        + takeover.TAKEOVER_TICKS
        + takeover.HOLD_TICKS
        + takeover.HANKO_TICKS
        + takeover.FADEOUT_TICKS
    )


def test_the_blade_cuts_across_the_stage() -> None:
    canvas = FakeCanvas(79, 24)
    takeover.tanukura_finale(canvas, takeover.GLITCH_TICKS + 3)
    assert any(glyph == "╲" for glyph, _ in canvas.cells.values())


def test_the_wordmark_starts_in_code_puppy_colours() -> None:
    canvas = FakeCanvas(79, 24)
    converge_end = (
        takeover.GLITCH_TICKS + takeover.SLASH_TICKS + takeover.CONVERGE_TICKS - 1
    )
    takeover.tanukura_finale(canvas, converge_end)
    mark = takeover._wordmark(canvas)
    assert mark is not None
    word_colours = {
        colour
        for (x, y), (_, colour) in canvas.cells.items()
        if mark.left <= x < mark.left + mark.width
        and mark.top <= y < mark.top + takeover.LETTER_HEIGHT
    }
    assert word_colours <= set(takeover.RAMP) | {takeover.YELLOW}
    assert word_colours & set(takeover.RAMP)


def test_takeover_glitches_wordmark_and_surroundings_in_reds_and_cream() -> None:
    canvas = FakeCanvas(79, 24)
    mid_takeover = (
        takeover.GLITCH_TICKS
        + takeover.SLASH_TICKS
        + takeover.CONVERGE_TICKS
        + takeover.TAKEOVER_TICKS // 2
    )
    takeover.tanukura_finale(canvas, mid_takeover)
    mark = takeover._wordmark(canvas)
    assert mark is not None

    word_colours = set()
    outside_colours = set()
    for (x, y), (_, colour) in canvas.cells.items():
        in_word = (
            mark.left <= x < mark.left + mark.width
            and mark.top <= y < mark.top + takeover.LETTER_HEIGHT
        )
        if in_word:
            word_colours.add(colour)
        elif y != mark.top + takeover.LETTER_HEIGHT + 1:
            outside_colours.add(colour)

    reds = set(takeover.TANUKURA_REDS)
    creams = set(takeover.TANUKURA_CREAMS)
    assert word_colours & reds
    assert word_colours & creams
    assert outside_colours & reds
    assert outside_colours & creams


def test_the_wordmark_settles_in_full_tanukura_red() -> None:
    canvas = FakeCanvas(79, 24)
    settled_tick = takeover._HANKO_START - 1
    takeover.tanukura_finale(canvas, settled_tick)
    rows = canvas.plain()
    mark = takeover._wordmark(canvas)
    assert mark is not None
    for row in range(takeover.LETTER_HEIGHT):
        expected = "".join(mark.glyphs[letter][row] + " " * mark.gap for letter in takeover.WORD)
        assert rows[mark.top + row][mark.left : mark.left + len(expected)] == expected
    word_colours = {
        colour
        for (x, y), (_, colour) in canvas.cells.items()
        if mark.top <= y < mark.top + takeover.LETTER_HEIGHT
    }
    assert word_colours
    assert word_colours <= set(takeover.TANUKURA_REDS)
    # Clean hold: nothing outside the wordmark and its underline.
    allowed_rows = set(range(mark.top, mark.top + takeover.LETTER_HEIGHT)) | {
        mark.top + takeover.LETTER_HEIGHT + 1
    }
    assert all(y in allowed_rows for _, y in canvas.cells)


def test_the_wordmark_is_underlined_once_settled() -> None:
    canvas = FakeCanvas(79, 24)
    settled_tick = takeover._HANKO_START - 1
    takeover.tanukura_finale(canvas, settled_tick)
    mark = takeover._wordmark(canvas)
    assert mark is not None
    row = canvas.plain()[mark.top + takeover.LETTER_HEIGHT + 1]
    assert row[mark.left : mark.left + mark.width] == "─" * mark.width


def test_hanko_seal_burns_upward_like_washi_rice_paper() -> None:
    """The vermilion 狸蔵 hanko seal stamps onto washi rice paper and burns cleanly upward into embers."""
    locked = FakeCanvas(79, 24)
    takeover.tanukura_finale(locked, takeover._HANKO_START + 8)
    sealed_cells = takeover._hanko_cells(locked)
    inner_coords = {(x, y) for x, y, r, *_ in sealed_cells if r < 0.50}
    ring_coords = {(x, y) for x, y, r, _, _, is_ring in sealed_cells if is_ring}
    assert inner_coords and ring_coords
    # Locked hanko seal renders solid vermilion lacquer + carved cream `狸 倉` on warm washi rice paper.
    assert all(locked.cells[pt][0] == "█" for pt in inner_coords)
    assert all(locked.cells[pt][0] == "█" for pt in ring_coords)
    assert any(col == takeover.HANKO_RED for _, col in locked.cells.values())
    assert any(col == takeover.CREAM for _, col in locked.cells.values())
    assert any(col == takeover.WASHI_PAPER for _, col in locked.cells.values())
    styled = takeover._hanko_styled_cells(locked)
    glyph_xs = [x for x, _y, _r, _dx, _dy, _rim, kind in styled if kind == "glyph"]
    mid_x = locked.width // 2
    assert any(x < mid_x for x in glyph_xs) and any(x > mid_x for x in glyph_xs)

    # Mid-burn: bottom of the Hanko has burned cleanly away while the top still holds solid `█`,
    # separated by a glowing golden/orange flame rim (and zero scraggly glitch punctuation).
    mid = FakeCanvas(79, 24)
    takeover.tanukura_finale(mid, takeover._HANKO_START + 52)
    top_pts = {(x, y) for x, y, *_ in sealed_cells if y <= 6}
    bot_pts = {(x, y) for x, y, *_ in sealed_cells if y >= 15}
    assert top_pts and bot_pts
    intact_top = sum(1 for pt in top_pts if mid.cells.get(pt, (" ", ""))[0] == "█")
    intact_bot = sum(1 for pt in bot_pts if mid.cells.get(pt, (" ", ""))[0] == "█")
    assert intact_top / len(top_pts) > 0.70
    assert intact_bot / len(bot_pts) < 0.25
    assert any(col in (takeover.FLAME_WHITE, takeover.FLAME_GOLD, takeover.FLAME_ORANGE) for _, col in mid.cells.values())
    assert not any(g in "<>[]{}01#/\\|" for g, _ in mid.cells.values())

    # Late burn: the rice paper & Hanko have finished burning past the top, leaving only gentle rising embers.
    late = FakeCanvas(79, 24)
    takeover.tanukura_finale(late, takeover._HANKO_START + 74)
    assert late.cells
    assert len(late.cells) < len(locked.cells) // 4
    assert not any(g in "<>[]{}01#/\\|" for g, _ in late.cells.values())


def test_the_finale_glitch_fades_out_to_blank() -> None:
    fade_start = takeover.FINALE_TICKS - takeover.FADEOUT_TICKS
    settled = FakeCanvas(79, 24)
    early_fade = FakeCanvas(79, 24)
    late_fade = FakeCanvas(79, 24)
    final_frame = FakeCanvas(79, 24)

    takeover.tanukura_finale(settled, fade_start - 1)
    takeover.tanukura_finale(early_fade, fade_start + 2)
    takeover.tanukura_finale(late_fade, takeover.FINALE_TICKS - 4)
    takeover.tanukura_finale(final_frame, takeover.FINALE_TICKS - 1)

    assert early_fade.cells
    assert len(late_fade.cells) < len(early_fade.cells)
    assert not final_frame.cells


def test_basic_colour_registration_covers_all_finale_colours() -> None:
    basic = {
        takeover.BLUE: 94,
        takeover.CYAN: 36,
        takeover.GREEN: 32,
        takeover.YELLOW: 33,
        takeover.RED: 31,
        takeover.ORCHID: 95,
        takeover.GREY: 90,
        takeover.CHARCOAL: 90,
        takeover.GRAPHITE: 90,
    }
    fake_colors = types.SimpleNamespace(BASIC=basic)
    takeover._register_basic_colours(fake_colors)

    used: set[str] = set()
    for tick in range(takeover.FINALE_TICKS):
        canvas = FakeCanvas(79, 24)
        takeover._STATE["finale"] = True
        takeover._STATE["finale_tick"] = tick
        takeover.tanukura_finale(canvas, tick)
        takeover.tanukura_caption(canvas, tick)
        used.update(colour for _, colour in canvas.cells.values())

    assert used <= set(basic)


def test_frames_are_deterministic() -> None:
    for tick in (0, 9, 21, 33, 55, 68, 86, 104, takeover.FINALE_TICKS - 1):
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


def test_the_caption_transitions_and_fades_out_with_the_finale() -> None:
    takeover._STATE["finale"] = True

    converge = FakeCanvas(79, 24)
    takeover._STATE["finale_tick"] = takeover.GLITCH_TICKS + takeover.SLASH_TICKS + 4
    takeover.tanukura_caption(converge, 10)
    assert {c for _, c in converge.cells.values()} <= set(takeover.RAMP) | {takeover.YELLOW}

    settled = FakeCanvas(79, 24)
    takeover._STATE["finale_tick"] = takeover._HANKO_START - 1
    takeover.tanukura_caption(settled, 10)
    assert {c for _, c in settled.cells.values()} == {takeover.VERMILION}

    faded = FakeCanvas(79, 24)
    takeover._STATE["finale_tick"] = takeover.FINALE_TICKS - 1
    takeover.tanukura_caption(faded, 10)
    assert not faded.cells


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


def test_synthesize_finale_wav_is_valid_16bit_pcm_synced_to_phases() -> None:
    import array
    import io
    import wave

    wav_bytes = takeover.synthesize_finale_wav()
    assert wav_bytes[:4] == b"RIFF"
    assert wav_bytes == takeover.synthesize_finale_wav()  # deterministic

    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        sr = wf.getframerate()
        assert sr == takeover.AUDIO_SAMPLE_RATE
        raw = wf.readframes(wf.getnframes())

    samples = array.array("h")
    samples.frombytes(raw)
    if sys.byteorder == "big":
        samples.byteswap()

    expected_frames = int(round(takeover.FINALE_TICKS * takeover.FRAME_SECONDS * sr))
    assert len(samples) == expected_frames

    # Safe headroom: clearly audible volume, never near clipping.
    peak = max(abs(s) for s in samples)
    assert 2000 < peak <= int(0.60 * 32767)

    # Every active phase has audible signal, and the final two frames end in silence.
    def _slice_peak(start_tick: int, end_tick: int) -> int:
        a = int(start_tick * takeover.FRAME_SECONDS * sr)
        b = min(len(samples), int(end_tick * takeover.FRAME_SECONDS * sr))
        return max(abs(s) for s in samples[a:b])

    assert _slice_peak(0, takeover.GLITCH_TICKS) > 500
    assert _slice_peak(takeover._SLASH_START, takeover._CONVERGE_START) > 1000
    assert _slice_peak(takeover._CONVERGE_START, takeover._TAKEOVER_START) > 300
    assert _slice_peak(takeover._TAKEOVER_START, takeover._HOLD_START) > 1000
    assert _slice_peak(takeover._HOLD_START, takeover._FADEOUT_START) > 1000
    assert _slice_peak(takeover._FADEOUT_START, takeover._FADEOUT_START + 6) > 400
    assert _slice_peak(takeover.FINALE_TICKS - 2, takeover.FINALE_TICKS) == 0


def test_sound_guardrails_respect_env_and_headless_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in (
        "TANUKURA_NO_SPLASH_SOUND",
        "TANUKURA_NO_SPLASH_TAKEOVER",
        "PYTEST_CURRENT_TEST",
        "CI",
        "SSH_CONNECTION",
        "SSH_TTY",
        "TERM",
    ):
        monkeypatch.delenv(var, raising=False)

    assert takeover._sound_enabled() is True

    monkeypatch.setenv("TANUKURA_NO_SPLASH_SOUND", "1")
    assert takeover._sound_enabled() is False
    monkeypatch.delenv("TANUKURA_NO_SPLASH_SOUND")

    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 12345 10.0.0.2 22")
    assert takeover._sound_enabled() is False
    monkeypatch.delenv("SSH_CONNECTION")

    monkeypatch.setenv("TERM", "dumb")
    assert takeover._sound_enabled() is False


def test_synthesize_intro_wav_is_valid_16bit_chiptune() -> None:
    import array
    import io
    import wave

    wav_bytes = takeover.synthesize_intro_wav(duration_seconds=0.5)
    assert wav_bytes[:4] == b"RIFF"
    assert wav_bytes == takeover.synthesize_intro_wav(duration_seconds=0.5)

    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        sr = wf.getframerate()
        assert sr == takeover.AUDIO_SAMPLE_RATE
        raw = wf.readframes(wf.getnframes())

    samples = array.array("h")
    samples.frombytes(raw)
    if sys.byteorder == "big":
        samples.byteswap()
    assert len(samples) == int(round(0.5 * sr))
    peak = max(abs(s) for s in samples)
    assert 1500 < peak <= int(0.45 * 32767)


def test_windows_playback_interrupts_intro_when_finale_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    def fake_start_winmm(data: bytes):
        tag = "intro" if data == b"RIFFintro" else "finale"
        events.append(f"start:{tag}")
        return lambda: events.append(f"stop:{tag}")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(takeover, "_sound_enabled", lambda: True)
    monkeypatch.setattr(takeover, "_start_winmm_pcm", fake_start_winmm)
    monkeypatch.setattr(takeover, "_INTRO_WAV", b"RIFFintro")
    monkeypatch.setattr(takeover, "_FINALE_WAV", b"RIFFfinale")
    monkeypatch.setattr(takeover, "_ACTIVE_AUDIO_STOP", None)

    assert takeover._play_intro_sound() is True
    assert takeover._play_finale_sound() is True
    takeover._stop_finale_sound()

    assert events == ["start:intro", "stop:intro", "start:finale", "stop:finale"]


def test_windows_fallback_uses_snd_memory_without_snd_async(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    done = threading.Event()
    calls: list[tuple[bytes, int]] = []

    def fake_play_sound(data: bytes, flags: int) -> None:
        calls.append((data, flags))
        done.set()

    fake_winsound = types.SimpleNamespace(
        SND_MEMORY=0x0004,
        SND_ASYNC=0x0001,
        PlaySound=fake_play_sound,
    )
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "winsound", fake_winsound)
    monkeypatch.setattr(takeover, "_sound_enabled", lambda: True)
    monkeypatch.setattr(takeover, "_start_winmm_pcm", lambda data: None)
    monkeypatch.setattr(takeover, "_FINALE_WAV", b"RIFFtest")
    monkeypatch.setattr(takeover, "_ACTIVE_AUDIO_STOP", None)

    assert takeover._play_finale_sound() is True
    assert done.wait(timeout=2.0)
    assert calls == [(b"RIFFtest", fake_winsound.SND_MEMORY)]
    assert (calls[0][1] & fake_winsound.SND_ASYNC) == 0


def test_intro_duration_covers_known_and_future_upstream_scenes() -> None:
    def paw_trail(canvas, tick): ...
    def kibble_rain(canvas, tick): ...
    def sniff(canvas, tick): ...
    def future_upstream_scene(canvas, tick): ...

    for scene in (paw_trail, kibble_rain, sniff, future_upstream_scene):
        ticks = takeover._intro_duration_ticks(scene, 80, 24)
        assert takeover.MIN_INTRO_TICKS <= ticks <= takeover.MAX_INTRO_TICKS
    assert takeover._intro_duration_ticks(future_upstream_scene, 80, 24) == takeover.INTRO_TICKS


def test_full_intro_plays_before_glitch_and_glitches_over_live_scene(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_intro_ticks: list[int] = []
    glitched_over_intro: list[bool] = []

    def future_upstream_scene(canvas, tick):
        seen_intro_ticks.append(tick)
        canvas.put(0, 0, "P", takeover.BLUE)

    class FakeThread:
        def __init__(self, splash) -> None:
            self._splash = splash

        def is_alive(self) -> bool:
            # Advance ticks while stop() waits so the full intro + finale play out.
            self._splash._tanukura_tick += 10
            return True

    class FakeSplash:
        def __init__(self, *, enabled: bool = True, scene=None) -> None:
            self._scene = scene or future_upstream_scene
            self._thread = FakeThread(self)
            self.stopped = False

        def frame(self, tick: int, columns: int, lines: int) -> str:
            canvas = FakeCanvas(columns - 1, lines)
            self._scene(canvas, tick)
            if takeover._STATE["finale"] and takeover._STATE["finale_tick"] == 0:
                # Opening glitch frame paints directly over Code Puppy's live scene.
                glitched_over_intro.append(canvas.cells.get((0, 0)) == ("P", takeover.BLUE) or len(canvas.cells) > 1)
            return ""

        def stop(self) -> None:
            self.stopped = True

    upstream_scenes = {"future": future_upstream_scene}
    fake = types.ModuleType("code_puppy.splash")
    fake.Splash = FakeSplash
    fake.SCENES = upstream_scenes
    fake.caption = lambda canvas, tick: None
    package = types.ModuleType("code_puppy")
    package.splash = fake
    monkeypatch.setitem(sys.modules, "code_puppy", package)
    monkeypatch.setitem(sys.modules, "code_puppy.splash", fake)
    monkeypatch.setattr(takeover.time, "sleep", lambda _: None)

    assert takeover.install_splash_takeover() is True
    assert fake.SCENES is upstream_scenes  # never mutates upstream's random scene registry

    splash = FakeSplash()
    splash.frame(0, 80, 24)
    expected_finale_at = splash._tanukura_finale_at
    assert expected_finale_at == takeover.INTRO_TICKS

    # Opening glitch frame overlays the live intro scene.
    splash.frame(expected_finale_at, 80, 24)
    assert expected_finale_at in seen_intro_ticks
    assert glitched_over_intro == [True]

    # stop() waits for the full intro + finale without truncating _tanukura_finale_at.
    splash._tanukura_tick = 10
    splash.stop()
    assert splash._tanukura_finale_at == expected_finale_at
    assert splash._tanukura_tick >= expected_finale_at + takeover.FINALE_TICKS
    assert splash.stopped is True
