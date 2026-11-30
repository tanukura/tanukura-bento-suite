"""`bento guard`: portable 4-layer clean-room scanner (Playbook 00 §4)."""

from __future__ import annotations

from tanukura_bento.guard.policy import GuardPolicy, apply_denylist_file, load_guard_policy
from tanukura_bento.guard.scanner import (
    RECEIPT_TOPIC,
    Finding,
    GuardReport,
    scan_diff,
    scan_files,
    scan_history,
    scan_spec,
    scan_tree,
    shannon_entropy,
    stem,
)

__all__ = [
    "RECEIPT_TOPIC",
    "Finding",
    "GuardPolicy",
    "GuardReport",
    "apply_denylist_file",
    "load_guard_policy",
    "scan_diff",
    "scan_files",
    "scan_history",
    "scan_spec",
    "scan_tree",
    "shannon_entropy",
    "stem",
]
