"""Wave D: `bento conform` C-01..C-14 against the reference cartridge plus mutation (negative) cases."""

from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tanukura_bento.cartridge.sign import sign_cartridge
from tanukura_bento.cli import app
from tanukura_bento.conform import CHECK_TITLES, run_conformance, scaffold_reference_cartridge
from tanukura_bento.conform import reference_worker as ref_mod
from tanukura_bento.policy.cel_engine import _load_cipher_crest_engine


@pytest.fixture(scope="module")
def keypair() -> dict:
    return _load_cipher_crest_engine().generate_ed25519_keypair()


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(tmp_path_factory.mktemp("bento_home")))


def make_variant(tmp: Path, keypair: dict, *, patches: list[tuple[str, str]] = (), manifest_patches: list[tuple[str, str]] = (), sbom: dict | None = None) -> Path:
    """Reference cartridge whose worker source is a patched copy (to inject a specific protocol violation)."""
    d = scaffold_reference_cartridge(tmp, keypair=keypair, sign=False)
    src = inspect.getsource(ref_mod)
    for old, new in patches:
        assert old in src, f"patch anchor missing: {old!r}"
        src = src.replace(old, new)
    (d / "worker.py").write_text(src, encoding="utf-8")
    mf = (d / "cartridge.yaml").read_text(encoding="utf-8").replace("    - -m\n    - tanukura_bento.conform.reference_worker", "    - worker.py")
    for old, new in manifest_patches:
        assert old in mf, f"manifest anchor missing: {old!r}"
        mf = mf.replace(old, new)
    (d / "cartridge.yaml").write_text(mf, encoding="utf-8")
    if sbom is not None:
        (d / "sbom.cdx.json").write_text(json.dumps(sbom), encoding="utf-8")
    sign_cartridge(d, keypair=keypair)
    return d


def _status(report, cid: str) -> str:
    return next(r.status for r in report.results if r.check_id == cid)


def test_reference_cartridge_is_fully_certified(tmp_path: Path, keypair: dict) -> None:
    d = scaffold_reference_cartridge(tmp_path / "ref", keypair=keypair)
    rep = run_conformance(d)
    assert [r.check_id for r in rep.results] == list(CHECK_TITLES)
    assert all(r.status == "PASS" for r in rep.results), [(r.check_id, r.detail) for r in rep.results if r.status != "PASS"]
    assert rep.certified is True


def test_unsigned_cartridge_fails_c02(tmp_path: Path) -> None:
    d = scaffold_reference_cartridge(tmp_path / "ref", sign=False)
    rep = run_conformance(d, only=["C-02"])
    assert _status(rep, "C-02") == "FAIL" and not rep.certified


def test_forbidden_license_in_sbom_fails_c02(tmp_path: Path, keypair: dict) -> None:
    bad = {"bomFormat": "CycloneDX", "specVersion": "1.5", "components": [
        {"name": "viral", "version": "1", "licenses": [{"license": {"id": "AGPL-3.0-only"}}]}]}
    rep = run_conformance(make_variant(tmp_path / "v", keypair, sbom=bad), only=["C-02"])
    assert _status(rep, "C-02") == "FAIL" and "viral" in rep.results[0].detail


def test_tampered_executable_fails_c02(tmp_path: Path, keypair: dict) -> None:
    d = make_variant(tmp_path / "v", keypair)
    (d / "worker.py").write_text((d / "worker.py").read_text(encoding="utf-8") + "\n# backdoor\n", encoding="utf-8")
    assert _status(run_conformance(d, only=["C-02"]), "C-02") == "FAIL"


def test_stdout_pollution_fails_c04(tmp_path: Path, keypair: dict) -> None:
    d = make_variant(tmp_path / "v", keypair, patches=[
        ("protocol_out, restore_fd = install_stdio_fd_isolation()", "protocol_out, restore_fd = sys.stdout.buffer, (lambda: None)")])
    assert _status(run_conformance(d, only=["C-04"]), "C-04") == "FAIL"


def test_ignoring_cancel_fails_c06(tmp_path: Path, keypair: dict) -> None:
    d = make_variant(tmp_path / "v", keypair, patches=[("                        ev.set()", "                        pass")])
    assert _status(run_conformance(d, only=["C-06"]), "C-06") == "FAIL"


def test_no_backpressure_fails_c07(tmp_path: Path, keypair: dict) -> None:
    d = make_variant(tmp_path / "v", keypair, patches=[('if inflight["n"] >= max_queue:', "if False:")])
    assert _status(run_conformance(d, only=["C-07"]), "C-07") == "FAIL"


def test_non_idempotent_state_fails_c14(tmp_path: Path, keypair: dict) -> None:
    d = make_variant(tmp_path / "v", keypair, patches=[("if existing is None:", "if True:")])
    assert _status(run_conformance(d, only=["C-14"]), "C-14") == "FAIL"


def test_surviving_poison_probe_fails_c13(tmp_path: Path, keypair: dict) -> None:
    d = make_variant(tmp_path / "v", keypair, patches=[("os._exit(139)", "pass")])
    assert _status(run_conformance(d, only=["C-13"]), "C-13") == "FAIL"


def test_capability_mismatch_fails_c03(tmp_path: Path, keypair: dict) -> None:
    d = make_variant(tmp_path / "v", keypair, patches=[("provided = [p.contract for p in manifest.capabilities.provides]", "provided = []")])
    assert _status(run_conformance(d, only=["C-03"]), "C-03") == "FAIL"


def test_unknown_method_returning_result_fails_c05(tmp_path: Path, keypair: dict) -> None:
    d = make_variant(tmp_path / "v", keypair, patches=[
        ("send(build_error_response(req_id, METHOD_NOT_FOUND, f\"unknown method {method!r}\"))",
         "send({\"jsonrpc\": \"2.0\", \"id\": req_id, \"result\": {\"echo\": method}})")])
    assert _status(run_conformance(d, only=["C-05"]), "C-05") == "FAIL"


def test_open_egress_fails_c08(tmp_path: Path, keypair: dict) -> None:
    d = make_variant(tmp_path / "v", keypair, manifest_patches=[("    mode: deny_all\n    domains: []", "    mode: allowlist\n    domains:\n      - \"*\"")])
    assert _status(run_conformance(d, only=["C-08"]), "C-08") == "FAIL"


def test_write_outside_data_dir_fails_c08(tmp_path: Path, keypair: dict) -> None:
    d = make_variant(tmp_path / "v", keypair, manifest_patches=[("    write:\n      - \"${CARTRIDGE_DATA_DIR}\"", "    write:\n      - \"/\"")])
    assert _status(run_conformance(d, only=["C-08"]), "C-08") == "FAIL"


def test_worker_without_probes_skips_and_never_certifies(tmp_path: Path, keypair: dict) -> None:
    d = make_variant(tmp_path / "v", keypair, patches=[("probes = os.environ.get(\"TANUKURA_CONFORM\") == \"1\"", "probes = False")])
    rep = run_conformance(d, only=["C-06", "C-07", "C-13", "C-14"])
    assert {r.status for r in rep.results} == {"SKIP"} and not rep.certified


def test_cli_self_test_and_strict_mode(tmp_path: Path, keypair: dict) -> None:
    runner = CliRunner()
    res = runner.invoke(app, ["conform", "--self-test", "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["certified"] is True
    skipping = make_variant(tmp_path / "s", keypair, patches=[("probes = os.environ.get(\"TANUKURA_CONFORM\") == \"1\"", "probes = False")])
    assert runner.invoke(app, ["conform", str(skipping), "--only", "C-06"]).exit_code == 0
    assert runner.invoke(app, ["conform", str(skipping), "--only", "C-06", "--strict"]).exit_code == 1
    broken = make_variant(tmp_path / "b", keypair, patches=[('if inflight["n"] >= max_queue:', "if False:")])
    assert runner.invoke(app, ["conform", str(broken), "--only", "C-07"]).exit_code == 1


def test_unlaunchable_entrypoint_fails_with_a_clear_reason(tmp_path: Path, keypair: dict) -> None:
    d = make_variant(tmp_path / "v", keypair, manifest_patches=[("    - worker.py", "    - definitely-not-a-binary-xyz")])
    rep = run_conformance(d, only=["C-03"])
    assert _status(rep, "C-03") == "FAIL" or rep.results[0].status == "FAIL"
    assert "cannot launch entrypoint" in rep.results[0].detail or "tanukura-wire/v1" in rep.results[0].detail
