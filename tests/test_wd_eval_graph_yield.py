"""Wave D: `bento eval --certify`, `bento graph --check`, checkpointed Auto-Yield."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
import zstandard
from typer.testing import CliRunner

from tanukura_bento.autoyield import (
    YIELD_SLO_MS,
    CheckpointedJob,
    CheckpointStore,
    StageContext,
    YieldController,
    load_checkpoint_file,
    state_digest,
)
from tanukura_bento.cli import app
from tanukura_bento.conform import scaffold_reference_cartridge
from tanukura_bento.evaluation import (
    check_model_drift,
    kl_divergence,
    load_suite,
    percentile,
    run_eval,
    wilson_lower_bound,
)
from tanukura_bento.evaluation.harness import CaseResult, _json_path
from tanukura_bento.graph import build_graph
from tanukura_bento.policy.cel_engine import _load_cipher_crest_engine

# ----- Wilson / statistics -------------------------------------------------------------------------


def test_wilson_known_values() -> None:
    assert wilson_lower_bound(0, 0) == 0.0
    assert wilson_lower_bound(0, 30) == pytest.approx(0.0, abs=1e-9)
    assert wilson_lower_bound(30, 30) == pytest.approx(0.8865, abs=5e-4)
    assert wilson_lower_bound(27, 30) == pytest.approx(0.7438, abs=1e-3)
    assert wilson_lower_bound(100, 100) == pytest.approx(0.9630, abs=5e-4)
    with pytest.raises(ValueError):
        wilson_lower_bound(5, 4)


def test_wilson_spec_consequence_perfect_runs_need_n_ge_35() -> None:
    """Playbook 04 sets N>=30 AND a 0.90 lower bound; a perfect 30/30 only reaches 0.887, so N>=35 is the real floor."""
    assert wilson_lower_bound(30, 30) < 0.90
    assert wilson_lower_bound(34, 34) < 0.90 <= wilson_lower_bound(35, 35)


def test_percentile_nearest_rank() -> None:
    assert percentile([], 95) == 0.0
    assert percentile([5, 1, 3, 2, 4], 50) == 3
    assert percentile(list(map(float, range(1, 101))), 95) == 95.0
    assert percentile(list(map(float, range(1, 101))), 99) == 99.0


def test_json_path_subset() -> None:
    doc = {"verdict": "BLOCK", "findings": [{"rule_id": "A"}, {"rule_id": "SEC-CORS-001"}]}
    assert _json_path(doc, "$.verdict") == ["BLOCK"]
    assert _json_path(doc, "$.findings[*].rule_id") == ["A", "SEC-CORS-001"]
    assert _json_path(doc, "$.findings[1].rule_id") == ["SEC-CORS-001"]
    assert _json_path(doc, "$.missing.deep") == []
    with pytest.raises(ValueError):
        _json_path(doc, "verdict")


def test_flaky_property() -> None:
    assert CaseResult("a", True, 30, 29).flaky and not CaseResult("a", True, 30, 30).flaky and not CaseResult("a", True, 30, 0).flaky


def test_model_drift_canary() -> None:
    base = [{"a": 0.7, "b": 0.3}, {"x": 0.5, "y": 0.5}]
    assert kl_divergence({"a": 1.0}, {"a": 1.0}) == pytest.approx(0.0, abs=1e-9)
    assert check_model_drift(base, [dict(b) for b in base])["ok"] is True
    drifted = check_model_drift(base, [{"a": 0.2, "b": 0.8}, {"x": 0.5, "y": 0.5}])
    assert drifted["ok"] is False and drifted["drift"] == "MODEL_PROVIDER_SILENT_DRIFT" and drifted["max_kl"] > 0.05
    with pytest.raises(ValueError):
        check_model_drift(base, base[:1])


# ----- eval harness against a real worker ---------------------------------------------------------

SUITE = """apiVersion: tanukura.dev/v1
kind: GoldenEvalSuite
metadata:
  cartridge_id: reference-worker
methodology:
  deterministic_cases:
    trials_per_case: 1
  stochastic_llm_cases:
    trials_per_case: {trials}
    min_wilson_lower_bound: 0.90
    max_flake_rate: 0.03
slos:
  max_p95_latency_ms: 4500
  max_p99_latency_ms: 7000
  require_snap_off_parity: true
cases:
  - id: ping-healthy
    stochastic: true
    input:
      operation: bento.worker.ping
    assertions:
      - type: json_path_equals
        path: "$.status"
        expected: HEALTHY
  - id: declared-op
    stochastic: false
    input:
      operation: tanukura.vault.v1/verify_weight
      params:
        artifact_uri: "x"
    assertions:
      - type: json_path_equals
        path: "$.ok"
        expected: true
"""


@pytest.fixture(scope="module")
def keypair() -> dict:
    return _load_cipher_crest_engine().generate_ed25519_keypair()


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(tmp_path_factory.mktemp("bento_home")))


def test_suite_loader_parses_nested_yaml(tmp_path: Path) -> None:
    f = tmp_path / "golden.yaml"
    f.write_text(SUITE.format(trials=40), encoding="utf-8")
    suite = load_suite(f)
    assert suite["cases"][0]["assertions"][0]["expected"] == "HEALTHY"
    assert suite["cases"][1]["input"]["params"] == {"artifact_uri": "x"}
    (tmp_path / "bad.yaml").write_text("kind: Other\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_suite(tmp_path / "bad.yaml")


def test_eval_certifies_healthy_worker_with_enough_trials(tmp_path: Path, keypair: dict) -> None:
    d = scaffold_reference_cartridge(tmp_path / "c", keypair=keypair)
    (tmp_path / "golden.yaml").write_text(SUITE.format(trials=40), encoding="utf-8")
    rep = run_eval(d, suite_path=tmp_path / "golden.yaml", certify=True)
    assert rep.certified, rep.gates
    assert {"min_trials", "wilson_lower_bound", "flake_rate", "latency_slo", "snap_off_parity"} <= set(rep.gates)
    assert rep.cases[0].trials == 40 and rep.cases[0].passes == 40 and rep.cases[0].wilson_lower >= 0.90


def test_eval_30_trials_cannot_certify_a_perfect_worker(tmp_path: Path, keypair: dict) -> None:
    d = scaffold_reference_cartridge(tmp_path / "c", keypair=keypair)
    (tmp_path / "golden.yaml").write_text(SUITE.format(trials=30), encoding="utf-8")
    rep = run_eval(d, suite_path=tmp_path / "golden.yaml", certify=True)
    assert rep.gates["min_trials"]["ok"] and not rep.gates["wilson_lower_bound"]["ok"] and not rep.certified


def test_eval_rejects_too_few_trials(tmp_path: Path, keypair: dict) -> None:
    d = scaffold_reference_cartridge(tmp_path / "c", keypair=keypair)
    (tmp_path / "golden.yaml").write_text(SUITE.format(trials=40), encoding="utf-8")
    rep = run_eval(d, suite_path=tmp_path / "golden.yaml", certify=True, trials=10)
    assert not rep.gates["min_trials"]["ok"] and not rep.certified


def test_eval_failing_assertion_blocks_certification(tmp_path: Path, keypair: dict) -> None:
    d = scaffold_reference_cartridge(tmp_path / "c", keypair=keypair)
    (tmp_path / "golden.yaml").write_text(SUITE.format(trials=40).replace("expected: HEALTHY", "expected: BROKEN"), encoding="utf-8")
    rep = run_eval(d, suite_path=tmp_path / "golden.yaml", certify=True)
    assert rep.cases[0].passes == 0 and not rep.gates["wilson_lower_bound"]["ok"] and not rep.certified


def test_eval_uncertified_run_reports_without_gates(tmp_path: Path, keypair: dict) -> None:
    d = scaffold_reference_cartridge(tmp_path / "c", keypair=keypair)
    (tmp_path / "golden.yaml").write_text(SUITE.format(trials=40), encoding="utf-8")
    rep = run_eval(d, suite_path=tmp_path / "golden.yaml", certify=False, trials=3)
    assert rep.gates == {} and rep.certified is False and rep.cases[0].trials == 3


def test_eval_cli_certify_exit_codes(tmp_path: Path, keypair: dict) -> None:
    d = scaffold_reference_cartridge(tmp_path / "c", keypair=keypair)
    good, bad = tmp_path / "good.yaml", tmp_path / "bad.yaml"
    good.write_text(SUITE.format(trials=40), encoding="utf-8")
    bad.write_text(SUITE.format(trials=40).replace("expected: HEALTHY", "expected: BROKEN"), encoding="utf-8")
    runner = CliRunner()
    assert runner.invoke(app, ["eval", str(d), "--suite", str(good), "--certify"]).exit_code == 0
    assert runner.invoke(app, ["eval", str(d), "--suite", str(bad), "--certify"]).exit_code == 1


# ----- graph ------------------------------------------------------------------------------------


def _proj(root: Path, name: str, version: str, deps: list[str]) -> None:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    body = "\n".join(f'    "{x}",' for x in deps)
    (d / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "{version}"\nlicense = {{ text = "MIT" }}\ndependencies = [\n{body}\n]\n', encoding="utf-8")


def test_graph_ok_when_pins_within_one_minor(tmp_path: Path) -> None:
    _proj(tmp_path, "repo-a", "1.0.0", ["pydantic>=2.9.0", "tanukura-tui>=0.1.0"])
    _proj(tmp_path, "repo-b", "1.0.0", ["pydantic>=2.10.1"])
    g = build_graph(tmp_path)
    assert g["ok"] and not g["skews"] and set(g["projects"]) == {"repo-a", "repo-b"}


def test_graph_minor_skew_and_major_skew(tmp_path: Path) -> None:
    _proj(tmp_path, "repo-a", "1.0.0", ["pydantic>=2.9.0", "pydantic-ai-slim>=1.0.0"])
    _proj(tmp_path, "repo-b", "1.0.0", ["pydantic>=2.12.0", "pydantic-ai-slim>=2.0.0"])
    g = build_graph(tmp_path)
    codes = {s["package"]: s["code"] for s in g["skews"]}
    assert codes == {"pydantic": "SKEW_ERR_MINOR", "pydantic-ai-slim": "SKEW_ERR_MAJOR"} and not g["ok"]


def test_graph_tracks_workspace_internal_packages_and_ignores_venvs(tmp_path: Path) -> None:
    _proj(tmp_path, "lib", "3.4.0", [])
    _proj(tmp_path, "app1", "1.0.0", ["lib>=3.0.0"])
    _proj(tmp_path, "app2", "1.0.0", ["lib>=3.4.0"])
    _proj(tmp_path / "app1" / ".venv" / "x", "ghost", "9.9.9", ["lib>=1.0.0"])
    g = build_graph(tmp_path)
    assert "ghost" not in g["projects"] and g["skews"][0]["package"] == "lib"


def test_graph_cli_check_and_output(tmp_path: Path) -> None:
    _proj(tmp_path, "a", "1.0.0", ["pydantic>=2.0.0"])
    _proj(tmp_path, "b", "1.0.0", ["pydantic>=2.9.0"])
    out = tmp_path / "PLATFORM_DEPENDENCY_GRAPH.json"
    runner = CliRunner()
    res = runner.invoke(app, ["graph", str(tmp_path), "--check", "--out", str(out)])
    assert res.exit_code == 1 and json.loads(out.read_text(encoding="utf-8"))["skews"][0]["code"] == "SKEW_ERR_MINOR"
    assert runner.invoke(app, ["graph", str(tmp_path)]).exit_code == 0  # report-only without --check


# ----- Auto-Yield -------------------------------------------------------------------------------


def _stages(n: int, sleep_s: float = 0.02):
    def make(i: int):
        def stage(state: dict, ctx: StageContext) -> dict:
            time.sleep(sleep_s)
            state.setdefault("done", []).append(i)
            state["acc"] = state.get("acc", 0) + (i + 1) * 7
            return state

        return stage

    return [make(i) for i in range(n)]


def test_job_runs_to_completion_and_clears_checkpoint(tmp_path: Path) -> None:
    store = CheckpointStore(tmp_path)
    out = CheckpointedJob("j1", _stages(5), store).run(YieldController())
    assert out.completed and out.state["done"] == [0, 1, 2, 3, 4] and out.digest == state_digest(out.state)
    assert store.load("j1") is None


def test_preempt_yields_within_slo_then_resumes_bit_identical(tmp_path: Path) -> None:
    reference = CheckpointedJob("ref", _stages(10), CheckpointStore(tmp_path / "r")).run(YieldController())
    store, ctl = CheckpointStore(tmp_path / "s"), YieldController()
    job = CheckpointedJob("j2", _stages(10), store)
    threading.Timer(0.07, ctl.signal_busy).start()
    first = job.run(ctl)
    assert not first.completed and "yielded" in first.events
    assert first.yield_latency_ms is not None and first.yield_latency_ms <= YIELD_SLO_MS
    saved = store.load("j2")
    assert saved is not None and saved["stage"] == first.stage and 0 < first.stage < 10
    assert job.run(ctl).completed is False  # still busy: yields again immediately, no lost progress
    ctl.signal_idle()
    resumed = job.run(ctl)
    assert resumed.completed and resumed.resumed_from_stage == first.stage
    assert resumed.state["done"] == list(range(10))  # zero lost and zero duplicated stages
    assert resumed.digest == reference.digest  # bit-identical final output


def test_mid_stage_partial_progress_is_resumed(tmp_path: Path) -> None:
    # the stage persists its running total inside `partial` so a preemption never loses or double-counts work
    def stage(state: dict, ctx: StageContext) -> dict:
        part = ctx.partial or {"i": 0, "total": 0}
        i, total = part["i"], part["total"]
        while i < 300:
            total += i
            i += 1
            time.sleep(0.0005)
            ctx.checkpoint_point(partial={"i": i, "total": total})
        return {**state, "total": total}

    store, ctl = CheckpointStore(tmp_path), YieldController()
    job = CheckpointedJob("j3", [stage], store)
    threading.Timer(0.03, ctl.signal_busy).start()
    first = job.run(ctl)
    assert not first.completed and first.yield_latency_ms <= YIELD_SLO_MS
    mid = store.load("j3")["partial"]
    assert 0 < mid["i"] < 300
    ctl.signal_idle()
    done = job.run(ctl)
    assert done.completed and done.state["total"] == sum(range(300))


def test_corrupt_or_tampered_checkpoint_is_ignored(tmp_path: Path) -> None:
    store = CheckpointStore(tmp_path)
    store.save("j4", stage=3, state={"done": [0, 1, 2]})
    p = store.path("j4")
    assert p.name == "j4.ckpt.zst"  # Playbook 08 §7 mandates the zstd name
    doc = load_checkpoint_file(p)  # decode the zstd frame
    doc["stage"] = 9  # tamper without fixing sha256
    p.write_bytes(zstandard.ZstdCompressor().compress(json.dumps(doc).encode("utf-8")))
    assert store.load("j4") is None
    p.write_text("{not json", encoding="utf-8")
    assert store.load("j4") is None
    out = CheckpointedJob("j4", _stages(3, 0.0), store).run(YieldController())
    assert out.completed and out.resumed_from_stage is None and out.state["done"] == [0, 1, 2]


def test_controller_event_mapping() -> None:
    ctl = YieldController()
    ctl.handle_event("cluster.busy.v1")
    assert ctl.should_yield() and ctl.busy_since is not None
    ctl.handle_event("something.else")
    assert ctl.should_yield()
    ctl.handle_event("cluster.idle")
    assert not ctl.should_yield() and ctl.wait_idle(0.1)
