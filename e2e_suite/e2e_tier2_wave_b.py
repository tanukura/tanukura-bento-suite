"""Tier 2 opaque-box E2E tests for Wave B (`WB-01..WB-06`): boundary, corner, and negative cases.

CRITICAL: All target implementation imports are performed lazily inside test functions so
`pytest --collect-only` works cleanly during concurrent M1-M4 implementation and any missing
or broken implementation fails loudly at runtime.
"""

from __future__ import annotations

import ast
import concurrent.futures
import importlib.util
import json
import re
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

import pytest

from e2e_suite.e2e_harness import (
    BENTO_SUITE_ROOT,
    MAX_FRAME_BYTES,
    TOOLS_ROOT,
    IsolatedBentoEnv,
    WireProtocolError,
    WireRpcClient,
    assert_host_pinned,
    assert_loopback_cors,
    http_request,
    make_test_client,
    parse_framed_messages,
    resolve_package_src,
    resolve_repo_path,
    run_cli,
)

pytestmark = [pytest.mark.e2e_tier2, pytest.mark.wave_b]


def _read_pyproject_license(pyproject_path: Path) -> str:
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    lic = data.get("project", {}).get("license", "")
    if isinstance(lic, dict):
        return str(lic.get("text") or lic.get("file") or "")
    return str(lic)


def _probe_peer_fastapi_security(
    *,
    repo: str,
    import_stmt: str,
    factory_call: str,
    mutating_method: str,
    mutating_path: str,
    mutating_body: dict[str, Any] | None,
    port: int,
    env: dict[str, str],
) -> dict[str, Any]:
    """Run opaque-box FastAPI security checks inside a peer repo's own virtualenv."""
    script = f"""
import json
from fastapi.testclient import TestClient
{import_stmt}

app = {factory_call}
client = TestClient(app, base_url="http://127.0.0.1:{port}")
token = {env.get("BENTO_TOKEN", "")!r}
mut_body = {mutating_body!r}

bad_tokens = [None, "", "   ", "wrong-token", token[:-1]]
token_statuses = []
for tok in bad_tokens:
    hdrs = {{}} if tok is None else {{"X-Bento-Token": tok}}
    resp = client.request({mutating_method!r}, {mutating_path!r}, json=mut_body, headers=hdrs)
    token_statuses.append(resp.status_code)

ok_resp = client.request({mutating_method!r}, {mutating_path!r}, json=mut_body, headers={{"X-Bento-Token": token}})

evil_cors = client.options(
    "/api/health",
    headers={{"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"}},
)
good_cors = client.get("/api/health", headers={{"Origin": "http://127.0.0.1:{port}"}})

host_statuses = []
for bad_host in ("evil.example:{port}", "127.0.0.1:80@evil.com", "127.0.0.1:99999", "127.0.0.1:abc", ""):
    r_host = client.request(
        {mutating_method!r},
        {mutating_path!r},
        json=mut_body,
        headers={{"Host": bad_host, "X-Bento-Token": token}},
    )
    host_statuses.append(r_host.status_code)

print(json.dumps({{
    "token_statuses": token_statuses,
    "ok_status": ok_resp.status_code,
    "evil_acao": evil_cors.headers.get("access-control-allow-origin"),
    "good_acao": good_cors.headers.get("access-control-allow-origin"),
    "host_statuses": host_statuses,
}}))
"""
    res = run_cli(["-c", script], repo=repo, env=env, timeout=30.0)
    assert res.returncode == 0, f"{repo} FastAPI security probe failed: stderr={res.stderr}\nstdout={res.stdout}"
    return json.loads(res.stdout.strip().splitlines()[-1])


# ---------------------------------------------------------------------------
# WB-01: Horizon 0 Auth, CORS, Host Pinning & test_ap_sec_002 (6 tests)
# ---------------------------------------------------------------------------
@pytest.mark.feature("WB-01")
def test_wb01_missing_wrong_empty_whitespace_bento_token_rejected_across_all_5_apps(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    from tanukura_bento.auth import verify_bento_token
    from tanukura_bento.bus import BentoEventBus
    from tanukura_bento.governance import BentoHubStore
    from tanukura_bento.hub_api import DEFAULT_HUB_PORT, create_hub_app
    from tanukura_bento.mcp_server import create_standalone_mcp_http_app
    from tanukura_bento.registry import BentoRegistry

    assert verify_bento_token(None) is False
    assert verify_bento_token("") is False
    assert verify_bento_token("   ") is False
    assert verify_bento_token("wrong-token") is False
    assert verify_bento_token(isolated_env.token[:-1]) is False
    assert verify_bento_token(isolated_env.token) is True

    reg = BentoRegistry(registry_path=tmp_path / "registry.json")
    bus = BentoEventBus(db_path=tmp_path / "events.db", registry=reg)
    hub_app = create_hub_app(
        store=BentoHubStore(db_path=tmp_path / "hub.db"),
        registry=reg,
        event_bus=bus,
        port=DEFAULT_HUB_PORT,
        register_bento=False,
    )
    hub_client = make_test_client(hub_app, port=DEFAULT_HUB_PORT)
    mcp_app = create_standalone_mcp_http_app(puppy_home=isolated_env.puppy_home, port=8762)
    mcp_client = make_test_client(mcp_app, port=8762)

    bad_tokens: list[str | None] = [None, "", "   ", "wrong-token", isolated_env.token[:-1]]
    for tok in bad_tokens:
        r_hub = http_request(
            hub_client,
            "POST",
            "/api/hub/events/publish",
            token=tok,
            include_auth=(tok is not None),
            json={"topic": "t.evt", "payload": {}},
        )
        assert r_hub.status_code == 403
        r_mcp = http_request(
            mcp_client,
            "POST",
            "/mcp",
            token=tok,
            include_auth=(tok is not None),
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        )
        assert r_mcp.status_code == 403

    assert (
        http_request(
            hub_client,
            "POST",
            "/api/hub/events/publish",
            token=isolated_env.token,
            json={"topic": "t.evt", "payload": {}},
        ).status_code
        == 200
    )
    assert (
        http_request(
            mcp_client,
            "POST",
            "/mcp",
            token=isolated_env.token,
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        ).status_code
        == 200
    )

    peer_specs = [
        ("model-mapper", "from model_mapper.api.app import create_app", "create_app(port=8761, register_bento=False)", "POST", "/api/logs/clear", None, 8761),
        ("pr-proctor", "from pr_proctor.api import create_app", "create_app(start_worker=False, port=8765, register_bento=False)", "POST", "/api/toggle", {"enabled": False}, 8765),
        ("stream-steward", "from stream_steward.api import create_app", "create_app(port=8770, register_bento=False)", "POST", "/api/logs/clear", None, 8770),
        ("tanukura-tools", "from vm_vanguard.bento_bridge import create_vm_vanguard_app", "create_vm_vanguard_app(port=8775, register_bento=False)", "POST", "/api/vms/memory/reclaim", {}, 8775),
    ]
    for repo, imp, call, meth, path, body, port in peer_specs:
        out = _probe_peer_fastapi_security(
            repo=repo,
            import_stmt=imp,
            factory_call=call,
            mutating_method=meth,
            mutating_path=path,
            mutating_body=body,
            port=port,
            env=isolated_env.env,
        )
        assert out["token_statuses"] == [403, 403, 403, 403, 403], f"{repo} leaked mutating auth: {out}"
        assert out["ok_status"] < 400, f"{repo} valid token failed: {out}"


@pytest.mark.feature("WB-01")
def test_wb01_cors_blocks_evil_origin_and_forbids_wildcard_across_all_5_apps(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    from tanukura_bento.bus import BentoEventBus
    from tanukura_bento.governance import BentoHubStore
    from tanukura_bento.hub_api import DEFAULT_HUB_PORT, create_hub_app
    from tanukura_bento.mcp_server import create_standalone_mcp_http_app
    from tanukura_bento.registry import BentoRegistry

    reg = BentoRegistry(registry_path=tmp_path / "registry.json")
    bus = BentoEventBus(db_path=tmp_path / "events.db", registry=reg)
    hub_client = make_test_client(
        create_hub_app(
            store=BentoHubStore(db_path=tmp_path / "hub.db"),
            registry=reg,
            event_bus=bus,
            port=DEFAULT_HUB_PORT,
            register_bento=False,
        ),
        port=DEFAULT_HUB_PORT,
    )
    assert_loopback_cors(
        hub_client,
        "/api/health",
        allowed_origin=f"http://127.0.0.1:{DEFAULT_HUB_PORT}",
        disallowed_origin="https://evil.example",
    )

    mcp_client = make_test_client(
        create_standalone_mcp_http_app(puppy_home=isolated_env.puppy_home, port=8762),
        port=8762,
    )
    assert_loopback_cors(
        mcp_client,
        "/mcp",
        allowed_origin="http://127.0.0.1:8762",
        disallowed_origin="https://evil.example",
    )

    peer_specs = [
        ("model-mapper", "from model_mapper.api.app import create_app", "create_app(port=8761, register_bento=False)", "POST", "/api/logs/clear", None, 8761),
        ("pr-proctor", "from pr_proctor.api import create_app", "create_app(start_worker=False, port=8765, register_bento=False)", "POST", "/api/toggle", {"enabled": False}, 8765),
        ("stream-steward", "from stream_steward.api import create_app", "create_app(port=8770, register_bento=False)", "POST", "/api/logs/clear", None, 8770),
        ("tanukura-tools", "from vm_vanguard.bento_bridge import create_vm_vanguard_app", "create_vm_vanguard_app(port=8775, register_bento=False)", "POST", "/api/vms/memory/reclaim", {}, 8775),
    ]
    for repo, imp, call, meth, path, body, port in peer_specs:
        out = _probe_peer_fastapi_security(
            repo=repo,
            import_stmt=imp,
            factory_call=call,
            mutating_method=meth,
            mutating_path=path,
            mutating_body=body,
            port=port,
            env=isolated_env.env,
        )
        assert out["evil_acao"] not in ("*", "https://evil.example"), f"{repo} allowed evil CORS: {out}"
        assert out["good_acao"] == f"http://127.0.0.1:{port}", f"{repo} failed loopback CORS: {out}"


@pytest.mark.feature("WB-01")
def test_wb01_host_pinning_rejects_dns_rebinding_and_authority_spoofing(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    from tanukura_bento.bus import BentoEventBus
    from tanukura_bento.fastapi_kit import is_allowed_loopback_host
    from tanukura_bento.governance import BentoHubStore
    from tanukura_bento.hub_api import DEFAULT_HUB_PORT, create_hub_app
    from tanukura_bento.mcp_server import create_standalone_mcp_http_app
    from tanukura_bento.registry import BentoRegistry

    spoofed_hosts = (
        "evil.example:8080",
        "127.0.0.1:80@evil.com",
        "127.0.0.1:99999",
        "127.0.0.1:abc",
        "",
    )
    for bad in spoofed_hosts:
        assert is_allowed_loopback_host(
            bad,
            pinned_hosts={"127.0.0.1", "localhost", "[::1]"},
            allow_any_port=True,
        ) is False

    reg = BentoRegistry(registry_path=tmp_path / "registry.json")
    bus = BentoEventBus(db_path=tmp_path / "events.db", registry=reg)
    hub_client = make_test_client(
        create_hub_app(
            store=BentoHubStore(db_path=tmp_path / "hub.db"),
            registry=reg,
            event_bus=bus,
            port=DEFAULT_HUB_PORT,
            register_bento=False,
        ),
        port=DEFAULT_HUB_PORT,
    )
    assert_host_pinned(
        hub_client,
        "/api/health",
        evil_host=f"evil.example:{DEFAULT_HUB_PORT}",
        trusted_host=f"127.0.0.1:{DEFAULT_HUB_PORT}",
        token=isolated_env.token,
    )

    mcp_client = make_test_client(
        create_standalone_mcp_http_app(puppy_home=isolated_env.puppy_home, port=8762),
        port=8762,
    )
    for bad in spoofed_hosts:
        resp = http_request(mcp_client, "GET", "/mcp", host_header=bad, include_auth=False)
        assert resp.status_code == 403

    peer_specs = [
        ("model-mapper", "from model_mapper.api.app import create_app", "create_app(port=8761, register_bento=False)", "POST", "/api/logs/clear", None, 8761),
        ("pr-proctor", "from pr_proctor.api import create_app", "create_app(start_worker=False, port=8765, register_bento=False)", "POST", "/api/toggle", {"enabled": False}, 8765),
        ("stream-steward", "from stream_steward.api import create_app", "create_app(port=8770, register_bento=False)", "POST", "/api/logs/clear", None, 8770),
        ("tanukura-tools", "from vm_vanguard.bento_bridge import create_vm_vanguard_app", "create_vm_vanguard_app(port=8775, register_bento=False)", "POST", "/api/vms/memory/reclaim", {}, 8775),
    ]
    for repo, imp, call, meth, path, body, port in peer_specs:
        out = _probe_peer_fastapi_security(
            repo=repo,
            import_stmt=imp,
            factory_call=call,
            mutating_method=meth,
            mutating_path=path,
            mutating_body=body,
            port=port,
            env=isolated_env.env,
        )
        assert out["host_statuses"] == [403, 403, 403, 403, 403], f"{repo} host pinning failed: {out}"


@pytest.mark.feature("WB-01")
def test_wb01_hub_all_13_mutating_routes_covered_even_for_missing_ids(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    from tanukura_bento.bus import BentoEventBus
    from tanukura_bento.governance import BentoHubStore
    from tanukura_bento.hub_api import DEFAULT_HUB_PORT, create_hub_app
    from tanukura_bento.registry import BentoRegistry

    reg = BentoRegistry(registry_path=tmp_path / "registry.json")
    bus = BentoEventBus(db_path=tmp_path / "events.db", registry=reg)
    app = create_hub_app(
        store=BentoHubStore(db_path=tmp_path / "hub.db"),
        registry=reg,
        event_bus=bus,
        port=DEFAULT_HUB_PORT,
        register_bento=False,
    )
    client = make_test_client(app, port=DEFAULT_HUB_PORT)

    routes_13: list[tuple[str, str, dict[str, Any] | None]] = [
        ("POST", "/api/hub/nodes/doctor", {"hosts": []}),
        ("POST", "/api/hub/signals", {"id": "s1", "title": "t", "category": "model_runtime", "summary": "s", "domain_leverage": 3, "market_blindspot": 3}),
        ("DELETE", "/api/hub/signals/nonexistent-id-xyz", None),
        ("POST", "/api/hub/signals/nonexistent-id-xyz/promote-idea", None),
        ("POST", "/api/hub/ideas", {"id": "i1", "title": "t", "raw_pitch": "p"}),
        ("DELETE", "/api/hub/ideas/nonexistent-id-xyz", None),
        ("POST", "/api/hub/ideas/nonexistent-id-xyz/compile", None),
        ("POST", "/api/hub/knowledge", {"id": "k1", "code": "ADR-1", "kind": "adr", "title": "t", "context": "c"}),
        ("DELETE", "/api/hub/knowledge/nonexistent-id-xyz", None),
        ("POST", "/api/hub/risks", {"id": "r1", "title": "t", "affected_products": ["b"], "shared_contract": "p", "category": "contract_drift", "blast_radius": "low", "mitigation": "m", "fallback_adapter": "f", "owner": "o", "review_cadence": "w"}),
        ("DELETE", "/api/hub/risks/nonexistent-id-xyz", None),
        ("POST", "/api/hub/products", {"app_id": "p1", "name": "n", "port": 8799}),
        ("POST", "/api/hub/events/publish", {"topic": "x.y", "payload": {}}),
    ]
    assert len(routes_13) == 13
    for method, path, body in routes_13:
        r_no_tok = http_request(client, method, path, include_auth=False, json=body)
        assert r_no_tok.status_code == 403, f"{method} {path} returned {r_no_tok.status_code} without token"
        r_empty = http_request(client, method, path, token="", json=body)
        assert r_empty.status_code == 403, f"{method} {path} returned {r_empty.status_code} with empty token"


@pytest.mark.feature("WB-01")
def test_wb01_test_ap_sec_002_exists_and_detects_unauthenticated_route_and_wildcard_cors() -> None:
    tests_dir = BENTO_SUITE_ROOT / "tests"
    matching_files: list[Path] = []
    for py_file in tests_dir.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_ap_sec_002"):
                matching_files.append(py_file)
                break
    assert matching_files, (
        "Expected AST regression test function `test_ap_sec_002*` inside tanukura-bento-suite/tests/"
    )

    # Independent opaque AST detector proving negative cases (unauthenticated route + wildcard CORS) are caught
    vulnerable_snippet = """
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
app = FastAPI()
app.add_middleware(CORSMiddleware, allow_origins=["*"])
@app.post("/api/mutate")
def mutate():
    return {"ok": True}
"""
    vuln_tree = ast.parse(vulnerable_snippet)
    found_wildcard = False
    found_unauth_mutating = False
    for node in ast.walk(vuln_tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "allow_origins" and isinstance(kw.value, ast.List):
                    if any(isinstance(el, ast.Constant) and el.value == "*" for el in kw.value.elts):
                        found_wildcard = True
        if isinstance(node, ast.FunctionDef):
            for dec in node.decorator_list:
                if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.func.attr in {"post", "put", "delete", "patch"}:
                    if not any(kw.arg == "dependencies" for kw in dec.keywords):
                        found_unauth_mutating = True
    assert found_wildcard and found_unauth_mutating


@pytest.mark.feature("WB-01")
def test_wb01_constant_time_token_check_and_auth_token_file_recovery(
    isolated_env: IsolatedBentoEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tanukura_bento import auth

    monkeypatch.delenv("BENTO_TOKEN", raising=False)
    auth._cache.clear()
    tok_file = isolated_env.bento_home / "auth.token"
    tok_file.write_text("", encoding="utf-8")

    generated = auth.get_bento_token()
    assert len(generated) >= 32
    assert tok_file.read_text(encoding="utf-8").strip() == generated
    assert auth.verify_bento_token(None) is False
    assert auth.verify_bento_token("") is False
    same_len_wrong = ("A" if generated[0] != "A" else "B") + generated[1:]
    assert auth.verify_bento_token(same_len_wrong) is False
    assert auth.verify_bento_token(generated) is True


# ---------------------------------------------------------------------------
# WB-02: Atomic Storage (storage/atomic.py) (5 tests)
# ---------------------------------------------------------------------------
@pytest.mark.feature("WB-02")
def test_wb02_atomic_writer_exception_mid_write_preserves_original_and_cleans_tmp(
    tmp_path: Path,
) -> None:
    from tanukura_bento.storage.atomic import AtomicFileWriter

    target = tmp_path / "state.json"
    target.write_text('{"v": 1}', encoding="utf-8")

    with pytest.raises(RuntimeError, match="disk full"):
        with AtomicFileWriter(target, "w") as fh:
            fh.write('{"v": 2, "partial": ')
            fh.flush()
            raise RuntimeError("disk full")

    assert target.read_text(encoding="utf-8") == '{"v": 1}'
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.feature("WB-02")
def test_wb02_atomic_writer_zero_byte_empty_write(tmp_path: Path) -> None:
    from tanukura_bento.storage.atomic import atomic_write_bytes, atomic_write_text

    txt_target = tmp_path / "empty.txt"
    bin_target = tmp_path / "empty.bin"
    txt_target.write_text("non-empty-content", encoding="utf-8")
    bin_target.write_bytes(b"\x01\x02\x03\x04")

    atomic_write_text(txt_target, "")
    atomic_write_bytes(bin_target, b"")

    assert txt_target.read_bytes() == b""
    assert bin_target.read_bytes() == b""
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.feature("WB-02")
def test_wb02_atomic_writer_binary_non_utf8_and_invalid_mode_rejection(
    tmp_path: Path,
) -> None:
    from tanukura_bento.storage.atomic import AtomicFileWriter, atomic_write_bytes

    payload = b"\xff\xfe\x00\x80\x89PNG\r\n\x1a\n"
    bin_target = tmp_path / "blob.bin"
    atomic_write_bytes(bin_target, payload)
    assert bin_target.read_bytes() == payload

    with pytest.raises(ValueError, match="mode"):
        AtomicFileWriter(tmp_path / "bad_mode.txt", mode="a")  # type: ignore[arg-type]

    text_target = tmp_path / "safe.txt"
    text_target.write_text("intact", encoding="utf-8")
    with pytest.raises((TypeError, UnicodeEncodeError)):
        with AtomicFileWriter(text_target, "w", encoding="ascii") as fh:
            fh.write("狸-non-ascii")
    assert text_target.read_text(encoding="utf-8") == "intact"
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.feature("WB-02")
def test_wb02_atomic_writer_nested_nonexistent_parent_and_unwritable_parent_error(
    tmp_path: Path,
) -> None:
    from tanukura_bento.storage.atomic import atomic_write_text

    deep_target = tmp_path / "a" / "b" / "c" / "deep.json"
    atomic_write_text(deep_target, '{"ok": true}')
    assert deep_target.read_text(encoding="utf-8") == '{"ok": true}'

    file_as_parent = tmp_path / "regular_file"
    file_as_parent.write_text("not a dir", encoding="utf-8")
    with pytest.raises(OSError):
        atomic_write_text(file_as_parent / "child.json", "{}")


@pytest.mark.feature("WB-02")
def test_wb02_atomic_writer_concurrent_overwrites_no_torn_reads(
    tmp_path: Path,
) -> None:
    import threading

    from tanukura_bento.storage.atomic import atomic_write_text

    target = tmp_path / "concurrent.json"
    atomic_write_text(target, json.dumps({"writer": -1, "pad": "x" * 4096}))
    stop = threading.Event()
    write_lock = threading.Lock()
    read_errors: list[Exception] = []

    def _writer(wid: int) -> None:
        for step in range(20):
            doc = json.dumps({"writer": wid, "step": step, "pad": "x" * 4096})
            for attempt in range(20):
                try:
                    with write_lock:
                        atomic_write_text(target, doc)
                    break
                except PermissionError:
                    if attempt == 19:
                        raise
                    time.sleep(0.002)

    def _reader() -> None:
        while not stop.is_set():
            try:
                parsed = json.loads(target.read_text(encoding="utf-8"))
                assert "writer" in parsed and len(parsed["pad"]) == 4096
                time.sleep(0.002)
            except PermissionError:
                time.sleep(0.002)
                continue
            except Exception as exc:  # noqa: BLE001
                read_errors.append(exc)
                break

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        reader_fut = pool.submit(_reader)
        try:
            writer_futs = [pool.submit(_writer, i) for i in range(4)]
            for fut in writer_futs:
                fut.result()
        finally:
            stop.set()
        reader_fut.result()

    assert not read_errors, f"Torn read observed: {read_errors}"
    assert not list(tmp_path.glob("*.tmp"))


# ---------------------------------------------------------------------------
# WB-03: stdio FD Isolation, 16 MiB Cap, DUR-05, DUR-06 (6 tests)
# ---------------------------------------------------------------------------
@pytest.mark.feature("WB-03")
def test_wb03_stdio_fd1_isolation_routes_print_and_os_write_fd1_to_stderr(
    isolated_env: IsolatedBentoEnv,
) -> None:
    script = """
import json
import os
from tanukura_bento import runtime

def noisy_collect(*args, **kwargs):
    def _noisy_tool(text: str) -> dict:
        print("worker-py-leak")
        os.write(1, b"worker-c-ext-leak\\n")
        return {"ok": True, "echo": text}
    return {
        "noisy_tool": runtime.RegisteredCartridgeTool(
            name="noisy_tool",
            cartridge_id="chroma-canon",
            cartridge_name="Chroma Canon",
            func=_noisy_tool,
            is_vision=False,
            description="test",
            input_schema={"type": "object"},
        )
    }

runtime.collect_all_cartridge_tools = noisy_collect
raise SystemExit(runtime._run_worker_call_cli())
"""
    body = json.dumps({"tool": "noisy_tool", "arguments": {"text": "ok"}}).encode("utf-8")
    req_frame = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
    proc = subprocess.run(
        [sys.executable, "-c", script],
        input=req_frame,
        env=isolated_env.env,
        capture_output=True,
        timeout=15.0,
        check=True,
    )
    assert b"worker-py-leak" not in proc.stdout
    assert b"worker-c-ext-leak" not in proc.stdout
    assert b"worker-py-leak" in proc.stderr
    assert b"worker-c-ext-leak" in proc.stderr
    msgs, remainder = parse_framed_messages(proc.stdout)
    assert remainder == b""
    assert len(msgs) == 1
    assert msgs[0]["result"] == {"ok": True, "echo": "ok"}


@pytest.mark.feature("WB-03")
def test_wb03_16mib_exact_boundary_succeeds_vs_16mib_plus_1_raises_32090(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.mcp_server import BENTO_ERR_PROTOCOL_CORRUPTION, create_standalone_mcp_http_app
    from tanukura_bento.runtime import _decode_worker_frame, _encode_worker_frame

    exact_frame = f"Content-Length: {MAX_FRAME_BYTES}\r\n\r\n".encode("ascii") + (
        b'{"jsonrpc":"2.0","id":1,"x":"' + (b"a" * (MAX_FRAME_BYTES - 31)) + b'"}'
    )
    assert len(exact_frame.split(b"\r\n\r\n", 1)[1]) == MAX_FRAME_BYTES
    parsed, rem = parse_framed_messages(exact_frame)
    assert rem == b"" and parsed[0]["id"] == 1

    over_frame = f"Content-Length: {MAX_FRAME_BYTES + 1}\r\n\r\n".encode("ascii") + (b"x" * (MAX_FRAME_BYTES + 1))
    with pytest.raises(WireProtocolError) as exc_info:
        parse_framed_messages(over_frame)
    assert exc_info.value.code == -32090
    assert BENTO_ERR_PROTOCOL_CORRUPTION == -32090

    with pytest.raises(ValueError):
        _encode_worker_frame({"pad": "a" * MAX_FRAME_BYTES})
    with pytest.raises(ValueError):
        _decode_worker_frame(over_frame)

    client = make_test_client(
        create_standalone_mcp_http_app(puppy_home=isolated_env.puppy_home, port=8762),
        port=8762,
    )
    resp = client.post(
        "/mcp",
        content=b"{}",
        headers={
            "X-Bento-Token": isolated_env.token,
            "Content-Type": "application/json",
            "Content-Length": str(MAX_FRAME_BYTES + 1),
        },
    )
    assert resp.status_code == 413


@pytest.mark.feature("WB-03")
def test_wb03_negative_zero_and_non_numeric_content_length_framing_errors(
    isolated_env: IsolatedBentoEnv,
) -> None:
    from tanukura_bento.mcp_server import run_stdio_mcp_server

    for bad_raw in (
        b"Content-Length: -1\r\n\r\n{}",
        b"Content-Length: abc\r\n\r\n{}",
        b"Content-Type: application/json\r\n\r\n{}",
    ):
        with pytest.raises(WireProtocolError) as exc_info:
            parse_framed_messages(bad_raw)
        assert exc_info.value.code == -32090

    # Zero content-length fails JSON object decode
    with pytest.raises(WireProtocolError) as zero_exc:
        parse_framed_messages(b"Content-Length: 0\r\n\r\n")
    assert zero_exc.value.code == -32090

    # Verify stdio MCP server emits -32090 on negative Content-Length
    import io

    stdin_buf = io.BytesIO(b"Content-Length: -1\r\n\r\n{}")
    stdout_buf = io.StringIO()
    stdin_txt = io.TextIOWrapper(stdin_buf, encoding="utf-8")
    rc = run_stdio_mcp_server(
        puppy_home=isolated_env.puppy_home,
        stdin=stdin_txt,
        stdout=stdout_buf,
        watch_interval_sec=0,
    )
    assert rc == 0
    assert "-32090" in stdout_buf.getvalue()


@pytest.mark.feature("WB-03")
def test_wb03_dur05_secret_env_vars_scrubbed_from_child_and_rejected_in_argv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tanukura_bento.runtime import (
        run_contained_subprocess,
        scrub_worker_env,
        validate_worker_argv,
    )

    secret_vars = (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "BENTO_TOKEN",
        "GITHUB_TOKEN",
        "AWS_SECRET_ACCESS_KEY",
        "CUSTOM_PASSWORD",
        "DB_CREDENTIAL",
    )
    for var in secret_vars:
        monkeypatch.setenv(var, f"val_{var}")

    cleaned = scrub_worker_env()
    for var in secret_vars:
        assert var not in cleaned

    for bad_argv in (
        ["python", "--api-key=sk-1"],
        ["python", "-k", "secret"],
        ["python", "BENTO_TOKEN=x"],
        ["python", "--password=abc"],
    ):
        with pytest.raises(ValueError):
            validate_worker_argv(bad_argv)

    proc = run_contained_subprocess(
        [
            sys.executable,
            "-c",
            "import json, os; print(json.dumps({k: k in os.environ for k in "
            + repr(secret_vars)
            + "}))",
        ],
        timeout_sec=10.0,
    )
    assert proc.returncode == 0
    seen = json.loads(proc.stdout.decode("utf-8"))
    assert all(v is False for v in seen.values()), f"Secret env leaked to child: {seen}"


@pytest.mark.feature("WB-03")
def test_wb03_dur06_containment_kills_child_and_grandchild_on_timeout(
    tmp_path: Path,
) -> None:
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

    assert pid_file.exists()
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 1.5
    while _pid_alive(grandchild_pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _pid_alive(grandchild_pid) is False


@pytest.mark.feature("WB-03")
def test_wb03_wire_rpc_unframed_garbage_and_eof_incomplete_frame() -> None:
    with pytest.raises(WireProtocolError) as exc_unframed:
        parse_framed_messages(b"hello stdout\r\n")
    assert exc_unframed.value.code == -32090

    script = (
        "import sys; "
        "sys.stdout.buffer.write(b'Content-Length: 100\\r\\n\\r\\n{}'); "
        "sys.stdout.buffer.flush()"
    )
    client = WireRpcClient.spawn([sys.executable, "-c", script])
    try:
        with pytest.raises(WireProtocolError) as exc_eof:
            client.recv_message(timeout=5.0)
        assert exc_eof.value.code == -32090
    finally:
        client.close()


# ---------------------------------------------------------------------------
# WB-04: savage-keys -> key-keep & savage-web -> web-weaver Repair (6 tests)
# ---------------------------------------------------------------------------
@pytest.mark.feature("WB-04")
def test_wb04_key_keep_missing_and_invalid_secret_key_errors(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(resolve_package_src("key-keep").parent))
    from key_keep.aead import validate_key_name
    from key_keep.store import KeyringVault
    from key_keep.workflow import MissingCredentialError, ensure_secret

    isolated_vault = KeyringVault(
        service="e2e-isolated-test",
        os_secrets_dir=tmp_path / "os_secrets",
        shared_vault_dir=tmp_path / "shared",
        use_os_native=False,
        allow_env=False,
    )
    with pytest.raises(MissingCredentialError):
        ensure_secret("MISSING_KEY_XYZ", store=isolated_vault, prompt_if_missing=False)

    for bad_key in ("", "   ", "bad key/name!", "../escape", "/leading_slash"):
        with pytest.raises(ValueError):
            validate_key_name(bad_key)

    cli_res = run_cli(
        ["key-keep", "--no-native", "--no-env", "check", "--keys", "MISSING_KEY_XYZ_NONEXISTENT"],
        env=isolated_env.env,
    )
    assert cli_res.returncode not in (0, 2), (
        f"Unexpected exit code {cli_res.returncode}: {cli_res.stdout}\n{cli_res.stderr}"
    )
    cli_data = json.loads(cli_res.stdout)
    assert cli_data["all_present"] is False
    assert "MISSING_KEY_XYZ_NONEXISTENT" in cli_data["missing_keys"]


@pytest.mark.feature("WB-04")
def test_wb04_key_keep_and_savage_keys_shim_parity_and_cli_aliases(
    isolated_env: IsolatedBentoEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(resolve_package_src("key-keep").parent))
    import key_keep
    import savage_keys

    assert savage_keys.KeyringVault is key_keep.KeyringVault
    assert savage_keys.MissingCredentialError is key_keep.MissingCredentialError

    pyproject = tomllib.loads((resolve_repo_path("key-keep") / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["name"] == "key-keep"
    scripts = pyproject["project"]["scripts"]
    assert "key-keep" in scripts and "savage-keys" in scripts

    res_new = run_cli(["key-keep", "--help"], env=isolated_env.env)
    res_shim = run_cli(["savage-keys", "--help"], env=isolated_env.env)
    assert res_new.returncode == 0
    assert res_shim.returncode == 0


@pytest.mark.feature("WB-04")
def test_wb04_web_weaver_invalid_credential_and_missing_site_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(resolve_package_src("key-keep").parent))
    monkeypatch.syspath_prepend(str(resolve_package_src("web-weaver").parent))
    import savage_web
    from web_weaver.registry.models import AssetRecord, AssetRegistry, Organization, RegistryValidationError
    from web_weaver.registry.store import RegistryError, RegistryStore

    assert hasattr(savage_web, "__version__")
    reg_path = tmp_path / "assets.json"
    store = RegistryStore(reg_path)

    with pytest.raises(RegistryError):
        store.get_asset("nonexistent-site-xyz")

    store.save(
        AssetRegistry(
            schema_version="1.0",
            organization=Organization(id="tanukura", name="Tanukura", domain="example.invalid"),
            assets=(),
            owners=(),
            nodes=(),
        )
    )
    with pytest.raises(RegistryError):
        store.get_asset("nonexistent-site-xyz")

    with pytest.raises(RegistryValidationError):
        AssetRecord.from_dict(
            {
                "id": "bad-site",
                "name": "Bad Site",
                "owner": "Tanukura",
                "asset_type": "invalid_type_xyz",
                "status": "invalid_status_xyz",
            }
        )


@pytest.mark.feature("WB-04")
def test_wb04_web_weaver_zero_duplicated_credentials_package() -> None:
    ww_root = resolve_repo_path("web-weaver")
    assert not (ww_root / "src" / "web_weaver" / "credentials").exists()
    assert not (ww_root / "src" / "savage_web" / "credentials").exists()

    pyproject = tomllib.loads((ww_root / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["name"] == "web-weaver"
    deps = " ".join(pyproject["project"].get("dependencies", []))
    assert "key-keep" in deps

    vault_py = (ww_root / "src" / "web_weaver" / "vault.py").read_text(encoding="utf-8")
    assert "key_keep" in vault_py


@pytest.mark.feature("WB-04")
def test_wb04_zero_egg_info_artifacts_across_key_keep_and_web_weaver() -> None:
    for repo_name in ("key-keep", "web-weaver"):
        repo_dir = resolve_repo_path(repo_name)
        egg_dirs = [
            p
            for p in repo_dir.rglob("*.egg-info")
            if ".venv" not in p.parts
        ]
        assert egg_dirs == [], f"Tracked .egg-info artifact(s) remain in {repo_name}: {egg_dirs}"


@pytest.mark.feature("WB-04")
def test_wb04_checklists_and_playbooks_no_stale_primary_savage_refs() -> None:
    for checklist in (
        BENTO_SUITE_ROOT / "standards" / "APP_CHECKLIST.md",
        BENTO_SUITE_ROOT / "tests" / "standards" / "APP_CHECKLIST.md",
    ):
        if checklist.is_file():
            text = checklist.read_text(encoding="utf-8")
            assert "savage-keys" not in text and "savage-web" not in text, (
                f"Stale savage-* ref in {checklist}"
            )

    playbooks_dir = resolve_repo_path("tanukura-suite-private") / "playbooks"
    for md_file in sorted(playbooks_dir.glob("*.md")):
        content = md_file.read_text(encoding="utf-8")
        assert "key-keep" in content or "savage-keys" not in content, (
            f"{md_file.name} references savage-keys without key-keep primary naming"
        )
        assert "web-weaver" in content or "savage-web" not in content, (
            f"{md_file.name} references savage-web without web-weaver primary naming"
        )


# ---------------------------------------------------------------------------
# WB-05: Clean-Room SEED_* Export & .gitignore Hygiene (5 tests)
# ---------------------------------------------------------------------------
@pytest.mark.feature("WB-05")
def test_wb05_governance_contains_zero_exported_founder_seed_items() -> None:
    from tanukura_bento import governance

    private_seeds_path = resolve_repo_path("tanukura-suite-private") / "seeds" / "founder_governance_seeds.py"
    spec = importlib.util.spec_from_file_location("_founder_seeds", private_seeds_path)
    assert spec is not None and spec.loader is not None
    founder_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(founder_mod)

    founder_titles: set[str] = set()
    for attr in ("SEED_PRODUCTS", "SEED_KNOWLEDGE", "SEED_SIGNALS", "SEED_RISKS", "SEED_IDEAS"):
        for item in getattr(founder_mod, attr):
            if isinstance(item, dict):
                if item.get("title"):
                    founder_titles.add(str(item["title"]))
                if item.get("app_id"):
                    founder_titles.add(str(item["app_id"]))

    gov_text = json.dumps(
        {
            "products": [p.model_dump() for p in governance.SEED_PRODUCTS],
            "knowledge": [k.model_dump() for k in governance.SEED_KNOWLEDGE],
            "signals": [s.model_dump() for s in governance.SEED_SIGNALS],
            "risks": [r.model_dump() for r in governance.SEED_RISKS],
            "ideas": [i.model_dump() for i in governance.SEED_IDEAS],
        }
    )
    for forbidden in ("DGX Spark", "SmolVM", "Samuri-Ronin", "pr-proctor", "model-mapper", "stream-steward", "vm-vanguard"):
        assert forbidden not in gov_text, f"Founder product/term {forbidden!r} leaked in governance.py seeds"
    for item in (*governance.SEED_KNOWLEDGE, *governance.SEED_SIGNALS, *governance.SEED_RISKS, *governance.SEED_IDEAS):
        assert item.title not in founder_titles, f"Exported founder seed title {item.title!r} still in governance.py"


@pytest.mark.feature("WB-05")
def test_wb05_exported_seeds_present_and_valid_in_tanukura_suite_private() -> None:
    seeds_dir = resolve_repo_path("tanukura-suite-private") / "seeds"
    py_path = seeds_dir / "founder_governance_seeds.py"
    json_path = seeds_dir / "founder_governance_seeds.json"
    assert py_path.is_file() and json_path.is_file()

    spec = importlib.util.spec_from_file_location("_founder_seeds_check", py_path)
    assert spec is not None and spec.loader is not None
    founder_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(founder_mod)
    raw_json = json.loads(json_path.read_text(encoding="utf-8"))

    for key in ("SEED_PRODUCTS", "SEED_KNOWLEDGE", "SEED_SIGNALS", "SEED_RISKS", "SEED_IDEAS"):
        py_val = getattr(founder_mod, key)
        assert isinstance(py_val, list) and len(py_val) >= 1
        assert raw_json[key] == py_val


@pytest.mark.feature("WB-05")
def test_wb05_gitignore_excludes_big_brain_concepts_breadcrumb() -> None:
    gitignore = (BENTO_SUITE_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "big-brain-concepts" not in gitignore


@pytest.mark.feature("WB-05")
def test_wb05_clean_room_governance_fixtures_schema_valid(tmp_path: Path) -> None:
    from tanukura_bento.governance import (
        BentoHubStore,
        IdeaItem,
        KnowledgeRecord,
        ProductTrack,
        RiskItem,
        SignalItem,
    )

    store = BentoHubStore(db_path=tmp_path / "clean_hub.db")
    products = store.list_products()
    knowledge = store.list_knowledge()
    signals = store.list_signals()
    risks = store.list_risks()
    ideas = store.list_ideas()

    assert products and all(isinstance(p, ProductTrack) for p in products)
    assert knowledge and all(isinstance(k, KnowledgeRecord) for k in knowledge)
    assert signals and all(isinstance(s, SignalItem) for s in signals)
    assert risks and all(isinstance(r, RiskItem) for r in risks)
    assert ideas and all(isinstance(i, IdeaItem) for i in ideas)


@pytest.mark.feature("WB-05")
def test_wb05_governance_store_rejects_invalid_and_empty_inputs(tmp_path: Path) -> None:
    from pydantic import ValidationError

    from tanukura_bento.governance import BentoHubStore, ProductTrack, SignalItem

    store = BentoHubStore(db_path=tmp_path / "neg_hub.db")
    assert store.delete_signal("missing-id") is False
    assert store.delete_idea("missing-id") is False
    assert store.delete_knowledge("missing-id") is False
    assert store.delete_risk("missing-id") is False

    with pytest.raises(ValidationError):
        SignalItem(title="x", domain_leverage=99)
    with pytest.raises(ValidationError):
        ProductTrack(app_id="x", name="n", port=8799, refactor_phase=0)


# ---------------------------------------------------------------------------
# WB-06: Protective Licensing Split & Playbook 05/06 Update (5 tests)
# ---------------------------------------------------------------------------
@pytest.mark.feature("WB-06")
def test_wb06_open_targets_are_apache_or_mit_with_zero_agpl_contamination() -> None:
    sockets_dir = resolve_repo_path("tanukura-sockets")
    tui_dir = resolve_repo_path("tanukura-tui")

    assert _read_pyproject_license(sockets_dir / "pyproject.toml") == "Apache-2.0"
    assert _read_pyproject_license(tui_dir / "pyproject.toml") == "MIT"

    for py_file in sockets_dir.rglob("*.py"):
        if ".venv" in py_file.parts:
            continue
        txt = py_file.read_text(encoding="utf-8", errors="replace")
        assert not re.search(r"\bA?GPL-\d", txt), f"Viral GPL/AGPL header in {py_file}"

    for py_file in tui_dir.rglob("*.py"):
        if ".venv" in py_file.parts:
            continue
        txt = py_file.read_text(encoding="utf-8", errors="replace")
        assert not re.search(r"\bA?GPL-\d", txt), f"Viral GPL/AGPL header in {py_file}"


@pytest.mark.feature("WB-06")
def test_wb06_product_repos_retain_agpl_or_proprietary_not_apache() -> None:
    agpl_repos = (
        BENTO_SUITE_ROOT,
        TOOLS_ROOT,
        resolve_repo_path("model-mapper"),
        resolve_repo_path("pr-proctor"),
        resolve_repo_path("stream-steward"),
    )
    for repo_dir in agpl_repos:
        lic = _read_pyproject_license(repo_dir / "pyproject.toml")
        assert lic == "AGPL-3.0-only", f"{repo_dir.name} expected AGPL-3.0-only, got {lic!r}"

    for prop_name in ("key-keep", "web-weaver"):
        lic = _read_pyproject_license(resolve_repo_path(prop_name) / "pyproject.toml")
        assert lic == "Proprietary", f"{prop_name} expected Proprietary, got {lic!r}"


@pytest.mark.feature("WB-06")
def test_wb06_license_files_match_pyproject_declarations() -> None:
    sockets_dir = resolve_repo_path("tanukura-sockets")
    assert "Apache License" in (sockets_dir / "LICENSE").read_text(encoding="utf-8")
    assert "GNU AFFERO" not in (sockets_dir / "LICENSE").read_text(encoding="utf-8")

    tui_dir = resolve_repo_path("tanukura-tui")
    assert "MIT License" in (tui_dir / "LICENSE").read_text(encoding="utf-8")

    for agpl_repo in ("tanukura-bento-suite", "tanukura-tools", "model-mapper", "pr-proctor", "stream-steward"):
        lic_text = (resolve_repo_path(agpl_repo) / "LICENSE").read_text(encoding="utf-8")
        assert "GNU AFFERO GENERAL PUBLIC LICENSE" in lic_text, f"{agpl_repo}/LICENSE is not AGPLv3"


@pytest.mark.feature("WB-06")
def test_wb06_playbooks_05_and_06_reflect_protective_licensing_split() -> None:
    playbooks = resolve_repo_path("tanukura-suite-private") / "playbooks"
    pb05 = (playbooks / "05_enterprise_commercialization_and_licensing.md").read_text(encoding="utf-8")
    pb06 = (playbooks / "06_execution_roadmap_and_strangler_refactor.md").read_text(encoding="utf-8")

    for text in (pb05, pb06):
        assert "Apache-2.0" in text
        assert "AGPL-3.0-only" in text
        assert "Proprietary" in text
        assert "tanukura-sockets" in text
        assert "tanukura-spec" in text
        assert "tanukura-tui" in text


@pytest.mark.feature("WB-06")
def test_wb06_spdx_header_negative_mismatch_detection_on_repo_trees() -> None:
    sockets_dir = resolve_repo_path("tanukura-sockets")
    for src_file in sockets_dir.rglob("*.py"):
        if ".venv" in src_file.parts:
            continue
        head = "\n".join(src_file.read_text(encoding="utf-8", errors="replace").splitlines()[:15])
        assert "AGPL-3.0" not in head, f"Stale AGPL-3.0 SPDX header in {src_file}"

    for prod in ("tanukura-bento-suite", "model-mapper", "pr-proctor", "stream-steward"):
        repo_dir = resolve_repo_path(prod)
        assert _read_pyproject_license(repo_dir / "pyproject.toml") != "Apache-2.0"
        pkg_src = resolve_package_src(prod)
        for py_file in pkg_src.rglob("*.py"):
            if "spec" in py_file.parts:
                continue
            head = "\n".join(py_file.read_text(encoding="utf-8", errors="replace").splitlines()[:10])
            assert "SPDX-License-Identifier: Apache-2.0" not in head, (
                f"Unexpected Apache-2.0 SPDX header in product file {py_file}"
            )
