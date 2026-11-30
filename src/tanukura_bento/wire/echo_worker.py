"""Reference `tanukura-wire/v1` echo worker (`python -m tanukura_bento.wire.echo_worker`)."""

from __future__ import annotations

import os
import sys
import threading
from typing import Any

from tanukura_bento.wire.framer import WireFramer, WireProtocolError, encode_wire_frame
from tanukura_bento.wire.rpc import (
    build_error_response,
    make_ping_result,
    make_stream_chunk_notification,
)
from tanukura_bento.wire.transports import install_stdio_fd_isolation
from tanukura_spec.errors import BentoErrorCode
from tanukura_spec.schemas import compute_contract_digests
from tanukura_spec.wire import WIRE_VERSION, InitializeResult


def run_echo_worker() -> int:
    protocol_out, restore_fd = install_stdio_fd_isolation()
    write_lock = threading.Lock()
    state_lock = threading.Lock()
    cancel_events: dict[str, threading.Event] = {}
    framer = WireFramer()
    stdin_bin = sys.stdin.buffer

    def _send(obj: dict[str, Any]) -> None:
        frame = encode_wire_frame(obj)
        with write_lock:
            protocol_out.write(frame)
            protocol_out.flush()

    def _handle_sleep(req_id: Any, params: dict[str, Any]) -> None:
        key = str(req_id)
        ev = threading.Event()
        with state_lock:
            cancel_events[key] = ev
        try:
            seconds = max(0.0, float(params.get("seconds", 1.0)))
            cancelled = ev.wait(timeout=seconds)
            if cancelled:
                _send(
                    build_error_response(
                        req_id,
                        BentoErrorCode.BENTO_ERR_DEADLINE_EXCEEDED,
                        "Request cancelled via bento.rpc.cancel",
                    )
                )
            else:
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"ok": True, "slept": seconds}})
        finally:
            with state_lock:
                cancel_events.pop(key, None)

    try:
        while True:
            fd = stdin_bin.fileno()
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            try:
                messages = framer.feed(chunk)
            except WireProtocolError as exc:
                _send(build_error_response(None, exc.code, exc.message))
                return 1

            for msg in messages:
                method = msg.get("method")
                req_id = msg.get("id")
                params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

                if method == "bento.worker.initialize":
                    digests = compute_contract_digests()
                    init_res = InitializeResult(
                        selected_wire_version=WIRE_VERSION,
                        cartridge_id="echo-worker",
                        version="0.1.0",
                        cartridge_digest="sha256:echo-worker-v1",
                        provided_capabilities=["tanukura.vault.v1"],
                        schema_sha256s={"tanukura.vault.v1": digests.get("vault_port", "")},
                        pid=os.getpid(),
                    )
                    _send({"jsonrpc": "2.0", "id": req_id, "result": init_res.model_dump(mode="json")})
                elif method == "bento.worker.initialized":
                    continue
                elif method == "bento.worker.ping":
                    with state_lock:
                        inflight = len(cancel_events)
                    status = "BUSY" if inflight > 0 else "HEALTHY"
                    _send(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": make_ping_result(status=status, memory_rss_mb=0.0, inflight=inflight),
                        }
                    )
                elif method == "bento.rpc.cancel":
                    target_id = str(params.get("request_id", ""))
                    with state_lock:
                        ev = cancel_events.get(target_id)
                    if ev is not None:
                        ev.set()
                elif method == "echo.stream":
                    chunks = max(1, min(100, int(params.get("chunks", 2))))
                    text = str(params.get("text", "tanukura"))
                    for seq in range(chunks):
                        _send(
                            make_stream_chunk_notification(
                                req_id if req_id is not None else "stream",
                                seq,
                                delta=text,
                                done=(seq == chunks - 1),
                            )
                        )
                    _send(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"ok": True, "chunks": chunks, "text": text},
                        }
                    )
                elif method == "echo.sleep":
                    threading.Thread(
                        target=_handle_sleep,
                        args=(req_id, params),
                        daemon=True,
                    ).start()
                elif req_id is not None:
                    _send(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"echo": method, "params": params},
                        }
                    )
    finally:
        restore_fd()
    return 0


if __name__ == "__main__":
    raise SystemExit(run_echo_worker())
