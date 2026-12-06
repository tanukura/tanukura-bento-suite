"""Tests for native Rust `tanukura-map` bridge, workflow code-coordinate fusion, Hub HTTP, and MCP."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from tanukura_bento import BentoMCPDispatcher
from tanukura_bento.code_puppy import (
    REPO_MAP_SCHEMA_VERSION,
    TanukuraCompleter,
    apply_loadout_preset,
    find_tanukura_map_binary,
    handle_tanukura_command,
    map_audit,
    map_callers,
    map_overview,
    map_query,
    recommend_next_step,
)
from tanukura_bento.hub_api import create_hub_app


def _make_sample_repo(root: Path) -> Path:
    repo = root / "mini_repo"
    (repo / "src" / "mini").mkdir(parents=True)
    (repo / "src" / "mini" / "__init__.py").write_text(
        '"""Mini package."""\nfrom mini.engine import compute_hash\n__all__ = ["compute_hash"]\n',
        encoding="utf-8",
    )
    (repo / "src" / "mini" / "engine.py").write_text(
        '"""Core hashing engine."""\n'
        "from pathlib import Path\n\n"
        "def compute_hash(target: Path, chunk_size: int = 8192) -> str:\n"
        '    """Stream-hash a file."""\n'
        "    target.write_text('oops')\n"
        "    return str(target)\n",
        encoding="utf-8",
    )
    return repo


def test_rust_binary_overview_query_callers_audit_and_cache(tmp_path: Path, monkeypatch: object) -> None:
    """Rust `tanukura-map` indexes, caches incrementally, resolves signatures/callers, and audits AP-DUR-001."""
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(tmp_path / "bento_home"))  # type: ignore[attr-defined]
    bin_path = find_tanukura_map_binary()
    assert bin_path is not None and bin_path.is_file()

    repo = _make_sample_repo(tmp_path)

    # Cold run parses both files
    ov1 = map_overview(str(repo))
    assert ov1["schema"] == REPO_MAP_SCHEMA_VERSION
    assert ov1["engine"] == "tanukura-map-rust"
    assert ov1["files_total"] == 2
    assert ov1["files_parsed"] == 2
    assert ov1["files_cached"] == 0

    # Warm run hits incremental mtime+size cache (0 parsed!)
    ov2 = map_overview(str(repo))
    assert ov2["files_parsed"] == 0
    assert ov2["files_cached"] == 2

    # Tier-2 query returns exact typed signature & line span
    q = map_query(str(repo), "mini.engine.compute_hash", limit=5)
    assert q["matches"]
    top = q["matches"][0]
    assert top["qualname"] == "compute_hash"
    assert top["signature"] == "def compute_hash(target: Path, chunk_size: int = 8192) -> str"
    assert top["imported_by_count"] == 1

    # Callers reports both import and reference
    c = map_callers(str(repo), "compute_hash")
    assert c["import_hits_total"] >= 1
    assert c["reference_hits_total"] >= 2

    # Audit detects AP-DUR-001 raw write_text
    a = map_audit(str(repo))
    assert a["ok"] is False
    assert a["findings_count"] == 1
    assert a["findings"][0]["rule"] == "AP-DUR-001"


def test_workflow_next_resolves_live_code_coordinates(tmp_path: Path, monkeypatch: object) -> None:
    """`recommend_next_step(..., resolve_code=True)` fuses playbook + live Rust code coordinates."""
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(tmp_path / "bento_home"))  # type: ignore[attr-defined]
    rec = recommend_next_step("model-provision:rom_genie.audit:missing", resolve_code=True)
    assert rec["next_step_id"] == "model_mapper.lookup_and_hardlink"
    rc = rec.get("resolved_code")
    assert isinstance(rc, dict)
    assert rc["repo"] == "tanukura-bento-suite"
    assert rc["file"].endswith("model_pipeline.py")
    assert rc["line_start"] > 0
    assert "find_in_model_vault" in rc["signature"]


def test_cli_completer_http_and_mcp_preserve_tool_budget(tmp_path: Path, monkeypatch: object) -> None:
    """`/t map`, Tab completion, Hub HTTP `/api/hub/map/*`, and MCP `repo_map` work with 0 extra MCP tools."""
    puppy_home = tmp_path / ".code_puppy"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(tmp_path / "bento_home"))  # type: ignore[attr-defined]
    monkeypatch.delenv("BENTO_TOKEN", raising=False)  # type: ignore[attr-defined]
    monkeypatch.setenv("TANUKURA_PUPPY_HOME", str(puppy_home))  # type: ignore[attr-defined]

    repo = _make_sample_repo(tmp_path)

    # CLI `/t map`
    raw_ov = handle_tanukura_command(["map", str(repo), "--json"], puppy_home=puppy_home)
    assert json.loads(raw_ov)["engine"] == "tanukura-map-rust"

    raw_q = handle_tanukura_command(["map", str(repo), "query", "compute_hash", "--json"], puppy_home=puppy_home)
    assert json.loads(raw_q)["matches"][0]["qualname"] == "compute_hash"

    raw_aud = handle_tanukura_command(["map", str(repo), "audit", "--json"], puppy_home=puppy_home)
    assert json.loads(raw_aud)["findings_count"] == 1

    # Completer
    comp = TanukuraCompleter()
    stage1 = [c.text for c in comp.get_completions(SimpleNamespace(text_before_cursor="/t ", cursor_position=3), None)]
    assert "map" in stage1
    stage2 = [
        c.text
        for c in comp.get_completions(
            SimpleNamespace(text_before_cursor="/t map tanukura-", cursor_position=16),
            None,
        )
    ]
    assert "tanukura-bento-suite" in stage2

    # Hub HTTP
    hub_app = create_hub_app(register_bento=False)
    client = TestClient(hub_app, base_url="http://127.0.0.1:8760")

    r_repos = client.get("/api/hub/map")
    assert r_repos.status_code == 200
    assert r_repos.json()["rust_binary_available"] is True

    r_ov = client.get("/api/hub/map/tanukura-bento-suite")
    assert r_ov.status_code == 200
    assert r_ov.json()["files_total"] > 20

    r_q = client.get("/api/hub/map/tanukura-bento-suite/query", params={"q": "recommend_next_step"})
    assert r_q.status_code == 200
    assert r_q.json()["matches"][0]["qualname"] == "recommend_next_step"

    r_wf_next = client.get(
        "/api/hub/workflows/next",
        params={"q": "model-provision:rom_genie.audit:missing", "resolve_code": "true"},
    )
    assert r_wf_next.status_code == 200
    assert r_wf_next.json()["resolved_code"]["file"].endswith("model_pipeline.py")

    # MCP: 0 extra tools added, resource & loadout action both work
    apply_loadout_preset("minimal", puppy_home=puppy_home, reload_agent=False)
    disp = BentoMCPDispatcher(puppy_home=puppy_home)
    assert len(disp.list_mcp_tools()) == 15

    res_map = disp.read_mcp_resource("bento://map/tanukura-bento-suite")
    assert json.loads(res_map["contents"][0]["text"])["schema"] == REPO_MAP_SCHEMA_VERSION

    mcp_q, _ = disp.call_mcp_tool(
        "tanukura_bento_loadout",
        {"action": "repo_map", "target": "tanukura-bento-suite:recommend_next_step"},
    )
    assert mcp_q["isError"] is False
    assert json.loads(mcp_q["content"][0]["text"])["matches"][0]["qualname"] == "recommend_next_step"


def test_production_first_ranking_no_tests_and_cross_repo_all_search(tmp_path: Path, monkeypatch: object) -> None:
    """`--no-tests` filters tests, production code outranks tests, and `all` searches across TANUKURA repos."""
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(tmp_path / "bento_home"))  # type: ignore[attr-defined]
    repo = _make_sample_repo(tmp_path)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_engine.py").write_text(
        'def test_compute_hash_behavior() -> None:\n    """Test compute_hash."""\n    pass\n',
        encoding="utf-8",
    )

    q_default = map_query(str(repo), "compute_hash", limit=5)
    assert q_default["matches"][0]["file"] == "src/mini/engine.py"

    q_prod = map_query(str(repo), "compute_hash", limit=5, no_tests=True)
    assert all(not m["file"].startswith("tests/") for m in q_prod["matches"])

    # Cross-repo workspace search (`all`) locates symbols across sibling TANUKURA repos
    q_all = map_query("all", "DiskVolume", limit=8, no_tests=True)
    assert q_all["repo"] == "all"
    assert q_all["repos_scanned"] >= 5
    assert any(m.get("repo") == "tanukura-tui" and m.get("qualname") == "DiskVolume" for m in q_all["matches"])

    ov_all = map_overview("all", no_tests=True)
    assert ov_all["repo"] == "all"
    assert ov_all["repos_scanned"] >= 5
    assert ov_all["symbols_total"] > 1000

