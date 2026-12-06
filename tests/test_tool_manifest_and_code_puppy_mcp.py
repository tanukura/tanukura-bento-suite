"""Tests for the grouped Tanukura Tool Manifest (`tanukura.manifest/v1`), control-plane MCP, and Code Puppy `mcp.json`."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tanukura_bento import BentoMCPDispatcher, install_into_harnesses
from tanukura_bento.code_puppy import (
    MANIFEST_SCHEMA_VERSION,
    TOOL_BY_ID,
    TOOL_GROUPS,
    TanukuraCompleter,
    export_tool_manifest,
    format_manifest_skim,
    handle_tanukura_command,
    write_static_tools_manifest,
)
from tanukura_bento.hub_api import create_hub_app


def test_grouped_manifest_covers_all_tools_and_static_json_parity() -> None:
    """Every `tanukura-tools` package is represented under one of the 6 high-level functional groups."""
    doc = export_tool_manifest()
    assert doc["ok"] is True
    assert doc["schema"] == MANIFEST_SCHEMA_VERSION
    assert doc["total_groups"] == len(TOOL_GROUPS) == 6

    # Verify every package inside `tanukura-tools` is present in the manifest
    tools_root = Path(__file__).resolve().parents[2] / "tanukura-tools"
    expected_tools = {
        p.name
        for p in tools_root.iterdir()
        if p.is_dir() and (p / "pyproject.toml").is_file() or (p / "Cargo.toml").is_file()
    }
    missing = expected_tools - set(TOOL_BY_ID.keys())
    assert not missing, f"Packages in tanukura-tools missing from manifest: {missing}"

    # Verify filtering by high-level group, subgroup, and keyword query
    sec = export_tool_manifest(group="security_and_identity")
    assert sec["ok"] is True and sec["total_groups"] == 1
    sec_ids = {t["id"] for sg in sec["groups"][0]["subgroups_detail"] for t in sg["tools"]}
    assert {"cipher-crest", "key-keep"} == sec_ids

    oauth_hits = export_tool_manifest(query="oauth android ios")
    assert oauth_hits["total_tools"] == 1
    assert oauth_hits["groups"][0]["subgroups_detail"][0]["tools"][0]["id"] == "key-keep"

    skim = format_manifest_skim()
    assert "[visual_and_3d]" in skim
    assert "[security_and_identity]" in skim
    assert "[web_and_networking]" in skim
    assert "[compute_and_sandboxing]" in skim

    # Verify checked-in static `tanukura-tools/MANIFEST.json` matches canonical export (ready for `imre` pre-scan)
    static_file = tools_root / "MANIFEST.json"
    assert static_file.is_file(), "Expected tanukura-tools/MANIFEST.json for zero-import pre-scanning"
    static_doc = json.loads(static_file.read_text(encoding="utf-8"))
    assert static_doc["schema"] == MANIFEST_SCHEMA_VERSION
    assert static_doc["total_tools"] == doc["total_tools"]
    assert "skim_index" in static_doc


def test_slash_manifest_completer_hub_http_and_mcp_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`/t manifest`, tab completion, Hub HTTP `/api/hub/manifest`, and MCP resources/completions all work."""
    puppy_home = tmp_path / ".code_puppy"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(tmp_path / "bento_home"))
    monkeypatch.delenv("BENTO_TOKEN", raising=False)

    # 1. `/t manifest` CLI + completer
    raw_json = handle_tanukura_command(["manifest", "visual_and_3d", "--json"], puppy_home=puppy_home)
    parsed = json.loads(raw_json)
    assert parsed["ok"] is True and parsed["total_groups"] == 1
    assert "chroma-canon" in handle_tanukura_command(["manifest", "skim"], puppy_home=puppy_home)

    comp = TanukuraCompleter()
    top_opts = [c.text for c in comp.get_completions(SimpleNamespace(text_before_cursor="/t mani"), None)]
    assert "manifest" in top_opts
    grp_opts = [c.text for c in comp.get_completions(SimpleNamespace(text_before_cursor="/t manifest sec"), None)]
    assert "security_and_identity" in grp_opts

    # 2. Hub HTTP endpoints
    app = create_hub_app(register_bento=False)
    client = TestClient(app, base_url="http://127.0.0.1:8760")
    r_all = client.get("/api/hub/manifest")
    assert r_all.status_code == 200 and r_all.json()["schema"] == MANIFEST_SCHEMA_VERSION
    r_grp = client.get("/api/hub/manifest/web_and_networking")
    assert r_grp.status_code == 200 and r_grp.json()["total_groups"] == 1
    assert client.get("/api/hub/manifest/no-such-group").status_code == 404

    # 3. MCP control-plane-only mode exposes 1 tool (zero duplicate cartridge tools) + full manifest resources
    disp = BentoMCPDispatcher(puppy_home=puppy_home, control_plane_only=True)
    tools = disp.list_mcp_tools()
    assert len(tools) == 1 and tools[0]["name"] == "tanukura_bento_loadout"

    res_list = {r["uri"] for r in disp.list_mcp_resources()}
    assert {"bento://manifest", "bento://manifest/skim"}.issubset(res_list)
    tpl_list = {t["uriTemplate"] for t in disp.list_mcp_resource_templates()}
    assert "bento://manifest/{group}" in tpl_list

    grp_res, _ = disp.handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {"uri": "bento://manifest/security_and_identity"}}
    )
    assert grp_res is not None
    assert "key-keep" in grp_res["result"]["contents"][0]["text"]

    comp_res, _ = disp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "completion/complete",
            "params": {
                "ref": {"type": "ref/resource", "uri": "bento://manifest/{group}"},
                "argument": {"name": "group", "value": "comp"},
            },
        }
    )
    assert comp_res is not None
    assert comp_res["result"]["completion"]["values"] == ["compute_and_sandboxing"]

    meta_res, _ = disp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "tanukura_bento_loadout", "arguments": {"action": "manifest", "target": "skim"}},
        }
    )
    assert meta_res is not None and meta_res["result"]["isError"] is False
    assert "skim" in meta_res["result"]["structuredContent"]


def test_code_puppy_install_wires_control_plane_mcp_preserving_sibling_servers(tmp_path: Path) -> None:
    """`bento install code-puppy` registers `tanukura-bento` (--control-plane-only) in `mcp.json` cleanly."""
    fake_home = tmp_path / "user_home"
    bento_home = tmp_path / "bento_home"
    puppy_home = fake_home / ".code_puppy"
    puppy_home.mkdir(parents=True)

    # Pre-seed existing `tanukura-tensor` MCP server
    mcp_json = puppy_home / "mcp.json"
    mcp_json.write_text(
        json.dumps({"servers": {"tanukura-tensor": {"type": "stdio", "command": "tanukura-tensor", "args": ["serve-mcp"]}}}, indent=2),
        encoding="utf-8",
    )

    res = install_into_harnesses(["code-puppy"], user_home=fake_home, bento_home=bento_home, puppy_home=puppy_home)
    assert res["ok"] is True

    updated = json.loads(mcp_json.read_text(encoding="utf-8"))
    assert "tanukura-tensor" in updated["servers"]
    assert "tanukura-bento" in updated["servers"]
    bento_srv = updated["servers"]["tanukura-bento"]
    assert "--control-plane-only" in bento_srv["args"]

    # Actually boot the generated control-plane MCP subprocess and verify it returns 1 tool!
    proc = subprocess.run(
        [bento_srv["command"], *bento_srv["args"]],
        input=json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/list"}) + "\n",
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    resp = json.loads(proc.stdout.strip().splitlines()[0])
    assert len(resp["result"]["tools"]) == 1
    assert resp["result"]["tools"][0]["name"] == "tanukura_bento_loadout"

    # Also verify write_static_tools_manifest writes valid JSON to an isolated path
    out_file = write_static_tools_manifest(tmp_path / "MANIFEST.json")
    assert json.loads(out_file.read_text(encoding="utf-8"))["schema"] == MANIFEST_SCHEMA_VERSION
