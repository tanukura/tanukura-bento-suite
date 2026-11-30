"""Cartridge supply-chain signing: `cartridge.sig` over manifest + executable Merkle root + SBOM (Playbook 03 §2)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from tanukura_bento.manifest import get_bento_home, utc_now_iso
from tanukura_bento.storage.atomic import atomic_write_text

SIG_NAME = "cartridge.sig"
PUB_NAME = "cartridge.pub.jwk.json"
MANIFEST_NAME = "cartridge.yaml"
SBOM_NAME = "sbom.cdx.json"
_SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".pytest_tmp", ".ruff_cache", "node_modules"}
_SKIP_FILES = {SIG_NAME, PUB_NAME, ".DS_Store"}


def _cc() -> Any:
    from tanukura_bento.policy.cel_engine import _load_cipher_crest_engine

    cc = _load_cipher_crest_engine()
    if cc is None:
        raise RuntimeError("cipher_crest.engine is required for cartridge signing")
    return cc


def _file_sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def executable_merkle_root(cartridge_dir: str | Path) -> str:
    """SHA-256 Merkle root over every shipped file (relative path + content digest), excluding signature material."""
    root = Path(cartridge_dir).resolve()
    leaves: list[bytes] = []
    for p in sorted(root.rglob("*"), key=lambda x: x.relative_to(root).as_posix()):
        if not p.is_file() or p.name in _SKIP_FILES:
            continue
        parts = p.relative_to(root).parts
        if any(part in _SKIP_DIRS for part in parts[:-1]) or p.suffix == ".pyc":
            continue
        rel = "/".join(parts)
        leaves.append(hashlib.sha256(b"\x00" + rel.encode() + b"\x00" + bytes.fromhex(_file_sha256(p))).digest())
    if not leaves:
        return hashlib.sha256(b"").hexdigest()
    level = leaves
    while len(level) > 1:
        nxt = [hashlib.sha256(b"\x01" + level[i] + level[i + 1]).digest() for i in range(0, len(level) - 1, 2)]
        if len(level) % 2:
            nxt.append(level[-1])
        level = nxt
    return level[0].hex()


def load_or_create_signing_key(bento_home: str | Path | None = None) -> dict[str, Any]:
    """Default signing key is the host policy key, so signatures verify against the PEP-1 host trust root."""
    from tanukura_bento.policy.approvals import ensure_policy_keypair

    return dict(ensure_policy_keypair(bento_home if bento_home is not None else get_bento_home()))


def _private_of(kp: dict[str, Any]) -> Any:
    for k in ("private_jwk", "private_key", "private"):
        if k in kp:
            return kp[k]
    raise KeyError("signing keypair has no private key material")


def sign_cartridge(
    cartridge_dir: str | Path,
    *,
    keypair: dict[str, Any] | None = None,
    bento_home: str | Path | None = None,
) -> dict[str, Any]:
    """Write `cartridge.sig` (JSON envelope with Ed25519 JWS) + `cartridge.pub.jwk.json`."""
    cdir = Path(cartridge_dir).resolve()
    manifest = cdir / MANIFEST_NAME
    if not manifest.is_file():
        raise FileNotFoundError(f"{MANIFEST_NAME} not found in {cdir}")
    kp = keypair or load_or_create_signing_key(bento_home)
    manifest_sha = hashlib.sha256(manifest.read_bytes()).hexdigest()
    merkle = executable_merkle_root(cdir)
    sbom = cdir / SBOM_NAME
    payload: dict[str, Any] = {
        "manifest_sha256": manifest_sha,
        "executable_merkle_root": merkle,
        "signed_at": utc_now_iso(),
        "kid": kp.get("kid"),
    }
    if sbom.is_file():
        payload["sbom_sha256"] = _file_sha256(sbom)
    jws = _cc().sign_jws_eddsa(payload, _private_of(kp), kid=kp.get("kid"))
    envelope = {
        "alg": "EdDSA",
        "manifest_sha256": manifest_sha,
        "jws": jws,
        "public_jwk": kp["public_jwk"],
        "executable_merkle_root": merkle,
    }
    if "sbom_sha256" in payload:
        envelope["sbom_sha256"] = payload["sbom_sha256"]
    atomic_write_text(cdir / SIG_NAME, json.dumps(envelope, sort_keys=True, indent=2) + "\n")
    atomic_write_text(cdir / PUB_NAME, json.dumps(kp["public_jwk"], sort_keys=True, indent=2) + "\n")
    return {"cartridge_dir": str(cdir), "kid": kp.get("kid"), **{k: payload[k] for k in payload if k != "kid"}}


def _trust_level(sig: dict[str, Any]) -> str:
    """`VERIFIED_PUBLISHER` when the signature chains to the host PEP-1 policy key, else `LOCAL_DEVELOPER_SIGNED`."""
    host_pub = Path(get_bento_home()) / "policy" / "public_key.jwk.json"
    if not host_pub.is_file():
        return "LOCAL_DEVELOPER_SIGNED"
    try:
        host_jwk = json.loads(host_pub.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "LOCAL_DEVELOPER_SIGNED"
    embedded = sig.get("public_jwk") or {}
    if host_jwk.get("x") and host_jwk.get("x") == embedded.get("x"):
        return "VERIFIED_PUBLISHER"
    return "LOCAL_DEVELOPER_SIGNED"


def _assert_not_revoked(cdir: Path, crl_path: Path) -> None:
    """Raise `-32024 CARTRIDGE_REVOKED` when the manifest digest appears on the revocation list."""
    doc = json.loads(crl_path.read_text(encoding="utf-8-sig"))
    revoked = {str(d).strip().lower() for d in (doc.get("revoked_digests") or [])}
    digest = _file_sha256(cdir / MANIFEST_NAME)
    if digest in revoked:
        raise PermissionError(
            f"[-32024] CARTRIDGE_REVOKED: manifest {digest} of {cdir.name} is listed in {crl_path.name}"
        )


def verify_supply_chain(
    cartridge_dir: str | Path,
    *,
    trusted_public_jwk: dict[str, Any] | None = None,
    crl_path: str | Path | None = None,
) -> dict[str, Any]:
    """Full Playbook 03 §2 verification: manifest digest + Ed25519 JWS + executable Merkle root + SBOM digest.

    `crl_path` additionally enforces a revocation list (`{"revoked_digests": [<manifest sha256>]}`).
    Raises `PermissionError` (`-32024`) on any mismatch or revocation.
    """
    from tanukura_bento.policy.port import verify_cartridge_trust

    cdir = Path(cartridge_dir).resolve()
    res = verify_cartridge_trust(cdir, trusted_public_jwk=trusted_public_jwk)
    if crl_path is not None:
        _assert_not_revoked(cdir, Path(crl_path))
    sig = json.loads((cdir / SIG_NAME).read_text(encoding="utf-8"))
    ver = _cc().verify_jws_eddsa(str(sig["jws"]), trusted_public_jwk or sig["public_jwk"])
    payload = ver.get("payload") or {}
    expected_root = str(payload.get("executable_merkle_root", ""))
    actual_root = executable_merkle_root(cdir)
    if not expected_root or expected_root != actual_root:
        raise PermissionError(f"[-32024] executable Merkle root mismatch in {cdir.name}")
    sbom = cdir / SBOM_NAME
    exp_sbom = payload.get("sbom_sha256")
    if exp_sbom:
        if not sbom.is_file() or _file_sha256(sbom) != exp_sbom:
            raise PermissionError(f"[-32024] sbom digest mismatch in {cdir.name}")
    return {
        **res,
        "executable_merkle_root": actual_root,
        "sbom_signed": bool(exp_sbom),
        "trust_level": _trust_level(sig),
        "crl_checked": crl_path is not None,
    }


def approve_manifest(cartridge_dir: str | Path, *, keypair: dict[str, Any] | None = None, bento_home: str | Path | None = None) -> dict[str, Any]:
    """`bento cartridge approve-manifest`: promote `quarantined_draft` -> `experimental` and re-sign (Playbook 03 §6)."""
    cdir = Path(cartridge_dir).resolve()
    manifest = cdir / MANIFEST_NAME
    text = manifest.read_text(encoding="utf-8")
    if "quarantined_draft" not in text:
        raise ValueError("cartridge is not in quarantined_draft status")
    atomic_write_text(manifest, text.replace("quarantined_draft", "experimental", 1))
    res = sign_cartridge(cdir, keypair=keypair, bento_home=bento_home)
    return {**res, "status": "experimental"}
