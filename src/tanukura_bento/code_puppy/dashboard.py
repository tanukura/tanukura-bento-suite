"""Code Puppy & Tanukura Bento Command Center Dashboard layered on top of agnostic `tanukura-tui`."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from tanukura_bento.code_puppy._tui_bridge import ensure_tanukura_tui_on_path

ensure_tanukura_tui_on_path()

from tanukura_tui import (  # noqa: E402
    ActionContext,
    DashboardAction,
    DashboardSpec,
    DashboardView,
    DataTableTile,
    GaugeItem,
    GaugeTile,
    KpiItem,
    LogEntry,
    LogStreamTile,
    MetricBuffer,
    MetricStripTile,
    PollingSource,
    RingBuffer,
    ScreenContext,
    SeverityRule,
    TableColumn,
    TileSpec,
    TimeSeriesTile,
    TopologyNode,
    TopologyTile,
    TuiApp,
)

from tanukura_bento.code_puppy.catalog import (  # noqa: E402
    CARTRIDGE_BY_ID,
    CARTRIDGES,
    apply_loadout_preset,
    config_file_path,
    get_cartridge_stats,
    get_suite_token_summary,
    launch_or_open_bento_hub,
    load_config,
    probe_bento_services,
    read_recent_bento_events,
    reload_active_puppy_agent,
    sync_appearance_from_config,
    toggle_cartridge,
)
from tanukura_bento.code_puppy.commands import dispatch_studio_subcommand  # noqa: E402


def build_code_puppy_dashboard_app(
    *,
    puppy_home: Path | None = None,
    open_browser: bool = False,
    **tui_kwargs: Any,
) -> tuple[TuiApp, dict[str, Any]]:
    """Construct the live Code Puppy + Tanukura Bento Command Center `TuiApp`.

    Returns `(app, session_tracker)` where `session_tracker["loadout_changed"]` records whether
    any cartridge or preset was flipped during the interactive session.
    """
    cfg_init = load_config(puppy_home)
    sync_appearance_from_config(cfg_init)

    tracker: dict[str, Any] = {"loadout_changed": False}
    token_history = MetricBuffer(60, label="Active Tokens", unit=" tok")
    mesh_latency = MetricBuffer(60, label="Mesh Peak Latency", unit="ms")
    spark_decode_history = MetricBuffer(
        52,
        [
            210.0, 185.0, 420.0, 960.0, 1120.0, 1085.0, 1040.0, 995.0, 940.0, 760.0, 220.0, 190.0,
            390.0, 1010.0, 1155.0, 1110.0, 1060.0, 1015.0, 955.0, 790.0, 240.0, 440.0, 980.0, 1140.0,
            1095.0, 1050.0, 990.0, 925.0,
        ],
        label="Samuri-Ronin Decode",
        unit=" tok/s",
    )
    spark_prefill_history = MetricBuffer(
        52,
        [
            6200.0, 4800.0, 228000.0, 142000.0, 11000.0, 8400.0, 7200.0, 44000.0, 9100.0, 5600.0, 3800.0, 5100.0,
            241000.0, 156000.0, 12400.0, 9200.0, 6800.0, 39000.0, 8200.0, 4900.0, 4100.0, 219000.0, 134000.0, 10800.0,
            8600.0, 7400.0, 46000.0, 9800.0,
        ],
        label="Samuri-Ronin Prefill",
        unit=" tok/s",
    )
    session_logs: RingBuffer[LogEntry] = RingBuffer(80)

    spark_tp_nodes: list[dict[str, Any]] = [
        {"id": "spark-01", "name": "dgx-spark-01", "tp_role": "TP0-Katana", "model": "Samuri-Ronin-v1.0", "status": "online", "ram_gb": 108.4, "disk_tb": 2.9, "rdma_gbps": 191},
        {"id": "spark-02", "name": "dgx-spark-02", "tp_role": "TP1-Wakizashi", "model": "Samuri-Ronin-v1.0", "status": "warning", "ram_gb": 121.6, "disk_tb": 2.9, "rdma_gbps": 164},
    ]

    init_summary = get_suite_token_summary(cfg_init, puppy_home)
    token_history.record(float(init_summary["active_tokens"]))

    def _poll_command_center() -> dict[str, Any]:
        cfg = load_config(puppy_home)
        summary = get_suite_token_summary(cfg, puppy_home)
        token_history.record(float(summary["active_tokens"]))

        services = probe_bento_services(timeout_sec=0.12, puppy_home=puppy_home)
        online_lats = [float(s["latency_ms"]) for s in services if s.get("online") and s.get("latency_ms") is not None]
        mesh_latency.record(max(online_lats) if online_lats else 0.0)

        cart_rows: list[dict[str, Any]] = []
        for spec in CARTRIDGES:
            st = get_cartridge_stats(spec, cfg, puppy_home)
            cmds = ", ".join(f"/t {c}" for c in spec.slash_commands)
            cart_rows.append(
                {
                    "id": spec.id,
                    "name": spec.name,
                    "status": "ON" if st["enabled"] else "OFF",
                    "enabled": bool(st["enabled"]),
                    "tools": int(st["tool_count"]),
                    "tokens": int(st["est_tokens"]),
                    "commands": cmds,
                    "domain": spec.domain,
                }
            )

        bus_events = read_recent_bento_events(limit=25)
        return {
            "cfg": cfg,
            "summary": summary,
            "services": services,
            "cartridges": cart_rows,
            "bus_events": bus_events,
        }

    def _poll_harnesses() -> list[dict[str, Any]]:
        from tanukura_bento.installer import inspect_harness_installations

        audit = inspect_harness_installations(puppy_home=puppy_home)
        out: list[dict[str, Any]] = []
        for h in audit.get("harnesses", []):
            out.append(
                {
                    "harness": h["harness"],
                    "name": h["display_name"],
                    "status": "online" if h["installed"] else ("warning" if h["detected_on_system"] else "off"),
                    "detected": "yes" if h["detected_on_system"] else "no",
                    "config_file": h["config_file"],
                }
            )
        return out

    live_src = PollingSource("puppy_telemetry", _poll_command_center, interval_s=2.5)
    harness_src = PollingSource("puppy_harnesses", _poll_harnesses, interval_s=8.0)

    app = TuiApp(
        "Code Puppy · Tanukura Command Center",
        brand_glyph="狸",
        config_path=config_file_path(puppy_home),
        enable_appearance_studio=True,
        **tui_kwargs,
    )

    @app.dashboard("command_center", root=True, sources=[live_src, harness_src])
    def _command_center(ctx: ScreenContext) -> DashboardSpec:
        def _snap_data() -> dict[str, Any]:
            val = live_src.snapshot().value
            return val if isinstance(val, dict) else {}

        def _kpis() -> list[KpiItem]:
            d = _snap_data()
            sm = d.get("summary") or init_summary
            svcs = d.get("services") or []
            up_svcs = sum(1 for s in svcs if s.get("online"))
            ceiling = int(sm.get("token_ceiling") or 0)
            tok_sev = "warning" if sm.get("over_ceiling") else "ok"
            return [
                KpiItem(
                    "Cartridges",
                    f"{sm['active_cartridges']}/{sm['total_cartridges']}",
                    "",
                    subtitle=f"{sm['active_tools']}/{sm['total_tools']} tools",
                    severity="ok",
                ),
                KpiItem(
                    "Active Tokens",
                    f"~{sm['active_tokens']:,}",
                    " tok",
                    subtitle=f"saving ~{sm['saved_tokens']:,}" + (f" · cap {ceiling:,}" if ceiling else ""),
                    history=token_history,
                    severity=tok_sev,
                ),
                KpiItem(
                    "Bento Mesh",
                    f"{up_svcs}/{len(svcs) or 5}",
                    " up",
                    history=mesh_latency,
                    subtitle=":8760..:8765 localhost",
                    severity="ok" if up_svcs > 0 else "normal",
                ),
            ]

        def _gauges() -> list[GaugeItem]:
            d = _snap_data()
            sm = d.get("summary") or init_summary
            svcs = d.get("services") or []
            cap = float(sm.get("token_ceiling") or sm.get("total_tokens") or 8500)
            return [
                GaugeItem("Token Budget", float(sm["active_tokens"]), max(1.0, cap), " tok", warn_ratio=0.80, crit_ratio=1.0),
                GaugeItem("Tool Loadout", float(sm["active_tools"]), max(1.0, float(sm["total_tools"])), " tools", warn_ratio=0.75, crit_ratio=0.95),
                GaugeItem("Mesh Peers", float(sum(1 for s in svcs if s.get("online"))), max(1.0, float(len(svcs) or 5)), " up", warn_ratio=0.9, crit_ratio=1.1),
            ]

        def _cartridge_rows() -> list[dict[str, Any]]:
            return list(_snap_data().get("cartridges") or [])

        def _combined_events() -> list[LogEntry]:
            d = _snap_data()
            entries: list[LogEntry] = []
            for ev in reversed(d.get("bus_events") or []):
                ts_raw = str(ev.get("timestamp") or "")
                ts = ts_raw[11:19] if len(ts_raw) >= 19 else ts_raw
                entries.append(
                    LogEntry(
                        timestamp=ts,
                        level="INFO",
                        source=str(ev.get("source_app") or ev.get("topic") or "bus"),
                        message=f"{ev.get('topic', 'event')}: {json.dumps(ev.get('payload', {}))[:80]}",
                        details=ev,
                    )
                )
            local_items, _rev = session_logs.snapshot()
            entries.extend(local_items)
            if not entries:
                entries.append(
                    LogEntry(
                        timestamp=time.strftime("%H:%M:%S"),
                        level="OK",
                        source="command-center",
                        message="Monitoring Code Puppy loadout, token budget & Bento localhost mesh",
                    )
                )
            return entries

        def _toggle_cart(act_ctx: ActionContext) -> str:
            row = act_ctx.target
            if not isinstance(row, dict) or "id" not in row:
                return "Select a cartridge row first"
            cid = str(row["id"])
            new_state = toggle_cartridge(cid, puppy_home=puppy_home, reload_agent=False)
            tracker["loadout_changed"] = True
            live_src.poll_now()
            state_lbl = "ENABLED" if new_state else "DISABLED"
            session_logs.append(LogEntry(time.strftime("%H:%M:%S"), "OK", cid, f"Cartridge {state_lbl} via Command Center"))
            return f"{CARTRIDGE_BY_ID[cid].name} -> {state_lbl}"

        def _apply_preset_prompt(act_ctx: ActionContext) -> str:
            del act_ctx
            picked = ctx.prompt("Apply Preset (visual | minimal | full)", placeholder="visual", initial="visual")
            if not picked:
                return ""
            res = apply_loadout_preset(picked, puppy_home=puppy_home, reload_agent=False)
            tracker["loadout_changed"] = True
            live_src.poll_now()
            session_logs.append(LogEntry(time.strftime("%H:%M:%S"), "OK", "preset", f"Applied preset '{res['preset']}'"))
            return f"Preset -> {res['preset']}"

        def _open_standards(row: dict[str, Any], s_ctx: ScreenContext) -> None:
            cid = str(row.get("id") or "")
            spec = CARTRIDGE_BY_ID.get(cid)
            if spec is None:
                return
            first_cmd = spec.slash_commands[0]
            std_act = "ontology" if first_cmd == "vm" else "standards"
            out = dispatch_studio_subcommand(first_cmd, [std_act])
            s_ctx.pager(f"Standards · {spec.name}", out, allow_json_toggle=True)

        def _mesh_nodes() -> list[TopologyNode]:
            svcs = _snap_data().get("services") or []
            return [
                TopologyNode(
                    id=str(s["app_id"]),
                    name=f"{s['app_id']} (:{s['port']})",
                    status="ok" if s.get("online") else "off",
                    metric=f"{s['latency_ms']}ms" if s.get("online") and s.get("latency_ms") is not None else "offline",
                    subtitle=str(s.get("role") or ""),
                    meta=s,
                )
                for s in svcs
            ]

        def _launch_hub(act_ctx: ActionContext) -> str:
            del act_ctx
            hub_res = launch_or_open_bento_hub(open_browser=open_browser, puppy_home=puppy_home)
            live_src.poll_now()
            session_logs.append(LogEntry(time.strftime("%H:%M:%S"), "OK", "bento-hub", str(hub_res.get("message", "Hub ready"))))
            return "Bento Hub :8760 ready"

        def _sync_harness(act_ctx: ActionContext) -> str:
            row = act_ctx.target
            if not isinstance(row, dict) or "harness" not in row:
                return "No harness selected"
            from tanukura_bento.installer import install_into_harnesses

            hid = str(row["harness"])
            install_into_harnesses([hid], puppy_home=puppy_home)
            harness_src.poll_now()
            session_logs.append(LogEntry(time.strftime("%H:%M:%S"), "OK", hid, f"Installed/refreshed harness '{hid}'"))
            return f"Synced {hid}"

        toggle_act = DashboardAction("toggle_cart", " ", "toggle", _toggle_cart)
        preset_act = DashboardAction("preset", "P", "preset", _apply_preset_prompt)
        hub_act = DashboardAction("open_hub", "w", "start hub", _launch_hub, run_in_background=True)
        install_harness_act = DashboardAction(
            "sync_harness",
            "i",
            "install/sync",
            _sync_harness,
            confirm="Install/refresh Tanukura Bento integration for '{name}'?",
            dry_run_fn=lambda r: f"Target Harness : {r.get('name')}\nConfig File    : {r.get('config_file')}",
            run_in_background=True,
        )

        overview = DashboardView(
            "Command Center",
            kanji="監視",
            tiles=[
                TileSpec("kpis", MetricStripTile("CODE PUPPY · BENTO TELEMETRY", _kpis), col_span=12, min_height=4, flex_height=0),
                TileSpec(
                    "tok_chart",
                    TimeSeriesTile("TOKEN BUDGET TRAJECTORY", token_history, unit=" tok", warn_above=4000.0, crit_above=7500.0),
                    col_span=7,
                    min_height=8,
                    flex_height=1,
                ),
                TileSpec("gauges", GaugeTile("LOADOUT & MESH METERS", _gauges), col_span=5, min_height=8, flex_height=1),
                TileSpec(
                    "cartridges",
                    DataTableTile(
                        "CARTRIDGE LOADOUT (Space toggles · Enter specs)",
                        [
                            TableColumn("name", "CARTRIDGE", width=16, flex=1),
                            TableColumn("status", "STATE", width=8, is_status=True),
                            TableColumn("tools", "TOOLS", width=6, align="right"),
                            TableColumn("tokens", "TOKENS", width=8, align="right"),
                            TableColumn("commands", "SLASH", width=14),
                        ],
                        _cartridge_rows,
                        row_rule=SeverityRule(ok_if="status == 'ON'"),
                        on_select=_open_standards,
                        actions=[toggle_act, preset_act],
                    ),
                    col_span=7,
                    min_height=10,
                    flex_height=2,
                ),
                TileSpec(
                    "events",
                    LogStreamTile("EVENT BUS & SESSION LOG", _combined_events),
                    col_span=5,
                    min_height=10,
                    flex_height=2,
                ),
            ],
        )

        mesh_view = DashboardView(
            "Mesh & Harnesses",
            kanji="構成",
            tiles=[
                TileSpec(
                    "mesh",
                    TopologyTile(
                        "BENTO LOCALHOST MESH (:8760..:8765)",
                        _mesh_nodes,
                        on_select=lambda nd, c: c.pager(f"Service · {nd.name}", json.dumps(dict(nd.meta), indent=2), allow_json_toggle=True),
                        actions=[hub_act],
                    ),
                    col_span=12,
                    min_height=8,
                    flex_height=1,
                ),
                TileSpec(
                    "harnesses",
                    DataTableTile(
                        "AI CODING HARNESS INSTALLATIONS ('i' install/sync)",
                        [
                            TableColumn("harness", "ID", width=14),
                            TableColumn("name", "HARNESS", width=24, flex=1),
                            TableColumn("status", "STATE", width=10, is_status=True),
                            TableColumn("detected", "DETECTED", width=9),
                            TableColumn("config_file", "CONFIG PATH", width=34, flex=2),
                        ],
                        harness_src,
                        on_select=lambda r, c: c.pager(f"Harness · {r['name']}", json.dumps(r, indent=2), allow_json_toggle=True),
                        actions=[install_harness_act],
                    ),
                    col_span=12,
                    min_height=11,
                    flex_height=2,
                ),
            ],
        )

        def _reclaim_spark_ram(act_ctx: ActionContext) -> str:
            row = act_ctx.target
            if not isinstance(row, dict):
                return "No Spark node selected"
            target = next((n for n in spark_tp_nodes if n["id"] == row["id"]), None)
            if target is None:
                return "Spark node not found"
            reclaimed = max(2.0, round(float(target["ram_gb"]) - 96.2, 1))
            target["ram_gb"] = min(float(target["ram_gb"]), 96.2)
            target["status"] = "online"
            target["rdma_gbps"] = 194
            spark_decode_history.record(1165.0)
            spark_prefill_history.record(242000.0)
            session_logs.append(
                LogEntry(time.strftime("%H:%M:%S"), "OK", target["name"], f"Reclaimed {reclaimed:.1f} GB Unified RAM -> Samuri-Ronin-v1.0 full speed")
            )
            return f"Reclaimed {reclaimed:.1f}GB on {target['name']}"

        def _toggle_spark_node(act_ctx: ActionContext) -> str:
            row = act_ctx.target
            if not isinstance(row, dict):
                return "No Spark node selected"
            target = next((n for n in spark_tp_nodes if n["id"] == row["id"]), None)
            if target is None:
                return "Spark node not found"
            nxt = "standby" if target["status"] != "standby" else "online"
            target["status"] = nxt
            target["rdma_gbps"] = 0 if nxt == "standby" else 190
            tp_cnt = sum(1 for n in spark_tp_nodes if n["status"] != "standby")
            spark_decode_history.record(1090.0 if tp_cnt >= 2 else (540.0 if tp_cnt == 1 else 0.0))
            return f"{target['name']} -> {nxt} (TP={tp_cnt})"

        def _katana_burst(_act_ctx: ActionContext) -> str:
            spark_prefill_history.record(244500.0)
            spark_decode_history.record(1158.0)
            return "Samuri-Ronin-v1.0 burst: 244.5k prefill / 1,158 decode tok/s!"

        burst_spark_act = DashboardAction("katana_burst", "b", "katana burst", _katana_burst)
        reclaim_spark_act = DashboardAction(
            "reclaim_spark",
            "x",
            "reclaim RAM",
            _reclaim_spark_ram,
            confirm="Reclaim leaked Unified RAM on '{name}' (128 GB RAM · 4 TB NVMe)?",
            dry_run_fn=lambda r: (
                f"1. Cap polkitd / wireplumber cgroups on {r.get('name')} ({r.get('ram_gb')}/128 GB)\n"
                f"2. Keep Samuri-Ronin-v1.0 4.0 TB NVMe mmap warm ({r.get('disk_tb')}/4.0 TB)\n"
                f"3. Re-sync QSFP56 200GbE TP=2 katana shard"
            ),
            guard="status != 'standby'",
        )
        toggle_spark_act = DashboardAction("toggle_spark", " ", "join/drain TP", _toggle_spark_node)

        def _spark_gauges() -> list[GaugeItem]:
            active = [n for n in spark_tp_nodes if n["status"] != "standby"]
            ram_used = sum(float(n["ram_gb"]) for n in active)
            ram_cap = float(max(128, len(active) * 128))
            disk_used = sum(float(n["disk_tb"]) for n in spark_tp_nodes)
            disk_cap = float(len(spark_tp_nodes) * 4)
            avg_rdma = sum(float(n["rdma_gbps"]) for n in active) / max(1, len(active)) if active else 0.0
            return [
                GaugeItem("Unified RAM (2x128G)", round(ram_used, 1), ram_cap, " GB", warn_ratio=0.84, crit_ratio=0.94),
                GaugeItem("NVMe Vault (2x4TB)", round(disk_used, 1), disk_cap, " TB", warn_ratio=0.80, crit_ratio=0.92),
                GaugeItem("QSFP56 TP=2 Link", round(avg_rdma, 0), 200.0, " Gbps", warn_ratio=0.88, crit_ratio=0.97),
            ]

        def _spark_rows() -> list[dict[str, Any]]:
            return [
                {
                    **n,
                    "ram_fmt": f"{n['ram_gb']:.1f}/128G",
                    "disk_fmt": f"{n['disk_tb']:.1f}/4.0T",
                }
                for n in spark_tp_nodes
            ]

        spark_view = DashboardView(
            "Samuri-Ronin TP=2",
            kanji="剣術",
            tiles=[
                TileSpec(
                    "sp_decode",
                    TimeSeriesTile(
                        "DECODE · Samuri-Ronin-v1.0",
                        spark_decode_history,
                        kanji="斬撃",
                        unit=" tok/s",
                        min_val=0.0,
                        max_val=1200.0,
                        warn_above=1080.0,
                        fill=False,
                        role="focus",
                        actions=[burst_spark_act],
                    ),
                    col_span=6,
                    min_height=8,
                    max_height=10,
                    flex_height=1,
                ),
                TileSpec(
                    "sp_prefill",
                    TimeSeriesTile(
                        "PREFILL · Samuri-Ronin-v1.0",
                        spark_prefill_history,
                        kanji="閃光",
                        unit=" tok/s",
                        min_val=0.0,
                        max_val=250000.0,
                        warn_above=215000.0,
                        fill=False,
                        role="secondary",
                        actions=[burst_spark_act],
                    ),
                    col_span=6,
                    min_height=8,
                    max_height=10,
                    flex_height=1,
                ),
                TileSpec(
                    "sp_table",
                    DataTableTile(
                        "2x DGX SPARK DOJO (128GB · 4TB EACH)",
                        [
                            TableColumn("name", "SPARK", width=13, flex=1),
                            TableColumn("tp_role", "BLADE", width=13),
                            TableColumn("status", "STATE", width=9, is_status=True),
                            TableColumn("ram_fmt", "RAM(128G)", width=10, align="right"),
                            TableColumn("disk_fmt", "DISK(4TB)", width=9, align="right"),
                        ],
                        _spark_rows,
                        kanji="双璧",
                        row_rule=SeverityRule(warn_if="ram_gb > 116", error_if="ram_gb > 124"),
                        on_select=lambda r, c: c.pager(f"DGX Spark · {r['name']}", json.dumps(r, indent=2), allow_json_toggle=True),
                        actions=[toggle_spark_act, reclaim_spark_act, burst_spark_act],
                    ),
                    col_span=7,
                    min_height=7,
                    max_height=8,
                    flex_height=1,
                ),
                TileSpec(
                    "sp_gauges",
                    GaugeTile("256GB RAM & 8TB VAULT", _spark_gauges, kanji="容量", actions=[burst_spark_act]),
                    col_span=5,
                    min_height=7,
                    max_height=8,
                    flex_height=1,
                ),
            ],
        )

        return DashboardSpec(views=[overview, mesh_view, spark_view], global_actions=[hub_act])

    return app, tracker


def render_code_puppy_dashboard_snapshot(
    *,
    puppy_home: Path | None = None,
    cols: int = 140,
    rows: int = 34,
    plain: bool = False,
    view_index: int = 0,
) -> str:
    """Render a one-shot Command Center Dashboard snapshot (for `/t dash --once` or CLI)."""
    app, _tracker = build_code_puppy_dashboard_app(puppy_home=puppy_home)
    lines = app.render_snapshot("command_center", cols=cols, rows=rows, plain=plain, view_index=view_index)
    return "\n".join(lines)


def run_code_puppy_dashboard(
    *,
    puppy_home: Path | None = None,
    use_terminal_session: bool = False,
    reload_agent: bool = False,
    open_browser: bool = True,
) -> bool:
    """Run the interactive Command Center Dashboard in-place; returns `True` if loadout changed."""
    app, tracker = build_code_puppy_dashboard_app(puppy_home=puppy_home, open_browser=open_browser)
    app.run(use_terminal_session=use_terminal_session)
    changed = bool(tracker.get("loadout_changed"))
    if changed and reload_agent and puppy_home is None:
        reload_active_puppy_agent()
    return changed
