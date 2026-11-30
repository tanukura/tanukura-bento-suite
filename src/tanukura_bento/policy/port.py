"""`PolicyPort` (`CelPolicyPort` / `PolicyEngine`), `PEP-1..5` enforcement & cartridge trust (`WC-03`)."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import threading
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from tanukura_bento.manifest import get_bento_home, utc_now_iso
from tanukura_bento.policy.approvals import (
    _ensure_hub_db,
    create_pending_approval,
    ensure_policy_keypair,
    verify_pending_approval,
)
from tanukura_bento.policy.cel_engine import (
    DEFAULT_BUNDLE_ID,
    DEFAULT_CEL_RULES,
    DEFAULT_MAX_STALENESS_TTL_HOURS,
    CelCompileError,
    _DecisionLRUCache,
    _extract_request_fields,
    canonical_sha256,
    compile_cel,
    evaluate_cel_ast,
    sign_jws_eddsa,
    verify_jws_eddsa,
)
from tanukura_bento.policy.secrets import (
    DEFAULT_KEYRING_SERVICE,
    BrokerSecretResponse,
    broker_secret_with_engine,
)
from tanukura_bento.policy.taint import SessionTaintTracker, TaintLevel, taint_rank
from tanukura_bento.storage.atomic import atomic_write_text
from tanukura_bento.storage.sqlite_kit import open_strict_sqlite
from tanukura_spec.errors import ERROR_METADATA, BentoErrorCode
from tanukura_spec.governance import PolicyDecision


class PolicyEvaluationRequest(BaseModel):
    """Flexible `PolicyPort.evaluate` input model supporting `tanukura.policy.v1` and IPC fields."""

    model_config = ConfigDict(extra="allow")

    cartridge_id: str = Field(default="default")
    capability: str = Field(default="")
    operation: str = Field(default="")
    method: str = Field(default="")
    target_resource: str = Field(default="local")
    taint_level: TaintLevel | str = Field(default=TaintLevel.TRUSTED_USER)
    taint_safe_readonly: bool = Field(default=False)
    is_write: bool | None = Field(default=None)
    network_egress: Any = Field(default="")
    params: dict[str, Any] = Field(default_factory=dict)
    workflow_run_id: str | None = Field(default=None)
    secrets_requested: list[str] = Field(default_factory=list)
    requires_human_approval: bool = Field(default=False)
    require_human_approval: bool = Field(default=False)
    approval_id: str | None = Field(default=None)
    approval_request_id: str | None = Field(default=None)
    pep: str = Field(default="PEP-2")
    cost_estimate_usd: float = Field(default=0.0, ge=0.0)


class PolicyEvaluationResult:
    """Policy decision result whose `.model_dump()` is strictly `PolicyDecision`-compatible."""

    def __init__(
        self,
        *,
        decision: Literal["ALLOW", "DENY", "ALLOW_WITH_APPROVAL"],
        policy_bundle_id: str = "",
        policy_bundle_sha256: str = "",
        reason_code: str = "",
        reason: str = "",
        rule_id: str = "",
        violated_rule_id: str | None = None,
        approval_token_id: str | None = None,
        error_code: int | None = None,
        error_name: str = "",
        output_taint_level: str = TaintLevel.TRUSTED_USER.value,
    ) -> None:
        self.decision: Literal["ALLOW", "DENY", "ALLOW_WITH_APPROVAL"] = decision
        self.policy_bundle_id = policy_bundle_id
        self.policy_bundle_sha256 = policy_bundle_sha256
        self.reason_code = reason_code
        self.reason = reason
        self.rule_id = rule_id
        self.violated_rule_id = violated_rule_id
        self.approval_token_id = approval_token_id
        self.error_code = error_code
        self.error_name = error_name
        self.output_taint_level = output_taint_level

    @property
    def effect(self) -> Literal["ALLOW", "DENY", "ALLOW_WITH_APPROVAL"]:
        return self.decision

    @property
    def allowed(self) -> bool:
        return self.decision == "ALLOW"

    @property
    def jsonrpc_code(self) -> int | None:
        return self.error_code

    @property
    def approval_id(self) -> str | None:
        return self.approval_token_id

    @property
    def approval_request_id(self) -> str | None:
        return self.approval_token_id

    def model_dump(self, **kwargs: Any) -> dict[str, Any]:
        """Return strictly `tanukura_spec.PolicyDecision` fields (`extra='forbid'` safe)."""
        del kwargs
        return {
            "decision": self.decision,
            "policy_bundle_id": self.policy_bundle_id,
            "policy_bundle_sha256": self.policy_bundle_sha256,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "rule_id": self.rule_id,
            "violated_rule_id": self.violated_rule_id,
            "approval_token_id": self.approval_token_id,
        }

    def to_spec(self) -> PolicyDecision:
        return PolicyDecision.model_validate(self.model_dump())

    def __repr__(self) -> str:
        return (
            f"PolicyEvaluationResult(decision={self.decision!r}, error_code={self.error_code!r}, "
            f"rule_id={self.rule_id!r}, approval_token_id={self.approval_token_id!r})"
        )


def _error_name_for_code(code: int | None) -> str:
    if code is None or code == 0:
        return ""
    try:
        enum_code = BentoErrorCode(code)
        meta = ERROR_METADATA.get(enum_code)
        if isinstance(meta, Mapping) and meta.get("name"):
            return str(meta["name"])
        return enum_code.name
    except ValueError:
        return "BENTO_ERR_POLICY_DENIED"


def verify_cartridge_trust(
    cartridge_dir: str | Path,
    *,
    trusted_public_jwk: Mapping[str, Any] | None = None,
    bento_home: str | Path | None = None,
) -> dict[str, Any]:
    """Verify `PEP-1` cartridge manifest integrity (`cartridge.yaml` against Ed25519 `cartridge.sig`)."""
    cdir = Path(cartridge_dir).resolve()
    manifest_path = cdir / "cartridge.yaml"
    sig_path = cdir / "cartridge.sig"
    if not manifest_path.is_file():
        raise PermissionError(f"[-32024] PEP-1 trust check failed: missing cartridge.yaml in {cdir}")
    if not sig_path.is_file():
        raise PermissionError(f"[-32024] PEP-1 trust check failed: missing cartridge.sig in {cdir}")

    manifest_bytes = manifest_path.read_bytes()
    actual_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
    sig_raw = sig_path.read_text(encoding="utf-8", errors="replace").strip()
    if not sig_raw:
        raise PermissionError(f"[-32024] PEP-1 trust check failed: empty cartridge.sig in {cdir}")

    def _resolve_trusted_pub_jwk(embedded_jwk: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
        # 1. Explicit caller pin
        if trusted_public_jwk is not None:
            if embedded_jwk is not None and str(embedded_jwk.get("x", "")) != str(trusted_public_jwk.get("x", "")):
                raise PermissionError("[-32024] PEP-1 embedded public_jwk does not match trusted_public_jwk")
            return trusted_public_jwk

        pub_jwk_path = cdir / "cartridge.pub.jwk.json"

        # 2. Host trust root (takes strict precedence over untrusted cdir / embedded keys)
        host_pub_path = (
            (Path(bento_home).resolve() if bento_home is not None else get_bento_home())
            / "policy"
            / "public_key.jwk.json"
        )
        if host_pub_path.is_file():
            host_jwk = dict(json.loads(host_pub_path.read_text(encoding="utf-8")))
            host_x = str(host_jwk.get("x", "")).strip()
            if not host_x:
                raise PermissionError("[-32024] PEP-1 host trust root public_key.jwk.json is missing 'x'")
            if pub_jwk_path.is_file():
                disk_jwk = json.loads(pub_jwk_path.read_text(encoding="utf-8"))
                if str(disk_jwk.get("x", "")) != host_x:
                    raise PermissionError(
                        "[-32024] PEP-1 cartridge public key does not match host trust root public_key.jwk.json"
                    )
            if embedded_jwk is not None and str(embedded_jwk.get("x", "")) != host_x:
                raise PermissionError(
                    "[-32024] PEP-1 embedded public_jwk does not match host trust root public_key.jwk.json"
                )
            return host_jwk

        # 3. Fallback to cartridge.pub.jwk.json ONLY when host trust root does not exist
        if pub_jwk_path.is_file():
            disk_jwk = json.loads(pub_jwk_path.read_text(encoding="utf-8"))
            if embedded_jwk is not None and str(embedded_jwk.get("x", "")) != str(disk_jwk.get("x", "")):
                raise PermissionError("[-32024] PEP-1 embedded public_jwk does not match cartridge.pub.jwk.json")
            return dict(disk_jwk)

        # 4. Fallback to embedded_jwk ONLY when 1-3 do not exist
        if embedded_jwk is not None:
            return dict(embedded_jwk)

        raise PermissionError(
            f"[-32024] PEP-1 trust check failed: missing cartridge.pub.jwk.json or trusted public key for {cdir.name}"
        )

    # 1. Compact JWS format (header.payload.sig)
    if sig_raw.count(".") == 2 and not sig_raw.startswith("{"):
        parts = sig_raw.split(".")
        if not all(parts):
            raise PermissionError("[-32024] PEP-1 malformed JWS in cartridge.sig")
        import base64

        rem0 = len(parts[0]) % 4
        hdr_raw = base64.urlsafe_b64decode((parts[0] + ("=" * ((4 - rem0) % 4))).encode("ascii")).decode("utf-8")
        hdr_obj = json.loads(hdr_raw)
        if not isinstance(hdr_obj, Mapping) or hdr_obj.get("alg") != "EdDSA":
            raise PermissionError(
                f"[-32024] PEP-1 disallowed JWS algorithm in cartridge.sig: {hdr_obj.get('alg') if isinstance(hdr_obj, Mapping) else None!r}"
            )

        pub_jwk = _resolve_trusted_pub_jwk()
        ver = verify_jws_eddsa(sig_raw, pub_jwk)
        if not ver.get("valid"):
            raise PermissionError(f"[-32024] PEP-1 JWS signature verification failed: {ver.get('error')}")
        payload = ver.get("payload")
        if not isinstance(payload, Mapping):
            raise PermissionError("[-32024] PEP-1 JWS payload must be a JSON object")
        expected_sha = str(payload.get("manifest_sha256") or payload.get("cartridge_yaml_sha256") or "").strip().lower()
        if not expected_sha or not hmac.compare_digest(actual_sha256, expected_sha):
            raise PermissionError(
                f"[-32024] PEP-1 cartridge manifest digest mismatch (MANIFEST_MODIFIED) for {cdir.name}: "
                f"expected {expected_sha}, got {actual_sha256}"
            )
        return {"verified": True, "cartridge_dir": str(cdir), "manifest_sha256": actual_sha256}

    # 2. JSON signature envelope
    if sig_raw.startswith("{"):
        sig_obj = json.loads(sig_raw)
        if not isinstance(sig_obj, dict):
            raise PermissionError("[-32024] PEP-1 cartridge.sig JSON must be an object")
        outer_alg = sig_obj.get("alg")
        if outer_alg is not None and str(outer_alg) != "EdDSA":
            raise PermissionError(f"[-32024] PEP-1 disallowed signature algorithm: {outer_alg!r}")
        if "jws" not in sig_obj or not str(sig_obj["jws"]).strip():
            raise PermissionError("[-32024] PEP-1 cartridge.sig JSON missing required Ed25519 'jws'")

        embedded = sig_obj.get("public_jwk")
        if embedded is not None and not isinstance(embedded, Mapping):
            raise PermissionError("[-32024] PEP-1 cartridge.sig 'public_jwk' must be an object")
        pub_jwk = _resolve_trusted_pub_jwk(embedded)
        ver = verify_jws_eddsa(str(sig_obj["jws"]), pub_jwk)
        if not ver.get("valid"):
            raise PermissionError(f"[-32024] PEP-1 JWS signature invalid: {ver.get('error')}")

        jws_payload = ver.get("payload")
        if not isinstance(jws_payload, Mapping):
            raise PermissionError("[-32024] PEP-1 JWS payload must be an object")

        outer_sha = str(
            sig_obj.get("manifest_sha256")
            or sig_obj.get("cartridge_yaml_sha256")
            or sig_obj.get("sha256")
            or ""
        ).strip().lower()
        inner_sha = str(
            jws_payload.get("manifest_sha256")
            or jws_payload.get("cartridge_yaml_sha256")
            or jws_payload.get("sha256")
            or ""
        ).strip().lower()

        if not outer_sha or not hmac.compare_digest(actual_sha256, outer_sha):
            raise PermissionError(
                f"[-32024] PEP-1 cartridge.yaml outer manifest_sha256 mismatch (MANIFEST_MODIFIED) in {cdir.name}: "
                f"expected {outer_sha}, got {actual_sha256}"
            )
        if not inner_sha or not hmac.compare_digest(actual_sha256, inner_sha):
            raise PermissionError(
                f"[-32024] PEP-1 cartridge.yaml signed JWS manifest_sha256 mismatch (MANIFEST_MODIFIED) in {cdir.name}: "
                f"expected {inner_sha}, got {actual_sha256}"
            )
        return {"verified": True, "cartridge_dir": str(cdir), "manifest_sha256": actual_sha256}

    # 3. Any unsigned / raw hex digest lacks Ed25519 verification -> fail closed
    raise PermissionError(f"[-32024] PEP-1 trust check failed: cartridge.sig in {cdir.name} lacks verifiable Ed25519 JWS")


class CelPolicyPort:
    """In-process fail-closed Google CEL `PolicyPort` (`PEP-1..5`, taint, secrets, approvals)."""

    def __init__(
        self,
        bento_home: str | Path | None = None,
        *,
        bundle_path: str | Path | None = None,
        ledger: Any | None = None,
        receipt_ledger: Any | None = None,
        vault: Any | None = None,
    ) -> None:
        self.bento_home = Path(bento_home).resolve() if bento_home is not None else get_bento_home()
        self._explicit_bundle_path = Path(bundle_path).resolve() if bundle_path is not None else None
        self.default_bundle_path = self.bento_home / "policy" / "active.celbundle.jws"
        self.ledger = receipt_ledger if receipt_ledger is not None else ledger
        self.vault = vault

        self._lock = threading.RLock()
        self._ast_cache: dict[tuple[str, str, str], Any] = {}
        self._decision_cache = _DecisionLRUCache(max_entries=10_000, ttl_seconds=60.0)
        self.taint_tracker = SessionTaintTracker(on_elevate=self._on_taint_elevated)

        self._active_bundle: dict[str, Any] | None = None
        self._active_bundle_sha256: str = ""
        self._active_bundle_id: str = ""
        self._bundle_error: str | None = None
        self._loaded_from_disk: bool = False
        self._last_file_stat: tuple[int, int] | None = None

        self._initialize_bundle_state()

    def _on_taint_elevated(self, _workflow_run_id: str, _level: TaintLevel) -> None:
        self.invalidate_cache()

    def invalidate_cache(self) -> None:
        """Atomically clear the bounded decision cache."""
        self._decision_cache.clear()

    def _read_hub_meta(self, key: str) -> str | None:
        hub_db = self.bento_home / "control" / "hub.db"
        if not hub_db.is_file():
            return None
        with contextlib.closing(open_strict_sqlite(hub_db, synchronous="FULL")) as conn:
            row = conn.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row is not None else None

    def _write_hub_meta(self, key: str, value: str) -> None:
        hub_db = _ensure_hub_db(self.bento_home)
        with contextlib.closing(open_strict_sqlite(hub_db, synchronous="FULL")) as conn:
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO metadata (key, value, updated_at) VALUES (?, ?, ?)",
                    (key, value, utc_now_iso()),
                )

    def get_min_accepted_bundle_epoch(self) -> int:
        raw = self._read_hub_meta("min_accepted_bundle_epoch")
        if raw is None:
            return 0
        try:
            return int(raw)
        except ValueError:
            return 0

    def _initialize_bundle_state(self) -> None:
        if self._explicit_bundle_path is not None:
            self._loaded_from_disk = True
            self._try_activate_disk_bundle(self._explicit_bundle_path)
            return

        if self.default_bundle_path.is_file() or self._read_hub_meta("policy_initialized") == "1":
            self._loaded_from_disk = True
            self._try_activate_disk_bundle(self.default_bundle_path)
            return

        # Fresh environment with no explicit bundle_path and no prior policy state
        self.load_default_signed_bundle()

    def _try_activate_disk_bundle(self, target: Path) -> None:
        with self._lock:
            if not target.is_file():
                self._active_bundle = None
                self._active_bundle_sha256 = ""
                self._active_bundle_id = ""
                self._bundle_error = f"Missing policy bundle: {target}"
                self._last_file_stat = None
                self.invalidate_cache()
                return
            try:
                st = target.stat()
                stat_sig = (int(st.st_mtime_ns), int(st.st_size))
                raw_text = target.read_text(encoding="utf-8")
                self._activate_bundle_text_locked(raw_text, source_path=target, stat_sig=stat_sig)
            except Exception as exc:
                self._active_bundle = None
                self._active_bundle_sha256 = ""
                self._active_bundle_id = ""
                self._bundle_error = f"Invalid policy bundle ({target.name}): {exc}"
                self._last_file_stat = None
                self.invalidate_cache()

    def _verify_bundle_payload_locked(
        self,
        payload: Mapping[str, Any],
        *,
        allow_rollback_override: bool = False,
    ) -> dict[str, Any]:
        bundle = dict(payload)
        epoch = int(bundle.get("bundle_epoch", 0))
        if epoch < 1:
            raise ValueError("Policy bundle_epoch must be >= 1")
        min_epoch = self.get_min_accepted_bundle_epoch()
        if not allow_rollback_override and epoch < min_epoch:
            raise ValueError(
                f"Policy bundle epoch rollback rejected: bundle_epoch={epoch} < min_accepted_bundle_epoch={min_epoch}"
            )

        ttl_hours = float(bundle.get("max_staleness_ttl_hours", DEFAULT_MAX_STALENESS_TTL_HOURS))
        issued_raw = str(bundle.get("issued_at") or "").strip()
        if ttl_hours > 0:
            if not issued_raw:
                raise ValueError("Policy bundle missing required issued_at when max_staleness_ttl_hours > 0")
            issued_dt = datetime.fromisoformat(issued_raw)
            if issued_dt.tzinfo is None:
                issued_dt = issued_dt.replace(tzinfo=UTC)
            if datetime.now(UTC) > (issued_dt + timedelta(hours=ttl_hours)):
                raise ValueError(f"Policy bundle expired past max_staleness_ttl_hours={ttl_hours}")

        rules = list(bundle.get("rules") or [])
        bundle_sha = canonical_sha256(bundle)
        compiled_rules: list[dict[str, Any]] = []
        for idx, rule in enumerate(rules):
            if not isinstance(rule, Mapping):
                raise ValueError(f"Rule #{idx} must be a mapping")
            rid = str(rule.get("id") or f"rule_{idx}")
            cond = str(rule.get("condition") or "").strip()
            if not cond:
                raise CelCompileError(f"Rule {rid!r} missing CEL condition")
            cache_key = (bundle_sha, rid, cond)
            ast = self._ast_cache.get(cache_key)
            if ast is None:
                ast = compile_cel(cond)
                self._ast_cache[cache_key] = ast
            compiled_rules.append(
                {
                    "id": rid,
                    "pep": str(rule.get("pep") or "ANY").upper(),
                    "condition": cond,
                    "ast": ast,
                    "effect": str(rule.get("effect") or "DENY").upper(),
                    "error_code": int(rule.get("error_code", -32010)),
                    "reason_code": str(rule.get("reason_code") or "BENTO_ERR_POLICY_DENIED"),
                    "reason": str(rule.get("reason") or f"Matched policy rule {rid}"),
                }
            )

        bundle.setdefault("bundle_id", DEFAULT_BUNDLE_ID)
        bundle["_compiled_rules"] = compiled_rules
        bundle["_sha256"] = bundle_sha
        return bundle

    def _activate_bundle_text_locked(
        self,
        raw_text: str,
        *,
        source_path: Path | None = None,
        stat_sig: tuple[int, int] | None = None,
        allow_rollback_override: bool = False,
    ) -> dict[str, Any]:
        del source_path
        text = raw_text.strip()
        if not text:
            raise ValueError("Empty policy bundle")
        pub_path = self.bento_home / "policy" / "public_key.jwk.json"
        if not pub_path.is_file():
            raise ValueError("Missing policy public key (fail-closed)")
        pub_jwk = json.loads(pub_path.read_text(encoding="utf-8"))
        ver = verify_jws_eddsa(text, pub_jwk)
        if not ver.get("valid"):
            raise ValueError(f"JWS verification failed: {ver.get('error')}")
        payload = ver.get("payload")
        if not isinstance(payload, Mapping):
            raise ValueError("JWS payload is not a JSON object")

        compiled = self._verify_bundle_payload_locked(payload, allow_rollback_override=allow_rollback_override)
        self._active_bundle = compiled
        self._active_bundle_sha256 = compiled["_sha256"]
        self._active_bundle_id = str(compiled["bundle_id"])
        self._bundle_error = None
        self._last_file_stat = stat_sig
        self.invalidate_cache()
        return compiled

    def _ensure_active_bundle(self) -> tuple[bool, str | None]:
        with self._lock:
            target = self._explicit_bundle_path or (self.default_bundle_path if self._loaded_from_disk else None)
            if target is not None:
                if not target.is_file():
                    self._active_bundle = None
                    self._bundle_error = f"Missing policy bundle: {target}"
                    self._last_file_stat = None
                    return False, self._bundle_error
                st = target.stat()
                stat_sig = (int(st.st_mtime_ns), int(st.st_size))
                if self._active_bundle is None or self._last_file_stat != stat_sig:
                    self._try_activate_disk_bundle(target)

            if self._active_bundle is None:
                return False, self._bundle_error or "No active policy bundle loaded"

            # Enforce staleness TTL even while already loaded in memory
            ttl_hours = float(self._active_bundle.get("max_staleness_ttl_hours", DEFAULT_MAX_STALENESS_TTL_HOURS))
            issued_raw = str(self._active_bundle.get("issued_at") or "").strip()
            if ttl_hours > 0:
                if not issued_raw:
                    self._active_bundle = None
                    self._bundle_error = "Policy bundle missing required issued_at when max_staleness_ttl_hours > 0"
                    self.invalidate_cache()
                    return False, self._bundle_error
                try:
                    issued_dt = datetime.fromisoformat(issued_raw)
                    if issued_dt.tzinfo is None:
                        issued_dt = issued_dt.replace(tzinfo=UTC)
                    if datetime.now(UTC) > (issued_dt + timedelta(hours=ttl_hours)):
                        self._active_bundle = None
                        self._bundle_error = f"Policy bundle expired past max_staleness_ttl_hours={ttl_hours}"
                        self.invalidate_cache()
                        return False, self._bundle_error
                except ValueError as exc:
                    self._active_bundle = None
                    self._bundle_error = f"Invalid issued_at in policy bundle: {exc}"
                    self.invalidate_cache()
                    return False, self._bundle_error

            return True, None

    @classmethod
    def default_local(
        cls,
        bento_home: str | Path | None = None,
        *,
        ledger: Any | None = None,
        receipt_ledger: Any | None = None,
        vault: Any | None = None,
    ) -> CelPolicyPort:
        """Create a `CelPolicyPort` with the signed local baseline bundle activated."""
        inst = cls(
            bento_home=bento_home,
            ledger=ledger,
            receipt_ledger=receipt_ledger,
            vault=vault,
        )
        if inst._active_bundle is None:
            inst.load_default_signed_bundle()
        return inst

    def build_signed_test_bundle(
        self,
        *,
        bundle_epoch: int = 1,
        bundle_id: str = DEFAULT_BUNDLE_ID,
        max_staleness_ttl_hours: float = DEFAULT_MAX_STALENESS_TTL_HOURS,
        rules: list[dict[str, Any]] | None = None,
        issued_at: str | None = None,
    ) -> str:
        """Sign and return a `.celbundle.jws` compact EdDSA JWS string."""
        kp = ensure_policy_keypair(self.bento_home)
        payload = {
            "bundle_id": bundle_id,
            "bundle_epoch": int(bundle_epoch),
            "issued_at": issued_at or utc_now_iso(),
            "max_staleness_ttl_hours": max_staleness_ttl_hours,
            "rules": list(DEFAULT_CEL_RULES if rules is None else rules),
        }
        return sign_jws_eddsa(payload, kp["private_jwk"])

    def load_default_signed_bundle(self) -> dict[str, Any]:
        """Provision, sign, and activate the default local `.celbundle.jws` bundle."""
        epoch = max(1, self.get_min_accepted_bundle_epoch())
        jws = self.build_signed_test_bundle(bundle_epoch=epoch)
        return self.load_signed_bundle(jws)

    def load_signed_bundle(
        self,
        bundle: str | Path | Mapping[str, Any],
        *,
        allow_rollback_override: bool = False,
    ) -> dict[str, Any]:
        """Verify, check epoch rollback, persist atomically, and activate a policy bundle."""
        with self._lock:
            target = self._explicit_bundle_path or self.default_bundle_path
            if isinstance(bundle, Path):
                jws_text = bundle.read_text(encoding="utf-8").strip()
            elif isinstance(bundle, Mapping):
                if "jws" in bundle:
                    jws_text = str(bundle["jws"]).strip()
                else:
                    # Unsigned/raw test dict convenience: enforce epoch rollback first, then sign locally
                    epoch = int(bundle.get("bundle_epoch", 0))
                    if epoch < 1:
                        raise ValueError("Policy bundle_epoch must be >= 1")
                    min_epoch = self.get_min_accepted_bundle_epoch()
                    if not allow_rollback_override and epoch < min_epoch:
                        raise ValueError(
                            f"Policy bundle epoch rollback rejected: {epoch} < min_accepted_bundle_epoch={min_epoch}"
                        )
                    rules = list(bundle.get("rules") if bundle.get("rules") is not None else DEFAULT_CEL_RULES)
                    jws_text = self.build_signed_test_bundle(
                        bundle_epoch=epoch,
                        bundle_id=str(bundle.get("bundle_id") or DEFAULT_BUNDLE_ID),
                        max_staleness_ttl_hours=float(
                            bundle.get("max_staleness_ttl_hours", DEFAULT_MAX_STALENESS_TTL_HOURS)
                        ),
                        rules=rules,
                        issued_at=bundle.get("issued_at"),
                    )
            else:
                jws_text = str(bundle).strip()

            ensure_policy_keypair(self.bento_home)
            compiled = self._activate_bundle_text_locked(
                jws_text,
                allow_rollback_override=allow_rollback_override,
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(target, jws_text + "\n", permissions=0o644)
            st = target.stat()
            self._last_file_stat = (int(st.st_mtime_ns), int(st.st_size))
            self._loaded_from_disk = True

            cur_min = self.get_min_accepted_bundle_epoch()
            new_epoch = int(compiled["bundle_epoch"])
            if allow_rollback_override or new_epoch > cur_min:
                self._write_hub_meta("min_accepted_bundle_epoch", str(new_epoch))
            self._write_hub_meta("policy_initialized", "1")
            return {
                "bundle_id": self._active_bundle_id,
                "bundle_epoch": new_epoch,
                "policy_bundle_sha256": self._active_bundle_sha256,
                "bundle_path": str(target),
                "rule_count": len(compiled["_compiled_rules"]),
            }

    load_bundle = load_signed_bundle

    def record_taint(self, workflow_run_id: str, taint_level: Any) -> TaintLevel:
        """Monotonically elevate taint for *workflow_run_id*."""
        return self.taint_tracker.record_taint(workflow_run_id, taint_level)

    def get_taint(self, workflow_run_id: str | None) -> TaintLevel | None:
        return self.taint_tracker.get_taint(workflow_run_id)

    def verify_approval(
        self,
        approval_id: str,
        *,
        params: Any = None,
        cartridge_id: str | None = None,
        capability: str | None = None,
        consume: bool = False,
    ) -> bool:
        """Verify `PEP-5` human approval status, TTL, JWS signature, and TOCTOU params SHA-256."""
        return verify_pending_approval(
            self.bento_home,
            approval_id,
            params=params,
            cartridge_id=cartridge_id,
            capability=capability,
            consume=consume,
        )

    def check_quota(
        self,
        cartridge_id: str,
        *,
        tenant_id: str = "default",
        cost_estimate_usd: float = 0.0,
        gpu_vram_mb: int = 0,
    ) -> dict[str, Any]:
        del cartridge_id, gpu_vram_mb
        hub_db = _ensure_hub_db(self.bento_home)
        with contextlib.closing(open_strict_sqlite(hub_db, synchronous="FULL")) as conn:
            row = conn.execute(
                "SELECT max_requests_per_min, max_cost_usd FROM tenant_quotas WHERE tenant_id = ?",
                (tenant_id,),
            ).fetchone()
        max_cost = float(row["max_cost_usd"]) if row is not None else 10.0
        within = float(cost_estimate_usd) <= max_cost
        return {
            "within_quota": within,
            "remaining_usd_per_hour": max(0.0, max_cost - float(cost_estimate_usd)),
            "remaining_vram_mb": 0,
        }

    def broker_secret(
        self,
        key: str | None = None,
        *,
        key_name: str | None = None,
        vault: Any | None = None,
        cartridge_id: str = "default",
        taint_level: Any = TaintLevel.TRUSTED_USER,
        workflow_run_id: str | None = None,
        service: str = DEFAULT_KEYRING_SERVICE,
        purpose: str = "",
    ) -> str | BrokerSecretResponse:
        """Enforce `PEP-3` and broker scoped credentials from `key-keep` (`code-puppy-v1`)."""
        return broker_secret_with_engine(
            self,
            key,
            key_name=key_name,
            vault=vault if vault is not None else self.vault,
            cartridge_id=cartridge_id,
            taint_level=taint_level,
            workflow_run_id=workflow_run_id,
            service=service,
            purpose=purpose,
        )

    def _emit_policy_receipt(
        self,
        *,
        req: dict[str, Any],
        result: PolicyEvaluationResult,
    ) -> None:
        if self.ledger is None:
            return
        if result.decision == "ALLOW" and not req.get("approval_id"):
            return
        input_hash = canonical_sha256(
            {
                "cartridge_id": req["cartridge_id"],
                "method": req["method"],
                "taint_level": req["taint_level"],
                "params": req["params"],
            }
        )
        output_hash = canonical_sha256(result.model_dump())
        status = "DENIED" if result.decision == "DENY" else "OK"
        op_name = req["method"] if "/" in req["method"] else f"{req['capability']}/{req['operation']}"

        with contextlib.suppress(Exception):
            append_fn = getattr(self.ledger, "append_receipt", None)
            if callable(append_fn):
                try:
                    append_fn(
                        cartridge_id=req["cartridge_id"] or "bentod",
                        capability=req["capability"] or "tanukura.policy.v1",
                        operation=op_name,
                        input_sha256=input_hash,
                        output_sha256=output_hash,
                        taint_level=req["taint_level"],
                        policy_decision=result.decision,
                        decision=result.decision,
                        decision_effect=result.decision,
                        status=status,
                        policy_bundle_id=result.policy_bundle_id,
                        policy_bundle_sha256=result.policy_bundle_sha256,
                        reason_code=result.reason_code,
                        reason=result.reason,
                        workflow_run_id=req.get("workflow_run_id") or "",
                    )
                    return
                except TypeError:
                    # Minimal signature fallback
                    append_fn(
                        cartridge_id=req["cartridge_id"] or "bentod",
                        capability=req["capability"] or "tanukura.policy.v1",
                        input_sha256=input_hash,
                        output_sha256=output_hash,
                        taint_level=req["taint_level"],
                        policy_decision=result.decision,
                    )
                    return
            record_fn = getattr(self.ledger, "record_policy_decision", None)
            if callable(record_fn):
                record_fn(req=req, decision=result)

    def _evaluate_rules_list(
        self,
        rules: list[dict[str, Any]],
        *,
        req: dict[str, Any],
        bundle_sha: str,
        bundle_id: str,
    ) -> dict[str, Any] | None:
        env = {"request": req, "context": req}
        pep = req["pep"]
        for idx, rule in enumerate(rules):
            rule_pep = str(rule.get("pep") or "ANY").upper()
            if rule_pep not in ("ANY", "*", pep):
                continue
            ast = rule.get("ast")
            if ast is None:
                cond = str(rule["condition"])
                rid = str(rule.get("id") or f"default_{idx}")
                cache_key = (bundle_sha or "default", rid, cond)
                ast = self._ast_cache.get(cache_key)
                if ast is None:
                    ast = compile_cel(cond)
                    self._ast_cache[cache_key] = ast
            if bool(evaluate_cel_ast(ast, env)):
                return {
                    "id": str(rule.get("id") or f"rule_{idx}"),
                    "effect": str(rule.get("effect") or "DENY").upper(),
                    "error_code": int(rule.get("error_code", -32010)),
                    "reason_code": str(rule.get("reason_code") or "BENTO_ERR_POLICY_DENIED"),
                    "reason": str(rule.get("reason") or "Policy rule matched"),
                    "bundle_id": bundle_id,
                    "bundle_sha": bundle_sha,
                }
        return None

    def evaluate(
        self,
        request: PolicyEvaluationRequest | Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> PolicyEvaluationResult:
        """Evaluate `PolicyPort` (`PEP-1..5`) in-process via compiled Google CEL ASTs."""
        if request is not None and kwargs:
            if isinstance(request, Mapping):
                merged = dict(request)
                merged.update(kwargs)
                req = _extract_request_fields(merged)
            elif hasattr(request, "model_dump"):
                merged = dict(request.model_dump())
                merged.update(kwargs)
                req = _extract_request_fields(merged)
            else:
                req = _extract_request_fields(kwargs)
        elif request is not None:
            req = _extract_request_fields(request)
        else:
            req = _extract_request_fields(kwargs)

        # 1. Fail-closed bundle verification
        bundle_ok, bundle_err = self._ensure_active_bundle()
        if not bundle_ok:
            res = PolicyEvaluationResult(
                decision="DENY",
                policy_bundle_id=self._active_bundle_id,
                policy_bundle_sha256=self._active_bundle_sha256,
                reason_code="BENTO_ERR_POLICY_FAIL_CLOSED",
                reason=bundle_err or "Policy bundle missing, tampered, or expired",
                rule_id="fail-closed-bundle-check",
                violated_rule_id="fail-closed-bundle-check",
                error_code=-32011,
                error_name=_error_name_for_code(-32011),
                output_taint_level=req["taint_level"],
            )
            self._emit_policy_receipt(req=req, result=res)
            return res

        bundle = self._active_bundle or {}
        bundle_id = self._active_bundle_id
        bundle_sha = self._active_bundle_sha256

        # 2. Monotonic taint propagation per workflow_run_id
        effective_taint = self.taint_tracker.effective_taint(req.get("workflow_run_id"), req["taint_level"])
        req["taint_level"] = effective_taint.value
        req["taint_rank"] = taint_rank(effective_taint)
        if req.get("approval_id") and req.get("workflow_run_id"):
            if self.taint_tracker.is_declassified(req.get("workflow_run_id"), req["approval_id"]):
                req["declassified"] = True

        # 3. Bounded LRU decision cache (skip approval-bearing & quota-varying requests)
        approval_id_in = req.get("approval_id")
        use_cache = not approval_id_in and req.get("cost_estimate_usd", 0.0) == 0.0
        cache_key: tuple[Any, ...] | None = None
        if use_cache:
            cache_key = (
                bundle_sha,
                req["pep"],
                req["cartridge_id"],
                req["capability"],
                req["operation"],
                req["method"],
                req["target_resource"],
                canonical_sha256(req["params"]),
                req["taint_level"],
                req["taint_safe_readonly"],
                req["is_write"],
                str(req["network_egress"]),
                tuple(req["secrets_requested"]),
                req["requires_human_approval"],
                bool(approval_id_in),
                req["action"],
                req["declassified"],
            )
            cached = self._decision_cache.get(cache_key)
            if cached is not None and cached.decision != "ALLOW_WITH_APPROVAL":
                if cached.decision == "DENY":
                    self._emit_policy_receipt(req=req, result=cached)
                return cached

        # 4. Evaluate bundle CEL rules, then baseline safety CEL rules
        try:
            compiled_rules = list(bundle.get("_compiled_rules") or [])
            matched = self._evaluate_rules_list(
                compiled_rules,
                req=req,
                bundle_sha=bundle_sha,
                bundle_id=bundle_id,
            )
            if matched is None and compiled_rules is not DEFAULT_CEL_RULES:
                # Ensure baseline taint & PEP-5 safety invariants hold if bundle has empty/partial rules
                matched = self._evaluate_rules_list(
                    DEFAULT_CEL_RULES,
                    req=req,
                    bundle_sha=bundle_sha,
                    bundle_id=bundle_id,
                )
        except Exception as exc:
            # Fail-closed on CEL evaluation error
            res = PolicyEvaluationResult(
                decision="DENY",
                policy_bundle_id=bundle_id,
                policy_bundle_sha256=bundle_sha,
                reason_code="BENTO_ERR_POLICY_FAIL_CLOSED",
                reason=f"CEL evaluation error (fail-closed): {exc}",
                rule_id="cel-eval-fail-closed",
                violated_rule_id="cel-eval-fail-closed",
                error_code=-32011,
                error_name="BENTO_ERR_POLICY_FAIL_CLOSED",
                output_taint_level=req["taint_level"],
            )
            self._emit_policy_receipt(req=req, result=res)
            return res

        if matched is None:
            res = PolicyEvaluationResult(
                decision="ALLOW",
                policy_bundle_id=bundle_id,
                policy_bundle_sha256=bundle_sha,
                reason_code="ALLOW_DEFAULT",
                reason="Permitted by CEL PolicyPort",
                rule_id="default-allow",
                error_code=None,
                error_name="",
                output_taint_level=req["taint_level"],
            )
            if cache_key is not None:
                self._decision_cache.put(cache_key, res)
            return res

        effect = matched["effect"]
        if effect == "ALLOW":
            res = PolicyEvaluationResult(
                decision="ALLOW",
                policy_bundle_id=bundle_id,
                policy_bundle_sha256=bundle_sha,
                reason_code=matched["reason_code"],
                reason=matched["reason"],
                rule_id=matched["id"],
                error_code=None,
                error_name="",
                output_taint_level=req["taint_level"],
            )
            if cache_key is not None:
                self._decision_cache.put(cache_key, res)
            return res

        if effect == "ALLOW_WITH_APPROVAL":
            if approval_id_in:
                if verify_pending_approval(
                    self.bento_home,
                    approval_id_in,
                    params=req["params"],
                    cartridge_id=req["cartridge_id"],
                    capability=req["method"] or req["operation"],
                    consume=True,
                ):
                    res = PolicyEvaluationResult(
                        decision="ALLOW",
                        policy_bundle_id=bundle_id,
                        policy_bundle_sha256=bundle_sha,
                        reason_code="PEP5_APPROVED",
                        reason=f"Approved via PEP-5 token {approval_id_in}",
                        rule_id=matched["id"],
                        approval_token_id=approval_id_in,
                        error_code=None,
                        error_name="",
                        output_taint_level=req["taint_level"],
                    )
                    self._emit_policy_receipt(req=req, result=res)
                    return res
                res = PolicyEvaluationResult(
                    decision="DENY",
                    policy_bundle_id=bundle_id,
                    policy_bundle_sha256=bundle_sha,
                    reason_code="BENTO_ERR_POLICY_DENIED",
                    reason=f"PEP-5 approval verification failed (TOCTOU parameter mismatch, expired, consumed, or unapproved): {approval_id_in}",
                    rule_id=matched["id"],
                    violated_rule_id=matched["id"],
                    error_code=-32010,
                    error_name=_error_name_for_code(-32010),
                    output_taint_level=req["taint_level"],
                )
                self._emit_policy_receipt(req=req, result=res)
                return res

            aid = create_pending_approval(
                self.bento_home,
                cartridge_id=req["cartridge_id"],
                capability=req["method"] or req["operation"],
                params=req["params"],
                reason=matched["reason"],
            )
            res = PolicyEvaluationResult(
                decision="ALLOW_WITH_APPROVAL",
                policy_bundle_id=bundle_id,
                policy_bundle_sha256=bundle_sha,
                reason_code="BENTO_ERR_APPROVAL_REQUIRED",
                reason=matched["reason"],
                rule_id=matched["id"],
                violated_rule_id=matched["id"],
                approval_token_id=aid,
                error_code=-32015,
                error_name=_error_name_for_code(-32015),
                output_taint_level=req["taint_level"],
            )
            self._emit_policy_receipt(req=req, result=res)
            return res

        # DENY
        err_code = int(matched.get("error_code") or -32010)
        res = PolicyEvaluationResult(
            decision="DENY",
            policy_bundle_id=bundle_id,
            policy_bundle_sha256=bundle_sha,
            reason_code=matched["reason_code"],
            reason=matched["reason"],
            rule_id=matched["id"],
            violated_rule_id=matched["id"],
            error_code=err_code,
            error_name=_error_name_for_code(err_code),
            output_taint_level=req["taint_level"],
        )
        if cache_key is not None:
            self._decision_cache.put(cache_key, res)
        self._emit_policy_receipt(req=req, result=res)
        return res


PolicyEngine = CelPolicyPort
CELPolicyPort = CelPolicyPort
PolicyPort = CelPolicyPort

__all__ = [
    "CELPolicyPort",
    "CelPolicyPort",
    "PolicyEngine",
    "PolicyEvaluationRequest",
    "PolicyEvaluationResult",
    "PolicyPort",
    "verify_cartridge_trust",
]
