"""Tests for the drawer's remembered sections: what is off stays off across restarts."""

from __future__ import annotations

import pytest

from tanukura_bento.code_puppy import drawer_panels


def _config(monkeypatch: pytest.MonkeyPatch, config: dict, *, write=None) -> None:
    monkeypatch.setattr(drawer_panels, "load_config", lambda: config)
    if write is not None:
        monkeypatch.setattr(drawer_panels, "save_config", write)


def test_nothing_is_hidden_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(monkeypatch, {"settings": {}})
    assert drawer_panels.load_hidden_panels() == set()


def test_the_hidden_sections_come_back(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(monkeypatch, {"settings": {"hidden_drawer_panels": ["gpu", "tasks"]}})
    assert drawer_panels.load_hidden_panels() == {"gpu", "tasks"}


def test_a_broken_config_hides_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> dict:
        raise OSError("no home directory")

    monkeypatch.setattr(drawer_panels, "load_config", boom)
    assert drawer_panels.load_hidden_panels() == set()


def test_a_junk_setting_hides_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(monkeypatch, {"settings": {"hidden_drawer_panels": "gpu"}})
    assert drawer_panels.load_hidden_panels() == set()


def test_saving_writes_a_sorted_list_and_leaves_the_rest_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    written: dict = {}
    _config(monkeypatch, {"settings": {"theme": "wagara"}}, write=written.update)
    drawer_panels.save_hidden_panels({"tokens", "gpu"})
    assert written["settings"]["hidden_drawer_panels"] == ["gpu", "tokens"]
    assert written["settings"]["theme"] == "wagara"


def test_a_failed_save_is_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_config: dict) -> None:
        raise OSError("read only")

    _config(monkeypatch, {"settings": {}}, write=boom)
    drawer_panels.save_hidden_panels({"gpu"})  # a read-only config must not stop the drawer


def test_the_chords_name_every_known_section_once() -> None:
    assert {panel for _, panel in drawer_panels.PANEL_CHORDS} == set(drawer_panels.DRAWER_PANELS)
    chords = [chord for chord, _ in drawer_panels.PANEL_CHORDS]
    assert len(set(chords)) == len(chords)
