"""Pytest configuration, custom markers, and isolated fixtures for `e2e_suite`."""

from __future__ import annotations

import sys
from collections.abc import Generator, Sequence
from pathlib import Path
from typing import Any

import pytest

_SUITE_ROOT = Path(__file__).resolve().parents[1]
_SRC_ROOT = _SUITE_ROOT / "src"
if str(_SUITE_ROOT) not in sys.path:
    sys.path.insert(0, str(_SUITE_ROOT))
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from e2e_suite.e2e_harness import (  # noqa: E402
    ExternalCapabilities,
    FakePaxHost,
    FakeSettingsStore,
    IsolatedBentoEnv,
    WireRpcClient,
    find_free_port,
    make_fake_pax_host,
)


def pytest_configure(config: pytest.Config) -> None:
    """Ensure suite paths are importable and register all E2E markers."""
    if str(_SUITE_ROOT) not in sys.path:
        sys.path.insert(0, str(_SUITE_ROOT))
    if str(_SRC_ROOT) not in sys.path:
        sys.path.insert(0, str(_SRC_ROOT))

    markers = [
        "e2e_harness: E2E harness self-tests validating fixtures, RPC, HTTP, and isolation",
        "e2e_tier1: Tier 1 isolated happy-path feature coverage tests",
        "e2e_tier2: Tier 2 boundary, corner-case, and negative-input tests",
        "e2e_tier3: Tier 3 pairwise cross-feature combination tests",
        "e2e_tier4: Tier 4 multi-feature real-world scenario tests",
        "feature(id): Feature ID tag (WA-01..WD-04)",
        "wave_a: Wave A (pydantic / pydantic-ai / pydantic-ai-pax / code_puppy 1.0) tests",
        "wave_b: Wave B (Horizon 0 security, durability, renames, clean-room, licensing) tests",
        "wave_c: Wave C (tanukura-spec, bentod, CEL PolicyPort, ReceiptLedger, tanukura-sockets) tests",
        "wave_d: Wave D (guard, wrap, conform, eval, graph, axiom-arbiter, Auto-Yield) tests",
    ]
    for marker_spec in markers:
        config.addinivalue_line("markers", marker_spec)


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path) -> Generator[IsolatedBentoEnv, None, None]:
    """Isolate every E2E test from real user HOME, BENTO_HOME, XDG dirs, and auth caches."""
    with IsolatedBentoEnv(tmp_path) as env:
        yield env


@pytest.fixture
def bento_env(isolated_env: IsolatedBentoEnv) -> IsolatedBentoEnv:
    """Alias for `isolated_env` providing the active `IsolatedBentoEnv`."""
    return isolated_env


@pytest.fixture
def free_port() -> int:
    """Allocate a fresh, unused loopback TCP port."""
    return find_free_port()


class WireClientFactory:
    """Factory creating `WireRpcClient` instances with automatic teardown cleanup."""

    def __init__(self, default_env: dict[str, str]) -> None:
        self._default_env = default_env
        self._clients: list[WireRpcClient] = []

    def __call__(self, *args: Any, **kwargs: Any) -> WireRpcClient:
        if args and isinstance(args[0], (list, tuple)):
            return self.spawn(args[0], **kwargs)
        client = WireRpcClient(*args, **kwargs)
        self._clients.append(client)
        return client

    def spawn(
        self,
        cmd: Sequence[str],
        *,
        env: dict[str, str] | None = None,
        cwd: Path | None = None,
    ) -> WireRpcClient:
        merged_env = dict(self._default_env)
        if env:
            merged_env.update(env)
        client = WireRpcClient.spawn(cmd, env=merged_env, cwd=cwd)
        self._clients.append(client)
        return client

    def close_all(self) -> None:
        for client in reversed(self._clients):
            try:
                client.close()
            except Exception:
                pass
        self._clients.clear()


@pytest.fixture
def wire_client(isolated_env: IsolatedBentoEnv) -> Generator[WireClientFactory, None, None]:
    """Yield a `WireClientFactory` that tracks and cleanly terminates spawned wire workers."""
    factory = WireClientFactory(isolated_env.env)
    try:
        yield factory
    finally:
        factory.close_all()


@pytest.fixture
def external_caps() -> ExternalCapabilities:
    """Probe real host external capabilities (`lean`, `smolvm`, `docker`, LLM keys, display, PyQt5)."""
    return ExternalCapabilities.detect()


@pytest.fixture
def external_capabilities(external_caps: ExternalCapabilities) -> ExternalCapabilities:
    """Alias for `external_caps`."""
    return external_caps


@pytest.fixture
def fake_settings_store(isolated_env: IsolatedBentoEnv) -> FakeSettingsStore:
    """Isolated pure-Python SQLite `SettingsStore` matching `pydantic_ai_pax==0.75.0`."""
    return FakeSettingsStore(isolated_env.puppy_home / "config.db")


@pytest.fixture
def fake_pax_host(
    isolated_env: IsolatedBentoEnv,
    fake_settings_store: FakeSettingsStore,
) -> FakePaxHost:
    """Isolated `FakePaxHost` matching `pydantic_ai_pax.plugins.PluginHost` (`0.75.0`)."""
    return make_fake_pax_host(
        isolated_env.root,
        workspace=isolated_env.workspace,
        store=fake_settings_store,
    )
