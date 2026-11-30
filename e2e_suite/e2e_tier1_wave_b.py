"""Tier 1 E2E Feature Coverage Tests — Wave B (`WB-01..WB-06`).

Covers Horizon 0 security (`require_bento_token`, loopback CORS, `Host` pinning,
`test_ap_sec_002`), atomic storage (`storage/atomic.py`), `stdio` FD isolation +
16 MiB frame cap + `DUR-05`/`DUR-06`, `key-keep` & `web-weaver` renames/shims,
clean-room `SEED_*` export & `.gitignore` hygiene, and protective licensing split.

All target package imports are intentionally lazy (inside test function bodies) so
`pytest --collect-only` remains clean during concurrent milestone implementation.
"""

from __future__ import annotations

import ast
import importlib.util
import io
import json
import os
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

import pytest

from e2e_suite.e2e_harness import (
    BENTO_ERR_PROTOCOL_CORRUPTION,
    MAX_FRAME_BYTES,
    IsolatedBentoEnv,
    assert_host_pinned,
    assert_loopback_cors,
    frame_message,
    http_request,
    make_test_client,
    parse_framed_messages,
    repo_python_executable,
    resolve_repo_path,
    resolve_tool_path,
    run_cli,
)

pytestmark = [pytest.mark.e2e_tier1, pytest.mark.wave_b]


def _build_isolated_hub_client(isolated_env: IsolatedBentoEnv, port: int) -> Any:
    from tanukura_bento.bus import BentoEventBus
    from tanukura_bento.governance import (
        BentoHubStore,
        IdeaItem,
        KnowledgeRecord,
        RiskCategory,
        RiskItem,
        SignalItem,
    )
    from tanukura_bento.hub_api import create_hub_app
    from tanukura_bento.registry import BentoRegistry

    store = BentoHubStore(db_path=isolated_env.bento_home / "hub.db")
    store.upsert_signal(
        SignalItem(
            id="sig-wb01-1",
            title="WB01 Seed Signal",
            category="protocol_standard",
            summary="Seed",
            domain_leverage=4,
            market_blindspot=4,
        )
    )
    store.upsert_idea(IdeaItem(id="idea-wb01-1", title="WB01 Seed Idea", raw_pitch="Pitch"))
    store.upsert_knowledge(
        KnowledgeRecord(
            id="adr-wb01-1",
            code="ADR-WB01",
            kind="adr",
            title="WB01 Seed ADR",
            context="Context",
        )
    )
    store.upsert_risk(
        RiskItem(
            id="risk-wb01-1",
            title="WB01 Seed Risk",
            affected_products=["bento-hub"],
            shared_contract="Port",
            category=RiskCategory.CONTRACT_DRIFT,
            blast_radius="low",
            mitigation="Mitigate",
            fallback_adapter="None",
            owner="Tester",
            review_cadence="Weekly",
        )
    )
    reg = BentoRegistry(registry_path=isolated_env.bento_home / "registry.json")
    bus = BentoEventBus(db_path=isolated_env.bento_home / "events.db", registry=reg)
    app = create_hub_app(store=store, registry=reg, event_bus=bus, port=port, register_bento=False)
    return make_test_client(app, port=port)


# ---------------------------------------------------------------------------
# WB-01: Horizon 0 Auth (`require_bento_token`), CORS, Host Pinning & AST
# ---------------------------------------------------------------------------


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-01")
def test_wb01_hub_api_13_mutating_routes_enforce_bento_token(
    isolated_env: IsolatedBentoEnv,
    free_port: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WB-01: All 13 mutating `hub_api.py` routes + `/api/bento/events` + `/mcp` require `X-Bento-Token`."""
    from tanukura_bento import hub_api

    monkeypatch.setattr(
        hub_api,
        "run_cluster_doctor",
        lambda **kwargs: {"ok": True, "nodes": [], "total_leaked_daemons": 0},
    )
    client = _build_isolated_hub_client(isolated_env, free_port)

    cases: list[tuple[str, str, dict[str, Any] | None]] = [
        ("POST", "/api/hub/nodes/doctor", {"hosts": []}),
        (
            "POST",
            "/api/hub/signals",
            {
                "id": "sig-wb01-new",
                "title": "New Signal",
                "category": "protocol_standard",
                "summary": "S",
                "domain_leverage": 4,
                "market_blindspot": 3,
            },
        ),
        ("DELETE", "/api/hub/signals/sig-wb01-1", None),
        ("POST", "/api/hub/signals/sig-wb01-new/promote-idea", None),
        ("POST", "/api/hub/ideas", {"id": "idea-wb01-new", "title": "New Idea", "raw_pitch": "P"}),
        ("DELETE", "/api/hub/ideas/idea-wb01-1", None),
        ("POST", "/api/hub/ideas/idea-wb01-new/compile", None),
        (
            "POST",
            "/api/hub/knowledge",
            {"id": "adr-wb01-new", "code": "ADR-NEW", "kind": "adr", "title": "New ADR", "context": "C"},
        ),
        ("DELETE", "/api/hub/knowledge/adr-wb01-1", None),
        (
            "POST",
            "/api/hub/risks",
            {
                "id": "risk-wb01-new",
                "title": "New Risk",
                "affected_products": ["bento-hub"],
                "shared_contract": "Port",
                "category": "contract_drift",
                "blast_radius": "low",
                "mitigation": "Fix",
                "fallback_adapter": "None",
                "owner": "Owner",
                "review_cadence": "Daily",
            },
        ),
        ("DELETE", "/api/hub/risks/risk-wb01-1", None),
        ("POST", "/api/hub/products", {"app_id": "new-app", "name": "New App", "port": 8799, "tagline": "T"}),
        ("POST", "/api/hub/events/publish", {"topic": "wb01.published", "payload": {"ok": True}}),
        ("POST", "/api/bento/events", {"topic": "wb01.evt", "source_app": "tester", "payload": {}}),
        ("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"}),
    ]
    for method, path, body in cases:
        no_auth = http_request(client, method, path, include_auth=False, json=body)
        assert no_auth.status_code == 403, f"{method} {path} allowed unauthenticated request: {no_auth.status_code}"

        bad_auth = http_request(client, method, path, token="wrong-token", json=body)
        assert bad_auth.status_code == 403, f"{method} {path} accepted invalid token"

        ok_resp = http_request(client, method, path, json=body)
        assert ok_resp.status_code == 200, f"{method} {path} failed with valid token: {ok_resp.text}"


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-01")
def test_wb01_standalone_mcp_http_post_requires_token(
    isolated_env: IsolatedBentoEnv,
    free_port: int,
) -> None:
    """WB-01: Standalone MCP HTTP `POST /mcp` requires `X-Bento-Token` while `GET /mcp` stays accessible."""
    from tanukura_bento.mcp_server import create_standalone_mcp_http_app

    app = create_standalone_mcp_http_app(puppy_home=isolated_env.puppy_home, host="127.0.0.1", port=free_port)
    client = make_test_client(app, port=free_port)

    assert http_request(client, "GET", "/mcp", include_auth=False).status_code == 200
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    assert http_request(client, "POST", "/mcp", include_auth=False, json=ping).status_code == 403
    assert http_request(client, "POST", "/mcp", token="invalid", json=ping).status_code == 403
    ok = http_request(client, "POST", "/mcp", json=ping)
    assert ok.status_code == 200
    assert ok.json()["result"] == {}


def _run_peer_app_subproc(
    *,
    repo_key: str,
    src_path: Path,
    script: str,
    isolated_env: IsolatedBentoEnv,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    """Execute a FastAPI `TestClient` check inside the peer repository's own `.venv`."""
    py_exe = repo_python_executable(repo_key)
    suite_root = resolve_repo_path("tanukura-bento-suite")
    run_env = dict(isolated_env.env)
    extra_paths = [str(src_path), str(suite_root), str(suite_root / "src")]
    existing_pp = run_env.get("PYTHONPATH", "")
    if existing_pp:
        extra_paths.append(existing_pp)
    run_env["PYTHONPATH"] = os.pathsep.join(extra_paths)
    run_env["PYTHONUTF8"] = "1"
    run_env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [str(py_exe), "-c", script],
        env=run_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _peer_app_factory_snippet(label: str, port: int, vm_db_path: Path) -> str:
    if label == "model-mapper":
        return (
            "from model_mapper.api.app import create_app\n"
            f"app = create_app(host='127.0.0.1', port={port}, register_bento=False)\n"
        )
    if label == "pr-proctor":
        return (
            "from pr_proctor.api import create_app\n"
            f"app = create_app(start_worker=False, host='127.0.0.1', port={port}, register_bento=False)\n"
        )
    if label == "stream-steward":
        return (
            "from stream_steward.api import create_app\n"
            f"app = create_app(host='127.0.0.1', port={port}, register_bento=False)\n"
        )
    if label == "vm-vanguard":
        return (
            "from pathlib import Path\n"
            "from vm_vanguard.bento_bridge import create_vm_vanguard_app\n"
            "from vm_vanguard.manager import VmVanguardManager\n"
            f"vm_mgr = VmVanguardManager(db_path=Path({str(vm_db_path)!r}))\n"
            f"app = create_vm_vanguard_app(manager=vm_mgr, host='127.0.0.1', port={port}, register_bento=False)\n"
        )
    raise ValueError(f"Unknown peer app label: {label!r}")


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-01")
def test_wb01_peer_apps_mutating_routes_require_token(
    isolated_env: IsolatedBentoEnv,
    free_port: int,
) -> None:
    """WB-01: Peer FastAPI apps (`model-mapper`, `pr-proctor`, `stream-steward`, `vm-vanguard`) require token."""
    checks: list[tuple[str, str, Path, str, str, dict[str, Any]]] = [
        (
            "model-mapper",
            "model-mapper",
            resolve_repo_path("model-mapper") / "src",
            "POST",
            "/api/logs/verbose",
            {"verbose": False},
        ),
        (
            "pr-proctor",
            "pr-proctor",
            resolve_repo_path("pr-proctor") / "src",
            "PUT",
            "/api/settings",
            {"auto_yield": True},
        ),
        (
            "stream-steward",
            "stream-steward",
            resolve_repo_path("stream-steward") / "src",
            "PUT",
            "/api/settings",
            {"publish_bento_events": False},
        ),
        (
            "vm-vanguard",
            "tanukura-tools",
            resolve_tool_path("vm-vanguard") / "src",
            "POST",
            "/api/vms/memory/reclaim",
            {"reason": "wb01", "only_auto_yieldable": True},
        ),
    ]
    for label, repo_key, src_path, method, path, payload in checks:
        factory_code = _peer_app_factory_snippet(label, free_port, isolated_env.tmp_dir / f"{label}_auth.db")
        script = f"""
from e2e_suite.e2e_harness import http_request, make_test_client
{factory_code}
client = make_test_client(app, port={free_port})
unauth = http_request(client, {method!r}, {path!r}, include_auth=False, json={payload!r})
assert unauth.status_code == 403, f"{label} {method} {path} must reject missing token, got {{unauth.status_code}}"
authed = http_request(client, {method!r}, {path!r}, json={payload!r})
assert authed.status_code < 400, f"{label} {method} {path} rejected valid token: {{authed.text}}"
evt_unauth = http_request(
    client,
    "POST",
    "/api/bento/events",
    include_auth=False,
    json={{"topic": "wb01.ping", "source_app": "e2e", "payload": {{}}}},
)
assert evt_unauth.status_code == 403, f"{label} POST /api/bento/events must reject missing token"
"""
        proc = _run_peer_app_subproc(
            repo_key=repo_key,
            src_path=src_path,
            script=script,
            isolated_env=isolated_env,
        )
        assert proc.returncode == 0, f"{label} WB-01 token check failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-01")
def test_wb01_all_5_apps_enforce_loopback_only_cors(
    isolated_env: IsolatedBentoEnv,
    free_port: int,
) -> None:
    """WB-01: Hub, standalone MCP, and all 4 peer FastAPI apps enforce exact loopback CORS (never `*`)."""
    from tanukura_bento.mcp_server import create_standalone_mcp_http_app

    origin = f"http://127.0.0.1:{free_port}"
    host_hdr = f"127.0.0.1:{free_port}"

    in_process_targets = [
        (_build_isolated_hub_client(isolated_env, free_port), "/api/bento/manifest"),
        (
            make_test_client(
                create_standalone_mcp_http_app(puppy_home=isolated_env.puppy_home, host="127.0.0.1", port=free_port),
                port=free_port,
            ),
            "/mcp",
        ),
    ]
    for client, path in in_process_targets:
        assert_loopback_cors(client, path, allowed_origin=origin, host_header=host_hdr)

    peer_targets: list[tuple[str, str, Path]] = [
        ("model-mapper", "model-mapper", resolve_repo_path("model-mapper") / "src"),
        ("pr-proctor", "pr-proctor", resolve_repo_path("pr-proctor") / "src"),
        ("stream-steward", "stream-steward", resolve_repo_path("stream-steward") / "src"),
        ("vm-vanguard", "tanukura-tools", resolve_tool_path("vm-vanguard") / "src"),
    ]
    for label, repo_key, src_path in peer_targets:
        factory_code = _peer_app_factory_snippet(label, free_port, isolated_env.tmp_dir / f"{label}_cors.db")
        script = f"""
from e2e_suite.e2e_harness import assert_loopback_cors, make_test_client
{factory_code}
client = make_test_client(app, port={free_port})
assert_loopback_cors(client, "/api/bento/manifest", allowed_origin={origin!r}, host_header={host_hdr!r})
"""
        proc = _run_peer_app_subproc(
            repo_key=repo_key,
            src_path=src_path,
            script=script,
            isolated_env=isolated_env,
        )
        assert proc.returncode == 0, f"{label} CORS check failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-01")
def test_wb01_all_5_apps_enforce_host_header_pinning(
    isolated_env: IsolatedBentoEnv,
    free_port: int,
) -> None:
    """WB-01: Hub, standalone MCP, and all 4 peer FastAPI apps reject `Host: evil.example` with HTTP 403."""
    from tanukura_bento.mcp_server import create_standalone_mcp_http_app

    host_hdr = f"127.0.0.1:{free_port}"
    in_process_targets = [
        (_build_isolated_hub_client(isolated_env, free_port), "/api/bento/manifest"),
        (
            make_test_client(
                create_standalone_mcp_http_app(puppy_home=isolated_env.puppy_home, host="127.0.0.1", port=free_port),
                port=free_port,
            ),
            "/mcp",
        ),
    ]
    for client, path in in_process_targets:
        assert_host_pinned(client, path, evil_host="evil.example", trusted_host=host_hdr)

    peer_targets: list[tuple[str, str, Path]] = [
        ("model-mapper", "model-mapper", resolve_repo_path("model-mapper") / "src"),
        ("pr-proctor", "pr-proctor", resolve_repo_path("pr-proctor") / "src"),
        ("stream-steward", "stream-steward", resolve_repo_path("stream-steward") / "src"),
        ("vm-vanguard", "tanukura-tools", resolve_tool_path("vm-vanguard") / "src"),
    ]
    for label, repo_key, src_path in peer_targets:
        factory_code = _peer_app_factory_snippet(label, free_port, isolated_env.tmp_dir / f"{label}_host.db")
        script = f"""
from e2e_suite.e2e_harness import assert_host_pinned, make_test_client
{factory_code}
client = make_test_client(app, port={free_port})
assert_host_pinned(client, "/api/bento/manifest", evil_host="evil.example", trusted_host={host_hdr!r})
"""
        proc = _run_peer_app_subproc(
            repo_key=repo_key,
            src_path=src_path,
            script=script,
            isolated_env=isolated_env,
        )
        assert proc.returncode == 0, f"{label} Host-pinning check failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-01")
def test_wb01_ast_ap_sec_002_all_mutating_routes_and_no_wildcard_cors() -> None:
    """WB-01: AST audit across all 5 apps + `test_ap_sec_002` regression test exists in `tests/`."""
    bento_src = resolve_repo_path("tanukura-bento-suite") / "src" / "tanukura_bento"
    files = [
        bento_src / "hub_api.py",
        bento_src / "mcp_server.py",
        bento_src / "fastapi_kit.py",
        resolve_repo_path("model-mapper") / "src" / "model_mapper" / "api" / "app.py",
        resolve_repo_path("pr-proctor") / "src" / "pr_proctor" / "api.py",
        resolve_repo_path("stream-steward") / "src" / "stream_steward" / "api.py",
        resolve_tool_path("vm-vanguard") / "src" / "vm_vanguard" / "bento_bridge.py",
    ]

    mutating_methods = {"post", "put", "delete", "patch"}
    for path in files:
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "add_middleware":
                for kw in node.keywords:
                    if kw.arg == "allow_origins" and isinstance(kw.value, ast.List):
                        for elt in kw.value.elts:
                            assert not (isinstance(elt, ast.Constant) and elt.value == "*"), (
                                f"Wildcard CORS '*' found in {path}:{node.lineno}"
                            )
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in node.decorator_list:
                    if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute):
                        if dec.func.attr in mutating_methods:
                            dec_src = ast.unparse(dec)
                            fn_args_src = ast.unparse(node.args)
                            assert "require_bento_token" in dec_src or "require_bento_token" in fn_args_src, (
                                f"Mutating route {path.name}:{node.lineno} ({node.name}) missing require_bento_token"
                            )

    tests_dir = resolve_repo_path("tanukura-bento-suite") / "tests"
    has_ap_sec_002 = False
    for test_file in tests_dir.rglob("test_*.py"):
        tree = ast.parse(test_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and "test_ap_sec_002" in node.name:
                has_ap_sec_002 = True
                break
        if has_ap_sec_002:
            break
    assert has_ap_sec_002 is True, "Expected `test_ap_sec_002` AST regression test in tanukura-bento-suite/tests/"


# ---------------------------------------------------------------------------
# WB-02: Atomic Storage (`storage/atomic.py`, `DUR-07`)
# ---------------------------------------------------------------------------


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-02")
def test_wb02_atomic_write_text_and_bytes_roundtrip_no_tmp(tmp_path: Path) -> None:
    """WB-02: `atomic_write_text` & `atomic_write_bytes` write nested targets atomically with zero `.tmp` files."""
    from tanukura_bento.storage.atomic import atomic_write_bytes, atomic_write_text

    txt_path = tmp_path / "nested" / "state.json"
    atomic_write_text(txt_path, '{"ok": true}\n')
    assert txt_path.read_text(encoding="utf-8") == '{"ok": true}\n'

    bin_path = tmp_path / "nested" / "card.png"
    blob = b"\x89PNG\r\n\x1a\n\x00\x01\x02"
    atomic_write_bytes(bin_path, blob)
    assert bin_path.read_bytes() == blob
    assert sorted(p.name for p in txt_path.parent.iterdir()) == ["card.png", "state.json"]


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-02")
def test_wb02_atomic_file_writer_rolls_back_on_error(tmp_path: Path) -> None:
    """WB-02: `AtomicFileWriter` preserves prior file contents and removes temp files when an exception occurs."""
    from tanukura_bento.storage.atomic import AtomicFileWriter, atomic_write_text

    work_dir = tmp_path / "wb02_rollback"
    work_dir.mkdir(parents=True, exist_ok=True)
    target = work_dir / "state.json"
    atomic_write_text(target, '{"v":1}\n')

    with pytest.raises(RuntimeError, match="abort"):
        with AtomicFileWriter(target) as fh:
            fh.write('{"v":2,"corrupt":')
            raise RuntimeError("abort")

    assert target.read_text(encoding="utf-8") == '{"v":1}\n'
    assert [p.name for p in work_dir.iterdir()] == ["state.json"]


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-02")
def test_wb02_atomic_write_fsync_before_os_replace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """WB-02: `atomic_write_text` executes `os.fsync` before `os.replace` with temp file in target directory."""
    from tanukura_bento.storage import atomic as atomic_mod

    target = tmp_path / "ordered.txt"
    events: list[str] = []
    real_fsync = atomic_mod.os.fsync
    real_replace = atomic_mod.os.replace

    def spy_fsync(fd: int) -> None:
        events.append("fsync")
        real_fsync(fd)

    def spy_replace(src: Any, dst: Any) -> None:
        assert "fsync" in events
        assert Path(src).parent == Path(dst).parent
        events.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr(atomic_mod.os, "fsync", spy_fsync)
    monkeypatch.setattr(atomic_mod.os, "replace", spy_replace)
    atomic_mod.atomic_write_text(target, "durable\n")
    assert events == ["fsync", "replace"]


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-02")
def test_wb02_persistent_bento_writers_leave_zero_tmp_files(isolated_env: IsolatedBentoEnv) -> None:
    """WB-02: `auth.get_bento_token`, `BentoRegistry.register`, and `save_config` leave zero `.tmp` leftovers."""
    from tanukura_bento import auth
    from tanukura_bento.code_puppy.catalog import load_config, save_config
    from tanukura_bento.manifest import BentoAppManifest
    from tanukura_bento.registry import BentoRegistry

    with IsolatedBentoEnv(isolated_env.root / "no_env_tok", set_token_env=False) as clean_env:
        tok = auth.get_bento_token()
        assert tok
        assert (clean_env.bento_home / "auth.token").is_file()

        reg = BentoRegistry(registry_path=clean_env.bento_home / "registry.json")
        reg.register(BentoAppManifest(app_id="wb02-box", name="WB02 Box", base_url="http://127.0.0.1:8799", port=8799))
        cfg = load_config(clean_env.puppy_home)
        cfg_path = save_config(cfg, clean_env.puppy_home)
        assert cfg_path.is_file()

        assert list(clean_env.bento_home.rglob("*.tmp")) == []
        assert list(clean_env.puppy_home.rglob("*.tmp")) == []


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-02")
def test_wb02_ast_ap_dur_001_no_raw_writes_outside_atomic() -> None:
    """WB-02: AST `AP-DUR-001` confirms zero raw `.write_text`, `.write_bytes`, `os.replace`, `Path.replace`."""
    src_root = resolve_repo_path("tanukura-bento-suite") / "src" / "tanukura_bento"
    violations: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        rel = py_file.relative_to(src_root).as_posix()
        if rel == "storage/atomic.py":
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute):
                if func.attr in ("write_text", "write_bytes"):
                    violations.append(f"{rel}:{node.lineno}:.{func.attr}")
                elif func.attr == "replace":
                    is_os_replace = isinstance(func.value, ast.Name) and func.value.id == "os"
                    is_path_replace = len(node.args) == 1 and not is_os_replace
                    if is_os_replace or is_path_replace:
                        violations.append(f"{rel}:{node.lineno}:.replace")
    assert violations == [], f"Raw non-atomic persistent writes found: {violations}"


# ---------------------------------------------------------------------------
# WB-03: `stdio` FD Isolation, 16 MiB Frame Cap, `DUR-05`, `DUR-06`
# ---------------------------------------------------------------------------


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-03")
def test_wb03_stdio_mcp_fd1_isolation_redirects_noise_to_stderr(isolated_env: IsolatedBentoEnv) -> None:
    """WB-03: `run_stdio_mcp_server` isolates FD 1 so `print()` and `os.write(1, ...)` go only to `stderr`."""
    script = """
import os
from pathlib import Path
from tanukura_bento import mcp_server

orig_handle = mcp_server.BentoMCPDispatcher.handle_jsonrpc_message

def noisy_handle(self, msg):
    print("py-leak")
    os.write(1, b"fd1-leak\\n")
    return orig_handle(self, msg)

mcp_server.BentoMCPDispatcher.handle_jsonrpc_message = noisy_handle
raise SystemExit(mcp_server.run_stdio_mcp_server(puppy_home=Path(os.environ["TANUKURA_PUPPY_HOME"]), watch_interval_sec=0.0))
"""
    stdin_bytes = frame_message(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        include_content_type=False,
    ) + frame_message({"jsonrpc": "2.0", "id": 2, "method": "ping"}, include_content_type=False)

    py_exe = repo_python_executable("tanukura-bento-suite")
    proc = subprocess.run(
        [str(py_exe), "-c", script],
        input=stdin_bytes,
        env=isolated_env.env,
        capture_output=True,
        timeout=15.0,
        check=True,
    )
    assert b"py-leak" not in proc.stdout
    assert b"fd1-leak" not in proc.stdout
    assert b"py-leak" in proc.stderr
    assert b"fd1-leak" in proc.stderr

    frames, remainder = parse_framed_messages(proc.stdout)
    assert remainder == b""
    assert len(frames) == 2
    assert frames[0]["id"] == 1
    assert frames[1] == {"jsonrpc": "2.0", "id": 2, "result": {}}


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-03")
def test_wb03_runtime_worker_fd1_isolation_and_json_result(isolated_env: IsolatedBentoEnv) -> None:
    """WB-03: `runtime._run_worker_call_cli` isolates FD 1 and emits a single clean `Content-Length` frame."""
    script = """
import os
from tanukura_bento import runtime

def noisy_collect(*args, **kwargs):
    def _tool(text: str) -> dict:
        print("worker-py-leak")
        os.write(1, b"c-ext-leak\\n")
        return {"ok": True, "echo": text}
    return {
        "noisy_tool": runtime.RegisteredCartridgeTool(
            name="noisy_tool",
            cartridge_id="chroma-canon",
            cartridge_name="Chroma Canon",
            func=_tool,
            is_vision=False,
            description="test",
            input_schema={"type": "object"},
        )
    }

runtime.collect_all_cartridge_tools = noisy_collect
raise SystemExit(runtime._run_worker_call_cli())
"""
    req_bytes = frame_message({"tool": "noisy_tool", "arguments": {"text": "狸-ok"}}, include_content_type=False)
    py_exe = repo_python_executable("tanukura-bento-suite")
    proc = subprocess.run(
        [str(py_exe), "-c", script],
        input=req_bytes,
        env=isolated_env.env,
        capture_output=True,
        timeout=15.0,
        check=True,
    )
    assert b"c-ext-leak" not in proc.stdout
    assert b"worker-py-leak" not in proc.stdout
    assert b"c-ext-leak" in proc.stderr
    assert b"worker-py-leak" in proc.stderr

    frames, remainder = parse_framed_messages(proc.stdout)
    assert remainder == b""
    assert len(frames) == 1
    assert frames[0]["result"] == {"ok": True, "echo": "狸-ok"}


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-03")
def test_wb03_16mib_frame_cap_enforced_on_stdio_and_http(
    isolated_env: IsolatedBentoEnv,
    free_port: int,
) -> None:
    """WB-03: `16 MiB` `MAX_FRAME_BYTES` rejects oversized `stdio` & HTTP `/mcp` requests with `-32090`."""
    from tanukura_bento.mcp_server import (
        BENTO_ERR_PROTOCOL_CORRUPTION as MCP_CORRUPTION,
    )
    from tanukura_bento.mcp_server import (
        MAX_FRAME_BYTES as MCP_MAX_BYTES,
    )
    from tanukura_bento.mcp_server import (
        create_standalone_mcp_http_app,
        run_stdio_mcp_server,
    )

    assert MCP_MAX_BYTES == MAX_FRAME_BYTES == 16 * 1024 * 1024
    assert MCP_CORRUPTION == BENTO_ERR_PROTOCOL_CORRUPTION == -32090

    in_cl = io.StringIO(f"Content-Length: {MAX_FRAME_BYTES + 1}\r\n\r\n")
    out_cl = io.StringIO()
    run_stdio_mcp_server(puppy_home=isolated_env.puppy_home, stdin=in_cl, stdout=out_cl, watch_interval_sec=0.0)
    frames, rem = parse_framed_messages(out_cl.getvalue().encode("utf-8"))
    assert rem == b""
    assert len(frames) == 1
    assert frames[0]["error"]["code"] == -32090

    app = create_standalone_mcp_http_app(puppy_home=isolated_env.puppy_home, host="127.0.0.1", port=free_port)
    client = make_test_client(app, port=free_port)
    oversized = b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"pad":"' + (b"a" * MAX_FRAME_BYTES) + b'"}}'
    resp = client.post(
        "/mcp",
        content=oversized,
        headers={"Content-Type": "application/json", "X-Bento-Token": isolated_env.token},
    )
    assert resp.status_code == 413
    assert resp.json()["error"]["code"] == -32090


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-03")
def test_wb03_dur05_env_scrubbing_and_argv_secret_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    """WB-03: `DUR-05` scrubs secrets from worker child env and rejects secret flags in `argv`."""
    from tanukura_bento.runtime import run_contained_subprocess, scrub_worker_env, validate_worker_argv

    monkeypatch.setenv("BENTO_TOKEN", "secret-bento")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret")
    monkeypatch.setenv("TANUKURA_TOOLS_ROOT", str(resolve_repo_path("tanukura-tools")))

    cleaned = scrub_worker_env()
    for secret in ("BENTO_TOKEN", "OPENAI_API_KEY", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY"):
        assert secret not in cleaned
    assert "TANUKURA_TOOLS_ROOT" in cleaned

    for bad_argv in (
        ["python", "--token", "abc"],
        ["python", "--api-key=sk-1"],
        ["python", "BENTO_TOKEN=abc"],
        ["python", "-k", "secret"],
        ["python", "-p", "secret"],
    ):
        with pytest.raises(ValueError):
            validate_worker_argv(bad_argv)

    probe = run_contained_subprocess(
        [
            sys.executable,
            "-c",
            "import json, os; print(json.dumps({k: k in os.environ for k in "
            "('BENTO_TOKEN','OPENAI_API_KEY','GITHUB_TOKEN','AWS_SECRET_ACCESS_KEY','TANUKURA_TOOLS_ROOT')}))",
        ],
        timeout_sec=10.0,
    )
    assert probe.returncode == 0
    seen = json.loads(probe.stdout.decode("utf-8"))
    assert seen["BENTO_TOKEN"] is False
    assert seen["OPENAI_API_KEY"] is False
    assert seen["GITHUB_TOKEN"] is False
    assert seen["AWS_SECRET_ACCESS_KEY"] is False
    assert seen["TANUKURA_TOOLS_ROOT"] is True


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-03")
def test_wb03_dur06_process_tree_containment_kills_grandchild(tmp_path: Path) -> None:
    """WB-03: `DUR-06` Win32 Job Object / POSIX process-group containment kills grandchild on timeout."""
    from tanukura_bento.registry import _pid_alive
    from tanukura_bento.runtime import run_contained_subprocess

    pid_file = tmp_path / "grandchild.pid"
    child_code = (
        "import pathlib, subprocess, sys, time; "
        "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(gc.pid), encoding='utf-8'); "
        "time.sleep(60)"
    )
    with pytest.raises(subprocess.TimeoutExpired):
        run_contained_subprocess([sys.executable, "-c", child_code], timeout_sec=1.5)

    assert pid_file.is_file()
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 1.5
    while _pid_alive(grandchild_pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _pid_alive(grandchild_pid) is False


# ---------------------------------------------------------------------------
# WB-04: `savage-keys` -> `key-keep` & `savage-web` -> `web-weaver` Repair
# ---------------------------------------------------------------------------


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-04")
def test_wb04_key_keep_primary_package_cli_and_savage_keys_shim(
    isolated_env: IsolatedBentoEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WB-04: `key-keep` primary package/CLI works and `savage_keys` / `savage-keys` shims remain functional."""
    kk_root = resolve_repo_path("key-keep")
    toml_data = tomllib.loads((kk_root / "pyproject.toml").read_text(encoding="utf-8"))
    assert toml_data["project"]["name"] == "key-keep"

    monkeypatch.syspath_prepend(str(kk_root / "src"))
    import key_keep
    import savage_keys

    assert hasattr(key_keep, "KeyringVault")
    assert hasattr(key_keep, "CredentialPolicyStore")
    assert hasattr(key_keep, "KeyManifest")
    assert savage_keys.KeyringVault is key_keep.KeyringVault

    assert run_cli(["key-keep", "--help"], env=isolated_env.env).returncode == 0
    assert run_cli(["savage-keys", "--help"], env=isolated_env.env).returncode == 0


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-04")
def test_wb04_web_weaver_primary_package_cli_and_savage_web_shim(
    isolated_env: IsolatedBentoEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WB-04: `web-weaver` primary package/CLI works and `savage_web` / `savage-web` shims remain functional."""
    kk_root = resolve_repo_path("key-keep")
    ww_root = resolve_repo_path("web-weaver")
    toml_data = tomllib.loads((ww_root / "pyproject.toml").read_text(encoding="utf-8"))
    assert toml_data["project"]["name"] == "web-weaver"

    monkeypatch.syspath_prepend(str(kk_root / "src"))
    monkeypatch.syspath_prepend(str(ww_root / "src"))
    import savage_web
    import web_weaver
    from web_weaver import connectivity, pipeline, registry  # noqa: F401

    assert hasattr(web_weaver, "vault")
    assert savage_web is not None

    assert run_cli(["web-weaver", "--help"], env=isolated_env.env).returncode == 0
    assert run_cli(["savage-web", "--help"], env=isolated_env.env).returncode == 0


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-04")
def test_wb04_web_weaver_deduplicates_credentials_and_removes_egg_info(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WB-04: `web-weaver` depends on `key-keep` with zero duplicated `credentials/` or tracked `.egg-info`."""
    kk_root = resolve_repo_path("key-keep")
    ww_root = resolve_repo_path("web-weaver")
    toml_data = tomllib.loads((ww_root / "pyproject.toml").read_text(encoding="utf-8"))
    deps = [str(d) for d in toml_data["project"].get("dependencies", [])]
    assert any(d.startswith("key-keep") for d in deps), f"Expected key-keep dependency in {deps!r}"

    assert not (ww_root / "src" / "savage_web" / "credentials").exists()
    assert not (ww_root / "src" / "web_weaver" / "credentials").exists()
    assert not (ww_root / "src" / "savage_web.egg-info").exists()

    monkeypatch.syspath_prepend(str(kk_root / "src"))
    monkeypatch.syspath_prepend(str(ww_root / "src"))
    from key_keep.store import KeyringVault
    from web_weaver import vault as ww_vault

    assert ww_vault.KeyringVault is KeyringVault


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-04")
def test_wb04_key_keep_isolated_vault_store_and_shim_parity(
    isolated_env: IsolatedBentoEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WB-04: `key_keep.KeyringVault` and `savage_keys.KeyringVault` store/retrieve secrets in isolated storage."""
    kk_root = resolve_repo_path("key-keep")
    monkeypatch.syspath_prepend(str(kk_root / "src"))
    monkeypatch.setenv("KEY_KEEP_MASTER_KEY", "e2e-test-master-passphrase")

    import key_keep
    import savage_keys

    require_vetted_aead = importlib.util.find_spec("cryptography") is not None

    vault = key_keep.KeyringVault(
        service="e2e-wb04",
        os_secrets_dir=isolated_env.tmp_dir / "os_secrets",
        shared_vault_dir=isolated_env.tmp_dir / "shared_vault",
        use_os_native=False,
        allow_env=False,
        require_vetted_aead=require_vetted_aead,
    )
    res = vault.set("TEST_API_KEY", "secret-val-42")
    assert res.ok is True
    assert vault.get("TEST_API_KEY") == "secret-val-42"

    shim_vault = savage_keys.KeyringVault(
        service="e2e-wb04",
        os_secrets_dir=isolated_env.tmp_dir / "os_secrets",
        shared_vault_dir=isolated_env.tmp_dir / "shared_vault",
        use_os_native=False,
        allow_env=False,
        require_vetted_aead=require_vetted_aead,
    )
    assert shim_vault.get("TEST_API_KEY") == "secret-val-42"


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-04")
def test_wb04_checklists_and_playbooks_updated_to_key_keep_and_web_weaver() -> None:
    """WB-04: `APP_CHECKLIST.md` and Zone 0 playbooks use `key-keep` / `web-weaver` without legacy primary refs."""
    suite_root = resolve_repo_path("tanukura-bento-suite")
    for rel in ("standards/APP_CHECKLIST.md", "tests/standards/APP_CHECKLIST.md"):
        content = (suite_root / rel).read_text(encoding="utf-8")
        assert "key-keep" in content
        for legacy in ("savage-keys", "savage_keys", "savage-web", "savage_web"):
            assert legacy not in content

    playbooks_dir = resolve_repo_path("tanukura-suite-private") / "playbooks"
    playbook_text = "\n".join(p.read_text(encoding="utf-8") for p in sorted(playbooks_dir.glob("*.md")))
    assert "key-keep" in playbook_text
    assert "web-weaver" in playbook_text


# ---------------------------------------------------------------------------
# WB-05: Clean-Room `SEED_*` Export & `.gitignore` Hygiene
# ---------------------------------------------------------------------------


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-05")
def test_wb05_founder_seeds_exported_to_suite_private() -> None:
    """WB-05: Exported founder `SEED_*` files exist in `tanukura-suite-private/seeds/`."""
    seeds_dir = resolve_repo_path("tanukura-suite-private") / "seeds"
    py_file = seeds_dir / "founder_governance_seeds.py"
    json_file = seeds_dir / "founder_governance_seeds.json"
    assert py_file.is_file()
    assert json_file.is_file()

    json_data = json.loads(json_file.read_text(encoding="utf-8"))
    for key in ("SEED_PRODUCTS", "SEED_KNOWLEDGE", "SEED_SIGNALS", "SEED_RISKS", "SEED_IDEAS"):
        assert key in json_data and len(json_data[key]) >= 1


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-05")
def test_wb05_governance_py_uses_generic_clean_room_fixtures() -> None:
    """WB-05: `governance.py` exports non-empty clean-room `SEED_*` lists with zero founder-private strings."""
    from tanukura_bento import governance

    for attr in ("SEED_PRODUCTS", "SEED_KNOWLEDGE", "SEED_SIGNALS", "SEED_RISKS", "SEED_IDEAS"):
        items = getattr(governance, attr)
        assert isinstance(items, list) and len(items) >= 1

    gov_text = (resolve_repo_path("tanukura-bento-suite") / "src" / "tanukura_bento" / "governance.py").read_text(
        encoding="utf-8"
    )
    for founder_term in ("DGX Spark", "SmolvmCliBackend", "Prism PR reviews", "samuri"):
        assert founder_term not in gov_text, f"Founder-private term {founder_term!r} still in governance.py"


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-05")
def test_wb05_hub_store_and_overview_work_with_clean_room_seeds(
    isolated_env: IsolatedBentoEnv,
    free_port: int,
) -> None:
    """WB-05: `BentoHubStore` and `GET /api/hub/overview` populate cleanly from clean-room seeds."""
    from tanukura_bento.bus import BentoEventBus
    from tanukura_bento.governance import BentoHubStore
    from tanukura_bento.hub_api import create_hub_app
    from tanukura_bento.registry import BentoRegistry

    store = BentoHubStore(db_path=isolated_env.bento_home / "hub.db")
    reg = BentoRegistry(registry_path=isolated_env.bento_home / "registry.json")
    bus = BentoEventBus(db_path=isolated_env.bento_home / "events.db", registry=reg)
    app = create_hub_app(store=store, registry=reg, event_bus=bus, port=free_port, register_bento=False)
    client = make_test_client(app, port=free_port)

    resp = http_request(client, "GET", "/api/hub/overview")
    assert resp.status_code == 200
    data = resp.json()
    assert data["counts"]["products"] >= 1
    assert data["counts"]["knowledge"] >= 1
    assert len(data["signals"]) >= 1
    assert len(data["ideas"]) >= 1
    assert len(data["risks"]) >= 1


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-05")
def test_wb05_bento_suite_gitignore_removes_big_brain_concepts() -> None:
    """WB-05: `tanukura-bento-suite/.gitignore` contains zero `big-brain-concepts` breadcrumbs."""
    gitignore = (resolve_repo_path("tanukura-bento-suite") / ".gitignore").read_text(encoding="utf-8")
    assert "big-brain-concepts" not in gitignore


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-05")
def test_wb05_clean_room_seed_models_validate_against_pydantic_schemas() -> None:
    """WB-05: Every clean-room `SEED_*` record round-trips through its Pydantic model cleanly."""
    from tanukura_bento.governance import (
        SEED_IDEAS,
        SEED_KNOWLEDGE,
        SEED_PRODUCTS,
        SEED_RISKS,
        SEED_SIGNALS,
        IdeaItem,
        KnowledgeRecord,
        ProductTrack,
        RiskItem,
        SignalItem,
    )

    pairs = (
        (ProductTrack, SEED_PRODUCTS),
        (KnowledgeRecord, SEED_KNOWLEDGE),
        (SignalItem, SEED_SIGNALS),
        (RiskItem, SEED_RISKS),
        (IdeaItem, SEED_IDEAS),
    )
    for model_cls, items in pairs:
        assert len(items) >= 1
        for item in items:
            validated = model_cls.model_validate(item.model_dump())
            assert validated.model_dump() == item.model_dump()


# ---------------------------------------------------------------------------
# WB-06: Protective Licensing Split & Playbook 05/06 Update
# ---------------------------------------------------------------------------


def _read_pyproject_license(data: dict[str, Any]) -> str:
    lic = data.get("project", {}).get("license")
    if isinstance(lic, dict):
        return str(lic.get("text") or lic.get("file") or "")
    return str(lic or "")


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-06")
def test_wb06_open_spec_sockets_and_tui_carry_permissive_licenses() -> None:
    """WB-06: `tanukura-sockets` (`Apache-2.0`), `tanukura-tui` (`MIT`), and spec headers stay permissive."""
    sockets_root = resolve_repo_path("tanukura-sockets")
    sockets_lic = (sockets_root / "LICENSE").read_text(encoding="utf-8")
    assert "Apache License" in sockets_lic and "Version 2.0" in sockets_lic
    sockets_toml = tomllib.loads((sockets_root / "pyproject.toml").read_text(encoding="utf-8"))
    assert _read_pyproject_license(sockets_toml) == "Apache-2.0"

    tui_root = resolve_repo_path("tanukura-tui")
    tui_lic = (tui_root / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in tui_lic
    tui_toml = tomllib.loads((tui_root / "pyproject.toml").read_text(encoding="utf-8"))
    assert _read_pyproject_license(tui_toml) == "MIT"

    suite_root = resolve_repo_path("tanukura-bento-suite")
    spec_candidates = (
        suite_root / "src" / "tanukura_bento" / "spec",
        suite_root / "src" / "tanukura_spec",
        suite_root / "tanukura-spec",
        suite_root.parent / "tanukura-spec",
    )
    for spec_dir in spec_candidates:
        if spec_dir.is_dir():
            spec_texts = "\n".join(p.read_text(encoding="utf-8") for p in spec_dir.rglob("*.py"))
            pyproject_candidates = (spec_dir / "pyproject.toml", spec_dir.parent / "pyproject.toml")
            has_apache = "Apache-2.0" in spec_texts or any(
                p.is_file() and "Apache-2.0" in p.read_text(encoding="utf-8") for p in pyproject_candidates
            )
            assert has_apache is True, f"Expected Apache-2.0 licensing in {spec_dir}"


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-06")
def test_wb06_product_repos_retain_protective_agpl_or_proprietary_licenses() -> None:
    """WB-06: Product repos retain protective `AGPL-3.0-only` or `Proprietary` licensing."""
    agpl_repos = [
        resolve_repo_path("tanukura-bento-suite"),
        resolve_repo_path("tanukura-tools"),
        resolve_repo_path("model-mapper"),
        resolve_repo_path("pr-proctor"),
        resolve_repo_path("stream-steward"),
    ]
    for repo in agpl_repos:
        lic_file = repo / "LICENSE"
        assert lic_file.is_file()
        assert "GNU AFFERO GENERAL PUBLIC LICENSE" in lic_file.read_text(encoding="utf-8")
        toml_file = repo / "pyproject.toml"
        if toml_file.is_file():
            data = tomllib.loads(toml_file.read_text(encoding="utf-8"))
            assert _read_pyproject_license(data) == "AGPL-3.0-only", f"{repo.name}: {data.get('project', {}).get('license')!r}"

    for prop_name in ("key-keep", "web-weaver"):
        data = tomllib.loads((resolve_repo_path(prop_name) / "pyproject.toml").read_text(encoding="utf-8"))
        assert _read_pyproject_license(data) == "Proprietary"


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-06")
def test_wb06_playbook_05_documents_protective_licensing_split() -> None:
    """WB-06: Playbook 05 documents `Apache-2.0` (spec/sockets), `MIT` (tui), and `AGPL-3.0-only`/`Proprietary` products."""
    pb05 = (
        resolve_repo_path("tanukura-suite-private")
        / "playbooks"
        / "05_enterprise_commercialization_and_licensing.md"
    ).read_text(encoding="utf-8")
    for token in (
        "Apache-2.0",
        "tanukura-spec",
        "tanukura-sockets",
        "MIT",
        "tanukura-tui",
        "AGPL-3.0-only",
        "tanukura-bento-suite",
        "tanukura-tools",
        "model-mapper",
        "pr-proctor",
        "stream-steward",
        "Proprietary",
        "key-keep",
        "web-weaver",
    ):
        assert token in pb05, f"Playbook 05 missing licensing split token {token!r}"


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-06")
def test_wb06_playbook_06_documents_protective_licensing_split() -> None:
    """WB-06: Playbook 06 Horizon 0 notes reflect protective split without blanket relicensing of product repos."""
    pb06 = (
        resolve_repo_path("tanukura-suite-private")
        / "playbooks"
        / "06_execution_roadmap_and_strangler_refactor.md"
    ).read_text(encoding="utf-8")
    for token in ("Apache-2.0", "tanukura-spec", "tanukura-sockets", "MIT", "tanukura-tui", "AGPL-3.0-only", "Proprietary"):
        assert token in pb06


@pytest.mark.e2e_tier1
@pytest.mark.wave_b
@pytest.mark.feature("WB-06")
def test_wb06_no_agpl_contamination_in_sockets_or_tui() -> None:
    """WB-06: `tanukura-sockets` and `tanukura-tui` contain zero `AGPL` or `GNU AFFERO` license strings."""
    skip_dirs = {".venv", ".git", "__pycache__", ".pytest_tmp", ".pytest_cache", ".ruff_cache"}
    for repo_name in ("tanukura-sockets", "tanukura-tui"):
        root = resolve_repo_path(repo_name)
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            rel_parts = set(path.relative_to(root).parts)
            if rel_parts & skip_dirs:
                continue
            if path.suffix in (".py", ".toml", ".md") or path.name == "LICENSE":
                text = path.read_text(encoding="utf-8", errors="replace")
                assert "AGPL" not in text, f"Unexpected AGPL reference in {path}"
                assert "GNU AFFERO" not in text.upper(), f"Unexpected GNU AFFERO reference in {path}"
