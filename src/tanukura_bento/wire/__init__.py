"""`tanukura-wire/v1` protocol framing, handshake, RPC routing, and transport isolation."""

from tanukura_bento.wire.framer import (
    MAX_FRAME_BYTES,
    MAX_HEADER_BYTES,
    WIRE_CONTENT_TYPE,
    WireFramer,
    WireProtocolError,
    encode_wire_frame,
    parse_wire_frames,
)
from tanukura_bento.wire.handshake import (
    build_initialize_request,
    build_initialized_notification,
    perform_client_handshake,
    validate_initialize_result,
)
from tanukura_bento.wire.rpc import (
    DEFAULT_CANCEL_GRACE_MS,
    DEFAULT_HEARTBEAT_INTERVAL_SEC,
    DEFAULT_HEARTBEAT_TIMEOUT_SEC,
    WireRouter,
    build_error_response,
    make_cancel_notification,
    make_ping_result,
    make_stream_chunk_notification,
)
from tanukura_bento.wire.transports import (
    apply_uds_permissions,
    build_win32_owner_only_dacl,
    install_stdio_fd_isolation,
    named_pipe_name,
    prepare_http_loopback_bootstrap,
    spiffe_svid_uri,
    uds_socket_path,
)

__all__ = [
    "DEFAULT_CANCEL_GRACE_MS",
    "DEFAULT_HEARTBEAT_INTERVAL_SEC",
    "DEFAULT_HEARTBEAT_TIMEOUT_SEC",
    "MAX_FRAME_BYTES",
    "MAX_HEADER_BYTES",
    "WIRE_CONTENT_TYPE",
    "WireFramer",
    "WireProtocolError",
    "WireRouter",
    "apply_uds_permissions",
    "build_error_response",
    "build_initialize_request",
    "build_initialized_notification",
    "build_win32_owner_only_dacl",
    "encode_wire_frame",
    "install_stdio_fd_isolation",
    "make_cancel_notification",
    "make_ping_result",
    "make_stream_chunk_notification",
    "named_pipe_name",
    "parse_wire_frames",
    "perform_client_handshake",
    "prepare_http_loopback_bootstrap",
    "spiffe_svid_uri",
    "uds_socket_path",
    "validate_initialize_result",
]
