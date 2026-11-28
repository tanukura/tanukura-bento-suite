"""Inter-app communication for Tanukura Bento: typed HTTP RPC client + SQLite WAL local event bus."""

from __future__ import annotations

import fnmatch
import sqlite3
import threading
from pathlib import Path
from typing import Any

import httpx

from tanukura_bento.auth import auth_headers
from tanukura_bento.manifest import BentoEvent, get_bento_home
from tanukura_bento.registry import BentoRegistry


class BentoClient:
    """Lightweight HTTP client for calling sibling Bento apps by app_id via local discovery."""

    def __init__(self, registry: BentoRegistry | None = None, timeout: float = 10.0) -> None:
        self.registry = registry or BentoRegistry()
        self.timeout = timeout

    def resolve_url(self, app_id: str) -> str:
        manifest = self.registry.get(app_id)
        if manifest is None:
            raise LookupError(f"Bento app '{app_id}' is not registered in {self.registry.path}")
        return manifest.base_url.rstrip("/")

    def request(
        self,
        app_id: str,
        method: str,
        path: str,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        base = self.resolve_url(app_id)
        url = f"{base}/{path.lstrip('/')}"
        with httpx.Client(timeout=self.timeout) as client:
            resp = client.request(
                method.upper(), url, json=json_body, params=params, headers=auth_headers()
            )
            resp.raise_for_status()
            if resp.headers.get("content-type", "").startswith("application/json"):
                return resp.json()
            return resp.text

    def get(self, app_id: str, path: str, params: dict[str, Any] | None = None) -> Any:
        return self.request(app_id, "GET", path, params=params)

    def post(self, app_id: str, path: str, json_body: dict[str, Any] | None = None) -> Any:
        return self.request(app_id, "POST", path, json_body=json_body)


class BentoEventBus:
    """Durable SQLite WAL local event log with optional best-effort HTTP push to subscribed Bento peers.

    The log is **append-only**: ``bento_events`` carries ``BEFORE UPDATE`` and
    ``BEFORE DELETE`` triggers that ``RAISE(ABORT)``. ``v0.0.1`` pruned the tail
    of the table on every publish (``DELETE ... LIMIT 5000``), which silently
    destroyed audit history and could delete rows a reader had just been handed
    a ``seq`` for. Retention now belongs to the Horizon 2 ``.jsonl.zst`` segment
    sealer (Playbook 02 §5), not to the write path.
    """

    def __init__(
        self,
        db_path: str | Path | None = None,
        registry: BentoRegistry | None = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path else (get_bento_home() / "events.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.registry = registry or BentoRegistry()
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=20.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bento_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT UNIQUE NOT NULL,
                    topic TEXT NOT NULL,
                    source_app TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    payload TEXT NOT NULL
                )
                """
            )
            # Append-only ledger: content is immutable once written. Any attempt
            # to prune or rewrite history aborts deterministically at the DB
            # layer rather than relying on application discipline.
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS bento_events_immutable_update
                BEFORE UPDATE ON bento_events
                BEGIN
                    SELECT RAISE(ABORT, 'immutable ledger: bento_events is append-only');
                END
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS bento_events_immutable_delete
                BEFORE DELETE ON bento_events
                BEGIN
                    SELECT RAISE(ABORT, 'immutable ledger: bento_events is append-only');
                END
                """
            )

    def publish(
        self,
        topic: str,
        source_app: str,
        payload: dict[str, Any] | None = None,
        correlation_id: str = "",
        push_to_peers: bool = True,
        async_push: bool = False,
    ) -> BentoEvent:
        """Persist an event to the shared WAL bus and optionally push to subscribed running peers."""
        evt = BentoEvent(
            topic=topic,
            source_app=source_app,
            payload=payload or {},
            correlation_id=correlation_id,
        )
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO bento_events(id, topic, source_app, timestamp, payload) VALUES(?, ?, ?, ?, ?)",
                (evt.id, evt.topic, evt.source_app, evt.timestamp, evt.model_dump_json()),
            )

        if push_to_peers:
            if async_push:
                threading.Thread(
                    target=self._push_event,
                    args=(evt,),
                    name=f"bento-push-{evt.topic}",
                    daemon=True,
                ).start()
            else:
                self._push_event(evt)
        return evt

    def _push_event(self, evt: BentoEvent) -> int:
        delivered = 0
        peers = self.registry.list_registered(prune_dead_pids=False)
        targets = [
            p
            for p in peers
            if p.app_id != evt.source_app
            and any(fnmatch.fnmatch(evt.topic, pattern) for pattern in p.event_subscriptions)
        ]
        if not targets:
            return 0
        with httpx.Client(timeout=1.5) as client:
            for peer in targets:
                try:
                    r = client.post(
                        f"{peer.base_url.rstrip('/')}/api/bento/events",
                        json=evt.model_dump(),
                        headers=auth_headers(),
                    )
                    if r.status_code < 300:
                        delivered += 1
                except Exception:
                    continue
        return delivered

    def list_events(
        self,
        since_seq: int = 0,
        topic_pattern: str = "*",
        source_app: str = "",
        limit: int = 100,
    ) -> tuple[list[BentoEvent], int]:
        """Read events after `since_seq`, returning `(events, latest_seq)`."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT seq, payload FROM bento_events WHERE seq > ? ORDER BY seq ASC LIMIT ?",
                (since_seq, max(1, min(1000, limit))),
            ).fetchall()
        events: list[BentoEvent] = []
        last_seq = since_seq
        for r in rows:
            last_seq = max(last_seq, int(r["seq"]))
            evt = BentoEvent.model_validate_json(r["payload"])
            if source_app and evt.source_app != source_app:
                continue
            if topic_pattern != "*" and not fnmatch.fnmatch(evt.topic, topic_pattern):
                continue
            events.append(evt)
        return events, last_seq
