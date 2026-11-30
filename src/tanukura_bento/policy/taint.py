"""4-level `TaintLevel` lattice & thread-safe `SessionTaintTracker` (`WC-03`)."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from tanukura_spec.taint import (
    TaintLevel,
    elevate_taint,
    join_taint,
    max_taint,
    taint_join,
)

_TAINT_ORDER: dict[TaintLevel, int] = {
    TaintLevel.TRUSTED_SYSTEM: 0,
    TaintLevel.TRUSTED_USER: 1,
    TaintLevel.UNTRUSTED_INTERNAL: 2,
    TaintLevel.UNTRUSTED_EXTERNAL: 3,
}

_VALID_TAINT_NAMES: dict[str, TaintLevel] = {lvl.value: lvl for lvl in TaintLevel}


def coerce_taint_level(
    raw: Any,
    *,
    default: TaintLevel = TaintLevel.TRUSTED_USER,
) -> TaintLevel:
    """Coerce string or enum into `TaintLevel`, defaulting cleanly on None/empty."""
    if raw is None:
        return default
    if isinstance(raw, TaintLevel):
        return raw
    val = getattr(raw, "value", raw)
    text = str(val).strip().upper()
    if not text:
        return default
    if text in _VALID_TAINT_NAMES:
        return _VALID_TAINT_NAMES[text]
    raise ValueError(f"Unsupported TaintLevel: {raw!r}")


def taint_rank(raw: Any) -> int:
    """Return numeric lattice rank (`0=TRUSTED_SYSTEM` .. `3=UNTRUSTED_EXTERNAL`)."""
    level = coerce_taint_level(raw, default=TaintLevel.TRUSTED_USER)
    return _TAINT_ORDER[level]


class SessionTaintTracker:
    """Thread-safe monotonic taint tracker keyed by `workflow_run_id`."""

    def __init__(
        self,
        *,
        on_elevate: Callable[[str, TaintLevel], None] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._levels: dict[str, TaintLevel] = {}
        self._declassified: dict[str, set[str]] = {}
        self._on_elevate = on_elevate

    def record_taint(self, workflow_run_id: str, taint_level: Any) -> TaintLevel:
        """Monotonically elevate taint for *workflow_run_id* via `join_taint`."""
        wfr = str(workflow_run_id or "").strip()
        incoming = coerce_taint_level(taint_level)
        if not wfr:
            return incoming
        elevated = False
        with self._lock:
            current = self._levels.get(wfr)
            joined = incoming if current is None else join_taint(current, incoming)
            if current is None or _TAINT_ORDER[joined] > _TAINT_ORDER[current]:
                self._levels[wfr] = joined
                elevated = True
        if elevated and self._on_elevate is not None:
            self._on_elevate(wfr, joined)
        return joined

    def get_taint(
        self,
        workflow_run_id: str | None,
        *,
        default: TaintLevel | None = None,
    ) -> TaintLevel | None:
        """Return current taint for *workflow_run_id*, or *default* if untracked."""
        if not workflow_run_id:
            return default
        wfr = str(workflow_run_id).strip()
        with self._lock:
            return self._levels.get(wfr, default)

    def effective_taint(
        self,
        workflow_run_id: str | None,
        request_taint: Any,
    ) -> TaintLevel:
        """Join session taint and incoming request taint monotonically."""
        req_lvl = coerce_taint_level(request_taint)
        if not workflow_run_id:
            return req_lvl
        return self.record_taint(workflow_run_id, req_lvl)

    def mark_declassified(self, workflow_run_id: str, gate_token: str) -> None:
        """Record deterministic non-LLM or PEP-5 declassification token for a run."""
        wfr = str(workflow_run_id or "").strip()
        tok = str(gate_token or "").strip()
        if not wfr or not tok:
            return
        with self._lock:
            self._declassified.setdefault(wfr, set()).add(tok)

    def is_declassified(self, workflow_run_id: str | None, gate_token: str | None) -> bool:
        if not workflow_run_id or not gate_token:
            return False
        with self._lock:
            return str(gate_token) in self._declassified.get(str(workflow_run_id).strip(), set())

    def clear(self, workflow_run_id: str | None = None) -> None:
        with self._lock:
            if workflow_run_id is None:
                self._levels.clear()
                self._declassified.clear()
            else:
                wfr = str(workflow_run_id).strip()
                self._levels.pop(wfr, None)
                self._declassified.pop(wfr, None)


__all__ = [
    "SessionTaintTracker",
    "TaintLevel",
    "coerce_taint_level",
    "elevate_taint",
    "join_taint",
    "max_taint",
    "taint_join",
    "taint_rank",
]
