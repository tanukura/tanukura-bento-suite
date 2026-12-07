"""Where the drawer's COMPUTE numbers come from: this machine's cards and the agent's counters.

`tanukura-tui` knows how to *draw* a `ComputeDevice` and a `ComputeSample`; this module is the
other half. The device poller reads a cache a background thread refreshes every second, the turn
counters are a handful of attribute reads on the `Status` pax already keeps for its own status
row, and the month ledger is one small JSON file that outlives the process.

None of them may raise: a drawer that breaks the prompt is worse than a drawer that says nothing.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
import weakref
from collections import deque
from collections.abc import Callable, Mapping
from datetime import date
from pathlib import Path
from typing import Any

from tanukura_tui.compute import ComputeDevice, ComputeSample

from tanukura_bento.code_puppy.catalog import get_puppy_runtime_state_dir
from tanukura_bento.storage.atomic import atomic_write_text

__all__ = [
    "DEVICE_POLL_S",
    "CartThroughputLedger",
    "ClusterEnginePoller",
    "DevicePoller",
    "UsageLedger",
    "cart_throughput_ledger",
    "cluster_devices_from_snapshot",
    "compute_reading",
    "device_samples",
    "install_status_telemetry",
    "mark_prompt_sent",
    "mark_turn_started",
    "parse_nvidia_smi",
    "parse_prometheus_engine",
    "reset_all_time_cart_avg",
    "reset_live_status",
    "reset_stream_metrics",
    "stop_telemetry",
    "usage_ledger",
]

DEVICE_POLL_S = 1.0
"""How often the device poller refreshes its cache; a frame reads the cache, never the hardware."""

_NVIDIA_FIELDS = (
    "name",
    "utilization.gpu",
    "memory.used",
    "memory.total",
    "temperature.gpu",
    "utilization.memory",
    "power.draw",
    "power.limit",
    "clocks_event_reasons.hw_thermal_slowdown",
    "clocks_event_reasons.hw_power_brake_slowdown",
    "pcie.link.gen.current",
    "pcie.link.gen.max",
    "pcie.link.width.current",
    "pcie.link.width.max",
)
_NVIDIA_BASIC_FIELDS = ("name", "utilization.gpu", "memory.used", "memory.total", "temperature.gpu")

_STATE: dict[str, Any] = {
    "status": None,
    "last_live": None,
    "devices": None,
    "cluster_engine": None,
    "ledger": None,
    "cart_perf": None,
    "itl": deque(maxlen=24),
    "itl_last": None,  # (status_id, token_count, monotonic_ts)
    "prompt_at": None,  # monotonic ts of the latest prompt awaiting first token
    "turn_started_at": None,  # monotonic ts of active turn start for all-time direct ledger
    "turn_ttft_s": 0.0,  # measured TTFT (s) for active turn
    "ttft_samples": deque(maxlen=32),
    "turn_times": deque(maxlen=64),
}


def parse_nvidia_smi(text: str) -> tuple[ComputeDevice, ...]:
    """Parse 5-col (`name, util, used, total, temp`) or 14-col extended `nvidia-smi` CSV into devices.

    `nvidia-smi` writes `[N/A]` for fields a card does not report; every optional field degrades
    cleanly to 0 / None without dropping the card. Memory arrives in MiB and is stored in GiB.
    """
    devices: list[ComputeDevice] = []
    for line in text.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 4 or not parts[0]:
            continue
        try:
            utilisation = float(parts[1])
            used_mib = float(parts[2])
            total_mib = float(parts[3])
        except ValueError:
            continue
        temp_c = _optional_float(parts[4]) if len(parts) > 4 else None
        bw_pct = _optional_float(parts[5]) if len(parts) > 5 else None
        power_w = _optional_float(parts[6]) if len(parts) > 6 else None
        power_cap_w = _optional_float(parts[7]) if len(parts) > 7 else None
        therm_throttle = (len(parts) > 8 and parts[8].lower() == "active")
        pwr_throttle = (len(parts) > 9 and parts[9].lower() == "active")

        fabric_pct = 0.0
        if len(parts) >= 14:
            gen_cur = _optional_float(parts[10])
            gen_max = _optional_float(parts[11])
            wid_cur = _optional_float(parts[12])
            wid_max = _optional_float(parts[13])
            if gen_cur and gen_max and wid_cur and wid_max and gen_max > 0 and wid_max > 0:
                fabric_pct = max(0.0, min(100.0, (gen_cur * wid_cur) / (gen_max * wid_max) * 100.0))

        devices.append(
            ComputeDevice(
                name=parts[0],
                vram_used_gb=used_mib / 1024.0,
                vram_total_gb=total_mib / 1024.0,
                sm_pct=utilisation,
                bandwidth_pct=bw_pct or 0.0,
                fabric_pct=fabric_pct,
                power_w=power_w or 0.0,
                power_cap_w=power_cap_w or 0.0,
                temp_c=temp_c,
                throttled=therm_throttle or pwr_throttle,
            )
        )
    return tuple(devices)


def _optional_float(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


def _nvidia_smi() -> str:
    """Run `nvidia-smi` once; falls back to the 5-col query on older drivers that reject a column."""
    executable = shutil.which("nvidia-smi")
    if executable is None:
        return ""
    for fields in (_NVIDIA_FIELDS, _NVIDIA_BASIC_FIELDS):
        try:
            done = subprocess.run(
                [executable, f"--query-gpu={','.join(fields)}", "--format=csv,noheader,nounits"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        if done.returncode == 0 and (done.stdout or "").strip():
            return done.stdout
    return ""


class DevicePoller:
    """A daemon thread refreshing the device cache, so a frame never waits on `nvidia-smi`."""

    def __init__(self, *, run: Callable[[], str] | None = None, interval: float = DEVICE_POLL_S) -> None:
        self._run = run or _nvidia_smi
        self._interval = max(0.2, float(interval))
        self._devices: tuple[ComputeDevice, ...] = ()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def devices(self) -> tuple[ComputeDevice, ...]:
        """The newest readings, starting the poller on first use."""
        self._start()
        with self._lock:
            return self._devices

    def refresh(self) -> tuple[ComputeDevice, ...]:
        """Read the cards now and cache them; a failing reader reads as none."""
        try:
            text = self._run()
        except Exception:  # noqa: BLE001 - telemetry must never break the chat screen
            text = ""
        fresh = parse_nvidia_smi(text)
        with self._lock:
            self._devices = fresh
        return fresh

    def stop(self) -> None:
        """Ask the poller to finish; the thread is a daemon, so this is only for tidy tests."""
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=1.0)

    def _start(self) -> None:
        if self._thread is not None:
            return
        self.refresh()  # the first frame gets real numbers, not an empty drawer
        self._thread = threading.Thread(target=self._loop, name="tanukura-compute", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.refresh()
            self._stop.wait(self._interval)


def device_samples() -> tuple[ComputeDevice, ...]:
    """The drawer's device source: this machine's cards, or nothing when it has none."""
    poller = _STATE["devices"]
    if poller is None:
        poller = _STATE["devices"] = DevicePoller()
    return poller.devices()


_PROM_LINE = re.compile(r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+([-+0-9.eE]+|NaN|\+Inf|-Inf)\s*$')
_PROM_LE = re.compile(r'le="([^"]+)"')


def _histogram_quantile(buckets: list[tuple[float, float]], q: float) -> float | None:
    """Standard Prometheus histogram quantile interpolation from sorted `(le, cumulative_count)` pairs."""
    if not buckets:
        return None
    ordered = sorted(buckets, key=lambda pair: pair[0])
    total = ordered[-1][1]
    if total <= 0.0:
        return None
    rank = max(0.0, min(1.0, float(q))) * total
    prev_le = 0.0
    prev_count = 0.0
    for le, count in ordered:
        if count >= rank:
            if le == float("inf"):
                return prev_le
            span_c = count - prev_count
            if span_c <= 0.0:
                return le
            frac = (rank - prev_count) / span_c
            return prev_le + frac * (le - prev_le)
        prev_le = le
        prev_count = count
    return prev_le


def parse_prometheus_engine(metrics_text: str, health: dict[str, Any] | None = None) -> dict[str, Any]:
    """Parse TensorFold or vLLM `/metrics` (+ optional `/health`) into live Latency & Queue telemetry.

    Extracts exact TTFT histogram quantiles (`p50`, `p95`, `p99` in ms), ITL (ms/tok), queue depth
    (`waiting`), active requests (`running`), KV cache %, preemptions, evictions, error count/rate,
    total request count (for RPS rate deltas), device memory GB, and served model name.
    """
    scalars: dict[str, float] = {}
    histograms: dict[str, dict[float, float]] = {}

    for line in (metrics_text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = _PROM_LINE.match(line)
        if not m:
            continue
        name, labels, raw_val = m.group(1), m.group(2) or "", m.group(3)
        try:
            val = float(raw_val)
        except ValueError:
            continue
        if name.endswith("_bucket"):
            le_match = _PROM_LE.search(labels)
            if not le_match:
                continue
            le_str = le_match.group(1)
            le_val = float("inf") if le_str in ("+Inf", "Inf") else float(le_str)
            bucket_map = histograms.setdefault(name, {})
            bucket_map[le_val] = bucket_map.get(le_val, 0.0) + val
        else:
            scalars[name] = scalars.get(name, 0.0) + val

    def _first_scalar(*names: str) -> float | None:
        for n in names:
            if n in scalars:
                return scalars[n]
        return None

    def _first_hist(*names: str) -> list[tuple[float, float]]:
        for n in names:
            if n in histograms:
                return list(histograms[n].items())
        return []

    ttft_buckets = _first_hist(
        "tensorfold:time_to_first_token_seconds_bucket",
        "vllm:time_to_first_token_seconds_bucket",
    )
    ttft_sum = _first_scalar("tensorfold:time_to_first_token_seconds_sum", "vllm:time_to_first_token_seconds_sum")
    ttft_cnt = _first_scalar("tensorfold:time_to_first_token_seconds_count", "vllm:time_to_first_token_seconds_count")
    ttft_mean_s = (ttft_sum / ttft_cnt) if (ttft_sum is not None and ttft_cnt and ttft_cnt > 0) else None
    p50_s = _histogram_quantile(ttft_buckets, 0.50) if ttft_buckets else ttft_mean_s
    p95_s = _histogram_quantile(ttft_buckets, 0.95) if ttft_buckets else ttft_mean_s
    p99_s = _histogram_quantile(ttft_buckets, 0.99) if ttft_buckets else ttft_mean_s

    tpot_buckets = _first_hist(
        "tensorfold:request_time_per_output_token_seconds_bucket",
        "vllm:time_per_output_token_seconds_bucket",
        "vllm:inter_token_latency_seconds_bucket",
    )
    tpot_sum = _first_scalar(
        "tensorfold:request_time_per_output_token_seconds_sum",
        "vllm:time_per_output_token_seconds_sum",
        "vllm:inter_token_latency_seconds_sum",
    )
    tpot_cnt = _first_scalar(
        "tensorfold:request_time_per_output_token_seconds_count",
        "vllm:time_per_output_token_seconds_count",
        "vllm:inter_token_latency_seconds_count",
    )
    itl_s = (tpot_sum / tpot_cnt) if (tpot_sum is not None and tpot_cnt and tpot_cnt > 0) else None
    if itl_s is None and tpot_buckets:
        itl_s = _histogram_quantile(tpot_buckets, 0.50)

    live = (health or {}).get("live") if isinstance(health, dict) else None
    if not isinstance(live, dict):
        live = {}
    decode_tps = float(live.get("decode_tokens_per_second") or 0.0)
    if decode_tps > 0.0:
        itl_ms = round(1000.0 / decode_tps, 1)
    elif itl_s is not None and itl_s > 0.0:
        itl_ms = round(itl_s * 1000.0, 1)
    else:
        itl_ms = 0.0

    waiting = _first_scalar(
        "tensorfold:num_requests_waiting",
        "tensorfold:requests_waiting",
        "vllm:num_requests_waiting",
    )
    if waiting is None and live.get("waiting") is not None:
        waiting = float(live["waiting"])

    running = _first_scalar(
        "tensorfold:num_requests_running",
        "tensorfold:requests_running",
        "vllm:num_requests_running",
    )
    if running is None and live.get("connections") is not None:
        running = float(live["connections"])

    kv_raw = _first_scalar(
        "tensorfold:kv_cache_usage_perc",
        "tensorfold:kv_cache_usage_ratio",
        "vllm:kv_cache_usage_perc",
        "vllm:gpu_cache_usage_perc",
    )
    kv_pct = (kv_raw * 100.0 if kv_raw <= 1.0 else kv_raw) if kv_raw is not None else 0.0

    preemptions = _first_scalar("tensorfold:preemptions_total", "vllm:num_preemptions_total") or 0.0
    evictions = _first_scalar(
        "tensorfold:kv_cache_evictions_total",
        "vllm:kv_cache_evictions_total",
        "vllm:num_requests_swapped",
    ) or 0.0
    errors = _first_scalar("tensorfold:client_disconnections_total", "vllm:request_errors_total") or 0.0
    total_reqs = _first_scalar(
        "tensorfold:e2e_request_latency_seconds_count",
        "tensorfold:request_latency_seconds_count",
        "vllm:request_success_total",
        "vllm:e2e_request_latency_seconds_count",
    ) or 0.0
    e2e_sum = _first_scalar(
        "tensorfold:e2e_request_latency_seconds_sum",
        "tensorfold:request_latency_seconds_sum",
        "vllm:e2e_request_latency_seconds_sum",
    ) or 0.0
    mean_e2e_s = (e2e_sum / total_reqs) if total_reqs > 0.0 else 0.0
    error_rate = (errors / total_reqs * 100.0) if total_reqs > 0.0 else 0.0

    mem_bytes = _first_scalar("tensorfold:device_memory_bytes")
    if mem_bytes is None and isinstance(health, dict):
        mem_dict = health.get("memory")
        if isinstance(mem_dict, dict) and mem_dict.get("active"):
            mem_bytes = float(mem_dict["active"])
    device_mem_gb = (mem_bytes / float(1024**3)) if mem_bytes else 0.0

    model = ""
    if isinstance(health, dict):
        model = str(health.get("model") or "")
        if not model:
            ids = health.get("model_ids")
            if isinstance(ids, list) and ids:
                model = str(ids[0] or "")

    # Convert cumulative Prometheus buckets into real differential per-bucket counts `(le_ms, count)`.
    ttft_buckets_ms: list[tuple[float, float]] = []
    if ttft_buckets:
        prev_c = 0.0
        for le_s, cum_c in sorted(ttft_buckets, key=lambda pair: pair[0]):
            if le_s == float("inf"):
                continue
            delta_c = max(0.0, cum_c - prev_c)
            ttft_buckets_ms.append((round(le_s * 1000.0, 1), delta_c))
            prev_c = cum_c

    return {
        "ttft_p50_ms": round(p50_s * 1000.0, 1) if p50_s is not None else 0.0,
        "ttft_p95_ms": round(p95_s * 1000.0, 1) if p95_s is not None else 0.0,
        "ttft_p99_ms": round(p99_s * 1000.0, 1) if p99_s is not None else 0.0,
        "ttft_sum_s": float(ttft_sum or 0.0),
        "ttft_count": float(ttft_cnt or 0.0),
        "ttft_buckets_ms": tuple(ttft_buckets_ms),
        "itl_ms": itl_ms,
        "queue_depth": int(round(waiting or 0.0)),
        "running_requests": int(round(running or 0.0)),
        "kv_cache_pct": max(0.0, min(100.0, kv_pct)),
        "preemptions": int(round(preemptions)),
        "evictions": int(round(evictions)),
        "errors": int(round(errors)),
        "error_rate": round(error_rate, 2),
        "total_requests": total_reqs,
        "mean_e2e_s": mean_e2e_s,
        "device_mem_gb": round(device_mem_gb, 2),
        "decode_tps": decode_tps,
        "model": model,
    }


def _api_root(api_url: str) -> str:
    root = api_url.rstrip("/")
    return root[:-3] if root.endswith("/v1") else root


_HTTP_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_get(url: str, timeout: float = 0.5) -> str | None:
    try:
        with _HTTP_OPENER.open(url, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - unreachable cluster node must never disturb the UI
        return None


def _tensor_toml_candidates() -> list[Path]:
    """Candidate paths for `tanukura-tensor/tensor.toml` without importing `tanukura_tensor`."""
    candidates: list[Path] = []
    explicit = (os.environ.get("TANUKURA_TENSOR_CONFIG") or "").strip()
    if explicit:
        candidates.append(Path(explicit))
    # Sibling repo checkout next to `tanukura-bento-suite` (`.../TANUKURA/tanukura-tensor/tensor.toml`).
    here = Path(__file__).resolve()
    for parent in here.parents:
        sibling = parent / "tanukura-tensor" / "tensor.toml"
        if sibling.is_file():
            candidates.append(sibling)
            break
    home = Path.home()
    candidates.extend(
        (
            home / ".config" / "tanukura-tensor" / "tensor.toml",
            home / ".code_puppy" / "tanukura" / "tensor.toml",
            Path.cwd() / "tensor.toml",
        )
    )
    return candidates


def _discover_tensor_config_targets() -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Read `tanukura-tensor`'s configured Spark targets & API URLs via stdlib `tomllib` (zero SSH)."""
    import tomllib

    targets_meta: dict[str, dict[str, Any]] = {}
    apis: dict[str, str] = {}

    for path in _tensor_toml_candidates():
        if not path.is_file():
            continue
        try:
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        raw_targets = raw.get("targets")
        if not isinstance(raw_targets, dict) or not raw_targets:
            continue
        for name, entry in raw_targets.items():
            if not isinstance(entry, dict):
                continue
            kind = str(entry.get("kind") or "")
            api = str(entry.get("api") or "")
            members = [str(m) for m in (entry.get("members") or ()) if m]
            mem_gb = float(entry.get("mem_total_gb") or entry.get("vram_total_gb") or 0.0)
            targets_meta[str(name)] = {
                "kind": kind,
                "api": api,
                "members": members,
                "mem_total_gb": mem_gb,
            }
            if api and kind != "lmstudio":
                apis[str(name)] = api
        if targets_meta:
            return targets_meta, apis

    try:
        from tanukura_tensor import config as tt_config

        settings = tt_config.load_settings()
    except Exception:  # noqa: BLE001 - tanukura-tensor may not be installed in this venv
        return targets_meta, apis
    for name, target in (getattr(settings, "targets", None) or {}).items():
        kind = str(getattr(target, "kind", "") or "")
        api = str(getattr(target, "api", "") or "")
        members = list(getattr(target, "members", None) or ())
        targets_meta[name] = {
            "kind": kind,
            "api": api,
            "members": members,
            "mem_total_gb": float(getattr(target, "mem_total_gb", 0.0) or 0.0),
        }
        if api and kind != "lmstudio":
            apis[name] = api
    return targets_meta, apis


class ClusterEnginePoller:
    """Background daemon polling Spark/vLLM/TensorFold `/metrics` + `/health` off the UI thread.

    Scrapes live endpoints concurrently every 0.5s and backs off unreachable standby/worker APIs
    (such as a TP2 rank-1 node not serving HTTP) for 15s so live nodes never stall behind timeouts.
    """

    _DEAD_BACKOFF_S: float = 15.0
    _RPS_WINDOW_S: float = 10.0

    def __init__(self, *, interval: float = 0.5) -> None:
        self._interval = max(0.2, float(interval))
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._by_api: dict[str, dict[str, Any]] = {}
        self._req_history: dict[str, deque[tuple[float, float]]] = {}
        self._ttft_prev: dict[str, tuple[float, float]] = {}  # (sum_s, count)
        self._ttft_last_ms: dict[str, float] = {}
        self._itl_history: dict[str, deque[float]] = {}
        self._retry_after: dict[str, float] = {}
        self._config_targets: dict[str, dict[str, Any]] = {}
        self._extra_apis: set[str] = set()

    @staticmethod
    def _enabled() -> bool:
        val = (os.environ.get("TANUKURA_TENSOR_STATUS_URL") or "").strip().lower()
        return val not in ("off", "0", "false", "none")

    def start(self) -> None:
        if not self._enabled() or self._thread is not None:
            return
        self._config_targets, _ = _discover_tensor_config_targets()
        self._thread = threading.Thread(target=self._loop, name="tanukura-engine-metrics", daemon=True)
        self._thread.start()

    def register_api(self, api_url: str) -> None:
        if api_url:
            with self._lock:
                self._extra_apis.add(api_url)
                self._retry_after.pop(api_url, None)

    def metrics_by_api(self) -> dict[str, dict[str, Any]]:
        self.start()
        with self._lock:
            return {k: dict(v) for k, v in self._by_api.items()}

    def config_targets(self) -> dict[str, dict[str, Any]]:
        self.start()
        with self._lock:
            return dict(self._config_targets)

    def _scrape_one(self, api: str) -> None:
        root = _api_root(api)
        metrics_txt = _http_get(root + "/metrics", timeout=0.5)
        # Skip `/health` if `/metrics` already timed out on a dead/standby host — avoids doubling the stall.
        health_txt = _http_get(root + "/health", timeout=0.4) if metrics_txt is not None else None
        health_obj: dict[str, Any] | None = None
        if health_txt:
            try:
                parsed_h = json.loads(health_txt)
                if isinstance(parsed_h, dict):
                    health_obj = parsed_h
            except ValueError:
                pass
        now = time.monotonic()
        if not metrics_txt and not health_obj:
            with self._lock:
                self._retry_after[api] = now + self._DEAD_BACKOFF_S
            return

        parsed = parse_prometheus_engine(metrics_txt or "", health_obj)
        with self._lock:
            self._retry_after.pop(api, None)
            # Snappy 10-second sliding-window RPS from cumulative request counter deltas.
            hist = self._req_history.setdefault(api, deque(maxlen=64))
            total_reqs = float(parsed.get("total_requests") or 0.0)
            hist.append((now, total_reqs))
            while len(hist) > 2 and (now - hist[0][0]) > self._RPS_WINDOW_S:
                hist.popleft()
            rps = 0.0
            if len(hist) >= 2:
                dt = hist[-1][0] - hist[0][0]
                d_req = hist[-1][1] - hist[0][1]
                if dt > 0.15 and d_req > 0.0:
                    rps = d_req / dt
            if rps <= 0.0 and parsed.get("running_requests", 0) > 0:
                mean_e2e = float(parsed.get("mean_e2e_s") or 0.0)
                rps = (parsed["running_requests"] / mean_e2e) if mean_e2e > 0.1 else float(parsed["running_requests"])
            parsed["rps"] = round(rps, 2)

            # Live most-recent request TTFT whenever cumulative `_count` advances.
            ttft_sum_s = float(parsed.get("ttft_sum_s") or 0.0)
            ttft_cnt = float(parsed.get("ttft_count") or 0.0)
            prev_ttft = self._ttft_prev.get(api)
            if prev_ttft is not None and ttft_cnt > prev_ttft[1] and ttft_sum_s >= prev_ttft[0]:
                d_cnt = ttft_cnt - prev_ttft[1]
                d_sum = ttft_sum_s - prev_ttft[0]
                self._ttft_last_ms[api] = round((d_sum / d_cnt) * 1000.0, 1)
            self._ttft_prev[api] = (ttft_sum_s, ttft_cnt)
            parsed["ttft_last_ms"] = self._ttft_last_ms.get(api, 0.0)

            itl_buf = self._itl_history.setdefault(api, deque(maxlen=24))
            if parsed.get("itl_ms", 0.0) > 0.0:
                itl_buf.append(float(parsed["itl_ms"]))
            parsed["itl_samples_ms"] = tuple(itl_buf)
            # Publish immediately as soon as this endpoint responds (never wait on slow peers).
            self._by_api[api] = parsed

    def refresh_once(self) -> dict[str, dict[str, Any]]:
        """Scrape all due `/metrics` + `/health` endpoints concurrently (safe for direct test/preview calls)."""
        if not self._config_targets:
            self._config_targets, _ = _discover_tensor_config_targets()
        now = time.monotonic()
        with self._lock:
            urls = {
                meta["api"]
                for meta in self._config_targets.values()
                if meta.get("api") and meta.get("kind") != "lmstudio"
            } | set(self._extra_apis)
            due = [api for api in sorted(urls) if now >= self._retry_after.get(api, 0.0)]

        if len(due) == 1:
            self._scrape_one(due[0])
        elif len(due) > 1:
            workers: list[threading.Thread] = []
            for api in due[:4]:
                t = threading.Thread(target=self._scrape_one, args=(api,), name="tanukura-scrape", daemon=True)
                t.start()
                workers.append(t)
            for t in workers:
                t.join(timeout=1.0)

        with self._lock:
            return {k: dict(v) for k, v in self._by_api.items()}

    def stop(self) -> None:
        """Ask the poller loop to exit promptly so interpreter shutdown never stalls."""
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.5)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.refresh_once()
            except Exception:  # noqa: BLE001 - background metrics must never crash
                pass
            self._stop.wait(self._interval)


def stop_telemetry() -> None:
    """Gracefully stop background telemetry pollers (`DevicePoller` & `ClusterEnginePoller`)."""
    for key in ("devices", "cluster_engine"):
        poller = _STATE.get(key)
        _STATE[key] = None
        if poller is not None and hasattr(poller, "stop"):
            try:
                poller.stop()
            except Exception:  # noqa: BLE001 - shutdown cleanup must never raise
                pass


def _cluster_engine_poller() -> ClusterEnginePoller:
    poller = _STATE.get("cluster_engine")
    if poller is None:
        poller = _STATE["cluster_engine"] = ClusterEnginePoller()
    return poller


def cluster_devices_from_snapshot(
    snap: dict[str, Any] | None,
    *,
    engine_metrics: dict[str, dict[str, Any]] | None = None,
) -> tuple[ComputeDevice, ...]:
    """Turn a `TensorFeed` status snapshot (+ live Prometheus `/metrics`) into per-node `ComputeDevice` entries.

    Reads only already-cached snapshots (zero network I/O). Each remote Spark/GB10 node gets its
    VRAM usage, `gpu_util`, `power_w`, temperature, served model, TP group/rank, AND full Latency &
    Queue metrics (TTFT p50/p95/p99, ITL, RPS, queue depth, running requests, KV cache %,
    evictions, preemptions, errors).
    """
    if not isinstance(snap, dict):
        return ()
    from tanukura_bento.code_puppy.tensor_feed import normalize

    norm = normalize(snap) or {}
    targets = norm.get("targets") or {}
    if not isinstance(targets, dict):
        return ()

    tp_labels = {
        tid: str(entry.get("label") or tid)
        for tid, entry in targets.items()
        if isinstance(entry, dict) and entry.get("kind") == "node-tp"
    }
    history = norm.get("history") or {}
    prom_map = engine_metrics or {}

    def _itl_from_tps(values: Any) -> tuple[float, ...]:
        if not isinstance(values, (list, tuple)):
            return ()
        out: list[float] = []
        for raw in values[-24:]:
            try:
                tps = float(raw)
            except (TypeError, ValueError):
                continue
            if tps > 0.0:
                out.append(round(1000.0 / tps, 1))
        return tuple(out)

    # Track which APIs have already had their group-level Latency & Queue counters attached so
    # TP rank 0 carries the shared engine counters without double-counting queue/evictions/preemptions.
    attached_api: set[str] = set()

    devices: list[ComputeDevice] = []
    for tid, entry in sorted(targets.items()):
        if not isinstance(entry, dict) or entry.get("kind") != "node":
            continue
        reading = (entry.get("node") or {}).get("reading") or {}
        if not isinstance(reading, dict):
            reading = {}
        total_gb = float(reading.get("mem_total_gb") or 0.0)
        avail_gb = reading.get("mem_avail_gb")
        if total_gb > 0 and avail_gb is not None:
            used_gb = max(0.0, total_gb - float(avail_gb))
        else:
            used_gb = max(0.0, float(reading.get("mem_used_gb") or 0.0))
        sm_pct = float(reading.get("gpu_util") or reading.get("gpu_util_pct") or reading.get("sm_pct") or 0.0)
        power_w = float(reading.get("power_w") or 0.0)
        temp_raw = reading.get("temp_c")
        temp_c = float(temp_raw) if isinstance(temp_raw, (int, float)) and not isinstance(temp_raw, bool) else None

        role = str(entry.get("role") or "")
        group = ""
        tp_rank = ""
        group_id = ""
        if " rank " in role:
            group_id, rank_num = role.rsplit(" rank ", 1)
            group_id = group_id.strip()
            group = tp_labels.get(group_id, group_id)
            tp_rank = f"r{rank_num.strip()}"

        grp_entry = targets.get(group_id) if group_id and isinstance(targets.get(group_id), dict) else {}
        api_url = str(entry.get("api") or grp_entry.get("api") or "")
        prom = prom_map.get(api_url) or {}
        eng = entry.get("engine") or grp_entry.get("engine") or {}
        if not isinstance(eng, dict):
            eng = {}

        dep = entry.get("deployment") or grp_entry.get("deployment") or {}
        models_list = entry.get("models") or grp_entry.get("models") or []
        model_name = str(
            (dep.get("served_name") if isinstance(dep, dict) else "")
            or (models_list[0] if isinstance(models_list, list) and models_list else "")
            or prom.get("model")
            or ""
        )

        # Fallback VRAM if SSH reading hasn't arrived yet but TensorFold reported device_memory_bytes.
        if used_gb <= 0.0 and prom.get("device_mem_gb"):
            used_gb = float(prom["device_mem_gb"])
            if total_gb <= 0.0:
                total_gb = 128.0

        # Derive ITL (ms/token) from live decode tok/s, serving history, or Prometheus TPOT.
        decode_tps = entry.get("decode")
        if decode_tps is None and grp_entry:
            decode_tps = grp_entry.get("decode")
        hist_entry = history.get(tid) or (history.get(group_id) if group_id else None) or {}
        itl_samples = _itl_from_tps(hist_entry.get("decode") if isinstance(hist_entry, dict) else None)
        if not itl_samples and prom.get("itl_samples_ms"):
            itl_samples = tuple(prom["itl_samples_ms"])
        itl_ms = 0.0
        if isinstance(decode_tps, (int, float)) and not isinstance(decode_tps, bool) and float(decode_tps) > 0.0:
            itl_ms = round(1000.0 / float(decode_tps), 1)
        elif prom.get("itl_ms"):
            itl_ms = float(prom["itl_ms"])
        elif itl_samples:
            itl_ms = itl_samples[-1]

        # Attach shared engine counters once per API (rank 0 in a TP group) to avoid double-summing.
        primary_for_api = not api_url or (api_url not in attached_api)
        if api_url and primary_for_api:
            attached_api.add(api_url)

        kv_raw = eng.get("kv_usage")
        kv_pct = float(prom.get("kv_cache_pct") or 0.0)
        if kv_pct <= 0.0 and isinstance(kv_raw, (int, float)) and not isinstance(kv_raw, bool):
            kv_pct = float(kv_raw) * 100.0 if float(kv_raw) <= 1.0 else float(kv_raw)

        waiting = int(prom.get("queue_depth") or 0) if primary_for_api else 0
        if primary_for_api and waiting <= 0 and isinstance(eng.get("waiting"), (int, float)):
            waiting = int(eng["waiting"])
        running = int(prom.get("running_requests") or 0) if primary_for_api else 0
        if primary_for_api and running <= 0 and isinstance(eng.get("running"), (int, float)):
            running = int(eng["running"])

        devices.append(
            ComputeDevice(
                name=str(entry.get("label") or tid),
                vram_used_gb=used_gb,
                vram_total_gb=total_gb,
                sm_pct=sm_pct,
                power_w=power_w,
                temp_c=temp_c,
                remote=True,
                rps=float(prom.get("rps") or 0.0) if primary_for_api else 0.0,
                ttft_ms=float(prom.get("ttft_p50_ms") or 0.0) if primary_for_api else 0.0,
                ttft_p95_ms=float(prom.get("ttft_p95_ms") or 0.0) if primary_for_api else 0.0,
                ttft_p99_ms=float(prom.get("ttft_p99_ms") or 0.0) if primary_for_api else 0.0,
                ttft_last_ms=float(prom.get("ttft_last_ms") or 0.0) if primary_for_api else 0.0,
                ttft_buckets=tuple(prom.get("ttft_buckets_ms") or ()) if primary_for_api else (),
                inter_token_ms=itl_ms,
                queue_depth=waiting,
                running_requests=running,
                kv_cache_pct=kv_pct,
                evictions=int(prom.get("evictions") or 0) if primary_for_api else 0,
                preemptions=int(prom.get("preemptions") or 0) if primary_for_api else 0,
                errors=int(prom.get("errors") or 0) if primary_for_api else 0,
                itl_samples_ms=itl_samples if primary_for_api else (),
                group=group,
                tp_rank=tp_rank,
                model=model_name,
            )
        )
    return tuple(devices)


def _fallback_cluster_devices(poller: ClusterEnginePoller) -> tuple[ComputeDevice, ...]:
    """Synthesize Spark/TP devices directly from live `/metrics` + `tanukura-tensor` config
    when `serve-status` hasn't produced a snapshot yet, so Sparks always show up on Compute."""
    prom_map = poller.metrics_by_api()
    cfg = poller.config_targets()
    if not prom_map or not cfg:
        return ()

    # Map node -> (tp_group_name, rank_index) for any configured node-tp whose API is live.
    tp_member_map: dict[str, tuple[str, int, str]] = {}
    for tid, meta in cfg.items():
        if meta.get("kind") == "node-tp" and meta.get("api") in prom_map:
            members = meta.get("members") or []
            grp_label = tid.upper().replace("-", " ")
            for rank_idx, member_id in enumerate(members):
                tp_member_map[member_id] = (grp_label, rank_idx, str(meta["api"]))

    devices: list[ComputeDevice] = []
    attached_api: set[str] = set()
    for tid, meta in sorted(cfg.items()):
        if meta.get("kind") != "node":
            continue
        group = ""
        tp_rank = ""
        api_url = str(meta.get("api") or "")
        if tid in tp_member_map:
            group, rank_idx, grp_api = tp_member_map[tid]
            tp_rank = f"r{rank_idx}"
            api_url = grp_api
        prom = prom_map.get(api_url)
        if not prom:
            continue
        primary = api_url not in attached_api
        attached_api.add(api_url)
        total_gb = float(meta.get("mem_total_gb") or 128.0)
        used_gb = float(prom.get("device_mem_gb") or 0.0)
        devices.append(
            ComputeDevice(
                name=tid,
                vram_used_gb=used_gb,
                vram_total_gb=total_gb,
                remote=True,
                rps=float(prom.get("rps") or 0.0) if primary else 0.0,
                ttft_ms=float(prom.get("ttft_p50_ms") or 0.0) if primary else 0.0,
                ttft_p95_ms=float(prom.get("ttft_p95_ms") or 0.0) if primary else 0.0,
                ttft_p99_ms=float(prom.get("ttft_p99_ms") or 0.0) if primary else 0.0,
                ttft_last_ms=float(prom.get("ttft_last_ms") or 0.0) if primary else 0.0,
                ttft_buckets=tuple(prom.get("ttft_buckets_ms") or ()) if primary else (),
                inter_token_ms=float(prom.get("itl_ms") or 0.0),
                queue_depth=int(prom.get("queue_depth") or 0) if primary else 0,
                running_requests=int(prom.get("running_requests") or 0) if primary else 0,
                kv_cache_pct=float(prom.get("kv_cache_pct") or 0.0),
                evictions=int(prom.get("evictions") or 0) if primary else 0,
                preemptions=int(prom.get("preemptions") or 0) if primary else 0,
                errors=int(prom.get("errors") or 0) if primary else 0,
                itl_samples_ms=tuple(prom.get("itl_samples_ms") or ()) if primary else (),
                group=group,
                tp_rank=tp_rank,
                model=str(prom.get("model") or ""),
            )
        )
    return tuple(devices)


def _cluster_device_samples() -> tuple[ComputeDevice, ...]:
    """Latest remote Spark/GB10 devices fused from `TensorFeed` + live Prometheus `/metrics`."""
    try:
        poller = _cluster_engine_poller()
        if not poller._enabled():
            return ()
        snap = None
        try:
            from tanukura_bento.code_puppy.bento_editor import current_tensor_panel

            panel = current_tensor_panel()
            if panel is not None:
                snap = panel.feed.latest()
        except Exception:  # noqa: BLE001
            snap = None

        if isinstance(snap, dict):
            for entry in (snap.get("targets") or {}).values():
                if isinstance(entry, dict) and entry.get("kind") != "lmstudio" and entry.get("api"):
                    poller.register_api(str(entry["api"]))
            devices = cluster_devices_from_snapshot(snap, engine_metrics=poller.metrics_by_api())
            if devices:
                return devices
        return _fallback_cluster_devices(poller)
    except Exception:  # noqa: BLE001 - remote telemetry must never break local compute
        return ()


class UsageLedger:
    """Per-day token totals, so the year strip has a month-one baseline instead of a blank row.

    A turn's counters are per-turn, not cumulative, so a turn is banked when the next one starts
    (`add`), the one moment its numbers are final and the new ones are not yet moving. The file is
    one small JSON object of `{"days": {"YYYY-MM-DD": tokens}}`; a missing or unreadable file
    reads as empty, because a drawer with no year strip beats a prompt that will not open.
    """

    def __init__(self, path: Path | None = None, clock: Callable[[], date] = date.today) -> None:
        self._path = Path(path) if path is not None else _usage_path()
        self._clock = clock
        self._days = self._load()

    def add(self, tokens: int) -> None:
        """Bank `tokens` against today, ignoring a count that is not positive."""
        count = int(tokens)
        if count <= 0:
            return
        day = self._clock().isoformat()
        self._days[day] = self._days.get(day, 0) + count
        self._save()

    def tokens_today(self) -> int:
        return self._days.get(self._clock().isoformat(), 0)

    def tokens_by_month(self) -> tuple[int, ...]:
        """Twelve totals for the current year, January first — the year strip's whole input."""
        months = [0] * 12
        for day, tokens in self._days.items():
            try:
                parsed = date.fromisoformat(day)
            except ValueError:
                continue
            if parsed.year == self._clock().year:
                months[parsed.month - 1] += int(tokens)
        return tuple(months)

    def _load(self) -> dict[str, int]:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        days = raw.get("days") if isinstance(raw, dict) else None
        if not isinstance(days, dict):
            return {}
        loaded: dict[str, int] = {}
        for day, tokens in days.items():
            try:
                loaded[str(day)] = max(0, int(tokens))
            except (TypeError, ValueError):
                continue
        return loaded

    def _save(self) -> None:
        """Write the ledger through the atomic storage path; a read-only home must not stop the drawer."""
        try:
            atomic_write_text(self._path, json.dumps({"days": self._days}, sort_keys=True))
        except OSError:
            pass


def _usage_path() -> Path:
    """`<code_puppy state>/tanukura/usage.json` — mutable state, kept out of the config home."""
    return get_puppy_runtime_state_dir() / "tanukura" / "usage.json"


def _cart_perf_path() -> Path:
    """`<code_puppy state>/tanukura/cart_perf_ledger.json` — persistent all-time cart throughput avg."""
    return get_puppy_runtime_state_dir() / "tanukura" / "cart_perf_ledger.json"


class CartThroughputLedger:
    """Persistent all-time cart throughput averages across restarts & cartridges until explicitly reset."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = Path(path) if path is not None else _cart_perf_path()
        self._lock = threading.Lock()
        self._data: dict[str, Any] = self._load()

    @staticmethod
    def _empty() -> dict[str, Any]:
        return {
            "turns": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "prefill_s": 0.0,
            "decode_s": 0.0,
            "elapsed_s": 0.0,
            "bridge_last_turns": 0,
            "bridge_last_in": 0,
            "bridge_last_out": 0,
            "bridge_last_prefill_s": 0.0,
            "bridge_last_decode_s": 0.0,
            "bridge_last_elapsed_s": 0.0,
        }

    def _load(self) -> dict[str, Any]:
        base = self._empty()
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return base
        if not isinstance(raw, dict):
            return base
        for k, default in base.items():
            val = raw.get(k, default)
            try:
                base[k] = max(0, int(val)) if isinstance(default, int) else max(0.0, float(val))
            except (TypeError, ValueError):
                pass
        return base

    def _save_locked(self) -> None:
        try:
            atomic_write_text(self._path, json.dumps(self._data, sort_keys=True))
        except OSError:
            pass

    def record_direct_turn(
        self,
        *,
        prompt_tokens: int,
        completion_tokens: int,
        elapsed_s: float,
        ttft_s: float = 0.0,
    ) -> None:
        """Record one completed non-bridge turn (e.g. direct Sparks TP2) into the all-time ledger."""
        p_tok = max(0, int(prompt_tokens))
        c_tok = max(0, int(completion_tokens))
        dt = max(0.0, float(elapsed_s))
        if (p_tok <= 0 and c_tok <= 0) or dt <= 0.0:
            return
        pre_s = max(0.0, min(dt, float(ttft_s)))
        dec_s = max(0.0, dt - pre_s)
        if dec_s <= 0.0 and c_tok > 0:
            dec_s = dt
        with self._lock:
            self._data["turns"] = int(self._data["turns"]) + 1
            self._data["prompt_tokens"] = int(self._data["prompt_tokens"]) + p_tok
            self._data["completion_tokens"] = int(self._data["completion_tokens"]) + c_tok
            self._data["prefill_s"] = round(float(self._data["prefill_s"]) + pre_s, 4)
            self._data["decode_s"] = round(float(self._data["decode_s"]) + dec_s, 4)
            self._data["elapsed_s"] = round(float(self._data["elapsed_s"]) + dt, 4)
            self._save_locked()

    def sync_bridge_perf(self, perf: Mapping[str, Any]) -> None:
        """Absorb any newly completed turns from `tanukura-tensor` bridge `perf` without double-counting."""
        if not isinstance(perf, Mapping):
            return
        sp = perf.get("sparks") if isinstance(perf.get("sparks"), Mapping) else {}
        lc = perf.get("local") if isinstance(perf.get("local"), Mapping) else {}
        ov = perf.get("overall") if isinstance(perf.get("overall"), Mapping) else {}
        b_turns = int(ov.get("turns") or (int(sp.get("turns") or 0) + int(lc.get("turns") or 0)))
        if b_turns <= 0:
            with self._lock:
                if int(self._data["bridge_last_turns"]) != 0:
                    self._data["bridge_last_turns"] = 0
                    self._data["bridge_last_in"] = 0
                    self._data["bridge_last_out"] = 0
                    self._data["bridge_last_prefill_s"] = 0.0
                    self._data["bridge_last_decode_s"] = 0.0
                    self._data["bridge_last_elapsed_s"] = 0.0
                    self._save_locked()
            return
        b_in = int(ov.get("prompt_tokens") or (int(sp.get("prompt_tokens") or 0) + int(lc.get("prompt_tokens") or 0)))
        b_out = int(
            ov.get("completion_tokens") or (int(sp.get("completion_tokens") or 0) + int(lc.get("completion_tokens") or 0))
        )
        b_pre_s = float(sp.get("prefill_s") or 0.0) + float(lc.get("prefill_s") or 0.0)
        b_dec_s = float(sp.get("decode_s") or 0.0) + float(lc.get("decode_s") or 0.0)
        b_el_s = float(ov.get("elapsed_s") or (float(sp.get("elapsed_s") or 0.0) + float(lc.get("elapsed_s") or 0.0)))
        if b_el_s <= 0.0:
            b_el_s = b_pre_s + b_dec_s
        if b_dec_s <= 0.0 and b_out > 0 and b_el_s > 0.0:
            b_dec_s = max(0.0, b_el_s - b_pre_s) or b_el_s

        with self._lock:
            prev_t = int(self._data["bridge_last_turns"])
            if b_turns == prev_t:
                return
            if b_turns < prev_t:
                # Bridge restarted/reset externally; add full new counters without erasing prior all-time history.
                d_t, d_in, d_out, d_pre, d_dec, d_el = b_turns, b_in, b_out, b_pre_s, b_dec_s, b_el_s
            else:
                d_t = b_turns - prev_t
                d_in = max(0, b_in - int(self._data["bridge_last_in"]))
                d_out = max(0, b_out - int(self._data["bridge_last_out"]))
                d_pre = max(0.0, b_pre_s - float(self._data["bridge_last_prefill_s"]))
                d_dec = max(0.0, b_dec_s - float(self._data["bridge_last_decode_s"]))
                d_el = max(0.0, b_el_s - float(self._data["bridge_last_elapsed_s"]))
            self._data["turns"] = int(self._data["turns"]) + d_t
            self._data["prompt_tokens"] = int(self._data["prompt_tokens"]) + d_in
            self._data["completion_tokens"] = int(self._data["completion_tokens"]) + d_out
            self._data["prefill_s"] = round(float(self._data["prefill_s"]) + d_pre, 4)
            self._data["decode_s"] = round(float(self._data["decode_s"]) + d_dec, 4)
            self._data["elapsed_s"] = round(float(self._data["elapsed_s"]) + d_el, 4)
            self._data["bridge_last_turns"] = b_turns
            self._data["bridge_last_in"] = b_in
            self._data["bridge_last_out"] = b_out
            self._data["bridge_last_prefill_s"] = round(b_pre_s, 4)
            self._data["bridge_last_decode_s"] = round(b_dec_s, 4)
            self._data["bridge_last_elapsed_s"] = round(b_el_s, 4)
            self._save_locked()

    def summary(self) -> dict[str, Any]:
        """Return computed all-time prefill/decode/e2e/tpot averages and cumulative token/turn totals."""
        with self._lock:
            t = int(self._data["turns"])
            p_tok = int(self._data["prompt_tokens"])
            c_tok = int(self._data["completion_tokens"])
            pre_s = float(self._data["prefill_s"])
            dec_s = float(self._data["decode_s"])
            el_s = float(self._data["elapsed_s"])
        pp_tps = round(p_tok / pre_s, 1) if (p_tok > 0 and pre_s > 0.0) else 0.0
        tg_tps = round(c_tok / dec_s, 1) if (c_tok > 0 and dec_s > 0.0) else 0.0
        e2e_tps = round((p_tok + c_tok) / el_s, 1) if ((p_tok + c_tok) > 0 and el_s > 0.0) else 0.0
        tpot_ms = round((dec_s * 1000.0) / c_tok, 1) if (c_tok > 0 and dec_s > 0.0) else 0.0
        return {
            "turns": t,
            "prompt_tokens": p_tok,
            "completion_tokens": c_tok,
            "prefill_tps": pp_tps,
            "decode_tps": tg_tps,
            "e2e_tps": e2e_tps,
            "overall_tps": tg_tps or e2e_tps,
            "tpot_ms": tpot_ms,
        }

    def reset(self) -> None:
        """Explicitly clear all-time cart throughput averages (invoked from TUI CONFIGURATIONS)."""
        with self._lock:
            self._data = self._empty()
            self._save_locked()


def cart_throughput_ledger() -> CartThroughputLedger:
    """Singleton persistent all-time CartThroughputLedger."""
    ledger = _STATE["cart_perf"]
    if ledger is None:
        ledger = _STATE["cart_perf"] = CartThroughputLedger()
    return ledger


def mark_prompt_sent() -> None:
    """Record an in-memory prompt timestamp so live TTFT & RPS react on the next streamed token."""
    now_m = time.monotonic()
    _STATE["turn_times"].append(now_m)
    _STATE["prompt_at"] = now_m
    _STATE["turn_started_at"] = now_m
    _STATE["turn_ttft_s"] = 0.0


def mark_turn_started() -> None:
    """Record an in-memory turn start timestamp for live RPS estimation."""
    now_m = time.monotonic()
    _STATE["turn_times"].append(now_m)
    if _STATE.get("turn_started_at") is None:
        _STATE["turn_started_at"] = now_m
        _STATE["turn_ttft_s"] = 0.0


def reset_live_status() -> None:
    """Drop stale per-turn status references when a fresh session begins."""
    _STATE["status"] = None
    _STATE["last_live"] = None
    _STATE["itl"].clear()
    _STATE["itl_last"] = None
    _STATE["prompt_at"] = None


def usage_ledger() -> UsageLedger:
    ledger = _STATE["ledger"]
    if ledger is None:
        ledger = _STATE["ledger"] = UsageLedger()
    return ledger


def install_status_telemetry() -> bool:
    """Record the `Status` pax hands each prompt, so the drawer can read the live counters.

    pax builds one `StatusLine` per turn around the session's `Status`, and that object is
    where the context figure, the live streamed-character count and the settled output
    tokens live. Wrapping its constructor is the one seam that keeps the numbers live
    without touching the turn; `False` means pax is absent or already wrapped.
    """
    try:
        from pydantic_ai_pax.ui.rendering import status as pax_status
    except Exception:  # noqa: BLE001 - Code Puppy's own runtime may be absent
        return False
    line = getattr(pax_status, "StatusLine", None)
    init = getattr(line, "__init__", None)
    if not callable(init) or getattr(init, "_tanukura_status", False):
        return False

    def recording_init(self: Any, *args: Any, **kwargs: Any) -> None:
        previous = _STATE["last_live"]
        init(self, *args, **kwargs)
        live = getattr(self, "status", None)
        if previous is not None and previous is not live:
            _bank_turn(previous)  # the old turn is final; the new one has not moved yet
        if live is not None and live is not previous:
            mark_turn_started()
        _STATE["last_live"] = live
        _STATE["status"] = weakref.ref(live) if live is not None else None

    recording_init._tanukura_status = True  # type: ignore[attr-defined]
    line.__init__ = recording_init
    return True


def _bank_turn(status: Any) -> None:
    """Bank a finished turn's tokens into usage & (for non-bridge models) the all-time cart avg ledger."""
    out_tok = _count(status, "output_tokens")
    usage_ledger().add(out_tok)
    in_tok = _count(status, "context_tokens")
    model_low = str(getattr(status, "model", "") or "").strip().lower()
    started = _STATE.get("turn_started_at")
    ttft_s = float(_STATE.get("turn_ttft_s") or 0.0)
    _STATE["turn_started_at"] = None
    _STATE["turn_ttft_s"] = 0.0
    # Bridge turns (`tanukura-tensor`) are absorbed with exact timing via `sync_bridge_perf`; direct turns bank here.
    if "tanukura-tensor" not in model_low and (out_tok > 0 or in_tok > 0):
        elapsed_s = max(0.05, time.monotonic() - float(started)) if isinstance(started, (int, float)) else 0.0
        if elapsed_s <= 0.0 and _STATE["itl"] and out_tok > 0:
            avg_itl_s = (sum(_STATE["itl"]) / len(_STATE["itl"])) / 1000.0
            elapsed_s = max(0.05, avg_itl_s * out_tok + ttft_s)
        if elapsed_s > 0.0:
            cart_throughput_ledger().record_direct_turn(
                prompt_tokens=in_tok,
                completion_tokens=out_tok,
                elapsed_s=elapsed_s,
                ttft_s=ttft_s,
            )


def _sample_stream_itl(status: Any) -> tuple[float, ...]:
    """Passively observe token-to-token intervals from live streaming counters on `status`."""
    buf: deque[float] = _STATE["itl"]
    if status is None:
        return tuple(buf)
    raw_samples = getattr(status, "itl_samples_ms", None)
    if isinstance(raw_samples, (list, tuple)) and raw_samples:
        return tuple(float(v) for v in raw_samples if isinstance(v, (int, float)) and float(v) > 0.0)
    tok_count = _count(status, "output_tokens") or (_count(status, "streamed_chars") // 4)
    now = time.monotonic()
    last = _STATE["itl_last"]
    sid = id(status)
    if last is not None and last[0] == sid and tok_count > last[1]:
        dt_ms = (now - last[2]) * 1000.0
        d_tok = tok_count - last[1]
        if 1.0 <= dt_ms <= 15_000.0 and d_tok > 0:
            per_tok = round(dt_ms / d_tok, 1)
            if 0.5 <= per_tok <= 5000.0:
                buf.append(per_tok)
    if last is None or last[0] != sid or tok_count != last[1]:
        _STATE["itl_last"] = (sid, tok_count, now)
    return tuple(buf)


def _sample_stream_ttft(status: Any) -> tuple[float, float, float]:
    """Observe real prompt→first-token TTFT (ms) from live streaming and return `(p50, p95, p99)`."""
    if status is not None and _STATE.get("prompt_at") is not None:
        tok_count = _count(status, "output_tokens") or _count(status, "streamed_chars")
        if tok_count > 0:
            dt_ms = (time.monotonic() - float(_STATE["prompt_at"])) * 1000.0
            _STATE["prompt_at"] = None
            if 5.0 <= dt_ms <= 300_000.0:
                _STATE["ttft_samples"].append(round(dt_ms, 1))
                _STATE["turn_ttft_s"] = dt_ms / 1000.0
    samples = sorted(_STATE["ttft_samples"])
    if not samples:
        return (0.0, 0.0, 0.0)
    n = len(samples)
    p50 = samples[min(n - 1, int(round(0.50 * (n - 1))))]
    p95 = samples[min(n - 1, int(round(0.95 * (n - 1))))]
    p99 = samples[min(n - 1, int(round(0.99 * (n - 1))))]
    return (p50, p95, p99)


def _recent_turn_rps() -> float:
    now = time.monotonic()
    times: deque[float] = _STATE["turn_times"]
    recent = [t for t in times if (now - t) <= 60.0]
    if not recent:
        return 0.0
    span = max(10.0, now - recent[0])
    return round(len(recent) / span, 2)


def reset_stream_metrics() -> None:
    """Clear per-session observed chat stream ITL, TTFT, and RPS buffers (preserves all-time ledger)."""
    _STATE["itl"].clear()
    _STATE["itl_last"] = None
    _STATE["prompt_at"] = None
    _STATE["turn_started_at"] = None
    _STATE["turn_ttft_s"] = 0.0
    _STATE["ttft_samples"].clear()
    _STATE["turn_times"].clear()


def reset_all_time_cart_avg() -> None:
    """Explicitly reset the persistent all-time Cart Throughput ledger, bridge perf, and stream buffers."""
    cart_throughput_ledger().reset()
    reset_stream_metrics()
    try:
        from tanukura_bento.code_puppy.cartridge_runtime import reset_bridge_perf

        reset_bridge_perf()
    except Exception:  # noqa: BLE001
        pass


def compute_reading() -> ComputeSample | None:
    """One reading for the drawer: the cards, the live turn counters, and the month ledger.

    `None` before the first turn and with no cards: the panel then shows its empty state rather
    than a wall of zeroes that look like measurements.
    """
    status = _live_status()
    local_devices = device_samples()
    cluster_devices = _cluster_device_samples()
    devices = (*local_devices, *cluster_devices)
    if status is None and not devices:
        return None
    focused = getattr(status, "subagent", None)
    if callable(focused):
        try:
            status = focused() or status
        except Exception:  # noqa: BLE001 - telemetry must never break the chat screen
            pass
    ledger = usage_ledger()
    cost = getattr(status, "cost", None)
    stream_itl = _sample_stream_itl(status)
    obs_p50, obs_p95, obs_p99 = _sample_stream_ttft(status)
    obs_last = float(_STATE["ttft_samples"][-1]) if _STATE["ttft_samples"] else 0.0
    obs_rps = _recent_turn_rps()

    active_model_raw = str(getattr(status, "model", "") or "").strip()
    active_model_low = active_model_raw.lower()
    active_cart_workflow = ""
    try:
        from tanukura_bento.code_puppy.bento_editor import _STATE as _ED_STATE

        frame = _ED_STATE.get("frame")
        tts_panel = getattr(frame, "tts", None)
        deck = getattr(tts_panel, "deck", None)
        inserted = getattr(deck, "inserted", None)
        if inserted is not None:
            active_cart_workflow = str(getattr(inserted, "workflow", "") or "").strip().lower()
    except Exception:  # noqa: BLE001
        active_cart_workflow = ""

    cluster_models = {d.model.strip().lower() for d in cluster_devices if d.model}
    is_bridge_model = "tanukura-tensor" in active_model_low
    is_direct_sparks = (
        not is_bridge_model
        and bool(cluster_devices)
        and (
            active_cart_workflow == "tp-cluster"
            or (bool(active_model_low) and any(cm in active_model_low or active_model_low.endswith(cm) for cm in cluster_models))
        )
    )

    # Attach live observed chat TTFT/last/RPS to the device actually serving the active model!
    if devices and (obs_p50 > 0.0 or obs_last > 0.0 or obs_rps > 0.0):
        target_idx = 0
        if is_direct_sparks:
            for idx, dev in enumerate(devices):
                if dev.group or dev.remote:
                    target_idx = idx
                    break
        target_dev = devices[target_idx]
        if target_dev.ttft_ms <= 0.0 or target_dev.ttft_last_ms <= 0.0 or target_dev.rps <= 0.0:
            from dataclasses import replace

            updated_dev = replace(
                target_dev,
                ttft_ms=target_dev.ttft_ms or obs_p50,
                ttft_p95_ms=target_dev.ttft_p95_ms or obs_p95,
                ttft_p99_ms=target_dev.ttft_p99_ms or obs_p99,
                ttft_last_ms=target_dev.ttft_last_ms or obs_last,
                rps=target_dev.rps or obs_rps,
            )
            devices = (*devices[:target_idx], updated_dev, *devices[target_idx + 1 :])

    # Pull live engine error_rate and per-VRAM / TP / Cart tok/s from ClusterEnginePoller + bridge perf.
    error_rate = 0.0
    poller = _STATE.get("cluster_engine")
    if poller is not None:
        prom_vals = poller.metrics_by_api().values()
        error_rate = max((float(v.get("error_rate") or 0.0) for v in prom_vals), default=0.0)

    # Always absorb newly completed bridge turns into the persistent all-time cart ledger!
    bridge_perf_all: dict[str, Any] = {}
    try:
        from tanukura_bento.code_puppy.cartridge_runtime import read_bridge_perf

        bridge_perf_all = read_bridge_perf()
        if bridge_perf_all:
            cart_throughput_ledger().sync_bridge_perf(bridge_perf_all)
    except Exception:  # noqa: BLE001
        bridge_perf_all = {}

    perf: dict[str, Any] = {} if is_direct_sparks else bridge_perf_all

    sp_perf = perf.get("sparks") if isinstance(perf.get("sparks"), dict) else {}
    lc_perf = perf.get("local") if isinstance(perf.get("local"), dict) else {}
    ov_perf = perf.get("overall") if isinstance(perf.get("overall"), dict) else {}

    stream_live_tps = round(1000.0 / stream_itl[-1], 1) if stream_itl else 0.0
    stream_avg_tps = round(1000.0 / (sum(stream_itl) / len(stream_itl)), 1) if stream_itl else 0.0

    if is_direct_sparks:
        # Direct dual-GB10 Sparks (`tp-cluster`): do NOT credit live stream tok/s or stale bridge stats to RTX 5060 Ti!
        cart_local_tps = 0.0
        cart_local_avg_tps = 0.0
        cart_local_pp = 0.0
        cart_local_tg = 0.0
        cart_local_e2e = 0.0
        cart_local_tpot = 0.0
        cart_local_in = 0
        cart_local_out = 0
        cart_local_turns = 0

        prom_tp_live = max(
            ((round(1000.0 / d.inter_token_ms, 1) if d.inter_token_ms > 0.0 else 0.0) for d in cluster_devices),
            default=0.0,
        )
        cart_sparks_tg = stream_live_tps or prom_tp_live
        cart_sparks_tps = cart_sparks_tg
        cart_sparks_avg_tps = stream_avg_tps or cart_sparks_tg
        cart_sparks_pp = max((d.prefill_tps for d in cluster_devices), default=0.0)
        cart_sparks_e2e = 0.0
        cart_sparks_tpot = round(1000.0 / cart_sparks_tg, 1) if cart_sparks_tg > 0.0 else 0.0
        cart_sparks_in = _count(status, "context_tokens")
        cart_sparks_out = _count(status, "output_tokens")
        cart_sparks_turns = len(_STATE["turn_times"])

        cart_overall_tps = cart_sparks_avg_tps or cart_sparks_tps
        cart_overall_pp = cart_sparks_pp
        cart_overall_tg = cart_sparks_tg
        cart_overall_e2e = cart_sparks_tg
        cart_overall_tpot = cart_sparks_tpot
    else:
        cart_local_tps = float(lc_perf.get("decode_tps") or lc_perf.get("live_tps") or 0.0) or stream_live_tps
        cart_local_avg_tps = float(lc_perf.get("avg_decode_tps") or lc_perf.get("avg_tps") or 0.0) or stream_avg_tps
        cart_local_pp = float(lc_perf.get("avg_prefill_tps") or lc_perf.get("prefill_tps") or 0.0)
        cart_local_tg = float(lc_perf.get("decode_tps") or lc_perf.get("avg_decode_tps") or 0.0) or stream_live_tps
        cart_local_e2e = float(lc_perf.get("avg_e2e_tps") or lc_perf.get("e2e_tps") or 0.0)
        cart_local_tpot = float(lc_perf.get("avg_tpot_ms") or lc_perf.get("tpot_ms") or 0.0)
        cart_local_in = int(lc_perf.get("prompt_tokens") or 0)
        cart_local_out = int(lc_perf.get("completion_tokens") or 0)

        # Prefer true decode (`tg`) tok/s for Sparks TP2 headline/avg metrics rather than prefill-inflated `e2e`.
        cart_sparks_tg = float(sp_perf.get("decode_tps") or sp_perf.get("avg_decode_tps") or 0.0)
        cart_sparks_avg_tg = float(sp_perf.get("avg_decode_tps") or sp_perf.get("decode_tps") or 0.0)
        cart_sparks_tps = cart_sparks_tg or float(sp_perf.get("live_tps") or 0.0)
        cart_sparks_avg_tps = cart_sparks_avg_tg or float(sp_perf.get("avg_tps") or 0.0)
        cart_sparks_pp = float(sp_perf.get("avg_prefill_tps") or sp_perf.get("prefill_tps") or 0.0)
        cart_sparks_e2e = float(sp_perf.get("avg_e2e_tps") or sp_perf.get("e2e_tps") or 0.0)
        cart_sparks_tpot = float(sp_perf.get("avg_tpot_ms") or sp_perf.get("tpot_ms") or 0.0)
        cart_sparks_in = int(sp_perf.get("prompt_tokens") or 0)
        cart_sparks_out = int(sp_perf.get("completion_tokens") or 0)

        cart_overall_tg = float(ov_perf.get("decode_tps") or 0.0)
        cart_overall_tps = cart_overall_tg or float(ov_perf.get("overall_tps") or 0.0)
        cart_overall_pp = float(ov_perf.get("prefill_tps") or 0.0)
        cart_overall_e2e = float(ov_perf.get("e2e_tps") or cart_overall_tps)
        cart_overall_tpot = float(ov_perf.get("tpot_ms") or 0.0)
        cart_sparks_turns = int(sp_perf.get("turns") or 0)
        cart_local_turns = int(lc_perf.get("turns") or 0)

    # `★ cart avg` is always cumulative all-time (persisted across restarts & swaps until reset in TUI CONFIGURATIONS).
    all_time = cart_throughput_ledger().summary()
    cart_overall_turns = int(all_time.get("turns") or 0)
    cart_overall_in_tok = int(all_time.get("prompt_tokens") or 0)
    cart_overall_out_tok = int(all_time.get("completion_tokens") or 0)
    if cart_overall_turns > 0:
        cart_overall_pp = float(all_time.get("prefill_tps") or 0.0)
        cart_overall_tg = float(all_time.get("decode_tps") or 0.0)
        cart_overall_e2e = float(all_time.get("e2e_tps") or 0.0)
        cart_overall_tps = float(all_time.get("overall_tps") or 0.0)
        cart_overall_tpot = float(all_time.get("tpot_ms") or 0.0)

    # Enrich each ComputeDevice with its real live + average pp/tg tok/s (splitting TP pair by VRAM share).
    if devices:
        from dataclasses import replace

        tp_members = [d for d in devices if d.group]
        tp_vram_sum = sum(d.vram_used_gb for d in tp_members)
        n_tp = max(1, len(tp_members))
        prom_tp_tps = max(
            ((round(1000.0 / d.inter_token_ms, 1) if d.inter_token_ms > 0.0 else 0.0) for d in tp_members),
            default=0.0,
        )
        eff_tp_live = cart_sparks_tg or cart_sparks_tps or prom_tp_tps
        eff_tp_avg = cart_sparks_avg_tps or prom_tp_tps

        enriched: list[ComputeDevice] = []
        for dev in devices:
            if dev.group:
                share = (dev.vram_used_gb / tp_vram_sum) if tp_vram_sum > 0.0 else (1.0 / n_tp)
                d_tps = dev.tps or (round(eff_tp_live * share, 1) if eff_tp_live > 0.0 else 0.0)
                d_avg = dev.avg_tps or (round(eff_tp_avg * share, 1) if eff_tp_avg > 0.0 else 0.0)
                d_pp = dev.prefill_tps or (round(cart_sparks_pp * share, 1) if cart_sparks_pp > 0.0 else 0.0)
                d_tg = dev.decode_tps or (round((cart_sparks_tg or prom_tp_tps) * share, 1) if (cart_sparks_tg or prom_tp_tps) > 0.0 else 0.0)
                enriched.append(replace(dev, tps=d_tps, avg_tps=d_avg, prefill_tps=d_pp, decode_tps=d_tg))
            elif not dev.remote:
                d_tps = dev.tps or cart_local_tps
                d_avg = dev.avg_tps or cart_local_avg_tps
                enriched.append(
                    replace(
                        dev,
                        tps=d_tps,
                        avg_tps=d_avg,
                        prefill_tps=dev.prefill_tps or cart_local_pp,
                        decode_tps=dev.decode_tps or cart_local_tg,
                    )
                )
            else:
                d_tps = dev.tps or (round(1000.0 / dev.inter_token_ms, 1) if dev.inter_token_ms > 0.0 else 0.0)
                enriched.append(replace(dev, tps=d_tps, avg_tps=dev.avg_tps or d_tps, decode_tps=dev.decode_tps or d_tps))
        devices = tuple(enriched)

    disks: tuple[Any, ...] = ()
    ram_used_gb = 0.0
    ram_total_gb = 0.0
    try:
        from tanukura_bento.code_puppy.model_pipeline import probe_system_storage

        disks, ram_used_gb, ram_total_gb = probe_system_storage()
    except Exception:  # noqa: BLE001
        disks, ram_used_gb, ram_total_gb = (), 0.0, 0.0

    sandbox_active = 0
    sandbox_ready = False
    repo_map_cached = 0
    repo_map_rust = False
    oauth_connected = 0
    try:
        from tanukura_bento.code_puppy.repo_map import find_tanukura_map_binary
        from tanukura_bento.manifest import get_bento_home

        bhome = get_bento_home()
        sbx_dir = bhome / "sandbox"
        active_dir = sbx_dir / "active"
        if active_dir.is_dir():
            sandbox_active = sum(1 for _ in active_dir.glob("*.json"))
        sbx_pkg = Path(__file__).resolve().parents[4] / "tanukura-tools" / "tanukura-sandbox" / "Containerfile"
        sandbox_ready = (sbx_dir / "last_run.json").is_file() or sbx_pkg.is_file()
        idx_dir = bhome / "index"
        if idx_dir.is_dir():
            repo_map_cached = sum(1 for _ in idx_dir.glob("*.json"))
        repo_map_rust = find_tanukura_map_binary() is not None
    except Exception:  # noqa: BLE001
        pass
    try:
        from tanukura_bento.code_puppy.oauth_command import get_oauth_status

        oauth_doc = get_oauth_status()
        if oauth_doc.get("ok"):
            oauth_connected = int(oauth_doc.get("count") or 0)
    except Exception:  # noqa: BLE001
        oauth_connected = 0

    active_model = str(getattr(status, "model", "") or "") or next((d.model for d in devices if d.model), "")
    return ComputeSample(
        devices=devices,
        disks=disks,
        ram_used_gb=ram_used_gb,
        ram_total_gb=ram_total_gb,
        sandbox_active=sandbox_active,
        sandbox_ready=sandbox_ready,
        repo_map_cached=repo_map_cached,
        repo_map_rust=repo_map_rust,
        oauth_connected=oauth_connected,
        tokens_in=_count(status, "context_tokens"),
        tokens_out=_count(status, "output_tokens"),
        tokens_today=ledger.tokens_today(),
        tokens_by_month=ledger.tokens_by_month(),
        context_tokens=_count(status, "context_tokens"),
        context_window=_count(status, "window") or _count(status, "context_window") or _count(status, "model_window"),
        cost_today=float(cost) if cost is not None else 0.0,
        error_rate=error_rate,
        model=active_model,
        activity=str(getattr(status, "activity", "") or "ready"),
        at=time.time(),
        itl_samples_ms=stream_itl,
        cart_sparks_tps=cart_sparks_tps,
        cart_sparks_avg_tps=cart_sparks_avg_tps,
        cart_sparks_prefill_tps=cart_sparks_pp,
        cart_sparks_decode_tps=cart_sparks_tg,
        cart_sparks_e2e_tps=cart_sparks_e2e,
        cart_sparks_tpot_ms=cart_sparks_tpot,
        cart_sparks_in_tok=cart_sparks_in,
        cart_sparks_out_tok=cart_sparks_out,
        cart_local_tps=cart_local_tps,
        cart_local_avg_tps=cart_local_avg_tps,
        cart_local_prefill_tps=cart_local_pp,
        cart_local_decode_tps=cart_local_tg,
        cart_local_e2e_tps=cart_local_e2e,
        cart_local_tpot_ms=cart_local_tpot,
        cart_local_in_tok=cart_local_in,
        cart_local_out_tok=cart_local_out,
        cart_overall_tps=cart_overall_tps,
        cart_overall_prefill_tps=cart_overall_pp,
        cart_overall_decode_tps=cart_overall_tg,
        cart_overall_e2e_tps=cart_overall_e2e,
        cart_overall_tpot_ms=cart_overall_tpot,
        cart_overall_turns=cart_overall_turns,
        cart_overall_in_tok=cart_overall_in_tok,
        cart_overall_out_tok=cart_overall_out_tok,
        cart_sparks_turns=cart_sparks_turns,
        cart_local_turns=cart_local_turns,
    )


def _live_status() -> Any | None:
    """The `Status` of the last prompt pax drew, while it is still alive."""
    reference = _STATE["status"]
    return reference() if reference is not None else None


def _count(status: Any, name: str) -> int:
    """One token counter, or 0 when pax has not filled it in yet."""
    try:
        return int(getattr(status, name, 0) or 0)
    except (TypeError, ValueError):
        return 0
