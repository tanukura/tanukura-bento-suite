"""3-step `tanukura-wire/v1` worker handshake & capability verification (`WC-02`)."""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from pydantic import ValidationError

from tanukura_bento.wire.framer import WireProtocolError
from tanukura_spec.errors import BentoErrorCode
from tanukura_spec.wire import (
    MAX_FRAME_BYTES,
    WIRE_VERSION,
    BentoContextMetadata,
    InitializeParams,
    InitializeResult,
)


def build_initialize_request(
    req_id: int | str = 1,
    *,
    host_nonce: str | None = None,
    supported_wire_versions: Sequence[str] = (WIRE_VERSION,),
    assigned_limits: Mapping[str, Any] | None = None,
    bento_meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build step 1 `bento.worker.initialize` JSON-RPC request."""
    params = InitializeParams(
        supported_wire_versions=list(supported_wire_versions),
        host_nonce=host_nonce or secrets.token_hex(16),
        assigned_limits=dict(assigned_limits)
        if assigned_limits is not None
        else {"max_frame_bytes": MAX_FRAME_BYTES},
    )
    meta = (
        dict(bento_meta)
        if bento_meta is not None
        else BentoContextMetadata().model_dump(mode="json")
    )
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "bento.worker.initialize",
        "params": params.model_dump(mode="json"),
        "_bento": meta,
    }


def build_initialized_notification(
    *,
    bento_meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build step 3 `bento.worker.initialized` JSON-RPC notification."""
    meta = (
        dict(bento_meta)
        if bento_meta is not None
        else BentoContextMetadata().model_dump(mode="json")
    )
    return {
        "jsonrpc": "2.0",
        "method": "bento.worker.initialized",
        "params": {},
        "_bento": meta,
    }


def validate_initialize_result(
    cartridge_id: str | None,
    init_result: Mapping[str, Any],
    *,
    expected_capabilities: Sequence[str] | None = None,
    expected_schema_sha256: str | None = None,
    expected_schema_sha256s: Mapping[str, str] | None = None,
    supported_wire_versions: Sequence[str] = (WIRE_VERSION,),
) -> dict[str, Any]:
    """Verify `InitializeResult` capabilities & schema digests (`-32002` on mismatch)."""
    if not isinstance(init_result, Mapping):
        raise WireProtocolError(
            "InitializeResult must be a mapping",
            code=BentoErrorCode.BENTO_ERR_CAPABILITY_MISMATCH.value,
        )

    data = dict(init_result)
    selected_ver = str(data.get("selected_wire_version", ""))
    if selected_ver not in supported_wire_versions:
        raise WireProtocolError(
            f"Unsupported selected_wire_version={selected_ver!r}; expected {list(supported_wire_versions)}",
            code=BentoErrorCode.BENTO_ERR_CAPABILITY_MISMATCH.value,
        )

    actual_cid = str(data.get("cartridge_id", ""))
    if cartridge_id and actual_cid != cartridge_id:
        raise WireProtocolError(
            f"Cartridge ID mismatch: expected {cartridge_id!r}, got {actual_cid!r}",
            code=BentoErrorCode.BENTO_ERR_CAPABILITY_MISMATCH.value,
        )

    # Validate full InitializeResult contract when standard fields are supplied
    if "cartridge_digest" in data and "schema_sha256s" in data:
        try:
            InitializeResult.model_validate(data)
        except ValidationError as exc:
            raise WireProtocolError(
                f"Invalid InitializeResult payload: {exc}",
                code=BentoErrorCode.BENTO_ERR_CAPABILITY_MISMATCH.value,
            ) from exc

    provided = [str(c) for c in (data.get("provided_capabilities") or [])]
    if expected_capabilities:
        missing = [cap for cap in expected_capabilities if cap not in provided]
        if missing:
            raise WireProtocolError(
                f"Missing required capabilities for {cartridge_id or actual_cid}: {missing}",
                code=BentoErrorCode.BENTO_ERR_CAPABILITY_MISMATCH.value,
                data={"missing_capabilities": missing, "provided_capabilities": provided},
            )

    schema_map = data.get("schema_sha256s")
    single_sha = data.get("schema_sha256")
    if expected_schema_sha256:
        matched = False
        if isinstance(single_sha, str) and single_sha == expected_schema_sha256:
            matched = True
        elif isinstance(schema_map, Mapping) and expected_schema_sha256 in schema_map.values():
            matched = True
        if not matched:
            raise WireProtocolError(
                f"Schema SHA-256 mismatch for {cartridge_id or actual_cid}",
                code=BentoErrorCode.BENTO_ERR_CAPABILITY_MISMATCH.value,
                data={"expected_schema_sha256": expected_schema_sha256},
            )

    if expected_schema_sha256s:
        if not isinstance(schema_map, Mapping):
            raise WireProtocolError(
                f"Missing schema_sha256s map for {cartridge_id or actual_cid}",
                code=BentoErrorCode.BENTO_ERR_CAPABILITY_MISMATCH.value,
            )
        for cap, digest in expected_schema_sha256s.items():
            if schema_map.get(cap) != digest:
                raise WireProtocolError(
                    f"Schema digest mismatch for capability {cap}",
                    code=BentoErrorCode.BENTO_ERR_CAPABILITY_MISMATCH.value,
                    data={"capability": cap, "expected": digest, "actual": schema_map.get(cap)},
                )

    return data


def perform_client_handshake(
    send_fn: Callable[[dict[str, Any]], None],
    recv_fn: Callable[[float], dict[str, Any]],
    *,
    cartridge_id: str | None = None,
    expected_capabilities: Sequence[str] | None = None,
    expected_schema_sha256: str | None = None,
    expected_schema_sha256s: Mapping[str, str] | None = None,
    startup_timeout_ms: int = 5000,
) -> dict[str, Any]:
    """Execute the 3-step `tanukura-wire/v1` handshake over an abstract transport."""
    t0 = time.monotonic()
    req = build_initialize_request(req_id=1)
    send_fn(req)

    timeout_sec = max(0.05, startup_timeout_ms / 1000.0)
    resp = recv_fn(timeout_sec)
    if (time.monotonic() - t0) * 1000.0 > startup_timeout_ms * 1.5:
        raise WireProtocolError(
            "Worker handshake exceeded startup_timeout_ms",
            code=BentoErrorCode.BENTO_ERR_DEADLINE_EXCEEDED.value,
        )
    if "error" in resp:
        err = resp["error"]
        code = (
            int(err.get("code", BentoErrorCode.BENTO_ERR_CAPABILITY_MISMATCH.value))
            if isinstance(err, Mapping)
            else BentoErrorCode.BENTO_ERR_CAPABILITY_MISMATCH.value
        )
        raise WireProtocolError(f"Worker handshake error: {err}", code=code, data=err)

    result = resp.get("result")
    validated = validate_initialize_result(
        cartridge_id,
        result if isinstance(result, Mapping) else {},
        expected_capabilities=expected_capabilities,
        expected_schema_sha256=expected_schema_sha256,
        expected_schema_sha256s=expected_schema_sha256s,
    )
    send_fn(build_initialized_notification())
    return validated


__all__ = [
    "build_initialize_request",
    "build_initialized_notification",
    "perform_client_handshake",
    "validate_initialize_result",
]
