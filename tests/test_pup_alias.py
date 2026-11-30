"""The `pup` alias: appended to PowerShell profiles, and removed again by the teardown."""

from __future__ import annotations

from pathlib import Path

import pytest

from tanukura_bento import pup_alias


def _profile(tmp_path: Path) -> Path:
    return tmp_path / "Documents" / "PowerShell" / "Microsoft.PowerShell_profile.ps1"


@pytest.fixture(autouse=True)
def _alias_switch_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear the suite-wide opt-out: these tests write to temp profiles, not real ones."""
    monkeypatch.delenv(pup_alias.NO_ALIAS_ENV, raising=False)


@pytest.fixture()
def launcher(monkeypatch: pytest.MonkeyPatch) -> None:
    """`tanukura-pup` is on PATH, which is all the alias needs."""
    monkeypatch.setattr(
        pup_alias.shutil, "which", lambda name: "/fake/bin/tanukura-pup" if name == "tanukura-pup" else None
    )


def test_the_alias_is_appended_to_the_profile(tmp_path: Path, launcher: None) -> None:
    profile = _profile(tmp_path)
    profile.parent.mkdir(parents=True)
    profile.write_text("Set-Location C:\\work\n", encoding="utf-8")

    result = pup_alias.install_pup_alias(profiles=[profile])

    assert result == {"installed": True, "profiles": [str(profile)]}
    text = profile.read_text(encoding="utf-8")
    assert text.startswith("Set-Location C:\\work\n")
    assert pup_alias.PUP_ALIAS_BEGIN in text
    assert "Set-Alias -Name pup -Value tanukura-pup -Scope Global -Force" in text
    assert pup_alias.PUP_ALIAS_END in text


def test_the_profile_is_created_when_it_does_not_exist_yet(tmp_path: Path, launcher: None) -> None:
    profile = _profile(tmp_path)

    pup_alias.install_pup_alias(profiles=[profile])

    assert profile.is_file()
    assert pup_alias.PUP_ALIAS_BEGIN in profile.read_text(encoding="utf-8")


def test_a_second_install_does_not_duplicate_the_block(tmp_path: Path, launcher: None) -> None:
    profile = _profile(tmp_path)
    profile.parent.mkdir(parents=True)
    profile.write_text("Set-Location C:\\work\n", encoding="utf-8")

    pup_alias.install_pup_alias(profiles=[profile])
    pup_alias.install_pup_alias(profiles=[profile])

    text = profile.read_text(encoding="utf-8")
    assert text.count(pup_alias.PUP_ALIAS_BEGIN) == 1
    assert text.count(pup_alias.PUP_ALIAS_END) == 1


def test_the_users_own_pup_definition_is_left_alone(tmp_path: Path, launcher: None) -> None:
    profile = _profile(tmp_path)
    profile.parent.mkdir(parents=True)
    profile.write_text("Set-Alias pup code-puppy\n", encoding="utf-8")

    pup_alias.install_pup_alias(profiles=[profile])

    text = profile.read_text(encoding="utf-8")
    assert "Set-Alias pup code-puppy" in text  # untouched, and first in the file
    assert text.index("Set-Alias pup code-puppy") < text.index(pup_alias.PUP_ALIAS_BEGIN)
    # PowerShell lets the last `Set-Alias` win, so the block is the one in charge


def test_a_byte_order_mark_survives_the_edit(tmp_path: Path, launcher: None) -> None:
    profile = _profile(tmp_path)
    profile.parent.mkdir(parents=True)
    profile.write_bytes(b"\xef\xbb\xbfSet-Location C:\\work\n")

    pup_alias.install_pup_alias(profiles=[profile])

    assert profile.read_bytes().startswith(b"\xef\xbb\xbf")
    assert pup_alias.PUP_ALIAS_BEGIN in profile.read_text(encoding="utf-8-sig")


def test_the_alias_is_skipped_without_the_launcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pup_alias.shutil, "which", lambda name: None)

    result = pup_alias.install_pup_alias(profiles=[_profile(tmp_path)])

    assert result["installed"] is False
    assert "tanukura-pup" in result["reason"]
    assert not _profile(tmp_path).exists()


def test_the_alias_can_be_switched_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(pup_alias.NO_ALIAS_ENV, "1")

    result = pup_alias.install_pup_alias(profiles=[_profile(tmp_path)])

    assert result["installed"] is False
    assert pup_alias.NO_ALIAS_ENV in result["reason"]
    assert not _profile(tmp_path).exists()
