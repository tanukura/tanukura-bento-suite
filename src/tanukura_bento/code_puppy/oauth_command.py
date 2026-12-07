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
    """Return built-in + saved custom discovered OAuth 2.0 providers, categories & non-OAuth notes."""
    try:
        kk_oauth, _, _ = _import_key_keep_modules()
    except ImportError as exc:
        return {"ok": False, "schema": OAUTH_SCHEMA_VERSION, "error": f"key-keep unavailable: {exc}", "providers": []}
    providers: list[dict[str, Any]] = []
    seen: set[str] = set()
    for pid in sorted(kk_oauth.OAUTH_PROVIDERS.keys()):
        spec = kk_oauth.OAUTH_PROVIDERS[pid]
        entry = spec.to_dict()
        entry["profile"] = kk_oauth.get_oauth_profile(pid)
        providers.append(entry)
        seen.add(pid)
    # Include any custom providers saved via `/t oauth discover <domain> --save`
    saved_profiles = kk_oauth.load_oauth_profiles()
    for pid in sorted(saved_profiles.keys()):
        if pid in seen:
            continue
        raw = saved_profiles[pid]
        if not (raw.get("token_url") or raw.get("authorization_url") or raw.get("device_authorization_url")):
            continue
        prof = kk_oauth.get_oauth_profile(pid)
        avail = raw.get("available_scopes") if isinstance(raw.get("available_scopes"), list) else []
        providers.append(
            {
                "id": pid,
                "name": str(raw.get("name") or pid),
                "category": str(raw.get("category") or "custom"),
                "default_flow": prof["flow"] if prof["flow"] in ("device", "pkce") else "pkce",
                "device_authorization_url": prof["device_authorization_url"],
                "authorization_url": prof["authorization_url"],
                "token_url": prof["token_url"],
                "default_scopes": list(prof["scopes"]),
                "available_scopes": avail,
                "docs_url": str(raw.get("discovered_from") or ""),
                "notes": str(raw.get("notes") or "Custom / discovered OAuth 2.0 provider."),
                "profile": prof,
            }
        )
    providers.sort(key=lambda item: str(item["id"]).lower())
    return {
        "ok": True,
        "schema": OAUTH_SCHEMA_VERSION,
        "categories": list(getattr(kk_oauth, "OAUTH_PROVIDER_CATEGORIES", ())),
        "providers": providers,
        "non_oauth_platforms": list(getattr(kk_oauth, "NON_OAUTH_PLATFORMS", ())),
    }


def discover_oauth_endpoint(
    domain_or_url: str,
    *,
    provider_id: str = "",
    save: bool = False,
    allow_localhost: bool = False,
) -> dict[str, Any]:
    """Auto-discover OAuth 2.0 / OIDC endpoints & scopes via `.well-known` (RFC 8414 / OIDC / RFC 9728)."""
    try:
        kk_oauth, _, _ = _import_key_keep_modules()
    except ImportError as exc:
        return {"ok": False, "schema": OAUTH_SCHEMA_VERSION, "error": f"key-keep unavailable: {exc}"}
    try:
        res = kk_oauth.discover_oauth_provider(
            domain_or_url,
            provider_id=provider_id,
            save=save,
            allow_localhost=allow_localhost,
        )
    except (ValueError, kk_oauth.OAuthError) as exc:
        return {"ok": False, "schema": OAUTH_SCHEMA_VERSION, "error": str(exc)}
    return {"schema": OAUTH_SCHEMA_VERSION, **res}


def get_oauth_provider_config(provider: str) -> dict[str, Any]:
    """Return effective non-secret OAuth profile (`scopes`, public `client_id`, `flow`) for `provider`."""
    try:
        kk_oauth, _, _ = _import_key_keep_modules()
    except ImportError as exc:
        return {"ok": False, "schema": OAUTH_SCHEMA_VERSION, "error": f"key-keep unavailable: {exc}"}
    try:
        profile = kk_oauth.get_oauth_profile(provider)
    except ValueError as exc:
        return {"ok": False, "schema": OAUTH_SCHEMA_VERSION, "error": str(exc)}
    preset = kk_oauth.OAUTH_PROVIDERS.get(profile["provider"])
    return {
        "ok": True,
        "schema": OAUTH_SCHEMA_VERSION,
        "profile": profile,
        "available_scopes": [s.to_dict() for s in preset.available_scopes] if preset is not None else [],
    }


def update_oauth_provider_config(
    provider: str,
    *,
    scopes: Sequence[str] | None = None,
    client_id: str | None = None,
    flow: str | None = None,
    authorization_url: str | None = None,
    token_url: str | None = None,
    device_authorization_url: str | None = None,
) -> dict[str, Any]:
    """Save non-secret OAuth preferences (`scopes`, public `client_id`, `flow`) for `provider`."""
    try:
        kk_oauth, _, _ = _import_key_keep_modules()
    except ImportError as exc:
        return {"ok": False, "schema": OAUTH_SCHEMA_VERSION, "error": f"key-keep unavailable: {exc}"}
    try:
        profile = kk_oauth.save_oauth_profile(
            provider,
            scopes=scopes,
            client_id=client_id,
            flow=flow,
            authorization_url=authorization_url,
            token_url=token_url,
            device_authorization_url=device_authorization_url,
        )
    except (ValueError, kk_oauth.OAuthError) as exc:
        return {"ok": False, "schema": OAUTH_SCHEMA_VERSION, "error": str(exc)}
    return {"ok": True, "schema": OAUTH_SCHEMA_VERSION, "profile": profile}


def reset_oauth_provider_config(provider: str) -> dict[str, Any]:
    """Reset saved OAuth preferences for `provider` back to least-privilege defaults."""
    try:
        kk_oauth, _, _ = _import_key_keep_modules()
    except ImportError as exc:
        return {"ok": False, "schema": OAUTH_SCHEMA_VERSION, "error": f"key-keep unavailable: {exc}"}
    try:
        profile = kk_oauth.reset_oauth_profile(provider)
    except ValueError as exc:
        return {"ok": False, "schema": OAUTH_SCHEMA_VERSION, "error": str(exc)}
    return {"ok": True, "schema": OAUTH_SCHEMA_VERSION, "profile": profile}


def refresh_oauth_provider(provider: str, *, service: str | None = None, no_native: bool = False) -> dict[str, Any]:
    """Silently refresh a stored OAuth token bundle and return redacted status metadata."""
    try:
        kk_oauth, kk_store, _ = _import_key_keep_modules()
    except ImportError as exc:
        return {"ok": False, "schema": OAUTH_SCHEMA_VERSION, "error": f"key-keep unavailable: {exc}"}
    vault = _build_scoped_vault(kk_store, service=service, no_native=no_native)
    try:
        st = kk_oauth.refresh_oauth_token(provider, store=vault).to_dict()
    except (ValueError, kk_oauth.OAuthError) as exc:
        return {"ok": False, "schema": OAUTH_SCHEMA_VERSION, "error": str(exc)}
    return {"schema": OAUTH_SCHEMA_VERSION, **st}


def logout_oauth_provider(provider: str, *, service: str | None = None, no_native: bool = False) -> dict[str, Any]:
    """Delete a stored OAuth token bundle from `KeyringVault`."""
    try:
        kk_oauth, kk_store, _ = _import_key_keep_modules()
    except ImportError as exc:
        return {"ok": False, "schema": OAUTH_SCHEMA_VERSION, "error": f"key-keep unavailable: {exc}"}
    vault = _build_scoped_vault(kk_store, service=service, no_native=no_native)
    try:
        removed = kk_oauth.delete_oauth_token(provider, store=vault)
    except ValueError as exc:
        return {"ok": False, "schema": OAUTH_SCHEMA_VERSION, "error": str(exc)}
    return {"ok": removed, "schema": OAUTH_SCHEMA_VERSION, "provider": provider.strip().lower(), "removed": removed}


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
            "  /t oauth discover <domain|url> [--id <slug>] [--save] [--json]  Auto-discover .well-known OAuth/OIDC endpoints & scopes",
            "  /t oauth login <provider> [--client-id <id>] Run human-approved Device Flow or PKCE (uses saved profile)",
            "      [--flow auto|device|pkce] [--scopes s1 s2 ...] [--no-browser] [--no-clipboard] [--share]",
            "  /t oauth logout <provider> [--json]          Remove a stored OAuth token bundle from the vault",
            "  /t oauth providers [--json]                  List built-in & discovered OAuth 2.0 provider presets",
            "  /t oauth refresh <provider> [--json]         Silently refresh an existing OAuth connection",
            "  /t oauth scopes <provider> [s1 s2 ... | --client-id <id> | --reset]  View or save provider scopes & client_id",
            "  /t oauth status [provider] [--json]          Inspect redacted OAuth vault connections (zero raw tokens)",
        ]
    )


def _format_providers_human(doc: dict[str, Any]) -> str:
    if not doc.get("ok"):
        return f"狸 OAuth error: {doc.get('error', 'unknown error')}"
    lines = ["狸 key-keep OAuth 2.0 Providers (RFC 8628 / RFC 7636):"]
    for p in doc.get("providers", []):
        prof = p.get("profile") if isinstance(p.get("profile"), dict) else {}
        eff_scopes = prof.get("scopes") if isinstance(prof.get("scopes"), list) else (p.get("default_scopes") or ())
        scopes = ", ".join(eff_scopes) or "(none)"
        tag = f"[{p.get('category', 'dev-ai')}]"
        custom_mark = " *" if prof.get("customized") else ""
        lines.append(f"  - {p['id']:<12} {tag:<17} ({p['default_flow']:<6})  {p['name']}{custom_mark} · scopes: {scopes}")
    lines.append("  Tip: `/t oauth scopes <provider> <s1> <s2>` to customize scopes, or configure visually in Bento Web Hub (:8760 -> OAuth & Scopes)")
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
    if action not in ("discover", "login", "logout", "providers", "refresh", "scopes", "status"):
        return f"狸 Unknown `/t oauth` action {cleaned[0]!r}.\n{_format_oauth_help()}"

    if action == "discover":
        rest = cleaned[1:]
        if not rest:
            return "Usage: /t oauth discover <domain|url> [--id <slug>] [--save] [--json]"
        target = rest[0]
        prov_id = ""
        do_save = False
        allow_loc = False
        j = 1
        while j < len(rest):
            t = rest[j]
            if t == "--save":
                do_save = True
                j += 1
                continue
            if t == "--allow-localhost":
                allow_loc = True
                j += 1
                continue
            if t == "--id" and j + 1 < len(rest):
                prov_id = rest[j + 1]
                j += 2
                continue
            j += 1
        res = discover_oauth_endpoint(target, provider_id=prov_id, save=do_save, allow_localhost=allow_loc)
        if want_json:
            return json.dumps(res, indent=2)
        if not res.get("ok"):
            return f"狸 OAuth discover error: {res.get('error')}"
        scopes_str = ", ".join(res.get("scopes_supported") or ()) or "(none advertised)"
        lines = [
            f"狸 Discovered OAuth 2.0 Provider [{res['provider_id']}] via {res['discovered_from']}:",
            f"  Issuer:       {res['issuer']}",
            f"  Auth URL:     {res['authorization_url'] or '(none)'}",
            f"  Token URL:    {res['token_url'] or '(none)'}",
            f"  Device URL:   {res['device_authorization_url'] or '(none)'}",
            f"  Flow / PKCE:  {res['recommended_flow']} · PKCE S256={'yes' if res.get('supports_pkce_s256') else 'no'} · Device={'yes' if res.get('supports_device_flow') else 'no'}",
            f"  Scopes ({len(res.get('scopes_supported') or [])}): {scopes_str[:220]}",
            f"  Saved:        {'YES (ready in /t oauth providers & Web Hub GUI)' if res.get('saved') else 'no (re-run with --save to add)'}",
        ]
        for syn in res.get("synergies") or []:
            lines.append(f"  Synergy:      {syn}")
        return "\n".join(lines)

    if action == "providers":
        doc = list_oauth_providers()
        return json.dumps(doc, indent=2) if want_json else _format_providers_human(doc)

    if action == "scopes":
        rest = cleaned[1:]
        if not rest:
            return "Usage: /t oauth scopes <provider> [scope1 scope2 ...] [--client-id <id>] [--flow auto|device|pkce] [--reset] [--json]"
        prov = rest[0]
        tail = rest[1:]
        if "--reset" in tail:
            res = reset_oauth_provider_config(prov)
            if want_json:
                return json.dumps(res, indent=2)
            if not res.get("ok"):
                return f"狸 OAuth scopes error: {res.get('error')}"
            prof = res["profile"]
            return f"狸 OAuth [{prof['provider']}]: reset to least-privilege defaults ({', '.join(prof['scopes']) or 'none'})."
        if not tail:
            res = get_oauth_provider_config(prov)
            if want_json:
                return json.dumps(res, indent=2)
            if not res.get("ok"):
                return f"狸 OAuth scopes error: {res.get('error')}"
            prof = res["profile"]
            lines = [
                f"狸 OAuth Profile [{prof['provider']}]: flow={prof['flow']} · client_id={prof['client_id'] or '(not set)'}",
                f"  Active scopes: {', '.join(prof['scopes']) or '(none)'}",
            ]
            avail = res.get("available_scopes") or []
            if avail:
                lines.append("  Available scope presets:")
                for opt in avail:
                    mark = "[x]" if opt["scope"] in prof["scopes"] else "[ ]"
                    lines.append(f"    {mark} {opt['scope']:<34} ({opt['access']:<8})  {opt['description']}")
            lines.append(f"  Update: /t oauth scopes {prof['provider']} <scope1> <scope2> [--client-id <id>]")
            return "\n".join(lines)
        new_scopes: list[str] = []
        new_client_id: str | None = None
        new_flow: str | None = None
        j = 0
        while j < len(tail):
            t = tail[j]
            if t == "--client-id" and j + 1 < len(tail):
                new_client_id = tail[j + 1]
                j += 2
                continue
            if t == "--flow" and j + 1 < len(tail):
                new_flow = tail[j + 1]
                j += 2
                continue
            if not t.startswith("--"):
                new_scopes.append(t)
            j += 1
        res = update_oauth_provider_config(
            prov,
            scopes=new_scopes if new_scopes else None,
            client_id=new_client_id,
            flow=new_flow,
        )
        if want_json:
            return json.dumps(res, indent=2)
        if not res.get("ok"):
            return f"狸 OAuth scopes error: {res.get('error')}"
        prof = res["profile"]
        return (
            f"狸 Saved OAuth profile [{prof['provider']}]: flow={prof['flow']} · "
            f"client_id={prof['client_id'] or '(not set)'} · scopes={', '.join(prof['scopes']) or '(none)'}"
        )

    try:
        kk_oauth, _, kk_cli = _import_key_keep_modules()
    except ImportError as exc:
        err = {"ok": False, "schema": OAUTH_SCHEMA_VERSION, "error": f"key-keep unavailable: {exc}"}
        return json.dumps(err, indent=2) if want_json else f"狸 key-keep unavailable: {exc}"

    forward_args = list(cleaned[1:])
    if action == "login" and forward_args and not forward_args[0].startswith("-"):
        # Auto-inject saved non-secret profile (`client_id`, `scopes`, `flow`) when not overridden on CLI.
        try:
            saved_prof = kk_oauth.get_oauth_profile(forward_args[0])
            if saved_prof.get("client_id") and "--client-id" not in forward_args:
                forward_args.extend(["--client-id", saved_prof["client_id"]])
            if saved_prof.get("scopes") and "--scopes" not in forward_args:
                forward_args.extend(["--scopes", *saved_prof["scopes"]])
            if saved_prof.get("flow") and "--flow" not in forward_args:
                forward_args.extend(["--flow", saved_prof["flow"]])
            if forward_args[0].lower() not in kk_oauth.OAUTH_PROVIDERS:
                if saved_prof.get("authorization_url") and "--auth-url" not in forward_args:
                    forward_args.extend(["--auth-url", saved_prof["authorization_url"]])
                if saved_prof.get("token_url") and "--token-url" not in forward_args:
                    forward_args.extend(["--token-url", saved_prof["token_url"]])
                if saved_prof.get("device_authorization_url") and "--device-url" not in forward_args:
                    forward_args.extend(["--device-url", saved_prof["device_authorization_url"]])
        except ValueError:
            pass

    cli_argv = [*global_flags, "oauth", action, *forward_args]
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
    "discover_oauth_endpoint",
    "get_oauth_provider_config",
    "get_oauth_status",
    "handle_oauth_subcommand",
    "list_oauth_providers",
    "logout_oauth_provider",
    "refresh_oauth_provider",
    "reset_oauth_provider_config",
    "update_oauth_provider_config",
]
