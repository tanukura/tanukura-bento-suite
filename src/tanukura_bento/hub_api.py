"""Tanukura Bento Hub — hosted Control Plane server on port 8760 dogfooding the Bento SDK & Specs."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from tanukura_bento.bus import BentoEventBus
from tanukura_bento.fastapi_kit import bento_lifespan, create_bento_router
from tanukura_bento.governance import (
    BentoHubStore,
    IdeaItem,
    IdeaStage,
    KnowledgeRecord,
    ProductTrack,
    RiskCategory,
    RiskItem,
    SignalItem,
    SignalStatus,
)
from tanukura_bento.manifest import BENTO_PORTS, BENTO_VERSION, BentoAppManifest, BentoEvent
from tanukura_bento.node_doctor import run_cluster_doctor
from tanukura_bento.registry import BentoRegistry

DEFAULT_HUB_PORT = BENTO_PORTS["bento-hub"]
WEB_DIST_DIR = Path(__file__).resolve().parent / "web_dist"
REPO_WEB_DIST_DIR = Path(__file__).resolve().parents[2] / "web" / "dist"


class PublishEventPayload(BaseModel):
    topic: str
    source_app: str = "bento-hub"
    payload: dict[str, Any] = {}


class NodeDoctorPayload(BaseModel):
    hosts: list[str] | None = None
    rss_limit_mib: float = 384.0
    fix: bool = False
    install_cgroup_caps: bool = False
    cap_max_mib: int = 256


def _allowed_origins(host: str, port: int) -> list[str]:
    """Exact loopback origins only.

    `PM-002`: `allow_origins=["*"]` combined with `allow_credentials=True` lets
    any web page the user has open read hub state and drive hub mutations. The
    dashboard is served from the hub's own origin, so no wildcard is needed.
    """
    origins: list[str] = []
    for loopback in dict.fromkeys((host, "127.0.0.1", "localhost")):
        origin = f"http://{loopback}:{port}"
        if origin not in origins:
            origins.append(origin)
    extra = os.environ.get("BENTO_ALLOWED_ORIGINS", "")
    origins.extend(o.strip() for o in extra.split(",") if o.strip())
    return origins


def _allowed_hosts(host: str, port: int) -> set[str]:
    """`Host` header allowlist -- blocks DNS rebinding (`Host: evil.com`)."""
    hosts = {f"{host}:{port}", f"127.0.0.1:{port}", f"localhost:{port}"}
    extra = os.environ.get("BENTO_ALLOWED_HOSTS", "")
    hosts.update(h.strip().lower() for h in extra.split(",") if h.strip())
    return hosts


def build_hub_manifest(host: str = "127.0.0.1", port: int = DEFAULT_HUB_PORT) -> BentoAppManifest:
    return BentoAppManifest(
        app_id="bento-hub",
        name="Tanukura Bento Hub",
        version=BENTO_VERSION,
        tier="tier1_kernel",
        status="active",
        description="Unified Control Plane, Weak-Signal Radar, Idea Accelerator, Risk Register & SDK Dogfood Lab.",
        base_url=f"http://{host}:{port}",
        port=port,
        provides=["bento.discovery", "bento.events", "bento.signals", "bento.ideas", "bento.governance"],
        consumes=["models.vault", "pr.reviews", "streams.drift", "vm.ephemeral_sandbox", "vm.persistent_host"],
        event_topics=["signal.scored", "idea.compiled", "risk.flagged"],
        event_subscriptions=["model.*", "pr.*", "benchmark.*", "cluster.*", "stream.*", "vm.*"],
    )


def create_hub_app(
    store: BentoHubStore | None = None,
    registry: BentoRegistry | None = None,
    event_bus: BentoEventBus | None = None,
    host: str = "127.0.0.1",
    port: int = DEFAULT_HUB_PORT,
    register_bento: bool = True,
) -> FastAPI:
    db = store or BentoHubStore()
    reg = registry or BentoRegistry()
    bus = event_bus or BentoEventBus(registry=reg)
    manifest = build_hub_manifest(host=host, port=port)

    @asynccontextmanager
    async def lifespan(app_inst: FastAPI):
        if register_bento:
            async with bento_lifespan(app_inst, manifest, registry=reg):
                yield
        else:
            yield

    app = FastAPI(title="Tanukura Bento Hub", version=BENTO_VERSION, lifespan=lifespan)
    app.state.store = db
    app.state.registry = reg
    app.state.event_bus = bus
    app.state.manifest = manifest

    app.add_middleware(
        CORSMiddleware,
        allow_origins=_allowed_origins(host, port),
        allow_credentials=True,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "X-Bento-Token"],
    )

    # Added after CORS so this middleware sits outermost: an untrusted `Host`
    # header is refused before the request reaches a route or a CORS decision.
    pinned_hosts = _allowed_hosts(host, port)

    @app.middleware("http")
    async def _pin_host_header(request: Request, call_next):
        host_header = (request.headers.get("host") or "").lower()
        if host_header not in pinned_hosts:
            return JSONResponse({"detail": "untrusted Host header"}, status_code=403)
        return await call_next(request)

    # Dogfooding: Bento Hub mounts its own canonical /api/bento/* SDK router and reacts to live peer pushes!
    received_push_events: list[dict[str, Any]] = []
    app.state.received_push_events = received_push_events

    def _on_bento_event(evt: BentoEvent) -> None:
        received_push_events.append(evt.model_dump())
        if len(received_push_events) > 100:
            del received_push_events[:-100]

        # Automated Cross-Product Risk Governance reactions to Stream Steward events
        if evt.topic == "stream.drift_detected":
            classification = str(evt.payload.get("classification", "")).upper()
            stream_id = str(evt.payload.get("stream_id", "unknown"))
            if classification == "BREAKING":
                hits = evt.payload.get("surface_hits") or []
                hits_str = ", ".join(str(h) for h in hits[:5]) if isinstance(hits, list) else str(hits)
                db.upsert_risk(
                    RiskItem(
                        id=f"RISK-DRIFT-{stream_id}",
                        title=f"Breaking Upstream Drift Detected on {stream_id}",
                        affected_products=[stream_id, "stream-steward"],
                        shared_contract=hits_str or "WRAPPER_MANIFEST.md",
                        category=RiskCategory.CONTRACT_DRIFT,
                        blast_radius="high",
                        mitigation=str(evt.payload.get("summary") or "Run Stream Steward worktree sync pipeline."),
                        fallback_adapter="Pinned upstream SHA in .upstream-sync.json",
                        owner="Stream Steward",
                        review_cadence="Immediate",
                        status="open",
                    )
                )
        elif evt.topic == "stream.sync_completed" and evt.payload.get("tests_passed"):
            stream_id = str(evt.payload.get("stream_id", "unknown"))
            risk_id = f"RISK-DRIFT-{stream_id}"
            for existing in db.list_risks():
                if existing.id == risk_id and existing.status == "open":
                    existing.status = "mitigated"
                    existing.mitigation = f"Verified sync branch {evt.payload.get('branch_name', '')} passed parity tests."
                    db.upsert_risk(existing)
                    break

    app.include_router(create_bento_router(manifest, registry=reg, on_event=_on_bento_event))

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "app": "bento-hub", "version": BENTO_VERSION}

    @app.post("/api/hub/nodes/doctor")
    def hub_nodes_doctor(payload: NodeDoctorPayload) -> dict[str, Any]:
        return run_cluster_doctor(
            hosts=payload.hosts,
            rss_limit_mib=payload.rss_limit_mib,
            fix=payload.fix,
            install_cgroup_caps=payload.install_cgroup_caps,
            cap_max_mib=payload.cap_max_mib,
            event_bus=bus,
        )

    @app.get("/api/hub/overview")
    def hub_overview(verify_peers: bool = False) -> dict[str, Any]:
        signals = db.list_signals()
        ideas = db.list_ideas()
        knowledge = db.list_knowledge()
        risks = db.list_risks()
        products = db.list_products()
        peers = [p.model_dump() for p in reg.discover_peers(verify_health=verify_peers)]
        events, last_seq = bus.list_events(since_seq=0, limit=60)
        return {
            "manifest": manifest.model_dump(),
            "ports": BENTO_PORTS,
            "peers": peers,
            "products": [p.model_dump() for p in products],
            "signals": [s.model_dump() | {"combined_score": s.combined_score} for s in signals],
            "ideas": [i.model_dump() for i in ideas],
            "knowledge": [k.model_dump() for k in knowledge],
            "risks": [r.model_dump() for r in risks],
            "events": [e.model_dump() for e in reversed(events)],
            "last_event_seq": last_seq,
            "counts": {
                "products": len(products),
                "online_peers": sum(1 for p in peers if p["online"]),
                "spike_signals": sum(1 for s in signals if s.combined_score >= 8 and s.status != SignalStatus.DISMISSED),
                "ideas": len(ideas),
                "knowledge": len(knowledge),
                "open_risks": sum(1 for r in risks if r.status == "open"),
                "events": len(events),
            },
        }

    # --- Signals (Weak-Signal Intelligence Radar) ---
    @app.get("/api/hub/signals")
    def list_signals() -> list[dict[str, Any]]:
        return [s.model_dump() | {"combined_score": s.combined_score} for s in db.list_signals()]

    @app.post("/api/hub/signals")
    def upsert_signal(item: SignalItem) -> dict[str, Any]:
        saved = db.upsert_signal(item)
        bus.publish(
            "signal.scored",
            source_app="bento-hub",
            payload={"signal_id": saved.id, "title": saved.title, "score": saved.combined_score},
            push_to_peers=True,
            async_push=True,
        )
        return saved.model_dump() | {"combined_score": saved.combined_score}

    @app.delete("/api/hub/signals/{signal_id}")
    def delete_signal(signal_id: str) -> dict[str, Any]:
        if not db.delete_signal(signal_id):
            raise HTTPException(status_code=404, detail="Signal not found")
        return {"deleted": signal_id}

    @app.post("/api/hub/signals/{signal_id}/promote-idea")
    def promote_signal_to_idea(signal_id: str) -> dict[str, Any]:
        sig = db.get_signal(signal_id)
        if not sig:
            raise HTTPException(status_code=404, detail="Signal not found")
        idea = IdeaItem(
            title=sig.title,
            raw_pitch=f"{sig.summary}\n\nTarget Port/Adapter: {sig.target_port or 'TBD'}\nSource: {sig.source_url or 'Signal Radar'}",
            stage=IdeaStage.SPARK,
            source_signal_id=sig.id,
        )
        compiled = db.compile_idea_brief(idea)
        sig.status = SignalStatus.PROMOTED
        sig.promoted_idea_id = compiled.id
        db.upsert_signal(sig)
        bus.publish(
            "idea.compiled",
            source_app="bento-hub",
            payload={"idea_id": compiled.id, "title": compiled.title, "from_signal": sig.id},
            push_to_peers=True,
            async_push=True,
        )
        return {"signal": sig.model_dump() | {"combined_score": sig.combined_score}, "idea": compiled.model_dump()}

    # --- Ideas (Zero-to-One Idea Accelerator) ---
    @app.get("/api/hub/ideas")
    def list_ideas() -> list[dict[str, Any]]:
        return [i.model_dump() for i in db.list_ideas()]

    @app.post("/api/hub/ideas")
    def upsert_idea(item: IdeaItem) -> dict[str, Any]:
        return db.upsert_idea(item).model_dump()

    @app.delete("/api/hub/ideas/{idea_id}")
    def delete_idea(idea_id: str) -> dict[str, Any]:
        if not db.delete_idea(idea_id):
            raise HTTPException(status_code=404, detail="Idea not found")
        return {"deleted": idea_id}

    @app.post("/api/hub/ideas/{idea_id}/compile")
    def compile_idea(idea_id: str) -> dict[str, Any]:
        idea = db.get_idea(idea_id)
        if not idea:
            raise HTTPException(status_code=404, detail="Idea not found")
        compiled = db.compile_idea_brief(idea)
        bus.publish(
            "idea.compiled",
            source_app="bento-hub",
            payload={"idea_id": compiled.id, "title": compiled.title},
            push_to_peers=True,
            async_push=True,
        )
        return compiled.model_dump()

    # --- Institutional Memory (ADRs, Postmortems, Anti-Patterns, Blueprints) ---
    @app.get("/api/hub/knowledge")
    def list_knowledge() -> list[dict[str, Any]]:
        return [k.model_dump() for k in db.list_knowledge()]

    @app.post("/api/hub/knowledge")
    def upsert_knowledge(item: KnowledgeRecord) -> dict[str, Any]:
        return db.upsert_knowledge(item).model_dump()

    @app.delete("/api/hub/knowledge/{kid}")
    def delete_knowledge(kid: str) -> dict[str, Any]:
        if not db.delete_knowledge(kid):
            raise HTTPException(status_code=404, detail="Knowledge record not found")
        return {"deleted": kid}

    # --- Risk Register ---
    @app.get("/api/hub/risks")
    def list_risks() -> list[dict[str, Any]]:
        return [r.model_dump() for r in db.list_risks()]

    @app.post("/api/hub/risks")
    def upsert_risk(item: RiskItem) -> dict[str, Any]:
        saved = db.upsert_risk(item)
        bus.publish(
            "risk.flagged",
            source_app="bento-hub",
            payload={"risk_id": saved.id, "title": saved.title, "blast_radius": saved.blast_radius},
            push_to_peers=True,
            async_push=True,
        )
        return saved.model_dump()

    @app.delete("/api/hub/risks/{rid}")
    def delete_risk(rid: str) -> dict[str, Any]:
        if not db.delete_risk(rid):
            raise HTTPException(status_code=404, detail="Risk not found")
        return {"deleted": rid}

    # --- Product Portfolio & 6-Phase Refactor Tracker ---
    @app.get("/api/hub/products")
    def list_products() -> list[dict[str, Any]]:
        return [p.model_dump() for p in db.list_products()]

    @app.post("/api/hub/products")
    def upsert_product(item: ProductTrack) -> dict[str, Any]:
        return db.upsert_product(item).model_dump()

    # --- Live Bento Event Bus Inspector & Publisher ---
    @app.get("/api/hub/events")
    def list_events(topic: str = "*", limit: int = 80) -> dict[str, Any]:
        evts, last_seq = bus.list_events(since_seq=0, topic_pattern=topic, limit=limit)
        return {"events": [e.model_dump() for e in reversed(evts)], "last_seq": last_seq}

    @app.post("/api/hub/events/publish")
    def publish_event(body: PublishEventPayload) -> dict[str, Any]:
        evt = bus.publish(body.topic, source_app=body.source_app, payload=body.payload, push_to_peers=True)
        return evt.model_dump()

    # --- Streamable HTTP MCP Endpoint (`/mcp`) backed by shared Bento TUI loadout ---
    from tanukura_bento.mcp_server import mount_mcp_http_routes

    mount_mcp_http_routes(app)

    # --- Serve Hosted Web Control Plane SPA ---
    dist_dir = WEB_DIST_DIR if (WEB_DIST_DIR / "index.html").exists() else REPO_WEB_DIST_DIR
    if dist_dir.exists() and (dist_dir / "index.html").exists():
        assets_dir = dist_dir / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.get("/{full_path:path}")
        def serve_spa(full_path: str):
            if full_path.startswith("api/"):
                return JSONResponse({"detail": "Not found"}, status_code=404)
            candidate = dist_dir / full_path
            if full_path and candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(dist_dir / "index.html")

    return app
