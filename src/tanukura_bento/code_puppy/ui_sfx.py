"""Zero-leak 16-bit retro console UI sound effects for the Tanukura Bento drawer.

Synthesizes short 16-bit mono PCM cues in memory (stdlib only — no external audio
libraries, no temp files on disk) and plays them on a single persistent background
worker with a fixed-size cache and single-slot coalescing:

- **O(1) RAM**: only the finite set of ``SFX_NAMES`` (~10 short cues, ~120 KB total)
  is ever cached; unknown names are ignored.
- **O(1) threads**: at most one daemon thread (``tanukura-ui-sfx``) for the entire
  session, regardless of how fast keys repeat.
- **O(1) OS handles**: on Windows, a single ``winmm.dll`` ``HWAVEOUT`` handle is
  owned exclusively by the worker thread (zero cross-thread WinMM races), reused
  across rapid menu scrolling, and auto-closed after 30 s of silence + at process exit.
- **Non-blocking UI**: ``play_sfx()`` only updates a single pending slot and signals
  an event (< 10 µs), interrupting any in-flight cue cleanly via ``waveOutReset``.
"""

from __future__ import annotations

import array
import atexit
import io
import math
import os
import shutil
import subprocess
import sys
import threading
import wave
from collections.abc import Callable

__all__ = [
    "SFX_NAMES",
    "SFX_SAMPLE_RATE",
    "SfxEngine",
    "get_sfx_engine",
    "play_drawer_result_sfx",
    "play_sfx",
    "sfx_enabled",
    "synthesize_sfx_pcm",
    "synthesize_sfx_wav",
]

SFX_SAMPLE_RATE = 22050
"""22.05 kHz 16-bit signed mono PCM — authentic crisp 16-bit console character."""

SFX_NAMES: tuple[str, ...] = (
    "cart_insert",
    "nav",
    "select",
    "back",
    "edit",
    "boot",
    "eject",
    "shutdown",
    "blast",
    "noop",
)
"""Fixed finite vocabulary of UI sound cues (bounds cache size forever)."""

_IDLE_CLOSE_S = 30.0
_WHDR_DONE = 0x00000001
_WAVE_MAPPER = 0xFFFFFFFF

_DRAWER_RESULT_TO_SFX: dict[str, str] = {
    "nav": "nav",
    "select": "select",
    "inserted": "cart_insert",
    "open-cartridges": "select",
    "open-cheats": "select",
    "open-emulator": "select",
    "cheat-swap": "blast",
    "cheat-created": "blast",
    "loaded": "select",
    "menu-back": "back",
    "unfocus": "back",
    "boot": "boot",
    "shutdown": "shutdown",
    "eject": "eject",
    "edit": "edit",
    "blasted": "blast",
    "download-start": "boot",
    "download-paused": "edit",
    "download-resumed": "select",
    "download-cancel": "shutdown",
    "download-dismiss": "back",
    "noop": "noop",
}


def sfx_enabled() -> bool:
    """Whether in-session UI SFX should play in this environment."""
    if os.environ.get("TANUKURA_NO_UI_SOUND") or os.environ.get("TANUKURA_NO_SPLASH_SOUND"):
        return False
    # Stay silent during automated pytest runs unless a test explicitly forces SFX.
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("TANUKURA_FORCE_UI_SOUND"):
        return False
    return sys.platform == "win32" or sys.platform.startswith("linux") or sys.platform == "darwin"


# ---------------------------------------------------------------------------
# Pure-stdlib 16-bit PCM synthesis helpers
# ---------------------------------------------------------------------------

def _pulse(phase: float, duty: float = 0.25) -> float:
    frac = phase - math.floor(phase)
    return 1.0 if frac < duty else -1.0


def _tri(phase: float) -> float:
    frac = phase - math.floor(phase)
    return 4.0 * abs(frac - 0.5) - 1.0


def _edge_env(i: int, n: int, attack_s: float = 0.002, release_s: float = 0.004, sr: int = SFX_SAMPLE_RATE) -> float:
    att = max(1, int(attack_s * sr))
    rel = max(1, int(release_s * sr))
    e = 1.0
    if i < att:
        e = min(e, i / att)
    rem = n - 1 - i
    if rem < rel:
        e = min(e, max(0.0, rem) / rel)
    return e


def _quantize_16bit(samples: list[float], peak: float) -> bytes:
    max_abs = max((abs(s) for s in samples), default=0.0)
    scale = (32767.0 * min(max(peak, 0.0), 0.95) / max_abs) if max_abs > 1e-9 else 0.0
    pcm = array.array("h", (max(-32767, min(32767, int(s * scale))) for s in samples))
    if sys.byteorder != "little":
        pcm.byteswap()
    return pcm.tobytes()


def _synth_cart_insert(sr: int) -> bytes:
    """16-bit cartridge slide-in rail + mechanical clunk-click + SNES lock-in chime (~380 ms)."""
    dur = 0.38
    n = int(dur * sr)
    out = [0.0] * n

    # Deterministic LCG noise for ABS plastic rail friction & pin-snap click
    seed = 0x5A17C0DE
    lp_rail = 0.0
    lp_click = 0.0

    thump_ph = 0.0
    chime_ph1 = 0.0
    chime_ph2 = 0.0

    # Arpeggio lock-in notes starting right after the seat clunk: C5 -> G5 -> C6
    notes = (
        (0.150, 0.205, 523.25),   # C5
        (0.200, 0.265, 783.99),   # G5
        (0.255, 0.375, 1046.50),  # C6
    )

    for i in range(n):
        t = i / sr
        seed = (seed * 1664525 + 1013904223) & 0xFFFFFFFF
        white = ((seed >> 16) / 32768.0) - 1.0
        s = 0.0

        # Phase 1 (0..100ms): grooved plastic cartridge sliding down the slot rails
        if t < 0.105:
            p = t / 0.105
            # Descending low-pass friction whoosh + subtle mechanical rib ticks
            alpha = 0.36 - 0.22 * p
            lp_rail += alpha * (white - lp_rail)
            ribs = 0.72 + 0.28 * math.sin(2.0 * math.pi * 58.0 * t)
            env = math.sin(math.pi * p) * 0.42
            s += lp_rail * ribs * env

        # Phase 2 (96..160ms): firm cartridge seat *CLUNK* + gold-pin latch *CLICK*
        if 0.096 <= t < 0.165:
            lt = t - 0.096
            thump_freq = 165.0 * math.exp(-lt * 26.0) + 52.0
            thump_ph += thump_freq / sr
            thump_env = math.exp(-lt * 42.0) * (1.0 - math.exp(-lt * 600.0))
            s += (0.75 * _tri(thump_ph) + 0.25 * math.sin(2.0 * math.pi * thump_ph)) * thump_env * 1.15

        if 0.104 <= t < 0.126:
            ct = t - 0.104
            lp_click += 0.55 * (white - lp_click)
            hp_snap = white - lp_click
            snap_env = math.exp(-ct * 220.0)
            s += hp_snap * snap_env * 0.78

        # Phase 3 (150..380ms): warm 16-bit SNES/GBA cartridge-seated confirm chime
        for t0, t1, freq in notes:
            if t0 <= t < t1:
                nt = t - t0
                env = min(1.0, nt / 0.004) * math.exp(-nt * (11.5 if freq < 1000 else 8.0))
                if t > t1 - 0.006:
                    env *= max(0.0, (t1 - t) / 0.006)
                chime_ph1 += freq / sr
                chime_ph2 += (freq * 2.0) / sr
                voice = 0.52 * _pulse(chime_ph1, 0.25) + 0.38 * _tri(chime_ph1) + 0.10 * _pulse(chime_ph2, 0.5)
                s += voice * env * 0.62

        out[i] = s * _edge_env(i, n, 0.002, 0.006, sr)

    return _quantize_16bit(out, peak=0.42)


def _synth_nav(sr: int) -> bytes:
    """Crisp 16-bit menu cursor tick (~42 ms) for up/down movement."""
    dur = 0.042
    n = int(dur * sr)
    out = [0.0] * n
    ph = 0.0
    for i in range(n):
        t = i / sr
        freq = 880.0 + 290.0 * min(1.0, t / 0.018)  # A5 -> ~D6 snappy micro-pip
        ph += freq / sr
        env = math.exp(-t * 68.0) * _edge_env(i, n, 0.0015, 0.004, sr)
        out[i] = (0.58 * _pulse(ph, 0.25) + 0.42 * _tri(ph)) * env
    return _quantize_16bit(out, peak=0.25)


def _synth_select(sr: int) -> bytes:
    """Classic 2-note 16-bit positive menu confirm (~115 ms)."""
    dur = 0.115
    n = int(dur * sr)
    out = [0.0] * n
    ph = 0.0
    for i in range(n):
        t = i / sr
        if t < 0.045:
            freq = 659.25  # E5
            nt = t
            env = math.exp(-nt * 22.0)
        else:
            freq = 987.77  # B5
            nt = t - 0.045
            env = math.exp(-nt * 24.0)
        ph += freq / sr
        out[i] = (0.55 * _pulse(ph, 0.25) + 0.45 * _tri(ph)) * env * _edge_env(i, n, 0.002, 0.005, sr)
    return _quantize_16bit(out, peak=0.34)


def _synth_back(sr: int) -> bytes:
    """Soft descending 2-note 16-bit menu cancel / Esc (~92 ms)."""
    dur = 0.092
    n = int(dur * sr)
    out = [0.0] * n
    ph = 0.0
    for i in range(n):
        t = i / sr
        freq = 783.99 if t < 0.042 else 587.33  # G5 -> D5
        nt = t if t < 0.042 else (t - 0.042)
        ph += freq / sr
        env = math.exp(-nt * 28.0) * _edge_env(i, n, 0.002, 0.005, sr)
        out[i] = (0.35 * _pulse(ph, 0.5) + 0.65 * _tri(ph)) * env
    return _quantize_16bit(out, peak=0.28)


def _synth_edit(sr: int) -> bytes:
    """Snappy 16-bit toggle/cycle click (~50 ms) for Emulator parameter tweaks."""
    dur = 0.050
    n = int(dur * sr)
    out = [0.0] * n
    ph = 0.0
    for i in range(n):
        t = i / sr
        freq = 1046.50 if t < 0.022 else 1318.51  # C6 -> E6 tiny switch flick
        ph += freq / sr
        env = math.exp(-t * 58.0) * _edge_env(i, n, 0.0015, 0.004, sr)
        out[i] = (0.65 * _pulse(ph, 0.125) + 0.35 * _tri(ph)) * env
    return _quantize_16bit(out, peak=0.26)


def _synth_boot(sr: int) -> bytes:
    """Warm 16-bit console power-on chord fanfare (~330 ms)."""
    dur = 0.33
    n = int(dur * sr)
    out = [0.0] * n
    notes = (
        (0.000, 0.080, 261.63),  # C4
        (0.055, 0.150, 392.00),  # G4
        (0.110, 0.220, 523.25),  # C5
        (0.165, 0.325, 659.25),  # E5
    )
    phs = [0.0] * len(notes)
    bass_ph = 0.0
    for i in range(n):
        t = i / sr
        s = 0.0
        bass_ph += 130.81 / sr  # C3 warm console power hum
        s += _tri(bass_ph) * math.exp(-t * 6.5) * 0.28
        for idx, (t0, t1, freq) in enumerate(notes):
            if t0 <= t < t1:
                nt = t - t0
                phs[idx] += freq / sr
                env = min(1.0, nt / 0.004) * math.exp(-nt * 9.5)
                s += (0.50 * _pulse(phs[idx], 0.25) + 0.50 * _tri(phs[idx])) * env * 0.45
        out[i] = s * _edge_env(i, n, 0.002, 0.008, sr)
    return _quantize_16bit(out, peak=0.40)


def _synth_eject(sr: int) -> bytes:
    """Mechanical spring-pop cartridge eject (~175 ms)."""
    dur = 0.175
    n = int(dur * sr)
    out = [0.0] * n
    seed = 0xE7EC7101
    lp = 0.0
    spring_ph = 0.0
    chime_ph = 0.0
    for i in range(n):
        t = i / sr
        seed = (seed * 1664525 + 1013904223) & 0xFFFFFFFF
        white = ((seed >> 16) / 32768.0) - 1.0
        s = 0.0
        # Upward spring pop (0..65ms)
        if t < 0.065:
            freq = 115.0 + 210.0 * (t / 0.065)
            spring_ph += freq / sr
            s += _tri(spring_ph) * math.exp(-t * 44.0) * 0.85
        # Upward rail slide brush (20..120ms)
        if 0.020 <= t < 0.120:
            p = (t - 0.020) / 0.100
            lp += (0.14 + 0.28 * p) * (white - lp)
            s += lp * math.sin(math.pi * p) * 0.36
        # Descending latch release (75..170ms): E5 -> A4
        if 0.075 <= t < 0.170:
            nt = t - 0.075
            freq = 659.25 if nt < 0.042 else 440.0
            chime_ph += freq / sr
            s += (0.45 * _pulse(chime_ph, 0.25) + 0.55 * _tri(chime_ph)) * math.exp(-nt * 20.0) * 0.50
        out[i] = s * _edge_env(i, n, 0.002, 0.006, sr)
    return _quantize_16bit(out, peak=0.36)


def _synth_shutdown(sr: int) -> bytes:
    """Classic console power-down glide (~230 ms)."""
    dur = 0.23
    n = int(dur * sr)
    out = [0.0] * n
    ph = 0.0
    for i in range(n):
        t = i / sr
        freq = 392.0 * math.exp(-t * 5.2) + 82.0  # smooth power-capacitor droop
        ph += freq / sr
        env = math.exp(-t * 7.5) * _edge_env(i, n, 0.003, 0.010, sr)
        out[i] = (0.35 * _pulse(ph, 0.5) + 0.65 * _tri(ph)) * env
    return _quantize_16bit(out, peak=0.34)


def _synth_blast(sr: int) -> bytes:
    """Celebratory 16-bit ROM-blasted arpeggio (~410 ms) for Emulator BLAST."""
    dur = 0.41
    n = int(dur * sr)
    out = [0.0] * n
    notes = (
        (0.000, 0.095, 523.25),   # C5
        (0.065, 0.160, 659.25),   # E5
        (0.130, 0.230, 783.99),   # G5
        (0.195, 0.405, 1046.50),  # C6 sparkle hold
    )
    phs = [0.0] * len(notes)
    shimmer = 0.0
    for i in range(n):
        t = i / sr
        s = 0.0
        for idx, (t0, t1, freq) in enumerate(notes):
            if t0 <= t < t1:
                nt = t - t0
                phs[idx] += freq / sr
                decay = 6.5 if idx == 3 else 13.0
                env = min(1.0, nt / 0.003) * math.exp(-nt * decay)
                s += (0.58 * _pulse(phs[idx], 0.25) + 0.42 * _tri(phs[idx])) * env * 0.48
        if t >= 0.195:
            shimmer += 2093.0 / sr  # C7 gentle octave shimmer
            s += _pulse(shimmer, 0.125) * math.exp(-(t - 0.195) * 14.0) * 0.14
        out[i] = s * _edge_env(i, n, 0.002, 0.008, sr)
    return _quantize_16bit(out, peak=0.40)


def _synth_noop(sr: int) -> bytes:
    """Soft low bump (~75 ms) for disabled menu items."""
    dur = 0.075
    n = int(dur * sr)
    out = [0.0] * n
    ph = 0.0
    for i in range(n):
        t = i / sr
        freq = 165.0 - 45.0 * (t / dur)
        ph += freq / sr
        env = math.exp(-t * 36.0) * _edge_env(i, n, 0.002, 0.005, sr)
        out[i] = (0.45 * _pulse(ph, 0.5) + 0.55 * _tri(ph)) * env
    return _quantize_16bit(out, peak=0.26)


_SYNTH_BUILDERS: dict[str, Callable[[int], bytes]] = {
    "cart_insert": _synth_cart_insert,
    "nav": _synth_nav,
    "select": _synth_select,
    "back": _synth_back,
    "edit": _synth_edit,
    "boot": _synth_boot,
    "eject": _synth_eject,
    "shutdown": _synth_shutdown,
    "blast": _synth_blast,
    "noop": _synth_noop,
}


def synthesize_sfx_pcm(name: str, sample_rate: int = SFX_SAMPLE_RATE) -> bytes:
    """Synthesize raw 16-bit little-endian mono PCM bytes for a named UI SFX cue."""
    builder = _SYNTH_BUILDERS.get(name)
    if builder is None:
        raise KeyError(f"Unknown SFX cue: {name!r}")
    return builder(sample_rate)


def synthesize_sfx_wav(name: str, sample_rate: int = SFX_SAMPLE_RATE) -> bytes:
    """Wrap a named UI SFX cue into RIFF/WAVE bytes in memory."""
    pcm = synthesize_sfx_pcm(name, sample_rate=sample_rate)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Zero-leak single-worker playback engine
# ---------------------------------------------------------------------------

class SfxEngine:
    """Bounded-memory, single-worker UI SFX engine with instant coalescing interrupt."""

    def __init__(self, *, idle_close_s: float = _IDLE_CLOSE_S) -> None:
        self._idle_close_s = max(1.0, float(idle_close_s))
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._interrupt = threading.Event()
        self._stop = False
        self._pending: str | None = None
        self._worker: threading.Thread | None = None
        # Fixed-bound caches: max len(SFX_NAMES) entries (~120 KB total forever).
        self._pcm_cache: dict[str, bytes] = {}
        self._wav_cache: dict[str, bytes] = {}
        self._ctypes_cache: dict[str, tuple[object, int]] = {}

    @property
    def cached_count(self) -> int:
        return len(self._pcm_cache)

    def _get_pcm(self, name: str) -> bytes:
        pcm = self._pcm_cache.get(name)
        if pcm is None:
            pcm = synthesize_sfx_pcm(name)
            self._pcm_cache[name] = pcm
        return pcm

    def _get_wav(self, name: str) -> bytes:
        wav = self._wav_cache.get(name)
        if wav is None:
            pcm = self._get_pcm(name)
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(SFX_SAMPLE_RATE)
                wf.writeframes(pcm)
            wav = buf.getvalue()
            self._wav_cache[name] = wav
        return wav

    def play(self, name: str) -> bool:
        """Schedule a named SFX non-blockingly (< 10 µs); coalesces rapid repeats."""
        if name not in _SYNTH_BUILDERS or not sfx_enabled():
            return False
        with self._cond:
            if self._stop:
                return False
            self._pending = name
            self._interrupt.set()
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(
                    target=self._run_loop,
                    name="tanukura-ui-sfx",
                    daemon=True,
                )
                self._worker.start()
            self._cond.notify()
        return True

    def close(self) -> None:
        """Stop the background worker and release any open audio device handle."""
        with self._cond:
            self._stop = True
            self._pending = None
            self._interrupt.set()
            self._cond.notify_all()
            worker = self._worker
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=0.5)

    def _run_loop(self) -> None:
        if sys.platform == "win32":
            self._run_winmm_loop()
        else:
            self._run_posix_loop()

    def _take_pending(self, timeout: float | None) -> tuple[bool, str | None]:
        """Wait for the next cue or stop signal. Returns ``(stopped, cue_name)``."""
        with self._cond:
            if self._pending is None and not self._stop:
                self._cond.wait(timeout=timeout)
            if self._stop:
                return True, None
            cue = self._pending
            self._pending = None
            self._interrupt.clear()
            return False, cue

    def _run_winmm_loop(self) -> None:
        import ctypes
        from ctypes import wintypes

        class _WaveFormatEx(ctypes.Structure):
            _fields_ = [
                ("wFormatTag", wintypes.WORD),
                ("nChannels", wintypes.WORD),
                ("nSamplesPerSec", wintypes.DWORD),
                ("nAvgBytesPerSec", wintypes.DWORD),
                ("nBlockAlign", wintypes.WORD),
                ("wBitsPerSample", wintypes.WORD),
                ("cbSize", wintypes.WORD),
            ]

        class _WaveHdr(ctypes.Structure):
            _fields_ = [
                ("lpData", ctypes.c_char_p),
                ("dwBufferLength", wintypes.DWORD),
                ("dwBytesRecorded", wintypes.DWORD),
                ("dwUser", ctypes.c_size_t),
                ("dwFlags", wintypes.DWORD),
                ("dwLoops", wintypes.DWORD),
                ("lpNext", ctypes.c_void_p),
                ("reserved", ctypes.c_size_t),
            ]

        try:
            winmm = ctypes.WinDLL("winmm")
        except Exception:  # noqa: BLE001 - best-effort audio
            return

        wfx = _WaveFormatEx(1, 1, SFX_SAMPLE_RATE, SFX_SAMPLE_RATE * 2, 2, 16, 0)
        hwo: ctypes.c_void_p | None = None

        def _ensure_open() -> ctypes.c_void_p | None:
            nonlocal hwo
            if hwo is not None:
                return hwo
            handle = ctypes.c_void_p()
            if winmm.waveOutOpen(ctypes.byref(handle), _WAVE_MAPPER, ctypes.byref(wfx), 0, 0, 0) != 0:
                return None
            hwo = handle
            return hwo

        def _close_handle() -> None:
            nonlocal hwo
            if hwo is not None:
                try:
                    winmm.waveOutReset(hwo)
                    winmm.waveOutClose(hwo)
                except Exception:  # noqa: BLE001
                    pass
                hwo = None

        try:
            while True:
                # If device is open, time out after idle_close_s so we release HWAVEOUT cleanly.
                stopped, cue = self._take_pending(self._idle_close_s if hwo is not None else None)
                if stopped:
                    break
                if cue is None:
                    _close_handle()
                    continue

                entry = self._ctypes_cache.get(cue)
                if entry is None:
                    pcm = self._get_pcm(cue)
                    entry = (ctypes.create_string_buffer(pcm, len(pcm)), len(pcm))
                    self._ctypes_cache[cue] = entry
                c_buf, pcm_len = entry

                handle = _ensure_open()
                if handle is None:
                    continue

                hdr = _WaveHdr(
                    ctypes.cast(c_buf, ctypes.c_char_p),
                    pcm_len,
                    0,
                    0,
                    0,
                    0,
                    None,
                    0,
                )
                try:
                    if winmm.waveOutPrepareHeader(handle, ctypes.byref(hdr), ctypes.sizeof(hdr)) != 0:
                        _close_handle()
                        continue
                    try:
                        if winmm.waveOutWrite(handle, ctypes.byref(hdr), ctypes.sizeof(hdr)) != 0:
                            _close_handle()
                            continue
                        while not self._interrupt.is_set() and (hdr.dwFlags & _WHDR_DONE) == 0:
                            self._interrupt.wait(0.005)
                        if (hdr.dwFlags & _WHDR_DONE) == 0:
                            winmm.waveOutReset(handle)
                    finally:
                        winmm.waveOutUnprepareHeader(handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
                except Exception:  # noqa: BLE001 - self-heal handle on driver hiccup
                    _close_handle()
        finally:
            _close_handle()

    def _run_posix_loop(self) -> None:
        player = (
            shutil.which("paplay")
            or shutil.which("aplay")
            or (shutil.which("afplay") if sys.platform == "darwin" else None)
        )
        if not player:
            return
        active: subprocess.Popen[bytes] | None = None

        def _reap() -> None:
            nonlocal active
            if active is not None:
                try:
                    if active.poll() is None:
                        active.terminate()
                    active.wait(timeout=0.2)
                except Exception:  # noqa: BLE001
                    pass
                active = None

        try:
            while True:
                stopped, cue = self._take_pending(None)
                if stopped:
                    break
                if cue is None:
                    continue
                _reap()
                base = os.path.basename(player)
                if base == "afplay":
                    continue  # afplay requires a file; keep zero-disk guarantee
                cmd = [player, "-q", "-"] if base == "aplay" else [player]
                try:
                    wav = self._get_wav(cue)
                    proc = subprocess.Popen(
                        cmd,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    active = proc
                    if proc.stdin is not None:
                        proc.stdin.write(wav)
                        proc.stdin.close()
                except Exception:  # noqa: BLE001
                    _reap()
        finally:
            _reap()


_ENGINE_LOCK = threading.Lock()
_ENGINE: SfxEngine | None = None


def get_sfx_engine() -> SfxEngine:
    """Return the process-wide singleton ``SfxEngine`` (registered for ``atexit`` cleanup)."""
    global _ENGINE
    with _ENGINE_LOCK:
        if _ENGINE is None:
            _ENGINE = SfxEngine()
            atexit.register(_ENGINE.close)
        return _ENGINE


def shutdown_sfx() -> None:
    """Close the singleton ``SfxEngine`` if it was created, without spinning up a new one."""
    global _ENGINE
    with _ENGINE_LOCK:
        eng = _ENGINE
        _ENGINE = None
    if eng is not None:
        eng.close()


def play_sfx(name: str) -> bool:
    """Play a named 16-bit UI sound effect asynchronously with zero memory leaks."""
    if name not in _SYNTH_BUILDERS or not sfx_enabled():
        return False
    return get_sfx_engine().play(name)


def play_drawer_result_sfx(result: str | None) -> bool:
    """Map a ``ConsoleDeckState`` / ``EmulatorPanel`` key-handler result string to its 16-bit SFX."""
    if not result:
        return False
    cue = _DRAWER_RESULT_TO_SFX.get(result)
    if not cue:
        return False
    return play_sfx(cue)
