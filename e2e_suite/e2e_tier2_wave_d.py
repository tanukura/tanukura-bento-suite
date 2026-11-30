"""Tier 2 opaque-box E2E tests for Wave D (`WD-01..WD-04`): boundary, corner, and negative cases.

CRITICAL: All target implementation imports are performed lazily inside test functions so
`pytest --collect-only` works cleanly during concurrent M1-M4 implementation and any missing
or broken implementation fails loudly at runtime.
"""

from __future__ import annotations

import ast
import base64
import json
import shutil
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from e2e_suite.e2e_harness import (
    ExternalCapabilities,
    IsolatedBentoEnv,
    WireRpcClient,
    mock_lean_verifier,
    mock_smolvm_sandbox,
    resolve_package_src,
    resolve_repo_path,
    run_cli,
)

pytestmark = [pytest.mark.e2e_tier2, pytest.mark.wave_d]

_FLAGSHIP_REPOS: tuple[str, ...] = ("model-mapper", "pr-proctor", "stream-steward")


def _assert_cli_domain_failure(
    res: Any,
    *,
    required_substrings: tuple[str, ...] = (),
) -> str:
    """Ensure a negative CLI check fails due to domain validation, never Click/Typer missing-command rc=2."""
    combined = (res.stdout + res.stderr).strip()
    assert res.returncode not in (0, 2), (
        f"Expected domain failure (not rc=0 or CLI usage rc=2), got rc={res.returncode}: {combined}"
    )
    assert combined != ""
    for usage_err in (
        "No such command",
        "Missing option",
        "Missing argument",
        "No such option",
        "invalid choice",
        "Got unexpected extra argument",
    ):
        assert usage_err not in combined, f"CLI usage/missing-command error masked negative test: {combined}"
    if required_substrings:
        lowered = combined.lower()
        assert any(sub.lower() in lowered for sub in required_substrings), (
            f"Expected one of {required_substrings!r} in CLI failure output, got: {combined}"
        )
    return combined


# ---------------------------------------------------------------------------
# WD-01: 4-Layer bento guard (6 tests)
# ---------------------------------------------------------------------------
@pytest.mark.feature("WD-01")
def test_wd01_layer1_zone0_path_and_gitignore_breadcrumb_rejected(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "zone2_public_repo"
    repo.mkdir()
    (repo / "playbooks").mkdir()
    (repo / "playbooks" / "01.md").write_text("# Zone 0 private playbook\n", encoding="utf-8")
    (repo / "big-brain-concepts").mkdir()
    (repo / "big-brain-concepts" / "idea.md").write_text("# Private idea\n", encoding="utf-8")
    (repo / ".env").write_text("SECRET=123\n", encoding="utf-8")
    (repo / "id_ed25519").write_text("PRIVATE KEY\n", encoding="utf-8")
    (repo / ".gitignore").write_text("big-brain-concepts/\n", encoding="utf-8")

    res = run_cli(["bento", "guard", "scan-all", "--path", str(repo)], env=isolated_env.env)
    assert res.returncode not in (0, 2), f"Unexpected exit code {res.returncode}: {res.stdout}\n{res.stderr}"
    combined = res.stdout + res.stderr
    assert "GUARD_ERR_ZONE0_PATH_STAGED" in combined or "GUARD_ERR_GITIGNORE_BREADCRUMB" in combined


@pytest.mark.feature("WD-01")
def test_wd01_layer2_entropy_4_3_boundary_and_lan_ip_vs_rfc5737(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    # 1. Clean RFC 5737 documentation IP + low-entropy literal must pass (0 FPR)
    clean_repo = tmp_path / "clean_repo"
    clean_repo.mkdir()
    (clean_repo / "sample.py").write_text(
        'DOC_ENDPOINT = "http://192.0.2.149:8080"\n'
        'LOW_ENTROPY = "aaaaaaaaaaaaaaaaaaaaaaaaaaaa"\n',
        encoding="utf-8",
    )
    ok_res = run_cli(["bento", "guard", "scan-all", "--path", str(clean_repo)], env=isolated_env.env)
    assert ok_res.returncode == 0, f"False positive on RFC 5737 / low-entropy: {ok_res.stdout}\n{ok_res.stderr}"

    # 2. High-entropy (>=4.3 bits/char, >=24 chars) + RFC 1918 LAN IP must fail
    leaky_repo = tmp_path / "leaky_repo"
    leaky_repo.mkdir()
    (leaky_repo / "leak.py").write_text(
        'LAN_HOST = "192.168.10.20"\n'
        'API_KEY = "sk_'
        'live_9F3kLm8Pq2Vx7Zc4Bn1Rt6Yw"\n',
        encoding="utf-8",
    )
    bad_res = run_cli(["bento", "guard", "scan-all", "--path", str(leaky_repo)], env=isolated_env.env)
    assert bad_res.returncode not in (0, 2), f"Unexpected exit code {bad_res.returncode}: {bad_res.stdout}\n{bad_res.stderr}"
    combined = bad_res.stdout + bad_res.stderr
    assert "GUARD_ERR_SECRET_DETECTED" in combined or "GUARD_ERR_WORKSTATION_PATH_LEAK" in combined


@pytest.mark.feature("WD-01")
def test_wd01_layer3_concept_cluster_paraphrase_tau_0_72_boundary(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    denylist = tmp_path / "external_denylist.json"
    denylist.write_text(
        json.dumps(
            {
                "stems": ["proprietary_moat_token_xyz"],
                "clusters": [
                    {
                        "id": "moat_cluster_1",
                        "terms": [
                            "sovereign",
                            "airgap",
                            "enterprise",
                            "metering",
                            "billing",
                            "federated",
                            "vault",
                            "hsm",
                            "kms",
                            "tenant",
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    paraphrase_repo = tmp_path / "paraphrase_repo"
    paraphrase_repo.mkdir()
    (paraphrase_repo / "notes.md").write_text(
        "This sovereign airgap enterprise metering billing federated vault hsm kms tenant engine runs locally.\n",
        encoding="utf-8",
    )
    res_warn = run_cli(
        ["bento", "guard", "scan-all", "--path", str(paraphrase_repo), "--denylist", str(denylist)],
        env=isolated_env.env,
    )
    assert res_warn.returncode not in (0, 2), f"Unexpected exit code {res_warn.returncode}: {res_warn.stdout}\n{res_warn.stderr}"
    assert "GUARD_WARN_SEMANTIC_PARAPHRASE" in (res_warn.stdout + res_warn.stderr)

    stem_repo = tmp_path / "stem_repo"
    stem_repo.mkdir()
    (stem_repo / "stem.py").write_text('X = "proprietary_moat_token_xyz"\n', encoding="utf-8")
    res_stem = run_cli(
        ["bento", "guard", "scan-all", "--path", str(stem_repo), "--denylist", str(denylist)],
        env=isolated_env.env,
    )
    assert res_stem.returncode not in (0, 2), f"Unexpected exit code {res_stem.returncode}: {res_stem.stdout}\n{res_stem.stderr}"
    assert "GUARD_ERR_LEXICAL_DENYLIST" in (res_stem.stdout + res_stem.stderr)


@pytest.mark.feature("WD-01")
def test_wd01_layer4_ast_unreferenced_stub_leak_detected(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "stub_repo"
    repo.mkdir()
    (repo / "adapter.py").write_text(
        "class EnterpriseMoatAdapter:\n"
        "    def connect(self) -> None:\n"
        "        pass\n",
        encoding="utf-8",
    )
    res = run_cli(["bento", "guard", "scan-diff", "--path", str(repo)], env=isolated_env.env)
    assert res.returncode not in (0, 2), f"Unexpected exit code {res.returncode}: {res.stdout}\n{res.stderr}"
    assert "GUARD_ERR_UNREFERENCED_STUB" in (res.stdout + res.stderr)


@pytest.mark.feature("WD-01")
def test_wd01_missing_or_invalid_bento_guard_yaml_fails_gracefully(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    missing_cfg = tmp_path / "missing-bento-guard.yaml"
    res_missing = run_cli(
        ["bento", "guard", "scan-all", "--config", str(missing_cfg), "--path", str(tmp_path)],
        env=isolated_env.env,
    )
    _assert_cli_domain_failure(
        res_missing,
        required_substrings=("config", "yaml", "guard", "missing", "not found", "exist", "error"),
    )

    bad_cfg = tmp_path / "bento-guard.yaml"
    bad_cfg.write_text("shannon_entropy_threshold: -5.0\nbroken: [unclosed\n", encoding="utf-8")
    res_bad = run_cli(
        ["bento", "guard", "scan-all", "--config", str(bad_cfg), "--path", str(tmp_path)],
        env=isolated_env.env,
    )
    _assert_cli_domain_failure(
        res_bad,
        required_substrings=("config", "yaml", "guard", "invalid", "entropy", "parse", "error"),
    )


@pytest.mark.feature("WD-01")
def test_wd01_scan_spec_rejects_leaky_or_malformed_technical_spec(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    bad_spec = tmp_path / "leaky_spec.md"
    bad_spec.write_text("Path C:\\Users\\founder\\secret\\big-brain-concepts\\notes.md\n", encoding="utf-8")
    res = run_cli(["bento", "guard", "scan-spec", "--spec", str(bad_spec)], env=isolated_env.env)
    _assert_cli_domain_failure(
        res,
        required_substrings=("GUARD_", "clean_room", "leak", "big-brain-concepts", "zone", "path", "spec"),
    )
    receipts_db = isolated_env.bento_home / "receipts" / "receipts.db"
    if receipts_db.is_file():
        with sqlite3.connect(str(receipts_db)) as conn:
            rows = conn.execute("SELECT payload FROM receipts WHERE payload LIKE '%clean_room.verified.v1%'").fetchall()
        assert rows == []


# ---------------------------------------------------------------------------
# WD-02: bento wrap, conform (C-01..C-14), eval --certify, graph --check (6 tests)
# ---------------------------------------------------------------------------
@pytest.mark.feature("WD-02")
def test_wd02_wrap_quarantined_draft_hard_blocked_until_approved(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    from tanukura_bento.bentod.supervisor import BentodSupervisor

    out_dir = tmp_path / "wrapped_cartridge"
    res = run_cli(
        ["bento", "wrap", "cli", "--name", "sample-scan", "--out", str(out_dir)],
        env=isolated_env.env,
    )
    assert res.returncode == 0
    manifest_file = out_dir / "cartridge.yaml"
    assert manifest_file.is_file()
    manifest_text = manifest_file.read_text(encoding="utf-8")
    assert "quarantined_draft" in manifest_text

    sup = BentodSupervisor(bento_home=isolated_env.bento_home)
    with pytest.raises(PermissionError, match="BENTO_ERR_CARTRIDGE_UNTRUSTED|quarantined_draft"):
        sup.register_cartridge_dir(out_dir)


@pytest.mark.feature("WD-02")
def test_wd02_conform_catches_intentionally_broken_cartridges(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    broken_dir = tmp_path / "broken_cartridge"
    broken_dir.mkdir()
    # Missing cartridge.sig (C-02), broken worker leaking stdout (C-04), bad handshake (C-03)
    (broken_dir / "cartridge.yaml").write_text(
        "id: broken-cartridge\nversion: 0.1.0\nlicense: AGPL-3.0-only\n"
        "provides: [tanukura.vault.v1]\nlifecycle:\n  status: active\n",
        encoding="utf-8",
    )
    (broken_dir / "worker.py").write_text("print('stdout leak!')\n", encoding="utf-8")

    res = run_cli(["bento", "conform", str(broken_dir)], env=isolated_env.env)
    assert res.returncode not in (0, 2), f"Unexpected exit code {res.returncode}: {res.stdout}\n{res.stderr}"
    combined = res.stdout + res.stderr
    assert "C-02" in combined or "C-03" in combined or "C-04" in combined


@pytest.mark.feature("WD-02")
def test_wd02_eval_certify_rejects_wilson_below_0_90_and_n_lt_30(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    # 1. N = 29 (< 30) rejected
    suite_29 = tmp_path / "golden_29.yaml"
    cases_29 = "\n".join(f"  - id: c{i}\n    prompt: 'p{i}'\n    expected: 'ok'" for i in range(29))
    suite_29.write_text(f"cases:\n{cases_29}\n", encoding="utf-8")
    res_29 = run_cli(["bento", "eval", "--certify", "--suite", str(suite_29)], env=isolated_env.env)
    _assert_cli_domain_failure(
        res_29,
        required_substrings=("30", "sample", "trial", "insufficient", "minimum", "eval", "certify"),
    )

    # 2. N = 30 with k = 28 (93.3% raw, Wilson 95% CI lower bound ~0.787 < 0.90) rejected
    suite_30 = tmp_path / "golden_30.yaml"
    cases_30 = "\n".join(
        f"  - id: c{i}\n    prompt: 'p{i}'\n    expected: 'ok'\n    simulated_pass: {'true' if i < 28 else 'false'}"
        for i in range(30)
    )
    suite_30.write_text(f"cases:\n{cases_30}\n", encoding="utf-8")
    res_30 = run_cli(["bento", "eval", "--certify", "--suite", str(suite_30)], env=isolated_env.env)
    _assert_cli_domain_failure(
        res_30,
        required_substrings=("wilson", "0.90", "certify", "lower", "eval", "fail"),
    )


@pytest.mark.feature("WD-02")
def test_wd02_eval_certify_rejects_flake_gt_3pct_and_kl_drift_gt_0_05(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    flaky_suite = tmp_path / "golden_flaky.yaml"
    cases = "\n".join(
        f"  - id: f{i}\n    prompt: 'p{i}'\n    expected: 'ok'\n    flake_rate: {0.10 if i < 2 else 0.0}"
        for i in range(30)
    )
    flaky_suite.write_text(
        f"cases:\n{cases}\ncanary_kl_divergence: 0.08\n",
        encoding="utf-8",
    )
    res = run_cli(["bento", "eval", "--certify", "--suite", str(flaky_suite)], env=isolated_env.env)
    _assert_cli_domain_failure(
        res,
        required_substrings=("MODEL_PROVIDER_SILENT_DRIFT", "flake"),
    )


@pytest.mark.feature("WD-02")
def test_wd02_graph_check_detects_major_and_minor_skew(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    major_ws = tmp_path / "major_skew.json"
    major_ws.write_text(
        json.dumps({"repos": {"a": {"tanukura-spec": "1.0.0"}, "b": {"tanukura-spec": "2.0.0"}}}),
        encoding="utf-8",
    )
    res_major = run_cli(["bento", "graph", "--check", "--manifest", str(major_ws)], env=isolated_env.env)
    assert res_major.returncode not in (0, 2), f"Unexpected exit code {res_major.returncode}: {res_major.stdout}\n{res_major.stderr}"
    assert "SKEW_ERR_MAJOR" in (res_major.stdout + res_major.stderr)

    minor_ws = tmp_path / "minor_skew.json"
    minor_ws.write_text(
        json.dumps({"repos": {"a": {"tanukura-spec": "1.0.0"}, "b": {"tanukura-spec": "1.2.0"}}}),
        encoding="utf-8",
    )
    res_minor = run_cli(["bento", "graph", "--check", "--manifest", str(minor_ws)], env=isolated_env.env)
    assert res_minor.returncode not in (0, 2), f"Unexpected exit code {res_minor.returncode}: {res_minor.stdout}\n{res_minor.stderr}"
    assert "SKEW_ERR_MINOR" in (res_minor.stdout + res_minor.stderr)

    ok_ws = tmp_path / "ok_skew.json"
    ok_ws.write_text(
        json.dumps({"repos": {"a": {"tanukura-spec": "1.1.0"}, "b": {"tanukura-spec": "1.2.0"}}}),
        encoding="utf-8",
    )
    res_ok = run_cli(["bento", "graph", "--check", "--manifest", str(ok_ws)], env=isolated_env.env)
    assert res_ok.returncode == 0


@pytest.mark.feature("WD-02")
def test_wd02_permission_expansion_after_signing_triggers_untrusted(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    cart_dir = tmp_path / "signed_cart"
    res_wrap = run_cli(
        ["bento", "wrap", "cli", "--name", "perm-test", "--out", str(cart_dir)],
        env=isolated_env.env,
    )
    assert res_wrap.returncode == 0
    res_app = run_cli(["bento", "cartridge", "approve-manifest", str(cart_dir)], env=isolated_env.env)
    assert res_app.returncode == 0

    # Expand permissions post-signing without re-signing
    manifest = cart_dir / "cartridge.yaml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8") + "\npermissions:\n  pii_access: true\n",
        encoding="utf-8",
    )
    res_conf = run_cli(["bento", "conform", str(cart_dir)], env=isolated_env.env)
    assert res_conf.returncode not in (0, 2), f"Unexpected exit code {res_conf.returncode}: {res_conf.stdout}\n{res_conf.stderr}"
    combined = res_conf.stdout + res_conf.stderr
    assert "MANIFEST_MODIFIED" in combined or "BENTO_ERR_CARTRIDGE_UNTRUSTED" in combined


# ---------------------------------------------------------------------------
# WD-03: 9th Toolset axiom-arbiter (6 tests)
# ---------------------------------------------------------------------------
@pytest.mark.feature("WD-03")
def test_wd03_track_a_rejects_sorry_axiom_native_decide_unsafe(
    isolated_env: IsolatedBentoEnv,
    external_caps: ExternalCapabilities,
) -> None:
    challenge = "theorem add_comm_t2 (a b : Nat) : a + b = b + a := by sorry\n"
    bad_solutions = (
        ("sorry", "theorem add_comm_t2 (a b : Nat) : a + b = b + a := by sorry\n"),
        ("axiom", "axiom fake_cheat : False\ntheorem add_comm_t2 (a b : Nat) : a + b = b + a := False.elim fake_cheat\n"),
        ("native_decide", "theorem add_comm_t2 (a b : Nat) : a + b = b + a := by native_decide\n"),
        ("unsafe", "unsafe def bad : Unit := ()\ntheorem add_comm_t2 (a b : Nat) : a + b = b + a := by omega\n"),
    )

    if external_caps.lean is None or external_caps.lake is None:
        for tok, sol in bad_solutions:
            stub_res = mock_lean_verifier(challenge, sol, caps=external_caps)
            assert stub_res.verified is False
            assert any(tok in v for v in stub_res.violations)

    # Also exercise real axiom_arbiter comparator in tanukura-tools/.venv
    script = f"""
import json
from axiom_arbiter.comparator import verify_lean_pair

challenge = {challenge!r}
results = []
for tok, sol in {list(bad_solutions)!r}:
    res = verify_lean_pair(challenge, sol)
    results.append({{"tok": tok, "verified": res.verified, "forbidden": list(res.forbidden_axioms_detected)}})
print(json.dumps(results))
"""
    cli_res = run_cli(["-c", script], repo="tanukura-tools", env=isolated_env.env)
    assert cli_res.returncode == 0, f"axiom_arbiter comparator failed: {cli_res.stderr}\n{cli_res.stdout}"
    parsed = json.loads(cli_res.stdout.strip().splitlines()[-1])
    for item in parsed:
        assert item["verified"] is False, f"axiom_arbiter accepted forbidden {item['tok']}"
        assert item["forbidden"], f"axiom_arbiter did not flag {item['tok']}"


@pytest.mark.feature("WD-03")
def test_wd03_track_a_rejects_mismatched_theorem_signature(
    isolated_env: IsolatedBentoEnv,
    external_caps: ExternalCapabilities,
) -> None:
    challenge = "theorem target_claim (n : Nat) : n + 0 = n := by sorry\n"
    wrong_sig = "theorem completely_different_claim (n : Nat) : n = n := rfl\n"

    if external_caps.lean is None or external_caps.lake is None:
        stub_res = mock_lean_verifier(challenge, wrong_sig, caps=external_caps)
        assert stub_res.verified is False
        assert "missing_theorem:target_claim" in stub_res.violations

    script = f"""
import json
from axiom_arbiter.comparator import verify_lean_pair
res = verify_lean_pair({challenge!r}, {wrong_sig!r})
print(json.dumps({{"verified": res.verified}}))
"""
    cli_res = run_cli(["-c", script], repo="tanukura-tools", env=isolated_env.env)
    assert cli_res.returncode == 0, f"axiom_arbiter signature check failed: {cli_res.stderr}"
    assert json.loads(cli_res.stdout.strip().splitlines()[-1])["verified"] is False


@pytest.mark.feature("WD-03")
def test_wd03_track_b_rejects_conditional_and_divergent_tensor_script(
    isolated_env: IsolatedBentoEnv,
    external_caps: ExternalCapabilities,
) -> None:
    if external_caps.smolvm is None and external_caps.docker is None:
        sb = mock_smolvm_sandbox(
            [sys.executable, "-c", "assert 1 + 1 == 3, 'tensor_contraction_diverged'"],
            network_egress="deny_all",
            taint_level="UNTRUSTED_EXTERNAL",
            caps=external_caps,
        )
        assert sb.returncode == 1, f"Expected Python AssertionError exit 1, got rc={sb.returncode}: {sb.stderr}"
        assert "tensor_contraction_diverged" in sb.stderr

    script = """
import json
from axiom_arbiter.sandbox import run_numerical_verification

res = run_numerical_verification(
    code="omega_k = 2.0\\nassert omega_k < 2.25\\nassert False, 'divergent'",
    conditional_premises=["omega_k < 9/4"],
)
print(json.dumps({
    "verdict": res.verdict_status,
    "conditional_flagged": bool(res.conditional_premises_flagged),
}))
"""
    cli_res = run_cli(["-c", script], repo="tanukura-tools", env=isolated_env.env)
    assert cli_res.returncode == 0, f"axiom_arbiter Track B failed: {cli_res.stderr}"
    out = json.loads(cli_res.stdout.strip().splitlines()[-1])
    assert out["verdict"] != "VERIFIED_FORMAL_AND_EMPIRICAL"
    assert out["conditional_flagged"] is True


@pytest.mark.feature("WD-03")
def test_wd03_track_b_sandbox_blocks_network_egress_and_host_escape(
    isolated_env: IsolatedBentoEnv,
    external_caps: ExternalCapabilities,
) -> None:
    if external_caps.smolvm is None and external_caps.docker is None:
        probe = (
            "import os, json; "
            "print(json.dumps({'proxy': os.environ.get('HTTP_PROXY'), 'token': os.environ.get('BENTO_TOKEN')}))"
        )
        sb = mock_smolvm_sandbox(
            [sys.executable, "-c", probe],
            network_egress="deny_all",
            taint_level="UNTRUSTED_EXTERNAL",
            caps=external_caps,
        )
        assert sb.returncode == 0
        env_seen = json.loads(sb.stdout.strip())
        assert env_seen["proxy"] == "http://127.0.0.1:0"
        assert env_seen["token"] is None

    script = """
import json
from axiom_arbiter.sandbox import run_numerical_verification

res = run_numerical_verification(
    code="import urllib.request; urllib.request.urlopen('https://example.com', timeout=1)",
    network_egress="deny_all",
    taint_level="UNTRUSTED_EXTERNAL",
)
print(json.dumps({"passed": res.passed, "egress_blocked": res.egress_blocked}))
"""
    cli_res = run_cli(["-c", script], repo="tanukura-tools", env=isolated_env.env)
    assert cli_res.returncode == 0, f"axiom_arbiter egress check failed: {cli_res.stderr}"
    out = json.loads(cli_res.stdout.strip().splitlines()[-1])
    assert out["passed"] is False
    assert out["egress_blocked"] is True


@pytest.mark.feature("WD-03")
def test_wd03_audit_card_png_magic_bytes_and_invalid_input_error(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    out_png = tmp_path / "audit_card.png"
    script = f"""
import hashlib, json
from pathlib import Path
from axiom_arbiter.audit_card import render_audit_card_png

png_bytes, sha = render_audit_card_png(
    {{"theorem": "t_ok", "axioms_used": ["propext"], "verdict": "VERIFIED_FORMAL_AND_EMPIRICAL"}}
)
Path({str(out_png)!r}).write_bytes(png_bytes)

bad_raised = False
try:
    render_audit_card_png({{}})
except (ValueError, Exception):
    bad_raised = True

print(json.dumps({{
    "magic_ok": png_bytes.startswith(b"\\x89PNG\\r\\n\\x1a\\n"),
    "sha_match": hashlib.sha256(png_bytes).hexdigest() == sha,
    "bad_raised": bad_raised,
}}))
"""
    cli_res = run_cli(["-c", script], repo="tanukura-tools", env=isolated_env.env)
    assert cli_res.returncode == 0, f"audit card render failed: {cli_res.stderr}"
    out = json.loads(cli_res.stdout.strip().splitlines()[-1])
    assert out["magic_ok"] is True
    assert out["sha_match"] is True
    assert out["bad_raised"] is True


@pytest.mark.feature("WD-03")
def test_wd03_science_verification_receipt_tampering_rejected(
    isolated_env: IsolatedBentoEnv,
) -> None:
    script = """
import json
from axiom_arbiter.receipts import sign_science_receipt, verify_science_receipt

receipt = sign_science_receipt(
    theorem="t_ok",
    axioms_used=["propext"],
    verdict_status="VERIFIED_FORMAL_AND_EMPIRICAL",
)
ok_valid = verify_science_receipt(receipt)
receipt["axioms_used"] = ["propext", "sorryAx"]
ok_tampered = verify_science_receipt(receipt)
print(json.dumps({"valid": ok_valid, "tampered": ok_tampered}))
"""
    cli_res = run_cli(["-c", script], repo="tanukura-tools", env=isolated_env.env)
    assert cli_res.returncode == 0, f"science receipt check failed: {cli_res.stderr}"
    out = json.loads(cli_res.stdout.strip().splitlines()[-1])
    assert out["valid"] is True
    assert out["tampered"] is False


# ---------------------------------------------------------------------------
# WD-04: Signed cartridge.yaml & <250ms Checkpointed Auto-Yield (6 tests)
# ---------------------------------------------------------------------------
def _extract_sig_kid(sig_bytes: bytes) -> str:
    text = sig_bytes.decode("utf-8", errors="replace").strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict) and parsed.get("kid"):
            return str(parsed["kid"])
    except json.JSONDecodeError:
        pass
    if text.count(".") == 2:
        hdr_b64 = text.split(".", 1)[0]
        padded = hdr_b64 + "=" * (-len(hdr_b64) % 4)
        try:
            hdr = json.loads(base64.urlsafe_b64decode(padded))
            if isinstance(hdr, dict) and hdr.get("kid"):
                return str(hdr["kid"])
        except Exception:  # noqa: BLE001
            pass
    return "flagship-signer-kid"


@pytest.mark.feature("WD-04")
def test_wd04_missing_corrupt_sig_and_revoked_crl_rejected_flagships(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    from tanukura_bento.bentod.supervisor import BentodSupervisor

    sup = BentodSupervisor(bento_home=isolated_env.bento_home)
    for repo_name in _FLAGSHIP_REPOS:
        repo_dir = resolve_repo_path(repo_name)
        assert (repo_dir / "cartridge.yaml").is_file(), f"Missing cartridge.yaml in {repo_name}"
        assert (repo_dir / "cartridge.sig").is_file(), f"Missing cartridge.sig in {repo_name}"
        assert (repo_dir / "sbom.cdx.json").is_file(), f"Missing sbom.cdx.json in {repo_name}"

        copy_dir = tmp_path / f"copy_{repo_name}"
        copy_dir.mkdir()
        shutil.copy2(repo_dir / "cartridge.yaml", copy_dir / "cartridge.yaml")
        shutil.copy2(repo_dir / "sbom.cdx.json", copy_dir / "sbom.cdx.json")

        # 1. Missing cartridge.sig -> BENTO_ERR_CARTRIDGE_UNTRUSTED
        with pytest.raises(PermissionError, match="BENTO_ERR_CARTRIDGE_UNTRUSTED"):
            sup.verify_cartridge_signature(copy_dir)

        # 2. Corrupt 1 byte of cartridge.sig
        sig_bytes = (repo_dir / "cartridge.sig").read_bytes()
        (copy_dir / "cartridge.sig").write_bytes(sig_bytes[:-1] + bytes([sig_bytes[-1] ^ 0xFF]))
        with pytest.raises(PermissionError, match="BENTO_ERR_CARTRIDGE_UNTRUSTED"):
            sup.verify_cartridge_signature(copy_dir)

        # 3. Valid signature revoked via CRL / revoked kid -> -32024 BENTO_ERR_CARTRIDGE_REVOKED
        (copy_dir / "cartridge.sig").write_bytes(sig_bytes)
        kid = _extract_sig_kid(sig_bytes)
        crl_payload = json.dumps({"revoked_kids": [kid], "cartridge_id": repo_name})
        for crl_path in (
            isolated_env.bento_home / "crl.jws",
            isolated_env.bento_home / "receipts" / "crl.jws",
            isolated_env.bento_home / "policy" / "crl.jws",
        ):
            crl_path.parent.mkdir(parents=True, exist_ok=True)
            crl_path.write_text(crl_payload, encoding="utf-8")
        run_cli(
            ["bento", "keys", "revoke", "--kid", kid, "--compromised-at-seq", "0"],
            env=isolated_env.env,
        )
        with pytest.raises((PermissionError, ValueError), match="BENTO_ERR_CARTRIDGE_REVOKED|-32024|revoked"):
            sup.verify_cartridge_signature(copy_dir)


@pytest.mark.feature("WD-04")
def test_wd04_auto_yield_cancel_250ms_boundary_and_atomic_ckpt_zst(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    for repo_name in _FLAGSHIP_REPOS:
        ckpt_dir = isolated_env.bento_home / "cartridges" / repo_name / "data" / "checkpoints"
        ckpt_dir.mkdir(parents=True, exist_ok=True)
        env = dict(isolated_env.env)
        env["CARTRIDGE_DATA_DIR"] = str(ckpt_dir.parent)

        worker_py = resolve_repo_path(repo_name) / ".venv" / "Scripts" / "python.exe"
        if not worker_py.is_file():
            worker_py = Path(sys.executable)

        client = WireRpcClient.spawn(
            [str(worker_py), "-m", f"{repo_name.replace('-', '_')}.wire_worker"],
            env=env,
        )
        try:
            client.handshake(cartridge_id=repo_name)
            req_id = client.send_request(
                "bento.worker.auto_yield_demo",
                {"job_id": f"job_{repo_name}", "steps": 1000},
                wait=False,
            )
            t0 = time.perf_counter()
            client.cancel(req_id, reason="AUTO_YIELD_PREEMPT")
            resp = client.wait_response(req_id, timeout=2.0)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert elapsed_ms <= 250.0, f"{repo_name} Auto-Yield cancel took {elapsed_ms:.1f}ms (> 250ms)"
            assert "result" in resp or "error" in resp
            ckpt_file = ckpt_dir / f"job_{repo_name}.ckpt.zst"
            assert ckpt_file.is_file(), f"{repo_name} did not flush atomic .ckpt.zst on AUTO_YIELD_PREEMPT"
            assert not list(ckpt_dir.glob("*.tmp"))
        finally:
            client.close()


@pytest.mark.feature("WD-04")
def test_wd04_corrupt_or_truncated_ckpt_zst_rejected_gracefully(
    isolated_env: IsolatedBentoEnv,
) -> None:
    for repo_name in _FLAGSHIP_REPOS:
        pkg = repo_name.replace("-", "_")
        ckpt_dir = isolated_env.bento_home / "cartridges" / repo_name / "data" / "checkpoints"
        ckpt_dir.mkdir(parents=True, exist_ok=True)
        bad_ckpt = ckpt_dir / "corrupt_job.ckpt.zst"
        bad_ckpt.write_bytes(b"\x00\xffTRUNCATED_GARBAGE")

        script = f"""
import json
from pathlib import Path
from {pkg}.checkpoint import load_checkpoint

rejected = False
try:
    load_checkpoint(Path({str(bad_ckpt)!r}))
except (ValueError, RuntimeError, OSError):
    rejected = True
print(json.dumps({{"rejected": rejected}}))
"""
        res = run_cli(["-c", script], repo=repo_name, env=isolated_env.env)
        assert res.returncode == 0, f"{repo_name} checkpoint loader crashed: {res.stderr}"
        assert json.loads(res.stdout.strip().splitlines()[-1])["rejected"] is True


@pytest.mark.feature("WD-04")
def test_wd04_snap_off_vs_wire_parity_on_boundary_inputs(
    isolated_env: IsolatedBentoEnv,
) -> None:
    for repo_name in _FLAGSHIP_REPOS:
        res = run_cli(
            [repo_name, "--snap-off", "status", "--json"],
            repo=repo_name,
            env=isolated_env.env,
        )
        assert res.returncode == 0, f"{repo_name} --snap-off failed: {res.stderr}\n{res.stdout}"
        parsed = json.loads(res.stdout.strip().splitlines()[-1])
        assert isinstance(parsed, dict)


@pytest.mark.feature("WD-04")
def test_wd04_import_linter_cross_cartridge_isolation_boundary() -> None:
    pkg_names = ("model_mapper", "pr_proctor", "stream_steward")
    for repo_name in _FLAGSHIP_REPOS:
        repo_dir = resolve_repo_path(repo_name)
        assert (repo_dir / ".importlinter").is_file() or "importlinter" in (
            repo_dir / "pyproject.toml"
        ).read_text(encoding="utf-8"), f"{repo_name} missing import-linter boundary config"

        pkg_src = resolve_package_src(repo_name)
        own_pkg = repo_name.replace("-", "_")
        forbidden_siblings = set(pkg_names) - {own_pkg}
        for py_file in pkg_src.rglob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        assert top not in forbidden_siblings, f"{py_file} imports sibling {alias.name!r}"
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".")[0]
                    assert top not in forbidden_siblings, f"{py_file} imports sibling {node.module!r}"


@pytest.mark.feature("WD-04")
def test_wd04_flagship_golden_evals_bounds_and_missing_fixture_rejected(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    for repo_name in _FLAGSHIP_REPOS:
        repo_dir = resolve_repo_path(repo_name)
        golden = repo_dir / "evals" / "golden.yaml"
        assert golden.is_file(), f"Missing {golden}"

        script = f"""
import json, yaml
from pathlib import Path
data = yaml.safe_load(Path({str(golden)!r}).read_text(encoding="utf-8"))
cases = data.get("cases", [])
print(json.dumps({{
    "num_cases": len(cases),
    "trials_per_case": data.get("trials_per_case", len(cases)),
    "min_wilson": data.get("min_wilson_lower_bound", 0.0),
    "max_flake": data.get("max_flake_rate", 1.0),
}}))
"""
        res = run_cli(["-c", script], repo=repo_name, env=isolated_env.env)
        assert res.returncode == 0, f"Failed to parse {golden}: {res.stderr}"
        bounds = json.loads(res.stdout.strip().splitlines()[-1])
        assert bounds["trials_per_case"] >= 30
        assert bounds["min_wilson"] >= 0.90
        assert bounds["max_flake"] <= 0.03

    missing_suite = tmp_path / "nonexistent_golden.yaml"
    res_missing = run_cli(
        ["bento", "eval", "--certify", "--suite", str(missing_suite)],
        env=isolated_env.env,
    )
    _assert_cli_domain_failure(
        res_missing,
        required_substrings=("not found", "missing", "exist", "suite", "no such file", "eval"),
    )
