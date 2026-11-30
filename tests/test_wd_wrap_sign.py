"""Wave D: `bento wrap`, cartridge signing / approval, host permission gate."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tanukura_bento.cartridge import (
    approve_manifest,
    executable_merkle_root,
    sign_cartridge,
    verify_supply_chain,
)
from tanukura_bento.cartridge.permissions import egress_allowed, fs_allowed
from tanukura_bento.cli import app
from tanukura_bento.conform.scaffold import scaffold_reference_cartridge
from tanukura_bento.policy.cel_engine import _load_cipher_crest_engine
from tanukura_bento.wrap import wrap_cli, wrap_mcp, wrap_openapi
from tanukura_spec.manifest import CartridgeManifest


@pytest.fixture(autouse=True)
def _isolated_bento_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(tmp_path_factory.mktemp("bento_home")))


@pytest.fixture(scope="module")
def keypair() -> dict:
    return _load_cipher_crest_engine().generate_ed25519_keypair()


def _manifest(d: Path) -> CartridgeManifest:
    return CartridgeManifest.from_yaml((d / "cartridge.yaml").read_text(encoding="utf-8"))


def test_wrap_mcp_is_default_quarantined_and_deny_all(tmp_path: Path) -> None:
    res = wrap_mcp("Jira MCP", "npx -y @corp/jira-mcp", tmp_path)
    d = Path(res["cartridge_dir"])
    m = _manifest(d)
    assert m.metadata.id == "jira-mcp" and m.lifecycle.status == "quarantined_draft"
    assert m.runtime.entrypoint == ["npx", "-y", "@corp/jira-mcp"]
    assert m.permissions.network_egress.mode == "deny_all" and not m.permissions.secrets
    assert (d / "evals" / "golden.yaml").is_file() and not (d / "cartridge.sig").exists()


def test_wrap_mcp_egress_allowlist(tmp_path: Path) -> None:
    d = Path(wrap_mcp("x", "tool", tmp_path, egress=["api.corp.internal"])["cartridge_dir"])
    pol = _manifest(d).permissions.network_egress
    assert pol.mode == "allowlist" and pol.domains == ["api.corp.internal"]


def test_wrap_openapi_extracts_hosts_and_read_only(tmp_path: Path) -> None:
    spec = tmp_path / "openapi.json"
    spec.write_text(json.dumps({"servers": [{"url": "https://billing.example.invalid/v1"}], "paths": {
        "/invoices": {"get": {"operationId": "listInvoices"}, "post": {}}}}), encoding="utf-8")
    ro = Path(wrap_openapi("billing", str(spec), tmp_path / "out", read_only=True)["cartridge_dir"])
    rw = Path(wrap_openapi("billing-rw", str(spec), tmp_path / "out", read_only=False)["cartridge_dir"])
    m_ro, m_rw = _manifest(ro), _manifest(rw)
    assert m_ro.permissions.network_egress.domains == ["billing.example.invalid"]
    assert m_ro.permissions.require_human_approval_for == []
    assert m_rw.permissions.require_human_approval_for == ["http.write"]
    assert json.loads((ro / "wrap_source.json").read_text(encoding="utf-8"))["operations"] == ["GET /invoices (listInvoices)"]


def test_wrap_cli_deny_network_default_and_read_scope(tmp_path: Path) -> None:
    d = Path(wrap_cli("scanner", "./bin/scan", tmp_path, allow_read=["./repo"])["cartridge_dir"])
    m = _manifest(d)
    assert m.permissions.network_egress.mode == "deny_all" and m.permissions.filesystem.read == ["./repo"]


def test_wrap_rejects_empty_names_and_commands(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        wrap_mcp("!!!", "tool", tmp_path)
    with pytest.raises(ValueError):
        wrap_mcp("ok", "   ", tmp_path)


def test_draft_is_untrusted_until_human_approval(tmp_path: Path, keypair: dict) -> None:
    d = Path(wrap_mcp("draft", "tool", tmp_path)["cartridge_dir"])
    with pytest.raises(PermissionError, match="-32024"):
        verify_supply_chain(d)  # bentod PEP-1 refuses an unsigned draft
    res = approve_manifest(d, keypair=keypair)
    assert res["status"] == "experimental" and _manifest(d).lifecycle.status == "experimental"
    assert verify_supply_chain(d)["verified"] is True
    with pytest.raises(ValueError):
        approve_manifest(d, keypair=keypair)  # not a draft anymore


def test_sign_and_verify_roundtrip_and_tamper_detection(tmp_path: Path, keypair: dict) -> None:
    d = scaffold_reference_cartridge(tmp_path / "c", keypair=keypair)
    assert verify_supply_chain(d)["sbom_signed"] is True
    root = executable_merkle_root(d)
    # 1. executable file tampering -> Merkle root mismatch
    (d / "evals" / "golden.yaml").write_text("tampered", encoding="utf-8")
    assert executable_merkle_root(d) != root
    with pytest.raises(PermissionError, match="Merkle"):
        verify_supply_chain(d)
    sign_cartridge(d, keypair=keypair)
    verify_supply_chain(d)
    # 2. manifest tampering -> digest mismatch
    (d / "cartridge.yaml").write_text((d / "cartridge.yaml").read_text(encoding="utf-8").replace("0.1.0", "9.9.9"), encoding="utf-8")
    with pytest.raises(PermissionError, match="manifest_sha256 mismatch"):
        verify_supply_chain(d)
    sign_cartridge(d, keypair=keypair)
    # 3. SBOM tampering -> Merkle root (SBOM is a shipped file) or sbom digest mismatch
    (d / "sbom.cdx.json").write_text("{}", encoding="utf-8")
    with pytest.raises(PermissionError):
        verify_supply_chain(d)


def test_signature_by_wrong_key_is_rejected(tmp_path: Path, keypair: dict) -> None:
    other = _load_cipher_crest_engine().generate_ed25519_keypair()
    d = scaffold_reference_cartridge(tmp_path / "c", keypair=keypair)
    with pytest.raises(PermissionError):
        verify_supply_chain(d, trusted_public_jwk=other["public_jwk"])


def test_merkle_root_ignores_signature_material_and_caches(tmp_path: Path, keypair: dict) -> None:
    d = scaffold_reference_cartridge(tmp_path / "c", sign=False)
    before = executable_merkle_root(d)
    sign_cartridge(d, keypair=keypair)
    assert executable_merkle_root(d) == before
    (d / "__pycache__").mkdir()
    (d / "__pycache__" / "x.pyc").write_bytes(b"junk")
    assert executable_merkle_root(d) == before


def test_permission_gate_default_deny(tmp_path: Path) -> None:
    m = CartridgeManifest.from_yaml((scaffold_reference_cartridge(tmp_path / "c", sign=False) / "cartridge.yaml").read_text(encoding="utf-8"))
    assert egress_allowed(m, "example.com") is False
    data, ws = tmp_path / "data", tmp_path / "ws"
    data.mkdir()
    ws.mkdir()
    assert fs_allowed(m, data / "a.txt", write=True, data_dir=data, workspace_dir=ws)
    assert not fs_allowed(m, ws / "a.txt", write=True, data_dir=data, workspace_dir=ws)
    assert not fs_allowed(m, data / ".." / "ws" / "a.txt", write=True, data_dir=data, workspace_dir=ws)  # traversal


def test_permission_gate_allowlist_wildcards() -> None:
    m = CartridgeManifest.from_yaml(
        "metadata:\n  id: x\npermissions:\n  network_egress:\n    mode: allowlist\n    domains:\n      - api.github.com\n      - \"*.corp.example\"\n")
    assert egress_allowed(m, "api.github.com") and egress_allowed(m, "a.corp.example")
    assert not egress_allowed(m, "evil.example") and not egress_allowed(m, "corp.example.evil.net")


def test_cli_wrap_and_cartridge_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(tmp_path / "home"))
    runner = CliRunner()
    res = runner.invoke(app, ["wrap", "cli", "--name", "legacy", "--bin", "./scan", "--out", str(tmp_path), "--json"])
    assert res.exit_code == 0, res.output
    d = json.loads(res.stdout)["cartridge_dir"]
    assert runner.invoke(app, ["cartridge", "verify", d]).exit_code == 1  # unsigned draft
    assert runner.invoke(app, ["cartridge", "approve-manifest", d, "--bento-home", str(tmp_path / "home")]).exit_code == 0
    assert runner.invoke(app, ["cartridge", "verify", d]).exit_code == 0
