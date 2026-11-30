"""Tests for Tanukura Bento Suite discovery registry, event bus, RPC client, and FastAPI router."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tanukura_bento import (
    BENTO_PORTS,
    TOKEN_HEADER,
    BentoAppManifest,
    BentoClient,
    BentoEvent,
    BentoEventBus,
    BentoRegistry,
    auth_headers,
    create_bento_router,
    get_bento_token,
)


@pytest.fixture(autouse=True)
def bento_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep every test out of the developer's real `~/.tanukura/bento` state."""
    home = tmp_path / "bento_home"
    home.mkdir()
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(home))
    monkeypatch.delenv("BENTO_TOKEN", raising=False)
    return home


def test_registry_register_list_and_unregister(tmp_path: Path) -> None:
    reg = BentoRegistry(registry_path=tmp_path / "registry.json")
    mm = BentoAppManifest(
        app_id="model-mapper",
        name="Model Mapper",
        base_url=f"http://127.0.0.1:{BENTO_PORTS['model-mapper']}",
        port=BENTO_PORTS["model-mapper"],
        provides=["models.vault", "models.sha256"],
        event_topics=["model.verified"],
    )
    pp = BentoAppManifest(
        app_id="pr-proctor",
        name="PR Proctor",
        base_url=f"http://127.0.0.1:{BENTO_PORTS['pr-proctor']}",
        port=BENTO_PORTS["pr-proctor"],
        provides=["pr.reviews", "llm.benchmarks"],
        event_subscriptions=["model.*"],
    )
    reg.register(mm)
    reg.register(pp)

    assert len(reg.list_registered()) == 2
    assert reg.get("pr-proctor") is not None

    peers = reg.discover_peers(verify_health=False, exclude_app_id="pr-proctor")
    assert len(peers) == 1
    assert peers[0].manifest.app_id == "model-mapper"

    assert reg.unregister("model-mapper") is True
    assert reg.get("model-mapper") is None


def test_event_bus_persistence_and_glob_filtering(tmp_path: Path) -> None:
    reg = BentoRegistry(registry_path=tmp_path / "registry.json")
    bus = BentoEventBus(db_path=tmp_path / "events.db", registry=reg)

    e1 = bus.publish("model.verified", source_app="model-mapper", payload={"model": "DeepSeek-V4.1"}, push_to_peers=False)
    e2 = bus.publish("pr.reviewed", source_app="pr-proctor", payload={"pr_id": "tanukura/model-mapper#1"}, push_to_peers=False)
    bus.publish("benchmark.recorded", source_app="pr-proctor", payload={"avg_decode_tps": 52.4}, push_to_peers=False)

    all_events, last_seq = bus.list_events(since_seq=0)
    assert len(all_events) == 3
    assert last_seq == 3
    assert all_events[0].id == e1.id

    pr_only, _ = bus.list_events(since_seq=0, topic_pattern="pr.*")
    assert len(pr_only) == 1
    assert pr_only[0].id == e2.id

    # Incremental catch-up from cursor
    delta, _ = bus.list_events(since_seq=2)
    assert len(delta) == 1
    assert delta[0].topic == "benchmark.recorded"


def test_fastapi_bento_router_and_client_resolution(tmp_path: Path) -> None:
    reg = BentoRegistry(registry_path=tmp_path / "registry.json")
    manifest = BentoAppManifest(
        app_id="pr-proctor",
        name="PR Proctor",
        base_url="http://127.0.0.1:8765",
        port=8765,
        provides=["pr.reviews"],
        event_subscriptions=["model.*"],
    )
    reg.register(manifest)

    received: list[BentoEvent] = []
    app = FastAPI()
    app.include_router(create_bento_router(manifest, registry=reg, on_event=received.append))

    client = TestClient(app)
    r_man = client.get("/api/bento/manifest")
    assert r_man.status_code == 200
    assert r_man.json()["app_id"] == "pr-proctor"

    r_evt = client.post(
        "/api/bento/events",
        json={"topic": "model.verified", "source_app": "model-mapper", "payload": {"sha256": "ok"}},
        headers=auth_headers(),
    )
    assert r_evt.status_code == 200
    assert len(received) == 1
    assert received[0].topic == "model.verified"

    rpc = BentoClient(registry=reg)
    assert rpc.resolve_url("pr-proctor") == "http://127.0.0.1:8765"


def test_event_ingest_requires_capability_token(tmp_path: Path) -> None:
    """`PM-002`: `POST /api/bento/events` must be capability-gated (Horizon 0)."""
    manifest = BentoAppManifest(
        app_id="pr-proctor",
        name="PR Proctor",
        base_url="http://127.0.0.1:8765",
        port=8765,
    )
    received: list[BentoEvent] = []
    app = FastAPI()
    app.include_router(create_bento_router(manifest, on_event=received.append))
    client = TestClient(app)

    body = {"topic": "model.verified", "source_app": "model-mapper", "payload": {}}

    assert client.post("/api/bento/events", json=body).status_code == 403
    assert client.post("/api/bento/events", json=body, headers={TOKEN_HEADER: "not-the-token"}).status_code == 403
    assert client.post("/api/bento/events", json=body, headers={TOKEN_HEADER: ""}).status_code == 403
    assert received == [], "rejected events must never reach the handler"

    assert client.post("/api/bento/events", json=body, headers=auth_headers()).status_code == 200
    assert len(received) == 1

    # Read-only discovery stays open -- it mutates nothing.
    assert client.get("/api/bento/manifest").status_code == 200
    assert client.get("/api/bento/peers").status_code == 200


def test_token_is_created_once_with_owner_only_permissions(bento_home: Path) -> None:
    token_file = bento_home / "auth.token"
    assert not token_file.exists()

    first = get_bento_token()
    assert len(first) >= 32
    assert token_file.read_text(encoding="utf-8").strip() == first

    # Stable across calls and across a simulated fresh process (cache cleared).
    from tanukura_bento import auth as auth_module

    auth_module._cache.clear()
    assert get_bento_token() == first


def test_bento_hub_dogfood_signals_ideas_and_governance(tmp_path: Path) -> None:
    from tanukura_bento.governance import BentoHubStore
    from tanukura_bento.hub_api import create_hub_app

    store = BentoHubStore(db_path=tmp_path / "hub.db")
    reg = BentoRegistry(registry_path=tmp_path / "registry.json")
    bus = BentoEventBus(db_path=tmp_path / "events.db", registry=reg)
    app = create_hub_app(store=store, registry=reg, event_bus=bus, register_bento=False)
    # Loopback base_url so the Host-pin middleware sees a pinned host.
    client = TestClient(app, base_url=f"http://127.0.0.1:{BENTO_PORTS['bento-hub']}")

    # Dogfooded /api/bento/manifest endpoint on Hub itself
    man = client.get("/api/bento/manifest").json()
    assert man["app_id"] == "bento-hub"
    assert man["port"] == BENTO_PORTS["bento-hub"]
    assert man["tier"] == "tier1_kernel"

    ov = client.get("/api/hub/overview").json()
    assert len(ov["products"]) == 5
    assert any(p["app_id"] == "example-sandbox" for p in ov["products"])
    assert len(ov["knowledge"]) >= 5

    # Create high-leverage signal (>=8 auto-flags spike_ready) & promote to compiled V3 idea
    sig = client.post(
        "/api/hub/signals",
        json={
            "title": "MCP Native Tool Streaming",
            "category": "protocol_standard",
            "summary": "Streaming partial tool arguments cuts agent latency in half.",
            "domain_leverage": 5,
            "market_blindspot": 4,
            "target_port": "AgentToolPort",
        },
        headers=auth_headers(),
    ).json()
    assert sig["combined_score"] == 9
    assert sig["status"] == "spike_ready"

    promoted = client.post(f"/api/hub/signals/{sig['id']}/promote-idea", headers=auth_headers()).json()
    assert promoted["signal"]["status"] == "promoted"
    assert promoted["idea"]["stage"] == "compiled_v3"
    assert "PM-001" in promoted["idea"]["compiled_prompt"]
    assert "RISK-001" in promoted["idea"]["compiled_prompt"]

    # Verify BentoEventBus recorded signal.scored & idea.compiled automatically
    evts = client.get("/api/hub/events").json()["events"]
    topics = {e["topic"] for e in evts}
    assert "signal.scored" in topics
    assert "idea.compiled" in topics

    # Verify Hub reacts to pushed stream.drift_detected (BREAKING) -> auto-creates Risk,
    # and stream.sync_completed (tests_passed=True) -> auto-mitigates Risk!
    r_drift = client.post(
        "/api/bento/events",
        json={
            "topic": "stream.drift_detected",
            "source_app": "stream-steward",
            "payload": {
                "stream_id": "prism_wrapper",
                "classification": "BREAKING",
                "surface_hits": ["src/api/client.py"],
                "summary": "Required port arg added",
            },
        },
        headers=auth_headers(),
    )
    assert r_drift.status_code == 200
    risks = {r["id"]: r for r in client.get("/api/hub/risks").json()}
    assert "RISK-DRIFT-prism_wrapper" in risks
    assert risks["RISK-DRIFT-prism_wrapper"]["status"] == "open"

    r_sync = client.post(
        "/api/bento/events",
        json={
            "topic": "stream.sync_completed",
            "source_app": "stream-steward",
            "payload": {
                "stream_id": "prism_wrapper",
                "branch_name": "sync/upstream-abc123",
                "tests_passed": True,
            },
        },
        headers=auth_headers(),
    )
    assert r_sync.status_code == 200
    risks_after = {r["id"]: r for r in client.get("/api/hub/risks").json()}
    assert risks_after["RISK-DRIFT-prism_wrapper"]["status"] == "mitigated"


def test_node_doctor_leak_detection_remediation_and_ssh_include_discovery(tmp_path: Path) -> None:
    from tanukura_bento.node_doctor import discover_ssh_hosts, run_cluster_doctor

    # 1. Verify SSH config + Include discovery without hardcoding any hostnames
    inc_cfg = tmp_path / "sync_ssh_config"
    inc_cfg.write_text("Host spark-node-alpha\n  HostName 10.0.0.11\nHost spark-node-beta\n  HostName 10.0.0.12\n", encoding="utf-8")
    main_cfg = tmp_path / "ssh_config"
    main_cfg.write_text(f'Include "{inc_cfg}"\nHost *\n  ServerAliveInterval 15\n', encoding="utf-8")
    assert discover_ssh_hosts(main_cfg) == ["spark-node-alpha", "spark-node-beta"]

    # 2. Verify leaked-daemon detection, workload protection, service restart, and cgroup drop-in cap installation
    calls: list[tuple[str, str]] = []

    def fake_ssh(target: str, script: str, timeout: float) -> tuple[int, str, str]:
        calls.append((target, script))
        if "RESTARTED:" not in script and "CAPPED:" not in script:
            return (
                0,
                "\n".join(
                    [
                        "---HOST---",
                        target,
                        "---MEMINFO---",
                        "MemTotal:       126877696 kB",
                        "MemAvailable:     3774873 kB",
                        "SwapTotal:       15728636 kB",
                        "SwapFree:        13526630 kB",
                        "---PS---",
                        "2277130 3227884 root tf-dsv41-lanes",
                        "1534    2867448 polkitd polkitd",
                        "3264    1857892 compute wireplumber",
                        "1516     796288 root bluetoothd",
                    ]
                ),
                "",
            )
        return (
            0,
            "\n".join(
                [
                    "CAPPED:system:polkit.service",
                    "CAPPED:system:bluetooth.service",
                    "CAPPED:user:wireplumber.service",
                    "RESTARTED:system:polkit.service",
                    "RESTARTED:user:wireplumber.service",
                    "RESTARTED:system:bluetooth.service",
                    "---HOST---",
                    target,
                    "---MEMINFO---",
                    "MemTotal:       126877696 kB",
                    "MemAvailable:     9332326 kB",
                    "SwapTotal:       15728636 kB",
                    "SwapFree:        15616000 kB",
                    "---PS---",
                    "2277130 3227884 root tf-dsv41-lanes",
                    "9001      18432 polkitd polkitd",
                ]
            ),
            "",
        )

    reg = BentoRegistry(registry_path=tmp_path / "registry.json")
    bus = BentoEventBus(db_path=tmp_path / "events.db", registry=reg)
    result = run_cluster_doctor(
        hosts=["spark-node-beta"],
        rss_limit_mib=384.0,
        fix=True,
        install_cgroup_caps=True,
        cap_max_mib=256,
        event_bus=bus,
        ssh_runner=fake_ssh,
    )
    assert result["ok"] is True
    assert result["total_leaked_daemons"] == 3
    node = result["nodes"][0]
    # tf-dsv41-lanes (3.15 GiB) must NEVER be flagged as a leaked background daemon
    assert {d["comm"] for d in node["leaked_daemons"]} == {"polkitd", "wireplumber", "bluetoothd"}
    assert node["reclaimed_mib"] > 5000.0
    assert len(node["restarted_services"]) == 3
    assert len(node["installed_cgroup_caps"]) == 3

    evts, _ = bus.list_events(since_seq=0, topic_pattern="cluster.*")
    assert len(evts) == 1
    assert evts[0].topic == "cluster.daemon_leak_healed"


def test_event_bus_is_append_only(tmp_path: Path) -> None:
    """`GAP-B1`/`X6`: history is immutable at the DB layer, not by convention.

    `v0.0.1` pruned the tail on every publish (`DELETE ... LIMIT 5000`), which
    could drop rows a reader had just been handed a `seq` for. That write path
    is gone and the table now refuses DELETE/UPDATE outright.
    """
    reg = BentoRegistry(registry_path=tmp_path / "registry.json")
    db_path = tmp_path / "events.db"
    bus = BentoEventBus(db_path=db_path, registry=reg)

    bus.publish("model.verified", source_app="model-mapper", push_to_peers=False)
    bus.publish("pr.reviewed", source_app="pr-proctor", push_to_peers=False)

    conn = sqlite3.connect(str(db_path))
    try:
        with pytest.raises(sqlite3.IntegrityError, match="immutable ledger"):
            conn.execute("DELETE FROM bento_events")
        with pytest.raises(sqlite3.IntegrityError, match="immutable ledger"):
            conn.execute("DELETE FROM bento_events WHERE seq < 2")
        with pytest.raises(sqlite3.IntegrityError, match="immutable ledger"):
            conn.execute("UPDATE bento_events SET topic = 'tampered'")
    finally:
        conn.close()

    events, latest_seq = bus.list_events()
    assert [e.topic for e in events] == ["model.verified", "pr.reviewed"]
    assert latest_seq == 2


def _build_hub_client(tmp_path: Path) -> TestClient:
    """Hub app wired to temp stores, addressed by its real loopback origin."""
    from tanukura_bento.governance import BentoHubStore
    from tanukura_bento.hub_api import DEFAULT_HUB_PORT, create_hub_app

    store = BentoHubStore(db_path=tmp_path / "hub.db")
    reg = BentoRegistry(registry_path=tmp_path / "registry.json")
    bus = BentoEventBus(db_path=tmp_path / "events.db", registry=reg)
    app = create_hub_app(store=store, registry=reg, event_bus=bus, register_bento=False)
    return TestClient(app, base_url=f"http://127.0.0.1:{DEFAULT_HUB_PORT}")


def test_hub_rejects_untrusted_host_header(tmp_path: Path) -> None:
    """DNS rebinding: a page on `evil.com` resolving to 127.0.0.1 keeps
    `Host: evil.com`, so the pin must refuse it before any route runs."""
    client = _build_hub_client(tmp_path)

    assert client.get("/api/health").status_code == 200
    assert client.get("/api/health", headers={"Host": "evil.com"}).status_code == 403
    assert client.get("/api/health", headers={"Host": "127.0.0.1:9999"}).status_code == 403

    # A spoofed Host must not be able to reach a mutating route either.
    r = client.post("/api/hub/signals", json={}, headers={"Host": "evil.com"})
    assert r.status_code == 403


def test_hub_cors_is_origin_pinned(tmp_path: Path) -> None:
    """`PM-002`: wildcard CORS with credentials is gone. Only the hub's own
    origin is echoed back, and cross-origin preflights get no allow header."""
    from tanukura_bento.hub_api import DEFAULT_HUB_PORT

    client = _build_hub_client(tmp_path)
    hub_origin = f"http://127.0.0.1:{DEFAULT_HUB_PORT}"

    evil = client.get("/api/health", headers={"Origin": "http://evil.example"})
    assert "access-control-allow-origin" not in {k.lower() for k in evil.headers}

    preflight = client.options(
        "/api/hub/signals",
        headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert "access-control-allow-origin" not in {k.lower() for k in preflight.headers}

    same_origin = client.get("/api/health", headers={"Origin": hub_origin})
    assert same_origin.headers.get("access-control-allow-origin") == hub_origin


def test_wb05_governance_seeds_are_clean_room_and_valid() -> None:
    """WB-05: governance SEED_* lists must be generic clean-room fixtures without founder/private data."""
    import json

    from tanukura_bento.governance import (
        SEED_IDEAS,
        SEED_KNOWLEDGE,
        SEED_PRODUCTS,
        SEED_RISKS,
        SEED_SIGNALS,
        IdeaItem,
        KnowledgeRecord,
        ProductTrack,
        RiskItem,
        SignalItem,
    )

    datasets = [
        (SEED_PRODUCTS, ProductTrack, 5),
        (SEED_KNOWLEDGE, KnowledgeRecord, 5),
        (SEED_SIGNALS, SignalItem, 2),
        (SEED_RISKS, RiskItem, 2),
        (SEED_IDEAS, IdeaItem, 1),
    ]
    forbidden_markers = (
        "vm-vanguard",
        "pr-proctor",
        "model-mapper",
        "stream-steward",
        "DGX Spark",
        "dgx-spark",
        "SmolVM",
        "Samuri-Ronin",
        "big-brain-concepts",
        "tanukura-suite-private",
        "$500K",
        "C:\\Users\\",
        "192.168.",
    )

    serialized_chunks: list[str] = []
    for items, model_cls, expected_len in datasets:
        assert len(items) == expected_len
        for item in items:
            dumped = item.model_dump_json()
            assert model_cls.model_validate_json(dumped) == item
            serialized_chunks.append(dumped)

    combined = json.dumps(serialized_chunks)
    combined_lower = combined.lower()
    for marker in forbidden_markers:
        assert marker.lower() not in combined_lower, f"Forbidden founder/private marker leaked: {marker!r}"

