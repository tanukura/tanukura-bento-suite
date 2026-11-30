"""End-to-end durability tests for `bento mcp`, `bento install` (all 8 harnesses), and Python ABI isolation."""

from __future__ import annotations

import base64
import io
import json
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient
from typer.testing import CliRunner

from tanukura_bento import (
    ALL_HARNESS_IDS,
    BentoMCPDispatcher,
    auth_headers,
    inspect_harness_installations,
    install_into_harnesses,
    invoke_tool_via_isolated_worker,
    run_stdio_mcp_server,
    uninstall_from_harnesses,
)
from tanukura_bento.cli import app
from tanukura_bento.code_puppy import apply_loadout_preset, set_cartridge_enabled
from tanukura_bento.hub_api import create_hub_app
from tanukura_bento.runtime import is_venv_abi_compatible, read_venv_python_abi


def test_mcp_server_dynamic_loadout_multimodal_png_and_stdio(tmp_path: Path) -> None:
    """Verify `bento mcp` dynamically filters tools to active TUI cartridges, emits list_changed, and returns PNGs."""
    puppy_home = tmp_path / ".code_puppy"
    apply_loadout_preset("minimal", puppy_home=puppy_home, reload_agent=False)

    disp = BentoMCPDispatcher(puppy_home=puppy_home)

    # 1. Initialize handshake
    init_resp, _ = disp.handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}
    )
    assert init_resp is not None
    assert init_resp["result"]["serverInfo"]["name"] == "tanukura-bento"
    assert init_resp["result"]["capabilities"]["tools"]["listChanged"] is True

    # 2. Minimal preset = 1 meta tool + 14 tools (Cipher Crest 7 + VM Vanguard 7) = 15 tools!
    list_resp, _ = disp.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert list_resp is not None
    tools_minimal = list_resp["result"]["tools"]
    names_minimal = {t["name"] for t in tools_minimal}
    assert len(tools_minimal) == 15
    assert "tanukura_bento_loadout" in names_minimal
    assert "svg_create" not in names_minimal

    # Calling a disabled cartridge's tool returns a clean actionable boundary error
    blocked_resp, _ = disp.handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "svg_validate", "arguments": {"svg_source": "<svg/>"}}}
    )
    assert blocked_resp is not None
    assert blocked_resp["result"]["isError"] is True
    assert "STANDBY/OFF" in blocked_resp["result"]["content"][0]["text"]

    # 3. Switch to `visual` preset via `tanukura_bento_loadout` -> pushes `notifications/tools/list_changed`!
    switch_resp, notifs = disp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "tanukura_bento_loadout", "arguments": {"action": "apply_preset", "target": "visual"}},
        }
    )
    assert switch_resp is not None and switch_resp["result"]["isError"] is False
    assert any(n.get("method") == "notifications/tools/list_changed" for n in notifs)

    # Now `tools/list` exposes 1 meta tool + 16 visual tools (Chroma Canon 10 + Layout Lens 6) = 17 tools!
    list_visual, _ = disp.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 5, "method": "tools/list"})
    assert list_visual is not None
    assert len(list_visual["result"]["tools"]) == 17

    # 4. Multimodal vision tool (`svg_create`) returns BOTH JSON TextContent AND real PNG ImageContent!
    svg_out = tmp_path / "seal.svg"
    call_svg, _ = disp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "svg_create",
                "arguments": {
                    "output_path": str(svg_out),
                    "width": 64,
                    "height": 64,
                    "raw_body": '<circle cx="32" cy="32" r="24" fill="#E03E26"/>',
                },
            },
        }
    )
    assert call_svg is not None
    blocks = call_svg["result"]["content"]
    assert any(b["type"] == "text" for b in blocks)
    img_blocks = [b for b in blocks if b["type"] == "image"]
    assert len(img_blocks) == 1
    assert img_blocks[0]["mimeType"] == "image/png"
    png_magic = base64.b64decode(img_blocks[0]["data"])[:8]
    assert png_magic == b"\x89PNG\r\n\x1a\n"

    # 5. Stdio stream framing + prompts/resources round-trip
    in_buf = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 10, "method": "prompts/list"}) + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 11, "method": "resources/read", "params": {"uri": "bento://loadout/status"}}) + "\n"
    )
    out_buf = io.StringIO()
    run_stdio_mcp_server(puppy_home=puppy_home, stdin=in_buf, stdout=out_buf, watch_interval_sec=0.0)
    out_lines = [json.loads(ln) for ln in out_buf.getvalue().splitlines() if ln.strip()]
    assert len(out_lines) == 2
    assert out_lines[0]["id"] == 10 and any(p["name"] == "tanukura" for p in out_lines[0]["result"]["prompts"])
    assert out_lines[1]["id"] == 11 and "enabled_cartridges" in out_lines[1]["result"]["contents"][0]["text"]


def test_hub_streamable_http_mcp_endpoint(tmp_path: Path, monkeypatch: object) -> None:
    """Verify `bento hub` serves MCP Streamable HTTP (`GET /mcp` and `POST /mcp`) cleanly."""
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(tmp_path / "bento_home"))  # type: ignore[attr-defined]
    monkeypatch.delenv("BENTO_TOKEN", raising=False)  # type: ignore[attr-defined]
    monkeypatch.setenv("TANUKURA_PUPPY_HOME", str(tmp_path / ".code_puppy"))  # type: ignore[attr-defined]
    set_cartridge_enabled("schema-smith", True, puppy_home=tmp_path / ".code_puppy", reload_agent=False)

    hub_app = create_hub_app(register_bento=False)
    client = TestClient(hub_app, base_url="http://127.0.0.1:8760")

    info = client.get("/mcp")
    assert info.status_code == 200
    assert info.json()["server"] == "tanukura-bento"

    rpc = client.post("/mcp", json={"jsonrpc": "2.0", "id": 99, "method": "tools/list"}, headers=auth_headers())
    assert rpc.status_code == 200
    tool_names = {t["name"] for t in rpc.json()["result"]["tools"]}
    assert "tanukura_bento_loadout" in tool_names
    assert "schema_standards_info" in tool_names


def test_python_abi_isolation_and_cross_version_worker_bridge(tmp_path: Path) -> None:
    """Prove Python version skew (`3.99` vs `.venv`) never injects foreign `.pyd`s and falls back to worker."""
    from tanukura_bento.code_puppy.plugin import _wrap_abi_resilient_callable

    fake_venv = tmp_path / "fake_py399_venv"
    fake_venv.mkdir()
    (fake_venv / "pyvenv.cfg").write_text("home = C:\\Python399\nversion_info = 3.99.1\n", encoding="utf-8")

    assert read_venv_python_abi(fake_venv) == (3, 99)
    assert is_venv_abi_compatible(fake_venv) is False
    assert is_venv_abi_compatible(fake_venv, host_abi=(3, 99)) is True

    # Simulate an in-process C-extension ImportError (e.g. host Python upgraded without compiled `resvg_py`)
    def _broken_in_process_svg_create(
        output_path: str,
        raw_body: str | None = None,
    ) -> dict:
        del output_path, raw_body
        raise ImportError("Simulated ABI mismatch: DLL load failed while importing resvg_py")

    resilient_fn = _wrap_abi_resilient_callable("svg_create", _broken_in_process_svg_create)
    target_svg = tmp_path / "worker_isolated.svg"
    worker_out = resilient_fn(
        str(target_svg),
        raw_body='<rect width="40" height="40" fill="#34D399"/>',
    )
    assert worker_out is not None
    assert target_svg.exists()
    # Direct worker invocation also returns decoded PNG bytes
    val, imgs = invoke_tool_via_isolated_worker(
        "svg_render_feedback",
        {"svg_source": str(target_svg), "emit_terminal_preview": False},
    )
    assert isinstance(val, dict) and val.get("output_path") is not None or "analysis" in val
    assert len(imgs) == 1 and imgs[0][0][:8] == b"\x89PNG\r\n\x1a\n"


def test_bento_install_all_harnesses_jsonc_empty_files_and_bootstrap(tmp_path: Path) -> None:
    """Verify `bento install` handles all 8 harnesses, 0-byte empty JSON, JSONC comments/commas, and boots MCP."""
    fake_home = tmp_path / "user_home"
    bento_home = tmp_path / "bento_state"
    puppy_home = fake_home / ".code_puppy"

    # Seed realistic edge cases found on real developer workstations:
    # 1. Empty 0-byte `~/.gemini/config/mcp_config.json` (Antigravity)
    agy_cfg = fake_home / ".gemini" / "config" / "mcp_config.json"
    agy_cfg.parent.mkdir(parents=True)
    agy_cfg.write_text("", encoding="utf-8")

    # 2. OpenCode `opencode.jsonc` with `//` comments, URLs (`https://`), and trailing commas!
    oc_cfg = fake_home / ".config" / "opencode" / "opencode.jsonc"
    oc_cfg.parent.mkdir(parents=True)
    oc_cfg.write_text(
        '{\n'
        '  // Existing OpenCode user configuration\n'
        '  "$schema": "https://opencode.ai/config.json",\n'
        '  "mcp": {\n'
        '    "playwright": {\n'
        '      "type": "remote",\n'
        '      "url": "http://127.0.0.1:9999/mcp",\n'
        '    },\n'
        '  },\n'
        '}\n',
        encoding="utf-8",
    )

    # 3. Existing Codex `config.toml` with custom model settings
    codex_cfg = fake_home / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True)
    codex_cfg.write_text('model = "gpt-5"\n', encoding="utf-8")

    # Install across ALL 8 harnesses!
    res = install_into_harnesses(
        ["all"],
        user_home=fake_home,
        bento_home=bento_home,
        puppy_home=puppy_home,
    )
    assert res["ok"] is True
    assert len(res["installed_harnesses"]) == len(ALL_HARNESS_IDS)

    # Verify backup created for pre-existing OpenCode config AND existing `playwright` server preserved!
    assert (oc_cfg.with_name("opencode.jsonc.tanukura.bak")).exists()
    oc_parsed = json.loads(oc_cfg.read_text(encoding="utf-8"))
    assert oc_parsed["mcp"]["playwright"]["url"] == "http://127.0.0.1:9999/mcp"
    assert oc_parsed["mcp"]["tanukura-bento"]["type"] == "local"
    assert oc_parsed["mcp"]["tanukura-bento"]["enabled"] is True

    # Verify 0-byte Antigravity `mcp_config.json` healed + `SKILL.md` written
    agy_parsed = json.loads(agy_cfg.read_text(encoding="utf-8"))
    assert "tanukura-bento" in agy_parsed["mcpServers"]
    assert (fake_home / ".gemini" / "config" / "skills" / "tanukura-bento" / "SKILL.md").exists()

    # Verify Codex TOML preserved `model = "gpt-5"` and added `[mcp_servers.tanukura_bento]`
    codex_txt = codex_cfg.read_text(encoding="utf-8")
    assert 'model = "gpt-5"' in codex_txt
    assert "[mcp_servers.tanukura_bento]" in codex_txt

    # Verify Claude Code slash commands (`/tanukura` and `/t`)
    assert (fake_home / ".claude" / "commands" / "tanukura.md").exists()
    assert (fake_home / ".claude" / "commands" / "t.md").exists()

    # Verify `inspect_harness_installations` reports all 8 installed
    audit = inspect_harness_installations(user_home=fake_home, puppy_home=puppy_home)
    assert all(h["installed"] for h in audit["harnesses"])

    # Actually spawn the generated `bento_mcp_entry.py` shim as a real OS subprocess and run `initialize`!
    py_exe = res["runtime"]["python"]
    entry_py = res["runtime"]["mcp_entry"]
    proc = subprocess.run(
        [py_exe, entry_py],
        input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15.0,
        check=True,
    )
    boot_reply = json.loads(proc.stdout.strip().splitlines()[0])
    assert boot_reply["result"]["serverInfo"]["name"] == "tanukura-bento"

    # Verify clean uninstall leaves `playwright` in OpenCode and `model = "gpt-5"` in Codex untouched!
    rem = uninstall_from_harnesses(["all"], user_home=fake_home, puppy_home=puppy_home)
    assert set(rem["removed_from"]) == set(ALL_HARNESS_IDS)
    oc_after = json.loads(oc_cfg.read_text(encoding="utf-8"))
    assert "playwright" in oc_after["mcp"] and "tanukura-bento" not in oc_after["mcp"]
    assert 'model = "gpt-5"' in codex_cfg.read_text(encoding="utf-8")

    # Verify CLI `bento install --status --json` + `--harness` + positional + `bento uninstall --harness`
    runner = CliRunner()
    cli_out = runner.invoke(app, ["install", "--status", "--json"])
    assert cli_out.exit_code == 0
    assert '"runtime"' in cli_out.stdout

    # Verify `--harness` and positional arguments parse cleanly via CLI
    help_install = runner.invoke(app, ["install", "--help"])
    assert help_install.exit_code == 0
    assert "--harness" in help_install.stdout
    help_uninstall = runner.invoke(app, ["uninstall", "--help"])
    assert help_uninstall.exit_code == 0
    assert "--harness" in help_uninstall.stdout
