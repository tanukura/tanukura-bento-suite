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

