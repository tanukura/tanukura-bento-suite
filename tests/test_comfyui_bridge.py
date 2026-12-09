"""Tests for ComfyUI chat bridge, UI+Subgraph API compiler, TUI output viewer renderer, and slash commands."""

from __future__ import annotations

import http.server
import json
import struct
import threading
import zlib
from pathlib import Path

from tanukura_tui.rom_genie import GeneratedOutput

from tanukura_bento.code_puppy.comfyui_bridge import (
    COMFYUI_TOOL_NAMES,
    comfy_cli_status,
    compile_ui_workflow_to_api_prompt,
    execute_comfyui_workflow_file,
    register_comfyui_tools_on_target,
)
from tanukura_bento.code_puppy.commands import format_help_overview, handle_tanukura_command
from tanukura_bento.code_puppy.template_preview import build_output_viewer_preview
from tanukura_bento.code_puppy.workflows import WORKFLOW_BY_ID


def _sample_anima_subgraph_workflow() -> dict:
    """Minimal faithful replica of ComfyUI's `image_anima_base_v1.json` UI+Subgraph workflow."""
    sg_id = "7b85231a-efd4-4929-89d9-7e849a2d4554"
    return {
        "nodes": [
            {"id": 48, "type": "MarkdownNote", "widgets_values": ["Guide"]},
            {"id": 46, "type": "SaveImage", "inputs": [{"name": "images", "link": 94}], "outputs": [], "widgets_values": ["Anima"]},
            {"id": 90, "type": sg_id, "inputs": [], "outputs": [{"name": "IMAGE", "links": [94]}], "widgets_values": []},
        ],
        "links": [[94, 90, 0, 46, 0, "IMAGE"]],
        "definitions": {
            "subgraphs": [
                {
                    "id": sg_id,
                    "name": "Text to Image (Anima Base v1.0)",
                    "inputs": [],
                    "outputs": [{"name": "IMAGE", "linkIds": [113]}],
                    "nodes": [
                        {"id": 71, "type": "CLIPLoader", "inputs": [], "widgets_values": ["qwen_3_06b_base.safetensors", "stable_diffusion", "default"]},
                        {"id": 72, "type": "VAELoader", "inputs": [], "widgets_values": ["qwen_image_vae.safetensors"]},
                        {"id": 73, "type": "VAEDecode", "inputs": [{"name": "samples", "link": 105}, {"name": "vae", "link": 106}], "widgets_values": []},
                        {"id": 74, "type": "EmptyLatentImage", "inputs": [], "widgets_values": [1024, 1024, 1]},
                        {"id": 75, "type": "CLIPTextEncode", "inputs": [{"name": "clip", "link": 107}], "widgets_values": ["worst quality"]},
                        {"id": 77, "type": "CLIPTextEncode", "inputs": [{"name": "clip", "link": 112}], "widgets_values": ["default anime prompt"]},
                        {"id": 78, "type": "UNETLoader", "inputs": [], "widgets_values": ["anima-base-v1.0.safetensors", "default"]},
                        {"id": 83, "type": "LoraLoaderModelOnly", "inputs": [{"name": "model", "link": 114}], "widgets_values": ["anima-turbo-lora-v0.2.safetensors", 1]},
                        {"id": 89, "type": "PrimitiveBoolean", "inputs": [], "widgets_values": [False]},
                        {"id": 84, "type": "ComfySwitchNode", "inputs": [{"name": "on_false", "link": 116}, {"name": "on_true", "link": 115}, {"name": "switch", "link": 124}], "widgets_values": [False]},
                        {
                            "id": 76,
                            "type": "KSampler",
                            "inputs": [
                                {"name": "model", "link": 117},
                                {"name": "positive", "link": 109},
                                {"name": "negative", "link": 110},
                                {"name": "latent_image", "link": 111},
                            ],
                            "widgets_values": [123456, "randomize", 30, 4.0, "euler", "simple", 1.0],
                        },
                    ],
                    "links": [
                        {"id": 105, "origin_id": 76, "origin_slot": 0, "target_id": 73, "target_slot": 0, "type": "LATENT"},
                        {"id": 106, "origin_id": 72, "origin_slot": 0, "target_id": 73, "target_slot": 1, "type": "VAE"},
                        {"id": 107, "origin_id": 71, "origin_slot": 0, "target_id": 75, "target_slot": 0, "type": "CLIP"},
                        {"id": 112, "origin_id": 71, "origin_slot": 0, "target_id": 77, "target_slot": 0, "type": "CLIP"},
                        {"id": 114, "origin_id": 78, "origin_slot": 0, "target_id": 83, "target_slot": 0, "type": "MODEL"},
                        {"id": 116, "origin_id": 78, "origin_slot": 0, "target_id": 84, "target_slot": 0, "type": "MODEL"},
                        {"id": 115, "origin_id": 83, "origin_slot": 0, "target_id": 84, "target_slot": 1, "type": "MODEL"},
                        {"id": 124, "origin_id": 89, "origin_slot": 0, "target_id": 84, "target_slot": 2, "type": "BOOLEAN"},
                        {"id": 117, "origin_id": 84, "origin_slot": 0, "target_id": 76, "target_slot": 0, "type": "MODEL"},
                        {"id": 109, "origin_id": 77, "origin_slot": 0, "target_id": 76, "target_slot": 1, "type": "CONDITIONING"},
                        {"id": 110, "origin_id": 75, "origin_slot": 0, "target_id": 76, "target_slot": 2, "type": "CONDITIONING"},
                        {"id": 111, "origin_id": 74, "origin_slot": 0, "target_id": 76, "target_slot": 3, "type": "LATENT"},
                        {"id": 113, "origin_id": 73, "origin_slot": 0, "target_id": -20, "target_slot": 0, "type": "IMAGE"},
                    ],
                }
            ]
        },
    }


def _mock_object_info() -> dict:
    return {
        "UNETLoader": {
            "input": {
                "required": {
                    "unet_name": [["anima-preview3-base.safetensors", "z_image_turbo_bf16.safetensors"]],
                    "weight_dtype": [["default", "fp8_e4m3fn"]],
                }
            }
        },
        "CLIPLoader": {
            "input": {
                "required": {
                    "clip_name": [["qwen_3_06b_base.safetensors"]],
                    "type": [["stable_diffusion", "lumina2"]],
                },
                "optional": {"device": [["default", "cpu"]]},
            }
        },
        "VAELoader": {"input": {"required": {"vae_name": [["qwen_image_vae.safetensors"]]}}},
        "LoraLoaderModelOnly": {
            "input": {"required": {"model": ["MODEL"], "lora_name": [["other_lora.safetensors"]], "strength_model": ["FLOAT", {}]}}
        },
        "CLIPTextEncode": {"input": {"required": {"text": ["STRING", {}], "clip": ["CLIP"]}}},
        "EmptyLatentImage": {"input": {"required": {"width": ["INT", {}], "height": ["INT", {}], "batch_size": ["INT", {}]}}},
        "KSampler": {
            "input": {
                "required": {
                    "model": ["MODEL"],
                    "seed": ["INT", {"control_after_generate": True}],
                    "steps": ["INT", {}],
                    "cfg": ["FLOAT", {}],
                    "sampler_name": [["euler", "er_sde"]],
                    "scheduler": [["simple", "normal"]],
                    "positive": ["CONDITIONING"],
                    "negative": ["CONDITIONING"],
                    "latent_image": ["LATENT"],
                    "denoise": ["FLOAT", {}],
                }
            }
        },
        "VAEDecode": {"input": {"required": {"samples": ["LATENT"], "vae": ["VAE"]}}},
        "SaveImage": {"output_node": True, "input": {"required": {"images": ["IMAGE"], "filename_prefix": ["STRING", {}]}}},
    }


def test_compile_anima_subgraph_prunes_disabled_lora_and_substitutes_compatible_vault_weight() -> None:
    wf = _sample_anima_subgraph_workflow()
    api_prompt, meta = compile_ui_workflow_to_api_prompt(
        wf,
        _mock_object_info(),
        prompt="masterpiece, anime, cyberpunk tanuki samurai",
        negative_prompt="blurry, lowres",
        width=896,
        height=1152,
        steps=24,
        cfg=4.5,
        seed=777,
        filename_prefix="TestAnima",
        use_turbo=False,
    )

    # SaveImage wired straight to flattened VAEDecode node `90:73`
    assert api_prompt["46"]["class_type"] == "SaveImage"
    assert api_prompt["46"]["inputs"]["images"] == ["90:73", 0]
    assert api_prompt["46"]["inputs"]["filename_prefix"] == "TestAnima"

    # Static ComfySwitchNode folded -> KSampler points directly to UNETLoader `90:78` & dead LoraLoader pruned!
    assert api_prompt["90:76"]["inputs"]["model"] == ["90:78", 0]
    assert "90:83" not in api_prompt
    assert "90:84" not in api_prompt
    assert "48" not in api_prompt  # MarkdownNote skipped

    # Compatible vault weight auto-substituted (`anima-base-v1.0` -> `anima-preview3-base`)!
    assert api_prompt["90:78"]["inputs"]["unet_name"] == "anima-preview3-base.safetensors"
    assert any("anima-preview3-base.safetensors" in s for s in meta["substitutions"])

    # Prompt, negative prompt, seed, steps, cfg, dimensions cleanly patched (`control_after_generate` stripped!)
    assert api_prompt["90:77"]["inputs"]["text"] == "masterpiece, anime, cyberpunk tanuki samurai"
    assert api_prompt["90:75"]["inputs"]["text"] == "blurry, lowres"
    assert api_prompt["90:74"]["inputs"]["width"] == 896
    assert api_prompt["90:74"]["inputs"]["height"] == 1152
    assert api_prompt["90:76"]["inputs"]["seed"] == 777
    assert api_prompt["90:76"]["inputs"]["steps"] == 24
    assert api_prompt["90:76"]["inputs"]["cfg"] == 4.5
    assert api_prompt["90:76"]["inputs"]["sampler_name"] == "euler"


def _make_test_png(width: int = 32, height: int = 32) -> bytes:
    """Create a valid 8-bit RGB PNG using pure stdlib (no Pillow required)."""

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # filter type 0
        for x in range(width):
            raw_rows.extend((min(255, 40 + x * 6), min(255, 90 + y * 5), 220))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(bytes(raw_rows))) + _chunk(b"IEND", b"")


def test_execute_workflow_against_mock_comfyui_server_and_render_output_viewer(tmp_path: Path, monkeypatch) -> None:
    png_bytes = _make_test_png(32, 32)

    submitted_prompts: list[dict] = []

    class _MockComfy(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            if self.path == "/system_stats":
                body = json.dumps({"system": {"comfyui_version": "0.18.1"}, "devices": [{"type": "cuda", "name": "RTX 5060 Ti", "vram_free": 14 * 1024**3, "vram_total": 16 * 1024**3}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/object_info":
                body = json.dumps(_mock_object_info()).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/history/pid-42"):
                hist = {
                    "pid-42": {
                        "status": {"completed": True, "status_str": "success"},
                        "outputs": {"46": {"images": [{"filename": "Anima_00001_.png", "subfolder": "", "type": "output"}]}},
                    }
                }
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(hist).encode())
            elif self.path.startswith("/view"):
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.end_headers()
                self.wfile.write(png_bytes)
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(n).decode())
            submitted_prompts.append(payload)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"prompt_id": "pid-42"}).encode())

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockComfy)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    try:
        wf_file = tmp_path / "anima.json"
        wf_file.write_text(json.dumps(_sample_anima_subgraph_workflow()), encoding="utf-8")

        monkeypatch.setattr(
            "tanukura_bento.code_puppy.comfyui_bridge.resolve_comfyui_endpoint",
            lambda *a, **kw: (f"http://127.0.0.1:{port}", True, {}),
        )
        monkeypatch.setattr("tanukura_bento.code_puppy.comfyui_bridge._easel_comfyui_dir", lambda: None)
        monkeypatch.setattr("tanukura_bento.code_puppy.comfyui_bridge.get_puppy_runtime_state_dir", lambda: tmp_path)

        res = execute_comfyui_workflow_file(
            str(wf_file),
            prompt="neon moonlit shrine",
            seed=123,
            auto_open_viewer=False,
        )
        assert res["ok"] is True
        assert res["prompt_id"] == "pid-42"
        assert len(submitted_prompts) == 1
        out_path = Path(res["primary_file"])
        assert out_path.is_file()

        # Verify TUI Output Viewer renders the real PNG cleanly in both Truecolor half-block & Braille modes!
        item = GeneratedOutput(file_path=str(out_path), prompt="neon moonlit shrine", seed=123, width=32, height=32)
        tc_prev = build_output_viewer_preview(item, 32, 16, mode="truecolor")
        assert tc_prev is not None and any("▀" in ln for ln in tc_prev.lines)
        br_prev = build_output_viewer_preview(item, 32, 16, mode="braille")
        assert br_prev is not None and any(0x2800 <= ord(ch) <= 0x28FF for ln in br_prev.lines for ch in ln)
    finally:
        srv.shutdown()
        srv.server_close()


def test_comfyui_toolset_workflow_and_slash_command_wiring() -> None:
    assert "comfyui-generate" in WORKFLOW_BY_ID
    assert "/t comfy" in format_help_overview()
    assert isinstance(comfy_cli_status(), dict)

    captured: list[str] = []

    class _Target:
        def tool_plain(self, *, name: str, metadata=None):
            def _dec(fn):
                captured.append(name)
                return fn

            return _dec

    register_comfyui_tools_on_target(_Target())
    assert tuple(captured) == COMFYUI_TOOL_NAMES

    help_out = handle_tanukura_command(["comfy", "help"])
    assert "/t comfy gen" in help_out
    assert "/t comfy view" in help_out


def test_tts_cartridge_guidance_always_on_capability_and_mcp_control_plane(tmp_path: Path, monkeypatch) -> None:
    """Agents & MCP control plane distinguish TTS Console Cartridges from the 9 Bento MCP Tool Packs."""
    from tanukura_tui.cartridge import CartridgeLibrary, builtin_easel_comfyui
    from tanukura_tui.console_deck import ConsoleDeckState

    from tanukura_bento.code_puppy.cartridge_runtime import persist_tts_deck_state, read_tts_deck_state
    from tanukura_bento.code_puppy.guidance import (
        build_tanukura_agent_guidance,
        explain_cartridge_taxonomy,
        get_tts_console_snapshot,
    )
    from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin
    from tanukura_bento.mcp_server import BentoMCPDispatcher

    # Isolate state + cartridge library into tmp_path
    lib = CartridgeLibrary(tmp_path / "tanukura" / "cartridges")
    comfy = builtin_easel_comfyui()
    lib.save(comfy)

    monkeypatch.setattr("tanukura_bento.code_puppy.cartridge_runtime.get_puppy_runtime_state_dir", lambda: tmp_path)
    monkeypatch.setattr("tanukura_bento.code_puppy.guidance.shared_cartridge_library", lambda: lib)
    monkeypatch.setattr("tanukura_bento.code_puppy.guidance._live_inprocess_deck_state", lambda: {})
    monkeypatch.setattr(
        "tanukura_bento.code_puppy.guidance._probe_comfyui_ports",
        lambda timeout=0.4: {
            "online": True,
            "worker_8189_online": True,
            "gui_8188_online": True,
            "active_endpoint": "http://127.0.0.1:8189",
        },
    )

    deck = ConsoleDeckState(library=lib, on_state_change=persist_tts_deck_state)
    deck.insert(comfy)
    deck.boot()

    persisted = read_tts_deck_state()
    assert persisted["seated"] is True
    assert persisted["cart_id"] == comfy.cart_id
    assert persisted["power_state"] == "online"

    # 1. Unified snapshot sees the seated TTS Console Cartridge & live ComfyUI worker
    snap = get_tts_console_snapshot(probe_live=True)
    assert snap["ok"] is True
    assert snap["seated_cartridge"]["cart_id"] == comfy.cart_id
    assert snap["seated_cartridge"]["power_state"] == "online"
    assert snap["comfyui_live"]["online"] is True

    # 2. Always-on dynamic guidance text distinguishes TTS Console Cartridges vs Bento Tool Packs
    #    and lists all 9 Bento Tool Packs with load-at-will instructions & format triggers.
    guide_txt = build_tanukura_agent_guidance(puppy_home=tmp_path, probe_live=True)
    assert "TTS Console Cartridges" in guide_txt
    assert "Bento Tool Packs" in guide_txt
    assert "### Bento Tool Packs (Load at Will)" in guide_txt
    assert "load_capability(id='chroma-canon')" in guide_txt
    assert "WebP" in guide_txt
    assert "tanukura_bento_loadout(action='enable', target='mesh-marshal')" in guide_txt
    assert comfy.cart_id in guide_txt
    assert "comfyui-studio" in guide_txt

    tax = explain_cartridge_taxonomy(puppy_home=tmp_path, probe_live=True)
    assert tax["ok"] is True
    assert tax["tts_console"]["seated_cartridge"]["cart_id"] == comfy.cart_id
    assert len(tax["bento_tool_packs"]) == 9

    # 3. Pax plugin registers always-on `tanukura-guidance` capability (defer_loading=False)
    #    and enriches deferred Bento Tool Pack descriptions with formats/standards + tool names.
    plugin = TanukuraBentoPlugin(host=None)
    caps = plugin.get_capabilities()
    guide_cap = next((c for c in caps if getattr(c, "id", None) == "tanukura-guidance"), None)
    assert guide_cap is not None
    assert getattr(guide_cap, "defer_loading", True) is False
    instr_fn = guide_cap.get_instructions()
    assert callable(instr_fn)
    assert "TTS Console Cartridges" in instr_fn(None)
    chroma_cap = next((c for c in caps if getattr(c, "id", None) == "chroma-canon"), None)
    assert chroma_cap is not None
    chroma_desc = str(getattr(chroma_cap, "description", "") or "")
    assert "WebP" in chroma_desc
    assert "image_convert" in chroma_desc
    assert "image_edit" in chroma_desc

    # 4. MCP Control Plane (`tanukura_bento_loadout`) exposes TTS carts in `status`, `tts_status`, `tts_list`, `guidance`
    disp = BentoMCPDispatcher(puppy_home=tmp_path, control_plane_only=True)
    st_res, _ = disp.call_mcp_tool("tanukura_bento_loadout", {"action": "status"})
    st = st_res["structuredContent"]
    assert st["ok"] is True
    assert "cartridge_terminology_note" in st
    assert st["tts_console"]["seated_cartridge"]["cart_id"] == comfy.cart_id

    tts_res, _ = disp.call_mcp_tool("tanukura_bento_loadout", {"action": "tts_status"})
    assert tts_res["structuredContent"]["seated_cartridge"]["cart_id"] == comfy.cart_id

    list_res, _ = disp.call_mcp_tool("tanukura_bento_loadout", {"action": "tts_list"})
    assert list_res["structuredContent"]["count"] >= 1

    g_res, _ = disp.call_mcp_tool("tanukura_bento_loadout", {"action": "guidance"})
    assert g_res["structuredContent"]["schema"] == "tanukura.guidance/v1"

    # 5. Self-correcting error when an agent tries `enable target="comfyui"` instead of `tts_status`!
    err_res, _ = disp.call_mcp_tool("tanukura_bento_loadout", {"action": "enable", "target": "comfyui"})
    assert err_res["isError"] is True
    err_msg = err_res["structuredContent"]["error"]
    assert "TTS Console Cartridge" in err_msg
    assert "tts_status" in err_msg


def test_holistic_multimodal_upload_3d_output_missing_node_detection_and_png_guard(
    tmp_path: Path, monkeypatch
) -> None:
    """Holistic workflow handles LoadImage upload, Save3DAdvanced .glb output, missing nodes, and rejects PNG workflow_path."""
    import http.server
    import threading

    from tanukura_bento.code_puppy.comfyui_bridge import (
        compile_ui_workflow_to_api_prompt,
        execute_comfyui_workflow_file,
    )
    from tanukura_bento.mcp_server import _LOADOUT_META_TOOL_SCHEMA

    # 1. MCP schema exposes imre_run & imre_benchmark
    actions = _LOADOUT_META_TOOL_SCHEMA["inputSchema"]["properties"]["action"]["enum"]
    assert "imre_run" in actions and "imre_benchmark" in actions

    # 2. Passing a PNG as workflow_path returns a clean structured error (NEVER raw JSONDecodeError!)
    img_path = tmp_path / "samurai.png"
    img_path.write_bytes(_make_test_png(16, 16))
    bad = execute_comfyui_workflow_file(str(img_path))
    assert bad["ok"] is False
    assert "input_image" in bad["error"]

    # 3. Missing custom node + missing COMBO weight are caught in compiler metadata
    wf_3d = {
        "nodes": [
            {"id": 1, "type": "LoadImage", "widgets_values": ["placeholder.png", "image"], "inputs": [], "outputs": [{"name": "IMAGE", "links": [1]}]},
            {
                "id": 2,
                "type": "CustomTrellisNode",
                "properties": {"cnr_id": "comfyui-trellis2"},
                "widgets_values": ["missing_trellis.safetensors"],
                "inputs": [{"name": "image", "type": "IMAGE", "link": 1}],
                "outputs": [{"name": "MESH", "links": [2]}],
            },
            {
                "id": 3,
                "type": "Save3DAdvanced",
                "widgets_values": ["3d/Samurai", {}, 1024, 1024],
                "inputs": [{"name": "model_3d", "type": "FILE_3D_GLB", "link": 2}],
                "outputs": [],
            },
        ],
        "links": [[1, 1, 0, 2, 0, "IMAGE"], [2, 2, 0, 3, 0, "FILE_3D_GLB"]],
    }
    partial_obj_info = {
        "LoadImage": {"input": {"required": {"image": [["placeholder.png"]]}}},
        "Save3DAdvanced": {
            "output_node": True,
            "input": {
                "required": {
                    "model_3d": ["FILE_3D_GLB"],
                    "filename_prefix": ["STRING"],
                    "viewport_state": ["LOAD3D"],
                    "width": ["INT"],
                    "height": ["INT"],
                }
            },
        },
    }
    _, meta_missing = compile_ui_workflow_to_api_prompt(wf_3d, partial_obj_info)
    assert "CustomTrellisNode" in meta_missing["missing_node_types"]
    assert "comfyui-trellis2" in meta_missing["missing_node_packages"]
    assert "3d_mesh" in meta_missing["output_modalities"]
    assert len(meta_missing["load_image_nodes"]) == 1

    # 4. Full loopback mock: POST /upload/image + POST /prompt + Save3DAdvanced .glb output capture!
    uploaded_names: list[str] = []
    submitted: list[dict] = []
    full_obj_info = {
        **partial_obj_info,
        "CustomTrellisNode": {
            "input": {"required": {"image": ["IMAGE"], "model_name": [["trellis_v2.safetensors"]]}}
        },
    }
    wf_3d_ok = json.loads(json.dumps(wf_3d))
    wf_3d_ok["nodes"][1]["widgets_values"] = ["trellis_v2.safetensors"]
    wf_json = tmp_path / "trellis3d.json"
    wf_json.write_text(json.dumps(wf_3d_ok), encoding="utf-8")

    class _Mock3DComfy(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):  # noqa: N802
            if self.path == "/object_info":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(full_obj_info).encode())
            elif self.path == "/history/pid-3d":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                hist = {
                    "pid-3d": {
                        "status": {"completed": True, "status_str": "success"},
                        "outputs": {
                            "3": {
                                "result": [{"filename": "Samurai_00001.glb", "subfolder": "3d", "type": "output"}]
                            }
                        },
                    }
                }
                self.wfile.write(json.dumps(hist).encode())
            elif self.path.startswith("/view?"):
                self.send_response(200)
                self.send_header("Content-Type", "model/gltf-binary")
                self.end_headers()
                self.wfile.write(b"glTF\x02\x00\x00\x00MOCKGLB")
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n)
            if self.path == "/upload/image":
                uploaded_names.append("samurai.png")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"name": "samurai.png", "subfolder": "", "type": "input"}).encode())
            elif self.path == "/prompt":
                submitted.append(json.loads(body.decode()))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"prompt_id": "pid-3d"}).encode())
            else:
                self.send_response(404)
                self.end_headers()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Mock3DComfy)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        monkeypatch.setattr(
            "tanukura_bento.code_puppy.comfyui_bridge.resolve_comfyui_endpoint",
            lambda *a, **kw: (f"http://127.0.0.1:{port}", True, {}),
        )
        monkeypatch.setattr("tanukura_bento.code_puppy.comfyui_bridge._easel_comfyui_dir", lambda: None)
        monkeypatch.setattr("tanukura_bento.code_puppy.comfyui_bridge.get_puppy_runtime_state_dir", lambda: tmp_path)

        res = execute_comfyui_workflow_file(str(wf_json), input_image=str(img_path), auto_open_viewer=False)
        assert res["ok"] is True
        assert uploaded_names == ["samurai.png"]
        assert submitted[0]["prompt"]["1"]["inputs"]["image"] == "samurai.png"
        assert len(res["mesh_files"]) == 1
        assert Path(res["mesh_files"][0]).is_file()
        assert res["primary_file"].endswith(".glb")
    finally:
        srv.shutdown()
        srv.server_close()


def test_human_friendly_guide_cart_comfy_imre_commands_and_tab_completion(tmp_path: Path, monkeypatch) -> None:
    """`/t guide`, `/t status`, `/t cart`, `/t comfy find/check`, `/t imre status`, and Tab completion all work cleanly."""
    from types import SimpleNamespace

    from tanukura_tui.cartridge import CartridgeLibrary, builtin_easel_comfyui, builtin_forma_forge

    from tanukura_bento.code_puppy.comfyui_bridge import search_comfyui_workflows
    from tanukura_bento.code_puppy.commands import format_guide_overview, format_status_report
    from tanukura_bento.code_puppy.completer import TanukuraCompleter

    lib = CartridgeLibrary(tmp_path / "tanukura" / "cartridges")
    comfy = builtin_easel_comfyui()
    forma = builtin_forma_forge()
    lib.save(comfy)
    lib.save(forma)
    monkeypatch.setattr("tanukura_bento.code_puppy.cartridge_runtime.get_puppy_runtime_state_dir", lambda: tmp_path)
    monkeypatch.setattr("tanukura_bento.code_puppy.cartridge_runtime.shared_cartridge_library", lambda: lib)
    monkeypatch.setattr("tanukura_bento.code_puppy.comfyui_bridge.shared_cartridge_library", lambda: lib)
    monkeypatch.setattr("tanukura_bento.code_puppy.guidance.shared_cartridge_library", lambda: lib)
    monkeypatch.setattr(
        "tanukura_bento.code_puppy.guidance._probe_comfyui_ports",
        lambda timeout=0.4: {"online": False, "worker_8189_online": False, "gui_8188_online": False, "active_endpoint": "http://127.0.0.1:8189"},
    )

    # 1. `/t guide` & `/t help`
    guide = handle_tanukura_command(["guide"], puppy_home=tmp_path)
    assert guide == format_guide_overview()
    assert "Console Carts" in guide and "/t comfy 3d" in guide and "/t imre" in guide
    help_txt = format_help_overview()
    assert "/t guide" in help_txt and "/t cart" in help_txt and "/t imre" in help_txt

    # 2. `/t status` shows BOTH Console Carts and Bento Tool Packs
    st_txt = format_status_report(puppy_home=tmp_path, probe_bento=False)
    assert "Console Cartridges" in st_txt and "Bento Tool Packs" in st_txt

    # 3. `/t cart` plain-English overview & list
    cart_st = handle_tanukura_command(["cart"], puppy_home=tmp_path)
    assert "Console Cartridges" in cart_st
    cart_ls = handle_tanukura_command(["cart", "list"], puppy_home=tmp_path)
    assert "forma-forge" in cart_ls

    # 4. Plain-English workflow search (`search_comfyui_workflows` & `/t comfy find`)
    found = search_comfyui_workflows("anima", limit=5)
    assert found["ok"] is True and found["total_matches"] >= 1
    find_out = handle_tanukura_command(["comfy", "find", "anima"], puppy_home=tmp_path)
    assert "Anima" in find_out

    # 5. `/t imre` help/usage (pure local, no container spawn needed for help)
    imre_help = handle_tanukura_command(["imre", "help"], puppy_home=tmp_path)
    assert "/t imre run" in imre_help and "/t imre bench" in imre_help

    # 6. Tab completion covers `cart`, `guide`, `imre`, and new `comfy` subcommands
    comp = TanukuraCompleter()

    def _complete(cmd: str) -> list[str]:
        doc = SimpleNamespace(text_before_cursor=cmd, cursor_position=len(cmd))
        return [c.text for c in comp.get_completions(doc, None)]

    top = _complete("/t ")
    assert {"cart", "comfy", "guide", "imre"}.issubset(set(top))
    assert {"3d", "check", "download", "find", "use"}.issubset(set(_complete("/t comfy ")))
    assert {"cheat", "check", "list", "seat", "start", "status", "stop"}.issubset(set(_complete("/t cart ")))
    assert {"bench", "build", "run", "status"}.issubset(set(_complete("/t imre ")))


def test_flux_kontext_prompt_tracing_and_bypassed_load_image_handling() -> None:
    """Regression: walk upstream through FluxGuidance/ReferenceLatent/ConditioningZeroOut & omit mode=4 source LoadImage."""
    from tanukura_bento.code_puppy.comfyui_bridge import compile_ui_workflow_to_api_prompt

    # Minimal UI graph reproducing Flux Kontext Dev Basic:
    # - Node 190: active LoadImage (mode=0)
    # - Node 191: bypassed optional second LoadImage (mode=4, no incoming links)
    # - Node 146: ImageStitch(image1=190, image2=191)
    # - Node 6: CLIPTextEncode with default swan demo text
    # - Node 177: ReferenceLatent(conditioning=6)
    # - Node 35: FluxGuidance(conditioning=177)
    # - Node 135: ConditioningZeroOut(conditioning=6)
    # - Node 31: KSampler(positive=35, negative=135)
    # - Node 136: SaveImage(images=31)
    wf = {
        "nodes": [
            {"id": 190, "type": "LoadImage", "mode": 0, "inputs": [], "outputs": [{"name": "IMAGE", "links": [1]}], "widgets_values": ["default.jpg"]},
            {"id": 191, "type": "LoadImage", "mode": 4, "inputs": [], "outputs": [{"name": "IMAGE", "links": [2]}], "widgets_values": ["default.jpg"]},
            {
                "id": 146,
                "type": "ImageStitch",
                "mode": 0,
                "inputs": [{"name": "image1", "link": 1}, {"name": "image2", "link": 2}],
                "outputs": [{"name": "IMAGE", "links": [3]}],
                "widgets_values": ["right", True, 0, "white"],
            },
            {"id": 6, "type": "CLIPTextEncode", "mode": 0, "inputs": [], "outputs": [{"name": "CONDITIONING", "links": [4, 5]}], "widgets_values": ["swan demo prompt"]},
            {
                "id": 177,
                "type": "ReferenceLatent",
                "mode": 0,
                "inputs": [{"name": "conditioning", "link": 4}, {"name": "latent", "link": 3}],
                "outputs": [{"name": "CONDITIONING", "links": [6]}],
                "widgets_values": [],
            },
            {
                "id": 35,
                "type": "FluxGuidance",
                "mode": 0,
                "inputs": [{"name": "conditioning", "link": 6}],
                "outputs": [{"name": "CONDITIONING", "links": [7]}],
                "widgets_values": [2.5],
            },
            {
                "id": 135,
                "type": "ConditioningZeroOut",
                "mode": 0,
                "inputs": [{"name": "conditioning", "link": 5}],
                "outputs": [{"name": "CONDITIONING", "links": [8]}],
                "widgets_values": [],
            },
            {
                "id": 31,
                "type": "KSampler",
                "mode": 0,
                "inputs": [{"name": "positive", "link": 7}, {"name": "negative", "link": 8}],
                "outputs": [{"name": "LATENT", "links": [9]}],
                "widgets_values": [42, "randomize", 20, 1.0, "euler", "simple", 1.0],
            },
            {"id": 136, "type": "SaveImage", "mode": 0, "inputs": [{"name": "images", "link": 9}], "outputs": [], "widgets_values": ["out"]},
        ],
        "links": [
            [1, 190, 0, 146, 0, "IMAGE"],
            [2, 191, 0, 146, 1, "IMAGE"],
            [3, 146, 0, 177, 1, "IMAGE"],
            [4, 6, 0, 177, 0, "CONDITIONING"],
            [5, 6, 0, 135, 0, "CONDITIONING"],
            [6, 177, 0, 35, 0, "CONDITIONING"],
            [7, 35, 0, 31, 0, "CONDITIONING"],
            [8, 135, 0, 31, 1, "CONDITIONING"],
            [9, 31, 0, 136, 0, "LATENT"],
        ],
    }

    # 1. Single-image edit: bypassed node 191 is omitted, prompt reaches node 6, negative_prompt does NOT clobber node 6!
    g1, m1 = compile_ui_workflow_to_api_prompt(
        wf,
        prompt="Convert this portrait into a linocut woodblock print.",
        negative_prompt="blurry, ugly",
        input_image="dumas_bust_512.png",
    )
    assert m1["applied_prompt"] == "Convert this portrait into a linocut woodblock print."
    assert g1["6"]["inputs"]["text"] == "Convert this portrait into a linocut woodblock print."
    assert "191" not in g1
    assert "image2" not in g1["146"]["inputs"]
    assert len(m1["load_image_nodes"]) == 1
    assert g1["190"]["inputs"]["image"] == "dumas_bust_512.png"

    # 2. Explicit 2-image edit: bypassed node 191 is un-bypassed so ImageStitch gets both images!
    g2, m2 = compile_ui_workflow_to_api_prompt(
        wf,
        prompt="Combine both portraits.",
        input_image="a.png",
        input_image_2="b.png",
    )
    assert "191" in g2
    assert g2["190"]["inputs"]["image"] == "a.png"
    assert g2["191"]["inputs"]["image"] == "b.png"
    assert g2["146"]["inputs"]["image2"] == ["191", 0]
    assert len(m2["load_image_nodes"]) == 2




