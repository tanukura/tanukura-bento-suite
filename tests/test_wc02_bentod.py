"""Unit & integration tests for M3.2 / WC-02 (`bentod`, `DUR-01..03/08`, `tanukura-wire/v1`, 6 STRICT stores, proxy)."""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from tanukura_bento import auth, get_bento_token
from tanukura_bento.cli import app as cli_app
from tanukura_bento.gateway.app import create_gateway_app
from tanukura_bento.governance import BentoHubStore
from tanukura_bento.manifest import BentoAppManifest
from tanukura_bento.registry import BentoRegistry
from tanukura_bento.storage.atomic import atomic_write_bytes, atomic_write_text
from tanukura_bento.storage.sqlite_kit import (
    BENTO_ERR_STORAGE_EXHAUSTED,
    DISK_CRITICAL_FREE_BYTES,
    DISK_WARN_FREE_BYTES,
    append_host_lifecycle_receipt,
    check_disk_watermarks,
    checkpoint_host_wals,
    create_hub_backup,
    get_cartridge_data_dir,
    initialize_host_stores,
    open_strict_sqlite,
    sync_workspace_knowledge,
    verify_backup,
)
from tanukura_bento.supervisor.breaker import (
    BentodSupervisor,
    CartridgeCircuitBreaker,
    CartridgeSupervisor,
    CircuitState,
    PoisonPillTracker,
)
from tanukura_bento.supervisor.recover import get_process_create_time_ns, run_recovery
from tanukura_bento.supervisor.runner import ContainedWorkerHandle
from tanukura_bento.telemetry import TelemetryStore, record_spark_telemetry
from tanukura_bento.wire.framer import MAX_FRAME_BYTES, WireFramer, WireProtocolError, encode_wire_frame
from tanukura_bento.wire.handshake import build_initialize_request, build_initialized_notification
from tanukura_bento.wire.rpc import WireRouter, make_cancel_notification
from tanukura_bento.wire.transports import (
    named_pipe_name,
    prepare_http_loopback_bootstrap,
    spiffe_svid_uri,
    uds_socket_path,
)
from tanukura_spec.schemas import compute_contract_digests
from tanukura_spec.wire import BentoContextMetadata

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "tanukura_bento"


def _make_bento_meta(**overrides: Any) -> dict[str, Any]:
    base = BentoContextMetadata(
        tenant_id="tnt_test",
        workspace_id="ws_test",
        workflow_run_id="run_test_1",
    ).model_dump(mode="json")
    base.update(overrides)
    return base


def test_wc02_six_strict_stores_pragmas_triggers_and_migration(tmp_path: Path) -> None:
    bento_home = tmp_path / "bento_home"
    workspace = tmp_path / "workspace"
    kdir = workspace / "knowledge"
    kdir.mkdir(parents=True)
    (kdir / "ADR-001_test.md").write_text("# ADR-001: Keep WAL Safe\nAlways enable WAL.\n", encoding="utf-8")

    # Pre-create a legacy non-STRICT hub.db to verify automatic in-place STRICT migration
    legacy_hub = bento_home / "control" / "hub.db"
    legacy_hub.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(legacy_hub)) as conn:
        conn.execute("CREATE TABLE risks (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        conn.execute(
            "INSERT INTO risks VALUES (?, ?)",
            ("RISK-LEGACY", json.dumps({"id": "RISK-LEGACY", "title": "Legacy Risk"})),
        )
        conn.commit()

    stores = initialize_host_stores(bento_home, workspace_dir=workspace)
    assert Path(stores["hub_db"]).is_file()
    assert Path(stores["receipts_segments_dir"]).is_dir()

    for key in ("runtime_registry_db", "telemetry_db", "receipts_db", "hub_db"):
        db_path = Path(stores[key])
        assert db_path.is_file()
        with open_strict_sqlite(db_path) as conn:
            tables = [r for r in conn.execute("PRAGMA table_list").fetchall() if not str(r[1]).startswith("sqlite_")]
            assert tables
            for tbl in tables:
                assert tbl[5] == 1, f"{db_path.name}.{tbl[1]} is not STRICT"
            assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
            assert int(conn.execute("PRAGMA foreign_keys").fetchone()[0]) == 1
            assert int(conn.execute("PRAGMA trusted_schema").fetchone()[0]) == 0
            assert int(conn.execute("PRAGMA cell_size_check").fetchone()[0]) == 1
            assert int(conn.execute("PRAGMA mmap_size").fetchone()[0]) == 0

    # Verify legacy row survived migration
    with open_strict_sqlite(legacy_hub, synchronous="FULL") as conn:
        row = conn.execute("SELECT payload FROM risks WHERE id='RISK-LEGACY'").fetchone()
        assert row is not None
        assert "Legacy Risk" in row["payload"]

    # Verify runtime_registry.db accepts both E2E column variants & rejects non-int pid via STRICT
    with open_strict_sqlite(stores["runtime_registry_db"]) as conn:
        conn.execute(
            "INSERT INTO workers (worker_id, cartridge_id, pid, process_create_time_ns, status) VALUES (?, ?, ?, ?, ?)",
            ("wrk_1", "model-mapper", 1234, 999999, "running"),
        )
        conn.execute(
            "INSERT INTO workers (cartridge_id, pid, create_time_ns, transport_uri, status) VALUES (?, ?, ?, ?, ?)",
            ("pr-proctor", 5678, 888888, "stdio://pr", "RUNNING"),
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO workers (worker_id, pid, status) VALUES (?, ?, ?)",
                ("wrk_bad", "not-an-int", "running"),
            )

    # Verify receipts.db BEFORE UPDATE / BEFORE DELETE immutability triggers
    rcpt_id = append_host_lifecycle_receipt(bento_home, "host.booted.v1", {"boot_epoch": 1})
    assert rcpt_id.startswith("rcpt_")
    with open_strict_sqlite(stores["receipts_db"], synchronous="EXTRA") as conn:
        with pytest.raises(sqlite3.IntegrityError, match="immutable ledger"):
            conn.execute("DELETE FROM receipts")
        with pytest.raises(sqlite3.IntegrityError, match="immutable ledger"):
            conn.execute("UPDATE receipts SET status = 'TAMPERED'")

    # Verify cartridge data dir traversal guard & knowledge sync
    data_dir = get_cartridge_data_dir(bento_home, "chroma-canon")
    assert data_dir.is_dir()
    with pytest.raises(ValueError):
        get_cartridge_data_dir(bento_home, "../escape")
    assert sync_workspace_knowledge(bento_home, workspace) >= 1


def test_wc02_dur01_lock_contention_and_boot_epoch(tmp_path: Path) -> None:
    bento_home = tmp_path / "bento_home"
    sup1 = BentodSupervisor(bento_home=bento_home, host="127.0.0.1", port=8760)
    epoch1 = sup1.acquire_lock()
    try:
        endpoint_file = bento_home / "state" / "gateway.endpoint"
        assert "127.0.0.1:8760" in endpoint_file.read_text(encoding="utf-8")

        sup2 = BentodSupervisor(bento_home=bento_home, host="127.0.0.1", port=8769)
        with pytest.raises((OSError, RuntimeError)):
            sup2.acquire_lock()

        with open_strict_sqlite(bento_home / "control" / "hub.db", synchronous="FULL") as conn:
            assert int(conn.execute("SELECT MAX(boot_epoch) FROM host_epochs").fetchone()[0]) == epoch1
            assert int(conn.execute("SELECT value FROM metadata WHERE key='boot_epoch'").fetchone()[0]) == epoch1
    finally:
        sup1.release_lock()

    sup3 = BentodSupervisor(bento_home=bento_home, host="127.0.0.1", port=8760)
    epoch2 = sup3.acquire_lock()
    try:
        assert epoch2 == epoch1 + 1
    finally:
        sup3.release_lock()


def test_wc02_dur02_recovery_sweeps_debris_and_protects_reused_pids(tmp_path: Path) -> None:
    bento_home = tmp_path / "bento_home"
    state_dir = bento_home / "state"
    state_dir.mkdir(parents=True)
    stale_tmp = state_dir / "orphan.tmp"
    stale_sock = state_dir / "workers" / "stale.sock"
    stale_sock.parent.mkdir(parents=True)
    stale_tmp.write_text("junk", encoding="utf-8")
    stale_sock.write_text("", encoding="utf-8")
    wt_dir = bento_home / ".scratch" / "wt-orphan"
    wt_dir.mkdir(parents=True)

    benign = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        actual_ns = get_process_create_time_ns(benign.pid)
        assert actual_ns is not None and actual_ns > 0

        initialize_host_stores(bento_home)
        with open_strict_sqlite(state_dir / "runtime_registry.db") as conn:
            conn.execute(
                "INSERT INTO workers (worker_id, cartridge_id, pid, process_create_time_ns, status) VALUES (?, ?, ?, ?, ?)",
                ("wrk_reused", "model-mapper", benign.pid, 123456789, "running"),
            )
            conn.commit()

        summary = run_recovery(bento_home)
        assert summary["recovered"] is True
        assert not stale_tmp.exists()
        assert not stale_sock.exists()
        assert not wt_dir.exists()
        assert benign.poll() is None
        assert len(summary["spared_pid_reuse"]) == 1
        assert summary["quick_check"]["hub"] == "ok"
        assert summary["quick_check"]["receipts"] == "ok"

        # Idempotent second run
        summary2 = run_recovery(bento_home)
        assert summary2["ok"] is True
    finally:
        benign.kill()
        benign.wait(timeout=5.0)


def test_wc02_dur03_watermarks_and_dur08_backup_tamper_detection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bento_home = tmp_path / "bento_home"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))
    initialize_host_stores(bento_home)

    tel = TelemetryStore(bento_home)
    tel.record_metric(
        "model-mapper",
        "latency_ms",
        12.5,
        tags={"api_key": "super-secret-val", "env": "dev"},
        payload={"auth_token": "should-redact", "ok": True},
    )
    rows = tel.query_recent(cartridge_id="model-mapper")
    assert len(rows) == 1
    assert rows[0]["tags"]["api_key"] == "[REDACTED]"
    assert rows[0]["payload"]["auth_token"] == "[REDACTED]"

    spk_id = record_spark_telemetry(
        bento_home=bento_home,
        node_name="spark-1",
        model_id="qwen-32b",
        decode_tok_s=44.2,
        prefill_tok_s=310.0,
        memory_used_mb=18500.0,
    )
    assert spk_id.startswith("spk_")

    warn_res = check_disk_watermarks(bento_home, free_bytes_override=DISK_WARN_FREE_BYTES - 1)
    assert warn_res["status"] == "WARN" and warn_res["compacted"] is True

    crit_res = check_disk_watermarks(bento_home, free_bytes_override=DISK_CRITICAL_FREE_BYTES - 1)
    assert crit_res["status"] == "CRITICAL"
    assert crit_res["error_code"] == BENTO_ERR_STORAGE_EXHAUSTED

    ckpts = checkpoint_host_wals(bento_home, mode="PASSIVE")
    assert "hub" in ckpts

    runner = CliRunner()
    created = runner.invoke(cli_app, ["backup", "create", "--json"])
    assert created.exit_code == 0, created.stdout
    backup_info = json.loads(created.stdout)
    backup_path = Path(backup_info["backup_path"])
    assert backup_path.is_file()

    verified = runner.invoke(cli_app, ["backup", "verify", "--path", str(backup_path), "--json"])
    assert verified.exit_code == 0, verified.stdout
    assert json.loads(verified.stdout)["verified"] is True

    # Corrupt backup file -> verify_backup & CLI fail and log RISK-BACKUP-CORRUPT
    raw_bytes = bytearray(backup_path.read_bytes())
    raw_bytes[0 : min(32, len(raw_bytes))] = b"CORRUPTED_HEADER_BYTES_123456789"[: min(32, len(raw_bytes))]
    atomic_write_bytes(backup_path, bytes(raw_bytes))

    bad = runner.invoke(cli_app, ["backup", "verify", "--path", str(backup_path), "--json"])
    assert bad.exit_code != 0
    bad_json = json.loads(bad.stdout)
    assert bad_json["verified"] is False
    assert bad_json["risk_id"] == "RISK-BACKUP-CORRUPT"

    hub_store = BentoHubStore(db_path=bento_home / "control" / "hub.db")
    assert any(r.id == "RISK-BACKUP-CORRUPT" for r in hub_store.list_risks())


def test_wc02_wire_v1_framer_supervisor_and_echo_worker(tmp_path: Path) -> None:
    bento_home = tmp_path / "bento_home"
    framer = WireFramer()
    with pytest.raises(WireProtocolError) as exc_leak:
        framer.feed(b"hello stdout leak\n")
    assert exc_leak.value.code == -32090

    over_hdr = f"Content-Length: {MAX_FRAME_BYTES + 1}\r\n\r\n".encode("ascii")
    with pytest.raises(WireProtocolError) as exc_over:
        framer.feed(over_hdr + b"{}")
    assert exc_over.value.code == -32090

    router = WireRouter(bento_home=bento_home)
    with pytest.raises(WireProtocolError) as exc_r:
        router.feed_raw_bytes(b"print('oops')\n")
    assert exc_r.value.code == -32090

    sup = BentodSupervisor(bento_home=bento_home, max_queue_depth=1, poison_threshold=2)
    missing_bento = sup.dispatch_wire_message({"jsonrpc": "2.0", "id": 1, "method": "echo.ping", "params": {}})
    assert missing_bento["error"]["code"] in (-32602, -32090)

    with pytest.raises(WireProtocolError) as exc_cap:
        sup.verify_initialize_result(
            cartridge_id="model-mapper",
            expected_capabilities=["tanukura.vault.v1"],
            expected_schema_sha256="a" * 64,
            init_result={
                "cartridge_id": "model-mapper",
                "version": "0.1.0",
                "pid": os.getpid(),
                "selected_wire_version": "1.0",
                "provided_capabilities": ["tanukura.drift.v1"],
                "schema_sha256": "b" * 64,
            },
        )
    assert exc_cap.value.code == -32002

    # Idempotency dedup & backpressure & poison pill
    idem_req = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tanukura.vault.v1/list",
        "params": {"ok": True},
        "_bento": _make_bento_meta(idempotency_key="idem_unique_1"),
    }
    r1 = sup.dispatch_wire_message(idem_req, cartridge_id="model-mapper")
    r2 = sup.dispatch_wire_message({**idem_req, "id": 3}, cartridge_id="model-mapper")
    assert r1["result"]["timestamp"] == r2["result"]["timestamp"]

    sup.reserve_queue_slot("model-mapper")
    try:
        shed = sup.dispatch_wire_message(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tanukura.vault.v1/list",
                "params": {},
                "_bento": _make_bento_meta(),
            },
            cartridge_id="model-mapper",
        )
        assert shed["error"]["code"] == -32008
    finally:
        sup.release_queue_slot("model-mapper")

    bad_params = {"corrupt": True}
    bad_hash = hashlib.sha256(json.dumps(bad_params, sort_keys=True).encode("utf-8")).hexdigest()
    sup.record_worker_crash("model-mapper", input_sha256=bad_hash)
    sup.record_worker_crash("model-mapper", input_sha256=bad_hash)
    q_resp = sup.dispatch_wire_message(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tanukura.vault.v1/verify",
            "params": bad_params,
            "_bento": _make_bento_meta(),
        },
        cartridge_id="model-mapper",
    )
    assert q_resp["error"]["code"] == -32091

    # Transport helpers
    assert "echo-worker.sock" in str(uds_socket_path(bento_home, "echo-worker"))
    assert named_pipe_name("echo-worker").startswith(r"\\.\pipe\tanukura-bento-")
    assert b"http_loopback" in prepare_http_loopback_bootstrap(auth_token="tok")
    assert spiffe_svid_uri("echo-worker") == "spiffe://tanukura.local/cartridge/echo-worker"

    # Live echo_worker subprocess: 3-step handshake, ping, stream, <=250ms cancel
    handle = ContainedWorkerHandle(
        "echo-worker",
        [sys.executable, "-m", "tanukura_bento.wire.echo_worker"],
    )
    handle.start()
    try:
        assert handle.proc is not None and handle.proc.stdin is not None and handle.proc.stdout is not None
        out_framer = WireFramer()

        def _recv_one() -> dict[str, Any]:
            assert handle.proc is not None and handle.proc.stdout is not None
            while True:
                chunk = os.read(handle.proc.stdout.fileno(), 65536)
                assert chunk, "echo_worker EOF"
                msgs = out_framer.feed(chunk)
                if msgs:
                    return msgs[0]

        handle.proc.stdin.write(encode_wire_frame(build_initialize_request(req_id=1)))
        handle.proc.stdin.flush()
        init_resp = _recv_one()
        assert init_resp["result"]["cartridge_id"] == "echo-worker"
        expected_vault_sha = compute_contract_digests()["vault_port"]
        assert len(expected_vault_sha) == 64
        assert init_resp["result"]["schema_sha256s"]["tanukura.vault.v1"] == expected_vault_sha
        sup.verify_initialize_result(
            cartridge_id="echo-worker",
            expected_capabilities=["tanukura.vault.v1"],
            expected_schema_sha256s={"tanukura.vault.v1": expected_vault_sha},
            init_result=init_resp["result"],
        )

        handle.proc.stdin.write(encode_wire_frame(build_initialized_notification()))
        handle.proc.stdin.write(
            encode_wire_frame(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "bento.worker.ping",
                    "params": {},
                    "_bento": _make_bento_meta(),
                }
            )
        )
        handle.proc.stdin.flush()
        ping_resp = _recv_one()
        assert ping_resp["result"]["status"] in ("HEALTHY", "BUSY")

        handle.proc.stdin.write(
            encode_wire_frame(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "echo.stream",
                    "params": {"chunks": 2, "text": "狸"},
                    "_bento": _make_bento_meta(stream=True),
                }
            )
        )
        handle.proc.stdin.flush()
        stream_msgs: list[dict[str, Any]] = []
        while len(stream_msgs) < 3:
            chunk = os.read(handle.proc.stdout.fileno(), 65536)
            assert chunk
            stream_msgs.extend(out_framer.feed(chunk))
        assert stream_msgs[0]["method"] == "bento.stream.chunk"
        assert stream_msgs[2]["result"]["chunks"] == 2

        handle.proc.stdin.write(
            encode_wire_frame(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "echo.sleep",
                    "params": {"seconds": 10.0},
                    "_bento": _make_bento_meta(),
                }
            )
        )
        handle.proc.stdin.flush()
        time.sleep(0.02)
        t0 = time.perf_counter()
        handle.proc.stdin.write(encode_wire_frame(make_cancel_notification(4, reason="CLIENT_CANCEL")))
        handle.proc.stdin.flush()
        cancel_resp = _recv_one()
        elapsed = time.perf_counter() - t0
        assert "error" in cancel_resp
        assert elapsed <= 0.25
    finally:
        handle.terminate_tree()


def test_wc02_circuit_breaker_and_cartridge_supervisor(tmp_path: Path) -> None:
    brk = CartridgeCircuitBreaker(max_errors_per_minute=2, cooldown_seconds=0.05, has_fallback=False)
    assert brk.allow_request(now=100.0) is True
    brk.record_error(now=100.1)
    assert brk.record_error(now=100.2) == CircuitState.OPEN
    assert brk.allow_request(now=100.25) is False
    assert brk.allow_request(now=100.3) is True
    assert brk.state == CircuitState.HALF_OPEN
    brk.record_success()
    brk.record_success()
    assert brk.record_success() == CircuitState.CLOSED

    tracker = PoisonPillTracker(bento_home=tmp_path, poison_threshold=2)
    h = hashlib.sha256(b"poison").hexdigest()
    tracker.record_crash(cartridge_id="model-mapper", input_sha256=h)
    assert not tracker.is_quarantined(cartridge_id="model-mapper", input_sha256=h)
    tracker.record_crash(cartridge_id="model-mapper", input_sha256=h)
    assert tracker.is_quarantined(cartridge_id="model-mapper", input_sha256=h)

    csup = CartridgeSupervisor(bento_home=tmp_path, max_queue_depth=1, poison_threshold=2)
    assert csup.check_admit("chroma-canon", active_depth=0)["allowed"] is True
    assert csup.check_admit("chroma-canon", active_depth=1)["error"]["code"] == -32008


def test_wc02_gateway_strangler_proxy_and_ap_sec_002(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sec_path = Path(__file__).with_name("test_ap_sec_002.py")
    spec = importlib.util.spec_from_file_location("test_ap_sec_002", sec_path)
    assert spec is not None and spec.loader is not None
    sec_mod = importlib.util.module_from_spec(spec)
    sys.modules["test_ap_sec_002"] = sec_mod
    spec.loader.exec_module(sec_mod)
    analyze_fastapi_security = sec_mod.analyze_fastapi_security

    bento_home = tmp_path / "bento_home"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))
    monkeypatch.delenv("BENTO_TOKEN", raising=False)
    auth._cache.clear()
    tok = get_bento_token()

    app = create_gateway_app(bento_home=bento_home, host="127.0.0.1", port=8760, register_bento=False)
    client = TestClient(app, base_url="http://127.0.0.1:8760")

    assert (bento_home / "registry.json").is_file()
    assert client.get("/c/chroma-canon/health", headers={"X-Bento-Token": tok}).status_code == 200
    assert client.get("/c/pr-proctor/api/health", headers={"X-Bento-Token": tok}).json()["app"] == "pr-proctor"
    assert client.get("/c/pr-proctor/api/health").status_code == 403
    assert client.post("/c/chroma-canon/invoke", json={"a": 1}).status_code == 403
    assert client.get("/c/chroma-canon/health", headers={"X-Bento-Token": tok, "Host": "evil.example"}).status_code == 403
    assert client.get("/c/unknown-xyz/health", headers={"X-Bento-Token": tok}).status_code == 404
    assert client.post("/c/chroma-canon/invoke", headers={"X-Bento-Token": tok}, json={"a": 1}).status_code == 503

    # Upstream peer forwarding via BentoRegistry
    upstream_app = FastAPI()

    @upstream_app.get("/api/ping")
    def up_ping() -> dict[str, Any]:
        return {"pong": True, "source": "upstream"}

    with TestClient(upstream_app) as _:
        reg = BentoRegistry(registry_path=bento_home / "registry.json")
        reg.register(
            BentoAppManifest(
                app_id="model-mapper",
                name="Model Mapper",
                base_url="http://127.0.0.1:59999",
                port=59999,
            )
        )
        # Unreachable registered HTTP peer returns 502 on non-health route
        assert client.get("/c/model-mapper/api/models", headers={"X-Bento-Token": tok}).status_code == 502

    # AST security verification on gateway/app.py, gateway/proxy.py, hub_api.py
    for rel, req_mw in (
        ("gateway/app.py", True),
        ("gateway/proxy.py", False),
        ("hub_api.py", True),
    ):
        src_file = SRC_ROOT / rel
        violations = analyze_fastapi_security(
            src_file.read_text(encoding="utf-8"),
            filename=rel,
            require_host_pin_and_cors=req_mw,
        )
        assert violations == [], f"AP-SEC-002 violations in {rel}: {violations}"


def test_wc02_playbook06_import_boundaries_and_no_e2e_imports() -> None:
    def _imports_in(path: Path) -> set[str]:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        mods: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    mods.update(alias.name.split("."))
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.update(node.module.split("."))
        return mods

    # 1. storage/sqlite_kit.py must not import gateway, supervisor, policy, hub_api
    assert _imports_in(SRC_ROOT / "storage" / "sqlite_kit.py").isdisjoint(
        {"gateway", "supervisor", "policy", "hub_api", "fastapi"}
    )

    # 2. wire/ must not import hub_api, governance, fastapi, starlette, httpx, uvicorn
    for wf in (SRC_ROOT / "wire").glob("*.py"):
        assert _imports_in(wf).isdisjoint(
            {"hub_api", "governance", "fastapi", "starlette", "httpx", "uvicorn"}
        ), f"Boundary violation in {wf.name}"

    # 3. supervisor/ must not open receipts.db or telemetry.db directly
    for sf in (SRC_ROOT / "supervisor").glob("*.py"):
        text = sf.read_text(encoding="utf-8")
        assert "receipts.db" not in text, f"Direct receipts.db reference in {sf.name}"
        assert "telemetry.db" not in text, f"Direct telemetry.db reference in {sf.name}"

    # 4. Zero e2e_suite imports anywhere in src/tanukura_bento/
    for pyf in SRC_ROOT.rglob("*.py"):
        assert "e2e_suite" not in _imports_in(pyf), f"e2e_suite imported in {pyf}"


def test_wc02_verify_backup_rejects_empty_malformed_and_deleted_sidecar_tamper(tmp_path: Path) -> None:
    bento_home = tmp_path / "bento_home"
    initialize_host_stores(bento_home)
    created = create_hub_backup(bento_home)
    backup_path = Path(created["backup_path"])
    sha_path = Path(created["sha256_path"])

    # Empty, whitespace-only, and malformed .sha256 sidecars must fail with RISK-BACKUP-CORRUPT
    for bad_sidecar in ("", "   \n", "not-a-valid-sha256\n", ("ab" * 31) + "\n"):
        atomic_write_text(sha_path, bad_sidecar)
        res = verify_backup(bento_home, backup_path=backup_path)
        assert res["ok"] is False
        assert res["verified"] is False
        assert res["risk_id"] == "RISK-BACKUP-CORRUPT"

    # Deleting .sha256 and swapping backup with a valid-yet-different SQLite DB must fail via backup_manifests
    sha_path.unlink()
    replacement_db = tmp_path / "replacement.db"
    with sqlite3.connect(str(replacement_db)) as conn:
        conn.execute("CREATE TABLE dummy (id INTEGER PRIMARY KEY)")
        conn.commit()
    atomic_write_bytes(backup_path, replacement_db.read_bytes())

    tampered = verify_backup(bento_home, backup_path=backup_path)
    assert tampered["ok"] is False
    assert tampered["verified"] is False
    assert tampered["risk_id"] == "RISK-BACKUP-CORRUPT"
    hub_store = BentoHubStore(db_path=bento_home / "control" / "hub.db")
    assert any(r.id == "RISK-BACKUP-CORRUPT" for r in hub_store.list_risks())


def test_wc02_wire_framer_rejects_disallowed_headers_and_stdout_log_prefixes(tmp_path: Path) -> None:
    valid_frame = encode_wire_frame({"jsonrpc": "2.0", "id": 1, "method": "echo.ping", "params": {}})

    framer = WireFramer()
    with pytest.raises(WireProtocolError) as exc_dbg:
        framer.feed(b"DEBUG: loading model\r\n" + valid_frame)
    assert exc_dbg.value.code == -32090

    # Incremental header leak without terminator must also fail immediately
    with pytest.raises(WireProtocolError) as exc_partial:
        framer.feed(b"DEBUG: loading model\r\n")
    assert exc_partial.value.code == -32090

    router = WireRouter(bento_home=tmp_path / "bento_home")
    with pytest.raises(WireProtocolError) as exc_router:
        router.feed_raw_bytes(b"WARN: stdout leak\r\n" + valid_frame)
    assert exc_router.value.code == -32090

    # Case-insensitive Content-Length / Content-Type headers remain accepted
    body = b'{"jsonrpc":"2.0","id":2,"method":"echo.ping","params":{}}'
    case_frame = (
        f"content-length: {len(body)}\r\n"
        "CONTENT-TYPE: application/vnd.tanukura.rpc+json; charset=utf-8\r\n\r\n"
    ).encode("ascii") + body
    parsed = WireFramer().feed(case_frame)
    assert len(parsed) == 1 and parsed[0]["id"] == 2


def test_wc02_bento_up_lock_contention_polls_winner_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bento_home = tmp_path / "bento_home"
    bento_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))

    endpoint_file = bento_home / "state" / "gateway.endpoint"
    winner_url = "http://127.0.0.1:63010"

    def _contended_acquire_lock(self: BentodSupervisor, **kwargs: Any) -> int:
        raise RuntimeError("bentod.lock is already held by an active instance")

    monkeypatch.setattr(BentodSupervisor, "acquire_lock", _contended_acquire_lock)

    def _delayed_winner_flush() -> None:
        time.sleep(0.08)
        atomic_write_text(endpoint_file, f"{winner_url}\n")

    writer = threading.Thread(target=_delayed_winner_flush, daemon=True)
    writer.start()
    res = CliRunner().invoke(cli_app, ["up", "--host", "127.0.0.1", "--port", "63099", "--no-open"])
    writer.join(timeout=2.0)

    assert res.exit_code == 0, res.stdout
    assert winner_url in res.stdout
    assert "63099" not in res.stdout
