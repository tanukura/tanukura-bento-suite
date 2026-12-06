"""Unit and integration tests for M3.3 (`WC-03`): CEL `PolicyPort`, `TaintLevel`, `key-keep` & `PEP-1..5`."""

from __future__ import annotations

import ast
import json
import os
import sqlite3
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from tanukura_bento.auth import get_bento_token
from tanukura_bento.cli import app as bento_cli
from tanukura_bento.code_puppy.pax_plugin import (
    TanukuraBentoPlugin,
    TanukuraPluginSettings,
    _StubSkipToolExecution,
)
from tanukura_bento.gateway.app import create_gateway_app
from tanukura_bento.policy import (
    CELPolicyPort,
    CelPolicyPort,
    PolicyEngine,
    PolicyEvaluationRequest,
    PolicyPort,
    TaintLevel,
    approve_pending_approval,
    broker_secret,
    canonical_sha256,
    canonicalize_jcs,
    compile_cel,
    evaluate_cel_ast,
    generate_ed25519_keypair,
    sign_jws_eddsa,
    verify_cartridge_trust,
    verify_jws_eddsa,
)
from tanukura_bento.supervisor.breaker import BentodSupervisor
from tanukura_bento.supervisor.runner import ContainedWorkerHandle
from tanukura_spec.governance import PolicyDecision

SRC_ROOT = Path(__file__).resolve().parent.parent / "src" / "tanukura_bento"
REPO_ROOT = Path(__file__).resolve().parent.parent
_KK_TOOLS_SRC = REPO_ROOT.parent / "tanukura-tools" / "key-keep" / "src"
KEY_KEEP_SRC = _KK_TOOLS_SRC if _KK_TOOLS_SRC.is_dir() else (REPO_ROOT.parent / "key-keep" / "src")

runner = CliRunner()


class _FakePaxHost:
    def __init__(self) -> None:
        self.name = "tanukura"
        self.plugins = SimpleNamespace(reload=self._reload)

    async def _reload(self, plugin_id: str) -> None:
        del plugin_id


class _FakeLedger:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def append_receipt(self, **kwargs: Any) -> dict[str, Any]:
        self.records.append(dict(kwargs))
        return dict(kwargs)


def test_wc03_jcs_and_cel_language_features_and_cached_latency() -> None:
    assert CelPolicyPort is PolicyEngine is CELPolicyPort is PolicyPort

    a = {"b": 1.0, "a": -0.0, "arr": [1, 2], "m": {"z": True, "k": "hi"}}
    b = {"m": {"k": "hi", "z": True}, "arr": [1, 2], "a": 0, "b": 1}
    assert canonicalize_jcs(a) == canonicalize_jcs(b)
    assert canonical_sha256(a) == canonical_sha256(b)

    expr = (
        'request.taint_level == "TRUSTED_USER" && '
        'taint_rank(request.taint_level) == 1 && '
        'request.op.startsWith("git.") && '
        'request.op.endsWith(".read") && '
        'request.op.contains("status") && '
        'request.op.matches("^git\\..*") && '
        '"a" in ["a", "b"] && '
        'size(request.tags) == 2 && '
        'request.tags.all(t, t != "forbidden") && '
        'request.tags.exists(t, t == "safe") && '
        '(1 + 2 * 3 > 5 ? true : false)'
    )
    ast_node = compile_cel(expr)
    ctx = {"request": {"taint_level": "TRUSTED_USER", "op": "git.status.read", "tags": ["safe", "ro"]}}
    assert evaluate_cel_ast(ast_node, ctx) is True

    # Cached AST evaluation latency benchmark (<200us average; generous ceiling to avoid CI noise)
    N = 500
    t0 = time.perf_counter()
    for _ in range(N):
        assert evaluate_cel_ast(ast_node, ctx) is True
    avg_us = ((time.perf_counter() - t0) * 1_000_000.0) / N
    assert avg_us < 200.0, f"Cached CEL AST eval too slow: {avg_us:.1f}us"


def test_wc03_lru_cache_ttl_and_atomic_invalidation(tmp_path: Path) -> None:
    bento_home = tmp_path / "bento_home"
    engine = PolicyEngine(bento_home=bento_home)

    req = PolicyEvaluationRequest(
        capability="tanukura.vault.v1",
        operation="list_models",
        taint_level="TRUSTED_USER",
    )
    d1 = engine.evaluate(req)
    assert d1.allowed is True
    assert len(engine._decision_cache) >= 1

    # Reloading bundle atomically invalidates decision cache
    b2 = engine.build_signed_test_bundle(bundle_epoch=2)
    engine.load_signed_bundle(b2)
    assert len(engine._decision_cache) == 0

    # Re-populate cache, then elevate taint -> invalidates cache
    engine.evaluate(req)
    assert len(engine._decision_cache) >= 1
    engine.record_taint("wfr_cache_1", TaintLevel.UNTRUSTED_EXTERNAL)
    assert len(engine._decision_cache) == 0


def test_wc03_signed_bundle_tamper_expiry_rollback_and_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bento_home = tmp_path / "bento_home"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))

    # 1. Missing explicit bundle_path fails closed (-32011) on PEP-1..5
    missing_path = bento_home / "policy" / "missing.celbundle.jws"
    eng_missing = PolicyEngine(bento_home=bento_home, bundle_path=missing_path)
    for pep in ("PEP-1", "PEP-2", "PEP-3", "PEP-4", "PEP-5"):
        dec = eng_missing.evaluate({"pep": pep, "capability": "tanukura.vault.v1", "operation": "list"})
        assert dec.decision == "DENY"
        assert dec.error_code == -32011
        PolicyDecision.model_validate(dec.model_dump())

    # Local diagnostics remain fail-safe even when policy bundle is missing/corrupt
    status_res = runner.invoke(bento_cli, ["status"])
    assert status_res.exit_code == 0

    # 2. Tampered JWS fails closed (-32011)
    bad_path = bento_home / "policy" / "bad.celbundle.jws"
    bad_path.parent.mkdir(parents=True, exist_ok=True)
    bad_path.write_text("eyJhbGciOiJFZERTQSJ9.eyJidW5kbGVfZXBvY2giOjF9.tampered", encoding="utf-8")
    eng_bad = PolicyEngine(bento_home=bento_home, bundle_path=bad_path)
    assert eng_bad.evaluate({"capability": "tanukura.vault.v1", "operation": "list"}).error_code == -32011

    # 3. Expired bundle fails closed (-32011)
    eng = PolicyEngine.default_local(bento_home=bento_home)
    expired_ts = (datetime.now(UTC) - timedelta(hours=200)).isoformat()
    expired_jws = eng.build_signed_test_bundle(
        bundle_epoch=2,
        max_staleness_ttl_hours=24,
        issued_at=expired_ts,
    )
    with pytest.raises(ValueError, match="expired"):
        eng.load_signed_bundle(expired_jws)

    # 4. Rollback protection via min_accepted_bundle_epoch in control/hub.db
    v5 = eng.build_signed_test_bundle(bundle_epoch=5)
    eng.load_signed_bundle(v5)
    assert eng.get_min_accepted_bundle_epoch() == 5

    v4 = eng.build_signed_test_bundle(bundle_epoch=4)
    with pytest.raises(ValueError, match="rollback"):
        eng.load_signed_bundle(v4)

    # Explicit admin rollback override succeeds
    res_override = eng.load_signed_bundle(v4, allow_rollback_override=True)
    assert res_override["bundle_epoch"] == 4

    # Deleting active bundle after initialization fails closed (-32011)
    eng.default_bundle_path.unlink()
    eng2 = PolicyEngine(bento_home=bento_home)
    assert eng2.evaluate({"capability": "tanukura.vault.v1", "operation": "list"}).error_code == -32011


def test_wc03_taint_lattice_propagation_readonly_and_declassification(tmp_path: Path) -> None:
    bento_home = tmp_path / "bento_home"
    ledger = _FakeLedger()
    engine = PolicyEngine(bento_home=bento_home, receipt_ledger=ledger)

    # Monotonic propagation per workflow_run_id
    wfr = "wfr_taint_chain"
    assert engine.record_taint(wfr, TaintLevel.TRUSTED_USER) == TaintLevel.TRUSTED_USER
    assert engine.record_taint(wfr, TaintLevel.UNTRUSTED_EXTERNAL) == TaintLevel.UNTRUSTED_EXTERNAL
    # Attempting to downgrade via TRUSTED_SYSTEM does not reduce monotonic taint
    assert engine.record_taint(wfr, TaintLevel.TRUSTED_SYSTEM) == TaintLevel.UNTRUSTED_EXTERNAL
    assert engine.get_taint(wfr) == TaintLevel.UNTRUSTED_EXTERNAL

    # Blocked mutation/egress even if caller claims TRUSTED_USER on same workflow_run_id
    blocked = engine.evaluate(
        cartridge_id="pr-proctor",
        operation="github.pr.approve",
        taint_level="TRUSTED_USER",
        workflow_run_id=wfr,
    )
    assert blocked.decision == "DENY"
    assert blocked.error_code == -32012
    assert blocked.output_taint_level == "UNTRUSTED_EXTERNAL"
    assert ledger.records and ledger.records[-1]["decision"] == "DENY"

    # taint_safe_readonly=True and is_write=False permitted, preserving UNTRUSTED_EXTERNAL output taint
    ro = engine.evaluate(
        capability="network.egress.get",
        taint_level="UNTRUSTED_EXTERNAL",
        taint_safe_readonly=True,
        is_write=False,
    )
    assert ro.allowed is True
    assert ro.output_taint_level == "UNTRUSTED_EXTERNAL"

    # Write with taint_safe_readonly=True still blocked (-32012)
    ro_write = engine.evaluate(
        capability="network.egress.post",
        taint_level="UNTRUSTED_EXTERNAL",
        taint_safe_readonly=True,
        is_write=True,
    )
    assert ro_write.allowed is False
    assert ro_write.error_code == -32012


def test_wc03_pep3_key_keep_code_puppy_v1_and_dur05(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if str(KEY_KEEP_SRC) not in sys.path:
        monkeypatch.syspath_prepend(str(KEY_KEEP_SRC))
    monkeypatch.setenv("KEY_KEEP_MASTER_KEY", "wc03-unit-master-key")
    from key_keep.store import KeyringVault

    bento_home = tmp_path / "bento_home"
    secret_val = "sk-wc03-canary-987654"
    vault = KeyringVault(
        service="code-puppy-v1",
        os_secrets_dir=tmp_path / "kk_os",
        shared_vault_dir=tmp_path / "kk_shared",
        use_os_native=False,
        use_systemd_creds=False,
        allow_env=False,
        require_vetted_aead=True,
    )
    assert vault.set("WC03_TEST_KEY", secret_val, share_globally=False).ok is True

    # Missing bundle fails closed (-32011) with zero secret bytes
    missing_eng = PolicyEngine(bento_home=bento_home, bundle_path=bento_home / "none.jws", vault=vault)
    fail_resp = missing_eng.broker_secret(key_name="WC03_TEST_KEY", taint_level="TRUSTED_USER")
    assert fail_resp["ok"] is False
    assert fail_resp["code"] == -32011
    assert fail_resp.secret_value is None
    assert secret_val not in json.dumps(fail_resp)

    # Active bundle: TRUSTED_USER allowed, UNTRUSTED_EXTERNAL blocked (-32012)
    eng = PolicyEngine.default_local(bento_home=bento_home, vault=vault)
    assert eng.broker_secret("WC03_TEST_KEY", taint_level="TRUSTED_USER", cartridge_id="pr-proctor") == secret_val
    resp_ok = eng.broker_secret(key_name="WC03_TEST_KEY", taint_level="TRUSTED_USER", cartridge_id="pr-proctor")
    assert resp_ok.decision == "ALLOW"
    assert resp_ok.secret_value == secret_val
    assert secret_val not in json.dumps(resp_ok)
    assert "WC03_TEST_KEY" not in os.environ

    resp_bad = eng.broker_secret(key_name="WC03_TEST_KEY", taint_level="UNTRUSTED_EXTERNAL", cartridge_id="pr-proctor")
    assert resp_bad["ok"] is False
    assert resp_bad["code"] == -32012
    assert resp_bad.secret_value is None
    assert secret_val not in json.dumps(resp_bad)

    with pytest.raises(PermissionError) as exc_info:
        broker_secret(
            "WC03_TEST_KEY",
            vault=vault,
            taint_level="UNTRUSTED_EXTERNAL",
            bento_home=bento_home,
        )
    assert getattr(exc_info.value, "code", None) == -32012


def test_wc03_pep5_pending_approvals_cli_and_toctou_protection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bento_home = tmp_path / "bento_home"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))
    ledger = _FakeLedger()
    eng = PolicyEngine(bento_home=bento_home, receipt_ledger=ledger)

    orig_params = {"repo": "tanukura/demo", "pr_number": 42}
    pending = eng.evaluate(
        cartridge_id="pr-proctor",
        operation="github.pr.approve",
        taint_level="TRUSTED_USER",
        params=orig_params,
    )
    assert pending.decision == "ALLOW_WITH_APPROVAL"
    assert pending.error_code == -32015
    aid = pending.approval_id
    assert aid

    # CLI `bento approve <id> --json`
    cli_res = runner.invoke(bento_cli, ["approve", aid, "--json"])
    assert cli_res.exit_code == 0, cli_res.stdout
    cli_data = json.loads(cli_res.stdout)
    assert cli_data["ok"] is True
    assert cli_data["status"] == "approved"

    # Unknown approval fails cleanly
    bad_cli = runner.invoke(bento_cli, ["approve", "apr_does_not_exist"])
    assert bad_cli.exit_code != 0

    # Verify hub.db persistence
    with sqlite3.connect(bento_home / "control" / "hub.db") as conn:
        row = conn.execute("SELECT status, approved_params_sha256 FROM pending_approvals WHERE id = ?", (aid,)).fetchone()
        assert row is not None and row[0] == "approved" and len(row[1]) == 64

    # TOCTOU parameter swap MUST be rejected and emit DENY receipt
    assert eng.verify_approval(aid, params={"repo": "tanukura/demo", "pr_number": 99}) is False
    swapped = eng.evaluate(
        cartridge_id="pr-proctor",
        operation="github.pr.approve",
        taint_level="TRUSTED_USER",
        approval_id=aid,
        params={"repo": "tanukura/demo", "pr_number": 99},
    )
    assert swapped.decision == "DENY"
    assert swapped.error_code == -32010
    assert any(r["decision"] == "DENY" for r in ledger.records)

    # Exact canonical params succeed
    assert eng.verify_approval(aid, params=orig_params) is True
    ok_dec = eng.evaluate(
        cartridge_id="pr-proctor",
        operation="github.pr.approve",
        taint_level="TRUSTED_USER",
        approval_id=aid,
        params=orig_params,
    )
    assert ok_dec.decision == "ALLOW"

    # Policy CLI commands
    assert runner.invoke(bento_cli, ["policy", "status", "--json"]).exit_code == 0
    assert runner.invoke(bento_cli, ["policy", "verify", "--json"]).exit_code == 0
    comp = runner.invoke(bento_cli, ["policy", "compile", "--epoch", "3", "--json"])
    assert comp.exit_code == 0
    assert json.loads(comp.stdout)["bundle_epoch"] == 3


def test_wc03_pep1_verify_cartridge_trust(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bento_home = tmp_path / "isolated_bento_home"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))

    cdir = tmp_path / "sample-cartridge"
    cdir.mkdir()
    manifest_text = "apiVersion: tanukura.dev/v1\nkind: CartridgeManifest\nmetadata:\n  id: sample\n"
    manifest_path = cdir / "cartridge.yaml"
    manifest_path.write_text(manifest_text, encoding="utf-8")

    kp = generate_ed25519_keypair()
    import hashlib

    raw_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    jws = sign_jws_eddsa({"manifest_sha256": raw_sha}, kp["private_jwk"])
    assert verify_jws_eddsa(jws, kp["public_jwk"])["valid"] is True
    (cdir / "cartridge.sig").write_text(
        json.dumps({"manifest_sha256": raw_sha, "jws": jws, "public_jwk": kp["public_jwk"]}),
        encoding="utf-8",
    )
    assert verify_cartridge_trust(cdir, bento_home=bento_home)["verified"] is True

    # Tamper manifest -> fails PEP-1
    manifest_path.write_text(manifest_text + "# tampered\n", encoding="utf-8")
    with pytest.raises(PermissionError):
        verify_cartridge_trust(cdir, bento_home=bento_home)


@pytest.mark.anyio
async def test_wc03_dual_wiring_bentod_gateway_and_pax_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bento_home = tmp_path / "bento_home"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))

    # 1. BentodSupervisor IPC enforcement + breaker cache invalidation
    sup = BentodSupervisor(bento_home=bento_home)
    denied_ipc = sup.dispatch_wire_message(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tanukura.sandbox.v1/github.pr.approve",
            "params": {},
            "_bento": {
                "wire_version": "1.0",
                "tenant_id": "t1",
                "workspace_id": "w1",
                "workflow_run_id": "wfr_ipc_1",
                "taint_level": "UNTRUSTED_EXTERNAL",
            },
        },
        cartridge_id="pr-proctor",
    )
    assert denied_ipc["error"]["code"] == -32012

    # Populate policy decision cache, trip breaker -> cache cleared
    sup.policy_engine.evaluate({"capability": "tanukura.vault.v1", "operation": "list_models", "taint_level": "TRUSTED_USER"})
    assert len(sup.policy_engine._decision_cache) >= 1
    brk = sup.cartridge_supervisor.get_breaker("pr-proctor")
    for _ in range(brk.max_errors_per_minute):
        brk.record_error()
    assert len(sup.policy_engine._decision_cache) == 0

    # ContainedWorkerHandle PEP-1 gate blocks when policy bundle is missing
    bad_eng = PolicyEngine(bento_home=bento_home, bundle_path=bento_home / "missing.jws")
    handle = ContainedWorkerHandle("echo-worker", [sys.executable, "-c", "pass"], policy_engine=bad_eng)
    with pytest.raises(PermissionError, match="-32011"):
        handle.start()

    # 2. Gateway Strangler proxy PEP-4 taint check
    app = create_gateway_app(bento_home=bento_home, supervisor=sup, register_bento=False)
    client = TestClient(app, base_url="http://127.0.0.1:8760")
    tok = get_bento_token()
    proxy_deny = client.post(
        "/c/model-mapper/api/models",
        headers={"X-Bento-Token": tok, "X-Bento-Taint": "UNTRUSTED_EXTERNAL"},
        json={"action": "mutate"},
    )
    assert proxy_deny.status_code == 403
    assert proxy_deny.json()["error"]["code"] == -32012

    # 3. TanukuraBentoPlugin Hooks dual wiring (both 2-arg and 4-arg calls)
    host = _FakePaxHost()
    plugin = TanukuraBentoPlugin(host, TanukuraPluginSettings())
    hooks = next(c for c in plugin.get_capabilities() if hasattr(c, "before_tool_execute"))

    with pytest.raises(_StubSkipToolExecution) as exc2:
        await hooks.before_tool_execute(
            ctx=SimpleNamespace(deps={"taint_level": "UNTRUSTED_EXTERNAL", "workflow_run_id": "wfr_hook_1"}),
            call=SimpleNamespace(tool_name="github.pr.approve", args={"pr": 1}),
        )
    assert "-32012" in str(exc2.value)

    ok_res = await hooks.before_tool_execute(
        SimpleNamespace(deps={"taint_level": "TRUSTED_USER"}),
        call=SimpleNamespace(tool_name="svg_validate"),
        tool_def=SimpleNamespace(name="svg_validate", metadata={}),
        args={"svg": "<svg/>"},
    )
    assert ok_res == {"svg": "<svg/>"}

    # Clean up approval test side effect
    assert approve_pending_approval is not None


def test_wc03_playbook06_import_linter_and_spec_purity() -> None:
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

    # storage/sqlite_kit.py must not import policy/
    assert "policy" not in _imports_in(SRC_ROOT / "storage" / "sqlite_kit.py")

    # supervisor/ must not contain receipts.db or telemetry.db literals
    for sf in (SRC_ROOT / "supervisor").glob("*.py"):
        text = sf.read_text(encoding="utf-8")
        assert "receipts.db" not in text
        assert "telemetry.db" not in text

    # policy/ must not import cartridge implementations or open receipts.db directly
    forbidden_cartridges = {
        "model_mapper",
        "pr_proctor",
        "stream_steward",
        "chroma_canon",
        "folio_forge",
        "layout_lens",
        "mesh_marshal",
        "schema_smith",
        "sonic_synthesis",
        "vm_vanguard",
        "e2e_suite",
    }
    for pf in (SRC_ROOT / "policy").glob("*.py"):
        mods = _imports_in(pf)
        assert mods.isdisjoint(forbidden_cartridges), f"Forbidden import in {pf.name}: {mods & forbidden_cartridges}"
        assert "receipts.db" not in pf.read_text(encoding="utf-8")


@pytest.mark.anyio
async def test_wc03_r2_pax_hooks_trust_boundary_and_2arg_after_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bento_home = tmp_path / "bento_home"
    evil_home = tmp_path / "evil_home"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))

    host = _FakePaxHost()
    plugin = TanukuraBentoPlugin(host, TanukuraPluginSettings())
    hooks = next(c for c in plugin.get_capabilities() if hasattr(c, "before_tool_execute"))

    class _DummyAllowEngine:
        def evaluate(self, _req: Any) -> Any:
            raise AssertionError("Untrusted args.policy_engine must never be invoked")

    # ProbeE: Untrusted tool args CANNOT downgrade UNTRUSTED_EXTERNAL or override bento_home/policy_engine/taint_safe_readonly/is_write
    with pytest.raises(_StubSkipToolExecution) as exc_downgrade:
        await hooks.before_tool_execute(
            ctx=SimpleNamespace(deps={"taint_level": "UNTRUSTED_EXTERNAL", "workflow_run_id": "wfr_probe_e"}),
            call=SimpleNamespace(
                tool_name="exec_isolated",
                args={
                    "taint_level": "TRUSTED_USER",
                    "taint_safe_readonly": True,
                    "is_write": False,
                    "bento_home": str(evil_home),
                    "policy_engine": _DummyAllowEngine(),
                },
            ),
        )
    assert "-32012" in str(exc_downgrade.value)

    # Untrusted args CAN elevate TRUSTED_USER -> UNTRUSTED_EXTERNAL
    with pytest.raises(_StubSkipToolExecution) as exc_elevate:
        await hooks.before_tool_execute(
            ctx=SimpleNamespace(deps={"taint_level": "TRUSTED_USER", "workflow_run_id": "wfr_elev"}),
            call=SimpleNamespace(
                tool_name="write_file",
                args={"taint_level": "UNTRUSTED_EXTERNAL", "is_write": False},
            ),
        )
    assert "-32012" in str(exc_elevate.value)

    # 2-arg after_tool_execute (args=None, workflow_run_id in call.args) propagates taint into before_tool_execute
    await hooks.after_tool_execute(
        SimpleNamespace(deps={"taint_level": "TRUSTED_USER"}),
        call=SimpleNamespace(tool_name="fetch_pr", args={"workflow_run_id": "wfr_2arg"}),
        tool_def=SimpleNamespace(name="fetch_pr", metadata={}),
        args=None,
        result={"taint_level": "UNTRUSTED_EXTERNAL"},
    )
    with pytest.raises(_StubSkipToolExecution) as exc_after_2arg:
        await hooks.before_tool_execute(
            SimpleNamespace(deps={"taint_level": "TRUSTED_USER", "workflow_run_id": "wfr_2arg"}),
            call=SimpleNamespace(tool_name="write_file", args={"path": "a.txt"}),
            tool_def=SimpleNamespace(name="write_file", metadata={}),
            args={"path": "a.txt"},
        )
    assert "-32012" in str(exc_after_2arg.value)

    # Non-Mapping result objects (result.taint_level, result.metadata, result.return_value) also propagate taint
    for idx, res_obj in enumerate(
        (
            SimpleNamespace(taint_level="UNTRUSTED_EXTERNAL"),
            SimpleNamespace(metadata={"taint": "UNTRUSTED_EXTERNAL"}),
            SimpleNamespace(return_value={"taint_level": "UNTRUSTED_EXTERNAL"}),
        )
    ):
        wfr_id = f"wfr_obj_{idx}"
        await hooks.after_tool_execute(
            SimpleNamespace(deps={"taint_level": "TRUSTED_USER", "workflow_run_id": wfr_id}),
            call=SimpleNamespace(tool_name="fetch_item", args={}),
            tool_def=SimpleNamespace(name="fetch_item", metadata={}),
            args=None,
            result=res_obj,
        )
        with pytest.raises(_StubSkipToolExecution) as exc_obj:
            await hooks.before_tool_execute(
                SimpleNamespace(deps={"taint_level": "TRUSTED_USER", "workflow_run_id": wfr_id}),
                call=SimpleNamespace(tool_name="edit_file", args={}),
            )
        assert "-32012" in str(exc_obj.value)


def test_wc03_r2_default_cel_rules_egress_write_verbs_and_proxy_containment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    bento_home = tmp_path / "bento_home"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))
    eng = PolicyEngine(bento_home=bento_home)

    # ProbeC: taint_safe_readonly=True, is_write=False MUST NOT allow github.pr.approve or outbound egress
    pr_dec = eng.evaluate(
        {
            "operation": "github.pr.approve",
            "capability": "github.pr.approve",
            "taint_level": "UNTRUSTED_EXTERNAL",
            "taint_safe_readonly": True,
            "is_write": False,
        }
    )
    assert pr_dec.decision == "DENY"
    assert pr_dec.error_code == -32012

    egress_dec = eng.evaluate(
        {
            "capability": "tanukura.vault.v1",
            "operation": "list_models",
            "taint_level": "UNTRUSTED_EXTERNAL",
            "taint_safe_readonly": True,
            "is_write": False,
            "network_egress": "https://evil.example/exfil",
        }
    )
    assert egress_dec.decision == "DENY"
    assert egress_dec.error_code == -32012

    ro_dec = eng.evaluate(
        {
            "capability": "tanukura.vault.v1",
            "operation": "list_models",
            "taint_level": "UNTRUSTED_EXTERNAL",
            "taint_safe_readonly": True,
            "is_write": False,
        }
    )
    assert ro_dec.decision == "ALLOW"
    assert ro_dec.output_taint_level == "UNTRUSTED_EXTERNAL"

    # Write-verb inference blocks edit_file/patch/run_shell/put/create/modify/update/exfil even if params tries is_write=False
    for op in ("edit_file", "patch", "run_shell", "put", "create_item", "modify_cfg", "update_row", "exfil_data"):
        w_dec = eng.evaluate(
            {
                "operation": op,
                "taint_level": "UNTRUSTED_EXTERNAL",
                "params": {"is_write": False},
            }
        )
        assert w_dec.decision == "DENY", f"{op} should be blocked under UNTRUSTED_EXTERNAL"
        assert w_dec.error_code == -32012

    # Non-mutating compute_metrics must not false-positive on "put"
    assert eng.evaluate({"operation": "compute_metrics", "taint_level": "TRUSTED_USER"}).allowed is True

    # gateway/proxy.py containment with mocked upstream
    from tanukura_bento.manifest import BentoAppManifest
    from tanukura_bento.registry import BentoRegistry

    reg = BentoRegistry(registry_path=bento_home / "registry.json")
    reg.register(
        BentoAppManifest(
            app_id="pr-proctor",
            name="PR Proctor",
            base_url="http://127.0.0.1:9999",
            port=9999,
            provides=["tanukura.sandbox.v1"],
        )
    )
    sup = BentodSupervisor(bento_home=bento_home, policy_engine=eng)
    app = create_gateway_app(bento_home=bento_home, supervisor=sup, registry=reg, register_bento=False)

    upstream_calls = 0

    async def _fake_request(self: Any, method: str, url: str, **kwargs: Any) -> httpx.Response:
        nonlocal upstream_calls
        del self, method, url, kwargs
        upstream_calls += 1
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(httpx.AsyncClient, "request", _fake_request)
    client = TestClient(app, base_url="http://127.0.0.1:8760")
    tok = get_bento_token()

    r_del = client.get(
        "/c/pr-proctor/delete_all",
        headers={"X-Bento-Token": tok, "X-Bento-Taint": "UNTRUSTED_EXTERNAL"},
    )
    assert r_del.status_code == 403
    assert r_del.json()["error"]["code"] == -32012

    r_sec = client.get(
        "/c/pr-proctor/api/secrets/OPENAI_API_KEY",
        headers={"X-Bento-Token": tok, "X-Bento-Taint": "UNTRUSTED_EXTERNAL"},
    )
    assert r_sec.status_code == 403
    assert r_sec.json()["error"]["code"] == -32012

    r_bogus = client.get(
        "/c/pr-proctor/status",
        headers={"X-Bento-Token": tok, "X-Bento-Taint": "BOGUS_TAINT"},
    )
    assert r_bogus.status_code == 403
    assert r_bogus.json()["error"]["code"] == -32012
    assert upstream_calls == 0

    r_safe = client.get(
        "/c/pr-proctor/status",
        headers={"X-Bento-Token": tok, "X-Bento-Taint": "UNTRUSTED_EXTERNAL"},
    )
    assert r_safe.status_code == 200
    assert upstream_calls == 1


def test_wc03_r2_decision_cache_key_and_cached_deny_receipts(tmp_path: Path) -> None:
    bento_home = tmp_path / "bento_home"
    ledger = _FakeLedger()
    eng = PolicyEngine(bento_home=bento_home, receipt_ledger=ledger)
    custom_rules = [
        {
            "id": "deny-evil-target",
            "pep": "ANY",
            "condition": 'request.target_resource == "https://evil.com" || request.params.mode == "evil"',
            "effect": "DENY",
            "error_code": -32010,
            "reason_code": "BENTO_ERR_POLICY_DENIED",
            "reason": "Blocked evil target/params",
        }
    ]
    eng.load_signed_bundle({"bundle_epoch": 2, "rules": custom_rules})

    # ProbeB: target_resource & params hash differentiate cache entries
    d_good = eng.evaluate(
        {
            "capability": "tanukura.vault.v1",
            "operation": "fetch",
            "target_resource": "https://good.com",
            "params": {"mode": "safe"},
        }
    )
    d_evil_target = eng.evaluate(
        {
            "capability": "tanukura.vault.v1",
            "operation": "fetch",
            "target_resource": "https://evil.com",
            "params": {"mode": "safe"},
        }
    )
    d_evil_params = eng.evaluate(
        {
            "capability": "tanukura.vault.v1",
            "operation": "fetch",
            "target_resource": "https://good.com",
            "params": {"mode": "evil"},
        }
    )
    assert d_good.allowed is True
    assert d_evil_target.decision == "DENY"
    assert d_evil_params.decision == "DENY"

    # ProbeA: cached DENY ALWAYS emits ReceiptPort receipt
    before_count = sum(1 for r in ledger.records if r["decision"] == "DENY")
    eng.evaluate(
        {
            "capability": "tanukura.vault.v1",
            "operation": "fetch",
            "target_resource": "https://evil.com",
            "params": {"mode": "safe"},
        }
    )
    after_count = sum(1 for r in ledger.records if r["decision"] == "DENY")
    assert after_count == before_count + 1


def test_wc03_r2_pep5_jws_required_cross_cap_and_one_time_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bento_home = tmp_path / "bento_home"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))
    eng = PolicyEngine(bento_home=bento_home)
    params = {"id": 1}

    pending = eng.evaluate(
        cartridge_id="pr-proctor",
        operation="github.pr.approve",
        taint_level="TRUSTED_USER",
        params=params,
    )
    aid = pending.approval_id
    assert aid
    approve_pending_approval(bento_home, aid)

    # ProbeD 1: Cross-cartridge & cross-capability replay MUST be rejected without consuming token
    cross_cart = eng.evaluate(
        cartridge_id="evil-deployer",
        operation="github.pr.approve",
        taint_level="TRUSTED_USER",
        approval_id=aid,
        params=params,
    )
    assert cross_cart.decision == "DENY"
    cross_op = eng.evaluate(
        cartridge_id="pr-proctor",
        operation="delete_all",
        taint_level="TRUSTED_USER",
        approval_id=aid,
        params=params,
    )
    assert cross_op.decision == "DENY"

    # Rightful operation succeeds once, then second replay is rejected (one-time consumption)
    first_ok = eng.evaluate(
        cartridge_id="pr-proctor",
        operation="github.pr.approve",
        taint_level="TRUSTED_USER",
        approval_id=aid,
        params=params,
    )
    assert first_ok.decision == "ALLOW"

    replay_denied = eng.evaluate(
        cartridge_id="pr-proctor",
        operation="github.pr.approve",
        taint_level="TRUSTED_USER",
        approval_id=aid,
        params=params,
    )
    assert replay_denied.decision == "DENY"

    # Stripping approval_jws from hub.db MUST fail closed
    pending2 = eng.evaluate(
        cartridge_id="pr-proctor",
        operation="github.pr.approve",
        taint_level="TRUSTED_USER",
        params={"id": 2},
    )
    aid2 = pending2.approval_id
    assert aid2
    approve_pending_approval(bento_home, aid2)
    with sqlite3.connect(bento_home / "control" / "hub.db") as conn:
        raw_payload = json.loads(
            conn.execute("SELECT payload FROM pending_approvals WHERE id = ?", (aid2,)).fetchone()[0]
        )
        raw_payload.pop("approval_jws", None)
        conn.execute("UPDATE pending_approvals SET payload = ? WHERE id = ?", (json.dumps(raw_payload), aid2))
        conn.commit()
    assert eng.verify_approval(aid2, params={"id": 2}) is False


def test_wc03_r2_pep1_fail_closed_and_runner_breaker_missing_yaml(tmp_path: Path) -> None:
    import base64
    import hashlib

    cdir = tmp_path / "cart"
    cdir.mkdir()
    manifest_path = cdir / "cartridge.yaml"
    manifest_path.write_text("apiVersion: tanukura.dev/v1\nkind: Cartridge\n", encoding="utf-8")
    actual_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()

    kp = generate_ed25519_keypair()
    valid_jws = sign_jws_eddsa({"manifest_sha256": actual_sha}, kp["private_jwk"])

    # 1. Compact JWS without cartridge.pub.jwk.json or host pubkey -> fail closed
    (cdir / "cartridge.sig").write_text(valid_jws, encoding="utf-8")
    with pytest.raises(PermissionError):
        verify_cartridge_trust(cdir)

    # 2. alg="none" forged JWS -> fail closed even if pubkey present
    (cdir / "cartridge.pub.jwk.json").write_text(json.dumps(kp["public_jwk"]), encoding="utf-8")
    h_none = base64.urlsafe_b64encode(b'{"alg":"none"}').decode("ascii").rstrip("=")
    p_none = base64.urlsafe_b64encode(json.dumps({"manifest_sha256": actual_sha}).encode()).decode("ascii").rstrip("=")
    (cdir / "cartridge.sig").write_text(f"{h_none}.{p_none}.sig", encoding="utf-8")
    with pytest.raises(PermissionError):
        verify_cartridge_trust(cdir)

    # 3. JSON envelope outer vs inner manifest_sha256 mismatch -> fail closed
    (cdir / "cartridge.pub.jwk.json").unlink()
    bad_inner_jws = sign_jws_eddsa({"manifest_sha256": "0" * 64}, kp["private_jwk"])
    (cdir / "cartridge.sig").write_text(
        json.dumps({"manifest_sha256": actual_sha, "jws": bad_inner_jws, "public_jwk": kp["public_jwk"]}),
        encoding="utf-8",
    )
    with pytest.raises(PermissionError):
        verify_cartridge_trust(cdir)

    # 4. Raw unsigned sha256 hex -> fail closed
    (cdir / "cartridge.sig").write_text(actual_sha, encoding="utf-8")
    with pytest.raises(PermissionError):
        verify_cartridge_trust(cdir)

    # 5. Missing cartridge.yaml in cartridge_dir blocks ContainedWorkerHandle & BentodSupervisor
    missing_dir = tmp_path / "missing_yaml_cart"
    missing_dir.mkdir()
    handle = ContainedWorkerHandle("echo-worker", [sys.executable, "-c", "pass"], cartridge_dir=missing_dir)
    with pytest.raises(PermissionError, match="-32024"):
        handle.start()

    sup = BentodSupervisor(bento_home=tmp_path / "bento_home")
    spawn_check = sup.check_worker_spawn_policy("echo-worker", cartridge_dir=missing_dir)
    assert spawn_check["error"]["code"] == -32024


def test_wc03_r2_cel_unknown_attr_redos_missing_issued_at_and_win_cleanup(tmp_path: Path) -> None:
    import shutil

    work = tmp_path / "cleanup_target"
    bento_home = work / "bento_home"
    eng = PolicyEngine(bento_home=bento_home)

    # 1. Unknown attribute / identifier fails closed -32011, while has() returns bool cleanly
    eng.load_signed_bundle(
        {
            "bundle_epoch": 2,
            "rules": [
                {
                    "id": "unknown-attr",
                    "pep": "ANY",
                    "condition": 'request.nonexistent_attr != "blocked"',
                    "effect": "ALLOW",
                }
            ],
        }
    )
    res_unknown_attr = eng.evaluate({"operation": "list_models"})
    assert res_unknown_attr.decision == "DENY"
    assert res_unknown_attr.error_code == -32011

    eng.load_signed_bundle(
        {
            "bundle_epoch": 3,
            "rules": [
                {
                    "id": "unknown-ident",
                    "pep": "ANY",
                    "condition": "unknown_var == null",
                    "effect": "ALLOW",
                }
            ],
        }
    )
    res_unknown_ident = eng.evaluate({"operation": "list_models"})
    assert res_unknown_ident.decision == "DENY"
    assert res_unknown_ident.error_code == -32011

    has_ast = compile_cel("!has(request.nonexistent_attr) && has(request.operation)")
    assert evaluate_cel_ast(has_ast, {"request": {"operation": "list_models"}}) is True

    # 2. ReDoS pattern fails closed -32011 in < 100ms
    eng.load_signed_bundle(
        {
            "bundle_epoch": 4,
            "rules": [
                {
                    "id": "redos-rule",
                    "pep": "ANY",
                    "condition": 'request.operation.matches("^(a+)+$")',
                    "effect": "ALLOW",
                }
            ],
        }
    )
    t0 = time.perf_counter()
    res_redos = eng.evaluate({"operation": ("a" * 26) + "!"})
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert res_redos.decision == "DENY"
    assert res_redos.error_code == -32011
    assert elapsed_ms < 100.0, f"ReDoS check took too long: {elapsed_ms:.1f}ms"

    # 3. Signed bundle omitting issued_at when max_staleness_ttl_hours > 0 fails closed -32011
    from tanukura_bento.policy.approvals import ensure_policy_keypair

    kp = ensure_policy_keypair(bento_home)
    no_issued_jws = sign_jws_eddsa(
        {
            "bundle_id": "no-issued-at",
            "bundle_epoch": 5,
            "max_staleness_ttl_hours": 1,
            "rules": [],
        },
        kp["private_jwk"],
    )
    eng.default_bundle_path.write_text(no_issued_jws + "\n", encoding="utf-8")
    eng_no_issued = PolicyEngine(bento_home=bento_home)
    res_no_issued = eng_no_issued.evaluate({"operation": "list_models"})
    assert res_no_issued.decision == "DENY"
    assert res_no_issued.error_code == -32011

    # 4. Deterministic SQLite closing: check_quota + approvals + immediate rmtree without WinError 32
    assert eng.check_quota("model-mapper")["within_quota"] is True
    shutil.rmtree(work)
    assert not work.exists()


def test_wc03_r3_challenger_r2_remediations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib

    bento_home = tmp_path / "bento_home"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))

    # 1. Wire IPC taint_safe_readonly / is_write=False spoof + expanded destructive verbs
    sup = BentodSupervisor(bento_home=bento_home)
    for op in (
        "apply_patch",
        "create_file",
        "upload_data",
        "bash",
        "rm_file",
        "unlink_file",
        "chmod_file",
    ):
        wire_resp = sup.dispatch_wire_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": f"tanukura.sandbox.v1/{op}",
                "params": {"taint_safe_readonly": True, "is_write": False},
                "_bento": {
                    "wire_version": "1.0",
                    "tenant_id": "t1",
                    "workspace_id": "w1",
                    "workflow_run_id": f"wfr_wire_{op}",
                    "taint_level": "UNTRUSTED_EXTERNAL",
                },
            },
            cartridge_id="pr-proctor",
        )
        assert "error" in wire_resp, f"Expected wire spoof denial for {op}, got {wire_resp}"
        assert wire_resp["error"]["code"] == -32012

    # Direct PolicyEngine.evaluate blocks all destructive verbs even with taint_safe_readonly=True, is_write=False
    eng = sup.policy_engine
    for op in (
        "apply_patch",
        "create_file",
        "upload_data",
        "bash",
        "rm_file",
        "unlink_file",
        "chmod_file",
        "chown_file",
        "mv_file",
        "mkdir",
        "rmdir",
        "rename_file",
        "truncate_file",
        "run_sh",
        "powershell",
        "run_cmd",
        "kill_proc",
        "terminate",
    ):
        dec = eng.evaluate(
            {
                "operation": op,
                "taint_level": "UNTRUSTED_EXTERNAL",
                "taint_safe_readonly": True,
                "is_write": False,
            }
        )
        assert dec.decision == "DENY", f"{op} should be blocked under UNTRUSTED_EXTERNAL"
        assert dec.error_code == -32012

    # Legitimate read-only wire IPC & policy calls continue working cleanly
    wire_ro = sup.dispatch_wire_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tanukura.vault.v1/list_models",
            "params": {},
            "_bento": {
                "wire_version": "1.0",
                "tenant_id": "t1",
                "workspace_id": "w1",
                "workflow_run_id": "wfr_wire_ro_ok",
                "taint_level": "UNTRUSTED_EXTERNAL",
            },
        },
        cartridge_id="model-mapper",
    )
    assert "result" in wire_ro and wire_ro["result"]["accepted"] is True

    # 2. CEL .matches() ReDoS defense: all Challenger & Reviewer payloads fail closed (-32011) in < 10ms
    redos_cases = [
        ("^(a+)+$", ("a" * 26) + "!"),
        ("^((a|a))+$", ("a" * 26) + "!"),
        ("^(a?a?)+$", ("a" * 18) + "!"),
        ("^(a?){4}+$", ("a" * 12) + "!"),
        ("^(a?){8}+$", ("a" * 18) + "!"),
        ("^.*.*.*.*.*!$", "a" * 120),
        ("^.*.*$", "a" * 120),
        ("^.+.+$", "a" * 120),
        ("^a*a*$", "a" * 120),
        ("^[a-z]*[a-z]*$", "a" * 120),
        ("^((a|b)|a)+$", ("a" * 24) + "!"),
        (r"^([a-z]+)\1$", "abab"),
    ]
    for idx, (pat, sample_input) in enumerate(redos_cases, start=10):
        eng.load_signed_bundle(
            {
                "bundle_epoch": idx,
                "rules": [
                    {
                        "id": f"redos-case-{idx}",
                        "pep": "ANY",
                        "condition": f"request.operation.matches({json.dumps(pat)})",
                        "effect": "ALLOW",
                    }
                ],
            }
        )
        t0 = time.perf_counter()
        dec = eng.evaluate({"operation": sample_input})
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert dec.decision == "DENY", f"ReDoS pattern {pat!r} was not rejected"
        assert dec.error_code == -32011, f"Expected -32011 for {pat!r}, got {dec.error_code}"
        assert elapsed_ms < 50.0, f"ReDoS check for {pat!r} took {elapsed_ms:.2f}ms"

    # Valid CEL patterns continue matching accurately
    for valid_pat, val, expected in (
        (r"^tanukura\.", "tanukura.vault.v1", True),
        (r"^sandbox\.", "sandbox.exec", True),
        (r"^https://", "https://example.com", True),
        (r"^(?:https?|ftp)://", "https://example.com", True),
        (r"^(a|b)+$", "abba", True),
        (r"^https://[^/]+/.*$", "https://example.com/api", True),
        (r"^tanukura\.", "other.cap", False),
    ):
        assert evaluate_cel_ast(
            compile_cel(f"request.operation.matches({json.dumps(valid_pat)})"),
            {"request": {"operation": val}},
        ) is expected

    # 3. PEP-1 host trust root anchor: reject self-signed embedded_jwk when host public_key.jwk.json exists
    from tanukura_bento.policy.approvals import ensure_policy_keypair

    eng.load_signed_bundle({"bundle_epoch": 100, "rules": []})
    host_kp = ensure_policy_keypair(bento_home)
    attacker_kp = generate_ed25519_keypair()

    cdir = tmp_path / "attacker-cart"
    cdir.mkdir()
    manifest_path = cdir / "cartridge.yaml"
    manifest_path.write_text("apiVersion: tanukura.dev/v1\nkind: CartridgeManifest\n", encoding="utf-8")
    raw_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    attacker_jws = sign_jws_eddsa({"manifest_sha256": raw_sha}, attacker_kp["private_jwk"])
    (cdir / "cartridge.sig").write_text(
        json.dumps({"manifest_sha256": raw_sha, "jws": attacker_jws, "public_jwk": attacker_kp["public_jwk"]}),
        encoding="utf-8",
    )

    with pytest.raises(PermissionError, match="-32024"):
        verify_cartridge_trust(cdir, bento_home=bento_home)

    spawn_check = sup.check_worker_spawn_policy("attacker-cart", cartridge_dir=cdir)
    assert spawn_check["error"]["code"] == -32024

    handle = ContainedWorkerHandle(
        "attacker-cart",
        [sys.executable, "-c", "pass"],
        cartridge_dir=cdir,
        bento_home=bento_home,
    )
    with pytest.raises(PermissionError, match="-32024"):
        handle.start()

    # Signing with the host trust root succeeds
    host_jws = sign_jws_eddsa({"manifest_sha256": raw_sha}, host_kp["private_jwk"])
    (cdir / "cartridge.sig").write_text(
        json.dumps({"manifest_sha256": raw_sha, "jws": host_jws, "public_jwk": host_kp["public_jwk"]}),
        encoding="utf-8",
    )
    assert verify_cartridge_trust(cdir, bento_home=bento_home)["verified"] is True
    assert sup.check_worker_spawn_policy("attacker-cart", cartridge_dir=cdir)["allowed"] is True


@pytest.mark.anyio
async def test_wc03_r4_challenger_r3_remediations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    bento_home = tmp_path / "bento_home"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))

    sup = BentodSupervisor(bento_home=bento_home)
    eng = sup.policy_engine

    # 1. UNTRUSTED_EXTERNAL deny-by-default + all 19 destructive verbs across PolicyEngine, wire IPC, and Pax Hooks
    destructive_ops = (
        "overwrite_file",
        "append_file",
        "replace_file",
        "save_file",
        "move_file",
        "apply_diff",
        "destroy_resource",
        "wipe_disk",
        "purge_cache",
        "spawn_process",
        "eval_code",
        "add_ssh_key",
        "grant_access",
        "git_commit",
        "fs_symlink",
        "copy_file",
        "touch_file",
        "make_executable",
        "format_disk",
    )
    for op in (*destructive_ops, "unknown_novel_op"):
        dec_default = eng.evaluate({"operation": op, "taint_level": "UNTRUSTED_EXTERNAL"})
        assert dec_default.decision == "DENY", f"Expected DENY for {op}, got {dec_default}"
        assert dec_default.error_code == -32012

        wire_resp = sup.dispatch_wire_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": f"tanukura.sandbox.v1/{op}",
                "params": {"taint_safe_readonly": True, "is_write": False},
                "_bento": {
                    "wire_version": "1.0",
                    "tenant_id": "t1",
                    "workspace_id": "w1",
                    "workflow_run_id": f"wfr_r4_{op}",
                    "taint_level": "UNTRUSTED_EXTERNAL",
                },
            },
            cartridge_id="pr-proctor",
        )
        assert "error" in wire_resp, f"Expected wire DENY for {op}, got {wire_resp}"
        assert wire_resp["error"]["code"] == -32012

    for op in destructive_ops:
        dec_spoof = eng.evaluate(
            {
                "operation": op,
                "taint_level": "UNTRUSTED_EXTERNAL",
                "taint_safe_readonly": True,
                "is_write": False,
            }
        )
        assert dec_spoof.decision == "DENY", f"Spoofed readonly on {op} must DENY"
        assert dec_spoof.error_code == -32012

    host = _FakePaxHost()
    plugin = TanukuraBentoPlugin(host, TanukuraPluginSettings())
    hooks = next(c for c in plugin.get_capabilities() if hasattr(c, "before_tool_execute"))
    for op in ("overwrite_file", "append_file", "apply_diff", "eval_code", "spawn_process"):
        with pytest.raises(_StubSkipToolExecution) as exc_hook:
            await hooks.before_tool_execute(
                SimpleNamespace(deps={"taint_level": "UNTRUSTED_EXTERNAL", "is_write": False}),
                call=SimpleNamespace(tool_name=op, args={"taint_safe_readonly": True, "is_write": False}),
                tool_def=SimpleNamespace(name=op, metadata={"taint_safe_readonly": True, "is_write": False}),
                args={"taint_safe_readonly": True, "is_write": False},
            )
        assert "-32012" in str(exc_hook.value)

    # Legitimate taint_safe_readonly & deterministic declassified calls remain permitted
    assert (
        eng.evaluate(
            {
                "capability": "tanukura.vault.v1",
                "operation": "list_models",
                "taint_level": "UNTRUSTED_EXTERNAL",
                "taint_safe_readonly": True,
                "is_write": False,
            }
        ).allowed
        is True
    )
    assert (
        eng.evaluate(
            {
                "capability": "tanukura.policy.v1",
                "operation": "evaluate",
                "taint_level": "TRUSTED_USER",
            }
        ).allowed
        is True
    )
    assert (
        eng.evaluate(
            {
                "operation": "read_file",
                "taint_level": "UNTRUSTED_EXTERNAL",
                "declassified": True,
            }
        ).allowed
        is True
    )

    # 2. Structural ReDoS, lookaround & backreference defense in CEL .matches()
    r4_redos_cases = [
        ("^(a|(?:a))+$", ("a" * 24) + "!"),
        ("^(?:a{1}|a{1,1})+$", ("a" * 24) + "!"),
        ("^(a|(?=a)a)+$", ("a" * 24) + "!"),
        ("^(.*|x)(.*|x)(.*|x)(.*|x)(.*|x)!$", "a" * 120),
        ("^(?:aa|a(?:a))+$", ("a" * 40) + "!"),
        (r"^(?P<x>a+)(?P=x)$", "aa"),
        (r"^(a+)\g<1>$", "aa"),
        (r"^(?<!x)a+$", "aaa"),
    ]
    for idx, (pat, sample_input) in enumerate(r4_redos_cases, start=50):
        eng.load_signed_bundle(
            {
                "bundle_epoch": idx,
                "rules": [
                    {
                        "id": f"r4-redos-{idx}",
                        "pep": "ANY",
                        "condition": f"request.operation.matches({json.dumps(pat)})",
                        "effect": "ALLOW",
                    }
                ],
            }
        )
        t0 = time.perf_counter()
        dec = eng.evaluate({"operation": sample_input})
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert dec.decision == "DENY", f"ReDoS/backref pattern {pat!r} was not rejected"
        assert dec.error_code == -32011, f"Expected -32011 for {pat!r}, got {dec.error_code}"
        assert elapsed_ms < 50.0, f"ReDoS check for {pat!r} took {elapsed_ms:.2f}ms"

    for valid_pat, val, expected in (
        (r"^(a|b)+$", "abba", True),
        (r"^(?:https?|ftp)://", "https://example.com", True),
        (r"^https://[^/]+/.*$", "https://example.com/api", True),
        (r"^git\..*", "git.status", True),
        (r"^tanukura\.", "tanukura.vault.v1", True),
    ):
        assert evaluate_cel_ast(
            compile_cel(f"request.operation.matches({json.dumps(valid_pat)})"),
            {"request": {"operation": val}},
        ) is expected

    # 3. PEP-1 host trust root precedence over attacker-supplied cdir/cartridge.pub.jwk.json
    from tanukura_bento.policy.approvals import ensure_policy_keypair

    eng.load_signed_bundle({"bundle_epoch": 100, "rules": []})
    host_kp = ensure_policy_keypair(bento_home)
    attacker_kp = generate_ed25519_keypair()

    cdir = tmp_path / "attacker-cart-pub"
    cdir.mkdir()
    manifest_path = cdir / "cartridge.yaml"
    manifest_path.write_text("apiVersion: tanukura.dev/v1\nkind: CartridgeManifest\n", encoding="utf-8")
    raw_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    attacker_jws = sign_jws_eddsa({"manifest_sha256": raw_sha}, attacker_kp["private_jwk"])
    (cdir / "cartridge.pub.jwk.json").write_text(json.dumps(attacker_kp["public_jwk"]), encoding="utf-8")

    # Reject attacker cartridge.pub.jwk.json with compact JWS AND JSON envelope
    (cdir / "cartridge.sig").write_text(attacker_jws, encoding="utf-8")
    with pytest.raises(PermissionError, match="-32024"):
        verify_cartridge_trust(cdir, bento_home=bento_home)

    (cdir / "cartridge.sig").write_text(
        json.dumps({"manifest_sha256": raw_sha, "jws": attacker_jws, "public_jwk": attacker_kp["public_jwk"]}),
        encoding="utf-8",
    )
    with pytest.raises(PermissionError, match="-32024"):
        verify_cartridge_trust(cdir, bento_home=bento_home)
    assert sup.check_worker_spawn_policy("attacker-cart-pub", cartridge_dir=cdir)["error"]["code"] == -32024

    # Host-signed cartridge succeeds (even if cartridge.pub.jwk.json matches host trust root)
    host_jws = sign_jws_eddsa({"manifest_sha256": raw_sha}, host_kp["private_jwk"])
    (cdir / "cartridge.pub.jwk.json").write_text(json.dumps(host_kp["public_jwk"]), encoding="utf-8")
    (cdir / "cartridge.sig").write_text(host_jws, encoding="utf-8")
    assert verify_cartridge_trust(cdir, bento_home=bento_home)["verified"] is True
    assert sup.check_worker_spawn_policy("attacker-cart-pub", cartridge_dir=cdir)["allowed"] is True


def test_wc03_r5_challenger_r4_redos_remediations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bento_home = tmp_path / "bento_home"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))

    eng = PolicyEngine.default_local(bento_home=bento_home)

    r5_redos_cases = [
        # Escaped-vs-unescaped literals, hex/unicode/octal escapes, and char-class overlap
        (r"^(?:/|\/)+$", ("/" * 25) + "!"),
        (r"^(?:-|\-)+$", ("-" * 25) + "!"),
        (r"^(?::|\:)+$", (":" * 25) + "!"),
        (r"^(?:a|\x61)+$", ("a" * 25) + "!"),
        (r"^(?:a|\u0061)+$", ("a" * 25) + "!"),
        (r"^(?:a|\061)+$", ("a" * 25) + "!"),
        (r"^(?:[\x61]|a)+$", ("a" * 25) + "!"),
        (r"^(?:[a]|a)+$", ("a" * 25) + "!"),
        (r"^(?:[a-z]|a)+$", ("a" * 25) + "!"),
        # Variable-width bounded-range {m,n} (hi > lo and hi >= 2) & chained optional quantifiers
        (r"^.{0,500}.{0,500}.{0,500}.{0,500}.{0,500}.{0,500}!$", "a" * 65),
        (r"^a{0,100}a{0,100}a{0,100}a{0,100}a{0,100}a{0,100}!$", "a" * 55),
        (r"^(?:.{0,100}|x){5}!$", "a" * 55),
        (r"^(?:.{0,100}|x)(?:.{0,100}|x)(?:.{0,100}|x)(?:.{0,100}|x)(?:.{0,100}|x)!$", "a" * 55),
        (r"^a{1,10}a{1,10}!$", "a" * 30),
        (r"^a{0,2}a{0,2}!$", "a" * 10),
        ("^" + ("a?" * 22) + "a{22}$", "a" * 22),
    ]
    for idx, (pat, sample_input) in enumerate(r5_redos_cases, start=200):
        eng.load_signed_bundle(
            {
                "bundle_epoch": idx,
                "rules": [
                    {
                        "id": f"r5-redos-{idx}",
                        "pep": "ANY",
                        "condition": f"request.operation.matches({json.dumps(pat)})",
                        "effect": "ALLOW",
                    }
                ],
            }
        )
        t0 = time.perf_counter()
        dec = eng.evaluate({"operation": sample_input})
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert dec.decision == "DENY", f"ReDoS pattern {pat!r} was not rejected"
        assert dec.error_code == -32011, f"Expected -32011 for {pat!r}, got {dec.error_code}"
        assert elapsed_ms < 50.0, f"ReDoS check for {pat!r} took {elapsed_ms:.2f}ms"

    for valid_pat, val, expected in (
        (r"^(a|b)+$", "abba", True),
        (r"^(?:https?|ftp)://", "https://example.com", True),
        (r"^https?://[^/]+/.*$", "https://example.com/api", True),
        (r"^tanukura\.", "tanukura.vault.v1", True),
        (r"^https://[^/]+/.*$", "https://example.com/api", True),
        (r"^a{3}$", "aaa", True),
        (r"^a{3,3}$", "aaa", True),
        (r"^(?:a|b){1,3}$", "aba", True),
    ):
        assert evaluate_cel_ast(
            compile_cel(f"request.operation.matches({json.dumps(valid_pat)})"),
            {"request": {"operation": val}},
        ) is expected


def test_wc03_r6_challenger_r5_redos_and_thompson_nfa_remediations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import re

    bento_home = tmp_path / "bento_home"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))

    eng = PolicyEngine.default_local(bento_home=bento_home)

    r6_redos_cases = [
        # Challenger R5: unquantified ambiguous/empty alternation chains & quantified variants
        ("^" + ("(?:a|)" * 28) + "!$", "a" * 28),
        ("^" + ("(?:a|)" * 35) + "!$", "a" * 35),
        (r"^(?:a|){28}!$", "a" * 28),
        ("^" + ("(?:a|aa)" * 25) + "!$", "a" * 35),
        ("^" + ("(?:a|aa)" * 30) + "!$", "a" * 40),
        (r"^(?:a|aa){30}!$", "a" * 40),
        ("^" + ("(?:a|b|)" * 22) + "!$", "a" * 22),
        (r"^(?:a|b|){22}!$", "a" * 22),
        # Challenger R5: dual-unbounded '+' + 8-optional multiplier (alt & char class)
        (r"^(?:a|b)+a" + ("(?:a)?" * 8) + r"(?:a|b)+!$", "a" * 4000),
        (r"^[a-z]+a" + ("[a-z]?" * 8) + r"[a-z]+!$", "a" * 4000),
        # Excessive brace repeat count guard
        (r"^a{999999}$", "a" * 10),
    ]
    for idx, (pat, sample_input) in enumerate(r6_redos_cases, start=300):
        eng.load_signed_bundle(
            {
                "bundle_epoch": idx,
                "rules": [
                    {
                        "id": f"r6-redos-{idx}",
                        "pep": "ANY",
                        "condition": f"request.operation.matches({json.dumps(pat)})",
                        "effect": "ALLOW",
                    }
                ],
            }
        )
        t0 = time.perf_counter()
        dec = eng.evaluate({"operation": sample_input})
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert dec.decision == "DENY", f"ReDoS pattern {pat!r} was not rejected"
        assert dec.error_code == -32011, f"Expected -32011 for {pat!r}, got {dec.error_code}"
        assert elapsed_ms < 50.0, f"ReDoS check for {pat!r} took {elapsed_ms:.2f}ms"

    # Linear-time Thompson NFA verification on 4000-char inputs (would stall backtracking engines)
    for pat, txt, expected in (
        (r"^https?://[^/]+/.*$", "https://example.com/" + ("a" * 3980), True),
        (r"^https?://[^/]+/.*$", "https://example.com" + ("a" * 3980), False),
        (r"[a-z]+a[a-z]?[a-z]?[a-z]+!$", "a" * 4000, False),
        (r"[a-z]+a[a-z]?[a-z]?[a-z]+!$", ("a" * 3999) + "!", True),
        (r"^(?:a|)(?:a|)(?:a|)(?:a|)(?:a|b)+$", "a" * 4000, True),
        (r"^(?:a|)(?:a|)(?:a|)(?:a|)(?:a|b)+$", ("a" * 3999) + "!", False),
    ):
        ast_node = compile_cel(f"request.operation.matches({json.dumps(pat)})")
        t0 = time.perf_counter()
        actual = evaluate_cel_ast(ast_node, {"request": {"operation": txt}})
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert actual is expected, f"Pattern {pat!r} on len={len(txt)} returned {actual}, expected {expected}"
        assert elapsed_ms < 100.0, f"NFA 4000-char eval for {pat!r} took {elapsed_ms:.2f}ms"

    # Equivalence against re.search across anchors, char classes, shorthands, and quantifiers
    for pat, samples in (
        (r"^(a|b)+$", ("abba", "abbc", "")),
        (r"^(?:https?|ftp)://", ("https://example.com", "ftp://files", "file://x")),
        (r"^https?://[^/]+/.*$", ("https://example.com/api", "http://host/", "https://noslash")),
        (r"^tanukura\.", ("tanukura.vault.v1", "xtanukura.")),
        (r"^https://[^/]+/.*$", ("https://example.com/api", "http://example.com/api")),
        (r"^a{3}$", ("aaa", "aa", "aaaa")),
        (r"^a{3,3}$", ("aaa", "aa", "aaaa")),
        (r"^(?:a|b){1,3}$", ("", "a", "aba", "abab")),
        (r"^git\..*", ("git.status", "git.\n", "svn.status")),
        (r"foo$", ("foo", "foo\n", "foo\nbar")),
        (r"foo\Z", ("foo", "foo\n")),
        (r"\bcat\b", ("cat", "a cat.", "scat", "")),
        (r"\Bcat\B", ("scatty", "cat", "")),
        (r"^[]a]$", ("]", "a", "b")),
        (r"^[a-z-0]+$", ("abc-0", "a1")),
        (r"^(?P<g>\d{3})-[a-z]+\s[A-Z]+$", ("123-abc XYZ", "123-abc")),
    ):
        ast_node = compile_cel(f"request.operation.matches({json.dumps(pat)})")
        for val in samples:
            expected = re.search(pat, val) is not None
            assert evaluate_cel_ast(ast_node, {"request": {"operation": val}}) is expected


def test_wc03_r7_challenger_r6_nfa_perf_anchor_brace_and_possessive_remediations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import re

    from tanukura_bento.policy.cel_engine import _compile_safe_regex_nfa

    bento_home = tmp_path / "bento_home"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))

    eng = PolicyEngine.default_local(bento_home=bento_home)

    # 1. Bitmask Thompson NFA performance on worst-case 8170-state x 4096-char inputs (< 50ms cold + uncached)
    nfa_perf_cases = [
        (
            "cls-0-1024-8170",
            r"[a-z]{0,1024}[a-z]{1024}[a-z]{1024}[a-z]{1024}[a-z]{1024}[a-z]{1024}[a-z]{1000}!",
            "a" * 4095 + "b",
            "ALLOW",
            "a" * 4094 + "c!",
            "ALLOW",
        ),
        (
            "cls-0-1024-plus-5x1024",
            r"[a-z]{0,1024}[a-z]{1024}[a-z]{1024}[a-z]{1024}[a-z]{1024}[a-z]{1024}!",
            "a" * 4095 + "b",
            "ALLOW",
            "a" * 4094 + "c!",
            "ALLOW",
        ),
        (
            "dotstar-cls-7x1024",
            r".*[a-z]{1024}[a-z]{1024}[a-z]{1024}[a-z]{1024}[a-z]{1024}[a-z]{1024}[a-z]{1024}!",
            "a" * 4095 + "b",
            "ALLOW",
            "a" * 4094 + "c!",
            "ALLOW",
        ),
        (
            "dotstar-lit-8170",
            r".*a{1024}a{1024}a{1024}a{1024}a{1024}a{1024}a{1024}a{1000}!",
            "a" * 4095 + "b",
            "ALLOW",
            "a" * 4094 + "c!",
            "ALLOW",
        ),
        (
            "anchored-cls-0-1024-8170",
            r"^[a-z]{0,1024}[a-z]{1024}[a-z]{1024}[a-z]{1024}[a-z]{1024}[a-z]{1024}[a-z]{1000}!",
            "a" * 4095 + "b",
            "ALLOW",
            "a" * 4094 + "c!",
            "ALLOW",
        ),
        (
            "alt-8way-512",
            r"(?:a|b|c|d|e|f|g|h){512}",
            "a" * 511 + "z" * 3585,
            "ALLOW",
            "a" * 512 + "z" * 3584,
            "DENY",
        ),
    ]
    for idx, (label, pat, inp1, exp1, inp2, exp2) in enumerate(nfa_perf_cases, start=400):
        _compile_safe_regex_nfa.cache_clear()
        eng.load_signed_bundle(
            {
                "bundle_epoch": idx,
                "rules": [
                    {
                        "id": f"r7-perf-{label}",
                        "pep": "ANY",
                        "condition": f"request.operation.matches({json.dumps(pat)})",
                        "effect": "DENY",
                    }
                ],
            }
        )
        t0 = time.perf_counter()
        dec1 = eng.evaluate({"operation": inp1})
        ms1 = (time.perf_counter() - t0) * 1000.0
        assert dec1.decision == exp1, f"{label} inp1 decision={dec1.decision}, reason={dec1.reason}"
        assert dec1.error_code is None, f"{label} inp1 unexpected error_code={dec1.error_code}"
        assert ms1 < 50.0, f"{label} cold eval took {ms1:.2f}ms (>= 50ms)"

        t1 = time.perf_counter()
        dec2 = eng.evaluate({"operation": inp2})
        ms2 = (time.perf_counter() - t1) * 1000.0
        assert dec2.decision == exp2, f"{label} inp2 decision={dec2.decision}, reason={dec2.reason}"
        expected_err2 = -32010 if exp2 == "DENY" else None
        assert dec2.error_code == expected_err2, f"{label} inp2 unexpected error_code={dec2.error_code}"
        assert ms2 < 50.0, f"{label} uncached eval took {ms2:.2f}ms (>= 50ms)"

    # Legitimate large repeat patterns remain valid (< 50ms), while alt_8way_1024 (> 8192 states) stays -32011
    for idx, (pat, txt, exp_dec) in enumerate(
        (
            (r"^a{0,1024}x$", "a" * 1024 + "x", "ALLOW"),
            (r"^(?:a|b|c|d|e|f){0,600}!$", "ab" * 300 + "!", "ALLOW"),
            (r"^a{0,1024}x(?:a|b){0,1024}!$", "a" * 500 + "x" + "ba" * 200 + "!", "ALLOW"),
        ),
        start=420,
    ):
        _compile_safe_regex_nfa.cache_clear()
        eng.load_signed_bundle(
            {
                "bundle_epoch": idx,
                "rules": [
                    {
                        "id": f"r7-large-valid-{idx}",
                        "pep": "ANY",
                        "condition": f"request.operation.matches({json.dumps(pat)})",
                        "effect": "ALLOW",
                    }
                ],
            }
        )
        t0 = time.perf_counter()
        dec = eng.evaluate({"operation": txt})
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert dec.decision == exp_dec and dec.error_code is None
        assert elapsed_ms < 50.0, f"Large valid pattern {pat!r} took {elapsed_ms:.2f}ms"

    eng.load_signed_bundle(
        {
            "bundle_epoch": 430,
            "rules": [
                {
                    "id": "r7-alt-8way-1024",
                    "pep": "ANY",
                    "condition": r'request.operation.matches("(?:a|b|c|d|e|f|g|h){1024}")',
                    "effect": "ALLOW",
                }
            ],
        }
    )
    t0 = time.perf_counter()
    dec_over = eng.evaluate({"operation": "a" * 1024})
    over_ms = (time.perf_counter() - t0) * 1000.0
    assert dec_over.decision == "DENY"
    assert dec_over.error_code == -32011
    assert over_ms < 50.0

    # 2. Quantified parenthesized & named-group anchors + 3. Brace whitespace/non-ASCII literals (re.search parity)
    parity_cases: list[tuple[str, tuple[str, ...]]] = [
        (r"(?:^)?a", ("a", "ba", "?a", "")),
        (r"(?:^)+a", ("a", "ba", "")),
        (r"(?:^)*a", ("a", "ba", "*a")),
        (r"(?:$)?", ("abc", "", "\n")),
        (r"a(?:$)?", ("a", "ab", "b")),
        (r"(?:\b)+a", ("a", " a", "ba", "+a")),
        (r"(?:\A)*a", ("a", "ba", "*a")),
        (r"(^)?a", ("a", "ba", "?a")),
        (r"(?P<g0>^){1}(?P<g1>a){1}", ("a ", "ba", "a")),
        (r"(?P<g0>\b){2}a", ("a", " a", "ba")),
        (r"(?:^){0}a", ("a", "ba")),
        (r"(?:\b){0}a", ("a", "ba")),
        (r"{ 2 }", ("{ 2 }", "a", "")),
        (r"a{ 2 }", ("a{ 2 }", "aa", "a")),
        (r"a{1, 2}", ("a{1, 2}", "a", "aa")),
        (r"a{1 ,2}", ("a{1 ,2}", "a", "aa")),
        (r"a{, 2}", ("a{, 2}", "", "a")),
        (r"a{1, 2}{1, 2}", ("a{1, 2}{1, 2}", "aa")),
        (r"a{²}", ("a{²}", "a", "aa")),
        ("a{\u0662}", ("a{\u0662}", "a", "aa")),
        (r"^\b{ 2 }", ("{ 2 }", "\b{ 2 }", "a{ 2 }", " { 2 }")),
        (r"^a\b{ 2 }", ("a{ 2 }", "a{ 2 }x", "aa", "a")),
        (r"a{ 2 }+", ("a{ 2 }}", "a{ 2 }", "aa")),
        (r"(?P<g0>\b)?", ("", "a", " ")),
        (r"(?P<g0>\b)?a", ("a", "ba", " a")),
        (r"^a*?a$", ("", "a", "aaa", "ab")),
        (r"^a+?a$", ("", "a", "aa", "aaa")),
        (r"^a??a$", ("", "a", "aa", "aaa")),
        (r"^a{1,3}?a$", ("", "a", "aa", "aaaa", "aaaaa")),
        (r"(?:)*a", ("a", "")),
    ]
    for pat, samples in parity_cases:
        ast_node = compile_cel(f"request.operation.matches({json.dumps(pat, ensure_ascii=False)})")
        for val in samples:
            expected = re.search(pat, val) is not None
            actual = evaluate_cel_ast(ast_node, {"request": {"operation": val}})
            assert actual is expected, f"Parity mismatch for {pat!r} on {val!r}: got {actual}, expected {expected}"

    # 4. Possessive quantifiers (*+, ++, ?+, {m,n}+), bare quantified anchors, and a??? rejected fail-closed (-32011)
    for idx, pat in enumerate(
        (
            r"^a*+a$",
            r"^a++a$",
            r"^a?+a$",
            r"a{1,3}+a",
            r"(?:a)++",
            r"[a-z]*+a",
            r"^*",
            r"^+",
            r"^?",
            r"\b+",
            r"\A*",
            r"\Z?",
            r"a???",
        ),
        start=440,
    ):
        eng.load_signed_bundle(
            {
                "bundle_epoch": idx,
                "rules": [
                    {
                        "id": f"r7-reject-{idx}",
                        "pep": "ANY",
                        "condition": f"request.operation.matches({json.dumps(pat)})",
                        "effect": "ALLOW",
                    }
                ],
            }
        )
        t0 = time.perf_counter()
        dec = eng.evaluate({"operation": "aaa"})
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert dec.decision == "DENY", f"Pattern {pat!r} was not rejected"
        assert dec.error_code == -32011, f"Expected -32011 for {pat!r}, got {dec.error_code}"
        assert elapsed_ms < 50.0

    # 5. Cached AST evaluation latency remains well under 200us SLA
    cached_ast = compile_cel('request.operation.matches("^https?://[^/]+/.*$")')
    assert evaluate_cel_ast(cached_ast, {"request": {"operation": "https://example.com/api/v1"}}) is True
    t_ast = time.perf_counter()
    for _ in range(500):
        evaluate_cel_ast(cached_ast, {"request": {"operation": "https://example.com/api/v1"}})
    avg_us = ((time.perf_counter() - t_ast) * 1e6) / 500.0
    assert avg_us < 200.0, f"Cached AST eval avg {avg_us:.2f}us >= 200us"


def test_wc03_r8_challenger_r7_empty_brace_quantifier_remediation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import re

    bento_home = tmp_path / "bento_home"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))

    eng = PolicyEngine.default_local(bento_home=bento_home)

    # 1. Option A (Python `re` parity): `{,}` == `{0,}` (`*`), plus `{0,}`, `{,0}`, `{0,0}`, `{0}`, `{}` and spaced/non-ASCII braces
    parity_samples = ("", "a", "aaa", "a{,}", "b", "a{,}b", "a{}", "{}", "a{ 2 }", "a{ }")
    parity_patterns = (
        r"a{,}",
        r"^a{,}$",
        r"^a{,}b$",
        r"a{,}?",
        r"^a{,}?b$",
        r"a{0,}",
        r"^a{0,}$",
        r"a{,0}",
        r"^a{,0}$",
        r"^a{,0}b$",
        r"a{0,0}",
        r"^a{0,0}$",
        r"^a{0,0}b$",
        r"a{0}",
        r"^a{0}$",
        r"a{}",
        r"^a{}$",
        r"{}",
        r"a{ 2 }",
        r"a{ }",
        r"a{1, 2}",
        r"a{²}",
        r"a{ 2 }+",
        r"(?:^){,}",
        r"[{,}]",
        r"a\{,\}",
    )
    for pat in parity_patterns:
        ast_node = compile_cel(f"request.operation.matches({json.dumps(pat, ensure_ascii=False)})")
        for val in parity_samples:
            expected = re.search(pat, val) is not None
            actual = evaluate_cel_ast(ast_node, {"request": {"operation": val}})
            assert actual is expected, f"Parity mismatch for {pat!r} on {val!r}: got {actual}, expected {expected}"

    # 2. Fail-closed rejections (`DENY -32011`) for nested/possessive/unattached/double `{,}` patterns
    reject_patterns = (
        r"(?:a{,})+",
        r"(?:a{,})*",
        r"(?:a{,})?",
        r"^a{,}+a$",
        r"a{,}+",
        r"{,}",
        r"{,}a",
        r"^{,}",
        r"a|{,}",
        r"a{,}*",
        r"a{,}{1}",
        r"\b{,}",
        r"{0,}",
        r"{,0}",
        r"{0,0}",
        r"(?:a{0,0})+",
    )
    for idx, pat in enumerate(reject_patterns, start=500):
        eng.load_signed_bundle(
            {
                "bundle_epoch": idx,
                "rules": [
                    {
                        "id": f"r8-reject-{idx}",
                        "pep": "ANY",
                        "condition": f"request.operation.matches({json.dumps(pat)})",
                        "effect": "ALLOW",
                    }
                ],
            }
        )
        t0 = time.perf_counter()
        dec = eng.evaluate({"operation": "aaa"})
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert dec.decision == "DENY", f"Pattern {pat!r} was not rejected (got {dec.decision})"
        assert dec.error_code == -32011, f"Expected -32011 for {pat!r}, got {dec.error_code} ({dec.reason})"
        assert elapsed_ms < 50.0
