# Tanukura Bento App Continuity Checklist (`v0.0.1`)

Every new tool created under the **Tanukura · Bento** suite should satisfy this checklist so all apps share one unmistakable identity, UX contract, security posture, and inter-app communication layer.

---

## 1. Branding & Documentation Continuity
- [ ] **Naming:** Lowercase kebab-case repo & package name (e.g. `model-mapper`, `pr-proctor`), memorable 2-word alliteration preferred where natural.
- [ ] **Logo Shield:** Include `docs/assets/tanukura-bento-shield.svg` copied verbatim from `tanukura-bento-suite/docs/assets/tanukura-bento-shield.svg`.
- [ ] **README.md Layout:**
  - Centered Tanukura Bento shield (`width="328"`)
  - Centered `# Product Name` + single-line tagline
  - Rounded `style=flat` `shields.io` badges (`Tanukura Bento v0.0.1`, `License: AGPL-3.0-only`, domain badges, tech badges)
  - `## Overview` → `## Tanukura · Bento Platform (v0.0.1)` → Key Capabilities → Tech Stack → Quick Start → License + centered Bento footer
- [ ] **DESIGN.md:** Break deep architecture, Mermaid diagrams (`flowchart`, `stateDiagram-v2`, `sequenceDiagram`), SQLite schemas, and REST API contracts into `DESIGN.md` and link it from `README.md`.
- [ ] **License & Legal:** `AGPL-3.0-only` (`LICENSE`), plus `SECURITY.md`, `CONTRIBUTING.md`, and `CLA.md` before going public.

---

## 2. Architecture & Inter-App Platform Integration
- [ ] **Port Allocation:** Reserve a deterministic localhost port in `tanukura_bento.manifest.BENTO_PORTS` (avoid colliding with `8760` hub, `8761` `model-mapper`, `8765` `pr-proctor`).
- [ ] **Health Endpoint:** Always expose `GET /api/health` returning `{"status": "ok", "app": "<app_id>", "version": "..."}`.
- [ ] **Bento Router:** Mount `create_bento_router(manifest, on_event=...)` to automatically provide:
  - `GET /api/bento/manifest`
  - `GET /api/bento/peers`
  - `POST /api/bento/events`
- [ ] **Lifecycle Registration:** Register on startup and unregister on shutdown via `bento_lifespan` so sibling apps and the `bento status` CLI discover the app automatically.
- [ ] **Event Topics:** Publish dot-namespaced events (`<domain>.<verb>`, e.g. `model.verified`, `pr.reviewed`, `cluster.busy`) to `BentoEventBus` so sibling Bento tools can react without tight coupling.
- [ ] **Durable Local State:** Use SQLite in `WAL` mode under `%APPDATA%\<app_id>` / `~/.local/share/<app_id>` with crash-safe recovery on startup.

---

## 3. UI & Interaction Standards
- [ ] **Design Tokens:** Follow `brand/tokens.css` (dark zinc canvas, cyan/violet/emerald/amber/rose semantic accents).
- [ ] **Modal Contract (`ModalOverlay`):**
  - Clicking outside the modal (`onMouseDown` on backdrop) or pressing `Escape` closes the modal.
  - Any modal with editable state tracks `hasUnsavedChanges` and prompts **Keep editing / Discard / Save & Close** before closing.
- [ ] **Hover Info Cards (`InfoHover`):** Policy/toggle column headings include floating `fixed`-position info cards so tooltips never clip inside scrollable tables.
- [ ] **Live Console (`LogDrawer`):** Collapsible bottom drawer backed by an in-memory ring buffer + persistent log file with `DEBUG`/`INFO` verbosity toggle.
- [ ] **Safe Startup Defaults:** Destructive or GPU-heavy automation starts safely **OFF** (or local-only) until explicitly enabled by the user.

---

## 4. Security, Privacy & Release Hygiene
- [ ] **Zero Secrets on Disk:** Never store API keys, OAuth tokens, or GitHub PATs in SQLite, JSON, or git. Use OS keyrings (`gh auth token`, `savage-keys`) or environment variable names (`api_key_env`).
- [ ] **Zero Personal Data in Git:** No hardcoded local usernames (`C:\Users\...`), personal LAN IPs, or private org names in tracked source/test files—derive paths dynamically or via env vars.
- [ ] **Clean Upstream Dependencies:** Never patch third-party git repos in place; wrap external engines cleanly via operator configs and bridges.
- [ ] **Verification Gate:** `uv run ruff check`, `uv run pytest -v`, `bun run typecheck`, `bun run build`, and SSH-signed commits (`git commit -S`) before publishing public repos.
