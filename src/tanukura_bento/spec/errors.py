# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tanukura
"""Thin Apache-2.0 re-export wrapper for `tanukura_spec.errors`."""

from __future__ import annotations

from tanukura_spec.errors import (
    ERROR_METADATA,
    BentoErrorCode,
    BentoRpcError,
    WireError,
    WireErrorData,
)

__all__ = [
    "ERROR_METADATA",
    "BentoErrorCode",
    "BentoRpcError",
    "WireError",
    "WireErrorData",
]
