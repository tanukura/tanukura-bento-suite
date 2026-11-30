"""Host-side enforcement helpers for `cartridge.yaml` permissions (default-deny egress and filesystem)."""

from __future__ import annotations

import fnmatch
from pathlib import Path, PurePosixPath

from tanukura_spec.manifest import CartridgeManifest


def egress_allowed(manifest: CartridgeManifest, host: str) -> bool:
    """Default-deny: only `allowlist` mode with an explicit matching domain permits egress."""
    pol = manifest.permissions.network_egress
    if pol.mode != "allowlist":
        return False
    h = host.strip().lower().rstrip(".")
    for d in pol.domains:
        dom = d.strip().lower()
        if dom == "*":
            return True
        if h == dom or (dom.startswith("*.") and h.endswith(dom[1:])):
            return True
    return False


def _expand(pattern: str, *, data_dir: Path, workspace_dir: Path) -> str:
    return pattern.replace("${CARTRIDGE_DATA_DIR}", data_dir.as_posix()).replace("${WORKSPACE_DIR}", workspace_dir.as_posix())


def _within(path: Path, root: str) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    root_p = Path(root)
    if any(ch in root for ch in "*?["):
        return fnmatch.fnmatch(resolved.as_posix(), PurePosixPath(root).as_posix())
    try:
        resolved.relative_to(root_p.resolve())
        return True
    except ValueError:
        return False


def fs_allowed(
    manifest: CartridgeManifest, path: str | Path, *, write: bool, data_dir: str | Path, workspace_dir: str | Path
) -> bool:
    """Whether `path` falls inside the manifest's declared read/write roots (symlinks resolved)."""
    data_p, ws_p = Path(data_dir), Path(workspace_dir)
    roots = manifest.permissions.filesystem.write if write else (
        manifest.permissions.filesystem.read + manifest.permissions.filesystem.write
    )
    target = Path(path)
    return any(_within(target, _expand(r, data_dir=data_p, workspace_dir=ws_p)) for r in roots)
