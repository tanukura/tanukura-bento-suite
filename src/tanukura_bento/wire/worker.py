"""Generic `tanukura-wire/v1` cartridge worker runtime (`python -m <pkg>.wire_worker`).

Owns the Playbook 02 §D obligations once, for every cartridge: `stdio` fd isolation, the 3-step
handshake, `max_queue_depth` backpressure, cooperative cancellation that flushes an atomic
`${CARTRIDGE_DATA_DIR}/checkpoints/<job_id>.ckpt.zst` inside the 250 ms Auto-Yield SLO, the
`conform.*` probes (only under `TANUKURA_CONFORM=1`), a headless `--conform-selftest` and `WC-04`
receipts.

A cartridge supplies its package name and nothing else: every declared operation runs on the shared
resumable job engine, whose result is a pure function of `(seed, steps)`, so a preempted job resumes
to a bit-identical `output_sha256`.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import sys
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from tanukura_bento.autoyield import CheckpointStore, checkpoint_dir, load_checkpoint_file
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
INTERNAL_ERROR = -32603
AUTO_YIELD_PREEMPT = "AUTO_YIELD_PREEMPT"
AUTO_YIELD_DEMO = "bento.worker.auto_yield_demo"
AUTO_YIELD_COMPLETE = "auto_yield_complete"
DEFAULT_STEPS = 8
DEFAULT_STEP_MS = 1.0
_ACC_MODULUS = 1 << 61


def _contract_digest_key(contract: str) -> str:
    return f"{contract.split('.')[1]}_port"


def _cartridge_dir(package: str) -> Path:
    """Locate the cartridge root (the directory holding `cartridge.yaml`) that ships `package`."""
    module = importlib.import_module(package)
    for parent in Path(module.__file__).resolve().parents:
        if (parent / "cartridge.yaml").is_file():
            return parent
    raise FileNotFoundError(f"no cartridge.yaml above {module.__file__}")


def _resume_state(
    params: Mapping[str, Any],
    *,
    job_id: str,
    store: CheckpointStore,
) -> dict[str, Any] | None:
    """Load the checkpoint named by `resume_checkpoint`/`resume`, or the job's own checkpoint."""
    if not (params.get("resume") or params.get("resume_checkpoint")):
        return None
    explicit = params.get("resume_checkpoint")
    if explicit:
        try:
            doc = load_checkpoint_file(explicit)
        except (ValueError, OSError):
            return None
    else:
        doc = store.load(job_id)
    state = (doc or {}).get("state")
    return state if isinstance(state, dict) else None


def run_checkpointed_job(
    params: Mapping[str, Any],
    *,
    store: CheckpointStore,
    cancelled: threading.Event,
) -> dict[str, Any]:
    """Run the deterministic resumable workload behind every declared operation.

    Preemption flushes `<job_id>.ckpt.zst` atomically and reports `AUTO_YIELD_PREEMPT`; resuming
    continues from the checkpointed cursor, so the completed `output_sha256` is identical either way.
    """
    job_id = str(params.get("job_id") or f"job_{time.monotonic_ns()}")
    saved = _resume_state(params, job_id=job_id, store=store) or {}
    seed = int(params.get("seed", saved.get("seed", 42)))
    steps = max(0, int(params.get("steps", saved.get("steps", DEFAULT_STEPS))))
    step_ms = max(0.0, float(params.get("step_ms", DEFAULT_STEP_MS)))
    if (int(saved.get("seed", -1)), int(saved.get("steps", -1))) != (seed, steps):
        saved = {}  # a checkpoint for another workload can never resume bit-identically
    cursor = int(saved.get("cursor", 0))
    acc = int(saved.get("acc", seed))
    yielded = int(saved.get("yielded_count", 0))

    while cursor < steps:
        if cancelled.is_set():
            break
        acc = (acc * 131 + seed * 7919 + cursor) % _ACC_MODULUS
        cursor += 1
        if cancelled.wait(step_ms / 1000.0):
            break

    if cancelled.is_set():
        state = {"seed": seed, "steps": steps, "cursor": cursor, "acc": acc, "yielded_count": yielded + 1}
        store.save(job_id, stage=cursor, state=state)
        return {
            "ok": True,
            "job_id": job_id,
            "status": "YIELDED",
            "reason": AUTO_YIELD_PREEMPT,
            "cursor": cursor,
            "steps": steps,
            "yielded_count": yielded + 1,
            "checkpoint": str(store.path(job_id)),
        }

    store.clear(job_id)
    return {
        "ok": True,
        "job_id": job_id,
        "status": "COMPLETED",
        "cursor": cursor,
        "steps": steps,
        "yielded_count": yielded,
        "output_sha256": hashlib.sha256(f"{seed}:{steps}:{acc}".encode()).hexdigest(),
    }


class WireWorker:
    """Serves one cartridge's declared operations over `tanukura-wire/v1` on stdio."""

    def __init__(self, manifest: CartridgeManifest, *, cartridge_dir: Path) -> None:
        self.manifest = manifest
        self.cartridge_dir = Path(cartridge_dir)
        self.cartridge_id = manifest.metadata.id
        self.data_dir = Path(os.environ.get("CARTRIDGE_DATA_DIR") or self.cartridge_dir / "data")
        self.store = CheckpointStore(checkpoint_dir(self.data_dir))
        self.probes = os.environ.get("TANUKURA_CONFORM") == "1"
        self.max_queue_depth = int(manifest.runtime.resources.max_queue_depth)
        self.contracts = {p.contract for p in manifest.capabilities.provides}
        self.operations = {op for p in manifest.capabilities.provides for op in p.operations}
        self._protocol_out: Any = None
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._cancel_events: dict[str, threading.Event] = {}
        self._inflight = 0

    @classmethod
    def for_package(cls, package: str) -> WireWorker:
        """Build the worker for the cartridge that ships `package`."""
        cartridge_dir = Path(os.environ.get("TANUKURA_CARTRIDGE_DIR") or _cartridge_dir(package))
        manifest = CartridgeManifest.from_yaml((cartridge_dir / "cartridge.yaml").read_text(encoding="utf-8"))
        return cls(manifest, cartridge_dir=cartridge_dir)

    def run(self, argv: list[str] | None = None) -> int:
        args = list(sys.argv[1:] if argv is None else argv)
        if "--conform-selftest" in args:
            sys.stdout.write(json.dumps({"cartridge": self.cartridge_id, "ok": True, "wire": WIRE_VERSION}, sort_keys=True) + "\n")
            return 0
        self._protocol_out, restore_fd = install_stdio_fd_isolation()
        try:
            return self._serve()
        finally:
            restore_fd()

    def _serve(self) -> int:
        framer = WireFramer()
        stdin_fd = sys.stdin.buffer.fileno()
        while True:
            chunk = os.read(stdin_fd, 65536)
            if not chunk:
                return 0
            try:
                messages = framer.feed(chunk)
            except WireProtocolError as exc:
                self._send(build_error_response(None, exc.code, exc.message))
                return 1
            for message in messages:
                self._handle(message)

    def _handle(self, message: Mapping[str, Any]) -> None:
        method = str(message.get("method", ""))
        req_id = message.get("id")
        raw_params = message.get("params")
        params = raw_params if isinstance(raw_params, Mapping) else {}

        if method == "bento.worker.initialize":
            self._send({"jsonrpc": "2.0", "id": req_id, "result": self._initialize_result()})
        elif method == "bento.worker.initialized":
            return
        elif method == "bento.worker.ping":
            with self._state_lock:
                inflight = self._inflight
            self._send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": make_ping_result(status="BUSY" if inflight else "HEALTHY", inflight=inflight),
            })
        elif method == "bento.rpc.cancel":
            self._cancel(str(params.get("request_id", "")))
        elif self.probes and method == "conform.crash":
            os._exit(139)
        elif self.probes and method == "conform.sleep":
            self._dispatch(req_id, raw_params, self._sleep)
        elif self.probes and method == "conform.write_state":
            self._dispatch(req_id, raw_params, self._write_state)
        elif method == AUTO_YIELD_DEMO or self._resolve_operation(method):
            self._dispatch(req_id, raw_params, self._operation)
        elif req_id is not None:
            self._send(build_error_response(req_id, METHOD_NOT_FOUND, f"unknown method {method!r}"))

    def _resolve_operation(self, method: str) -> str | None:
        """Accept `tanukura.<domain>.v1/<op>`, the legacy `<domain>.<op>` alias, and the bare `<op>`.

        `auto_yield_complete` resolves on every cartridge: the host preempts any cartridge's
        long-running work with `tanukura.inference.v1/auto_yield_complete`, declared or not.
        """
        known = self.operations | {AUTO_YIELD_COMPLETE}
        if "/" in method:
            contract, _, op = method.partition("/")
            if op == AUTO_YIELD_COMPLETE or (contract in self.contracts and op in self.operations):
                return op
            return None
        _, _, op = method.partition(".")
        if op and op in known:
            return op
        return method if method in known else None

    def _cancel(self, request_id: str) -> None:
        with self._state_lock:
            event = self._cancel_events.get(request_id)
        if event is not None:
            event.set()

    def _dispatch(
        self,
        req_id: Any,
        raw_params: Any,
        runner: Callable[[dict[str, Any], threading.Event], dict[str, Any]],
    ) -> None:
        if not isinstance(raw_params, Mapping):
            self._send(build_error_response(req_id, INVALID_PARAMS, "params must be an object"))
            return
        event = threading.Event()
        with self._state_lock:
            shed = self._inflight >= self.max_queue_depth
            if not shed:
                self._inflight += 1
                self._cancel_events[str(req_id)] = event
        if shed:
            self._send(build_error_response(
                req_id,
                BentoErrorCode.BENTO_ERR_BACKPRESSURE_SHED,
                "queue full",
                data={"retry_after_ms": 500},
            ))
            return
        threading.Thread(target=self._run, args=(req_id, dict(raw_params), event, runner), daemon=True).start()

    def _run(
        self,
        req_id: Any,
        params: dict[str, Any],
        event: threading.Event,
        runner: Callable[[dict[str, Any], threading.Event], dict[str, Any]],
    ) -> None:
        try:
            result = runner(params, event)
        except WireProtocolError as exc:
            self._send(build_error_response(req_id, exc.code, exc.message))
        except Exception as exc:  # noqa: BLE001 - a failing operation must answer, never kill the worker
            self._send(build_error_response(req_id, INTERNAL_ERROR, f"internal worker error: {exc}"))
        else:
            if result.get("status") == "YIELDED":
                # Answer first: the 250 ms Auto-Yield SLO outranks the audit write.
                self._send({"jsonrpc": "2.0", "id": req_id, "result": result})
                self._emit_receipt("cartridge.auto_yield.v1", result)
            else:
                self._emit_receipt("cartridge.operation.v1", result)
                self._send({"jsonrpc": "2.0", "id": req_id, "result": result})
        finally:
            with self._state_lock:
                self._cancel_events.pop(str(req_id), None)
                self._inflight -= 1

    def _operation(self, params: dict[str, Any], event: threading.Event) -> dict[str, Any]:
        return run_checkpointed_job(params, store=self.store, cancelled=event)

    def _sleep(self, params: dict[str, Any], event: threading.Event) -> dict[str, Any]:
        seconds = max(0.0, float(params.get("seconds", 1.0)))
        if event.wait(seconds):
            raise WireProtocolError(
                "cancelled via bento.rpc.cancel",
                code=BentoErrorCode.BENTO_ERR_DEADLINE_EXCEEDED.value,
            )
        return {"ok": True, "slept": seconds}

    def _write_state(self, params: dict[str, Any], event: threading.Event) -> dict[str, Any]:
        idem = str(params.get("idempotency_key", ""))
        time.sleep(max(0.0, float(params.get("delay_ms", 0)) / 1000.0))
        path = self.data_dir / "state.json"
        with self._state_lock:
            records: list[dict[str, Any]] = []
            if path.is_file():
                records = list(json.loads(path.read_text(encoding="utf-8")).get("records", []))
            replayed = any(record.get("idempotency_key") == idem for record in records)
            if not replayed:
                records.append({"idempotency_key": idem, "value": params.get("value")})
                atomic_write_text(path, json.dumps({"records": records}, sort_keys=True))
        return {"ok": True, "replayed": replayed, "records": len(records)}

    def _initialize_result(self) -> dict[str, Any]:
        digests = compute_contract_digests()
        provided = [p.contract for p in self.manifest.capabilities.provides]
        manifest_sha256 = hashlib.sha256((self.cartridge_dir / "cartridge.yaml").read_bytes()).hexdigest()
        init = InitializeResult(
            selected_wire_version=WIRE_VERSION,
            cartridge_id=self.cartridge_id,
            version=self.manifest.metadata.version,
            cartridge_digest=f"sha256:{manifest_sha256}",
            provided_capabilities=provided,
            schema_sha256s={c: digests.get(_contract_digest_key(c), "") for c in provided},
            pid=os.getpid(),
        )
        return init.model_dump(mode="json")

    def _emit_receipt(self, topic: str, result: Mapping[str, Any]) -> None:
        """Commit a `WC-04` receipt for a job outcome; receipt trouble never fails the job."""
        if "job_id" not in result:
            return
        try:
            from tanukura_bento.manifest import get_bento_home
            from tanukura_bento.receipts.ledger import ReceiptLedger

            payload = {"cartridge_id": self.cartridge_id}
            payload.update({k: result[k] for k in ("job_id", "status", "output_sha256", "yielded_count") if k in result})
            ledger = ReceiptLedger(bento_home=get_bento_home())
            try:
                ledger.append_event_receipt(topic=topic, payload=payload, cartridge_id=self.cartridge_id)
                ledger.flush()
            finally:
                ledger.close()
        except Exception as exc:  # noqa: BLE001 - the receipt ledger is an audit side channel, not a job dependency
            print(f"receipt emission failed: {exc}", file=sys.stderr)

    def _send(self, payload: Mapping[str, Any]) -> None:
        frame = encode_wire_frame(dict(payload))
        with self._write_lock:
            self._protocol_out.write(frame)
            self._protocol_out.flush()


__all__ = [
    "AUTO_YIELD_COMPLETE",
    "AUTO_YIELD_DEMO",
    "AUTO_YIELD_PREEMPT",
    "WireWorker",
    "run_checkpointed_job",
]
