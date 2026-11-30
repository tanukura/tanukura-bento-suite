"""Single-instance `bentod.lock` kernel mutex & `boot_epoch` fencing (`DUR-01`)."""

from __future__ import annotations

import contextlib
import os
import threading
from pathlib import Path

from tanukura_bento.manifest import get_bento_home, utc_now_iso
from tanukura_bento.storage.atomic import atomic_write_text
from tanukura_bento.storage.sqlite_kit import init_hub_db, open_strict_sqlite

_INPROC_LOCK_GUARD = threading.Lock()
_INPROC_HELD_PATHS: set[str] = set()


def _resolve_home(bento_home: str | Path | None = None) -> Path:
    if bento_home is not None:
        p = Path(bento_home).resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p
    return get_bento_home()


def read_active_endpoint(bento_home: str | Path | None = None) -> str | None:
    """Return the active `bentod` endpoint from `${BENTO_HOME}/state/gateway.endpoint` if present."""
    home = _resolve_home(bento_home)
    endpoint_file = home / "state" / "gateway.endpoint"
    if not endpoint_file.is_file():
        return None
    try:
        text = endpoint_file.read_text(encoding="utf-8").strip()
        return text or None
    except OSError:
        return None


def _acquire_os_lock(fd: int) -> None:
    if os.name == "nt":
        import ctypes
        import ctypes.wintypes as wintypes
        import msvcrt

        class _OVERLAPPED(ctypes.Structure):
            _fields_ = [
                ("Internal", ctypes.c_void_p),
                ("InternalHigh", ctypes.c_void_p),
                ("Offset", wintypes.DWORD),
                ("OffsetHigh", wintypes.DWORD),
                ("hEvent", wintypes.HANDLE),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.LockFileEx.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(_OVERLAPPED),
        ]
        kernel32.LockFileEx.restype = wintypes.BOOL
        handle = msvcrt.get_osfhandle(fd)
        ov = _OVERLAPPED()
        lock_ex_nb = 0x00000002 | 0x00000001  # LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY
        ok = kernel32.LockFileEx(handle, lock_ex_nb, 0, 1, 0, ctypes.byref(ov))
        if not ok:
            err = ctypes.get_last_error()
            raise RuntimeError(f"bentod.lock is already held by an active instance (winerr={err})")
    else:
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(f"bentod.lock is already held by an active instance: {exc}") from exc


def _release_os_lock(fd: int) -> None:
    if os.name == "nt":
        import ctypes
        import ctypes.wintypes as wintypes
        import msvcrt

        class _OVERLAPPED(ctypes.Structure):
            _fields_ = [
                ("Internal", ctypes.c_void_p),
                ("InternalHigh", ctypes.c_void_p),
                ("Offset", wintypes.DWORD),
                ("OffsetHigh", wintypes.DWORD),
                ("hEvent", wintypes.HANDLE),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.UnlockFileEx.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(_OVERLAPPED),
        ]
        kernel32.UnlockFileEx.restype = wintypes.BOOL
        handle = msvcrt.get_osfhandle(fd)
        ov = _OVERLAPPED()
        kernel32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(ov))
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


class BentodLock:
    """Exclusive OS lock on `${BENTO_HOME}/state/bentod.lock` with monotonic `boot_epoch` fencing."""

    def __init__(
        self,
        bento_home: str | Path | None = None,
        *,
        host: str = "127.0.0.1",
        port: int = 8760,
    ) -> None:
        self.bento_home = _resolve_home(bento_home)
        self.host = host
        self.port = int(port)
        self.lock_path = self.bento_home / "state" / "bentod.lock"
        self.endpoint_path = self.bento_home / "state" / "gateway.endpoint"
        self._fd: int | None = None
        self._held_key: str | None = None
        self.boot_epoch: int | None = None

    def acquire(self, *, host: str | None = None, port: int | None = None) -> int:
        """Acquire exclusive `bentod.lock`, increment `boot_epoch`, and write `gateway.endpoint`."""
        if self._fd is not None and self.boot_epoch is not None:
            return self.boot_epoch

        bind_host = host or self.host
        bind_port = int(port if port is not None else self.port)
        endpoint = f"http://{bind_host}:{bind_port}"

        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_key = str(self.lock_path.resolve())

        with _INPROC_LOCK_GUARD:
            if lock_key in _INPROC_HELD_PATHS:
                raise RuntimeError(f"bentod.lock already held in current process: {lock_key}")
            _INPROC_HELD_PATHS.add(lock_key)

        fd: int | None = None
        try:
            fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            _acquire_os_lock(fd)
        except Exception:
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
            with _INPROC_LOCK_GUARD:
                _INPROC_HELD_PATHS.discard(lock_key)
            raise

        self._fd = fd
        self._held_key = lock_key

        try:
            hub_db = init_hub_db(self.bento_home)
            now = utc_now_iso()
            with open_strict_sqlite(hub_db, synchronous="FULL") as conn:
                cur = conn.execute(
                    "INSERT INTO host_epochs (pid, started_at, endpoint) VALUES (?, ?, ?)",
                    (os.getpid(), now, endpoint),
                )
                boot_epoch = int(cur.lastrowid)
                conn.execute(
                    "INSERT OR REPLACE INTO metadata (key, value, updated_at) VALUES (?, ?, ?)",
                    ("boot_epoch", str(boot_epoch), now),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO metadata (key, value, updated_at) VALUES (?, ?, ?)",
                    ("gateway_endpoint", endpoint, now),
                )
                conn.commit()
            atomic_write_text(self.endpoint_path, f"{endpoint}\n", permissions=0o600)
            self.boot_epoch = boot_epoch
            return boot_epoch
        except Exception:
            self.release()
            raise

    def release(self) -> None:
        """Release the OS lock and in-process lock token."""
        fd = self._fd
        key = self._held_key
        self._fd = None
        self._held_key = None
        if fd is not None:
            with contextlib.suppress(Exception):
                _release_os_lock(fd)
            with contextlib.suppress(OSError):
                os.close(fd)
        if key is not None:
            with _INPROC_LOCK_GUARD:
                _INPROC_HELD_PATHS.discard(key)


__all__ = [
    "BentodLock",
    "read_active_endpoint",
]
