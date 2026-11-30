"""Single-writer SQLite STRICT host persistence kit (`WC-02`, `DUR-03`, `DUR-08`).

Import boundary (Playbook 06 §2):
This module MUST NOT import ``gateway``, ``supervisor``, ``policy``, ``hub_api``,
or ``fastapi``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import shutil
import sqlite3
import tempfile
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from tanukura_bento.manifest import get_bento_home, utc_now_iso
from tanukura_bento.storage.atomic import atomic_write_text

_VALID_SYNCHRONOUS = frozenset({"OFF", "NORMAL", "FULL", "EXTRA"})
_CARTRIDGE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

DISK_WARN_FREE_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
DISK_CRITICAL_FREE_BYTES = 512 * 1024 * 1024  # 512 MiB
TELEMETRY_MAX_AGE_DAYS = 7
TELEMETRY_MAX_BYTES = 250 * 1024 * 1024
TELEMETRY_JOURNAL_SIZE_LIMIT = 67108864  # 64 MiB

BENTO_ERR_STORAGE_EXHAUSTED = -32025

_SECRET_SCRUB_RE = re.compile(
    r"(?i)(token|secret|password|passwd|api_?key|access_?key|credential|authorization|bearer|private_?key)"
)

_DB_INIT_LOCK = threading.RLock()


def _resolve_bento_home(bento_home: str | Path | None = None) -> Path:
    if bento_home is not None:
        p = Path(bento_home).resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p
    return get_bento_home()


def open_strict_sqlite(
    db_path: str | Path,
    *,
    synchronous: str = "NORMAL",
    read_only: bool = False,
    journal_size_limit: int | None = None,
) -> sqlite3.Connection:
    """Open a SQLite connection enforcing Tanukura host hardening PRAGMAs."""
    sync_mode = synchronous.strip().upper()
    if sync_mode not in _VALID_SYNCHRONOUS:
        raise ValueError(f"Unsupported SQLite synchronous mode: {synchronous!r}")

    path = Path(db_path).resolve()
    if not read_only:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=20.0, check_same_thread=False)
    else:
        conn = sqlite3.connect(
            f"file:{path.as_posix()}?mode=ro",
            uri=True,
            timeout=20.0,
            check_same_thread=False,
        )

    conn.row_factory = sqlite3.Row
    if not read_only:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(f"PRAGMA synchronous={sync_mode}")
        conn.execute("PRAGMA wal_autocheckpoint=1000")
        if journal_size_limit is not None:
            conn.execute(f"PRAGMA journal_size_limit={int(journal_size_limit)}")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA trusted_schema=OFF")
    conn.execute("PRAGMA cell_size_check=ON")
    conn.execute("PRAGMA mmap_size=0")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def ensure_strict_table_migration(
    conn: sqlite3.Connection,
    table_name: str,
    create_sql: str,
    columns_csv: str,
) -> None:
    """Create a STRICT table or migrate an existing non-STRICT table in-place."""
    rows = conn.execute("PRAGMA table_list").fetchall()
    existing = next((r for r in rows if str(r[1]) == table_name), None)
    if existing is None:
        conn.execute(create_sql)
        return
    is_strict = int(existing[5]) == 1
    if is_strict:
        return

    tmp_name = f"__mig_{table_name}_{uuid.uuid4().hex[:8]}"
    conn.execute(f"ALTER TABLE {table_name} RENAME TO {tmp_name}")
    conn.execute(create_sql)
    conn.execute(f"INSERT INTO {table_name} ({columns_csv}) SELECT {columns_csv} FROM {tmp_name}")
    conn.execute(f"DROP TABLE {tmp_name}")


def init_runtime_registry_db(bento_home: str | Path | None = None) -> Path:
    """Initialize `state/runtime_registry.db` (`STRICT`, `WAL`, `synchronous=NORMAL`)."""
    home = _resolve_bento_home(bento_home)
    db_path = home / "state" / "runtime_registry.db"
    with _DB_INIT_LOCK, open_strict_sqlite(db_path, synchronous="NORMAL") as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS workers (
                row_id INTEGER PRIMARY KEY AUTOINCREMENT,
                worker_id TEXT UNIQUE,
                cartridge_id TEXT NOT NULL DEFAULT '',
                pid INTEGER NOT NULL,
                process_create_time_ns INTEGER NOT NULL DEFAULT 0,
                create_time_ns INTEGER NOT NULL DEFAULT 0,
                job_id TEXT NOT NULL DEFAULT '',
                transport_uri TEXT NOT NULL DEFAULT '',
                worktree_path TEXT NOT NULL DEFAULT '',
                vm_id TEXT NOT NULL DEFAULT '',
                boot_epoch INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'active',
                updated_at TEXT NOT NULL DEFAULT ''
            ) STRICT
            """
        )
        conn.commit()
    return db_path


def init_telemetry_db(bento_home: str | Path | None = None) -> Path:
    """Initialize `telemetry/telemetry.db` (`STRICT`, `WAL`, `journal_size_limit=64 MiB`)."""
    home = _resolve_bento_home(bento_home)
    db_path = home / "telemetry" / "telemetry.db"
    with _DB_INIT_LOCK, contextlib.closing(
        open_strict_sqlite(
            db_path,
            synchronous="NORMAL",
            journal_size_limit=TELEMETRY_JOURNAL_SIZE_LIMIT,
        )
    ) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS telemetry_events (
                id TEXT PRIMARY KEY,
                cartridge_id TEXT NOT NULL DEFAULT '',
                metric_name TEXT NOT NULL DEFAULT '',
                value REAL NOT NULL DEFAULT 0.0,
                tags TEXT NOT NULL DEFAULT '{}',
                payload TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL DEFAULT ''
            ) STRICT
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS spark_telemetry (
                id TEXT PRIMARY KEY,
                node_name TEXT NOT NULL DEFAULT '',
                model_id TEXT NOT NULL DEFAULT '',
                decode_tok_s REAL NOT NULL DEFAULT 0.0,
                prefill_tok_s REAL NOT NULL DEFAULT 0.0,
                memory_used_mb REAL NOT NULL DEFAULT 0.0,
                payload TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL DEFAULT ''
            ) STRICT
            """
        )
        conn.commit()
    return db_path


def init_receipts_db(bento_home: str | Path | None = None) -> Path:
    """Initialize `receipts/receipts.db` (`STRICT`, `synchronous=EXTRA`, append-only triggers)."""
    home = _resolve_bento_home(bento_home)
    receipts_dir = home / "receipts"
    (receipts_dir / "segments").mkdir(parents=True, exist_ok=True)
    db_path = receipts_dir / "receipts.db"
    with _DB_INIT_LOCK, open_strict_sqlite(db_path, synchronous="EXTRA") as conn:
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
    return db_path


def init_hub_db(bento_home: str | Path | None = None) -> Path:
    """Initialize `control/hub.db` (`STRICT`, `synchronous=FULL`) with control & governance tables."""
    home = _resolve_bento_home(bento_home)
    control_dir = home / "control"
    (control_dir / "backups").mkdir(parents=True, exist_ok=True)
    db_path = control_dir / "hub.db"
    with _DB_INIT_LOCK, open_strict_sqlite(db_path, synchronous="FULL") as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS host_epochs (
                boot_epoch INTEGER PRIMARY KEY AUTOINCREMENT,
                pid INTEGER NOT NULL DEFAULT 0,
                started_at TEXT NOT NULL,
                endpoint TEXT NOT NULL DEFAULT ''
            ) STRICT
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT ''
            ) STRICT
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pending_approvals (
                id TEXT PRIMARY KEY,
                cartridge_id TEXT NOT NULL DEFAULT '',
                capability TEXT NOT NULL DEFAULT '',
                approved_params_sha256 TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                expires_at TEXT NOT NULL DEFAULT '',
                payload TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL DEFAULT ''
            ) STRICT
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sink_outbox_cursors (
                sink_id TEXT PRIMARY KEY,
                last_seq INTEGER NOT NULL DEFAULT 0,
                last_anchor_id TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT '',
                last_acked_seq INTEGER NOT NULL DEFAULT 0,
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                next_retry_epoch_ms INTEGER NOT NULL DEFAULT 0,
                dead_letter_count INTEGER NOT NULL DEFAULT 0
            ) STRICT
            """
        )
        existing_outbox_cols = {
            str(r[1]) for r in conn.execute("PRAGMA table_info(sink_outbox_cursors)").fetchall()
        }
        for col_name, col_def in (
            ("last_acked_seq", "INTEGER NOT NULL DEFAULT 0"),
            ("consecutive_failures", "INTEGER NOT NULL DEFAULT 0"),
            ("next_retry_epoch_ms", "INTEGER NOT NULL DEFAULT 0"),
            ("dead_letter_count", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col_name not in existing_outbox_cols:
                conn.execute(f"ALTER TABLE sink_outbox_cursors ADD COLUMN {col_name} {col_def}")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tenant_quotas (
                tenant_id TEXT PRIMARY KEY,
                max_requests_per_min INTEGER NOT NULL DEFAULT 600,
                max_cost_usd REAL NOT NULL DEFAULT 10.0,
                payload TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL DEFAULT ''
            ) STRICT
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS poison_pills (
                fingerprint TEXT PRIMARY KEY,
                cartridge_id TEXT NOT NULL,
                input_sha256 TEXT NOT NULL,
                crash_count INTEGER NOT NULL DEFAULT 0,
                quarantined_until TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            ) STRICT
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS backup_manifests (
                backup_id TEXT PRIMARY KEY,
                backup_path TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'verified',
                verified_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT ''
            ) STRICT
            """
        )
        ensure_strict_table_migration(
            conn,
            "signals",
            "CREATE TABLE IF NOT EXISTS signals (id TEXT PRIMARY KEY, payload TEXT NOT NULL) STRICT",
            "id, payload",
        )
        ensure_strict_table_migration(
            conn,
            "ideas",
            "CREATE TABLE IF NOT EXISTS ideas (id TEXT PRIMARY KEY, payload TEXT NOT NULL) STRICT",
            "id, payload",
        )
        ensure_strict_table_migration(
            conn,
            "knowledge",
            "CREATE TABLE IF NOT EXISTS knowledge (id TEXT PRIMARY KEY, payload TEXT NOT NULL) STRICT",
            "id, payload",
        )
        ensure_strict_table_migration(
            conn,
            "risks",
            "CREATE TABLE IF NOT EXISTS risks (id TEXT PRIMARY KEY, payload TEXT NOT NULL) STRICT",
            "id, payload",
        )
        ensure_strict_table_migration(
            conn,
            "products",
            "CREATE TABLE IF NOT EXISTS products (app_id TEXT PRIMARY KEY, payload TEXT NOT NULL) STRICT",
            "app_id, payload",
        )
        conn.commit()
    return db_path


def get_cartridge_data_dir(
    bento_home: str | Path | None,
    cartridge_id: str,
) -> Path:
    """Return contained `${BENTO_HOME}/cartridges/<cartridge_id>/data/` directory."""
    cid = str(cartridge_id or "").strip()
    if not _CARTRIDGE_ID_RE.fullmatch(cid):
        raise ValueError(f"Invalid cartridge_id for CARTRIDGE_DATA_DIR: {cartridge_id!r}")
    home = _resolve_bento_home(bento_home)
    cartridges_root = (home / "cartridges").resolve()
    data_dir = (cartridges_root / cid / "data").resolve()
    if not data_dir.is_relative_to(cartridges_root):
        raise ValueError(f"Path traversal rejected for cartridge_id={cartridge_id!r}")
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def sync_workspace_knowledge(
    bento_home: str | Path | None = None,
    workspace_dir: str | Path | None = None,
) -> int:
    """Index `<workspace>/knowledge/` Markdown/YAML documents into `control/hub.db`."""
    home = _resolve_bento_home(bento_home)
    hub_db = init_hub_db(home)
    if workspace_dir is None:
        return 0
    ws = Path(workspace_dir).resolve()
    knowledge_dir = ws / "knowledge"
    if not knowledge_dir.is_dir():
        return 0

    indexed = 0
    now = utc_now_iso()
    with _DB_INIT_LOCK, open_strict_sqlite(hub_db, synchronous="FULL") as conn:
        for path in sorted(knowledge_dir.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in {".md", ".yaml", ".yml"}:
                continue
            try:
                content = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            stem = path.stem
            code = stem.split("_", 1)[0].upper() if "_" in stem else stem.upper()
            upper_code = code.upper()
            if upper_code.startswith("PM-"):
                kind = "postmortem"
            elif upper_code.startswith("AP-"):
                kind = "anti_pattern"
            elif upper_code.startswith("BP-"):
                kind = "blueprint"
            else:
                kind = "adr"
            first_heading = next(
                (ln.lstrip("# ").strip() for ln in content.splitlines() if ln.strip().startswith("#")),
                stem,
            )
            kid = f"ws_{hashlib.sha256(str(path.relative_to(ws)).encode('utf-8')).hexdigest()[:12]}"
            record = {
                "id": kid,
                "code": code,
                "kind": kind,
                "title": first_heading[:200],
                "context": f"Workspace knowledge file: {path.relative_to(ws).as_posix()}",
                "decision_or_lesson": content[:4000],
                "guardrail": "",
                "applies_to": ["all"],
                "created_at": now,
                "updated_at": now,
            }
            conn.execute(
                "INSERT OR REPLACE INTO knowledge(id, payload) VALUES(?, ?)",
                (kid, json.dumps(record, ensure_ascii=False)),
            )
            indexed += 1
        conn.commit()
    return indexed


def initialize_host_stores(
    bento_home: str | Path | None = None,
    *,
    workspace_dir: str | Path | None = None,
) -> dict[str, Path]:
    """Initialize all 6 host persistence partitions under `bento_home`."""
    home = _resolve_bento_home(bento_home)
    (home / "state").mkdir(parents=True, exist_ok=True)
    (home / "telemetry").mkdir(parents=True, exist_ok=True)
    (home / "receipts" / "segments").mkdir(parents=True, exist_ok=True)
    (home / "control" / "backups").mkdir(parents=True, exist_ok=True)
    (home / "cartridges").mkdir(parents=True, exist_ok=True)

    runtime_db = init_runtime_registry_db(home)
    telemetry_db = init_telemetry_db(home)
    receipts_db = init_receipts_db(home)
    hub_db = init_hub_db(home)

    if workspace_dir is not None:
        sync_workspace_knowledge(home, workspace_dir)

    return {
        "bento_home": home,
        "runtime_registry_db": runtime_db,
        "telemetry_db": telemetry_db,
        "receipts_db": receipts_db,
        "hub_db": hub_db,
        "cartridges_dir": home / "cartridges",
        "receipts_segments_dir": home / "receipts" / "segments",
        "backups_dir": home / "control" / "backups",
    }


init_host_databases = initialize_host_stores
init_host_stores = initialize_host_stores


def append_host_lifecycle_receipt(
    bento_home: str | Path | None,
    event_type: str,
    payload_dict: dict[str, Any] | None = None,
    *,
    cartridge_id: str = "bentod",
    capability: str = "tanukura.receipt.v1",
) -> str:
    """Append an immutable Ed25519-signed host lifecycle receipt via `ReceiptLedger`."""
    from tanukura_bento.receipts.ledger import ReceiptLedger

    home = _resolve_bento_home(bento_home)
    body = dict(payload_dict or {})
    body.setdefault("event_type", event_type)
    body.setdefault("timestamp", utc_now_iso())

    ledger = ReceiptLedger(bento_home=home)
    try:
        rcpt = ledger.append_event_receipt(
            topic=event_type,
            payload=body,
            cartridge_id=cartridge_id,
            capability=capability,
        )
        ledger.flush()
        return rcpt.receipt_id
    finally:
        ledger.close()


def scrub_telemetry_payload(obj: Any) -> Any:
    """Redact potential secret keys from telemetry tags/payload dicts."""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if _SECRET_SCRUB_RE.search(ks):
                cleaned[ks] = "[REDACTED]"
            else:
                cleaned[ks] = scrub_telemetry_payload(v)
        return cleaned
    if isinstance(obj, list):
        return [scrub_telemetry_payload(item) for item in obj]
    return obj


def compact_telemetry_db(
    bento_home: str | Path | None = None,
    *,
    max_age_days: int = TELEMETRY_MAX_AGE_DAYS,
    max_bytes: int = TELEMETRY_MAX_BYTES,
) -> dict[str, Any]:
    """Enforce 7-day / 250 MiB telemetry ring buffer and run `wal_checkpoint(TRUNCATE)`."""
    home = _resolve_bento_home(bento_home)
    db_path = init_telemetry_db(home)
    cutoff = (datetime.now(UTC) - timedelta(days=max(1, max_age_days))).isoformat()

    deleted_rows = 0
    with _DB_INIT_LOCK, contextlib.closing(
        open_strict_sqlite(
            db_path,
            synchronous="NORMAL",
            journal_size_limit=TELEMETRY_JOURNAL_SIZE_LIMIT,
        )
    ) as conn:
        cur1 = conn.execute("DELETE FROM telemetry_events WHERE created_at != '' AND created_at < ?", (cutoff,))
        cur2 = conn.execute("DELETE FROM spark_telemetry WHERE created_at != '' AND created_at < ?", (cutoff,))
        deleted_rows += max(0, cur1.rowcount) + max(0, cur2.rowcount)
        conn.commit()

        # If file still exceeds cap, prune oldest rows in batches
        if db_path.exists() and db_path.stat().st_size > max_bytes:
            for tbl in ("telemetry_events", "spark_telemetry"):
                total = int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
                if total > 100:
                    drop_n = total // 2
                    cur = conn.execute(
                        f"DELETE FROM {tbl} WHERE rowid IN (SELECT rowid FROM {tbl} ORDER BY created_at ASC LIMIT ?)",
                        (drop_n,),
                    )
                    deleted_rows += max(0, cur.rowcount)
            conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    return {
        "telemetry_db": str(db_path),
        "deleted_rows": deleted_rows,
        "cutoff": cutoff,
    }


def checkpoint_host_wals(
    bento_home: str | Path | None = None,
    *,
    mode: str = "PASSIVE",
) -> dict[str, Any]:
    """Run `PRAGMA wal_checkpoint(<mode>)` across host SQLite stores (`DUR-03`)."""
    home = _resolve_bento_home(bento_home)
    ckpt_mode = mode.strip().upper()
    if ckpt_mode not in {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}:
        raise ValueError(f"Invalid WAL checkpoint mode: {mode!r}")

    results: dict[str, Any] = {}
    targets = (
        ("runtime_registry", home / "state" / "runtime_registry.db", "NORMAL"),
        ("telemetry", home / "telemetry" / "telemetry.db", "NORMAL"),
        ("receipts", home / "receipts" / "receipts.db", "EXTRA"),
        ("hub", home / "control" / "hub.db", "FULL"),
    )
    for label, db_path, sync_mode in targets:
        if not db_path.is_file():
            continue
        try:
            with open_strict_sqlite(db_path, synchronous=sync_mode) as conn:
                row = conn.execute(f"PRAGMA wal_checkpoint({ckpt_mode})").fetchone()
                results[label] = tuple(row) if row is not None else ()
        except sqlite3.Error as exc:
            results[label] = {"error": str(exc)}
    return results


def check_disk_watermarks(
    bento_home: str | Path | None = None,
    *,
    free_bytes_override: int | None = None,
) -> dict[str, Any]:
    """Evaluate `DUR-03` disk-space watermarks (`< 2 GiB` WARN, `< 512 MiB` CRITICAL)."""
    home = _resolve_bento_home(bento_home)
    free_bytes = int(free_bytes_override) if free_bytes_override is not None else shutil.disk_usage(home).free

    if free_bytes < DISK_CRITICAL_FREE_BYTES:
        return {
            "status": "CRITICAL",
            "free_bytes": free_bytes,
            "threshold_bytes": DISK_CRITICAL_FREE_BYTES,
            "error_code": BENTO_ERR_STORAGE_EXHAUSTED,
            "error_name": "BENTO_ERR_STORAGE_EXHAUSTED",
            "compacted": False,
        }

    if free_bytes < DISK_WARN_FREE_BYTES:
        compaction = compact_telemetry_db(home)
        return {
            "status": "WARN",
            "free_bytes": free_bytes,
            "threshold_bytes": DISK_WARN_FREE_BYTES,
            "compacted": True,
            "compaction": compaction,
        }

    return {
        "status": "OK",
        "free_bytes": free_bytes,
        "compacted": False,
    }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _record_backup_corrupt_risk(home: Path, reason: str, backup_path: Path | None) -> None:
    hub_db = init_hub_db(home)
    now = utc_now_iso()
    risk_payload = {
        "id": "RISK-BACKUP-CORRUPT",
        "title": "Control Hub Backup Verification Failed",
        "affected_products": ["tanukura-bento-suite"],
        "shared_contract": "control/hub.db",
        "category": "blast_radius",
        "blast_radius": "critical",
        "mitigation": f"Inspect backup integrity failure ({reason}) and recreate verified backup.",
        "fallback_adapter": "Live control/hub.db primary WAL store",
        "owner": "bentod",
        "review_cadence": "Immediate",
        "status": "open",
        "updated_at": now,
        "backup_path": str(backup_path) if backup_path else "",
    }
    with _DB_INIT_LOCK, open_strict_sqlite(hub_db, synchronous="FULL") as conn:
        conn.execute(
            "INSERT OR REPLACE INTO risks(id, payload) VALUES(?, ?)",
            ("RISK-BACKUP-CORRUPT", json.dumps(risk_payload, ensure_ascii=False)),
        )
        conn.commit()


def create_hub_backup(bento_home: str | Path | None = None) -> dict[str, Any]:
    """Create a consistent `control/hub.db` snapshot via `VACUUM INTO` + SHA-256 sidecar (`DUR-08`)."""
    home = _resolve_bento_home(bento_home)
    hub_db = init_hub_db(home)
    backups_dir = home / "control" / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + f"_{uuid.uuid4().hex[:6]}"
    backup_path = backups_dir / f"hub_{stamp}.db"
    escaped_dest = str(backup_path).replace("'", "''")

    with _DB_INIT_LOCK, open_strict_sqlite(hub_db, synchronous="FULL") as conn:
        conn.execute(f"VACUUM INTO '{escaped_dest}'")

    digest = _sha256_file(backup_path)
    sha_path = backup_path.with_suffix(".db.sha256")
    atomic_write_text(sha_path, f"{digest}  {backup_path.name}\n")

    now = utc_now_iso()
    with _DB_INIT_LOCK, open_strict_sqlite(hub_db, synchronous="FULL") as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO backup_manifests(
                backup_id, backup_path, sha256, status, verified_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (backup_path.stem, str(backup_path), digest, "created", "", now),
        )
        conn.commit()

    return {
        "ok": True,
        "backup_id": backup_path.stem,
        "backup_path": str(backup_path),
        "sha256_path": str(sha_path),
        "sha256": digest,
        "created_at": now,
    }


def verify_backup(
    bento_home: str | Path | None = None,
    backup_path: str | Path | None = None,
) -> dict[str, Any]:
    """Verify latest or specified hub backup in an isolated temp dir (`DUR-08`).

    Checks SHA-256 sidecar (if present) and runs ``PRAGMA integrity_check`` on a
    temp copy. Records ``RISK-BACKUP-CORRUPT`` in ``control/hub.db`` on failure.
    """
    home = _resolve_bento_home(bento_home)
    backups_dir = home / "control" / "backups"

    target: Path | None
    if backup_path is not None:
        target = Path(backup_path).resolve()
    else:
        candidates = sorted(backups_dir.glob("hub_*.db")) if backups_dir.is_dir() else []
        target = candidates[-1] if candidates else None

    if target is None or not target.is_file():
        reason = "no hub backup snapshot found"
        _record_backup_corrupt_risk(home, reason, target)
        return {
            "ok": False,
            "verified": False,
            "error": reason,
            "risk_id": "RISK-BACKUP-CORRUPT",
            "backup_path": str(target) if target else None,
        }

    sha_path = target.with_suffix(".db.sha256")
    actual_sha = _sha256_file(target)
    if sha_path.is_file():
        expected_line = sha_path.read_text(encoding="utf-8", errors="replace").strip()
        expected_sha = expected_line.split()[0].lower() if expected_line else ""
        if not expected_sha or not _SHA256_HEX_RE.fullmatch(expected_sha):
            reason = f"invalid or empty sha256 sidecar ({sha_path.name})"
            _record_backup_corrupt_risk(home, reason, target)
            return {
                "ok": False,
                "verified": False,
                "error": reason,
                "risk_id": "RISK-BACKUP-CORRUPT",
                "backup_path": str(target),
                "sha256": actual_sha,
            }
        if actual_sha.lower() != expected_sha:
            reason = f"sha256 mismatch (expected={expected_sha}, actual={actual_sha})"
            _record_backup_corrupt_risk(home, reason, target)
            return {
                "ok": False,
                "verified": False,
                "error": reason,
                "risk_id": "RISK-BACKUP-CORRUPT",
                "backup_path": str(target),
                "sha256": actual_sha,
            }

    hub_db_path = home / "control" / "hub.db"
    if hub_db_path.is_file():
        manifest_sha: str | None = None
        with _DB_INIT_LOCK, open_strict_sqlite(hub_db_path, synchronous="FULL") as conn:
            has_tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='backup_manifests'"
            ).fetchone()
            if has_tbl is not None:
                row = conn.execute(
                    "SELECT sha256, backup_path FROM backup_manifests "
                    "WHERE backup_path = ? OR backup_id = ? LIMIT 1",
                    (str(target), target.stem),
                ).fetchone()
                if row is None:
                    for candidate in conn.execute(
                        "SELECT sha256, backup_path FROM backup_manifests"
                    ).fetchall():
                        if Path(str(candidate["backup_path"])).name == target.name:
                            row = candidate
                            break
                if row is not None:
                    manifest_sha = str(row["sha256"] or "").strip().lower()
        if manifest_sha is not None and (
            not _SHA256_HEX_RE.fullmatch(manifest_sha) or actual_sha.lower() != manifest_sha
        ):
            reason = (
                f"backup_manifests sha256 mismatch "
                f"(expected={manifest_sha or '<empty>'}, actual={actual_sha})"
            )
            _record_backup_corrupt_risk(home, reason, target)
            return {
                "ok": False,
                "verified": False,
                "error": reason,
                "risk_id": "RISK-BACKUP-CORRUPT",
                "backup_path": str(target),
                "sha256": actual_sha,
            }

    try:
        with tempfile.TemporaryDirectory(prefix="bento_verify_") as tmp_dir:
            tmp_copy = Path(tmp_dir) / target.name
            shutil.copy2(target, tmp_copy)
            conn = sqlite3.connect(str(tmp_copy), timeout=10.0)
            try:
                rows = conn.execute("PRAGMA integrity_check").fetchall()
                status = str(rows[0][0]).lower() if rows else "error"
            finally:
                conn.close()
            if status != "ok":
                reason = f"sqlite integrity_check failed: {status}"
                _record_backup_corrupt_risk(home, reason, target)
                return {
                    "ok": False,
                    "verified": False,
                    "error": reason,
                    "risk_id": "RISK-BACKUP-CORRUPT",
                    "backup_path": str(target),
                    "integrity_check": status,
                }
    except (OSError, sqlite3.Error) as exc:
        reason = f"sqlite verification exception: {exc}"
        _record_backup_corrupt_risk(home, reason, target)
        return {
            "ok": False,
            "verified": False,
            "error": reason,
            "risk_id": "RISK-BACKUP-CORRUPT",
            "backup_path": str(target),
        }

    now = utc_now_iso()
    hub_db = init_hub_db(home)
    with _DB_INIT_LOCK, open_strict_sqlite(hub_db, synchronous="FULL") as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO backup_manifests(
                backup_id, backup_path, sha256, status, verified_at, created_at
            ) VALUES (?, ?, ?, ?, ?, COALESCE((SELECT created_at FROM backup_manifests WHERE backup_id=?), ?))
            """,
            (target.stem, str(target), actual_sha, "verified", now, target.stem, now),
        )
        conn.commit()

    with contextlib.suppress(Exception):
        receipts_db = home / "receipts" / "receipts.db"
        if receipts_db.is_file():
            with open_strict_sqlite(receipts_db, synchronous="EXTRA") as rconn:
                rconn.execute("PRAGMA quick_check").fetchone()

    return {
        "ok": True,
        "verified": True,
        "backup_path": str(target),
        "sha256": actual_sha,
        "integrity_check": "ok",
        "verified_at": now,
    }


__all__ = [
    "BENTO_ERR_STORAGE_EXHAUSTED",
    "DISK_CRITICAL_FREE_BYTES",
    "DISK_WARN_FREE_BYTES",
    "append_host_lifecycle_receipt",
    "check_disk_watermarks",
    "checkpoint_host_wals",
    "compact_telemetry_db",
    "create_hub_backup",
    "ensure_strict_table_migration",
    "get_cartridge_data_dir",
    "init_host_databases",
    "init_host_stores",
    "init_hub_db",
    "init_receipts_db",
    "init_runtime_registry_db",
    "init_telemetry_db",
    "initialize_host_stores",
    "open_strict_sqlite",
    "scrub_telemetry_payload",
    "sync_workspace_knowledge",
    "verify_backup",
]
