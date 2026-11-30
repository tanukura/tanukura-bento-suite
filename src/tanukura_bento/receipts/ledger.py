"""Merkle-batched, Ed25519-signed `ReceiptLedger` with `DUR-09` HLC & `DUR-10` outbox (`WC-04`)."""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tanukura_bento.manifest import get_bento_home, utc_now_iso
from tanukura_bento.policy.cel_engine import (
    _load_cipher_crest_engine,
    canonical_sha256,
    canonicalize_jcs,
)
from tanukura_bento.receipts.keys import ensure_trust_root, load_active_host_keypair
from tanukura_bento.receipts.merkle import (
    EMPTY_MERKLE_ROOT,
    MerkleInclusionProof,
    build_merkle_tree,
    compute_receipt_core_sha256,
    compute_receipt_leaf_bytes,
)
from tanukura_bento.receipts.merkle import (
    verify_inclusion_proof as _merkle_verify_inclusion_proof,
)
from tanukura_bento.receipts.outbox import (
    anchors_log_path,
    check_external_anchor_consistency,
    ensure_outbox_schema,
    get_outbox_cursor,
    pump_outbox_items,
    write_external_anchor_record,
)
from tanukura_bento.receipts.sealer import (
    SealedSegmentResult,
    seal_segment_records,
    sweep_stale_temp_segments,
)
from tanukura_bento.storage.sqlite_kit import init_hub_db, open_strict_sqlite
from tanukura_spec.governance import BatchAnchorHeader, ExecutionReceipt, HLCStamp

MAX_PENDING_BUFFER = 10_000


def _ensure_receipts_db_at(db_path: Path) -> None:
    """Create `receipts.db` STRICT schema and append-only triggers at *db_path*."""
    (db_path.parent / "segments").mkdir(parents=True, exist_ok=True)
    with contextlib.closing(open_strict_sqlite(db_path, synchronous="EXTRA")) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS receipts (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                receipt_id TEXT NOT NULL UNIQUE,
                cartridge_id TEXT NOT NULL DEFAULT '',
                capability TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'OK',
                decision TEXT NOT NULL DEFAULT 'ALLOW',
                decision_effect TEXT NOT NULL DEFAULT 'ALLOW',
                input_sha256 TEXT NOT NULL DEFAULT '',
                output_sha256 TEXT NOT NULL DEFAULT '',
                prev_receipt_sha256 TEXT NOT NULL DEFAULT '',
                host_attestation TEXT NOT NULL DEFAULT '',
                timestamp TEXT NOT NULL DEFAULT '',
                payload TEXT NOT NULL DEFAULT '{}'
            ) STRICT
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS receipts_immutable_update
            BEFORE UPDATE ON receipts
            BEGIN
                SELECT RAISE(ABORT, 'immutable ledger: receipts is append-only');
            END
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS receipts_immutable_delete
            BEFORE DELETE ON receipts
            BEGIN
                SELECT RAISE(ABORT, 'immutable ledger: receipts is append-only');
            END
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS batch_anchors (
                anchor_id TEXT PRIMARY KEY,
                merkle_root TEXT NOT NULL,
                first_seq INTEGER NOT NULL,
                last_seq INTEGER NOT NULL,
                leaf_count INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                signature TEXT NOT NULL DEFAULT '',
                payload TEXT NOT NULL DEFAULT '{}'
            ) STRICT
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS batch_anchors_immutable_update
            BEFORE UPDATE ON batch_anchors
            BEGIN
                SELECT RAISE(ABORT, 'immutable ledger: batch_anchors is append-only');
            END
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS batch_anchors_immutable_delete
            BEFORE DELETE ON batch_anchors
            BEGIN
                SELECT RAISE(ABORT, 'immutable ledger: batch_anchors is append-only');
            END
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ledger_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT ''
            ) STRICT
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sealed_segments (
                segment_id TEXT PRIMARY KEY,
                segment_path TEXT NOT NULL,
                first_seq INTEGER NOT NULL,
                last_seq INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                sealed_at TEXT NOT NULL
            ) STRICT
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS sealed_segments_immutable_update
            BEFORE UPDATE ON sealed_segments
            BEGIN
                SELECT RAISE(ABORT, 'immutable ledger: sealed_segments is append-only');
            END
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS sealed_segments_immutable_delete
            BEFORE DELETE ON sealed_segments
            BEGIN
                SELECT RAISE(ABORT, 'immutable ledger: sealed_segments is append-only');
            END
            """
        )
        conn.commit()


def _normalize_sha256_hex(value: Any, fallback_obj: Any = None) -> str:
    if isinstance(value, str):
        cleaned = value.strip().removeprefix("sha256:")
        if len(cleaned) == 64 and all(c in "0123456789abcdefABCDEF" for c in cleaned):
            return cleaned.lower()
    if fallback_obj is not None:
        return canonical_sha256(fallback_obj)
    return "0" * 64


def _normalize_decision(value: Any) -> str:
    s = str(value or "ALLOW").strip().upper()
    if s in ("ALLOW", "DENY", "ALLOW_WITH_APPROVAL"):
        return s
    if s in ("BLOCK", "BLOCKED", "DENIED", "REJECT", "FAIL"):
        return "DENY"
    if s in ("APPROVAL_REQUIRED", "PENDING_APPROVAL"):
        return "ALLOW_WITH_APPROVAL"
    return "ALLOW"


def _record_clock_skew_risk(bento_home: Path, skew_ms: int, hlc: HLCStamp) -> None:
    hub_db = init_hub_db(bento_home)
    now = utc_now_iso()
    payload = {
        "id": "RISK-CLOCK-SKEW",
        "title": "Host Wall-Clock Regression Exceeded 5000ms (DUR-09)",
        "affected_products": ["tanukura-bento-suite"],
        "shared_contract": "receipts/receipts.db",
        "category": "durability",
        "blast_radius": "medium",
        "clock_skew_ms": int(skew_ms),
        "hlc": hlc.model_dump(),
        "status": "open",
        "updated_at": now,
    }
    with contextlib.closing(open_strict_sqlite(hub_db, synchronous="FULL")) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO risks(id, payload) VALUES(?, ?)",
            ("RISK-CLOCK-SKEW", json.dumps(payload, ensure_ascii=False)),
        )
        conn.commit()


class LedgerReceipt:
    """Mutable-until-commit wrapper around an in-toto v1.0 `ExecutionReceipt`."""

    def __init__(
        self,
        *,
        receipt_id: str,
        hlc: HLCStamp,
        flags: tuple[str, ...] = (),
        clock_skew_detected: bool = False,
        ledger: ReceiptLedger | None = None,
        statement: Mapping[str, Any] | None = None,
        receipt_sha256: str = "",
        host_kid: str = "",
        committed: bool = False,
    ) -> None:
        self._receipt_id = receipt_id
        self._hlc = hlc
        self._flags = tuple(flags)
        self._clock_skew_detected = bool(clock_skew_detected)
        self._ledger = ledger
        self._statement: dict[str, Any] = dict(statement) if statement is not None else {}
        self._model: ExecutionReceipt | None = (
            ExecutionReceipt.model_validate(self._statement) if committed and self._statement else None
        )
        self._receipt_sha256 = receipt_sha256
        self._host_kid = host_kid
        self._committed = committed

    def _ensure_committed(self) -> None:
        if not self._committed and self._ledger is not None:
            self._ledger.flush()

    def _mark_committed(
        self,
        *,
        statement: dict[str, Any],
        model: ExecutionReceipt,
        receipt_sha256: str,
        host_kid: str,
    ) -> None:
        self._statement = statement
        self._model = model
        self._receipt_sha256 = receipt_sha256
        self._host_kid = host_kid
        self._committed = True

    @property
    def receipt_id(self) -> str:
        return self._receipt_id

    @property
    def hlc(self) -> HLCStamp:
        return self._hlc

    @property
    def hlc_wall_ms(self) -> int:
        return int(self._hlc.wall_epoch_ms)

    @property
    def hlc_logical(self) -> int:
        return int(self._hlc.logical)

    @property
    def flags(self) -> tuple[str, ...]:
        return self._flags

    @property
    def clock_skew_detected(self) -> bool:
        return self._clock_skew_detected

    @property
    def seq(self) -> int:
        self._ensure_committed()
        assert self._model is not None and self._model.predicate is not None
        return int(self._model.predicate.seq)

    @property
    def prev_receipt_sha256(self) -> str:
        self._ensure_committed()
        assert self._model is not None and self._model.predicate is not None
        return str(self._model.predicate.prev_receipt_sha256)

    @property
    def receipt_sha256(self) -> str:
        self._ensure_committed()
        return self._receipt_sha256

    @property
    def batch_id(self) -> str:
        self._ensure_committed()
        assert self._model is not None and self._model.predicate is not None
        mb = self._model.predicate.merkle_batch
        return mb.batch_id if mb is not None else ""

    @property
    def batch_merkle_root(self) -> str:
        self._ensure_committed()
        assert self._model is not None and self._model.predicate is not None
        mb = self._model.predicate.merkle_batch
        return mb.batch_merkle_root if mb is not None else ""

    @property
    def merkle_inclusion_proof(self) -> list[str]:
        self._ensure_committed()
        assert self._model is not None and self._model.predicate is not None
        mb = self._model.predicate.merkle_batch
        return list(mb.merkle_inclusion_proof) if mb is not None else []

    @property
    def host_kid(self) -> str:
        self._ensure_committed()
        if self._host_kid:
            return self._host_kid
        if self._model is not None and self._model.signatures is not None:
            return self._model.signatures.host_attestation.kid
        return ""

    @property
    def statement_type(self) -> str | None:
        self._ensure_committed()
        assert self._model is not None
        return self._model.statement_type

    @property
    def subject(self) -> Any:
        self._ensure_committed()
        assert self._model is not None
        return self._model.subject

    @property
    def predicateType(self) -> str | None:  # noqa: N802
        self._ensure_committed()
        assert self._model is not None
        return self._model.predicateType

    @property
    def predicate(self) -> Any:
        self._ensure_committed()
        assert self._model is not None
        return self._model.predicate

    @property
    def signatures(self) -> Any:
        self._ensure_committed()
        assert self._model is not None
        return self._model.signatures

    def model_dump(self, *, mode: str = "json", by_alias: bool = True, **kwargs: Any) -> dict[str, Any]:
        self._ensure_committed()
        assert self._model is not None
        return self._model.model_dump(mode=mode, by_alias=by_alias, **kwargs)

    def to_statement_dict(self) -> dict[str, Any]:
        self._ensure_committed()
        return json.loads(json.dumps(self._statement))


@dataclass
class _PendingEntry:
    wrapper: LedgerReceipt
    spec: dict[str, Any]
    worker_claim: dict[str, str] | None


class ReceiptLedger:
    """Merkle-batched (`10ms`/`256`), Ed25519-signed SQLite `STRICT` receipt ledger (`WC-04`)."""

    def __init__(
        self,
        receipts_dir: str | Path | None = None,
        *,
        bento_home: str | Path | None = None,
        max_batch_size: int = 256,
        max_batch_window_ms: int = 10,
        clock_fn: Callable[[], int] | None = None,
        wall_clock_ms_fn: Callable[[], int] | None = None,
        wall_clock_ms: Callable[[], int] | None = None,
        boot_epoch: int | None = None,
        anchor_interval_sec: float = 900.0,
        anchor_batch_interval: int = 1000,
        anchor_sink: Callable[[BatchAnchorHeader], Any] | None = None,
        auto_flush_timer: bool = True,
    ) -> None:
        if receipts_dir is not None:
            rdir = Path(receipts_dir).resolve()
            self.receipts_dir = rdir
            self.bento_home = Path(bento_home).resolve() if bento_home is not None else rdir.parent
        elif bento_home is not None:
            self.bento_home = Path(bento_home).resolve()
            self.receipts_dir = self.bento_home / "receipts"
        else:
            self.bento_home = get_bento_home()
            self.receipts_dir = self.bento_home / "receipts"

        self.db_path = self.receipts_dir / "receipts.db"
        self.max_batch_size = max(1, int(max_batch_size))
        self.max_batch_window_ms = max(1, int(max_batch_window_ms))
        self._clock_fn: Callable[[], int] = (
            wall_clock_ms_fn or clock_fn or wall_clock_ms or (lambda: int(time.time() * 1000))
        )
        self.anchor_interval_sec = float(anchor_interval_sec)
        self.anchor_batch_interval = max(1, int(anchor_batch_interval))
        self._anchor_sink = anchor_sink
        self._auto_flush_timer = bool(auto_flush_timer)

        self._lock = threading.RLock()
        self._pending: list[_PendingEntry] = []
        self._timer: threading.Timer | None = None
        self._batch_start_mono: float = 0.0
        self._last_append_mono: float = 0.0
        self._outbox_sinks: dict[str, Callable[[list[Any], str], Any]] = {}
        self._batches_since_anchor = 0
        self._last_anchor_mono = time.monotonic()

        self.receipts_dir.mkdir(parents=True, exist_ok=True)
        sweep_stale_temp_segments(self.receipts_dir)
        _ensure_receipts_db_at(self.db_path)
        ensure_outbox_schema(self.bento_home)

        self.ledger_instance_uuid = self._load_or_create_instance_uuid()
        self.boot_epoch = self._resolve_boot_epoch(boot_epoch)
        ensure_trust_root(self.receipts_dir, ledger_instance_uuid=self.ledger_instance_uuid)

        self._hlc_wall_ms, self._hlc_logical = self._load_initial_hlc()
        self._fork_error = self._detect_startup_fork_or_rollback()

    def _load_or_create_instance_uuid(self) -> str:
        with contextlib.closing(open_strict_sqlite(self.db_path, synchronous="EXTRA")) as conn:
            row = conn.execute(
                "SELECT value FROM ledger_meta WHERE key = 'ledger_instance_uuid'"
            ).fetchone()
            if row is not None and row["value"]:
                return str(row["value"])
            new_uuid = f"ldg_{uuid.uuid4().hex}"
            conn.execute(
                "INSERT OR REPLACE INTO ledger_meta(key, value, updated_at) VALUES (?, ?, ?)",
                ("ledger_instance_uuid", new_uuid, utc_now_iso()),
            )
            conn.commit()
            return new_uuid

    def _resolve_boot_epoch(self, explicit: int | None) -> int:
        if explicit is not None:
            return max(0, int(explicit))
        hub_db = self.bento_home / "control" / "hub.db"
        if hub_db.is_file():
            try:
                with contextlib.closing(open_strict_sqlite(hub_db, synchronous="FULL")) as conn:
                    row = conn.execute("SELECT COALESCE(MAX(boot_epoch), 0) FROM host_epochs").fetchone()
                    if row and int(row[0]) > 0:
                        return int(row[0])
            except sqlite3.Error:
                pass
        return 1

    def _load_initial_hlc(self) -> tuple[int, int]:
        with contextlib.closing(open_strict_sqlite(self.db_path, synchronous="EXTRA")) as conn:
            w_row = conn.execute("SELECT value FROM ledger_meta WHERE key = 'hlc_wall_ms'").fetchone()
            l_row = conn.execute("SELECT value FROM ledger_meta WHERE key = 'hlc_logical'").fetchone()
            w = int(w_row["value"]) if w_row is not None else 0
            logical = int(l_row["value"]) if l_row is not None else 0
            return w, logical

    def _detect_startup_fork_or_rollback(self) -> str | None:
        with contextlib.closing(open_strict_sqlite(self.db_path, synchronous="EXTRA")) as conn:
            row = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM receipts").fetchone()
            local_max = int(row[0]) if row else 0
            roots: dict[int, str] = {}
            for anchor_row in conn.execute("SELECT last_seq, merkle_root FROM batch_anchors").fetchall():
                roots[int(anchor_row["last_seq"])] = str(anchor_row["merkle_root"])
        return check_external_anchor_consistency(
            self.bento_home,
            local_max_seq=local_max,
            local_batch_roots=roots,
        )

    def _next_hlc(self) -> tuple[HLCStamp, bool]:
        os_now = max(0, int(self._clock_fn()))
        prev_wall = self._hlc_wall_ms
        prev_logical = self._hlc_logical
        if os_now > prev_wall:
            wall = os_now
            logical = 0
            skew = 0
        else:
            wall = prev_wall
            logical = prev_logical + 1
            skew = max(0, prev_wall - os_now)

        self._hlc_wall_ms = wall
        self._hlc_logical = logical
        stamp = HLCStamp(
            wall_epoch_ms=wall,
            logical=logical,
            boot_epoch=self.boot_epoch,
            clock_skew_ms=skew,
        )
        skew_flagged = skew > 5000
        if skew_flagged:
            _record_clock_skew_risk(self.bento_home, skew, stamp)
        return stamp, skew_flagged

    def _cancel_timer_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _on_batch_timer(self) -> None:
        with self._lock:
            self._timer = None
            if not self._pending:
                return
            now = time.monotonic()
            window_sec = self.max_batch_window_ms / 1000.0
            idle_sec = now - self._last_append_mono
            age_sec = now - self._batch_start_mono
            # If caller is in a tight burst (< 2ms since last append and < 5x window), wait one window
            if idle_sec < min(0.002, window_sec) and age_sec < (window_sec * 5.0):
                self._schedule_timer_locked(delay_sec=window_sec)
                return
            self._flush_one_batch_locked()

    def _schedule_timer_locked(self, *, delay_sec: float | None = None) -> None:
        if not self._auto_flush_timer or self._timer is not None:
            return
        delay = (self.max_batch_window_ms / 1000.0) if delay_sec is None else max(0.001, float(delay_sec))
        t = threading.Timer(delay, self._on_batch_timer)
        t.daemon = True
        self._timer = t
        t.start()

    def _coerce_receipt_spec(self, receipt_or_none: Any, kwargs: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str] | None]:
        cc = _load_cipher_crest_engine()
        merged: dict[str, Any] = dict(kwargs)
        existing_sigs: dict[str, Any] = {}

        if receipt_or_none is not None:
            if hasattr(receipt_or_none, "model_dump"):
                dumped = receipt_or_none.model_dump(mode="json", by_alias=True)
            elif isinstance(receipt_or_none, Mapping):
                dumped = dict(receipt_or_none)
            else:
                raise TypeError(f"Unsupported receipt object: {type(receipt_or_none).__name__}")

            if isinstance(dumped.get("signatures"), Mapping):
                existing_sigs = dict(dumped["signatures"])
            if "predicate" in dumped and isinstance(dumped["predicate"], Mapping):
                pred = dict(dumped["predicate"])
                for k, v in pred.items():
                    if v is not None:
                        merged.setdefault(k, v)
            else:
                for k, v in dumped.items():
                    if k != "signatures" and v is not None:
                        merged.setdefault(k, v)

            # Handle ScienceVerificationReceipt fields
            if "challenge_id" in dumped:
                merged.setdefault("cartridge_id", "axiom-arbiter")
                merged.setdefault("capability", "tanukura.sandbox.v1")
                merged.setdefault("operation", f"axiom_verify:{dumped['challenge_id']}")
                merged.setdefault("input_sha256", canonical_sha256(dumped))
                merged.setdefault(
                    "output_sha256",
                    dumped.get("audit_card_sha256")
                    or dumped.get("audit_card_png_sha256")
                    or canonical_sha256(dumped),
                )
                merged.setdefault(
                    "decision",
                    "ALLOW" if (dumped.get("lean_kernel_passed") and dumped.get("numerical_passed")) else "DENY",
                )

        actor_map = merged.get("actor") if isinstance(merged.get("actor"), Mapping) else {}
        inputs_map = merged.get("inputs") if isinstance(merged.get("inputs"), Mapping) else {}
        artifacts_map = merged.get("artifacts") if isinstance(merged.get("artifacts"), Mapping) else {}
        gov_map = merged.get("governance") if isinstance(merged.get("governance"), Mapping) else {}
        tel_map = merged.get("telemetry") if isinstance(merged.get("telemetry"), Mapping) else {}

        cartridge_id = str(merged.get("cartridge_id") or actor_map.get("cartridge_id") or "bentod")
        cartridge_version = str(merged.get("cartridge_version") or actor_map.get("cartridge_version") or "0.1.0")
        capability = str(merged.get("capability") or "tanukura.receipt.v1")
        operation = str(
            merged.get("operation")
            or merged.get("tool_name")
            or inputs_map.get("operation")
            or capability
            or "execute"
        )
        decision = _normalize_decision(
            merged.get("policy_decision")
            or merged.get("decision")
            or merged.get("decision_effect")
            or gov_map.get("policy_decision")
        )
        raw_payload = merged.get("payload")
        in_sha = _normalize_sha256_hex(
            merged.get("input_sha256") or inputs_map.get("input_sha256"),
            {"cartridge_id": cartridge_id, "operation": operation, "payload": raw_payload},
        )
        out_sha = _normalize_sha256_hex(
            merged.get("output_sha256") or artifacts_map.get("output_sha256"),
            {"cartridge_id": cartridge_id, "operation": operation, "decision": decision, "payload": raw_payload},
        )
        taint_level = str(merged.get("taint_level") or inputs_map.get("taint_level") or "TRUSTED_USER")
        idempotency_key = str(merged.get("idempotency_key") or inputs_map.get("idempotency_key") or "")
        receipt_id = str(merged.get("receipt_id") or "") or f"rcpt_{uuid.uuid4().hex[:16]}"
        ts = str(merged.get("timestamp") or "") or utc_now_iso()

        worker_claim: dict[str, str] | None = None
        if isinstance(merged.get("worker_claim"), Mapping):
            wc = merged["worker_claim"]
            worker_claim = {"alg": str(wc.get("alg", "EdDSA")), "kid": str(wc.get("kid", "")), "jws": str(wc.get("jws", ""))}
        elif isinstance(existing_sigs.get("worker_claim"), Mapping):
            wc = existing_sigs["worker_claim"]
            worker_claim = {"alg": str(wc.get("alg", "EdDSA")), "kid": str(wc.get("kid", "")), "jws": str(wc.get("jws", ""))}
        elif merged.get("worker_claim_jws"):
            jws_str = str(merged["worker_claim_jws"])
            kid_val = ""
            if cc is not None:
                try:
                    hdr = json.loads(
                        __import__("base64").urlsafe_b64decode(jws_str.split(".")[0] + "==").decode("utf-8")
                    )
                    kid_val = str(hdr.get("kid") or "")
                except Exception:
                    kid_val = ""
            worker_claim = {"alg": "EdDSA", "kid": kid_val or "worker", "jws": jws_str}
        elif merged.get("worker_private_jwk") and cc is not None:
            worker_claim = cc.sign_worker_claim(
                {
                    "operation": operation,
                    "input_sha256": in_sha,
                    "output_sha256": out_sha,
                    "duration_ms": int(merged.get("duration_ms") or tel_map.get("duration_ms") or 0),
                },
                merged["worker_private_jwk"],
            )

        spec = {
            "receipt_id": receipt_id,
            "ledger_instance_uuid": self.ledger_instance_uuid,
            "tenant_id": str(merged.get("tenant_id") or "tnt_default"),
            "workspace_id": str(merged.get("workspace_id") or "ws_local"),
            "workflow_run_id": str(merged.get("workflow_run_id") or ""),
            "parent_receipt_id": merged.get("parent_receipt_id"),
            "cartridge_id": cartridge_id,
            "cartridge_version": cartridge_version,
            "cartridge_digest": str(merged.get("cartridge_digest") or actor_map.get("cartridge_digest") or ""),
            "capability": capability,
            "operation": operation,
            "input_sha256": in_sha,
            "output_sha256": out_sha,
            "decision": decision,
            "status": str(merged.get("status") or ("DENIED" if decision == "DENY" else "OK")),
            "taint_level": taint_level,
            "idempotency_key": idempotency_key,
            "timestamp": ts,
            "policy_engine": str(gov_map.get("policy_engine") or "google-cel-v1"),
            "policy_bundle_id": str(merged.get("policy_bundle_id") or gov_map.get("policy_bundle_id") or ""),
            "policy_bundle_sha256": str(merged.get("policy_bundle_sha256") or gov_map.get("policy_bundle_sha256") or ""),
            "human_approval_jws_thumbprint": merged.get("human_approval_jws_thumbprint") or gov_map.get("human_approval_jws_thumbprint"),
            "eval_status": str(gov_map.get("eval_status") or ("FAIL" if decision == "DENY" else "PASS")),
            "duration_ms": int(merged.get("duration_ms") or tel_map.get("duration_ms") or 0),
            "tokens_in": int(merged.get("tokens_in") or tel_map.get("tokens_in") or 0),
            "tokens_out": int(merged.get("tokens_out") or tel_map.get("tokens_out") or 0),
            "estimated_cost_usd": float(merged.get("estimated_cost_usd") or tel_map.get("estimated_cost_usd") or 0.0),
            "model_id": str(merged.get("model_id") or artifacts_map.get("model_id") or ""),
            "model_sha256": str(merged.get("model_sha256") or artifacts_map.get("model_sha256") or ""),
            "sandbox_profile": str(merged.get("sandbox_profile") or artifacts_map.get("sandbox_profile") or ""),
            "principal_hash": str(merged.get("principal_hash") or actor_map.get("principal_hash") or ""),
            "spiffe_id": str(merged.get("spiffe_id") or actor_map.get("spiffe_id") or ""),
        }
        return spec, worker_claim

    def append_receipt(self, receipt_or_none: Any = None, **kwargs: Any) -> LedgerReceipt:
        """Queue an execution receipt into the 10ms/256-item Merkle group-commit batcher."""
        with self._lock:
            if self._fork_error:
                raise RuntimeError(self._fork_error)

            # Refresh fork check if receipts.db was deleted externally while ledger was alive
            if not self.db_path.is_file():
                _ensure_receipts_db_at(self.db_path)
                fork_err = self._detect_startup_fork_or_rollback()
                if fork_err:
                    self._fork_error = fork_err
                    raise RuntimeError(fork_err)

            if len(self._pending) >= MAX_PENDING_BUFFER:
                raise RuntimeError(
                    f"BENTO_ERR_LEDGER_SATURATED (-32008): uncommitted buffer >= {MAX_PENDING_BUFFER}"
                )

            spec, worker_claim = self._coerce_receipt_spec(receipt_or_none, kwargs)
            hlc, skew_flagged = self._next_hlc()
            flags = ("RISK-CLOCK-SKEW",) if skew_flagged else ()
            wrapper = LedgerReceipt(
                receipt_id=spec["receipt_id"],
                hlc=hlc,
                flags=flags,
                clock_skew_detected=skew_flagged,
                ledger=self,
            )
            now_mono = time.monotonic()
            if not self._pending:
                self._batch_start_mono = now_mono
            self._last_append_mono = now_mono
            self._pending.append(_PendingEntry(wrapper=wrapper, spec=spec, worker_claim=worker_claim))

            if len(self._pending) >= self.max_batch_size:
                self._flush_one_batch_locked()
            else:
                self._schedule_timer_locked()
            return wrapper

    def append_event_receipt(
        self,
        *,
        topic: str,
        payload: Mapping[str, Any] | None = None,
        cartridge_id: str = "bentod",
        capability: str = "tanukura.receipt.v1",
        worker_claim: dict[str, str] | None = None,
    ) -> LedgerReceipt:
        """Append a signed host/system event receipt (e.g. `host.booted.v1`, `key.rotated.v1`)."""
        body = dict(payload or {})
        body.setdefault("topic", topic)
        in_sha = canonical_sha256({"topic": topic})
        out_sha = canonical_sha256({"topic": topic, "payload": body})
        return self.append_receipt(
            cartridge_id=cartridge_id,
            capability=capability,
            operation=topic,
            input_sha256=in_sha,
            output_sha256=out_sha,
            decision="ALLOW",
            status="OK",
            payload=body,
            worker_claim=worker_claim,
        )

    def _build_statement(
        self,
        *,
        entry: _PendingEntry,
        seq: int,
        prev_sha: str,
        merkle_batch: Mapping[str, Any] | None = None,
        signatures: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        cc = _load_cipher_crest_engine()
        assert cc is not None
        s = entry.spec
        return dict(
            cc.build_intoto_execution_statement(
                receipt_id=s["receipt_id"],
                seq=seq,
                prev_receipt_sha256=prev_sha,
                cartridge_id=s["cartridge_id"],
                cartridge_version=s["cartridge_version"],
                cartridge_digest=s["cartridge_digest"],
                capability=s["capability"],
                operation=s["operation"],
                input_sha256=s["input_sha256"],
                output_sha256=s["output_sha256"],
                decision=s["decision"],
                taint_level=s["taint_level"],
                workflow_run_id=s["workflow_run_id"],
                idempotency_key=s["idempotency_key"],
                ledger_instance_uuid=s["ledger_instance_uuid"],
                tenant_id=s["tenant_id"],
                workspace_id=s["workspace_id"],
                parent_receipt_id=s["parent_receipt_id"],
                timestamp=s["timestamp"],
                hlc=entry.wrapper.hlc.model_dump(),
                policy_engine=s["policy_engine"],
                policy_bundle_id=s["policy_bundle_id"],
                policy_bundle_sha256=s["policy_bundle_sha256"],
                human_approval_jws_thumbprint=s["human_approval_jws_thumbprint"],
                eval_status=s["eval_status"],
                duration_ms=s["duration_ms"],
                tokens_in=s["tokens_in"],
                tokens_out=s["tokens_out"],
                estimated_cost_usd=s["estimated_cost_usd"],
                model_id=s["model_id"],
                model_sha256=s["model_sha256"],
                sandbox_profile=s["sandbox_profile"],
                principal_hash=s["principal_hash"],
                spiffe_id=s["spiffe_id"],
                merkle_batch=merkle_batch,
                signatures=signatures,
            )
        )

    def _flush_one_batch_locked(self) -> list[LedgerReceipt]:
        self._cancel_timer_locked()
        if not self._pending:
            return []

        batch = self._pending[: self.max_batch_size]
        self._pending = self._pending[self.max_batch_size :]
        if self._pending:
            self._schedule_timer_locked()

        cc = _load_cipher_crest_engine()
        if cc is None:
            raise RuntimeError("cipher_crest.engine is required to sign ReceiptLedger batches")

        host_kp = load_active_host_keypair(self.receipts_dir)
        host_priv = host_kp["private_jwk"]
        host_kid = str(host_kp["kid"])

        with contextlib.closing(open_strict_sqlite(self.db_path, synchronous="EXTRA")) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                last_row = conn.execute(
                    "SELECT seq, payload FROM receipts ORDER BY seq DESC LIMIT 1"
                ).fetchone()
                if last_row is None:
                    prev_seq = 0
                    prev_sha = "0" * 64
                else:
                    prev_seq = int(last_row["seq"])
                    last_meta_sha = conn.execute(
                        "SELECT value FROM ledger_meta WHERE key = 'last_receipt_sha256'"
                    ).fetchone()
                    if last_meta_sha is not None and last_meta_sha["value"]:
                        prev_sha = str(last_meta_sha["value"])
                    else:
                        try:
                            prev_stmt = json.loads(str(last_row["payload"]))
                            prev_sha = compute_receipt_core_sha256(prev_stmt)
                        except Exception:
                            prev_sha = hashlib.sha256(str(last_row["payload"]).encode("utf-8")).hexdigest()

                prev_anchor_row = conn.execute(
                    "SELECT merkle_root FROM batch_anchors ORDER BY last_seq DESC LIMIT 1"
                ).fetchone()
                prev_batch_root = str(prev_anchor_row["merkle_root"]) if prev_anchor_row else EMPTY_MERKLE_ROOT

                # Step 1: Assign monotonic seq + prev_receipt_sha256 and compute core leaf digests
                staged: list[tuple[_PendingEntry, int, str, str, bytes]] = []
                running_prev_sha = prev_sha
                for offset, entry in enumerate(batch, start=1):
                    seq = prev_seq + offset
                    base_sigs = {"worker_claim": entry.worker_claim} if entry.worker_claim else None
                    core_stmt = self._build_statement(
                        entry=entry,
                        seq=seq,
                        prev_sha=running_prev_sha,
                        merkle_batch=None,
                        signatures=base_sigs,
                    )
                    rcpt_sha = compute_receipt_core_sha256(core_stmt)
                    leaf_bytes = compute_receipt_leaf_bytes(core_stmt)
                    staged.append((entry, seq, running_prev_sha, rcpt_sha, leaf_bytes))
                    running_prev_sha = rcpt_sha

                # Step 2: RFC 6962 Merkle Tree over batch leaves (<= 8 proof hashes for <= 256 leaves)
                tree = build_merkle_tree([item[4] for item in staged])
                batch_id = f"mkl_{uuid.uuid4().hex[:16]}"
                first_seq = staged[0][1]
                last_seq = staged[-1][1]
                now_ts = utc_now_iso()

                # Step 3: Attach merkle_batch & Ed25519 host_attestation, insert into receipts
                committed_wrappers: list[LedgerReceipt] = []
                for idx, (entry, seq, item_prev_sha, rcpt_sha, _leaf_bytes) in enumerate(staged):
                    proof = tree.proofs[idx]
                    merkle_batch = {
                        "batch_id": batch_id,
                        "batch_merkle_root": tree.root_hash,
                        "merkle_inclusion_proof": list(proof.hashes),
                    }
                    unsigned_stmt = self._build_statement(
                        entry=entry,
                        seq=seq,
                        prev_sha=item_prev_sha,
                        merkle_batch=merkle_batch,
                    )
                    if entry.worker_claim is not None:
                        unsigned_stmt["signatures"] = {"worker_claim": entry.worker_claim}
                    host_att = cc.sign_host_attestation(unsigned_stmt, host_priv, kid=host_kid)
                    sigs: dict[str, Any] = {"host_attestation": host_att}
                    if entry.worker_claim is not None:
                        sigs["worker_claim"] = entry.worker_claim
                    final_stmt = {**unsigned_stmt, "signatures": sigs}
                    validated = ExecutionReceipt.model_validate(final_stmt)

                    stmt_json = canonicalize_jcs(final_stmt)
                    s = entry.spec
                    conn.execute(
                        """
                        INSERT INTO receipts (
                            seq, receipt_id, cartridge_id, capability, status, decision, decision_effect,
                            input_sha256, output_sha256, prev_receipt_sha256, host_attestation, timestamp, payload
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            seq,
                            s["receipt_id"],
                            s["cartridge_id"],
                            s["capability"],
                            s["status"],
                            s["decision"],
                            s["decision"],
                            s["input_sha256"],
                            s["output_sha256"],
                            item_prev_sha,
                            host_att["jws"],
                            s["timestamp"],
                            stmt_json,
                        ),
                    )
                    entry.wrapper._mark_committed(
                        statement=final_stmt,
                        model=validated,
                        receipt_sha256=rcpt_sha,
                        host_kid=host_kid,
                    )
                    committed_wrappers.append(entry.wrapper)

                # Step 4: Sign & insert BatchAnchorHeader in the SAME SQLite WAL transaction
                anchor_unsigned = {
                    "batch_id": batch_id,
                    "ledger_instance_uuid": self.ledger_instance_uuid,
                    "boot_epoch": self.boot_epoch,
                    "first_seq": first_seq,
                    "last_seq": last_seq,
                    "prev_batch_root": prev_batch_root,
                    "merkle_root": tree.root_hash,
                    "timestamp": now_ts,
                }
                anchor_jws = cc.sign_jws_eddsa(anchor_unsigned, host_priv, kid=host_kid)
                anchor_model = BatchAnchorHeader(
                    **anchor_unsigned,
                    kid=host_kid,
                    jws=anchor_jws,
                )
                conn.execute(
                    """
                    INSERT INTO batch_anchors (
                        anchor_id, merkle_root, first_seq, last_seq, leaf_count, created_at, signature, payload
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        batch_id,
                        tree.root_hash,
                        first_seq,
                        last_seq,
                        len(staged),
                        now_ts,
                        anchor_jws,
                        canonicalize_jcs(anchor_model.model_dump()),
                    ),
                )
                for meta_k, meta_v in (
                    ("last_seq", str(last_seq)),
                    ("last_receipt_sha256", running_prev_sha),
                    ("last_batch_root", tree.root_hash),
                    ("hlc_wall_ms", str(self._hlc_wall_ms)),
                    ("hlc_logical", str(self._hlc_logical)),
                ):
                    conn.execute(
                        "INSERT OR REPLACE INTO ledger_meta(key, value, updated_at) VALUES (?, ?, ?)",
                        (meta_k, meta_v, now_ts),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        self._batches_since_anchor += 1
        if (
            self._batches_since_anchor >= self.anchor_batch_interval
            or (time.monotonic() - self._last_anchor_mono) >= self.anchor_interval_sec
        ):
            with contextlib.suppress(Exception):
                self._write_external_anchor_record(anchor_model)

        return committed_wrappers

    def _write_external_anchor_record(self, anchor: BatchAnchorHeader) -> Path:
        path = write_external_anchor_record(self.bento_home, anchor.model_dump())
        self._batches_since_anchor = 0
        self._last_anchor_mono = time.monotonic()
        if self._anchor_sink is not None:
            self._anchor_sink(anchor)
        return path

    def flush(self) -> list[LedgerReceipt]:
        """Synchronously commit all pending Merkle batches into `receipts.db`."""
        committed: list[LedgerReceipt] = []
        with self._lock:
            while self._pending:
                committed.extend(self._flush_one_batch_locked())
        return committed

    def _row_to_wrapper(self, row: sqlite3.Row) -> LedgerReceipt:
        raw = json.loads(str(row["payload"]))
        model = ExecutionReceipt.model_validate(raw)
        pred = model.predicate
        assert pred is not None
        hlc = pred.hlc or HLCStamp(wall_epoch_ms=0, logical=0, boot_epoch=self.boot_epoch, clock_skew_ms=0)
        rcpt_sha = compute_receipt_core_sha256(raw)
        host_kid = model.signatures.host_attestation.kid if model.signatures else ""
        skew_flagged = hlc.clock_skew_ms > 5000
        return LedgerReceipt(
            receipt_id=str(row["receipt_id"]),
            hlc=hlc,
            flags=("RISK-CLOCK-SKEW",) if skew_flagged else (),
            clock_skew_detected=skew_flagged,
            ledger=self,
            statement=raw,
            receipt_sha256=rcpt_sha,
            host_kid=host_kid,
            committed=True,
        )

    def list_receipts(self, *, limit: int = 100, offset: int = 0) -> list[LedgerReceipt]:
        """Flush buffered receipts and return committed receipts ordered ascending by `seq`."""
        self.flush()
        with contextlib.closing(open_strict_sqlite(self.db_path, synchronous="EXTRA")) as conn:
            rows = conn.execute(
                "SELECT * FROM (SELECT * FROM receipts ORDER BY seq DESC LIMIT ? OFFSET ?) ORDER BY seq ASC",
                (max(1, int(limit)), max(0, int(offset))),
            ).fetchall()
        return [self._row_to_wrapper(r) for r in rows]

    def get_receipt(self, receipt_id: str) -> LedgerReceipt | None:
        self.flush()
        with contextlib.closing(open_strict_sqlite(self.db_path, synchronous="EXTRA")) as conn:
            row = conn.execute("SELECT * FROM receipts WHERE receipt_id = ?", (receipt_id,)).fetchone()
        return self._row_to_wrapper(row) if row is not None else None

    def get_inclusion_proof(self, receipt_id: str) -> MerkleInclusionProof:
        """Return RFC 6962 `MerkleInclusionProof` (`.hashes`, `<= 8`) for *receipt_id*."""
        rcpt = self.get_receipt(receipt_id)
        if rcpt is None:
            raise KeyError(f"Unknown receipt_id: {receipt_id}")
        pred = rcpt.predicate
        assert pred is not None and pred.merkle_batch is not None
        batch_id = pred.merkle_batch.batch_id
        with contextlib.closing(open_strict_sqlite(self.db_path, synchronous="EXTRA")) as conn:
            anchor_row = conn.execute(
                "SELECT first_seq, last_seq, merkle_root FROM batch_anchors WHERE anchor_id = ?",
                (batch_id,),
            ).fetchone()
            if anchor_row is None:
                return MerkleInclusionProof(
                    leaf_index=0,
                    tree_size=1,
                    leaf_hash="",
                    root_hash=pred.merkle_batch.batch_merkle_root,
                    hashes=tuple(pred.merkle_batch.merkle_inclusion_proof),
                )
            rows = conn.execute(
                "SELECT seq, payload FROM receipts WHERE seq BETWEEN ? AND ? ORDER BY seq ASC",
                (int(anchor_row["first_seq"]), int(anchor_row["last_seq"])),
            ).fetchall()
        leaf_index = 0
        leaves: list[bytes] = []
        for idx, r in enumerate(rows):
            stmt = json.loads(str(r["payload"]))
            leaves.append(compute_receipt_leaf_bytes(stmt))
            if int(r["seq"]) == int(rcpt.seq):
                leaf_index = idx
        tree = build_merkle_tree(leaves)
        return tree.proofs[leaf_index]

    def verify_inclusion_proof(
        self,
        receipt_or_leaf: Any,
        proof: MerkleInclusionProof | list[str],
        expected_root: str | None = None,
    ) -> bool:
        """Verify an RFC 6962 Merkle inclusion proof."""
        return _merkle_verify_inclusion_proof(receipt_or_leaf, proof, expected_root=expected_root)

    def seal_current_segment(self) -> SealedSegmentResult:
        """Flush buffered receipts and atomically seal committed rows into `.jsonl.zst`."""
        self.flush()
        with contextlib.closing(open_strict_sqlite(self.db_path, synchronous="EXTRA")) as conn:
            last_sealed = conn.execute(
                "SELECT COALESCE(MAX(last_seq), 0) FROM sealed_segments"
            ).fetchone()
            after_seq = int(last_sealed[0]) if last_sealed else 0
            rows = conn.execute(
                "SELECT seq, payload FROM receipts WHERE seq > ? ORDER BY seq ASC",
                (after_seq,),
            ).fetchall()
            if not rows:
                rows = conn.execute("SELECT seq, payload FROM receipts ORDER BY seq ASC").fetchall()
            if not rows:
                raise ValueError("Cannot seal segment: ledger contains zero committed receipts")
            records = [json.loads(str(r["payload"])) for r in rows]
            return seal_segment_records(
                receipts_dir=self.receipts_dir,
                db_conn=conn,
                records=records,
                first_seq=int(rows[0]["seq"]),
                last_seq=int(rows[-1]["seq"]),
            )

    def seal_segment(self) -> Path:
        """Flush and seal current segment, returning the `.jsonl.zst` file `Path`."""
        return self.seal_current_segment().path

    def flush_and_seal(self) -> SealedSegmentResult:
        """Alias for flush + atomic `.jsonl.zst` segment sealing."""
        return self.seal_current_segment()

    def write_external_anchor(self) -> BatchAnchorHeader:
        """Flush pending receipts and persist latest `BatchAnchorHeader` to `control/anchors.jsonl`."""
        self.flush()
        with contextlib.closing(open_strict_sqlite(self.db_path, synchronous="EXTRA")) as conn:
            row = conn.execute(
                "SELECT payload FROM batch_anchors ORDER BY last_seq DESC LIMIT 1"
            ).fetchone()
        if row is None:
            raise ValueError("No committed batch anchor available to anchor externally")
        anchor = BatchAnchorHeader.model_validate_json(str(row["payload"]))
        self._write_external_anchor_record(anchor)
        return anchor

    def register_outbox_sink(self, sink_id: str, fn: Callable[[list[Any], str], Any]) -> None:
        """Register an external outbox sink callback ``fn(batch, idempotency_key)`` (`DUR-10`)."""
        self._outbox_sinks[str(sink_id)] = fn

    def pump_outbox(self, sink_id: str, *, respect_backoff: bool = False) -> dict[str, Any]:
        """Deliver committed receipts `seq > last_acked_seq` to *sink_id* with idempotency keys."""
        if sink_id not in self._outbox_sinks:
            raise KeyError(f"Outbox sink {sink_id!r} is not registered")
        self.flush()
        cursor = get_outbox_cursor(self.bento_home, sink_id)
        last_acked_seq = int(cursor["last_acked_seq"])
        with contextlib.closing(open_strict_sqlite(self.db_path, synchronous="EXTRA")) as conn:
            rows = conn.execute(
                "SELECT * FROM receipts WHERE seq > ? ORDER BY seq ASC",
                (last_acked_seq,),
            ).fetchall()
        items = [self._row_to_wrapper(r) for r in rows]
        return pump_outbox_items(
            bento_home=self.bento_home,
            sink_id=sink_id,
            callback=self._outbox_sinks[sink_id],
            items=items,
            respect_backoff=respect_backoff,
        )

    def export_evidence(self, *, workflow_run_id: str, fmt: str = "intoto") -> dict[str, Any]:
        """Export committed ExecutionReceipts for *workflow_run_id* with bundle SHA-256."""
        self.flush()
        with contextlib.closing(open_strict_sqlite(self.db_path, synchronous="EXTRA")) as conn:
            rows = conn.execute("SELECT payload FROM receipts ORDER BY seq ASC").fetchall()
        matched: list[dict[str, Any]] = []
        for r in rows:
            stmt = json.loads(str(r["payload"]))
            pred = stmt.get("predicate") or {}
            if str(pred.get("workflow_run_id") or "") == str(workflow_run_id):
                matched.append(stmt)
        bundle_bytes = (
            "\n".join(json.dumps(s, sort_keys=True, ensure_ascii=False) for s in matched).encode("utf-8")
            if fmt == "jsonl"
            else canonicalize_jcs(matched).encode("utf-8")
        )
        return {
            "receipt_count": len(matched),
            "bundle_sha256": hashlib.sha256(bundle_bytes).hexdigest(),
            "statements": matched,
        }

    def close(self) -> None:
        with self._lock:
            self._cancel_timer_locked()
        self.flush()


__all__ = [
    "LedgerReceipt",
    "MAX_PENDING_BUFFER",
    "ReceiptLedger",
    "anchors_log_path",
]
