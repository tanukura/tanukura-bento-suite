"""Tests for the drawer's telemetry: this machine's cards, pax's counters, and the month ledger."""

from __future__ import annotations

import json
import sys
import types
import weakref
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from tanukura_bento.code_puppy import telemetry
from tanukura_bento.code_puppy.telemetry import (
    DevicePoller,
    UsageLedger,
    compute_reading,
    device_samples,
    install_status_telemetry,
    parse_nvidia_smi,
)

_SMI = "NVIDIA GeForce RTX 4090, 37, 5120, 24564, 61\n"


# -- the cards ----------------------------------------------------------------
def test_a_card_line_becomes_a_device() -> None:
    (device,) = parse_nvidia_smi(_SMI)
    assert device.name == "NVIDIA GeForce RTX 4090"
    assert device.sm_pct == pytest.approx(37.0)
    assert device.vram_used_gb == pytest.approx(5120 / 1024)
    assert device.vram_total_gb == pytest.approx(24564 / 1024)
    assert device.vram_label == "5.0/24G"  # MiB arrives, GiB is what the drawer prints
    assert device.temp_c == pytest.approx(61.0)
    assert device.remote is False


def test_a_card_that_reports_no_temperature_still_graphs() -> None:
    (device,) = parse_nvidia_smi("RTX 4060, 4, 100, 8000, [N/A]\n")
    assert device.temp_c is None
    assert device.sm_pct == pytest.approx(4.0)


def test_cluster_devices_break_out_single_and_tp_gb10_nodes() -> None:
    snap = {
        "targets": {
            "gb10-tp": {"kind": "node-tp", "label": "GB10 TP2"},
            "gb10-a": {
                "kind": "node",
                "label": "spark-1",
                "role": "gb10-tp rank 0",
                "node": {"reading": {"mem_total_gb": 128.0, "mem_avail_gb": 60.0, "temp_c": 54.0}},
            },
            "gb10-b": {
                "kind": "node",
                "label": "spark-2",
                "role": "gb10-tp rank 1",
                "node": {"reading": {"mem_total_gb": 128.0, "mem_avail_gb": 62.0, "temp_c": 56.0}},
            },
            "gb10-solo": {
                "kind": "node",
                "label": "spark-3",
                "role": "",
                "node": {"reading": {"mem_total_gb": 128.0, "mem_avail_gb": 100.0, "temp_c": 41.0}},
            },
        }
    }
    devices = telemetry.cluster_devices_from_snapshot(snap)
    by_name = {d.name: d for d in devices}
    assert set(by_name) == {"spark-1", "spark-2", "spark-3"}
    assert by_name["spark-1"].group == "GB10 TP2" and by_name["spark-1"].tp_rank == "r0"
    assert by_name["spark-1"].vram_used_gb == pytest.approx(68.0)
    assert by_name["spark-2"].group == "GB10 TP2" and by_name["spark-2"].tp_rank == "r1"
    assert by_name["spark-3"].group == "" and by_name["spark-3"].tp_rank == ""
    assert by_name["spark-3"].remote is True


def test_a_memory_total_of_zero_is_no_pressure() -> None:
    (device,) = parse_nvidia_smi("RTX 4090, 12, 0, 0, 40\n")
    assert device.vram_ratio == 0.0
    assert device.vram_label == ""


@pytest.mark.parametrize("text", ["", "\n", "not a card\n", "RTX 4090, n/a, 0, 100, 40\n", "RTX 4090, 12\n"])
def test_unreadable_output_is_no_cards(text: str) -> None:
    assert parse_nvidia_smi(text) == ()


def test_a_poller_reads_a_card_and_caches_it() -> None:
    poller = DevicePoller(run=lambda: _SMI)
    assert poller.refresh() == parse_nvidia_smi(_SMI)
    assert poller.devices()[0].name == "NVIDIA GeForce RTX 4090"
    poller.stop()


def test_a_poller_never_raises() -> None:
    def boom() -> str:
        raise OSError("no driver")

    poller = DevicePoller(run=boom)
    assert poller.refresh() == ()
    assert poller.devices() == ()
    poller.stop()


def test_the_device_source_answers_even_on_a_box_without_cards(monkeypatch: pytest.MonkeyPatch) -> None:
    poller = DevicePoller(run=lambda: "")
    monkeypatch.setitem(telemetry._STATE, "devices", poller)
    assert device_samples() == ()
    poller.stop()


# -- the month ledger ---------------------------------------------------------
def _ledger(path: Path, day: date) -> UsageLedger:
    return UsageLedger(path, clock=lambda: day)


def test_a_ledger_starts_empty(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path / "usage.json", date(2026, 3, 14))
    assert ledger.tokens_today() == 0
    assert ledger.tokens_by_month() == (0,) * 12


def test_a_ledger_banks_tokens_against_today(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path / "usage.json", date(2026, 3, 14))
    ledger.add(1200)
    ledger.add(800)
    ledger.add(0)  # nothing to bank
    ledger.add(-5)  # a counter that went backwards banks nothing
    assert ledger.tokens_today() == 2000


def test_a_ledger_rolls_up_by_month_of_the_current_year(tmp_path: Path) -> None:
    path = tmp_path / "usage.json"
    _ledger(path, date(2026, 3, 14)).add(1000)
    april = _ledger(path, date(2026, 4, 2))  # the file, not the object, is the state
    april.add(500)
    assert april.tokens_by_month() == (0, 0, 1000, 500, 0, 0, 0, 0, 0, 0, 0, 0)


def test_a_ledger_ignores_last_year(tmp_path: Path) -> None:
    path = tmp_path / "usage.json"
    _ledger(path, date(2025, 12, 31)).add(999)
    ledger = _ledger(path, date(2026, 1, 1))
    ledger.add(5)
    assert ledger.tokens_by_month() == (5, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)


def test_a_corrupt_ledger_reads_as_empty(tmp_path: Path) -> None:
    path = tmp_path / "usage.json"
    path.write_text("{not json", encoding="utf-8")
    assert _ledger(path, date(2026, 3, 14)).tokens_today() == 0


def test_a_junk_day_in_the_ledger_is_skipped(tmp_path: Path) -> None:
    path = tmp_path / "usage.json"
    path.write_text(
        json.dumps({"days": {"2026-03-14": 10, "not-a-day": 99, "2026-03-15": "lots"}}),
        encoding="utf-8",
    )
    ledger = _ledger(path, date(2026, 3, 14))
    assert ledger.tokens_today() == 10
    assert ledger.tokens_by_month() == (0, 0, 10, 0, 0, 0, 0, 0, 0, 0, 0, 0)


def test_a_ledger_that_cannot_write_still_answers(tmp_path: Path) -> None:
    """A read-only state directory must not stop the drawer, and must not lose today's count."""
    blocker = tmp_path / "usage.json"
    blocker.write_text("", encoding="utf-8")  # a file where the directory would go
    ledger = UsageLedger(blocker / "nested" / "usage.json")
    ledger.add(42)
    assert ledger.tokens_today() == 42


# -- pax's counters -----------------------------------------------------------
class _Status:
    """A stand-in for pax's `Status`, with the fields the drawer reads."""

    def __init__(self, **fields) -> None:
        self.context_tokens = fields.get("context_tokens", 0)
        self.context_window = fields.get("context_window", 0)
        self.model_window = fields.get("model_window", 0)
        self.output_tokens = fields.get("output_tokens", 0)
        self.streamed_chars = fields.get("streamed_chars", 0)
        self.cost = fields.get("cost")
        self.model = fields.get("model", "")
        self.activity = fields.get("activity", "ready")
        self.subagent = fields.get("subagent")


class _NoCards:
    """A device source for a box with no accelerators, and no thread to leak."""

    def devices(self):
        return ()


_ALIVE: list[_Status] = []


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Every test starts with no status, no cards, and an empty ledger in a throwaway home."""
    _ALIVE.clear()
    monkeypatch.setitem(telemetry._STATE, "status", None)
    monkeypatch.setitem(telemetry._STATE, "last_live", None)
    monkeypatch.setitem(telemetry._STATE, "devices", _NoCards())
    monkeypatch.setitem(telemetry._STATE, "cluster_engine", None)
    monkeypatch.setitem(telemetry._STATE, "ledger", UsageLedger(tmp_path / "usage.json"))
    telemetry._STATE["itl"].clear()
    telemetry._STATE["ttft_samples"].clear()
    telemetry._STATE["turn_times"].clear()
    monkeypatch.setitem(telemetry._STATE, "itl_last", None)
    monkeypatch.setitem(telemetry._STATE, "prompt_at", None)
    monkeypatch.setenv("TANUKURA_TENSOR_STATUS_URL", "off")


def _register(status: _Status) -> None:
    """Point the drawer at a live status, keeping it alive the way pax does."""
    _ALIVE.append(status)
    telemetry._STATE["status"] = weakref.ref(status)


def test_no_status_and_no_cards_is_no_reading() -> None:
    assert compute_reading() is None


def test_a_status_becomes_a_reading() -> None:
    status = _Status(
        context_tokens=124_000,
        context_window=200_000,
        output_tokens=4200,
        streamed_chars=800,
        cost=Decimal("0.03"),
        model="sonnet",
    )
    _register(status)
    sample = compute_reading()
    assert sample is not None
    assert sample.context_tokens == 124_000
    assert sample.context_window == 200_000
    assert sample.tokens_out == 4200
    assert sample.tokens_used == 128_200  # context + output, with no ledger yet
    assert sample.cost_today == pytest.approx(0.03)
    assert sample.model == "sonnet"
    assert sample.devices == ()


def test_the_model_window_stands_in_for_the_context_window() -> None:
    _register(_Status(model_window=128_000))
    sample = compute_reading()
    assert sample is not None and sample.context_window == 128_000


def test_paxes_own_window_property_is_preferred() -> None:
    """pax resolves `context_window` over `model_window` itself; the drawer asks the same question."""

    class _Windowed(_Status):
        window = 64_000

    _register(_Windowed(context_window=200_000, model_window=128_000))
    sample = compute_reading()
    assert sample is not None and sample.context_window == 64_000


def test_a_focused_subagent_is_what_the_drawer_shows() -> None:
    child = _Status(context_tokens=900, context_window=1000)
    _register(_Status(context_tokens=1, context_window=10, subagent=lambda: child))
    sample = compute_reading()
    assert sample is not None and sample.context_tokens == 900


def test_a_raising_subagent_falls_back_to_the_session() -> None:
    def boom() -> _Status:
        raise RuntimeError("no child")

    _register(_Status(context_tokens=42, context_window=100, subagent=boom))
    sample = compute_reading()
    assert sample is not None and sample.context_tokens == 42


def test_a_dead_status_with_no_cards_is_no_reading() -> None:
    status = _Status(context_tokens=1)
    telemetry._STATE["status"] = weakref.ref(status)
    del status
    assert compute_reading() is None


def test_the_cards_and_the_ledger_reach_the_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telemetry, "device_samples", lambda: parse_nvidia_smi(_SMI))
    telemetry._STATE["ledger"].add(7000)
    sample = compute_reading()
    assert sample is not None
    assert [device.name for device in sample.devices] == ["NVIDIA GeForce RTX 4090"]
    assert sample.tokens_today == 7000
    assert sample.tokens_used == 7000  # the ledger outranks a single turn's counters
    assert sum(sample.tokens_by_month) == 7000


# -- the pax seam -------------------------------------------------------------
def _fake_pax(monkeypatch: pytest.MonkeyPatch, status_line: type) -> None:
    """Put a stub `pydantic_ai_pax.ui.rendering.status` on the import path."""
    module = types.ModuleType("pydantic_ai_pax.ui.rendering.status")
    module.StatusLine = status_line
    for name in ("pydantic_ai_pax", "pydantic_ai_pax.ui", "pydantic_ai_pax.ui.rendering"):
        package = types.ModuleType(name)
        package.__path__ = []  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, name, package)
    monkeypatch.setitem(sys.modules, "pydantic_ai_pax.ui.rendering.status", module)
    monkeypatch.setattr(sys.modules["pydantic_ai_pax.ui.rendering"], "status", module, raising=False)


def test_installing_the_seam_records_the_status_pax_draws(monkeypatch: pytest.MonkeyPatch) -> None:
    class StatusLine:
        def __init__(self, status: _Status) -> None:
            self.status = status

    _fake_pax(monkeypatch, StatusLine)
    assert install_status_telemetry() is True
    status = _Status(context_tokens=7, context_window=70)
    line = StatusLine(status)
    sample = compute_reading()
    assert sample is not None and sample.context_tokens == 7
    assert line.status is status
    assert install_status_telemetry() is False  # wrapped once, never twice


def test_the_next_turn_banks_the_previous_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """A turn's counters reset, so the ledger banks the old turn the moment a new one starts."""

    class StatusLine:
        def __init__(self, status: _Status) -> None:
            self.status = status

    _fake_pax(monkeypatch, StatusLine)
    install_status_telemetry()
    StatusLine(_Status(output_tokens=300))
    StatusLine(_Status(output_tokens=0))  # a new turn starts, so the first one is final
    assert telemetry._STATE["ledger"].tokens_today() == 300


def test_installing_without_pax_is_a_no_op(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "pydantic_ai_pax.ui.rendering.status", None)
    assert install_status_telemetry() is False


def test_cluster_snapshot_derives_itl_intervals_from_decode_history() -> None:
    snap = {
        "targets": {
            "gb10-tp": {"kind": "node-tp", "label": "GB10 TP2", "decode": 50.0, "models": ["DeepSeek-V4.1-Flash-1017"]},
            "gb10-a": {
                "kind": "node",
                "label": "spark-a",
                "role": "gb10-tp rank 0",
                "api": "http://192.168.1.149:8888/v1",
                "node": {"reading": {"mem_total_gb": 121.0, "mem_avail_gb": 16.0, "gpu_util": 67.0, "power_w": 84.0, "temp_c": 52.0}},
            },
        },
        "history": {
            "gb10-tp": {"decode": [50.0, 40.0, 20.0, 50.0]},
        },
    }
    devices = telemetry.cluster_devices_from_snapshot(snap)
    assert len(devices) == 1
    assert devices[0].sm_pct == pytest.approx(67.0)
    assert devices[0].power_w == pytest.approx(84.0)
    assert devices[0].model == "DeepSeek-V4.1-Flash-1017"
    assert devices[0].inter_token_ms == pytest.approx(20.0)
    assert devices[0].itl_samples_ms == pytest.approx((20.0, 25.0, 50.0, 20.0))


def test_parse_nvidia_smi_reads_extended_bandwidth_power_throttle_and_fabric() -> None:
    row = "NVIDIA GeForce RTX 5060 Ti, 12, 3501, 16311, 46, 18, 82.5, 180.0, Active, Not Active, 5, 5, 8, 16"
    devices = parse_nvidia_smi(row)
    assert len(devices) == 1
    dev = devices[0]
    assert dev.name == "NVIDIA GeForce RTX 5060 Ti"
    assert dev.sm_pct == pytest.approx(12.0)
    assert dev.bandwidth_pct == pytest.approx(18.0)
    assert dev.power_w == pytest.approx(82.5)
    assert dev.power_cap_w == pytest.approx(180.0)
    assert dev.throttled is True
    assert dev.fabric_pct == pytest.approx(50.0)


def test_parse_prometheus_engine_extracts_ttft_quantiles_itl_queue_kv_and_errors() -> None:
    metrics = """
    tensorfold:num_requests_running 2
    tensorfold:num_requests_waiting 3
    tensorfold:kv_cache_usage_perc{stream="0"} 0.42
    tensorfold:preemptions_total 1
    tensorfold:client_disconnections_total 3
    tensorfold:e2e_request_latency_seconds_count 100
    tensorfold:e2e_request_latency_seconds_sum 200.0
    tensorfold:time_to_first_token_seconds_bucket{le="0.5"} 10
    tensorfold:time_to_first_token_seconds_bucket{le="1"} 50
    tensorfold:time_to_first_token_seconds_bucket{le="5"} 95
    tensorfold:time_to_first_token_seconds_bucket{le="10"} 100
    tensorfold:time_to_first_token_seconds_bucket{le="+Inf"} 100
    tensorfold:request_time_per_output_token_seconds_sum 1.5
    tensorfold:request_time_per_output_token_seconds_count 100
    tensorfold:device_memory_bytes 112298342436
    """
    health = {"model": "DeepSeek-V4.1-Flash-1017", "live": {"decode_tokens_per_second": 50.0}}
    parsed = telemetry.parse_prometheus_engine(metrics, health)
    assert parsed["ttft_p50_ms"] == pytest.approx(1000.0)
    assert parsed["ttft_p95_ms"] == pytest.approx(5000.0)
    assert parsed["ttft_p99_ms"] == pytest.approx(9000.0)
    assert parsed["ttft_buckets_ms"] == ((500.0, 10.0), (1000.0, 40.0), (5000.0, 45.0), (10000.0, 5.0))
    assert parsed["itl_ms"] == pytest.approx(20.0)
    assert parsed["queue_depth"] == 3
    assert parsed["running_requests"] == 2
    assert parsed["kv_cache_pct"] == pytest.approx(42.0)
    assert parsed["preemptions"] == 1
    assert parsed["errors"] == 3
    assert parsed["error_rate"] == pytest.approx(3.0)
    assert parsed["model"] == "DeepSeek-V4.1-Flash-1017"
    assert parsed["device_mem_gb"] > 100.0


def test_cluster_engine_poller_backs_off_unreachable_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    """Dead standby/worker APIs back off for 15s instead of stalling live endpoints every cycle."""
    calls: list[str] = []

    def fake_get(url: str, timeout: float = 0.5) -> str | None:
        calls.append(url)
        if "192.168.1.149" in url and url.endswith("/metrics"):
            return "tensorfold:num_requests_waiting 1\ntensorfold:num_requests_running 2\n"
        if "192.168.1.149" in url and url.endswith("/health"):
            return '{"model": "DeepSeek-V4.1-Flash-1017"}'
        return None  # unreachable worker node

    monkeypatch.setattr(telemetry, "_http_get", fake_get)
    poller = telemetry.ClusterEnginePoller(interval=0.5)
    poller._config_targets = {
        "spark-a": {"kind": "node", "api": "http://192.168.1.149:8888/v1"},
        "spark-b": {"kind": "node", "api": "http://192.168.1.119:8888/v1"},
    }
    first = poller.refresh_once()
    assert "http://192.168.1.149:8888/v1" in first
    assert "http://192.168.1.119:8888/v1" not in first
    # Dead host skipped `/health` after `/metrics` returned None!
    assert "http://192.168.1.119:8888/health" not in calls

    calls.clear()
    second = poller.refresh_once()
    assert "http://192.168.1.149:8888/v1" in second
    # Second scrape immediately skips backed-off dead host altogether!
    assert not any("192.168.1.119" in u for u in calls)


def test_cluster_engine_poller_fast_cadence_contract() -> None:
    """Guardrail contract: live engine polling stays fast (<=0.5s), snappy RPS (<=15s), dead backoff (>=10s)."""
    poller = telemetry.ClusterEnginePoller()
    assert poller._interval <= 0.5
    assert poller._DEAD_BACKOFF_S >= 10.0
    assert poller._RPS_WINDOW_S <= 15.0


def test_cart_throughput_ledger_persists_all_time_and_only_resets_explicitly(tmp_path: Path) -> None:
    """All-time cart throughput survives reloads & bridge resets and only clears on explicit reset()."""
    ledger_path = tmp_path / "cart_perf_ledger.json"
    led = telemetry.CartThroughputLedger(ledger_path)

    # 1. Direct Sparks TP2 turn recorded directly
    led.record_direct_turn(prompt_tokens=2000, completion_tokens=400, elapsed_s=6.0, ttft_s=1.0)
    s1 = led.summary()
    assert s1["turns"] == 1
    assert s1["prompt_tokens"] == 2000
    assert s1["completion_tokens"] == 400
    assert s1["decode_tps"] == pytest.approx(80.0)  # 400 / 5.0s
    assert s1["prefill_tps"] == pytest.approx(2000.0)

    # 2. Bridge turns absorbed once (zero double-counting on repeated syncs!)
    bridge_perf = {
        "overall": {"turns": 2, "prompt_tokens": 1000, "completion_tokens": 200, "elapsed_s": 5.0},
        "sparks": {"turns": 1, "prompt_tokens": 600, "completion_tokens": 100, "prefill_s": 0.5, "decode_s": 1.5, "elapsed_s": 2.0},
        "local": {"turns": 1, "prompt_tokens": 400, "completion_tokens": 100, "prefill_s": 0.5, "decode_s": 2.5, "elapsed_s": 3.0},
    }
    led.sync_bridge_perf(bridge_perf)
    led.sync_bridge_perf(bridge_perf)  # idempotent!
    s2 = led.summary()
    assert s2["turns"] == 3
    assert s2["prompt_tokens"] == 3000
    assert s2["completion_tokens"] == 600

    # 3. Persists across fresh process reload AND survives external bridge reset!
    reloaded = telemetry.CartThroughputLedger(ledger_path)
    reloaded.sync_bridge_perf({"overall": {"turns": 0}})
    assert reloaded.summary()["turns"] == 3
    assert reloaded.summary()["completion_tokens"] == 600

    # 4. Explicit reset (from TUI CONFIGURATIONS) zeroes everything atomically!
    reloaded.reset()
    s_reset = telemetry.CartThroughputLedger(ledger_path).summary()
    assert s_reset["turns"] == 0
    assert s_reset["prompt_tokens"] == 0
    assert s_reset["completion_tokens"] == 0
    assert s_reset["decode_tps"] == 0.0
