"""`PEP-3` Secret Brokering via `key-keep` (`code-puppy-v1` keyring) with `DUR-05` protection (`WC-03`)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

from tanukura_bento.policy.taint import TaintLevel, coerce_taint_level

DEFAULT_KEYRING_SERVICE = "code-puppy-v1"


class PolicySecretError(PermissionError):
    """Raised when `PEP-3` denies secret release (carries JSON-RPC `.code`)."""

    def __init__(self, message: str, *, code: int) -> None:
        super().__init__(message)
        self.code = int(code)


class BrokerSecretResponse(dict):
    """Dual dict + attribute response for `PEP-3` `broker_secret(key_name=...)`.

    Never serializes `_secret_value` inside dict items or `json.dumps(resp)`.
    """

    def __init__(
        self,
        *,
        ok: bool,
        decision: str,
        code: int | None,
        error_code: int | None,
        jsonrpc_code: int | None,
        error_name: str,
        reason: str,
        secret_ref: str = "",
        service: str = DEFAULT_KEYRING_SERVICE,
        secret_value: str | None = None,
    ) -> None:
        super().__init__(
            ok=bool(ok),
            decision=str(decision),
            code=code,
            error_code=error_code,
            jsonrpc_code=jsonrpc_code,
            error_name=str(error_name),
            reason=str(reason),
            secret_ref=str(secret_ref),
            service=str(service),
        )
        self._secret_value = secret_value

    @property
    def ok(self) -> bool:
        return bool(self["ok"])

    @property
    def allowed(self) -> bool:
        return bool(self["ok"])

    @property
    def decision(self) -> str:
        return str(self["decision"])

    @property
    def code(self) -> int | None:
        return self["code"]

    @property
    def error_code(self) -> int | None:
        return self["error_code"]

    @property
    def jsonrpc_code(self) -> int | None:
        return self["jsonrpc_code"]

    @property
    def error_name(self) -> str:
        return str(self["error_name"])

    @property
    def reason(self) -> str:
        return str(self["reason"])

    @property
    def secret_ref(self) -> str:
        return str(self["secret_ref"])

    @property
    def secret_value(self) -> str | None:
        return self._secret_value

    def __repr__(self) -> str:
        return (
            f"BrokerSecretResponse(ok={self.ok!r}, decision={self.decision!r}, "
            f"code={self.code!r}, error_name={self.error_name!r}, secret_ref={self.secret_ref!r})"
        )


def resolve_key_keep_vault(
    *,
    service: str = DEFAULT_KEYRING_SERVICE,
    vault: Any | None = None,
) -> Any | None:
    """Return provided vault or instantiate `key_keep.store.KeyringVault(service='code-puppy-v1')`."""
    if vault is not None:
        return vault

    key_keep_cls: Any = None
    try:
        from key_keep.store import KeyringVault

        key_keep_cls = KeyringVault
    except ImportError:
        ws_root = Path(__file__).resolve().parents[4]
        for kk_src in (ws_root / "tanukura-tools" / "key-keep" / "src", ws_root / "key-keep" / "src"):
            if kk_src.is_dir():
                if str(kk_src) not in sys.path:
                    sys.path.insert(0, str(kk_src))
                try:
                    from key_keep.store import KeyringVault

                    key_keep_cls = KeyringVault
                    break
                except ImportError:
                    key_keep_cls = None

    if key_keep_cls is not None:
        has_crypto = importlib.util.find_spec("cryptography") is not None
        return key_keep_cls(
            service=service,
            allow_env=False,
            require_vetted_aead=has_crypto,
        )
    return None


def _lookup_vault_secret(vault: Any | None, key_name: str, *, service: str = DEFAULT_KEYRING_SERVICE) -> str | None:
    if vault is not None:
        getter = getattr(vault, "get", None)
        if callable(getter):
            val = getter(key_name)
            return str(val) if val is not None else None
        lookup_fn = getattr(vault, "lookup", None)
        if callable(lookup_fn):
            res = lookup_fn(key_name)
            if res is not None and getattr(res, "found", False):
                return str(res.value)
            return None

    import keyring

    val = keyring.get_password(service, key_name)
    return str(val) if val is not None else None


def broker_secret_with_engine(
    engine: Any,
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
    """Enforce `PEP-3` via *engine* and fetch scoped secret from `key-keep` / `code-puppy-v1`.

    Supports both:
    - `broker_secret("KEY", ...)` / `broker_secret(key="KEY", ...)` -> `str` (raises on DENY)
    - `broker_secret(key_name="KEY", ...)` -> `BrokerSecretResponse` (zero secret bytes on DENY)
    """
    response_mode = key is None and key_name is not None
    secret_key = str(key_name if response_mode else key or "").strip()
    if not secret_key:
        raise ValueError("Secret key name must be non-empty")

    taint = coerce_taint_level(taint_level)
    decision = engine.evaluate(
        {
            "pep": "PEP-3",
            "cartridge_id": cartridge_id,
            "capability": "secret.broker",
            "operation": "broker_secret",
            "target_resource": f"keyring://{service}/{secret_key}",
            "taint_level": taint.value,
            "workflow_run_id": workflow_run_id,
            "secrets_requested": [secret_key],
            "is_write": False,
            "params": {"scope": secret_key, "service": service, "purpose": purpose},
        }
    )

    if not decision.allowed:
        err_code = int(decision.error_code or -32011)
        if response_mode:
            return BrokerSecretResponse(
                ok=False,
                decision="DENY",
                code=err_code,
                error_code=err_code,
                jsonrpc_code=err_code,
                error_name=decision.error_name or "BENTO_ERR_POLICY_FAIL_CLOSED",
                reason=decision.reason or "PEP-3 denied secret release",
                secret_ref="",
                service=service,
                secret_value=None,
            )
        raise PolicySecretError(
            f"[{err_code}] {decision.error_name}: {decision.reason}",
            code=err_code,
        )

    resolved_vault = resolve_key_keep_vault(service=service, vault=vault)
    secret_val = _lookup_vault_secret(resolved_vault, secret_key, service=service)

    if response_mode:
        if secret_val is None:
            return BrokerSecretResponse(
                ok=False,
                decision="DENY",
                code=-32010,
                error_code=-32010,
                jsonrpc_code=-32010,
                error_name="BENTO_ERR_POLICY_DENIED",
                reason=f"Secret {secret_key!r} not found in vault service {service!r}",
                secret_ref="",
                service=service,
                secret_value=None,
            )
        return BrokerSecretResponse(
            ok=True,
            decision="ALLOW",
            code=0,
            error_code=None,
            jsonrpc_code=None,
            error_name="",
            reason="allowed",
            secret_ref=f"keyring://{service}/{secret_key}",
            service=service,
            secret_value=secret_val,
        )

    if secret_val is None:
        raise KeyError(f"Secret {secret_key!r} not found in vault service {service!r}")
    return secret_val


def broker_secret(
    key: str | None = None,
    *,
    key_name: str | None = None,
    vault: Any | None = None,
    cartridge_id: str = "default",
    taint_level: Any = TaintLevel.TRUSTED_USER,
    workflow_run_id: str | None = None,
    bento_home: str | Path | None = None,
    service: str = DEFAULT_KEYRING_SERVICE,
    purpose: str = "",
) -> str | BrokerSecretResponse:
    """Module-level `PEP-3` helper creating a `PolicyEngine` for *bento_home*."""
    from tanukura_bento.policy.port import PolicyEngine

    engine = PolicyEngine(bento_home=bento_home, vault=vault)
    return broker_secret_with_engine(
        engine,
        key,
        key_name=key_name,
        vault=vault,
        cartridge_id=cartridge_id,
        taint_level=taint_level,
        workflow_run_id=workflow_run_id,
        service=service,
        purpose=purpose,
    )


__all__ = [
    "BrokerSecretResponse",
    "DEFAULT_KEYRING_SERVICE",
    "PolicySecretError",
    "broker_secret",
    "broker_secret_with_engine",
    "resolve_key_keep_vault",
]


def __getattr__(name: str) -> Any:
    if name in ("CelPolicyPort", "CELPolicyPort", "PolicyPort", "PolicyEngine"):
        from tanukura_bento.policy import port as _port

        return getattr(_port, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
