"""Tests for `DUR-07` atomic storage (`WB-02`), checklist refs (`WB-04`), and `.gitignore` hygiene (`WB-05`)."""

from __future__ import annotations

import ast
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from tanukura_bento import auth, get_bento_token
from tanukura_bento.code_puppy.catalog import (
    _rewrite_uc_enabled_flag,
    load_config,
    save_config,
)
from tanukura_bento.manifest import BentoAppManifest
from tanukura_bento.registry import BentoRegistry
from tanukura_bento.storage import AtomicFileWriter, atomic_write_bytes, atomic_write_text
from tanukura_bento.storage import atomic as atomic_mod

SUITE_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = SUITE_ROOT / "src" / "tanukura_bento"


def test_atomic_file_writer_creates_parents_writes_text_and_bytes_and_leaves_no_tmp(tmp_path: Path) -> None:
    target_txt = tmp_path / "nested" / "dir" / "state.json"
    atomic_write_text(target_txt, '{"ok": true}\n')
    assert target_txt.read_text(encoding="utf-8") == '{"ok": true}\n'
    assert [p.name for p in target_txt.parent.iterdir()] == ["state.json"]

    target_bin = tmp_path / "nested" / "dir" / "blob.bin"
    payload = b"\x89PNG\r\n\x1a\n\x00\x01\x02"
    atomic_write_bytes(target_bin, payload)
    assert target_bin.read_bytes() == payload
    assert sorted(p.name for p in target_bin.parent.iterdir()) == ["blob.bin", "state.json"]


def test_atomic_file_writer_preserves_target_and_cleans_tmp_on_exception(tmp_path: Path) -> None:
    target = tmp_path / "config.json"
    atomic_write_text(target, '{"version": 1}\n')

    with pytest.raises(RuntimeError, match="simulated crash"):
        with AtomicFileWriter(target) as fh:
            fh.write('{"version": 2, "partial": ')
            raise RuntimeError("simulated crash")

    assert target.read_text(encoding="utf-8") == '{"version": 1}\n'
    assert [p.name for p in tmp_path.iterdir()] == ["config.json"]


def test_atomic_write_preserves_exact_line_endings(tmp_path: Path) -> None:
    cmd_file = tmp_path / "launch.cmd"
    sh_file = tmp_path / "launch.sh"
    atomic_write_text(cmd_file, "@echo off\r\necho hi\r\n")
    atomic_write_text(sh_file, "#!/usr/bin/env sh\necho hi\n")

    assert cmd_file.read_bytes() == b"@echo off\r\necho hi\r\n"
    assert sh_file.read_bytes() == b"#!/usr/bin/env sh\necho hi\n"


def test_atomic_write_calls_fsync_and_replace_in_order_and_posix_dir_fsync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "ordered.txt"
    events: list[str] = []

    real_fsync = atomic_mod.os.fsync
    real_replace = atomic_mod.os.replace
    real_open = atomic_mod.os.open
    real_close = atomic_mod.os.close

    def spy_fsync(fd: int) -> None:
        events.append("fsync")
        real_fsync(fd)

    def spy_replace(src: Any, dst: Any) -> None:
        assert "fsync" in events
        assert Path(src).parent == Path(dst).parent
        assert ".tmp" in Path(src).name
        events.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr(atomic_mod.os, "fsync", spy_fsync)
    monkeypatch.setattr(atomic_mod.os, "replace", spy_replace)
    atomic_write_text(target, "durable\n")
    assert events == ["fsync", "replace"]

    # Simulate POSIX directory fsync branch
    posix_events: list[str] = []
    fake_dir_fd = 987654

    def fake_posix_open(path: Any, flags: int, mode: int = 0o777) -> int:
        if Path(path) == tmp_path:
            posix_events.append("dir_open")
            return fake_dir_fd
        return real_open(path, flags, mode)

    def fake_posix_fsync(fd: int) -> None:
        if fd == fake_dir_fd:
            posix_events.append("dir_fsync")
        else:
            posix_events.append("file_fsync")
            real_fsync(fd)

    def fake_posix_close(fd: int) -> None:
        if fd == fake_dir_fd:
            posix_events.append("dir_close")
        else:
            real_close(fd)

    monkeypatch.setattr(atomic_mod, "_is_windows", lambda: False)
    monkeypatch.setattr(atomic_mod.os, "open", fake_posix_open)
    monkeypatch.setattr(atomic_mod.os, "fsync", fake_posix_fsync)
    monkeypatch.setattr(atomic_mod.os, "close", fake_posix_close)
    monkeypatch.setattr(atomic_mod.os, "chmod", lambda p, m: posix_events.append(f"chmod:{oct(m)}"))
    monkeypatch.setattr(atomic_mod.os, "replace", lambda s, d: (posix_events.append("replace"), real_replace(s, d)))

    atomic_write_text(tmp_path / "posix_test.txt", "hello\n", permissions=0o600)
    assert posix_events == ["file_fsync", "chmod:0o600", "replace", "dir_open", "dir_fsync", "dir_close"]


def test_atomic_storage_has_zero_control_plane_imports() -> None:
    tree = ast.parse((SRC_ROOT / "storage" / "atomic.py").read_text(encoding="utf-8"))
    forbidden = {"gateway", "supervisor", "policy", "hub_api", "fastapi"}
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.update(alias.name.split("."))
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.update(node.module.split("."))
    assert imported.isdisjoint(forbidden)


def test_persistent_writers_use_atomic_storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bento_home = tmp_path / "bento_home"
    puppy_home = tmp_path / ".code_puppy"
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))
    monkeypatch.setenv("TANUKURA_PUPPY_HOME", str(puppy_home))
    monkeypatch.delenv("BENTO_TOKEN", raising=False)
    auth._cache.clear()

    # 1. auth.token
    token = get_bento_token()
    token_file = bento_home / "auth.token"
    assert token_file.read_text(encoding="utf-8").strip() == token
    if os.name != "nt":
        assert stat.S_IMODE(token_file.stat().st_mode) == 0o600

    # 2. registry.json
    reg = BentoRegistry(registry_path=bento_home / "registry.json")
    reg.register(BentoAppManifest(app_id="test-box", name="Test Box", base_url="http://127.0.0.1:8799", port=8799))
    assert reg.get("test-box") is not None
    assert [p.name for p in bento_home.iterdir() if p.name.endswith(".tmp")] == []

    # 3. catalog save_config + _rewrite_uc_enabled_flag
    cfg = load_config(puppy_home)
    cfg_path = save_config(cfg, puppy_home)
    assert cfg_path.exists()
    uc_file = tmp_path / "uc_tool.py"
    uc_file.write_text("TOOL_META = {'name': 'x', 'enabled': True}\n", encoding="utf-8")
    assert _rewrite_uc_enabled_flag(uc_file, False) is True
    assert "'enabled': False" in uc_file.read_text(encoding="utf-8")


def test_ap_dur_001_no_raw_persistent_writes_outside_storage_atomic() -> None:
    """AST regression check: no `.write_text`, `.write_bytes`, `os.replace`, or `Path.replace` outside storage/atomic.py."""
    violations: list[str] = []
    for py_file in sorted(SRC_ROOT.rglob("*.py")):
        rel = py_file.relative_to(SRC_ROOT).as_posix()
        if rel == "storage/atomic.py":
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute):
                if func.attr in ("write_text", "write_bytes"):
                    violations.append(f"{rel}:{node.lineno}: .{func.attr}()")
                elif func.attr == "replace":
                    # os.replace(src, dst) or Path.replace(target) (1 positional arg); str.replace(old, new) has 2+
                    is_os_replace = isinstance(func.value, ast.Name) and func.value.id == "os"
                    is_path_replace = len(node.args) == 1 and not is_os_replace
                    if is_os_replace or is_path_replace:
                        violations.append(f"{rel}:{node.lineno}: .replace()")
    assert violations == [], f"Raw non-atomic persistent writes found: {violations}"


def test_wb04_app_checklists_reference_key_keep_not_savage_keys() -> None:
    for rel in ("standards/APP_CHECKLIST.md", "tests/standards/APP_CHECKLIST.md"):
        path = SUITE_ROOT / rel
        assert path.exists(), f"Missing checklist: {path}"
        content = path.read_text(encoding="utf-8")
        assert "key-keep" in content
        for legacy in ("savage-keys", "savage_keys", "savage-web", "savage_web"):
            assert legacy not in content, f"Found {legacy!r} in {rel}"


def test_wb05_gitignore_excludes_big_brain_concepts() -> None:
    gitignore = (SUITE_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "big-brain-concepts" not in gitignore
