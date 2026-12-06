"""Unified `/t oauth` & `tanukura-hub oauth` bridge backed by `tanukura-tools/key-keep`.

Security invariant:
- Never prints, returns, or serializes raw OAuth `access_token` or `refresh_token` values.
- All HTTP / MCP / CLI status responses emit strictly redacted `OAuthTokenStatus` metadata.
- Human approval codes (RFC 8628) and consent URLs (RFC 7636) stream straight to `stderr` so
  interactive terminals see them immediately while `stdout` stays clean structured output.
"""

from __future__ import annotations

import io
import json
import os
import sys
from collections.abc import Sequence
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

OAUTH_SCHEMA_VERSION = "tanukura.oauth/v1"


def _resolve_key_keep_src() -> Path | None:
    """Locate `tanukura-tools/key-keep/src` (with legacy `key-keep/src` fallback)."""
    workspace_root = Path(__file__).resolve().parents[4]
    for candidate in (
        workspace_root / "tanukura-tools" / "key-keep" / "src",
        workspace_root / "key-keep" / "src",
    ):
        if candidate.is_dir():
            return candidate
    return None


def _import_key_keep_modules() -> tuple[Any, Any, Any]:
    """Import `(key_keep.oauth, key_keep.store, key_keep.cli)` lazily with zero hard circular deps."""
    kk_src = _resolve_key_keep_src()
    if kk_src is not None and str(kk_src) not in sys.path:
        sys.path.insert(0, str(kk_src))
    import key_keep.cli as kk_cli
    import key_keep.oauth as kk_oauth
    import key_keep.store as kk_store

    return kk_oauth, kk_store, kk_cli


def _build_scoped_vault(
    kk_store: Any,
    *,
    service: str | None = None,
    no_native: bool = False,
) -> Any:
    """Construct a `KeyringVault` respecting `BENTO_HOME` isolation when set."""
    os_dir: Path | None = None
    shared_dir: Path | None = None
    bento_home = os.environ.get("BENTO_HOME", "").strip()
    if bento_home:
        base = Path(bento_home).expanduser()
        os_dir = base / "kk_os"
        shared_dir = base / "kk_shared"
    return kk_store.KeyringVault(
        service=service or kk_store.DEFAULT_SERVICE,
        use_os_native=not no_native,
        os_secrets_dir=os_dir,
        shared_vault_dir=shared_dir,
    )


def list_oauth_providers() -> dict[str, Any]:
    """Return built-in OAuth 2.0 provider presets (`github`, `microsoft`, `google`, `cloudflare`, `linear`)."""
    try:
        kk_oauth, _, _ = _import_key_keep_modules()
    except ImportError as exc:
        return {"ok": False, "schema": OAUTH_SCHEMA_VERSION, "error": f"key-keep unavailable: {exc}", "providers": []}
    return {
        "ok": True,
        "schema": OAUTH_SCHEMA_VERSION,
        "providers": [spec.to_dict() for spec in kk_oauth.OAUTH_PROVIDERS.values()],
    }


def get_oauth_status(
    provider: str = "",
    *,
    service: str | None = None,
    no_native: bool = False,
) -> dict[str, Any]:
    """Return strictly redacted OAuth connection metadata (never includes raw tokens)."""
    try:
        kk_oauth, kk_store, _ = _import_key_keep_modules()
    except ImportError as exc:
        return {"ok": False, "schema": OAUTH_SCHEMA_VERSION, "error": f"key-keep unavailable: {exc}"}

    vault = _build_scoped_vault(kk_store, service=service, no_native=no_native)
    prov = (provider or "").strip()
    if prov:
        try:
            st = kk_oauth.oauth_status(prov, store=vault).to_dict()
        except ValueError as exc:
            return {"ok": False, "schema": OAUTH_SCHEMA_VERSION, "error": str(exc)}
        return {"schema": OAUTH_SCHEMA_VERSION, **st}

    conns = kk_oauth.list_oauth_connections(store=vault)
    return {
        "ok": True,
        "schema": OAUTH_SCHEMA_VERSION,
        "service": vault.service,
        "count": len(conns),
        "connections": conns,
    }


def _format_oauth_help() -> str:
    return "\n".join(
        [
            "狸 Tanukura · key-keep OAuth 2.0 (RFC 8628 Device Flow & RFC 7636 Loopback PKCE)",
            "  /t oauth providers [--json]                  List built-in OAuth 2.0 provider presets",
            "  /t oauth status [provider] [--json]          Inspect redacted OAuth vault connections (zero raw tokens)",
            "  /t oauth login <provider> --client-id <id>   Run human-approved Device Flow or Loopback PKCE into OS vault",
            "      [--flow auto|device|pkce] [--scopes s1 s2 ...] [--no-browser] [--no-clipboard] [--share]",
            "  /t oauth refresh <provider> [--json]         Silently refresh an existing OAuth connection",
            "  /t oauth logout <provider> [--json]          Remove a stored OAuth token bundle from the vault",
        ]
    )


def _format_providers_human(doc: dict[str, Any]) -> str:
    if not doc.get("ok"):
        return f"狸 OAuth error: {doc.get('error', 'unknown error')}"
    lines = ["狸 key-keep OAuth 2.0 Providers (RFC 8628 / RFC 7636):"]
    for p in doc.get("providers", []):
        scopes = ", ".join(p.get("default_scopes") or ()) or "(none)"
        lines.append(f"  - {p['id']:<10} ({p['default_flow']:<6})  {p['name']} · scopes: {scopes}")
    lines.append("  Tip: /t oauth login <provider> --client-id <id>  (or add --json for machine output)")
    return "\n".join(lines)


def _format_status_human(doc: dict[str, Any]) -> str:
    if not doc.get("ok"):
        return f"狸 OAuth error: {doc.get('error', 'unknown error')}"
    if "connections" in doc:
        conns = doc["connections"]
        if not conns:
            return (
                f"狸 key-keep OAuth Status (service={doc.get('service', 'key-keep')}): "
                "0 connected providers.\n"
                "  Run `/t oauth providers` to see presets or `/t oauth login <provider> --client-id <id>`."
            )
        lines = [f"狸 key-keep OAuth Status (service={doc.get('service', 'key-keep')}, {len(conns)} connected):"]
        for c in conns:
            state = "EXPIRED" if c.get("expired") else "ACTIVE"
            scopes = ",".join(c.get("scopes") or ()) or "-"
            ref = "refresh:yes" if c.get("has_refresh_token") else "refresh:no"
            lines.append(
                f"  - {c['provider']:<10} [{state}] flow={c.get('flow') or '-'} scopes={scopes} ({ref})"
            )
        return "\n".join(lines)

    # Single-provider status
    prov = doc.get("provider", "?")
    if not doc.get("present"):
        return f"狸 key-keep OAuth [{prov}]: not connected. Run `/t oauth login {prov} --client-id <id>`."
    state = "EXPIRED" if doc.get("expired") else "ACTIVE"
    scopes = ", ".join(doc.get("scopes") or ()) or "(none)"
    return (
        f"狸 key-keep OAuth [{prov}]: {state} · flow={doc.get('flow') or '-'} · "
        f"scopes={scopes} · refresh={'yes' if doc.get('has_refresh_token') else 'no'} · "
        f"backend={doc.get('storage_backend') or 'vault'}"
    )


def handle_oauth_subcommand(args: Sequence[str]) -> str:
    """Dispatch `/t oauth ...` and `tanukura-hub oauth ...` cleanly to `key-keep`."""
    tokens = list(args)
    want_json = False
    cleaned: list[str] = []
    # Extract `--json` anywhere; hoist global key-keep CLI flags (`--service`, `--no-native`, etc.)
    global_flags: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--json":
            want_json = True
            i += 1
            continue
        if tok in ("--no-native", "--allow-env", "--allow-master-key-file", "--require-vetted-aead"):
            global_flags.append(tok)
            i += 1
            continue
        if tok == "--service" and i + 1 < len(tokens):
            global_flags.extend([tok, tokens[i + 1]])
            i += 2
            continue
        cleaned.append(tok)
        i += 1

    if not cleaned or cleaned[0].lower() in ("help", "-h", "--help"):
        return _format_oauth_help()

    action = cleaned[0].lower()
    if action not in ("providers", "status", "login", "refresh", "logout"):
        return f"狸 Unknown `/t oauth` action {cleaned[0]!r}.\n{_format_oauth_help()}"

    try:
        _, _, kk_cli = _import_key_keep_modules()
    except ImportError as exc:
        err = {"ok": False, "schema": OAUTH_SCHEMA_VERSION, "error": f"key-keep unavailable: {exc}"}
        return json.dumps(err, indent=2) if want_json else f"狸 key-keep unavailable: {exc}"

    cli_argv = [*global_flags, "oauth", action, *cleaned[1:]]
    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            rc = kk_cli.main(cli_argv)
    except SystemExit as exc:
        # argparse error / --help
        out_txt = buf.getvalue().strip()
        if out_txt:
            return out_txt
        code = exc.code if isinstance(exc.code, int) else 1
        err = {"ok": False, "schema": OAUTH_SCHEMA_VERSION, "error": f"Invalid arguments (exit {code})"}
        return json.dumps(err, indent=2) if want_json else f"狸 Invalid `/t oauth {action}` arguments.\n{_format_oauth_help()}"

    raw_out = buf.getvalue().strip()
    parsed: dict[str, Any] | None = None
    if raw_out:
        try:
            obj = json.loads(raw_out)
            if isinstance(obj, dict):
                parsed = {"schema": OAUTH_SCHEMA_VERSION, **obj}
        except ValueError:
            parsed = None

    if want_json:
        if parsed is not None:
            return json.dumps(parsed, indent=2)
        return json.dumps({"ok": rc == 0, "schema": OAUTH_SCHEMA_VERSION, "output": raw_out}, indent=2)

    if parsed is None:
        return raw_out or (f"狸 `/t oauth {action}` completed (exit {rc}).")
    if action == "providers":
        return _format_providers_human(parsed)
    if action == "status":
        return _format_status_human(parsed)
    if action in ("login", "refresh"):
        return _format_status_human(parsed)
    if action == "logout":
        prov = parsed.get("provider", cleaned[1] if len(cleaned) > 1 else "?")
        if parsed.get("ok"):
            return f"狸 key-keep OAuth [{prov}]: logged out (token removed from vault)."
        return f"狸 key-keep OAuth [{prov}]: no stored OAuth token to remove."
    return json.dumps(parsed, indent=2)


__all__ = [
    "OAUTH_SCHEMA_VERSION",
    "get_oauth_status",
    "handle_oauth_subcommand",
    "list_oauth_providers",
]
