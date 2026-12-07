"""End-to-end dogfood smoke test for `/t oauth`, `bento oauth`, Hub HTTP, MCP, and `tanukura-tui`."""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import sys
import threading
import urllib.parse
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Self

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from tanukura_bento import BentoMCPDispatcher
from tanukura_bento.cli import app as bento_app
from tanukura_bento.code_puppy import (
    OAUTH_SCHEMA_VERSION,
    TanukuraCompleter,
    get_oauth_status,
    handle_tanukura_command,
    list_oauth_providers,
)
from tanukura_bento.hub_api import create_hub_app


class _DogfoodOAuthAndApiServer:
    """Loopback OAuth 2.0 Authorization Server (RFC 8628 + RFC 7636) + protected `/api/me` resource."""

    def __init__(self) -> None:
        self.device_polls = 0
        self.refresh_calls = 0
        self.valid_tokens: set[str] = set()
        self.last_pkce_challenge = ""
        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                del format, args

            def _send_json(self, code: int, body: dict) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if self.path == "/api/me":
                    auth = self.headers.get("Authorization", "")
                    token = auth.removeprefix("Bearer ").strip() if auth.startswith("Bearer ") else ""
                    if token in parent.valid_tokens:
                        self._send_json(200, {"ok": True, "login": "tanukura-agent", "via": "key-keep-oauth"})
                    else:
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode("utf-8")
                form = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}

                if self.path == "/device/code":
                    self._send_json(
                        200,
                        {
                            "device_code": "dogfood-dev-code-001",
                            "user_code": "TNKR-8628",
                            "verification_uri": f"http://127.0.0.1:{parent.port}/device",
                            "expires_in": 300,
                            "interval": 1,
                        },
                    )
                    return

                if self.path == "/token":
                    gt = form.get("grant_type")
                    if gt == "urn:ietf:params:oauth:grant-type:device_code":
                        parent.device_polls += 1
                        tok = "dogfood_secret_device_tok_v1"
                        parent.valid_tokens.add(tok)
                        self._send_json(
                            200,
                            {
                                "access_token": tok,
                                "refresh_token": "dogfood_secret_refresh_v1",
                                "token_type": "Bearer",
                                "scope": "read:user repo",
                                "expires_in": 3600,
                            },
                        )
                        return

                    if gt == "authorization_code":
                        verifier = form.get("code_verifier", "")
                        calc = (
                            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
                            .rstrip(b"=")
                            .decode("ascii")
                        )
                        if calc != parent.last_pkce_challenge:
                            self._send_json(400, {"error": "invalid_grant", "error_description": "pkce mismatch"})
                            return
                        tok = "dogfood_secret_pkce_tok_v1"
                        parent.valid_tokens.add(tok)
                        self._send_json(
                            200,
                            {
                                "access_token": tok,
                                "refresh_token": "dogfood_secret_pkce_refresh_v1",
                                "token_type": "Bearer",
                                "scope": "openid email",
                                "expires_in": 3600,
                            },
                        )
                        return

                    if gt == "refresh_token":
                        parent.refresh_calls += 1
                        tok = f"dogfood_secret_refreshed_v{parent.refresh_calls}"
                        parent.valid_tokens.add(tok)
                        self._send_json(
                            200,
                            {
                                "access_token": tok,
                                "token_type": "Bearer",
                                "expires_in": 7200,
                            },
                        )
                        return

                self._send_json(404, {"error": "not_found"})

        self._server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3.0)


def _complete(text: str) -> list[str]:
    comp = TanukuraCompleter()
    doc = SimpleNamespace(text_before_cursor=text)
    return [c.text for c in comp.get_completions(doc, None)]


def test_slash_oauth_completer_and_bento_cli_entrypoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`/t oauth` tab completion, `/t help`, and `bento oauth` CLI all expose key-keep OAuth."""
    monkeypatch.setenv("BENTO_HOME", str(tmp_path / "bento_home"))
    monkeypatch.setenv("KEY_KEEP_MASTER_KEY", "smoke-master-key")

    assert "oauth" in _complete("/t oa")
    acts = _complete("/t oauth ")
    assert acts == ["discover", "login", "logout", "providers", "refresh", "scopes", "status"]
    provs = _complete("/t oauth login gi")
    assert provs == ["github", "gitlab"]
    assert "stripe" in _complete("/t oauth scopes st")
    assert "huggingface" in _complete("/t oauth scopes hu")

    help_txt = handle_tanukura_command(["help"], puppy_home=tmp_path / ".puppy")
    assert "/t oauth" in help_txt

    runner = CliRunner()
    res = runner.invoke(bento_app, ["oauth", "providers", "--json"])
    assert res.exit_code == 0, res.output
    doc = json.loads(res.output)
    assert doc["ok"] is True
    assert doc["schema"] == OAUTH_SCHEMA_VERSION
    assert any(p["id"] == "github" for p in doc["providers"])


def test_live_dogfood_oauth_device_pkce_http_mcp_and_protected_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Full smoke test: `/t oauth login` (Device + PKCE) -> vault -> `/api/me` -> Hub HTTP -> MCP -> refresh -> logout."""
    bento_home = tmp_path / "bento_home"
    puppy_home = tmp_path / ".code_puppy"
    monkeypatch.setenv("BENTO_HOME", str(bento_home))
    monkeypatch.setenv("KEY_KEEP_MASTER_KEY", "dogfood-smoke-master-key")

    with _DogfoodOAuthAndApiServer() as srv:
        # 1. `/t oauth login github` (RFC 8628 Device Flow)
        login_raw = handle_tanukura_command(
            [
                "oauth",
                "login",
                "github",
                "--client-id",
                "dogfood-gh-client",
                "--flow",
                "device",
                "--scopes",
                "read:user",
                "repo",
                "--device-url",
                f"http://127.0.0.1:{srv.port}/device/code",
                "--token-url",
                f"http://127.0.0.1:{srv.port}/token",
                "--no-browser",
                "--no-clipboard",
                "--no-native",
                "--allow-localhost",
                "--json",
            ],
            puppy_home=puppy_home,
        )
        captured = capsys.readouterr()
        # User-facing one-time code streamed cleanly to stderr; raw secrets NEVER appear anywhere!
        assert "TNKR-8628" in captured.err
        assert "dogfood_secret_device_tok_v1" not in captured.err
        assert "dogfood_secret_device_tok_v1" not in login_raw
        assert "dogfood_secret_refresh_v1" not in login_raw

        login_doc = json.loads(login_raw)
        assert login_doc["ok"] is True
        assert login_doc["present"] is True
        assert login_doc["provider"] == "github"
        assert login_doc["flow"] == "device"
        assert login_doc["has_refresh_token"] is True

        # 2. Prove downstream tool can fetch the token strictly in-process from KeyringVault and call `/api/me`
        kk_src = Path(__file__).resolve().parents[2] / "tanukura-tools" / "key-keep" / "src"
        if str(kk_src) not in sys.path:
            sys.path.insert(0, str(kk_src))
        from key_keep import KeyringVault, get_valid_oauth_token

        vault = KeyringVault(
            use_os_native=False,
            os_secrets_dir=bento_home / "kk_os",
            shared_vault_dir=bento_home / "kk_shared",
        )
        live_tok = get_valid_oauth_token("github", store=vault, auto_refresh=False)
        req = urllib.request.Request(
            f"http://127.0.0.1:{srv.port}/api/me",
            headers={"Authorization": f"Bearer {live_tok}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            me = json.loads(resp.read().decode("utf-8"))
        assert me["ok"] is True
        assert me["login"] == "tanukura-agent"

        # 3. `/t oauth status` (human + JSON)
        st_human = handle_tanukura_command(["oauth", "status", "--no-native"], puppy_home=puppy_home)
        assert "github" in st_human and "ACTIVE" in st_human
        assert "dogfood_secret_device_tok_v1" not in st_human

        # 4. Hub HTTP API (`/api/hub/oauth/...`) — read-only & strictly redacted
        monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))
        monkeypatch.delenv("BENTO_TOKEN", raising=False)
        app = create_hub_app(register_bento=False)
        client = TestClient(app, base_url="http://127.0.0.1:8760")
        r_prov = client.get("/api/hub/oauth/providers")
        assert r_prov.status_code == 200
        assert r_prov.json()["ok"] is True

        r_all = client.get("/api/hub/oauth/status")
        assert r_all.status_code == 200
        assert "dogfood_secret_device_tok_v1" not in r_all.text

        r_gh = client.get("/api/hub/oauth/status/github")
        assert r_gh.status_code == 200
        assert "dogfood_secret_device_tok_v1" not in r_gh.text

        # 5. MCP Dispatcher (`tanukura_bento_loadout` + `bento://oauth/*` resources, zero extra tools!)
        from tanukura_bento.code_puppy import apply_loadout_preset

        apply_loadout_preset("minimal", puppy_home=puppy_home, reload_agent=False)
        dispatcher = BentoMCPDispatcher(puppy_home=puppy_home)
        assert len(dispatcher.list_mcp_tools()) == 15  # 1 meta tool + 14 minimal tools (unchanged!)
        mcp_prov, _ = dispatcher.call_mcp_tool("tanukura_bento_loadout", {"action": "oauth_providers"})
        assert mcp_prov["isError"] is False
        assert "github" in mcp_prov["content"][0]["text"]

        mcp_st, _ = dispatcher.call_mcp_tool("tanukura_bento_loadout", {"action": "oauth_status"})
        assert mcp_st["isError"] is False
        assert "dogfood_secret_device_tok_v1" not in mcp_st["content"][0]["text"]

        mcp_res = dispatcher.read_mcp_resource("bento://oauth/status")
        assert "dogfood_secret_device_tok_v1" not in mcp_res["contents"][0]["text"]
        assert any(r["uri"] == "bento://oauth/status" for r in dispatcher.list_mcp_resources())

        # 6. Silent refresh + verify refreshed token authenticates against `/api/me`
        ref_raw = handle_tanukura_command(
            ["oauth", "refresh", "github", "--no-native", "--allow-localhost", "--json"],
            puppy_home=puppy_home,
        )
        assert "dogfood_secret_refreshed_v1" not in ref_raw
        assert json.loads(ref_raw)["ok"] is True
        refreshed_tok = get_valid_oauth_token("github", store=vault, auto_refresh=False)
        assert refreshed_tok == "dogfood_secret_refreshed_v1"

        # 7. Logout removes credential cleanly
        out_raw = handle_tanukura_command(["oauth", "logout", "github", "--no-native", "--json"], puppy_home=puppy_home)
        assert json.loads(out_raw)["ok"] is True
        assert get_oauth_status("github", no_native=True)["present"] is False
        assert list_oauth_providers()["ok"] is True


def test_tui_system_bento_renders_oauth_pill() -> None:
    """`tanukura_tui` System & Storage Bento displays `oauth:<N>` alongside `/sandbox` and `map`."""
    from tanukura_tui.compute import ComputePanel, ComputeSample

    sample = ComputeSample(sandbox_ready=True, repo_map_rust=True, repo_map_cached=3, oauth_connected=2)
    panel = ComputePanel()
    panel.push(sample)
    rendered = "\n".join(panel.render(120, 90))
    assert "oauth:2" in rendered


def test_oauth_business_finance_providers_and_scope_configurator_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expanded OAuth 2.0 providers (finance/business/dev/gaming/mobile) + `/t oauth scopes` + Hub GUI API round-trip."""
    monkeypatch.setenv("BENTO_HOME", str(tmp_path / "bento_home"))
    monkeypatch.setenv("KEY_KEEP_MASTER_KEY", "scope-config-test-key")
    monkeypatch.delenv("TANUKURA_BENTO_TOKEN", raising=False)

    # 1. Provider catalog includes requested finance, AI, gaming & identity providers + honest non-OAuth guidance
    doc = list_oauth_providers()
    assert doc["ok"] is True
    ids = {p["id"] for p in doc["providers"]}
    for expected in (
        "apple",
        "battlenet",
        "discord",
        "epic",
        "github",
        "google",
        "huggingface",
        "quickbooks",
        "ramp",
        "slack",
        "stripe",
        "truelayer",
        "xero",
    ):
        assert expected in ids
    non_ids = {p["id"] for p in doc["non_oauth_platforms"]}
    assert {"steam", "us-banks-plaid", "icloud-personal", "shopify"}.issubset(non_ids)

    # 2. `/t oauth scopes stripe` customizes & resets scopes cleanly
    saved_txt = handle_tanukura_command(
        ["oauth", "scopes", "stripe", "read_only", "read_write", "--client-id", "ca_test_123", "--json"],
        puppy_home=tmp_path / ".puppy",
    )
    saved = json.loads(saved_txt)
    assert saved["ok"] is True
    assert saved["profile"]["scopes"] == ["read_only", "read_write"]
    assert saved["profile"]["client_id"] == "ca_test_123"
    assert saved["profile"]["customized"] is True

    # 3. Bento Web Hub HTTP API (`GET/POST/DELETE /api/hub/oauth/config/{provider}`) mirrors `/t oauth scopes`
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(tmp_path / "bento_home"))
    monkeypatch.setenv("BENTO_TOKEN", "test-bento-cap-token-0123456789abcdef")
    app = create_hub_app(register_bento=False)
    client = TestClient(app, base_url="http://127.0.0.1:8760")
    r_get = client.get("/api/hub/oauth/config/stripe")
    assert r_get.status_code == 200
    assert r_get.json()["profile"]["scopes"] == ["read_only", "read_write"]
    assert len(r_get.json()["available_scopes"]) >= 2

    auth_hdr = {"X-Bento-Token": "test-bento-cap-token-0123456789abcdef"}

    # Unauthenticated mutation is blocked by AP-SEC-002 `require_bento_token`
    r_unauth = client.post("/api/hub/oauth/config/huggingface", json={"scopes": ["openid"]})
    assert r_unauth.status_code in (401, 403)

    r_post = client.post(
        "/api/hub/oauth/config/huggingface",
        headers=auth_hdr,
        json={"scopes": ["openid", "profile", "read-repos", "write-repos"], "client_id": "hf_app_42", "flow": "pkce"},
    )
    assert r_post.status_code == 200
    assert r_post.json()["profile"]["scopes"] == ["openid", "profile", "read-repos", "write-repos"]
    assert r_post.json()["profile"]["client_id"] == "hf_app_42"

    r_reset = client.delete("/api/hub/oauth/config/stripe", headers=auth_hdr)
    assert r_reset.status_code == 200
    assert r_reset.json()["profile"]["scopes"] == ["read_only"]
    assert r_reset.json()["profile"]["customized"] is False


def test_oauth_discover_rfc8414_rfc9728_mcp_and_synergy_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`.well-known` OAuth discovery (OIDC + RFC 9728) works end-to-end across CLI, Hub HTTP, and MCP, plus synergy_check."""
    monkeypatch.setenv("BENTO_HOME", str(tmp_path / "bento_home"))
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(tmp_path / "bento_home"))
    monkeypatch.setenv("BENTO_TOKEN", "discover-test-cap-token-0123456789")

    class _WellKnownServer:
        def __init__(self) -> None:
            outer = self

            class _Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                    return

                def do_GET(self) -> None:  # noqa: N802
                    base = f"http://127.0.0.1:{outer.port}"
                    if self.path == "/.well-known/oauth-protected-resource":
                        body = json.dumps(
                            {
                                "resource": base,
                                "authorization_servers": [f"{base}/authz"],
                                "scopes_supported": ["openid", "profile", "ledger:read", "ledger:write"],
                            }
                        ).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    if self.path == "/authz/.well-known/openid-configuration":
                        body = json.dumps(
                            {
                                "issuer": f"{base}/authz",
                                "authorization_endpoint": f"{base}/authz/authorize",
                                "token_endpoint": f"{base}/authz/token",
                                "device_authorization_endpoint": f"{base}/authz/device",
                                "code_challenge_methods_supported": ["S256"],
                                "grant_types_supported": ["authorization_code", "refresh_token", "urn:ietf:params:oauth:grant-type:device_code"],
                                "scopes_supported": ["openid", "profile", "ledger:read", "ledger:write"],
                            }
                        ).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    self.send_response(404)
                    self.end_headers()

            self._server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
            self.port = int(self._server.server_address[1])
            self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)

        def __enter__(self) -> Self:
            self._thread.start()
            return self

        def __exit__(self, *_exc: object) -> None:
            self._server.shutdown()
            self._server.server_close()
            self._thread.join(timeout=3.0)

    with _WellKnownServer() as srv:
        target_url = f"http://127.0.0.1:{srv.port}"

        # 1. `/t oauth discover` follows RFC 9728 -> OIDC metadata & saves custom provider
        disc_raw = handle_tanukura_command(
            ["oauth", "discover", target_url, "--id", "acme-bank", "--save", "--allow-localhost", "--json"],
            puppy_home=tmp_path / ".puppy",
        )
        disc = json.loads(disc_raw)
        assert disc["ok"] is True
        assert disc["provider_id"] == "acme-bank"
        assert disc["supports_pkce_s256"] is True
        assert disc["supports_device_flow"] is True
        assert disc["default_scopes"] == ["openid", "profile"]
        assert disc["saved"] is True

        # Saved discovered provider immediately shows up in `list_oauth_providers()`
        all_provs = list_oauth_providers()
        assert any(p["id"] == "acme-bank" and p["category"] == "custom" for p in all_provs["providers"])

        # 2. MCP `tanukura_bento_loadout` exposes `oauth_discover`, `oauth_scopes`, and `synergy_check`
        mcp = BentoMCPDispatcher(puppy_home=tmp_path / ".puppy", control_plane_only=True)
        mcp_disc, _ = mcp.call_mcp_tool(
            "tanukura_bento_loadout",
            {"action": "oauth_discover", "target": target_url, "provider_id": "acme-mcp", "save": True, "allow_localhost": True},
        )
        assert mcp_disc["isError"] is False
        assert mcp_disc["structuredContent"]["provider_id"] == "acme-mcp"
        assert mcp_disc["structuredContent"]["saved"] is True

        mcp_scopes, _ = mcp.call_mcp_tool(
            "tanukura_bento_loadout",
            {"action": "oauth_scopes", "target": "acme-mcp", "scopes": ["openid", "ledger:read"]},
        )
        assert mcp_scopes["isError"] is False
        assert mcp_scopes["structuredContent"]["profile"]["scopes"] == ["openid", "ledger:read"]

        # 3. Hub HTTP `POST /api/hub/oauth/discover` enforces AP-SEC-002 and works with token
        app = create_hub_app(register_bento=False)
        client = TestClient(app, base_url="http://127.0.0.1:8760")
        assert client.post("/api/hub/oauth/discover", json={"target": target_url}).status_code == 403
        r_ok = client.post(
            "/api/hub/oauth/discover",
            headers={"X-Bento-Token": "discover-test-cap-token-0123456789"},
            json={"target": target_url, "allow_localhost": True},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["supports_pkce_s256"] is True

        # 4. Cross-tool Synergy Check works via MCP, `/t manifest synergy`, and `workflow_next`
        syn_res, _ = mcp.call_mcp_tool(
            "tanukura_bento_loadout",
            {"action": "synergy_check", "target": "external banking oauth api scanner"},
        )
        assert syn_res["isError"] is False
        syn_tools = {t["tool_id"] for t in syn_res["structuredContent"]["matched_tools"]}
        assert "key-keep" in syn_tools or "api-atlas" in syn_tools
        assert len(syn_res["structuredContent"]["integration_checklist"]) >= 5

        wf_res, _ = mcp.call_mcp_tool(
            "tanukura_bento_loadout",
            {"action": "workflow_next", "target": "build a new tool synergy"},
        )
        assert wf_res["isError"] is False
        assert wf_res["structuredContent"]["recommendation"]["workflow_id"] == "ecosystem-synergy-review"


@pytest.mark.skipif(
    not os.environ.get("KEY_KEEP_LIVE_GITHUB_CLIENT_ID"),
    reason="Opt-in live GitHub Device Flow smoke test (set KEY_KEEP_LIVE_GITHUB_CLIENT_ID to run)",
)
def test_opt_in_live_github_device_code_handshake() -> None:
    """Opt-in live dogfood against real `https://github.com/login/device/code` (does not store tokens)."""
    kk_src = Path(__file__).resolve().parents[2] / "tanukura-tools" / "key-keep" / "src"
    if str(kk_src) not in sys.path:
        sys.path.insert(0, str(kk_src))
    from key_keep import start_device_flow

    auth = start_device_flow(
        "github",
        os.environ["KEY_KEEP_LIVE_GITHUB_CLIENT_ID"],
        scopes=("read:user",),
        copy_clipboard=False,
    )
    assert auth.user_code
    assert auth.verification_uri.startswith("https://github.com/")
