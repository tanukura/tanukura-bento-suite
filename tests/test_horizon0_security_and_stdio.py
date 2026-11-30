"""Tests for Horizon 0 HTTP security (`WB-01`) and `stdio` FD isolation, 16 MiB cap, DUR-05 & DUR-06 (`WB-03`)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tanukura_bento import (
    TOKEN_HEADER,
    BentoEventBus,
    BentoRegistry,
    auth_headers,
    run_stdio_mcp_server,
)
from tanukura_bento.fastapi_kit import is_allowed_loopback_host, loopback_allowed_hosts
from tanukura_bento.governance import (
    BentoHubStore,
    IdeaItem,
    KnowledgeRecord,
    RiskCategory,
    RiskItem,
    SignalItem,
)
from tanukura_bento.hub_api import DEFAULT_HUB_PORT, create_hub_app
from tanukura_bento.mcp_server import (
    BENTO_ERR_PROTOCOL_CORRUPTION,
    MAX_FRAME_BYTES,
    create_standalone_mcp_http_app,
)
from tanukura_bento.registry import _pid_alive
from tanukura_bento.runtime import (
    invoke_tool_via_isolated_worker,
    run_contained_subprocess,
    scrub_worker_env,
    validate_worker_argv,
)


@pytest.fixture(autouse=True)
def isolated_bento_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bento_home = tmp_path / "bento_home"
    bento_home.mkdir(parents=True, exist_ok=True)
    puppy_home = tmp_path / ".code_puppy"
    puppy_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))
    monkeypatch.setenv("TANUKURA_PUPPY_HOME", str(puppy_home))
    monkeypatch.delenv("BENTO_TOKEN", raising=False)
    return bento_home


def _build_seeded_hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from tanukura_bento import hub_api

    monkeypatch.setattr(
        hub_api,
        "run_cluster_doctor",
        lambda **kwargs: {"ok": True, "nodes": [], "total_leaked_daemons": 0},
    )
    store = BentoHubStore(db_path=tmp_path / "hub.db")
    store.upsert_signal(
        SignalItem(
            id="sig-seed-1",
            title="Seed Signal",
            category="protocol_standard",
            summary="Test signal",
            domain_leverage=4,
            market_blindspot=4,
        )
    )
    store.upsert_idea(
        IdeaItem(
            id="idea-seed-1",
            title="Seed Idea",
            raw_pitch="Test pitch",
        )
    )
    store.upsert_knowledge(
        KnowledgeRecord(
            id="adr-seed-1",
            code="ADR-SEED-1",
            kind="adr",
            title="Seed ADR",
            context="Test context",
        )
    )
    store.upsert_risk(
        RiskItem(
            id="risk-seed-1",
            title="Seed Risk",
            affected_products=["bento-hub"],
            shared_contract="TestPort",
            category=RiskCategory.CONTRACT_DRIFT,
            blast_radius="low",
            mitigation="Test mitigation",
            fallback_adapter="None",
            owner="Tester",
            review_cadence="Weekly",
        )
    )
    reg = BentoRegistry(registry_path=tmp_path / "registry.json")
    bus = BentoEventBus(db_path=tmp_path / "events.db", registry=reg)
    app = create_hub_app(store=store, registry=reg, event_bus=bus, register_bento=False)
    return TestClient(app, base_url=f"http://127.0.0.1:{DEFAULT_HUB_PORT}")


HUB_MUTATING_CASES: list[tuple[str, str, dict[str, Any] | None]] = [
    ("POST", "/api/hub/nodes/doctor", {"hosts": []}),
    (
        "POST",
        "/api/hub/signals",
        {
            "id": "sig-new-1",
            "title": "New Signal",
            "category": "protocol_standard",
            "summary": "Details",
            "domain_leverage": 4,
            "market_blindspot": 3,
        },
    ),
    ("DELETE", "/api/hub/signals/sig-seed-1", None),
    ("POST", "/api/hub/signals/sig-seed-1/promote-idea", None),
    ("POST", "/api/hub/ideas", {"id": "idea-new-1", "title": "New Idea", "raw_pitch": "Pitch"}),
    ("DELETE", "/api/hub/ideas/idea-seed-1", None),
    ("POST", "/api/hub/ideas/idea-seed-1/compile", None),
    ("POST", "/api/hub/knowledge", {"id": "adr-new-1", "code": "ADR-NEW-1", "kind": "adr", "title": "New ADR", "context": "S"}),
    ("DELETE", "/api/hub/knowledge/adr-seed-1", None),
    (
        "POST",
        "/api/hub/risks",
        {
            "id": "risk-new-1",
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
    ("DELETE", "/api/hub/risks/risk-seed-1", None),
    (
        "POST",
        "/api/hub/products",
        {"app_id": "new-app", "name": "New App", "port": 8799, "tagline": "T"},
    ),
    ("POST", "/api/hub/events/publish", {"topic": "test.published", "payload": {"ok": True}}),
    ("POST", "/api/bento/events", {"topic": "test.evt", "source_app": "tester", "payload": {}}),
    ("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"}),
]


@pytest.mark.parametrize(("method", "path", "body"), HUB_MUTATING_CASES)
def test_hub_mutating_routes_require_bento_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    body: dict[str, Any] | None,
) -> None:
    """Every mutating Hub/Bento/MCP route must reject missing/invalid tokens with 403 and allow valid tokens."""
    client = _build_seeded_hub(tmp_path, monkeypatch)

    r_missing = client.request(method, path, json=body)
    assert r_missing.status_code == 403

    r_bad = client.request(method, path, json=body, headers={TOKEN_HEADER: "wrong-token"})
    assert r_bad.status_code == 403

    r_empty = client.request(method, path, json=body, headers={TOKEN_HEADER: ""})
    assert r_empty.status_code == 403

    r_ok = client.request(method, path, json=body, headers=auth_headers())
    assert r_ok.status_code == 200


def test_hub_allows_ipv6_loopback_and_delete_cors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _build_seeded_hub(tmp_path, monkeypatch)
    ipv6_origin = f"http://[::1]:{DEFAULT_HUB_PORT}"

    preflight = client.options(
        "/api/hub/signals/sig-seed-1",
        headers={
            "Origin": ipv6_origin,
            "Host": f"[::1]:{DEFAULT_HUB_PORT}",
            "Access-Control-Request-Method": "DELETE",
            "Access-Control-Request-Headers": "X-Bento-Token",
        },
    )
    assert preflight.status_code == 200
    assert preflight.headers.get("access-control-allow-origin") == ipv6_origin
    assert "DELETE" in preflight.headers.get("access-control-allow-methods", "")

    evil_preflight = client.options(
        "/api/hub/signals/sig-seed-1",
        headers={
            "Origin": "http://evil.example",
            "Access-Control-Request-Method": "DELETE",
        },
    )
    assert "access-control-allow-origin" not in {k.lower() for k in evil_preflight.headers}


def test_standalone_mcp_http_auth_cors_and_host_pinning(tmp_path: Path) -> None:
    app = create_standalone_mcp_http_app(puppy_home=tmp_path / ".code_puppy", host="127.0.0.1", port=8762)
    client = TestClient(app, base_url="http://127.0.0.1:8762")

    # Read-only GET /mcp remains accessible on trusted host
    assert client.get("/mcp").status_code == 200

    # Untrusted Host headers are blocked with 403 before route execution
    for bad_host in ("evil.com", "testserver", "127.0.0.1:9999"):
        assert client.get("/mcp", headers={"Host": bad_host}).status_code == 403
        assert (
            client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                headers={"Host": bad_host, **auth_headers()},
            ).status_code
            == 403
        )

    # Trusted loopback Host variants succeed
    for good_host in ("127.0.0.1:8762", "localhost:8762", "[::1]:8762"):
        assert client.get("/mcp", headers={"Host": good_host}).status_code == 200

    # POST /mcp requires X-Bento-Token
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    assert client.post("/mcp", json=ping).status_code == 403
    assert client.post("/mcp", json=ping, headers={TOKEN_HEADER: "bogus"}).status_code == 403
    ok_resp = client.post("/mcp", json=ping, headers=auth_headers())
    assert ok_resp.status_code == 200
    assert ok_resp.json()["result"] == {}

    # Loopback-only CORS
    evil_cors = client.options(
        "/mcp",
        headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert "access-control-allow-origin" not in {k.lower() for k in evil_cors.headers}

    good_cors = client.get("/mcp", headers={"Origin": "http://localhost:8762"})
    assert good_cors.headers.get("access-control-allow-origin") == "http://localhost:8762"

    # Default port=None standalone app also pins Host against testserver/evil.com while allowing loopback
    flex_app = create_standalone_mcp_http_app(puppy_home=tmp_path / ".code_puppy")
    assert TestClient(flex_app).get("/mcp").status_code == 403
    assert TestClient(flex_app, base_url="http://127.0.0.1").get("/mcp").status_code == 200
    assert TestClient(flex_app, base_url="http://[::1]:65535").get("/mcp").status_code == 200

    # Authority confusion (@) and non-numeric / out-of-range port suffixes must be rejected with 403
    flex_client = TestClient(flex_app, base_url="http://127.0.0.1")
    for spoofed_host in (
        "127.0.0.1:80@evil.com",
        "localhost:80@evil.com",
        "127.0.0.1:evil.com",
        "localhost:evil.com",
        "127.0.0.1:abc",
        "127.0.0.1:0",
        "127.0.0.1:99999",
        "127.0.0.1:",
        "[::1]:abc",
        "[::1]:0",
        "[::1]:99999",
        "[::1]:",
    ):
        assert flex_client.get("/mcp", headers={"Host": spoofed_host}).status_code == 403
        assert (
            is_allowed_loopback_host(
                spoofed_host,
                pinned_hosts={"127.0.0.1", "localhost", "[::1]"},
                allow_any_port=True,
            )
            is False
        )


def test_allowed_loopback_host_supports_custom_bento_allowed_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BENTO_ALLOWED_HOSTS", "bento.internal,custom.local:9000")
    pinned = loopback_allowed_hosts("127.0.0.1", port=None)
    assert is_allowed_loopback_host("bento.internal", pinned_hosts=pinned, allow_any_port=True) is True
    assert is_allowed_loopback_host("bento.internal:8080", pinned_hosts=pinned, allow_any_port=True) is True
    assert is_allowed_loopback_host("custom.local:9000", pinned_hosts=pinned, allow_any_port=True) is True
    assert is_allowed_loopback_host("bento.internal:abc", pinned_hosts=pinned, allow_any_port=True) is False
    assert is_allowed_loopback_host("bento.internal:80@evil.com", pinned_hosts=pinned, allow_any_port=True) is False
    assert is_allowed_loopback_host("bento.internal:99999", pinned_hosts=pinned, allow_any_port=True) is False


def test_http_mcp_rejects_oversized_body_with_413_and_32090(tmp_path: Path) -> None:
    app = create_standalone_mcp_http_app(puppy_home=tmp_path / ".code_puppy")
    client = TestClient(app, base_url="http://127.0.0.1")

    oversized = b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"pad":"' + (b"a" * MAX_FRAME_BYTES) + b'"}}'
    resp = client.post(
        "/mcp",
        content=oversized,
        headers={"Content-Type": "application/json", **auth_headers()},
    )
    assert resp.status_code == 413
    body = resp.json()
    assert body["error"]["code"] == BENTO_ERR_PROTOCOL_CORRUPTION
    assert body["error"]["data"]["error_code"] == "BENTO_ERR_PROTOCOL_CORRUPTION"


def _frame_message(obj: dict[str, Any]) -> bytes:
    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    return f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw


def _parse_content_length_frames(raw_stdout: bytes) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    pos = 0
    while pos < len(raw_stdout):
        sep = raw_stdout.find(b"\r\n\r\n", pos)
        assert sep != -1, f"Unexpected unframed output at offset {pos}: {raw_stdout[pos:pos+120]!r}"
        hdr = raw_stdout[pos:sep].decode("ascii")
        assert hdr.lower().startswith("content-length:")
        length = int(hdr.split(":", 1)[1].strip())
        body_start = sep + 4
        body = raw_stdout[body_start : body_start + length]
        assert len(body) == length
        frames.append(json.loads(body.decode("utf-8")))
        pos = body_start + length
    return frames


def test_stdio_mcp_fd1_isolation_and_multibyte_content_length(tmp_path: Path) -> None:
    """Native fd 1 writes and Python print() inside stdio MCP server must go to stderr, never stdout."""
    script = """
import os, sys
from pathlib import Path
from tanukura_bento import mcp_server

orig_handle = mcp_server.BentoMCPDispatcher.handle_jsonrpc_message

def noisy_handle(self, msg):
    print("py-stdout-leak-noise")
    os.write(1, b"native-c-ext-fd1-leak\\n")
    return orig_handle(self, msg)

mcp_server.BentoMCPDispatcher.handle_jsonrpc_message = noisy_handle
raise SystemExit(mcp_server.run_stdio_mcp_server(puppy_home=Path(sys.argv[1]), watch_interval_sec=0.0))
"""
    puppy_home = tmp_path / ".code_puppy"
    init_msg = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2024-11-05", "clientInfo": {"name": "狸-client"}},
    }
    ping_msg = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
    stdin_bytes = _frame_message(init_msg) + _frame_message(ping_msg)

    proc = subprocess.run(
        [sys.executable, "-c", script, str(puppy_home)],
        input=stdin_bytes,
        capture_output=True,
        timeout=15.0,
        check=True,
    )
    assert b"native-c-ext-fd1-leak" not in proc.stdout
    assert b"py-stdout-leak-noise" not in proc.stdout
    assert b"native-c-ext-fd1-leak" in proc.stderr
    assert b"py-stdout-leak-noise" in proc.stderr

    frames = _parse_content_length_frames(proc.stdout)
    assert len(frames) == 2
    assert frames[0]["id"] == 1
    assert frames[0]["result"]["serverInfo"]["name"] == "tanukura-bento"
    assert frames[1] == {"jsonrpc": "2.0", "id": 2, "result": {}}


def test_stdio_mcp_16mib_cap_and_corruption_codes(tmp_path: Path) -> None:
    """Oversized Content-Length, oversized NDJSON, and unframed corruption emit -32090."""
    import io

    puppy_home = tmp_path / ".code_puppy"

    # 1. Oversized Content-Length header
    in_cl = io.StringIO(f"Content-Length: {MAX_FRAME_BYTES + 1}\r\n\r\n")
    out_cl = io.StringIO()
    run_stdio_mcp_server(puppy_home=puppy_home, stdin=in_cl, stdout=out_cl, watch_interval_sec=0.0)
    frames = _parse_content_length_frames(out_cl.getvalue().encode("utf-8"))
    assert len(frames) == 1
    assert frames[0]["error"]["code"] == BENTO_ERR_PROTOCOL_CORRUPTION
    assert frames[0]["error"]["data"]["error_code"] == "BENTO_ERR_PROTOCOL_CORRUPTION"

    # 2. Invalid Content-Length header
    in_bad_cl = io.StringIO("Content-Length: not-a-number\r\n\r\n")
    out_bad_cl = io.StringIO()
    run_stdio_mcp_server(puppy_home=puppy_home, stdin=in_bad_cl, stdout=out_bad_cl, watch_interval_sec=0.0)
    frames_bad = _parse_content_length_frames(out_bad_cl.getvalue().encode("utf-8"))
    assert frames_bad[0]["error"]["code"] == BENTO_ERR_PROTOCOL_CORRUPTION

    # 3. Framing corruption after Content-Length mode is active
    valid_ping = _frame_message({"jsonrpc": "2.0", "id": 1, "method": "ping"}).decode("utf-8")
    in_corrupt = io.StringIO(valid_ping + "raw unframed garbage\n")
    out_corrupt = io.StringIO()
    run_stdio_mcp_server(puppy_home=puppy_home, stdin=in_corrupt, stdout=out_corrupt, watch_interval_sec=0.0)
    frames_corrupt = _parse_content_length_frames(out_corrupt.getvalue().encode("utf-8"))
    assert len(frames_corrupt) == 2
    assert frames_corrupt[1]["error"]["code"] == BENTO_ERR_PROTOCOL_CORRUPTION

    # 4. Oversized NDJSON line (> 16 MiB)
    in_ndjson = io.StringIO("x" * (MAX_FRAME_BYTES + 16) + "\n")
    out_ndjson = io.StringIO()
    run_stdio_mcp_server(puppy_home=puppy_home, stdin=in_ndjson, stdout=out_ndjson, watch_interval_sec=0.0)
    nd_err = json.loads(out_ndjson.getvalue().strip())
    assert nd_err["error"]["code"] == BENTO_ERR_PROTOCOL_CORRUPTION

    # 5. Content-Type header before Content-Length on the first framed message
    ping_body = '{"jsonrpc":"2.0","id":7,"method":"ping"}'
    in_ct_first = io.StringIO(
        f"Content-Type: application/json\r\nContent-Length: {len(ping_body)}\r\n\r\n{ping_body}"
    )
    out_ct_first = io.StringIO()
    run_stdio_mcp_server(puppy_home=puppy_home, stdin=in_ct_first, stdout=out_ct_first, watch_interval_sec=0.0)
    ct_frames = _parse_content_length_frames(out_ct_first.getvalue().encode("utf-8"))
    assert ct_frames == [{"jsonrpc": "2.0", "id": 7, "result": {}}]

    # 6. Content-Type header without Content-Length emits -32090, not -32700
    in_ct_no_cl = io.StringIO(f"Content-Type: application/json\r\n\r\n{ping_body}")
    out_ct_no_cl = io.StringIO()
    run_stdio_mcp_server(puppy_home=puppy_home, stdin=in_ct_no_cl, stdout=out_ct_no_cl, watch_interval_sec=0.0)
    ct_err_frames = _parse_content_length_frames(out_ct_no_cl.getvalue().encode("utf-8"))
    assert len(ct_err_frames) == 1
    assert ct_err_frames[0]["error"]["code"] == BENTO_ERR_PROTOCOL_CORRUPTION


def test_runtime_worker_fd1_isolation_and_16mib_cap(tmp_path: Path) -> None:
    """Worker CLI must isolate fd 1 from C-extension writes and enforce 16 MiB Content-Length cap."""
    # 1. Pre-spawn 16 MiB rejection in invoke_tool_via_isolated_worker
    oversized_res, imgs = invoke_tool_via_isolated_worker("svg_create", {"blob": "x" * (MAX_FRAME_BYTES + 1)})
    assert imgs == []
    assert oversized_res["ok"] is False
    assert oversized_res["code"] == BENTO_ERR_PROTOCOL_CORRUPTION
    assert oversized_res["error_code"] == "BENTO_ERR_PROTOCOL_CORRUPTION"

    # 2. Subprocess _run_worker_call_cli fd 1 isolation (native os.write(1, ...) goes to stderr)
    script = """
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
    req_bytes = _frame_message({"tool": "noisy_tool", "arguments": {"text": "狸-ok"}})
    proc = subprocess.run(
        [sys.executable, "-c", script],
        input=req_bytes,
        capture_output=True,
        timeout=15.0,
        check=True,
    )
    assert b"worker-c-ext-leak" not in proc.stdout
    assert b"worker-py-leak" not in proc.stdout
    assert b"worker-c-ext-leak" in proc.stderr
    assert b"worker-py-leak" in proc.stderr

    frames = _parse_content_length_frames(proc.stdout)
    assert len(frames) == 1
    assert frames[0]["result"] == {"ok": True, "echo": "狸-ok"}

    # 3. Real isolated worker tool invocation end-to-end
    svg_path = tmp_path / "isolated_ok.svg"
    res, res_imgs = invoke_tool_via_isolated_worker(
        "svg_create",
        {"output_path": str(svg_path), "width": 32, "height": 32, "raw_body": '<circle cx="16" cy="16" r="10"/>'},
    )
    assert isinstance(res, dict)
    assert svg_path.exists()
    assert len(res_imgs) == 1


def test_dur05_env_and_argv_scrubbing(monkeypatch: pytest.MonkeyPatch) -> None:
    """DUR-05: Secrets in parent env and worker argv must be scrubbed/rejected."""
    monkeypatch.setenv("BENTO_TOKEN", "super-secret-bento-token")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-openai")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret")
    monkeypatch.setenv("SESSION_COOKIE", "cookie-val")
    monkeypatch.setenv("TANUKURA_TOOLS_ROOT", "/tmp/tools")

    cleaned = scrub_worker_env()
    for secret_var in ("BENTO_TOKEN", "OPENAI_API_KEY", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "SESSION_COOKIE"):
        assert secret_var not in cleaned
    assert cleaned.get("TANUKURA_TOOLS_ROOT") == "/tmp/tools"
    if "PATH" in os.environ:
        assert "PATH" in cleaned
    if "PATHEXT" in os.environ:
        assert "PATHEXT" in cleaned

    # Verify validate_worker_argv blocks secret flags and env assignments
    assert validate_worker_argv([sys.executable, "-m", "tanukura_bento.runtime", "--worker-call"])
    assert validate_worker_argv(
        [sys.executable, "-P", "-u", "-W", "default", "-v", "-c", "print(1)", "-m", "json.tool", "--port=8760", "--profile=dev", "--path=/tmp/x"]
    )
    for bad_argv in (
        ["python", "--token", "abc"],
        ["python", "--token xyz"],
        ["python", "--foo --api-key=xyz"],
        ["python", "--api-key=sk-123"],
        ["python", "BENTO_TOKEN=xyz"],
        ["python", "--auth-secret=val"],
        ["python", "-k", "secret"],
        ["python", "-k secret"],
        ["python", "-k=secret"],
        ["python", "-ksecret"],
        ["python", "-k123"],
        ["python", "-p", "secret"],
        ["python", "-p secret"],
        ["python", "-p=secret"],
        ["python", "-psecret"],
    ):
        with pytest.raises(ValueError):
            validate_worker_argv(bad_argv)

    # Verify a real spawned contained subprocess cannot see parent secrets
    probe_proc = run_contained_subprocess(
        [
            sys.executable,
            "-c",
            "import json, os; print(json.dumps({k: k in os.environ for k in ('BENTO_TOKEN','OPENAI_API_KEY','GITHUB_TOKEN','TANUKURA_TOOLS_ROOT')}))",
        ],
        timeout_sec=10.0,
    )
    assert probe_proc.returncode == 0
    seen = json.loads(probe_proc.stdout.decode("utf-8"))
    assert seen["BENTO_TOKEN"] is False
    assert seen["OPENAI_API_KEY"] is False
    assert seen["GITHUB_TOKEN"] is False
    assert seen["TANUKURA_TOOLS_ROOT"] is True


def test_dur06_process_tree_containment_kills_grandchild_on_timeout(tmp_path: Path) -> None:
    """DUR-06: Timeout in run_contained_subprocess must kill BOTH child and grandchild PIDs."""
    pid_file = tmp_path / "grandchild.pid"
    child_code = (
        "import pathlib, subprocess, sys, time; "
        "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(gc.pid), encoding='utf-8'); "
        "time.sleep(60)"
    )

    with pytest.raises(subprocess.TimeoutExpired):
        run_contained_subprocess([sys.executable, "-c", child_code], timeout_sec=1.5)

    # Wait briefly if needed only to confirm OS process cleanup settled
    assert pid_file.exists(), "Child did not spawn grandchild before timeout"
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 1.0
    while _pid_alive(grandchild_pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _pid_alive(grandchild_pid) is False
