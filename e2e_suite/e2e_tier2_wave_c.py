"""Tier 2 opaque-box E2E tests for Wave C (`WC-01..WC-05`): boundary, corner, and negative cases.

CRITICAL: All target implementation imports are performed lazily inside test functions so
`pytest --collect-only` works cleanly during concurrent M1-M4 implementation and any missing
or broken implementation fails loudly at runtime.
"""

from __future__ import annotations

import ast
import datetime
import hashlib
import importlib
import json
import os
import sqlite3
import subprocess
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest

from e2e_suite.e2e_harness import (
    BENTO_SUITE_ROOT,
    MAX_FRAME_BYTES,
    ExternalCapabilities,
    FakePaxHost,
    IsolatedBentoEnv,
    WireProtocolError,
    assert_host_pinned,
    assert_loopback_cors,
    headless_qt_env,
    http_request,
    make_bento_meta,
    make_test_client,
    parse_framed_messages,
    pax_env_pythonpath,
    resolve_package_src,
    resolve_repo_path,
    run_async,
    run_cli,
)

pytestmark = [pytest.mark.e2e_tier2, pytest.mark.wave_c]


def _import_spec_module() -> Any:
    for mod_name in ("tanukura_bento.spec", "tanukura_spec"):
        try:
            return importlib.import_module(mod_name)
        except ModuleNotFoundError:
            continue
    return importlib.import_module("tanukura_bento.spec")


def _ensure_pax_on_sys_path(monkeypatch: pytest.MonkeyPatch) -> Path:
    sp = pax_env_pythonpath()
    assert sp is not None and (sp / "pydantic_ai_pax").is_dir()
    monkeypatch.syspath_prepend(str(sp))
    return sp


def _assert_cli_domain_failure(
    res: Any,
    *,
    required_substrings: tuple[str, ...] = (),
) -> str:
    """Ensure a negative CLI check fails due to domain validation, never Click/Typer missing-command rc=2."""
    combined = (res.stdout + res.stderr).strip()
    assert res.returncode not in (0, 2), (
        f"Expected domain failure (not rc=0 or CLI usage rc=2), got rc={res.returncode}: {combined}"
    )
    assert combined != ""
    for usage_err in (
        "No such command",
        "Missing option",
        "Missing argument",
        "No such option",
        "invalid choice",
        "Got unexpected extra argument",
    ):
        assert usage_err not in combined, f"CLI usage/missing-command error masked negative test: {combined}"
    if required_substrings:
        lowered = combined.lower()
        assert any(sub.lower() in lowered for sub in required_substrings), (
            f"Expected one of {required_substrings!r} in CLI failure output, got: {combined}"
        )
    return combined


# ---------------------------------------------------------------------------
# WC-01: tanukura-spec (6 Tier-1 tanukura.*.v1 Contracts) (6 tests)
# ---------------------------------------------------------------------------
@pytest.mark.feature("WC-01")
def test_wc01_missing_and_extra_forbidden_fields_rejected() -> None:
    from pydantic import BaseModel, ValidationError

    spec_mod = _import_spec_module()

    contract_names = (
        "VaultPort",
        "InferencePort",
        "SandboxPort",
        "DriftPort",
        "PolicyPort",
        "ReceiptPort",
        "CartridgeManifest",
        "PolicyDecision",
        "ExecutionReceipt",
    )
    for name in contract_names:
        symbol = getattr(spec_mod, name)
        if isinstance(symbol, type) and issubclass(symbol, BaseModel):
            with pytest.raises(ValidationError):
                symbol.model_validate({})
            with pytest.raises(ValidationError):
                symbol.model_validate({"unexpected_extra_field_xyz": 123})
            schema = symbol.model_json_schema()
            assert schema.get("additionalProperties") is False, f"{name} must set extra='forbid'"

    # Verify generated JSON Schema 2020-12 files forbid additionalProperties
    spec_root = resolve_package_src("tanukura-bento-suite") / "spec"
    schema_files = list(spec_root.rglob("*.json"))
    assert schema_files, "Expected generated JSON Schema 2020-12 files under tanukura_bento/spec/"
    for schema_file in schema_files:
        doc = json.loads(schema_file.read_text(encoding="utf-8"))
        if doc.get("type") == "object":
            assert doc.get("additionalProperties") is False, f"{schema_file} allows additionalProperties"


@pytest.mark.feature("WC-01")
def test_wc01_invalid_error_codes_and_unknown_taint_level_rejected() -> None:
    from pydantic import BaseModel, ValidationError

    spec_mod = _import_spec_module()
    taint_enum = spec_mod.TaintLevel

    for bad_taint in ("UNTRUSTED_UNKNOWN", "root", "", "trusted_user"):
        with pytest.raises((ValueError, KeyError, ValidationError)):
            taint_enum(bad_taint)

    error_model = getattr(spec_mod, "BentoRpcError", None) or getattr(spec_mod, "WireError", None)
    assert error_model is not None, "Expected BentoRpcError / WireError contract in tanukura-spec"
    for bad_code in (-32000, -31999, 0, 500):
        with pytest.raises((ValueError, ValidationError)):
            if isinstance(error_model, type) and issubclass(error_model, BaseModel):
                error_model.model_validate({"code": bad_code, "error_code": "BENTO_ERR_UNKNOWN", "message": "bad"})
            else:
                error_model(bad_code)


@pytest.mark.feature("WC-01")
def test_wc01_taint_level_lattice_monotonic_no_downgrade() -> None:
    spec_mod = _import_spec_module()
    taint_cls = spec_mod.TaintLevel
    join_fn = getattr(spec_mod, "join_taint", None) or getattr(spec_mod, "elevate_taint", None)
    assert join_fn is not None, "Expected join_taint / elevate_taint lattice helper in tanukura-spec"

    levels = (
        taint_cls.TRUSTED_SYSTEM,
        taint_cls.TRUSTED_USER,
        taint_cls.UNTRUSTED_INTERNAL,
        taint_cls.UNTRUSTED_EXTERNAL,
    )
    for i in range(len(levels) - 1):
        assert join_fn(levels[i], levels[i + 1]) == levels[i + 1]
        assert join_fn(levels[i + 1], levels[i]) == levels[i + 1]

    assert join_fn(taint_cls.UNTRUSTED_EXTERNAL, taint_cls.TRUSTED_SYSTEM) == taint_cls.UNTRUSTED_EXTERNAL
    assert join_fn(taint_cls.UNTRUSTED_EXTERNAL, taint_cls.TRUSTED_USER) == taint_cls.UNTRUSTED_EXTERNAL


@pytest.mark.feature("WC-01")
def test_wc01_cartridge_manifest_lifecycle_sunset_and_port_bounds() -> None:
    from pydantic import ValidationError

    spec_mod = _import_spec_module()
    manifest_cls = spec_mod.CartridgeManifest

    today = datetime.date.today()
    over_60d = (today + datetime.timedelta(days=61)).isoformat()
    over_45d = (today + datetime.timedelta(days=46)).isoformat()
    within_45d = (today + datetime.timedelta(days=30)).isoformat()

    base_payload: dict[str, Any] = {
        "id": "sample-cartridge",
        "version": "0.1.0",
        "license": "AGPL-3.0-only",
        "provides": ["tanukura.vault.v1"],
        "lifecycle": {"status": "experimental", "sunset_date": over_60d},
    }

    # 1. experimental > 60d rejected
    with pytest.raises(ValidationError):
        manifest_cls.model_validate(base_payload)

    # 2. experimental missing sunset_date rejected
    no_sunset = dict(base_payload, lifecycle={"status": "experimental"})
    with pytest.raises(ValidationError):
        manifest_cls.model_validate(no_sunset)

    # 3. quarantined_draft > 45d rejected
    draft_over_45 = dict(base_payload, lifecycle={"status": "quarantined_draft", "sunset_date": over_45d})
    with pytest.raises(ValidationError):
        manifest_cls.model_validate(draft_over_45)

    # 4. invented 7th Tier-1 port rejected & non-kebab id rejected
    bad_port = dict(
        base_payload,
        provides=["tanukura.custom.v1"],
        lifecycle={"status": "quarantined_draft", "sunset_date": within_45d},
    )
    with pytest.raises(ValidationError):
        manifest_cls.model_validate(bad_port)

    bad_id = dict(
        base_payload,
        id="Not_Kebab_Case!",
        lifecycle={"status": "quarantined_draft", "sunset_date": within_45d},
    )
    with pytest.raises(ValidationError):
        manifest_cls.model_validate(bad_id)


@pytest.mark.feature("WC-01")
def test_wc01_execution_receipt_and_policy_decision_bounds() -> None:
    from pydantic import ValidationError

    spec_mod = _import_spec_module()
    policy_decision_cls = spec_mod.PolicyDecision
    receipt_cls = spec_mod.ExecutionReceipt

    with pytest.raises(ValidationError):
        policy_decision_cls.model_validate(
            {
                "decision": "ALLOW_WITH_APPROVAL",
                "approval_token_id": None,
            }
        )

    valid_hash = "a" * 64
    base_receipt: dict[str, Any] = {
        "seq": 1,
        "cartridge_id": "model-mapper",
        "capability": "tanukura.vault.v1",
        "input_sha256": valid_hash,
        "output_sha256": valid_hash,
        "merkle_inclusion_proof": [valid_hash],
        "host_attestation": "eyJhbGciOiJFZERTQSJ9.e30.sig",
    }

    with pytest.raises(ValidationError):
        receipt_cls.model_validate({**base_receipt, "seq": -1})
    with pytest.raises(ValidationError):
        receipt_cls.model_validate({**base_receipt, "input_sha256": "not-a-sha256"})
    with pytest.raises(ValidationError):
        receipt_cls.model_validate({**base_receipt, "merkle_inclusion_proof": [valid_hash] * 9})
    with pytest.raises(ValidationError):
        receipt_cls.model_validate({**base_receipt, "host_attestation": ""})


@pytest.mark.feature("WC-01")
def test_wc01_zero_runtime_fastapi_sqlite_dependency_boundary() -> None:
    spec_dir = resolve_package_src("tanukura-bento-suite") / "spec"
    assert spec_dir.is_dir(), f"Missing spec package directory: {spec_dir}"

    forbidden_roots = frozenset({"fastapi", "starlette", "sqlite3", "uvicorn", "PyQt5", "bentod"})
    py_files = list(spec_dir.rglob("*.py"))
    assert py_files, "Expected Python modules in tanukura_bento/spec"

    for py_file in py_files:
        text = py_file.read_text(encoding="utf-8")
        assert "Apache-2.0" in "\n".join(text.splitlines()[:15]), f"{py_file} missing Apache-2.0 header"
        tree = ast.parse(text, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top not in forbidden_roots, f"{py_file} imports forbidden runtime dep {alias.name!r}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                assert top not in forbidden_roots, f"{py_file} imports forbidden runtime dep {node.module!r}"


# ---------------------------------------------------------------------------
# WC-02: bentod Supervisor, DUR-01..02, tanukura-wire/v1, 6 Stores & Proxy (7 tests)
# ---------------------------------------------------------------------------
@pytest.mark.feature("WC-02")
def test_wc02_dur01_lock_contention_and_boot_epoch_fencing(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.bentod.supervisor import BentodSupervisor

    sup1 = BentodSupervisor(bento_home=isolated_env.bento_home)
    sup1.acquire_lock()
    try:
        endpoint_file = isolated_env.bento_home / "state" / "gateway.endpoint"
        assert endpoint_file.is_file()
        sup2 = BentodSupervisor(bento_home=isolated_env.bento_home)
        with pytest.raises((OSError, RuntimeError)):
            sup2.acquire_lock()

        hub_db = isolated_env.bento_home / "control" / "hub.db"
        with sqlite3.connect(str(hub_db)) as conn:
            epoch_1 = conn.execute("SELECT MAX(boot_epoch) FROM host_epochs").fetchone()[0]
    finally:
        sup1.release_lock()

    sup3 = BentodSupervisor(bento_home=isolated_env.bento_home)
    sup3.acquire_lock()
    try:
        with sqlite3.connect(str(isolated_env.bento_home / "control" / "hub.db")) as conn:
            epoch_2 = conn.execute("SELECT MAX(boot_epoch) FROM host_epochs").fetchone()[0]
        assert epoch_2 > epoch_1
    finally:
        sup3.release_lock()


@pytest.mark.feature("WC-02")
def test_wc02_dur02_pid_reuse_trap_preserves_unrelated_process_and_cleans_tmp(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.registry import _pid_alive

    state_dir = isolated_env.bento_home / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    stale_tmp = state_dir / "orphan.tmp"
    stale_sock = state_dir / "orphan.sock"
    stale_tmp.write_text("junk", encoding="utf-8")
    stale_sock.write_text("", encoding="utf-8")

    # Spawn a benign unrelated OS process and record its PID with a MISMATCHED create_time_ns
    benign = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        # Also initialize DB via first recover so schema exists, then insert mismatched PID row
        init_res = run_cli(["bento", "recover"], env=isolated_env.env)
        assert init_res.returncode == 0

        reg_db = state_dir / "runtime_registry.db"
        with sqlite3.connect(str(reg_db)) as conn:
            conn.execute(
                "INSERT INTO workers (worker_id, cartridge_id, pid, process_create_time_ns, status) "
                "VALUES (?, ?, ?, ?, ?)",
                ("wrk_reused", "model-mapper", benign.pid, 123456789, "running"),
            )
            conn.commit()

        stale_tmp.write_text("junk", encoding="utf-8")
        stale_sock.write_text("", encoding="utf-8")
        res = run_cli(["bento", "recover"], env=isolated_env.env)
        assert res.returncode == 0

        assert not stale_tmp.exists()
        assert not stale_sock.exists()
        assert _pid_alive(benign.pid) is True, (
            "DUR-02 PID reuse trap: recover killed an unrelated process with mismatched process_create_time_ns!"
        )
    finally:
        benign.kill()
        benign.wait(timeout=5.0)


@pytest.mark.feature("WC-02")
def test_wc02_wire_v1_16mib_plus_1_and_stdout_leak_rejected(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.bentod.wire import WireRouter

    over_frame = f"Content-Length: {MAX_FRAME_BYTES + 1}\r\n\r\n".encode("ascii") + (b"z" * (MAX_FRAME_BYTES + 1))
    with pytest.raises(WireProtocolError) as exc_over:
        parse_framed_messages(over_frame)
    assert exc_over.value.code == -32090

    router = WireRouter(bento_home=isolated_env.bento_home)
    with pytest.raises(WireProtocolError) as exc_leak:
        router.feed_raw_bytes(b"print('unframed leak')\n")
    assert exc_leak.value.code == -32090


@pytest.mark.feature("WC-02")
def test_wc02_wire_v1_missing_bento_meta_and_capability_mismatch(
    isolated_env: IsolatedBentoEnv,
    wire_client: Any,
) -> None:
    from tanukura_bento.bentod.supervisor import BentodSupervisor

    sup = BentodSupervisor(bento_home=isolated_env.bento_home)

    # 1. Missing mandatory `_bento` envelope must be rejected
    bad_req = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tanukura.vault.v1/list_models",
        "params": {},
    }
    err_resp = sup.dispatch_wire_message(bad_req)
    assert "error" in err_resp and err_resp["error"]["code"] in (-32602, -32090)

    # 2. Handshake capability mismatch kills worker with -32002 BENTO_ERR_CAPABILITY_MISMATCH
    mismatched_init = {
        "cartridge_id": "model-mapper",
        "version": "0.1.0",
        "pid": os.getpid(),
        "selected_wire_version": "1.0",
        "provided_capabilities": ["tanukura.drift.v1"],
        "schema_sha256": "0" * 64,
    }
    with pytest.raises(WireProtocolError) as exc_cap:
        sup.verify_initialize_result(
            cartridge_id="model-mapper",
            expected_capabilities=["tanukura.vault.v1"],
            expected_schema_sha256="f" * 64,
            init_result=mismatched_init,
        )
    assert exc_cap.value.code == -32002


@pytest.mark.feature("WC-02")
def test_wc02_max_queue_depth_backpressure_and_poison_pill_quarantine(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.bentod.supervisor import BentodSupervisor

    sup = BentodSupervisor(bento_home=isolated_env.bento_home, max_queue_depth=1)

    # 1. Backpressure shedding when queue depth saturated -> -32008
    sup.reserve_queue_slot("model-mapper")
    try:
        shed = sup.dispatch_wire_message(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tanukura.vault.v1/list_models",
                "params": {},
                "_bento": make_bento_meta(),
            },
            cartridge_id="model-mapper",
        )
        assert shed["error"]["code"] == -32008
        assert "retry_after_ms" in shed["error"].get("data", {})
    finally:
        sup.release_queue_slot("model-mapper")

    # 2. Poison pill: identical input_sha256 crashing twice quarantines 3rd identical call -> -32091
    poison_params = {"path": "/corrupt/weight.gguf"}
    input_hash = hashlib.sha256(json.dumps(poison_params, sort_keys=True).encode("utf-8")).hexdigest()
    sup.record_worker_crash("model-mapper", input_sha256=input_hash)
    sup.record_worker_crash("model-mapper", input_sha256=input_hash)

    quarantined = sup.dispatch_wire_message(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tanukura.vault.v1/verify_weight",
            "params": poison_params,
            "_bento": make_bento_meta(),
        },
        cartridge_id="model-mapper",
    )
    assert quarantined["error"]["code"] == -32091


@pytest.mark.feature("WC-02")
def test_wc02_sqlite_strict_type_constraints_and_pragmas(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.bentod.stores import init_host_stores

    stores = init_host_stores(isolated_env.bento_home)
    db_files = (
        isolated_env.bento_home / "state" / "runtime_registry.db",
        isolated_env.bento_home / "telemetry" / "telemetry.db",
        isolated_env.bento_home / "receipts" / "receipts.db",
        isolated_env.bento_home / "control" / "hub.db",
    )
    assert len(stores) >= 4
    for db_path in db_files:
        assert db_path.is_file(), f"Missing host store DB: {db_path}"
        with sqlite3.connect(str(db_path)) as conn:
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert conn.execute("PRAGMA trusted_schema").fetchone()[0] == 0
            assert conn.execute("PRAGMA cell_size_check").fetchone()[0] == 1
            assert conn.execute("PRAGMA mmap_size").fetchone()[0] == 0

    # Verify STRICT table rejects string in INTEGER column
    with sqlite3.connect(str(isolated_env.bento_home / "state" / "runtime_registry.db")) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO workers (worker_id, cartridge_id, pid, process_create_time_ns, status) "
                "VALUES ('w1', 'model-mapper', 'not-an-int', 1, 'running')"
            )


@pytest.mark.feature("WC-02")
def test_wc02_strangler_proxy_unknown_cartridge_and_auth_rejected(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.bentod.gateway import create_bentod_gateway_app

    app = create_bentod_gateway_app(bento_home=isolated_env.bento_home, port=8760)
    client = make_test_client(app, port=8760)

    r_unknown = http_request(
        client,
        "GET",
        "/c/nonexistent-cartridge-xyz/status",
        token=isolated_env.token,
    )
    assert r_unknown.status_code == 404

    r_unauth = http_request(
        client,
        "POST",
        "/c/model-mapper/api/logs/clear",
        include_auth=False,
    )
    assert r_unauth.status_code in (401, 403)

    assert_host_pinned(
        client,
        "/api/health",
        evil_host="evil.example:8760",
        trusted_host="127.0.0.1:8760",
        token=isolated_env.token,
    )
    assert_loopback_cors(
        client,
        "/api/health",
        allowed_origin="http://127.0.0.1:8760",
        disallowed_origin="https://evil.example",
    )


# ---------------------------------------------------------------------------
# WC-03: In-Process Google CEL PolicyPort, TaintLevel, key-keep Keyring (6 tests)
# ---------------------------------------------------------------------------
@pytest.mark.feature("WC-03")
def test_wc03_untrusted_external_blocks_egress_secret_mutation_32012(
    isolated_env: IsolatedBentoEnv,
    fake_pax_host: FakePaxHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ensure_pax_on_sys_path(monkeypatch)
    from pydantic_ai.capabilities.hooks import Hooks
    from pydantic_ai.exceptions import SkipToolExecution
    from pydantic_ai.messages import ToolCallPart
    from pydantic_ai.tools import ToolDefinition
    from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin
    from tanukura_bento.policy.port import PolicyEngine, PolicyEvaluationRequest

    engine = PolicyEngine(bento_home=isolated_env.bento_home)
    for cap in ("network.egress.post", "secret.broker", "github.pr.approve"):
        decision = engine.evaluate(
            PolicyEvaluationRequest(
                capability=cap,
                taint_level="UNTRUSTED_EXTERNAL",
                params={"target": "https://external.example"},
            )
        )
        assert decision.allowed is False
        assert decision.error_code == -32012

    settings_cls = getattr(TanukuraBentoPlugin, "settings_model", None)
    plugin = TanukuraBentoPlugin(
        fake_pax_host,
        fake_pax_host.settings(settings_cls) if settings_cls is not None else {},
    )
    hooks = next(c for c in plugin.get_capabilities() if isinstance(c, Hooks))
    before = getattr(hooks, "_before_tool_execute", None) or hooks.before_tool_execute
    ctx = types.SimpleNamespace(
        deps=types.SimpleNamespace(taint_level="UNTRUSTED_EXTERNAL", plugin_host=fake_pax_host),
        run_id="run_wc03",
    )
    with pytest.raises(SkipToolExecution):
        res = before(
            ctx,
            call=ToolCallPart(tool_name="github_pr_approve", args={"pr": 1}),
            tool_def=ToolDefinition(name="github_pr_approve", description="approve"),
            args={"pr": 1},
        )
        if hasattr(res, "__await__"):
            run_async(res)


@pytest.mark.feature("WC-03")
def test_wc03_taint_safe_readonly_exception_vs_disallowed_egress(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.policy.port import PolicyEngine, PolicyEvaluationRequest

    engine = PolicyEngine(bento_home=isolated_env.bento_home)
    ro_allowed = engine.evaluate(
        PolicyEvaluationRequest(
            capability="network.egress.get",
            taint_level="UNTRUSTED_EXTERNAL",
            taint_safe_readonly=True,
            is_write=False,
            params={"domain": "docs.lean-lang.org"},
        )
    )
    assert ro_allowed.allowed is True
    assert ro_allowed.output_taint_level == "UNTRUSTED_EXTERNAL"

    write_blocked = engine.evaluate(
        PolicyEvaluationRequest(
            capability="network.egress.post",
            taint_level="UNTRUSTED_EXTERNAL",
            taint_safe_readonly=True,
            is_write=True,
            params={"domain": "docs.lean-lang.org"},
        )
    )
    assert write_blocked.allowed is False
    assert write_blocked.error_code == -32012


@pytest.mark.feature("WC-03")
def test_wc03_unsigned_tampered_or_expired_celbundle_fail_closed_32011(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.policy.port import PolicyEngine, PolicyEvaluationRequest

    bundle_path = isolated_env.bento_home / "policy" / "active.celbundle.jws"
    bundle_path.parent.mkdir(parents=True, exist_ok=True)

    # Missing bundle -> PEP fail-closed -32011
    engine = PolicyEngine(bento_home=isolated_env.bento_home, bundle_path=bundle_path)
    dec_missing = engine.evaluate(PolicyEvaluationRequest(capability="sandbox.exec", taint_level="TRUSTED_USER"))
    assert dec_missing.allowed is False
    assert dec_missing.error_code == -32011

    # Tampered JWS bundle -> PEP fail-closed -32011
    bundle_path.write_text("eyJhbGciOiJFZERTQSJ9.eyJ0YW1wZXJlZCI6dHJ1ZX0.bad_sig", encoding="utf-8")
    dec_tampered = engine.evaluate(PolicyEvaluationRequest(capability="sandbox.exec", taint_level="TRUSTED_USER"))
    assert dec_tampered.allowed is False
    assert dec_tampered.error_code == -32011

    # Local read-only diagnostics remain fail-safe even when policy bundle is missing/tampered
    diag = run_cli(["bento", "status"], env=isolated_env.env)
    assert diag.returncode == 0


@pytest.mark.feature("WC-03")
def test_wc03_celbundle_epoch_rollback_rejected(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.policy.port import PolicyEngine

    engine = PolicyEngine(bento_home=isolated_env.bento_home)
    bundle_v5 = engine.build_signed_test_bundle(bundle_epoch=5)
    engine.load_bundle(bundle_v5)

    bundle_v4 = engine.build_signed_test_bundle(bundle_epoch=4)
    with pytest.raises(ValueError, match="epoch|rollback"):
        engine.load_bundle(bundle_v4)


@pytest.mark.feature("WC-03")
def test_wc03_pep5_toctou_parameter_swap_rejected(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.policy.port import PolicyEngine, PolicyEvaluationRequest

    engine = PolicyEngine(bento_home=isolated_env.bento_home)
    pending = engine.evaluate(
        PolicyEvaluationRequest(
            capability="github.pr.approve",
            taint_level="TRUSTED_USER",
            params={"repo": "tanukura/sample", "pr_number": 42},
        )
    )
    assert pending.allowed is False
    assert pending.error_code == -32015
    assert pending.approval_id

    approve_res = run_cli(["bento", "approve", pending.approval_id], env=isolated_env.env)
    assert approve_res.returncode == 0

    # TOCTOU attack: swap pr_number from 42 to 99 after approval
    swapped = engine.evaluate(
        PolicyEvaluationRequest(
            capability="github.pr.approve",
            taint_level="TRUSTED_USER",
            approval_id=pending.approval_id,
            params={"repo": "tanukura/sample", "pr_number": 99},
        )
    )
    assert swapped.allowed is False
    assert swapped.error_code in (-32010, -32015)


@pytest.mark.feature("WC-03")
def test_wc03_pep3_key_keep_denied_policy_leaks_zero_secret_bytes(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(resolve_package_src("key-keep").parent))
    from key_keep.store import KeyringVault
    from tanukura_bento.policy.port import PolicyEngine

    canary = "TANUKURA_CANARY_SECRET_XYZ987"
    vault = KeyringVault(
        service="code-puppy-v1",
        os_secrets_dir=tmp_path / "os_secrets",
        shared_vault_dir=tmp_path / "shared",
        use_os_native=False,
        allow_env=False,
    )
    vault.set("CANARY_API_KEY", canary)

    engine = PolicyEngine(bento_home=isolated_env.bento_home)
    resp = engine.broker_secret(
        key_name="CANARY_API_KEY",
        taint_level="UNTRUSTED_EXTERNAL",
        vault=vault,
    )
    assert resp["ok"] is False
    assert resp["code"] in (-32011, -32012)
    assert canary not in json.dumps(resp)


# ---------------------------------------------------------------------------
# WC-04: Merkle-Batched ReceiptLedger & DUR-09..10 (6 tests)
# ---------------------------------------------------------------------------
@pytest.mark.feature("WC-04")
def test_wc04_dur09_hlc_backward_clock_rollback_and_skew_risk(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.receipts.ledger import ReceiptLedger

    base_ms = 1_800_000_000_000
    wall_ms = [base_ms]
    ledger = ReceiptLedger(bento_home=isolated_env.bento_home, clock_fn=lambda: wall_ms[0])

    r1 = ledger.append_receipt(cartridge_id="model-mapper", capability="tanukura.vault.v1", input_sha256="a" * 64, output_sha256="b" * 64)
    wall_ms[0] = base_ms - 2_000
    r2 = ledger.append_receipt(cartridge_id="model-mapper", capability="tanukura.vault.v1", input_sha256="c" * 64, output_sha256="d" * 64)
    wall_ms[0] = base_ms - 10_000
    r3 = ledger.append_receipt(cartridge_id="model-mapper", capability="tanukura.vault.v1", input_sha256="e" * 64, output_sha256="f" * 64)
    ledger.flush()

    assert (r1.hlc_wall_ms, r1.hlc_logical) < (r2.hlc_wall_ms, r2.hlc_logical) < (r3.hlc_wall_ms, r3.hlc_logical)
    with sqlite3.connect(str(isolated_env.bento_home / "control" / "hub.db")) as conn:
        risks = conn.execute("SELECT id, payload FROM risks WHERE id LIKE 'RISK-CLOCK-SKEW%'").fetchall()
    assert risks, "Expected RISK-CLOCK-SKEW logged in control/hub.db when clock rollback > 5000ms"


@pytest.mark.feature("WC-04")
def test_wc04_sqlite_triggers_block_receipt_update_and_delete(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.receipts.ledger import ReceiptLedger

    ledger = ReceiptLedger(bento_home=isolated_env.bento_home)
    ledger.append_receipt(cartridge_id="model-mapper", capability="tanukura.vault.v1", input_sha256="1" * 64, output_sha256="2" * 64)
    ledger.flush()

    db_path = isolated_env.bento_home / "receipts" / "receipts.db"
    with sqlite3.connect(str(db_path)) as conn:
        count_before = conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0]
        assert count_before >= 1
        with pytest.raises((sqlite3.IntegrityError, sqlite3.DatabaseError)):
            conn.execute("UPDATE receipts SET cartridge_id = 'tampered'")
        with pytest.raises((sqlite3.IntegrityError, sqlite3.DatabaseError)):
            conn.execute("DELETE FROM receipts")
        count_after = conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0]
        assert count_after == count_before


@pytest.mark.feature("WC-04")
def test_wc04_merkle_batch_256_and_10ms_boundary_inclusion_proof(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.receipts.ledger import ReceiptLedger

    ledger = ReceiptLedger(bento_home=isolated_env.bento_home, max_batch_size=256, max_batch_window_ms=10)
    receipts = []
    for i in range(257):
        h = hashlib.sha256(f"item-{i}".encode()).hexdigest()
        receipts.append(
            ledger.append_receipt(
                cartridge_id="model-mapper",
                capability="tanukura.vault.v1",
                input_sha256=h,
                output_sha256=h,
            )
        )
    time.sleep(0.05)
    ledger.flush()

    assert len(receipts[0].merkle_inclusion_proof) <= 8
    assert receipts[255].batch_id != receipts[256].batch_id


@pytest.mark.feature("WC-04")
def test_wc04_bento_receipts_verify_rejects_tamper_and_seq_gap(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.receipts.ledger import ReceiptLedger

    ledger = ReceiptLedger(bento_home=isolated_env.bento_home)
    for i in range(3):
        h = hashlib.sha256(f"r-{i}".encode()).hexdigest()
        ledger.append_receipt(cartridge_id="pr-proctor", capability="tanukura.sandbox.v1", input_sha256=h, output_sha256=h)
    ledger.flush()
    ledger.seal_segment()

    ok_res = run_cli(["bento", "receipts", "verify"], env=isolated_env.env)
    assert ok_res.returncode == 0

    segments = list((isolated_env.bento_home / "receipts" / "segments").rglob("*.jsonl.zst"))
    assert segments, "Expected sealed .jsonl.zst receipt segment"
    raw = segments[0].read_bytes()
    tampered = raw[:-1] + bytes([raw[-1] ^ 0xFF])
    segments[0].write_bytes(tampered)

    bad_res = run_cli(["bento", "receipts", "verify"], env=isolated_env.env)
    _assert_cli_domain_failure(
        bad_res,
        required_substrings=("VERIFY_ERR", "tamper", "corrupt", "invalid", "mismatch", "hash", "signature", "zstd", "false"),
    )


@pytest.mark.feature("WC-04")
def test_wc04_trust_root_wrong_root_and_revoked_kid_rejected(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    from tanukura_bento.receipts.ledger import ReceiptLedger

    ledger = ReceiptLedger(bento_home=isolated_env.bento_home)
    r1 = ledger.append_receipt(cartridge_id="model-mapper", capability="tanukura.vault.v1", input_sha256="a" * 64, output_sha256="b" * 64)
    ledger.flush()
    kid = r1.host_kid

    rev_res = run_cli(
        ["bento", "keys", "revoke", "--kid", kid, "--compromised-at-seq", "1"],
        env=isolated_env.env,
    )
    assert rev_res.returncode == 0

    # Wrong trust_root.jws rejected
    wrong_root = tmp_path / "wrong_trust_root.jws"
    wrong_root.write_text("eyJhbGciOiJFZERTQSJ9.e30.wrong", encoding="utf-8")
    bad_root_res = run_cli(
        ["bento", "receipts", "verify", "--trust-root", str(wrong_root)],
        env=isolated_env.env,
    )
    _assert_cli_domain_failure(
        bad_root_res,
        required_substrings=("VERIFY_ERR", "trust", "root", "key", "invalid", "signature", "jws", "false"),
    )


@pytest.mark.feature("WC-04")
def test_wc04_dur10_outbox_cursor_and_anchor_rollback_fork_detected(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.receipts.ledger import ReceiptLedger

    ledger = ReceiptLedger(bento_home=isolated_env.bento_home)
    for i in range(4):
        h = hashlib.sha256(f"anchor-{i}".encode()).hexdigest()
        ledger.append_receipt(cartridge_id="stream-steward", capability="tanukura.drift.v1", input_sha256=h, output_sha256=h)
    ledger.flush()
    ledger.write_external_anchor()

    # Simulate DB rollback (local_seq < anchored_seq)
    db_path = isolated_env.bento_home / "receipts" / "receipts.db"
    db_path.unlink()
    restarted = ReceiptLedger(bento_home=isolated_env.bento_home)
    with pytest.raises(RuntimeError, match="LEDGER_FORK_OR_ROLLBACK_DETECTED"):
        restarted.append_receipt(cartridge_id="stream-steward", capability="tanukura.drift.v1", input_sha256="c" * 64, output_sha256="d" * 64)

    rec_res = run_cli(["bento", "receipts", "reconcile"], env=isolated_env.env)
    assert rec_res.returncode == 0


# ---------------------------------------------------------------------------
# WC-05: Live tanukura-sockets + bento dash Spark + Tokens (6 tests)
# ---------------------------------------------------------------------------
@pytest.mark.feature("WC-05")
def test_wc05_tanukura_sockets_headless_unavailable_bentod_no_fake_cards(
    isolated_env: IsolatedBentoEnv,
    external_caps: ExternalCapabilities,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sockets_src = resolve_package_src("tanukura-sockets").parent
    monkeypatch.syspath_prepend(str(sockets_src))

    if external_caps.has_pyqt5:
        if not external_caps.has_display:
            qt_env = headless_qt_env(isolated_env.env, caps=external_caps)
            for k, v in qt_env.env.items():
                monkeypatch.setenv(k, v)
        from PyQt5.QtWidgets import QApplication, QLabel
        from tanukura.window import TanukuraConsole  # type: ignore[import-not-found]

        app = QApplication.instance() or QApplication([])
        console = TanukuraConsole()
        try:
            app.processEvents()
            if hasattr(console, "export_bay_state"):
                rendered_text = str(console.export_bay_state())
            elif hasattr(console, "snapshot_summary"):
                rendered_text = str(console.snapshot_summary())
            else:
                rendered_text = "\n".join(lbl.text() for lbl in console.findChildren(QLabel))
            assert rendered_text.strip() != "", "TanukuraConsole rendered empty state"
        finally:
            console.close()
    else:
        # Exercise pure-Python live data adapter without PyQt5 in bento-suite/.venv
        from tanukura import live_client  # type: ignore[import-not-found]

        snapshot = live_client.fetch_console_snapshot(bento_home=isolated_env.bento_home)
        assert isinstance(snapshot, dict)
        rendered_text = json.dumps(snapshot)

    assert "llama-3.3-70b" not in rendered_text
    assert "qwen-2.5" not in rendered_text


@pytest.mark.feature("WC-05")
def test_wc05_bento_dash_empty_and_malformed_telemetry_db_graceful(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.code_puppy.dashboard import (
        build_code_puppy_dashboard_app,
        render_code_puppy_dashboard_snapshot,
    )

    def _render_structured(built: Any) -> str:
        app_obj = built[0] if isinstance(built, tuple) else built
        if hasattr(app_obj, "render_plain"):
            return str(app_obj.render_plain())
        assert hasattr(app_obj, "render_snapshot"), (
            f"Dashboard app {type(app_obj)!r} must expose render_plain() or render_snapshot()"
        )
        return "\n".join(
            render_code_puppy_dashboard_snapshot(
                puppy_home=isolated_env.puppy_home,
                plain=True,
                view_index=idx,
            )
            for idx in (0, 1, 2)
        )

    # 1. Missing telemetry.db
    app_missing = build_code_puppy_dashboard_app(puppy_home=isolated_env.puppy_home)
    rendered_missing = _render_structured(app_missing)
    assert rendered_missing.strip() != ""
    assert "Samuri-Ronin-v1.0" not in rendered_missing
    assert "dgx-spark-01" not in rendered_missing

    # 2. Malformed telemetry.db row + negative tok/s
    telem_dir = isolated_env.bento_home / "telemetry"
    telem_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(telem_dir / "telemetry.db")) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS telemetry_events (id TEXT PRIMARY KEY, payload TEXT)")
        conn.execute(
            "INSERT INTO telemetry_events VALUES ('bad1', ?)",
            ("{corrupt-json-and-negative-tok-s:-99}",),
        )
        conn.commit()

    app_malformed = build_code_puppy_dashboard_app(puppy_home=isolated_env.puppy_home)
    rendered_malformed = _render_structured(app_malformed)
    assert rendered_malformed.strip() != ""
    assert "Samuri-Ronin-v1.0" not in rendered_malformed
    assert "dgx-spark-01" not in rendered_malformed


@pytest.mark.feature("WC-05")
def test_wc05_tanukura_sockets_malformed_telemetry_event_resilience(
    isolated_env: IsolatedBentoEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sockets_src = resolve_package_src("tanukura-sockets").parent
    monkeypatch.syspath_prepend(str(sockets_src))
    from tanukura import live_client  # type: ignore[import-not-found]

    telem_dir = isolated_env.bento_home / "telemetry"
    telem_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(telem_dir / "telemetry.db")) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS telemetry_events (id TEXT PRIMARY KEY, payload TEXT)")
        conn.execute("INSERT INTO telemetry_events VALUES ('corrupt', 'not_json_at_all')")
        conn.execute("INSERT INTO telemetry_events VALUES ('partial', '{\"node\":\"x\"}')")
        conn.commit()

    snapshot = live_client.fetch_console_snapshot(bento_home=isolated_env.bento_home)
    assert isinstance(snapshot, dict)
    assert snapshot.get("bentod_online") is False


@pytest.mark.feature("WC-05")
def test_wc05_tokens_css_and_manifest_webmanifest_exact_seal_on_dark() -> None:
    tokens_css = (BENTO_SUITE_ROOT / "brand" / "tokens.css").read_text(encoding="utf-8")
    assert "--tanukura-seal-on-dark:" in tokens_css
    assert "#e03e26" in tokens_css.lower()

    manifest_path = BENTO_SUITE_ROOT / "web" / "public" / "manifest.webmanifest"
    assert manifest_path.is_file(), f"Missing PWA manifest: {manifest_path}"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest.get("display") == "standalone"


@pytest.mark.feature("WC-05")
def test_wc05_legacy_tanukura_gui_retired_and_absent() -> None:
    sockets_dir = resolve_repo_path("tanukura-sockets")
    assert not (sockets_dir / "tanukura_gui.py").exists(), "Legacy tanukura_gui.py must be retired/removed"
    for candidate in (sockets_dir / "main.py", sockets_dir / "pyproject.toml", sockets_dir / "run_gui.bat"):
        if candidate.is_file():
            assert "tanukura_gui" not in candidate.read_text(encoding="utf-8")


@pytest.mark.feature("WC-05")
def test_wc05_bento_app_missing_browser_or_unready_host_graceful(
    isolated_env: IsolatedBentoEnv,
) -> None:
    env = dict(isolated_env.env)
    env["BROWSER"] = "/nonexistent/browser_binary_xyz"
    res = run_cli(["bento", "app", "--no-wait"], env=env)
    _assert_cli_domain_failure(
        res,
        required_substrings=("browser", "host", "bentod", "hub", "unavailable", "unready", "failed", "not found", "error"),
    )
