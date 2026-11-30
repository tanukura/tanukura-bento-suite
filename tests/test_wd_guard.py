# bento-guard: ignore-file  (fixtures intentionally build secret-shaped strings at runtime)
"""Wave D: `bento guard` 4-layer scanner."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tanukura_bento.cli import app
from tanukura_bento.guard import (
    GuardPolicy,
    load_guard_policy,
    scan_diff,
    scan_files,
    scan_history,
    scan_spec,
    scan_tree,
    shannon_entropy,
    stem,
)
from tanukura_bento.guard.policy import ConceptCluster

TOKEN = "gh" + "p_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
HOME_WIN = "C:" + "\\Users\\" + "alice" + "\\project"


def _codes(report) -> set[str]:
    return {f.code for f in report.findings}


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.invalid")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    return tmp_path


def test_layer1_restricted_forbidden_and_breadcrumb(tmp_path: Path) -> None:
    _write(tmp_path, "playbooks/00.md", "x")
    _write(tmp_path, "src/.env", "A=1")
    _write(tmp_path, "keys/server.pem", "x")
    _write(tmp_path, ".gitignore", "build/\nplaybooks/\n")
    pol = GuardPolicy(restricted_paths=["playbooks/**", "big-brain-concepts/**"])
    rep = scan_files(tmp_path, ["playbooks/00.md", "src/.env", "keys/server.pem", ".gitignore"], pol)
    assert {"GUARD_ERR_ZONE0_PATH_STAGED", "GUARD_ERR_FORBIDDEN_FILE", "GUARD_ERR_FORBIDDEN_EXTENSION",
            "GUARD_ERR_GITIGNORE_BREADCRUMB"} <= _codes(rep)


def test_layer2_secrets_paths_ips_entropy(tmp_path: Path) -> None:
    _write(tmp_path, "a.py", f'TOKEN = "{TOKEN}"\n')
    _write(tmp_path, "b.md", f"see {HOME_WIN}\nnode at 10.1.2.3\nand 192.168.1.9\n")
    _write(tmp_path, "c.txt", "blob = Zx9Qw3Er7Ty1Ui5Op8As2Df6Gh4Jk0Lm\n")
    rep = scan_files(tmp_path, ["a.py", "b.md", "c.txt"], GuardPolicy())
    by_file = {f.path: f.code for f in rep.findings}
    assert by_file["a.py"] == "GUARD_ERR_SECRET_DETECTED"
    assert by_file["b.md"] == "GUARD_ERR_WORKSTATION_PATH_LEAK"
    assert by_file["c.txt"] == "GUARD_ERR_SECRET_DETECTED"
    assert sum(f.path == "b.md" for f in rep.findings) >= 3  # windows path + two private IPs


def test_layer2_never_prints_secret_values(tmp_path: Path) -> None:
    _write(tmp_path, "a.py", f'TOKEN = "{TOKEN}"\n')
    rep = scan_files(tmp_path, ["a.py"], GuardPolicy())
    blob = json.dumps(rep.to_dict())
    assert TOKEN not in blob and TOKEN[:12] not in blob


def test_layer2_placeholders_and_rfc5737_are_clean(tmp_path: Path) -> None:
    _write(tmp_path, "ok.md", "path C:\\Users\\<user>\\x, ~/proj, %USERPROFILE%\\x, /home/user/x, ip 192.0.2.149,\n"
                              "198.51.100.7 203.0.113.9, sha " + "0" * 64 + "\nlong_identifier_NameWithNoDigits_ABCDEFGHIJKLMNOP\n")
    assert scan_files(tmp_path, ["ok.md"], GuardPolicy()).ok


def test_entropy_and_stemmer() -> None:
    assert shannon_entropy("aaaa") == 0.0
    assert shannon_entropy("abcd") == pytest.approx(2.0)
    assert stem("upselling") == stem("upsell") == "upsell"
    assert stem("moats") == "moat"


def test_layer3_denylist_exact_stem_and_multiword(tmp_path: Path) -> None:
    _write(tmp_path, "a.py", "# we are upselling to big accounts\n")
    _write(tmp_path, "b.py", "# the enterprise upsell path\n")
    _write(tmp_path, "c.py", "# nothing here\n")
    pol = GuardPolicy(denylist_terms=["upsell", "enterprise upsell"])
    rep = scan_files(tmp_path, ["a.py", "b.py", "c.py"], pol)
    hit = {f.path for f in rep.findings if f.code == "GUARD_ERR_LEXICAL_DENYLIST"}
    assert hit == {"a.py", "b.py"}


def test_layer3_private_denylist_file(tmp_path: Path) -> None:
    _write(tmp_path, "deny.txt", "# comment\nproject falcon\n")
    _write(tmp_path, "a.py", "# Project Falcon launches\n")
    pol = GuardPolicy(private_denylist_file="deny.txt")
    assert "GUARD_ERR_LEXICAL_DENYLIST" in _codes(scan_files(tmp_path, ["a.py"], pol, policy_dir=tmp_path))


def test_layer3_concept_cluster_threshold(tmp_path: Path) -> None:
    pol = GuardPolicy(concept_clusters=[ConceptCluster(name="moat", stems=["moat", "pricing", "enterprise"])])
    _write(tmp_path, "full.md", "our enterprise moat depends on pricing tiers\n")
    _write(tmp_path, "part.md", "enterprise moat only\n")
    rep = scan_files(tmp_path, ["full.md", "part.md"], pol)
    warn = [f for f in rep.findings if f.code == "GUARD_WARN_SEMANTIC_PARAPHRASE"]
    assert [f.path for f in warn] == ["full.md"] and warn[0].severity == "warn"
    assert rep.ok and rep.warnings  # warnings need human sign-off but are not hard errors


def test_layer4_dead_stub_detection(tmp_path: Path) -> None:
    _write(tmp_path, "pkg/a.py",
           "def orphan_helper():\n    return 1\n\n\ndef used_helper():\n    return 2\n\n\n"
           "# public-api: https://example.invalid/rfc/1\ndef documented_public():\n    return 3\n\n\n"
           "def _private():\n    return 4\n\n\nclass Dead:\n    pass\n")
    _write(tmp_path, "pkg/b.py", "from pkg.a import used_helper\n\nused_helper()\n")
    rep = scan_files(tmp_path, ["pkg/a.py", "pkg/b.py"], GuardPolicy(), ast_layer=True)
    flagged = {f.message.split("'")[1] for f in rep.findings if f.code == "GUARD_ERR_UNREFERENCED_STUB"}
    assert flagged == {"orphan_helper", "Dead"}


def test_layer4_off_by_default(tmp_path: Path) -> None:
    _write(tmp_path, "a.py", "def orphan_helper():\n    return 1\n")
    assert scan_files(tmp_path, ["a.py"], GuardPolicy()).ok


def test_exclude_and_ignore_marker(tmp_path: Path) -> None:
    _write(tmp_path, "node_modules/x.js", f"{TOKEN}\n")
    _write(tmp_path, "fixture.py", f"# bento-guard: ignore-file\nT = '{TOKEN}'\n")
    assert scan_files(tmp_path, ["node_modules/x.js", "fixture.py"], GuardPolicy()).ok


def test_scan_diff_only_added_lines(repo: Path) -> None:
    _write(repo, "a.py", f'OLD = "{TOKEN}"\n')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    _write(repo, "a.py", f'OLD = "{TOKEN}"\nNEW = 1\n')
    _git(repo, "add", "-A")
    assert scan_diff(repo, GuardPolicy()).ok  # pre-existing leak is not an added line
    _write(repo, "b.py", f'LEAK = "{TOKEN}"\n')
    _git(repo, "add", "-A")
    rep = scan_diff(repo, GuardPolicy())
    assert not rep.ok and {f.path for f in rep.errors} == {"b.py"}


def test_scan_history_finds_removed_leak(repo: Path) -> None:
    _write(repo, "a.py", f'T = "{TOKEN}"\n')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "leak")
    _write(repo, "a.py", "T = None\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "fix")
    assert scan_tree(repo, GuardPolicy()).ok  # working tree is clean...
    rep = scan_history(repo, GuardPolicy())  # ...but history is not
    assert not rep.ok and ":a.py" in rep.errors[0].path


def test_scan_spec_schema_and_content(tmp_path: Path) -> None:
    pol = GuardPolicy(restricted_paths=["playbooks/**"], denylist_terms=["upsell"])
    ok = {"files": [{"path": "src/x.py", "signatures": ["def f(a: int) -> int"], "docstrings": ["Add one."], "tests": ["f(1) == 2"]}]}
    assert scan_spec(ok, pol).ok
    prose = {"files": [], "rationale": "free form strategy prose"}
    assert "GUARD_ERR_SPEC_SCHEMA" in _codes(scan_spec(prose, pol))
    leaky = {"files": [{"path": "playbooks/x.md", "docstrings": ["push the upsell tier"]}]}
    assert {"GUARD_ERR_ZONE0_PATH_STAGED", "GUARD_ERR_LEXICAL_DENYLIST"} <= _codes(scan_spec(leaky, pol))
    f = tmp_path / "spec.json"
    f.write_text(json.dumps(ok), encoding="utf-8")
    assert scan_spec(f, pol).ok


def test_policy_loader_nested_yaml(tmp_path: Path) -> None:
    p = tmp_path / "bento-guard.yaml"
    p.write_text(
        "apiVersion: tanukura.dev/v1\nkind: OutputGuardPolicy\nzones:\n  restricted_paths:\n    - \"playbooks/**\"\n"
        "git_hygiene:\n  shannon_entropy_threshold: 4.5\nlexical_and_semantic_rules:\n  enable_stemming: false\n"
        "  concept_cluster_threshold: 0.8\nstructural_ast_rules:\n  forbid_unreferenced_stubs: false\n",
        encoding="utf-8",
    )
    pol = load_guard_policy(p)
    assert pol.restricted_paths == ["playbooks/**"] and pol.shannon_entropy_threshold == 4.5
    assert pol.enable_stemming is False and pol.concept_cluster_threshold == 0.8 and not pol.forbid_unreferenced_stubs
    assert load_guard_policy(None).shannon_entropy_threshold == 4.3


def test_cli_exit_codes(tmp_path: Path) -> None:
    runner = CliRunner()
    _write(tmp_path, "clean/a.py", "x = 1\n")
    assert runner.invoke(app, ["guard", "scan-all", str(tmp_path / "clean")]).exit_code == 0
    _write(tmp_path, "dirty/a.py", f'T = "{TOKEN}"\n')
    res = runner.invoke(app, ["guard", "scan-all", str(tmp_path / "dirty"), "--json"])
    assert res.exit_code == 1
    doc = json.loads(res.stdout)
    assert doc["ok"] is False and doc["findings"][0]["code"] == "GUARD_ERR_SECRET_DETECTED"


def test_cli_warning_signoff_exit_code(tmp_path: Path) -> None:
    runner = CliRunner()
    pol = tmp_path / "p.json"
    pol.write_text(json.dumps({"concept_clusters": [{"name": "c", "stems": ["alpha", "bravo"]}]}), encoding="utf-8")
    _write(tmp_path, "r/a.md", "alpha and bravo together\n")
    args = ["guard", "scan-all", str(tmp_path / "r"), "--policy", str(pol)]
    assert runner.invoke(app, args).exit_code == 2
    assert runner.invoke(app, [*args, "--accept-warnings"]).exit_code == 0


def test_cli_emits_signed_receipt(tmp_path: Path) -> None:
    from tanukura_bento.receipts.verify import verify_ledger

    runner = CliRunner()
    _write(tmp_path, "r/a.py", "x = 1\n")
    home = tmp_path / "home"
    res = runner.invoke(app, ["guard", "scan-all", str(tmp_path / "r"), "--receipt", str(home)])
    assert res.exit_code == 0
    assert verify_ledger(home / "receipts")["verified"] is True


def test_identifiers_slugs_and_ulid_ids_are_not_entropy_secrets(tmp_path: Path) -> None:
    _write(tmp_path, "a.py", "def test_wc04_merkle_batching_256_receipts_and_inclusion_proofs(): ...\n"
                             '# <img src="https://img.shields.io/badge/Design-Composable_Primitives-009688">\n'
                             'receipt = "rcpt_01JNV9K5A1B2C3D4E5F6G7H8J9"\n')
    assert scan_files(tmp_path, ["a.py"], GuardPolicy()).ok
    _write(tmp_path, "b.py", 'KEY = "Zx9Qw3Er7Ty1Ui5Op8As2Df6Gh4Jk0Lm"\n')  # genuinely random-looking
    assert not scan_files(tmp_path, ["b.py"], GuardPolicy()).ok


def test_public_artifacts_skip_entropy_but_not_real_secret_patterns(tmp_path: Path) -> None:
    _write(tmp_path, "cartridge.pub.jwk.json", '{"x": "Zx9Qw3Er7Ty1Ui5Op8As2Df6Gh4Jk0LmNb"}\n')
    _write(tmp_path, "cartridge.sig", '{"jws": "eyJhbGciOiJFZERTQSJ9.eyJhIjoxfQ.Zx9Qw3Er7Ty1Ui5Op8As2Df6Gh4Jk0LmNb"}\n')
    assert scan_files(tmp_path, ["cartridge.pub.jwk.json", "cartridge.sig"], GuardPolicy()).ok
    _write(tmp_path, "sbom.cdx.json", f'{{"note": "{TOKEN}"}}\n')
    assert not scan_files(tmp_path, ["sbom.cdx.json"], GuardPolicy()).ok  # token patterns still apply


def test_pem_header_alone_is_not_a_key_but_a_body_is(tmp_path: Path) -> None:
    header = "-----BEGIN RSA " + "PRIVATE KEY-----"
    footer = "-----END RSA " + "PRIVATE KEY-----"
    _write(tmp_path, "doc.py", f'NAME = "{header}"\n')
    assert scan_files(tmp_path, ["doc.py"], GuardPolicy()).ok
    _write(tmp_path, "key.txt", f"{header}\n" + "MIIEowIBAAKCAQEA" * 6 + f"\n{footer}\n")
    assert "GUARD_ERR_SECRET_DETECTED" in _codes(scan_files(tmp_path, ["key.txt"], GuardPolicy()))


def test_section_numbers_and_placeholder_paths_are_not_leaks(tmp_path: Path) -> None:
    _write(tmp_path, "d.md", "see ISO/IEC 29500-2 Sec 10.1.2.1 and C:\\Users\\...\\x and C:\\Users\\<you>\\x\n")
    assert scan_files(tmp_path, ["d.md"], GuardPolicy()).ok
    _write(tmp_path, "e.md", "host 10.1.2.1 is the db\n")
    assert not scan_files(tmp_path, ["e.md"], GuardPolicy()).ok


def test_inline_allow_marker_and_allow_paths(tmp_path: Path) -> None:
    _write(tmp_path, "t.py", f'FAKE = "{TOKEN}"  # bento-guard: allow\nREAL = "{TOKEN}"\n')
    rep = scan_files(tmp_path, ["t.py"], GuardPolicy())
    assert [f.line for f in rep.errors] == [2]
    _write(tmp_path, "fixtures/x.txt", f"{TOKEN}\n")
    assert scan_files(tmp_path, ["fixtures/x.txt"], GuardPolicy(allow_paths=["fixtures/*"])).ok