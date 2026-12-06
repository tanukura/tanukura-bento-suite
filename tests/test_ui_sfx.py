"""Tests for zero-leak 16-bit UI sound effects and drawer menu SFX wiring."""

from __future__ import annotations

import io
import struct
import threading
import wave
from pathlib import Path

import pytest
from tanukura_tui.cartridge import CartridgeLibrary
from tanukura_tui.compute import ComputePanel
from tanukura_tui.console_deck import ConsoleDeckState
from tanukura_tui.emulator_view import EmulatorPanel

from tanukura_bento.code_puppy import chat_tui, ui_sfx


def test_all_sfx_cues_synthesize_valid_bounded_16bit_wavs() -> None:
    total_pcm_bytes = 0
    for name in ui_sfx.SFX_NAMES:
        pcm = ui_sfx.synthesize_sfx_pcm(name)
        wav_bytes = ui_sfx.synthesize_sfx_wav(name)
        total_pcm_bytes += len(pcm)
        assert len(pcm) > 0 and len(pcm) % 2 == 0
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            assert wf.getnchannels() == 1
            assert wf.getsampwidth() == 2
            assert wf.getframerate() == ui_sfx.SFX_SAMPLE_RATE
            frames = wf.readframes(wf.getnframes())
            assert frames == pcm
        samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
        peak = max(abs(s) for s in samples)
        assert 1500 < peak <= 32767, f"{name} peak out of expected range: {peak}"
    # Entire soundbank combined stays tiny in RAM (< 150 KB).
    assert total_pcm_bytes < 150_000


def test_sfx_unknown_cue_rejected_and_silent_under_pytest(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(KeyError):
        ui_sfx.synthesize_sfx_pcm("not-a-real-cue")
    assert ui_sfx.sfx_enabled() is False
    assert ui_sfx.play_sfx("nav") is False

    monkeypatch.setenv("TANUKURA_FORCE_UI_SOUND", "1")
    monkeypatch.setenv("TANUKURA_NO_UI_SOUND", "1")
    assert ui_sfx.sfx_enabled() is False
    assert ui_sfx.play_sfx("cart_insert") is False


def test_sfx_engine_single_worker_coalescing_and_bounded_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    played: list[str] = []
    done = threading.Event()

    engine = ui_sfx.SfxEngine(idle_close_s=2.0)

    def _fake_loop() -> None:
        while True:
            stopped, cue = engine._take_pending(None)
            if stopped:
                break
            if cue is not None:
                engine._get_pcm(cue)
                played.append(cue)
                done.set()

    monkeypatch.setattr(engine, "_run_loop", _fake_loop)
    monkeypatch.setenv("TANUKURA_FORCE_UI_SOUND", "1")
    monkeypatch.delenv("TANUKURA_NO_UI_SOUND", raising=False)
    monkeypatch.delenv("TANUKURA_NO_SPLASH_SOUND", raising=False)

    try:
        assert engine.play("nonexistent") is False
        for _ in range(50):
            assert engine.play("nav") is True
        assert done.wait(timeout=1.0)
        assert played and all(c == "nav" for c in played)
        # Coalesced: far fewer plays than 50 rapid repeats, and cache bounded to 1 entry.
        assert engine.cached_count == 1
        assert len([t for t in threading.enumerate() if t.name == "tanukura-ui-sfx"]) <= 1
    finally:
        engine.close()


def test_drawer_menu_and_cartridge_actions_trigger_expected_sfx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    heard: list[str] = []
    monkeypatch.setattr(ui_sfx, "play_sfx", lambda name: heard.append(name) or True)
    monkeypatch.setattr(chat_tui, "play_sfx", lambda name: heard.append(name) or True)

    lib = CartridgeLibrary(directory=tmp_path)
    deck = ConsoleDeckState(library=lib)
    emu = EmulatorPanel(library=lib)
    frame = chat_tui.ChatFrame(compute=ComputePanel(console_deck=deck), emulator=emu)

    # Focus drawer (`alt+t`) and Tab from TENSOR -> TTS
    assert frame.panel_key("alt-t") is True
    assert heard[-1] == "select"
    assert frame.panel_key("tab") is True
    assert frame.active_panel == "tts"
    assert heard[-1] == "nav"

    # Open CARTRIDGES -> select SAMURAI-KATANA -> triggers 16-bit cartridge insert!
    assert frame.handle_drawer_focus_key("enter") is True
    assert heard[-1] == "select"
    assert frame.handle_drawer_focus_key("down") is True
    assert heard[-1] == "nav"
    assert frame.handle_drawer_focus_key("up") is True
    assert heard[-1] == "nav"
    assert frame.handle_drawer_focus_key("enter") is True
    assert heard[-1] == "cart_insert"

    # After inserting, cursor auto-lands on BOOT -> trigger boot, then shutdown, then down -> eject
    assert frame.handle_drawer_focus_key("enter") is True
    assert heard[-1] == "boot"
    assert frame.handle_drawer_focus_key("enter") is True
    assert heard[-1] == "shutdown"
    assert frame.handle_drawer_focus_key("down") is True
    assert heard[-1] == "nav"
    assert frame.handle_drawer_focus_key("enter") is True
    assert heard[-1] == "eject"

    # Switch to ROM GENIE then EMULATOR tab via Tab -> edit workflow -> Esc unfocus
    assert frame.panel_key("tab") is True
    assert frame.active_panel == "rom_genie"
    assert heard[-1] == "nav"
    assert frame.panel_key("alt-f") is True
    assert heard[-1] == "select"
    assert frame.panel_key("tab") is True
    assert frame.active_panel == "emulator"
    assert heard[-1] == "nav"
    assert frame.handle_drawer_focus_key("right") is True
    assert heard[-1] == "edit"
    assert frame.handle_drawer_focus_key("down") is True
    assert heard[-1] == "nav"
    assert frame.handle_drawer_focus_key("down") is True
    assert heard[-1] == "nav"
    assert frame.handle_drawer_focus_key("right") is True
    assert heard[-1] == "edit"
    assert frame.handle_drawer_focus_key("escape") is True
    assert heard[-1] == "back"
