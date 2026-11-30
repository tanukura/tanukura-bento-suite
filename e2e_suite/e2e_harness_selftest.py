"""Self-tests validating `e2e_suite` fixtures, isolation, wire RPC, HTTP, Pax doubles, and git helpers."""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from e2e_suite.e2e_harness import (
    ALL_12_REPOS,
    BENTO_ERR_PROTOCOL_CORRUPTION,
    BENTO_SUITE_ROOT,
    CODE_PUPPY_REF_ROOT,
    MAX_FRAME_BYTES,
    TANUKURA_ROOT,
    TOOLS_ROOT,
    ExternalCapabilities,
    FakePaxHost,
    FakeSettingsStore,
    IsolatedBentoEnv,
    WireProtocolError,
    WireRpcClient,
    assert_host_pinned,
    assert_loopback_cors,
    audit_all_git_boundaries,
    build_bento_envelope,
    code_puppy_1_0_python,
    frame_message,
    headless_qt_env,
    http_request,
    inspect_git_boundary,
    is_legacy_plugin_dir,
    make_auth_headers,
    make_bento_meta,
    make_test_client,
    mock_lean_verifier,
    mock_llm_provider,
    mock_smolvm_sandbox,
    parse_framed_messages,
    pax_env_pythonpath,
    repo_python_executable,
    resolve_package_src,
    resolve_repo_path,
    resolve_tool_path,
    run_async,
    run_cli,
)

pytestmark = pytest.mark.e2e_harness


@pytest.mark.e2e_harness
def test_repo_discovery_all_12_and_wb04_aliases() -> None:
    assert TANUKURA_ROOT.is_dir()
    assert BENTO_SUITE_ROOT.is_dir()
    assert TOOLS_ROOT.is_dir()
    assert CODE_PUPPY_REF_ROOT.is_dir()

    for repo_name in ALL_12_REPOS:
        repo_path = resolve_repo_path(repo_name)
        assert repo_path.is_dir(), f"Missing repo: {repo_name}"

    assert resolve_repo_path("savage-keys") == resolve_repo_path("key-keep")
    assert resolve_repo_path("savage-web") == resolve_repo_path("web-weaver")
    assert resolve_package_src("key-keep").name in ("key_keep", "savage_keys")
    assert resolve_package_src("web-weaver").name in ("web_weaver", "savage_web")
    assert resolve_package_src("tanukura-bento-suite").name == "tanukura_bento"
    assert resolve_package_src("tanukura-sockets").name == "tanukura"

    for tool_name in (
        "chroma-canon",
        "cipher-crest",
        "folio-forge",
        "layout-lens",
        "mesh-marshal",
        "schema-smith",
        "sonic-synthesis",
        "tanukura-hub",
        "vm-vanguard",
    ):
        assert resolve_tool_path(tool_name).is_dir()

    bento_py = repo_python_executable("tanukura-bento-suite")
    assert bento_py.is_file()
    kk_py = repo_python_executable("key-keep")
    assert kk_py.is_file()

    cp_py = code_puppy_1_0_python()
    if cp_py is not None:
        assert cp_py.is_file()
        sp = pax_env_pythonpath()
        assert sp is not None and (sp / "pydantic_ai_pax").is_dir()


@pytest.mark.e2e_harness
def test_isolated_bento_env_isolation_and_restore(
    isolated_env: IsolatedBentoEnv,
    bento_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    assert bento_env is isolated_env
    expected_vars = (
        "TANUKURA_BENTO_HOME",
        "BENTO_HOME",
        "TANUKURA_PUPPY_HOME",
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "BENTO_TOKEN",
        "CODE_PUPPY_NO_SPLASH",
        "PYTHONUTF8",
        "PYTHONIOENCODING",
    )
    for var in expected_vars:
        assert os.environ.get(var), f"{var} must be populated in IsolatedBentoEnv"
    assert os.environ["TANUKURA_BENTO_HOME"] == os.environ["BENTO_HOME"]
    assert os.environ["CODE_PUPPY_NO_SPLASH"] == "1"

    from tanukura_bento import auth, manifest

    assert manifest.get_bento_home() == isolated_env.bento_home.resolve()
    assert auth.get_bento_token() == isolated_env.token

    # Nested isolation without BENTO_TOKEN env must use auth.token and restore outer env cleanly.
    outer_bento_home = os.environ["TANUKURA_BENTO_HOME"]
    outer_token = os.environ["BENTO_TOKEN"]
    nested_root = tmp_path / "nested"
    with IsolatedBentoEnv(nested_root, set_token_env=False) as nested:
        assert os.environ["TANUKURA_BENTO_HOME"] == str(nested.bento_home)
        assert os.environ["BENTO_HOME"] == str(nested.bento_home)
        assert "BENTO_TOKEN" not in os.environ
        assert manifest.get_bento_home() == nested.bento_home.resolve()
        generated = auth.get_bento_token()
        assert generated
        assert (nested.bento_home / "auth.token").is_file()

    assert os.environ["TANUKURA_BENTO_HOME"] == outer_bento_home
    assert os.environ["BENTO_TOKEN"] == outer_token
    assert auth._cache == {}


@pytest.mark.e2e_harness
def test_free_port_http_auth_cors_host_pinning_and_live_http(
    isolated_env: IsolatedBentoEnv,
    free_port: int,
) -> None:
    assert isinstance(free_port, int) and 1024 <= free_port <= 65535
    from tanukura_bento.auth import require_bento_token

    app = FastAPI()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[f"http://127.0.0.1:{free_port}", "http://localhost:8760"],
        allow_credentials=True,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "X-Bento-Token"],
    )
    pinned = {f"127.0.0.1:{free_port}", f"localhost:{free_port}", "127.0.0.1", "localhost"}

    @app.middleware("http")
    async def _pin_host(request: Request, call_next: Any) -> Any:
        if (request.headers.get("host") or "").lower() not in pinned:
            return JSONResponse({"detail": "untrusted Host header"}, status_code=403)
        return await call_next(request)

    @app.get("/api/bento/manifest")
    def _manifest() -> dict[str, Any]:
        return {"app_id": "selftest", "ok": True}

    @app.post("/api/bento/events", dependencies=[Depends(require_bento_token)])
    def _post_event(payload: dict[str, Any]) -> dict[str, Any]:
        return {"accepted": True, "topic": payload.get("topic")}

    client = make_test_client(app, port=free_port)
    unauth = http_request(client, "POST", "/api/bento/events", include_auth=False, json={"topic": "x"})
    assert unauth.status_code == 403

    authed = http_request(client, "POST", "/api/bento/events", json={"topic": "selftest.ok"})
    assert authed.status_code == 200
    assert authed.json() == {"accepted": True, "topic": "selftest.ok"}

    assert_loopback_cors(client, "/api/bento/manifest", allowed_origin=f"http://127.0.0.1:{free_port}")
    assert_host_pinned(client, "/api/bento/manifest", trusted_host=f"127.0.0.1:{free_port}")

    hdrs = make_auth_headers(host="127.0.0.1:8760", origin="http://127.0.0.1:8760")
    assert hdrs["X-Bento-Token"] == isolated_env.token
    assert hdrs["Host"] == "127.0.0.1:8760"
    assert hdrs["Origin"] == "http://127.0.0.1:8760"

    # Also exercise live loopback HTTP via http_request(url, ...)
    live_port = isolated_env.alloc_port()
    expected_token = isolated_env.token

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            tok = self.headers.get("X-Bento-Token")
            code = 200 if tok == expected_token else 403
            body = json.dumps({"ok": code == 200}).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", live_port), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        live_ok = http_request(f"http://127.0.0.1:{live_port}", "GET", "/health")
        assert live_ok.status_code == 200 and live_ok.json()["ok"] is True
        live_denied = http_request(f"http://127.0.0.1:{live_port}", "GET", "/health", include_auth=False)
        assert live_denied.status_code == 403
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


@pytest.mark.e2e_harness
def test_wire_rpc_framing_16mib_and_corruption() -> None:
    meta = make_bento_meta(tenant_id="tnt_test", workspace_id="ws_test", taint_level="UNTRUSTED_EXTERNAL")
    assert meta["wire_version"] == "1.0"
    assert meta["taint_level"] == "UNTRUSTED_EXTERNAL"
    assert build_bento_envelope is make_bento_meta

    msg1 = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "echo",
        "params": {"label": "狸-tanukura"},
        "_bento": meta,
    }
    msg2 = {"jsonrpc": "2.0", "id": 2, "result": {"ok": True}}
    framed = frame_message(msg1) + frame_message(msg2)

    # Split mid-stream to verify partial buffering
    split_at = len(framed) // 2
    first_msgs, rem = parse_framed_messages(framed[:split_at])
    second_msgs, rem2 = parse_framed_messages(rem + framed[split_at:])
    assert rem2 == b""
    assert first_msgs + second_msgs == [msg1, msg2]

    # Outbound > MAX_FRAME_BYTES must raise WireProtocolError
    oversized_payload = {"jsonrpc": "2.0", "id": 3, "params": {"blob": "x" * 2048}}
    with pytest.raises(WireProtocolError) as exc_info:
        frame_message(oversized_payload, max_bytes=1024)
    assert exc_info.value.code == BENTO_ERR_PROTOCOL_CORRUPTION

    # Inbound Content-Length > MAX_FRAME_BYTES must raise -32090
    huge_header = f"Content-Length: {MAX_FRAME_BYTES + 1}\r\n\r\n{{}}".encode("ascii")
    with pytest.raises(WireProtocolError) as exc_info2:
        parse_framed_messages(huge_header)
    assert exc_info2.value.code == BENTO_ERR_PROTOCOL_CORRUPTION

    # Non-header stdout pollution must raise -32090
    with pytest.raises(WireProtocolError) as exc_info3:
        parse_framed_messages(b"print('oops stdout leak')\r\nContent-Length: 2\r\n\r\n{}")
    assert exc_info3.value.code == BENTO_ERR_PROTOCOL_CORRUPTION


_WIRE_WORKER_SCRIPT = r"""
import json, os, sys

# Isolate stdout FD so accidental print() goes to stderr
proto_fd = os.dup(1)
os.dup2(2, 1)
proto_out = os.fdopen(proto_fd, "wb", buffering=0)
proto_in = sys.stdin.buffer

def read_frame():
    headers = {}
    buf = b""
    while b"\r\n\r\n" not in buf:
        ch = proto_in.read(1)
        if not ch:
            return None
        buf += ch
    hdr_block = buf.split(b"\r\n\r\n", 1)[0].decode("ascii")
    for line in hdr_block.split("\r\n"):
        k, _, v = line.partition(":")
        headers[k.strip().lower()] = v.strip()
    length = int(headers["content-length"])
    body = b""
    while len(body) < length:
        chunk = proto_in.read(length - len(body))
        if not chunk:
            raise EOFError("truncated frame")
        body += chunk
    return json.loads(body.decode("utf-8"))

def write_frame(obj):
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    hdr = f"Content-Length: {len(body)}\r\nContent-Type: application/vnd.tanukura.rpc+json; charset=utf-8\r\n\r\n".encode("ascii")
    proto_out.write(hdr + body)
    proto_out.flush()

initialized = False
cancelled = set()
last_notification = None
while True:
    msg = read_frame()
    if msg is None:
        break
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}
    if method == "bento.worker.initialize":
        write_frame({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "selected_wire_version": "1.0",
                "cartridge_id": "selftest-worker",
                "version": "0.1.0",
                "cartridge_digest": "sha256:selftest",
                "provided_capabilities": ["ping", "echo"],
                "pid": os.getpid(),
            },
        })
    elif method == "bento.worker.initialized":
        initialized = True
        last_notification = {
            "has_top_bento": "_bento" in msg,
            "has_params_bento": "_bento" in params,
        }
    elif method == "bento.worker.ping":
        write_frame({"jsonrpc": "2.0", "id": req_id, "result": {"pong": True, "initialized": initialized}})
    elif method == "echo":
        write_frame({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "echo": params.get("text"),
                "glyph": "狸",
                "has_top_bento": "_bento" in msg,
                "has_params_bento": "_bento" in params,
                "wire_version": (msg.get("_bento") or {}).get("wire_version"),
                "init_notification": last_notification,
            },
        })
    elif method == "bento.rpc.cancel":
        cancelled.add(params.get("request_id"))
        write_frame({"jsonrpc": "2.0", "id": params.get("request_id"), "error": {"code": -32005, "message": "cancelled"}})
    elif method == "slow":
        pass
"""


@pytest.mark.e2e_harness
def test_wire_rpc_3step_handshake_cancel_ping_over_stdio(wire_client: Any) -> None:
    client = wire_client.spawn([sys.executable, "-u", "-c", _WIRE_WORKER_SCRIPT])
    init_result = client.handshake(cartridge_id="selftest-worker")
    assert init_result["selected_wire_version"] == "1.0"
    assert init_result["cartridge_id"] == "selftest-worker"

    pong = client.ping()
    assert pong["result"]["pong"] is True
    assert pong["result"]["initialized"] is True

    echo = client.send_request("echo", {"text": "hello-狸"})
    assert echo["result"]["echo"] == "hello-狸"
    assert echo["result"]["glyph"] == "狸"
    assert echo["result"]["has_top_bento"] is True
    assert echo["result"]["has_params_bento"] is False
    assert echo["result"]["wire_version"] == "1.0"
    assert echo["result"]["init_notification"] == {"has_top_bento": True, "has_params_bento": False}

    echo_no_bento = client.send_request("echo", {"text": "no-meta"}, include_bento=False)
    assert echo_no_bento["result"]["has_top_bento"] is False
    assert echo_no_bento["result"]["has_params_bento"] is False

    pending_id = client.send_request("slow", {}, wait=False)
    client.cancel(pending_id)
    cancel_resp = client.wait_response(pending_id, timeout=5.0)
    assert cancel_resp["error"]["code"] == -32005

    rc = client.close()
    assert rc == 0


@pytest.mark.e2e_harness
def test_wire_rpc_wait_response_notification_before_eof_fifo_and_send_notification_omit() -> None:
    notif1 = {"jsonrpc": "2.0", "method": "bento.stream.chunk", "params": {"seq": 0}}
    notif2 = {"jsonrpc": "2.0", "method": "bento.stream.chunk", "params": {"seq": 1}}
    resp = {"jsonrpc": "2.0", "id": 42, "result": {"ok": True}}
    raw_in = frame_message(notif1) + frame_message(notif2) + frame_message(resp)
    writer_buf = io.BytesIO()
    client = WireRpcClient(reader=io.BytesIO(raw_in), writer=writer_buf)
    try:
        # Allow reader thread to enqueue [notif1, notif2, resp, None] before wait_response
        client._reader_thread.join(timeout=2.0)

        got_resp = client.wait_response(42, timeout=1.0)
        assert got_resp == resp
        assert client.recv_message(timeout=0.5) == notif1
        assert client.recv_message(timeout=0.5) == notif2
        with pytest.raises(EOFError):
            client.recv_message(timeout=0.5)

        client.send_notification("notify.no_bento", {"x": 1}, include_bento=False)
        parsed, rem = parse_framed_messages(writer_buf.getvalue())
        assert rem == b""
        assert len(parsed) == 1
        assert "_bento" not in parsed[0]
        assert parsed[0]["params"] == {"x": 1}
    finally:
        client.close()


@pytest.mark.e2e_harness
def test_run_cli_bento_help_and_utf8(isolated_env: IsolatedBentoEnv) -> None:
    res = run_cli(["bento", "--help"], env=isolated_env.env)
    assert res.returncode == 0, f"stderr={res.stderr}"
    assert "Tanukura Bento Suite" in res.stdout
    assert "tanukura_bento.cli" in res.argv

    utf8_res = run_cli(["python", "-c", "print('tanukura-狸-ok')"], env=isolated_env.env)
    assert utf8_res.returncode == 0
    assert "tanukura-狸-ok" in utf8_res.stdout

    kk_res = run_cli(["key-keep", "--help"], env=isolated_env.env)
    assert kk_res.returncode == 0, f"stderr={kk_res.stderr}"

    sk_res = run_cli(["savage-keys", "--help"], env=isolated_env.env)
    assert sk_res.returncode == 0, f"stderr={sk_res.stderr}"

    ww_res = run_cli(["web-weaver", "--help"], env=isolated_env.env)
    assert ww_res.returncode == 0, f"stderr={ww_res.stderr}"

    sw_res = run_cli(["savage-web", "--help"], env=isolated_env.env)
    assert sw_res.returncode == 0, f"stderr={sw_res.stderr}"


@pytest.mark.e2e_harness
def test_fake_pax_host_commands_settings_reload_and_store(
    fake_pax_host: FakePaxHost,
    fake_settings_store: FakeSettingsStore,
    tmp_path: Path,
) -> None:
    @dataclass(frozen=True)
    class _FakeCmd:
        name: str
        description: str
        handler: Any
        complete: Any

    @dataclass
    class _FakeRow:
        key: str
        choices: tuple[str, ...] = ()

    class _FakeSource:
        title = "Tanukura"

        def rows(self) -> list[_FakeRow]:
            return [_FakeRow(key="profile", choices=("minimal", "full")), _FakeRow(key="action_btn", choices=("a", "b"))]

    class _FakeMenu:
        source = _FakeSource()
        actions = {"action_btn": lambda: None}
        menus: dict[str, Any] = {}

    class _FakeSettings(BaseModel):
        profile: str = "minimal"
        auto_start: bool = False

    class _FakePlugin:
        def get_commands(self) -> list[_FakeCmd]:
            async def _handler(args: list[str]) -> str:
                return f"handled:{','.join(args)}"

            return [
                _FakeCmd("tanukura", "Open Tanukura", _handler, lambda args: ["status", "loadout"]),
                _FakeCmd("t", "Alias", _handler, lambda args: ["status"]),
                _FakeCmd("狸", "Tanukura glyph", _handler, lambda args: ["status", "dash"]),
            ]

    plugin = _FakePlugin()
    validated = fake_pax_host.validate_commands(plugin)
    assert [c.name for c in validated] == ["tanukura", "t", "狸"]

    assert run_async(fake_pax_host.run_command(plugin, "/狸 status")) == "handled:status"
    assert fake_pax_host.complete_command(plugin, "/狸 ") == ["status", "dash"]
    assert fake_pax_host.complete_command(plugin, "/tanuk") == ["tanukura"]

    loaded = fake_pax_host.settings(_FakeSettings)
    assert loaded.profile == "minimal"
    fake_pax_host.save_settings(_FakeSettings(profile="full", auto_start=True))
    assert fake_pax_host.settings(_FakeSettings).profile == "full"
    assert fake_settings_store.plugins()[0]["settings"]["profile"] == "full"

    run_async(fake_pax_host.plugins.reload("tanukura"))
    assert fake_pax_host.plugins.reloaded_names == ["tanukura"]
    assert len(fake_pax_host.plugins.reload_calls) == 1

    space_rules = fake_pax_host.check_settings_menu_space_cycling(_FakeMenu())
    assert space_rules == {"profile": True, "action_btn": False}

    # Verify FakeSettingsStore schema & file approval
    fake_settings_store.set("theme", "dark")
    assert fake_settings_store.overrides()["theme"] == "dark"
    sample = tmp_path / "plugin.py"
    sample.write_text("# ok", encoding="utf-8")
    fake_settings_store.approve_files({sample: "abc123"})
    assert fake_settings_store.approved_sha256(sample) == "abc123"
    assert fake_settings_store.plugins_dir == fake_settings_store.path.parent / "plugins"

    # Legacy plugin detection
    legacy_dir = tmp_path / "legacy_plugin"
    legacy_dir.mkdir()
    (legacy_dir / "__init__.py").write_text("", encoding="utf-8")
    (legacy_dir / "register_callbacks.py").write_text("", encoding="utf-8")
    assert is_legacy_plugin_dir(legacy_dir) is True

    modern_dir = tmp_path / "modern_plugin"
    modern_dir.mkdir()
    (modern_dir / "__init__.py").write_text("", encoding="utf-8")
    assert is_legacy_plugin_dir(modern_dir) is False

    # Empty BaseModel requires validation & Field(alias=...) support
    class _EmptyCfg(BaseModel):
        pass

    with pytest.raises(ValueError):
        fake_pax_host.settings(_EmptyCfg, requires={"bogus_field": ["cap"]})

    class _AliasCfg(BaseModel):
        opt: str = Field(default="a", alias="optAlias")

    alias_loaded = fake_pax_host.settings(_AliasCfg, requires={"optAlias": ["cap_a"]})
    assert alias_loaded.opt == "a"
    assert fake_pax_host.requirements["optAlias"] == ("cap_a",)

    # PluginHost parity attributes & async helpers
    assert fake_pax_host.sessions is None
    assert fake_pax_host.live is None
    assert fake_pax_host.status is None
    assert run_async(fake_pax_host.resolve_model("gpt-5")) == "gpt-5"
    assert fake_pax_host.model_settings("gpt-5") is None
    assert run_async(fake_pax_host.default_model()) is None
    assert run_async(fake_pax_host.default_model_name()) is None

    async def _async_identity(val: str) -> str:
        return f"resolved:{val}"

    async def _async_default() -> str:
        return "default-model"

    custom_host = FakePaxHost(
        status={"state": "ready"},
        sessions=[],
        live={"active": 1},
        default_model=_async_default,
        default_model_name=_async_default,
        resolve_model=_async_identity,
        model_settings=lambda name: {"model": name, "temperature": 0.0},
    )
    assert custom_host.status == {"state": "ready"}
    assert custom_host.sessions == []
    assert custom_host.live == {"active": 1}
    assert run_async(custom_host.resolve_model("gpt-5")) == "resolved:gpt-5"
    assert custom_host.model_settings("gpt-5") == {"model": "gpt-5", "temperature": 0.0}
    assert run_async(custom_host.default_model()) == "default-model"
    assert run_async(custom_host.default_model_name()) == "default-model"

    # Deterministic SQLite handle release without gc.collect()
    td = tempfile.mkdtemp(prefix="sqlite_close_")
    store_tmp = FakeSettingsStore(Path(td) / "config.db")
    store_tmp.set("theme", "dark")
    store_tmp.save_plugin({"id": "tanukura", "factory": "tanukura", "settings": {}})
    shutil.rmtree(td)
    assert not Path(td).exists()


@pytest.mark.e2e_harness
def test_external_capabilities_and_gated_fallbacks(isolated_env: IsolatedBentoEnv) -> None:
    caps = ExternalCapabilities.detect()
    summary = caps.summary_dict()
    assert set(summary.keys()) >= {"lean", "lake", "smolvm", "docker", "git", "uv", "has_llm_key", "has_display", "has_pyqt5"}

    absent_caps = ExternalCapabilities(
        lean=None,
        lake=None,
        smolvm=None,
        docker=None,
        git=caps.git,
        uv=caps.uv,
        code_puppy_python=caps.code_puppy_python,
        has_llm_key=False,
        llm_key_names=(),
        has_display=False,
        has_pyqt5=False,
    )
    qt_env = headless_qt_env(isolated_env.env, caps=absent_caps)
    assert qt_env.is_stub is True
    assert qt_env.env["QT_QPA_PLATFORM"] == "offscreen"

    lean_ok = mock_lean_verifier(
        "theorem add_comm_zero (n : Nat) : n + 0 = n := by sorry",
        "theorem add_comm_zero (n : Nat) : n + 0 = n := by simp",
        caps=absent_caps,
    )
    assert lean_ok.is_stub is True
    assert lean_ok.verified is True

    lean_cheat = mock_lean_verifier(
        "theorem t1 : True := by trivial",
        "theorem t1 : True := by sorry",
        caps=absent_caps,
    )
    assert lean_cheat.verified is False
    assert "forbidden_token:sorry" in lean_cheat.violations

    sbx = mock_smolvm_sandbox(
        [
            sys.executable,
            "-c",
            "import json, os; print(json.dumps({"
            "'egress': os.environ['TANUKURA_SANDBOX_NETWORK_EGRESS'], "
            "'temp': os.environ['TEMP'], "
            "'tmp': os.environ['TMP']"
            "}))",
        ],
        caps=absent_caps,
    )
    assert sbx.is_stub is True
    assert sbx.returncode == 0
    sbx_info = json.loads(sbx.stdout)
    assert sbx_info["egress"] == "deny_all"
    assert sbx_info["temp"] == str(sbx.workdir)
    assert sbx_info["tmp"] == str(sbx.workdir)
    assert not sbx.workdir.exists()

    llm = mock_llm_provider(["seeded-out"], caps=absent_caps)
    assert llm.is_stub is True
    assert llm.complete("hello")["text"] == "seeded-out"

    # Gate check: stubs MUST refuse when real capability is present
    real_caps = ExternalCapabilities(
        lean=Path("lean"),
        lake=Path("lake"),
        smolvm=Path("smolvm"),
        docker=None,
        git=caps.git,
        uv=caps.uv,
        code_puppy_python=caps.code_puppy_python,
        has_llm_key=True,
        llm_key_names=("OPENAI_API_KEY",),
        has_display=True,
        has_pyqt5=True,
    )
    with pytest.raises(RuntimeError):
        headless_qt_env(caps=real_caps)
    with pytest.raises(RuntimeError):
        mock_lean_verifier("theorem x : True := by trivial", "theorem x : True := by trivial", caps=real_caps)
    with pytest.raises(RuntimeError):
        mock_smolvm_sandbox([sys.executable, "-c", "pass"], caps=real_caps)
    with pytest.raises(RuntimeError):
        mock_llm_provider(caps=real_caps)


@pytest.mark.e2e_harness
def test_inspect_git_boundary_and_audit() -> None:
    bento_boundary = inspect_git_boundary(BENTO_SUITE_ROOT, name="tanukura-bento-suite")
    assert bento_boundary.branch == "main"
    assert bento_boundary.ahead_of_origin_main == 0

    cp_boundary = inspect_git_boundary(CODE_PUPPY_REF_ROOT, name="code_puppy_ref")
    assert cp_boundary.branch == "main"
    assert cp_boundary.dirty_files == ()
    assert cp_boundary.ahead_of_origin_main == 0

    all_boundaries = audit_all_git_boundaries(include_code_puppy_ref=True)
    assert set(ALL_12_REPOS).issubset(all_boundaries.keys())
    assert "code_puppy_ref" in all_boundaries
    for boundary in all_boundaries.values():
        assert boundary.ahead_of_origin_main in (0, None)
