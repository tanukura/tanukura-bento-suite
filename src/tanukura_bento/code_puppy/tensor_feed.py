"""Read-only feed from tanukura-tensor's status service, shared by the drawer and the Command Center.

tanukura-tensor runs its own monitor (`serve-status`, 127.0.0.1:8765) with one persistent
ssh agent per node; Code Puppy's process only does a throttled, short-timeout GET of
/status here, so a dead node or a stopped service never stalls the prompt. Stdlib only.

Names come from the monitor's discovery (`label`: a node's hostname, "GB10 TP2" for a
group, the local host's name for its GPU); the target id is only the fallback. Snapshots
from an older monitor (kinds "spark"/"spark-tp", a "spire" section) are read the same way.

`TANUKURA_TENSOR_STATUS_URL` points somewhere else, or is `off` to disable the feed
(the test suite does that, so a running service can't leak into snapshots).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import threading
import time
import urllib.request
from collections.abc import Callable
from typing import Any

__all__ = [
    "DOT_HEALTH",
    "TensorFeed",
    "fmt_temp",
    "load_temp_unit",
    "meters",
    "node_rows",
    "save_temp_unit",
    "serving_series",
    "spark_dashboard_state",
    "state_cell",
    "status_lines",
]

DEFAULT_URL = "http://127.0.0.1:8765/status"
URL_ENV = "TANUKURA_TENSOR_STATUS_URL"
_UNIT_SETTING = "tensor_temp_unit"

DOT_HEALTH = {"green": "ok", "yellow": "warning", "red": "error", "grey": "off"}
"""tanukura-tensor's dot -> tanukura_tui `format_status_dot` health."""


def _fetch(url: str, timeout: float) -> dict:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never via a proxy: it is localhost
    with opener.open(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


class TensorFeed:
    """Throttled poller: at most one GET per `min_interval_s`; keeps the last good snapshot.

    Two ways to read it, and the difference matters. `poll()` fetches inline — right for a
    command that is already waiting on the answer. `latest()` never touches the network —
    right for a draw call, because the drawer renders on the UI thread and a GET there is a
    freeze the user feels as a stutter in every animation. `start()` runs the throttled GETs
    on a daemon thread so `latest()` has something fresh to hand back.
    """

    def __init__(self, url: str | None = None, *, min_interval_s: float = 2.0, timeout_s: float = 0.4,
                 fetch: Callable[[str, float], dict] | None = None, clock: Callable[[], float] = time.monotonic):
        self.url = url or os.environ.get(URL_ENV) or DEFAULT_URL
        self.min_interval_s, self.timeout_s = min_interval_s, timeout_s
        self._fetch, self._clock = fetch or _fetch, clock
        self._next = 0.0
        self.snapshot: dict | None = None
        self.error = ""
        self._lock = threading.Lock()  # the worker writes, the draw call reads
        self._stopping = threading.Event()
        self._worker: threading.Thread | None = None

    @property
    def enabled(self) -> bool:
        return self.url.strip().lower() not in ("off", "0", "false", "none", "")

    # -- background refresh --------------------------------------------------

    def start(self) -> bool:
        """Begin refreshing on a daemon thread; `False` when there is nothing to refresh.

        Idempotent: the drawer asks on every paint, and a second thread per frame would be
        its own kind of stutter. A disabled feed (`off`) gets no thread at all.
        """
        if not self.enabled or self._worker is not None:
            return False
        self._stopping.clear()
        self._worker = threading.Thread(target=self._refresh_forever, name="tensor-feed", daemon=True)
        self._worker.start()
        return True

    def stop(self) -> None:
        """Ask the worker to finish; it exits after the fetch it is in, and never joins."""
        self._stopping.set()
        self._worker = None

    def _refresh_forever(self) -> None:
        """One fetch at once, then one per `min_interval_s` until `stop()`."""
        while not self._stopping.is_set():
            self.poll(force=True)
            if self._stopping.wait(self.min_interval_s):
                return

    def latest(self) -> dict | None:
        """The last snapshot, with no network call: what a draw call may safely use."""
        with self._lock:
            return self.snapshot

    def poll(self, *, force: bool = False) -> dict | None:
        if not self.enabled:
            with self._lock:
                self.error = "disabled"
            return None
        now = self._clock()
        if not force and now < self._next:
            return self.snapshot
        self._next = now + self.min_interval_s
        try:
            data = self._fetch(self.url, self.timeout_s)
        except Exception as exc:  # noqa: BLE001 - offline service = offline badge, never an exception in the prompt
            with self._lock:
                self.error, self.snapshot = type(exc).__name__, None
            return None
        if not isinstance(data, dict) or "targets" not in data:
            with self._lock:
                self.error, self.snapshot = "starting" if isinstance(data, dict) else "bad payload", None
            return None
        with self._lock:
            self.error, self.snapshot = "", normalize(data)
        return self.snapshot


# --- formatting (pure; unit-tested) ---------------------------------------------

def fmt_temp(celsius: float | None, unit: str) -> str:
    if celsius is None:
        return "—"
    return f"{celsius * 9 / 5 + 32:.0f}°F" if unit == "F" else f"{celsius:.0f}°C"


def _tps(v: float | None) -> str:
    if v is None:
        return "—"
    return f"{v:,.0f}" if v >= 100 else f"{v:.1f}"


_LEGACY_KIND = {"spark": "node", "spark-tp": "node-tp"}


def normalize(snap: dict | None) -> dict | None:
    """Current monitor shape: kinds node / node-tp / lmstudio, the local host under "local"."""
    if not snap or snap.get("_normalized"):
        return snap
    out = dict(snap, _normalized=True)
    out["targets"] = {k: dict(e, kind=_LEGACY_KIND.get(e.get("kind"), e.get("kind")))
                      for k, e in (snap.get("targets") or {}).items()}
    if "local" not in out and "spire" in out:
        out["local"] = out.pop("spire")
    return out


def local_name(snap: dict | None) -> str:
    """The local host's discovered name, for the rows that are about it."""
    snap = normalize(snap) or {}
    lm = next((e for e in snap.get("targets", {}).values() if e.get("kind") == "lmstudio"), {})
    return lm.get("label") or (snap.get("local") or {}).get("hostname") or "local"


def _temp_of(snap: dict, name: str, entry: dict) -> float | None:
    if entry.get("kind") == "lmstudio":
        return (snap.get("local") or {}).get("gpu_temp_c")
    if entry.get("kind") == "node-tp":  # the group runs as hot as its hottest member
        temps = [t for k, e in snap.get("targets", {}).items()
                 if e.get("kind") == "node" and str(e.get("role", "")).startswith(name + " ")
                 and (t := ((e.get("node") or {}).get("reading") or {}).get("temp_c")) is not None]
        return max(temps, default=None)
    reading = (entry.get("node") or {}).get("reading") or {}
    return reading.get("temp_c")


_WORD_HEALTH = {"ok": ("ok", "online", "running", "healthy", "ready", "active"),
                "warning": ("warn", "warning", "degraded", "busy", "stale", "loading", "warming"),
                "error": ("err", "error", "down", "failed", "critical", "unreachable")}


def state_cell(value: object, row: dict) -> str:
    """Table cell `● ready`: the row's own dot when tanukura-tensor sent one, else by the word."""
    from tanukura_tui.ui import format_status_dot

    health = row.get("health")
    if not health:
        word = str(value).lower()
        health = next((h for h, words in _WORD_HEALTH.items() if word in words), "off")
    return f"{format_status_dot(health)} {value}"


def node_rows(snap: dict | None, unit: str = "C") -> list[dict[str, Any]]:
    """One row per target: the group first, then its members, then the local GPU."""
    snap = normalize(snap)
    if not snap:
        return []
    order = {"node-tp": 0, "node": 1, "lmstudio": 2}
    rows = []
    for name, e in sorted(snap.get("targets", {}).items(), key=lambda kv: (order.get(kv[1].get("kind"), 3), kv[0])):
        dep = e.get("deployment") or {}
        model = dep.get("served_name") or ",".join(e.get("models") or []) or ("—" if e.get("kind") != "lmstudio" else "none")
        if " rank " in e.get("role", ""):
            model = "↳ r" + e["role"].rsplit(" ", 1)[-1]  # "↳ r0": a TP rank, short enough for 66 columns
        dot = e.get("dot", "grey")
        rows.append({
            "id": name, "name": e.get("label") or name, "device": e.get("device") or "",
            "model_id": model, "dot": dot, "status": e.get("state") or dot,
            "health": DOT_HEALTH.get(dot, "off"), "role": e.get("role", ""),
            "decode": e.get("decode"), "prefill": e.get("prefill"),
            "decode_fmt": _tps(e.get("decode")), "prefill_fmt": _tps(e.get("prefill")),
            "temp_c": _temp_of(snap, name, e), "temp_fmt": fmt_temp(_temp_of(snap, name, e), unit),
            "vram_pressure": _mem_pressure(e), "kind": e.get("kind"),
        })
    return rows


def _mem_pressure(entry: dict) -> float:
    r = (entry.get("node") or {}).get("reading") or {}
    if r.get("mem_total_gb") and r.get("mem_avail_gb") is not None:
        return max(0.0, 1.0 - r["mem_avail_gb"] / r["mem_total_gb"])
    return 0.0


def serving_series(snap: dict | None) -> dict[str, tuple[list[float], list[float]]]:
    """{target: (decode history, prefill history)} for every engine that is serving now.

    The monitor keeps a target's history after its engine stops (a Spark that served on its own
    and is now a TP rank); a chart for it would only take room from the live ones.
    """
    if not snap:
        return {}
    targets = snap.get("targets") or {}
    return {k: (list(v.get("decode") or []), list(v.get("prefill") or [])) for k, v in (snap.get("history") or {}).items()
            if (targets.get(k) or {}).get("deployment") or k not in targets}


METER_GROUPS = ("Cluster", "Temps", "VRAM")


def meters(snap: dict | None, unit: str = "C") -> list[tuple[str, str, float, float, str, float, float]]:
    """(group, label, value, max, unit, warn, crit) rows, grouped Cluster · Temps · VRAM.

    Temps are per device (a TP pair is not a device, so it has none here; the table shows its
    hottest member). VRAM is per device too, under the device's discovered name (the group heading says
    VRAM): a GB10's unified memory, and the local card under this machine's hostname.
    """
    snap = normalize(snap)
    if not snap:
        return []
    rows = node_rows(snap, unit)
    sparks = [r for r in rows if r["kind"] == "node"]
    active = sum(1 for r in sparks if r["dot"] == "green")
    serving = [r for r in rows if r["decode"] is not None and r["kind"] != "node"] or [r for r in rows if r["decode"] is not None]
    latest = max((r["decode"] or 0.0 for r in serving), default=0.0)
    out = [("Cluster", "Active Nodes", float(active), float(max(1, len(sparks))), " nodes", 1.1, 1.2),
           ("Cluster", "Latest Decode", round(latest, 1), max(100.0, round(latest * 1.25, 1)), " tok/s", 1.1, 1.2)]
    hot = 95.0 if unit == "C" else 203.0
    for r in rows:
        if r["temp_c"] is not None and r["kind"] != "node-tp":
            v = r["temp_c"] * 9 / 5 + 32 if unit == "F" else r["temp_c"]
            label = r["name"]  # a hostname: the GB10's, or this machine's for its GPU
            out.append(("Temps", label, round(v, 0), hot, "°" + unit, 0.78, 0.89))
    for name, e in sorted((snap.get("targets") or {}).items()):
        r = (e.get("node") or {}).get("reading") or {}
        if e.get("kind") == "node" and r.get("mem_total_gb") and r.get("mem_avail_gb") is not None:
            used = max(0.0, r["mem_total_gb"] - r["mem_avail_gb"])
            out.append(("VRAM", e.get("label") or name, round(used, 1), round(r["mem_total_gb"], 1), " GB", 0.9, 0.97))
    sp = snap.get("local") or {}
    if sp.get("vram_total_gb"):
        out.append(("VRAM", local_name(snap), round(sp.get("vram_used_gb") or 0.0, 1), round(sp["vram_total_gb"], 1), " GB", 0.8, 0.92))
    return out


def supervisor_lines(snapshot: dict | None) -> list[dict[str, str]]:
    """The services row: yellow while they start, red with the log to read when they cannot.

    `snapshot` is `tanukura_tui.tensor_supervisor.Supervisor.snapshot()` — state, detail, log.
    Off (not installed, or autostart switched off in the config) adds no row: the monitor
    offline line already says how to start the services by hand.
    """
    if not snapshot:
        return []
    state, detail = snapshot.get("state"), snapshot.get("detail") or ""
    now = time.strftime("%H:%M:%S")
    if state == "starting":
        return [{"timestamp": now, "level": "WARN", "source": "services", "message": "starting tensor services…"}]
    if state in ("conflict", "error"):
        return [{"timestamp": now, "level": "ERROR", "source": "services",
                 "message": f"{detail or state} · log: {snapshot.get('log') or 'state/logs/serve-status.log'}"}]
    return []


def status_lines(snap: dict | None, error: str = "", supervisor: dict | None = None) -> list[dict[str, str]]:
    """Route, compile, guard, leases, cache, threshold and readiness events, as log entries.

    `supervisor` is the add-on's service supervisor snapshot (see `supervisor_lines`), so a
    drawer that is still waiting for the services says so instead of looking broken.
    """
    # Time is always column 1: a row stamps its own last change when it has one (a route, a
    # compile, an event), else the time of the snapshot it was read from.
    snap = normalize(snap)
    services = supervisor_lines(supervisor)
    if not snap:
        return services or [{"timestamp": time.strftime("%H:%M:%S"), "level": "WARN", "source": "tensor",
                             "message": f"monitor offline ({error or 'not started'}) · run: tanukura-tensor services start"}]
    seen = snap.get("ts") or time.time()

    def at(ts: float | None) -> str:
        return time.strftime("%H:%M:%S", time.localtime(ts or seen))
    act = snap.get("activity") or {}
    out = list(services)
    route = act.get("route") or {}
    out.append({"timestamp": at(route.get("ts")), "level": "INFO", "source": "route",
                "message": route.get("detail") or "no requests through the bridge yet"})
    comp = act.get("compile") or {}
    out.append({"timestamp": at(comp.get("ts")), "level": "WARN" if comp.get("status") in ("error", "degraded") else "OK",
                "source": "compile", "message": f"{comp.get('status', 'idle')} {comp.get('repo', '')}".strip()})
    sp = snap.get("local") or {}
    guard = sp.get("guard") or {}
    host = local_name(snap)
    out.append({"timestamp": at(guard.get("ts")), "level": "OK" if guard.get("ok") else "WARN", "source": "guard",
                "message": (f"{host} ok" if guard.get("ok") else f"{host} blocked: " + "; ".join(guard.get("reasons") or []))
                + f" · commit free {sp.get('commit_free_gb') or 0:.0f} GB"})
    leases = snap.get("leases") or {}
    out.append({"timestamp": at(None), "level": "WARN" if leases else "INFO", "source": "leases",
                "message": ", ".join(f"{k}→{v.get('model')}" for k, v in leases.items()) or "none"})
    engines = [e.get("engine") or {} for e in snap.get("targets", {}).values() if e.get("engine")]
    pc = next((e.get("prefix_cache_hit_rate") for e in engines if e.get("prefix_cache_hit_rate") is not None), None)
    mtp = next((e.get("spec_accept_rate") for e in engines if e.get("spec_accept_rate") is not None), None)
    out.append({"timestamp": at(None), "level": "INFO", "source": "cache",
                "message": (f"prefix hit {pc:.0%}" if pc is not None else "prefix hit n/a (engine exposes none)")
                + (f" · MTP accept {mtp:.0%}" if mtp is not None else "")})
    rt = snap.get("router") or {}
    out.append({"timestamp": at(None), "level": "INFO", "source": "router",
                "message": f"threshold {rt.get('threshold_tokens', '?'):,} tok ({Path(str(rt.get('source', '?'))).name})"
                if isinstance(rt.get("threshold_tokens"), int) else "threshold ?"})
    for ev in (snap.get("events") or [])[-4:]:
        lvl = {"green": "OK", "red": "ERROR", "yellow": "WARN"}.get(ev.get("to"), "INFO")
        out.append({"timestamp": at(ev.get("ts")), "level": lvl, "source": ev.get("label") or ev.get("target", ""), "message": ev.get("message", "")})
    return out


def spark_dashboard_state(snap: dict, unit: str = "C") -> dict[str, Any]:
    """The Command Center's Spark view state, in `collect_spark_dashboard_state`'s shape."""
    rows = node_rows(snap, unit)
    series = serving_series(snap)
    primary = max(series, key=lambda k: len(series[k][0]), default=None)
    dec, pre = series.get(primary, ([], [])) if primary else ([], [])
    return {"source": "tanukura-tensor", "nodes": rows, "decode_series": dec, "prefill_series": pre,
            "meters": meters(snap, unit),
            "latest_decode": dec[-1] if dec else 0.0, "latest_prefill": pre[-1] if pre else 0.0,
            "peak_vram_pressure": max((r["vram_pressure"] for r in rows), default=0.0),
            "bentod_online": False, "endpoint": None, "recent_events": [], "primary": primary}


def load_temp_unit() -> str:
    try:
        from tanukura_bento.code_puppy.catalog import load_config

        unit = str(load_config().get("settings", {}).get(_UNIT_SETTING, "C")).upper()
    except Exception:  # noqa: BLE001 - a broken config is never worth a broken drawer
        return "C"
    return unit if unit in ("C", "F") else "C"


def save_temp_unit(unit: str) -> None:
    try:
        from tanukura_bento.code_puppy.catalog import load_config, save_config

        cfg = load_config()
        cfg.setdefault("settings", {})[_UNIT_SETTING] = unit
        save_config(cfg)
    except Exception:  # noqa: BLE001
        pass
