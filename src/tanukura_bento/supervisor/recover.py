"""Idempotent 5-step crash recovery (`DUR-02`: `bento recover`) with PID-reuse protection."""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from tanukura_bento.manifest import get_bento_home, utc_now_iso
from tanukura_bento.registry import _pid_alive
from tanukura_bento.storage.sqlite_kit import (
    append_host_lifecycle_receipt,
    init_hub_db,
    init_receipts_db,
    init_runtime_registry_db,
    init_telemetry_db,
    open_strict_sqlite,
)

# 2 seconds tolerance handles integer clock-tick / FILETIME rounding across OS APIs
_PID_CREATE_TIME_TOLERANCE_NS = 2_000_000_000


def get_process_create_time_ns(pid: int) -> int | None:
    """Return process creation time in Unix nanoseconds without `psutil`."""
    if pid <= 0:
        return None
    if os.name == "nt":
        import ctypes
        import ctypes.wintypes as wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        process_query_limited_information = 0x1000
        handle = kernel32.OpenProcess(process_query_limited_information, False, int(pid))
        if not handle:
            return None
        try:
            creation = wintypes.FILETIME()
            exit_t = wintypes.FILETIME()
            kernel_t = wintypes.FILETIME()
            user_t = wintypes.FILETIME()
            ok = kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_t),
                ctypes.byref(kernel_t),
                ctypes.byref(user_t),
            )
            if not ok:
                return None
            ft = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
            # Windows FILETIME epoch is 1601-01-01; Unix epoch is 1970-01-01 (11644473600s)
            return (ft - 116444736000000000) * 100
        finally:
            kernel32.CloseHandle(handle)

    stat_path = Path(f"/proc/{int(pid)}/stat")
    if stat_path.is_file():
        try:
            stat_text = stat_path.read_text(encoding="utf-8", errors="replace")
            rparen = stat_text.rfind(")")
            if rparen != -1:
                fields = stat_text[rparen + 2 :].split()
                # field[19] after ')' is starttime (field 22 overall in /proc/[pid]/stat)
                start_ticks = int(fields[19])
                clk_tck = os.sysconf("SC_CLK_TCK")
                btime = 0
                for line in Path("/proc/stat").read_text(encoding="utf-8", errors="replace").splitlines():
                    if line.startswith("btime "):
                        btime = int(line.split()[1])
                        break
                if btime > 0 and clk_tck > 0:
                    return int((btime + (start_ticks / float(clk_tck))) * 1_000_000_000)
        except Exception:
            pass

    # macOS / BSD fallback via `ps`
    try:
        proc = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(int(pid))],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        raw = proc.stdout.strip()
        if proc.returncode == 0 and raw:
            dt = datetime.strptime(raw, "%a %b %d %H:%M:%S %Y")
            return int(dt.timestamp() * 1_000_000_000)
    except Exception:
        pass
    return None


def _kill_pid_force(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        process_terminate = 0x0001
        handle = kernel32.OpenProcess(process_terminate, False, int(pid))
        if not handle:
            return False
        try:
            return bool(kernel32.TerminateProcess(handle, 1))
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), signal.SIGKILL)
        return True
    except OSError:
        return False


def _reap_orphan_microvms() -> int:
    """Invoke `vm-vanguard` orphan cleanup if available on path; graceful no-op otherwise."""
    reaped = 0
    with contextlib.suppress(Exception):
        import importlib

        vv = importlib.import_module("vm_vanguard")
        fn = getattr(vv, "reap_orphan_bento_vms", None) or getattr(vv, "cleanup_orphan_vms", None)
        if callable(fn):
            res = fn(prefix="bento-")
            if isinstance(res, int):
                reaped = res
            elif isinstance(res, (list, tuple)):
                reaped = len(res)
    return reaped


def run_recovery(
    bento_home: str | Path | None = None,
    *,
    workspace: str | Path | None = None,
    receipt_emitter: Callable[[str, dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Execute the 5-step idempotent `DUR-02` host recovery sweep."""
    home = Path(bento_home).resolve() if bento_home is not None else get_bento_home()
    home.mkdir(parents=True, exist_ok=True)

    # Step 1: Ensure core SQLite stores, replay WALs & run PRAGMA quick_check on hub + receipts
    hub_db = init_hub_db(home)
    receipts_db = init_receipts_db(home)
    runtime_db = init_runtime_registry_db(home)
    init_telemetry_db(home)

    quick_check: dict[str, str] = {}
    for label, db_path, sync_mode in (
        ("hub", hub_db, "FULL"),
        ("receipts", receipts_db, "EXTRA"),
    ):
        with open_strict_sqlite(db_path, synchronous=sync_mode) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            qc = conn.execute("PRAGMA quick_check").fetchone()
            quick_check[label] = str(qc[0]) if qc else "error"

    # Step 2: Sweep orphaned *.tmp staging files across bento_home
    cleaned_tmp: list[str] = []
    for tmp_file in sorted(home.rglob("*.tmp")):
        if tmp_file.is_file():
            with contextlib.suppress(OSError):
                tmp_file.unlink()
                cleaned_tmp.append(str(tmp_file))

    # Step 3: Inspect runtime_registry.db workers dynamically; reap ONLY on (pid, create_time_ns) match
    reaped_workers: list[dict[str, Any]] = []
    spared_pid_reuse: list[dict[str, Any]] = []
    if runtime_db.is_file():
        with open_strict_sqlite(runtime_db, synchronous="NORMAL") as conn:
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(workers)").fetchall()}
            if {"pid", "status"}.issubset(cols):
                id_col = "worker_id" if "worker_id" in cols else ("row_id" if "row_id" in cols else "rowid")
                ct_cols = [c for c in ("process_create_time_ns", "create_time_ns") if c in cols]
                select_cols = [id_col, "pid", "status", *ct_cols]
                rows = conn.execute(
                    f"SELECT {', '.join(select_cols)} FROM workers WHERE LOWER(status) IN ('active', 'running')"
                ).fetchall()

                for row in rows:
                    row_id_val = row[0]
                    pid = int(row["pid"])
                    recorded_ns = 0
                    for c in ct_cols:
                        val = int(row[c] or 0)
                        if val > 0:
                            recorded_ns = val
                            break

                    if not _pid_alive(pid):
                        conn.execute(
                            f"UPDATE workers SET status = 'stopped' WHERE {id_col} = ?",
                            (row_id_val,),
                        )
                        reaped_workers.append({"id": row_id_val, "pid": pid, "action": "marked_stopped"})
                        continue

                    actual_ns = get_process_create_time_ns(pid)
                    if (
                        recorded_ns > 0
                        and actual_ns is not None
                        and abs(actual_ns - recorded_ns) <= _PID_CREATE_TIME_TOLERANCE_NS
                    ):
                        killed = _kill_pid_force(pid)
                        conn.execute(
                            f"UPDATE workers SET status = 'reaped' WHERE {id_col} = ?",
                            (row_id_val,),
                        )
                        reaped_workers.append({"id": row_id_val, "pid": pid, "action": "killed" if killed else "reaped"})
                    else:
                        conn.execute(
                            f"UPDATE workers SET status = 'stale_pid_reused' WHERE {id_col} = ?",
                            (row_id_val,),
                        )
                        spared_pid_reuse.append(
                            {
                                "id": row_id_val,
                                "pid": pid,
                                "recorded_ns": recorded_ns,
                                "actual_ns": actual_ns,
                            }
                        )
                conn.commit()

    # Step 4: Reap orphaned bento-* microVMs via vm-vanguard when available
    reaped_vms = _reap_orphan_microvms()

    # Step 5: Prune stale *.sock files and unlocked .scratch/wt-* worktrees
    cleaned_socks: list[str] = []
    for sock_file in sorted(home.rglob("*.sock")):
        if sock_file.is_file() or sock_file.is_socket():
            with contextlib.suppress(OSError):
                sock_file.unlink()
                cleaned_socks.append(str(sock_file))

    pruned_worktrees: list[str] = []
    scratch_roots = [home / ".scratch"]
    if workspace is not None:
        scratch_roots.append(Path(workspace).resolve() / ".scratch")
    for scratch_dir in scratch_roots:
        if not scratch_dir.is_dir():
            continue
        for wt_dir in sorted(scratch_dir.glob("wt-*")):
            if wt_dir.is_dir() and not (wt_dir / ".lock").exists():
                with contextlib.suppress(OSError):
                    shutil.rmtree(wt_dir)
                    pruned_worktrees.append(str(wt_dir))

    summary: dict[str, Any] = {
        "ok": True,
        "recovered": True,
        "bento_home": str(home),
        "timestamp": utc_now_iso(),
        "quick_check": quick_check,
        "cleaned_tmp": cleaned_tmp,
        "cleaned_socks": cleaned_socks,
        "reaped_workers": reaped_workers,
        "spared_pid_reuse": spared_pid_reuse,
        "reaped_vms": reaped_vms,
        "pruned_worktrees": pruned_worktrees,
    }

    if receipt_emitter is not None:
        receipt_id = receipt_emitter("host.recovered.v1", summary)
    else:
        receipt_id = append_host_lifecycle_receipt(home, "host.recovered.v1", summary)
    summary["receipt_id"] = receipt_id
    return summary


__all__ = [
    "get_process_create_time_ns",
    "run_recovery",
]
