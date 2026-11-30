"""Checkpointed `Auto-Yield` preemption and resume (Playbook 08 §7): yield to the user in <=250 ms, lose no work."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tanukura_bento.storage.atomic import atomic_write_bytes

try:  # `zstandard` is a declared dependency; the fallback only covers genuinely zstd-less wheels
    import zstandard as _zstd
except ImportError:  # pragma: no cover
    _zstd = None

YIELD_SLO_MS = 250.0
BUSY_TOPICS = frozenset({"cluster.busy", "cluster.busy.v1"})
IDLE_TOPICS = frozenset({"cluster.idle", "cluster.idle.v1"})


class Preempted(Exception):  # noqa: N818 - control-flow signal, not an error
    """Raised inside a stage when the controller asks it to yield; the partial state is checkpointed."""


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def state_digest(state: Any) -> str:
    return hashlib.sha256(_canonical(state)).hexdigest()


CHECKPOINT_DIRNAME = "checkpoints"
CHECKPOINT_SUFFIX = ".ckpt.zst"
LEGACY_CHECKPOINT_SUFFIX = ".ckpt.json"
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


def checkpoint_dir(data_dir: str | Path | None = None) -> Path:
    """`${CARTRIDGE_DATA_DIR}/checkpoints`, created on demand (Playbook 08 §7)."""
    root = Path(data_dir) if data_dir is not None else Path(
        os.environ.get("CARTRIDGE_DATA_DIR") or Path.cwd() / "data"
    )
    target = root / CHECKPOINT_DIRNAME
    target.mkdir(parents=True, exist_ok=True)
    return target


def _safe_name(job_id: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in job_id)


def _decode_checkpoint(raw: bytes, path: str | Path) -> dict[str, Any]:
    """Decode a `<job_id>.ckpt.zst` zstd frame, or a legacy `<job_id>.ckpt.json` payload."""
    if raw.startswith(_ZSTD_MAGIC):
        if _zstd is None:
            raise ValueError(f"checkpoint {path} is zstd-compressed but the zstandard module is unavailable")
        raw = _zstd.ZstdDecompressor().decompress(raw)
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError(f"checkpoint {path} is not a JSON object")
    return doc


def load_checkpoint_file(path: str | Path) -> dict[str, Any]:
    """Read a checkpoint (`.ckpt.zst`, or legacy `.ckpt.json`) and verify its digest.

    Raises `ValueError` (corrupt zstd frame, non-JSON payload, digest mismatch) or `OSError`
    (unreadable file) so callers restart cleanly instead of resuming from garbage.
    """
    doc = _decode_checkpoint(Path(path).read_bytes(), path)
    digest = doc.pop("sha256", None)
    if digest != hashlib.sha256(_canonical(doc)).hexdigest():
        raise ValueError(f"checkpoint {path} digest mismatch")
    return doc


class CheckpointStore:
    """Content-addressed, atomically written job checkpoints (`DUR-07`).

    Checkpoints are zstd-compressed `<job_id>.ckpt.zst`, written through `AtomicFileWriter`
    (`.tmp` → fsync → rename) so a preempted job never leaves a torn file (Playbook 08 §7).
    Legacy `<job_id>.ckpt.json` checkpoints stay readable, and writes only degrade to JSON when
    the `zstandard` module genuinely cannot be imported.
    """

    def __init__(self, directory: str | Path) -> None:
        self.dir = Path(directory)
        self.compressed = _zstd is not None

    @property
    def suffix(self) -> str:
        return CHECKPOINT_SUFFIX if self.compressed else LEGACY_CHECKPOINT_SUFFIX

    def path(self, job_id: str) -> Path:
        return self.dir / f"{_safe_name(job_id)}{self.suffix}"

    def legacy_path(self, job_id: str) -> Path:
        return self.dir / f"{_safe_name(job_id)}{LEGACY_CHECKPOINT_SUFFIX}"

    def save(self, job_id: str, *, stage: int, state: Any, partial: Any = None) -> str:
        body = {"job_id": job_id, "stage": stage, "state": state, "partial": partial}
        digest = hashlib.sha256(_canonical(body)).hexdigest()
        raw = json.dumps({"sha256": digest, **body}, sort_keys=True).encode("utf-8")
        atomic_write_bytes(self.path(job_id), _zstd.ZstdCompressor().compress(raw) if self.compressed else raw)
        return digest

    def load(self, job_id: str) -> dict[str, Any] | None:
        for candidate in self._candidates(job_id):
            if not candidate.is_file():
                continue
            try:
                doc = _decode_checkpoint(candidate.read_bytes(), candidate)
            except (ValueError, OSError):
                continue  # torn/corrupt checkpoint is ignored; the job restarts from scratch rather than resume wrongly
            digest = doc.pop("sha256", None)
            if digest == hashlib.sha256(_canonical(doc)).hexdigest():
                return doc
        return None

    def clear(self, job_id: str) -> None:
        for candidate in self._candidates(job_id):
            candidate.unlink(missing_ok=True)

    def _candidates(self, job_id: str) -> tuple[Path, ...]:
        current = self.path(job_id)
        legacy = self.legacy_path(job_id)
        return (current,) if current == legacy else (current, legacy)


class YieldController:
    """Bridges `cluster.busy` / `cluster.idle` events to cooperative preemption."""

    def __init__(self) -> None:
        self._busy = threading.Event()
        self._busy_at: float | None = None
        self._idle = threading.Event()
        self._idle.set()

    def signal_busy(self) -> None:
        self._busy_at = time.monotonic()
        self._idle.clear()
        self._busy.set()

    def signal_idle(self) -> None:
        self._busy.clear()
        self._idle.set()

    def handle_event(self, topic: str) -> None:
        if topic in BUSY_TOPICS:
            self.signal_busy()
        elif topic in IDLE_TOPICS:
            self.signal_idle()

    def should_yield(self) -> bool:
        return self._busy.is_set()

    def wait_idle(self, timeout: float | None = None) -> bool:
        return self._idle.wait(timeout)

    @property
    def busy_since(self) -> float | None:
        return self._busy_at if self._busy.is_set() else None


@dataclass
class StageContext:
    """Passed to each stage so long stages can poll `should_yield()` and persist partial progress."""

    controller: YieldController
    partial: Any = None

    def checkpoint_point(self, partial: Any = None) -> None:
        if partial is not None:
            self.partial = partial
        if self.controller.should_yield():
            raise Preempted


Stage = Callable[[dict[str, Any], StageContext], dict[str, Any]]


@dataclass
class RunOutcome:
    completed: bool
    state: dict[str, Any]
    stage: int
    yield_latency_ms: float | None = None
    resumed_from_stage: int | None = None
    digest: str = ""
    events: list[str] = field(default_factory=list)


# public-api: https://tanukura.dev/bento/autoyield#checkpointedjob
class CheckpointedJob:
    """A deterministic DAG-of-stages job that checkpoints at stage boundaries and on preemption."""

    def __init__(self, job_id: str, stages: Sequence[Stage], store: CheckpointStore, *, initial_state: dict[str, Any] | None = None) -> None:
        self.job_id, self.stages, self.store = job_id, list(stages), store
        self.initial_state = dict(initial_state or {})

    def run(self, controller: YieldController) -> RunOutcome:
        ckpt = self.store.load(self.job_id)
        stage = int(ckpt["stage"]) if ckpt else 0
        state = dict(ckpt["state"]) if ckpt else dict(self.initial_state)
        partial = ckpt.get("partial") if ckpt else None
        out = RunOutcome(False, state, stage, resumed_from_stage=stage if ckpt else None)
        while stage < len(self.stages):
            if controller.should_yield():
                return self._yield(out, controller, stage, state, partial)
            ctx = StageContext(controller, partial)
            try:
                state = self.stages[stage](dict(state), ctx)
            except Preempted:
                partial = ctx.partial
                return self._yield(out, controller, stage, state, partial)
            stage += 1
            partial = None
            self.store.save(self.job_id, stage=stage, state=state, partial=None)
            out.events.append(f"stage_{stage}_committed")
        out.completed, out.state, out.stage = True, state, stage
        out.digest = state_digest(state)
        self.store.clear(self.job_id)
        return out

    def _yield(self, out: RunOutcome, controller: YieldController, stage: int, state: dict[str, Any], partial: Any) -> RunOutcome:
        self.store.save(self.job_id, stage=stage, state=state, partial=partial)
        since = controller.busy_since
        out.state, out.stage = state, stage
        out.yield_latency_ms = (time.monotonic() - since) * 1000 if since is not None else 0.0
        out.events.append("yielded")
        return out
