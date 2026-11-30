"""`bento conform`: black-box conformance suite for Cartridges."""

from __future__ import annotations

from tanukura_bento.conform.checks import (
    CHECK_TITLES,
    CHECKS,
    CheckResult,
    ConformReport,
    run_conformance,
)
from tanukura_bento.conform.scaffold import scaffold_reference_cartridge

__all__ = [
    "CHECKS",
    "CHECK_TITLES",
    "CheckResult",
    "ConformReport",
    "run_conformance",
    "scaffold_reference_cartridge",
]
