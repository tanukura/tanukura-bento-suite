"""Transport adapters and OS-level FD isolation for `tanukura-wire/v1` (`WC-02`)."""

from __future__ import annotations

import contextlib
import getpass
import json
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO

_SAFE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def install_stdio_fd_isolation() -> tuple[BinaryIO, Callable[[], None]]:
    """Duplicate FD 1 for `tanukura-wire/v1`, redirect FD 1 -> FD 2, and bind `sys.stdout = sys.stderr`.

    Prevents third-party native libraries or stray `print()` calls from corrupting
    the binary `Content-Length` protocol stream.
    """
    sys.stdout.flush()
    sys.stderr.flush()

    orig_stdout_fd = os.dup(1)
    os.set_inheritable(orig_stdout_fd, False)
    protocol_fd = os.dup(1)
    os.set_inheritable(protocol_fd, False)

    os.dup2(2, 1)
    sys.stdout = sys.stderr
    protocol_out = os.fdopen(protocol_fd, "wb", buffering=0)

    def _restore() -> None:
        with contextlib.suppress(Exception):
            protocol_out.flush()
        with contextlib.suppress(Exception):
            os.dup2(orig_stdout_fd, 1)
        with contextlib.suppress(Exception):
            os.close(orig_stdout_fd)

    return protocol_out, _restore


def _sanitize_id(cartridge_id: str) -> str:
    cid = str(cartridge_id or "").strip()
    if not _SAFE_ID_RE.fullmatch(cid):
        raise ValueError(f"Invalid cartridge_id for transport path: {cartridge_id!r}")
    return cid


def uds_socket_path(
    bento_home: str | Path,
    cartridge_id: str,
    *,
    runtime_dir: str | Path | None = None,
) -> Path:
    """Return owner-restricted POSIX UDS path `${BENTO_RUNTIME_DIR}/workers/<cartridge_id>.sock`."""
    cid = _sanitize_id(cartridge_id)
    env_rt = os.environ.get("BENTO_RUNTIME_DIR", "").strip()
    base = (
        Path(runtime_dir).resolve()
        if runtime_dir is not None
        else (Path(env_rt).resolve() if env_rt else Path(bento_home).resolve() / "state")
    )
    workers_dir = base / "workers"
    workers_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(workers_dir, 0o700)
    return workers_dir / f"{cid}.sock"


def apply_uds_permissions(socket_path: str | Path) -> None:
    """Enforce `0600` owner-only permissions on a bound POSIX UNIX domain socket."""
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(Path(socket_path), 0o600)


def named_pipe_name(cartridge_id: str, *, instance_id: str | int | None = None) -> str:
    """Return canonical Windows Named Pipe path `\\\\.\\pipe\\tanukura-bento-<user>-<inst>-<cartridge>`."""
    cid = _sanitize_id(cartridge_id)
    try:
        user = re.sub(r"[^A-Za-z0-9_-]", "_", getpass.getuser())
    except Exception:
        user = "user"
    inst = str(instance_id if instance_id is not None else os.getpid())
    return rf"\\.\pipe\tanukura-bento-{user}-{inst}-{cid}"


def build_win32_owner_only_dacl() -> dict[str, Any] | None:
    """Build Win32 Owner-Only DACL SDDL descriptor (`O:OWG:OWD:(A;;GA;;;OW)`) for Named Pipes."""
    if os.name != "nt":
        return None
    sddl = "D:(A;;GA;;;OW)"
    try:
        import ctypes
        import ctypes.wintypes as wintypes

        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        sd_ptr = ctypes.c_void_p()
        sd_size = wintypes.DWORD(0)
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.DWORD),
        ]
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
        ok = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl,
            1,  # SDDL_REVISION_1
            ctypes.byref(sd_ptr),
            ctypes.byref(sd_size),
        )
        if ok and sd_ptr.value:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.LocalFree.argtypes = [ctypes.c_void_p]
            kernel32.LocalFree(sd_ptr)
            return {"sddl": sddl, "descriptor_bytes": int(sd_size.value), "owner_only": True}
    except Exception:
        pass
    return {"sddl": sddl, "owner_only": True}


def prepare_http_loopback_bootstrap(
    *,
    listen_host: str = "127.0.0.1",
    listen_port: int = 0,
    auth_token: str,
) -> bytes:
    """Encode an `http_loopback` stdin bootstrap payload (zero secrets in `argv` or `env`)."""
    payload = {
        "transport": "http_loopback",
        "listen_host": listen_host,
        "listen_port": int(listen_port),
        "auth_token": auth_token,
    }
    return (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")


def spiffe_svid_uri(cartridge_id: str, *, trust_domain: str = "tanukura.local") -> str:
    """Return canonical SPIFFE X.509-SVID URI for `grpc_mtls` transport contracts."""
    cid = _sanitize_id(cartridge_id)
    domain = trust_domain.strip().lower() or "tanukura.local"
    return f"spiffe://{domain}/cartridge/{cid}"


__all__ = [
    "apply_uds_permissions",
    "build_win32_owner_only_dacl",
    "install_stdio_fd_isolation",
    "named_pipe_name",
    "prepare_http_loopback_bootstrap",
    "spiffe_svid_uri",
    "uds_socket_path",
]
