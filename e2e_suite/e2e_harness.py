"""Shared opaque-box E2E test harness for the Tanukura Bento ecosystem (Waves A-D).

CRITICAL PYTEST RULE: This module's filename matches `e2e_*.py`.
Do NOT define or import any top-level symbol starting with `test_` or `Test` here.
"""

from __future__ import annotations

import asyncio
import collections
import importlib.util
import inspect
import io
import json
import os
import queue
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

import fastapi.testclient as _fastapi_testclient
import httpx
from pydantic import BaseModel
from rich.console import Console

# ---------------------------------------------------------------------------
# Host environment snapshots captured at import time (before IsolatedBentoEnv)
# ---------------------------------------------------------------------------
_HOST_HOME = Path.home()
_HOST_APPDATA = Path(os.environ.get("APPDATA", str(_HOST_HOME / "AppData" / "Roaming")))
_HOST_LOCALAPPDATA = Path(os.environ.get("LOCALAPPDATA", str(_HOST_HOME / "AppData" / "Local")))

# ---------------------------------------------------------------------------
# 1. Workspace & 12-Repository Discovery
# ---------------------------------------------------------------------------
BENTO_SUITE_ROOT: Path = Path(__file__).resolve().parents[1]
TANUKURA_ROOT: Path = BENTO_SUITE_ROOT.parent
TOOLS_ROOT: Path = TANUKURA_ROOT / "tanukura-tools"
CODE_PUPPY_REF_ROOT: Path = TANUKURA_ROOT.parent / "code_puppy" / "repo"

ALL_12_REPOS: tuple[str, ...] = (
    "key-keep",
    "model-mapper",
    "pr-proctor",
    "stream-steward",
    "tanukura-bento-suite",
    "tanukura-git",
    "tanukura-sockets",
    "tanukura-suite-private",
    "tanukura-tools",
    "tanukura-tui",
    "tanukura-web",
    "web-weaver",
)

REPO_ALIASES: dict[str, tuple[str, ...]] = {
    "key-keep": ("key-keep", "savage-keys"),
    "savage-keys": ("key-keep", "savage-keys"),
    "web-weaver": ("web-weaver", "savage-web"),
    "savage-web": ("web-weaver", "savage-web"),
    "model-mapper": ("model-mapper",),
    "pr-proctor": ("pr-proctor",),
    "stream-steward": ("stream-steward",),
    "tanukura-bento-suite": ("tanukura-bento-suite",),
    "tanukura-git": ("tanukura-git",),
    "tanukura-sockets": ("tanukura-sockets",),
    "tanukura-suite-private": ("tanukura-suite-private",),
    "tanukura-tools": ("tanukura-tools",),
    "tanukura-tui": ("tanukura-tui",),
    "tanukura-web": ("tanukura-web",),
}

_PACKAGE_SRC_CANDIDATES: dict[str, tuple[str, ...]] = {
    "key-keep": ("key_keep", "savage_keys"),
    "savage-keys": ("key_keep", "savage_keys"),
    "web-weaver": ("web_weaver", "savage_web"),
    "savage-web": ("web_weaver", "savage_web"),
    "tanukura-bento-suite": ("tanukura_bento",),
    "model-mapper": ("model_mapper",),
    "pr-proctor": ("pr_proctor",),
    "stream-steward": ("stream_steward",),
    "tanukura-tui": ("tanukura_tui",),
}


def resolve_repo_path(name: str) -> Path:
    """Resolve any of the 12 TANUKURA repo names (including WB-04 aliases) to its directory."""
    candidates = REPO_ALIASES.get(name, (name,))
    for candidate in candidates:
        path = TANUKURA_ROOT / candidate
        if path.is_dir():
            return path
        tools_path = TOOLS_ROOT / candidate
        if tools_path.is_dir():
            return tools_path
    raise FileNotFoundError(
        f"Repository {name!r} not found under {TANUKURA_ROOT} or {TOOLS_ROOT} (checked {candidates})"
    )


def resolve_tool_path(tool_name: str) -> Path:
    """Resolve a cartridge directory under `tanukura-tools`."""
    path = TOOLS_ROOT / tool_name
    if path.is_dir():
        return path
    raise FileNotFoundError(f"Tool cartridge {tool_name!r} not found under {TOOLS_ROOT}")


def resolve_package_src(repo_name: str) -> Path:
    """Resolve the active Python package source directory inside a repository.

    Handles both pre- and post-WB-04 layouts (`key_keep`/`savage_keys`, `web_weaver`/`savage_web`),
    `src/<pkg>`, and root-package layouts such as `tanukura-sockets/tanukura`.
    """
    repo_dir = resolve_repo_path(repo_name)
    src_root = repo_dir / "src"

    pkg_candidates = _PACKAGE_SRC_CANDIDATES.get(repo_name)
    if pkg_candidates is None:
        normalized = repo_name.replace("-", "_")
        pkg_candidates = (normalized,)

    if src_root.is_dir():
        for pkg in pkg_candidates:
            candidate = src_root / pkg
            if candidate.is_dir():
                return candidate
        return src_root

    for pkg in (*pkg_candidates, "tanukura"):
        candidate = repo_dir / pkg
        if candidate.is_dir():
            return candidate

    return repo_dir


def _venv_python(venv_dir: Path) -> Path | None:
    if os.name == "nt":
        candidate = venv_dir / "Scripts" / "python.exe"
    else:
        candidate = venv_dir / "bin" / "python"
    return candidate if candidate.is_file() else None


def repo_python_executable(repo_name: str = "tanukura-bento-suite") -> Path:
    """Return the Python interpreter for `repo_name`, falling back to `tanukura-bento-suite/.venv`."""
    repo_dir = resolve_repo_path(repo_name)
    direct = _venv_python(repo_dir / ".venv")
    if direct is not None:
        return direct
    suite_venv = _venv_python(BENTO_SUITE_ROOT / ".venv")
    if suite_venv is not None:
        return suite_venv
    return Path(sys.executable)


def code_puppy_1_0_python() -> Path | None:
    """Locate the installed `code-puppy==1.0.0` uv tool Python interpreter, if available."""
    candidates: list[Path] = []
    if os.name == "nt":
        candidates.extend(
            [
                _HOST_APPDATA / "uv" / "tools" / "code-puppy" / "Scripts" / "python.exe",
                _HOST_HOME / "AppData" / "Roaming" / "uv" / "tools" / "code-puppy" / "Scripts" / "python.exe",
            ]
        )
    else:
        candidates.extend(
            [
                _HOST_HOME / ".local" / "share" / "uv" / "tools" / "code-puppy" / "bin" / "python",
                _HOST_HOME / ".local" / "uv" / "tools" / "code-puppy" / "bin" / "python",
            ]
        )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def pax_env_pythonpath() -> Path | None:
    """Return `site-packages` of the `code-puppy==1.0.0` (`pydantic-ai-pax==0.75.0`) tool env."""
    py = code_puppy_1_0_python()
    if py is None:
        return None
    if os.name == "nt":
        sp = py.parent.parent / "Lib" / "site-packages"
        return sp if sp.is_dir() else None
    for candidate in (py.parent.parent / "lib").glob("python*/site-packages"):
        if candidate.is_dir():
            return candidate
    return None


# ---------------------------------------------------------------------------
# 2. Port Allocation & IsolatedBentoEnv
# ---------------------------------------------------------------------------
def find_free_port(host: str = "127.0.0.1") -> int:
    """Allocate an ephemeral unused TCP loopback port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def _clear_bento_auth_cache() -> None:
    mod = sys.modules.get("tanukura_bento.auth")
    if mod is not None:
        cache = getattr(mod, "_cache", None)
        if isinstance(cache, dict):
            cache.clear()


class IsolatedBentoEnv:
    """Context manager isolating Bento/Code Puppy state, home dirs, XDG paths, and tokens."""

    def __init__(
        self,
        root_dir: Path | None = None,
        *,
        set_token_env: bool = True,
        token: str | None = None,
        clear_llm_keys: bool = False,
    ) -> None:
        if root_dir is None:
            self.root = Path(tempfile.mkdtemp(prefix="bento_e2e_")).resolve()
            self._owns_root = True
        else:
            self.root = Path(root_dir).resolve()
            self.root.mkdir(parents=True, exist_ok=True)
            self._owns_root = False

        self.bento_home = self.root / "bento_home"
        self.home = self.root / "home"
        self.appdata = self.root / "appdata"
        self.localappdata = self.root / "localappdata"
        self.xdg_config = self.root / "xdg_config"
        self.xdg_data = self.root / "xdg_data"
        self.xdg_state = self.root / "xdg_state"
        self.xdg_cache = self.root / "xdg_cache"
        self.puppy_home = self.xdg_config / "code_puppy"
        self.workspace = self.root / "workspace"
        self.tmp_dir = self.root / "tmp"

        for directory in (
            self.bento_home,
            self.home,
            self.appdata,
            self.localappdata,
            self.xdg_config,
            self.xdg_data,
            self.xdg_state,
            self.xdg_cache,
            self.puppy_home,
            self.workspace,
            self.tmp_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

        self.token: str = token if token is not None else secrets.token_urlsafe(32)
        self.set_token_env = set_token_env
        self.clear_llm_keys = clear_llm_keys
        self._saved_environ: dict[str, str] | None = None
        self._applied_env: dict[str, str] = self._build_env_overrides()

    def _build_env_overrides(self) -> dict[str, str]:
        overrides = {
            "TANUKURA_BENTO_HOME": str(self.bento_home),
            "BENTO_HOME": str(self.bento_home),
            "TANUKURA_PUPPY_HOME": str(self.puppy_home),
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "APPDATA": str(self.appdata),
            "LOCALAPPDATA": str(self.localappdata),
            "XDG_DATA_HOME": str(self.xdg_data),
            "XDG_STATE_HOME": str(self.xdg_state),
            "XDG_CONFIG_HOME": str(self.xdg_config),
            "XDG_CACHE_HOME": str(self.xdg_cache),
            "CODE_PUPPY_NO_SPLASH": "1",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "TMPDIR": str(self.tmp_dir),
            "TEMP": str(self.tmp_dir),
            "TMP": str(self.tmp_dir),
        }
        if self.set_token_env:
            overrides["BENTO_TOKEN"] = self.token
        return overrides

    @property
    def env(self) -> dict[str, str]:
        """Return a complete subprocess-ready environment dictionary."""
        merged = dict(os.environ)
        merged.update(self._applied_env)
        if not self.set_token_env:
            merged.pop("BENTO_TOKEN", None)
        if self.clear_llm_keys:
            for key in _LLM_KEY_ENV_VARS:
                merged.pop(key, None)
        return merged

    def headers(
        self,
        *,
        host: str | None = None,
        origin: str | None = None,
        extra: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        """Build `X-Bento-Token` auth headers scoped to this isolated environment."""
        return make_auth_headers(self.token, host=host, origin=origin, extra=extra)

    def alloc_port(self, host: str = "127.0.0.1") -> int:
        """Allocate a free loopback port."""
        return find_free_port(host=host)

    def write_auth_token(self) -> Path:
        """Persist `self.token` into `<bento_home>/auth.token`."""
        token_file = self.bento_home / "auth.token"
        token_file.write_text(self.token + "\n", encoding="utf-8")
        return token_file

    def enter(self) -> IsolatedBentoEnv:
        self._saved_environ = dict(os.environ)
        os.environ.update(self._applied_env)
        if not self.set_token_env:
            os.environ.pop("BENTO_TOKEN", None)
        if self.clear_llm_keys:
            for key in _LLM_KEY_ENV_VARS:
                os.environ.pop(key, None)
        _clear_bento_auth_cache()
        return self

    def cleanup(self) -> None:
        _clear_bento_auth_cache()
        if self._saved_environ is not None:
            os.environ.clear()
            os.environ.update(self._saved_environ)
            self._saved_environ = None
        if self._owns_root and self.root.exists():
            shutil.rmtree(self.root, ignore_errors=True)

    def __enter__(self) -> IsolatedBentoEnv:
        return self.enter()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.cleanup()


# ---------------------------------------------------------------------------
# 3. Subprocess CLI Runner
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CliResult:
    returncode: int
    stdout: str
    stderr: str
    argv: tuple[str, ...]
    duration_ms: float


def _active_package_name(repo_name: str, candidates: tuple[str, ...]) -> str:
    repo_dir = resolve_repo_path(repo_name)
    src_dir = repo_dir / "src"
    for pkg in candidates:
        if (src_dir / pkg).is_dir():
            return pkg
    return candidates[-1]


def run_cli(
    args: Sequence[str],
    *,
    repo: str = "tanukura-bento-suite",
    module: str | None = None,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    stdin_text: str | None = None,
    timeout: float = 30.0,
) -> CliResult:
    """Execute a CLI command in a repo's Python environment without relying on global shims.

    Translates `bento ...` to `<venv>/python -m tanukura_bento.cli ...` so the broken
    global `bento.exe` shim is never invoked, and injects `PYTHONPATH` for `.venv`-less repos.
    """
    arg_list = list(args)
    effective_repo = repo
    if module is None and repo == "tanukura-bento-suite" and arg_list:
        if arg_list[0] in ("key-keep", "savage-keys"):
            effective_repo = "key-keep"
        elif arg_list[0] in ("web-weaver", "savage-web"):
            effective_repo = "web-weaver"

    repo_dir = resolve_repo_path(effective_repo)
    python_exe = repo_python_executable(effective_repo)

    if module is not None:
        argv = [str(python_exe), "-m", module, *arg_list]
    elif arg_list and arg_list[0] == "bento":
        argv = [str(python_exe), "-m", "tanukura_bento.cli", *arg_list[1:]]
    elif arg_list and arg_list[0] == "tanukura-mcp":
        argv = [str(python_exe), "-m", "tanukura_bento.cli", "mcp", *arg_list[1:]]
    elif arg_list and arg_list[0] in ("key-keep", "savage-keys"):
        pkg = _active_package_name("key-keep", ("key_keep", "savage_keys"))
        argv = [
            str(python_exe),
            "-c",
            f"import sys, {pkg}.cli as m; sys.argv[0]={arg_list[0]!r}; raise SystemExit(m.main() or 0)",
            *arg_list[1:],
        ]
    elif arg_list and arg_list[0] in ("web-weaver", "savage-web"):
        pkg = _active_package_name("web-weaver", ("web_weaver", "savage_web"))
        argv = [
            str(python_exe),
            "-c",
            f"import sys, {pkg}.cli as m; sys.argv[0]={arg_list[0]!r}; raise SystemExit(m.main() or 0)",
            *arg_list[1:],
        ]
    elif arg_list and arg_list[0] in ("python", "python3"):
        argv = [str(python_exe), *arg_list[1:]]
    else:
        argv = [str(python_exe), *arg_list]

    run_env = dict(os.environ)
    if env is not None:
        run_env.update(env)
    run_env["PYTHONUTF8"] = "1"
    run_env["PYTHONIOENCODING"] = "utf-8"

    has_own_venv = _venv_python(repo_dir / ".venv") is not None
    if not has_own_venv:
        extra_paths: list[str] = []
        src_dir = repo_dir / "src"
        if src_dir.is_dir():
            extra_paths.append(str(src_dir))
        else:
            extra_paths.append(str(repo_dir))
        if effective_repo in ("web-weaver", "savage-web"):
            key_keep_src = resolve_repo_path("key-keep") / "src"
            if key_keep_src.is_dir():
                extra_paths.append(str(key_keep_src))
        existing_pp = run_env.get("PYTHONPATH", "")
        if existing_pp:
            extra_paths.append(existing_pp)
        run_env["PYTHONPATH"] = os.pathsep.join(extra_paths)

    t0 = time.perf_counter()
    completed = subprocess.run(
        argv,
        cwd=str(cwd or repo_dir),
        env=run_env,
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    duration_ms = (time.perf_counter() - t0) * 1000.0
    return CliResult(
        returncode=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
        argv=tuple(argv),
        duration_ms=duration_ms,
    )


# ---------------------------------------------------------------------------
# 4. tanukura-wire/v1 Framing & WireRpcClient
# ---------------------------------------------------------------------------
MAX_FRAME_BYTES: int = 16 * 1024 * 1024
WIRE_CONTENT_TYPE: str = "application/vnd.tanukura.rpc+json; charset=utf-8"
BENTO_ERR_PROTOCOL_CORRUPTION: int = -32090

_HEADER_LINE_RE = re.compile(r"^[A-Za-z0-9-]+:\s*.*$")


class WireProtocolError(ValueError):
    """Raised when `tanukura-wire/v1` framing or JSON-RPC handshake invariants fail."""

    def __init__(self, message: str, *, code: int = BENTO_ERR_PROTOCOL_CORRUPTION, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def make_bento_meta(
    *,
    wire_version: str = "1.0",
    tenant_id: str = "tnt_e2e",
    workspace_id: str = "ws_e2e",
    workflow_run_id: str | None = None,
    parent_receipt_id: str | None = None,
    traceparent: str | None = None,
    deadline_epoch_ms: int | None = None,
    idempotency_key: str | None = None,
    taint_level: str = "TRUSTED_USER",
    capability_token: str = "",
    stream: bool = False,
) -> dict[str, Any]:
    """Build mandatory `_bento` context metadata for `tanukura-wire/v1` requests."""
    meta: dict[str, Any] = {
        "wire_version": wire_version,
        "tenant_id": tenant_id,
        "workspace_id": workspace_id,
        "workflow_run_id": workflow_run_id or f"run_{secrets.token_hex(6)}",
        "parent_receipt_id": parent_receipt_id,
        "traceparent": traceparent or f"00-{secrets.token_hex(16)}-{secrets.token_hex(8)}-01",
        "deadline_epoch_ms": deadline_epoch_ms if deadline_epoch_ms is not None else int(time.time() * 1000) + 30_000,
        "idempotency_key": idempotency_key or f"idem_{secrets.token_hex(8)}",
        "taint_level": taint_level,
        "capability_token": capability_token,
    }
    if stream:
        meta["stream"] = True
    return meta


build_bento_envelope = make_bento_meta


def frame_message(
    payload: Mapping[str, Any],
    *,
    max_bytes: int = MAX_FRAME_BYTES,
    include_content_type: bool = True,
) -> bytes:
    """Encode a JSON-RPC 2.0 object into a `tanukura-wire/v1` `Content-Length` frame."""
    body = json.dumps(dict(payload), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body) > max_bytes:
        raise WireProtocolError(
            f"Outbound frame size {len(body)} exceeds max_bytes={max_bytes}",
            code=BENTO_ERR_PROTOCOL_CORRUPTION,
        )
    header = f"Content-Length: {len(body)}\r\n"
    if include_content_type:
        header += f"Content-Type: {WIRE_CONTENT_TYPE}\r\n"
    header += "\r\n"
    return header.encode("ascii") + body


def _validate_incomplete_header_buffer(buf: bytes) -> None:
    if len(buf) > 8192:
        raise WireProtocolError("Header exceeds 8 KiB limit", code=BENTO_ERR_PROTOCOL_CORRUPTION)
    try:
        text = buf.decode("ascii")
    except UnicodeDecodeError as exc:
        raise WireProtocolError("Non-ASCII bytes in wire frame header", code=BENTO_ERR_PROTOCOL_CORRUPTION) from exc

    lines = text.split("\n")
    for complete_line in lines[:-1]:
        stripped = complete_line.rstrip("\r")
        if stripped and not _HEADER_LINE_RE.match(stripped):
            raise WireProtocolError(
                f"Corrupt wire header line: {stripped!r}",
                code=BENTO_ERR_PROTOCOL_CORRUPTION,
            )
    tail = lines[-1].rstrip("\r")
    if tail:
        first_char = tail[0]
        if first_char in "{[\"'":
            raise WireProtocolError(
                f"Unframed JSON or garbage on wire stream: {tail[:64]!r}",
                code=BENTO_ERR_PROTOCOL_CORRUPTION,
            )
        if ":" in tail:
            if not _HEADER_LINE_RE.match(tail):
                raise WireProtocolError(
                    f"Malformed partial header: {tail!r}",
                    code=BENTO_ERR_PROTOCOL_CORRUPTION,
                )
        else:
            if not re.fullmatch(r"[A-Za-z0-9-]+", tail):
                raise WireProtocolError(
                    f"Non-header stdout pollution detected: {tail[:64]!r}",
                    code=BENTO_ERR_PROTOCOL_CORRUPTION,
                )


def parse_framed_messages(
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
        if len(header_bytes) > 8192:
            raise WireProtocolError("Wire header exceeds 8 KiB", code=BENTO_ERR_PROTOCOL_CORRUPTION)
        try:
            header_text = header_bytes.decode("ascii")
        except UnicodeDecodeError as exc:
            raise WireProtocolError("Non-ASCII wire header", code=BENTO_ERR_PROTOCOL_CORRUPTION) from exc

        headers: dict[str, str] = {}
        for line in header_text.split("\r\n"):
            if not line or not _HEADER_LINE_RE.match(line):
                raise WireProtocolError(
                    f"Invalid wire header line: {line!r}",
                    code=BENTO_ERR_PROTOCOL_CORRUPTION,
                )
            key, _, val = line.partition(":")
            headers[key.strip().lower()] = val.strip()

        raw_length = headers.get("content-length")
        if raw_length is None or not raw_length.isdigit():
            raise WireProtocolError(
                f"Missing or invalid Content-Length header: {raw_length!r}",
                code=BENTO_ERR_PROTOCOL_CORRUPTION,
            )
        content_length = int(raw_length)
        if content_length > max_bytes:
            raise WireProtocolError(
                f"Frame Content-Length {content_length} exceeds max_bytes={max_bytes}",
                code=BENTO_ERR_PROTOCOL_CORRUPTION,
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
                code=BENTO_ERR_PROTOCOL_CORRUPTION,
            ) from exc

        if not isinstance(decoded, dict):
            raise WireProtocolError(
                "Wire frame JSON payload must be a JSON object",
                code=BENTO_ERR_PROTOCOL_CORRUPTION,
            )
        messages.append(decoded)
        offset = body_end

    return messages, bytes(buf[offset:])


class WireRpcClient:
    """`tanukura-wire/v1` JSON-RPC 2.0 client over subprocess stdio or raw streams."""

    def __init__(
        self,
        *,
        proc: subprocess.Popen[bytes] | None = None,
        reader: Any = None,
        writer: Any = None,
        max_bytes: int = MAX_FRAME_BYTES,
    ) -> None:
        self.proc = proc
        self._reader = proc.stdout if proc is not None else reader
        self._writer = proc.stdin if proc is not None else writer
        if self._reader is None or self._writer is None:
            raise ValueError("WireRpcClient requires either `proc` or both `reader` and `writer`")
        self.max_bytes = max_bytes
        self._next_id = 1
        self._id_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._msg_queue: queue.Queue[dict[str, Any] | Exception | None] = queue.Queue()
        self._unread_notifications: collections.deque[dict[str, Any]] = collections.deque()
        self._pending: dict[int | str, dict[str, Any]] = {}
        self._buffer = bytearray()
        self._closed = False
        self._reader_thread = threading.Thread(target=self._read_loop, daemon=True)
        self._reader_thread.start()

    @classmethod
    def spawn(
        cls,
        cmd: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
        max_bytes: int = MAX_FRAME_BYTES,
    ) -> WireRpcClient:
        run_env = dict(os.environ)
        if env is not None:
            run_env.update(env)
        run_env["PYTHONUTF8"] = "1"
        run_env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.Popen(
            list(cmd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(cwd) if cwd is not None else None,
            env=run_env,
        )
        return cls(proc=proc, max_bytes=max_bytes)

    def _read_chunk(self) -> bytes:
        reader = self._reader
        if hasattr(reader, "read1"):
            return reader.read1(65536)
        if hasattr(reader, "fileno"):
            try:
                return os.read(reader.fileno(), 65536)
            except (io.UnsupportedOperation, OSError):
                pass
        return reader.read(65536)

    def _read_loop(self) -> None:
        try:
            while not self._closed:
                chunk = self._read_chunk()
                if not chunk:
                    if self._buffer:
                        self._msg_queue.put(
                            WireProtocolError(
                                "EOF reached with incomplete wire frame",
                                code=BENTO_ERR_PROTOCOL_CORRUPTION,
                            )
                        )
                    self._msg_queue.put(None)
                    return
                self._buffer.extend(chunk)
                msgs, remainder = parse_framed_messages(bytes(self._buffer), max_bytes=self.max_bytes)
                self._buffer = bytearray(remainder)
                for msg in msgs:
                    self._msg_queue.put(msg)
        except Exception as exc:
            self._msg_queue.put(exc)

    def _alloc_id(self) -> int:
        with self._id_lock:
            req_id = self._next_id
            self._next_id += 1
            return req_id

    def _send_raw(self, payload: Mapping[str, Any]) -> None:
        frame = frame_message(payload, max_bytes=self.max_bytes)
        with self._write_lock:
            self._writer.write(frame)
            self._writer.flush()

    def recv_message(self, timeout: float = 10.0) -> dict[str, Any]:
        """Receive the next parsed JSON-RPC message from the wire stream."""
        if self._unread_notifications:
            return self._unread_notifications.popleft()
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out after {timeout}s waiting for wire message")
            try:
                item = self._msg_queue.get(timeout=remaining)
            except queue.Empty as exc:
                raise TimeoutError(f"Timed out after {timeout}s waiting for wire message") from exc
            if item is None:
                raise EOFError("Wire stream closed (EOF)")
            if isinstance(item, Exception):
                raise item
            return item

    def send_notification(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        bento_meta: Mapping[str, Any] | None = None,
        include_bento: bool = True,
    ) -> None:
        payload_params = dict(params or {})
        msg: dict[str, Any] = {
            "jsonrpc": "2.0",
            "method": method,
            "params": payload_params,
        }
        if include_bento:
            msg["_bento"] = dict(bento_meta) if bento_meta is not None else make_bento_meta()
        self._send_raw(msg)

    def send_request(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        req_id: int | str | None = None,
        bento_meta: Mapping[str, Any] | None = None,
        include_bento: bool = True,
        wait: bool = True,
        timeout: float = 10.0,
    ) -> dict[str, Any] | int | str:
        assigned_id = req_id if req_id is not None else self._alloc_id()
        payload_params = dict(params or {})
        msg: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": assigned_id,
            "method": method,
            "params": payload_params,
        }
        if include_bento:
            msg["_bento"] = dict(bento_meta) if bento_meta is not None else make_bento_meta()
        self._send_raw(msg)
        if not wait:
            return assigned_id
        return self.wait_response(assigned_id, timeout=timeout)

    def wait_response(self, req_id: int | str, *, timeout: float = 10.0) -> dict[str, Any]:
        """Wait for the JSON-RPC response matching `req_id`."""
        if req_id in self._pending:
            return self._pending.pop(req_id)
        deadline = time.monotonic() + timeout
        buffered_notifications: list[dict[str, Any]] = []
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"Timed out waiting for response id={req_id!r}")
                msg = self.recv_message(timeout=remaining)
                msg_id = msg.get("id")
                if msg_id == req_id and ("result" in msg or "error" in msg):
                    return msg
                if msg_id is not None and ("result" in msg or "error" in msg):
                    self._pending[msg_id] = msg
                else:
                    buffered_notifications.append(msg)
        finally:
            if buffered_notifications:
                self._unread_notifications.extendleft(reversed(buffered_notifications))

    def handshake(
        self,
        *,
        cartridge_id: str | None = None,
        supported_wire_versions: Sequence[str] = ("1.0",),
        host_nonce: str | None = None,
        assigned_limits: Mapping[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Execute the 3-step `tanukura-wire/v1` worker handshake."""
        nonce = host_nonce or secrets.token_hex(16)
        limits = dict(assigned_limits) if assigned_limits is not None else {"max_frame_bytes": self.max_bytes}
        resp = self.send_request(
            "bento.worker.initialize",
            {
                "supported_wire_versions": list(supported_wire_versions),
                "host_nonce": nonce,
                "assigned_limits": limits,
            },
            timeout=timeout,
        )
        assert isinstance(resp, dict)
        if "error" in resp:
            err = resp["error"]
            raise WireProtocolError(
                f"Worker rejected initialize: {err}",
                code=int(err.get("code", BENTO_ERR_PROTOCOL_CORRUPTION)) if isinstance(err, dict) else BENTO_ERR_PROTOCOL_CORRUPTION,
                data=err,
            )
        result = resp.get("result")
        if not isinstance(result, dict):
            raise WireProtocolError("InitializeResult must be a JSON object")
        selected = result.get("selected_wire_version")
        if selected not in supported_wire_versions:
            raise WireProtocolError(
                f"Unsupported selected_wire_version={selected!r} (expected one of {supported_wire_versions})"
            )
        if cartridge_id is not None and result.get("cartridge_id") != cartridge_id:
            raise WireProtocolError(
                f"Expected cartridge_id={cartridge_id!r}, got {result.get('cartridge_id')!r}"
            )
        for required_key in ("cartridge_id", "version", "pid"):
            if required_key not in result:
                raise WireProtocolError(f"InitializeResult missing required key {required_key!r}")

        self.send_notification("bento.worker.initialized", {"host_nonce": nonce})
        return result

    def cancel(self, request_id: int | str, *, reason: str = "CLIENT_CANCEL") -> None:
        """Send a `bento.rpc.cancel` notification for an in-flight request."""
        self.send_notification("bento.rpc.cancel", {"request_id": request_id, "reason": reason})

    def ping(self, *, timeout: float = 3.0) -> dict[str, Any]:
        """Send a `bento.worker.ping` liveness request."""
        resp = self.send_request("bento.worker.ping", {}, timeout=timeout)
        assert isinstance(resp, dict)
        return resp

    def read_stderr(self) -> str:
        """Read captured stderr after process exit (when spawned with `stderr=PIPE`)."""
        if self.proc is None or self.proc.stderr is None:
            return ""
        return self.proc.stderr.read().decode("utf-8", errors="replace")

    def close(self) -> int | None:
        """Close streams and terminate the worker process cleanly."""
        self._closed = True
        try:
            self._writer.close()
        except Exception:
            pass
        rc: int | None = None
        if self.proc is not None:
            try:
                rc = self.proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(self.proc.pid)],
                        capture_output=True,
                        check=False,
                    )
                else:
                    self.proc.terminate()
                try:
                    rc = self.proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    rc = self.proc.wait(timeout=2.0)
        self._reader_thread.join(timeout=1.0)
        return rc

    def __enter__(self) -> WireRpcClient:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


# ---------------------------------------------------------------------------
# 5. Loopback HTTP & FastAPI Helpers
# ---------------------------------------------------------------------------
def _read_active_bento_token() -> str:
    env_tok = os.environ.get("BENTO_TOKEN", "").strip()
    if env_tok:
        return env_tok
    bento_home = os.environ.get("TANUKURA_BENTO_HOME") or os.environ.get("BENTO_HOME")
    if bento_home:
        tok_file = Path(bento_home) / "auth.token"
        if tok_file.is_file():
            return tok_file.read_text(encoding="utf-8").strip()
    return ""


def make_auth_headers(
    token: str | None = None,
    *,
    host: str | None = None,
    origin: str | None = None,
    include_auth: bool = True,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build loopback auth, Host, and Origin headers for Bento FastAPI routes."""
    headers: dict[str, str] = {}
    if include_auth:
        resolved = token if token is not None else _read_active_bento_token()
        if resolved:
            headers["X-Bento-Token"] = resolved
    if host is not None:
        headers["Host"] = host
    if origin is not None:
        headers["Origin"] = origin
    if extra:
        headers.update(extra)
    return headers


def make_test_client(
    app: Any,
    *,
    host: str = "127.0.0.1",
    port: int | None = None,
    base_url: str | None = None,
    raise_server_exceptions: bool = True,
) -> _fastapi_testclient.TestClient:
    """Create a FastAPI `TestClient` defaulting `base_url` to `http://127.0.0.1[:port]`.

    Defaulting to `127.0.0.1` instead of `testserver` satisfies Wave B Host-pinning middleware.
    """
    resolved_base = base_url or (f"http://{host}:{port}" if port is not None else f"http://{host}")
    return _fastapi_testclient.TestClient(
        app,
        base_url=resolved_base,
        raise_server_exceptions=raise_server_exceptions,
    )


asgi_client = make_test_client


def http_request(
    target: _fastapi_testclient.TestClient | str,
    method: str,
    path: str,
    *,
    token: str | None = None,
    include_auth: bool = True,
    host_header: str | None = None,
    origin: str | None = None,
    json: Any = None,
    data: Any = None,
    params: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = 10.0,
) -> httpx.Response:
    """Send an HTTP request to either an in-process `TestClient` or a live `http://127.0.0.1:<port>` server."""
    merged_headers = make_auth_headers(
        token=token,
        host=host_header,
        origin=origin,
        include_auth=include_auth,
        extra=headers,
    )
    if isinstance(target, str):
        url = path if path.startswith(("http://", "https://")) else f"{target.rstrip('/')}/{path.lstrip('/')}"
        with httpx.Client(timeout=timeout) as client:
            return client.request(
                method,
                url,
                json=json,
                data=data,
                params=params,
                headers=merged_headers,
            )

    return target.request(
        method,
        path,
        json=json,
        data=data,
        params=params,
        headers=merged_headers,
    )


def assert_loopback_cors(
    target: _fastapi_testclient.TestClient | str,
    path: str = "/api/bento/manifest",
    *,
    allowed_origin: str = "http://127.0.0.1:8760",
    disallowed_origin: str = "https://evil.example",
    host_header: str | None = None,
) -> None:
    """Assert loopback-only CORS: allows `allowed_origin`, never `*`, rejects `disallowed_origin`."""
    ok_resp = http_request(
        target,
        "GET",
        path,
        include_auth=False,
        host_header=host_header,
        origin=allowed_origin,
    )
    acao_ok = ok_resp.headers.get("access-control-allow-origin")
    assert acao_ok != "*", f"Wildcard CORS forbidden, got {acao_ok!r}"
    assert acao_ok == allowed_origin, f"Expected ACAO={allowed_origin!r}, got {acao_ok!r}"

    bad_resp = http_request(
        target,
        "GET",
        path,
        include_auth=False,
        host_header=host_header,
        origin=disallowed_origin,
    )
    acao_bad = bad_resp.headers.get("access-control-allow-origin")
    assert acao_bad not in ("*", disallowed_origin), (
        f"Disallowed origin {disallowed_origin!r} received ACAO={acao_bad!r}"
    )


def assert_host_pinned(
    target: _fastapi_testclient.TestClient | str,
    path: str = "/api/bento/manifest",
    *,
    evil_host: str = "evil.example",
    trusted_host: str | None = None,
    token: str | None = None,
) -> None:
    """Assert `Host` header pinning rejects untrusted hosts with HTTP 403 and accepts loopback."""
    rejected = http_request(
        target,
        "GET",
        path,
        token=token,
        include_auth=token is not None,
        host_header=evil_host,
    )
    assert rejected.status_code == 403, (
        f"Expected 403 for untrusted Host {evil_host!r}, got {rejected.status_code}: {rejected.text}"
    )

    accepted = http_request(
        target,
        "GET",
        path,
        token=token,
        include_auth=token is not None,
        host_header=trusted_host,
    )
    assert accepted.status_code < 400, (
        f"Expected <400 for trusted Host {trusted_host!r}, got {accepted.status_code}: {accepted.text}"
    )


# ---------------------------------------------------------------------------
# 6. Pure-Python FakePaxHost, FakePluginCatalog, FakeTranscript, FakeSettingsStore
# ---------------------------------------------------------------------------
COMMAND_NAME_RE = re.compile(r"\w[\w-]*")
_ModelT = TypeVar("_ModelT", bound=BaseModel)


def is_legacy_plugin_dir(plugin_dir: Path) -> bool:
    """Match `code_puppy.distribution.is_legacy_plugin`: `register_callbacks.py` beside `__init__.py`."""
    return (plugin_dir / "__init__.py").is_file() and (plugin_dir / "register_callbacks.py").is_file()


class FakeSettingsStore:
    """Pure-Python SQLite `SettingsStore` matching `pydantic_ai_pax==0.75.0` schema."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise ValueError(f"Unsupported settings schema version: {version}")
            conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value_json TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS plugins (id TEXT PRIMARY KEY, declaration TEXT NOT NULL)")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS model_settings (model TEXT PRIMARY KEY, settings_json TEXT NOT NULL)"
            )
            conn.execute("CREATE TABLE IF NOT EXISTS models (name TEXT PRIMARY KEY)")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS kept_worktrees (path TEXT PRIMARY KEY, checkout TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS plugin_requirements (id TEXT PRIMARY KEY, requirements_json TEXT NOT NULL)"
            )
            conn.execute("CREATE TABLE IF NOT EXISTS approved_files (path TEXT PRIMARY KEY, sha256 TEXT NOT NULL)")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS approved_project_settings "
                "(root TEXT NOT NULL, key TEXT NOT NULL, value_json TEXT NOT NULL, PRIMARY KEY (root, key))"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS model_chains (name TEXT PRIMARY KEY, models_json TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS accounts (provider TEXT NOT NULL, profile TEXT NOT NULL, "
                "label TEXT, plugin_login TEXT, position INTEGER NOT NULL, PRIMARY KEY (provider, profile))"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS workspace_trust (path TEXT PRIMARY KEY, trusted INTEGER NOT NULL)"
            )
            conn.execute("PRAGMA user_version = 1")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=5)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @property
    def plugins_dir(self) -> Path:
        return self.path.parent / "plugins"

    def set(self, key: str, value: Any) -> None:
        encoded = json.dumps(value)
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO settings VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json",
                (key, encoded),
            )
            if key == "model" and isinstance(value, str):
                conn.execute("INSERT OR IGNORE INTO models VALUES (?)", (value,))

    def overrides(self) -> dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value_json FROM settings").fetchall()
        return {key: json.loads(val) for key, val in rows}

    def reset(self, key: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM settings WHERE key = ?", (key,))

    def plugins(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT declaration FROM plugins ORDER BY id").fetchall()
        return [json.loads(r[0]) for r in rows]

    def save_plugin(
        self,
        plugin: Mapping[str, Any] | BaseModel,
        *,
        requires: Mapping[str, Any] | None = None,
        overwrite: bool = True,
    ) -> None:
        data = plugin.model_dump(mode="json") if isinstance(plugin, BaseModel) else dict(plugin)
        plugin_id = str(data["id"])
        with self._connect() as conn:
            if not overwrite and conn.execute("SELECT 1 FROM plugins WHERE id = ?", (plugin_id,)).fetchone():
                raise ValueError(f"Plugin {plugin_id} already exists")
            conn.execute(
                "INSERT INTO plugins VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET declaration = excluded.declaration",
                (plugin_id, json.dumps(data)),
            )
            if requires:
                conn.execute(
                    "INSERT INTO plugin_requirements VALUES (?, ?) "
                    "ON CONFLICT(id) DO UPDATE SET requirements_json = excluded.requirements_json",
                    (plugin_id, json.dumps(dict(requires))),
                )

    def delete_plugin(self, plugin_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM plugins WHERE id = ?", (plugin_id,))
            conn.execute("DELETE FROM plugin_requirements WHERE id = ?", (plugin_id,))

    def approve_files(self, digests: Mapping[Path, str]) -> None:
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO approved_files VALUES (?, ?) ON CONFLICT(path) DO UPDATE SET sha256 = excluded.sha256",
                [(str(p), d) for p, d in digests.items()],
            )

    def approved_sha256(self, path: Path) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT sha256 FROM approved_files WHERE path = ?", (str(path),)).fetchone()
        return str(row[0]) if row else None


@dataclass(frozen=True)
class ReloadRecord:
    plugin_name: str
    timestamp_ns: int


class FakePluginCatalog:
    """In-process test double matching `pydantic_ai_pax.plugins.PluginCatalog`."""

    def __init__(
        self,
        *,
        on_reload: Callable[[str], Awaitable[None] | None] | None = None,
        store: FakeSettingsStore | None = None,
    ) -> None:
        self._on_reload = on_reload
        self._store = store
        self._plugins: dict[str, dict[str, Any]] = {}
        self.reload_calls: list[ReloadRecord] = []
        self.reloaded_names: list[str] = []
        self.enabled_names: list[str] = []
        self.disabled_names: list[str] = []

    def register(
        self,
        name: str,
        *,
        enabled: bool = True,
        settings_menu: Any = None,
        side_panels: tuple[Any, ...] = (),
        settings: dict[str, Any] | None = None,
    ) -> None:
        self._plugins[name] = {
            "id": name,
            "name": name,
            "enabled": enabled,
            "settings_menu": settings_menu,
            "side_panels": tuple(side_panels),
            "settings": dict(settings or {}),
        }

    def listing(self) -> list[dict[str, Any]]:
        return [dict(v) for v in self._plugins.values()]

    async def enable(self, name: str) -> None:
        entry = self._plugins.setdefault(name, {"id": name, "name": name, "settings": {}, "side_panels": ()})
        entry["enabled"] = True
        self.enabled_names.append(name)

    async def disable(self, name: str) -> None:
        entry = self._plugins.setdefault(name, {"id": name, "name": name, "settings": {}, "side_panels": ()})
        entry["enabled"] = False
        self.disabled_names.append(name)

    async def reload(self, name: str) -> None:
        self.reload_calls.append(ReloadRecord(plugin_name=name, timestamp_ns=time.time_ns()))
        self.reloaded_names.append(name)
        if self._on_reload is not None:
            res = self._on_reload(name)
            if inspect.isawaitable(res):
                await res

    async def save_settings(self, name: str, settings: BaseModel) -> None:
        dumped = settings.model_dump(mode="json", by_alias=True)
        entry = self._plugins.setdefault(name, {"id": name, "name": name, "enabled": True, "side_panels": ()})
        entry["settings"] = dumped
        if self._store is not None:
            self._store.save_plugin({"id": name, "factory": name, "settings": dumped})

    def settings_menu(self, name: str) -> Any | None:
        entry = self._plugins.get(name)
        return entry.get("settings_menu") if entry else None

    def side_panels(self) -> dict[str, tuple[Any, ...]]:
        return {name: tuple(entry.get("side_panels", ())) for name, entry in self._plugins.items()}

    async def edit_settings(self, name: str, edit: Callable[[Any], Awaitable[Any]]) -> Any:
        entry = self._plugins.setdefault(name, {"id": name, "name": name, "enabled": True, "settings": {}, "side_panels": ()})
        updated = await edit(entry.get("settings", {}))
        entry["settings"] = updated
        return updated


class FakeTranscript:
    """In-process test double matching `pydantic_ai_pax.plugins.Transcript`."""

    def __init__(
        self,
        *,
        messages: Sequence[Any] = (),
        model: Any = None,
        conversation_id: str | None = None,
        title: str | None = None,
    ) -> None:
        self._messages = list(messages)
        self._model = model
        self.conversation_id = conversation_id or f"conv_{secrets.token_hex(6)}"
        self.title = title or "E2E Session"
        self.resumed_ids: list[str] = []

    @property
    def messages(self) -> list[Any]:
        return list(self._messages)

    def replace_messages(self, messages: Sequence[Any]) -> None:
        self._messages = list(messages)

    async def commit_messages(self, messages: Sequence[Any]) -> None:
        self._messages = list(messages)

    async def resolved_model(self) -> Any:
        return self._model

    async def resume(self, conversation_id: str, *, allow_other_workspace: bool = False) -> str:
        self.conversation_id = conversation_id
        self.resumed_ids.append(conversation_id)
        return conversation_id


class FakePaxHost:
    """Pure-Python drop-in test double matching `pydantic_ai_pax.plugins.PluginHost` (`0.75.0`)."""

    def __init__(
        self,
        *,
        name: str = "tanukura",
        settings: dict[str, Any] | None = None,
        workspace: Path | Callable[[], Path] | None = None,
        settings_database: Path | None = None,
        store: FakeSettingsStore | None = None,
        console: Console | None = None,
        commands: Any | None = None,
        plugins: FakePluginCatalog | None = None,
        conversation: FakeTranscript | None = None,
        setting_values: dict[str, Any] | None = None,
        session_id: str | None = None,
        status: Any = None,
        sessions: Any = None,
        live: Any = None,
        default_model: Callable[[], Awaitable[Any]] | None = None,
        default_model_name: Callable[[], Awaitable[str | None]] | None = None,
        resolve_model: Callable[[str], Awaitable[Any]] | None = None,
        model_settings: Callable[[str], Any] | None = None,
        on_reload: Callable[[str], Awaitable[None] | None] | None = None,
        persist_settings: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.name = name
        self._settings: dict[str, Any] = dict(settings or {})
        self._workspace_source = workspace if workspace is not None else Path.cwd()
        self.settings_database = settings_database or (store.path if store is not None else None)
        self.store = store
        self._console_buffer = io.StringIO()
        self.console = console or Console(file=self._console_buffer, force_terminal=False, width=120)
        self.commands = commands
        self.plugins = plugins or FakePluginCatalog(on_reload=on_reload, store=store)
        self.conversation = conversation or FakeTranscript()
        self._setting_values: dict[str, Any] = dict(setting_values or {})
        self._session_id = session_id or f"sess_{secrets.token_hex(6)}"
        self.status = status
        self.sessions = sessions
        self.live = live
        self._default_model = default_model
        self._default_model_name = default_model_name
        self._resolve_model = resolve_model
        self._model_settings = model_settings
        self._persist_settings = persist_settings
        self._requirements: dict[str, tuple[str, ...]] = {}

        self.submitted_prompts: list[str] = []
        self.sent_inputs: list[tuple[str, tuple[Any, ...]]] = []
        self.interrupted: bool = False
        self._registered_commands: dict[str, Any] = {}

    async def resolve_model(self, name: str) -> Any:
        """Resolve a model ID, saved chain, or account (pass-through when no resolver is configured)."""
        return await self._resolve_model(name) if self._resolve_model is not None else name

    def model_settings(self, name: str) -> Any | None:
        """Return defaults/saved settings for a model or chain, or `None` when unconfigured."""
        return self._model_settings(name) if self._model_settings is not None else None

    async def default_model(self) -> Any | None:
        """Return the model a new session starts with, or `None` when unconfigured."""
        return None if self._default_model is None else await self._default_model()

    async def default_model_name(self) -> str | None:
        """Return the name of `default_model`, or `None` when unconfigured."""
        return None if self._default_model_name is None else await self._default_model_name()

    @property
    def workspace(self) -> Path:
        return self._workspace_source() if callable(self._workspace_source) else self._workspace_source

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def tasks(self) -> None:
        return None

    @property
    def requirements(self) -> dict[str, tuple[str, ...]]:
        return dict(self._requirements)

    @property
    def console_output(self) -> str:
        return self._console_buffer.getvalue()

    def settings(
        self,
        model: type[_ModelT],
        /,
        *,
        requires: Mapping[str, Iterable[str]] | None = None,
    ) -> _ModelT:
        if requires is not None:
            model_fields = getattr(model, "model_fields", {})
            known = {
                name
                for k, info in model_fields.items()
                for name in (k, getattr(info, "alias", None))
                if name
            }
            unknown = set(requires.keys()) - known
            if unknown:
                raise ValueError(
                    f"Unknown settings field(s) {sorted(unknown)!r} in requires for {model.__name__}"
                )
            for key, tags in requires.items():
                self._requirements[key] = tuple(tags)
        return model.model_validate(self._settings)

    def save_settings(self, settings: BaseModel, /) -> None:
        saved = settings.model_dump(mode="json", by_alias=True)
        type(settings).model_validate(saved)
        self._settings = dict(saved)
        if self._persist_settings is not None:
            self._persist_settings(dict(saved))
        if self.store is not None:
            self.store.save_plugin({"id": self.name, "factory": self.name, "settings": dict(saved)})

    def setting(self, key: str, /) -> Any:
        if key not in self._setting_values:
            raise KeyError(key)
        return self._setting_values[key]

    def submit_prompt(self, text: str, /) -> None:
        self.submitted_prompts.append(text)

    def send_input(self, text: str, /, *, images: Sequence[Any] = ()) -> None:
        self.sent_inputs.append((text, tuple(images)))

    def interrupt(self) -> bool:
        self.interrupted = True
        return True

    def register_commands(self, commands: Sequence[Any]) -> None:
        for cmd in commands:
            name = getattr(cmd, "name", None)
            if not isinstance(name, str) or not COMMAND_NAME_RE.fullmatch(name):
                raise ValueError(f"Invalid Pax command name: {name!r}")
            self._registered_commands[name] = cmd

    async def complete(self, text: str, /) -> list[str]:
        return self.complete_text(text)

    def complete_text(self, text: str, commands: Sequence[Any] | None = None) -> list[str]:
        cmd_map = (
            {c.name: c for c in commands}
            if commands is not None
            else dict(self._registered_commands)
        )
        stripped = text.lstrip("/")
        parts = stripped.split()
        if not parts:
            return sorted(cmd_map.keys())
        cmd_name = parts[0]
        if len(parts) == 1 and not text.endswith(" "):
            return [name for name in cmd_map if name.startswith(cmd_name)]
        cmd = cmd_map.get(cmd_name)
        if cmd is None:
            return []
        args = parts[1:]
        if text.endswith(" "):
            args.append("")
        completer = getattr(cmd, "complete", None)
        if completer is None:
            return []
        return list(completer(args))

    def command_menu(self, name: str, /) -> Any | None:
        cmd = self._registered_commands.get(name)
        if cmd is None:
            return None
        menu_fn = getattr(cmd, "menu", None)
        return menu_fn() if callable(menu_fn) else None

    @asynccontextmanager
    async def full_screen(self) -> AsyncGenerator[None, None]:
        yield

    def validate_commands(self, plugin: Any) -> list[Any]:
        commands = list(plugin.get_commands())
        for cmd in commands:
            name = getattr(cmd, "name", None)
            if not isinstance(name, str) or not COMMAND_NAME_RE.fullmatch(name):
                raise ValueError(f"Command name {name!r} violates Pax regex {COMMAND_NAME_RE.pattern!r}")
        self.register_commands(commands)
        return commands

    async def run_command(self, plugin: Any, raw_cmd: str) -> str:
        commands = {c.name: c for c in plugin.get_commands()}
        stripped = raw_cmd.strip().lstrip("/")
        parts = stripped.split()
        if not parts:
            raise ValueError("Empty command")
        cmd_name, args = parts[0], parts[1:]
        cmd = commands.get(cmd_name)
        if cmd is None:
            raise KeyError(f"Unknown command {cmd_name!r} (registered: {sorted(commands)})")
        if not COMMAND_NAME_RE.fullmatch(cmd_name):
            raise ValueError(f"Command name {cmd_name!r} violates Pax regex")
        result = cmd.handler(args)
        if inspect.isawaitable(result):
            result = await result
        return str(result)

    def complete_command(self, plugin: Any, raw_text: str) -> list[str]:
        return self.complete_text(raw_text, commands=list(plugin.get_commands()))

    @staticmethod
    def check_settings_menu_space_cycling(menu: Any) -> dict[str, bool]:
        """Verify `FieldRow(choices=...)` Space-cycling rule from `pydantic_ai_pax/plugins/menus.py:176-177`."""
        source = getattr(menu, "source", None)
        if source is None:
            return {}
        actions = getattr(menu, "actions", {}) or {}
        menus = getattr(menu, "menus", {}) or {}
        result: dict[str, bool] = {}
        for row in source.rows():
            choices = tuple(getattr(row, "choices", ()) or ())
            key = row.key
            result[key] = len(choices) > 1 and key not in actions and key not in menus
        return result


def make_fake_pax_host(
    tmp_path: Path | None = None,
    *,
    name: str = "tanukura",
    settings: dict[str, Any] | None = None,
    workspace: Path | None = None,
    store: FakeSettingsStore | None = None,
    on_reload: Callable[[str], Awaitable[None] | None] | None = None,
) -> FakePaxHost:
    """Construct an isolated `FakePaxHost` backed by a temporary `FakeSettingsStore`."""
    base = Path(tmp_path) if tmp_path is not None else Path(tempfile.mkdtemp(prefix="pax_host_"))
    resolved_store = store or FakeSettingsStore(base / "config.db")
    resolved_ws = workspace or (base / "workspace")
    resolved_ws.mkdir(parents=True, exist_ok=True)
    return FakePaxHost(
        name=name,
        settings=settings,
        workspace=resolved_ws,
        settings_database=resolved_store.path,
        store=resolved_store,
        on_reload=on_reload,
    )


# ---------------------------------------------------------------------------
# 7. ExternalCapabilities & Deterministic Offline Fallbacks
# ---------------------------------------------------------------------------
_LLM_KEY_ENV_VARS: tuple[str, ...] = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENROUTER_API_KEY",
    "AZURE_OPENAI_API_KEY",
)


def _which_path(binary: str) -> Path | None:
    found = shutil.which(binary)
    return Path(found) if found else None


@dataclass(frozen=True)
class ExternalCapabilities:
    lean: Path | None
    lake: Path | None
    smolvm: Path | None
    docker: Path | None
    git: Path | None
    uv: Path | None
    code_puppy_python: Path | None
    has_llm_key: bool
    llm_key_names: tuple[str, ...]
    has_display: bool
    has_pyqt5: bool

    @classmethod
    def detect(cls) -> ExternalCapabilities:
        """Probe the real host for external binaries, LLM API keys, GUI display, and PyQt5."""
        present_keys = tuple(k for k in _LLM_KEY_ENV_VARS if os.environ.get(k, "").strip())
        has_display = bool(os.environ.get("DISPLAY", "").strip() or os.environ.get("WAYLAND_DISPLAY", "").strip())
        has_pyqt5 = importlib.util.find_spec("PyQt5") is not None
        return cls(
            lean=_which_path("lean"),
            lake=_which_path("lake"),
            smolvm=_which_path("smolvm"),
            docker=_which_path("docker"),
            git=_which_path("git"),
            uv=_which_path("uv"),
            code_puppy_python=code_puppy_1_0_python(),
            has_llm_key=bool(present_keys),
            llm_key_names=present_keys,
            has_display=has_display,
            has_pyqt5=has_pyqt5,
        )

    def summary_dict(self) -> dict[str, Any]:
        return {
            "lean": str(self.lean) if self.lean else None,
            "lake": str(self.lake) if self.lake else None,
            "smolvm": str(self.smolvm) if self.smolvm else None,
            "docker": str(self.docker) if self.docker else None,
            "git": str(self.git) if self.git else None,
            "uv": str(self.uv) if self.uv else None,
            "code_puppy_python": str(self.code_puppy_python) if self.code_puppy_python else None,
            "has_llm_key": self.has_llm_key,
            "llm_key_names": list(self.llm_key_names),
            "has_display": self.has_display,
            "has_pyqt5": self.has_pyqt5,
        }


@dataclass(frozen=True)
class HeadlessQtEnv:
    env: dict[str, str]
    is_stub: bool = True
    mode: str = "stub"


def headless_qt_env(
    base_env: Mapping[str, str] | None = None,
    *,
    caps: ExternalCapabilities | None = None,
    force_stub: bool = False,
) -> HeadlessQtEnv:
    """Return an offscreen Qt environment ONLY when no live GUI display is available."""
    resolved = caps or ExternalCapabilities.detect()
    if resolved.has_display and not force_stub:
        raise RuntimeError("Live display detected; run Qt tests against real display instead of offscreen stub")
    merged = dict(base_env or os.environ)
    merged["QT_QPA_PLATFORM"] = "offscreen"
    return HeadlessQtEnv(env=merged, is_stub=True, mode="stub")


headless_qt_env.is_stub = True  # type: ignore[attr-defined]


@dataclass(frozen=True)
class MockLeanVerificationResult:
    verified: bool
    violations: tuple[str, ...]
    challenge_theorems: tuple[str, ...]
    solution_theorems: tuple[str, ...]
    is_stub: bool = True
    mode: str = "stub"


_LEAN_FORBIDDEN_RE = re.compile(r"\b(sorry|admit|axiom|native_decide|unsafe)\b")
_LEAN_THEOREM_RE = re.compile(r"(?m)^\s*(?:theorem|lemma)\s+([A-Za-z0-9_']+)")


def mock_lean_verifier(
    challenge_src: str,
    solution_src: str,
    *,
    caps: ExternalCapabilities | None = None,
    force_stub: bool = False,
) -> MockLeanVerificationResult:
    """Deterministic Lean 4 Challenge/Solution fallback verifier gated on absent `lean`/`lake`."""
    resolved = caps or ExternalCapabilities.detect()
    if resolved.lean is not None and resolved.lake is not None and not force_stub:
        raise RuntimeError("Real `lean` and `lake` binaries are available; stub verifier is gated off")

    violations: list[str] = []
    for match in _LEAN_FORBIDDEN_RE.finditer(solution_src):
        violations.append(f"forbidden_token:{match.group(1)}")

    challenge_theorems = tuple(_LEAN_THEOREM_RE.findall(challenge_src))
    solution_theorems = tuple(_LEAN_THEOREM_RE.findall(solution_src))
    for thm in challenge_theorems:
        if thm not in solution_theorems:
            violations.append(f"missing_theorem:{thm}")

    return MockLeanVerificationResult(
        verified=len(violations) == 0 and bool(challenge_theorems),
        violations=tuple(violations),
        challenge_theorems=challenge_theorems,
        solution_theorems=solution_theorems,
        is_stub=True,
        mode="stub",
    )


mock_lean_verifier.is_stub = True  # type: ignore[attr-defined]


@dataclass(frozen=True)
class MockSandboxResult:
    """Result from `mock_smolvm_sandbox`.

    Note: `workdir` is an ephemeral temporary directory that is cleaned up upon return.
    """

    returncode: int
    stdout: str
    stderr: str
    network_egress: str
    taint_level: str
    workdir: Path
    is_stub: bool = True
    mode: str = "stub"


def mock_smolvm_sandbox(
    command: Sequence[str],
    *,
    network_egress: str = "deny_all",
    taint_level: str = "UNTRUSTED_EXTERNAL",
    caps: ExternalCapabilities | None = None,
    force_stub: bool = False,
    timeout: float = 15.0,
) -> MockSandboxResult:
    """Deterministic isolated subprocess sandbox gated on absent `smolvm` and `docker`.

    Runs inside an ephemeral `workdir` (with `TEMP`/`TMP` scoped to `workdir`) that is
    automatically cleaned up before this function returns.
    """
    resolved = caps or ExternalCapabilities.detect()
    if (resolved.smolvm is not None or resolved.docker is not None) and not force_stub:
        raise RuntimeError("Real `smolvm` or `docker` runtime is available; stub sandbox is gated off")

    with tempfile.TemporaryDirectory(prefix="mock_smolvm_") as tmp:
        workdir = Path(tmp)
        sandbox_env = {
            "PATH": os.environ.get("PATH", ""),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
            "TEMP": str(workdir),
            "TMP": str(workdir),
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "TANUKURA_SANDBOX_NETWORK_EGRESS": network_egress,
            "TANUKURA_TAINT_LEVEL": taint_level,
            "HTTP_PROXY": "http://127.0.0.1:0" if network_egress == "deny_all" else "",
            "HTTPS_PROXY": "http://127.0.0.1:0" if network_egress == "deny_all" else "",
        }
        completed = subprocess.run(
            list(command),
            cwd=str(workdir),
            env=sandbox_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return MockSandboxResult(
            returncode=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
            network_egress=network_egress,
            taint_level=taint_level,
            workdir=workdir,
            is_stub=True,
            mode="stub",
        )


mock_smolvm_sandbox.is_stub = True  # type: ignore[attr-defined]


@dataclass
class MockLlmProvider:
    """Deterministic fixed-seed LLM provider stub gated on missing real LLM API keys."""

    responses: tuple[str, ...] | Mapping[str, Any]
    seed: int = 42
    is_stub: bool = True
    mode: str = "stub"
    calls: list[str] = field(default_factory=list)
    _cursor: int = 0

    def complete(self, prompt: str) -> dict[str, Any]:
        self.calls.append(prompt)
        if isinstance(self.responses, Mapping):
            text = str(self.responses.get(prompt, self.responses.get("default", "")))
        else:
            text = self.responses[self._cursor % len(self.responses)] if self.responses else ""
            self._cursor += 1
        return {
            "text": text,
            "seed": self.seed,
            "logprob": -0.05,
            "is_stub": True,
            "mode": "stub",
        }


def mock_llm_provider(
    responses: Sequence[str] | Mapping[str, Any] | None = None,
    *,
    seed: int = 42,
    caps: ExternalCapabilities | None = None,
    force_stub: bool = False,
) -> MockLlmProvider:
    """Return a deterministic LLM provider stub ONLY when no LLM API keys are configured."""
    resolved = caps or ExternalCapabilities.detect()
    if resolved.has_llm_key and not force_stub:
        raise RuntimeError(
            f"Real LLM keys configured ({resolved.llm_key_names}); stub LLM provider is gated off"
        )
    normalized: tuple[str, ...] | Mapping[str, Any] = (
        dict(responses)
        if isinstance(responses, Mapping)
        else tuple(responses if responses is not None else ("deterministic-e2e-response",))
    )
    return MockLlmProvider(responses=normalized, seed=seed, is_stub=True, mode="stub")


mock_llm_provider.is_stub = True  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# 8. Read-Only Git Boundary Inspection Helpers
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class RepoGitBoundary:
    name: str
    path: Path
    branch: str
    dirty_files: tuple[str, ...]
    ahead_of_origin_main: int | None
    local_only_branches: tuple[str, ...]


def _run_git_ro(repo_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_path), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15.0,
        check=False,
    )


def inspect_git_boundary(repo_path: Path, *, name: str | None = None) -> RepoGitBoundary:
    """Strictly read-only inspection of branch, dirty tree, unpushed commits, and local branches."""
    resolved = Path(repo_path).resolve()
    repo_name = name or resolved.name

    branch_res = _run_git_ro(resolved, "rev-parse", "--abbrev-ref", "HEAD")
    branch = branch_res.stdout.strip() if branch_res.returncode == 0 else "UNKNOWN"

    status_res = _run_git_ro(resolved, "status", "--porcelain")
    dirty_files = tuple(
        line for line in status_res.stdout.splitlines() if line.strip()
    ) if status_res.returncode == 0 else ("<git-status-failed>",)

    ahead_res = _run_git_ro(resolved, "rev-list", "--count", "origin/main..HEAD")
    if ahead_res.returncode != 0:
        ahead_res = _run_git_ro(resolved, "rev-list", "--count", "@{u}..HEAD")
    ahead_count: int | None = None
    if ahead_res.returncode == 0:
        raw = ahead_res.stdout.strip()
        if raw.isdigit():
            ahead_count = int(raw)

    refs_res = _run_git_ro(resolved, "for-each-ref", "--format=%(refname:short)", "refs/heads/")
    local_branches = tuple(
        line.strip() for line in refs_res.stdout.splitlines() if line.strip()
    ) if refs_res.returncode == 0 else ()

    return RepoGitBoundary(
        name=repo_name,
        path=resolved,
        branch=branch,
        dirty_files=dirty_files,
        ahead_of_origin_main=ahead_count,
        local_only_branches=local_branches,
    )


def audit_all_git_boundaries(*, include_code_puppy_ref: bool = True) -> dict[str, RepoGitBoundary]:
    """Inspect all 12 `TANUKURA` repositories (plus `code_puppy/repo/` if requested) read-only."""
    report: dict[str, RepoGitBoundary] = {}
    for repo_name in ALL_12_REPOS:
        repo_path = resolve_repo_path(repo_name)
        report[repo_name] = inspect_git_boundary(repo_path, name=repo_name)
    if include_code_puppy_ref and CODE_PUPPY_REF_ROOT.is_dir():
        report["code_puppy_ref"] = inspect_git_boundary(CODE_PUPPY_REF_ROOT, name="code_puppy_ref")
    return report


def run_async(coro: Awaitable[Any]) -> Any:
    """Run a coroutine cleanly in a fresh event loop (for synchronous E2E tests)."""
    return asyncio.run(coro)
