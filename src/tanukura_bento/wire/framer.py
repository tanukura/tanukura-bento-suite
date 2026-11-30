"""`tanukura-wire/v1` Content-Length framing and corruption detection (`WC-02`)."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from tanukura_spec.errors import BentoErrorCode
from tanukura_spec.wire import MAX_FRAME_BYTES

WIRE_CONTENT_TYPE = "application/vnd.tanukura.rpc+json; charset=utf-8"
MAX_HEADER_BYTES = 8192
ALLOWED_WIRE_HEADERS = frozenset({"content-length", "content-type"})
_HEADER_LINE_RE = re.compile(r"^[A-Za-z0-9-]+:\s*.*$")
_PARTIAL_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]+$")


class WireProtocolError(ValueError):
    """Raised when `tanukura-wire/v1` framing, headers, or handshake invariants fail."""

    def __init__(
        self,
        message: str,
        *,
        code: int = BentoErrorCode.BENTO_ERR_PROTOCOL_CORRUPTION.value,
        data: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = int(code)
        self.message = message
        self.data = data


def encode_wire_frame(
    payload: Mapping[str, Any],
    *,
    max_bytes: int = MAX_FRAME_BYTES,
    include_content_type: bool = True,
) -> bytes:
    """Encode a JSON-RPC 2.0 dictionary into a `tanukura-wire/v1` `Content-Length` frame."""
    body = json.dumps(dict(payload), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body) > max_bytes:
        raise WireProtocolError(
            f"Outbound frame size {len(body)} exceeds max_bytes={max_bytes}",
            code=BentoErrorCode.BENTO_ERR_PROTOCOL_CORRUPTION.value,
        )
    header = f"Content-Length: {len(body)}\r\n"
    if include_content_type:
        header += f"Content-Type: {WIRE_CONTENT_TYPE}\r\n"
    header += "\r\n"
    return header.encode("ascii") + body


def _parse_header_line(line: str) -> tuple[str, str]:
    if not line or not _HEADER_LINE_RE.match(line):
        raise WireProtocolError(
            f"Invalid wire header line: {line!r}",
            code=BentoErrorCode.BENTO_ERR_PROTOCOL_CORRUPTION.value,
        )
    key, _, val = line.partition(":")
    norm_key = key.strip().lower()
    if norm_key not in ALLOWED_WIRE_HEADERS:
        raise WireProtocolError(
            f"Disallowed wire header {key!r}: {line!r}",
            code=BentoErrorCode.BENTO_ERR_PROTOCOL_CORRUPTION.value,
        )
    return norm_key, val.strip()


def _validate_incomplete_header_buffer(buf: bytes) -> None:
    if len(buf) > MAX_HEADER_BYTES:
        raise WireProtocolError(
            "Wire header exceeds 8 KiB limit",
            code=BentoErrorCode.BENTO_ERR_PROTOCOL_CORRUPTION.value,
        )
    try:
        text = buf.decode("ascii")
    except UnicodeDecodeError as exc:
        raise WireProtocolError(
            "Non-ASCII bytes in wire frame header",
            code=BentoErrorCode.BENTO_ERR_PROTOCOL_CORRUPTION.value,
        ) from exc

    lines = text.split("\n")
    for complete_line in lines[:-1]:
        stripped = complete_line.rstrip("\r")
        if stripped:
            _parse_header_line(stripped)
    tail = lines[-1].rstrip("\r")
    if tail:
        if tail[0] in "{[\"'":
            raise WireProtocolError(
                f"Unframed JSON or stdout leak on wire stream: {tail[:64]!r}",
                code=BentoErrorCode.BENTO_ERR_PROTOCOL_CORRUPTION.value,
            )
        if ":" in tail:
            _parse_header_line(tail)
        elif not _PARTIAL_HEADER_NAME_RE.fullmatch(tail) or not any(
            hdr.startswith(tail.lower()) for hdr in ALLOWED_WIRE_HEADERS
        ):
            raise WireProtocolError(
                f"Non-header stdout pollution detected: {tail[:64]!r}",
                code=BentoErrorCode.BENTO_ERR_PROTOCOL_CORRUPTION.value,
            )


def parse_wire_frames(
    raw_bytes: bytes,
    *,
    max_bytes: int = MAX_FRAME_BYTES,
) -> tuple[list[dict[str, Any]], bytes]:
    """Parse complete `tanukura-wire/v1` frames from `raw_bytes`, returning `(messages, remainder)`."""
    messages: list[dict[str, Any]] = []
    buf = memoryview(raw_bytes)
    offset = 0
    total_len = len(buf)

    while offset < total_len:
        chunk = bytes(buf[offset:])
        header_end = chunk.find(b"\r\n\r\n")
        if header_end == -1:
            _validate_incomplete_header_buffer(chunk)
            break

        header_bytes = chunk[:header_end]
        if len(header_bytes) > MAX_HEADER_BYTES:
            raise WireProtocolError(
                "Wire header exceeds 8 KiB limit",
                code=BentoErrorCode.BENTO_ERR_PROTOCOL_CORRUPTION.value,
            )
        try:
            header_text = header_bytes.decode("ascii")
        except UnicodeDecodeError as exc:
            raise WireProtocolError(
                "Non-ASCII wire header",
                code=BentoErrorCode.BENTO_ERR_PROTOCOL_CORRUPTION.value,
            ) from exc

        headers: dict[str, str] = {}
        for line in header_text.split("\r\n"):
            norm_key, val = _parse_header_line(line)
            if norm_key in headers:
                raise WireProtocolError(
                    f"Duplicate wire header: {norm_key}",
                    code=BentoErrorCode.BENTO_ERR_PROTOCOL_CORRUPTION.value,
                )
            headers[norm_key] = val

        raw_length = headers.get("content-length")
        if raw_length is None or not raw_length.isascii() or not raw_length.isdigit():
            raise WireProtocolError(
                f"Missing or invalid Content-Length header: {raw_length!r}",
                code=BentoErrorCode.BENTO_ERR_PROTOCOL_CORRUPTION.value,
            )
        content_length = int(raw_length)
        if content_length < 0 or content_length > max_bytes:
            raise WireProtocolError(
                f"Frame Content-Length {content_length} exceeds max_bytes={max_bytes}",
                code=BentoErrorCode.BENTO_ERR_PROTOCOL_CORRUPTION.value,
            )

        body_start = offset + header_end + 4
        body_end = body_start + content_length
        if body_end > total_len:
            break

        body_bytes = bytes(buf[body_start:body_end])
        try:
            decoded = json.loads(body_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WireProtocolError(
                f"Invalid UTF-8/JSON in wire frame body: {exc}",
                code=BentoErrorCode.BENTO_ERR_PROTOCOL_CORRUPTION.value,
            ) from exc

        if not isinstance(decoded, dict):
            raise WireProtocolError(
                "Wire frame JSON payload must be a JSON object",
                code=BentoErrorCode.BENTO_ERR_PROTOCOL_CORRUPTION.value,
            )
        messages.append(decoded)
        offset = body_end

    return messages, bytes(buf[offset:])


class WireFramer:
    """Incremental `tanukura-wire/v1` frame parser enforcing `16 MiB` limit and header hygiene."""

    def __init__(self, *, max_bytes: int = MAX_FRAME_BYTES) -> None:
        self.max_bytes = int(max_bytes)
        self._buffer = bytearray()

    def reset(self) -> None:
        self._buffer.clear()

    def feed(self, raw_bytes: bytes) -> list[dict[str, Any]]:
        if not raw_bytes:
            return []
        self._buffer.extend(raw_bytes)
        try:
            messages, remainder = parse_wire_frames(bytes(self._buffer), max_bytes=self.max_bytes)
        except WireProtocolError:
            self._buffer.clear()
            raise
        self._buffer = bytearray(remainder)
        return messages

    @property
    def buffered_bytes(self) -> int:
        return len(self._buffer)


__all__ = [
    "ALLOWED_WIRE_HEADERS",
    "MAX_FRAME_BYTES",
    "MAX_HEADER_BYTES",
    "WIRE_CONTENT_TYPE",
    "WireFramer",
    "WireProtocolError",
    "encode_wire_frame",
    "parse_wire_frames",
]
