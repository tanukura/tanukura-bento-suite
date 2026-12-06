"""The drawer's tensor section, its feed, the `/t tensor` command and the live Command Center rows."""

from __future__ import annotations

import re
import time

import pytest

from tanukura_bento.code_puppy import drawer_panels, tensor_command, tensor_feed
from tanukura_bento.code_puppy.tensor_feed import TensorFeed
from tanukura_bento.code_puppy.tensor_panel import TensorPanel

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _plain(lines: list[str]) -> str:
    return "\n".join(ANSI.sub("", ln) for ln in lines)


def _node(temp: float, avail: float = 20.0) -> dict:
    return {"name": "x", "connected": True, "stale": False, "containers": [],
            "reading": {"ts": 1.0, "temp_c": temp, "gpu_util": 90.0, "power_w": 60.0, "mem_total_gb": 120.0, "mem_avail_gb": avail}}


SNAP = {
    "ts": 100.0,
    "targets": {
        "node-tp2": {"label": "GB10 TP2", "device": "GB10 · Blackwell sm_121", "kind": "node-tp", "dot": "green", "state": "ready", "role": "tp2 head", "models": ["DeepSeek-V4.1-Flash-1017"],
                      "deployment": {"served_name": "DeepSeek-V4.1-Flash-1017", "nodes": ["node-a", "node-b"]},
                      "decode": 77.7, "prefill": 1450.0,
                      "engine": {"spec_accept_rate": 0.697, "prefix_cache_hit_rate": None}},
        "node-a": {"label": "gb10-alpha", "device": "GB10 · Blackwell sm_121", "kind": "node", "dot": "green", "state": "ready", "role": "node-tp2 rank 0", "models": [],
                    "deployment": None, "decode": 77.7, "prefill": 1450.0, "node": _node(61.0)},
        "node-b": {"label": "gb10-beta", "device": "GB10 · Blackwell sm_121", "kind": "node", "dot": "green", "state": "ready", "role": "node-tp2 rank 1", "models": [],
                    "deployment": None, "decode": 77.7, "prefill": 1450.0, "node": _node(58.0)},
        "local-gpu": {"label": "workstation", "device": "RTX 5060 Ti · Blackwell sm_120", "kind": "lmstudio", "dot": "red", "state": "down", "role": "", "models": [], "deployment": None,
                      "decode": None, "prefill": None},
    },
    "local": {"vram_total_gb": 16.0, "vram_used_gb": 2.5, "gpu_temp_c": 40.0, "commit_free_gb": 30.0,
              "guard": {"ok": True, "reasons": []}},
    "history": {"node-tp2": {"decode": [70.0, 77.7, 80.0], "prefill": [1200.0, 1450.0, 1500.0]}},
    "events": [{"ts": 99.0, "target": "node-tp2", "label": "GB10 TP2", "to": "green", "message": "GB10 TP2 ready: DeepSeek-V4.1-Flash-1017"}],
    "activity": {"route": {"ts": 98.0, "detail": "cluster-pack: 40,000 tok > 16,000"},
                 "compile": {"ts": 97.0, "status": "ok", "repo": "tanukura-tui"}},
    "leases": {},
    "router": {"threshold_tokens": 16000, "source": "eval/results/threshold.json"},
}


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


# --- feed ----------------------------------------------------------------------------

def test_the_feed_is_off_in_tests_and_never_fetches() -> None:
    calls = []
    feed = TensorFeed(fetch=lambda url, t: calls.append(url) or SNAP)
    assert not feed.enabled and feed.poll() is None and calls == []


def test_the_feed_throttles_and_keeps_the_last_good_snapshot() -> None:
    clock, calls = _Clock(), []
    feed = TensorFeed("http://x/status", min_interval_s=2.0, fetch=lambda url, t: calls.append(t) or SNAP, clock=clock)
    first = feed.poll()
    assert first == tensor_feed.normalize(SNAP) and feed.poll() is first
    assert len(calls) == 1 and calls[0] == pytest.approx(0.4)
    clock.t = 2.5
    feed.poll()
    assert len(calls) == 2


def test_an_unreachable_service_is_an_offline_badge_not_an_exception() -> None:
    def boom(url: str, t: float) -> dict:
        raise ConnectionRefusedError

    feed = TensorFeed("http://x/status", fetch=boom)
    assert feed.poll() is None and feed.error == "ConnectionRefusedError"
    assert "monitor offline (ConnectionRefusedError)" in tensor_feed.status_lines(None, feed.error)[0]["message"]


def test_a_starting_service_is_not_a_snapshot() -> None:
    feed = TensorFeed("http://x/status", fetch=lambda u, t: {"ts": 0, "loading": True})
    assert feed.poll() is None and feed.error == "starting"


# --- formatting ------------------------------------------------------------------------

def test_temperatures_convert() -> None:
    assert tensor_feed.fmt_temp(61.0, "C") == "61°C"
    assert tensor_feed.fmt_temp(61.0, "F") == "142°F"
    assert tensor_feed.fmt_temp(None, "F") == "—"


def test_rows_put_the_group_first_then_its_members_then_the_local_gpu() -> None:
    rows = tensor_feed.node_rows(SNAP, "C")
    assert [r["name"] for r in rows] == ["GB10 TP2", "gb10-alpha", "gb10-beta", "workstation"]  # discovered
    assert [r["id"] for r in rows] == ["node-tp2", "node-a", "node-b", "local-gpu"]
    assert rows[0]["model_id"] == "DeepSeek-V4.1-Flash-1017" and rows[0]["health"] == "ok"
    assert rows[0]["temp_fmt"] == "61°C"  # the group shows its hottest member
    assert rows[1]["model_id"] == "↳ r0" and rows[1]["temp_fmt"] == "61°C"
    assert rows[3]["health"] == "error" and rows[3]["temp_fmt"] == "40°C"  # the local GPU's temp from nvidia-smi
    assert tensor_feed.node_rows(SNAP, "F")[2]["temp_fmt"] == "136°F"


def test_meters_group_temps_and_vram_per_device() -> None:
    ms = tensor_feed.meters(SNAP, "C")
    labels = {m[1]: m for m in ms}
    assert [m[0] for m in ms] == sorted((m[0] for m in ms), key=tensor_feed.METER_GROUPS.index)  # grouped, in order
    assert labels["Active Nodes"][2:4] == (2.0, 2.0) and labels["Latest Decode"][2] == 77.7
    temps = [m[1] for m in ms if m[0] == "Temps"]
    assert temps == ["gb10-alpha", "gb10-beta", "workstation"]  # no TP-pair row: it is not a device
    temp = {m[1]: m for m in ms if m[0] == "Temps"}  # Temps and VRAM rows share a device's name
    assert temp["gb10-alpha"][2] == 61.0 and temp["gb10-alpha"][4] == "°C"
    vram = {m[1]: m[2:4] for m in ms if m[0] == "VRAM"}
    assert vram == {"gb10-alpha": (100.0, 120.0), "gb10-beta": (100.0, 120.0), "workstation": (2.5, 16.0)}
    assert not any("Pressure" in m[1] for m in ms)


def test_the_meters_tile_spaces_its_bars_under_group_headings() -> None:
    panel = TensorPanel(feed=TensorFeed(fetch=lambda u, t: SNAP, url="http://x"), unit="C", clock=lambda: 0.0)
    panel.feed.poll()
    lines = panel._gauges.render_tile(70, 20, focused=False, zoomed=False, sources={})
    text = [ANSI.sub("", ln).strip("│ ") for ln in lines[1:-1]]
    i_t, i_v = text.index("Temps"), text.index("VRAM")
    assert i_t < i_v and text[i_v - 1] == "" and text[i_t - 1] == ""
    a, b = next(i for i, t in enumerate(text) if t.startswith("gb10-alpha ")), next(i for i, t in enumerate(text) if t.startswith("gb10-beta "))
    assert b - a == 2 and text[a + 1] == ""  # a blank row between bars
    short = [ANSI.sub("", ln) for ln in panel._gauges.render_tile(70, 10, focused=False, zoomed=False, sources={})]
    assert sum(" GB" in t for t in short) == 3 and not any("Temps" in t for t in short)  # 8 rows for 8 bars: gaps and headings go


def test_the_log_lines_up_time_level_tag_and_details_in_columns() -> None:
    panel = TensorPanel(feed=TensorFeed(fetch=lambda u, t: SNAP, url="http://x"), unit="C", clock=lambda: 0.0)
    panel.feed.poll()
    lines = [ANSI.sub("", ln)[1:-1] for ln in panel._log.render_tile(90, 12, focused=False, zoomed=False, sources={})[1:-1]]
    rows = [ln for ln in lines if ln.strip()]
    starts = {ln.index(tag) for ln, tag in zip(rows, ("[route]", "[compile]", "[guard]", "[leases]"))}
    assert len(starts) == 1  # every tag starts in the same column, timestamp or not
    col = starts.pop()
    details = {ln.index(word, col) for ln, word in zip(rows, ("cluster-pack", "ok tanukura", "workstation ok", "none"))}
    assert len(details) == 1  # and so do the details


def test_status_lines_cover_route_compile_guard_leases_cache_router_and_ready() -> None:
    text = "\n".join(f"{e['source']} {e['message']}" for e in tensor_feed.status_lines(SNAP))
    for want in ("route cluster-pack", "compile ok tanukura-tui", "guard workstation ok", "leases none",
                 "prefix hit n/a", "MTP accept 70%", "router threshold 16,000", "GB10 TP2 ready"):
        assert want in text


def test_state_cells_use_the_rows_dot_or_the_word() -> None:
    assert tensor_feed.state_cell("ready", {"health": "ok"}).endswith(" ready")
    assert tensor_feed.state_cell("down", {}) == tensor_feed.state_cell("down", {"health": "error"})


def test_the_command_center_gets_live_rows_in_its_own_shape() -> None:
    st = tensor_feed.spark_dashboard_state(SNAP, "F")
    assert st["source"] == "tanukura-tensor" and st["decode_series"] == [70.0, 77.7, 80.0]
    assert st["latest_prefill"] == 1500.0 and st["meters"]
    assert {n["name"] for n in st["nodes"]} == {"GB10 TP2", "gb10-alpha", "gb10-beta", "workstation"}


# --- panel -----------------------------------------------------------------------------

def _live(snap: dict | None = SNAP, *, unit: str = "C", save_unit=None) -> TensorPanel:
    """A panel whose feed already holds `snap`, the way the background worker leaves it.

    A draw call must not fetch — that is what stalled the animations — so every test that
    expects tiles has to seed the snapshot explicitly first.
    """
    panel = TensorPanel(TensorFeed("http://x/status", fetch=lambda u, t: snap), unit=unit,
                        clock=lambda: 0.0, save_unit=save_unit or (lambda u: None))
    panel.feed.poll()
    return panel


def _panel(snap: dict | None = SNAP) -> TensorPanel:
    saved: list[str] = []
    panel = _live(snap, save_unit=saved.append)
    panel.saved = saved  # type: ignore[attr-defined]
    return panel


@pytest.mark.parametrize("width", [36, 60, 110])
def test_the_panel_fills_exactly_the_room_it_is_given(width: int) -> None:
    lines = _panel().render(width, 40)
    assert len(lines) == 40
    text = _plain(lines)
    assert "DECODE" in text and "PREFILL" in text and "LIVE" in text  # titles shorten when narrow


def test_the_panel_shows_nodes_temps_and_the_unit_chord() -> None:
    text = _plain(_panel().render(110, 60))
    for want in ("GB10 TP2", "gb10-alpha", "workstation", "61°C", "CLUSTER TELEMETRY METERS", "alt+c", "[route]", "[compile]"):
        assert want in text, want


def test_alt_c_flips_the_unit_and_remembers_it() -> None:
    panel = _panel()
    assert panel.toggle_unit() == "F" and panel.saved == ["F"]  # type: ignore[attr-defined]
    assert "142°F" in _plain(panel.render(110, 60))


def test_an_offline_monitor_still_draws_and_says_how_to_start_it() -> None:
    text = _plain(_panel(None).render(80, 40))
    assert "monitor offline" in text


def test_the_wave_shows_in_the_side_channels() -> None:
    lines = [ANSI.sub("", ln) for ln in _panel().render(80, 30)]
    assert any(ln[:2].strip() for ln in lines), "the Ma channel should carry the Wagara pattern"


# --- chords ------------------------------------------------------------------------------

def test_tab_cycles_the_drawer_and_ctrl_y_stays_with_pax() -> None:
    """`alt-t` focuses drawer and `tab` cycles tabs; `ctrl-y`, `alt-y`, and `alt-m` stay unbound."""
    assert "alt-t" in drawer_panels.DRAWER_FOCUS_KEYS
    assert "tab" in drawer_panels.PANEL_CYCLE_KEYS
    assert "alt-y" not in drawer_panels.PANEL_CYCLE_KEYS
    assert "alt-m" not in drawer_panels.DRAWER_FOCUS_KEYS
    assert "ctrl-y" not in {c for c, _ in drawer_panels.PANEL_CHORDS}
    assert "ctrl-y" not in drawer_panels.PANEL_CYCLE_KEYS
    assert drawer_panels.DRAWER_PANELS[0] == "tensor"  # the drawer opens on the cluster


def test_the_draw_call_never_touches_the_network() -> None:
    """`render` runs on the UI thread, so a GET there is a freeze felt as a stutter.

    This is what made the animations stop and start: the tensor tab drew a full-height
    panel, `render` polled inline, and every 2 s the whole screen waited on the GET.
    """
    fetched: list[str] = []
    feed = TensorFeed("http://x/status", fetch=lambda u, t: (fetched.append(u), SNAP)[1])
    panel = TensorPanel(feed=feed, unit="C", clock=lambda: 0.0)

    assert panel.render(66, 40)  # drew from the empty state
    assert fetched == []  # and fetched nothing

    feed.poll()  # an explicit poll is what fetches
    assert fetched == ["http://x/status"]
    assert panel.feed.latest() is feed.snapshot
    assert panel.render(66, 40)  # the draw call sees the snapshot without another GET
    assert fetched == ["http://x/status"]


def test_the_feed_refreshes_off_the_draw_thread_and_start_is_idempotent() -> None:
    calls: list[str] = []
    feed = TensorFeed("http://x/status", fetch=lambda u, t: (calls.append(u), SNAP)[1],
                      min_interval_s=0.01)
    assert feed.start() is True
    assert feed.start() is False  # the drawer asks on every paint; a second thread would stutter
    deadline = time.monotonic() + 2.0
    while not calls and time.monotonic() < deadline:
        time.sleep(0.005)
    feed.stop()
    assert calls, "the worker must refresh without the draw call asking it to"
    assert feed.latest() is not None


def test_a_disabled_feed_gets_no_worker() -> None:
    assert TensorFeed("off").start() is False


# --- /t tensor -----------------------------------------------------------------------------

def test_plan_is_a_dry_run_through_the_cli() -> None:
    calls: list[list[str]] = []
    out = tensor_command.handle_tensor_command(["plan", "gpt-oss-120b", "node-b"], run=lambda a: calls.append(a) or "plan",
                                               spawn=lambda a: pytest.fail("plan must not spawn"))
    assert out == "plan" and calls == [["swap", "node-b", "gpt-oss-120b"]]


def test_swap_without_execute_is_still_a_dry_run_and_defaults_to_auto() -> None:
    calls: list[list[str]] = []
    tensor_command.handle_tensor_command(["swap", "gpt-oss-120b"], run=lambda a: calls.append(a) or "",
                                         spawn=lambda a: pytest.fail("no --execute, no spawn"))
    assert calls == [["swap", "auto", "gpt-oss-120b"]]


def test_execute_passes_the_confirmation_through_to_the_cli_gates() -> None:
    spawned: list[list[str]] = []
    tensor_command.handle_tensor_command(["swap", "gpt-oss-120b", "node-b", "--execute", "--confirm-stop", "node-tp2"],
                                         run=lambda a: pytest.fail("execute runs detached"), spawn=lambda a: spawned.append(a) or "")
    assert spawned == [["swap", "node-b", "gpt-oss-120b", "--execute", "--confirm-stop", "node-tp2"]]


def test_status_reports_an_offline_monitor() -> None:
    out = tensor_command.handle_tensor_command(["status"], feed=TensorFeed("off"))
    assert "monitor offline" in out


def test_status_lists_every_target() -> None:
    out = tensor_command.handle_tensor_command(["status"], feed=TensorFeed("http://x", fetch=lambda u, t: SNAP))
    assert "GB10 TP2" in out and "workstation" in out and "dec" in out


def test_temp_sets_the_unit(monkeypatch: pytest.MonkeyPatch) -> None:
    saved, live = [], []
    monkeypatch.setattr(tensor_feed, "save_temp_unit", saved.append)
    assert "°F" in tensor_command.handle_tensor_command(["temp", "f"], on_unit=live.append)
    assert saved == ["F"] and live == ["F"]
    assert "Usage" in tensor_command.handle_tensor_command(["temp", "k"])


def test_help_lists_the_subcommands() -> None:
    assert "/t tensor plan" in tensor_command.handle_tensor_command(["help"])


# --- Command Center fallback ------------------------------------------------------------------

def test_stale_fallback_rows_no_longer_pose_as_live_nodes() -> None:
    from tanukura_bento.code_puppy.dashboard import only_fresh_spark_state

    st = {"nodes": [{"name": "codestral-live", "timestamp": "2026-01-01 00:00:00"},
                    {"name": "fresh", "timestamp": "2026-11-30 12:00:00"}],
          "decode_series": [1.0], "prefill_series": [2.0], "latest_decode": 1.0, "latest_prefill": 2.0, "peak_vram_pressure": 0.5}
    from datetime import datetime, timezone

    now = datetime(2026, 11, 30, 12, 5, tzinfo=timezone.utc).timestamp()
    assert [n["name"] for n in only_fresh_spark_state(st, now=now)["nodes"]] == ["fresh"]
    empty = only_fresh_spark_state(st, now=now + 86400)
    assert empty["nodes"] == [] and empty["decode_series"] == [] and empty["latest_decode"] == 0.0


def test_the_wave_runs_on_the_same_clock_as_the_rest_of_the_frame() -> None:
    """Paints of the frame (monotonic) and the panel (its default clock) advance one shared
    animator: each 50 ms frame must move the wave 50 ms worth, not the 0.5 s cap."""
    import time

    from tanukura_tui import render_wagara_canvas
    from tanukura_tui.ui import (
        get_active_background_id,
        get_wave_animator,
        is_wave_animation_enabled,
        set_active_appearance,
        set_wave_animation_enabled,
    )

    prev_bg = get_active_background_id()
    prev_anim = is_wave_animation_enabled()
    set_active_appearance(background_id="seigaiha")
    set_wave_animation_enabled(True)
    try:
        anim = get_wave_animator()
        anim.reset(seed=7)
        panel = TensorPanel(TensorFeed("http://x/status", fetch=lambda u, t: SNAP), unit="C", save_unit=lambda u: None)
        start = time.monotonic()
        render_wagara_canvas(80, 30, now_ts=start)
        panel.render(80, 30)
        assert abs(anim._last_ts - start) < 5  # same clock family: no jump to the epoch
        ts = [start + 0.05 * i for i in range(1, 201)]  # 10 s: long enough for a wave to launch
        fronts = []
        for t in ts:
            render_wagara_canvas(80, 30, now_ts=t)
            panel.clock = lambda t=t: t  # the panel paints in the same instant
            panel.render(80, 30)
            fronts.append([s["front_x"] for s in anim._seigaiha_slots if s["horizon"] is not None])
        moved = [b[0] - a[0] for a, b in zip(fronts, fronts[1:], strict=False) if a and b and len(a) == len(b) and b[0] >= a[0]]
        assert moved and max(moved) <= anim.SPEED_COLS_PER_SEC * 0.05 + 1e-6  # one 50 ms step per frame, not 0.5 s
    finally:
        set_active_appearance(background_id=prev_bg)
        set_wave_animation_enabled(prev_anim)


# --- wave anchored to the terminal's top-right corner ------------------------------------

def _glyph(line: str, col: int) -> str:
    return ANSI.sub("", line)[col]


def test_the_drawer_wave_is_pinned_to_the_terminals_top_right_corner() -> None:
    from tanukura_bento.code_puppy.chat_tui import DRAWER_TOP_ROW, ChatFrame

    seen = set()
    for drawer_w in (30, 44, 61):
        frame = ChatFrame(clock=lambda: 0.0)
        frame.drawer.visible = True
        rows = frame.drawer_rows(drawer_w, 30)
        # terminal row 12, the six cells ending 9 columns in from the right edge, whatever the drawer's width
        seen.add(ANSI.sub("", rows[12 - DRAWER_TOP_ROW])[drawer_w - 15 : drawer_w - 9])
    assert len(seen) == 1 and seen != {" "}


def test_the_tensor_section_wave_follows_the_same_anchor() -> None:
    panel = TensorPanel(feed=TensorFeed(fetch=lambda u, t: None, url="off"), unit="C", clock=lambda: 0.0)
    a = panel.render(40, 30, origin=(40, 5))  # section top on terminal row 5, 40 wide
    b = panel.render(56, 30, origin=(56, 3))  # wider, two rows higher
    # terminal row 25, the right-most column: section row 20 in `a`, 22 in `b`
    assert _glyph(a[20], 39) == _glyph(b[22], 55)


def test_a_target_that_stopped_serving_gets_no_chart() -> None:
    snap = {**SNAP, "history": {**SNAP["history"], "node-b": {"decode": [30.0], "prefill": [900.0]}}}
    assert list(tensor_feed.serving_series(snap)) == ["node-tp2"]  # node-b is a TP rank now


def test_a_short_drawer_packs_the_meters_instead_of_dropping_a_tile() -> None:
    panel = _live()
    tall, short = _plain(panel.render(66, 64)), _plain(panel.render(66, 44))
    assert "Temps" in tall and "VRAM" in tall.split("Temps", 1)[1]
    assert "Temps" not in short and "2.5/16 GB" in short and "workstation" in short and "ROUTE" in short


def test_every_status_row_has_a_time_in_column_1() -> None:
    rows = tensor_feed.status_lines(SNAP)
    assert all(re.fullmatch(r"\d\d:\d\d:\d\d", r["timestamp"]) for r in rows)
    assert re.fullmatch(r"\d\d:\d\d:\d\d", tensor_feed.status_lines(None, "x")[0]["timestamp"])


def test_a_snapshot_from_an_older_monitor_reads_the_same() -> None:
    legacy = {**SNAP, "targets": {k: {**v, "kind": {"node": "spark", "node-tp": "spark-tp"}.get(v["kind"], v["kind"])}
                                  for k, v in SNAP["targets"].items()}}
    legacy["spire"] = legacy.pop("local")
    assert tensor_feed.meters(legacy, "C") == tensor_feed.meters(SNAP, "C")
    assert tensor_feed.node_rows(legacy, "C") == tensor_feed.node_rows(SNAP, "C")


def test_a_66_column_drawer_keeps_the_temp_column_whole() -> None:
    panel = _live(unit="F")
    text = _plain(panel.render(66, 64))
    for want in ("TEMP", "142°F", "136°F", "104°F", "gb10-alpha", "workstation", "↳ r0"):
        assert want in text, want


def test_a_long_hostname_is_shown_whole_at_66_columns() -> None:
    long = {**SNAP, "targets": {**SNAP["targets"], "node-a": {**SNAP["targets"]["node-a"], "label": "gb10-rack2-node7"}}}
    text = _plain(_live(long).render(66, 64))
    assert "gb10-rack2-node7" in text and "61°C" in text


# --- services: started by the drawer, kept alive by this window's lease --------------------

class _Supervisor:
    """Stands in for `tanukura_tui.tensor_supervisor.Supervisor`: counts starts, reports state."""

    def __init__(self, state: str = "ready", detail: str = "") -> None:
        self.starts = 0
        self.state = {"state": state, "detail": detail, "log": "addon/state/logs/serve-status.log"}

    def start(self) -> None:
        self.starts += 1

    def snapshot(self) -> dict:
        return self.state


def test_a_starting_drawer_says_the_services_are_starting_not_offline() -> None:
    rows = tensor_feed.status_lines(None, "", _Supervisor("starting").snapshot())
    assert len(rows) == 1 and rows[0]["level"] == "WARN" and "starting tensor services" in rows[0]["message"]
    assert "monitor offline" not in rows[0]["message"]


def test_a_service_conflict_is_a_red_row_with_the_log_to_read() -> None:
    rows = tensor_feed.status_lines(SNAP, "", _Supervisor("conflict", "port 18766 is held by another process").snapshot())
    assert rows[0]["level"] == "ERROR" and rows[0]["source"] == "services"
    assert "held by another process" in rows[0]["message"]
    assert "addon/state/logs/serve-status.log" in rows[0]["message"]
    assert [r["source"] for r in rows[1:4]] == ["route", "compile", "guard"]  # the log still follows


def test_off_and_ready_add_no_row() -> None:
    assert tensor_feed.supervisor_lines(_Supervisor("off", "not installed").snapshot()) == []
    assert tensor_feed.supervisor_lines(_Supervisor("ready").snapshot()) == []
    assert tensor_feed.supervisor_lines(None) == []


def test_the_panel_paints_the_services_row() -> None:
    panel = TensorPanel(TensorFeed("off"), unit="C", clock=lambda: 0.0, save_unit=lambda u: None,
                        supervisor=_Supervisor("starting"))
    assert "starting tensor services" in _plain(panel.render(80, 40))


def test_the_drawer_starts_the_services_once_without_blocking_the_paint(tmp_path) -> None:
    import time

    from tanukura_tui import tensor_supervisor

    ensured: list[int] = []

    def slow_ensure(_dest):
        ensured.append(1)
        time.sleep(0.2)  # a real ensure waits for health; a paint must not
        return {"installed": True, "autostart": True,
                "services": {"serve-status": {"pid": 11, "port": 18765, "healthy": True, "started_now": True}}}

    sup = tensor_supervisor.Supervisor(dest=tmp_path, interval=0.05, ensure=slow_ensure,
                                       post=lambda url, body: {}, delete=lambda url: {})
    panel = TensorPanel(TensorFeed("http://x/status", fetch=lambda u, t: SNAP), unit="C", save_unit=lambda u: None,
                        supervisor=sup)
    began = time.monotonic()
    panel.start_services()
    panel.start_services()  # the drawer may build this section twice; one ensure, one lease
    assert time.monotonic() - began < 0.15

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and sup.snapshot()["state"] != "ready":
        time.sleep(0.01)
    assert sup.snapshot()["state"] == "ready" and len(ensured) == 1


def test_a_disabled_feed_never_starts_the_services() -> None:
    sup = _Supervisor()
    TensorPanel(TensorFeed("off"), unit="C", save_unit=lambda u: None, supervisor=sup).start_services()
    assert sup.starts == 0


def test_services_passes_the_verb_and_its_flags_to_the_cli() -> None:
    calls: list[list[str]] = []
    out = tensor_command.handle_tensor_command(["services", "start", "--persistent"], run=lambda a: calls.append(a) or "ok")
    assert out == "ok" and calls == [["services", "start", "--persistent"]]

    tensor_command.handle_tensor_command(["services"], run=lambda a: calls.append(a) or "")
    assert calls[-1] == ["services", "status"]  # no verb: status
    assert "Usage" in tensor_command.handle_tensor_command(["services", "bogus"], run=lambda a: pytest.fail("never runs"))
