"""Zero-daemon local discovery registry so Bento boxes find each other on localhost automatically."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import httpx

from tanukura_bento.manifest import BentoAppManifest, BentoPeerStatus, get_bento_home, utc_now_iso
from tanukura_bento.storage.atomic import atomic_write_text


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        # On Windows, os.kill(pid, 0) sends CTRL_C_EVENT (0) to the console group!
        # Use OpenProcess + GetExitCodeProcess cleanly instead.
        import ctypes

        kernel32 = ctypes.windll.kernel32
        process_query_limited_information = 0x1000
        still_active = 259
        handle = kernel32.OpenProcess(process_query_limited_information, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


class BentoRegistry:
    """File-backed atomic registry at <bento_home>/registry.json with live HTTP health verification."""

    def __init__(self, registry_path: str | Path | None = None) -> None:
        self.path = Path(registry_path) if registry_path else (get_bento_home() / "registry.json")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def _read_raw(self) -> dict[str, BentoAppManifest]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        out: dict[str, BentoAppManifest] = {}
        if isinstance(data, dict):
            for app_id, raw in data.items():
                try:
                    out[app_id] = BentoAppManifest.model_validate(raw)
                except Exception:
                    continue
        return out

    def _write_raw(self, entries: dict[str, BentoAppManifest]) -> None:
        serialized = {k: v.model_dump() for k, v in sorted(entries.items())}
        atomic_write_text(self.path, json.dumps(serialized, indent=2) + "\n")

    def register(self, manifest: BentoAppManifest) -> BentoAppManifest:
        manifest.updated_at = utc_now_iso()
        with self._lock:
            entries = self._read_raw()
            entries[manifest.app_id] = manifest
            self._write_raw(entries)
        return manifest

    def unregister(self, app_id: str) -> bool:
        with self._lock:
            entries = self._read_raw()
            removed = entries.pop(app_id, None) is not None
            if removed:
                self._write_raw(entries)
            return removed

    def get(self, app_id: str) -> BentoAppManifest | None:
        with self._lock:
            return self._read_raw().get(app_id)

    def list_registered(self, prune_dead_pids: bool = False) -> list[BentoAppManifest]:
        with self._lock:
            entries = self._read_raw()
            if prune_dead_pids:
                alive = {k: v for k, v in entries.items() if _pid_alive(v.pid)}
                if len(alive) != len(entries):
                    self._write_raw(alive)
                entries = alive
            return list(entries.values())

    def discover_peers(
        self,
        verify_health: bool = True,
        timeout: float = 1.5,
        exclude_app_id: str = "",
    ) -> list[BentoPeerStatus]:
        """Return all registered Bento apps with optional live HTTP /api/health probe."""
        manifests = [m for m in self.list_registered(prune_dead_pids=False) if m.app_id != exclude_app_id]
        results: list[BentoPeerStatus] = []
        if not verify_health:
            return [BentoPeerStatus(manifest=m, online=_pid_alive(m.pid)) for m in manifests]

        with httpx.Client(timeout=timeout) as client:
            for m in manifests:
                t0 = time.perf_counter()
                try:
                    r = client.get(f"{m.base_url.rstrip('/')}/api/health")
                    dt_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    if r.status_code == 200:
                        results.append(BentoPeerStatus(manifest=m, online=True, latency_ms=dt_ms))
                    else:
                        results.append(
                            BentoPeerStatus(
                                manifest=m,
                                online=False,
                                latency_ms=dt_ms,
                                error=f"HTTP {r.status_code}",
                            )
                        )
                except Exception as exc:
                    results.append(BentoPeerStatus(manifest=m, online=False, error=str(exc)))
        return results


def sync_compat_registry_snapshot(
    bento_home: str | Path | None = None,
    *,
    registry: BentoRegistry | None = None,
) -> Path:
    """`compat_v0_bridge`: project a read-only `registry.json` snapshot under `bento_home`."""
    home = Path(bento_home).resolve() if bento_home is not None else get_bento_home()
    reg = registry or BentoRegistry(registry_path=home / "registry.json")
    with reg._lock:
        entries = reg._read_raw()
        reg._write_raw(entries)
    return reg.path

