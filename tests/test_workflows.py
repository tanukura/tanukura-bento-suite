"""Tests for the canonical Tanukura Tool-Chaining Registry & Workflow Contract (`tanukura.workflows/v1`)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from tanukura_bento import BentoMCPDispatcher
from tanukura_bento.code_puppy import (
    CANONICAL_INVARIANTS,
    WORKFLOW_BY_ID,
    WORKFLOW_REGISTRY,
    WORKFLOW_SCHEMA_VERSION,
    TanukuraCompleter,
    apply_loadout_preset,
    export_workflow_manifest,
    get_workflow,
    handle_tanukura_command,
    list_workflows,
    recommend_next_step,
)
from tanukura_bento.code_puppy.model_pipeline import MODEL_PIPELINE_CONTRACT
from tanukura_bento.hub_api import create_hub_app


def test_workflow_registry_integrity_and_model_pipeline_parity() -> None:
    """Every workflow is well-formed and `model-provision` preserves `MODEL_PIPELINE_CONTRACT` step order."""
    assert WORKFLOW_SCHEMA_VERSION == "tanukura.workflows/v1"
    assert len(WORKFLOW_REGISTRY) >= 6
    assert len(WORKFLOW_BY_ID) == len(WORKFLOW_REGISTRY)

    for wf in WORKFLOW_REGISTRY:
        assert wf.steps, f"Workflow {wf.id} has no steps"
        for idx, st in enumerate(wf.steps, start=1):
            assert st.step == idx
            assert st.id and st.tool and st.entrypoint and st.action
        for inv in wf.invariants:
            assert inv in CANONICAL_INVARIANTS, f"Unknown invariant {inv!r} in {wf.id}"

    # Verify exact step-ID parity with MODEL_PIPELINE_CONTRACT
    contract_step_ids = [s["id"] for s in MODEL_PIPELINE_CONTRACT["steps"]]
    wf_step_ids = [s.id for s in WORKFLOW_BY_ID["model-provision"].steps]
    assert wf_step_ids[: len(contract_step_ids)] == contract_step_ids
    assert "model_mapper.promote_and_hardlink" in wf_step_ids


def test_recommend_next_step_transitions_and_cross_workflow_chaining() -> None:
    """State transitions route exact next tools, rollback terminals, and cross-workflow chains."""
    r_missing = recommend_next_step("model-provision:rom_genie.audit:missing")
    assert r_missing["mode"] == "transition"
    assert r_missing["terminal"] is False
    assert r_missing["next_step_id"] == "model_mapper.lookup_and_hardlink"
    assert r_missing["next_step"]["tool"] == "tanukura-tools/model-mapper"

    r_space = recommend_next_step(
        "model-provision",
        current_step="bento.disk_headroom_check",
        outcome="insufficient_space",
    )
    assert r_space["terminal"] is True
    assert r_space["next_step_id"] == "abort_insufficient_space"
    assert r_space["next_step"] is None

    r_hash_fail = recommend_next_step("model-provision:cipher_crest.sha256_verify:hash_mismatch")
    assert r_hash_fail["terminal"] is True
    assert r_hash_fail["next_step_id"] == "quarantine_delete_part"
    assert "NEVER promote" in r_hash_fail["reason"]

    r_hash_pass = recommend_next_step("model-provision:cipher_crest.sha256_verify:pass")
    assert r_hash_pass["terminal"] is False
    assert r_hash_pass["next_step_id"] == "model_mapper.promote_and_hardlink"

    # Cross-workflow chaining: ComfyUI dispatch -> model-provision
    r_chain = recommend_next_step("comfyui-easel-dispatch:rom_genie.select_cheat:missing_models")
    assert r_chain["workflow_id"] == "model-provision"
    assert r_chain["next_step_id"] == "rom_genie.audit"
    assert r_chain["terminal"] is False


def test_recommend_next_step_intent_routing() -> None:
    """Natural-language intents route deterministically to the right entry workflow."""
    cases = [
        ("reinstalled comfyui missing safetensors weights", "model-provision"),
        ("deduplicate standalone models in comfyui with model-mapper adopt", "model-dedup-adopt"),
        ("boot cartridge on 5060 ti keep gb10 cluster warm", "cartridge-boot-hybrid"),
        ("verify sha256 checksum with cipher crest", "artifact-integrity-audit"),
        ("audit svg and html wcag contrast with layout lens", "visual-asset-loop"),
        ("connect to github with oauth device flow via key-keep", "agent-oauth-connect"),
    ]
    for query, expected_wf in cases:
        rec = recommend_next_step(query)
        assert rec["mode"] == "intent", f"Expected intent mode for {query!r}"
        assert rec["workflow_id"] == expected_wf, f"{query!r} -> got {rec['workflow_id']!r}"
        assert rec["confidence"] > 0.5
        assert rec["next_step"] is not None

    fallback = recommend_next_step("completely unrelated gibberish xyzzy")
    assert fallback["mode"] == "fallback"
    assert fallback["workflow_id"] == ""
    assert "model-provision" in fallback["alternatives"]


def test_cli_slash_commands_and_completer(tmp_path: Path) -> None:
    """`/t workflows`, `/t workflow <id>`, `/t next <q>`, and Tab completion work end-to-end."""
    puppy_home = tmp_path / ".code_puppy"

    raw_manifest = handle_tanukura_command(["workflows", "--json"], puppy_home=puppy_home)
    manifest = json.loads(raw_manifest)
    assert manifest["schema"] == WORKFLOW_SCHEMA_VERSION
    assert len(manifest["workflows"]) == len(list_workflows())

    raw_wf = handle_tanukura_command(["workflow", "model-provision", "--json"], puppy_home=puppy_home)
    wf_doc = json.loads(raw_wf)
    assert wf_doc["workflow"]["id"] == "model-provision"
    assert get_workflow("model_provision") is not None

    raw_next = handle_tanukura_command(
        ["next", "model-provision:rom_genie.audit:missing", "--json"],
        puppy_home=puppy_home,
    )
    rec = json.loads(raw_next)
    assert rec["next_step_id"] == "model_mapper.lookup_and_hardlink"

    # Human-readable text outputs
    txt_overview = handle_tanukura_command(["workflows"], puppy_home=puppy_home)
    assert "model-provision" in txt_overview
    txt_detail = handle_tanukura_command(["workflow", "model-dedup-adopt"], puppy_home=puppy_home)
    assert "model_mapper.adopt_to_vault" in txt_detail

    # Tab completion
    comp = TanukuraCompleter()
    stage1 = [c.text for c in comp.get_completions(SimpleNamespace(text_before_cursor="/t ", cursor_position=3), None)]
    assert {"workflows", "workflow", "next"}.issubset(set(stage1))

    stage2 = [
        c.text
        for c in comp.get_completions(
            SimpleNamespace(text_before_cursor="/t workflow model-", cursor_position=18),
            None,
        )
    ]
    assert "model-provision" in stage2
    assert "model-dedup-adopt" in stage2


def test_hub_http_and_mcp_workflow_endpoints_preserve_tool_budget(tmp_path: Path, monkeypatch: object) -> None:
    """Hub HTTP routes and MCP resources/actions expose workflows without adding extra MCP tools."""
    puppy_home = tmp_path / ".code_puppy"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(tmp_path / "bento_home"))  # type: ignore[attr-defined]
    monkeypatch.delenv("BENTO_TOKEN", raising=False)  # type: ignore[attr-defined]
    monkeypatch.setenv("TANUKURA_PUPPY_HOME", str(puppy_home))  # type: ignore[attr-defined]

    # 1. Hub HTTP routes
    hub_app = create_hub_app(register_bento=False)
    client = TestClient(hub_app, base_url="http://127.0.0.1:8760")

    r_all = client.get("/api/hub/workflows")
    assert r_all.status_code == 200
    assert r_all.json()["schema"] == WORKFLOW_SCHEMA_VERSION
    assert len(r_all.json()["workflows"]) == len(export_workflow_manifest()["workflows"])

    r_one = client.get("/api/hub/workflows/model-provision")
    assert r_one.status_code == 200
    assert r_one.json()["workflow"]["id"] == "model-provision"

    r_404 = client.get("/api/hub/workflows/no-such-workflow")
    assert r_404.status_code == 404

    r_next = client.get(
        "/api/hub/workflows/next",
        params={"q": "model-provision", "step": "cipher_crest.sha256_verify", "outcome": "hash_mismatch"},
    )
    assert r_next.status_code == 200
    assert r_next.json()["next_step_id"] == "quarantine_delete_part"

    # 2. MCP dispatcher: tool count invariant preserved + resources & meta-tool actions work
    apply_loadout_preset("minimal", puppy_home=puppy_home, reload_agent=False)
    disp = BentoMCPDispatcher(puppy_home=puppy_home)
    assert len(disp.list_mcp_tools()) == 15  # 1 meta tool + 14 minimal tools (unchanged!)

    res_list = disp.list_mcp_resources()
    assert any(r["uri"] == "bento://workflows/manifest" for r in res_list)

    res_manifest = disp.read_mcp_resource("bento://workflows/manifest")
    parsed_manifest = json.loads(res_manifest["contents"][0]["text"])
    assert parsed_manifest["schema"] == WORKFLOW_SCHEMA_VERSION

    res_one = disp.read_mcp_resource("bento://workflows/model-dedup-adopt")
    parsed_one = json.loads(res_one["contents"][0]["text"])
    assert parsed_one["workflow"]["id"] == "model-dedup-adopt"

    wf_call, _ = disp.call_mcp_tool("tanukura_bento_loadout", {"action": "workflows", "target": "model-provision"})
    assert wf_call["isError"] is False
    assert json.loads(wf_call["content"][0]["text"])["workflow"]["id"] == "model-provision"

    next_call, _ = disp.call_mcp_tool(
        "tanukura_bento_loadout",
        {"action": "workflow_next", "target": "model-provision:rom_genie.audit:missing"},
    )
    assert next_call["isError"] is False
    assert (
        json.loads(next_call["content"][0]["text"])["recommendation"]["next_step_id"]
        == "model_mapper.lookup_and_hardlink"
    )
