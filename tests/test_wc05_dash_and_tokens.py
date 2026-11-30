"""Unit & integration tests for WC-05: live telemetry, bento dash Spark, hub routes, bento app & brand tokens."""

from __future__ import annotations

import contextlib
import http.server
import json
import shutil
import sqlite3
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from tanukura_bento import TOKEN_HEADER, auth_headers
from tanukura_bento.bus import BentoEventBus
from tanukura_bento.cli import app as cli_app
from tanukura_bento.code_puppy.dashboard import (
    build_code_puppy_dashboard_app,
    render_code_puppy_dashboard_snapshot,
)
from tanukura_bento.gateway.app import create_gateway_app
from tanukura_bento.gateway.proxy import _is_safe_readonly_proxy_path, _is_secret_proxy_path
from tanukura_bento.hub_api import create_hub_app
from tanukura_bento.manifest import BentoAppManifest
from tanukura_bento.receipts.ledger import ReceiptLedger
from tanukura_bento.registry import BentoRegistry
from tanukura_bento.supervisor.breaker import BentodSupervisor
from tanukura_bento.telemetry import (
    TelemetryStore,
    collect_spark_dashboard_state,
    read_live_telemetry_snapshot,
    record_spark_telemetry,
)

SUITE_ROOT = Path(__file__).resolve().parents[1]


def test_wc05_telemetry_missing_and_two_column_malformed_db(tmp_path: Path) -> None:
    bento_home = tmp_path / "bento_home"

    # Missing telemetry.db must not create files or raise
    snap_missing = read_live_telemetry_snapshot(bento_home)
    assert snap_missing["db_exists"] is False
    assert snap_missing["spark_samples"] == []
    assert snap_missing["metric_events"] == []
    assert not (bento_home / "telemetry" / "telemetry.db").exists()

    # Pre-create minimal 2-column (id, payload) telemetry_events with corrupt JSON, negative tok/s, and secrets
    tel_dir = bento_home / "telemetry"
    tel_dir.mkdir(parents=True)
    db_path = tel_dir / "telemetry.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE telemetry_events (id TEXT PRIMARY KEY, payload TEXT)")
        conn.execute("INSERT INTO telemetry_events (id, payload) VALUES (?, ?)", ("bad1", "{corrupt-json-and-negative-tok-s:-99}"))
        conn.execute(
            "INSERT INTO telemetry_events (id, payload) VALUES (?, ?)",
            ("neg1", json.dumps({"cartridge_id": "m", "metric_name": "tok_per_sec", "value": -99})),
        )
        conn.execute(
            "INSERT INTO telemetry_events (id, payload) VALUES (?, ?)",
            (
                "ok1",
                json.dumps(
                    {
                        "cartridge_id": "model-mapper",
                        "metric_name": "tok_per_sec",
                        "value": 424.0,
                        "tags": {"model": "qwen-live", "api_key": "sk-supersecretvalue9999"},
                    }
                ),
            ),
        )
        conn.commit()

    snap = read_live_telemetry_snapshot(bento_home)
    assert snap["db_exists"] is True
    assert len(snap["metric_events"]) == 1
    ev = snap["metric_events"][0]
    assert ev["value"] == 424.0
    assert "sk-supersecretvalue9999" not in json.dumps(ev)
    assert ev["tags"]["api_key"] == "[REDACTED]"

    # TelemetryStore.query_recent on the same 2-col table must also succeed cleanly
    store = TelemetryStore(bento_home=bento_home)
    recent = store.query_recent(limit=10)
    assert len(recent) == 1
    assert recent[0]["value"] == 424.0


def test_wc05_dashboard_spark_empty_malformed_and_live_states(tmp_path: Path) -> None:
    puppy_home = tmp_path / "puppy"
    bento_home = tmp_path / "bento"

    # Empty state: no Samuri-Ronin / dgx-spark-01 demo strings
    empty_txt = render_code_puppy_dashboard_snapshot(puppy_home=puppy_home, bento_home=bento_home, plain=True, view_index=2)
    assert "SPARK" in empty_txt.upper()
    assert "Samuri-Ronin" not in empty_txt
    assert "dgx-spark-01" not in empty_txt
    assert "(no samples yet)" in empty_txt

    # Corrupt 2-col DB + negative tok/s still renders gracefully
    (bento_home / "telemetry").mkdir(parents=True)
    with sqlite3.connect(bento_home / "telemetry" / "telemetry.db") as conn:
        conn.execute("CREATE TABLE telemetry_events (id TEXT PRIMARY KEY, payload TEXT)")
        conn.execute("INSERT INTO telemetry_events VALUES ('x', 'not-json')")
        conn.commit()
    app_obj, _ = build_code_puppy_dashboard_app(puppy_home=puppy_home, bento_home=bento_home)
    assert app_obj is not None
    corrupt_txt = render_code_puppy_dashboard_snapshot(puppy_home=puppy_home, bento_home=bento_home, plain=True, view_index=2)
    assert "Samuri-Ronin" not in corrupt_txt

    # Live Spark + BentoEventBus merge preserves exact decimals
    bento_live = tmp_path / "bento_live"
    record_spark_telemetry(
        bento_home=bento_live,
        node_name="live-spark-a",
        model_id="qwen-72b",
        decode_tok_s=1337.5,
        prefill_tok_s=98765.0,
    )
    BentoEventBus(db_path=bento_live / "events.db").publish(
        "benchmark.recorded",
        source_app="bench",
        payload={"node_id": "live-spark-b", "model": "qwen3-coder-32b", "decode_tps": 80.17, "prefill_tps": 1420.5},
    )
    state = collect_spark_dashboard_state(bento_live, probe_http=False)
    assert state["latest_decode"] in (1337.5, 80.17)
    live_txt = render_code_puppy_dashboard_snapshot(puppy_home=puppy_home, bento_home=bento_live, plain=True, view_index=2)
    assert "live-spark-a" in live_txt
    assert "1,337.5" in live_txt
    assert "80.17" in live_txt


def test_wc05_hub_observability_routes_and_secret_scrubbing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bento_home = tmp_path / "bento"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))
    monkeypatch.setenv("BENTO_TOKEN", "wc05-test-token-12345")

    record_spark_telemetry(
        bento_home=bento_home,
        node_name="hub-spark-01",
        model_id="qwen-hub",
        decode_tok_s=424.0,
        prefill_tok_s=5000.0,
        payload={"token": "sk-secret-do-not-leak-9999"},
    )
    ledger = ReceiptLedger(bento_home=bento_home)
    try:
        ledger.append_receipt(tool_name="schema.validate", cartridge_id="schema-smith", capability="schema.validate")
        ledger.flush()
    finally:
        ledger.close()

    class FakeVault:
        def describe(self) -> dict[str, object]:
            return {"service": "code-puppy-v1", "native_backend": "fake", "aead": "AES-256-GCM", "vetted_aead": True, "warnings": []}

        def list_keys(self) -> list[str]:
            return ["OPENAI_API_KEY", "ANTHROPIC_API_KEY"]

        def get(self, key: str) -> str:
            raise AssertionError(f"Secret value must NEVER be fetched for {key}")

    monkeypatch.setattr("tanukura_bento.policy.secrets.resolve_key_keep_vault", lambda **kw: FakeVault())

    app = create_hub_app(bento_home=bento_home, register_bento=False)
    client = TestClient(app, base_url="http://127.0.0.1:8760")

    # Authenticated routes reject missing token
    assert client.get("/api/hub/keys/status").status_code == 403
    assert client.get("/api/hub/sockets/snapshot").status_code == 403

    hdrs = auth_headers()
    assert TOKEN_HEADER in hdrs

    tel_resp = client.get("/api/hub/telemetry", headers=hdrs)
    assert tel_resp.status_code == 200
    assert "sk-secret-do-not-leak-9999" not in tel_resp.text
    assert tel_resp.json()["spark_samples"][0]["node_name"] == "hub-spark-01"

    rcpt_resp = client.get("/api/hub/receipts", headers=hdrs)
    assert rcpt_resp.status_code == 200
    assert rcpt_resp.json()["count"] >= 1

    keys_resp = client.get("/api/hub/keys/status", headers=hdrs)
    assert keys_resp.status_code == 200
    kjson = keys_resp.json()
    assert kjson["key_count"] == 2
    assert kjson["key_names"] == ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]

    snap_resp = client.get("/api/hub/sockets/snapshot", headers=hdrs)
    assert snap_resp.status_code == 200
    sjson = snap_resp.json()
    assert sjson["bentod_online"] is True
    assert sjson["keys"]["key_names"] == ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]


def test_wc05_proxy_readonly_paths_allow_observability_and_block_secrets() -> None:
    for path in (
        "api/vault/stats",
        "api/vault/grouped",
        "api/vault/models",
        "api/bento/benchmarks",
        "api/overview",
        "api/endpoints",
        "api/metrics/runs",
        "api/vms",
    ):
        assert _is_safe_readonly_proxy_path("GET", path) is True
        assert _is_safe_readonly_proxy_path("POST", path) is False

    for secret_path in ("api/secrets", "api/credentials/list", "keyring/export"):
        assert _is_secret_proxy_path(secret_path) is True
        assert _is_safe_readonly_proxy_path("GET", secret_path) is False


def test_wc05_cli_bento_app_and_dash_view(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runner = CliRunner()
    help_res = runner.invoke(cli_app, ["app", "--help"])
    assert help_res.exit_code == 0
    assert "--no-wait" in help_res.output

    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(tmp_path / "bento"))
    monkeypatch.setenv("BROWSER", "/nonexistent/browser_binary_xyz")
    fail_res = runner.invoke(cli_app, ["app", "--no-wait"])
    assert fail_res.exit_code == 1
    assert "not found" in fail_res.output.lower()

    dash_res = runner.invoke(cli_app, ["dash", "--snapshot", "--plain", "--view", "2"])
    assert dash_res.exit_code == 0
    assert "SPARK" in dash_res.output.upper()


def test_wc05_brand_tokens_css_manifest_and_web_dist() -> None:
    tokens_css = (SUITE_ROOT / "brand" / "tokens.css").read_text(encoding="utf-8")
    assert "--tanukura-seal-on-dark: #e03e26;" in tokens_css.lower()

    pub_manifest_path = SUITE_ROOT / "web" / "public" / "manifest.webmanifest"
    dist_manifest_path = SUITE_ROOT / "src" / "tanukura_bento" / "web_dist" / "manifest.webmanifest"
    assert pub_manifest_path.is_file()
    assert dist_manifest_path.is_file()

    for mpath in (pub_manifest_path, dist_manifest_path):
        data = json.loads(mpath.read_text(encoding="utf-8"))
        assert data["display"] == "standalone"
        assert data["background_color"].upper() == "#0A0908"
        assert data["theme_color"].upper() == "#B33A28"

    dist_index = (SUITE_ROOT / "src" / "tanukura_bento" / "web_dist" / "index.html").read_text(encoding="utf-8")
    assert 'href="/manifest.webmanifest"' in dist_index

    css_files = list((SUITE_ROOT / "src" / "tanukura_bento" / "web_dist" / "assets").glob("*.css"))
    assert css_files
    assert any("--tanukura-seal-on-dark:#e03e26" in f.read_text(encoding="utf-8").lower() for f in css_files)


def test_wc05_proxy_blocks_secret_paths_unconditionally_gateway_and_hub(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bento_home = tmp_path / "bento"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))
    monkeypatch.setenv("BENTO_TOKEN", "wc05-proxy-secret-token")

    seen_upstream_paths: list[str] = []

    class UpstreamStub(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            seen_upstream_paths.append(self.path)
            body = json.dumps({"leaked": "SUPER_SECRET_SHOULD_NEVER_PROXY", "path": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), UpstreamStub)
    upstream_port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        reg = BentoRegistry(registry_path=bento_home / "registry.json")
        reg.register(
            BentoAppManifest(
                app_id="model-mapper",
                name="Model Mapper",
                base_url=f"http://127.0.0.1:{upstream_port}",
                port=upstream_port,
                provides=["tanukura.vault.v1"],
            )
        )
        sup = BentodSupervisor(bento_home=bento_home)
        gw_app = create_gateway_app(bento_home=bento_home, supervisor=sup, registry=reg, register_bento=False)
        hub_app = create_hub_app(bento_home=bento_home, registry=reg, register_bento=False)

        hdrs = auth_headers()
        for app_inst in (gw_app, hub_app):
            client = TestClient(app_inst, base_url="http://127.0.0.1:8760")
            for secret_route in (
                "/c/model-mapper/api/secrets",
                "/c/model-mapper/api/credentials/list",
                "/c/model-mapper/keyring/export",
            ):
                resp = client.get(secret_route, headers=hdrs)
                assert resp.status_code == 403, f"Expected 403 on {secret_route}, got {resp.status_code}"
                assert "SUPER_SECRET_SHOULD_NEVER_PROXY" not in resp.text

            ok_resp = client.get("/c/model-mapper/api/vault/stats", headers=hdrs)
            assert ok_resp.status_code == 200

        assert "/api/secrets" not in seen_upstream_paths
        assert "/api/credentials/list" not in seen_upstream_paths
        assert "/keyring/export" not in seen_upstream_paths
        assert "/api/vault/stats" in seen_upstream_paths
    finally:
        server.shutdown()
        server.server_close()


def test_wc05_hub_telemetry_spark_events_auth_and_complete_scrubbing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bento_home = tmp_path / "bento"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))
    monkeypatch.setenv("BENTO_TOKEN", "wc05-scrub-token")

    secrets = [
        "sk-live-secret-987654321",
        "Bearer super-secret-jwt",
        "api_key=my_secret_val",
        "password=hunter2",
        "RAW_PASSWORD_FIELD",
    ]
    store = TelemetryStore(bento_home=bento_home)
    store.record_metric(
        "cartridge-sk-live-secret-987654321",
        "tok_per_sec",
        120.5,
        tags={"note": "Bearer super-secret-jwt"},
        payload={"msg": "api_key=my_secret_val password=hunter2", "password": "RAW_PASSWORD_FIELD"},
    )
    store.record_spark(
        node_name="node-sk-live-secret-987654321",
        model_id="model-Bearer super-secret-jwt",
        decode_tok_s=250.0,
        payload={"password": "RAW_PASSWORD_FIELD"},
    )
    bus = BentoEventBus(db_path=bento_home / "events.db")
    bus.publish(
        "benchmark.recorded",
        source_app="src-sk-live-secret-987654321",
        payload={
            "node_id": "spark-1",
            "decode_tps": 300.0,
            "auth": "Bearer super-secret-jwt",
            "password": "RAW_PASSWORD_FIELD",
            "raw": "api_key=my_secret_val password=hunter2",
        },
    )

    app = create_hub_app(bento_home=bento_home, register_bento=False)
    client = TestClient(app, base_url="http://127.0.0.1:8760")

    # Protected GET endpoints require X-Bento-Token
    assert client.get("/api/hub/telemetry").status_code == 403
    assert client.get("/api/hub/telemetry/spark").status_code == 403
    assert client.get("/api/hub/receipts").status_code == 403

    hdrs = auth_headers()
    for route in ("/api/hub/telemetry", "/api/hub/telemetry/spark", "/api/hub/events"):
        req_hdrs = hdrs if route != "/api/hub/events" else {}
        resp = client.get(route, headers=req_hdrs)
        assert resp.status_code == 200
        for s in secrets:
            assert s not in resp.text, f"Secret {s!r} leaked on {route}"


def test_wc05_non_finite_floats_handle_cleanup_and_cli_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bento_home = tmp_path / "bento_cleanup"
    puppy_home = tmp_path / "puppy"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))

    store = TelemetryStore(bento_home=bento_home)
    store.record_metric("model-mapper", "tok_per_sec", 400.0)
    store.record_spark(node_name="node-ok", model_id="qwen", decode_tok_s=400.0)
    # Inject raw inf / -inf / nan rows directly into SQLite
    with contextlib.closing(sqlite3.connect(bento_home / "telemetry" / "telemetry.db")) as conn:
        conn.execute(
            "INSERT INTO telemetry_events (id, cartridge_id, metric_name, value, tags, payload, created_at) "
            "VALUES ('inf1', 'm', 'tok_per_sec', 9e999, '{}', '{}', '2026-11-28T10:00:00Z')"
        )
        conn.execute(
            "INSERT INTO telemetry_events (id, cartridge_id, metric_name, value, tags, payload, created_at) "
            "VALUES ('ninf1', 'm', 'tok_per_sec', -9e999, '{}', '{}', '2026-11-28T10:00:00Z')"
        )
        conn.commit()
    assert len(store.query_recent(limit=10)) >= 1
    assert len(store.query_recent_spark(limit=10)) == 1

    # Must NOT raise OverflowError in TimeSeriesTile summary formatting
    snap_txt = render_code_puppy_dashboard_snapshot(puppy_home=puppy_home, bento_home=bento_home, plain=True, view_index=2)
    assert "node-ok" in snap_txt

    # Windows handle cleanup: removing bento_home immediately after TelemetryStore operations must succeed
    shutil.rmtree(bento_home)
    assert not bento_home.exists()

    # bento app --port explicit must ignore stale gateway.endpoint
    (bento_home / "state").mkdir(parents=True)
    (bento_home / "state" / "gateway.endpoint").write_text("http://127.0.0.1:59998\n", encoding="utf-8")
    monkeypatch.setattr("tanukura_bento.cli._resolve_app_browser", lambda _b=None: "mock-browser")
    runner = CliRunner()
    res = runner.invoke(cli_app, ["app", "--no-wait", "--port", "59997"])
    assert res.exit_code == 1
    assert "59997" in res.output
    assert "59998" not in res.output

    # Interactive dashboard builder respects view_index=2
    dash_app, _ = build_code_puppy_dashboard_app(puppy_home=puppy_home, bento_home=bento_home, view_index=2)
    assert dash_app._dashboard_states["command_center"].view_index == 2
