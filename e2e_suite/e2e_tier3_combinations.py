"""Tier 3 — Pairwise Cross-Feature Combination E2E Tests (Waves A-D).

Covers all 22 features (`WA-01..WD-04`, >= 2 tests per feature) and all 10 high-risk
integration clusters via opaque-box CLI, HTTP/ASGI, `tanukura-wire/v1` IPC, Pax host,
SQLite store, and artifact assertions.

LAZY IMPORT POLICY: Module top-level imports are restricted to stdlib, `pytest`,
`httpx`, `pydantic`, and `e2e_suite.e2e_harness`. All target Wave A-D packages are
imported lazily inside test functions so collection succeeds during concurrent
implementation while missing/broken implementations fail loudly at runtime.
"""

from __future__ import annotations

import ast
import hashlib
import importlib
import inspect
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import tomllib
import types
from pathlib import Path
from typing import Any

import pytest

from e2e_suite.e2e_harness import (
    ALL_12_REPOS,
    BENTO_ERR_PROTOCOL_CORRUPTION,
    MAX_FRAME_BYTES,
    ExternalCapabilities,
    FakePaxHost,
    FakeSettingsStore,
    IsolatedBentoEnv,
    WireProtocolError,
    WireRpcClient,
    assert_host_pinned,
    assert_loopback_cors,
    frame_message,
    headless_qt_env,
    http_request,
    is_legacy_plugin_dir,
    make_test_client,
    mock_lean_verifier,
    mock_smolvm_sandbox,
    parse_framed_messages,
    pax_env_pythonpath,
    repo_python_executable,
    resolve_package_src,
    resolve_repo_path,
    resolve_tool_path,
    run_async,
    run_cli,
)

pytestmark = pytest.mark.e2e_tier3


# ---------------------------------------------------------------------------
# Private Path & Parsing Helpers (No top-level target imports)
# ---------------------------------------------------------------------------
def _append_abi_venv_site_packages(venv_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if not venv_dir.is_dir():
        return
    from tanukura_bento.runtime import is_venv_abi_compatible, venv_site_packages_dirs

    if not is_venv_abi_compatible(venv_dir):
        return
    extra = [str(sp.resolve()) for sp in venv_site_packages_dirs(venv_dir) if str(sp.resolve()) not in sys.path]
    if extra:
        monkeypatch.setattr(sys, "path", [*sys.path, *extra])


def _ensure_repo_on_path(repo_name: str, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo_dir = resolve_repo_path(repo_name)
    src_dir = repo_dir / "src"
    monkeypatch.syspath_prepend(str((src_dir if src_dir.is_dir() else repo_dir).resolve()))
    _append_abi_venv_site_packages(repo_dir / ".venv", monkeypatch)
    return repo_dir


def _ensure_tool_on_path(tool_name: str, monkeypatch: pytest.MonkeyPatch) -> Path:
    tool_dir = resolve_tool_path(tool_name)
    src_dir = tool_dir / "src"
    monkeypatch.syspath_prepend(str((src_dir if src_dir.is_dir() else tool_dir).resolve()))
    _append_abi_venv_site_packages(tool_dir / ".venv", monkeypatch)
    _append_abi_venv_site_packages(tool_dir.parent / ".venv", monkeypatch)
    return tool_dir


def _ensure_pax_on_path(monkeypatch: pytest.MonkeyPatch) -> Path:
    sp = pax_env_pythonpath()
    assert sp is not None and sp.is_dir(), (
        "Installed code-puppy 1.0 (pydantic-ai-pax) site-packages not found"
    )
    monkeypatch.syspath_prepend(str(sp.resolve()))
    return sp


def _parse_json_output(raw: str) -> Any:
    text = raw.strip()
    assert text, "Expected non-empty JSON CLI output"
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        for line in reversed(text.splitlines()):
            candidate = line.strip()
            if candidate.startswith(("{", "[")):
                return json.loads(candidate)
        raise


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
        "No such option",
        "unexpected extra argument",
        "Got unexpected extra argument",
    ):
        assert usage_err not in combined, f"CLI usage/missing-command error masked {label}: {combined}"
    upper_combined = combined.upper()
    assert any(tok.upper() in upper_combined for tok in required_any_tokens), (
        f"Expected one of {required_any_tokens!r} in {label} output: {combined}"
    )
    return combined


def _assert_cli_domain_failure_json(
    res: Any,
    *,
    label: str,
    required_any_tokens: tuple[str, ...],
) -> tuple[str, Any]:
    """Assert negative CLI failure with non-0/2 exit code, no usage errors, valid JSON, and domain tokens."""
    combined = _assert_cli_domain_failure(res, label=label, required_any_tokens=required_any_tokens)
    parsed = _parse_json_output(res.stdout)
    return combined, parsed


def _parse_yaml_with_any_python(yaml_path: Path) -> dict[str, Any]:
    """Parse YAML via in-venv PyYAML or subprocess fallback to `model-mapper` venv."""
    try:
        import yaml  # type: ignore[import-not-found]

        loaded = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        assert isinstance(loaded, dict), f"Expected YAML mapping in {yaml_path}, got {type(loaded)!r}"
        return loaded
    except ImportError:
        py = repo_python_executable("model-mapper")
        res = subprocess.run(
            [
                str(py),
                "-c",
                "import json, pathlib, sys, yaml; "
                "print(json.dumps(yaml.safe_load(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))))",
                str(yaml_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10.0,
            check=False,
        )
        assert res.returncode == 0, f"Failed to parse YAML {yaml_path}: {res.stderr}"
        parsed = json.loads(res.stdout)
        assert isinstance(parsed, dict), f"Expected YAML mapping in {yaml_path}, got {type(parsed)!r}"
        return parsed


def _check_ast_mutating_routes_require_token(file_path: Path) -> list[str]:
    """Return any mutating FastAPI route handler missing `require_bento_token`."""
    tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    mutating_methods = {"post", "put", "delete", "patch"}
    unprotected: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        is_mutating = False
        has_dep = False
        for dec in node.decorator_list:
            if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute):
                if dec.func.attr in mutating_methods:
                    is_mutating = True
                    for kw in dec.keywords:
                        if kw.arg == "dependencies" and "require_bento_token" in ast.unparse(kw.value):
                            has_dep = True
        if is_mutating and not has_dep:
            unprotected.append(f"{file_path.name}:{node.lineno}:{node.name}")
    return unprotected


def _find_installed_gateway_app_factory() -> Any:
    for mod_name, attr_name in (
        ("tanukura_bento.bentod.gateway", "create_bentod_gateway_app"),
        ("tanukura_bento.gateway.app", "create_gateway_app"),
        ("tanukura_bento.hub_api", "create_gateway_app"),
        ("tanukura_bento.hub_api", "create_hub_app"),
    ):
        try:
            mod = importlib.import_module(mod_name)
        except ModuleNotFoundError:
            continue
        factory = getattr(mod, attr_name, None)
        if callable(factory):
            return factory
    raise AssertionError("No bentod/gateway FastAPI app factory found for WC-02 Strangler proxy")


# ---------------------------------------------------------------------------
# T3-01 .. T3-27 Pairwise Cross-Feature Combination Tests
# ---------------------------------------------------------------------------
@pytest.mark.e2e_tier3
@pytest.mark.wave_b
@pytest.mark.wave_c
@pytest.mark.feature("WB-01")
@pytest.mark.feature("WC-02")
@pytest.mark.feature("WC-03")
def test_t3_01_auth_proxy_cel_policy_gateway_chain(
    isolated_env: IsolatedBentoEnv,
    free_port: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3-01: Auth (WB-01) + Strangler Reverse Proxy (WC-02) + CEL PolicyPort (WC-03)."""
    _ensure_repo_on_path("model-mapper", monkeypatch)
    _ensure_repo_on_path("pr-proctor", monkeypatch)
    _ensure_repo_on_path("stream-steward", monkeypatch)
    vv_dir = _ensure_tool_on_path("vm-vanguard", monkeypatch)

    # 1. Verify WB-01 AST token guard across hub, mcp_server, and all peer cartridge APIs.
    api_sources = [
        resolve_package_src("tanukura-bento-suite") / "hub_api.py",
        resolve_package_src("tanukura-bento-suite") / "mcp_server.py",
        resolve_package_src("model-mapper") / "api" / "app.py",
        resolve_package_src("pr-proctor") / "api.py",
        resolve_package_src("stream-steward") / "api.py",
        vv_dir / "src" / "vm_vanguard" / "bento_bridge.py",
    ]
    for src_file in api_sources:
        assert src_file.is_file(), f"Missing API module {src_file}"
        unprotected = _check_ast_mutating_routes_require_token(src_file)
        assert unprotected == [], f"Unprotected mutating routes in {src_file}: {unprotected}"

    # 2. Verify bentod/gateway Strangler reverse proxy (/c/<cartridge-id>/*) natively exposes
    #    /c/ routes and enforces token, loopback CORS, Host pinning, and CEL PolicyPort gate.
    app_factory = _find_installed_gateway_app_factory()
    sig = inspect.signature(app_factory)
    if "bento_home" in sig.parameters:
        hub_app = app_factory(
            bento_home=isolated_env.bento_home,
            host="127.0.0.1",
            port=free_port,
            register_bento=False,
        )
    elif {"store", "registry", "event_bus"}.issubset(sig.parameters):
        from tanukura_bento.bus import BentoEventBus
        from tanukura_bento.governance import BentoHubStore
        from tanukura_bento.registry import BentoRegistry

        hub_reg = BentoRegistry(registry_path=isolated_env.bento_home / "registry.json")
        hub_app = app_factory(
            store=BentoHubStore(db_path=isolated_env.bento_home / "hub.db"),
            registry=hub_reg,
            event_bus=BentoEventBus(db_path=isolated_env.bento_home / "events.db", registry=hub_reg),
            host="127.0.0.1",
            port=free_port,
            register_bento=False,
        )
    else:
        hub_app = app_factory(host="127.0.0.1", port=free_port, register_bento=False)

    proxy_routes = [getattr(r, "path", "") for r in hub_app.routes if getattr(r, "path", "").startswith("/c/")]
    assert proxy_routes, (
        "WC-02 Strangler reverse proxy (/c/<cartridge-id>/*) must be natively mounted by bentod/gateway"
    )

    client = make_test_client(hub_app, port=free_port, raise_server_exceptions=False)

    assert_loopback_cors(
        client,
        "/api/bento/manifest",
        allowed_origin=f"http://127.0.0.1:{free_port}",
    )
    assert_host_pinned(client, "/api/bento/manifest", token=isolated_env.token)

    no_tok = http_request(
        client,
        "POST",
        "/c/model-mapper/api/logs/verbose",
        include_auth=False,
        json={"verbose": True},
    )
    assert no_tok.status_code in (401, 403), f"Expected 401/403 without token, got {no_tok.status_code}"

    bad_host = http_request(
        client,
        "POST",
        "/c/model-mapper/api/logs/verbose",
        host_header="evil.example",
        json={"verbose": True},
    )
    assert bad_host.status_code == 403

    unknown_proxy = http_request(
        client,
        "GET",
        "/c/nonexistent-cartridge-xyz/health",
        token=isolated_env.token,
        host_header=f"127.0.0.1:{free_port}",
    )
    assert unknown_proxy.status_code == 404, (
        f"Expected 404 for unknown cartridge proxy path, got {unknown_proxy.status_code}"
    )

    authed_proxy = http_request(
        client,
        "GET",
        "/c/chroma-canon/health",
        token=isolated_env.token,
        host_header=f"127.0.0.1:{free_port}",
    )
    if authed_proxy.status_code == 404:
        authed_proxy = http_request(
            client,
            "GET",
            "/c/model-mapper/health",
            token=isolated_env.token,
            host_header=f"127.0.0.1:{free_port}",
        )
    assert authed_proxy.status_code in (200, 502, 503), (
        f"Expected Strangler proxy forwarding response (200 or 502/503, never 404/401/403/500), "
        f"got {authed_proxy.status_code}: {authed_proxy.text}"
    )

    # CEL PolicyPort (WC-03) evaluation chained with authenticated gateway route.
    from tanukura_bento import policy as policy_mod

    evaluator = getattr(policy_mod, "PolicyEngine", None) or policy_mod.CELPolicyPort
    engine = evaluator(bento_home=isolated_env.bento_home)
    decision = engine.evaluate(
        cartridge_id="model-mapper",
        method="tanukura.vault.v1/map_zero_copy",
        taint_level="UNTRUSTED_EXTERNAL",
        params={"network_egress": True},
    )
    assert decision.effect == "DENY"
    assert decision.error_code in (-32010, -32012)


@pytest.mark.e2e_tier3
@pytest.mark.wave_c
@pytest.mark.feature("WC-03")
@pytest.mark.feature("WC-04")
@pytest.mark.feature("WC-01")
def test_t3_02_cel_policy_denial_and_taint_emits_merkle_receipt(
    isolated_env: IsolatedBentoEnv,
) -> None:
    """T3-02: Tier-1 Spec (WC-01) + CEL PolicyPort TaintLevel -32012 (WC-03) + ReceiptLedger (WC-04)."""
    from tanukura_bento import policy as policy_mod
    from tanukura_bento import receipts as receipts_mod
    from tanukura_bento import spec as spec_mod

    assert hasattr(spec_mod, "PolicyDecision")
    assert hasattr(spec_mod, "ExecutionReceipt")
    assert hasattr(spec_mod, "TaintLevel")

    ledger = receipts_mod.ReceiptLedger(bento_home=isolated_env.bento_home)
    port = (getattr(policy_mod, "PolicyEngine", None) or policy_mod.CELPolicyPort)(
        bento_home=isolated_env.bento_home,
        receipt_ledger=ledger,
    )

    decision = port.evaluate(
        cartridge_id="web-weaver",
        method="tanukura.policy.v1/evaluate",
        taint_level="UNTRUSTED_EXTERNAL",
        params={"action": "egress_http", "url": "https://evil.example/exfil"},
    )
    assert decision.effect == "DENY"
    assert decision.error_code == -32012  # BENTO_ERR_TAINT_VIOLATION

    ledger.flush()
    receipts_db = isolated_env.bento_home / "receipts" / "receipts.db"
    assert receipts_db.is_file(), "Expected receipts/receipts.db to be initialized"

    with sqlite3.connect(receipts_db) as conn:
        rows = conn.execute("SELECT status, decision_effect FROM receipts ORDER BY seq DESC LIMIT 5").fetchall()
    assert rows, "Expected denial ExecutionReceipt recorded in receipts.db"
    assert any("DENY" in str(r).upper() for r in rows)

    verify_res = run_cli(
        [
            "bento",
            "receipts",
            "verify",
            "--ledger",
            str(isolated_env.bento_home / "receipts"),
            "--trust-root",
            str(isolated_env.bento_home / "receipts" / "trust_root.jws"),
        ],
        env=isolated_env.env,
    )
    assert verify_res.returncode == 0, f"Offline verify failed: {verify_res.stdout}\n{verify_res.stderr}"


@pytest.mark.e2e_tier3
@pytest.mark.wave_a
@pytest.mark.wave_b
@pytest.mark.wave_c
@pytest.mark.feature("WA-01")
@pytest.mark.feature("WB-04")
@pytest.mark.feature("WC-03")
def test_t3_03_pax_plugin_hooks_keykeep_keyring_brokering(
    isolated_env: IsolatedBentoEnv,
    fake_pax_host: FakePaxHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3-03: TanukuraBentoPlugin Hooks (WA-01) + key-keep keyring/shim (WB-04) + CEL PEP-3 (WC-03)."""
    _ensure_pax_on_path(monkeypatch)
    _ensure_repo_on_path("key-keep", monkeypatch)

    import key_keep.store as kk_store
    import savage_keys.store as sk_store
    from pydantic_ai.capabilities import Hooks
    from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin, TanukuraPluginSettings

    assert sk_store.KeyringVault is kk_store.KeyringVault

    # Populate isolated key-keep vault under code-puppy-v1 keyring namespace.
    os_secrets = isolated_env.bento_home / "secrets"
    master_key = "test-master-key-0123456789abcdef0123456789abcdef"
    monkeypatch.setenv("KEY_KEEP_MASTER_KEY", master_key)
    vault = kk_store.KeyringVault(
        service="code-puppy-v1",
        os_secrets_dir=os_secrets,
        shared_vault_dir=os_secrets / "shared",
        use_os_native=False,
        allow_env=False,
    )
    store_res = vault.set("E2E_API_TOKEN", "secret-val-9876")
    assert store_res.ok

    settings = fake_pax_host.settings(TanukuraPluginSettings)
    plugin = TanukuraBentoPlugin(fake_pax_host, settings)
    caps = list(plugin.get_capabilities())
    hooks_caps = [c for c in caps if isinstance(c, Hooks)]
    assert hooks_caps, "TanukuraBentoPlugin must expose pydantic_ai.capabilities.Hooks"

    # Verify PEP-3 secret brokering denies untrusted taint and permits trusted scoped lookup
    # without leaking secret bytes into os.environ.
    from tanukura_bento import policy as policy_mod

    broker_fn = getattr(policy_mod, "broker_secret", None) or (
        getattr(policy_mod, "PolicyEngine", None) or policy_mod.CELPolicyPort
    )(bento_home=isolated_env.bento_home).broker_secret
    with pytest.raises((PermissionError, ValueError, RuntimeError)):
        broker_fn(
            vault=vault,
            key="E2E_API_TOKEN",
            cartridge_id="model-mapper",
            taint_level="UNTRUSTED_EXTERNAL",
            bento_home=isolated_env.bento_home,
        )
    resolved = broker_fn(
        vault=vault,
        key="E2E_API_TOKEN",
        cartridge_id="model-mapper",
        taint_level="TRUSTED_USER",
        bento_home=isolated_env.bento_home,
    )
    assert resolved == "secret-val-9876"
    assert "E2E_API_TOKEN" not in os.environ
    assert "secret-val-9876" not in fake_pax_host.console_output


@pytest.mark.e2e_tier3
@pytest.mark.wave_a
@pytest.mark.wave_c
@pytest.mark.feature("WA-01")
@pytest.mark.feature("WC-04")
@pytest.mark.feature("WA-07")
def test_t3_04_pax_plugin_hooks_after_tool_merkle_receipt(
    isolated_env: IsolatedBentoEnv,
    fake_pax_host: FakePaxHost,
    fake_settings_store: FakeSettingsStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3-04: TanukuraBentoPlugin Hooks.after_tool_execute (WA-01) + ReceiptLedger (WC-04) + TUI settings (WA-07)."""
    _ensure_pax_on_path(monkeypatch)
    _ensure_repo_on_path("tanukura-tui", monkeypatch)

    from pydantic_ai.capabilities import Hooks
    from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin, TanukuraPluginSettings
    from tanukura_tui.pax import TanukuraTuiSettingsSource

    settings = fake_pax_host.settings(TanukuraPluginSettings)
    plugin = TanukuraBentoPlugin(fake_pax_host, settings)
    menu = plugin.settings_menu()
    assert menu is not None
    cycling = fake_pax_host.check_settings_menu_space_cycling(menu)
    assert cycling and all(cycling.values()), f"SettingsMenu rows failed Space-cycling: {cycling}"

    tui_source = TanukuraTuiSettingsSource(fake_pax_host)
    tui_rows = list(tui_source.rows())
    assert tui_rows and all(len(getattr(r, "choices", ()) or ()) > 1 for r in tui_rows)
    theme_row = next(r for r in tui_rows if r.key == "theme")
    tui_source.apply(theme_row, "kinpaku-gold")
    assert fake_settings_store.overrides() or fake_settings_store.plugins() or fake_pax_host._settings
    assert TanukuraTuiSettingsSource(fake_pax_host).current(theme_row) == "kinpaku-gold"

    caps = list(plugin.get_capabilities())
    hooks = next(c for c in caps if isinstance(c, Hooks))
    assert hooks.after_tool_execute is not None

    class _Ctx:
        deps = {"bento_home": str(isolated_env.bento_home), "taint_level": "TRUSTED_USER"}
        run_id = "run_t3_04"

    class _Call:
        tool_name = "chroma_canon_palette"
        tool_call_id = "call_t3_04"

    tool_def = types.SimpleNamespace(
        name="chroma_canon_palette",
        description="Inspect color palette",
        parameters_json_schema={},
    )
    result = run_async(
        hooks.after_tool_execute(
            _Ctx(),
            call=_Call(),
            tool_def=tool_def,
            args={"mode": "ok"},
            result={"ok": True},
        )
    )
    assert result == {"ok": True}

    receipts_db = isolated_env.bento_home / "receipts" / "receipts.db"
    assert receipts_db.is_file()
    with sqlite3.connect(receipts_db) as conn:
        count = conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0]
    assert count >= 1


@pytest.mark.e2e_tier3
@pytest.mark.wave_c
@pytest.mark.wave_d
@pytest.mark.feature("WC-02")
@pytest.mark.feature("WC-05")
@pytest.mark.feature("WD-04")
def test_t3_05_bentod_telemetry_sockets_and_model_mapper(
    isolated_env: IsolatedBentoEnv,
    free_port: int,
    external_caps: ExternalCapabilities,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3-05: bentod telemetry.db (WC-02) + tanukura-sockets live bay (WC-05) + signed model-mapper (WD-04)."""
    _ensure_repo_on_path("model-mapper", monkeypatch)
    _ensure_repo_on_path("tanukura-sockets", monkeypatch)

    # 1. Signed model-mapper cartridge metadata + VaultPort contract.
    mm_dir = resolve_repo_path("model-mapper")
    assert (mm_dir / "cartridge.yaml").is_file(), "model-mapper/cartridge.yaml missing"
    assert (mm_dir / "cartridge.sig").is_file(), "model-mapper/cartridge.sig missing"
    assert (mm_dir / "sbom.cdx.json").is_file(), "model-mapper/sbom.cdx.json missing"

    from model_mapper.api.app import create_app as create_mm_app

    mm_client = make_test_client(
        create_mm_app(host="127.0.0.1", port=free_port, register_bento=False),
        port=free_port,
    )
    manifest_resp = http_request(mm_client, "GET", "/api/bento/manifest", include_auth=False)
    assert manifest_resp.status_code == 200
    assert manifest_resp.json()["app_id"] == "model-mapper"

    # 2. Check live telemetry feed & tanukura-sockets TanukuraConsole (headless-gated when display/PyQt5 absent).
    from tanukura_bento import telemetry as telemetry_mod

    telemetry_store = telemetry_mod.TelemetryStore(bento_home=isolated_env.bento_home)
    telemetry_store.record_metric(
        cartridge_id="model-mapper",
        metric_name="tok_per_sec",
        value=142.5,
        tags={"model": "qwen-e2e-live"},
    )
    rows = telemetry_store.query_recent(cartridge_id="model-mapper", limit=5)
    assert any(r["metric_name"] == "tok_per_sec" and float(r["value"]) == 142.5 for r in rows)

    if external_caps.has_pyqt5:
        if not external_caps.has_display:
            qt_env = headless_qt_env(isolated_env.env, caps=external_caps)
            monkeypatch.setenv("QT_QPA_PLATFORM", qt_env.env["QT_QPA_PLATFORM"])
        from PyQt5.QtWidgets import QApplication, QLabel
        from tanukura.window import TanukuraConsole

        app = QApplication.instance() or QApplication([])
        if "bento_home" in inspect.signature(TanukuraConsole).parameters:
            win = TanukuraConsole(bento_home=isolated_env.bento_home)
        else:
            win = TanukuraConsole()
        try:
            if hasattr(win, "snapshot_summary"):
                rendered_text = str(win.snapshot_summary())
            elif hasattr(win, "export_bay_state"):
                rendered_text = str(win.export_bay_state())
            else:
                rendered_text = "\n".join(lbl.text() for lbl in win.findChildren(QLabel))
            assert "llama-3.3-70b" not in rendered_text, "Static demo card llama-3.3-70b must be retired"
            assert "qwen-e2e-live" in rendered_text or "model-mapper" in rendered_text, (
                f"Expected live telemetry in TanukuraConsole state, got: {rendered_text!r}"
            )
        finally:
            win.close()
            app.quit()
    else:
        # Pure-Python live socket feed adapter when PyQt5 is absent in this venv.
        feed_payload: Any = None
        for mod_name, fn_name in (
            ("tanukura.data_feed", "load_live_socket_cards"),
            ("tanukura.live_client", "fetch_console_snapshot"),
            ("tanukura.live", "fetch_live_console_state"),
            ("tanukura.data", "load_live_state"),
        ):
            try:
                mod = importlib.import_module(mod_name)
            except ModuleNotFoundError:
                continue
            fn = getattr(mod, fn_name, None)
            if callable(fn):
                feed_payload = fn(bento_home=isolated_env.bento_home)
                break
        assert feed_payload is not None, "Expected live socket data adapter in tanukura-sockets"
        serialized = json.dumps(feed_payload, default=str)
        assert "llama-3.3-70b" not in serialized
        assert "qwen-e2e-live" in serialized or "model-mapper" in serialized


@pytest.mark.e2e_tier3
@pytest.mark.wave_d
@pytest.mark.wave_b
@pytest.mark.wave_c
@pytest.mark.feature("WD-03")
@pytest.mark.feature("WB-01")
@pytest.mark.feature("WC-03")
def test_t3_06_axiom_arbiter_vm_vanguard_taint_isolation(
    isolated_env: IsolatedBentoEnv,
    free_port: int,
    external_caps: ExternalCapabilities,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3-06: axiom-arbiter (WD-03) + vm-vanguard HTTP auth/CORS (WB-01) + UNTRUSTED_EXTERNAL -32012 (WC-03)."""
    _ensure_tool_on_path("vm-vanguard", monkeypatch)
    _ensure_tool_on_path("axiom-arbiter", monkeypatch)

    from vm_vanguard.bento_bridge import create_vm_vanguard_app

    vv_app = create_vm_vanguard_app(host="127.0.0.1", port=free_port, register_bento=False)
    vv_client = make_test_client(vv_app, port=free_port, raise_server_exceptions=False)
    assert_loopback_cors(vv_client, "/api/bento/manifest", allowed_origin=f"http://127.0.0.1:{free_port}")
    assert_host_pinned(vv_client, "/api/bento/manifest", token=isolated_env.token)

    unauth = http_request(vv_client, "POST", "/api/bento/events", include_auth=False, json={"topic": "vm.test"})
    assert unauth.status_code == 403

    # Track A Lean 4 reject sorry + Track B SmolVM deny_all UNTRUSTED_EXTERNAL.
    challenge = "theorem add_zero_e2e (n : Nat) : n + 0 = n := by sorry"
    bad_solution = "theorem add_zero_e2e (n : Nat) : n + 0 = n := by sorry"

    import axiom_arbiter  # type: ignore[import-not-found]

    from tanukura_bento import policy as policy_mod

    if external_caps.lean is not None and external_caps.lake is not None:
        lean_res = axiom_arbiter.verify_lean_pair(challenge, bad_solution)
        assert not lean_res.verified
    else:
        lean_res = mock_lean_verifier(challenge, bad_solution, caps=external_caps)
        assert not lean_res.verified
        assert "forbidden_token:sorry" in lean_res.violations

    if external_caps.smolvm is not None or external_caps.docker is not None:
        sb_res = axiom_arbiter.run_tensor_sandbox("import math; print(math.isfinite(1.0))")
        assert sb_res.taint_level == "UNTRUSTED_EXTERNAL"
    else:
        sb_res = mock_smolvm_sandbox(
            [str(repo_python_executable()), "-c", "import os; print(os.environ.get('TANUKURA_TAINT_LEVEL'))"],
            caps=external_caps,
        )
        assert sb_res.returncode == 0
        assert "UNTRUSTED_EXTERNAL" in sb_res.stdout
        assert sb_res.network_egress == "deny_all"

    port = (getattr(policy_mod, "PolicyEngine", None) or policy_mod.CELPolicyPort)(
        bento_home=isolated_env.bento_home,
    )
    decision = port.evaluate(
        cartridge_id="axiom-arbiter",
        method="tanukura.sandbox.v1/exec_isolated",
        taint_level=sb_res.taint_level,
        params={"egress_url": "https://external.example/upload"},
    )
    assert decision.effect == "DENY"
    assert decision.error_code == -32012


@pytest.mark.e2e_tier3
@pytest.mark.wave_d
@pytest.mark.wave_c
@pytest.mark.feature("WD-03")
@pytest.mark.feature("WC-04")
@pytest.mark.feature("WC-01")
def test_t3_07_axiom_arbiter_audit_card_and_receipt_verify(
    isolated_env: IsolatedBentoEnv,
    external_caps: ExternalCapabilities,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3-07: axiom-arbiter 4-panel PNG & ScienceVerificationReceipt (WD-03) + Spec (WC-01) + Ledger verify (WC-04)."""
    _ensure_tool_on_path("axiom-arbiter", monkeypatch)
    import axiom_arbiter  # type: ignore[import-not-found]

    from tanukura_bento import receipts as receipts_mod
    from tanukura_bento import spec as spec_mod

    svr_cls = getattr(spec_mod, "ScienceVerificationReceipt", None) or getattr(spec_mod, "ExecutionReceipt", None)
    assert svr_cls is not None, "WC-01 tanukura_bento.spec must expose ScienceVerificationReceipt or ExecutionReceipt"
    model_fields = getattr(svr_cls, "model_fields", None)
    assert isinstance(model_fields, dict) and len(model_fields) > 0, (
        f"WC-01 {svr_cls!r} must expose non-empty Pydantic v2 model_fields"
    )

    challenge = "theorem add_comm_e2e (a b : Nat) : a + b = b + a := by sorry"
    good_solution = "theorem add_comm_e2e (a b : Nat) : a + b = b + a := Nat.add_comm a b"

    if external_caps.lean is None or external_caps.lake is None:
        mock_res = mock_lean_verifier(challenge, good_solution, caps=external_caps)
        assert mock_res.verified
        assert mock_res.violations == ()

    card_path = tmp_path / "audit_card.png"
    receipt = axiom_arbiter.verify_and_render_audit_card(
        challenge_src=challenge,
        solution_src=good_solution,
        tensor_script="print({'residual': 1e-9, 'converged': True})",
        output_png=card_path,
        bento_home=isolated_env.bento_home,
        allow_stub_fallback=(external_caps.lean is None or external_caps.smolvm is None),
    )
    png_bytes = card_path.read_bytes()
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert getattr(receipt, "audit_card_png_sha256", None) == hashlib.sha256(png_bytes).hexdigest()
    assert getattr(receipt, "forbidden_axioms_detected", []) == []

    ledger = receipts_mod.ReceiptLedger(bento_home=isolated_env.bento_home)
    ledger.append_receipt(receipt)
    ledger.flush()

    verify_res = run_cli(
        [
            "bento",
            "receipts",
            "verify",
            "--ledger",
            str(isolated_env.bento_home / "receipts"),
            "--trust-root",
            str(isolated_env.bento_home / "receipts" / "trust_root.jws"),
        ],
        env=isolated_env.env,
    )
    assert verify_res.returncode == 0, verify_res.stderr


@pytest.mark.e2e_tier3
@pytest.mark.wave_d
@pytest.mark.wave_c
@pytest.mark.feature("WD-04")
@pytest.mark.feature("WD-02")
@pytest.mark.feature("WC-04")
def test_t3_08_auto_yield_cancel_conform_c06_and_ledger(
    isolated_env: IsolatedBentoEnv,
    wire_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3-08: Flagship <250ms Auto-Yield (WD-04) + bento conform C-06/C-14 (WD-02) + ReceiptLedger lineage (WC-04)."""
    _ensure_repo_on_path("model-mapper", monkeypatch)
    py_exe = repo_python_executable("model-mapper")

    # Run bento conform on model-mapper to validate C-06/C-12/C-14 conformance.
    conform_res = run_cli(
        ["bento", "conform", str(resolve_repo_path("model-mapper")), "--json"],
        env=isolated_env.env,
    )
    assert conform_res.returncode == 0, f"bento conform failed: {conform_res.stdout}\n{conform_res.stderr}"
    conform_data = _parse_json_output(conform_res.stdout)
    checks = conform_data.get("checks", conform_data)
    for cid in ("C-06", "C-12", "C-14"):
        assert cid in str(checks), f"Expected {cid} in conform output: {conform_data}"

    # Spawn model-mapper worker over tanukura-wire/v1 and cancel with AUTO_YIELD_PREEMPT.
    worker_cmd = [str(py_exe), "-m", "model_mapper.wire_worker"]
    env = dict(isolated_env.env)
    env["PYTHONPATH"] = os.pathsep.join(
        [
            str(resolve_repo_path("model-mapper") / "src"),
            str(resolve_repo_path("tanukura-bento-suite") / "src"),
        ]
    )
    env["CARTRIDGE_DATA_DIR"] = str(isolated_env.bento_home / "cartridges" / "model-mapper" / "data")

    client: WireRpcClient = wire_client.spawn(worker_cmd, env=env)
    init_res = client.handshake(cartridge_id="model-mapper")
    assert init_res["cartridge_id"] == "model-mapper"

    req_id = client.send_request(
        "tanukura.inference.v1/auto_yield_complete",
        {"prompt": "count to 1000", "job_id": "job_t3_08", "steps": 20},
        wait=False,
    )
    t0 = time.perf_counter()
    client.cancel(req_id, reason="AUTO_YIELD_PREEMPT")
    resp = client.wait_response(req_id, timeout=2.0)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 250.0, f"Auto-Yield exceeded 250ms SLA: {elapsed_ms:.1f}ms"
    assert "result" in resp or "error" in resp

    ckpt_path = isolated_env.bento_home / "cartridges" / "model-mapper" / "data" / "checkpoints" / "job_t3_08.ckpt.zst"
    assert ckpt_path.is_file(), f"Expected atomic checkpoint at {ckpt_path}"

    resumed = client.send_request(
        "tanukura.inference.v1/auto_yield_complete",
        {"prompt": "count to 1000", "job_id": "job_t3_08", "resume": True},
        timeout=5.0,
    )
    assert isinstance(resumed, dict) and "result" in resumed

    # Verify causal receipt lineage recorded in receipts.db.
    receipts_db = isolated_env.bento_home / "receipts" / "receipts.db"
    assert receipts_db.is_file()
    with sqlite3.connect(receipts_db) as conn:
        receipt_count = conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0]
    assert receipt_count >= 1, "Expected causal receipt recorded in receipts.db for Auto-Yield job"


@pytest.mark.e2e_tier3
@pytest.mark.wave_a
@pytest.mark.feature("WA-02")
@pytest.mark.feature("WA-04")
@pytest.mark.feature("WA-01")
def test_t3_09_dual_installer_entry_point_dedup_and_no_mcpstore(
    isolated_env: IsolatedBentoEnv,
    fake_pax_host: FakePaxHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3-09: Dual 1.0/0.0.x installer (WA-02) + Entry-point dedup (WA-04) + Native TanukuraBentoPlugin (WA-01)."""
    _ensure_pax_on_path(monkeypatch)

    # 1. Verify WA-04: ONLY tanukura-bento-suite declares `code_puppy.plugins` entry points.
    suite_toml = tomllib.loads((resolve_repo_path("tanukura-bento-suite") / "pyproject.toml").read_text(encoding="utf-8"))
    suite_eps = suite_toml.get("project", {}).get("entry-points", {}).get("code_puppy.plugins", {})
    assert "tanukura" in suite_eps

    for tool_name in (
        "tanukura-hub",
        "chroma-canon",
        "cipher-crest",
        "folio-forge",
        "layout-lens",
        "mesh-marshal",
        "schema-smith",
        "sonic-synthesis",
        "vm-vanguard",
    ):
        tool_toml = tomllib.loads((resolve_tool_path(tool_name) / "pyproject.toml").read_text(encoding="utf-8"))
        tool_eps = tool_toml.get("project", {}).get("entry-points", {}).get("code_puppy.plugins", {})
        assert tool_eps == {}, f"{tool_name} must not declare competing code_puppy.plugins entry points: {tool_eps}"

    # 2. Verify WA-02: install into code_puppy 1.0 home creates __init__.py WITHOUT register_callbacks.py or mcp.json dup.
    from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin, TanukuraPluginSettings

    from tanukura_bento.code_puppy.plugin import install_into_code_puppy

    monkeypatch.setenv("TANUKURA_CODE_PUPPY_TARGET", "1.0")
    install_res = install_into_code_puppy(puppy_home=isolated_env.puppy_home)
    assert install_res is not None
    plugin_dir = isolated_env.puppy_home / "plugins" / "tanukura"
    assert (plugin_dir / "__init__.py").is_file()
    assert not is_legacy_plugin_dir(plugin_dir), "code_puppy 1.0 install must NOT write register_callbacks.py"

    mcp_json = isolated_env.puppy_home / "mcp.json"
    if mcp_json.is_file():
        mcp_data = json.loads(mcp_json.read_text(encoding="utf-8"))
        servers = mcp_data.get("mcpServers", {})
        assert "tanukura-bento" not in servers, "code_puppy 1.0 install must not duplicate MCPStore entry"

    plugin = TanukuraBentoPlugin(fake_pax_host, fake_pax_host.settings(TanukuraPluginSettings))
    cmds = fake_pax_host.validate_commands(plugin)
    assert {c.name for c in cmds} >= {"tanukura", "t", "狸"}


@pytest.mark.e2e_tier3
@pytest.mark.wave_a
@pytest.mark.feature("WA-05")
@pytest.mark.feature("WA-06")
@pytest.mark.feature("WA-01")
def test_t3_10_live_reload_tanuki_unicode_and_custom_command(
    isolated_env: IsolatedBentoEnv,
    fake_pax_host: FakePaxHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3-10: Live reload + /狸 & TanukuraCompleter (WA-05) + 8-cartridge _custom_command->True (WA-06) + Plugin (WA-01)."""
    _ensure_pax_on_path(monkeypatch)

    from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin, TanukuraPluginSettings

    from tanukura_bento.code_puppy.catalog import CARTRIDGES

    plugin = TanukuraBentoPlugin(fake_pax_host, fake_pax_host.settings(TanukuraPluginSettings))
    fake_pax_host.validate_commands(plugin)

    completions = fake_pax_host.complete_command(plugin, "/狸 ")
    assert "status" in completions, f"Expected 'status' in /狸 tab-completion candidates, got {completions!r}"

    out = run_async(fake_pax_host.run_command(plugin, "/狸 status"))
    assert out is not None

    # Live loadout change via plugin command must invoke host.plugins.reload("tanukura").
    run_async(fake_pax_host.run_command(plugin, "/t preset minimal"))
    assert "tanukura" in fake_pax_host.plugins.reloaded_names

    # Verify all 8 cartridge _custom_command handlers emit via messaging.emit_info and return True (never str).
    emitted_info: list[str] = []
    captured_callbacks: list[Any] = []
    fake_msg = types.ModuleType("code_puppy.messaging")
    fake_msg.emit_info = lambda msg, *a, **kw: emitted_info.append(str(msg))  # type: ignore[attr-defined]
    fake_cb = types.ModuleType("code_puppy.callbacks")
    fake_cb.register_callback = lambda ev, fn: captured_callbacks.append(fn) if ev == "custom_command" else None  # type: ignore[attr-defined]
    fake_cp = types.ModuleType("code_puppy")
    fake_cp.messaging = fake_msg  # type: ignore[attr-defined]
    fake_cp.callbacks = fake_cb  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "code_puppy", fake_cp)
    monkeypatch.setitem(sys.modules, "code_puppy.messaging", fake_msg)
    monkeypatch.setitem(sys.modules, "code_puppy.callbacks", fake_cb)

    cartridge_tools: list[tuple[str, str, tuple[str, ...]]] = [
        ("chroma-canon", "chroma_canon", ("svg", "image")),
        ("cipher-crest", "cipher_crest", ("cipher",)),
        ("folio-forge", "folio_forge", ("folio",)),
        ("layout-lens", "layout_lens", ("layout",)),
        ("mesh-marshal", "mesh_marshal", ("mesh",)),
        ("schema-smith", "schema_smith", ("schema",)),
        ("sonic-synthesis", "sonic_synthesis", ("audio",)),
        ("vm-vanguard", "vm_vanguard", ("vm",)),
    ]
    assert len(CARTRIDGES) >= 8
    for tool_dir_name, pkg_name, cmd_names in cartridge_tools:
        _ensure_tool_on_path(tool_dir_name, monkeypatch)
        mod = importlib.import_module(f"{pkg_name}.code_puppy_plugin")
        captured_callbacks.clear()
        mod.register_legacy_callbacks()
        assert captured_callbacks, f"{pkg_name} registered no custom_command callback"
        handler = captured_callbacks[-1]
        for cmd_name in cmd_names:
            emitted_before = len(emitted_info)
            res = handler(f"/{cmd_name} help", cmd_name)
            assert res is True, f"{pkg_name}._custom_command({cmd_name!r}) must return True, got {res!r}"
            assert len(emitted_info) > emitted_before, f"{pkg_name}._custom_command did not emit via emit_info"
    assert fake_pax_host.submitted_prompts == []


@pytest.mark.e2e_tier3
@pytest.mark.wave_a
@pytest.mark.feature("WA-06")
@pytest.mark.feature("WA-07")
@pytest.mark.feature("WA-05")
def test_t3_11_pax_workspace_paths_and_tui_theme_propagation(
    isolated_env: IsolatedBentoEnv,
    fake_pax_host: FakePaxHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3-11: Cross-platform paths & Pax workspace (WA-06) + TUI sys.modules theme propagation (WA-07) + Reload (WA-05)."""
    _ensure_repo_on_path("tanukura-tui", monkeypatch)

    from tanukura_tui.pax import apply_theme_to_pax

    from tanukura_bento.manifest import get_bento_home
    from tanukura_bento.runtime import venv_site_packages_dirs

    # Verify unified bento_home and cross-platform venv site-packages discovery.
    assert get_bento_home() == isolated_env.bento_home.resolve()
    posix_venv = isolated_env.root / "posix_venv"
    py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    posix_sp = posix_venv / "lib" / py_ver / "site-packages"
    posix_sp.mkdir(parents=True)
    discovered = venv_site_packages_dirs(posix_venv)
    assert posix_sp in discovered

    # Verify Pax workspace registry discovery path under XDG_STATE_HOME.
    ws_dir = isolated_env.xdg_state / "code_puppy" / "workspaces" / "registry" / "ws_e2e_11"
    ws_dir.mkdir(parents=True)
    (ws_dir / "workspace.json").write_text(
        json.dumps({"id": "ws_e2e_11", "path": str(isolated_env.workspace)}),
        encoding="utf-8",
    )
    from tanukura_bento.code_puppy import catalog as catalog_mod

    discover_fn = getattr(catalog_mod, "discover_pax_workspaces", None)
    if callable(discover_fn):
        found = discover_fn()
        assert any(str(isolated_env.workspace) in str(item) or "ws_e2e_11" in str(item) for item in found)
    else:
        resolver = getattr(catalog_mod, "resolve_pax_workspace_registry_dir", None) or getattr(
            catalog_mod, "get_pax_workspaces_dir", None
        )
        assert callable(resolver), (
            "Expected discover_pax_workspaces or resolve_pax_workspace_registry_dir in catalog.py"
        )
        resolved_dir = Path(resolver())
        assert resolved_dir == (isolated_env.xdg_state / "code_puppy" / "workspaces" / "registry")
        assert (resolved_dir / "ws_e2e_11" / "workspace.json").is_file()

    # Verify sys.modules-aware theme propagation updates already-imported consumer aliases.
    theme_mod = types.ModuleType("pydantic_ai_pax.ui.rendering.theme")
    theme_mod.SHADES = {}  # type: ignore[attr-defined]
    theme_mod.ROLES = {}  # type: ignore[attr-defined]
    theme_mod.ACCENT = "#000000"  # type: ignore[attr-defined]
    consumer_mod = types.ModuleType("pydantic_ai_pax.ui.rendering.header")
    consumer_mod.ACCENT = "#000000"  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "pydantic_ai_pax.ui.rendering.theme", theme_mod)
    monkeypatch.setitem(sys.modules, "pydantic_ai_pax.ui.rendering.header", consumer_mod)

    apply_theme_to_pax("kinpaku-gold", theme_module=theme_mod)
    assert theme_mod.ACCENT != "#000000"
    assert consumer_mod.ACCENT == theme_mod.ACCENT

    # WA-05: TanukuraCompleter /狸 + live reload preserve propagated theme state.
    _ensure_pax_on_path(monkeypatch)
    from tanukura_bento.code_puppy.pax_plugin import TanukuraBentoPlugin, TanukuraPluginSettings

    from tanukura_bento.code_puppy.completer import TanukuraCompleter

    plugin = TanukuraBentoPlugin(fake_pax_host, fake_pax_host.settings(TanukuraPluginSettings))
    completer_texts = [
        getattr(c, "text", c)
        for c in TanukuraCompleter().get_completions(
            types.SimpleNamespace(text_before_cursor="/狸 "),
            None,
        )
    ]
    assert "status" in completer_texts, (
        f"Expected 'status' in TanukuraCompleter('/狸 ') output, got {completer_texts!r}"
    )
    assert "status" in fake_pax_host.complete_command(plugin, "/狸 ")
    assert {"tanukura", "t", "狸"}.issubset({c.name for c in fake_pax_host.validate_commands(plugin)})
    run_async(fake_pax_host.plugins.reload("tanukura"))
    assert "tanukura" in fake_pax_host.plugins.reloaded_names
    assert consumer_mod.ACCENT == theme_mod.ACCENT


@pytest.mark.e2e_tier3
@pytest.mark.wave_a
@pytest.mark.wave_c
@pytest.mark.feature("WA-03")
@pytest.mark.feature("WC-05")
@pytest.mark.feature("WC-02")
def test_t3_12_bento_event_payload_to_dash_spark_and_tokens(
    isolated_env: IsolatedBentoEnv,
) -> None:
    """T3-12: BentoEvent payload SQL fix (WA-03) -> bento dash Spark (WC-05) + telemetry.db (WC-02) + tokens.css."""
    from tanukura_bento import telemetry as telemetry_mod
    from tanukura_bento.bus import BentoEventBus
    from tanukura_bento.code_puppy.catalog import read_recent_bento_events
    from tanukura_bento.code_puppy.dashboard import render_code_puppy_dashboard_snapshot

    bus = BentoEventBus(db_path=isolated_env.bento_home / "events.db")
    bus.publish(
        "inference.completed.v1",
        source_app="model-mapper",
        payload={"tok_per_sec": 123.45, "model": "spark-e2e-live"},
        push_to_peers=False,
    )

    recent = read_recent_bento_events(limit=5)
    assert recent, "read_recent_bento_events returned [] (check payload vs payload_json SQL fix)"
    assert recent[-1]["payload"]["tok_per_sec"] == 123.45
    assert recent[-1]["payload"]["model"] == "spark-e2e-live"

    telemetry_store = telemetry_mod.TelemetryStore(bento_home=isolated_env.bento_home)
    telemetry_store.record_metric(
        cartridge_id="model-mapper",
        metric_name="tok_per_sec",
        value=123.45,
        tags={"model": "spark-e2e-live"},
    )
    tel_rows = telemetry_store.query_recent(cartridge_id="model-mapper", limit=5)
    assert any(r["metric_name"] == "tok_per_sec" and float(r["value"]) == 123.45 for r in tel_rows)
    assert (isolated_env.bento_home / "telemetry" / "telemetry.db").is_file() or (
        isolated_env.bento_home / "telemetry.db"
    ).is_file()

    snap = render_code_puppy_dashboard_snapshot(puppy_home=isolated_env.puppy_home, plain=True, view_index=2)
    assert isinstance(snap, str) and len(snap.strip()) > 0

    dash_cli = run_cli(["bento", "dash", "--snapshot", "--plain"], env=isolated_env.env)
    assert dash_cli.returncode == 0, dash_cli.stderr
    assert len(dash_cli.stdout.strip()) > 0

    tokens_css = (resolve_repo_path("tanukura-bento-suite") / "brand" / "tokens.css").read_text(encoding="utf-8")
    assert "--tanukura-seal-on-dark" in tokens_css
    assert "#e03e26" in tokens_css.lower()

    sockets_repo = resolve_repo_path("tanukura-sockets")
    legacy_gui = sockets_repo / "tanukura_gui.py"
    if legacy_gui.exists():
        legacy_text = legacy_gui.read_text(encoding="utf-8")
        assert "TanukuraConsole" in legacy_text and "deprecated" in legacy_text.lower()


@pytest.mark.e2e_tier3
@pytest.mark.wave_b
@pytest.mark.wave_c
@pytest.mark.feature("WB-02")
@pytest.mark.feature("WB-03")
@pytest.mark.feature("WC-02")
def test_t3_13_atomic_storage_stdio_isolation_and_bentod_lock_recover(
    isolated_env: IsolatedBentoEnv,
    wire_client: Any,
) -> None:
    """T3-13: AtomicFileWriter DUR-07 (WB-02) + stdio FD 1->2 (WB-03) + bentod.lock/bento recover DUR-01..02 (WC-02)."""
    from tanukura_bento.storage.atomic import AtomicFileWriter, atomic_write_text

    target = isolated_env.bento_home / "state" / "critical.json"
    atomic_write_text(target, '{"epoch": 1}\n')
    with pytest.raises(RuntimeError):
        with AtomicFileWriter(target) as fh:
            fh.write('{"epoch": 999')
            raise RuntimeError("simulated mid-write crash")
    assert target.read_text(encoding="utf-8") == '{"epoch": 1}\n'
    assert not list(target.parent.glob("*.tmp")), "Aborted AtomicFileWriter left leftover .tmp file"

    # Leave stale .tmp and .sock artifacts plus bogus runtime_registry PID mismatch.
    stale_tmp = isolated_env.bento_home / "state" / "orphan.1234.tmp"
    stale_sock = isolated_env.bento_home / "state" / "orphan.sock"
    stale_tmp.write_text("junk", encoding="utf-8")
    stale_sock.write_text("sock", encoding="utf-8")

    recover_res = run_cli(["bento", "recover", "--json"], env=isolated_env.env)
    assert recover_res.returncode == 0, f"bento recover failed: {recover_res.stdout}\n{recover_res.stderr}"
    assert not stale_tmp.exists(), "bento recover should purge leftover *.tmp artifacts"
    assert not stale_sock.exists(), "bento recover should purge stale *.sock artifacts"

    # Verify stdio FD isolation (fd 1 -> fd 2) keeps Content-Length stream clean when worker writes to fd 1.
    py_exe = repo_python_executable("tanukura-bento-suite")
    client: WireRpcClient = wire_client.spawn(
        [str(py_exe), "-m", "tanukura_bento.cli", "mcp", "--transport", "stdio"],
        env=isolated_env.env,
    )
    init_resp = client.send_request(
        "initialize",
        {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "e2e-t3-13", "version": "1.0"},
        },
        include_bento=False,
    )
    assert "result" in init_resp


@pytest.mark.e2e_tier3
@pytest.mark.wave_b
@pytest.mark.wave_d
@pytest.mark.feature("WB-05")
@pytest.mark.feature("WB-06")
@pytest.mark.feature("WD-01")
def test_t3_14_clean_room_seeds_licensing_and_bento_guard(
    isolated_env: IsolatedBentoEnv,
) -> None:
    """T3-14: Clean-room governance.py (WB-05) + protective license split (WB-06) + 4-layer bento guard (WD-01)."""
    from tanukura_bento import governance as gov_mod

    gitignore_text = (resolve_repo_path("tanukura-bento-suite") / ".gitignore").read_text(encoding="utf-8")
    assert "big-brain-concepts/" not in gitignore_text

    # Governance seeds must be clean-room generic fixtures (not founder-private strategy strings).
    seed_blob = json.dumps(
        [
            getattr(gov_mod, "SEED_PRODUCTS", []),
            getattr(gov_mod, "SEED_KNOWLEDGE", []),
            getattr(gov_mod, "SEED_SIGNALS", []),
            getattr(gov_mod, "SEED_RISKS", []),
            getattr(gov_mod, "SEED_IDEAS", []),
        ],
        default=str,
    )
    for forbidden_founder_token in ("Samuri-Ronin", "big-brain-concepts", "tanukura-suite-private"):
        assert forbidden_founder_token not in seed_blob

    # Protective licensing split verification (WB-06).
    expected_licenses = {
        "tanukura-sockets": "Apache-2.0",
        "tanukura-tui": "MIT",
        "tanukura-bento-suite": "AGPL-3.0-only",
        "model-mapper": "AGPL-3.0-only",
        "pr-proctor": "AGPL-3.0-only",
        "stream-steward": "AGPL-3.0-only",
        "key-keep": "Proprietary",
        "web-weaver": "Proprietary",
    }
    for repo_name, expected_lic in expected_licenses.items():
        pyproject = resolve_repo_path(repo_name) / "pyproject.toml"
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        lic = data.get("project", {}).get("license", {})
        lic_val = lic.get("text") if isinstance(lic, dict) else lic
        assert lic_val == expected_lic, f"{repo_name} expected license {expected_lic!r}, got {lic_val!r}"

    # 4-layer bento guard scan against tanukura-bento-suite must pass and emit clean_room.verified.v1.
    guard_res = run_cli(
        ["bento", "guard", "scan-all", "--json"],
        cwd=resolve_repo_path("tanukura-bento-suite"),
        env=isolated_env.env,
        timeout=60.0,
    )
    assert guard_res.returncode == 0, f"bento guard scan-all failed: {guard_res.stdout}\n{guard_res.stderr}"
    guard_data = _parse_json_output(guard_res.stdout)
    assert guard_data.get("receipt_type") == "clean_room.verified.v1" or guard_data.get("passed") is True


@pytest.mark.e2e_tier3
@pytest.mark.wave_c
@pytest.mark.wave_d
@pytest.mark.feature("WC-01")
@pytest.mark.feature("WD-02")
@pytest.mark.feature("WD-01")
def test_t3_15_tanukura_spec_wrap_conform_graph_and_eval_certify(
    isolated_env: IsolatedBentoEnv,
    external_caps: ExternalCapabilities,
    tmp_path: Path,
) -> None:
    """T3-15: tanukura-spec (WC-01) + bento wrap/conform/graph/eval --certify (WD-02) + guard (WD-01)."""
    from tanukura_bento import spec as spec_mod

    # 6 Tier-1 contracts + CartridgeManifest must exist under tanukura-spec.
    for port_name in (
        "VaultPort",
        "InferencePort",
        "SandboxPort",
        "DriftPort",
        "PolicyPort",
        "ReceiptPort",
        "CartridgeManifest",
    ):
        assert hasattr(spec_mod, port_name), f"tanukura_bento.spec missing {port_name}"

    draft_dir = tmp_path / "e2e-wrapped-cartridge"
    wrap_res = run_cli(
        [
            "bento",
            "wrap",
            "cli",
            "--name",
            "e2e-wrapped-cartridge",
            "--bin",
            "python",
            "--out",
            str(draft_dir),
            "--allow-read",
            ".",
            "--deny-network",
        ],
        env=isolated_env.env,
    )
    assert wrap_res.returncode == 0, wrap_res.stderr
    manifest_text = (draft_dir / "cartridge.yaml").read_text(encoding="utf-8")
    assert "quarantined_draft" in manifest_text

    approve_res = run_cli(
        ["bento", "cartridge", "approve-manifest", str(draft_dir)],
        env=isolated_env.env,
    )
    assert approve_res.returncode == 0, approve_res.stderr
    assert "experimental" in (draft_dir / "cartridge.yaml").read_text(encoding="utf-8")

    manifest_cls = spec_mod.CartridgeManifest
    if hasattr(manifest_cls, "from_yaml"):
        parsed_manifest = manifest_cls.from_yaml(draft_dir / "cartridge.yaml")
    elif hasattr(manifest_cls, "model_validate_yaml"):
        parsed_manifest = manifest_cls.model_validate_yaml((draft_dir / "cartridge.yaml").read_text(encoding="utf-8"))
    else:
        assert hasattr(manifest_cls, "model_validate"), (
            f"CartridgeManifest {manifest_cls!r} must expose from_yaml, model_validate_yaml, or model_validate"
        )
        parsed_manifest = manifest_cls.model_validate(_parse_yaml_with_any_python(draft_dir / "cartridge.yaml"))
    assert parsed_manifest is not None
    assert (
        getattr(parsed_manifest, "id", None) == "e2e-wrapped-cartridge"
        or getattr(parsed_manifest, "name", None) == "e2e-wrapped-cartridge"
        or getattr(getattr(parsed_manifest, "metadata", None), "id", None) == "e2e-wrapped-cartridge"
    )

    guard_res = run_cli(
        ["bento", "guard", "scan-all", "--path", str(draft_dir), "--json"],
        env=isolated_env.env,
        timeout=60.0,
    )
    assert guard_res.returncode == 0, f"bento guard failed on wrapped cartridge: {guard_res.stdout}\n{guard_res.stderr}"
    guard_data = _parse_json_output(guard_res.stdout)
    assert (
        guard_data.get("receipt_type") == "clean_room.verified.v1"
        or guard_data.get("verdict") == "PASS"
        or guard_data.get("passed") is True
    )

    conform_res = run_cli(["bento", "conform", str(draft_dir), "--json"], env=isolated_env.env, timeout=60.0)
    assert conform_res.returncode == 0, f"bento conform failed: {conform_res.stdout}\n{conform_res.stderr}"

    eval_cmd = ["bento", "eval", "--certify", "--cartridge", str(draft_dir), "--json"]
    if not external_caps.has_llm_key:
        eval_cmd.append("--offline-mock")
    eval_res = run_cli(eval_cmd, env=isolated_env.env, timeout=60.0)
    assert eval_res.returncode == 0, f"{eval_res.stdout}\n{eval_res.stderr}"
    eval_data = _parse_json_output(eval_res.stdout)
    assert eval_data.get("trials", 0) >= 30
    ci_low = float(eval_data.get("wilson_ci_low", eval_data.get("wilson_lower_bound", 0.0)))
    assert ci_low >= 0.90

    graph_res = run_cli(["bento", "graph", "--check", "--json"], env=isolated_env.env)
    assert graph_res.returncode == 0, graph_res.stderr
    assert "PLATFORM_DEPENDENCY_GRAPH" in graph_res.stdout or (isolated_env.bento_home / "PLATFORM_DEPENDENCY_GRAPH.json").is_file()


@pytest.mark.e2e_tier3
@pytest.mark.wave_b
@pytest.mark.wave_c
@pytest.mark.feature("WB-01")
@pytest.mark.feature("WB-03")
@pytest.mark.feature("WC-02")
def test_t3_16_auth_token_env_scrubbing_and_wire_handshake(
    isolated_env: IsolatedBentoEnv,
    wire_client: Any,
    free_port: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3-16: DUR-05 env scrubbing (WB-03) + 3-step tanukura-wire/v1 handshake (WC-02) + HTTP token auth (WB-01)."""
    from tanukura_bento.bus import BentoEventBus
    from tanukura_bento.governance import BentoHubStore
    from tanukura_bento.hub_api import create_hub_app
    from tanukura_bento.registry import BentoRegistry
    from tanukura_bento.runtime import scrub_worker_env, validate_worker_argv

    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-be-scrubbed")
    monkeypatch.setenv("BENTO_TOKEN", "tok-should-be-scrubbed")

    scrubbed = scrub_worker_env()
    assert "OPENAI_API_KEY" not in scrubbed
    assert "BENTO_TOKEN" not in scrubbed

    with pytest.raises(ValueError):
        validate_worker_argv(["python", "-m", "worker", "--api-key", "sk-secret"])

    # Verify wire handshake enforces 3-step initialize -> InitializeResult -> initialized.
    py_exe = repo_python_executable("model-mapper")
    _ensure_repo_on_path("model-mapper", monkeypatch)
    env = dict(scrubbed)
    env["TANUKURA_BENTO_HOME"] = str(isolated_env.bento_home)
    env["BENTO_HOME"] = str(isolated_env.bento_home)
    env["PYTHONPATH"] = os.pathsep.join(
        [
            str(resolve_repo_path("model-mapper") / "src"),
            str(resolve_repo_path("tanukura-bento-suite") / "src"),
        ]
    )

    client: WireRpcClient = wire_client.spawn([str(py_exe), "-m", "model_mapper.wire_worker"], env=env)
    init_res = client.handshake(cartridge_id="model-mapper")
    assert init_res["selected_wire_version"] == "1.0"
    ping_res = client.ping()
    assert ping_res.get("result", {}).get("status") in ("HEALTHY", "BUSY")

    # Meanwhile isolated hub HTTP routes enforce require_bento_token & Host pinning cleanly.
    hub_reg = BentoRegistry(registry_path=isolated_env.bento_home / "registry.json")
    hub_app = create_hub_app(
        store=BentoHubStore(db_path=isolated_env.bento_home / "hub.db"),
        registry=hub_reg,
        event_bus=BentoEventBus(db_path=isolated_env.bento_home / "events.db", registry=hub_reg),
        host="127.0.0.1",
        port=free_port,
        register_bento=False,
    )
    hub_client = make_test_client(hub_app, port=free_port, raise_server_exceptions=False)
    unauth = http_request(hub_client, "POST", "/api/hub/events/publish", include_auth=False, json={"topic": "x"})
    assert unauth.status_code == 403 and "X-Bento-Token" in unauth.text
    authed = http_request(hub_client, "POST", "/api/hub/events/publish", json={"topic": "x"})
    assert authed.status_code == 200


@pytest.mark.e2e_tier3
@pytest.mark.wave_c
@pytest.mark.wave_b
@pytest.mark.feature("WC-03")
@pytest.mark.feature("WB-02")
@pytest.mark.feature("WC-04")
def test_t3_17_pep5_human_approval_toctou_and_atomic_hub_db(
    isolated_env: IsolatedBentoEnv,
) -> None:
    """T3-17: PEP-5 pending_approvals & TOCTOU SHA-256 (WC-03) + durable hub.db (WB-02) + ReceiptLedger (WC-04)."""
    from tanukura_bento import policy as policy_mod
    from tanukura_bento import receipts as receipts_mod

    ledger = receipts_mod.ReceiptLedger(bento_home=isolated_env.bento_home)
    engine = (getattr(policy_mod, "PolicyEngine", None) or policy_mod.CELPolicyPort)(
        bento_home=isolated_env.bento_home,
        receipt_ledger=ledger,
    )

    orig_params = {"target": "prod-cluster", "action": "delete_old_model"}
    decision = engine.evaluate(
        cartridge_id="model-mapper",
        method="tanukura.vault.v1/delete_artifact",
        taint_level="TRUSTED_USER",
        params=orig_params,
        require_human_approval=True,
    )
    assert decision.effect == "ALLOW_WITH_APPROVAL" or decision.error_code == -32015
    approval_id = getattr(decision, "approval_request_id", None)
    assert approval_id, "PEP-5 must yield approval_request_id"

    approve_cli = run_cli(["bento", "approve", str(approval_id)], env=isolated_env.env)
    assert approve_cli.returncode == 0, approve_cli.stderr

    # Parameter mutation (TOCTOU attack) MUST be rejected.
    tampered_params = {"target": "prod-cluster", "action": "delete_everything"}
    tampered_dec = engine.evaluate(
        cartridge_id="model-mapper",
        method="tanukura.vault.v1/delete_artifact",
        taint_level="TRUSTED_USER",
        params=tampered_params,
        approval_request_id=approval_id,
    )
    assert tampered_dec.effect == "DENY"

    # Exact original params succeed and emit ALLOW_WITH_APPROVAL receipt.
    ok_dec = engine.evaluate(
        cartridge_id="model-mapper",
        method="tanukura.vault.v1/delete_artifact",
        taint_level="TRUSTED_USER",
        params=orig_params,
        approval_request_id=approval_id,
    )
    assert ok_dec.effect in ("ALLOW", "ALLOW_WITH_APPROVAL")

    ledger.flush()
    receipts_db = isolated_env.bento_home / "receipts" / "receipts.db"
    assert receipts_db.is_file(), "WC-04 ReceiptLedger must persist PEP-5 receipts to receipts/receipts.db"
    with sqlite3.connect(receipts_db) as conn:
        receipt_rows = conn.execute("SELECT status, decision_effect FROM receipts").fetchall()
    assert len(receipt_rows) >= 2, f"Expected DENY (TOCTOU) + ALLOW_WITH_APPROVAL receipts, got {receipt_rows}"
    flat_receipts = " ".join(str(r) for r in receipt_rows).upper()
    assert "DENY" in flat_receipts and "ALLOW" in flat_receipts

    hub_db = isolated_env.bento_home / "control" / "hub.db"
    assert hub_db.is_file()
    with sqlite3.connect(hub_db) as conn:
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        approvals = conn.execute("SELECT approved_params_sha256 FROM pending_approvals").fetchall()
    assert approvals and approvals[0][0], "WB-02 durable hub.db must persist PEP-5 approved_params_sha256"


@pytest.mark.e2e_tier3
@pytest.mark.wave_b
@pytest.mark.wave_d
@pytest.mark.feature("WB-04")
@pytest.mark.feature("WD-01")
@pytest.mark.feature("WB-06")
def test_t3_18_keykeep_webweaver_dedup_and_bento_guard_secret_layer(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3-18: key-keep/web-weaver dedup & shims (WB-04) + Proprietary license (WB-06) + bento guard Layer 2 (WD-01)."""
    _ensure_repo_on_path("key-keep", monkeypatch)
    _ensure_repo_on_path("web-weaver", monkeypatch)

    import key_keep.store as kk_store
    import savage_web
    import web_weaver.vault as ww_vault

    assert hasattr(savage_web, "__file__")
    ww_repo = resolve_repo_path("web-weaver")
    assert not (ww_repo / "src" / "savage_web" / "credentials").exists(), (
        "Duplicated savage_web/credentials directory must not exist"
    )
    vault = ww_vault.default_web_vault(
        os_secrets_dir=isolated_env.bento_home / "secrets",
        shared_vault_dir=isolated_env.bento_home / "secrets" / "shared",
        use_os_native=False,
    )
    assert isinstance(vault, kk_store.KeyringVault)

    # Confirm both packages carry Proprietary license.
    for repo_name in ("key-keep", "web-weaver"):
        toml_data = tomllib.loads((resolve_repo_path(repo_name) / "pyproject.toml").read_text(encoding="utf-8"))
        lic = toml_data["project"]["license"]
        lic_text = lic["text"] if isinstance(lic, dict) else lic
        assert lic_text == "Proprietary"

    # Layer 2 bento guard secret/high-entropy interception on synthetic diff staged in a directory.
    guard_l2_dir = tmp_path / "guard_l2_repo"
    guard_l2_dir.mkdir(parents=True, exist_ok=True)
    leaky_file = guard_l2_dir / "leaky_patch.diff"
    synthetic_secret = (
        "-----BEGIN PRIVATE KEY-----\n"
        "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQDummyKey123456\n"
        "-----END PRIVATE KEY-----\n"
    )
    leaky_file.write_text(synthetic_secret, encoding="utf-8")

    guard_res = run_cli(
        ["bento", "guard", "scan-diff", "--path", str(guard_l2_dir), "--json"],
        env=isolated_env.env,
    )
    _, guard_data = _assert_cli_domain_failure_json(
        guard_res,
        label="T3-18 bento guard Layer 2",
        required_any_tokens=("GUARD_ERR_SECRET_DETECTED", "GUARD_ERR_"),
    )
    assert (
        guard_data.get("passed") is False
        or str(guard_data.get("verdict", "")).upper() in ("FAIL", "BLOCKED", "ERROR")
        or bool(guard_data.get("findings"))
    ), f"Expected structured Layer 2 failure verdict in guard JSON: {guard_data}"


@pytest.mark.e2e_tier3
@pytest.mark.wave_a
@pytest.mark.wave_d
@pytest.mark.wave_c
@pytest.mark.feature("WA-02")
@pytest.mark.feature("WD-04")
@pytest.mark.feature("WC-03")
def test_t3_19_installer_dual_version_and_untrusted_cartridge_quarantine(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3-19: Dual 0.0.x vs 1.0 installer (WA-02) + tampered cartridge.yaml blocked at PEP-1 (WD-04/WC-03)."""
    from tanukura_bento.code_puppy import plugin as plugin_mod

    home_1_0 = tmp_path / "cp_1_0"
    home_0_0 = tmp_path / "cp_0_0"

    with monkeypatch.context() as mp:
        _ensure_pax_on_path(mp)
        mp.setenv("TANUKURA_CODE_PUPPY_TARGET", "1.0")
        plugin_mod.install_into_code_puppy(puppy_home=home_1_0)

    monkeypatch.setattr(plugin_mod, "_detect_code_puppy_target_version", lambda *a, **kw: "0.0.x", raising=False)
    monkeypatch.setenv("TANUKURA_CODE_PUPPY_TARGET", "0.0.x")
    monkeypatch.setitem(sys.modules, "pydantic_ai_pax", None)
    plugin_mod.install_into_code_puppy(puppy_home=home_0_0)

    assert not is_legacy_plugin_dir(home_1_0 / "plugins" / "tanukura")
    assert is_legacy_plugin_dir(home_0_0 / "plugins" / "tanukura")

    # Copy model-mapper manifest to temp cartridge dir and tamper permissions without re-signing cartridge.sig.
    mm_src = resolve_repo_path("model-mapper")
    tampered_dir = tmp_path / "tampered-mm"
    tampered_dir.mkdir(parents=True)
    for fname in ("cartridge.yaml", "cartridge.sig", "sbom.cdx.json"):
        src_file = mm_src / fname
        assert src_file.is_file(), f"Missing {src_file}"
        (tampered_dir / fname).write_bytes(src_file.read_bytes())

    orig_yaml = (tampered_dir / "cartridge.yaml").read_text(encoding="utf-8")
    (tampered_dir / "cartridge.yaml").write_text(
        orig_yaml + "\n# tamper_marker: network_egress=true\n",
        encoding="utf-8",
    )

    from tanukura_bento import policy as policy_mod

    verify_fn = getattr(policy_mod, "verify_cartridge_trust", None)
    if callable(verify_fn):
        with pytest.raises((ValueError, PermissionError, RuntimeError)):
            verify_fn(tampered_dir)
    else:
        conform_res = run_cli(["bento", "conform", str(tampered_dir), "--json"], env=isolated_env.env)
        _, conform_data = _assert_cli_domain_failure_json(
            conform_res,
            label="T3-19 bento conform tampered manifest",
            required_any_tokens=("C-02", "MANIFEST_MODIFIED", "BENTO_ERR_CARTRIDGE_UNTRUSTED", "UNTRUSTED", "SIG", "FAIL"),
        )
        assert conform_data.get("checks"), f"Expected structured 'checks' in conform JSON: {conform_data}"


@pytest.mark.e2e_tier3
@pytest.mark.wave_a
@pytest.mark.wave_c
@pytest.mark.feature("WA-03")
@pytest.mark.feature("WC-04")
@pytest.mark.feature("WC-02")
def test_t3_20_bug1_event_bus_and_hlc_monotonic_outbox(
    isolated_env: IsolatedBentoEnv,
) -> None:
    """T3-20: BentoEvent payload (WA-03) + DUR-09 HLC monotonicity + DUR-10 sink_outbox_cursors (WC-04/WC-02)."""
    from tanukura_bento import receipts as receipts_mod
    from tanukura_bento.bus import BentoEventBus
    from tanukura_bento.code_puppy.catalog import read_recent_bento_events

    bus = BentoEventBus(db_path=isolated_env.bento_home / "events.db")
    bus.publish("model.verified", source_app="model-mapper", payload={"sha256": "abc123"}, push_to_peers=False)
    events = read_recent_bento_events(limit=5)
    assert events and events[-1]["payload"]["sha256"] == "abc123"

    # DUR-09: simulate 6000ms backward wall-clock jump in HLC and assert strict (wall_ms, logical) monotonicity.
    clock_ms = 1_700_000_010_000
    ledger = receipts_mod.ReceiptLedger(
        bento_home=isolated_env.bento_home,
        wall_clock_ms=lambda: clock_ms,
    )
    r1 = ledger.append_event_receipt(topic="model.verified", payload={"seq_check": 1})
    clock_ms -= 6_000  # Backward jump > 5000ms
    r2 = ledger.append_event_receipt(topic="model.verified", payload={"seq_check": 2})

    assert (r2.hlc_wall_ms, r2.hlc_logical) > (r1.hlc_wall_ms, r1.hlc_logical)
    assert "RISK-CLOCK-SKEW" in str(getattr(r2, "flags", ())) or getattr(r2, "clock_skew_detected", False)

    # DUR-10: verify sink_outbox_cursors persists unacknowledged seq in control/hub.db.
    hub_db = isolated_env.bento_home / "control" / "hub.db"
    assert hub_db.is_file()
    with sqlite3.connect(hub_db) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert "sink_outbox_cursors" in tables


@pytest.mark.e2e_tier3
@pytest.mark.wave_a
@pytest.mark.wave_d
@pytest.mark.wave_c
@pytest.mark.feature("WA-04")
@pytest.mark.feature("WD-02")
@pytest.mark.feature("WC-01")
def test_t3_21_entry_point_dedup_and_dependency_graph_skew(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    """T3-21: Entry-point dedup (WA-04) + bento graph --check Max-1-Minor-Version Skew (WD-02) + Spec (WC-01)."""
    # Confirm zero competing code_puppy.plugins entry points across all repos except tanukura-bento-suite.
    competing: list[str] = []
    for repo in ALL_12_REPOS:
        if repo == "tanukura-bento-suite":
            continue
        pyproject = resolve_repo_path(repo) / "pyproject.toml"
        if not pyproject.is_file():
            continue
        eps = tomllib.loads(pyproject.read_text(encoding="utf-8")).get("project", {}).get("entry-points", {})
        if eps.get("code_puppy.plugins"):
            competing.append(repo)
    assert competing == [], f"Competing code_puppy.plugins entry points found: {competing}"

    # WC-01: verify tanukura-spec exposes Tier-1 capability contracts & CartridgeManifest before graph skew check.
    spec_mod = None
    for mod_name in ("tanukura_bento.spec", "tanukura_spec"):
        try:
            spec_mod = importlib.import_module(mod_name)
            break
        except ModuleNotFoundError:
            continue
    assert spec_mod is not None, "Expected tanukura_bento.spec / tanukura_spec for WC-01"
    contracts = getattr(spec_mod, "TIER1_CAPABILITIES", None) or getattr(spec_mod, "CAPABILITY_CONTRACTS", None)
    assert contracts and "tanukura.vault.v1" in contracts
    assert hasattr(spec_mod, "CartridgeManifest")

    ok_res = run_cli(["bento", "graph", "--check", "--json"], env=isolated_env.env)
    assert ok_res.returncode == 0, ok_res.stderr
    graph_data = _parse_json_output(ok_res.stdout)
    assert graph_data.get("skew_errors", []) == []

    # Synthetic >1 minor version skew fixture (0.1.0 vs 0.3.0) must trigger SKEW_ERR_MINOR failure.
    skew_manifest = tmp_path / "skew_graph.json"
    skew_manifest.write_text(
        json.dumps(
            {
                "tanukura-spec": "0.1.0",
                "packages": {
                    "model-mapper": {"tanukura-spec": "0.1.0"},
                    "pr-proctor": {"tanukura-spec": "0.3.0"},
                },
            }
        ),
        encoding="utf-8",
    )
    bad_res = run_cli(
        ["bento", "graph", "--check", "--input", str(skew_manifest), "--json"],
        env=isolated_env.env,
    )
    _assert_cli_domain_failure(
        bad_res,
        label="T3-21 bento graph skew",
        required_any_tokens=("SKEW_ERR_MINOR",),
    )


@pytest.mark.e2e_tier3
@pytest.mark.wave_a
@pytest.mark.wave_c
@pytest.mark.feature("WA-07")
@pytest.mark.feature("WA-05")
@pytest.mark.feature("WC-03")
def test_t3_22_tui_settings_persist_and_cel_policy_reload(
    isolated_env: IsolatedBentoEnv,
    fake_pax_host: FakePaxHost,
    fake_settings_store: FakeSettingsStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3-22: tanukura_tui/pax persistence (WA-07) + live reload (WA-05) + CEL bundle epoch rollback check (WC-03)."""
    _ensure_repo_on_path("tanukura-tui", monkeypatch)
    from tanukura_tui.pax import TanukuraTuiSettingsSource

    # Check dependency floor pins in tanukura-bento-suite and tanukura-tools/chroma-canon.
    for pyproject_path in (
        resolve_repo_path("tanukura-bento-suite") / "pyproject.toml",
        resolve_tool_path("chroma-canon") / "pyproject.toml",
    ):
        text = pyproject_path.read_text(encoding="utf-8")
        assert re.search(r"pydantic>=\s*2\.10", text), f"Missing pydantic>=2.10 pin in {pyproject_path}"

    source = TanukuraTuiSettingsSource(fake_pax_host)
    rows = {r.key: r for r in source.rows()}
    assert "theme" in rows and "look_style" in rows
    source.apply(rows["theme"], "sumi-e")
    source.apply(rows["look_style"], "seigaiha")
    run_async(fake_pax_host.plugins.reload("tanukura"))
    assert "tanukura" in fake_pax_host.plugins.reloaded_names
    assert fake_settings_store.overrides() or fake_settings_store.plugins() or fake_pax_host._settings

    # CEL bundle rollback protection (min_accepted_bundle_epoch).
    from tanukura_bento import policy as policy_mod

    engine = (getattr(policy_mod, "PolicyEngine", None) or policy_mod.CELPolicyPort)(
        bento_home=isolated_env.bento_home,
    )
    engine.load_signed_bundle({"bundle_epoch": 5, "rules": []})
    with pytest.raises((ValueError, PermissionError, RuntimeError)):
        engine.load_signed_bundle({"bundle_epoch": 3, "rules": []})


@pytest.mark.e2e_tier3
@pytest.mark.wave_b
@pytest.mark.wave_d
@pytest.mark.feature("WB-05")
@pytest.mark.feature("WD-01")
@pytest.mark.feature("WD-02")
def test_t3_23_clean_room_seed_export_and_eval_adversarial_guard(
    isolated_env: IsolatedBentoEnv,
    external_caps: ExternalCapabilities,
    tmp_path: Path,
) -> None:
    """T3-23: Zone 0 SEED_* export (WB-05) + guard Layer 3 concept-cluster (WD-01) + eval KL drift canary (WD-02)."""
    private_repo = resolve_repo_path("tanukura-suite-private")
    private_hits = list(private_repo.rglob("*seed*")) + list(private_repo.rglob("*SEED*"))
    assert private_hits or "SEED_PRODUCTS" in (private_repo / "playbooks" / "00_ip_guardrails_and_clean_room_opsec.md").read_text(encoding="utf-8")

    # Layer 3 concept-cluster detection on paraphrased Zone 0 strategy text staged in a directory.
    guard_l3_dir = tmp_path / "guard_l3_repo"
    guard_l3_dir.mkdir(parents=True, exist_ok=True)
    paraphrase = guard_l3_dir / "paraphrase_leak.md"
    paraphrase.write_text(
        "Confidential internal proprietary pricing moat and secret enterprise wedge strategy roadmap.",
        encoding="utf-8",
    )
    guard_res = run_cli(
        ["bento", "guard", "scan-diff", "--path", str(guard_l3_dir), "--json"],
        env=isolated_env.env,
    )
    _, guard_data = _assert_cli_domain_failure_json(
        guard_res,
        label="T3-23 bento guard Layer 3",
        required_any_tokens=(
            "GUARD_WARN_SEMANTIC_PARAPHRASE",
            "GUARD_ERR_LEXICAL_DENYLIST",
            "GUARD_WARN_",
            "GUARD_ERR_",
        ),
    )
    assert (
        guard_data.get("passed") is False
        or str(guard_data.get("verdict", "")).upper() in ("FAIL", "WARN", "BLOCKED", "ERROR")
        or bool(guard_data.get("findings"))
    ), f"Expected structured Layer 3 failure verdict in guard JSON: {guard_data}"

    # KL divergence > 0.05 silent provider drift canary in bento eval --certify.
    eval_cmd = ["bento", "eval", "--certify", "--simulate-kl-drift", "0.12", "--json"]
    if not external_caps.has_llm_key:
        eval_cmd.append("--offline-mock")
    canary_res = run_cli(eval_cmd, env=isolated_env.env)
    _assert_cli_domain_failure(
        canary_res,
        label="T3-23 bento eval canary",
        required_any_tokens=("MODEL_PROVIDER_SILENT_DRIFT",),
    )


@pytest.mark.e2e_tier3
@pytest.mark.wave_b
@pytest.mark.wave_d
@pytest.mark.feature("WB-06")
@pytest.mark.feature("WD-02")
@pytest.mark.feature("WD-04")
def test_t3_24_licensing_sbom_conform_c02_and_signed_cartridges(
    isolated_env: IsolatedBentoEnv,
    tmp_path: Path,
) -> None:
    """T3-24: Protective license split (WB-06) + conform C-02 SBOM check (WD-02) + signed flagships (WD-04)."""
    # Verify Playbooks 05 & 06 document protective AGPL/Proprietary split vs Apache-2.0 spec/sockets.
    pb_dir = resolve_repo_path("tanukura-suite-private") / "playbooks"
    pb05 = (pb_dir / "05_enterprise_commercialization_and_licensing.md").read_text(encoding="utf-8")
    pb06 = (pb_dir / "06_execution_roadmap_and_strangler_refactor.md").read_text(encoding="utf-8")
    assert "Apache-2.0" in pb05 and "AGPL-3.0" in pb05
    assert "Apache-2.0" in pb06

    for flagship in ("model-mapper", "pr-proctor", "stream-steward"):
        repo_path = resolve_repo_path(flagship)
        assert (repo_path / "cartridge.yaml").is_file()
        assert (repo_path / "cartridge.sig").is_file()
        sbom = json.loads((repo_path / "sbom.cdx.json").read_text(encoding="utf-8"))
        assert sbom.get("bomFormat") == "CycloneDX"

        c_res = run_cli(["bento", "conform", str(repo_path), "--checks", "C-02", "--json"], env=isolated_env.env)
        assert c_res.returncode == 0, f"{flagship} failed C-02: {c_res.stdout}\n{c_res.stderr}"

    # An Apache-2.0 package containing AGPL-3.0-only dependency in sbom.cdx.json MUST fail C-02.
    bad_pkg = tmp_path / "apache-with-agpl"
    bad_pkg.mkdir()
    (bad_pkg / "cartridge.yaml").write_text("id: bad-pkg\nversion: 0.1.0\nlicense: Apache-2.0\n", encoding="utf-8")
    (bad_pkg / "sbom.cdx.json").write_text(
        json.dumps({"bomFormat": "CycloneDX", "components": [{"name": "evil", "licenses": [{"license": {"id": "AGPL-3.0-only"}}]}]}),
        encoding="utf-8",
    )
    bad_c02 = run_cli(["bento", "conform", str(bad_pkg), "--checks", "C-02", "--json"], env=isolated_env.env)
    _, bad_c02_data = _assert_cli_domain_failure_json(
        bad_c02,
        label="T3-24 bento conform C-02",
        required_any_tokens=("C-02", "AGPL", "LICENSE", "FAIL"),
    )
    assert bad_c02_data.get("checks"), f"Expected structured 'checks' in conform C-02 JSON: {bad_c02_data}"


@pytest.mark.e2e_tier3
@pytest.mark.wave_b
@pytest.mark.wave_c
@pytest.mark.wave_d
@pytest.mark.feature("WB-03")
@pytest.mark.feature("WC-02")
@pytest.mark.feature("WD-02")
def test_t3_25_stdio_16mib_cap_and_poison_pill_c13_isolation(
    isolated_env: IsolatedBentoEnv,
) -> None:
    """T3-25: 16 MiB frame cap -32090 (WB-03) + poison-pill -32091 (WC-02) + conform C-04/C-13 (WD-02)."""
    oversized_payload = {"jsonrpc": "2.0", "id": 1, "method": "x", "params": {"blob": "A" * MAX_FRAME_BYTES}}
    with pytest.raises(WireProtocolError) as exc_info:
        frame_message(oversized_payload)
    assert exc_info.value.code == BENTO_ERR_PROTOCOL_CORRUPTION

    oversized_header = f"Content-Length: {MAX_FRAME_BYTES + 1}\r\n\r\n{{}}".encode("ascii")
    with pytest.raises(WireProtocolError) as parse_exc:
        parse_framed_messages(oversized_header)
    assert parse_exc.value.code == BENTO_ERR_PROTOCOL_CORRUPTION

    # Verify HTTP /mcp also rejects >16 MiB with 413 + -32090.
    from tanukura_bento.mcp_server import create_standalone_mcp_http_app

    mcp_client = make_test_client(create_standalone_mcp_http_app(), raise_server_exceptions=False)
    too_big = http_request(
        mcp_client,
        "POST",
        "/mcp",
        headers={"Content-Length": str(MAX_FRAME_BYTES + 10)},
        data=b"{}",
    )
    assert too_big.status_code == 413
    assert too_big.json()["error"]["code"] == BENTO_ERR_PROTOCOL_CORRUPTION

    # Verify poison-pill quarantine (-32091 BENTO_ERR_POISON_INPUT) & conform C-04/C-13.
    from tanukura_bento import bentod as bentod_mod

    quarantine_cls = bentod_mod.PoisonPillTracker
    tracker = quarantine_cls(bento_home=isolated_env.bento_home)
    bad_hash = hashlib.sha256(b"crashing-payload").hexdigest()
    tracker.record_crash(cartridge_id="model-mapper", input_sha256=bad_hash)
    tracker.record_crash(cartridge_id="model-mapper", input_sha256=bad_hash)
    assert tracker.is_quarantined(cartridge_id="model-mapper", input_sha256=bad_hash)
    healthy_hash = hashlib.sha256(b"healthy-payload").hexdigest()
    assert not tracker.is_quarantined(cartridge_id="model-mapper", input_sha256=healthy_hash)

    conform_ok = run_cli(
        ["bento", "conform", str(resolve_repo_path("model-mapper")), "--checks", "C-04,C-13", "--json"],
        env=isolated_env.env,
        timeout=60.0,
    )
    assert conform_ok.returncode == 0, f"bento conform C-04/C-13 failed: {conform_ok.stdout}\n{conform_ok.stderr}"
    conform_payload = _parse_json_output(conform_ok.stdout)
    assert "C-04" in str(conform_payload) and "C-13" in str(conform_payload)


@pytest.mark.e2e_tier3
@pytest.mark.wave_d
@pytest.mark.wave_c
@pytest.mark.feature("WD-03")
@pytest.mark.feature("WD-04")
@pytest.mark.feature("WC-05")
def test_t3_26_vm_vanguard_auto_yield_and_sockets_console_telemetry(
    isolated_env: IsolatedBentoEnv,
    external_caps: ExternalCapabilities,
    free_port: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3-26: vm-vanguard memory reclaim & axiom-arbiter sandbox (WD-03) + Auto-Yield (WD-04) + telemetry/dash (WC-05)."""
    _ensure_tool_on_path("vm-vanguard", monkeypatch)
    _ensure_repo_on_path("pr-proctor", monkeypatch)

    from vm_vanguard.bento_bridge import VmVanguardBentoBridge, create_vm_vanguard_app
    from vm_vanguard.manager import VmVanguardManager

    from tanukura_bento.bus import BentoEventBus
    from tanukura_bento.code_puppy.dashboard import render_code_puppy_dashboard_snapshot

    bus = BentoEventBus(db_path=isolated_env.bento_home / "events.db")
    mgr = VmVanguardManager(db_path=isolated_env.tmp_dir / "vm_t3_26.db")
    bridge = VmVanguardBentoBridge(mgr, host="127.0.0.1", port=free_port, event_bus=bus)
    vv_client = make_test_client(
        create_vm_vanguard_app(manager=mgr, bridge=bridge, host="127.0.0.1", port=free_port, register_bento=False),
        port=free_port,
    )
    evt_resp = http_request(
        vv_client,
        "POST",
        "/api/bento/events",
        json={"topic": "cluster.busy", "source_app": "model-mapper", "payload": {"vram_pressure": 0.94}},
    )
    assert evt_resp.status_code == 200
    evt_data = evt_resp.json()
    assert evt_data.get("accepted") is True
    assert evt_data.get("topic") == "cluster.busy"

    inbox_resp = http_request(vv_client, "GET", "/api/bento/inbox", include_auth=False)
    assert inbox_resp.status_code == 200
    assert any(e.get("topic") == "cluster.busy" for e in inbox_resp.json().get("events", []))

    reclaim_resp = http_request(
        vv_client,
        "POST",
        "/api/vms/memory/reclaim",
        json={"reason": "cluster.busy", "only_auto_yieldable": True},
    )
    assert reclaim_resp.status_code == 200
    assert "reclaimed_ram_mb" in reclaim_resp.json()

    # WD-03: axiom-arbiter Track B numerical sandbox inside vm-vanguard (gated on absent smolvm/docker).
    _ensure_tool_on_path("axiom-arbiter", monkeypatch)
    import axiom_arbiter  # type: ignore[import-not-found]

    from tanukura_bento import telemetry as telemetry_mod

    runner = None
    if external_caps.smolvm is None and external_caps.docker is None:
        runner = lambda cmd: mock_smolvm_sandbox(  # noqa: E731
            cmd,
            network_egress="deny_all",
            taint_level="UNTRUSTED_EXTERNAL",
            caps=external_caps,
        )
    if hasattr(axiom_arbiter, "run_tensor_sandbox"):
        sb_res = axiom_arbiter.run_tensor_sandbox(
            "import math; print(math.isfinite(1.0))",
            **({"sandbox_runner": runner} if runner is not None else {}),
        )
    else:
        from axiom_arbiter import tensor_sandbox  # type: ignore[import-not-found]

        sb_res = tensor_sandbox.run_numerical_verification(
            script_src="import math; print(math.isfinite(1.0))",
            hypotheses=[],
            seed=42,
            sandbox_runner=runner,
        )
    assert sb_res.network_egress == "deny_all"
    assert sb_res.taint_level == "UNTRUSTED_EXTERNAL"

    # WD-04: Auto-Yield contract metadata across all 3 flagship cartridges.
    for flagship in ("model-mapper", "pr-proctor", "stream-steward"):
        yaml_text = (resolve_repo_path(flagship) / "cartridge.yaml").read_text(encoding="utf-8")
        assert "auto_yield" in yaml_text

    # WC-05: Record live telemetry sample & verify dashboard Spark snapshot reflects live state.
    telemetry_store = telemetry_mod.TelemetryStore(bento_home=isolated_env.bento_home)
    telemetry_store.record_metric(
        cartridge_id="model-mapper",
        metric_name="vram_pressure",
        value=0.94,
        tags={"node": "e2e-spark-reclaim"},
    )
    spark_writer = getattr(telemetry_mod, "record_spark_telemetry", None) or getattr(
        telemetry_mod, "record_telemetry_sample", None
    )
    if callable(spark_writer):
        spark_writer(
            bento_home=isolated_env.bento_home,
            node_name="e2e-t3-26-spark",
            decode_tok_s=912.5,
            prefill_tok_s=12000.0,
        )
    dash_out = render_code_puppy_dashboard_snapshot(
        puppy_home=isolated_env.puppy_home,
        plain=True,
        view_index=2,
    )
    assert (
        "e2e-t3-26-spark" in dash_out
        or "e2e-spark-reclaim" in dash_out
        or "cluster.busy" in dash_out
        or "model-mapper" in dash_out
    ), f"Expected live telemetry/event in dashboard Spark snapshot, got: {dash_out[:400]!r}"


@pytest.mark.e2e_tier3
@pytest.mark.wave_b
@pytest.mark.wave_c
@pytest.mark.feature("WB-02")
@pytest.mark.feature("WC-04")
@pytest.mark.feature("WB-03")
def test_t3_27_atomic_ledger_segment_sealing_and_offline_verify(
    isolated_env: IsolatedBentoEnv,
) -> None:
    """T3-27: AtomicFileWriter (WB-02) + Merkle segment .jsonl.zst rotation & offline verify (WC-04) + containment (WB-03)."""
    from tanukura_bento import receipts as receipts_mod
    from tanukura_bento.runtime import run_contained_subprocess

    ledger = receipts_mod.ReceiptLedger(bento_home=isolated_env.bento_home)
    for idx in range(12):
        ledger.append_event_receipt(topic="e2e.batch", payload={"idx": idx})
    segment_path = ledger.seal_segment()
    assert segment_path.is_file()
    assert segment_path.name.endswith(".jsonl.zst")
    assert not list(segment_path.parent.glob("*.tmp"))

    trust_root = isolated_env.bento_home / "receipts" / "trust_root.jws"
    assert trust_root.is_file()

    verify_ok = run_cli(
        ["bento", "receipts", "verify", "--ledger", str(isolated_env.bento_home / "receipts"), "--trust-root", str(trust_root)],
        env=isolated_env.env,
    )
    assert verify_ok.returncode == 0, verify_ok.stderr

    # Tamper 1 byte inside sealed segment and verify offline verifier rejects loudly.
    raw = bytearray(segment_path.read_bytes())
    raw[-1] ^= 0xFF
    segment_path.write_bytes(bytes(raw))

    verify_bad = run_cli(
        ["bento", "receipts", "verify", "--ledger", str(isolated_env.bento_home / "receipts"), "--trust-root", str(trust_root)],
        env=isolated_env.env,
    )
    _assert_cli_domain_failure(
        verify_bad,
        label="T3-27 bento receipts verify tampered",
        required_any_tokens=("VERIFY_ERR", "tamper", "corrupt", "invalid", "mismatch", "hash", "signature", "zstd"),
    )

    # Verify DUR-06 process-tree containment cleans up child + grandchild processes on timeout.
    py_exe = repo_python_executable("tanukura-bento-suite")
    child_code = "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); time.sleep(30)"
    with pytest.raises(subprocess.TimeoutExpired):
        run_contained_subprocess([str(py_exe), "-c", child_code], timeout_sec=0.4)
