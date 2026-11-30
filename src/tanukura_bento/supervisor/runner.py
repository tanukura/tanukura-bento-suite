"""Process-tree worker containment (`DUR-05`, `DUR-06`), heartbeats & `250ms` cancel."""

from __future__ import annotations

import contextlib
import os
import random
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from tanukura_bento.runtime import (
    _create_win32_kill_on_close_job,
    scrub_worker_env,
    validate_worker_argv,
)
from tanukura_bento.wire.framer import encode_wire_frame
from tanukura_bento.wire.rpc import (
    DEFAULT_CANCEL_GRACE_MS,
    DEFAULT_HEARTBEAT_INTERVAL_SEC,
    DEFAULT_HEARTBEAT_TIMEOUT_SEC,
    make_cancel_notification,
)


def compute_crash_backoff_sec(attempt: int) -> float:
    """Jittered exponential backoff: `min(60s, 0.25s * 2^k) * U(0.5, 1.0)`."""
    k = max(0, int(attempt))
    base = min(60.0, 0.25 * (2**k))
    return base * random.uniform(0.5, 1.0)


class ContainedWorkerHandle:
    """Supervises a single cartridge worker inside a Win32 Job Object or POSIX process group."""

    def __init__(
        self,
        cartridge_id: str,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | Path | None = None,
        cgroup_kill_path: str | Path | None = None,
        stdin_bootstrap: bytes | None = None,
        cartridge_dir: str | Path | None = None,
        policy_engine: Any | None = None,
        bento_home: str | Path | None = None,
    ) -> None:
        self.cartridge_id = cartridge_id
        self.argv = validate_worker_argv(argv)
        self.env = dict(env) if env is not None else scrub_worker_env()
        self.cwd = str(cwd) if cwd is not None else None
        self.cgroup_kill_path = Path(cgroup_kill_path) if cgroup_kill_path else None
        self.stdin_bootstrap = stdin_bootstrap
        self.cartridge_dir = Path(cartridge_dir).resolve() if cartridge_dir is not None else None
        self.policy_engine = policy_engine
        self.bento_home: Path | None = (
            Path(bento_home).resolve()
            if bento_home is not None
            else (
                Path(getattr(policy_engine, "bento_home", None)).resolve()
                if getattr(policy_engine, "bento_home", None) is not None
                else None
            )
        )

        self.proc: subprocess.Popen[bytes] | None = None
        self._kernel32: Any = None
        self._job_handle: int | None = None
        self._hb_stop = threading.Event()
        self._hb_thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def start(self) -> int:
        """Spawn the worker inside OS containment and return its PID."""
        with self._lock:
            if self.proc is not None and self.proc.poll() is None:
                return int(self.proc.pid)

            if self.policy_engine is not None:
                dec = self.policy_engine.evaluate(
                    {
                        "pep": "PEP-1",
                        "cartridge_id": self.cartridge_id,
                        "capability": "tanukura.policy.v1",
                        "operation": "spawn_worker",
                        "taint_level": "TRUSTED_USER",
                        "is_write": False,
                    }
                )
                if not dec.allowed:
                    raise PermissionError(f"[{dec.error_code}] {dec.error_name}: {dec.reason}")
            if self.cartridge_dir is not None:
                from tanukura_bento.policy.port import verify_cartridge_trust

                try:
                    verify_cartridge_trust(self.cartridge_dir, bento_home=self.bento_home)
                except PermissionError:
                    raise
                except Exception as exc:
                    raise PermissionError(f"[-32024] BENTO_ERR_CARTRIDGE_REVOKED: {exc}") from exc

            if os.name == "nt":
                kernel32, job = _create_win32_kill_on_close_job()
                creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                proc = subprocess.Popen(
                    self.argv,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=self.env,
                    cwd=self.cwd,
                    creationflags=creationflags,
                )
                import ctypes

                if not kernel32.AssignProcessToJobObject(job, int(proc._handle)):  # type: ignore[attr-defined]
                    err = ctypes.get_last_error()
                    with contextlib.suppress(Exception):
                        proc.kill()
                    kernel32.CloseHandle(job)
                    raise ctypes.WinError(err)
                self._kernel32 = kernel32
                self._job_handle = job
                self.proc = proc
            else:
                self.proc = subprocess.Popen(
                    self.argv,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=self.env,
                    cwd=self.cwd,
                    start_new_session=True,
                )

            if self.stdin_bootstrap and self.proc.stdin is not None:
                self.proc.stdin.write(self.stdin_bootstrap)
                self.proc.stdin.flush()
            return int(self.proc.pid)

    @property
    def pid(self) -> int | None:
        return int(self.proc.pid) if self.proc is not None else None

    def is_alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def cancel_or_kill(
        self,
        *,
        request_id: str | int | None = None,
        reason: str = "CLIENT_CANCELLED",
        grace_ms: int = DEFAULT_CANCEL_GRACE_MS,
    ) -> None:
        """Send `bento.rpc.cancel`, wait `grace_ms` (default 250ms), then force-kill process tree."""
        if self.proc is None:
            return
        if request_id is not None and self.proc.stdin is not None and self.is_alive():
            with contextlib.suppress(Exception):
                notif = make_cancel_notification(request_id, reason=reason)
                self.proc.stdin.write(encode_wire_frame(notif))
                self.proc.stdin.flush()
            deadline = time.monotonic() + (max(10, grace_ms) / 1000.0)
            while time.monotonic() < deadline:
                if not self.is_alive():
                    return
                time.sleep(0.01)
        self.terminate_tree()

    def terminate_tree(self) -> None:
        """Immediately terminate the entire contained worker process tree (`DUR-06`)."""
        self.stop_heartbeat_monitor()
        with self._lock:
            proc = self.proc
            job = self._job_handle
            kernel32 = self._kernel32
            self._job_handle = None
            self._kernel32 = None

        if os.name == "nt":
            if kernel32 is not None and job is not None:
                with contextlib.suppress(Exception):
                    kernel32.TerminateJobObject(job, 1)
                with contextlib.suppress(Exception):
                    kernel32.CloseHandle(job)
            if proc is not None and proc.poll() is None:
                with contextlib.suppress(Exception):
                    proc.kill()
        else:
            if self.cgroup_kill_path and self.cgroup_kill_path.exists():
                with contextlib.suppress(OSError):
                    fd = os.open(str(self.cgroup_kill_path), os.O_WRONLY)
                    try:
                        os.write(fd, b"1")
                    finally:
                        os.close(fd)
            if proc is not None and proc.poll() is None:
                with contextlib.suppress(OSError):
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        if proc is not None:
            with contextlib.suppress(Exception):
                proc.wait(timeout=2.0)

    def start_heartbeat_monitor(
        self,
        ping_fn: Callable[[float], bool],
        *,
        on_unhealthy: Callable[[str], None] | None = None,
        interval_sec: float = DEFAULT_HEARTBEAT_INTERVAL_SEC,
        timeout_sec: float = DEFAULT_HEARTBEAT_TIMEOUT_SEC,
        max_misses: int = 3,
    ) -> None:
        """Monitor `bento.worker.ping` every `15s` (`3s` timeout); kill tree after 3 misses."""
        self.stop_heartbeat_monitor()
        self._hb_stop.clear()

        def _loop() -> None:
            misses = 0
            while not self._hb_stop.wait(interval_sec):
                if not self.is_alive():
                    return
                ok = False
                try:
                    ok = bool(ping_fn(timeout_sec))
                except Exception:
                    ok = False
                if ok:
                    misses = 0
                else:
                    misses += 1
                    if misses >= max_misses:
                        self.terminate_tree()
                        if on_unhealthy is not None:
                            with contextlib.suppress(Exception):
                                on_unhealthy(self.cartridge_id)
                        return

        self._hb_thread = threading.Thread(
            target=_loop,
            name=f"bentod-hb-{self.cartridge_id}",
            daemon=True,
        )
        self._hb_thread.start()

    def stop_heartbeat_monitor(self) -> None:
        self._hb_stop.set()
        t = self._hb_thread
        if t is not None and t is not threading.current_thread():
            with contextlib.suppress(Exception):
                t.join(timeout=0.5)
        self._hb_thread = None


__all__ = [
    "ContainedWorkerHandle",
    "compute_crash_backoff_sec",
]
