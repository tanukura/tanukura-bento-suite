# tanukura-bento-suite — Agent Guardrails & Contracts

Read the root `../AGENTS.md` first. This repository owns the Tanukura Bento platform foundation, Code Puppy TUI takeover, collapsible telemetry drawer, live hardware/cluster telemetry, and animated splash screen.

## 1. Do Not Overhaul Working Code
- Make minimal, surgical edits scoped strictly to the user's request.
- Do not replace pax's editor (`BentoEditorMixin` is intentionally chrome-only; never re-implement `frame()` or `paint()`).
- Do not break `tanukura_bento` contracts or alter unrelated cartridges/tests.

## 2. Non-Negotiable Drawer, Telemetry & UX Contracts

1. **Strict Drawer Tabs, Hotkeys & Styling (`drawer_panels.py`, `chat_tui.py`, `bento_editor.py`):**
   - Drawer tabs are strictly **`[TENSOR] EMULATOR`** (`DRAWER_PANELS = ("tensor", "emulator")`), where `TENSOR` is the live Console Deck + Compute telemetry dashboard and `EMULATOR` is the Cartridge Blaster workshop. (Keep `TensorPanel.feed` running in the background for Spark SSH/GPU telemetry without adding a duplicate old Tensor tab.)
   - Active drawer controls are strictly: `ctrl+d` (toggle drawer on empty prompt), `alt+←/→` (drawer width), `alt+y` (cycle tabs), and `alt+m` (toggle keyboard focus onto `MENU` / `EMULATOR`; `Esc` returns focus to chat).
   - Do **NOT** re-bind `ctrl+f`, `ctrl+t`, `alt+s`, `alt+-`, `alt++`, `alt+=`, or `alt+p`.
   - Tab strip: selected tab (`[TENSOR]` / `[EMULATOR]`, brackets + word) in red (`theme.primary`), inactive tab in cream (`theme.cream`).
   - Closed drawer footer MUST show `ctrl+d Open Drawer` with hotkey commands in cream (`theme.cream`) and action labels in red (`theme.primary`).
   - Open drawer bottom hint row MUST show `ctrl+d drawer · alt←/→ width · alt+y tab · alt+m menu` when unfocused, or `esc chat · ↑/↓ move · enter select · alt+y tab` when focused (cream keys, red actions).
   - Blasted cartridges persist to `<code_puppy state>/tanukura/cartridges/*.cart.toml` (`cartridge_runtime.py`) with built-in **`SAMURAI-KATANA`** seeded automatically. Live Boot/Shutdown runs off-thread via `tanukura-tensor services ensure/stop` and MUST NEVER stop the warm GB10 TensorFold cluster.

2. **Fresh Sessions Start Clean (`pup_entry.py`, `banner_takeover.py`, `bento_editor.py`, `pax_plugin.py`):**
   - Every new session launch (and `/new` / `/clear`) MUST clear prior TTY viewport + scrollback (`\x1b[2J\x1b[3J\x1b[H`), pax `TranscriptBuffer`, `ChatFrame.transcript`, and stale live turn status (`reset_live_status()`). No previous chat context may bleed into a new session.

3. **Fast, Non-Blocking Live Telemetry (`telemetry.py`, `chat_tui.py`):**
   - **`ClusterEnginePoller` MUST NOT stall live nodes behind dead endpoints.**
     - Default poll interval MUST stay `<= 0.5s`.
     - Scrape due endpoints concurrently (`ThreadPoolExecutor`), publish each live endpoint into `_by_api` immediately on response, skip `/health` if `/metrics` timed out, and back off unreachable standby/worker APIs (e.g., TP2 rank-1 `spark-b:8888`) for `>= 10s`.
     - Keep HTTP timeouts short (`<= 0.6s`) and reuse a module-level opener.
     - Keep the RPS sliding window responsive (`<= 15s`, currently `10s`).
   - **`ChatFrame.split_column()` MUST poll `compute_source`** (throttled ~`0.4s`) so the split drawer refreshes live during `_stamp_chrome()` ticks even when the chat pane is idle or streaming.
   - Read `tanukura-tensor/tensor.toml` via stdlib `tomllib` — do NOT assume `tanukura_tensor` is installed in this venv.
   - Local `nvidia-smi` polling MUST keep extended metrics (SM%, VRAM, memory bandwidth%, PCIe fabric%, power draw/cap, temp, thermal/power throttle).
   - `parse_prometheus_engine()` MUST continue returning `ttft_p50_ms`, `ttft_p95_ms`, `ttft_p99_ms`, `ttft_sum_s`, `ttft_count`, differential `ttft_buckets_ms`, `itl_ms`, `queue_depth`, `running_requests`, `kv_cache_pct`, `preemptions`, `evictions`, `errors`, `error_rate`, `device_mem_gb`, and `model`.
   - Do **NOT** add disk history persistence (`compute_history.jsonl`) to `ComputePanel`; live prompt/turn timestamps stay strictly in memory (`mark_prompt_sent`, `mark_turn_started`).

4. **Extended Splash Finale (`splash_takeover.py`):**
   - Preserve the extended finale (`HANKO_TICKS`, vermilion `#C8102E` `狸蔵` Hanko seal inside-outward obliteration into full-stage static + fade-out) and the Kodo *"O-Daiko"* taiko audio score (`tests/test_splash_takeover.py`).

## 3. Verification
Before reporting done, run pytest and ruff on touched areas:
```powershell
.\.venv\Scripts\python.exe -m pytest -p no:cacheprovider tests/test_compute_drawer.py tests/test_drawer_panels.py tests/test_chat_tui.py tests/test_telemetry.py tests/test_bento_editor_seams.py tests/test_banner_takeover.py tests/test_splash_takeover.py
.\.venv\Scripts\ruff.exe check src/ tests/
```
Never weaken existing regression tests to force an edit through.
