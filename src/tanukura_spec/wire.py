# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tanukura
"""Wire envelope and control message contracts for tanukura-wire/v1."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tanukura_spec.errors import BentoRpcError
from tanukura_spec.taint import TaintLevel

WIRE_VERSION = "1.0"
MAX_FRAME_BYTES = 16 * 1024 * 1024


class BentoContextMetadata(BaseModel):
    """Mandatory `_bento` context propagation envelope on tanukura-wire/v1 messages."""

    model_config = ConfigDict(extra="forbid")

    wire_version: str = Field(default=WIRE_VERSION, min_length=1)
    tenant_id: str = Field(default="tnt_default", min_length=1)
    workspace_id: str = Field(default="ws_local", min_length=1)
    workflow_run_id: str = Field(default="")
    parent_receipt_id: str | None = Field(default=None)
    traceparent: str | None = Field(default=None)
    deadline_epoch_ms: int | None = Field(default=None, ge=0)
    idempotency_key: str | None = Field(default=None)
    taint_level: TaintLevel = Field(default=TaintLevel.TRUSTED_USER)
    capability_token: str | None = Field(default=None)
    stream: bool = Field(default=False)


WireContextMeta = BentoContextMetadata


class WireRequest(BaseModel):
    """JSON-RPC 2.0 request frame carrying `_bento` context metadata."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    jsonrpc: Literal["2.0"] = Field(default="2.0")
    id: str | int = Field(...)
    method: str = Field(..., min_length=1)
    params: dict[str, Any] = Field(default_factory=dict)
    bento: BentoContextMetadata = Field(..., alias="_bento")


WireEnvelope = WireRequest


class WireResponse(BaseModel):
    """JSON-RPC 2.0 response frame carrying either `result` or `error`."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    jsonrpc: Literal["2.0"] = Field(default="2.0")
    id: str | int | None = Field(...)
    result: dict[str, Any] | list[Any] | str | int | float | bool | None = Field(default=None)
    error: BentoRpcError | None = Field(default=None)
    bento: BentoContextMetadata | None = Field(default=None, alias="_bento")

    @model_validator(mode="after")
    def _validate_result_xor_error(self) -> WireResponse:
        if self.result is not None and self.error is not None:
            raise ValueError("WireResponse cannot contain both `result` and `error`")
        if self.result is None and self.error is None:
            raise ValueError("WireResponse must contain either `result` or `error`")
        return self


class WireNotification(BaseModel):
    """JSON-RPC 2.0 notification frame (no `id` expected)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    jsonrpc: Literal["2.0"] = Field(default="2.0")
    method: str = Field(..., min_length=1)
    params: dict[str, Any] = Field(default_factory=dict)
    bento: BentoContextMetadata | None = Field(default=None, alias="_bento")


class InitializeParams(BaseModel):
    """Step 1 (`bento.worker.initialize`) parameters sent by host to worker."""

    model_config = ConfigDict(extra="forbid")

    supported_wire_versions: list[str] = Field(..., min_length=1)
    host_nonce: str = Field(..., min_length=1)
    assigned_limits: dict[str, Any] = Field(default_factory=dict)


class InitializeResult(BaseModel):
    """Step 2 worker handshake reply with declared capabilities and contract SHA-256 digests."""

    model_config = ConfigDict(extra="forbid")

    selected_wire_version: str = Field(default=WIRE_VERSION, min_length=1)
    cartridge_id: str = Field(..., min_length=1)
    version: str = Field(..., min_length=1)
    cartridge_digest: str = Field(..., min_length=1)
    provided_capabilities: list[str] = Field(..., min_length=1)
    schema_sha256s: dict[str, str] = Field(default_factory=dict)
    pid: int = Field(..., ge=1)


class StreamChunkParams(BaseModel):
    """Payload for `bento.stream.chunk` streaming notifications."""

    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(..., min_length=1)
    seq: int = Field(..., ge=0)
    delta: str = Field(default="")
    done: bool = Field(default=False)


StreamChunk = StreamChunkParams


class CancelParams(BaseModel):
    """Payload for cooperative cancellation (`bento.rpc.cancel`)."""

    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(..., min_length=1)
    reason: str = Field(default="CLIENT_CANCELLED", min_length=1)


class PingResult(BaseModel):
    """Worker liveness response for `bento.worker.ping`."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["HEALTHY", "BUSY"] = Field(...)
    memory_rss_mb: float = Field(..., ge=0.0)
    inflight: int = Field(..., ge=0)
