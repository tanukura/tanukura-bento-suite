"""ComfyUI local template thumbnail discovery & cached 3-point triangulated Braille preview provider.

Reads official ComfyUI workflow template thumbnails straight from the local ComfyUI installation
(`comfyui_workflow_templates_media_*/templates/*.webp|png|jpg` discovered via `easel.toml`) with
zero network requests, renders them through `tanukura_tui.braille_art.render_triangulated_braille`,
and LRU-caches the result so TUI redraws stay instantaneous.
"""

from __future__ import annotations

import functools
import re
from pathlib import Path

from tanukura_tui.braille_art import BraillePreview, render_triangulated_braille
from tanukura_tui.cartridge import CartridgeSpec
from tanukura_tui.rom_genie import CheatCode

from tanukura_bento.code_puppy.cartridge_runtime import _easel_comfyui_dir

__all__ = [
    "build_cheat_braille_preview",
    "discover_comfyui_template_media_roots",
    "find_template_thumbnail",
]

_IMG_EXTS: tuple[str, ...] = (".webp", ".png", ".jpg", ".jpeg")


def _norm_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (name or "").strip().lower()).strip("_")


def discover_comfyui_template_media_roots(comfyui_dir: Path | None = None) -> tuple[Path, ...]:
    """Locate local `comfyui_workflow_templates_media_*` folders inside ComfyUI's Python venv."""
    root = comfyui_dir if comfyui_dir is not None else _easel_comfyui_dir()
    if root is None:
        return ()
    candidates = [
        root / "venv" / "Lib" / "site-packages",
        root / ".venv" / "Lib" / "site-packages",
        root / "venv" / "lib",
        root / "custom_nodes",
    ]
    found: list[Path] = []
    for sp in candidates:
        if not sp.is_dir():
            continue
        for pkg in sorted(sp.glob("comfyui_workflow_templates_media*")):
            if pkg.suffix == ".dist-info" or not pkg.is_dir():
                continue
            tpl = pkg / "templates"
            target = tpl if tpl.is_dir() else pkg
            if target not in found:
                found.append(target)
    return tuple(found)


@functools.lru_cache(maxsize=4)
def _media_index(roots: tuple[Path, ...]) -> dict[str, Path]:
    """Build a normalized-stem lookup across all local ComfyUI workflow template thumbnail packages."""
    idx: dict[str, Path] = {}
    for root in roots:
        if not root.is_dir():
            continue
        try:
            files = sorted(root.rglob("*"))
        except OSError:
            continue
        for f in files:
            if not f.is_file() or f.suffix.lower() not in _IMG_EXTS:
                continue
            stem = f.stem.lower()
            idx.setdefault(stem, f)
            idx.setdefault(_norm_key(stem), f)
            # Prefer `-1` primary thumbnail as the canonical key for `<template_id>`
            if stem.endswith("-1"):
                base = stem[:-2]
                idx[base] = f
                idx[_norm_key(base)] = f
            elif stem.endswith("-2"):
                base = stem[:-2]
                idx.setdefault(base, f)
                idx.setdefault(_norm_key(base), f)
    return idx


def find_template_thumbnail(
    cheat: CheatCode,
    *,
    comfyui_dir: Path | None = None,
) -> Path | None:
    """Resolve the local ComfyUI thumbnail file for `cheat.template_id` (or None when absent)."""
    tid = (cheat.template_id or "").strip()
    if not tid:
        return None
    roots = discover_comfyui_template_media_roots(comfyui_dir=comfyui_dir)
    if not roots:
        return None
    idx = _media_index(roots)
    for key in (tid.lower(), f"{tid.lower()}-1", _norm_key(tid)):
        hit = idx.get(key)
        if hit is not None and hit.is_file():
            return hit
    return None


@functools.lru_cache(maxsize=256)
def _render_image_file_cached(path_str: str, cols: int, rows: int) -> BraillePreview | None:
    try:
        from PIL import Image

        with Image.open(path_str) as im:
            rgb = im.convert("RGB")
            # Fit cleanly preserving visual framing (center-crop slightly to match 2×4 Braille canvas aspect)
            target_pw = max(8, cols * 2)
            target_ph = max(8, rows * 4)
            src_ratio = rgb.width / max(1, rgb.height)
            dst_ratio = target_pw / max(1, target_ph)
            if src_ratio > dst_ratio * 1.15:
                new_w = int(round(rgb.height * dst_ratio))
                x0 = max(0, (rgb.width - new_w) // 2)
                rgb = rgb.crop((x0, 0, x0 + new_w, rgb.height))
            elif dst_ratio > src_ratio * 1.15:
                new_h = int(round(rgb.width / dst_ratio))
                y0 = max(0, (rgb.height - new_h) // 2)
                rgb = rgb.crop((0, y0, rgb.width, y0 + new_h))
            resized = rgb.resize((target_pw, target_ph), Image.Resampling.LANCZOS)
            return render_triangulated_braille(
                resized.tobytes(),
                target_pw,
                target_ph,
                cols=cols,
                rows=rows,
                source_path=path_str,
            )
    except Exception:  # noqa: BLE001
        return None


def build_cheat_braille_preview(
    spec: CartridgeSpec,
    cheat: CheatCode,
    cols: int,
    rows: int,
    *,
    comfyui_dir: Path | None = None,
) -> BraillePreview | None:
    """Return a cached 3-point color-triangulated `BraillePreview` for a ComfyUI Cheat Code."""
    if spec.application != "comfyui":
        return None
    thumb = find_template_thumbnail(cheat, comfyui_dir=comfyui_dir)
    if thumb is None:
        return None
    return _render_image_file_cached(str(thumb), max(12, int(cols)), max(4, int(rows)))
