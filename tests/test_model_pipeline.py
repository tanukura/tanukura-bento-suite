"""End-to-end tests for ROM Genie -> model-mapper -> Disk Space Bento -> cipher-crest SHA-256 pipeline."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from tanukura_tui.cartridge import builtin_easel_comfyui
from tanukura_tui.rom_genie import CheatCode, CheatModelDep

from tanukura_bento.code_puppy.model_pipeline import (
    MODEL_PIPELINE_CONTRACT,
    download_verify_and_link_models,
    get_pipeline_workflow_contract,
    parse_hf_file_url,
    probe_system_storage,
    resolve_and_link_cheat_models,
    verify_file_with_cipher_crest,
)


def _sample_cheat(dep: CheatModelDep) -> CheatCode:
    return CheatCode(
        code="C0DE-BEEF",
        name="Pipeline Test Workflow",
        group="Image",
        models=(dep,),
    )


def test_pipeline_contract_and_hf_url_parser() -> None:
    contract = get_pipeline_workflow_contract()
    assert contract["schema"] == MODEL_PIPELINE_CONTRACT["schema"]
    assert len(contract["steps"]) == 5
    parsed = parse_hf_file_url(
        "https://huggingface.co/Comfy-Org/z_image_turbo/resolve/main/split_files/diffusion_models/z_image_turbo.safetensors?download=true"
    )
    assert parsed == (
        "Comfy-Org/z_image_turbo",
        "main",
        "split_files/diffusion_models/z_image_turbo.safetensors",
    )
    assert parse_hf_file_url("https://example.com/not-hf.bin") is None


def test_probe_system_storage_reports_vault_volume(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    vols, ram_used, ram_total = probe_system_storage(vault_root=vault, use_cache=False)
    assert vols
    vault_vol = next((v for v in vols if v.model_vault), None)
    assert vault_vol is not None
    assert vault_vol.total_gb > 0.0
    assert vault_vol.free_gb >= 0.0
    assert ram_total >= 0.0 and ram_used >= 0.0


def test_stage1_vault_hit_auto_hardlinks_into_reinstalled_comfyui(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    comfy = tmp_path / "ComfyUI_NewInstall"
    (vault / "diffusion_models").mkdir(parents=True)
    (comfy / "models").mkdir(parents=True)
    receipt = tmp_path / "state" / "pipeline.json"

    vault_file = vault / "diffusion_models" / "flux_dev.safetensors"
    vault_file.write_bytes(b"SAFETENSORS_MASTER_WEIGHTS_BYTES" * 128)

    dep = CheatModelDep("flux_dev.safetensors", "diffusion_models", size_gb=0.01)
    cart = builtin_easel_comfyui()
    cheat = _sample_cheat(dep)

    plan = resolve_and_link_cheat_models(
        cart,
        cheat,
        comfyui_dir=comfy,
        vault_root=vault,
        headroom_gb=0.0,
        state_path=receipt,
    )
    assert plan.newly_linked_count == 1
    assert plan.missing_items == ()
    assert not plan.needs_user_download_confirm

    linked_target = comfy / "models" / "diffusion_models" / "flux_dev.safetensors"
    assert linked_target.is_file()
    assert os.path.samefile(vault_file, linked_target)
    saved = json.loads(receipt.read_text(encoding="utf-8"))
    assert saved["stage"] == "resolved"
    assert saved["items"][0]["status"] == "newly_linked"


def test_stage2_download_cipher_crest_verify_and_hardlink(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    comfy = tmp_path / "ComfyUI_NewInstall"
    vault.mkdir()
    (comfy / "models").mkdir(parents=True)
    receipt = tmp_path / "state" / "pipeline.json"

    payload_bytes = b"VALID_HF_MODEL_WEIGHTS_PAYLOAD" * 512
    expected_sha = hashlib.sha256(payload_bytes).hexdigest()

    dep = CheatModelDep(
        "wan_test.safetensors",
        "diffusion_models",
        url="https://huggingface.co/Comfy-Org/wan/resolve/main/wan_test.safetensors",
        size_gb=0.001,
    )
    cart = builtin_easel_comfyui()
    cheat = _sample_cheat(dep)

    plan = resolve_and_link_cheat_models(
        cart,
        cheat,
        comfyui_dir=comfy,
        vault_root=vault,
        headroom_gb=0.0,
        state_path=receipt,
    )
    assert len(plan.missing_items) == 1
    assert plan.needs_user_download_confirm

    def _fake_download(_url: str, part_path: Path) -> int:
        part_path.parent.mkdir(parents=True, exist_ok=True)
        part_path.write_bytes(payload_bytes)
        return len(payload_bytes)

    result = download_verify_and_link_models(
        cart,
        cheat,
        plan,
        comfyui_dir=comfy,
        vault_root=vault,
        headroom_gb=0.0,
        downloader=_fake_download,
        hf_sha_lookup=lambda _u, _fn: (expected_sha, len(payload_bytes)),
        verifier=verify_file_with_cipher_crest,
        state_path=receipt,
    )

    assert result.items[0].status == "downloaded_verified"
    assert result.items[0].actual_sha256 == expected_sha
    assert "verified" in result.items[0].message.lower()

    vault_master = vault / "diffusion_models" / "wan_test.safetensors"
    comfy_link = comfy / "models" / "diffusion_models" / "wan_test.safetensors"
    assert vault_master.is_file()
    assert comfy_link.is_file()
    assert os.path.samefile(vault_master, comfy_link)
    # Staging .part file must be gone
    assert not (vault / "diffusion_models" / ".wan_test.safetensors.part").exists()


def test_stage2_rejects_and_deletes_on_cipher_crest_sha256_mismatch(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    comfy = tmp_path / "ComfyUI_NewInstall"
    vault.mkdir()
    (comfy / "models").mkdir(parents=True)
    receipt = tmp_path / "state" / "pipeline.json"

    corrupted_bytes = b"CORRUPTED_OR_TAMPERED_WEIGHTS" * 64
    wrong_expected_sha = "0" * 64

    dep = CheatModelDep(
        "corrupt.safetensors",
        "diffusion_models",
        url="https://huggingface.co/Comfy-Org/bad/resolve/main/corrupt.safetensors",
        size_gb=0.001,
    )
    cart = builtin_easel_comfyui()
    cheat = _sample_cheat(dep)
    plan = resolve_and_link_cheat_models(
        cart,
        cheat,
        comfyui_dir=comfy,
        vault_root=vault,
        headroom_gb=0.0,
        state_path=receipt,
    )

    def _fake_download(_url: str, part_path: Path) -> int:
        part_path.parent.mkdir(parents=True, exist_ok=True)
        part_path.write_bytes(corrupted_bytes)
        return len(corrupted_bytes)

    result = download_verify_and_link_models(
        cart,
        cheat,
        plan,
        comfyui_dir=comfy,
        vault_root=vault,
        headroom_gb=0.0,
        downloader=_fake_download,
        hf_sha_lookup=lambda _u, _fn: (wrong_expected_sha, len(corrupted_bytes)),
        verifier=verify_file_with_cipher_crest,
        state_path=receipt,
    )

    assert result.items[0].status == "hash_mismatch"
    assert not (vault / "diffusion_models" / "corrupt.safetensors").exists()
    assert not (vault / "diffusion_models" / ".corrupt.safetensors.part").exists()
    assert not (comfy / "models" / "diffusion_models" / "corrupt.safetensors").exists()


def test_stage2_blocks_download_when_disk_space_is_insufficient(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    comfy = tmp_path / "ComfyUI_NewInstall"
    vault.mkdir()
    (comfy / "models").mkdir(parents=True)
    receipt = tmp_path / "state" / "pipeline.json"

    dep = CheatModelDep(
        "giant.safetensors",
        "diffusion_models",
        url="https://huggingface.co/Comfy-Org/big/resolve/main/giant.safetensors",
        size_gb=999_999.0,
    )
    cart = builtin_easel_comfyui()
    cheat = _sample_cheat(dep)

    plan = resolve_and_link_cheat_models(
        cart,
        cheat,
        comfyui_dir=comfy,
        vault_root=vault,
        state_path=receipt,
    )
    assert not plan.has_disk_space
    assert not plan.needs_user_download_confirm

    dl_called = False

    def _should_not_run(_url: str, _part: Path) -> int:
        nonlocal dl_called
        dl_called = True
        return 0

    blocked = download_verify_and_link_models(
        cart,
        cheat,
        plan,
        comfyui_dir=comfy,
        vault_root=vault,
        downloader=_should_not_run,
        state_path=receipt,
    )
    assert not dl_called
    assert blocked.items[0].status == "insufficient_space"


def test_stage1_expands_local_template_subgraphs_and_links_compatible_revisions(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    comfy = tmp_path / "ComfyUI"
    (comfy / "models").mkdir(parents=True)
    receipt = tmp_path / "state" / "pipeline.json"

    # Vault holds preview3 revision + text encoder + VAE (no exact v1.0 filename)
    vault_diff = vault / "diffusion" / "models" / "anima-preview3-base.safetensors"
    vault_enc = vault / "encoders" / "qwen_3_06b_base.safetensors"
    vault_vae = vault / "vae" / "qwen_image_vae.safetensors"
    for f in (vault_diff, vault_enc, vault_vae):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"SAFETENSORS_WEIGHTS" * 64)

    # Local ComfyUI workflow template JSON with subgraph properties.models
    tdir = comfy / "venv" / "Lib" / "site-packages" / "comfyui_workflow_templates_core" / "templates"
    tdir.mkdir(parents=True)
    (tdir / "image_anima_preview.json").write_text(
        json.dumps(
            {
                "definitions": {
                    "subgraphs": [
                        {
                            "nodes": [
                                {
                                    "properties": {
                                        "models": [
                                            {"name": "anima-base-v1.0.safetensors", "directory": "diffusion_models"},
                                            {"name": "qwen_3_06b_base.safetensors", "directory": "text_encoders"},
                                            {"name": "qwen_image_vae.safetensors", "directory": "vae"},
                                        ]
                                    }
                                }
                            ]
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    cart = builtin_easel_comfyui()
    stub_cheat = CheatCode(
        code="5A5A-CA75",
        name="Anima Preview",
        group="Image",
        template_id="image_anima_preview",
        models=(CheatModelDep("Anima", "diffusion_models", size_gb=5.2),),
    )

    plan = resolve_and_link_cheat_models(
        cart,
        stub_cheat,
        comfyui_dir=comfy,
        vault_root=vault,
        state_path=receipt,
    )
    assert len(plan.items) == 3
    assert all(i.status == "newly_linked" for i in plan.items)
    assert (comfy / "models" / "diffusion_models" / "anima-preview3-base.safetensors").is_file()
    assert os.path.samefile(vault_diff, comfy / "models" / "diffusion_models" / "anima-preview3-base.safetensors")
    assert "compatible" in plan.items[0].message


def test_stage2_streaming_download_supports_pause_http_range_resume_and_cancel(tmp_path: Path) -> None:
    """Real loopback HTTP Range server verifies live %, Pause/Resume via 206 Partial Content, and instant Cancel."""
    import http.server
    import threading
    import time

    from tanukura_tui.rom_genie import ModelDownloadJob

    payload = bytes(i % 251 for i in range(1024)) * 1024  # 1 MiB deterministic payload (4 x 256 KiB chunks)
    expected_sha = hashlib.sha256(payload).hexdigest()
    range_headers_seen: list[str] = []
    pause_gate = threading.Event()
    second_gate = threading.Event()
    first_chunk_sent = threading.Event()

    class _RangeHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            rng = self.headers.get("Range")
            start = 0
            if rng and rng.startswith("bytes="):
                range_headers_seen.append(rng)
                start = int(rng.split("=", 1)[1].split("-", 1)[0] or 0)
                body = payload[start:]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{len(payload) - 1}/{len(payload)}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
            else:
                body = payload
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()

            # Stream in 256 KiB slices with gated pauses so pause/cancel triggers deterministically mid-flight
            pos = 0
            while pos < len(body):
                piece = body[pos : pos + 256 * 1024]
                try:
                    self.wfile.write(piece)
                    self.wfile.flush()
                except OSError:
                    return
                pos += len(piece)
                if start == 0 and pos == 256 * 1024:
                    first_chunk_sent.set()
                    pause_gate.wait(timeout=3.0)
                elif start == 0 and pos == 512 * 1024:
                    second_gate.wait(timeout=3.0)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
    port = srv.server_address[1]
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()

    try:
        # -- Case 1: Pause mid-stream -> HTTP Range resume -> verified & hard-linked --
        vault = tmp_path / "vault_resume"
        comfy = tmp_path / "comfy_resume"
        vault.mkdir()
        (comfy / "models").mkdir(parents=True)
        receipt = tmp_path / "state" / "resume.json"

        dep = CheatModelDep(
            "anima_lora.safetensors",
            "loras",
            url=f"http://127.0.0.1:{port}/anima_lora.safetensors",
            size_gb=0.001,
        )
        cart = builtin_easel_comfyui()
        cheat = _sample_cheat(dep)
        plan = resolve_and_link_cheat_models(cart, cheat, comfyui_dir=comfy, vault_root=vault, headroom_gb=0.0, state_path=receipt)
        job = ModelDownloadJob.from_plan(cart.cart_id, cart.name, cheat.code, cheat.name, plan)
        job.begin_download()

        out_box: list[object] = []

        def _run_resume():
            res = download_verify_and_link_models(
                cart,
                cheat,
                plan,
                comfyui_dir=comfy,
                vault_root=vault,
                headroom_gb=0.0,
                hf_sha_lookup=lambda _u, _fn: (expected_sha, len(payload)),
                verifier=verify_file_with_cipher_crest,
                job=job,
                state_path=receipt,
            )
            out_box.append(res)

        t = threading.Thread(target=_run_resume, daemon=True)
        t.start()
        assert first_chunk_sent.wait(timeout=3.0)
        # Wait until client actually wrote chunk 1 to .part so pause occurs mid-stream (written > 0)
        part_resume = vault / "loras" / ".anima_lora.safetensors.part"
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if part_resume.is_file() and part_resume.stat().st_size >= 256 * 1024:
                break
            time.sleep(0.01)
        assert part_resume.is_file() and part_resume.stat().st_size >= 256 * 1024
        assert job.pause()
        pause_gate.set()
        # Wait until _stream_download_url observes pause, flushes .part, and breaks out to wait_if_paused
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            snap = job.snapshot()
            files_snap = snap.get("files") or ()
            if files_snap and "HTTP Range" in files_snap[0].message:
                break
            time.sleep(0.01)
        assert job.is_paused
        assert job.resume()
        second_gate.set()
        t.join(timeout=10.0)
        assert len(out_box) == 1
        res = out_box[0]
        assert res.items[0].status == "downloaded_verified"
        assert res.items[0].actual_sha256 == expected_sha
        assert job.stage == "completed"
        assert range_headers_seen, "Resuming after pause should issue an HTTP Range request"
        assert (vault / "loras" / "anima_lora.safetensors").read_bytes() == payload
        assert os.path.samefile(vault / "loras" / "anima_lora.safetensors", comfy / "models" / "loras" / "anima_lora.safetensors")

        # -- Case 2: Cancel mid-stream -> cleans up .part cleanly --
        first_chunk_sent.clear()
        pause_gate.clear()
        second_gate.set()
        vault2 = tmp_path / "vault_cancel"
        comfy2 = tmp_path / "comfy_cancel"
        vault2.mkdir()
        (comfy2 / "models").mkdir(parents=True)
        receipt2 = tmp_path / "state" / "cancel.json"

        plan2 = resolve_and_link_cheat_models(cart, cheat, comfyui_dir=comfy2, vault_root=vault2, headroom_gb=0.0, state_path=receipt2)
        job2 = ModelDownloadJob.from_plan(cart.cart_id, cart.name, cheat.code, cheat.name, plan2)
        job2.begin_download()
        out_box2: list[object] = []

        def _run_cancel():
            res2 = download_verify_and_link_models(
                cart,
                cheat,
                plan2,
                comfyui_dir=comfy2,
                vault_root=vault2,
                headroom_gb=0.0,
                hf_sha_lookup=lambda _u, _fn: (expected_sha, len(payload)),
                verifier=verify_file_with_cipher_crest,
                job=job2,
                state_path=receipt2,
            )
            out_box2.append(res2)

        t2 = threading.Thread(target=_run_cancel, daemon=True)
        t2.start()
        assert first_chunk_sent.wait(timeout=3.0)
        assert job2.cancel()
        pause_gate.set()
        t2.join(timeout=10.0)
        assert len(out_box2) == 1
        assert out_box2[0].items[0].status == "cancelled"
        assert job2.stage == "cancelled"
        assert not (vault2 / "loras" / ".anima_lora.safetensors.part").exists()
        assert not (vault2 / "loras" / "anima_lora.safetensors").exists()
    finally:
        srv.shutdown()
        srv.server_close()


