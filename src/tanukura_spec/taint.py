# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tanukura
"""Four-level security taint lattice for prompt-injection containment."""

from __future__ import annotations

from enum import StrEnum


class TaintLevel(StrEnum):
    """Ordered 4-level security taint lattice.

    Lattice ordering:
        TRUSTED_SYSTEM < TRUSTED_USER < UNTRUSTED_INTERNAL < UNTRUSTED_EXTERNAL
    """

    TRUSTED_SYSTEM = "TRUSTED_SYSTEM"
    TRUSTED_USER = "TRUSTED_USER"
    UNTRUSTED_INTERNAL = "UNTRUSTED_INTERNAL"
    UNTRUSTED_EXTERNAL = "UNTRUSTED_EXTERNAL"

    @property
    def rank(self) -> int:
        return _TAINT_RANK[self.value]

    def _coerce_other(self, other: object) -> TaintLevel | None:
        if isinstance(other, TaintLevel):
            return other
        if isinstance(other, str):
            try:
                return TaintLevel(other)
            except ValueError:
                return None
        return None

    def _require_coerced(self, other: object) -> TaintLevel | None:
        coerced = self._coerce_other(other)
        if coerced is None and isinstance(other, str):
            raise TypeError(f"Cannot compare TaintLevel with invalid taint string {other!r}")
        return coerced

    def __lt__(self, other: object) -> bool:
        coerced = self._require_coerced(other)
        if coerced is None:
            return NotImplemented
        return self.rank < coerced.rank

    def __le__(self, other: object) -> bool:
        coerced = self._require_coerced(other)
        if coerced is None:
            return NotImplemented
        return self.rank <= coerced.rank

    def __gt__(self, other: object) -> bool:
        coerced = self._require_coerced(other)
        if coerced is None:
            return NotImplemented
        return self.rank > coerced.rank

    def __ge__(self, other: object) -> bool:
        coerced = self._require_coerced(other)
        if coerced is None:
            return NotImplemented
        return self.rank >= coerced.rank


_TAINT_RANK: dict[str, int] = {
    TaintLevel.TRUSTED_SYSTEM.value: 0,
    TaintLevel.TRUSTED_USER.value: 1,
    TaintLevel.UNTRUSTED_INTERNAL.value: 2,
    TaintLevel.UNTRUSTED_EXTERNAL.value: 3,
}


def join_taint(*levels: TaintLevel | str | list[TaintLevel | str] | tuple[TaintLevel | str, ...]) -> TaintLevel:
    """Return the lattice join (least upper bound / maximum severity) across `levels`."""
    flat: list[TaintLevel | str] = []
    for item in levels:
        if isinstance(item, (list, tuple, set)):
            flat.extend(item)
        else:
            flat.append(item)

    if not flat:
        return TaintLevel.TRUSTED_SYSTEM

    highest = TaintLevel.TRUSTED_SYSTEM
    for raw in flat:
        lvl = raw if isinstance(raw, TaintLevel) else TaintLevel(raw)
        if lvl.rank > highest.rank:
            highest = lvl
    return highest


elevate_taint = join_taint
taint_join = join_taint
max_taint = join_taint
