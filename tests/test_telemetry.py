"""Tests for the drawer's telemetry: real GPUs, and pax's live token counters."""

from __future__ import annotations

import sys
import types
import weakref
from decimal import Decimal

import pytest

from tanukura_bento.code_puppy import telemetry
from tanukura_bento.code_puppy.telemetry import (
    GpuPoller,
    gpu_samples,
    install_status_telemetry,
    parse_nvidia_smi,
    token_reading,
)

_SMI = "NVIDIA GeForce RTX 4090, 37, 5120, 24564, 61\n"


def test_a_card_line_becomes_a_sample() -> None:
    (sample,) = parse_nvidia_smi(_SMI)
    assert sample.name == "NVIDIA GeForce RTX 4090"
    assert sample.utilisation == pytest.approx(37.0)
    assert sample.memory == pytest.approx(5120 / 24564 * 100)
    assert sample.temperature == pytest.approx(61.0)
    assert sample.remote is False


def test_a_card_that_reports_no_temperature_still_graphs() -> None:
    (sample,) = parse_nvidia_smi("RTX 4060, 4, 100, 8000, [N/A]\n")
    assert sample.temperature is None
    assert sample.utilisation == pytest.approx(4.0)


def test_a_memory_total_of_zero_is_no_pressure() -> None:
    (sample,) = parse_nvidia_smi("RTX 4090, 12, 0, 0, 40\n")
    assert sample.memory == 0.0


@pytest.mark.parametrize("text", ["", "\n", "not a card\n", "RTX 4090, n/a, 0, 100, 40\n", "RTX 4090, 12\n"])
def test_unreadable_output_is_no_cards(text: str) -> None:
    assert parse_nvidia_smi(text) == ()


def test_a_poller_reads_a_card_and_caches_it() -> None:
    poller = GpuPoller(run=lambda: _SMI)
    assert poller.refresh() == parse_nvidia_smi(_SMI)
    assert poller.samples()[0].name == "NVIDIA GeForce RTX 4090"
    poller.stop()


def test_a_poller_never_raises() -> None:
    def boom() -> str:
        raise OSError("no driver")

    poller = GpuPoller(run=boom)
    assert poller.refresh() == ()
    assert poller.samples() == ()
    poller.stop()


def test_the_gpu_source_answers_even_on_a_box_without_cards(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(telemetry._STATE, "gpu", GpuPoller(run=lambda: ""))
    assert gpu_samples() == ()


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


@pytest.fixture(autouse=True)
def _forget_status(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setitem(telemetry._STATE, "status", None)


def _register(status: _Status) -> None:
    telemetry._STATE["status"] = weakref.ref(status)


def test_no_status_means_no_reading() -> None:
    assert token_reading() is None


def test_a_status_becomes_a_sample() -> None:
    status = _Status(
        context_tokens=124_000,
        context_window=200_000,
        output_tokens=4200,
        streamed_chars=800,
        cost=Decimal("0.03"),
        model="sonnet",
    )
    _register(status)
    sample = token_reading()
    assert sample is not None
    assert sample.context_tokens == 124_000
    assert sample.context_window == 200_000
    assert sample.output_tokens == 4200
    assert sample.streamed_chars == 800
    assert sample.cost == pytest.approx(0.03)
    assert sample.model == "sonnet"


def test_the_model_window_stands_in_for_the_context_window() -> None:
    status = _Status(model_window=128_000)
    _register(status)
    sample = token_reading()
    assert sample is not None and sample.context_window == 128_000


def test_paxes_own_window_property_is_preferred() -> None:
    """pax resolves `context_window` over `model_window` itself; the drawer asks the same question."""

    class _Windowed(_Status):
        window = 64_000

    status = _Windowed(context_window=200_000, model_window=128_000)
    _register(status)
    sample = token_reading()
    assert sample is not None and sample.context_window == 64_000


def test_a_focused_subagent_is_what_the_drawer_shows() -> None:
    child = _Status(context_tokens=900, context_window=1000)
    status = _Status(context_tokens=1, context_window=10, subagent=lambda: child)
    _register(status)
    sample = token_reading()
    assert sample is not None and sample.context_tokens == 900


def test_a_raising_subagent_falls_back_to_the_session() -> None:
    def boom() -> _Status:
        raise RuntimeError("no child")

    status = _Status(context_tokens=42, context_window=100, subagent=boom)
    _register(status)
    sample = token_reading()
    assert sample is not None and sample.context_tokens == 42


def test_a_dead_status_is_no_reading() -> None:
    status = _Status(context_tokens=1)
    telemetry._STATE["status"] = weakref.ref(status)
    del status
    assert token_reading() is None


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
    sample = token_reading()
    assert sample is not None and sample.context_tokens == 7
    assert line.status is status
    assert install_status_telemetry() is False  # wrapped once, never twice


def test_installing_without_pax_is_a_no_op(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "pydantic_ai_pax.ui.rendering.status", None)
    assert install_status_telemetry() is False
