<div align="center">

<a href="https://github.com/tanukura">
  <img src="docs/assets/tanukura-bento-shield.svg" alt="Tanukura Bento Suite v0.0.1" width="280" />
</a>

# Tanukura Bento Suite — Platform Design &amp; Inter-App Protocol

<p>
  <a href="README.md"><img src="https://img.shields.io/badge/Back_to-README-18181B?style=flat" alt="Back to README" /></a>
  <a href="https://github.com/tanukura"><img src="https://img.shields.io/badge/Tanukura-Bento_v0.0.1-BA2F1D?style=flat" alt="Tanukura Bento v0.0.1" /></a>
  <a href="standards/APP_CHECKLIST.md"><img src="https://img.shields.io/badge/Checklist-APP__CHECKLIST.md-7C3AED?style=flat" alt="Checklist" /></a>
</p>

</div>

---

## 1. Platform Vision: Modular Boxes, Holistic Experience

Each **Tanukura Bento** tool solves one concrete local-AI workflow completely on its own—zero mandatory cloud accounts, zero mandatory Docker stacks, zero lock-in. When multiple Bento boxes are installed on the same workstation, **`tanukura-bento-suite`** stitches them into a unified platform through three lightweight primitives:

1. **Zero-Daemon Local Discovery (`registry.json`):** Every running Bento box announces its manifest, port, capabilities, and subscriptions on localhost.
2. **Peer-to-Peer HTTP RPC (`BentoClient`):** Any box (or CLI / AI agent) can query or command a sibling box by logical `app_id` without hardcoding ports or URLs.
3. **Hybrid SQLite WAL + HTTP Push Event Bus (`BentoEventBus`):** Events are durably logged to a shared local SQLite WAL database (`events.db`) *and* pushed in real time to any currently running peer subscribed to a matching topic glob (`model.*`, `pr.*`, `cluster.*`). Offline peers catch up cleanly via `since_seq` on next launch.

---

## 2. Inter-App Mesh & Event Bus Architecture

```mermaid
flowchart TB
    subgraph SHARED["Shared Local Bento State (%APPDATA%/tanukura/bento)"]
        REG["registry.json<br/>Atomic Manifest Registry"]
        EVDB[("events.db (SQLite WAL)<br/>Durable Cross-App Event Log")]
        HUBDB[("hub.db (SQLite WAL)<br/>Signals · Ideas · ADRs · Risks · Refactor")]
    end

    subgraph HUB["bento-hub (:8760 · web/ Control Plane)"]
        HUB_API["/api/bento/* (Dogfooded) + /api/hub/*"]
        HUB_CORE["Signal Radar · V3 Idea Compiler · Risk Register · SDK Lab"]
    end

    subgraph MM["model-mapper (:8761)"]
        MM_API["/api/bento/* + Vault API"]
        MM_CORE["Zero-Copy Links · SHA-256 · Node Map"]
    end

    subgraph PP["pr-proctor (:8765)"]
        PP_API["/api/bento/* + Proctor API"]
        PP_CORE["Auto-Yield · Review Dispatcher · tok/s Tracker"]
    end

    subgraph SS["stream-steward (:8770)"]
        SS_API["/api/bento/* + Stream API"]
        SS_CORE["Upstream Drift Filter · Semantic Triage · Worktree Sync"]
    end

    subgraph AGENTS["CLI & Local Agents"]
        CLI["bento CLI (hub · status · ports · events)"]
        PUPPY["code-puppy + Skills"]
    end

    HUB_API <-->|"dogfood register & discover"| REG
    MM_API <-->|"register / discover"| REG
    PP_API <-->|"register / discover"| REG
    SS_API <-->|"register / discover"| REG
    CLI --> REG
    PUPPY --> REG

    HUB_API <-->|"read / write governance"| HUBDB
    HUB_API <-->|"live tail & publish"| EVDB
    MM_API <-->|"publish / poll"| EVDB
    PP_API <-->|"publish / poll"| EVDB
    SS_API <-->|"publish / poll"| EVDB

    MM_API -.->|"HTTP push (model.*)"| PP_API
    PP_API -.->|"HTTP push (cluster.* / benchmark.*)"| MM_API
    PP_API <-->|"BentoClient RPC"| MM_API
    SS_API -.->|"HTTP push (stream.*)"| HUB_API
```

---

## 3. Concrete Cross-App Communication Scenarios

### Scenario A: Verified Model Lifecycle (`model-mapper` ↔ `pr-proctor`)
```mermaid
sequenceDiagram
    participant MM as model-mapper (:8761)
    participant BUS as BentoEventBus (WAL + Push)
    participant PP as pr-proctor (:8765)

    MM->>BUS: publish("model.verified", {model: "DeepSeek-V4.1-Flash", sha256: "ok", quant: "FP8"})
    BUS->>PP: POST /api/bento/events (matched subscription "model.*")
    Note over PP: Tags endpoint model as SHA-256 verified in Models & Performance UI

    PP->>BUS: publish("benchmark.recorded", {model: "DeepSeek-V4.1-Flash", avg_decode_tps: 54.2, peak_vram_gb: 104.2})
    BUS->>MM: POST /api/bento/events (matched subscription "benchmark.*")
    Note over MM: Surfaces real-world tok/s & VRAM badge directly inside Vault Browser!
```

### Scenario B: Cluster Contention Protection (`code-puppy` ↔ `pr-proctor` ↔ Future Boxes)
```mermaid
sequenceDiagram
    participant CP as code-puppy / Agent
    participant PP as pr-proctor (:8765)
    participant BUS as BentoEventBus
    participant BOX as Future Eval / Batch Box

    CP->>PP: Interactive Spark traffic detected (Auto-Yield -> yielding_busy)
    PP->>BUS: publish("cluster.busy", {endpoint: "ep_spark_tp", connections: 1})
    BUS->>BOX: POST /api/bento/events (matched "cluster.*")
    Note over BOX: Pauses background eval/batch jobs automatically until cluster.idle!
```

---

## 4. Communication Patterns: When to Use Which

| Channel | Mechanism | Best For | Guarantees |
| :--- | :--- | :--- | :--- |
| **1. Discovery** | `BentoRegistry` (`registry.json` + `/api/health`) | Finding which sibling Bento boxes are installed & currently running on localhost | Zero daemon, atomic file writes, stale PID cleanup |
| **2. Direct RPC** | `BentoClient` (HTTP JSON over `127.0.0.1`) | Synchronous queries & explicit commands (`GET /api/models`, `POST /api/toggle`) | Request/response with typed status errors |
| **3. Local Event Bus** | `BentoEventBus` (`events.db` WAL + best-effort HTTP push) | Loose coupling & reactive cross-app updates (`model.verified`, `pr.reviewed`, `cluster.busy`) | Durable in SQLite WAL; offline apps replay from `since_seq` |
| **4. Shared Brand/UI** | `brand/tokens.css` + `tanukura-bento-shield.svg` + `APP_CHECKLIST.md` | Visual & interaction continuity across every Bento web/desktop UI | Consistent dark zinc surfaces, modals, hover cards, logs |

---

## 5. Canonical Event Topic Catalog (`v0.0.1`)

All Bento events follow `<domain>.<action>` naming:

| Topic | Producer | Typical Payload Fields | Potential Consumers |
| :--- | :--- | :--- | :--- |
| `model.discovered` | `model-mapper` | `family`, `path`, `format`, `bytes` | `bento-hub`, inventory indexers |
| `model.verified` | `model-mapper` | `model_id`, `sha256_status`, `format`, `quant` | `pr-proctor`, `bento-hub` |
| `model.mapped` | `model-mapper` | `model_id`, `app_id`, `target_path`, `link_type` | `pr-proctor` (re-probe endpoints) |
| `model.quarantined` | `model-mapper` | `model_id`, `reason`, `quarantine_path` | `pr-proctor` (warn if active model quarantined) |
| `pr.discovered` | `pr-proctor` | `pr_id`, `repo`, `author_category`, `ci_status` | `bento-hub`, notifications |
| `pr.reviewed` | `pr-proctor` | `pr_id`, `verdict`, `blocking_count`, `duration_s` | `bento-hub`, agent workflows |
| `benchmark.recorded` | `pr-proctor` | `model`, `pr_id`, `avg_decode_tps`, `peak_decode_tps`, `peak_vram_bytes` | `model-mapper` (real-world speed badge!), `bento-hub` |
| `cluster.busy` / `cluster.idle` | `pr-proctor` | `endpoint_id`, `connections`, `decode_tps` | Any background GPU batch/eval Bento box |
| `stream.drift_detected` | `stream-steward` | `stream_id`, `upstream_repo`, `commits_behind`, `risk_level`, `contract_hits` | `pr-proctor`, `bento-hub` |
| `stream.sync_completed` | `stream-steward` | `stream_id`, `from_sha`, `to_sha`, `status` | `pr-proctor`, `bento-hub` |
| `signal.scored` | `bento-hub` | `signal_id`, `title`, `combined_score`, `status` (`spike_ready` at `>= 8/10`) | `bento-hub`, strategy & triage workflows |
| `idea.compiled` | `bento-hub` | `idea_id`, `title`, `stage`, `target_tier`, `prompt_chars` | `bento-hub`, local AI coding agents |
| `risk.flagged` | `bento-hub` | `risk_id`, `title`, `risk_class`, `severity`, `blast_radius` | `bento-hub`, release & refactor gates |

---

## 6. Deterministic Port Allocation

| Port | Reserved For | Notes |
| :---: | :--- | :--- |
| `8760` | `bento-hub` | Hosted `web/` Control Plane (`uv run bento hub`) — dogfoods `/api/bento/*`, Signal Radar, Idea Accelerator, Knowledge/ADRs & Risk/Refactor Governance |
| `8761` | `model-mapper` | Zero-copy Model Vault & Node Map |
| `8765` | `pr-proctor` | Automated PR Review & Spark Auto-Yield Mission Control |
| `8770` | `stream-steward` | Upstream Drift Analyzer & Wrapper Sync Pipeliner |
| `8771–8799` | *Upcoming Bento Boxes* | Allocated sequentially in `tanukura_bento.manifest.BENTO_PORTS` |

---

## 7. Security & Local-Only Boundaries

1. **Loopback Only by Default:** Every Bento box binds strictly to `127.0.0.1` unless the user explicitly configures `--host`.
2. **Zero Secrets in Events or Registry:** `registry.json`, `events.db`, `hub.db`, and `/api/bento/*` payloads must **never** include GitHub tokens, API keys, or private credentials.
3. **Fail-Open Standalone Operation:** If no sibling Bento boxes are running—or if `tanukura-bento-suite` is unreachable—every Bento tool must continue operating 100% standalone without errors.
4. **Tiered Ownership & Sunset Discipline:** Every `BentoAppManifest` declares its `tier` (`tier1_kernel`, `tier2_shared`, `tier3_product`), `status` (`active`, `experimental`, `deprecated`), `sunset_date`, `permissions`, and `fallback_adapter` so experimental capabilities snap on and off cleanly.

---

## 8. Evolution Roadmap: From Standalone Boxes to Bento Hub

```mermaid
flowchart LR
    P1["Phase 1 (Done · v0.0.1)<br/>Standalone Bento Boxes<br/>model-mapper · pr-proctor · stream-steward<br/>Shared Brand + SDK Contract"]
    P2["Phase 2 (Done · v0.0.1)<br/>Hosted Bento Hub (:8760)<br/>SDK Dogfooding + Signal Radar<br/>V3 Idea Compiler · ADRs · Risk Register"]
    P3["Phase 3 (v0.1.0)<br/>Live Cross-Box Mesh<br/>model.verified <-> benchmark.recorded<br/>stream.drift_detected -> pr-proctor"]

    P1 --> P2 --> P3
```
