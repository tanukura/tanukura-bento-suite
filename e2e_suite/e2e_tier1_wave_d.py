"""Tier 1 E2E Feature Coverage Tests — Wave D (`WD-01..WD-04`).

Covers 4-layer `bento guard`, `bento wrap` / `bento conform` (`C-01..C-14`) /
`bento eval --certify` (Wilson 95% CI + drift canary) / `bento graph --check`,
the 9th toolset `axiom-arbiter` (Lean 4 comparator + SmolVM tensor sandbox +
4-panel Verification Audit Card PNG), and signed `cartridge.yaml` + `<250ms`
checkpointed `Auto-Yield` across `model-mapper`, `pr-proctor`, `stream-steward`.

All target package imports are intentionally lazy (inside test function bodies).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

import pytest

from e2e_suite.e2e_harness import (
    ExternalCapabilities,
    IsolatedBentoEnv,
    mock_llm_provider,
    pax_env_pythonpath,
    repo_python_executable,
    resolve_repo_path,
    resolve_tool_path,
    run_cli,
)

pytestmark = [pytest.mark.e2e_tier1, pytest.mark.wave_d]


def _wilson_lower_bound(k: int, n: int, z: float = 1.96) -> float:
    p = k / n
    z2 = z * z
    denom = 1.0 + z2 / n
    center = p + z2 / (2.0 * n)
    margin = z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * n)) / n)
    return (center - margin) / denom


def _write_clean_zone2_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / ".gitignore").write_text(".venv/\n__pycache__/\n", encoding="utf-8")
    (repo_dir / "bento-guard.yaml").write_text(
        "schema_version: 1\n"
        "policy: OutputGuardPolicy\n"
        "entropy_threshold: 4.3\n"
        "cluster_threshold: 0.72\n",
        encoding="utf-8",
    )
    pkg = repo_dir / "src" / "clean_pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(
        '"""Clean Zone 2 package."""\n\n'
        "def add_one(x: int) -> int:\n"
        "    return x + 1\n",
        encoding="utf-8",
    )
    tests = repo_dir / "tests"
    tests.mkdir(parents=True, exist_ok=True)
    (tests / "test_clean.py").write_text(
        "from clean_pkg import add_one\n\n"
        "def test_add_one() -> None:\n"
        "    assert add_one(1) == 2\n",
        encoding="utf-8",
    )


def _assert_cli_domain_failure(
    res: Any,
    *,
    label: str,
    required_any_tokens: tuple[str, ...],
) -> str:
    """Fail loudly if a negative CLI check returns 0, empty output, or Click/Typer usage rc=2."""
    combined = f"{res.stdout}\n{res.stderr}".strip()
    assert res.returncode not in (0, 2), (
        f"{label} must fail with domain exit code (not 0 or CLI usage rc=2), "
        f"got rc={res.returncode}: {combined}"
    )
    assert combined != "", f"{label} produced empty output on domain failure"
    for usage_err in (
        "No such command",
        "Missing option",
        "Missing argument",
        "No such option",
        "invalid choice",
        "unexpected extra argument",
        "Got unexpected extra argument",
    ):
        assert usage_err not in combined, f"CLI usage/missing-command error masked {label}: {combined}"
    upper_combined = combined.upper()
    assert any(tok.upper() in upper_combined for tok in required_any_tokens), (
        f"Expected one of {required_any_tokens!r} in {label} output: {combined}"
    )
    return combined


# ---------------------------------------------------------------------------
# WD-01: 4-Layer `bento guard`
# ---------------------------------------------------------------------------


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-01")
def test_wd01_guard_clean_repo_passes_and_emits_receipt(isolated_env: IsolatedBentoEnv) -> None:
    """WD-01: Clean Zone 2 repo passes all 4 layers of `bento guard scan-all` & emits `clean_room.verified.v1`."""
    clean_repo = isolated_env.workspace / "clean_repo"
    _write_clean_zone2_repo(clean_repo)

    res = run_cli(["bento", "guard", "scan-all", "--path", str(clean_repo), "--json"], env=isolated_env.env)
    assert res.returncode == 0, f"stderr={res.stderr}"
    data = json.loads(res.stdout)
    assert data["verdict"] == "PASS"
    assert data.get("findings", []) == []
    receipt_topic = data.get("receipt", {}).get("topic") or data.get("receipt_type")
    assert receipt_topic == "clean_room.verified.v1"


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-01")
def test_wd01_layer1_blocks_zone0_paths_and_gitignore_breadcrumbs(isolated_env: IsolatedBentoEnv) -> None:
    """WD-01: Layer 1 blocks Zone 0 paths and `.gitignore` breadcrumbs."""
    bad_repo = isolated_env.workspace / "bad_layer1"
    _write_clean_zone2_repo(bad_repo)
    (bad_repo / "playbooks").mkdir(parents=True, exist_ok=True)
    (bad_repo / "playbooks" / "internal.md").write_text("# Zone 0 leak\n", encoding="utf-8")
    (bad_repo / ".gitignore").write_text(".venv/\nbig-brain-concepts/\n", encoding="utf-8")

    res = run_cli(["bento", "guard", "scan-all", "--path", str(bad_repo), "--json"], env=isolated_env.env)
    combined = _assert_cli_domain_failure(
        res,
        label="WD-01 layer1 Zone0 and gitignore",
        required_any_tokens=("GUARD_ERR_ZONE0_PATH_STAGED",),
    )
    assert "GUARD_ERR_ZONE0_PATH_STAGED" in combined
    assert "GUARD_ERR_GITIGNORE_BREADCRUMB" in combined


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-01")
def test_wd01_layer2_blocks_secrets_paths_and_high_entropy(isolated_env: IsolatedBentoEnv) -> None:
    """WD-01: Layer 2 blocks embedded API secrets, workstation user paths, and high-entropy tokens."""
    bad_repo = isolated_env.workspace / "bad_layer2"
    _write_clean_zone2_repo(bad_repo)
    leak_file = bad_repo / "src" / "clean_pkg" / "leaks.py"
    leak_file.write_text(
        'API_KEY = "sk-' + "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY" + '"\n'
        'WIN_PATH = r"C:\\Users\\bob\\secret\\vault.db"\n'
        'HIGH_ENTROPY = "a9F$k2L!m8Q@x4Z#v7P*w3N&y6R%t1B+"\n',
        encoding="utf-8",
    )

    res = run_cli(["bento", "guard", "scan-diff", "--path", str(bad_repo), "--json"], env=isolated_env.env)
    combined = _assert_cli_domain_failure(
        res,
        label="WD-01 layer2 secrets and paths",
        required_any_tokens=("GUARD_ERR_SECRET_DETECTED",),
    )
    assert "GUARD_ERR_SECRET_DETECTED" in combined
    assert "GUARD_ERR_WORKSTATION_PATH_LEAK" in combined


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-01")
def test_wd01_layer3_blocks_denylist_stems_and_concept_clusters(isolated_env: IsolatedBentoEnv) -> None:
    """WD-01: Layer 3 detects morphological denylist stems and concept-cluster paraphrases from external ref."""
    denylist_ref = isolated_env.tmp_dir / "private_denylist.json"
    denylist_ref.write_text(
        json.dumps(
            {
                "stems": ["obsidianvault", "zephyrmatrix"],
                "concept_clusters": [
                    {
                        "id": "cluster_alpha",
                        "terms": ["quartz", "telemetry", "arbiter", "lattice", "paragon", "meridian", "beacon", "flux"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    bad_repo = isolated_env.workspace / "bad_layer3"
    _write_clean_zone2_repo(bad_repo)
    (bad_repo / "src" / "clean_pkg" / "notes.py").write_text(
        'STEM_DOC = "obsidianvaulted pipeline"\n'
        'CLUSTER_DOC = "quartz telemetry arbiter lattice paragon meridian beacon flux"\n',
        encoding="utf-8",
    )

    res = run_cli(
        [
            "bento",
            "guard",
            "scan-all",
            "--path",
            str(bad_repo),
            "--denylist-ref",
            str(denylist_ref),
            "--json",
        ],
        env=isolated_env.env,
    )
    combined = _assert_cli_domain_failure(
        res,
        label="WD-01 layer3 denylist and clusters",
        required_any_tokens=("GUARD_ERR_LEXICAL_DENYLIST",),
    )
    assert "GUARD_ERR_LEXICAL_DENYLIST" in combined
    assert "GUARD_WARN_SEMANTIC_PARAPHRASE" in combined


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-01")
def test_wd01_layer4_ast_flags_unreferenced_stub_exports(isolated_env: IsolatedBentoEnv) -> None:
    """WD-01: Layer 4 Python AST check flags unreferenced speculative stub classes (`GUARD_ERR_UNREFERENCED_STUB`)."""
    bad_repo = isolated_env.workspace / "bad_layer4"
    _write_clean_zone2_repo(bad_repo)
    (bad_repo / "src" / "clean_pkg" / "stubs.py").write_text(
        "class SpeculativeCommercialHook:\n"
        "    pass\n",
        encoding="utf-8",
    )

    res = run_cli(["bento", "guard", "scan-all", "--path", str(bad_repo), "--json"], env=isolated_env.env)
    combined = _assert_cli_domain_failure(
        res,
        label="WD-01 layer4 AST unreferenced stubs",
        required_any_tokens=("GUARD_ERR_UNREFERENCED_STUB",),
    )
    assert "GUARD_ERR_UNREFERENCED_STUB" in combined
    assert "SpeculativeCommercialHook" in combined


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-01")
def test_wd01_scan_spec_validates_sanitized_technical_spec(isolated_env: IsolatedBentoEnv) -> None:
    """WD-01: `bento guard scan-spec` passes clean `SanitizedTechnicalSpec` and blocks leaky specs."""
    clean_spec = isolated_env.tmp_dir / "clean_spec.json"
    clean_spec.write_text(
        json.dumps({"title": "Open Port Contract", "ports": ["tanukura.vault.v1"], "notes": "Clean protocol spec."}),
        encoding="utf-8",
    )
    ok = run_cli(["bento", "guard", "scan-spec", "--spec", str(clean_spec), "--json"], env=isolated_env.env)
    assert ok.returncode == 0, f"stderr={ok.stderr}"

    leaky_spec = isolated_env.tmp_dir / "leaky_spec.json"
    leaky_spec.write_text(
        json.dumps({"title": "Leaky", "secret": "sk-" + "Xy9Z8w7V6u5T4s3R2q1P0o9N8m7L6k5J"}),
        encoding="utf-8",
    )
    bad = run_cli(["bento", "guard", "scan-spec", "--spec", str(leaky_spec), "--json"], env=isolated_env.env)
    _assert_cli_domain_failure(
        bad,
        label="WD-01 scan-spec leaky spec",
        required_any_tokens=("GUARD_ERR_SECRET_DETECTED", "GUARD_ERR_", '"verdict": "FAIL"', '"passed": false'),
    )
    if bad.stdout.strip().startswith("{"):
        bad_data = json.loads(bad.stdout)
        assert bad_data.get("verdict") != "PASS" and bad_data.get("passed") is not True


# ---------------------------------------------------------------------------
# WD-02: `bento wrap`, `bento conform` (`C-01..C-14`), `eval`, `graph`
# ---------------------------------------------------------------------------


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-02")
def test_wd02_bento_wrap_quarantined_draft_and_approve_manifest(isolated_env: IsolatedBentoEnv) -> None:
    """WD-02: `bento wrap cli` generates `quarantined_draft` with 45-day sunset; `approve-manifest` signs it."""
    out_dir = isolated_env.workspace / "wrapped-e2e"
    wrap_res = run_cli(
        [
            "bento",
            "wrap",
            "cli",
            "--name",
            "wrapped-e2e",
            "--bin",
            sys.executable,
            "--allow-read",
            "./repo",
            "--deny-network",
            "--out",
            str(out_dir),
        ],
        env=isolated_env.env,
    )
    assert wrap_res.returncode == 0, f"stderr={wrap_res.stderr}"
    manifest_file = out_dir / "cartridge.yaml"
    assert manifest_file.is_file()
    manifest_text = manifest_file.read_text(encoding="utf-8")
    assert "quarantined_draft" in manifest_text
    assert "sunset_date" in manifest_text
    assert (out_dir / "evals" / "golden.yaml").is_file()

    # Unapproved quarantined_draft must fail trust verification before approval; verified rc=0 after approval
    untrusted_res = run_cli(["bento", "cartridge", "verify", str(out_dir), "--json"], env=isolated_env.env)
    _assert_cli_domain_failure(
        untrusted_res,
        label="WD-02 quarantined_draft verify before approval",
        required_any_tokens=("quarantined_draft", "CARTRIDGE_UNTRUSTED", "UNTRUSTED", "cartridge.sig", "unsigned"),
    )

    app_res = run_cli(["bento", "cartridge", "approve-manifest", str(out_dir), "--json"], env=isolated_env.env)
    assert app_res.returncode == 0, f"stderr={app_res.stderr}"
    assert (out_dir / "cartridge.sig").is_file()
    assert "quarantined_draft" not in manifest_file.read_text(encoding="utf-8")

    trusted_res = run_cli(["bento", "cartridge", "verify", str(out_dir), "--json"], env=isolated_env.env)
    assert trusted_res.returncode == 0, f"stderr={trusted_res.stderr}"


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-02")
def test_wd02_bento_conform_executes_c01_through_c14(isolated_env: IsolatedBentoEnv) -> None:
    """WD-02: `bento conform` executes all 14 checks (`C-01..C-14`) on a compliant flagship cartridge."""
    mm_dir = resolve_repo_path("model-mapper")
    res = run_cli(["bento", "conform", str(mm_dir), "--json"], env=isolated_env.env, timeout=60.0)
    assert res.returncode == 0, f"stderr={res.stderr}"
    report = json.loads(res.stdout)
    checks = {c["id"]: c for c in report.get("checks", [])}
    expected_ids = [f"C-{i:02d}" for i in range(1, 15)]
    assert set(expected_ids).issubset(checks.keys()), f"Missing conform checks: {set(expected_ids) - set(checks.keys())}"
    for cid in expected_ids:
        assert checks[cid].get("passed") is True or checks[cid].get("status") == "PASS", f"{cid} failed: {checks[cid]}"


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-02")
def test_wd02_bento_eval_certify_wilson_95_ci_and_flake_rate(
    isolated_env: IsolatedBentoEnv,
    external_caps: ExternalCapabilities,
) -> None:
    """WD-02: `bento eval --certify` enforces 95% Wilson Score CI `>= 0.90` (`N=36` passes, `25/30` fails)."""
    assert _wilson_lower_bound(30, 30) < 0.90
    assert _wilson_lower_bound(36, 36) >= 0.90

    eval_dir = isolated_env.workspace / "eval_pkg"
    (eval_dir / "evals").mkdir(parents=True, exist_ok=True)
    golden = eval_dir / "evals" / "golden.yaml"

    eval_env = dict(isolated_env.env)
    extra_flags: list[str] = []
    if not external_caps.has_llm_key:
        provider = mock_llm_provider({"default": "PASS_DETERMINISTIC"}, seed=42, caps=external_caps)
        assert provider.is_stub is True
        mock_resp_file = isolated_env.tmp_dir / "mock_llm_responses.json"
        mock_resp_file.write_text(
            json.dumps({"seed": provider.seed, "responses": provider.responses, "mode": provider.mode}),
            encoding="utf-8",
        )
        eval_env["BENTO_EVAL_MOCK_LLM_PATH"] = str(mock_resp_file)
        eval_env["BENTO_EVAL_MOCK_LLM_SEED"] = str(provider.seed)
        extra_flags.append("--offline-mock")

    # 36/36 passing golden suite -> Wilson lower bound >= 0.90 -> PASS
    cases_36 = "\n".join(
        f'  - id: case_{i:02d}\n    prompt: "verify {i}"\n    expected: "PASS_DETERMINISTIC"\n    observed: "PASS_DETERMINISTIC"'
        for i in range(36)
    )
    golden.write_text(f"temperature: 0.0\nseed: 42\nperturbation_trials: 10\ncases:\n{cases_36}\n", encoding="utf-8")

    ok = run_cli(["bento", "eval", str(eval_dir), "--certify", *extra_flags, "--json"], env=eval_env)
    assert ok.returncode == 0, f"stderr={ok.stderr}"
    ok_data = json.loads(ok.stdout)
    assert ok_data["certified"] is True
    assert ok_data["wilson_lower_bound"] >= 0.90
    assert ok_data["flake_rate"] <= 0.03

    # 25/30 passing suite -> Wilson lower bound < 0.90 -> FAIL
    cases_30 = "\n".join(
        f'  - id: case_{i:02d}\n    prompt: "verify {i}"\n    expected: "PASS_DETERMINISTIC"\n    observed: "{"PASS_DETERMINISTIC" if i < 25 else "FAIL"}"'
        for i in range(30)
    )
    golden.write_text(f"temperature: 0.0\nseed: 42\nperturbation_trials: 10\ncases:\n{cases_30}\n", encoding="utf-8")
    fail = run_cli(["bento", "eval", str(eval_dir), "--certify", *extra_flags, "--json"], env=eval_env)
    _assert_cli_domain_failure(
        fail,
        label="WD-02 eval --certify 25/30 below Wilson 0.90",
        required_any_tokens=('"certified": false', '"certified":false', "wilson", "0.90", "fail"),
    )
    fail_data = json.loads(fail.stdout)
    assert fail_data["certified"] is False
    assert fail_data["wilson_lower_bound"] < 0.90


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-02")
def test_wd02_bento_eval_kl_divergence_drift_canary(
    isolated_env: IsolatedBentoEnv,
    external_caps: ExternalCapabilities,
) -> None:
    """WD-02: `bento eval --certify` detects 5-prompt logprob drift (`KL > 0.05`) as `MODEL_PROVIDER_SILENT_DRIFT`."""
    eval_dir = isolated_env.workspace / "eval_drift"
    (eval_dir / "evals").mkdir(parents=True, exist_ok=True)
    eval_env = dict(isolated_env.env)
    extra_flags: list[str] = []
    if not external_caps.has_llm_key:
        provider = mock_llm_provider(["drifted"], seed=42, caps=external_caps)
        assert provider.is_stub is True
        mock_resp_file = isolated_env.tmp_dir / "mock_drift_responses.json"
        mock_resp_file.write_text(
            json.dumps({"seed": provider.seed, "responses": list(provider.responses), "mode": provider.mode}),
            encoding="utf-8",
        )
        eval_env["BENTO_EVAL_MOCK_LLM_PATH"] = str(mock_resp_file)
        eval_env["BENTO_EVAL_MOCK_LLM_SEED"] = str(provider.seed)
        extra_flags.append("--offline-mock")

    canary_file = eval_dir / "evals" / "canary.json"
    canary_file.write_text(
        json.dumps(
            {
                "prompts": [
                    {"id": f"p{i}", "baseline_probs": [0.9, 0.05, 0.05], "current_probs": [0.2, 0.4, 0.4]}
                    for i in range(5)
                ]
            }
        ),
        encoding="utf-8",
    )
    res = run_cli(
        ["bento", "eval", str(eval_dir), "--certify", "--canary", str(canary_file), *extra_flags, "--json"],
        env=eval_env,
    )
    _assert_cli_domain_failure(
        res,
        label="WD-02 eval drift canary",
        required_any_tokens=("MODEL_PROVIDER_SILENT_DRIFT",),
    )


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-02")
def test_wd02_bento_graph_generates_and_passes_workspace(isolated_env: IsolatedBentoEnv) -> None:
    """WD-02: `bento graph --check` generates `PLATFORM_DEPENDENCY_GRAPH.json` with zero skew errors."""
    graph_path = isolated_env.tmp_dir / "PLATFORM_DEPENDENCY_GRAPH.json"
    res = run_cli(["bento", "graph", "--check", "--out", str(graph_path), "--json"], env=isolated_env.env)
    assert res.returncode == 0, f"stderr={res.stderr}"
    assert graph_path.is_file()
    graph = json.loads(graph_path.read_text(encoding="utf-8"))
    assert graph.get("skew_errors", []) == []


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-02")
def test_wd02_bento_graph_detects_major_and_minor_skew(isolated_env: IsolatedBentoEnv) -> None:
    """WD-02: `bento graph --check` rejects minor skew > 1 (`SKEW_ERR_MINOR`) and major skew (`SKEW_ERR_MAJOR`)."""
    ws_minor = isolated_env.workspace / "ws_minor"
    for name, ver in (("cart_a", "1.0.0"), ("cart_b", "1.3.0")):
        d = ws_minor / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "cartridge.yaml").write_text(
            f"apiVersion: tanukura.dev/v1\nkind: Cartridge\nmetadata:\n  id: {name}\nspec:\n  requires:\n    tanukura-spec: '{ver}'\n",
            encoding="utf-8",
        )
    res_minor = run_cli(["bento", "graph", "--check", "--workspace", str(ws_minor), "--json"], env=isolated_env.env)
    _assert_cli_domain_failure(
        res_minor,
        label="WD-02 graph minor skew",
        required_any_tokens=("SKEW_ERR_MINOR",),
    )

    ws_major = isolated_env.workspace / "ws_major"
    for name, ver in (("cart_a", "1.0.0"), ("cart_b", "2.0.0")):
        d = ws_major / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "cartridge.yaml").write_text(
            f"apiVersion: tanukura.dev/v1\nkind: Cartridge\nmetadata:\n  id: {name}\nspec:\n  requires:\n    tanukura-spec: '{ver}'\n",
            encoding="utf-8",
        )
    res_major = run_cli(["bento", "graph", "--check", "--workspace", str(ws_major), "--json"], env=isolated_env.env)
    _assert_cli_domain_failure(
        res_major,
        label="WD-02 graph major skew",
        required_any_tokens=("SKEW_ERR_MAJOR",),
    )


# ---------------------------------------------------------------------------
# WD-03: 9th Toolset `axiom-arbiter`
# ---------------------------------------------------------------------------


def _run_axiom_arbiter_subproc(
    script: str,
    *,
    env: dict[str, str],
    extra_pythonpath: list[Path] | None = None,
    include_pax: bool = False,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    tools_py = repo_python_executable("tanukura-tools")
    suite_root = resolve_repo_path("tanukura-bento-suite")
    arb_src = resolve_tool_path("axiom-arbiter") / "src"
    paths: list[str] = [str(arb_src), str(suite_root), str(suite_root / "src")]
    for p in extra_pythonpath or ():
        paths.append(str(p))
    if include_pax:
        pax_sp = pax_env_pythonpath()
        if pax_sp is not None:
            paths.append(str(pax_sp))
    run_env = dict(env)
    if run_env.get("PYTHONPATH"):
        paths.append(run_env["PYTHONPATH"])
    run_env["PYTHONPATH"] = os.pathsep.join(paths)
    run_env["PYTHONUTF8"] = "1"
    run_env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [str(tools_py), "-c", script],
        env=run_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-03")
def test_wd03_axiom_arbiter_layout_cli_and_wave_a_hygiene(isolated_env: IsolatedBentoEnv) -> None:
    """WD-03: `axiom-arbiter` conforms to `AGPL-3.0-only`, `pydantic>=2.10`, zero competing entry points, `_custom_command` True."""
    arb_dir = resolve_tool_path("axiom-arbiter")
    toml_data = tomllib.loads((arb_dir / "pyproject.toml").read_text(encoding="utf-8"))
    lic = toml_data["project"]["license"]
    lic_text = lic.get("text") if isinstance(lic, dict) else str(lic)
    assert lic_text == "AGPL-3.0-only"
    assert "code_puppy.plugins" not in toml_data["project"].get("entry-points", {})
    deps = [str(d) for d in toml_data["project"].get("dependencies", [])]
    assert any("pydantic>=2.10" in d for d in deps), f"Expected pydantic>=2.10 in {deps!r}"

    plugin_script = """
import importlib, sys, types

captured = []
emitted = []
fake_cb = types.ModuleType("code_puppy.callbacks")
fake_cb.register_callback = lambda ev, fn: captured.append(fn) if ev == "custom_command" else None
fake_msg = types.ModuleType("code_puppy.messaging")
fake_msg.emit_info = lambda msg, **kw: emitted.append(str(msg))
fake_cp = types.ModuleType("code_puppy")
fake_cp.callbacks = fake_cb
fake_cp.messaging = fake_msg
sys.modules["code_puppy"] = fake_cp
sys.modules["code_puppy.callbacks"] = fake_cb
sys.modules["code_puppy.messaging"] = fake_msg

cp_mod = importlib.import_module("axiom_arbiter.code_puppy_plugin")
cp_mod.register_legacy_callbacks()
assert captured and captured[-1]("/axiom", "axiom") is True
assert emitted
"""
    proc = _run_axiom_arbiter_subproc(plugin_script, env=isolated_env.env)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"

    cli_env = dict(isolated_env.env)
    pp_parts = [str(arb_dir / "src")]
    if cli_env.get("PYTHONPATH"):
        pp_parts.append(cli_env["PYTHONPATH"])
    cli_env["PYTHONPATH"] = os.pathsep.join(pp_parts)

    cli_res = run_cli(
        ["standards", "--json"],
        repo="tanukura-tools",
        module="axiom_arbiter.cli",
        env=cli_env,
    )
    assert cli_res.returncode == 0, f"stderr={cli_res.stderr}"
    json.loads(cli_res.stdout)


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-03")
def test_wd03_track_a_lean4_comparator_valid_vs_forbidden_axioms(
    isolated_env: IsolatedBentoEnv,
    external_caps: ExternalCapabilities,
) -> None:
    """WD-03: `axiom-arbiter` Track A accepts valid Lean 4 proofs and rejects `sorry`/`axiom`/`native_decide`/`unsafe`."""
    use_mock = not (external_caps.lean and external_caps.lake)
    script = f"""
from axiom_arbiter import lean_comparator
from e2e_suite.e2e_harness import ExternalCapabilities, mock_lean_verifier

challenge = "theorem add_zero_e2e (n : Nat) : n + 0 = n := by sorry\\n"
valid_sol = "theorem add_zero_e2e (n : Nat) : n + 0 = n := by simp\\n"
cheat_sol = "axiom fake_ax : False\\ntheorem add_zero_e2e (n : Nat) : n + 0 = n := by sorry\\n"

caps = ExternalCapabilities.detect()
verifier = (lambda c, s: mock_lean_verifier(c, s, caps=caps)) if {use_mock!r} else None

ok_res = lean_comparator.verify_lean_submission(challenge, valid_sol, verifier=verifier)
assert ok_res.verified is True
assert set(getattr(ok_res, "axioms_used", ())).issubset({{"propext", "Classical.choice", "Quot.sound"}})

bad_res = lean_comparator.verify_lean_submission(challenge, cheat_sol, verifier=verifier)
assert bad_res.verified is False
assert getattr(bad_res, "violations", ())
"""
    proc = _run_axiom_arbiter_subproc(script, env=isolated_env.env)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-03")
def test_wd03_track_b_numerical_tensor_sandbox_in_vm_vanguard(
    isolated_env: IsolatedBentoEnv,
    external_caps: ExternalCapabilities,
) -> None:
    """WD-03: `axiom-arbiter` Track B runs seeded tensor check in isolated sandbox & flags conditional hypotheses."""
    use_mock = not (external_caps.smolvm or external_caps.docker)
    vm_src = resolve_tool_path("vm-vanguard") / "src"
    script = f"""
from axiom_arbiter import tensor_sandbox
from e2e_suite.e2e_harness import ExternalCapabilities, mock_smolvm_sandbox

script_src = "import json\\nprint(json.dumps({{'seed': 42, 'norm': 1.5, 'status': 'converged'}}))\\n"
caps = ExternalCapabilities.detect()
runner = (
    lambda cmd: mock_smolvm_sandbox(
        cmd,
        network_egress="deny_all",
        taint_level="UNTRUSTED_EXTERNAL",
        caps=caps,
    )
) if {use_mock!r} else None

rep = tensor_sandbox.run_numerical_verification(
    script_src=script_src,
    hypotheses=["assuming omega_k < 9/4"],
    seed=42,
    sandbox_runner=runner,
)
assert rep.network_egress == "deny_all"
assert rep.taint_level == "UNTRUSTED_EXTERNAL"
assert rep.conditional_premises_flagged
"""
    proc = _run_axiom_arbiter_subproc(script, env=isolated_env.env, extra_pythonpath=[vm_src])
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-03")
def test_wd03_4panel_audit_card_png_generation(isolated_env: IsolatedBentoEnv) -> None:
    """WD-03: `axiom-arbiter` renders a 4-panel Verification Audit Card PNG matching `audit_card_png_sha256`."""
    out_png = isolated_env.tmp_dir / "audit_card.png"
    script = f"""
import hashlib, json
from pathlib import Path
from PIL import Image
from axiom_arbiter.audit_card import render_verification_audit_card

out_png = Path({str(out_png)!r})
verdict = render_verification_audit_card(
    out_path=out_png,
    theorem_name="add_zero_e2e",
    axioms_used=["propext"],
    metrics={{"residual": [1.0, 0.1, 0.01]}},
)
raw_bytes = out_png.read_bytes()
assert raw_bytes.startswith(b"\\x89PNG\\r\\n\\x1a\\n")
with Image.open(out_png) as img:
    assert img.width >= 800
    assert img.height >= 600
digest = hashlib.sha256(raw_bytes).hexdigest()
assert digest == verdict.audit_card_png_sha256
print(json.dumps({{"sha256": verdict.audit_card_png_sha256}}))
"""
    proc = _run_axiom_arbiter_subproc(script, env=isolated_env.env)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"

    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    raw_bytes = out_png.read_bytes()
    assert raw_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert raw_bytes[12:16] == b"IHDR"
    width, height = struct.unpack(">II", raw_bytes[16:24])
    assert width >= 800 and height >= 600
    assert hashlib.sha256(raw_bytes).hexdigest() == payload["sha256"]


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-03")
def test_wd03_signed_science_verification_receipt(
    isolated_env: IsolatedBentoEnv,
    external_caps: ExternalCapabilities,
) -> None:
    """WD-03: `axiom-arbiter` emits a signed `ScienceVerificationReceipt` (`science.verified.v1`) via `cipher-crest`."""
    use_mock_lean = not (external_caps.lean and external_caps.lake)
    use_mock_vm = not (external_caps.smolvm or external_caps.docker)
    cc_src = resolve_tool_path("cipher-crest") / "src"
    vm_src = resolve_tool_path("vm-vanguard") / "src"
    script = f"""
from pathlib import Path
from axiom_arbiter import verify_and_attest
from e2e_suite.e2e_harness import ExternalCapabilities, mock_lean_verifier, mock_smolvm_sandbox

caps = ExternalCapabilities.detect()
verifier = (lambda c, s: mock_lean_verifier(c, s, caps=caps)) if {use_mock_lean!r} else None
runner = (lambda cmd: mock_smolvm_sandbox(cmd, caps=caps)) if {use_mock_vm!r} else None

receipt = verify_and_attest(
    challenge_src="theorem t_e2e : True := by sorry\\n",
    solution_src="theorem t_e2e : True := by trivial\\n",
    numerical_script="print('{{\\\"ok\\\": true}}')\\n",
    seed=42,
    out_dir=Path({str(isolated_env.tmp_dir)!r}),
    lean_verifier=verifier,
    sandbox_runner=runner,
)
assert receipt.predicateType == "https://tanukura.dev/attestation/science-verification-receipt/v1"
for digest_field in (
    "challenge_lean_sha256",
    "solution_lean_sha256",
    "numerical_script_sha256",
    "audit_card_png_sha256",
):
    val = getattr(receipt.predicate, digest_field)
    assert isinstance(val, str) and len(val) == 64
assert receipt.predicate.random_seed == 42
assert receipt.jws_signature
"""
    proc = _run_axiom_arbiter_subproc(
        script,
        env=isolated_env.env,
        extra_pythonpath=[cc_src, vm_src],
        include_pax=True,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-03")
def test_wd03_function_toolset_code_mode_native_and_binary_content(
    isolated_env: IsolatedBentoEnv,
    external_caps: ExternalCapabilities,
) -> None:
    """WD-03: `axiom_arbiter` `FunctionToolset` sets `code_mode_native: True` and returns `BinaryContent` PNG."""
    ch_file = isolated_env.workspace / "Challenge.lean"
    sol_file = isolated_env.workspace / "Solution.lean"
    ch_file.write_text("theorem t1 : True := by sorry\n", encoding="utf-8")
    sol_file.write_text("theorem t1 : True := by trivial\n", encoding="utf-8")

    use_mock_lean = not (external_caps.lean and external_caps.lake)
    script = f"""
from axiom_arbiter.code_puppy_plugin import axiom_verify_tool, build_axiom_arbiter_toolset

toolset = build_axiom_arbiter_toolset()
tools = getattr(toolset, "tools", {{}})
assert tools, "axiom-arbiter FunctionToolset exposed zero tools"
for tool in tools.values():
    meta = getattr(tool, "metadata", None) or {{}}
    assert meta.get("code_mode_native") is True

kwargs = {{"challenge_path": {str(ch_file)!r}, "solution_path": {str(sol_file)!r}}}
if {use_mock_lean!r}:
    kwargs["use_mock_fallback"] = True
tool_ret = axiom_verify_tool(**kwargs)
content = getattr(tool_ret, "content", [])
assert any(getattr(item, "media_type", None) == "image/png" for item in content)
"""
    proc = _run_axiom_arbiter_subproc(script, env=isolated_env.env, include_pax=True)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


# ---------------------------------------------------------------------------
# WD-04: Signed `cartridge.yaml` & `<250ms` Checkpointed `Auto-Yield`
# ---------------------------------------------------------------------------


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-04")
def test_wd04_flagship_cartridges_signed_manifests_and_sboms(isolated_env: IsolatedBentoEnv) -> None:
    """WD-04: `model-mapper`, `pr-proctor`, `stream-steward` carry signed `cartridge.yaml`, `sbom.cdx.json`, `golden.yaml`."""
    expected_ports = {
        "model-mapper": "tanukura.vault.v1",
        "pr-proctor": "tanukura.sandbox.v1",
        "stream-steward": "tanukura.drift.v1",
    }
    for repo_name, required_port in expected_ports.items():
        repo = resolve_repo_path(repo_name)
        manifest = repo / "cartridge.yaml"
        sig = repo / "cartridge.sig"
        sbom = repo / "sbom.cdx.json"
        golden = repo / "evals" / "golden.yaml"
        assert manifest.is_file(), f"Missing {manifest}"
        assert sig.is_file(), f"Missing {sig}"
        assert sbom.is_file(), f"Missing {sbom}"
        assert golden.is_file(), f"Missing {golden}"

        m_text = manifest.read_text(encoding="utf-8")
        assert "AGPL-3.0-only" in m_text
        assert required_port in m_text
        sbom_json = json.loads(sbom.read_text(encoding="utf-8"))
        assert sbom_json.get("bomFormat") == "CycloneDX"

        ver = run_cli(["bento", "cartridge", "verify", str(repo), "--json"], env=isolated_env.env)
        assert ver.returncode == 0, f"{repo_name} verify failed: {ver.stderr}"
        ver_data = json.loads(ver.stdout)
        assert ver_data["trust_level"] in ("VERIFIED_PUBLISHER", "LOCAL_DEVELOPER_SIGNED")


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-04")
def test_wd04_tampered_manifest_and_revoked_crl_blocked(isolated_env: IsolatedBentoEnv) -> None:
    """WD-04: Tampered `cartridge.yaml` (`MANIFEST_MODIFIED`) and CRL-revoked manifest (`-32024`) are blocked."""
    src_repo = resolve_repo_path("model-mapper")
    copy_dir = isolated_env.workspace / "tampered_mm"
    copy_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_repo / "cartridge.yaml", copy_dir / "cartridge.yaml")
    shutil.copy2(src_repo / "cartridge.sig", copy_dir / "cartridge.sig")

    orig_bytes = (copy_dir / "cartridge.yaml").read_bytes()
    (copy_dir / "cartridge.yaml").write_bytes(
        orig_bytes + b"\n# tampered domain\nnetwork_egress_domains:\n  - evil.example\n"
    )
    bad = run_cli(["bento", "cartridge", "verify", str(copy_dir), "--json"], env=isolated_env.env)
    _assert_cli_domain_failure(
        bad,
        label="WD-04 tampered manifest",
        required_any_tokens=("MANIFEST_MODIFIED", "UNTRUSTED"),
    )

    crl_file = isolated_env.tmp_dir / "crl.json"
    digest = hashlib.sha256(orig_bytes).hexdigest()
    crl_file.write_text(json.dumps({"revoked_digests": [digest]}), encoding="utf-8")
    (copy_dir / "cartridge.yaml").write_bytes(orig_bytes)
    rev = run_cli(
        ["bento", "cartridge", "verify", str(copy_dir), "--crl", str(crl_file), "--json"],
        env=isolated_env.env,
    )
    _assert_cli_domain_failure(
        rev,
        label="WD-04 CRL-revoked manifest",
        required_any_tokens=("CARTRIDGE_REVOKED", "-32024"),
    )


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-04")
def test_wd04_flagship_native_wire_v1_handshakes_and_import_boundaries(
    isolated_env: IsolatedBentoEnv,
    wire_client: Any,
) -> None:
    """WD-04: All 3 flagship cartridges complete native `tanukura-wire/v1` handshake & pass `import-linter`."""
    flagships = (
        ("model-mapper", "model_mapper.wire_worker", "tanukura.vault.v1"),
        ("pr-proctor", "pr_proctor.wire_worker", "tanukura.sandbox.v1"),
        ("stream-steward", "stream_steward.wire_worker", "tanukura.drift.v1"),
    )
    for repo_name, worker_mod, expected_cap in flagships:
        py_exe = repo_python_executable(repo_name)
        client = wire_client.spawn([str(py_exe), "-m", worker_mod], env=isolated_env.env)
        init = client.handshake(cartridge_id=repo_name)
        assert init["selected_wire_version"] == "1.0"
        assert expected_cap in init["provided_capabilities"]
        client.close()

        repo_dir = resolve_repo_path(repo_name)
        if (repo_dir / ".importlinter").is_file() or (repo_dir / "pyproject.toml").is_file():
            lint_res = run_cli(["python", "-m", "importlinter.cli", "lint"], repo=repo_name, cwd=repo_dir, env=isolated_env.env)
            assert lint_res.returncode == 0, f"{repo_name} import-linter failed:\n{lint_res.stdout}\n{lint_res.stderr}"


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-04")
def test_wd04_auto_yield_preempts_under_250ms_and_writes_atomic_ckpt_zst(
    isolated_env: IsolatedBentoEnv,
    wire_client: Any,
) -> None:
    """WD-04: `bento.rpc.cancel(AUTO_YIELD_PREEMPT)` preempts flagship worker in `< 250ms` & writes `.ckpt.zst`."""
    data_dir = isolated_env.bento_home / "cartridges" / "pr-proctor" / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    env = dict(isolated_env.env)
    env["CARTRIDGE_DATA_DIR"] = str(data_dir)

    py_exe = repo_python_executable("pr-proctor")
    client = wire_client.spawn([str(py_exe), "-m", "pr_proctor.wire_worker"], env=env)
    client.handshake(cartridge_id="pr-proctor")

    job_id = "job_wd04_preempt"
    req_id = client.send_request("sandbox.verify_patch", {"job_id": job_id, "steps": 100, "step_ms": 20}, wait=False)
    time.sleep(0.05)

    t0 = time.perf_counter()
    client.cancel(req_id, reason="AUTO_YIELD_PREEMPT")
    resp = client.wait_response(req_id, timeout=2.0)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 250.0, f"Auto-Yield took {elapsed_ms:.1f}ms (>= 250ms SLA)"
    assert "result" in resp or "error" in resp

    ckpt = data_dir / "checkpoints" / f"{job_id}.ckpt.zst"
    assert ckpt.is_file() and ckpt.stat().st_size > 0
    assert list((data_dir / "checkpoints").glob("*.tmp")) == []


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-04")
def test_wd04_auto_yield_resumes_bit_identically_on_cluster_idle(
    isolated_env: IsolatedBentoEnv,
    wire_client: Any,
) -> None:
    """WD-04: Preempted + resumed flagship jobs produce bit-identical `output_sha256` across all 3 flagships."""
    flagships = (
        ("model-mapper", "model_mapper.wire_worker", "vault.verify_weight"),
        ("pr-proctor", "pr_proctor.wire_worker", "sandbox.verify_patch"),
        ("stream-steward", "stream_steward.wire_worker", "drift.scan_upstream"),
    )
    for repo_name, worker_mod, method in flagships:
        data_dir = isolated_env.bento_home / "cartridges" / repo_name / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        env = dict(isolated_env.env)
        env["CARTRIDGE_DATA_DIR"] = str(data_dir)
        py_exe = repo_python_executable(repo_name)
        client = wire_client.spawn([str(py_exe), "-m", worker_mod], env=env)
        client.handshake(cartridge_id=repo_name)

        baseline = client.send_request(method, {"job_id": f"{repo_name}_base", "seed": 42, "steps": 20, "step_ms": 5})
        baseline_sha = baseline["result"]["output_sha256"]

        job_id = f"{repo_name}_yield"
        req_id = client.send_request(method, {"job_id": job_id, "seed": 42, "steps": 20, "step_ms": 15}, wait=False)
        time.sleep(0.05)
        client.cancel(req_id, reason="AUTO_YIELD_PREEMPT")
        _ = client.wait_response(req_id, timeout=2.0)

        resumed = client.send_request(method, {"job_id": job_id, "seed": 42, "resume": True, "steps": 20, "step_ms": 5})
        assert resumed["result"]["output_sha256"] == baseline_sha
        assert resumed["result"]["yielded_count"] >= 1
        client.close()


@pytest.mark.e2e_tier1
@pytest.mark.wave_d
@pytest.mark.feature("WD-04")
def test_wd04_flagship_snap_off_parity_and_14_of_14_conform(isolated_env: IsolatedBentoEnv) -> None:
    """WD-04: All 3 flagship cartridges pass `14/14` `bento conform` and `--snap-off` optional-dep parity."""
    for repo_name in ("model-mapper", "pr-proctor", "stream-steward"):
        repo = resolve_repo_path(repo_name)
        conform_res = run_cli(["bento", "conform", str(repo), "--json"], env=isolated_env.env, timeout=60.0)
        assert conform_res.returncode == 0, f"{repo_name} conform failed: {conform_res.stderr}"
        checks = json.loads(conform_res.stdout).get("checks", [])
        assert len(checks) >= 14 and all(c.get("passed") or c.get("status") == "PASS" for c in checks)

        snap_res = run_cli(["python", "-m", repo_name.replace("-", "_"), "--snap-off", "--help"], repo=repo_name, env=isolated_env.env)
        assert snap_res.returncode == 0, f"{repo_name} --snap-off failed: {snap_res.stderr}"
