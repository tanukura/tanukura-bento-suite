"""Crash-durable, TOCTOU-proof `PEP-5` human approval gate (`pending_approvals` in `control/hub.db`)."""

from __future__ import annotations

import contextlib
import gc
import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from tanukura_bento.manifest import get_bento_home, utc_now_iso
from tanukura_bento.policy.cel_engine import (
    canonical_sha256,
    generate_ed25519_keypair,
    sign_jws_eddsa,
    verify_jws_eddsa,
)
from tanukura_bento.storage.atomic import atomic_write_text
from tanukura_bento.storage.sqlite_kit import init_hub_db, open_strict_sqlite

DEFAULT_APPROVAL_TTL_SECONDS = 3600


def _resolve_home(bento_home: str | Path | None) -> Path:
    return Path(bento_home).resolve() if bento_home is not None else get_bento_home()


def _ensure_hub_db(home: Path) -> Path:
    hub_db = init_hub_db(home)
    gc.collect()
    return hub_db


def ensure_policy_keypair(bento_home: str | Path | None) -> dict[str, Any]:
    """Load or atomically provision the local Ed25519 policy/approval signing keypair."""
    home = _resolve_home(bento_home)
    policy_dir = home / "policy"
    policy_dir.mkdir(parents=True, exist_ok=True)
    priv_path = policy_dir / "signing_key.jwk.json"
    pub_path = policy_dir / "public_key.jwk.json"
    if priv_path.is_file() and pub_path.is_file():
        priv_jwk = json.loads(priv_path.read_text(encoding="utf-8"))
        pub_jwk = json.loads(pub_path.read_text(encoding="utf-8"))
        return {"kid": pub_jwk.get("kid"), "private_jwk": priv_jwk, "public_jwk": pub_jwk}

    kp = generate_ed25519_keypair()
    atomic_write_text(priv_path, json.dumps(kp["private_jwk"], indent=2) + "\n", permissions=0o600)
    atomic_write_text(pub_path, json.dumps(kp["public_jwk"], indent=2) + "\n", permissions=0o644)
    return kp


def create_pending_approval(
    bento_home: str | Path | None,
    *,
    cartridge_id: str,
    capability: str,
    params: Any = None,
    reason: str = "",
    ttl_seconds: int = DEFAULT_APPROVAL_TTL_SECONDS,
) -> str:
    """Persist frozen request envelope + RFC 8785 `approved_params_sha256` into `pending_approvals`."""
    home = _resolve_home(bento_home)
    hub_db = _ensure_hub_db(home)
    approval_id = f"apr_{uuid.uuid4().hex[:16]}"
    params_obj = params if params is not None else {}
    params_sha = canonical_sha256(params_obj)
    now_dt = datetime.now(UTC)
    expires_dt = now_dt + timedelta(seconds=max(1, int(ttl_seconds)))
    payload = {
        "cartridge_id": cartridge_id,
        "capability": capability,
        "reason": reason,
        "approved_params_sha256": params_sha,
        "ttl_seconds": int(ttl_seconds),
    }

    with contextlib.closing(open_strict_sqlite(hub_db, synchronous="FULL")) as conn:
        with conn:
            conn.execute(
                """
                INSERT INTO pending_approvals (
                    id, cartridge_id, capability, approved_params_sha256,
                    status, expires_at, payload, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    approval_id,
                    str(cartridge_id),
                    str(capability),
                    params_sha,
                    "pending",
                    expires_dt.isoformat(),
                    json.dumps(payload, sort_keys=True, ensure_ascii=False),
                    now_dt.isoformat(),
                ),
            )
    return approval_id


def approve_pending_approval(
    bento_home: str | Path | None,
    approval_id: str,
    *,
    approver: str = "local-operator",
) -> dict[str, Any]:
    """Sign and mark a non-expired `pending_approvals` row as `approved`."""
    home = _resolve_home(bento_home)
    aid = str(approval_id or "").strip()
    if not aid:
        raise ValueError("approval_id must be non-empty")

    hub_db = _ensure_hub_db(home)
    with contextlib.closing(open_strict_sqlite(hub_db, synchronous="FULL")) as conn:
        with conn:
            row = conn.execute(
                "SELECT id, cartridge_id, capability, approved_params_sha256, status, expires_at, payload, created_at "
                "FROM pending_approvals WHERE id = ?",
                (aid,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Unknown approval_id: {aid}")

            status = str(row["status"]).strip().lower()
            if status not in ("pending", "approved"):
                raise ValueError(f"Approval {aid} cannot be approved from status={status!r}")

            expires_raw = str(row["expires_at"] or "").strip()
            if expires_raw:
                exp_dt = datetime.fromisoformat(expires_raw)
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=UTC)
                if datetime.now(UTC) > exp_dt:
                    conn.execute("UPDATE pending_approvals SET status = 'expired' WHERE id = ?", (aid,))
                    conn.commit()
                    raise ValueError(f"Approval {aid} has expired")

            kp = ensure_policy_keypair(home)
            approved_at = utc_now_iso()
            claims = {
                "approval_id": aid,
                "cartridge_id": str(row["cartridge_id"]),
                "capability": str(row["capability"]),
                "approved_params_sha256": str(row["approved_params_sha256"]),
                "approver": approver,
                "approved_at": approved_at,
            }
            approval_jws = sign_jws_eddsa(claims, kp["private_jwk"])
            jws_thumbprint = hashlib.sha256(approval_jws.encode("utf-8")).hexdigest()

            try:
                payload_dict = json.loads(str(row["payload"] or "{}"))
                if not isinstance(payload_dict, dict):
                    payload_dict = {}
            except ValueError:
                payload_dict = {}
            payload_dict.update(
                {
                    "approved_at": approved_at,
                    "approver": approver,
                    "approval_jws": approval_jws,
                    "jws_thumbprint": jws_thumbprint,
                    "kid": kp.get("kid"),
                }
            )

            conn.execute(
                "UPDATE pending_approvals SET status = 'approved', payload = ? WHERE id = ?",
                (json.dumps(payload_dict, sort_keys=True, ensure_ascii=False), aid),
            )

    return {
        "ok": True,
        "approval_id": aid,
        "status": "approved",
        "cartridge_id": str(row["cartridge_id"]),
        "capability": str(row["capability"]),
        "approved_params_sha256": str(row["approved_params_sha256"]),
        "jws_thumbprint": jws_thumbprint,
        "approved_at": approved_at,
    }


def verify_pending_approval(
    bento_home: str | Path | None,
    approval_id: str,
    *,
    params: Any = None,
    cartridge_id: str | None = None,
    capability: str | None = None,
    consume: bool = False,
) -> bool:
    """Verify approval status, TTL, Ed25519 JWS, cartridge/capability binding, and TOCTOU parameter SHA-256."""
    home = _resolve_home(bento_home)
    aid = str(approval_id or "").strip()
    if not aid:
        return False

    hub_db = home / "control" / "hub.db"
    if not hub_db.is_file():
        return False

    with contextlib.closing(open_strict_sqlite(hub_db, synchronous="FULL")) as conn:
        row = conn.execute(
            "SELECT cartridge_id, capability, approved_params_sha256, status, expires_at, payload "
            "FROM pending_approvals WHERE id = ?",
            (aid,),
        ).fetchone()
    if row is None:
        return False

    if str(row["status"]).strip().lower() != "approved":
        return False

    row_cartridge = str(row["cartridge_id"] or "").strip()
    row_capability = str(row["capability"] or "").strip()
    if cartridge_id is not None and str(cartridge_id).strip() != row_cartridge:
        return False
    if capability is not None and str(capability).strip() != row_capability:
        return False

    expires_raw = str(row["expires_at"] or "").strip()
    if not expires_raw:
        return False
    try:
        exp_dt = datetime.fromisoformat(expires_raw)
        if exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=UTC)
        if datetime.now(UTC) > exp_dt:
            return False
    except ValueError:
        return False

    actual_sha = canonical_sha256(params if params is not None else {})
    expected_sha = str(row["approved_params_sha256"] or "").strip().lower()
    if not expected_sha or not hmac.compare_digest(actual_sha.lower(), expected_sha):
        return False

    try:
        payload_dict = json.loads(str(row["payload"] or "{}"))
    except ValueError:
        return False
    if not isinstance(payload_dict, dict):
        return False

    approval_jws = payload_dict.get("approval_jws")
    pub_path = home / "policy" / "public_key.jwk.json"
    if not approval_jws or not pub_path.is_file():
        return False

    try:
        pub_jwk = json.loads(pub_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False

    ver = verify_jws_eddsa(str(approval_jws), pub_jwk)
    if not ver.get("valid"):
        return False
    signed_payload = ver.get("payload")
    if not isinstance(signed_payload, dict):
        return False
    if str(signed_payload.get("approval_id", "")) != aid:
        return False
    if not hmac.compare_digest(str(signed_payload.get("approved_params_sha256", "")).lower(), expected_sha):
        return False
    if str(signed_payload.get("cartridge_id", "")).strip() != row_cartridge:
        return False
    if str(signed_payload.get("capability", "")).strip() != row_capability:
        return False

    if consume:
        with contextlib.closing(open_strict_sqlite(hub_db, synchronous="FULL")) as conn:
            with conn:
                cur = conn.execute(
                    "UPDATE pending_approvals SET status = 'consumed' WHERE id = ? AND status = 'approved'",
                    (aid,),
                )
                if cur.rowcount != 1:
                    return False

    return True


__all__ = [
    "DEFAULT_APPROVAL_TTL_SECONDS",
    "approve_pending_approval",
    "create_pending_approval",
    "ensure_policy_keypair",
    "verify_pending_approval",
]


def __getattr__(name: str) -> Any:
    if name in ("CelPolicyPort", "CELPolicyPort", "PolicyPort", "PolicyEngine"):
        from tanukura_bento.policy import port as _port

        return getattr(_port, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
