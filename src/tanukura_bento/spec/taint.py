# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tanukura
"""Thin Apache-2.0 re-export wrapper for `tanukura_spec.taint`."""

from __future__ import annotations

from tanukura_spec.taint import (
    TaintLevel,
    elevate_taint,
    join_taint,
    max_taint,
    taint_join,
)

__all__ = [
    "TaintLevel",
    "elevate_taint",
    "join_taint",
    "max_taint",
    "taint_join",
]
