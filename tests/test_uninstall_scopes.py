"""Uninstalling the Code Puppy plugin must not leave a project-scoped copy behind."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tanukura_bento.cli import app
from tanukura_bento.code_puppy.plugin import install_into_code_puppy
from tanukura_bento.installer import inspect_harness_installations, uninstall_from_harnesses


def _project_install(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Install as a Code Puppy 1.0 project-scoped plugin and hand back the paths."""
    cp_home = tmp_path / "code_puppy"
    project = tmp_path / "repo"
    project.mkdir()
    res = install_into_code_puppy(puppy_home=cp_home, project_root=project, target_version="1.0")
    plugin_dir = Path(res["plugin_dir"])
    assert plugin_dir == project / ".code_puppy" / "plugins" / "tanukura"
    return cp_home, project, plugin_dir


def _code_puppy_installed(cp_home: Path, project: Path) -> bool:
    audit = inspect_harness_installations(user_home=project.parent, puppy_home=cp_home, project_root=project)
    return bool(next(h for h in audit["harnesses"] if h["harness"] == "code-puppy")["installed"])


def test_a_project_scoped_install_is_visible_to_the_audit(tmp_path: Path) -> None:
    cp_home, project, plugin_dir = _project_install(tmp_path)

    assert plugin_dir.is_dir()
    assert _code_puppy_installed(cp_home, project) is True


def test_a_plain_uninstall_leaves_the_project_scoped_copy_behind(tmp_path: Path) -> None:
    """Without `--project` the user-scope removal cannot see the project scope — the trap."""
    cp_home, _project, plugin_dir = _project_install(tmp_path)

    rem = uninstall_from_harnesses(["code-puppy"], user_home=tmp_path, puppy_home=cp_home)

    assert rem["removed_from"] == []
    assert plugin_dir.is_dir()


def test_the_uninstall_cli_removes_the_project_scoped_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    cp_home = tmp_path / "xdg" / "code_puppy"
    project = tmp_path / "repo"
    project.mkdir()
    plugin_dir = Path(
        install_into_code_puppy(puppy_home=cp_home, project_root=project, target_version="1.0")["plugin_dir"]
    )

    out = CliRunner().invoke(app, ["uninstall", "code-puppy", "--project", str(project), "--json"])

    assert out.exit_code == 0
    payload = json.loads(out.stdout)
    assert payload["removed_from"] == ["code-puppy"]
    assert str(plugin_dir) in payload["removed_paths"]
    assert not plugin_dir.exists()
