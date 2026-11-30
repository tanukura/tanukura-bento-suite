"""Reference conformant worker (`python -m tanukura_bento.conform.reference_worker`).

Implements the `tanukura-wire/v1` obligations that `bento conform` verifies: `stdio` fd isolation, 3-step handshake,
heartbeat, cooperative cancellation, `max_queue_depth` backpressure, atomic idempotent state in
`${CARTRIDGE_DATA_DIR}`, and a headless `--conform-selftest`. The `conform.*` probe methods are only active when
`TANUKURA_CONFORM=1`, so they can never be reached in production.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

from tanukura_bento.storage.atomic import atomic_write_text
from tanukura_bento.wire.framer import WireFramer, WireProtocolError, encode_wire_frame
from tanukura_bento.wire.rpc import build_error_response, make_ping_result
from tanukura_bento.wire.transports import install_stdio_fd_isolation
from tanukura_spec.errors import BentoErrorCode
from tanukura_spec.manifest import CartridgeManifest
from tanukura_spec.schemas import compute_contract_digests
from tanukura_spec.wire import WIRE_VERSION, InitializeResult

METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602


def _load_manifest() -> CartridgeManifest:
    cdir = Path(os.environ.get("TANUKURA_CARTRIDGE_DIR") or Path.cwd())
    return CartridgeManifest.from_yaml((cdir / "cartridge.yaml").read_text(encoding="utf-8"))


def _contract_digest_key(contract: str) -> str:
    return f"{contract.split('.')[1]}_port"


def run_reference_worker(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    manifest = _load_manifest()
    cid = manifest.metadata.id
    if "--conform-selftest" in args:
        sys.stdout.write(json.dumps({"cartridge": cid, "ok": True, "wire": WIRE_VERSION}, sort_keys=True) + "\n")
        return 0

    probes = os.environ.get("TANUKURA_CONFORM") == "1"
    max_queue = manifest.runtime.resources.max_queue_depth
    data_dir = Path(os.environ.get("CARTRIDGE_DATA_DIR") or (Path.cwd() / "data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    declared = {f"{p.contract}/{op}" for p in manifest.capabilities.provides for op in p.operations}

    protocol_out, restore_fd = install_stdio_fd_isolation()
    if os.environ.get("TANUKURA_CONFORM_NOISE") == "1":
        # After isolation fd 1 is stderr, so both stray writes below must never reach the protocol channel.
        print("noisy library banner on sys.stdout")
        os.write(1, b"noisy C-extension write on fd 1\n")

    write_lock = threading.Lock()
    state_lock = threading.Lock()
    cancel_events: dict[str, threading.Event] = {}
    inflight = {"n": 0}
    state_path = data_dir / "state.json"

    def send(obj: dict[str, Any]) -> None:
        frame = encode_wire_frame(obj)
        with write_lock:
            protocol_out.write(frame)
            protocol_out.flush()

    def handle_sleep(req_id: Any, params: dict[str, Any]) -> None:
        ev = threading.Event()
        with state_lock:
            cancel_events[str(req_id)] = ev
        try:
            seconds = max(0.0, float(params.get("seconds", 1.0)))
            if ev.wait(timeout=seconds):
                send(build_error_response(req_id, BentoErrorCode.BENTO_ERR_DEADLINE_EXCEEDED, "cancelled via bento.rpc.cancel"))
            else:
                send({"jsonrpc": "2.0", "id": req_id, "result": {"ok": True, "slept": seconds}})
        finally:
            with state_lock:
                cancel_events.pop(str(req_id), None)
                inflight["n"] -= 1

    def handle_write_state(req_id: Any, params: dict[str, Any]) -> None:
        idem = str(params.get("idempotency_key", ""))
        time.sleep(max(0.0, float(params.get("delay_ms", 0)) / 1000.0))
        with state_lock:
            records: list[dict[str, Any]] = []
            if state_path.is_file():
                records = list(json.loads(state_path.read_text(encoding="utf-8")).get("records", []))
            existing = next((r for r in records if r.get("idempotency_key") == idem), None)
            if existing is None:
                existing = {"idempotency_key": idem, "value": params.get("value")}
                records.append(existing)
                atomic_write_text(state_path, json.dumps({"records": records}, sort_keys=True))
                replayed = False
            else:
                replayed = True
        send({"jsonrpc": "2.0", "id": req_id, "result": {"ok": True, "replayed": replayed, "records": len(records)}})

    stdin_bin = sys.stdin.buffer
    framer = WireFramer()
    try:
        while True:
            chunk = os.read(stdin_bin.fileno(), 65536)
            if not chunk:
                break
            try:
                messages = framer.feed(chunk)
            except WireProtocolError as exc:
                send(build_error_response(None, exc.code, exc.message))
                return 1
            for msg in messages:
                method = str(msg.get("method", ""))
                req_id = msg.get("id")
                raw_params = msg.get("params")
                params = raw_params if isinstance(raw_params, dict) else {}

                if method == "bento.worker.initialize":
                    digests = compute_contract_digests()
                    provided = [p.contract for p in manifest.capabilities.provides]
                    init = InitializeResult(
                        selected_wire_version=WIRE_VERSION, cartridge_id=cid, version=manifest.metadata.version,
                        cartridge_digest=f"sha256:{cid}", provided_capabilities=provided,
                        schema_sha256s={c: digests.get(_contract_digest_key(c), "") for c in provided}, pid=os.getpid(),
                    )
                    send({"jsonrpc": "2.0", "id": req_id, "result": init.model_dump(mode="json")})
                elif method == "bento.worker.initialized":
                    continue
                elif method == "bento.worker.ping":
                    with state_lock:
                        n = inflight["n"]
                    send({"jsonrpc": "2.0", "id": req_id, "result": make_ping_result(
                        status="BUSY" if n else "HEALTHY", memory_rss_mb=0.0, inflight=n)})
                elif method == "bento.rpc.cancel":
                    with state_lock:
                        ev = cancel_events.get(str(params.get("request_id", "")))
                    if ev is not None:
                        ev.set()
                elif probes and method == "conform.sleep":
                    with state_lock:
                        if inflight["n"] >= max_queue:
                            full = True
                        else:
                            inflight["n"] += 1
                            full = False
                    if full:
                        send(build_error_response(req_id, BentoErrorCode.BENTO_ERR_BACKPRESSURE_SHED, "queue full",
                                                  data={"retry_after_ms": 500}))
                    else:
                        threading.Thread(target=handle_sleep, args=(req_id, params), daemon=True).start()
                elif probes and method == "conform.crash":
                    os._exit(139)
                elif probes and method == "conform.write_state":
                    threading.Thread(target=handle_write_state, args=(req_id, params), daemon=True).start()
                elif method in declared:
                    if not isinstance(raw_params, dict):
                        send(build_error_response(req_id, INVALID_PARAMS, "params must be an object"))
                    else:
                        send({"jsonrpc": "2.0", "id": req_id, "result": {"ok": True, "operation": method}})
                elif req_id is not None:
                    send(build_error_response(req_id, METHOD_NOT_FOUND, f"unknown method {method!r}"))
    finally:
        restore_fd()
    return 0


if __name__ == "__main__":
    raise SystemExit(run_reference_worker())
