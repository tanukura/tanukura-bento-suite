"""`/t tensor …`: tanukura-tensor model control from inside Code Puppy.

Code Puppy's process never imports tanukura-tensor (separate venv, separate deps). Status
comes from the status service via `TensorFeed`; everything else runs the
`tanukura-tensor` CLI from its own venv, hidden (no console window):

  /t tensor [status]                        live table (same data as the drawer)
  /t tensor models [--refresh]              catalog: what is on disk where, and which engine can load it
  /t tensor plan <model> [target|auto]      dry-run swap: preflight + exact steps + approval command
  /t tensor swap <model> [target] --execute --confirm-stop <running>
                                            starts the real swap in the background (log in state/ops);
                                            the drawer dot goes yellow, then green when ready
  /t tensor unload <target> [--execute --confirm-stop <target>]
  /t tensor temp c|f                        temperature unit for the drawer and dashboard
  /t tensor services start|stop|status      the two local services (hidden, no console window);
                                            they also start by themselves when the drawer opens

The CLI enforces the gates (--execute, preflight, --confirm-stop); this wrapper only
passes arguments through, so a real swap is never one keystroke away.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from tanukura_bento.code_puppy import tensor_feed

HOME_ENV = "TANUKURA_TENSOR_HOME"
_HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DETACHED = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

USAGE = __doc__.split("\n\n")[2].rstrip() if __doc__ else ""


def tensor_home() -> Path:
    """$TANUKURA_TENSOR_HOME, else a sibling checkout, else where `tanukura-tensor-addon` puts it."""
    env = os.environ.get(HOME_ENV)
    if env:
        return Path(env)
    sibling = Path(__file__).resolve().parents[3].parent / "tanukura-tensor"
    addon = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share") / "Tanukura" / "tanukura-tensor"
    return sibling if sibling.exists() or not addon.exists() else addon


def tensor_exe(home: Path | None = None) -> Path:
    home = home or tensor_home()
    win = home / ".venv" / "Scripts" / "tanukura-tensor.exe"
    return win if sys.platform == "win32" else home / ".venv" / "bin" / "tanukura-tensor"


def _run(argv: list[str], timeout: float = 180.0) -> str:
    exe = tensor_exe()
    if not exe.exists():
        return f"狸 tanukura-tensor CLI not found at {exe} (set {HOME_ENV})"
    try:
        done = subprocess.run([str(exe), *argv], capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, creationflags=_HIDDEN, cwd=str(tensor_home()))
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"狸 tanukura-tensor {argv[0]} failed: {type(exc).__name__}"
    return (done.stdout + (("\n" + done.stderr) if done.stderr.strip() else "")).strip()


def _spawn(argv: list[str]) -> str:
    """Long-running real swap: detached + hidden, output to state/ops/<ts>.log."""
    exe = tensor_exe()
    if not exe.exists():
        return f"狸 tanukura-tensor CLI not found at {exe} (set {HOME_ENV})"
    log = tensor_home() / "state" / "ops" / f"{argv[0]}-{time.strftime('%Y%m%d-%H%M%S')}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "w", encoding="utf-8") as out:
        subprocess.Popen([str(exe), *argv], stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                         creationflags=_HIDDEN | _DETACHED, cwd=str(tensor_home()))
    return f"狸 started: tanukura-tensor {' '.join(argv)}\n  log: {log}\n  watch the drawer: yellow = loading, green = ready"


def _supervisor_snapshot() -> dict | None:
    """This window's service state, once the drawer has started them (creating nothing)."""
    try:
        from tanukura_tui import tensor_supervisor

        running = tensor_supervisor.current()
        return running.snapshot() if running is not None else None
    except Exception:  # noqa: BLE001 - a drawer that never opened is not an error
        return None


def format_status(snap: dict | None, error: str, unit: str, supervisor: dict | None = None) -> str:
    if not snap:
        rows = tensor_feed.status_lines(None, error, supervisor)
        return "\n".join(f"狸 {r['timestamp']} {r['source']:<8} {r['message']}" for r in rows)
    lines = [f"狸 tanukura-tensor · temps in °{unit}"]
    rows = tensor_feed.node_rows(snap, unit)
    w = max([10] + [len(r["name"]) for r in rows])  # discovered hostnames vary in length
    for r in rows:
        lines.append(f"  {r['dot']:<6} {r['name']:<{w}} {r['status']:<12} {r['model_id'][:30]:<30} "
                     f"dec {r['decode_fmt']:>7}  pre {r['prefill_fmt']:>7}  {r['temp_fmt']:>6}")
    lines += [f"  {e['timestamp']} {e['source']:<8} {e['message']}" for e in tensor_feed.status_lines(snap, error, supervisor)]
    return "\n".join(lines)


def handle_tensor_command(args: Sequence[str], *, run: Callable[[list[str]], str] = _run,
                          spawn: Callable[[list[str]], str] = _spawn, feed: tensor_feed.TensorFeed | None = None,
                          on_unit: Callable[[str], None] | None = None) -> str:
    args = list(args)
    sub = (args[0].lower() if args else "status")
    rest = args[1:]
    if sub in ("help", "-h", "--help", "?"):
        return USAGE
    if sub == "status":
        f = feed or tensor_feed.TensorFeed(timeout_s=1.0)
        return format_status(f.poll(force=True), f.error, tensor_feed.load_temp_unit(), _supervisor_snapshot())
    if sub == "services":
        verb = (rest[0].lower() if rest else "status")
        if verb not in ("start", "stop", "restart", "status", "ensure"):
            return "Usage: /t tensor services start|stop|status"
        return run(["services", verb, *rest[1:]])  # flags such as --persistent pass straight through
    if sub in ("models", "catalog"):
        return run(["catalog", *(["--refresh"] if "--refresh" in rest else [])])
    if sub == "temp":
        unit = (rest[0].upper()[:1] if rest else "")
        if unit not in ("C", "F"):
            return "Usage: /t tensor temp c|f"
        tensor_feed.save_temp_unit(unit)
        if on_unit:
            on_unit(unit)
        return f"狸 tensor temperatures in °{unit}"
    if sub in ("plan", "swap", "load"):
        pos = [a for a in rest if not a.startswith("--")]
        if not pos:
            return "Usage: /t tensor plan <model> [<target>|auto]"
        model, target = pos[0], (pos[1] if len(pos) > 1 else "auto")
        flags = [a for a in rest if a.startswith("--")]
        argv = ["swap", target, model]
        if sub != "plan" and "--execute" in flags:
            if "--confirm-stop" in rest:
                i = rest.index("--confirm-stop")
                argv += ["--execute", "--confirm-stop", rest[i + 1] if i + 1 < len(rest) else ""]
            else:
                argv += ["--execute"]
            return spawn(argv)
        return run(argv)
    if sub == "unload":
        if not rest:
            return "Usage: /t tensor unload <target> [--execute --confirm-stop <target>]"
        argv = ["unload", *rest]
        return spawn(argv) if "--execute" in rest else run(argv)
    return USAGE
