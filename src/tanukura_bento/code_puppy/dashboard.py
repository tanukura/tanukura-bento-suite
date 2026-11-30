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
from tanukura_bento.manifest import get_bento_home  # noqa: E402
from tanukura_bento.telemetry import collect_spark_dashboard_state  # noqa: E402
from tanukura_bento.code_puppy import tensor_feed  # noqa: E402

SPARK_FALLBACK_FRESH_S = 15 * 60
"""Without the tanukura-tensor service, the old telemetry.db rows are shown only if this recent
(stale test rows such as codestral-live / vm-vanguard no longer pose as live nodes)."""


def _fresh(ts: object, now: float, max_age_s: float) -> bool:
    from datetime import datetime, timezone

    text = str(ts or '').strip()
    try:
        epoch = float(text)
    except ValueError:
        try:
            dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
        except ValueError:
            return False
        epoch = (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()  # sqlite stamps are UTC
    return epoch >= now - max_age_s


def only_fresh_spark_state(st: dict[str, Any], *, now: float | None = None,
                           max_age_s: float = SPARK_FALLBACK_FRESH_S) -> dict[str, Any]:
    """Drop nodes whose newest sample is older than `max_age_s`; no fresh node, no series."""
    now = time.time() if now is None else now
    nodes = [n for n in st.get('nodes') or [] if _fresh(n.get('timestamp'), now, max_age_s)]
    out = {**st, 'nodes': nodes}
    if not nodes:
        out.update(decode_series=[], prefill_series=[], latest_decode=0.0, latest_prefill=0.0, peak_vram_pressure=0.0)
    return out


def build_code_puppy_dashboard_app(
    *,
    puppy_home: Path | None = None,
    bento_home: Path | None = None,
    open_browser: bool = False,
    view_index: int = 0,
    **tui_kwargs: Any,
) -> tuple[TuiApp, dict[str, Any]]:
    """Construct the live Code Puppy + Tanukura Bento Command Center `TuiApp`.

    Returns `(app, session_tracker)` where `session_tracker["loadout_changed"]` records whether
    any cartridge or preset was flipped during the interactive session.
    """
    cfg_init = load_config(puppy_home)
    sync_appearance_from_config(cfg_init)
    effective_bento_home = Path(bento_home).resolve() if bento_home is not None else get_bento_home()

    tracker: dict[str, Any] = {"loadout_changed": False}
    token_history = MetricBuffer(60, label="Active Tokens", unit=" tok")
    mesh_latency = MetricBuffer(60, label="Mesh Peak Latency", unit="ms")
    spark_decode_history = MetricBuffer(52, label="Spark Decode", unit=" tok/s")
    spark_prefill_history = MetricBuffer(52, label="Spark Prefill", unit=" tok/s")
    session_logs: RingBuffer[LogEntry] = RingBuffer(80)

    spark_state_ref: dict[str, Any] = {
        "nodes": [],
        "latest_decode": 0.0,
        "latest_prefill": 0.0,
        "peak_vram_pressure": 0.0,
        "bentod_online": False,
        "endpoint": None,
    }

    tensor = tensor_feed.TensorFeed(min_interval_s=1.0, timeout_s=0.6)
    temp_unit = {"unit": tensor_feed.load_temp_unit()}

    def _sync_spark_telemetry() -> dict[str, Any]:
        # Live first: tanukura-tensor's monitor (per-node dots, decode/prefill, temps).
        snap = tensor.poll(force=True)
        if snap:
            st = tensor_feed.spark_dashboard_state(snap, temp_unit["unit"])
        else:
            st = only_fresh_spark_state(collect_spark_dashboard_state(effective_bento_home, limit=52, probe_http=True))
        spark_decode_history.clear()
        if st["decode_series"]:
            spark_decode_history.extend(st["decode_series"])
        spark_prefill_history.clear()
        if st["prefill_series"]:
            spark_prefill_history.extend(st["prefill_series"])
        spark_state_ref.clear()
        spark_state_ref.update(st)
        return st

    _sync_spark_telemetry()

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

        spark_st = _sync_spark_telemetry()
        bus_events = spark_st.get("recent_events") or read_recent_bento_events(limit=25)
        return {
            "cfg": cfg,
            "summary": summary,
            "services": services,
            "cartridges": cart_rows,
            "bus_events": bus_events,
            "spark": spark_st,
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

        def _refresh_spark_action(_act_ctx: ActionContext) -> str:
            st = _sync_spark_telemetry()
            live_src.poll_now()
            return f"Refreshed Spark telemetry ({len(st['nodes'])} nodes)"

        def _reclaim_spark_ram(act_ctx: ActionContext) -> str:
            import urllib.request

            from tanukura_bento.auth import auth_headers
            from tanukura_bento.node_doctor import run_cluster_doctor

            row = act_ctx.target
            node_label = str(row.get("name") or "cluster") if isinstance(row, dict) else "cluster"
            endpoint = spark_state_ref.get("endpoint")
            if endpoint:
                url = f"{str(endpoint).rstrip('/')}/c/vm-vanguard/api/vms/memory/reclaim"
                body = json.dumps({"reason": f"bento dash reclaim on {node_label}", "only_auto_yieldable": True}).encode("utf-8")
                req = urllib.request.Request(
                    url,
                    data=body,
                    method="POST",
                    headers={"Content-Type": "application/json", **auth_headers()},
                )
                try:
                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    with opener.open(req, timeout=2.0) as resp:
                        data = json.loads(resp.read().decode("utf-8", errors="replace"))
                        reclaimed_mb = int(data.get("reclaimed_mb") or 0)
                        _sync_spark_telemetry()
                        session_logs.append(
                            LogEntry(time.strftime("%H:%M:%S"), "OK", "vm-vanguard", f"Reclaimed {reclaimed_mb} MiB via bentod")
                        )
                        return f"Reclaimed {reclaimed_mb} MiB via vm-vanguard"
                except Exception as exc:
                    session_logs.append(LogEntry(time.strftime("%H:%M:%S"), "WARN", "vm-vanguard", f"Reclaim failed: {exc}"))
                    return f"Reclaim unavailable ({exc})"

            doc = run_cluster_doctor(hosts=None, fix=True)
            reclaimed_mib = sum(float(n.get("reclaimed_mib") or 0.0) for n in doc.get("nodes", []))
            if doc.get("nodes"):
                _sync_spark_telemetry()
                session_logs.append(
                    LogEntry(time.strftime("%H:%M:%S"), "OK", node_label, f"Cluster doctor reclaimed {reclaimed_mib:.1f} MiB")
                )
                return f"Reclaimed {reclaimed_mib:.1f} MiB on {node_label}"
            return "No active vm-vanguard or SSH cluster target online"

        refresh_spark_act = DashboardAction("refresh_spark", "r", "refresh", _refresh_spark_action)

        def _toggle_temp_unit(_act_ctx: ActionContext) -> str:
            temp_unit["unit"] = "F" if temp_unit["unit"] == "C" else "C"
            tensor_feed.save_temp_unit(temp_unit["unit"])
            _sync_spark_telemetry()
            return f"Temperatures in °{temp_unit['unit']}"

        temp_unit_act = DashboardAction("temp_unit", "c", "°C/°F", _toggle_temp_unit)
        reclaim_spark_act = DashboardAction(
            "reclaim_spark",
            "x",
            "reclaim RAM",
            _reclaim_spark_ram,
            confirm="Invoke vm-vanguard / cluster memory reclaim on '{name}'?",
            dry_run_fn=lambda r: (
                f"Target Node : {r.get('name')}\n"
                f"Model       : {r.get('model_id')}\n"
                f"Decode      : {r.get('decode_fmt')} tok/s"
            ),
        )

        def _spark_gauges() -> list[GaugeItem]:
            if spark_state_ref.get("meters"):
                return [GaugeItem(lbl, v, mx, u, warn_ratio=w, crit_ratio=c, group=g) for g, lbl, v, mx, u, w, c in spark_state_ref["meters"]]
            nodes = spark_state_ref.get("nodes") or []
            active_cnt = sum(1 for n in nodes if n.get("status") != "standby")
            latest_dec = float(spark_state_ref.get("latest_decode") or 0.0)
            peak_vram = float(spark_state_ref.get("peak_vram_pressure") or 0.0)
            return [
                GaugeItem("Active Nodes", float(active_cnt), float(max(1, len(nodes) or 1)), " nodes", warn_ratio=0.9, crit_ratio=1.1),
                GaugeItem("Latest Decode", round(latest_dec, 1), max(100.0, round(latest_dec * 1.25, 1)), " tok/s", warn_ratio=0.85, crit_ratio=0.98),
                GaugeItem("VRAM Pressure", round(peak_vram * 100.0, 1), 100.0, " %", warn_ratio=0.84, crit_ratio=0.94),
            ]

        def _spark_rows() -> list[dict[str, Any]]:
            return list(spark_state_ref.get("nodes") or [])

        spark_view = DashboardView(
            "Spark Telemetry",
            kanji="閃光",
            tiles=[
                TileSpec(
                    "sp_decode",
                    TimeSeriesTile(
                        "DECODE THROUGHPUT (tok/s)",
                        spark_decode_history,
                        kanji="斬撃",
                        unit=" tok/s",
                        min_val=0.0,
                        max_val=None,
                        fill=False,
                        role="focus",
                        actions=[refresh_spark_act],
                    ),
                    col_span=6,
                    min_height=8,
                    max_height=10,
                    flex_height=1,
                ),
                TileSpec(
                    "sp_prefill",
                    TimeSeriesTile(
                        "PREFILL THROUGHPUT (tok/s)",
                        spark_prefill_history,
                        kanji="閃光",
                        unit=" tok/s",
                        min_val=0.0,
                        max_val=None,
                        fill=False,
                        role="secondary",
                        actions=[refresh_spark_act],
                    ),
                    col_span=6,
                    min_height=8,
                    max_height=10,
                    flex_height=1,
                ),
                TileSpec(
                    "sp_table",
                    DataTableTile(
                        "LIVE SPARK & CLUSTER NODES",
                        [
                            TableColumn("name", "NODE", width=14),  # short: leaves room for PREFILL and TEMP
                            TableColumn("model_id", "MODEL", width=18, flex=1),
                            TableColumn("status", "STATE", width=10, formatter=tensor_feed.state_cell),
                            TableColumn("decode_fmt", "DECODE", width=10, align="right"),
                            TableColumn("prefill_fmt", "PREFILL", width=10, align="right"),
                            TableColumn("temp_fmt", "TEMP", width=6, align="right"),
                        ],
                        _spark_rows,
                        kanji="双璧",
                        row_rule=SeverityRule(warn_if="vram_pressure >= 0.85 or status == 'warning'", error_if="status == 'error'"),
                        on_select=lambda r, c: c.pager(f"Spark Node · {r['name']}", json.dumps(r, indent=2), allow_json_toggle=True),
                        actions=[refresh_spark_act, temp_unit_act, reclaim_spark_act],
                    ),
                    col_span=7,
                    min_height=7,
                    max_height=8,
                    flex_height=1,
                ),
                TileSpec(
                    "sp_gauges",
                    GaugeTile("CLUSTER TELEMETRY METERS", _spark_gauges, kanji="容量", actions=[refresh_spark_act, temp_unit_act, reclaim_spark_act]),
                    col_span=5,
                    min_height=7,
                    max_height=8,
                    flex_height=1,
                ),
            ],
        )

        return DashboardSpec(views=[overview, mesh_view, spark_view], global_actions=[hub_act])

    if view_index:
        from tanukura_tui.dashboard import DashboardCursorState

        app._dashboard_states["command_center"] = DashboardCursorState(
            view_index=max(0, min(2, int(view_index)))
        )

    return app, tracker


def render_code_puppy_dashboard_snapshot(
    *,
    puppy_home: Path | None = None,
    bento_home: Path | None = None,
    cols: int = 140,
    rows: int = 34,
    plain: bool = False,
    view_index: int = 0,
) -> str:
    """Render a one-shot Command Center Dashboard snapshot (for `/t dash --once` or CLI)."""
    app, _tracker = build_code_puppy_dashboard_app(puppy_home=puppy_home, bento_home=bento_home)
    lines = app.render_snapshot("command_center", cols=cols, rows=rows, plain=plain, view_index=view_index)
    return "\n".join(lines)


def run_code_puppy_dashboard(
    *,
    puppy_home: Path | None = None,
    bento_home: Path | None = None,
    use_terminal_session: bool = False,
    reload_agent: bool = False,
    open_browser: bool = True,
    view_index: int = 0,
) -> bool:
    """Run the interactive Command Center Dashboard in-place; returns `True` if loadout changed."""
    app, tracker = build_code_puppy_dashboard_app(
        puppy_home=puppy_home,
        bento_home=bento_home,
        open_browser=open_browser,
        view_index=view_index,
    )
    app.run(use_terminal_session=use_terminal_session)
    changed = bool(tracker.get("loadout_changed"))
    if changed and reload_agent and puppy_home is None:
        reload_active_puppy_agent()
    return changed
