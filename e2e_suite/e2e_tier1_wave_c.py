"""Tier 1 E2E Feature Coverage Tests — Wave C (`WC-01..WC-05`).

Covers `tanukura-spec` (6 Tier-1 `tanukura.*.v1` contracts), `bentod` supervisor
(`DUR-01..02`, `tanukura-wire/v1`, 6 SQLite `STRICT` stores, `/c/<id>/*` Strangler proxy),
in-process Google CEL `PolicyPort` (`PEP-1..5`, `TaintLevel` `-32012`, `key-keep` keyring),
Merkle-batched `ReceiptLedger` (`DUR-09..10`, Ed25519 in-toto/JWS, `bento receipts verify`),
and live `tanukura-sockets` + `bento dash` Spark view + `--tanukura-seal-on-dark`.

All target package imports are intentionally lazy (inside test function bodies).
"""

from __future__ import annotations

import ast
import hashlib
import importlib
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from e2e_suite.e2e_harness import (
    ExternalCapabilities,
    FakePaxHost,
    IsolatedBentoEnv,
    find_free_port,
    headless_qt_env,
    http_request,
    make_test_client,
    pax_env_pythonpath,
    repo_python_executable,
    resolve_repo_path,
    resolve_tool_path,
    run_async,
    run_cli,
)

pytestmark = [pytest.mark.e2e_tier1, pytest.mark.wave_c]


@contextmanager
def _with_pax_syspath() -> Iterator[None]:
    """Temporarily prepend `code-puppy`'s `site-packages` (`pydantic_ai_pax` / `pydantic_ai`) with cleanup."""
    pax_sp = pax_env_pythonpath()
    orig_sys_path = list(sys.path)
    try:
        if pax_sp is not None and str(pax_sp) not in sys.path:
            sys.path.insert(0, str(pax_sp))
        yield
    finally:
        sys.path[:] = orig_sys_path


def _import_first(*module_names: str) -> Any:
    last_exc: Exception | None = None
    for name in module_names:
        try:
            return importlib.import_module(name)
        except Exception as exc:
            last_exc = exc
    raise AssertionError(f"None of candidate modules {module_names!r} could be imported: {last_exc}")


def _resolve_spec_root() -> Path:
    suite_root = resolve_repo_path("tanukura-bento-suite")
    for candidate in (
        suite_root / "tanukura-spec",
        suite_root / "src" / "tanukura_spec",
        suite_root / "src" / "tanukura_bento" / "spec",
        resolve_repo_path("tanukura-bento-suite").parent / "tanukura-spec",
    ):
        if candidate.is_dir():
            return candidate
    raise AssertionError("tanukura-spec directory not found in tanukura-bento-suite")


def _find_pyqt5_python(external_caps: ExternalCapabilities) -> Path:
    if external_caps.has_pyqt5:
        return Path(sys.executable)
    sockets_root = resolve_repo_path("tanukura-sockets")
    candidates: list[list[str]] = []
    for venv_py in (
        sockets_root / ".venv" / "Scripts" / "python.exe",
        sockets_root / ".venv" / "bin" / "python",
    ):
        if venv_py.is_file():
            candidates.append([str(venv_py)])
    if os.name == "nt":
        candidates.extend([["py", "-3.12"], ["py", "-3"], ["python"]])
    else:
        candidates.extend([["python3"], ["python"]])

    for cmd in candidates:
        exe_name = cmd[0]
        if not Path(exe_name).is_file() and shutil.which(exe_name) is None:
            continue
        probe = subprocess.run(
            [*cmd, "-c", "import PyQt5, sys; print(sys.executable)"],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
        if probe.returncode == 0 and probe.stdout.strip():
            return Path(probe.stdout.strip().splitlines()[-1])
    raise AssertionError("No Python interpreter with PyQt5 installed was found for headless Qt test")


def _assert_cli_domain_failure(
    res: Any,
    *,
    label: str,
    required_any_tokens: tuple[str, ...],
) -> str:
    """Fail loudly if a negative CLI check returns 0, empty output, or Click/Typer usage rc=2."""
    combined = f"{res.stdout}\n{res.stderr}".strip()
    assert res.returncode not in (0, 2), (
        f"{label} must fail with domain exit code (not 0 or CLI usage rc=2), "
        f"got rc={res.returncode}: {combined}"
    )
    assert combined != "", f"{label} produced empty output on domain failure"
    for usage_err in (
        "No such command",
        "Missing option",
        "Missing argument",
        "No such option",
        "invalid choice",
        "unexpected extra argument",
        "Got unexpected extra argument",
    ):
        assert usage_err not in combined, f"CLI usage/missing-command error masked {label}: {combined}"
    upper_combined = combined.upper()
    assert any(tok.upper() in upper_combined for tok in required_any_tokens), (
        f"Expected one of {required_any_tokens!r} in {label} output: {combined}"
    )
    return combined


# ---------------------------------------------------------------------------
# WC-01: `tanukura-spec` (6 Tier-1 `tanukura.*.v1` Contracts)
# ---------------------------------------------------------------------------


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-01")
def test_wc01_six_tier1_capability_contracts_and_operations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WC-01: `tanukura-spec` defines all 6 Tier-1 `tanukura.*.v1` ports with canonical ops & `extra='forbid'`."""
    from pydantic import ValidationError

    spec_root = resolve_repo_path("tanukura-bento-suite") / "src"
    monkeypatch.syspath_prepend(str(spec_root))
    spec_mod = _import_first("tanukura_spec", "tanukura_bento.spec")

    expected_ports: dict[str, tuple[str, ...]] = {
        "tanukura.vault.v1": ("verify_weight", "map_zero_copy", "resolve_artifact", "list_models"),
        "tanukura.inference.v1": ("complete", "complete_stream", "embed", "auto_yield_complete", "spark_metrics"),
        "tanukura.sandbox.v1": ("verify_patch", "run_tests", "exec_isolated", "reclaim_vm_memory"),
        "tanukura.drift.v1": ("scan_upstream", "triage_surface", "stage_parity_sync", "scan_science_feed"),
        "tanukura.policy.v1": ("evaluate", "broker_secret", "request_approval", "check_quota"),
        "tanukura.receipt.v1": ("append_receipt", "verify_chain", "export_evidence", "anchor_batch"),
    }

    contracts = getattr(spec_mod, "TIER1_CAPABILITIES", None) or getattr(spec_mod, "CAPABILITY_CONTRACTS", None)
    assert contracts is not None, "Expected TIER1_CAPABILITIES / CAPABILITY_CONTRACTS in tanukura_spec"
    assert set(expected_ports.keys()).issubset(set(contracts.keys()))

    for cap_id, expected_ops in expected_ports.items():
        port_spec = contracts[cap_id]
        ops = getattr(port_spec, "operations", None) or port_spec.get("operations", ())
        op_names = {getattr(op, "name", op) if not isinstance(op, str) else op for op in ops}
        if isinstance(ops, dict):
            op_names = set(ops.keys())
        assert set(expected_ops).issubset(op_names), f"{cap_id} missing ops: {set(expected_ops) - op_names}"

    # Strict extra="forbid" on request/contract models
    req_model = getattr(spec_mod, "VaultVerifyWeightRequest", None) or getattr(spec_mod, "PolicyEvaluateRequest", None)
    assert req_model is not None, "Expected strict Tier-1 Pydantic request model in tanukura_spec"
    with pytest.raises(ValidationError):
        req_model.model_validate({"unexpected_extra_field": "forbidden"})


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-01")
def test_wc01_cartridge_manifest_bento_event_receipt_and_policy_decision() -> None:
    """WC-01: `CartridgeManifest`, `BentoEvent`, `ExecutionReceipt`, `PolicyDecision` validate and round-trip."""
    spec_mod = _import_first("tanukura_spec", "tanukura_bento.spec")
    CartridgeManifest = spec_mod.CartridgeManifest
    BentoEvent = spec_mod.BentoEvent
    ExecutionReceipt = spec_mod.ExecutionReceipt
    PolicyDecision = spec_mod.PolicyDecision

    manifest = CartridgeManifest.model_validate(
        {
            "apiVersion": "tanukura.dev/v1",
            "kind": "Cartridge",
            "metadata": {"id": "e2e-sample", "name": "E2E Sample", "version": "1.0.0", "license": "AGPL-3.0-only"},
            "spec": {
                "runtime": {"transport": "tanukura-wire/v1", "entrypoint": ["python", "-m", "e2e_sample"]},
                "provides": [{"capability": "tanukura.vault.v1"}],
            },
        }
    )
    assert manifest.apiVersion == "tanukura.dev/v1"
    assert CartridgeManifest.model_validate(manifest.model_dump(mode="json")).model_dump(mode="json") == manifest.model_dump(mode="json")

    evt = BentoEvent.model_validate({"topic": "vault.weight_verified.v1", "source_app": "model-mapper", "payload": {"ok": True}})
    assert BentoEvent.model_validate(evt.model_dump(mode="json")).topic == "vault.weight_verified.v1"

    decision = PolicyDecision.model_validate({"decision": "ALLOW", "reason": "ok", "rule_id": "rule-1"})
    assert decision.decision in ("ALLOW", "DENY", "ALLOW_WITH_APPROVAL")

    receipt = ExecutionReceipt.model_validate(
        {
            "_type": "https://in-toto.io/Statement/v1",
            "predicateType": "https://tanukura.dev/attestation/execution-receipt/v1",
            "subject": [{"name": "e2e-sample", "digest": {"sha256": "0" * 64}}],
            "predicate": {"receipt_id": "rcpt_01", "decision": "ALLOW"},
        }
    )
    assert receipt.predicateType == "https://tanukura.dev/attestation/execution-receipt/v1"


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-01")
def test_wc01_canonical_error_taxonomy_codes() -> None:
    """WC-01: All 14 canonical `-320xx` JSON-RPC error codes & `WireErrorData` are defined accurately."""
    spec_mod = _import_first("tanukura_spec", "tanukura_bento.spec")
    BentoErrorCode = spec_mod.BentoErrorCode
    WireErrorData = spec_mod.WireErrorData

    expected_codes = {
        "BENTO_ERR_UNAUTHENTICATED": -32001,
        "BENTO_ERR_CAPABILITY_MISMATCH": -32002,
        "BENTO_ERR_BACKPRESSURE_SHED": -32008,
        "BENTO_ERR_POLICY_DENIED": -32010,
        "BENTO_ERR_POLICY_FAIL_CLOSED": -32011,
        "BENTO_ERR_TAINT_VIOLATION": -32012,
        "BENTO_ERR_APPROVAL_REQUIRED": -32015,
        "BENTO_ERR_QUOTA_EXCEEDED": -32020,
        "BENTO_ERR_CARTRIDGE_REVOKED": -32024,
        "BENTO_ERR_STORAGE_EXHAUSTED": -32025,
        "BENTO_ERR_CIRCUIT_OPEN": -32030,
        "BENTO_ERR_DEADLINE_EXCEEDED": -32040,
        "BENTO_ERR_PROTOCOL_CORRUPTION": -32090,
        "BENTO_ERR_POISON_INPUT": -32091,
    }
    for name, code in expected_codes.items():
        member = BentoErrorCode[name]
        assert int(member.value) == code

    err_data = WireErrorData.model_validate({"error_code": "BENTO_ERR_TAINT_VIOLATION", "retryable": False})
    assert err_data.error_code == "BENTO_ERR_TAINT_VIOLATION"
    assert err_data.retryable is False


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-01")
def test_wc01_json_schema_2020_12_and_schema_smith_validation(
    isolated_env: IsolatedBentoEnv,
) -> None:
    """WC-01: Tier-1 JSON Schemas use draft 2020-12, pass `schema-smith` validation, and translate cleanly."""
    spec_root = _resolve_spec_root()
    schema_files = sorted(spec_root.rglob("*.schema.json"))
    assert len(schema_files) >= 6, f"Expected >=6 generated *.schema.json files under {spec_root}"

    for sf in schema_files:
        schema_obj = json.loads(sf.read_text(encoding="utf-8"))
        assert schema_obj.get("$schema") == "https://json-schema.org/draft/2020-12/schema"

    schema_smith_src = str(resolve_tool_path("schema-smith") / "src")
    schema_paths_json = json.dumps([str(sf) for sf in schema_files])
    script = f"""
import json, sys
from pathlib import Path

sys.path.insert(0, {schema_smith_src!r})
from schema_smith.standards import validate_schema

for raw_path in json.loads({schema_paths_json!r}):
    sf = Path(raw_path)
    res = validate_schema(sf)
    valid = getattr(res, "valid", res.get("valid") if isinstance(res, dict) else False)
    assert valid is True, f"{{sf}} failed schema_smith validation: {{res}}"
"""
    tools_py = repo_python_executable("tanukura-tools")
    run_env = dict(isolated_env.env)
    run_env["PYTHONUTF8"] = "1"
    run_env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        [str(tools_py), "-c", script],
        env=run_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30.0,
        check=False,
    )
    assert proc.returncode == 0, f"schema-smith validation failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-01")
def test_wc01_apache2_licensing_and_zero_runtime_dependencies() -> None:
    """WC-01: `tanukura-spec` carries `Apache-2.0` licensing and zero runtime/control-plane imports."""
    spec_root = _resolve_spec_root()
    py_files = sorted(spec_root.rglob("*.py"))
    assert py_files, f"No Python modules found in {spec_root}"

    forbidden = {"fastapi", "uvicorn", "sqlite3", "httpx", "typer", "bentod", "hub_api", "gateway"}
    combined_headers = ""
    for py_file in py_files:
        text = py_file.read_text(encoding="utf-8")
        combined_headers += text[:512]
        tree = ast.parse(text, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert set(alias.name.split(".")).isdisjoint(forbidden), f"Forbidden import {alias.name} in {py_file}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert set(node.module.split(".")).isdisjoint(forbidden), f"Forbidden import {node.module} in {py_file}"

    pyproject_candidates = [spec_root / "pyproject.toml", spec_root.parent / "pyproject.toml"]
    has_apache = "Apache-2.0" in combined_headers or any(
        p.is_file() and "Apache-2.0" in p.read_text(encoding="utf-8") for p in pyproject_candidates
    )
    assert has_apache is True


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-01")
def test_wc01_taint_level_four_tier_lattice() -> None:
    """WC-01: `TaintLevel` enforces the 4-tier security lattice and monotonic `join`."""
    spec_mod = _import_first("tanukura_spec", "tanukura_bento.spec")
    TaintLevel = spec_mod.TaintLevel
    taint_join = getattr(spec_mod, "join_taint", None) or getattr(spec_mod, "taint_join", None)

    members = [TaintLevel.TRUSTED_SYSTEM, TaintLevel.TRUSTED_USER, TaintLevel.UNTRUSTED_INTERNAL, TaintLevel.UNTRUSTED_EXTERNAL]
    assert len(list(TaintLevel)) == 4
    for low, high in zip(members, members[1:], strict=False):
        assert low < high

    if callable(taint_join):
        assert taint_join(TaintLevel.TRUSTED_USER, TaintLevel.UNTRUSTED_EXTERNAL) == TaintLevel.UNTRUSTED_EXTERNAL
    else:
        assert max(TaintLevel.TRUSTED_USER, TaintLevel.UNTRUSTED_EXTERNAL) == TaintLevel.UNTRUSTED_EXTERNAL


# ---------------------------------------------------------------------------
# WC-02: `bentod` Supervisor, `DUR-01..02`, `tanukura-wire/v1`, 6 Stores & Proxy
# ---------------------------------------------------------------------------


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-02")
def test_wc02_bento_up_acquires_bentod_lock_and_increments_boot_epoch(
    isolated_env: IsolatedBentoEnv,
    free_port: int,
) -> None:
    """WC-02: `bento up` acquires `bentod.lock` (`DUR-01`), writes `gateway.endpoint`, & increments `boot_epoch`."""
    py_exe = repo_python_executable("tanukura-bento-suite")
    lock_file = isolated_env.bento_home / "state" / "bentod.lock"
    endpoint_file = isolated_env.bento_home / "state" / "gateway.endpoint"
    hub_db = isolated_env.bento_home / "control" / "hub.db"

    def _start_and_wait(port: int) -> subprocess.Popen[str]:
        proc = subprocess.Popen(
            [str(py_exe), "-m", "tanukura_bento.cli", "up", "--port", str(port), "--no-open"],
            env=isolated_env.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if endpoint_file.is_file():
                try:
                    resp = http_request(f"http://127.0.0.1:{port}", "GET", "/api/health", timeout=0.5)
                    if resp.status_code == 200:
                        return proc
                except Exception:
                    pass
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=2.0)
                raise AssertionError(f"bento up exited early ({proc.returncode}): stdout={out}\nstderr={err}")
            time.sleep(0.1)
        proc.terminate()
        raise AssertionError("Timed out waiting for bentod /api/health")

    proc1 = _start_and_wait(free_port)
    try:
        assert lock_file.is_file()
        assert f"127.0.0.1:{free_port}" in endpoint_file.read_text(encoding="utf-8")
        with sqlite3.connect(hub_db) as conn:
            epoch1 = int(conn.execute("SELECT MAX(boot_epoch) FROM host_epochs").fetchone()[0])

        # Secondary launch sees lock and attaches/exits cleanly without stealing port
        second_port = find_free_port()
        dup = run_cli(["bento", "up", "--port", str(second_port), "--no-open"], env=isolated_env.env, timeout=10.0)
        assert dup.returncode == 0
        assert f"127.0.0.1:{free_port}" in endpoint_file.read_text(encoding="utf-8")
    finally:
        proc1.terminate()
        proc1.wait(timeout=5.0)

    port2 = find_free_port()
    proc2 = _start_and_wait(port2)
    try:
        with sqlite3.connect(hub_db) as conn:
            epoch2 = int(conn.execute("SELECT MAX(boot_epoch) FROM host_epochs").fetchone()[0])
        assert epoch2 == epoch1 + 1
    finally:
        proc2.terminate()
        proc2.wait(timeout=5.0)


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-02")
def test_wc02_bento_recover_5_step_idempotent_sweep_dur02(isolated_env: IsolatedBentoEnv) -> None:
    """WC-02: `bento recover` (`DUR-02`) sweeps `.tmp`/`.sock`, runs `quick_check`, & spares mismatched PID reuse."""
    stale_tmp = isolated_env.bento_home / "state" / "orphan.tmp"
    stale_tmp.parent.mkdir(parents=True, exist_ok=True)
    stale_tmp.write_text("partial", encoding="utf-8")

    stale_sock = isolated_env.bento_home / "state" / "worker.sock"
    stale_sock.write_text("", encoding="utf-8")

    # Spawn a benign unrelated process whose create_time_ns will NOT match the planted DB row
    benign = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        reg_db = isolated_env.bento_home / "state" / "runtime_registry.db"
        with sqlite3.connect(reg_db) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS workers "
                "(worker_id TEXT PRIMARY KEY, pid INTEGER NOT NULL, process_create_time_ns INTEGER NOT NULL, status TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT INTO workers VALUES (?, ?, ?, ?)",
                ("stale-worker", benign.pid, 123456789, "running"),
            )

        res1 = run_cli(["bento", "recover", "--json"], env=isolated_env.env)
        assert res1.returncode == 0, f"stderr={res1.stderr}"
        assert not stale_tmp.exists()
        assert not stale_sock.exists()
        assert benign.poll() is None, "bento recover killed a live process whose create_time_ns did not match!"

        for db_rel in ("control/hub.db", "receipts/receipts.db"):
            db_p = isolated_env.bento_home / db_rel
            if db_p.is_file():
                with sqlite3.connect(db_p) as conn:
                    assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"

        res2 = run_cli(["bento", "recover", "--json"], env=isolated_env.env)
        assert res2.returncode == 0
    finally:
        benign.terminate()
        benign.wait(timeout=5.0)


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-02")
def test_wc02_tanukura_wire_v1_handshake_stream_cancel_and_ping(
    isolated_env: IsolatedBentoEnv,
    wire_client: Any,
) -> None:
    """WC-02: Native `tanukura-wire/v1` worker handles 3-step handshake, ping, streaming chunks, and `250ms` cancel."""
    py_exe = repo_python_executable("tanukura-bento-suite")
    client = wire_client.spawn([str(py_exe), "-m", "tanukura_bento.wire.echo_worker"], env=isolated_env.env)
    init = client.handshake()
    assert init["selected_wire_version"] == "1.0"
    assert init["cartridge_id"]
    assert init["version"]
    assert isinstance(init["pid"], int)

    pong = client.ping(timeout=3.0)
    assert "result" in pong

    stream_resp = client.send_request("echo.stream", {"chunks": 2, "text": "狸"}, timeout=5.0)
    assert "result" in stream_resp
    chunk_msg = client.recv_message(timeout=2.0)
    assert chunk_msg.get("method") == "bento.stream.chunk"

    slow_id = client.send_request("echo.sleep", {"seconds": 10.0}, wait=False)
    t0 = time.perf_counter()
    client.cancel(slow_id, reason="CLIENT_CANCEL")
    cancel_resp = client.wait_response(slow_id, timeout=2.0)
    elapsed = time.perf_counter() - t0
    assert "error" in cancel_resp
    assert elapsed <= 0.25


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-02")
def test_wc02_six_sqlite_strict_stores_and_pragmas(isolated_env: IsolatedBentoEnv) -> None:
    """WC-02: Host SQLite stores enforce `STRICT` tables, `WAL`, `foreign_keys=1`, and `trusted_schema=0`."""
    stor_mod = _import_first("tanukura_bento.storage.sqlite_kit", "tanukura_bento.bentod.stores")
    init_fn = getattr(stor_mod, "initialize_host_stores", None) or getattr(stor_mod, "init_host_databases", None)
    assert callable(init_fn)
    init_fn(isolated_env.bento_home)

    expected_dbs = (
        isolated_env.bento_home / "state" / "runtime_registry.db",
        isolated_env.bento_home / "telemetry" / "telemetry.db",
        isolated_env.bento_home / "receipts" / "receipts.db",
        isolated_env.bento_home / "control" / "hub.db",
    )
    open_fn = getattr(stor_mod, "open_strict_sqlite", None) or sqlite3.connect
    for db_path in expected_dbs:
        assert db_path.is_file(), f"Missing host store: {db_path}"
        with open_fn(db_path) as conn:
            tables = conn.execute("PRAGMA table_list").fetchall()
            domain_tables = [t for t in tables if not str(t[1]).startswith("sqlite_")]
            assert domain_tables, f"No domain tables in {db_path}"
            for t in domain_tables:
                assert t[5] == 1, f"Table {t[1]} in {db_path} is not STRICT (strict={t[5]})"
            assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
            assert int(conn.execute("PRAGMA foreign_keys").fetchone()[0]) == 1
            assert int(conn.execute("PRAGMA trusted_schema").fetchone()[0]) == 0
            assert int(conn.execute("PRAGMA cell_size_check").fetchone()[0]) == 1


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-02")
def test_wc02_strangler_reverse_proxy_and_compat_v0_bridge(
    isolated_env: IsolatedBentoEnv,
    free_port: int,
) -> None:
    """WC-02: Gateway Strangler proxy routes `/c/<cartridge-id>/*` with token auth and projects `registry.json`."""
    gw_mod = _import_first("tanukura_bento.gateway.app", "tanukura_bento.bentod.gateway", "tanukura_bento.hub_api")
    factory = getattr(gw_mod, "create_gateway_app", None) or gw_mod.create_hub_app
    app = factory(bento_home=isolated_env.bento_home, port=free_port, register_bento=False)
    client = make_test_client(app, port=free_port)

    ok_get = http_request(client, "GET", "/c/chroma-canon/health", host_header=f"127.0.0.1:{free_port}")
    assert ok_get.status_code == 200

    unauth_post = http_request(
        client,
        "POST",
        "/c/chroma-canon/invoke",
        include_auth=False,
        host_header=f"127.0.0.1:{free_port}",
        json={"ping": True},
    )
    assert unauth_post.status_code == 403

    snap_file = isolated_env.bento_home / "registry.json"
    assert snap_file.is_file()
    json.loads(snap_file.read_text(encoding="utf-8"))


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-02")
def test_wc02_backpressure_shedding_and_poison_pill_isolation(isolated_env: IsolatedBentoEnv) -> None:
    """WC-02: Supervisor sheds queue overflow with `-32008` and quarantines repeated poison pills with `-32091`."""
    sup_mod = _import_first("tanukura_bento.supervisor.breaker", "tanukura_bento.bentod.supervisor")
    Supervisor = getattr(sup_mod, "CartridgeSupervisor", None) or sup_mod.WorkerSupervisor
    sup = Supervisor(bento_home=isolated_env.bento_home, max_queue_depth=1, poison_threshold=2)

    overflow = sup.check_admit("sample-cartridge", active_depth=1)
    assert overflow["error"]["code"] == -32008
    assert overflow["error"]["data"]["retry_after_ms"] > 0

    poison_payload = {"bad_input": "crash-me"}
    sup.record_worker_crash("sample-cartridge", poison_payload)
    sup.record_worker_crash("sample-cartridge", poison_payload)
    third = sup.check_payload("sample-cartridge", poison_payload)
    assert third["error"]["code"] == -32091
    healthy = sup.check_payload("sample-cartridge", {"good": True})
    assert healthy.get("allowed") is True or "error" not in healthy


# ---------------------------------------------------------------------------
# WC-03: In-Process Google CEL `PolicyPort`, `TaintLevel`, `key-keep` Keyring
# ---------------------------------------------------------------------------


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-03")
def test_wc03_cel_policy_port_allow_and_deny_in_process(isolated_env: IsolatedBentoEnv) -> None:
    """WC-03: In-process Google CEL `PolicyPort` evaluates ALLOW/DENY decisions cleanly without external OPA."""
    pol_mod = _import_first("tanukura_bento.policy.cel_engine", "tanukura_bento.policy")
    PolicyEngine = getattr(pol_mod, "CelPolicyPort", None) or pol_mod.PolicyPort

    engine = PolicyEngine(bento_home=isolated_env.bento_home)
    engine.load_default_signed_bundle()

    t0 = time.perf_counter()
    allow_dec = engine.evaluate(
        {
            "capability": "tanukura.vault.v1",
            "operation": "list_models",
            "taint_level": "TRUSTED_USER",
            "cartridge_id": "model-mapper",
        }
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert allow_dec.decision == "ALLOW"
    assert elapsed_ms < 50.0

    deny_dec = engine.evaluate(
        {
            "capability": "tanukura.sandbox.v1",
            "operation": "exec_isolated",
            "taint_level": "UNTRUSTED_EXTERNAL",
            "network_egress": "allow_all",
            "cartridge_id": "pr-proctor",
        }
    )
    assert deny_dec.decision == "DENY"
    assert deny_dec.error_code in (-32010, -32012)


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-03")
def test_wc03_fail_closed_pep1_to_pep3_and_failsafe_diagnostics(isolated_env: IsolatedBentoEnv) -> None:
    """WC-03: Missing/rolled-back `.celbundle.jws` fails closed (`-32011`) on PEP-1..3 while `bento status` stays up."""
    pol_mod = _import_first("tanukura_bento.policy.cel_engine", "tanukura_bento.policy")
    PolicyEngine = getattr(pol_mod, "CelPolicyPort", None) or pol_mod.PolicyPort

    bundle_path = isolated_env.bento_home / "policy" / "active.celbundle.jws"
    bundle_path.parent.mkdir(parents=True, exist_ok=True)
    bundle_path.write_text("corrupted.jws.bundle", encoding="utf-8")

    engine = PolicyEngine(bento_home=isolated_env.bento_home, bundle_path=bundle_path)
    for pep in ("PEP-1", "PEP-2", "PEP-3"):
        dec = engine.evaluate({"pep": pep, "capability": "tanukura.vault.v1", "operation": "broker_secret"})
        assert dec.decision == "DENY"
        assert dec.error_code == -32011

    status_res = run_cli(["bento", "status"], env=isolated_env.env)
    assert status_res.returncode == 0


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-03")
def test_wc03_taint_level_untrusted_external_blocks_with_32012(isolated_env: IsolatedBentoEnv) -> None:
    """WC-03: `UNTRUSTED_EXTERNAL` blocks mutating/egress calls with `-32012` while allowing `taint_safe_readonly`."""
    pol_mod = _import_first("tanukura_bento.policy.cel_engine", "tanukura_bento.policy")
    PolicyEngine = getattr(pol_mod, "CelPolicyPort", None) or pol_mod.PolicyPort

    engine = PolicyEngine(bento_home=isolated_env.bento_home)
    engine.load_default_signed_bundle()

    blocked = engine.evaluate(
        {
            "capability": "tanukura.sandbox.v1",
            "operation": "github.pr.approve",
            "taint_level": "UNTRUSTED_EXTERNAL",
            "taint_safe_readonly": False,
        }
    )
    assert blocked.decision == "DENY"
    assert blocked.error_code == -32012

    readonly_ok = engine.evaluate(
        {
            "capability": "tanukura.vault.v1",
            "operation": "list_models",
            "taint_level": "UNTRUSTED_EXTERNAL",
            "taint_safe_readonly": True,
        }
    )
    assert readonly_ok.decision == "ALLOW"


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-03")
def test_wc03_pep3_key_keep_keyring_brokering_code_puppy_v1(
    isolated_env: IsolatedBentoEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WC-03: `PEP-3` brokers secrets from `key-keep` (`code-puppy-v1` service) only for trusted allowed calls."""
    monkeypatch.syspath_prepend(str(resolve_repo_path("key-keep") / "src"))
    monkeypatch.setenv("KEY_KEEP_MASTER_KEY", "e2e-wc03-master")
    from key_keep.store import KeyringVault

    vault = KeyringVault(
        service="code-puppy-v1",
        os_secrets_dir=isolated_env.tmp_dir / "kk_os",
        shared_vault_dir=isolated_env.tmp_dir / "kk_shared",
        use_os_native=False,
        allow_env=False,
        require_vetted_aead=importlib.util.find_spec("cryptography") is not None,
    )
    assert vault.set("E2E_PROVIDER_KEY", "sk-e2e-brokered-999").ok is True

    pol_mod = _import_first("tanukura_bento.policy.secrets", "tanukura_bento.policy.cel_engine", "tanukura_bento.policy")
    PolicyEngine = getattr(pol_mod, "CelPolicyPort", None) or pol_mod.PolicyPort
    engine = PolicyEngine(bento_home=isolated_env.bento_home, vault=vault)
    engine.load_default_signed_bundle()

    secret = engine.broker_secret("E2E_PROVIDER_KEY", taint_level="TRUSTED_USER", cartridge_id="pr-proctor")
    assert secret == "sk-e2e-brokered-999"
    assert not (isolated_env.workspace / ".env").exists()

    with pytest.raises(Exception) as exc_info:
        engine.broker_secret("E2E_PROVIDER_KEY", taint_level="UNTRUSTED_EXTERNAL", cartridge_id="pr-proctor")
    assert "32012" in str(exc_info.value) or getattr(exc_info.value, "code", None) == -32012


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-03")
def test_wc03_pep5_pending_approvals_toctou_protection(isolated_env: IsolatedBentoEnv) -> None:
    """WC-03: `PEP-5` persists `approved_params_sha256` and rejects tampered replay parameters (TOCTOU protection)."""
    pol_mod = _import_first("tanukura_bento.policy.approvals", "tanukura_bento.policy.cel_engine", "tanukura_bento.policy")
    PolicyEngine = getattr(pol_mod, "CelPolicyPort", None) or pol_mod.PolicyPort
    engine = PolicyEngine(bento_home=isolated_env.bento_home)
    engine.load_default_signed_bundle()

    exact_params = {"repo": "tanukura/demo", "pr": 7}
    dec = engine.evaluate(
        {
            "capability": "tanukura.sandbox.v1",
            "operation": "github.pr.merge",
            "taint_level": "TRUSTED_USER",
            "requires_human_approval": True,
            "params": exact_params,
        }
    )
    assert dec.decision == "ALLOW_WITH_APPROVAL"
    approval_id = dec.approval_id
    assert approval_id

    res = run_cli(["bento", "approve", approval_id], env=isolated_env.env)
    assert res.returncode == 0, f"stderr={res.stderr}"

    ok_replay = engine.verify_approval(approval_id, params=exact_params)
    assert ok_replay is True
    tampered_replay = engine.verify_approval(approval_id, params={"repo": "evil/fork", "pr": 7})
    assert tampered_replay is False


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-03")
def test_wc03_dual_wiring_in_bentod_ipc_and_pax_plugin_hooks(
    isolated_env: IsolatedBentoEnv,
    fake_pax_host: FakePaxHost,
) -> None:
    """WC-03: `TanukuraBentoPlugin` `Hooks.before_tool_execute` enforces the same `PolicyPort` decision as `bentod`."""
    with _with_pax_syspath():
        from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin, TanukuraPluginSettings

        settings = fake_pax_host.settings(TanukuraPluginSettings)
        plugin = TanukuraBentoPlugin(fake_pax_host, settings)
        hooks = next(c for c in plugin.get_capabilities() if type(c).__name__ == "Hooks")

        pol_mod = _import_first("tanukura_bento.policy.cel_engine", "tanukura_bento.policy")
        PolicyEngine = getattr(pol_mod, "CelPolicyPort", None) or pol_mod.PolicyPort
        engine = PolicyEngine(bento_home=isolated_env.bento_home)
        engine.load_default_signed_bundle()

        ctx = type("Ctx", (), {"deps": {"taint_level": "UNTRUSTED_EXTERNAL"}})()
        call = type("Call", (), {"tool_name": "vm_exec_isolated", "tool_call_id": "tc_1"})()
        tool_def = type("Def", (), {"name": "vm_exec_isolated"})()

        with pytest.raises(Exception) as hook_exc:
            run_async(hooks.before_tool_execute(ctx, call=call, tool_def=tool_def, args={"network_egress": "allow_all"}))
        assert "TAINT" in str(hook_exc.value).upper() or "DENIED" in str(hook_exc.value).upper() or "32012" in str(hook_exc.value)


# ---------------------------------------------------------------------------
# WC-04: Merkle-Batched `ReceiptLedger` & `DUR-09..10`
# ---------------------------------------------------------------------------


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-04")
def test_wc04_merkle_batching_256_receipts_and_inclusion_proofs(isolated_env: IsolatedBentoEnv) -> None:
    """WC-04: `ReceiptLedger` batches 256 receipts + 10ms window flush into RFC 6962 Merkle proofs (`<= 8` hashes)."""
    rc_mod = _import_first("tanukura_bento.receipts.ledger", "tanukura_bento.receipts")
    ReceiptLedger = rc_mod.ReceiptLedger

    ledger = ReceiptLedger(bento_home=isolated_env.bento_home)
    receipts = []
    for i in range(256):
        receipts.append(ledger.append_receipt(tool_name=f"tool_{i % 4}", input_sha256=hashlib.sha256(f"{i}".encode()).hexdigest(), decision="ALLOW"))

    time.sleep(0.02)
    r_257 = ledger.append_receipt(tool_name="tool_flush", input_sha256="a" * 64, decision="ALLOW")
    time.sleep(0.02)
    ledger.flush()

    assert [r.seq for r in [*receipts, r_257]] == list(range(257))
    for prev_r, cur_r in zip(receipts, receipts[1:], strict=False):
        assert cur_r.prev_receipt_sha256 == prev_r.receipt_sha256

    proof = ledger.get_inclusion_proof(receipts[42].receipt_id)
    assert len(proof.hashes) <= 8
    assert ledger.verify_inclusion_proof(receipts[42], proof) is True


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-04")
def test_wc04_dual_ed25519_jws_and_offline_bento_receipts_verify(isolated_env: IsolatedBentoEnv) -> None:
    """WC-04: Offline `bento receipts verify` passes on signed receipts and fails on single-byte tampering."""
    rc_mod = _import_first("tanukura_bento.receipts.ledger", "tanukura_bento.receipts")
    ReceiptLedger = rc_mod.ReceiptLedger

    ledger = ReceiptLedger(bento_home=isolated_env.bento_home)
    ledger.append_receipt(tool_name="svg_create", input_sha256="b" * 64, decision="ALLOW")
    ledger.flush()

    ledger_db = isolated_env.bento_home / "receipts" / "receipts.db"
    trust_root = isolated_env.bento_home / "receipts" / "trust_root.jws"
    assert trust_root.is_file()

    ok = run_cli(
        ["bento", "receipts", "verify", "--ledger", str(ledger_db), "--trust-root", str(trust_root), "--json"],
        env=isolated_env.env,
    )
    assert ok.returncode == 0, f"stderr={ok.stderr}"
    assert json.loads(ok.stdout)["verified"] is True

    # Tamper a receipt payload directly in an isolated SQLite backup copy (bypassing append-only trigger)
    tampered_db = isolated_env.tmp_dir / "tampered_receipts.db"
    with sqlite3.connect(str(ledger_db)) as src_conn, sqlite3.connect(str(tampered_db)) as dst_conn:
        src_conn.backup(dst_conn)
        for (trg_name,) in dst_conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall():
            dst_conn.execute(f'DROP TRIGGER IF EXISTS "{trg_name}"')
        tables = [r[0] for r in dst_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        mutated = False
        for tbl in tables:
            cols = [r[1] for r in dst_conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()]
            for col in cols:
                cur = dst_conn.execute(
                    f'UPDATE "{tbl}" SET "{col}" = replace("{col}", \'svg_create\', \'tampered_op\') '
                    f'WHERE typeof("{col}") = \'text\' AND instr("{col}", \'svg_create\') > 0'
                )
                if cur.rowcount > 0:
                    mutated = True
        assert mutated, f"Could not locate receipt payload containing 'svg_create' in {tables}"
        dst_conn.commit()

    bad = run_cli(
        ["bento", "receipts", "verify", "--ledger", str(tampered_db), "--trust-root", str(trust_root), "--json"],
        env=isolated_env.env,
    )
    combined_bad = _assert_cli_domain_failure(
        bad,
        label="WC-04 tampered ledger verify",
        required_any_tokens=(
            "VERIFY_ERR",
            "tamper",
            "hash",
            "signature",
            "invalid",
            "mismatch",
            '"verified": false',
            '"verified":false',
        ),
    )
    if bad.stdout.strip().startswith("{"):
        assert json.loads(bad.stdout).get("verified") is False, combined_bad


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-04")
def test_wc04_trust_root_key_rotation_and_revocation(isolated_env: IsolatedBentoEnv) -> None:
    """WC-04: `bento keys rotate` & `bento keys revoke` enforce epoch continuity & reject post-revocation receipts."""
    rc_mod = _import_first("tanukura_bento.receipts.ledger", "tanukura_bento.receipts")
    ReceiptLedger = rc_mod.ReceiptLedger

    ledger = ReceiptLedger(bento_home=isolated_env.bento_home)
    ledger.append_receipt(tool_name="t1", input_sha256="1" * 64, decision="ALLOW")
    ledger.append_receipt(tool_name="t2", input_sha256="2" * 64, decision="ALLOW")
    ledger.flush()

    rot = run_cli(["bento", "keys", "rotate", "--json"], env=isolated_env.env)
    assert rot.returncode == 0, f"stderr={rot.stderr}"
    kid2 = json.loads(rot.stdout)["new_kid"]

    ledger.append_receipt(tool_name="t3", input_sha256="3" * 64, decision="ALLOW")
    ledger.append_receipt(tool_name="t4", input_sha256="4" * 64, decision="ALLOW")
    ledger.flush()

    rev = run_cli(["bento", "keys", "revoke", "--kid", kid2, "--compromised-at-seq", "3", "--json"], env=isolated_env.env)
    assert rev.returncode == 0, f"stderr={rev.stderr}"

    ledger_db = isolated_env.bento_home / "receipts" / "receipts.db"
    trust_root = isolated_env.bento_home / "receipts" / "trust_root.jws"
    ver = run_cli(
        ["bento", "receipts", "verify", "--ledger", str(ledger_db), "--trust-root", str(trust_root)],
        env=isolated_env.env,
    )
    _assert_cli_domain_failure(
        ver,
        label="WC-04 revoked key verify",
        required_any_tokens=("VERIFY_ERR_KEY_REVOKED",),
    )


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-04")
def test_wc04_dur09_hlc_monotonic_under_clock_rollback(
    isolated_env: IsolatedBentoEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WC-04: `DUR-09` HLC preserves strict monotonicity on `-10_000ms` wall-clock jump & flags `RISK-CLOCK-SKEW`."""
    rc_mod = _import_first("tanukura_bento.receipts.ledger", "tanukura_bento.receipts")
    ReceiptLedger = rc_mod.ReceiptLedger

    now_ms = [1_800_000_000_000]
    ledger = ReceiptLedger(bento_home=isolated_env.bento_home, wall_clock_ms_fn=lambda: now_ms[0])
    r1 = ledger.append_receipt(tool_name="step1", input_sha256="a" * 64, decision="ALLOW")

    now_ms[0] -= 10_000
    r2 = ledger.append_receipt(tool_name="step2", input_sha256="b" * 64, decision="ALLOW")
    ledger.flush()

    assert (r2.hlc.wall_epoch_ms, r2.hlc.logical) > (r1.hlc.wall_epoch_ms, r1.hlc.logical)
    assert r2.hlc.clock_skew_ms >= 5000

    hub_db = isolated_env.bento_home / "control" / "hub.db"
    with sqlite3.connect(hub_db) as conn:
        rows = conn.execute("SELECT id FROM risks WHERE id LIKE '%CLOCK-SKEW%'").fetchall()
    assert rows, "Expected RISK-CLOCK-SKEW recorded in hub.db"


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-04")
def test_wc04_dur10_transactional_outbox_segment_sealer_and_immutability(isolated_env: IsolatedBentoEnv) -> None:
    """WC-04: `DUR-10` outbox delivers with idempotency, seals `.jsonl.zst`, and aborts `UPDATE`/`DELETE`."""
    rc_mod = _import_first("tanukura_bento.receipts.ledger", "tanukura_bento.receipts")
    ReceiptLedger = rc_mod.ReceiptLedger

    ledger = ReceiptLedger(bento_home=isolated_env.bento_home)
    r0 = ledger.append_receipt(tool_name="outbox_test", input_sha256="c" * 64, decision="ALLOW")
    ledger.flush()

    attempts = [0]
    delivered_keys: list[str] = []

    def _flaky_sink(batch: list[Any], idempotency_key: str) -> bool:
        attempts[0] += 1
        if attempts[0] <= 2:
            raise ConnectionError("transient sink error")
        delivered_keys.append(idempotency_key)
        return True

    ledger.register_outbox_sink("siem_e2e", _flaky_sink)
    for _ in range(3):
        try:
            ledger.pump_outbox("siem_e2e")
        except ConnectionError:
            pass
    assert delivered_keys and r0.receipt_id in delivered_keys

    seg = ledger.seal_current_segment()
    assert Path(seg.path).is_file() and str(seg.path).endswith(".jsonl.zst")
    assert len(seg.segment_sha256) == 64

    db_path = isolated_env.bento_home / "receipts" / "receipts.db"
    with sqlite3.connect(db_path) as conn:
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("UPDATE receipts SET decision = 'MUTATED'")
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("DELETE FROM receipts")


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-04")
def test_wc04_hooks_after_tool_execute_records_signed_receipt(
    isolated_env: IsolatedBentoEnv,
    fake_pax_host: FakePaxHost,
) -> None:
    """WC-04: `TanukuraBentoPlugin` `Hooks.after_tool_execute` records a verifiable signed receipt in `receipts.db`."""
    with _with_pax_syspath():
        from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin, TanukuraPluginSettings

        settings = fake_pax_host.settings(TanukuraPluginSettings)
        plugin = TanukuraBentoPlugin(fake_pax_host, settings)
        hooks = next(c for c in plugin.get_capabilities() if type(c).__name__ == "Hooks")

        ctx = type("Ctx", (), {"deps": {"workflow_run_id": "run_wc04", "taint_level": "TRUSTED_USER"}})()
        call = type("Call", (), {"tool_name": "svg_validate", "tool_call_id": "tc_wc04"})()
        tool_def = type("Def", (), {"name": "svg_validate"})()
        run_async(hooks.after_tool_execute(ctx, call=call, tool_def=tool_def, args={"path": "x.svg"}, result={"ok": True}))

        ledger_db = isolated_env.bento_home / "receipts" / "receipts.db"
        trust_root = isolated_env.bento_home / "receipts" / "trust_root.jws"
        assert ledger_db.is_file()
        ver = run_cli(
            ["bento", "receipts", "verify", "--ledger", str(ledger_db), "--trust-root", str(trust_root), "--json"],
            env=isolated_env.env,
        )
        assert ver.returncode == 0, f"stderr={ver.stderr}"
        assert json.loads(ver.stdout)["verified"] is True


# ---------------------------------------------------------------------------
# WC-05: Live `tanukura-sockets`, `bento dash` Spark View & Tokens
# ---------------------------------------------------------------------------


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-05")
def test_wc05_brand_tokens_css_and_pwa_seal_on_dark(isolated_env: IsolatedBentoEnv) -> None:
    """WC-05: `tokens.css` defines `--tanukura-seal-on-dark: #e03e26`, PWA manifest matches, & `bento app --help` works."""
    suite_root = resolve_repo_path("tanukura-bento-suite")
    css = (suite_root / "brand" / "tokens.css").read_text(encoding="utf-8").lower()
    assert "--tanukura-seal-on-dark: #e03e26" in css

    manifest_candidates = [
        suite_root / "web" / "public" / "manifest.webmanifest",
        suite_root / "web_dist" / "manifest.webmanifest",
    ]
    found_manifest = next((p for p in manifest_candidates if p.is_file()), None)
    assert found_manifest is not None, f"Missing manifest.webmanifest in {manifest_candidates}"
    manifest = json.loads(found_manifest.read_text(encoding="utf-8"))
    assert manifest["display"] == "standalone"
    assert manifest["background_color"].upper() == "#0A0908"
    assert manifest["theme_color"].upper() == "#B33A28"

    app_help = run_cli(["bento", "app", "--help"], env=isolated_env.env)
    assert app_help.returncode == 0, f"stderr={app_help.stderr}"


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-05")
def test_wc05_bento_dash_spark_view_binds_live_telemetry(isolated_env: IsolatedBentoEnv) -> None:
    """WC-05: `bento dash` Spark view renders live `telemetry.db` node & decode metrics, not static demo values."""
    from tanukura_bento.code_puppy.dashboard import render_code_puppy_dashboard_snapshot

    tel_mod = _import_first("tanukura_bento.telemetry", "tanukura_bento.storage.telemetry", "tanukura_bento.bentod.telemetry")
    write_fn = getattr(tel_mod, "record_spark_telemetry", None) or tel_mod.record_telemetry_sample
    write_fn(
        bento_home=isolated_env.bento_home,
        node_name="e2e-live-spark",
        decode_tok_s=1337.5,
        prefill_tok_s=98765.0,
    )

    rendered = render_code_puppy_dashboard_snapshot(puppy_home=isolated_env.puppy_home, plain=True, view_index=2)
    assert "e2e-live-spark" in rendered
    assert "1337.5" in rendered or "1,337.5" in rendered


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-05")
def test_wc05_tanukura_sockets_live_data_adapter_wiring(
    isolated_env: IsolatedBentoEnv,
    external_caps: ExternalCapabilities,
) -> None:
    """WC-05: `tanukura-sockets` live data adapter binds to isolated `bentod`/`telemetry.db`/`key-keep` feeds."""
    tel_mod = _import_first("tanukura_bento.telemetry", "tanukura_bento.storage.telemetry", "tanukura_bento.bentod.telemetry")
    write_fn = getattr(tel_mod, "record_spark_telemetry", None) or tel_mod.record_telemetry_sample
    write_fn(
        bento_home=isolated_env.bento_home,
        node_name="e2e-socket-node",
        decode_tok_s=424.0,
        prefill_tok_s=12000.0,
        model_id="e2e-qwen-live",
    )

    sockets_root = resolve_repo_path("tanukura-sockets")
    suite_root = resolve_repo_path("tanukura-bento-suite")
    qt_py = _find_pyqt5_python(external_caps)
    run_env = (
        headless_qt_env(isolated_env.env, caps=external_caps).env
        if not external_caps.has_display
        else dict(isolated_env.env)
    )
    pp_parts = [str(sockets_root), str(suite_root / "src")]
    if run_env.get("PYTHONPATH"):
        pp_parts.append(run_env["PYTHONPATH"])
    run_env["PYTHONPATH"] = os.pathsep.join(pp_parts)
    run_env["PYTHONUTF8"] = "1"
    run_env["PYTHONIOENCODING"] = "utf-8"

    script = f"""
import importlib, json
from pathlib import Path

last_exc = None
live_mod = None
for mod_name in ("tanukura.live", "tanukura.data", "tanukura.client"):
    try:
        live_mod = importlib.import_module(mod_name)
        break
    except Exception as exc:
        last_exc = exc
if live_mod is None:
    raise AssertionError(
        f"None of candidate modules ('tanukura.live', 'tanukura.data', 'tanukura.client') could be imported: {{last_exc}}"
    )

snapshot_fn = getattr(live_mod, "fetch_live_console_state", None) or live_mod.load_live_state
state = snapshot_fn(bento_home=Path({str(isolated_env.bento_home)!r}))
print(json.dumps(state, default=str))
"""
    proc = subprocess.run(
        [str(qt_py), "-c", script],
        cwd=str(sockets_root),
        env=run_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20.0,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    parsed = json.loads(proc.stdout.strip().splitlines()[-1])
    serialized = json.dumps(parsed, default=str)
    assert "e2e-socket-node" in serialized or "e2e-qwen-live" in serialized


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-05")
def test_wc05_tanukura_console_headless_qt_five_bays_and_shot(
    isolated_env: IsolatedBentoEnv,
    external_caps: ExternalCapabilities,
) -> None:
    """WC-05: `TanukuraConsole` renders 5 bays (`接続`, `弁当`, `結線`, `模型`, `記録`) & PNG shot under Qt."""
    sockets_root = resolve_repo_path("tanukura-sockets")
    qt_py = _find_pyqt5_python(external_caps)
    run_env = (
        headless_qt_env(isolated_env.env, caps=external_caps).env
        if not external_caps.has_display
        else dict(isolated_env.env)
    )
    run_env["PYTHONPATH"] = os.pathsep.join([str(sockets_root), run_env.get("PYTHONPATH", "")]).strip(os.pathsep)

    shot_path = isolated_env.tmp_dir / "console_shot.png"
    proc = subprocess.run(
        [str(qt_py), str(sockets_root / "main.py"), "--shot", str(shot_path)],
        cwd=str(sockets_root),
        env=run_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20.0,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert shot_path.is_file()
    assert shot_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-05")
def test_wc05_legacy_tanukura_gui_retired_and_apache2_license() -> None:
    """WC-05: Legacy `tanukura_gui.py` is retired, `main.py` uses `TanukuraConsole`, and license is `Apache-2.0`."""
    sockets_root = resolve_repo_path("tanukura-sockets")
    legacy_gui = sockets_root / "tanukura_gui.py"
    if legacy_gui.exists():
        legacy_text = legacy_gui.read_text(encoding="utf-8")
        assert "TanukuraConsole" in legacy_text and "deprecated" in legacy_text.lower()

    main_text = (sockets_root / "main.py").read_text(encoding="utf-8")
    assert "from tanukura import TanukuraConsole" in main_text
    toml_data = tomllib.loads((sockets_root / "pyproject.toml").read_text(encoding="utf-8"))
    lic = toml_data["project"]["license"]
    lic_text = lic.get("text") if isinstance(lic, dict) else str(lic)
    assert lic_text == "Apache-2.0"
    assert "Apache License" in (sockets_root / "LICENSE").read_text(encoding="utf-8")


@pytest.mark.e2e_tier1
@pytest.mark.wave_c
@pytest.mark.feature("WC-05")
def test_wc05_bento_dash_cli_snapshot_all_views(isolated_env: IsolatedBentoEnv) -> None:
    """WC-05: `bento dash --snapshot --plain` and `view_index=0,1,2` render all 3 views cleanly."""
    from tanukura_bento.code_puppy.dashboard import render_code_puppy_dashboard_snapshot

    cli_res = run_cli(["bento", "dash", "--snapshot", "--plain"], env=isolated_env.env)
    assert cli_res.returncode == 0, f"stderr={cli_res.stderr}"
    assert cli_res.stdout.strip()

    v0 = render_code_puppy_dashboard_snapshot(puppy_home=isolated_env.puppy_home, plain=True, view_index=0)
    v1 = render_code_puppy_dashboard_snapshot(puppy_home=isolated_env.puppy_home, plain=True, view_index=1)
    v2 = render_code_puppy_dashboard_snapshot(puppy_home=isolated_env.puppy_home, plain=True, view_index=2)
    assert "CODE PUPPY" in v0
    assert "BENTO LOCALHOST MESH" in v1
    assert "SPARK" in v2.upper()
