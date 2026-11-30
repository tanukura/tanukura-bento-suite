"""DUR-10 transactional outbox cursors, external anchor log, and reconciliation (`WC-04`)."""

from __future__ import annotations

import contextlib
import json
import random
import sqlite3
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from tanukura_bento.manifest import utc_now_iso
from tanukura_bento.storage.atomic import atomic_write_text
from tanukura_bento.storage.sqlite_kit import init_hub_db, open_strict_sqlite

_OUTBOX_ADDITIVE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("last_acked_seq", "INTEGER NOT NULL DEFAULT 0"),
    ("consecutive_failures", "INTEGER NOT NULL DEFAULT 0"),
    ("next_retry_epoch_ms", "INTEGER NOT NULL DEFAULT 0"),
    ("dead_letter_count", "INTEGER NOT NULL DEFAULT 0"),
)


def ensure_outbox_schema(bento_home: Path) -> Path:
    """Initialize `control/hub.db` and ensure additive `DUR-10` columns on `sink_outbox_cursors`."""
    hub_db = init_hub_db(bento_home)
    with contextlib.closing(open_strict_sqlite(hub_db, synchronous="FULL")) as conn:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(sink_outbox_cursors)").fetchall()}
        for col_name, col_def in _OUTBOX_ADDITIVE_COLUMNS:
            if col_name not in cols:
                conn.execute(f"ALTER TABLE sink_outbox_cursors ADD COLUMN {col_name} {col_def}")
        conn.commit()
    return hub_db


def compute_full_jitter_backoff_ms(
    consecutive_failures: int,
    *,
    base_ms: int = 100,
    cap_ms: int = 300_000,
) -> int:
    """Compute AWS-style full-jitter exponential backoff in milliseconds."""
    exp = min(max(0, int(consecutive_failures) - 1), 16)
    ceiling = min(int(cap_ms), int(base_ms) * (1 << exp))
    return random.randint(0, max(1, ceiling))


def get_outbox_cursor(bento_home: Path, sink_id: str) -> dict[str, Any]:
    """Return current `sink_outbox_cursors` row for *sink_id* (initializing if absent)."""
    hub_db = ensure_outbox_schema(bento_home)
    with contextlib.closing(open_strict_sqlite(hub_db, synchronous="FULL")) as conn:
        row = conn.execute(
            "SELECT sink_id, last_seq, last_anchor_id, updated_at, "
            "last_acked_seq, consecutive_failures, next_retry_epoch_ms, dead_letter_count "
            "FROM sink_outbox_cursors WHERE sink_id = ?",
            (sink_id,),
        ).fetchone()
        if row is None:
            now = utc_now_iso()
            conn.execute(
                """
                INSERT INTO sink_outbox_cursors (
                    sink_id, last_seq, last_anchor_id, updated_at,
                    last_acked_seq, consecutive_failures, next_retry_epoch_ms, dead_letter_count
                ) VALUES (?, 0, '', ?, 0, 0, 0, 0)
                """,
                (sink_id, now),
            )
            conn.commit()
            return {
                "sink_id": sink_id,
                "last_seq": 0,
                "last_anchor_id": "",
                "updated_at": now,
                "last_acked_seq": 0,
                "consecutive_failures": 0,
                "next_retry_epoch_ms": 0,
                "dead_letter_count": 0,
            }
        return dict(row)


def record_outbox_ack(
    bento_home: Path,
    sink_id: str,
    *,
    acked_seq: int,
    anchor_id: str = "",
) -> dict[str, Any]:
    hub_db = ensure_outbox_schema(bento_home)
    now = utc_now_iso()
    with contextlib.closing(open_strict_sqlite(hub_db, synchronous="FULL")) as conn:
        conn.execute(
            """
            INSERT INTO sink_outbox_cursors (
                sink_id, last_seq, last_anchor_id, updated_at,
                last_acked_seq, consecutive_failures, next_retry_epoch_ms, dead_letter_count
            ) VALUES (?, ?, ?, ?, ?, 0, 0, 0)
            ON CONFLICT(sink_id) DO UPDATE SET
                last_seq = MAX(sink_outbox_cursors.last_seq, excluded.last_seq),
                last_acked_seq = MAX(sink_outbox_cursors.last_acked_seq, excluded.last_acked_seq),
                last_anchor_id = CASE WHEN excluded.last_anchor_id != '' THEN excluded.last_anchor_id ELSE sink_outbox_cursors.last_anchor_id END,
                consecutive_failures = 0,
                next_retry_epoch_ms = 0,
                updated_at = excluded.updated_at
            """,
            (sink_id, int(acked_seq), str(anchor_id), now, int(acked_seq)),
        )
        conn.commit()
    return get_outbox_cursor(bento_home, sink_id)


def record_outbox_failure(
    bento_home: Path,
    sink_id: str,
    *,
    max_retries: int = 5,
    now_ms: int | None = None,
) -> dict[str, Any]:
    cur = get_outbox_cursor(bento_home, sink_id)
    failures = int(cur["consecutive_failures"]) + 1
    eff_now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    backoff_ms = compute_full_jitter_backoff_ms(failures)
    next_retry = eff_now_ms + backoff_ms
    dead_letters = int(cur["dead_letter_count"]) + (1 if failures >= max_retries else 0)
    now_iso = utc_now_iso()

    hub_db = ensure_outbox_schema(bento_home)
    with contextlib.closing(open_strict_sqlite(hub_db, synchronous="FULL")) as conn:
        conn.execute(
            """
            UPDATE sink_outbox_cursors
            SET consecutive_failures = ?,
                next_retry_epoch_ms = ?,
                dead_letter_count = ?,
                updated_at = ?
            WHERE sink_id = ?
            """,
            (failures, next_retry, dead_letters, now_iso, sink_id),
        )
        conn.commit()
    return get_outbox_cursor(bento_home, sink_id)


def pump_outbox_items(
    *,
    bento_home: Path,
    sink_id: str,
    callback: Callable[[list[Any], str], Any],
    items: list[Any],
    respect_backoff: bool = False,
    max_retries: int = 5,
) -> dict[str, Any]:
    """Deliver committed receipts `seq > last_acked_seq` idempotently to *callback*."""
    cursor = get_outbox_cursor(bento_home, sink_id)
    last_acked = int(cursor["last_acked_seq"])
    now_ms = int(time.time() * 1000)
    if respect_backoff and int(cursor["next_retry_epoch_ms"]) > now_ms:
        return {
            "sink_id": sink_id,
            "delivered": 0,
            "last_acked_seq": last_acked,
            "deferred_until_ms": int(cursor["next_retry_epoch_ms"]),
        }

    pending = [item for item in items if int(item.seq) > last_acked]
    delivered = 0
    for item in pending:
        idem_key = str(item.receipt_id)
        batch_id = str(getattr(item, "batch_id", "") or "")
        try:
            res = callback([item], idem_key)
        except Exception:
            record_outbox_failure(bento_home, sink_id, max_retries=max_retries, now_ms=now_ms)
            raise
        if res is False:
            record_outbox_failure(bento_home, sink_id, max_retries=max_retries, now_ms=now_ms)
            return {
                "sink_id": sink_id,
                "delivered": delivered,
                "last_acked_seq": last_acked,
                "failed": True,
            }
        cursor = record_outbox_ack(bento_home, sink_id, acked_seq=int(item.seq), anchor_id=batch_id)
        last_acked = int(cursor["last_acked_seq"])
        delivered += 1

    return {
        "sink_id": sink_id,
        "delivered": delivered,
        "last_acked_seq": last_acked,
        "failed": False,
    }


def anchors_log_path(bento_home: Path) -> Path:
    return bento_home / "control" / "anchors.jsonl"


def read_external_anchors(path: Path) -> list[dict[str, Any]]:
    """Read `BatchAnchorHeader` JSONL entries from *path*."""
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def write_external_anchor_record(bento_home: Path, anchor: Mapping[str, Any]) -> Path:
    """Atomically append a signed `BatchAnchorHeader` record to `control/anchors.jsonl`."""
    path = anchors_log_path(bento_home)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_lines: list[str] = []
    if path.is_file():
        existing_lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    new_line = json.dumps(dict(anchor), sort_keys=True, ensure_ascii=False)
    content = "\n".join([*existing_lines, new_line]) + "\n"
    atomic_write_text(path, content)
    return path


def _read_reconciled_seq(bento_home: Path) -> int:
    hub_db = bento_home / "control" / "hub.db"
    if not hub_db.is_file():
        return 0
    try:
        with contextlib.closing(open_strict_sqlite(hub_db, synchronous="FULL")) as conn:
            row = conn.execute(
                "SELECT value FROM metadata WHERE key = 'ledger_reconciled_anchor_seq'"
            ).fetchone()
            return int(row["value"]) if row else 0
    except (sqlite3.Error, ValueError):
        return 0


def check_external_anchor_consistency(
    bento_home: Path,
    *,
    local_max_seq: int,
    local_batch_roots: Mapping[int, str] | None = None,
) -> str | None:
    """Return error message ``LEDGER_FORK_OR_ROLLBACK_DETECTED: ...`` if local DB rolled back or forked."""
    anchors = read_external_anchors(anchors_log_path(bento_home))
    if not anchors:
        return None
    latest = anchors[-1]
    anchored_last_seq = int(latest.get("last_seq", 0))
    reconciled_up_to = _read_reconciled_seq(bento_home)
    if anchored_last_seq <= reconciled_up_to:
        return None
    if int(local_max_seq) < anchored_last_seq:
        return (
            f"LEDGER_FORK_OR_ROLLBACK_DETECTED: local MAX(seq)={local_max_seq} "
            f"< externally anchored last_seq={anchored_last_seq}"
        )
    if local_batch_roots is not None:
        anchored_root = str(latest.get("merkle_root") or "")
        local_root = local_batch_roots.get(anchored_last_seq)
        if local_root and anchored_root and local_root != anchored_root:
            return (
                f"LEDGER_FORK_OR_ROLLBACK_DETECTED: merkle_root divergence at seq={anchored_last_seq} "
                f"(local={local_root[:16]} != anchored={anchored_root[:16]})"
            )
    return None


def reconcile_ledger(bento_home: str | Path) -> dict[str, Any]:
    """Reconcile external anchors, sealed segments, and `sink_outbox_cursors` state."""
    home = Path(bento_home).resolve()
    hub_db = ensure_outbox_schema(home)
    receipts_db = home / "receipts" / "receipts.db"

    local_max_seq = 0
    batch_count = 0
    segment_count = 0
    if receipts_db.is_file():
        with contextlib.closing(open_strict_sqlite(receipts_db, synchronous="EXTRA")) as conn:
            row = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM receipts").fetchone()
            local_max_seq = int(row[0]) if row else 0
            batch_count = int(conn.execute("SELECT COUNT(*) FROM batch_anchors").fetchone()[0])
            segment_count = int(conn.execute("SELECT COUNT(*) FROM sealed_segments").fetchone()[0])

    anchors = read_external_anchors(anchors_log_path(home))
    anchored_last_seq = int(anchors[-1].get("last_seq", 0)) if anchors else 0
    rollback_detected = local_max_seq < anchored_last_seq

    now = utc_now_iso()
    with contextlib.closing(open_strict_sqlite(hub_db, synchronous="FULL")) as conn:
        if rollback_detected:
            conn.execute(
                "INSERT OR REPLACE INTO metadata(key, value, updated_at) VALUES (?, ?, ?)",
                ("ledger_reconciled_anchor_seq", str(anchored_last_seq), now),
            )
        conn.execute(
            "INSERT OR REPLACE INTO metadata(key, value, updated_at) VALUES (?, ?, ?)",
            ("ledger_last_reconcile_at", now, now),
        )
        cursors = [dict(r) for r in conn.execute("SELECT * FROM sink_outbox_cursors").fetchall()]
        conn.commit()

    return {
        "ok": True,
        "bento_home": str(home),
        "local_max_seq": local_max_seq,
        "anchored_last_seq": anchored_last_seq,
        "rollback_reconciled": rollback_detected,
        "batch_count": batch_count,
        "segment_count": segment_count,
        "outbox_cursors": cursors,
        "reconciled_at": now,
    }


__all__ = [
    "anchors_log_path",
    "check_external_anchor_consistency",
    "compute_full_jitter_backoff_ms",
    "ensure_outbox_schema",
    "get_outbox_cursor",
    "pump_outbox_items",
    "read_external_anchors",
    "reconcile_ledger",
    "record_outbox_ack",
    "record_outbox_failure",
    "write_external_anchor_record",
]
