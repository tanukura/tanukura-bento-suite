"""ComfyUI local template thumbnail discovery & cached 3-point triangulated Braille preview provider.

Reads official ComfyUI workflow template thumbnails straight from the local ComfyUI installation
(`comfyui_workflow_templates_media_*/templates/*.webp|png|jpg` discovered via `easel.toml`) with
zero network requests, renders them through `tanukura_tui.braille_art.render_triangulated_braille`,
and LRU-caches the result so TUI redraws stay instantaneous.
"""

from __future__ import annotations

import functools
import re
import struct
import zlib
from pathlib import Path

from tanukura_tui.braille_art import BraillePreview, render_halfblock_image, render_triangulated_braille
from tanukura_tui.cartridge import CartridgeSpec
from tanukura_tui.rom_genie import CheatCode, GeneratedOutput

from tanukura_bento.code_puppy.cartridge_runtime import _easel_comfyui_dir

__all__ = [
    "build_cheat_braille_preview",
    "build_output_viewer_preview",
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


def _decode_png_rgb_stdlib(path_str: str) -> tuple[bytes, int, int] | None:
    """Pure-stdlib decoder for standard 8-bit RGB/RGBA non-interlaced PNGs (ComfyUI SaveImage fallback when Pillow absent)."""
    try:
        raw = Path(path_str).read_bytes()
        if len(raw) < 33 or raw[:8] != b"\x89PNG\r\n\x1a\n":
            return None
        pos = 8
        width = height = bit_depth = color_type = interlace = 0
        idat_chunks: list[bytes] = []
        while pos + 8 <= len(raw):
            length, ctype = struct.unpack(">I4s", raw[pos : pos + 8])
            data = raw[pos + 8 : pos + 8 + length]
            pos += 12 + length
            if ctype == b"IHDR" and len(data) >= 13:
                width, height, bit_depth, color_type, _, _, interlace = struct.unpack(">IIBBBBB", data[:13])
            elif ctype == b"IDAT":
                idat_chunks.append(data)
            elif ctype == b"IEND":
                break
        if bit_depth != 8 or interlace != 0 or color_type not in (2, 6) or width <= 0 or height <= 0:
            return None
        bpp = 3 if color_type == 2 else 4
        stride = width * bpp
        decomp = zlib.decompress(b"".join(idat_chunks))
        if len(decomp) < height * (stride + 1):
            return None

        prev = bytearray(stride)
        rgb_out = bytearray(width * height * 3)
        out_off = 0
        in_off = 0
        for _ in range(height):
            flt = decomp[in_off]
            in_off += 1
            row = bytearray(decomp[in_off : in_off + stride])
            in_off += stride
            if flt == 1:
                for i in range(bpp, stride):
                    row[i] = (row[i] + row[i - bpp]) & 0xFF
            elif flt == 2:
                for i in range(stride):
                    row[i] = (row[i] + prev[i]) & 0xFF
            elif flt == 3:
                for i in range(stride):
                    a = row[i - bpp] if i >= bpp else 0
                    row[i] = (row[i] + ((a + prev[i]) >> 1)) & 0xFF
            elif flt == 4:
                for i in range(stride):
                    a = row[i - bpp] if i >= bpp else 0
                    b = prev[i]
                    c = prev[i - bpp] if i >= bpp else 0
                    p = a + b - c
                    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                    pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                    row[i] = (row[i] + pr) & 0xFF
            prev = row
            if bpp == 3:
                rgb_out[out_off : out_off + stride] = row
                out_off += stride
            else:
                for i in range(0, stride, 4):
                    rgb_out[out_off] = row[i]
                    rgb_out[out_off + 1] = row[i + 1]
                    rgb_out[out_off + 2] = row[i + 2]
                    out_off += 3
        return bytes(rgb_out), width, height
    except Exception:  # noqa: BLE001
        return None


@functools.lru_cache(maxsize=64)
def _render_output_file_cached(
    path_str: str,
    mtime_ns: int,
    cols: int,
    rows: int,
    mode: str,
) -> BraillePreview | None:
    del mtime_ns
    try:
        from PIL import Image

        with Image.open(path_str) as im:
            rgb = im.convert("RGB")
            if mode == "braille":
                target_pw = max(8, cols * 2)
                target_ph = max(8, rows * 4)
                rgb.thumbnail((target_pw, target_ph), Image.Resampling.LANCZOS)
                fit_cols = max(4, min(cols, (rgb.width + 1) // 2))
                fit_rows = max(2, min(rows, (rgb.height + 3) // 4))
                resized = rgb.resize((fit_cols * 2, fit_rows * 4), Image.Resampling.LANCZOS)
                return render_triangulated_braille(
                    resized.tobytes(),
                    resized.width,
                    resized.height,
                    cols=fit_cols,
                    rows=fit_rows,
                    source_path=path_str,
                )
            # Default: crisp 24-bit Truecolor half-block (`▀`) preserving exact aspect ratio
            max_px_w = max(8, cols)
            max_px_h = max(4, rows * 2)
            rgb.thumbnail((max_px_w, max_px_h), Image.Resampling.LANCZOS)
            return render_halfblock_image(
                rgb.tobytes(),
                rgb.width,
                rgb.height,
                cols=cols,
                rows=rows,
                source_path=path_str,
            )
    except ImportError:
        decoded = _decode_png_rgb_stdlib(path_str)
        if decoded is None:
            return None
        rgb_bytes, w, h = decoded
        if mode == "braille":
            return render_triangulated_braille(rgb_bytes, w, h, cols=cols, rows=rows, source_path=path_str)
        return render_halfblock_image(rgb_bytes, w, h, cols=cols, rows=rows, source_path=path_str)
    except Exception:  # noqa: BLE001
        return None


def build_output_viewer_preview(
    item: GeneratedOutput,
    cols: int,
    rows: int,
    mode: str = "truecolor",
) -> BraillePreview | None:
    """Return a cached Truecolor half-block (`▀`) or 3-pt Braille preview for a generated ComfyUI output."""
    p = Path(item.file_path) if item.file_path else None
    if p is None or not p.is_file():
        return None
    try:
        mtime_ns = p.stat().st_mtime_ns
    except OSError:
        mtime_ns = 0
    return _render_output_file_cached(
        str(p),
        mtime_ns,
        max(16, int(cols)),
        max(6, int(rows)),
        (mode or "truecolor").strip().lower(),
    )
