"""The `pup` → `tanukura-pup` alias in PowerShell profiles.

`bento install` appends it as a marked block at the end of every profile it finds, so a `pup`
the user defined themselves is never touched: PowerShell lets the last `Set-Alias` win.
`teardown.py` removes the block by these same markers, which hands `pup` straight back to that
definition — or to Code Puppy's own shim when the profile had none.
"""

from __future__ import annotations

import codecs
import os
import re
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from tanukura_bento.storage.atomic import atomic_write_text

__all__ = ["PUP_ALIAS_BEGIN", "PUP_ALIAS_END", "install_pup_alias"]

#: The block's sentinels. `teardown.py` removes the block by these same markers, so the two
#: files have to stay in step.
PUP_ALIAS_BEGIN = "# >>> tanukura-bento: pup alias >>>"
PUP_ALIAS_END = "# <<< tanukura-bento: pup alias <<<"
_PUP_ALIAS_LINE = "Set-Alias -Name pup -Value tanukura-pup -Scope Global -Force"
_PUP_ALIAS_BLOCK_RE = re.compile(
    rf"(?ms)^{re.escape(PUP_ALIAS_BEGIN)}[^\n]*\n.*?^{re.escape(PUP_ALIAS_END)}[^\n]*\n?"
)

#: Set this to leave the profiles alone.
NO_ALIAS_ENV = "TANUKURA_NO_PUP_ALIAS"


def _powershell_profiles() -> list[Path]:
    """Every PowerShell profile on this machine, asked from PowerShell itself.

    `$PROFILE` is the per-user, per-host profile a normal session runs, and it lives under
    `Documents`, which may be redirected to OneDrive — so it is asked for, never guessed.
    """
    profiles: list[Path] = []
    for shell in ("powershell", "pwsh"):
        exe = shutil.which(shell)
        if exe is None:
            continue
        try:
            done = subprocess.run(
                [exe, "-NoProfile", "-Command", "$PROFILE"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        text = done.stdout.strip()
        if done.returncode == 0 and text:
            profiles.append(Path(text))
    return list(dict.fromkeys(profiles))


def _read_profile(path: Path) -> tuple[str, str]:
    """A profile's text, and the encoding to write it back in (a BOM stays a BOM)."""
    raw = path.read_bytes()
    if raw.startswith(codecs.BOM_UTF8):
        return raw.decode("utf-8-sig"), "utf-8-sig"
    return raw.decode("utf-8", errors="surrogateescape"), "utf-8"


def _write_profile(path: Path, text: str, encoding: str) -> None:
    """Write a profile atomically, keeping the encoding it came in with."""
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, text, encoding=encoding, errors="surrogateescape")


def install_pup_alias(*, profiles: Sequence[str | Path] | None = None) -> dict[str, Any]:
    """Alias `pup` to `tanukura-pup` in every PowerShell profile.

    The alias goes in as a marked block appended to the profile, so a `pup` the user defined
    themselves is never touched: PowerShell lets the last `Set-Alias` win, and removing the
    block — what `teardown.py` does — hands `pup` straight back to it, or to Code Puppy's own
    shim when the profile defined nothing.

    Best effort: no PowerShell, or no `tanukura-pup` on PATH, means there is nothing to alias.
    Set `TANUKURA_NO_PUP_ALIAS=1` to leave the profiles alone.
    """
    if os.environ.get(NO_ALIAS_ENV):
        return {"installed": False, "reason": f"{NO_ALIAS_ENV} is set"}
    if shutil.which("tanukura-pup") is None:
        return {"installed": False, "reason": "`tanukura-pup` not found on PATH"}
    paths = [Path(p).expanduser() for p in profiles] if profiles is not None else _powershell_profiles()
    if not paths:
        return {"installed": False, "reason": "no PowerShell profile found"}

    block = f"{PUP_ALIAS_BEGIN}\n{_PUP_ALIAS_LINE}\n{PUP_ALIAS_END}\n"
    written: list[str] = []
    for path in paths:
        try:
            text, encoding = _read_profile(path) if path.is_file() else ("", "utf-8")
            kept = _PUP_ALIAS_BLOCK_RE.sub("", text)
            if kept and not kept.endswith("\n"):
                kept += "\n"
            updated = kept + block
            if updated != text:
                _write_profile(path, updated, encoding)
        except OSError as exc:
            return {"installed": False, "reason": f"{path}: {exc}"}
        written.append(str(path))
    return {"installed": True, "profiles": written}
