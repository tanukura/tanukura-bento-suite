"""RFC 6962 binary Merkle tree and inclusion-proof verifier for `ReceiptLedger` (`WC-04`)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

EMPTY_MERKLE_ROOT = hashlib.sha256(b"").hexdigest()


def _canonical_json_bytes(value: Any) -> bytes:
    """Serialize *value* deterministically (RFC 8785-compatible JSON) into UTF-8 bytes."""
    try:
        from tanukura_bento.policy.cel_engine import canonicalize_jcs

        return canonicalize_jcs(value).encode("utf-8")
    except Exception:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def hash_leaf(leaf_bytes: bytes) -> bytes:
    """RFC 6962 leaf hash: ``SHA-256(0x00 || leaf_bytes)``."""
    return hashlib.sha256(b"\x00" + leaf_bytes).digest()


def hash_node(left: bytes, right: bytes) -> bytes:
    """RFC 6962 interior node hash: ``SHA-256(0x01 || left || right)``."""
    return hashlib.sha256(b"\x01" + left + right).digest()


def _largest_power_of_two_less_than(n: int) -> int:
    if n <= 1:
        return 0
    return 1 << ((n - 1).bit_length() - 1)


def _mth(leaf_hashes: Sequence[bytes]) -> bytes:
    n = len(leaf_hashes)
    if n == 0:
        return hashlib.sha256(b"").digest()
    if n == 1:
        return leaf_hashes[0]
    k = _largest_power_of_two_less_than(n)
    return hash_node(_mth(leaf_hashes[:k]), _mth(leaf_hashes[k:]))


def _inclusion_path(index: int, leaf_hashes: Sequence[bytes]) -> list[str]:
    n = len(leaf_hashes)
    if n <= 1:
        return []
    k = _largest_power_of_two_less_than(n)
    if index < k:
        sub = _inclusion_path(index, leaf_hashes[:k])
        sib = _mth(leaf_hashes[k:]).hex()
        return [*sub, f"R:{sib}"]
    sub = _inclusion_path(index - k, leaf_hashes[k:])
    sib = _mth(leaf_hashes[:k]).hex()
    return [*sub, f"L:{sib}"]


@dataclass(frozen=True)
class MerkleInclusionProof:
    """RFC 6962 Merkle inclusion proof for a single batch leaf."""

    leaf_index: int
    tree_size: int
    leaf_hash: str
    root_hash: str
    hashes: tuple[str, ...]

    def to_list(self) -> list[str]:
        return list(self.hashes)


@dataclass(frozen=True)
class MerkleTree:
    """Computed RFC 6962 Merkle tree over a batch of leaf byte payloads."""

    root_hash: str
    leaf_hashes: tuple[str, ...]
    proofs: tuple[MerkleInclusionProof, ...]


def build_merkle_tree(leaves: Sequence[bytes]) -> MerkleTree:
    """Build an RFC 6962 binary Merkle tree and per-leaf inclusion proofs."""
    if not leaves:
        return MerkleTree(root_hash=EMPTY_MERKLE_ROOT, leaf_hashes=(), proofs=())

    hashed = [hash_leaf(bytes(item)) for item in leaves]
    root_hex = _mth(hashed).hex()
    n = len(hashed)
    proofs = tuple(
        MerkleInclusionProof(
            leaf_index=idx,
            tree_size=n,
            leaf_hash=hashed[idx].hex(),
            root_hash=root_hex,
            hashes=tuple(_inclusion_path(idx, hashed)),
        )
        for idx in range(n)
    )
    return MerkleTree(
        root_hash=root_hex,
        leaf_hashes=tuple(h.hex() for h in hashed),
        proofs=proofs,
    )


def compute_inclusion_proof(leaves: Sequence[bytes], index: int) -> MerkleInclusionProof:
    """Compute an RFC 6962 inclusion proof for leaf *index* within *leaves*."""
    if index < 0 or index >= len(leaves):
        raise IndexError(f"Merkle leaf index {index} out of bounds for {len(leaves)} leaves")
    tree = build_merkle_tree(leaves)
    return tree.proofs[index]


def extract_receipt_core_statement(receipt_obj: Any) -> dict[str, Any]:
    """Extract the canonical pre-Merkle, pre-host-signature receipt core for hashing/Merkle leaf."""
    if hasattr(receipt_obj, "model_dump"):
        raw = receipt_obj.model_dump(mode="json", by_alias=True)
    elif isinstance(receipt_obj, Mapping):
        raw = json.loads(json.dumps(receipt_obj))
    else:
        raise TypeError(f"Unsupported receipt object for core extraction: {type(receipt_obj).__name__}")

    pred = dict(raw.get("predicate") or {})
    pred.pop("merkle_batch", None)
    stmt: dict[str, Any] = {
        "_type": raw.get("_type", "https://in-toto.io/Statement/v1"),
        "subject": list(raw.get("subject") or []),
        "predicateType": raw.get(
            "predicateType",
            "https://tanukura.dev/attestation/execution-receipt/v1",
        ),
        "predicate": pred,
    }
    sigs = raw.get("signatures")
    if isinstance(sigs, Mapping) and sigs.get("worker_claim") is not None:
        stmt["worker_claim"] = sigs["worker_claim"]
    return stmt


def compute_receipt_core_sha256(receipt_obj: Any) -> str:
    """Return canonical SHA-256 hex digest of a receipt's pre-Merkle core."""
    core_bytes = _canonical_json_bytes(extract_receipt_core_statement(receipt_obj))
    return hashlib.sha256(core_bytes).hexdigest()


def compute_receipt_leaf_bytes(receipt_obj: Any) -> bytes:
    """Return canonical UTF-8 leaf bytes for RFC 6962 Merkle tree inclusion."""
    return _canonical_json_bytes(extract_receipt_core_statement(receipt_obj))


def verify_inclusion_proof(
    leaf_or_receipt: Any,
    proof: MerkleInclusionProof | Sequence[str],
    expected_root: str | None = None,
) -> bool:
    """Verify an RFC 6962 inclusion proof for *leaf_or_receipt* against *expected_root*."""
    if isinstance(proof, MerkleInclusionProof):
        steps: Sequence[str] = proof.hashes
        target_root = (expected_root or proof.root_hash or "").strip().lower()
    else:
        steps = list(proof)
        target_root = (expected_root or "").strip().lower()

    if isinstance(leaf_or_receipt, (bytes, bytearray)):
        cur = hash_leaf(bytes(leaf_or_receipt))
    elif isinstance(leaf_or_receipt, str):
        cur = hash_leaf(leaf_or_receipt.encode("utf-8"))
    else:
        if not target_root:
            if hasattr(leaf_or_receipt, "batch_merkle_root") and leaf_or_receipt.batch_merkle_root:
                target_root = str(leaf_or_receipt.batch_merkle_root).strip().lower()
            elif isinstance(leaf_or_receipt, Mapping):
                pred = leaf_or_receipt.get("predicate") or {}
                mb = pred.get("merkle_batch") or {}
                target_root = str(mb.get("batch_merkle_root") or leaf_or_receipt.get("batch_merkle_root") or "").lower()
        cur = hash_leaf(compute_receipt_leaf_bytes(leaf_or_receipt))

    if not target_root or len(target_root) != 64:
        return False

    for step in steps:
        if not isinstance(step, str) or ":" not in step:
            return False
        side, hex_digest = step.split(":", 1)
        if len(hex_digest) != 64:
            return False
        try:
            sib = bytes.fromhex(hex_digest)
        except ValueError:
            return False
        if side == "R":
            cur = hash_node(cur, sib)
        elif side == "L":
            cur = hash_node(sib, cur)
        else:
            return False

    return cur.hex() == target_root


__all__ = [
    "EMPTY_MERKLE_ROOT",
    "MerkleInclusionProof",
    "MerkleTree",
    "build_merkle_tree",
    "compute_inclusion_proof",
    "compute_receipt_core_sha256",
    "compute_receipt_leaf_bytes",
    "extract_receipt_core_statement",
    "hash_leaf",
    "hash_node",
    "verify_inclusion_proof",
]
