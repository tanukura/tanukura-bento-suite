"""Where the drawer's numbers come from: this machine's GPUs and the agent's live counters.

`tanukura-tui` knows how to *draw* a `GpuSample` and a `TokenSample`; this module is the other
half. Both sources are cheap enough to poll once a frame — the GPU poller reads a cache a
background thread refreshes every second, and a token reading is a handful of attribute reads
on the `Status` pax already keeps for its own status row.

Neither may raise: a drawer that breaks the prompt is worse than a drawer that says nothing.
"""

from __future__ import annotations

import shutil
import subprocess
import threading
import weakref
from collections.abc import Callable
from typing import Any

from tanukura_tui.gpu import GpuSample
from tanukura_tui.tokens import TokenSample

__all__ = [
    "GPU_POLL_S",
    "GpuPoller",
    "gpu_samples",
    "install_status_telemetry",
    "parse_nvidia_smi",
    "token_reading",
]

GPU_POLL_S = 1.0
"""How often the GPU poller refreshes its cache; a frame reads the cache, never the hardware."""

_NVIDIA_FIELDS = ("name", "utilization.gpu", "memory.used", "memory.total", "temperature.gpu")

_STATE: dict[str, Any] = {"status": None, "gpu": None}


def parse_nvidia_smi(text: str) -> tuple[GpuSample, ...]:
    """`name, util, mem_used, mem_total, temp` per line → samples; unreadable rows are skipped.

    `nvidia-smi` writes `[N/A]` for a value a card does not report, and a laptop's dGPU is
    absent from the list while it sleeps — both read as "nothing to graph", never an error.
    """
    samples: list[GpuSample] = []
    for line in text.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 4 or not parts[0]:
            continue
        try:
            utilisation = float(parts[1])
            used = float(parts[2])
            total = float(parts[3])
        except ValueError:
            continue
        temperature: float | None = None
        if len(parts) > 4:
            try:
                temperature = float(parts[4])
            except ValueError:
                temperature = None
        memory = (used / total * 100.0) if total > 0 else 0.0
        samples.append(GpuSample(name=parts[0], utilisation=utilisation, memory=memory, temperature=temperature))
    return tuple(samples)


def _nvidia_smi() -> str:
    """Run `nvidia-smi` once; an absent binary or a slow card reads as no output."""
    executable = shutil.which("nvidia-smi")
    if executable is None:
        return ""
    try:
        done = subprocess.run(
            [executable, f"--query-gpu={','.join(_NVIDIA_FIELDS)}", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout or ""


class GpuPoller:
    """A daemon thread refreshing the GPU cache, so a frame never waits on `nvidia-smi`."""

    def __init__(self, *, run: Callable[[], str] | None = None, interval: float = GPU_POLL_S) -> None:
        self._run = run or _nvidia_smi
        self._interval = max(0.2, float(interval))
        self._samples: tuple[GpuSample, ...] = ()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def samples(self) -> tuple[GpuSample, ...]:
        """The newest readings, starting the poller on first use."""
        self._start()
        with self._lock:
            return self._samples

    def refresh(self) -> tuple[GpuSample, ...]:
        """Read the cards now and cache them; a failing reader reads as none."""
        try:
            text = self._run()
        except Exception:  # noqa: BLE001 - telemetry must never break the chat screen
            text = ""
        fresh = parse_nvidia_smi(text)
        with self._lock:
            self._samples = fresh
        return fresh

    def stop(self) -> None:
        """Ask the poller to finish; the thread is a daemon, so this is only for tidy tests."""
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=1.0)

    def _start(self) -> None:
        if self._thread is not None:
            return
        self.refresh()  # the first frame gets real numbers, not an empty drawer
        self._thread = threading.Thread(target=self._loop, name="tanukura-gpu", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.refresh()
            self._stop.wait(self._interval)


def gpu_samples() -> tuple[GpuSample, ...]:
    """The drawer's GPU source: this machine's cards, or nothing when it has none."""
    poller = _STATE["gpu"]
    if poller is None:
        poller = _STATE["gpu"] = GpuPoller()
    return poller.samples()


def install_status_telemetry() -> bool:
    """Record the `Status` pax hands each prompt, so the drawer can read the live counters.

    pax builds one `StatusLine` per turn around the session's `Status`, and that object is
    where the context figure, the live streamed-character count and the settled output
    tokens live. Wrapping its constructor is the one seam that keeps the numbers live
    without touching the turn; `False` means pax is absent or already wrapped.
    """
    try:
        from pydantic_ai_pax.ui.rendering import status as pax_status
    except Exception:  # noqa: BLE001 - Code Puppy's own runtime may be absent
        return False
    line = getattr(pax_status, "StatusLine", None)
    init = getattr(line, "__init__", None)
    if not callable(init) or getattr(init, "_tanukura_status", False):
        return False

    def recording_init(self: Any, *args: Any, **kwargs: Any) -> None:
        init(self, *args, **kwargs)
        live = getattr(self, "status", None)
        _STATE["status"] = weakref.ref(live) if live is not None else None

    recording_init._tanukura_status = True  # type: ignore[attr-defined]
    line.__init__ = recording_init
    return True


def token_reading() -> TokenSample | None:
    """The live counters for the shown session, or `None` before its first turn.

    pax paints the focused subagent's figures on its own row while one runs; the drawer
    follows the same rule, so the numbers are never those of an idle parent.
    """
    status = _live_status()
    if status is None:
        return None
    focused = getattr(status, "subagent", None)
    if callable(focused):
        try:
            status = focused() or status
        except Exception:  # noqa: BLE001 - telemetry must never break the chat screen
            pass
    cost = getattr(status, "cost", None)
    return TokenSample(
        context_tokens=_count(status, "context_tokens"),
        context_window=_count(status, "window") or _count(status, "context_window") or _count(status, "model_window"),
        output_tokens=_count(status, "output_tokens"),
        streamed_chars=_count(status, "streamed_chars"),
        cost=float(cost) if cost is not None else 0.0,
        model=str(getattr(status, "model", "") or ""),
        activity=str(getattr(status, "activity", "") or "ready"),
    )


def _live_status() -> Any | None:
    """The `Status` of the last prompt pax drew, while it is still alive."""
    reference = _STATE["status"]
    return reference() if reference is not None else None


def _count(status: Any, name: str) -> int:
    """One token counter, or 0 when pax has not filled it in yet."""
    try:
        return int(getattr(status, name, 0) or 0)
    except (TypeError, ValueError):
        return 0
