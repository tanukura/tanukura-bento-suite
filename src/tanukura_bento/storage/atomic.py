"""Crash-safe atomic file writer (`DUR-07` / `AP-DUR-001`).

Protocol:
1. Create a unique temporary file in the target's parent directory (`<target>.<uuid>.tmp`).
2. Write content via buffered stream, flush Python buffers, and `os.fsync(fd)`.
3. Close the handle, apply explicit or preserved permissions, and atomically `os.replace(tmp, target)`.
4. On POSIX (`os.name != "nt"`), `fsync` the parent directory so the rename is durable.
5. On any exception, clean up the temporary file and leave the original target untouched.
"""

from __future__ import annotations

import contextlib
import errno
import os
import stat
import time
import uuid
from pathlib import Path
from typing import IO, Any, Literal

_IGNORED_DIR_FSYNC_ERRNOS = frozenset(
    err
    for err in (
        errno.EINVAL,
        errno.EBADF,
        errno.EROFS,
        errno.EACCES,
        getattr(errno, "ENOTSUP", errno.EINVAL),
    )
)


def _is_windows() -> bool:
    return os.name == "nt"


def _fsync_directory(directory: Path) -> None:
    """Flush directory entry metadata to disk on POSIX platforms."""
    if _is_windows():
        return
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        dir_fd = os.open(directory, dir_flags)
    except OSError as exc:
        if exc.errno in _IGNORED_DIR_FSYNC_ERRNOS:
            return
        raise
    try:
        try:
            os.fsync(dir_fd)
        except OSError as exc:
            if exc.errno not in _IGNORED_DIR_FSYNC_ERRNOS:
                raise
    finally:
        os.close(dir_fd)


class AtomicFileWriter:
    """Context manager that writes to a same-directory temp file and atomically replaces `target`."""

    def __init__(
        self,
        target: str | Path,
        mode: Literal["w", "wb"] = "w",
        *,
        encoding: str | None = "utf-8",
        errors: str | None = None,
        newline: str | None = "",
        permissions: int | None = None,
        preserve_mode: bool = True,
    ) -> None:
        if mode not in ("w", "wb"):
            raise ValueError(f"AtomicFileWriter mode must be 'w' or 'wb', got {mode!r}")
        self.target = Path(target)
        self._mode = mode
        self._encoding = encoding
        self._errors = errors
        self._newline = newline
        self._permissions = permissions
        self._preserve_mode = preserve_mode
        self._tmp_path: Path | None = None
        self._fh: IO[Any] | None = None
        self._existing_mode: int | None = None

    def __enter__(self) -> IO[Any]:
        self.target.parent.mkdir(parents=True, exist_ok=True)
        if self._permissions is None and self._preserve_mode and not _is_windows():
            try:
                self._existing_mode = stat.S_IMODE(self.target.stat().st_mode)
            except OSError:
                self._existing_mode = None

        self._tmp_path = self.target.parent / f"{self.target.name}.{uuid.uuid4().hex}.tmp"
        open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        open_perm = self._permissions if self._permissions is not None else 0o666
        fd = os.open(self._tmp_path, open_flags, open_perm)
        try:
            if self._mode == "wb":
                self._fh = os.fdopen(fd, "wb")
            else:
                self._fh = os.fdopen(
                    fd,
                    "w",
                    encoding=self._encoding,
                    errors=self._errors,
                    newline=self._newline,
                )
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fd)
            with contextlib.suppress(OSError):
                self._tmp_path.unlink(missing_ok=True)
            self._tmp_path = None
            raise
        return self._fh

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> Literal[False]:
        if exc_type is not None:
            if self._fh is not None:
                with contextlib.suppress(OSError):
                    self._fh.close()
                self._fh = None
            if self._tmp_path is not None:
                with contextlib.suppress(OSError):
                    self._tmp_path.unlink(missing_ok=True)
                self._tmp_path = None
            return False

        try:
            assert self._fh is not None
            assert self._tmp_path is not None
            self._fh.flush()
            os.fsync(self._fh.fileno())
            self._fh.close()
            self._fh = None

            target_mode = self._permissions if self._permissions is not None else self._existing_mode
            if target_mode is not None:
                os.chmod(self._tmp_path, target_mode)

            for attempt in range(12):
                try:
                    os.replace(self._tmp_path, self.target)
                    break
                except PermissionError:
                    if not _is_windows() or attempt == 11:
                        raise
                    time.sleep(0.005 * (attempt + 1))
            self._tmp_path = None
            _fsync_directory(self.target.parent)
        except BaseException:
            if self._fh is not None:
                with contextlib.suppress(OSError):
                    self._fh.close()
                self._fh = None
            if self._tmp_path is not None:
                with contextlib.suppress(OSError):
                    self._tmp_path.unlink(missing_ok=True)
                self._tmp_path = None
            raise
        return False


def atomic_write_text(
    target: str | Path,
    content: str,
    *,
    encoding: str = "utf-8",
    errors: str | None = None,
    newline: str | None = "",
    permissions: int | None = None,
    preserve_mode: bool = True,
) -> Path:
    """Atomically write `content` to `target` with `fsync` + `os.replace`."""
    dest = Path(target)
    with AtomicFileWriter(
        dest,
        "w",
        encoding=encoding,
        errors=errors,
        newline=newline,
        permissions=permissions,
        preserve_mode=preserve_mode,
    ) as fh:
        fh.write(content)
    return dest


def atomic_write_bytes(
    target: str | Path,
    data: bytes | bytearray | memoryview,
    *,
    permissions: int | None = None,
    preserve_mode: bool = True,
) -> Path:
    """Atomically write binary `data` to `target` with `fsync` + `os.replace`."""
    dest = Path(target)
    with AtomicFileWriter(
        dest,
        "wb",
        permissions=permissions,
        preserve_mode=preserve_mode,
    ) as fh:
        fh.write(data)
    return dest


def atomic_promote_file(source: str | Path, target: str | Path) -> Path:
    """Fsync a staged `.part` file and atomically replace `target` (`DUR-07` / `AP-DUR-001`)."""
    src = Path(source)
    dest = Path(target)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with src.open("r+b") as fh:
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(src, dest)
    _fsync_directory(dest.parent)
    return dest
