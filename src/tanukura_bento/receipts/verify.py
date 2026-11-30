"""Offline 6-step `ReceiptLedger` verifier accepting both `.db` files and `receipts/` dirs (`WC-04`)."""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from tanukura_bento.manifest import get_bento_home
from tanukura_bento.policy.cel_engine import _load_cipher_crest_engine
from tanukura_bento.receipts.keys import verify_crl_file, verify_trust_root_file
from tanukura_bento.receipts.merkle import (
    compute_receipt_core_sha256,
    verify_inclusion_proof,
)
from tanukura_bento.receipts.outbox import read_external_anchors
from tanukura_bento.receipts.sealer import ZstdCorruptError, read_sealed_segment
from tanukura_bento.storage.sqlite_kit import open_strict_sqlite
from tanukura_spec.governance import ExecutionReceipt


def _verify_result(
    *,
    verified: bool,
    receipt_count: int,
    verified_count: int,
    first_seq: int,
    last_seq: int,
    errors: list[str],
    segment_count: int = 0,
    anchor_count: int = 0,
) -> dict[str, Any]:
    return {
        "verified": bool(verified and not errors),
        "valid": bool(verified and not errors),
        "receipt_count": int(receipt_count),
        "verified_count": int(verified_count),
        "first_seq": int(first_seq),
        "last_seq": int(last_seq),
        "segment_count": int(segment_count),
        "anchor_count": int(anchor_count),
        "errors": list(errors),
    }


def verify_ledger(
    ledger_path: str | Path | None = None,
    *,
    trust_root_path: str | Path | None = None,
    anchors_path: str | Path | None = None,
    from_seq: int = 0,
) -> dict[str, Any]:
    """Perform offline 6-step cryptographic verification of a `ReceiptLedger` `.db` or directory."""
    cc = _load_cipher_crest_engine()
    if cc is None:
        return _verify_result(
            verified=False,
            receipt_count=0,
            verified_count=0,
            first_seq=0,
            last_seq=0,
            errors=["VERIFY_ERR_CRYPTO_MISSING: cipher_crest.engine unavailable"],
        )

    target = Path(ledger_path).resolve() if ledger_path is not None else (get_bento_home() / "receipts")
    if not target.exists():
        return _verify_result(
            verified=False,
            receipt_count=0,
            verified_count=0,
            first_seq=0,
            last_seq=0,
            errors=[f"VERIFY_ERR_LEDGER_MISSING: {target} does not exist"],
        )

    is_dir = target.is_dir()
    receipts_dir = target if is_dir else target.parent
    db_path = (receipts_dir / "receipts.db") if is_dir else target

    # Step 1: Verify trust_root.jws and load key epochs + CRL
    tr_path = Path(trust_root_path).resolve() if trust_root_path is not None else (receipts_dir / "trust_root.jws")
    tr_res = verify_trust_root_file(tr_path)
    if not tr_res.get("valid") or not isinstance(tr_res.get("manifest"), Mapping):
        return _verify_result(
            verified=False,
            receipt_count=0,
            verified_count=0,
            first_seq=0,
            last_seq=0,
            errors=[str(tr_res.get("error") or "VERIFY_ERR_TRUST_ROOT: invalid trust_root.jws")],
        )
    manifest: dict[str, Any] = dict(tr_res["manifest"])
    root_pub_jwk = manifest.get("root_public_jwk")

    errors: list[str] = []
    crl_path = receipts_dir / "crl.jws"
    if not crl_path.is_file() and (receipts_dir.parent / "crl.jws").is_file():
        crl_path = receipts_dir.parent / "crl.jws"
    crl_revocations: dict[str, int] = {}
    if crl_path.is_file():
        crl_res = verify_crl_file(crl_path, root_public_jwk=root_pub_jwk)
        if not crl_res.get("valid"):
            errors.append(str(crl_res.get("error") or f"VERIFY_ERR_CRL_INVALID: invalid {crl_path.name}"))
        else:
            crl_revocations = dict(crl_res.get("revocations") or {})

    db_rows: list[dict[str, Any]] = []
    db_anchors: list[dict[str, Any]] = []
    db_segments: dict[str, str] = {}
    db_segment_rows: list[dict[str, Any]] = []

    if db_path.is_file():
        try:
            with contextlib.closing(open_strict_sqlite(db_path, read_only=True)) as conn:
                rows = conn.execute(
                    "SELECT seq, receipt_id, cartridge_id, capability, status, decision, "
                    "decision_effect, input_sha256, output_sha256, prev_receipt_sha256, "
                    "host_attestation, timestamp, payload "
                    "FROM receipts WHERE seq >= ? ORDER BY seq ASC",
                    (int(from_seq),),
                ).fetchall()
                db_rows = [dict(r) for r in rows]
                for a_row in conn.execute("SELECT * FROM batch_anchors ORDER BY first_seq ASC").fetchall():
                    db_anchors.append(dict(a_row))
                for s_row in conn.execute(
                    "SELECT segment_id, segment_path, first_seq, last_seq, sha256 "
                    "FROM sealed_segments ORDER BY first_seq ASC"
                ).fetchall():
                    s_dict = dict(s_row)
                    db_segment_rows.append(s_dict)
                    db_segments[Path(str(s_row["segment_path"])).name] = str(s_row["sha256"])
        except sqlite3.Error as exc:
            errors.append(f"VERIFY_ERR_DB_CORRUPT: {exc}")
            return _verify_result(
                verified=False,
                receipt_count=0,
                verified_count=0,
                first_seq=0,
                last_seq=0,
                errors=errors,
            )

    # Step 2: If directory mode, decode & verify all .jsonl.zst segments
    segment_records_by_seq: dict[int, dict[str, Any]] = {}
    segment_count = 0
    if is_dir:
        seg_dir = receipts_dir / "segments"
        seg_files = sorted(seg_dir.rglob("*.jsonl.zst")) if seg_dir.is_dir() else []
        segment_count = len(seg_files)
        present_seg_names = {sf.name for sf in seg_files}
        for s_row in db_segment_rows:
            if int(s_row["last_seq"]) < int(from_seq):
                continue
            seg_name = Path(str(s_row["segment_path"])).name
            if seg_name not in present_seg_names:
                errors.append(
                    f"VERIFY_ERR_ZSTD_MISSING: sealed segment {seg_name} "
                    f"(seq {s_row['first_seq']}..{s_row['last_seq']}) missing from {seg_dir}"
                )
        for seg_file in seg_files:
            seg_bytes = seg_file.read_bytes()
            actual_sha = hashlib.sha256(seg_bytes).hexdigest()
            expected_sha = db_segments.get(seg_file.name)
            if expected_sha and actual_sha != expected_sha:
                errors.append(
                    f"VERIFY_ERR_ZSTD_CORRUPT: segment {seg_file.name} sha256 mismatch "
                    f"(expected={expected_sha[:16]}, actual={actual_sha[:16]})"
                )
                continue
            try:
                seg_objs = read_sealed_segment(seg_file)
            except ZstdCorruptError as exc:
                errors.append(str(exc))
                continue
            for obj in seg_objs:
                pred = obj.get("predicate") or {}
                s_num = int(pred.get("seq", obj.get("seq", -1)))
                if s_num >= int(from_seq):
                    segment_records_by_seq[s_num] = obj

    if errors:
        return _verify_result(
            verified=False,
            receipt_count=len(db_rows) or len(segment_records_by_seq),
            verified_count=0,
            first_seq=0,
            last_seq=0,
            errors=errors,
            segment_count=segment_count,
        )

    # Build unified receipt stream ordered ascending by seq
    statements_by_seq: dict[int, dict[str, Any]] = {}
    db_row_by_seq: dict[int, dict[str, Any]] = {}
    for r in db_rows:
        seq_i = int(r["seq"])
        db_row_by_seq[seq_i] = r
        try:
            stmt = json.loads(str(r["payload"]))
        except Exception as exc:
            errors.append(f"VERIFY_ERR_PAYLOAD_JSON: seq={seq_i} invalid JSON: {exc}")
            continue
        statements_by_seq[seq_i] = stmt

    for seq_i, seg_stmt in segment_records_by_seq.items():
        if seq_i in statements_by_seq:
            if cc.canonical_jcs_sha256(seg_stmt) != cc.canonical_jcs_sha256(statements_by_seq[seq_i]):
                errors.append(f"VERIFY_ERR_SEGMENT_MISMATCH: seq={seq_i} segment differs from receipts.db")
        else:
            statements_by_seq[seq_i] = seg_stmt

    if not statements_by_seq:
        errors.append("VERIFY_ERR_EMPTY: no receipts found in ledger")
        return _verify_result(
            verified=False,
            receipt_count=0,
            verified_count=0,
            first_seq=0,
            last_seq=0,
            errors=errors,
            segment_count=segment_count,
        )

    ordered_seqs = sorted(statements_by_seq.keys())
    first_seq = ordered_seqs[0]
    last_seq = ordered_seqs[-1]

    # Step 3..5: Verify continuity, hash chain, signatures, key epochs, and Merkle inclusion proofs
    expected_seq = first_seq
    expected_prev_sha = "0" * 64 if first_seq <= 1 else ""
    verified_count = 0
    batch_roots_seen: dict[str, str] = {}
    epoch_by_kid = {
        str(ep["kid"]): ep for ep in (manifest.get("epochs") or []) if isinstance(ep, Mapping) and ep.get("kid")
    }

    for seq_i in ordered_seqs:
        if seq_i != expected_seq:
            errors.append(f"VERIFY_ERR_SEQ_GAP: expected seq={expected_seq}, got seq={seq_i}")
            expected_seq = seq_i
        stmt = statements_by_seq[seq_i]

        # Validate contract shape
        try:
            validated = ExecutionReceipt.model_validate(stmt)
        except Exception as exc:
            errors.append(f"VERIFY_ERR_SCHEMA: seq={seq_i} invalid ExecutionReceipt: {exc}")
            expected_seq += 1
            continue

        pred = validated.predicate
        if pred is None:
            errors.append(f"VERIFY_ERR_SCHEMA: seq={seq_i} missing in-toto predicate")
            expected_seq += 1
            continue

        # Cross-check SQLite row columns against signed statement
        if seq_i in db_row_by_seq:
            row = db_row_by_seq[seq_i]
            if (
                str(row["receipt_id"]) != pred.receipt_id
                or str(row["cartridge_id"]) != (pred.cartridge_id or "")
                or str(row["capability"]) != (pred.capability or "")
                or str(row["decision"]) != (pred.decision or "")
                or str(row["prev_receipt_sha256"]) != pred.prev_receipt_sha256
            ):
                errors.append(f"VERIFY_ERR_TAMPER: SQLite column mismatch against signed payload at seq={seq_i}")

        # Verify hash chain
        if expected_prev_sha and pred.prev_receipt_sha256 != expected_prev_sha:
            errors.append(
                f"VERIFY_ERR_CHAIN_MISMATCH: seq={seq_i} prev_receipt_sha256={pred.prev_receipt_sha256[:16]} "
                f"!= expected={expected_prev_sha[:16]}"
            )
        expected_prev_sha = compute_receipt_core_sha256(stmt)
        expected_seq += 1

        # Verify host_attestation & key epoch / revocation
        sigs = validated.signatures
        if sigs is None:
            errors.append(f"VERIFY_ERR_SIGNATURE: seq={seq_i} missing signatures")
            continue
        host_sig = sigs.host_attestation
        kid = host_sig.kid

        if kid in crl_revocations and seq_i > int(crl_revocations[kid]):
            errors.append(
                f"VERIFY_ERR_KEY_REVOKED: kid={kid!r} revoked in CRL at seq>{crl_revocations[kid]} (seq={seq_i})"
            )
            continue

        ep_res = cc.resolve_epoch_key_for_seq(manifest, kid, seq_i)
        if not ep_res.get("valid"):
            errors.append(str(ep_res.get("error") or f"VERIFY_ERR_UNKNOWN_KEY: kid={kid!r} at seq={seq_i}"))
            continue

        sig_res = cc.verify_host_attestation(stmt, ep_res["public_jwk"], expected_kid=kid)
        if not sig_res.get("valid"):
            errors.append(f"VERIFY_ERR_SIGNATURE: seq={seq_i} {sig_res.get('error')}")
            continue

        if sigs.worker_claim is not None:
            wc = sigs.worker_claim
            wc_kid = wc.kid
            if wc_kid in epoch_by_kid:
                wc_res = cc.verify_worker_claim(wc.model_dump(), epoch_by_kid[wc_kid]["public_jwk"], expected_kid=wc_kid)
                if not wc_res.get("valid"):
                    errors.append(f"VERIFY_ERR_WORKER_SIGNATURE: seq={seq_i} {wc_res.get('error')}")
                    continue

        # Verify RFC 6962 Merkle inclusion proof
        mb = pred.merkle_batch
        if mb is None:
            errors.append(f"VERIFY_ERR_MERKLE_PROOF: seq={seq_i} missing merkle_batch")
            continue
        if not verify_inclusion_proof(stmt, mb.merkle_inclusion_proof, expected_root=mb.batch_merkle_root):
            errors.append(f"VERIFY_ERR_MERKLE_PROOF: seq={seq_i} inclusion proof failed for batch {mb.batch_id}")
            continue
        batch_roots_seen[mb.batch_id] = mb.batch_merkle_root
        verified_count += 1

    # Verify batch_anchors completeness and signatures in DB
    anchored_batch_ids: set[str] = set()
    db_anchor_roots: dict[str, str] = {}
    for anchor in db_anchors:
        a_id = str(anchor["anchor_id"])
        anchored_batch_ids.add(a_id)
        db_anchor_roots[a_id] = str(anchor["merkle_root"])
        a_jws = str(anchor.get("signature") or "").strip()
        a_payload_raw = str(anchor.get("payload") or "").strip()
        if a_id in batch_roots_seen and batch_roots_seen[a_id] != str(anchor["merkle_root"]):
            errors.append(f"VERIFY_ERR_ANCHOR: batch_anchors {a_id} merkle_root mismatch")
            continue
        if not a_jws or not a_payload_raw:
            errors.append(f"VERIFY_ERR_ANCHOR_SIG: batch_anchors {a_id} missing signature or payload")
            continue
        try:
            a_obj = json.loads(a_payload_raw)
            a_kid = str(a_obj.get("kid") or "").strip()
            if not a_kid:
                errors.append(f"VERIFY_ERR_ANCHOR_SIG: batch_anchors {a_id} missing kid")
                continue
            a_last_seq = int(anchor["last_seq"])
            if a_kid in crl_revocations and a_last_seq > int(crl_revocations[a_kid]):
                errors.append(
                    f"VERIFY_ERR_KEY_REVOKED: batch_anchors {a_id} kid={a_kid!r} revoked in CRL at seq>{crl_revocations[a_kid]}"
                )
                continue
            ep_res = cc.resolve_epoch_key_for_seq(manifest, a_kid, a_last_seq)
            if not ep_res.get("valid"):
                errors.append(str(ep_res.get("error") or f"VERIFY_ERR_ANCHOR: bad kid {a_kid}"))
                continue
            jws_res = cc.verify_jws_eddsa(a_jws, ep_res["public_jwk"], expected_kid=a_kid)
            if not jws_res.get("valid"):
                errors.append(f"VERIFY_ERR_ANCHOR_SIG: batch {a_id} signature invalid: {jws_res.get('error')}")
            elif isinstance(jws_res.get("payload"), Mapping):
                signed_p = jws_res["payload"]
                if (
                    str(signed_p.get("batch_id") or "") != a_id
                    or str(signed_p.get("merkle_root") or "") != str(anchor["merkle_root"])
                ):
                    errors.append(f"VERIFY_ERR_ANCHOR_SIG: batch {a_id} signed payload mismatch")
        except Exception as exc:
            errors.append(f"VERIFY_ERR_ANCHOR: malformed batch_anchor {a_id}: {exc}")

    if db_path.is_file():
        for b_id in sorted(batch_roots_seen):
            if b_id not in anchored_batch_ids:
                errors.append(
                    f"VERIFY_ERR_ANCHOR_MISSING: batch {b_id} observed in receipts is missing from batch_anchors"
                )

    # Step 6: External --anchors verification
    eff_anchors_path: Path | None = None
    if anchors_path is not None:
        eff_anchors_path = Path(anchors_path).resolve()
    elif is_dir and (receipts_dir.parent / "control" / "anchors.jsonl").is_file():
        eff_anchors_path = receipts_dir.parent / "control" / "anchors.jsonl"

    ext_anchors: list[dict[str, Any]] = []
    if eff_anchors_path is not None:
        if not eff_anchors_path.is_file():
            errors.append(f"VERIFY_ERR_ANCHOR: missing anchors file {eff_anchors_path}")
        else:
            ext_anchors = read_external_anchors(eff_anchors_path)
            for ext in ext_anchors:
                a_id = str(ext.get("batch_id") or "").strip()
                a_kid = str(ext.get("kid") or "").strip()
                a_jws = str(ext.get("jws") or "").strip()
                a_root = str(ext.get("merkle_root") or "").strip()
                a_last_seq = int(ext.get("last_seq", 0))
                if not a_id:
                    errors.append("VERIFY_ERR_ANCHOR: external anchor missing batch_id")
                    continue
                if a_id in batch_roots_seen:
                    if batch_roots_seen[a_id] != a_root:
                        errors.append(f"VERIFY_ERR_ANCHOR: external anchor {a_id} root mismatch")
                        continue
                elif from_seq > 1 and a_last_seq < first_seq and a_id in db_anchor_roots:
                    if db_anchor_roots[a_id] != a_root:
                        errors.append(f"VERIFY_ERR_ANCHOR: external anchor {a_id} root mismatch")
                        continue
                else:
                    errors.append(f"VERIFY_ERR_ANCHOR: external anchor references unknown batch_id {a_id!r}")
                    continue
                if not a_jws or not a_kid:
                    errors.append(f"VERIFY_ERR_ANCHOR: external anchor {a_id} missing jws or kid")
                    continue
                if a_kid in crl_revocations and a_last_seq > int(crl_revocations[a_kid]):
                    errors.append(
                        f"VERIFY_ERR_ANCHOR: external anchor {a_id} kid={a_kid!r} revoked in CRL at seq>{crl_revocations[a_kid]}"
                    )
                    continue
                ep_res = cc.resolve_epoch_key_for_seq(manifest, a_kid, a_last_seq)
                if not ep_res.get("valid"):
                    errors.append(
                        f"VERIFY_ERR_ANCHOR: external anchor {a_id} invalid kid={a_kid!r}: {ep_res.get('error')}"
                    )
                    continue
                jws_res = cc.verify_jws_eddsa(a_jws, ep_res["public_jwk"], expected_kid=a_kid)
                if not jws_res.get("valid"):
                    errors.append(f"VERIFY_ERR_ANCHOR: external anchor {a_id} bad signature: {jws_res.get('error')}")
                    continue
                if isinstance(jws_res.get("payload"), Mapping):
                    signed_p = jws_res["payload"]
                    if (
                        str(signed_p.get("batch_id") or "") != a_id
                        or str(signed_p.get("merkle_root") or "") != a_root
                    ):
                        errors.append(f"VERIFY_ERR_ANCHOR: external anchor {a_id} signed payload mismatch")

    return _verify_result(
        verified=not errors,
        receipt_count=len(ordered_seqs),
        verified_count=verified_count,
        first_seq=first_seq,
        last_seq=last_seq,
        errors=errors,
        segment_count=segment_count,
        anchor_count=len(ext_anchors) or len(db_anchors),
    )


__all__ = ["verify_ledger"]
