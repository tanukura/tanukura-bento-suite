"""Key epoch manifest (`trust_root.jws`), CRL (`crl.jws`), and Ed25519 key lifecycle (`WC-04`)."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from tanukura_bento.manifest import get_bento_home
from tanukura_bento.policy.cel_engine import (
    _load_cipher_crest_engine,
    generate_ed25519_keypair,
    sign_jws_eddsa,
    verify_jws_eddsa,
)
from tanukura_bento.storage.atomic import atomic_write_text

TRUST_ROOT_SCHEMA_VERSION = "tanukura.trust_root.v1"
CRL_SCHEMA_VERSION = "tanukura.crl.v1"


def _resolve_receipts_dir(home_or_receipts: str | Path | None = None) -> Path:
    if home_or_receipts is None:
        return get_bento_home() / "receipts"
    p = Path(home_or_receipts).resolve()
    if p.name == "receipts" or (p / "trust_root.jws").is_file() or (p / "receipts.db").is_file():
        return p
    return p / "receipts"


def _cc_engine() -> Any:
    cc = _load_cipher_crest_engine()
    if cc is None:
        raise RuntimeError("cipher_crest.engine is required for Ed25519 receipt/trust-root operations")
    return cc


def _keys_dir(receipts_dir: Path) -> Path:
    d = receipts_dir / ".keys"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read_json(path: Path) -> dict[str, Any]:
    return dict(json.loads(path.read_text(encoding="utf-8")))


def _write_json_atomic(path: Path, obj: Mapping[str, Any], *, permissions: int = 0o600) -> Path:
    return atomic_write_text(
        path,
        json.dumps(obj, sort_keys=True, indent=2, ensure_ascii=False) + "\n",
        permissions=permissions,
    )


def load_root_keypair(receipts_dir: Path) -> dict[str, Any]:
    kdir = _keys_dir(receipts_dir)
    root_file = kdir / "root.jwk.json"
    if root_file.is_file():
        return _read_json(root_file)
    kp = generate_ed25519_keypair()
    _write_json_atomic(root_file, kp, permissions=0o600)
    return kp


def load_active_host_keypair(receipts_dir: Path) -> dict[str, Any]:
    ensure_trust_root(receipts_dir)
    kdir = _keys_dir(receipts_dir)
    active_kid_file = kdir / "active_host_kid.txt"
    kid = active_kid_file.read_text(encoding="utf-8").strip()
    key_file = kdir / f"host_{kid}.jwk.json"
    if key_file.is_file():
        return _read_json(key_file)
    # Fallback: pick newest host_*.jwk.json
    candidates = sorted(kdir.glob("host_*.jwk.json"))
    if candidates:
        kp = _read_json(candidates[-1])
        atomic_write_text(active_kid_file, f"{kp['kid']}\n", permissions=0o600)
        return kp
    raise FileNotFoundError(f"Missing active host keypair for kid={kid!r} in {kdir}")


def ensure_trust_root(
    receipts_dir: Path,
    *,
    ledger_instance_uuid: str = "",
) -> dict[str, Any]:
    """Ensure ``trust_root.jws``, ``crl.jws``, root key, and initial host key exist."""
    receipts_dir.mkdir(parents=True, exist_ok=True)
    kdir = _keys_dir(receipts_dir)
    trust_root_path = receipts_dir / "trust_root.jws"
    crl_path = receipts_dir / "crl.jws"
    active_kid_file = kdir / "active_host_kid.txt"

    root_kp = load_root_keypair(receipts_dir)
    cc = _cc_engine()

    if not trust_root_path.is_file():
        host_kp = generate_ed25519_keypair()
        _write_json_atomic(kdir / f"host_{host_kp['kid']}.jwk.json", host_kp, permissions=0o600)
        atomic_write_text(active_kid_file, f"{host_kp['kid']}\n", permissions=0o600)
        jws = cc.create_trust_root_manifest(
            root_kp["private_jwk"],
            host_kp["public_jwk"],
            valid_from_seq=0,
            ledger_instance_uuid=ledger_instance_uuid,
        )
        atomic_write_text(trust_root_path, jws + "\n", permissions=0o644)
    elif not active_kid_file.is_file():
        ver = cc.verify_trust_root_manifest(trust_root_path.read_text(encoding="utf-8").strip())
        epochs = (ver.get("manifest") or {}).get("epochs") or []
        active_ep = next((ep for ep in reversed(epochs) if ep.get("status") == "ACTIVE"), None)
        if active_ep and (kdir / f"host_{active_ep['kid']}.jwk.json").is_file():
            atomic_write_text(active_kid_file, f"{active_ep['kid']}\n", permissions=0o600)

    if not crl_path.is_file():
        crl_jws = cc.create_crl_jws(root_kp["private_jwk"], [])
        atomic_write_text(crl_path, crl_jws + "\n", permissions=0o644)

    ver = cc.verify_trust_root_manifest(trust_root_path.read_text(encoding="utf-8").strip())
    return {
        "trust_root_path": trust_root_path,
        "crl_path": crl_path,
        "root_kid": root_kp["kid"],
        "active_kid": active_kid_file.read_text(encoding="utf-8").strip() if active_kid_file.is_file() else "",
        "manifest": ver.get("manifest"),
    }


def _current_max_seq(receipts_dir: Path) -> int:
    db_path = receipts_dir / "receipts.db"
    if not db_path.is_file():
        return 0
    try:
        with contextlib.closing(sqlite3.connect(str(db_path), timeout=5.0)) as conn:
            row = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM receipts").fetchone()
            return int(row[0]) if row else 0
    except sqlite3.Error:
        return 0


def rotate_host_key(
    home_or_receipts: str | Path | None = None,
    *,
    effective_seq: int | None = None,
    emit_receipt: bool = True,
) -> dict[str, Any]:
    """Generate a new Ed25519 host keypair, update ``trust_root.jws``, and emit ``key.rotated.v1``."""
    receipts_dir = _resolve_receipts_dir(home_or_receipts)
    ensure_trust_root(receipts_dir)
    cc = _cc_engine()

    root_kp = load_root_keypair(receipts_dir)
    old_kp = load_active_host_keypair(receipts_dir)
    new_kp = generate_ed25519_keypair()

    trust_root_path = receipts_dir / "trust_root.jws"
    cur_jws = trust_root_path.read_text(encoding="utf-8").strip()
    max_seq = _current_max_seq(receipts_dir)
    eff_seq = int(effective_seq) if effective_seq is not None else (max_seq + 1)

    rot = cc.rotate_key_epoch(
        cur_jws,
        root_private_jwk=root_kp["private_jwk"],
        old_private_jwk=old_kp["private_jwk"],
        new_public_jwk=new_kp["public_jwk"],
        new_private_jwk=new_kp["private_jwk"],
        effective_seq=eff_seq,
        root_public_jwk=root_kp["public_jwk"],
    )

    kdir = _keys_dir(receipts_dir)
    _write_json_atomic(kdir / f"host_{new_kp['kid']}.jwk.json", new_kp, permissions=0o600)
    atomic_write_text(kdir / "active_host_kid.txt", f"{new_kp['kid']}\n", permissions=0o600)
    atomic_write_text(trust_root_path, rot["trust_root_jws"] + "\n", permissions=0o644)

    receipt_id: str | None = None
    if emit_receipt:
        from tanukura_bento.receipts.ledger import ReceiptLedger

        ledger = ReceiptLedger(receipts_dir)
        try:
            worker_claim = cc.sign_worker_claim(
                {
                    "event_type": "key.rotated.v1",
                    "old_kid": rot["old_kid"],
                    "new_kid": rot["new_kid"],
                    "effective_seq": eff_seq,
                },
                old_kp["private_jwk"],
                kid=rot["old_kid"],
            )
            rcpt = ledger.append_event_receipt(
                topic="key.rotated.v1",
                payload=rot["rotation_receipt"],
                worker_claim=worker_claim,
            )
            ledger.flush()
            receipt_id = rcpt.receipt_id
        finally:
            ledger.close()

    return {
        "ok": True,
        "event_type": "key.rotated.v1",
        "old_kid": rot["old_kid"],
        "new_kid": rot["new_kid"],
        "effective_seq": eff_seq,
        "receipt_id": receipt_id,
        "trust_root_path": str(trust_root_path),
    }


def _load_crl_entries(crl_path: Path, root_public_jwk: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    if not crl_path.is_file():
        return []
    raw = crl_path.read_text(encoding="utf-8").strip()
    if not raw:
        return []
    cc = _cc_engine()
    ver = cc.verify_crl_jws(raw, root_public_jwk=root_public_jwk)
    payload = ver.get("payload") if isinstance(ver, Mapping) else None
    if not isinstance(payload, Mapping):
        return []
    entries: list[dict[str, Any]] = []
    if isinstance(payload.get("revocations"), list):
        for item in payload["revocations"]:
            if isinstance(item, Mapping) and item.get("kid"):
                entries.append(dict(item))
    if isinstance(payload.get("revoked_kids"), list):
        known = {str(e.get("kid")) for e in entries}
        for rk in payload["revoked_kids"]:
            if rk and str(rk) not in known:
                entries.append({"kid": str(rk), "compromised_at_seq": 0})
    return entries


def revoke_key(
    home_or_receipts: str | Path | None = None,
    *,
    kid: str,
    compromised_at_seq: int,
    reason: str = "compromised",
) -> dict[str, Any]:
    """Revoke *kid* effective ``seq > compromised_at_seq`` in ``trust_root.jws`` and ``crl.jws``."""
    receipts_dir = _resolve_receipts_dir(home_or_receipts)
    ensure_trust_root(receipts_dir)
    cc = _cc_engine()

    root_kp = load_root_keypair(receipts_dir)
    trust_root_path = receipts_dir / "trust_root.jws"
    crl_path = receipts_dir / "crl.jws"

    cur_jws = trust_root_path.read_text(encoding="utf-8").strip()
    rev = cc.revoke_key_epoch(
        cur_jws,
        root_private_jwk=root_kp["private_jwk"],
        kid=kid,
        compromised_at_seq=int(compromised_at_seq),
        reason=reason,
        root_public_jwk=root_kp["public_jwk"],
    )
    atomic_write_text(trust_root_path, rev["trust_root_jws"] + "\n", permissions=0o644)

    entries = _load_crl_entries(crl_path, root_kp["public_jwk"])
    entries = [e for e in entries if e.get("kid") != kid]
    entries.append(
        {
            "kid": kid,
            "compromised_at_seq": int(compromised_at_seq),
            "reason": reason,
        }
    )
    new_crl_jws = cc.create_crl_jws(root_kp["private_jwk"], entries)
    atomic_write_text(crl_path, new_crl_jws + "\n", permissions=0o644)

    return {
        "ok": True,
        "kid": kid,
        "compromised_at_seq": int(compromised_at_seq),
        "matched_epoch": rev["matched_epoch"],
        "trust_root_path": str(trust_root_path),
        "crl_path": str(crl_path),
    }


def reinitialize_on_key_loss(
    home_or_receipts: str | Path | None = None,
    *,
    anchored_seq: int | None = None,
    last_anchored_root: str = "",
) -> dict[str, Any]:
    """Recover from host key loss by minting a new key epoch and emitting ``ledger.epoch_reinitialized.v1``."""
    receipts_dir = _resolve_receipts_dir(home_or_receipts)
    ensure_trust_root(receipts_dir)
    cc = _cc_engine()

    root_kp = load_root_keypair(receipts_dir)
    new_kp = generate_ed25519_keypair()
    local_seq = _current_max_seq(receipts_dir)
    eff_anchored_seq = int(anchored_seq) if anchored_seq is not None else local_seq

    trust_root_path = receipts_dir / "trust_root.jws"
    cur_jws = trust_root_path.read_text(encoding="utf-8").strip()
    reinit = cc.reinitialize_key_epoch(
        cur_jws,
        root_private_jwk=root_kp["private_jwk"],
        new_public_jwk=new_kp["public_jwk"],
        local_seq=local_seq,
        anchored_seq=eff_anchored_seq,
        last_anchored_root=last_anchored_root,
        root_public_jwk=root_kp["public_jwk"],
    )

    kdir = _keys_dir(receipts_dir)
    _write_json_atomic(kdir / f"host_{new_kp['kid']}.jwk.json", new_kp, permissions=0o600)
    atomic_write_text(kdir / "active_host_kid.txt", f"{new_kp['kid']}\n", permissions=0o600)
    atomic_write_text(trust_root_path, reinit["trust_root_jws"] + "\n", permissions=0o644)

    from tanukura_bento.receipts.ledger import ReceiptLedger

    ledger = ReceiptLedger(receipts_dir)
    try:
        rcpt = ledger.append_event_receipt(
            topic="ledger.epoch_reinitialized.v1",
            payload=reinit["reinit_event"],
        )
        ledger.flush()
        receipt_id = rcpt.receipt_id
    finally:
        ledger.close()

    return {
        "ok": True,
        "event_type": "ledger.epoch_reinitialized.v1",
        "new_kid": reinit["new_kid"],
        "effective_seq": reinit["reinit_event"]["effective_seq"],
        "receipt_id": receipt_id,
        "reinit_event": reinit["reinit_event"],
        "trust_root_path": str(trust_root_path),
    }


def verify_trust_root_file(
    trust_root_path: Path,
    root_public_jwk: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Load and cryptographically verify a ``trust_root.jws`` file."""
    if not trust_root_path.is_file():
        return {"valid": False, "error": f"VERIFY_ERR_TRUST_ROOT: missing {trust_root_path}", "manifest": None}
    raw = trust_root_path.read_text(encoding="utf-8").strip()
    cc = _cc_engine()
    return dict(cc.verify_trust_root_manifest(raw, root_public_jwk=root_public_jwk))


def verify_crl_file(
    crl_path: Path,
    root_public_jwk: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Load and strictly verify a signed ``crl.jws`` file against *root_public_jwk*."""
    if not crl_path.is_file():
        return {"valid": True, "present": False, "revocations": {}, "error": None}
    try:
        raw = crl_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        return {
            "valid": False,
            "present": True,
            "revocations": {},
            "error": f"VERIFY_ERR_CRL_INVALID: failed reading {crl_path.name}: {exc}",
        }
    if not raw:
        return {
            "valid": False,
            "present": True,
            "revocations": {},
            "error": f"VERIFY_ERR_CRL_INVALID: empty CRL {crl_path.name}",
        }
    if root_public_jwk is None:
        return {
            "valid": False,
            "present": True,
            "revocations": {},
            "error": "VERIFY_ERR_CRL_INVALID: missing root_public_jwk for CRL verification",
        }
    cc = _cc_engine()
    ver = cc.verify_crl_jws(raw, root_public_jwk=root_public_jwk)
    if not ver.get("valid") or not ver.get("signed") or not isinstance(ver.get("payload"), Mapping):
        err = ver.get("error") or "unsigned or malformed crl.jws"
        return {
            "valid": False,
            "present": True,
            "revocations": {},
            "error": f"VERIFY_ERR_CRL_INVALID: {err}",
        }
    payload = ver["payload"]
    out: dict[str, int] = {}
    for item in payload.get("revocations") or []:
        if isinstance(item, Mapping) and item.get("kid"):
            out[str(item["kid"])] = int(item.get("compromised_at_seq", 0))
    for rk in payload.get("revoked_kids") or []:
        if rk and str(rk) not in out:
            out[str(rk)] = 0
    return {"valid": True, "present": True, "revocations": out, "error": None}


def load_crl_revocations(
    crl_path: Path,
    root_public_jwk: Mapping[str, Any] | None = None,
) -> dict[str, int]:
    """Return mapping of ``revoked_kid -> compromised_at_seq`` from ``crl.jws``."""
    res = verify_crl_file(crl_path, root_public_jwk=root_public_jwk)
    return dict(res.get("revocations") or {}) if res.get("valid") else {}


__all__ = [
    "CRL_SCHEMA_VERSION",
    "TRUST_ROOT_SCHEMA_VERSION",
    "ensure_trust_root",
    "load_active_host_keypair",
    "load_crl_revocations",
    "load_root_keypair",
    "reinitialize_on_key_loss",
    "revoke_key",
    "rotate_host_key",
    "sign_jws_eddsa",
    "verify_crl_file",
    "verify_jws_eddsa",
    "verify_trust_root_file",
]
