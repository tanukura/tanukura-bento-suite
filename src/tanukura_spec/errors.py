# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tanukura
"""Canonical JSON-RPC error taxonomy (-32001..-32091) for tanukura-wire/v1."""

from __future__ import annotations

from enum import IntEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class BentoErrorCode(IntEnum):
    """Canonical Bento JSON-RPC error codes."""

    BENTO_ERR_UNAUTHENTICATED = -32001
    BENTO_ERR_CAPABILITY_MISMATCH = -32002
    BENTO_ERR_BACKPRESSURE_SHED = -32008
    BENTO_ERR_POLICY_DENIED = -32010
    BENTO_ERR_POLICY_FAIL_CLOSED = -32011
    BENTO_ERR_TAINT_VIOLATION = -32012
    BENTO_ERR_APPROVAL_REQUIRED = -32015
    BENTO_ERR_QUOTA_EXCEEDED = -32020
    BENTO_ERR_CARTRIDGE_REVOKED = -32024
    BENTO_ERR_STORAGE_EXHAUSTED = -32025
    BENTO_ERR_CIRCUIT_OPEN = -32030
    BENTO_ERR_DEADLINE_EXCEEDED = -32040
    BENTO_ERR_PROTOCOL_CORRUPTION = -32090
    BENTO_ERR_POISON_INPUT = -32091


ERROR_METADATA: dict[BentoErrorCode, dict[str, Any]] = {
    BentoErrorCode.BENTO_ERR_UNAUTHENTICATED: {
        "error_code": "BENTO_ERR_UNAUTHENTICATED",
        "http_status": 401,
        "retryable": False,
        "retry_after_ms": None,
    },
    BentoErrorCode.BENTO_ERR_CAPABILITY_MISMATCH: {
        "error_code": "BENTO_ERR_CAPABILITY_MISMATCH",
        "http_status": 502,
        "retryable": False,
        "retry_after_ms": None,
    },
    BentoErrorCode.BENTO_ERR_BACKPRESSURE_SHED: {
        "error_code": "BENTO_ERR_BACKPRESSURE_SHED",
        "http_status": 429,
        "retryable": True,
        "retry_after_ms": 500,
    },
    BentoErrorCode.BENTO_ERR_POLICY_DENIED: {
        "error_code": "BENTO_ERR_POLICY_DENIED",
        "http_status": 403,
        "retryable": False,
        "retry_after_ms": None,
    },
    BentoErrorCode.BENTO_ERR_POLICY_FAIL_CLOSED: {
        "error_code": "BENTO_ERR_POLICY_FAIL_CLOSED",
        "http_status": 503,
        "retryable": False,
        "retry_after_ms": None,
    },
    BentoErrorCode.BENTO_ERR_TAINT_VIOLATION: {
        "error_code": "BENTO_ERR_TAINT_VIOLATION",
        "http_status": 403,
        "retryable": False,
        "retry_after_ms": None,
    },
    BentoErrorCode.BENTO_ERR_APPROVAL_REQUIRED: {
        "error_code": "BENTO_ERR_APPROVAL_REQUIRED",
        "http_status": 202,
        "retryable": True,
        "retry_after_ms": 1000,
    },
    BentoErrorCode.BENTO_ERR_QUOTA_EXCEEDED: {
        "error_code": "BENTO_ERR_QUOTA_EXCEEDED",
        "http_status": 429,
        "retryable": False,
        "retry_after_ms": None,
    },
    BentoErrorCode.BENTO_ERR_CARTRIDGE_REVOKED: {
        "error_code": "BENTO_ERR_CARTRIDGE_REVOKED",
        "http_status": 403,
        "retryable": False,
        "retry_after_ms": None,
    },
    BentoErrorCode.BENTO_ERR_STORAGE_EXHAUSTED: {
        "error_code": "BENTO_ERR_STORAGE_EXHAUSTED",
        "http_status": 507,
        "retryable": False,
        "retry_after_ms": None,
    },
    BentoErrorCode.BENTO_ERR_CIRCUIT_OPEN: {
        "error_code": "BENTO_ERR_CIRCUIT_OPEN",
        "http_status": 503,
        "retryable": True,
        "retry_after_ms": 1000,
    },
    BentoErrorCode.BENTO_ERR_DEADLINE_EXCEEDED: {
        "error_code": "BENTO_ERR_DEADLINE_EXCEEDED",
        "http_status": 504,
        "retryable": True,
        "retry_after_ms": 250,
    },
    BentoErrorCode.BENTO_ERR_PROTOCOL_CORRUPTION: {
        "error_code": "BENTO_ERR_PROTOCOL_CORRUPTION",
        "http_status": 502,
        "retryable": False,
        "retry_after_ms": None,
    },
    BentoErrorCode.BENTO_ERR_POISON_INPUT: {
        "error_code": "BENTO_ERR_POISON_INPUT",
        "http_status": 422,
        "retryable": False,
        "retry_after_ms": None,
    },
}

_VALID_ERROR_NAMES: frozenset[str] = frozenset(code.name for code in BentoErrorCode)


class WireErrorData(BaseModel):
    """Structured `error.data` payload on tanukura-wire/v1 JSON-RPC errors."""

    model_config = ConfigDict(extra="forbid")

    error_code: str = Field(..., min_length=1)
    retryable: bool = Field(...)
    retry_after_ms: int | None = Field(default=None, ge=0)
    http_status: int | None = Field(default=None, ge=100, le=599)
    policy_decision: dict[str, Any] | None = Field(default=None)

    @field_validator("error_code")
    @classmethod
    def _validate_error_code(cls, v: str) -> str:
        if v not in _VALID_ERROR_NAMES:
            raise ValueError(f"Unknown Bento error_code {v!r}; expected one of {sorted(_VALID_ERROR_NAMES)}")
        return v

    @field_validator("policy_decision", mode="before")
    @classmethod
    def _coerce_policy_decision(cls, v: Any) -> dict[str, Any] | None:
        if v is None:
            return None
        if hasattr(v, "model_dump"):
            return v.model_dump(mode="json")
        if isinstance(v, dict):
            return v
        raise ValueError("policy_decision must be a mapping or PolicyDecision instance")


class BentoRpcError(BaseModel):
    """Canonical JSON-RPC 2.0 error object constrained to the 14 Bento error codes."""

    model_config = ConfigDict(extra="forbid")

    code: BentoErrorCode = Field(...)
    message: str = Field(..., min_length=1)
    data: WireErrorData | None = Field(default=None)

    @field_validator("code", mode="before")
    @classmethod
    def _validate_code(cls, v: Any) -> BentoErrorCode:
        if isinstance(v, bool):
            raise ValueError("Boolean is not a valid BentoErrorCode")
        if isinstance(v, BentoErrorCode):
            return v
        if isinstance(v, int):
            try:
                return BentoErrorCode(v)
            except ValueError as exc:
                raise ValueError(f"Invalid BentoErrorCode integer: {v}") from exc
        if isinstance(v, str):
            if v in BentoErrorCode.__members__:
                return BentoErrorCode[v]
            try:
                return BentoErrorCode(int(v))
            except (ValueError, TypeError) as exc:
                raise ValueError(f"Invalid BentoErrorCode string: {v!r}") from exc
        raise ValueError(f"Invalid BentoErrorCode: {v!r}")

    @model_validator(mode="after")
    def _validate_data_consistency(self) -> BentoRpcError:
        if self.data is not None and self.data.error_code != self.code.name:
            raise ValueError(
                f"data.error_code {self.data.error_code!r} does not match code {self.code.name!r}"
            )
        return self


WireError = BentoRpcError
