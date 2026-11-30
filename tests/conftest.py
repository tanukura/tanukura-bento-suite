"""Shared test setup: leave the machine the suite runs on alone."""

from __future__ import annotations

import pytest

from tanukura_bento.pup_alias import NO_ALIAS_ENV


@pytest.fixture(autouse=True)
def _leave_the_machine_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the installer off this machine's real PowerShell profiles.

    `install_pup_alias` appends a `pup` → `tanukura-pup` block to the user's profiles, and
    several tests go through the installer, so the switch is thrown for the whole suite.
    `tests/test_pup_alias.py` clears it for the tests that write to a temp profile.
    """
    monkeypatch.setenv(NO_ALIAS_ENV, "1")
    # Never read a running tanukura-tensor status service into a test (tensor_feed.py).
    monkeypatch.setenv("TANUKURA_TENSOR_STATUS_URL", "off")
