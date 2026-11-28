"""Resilient import bridge connecting `tanukura-bento-suite` to the standalone `tanukura-tui` framework."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path


def ensure_tanukura_tui_on_path() -> None:
    """Ensure `tanukura_tui` is importable even inside external host interpreters (e.g. Code Puppy)."""
    if "tanukura_tui" in sys.modules:
        return
    try:
        if importlib.util.find_spec("tanukura_tui") is not None:
            return
    except Exception:
        pass

    candidates: list[Path] = []
    env_root = os.environ.get("TANUKURA_TUI_ROOT", "").strip()
    if env_root:
        candidates.append(Path(env_root) / "src")

    bento_root = Path(__file__).resolve().parents[3]
    candidates.append(bento_root.parent / "tanukura-tui" / "src")

    appdata = os.environ.get("APPDATA") or str(Path.home() / ".config")
    meta_file = Path(appdata) / "tanukura" / "bento" / "installation.json"
    if meta_file.exists():
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            tui_saved = meta.get("tanukura_tui_root", "")
            if tui_saved:
                candidates.append(Path(tui_saved).resolve() / "src")
            suite_saved = meta.get("bento_suite_root", "")
            if suite_saved:
                candidates.append(Path(suite_saved).resolve().parent / "tanukura-tui" / "src")
        except Exception:
            pass

    for cand in candidates:
        if cand.exists():
            cand_str = str(cand.resolve())
            if cand_str not in sys.path:
                sys.path.insert(0, cand_str)
            return
