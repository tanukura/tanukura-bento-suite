<div align="center">

<a href="https://github.com/tanukura">
  <img src="docs/assets/tanukura-bento-shield.svg" alt="Tanukura Bento Suite v0.0.1" width="328" />
</a>

<br />

# Tanukura Bento Suite

**Platform Foundation, Inter-App Communication SDK &amp; Continuity Standards for the Tanukura Local-First AI Platform**

<p>
  <a href="https://github.com/tanukura"><img src="https://img.shields.io/badge/Tanukura-Bento_v0.0.1-BA2F1D?style=flat" alt="Tanukura Bento v0.0.1" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-blue" alt="License MIT" /></a>
  <a href="DESIGN.md"><img src="https://img.shields.io/badge/Docs-DESIGN.md-10B981?style=flat" alt="Platform Design" /></a>
  <a href="standards/APP_CHECKLIST.md"><img src="https://img.shields.io/badge/Standards-App_Checklist-7C3AED?style=flat" alt="App Checklist" /></a>
</p>

<p>
  <img src="https://img.shields.io/badge/Python-3.12+-3776AB?style=flat&logo=python&logoColor=white" alt="Python 3.12+" />
  <img src="https://img.shields.io/badge/FastAPI-Drop--In_Router-009688?style=flat&logo=fastapi&logoColor=white" alt="FastAPI" />
  <img src="https://img.shields.io/badge/SQLite-WAL_Event_Bus-003B57?style=flat&logo=sqlite&logoColor=white" alt="SQLite WAL Event Bus" />
  <img src="https://img.shields.io/badge/Discovery-Zero--Daemon_Local-F59E0B?style=flat" alt="Zero-Daemon Local Discovery" />
  <img src="https://img.shields.io/badge/Visibility-Private_Core-52525B?style=flat" alt="Private Core" />
</p>

<p>
  <em>
    The unifying backbone that turns standalone <a href="https://github.com/tanukura"><strong>Tanukura Bento</strong></a>
    tools into one cohesive, inter-communicating local AI platform.
  </em>
</p>

</div>

---

## Overview

Every tool in the **Tanukura · Bento** suite is designed to stand cleanly on its own—yet become dramatically more powerful when sibling Bento boxes run side by side. **`tanukura-bento-suite`** is the shared platform foundation that guarantees continuity across every app we build:

- **Zero-Daemon Local Discovery (`BentoRegistry`):** Atomic localhost app registry (`%APPDATA%\tanukura\bento\registry.json`) with live HTTP health probing so apps find each other automatically without Docker, mDNS, or a central broker.
- **Typed Inter-App RPC (`BentoClient`):** Call any sibling Bento box by `app_id` (e.g. `client.get("model-mapper", "/api/models")` or `client.post("pr-proctor", "/api/toggle", ...)`) with automatic URL resolution.
- **Durable Local Event Bus (`BentoEventBus`):** SQLite `WAL` shared event log (`events.db`) with glob-pattern subscriptions and best-effort HTTP push (`POST /api/bento/events`) so apps react to each other in real time (`model.verified`, `pr.reviewed`, `cluster.busy`, `benchmark.recorded`, `stream.drift_detected`).
- **2-Line FastAPI Drop-In (`create_bento_router` &amp; `bento_lifespan`):** Standardizes `/api/bento/manifest`, `/api/bento/peers`, and `/api/bento/events` across every Bento box.
- **Hosted Control Plane Webapp (`web/` on `:8760` — Dogfooding the SDK):** Runs via `uv run bento hub` to manage the **Weak-Signal Intelligence Radar**, **Zero-to-One V3 Idea Accelerator**, **Institutional Memory (`ADRs`, `Postmortems`, `Anti-Patterns`, `Blueprints`)**, **Cross-Product Risk Register**, **6-Phase Modular Refactor Tracker**, and a live **SDK &amp; Event Bus Dogfood Lab**.
- **Brand, UX &amp; Engineering Continuity:** Canonical Tanukura `狸` shield ([docs/assets/tanukura-bento-shield.svg](docs/assets/tanukura-bento-shield.svg)), dark-mode CSS tokens ([brand/tokens.css](brand/tokens.css)), port registry, and [standards/APP_CHECKLIST.md](standards/APP_CHECKLIST.md).

> For full platform architecture, Mermaid inter-app communication diagrams, event topic catalogs, and the evolution roadmap to a unified **Bento Hub**, see **[DESIGN.md](DESIGN.md)**.

---

## Tanukura · Bento Suite Roster (`v0.0.1`)

| App ID | Default Port | Repository | Role in the Platform |
| :--- | :---: | :--- | :--- |
| **`bento-hub`** *(planned)* | `8760` | *Upcoming* | Unified tray launcher, cross-app dashboard, and live Bento Event Bus monitor. |
| **`model-mapper`** | `8761` | [`tanukura-tools/model-mapper`](https://github.com/tanukura/tanukura-tools/tree/main/model-mapper) | Standalone zero-copy Model Vault, SHA-256 validator &amp; visual Node Map for 25+ AI apps. |
| **`pr-proctor`** | `8765` | [`tanukura-tools/pr-proctor`](https://github.com/tanukura/tanukura-tools/tree/main/pr-proctor) | Local Mission Control for automated PR reviews, DGX Spark Auto-Yield, SmolVM isolation &amp; tok/s benchmarking. |
| **`stream-steward`** | `8770` | [`tanukura-tools/stream-steward`](https://github.com/tanukura/tanukura-tools/tree/main/stream-steward) | Upstream drift analyzer and wrapper sync pipeliner for keeping operator wrappers aligned with moving upstreams. |
| **`tanukura-bento-suite`** | *SDK / Spec* | *This repo (private)* | Shared platform SDK, event bus, local discovery, brand assets &amp; app standards. |

---

## Quick Start (Plug Any Bento App into the Platform)

```bash
uv sync --extra dev
uv run pytest -v

# Build and launch the hosted Tanukura Bento Hub Control Plane (http://127.0.0.1:8760)
cd web && bun install && bun run build && cd ..
uv run bento hub

# Inspect running Bento boxes, reserved ports, and cross-app events
uv run bento status
uv run bento ports
uv run bento events --topic "pr.*"
```

### Mounting Bento in a FastAPI App (3 Lines)

```python
from fastapi import FastAPI
from tanukura_bento import BENTO_PORTS, BentoAppManifest, BentoEventBus, bento_lifespan, create_bento_router

manifest = BentoAppManifest(
    app_id="pr-proctor",
    name="PR Proctor",
    version="0.1.0",
    base_url=f"http://127.0.0.1:{BENTO_PORTS['pr-proctor']}",
    port=BENTO_PORTS["pr-proctor"],
    provides=["pr.reviews", "llm.telemetry", "llm.benchmarks"],
    event_topics=["pr.reviewed", "cluster.busy", "benchmark.recorded"],
    event_subscriptions=["model.verified", "model.mapped"],
)

app = FastAPI(lifespan=lambda a: bento_lifespan(a, manifest))
app.include_router(create_bento_router(manifest))

# Publish an event to sibling Bento apps anytime:
BentoEventBus().publish("pr.reviewed", source_app="pr-proctor", payload={"pr_id": "tanukura/model-mapper#1", "verdict": "APPROVE"})
```

---

## Repository Layout

```text
tanukura-bento-suite/
├── brand/
│   └── tokens.css                      # Canonical Tanukura dark-mode UI & seal palette
├── docs/assets/
│   └── tanukura-bento-shield.svg       # Official Tanukura Bento v0.0.1 hanko shield
├── standards/
│   └── APP_CHECKLIST.md                # Continuity, UX, security & release checklist
├── src/tanukura_bento/
│   ├── manifest.py                     # BentoAppManifest, BentoEvent & port registry
│   ├── registry.py                     # Zero-daemon localhost discovery & health probes
│   ├── bus.py                          # BentoClient (HTTP RPC) + BentoEventBus (SQLite WAL)
│   ├── fastapi_kit.py                  # Drop-in /api/bento/* router & lifespan helper
│   └── cli.py                          # `bento` CLI (status, ports, events)
├── tests/test_bento.py
├── DESIGN.md                           # Platform architecture, Mermaid flows & event catalog
├── LICENSE                             # MIT
└── pyproject.toml
```

---

## License

MIT License ([`MIT`](LICENSE)).

<div align="center">
  <sub>Crafted by <a href="https://github.com/tanukura"><strong>Tanukura</strong></a> · Core Foundation of the <strong>Bento v0.0.1</strong> Platform · <a href="DESIGN.md">Platform Design</a></sub>
</div>
