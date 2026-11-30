"""``tanukura-pup``: Code Puppy, with the Tanukura splash and banner takeovers.

Run as a *script* (the ``tanukura-pup`` shim does exactly that) rather than
imported through the package: importing ``tanukura_bento.pup_entry`` would load
``tanukura_bento/__init__.py`` first, which costs seconds — and the splash and the
launch banner have to be patched before Code Puppy's entry point builds them, not after.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from contextlib import suppress
from pathlib import Path

__all__ = ["main", "patch_banner", "patch_splash"]

_TAKEOVER = "tanukura_splash_takeover"
_BANNER = "tanukura_banner_takeover"


def _load_by_path(name: str, filename: str):
    """The takeover module in `filename`, loaded from its file under `name`.

    Loading by path keeps this import-light: both takeover modules are stdlib-only at
    import, so nothing heavy is imported before the splash starts.
    """
    if name in sys.modules:
        return sys.modules[name]
    path = Path(__file__).with_name(filename)
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def patch_splash() -> bool:
    """Patch Code Puppy's splash, so the launch animates the Tanukura finale."""
    module = _load_by_path(_TAKEOVER, "splash_takeover.py")
    return module.install_splash_takeover() if module is not None else False


def patch_banner() -> bool:
    """Patch Code Puppy's launch banner, so the Bento title bar owns the top row.

    Code Puppy prints that banner from ``print_welcome``, long after this entry point
    runs but before any plugin loads, so this is the one place that gets there first.
    """
    module = _load_by_path(_BANNER, "banner_takeover.py")
    if module is None:
        return False
    installed = module.install_banner_takeover()
    if installed:
        _ensure_tui_importable()
    return installed


def _ensure_tui_importable() -> None:
    """Put the Tanukura TUI's src on `sys.path`, so the heading is themed like the rest.

    The plugin adds it too, but only after the banner is printed. Falls back to the
    sibling checkout when the environment does not say where the TUI lives; the banner
    draws a plain bold heading when neither works.
    """
    roots = [os.environ.get("TANUKURA_TUI_ROOT", "").strip()]
    roots.append(str(Path(__file__).resolve().parents[3].parent / "tanukura-tui"))
    for root in roots:
        src = Path(root) / "src" if root else None
        if src is not None and (src / "tanukura_tui").is_dir() and str(src) not in sys.path:
            sys.path.insert(0, str(src))
            return


def _ensure_utf8_output() -> None:
    """Windows consoles default to cp1252, which cannot encode 狸 or the box glyphs.

    Inlined rather than imported: importing `tanukura_bento` here would cost seconds
    before the splash, which is exactly what this entry point exists to avoid.
    """
    if os.name == "nt":
        with suppress(Exception):
            import ctypes

            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
    for stream in (sys.stdout, sys.stderr):
        with suppress(Exception, AttributeError):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main() -> None:
    """Patch the splash and the banner, then hand over to Code Puppy."""
    sys.argv = ["pup", *sys.argv[1:]]  # a bare launch keeps its splash
    _ensure_utf8_output()
    patch_splash()
    patch_banner()
    from code_puppy.main import main_entry

    main_entry()


if __name__ == "__main__":
    main()
