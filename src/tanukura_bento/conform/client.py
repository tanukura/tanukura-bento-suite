"""Black-box `tanukura-wire/v1` stdio client used by `bento conform` to drive a Cartridge worker."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from tanukura_bento.wire.framer import WireFramer, WireProtocolError, encode_wire_frame

_PYTHON_ALIASES = {"python", "python3", "py"}


def resolve_entrypoint(entrypoint: Sequence[str]) -> list[str]:
    argv = list(entrypoint)
    if argv and argv[0] in _PYTHON_ALIASES:
        argv[0] = sys.executable
    return argv


def entrypoint_problem(argv: Sequence[str], *, cwd: str | Path) -> str | None:
    """Explain why ARGV cannot launch a `tanukura-wire/v1` stdio worker, or `None` when it looks launchable.

    A missing interpreter/executable surfaces as `OSError` from `Popen`, but a *script* argument to a
    present interpreter (e.g. `python worker.py` where `worker.py` is gone) launches happily and dies
    before any frame is written. Pre-validating turns that silent EOF into an actionable FAIL reason.
    """
    if not argv:
        return "runtime.entrypoint is empty"
    head = str(argv[0])
    if not (Path(head).is_file() or shutil.which(head)):
        return f"cannot launch entrypoint {head!r}: executable not found"
    rest = [str(a) for a in argv[1:]]
    if (head in _PYTHON_ALIASES or Path(head).name.lower().startswith("python")) and rest and not rest[0].startswith("-"):
        script = Path(rest[0])
        target = script if script.is_absolute() else Path(cwd) / script
        if not target.is_file():
            return f"cannot launch entrypoint {rest[0]!r}: script not found under {Path(cwd)}"
    return None


class WireClient:
    def __init__(self, argv: Sequence[str], *, cwd: str | Path, env: Mapping[str, str]) -> None:
        self.argv = list(argv)
        self.started_at = time.monotonic()
        self.proc = subprocess.Popen(  # noqa: S603 - argv comes from a verified cartridge manifest
            self.argv, cwd=str(cwd), env=dict(env), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self.messages: list[dict[str, Any]] = []
        self.protocol_error: WireProtocolError | None = None
        self.raw_bytes = 0
        self._cv = threading.Condition()
        self._next_id = 100
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        framer = WireFramer()
        assert self.proc.stdout is not None
        fd = self.proc.stdout.fileno()
        while True:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            self.raw_bytes += len(chunk)
            try:
                msgs = framer.feed(chunk)
            except WireProtocolError as exc:
                with self._cv:
                    self.protocol_error = exc
                    self._cv.notify_all()
                break
            if msgs:
                with self._cv:
                    self.messages.extend(msgs)
                    self._cv.notify_all()
        with self._cv:
            self._cv.notify_all()

    @property
    def alive(self) -> bool:
        return self.proc.poll() is None

    def send(self, obj: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(encode_wire_frame(obj))
        self.proc.stdin.flush()

    def next_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def wait_for(self, pred: Any, timeout: float) -> dict[str, Any] | None:
        deadline = time.monotonic() + timeout
        seen = 0
        with self._cv:
            while True:
                for i in range(seen, len(self.messages)):
                    if pred(self.messages[i]):
                        return self.messages[i]
                seen = len(self.messages)
                if self.protocol_error is not None or not self.alive and not self._reader.is_alive():
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cv.wait(timeout=min(remaining, 0.05))

    def request(self, method: str, params: Any = None, *, timeout: float = 5.0, req_id: int | None = None) -> dict[str, Any] | None:
        rid = req_id if req_id is not None else self.next_id()
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        self.send(msg)
        return self.wait_for(lambda m: m.get("id") == rid and ("result" in m or "error" in m), timeout)

    def notify(self, method: str, params: Any = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self.send(msg)

    def handshake(self, *, timeout: float = 5.0) -> dict[str, Any] | None:
        from tanukura_bento.wire.handshake import build_initialize_request, build_initialized_notification

        req = build_initialize_request(req_id=1)
        self.send(req)
        resp = self.wait_for(lambda m: m.get("id") == 1 and ("result" in m or "error" in m), timeout)
        if resp is None or "error" in resp:
            return resp
        self.send(build_initialized_notification())
        return resp

    def kill(self) -> None:
        if self.alive:
            self.proc.kill()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:  # pragma: no cover
            pass

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.kill()
        for stream in (self.proc.stdout,):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass
