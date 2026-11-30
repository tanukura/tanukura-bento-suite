"""Comprehensive unit, boundary, licensing, and schema tests for `tanukura_bento.spec` / `tanukura_spec`."""

from __future__ import annotations

import ast
import json
import sqlite3
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

import tanukura_bento.manifest as legacy_manifest
import tanukura_spec
from tanukura_bento import spec
from tanukura_bento.spec import (
    CANONICAL_CAPABILITY_IDS,
    CAPABILITY_CONTRACTS,
    DRAFT_2020_12_URL,
    ERROR_METADATA,
    MAX_FRAME_BYTES,
    TIER1_CAPABILITIES,
    WIRE_VERSION,
    BatchAnchorHeader,
    BentoContextMetadata,
    BentoErrorCode,
    BentoEvent,
    BentoRpcError,
    CancelParams,
    CartridgeManifest,
    DriftPort,
    ExecutionReceipt,
    GenesisMigrationReceipt,
    HLCStamp,
    InferencePort,
    InitializeParams,
    InitializeResult,
    PingResult,
    PolicyDecision,
    PolicyEvaluateRequest,
    PolicyPort,
    ReceiptPort,
    SandboxPort,
    ScienceVerificationReceipt,
    StreamChunk,
    TaintLevel,
    VaultPort,
    VaultVerifyWeightRequest,
    WireEnvelope,
    WireError,
    WireErrorData,
    WireNotification,
    WireRequest,
    WireResponse,
    compute_contract_digests,
    elevate_taint,
    export_json_schemas,
    join_taint,
    max_taint,
    taint_join,
)

SUITE_ROOT = Path(__file__).resolve().parents[1]
SPEC_DIR = SUITE_ROOT / "src" / "tanukura_bento" / "spec"
ALIAS_DIR = SUITE_ROOT / "src" / "tanukura_spec"


def test_tanukura_spec_alias_parity() -> None:
    assert tanukura_spec.CartridgeManifest is spec.CartridgeManifest
    assert tanukura_spec.TaintLevel is spec.TaintLevel
    assert tanukura_spec.BentoErrorCode is spec.BentoErrorCode
    assert tanukura_spec.TIER1_CAPABILITIES is spec.TIER1_CAPABILITIES
    assert tanukura_spec.BentoEvent is legacy_manifest.BentoEvent


def test_strictly_six_tier1_capabilities_and_port_models() -> None:
    assert len(CANONICAL_CAPABILITY_IDS) == 6
    assert set(TIER1_CAPABILITIES.keys()) == {
        "tanukura.vault.v1",
        "tanukura.inference.v1",
        "tanukura.sandbox.v1",
        "tanukura.drift.v1",
        "tanukura.policy.v1",
        "tanukura.receipt.v1",
    }
    assert CAPABILITY_CONTRACTS is TIER1_CAPABILITIES
    assert TIER1_CAPABILITIES["tanukura.vault.v1"].operations == (
        "verify_weight",
        "map_zero_copy",
        "resolve_artifact",
        "list_models",
    )
    assert TIER1_CAPABILITIES["tanukura.inference.v1"].operations == (
        "complete",
        "complete_stream",
        "embed",
        "auto_yield_complete",
        "spark_metrics",
    )
    assert TIER1_CAPABILITIES["tanukura.sandbox.v1"].operations == (
        "verify_patch",
        "run_tests",
        "exec_isolated",
        "reclaim_vm_memory",
    )
    assert TIER1_CAPABILITIES["tanukura.drift.v1"].operations == (
        "scan_upstream",
        "triage_surface",
        "stage_parity_sync",
        "scan_science_feed",
    )
    assert TIER1_CAPABILITIES["tanukura.policy.v1"].operations == (
        "evaluate",
        "broker_secret",
        "request_approval",
        "check_quota",
    )
    assert TIER1_CAPABILITIES["tanukura.receipt.v1"].operations == (
        "append_receipt",
        "verify_chain",
        "export_evidence",
        "anchor_batch",
    )

    sha = "a" * 64
    v_req = VaultVerifyWeightRequest(
        artifact_uri="file:///models/qwen.gguf",
        expected_sha256=sha,
        target_runtime="llamacpp",
    )
    v_port = VaultPort(operation="verify_weight", request=v_req)
    assert v_port.contract_id == "tanukura.vault.v1"

    p_req = PolicyEvaluateRequest(
        cartridge_id="pr-proctor",
        operation="tanukura.sandbox.v1/verify_patch",
        target_resource="repo://pr-proctor",
        taint_level=TaintLevel.UNTRUSTED_EXTERNAL,
    )
    p_port = PolicyPort(operation="evaluate", request=p_req)
    assert p_port.contract_id == "tanukura.policy.v1"

    for port_cls in (VaultPort, InferencePort, SandboxPort, DriftPort, PolicyPort, ReceiptPort):
        assert port_cls.model_json_schema().get("additionalProperties") is False
        with pytest.raises(ValidationError):
            port_cls.model_validate({})
        with pytest.raises(ValidationError):
            port_cls.model_validate({"unexpected_extra_field_xyz": 123})

    with pytest.raises(ValidationError):
        VaultVerifyWeightRequest.model_validate(
            {
                "artifact_uri": "file:///m.gguf",
                "expected_sha256": sha,
                "target_runtime": "vllm",
                "extra_bad": True,
            }
        )


def test_taint_level_lattice_ordering_and_join() -> None:
    assert (
        TaintLevel.TRUSTED_SYSTEM
        < TaintLevel.TRUSTED_USER
        < TaintLevel.UNTRUSTED_INTERNAL
        < TaintLevel.UNTRUSTED_EXTERNAL
    )
    assert TaintLevel.UNTRUSTED_INTERNAL < TaintLevel.UNTRUSTED_EXTERNAL
    assert TaintLevel.UNTRUSTED_EXTERNAL > TaintLevel.TRUSTED_SYSTEM
    assert TaintLevel.TRUSTED_USER <= TaintLevel.TRUSTED_USER
    assert TaintLevel.UNTRUSTED_EXTERNAL >= TaintLevel.UNTRUSTED_INTERNAL

    assert join_taint(TaintLevel.TRUSTED_SYSTEM, TaintLevel.UNTRUSTED_INTERNAL) == TaintLevel.UNTRUSTED_INTERNAL
    assert elevate_taint("TRUSTED_USER", "UNTRUSTED_EXTERNAL") == TaintLevel.UNTRUSTED_EXTERNAL
    assert taint_join(TaintLevel.TRUSTED_SYSTEM) == TaintLevel.TRUSTED_SYSTEM
    assert max_taint([TaintLevel.TRUSTED_USER, TaintLevel.UNTRUSTED_INTERNAL]) == TaintLevel.UNTRUSTED_INTERNAL

    with pytest.raises(ValueError):
        TaintLevel("UNKNOWN_TAINT")
    with pytest.raises(ValueError):
        join_taint("TRUSTED_USER", "BOGUS_LEVEL")

    for op in (
        lambda: TaintLevel.TRUSTED_SYSTEM < "INVALID",
        lambda: TaintLevel.TRUSTED_SYSTEM <= "INVALID",
        lambda: TaintLevel.TRUSTED_SYSTEM > "INVALID",
        lambda: TaintLevel.TRUSTED_SYSTEM >= "INVALID",
        lambda: "INVALID" < TaintLevel.TRUSTED_SYSTEM,
        lambda: TaintLevel.TRUSTED_SYSTEM < "Z",
    ):
        with pytest.raises(TypeError):
            op()


def test_error_taxonomy_all_14_codes_and_validation() -> None:
    expected_codes = {
        -32001: "BENTO_ERR_UNAUTHENTICATED",
        -32002: "BENTO_ERR_CAPABILITY_MISMATCH",
        -32008: "BENTO_ERR_BACKPRESSURE_SHED",
        -32010: "BENTO_ERR_POLICY_DENIED",
        -32011: "BENTO_ERR_POLICY_FAIL_CLOSED",
        -32012: "BENTO_ERR_TAINT_VIOLATION",
        -32015: "BENTO_ERR_APPROVAL_REQUIRED",
        -32020: "BENTO_ERR_QUOTA_EXCEEDED",
        -32024: "BENTO_ERR_CARTRIDGE_REVOKED",
        -32025: "BENTO_ERR_STORAGE_EXHAUSTED",
        -32030: "BENTO_ERR_CIRCUIT_OPEN",
        -32040: "BENTO_ERR_DEADLINE_EXCEEDED",
        -32090: "BENTO_ERR_PROTOCOL_CORRUPTION",
        -32091: "BENTO_ERR_POISON_INPUT",
    }
    assert len(BentoErrorCode) == 14
    for code_int, name in expected_codes.items():
        enum_val = BentoErrorCode(code_int)
        assert enum_val.name == name
        assert enum_val in ERROR_METADATA
        assert ERROR_METADATA[enum_val]["error_code"] == name

    data = WireErrorData.model_validate({"error_code": "BENTO_ERR_TAINT_VIOLATION", "retryable": False})
    err = BentoRpcError(code=-32012, message="Tainted egress blocked", data=data)
    assert err.code == BentoErrorCode.BENTO_ERR_TAINT_VIOLATION
    assert WireError is BentoRpcError

    for invalid_code in (-32000, -31999, 0, 500, True):
        with pytest.raises(ValidationError):
            BentoRpcError.model_validate({"code": invalid_code, "message": "bad"})

    with pytest.raises(ValidationError):
        WireErrorData.model_validate({"error_code": "BENTO_ERR_DOES_NOT_EXIST", "retryable": False})
    with pytest.raises(ValidationError):
        BentoRpcError(
            code=BentoErrorCode.BENTO_ERR_TAINT_VIOLATION,
            message="mismatched",
            data=WireErrorData(error_code="BENTO_ERR_UNAUTHENTICATED", retryable=False),
        )


def test_wire_envelope_and_control_models() -> None:
    assert WIRE_VERSION == "1.0"
    assert MAX_FRAME_BYTES == 16 * 1024 * 1024
    assert WireEnvelope is WireRequest

    req = WireRequest.model_validate(
        {
            "jsonrpc": "2.0",
            "id": "req_01",
            "method": "tanukura.sandbox.v1/verify_patch",
            "params": {"workspace_sha256": "b" * 64},
            "_bento": {
                "wire_version": "1.0",
                "tenant_id": "tnt_1",
                "workspace_id": "ws_1",
                "taint_level": "UNTRUSTED_EXTERNAL",
                "stream": False,
            },
        }
    )
    assert req.bento.taint_level == TaintLevel.UNTRUSTED_EXTERNAL
    assert isinstance(BentoContextMetadata(), BentoContextMetadata)

    resp = WireResponse(id="req_01", result={"ok": True})
    assert resp.result == {"ok": True}
    with pytest.raises(ValidationError):
        WireResponse(id="req_01", result={"ok": True}, error=BentoRpcError(code=-32001, message="nope"))
    with pytest.raises(ValidationError):
        WireResponse(id="req_01")

    WireNotification(method="bento.worker.initialized", params={})
    InitializeParams(supported_wire_versions=["1.0"], host_nonce="nonce-1")
    InitializeResult(
        cartridge_id="model-mapper",
        version="0.1.0",
        cartridge_digest="c" * 64,
        provided_capabilities=["tanukura.vault.v1"],
        schema_sha256s={"tanukura.vault.v1": "d" * 64},
        pid=1234,
    )
    StreamChunk(request_id="req_01", seq=0, delta="hello")
    CancelParams(request_id="req_01", reason="DEADLINE_EXCEEDED")
    PingResult(status="HEALTHY", memory_rss_mb=42.5, inflight=1)


def test_cartridge_manifest_three_shapes_yaml_and_constraints() -> None:
    exp_date = (date.today() + timedelta(days=30)).isoformat()
    q_date = (date.today() + timedelta(days=20)).isoformat()

    # Shape 1: Playbook 03 YAML
    yaml_text = f"""
apiVersion: tanukura.dev/v1
kind: Cartridge
metadata:
  id: pr-proctor
  name: PR Proctor
  version: 0.2.0
  tier: tier3_product
  owner: platform-eng
  license: Apache-2.0
runtime:
  transport: uds
  entrypoint: ["pr-proctor", "serve-worker"]
  isolation: microvm
  resources:
    max_memory_mb: 2048
    max_concurrent_requests: 4
capabilities:
  provides:
    - contract: tanukura.sandbox.v1
      operations: ["verify_patch", "run_tests"]
  requires:
    - contract: tanukura.vault.v1
      optional: true
lifecycle:
  status: experimental
  sunset_date: "{exp_date}"
"""
    m1 = CartridgeManifest.from_yaml(yaml_text)
    assert m1.id == "pr-proctor"
    assert m1.metadata.id == "pr-proctor"
    assert m1.capabilities.provides[0].contract == "tanukura.sandbox.v1"

    # Shape 2: E2E Tier 1 `spec.*` shape
    m2 = CartridgeManifest.model_validate(
        {
            "apiVersion": "tanukura.dev/v1",
            "kind": "Cartridge",
            "metadata": {"id": "sample-box", "name": "Sample Box", "version": "0.1.0", "license": "Apache-2.0"},
            "spec": {"runtime": {"transport": "stdio"}, "provides": [{"capability": "tanukura.vault.v1"}]},
        }
    )
    assert m2.id == "sample-box"
    assert m2.capabilities.provides[0].contract == "tanukura.vault.v1"

    # Shape 3: E2E Tier 2 compact flat shape
    m3 = CartridgeManifest.model_validate(
        {
            "id": "sample-cartridge",
            "version": "0.1.0",
            "license": "Apache-2.0",
            "provides": ["tanukura.vault.v1"],
            "lifecycle": {"status": "quarantined_draft", "sunset_date": q_date},
        }
    )
    assert m3.id == "sample-cartridge"

    # Shape 4: tanukura-wire/v1 transport & YAML URL/colon list items + unquoted numeric version
    m_wire = CartridgeManifest.model_validate(
        {
            "apiVersion": "tanukura.dev/v1",
            "kind": "Cartridge",
            "metadata": {"id": "e2e-wire", "name": "E2E Wire", "version": "1.0.0", "license": "AGPL-3.0-only"},
            "spec": {"runtime": {"transport": "tanukura-wire/v1", "entrypoint": ["python", "-m", "e2e_wire"]}},
        }
    )
    assert m_wire.runtime.transport == "tanukura-wire/v1"

    m_yaml_url = CartridgeManifest.from_yaml(
        "id: url-list-test\n"
        "version: 1.0\n"
        "permissions:\n"
        "  network_egress:\n"
        "    mode: allowlist\n"
        "    domains:\n"
        "      - https://api.github.com\n"
        "events:\n"
        "  publishes:\n"
        "    - foo:bar\n"
    )
    assert m_yaml_url.metadata.version == "1.0"
    assert m_yaml_url.permissions.network_egress.domains == ["https://api.github.com"]
    assert m_yaml_url.events.publishes == ["foo:bar"]

    # Reject empty, unknown field, spec smuggling, sunset trailing garbage, non-kebab id, 7th capability, bad sunset bounds
    with pytest.raises(ValidationError):
        CartridgeManifest.model_validate({})
    with pytest.raises(ValidationError):
        CartridgeManifest.model_validate({"id": "ok-id", "unknown_field": 1})
    with pytest.raises(ValidationError):
        CartridgeManifest.model_validate(
            {
                "metadata": {"id": "valid-id"},
                "spec": {"metadata": {"id": "evil-smuggled"}, "apiVersion": "tanukura.dev/v1"},
            }
        )
    with pytest.raises(ValidationError):
        CartridgeManifest.model_validate(
            {
                "id": "sunset-bad",
                "lifecycle": {"status": "experimental", "sunset_date": f"{exp_date}garbage"},
            }
        )
    with pytest.raises(ValidationError):
        CartridgeManifest.model_validate({"id": "Not_Kebab_Case!", "provides": ["tanukura.vault.v1"]})
    with pytest.raises(ValidationError):
        CartridgeManifest.model_validate({"id": "ok-id", "provides": ["tanukura.custom.v1"]})
    with pytest.raises(ValidationError):
        CartridgeManifest.model_validate(
            {
                "id": "ok-id",
                "provides": ["tanukura.vault.v1"],
                "lifecycle": {"status": "experimental", "sunset_date": (date.today() + timedelta(days=61)).isoformat()},
            }
        )
    with pytest.raises(ValidationError):
        CartridgeManifest.model_validate(
            {
                "id": "ok-id",
                "provides": ["tanukura.vault.v1"],
                "lifecycle": {
                    "status": "quarantined_draft",
                    "sunset_date": (date.today() + timedelta(days=46)).isoformat(),
                },
            }
        )


def test_events_policy_decision_and_receipts() -> None:
    evt = BentoEvent.model_validate({"topic": "model.verified", "source_app": "model-mapper", "payload": {"k": 1}})
    assert evt.topic == "model.verified"
    with pytest.raises(ValidationError):
        BentoEvent.model_validate({"topic": "x", "source_app": "y", "extra": 1})

    pd_allow = PolicyDecision.model_validate({"decision": "ALLOW", "reason": "ok", "rule_id": "rule-1"})
    assert pd_allow.decision == "ALLOW"
    pd_app = PolicyDecision.model_validate({"decision": "ALLOW_WITH_APPROVAL", "approval_token_id": "tok-123"})
    assert pd_app.approval_token_id == "tok-123"
    with pytest.raises(ValidationError):
        PolicyDecision.model_validate({"decision": "ALLOW_WITH_APPROVAL"})

    sha1 = "1" * 64
    sha2 = "2" * 64
    r_compact = ExecutionReceipt.model_validate(
        {
            "seq": 0,
            "cartridge_id": "model-mapper",
            "capability": "tanukura.vault.v1",
            "input_sha256": sha1,
            "output_sha256": sha2,
            "merkle_inclusion_proof": ["3" * 64],
            "host_attestation": "jws-sig",
        }
    )
    assert r_compact.seq == 0

    r_intoto = ExecutionReceipt.model_validate(
        {
            "_type": "https://in-toto.io/Statement/v1",
            "subject": [{"name": "tanukura.sandbox.v1/verify_patch", "digest": {"sha256": sha1}}],
            "predicateType": "https://tanukura.dev/attestation/execution-receipt/v1",
            "predicate": {
                "receipt_id": "rcpt_01",
                "seq": 1042,
                "prev_receipt_sha256": sha2,
                "actor": {"cartridge_id": "pr-proctor"},
                "inputs": {"operation": "tanukura.sandbox.v1/verify_patch", "input_sha256": sha1},
                "merkle_batch": {"batch_id": "mkl_01", "batch_merkle_root": sha2, "merkle_inclusion_proof": [sha1]},
            },
        }
    )
    assert r_intoto.predicate is not None and r_intoto.predicate.seq == 1042

    # In-toto ExecutionReceipt with defaulted seq and decision (E2E Tier 1 shape)
    r_intoto_min = ExecutionReceipt.model_validate(
        {
            "_type": "https://in-toto.io/Statement/v1",
            "predicateType": "https://tanukura.dev/attestation/execution-receipt/v1",
            "subject": [{"name": "e2e-sample", "digest": {"sha256": "0" * 64}}],
            "predicate": {"receipt_id": "rcpt_01", "decision": "ALLOW"},
        }
    )
    assert r_intoto_min.predicate is not None
    assert r_intoto_min.predicate.seq == 0
    assert r_intoto_min.predicate.decision == "ALLOW"

    for bad_receipt in (
        {},
        {"seq": -1, "cartridge_id": "a", "capability": "b", "input_sha256": sha1, "output_sha256": sha2, "merkle_inclusion_proof": [], "host_attestation": "x"},
        {"seq": 0, "cartridge_id": "a", "capability": "b", "input_sha256": "short", "output_sha256": sha2, "merkle_inclusion_proof": [], "host_attestation": "x"},
        {"seq": 0, "cartridge_id": "a", "capability": "b", "input_sha256": sha1, "output_sha256": sha2, "prev_receipt_sha256": "invalid_prev_sha", "merkle_inclusion_proof": [], "host_attestation": "x"},
        {"seq": 0, "cartridge_id": "a", "capability": "b", "input_sha256": sha1, "output_sha256": sha2, "merkle_inclusion_proof": [sha1] * 9, "host_attestation": "x"},
        {"seq": 0, "cartridge_id": "a", "capability": "b", "input_sha256": sha1, "output_sha256": sha2, "merkle_inclusion_proof": [], "host_attestation": "  "},
    ):
        with pytest.raises(ValidationError):
            ExecutionReceipt.model_validate(bad_receipt)

    sci = ScienceVerificationReceipt(
        challenge_id="chal-1",
        lean_kernel_passed=True,
        axioms_used=["propext"],
        numerical_passed=True,
        audit_card_sha256=sha1,
    )
    assert sci.lean_kernel_passed is True
    BatchAnchorHeader(
        batch_id="b1",
        ledger_instance_uuid="u1",
        boot_epoch=1,
        first_seq=0,
        last_seq=10,
        prev_batch_root=sha1,
        merkle_root=sha2,
    )
    GenesisMigrationReceipt(legacy_row_count=5, legacy_archive_sha256=sha1, host_attestation="sig")
    HLCStamp(wall_epoch_ms=1795662900000, logical=1, boot_epoch=2)


def test_spec_ast_and_runtime_import_isolation() -> None:
    allowed_spec_top = {
        "__future__",
        "datetime",
        "enum",
        "hashlib",
        "json",
        "re",
        "typing",
        "uuid",
        "pydantic",
        "tanukura_spec",
    }
    forbidden_modules = {
        "os",
        "sys",
        "pathlib",
        "sqlite3",
        "subprocess",
        "socket",
        "ctypes",
        "fastapi",
        "starlette",
        "httpx",
        "typer",
        "uvicorn",
        "PyQt5",
        "yaml",
        "bentod",
        "hub_api",
        "gateway",
    }

    canonical_py = list(ALIAS_DIR.rglob("*.py"))
    wrapper_py = list(SPEC_DIR.rglob("*.py"))
    assert len(canonical_py) >= 8 and len(wrapper_py) >= 8

    for py_file in canonical_py:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top not in forbidden_modules, f"{py_file}: forbidden import {alias.name}"
                    assert top != "tanukura_bento", f"{py_file}: canonical tanukura_spec must not import tanukura_bento"
                    assert top in allowed_spec_top, f"{py_file}: unexpected import {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                assert top not in forbidden_modules, f"{py_file}: forbidden import {node.module}"
                assert top != "tanukura_bento", f"{py_file}: canonical tanukura_spec must not import tanukura_bento"
                assert top in allowed_spec_top, f"{py_file}: unexpected import {node.module}"

    for py_file in wrapper_py:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in {"__future__", "tanukura_spec"}, f"{py_file}: wrapper unexpected import {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                assert top in {"__future__", "tanukura_spec"}, f"{py_file}: wrapper unexpected import {node.module}"

    # Fresh subprocess import isolation: `import tanukura_spec` must NOT load tanukura_bento or runtime deps
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, tanukura_spec; "
                "bad=[m for m in sys.modules if any(x in m for x in "
                "('fastapi','sqlite3','uvicorn','httpx','starlette','tanukura_bento'))]; "
                "assert not bad, bad"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"tanukura_spec runtime isolation failed:\n{proc.stderr}\n{proc.stdout}"


def test_spec_apache2_licensing_hygiene() -> None:
    for root in (SPEC_DIR, ALIAS_DIR):
        lic = (root / "LICENSE").read_text(encoding="utf-8")
        assert "Apache License" in lic and "Version 2.0" in lic
        notice = (root / "NOTICE").read_text(encoding="utf-8")
        assert "Copyright 2026 Tanukura" in notice

    for py_file in list(SPEC_DIR.rglob("*.py")) + list(ALIAS_DIR.rglob("*.py")):
        lines = py_file.read_text(encoding="utf-8").splitlines()
        head = "\n".join(lines[:15])
        assert "SPDX-License-Identifier: Apache-2.0" in head, f"Missing Apache-2.0 SPDX in {py_file}"
        assert "Copyright 2026 Tanukura" in head, f"Missing copyright in {py_file}"

    for any_file in list(SPEC_DIR.rglob("*")) + list(ALIAS_DIR.rglob("*")):
        if any_file.is_file() and "__pycache__" not in any_file.parts and any_file.suffix != ".pyc":
            content = any_file.read_text(encoding="utf-8")
            assert "AGPL" not in content, f"Copyleft marker found in {any_file}"
            assert "GPL" not in content, f"GPL marker found in {any_file}"
            assert "tanukura-suite-private" not in content
            assert "bentod-enterprise" not in content

    root_license = (SUITE_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "GNU AFFERO GENERAL PUBLIC LICENSE" in root_license
    root_pyproject = (SUITE_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'license = { text = "AGPL-3.0-only" }' in root_pyproject


def test_draft_2020_12_schemas_and_compiled_artifacts() -> None:
    schemas = export_json_schemas()
    assert len(schemas) >= 6
    digests = compute_contract_digests()
    assert digests == compute_contract_digests()

    for root in (ALIAS_DIR, SPEC_DIR):
        schema_files = sorted((root / "schemas").glob("*.schema.json"))
        assert len(schema_files) >= 6
        for sf in schema_files:
            data = json.loads(sf.read_text(encoding="utf-8"))
            assert data.get("$schema") == DRAFT_2020_12_URL
            if data.get("type") == "object":
                assert data.get("additionalProperties") is False

        for jf in root.rglob("*.json"):
            data = json.loads(jf.read_text(encoding="utf-8"))
            if data.get("type") == "object":
                assert data.get("additionalProperties") is False

        compiled_dir = root / "compiled"
        manifest = json.loads((compiled_dir / "digests.json").read_text(encoding="utf-8"))
        for name in schemas:
            assert name in manifest["contracts"]
            assert (compiled_dir / "proto3" / f"{name}.proto").exists()
            assert (compiled_dir / "zod" / f"{name}.ts").exists()
            assert (compiled_dir / "sqlite_strict" / f"{name}.sql").exists()
            assert (compiled_dir / "wit" / f"{name}.wit").exists()

    # Exact parity between src/tanukura_spec/{schemas,compiled} and src/tanukura_bento/spec/{schemas,compiled}
    for sub in ("schemas", "compiled"):
        src_files = sorted(p for p in (ALIAS_DIR / sub).rglob("*") if p.is_file())
        mir_files = sorted(p for p in (SPEC_DIR / sub).rglob("*") if p.is_file())
        assert [p.relative_to(ALIAS_DIR) for p in src_files] == [p.relative_to(SPEC_DIR) for p in mir_files]
        for sp, mp in zip(src_files, mir_files, strict=True):
            assert sp.read_bytes() == mp.read_bytes(), f"Parity mismatch: {sp} vs {mp}"

    # Verify all 12 SQLite STRICT DDL files execute cleanly and support multi-row inserts
    for sql_file in sorted((ALIAS_DIR / "compiled" / "sqlite_strict").glob("*.sql")):
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.executescript(sql_file.read_text(encoding="utf-8"))
            if sql_file.name == "execution_receipt.sql":
                for i in range(2):
                    conn.execute(
                        "INSERT INTO execution_receipt (_type, cartridge_id, seq) VALUES (?, ?, ?)",
                        ("https://in-toto.io/Statement/v1", "model-mapper", i),
                    )
                    conn.execute(
                        "INSERT INTO signature_entry (alg, kid, jws) VALUES (?, ?, ?)",
                        ("EdDSA", f"kid_{i}", f"jws_{i}"),
                    )
                assert conn.execute("SELECT COUNT(*) FROM execution_receipt").fetchone()[0] == 2
        finally:
            conn.close()
