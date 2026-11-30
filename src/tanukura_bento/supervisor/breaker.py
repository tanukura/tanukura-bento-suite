"""4-state circuit breaker, backpressure (`-32008`), poison-pill (`-32091`), & `BentodSupervisor`."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from tanukura_bento.manifest import get_bento_home, utc_now_iso
from tanukura_bento.policy.cel_engine import _infer_is_write, _norm_method_fields
from tanukura_bento.policy.port import PolicyEngine, verify_cartridge_trust
from tanukura_bento.storage.sqlite_kit import (
    BENTO_ERR_STORAGE_EXHAUSTED,
    check_disk_watermarks,
    init_hub_db,
    open_strict_sqlite,
)
from tanukura_bento.supervisor.lock import BentodLock
from tanukura_bento.wire.framer import WireProtocolError
from tanukura_bento.wire.handshake import validate_initialize_result
from tanukura_bento.wire.rpc import WireRouter, build_error_response
from tanukura_spec.errors import BentoErrorCode


class CircuitState(StrEnum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    FALLBACK_ACTIVE = "FALLBACK_ACTIVE"
    HALF_OPEN = "HALF_OPEN"


def hash_payload_sha256(payload: Any) -> str:
    """Compute canonical SHA-256 fingerprint for poison-pill isolation."""
    if isinstance(payload, (bytes, bytearray)):
        raw = bytes(payload)
    elif isinstance(payload, str):
        raw = payload.encode("utf-8")
    else:
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _candidate_payload_hashes(payload: Any) -> list[str]:
    if isinstance(payload, str) and len(payload) == 64:
        return [payload]
    primary = hash_payload_sha256(payload)
    if isinstance(payload, (bytes, bytearray, str)):
        return [primary]
    compact = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return [primary] if compact == primary else [primary, compact]


class CartridgeCircuitBreaker:
    """4-state circuit breaker (`CLOSED -> OPEN -> FALLBACK_ACTIVE -> HALF_OPEN -> CLOSED`)."""

    def __init__(
        self,
        *,
        max_errors_per_minute: int = 10,
        max_cost_usd_per_hour: float = 5.0,
        cooldown_seconds: float = 60.0,
        max_cooldown_seconds: float = 600.0,
        has_fallback: bool = False,
        on_trip: Callable[[], None] | None = None,
    ) -> None:
        self.max_errors_per_minute = max(1, int(max_errors_per_minute))
        self.max_cost_usd_per_hour = float(max_cost_usd_per_hour)
        self.base_cooldown_seconds = float(cooldown_seconds)
        self.max_cooldown_seconds = float(max_cooldown_seconds)
        self.has_fallback = bool(has_fallback)
        self._on_trip = on_trip

        self.state = CircuitState.CLOSED
        self._current_cooldown = self.base_cooldown_seconds
        self._opened_at: float | None = None
        self._half_open_successes = 0
        self._missed_heartbeats = 0
        self._error_timestamps: deque[float] = deque()
        self._crash_timestamps: deque[float] = deque()
        self._cost_events: deque[tuple[float, float]] = deque()
        self._lock = threading.Lock()

    def _trip_locked(self, now: float) -> None:
        self.state = CircuitState.FALLBACK_ACTIVE if self.has_fallback else CircuitState.OPEN
        self._opened_at = now
        self._half_open_successes = 0
        if self._on_trip is not None:
            try:
                self._on_trip()
            except Exception:
                pass

    def record_error(self, *, cost_usd: float = 0.0, now: float | None = None) -> CircuitState:
        t = time.monotonic() if now is None else float(now)
        with self._lock:
            if self.state == CircuitState.HALF_OPEN:
                self._current_cooldown = min(self.max_cooldown_seconds, self._current_cooldown * 2.0)
                self._trip_locked(t)
                return self.state

            self._error_timestamps.append(t)
            while self._error_timestamps and t - self._error_timestamps[0] > 60.0:
                self._error_timestamps.popleft()

            if cost_usd > 0:
                self._cost_events.append((t, float(cost_usd)))
            while self._cost_events and t - self._cost_events[0][0] > 3600.0:
                self._cost_events.popleft()
            cost_hr = sum(c for _, c in self._cost_events)

            if len(self._error_timestamps) >= self.max_errors_per_minute or cost_hr >= self.max_cost_usd_per_hour:
                self._trip_locked(t)
            return self.state

    def record_crash(self, *, now: float | None = None) -> CircuitState:
        t = time.monotonic() if now is None else float(now)
        with self._lock:
            self._crash_timestamps.append(t)
            while self._crash_timestamps and t - self._crash_timestamps[0] > 120.0:
                self._crash_timestamps.popleft()
            if len(self._crash_timestamps) >= 5:
                self._trip_locked(t)
            return self.state

    def record_missed_heartbeat(self, *, now: float | None = None) -> CircuitState:
        t = time.monotonic() if now is None else float(now)
        with self._lock:
            self._missed_heartbeats += 1
            if self._missed_heartbeats >= 3:
                self._trip_locked(t)
            return self.state

    def record_success(self) -> CircuitState:
        with self._lock:
            self._missed_heartbeats = 0
            if self.state == CircuitState.HALF_OPEN:
                self._half_open_successes += 1
                if self._half_open_successes >= 3:
                    self.state = CircuitState.CLOSED
                    self._current_cooldown = self.base_cooldown_seconds
                    self._opened_at = None
                    self._half_open_successes = 0
            elif self.state in (CircuitState.OPEN, CircuitState.FALLBACK_ACTIVE):
                self.state = CircuitState.CLOSED
                self._current_cooldown = self.base_cooldown_seconds
                self._opened_at = None
            return self.state

    def allow_request(self, *, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else float(now)
        with self._lock:
            if self.state == CircuitState.CLOSED:
                return True
            if self.state == CircuitState.HALF_OPEN:
                return True
            if self._opened_at is not None and (t - self._opened_at) >= self._current_cooldown:
                self.state = CircuitState.HALF_OPEN
                self._half_open_successes = 0
                return True
            return False


class PoisonPillTracker:
    """24-hour poison-pill quarantine keyed by `(cartridge_id, input_sha256)`."""

    def __init__(
        self,
        *,
        bento_home: str | Path | None = None,
        poison_threshold: int = 2,
        quarantine_hours: int = 24,
    ) -> None:
        self.bento_home = Path(bento_home).resolve() if bento_home is not None else get_bento_home()
        self.poison_threshold = max(1, int(poison_threshold))
        self.quarantine_hours = max(1, int(quarantine_hours))
        self._lock = threading.Lock()
        self._counts: dict[tuple[str, str], int] = {}
        self._quarantined_until: dict[tuple[str, str], datetime] = {}

    def _fingerprint(self, cartridge_id: str, input_sha256: str) -> str:
        return f"{cartridge_id}:{input_sha256}"

    def record_crash(self, *, cartridge_id: str, input_sha256: str) -> int:
        key = (cartridge_id, input_sha256)
        now_dt = datetime.now(UTC)
        with self._lock:
            count = self._counts.get(key, 0) + 1
            self._counts[key] = count
            until_str = ""
            if count >= self.poison_threshold:
                until_dt = now_dt + timedelta(hours=self.quarantine_hours)
                self._quarantined_until[key] = until_dt
                until_str = until_dt.isoformat()

        hub_db = init_hub_db(self.bento_home)
        with contextlib.closing(open_strict_sqlite(hub_db, synchronous="FULL")) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO poison_pills (
                        fingerprint, cartridge_id, input_sha256, crash_count, quarantined_until, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        self._fingerprint(cartridge_id, input_sha256),
                        cartridge_id,
                        input_sha256,
                        count,
                        until_str,
                        now_dt.isoformat(),
                    ),
                )
        return count

    def is_quarantined(self, *, cartridge_id: str, input_sha256: str) -> bool:
        key = (cartridge_id, input_sha256)
        now_dt = datetime.now(UTC)
        with self._lock:
            until_dt = self._quarantined_until.get(key)
            if until_dt is not None:
                if now_dt < until_dt:
                    return True
                self._quarantined_until.pop(key, None)
                return False

        hub_db = self.bento_home / "control" / "hub.db"
        if not hub_db.is_file():
            return False
        with contextlib.closing(open_strict_sqlite(hub_db, synchronous="FULL")) as conn:
            row = conn.execute(
                "SELECT crash_count, quarantined_until FROM poison_pills WHERE fingerprint = ?",
                (self._fingerprint(cartridge_id, input_sha256),),
            ).fetchone()
            if row is None or not row["quarantined_until"]:
                return False
            try:
                db_until = datetime.fromisoformat(str(row["quarantined_until"]))
            except ValueError:
                return False
            if now_dt < db_until:
                with self._lock:
                    self._quarantined_until[key] = db_until
                    self._counts[key] = int(row["crash_count"])
                return True
            return False


class CartridgeSupervisor:
    """Per-cartridge admission control (`-32008`), poison-pill (`-32091`), & circuit breaker (`-32030`)."""

    def __init__(
        self,
        *,
        bento_home: str | Path | None = None,
        max_queue_depth: int = 16,
        poison_threshold: int = 2,
        on_breaker_trip: Callable[[], None] | None = None,
    ) -> None:
        self.bento_home = Path(bento_home).resolve() if bento_home is not None else get_bento_home()
        self.max_queue_depth = max(1, int(max_queue_depth))
        self.poison_threshold = max(1, int(poison_threshold))
        self._on_breaker_trip = on_breaker_trip
        self.poison_tracker = PoisonPillTracker(
            bento_home=self.bento_home,
            poison_threshold=self.poison_threshold,
        )
        self._breakers: dict[str, CartridgeCircuitBreaker] = {}
        self._queue_depths: dict[str, int] = {}
        self._lock = threading.Lock()

    def get_breaker(self, cartridge_id: str) -> CartridgeCircuitBreaker:
        with self._lock:
            brk = self._breakers.get(cartridge_id)
            if brk is None:
                brk = CartridgeCircuitBreaker(on_trip=self._on_breaker_trip)
                self._breakers[cartridge_id] = brk
            return brk

    def check_admit(
        self,
        cartridge_id: str,
        *,
        active_depth: int | None = None,
    ) -> dict[str, Any]:
        depth = active_depth if active_depth is not None else self._queue_depths.get(cartridge_id, 0)
        if depth >= self.max_queue_depth:
            return build_error_response(
                None,
                BentoErrorCode.BENTO_ERR_BACKPRESSURE_SHED,
                f"Backpressure shed for {cartridge_id}: queue depth {depth} >= {self.max_queue_depth}",
                data={"retry_after_ms": 500},
            )
        brk = self.get_breaker(cartridge_id)
        if not brk.allow_request():
            return build_error_response(
                None,
                BentoErrorCode.BENTO_ERR_CIRCUIT_OPEN,
                f"Circuit breaker OPEN for {cartridge_id}",
            )
        return {"allowed": True, "cartridge_id": cartridge_id, "active_depth": depth}

    def record_worker_crash(self, cartridge_id: str, payload: Any) -> int:
        input_hash = payload if isinstance(payload, str) and len(payload) == 64 else hash_payload_sha256(payload)
        self.get_breaker(cartridge_id).record_crash()
        return self.poison_tracker.record_crash(cartridge_id=cartridge_id, input_sha256=input_hash)

    def check_payload(self, cartridge_id: str, payload: Any) -> dict[str, Any]:
        candidates = _candidate_payload_hashes(payload)
        for input_hash in candidates:
            if self.poison_tracker.is_quarantined(cartridge_id=cartridge_id, input_sha256=input_hash):
                return build_error_response(
                    None,
                    BentoErrorCode.BENTO_ERR_POISON_INPUT,
                    f"Input payload {input_hash[:12]} quarantined for {cartridge_id}",
                    data={"input_sha256": input_hash},
                )
        return {"allowed": True, "input_sha256": candidates[0]}


WorkerSupervisor = CartridgeSupervisor


def _signature_kid(sig: Mapping[str, Any]) -> str:
    """Extract the signing `kid` from the JSON envelope, falling back to the JWS header."""
    kid = str(sig.get("kid") or "")
    if kid:
        return kid
    parts = str(sig.get("jws", "")).split(".")
    if len(parts) == 3:
        with contextlib.suppress(ValueError):
            header = json.loads(base64.urlsafe_b64decode(parts[0] + "=="))
            if header.get("kid"):
                return str(header["kid"])
    return "flagship-signer-kid"


def _revoked_kids(bento_home: Path) -> set[str]:
    """Union of revoked `kid`s across every CRL location the hub honours (`WC-05`)."""
    kids: set[str] = set()
    for rel in ("crl.jws", "receipts/crl.jws", "policy/crl.jws"):
        path = bento_home / rel
        if not path.is_file():
            continue
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
        if not raw:
            continue
        payload: Any = None
        if raw.startswith("{"):
            with contextlib.suppress(json.JSONDecodeError):
                payload = json.loads(raw)
        else:
            parts = raw.split(".")
            if len(parts) == 3:
                with contextlib.suppress(ValueError):
                    payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=="))
        if not isinstance(payload, Mapping):
            continue
        for entry in list(payload.get("revoked_kids") or []) + list(payload.get("revocations") or []):
            if isinstance(entry, Mapping):
                if entry.get("kid"):
                    kids.add(str(entry["kid"]))
            else:
                kids.add(str(entry))
    return kids


class BentodSupervisor:
    """Single-ingress `bentod` host supervisor coordinating lock, queue, poison-pills, and wire IPC."""

    def __init__(
        self,
        *,
        bento_home: str | Path | None = None,
        host: str = "127.0.0.1",
        port: int = 8760,
        max_queue_depth: int = 16,
        poison_threshold: int = 2,
        policy_engine: PolicyEngine | None = None,
        ledger: Any | None = None,
        receipt_ledger: Any | None = None,
    ) -> None:
        self.bento_home = Path(bento_home).resolve() if bento_home is not None else get_bento_home()
        self.lock = BentodLock(self.bento_home, host=host, port=port)
        self._policy_engine: PolicyEngine | None = policy_engine
        self._ledger = receipt_ledger if receipt_ledger is not None else ledger
        self.cartridge_supervisor = CartridgeSupervisor(
            bento_home=self.bento_home,
            max_queue_depth=max_queue_depth,
            poison_threshold=poison_threshold,
            on_breaker_trip=self._on_breaker_trip,
        )
        self.router = WireRouter(bento_home=self.bento_home)
        self._register_receipt_port_handlers()
        self._queue_lock = threading.Lock()
        self._queue_depths: dict[str, int] = {}
        self._idempotency_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._cartridges: dict[str, dict[str, Any]] = {}

    def _on_breaker_trip(self) -> None:
        if self._policy_engine is not None:
            self._policy_engine.invalidate_cache()

    @property
    def receipt_ledger(self) -> Any:
        if self._ledger is None:
            from tanukura_bento.receipts.ledger import ReceiptLedger

            self._ledger = ReceiptLedger(bento_home=self.bento_home)
        return self._ledger

    @property
    def policy_engine(self) -> PolicyEngine:
        if self._policy_engine is None:
            self._policy_engine = PolicyEngine(bento_home=self.bento_home, ledger=self.receipt_ledger)
        return self._policy_engine

    def _register_receipt_port_handlers(self) -> None:
        def _handle_append(req: Any) -> dict[str, Any]:
            from tanukura_spec.capabilities import ReceiptAppendRequest, ReceiptAppendResponse

            params = req.params if isinstance(req.params, Mapping) else {}
            parsed = ReceiptAppendRequest.model_validate(params)
            rcpt = self.receipt_ledger.append_receipt(
                actor=parsed.actor,
                inputs=parsed.inputs,
                artifacts=parsed.artifacts,
                governance=parsed.governance,
                telemetry=parsed.telemetry,
                worker_claim_jws=parsed.worker_claim_jws,
                workflow_run_id=req.bento.workflow_run_id,
                idempotency_key=req.bento.idempotency_key,
                taint_level=req.bento.taint_level.value,
            )
            self.receipt_ledger.flush()
            return ReceiptAppendResponse(
                receipt_id=rcpt.receipt_id,
                seq=rcpt.seq,
                prev_receipt_sha256=rcpt.prev_receipt_sha256,
                batch_merkle_root=rcpt.batch_merkle_root,
                merkle_inclusion_proof=rcpt.merkle_inclusion_proof,
                host_jws=rcpt.signatures.host_attestation.jws,
            ).model_dump()

        def _handle_verify(req: Any) -> dict[str, Any]:
            from tanukura_bento.receipts.verify import verify_ledger
            from tanukura_spec.capabilities import ReceiptVerifyChainRequest, ReceiptVerifyChainResponse

            params = req.params if isinstance(req.params, Mapping) else {}
            parsed = ReceiptVerifyChainRequest.model_validate(params)
            res = verify_ledger(
                parsed.ledger_path,
                trust_root_path=parsed.trust_root_path,
                from_seq=parsed.from_seq,
            )
            return ReceiptVerifyChainResponse(
                valid=bool(res["valid"]),
                verified_count=int(res["verified_count"]),
                first_seq=int(res["first_seq"]),
                last_seq=int(res["last_seq"]),
                errors=list(res["errors"]),
            ).model_dump()

        def _handle_export(req: Any) -> dict[str, Any]:
            from tanukura_spec.capabilities import ReceiptExportEvidenceRequest, ReceiptExportEvidenceResponse

            params = req.params if isinstance(req.params, Mapping) else {}
            parsed = ReceiptExportEvidenceRequest.model_validate(params)
            res = self.receipt_ledger.export_evidence(
                workflow_run_id=parsed.workflow_run_id,
                fmt=parsed.format,
            )
            return ReceiptExportEvidenceResponse(
                receipt_count=int(res["receipt_count"]),
                bundle_sha256=str(res["bundle_sha256"]),
                statements=list(res["statements"]),
            ).model_dump()

        def _handle_anchor(req: Any) -> dict[str, Any]:
            from tanukura_bento.receipts.outbox import anchors_log_path
            from tanukura_spec.capabilities import ReceiptAnchorBatchRequest, ReceiptAnchorBatchResponse

            params = req.params if isinstance(req.params, Mapping) else {}
            ReceiptAnchorBatchRequest.model_validate(params)
            anchor = self.receipt_ledger.write_external_anchor()
            return ReceiptAnchorBatchResponse(
                anchored=True,
                anchor_id=anchor.batch_id,
                witness_uri=anchors_log_path(self.bento_home).as_uri(),
            ).model_dump()

        self.router.register_handler("tanukura.receipt.v1/append_receipt", _handle_append)
        self.router.register_handler("tanukura.receipt.v1/verify_chain", _handle_verify)
        self.router.register_handler("tanukura.receipt.v1/export_evidence", _handle_export)
        self.router.register_handler("tanukura.receipt.v1/anchor_batch", _handle_anchor)

    def check_worker_spawn_policy(
        self,
        cartridge_id: str,
        *,
        cartridge_dir: str | Path | None = None,
        taint_level: str = "TRUSTED_USER",
    ) -> dict[str, Any]:
        """Enforce `PEP-1` worker spawn gate and optional `cartridge.yaml`/`cartridge.sig` trust."""
        dec = self.policy_engine.evaluate(
            {
                "pep": "PEP-1",
                "cartridge_id": cartridge_id,
                "capability": "tanukura.policy.v1",
                "operation": "spawn_worker",
                "taint_level": taint_level,
                "is_write": False,
            }
        )
        if not dec.allowed:
            return build_error_response(
                None,
                dec.error_code or BentoErrorCode.BENTO_ERR_POLICY_FAIL_CLOSED,
                dec.reason,
                data={"policy_decision": dec.model_dump()},
            )
        if cartridge_dir is not None:
            try:
                verify_cartridge_trust(cartridge_dir, bento_home=self.bento_home)
            except Exception as exc:
                return build_error_response(
                    None,
                    BentoErrorCode.BENTO_ERR_CARTRIDGE_REVOKED,
                    f"PEP-1 cartridge trust verification failed for {cartridge_id}: {exc}",
                )
        return {"allowed": True, "cartridge_id": cartridge_id}

    def verify_cartridge_signature(self, cartridge_dir: str | Path) -> dict[str, Any]:
        """Verify `PEP-1` signature and CRL revocation for a cartridge (`-32024` on either failure).

        Revocation is checked before the Merkle/SBOM digests, so a revoked signing key is reported as
        `BENTO_ERR_CARTRIDGE_REVOKED` even when the cartridge tree has been trimmed.
        """
        from tanukura_bento.cartridge.sign import SIG_NAME, verify_supply_chain

        cdir = Path(cartridge_dir).resolve()
        try:
            sig = json.loads((cdir / SIG_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PermissionError(f"BENTO_ERR_CARTRIDGE_UNTRUSTED: unreadable {SIG_NAME} in {cdir.name}: {exc}") from exc
        kid = _signature_kid(sig)
        try:
            verify_cartridge_trust(cdir, bento_home=self.bento_home)
        except Exception as exc:
            raise PermissionError(f"BENTO_ERR_CARTRIDGE_UNTRUSTED: {exc}") from exc
        if kid in _revoked_kids(Path(self.bento_home)):
            raise PermissionError(f"[-32024] BENTO_ERR_CARTRIDGE_REVOKED: signing key {kid} revoked for {cdir.name}")
        try:
            res = verify_supply_chain(cdir)
        except PermissionError as exc:
            raise PermissionError(f"BENTO_ERR_CARTRIDGE_UNTRUSTED: {exc}") from exc
        return {**res, "kid": kid}

    def register_cartridge_dir(self, cartridge_dir: str | Path) -> dict[str, Any]:
        """Admit a Cartridge into the single-ingress host: quarantine gate, then signature, then registration.

        A freshly wrapped `quarantined_draft` is never loadable — a human must review it and run
        `bento cartridge approve-manifest` first.
        """
        from tanukura_bento.cartridge.sign import MANIFEST_NAME
        from tanukura_spec.manifest import _parse_yaml_subset

        cdir = Path(cartridge_dir).resolve()
        try:
            doc = _parse_yaml_subset((cdir / MANIFEST_NAME).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise PermissionError(f"BENTO_ERR_CARTRIDGE_UNTRUSTED: unreadable {MANIFEST_NAME} in {cdir.name}: {exc}") from exc
        if not isinstance(doc, dict):
            raise PermissionError(f"BENTO_ERR_CARTRIDGE_UNTRUSTED: {MANIFEST_NAME} in {cdir.name} is not a mapping")
        cid = str((doc.get("metadata") or {}).get("id") or cdir.name)
        status = str((doc.get("lifecycle") or {}).get("status") or "")
        if status == "quarantined_draft":
            raise PermissionError(
                f"BENTO_ERR_CARTRIDGE_UNTRUSTED: {cid} is a quarantined_draft; review it and run "
                f"`bento cartridge approve-manifest {cdir}` before registering it with bentod"
            )
        res = self.verify_cartridge_signature(cdir)
        record = {"cartridge_id": cid, "cartridge_dir": str(cdir), "status": status,
                  "trust_level": res.get("trust_level"), "kid": res.get("kid")}
        with self._queue_lock:
            self._cartridges[cid] = record
        return record

    def acquire_lock(self, *, host: str | None = None, port: int | None = None) -> int:
        return self.lock.acquire(host=host, port=port)

    def release_lock(self) -> None:
        self.lock.release()

    def reserve_queue_slot(self, cartridge_id: str) -> int:
        with self._queue_lock:
            depth = self._queue_depths.get(cartridge_id, 0)
            if depth >= self.cartridge_supervisor.max_queue_depth:
                raise RuntimeError(f"Queue depth saturated for {cartridge_id}")
            self._queue_depths[cartridge_id] = depth + 1
            return depth + 1

    def release_queue_slot(self, cartridge_id: str) -> int:
        with self._queue_lock:
            depth = max(0, self._queue_depths.get(cartridge_id, 0) - 1)
            self._queue_depths[cartridge_id] = depth
            return depth

    def verify_initialize_result(
        self,
        *,
        cartridge_id: str | None,
        expected_capabilities: Sequence[str] | None = None,
        expected_schema_sha256: str | None = None,
        expected_schema_sha256s: Mapping[str, str] | None = None,
        init_result: Mapping[str, Any],
    ) -> dict[str, Any]:
        return validate_initialize_result(
            cartridge_id,
            init_result,
            expected_capabilities=expected_capabilities,
            expected_schema_sha256=expected_schema_sha256,
            expected_schema_sha256s=expected_schema_sha256s,
        )

    def record_worker_crash(
        self,
        cartridge_id: str,
        payload: Any = None,
        *,
        input_sha256: str | None = None,
    ) -> int:
        target = input_sha256 if input_sha256 is not None else payload
        return self.cartridge_supervisor.record_worker_crash(cartridge_id, target)

    def dispatch_wire_message(
        self,
        msg: Mapping[str, Any],
        *,
        cartridge_id: str | None = None,
        free_bytes_override: int | None = None,
    ) -> dict[str, Any]:
        req_id = msg.get("id") if isinstance(msg, Mapping) else None

        watermark = check_disk_watermarks(self.bento_home, free_bytes_override=free_bytes_override)
        if watermark.get("status") == "CRITICAL":
            return build_error_response(
                req_id,
                BENTO_ERR_STORAGE_EXHAUSTED,
                "Disk space below 512 MiB critical watermark",
                data={"free_bytes": watermark.get("free_bytes")},
            )

        try:
            req = self.router.validate_envelope(msg)
        except WireProtocolError as exc:
            return build_error_response(req_id, exc.code, exc.message)

        cid = cartridge_id or (req.method.split("/", 1)[0] if "/" in req.method else "default")

        # 24-hour idempotency_key deduplication
        idem_key = req.bento.idempotency_key
        now_mono = time.monotonic()
        if idem_key:
            cached = self._idempotency_cache.get(f"{cid}:{idem_key}")
            if cached is not None and (now_mono - cached[0]) <= 86400.0:
                resp_copy = dict(cached[1])
                resp_copy["id"] = req.id
                return resp_copy

        for params_hash in _candidate_payload_hashes(req.params):
            if self.cartridge_supervisor.poison_tracker.is_quarantined(cartridge_id=cid, input_sha256=params_hash):
                return build_error_response(
                    req.id,
                    BentoErrorCode.BENTO_ERR_POISON_INPUT,
                    f"Poison input quarantined for {cid}",
                    data={"input_sha256": params_hash},
                )

        with self._queue_lock:
            depth = self._queue_depths.get(cid, 0)
        admit = self.cartridge_supervisor.check_admit(cid, active_depth=depth)
        if "error" in admit:
            err = dict(admit)
            err["id"] = req.id
            return err

        # PEP-2 PolicyPort + 4-level TaintLevel enforcement
        # Never trust caller-supplied `taint_safe_readonly` or `is_write=False` from wire RPC params.
        params_map = req.params if isinstance(req.params, Mapping) else {}
        cap, op = _norm_method_fields(method=req.method, operation=None, capability=None, params=params_map)
        inferred_write = _infer_is_write(cap, op)
        effective_is_write = bool(inferred_write or (params_map.get("is_write") is True))
        raw_net_egress = params_map.get("network_egress")
        has_egress = raw_net_egress not in (None, "", False, "deny_all")
        safe_readonly_wire_methods = (
            "bento.worker.ping",
            "tanukura.vault.v1/list_models",
            "tanukura.vault.v1/health",
            "tanukura.policy.v1/status",
            "tanukura.receipt.v1/verify_chain",
        )
        safe_readonly_method = (
            req.method in safe_readonly_wire_methods
            and not effective_is_write
            and not has_egress
        )
        raw_pep = str(params_map.get("pep") or "PEP-2").strip().upper()
        pep_gate = raw_pep if raw_pep in ("PEP-1", "PEP-2", "PEP-3", "PEP-4", "PEP-5") else "PEP-2"
        policy_dec = self.policy_engine.evaluate(
            {
                "pep": pep_gate,
                "cartridge_id": cid,
                "method": req.method,
                "taint_level": req.bento.taint_level,
                "workflow_run_id": req.bento.workflow_run_id,
                "params": dict(params_map),
                "taint_safe_readonly": safe_readonly_method,
                "is_write": effective_is_write,
                "network_egress": raw_net_egress,
                "requires_human_approval": bool(
                    params_map.get("requires_human_approval") or params_map.get("require_human_approval")
                ),
                "approval_id": params_map.get("approval_id") or params_map.get("approval_request_id"),
            }
        )
        if not policy_dec.allowed:
            with contextlib.suppress(Exception):
                self.receipt_ledger.flush()
            return build_error_response(
                req.id,
                policy_dec.error_code or BentoErrorCode.BENTO_ERR_POLICY_DENIED,
                policy_dec.reason,
                data={
                    "policy_decision": policy_dec.model_dump(),
                    "approval_id": policy_dec.approval_token_id,
                    "output_taint_level": policy_dec.output_taint_level,
                },
            )

        if req.method in self.router._handlers:
            resp = self.router.dispatch(msg)
        else:
            resp = {
                "jsonrpc": "2.0",
                "id": req.id,
                "result": {
                    "accepted": True,
                    "cartridge_id": cid,
                    "method": req.method,
                    "timestamp": utc_now_iso(),
                },
            }

        if req.method not in ("tanukura.receipt.v1/append_receipt", "tanukura.receipt.v1/verify_chain"):
            with contextlib.suppress(Exception):
                in_hash = hash_payload_sha256(dict(params_map))
                out_hash = hash_payload_sha256(resp)
                self.receipt_ledger.append_receipt(
                    cartridge_id=cid,
                    capability=cap,
                    operation=req.method,
                    input_sha256=in_hash,
                    output_sha256=out_hash,
                    taint_level=req.bento.taint_level.value,
                    policy_decision=policy_dec.decision,
                    status="ERROR" if "error" in resp else "OK",
                    workflow_run_id=req.bento.workflow_run_id,
                    idempotency_key=idem_key,
                    policy_bundle_id=policy_dec.policy_bundle_id,
                    policy_bundle_sha256=policy_dec.policy_bundle_sha256,
                )
                self.receipt_ledger.flush()

        if idem_key and "error" not in resp:
            self._idempotency_cache[f"{cid}:{idem_key}"] = (now_mono, dict(resp))
        return resp


__all__ = [
    "BentodSupervisor",
    "CartridgeCircuitBreaker",
    "CartridgeSupervisor",
    "CircuitState",
    "PoisonPillTracker",
    "WorkerSupervisor",
    "hash_payload_sha256",
]
