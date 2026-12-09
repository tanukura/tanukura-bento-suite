"""Tests for the Code Puppy / pydantic-ai-pax Upgrade Guard, Seam Doctor, and fail-open takeover hardening."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from tanukura_bento.code_puppy.completer import TanukuraCompleter
from tanukura_bento.code_puppy.upgrade_guard import (
    _compute_version_deltas,
    create_upgrade_snapshot,
    format_seam_check_text,
    list_upgrade_snapshots,
    restore_upgrade_snapshot,
)


def _seed_fake_homes(tmp_path: Path) -> tuple[Path, Path]:
    puppy_home = tmp_path / ".code_puppy"
    bento_home = tmp_path / "bento_home"
    (puppy_home / "tanukura").mkdir(parents=True)
    (puppy_home / "plugins" / "tanukura").mkdir(parents=True)
    (puppy_home / "state" / "tanukura" / "cartridges").mkdir(parents=True)
    (bento_home / "bin").mkdir(parents=True)

    # Valid SQLite config.db
    conn = sqlite3.connect(str(puppy_home / "config.db"))
    conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO settings VALUES ('model', '\"openai-chat:DeepSeek-V4.1-Flash-1017\"')")
    conn.commit()
    conn.close()

    (puppy_home / "mcp.json").write_text(json.dumps({"servers": {"tanukura-bento": {}}}), encoding="utf-8")
    (puppy_home / "tanukura" / "config.json").write_text('{"version": 2}', encoding="utf-8")
    (puppy_home / "plugins" / "tanukura" / "__init__.py").write_text("# stub\n", encoding="utf-8")
    (puppy_home / "state" / "tanukura" / "tts_deck_state.json").write_text('{"seated": true}', encoding="utf-8")
    (bento_home / "installation.json").write_text('{"version": "0.0.1"}', encoding="utf-8")
    (bento_home / "loadout.json").write_text('{"version": 2}', encoding="utf-8")
    return puppy_home, bento_home


def test_snapshot_verify_and_restore_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    puppy_home, bento_home = _seed_fake_homes(tmp_path)
    monkeypatch.setattr("tanukura_bento.code_puppy.upgrade_guard._powershell_profile_paths", lambda: [])
    monkeypatch.setattr(
        "tanukura_bento.code_puppy.upgrade_guard.run_puppy_seam_check",
        lambda **kwargs: {
            "ok": True,
            "python": sys.executable,
            "python_version": "3.13.18",
            "packages": {"code-puppy": "1.0.3", "pydantic-ai-pax": "0.75.0", "pydantic-ai-slim": "2.75.0"},
            "seams": [{"id": "launcher", "status": "pass", "detail": "OK"}],
            "summary": {"pass": 1, "warn": 0, "fail": 0},
        },
    )

    snap = create_upgrade_snapshot(bento_home=bento_home, puppy_home=puppy_home, label="unit-test")
    assert snap["ok"] is True
    assert snap["code_puppy_version"] == "1.0.3"
    assert snap["file_count"] >= 6
    assert Path(snap["rollback_file"]).is_file()
    assert "uv tool install code-puppy==1.0.3 --force" in Path(snap["rollback_file"]).read_text(encoding="utf-8")

    listed = list_upgrade_snapshots(bento_home=bento_home)
    assert len(listed) == 1
    assert listed[0]["snapshot_id"] == snap["snapshot_id"]

    # Simulate a broken upgrade clobbering mcp.json
    (puppy_home / "mcp.json").write_text('{"servers": {}}', encoding="utf-8")

    # Dry-run verifies checksums without modifying live file
    dry = restore_upgrade_snapshot(snap["snapshot_id"], bento_home=bento_home, dry_run=True)
    assert dry["ok"] is True and dry["dry_run"] is True
    assert json.loads((puppy_home / "mcp.json").read_text(encoding="utf-8")) == {"servers": {}}

    # Real restore puts original mcp.json back AND saves a pre-restore copy
    res = restore_upgrade_snapshot(snap["snapshot_id"], bento_home=bento_home, dry_run=False)
    assert res["ok"] is True
    assert "tanukura-bento" in json.loads((puppy_home / "mcp.json").read_text(encoding="utf-8"))["servers"]
    assert Path(res["pre_restore_backup"]).is_dir()

    # Checksum tamper detection fails closed
    tampered_file = Path(snap["snapshot_dir"]) / "files" / "code_puppy" / "mcp.json"
    tampered_file.write_text('{"tampered": true}', encoding="utf-8")
    bad = restore_upgrade_snapshot(snap["snapshot_id"], bento_home=bento_home, dry_run=False)
    assert bad["ok"] is False
    assert "Checksum mismatch" in bad["error"]


def test_version_deltas_and_text_formatting() -> None:
    deltas = _compute_version_deltas(
        {"code-puppy": "1.1.0", "pydantic-ai-pax": "0.76.0", "mcp": "2.3.0"},
        {"code-puppy": "1.0.3", "pydantic-ai-pax": "0.75.0", "mcp": "2.3.0"},
    )
    assert deltas == [
        {"package": "code-puppy", "before": "1.0.3", "after": "1.1.0"},
        {"package": "pydantic-ai-pax", "before": "0.75.0", "after": "0.76.0"},
    ]
    txt = format_seam_check_text(
        {
            "ok": False,
            "python": "/venv/python",
            "python_version": "3.13.18",
            "packages": {"code-puppy": "1.1.0", "pydantic-ai-pax": "0.76.0"},
            "summary": {"pass": 9, "warn": 0, "fail": 1},
            "baseline_snapshot_id": "snap-1",
            "version_deltas": deltas,
            "seams": [
                {
                    "id": "bento_editor",
                    "status": "fail",
                    "detail": "PromptSurface missing: ['PromptSurface._paint']",
                    "owner_file": "tanukura_bento/code_puppy/bento_editor.py",
                    "bypass_env": "TANUKURA_NO_TUI_TAKEOVER=1",
                    "fix_hint": "Set TANUKURA_NO_TUI_TAKEOVER=1",
                }
            ],
        }
    )
    assert "1.0.3 -> 1.1.0" in txt
    assert "TANUKURA_NO_TUI_TAKEOVER=1" in txt
    assert "PromptSurface._paint" in txt


def test_fail_open_takeover_hardening(monkeypatch: pytest.MonkeyPatch) -> None:
    from tanukura_bento.code_puppy import bento_editor, pup_entry, splash_takeover

    # 1. splash_takeover fails open (returns False, does not raise AttributeError) if code_puppy.splash drops Splash
    fake_cp = ModuleType("code_puppy")
    fake_splash = ModuleType("code_puppy.splash")
    fake_cp.splash = fake_splash  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "code_puppy", fake_cp)
    monkeypatch.setitem(sys.modules, "code_puppy.splash", fake_splash)
    assert splash_takeover.install_splash_takeover() is False

    # 2. pup_entry.main() still boots Code Puppy even if patch_splash / patch_banner raise
    ran: list[bool] = []
    monkeypatch.setattr(pup_entry, "patch_splash", lambda: (_ for _ in ()).throw(RuntimeError("splash changed")))
    monkeypatch.setattr(pup_entry, "patch_banner", lambda: (_ for _ in ()).throw(AttributeError("banner changed")))
    monkeypatch.setattr(pup_entry, "_clear_fresh_terminal", lambda: None)
    monkeypatch.setattr(pup_entry, "_resolve_code_puppy_entry", lambda: (lambda: ran.append(True)))
    pup_entry.main()
    assert ran == [True]

    # 3. BentoEditorMixin.__init__ survives a base editor that drops the `full_screen` kwarg
    from tanukura_tui.compute import ComputePanel
    from tanukura_bento.code_puppy.chat_tui import ChatFrame

    monkeypatch.setitem(bento_editor._STATE, "frame", ChatFrame(compute=ComputePanel()))

    class _NoFullScreenEditor:
        def __init__(self, *, console: Any, output: Any) -> None:
            self.console = console
            self.output = output

    cls = bento_editor.bento_editor_class(_NoFullScreenEditor)
    ed = cls(console=SimpleNamespace(is_terminal=False, size=(120, 40)), output=SimpleNamespace())
    assert getattr(ed.output, "full_screen", False) is True


def test_doctor_tab_completion() -> None:
    comp = TanukuraCompleter()

    def _complete(cmd: str) -> list[str]:
        doc = SimpleNamespace(text_before_cursor=cmd, cursor_position=len(cmd))
        return [c.text for c in comp.get_completions(doc, None)]

    assert "doctor" in _complete("/t ")
    assert {"check", "list", "restore", "snapshot"}.issubset(set(_complete("/t doctor ")))
