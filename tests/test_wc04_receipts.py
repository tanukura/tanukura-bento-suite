"""Comprehensive unit, durability, cryptography, CLI, and boundary tests for M3.4 (`WC-04`)."""

from __future__ import annotations

import ast
import hashlib
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from tanukura_bento.cli import app
from tanukura_bento.policy.port import PolicyEngine
from tanukura_bento.receipts import (
    ReceiptLedger,
    ZstdCorruptError,
    build_merkle_tree,
    compress_zst,
    decompress_zst,
    reconcile_ledger,
    reinitialize_on_key_loss,
    revoke_key,
    rotate_host_key,
    verify_inclusion_proof,
    verify_ledger,
)
from tanukura_bento.receipts.outbox import get_outbox_cursor
from tanukura_bento.receipts.sealer import xxh64
from tanukura_bento.storage.sqlite_kit import (
    append_host_lifecycle_receipt,
    init_hub_db,
    open_strict_sqlite,
)
from tanukura_bento.supervisor.breaker import BentodSupervisor
from tanukura_spec.governance import ExecutionReceipt

SUITE_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = SUITE_ROOT / "src" / "tanukura_bento"
CC_SRC = SUITE_ROOT.parent / "tanukura-tools" / "cipher-crest" / "src"
runner = CliRunner()


def test_wc04_rfc6962_merkle_tree_and_inclusion_proof_limits() -> None:
    leaves = [f"leaf-{i}".encode() for i in range(256)]
    tree = build_merkle_tree(leaves)
    assert len(tree.leaf_hashes) == 256
    assert len(tree.root_hash) == 64

    for idx in (0, 1, 42, 127, 255):
        proof = tree.proofs[idx]
        assert len(proof.hashes) <= 8
        assert verify_inclusion_proof(leaves[idx], proof, expected_root=tree.root_hash) is True
        assert verify_inclusion_proof(b"tampered-leaf", proof, expected_root=tree.root_hash) is False

    # Non-power-of-two leaf count
    odd_leaves = [f"odd-{i}".encode() for i in range(13)]
    odd_tree = build_merkle_tree(odd_leaves)
    for idx, leaf in enumerate(odd_leaves):
        assert verify_inclusion_proof(leaf, odd_tree.proofs[idx]) is True


def test_wc04_rfc8878_zstd_codec_and_xxh64_tamper_detection() -> None:
    assert xxh64(b"") == 0xEF46DB3751D8E999
    assert xxh64(b"abc") == 0x44BC2CF5AD770999

    sample = ("{\"seq\":1,\"ok\":true}\n" * 200).encode("utf-8")
    frame = compress_zst(sample)
    assert frame[:4] == b"\x28\xb5\x2f\xfd"
    assert decompress_zst(frame) == sample

    tampered_trailer = frame[:-1] + bytes([frame[-1] ^ 0xFF])
    with pytest.raises(ZstdCorruptError, match="VERIFY_ERR_ZSTD_CORRUPT"):
        decompress_zst(tampered_trailer)

    tampered_magic = b"\x00" + frame[1:]
    with pytest.raises(ZstdCorruptError, match="VERIFY_ERR_ZSTD_CORRUPT"):
        decompress_zst(tampered_magic)


def test_wc04_merkle_batching_256_and_10ms_window(tmp_path: Path) -> None:
    bento_home = tmp_path / "bento_home"
    ledger = ReceiptLedger(bento_home=bento_home, max_batch_size=256, max_batch_window_ms=10)
    try:
        items = [
            ledger.append_receipt(
                cartridge_id="model-mapper",
                capability="tanukura.vault.v1",
                operation=f"op_{i % 4}",
                input_sha256=hashlib.sha256(f"in-{i}".encode()).hexdigest(),
                output_sha256=hashlib.sha256(f"out-{i}".encode()).hexdigest(),
            )
            for i in range(257)
        ]
        time.sleep(0.04)
        ledger.flush()

        assert [r.seq for r in items] == list(range(1, 258))
        assert items[255].batch_id != items[256].batch_id
        assert len(items[42].merkle_inclusion_proof) <= 8

        for prev_r, cur_r in zip(items, items[1:], strict=False):
            assert cur_r.prev_receipt_sha256 == prev_r.receipt_sha256

        proof = ledger.get_inclusion_proof(items[42].receipt_id)
        assert len(proof.hashes) <= 8
        assert ledger.verify_inclusion_proof(items[42], proof) is True

        # Validate in-toto ExecutionReceipt compliance
        validated = ExecutionReceipt.model_validate(items[0].model_dump(by_alias=True))
        assert validated.signatures is not None
        assert validated.signatures.host_attestation.alg == "EdDSA"
    finally:
        ledger.close()


def test_wc04_cipher_crest_dual_attestation_and_key_epochs(tmp_path: Path) -> None:
    if str(CC_SRC) not in sys.path:
        sys.path.insert(0, str(CC_SRC))
    import cipher_crest.engine as cc_eng

    worker_kp = cc_eng.generate_ed25519_keypair()
    worker_claim = cc_eng.sign_worker_claim(
        {
            "operation": "tanukura.vault.v1/verify_weight",
            "input_sha256": "a" * 64,
            "output_sha256": "b" * 64,
            "duration_ms": 5,
        },
        worker_kp["private_jwk"],
    )

    bento_home = tmp_path / "bento_home"
    ledger = ReceiptLedger(bento_home=bento_home)
    try:
        r1 = ledger.append_receipt(
            cartridge_id="model-mapper",
            capability="tanukura.vault.v1",
            operation="verify_weight",
            input_sha256="a" * 64,
            output_sha256="b" * 64,
            worker_claim=worker_claim,
        )
        r2 = ledger.append_receipt(
            cartridge_id="model-mapper",
            capability="tanukura.vault.v1",
            operation="map_zero_copy",
            input_sha256="c" * 64,
            output_sha256="d" * 64,
        )
        ledger.flush()
        assert r1.signatures.worker_claim is not None
        assert cc_eng.verify_worker_claim(r1.signatures.worker_claim.model_dump(), worker_kp["public_jwk"])["valid"]

        rot = rotate_host_key(bento_home)
        kid2 = rot["new_kid"]
        assert kid2 != r1.host_kid

        r4 = ledger.append_receipt(
            cartridge_id="model-mapper",
            capability="tanukura.vault.v1",
            operation="post_rotate",
            input_sha256="e" * 64,
            output_sha256="f" * 64,
        )
        ledger.flush()
        assert r4.host_kid == kid2

        ok_ver = verify_ledger(bento_home / "receipts")
        assert ok_ver["verified"] is True

        # Revoke kid2 at seq=3 -> r4 (seq=4) must fail with VERIFY_ERR_KEY_REVOKED
        revoke_key(bento_home, kid=kid2, compromised_at_seq=3)
        rev_ver = verify_ledger(bento_home / "receipts" / "receipts.db")
        assert rev_ver["verified"] is False
        assert any("VERIFY_ERR_KEY_REVOKED" in e for e in rev_ver["errors"])

        # Reinitialize key epoch on key loss
        reinit = reinitialize_on_key_loss(bento_home, anchored_seq=10, last_anchored_root="9" * 64)
        assert reinit["event_type"] == "ledger.epoch_reinitialized.v1"
        assert reinit["new_kid"] != kid2
        assert r2.seq == 2
    finally:
        ledger.close()


def test_wc04_dur09_hlc_monotonicity_and_risk_clock_skew(tmp_path: Path) -> None:
    bento_home = tmp_path / "bento_home"
    now_ms = [1_800_000_000_000]
    ledger = ReceiptLedger(bento_home=bento_home, wall_clock_ms_fn=lambda: now_ms[0])
    try:
        r1 = ledger.append_receipt(tool_name="step1", input_sha256="1" * 64)
        now_ms[0] -= 2_000
        r2 = ledger.append_receipt(tool_name="step2", input_sha256="2" * 64)
        now_ms[0] -= 8_000  # total -10_000ms rollback > 5000ms threshold
        r3 = ledger.append_receipt(tool_name="step3", input_sha256="3" * 64)
        ledger.flush()

        assert (r1.hlc_wall_ms, r1.hlc_logical) < (r2.hlc_wall_ms, r2.hlc_logical) < (r3.hlc_wall_ms, r3.hlc_logical)
        assert r3.hlc.clock_skew_ms >= 5000
        assert "RISK-CLOCK-SKEW" in r3.flags
        assert r3.clock_skew_detected is True

        with open_strict_sqlite(bento_home / "control" / "hub.db", synchronous="FULL") as conn:
            risks = conn.execute("SELECT id FROM risks WHERE id = 'RISK-CLOCK-SKEW'").fetchall()
            assert risks
    finally:
        ledger.close()


def test_wc04_dur10_outbox_sealer_anchors_rollback_and_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bento_home = tmp_path / "bento_home"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))

    # Pre-create hub.db to exercise additive ALTER TABLE migration on sink_outbox_cursors
    init_hub_db(bento_home)

    ledger = ReceiptLedger(bento_home=bento_home)
    try:
        r1 = ledger.append_receipt(tool_name="outbox_1", input_sha256="a" * 64)
        r2 = ledger.append_receipt(tool_name="outbox_2", input_sha256="b" * 64)
        ledger.flush()

        attempts = [0]
        delivered: list[str] = []

        def _sink(batch: list[Any], idem_key: str) -> bool:
            attempts[0] += 1
            if attempts[0] == 1:
                raise ConnectionError("transient failure")
            delivered.append(idem_key)
            return True

        ledger.register_outbox_sink("siem_test", _sink)
        with pytest.raises(ConnectionError):
            ledger.pump_outbox("siem_test")
        cur_after_fail = get_outbox_cursor(bento_home, "siem_test")
        assert cur_after_fail["consecutive_failures"] == 1
        assert cur_after_fail["next_retry_epoch_ms"] > 0

        pump_res = ledger.pump_outbox("siem_test")
        assert pump_res["delivered"] == 2
        assert r1.receipt_id in delivered and r2.receipt_id in delivered
        cur_after_ok = get_outbox_cursor(bento_home, "siem_test")
        assert cur_after_ok["last_acked_seq"] == r2.seq
        assert cur_after_ok["consecutive_failures"] == 0

        seg = ledger.seal_current_segment()
        assert seg.path.is_file() and seg.path.name.endswith(".jsonl.zst")
        assert not list((bento_home / "receipts").rglob("*.tmp"))

        ledger.write_external_anchor()
    finally:
        ledger.close()

    # CLI verify on BOTH directory and .db file
    for target in (bento_home / "receipts", bento_home / "receipts" / "receipts.db"):
        res = runner.invoke(app, ["receipts", "verify", "--ledger", str(target), "--json"])
        assert res.exit_code == 0, res.stdout
        assert json.loads(res.stdout)["verified"] is True

    # CLI rotate & revoke
    rot_cli = runner.invoke(app, ["keys", "rotate", "--bento-home", str(bento_home), "--json"])
    assert rot_cli.exit_code == 0, rot_cli.stdout
    new_kid = json.loads(rot_cli.stdout)["new_kid"]
    assert new_kid

    # Tamper .jsonl.zst segment -> CLI verify exits 1 with VERIFY_ERR_ZSTD_CORRUPT
    seg_file = next((bento_home / "receipts" / "segments").rglob("*.jsonl.zst"))
    raw = bytearray(seg_file.read_bytes())
    raw[-1] ^= 0xFF
    seg_file.write_bytes(bytes(raw))
    bad_cli = runner.invoke(app, ["receipts", "verify", "--ledger", str(bento_home / "receipts"), "--json"])
    assert bad_cli.exit_code == 1
    assert "VERIFY_ERR_ZSTD_CORRUPT" in bad_cli.stdout

    # Simulate DB rollback -> LEDGER_FORK_OR_ROLLBACK_DETECTED, then reconcile
    (bento_home / "receipts" / "receipts.db").unlink()
    restarted = ReceiptLedger(bento_home=bento_home)
    with pytest.raises(RuntimeError, match="LEDGER_FORK_OR_ROLLBACK_DETECTED"):
        restarted.append_receipt(tool_name="after_rollback", input_sha256="c" * 64)
    rec = reconcile_ledger(bento_home)
    assert rec["rollback_reconciled"] is True
    rec_cli = runner.invoke(app, ["receipts", "reconcile", "--bento-home", str(bento_home), "--json"])
    assert rec_cli.exit_code == 0


@pytest.mark.anyio
async def test_wc04_dual_wiring_supervisor_policy_and_pax_hooks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bento_home = tmp_path / "bento_home"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))

    # 1. Host lifecycle receipt is signed and verifiable
    rcpt_id = append_host_lifecycle_receipt(bento_home, "host.booted.v1", {"boot_epoch": 1})
    assert rcpt_id.startswith("rcpt_")

    # 2. BentodSupervisor dispatch_wire_message + PolicyEngine denial + tanukura.receipt.v1/*
    sup = BentodSupervisor(bento_home=bento_home)
    sup.policy_engine.load_default_signed_bundle()
    ok_wire = sup.dispatch_wire_message(
        {
            "jsonrpc": "2.0",
            "id": "w_1",
            "method": "tanukura.vault.v1/list_models",
            "params": {},
            "_bento": {"wire_version": "1.0", "taint_level": "TRUSTED_USER", "workflow_run_id": "wf_wc04"},
        },
        cartridge_id="model-mapper",
    )
    assert "result" in ok_wire

    deny_wire = sup.dispatch_wire_message(
        {
            "jsonrpc": "2.0",
            "id": "w_2",
            "method": "tanukura.sandbox.v1/verify_patch",
            "params": {"is_write": True},
            "_bento": {"wire_version": "1.0", "taint_level": "UNTRUSTED_EXTERNAL", "workflow_run_id": "wf_wc04"},
        },
        cartridge_id="pr-proctor",
    )
    assert "error" in deny_wire
    assert deny_wire["error"]["code"] == -32012

    verify_rpc = sup.dispatch_wire_message(
        {
            "jsonrpc": "2.0",
            "id": "w_3",
            "method": "tanukura.receipt.v1/verify_chain",
            "params": {"ledger_path": str(bento_home / "receipts")},
            "_bento": {"wire_version": "1.0", "taint_level": "TRUSTED_USER", "workflow_run_id": "wf_wc04"},
        },
        cartridge_id="bentod",
    )
    assert verify_rpc["result"]["valid"] is True

    # 3. TanukuraBentoPlugin Hooks after_tool_execute records signed receipt
    from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin, TanukuraPluginSettings

    class _FakeHost:
        name = "tanukura"

    plugin = TanukuraBentoPlugin(_FakeHost(), TanukuraPluginSettings())
    hooks = next(c for c in plugin.get_capabilities() if hasattr(c, "after_tool_execute"))
    await hooks.after_tool_execute(
        SimpleNamespace(deps={"bento_home": str(bento_home), "taint_level": "TRUSTED_USER", "workflow_run_id": "wf_wc04"}),
        call=SimpleNamespace(tool_name="svg_validate", tool_call_id="tc_1"),
        tool_def=SimpleNamespace(name="svg_validate"),
        args={"path": "card.svg"},
        result={"ok": True},
    )

    ver = verify_ledger(bento_home / "receipts")
    assert ver["verified"] is True
    assert ver["verified_count"] >= 4

    # PolicyEngine direct DENY also emits verifiable receipt
    pe = PolicyEngine.default_local(bento_home=bento_home, ledger=sup.receipt_ledger)
    dec = pe.evaluate(
        cartridge_id="web-weaver",
        method="tanukura.policy.v1/evaluate",
        taint_level="UNTRUSTED_EXTERNAL",
        params={"network_egress": "https://evil.example"},
    )
    assert dec.decision == "DENY"
    sup.receipt_ledger.flush()
    assert verify_ledger(bento_home / "receipts")["verified"] is True


def test_wc04_playbook06_sole_receipts_db_writer_boundary() -> None:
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

    # Only receipts/ and storage/sqlite_kit.py (DDL/checkpoint only) may mention receipts.db
    for py_file in SRC_ROOT.rglob("*.py"):
        rel = py_file.relative_to(SRC_ROOT).as_posix()
        text = py_file.read_text(encoding="utf-8")
        if rel.startswith("receipts/"):
            assert "e2e_suite" not in _imports_in(py_file)
            continue
        if rel == "storage/sqlite_kit.py":
            assert "INSERT INTO receipts" not in text
            assert _imports_in(py_file).isdisjoint({"gateway", "supervisor", "policy", "hub_api", "fastapi"})
            continue
        assert "receipts.db" not in text, f"Unexpected receipts.db reference outside receipts/: {rel}"

    # Verify supervisor/breaker.py does not contain receipts.db literal and uses ReceiptLedger
    assert "receipts.db" not in (SRC_ROOT / "supervisor" / "breaker.py").read_text(encoding="utf-8")

    # Verify tanukura_spec stays pure Apache-2.0 (no cipher_crest or tanukura_bento)
    for spec_file in (SUITE_ROOT / "src" / "tanukura_spec").rglob("*.py"):
        mods = _imports_in(spec_file)
        assert mods.isdisjoint({"cipher_crest", "tanukura_bento", "receipts", "sqlite3", "fastapi"})


def test_wc04_r2_immutability_triggers_and_anchor_completeness(tmp_path: Path) -> None:
    """Challenges 1 & 2: triggers on batch_anchors/sealed_segments + completeness & non-empty sig check."""
    import shutil
    import sqlite3

    from tanukura_bento.storage.sqlite_kit import init_receipts_db

    home = tmp_path / "home"
    ledger = ReceiptLedger(bento_home=home)
    try:
        ledger.append_receipt(tool_name="t1", input_sha256="1" * 64)
        ledger.append_receipt(tool_name="t2", input_sha256="2" * 64)
        ledger.flush()
        ledger.seal_current_segment()
    finally:
        ledger.close()

    # Triggers on receipts.db created by ReceiptLedger
    db_path = home / "receipts" / "receipts.db"
    with open_strict_sqlite(db_path, synchronous="EXTRA") as conn:
        for tbl in ("batch_anchors", "sealed_segments"):
            with pytest.raises(sqlite3.DatabaseError, match="append-only"):
                conn.execute(f"DELETE FROM {tbl}")
            with pytest.raises(sqlite3.DatabaseError, match="append-only"):
                if tbl == "batch_anchors":
                    conn.execute("UPDATE batch_anchors SET signature = ''")
                else:
                    conn.execute("UPDATE sealed_segments SET sha256 = ''")

    # Triggers also exist when initialized via storage.sqlite_kit.init_receipts_db
    home2 = tmp_path / "home2"
    db2 = init_receipts_db(home2)
    with open_strict_sqlite(db2, synchronous="EXTRA") as conn:
        trigs = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
        }
        assert {
            "receipts_immutable_update",
            "receipts_immutable_delete",
            "batch_anchors_immutable_update",
            "batch_anchors_immutable_delete",
            "sealed_segments_immutable_update",
            "sealed_segments_immutable_delete",
        }.issubset(trigs)

    # Challenge 1: Removing triggers and deleting batch_anchors must fail verify_ledger
    copy_del = tmp_path / "copy_del"
    shutil.copytree(home, copy_del)
    with open_strict_sqlite(copy_del / "receipts" / "receipts.db", synchronous="EXTRA") as conn:
        conn.execute("DROP TRIGGER IF EXISTS batch_anchors_immutable_delete")
        conn.execute("DELETE FROM batch_anchors")
        conn.commit()
    res_del = verify_ledger(copy_del / "receipts" / "receipts.db")
    assert res_del["verified"] is False
    assert any("VERIFY_ERR_ANCHOR_MISSING" in e for e in res_del["errors"])

    # Challenge 2: Blanking batch_anchors.signature or payload must fail verify_ledger
    copy_sig = tmp_path / "copy_sig"
    shutil.copytree(home, copy_sig)
    with open_strict_sqlite(copy_sig / "receipts" / "receipts.db", synchronous="EXTRA") as conn:
        conn.execute("DROP TRIGGER IF EXISTS batch_anchors_immutable_update")
        conn.execute("UPDATE batch_anchors SET signature = ''")
        conn.commit()
    res_sig = verify_ledger(copy_sig / "receipts" / "receipts.db")
    assert res_sig["verified"] is False
    assert any("VERIFY_ERR_ANCHOR_SIG" in e for e in res_sig["errors"])


def test_wc04_r2_reinit_with_anchor_gap_and_rotation_payload_binding(tmp_path: Path) -> None:
    """Challenges 3 & 7: reinitialize_on_key_loss with anchored_seq > local_seq & rotation payload binding."""
    if str(CC_SRC) not in sys.path:
        sys.path.insert(0, str(CC_SRC))
    import cipher_crest.engine as cc_eng

    home = tmp_path / "home"
    ledger = ReceiptLedger(bento_home=home)
    try:
        for i in range(5):
            ledger.append_receipt(tool_name=f"op_{i}", input_sha256=hashlib.sha256(f"{i}".encode()).hexdigest())
        ledger.flush()
    finally:
        ledger.close()

    # Challenge 3: anchored_seq=10 > local_seq=5 -> valid_from_seq=6, verifies cleanly
    reinit = reinitialize_on_key_loss(home, anchored_seq=10, last_anchored_root="b" * 64)
    assert reinit["effective_seq"] == 6
    assert reinit["reinit_event"]["gap_start_seq"] == 5
    assert reinit["reinit_event"]["gap_end_seq"] == 10
    assert reinit["reinit_event"]["anchored_seq"] == 10
    assert reinit["reinit_event"]["last_anchored_root"] == "b" * 64

    ledger2 = ReceiptLedger(bento_home=home)
    try:
        r7 = ledger2.append_receipt(tool_name="post_reinit", input_sha256="c" * 64)
        ledger2.flush()
        assert r7.seq == 7
    finally:
        ledger2.close()

    ver = verify_ledger(home / "receipts")
    assert ver["verified"] is True, ver["errors"]
    assert ver["verified_count"] == 7

    # Challenge 7: Replaying an unrelated JWS signed by old_kid into rotation_receipt must fail
    root_kp = cc_eng.generate_ed25519_keypair()
    k1 = cc_eng.generate_ed25519_keypair()
    k2 = cc_eng.generate_ed25519_keypair()
    tr0 = cc_eng.create_trust_root_manifest(root_kp["private_jwk"], k1["public_jwk"], valid_from_seq=0)
    rot = cc_eng.rotate_key_epoch(
        tr0,
        root_private_jwk=root_kp["private_jwk"],
        old_private_jwk=k1["private_jwk"],
        new_public_jwk=k2["public_jwk"],
        new_private_jwk=k2["private_jwk"],
        effective_seq=3,
    )
    tampered_manifest = json.loads(json.dumps(rot["manifest"]))
    tampered_manifest["epochs"][1]["rotation_receipt"]["old_signature_jws"] = cc_eng.sign_jws_eddsa(
        {"unrelated": True, "effective_seq": 999},
        k1["private_jwk"],
        kid=k1["kid"],
    )
    tampered_tr = cc_eng.sign_jws_eddsa(tampered_manifest, root_kp["private_jwk"], kid=root_kp["kid"])
    bad_tr = cc_eng.verify_trust_root_manifest(tampered_tr, root_kp["public_jwk"])
    assert bad_tr["valid"] is False
    assert "binding" in str(bad_tr["error"]).lower()


def test_wc04_r2_crl_tamper_deleted_segment_and_external_anchors(tmp_path: Path) -> None:
    """Challenges 4, 5, 6: tampered crl.jws, deleted sealed segment, and malformed/unknown external anchors."""
    import shutil

    home = tmp_path / "home"
    ledger = ReceiptLedger(bento_home=home)
    try:
        ledger.append_receipt(tool_name="s1", input_sha256="1" * 64)
        ledger.append_receipt(tool_name="s2", input_sha256="2" * 64)
        ledger.flush()
        ledger.seal_current_segment()
        ledger.write_external_anchor()
    finally:
        ledger.close()

    # Challenge 4: Tampered/corrupted/unsigned crl.jws -> VERIFY_ERR_CRL_INVALID
    for mode in ("corrupt_sig", "unsigned_json", "empty"):
        crl_copy = tmp_path / f"crl_{mode}"
        shutil.copytree(home, crl_copy)
        crl_file = crl_copy / "receipts" / "crl.jws"
        if mode == "corrupt_sig":
            txt = crl_file.read_text(encoding="utf-8").strip()
            h_b64, p_b64, s_b64 = txt.split(".")
            bad_s = ("A" if s_b64[0] != "A" else "B") + s_b64[1:]
            crl_file.write_text(f"{h_b64}.{p_b64}.{bad_s}", encoding="utf-8")
        elif mode == "unsigned_json":
            crl_file.write_text('{"revocations": []}\n', encoding="utf-8")
        else:
            crl_file.write_text("", encoding="utf-8")
        res_crl = verify_ledger(crl_copy / "receipts")
        assert res_crl["verified"] is False
        assert any("VERIFY_ERR_CRL_INVALID" in e for e in res_crl["errors"]), (mode, res_crl["errors"])

    # Challenge 5: Deleted .jsonl.zst segment indexed in sealed_segments -> VERIFY_ERR_ZSTD_MISSING
    del_seg_copy = tmp_path / "del_seg"
    shutil.copytree(home, del_seg_copy)
    seg_file = next((del_seg_copy / "receipts" / "segments").rglob("*.jsonl.zst"))
    seg_file.unlink()
    res_seg = verify_ledger(del_seg_copy / "receipts")
    assert res_seg["verified"] is False
    assert any("VERIFY_ERR_ZSTD_MISSING" in e for e in res_seg["errors"])

    # Challenge 6: External anchors.jsonl validation
    anc_orig = (home / "control" / "anchors.jsonl").read_text(encoding="utf-8").strip()
    anc_obj = json.loads(anc_orig)

    for label, mutator in (
        ("unknown_kid", lambda d: d.update({"kid": "unknown-kid-999"})),
        ("empty_jws", lambda d: d.update({"jws": ""})),
        ("empty_kid", lambda d: d.update({"kid": ""})),
        ("unknown_batch", lambda d: d.update({"batch_id": "mkl_nonexistent"})),
        (
            "bad_sig",
            lambda d: d.update(
                {
                    "jws": ".".join(
                        [
                            d["jws"].split(".")[0],
                            d["jws"].split(".")[1],
                            ("A" if d["jws"].split(".")[2][0] != "A" else "B") + d["jws"].split(".")[2][1:],
                        ]
                    )
                }
            ),
        ),
    ):
        bad_anc_path = tmp_path / f"anchors_{label}.jsonl"
        d = dict(anc_obj)
        mutator(d)
        bad_anc_path.write_text(json.dumps(d) + "\n", encoding="utf-8")
        res_anc = verify_ledger(home / "receipts", anchors_path=bad_anc_path)
        assert res_anc["verified"] is False, label
        assert any("VERIFY_ERR_ANCHOR" in e for e in res_anc["errors"]), (label, res_anc["errors"])


def test_wc04_r2_pump_outbox_over_10k_backlog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reviewer Minor #3: pump_outbox must query WHERE seq > last_acked_seq without 10,000-row ceiling."""
    from tanukura_bento.policy.cel_engine import canonicalize_jcs
    from tanukura_bento.receipts.outbox import record_outbox_ack

    home = tmp_path / "home"
    ledger = ReceiptLedger(bento_home=home, auto_flush_timer=False)
    try:
        base_r = ledger.append_receipt(tool_name="seed", input_sha256="a" * 64)
        ledger.flush()
        base_stmt = base_r.to_statement_dict()

        # Bulk-insert 10,004 additional committed rows directly to test >10,000 backlog cleanly & fast
        with open_strict_sqlite(ledger.db_path, synchronous="EXTRA") as conn:
            rows_to_insert = []
            for seq_i in range(2, 10_006):
                stmt = json.loads(json.dumps(base_stmt))
                stmt["predicate"]["seq"] = seq_i
                stmt["predicate"]["receipt_id"] = f"rcpt_bulk_{seq_i:05d}"
                rows_to_insert.append(
                    (
                        seq_i,
                        f"rcpt_bulk_{seq_i:05d}",
                        "bentod",
                        "tanukura.receipt.v1",
                        "OK",
                        "ALLOW",
                        "ALLOW",
                        "a" * 64,
                        "a" * 64,
                        "0" * 64,
                        "sig",
                        "2026-11-28T00:00:00Z",
                        canonicalize_jcs(stmt),
                    )
                )
            conn.executemany(
                """
                INSERT INTO receipts (
                    seq, receipt_id, cartridge_id, capability, status, decision, decision_effect,
                    input_sha256, output_sha256, prev_receipt_sha256, host_attestation, timestamp, payload
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows_to_insert,
            )
            conn.commit()

        # Fail if pump_outbox falls back to list_receipts(limit=10_000)
        monkeypatch.setattr(
            ledger,
            "list_receipts",
            lambda **kw: (_ for _ in ()).throw(AssertionError("pump_outbox must not call list_receipts")),
        )

        # Ack up to seq 2, leaving 10,003 unacked receipts (seq 3..10,005), starting well before tail-10k
        record_outbox_ack(home, "siem_bulk", acked_seq=2)
        seen_seqs: list[int] = []

        def _sink(batch: list[Any], idem_key: str) -> bool:
            seq_num = int(batch[0].seq)
            seen_seqs.append(seq_num)
            return seq_num < 6

        import tanukura_bento.receipts.ledger as ledger_mod

        captured_counts: list[tuple[int, int, int]] = []
        orig_pump = ledger_mod.pump_outbox_items

        def _spy_pump(*, items: list[Any], **kw: Any) -> dict[str, Any]:
            captured_counts.append((len(items), int(items[0].seq), int(items[-1].seq)))
            return orig_pump(items=items, **kw)

        monkeypatch.setattr(ledger_mod, "pump_outbox_items", _spy_pump)
        ledger.register_outbox_sink("siem_bulk", _sink)
        res = ledger.pump_outbox("siem_bulk")
        assert captured_counts == [(10_003, 3, 10_005)]
        assert res["delivered"] == 3
        assert res["last_acked_seq"] == 5
        assert seen_seqs == [3, 4, 5, 6]
    finally:
        ledger.close()
