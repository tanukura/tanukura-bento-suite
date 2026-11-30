"""Bounded ring-buffer telemetry store (`telemetry/telemetry.db`, 7d / 250 MiB, secret-scrubbed)."""

from __future__ import annotations

import contextlib
import json
import math
import re
import sqlite3
import threading
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from tanukura_bento.auth import auth_headers
from tanukura_bento.manifest import get_bento_home, utc_now_iso
from tanukura_bento.storage.sqlite_kit import (
    TELEMETRY_JOURNAL_SIZE_LIMIT,
    compact_telemetry_db,
    init_telemetry_db,
    open_strict_sqlite,
    scrub_telemetry_payload,
)
from tanukura_bento.supervisor.lock import read_active_endpoint

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_SECRET_TEXT_RE = re.compile(
    r"(sk-[A-Za-z0-9_-]{8,}|Bearer\s+[A-Za-z0-9._~+/=-]+|(?i:api_?key|access_?key|credential|token|secret|passw(?:or)?d)['\"]?\s*[:=]\s*['\"]?[A-Za-z0-9._~+/=-]{4,}['\"]?)"
)
_THROUGHPUT_METRICS = frozenset(
    {"tok_per_sec", "tok_s", "tokens_per_sec", "decode_tps", "decode_tok_s", "prefill_tps", "prefill_tok_s"}
)


def scrub_telemetry_value(obj: Any) -> Any:
    """Recursively redact secret keys and inline token/key strings."""
    cleaned = scrub_telemetry_payload(obj)
    if isinstance(cleaned, str):
        return _SECRET_TEXT_RE.sub("[REDACTED]", cleaned)
    if isinstance(cleaned, dict):
        return {str(k): scrub_telemetry_value(v) for k, v in cleaned.items()}
    if isinstance(cleaned, list):
        return [scrub_telemetry_value(item) for item in cleaned]
    return cleaned


def _safe_json_loads(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return scrub_telemetry_value(raw)
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    return scrub_telemetry_value(parsed)


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return num


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    if not exists:
        return set()
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table_name})").fetchall()}


def format_tps(val: float) -> str:
    """Format tok/s preserving exact fractional precision (e.g. 1,337.5, 80.17, 424.0)."""
    num = _safe_float(val)
    if num is None or num <= 0.0:
        return "0.0"
    formatted = f"{num:,.4f}".rstrip("0").rstrip(".")
    if "." not in formatted:
        return f"{formatted}.0"
    return formatted


def _query_telemetry_events_conn(
    conn: sqlite3.Connection,
    *,
    cartridge_id: str | None = None,
    metric_name: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    cols = _table_columns(conn, "telemetry_events")
    if not cols or "payload" not in cols:
        return []
    capped = max(1, min(1000, int(limit)))
    select_cols = [
        c
        for c in ("id", "cartridge_id", "metric_name", "value", "tags", "payload", "created_at")
        if c in cols
    ]
    if not select_cols:
        return []
    has_full_cols = {"cartridge_id", "metric_name", "value"}.issubset(cols)
    clauses: list[str] = []
    params: list[Any] = []
    if has_full_cols:
        if cartridge_id:
            clauses.append("cartridge_id = ?")
            params.append(cartridge_id)
        if metric_name:
            clauses.append("metric_name = ?")
            params.append(metric_name)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT {', '.join(select_cols)} FROM telemetry_events {where} ORDER BY rowid DESC LIMIT ?"
    params.append(capped if has_full_cols else min(1000, capped * 4))
    rows = conn.execute(sql, params).fetchall()

    results: list[dict[str, Any]] = []
    for r in rows:
        row_keys = set(r.keys())
        payload_obj = _safe_json_loads(r["payload"] if "payload" in row_keys else None)
        if payload_obj is None:
            continue
        tags_obj = _safe_json_loads(r["tags"] if "tags" in row_keys else payload_obj.get("tags")) or {}
        cid = str(r["cartridge_id"] if "cartridge_id" in row_keys else payload_obj.get("cartridge_id") or "")
        mname = str(r["metric_name"] if "metric_name" in row_keys else payload_obj.get("metric_name") or "")
        raw_val = r["value"] if "value" in row_keys else payload_obj.get("value", payload_obj.get("tok_per_sec"))
        val = _safe_float(raw_val)
        if val is None:
            val = 0.0
        # Ignore negative throughput values from corrupt/hostile telemetry rows
        if (mname.lower() in _THROUGHPUT_METRICS or "tok" in mname.lower()) and val < 0.0:
            continue
        for k in ("tok_s", "tok_per_sec", "decode_tps", "decode_tok_s", "prefill_tps", "prefill_tok_s"):
            kv = _safe_float(payload_obj.get(k))
            if kv is not None and kv < 0.0:
                payload_obj[k] = 0.0
        if cartridge_id and cid != cartridge_id:
            continue
        if metric_name and mname != metric_name:
            continue
        results.append(
            scrub_telemetry_value(
                {
                    "id": str(r["id"]) if "id" in row_keys else str(payload_obj.get("id") or ""),
                    "cartridge_id": cid,
                    "metric_name": mname,
                    "value": val,
                    "tags": tags_obj if isinstance(tags_obj, dict) else {},
                    "payload": payload_obj,
                    "created_at": str(r["created_at"] if "created_at" in row_keys else payload_obj.get("created_at") or ""),
                }
            )
        )
        if len(results) >= capped:
            break
    return results


def _query_spark_telemetry_conn(
    conn: sqlite3.Connection,
    *,
    limit: int = 50,
) -> list[dict[str, Any]]:
    cols = _table_columns(conn, "spark_telemetry")
    if not cols:
        return []
    capped = max(1, min(1000, int(limit)))
    select_cols = [
        c
        for c in (
            "id",
            "node_name",
            "model_id",
            "decode_tok_s",
            "prefill_tok_s",
            "memory_used_mb",
            "payload",
            "created_at",
        )
        if c in cols
    ]
    if not select_cols:
        return []
    rows = conn.execute(
        f"SELECT {', '.join(select_cols)} FROM spark_telemetry ORDER BY rowid DESC LIMIT ?",
        (capped,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        row_keys = set(r.keys())
        payload_obj = _safe_json_loads(r["payload"] if "payload" in row_keys else None)
        if payload_obj is None:
            continue
        dec = _safe_float(r["decode_tok_s"] if "decode_tok_s" in row_keys else payload_obj.get("decode_tok_s"))
        pre = _safe_float(r["prefill_tok_s"] if "prefill_tok_s" in row_keys else payload_obj.get("prefill_tok_s"))
        mem = _safe_float(r["memory_used_mb"] if "memory_used_mb" in row_keys else payload_obj.get("memory_used_mb"))
        if (dec is not None and dec < 0.0) or (pre is not None and pre < 0.0):
            continue
        out.append(
            scrub_telemetry_value(
                {
                    "id": str(r["id"]) if "id" in row_keys else str(payload_obj.get("id") or ""),
                    "node_name": str(r["node_name"] if "node_name" in row_keys else payload_obj.get("node_name") or "local"),
                    "model_id": str(r["model_id"] if "model_id" in row_keys else payload_obj.get("model_id") or ""),
                    "decode_tok_s": max(0.0, dec or 0.0),
                    "prefill_tok_s": max(0.0, pre or 0.0),
                    "memory_used_mb": max(0.0, mem or 0.0),
                    "payload": payload_obj,
                    "created_at": str(r["created_at"] if "created_at" in row_keys else payload_obj.get("created_at") or ""),
                }
            )
        )
    return out


class TelemetryStore:
    """Single-writer SQLite `STRICT` telemetry store under `${BENTO_HOME}/telemetry/telemetry.db`."""

    def __init__(self, bento_home: str | Path | None = None) -> None:
        self.bento_home = Path(bento_home).resolve() if bento_home is not None else get_bento_home()
        self.db_path = init_telemetry_db(self.bento_home)
        self._lock = threading.Lock()
        self._write_count = 0

    def record_metric(
        self,
        cartridge_id: str,
        metric_name: str,
        value: float,
        *,
        tags: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> str:
        event_id = f"tel_{uuid.uuid4().hex[:14]}"
        now = utc_now_iso()
        clean_cid = str(scrub_telemetry_value(str(cartridge_id)))
        clean_mname = str(scrub_telemetry_value(str(metric_name)))
        safe_val = _safe_float(value)
        if safe_val is None:
            safe_val = 0.0
        clean_tags = scrub_telemetry_value(dict(tags or {}))
        clean_payload = scrub_telemetry_value(dict(payload or {}))
        clean_payload.setdefault("cartridge_id", clean_cid)
        clean_payload.setdefault("metric_name", clean_mname)
        clean_payload.setdefault("value", safe_val)
        clean_payload.setdefault("tags", clean_tags)

        with self._lock, contextlib.closing(
            open_strict_sqlite(
                self.db_path,
                synchronous="NORMAL",
                journal_size_limit=TELEMETRY_JOURNAL_SIZE_LIMIT,
            )
        ) as conn:
            conn.execute(
                """
                INSERT INTO telemetry_events (
                    id, cartridge_id, metric_name, value, tags, payload, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    clean_cid,
                    clean_mname,
                    safe_val,
                    json.dumps(clean_tags, ensure_ascii=False),
                    json.dumps(clean_payload, ensure_ascii=False),
                    now,
                ),
            )
            conn.commit()
            self._write_count += 1

        if self._write_count % 500 == 0:
            compact_telemetry_db(self.bento_home)
        return event_id

    def record_spark(
        self,
        *,
        node_name: str = "local",
        model_id: str = "",
        decode_tok_s: float = 0.0,
        prefill_tok_s: float = 0.0,
        memory_used_mb: float = 0.0,
        payload: dict[str, Any] | None = None,
    ) -> str:
        sample_id = f"spk_{uuid.uuid4().hex[:14]}"
        now = utc_now_iso()
        clean_node = str(scrub_telemetry_value(str(node_name)))
        clean_model = str(scrub_telemetry_value(str(model_id)))
        clean_payload = scrub_telemetry_value(dict(payload or {}))
        dec = max(0.0, _safe_float(decode_tok_s) or 0.0)
        pre = max(0.0, _safe_float(prefill_tok_s) or 0.0)
        mem = max(0.0, _safe_float(memory_used_mb) or 0.0)
        with self._lock, contextlib.closing(
            open_strict_sqlite(
                self.db_path,
                synchronous="NORMAL",
                journal_size_limit=TELEMETRY_JOURNAL_SIZE_LIMIT,
            )
        ) as conn:
            conn.execute(
                """
                INSERT INTO spark_telemetry (
                    id, node_name, model_id, decode_tok_s, prefill_tok_s, memory_used_mb, payload, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sample_id,
                    clean_node,
                    clean_model,
                    dec,
                    pre,
                    mem,
                    json.dumps(clean_payload, ensure_ascii=False),
                    now,
                ),
            )
            conn.commit()
        return sample_id

    def query_recent(
        self,
        *,
        cartridge_id: str | None = None,
        metric_name: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        with self._lock, contextlib.closing(open_strict_sqlite(self.db_path, synchronous="NORMAL")) as conn:
            return _query_telemetry_events_conn(
                conn,
                cartridge_id=cartridge_id,
                metric_name=metric_name,
                limit=limit,
            )

    def query_recent_spark(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock, contextlib.closing(open_strict_sqlite(self.db_path, synchronous="NORMAL")) as conn:
            return _query_spark_telemetry_conn(conn, limit=limit)


def read_live_telemetry_snapshot(
    bento_home: str | Path | None = None,
    *,
    limit: int = 50,
) -> dict[str, Any]:
    """Read `telemetry/telemetry.db` without creating/mutating missing files (schema-tolerant)."""
    home = Path(bento_home).resolve() if bento_home is not None else get_bento_home()
    db_path = home / "telemetry" / "telemetry.db"
    if not db_path.is_file():
        return {
            "bento_home": str(home),
            "db_exists": False,
            "spark_samples": [],
            "metric_events": [],
        }
    try:
        with contextlib.closing(open_strict_sqlite(db_path, synchronous="NORMAL", read_only=True)) as conn:
            spark_samples = _query_spark_telemetry_conn(conn, limit=limit)
            metric_events = _query_telemetry_events_conn(conn, limit=limit)
        return {
            "bento_home": str(home),
            "db_exists": True,
            "spark_samples": spark_samples,
            "metric_events": metric_events,
        }
    except Exception:
        return {
            "bento_home": str(home),
            "db_exists": True,
            "spark_samples": [],
            "metric_events": [],
        }


def _read_events_db_readonly(home: Path, *, limit: int = 60) -> list[dict[str, Any]]:
    db_path = home / "events.db"
    if not db_path.is_file():
        return []
    try:
        with contextlib.closing(open_strict_sqlite(db_path, synchronous="NORMAL", read_only=True)) as conn:
            cols = _table_columns(conn, "bento_events")
            if not {"topic", "payload"}.issubset(cols):
                return []
            select_cols = [c for c in ("id", "topic", "source_app", "timestamp", "payload") if c in cols]
            rows = conn.execute(
                f"SELECT {', '.join(select_cols)} FROM bento_events ORDER BY rowid DESC LIMIT ?",
                (max(1, min(500, int(limit))),),
            ).fetchall()
        events: list[dict[str, Any]] = []
        for r in rows:
            keys = set(r.keys())
            parsed = _safe_json_loads(r["payload"])
            if parsed is None:
                continue
            if "payload" in parsed and isinstance(parsed["payload"], dict):
                payload = scrub_telemetry_value(parsed["payload"])
            else:
                payload = parsed
            events.append(
                scrub_telemetry_value(
                    {
                        "id": str(r["id"] if "id" in keys else parsed.get("id") or ""),
                        "topic": str(r["topic"] if "topic" in keys else ""),
                        "source_app": str(r["source_app"] if "source_app" in keys else ""),
                        "timestamp": str(r["timestamp"] if "timestamp" in keys else ""),
                        "payload": payload,
                    }
                )
            )
        return events
    except Exception:
        return []


def _probe_bentod_json(endpoint: str, path: str, *, timeout_sec: float = 0.25) -> dict[str, Any] | None:
    url = f"{endpoint.rstrip('/')}/{path.lstrip('/')}"
    req = urllib.request.Request(url, headers={"Accept": "application/json", **auth_headers()})
    try:
        with _NO_PROXY_OPENER.open(req, timeout=timeout_sec) as resp:
            if resp.status >= 400:
                return None
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return scrub_telemetry_value(data) if isinstance(data, dict) else None
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError, OSError):
        return None


def collect_spark_dashboard_state(
    bento_home: str | Path | None = None,
    *,
    limit: int = 60,
    probe_http: bool = True,
) -> dict[str, Any]:
    """Merge live `telemetry.db`, `events.db`, and optional `bentod` probe for Spark Telemetry view."""
    home = Path(bento_home).resolve() if bento_home is not None else get_bento_home()
    snap = read_live_telemetry_snapshot(home, limit=limit)
    events = _read_events_db_readonly(home, limit=limit)

    endpoint = read_active_endpoint(home) if probe_http else None
    bentod_online = False
    if endpoint:
        health = _probe_bentod_json(endpoint, "/api/health", timeout_sec=0.25)
        bentod_online = bool(health and health.get("status") == "ok")

    decode_series: list[float] = []
    prefill_series: list[float] = []
    nodes_by_key: dict[tuple[str, str], dict[str, Any]] = {}

    def _upsert_node(
        *,
        node_name: str,
        model_id: str,
        decode_tps: float = 0.0,
        prefill_tps: float = 0.0,
        memory_used_mb: float = 0.0,
        vram_pressure: float = 0.0,
        status: str = "online",
        source_app: str = "",
        timestamp: str = "",
    ) -> None:
        key = (node_name or "local", model_id or "—")
        cur = nodes_by_key.get(key)
        if cur is None:
            cur = {
                "id": f"{key[0]}::{key[1]}",
                "name": key[0],
                "model_id": key[1],
                "status": status,
                "decode_tok_s": 0.0,
                "prefill_tok_s": 0.0,
                "memory_used_mb": 0.0,
                "vram_pressure": 0.0,
                "source_app": source_app,
                "timestamp": timestamp,
            }
            nodes_by_key[key] = cur
        if decode_tps > 0.0:
            cur["decode_tok_s"] = decode_tps
        if prefill_tps > 0.0:
            cur["prefill_tok_s"] = prefill_tps
        if memory_used_mb > 0.0:
            cur["memory_used_mb"] = memory_used_mb
        if vram_pressure > 0.0:
            cur["vram_pressure"] = vram_pressure
        if status and (status != "online" or cur["status"] == "online"):
            cur["status"] = status
        if source_app:
            cur["source_app"] = source_app
        if timestamp:
            cur["timestamp"] = timestamp

    # 1. Chronological Spark samples (newest-first from DB -> reverse)
    for sp in reversed(snap["spark_samples"]):
        dec = _safe_float(sp.get("decode_tok_s")) or 0.0
        pre = _safe_float(sp.get("prefill_tok_s")) or 0.0
        mem = _safe_float(sp.get("memory_used_mb")) or 0.0
        if dec >= 0.0 and dec > 0.0:
            decode_series.append(dec)
        if pre >= 0.0 and pre > 0.0:
            prefill_series.append(pre)
        _upsert_node(
            node_name=str(sp.get("node_name") or "local"),
            model_id=str(sp.get("model_id") or "—"),
            decode_tps=dec,
            prefill_tps=pre,
            memory_used_mb=mem,
            status="online",
            timestamp=str(sp.get("created_at") or ""),
        )

    # 2. Telemetry metric events (chronological)
    for ev in reversed(snap["metric_events"]):
        mname = str(ev.get("metric_name") or "").lower()
        val = _safe_float(ev.get("value"))
        if val is None or val < 0.0:
            continue
        tags = ev.get("tags") if isinstance(ev.get("tags"), dict) else {}
        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        node = str(tags.get("node") or tags.get("node_id") or payload.get("node_name") or ev.get("cartridge_id") or "local")
        model = str(tags.get("model") or tags.get("model_id") or payload.get("model") or ev.get("cartridge_id") or "—")
        if mname in ("tok_per_sec", "tok_s", "tokens_per_sec", "decode_tps", "decode_tok_s"):
            if val > 0.0:
                decode_series.append(val)
            _upsert_node(
                node_name=node,
                model_id=model,
                decode_tps=val,
                source_app=str(ev.get("cartridge_id") or ""),
                timestamp=str(ev.get("created_at") or ""),
            )
        elif mname in ("prefill_tps", "prefill_tok_s"):
            if val > 0.0:
                prefill_series.append(val)
            _upsert_node(
                node_name=node,
                model_id=model,
                prefill_tps=val,
                source_app=str(ev.get("cartridge_id") or ""),
                timestamp=str(ev.get("created_at") or ""),
            )
        elif mname in ("vram_pressure", "memory_used_mb"):
            pressure = val if mname == "vram_pressure" else 0.0
            mem_mb = val if mname == "memory_used_mb" else 0.0
            _upsert_node(
                node_name=node,
                model_id=model,
                memory_used_mb=mem_mb,
                vram_pressure=pressure,
                status="warning" if pressure >= 0.85 else "online",
                source_app=str(ev.get("cartridge_id") or ""),
                timestamp=str(ev.get("created_at") or ""),
            )

    # 3. Event bus (`benchmark.recorded`, `inference.completed*`, `cluster.*`, `vm.memory_reclaimed`)
    for be in reversed(events):
        topic = str(be.get("topic") or "").lower()
        p = be.get("payload") if isinstance(be.get("payload"), dict) else {}
        if not (
            topic.startswith("benchmark.")
            or topic.startswith("inference.completed")
            or topic.startswith("cluster.")
            or topic == "vm.memory_reclaimed"
        ):
            continue
        node = str(
            p.get("node_id")
            or p.get("node_name")
            or p.get("node")
            or p.get("target")
            or be.get("source_app")
            or "local"
        )
        model = str(p.get("model") or p.get("model_id") or be.get("source_app") or "—")
        dec = _safe_float(p.get("decode_tps") or p.get("decode_tok_s") or p.get("tok_per_sec") or p.get("tok_s")) or 0.0
        pre = _safe_float(p.get("prefill_tps") or p.get("prefill_tok_s")) or 0.0
        mem = _safe_float(p.get("memory_used_mb")) or 0.0
        pressure = _safe_float(p.get("vram_pressure")) or 0.0
        if dec < 0.0:
            dec = 0.0
        if pre < 0.0:
            pre = 0.0
        if dec > 0.0:
            decode_series.append(dec)
        if pre > 0.0:
            prefill_series.append(pre)
        status = "warning" if ("busy" in topic or pressure >= 0.85) else "online"
        _upsert_node(
            node_name=node,
            model_id=model,
            decode_tps=dec,
            prefill_tps=pre,
            memory_used_mb=mem,
            vram_pressure=pressure,
            status=status,
            source_app=str(be.get("source_app") or ""),
            timestamp=str(be.get("timestamp") or ""),
        )

    nodes: list[dict[str, Any]] = []
    for item in nodes_by_key.values():
        dec = _safe_float(item["decode_tok_s"]) or 0.0
        pre = _safe_float(item["prefill_tok_s"]) or 0.0
        item["decode_fmt"] = format_tps(dec) if dec > 0.0 else (f"{item['vram_pressure']*100:.0f}% vram" if item["vram_pressure"] > 0 else "0.0")
        item["prefill_fmt"] = format_tps(pre) if pre > 0.0 else "0.0"
        nodes.append(scrub_telemetry_value(item))

    peak_vram_pressure = max((_safe_float(n.get("vram_pressure")) or 0.0 for n in nodes), default=0.0)
    return scrub_telemetry_value(
        {
            "bento_home": str(home),
            "bentod_online": bentod_online,
            "endpoint": endpoint,
            "decode_series": decode_series[-limit:],
            "prefill_series": prefill_series[-limit:],
            "nodes": nodes,
            "latest_decode": decode_series[-1] if decode_series else 0.0,
            "latest_prefill": prefill_series[-1] if prefill_series else 0.0,
            "peak_vram_pressure": peak_vram_pressure,
            "recent_events": events[:25],
        }
    )


def record_spark_telemetry(
    *,
    bento_home: str | Path | None = None,
    node_name: str = "local",
    model_id: str = "",
    decode_tok_s: float = 0.0,
    prefill_tok_s: float = 0.0,
    memory_used_mb: float = 0.0,
    payload: dict[str, Any] | None = None,
) -> str:
    """Record a Spark throughput/VRAM telemetry sample in `telemetry/telemetry.db`."""
    store = TelemetryStore(bento_home=bento_home)
    return store.record_spark(
        node_name=node_name,
        model_id=model_id,
        decode_tok_s=decode_tok_s,
        prefill_tok_s=prefill_tok_s,
        memory_used_mb=memory_used_mb,
        payload=payload,
    )


def record_telemetry_sample(
    *,
    bento_home: str | Path | None = None,
    cartridge_id: str = "bentod",
    metric_name: str = "sample",
    value: float = 0.0,
    tags: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None,
) -> str:
    """Record a generic metric sample into `telemetry/telemetry.db`."""
    store = TelemetryStore(bento_home=bento_home)
    return store.record_metric(
        cartridge_id=cartridge_id,
        metric_name=metric_name,
        value=value,
        tags=tags,
        payload=payload,
    )


__all__ = [
    "TelemetryStore",
    "collect_spark_dashboard_state",
    "format_tps",
    "read_live_telemetry_snapshot",
    "record_spark_telemetry",
    "record_telemetry_sample",
    "scrub_telemetry_value",
]
