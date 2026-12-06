"""The drawer's `tensor` section: Command Center bento tiles over the animated Wagara wave.

Built from tanukura-tui's own pieces, so it looks exactly like the Command Center's
"Spark Telemetry" view (DRY): `TimeSeriesTile` for DECODE / PREFILL THROUGHPUT (one pair
per serving engine), `DataTableTile` for LIVE SPARK & CLUSTER NODES with status dots,
`GaugeTile` for CLUSTER TELEMETRY METERS (incl. per-node GPU temperature), and a
`LogStreamTile` for route / compile / guard / leases / cache / "ready" events. Tiles are
laid out by `solve_bento_grid`, composited by `composite_tile_canvas`, and the gaps are
filled with `apply_canvas_circle_pattern`, the same Seigaiha wave the dashboard paints.

Data comes from `TensorFeed` (GET /status, throttled). `alt+c` flips °C/°F (persisted).
`start_services()` (the drawer calls it once, when this section is first built) starts the
add-on's two local services hidden, on a background thread, and holds this window's lease:
the status service shuts them down two minutes after the last Code Puppy window closes.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import replace

from tanukura_tui import (
    DataTableTile,
    GaugeItem,
    GaugeTile,
    GridItemSpec,
    LogStreamTile,
    TableColumn,
    TimeSeriesTile,
    apply_canvas_circle_pattern,
    composite_tile_canvas,
    solve_bento_grid,
)
from tanukura_tui.layout import TileRect

from tanukura_bento.code_puppy import tensor_feed
from tanukura_bento.code_puppy.tensor_feed import TensorFeed

__all__ = ["PANEL_ID", "PANEL_TITLE", "TEMP_UNIT_CHORD", "TensorPanel"]

PANEL_ID = "tensor"
PANEL_TITLE = "tensor · cluster & local GPU"
TEMP_UNIT_CHORD = "alt-c"


class TensorPanel:
    def __init__(self, feed: TensorFeed | None = None, *, unit: str | None = None,
                 clock: Callable[[], float] = time.monotonic, save_unit: Callable[[str], None] | None = None,
                 supervisor=None):
        # `clock` feeds tanukura-tui's ONE shared wave animator, which ChatFrame's canvas also
        # advances with time.monotonic. It must be the same clock: with time.time the animator
        # saw the clock jump between epoch and monotonic on every paint, and each jump counted
        # as a full 0.5 s step (its per-call cap), so the wave ran many times too fast.
        self.feed = feed or TensorFeed()
        self.unit = unit or tensor_feed.load_temp_unit()
        self.clock = clock
        self._save_unit = save_unit or tensor_feed.save_temp_unit
        self._supervisor = supervisor  # resolved on the first `start_services()`, never at import
        self._table = DataTableTile(
            "LIVE CLUSTER NODES",
            [TableColumn("name", "NODE", width=9), TableColumn("status", "STATE", width=9, formatter=tensor_feed.state_cell),
             TableColumn("model_id", "MODEL", width=6, flex=1), TableColumn("decode_fmt", "DEC", width=5, align="right"),
             TableColumn("prefill_fmt", "PRE", width=6, align="right"), TableColumn("temp_fmt", "TEMP", width=5, align="right")],
            self._rows, kanji="双璧")
        self._gauges = GaugeTile("CLUSTER TELEMETRY METERS", self._meters, kanji="容量", row_gap=1)
        self._log = LogStreamTile("ROUTE · COMPILE · GUARD", self._status, kanji="記録")
        self._series: dict[str, tuple[TimeSeriesTile, TimeSeriesTile]] = {}

    # -- data ------------------------------------------------------------------

    def _snap(self) -> dict | None:
        return self.feed.snapshot

    def _rows(self) -> list[dict]:
        return tensor_feed.node_rows(self._snap(), self.unit)

    def _meters(self) -> list[GaugeItem]:
        return [GaugeItem(lbl, v, mx, u, warn_ratio=w, crit_ratio=c, group=g)
                for g, lbl, v, mx, u, w, c in tensor_feed.meters(self._snap(), self.unit)]

    def _status(self) -> list[dict]:
        return tensor_feed.status_lines(self._snap(), self.feed.error, self._supervisor_snapshot())

    def _supervisor_snapshot(self) -> dict | None:
        """The services' state while this window is holding their lease; nothing before that."""
        return self._supervisor.snapshot() if self._supervisor is not None else None

    def start_services(self) -> None:
        """Start the add-on's two local services, hidden, once per window and off the UI thread.

        Called when the drawer first builds this section. Instant: the ensure + lease happen
        on the supervisor's background thread, so a paint never waits on a service. Nothing is
        started when the status feed is off (tests) or the add-on is not installed — the
        supervisor reports that as `off` and the drawer says how to start them by hand.
        """
        if not self.feed.enabled:
            return
        if self._supervisor is None:
            from tanukura_tui import tensor_supervisor

            self._supervisor = tensor_supervisor.supervisor()
        self._supervisor.start()

    def stop_services(self) -> None:
        """Stop the background status feed and release this window's lease cleanly."""
        self.feed.stop()
        if self._supervisor is not None:
            try:
                self._supervisor.stop()
            except Exception:  # noqa: BLE001 - shutdown cleanup must never raise
                pass

    def _series_tiles(self, target: str) -> tuple[TimeSeriesTile, TimeSeriesTile]:
        if target not in self._series:
            def dec(t=target):
                return tensor_feed.serving_series(self._snap()).get(t, ([], []))[0]

            def pre(t=target):
                return tensor_feed.serving_series(self._snap()).get(t, ([], []))[1]

            self._series[target] = (
                TimeSeriesTile(f"DECODE THROUGHPUT · {target}", dec, kanji="斬撃", unit=" tok/s", min_val=0.0, role="focus"),
                TimeSeriesTile(f"PREFILL THROUGHPUT · {target}", pre, kanji="閃光", unit=" tok/s", min_val=0.0, role="secondary"),
            )
        return self._series[target]

    # -- keys ------------------------------------------------------------------

    def toggle_unit(self) -> str:
        self.unit = "F" if self.unit == "C" else "C"
        self._save_unit(self.unit)
        return self.unit

    # -- drawing -----------------------------------------------------------------

    def tiles(self, spaced: bool = True) -> list[tuple[GridItemSpec, object]]:
        snap = self._snap()
        out: list[tuple[GridItemSpec, object]] = []
        targets = list(tensor_feed.serving_series(snap)) or ["cluster"]
        names = {r["id"]: r["name"] for r in self._rows()}  # discovered names, not target ids
        for t in targets:
            d, p = self._series_tiles(t)
            tag = f" · {names.get(t, t)}" if len(targets) > 1 else ""  # one engine: the table already names it
            d.title, p.title = f"DECODE THROUGHPUT{tag}", f"PREFILL THROUGHPUT{tag}"
            out += [(GridItemSpec(f"dec:{t}", col_span=6, min_height=6, max_height=8), d),
                    (GridItemSpec(f"pre:{t}", col_span=6, min_height=6, max_height=8), p)]
        n_rows = max(1, len(self._rows()))
        out.append((GridItemSpec("nodes", col_span=12, min_height=n_rows + 4, max_height=n_rows + 4, flex_height=0), self._table))
        meters = self._meters()
        n_g = max(1, len(meters))
        n_h = len({m.group for m in meters})
        roomy = 2 * n_g + n_h + 1  # bars, a blank after each but the last, a heading per group, the border
        tall = roomy if spaced else n_g + 2  # spaced and grouped when it fits, packed when it does not
        out.append((GridItemSpec("meters", col_span=12, min_height=tall, max_height=tall, flex_height=0), self._gauges))
        n_s = len(self._status()) + 2  # every line visible: route and compile are the first two
        out.append((GridItemSpec("status", col_span=12, min_height=n_s, max_height=n_s, flex_height=0), self._log))
        return out

    def _fit_node_column(self, tile_w: int) -> None:
        cols = self._table.columns
        fixed = sum(c.width for c in cols[1:] if not c.flex) + sum(c.width for c in cols[1:] if c.flex)
        room = tile_w - 2 - 2 - 2 * (len(cols) - 1) - 1 - fixed  # borders, pointer, gaps, slack
        longest = max([9] + [len(r["name"]) for r in self._rows()])
        self._table.columns = (replace(cols[0], width=max(9, min(longest, 18, room))),) + tuple(cols[1:])

    def render(self, width: int, height: int, origin: tuple[int, int] | None = None) -> list[str]:
        """`height` rows of tiles with the wave in every gap; never raises into the prompt.

        `origin` (from the drawer) pins the wave to the terminal's top-right corner.
        """
        if width <= 0 or height <= 0:
            return []
        # `latest()`, never `poll()`: this runs on the UI thread, and a GET here is a freeze
        # the user feels as a stutter in every animation (see TensorFeed.start).
        self.feed.latest()
        self._table.title = f"LIVE CLUSTER NODES · °{self.unit} (alt+c)"
        # NODE fits the longest discovered hostname (9..18) as far as the width allows; MODEL is
        # the flex column that gives way, so a narrow drawer never clips TEMP on the right.
        self._fit_node_column(width - 2 * (2 if width >= 44 else 1))
        pad = 2 if width >= 44 else 1  # Ma: a wave channel down both sides, as in the dashboard
        inner = max(20, width - 2 * pad)
        pairs = self.tiles()
        sol = solve_bento_grid([spec for spec, _ in pairs], inner, max(4, height))
        if len(sol.visible_rects) < len(pairs):
            pairs = self.tiles(spaced=False)
            sol = solve_bento_grid([spec for spec, _ in pairs], inner, max(4, height))
        widgets = {spec.id: w for spec, w in pairs}
        rendered = []
        for rect in sol.visible_rects:
            lines = widgets[rect.id].render_tile(rect.width, rect.height, focused=False, zoomed=False, sources={})
            rendered.append((TileRect(rect.id, rect.x + pad, rect.y, rect.width, rect.height), lines))
        body, protected = composite_tile_canvas(rendered, width, height)
        return apply_canvas_circle_pattern(body, width, protected_rects=protected, now_ts=self.clock(), origin=origin)
