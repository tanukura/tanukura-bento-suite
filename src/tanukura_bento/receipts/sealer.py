"""Atomic `.jsonl.zst` segment sealer & pure-Python RFC 8878 Zstd codec (`WC-04`, `WB-02`)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import struct
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tanukura_bento.storage.atomic import AtomicFileWriter

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_ZSTD_MAX_RAW_BLOCK_SIZE = 128 * 1024  # 128 KiB per RFC 8878 §3.1.1.2

_XXH64_PRIME1 = 0x9E3779B185EBCA87
_XXH64_PRIME2 = 0xC2B2AE3D27D4EB4F
_XXH64_PRIME3 = 0x165667B19E3779F9
_XXH64_PRIME4 = 0x85EBCA77C2B2AE63
_XXH64_PRIME5 = 0x27D4EB2F165667C5
_MASK64 = 0xFFFFFFFFFFFFFFFF


class ZstdCorruptError(ValueError):
    """Raised when a `.jsonl.zst` segment fails RFC 8878 frame or XXH64 checksum validation."""


def _rotl64(val: int, bits: int) -> int:
    return ((val << bits) | (val >> (64 - bits))) & _MASK64


def _xxh64_round(acc: int, lane: int) -> int:
    acc = (acc + lane * _XXH64_PRIME2) & _MASK64
    acc = _rotl64(acc, 31)
    return (acc * _XXH64_PRIME1) & _MASK64


def _xxh64_merge_round(acc: int, val: int) -> int:
    val = _xxh64_round(0, val)
    acc ^= val
    return (acc * _XXH64_PRIME1 + _XXH64_PRIME4) & _MASK64


def xxh64(data: bytes, seed: int = 0) -> int:
    """Compute canonical 64-bit XXH64 digest per the xxHash specification."""
    n = len(data)
    pos = 0
    if n >= 32:
        v1 = (seed + _XXH64_PRIME1 + _XXH64_PRIME2) & _MASK64
        v2 = (seed + _XXH64_PRIME2) & _MASK64
        v3 = seed & _MASK64
        v4 = (seed - _XXH64_PRIME1) & _MASK64
        limit = n - 32
        while pos <= limit:
            l1, l2, l3, l4 = struct.unpack_from("<4Q", data, pos)
            v1 = _xxh64_round(v1, l1)
            v2 = _xxh64_round(v2, l2)
            v3 = _xxh64_round(v3, l3)
            v4 = _xxh64_round(v4, l4)
            pos += 32
        h64 = (_rotl64(v1, 1) + _rotl64(v2, 7) + _rotl64(v3, 12) + _rotl64(v4, 18)) & _MASK64
        h64 = _xxh64_merge_round(h64, v1)
        h64 = _xxh64_merge_round(h64, v2)
        h64 = _xxh64_merge_round(h64, v3)
        h64 = _xxh64_merge_round(h64, v4)
    else:
        h64 = (seed + _XXH64_PRIME5) & _MASK64

    h64 = (h64 + n) & _MASK64

    while pos + 8 <= n:
        (k1,) = struct.unpack_from("<Q", data, pos)
        h64 ^= _xxh64_round(0, k1)
        h64 = (_rotl64(h64, 27) * _XXH64_PRIME1 + _XXH64_PRIME4) & _MASK64
        pos += 8

    if pos + 4 <= n:
        (k1_32,) = struct.unpack_from("<I", data, pos)
        h64 ^= (k1_32 * _XXH64_PRIME1) & _MASK64
        h64 = (_rotl64(h64, 23) * _XXH64_PRIME2 + _XXH64_PRIME3) & _MASK64
        pos += 4

    while pos < n:
        h64 ^= (data[pos] * _XXH64_PRIME5) & _MASK64
        h64 = (_rotl64(h64, 11) * _XXH64_PRIME1) & _MASK64
        pos += 1

    h64 ^= h64 >> 33
    h64 = (h64 * _XXH64_PRIME2) & _MASK64
    h64 ^= h64 >> 29
    h64 = (h64 * _XXH64_PRIME3) & _MASK64
    h64 ^= h64 >> 32
    return h64


def compress_zst(data: bytes) -> bytes:
    """Encode *data* as a valid RFC 8878 Zstd frame with XXH64 content checksum.

    Uses ``zstandard`` when installed, or emits a standards-compliant RFC 8878
    Raw_Block frame with ``Content_Checksum_flag=1`` (XXH64 low 32 bits).
    """
    try:
        import zstandard  # type: ignore[import-not-found]

        compressor = zstandard.ZstdCompressor(level=3, write_checksum=True, write_content_size=True)
        return bytes(compressor.compress(data))
    except ImportError:
        pass

    # RFC 8878 Frame Header:
    # FHD: FCS_flag=3 (8-byte FCS), Single_Segment_flag=1 (no Window_Descriptor),
    #      Reserved=0, Content_Checksum_flag=1, Dictionary_ID_flag=0 -> 0b1110_0100 = 0xE4
    fhd = 0xE4
    out = bytearray(ZSTD_MAGIC)
    out.append(fhd)
    out.extend(struct.pack("<Q", len(data)))

    if not data:
        # 1 empty Raw_Block: Last_Block=1, Block_Type=0, Block_Size=0
        out.extend(b"\x01\x00\x00")
    else:
        total = len(data)
        offset = 0
        while offset < total:
            chunk = data[offset : offset + _ZSTD_MAX_RAW_BLOCK_SIZE]
            offset += len(chunk)
            last_flag = 1 if offset >= total else 0
            block_hdr = last_flag | (0 << 1) | (len(chunk) << 3)
            out.extend(block_hdr.to_bytes(3, "little"))
            out.extend(chunk)

    checksum32 = xxh64(data, seed=0) & 0xFFFFFFFF
    out.extend(struct.pack("<I", checksum32))
    return bytes(out)


def _decode_rfc8878_frame(raw: bytes) -> bytes:
    if len(raw) < 6 or raw[:4] != ZSTD_MAGIC:
        raise ZstdCorruptError("VERIFY_ERR_ZSTD_CORRUPT: invalid Zstandard magic header")

    pos = 4
    fhd = raw[pos]
    pos += 1
    fcs_flag = (fhd >> 6) & 0x03
    single_segment = (fhd >> 5) & 0x01
    unused_bit = (fhd >> 4) & 0x01
    reserved_bit = (fhd >> 3) & 0x01
    checksum_flag = (fhd >> 2) & 0x01
    dict_id_flag = fhd & 0x03

    if unused_bit != 0 or reserved_bit != 0:
        raise ZstdCorruptError("VERIFY_ERR_ZSTD_CORRUPT: invalid Zstandard reserved frame descriptor bits")

    if not single_segment:
        if pos >= len(raw):
            raise ZstdCorruptError("VERIFY_ERR_ZSTD_CORRUPT: truncated Window_Descriptor")
        pos += 1

    dict_id_sizes = (0, 1, 2, 4)
    dict_id_len = dict_id_sizes[dict_id_flag]
    if pos + dict_id_len > len(raw):
        raise ZstdCorruptError("VERIFY_ERR_ZSTD_CORRUPT: truncated Dictionary_ID")
    pos += dict_id_len

    fcs_len = 0
    if fcs_flag == 0:
        fcs_len = 1 if single_segment else 0
    elif fcs_flag == 1:
        fcs_len = 2
    elif fcs_flag == 2:
        fcs_len = 4
    elif fcs_flag == 3:
        fcs_len = 8

    expected_size: int | None = None
    if fcs_len > 0:
        if pos + fcs_len > len(raw):
            raise ZstdCorruptError("VERIFY_ERR_ZSTD_CORRUPT: truncated Frame_Content_Size")
        if fcs_len == 1:
            expected_size = raw[pos]
        elif fcs_len == 2:
            expected_size = struct.unpack_from("<H", raw, pos)[0] + 256
        elif fcs_len == 4:
            expected_size = struct.unpack_from("<I", raw, pos)[0]
        else:
            expected_size = struct.unpack_from("<Q", raw, pos)[0]
        pos += fcs_len

    payload_out = bytearray()
    last_block = 0
    while not last_block:
        if pos + 3 > len(raw):
            raise ZstdCorruptError("VERIFY_ERR_ZSTD_CORRUPT: truncated Zstandard block header")
        hdr_val = int.from_bytes(raw[pos : pos + 3], "little")
        pos += 3
        last_block = hdr_val & 0x01
        block_type = (hdr_val >> 1) & 0x03
        block_size = hdr_val >> 3

        if block_type == 0:  # Raw_Block
            if pos + block_size > len(raw):
                raise ZstdCorruptError("VERIFY_ERR_ZSTD_CORRUPT: truncated Raw_Block payload")
            payload_out.extend(raw[pos : pos + block_size])
            pos += block_size
        elif block_type == 1:  # RLE_Block
            if pos + 1 > len(raw):
                raise ZstdCorruptError("VERIFY_ERR_ZSTD_CORRUPT: truncated RLE_Block byte")
            payload_out.extend(bytes([raw[pos]]) * block_size)
            pos += 1
        elif block_type == 2:  # Compressed_Block
            raise ZstdCorruptError(
                "VERIFY_ERR_ZSTD_CORRUPT: compressed block encountered without zstandard decoder"
            )
        else:
            raise ZstdCorruptError("VERIFY_ERR_ZSTD_CORRUPT: reserved block_type=3 encountered")

    if expected_size is not None and len(payload_out) != expected_size:
        raise ZstdCorruptError(
            f"VERIFY_ERR_ZSTD_CORRUPT: decoded size {len(payload_out)} != Frame_Content_Size {expected_size}"
        )

    out_bytes = bytes(payload_out)
    if checksum_flag:
        if pos + 4 > len(raw):
            raise ZstdCorruptError("VERIFY_ERR_ZSTD_CORRUPT: missing XXH64 content checksum trailer")
        (expected_csum,) = struct.unpack_from("<I", raw, pos)
        pos += 4
        actual_csum = xxh64(out_bytes, seed=0) & 0xFFFFFFFF
        if actual_csum != expected_csum:
            raise ZstdCorruptError(
                f"VERIFY_ERR_ZSTD_CORRUPT: XXH64 checksum mismatch (expected=0x{expected_csum:08x}, actual=0x{actual_csum:08x})"
            )

    if pos != len(raw):
        raise ZstdCorruptError(f"VERIFY_ERR_ZSTD_CORRUPT: unexpected trailing bytes ({len(raw) - pos} bytes)")
    return out_bytes


def decompress_zst(raw: bytes) -> bytes:
    """Decode and verify an RFC 8878 Zstd frame (failing loudly with ``ZstdCorruptError``)."""
    try:
        import zstandard  # type: ignore[import-not-found]

        try:
            return bytes(zstandard.ZstdDecompressor().decompress(raw))
        except Exception as exc:
            raise ZstdCorruptError(f"VERIFY_ERR_ZSTD_CORRUPT: {exc}") from exc
    except ImportError:
        return _decode_rfc8878_frame(raw)


@dataclass(frozen=True)
class SealedSegmentResult:
    """Metadata returned when sealing a `.jsonl.zst` receipt segment."""

    segment_id: str
    path: Path
    first_seq: int
    last_seq: int
    receipt_count: int
    segment_sha256: str
    sealed_at: str


def sweep_stale_temp_segments(receipts_dir: Path) -> list[Path]:
    """Remove any leftover `*.tmp` files inside `receipts_dir` on startup (`DUR-02`/`WB-02`)."""
    removed: list[Path] = []
    if not receipts_dir.is_dir():
        return removed
    for tmp_file in receipts_dir.rglob("*.tmp"):
        if tmp_file.is_file():
            try:
                tmp_file.unlink()
                removed.append(tmp_file)
            except OSError:
                continue
    return removed


def seal_segment_records(
    *,
    receipts_dir: Path,
    db_conn: sqlite3.Connection,
    records: Sequence[dict[str, Any]],
    first_seq: int,
    last_seq: int,
    now_iso: str | None = None,
) -> SealedSegmentResult:
    """Atomically write *records* to `receipts/segments/YYYY-MM/*.jsonl.zst` and index in `sealed_segments`."""
    if not records:
        raise ValueError("Cannot seal an empty receipt segment")

    sealed_at = now_iso or datetime.now(UTC).isoformat()
    month_dir = receipts_dir / "segments" / sealed_at[:7]
    month_dir.mkdir(parents=True, exist_ok=True)
    seg_id = f"seg_{int(first_seq):08d}_{int(last_seq):08d}_{uuid.uuid4().hex[:8]}"
    seg_path = month_dir / f"{seg_id}.jsonl.zst"

    jsonl_text = "\n".join(json.dumps(rec, sort_keys=True, ensure_ascii=False) for rec in records) + "\n"
    compressed = compress_zst(jsonl_text.encode("utf-8"))
    seg_sha256 = hashlib.sha256(compressed).hexdigest()

    with AtomicFileWriter(seg_path, "wb") as fh:
        fh.write(compressed)

    db_conn.execute(
        """
        INSERT OR IGNORE INTO sealed_segments (
            segment_id, segment_path, first_seq, last_seq, sha256, sealed_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (seg_id, str(seg_path), int(first_seq), int(last_seq), seg_sha256, sealed_at),
    )
    db_conn.commit()
    return SealedSegmentResult(
        segment_id=seg_id,
        path=seg_path,
        first_seq=int(first_seq),
        last_seq=int(last_seq),
        receipt_count=len(records),
        segment_sha256=seg_sha256,
        sealed_at=sealed_at,
    )


def read_sealed_segment(segment_path: Path) -> list[dict[str, Any]]:
    """Decompress and parse a `.jsonl.zst` segment file, verifying RFC 8878 frame & JSONL syntax."""
    raw = segment_path.read_bytes()
    decoded = decompress_zst(raw)
    try:
        text = decoded.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ZstdCorruptError(f"VERIFY_ERR_ZSTD_CORRUPT: invalid UTF-8 in {segment_path.name}: {exc}") from exc

    rows: list[dict[str, Any]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ZstdCorruptError(
                f"VERIFY_ERR_ZSTD_CORRUPT: malformed JSONL at {segment_path.name}:{line_no}: {exc}"
            ) from exc
        if not isinstance(obj, dict):
            raise ZstdCorruptError(
                f"VERIFY_ERR_ZSTD_CORRUPT: non-object JSONL row at {segment_path.name}:{line_no}"
            )
        rows.append(obj)
    return rows


__all__ = [
    "SealedSegmentResult",
    "ZSTD_MAGIC",
    "ZstdCorruptError",
    "compress_zst",
    "decompress_zst",
    "read_sealed_segment",
    "seal_segment_records",
    "sweep_stale_temp_segments",
    "xxh64",
]
