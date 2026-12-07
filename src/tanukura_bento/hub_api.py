"""Tanukura Bento Hub — hosted Control Plane server on port 8760 dogfooding the Bento SDK & Specs."""

from __future__ import annotations

import ntpath
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from tanukura_bento.auth import require_bento_token
from tanukura_bento.bus import BentoEventBus
from tanukura_bento.fastapi_kit import (
    bento_lifespan,
    create_bento_router,
    is_allowed_loopback_host,
    loopback_allowed_hosts,
    loopback_allowed_origins,
)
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
from tanukura_bento.manifest import BENTO_PORTS, BENTO_VERSION, BentoAppManifest, BentoEvent, get_bento_home
from tanukura_bento.node_doctor import run_cluster_doctor
from tanukura_bento.registry import BentoRegistry, sync_compat_registry_snapshot

DEFAULT_HUB_PORT = BENTO_PORTS["bento-hub"]
WEB_DIST_DIR = Path(__file__).resolve().parent / "web_dist"
REPO_WEB_DIST_DIR = Path(__file__).resolve().parents[2] / "web" / "dist"


class OAuthProfilePayload(BaseModel):
    scopes: list[str] | None = None
    client_id: str | None = None
    flow: str | None = None
    authorization_url: str | None = None
    token_url: str | None = None


class OAuthDiscoverPayload(BaseModel):
    target: str
    provider_id: str = ""
    save: bool = False
    allow_localhost: bool = False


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
    return loopback_allowed_origins(host, port)


def _allowed_hosts(host: str, port: int) -> set[str]:
    """`Host` header allowlist -- blocks DNS rebinding (`Host: evil.com`)."""
    return loopback_allowed_hosts(host, port)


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
    bento_home: str | Path | None = None,
    supervisor: Any = None,
) -> FastAPI:
    home = Path(bento_home).resolve() if bento_home is not None else get_bento_home()
    db = store or BentoHubStore(db_path=(home / "control" / "hub.db") if bento_home is not None else None)
    reg = registry or BentoRegistry(registry_path=home / "registry.json")
    bus = event_bus or BentoEventBus(db_path=home / "events.db", registry=reg)
    manifest = build_hub_manifest(host=host, port=port)
    sync_compat_registry_snapshot(home, registry=reg)

    @asynccontextmanager
    async def lifespan(app_inst: FastAPI):
        if register_bento:
            async with bento_lifespan(app_inst, manifest, registry=reg):
                yield
        else:
            yield

    app = FastAPI(title="Tanukura Bento Hub", version=BENTO_VERSION, lifespan=lifespan)
    app.state.bento_home = home
    app.state.store = db
    app.state.registry = reg
    app.state.event_bus = bus
    app.state.manifest = manifest

    app.add_middleware(
        CORSMiddleware,
        allow_origins=_allowed_origins(host, port),
        allow_credentials=True,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Content-Type", "X-Bento-Token"],
    )

    # Added after CORS so this middleware sits outermost: an untrusted `Host`
    # header is refused before the request reaches a route or a CORS decision.
    pinned_hosts = _allowed_hosts(host, port)

    @app.middleware("http")
    async def _pin_host_header(request: Request, call_next):
        host_header = (request.headers.get("host") or "").strip().lower()
        if not is_allowed_loopback_host(host_header, pinned_hosts=pinned_hosts):
            return JSONResponse({"detail": "untrusted Host header"}, status_code=403)
        return await call_next(request)

    mount_hub_routes(
        app,
        store=db,
        registry=reg,
        event_bus=bus,
        manifest=manifest,
        supervisor=supervisor,
        bento_home=home,
    )
    return app


def mount_hub_routes(
    app: FastAPI,
    *,
    store: BentoHubStore,
    registry: BentoRegistry,
    event_bus: BentoEventBus,
    manifest: BentoAppManifest,
    supervisor: Any = None,
    bento_home: Path | None = None,
) -> None:
    """Mount canonical `/api/bento/*`, `/api/hub/*`, `/mcp`, `/c/*` Strangler proxy, & SPA."""
    db = store
    reg = registry
    bus = event_bus

    # Dogfooding: Bento Hub mounts its own canonical /api/bento/* SDK router and reacts to live peer pushes!
    received_push_events: list[dict[str, Any]] = []
    app.state.received_push_events = received_push_events

    def _on_bento_event(evt: BentoEvent) -> None:
        received_push_events.append(evt.model_dump())
        if len(received_push_events) > 100:
            del received_push_events[:-100]

        eff_home = Path(bento_home).resolve() if bento_home is not None else get_bento_home()
        if evt.topic == "benchmark.recorded" or evt.topic.startswith("inference.completed"):
            try:
                from tanukura_bento.telemetry import TelemetryStore, scrub_telemetry_value

                p = scrub_telemetry_value(dict(evt.payload or {}))
                node = str(p.get("node_id") or p.get("node_name") or p.get("node") or evt.source_app or "local")
                model = str(p.get("model") or p.get("model_id") or evt.source_app or "")
                dec = float(p.get("decode_tps") or p.get("decode_tok_s") or p.get("tok_per_sec") or p.get("tok_s") or 0.0)
                pre = float(p.get("prefill_tps") or p.get("prefill_tok_s") or 0.0)
                mem = float(p.get("memory_used_mb") or 0.0)
                if dec >= 0.0 and pre >= 0.0:
                    TelemetryStore(bento_home=eff_home).record_spark(
                        node_name=node,
                        model_id=model,
                        decode_tok_s=dec,
                        prefill_tok_s=pre,
                        memory_used_mb=max(0.0, mem),
                        payload=p,
                    )
            except Exception:
                pass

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

    # --- Canonical Tool-Chaining Workflows & Next-Step Router (read-only) ---
    @app.get("/api/hub/workflows")
    def hub_list_workflows() -> dict[str, Any]:
        from tanukura_bento.code_puppy.workflows import export_workflow_manifest

        return export_workflow_manifest()

    @app.get("/api/hub/workflows/next")
    def hub_workflow_next(
        q: str = "",
        step: str = "",
        outcome: str = "ok",
        resolve_code: bool = False,
    ) -> dict[str, Any]:
        from tanukura_bento.code_puppy.workflows import recommend_next_step

        return recommend_next_step(q, current_step=step, outcome=outcome, resolve_code=resolve_code)

    @app.get("/api/hub/workflows/{workflow_id}")
    def hub_get_workflow(workflow_id: str) -> dict[str, Any]:
        from tanukura_bento.code_puppy.workflows import get_workflow

        data = get_workflow(workflow_id)
        if data is None:
            raise HTTPException(status_code=404, detail=f"Unknown workflow {workflow_id!r}")
        return data

    # --- Native Rust Python Semantic Repo Map (`tanukura-map`, read-only) ---
    @app.get("/api/hub/map")
    def hub_map_repos() -> dict[str, Any]:
        from tanukura_bento.code_puppy.repo_map import (
            REPO_MAP_SCHEMA_VERSION,
            find_tanukura_map_binary,
            list_known_repos,
        )

        bin_path = find_tanukura_map_binary()
        return {
            "schema": REPO_MAP_SCHEMA_VERSION,
            "rust_binary_available": bin_path is not None,
            "repos": list_known_repos(),
        }

    @app.get("/api/hub/map/{repo}/query")
    def hub_map_query(repo: str, q: str = "", limit: int = 12, no_tests: bool = False) -> dict[str, Any]:
        from tanukura_bento.code_puppy.repo_map import map_query

        try:
            return map_query(repo, q, limit=max(1, min(50, limit)), no_tests=no_tests)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

    @app.get("/api/hub/map/{repo}/callers")
    def hub_map_callers(repo: str, target: str = "", limit: int = 25, no_tests: bool = False) -> dict[str, Any]:
        from tanukura_bento.code_puppy.repo_map import map_callers

        try:
            return map_callers(repo, target, limit=max(1, min(100, limit)), no_tests=no_tests)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

    @app.get("/api/hub/map/{repo}/audit")
    def hub_map_audit(repo: str, include_tests: bool = False) -> dict[str, Any]:
        from tanukura_bento.code_puppy.repo_map import map_audit

        try:
            return map_audit(repo, include_tests=include_tests)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

    @app.get("/api/hub/map/{repo}")
    def hub_map_overview(repo: str, max_modules: int = 80, no_tests: bool = False) -> dict[str, Any]:
        from tanukura_bento.code_puppy.repo_map import map_overview

        try:
            return map_overview(repo, max_modules=max(1, min(300, max_modules)), no_tests=no_tests)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

    # --- Redacted OAuth 2.0 Connection Status & Scope Configurator (`key-keep`, never exposes raw tokens) ---
    @app.get("/api/hub/oauth/providers")
    def hub_oauth_providers() -> dict[str, Any]:
        from tanukura_bento.code_puppy.oauth_command import list_oauth_providers

        return list_oauth_providers()

    @app.get("/api/hub/oauth/status")
    def hub_oauth_status_all() -> dict[str, Any]:
        from tanukura_bento.code_puppy.oauth_command import get_oauth_status

        return get_oauth_status()

    @app.get("/api/hub/oauth/status/{provider}")
    def hub_oauth_status_provider(provider: str) -> dict[str, Any]:
        from tanukura_bento.code_puppy.oauth_command import get_oauth_status

        res = get_oauth_status(provider)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("error", "Invalid OAuth provider"))
        return res

    @app.post("/api/hub/oauth/discover", dependencies=[Depends(require_bento_token)])
    def hub_oauth_discover(body: OAuthDiscoverPayload) -> dict[str, Any]:
        from tanukura_bento.code_puppy.oauth_command import discover_oauth_endpoint

        res = discover_oauth_endpoint(
            body.target,
            provider_id=body.provider_id,
            save=body.save,
            allow_localhost=body.allow_localhost,
        )
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("error", "OAuth discovery failed"))
        return res

    @app.get("/api/hub/oauth/config/{provider}")
    def hub_oauth_config_get(provider: str) -> dict[str, Any]:
        from tanukura_bento.code_puppy.oauth_command import get_oauth_provider_config

        res = get_oauth_provider_config(provider)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("error", "Invalid OAuth provider"))
        return res

    @app.post("/api/hub/oauth/config/{provider}", dependencies=[Depends(require_bento_token)])
    def hub_oauth_config_save(provider: str, body: OAuthProfilePayload) -> dict[str, Any]:
        from tanukura_bento.code_puppy.oauth_command import update_oauth_provider_config

        res = update_oauth_provider_config(
            provider,
            scopes=body.scopes,
            client_id=body.client_id,
            flow=body.flow,
            authorization_url=body.authorization_url,
            token_url=body.token_url,
        )
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("error", "Failed to save OAuth profile"))
        return res

    @app.delete("/api/hub/oauth/config/{provider}", dependencies=[Depends(require_bento_token)])
    def hub_oauth_config_reset(provider: str) -> dict[str, Any]:
        from tanukura_bento.code_puppy.oauth_command import reset_oauth_provider_config

        res = reset_oauth_provider_config(provider)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("error", "Failed to reset OAuth profile"))
        return res

    @app.post("/api/hub/oauth/refresh/{provider}", dependencies=[Depends(require_bento_token)])
    def hub_oauth_refresh(provider: str) -> dict[str, Any]:
        from tanukura_bento.code_puppy.oauth_command import refresh_oauth_provider

        res = refresh_oauth_provider(provider)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("error", "Failed to refresh OAuth token"))
        return res

    @app.delete("/api/hub/oauth/logout/{provider}", dependencies=[Depends(require_bento_token)])
    def hub_oauth_logout(provider: str) -> dict[str, Any]:
        from tanukura_bento.code_puppy.oauth_command import logout_oauth_provider

        res = logout_oauth_provider(provider)
        return res

    # --- Canonical Grouped Tool Manifest (`tanukura.manifest/v1`, read-only) ---
    @app.get("/api/hub/manifest")
    def hub_tool_manifest(group: str = "", subgroup: str = "", q: str = "") -> dict[str, Any]:
        from tanukura_bento.code_puppy.tool_manifest import export_tool_manifest

        res = export_tool_manifest(group=group, subgroup=subgroup, query=q)
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=res.get("error", "Unknown manifest group"))
        return res

    @app.get("/api/hub/manifest/{group}")
    def hub_tool_manifest_group(group: str, subgroup: str = "", q: str = "") -> dict[str, Any]:
        from tanukura_bento.code_puppy.tool_manifest import export_tool_manifest

        res = export_tool_manifest(group=group, subgroup=subgroup, query=q)
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=res.get("error", "Unknown manifest group"))
        return res

    # --- External API Capability Scanner & Translator (`api-atlas`, /api/hub/atlas/*) ---
    try:
        import sys as _sys

        _atlas_src = Path(__file__).resolve().parents[3] / "tanukura-tools" / "api-atlas" / "src"
        if _atlas_src.is_dir() and str(_atlas_src) not in _sys.path:
            _sys.path.insert(0, str(_atlas_src))
        from api_atlas.app import create_atlas_router

        app.include_router(create_atlas_router(prefix="/api/hub/atlas"))
    except ImportError:
        pass

    @app.post("/api/hub/nodes/doctor", dependencies=[Depends(require_bento_token)])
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

    @app.post("/api/hub/signals", dependencies=[Depends(require_bento_token)])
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

    @app.delete("/api/hub/signals/{signal_id}", dependencies=[Depends(require_bento_token)])
    def delete_signal(signal_id: str) -> dict[str, Any]:
        if not db.delete_signal(signal_id):
            raise HTTPException(status_code=404, detail="Signal not found")
        return {"deleted": signal_id}

    @app.post("/api/hub/signals/{signal_id}/promote-idea", dependencies=[Depends(require_bento_token)])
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

    @app.post("/api/hub/ideas", dependencies=[Depends(require_bento_token)])
    def upsert_idea(item: IdeaItem) -> dict[str, Any]:
        return db.upsert_idea(item).model_dump()

    @app.delete("/api/hub/ideas/{idea_id}", dependencies=[Depends(require_bento_token)])
    def delete_idea(idea_id: str) -> dict[str, Any]:
        if not db.delete_idea(idea_id):
            raise HTTPException(status_code=404, detail="Idea not found")
        return {"deleted": idea_id}

    @app.post("/api/hub/ideas/{idea_id}/compile", dependencies=[Depends(require_bento_token)])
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

    @app.post("/api/hub/knowledge", dependencies=[Depends(require_bento_token)])
    def upsert_knowledge(item: KnowledgeRecord) -> dict[str, Any]:
        return db.upsert_knowledge(item).model_dump()

    @app.delete("/api/hub/knowledge/{kid}", dependencies=[Depends(require_bento_token)])
    def delete_knowledge(kid: str) -> dict[str, Any]:
        if not db.delete_knowledge(kid):
            raise HTTPException(status_code=404, detail="Knowledge record not found")
        return {"deleted": kid}

    # --- Risk Register ---
    @app.get("/api/hub/risks")
    def list_risks() -> list[dict[str, Any]]:
        return [r.model_dump() for r in db.list_risks()]

    @app.post("/api/hub/risks", dependencies=[Depends(require_bento_token)])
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

    @app.delete("/api/hub/risks/{rid}", dependencies=[Depends(require_bento_token)])
    def delete_risk(rid: str) -> dict[str, Any]:
        if not db.delete_risk(rid):
            raise HTTPException(status_code=404, detail="Risk not found")
        return {"deleted": rid}

    # --- Product Portfolio & 6-Phase Refactor Tracker ---
    @app.get("/api/hub/products")
    def list_products() -> list[dict[str, Any]]:
        return [p.model_dump() for p in db.list_products()]

    @app.post("/api/hub/products", dependencies=[Depends(require_bento_token)])
    def upsert_product(item: ProductTrack) -> dict[str, Any]:
        return db.upsert_product(item).model_dump()

    # --- Live Bento Event Bus Inspector & Publisher ---
    @app.get("/api/hub/events")
    def list_events(topic: str = "*", limit: int = 80) -> dict[str, Any]:
        from tanukura_bento.telemetry import scrub_telemetry_value

        evts, last_seq = bus.list_events(since_seq=0, topic_pattern=topic, limit=limit)
        return scrub_telemetry_value({"events": [e.model_dump() for e in reversed(evts)], "last_seq": last_seq})

    @app.post("/api/hub/events/publish", dependencies=[Depends(require_bento_token)])
    def publish_event(body: PublishEventPayload) -> dict[str, Any]:
        evt = bus.publish(body.topic, source_app=body.source_app, payload=body.payload, push_to_peers=True)
        return evt.model_dump()

    # --- Live Observability & Console Snapshot (`WC-05`) ---
    def _effective_home() -> Path:
        return Path(bento_home).resolve() if bento_home is not None else get_bento_home()

    def _safe_keys_metadata() -> dict[str, Any]:
        from tanukura_bento.policy.secrets import DEFAULT_KEYRING_SERVICE, resolve_key_keep_vault

        try:
            vault = resolve_key_keep_vault(service=DEFAULT_KEYRING_SERVICE)
        except Exception as exc:
            return {
                "service": DEFAULT_KEYRING_SERVICE,
                "available": False,
                "key_count": 0,
                "key_names": [],
                "native_backend": None,
                "aead": None,
                "vetted_aead": False,
                "kdf": None,
                "warnings": [str(exc)],
            }
        if vault is None:
            return {
                "service": DEFAULT_KEYRING_SERVICE,
                "available": False,
                "key_count": 0,
                "key_names": [],
                "native_backend": None,
                "aead": None,
                "vetted_aead": False,
                "kdf": None,
                "warnings": ["key-keep package unavailable"],
            }
        try:
            desc = dict(vault.describe() or {})
        except Exception as exc:
            desc = {"warnings": [str(exc)]}
        try:
            names = sorted({str(k) for k in (vault.list_keys() or []) if str(k).strip()})
        except Exception:
            names = []
        return {
            "service": str(desc.get("service") or DEFAULT_KEYRING_SERVICE),
            "available": True,
            "key_count": len(names),
            "key_names": names,
            "native_backend": desc.get("native_backend"),
            "aead": desc.get("aead"),
            "vetted_aead": bool(desc.get("vetted_aead", False)),
            "kdf": desc.get("kdf"),
            "warnings": list(desc.get("warnings") or []),
        }

    def _safe_receipt_summaries(home: Path, limit: int) -> list[dict[str, Any]]:
        if not (home / "receipts").is_dir():
            return []
        from tanukura_bento.receipts.ledger import ReceiptLedger
        from tanukura_bento.telemetry import scrub_telemetry_value

        ledger = ReceiptLedger(bento_home=home)
        try:
            items = ledger.list_receipts(limit=max(1, min(200, int(limit))))
        finally:
            ledger.close()
        out: list[dict[str, Any]] = []
        for rcpt in items:
            pred = rcpt.predicate
            out.append(
                scrub_telemetry_value(
                    {
                        "seq": rcpt.seq,
                        "receipt_id": rcpt.receipt_id,
                        "cartridge_id": getattr(pred, "cartridge_id", "") if pred is not None else "",
                        "capability": getattr(pred, "capability", "") if pred is not None else "",
                        "status": getattr(pred, "status", "OK") if pred is not None else "OK",
                        "decision": getattr(pred, "decision", "ALLOW") if pred is not None else "ALLOW",
                        "batch_id": rcpt.batch_id,
                        "merkle_root": rcpt.batch_merkle_root,
                        "receipt_sha256": rcpt.receipt_sha256,
                        "timestamp": getattr(pred, "timestamp", "") if pred is not None else "",
                    }
                )
            )
        return out

    def _safe_runtime_workers(home: Path) -> list[dict[str, Any]]:
        import contextlib

        from tanukura_bento.storage.sqlite_kit import open_strict_sqlite

        db_path = home / "state" / "runtime_registry.db"
        if not db_path.is_file():
            return []
        with contextlib.suppress(Exception):
            with contextlib.closing(open_strict_sqlite(db_path, synchronous="NORMAL", read_only=True)) as conn:
                cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(workers)").fetchall()}
                if not cols:
                    return []
                rows = conn.execute("SELECT * FROM workers ORDER BY rowid DESC LIMIT 100").fetchall()
                return [{k: r[k] for k in r.keys()} for r in rows]
        return []

    @app.get("/api/hub/telemetry", dependencies=[Depends(require_bento_token)])
    def hub_telemetry(limit: int = 50) -> dict[str, Any]:
        from tanukura_bento.telemetry import (
            collect_spark_dashboard_state,
            read_live_telemetry_snapshot,
            scrub_telemetry_value,
        )

        home = _effective_home()
        snap = read_live_telemetry_snapshot(home, limit=limit)
        spark = collect_spark_dashboard_state(home, limit=limit, probe_http=False)
        return scrub_telemetry_value(
            {
                "bento_home": str(home),
                "db_exists": snap["db_exists"],
                "spark_samples": snap["spark_samples"],
                "metric_events": snap["metric_events"],
                "spark_state": spark,
            }
        )

    @app.get("/api/hub/telemetry/spark", dependencies=[Depends(require_bento_token)])
    def hub_telemetry_spark(limit: int = 52) -> dict[str, Any]:
        from tanukura_bento.telemetry import (
            collect_spark_dashboard_state,
            read_live_telemetry_snapshot,
            scrub_telemetry_value,
        )

        home = _effective_home()
        snap = read_live_telemetry_snapshot(home, limit=limit)
        spark = collect_spark_dashboard_state(home, limit=limit, probe_http=False)
        return scrub_telemetry_value(
            {
                **spark,
                "spark_samples": snap["spark_samples"],
                "metric_events": snap["metric_events"],
            }
        )

    @app.get("/api/hub/receipts", dependencies=[Depends(require_bento_token)])
    def hub_receipts(limit: int = 50) -> dict[str, Any]:
        home = _effective_home()
        items = _safe_receipt_summaries(home, limit=limit)
        return {"receipts": items, "count": len(items)}

    @app.get("/api/hub/keys/status", dependencies=[Depends(require_bento_token)])
    def hub_keys_status() -> dict[str, Any]:
        from tanukura_bento.telemetry import scrub_telemetry_value

        return scrub_telemetry_value(_safe_keys_metadata())

    @app.get("/api/hub/sockets/snapshot", dependencies=[Depends(require_bento_token)])
    def hub_sockets_snapshot(verify_peers: bool = False, limit: int = 50) -> dict[str, Any]:
        from tanukura_bento.telemetry import (
            collect_spark_dashboard_state,
            read_live_telemetry_snapshot,
            scrub_telemetry_value,
        )

        home = _effective_home()
        peers = [p.model_dump() for p in reg.discover_peers(verify_health=verify_peers)]
        evts, last_seq = bus.list_events(since_seq=0, limit=min(100, max(1, limit)))
        tel_snap = read_live_telemetry_snapshot(home, limit=limit)
        spark_state = collect_spark_dashboard_state(home, limit=limit, probe_http=False)
        receipts = _safe_receipt_summaries(home, limit=min(50, max(1, limit)))
        workers = _safe_runtime_workers(home)
        keys_meta = _safe_keys_metadata()
        return scrub_telemetry_value(
            {
                "bentod_online": True,
                "endpoint": manifest.base_url,
                "bento_home": str(home),
                "peers": peers,
                "workers": workers,
                "spark_samples": tel_snap["spark_samples"],
                "metric_events": tel_snap["metric_events"],
                "spark_state": spark_state,
                "events": [e.model_dump() for e in reversed(evts)],
                "last_event_seq": last_seq,
                "receipts": receipts,
                "keys": keys_meta,
            }
        )

    # --- Streamable HTTP MCP Endpoint (`/mcp`) backed by shared Bento TUI loadout ---
    from tanukura_bento.mcp_server import mount_mcp_http_routes

    mount_mcp_http_routes(app)

    # --- Strangler Reverse Proxy (`/c/<cartridge-id>/*`) BEFORE catch-all SPA ---
    from tanukura_bento.gateway.proxy import mount_strangler_proxy

    mount_strangler_proxy(
        app,
        supervisor=supervisor,
        registry=reg,
        bento_home=bento_home or get_bento_home(),
    )

    # --- Serve Hosted Web Control Plane SPA ---
    dist_dir = WEB_DIST_DIR if (WEB_DIST_DIR / "index.html").exists() else REPO_WEB_DIST_DIR
    if dist_dir.exists() and (dist_dir / "index.html").exists():
        web_root = dist_dir.resolve()
        assets_dir = web_root / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        def _resolve_spa_path(full_path: str) -> Path | None:
            if not full_path:
                return web_root
            if (
                "\x00" in full_path
                or "\\" in full_path
                or full_path.startswith("/")
                or ntpath.splitdrive(full_path)[0]
                or ":" in full_path
            ):
                return None
            if ".." in PurePosixPath(full_path).parts:
                return None
            try:
                candidate = (web_root / full_path).resolve()
            except (OSError, ValueError):
                return None
            if not candidate.is_relative_to(web_root):
                return None
            return candidate

        @app.get("/{full_path:path}")
        def serve_spa(full_path: str):
            if full_path == "api" or full_path.startswith("api/"):
                raise HTTPException(status_code=404, detail="Not found")
            candidate = _resolve_spa_path(full_path)
            if candidate is None:
                raise HTTPException(status_code=404, detail="Not found")
            try:
                is_file = bool(full_path) and candidate != web_root and candidate.is_file()
            except (OSError, ValueError):
                raise HTTPException(status_code=404, detail="Not found") from None
            if is_file:
                return FileResponse(str(candidate))
            try:
                index_file = (web_root / "index.html").resolve()
                has_index = index_file.is_relative_to(web_root) and index_file.is_file()
            except (OSError, ValueError):
                has_index = False
            if has_index:
                return FileResponse(str(index_file))
            raise HTTPException(status_code=404, detail="Frontend build not found")


create_gateway_app = create_hub_app

