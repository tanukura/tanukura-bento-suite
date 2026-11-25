"""Tests for Tanukura Bento Suite discovery registry, event bus, RPC client, and FastAPI router."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from tanukura_bento import (
    BENTO_PORTS,
    BentoAppManifest,
    BentoClient,
    BentoEvent,
    BentoEventBus,
    BentoRegistry,
    create_bento_router,
)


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
    )
    assert r_evt.status_code == 200
    assert len(received) == 1
    assert received[0].topic == "model.verified"

    rpc = BentoClient(registry=reg)
    assert rpc.resolve_url("pr-proctor") == "http://127.0.0.1:8765"


def test_bento_hub_dogfood_signals_ideas_and_governance(tmp_path: Path) -> None:
    from tanukura_bento.governance import BentoHubStore
    from tanukura_bento.hub_api import create_hub_app

    store = BentoHubStore(db_path=tmp_path / "hub.db")
    reg = BentoRegistry(registry_path=tmp_path / "registry.json")
    bus = BentoEventBus(db_path=tmp_path / "events.db", registry=reg)
    app = create_hub_app(store=store, registry=reg, event_bus=bus, register_bento=False)
    client = TestClient(app)

    # Dogfooded /api/bento/manifest endpoint on Hub itself
    man = client.get("/api/bento/manifest").json()
    assert man["app_id"] == "bento-hub"
    assert man["port"] == BENTO_PORTS["bento-hub"]
    assert man["tier"] == "tier1_kernel"

    ov = client.get("/api/hub/overview").json()
    assert len(ov["products"]) == 4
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
    ).json()
    assert sig["combined_score"] == 9
    assert sig["status"] == "spike_ready"

    promoted = client.post(f"/api/hub/signals/{sig['id']}/promote-idea").json()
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
    )
    assert r_sync.status_code == 200
    risks_after = {r["id"]: r for r in client.get("/api/hub/risks").json()}
    assert risks_after["RISK-DRIFT-prism_wrapper"]["status"] == "mitigated"
