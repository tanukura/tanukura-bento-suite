"""MCP 2025-06-18 / 2025-03-26 / 2024-11-05 conformance tests for `tanukura-mcp`."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tanukura_bento import BentoMCPDispatcher, auth_headers, run_stdio_mcp_server
from tanukura_bento.code_puppy import apply_loadout_preset
from tanukura_bento.mcp_server import (
    SUPPORTED_MCP_VERSIONS,
    create_standalone_mcp_http_app,
)


def test_mcp_2025_06_18_initialize_annotations_structured_content_templates_completions_and_logging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify full MCP 2025-06-18 capability surface without inflating the 15-tool minimal budget."""
    puppy_home = tmp_path / ".code_puppy"
    monkeypatch.setenv("BENTO_HOME", str(tmp_path / "bento_home"))
    monkeypatch.setenv("KEY_KEEP_MASTER_KEY", "mcp-spec-test-key")
    apply_loadout_preset("minimal", puppy_home=puppy_home, reload_agent=False)

    disp = BentoMCPDispatcher(puppy_home=puppy_home)

    # 1. Initialize handshake negotiates 2025-06-18 and advertises full capabilities + instructions
    init_resp, _ = disp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        }
    )
    assert init_resp is not None
    res = init_resp["result"]
    assert res["protocolVersion"] == "2025-06-18"
    assert res["serverInfo"]["name"] == "tanukura-bento"
    assert res["serverInfo"]["title"] == "Tanukura · Bento Platform MCP"
    assert "logging" in res["capabilities"]
    assert "completions" in res["capabilities"]
    assert res["capabilities"]["tools"]["listChanged"] is True
    assert "workflow_next" in res["instructions"]
    assert "repo_map" in res["instructions"]
    assert "oauth" in res["instructions"]

    # Unknown future version negotiates gracefully to newest supported version
    future_resp, _ = disp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "initialize",
            "params": {"protocolVersion": "2099-01-01"},
        }
    )
    assert future_resp is not None
    assert future_resp["result"]["protocolVersion"] == SUPPORTED_MCP_VERSIONS[0]

    # 2. tools/list preserves exact 15-tool budget AND attaches MCP ToolAnnotations + title to every tool
    list_resp, _ = disp.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    assert list_resp is not None
    tools = list_resp["result"]["tools"]
    assert len(tools) == 15
    for tool in tools:
        assert "title" in tool and tool["title"]
        ann = tool.get("annotations")
        assert isinstance(ann, dict), f"Missing ToolAnnotations on {tool['name']}"
        for key in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
            assert isinstance(ann[key], bool), f"Missing bool {key} on {tool['name']}"

    # 3. tools/call returns BOTH `content` text AND MCP 2025-06-18 `structuredContent`
    call_resp, _ = disp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "tanukura_bento_loadout",
                "arguments": {"action": "workflow_next", "target": "connect to github with oauth"},
            },
        }
    )
    assert call_resp is not None
    assert call_resp["result"]["isError"] is False
    sc = call_resp["result"].get("structuredContent")
    assert isinstance(sc, dict) and sc["ok"] is True
    assert sc["recommendation"]["workflow_id"] == "agent-oauth-connect"

    # sandbox_doctor action works inside tanukura_bento_loadout
    sbx_resp, _ = disp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "tanukura_bento_loadout", "arguments": {"action": "sandbox_doctor"}},
        }
    )
    assert sbx_resp is not None
    assert sbx_resp["result"]["isError"] is False
    assert isinstance(sbx_resp["result"]["structuredContent"].get("sandbox"), dict)

    # 4. resources/templates/list advertises all 4 RFC 6570 URI templates + bento://oauth/{provider} reads cleanly
    tpl_resp, _ = disp.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 6, "method": "resources/templates/list"})
    assert tpl_resp is not None
    templates = {t["uriTemplate"] for t in tpl_resp["result"]["resourceTemplates"]}
    assert {
        "bento://workflows/{workflow_id}",
        "bento://map/{repo}",
        "bento://oauth/{provider}",
        "bento://standards/{cartridge_id}",
    }.issubset(templates)

    oauth_res, _ = disp.handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 7, "method": "resources/read", "params": {"uri": "bento://oauth/github"}}
    )
    assert oauth_res is not None
    parsed_gh = json.loads(oauth_res["result"]["contents"][0]["text"])
    assert parsed_gh["provider"] == "github"
    assert parsed_gh["present"] is False

    # 5. completion/complete resolves workflow IDs, repos, OAuth providers, cartridges, and prompts
    comp_wf, _ = disp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "completion/complete",
            "params": {
                "ref": {"type": "ref/resource", "uri": "bento://workflows/{workflow_id}"},
                "argument": {"name": "workflow_id", "value": "agent-"},
            },
        }
    )
    assert comp_wf is not None
    assert comp_wf["result"]["completion"]["values"] == ["agent-oauth-connect"]

    comp_prov, _ = disp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "completion/complete",
            "params": {
                "ref": {"type": "ref/resource", "uri": "bento://oauth/{provider}"},
                "argument": {"name": "provider", "value": "gi"},
            },
        }
    )
    assert comp_prov is not None
    assert comp_prov["result"]["completion"]["values"] == ["github", "gitlab"]

    comp_prompt, _ = disp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "completion/complete",
            "params": {
                "ref": {"type": "ref/prompt", "name": "tanukura"},
                "argument": {"name": "name", "value": "tanukura"},
            },
        }
    )
    assert comp_prompt is not None
    assert "tanukura" in comp_prompt["result"]["completion"]["values"]

    # 6. logging/setLevel validates RFC 5424 levels
    log_ok, _ = disp.handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 11, "method": "logging/setLevel", "params": {"level": "warning"}}
    )
    assert log_ok is not None and log_ok["result"] == {}

    log_bad, _ = disp.handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 12, "method": "logging/setLevel", "params": {"level": "loud"}}
    )
    assert log_bad is not None and log_bad["error"]["code"] == -32602


def test_mcp_streamable_http_sessions_protocol_headers_delete_and_sse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify MCP 2025-06-18 Streamable HTTP session lifecycle (`Mcp-Session-Id`, `DELETE /mcp`, SSE `GET /mcp`)."""
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(tmp_path / "bento_home"))
    monkeypatch.delenv("BENTO_TOKEN", raising=False)
    puppy_home = tmp_path / ".code_puppy"
    apply_loadout_preset("minimal", puppy_home=puppy_home, reload_agent=False)

    app = create_standalone_mcp_http_app(puppy_home=puppy_home, host="127.0.0.1", port=8762)
    client = TestClient(app, base_url="http://127.0.0.1:8762")
    hdrs = auth_headers()

    # 1. `POST /mcp` initialize issues `Mcp-Session-Id` + `MCP-Protocol-Version`
    init = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        headers=hdrs,
    )
    assert init.status_code == 200
    sid = init.headers.get("mcp-session-id")
    assert sid and len(sid) >= 20
    assert init.headers.get("mcp-protocol-version") == "2025-06-18"

    # 2. Subsequent POST with valid session succeeds
    ping = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
        headers={**hdrs, "Mcp-Session-Id": sid, "MCP-Protocol-Version": "2025-06-18"},
    )
    assert ping.status_code == 200
    assert ping.json()["result"] == {}
    assert ping.headers.get("mcp-session-id") == sid

    # 3. Unsupported MCP-Protocol-Version returns 400
    bad_ver = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 3, "method": "ping"},
        headers={**hdrs, "MCP-Protocol-Version": "1999-01-01"},
    )
    assert bad_ver.status_code == 400

    # 4. GET /mcp serves JSON by default and SSE when `Accept: text/event-stream`
    info_json = client.get("/mcp")
    assert info_json.status_code == 200
    assert info_json.json()["capabilities"]["resourceTemplates"] is True

    info_sse = client.get("/mcp", headers={"Accept": "text/event-stream"})
    assert info_sse.status_code == 200
    assert "text/event-stream" in info_sse.headers.get("content-type", "")
    assert "event: endpoint" in info_sse.text

    # 5. DELETE /mcp requires Bento token (AP-SEC-002), tears down session (204), and invalidates reuse (404)
    unauth_del = client.delete("/mcp", headers={"Mcp-Session-Id": sid})
    assert unauth_del.status_code in (401, 403)

    ok_del = client.delete("/mcp", headers={**hdrs, "Mcp-Session-Id": sid})
    assert ok_del.status_code == 204

    after_del = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 4, "method": "ping"},
        headers={**hdrs, "Mcp-Session-Id": sid},
    )
    assert after_del.status_code == 404


def test_mcp_stdio_content_length_framing_roundtrip(tmp_path: Path) -> None:
    """Verify Stdio server supports LSP-style `Content-Length` framing cleanly."""
    puppy_home = tmp_path / ".code_puppy"
    apply_loadout_preset("minimal", puppy_home=puppy_home, reload_agent=False)
    req = json.dumps({"jsonrpc": "2.0", "id": 42, "method": "resources/templates/list"}).encode("utf-8")
    framed = f"Content-Length: {len(req)}\r\n\r\n".encode("ascii") + req
    out_buf = io.StringIO()
    rc = run_stdio_mcp_server(
        puppy_home=puppy_home,
        stdin=io.StringIO(framed.decode("utf-8")),
        stdout=out_buf,
        watch_interval_sec=0.0,
    )
    assert rc == 0
    raw = out_buf.getvalue()
    assert raw.startswith("Content-Length: ")
    _, body = raw.split("\r\n\r\n", 1)
    parsed = json.loads(body)
    assert parsed["id"] == 42
    assert len(parsed["result"]["resourceTemplates"]) >= 4
