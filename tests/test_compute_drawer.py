"""The live TENSOR (Compute + Console Deck) and EMULATOR tabs inside the drawer."""

from __future__ import annotations

import re

from tanukura_tui.cartridge import CartridgeLibrary
from tanukura_tui.compute import ComputeDevice, ComputePanel, ComputeSample
from tanukura_tui.console_deck import ConsoleDeckState
from tanukura_tui.emulator_view import EmulatorPanel
from tanukura_tui.tui_config_view import TuiConfigPanel

from tanukura_bento.code_puppy.chat_tui import ChatFrame

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _strip_lines(lines: list[str]) -> list[str]:
    return [_ANSI.sub("", line) for line in lines]


def _frame(tmp_path=None) -> ChatFrame:
    lib = CartridgeLibrary(tmp_path)
    deck = ConsoleDeckState(lib)
    return ChatFrame(
        compute=ComputePanel(console_deck=deck),
        emulator=EmulatorPanel(lib),
        tui_config=TuiConfigPanel(),
    )


def test_live_tensor_tab_renders_console_deck_and_no_timeline_chrome() -> None:
    """`TENSOR`, `TTS`, `ROM GENIE`, `EMULATOR`, and `TUI CONFIGURATIONS` all render cleanly with ` | ` separators."""
    frame = _frame()
    frame.drawer.ratio = 0.55
    frame.push_compute(
        ComputeSample(
            devices=(
                ComputeDevice(
                    "gpu0",
                    sm_pct=42,
                    vram_used_gb=8,
                    vram_total_gb=24,
                    ttft_ms=1200,
                    ttft_p95_ms=4200,
                    ttft_p99_ms=9800,
                    ttft_last_ms=950,
                    inter_token_ms=14,
                    itl_samples_ms=(14, 14, 15, 14),
                ),
            )
        )
    )
    joined = "\n".join(_strip_lines(frame.render(220, 56)))
    assert "[TENSOR] | TTS | ROM GENIE | EMULATOR | TUI CONFIGURATIONS" in joined
    assert "ACTIVE CARTRIDGE" in joined
    assert "LOCAL GPU" in joined
    assert "LEGEND" in joined
    assert "TIMELINE" not in joined

    # Switching to TTS tab displays TANUKURA TENSOR SYSTEM, permanent ROM Genie, MENU, and Cheat Browser
    frame.select_panel("tts")
    tts_joined = "\n".join(_strip_lines(frame.render(220, 56)))
    assert "TENSOR | [TTS] | ROM GENIE | EMULATOR | TUI CONFIGURATIONS" in tts_joined
    assert "TANUKURA TENSOR SYSTEM" in tts_joined
    assert "ROM GENIE" in tts_joined
    assert "MENU" in tts_joined

    # Switching to ROM GENIE tab displays the dedicated Cheat Workshop + Host Audit + full Catalog
    frame.select_panel("rom_genie")
    rg_joined = "\n".join(_strip_lines(frame.render(220, 56)))
    assert "TENSOR | TTS | [ROM GENIE] | EMULATOR | TUI CONFIGURATIONS" in rg_joined
    assert "ROM GENIE · CHEAT WORKSHOP" in rg_joined
    assert "HOST AUDIT & API" in rg_joined

    # Switching to TUI CONFIGURATIONS tab displays look, theme, Wagara background & live palette preview
    frame.select_panel("tui_config")
    cfg_joined = "\n".join(_strip_lines(frame.render(220, 56)))
    assert "TENSOR | TTS | ROM GENIE | EMULATOR | [TUI CONFIGURATIONS]" in cfg_joined
    assert "wagara background" in cfg_joined
    assert "LIVE PALETTE" in cfg_joined

    # Focusing TUI CONFIGURATIONS with alt+t lets the user cycle background & restore defaults cleanly
    assert frame.tui_config is not None
    try:
        before_bg = frame.tui_config.current_state()["background_style"]
        assert frame.handle_key("alt-t") == "panel"
        assert frame.drawer_focus is True
        assert frame.handle_key("down") == "panel"  # theme
        assert frame.handle_key("down") == "panel"  # wagara background
        assert frame.handle_key("right") == "panel"
        assert frame.tui_config.current_state()["background_style"] != before_bg
        assert frame.handle_key("escape") == "panel"
        assert frame.drawer_focus is False
    finally:
        frame.tui_config.reset_defaults()


def test_a_polled_compute_source_reaches_the_live_drawer() -> None:
    frame = ChatFrame(
        compute=ComputePanel(),
        compute_source=lambda: ComputeSample(
            devices=(ComputeDevice("gpu0", sm_pct=55, vram_used_gb=18, vram_total_gb=100),),
        ),
    )
    frame.select_panel("tensor")
    lines = _strip_lines(frame.render(120, 40))
    assert any("[TENSOR]" in line for line in lines)
    assert any("18.0/100G" in line for line in lines)


def test_removed_timeline_hotkeys_are_not_consumed_by_drawer() -> None:
    """Removed chords (`alt+m`, `alt+y`, timeline keys) are unbound and no longer consumed."""
    frame = _frame()
    frame.select_panel("tensor")
    for key in ("alt-m", "alt-y", "alt-s", "alt--", "alt-+", "alt-=", "alt-p"):
        assert frame.panel_key(key) is False
    hint = _ANSI.sub("", frame.drawer_hint_row(120))
    assert "ctrl+d drawer" in hint
    assert "alt+t focus" in hint
    assert "alt←/→ width" in hint
    assert "alt+y" not in hint
    assert "alt+m" not in hint
    assert "alt+s" not in hint
    assert "alt+/-" not in hint
    assert "alt+p" not in hint


def test_split_column_polls_compute_source_live() -> None:
    """Guardrail contract: `split_column()` refreshes `compute_source` so live drawer frames never go stale."""
    now = [10.0]
    calls = [0]

    def source() -> ComputeSample:
        calls[0] += 1
        return ComputeSample(devices=(ComputeDevice("gpu0", sm_pct=float(calls[0] * 10)),))

    frame = ChatFrame(compute=ComputePanel(), compute_source=source, clock=lambda: now[0])
    frame.select_panel("tensor")
    assert frame.split_column(120, 30) is not None
    assert calls[0] == 1
    now[0] = 10.1
    assert frame.split_column(120, 30) is not None
    assert calls[0] == 1
    now[0] = 10.5
    assert frame.split_column(120, 30) is not None
    assert calls[0] == 2


def test_alt_t_focuses_drawer_tab_cycles_tabs_and_alt_f_favorites(tmp_path) -> None:
    """`alt+t` focuses drawer, `Tab` switches top tabs, `Enter` loads `SAMURAI-KATANA`, `alt+f` favorites, `alt+t`/`Esc` returns."""
    frame = _frame(tmp_path)
    assert frame.drawer_focus is False
    assert frame.handle_key("alt-t") == "panel"
    assert frame.drawer_focus is True
    assert frame.active_panel == "tensor"
    focused_hint = _ANSI.sub("", frame.drawer_hint_row(120))
    assert "alt+t chat" in focused_hint
    assert "tab tabs" in focused_hint
    assert "shift+tab bento" in focused_hint

    # Tab to TTS -> Enter CARTRIDGES -> Enter SAMURAI-KATANA -> seated & blue READY!
    assert frame.handle_key("tab") == "panel"
    assert frame.active_panel == "tts"
    assert frame.handle_key("enter") == "panel"
    assert frame.compute.console_deck.menu_view == "cartridges"
    assert frame.handle_key("enter") == "panel"
    assert frame.compute.console_deck.inserted.name == "SAMURAI-KATANA"
    assert frame.compute.console_deck.led_state == "ready"
    assert frame.prompt == ""

    # Tab to ROM GENIE -> Shift+Tab into catalog -> Alt+F favorites top cheat!
    assert frame.handle_key("tab") == "panel"
    assert frame.active_panel == "rom_genie"
    assert frame.rom_genie is not None
    assert frame.handle_key("shift-tab") == "panel"
    assert frame.rom_genie.focus_zone == "catalog"
    assert frame.handle_key("alt-f") == "panel"
    assert "FAVORITED" in frame.rom_genie.status_message

    # alt+t releases focus back to chat prompt cleanly.
    assert frame.handle_key("alt-t") == "panel"
    assert frame.drawer_focus is False
    frame.handle_key("h")
    assert frame.prompt == "h"


def test_emulator_tab_blasts_new_cartridge_into_tensor_menu(tmp_path) -> None:
    """Blasting a custom cartridge in EMULATOR makes it immediately selectable in TTS -> MENU."""
    frame = _frame(tmp_path)
    assert frame.handle_key("alt-t") == "panel"
    assert frame.handle_key("tab") == "panel"
    assert frame.active_panel == "tts"
    assert frame.handle_key("tab") == "panel"
    assert frame.active_panel == "rom_genie"
    assert frame.handle_key("tab") == "panel"
    assert frame.active_panel == "emulator"
    frame.emulator.name = "SHOGUN-TP2"
    frame.emulator.workflow = "tp-cluster"
    spec = frame.emulator.blast()
    assert spec.name == "SHOGUN-TP2"
    assert (tmp_path / "shogun-tp2.cart.toml").is_file()
    names = [c.name for c in frame.compute.console_deck.library.list()]
    assert "SAMURAI-KATANA" in names and "SHOGUN-TP2" in names


def test_lmstudio_probe_never_hits_health_and_boot_activates_bridge_model(monkeypatch, tmp_path) -> None:
    """LM Studio probes only `/v1/models` (no `/health` error); booting `SAMURAI-KATANA` switches Code Puppy."""
    import sqlite3

    from tanukura_tui.cartridge import builtin_samurai_katana

    from tanukura_bento.code_puppy import cartridge_runtime, pax_plugin

    probed_urls: list[str] = []

    class _Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _Opener:
        def open(self, url: str, timeout: float = 1.0):
            probed_urls.append(url)
            return _Resp()

    monkeypatch.setattr(cartridge_runtime, "_OPENER", _Opener())
    assert cartridge_runtime._probe_endpoint("http://127.0.0.1:1234/v1", engine="lmstudio") is True
    assert probed_urls == ["http://127.0.0.1:1234/v1/models"]

    # Create a stand-in Code Puppy config.db and active Pax host to verify model registration + `/model` switch.
    db = tmp_path / "config.db"
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE models (name TEXT PRIMARY KEY)")
        con.execute("CREATE TABLE model_settings (model TEXT PRIMARY KEY, settings_json TEXT)")
        con.commit()

    dispatched: list[str] = []
    monkeypatch.setattr(pax_plugin, "dispatch_host_input", lambda cmd: dispatched.append(cmd) or True)

    switched, model_name = cartridge_runtime.activate_cartridge_in_code_puppy(builtin_samurai_katana(), db_path=db)
    assert switched is True
    assert model_name == "openai-chat:tanukura-tensor"
    assert dispatched == ["/model openai-chat:tanukura-tensor"]
    with sqlite3.connect(db) as con:
        row = con.execute("SELECT settings_json FROM model_settings WHERE model = ?", (model_name,)).fetchone()
    assert row is not None and "http://127.0.0.1:8766/v1" in row[0]


def test_preboot_provisions_offline_sparks_and_lmstudio_and_respects_warm_guard(monkeypatch) -> None:
    """BOOT pre-check launches offline TensorFold TP & LM Studio models, and never stomps a warm guarded model."""
    from tanukura_tui.cartridge import builtin_samurai_katana

    from tanukura_bento.code_puppy import cartridge_runtime

    spec = builtin_samurai_katana()
    tf_role = spec.roles[0]  # spark-tp2 / tensorfold / DeepSeek-V4.1-Flash-1017
    lms_role = spec.roles[1]  # spire-gpu / lmstudio / prism-ml/bonsai-27b

    # 1. Offline TensorFold -> pre-boot actually invokes `_start_tensorfold_cluster`, then re-probes online.
    tf_calls = []
    tf_probes = iter([(False, []), (True, ["DeepSeek-V4.1-Flash-1017"])])
    monkeypatch.setattr(cartridge_runtime, "_probe_served_models", lambda *_a, **_kw: next(tf_probes))
    monkeypatch.setattr(
        cartridge_runtime,
        "_start_tensorfold_cluster",
        lambda role: (tf_calls.append(role.model) or True, "started"),
    )
    ok, _ = cartridge_runtime.preboot_provision_role(tf_role, spec)
    assert ok is True and tf_calls == ["DeepSeek-V4.1-Flash-1017"]

    # 2. Offline LM Studio -> starts server + loads missing blasted model.
    lms_server = []
    lms_load = []
    lms_probes = iter([(False, []), (True, []), (True, ["prism-ml/bonsai-27b"])])
    monkeypatch.setattr(cartridge_runtime, "_probe_served_models", lambda *_a, **_kw: next(lms_probes))
    monkeypatch.setattr(cartridge_runtime, "_ensure_lmstudio_server", lambda: lms_server.append(True) or True)
    monkeypatch.setattr(
        cartridge_runtime,
        "_ensure_lmstudio_model",
        lambda role: (lms_load.append(role.model) or True, "loaded"),
    )
    ok_l, _ = cartridge_runtime.preboot_provision_role(lms_role, spec)
    assert ok_l is True and lms_server == [True] and lms_load == ["prism-ml/bonsai-27b"]

    # 3. Warm different model on Sparks with preserve_warm_cluster=True -> guarded, does NOT stomp.
    stomp_calls = []
    monkeypatch.setattr(cartridge_runtime, "_probe_served_models", lambda *_a, **_kw: (True, ["Other-Model-99B"]))
    monkeypatch.setattr(
        cartridge_runtime,
        "_start_tensorfold_cluster",
        lambda role: (stomp_calls.append(role.model) or True, "started"),
    )
    ok_g, note_g = cartridge_runtime.preboot_provision_role(tf_role, spec)
    assert ok_g is False and "guard" in note_g and stomp_calls == []


def test_easel_comfyui_cartridge_provisions_unloads_llm_and_verifies_template_models(
    tmp_path, monkeypatch
) -> None:
    """EASEL-COMFYUI (`single-node` + `application="comfyui"`) frees 5060 Ti LLM, launches ComfyUI & verifies active Cheat Code."""
    import json

    from tanukura_tui.cartridge import builtin_easel_comfyui, cartridge_from_toml, cartridge_to_toml

    from tanukura_bento.code_puppy import cartridge_runtime

    spec = builtin_easel_comfyui()
    rt = cartridge_from_toml(cartridge_to_toml(spec))
    assert rt.name == "EASEL-COMFYUI"
    assert rt.workflow == "single-node"
    assert rt.application == "comfyui"
    assert len(rt.roles) == 2

    worker = rt.role_by_name("worker")
    assert worker is not None

    # Create all models required by the active Anima Cheat Code (1991-001E) in a fake ComfyUI models tree.
    active = rt.active_cheat
    assert active is not None and active.code == "1991-001E"
    for rel in active.required_model_paths:
        p = tmp_path / "models" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"safetensors-stub")

    unloaded: list[bool] = []
    launched: list[tuple[str, str]] = []
    probes = iter([(False, {}), (True, {"devices": [{"type": "cuda"}]})])
    monkeypatch.setattr(cartridge_runtime, "_unload_all_lmstudio", lambda: unloaded.append(True) or True)
    monkeypatch.setattr(cartridge_runtime, "_probe_comfyui", lambda *_a, **_kw: next(probes))
    monkeypatch.setattr(
        cartridge_runtime,
        "_run_easel_comfyui",
        lambda cmd, role: (launched.append((cmd, role)) or True, "ok"),
    )
    monkeypatch.setattr(cartridge_runtime, "_easel_comfyui_dir", lambda: tmp_path)
    monkeypatch.setattr(cartridge_runtime, "_vault_model_roots", lambda: [])

    ok, note = cartridge_runtime.preboot_provision_role(worker, rt)
    assert ok is True
    assert unloaded == [True]
    assert launched == [("start", "worker")]
    assert "4/4 models" in note and "1991-001E" in note

    # Verify stage_active_cheat_code + live hot-swap flushes VRAM without restarting ComfyUI & writes local API/MCP contract!
    freed: list[str] = []
    manifest_file = tmp_path / "active_cheat_code.json"
    monkeypatch.setattr(cartridge_runtime, "_free_comfyui_vram", lambda ep: freed.append(ep))
    monkeypatch.setattr(cartridge_runtime, "active_cheat_manifest_path", lambda: manifest_file)

    trellis = rt.cheat_by_code("1337-6581")
    assert trellis is not None
    for rel in trellis.required_model_paths:
        p = tmp_path / "models" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"safetensors-stub")

    deck = ConsoleDeckState(CartridgeLibrary(tmp_path))
    deck.insert(rt)
    deck.set_boot_result(True, "ok", "EASEL-COMFYUI ONLINE")
    swapped_spec = rt.with_active_cheat(trellis.code)
    cartridge_runtime.hotswap_cheat_code_async(swapped_spec, trellis, deck)

    # Wait briefly for the fast local hot-swap worker thread
    import time

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and "HOT-SWAP" not in deck.status_line:
        time.sleep(0.02)

    assert freed == ["http://127.0.0.1:8189"]
    assert "HOT-SWAP" in deck.status_line and "1337-6581" in deck.status_line
    assert manifest_file.is_file()
    staged = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert staged["cheat_code"]["code"] == "1337-6581"
    assert staged["cheat_code"]["agent_interface"]["api_base"] == "http://127.0.0.1:8189"
    assert staged["cheat_code"]["agent_interface"]["mcp_command"] == "comfy mcp"
    assert staged["cheat_code"]["agent_interface"]["scope"] == "local-lan"
    assert staged["cheat_code"]["agent_interface"]["auth_mode"] == "none-local"


def test_multihost_vram_audit_warns_when_models_missing_on_sparks_or_5060ti(tmp_path) -> None:
    """Multi-host audit checks 5060 Ti, spark-a, and spark-b per placement split and emits explicit warnings."""
    from tanukura_tui.cartridge import builtin_easel_comfyui
    from tanukura_tui.rom_genie import placement_preset

    from tanukura_bento.code_puppy import cartridge_runtime

    easel = builtin_easel_comfyui()
    anima = easel.cheat_by_code("1991-001E")
    assert anima is not None

    # Put Anima in `hybrid-5060ti-sparks` (UNet + TextEnc on spark-a, VAE on 5060 Ti)
    hybrid_anima = anima.with_placement(placement_preset("hybrid-5060ti-sparks"))
    # Give 5060 Ti only `qwen_image_vae.safetensors`, give spark-a only `qwen_3_06b_base.safetensors` (missing UNet + LoRA!)
    vae_path = tmp_path / "models" / "vae" / "qwen_image_vae.safetensors"
    vae_path.parent.mkdir(parents=True, exist_ok=True)
    vae_path.write_bytes(b"vae-ok")

    audits = cartridge_runtime.audit_cheat_models_across_hosts(
        easel,
        hybrid_anima,
        comfyui_dir=tmp_path,
        vault_roots=[],
        remote_inventories={
            "spark-a": (True, frozenset({"qwen_3_06b_base.safetensors"}), "1 file"),
        },
    )
    by_host = {a.host: a for a in audits}
    assert set(by_host) == {"spark-a", "spire-gpu"}
    assert by_host["spire-gpu"].has_warning is False
    assert by_host["spire-gpu"].present == 1 and by_host["spire-gpu"].total == 1
    assert by_host["spark-a"].has_warning is True
    assert "anima-base-v1.0.safetensors" in by_host["spark-a"].missing
    assert "MISSING on spark-a" in by_host["spark-a"].summary_line()

    # Now check `sparks-tp` when spark-b is offline -> warns on spark-b unreachable AND spark-a missing!
    tp_anima = anima.with_placement(placement_preset("sparks-tp"))
    tp_audits = cartridge_runtime.audit_cheat_models_across_hosts(
        easel,
        tp_anima,
        comfyui_dir=tmp_path,
        vault_roots=[],
        remote_inventories={
            "spark-a": (True, frozenset({"anima-base-v1.0.safetensors"}), "1 file"),
            "spark-b": (False, frozenset(), "connection timed out"),
        },
    )
    tp_by_host = {a.host: a for a in tp_audits}
    assert tp_by_host["spark-a"].has_warning is True
    assert tp_by_host["spark-b"].reachable is False
    assert "unreachable" in tp_by_host["spark-b"].summary_line()


def test_tui_config_persist_callback_never_reverts_live_selection_and_alt_l_toggles_legend(
    monkeypatch, tmp_path
) -> None:
    """Regression lock: `_persist_tui_appearance` keeps live state & `config.json` in lockstep on every keypress."""
    from tanukura_tui.tui_config_view import TuiConfigPanel
    from tanukura_tui.ui import (
        get_active_background_id,
        get_rain_intensity,
        get_wave_count,
        is_tensor_legend_enabled,
        is_tensor_legend_shown,
        set_tensor_legend_enabled,
    )

    from tanukura_bento.code_puppy import bento_editor
    from tanukura_bento.code_puppy.catalog import load_config

    monkeypatch.setenv("TANUKURA_PUPPY_HOME", str(tmp_path))
    # Disable Pax theme sync side-effect during headless unit test
    monkeypatch.setattr(bento_editor, "apply_theme_to_pax", lambda *_a, **_kw: None)

    panel = TuiConfigPanel(on_change=bento_editor._persist_tui_appearance)
    panel.focused = True
    try:
        panel.reset_defaults()
        assert get_active_background_id() == "seigaiha"

        # 1. On seigaiha -> cycle wave_count on row 3 -> live AND disk BOTH update immediately (no 1-step lag!)
        panel.cursor = 3
        assert panel._fields()[3].key == "wave_count"
        before_waves = get_wave_count()
        assert panel.handle_key("right") == "edit"
        assert get_wave_count() != before_waves
        assert load_config(sync_appearance=False)["settings"]["wave_count"] == get_wave_count()

        # 2. Move to wagara background (row 2): seigaiha -> asanoha -> shippo; live bg matches status on every single press!
        panel.cursor = 2
        assert panel.handle_key("right") == "edit"
        assert get_active_background_id() == "asanoha"
        assert "Asanoha" in panel.status_message
        assert load_config(sync_appearance=False)["background_style"] == "asanoha"

        assert panel.handle_key("right") == "edit"
        assert get_active_background_id() == "shippo"
        assert "Shippō" in panel.status_message
        assert load_config(sync_appearance=False)["background_style"] == "shippo"

        # 3. On shippo -> ONLY shippō rain sub-row appears at index 3, and cycling it updates immediately!
        assert panel._fields()[3].key == "rain_intensity"
        panel.cursor = 3
        before_rain = get_rain_intensity()
        assert panel.handle_key("right") == "edit"
        assert get_rain_intensity() != before_rain
        assert load_config(sync_appearance=False)["settings"]["rain_intensity"] == get_rain_intensity()

        # 4. Reflective surface, extended edge fade, acrylic material, bento spacing persist & reload cleanly!
        by_key = {f.key: i for i, f in enumerate(panel._fields())}
        panel.cursor = by_key["reflective_surface"]
        assert panel.handle_key("right") == "edit"
        panel.cursor = by_key["extended_edge_fade"]
        assert panel.handle_key("right") == "edit"
        panel.cursor = by_key["acrylic_material"]
        assert panel.handle_key("right") == "edit"
        persisted = load_config(sync_appearance=False)["settings"]
        assert persisted["reflective_surface"] is True
        assert persisted["extended_edge_fade"] is True
        assert persisted["acrylic_material"] is True

        # 5. `alt+l` hint appears at the bottom of TENSOR tab when Legend is enabled, and toggles Legend visibility!
        frame = _frame(tmp_path)
        frame.select_panel("tensor")
        set_tensor_legend_enabled(True)
        hint_on = _ANSI.sub("", frame.drawer_hint_row(120))
        assert "alt+l show/hide legend" in hint_on
        assert is_tensor_legend_shown() is True
        assert frame.panel_key("alt-l") is True
        assert is_tensor_legend_shown() is False
        assert frame.panel_key("alt-l") is True
        assert is_tensor_legend_shown() is True

        # When Legend is disabled in TUI CONFIGURATIONS, `alt+l` hint disappears and `alt-l` is a no-op!
        set_tensor_legend_enabled(False)
        assert is_tensor_legend_enabled() is False
        hint_off = _ANSI.sub("", frame.drawer_hint_row(120))
        assert "alt+l" not in hint_off
        assert frame.panel_key("alt-l") is False
    finally:
        panel.reset_defaults()


def test_audit_matches_anima_revision_variants_nested_dirs_and_extra_model_paths(tmp_path) -> None:
    """Audit scans nested ComfyUI model folders + extra_model_paths.yaml and recognizes compatible weight revisions."""
    from tanukura_tui.cartridge import builtin_easel_comfyui

    from tanukura_bento.code_puppy.cartridge_runtime import (
        audit_cheat_models_across_hosts,
        verify_cheat_code_models,
    )

    comfy_dir = tmp_path / "ComfyUI"
    nested_diff = comfy_dir / "models" / "diffusion_models" / "anima"
    nested_diff.mkdir(parents=True)
    # Compatible Anima base revision (`anima-preview3-base.safetensors`) nested inside subfolder
    (nested_diff / "anima-preview3-base.safetensors").write_bytes(b"weights")

    # Text encoder stored in a separate path referenced by `extra_model_paths.yaml`
    ext_root = tmp_path / "ExtraModels"
    (ext_root / "text_encoders").mkdir(parents=True)
    (ext_root / "text_encoders" / "qwen_3_06b_base.safetensors").write_bytes(b"enc")
    (comfy_dir / "extra_model_paths.yaml").write_text(
        f"custom:\n  base_path: {ext_root}\n  text_encoders: text_encoders\n",
        encoding="utf-8",
    )

    # VAE stored deeply inside a vault directory
    vault = tmp_path / "Vault"
    (vault / "shared" / "vae").mkdir(parents=True)
    (vault / "shared" / "vae" / "qwen_image_vae.safetensors").write_bytes(b"vae")

    comfy = builtin_easel_comfyui()
    anima = comfy.cheat_by_code("1991-001E")
    assert anima is not None

    audits = audit_cheat_models_across_hosts(comfy, anima, comfyui_dir=comfy_dir, vault_roots=[vault])
    assert len(audits) == 1
    audit = audits[0]
    # Base weight, text encoder, and VAE all match; optional turbo LoRA (absent) is NOT falsely matched!
    assert audit.present == 3
    assert audit.total == 4
    assert audit.missing == ("anima-turbo-lora-v0.2.safetensors",)

    present, total, missing = verify_cheat_code_models(anima, comfyui_dir=comfy_dir, vault_roots=[vault])
    assert (present, total, missing) == (3, 4, ["anima-turbo-lora-v0.2.safetensors"])


def test_rom_genie_cheat_params_route_hosts_and_persist_to_code_puppy_config_db(tmp_path) -> None:
    """ROM Genie Cheat Code params route hosts/models, write strict `config.db` settings, and backfill safely."""
    import json
    import sqlite3

    from tanukura_tui.cartridge import CartridgeLibrary, builtin_dsf_v41_gb10
    from tanukura_tui.rom_genie import placement_preset

    from tanukura_bento.code_puppy.cartridge_runtime import (
        _backfill_builtin_cheat_settings,
        _effective_role_for_cheat,
        activate_cartridge_in_code_puppy,
        cartridge_code_puppy_target,
    )

    db_path = tmp_path / "config.db"
    with sqlite3.connect(db_path) as con:
        con.execute("CREATE TABLE models (name TEXT PRIMARY KEY)")
        con.execute("CREATE TABLE model_settings (model TEXT PRIMARY KEY, settings_json TEXT NOT NULL)")
        con.commit()

    dsf = builtin_dsf_v41_gb10()
    # 1. Default `1017-F457` activates TP2 endpoint + full no-think & sampling params into `config.db`
    _, model_name = activate_cartridge_in_code_puppy(dsf, db_path=db_path)
    assert model_name == "openai-chat:DeepSeek-V4.1-Flash-1017"
    with sqlite3.connect(db_path) as con:
        row = con.execute("SELECT settings_json FROM model_settings WHERE model = ?", (model_name,)).fetchone()
    assert row is not None
    saved = json.loads(row[0])
    assert saved["base_url"] == "http://192.168.1.149:8888/v1"
    assert saved["max_tokens"] == 8192
    assert saved["temperature"] == 0.2
    assert saved["top_p"] == 0.95
    assert saved["openai_reasoning_effort"] == "none"
    assert saved["custom_params"]["chat_template_kwargs.enable_thinking"] is False
    assert saved["custom_params"]["chat_template_kwargs.thinking"] is False

    # 2. Setting params back to "auto" cleanly clears stale overrides from `config.db`
    auto_cheat = dsf.active_cheat.with_settings(
        {"enable_thinking": "true", "reasoning_effort": "auto", "temperature": "auto", "max_tokens": "auto"}
    )
    dsf_auto = dsf.with_updated_cheat(auto_cheat, activate=True)
    activate_cartridge_in_code_puppy(dsf_auto, db_path=db_path)
    with sqlite3.connect(db_path) as con:
        row2 = con.execute("SELECT settings_json FROM model_settings WHERE model = ?", (model_name,)).fetchone()
    saved2 = json.loads(row2[0])
    assert "temperature" not in saved2
    assert "max_tokens" not in saved2
    assert "openai_reasoning_effort" not in saved2
    assert "reasoning_effort" not in saved2["custom_params"]
    assert saved2["custom_params"]["chat_template_kwargs.enable_thinking"] is True

    # 3. Switching host/model in Cheat Code routes directly to local 5060 Ti (:1234) or single Spark-B (:8888)
    local_cheat = dsf.active_cheat.with_placement(placement_preset("local-5060ti")).with_settings(
        {
            "primary_model": "prism-ml/bonsai-27b",
            "primary_host": "spire-gpu",
            "context_length": "32768",
            "concurrency": "2",
            "eval_batch_size": "1024",
        }
    )
    dsf_local = dsf.with_updated_cheat(local_cheat, activate=True)
    assert cartridge_code_puppy_target(dsf_local) == ("openai-chat:prism-ml/bonsai-27b", "http://127.0.0.1:1234/v1")
    eff_role = _effective_role_for_cheat(dsf_local.roles[0], dsf_local)
    assert eff_role.model == "prism-ml/bonsai-27b"
    assert eff_role.context_length == 32768
    assert eff_role.concurrency == 2
    assert dict(eff_role.extra_params)["eval_batch_size"] == "1024"

    spark_b_cheat = dsf.active_cheat.with_placement(placement_preset("spark-b")).with_settings(
        {"primary_model": "qwen3.5-9b", "primary_host": "spark-b"}
    )
    dsf_sb = dsf.with_updated_cheat(spark_b_cheat, activate=True)
    assert cartridge_code_puppy_target(dsf_sb) == ("openai-chat:qwen3.5-9b", "http://192.168.1.119:8888/v1")

    # 4. Backfill fills missing default settings on an older saved cart WITHOUT overwriting user edits!
    lib = CartridgeLibrary(tmp_path / "carts")
    older_cheat = dsf.cheat_by_code("1017-F457")
    assert older_cheat is not None
    trimmed = older_cheat.with_settings(
        {
            "primary_model": None,
            "primary_host": None,
            "eval_batch_size": None,
            "max_tokens": None,
            "temperature": "0.7",  # user custom edit must be preserved!
        }
    )
    lib.save(dsf.with_updated_cheat(trimmed, activate=True))
    _backfill_builtin_cheat_settings(lib, builtin_dsf_v41_gb10())
    after = lib.get(dsf.cart_id)
    assert after is not None
    repaired = after.cheat_by_code("1017-F457")
    assert repaired is not None
    assert repaired.setting("primary_model") == "DeepSeek-V4.1-Flash-1017"
    assert repaired.setting("eval_batch_size") == "2048"
    assert repaired.setting("temperature") == "0.7"  # user edit preserved!


def test_comfyui_template_thumbnail_discovery_from_media_packages(tmp_path) -> None:
    """`find_template_thumbnail` locates `<template_id>-1.webp` inside ComfyUI's `comfyui_workflow_templates_media_*`."""
    from tanukura_tui.cartridge import builtin_easel_comfyui

    from tanukura_bento.code_puppy.template_preview import (
        discover_comfyui_template_media_roots,
        find_template_thumbnail,
    )

    comfy_dir = tmp_path / "ComfyUI"
    media_dir = comfy_dir / "venv" / "Lib" / "site-packages" / "comfyui_workflow_templates_media_image" / "templates"
    media_dir.mkdir(parents=True)
    thumb = media_dir / "image_anima_base_v1-1.webp"
    thumb.write_bytes(b"RIFFdemo")

    roots = discover_comfyui_template_media_roots(comfyui_dir=comfy_dir)
    assert roots == (media_dir,)

    comfy = builtin_easel_comfyui()
    anima = comfy.cheat_by_code("1991-001E")
    assert anima is not None
    found = find_template_thumbnail(anima, comfyui_dir=comfy_dir)
    assert found == thumb
