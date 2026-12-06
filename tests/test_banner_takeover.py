"""The launch banner: one title bar on the top row, and puppy's wordmark gone."""

from __future__ import annotations

import importlib.util
import re
import sys
import types

import pytest

from tanukura_bento.code_puppy import banner_takeover as takeover

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _strip(text: str) -> str:
    return _ANSI.sub("", text)


class FakeConsole:
    """The one method `print_welcome` uses on a console."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def print(self, *args, **kwargs) -> None:
        self.lines.append(" ".join(str(arg) for arg in args))


@pytest.fixture
def fake_branding(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    """A `code_puppy.branding` whose `print_welcome` calls the global `print_banner`."""
    branding = types.ModuleType("code_puppy.branding")

    def print_banner(console: FakeConsole) -> None:
        console.print("figlet CODE PUPPY art")

    def print_welcome(console: FakeConsole) -> None:
        console.print()
        branding.print_banner(console)  # puppy resolves it in the module globals
        console.print("CODE PUPPY 1.0.3 (pydantic-ai-pax 0.75.0)")

    branding.print_banner = print_banner
    branding.print_welcome = print_welcome
    package = types.ModuleType("code_puppy")
    package.branding = branding
    monkeypatch.setitem(sys.modules, "code_puppy", package)
    monkeypatch.setitem(sys.modules, "code_puppy.branding", branding)
    monkeypatch.setattr(takeover, "_INSTALLED", False)
    return branding


def test_the_heading_is_the_bento_wordmark() -> None:
    assert _strip(takeover.tanukura_heading()) == "狸 TANUKURA · BENTO · code puppy"


def test_the_heading_is_painted_by_the_theme() -> None:
    assert "\x1b[" in takeover.tanukura_heading()


def test_the_banner_falls_back_to_a_plain_heading_without_the_tui(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "tanukura_tui.ui", None)
    console = FakeConsole()

    takeover.print_banner(console)

    assert _strip(console.lines[0]) == "狸 TANUKURA · BENTO · code puppy"


def test_install_replaces_the_figlet_wordmark(fake_branding: types.ModuleType) -> None:
    assert takeover.install_banner_takeover() is True
    console = FakeConsole()

    fake_branding.print_welcome(console)

    assert console.lines[0] == ""  # puppy's own breathing room, above the heading
    assert _strip(console.lines[1]) == "狸 TANUKURA · BENTO · code puppy"
    assert not any("figlet" in line for line in console.lines)
    assert "CODE PUPPY 1.0.3" in console.lines[2]  # the version line stays where it was


def test_install_is_idempotent(fake_branding: types.ModuleType) -> None:
    assert takeover.install_banner_takeover() is True
    patched = fake_branding.print_banner
    assert takeover.install_banner_takeover() is True
    assert fake_branding.print_banner is patched


def test_the_takeover_can_be_switched_off(
    fake_branding: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(takeover.TAKEOVER_VARIABLE, "1")
    console = FakeConsole()

    assert takeover.install_banner_takeover() is False
    fake_branding.print_welcome(console)

    assert any("figlet" in line for line in console.lines)


@pytest.mark.skipif(
    importlib.util.find_spec("code_puppy") is not None,
    reason="Code Puppy is installed, so branding really is importable",
)
def test_install_is_a_no_op_without_code_puppy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, "code_puppy", raising=False)
    monkeypatch.delitem(sys.modules, "code_puppy.branding", raising=False)
    monkeypatch.setattr(takeover, "_INSTALLED", False)
    assert takeover.install_banner_takeover() is False


def test_the_pup_entry_patches_the_banner_before_code_puppy_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tanukura_bento.code_puppy import pup_entry

    started: list[list[str]] = []
    branding = types.ModuleType("code_puppy.branding")

    def print_banner(console: FakeConsole) -> None:
        console.print("figlet CODE PUPPY art")

    branding.print_banner = print_banner
    branding.print_welcome = lambda console: branding.print_banner(console)
    main_module = types.ModuleType("code_puppy.main")
    main_module.main_entry = lambda: started.append(list(sys.argv))
    package = types.ModuleType("code_puppy")
    package.branding = branding
    package.main = main_module
    for name, module in (
        ("code_puppy", package),
        ("code_puppy.branding", branding),
        ("code_puppy.main", main_module),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(pup_entry, "_BANNER", "tanukura_banner_takeover_test")
    monkeypatch.setattr(sys, "argv", ["pup_entry.py", "--version"])

    pup_entry.main()

    assert started == [["pup", "--version"]]
    console = FakeConsole()
    branding.print_welcome(console)
    assert _strip(console.lines[-1]) == "狸 TANUKURA · BENTO · code puppy"


def test_print_banner_clears_tty_scrollback_and_transcript_on_fresh_session() -> None:
    """Fresh sessions wipe prior TTY viewport+scrollback and any retained transcript lines."""

    class _RawTty:
        def __init__(self) -> None:
            self.written: list[str] = []

        def isatty(self) -> bool:
            return True

        def write(self, data: str) -> int:
            self.written.append(data)
            return len(data)

        def flush(self) -> None:
            pass

    class _FakeTranscript:
        def __init__(self) -> None:
            self.cleared = 0

        def clear(self) -> None:
            self.cleared += 1

    class _TranscriptOut:
        def __init__(self) -> None:
            self.output = _RawTty()
            self.transcript = _FakeTranscript()

    class _TtyConsole(FakeConsole):
        def __init__(self) -> None:
            super().__init__()
            self.is_terminal = True
            self.file = _TranscriptOut()

    console = _TtyConsole()
    takeover.print_banner(console)
    assert console.file.output.written == [takeover.CLEAR_SCREEN_AND_SCROLLBACK]
    assert console.file.transcript.cleared == 1
    # When Bento's full-screen header row owns Row 1, print_banner must NOT print a duplicate heading.
    assert console.lines == []


def test_bento_editor_dedupes_preexisting_transcript_banner() -> None:
    """If print_welcome ran before BentoEditor attached, Row 1 deduplicates the leading banner line."""
    from collections import deque

    from tanukura_bento.code_puppy.bento_editor import BentoEditorMixin

    class _Item:
        def __init__(self, plain: str) -> None:
            self.plain = plain

    class _FakeTranscript:
        def __init__(self, lines: list[str]) -> None:
            self._items = deque(_Item(line) for line in lines)

    fake_editor = object.__new__(BentoEditorMixin)
    tr = _FakeTranscript(["", "狸 TANUKURA · BENTO · code puppy", "code-puppy 1.0.3"])
    fake_editor.output = types.SimpleNamespace(transcript=tr)
    fake_editor.console = types.SimpleNamespace(file=None)

    fake_editor._dedupe_transcript_banner()
    assert [it.plain for it in tr._items] == ["code-puppy 1.0.3"]
