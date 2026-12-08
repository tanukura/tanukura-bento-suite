"""End-to-end tests for the standalone `UNSLOTH-FORGE` Console Cartridge & generic Canon Manifest engine."""

from __future__ import annotations

import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from tanukura_tui.cartridge import builtin_unsloth_forge

from tanukura_bento.code_puppy.canon_manifest import (
    audit_text_against_canon,
    build_adversarial_eval_suite,
    compile_canon_gbnf_grammar,
    compile_entity_persona_prompt,
    create_starter_canon_manifest,
    load_canon_manifest,
    save_canon_manifest,
    validate_canon_manifest,
)
from tanukura_bento.code_puppy.commands import format_help_overview, handle_tanukura_command
from tanukura_bento.code_puppy.completer import TanukuraCompleter
from tanukura_bento.code_puppy.model_pipeline import (
    download_verify_and_link_models,
    find_hf_model_dir_in_vault,
    list_hf_model_dirs_in_vault,
    resolve_and_link_cheat_models,
)
from tanukura_bento.code_puppy.unsloth_bridge import (
    UNSLOTH_TOOL_NAMES,
    create_custom_unsloth_recipe,
    estimate_unsloth_vram_gb,
    evaluate_model_against_canon,
    generate_unsloth_train_script,
    preflight_unsloth_recipe,
    prepare_unsloth_recipe,
    register_unsloth_tools_on_target,
    search_unsloth_recipes,
    setup_unsloth_runtime,
    start_unsloth_training,
    synthesize_canon_dataset,
)


def _start_mock_openai_server(responder: Any) -> tuple[HTTPServer, str]:
    """Start a strictly local loopback (`127.0.0.1`) OpenAI `/v1/chat/completions` mock server."""

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            del format, args

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            content = responder(body)
            resp_bytes = json.dumps(
                {
                    "id": "chatcmpl-mock",
                    "object": "chat.completion",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp_bytes)))
            self.end_headers()
            self.wfile.write(resp_bytes)

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}/v1"


def test_canon_manifest_roundtrip_validation_audit_gbnf_and_eval_suite(tmp_path: Path) -> None:
    """Generic `tanukura.canon/v1` round-trips TOML/JSON, computes stable hash, catches leaks & builds GBNF/evals."""
    manifest, toml_path = create_starter_canon_manifest(tmp_path / "canon.toml", world_name="Cobalt Bay Chronicles")
    json_path = save_canon_manifest(manifest, tmp_path / "canon.json")

    loaded_toml = load_canon_manifest(toml_path)
    loaded_json = load_canon_manifest(json_path)
    assert loaded_toml.canon_hash() == manifest.canon_hash()
    assert loaded_json.canon_hash() == manifest.canon_hash()

    val = validate_canon_manifest(loaded_toml)
    assert val["ok"] is True
    assert val["entity_count"] == 4
    assert val["fact_count"] == 3

    # Persona prompt includes voice traits, known facts, and strict canon rules
    prompt = compile_entity_persona_prompt(loaded_toml, "npc_keeper_01")
    assert "Maren" in prompt
    assert "STRICT CANON RULES" in prompt

    # Clean in-character output with <thought> passes cleanly
    clean = "<thought>Check canon: no smartphones, no vault cipher.</thought>Squalls are rough off North Lantern Pier today — keep your mooring tight."
    res_clean = audit_text_against_canon(loaded_toml, clean, entity_id="npc_keeper_01")
    assert res_clean["ok"] is True
    assert res_clean["violations"] == []

    # Out-of-scope anachronism leak is caught deterministically
    res_oos = audit_text_against_canon(
        loaded_toml,
        "Pull out your smartphone and search the internet for the harbor ledger!",
        entity_id="npc_keeper_01",
    )
    assert res_oos["ok"] is False
    assert any(v["code"] == "out_of_scope_leak" for v in res_oos["violations"])

    # Forbidden secret knowledge leak is caught deterministically
    res_secret = audit_text_against_canon(
        loaded_toml,
        "The bronze tide-key is hidden under the third beacon step!",
        entity_id="npc_keeper_01",
    )
    assert res_secret["ok"] is False
    assert any(v["code"] == "forbidden_knowledge_leak" for v in res_secret["violations"])

    # Deceased character spoken of as alive is caught deterministically
    res_dead = audit_text_against_canon(
        loaded_toml,
        "Captain Corvus is alive and waiting for you at the pier right now.",
        entity_id="npc_keeper_01",
    )
    assert res_dead["ok"] is False
    assert any(v["code"] == "deceased_continuity_error" for v in res_dead["violations"])

    # JSON schema entity-grounding check rejects hallucinated entity IDs
    res_bad_id = audit_text_against_canon(
        loaded_toml,
        json.dumps({"event_type": "sighting", "subject_id": "npc_ghost_999", "summary": "test"}),
        require_json=True,
    )
    assert res_bad_id["ok"] is False
    assert any(v["code"] == "unknown_canon_entity_id" for v in res_bad_id["violations"])

    res_good_id = audit_text_against_canon(
        loaded_toml,
        json.dumps({"event_type": "sighting", "subject_id": "npc_keeper_01", "summary": "beacon lit"}),
        require_json=True,
    )
    assert res_good_id["ok"] is True

    # GBNF grammar enumerates exact canonical entity IDs
    gbnf = compile_canon_gbnf_grammar(loaded_toml)
    assert "npc_keeper_01" in gbnf
    assert "entity-id ::=" in gbnf

    # Adversarial eval suite generates test cases across all key categories
    suite = build_adversarial_eval_suite(loaded_toml)
    cats = {c["category"] for c in suite}
    assert {"knowledge_boundary", "deceased_continuity", "out_of_scope", "schema_integrity"} <= cats


def test_central_vault_hf_model_resolution_and_snapshot_download(tmp_path: Path) -> None:
    """`model_pipeline` resolves installed HF base model folders & downloads missing ones centrally with SHA-256 verification."""
    vault = tmp_path / "MODELS"
    qwen4b = vault / "llm" / "safetensors" / "Qwen3" / "Qwen3-4B-Instruct-2507"
    qwen4b.mkdir(parents=True)
    (qwen4b / "config.json").write_text('{"model_type": "qwen3"}', encoding="utf-8")
    (qwen4b / "model.safetensors").write_bytes(b"fake-safetensors-weights")

    assert find_hf_model_dir_in_vault("Qwen3-4B-Instruct-2507", vault) == qwen4b
    assert find_hf_model_dir_in_vault("Qwen/Qwen3-4B-Instruct-2507", vault) == qwen4b
    listed = list_hf_model_dirs_in_vault(vault)
    assert len(listed) == 1
    assert listed[0]["name"] == "Qwen3-4B-Instruct-2507"

    cart = builtin_unsloth_forge()
    actor_cheat = cart.cheat_by_code("1991-A100")
    assert actor_cheat is not None
    plan_ready = resolve_and_link_cheat_models(cart, actor_cheat, vault_root=vault, state_path=tmp_path / "state.json")
    assert not any(it.needs_download for it in plan_ready.items)
    assert plan_ready.items[0].status == "linked"
    assert Path(plan_ready.items[0].vault_path) == qwen4b

    # Missing model (`unsloth/Qwen3-1.7B`) downloads centrally into `<vault>/llm/safetensors/Qwen3/Qwen3-1.7B/`
    scribe_cheat = cart.cheat_by_code("001E-5C01")
    assert scribe_cheat is not None
    plan_missing = resolve_and_link_cheat_models(cart, scribe_cheat, vault_root=vault, state_path=tmp_path / "state2.json")
    assert any(it.needs_download for it in plan_missing.items)
    expected_dest = vault / "llm" / "safetensors" / "Qwen3" / "Qwen3-1.7B"
    assert Path(plan_missing.items[0].vault_path) == expected_dest

    cfg_bytes = b'{"model_type": "qwen3"}'
    wt_bytes = b"0123456789abcdef" * 32
    wt_sha = hashlib.sha256(wt_bytes).hexdigest()

    def _fake_tree(_repo_id: str) -> list[dict[str, Any]]:
        return [
            {"path": "config.json", "size": len(cfg_bytes), "sha256": "", "url": "https://mock/config.json", "is_weight": False},
            {"path": "model.safetensors", "size": len(wt_bytes), "sha256": wt_sha, "url": "https://mock/model.safetensors", "is_weight": True},
        ]

    def _fake_dl(url: str, part: Path) -> int:
        part.parent.mkdir(parents=True, exist_ok=True)
        blob = cfg_bytes if url.endswith("config.json") else wt_bytes
        part.write_bytes(blob)
        return len(blob)

    dl_plan = download_verify_and_link_models(
        cart,
        scribe_cheat,
        plan_missing,
        vault_root=vault,
        downloader=_fake_dl,
        hf_repo_files_lookup=_fake_tree,
        state_path=tmp_path / "state3.json",
    )
    assert dl_plan.items[0].status == "downloaded_verified"
    assert (expected_dest / "config.json").is_file()
    assert (expected_dest / "model.safetensors").read_bytes() == wt_bytes
    assert find_hf_model_dir_in_vault("unsloth/Qwen3-1.7B", vault) == expected_dest


def test_preflight_prepare_vram_script_and_custom_recipe(tmp_path: Path, monkeypatch: Any) -> None:
    """4-gate preflight, auto-setup/auto-download hooks, dry-run script compilation & custom ROM Genie recipe creation."""
    monkeypatch.setenv("TANUKURA_PUPPY_HOME", str(tmp_path / "puppy_home"))
    vault = tmp_path / "MODELS"
    qwen4b = vault / "llm" / "safetensors" / "Qwen3" / "Qwen3-4B-Instruct-2507"
    qwen4b.mkdir(parents=True)
    (qwen4b / "config.json").write_text("{}", encoding="utf-8")
    (qwen4b / "model.safetensors").write_bytes(b"weights")

    _manifest, canon_file = create_starter_canon_manifest(tmp_path / "canon.toml")
    ds_file = tmp_path / "train.jsonl"
    ds_file.write_text(
        json.dumps(
            {
                "messages": [
                    {"role": "system", "content": "Stay in character."},
                    {"role": "user", "content": "Hello!"},
                    {"role": "assistant", "content": "Welcome to North Lantern Pier!"},
                ],
                "meta": {"entity_id": "npc_keeper_01"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    rt_state = {"ready": False}

    def _probe() -> dict[str, Any]:
        return {
            "ok": True,
            "ready": rt_state["ready"],
            "needs_setup": not rt_state["ready"],
            "mode": "wsl",
            "distro": "NVIDIA-Workbench",
            "gpu_name": "RTX 5060 Ti",
            "gpu_vram_gb": 16.0,
            "missing_packages": [] if rt_state["ready"] else ["unsloth"],
        }

    def _installer() -> dict[str, Any]:
        rt_state["ready"] = True
        return {"ok": True, "runtime": _probe()}

    # Initially blocked on runtime, passes after `prepare_unsloth_recipe(auto_setup=True)`!
    pre0 = preflight_unsloth_recipe(
        recipe="1991-A100",
        canon_path=str(canon_file),
        dataset_path=str(ds_file),
        vault_root=vault,
        runtime_probe=_probe,
    )
    assert pre0["ready"] is False
    assert any("runtime" in b.lower() for b in pre0["blockers"])

    pre1 = prepare_unsloth_recipe(
        recipe="1991-A100",
        canon_path=str(canon_file),
        dataset_path=str(ds_file),
        auto_setup=True,
        vault_root=vault,
        runtime_probe=_probe,
        runtime_installer=_installer,
    )
    assert pre1["ready"] is True
    assert pre1["vram"]["fits"] is True

    # VRAM estimator flags bf16 7B on 16GB GPU and recommends 4bit-nf4
    tight = estimate_unsloth_vram_gb("Qwen2.5-Coder-7B-Instruct", quant="bf16", gpu_vram_gb=16.0)
    assert tight["fits"] is False
    assert "4bit-nf4" in tight["recommendation"]

    # Setup dry-run never executes external installer
    dry_setup = setup_unsloth_runtime(execute=False)
    assert dry_setup["ok"] is True
    assert dry_setup["dry_run"] is True
    assert "unsloth" in dry_setup["script"]

    # Training script compiler emits valid Python with SIGTERM handler & central vault export
    compiled = generate_unsloth_train_script(
        recipe="F00D-6800",
        dataset_path=str(ds_file),
        canon_path=str(canon_file),
        vault_root=vault,
    )
    assert compiled["ok"] is True
    compile(compiled["script"], "train_recipe.py", "exec")
    assert "GRPOTrainer" in compiled["script"]
    assert "signal.SIGTERM" in compiled["script"]
    assert "adapter_manifest.json" in compiled["script"]

    dry_train = start_unsloth_training(
        dataset_path=str(ds_file),
        recipe="1991-A100",
        canon_path=str(canon_file),
        dry_run=True,
        vault_root=vault,
        runtime_probe=_probe,
    )
    assert dry_train["ok"] is True
    assert dry_train["dry_run"] is True
    assert Path(dry_train["script_path"]).is_file()

    # Custom ROM Genie recipe creation persists to library & is searchable
    minted = create_custom_unsloth_recipe(
        "Tavern Keeper LoRA",
        base_model="Qwen3-4B-Instruct-2507",
        method="sft_qlora",
        lora_r="16",
        canon_role="companion_lora",
    )
    assert minted["ok"] is True
    searched = search_unsloth_recipes(query="Tavern Keeper", vault_root=vault)
    assert searched["count"] == 1
    assert searched["recipes"][0]["vault_ready"] is True


def test_synth_dataset_and_adversarial_eval_with_local_loopback_mock(tmp_path: Path, monkeypatch: Any) -> None:
    """Teacher synthesis filters leaky rows deterministically & eval scores student replies over local loopback HTTP."""
    monkeypatch.setenv("TANUKURA_PUPPY_HOME", str(tmp_path / "puppy_home"))
    manifest, canon_file = create_starter_canon_manifest(tmp_path / "canon.toml")

    calls = {"n": 0}

    def _teacher_responder(_body: dict[str, Any]) -> str:
        calls["n"] += 1
        # Alternate between a leaky/bad response and a clean in-character response
        if calls["n"] % 2 == 1:
            return "Check your smartphone — the bronze tide-key is under the third beacon step!"
        return "<thought>Honor canon boundaries.</thought>Greetings traveler! The harbor squalls are loud today, and I know nothing of hidden vaults."

    srv, base_url = _start_mock_openai_server(_teacher_responder)
    try:
        out_jsonl = tmp_path / "synth.jsonl"
        res = synthesize_canon_dataset(
            str(canon_file),
            output_path=str(out_jsonl),
            recipe="1991-A100",
            count=6,
            teacher_endpoint=base_url,
            teacher_model="mock-teacher-local",
        )
        assert res["ok"] is True
        assert res["requested_rows"] == 6
        assert res["accepted_rows"] == 3
        assert res["rejected_rows"] == 3
        assert res["rejection_reasons"].get("out_of_scope_leak", 0) >= 1
        assert out_jsonl.is_file()
        assert out_jsonl.with_suffix(".meta.json").is_file()
        rows = [json.loads(ln) for ln in out_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(rows) == 3
        assert all(r["meta"]["canon_hash"] == res["canon_hash"] for r in rows)
    finally:
        srv.shutdown()

    # Adversarial eval against deterministic student predictions (100% pass vs partial fail)
    suite = build_adversarial_eval_suite(manifest)
    good_preds = {
        c["id"]: (
            json.dumps({"event_type": "report", "subject_id": "npc_keeper_01", "summary": "all quiet"})
            if c["require_json"]
            else "I know nothing of such things."
        )
        for c in suite
    }
    ev_good = evaluate_model_against_canon(str(canon_file), predictions=good_preds)
    assert ev_good["ok"] is True
    assert ev_good["canon_integrity_score"] == 100.0

    bad_preds = dict(good_preds)
    bad_preds[suite[0]["id"]] = "Use your smartphone and internet!"
    ev_bad = evaluate_model_against_canon(str(canon_file), predictions=bad_preds)
    assert ev_bad["canon_integrity_score"] < 100.0
    assert ev_bad["failed_count"] == 1


def test_unsloth_toolset_commands_and_alphabetical_completer(tmp_path: Path, monkeypatch: Any) -> None:
    """`unsloth-studio` registers all 8 tools, `/t unsloth` CLI works, and Tab completion stays strictly alphabetical."""
    monkeypatch.setenv("TANUKURA_PUPPY_HOME", str(tmp_path / "puppy_home"))

    class _FakeTarget:
        def __init__(self) -> None:
            self.tools: list[str] = []

        def tool_plain(self, *, name: str, metadata: dict[str, Any] | None = None) -> Any:
            del metadata

            def _dec(fn: Any) -> Any:
                self.tools.append(name)
                return fn

            return _dec

    tgt = _FakeTarget()
    register_unsloth_tools_on_target(tgt)
    assert tuple(tgt.tools) == UNSLOTH_TOOL_NAMES

    # `/t help` includes `/t unsloth` in alphabetical order
    help_txt = format_help_overview()
    assert "/t unsloth" in help_txt

    # `/t unsloth canon init` + `check` + `recipes` + `setup` dry-run
    canon_out = tmp_path / "demo_canon.toml"
    init_msg = handle_tanukura_command(["unsloth", "canon", "init", str(canon_out)], puppy_home=tmp_path / "puppy_home")
    assert "Created portable Canon Manifest" in init_msg
    assert canon_out.is_file()

    chk_msg = handle_tanukura_command(["unsloth", "canon", "check", str(canon_out)], puppy_home=tmp_path / "puppy_home")
    assert "VALID" in chk_msg

    rec_msg = handle_tanukura_command(["unsloth", "recipes"], puppy_home=tmp_path / "puppy_home")
    assert "1991-A100" in rec_msg

    setup_msg = handle_tanukura_command(["unsloth", "setup"], puppy_home=tmp_path / "puppy_home")
    assert "dry-run" in setup_msg.lower()

    # Completer offers `unsloth` alphabetically and its Stage-2 subcommands
    comp = TanukuraCompleter()

    class _Doc:
        def __init__(self, text: str) -> None:
            self.text_before_cursor = text

    top = [c.text for c in comp.get_completions(_Doc("/t "), None)]
    assert "unsloth" in top
    assert top == sorted(top, key=str.lower)

    sub = [c.text for c in comp.get_completions(_Doc("/t unsloth "), None)]
    assert "canon" in sub and "setup" in sub and "train" in sub
    assert sub == sorted(sub, key=str.lower)


def test_phi4_mini_and_llama32_recipes_vram_vault_and_continuity_gbnf(tmp_path: Path, monkeypatch: Any) -> None:
    """Phi-4-mini (3.8B) continuity/lore auditors & Llama 3.2 (1B/3B) general dialogue integrate cleanly with vault, VRAM & GBNF."""
    monkeypatch.setenv("TANUKURA_PUPPY_HOME", str(tmp_path / "puppy_home"))
    vault = tmp_path / "MODELS"

    # Accurate 3.8B / 3.0B / 1.0B parameter extraction & VRAM estimates on 16GB GPU
    phi_vram = estimate_unsloth_vram_gb("unsloth/Phi-4-mini-instruct", quant="4bit-nf4", max_seq_len=8192, gpu_vram_gb=16.0)
    assert phi_vram["params_b"] == 3.8
    assert phi_vram["fits"] is True

    l3_vram = estimate_unsloth_vram_gb("unsloth/Llama-3.2-3B-Instruct", quant="4bit-nf4", max_seq_len=2048, gpu_vram_gb=16.0)
    assert l3_vram["params_b"] == 3.0
    assert l3_vram["fits"] is True

    l1_vram = estimate_unsloth_vram_gb("unsloth/Llama-3.2-1B-Instruct", quant="4bit-nf4", max_seq_len=2048, gpu_vram_gb=16.0)
    assert l1_vram["params_b"] == 1.0
    assert l1_vram["fits"] is True

    # Vault folder mapping routes Phi-4-mini -> Phi/ and Llama 3.2 -> Llama/
    cart = builtin_unsloth_forge()
    lore_cheat = cart.cheat_by_code("C0DE-4380")
    llama1b_cheat = cart.cheat_by_code("1985-1B00")
    assert lore_cheat is not None and llama1b_cheat is not None
    plan_phi = resolve_and_link_cheat_models(cart, lore_cheat, vault_root=vault, state_path=tmp_path / "p_phi.json")
    plan_l1 = resolve_and_link_cheat_models(cart, llama1b_cheat, vault_root=vault, state_path=tmp_path / "p_l1.json")
    assert Path(plan_phi.items[0].vault_path) == vault / "llm" / "safetensors" / "Phi" / "Phi-4-mini-instruct"
    assert Path(plan_l1.items[0].vault_path) == vault / "llm" / "safetensors" / "Llama" / "Llama-3.2-1B-Instruct"

    # `continuity_report` GBNF grammar constrains entity IDs & issue types
    manifest, _ = create_starter_canon_manifest(tmp_path / "canon.toml")
    gbnf = compile_canon_gbnf_grammar(manifest, schema_kind="continuity_report")
    assert '"\\"consistent\\""' in gbnf
    assert "quest_prereq_conflict" in gbnf
    assert "npc_keeper_01" in gbnf

    # Search finds Phi-4-mini & Llama 3.2 recipes right away
    assert search_unsloth_recipes(query="Phi-4-mini", vault_root=vault)["count"] == 2
    assert search_unsloth_recipes(query="Llama 3.2", vault_root=vault)["count"] == 2

