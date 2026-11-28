"""Python-ABI-isolated Tanukura Cartridge Runtime, schema introspection & subprocess worker bridge.

Eliminates Python minor-version / `.pyd` C-extension ABI mismatches across hosts:
- `read_venv_python_abi` / `is_venv_abi_compatible`: Never injects foreign `.venv` `site-packages`
  into an in-process host unless `(major, minor)` matches `sys.version_info[:2]`.
- `discover_runtime_python`: Locates the healthiest self-contained Tanukura Python interpreter
  (with `uv` self-healing fallback if a `.venv` is ever deleted or rebuilt).
- `invoke_tool_via_isolated_worker`: Executes any cartridge tool in the dedicated Tanukura Runtime
  subprocess when a host runs a different Python version or lacks compiled native wheels (`resvg_py`,
  `Pillow`, `cryptography`), preserving multimodal `image/png` `BinaryContent` end-to-end!
"""

from __future__ import annotations

import base64
import contextlib
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import types
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Union, get_args, get_origin, get_type_hints

from tanukura_bento.manifest import get_bento_home

INSTALLATION_METADATA_NAME = "installation.json"
_VERSION_RE = re.compile(r"^version(?:_info)?\s*=\s*(\d+)\.(\d+)", re.MULTILINE)


@dataclass(frozen=True)
class RegisteredCartridgeTool:
    """Introspected metadata and callable for one Tanukura cartridge tool."""

    name: str
    cartridge_id: str
    cartridge_name: str
    func: Callable[..., Any]
    is_vision: bool
    description: str
    input_schema: dict[str, Any]


def installation_metadata_path(bento_home: Path | None = None) -> Path:
    """Return `%APPDATA%/tanukura/bento/installation.json` (or platform equivalent)."""
    base = bento_home if bento_home is not None else get_bento_home()
    return base / INSTALLATION_METADATA_NAME


def read_installation_metadata(bento_home: Path | None = None) -> dict[str, Any]:
    """Read persisted workspace roots written by `bento install`, if present."""
    path = installation_metadata_path(bento_home)
    if not path.exists():
        return {}
    try:
        raw = path.read_text(encoding="utf-8").strip()
        data = json.loads(raw) if raw else {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def venv_python_executable(venv_dir: Path) -> Path:
    """Return the platform-appropriate Python executable inside `venv_dir`."""
    if os.name == "nt":
        win_py = venv_dir / "Scripts" / "python.exe"
        if win_py.exists():
            return win_py
    posix_py = venv_dir / "bin" / "python"
    if posix_py.exists():
        return posix_py
    return venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def venv_site_packages_dirs(venv_dir: Path, abi: tuple[int, int] | None = None) -> list[Path]:
    """Return candidate `site-packages` directories inside `venv_dir`."""
    maj, min_v = abi if abi is not None else (sys.version_info.major, sys.version_info.minor)
    candidates = [
        venv_dir / "Lib" / "site-packages",
        venv_dir / "lib" / f"python{maj}.{min_v}" / "site-packages",
    ]
    return [p for p in candidates if p.exists()]


def read_venv_python_abi(venv_dir: Path) -> tuple[int, int] | None:
    """Read `(major, minor)` Python ABI of `venv_dir` from `pyvenv.cfg` in <0.1ms (zero subprocess)."""
    cfg_file = venv_dir / "pyvenv.cfg"
    if not cfg_file.exists():
        return None
    try:
        text = cfg_file.read_text(encoding="utf-8", errors="replace")
        m = _VERSION_RE.search(text)
        if m:
            return int(m.group(1)), int(m.group(2))
    except Exception:
        return None
    return None


def is_venv_abi_compatible(
    venv_dir: Path,
    host_abi: tuple[int, int] | None = None,
) -> bool:
    """Return `True` ONLY when `venv_dir`'s `(major, minor)` ABI strictly matches `host_abi`."""
    target_abi = host_abi if host_abi is not None else (sys.version_info.major, sys.version_info.minor)
    venv_abi = read_venv_python_abi(venv_dir)
    if venv_abi is None:
        return False
    return venv_abi == target_abi


def probe_python_abi(python_exe: Path) -> tuple[int, int] | None:
    """Determine `(major, minor)` for `python_exe` via parent `pyvenv.cfg` or fast `-c` probe."""
    if not python_exe.exists():
        return None
    # Check standard `.venv/Scripts/python.exe` or `.venv/bin/python` parent first
    for parent in (python_exe.parent.parent, python_exe.parent):
        abi = read_venv_python_abi(parent)
        if abi is not None:
            return abi
    try:
        proc = subprocess.run(
            [str(python_exe), "-c", "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if proc.returncode == 0 and "." in proc.stdout.strip():
            a, b = proc.stdout.strip().split(".", 1)
            return int(a), int(b)
    except Exception:
        pass
    return None


def discover_runtime_python(
    *,
    bento_root: Path | None = None,
    tools_root: Path | None = None,
) -> dict[str, Any]:
    """Locate the dedicated Tanukura Cartridge Runtime Python interpreter & `uv` fallback."""
    from tanukura_bento.code_puppy.catalog import get_bento_suite_root, get_monorepo_root

    b_root = (bento_root or get_bento_suite_root()).resolve()
    t_root = (tools_root or get_monorepo_root()).resolve()
    uv_exe = shutil.which("uv")

    candidates: list[tuple[str, Path]] = []
    env_py = os.environ.get("TANUKURA_RUNTIME_PYTHON", "").strip()
    if env_py:
        candidates.append(("env:TANUKURA_RUNTIME_PYTHON", Path(env_py).resolve()))

    # Prefer `tanukura-tools/.venv` first because it houses native imaging/CAD/audio wheels (`resvg_py`, `Pillow`)
    candidates.append(("tanukura-tools-venv", venv_python_executable(t_root / ".venv")))
    candidates.append(("tanukura-bento-venv", venv_python_executable(b_root / ".venv")))
    candidates.append(("current-interpreter", Path(sys.executable).resolve()))

    chosen_source = "current-interpreter"
    chosen_exe = Path(sys.executable).resolve()
    chosen_abi: tuple[int, int] | None = (sys.version_info.major, sys.version_info.minor)

    for label, exe_path in candidates:
        if exe_path.exists():
            abi = probe_python_abi(exe_path)
            if abi is not None:
                chosen_source = label
                chosen_exe = exe_path
                chosen_abi = abi
                break

    host_abi = (sys.version_info.major, sys.version_info.minor)
    return {
        "python_executable": str(chosen_exe),
        "source": chosen_source,
        "runtime_abi": f"{chosen_abi[0]}.{chosen_abi[1]}" if chosen_abi else "unknown",
        "host_abi": f"{host_abi[0]}.{host_abi[1]}",
        "in_process_abi_match": chosen_abi == host_abi,
        "bento_suite_root": str(b_root),
        "tools_root": str(t_root),
        "uv_executable": uv_exe,
    }


def build_runtime_pythonpath(
    *,
    bento_root: Path | None = None,
    tools_root: Path | None = None,
) -> str:
    """Build `PYTHONPATH` containing pure-Python `src/` trees (`tanukura-bento-suite` + all 8 cartridges)."""
    from tanukura_bento.code_puppy.catalog import CARTRIDGES, get_bento_suite_root, get_monorepo_root

    b_root = (bento_root or get_bento_suite_root()).resolve()
    t_root = (tools_root or get_monorepo_root()).resolve()

    entries: list[str] = []
    b_src = b_root / "src"
    if b_src.exists():
        entries.append(str(b_src))
    tui_src = b_root.parent / "tanukura-tui" / "src"
    if tui_src.exists():
        entries.append(str(tui_src))
    for spec in CARTRIDGES:
        c_src = t_root / spec.id / "src"
        if c_src.exists():
            entries.append(str(c_src))
    return os.pathsep.join(entries)


def install_vision_capture_shim() -> None:
    """Provide a lightweight `pydantic_ai` (`BinaryContent`, `ToolReturn`) shim ONLY if not installed.

    All 8 Tanukura cartridges wrap closed-loop PNG feedback in `pydantic_ai.ToolReturn` +
    `BinaryContent(data=png_bytes, media_type="image/png")` when `pydantic_ai` is importable,
    falling back to dropping `png_bytes` on `ImportError`. Installing this tiny shim inside
    standalone MCP / worker processes preserves 100% of multimodal PNG attachments with zero
    dependency on `pydantic-ai`!
    """
    if "pydantic_ai" in sys.modules:
        return
    try:
        import importlib.util

        if importlib.util.find_spec("pydantic_ai") is not None:
            return
    except Exception:
        pass

    shim_mod = types.ModuleType("pydantic_ai")

    @dataclass
    class BinaryContent:
        data: bytes
        media_type: str = "image/png"

    @dataclass
    class ToolReturn:
        return_value: Any
        content: list[Any] | None = None
        metadata: dict[str, Any] | None = None

    shim_mod.BinaryContent = BinaryContent  # type: ignore[attr-defined]
    shim_mod.ToolReturn = ToolReturn  # type: ignore[attr-defined]
    sys.modules["pydantic_ai"] = shim_mod


def extract_tool_output_and_images(raw_result: Any) -> tuple[Any, list[tuple[bytes, str]]]:
    """Unwrap `ToolReturn` (either real `pydantic_ai.ToolReturn` or our shim) into `(json_val, images)`."""
    images: list[tuple[bytes, str]] = []
    val = raw_result

    if hasattr(raw_result, "return_value") and hasattr(raw_result, "content"):
        val = raw_result.return_value
        for item in getattr(raw_result, "content", None) or ():
            data = getattr(item, "data", None)
            mime = getattr(item, "media_type", "image/png")
            if isinstance(data, (bytes, bytearray)) and data:
                images.append((bytes(data), str(mime or "image/png")))

    return _make_json_serializable(val), images


def _make_json_serializable(obj: Any) -> Any:
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, (bytes, bytearray)):
        return {"byte_length": len(obj)}
    if isinstance(obj, dict):
        return {str(k): _make_json_serializable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [_make_json_serializable(v) for v in obj]
    if hasattr(obj, "model_dump"):
        with contextlib.suppress(Exception):
            return _make_json_serializable(obj.model_dump(mode="json"))
    return str(obj)


# ---------------------------------------------------------------------------
# Clean MCP JSON Schema Introspection for Cartridge Callables
# ---------------------------------------------------------------------------


def _annotation_to_json_schema(tp: Any) -> dict[str, Any]:
    """Convert a Python type hint into a clean, strict MCP-compatible JSON Schema node."""
    if tp is Any or tp is inspect.Parameter.empty:
        return {}
    if tp is str or tp is Path:
        return {"type": "string"}
    if tp is bool:
        return {"type": "boolean"}
    if tp is int:
        return {"type": "integer"}
    if tp is float:
        return {"type": "number"}
    if tp is type(None):
        return {"type": "null"}

    origin = get_origin(tp)
    args = get_args(tp)

    if origin is Literal:
        vals = [v for v in args if v is not None]
        if vals:
            inferred_t = "string" if all(isinstance(v, str) for v in vals) else (
                "integer" if all(isinstance(v, int) and not isinstance(v, bool) for v in vals) else None
            )
            node: dict[str, Any] = {"enum": list(vals)}
            if inferred_t:
                node["type"] = inferred_t
            return node

    if origin in (Union, types.UnionType):
        non_none = [a for a in args if a is not type(None)]
        if len(non_none) == 1:
            return _annotation_to_json_schema(non_none[0])
        sub_schemas = [_annotation_to_json_schema(a) for a in non_none]
        # Collapse `int | float` cleanly to `{"type": "number"}`
        types_only = {s.get("type") for s in sub_schemas if set(s.keys()) == {"type"}}
        if types_only == {"integer", "number"}:
            return {"type": "number"}
        return {"anyOf": [s for s in sub_schemas if s]} if any(sub_schemas) else {}

    if origin in (list, tuple, set, frozenset) or tp in (list, tuple):
        item_schema = _annotation_to_json_schema(args[0]) if args else {}
        return {"type": "array", "items": item_schema} if item_schema else {"type": "array"}

    if origin is dict or tp is dict:
        return {"type": "object"}

    return {"type": "string"}


def _parse_docstring_param_descriptions(doc: str) -> tuple[str, dict[str, str]]:
    """Extract summary description and `Args:` parameter descriptions from Google-style docstrings."""
    if not doc:
        return "", {}
    cleaned = inspect.cleandoc(doc)
    lines = cleaned.splitlines()
    summary_lines: list[str] = []
    param_descs: dict[str, str] = {}
    in_args = False
    cur_param: str | None = None

    for ln in lines:
        stripped = ln.strip()
        if stripped in ("Args:", "Arguments:", "Parameters:"):
            in_args = True
            cur_param = None
            continue
        if stripped in ("Returns:", "Raises:", "Examples:", "Notes:") and in_args:
            in_args = False
            cur_param = None
            continue
        if not in_args:
            if not param_descs and (summary_lines or stripped):
                summary_lines.append(stripped)
            continue
        if not stripped:
            continue
        m = re.match(r"^([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:\([^)]*\))?\s*:\s*(.+)$", stripped)
        if m:
            cur_param = m.group(1)
            param_descs[cur_param] = m.group(2).strip()
        elif cur_param and ln.startswith(("    ", "\t")):
            param_descs[cur_param] = f"{param_descs[cur_param]} {stripped}"

    summary = "\n".join(summary_lines).strip()
    # Keep tool descriptions concise (~350 chars max) so 56 tools stay token-efficient
    if len(summary) > 380:
        first_para = summary.split("\n\n", 1)[0].strip()
        summary = first_para[:380]
    return summary, param_descs


def build_json_schema_for_callable(fn: Callable[..., Any]) -> tuple[str, dict[str, Any]]:
    """Return `(description, mcp_input_schema)` for `fn`."""
    doc_summary, param_docs = _parse_docstring_param_descriptions(inspect.getdoc(fn) or "")
    sig = inspect.signature(fn)
    try:
        hints = get_type_hints(fn)
    except Exception:
        hints = {}

    properties: dict[str, Any] = {}
    required: list[str] = []

    for p_name, param in sig.parameters.items():
        if p_name in ("self", "cls") or param.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        prop = dict(_annotation_to_json_schema(hints.get(p_name, param.annotation)))
        if p_name in param_docs:
            prop["description"] = param_docs[p_name]
        if param.default is inspect.Parameter.empty:
            required.append(p_name)
        elif param.default is not None and isinstance(param.default, (str, int, float, bool)):
            prop["default"] = param.default
        properties[p_name] = prop

    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
    }
    if required:
        schema["required"] = required
    return doc_summary or f"Execute `{fn.__name__}`.", schema


def collect_all_cartridge_tools(
    *,
    puppy_home: Path | None = None,
    only_enabled: bool = False,
) -> dict[str, RegisteredCartridgeTool]:
    """Load and introspect cartridge tools (all 56, or filtered to currently enabled cartridges)."""
    from tanukura_bento.code_puppy.catalog import (
        CARTRIDGES,
        ensure_monorepo_paths,
        load_cartridge_plugin_module,
        load_config,
    )

    install_vision_capture_shim()
    ensure_monorepo_paths()
    cfg = load_config(puppy_home) if only_enabled else {}
    enabled_map = cfg.get("enabled_cartridges", {})

    collected: dict[str, RegisteredCartridgeTool] = {}

    class _CaptureTarget:
        def __init__(self) -> None:
            self.items: list[tuple[str, Callable[..., Any], dict[str, Any]]] = []

        def tool_plain(self, *, name: str, metadata: dict[str, Any] | None = None) -> Callable[[Any], Any]:
            def _dec(fn: Callable[..., Any]) -> Callable[..., Any]:
                self.items.append((name, fn, dict(metadata or {})))
                return fn

            return _dec

    for spec in CARTRIDGES:
        if only_enabled and not enabled_map.get(spec.id, spec.default_enabled):
            continue
        try:
            mod = load_cartridge_plugin_module(spec)
        except Exception:
            continue

        reg_fn = getattr(mod, "register_tools_on_target", None)
        if callable(reg_fn):
            cap = _CaptureTarget()
            reg_fn(cap)
            for t_name, fn, meta in cap.items:
                if t_name in collected:
                    continue
                desc, schema = build_json_schema_for_callable(fn)
                collected[t_name] = RegisteredCartridgeTool(
                    name=t_name,
                    cartridge_id=spec.id,
                    cartridge_name=spec.name,
                    func=fn,
                    is_vision=bool(meta.get("code_mode_native", False)),
                    description=f"[{spec.name}] {desc}",
                    input_schema=schema,
                )
        else:
            tool_fns = getattr(mod, "TOOL_FUNCTIONS", None)
            if isinstance(tool_fns, dict):
                for t_name, fn in tool_fns.items():
                    if t_name in collected:
                        continue
                    desc, schema = build_json_schema_for_callable(fn)
                    is_vis = not t_name.endswith(("_standards_info", "_ontology_and_standards"))
                    collected[t_name] = RegisteredCartridgeTool(
                        name=t_name,
                        cartridge_id=spec.id,
                        cartridge_name=spec.name,
                        func=fn,
                        is_vision=is_vis,
                        description=f"[{spec.name}] {desc}",
                        input_schema=schema,
                    )

    return collected


# ---------------------------------------------------------------------------
# Cross-Python-Version Subprocess Isolation Bridge
# ---------------------------------------------------------------------------


def invoke_tool_via_isolated_worker(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    puppy_home: Path | None = None,
    timeout_sec: float = 120.0,
) -> tuple[Any, list[tuple[bytes, str]]]:
    """Execute `tool_name` inside the dedicated Tanukura Runtime Python process (zero ABI coupling)."""
    rt = discover_runtime_python()
    py_exe = rt["python_executable"]
    t_root = Path(rt["tools_root"])
    b_root = Path(rt["bento_suite_root"])

    env = dict(os.environ)
    py_path = build_runtime_pythonpath(bento_root=b_root, tools_root=t_root)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{py_path}{os.pathsep}{existing_pp}" if existing_pp else py_path
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.setdefault("TANUKURA_TOOLS_ROOT", str(t_root))
    if puppy_home is not None:
        env["TANUKURA_PUPPY_HOME"] = str(puppy_home)

    cmd = [py_exe, "-m", "tanukura_bento.runtime", "--worker-call"]
    if not Path(py_exe).exists() and rt.get("uv_executable"):
        cmd = [str(rt["uv_executable"]), "run", "--directory", str(t_root), "python", "-m", "tanukura_bento.runtime", "--worker-call"]

    payload = json.dumps({"tool": tool_name, "arguments": arguments})
    proc = subprocess.run(
        cmd,
        input=payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=timeout_sec,
        check=False,
    )
    if proc.returncode != 0:
        err_msg = proc.stderr.strip() or proc.stdout.strip() or f"Worker exited with code {proc.returncode}"
        return {"ok": False, "tool": tool_name, "error": err_msg}, []

    resp = json.loads(proc.stdout)
    images: list[tuple[bytes, str]] = []
    for img_entry in resp.get("images", ()):
        raw_b64 = img_entry.get("data", "")
        mime = img_entry.get("mimeType", "image/png")
        if raw_b64:
            images.append((base64.b64decode(raw_b64), mime))
    return resp.get("result"), images


def _run_worker_call_cli() -> int:
    """Subprocess entrypoint: reads `{"tool": ..., "arguments": ...}` on stdin, writes JSON on stdout."""
    real_stdout = sys.stdout
    try:
        raw_in = sys.stdin.read()
        req = json.loads(raw_in) if raw_in.strip() else {}
        tool_name = str(req.get("tool", ""))
        arguments = req.get("arguments") or {}

        # Redirect any stray library stdout prints to stderr so stdout stays pure JSON!
        with contextlib.redirect_stdout(sys.stderr):
            tools = collect_all_cartridge_tools(only_enabled=False)
            if tool_name not in tools:
                out_obj = {
                    "result": {"ok": False, "tool": tool_name, "error": f"Unknown tool: {tool_name!r}"},
                    "images": [],
                }
            else:
                raw_res = tools[tool_name].func(**arguments)
                val, imgs = extract_tool_output_and_images(raw_res)
                out_obj = {
                    "result": val,
                    "images": [
                        {"data": base64.b64encode(b).decode("ascii"), "mimeType": m}
                        for b, m in imgs
                    ],
                }
        real_stdout.write(json.dumps(out_obj, ensure_ascii=False) + "\n")
        real_stdout.flush()
        return 0
    except Exception as exc:
        real_stdout.write(
            json.dumps(
                {
                    "result": {"ok": False, "error_type": type(exc).__name__, "error": str(exc)},
                    "images": [],
                }
            )
            + "\n"
        )
        real_stdout.flush()
        return 0


def main(argv: list[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    if "--worker-call" in args:
        return _run_worker_call_cli()
    if "--doctor" in args:
        info = discover_runtime_python()
        tools = collect_all_cartridge_tools(only_enabled=False)
        info["discovered_tools"] = len(tools)
        print(json.dumps(info, indent=2))
        return 0
    print(json.dumps(discover_runtime_python(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
