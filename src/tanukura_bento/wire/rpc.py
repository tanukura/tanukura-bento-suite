"""`tanukura-wire/v1` JSON-RPC 2.0 router, envelope validation, streaming & cancel helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from tanukura_bento.wire.framer import WireFramer, WireProtocolError, encode_wire_frame
from tanukura_spec.errors import ERROR_METADATA, BentoErrorCode
from tanukura_spec.wire import (
    MAX_FRAME_BYTES,
    CancelParams,
    PingResult,
    StreamChunkParams,
    WireNotification,
    WireRequest,
)

DEFAULT_CANCEL_GRACE_MS = 250
DEFAULT_HEARTBEAT_INTERVAL_SEC = 15.0
DEFAULT_HEARTBEAT_TIMEOUT_SEC = 3.0


def build_error_response(
    req_id: str | int | None,
    code: int | BentoErrorCode,
    message: str,
    *,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct a canonical JSON-RPC 2.0 error response with `ERROR_METADATA` enrichment."""
    err_data = dict(data or {})
    if isinstance(code, BentoErrorCode):
        enum_code = code
    else:
        try:
            enum_code = BentoErrorCode(int(code))
        except ValueError:
            enum_code = None
    if enum_code is not None and enum_code in ERROR_METADATA:
        meta = ERROR_METADATA[enum_code]
        err_data.setdefault("error_code", meta["error_code"])
        err_data.setdefault("retryable", meta["retryable"])
        err_data.setdefault("http_status", meta["http_status"])
        if meta["retry_after_ms"] is not None:
            err_data.setdefault("retry_after_ms", meta["retry_after_ms"])
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {
            "code": int(code),
            "message": message,
            "data": err_data,
        },
    }


def make_stream_chunk_notification(
    request_id: str | int,
    seq: int,
    delta: str = "",
    *,
    done: bool = False,
) -> dict[str, Any]:
    """Build a `bento.stream.chunk` notification frame dictionary."""
    params = StreamChunkParams(
        request_id=str(request_id),
        seq=seq,
        delta=delta,
        done=done,
    )
    notif = WireNotification(
        method="bento.stream.chunk",
        params=params.model_dump(mode="json"),
    )
    return notif.model_dump(by_alias=True, exclude_none=True)


def make_cancel_notification(
    request_id: str | int,
    reason: str = "CLIENT_CANCELLED",
) -> dict[str, Any]:
    """Build a `bento.rpc.cancel` notification frame dictionary."""
    params = CancelParams(request_id=str(request_id), reason=reason)
    notif = WireNotification(
        method="bento.rpc.cancel",
        params=params.model_dump(mode="json"),
    )
    return notif.model_dump(by_alias=True, exclude_none=True)


def make_ping_result(
    *,
    status: str = "HEALTHY",
    memory_rss_mb: float = 0.0,
    inflight: int = 0,
) -> dict[str, Any]:
    """Build a validated `PingResult` dictionary for `bento.worker.ping`."""
    normalized_status = "BUSY" if status.upper() == "BUSY" else "HEALTHY"
    model = PingResult(
        status=normalized_status,
        memory_rss_mb=max(0.0, float(memory_rss_mb)),
        inflight=max(0, int(inflight)),
    )
    return model.model_dump(mode="json")


class WireRouter:
    """Validates `tanukura-wire/v1` frames and routes `_bento`-scoped JSON-RPC calls."""

    def __init__(
        self,
        *,
        bento_home: str | Path | None = None,
        max_bytes: int = MAX_FRAME_BYTES,
        cancel_grace_ms: int = DEFAULT_CANCEL_GRACE_MS,
    ) -> None:
        self.bento_home = Path(bento_home).resolve() if bento_home is not None else None
        self.framer = WireFramer(max_bytes=max_bytes)
        self.cancel_grace_ms = int(cancel_grace_ms)
        self._handlers: dict[str, Callable[[WireRequest], Any]] = {}

    def register_handler(self, method: str, handler: Callable[[WireRequest], Any]) -> None:
        self._handlers[method] = handler

    def feed_raw_bytes(self, raw_bytes: bytes) -> list[dict[str, Any]]:
        """Feed raw stream bytes through `WireFramer`; raises `WireProtocolError(-32090)` on corruption."""
        return self.framer.feed(raw_bytes)

    def encode_frame(self, payload: Mapping[str, Any]) -> bytes:
        return encode_wire_frame(payload, max_bytes=self.framer.max_bytes)

    def validate_envelope(self, msg: Mapping[str, Any]) -> WireRequest:
        """Enforce mandatory `_bento` context metadata on incoming requests."""
        if not isinstance(msg, Mapping) or "_bento" not in msg or not isinstance(msg.get("_bento"), Mapping):
            raise WireProtocolError(
                "Missing mandatory `_bento` context metadata",
                code=-32602,
            )
        try:
            return WireRequest.model_validate(dict(msg))
        except ValidationError as exc:
            raise WireProtocolError(
                f"Invalid tanukura-wire/v1 envelope: {exc}",
                code=-32602,
            ) from exc

    def dispatch(self, msg: Mapping[str, Any]) -> dict[str, Any]:
        """Validate `_bento` envelope and invoke registered handler, returning JSON-RPC response."""
        req_id = msg.get("id") if isinstance(msg, Mapping) else None
        try:
            req = self.validate_envelope(msg)
        except WireProtocolError as exc:
            return build_error_response(req_id, exc.code, exc.message)

        handler = self._handlers.get(req.method)
        if handler is None:
            return build_error_response(req.id, -32601, f"Method not found: {req.method}")
        try:
            result = handler(req)
        except WireProtocolError as exc:
            return build_error_response(req.id, exc.code, exc.message, data=exc.data)
        except Exception as exc:
            return build_error_response(req.id, -32603, f"Internal worker error: {exc}")
        return {
            "jsonrpc": "2.0",
            "id": req.id,
            "result": result,
        }


__all__ = [
    "DEFAULT_CANCEL_GRACE_MS",
    "DEFAULT_HEARTBEAT_INTERVAL_SEC",
    "DEFAULT_HEARTBEAT_TIMEOUT_SEC",
    "WireRouter",
    "build_error_response",
    "make_cancel_notification",
    "make_ping_result",
    "make_stream_chunk_notification",
]
