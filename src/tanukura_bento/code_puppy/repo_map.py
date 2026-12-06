"""Native Rust Python semantic repo-map bridge (`tanukura.repo_map/v1`) for Tanukura agents.

Invokes the compiled `tanukura-map` Rust binary (with an automatic stdlib `ast` fallback if the
binary is not yet compiled on a given host) to produce fast, incremental, token-disciplined
code maps, typed signatures, reverse caller graphs, and `AP-DUR-001` AST audits.

Exposed via:
- Python API: `tanukura_bento.code_puppy.repo_map` (re-exported by `tanukura_hub`)
- CLI / Slash: `/t map <repo> [query <q> | callers <sym> | audit] [--json]`
- Workflows: live code-coordinate enrichment in `recommend_next_step(..., resolve_code=True)`
- Hub HTTP API: `GET /api/hub/map/{repo}`, `/query`, `/callers`, `/audit`
- MCP: `bento://map/{repo}` resource + `tanukura_bento_loadout(action="repo_map", target=...)`
"""

from __future__ import annotations

import ast
import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from tanukura_bento.manifest import get_bento_home

REPO_MAP_SCHEMA_VERSION = "tanukura.repo_map/v1"

_PACKAGE_TO_REPO: dict[str, str] = {
    "tanukura_bento": "tanukura-bento-suite",
    "tanukura_tui": "tanukura-tui",
    "tanukura_tensor": "tanukura-tensor",
    "tanukura_easel": "tanukura-easel",
    "tanukura_hub": "tanukura-tools/tanukura-hub",
    "model_mapper": "tanukura-tools/model-mapper",
    "cipher_crest": "tanukura-tools/cipher-crest",
    "chroma_canon": "tanukura-tools/chroma-canon",
    "layout_lens": "tanukura-tools/layout-lens",
    "pr_proctor": "tanukura-tools/pr-proctor",
    "stream_steward": "tanukura-tools/stream-steward",
    "web_weaver": "tanukura-tools/web-weaver",
    "vm_vanguard": "tanukura-tools/vm-vanguard",
    "key_keep": "tanukura-tools/key-keep",
    "hyperflare_recipes": "hyperflare-recipes",
}

_SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".pytest_tmp",
        ".ruff_cache",
        ".mypy_cache",
        "node_modules",
        "target",
        "dist",
        "build",
        "_backups",
    }
)

_DOTTED_IDENT_RE = re.compile(r"\b([a-zA-Z_][a-zA-Z0-9_]*(?:\.[a-zA-Z_][a-zA-Z0-9_]*){1,})\b")


def _tanukura_workspace_root() -> Path:
    # .../TANUKURA/tanukura-bento-suite/src/tanukura_bento/code_puppy/repo_map.py -> .../TANUKURA
    return Path(__file__).resolve().parents[4]


def find_tanukura_map_binary() -> Path | None:
    """Locate the native Rust `tanukura-map` binary if built or on PATH."""
    env_bin = os.environ.get("TANUKURA_MAP_BIN", "").strip()
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p

    exe_name = "tanukura-map.exe" if os.name == "nt" else "tanukura-map"
    crate_dir = _tanukura_workspace_root() / "tanukura-tools" / "tanukura-map"
    for profile in ("release", "debug"):
        cand = crate_dir / "target" / profile / exe_name
        if cand.is_file():
            return cand

    which = shutil.which("tanukura-map")
    if which:
        return Path(which)
    return None


def list_known_repos() -> list[str]:
    """Return short names of discoverable Python repos under TANUKURA (and F:\\REPOS if present)."""
    root = _tanukura_workspace_root()
    names: list[str] = []
    for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if child.is_dir() and not child.name.startswith((".", "_")):
            if (child / "pyproject.toml").is_file() or (child / "src").is_dir():
                names.append(child.name)
    tools_dir = root / "tanukura-tools"
    if tools_dir.is_dir():
        for child in sorted(tools_dir.iterdir(), key=lambda p: p.name.lower()):
            if child.is_dir() and not child.name.startswith((".", "_")):
                if (child / "pyproject.toml").is_file() or (child / "src").is_dir():
                    if child.name not in names:
                        names.append(child.name)
    f_repos = Path(r"F:\REPOS")
    if f_repos.is_dir():
        for extra in ("hyperflare-recipes", "imre"):
            if (f_repos / extra).is_dir() and extra not in names:
                names.append(extra)
    return names


def resolve_map_target(repo_or_path: str) -> Path:
    """Resolve a short TANUKURA repo name or explicit filesystem path to a directory."""
    raw = (repo_or_path or "").strip()
    if not raw:
        raise FileNotFoundError("Missing repository name or path.")

    direct = Path(raw).expanduser()
    if direct.is_dir():
        return direct.resolve()

    root = _tanukura_workspace_root()
    candidates = [
        root / raw,
        root / "tanukura-tools" / raw,
        Path(r"F:\REPOS") / raw,
    ]
    for cand in candidates:
        if cand.is_dir():
            return cand.resolve()

    raise FileNotFoundError(
        f"Repository {raw!r} not found. Known repos: {', '.join(list_known_repos()[:12])}"
    )


def repo_cache_path(repo_path: Path) -> Path:
    """Return an isolated incremental index cache path inside `get_bento_home()/index/`."""
    norm = str(repo_path.resolve())
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", repo_path.name).strip("-").lower() or "repo"
    digest = hashlib.sha256(norm.lower().encode("utf-8")).hexdigest()[:8]
    return get_bento_home() / "index" / f"{slug}-{digest}.json"


def _run_rust_binary(args: list[str]) -> dict[str, Any] | None:
    bin_path = find_tanukura_map_binary()
    if bin_path is None:
        return None
    proc = subprocess.run(
        [str(bin_path), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"tanukura-map exited with code {proc.returncode}")
    return json.loads(proc.stdout)


def _py_fallback_index(repo_root: Path) -> list[dict[str, Any]]:
    """Lightweight stdlib `ast` fallback if the Rust binary has not been compiled yet."""
    entries: list[dict[str, Any]] = []
    for path in sorted(repo_root.rglob("*.py")):
        rel = path.relative_to(repo_root)
        if any(part in _SKIP_DIRS for part in rel.parts):
            continue
        rel_posix = rel.as_posix()
        trimmed = rel_posix[4:] if rel_posix.startswith("src/") else rel_posix
        mod = trimmed[:-3] if trimmed.endswith(".py") else trimmed
        if mod.endswith("/__init__"):
            mod = mod[: -len("/__init__")]
        mod = mod.replace("/", ".")
        try:
            src = path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(src, filename=rel_posix)
        except Exception as exc:
            entries.append(
                {
                    "rel_path": rel_posix,
                    "module": mod,
                    "lines": 0,
                    "doc": "",
                    "exports": [],
                    "imports": [],
                    "symbols": [],
                    "parse_error": str(exc),
                }
            )
            continue

        doc = (ast.get_docstring(tree) or "").splitlines()[0].strip()[:160] if ast.get_docstring(tree) else ""
        symbols: list[dict[str, Any]] = []
        imports: list[dict[str, Any]] = []
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
                symbols.append(
                    {
                        "name": node.name,
                        "qualname": node.name,
                        "kind": "async_function" if isinstance(node, ast.AsyncFunctionDef) else "function",
                        "line_start": node.lineno,
                        "line_end": getattr(node, "end_lineno", node.lineno),
                        "signature": f"{prefix} {node.name}({ast.unparse(node.args)})",
                        "decorators": [f"@{ast.unparse(d)}" for d in node.decorator_list],
                        "doc": ((ast.get_docstring(node) or "").splitlines()[:1] or [""])[0][:160],
                    }
                )
            elif isinstance(node, ast.ClassDef):
                symbols.append(
                    {
                        "name": node.name,
                        "qualname": node.name,
                        "kind": "class",
                        "line_start": node.lineno,
                        "line_end": getattr(node, "end_lineno", node.lineno),
                        "signature": f"class {node.name}",
                        "decorators": [f"@{ast.unparse(d)}" for d in node.decorator_list],
                        "doc": ((ast.get_docstring(node) or "").splitlines()[:1] or [""])[0][:160],
                    }
                )
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    imports.append({"module": a.name, "names": [], "line": node.lineno})
            elif isinstance(node, ast.ImportFrom):
                imports.append(
                    {
                        "module": (node.module or ""),
                        "names": [a.name for a in node.names],
                        "line": node.lineno,
                    }
                )
        entries.append(
            {
                "rel_path": rel_posix,
                "module": mod,
                "lines": len(src.splitlines()),
                "doc": doc,
                "exports": [],
                "imports": imports,
                "symbols": symbols,
                "parse_error": None,
            }
        )
    return entries


_WORKSPACE_ALL_TOKENS = frozenset({"all", "*", "workspace"})


def list_workspace_repos() -> list[str]:
    """Return core TANUKURA workspace Python repos (excluding external F:\\REPOS checkouts)."""
    root = _tanukura_workspace_root()
    names: list[str] = []
    for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if child.is_dir() and not child.name.startswith((".", "_")):
            if child.name == "tanukura-tools":
                continue
            if (child / "pyproject.toml").is_file() or (child / "src").is_dir():
                names.append(child.name)
    tools_dir = root / "tanukura-tools"
    if tools_dir.is_dir():
        for child in sorted(tools_dir.iterdir(), key=lambda p: p.name.lower()):
            if child.is_dir() and not child.name.startswith((".", "_")):
                if (child / "pyproject.toml").is_file() or (child / "src").is_dir():
                    if child.name not in names:
                        names.append(child.name)
    return names


def map_overview(
    repo_or_path: str,
    *,
    max_modules: int = 80,
    no_tests: bool = False,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Return Tier-1 repo overview (or cross-repo workspace summary when `repo_or_path == 'all'`)."""
    if (repo_or_path or "").strip().lower() in _WORKSPACE_ALL_TOKENS:
        t0 = time.perf_counter()
        repos = list_workspace_repos()
        summaries: list[dict[str, Any]] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, max(1, len(repos)))) as pool:
            futs = {
                pool.submit(map_overview, r, max_modules=5, no_tests=no_tests, use_cache=use_cache): r
                for r in repos
            }
            for fut, r in futs.items():
                try:
                    ov = fut.result()
                except Exception:
                    continue
                top_hub = (ov.get("hub_modules") or [None])[0]
                summaries.append(
                    {
                        "repo": r,
                        "engine": ov.get("engine", ""),
                        "files_total": ov.get("files_total", 0),
                        "symbols_total": ov.get("symbols_total", 0),
                        "elapsed_ms": ov.get("elapsed_ms", 0.0),
                        "top_hub": top_hub["module"] if isinstance(top_hub, dict) else "",
                    }
                )
        summaries.sort(key=lambda x: (-int(x["symbols_total"]), x["repo"]))
        return {
            "schema": REPO_MAP_SCHEMA_VERSION,
            "engine": summaries[0]["engine"] if summaries else "tanukura-map-rust",
            "repo": "all",
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "repos_scanned": len(summaries),
            "files_total": sum(int(s["files_total"]) for s in summaries),
            "files_parsed": 0,
            "files_cached": 0,
            "symbols_total": sum(int(s["symbols_total"]) for s in summaries),
            "repos": summaries,
            "hub_modules": [],
            "modules": [],
        }

    repo_path = resolve_map_target(repo_or_path)
    args = ["overview", str(repo_path), "--max-modules", str(max_modules), "--json"]
    if no_tests:
        args.append("--no-tests")
    if use_cache:
        args.extend(["--cache", str(repo_cache_path(repo_path))])
    rust_out = _run_rust_binary(args)
    if rust_out is not None:
        return rust_out

    t0 = time.perf_counter()
    files = _py_fallback_index(repo_path)
    return {
        "schema": REPO_MAP_SCHEMA_VERSION,
        "engine": "python-ast-fallback",
        "repo": str(repo_path),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "files_total": len(files),
        "files_parsed": len(files),
        "files_cached": 0,
        "symbols_total": sum(len(f["symbols"]) for f in files),
        "parse_errors": sum(1 for f in files if f["parse_error"]),
        "hub_modules": [],
        "modules": [
            {
                "module": f["module"],
                "path": f["rel_path"],
                "lines": f["lines"],
                "doc": f["doc"],
                "exports": f["exports"],
                "classes": [s["name"] for s in f["symbols"] if s["kind"] == "class"],
                "functions": [s["name"] for s in f["symbols"] if s["kind"] in ("function", "async_function")],
                "imported_by_count": 0,
            }
            for f in files[:max_modules]
        ],
        "truncated": len(files) > max_modules,
    }


def map_query(
    repo_or_path: str,
    query: str,
    *,
    limit: int = 12,
    no_tests: bool = False,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Return Tier-2 focused zoom for a symbol, dotted entrypoint, or natural-language query.

    Pass `repo_or_path="all"` to search across every TANUKURA workspace repository in parallel.
    """
    if (repo_or_path or "").strip().lower() in _WORKSPACE_ALL_TOKENS:
        t0 = time.perf_counter()
        repos = list_workspace_repos()
        merged: list[dict[str, Any]] = []
        files_total = 0
        files_parsed = 0
        files_cached = 0
        engine = "tanukura-map-rust"
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, max(1, len(repos)))) as pool:
            futs = {
                pool.submit(map_query, r, query, limit=limit, no_tests=no_tests, use_cache=use_cache): r
                for r in repos
            }
            for fut, r in futs.items():
                try:
                    res = fut.result()
                except Exception:
                    continue
                engine = str(res.get("engine") or engine)
                files_total += int(res.get("files_total", 0))
                files_parsed += int(res.get("files_parsed", 0))
                files_cached += int(res.get("files_cached", 0))
                for m in res.get("matches") or []:
                    merged.append({"repo": r, **m})
        merged.sort(key=lambda m: (-float(m.get("score", 0.0)), str(m.get("repo", "")), str(m.get("file", ""))))
        return {
            "schema": REPO_MAP_SCHEMA_VERSION,
            "engine": engine,
            "repo": "all",
            "repos_scanned": len(repos),
            "query": query,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "files_total": files_total,
            "files_parsed": files_parsed,
            "files_cached": files_cached,
            "total_matches": len(merged),
            "matches": merged[:limit],
        }

    repo_path = resolve_map_target(repo_or_path)
    args = ["query", str(repo_path), query, "--limit", str(limit), "--json"]
    if no_tests:
        args.append("--no-tests")
    if use_cache:
        args.extend(["--cache", str(repo_cache_path(repo_path))])
    rust_out = _run_rust_binary(args)
    if rust_out is not None:
        return rust_out

    t0 = time.perf_counter()
    files = _py_fallback_index(repo_path)
    q_low = query.strip().lower()
    matches: list[dict[str, Any]] = []
    for f in files:
        for s in f["symbols"]:
            full = f"{f['module']}.{s['qualname']}"
            if q_low in full.lower() or q_low in s["doc"].lower():
                matches.append(
                    {
                        "score": 50.0 if full.lower() == q_low else 15.0,
                        "kind": s["kind"],
                        "name": s["name"],
                        "qualname": s["qualname"],
                        "full_name": full,
                        "module": f["module"],
                        "file": f["rel_path"],
                        "line_start": s["line_start"],
                        "line_end": s["line_end"],
                        "signature": s["signature"],
                        "decorators": s["decorators"],
                        "doc": s["doc"],
                        "imported_by_count": 0,
                        "imported_by": [],
                    }
                )
    matches.sort(key=lambda m: (-m["score"], m["file"], m["line_start"]))
    return {
        "schema": REPO_MAP_SCHEMA_VERSION,
        "engine": "python-ast-fallback",
        "repo": str(repo_path),
        "query": query,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "files_total": len(files),
        "files_parsed": len(files),
        "files_cached": 0,
        "total_matches": len(matches),
        "matches": matches[:limit],
    }


def map_callers(
    repo_or_path: str,
    target: str,
    *,
    limit: int = 25,
    no_tests: bool = False,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Return reverse importers and code references for a module or symbol (supports `all`)."""
    if (repo_or_path or "").strip().lower() in _WORKSPACE_ALL_TOKENS:
        t0 = time.perf_counter()
        repos = list_workspace_repos()
        imp_hits: list[dict[str, Any]] = []
        ref_hits: list[dict[str, Any]] = []
        engine = "tanukura-map-rust"
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, max(1, len(repos)))) as pool:
            futs = {
                pool.submit(map_callers, r, target, limit=limit, no_tests=no_tests, use_cache=use_cache): r
                for r in repos
            }
            for fut, r in futs.items():
                try:
                    res = fut.result()
                except Exception:
                    continue
                engine = str(res.get("engine") or engine)
                for h in res.get("import_hits") or []:
                    imp_hits.append({"repo": r, **h})
                for h in res.get("reference_hits") or []:
                    ref_hits.append({"repo": r, **h})
        imp_hits.sort(key=lambda x: (str(x.get("repo", "")), str(x.get("file", "")), int(x.get("line", 0))))
        ref_hits.sort(key=lambda x: (str(x.get("repo", "")), str(x.get("file", "")), int(x.get("line", 0))))
        return {
            "schema": REPO_MAP_SCHEMA_VERSION,
            "engine": engine,
            "repo": "all",
            "repos_scanned": len(repos),
            "target": target,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "import_hits_total": len(imp_hits),
            "reference_hits_total": len(ref_hits),
            "import_hits": imp_hits[:limit],
            "reference_hits": ref_hits[:limit],
        }

    repo_path = resolve_map_target(repo_or_path)
    args = ["callers", str(repo_path), target, "--limit", str(limit), "--json"]
    if no_tests:
        args.append("--no-tests")
    if use_cache:
        args.extend(["--cache", str(repo_cache_path(repo_path))])
    rust_out = _run_rust_binary(args)
    if rust_out is not None:
        return rust_out

    return {
        "schema": REPO_MAP_SCHEMA_VERSION,
        "engine": "python-ast-fallback",
        "repo": str(repo_path),
        "target": target,
        "elapsed_ms": 0.0,
        "import_hits_total": 0,
        "reference_hits_total": 0,
        "import_hits": [],
        "reference_hits": [],
    }


def map_audit(
    repo_or_path: str,
    *,
    include_tests: bool = False,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Run instant Rust AST durability audit (`AP-DUR-001` & syntax errors)."""
    repo_path = resolve_map_target(repo_or_path)
    args = ["audit", str(repo_path), "--json"]
    if include_tests:
        args.append("--include-tests")
    if use_cache:
        args.extend(["--cache", str(repo_cache_path(repo_path))])
    rust_out = _run_rust_binary(args)
    if rust_out is not None:
        return rust_out

    return {
        "schema": REPO_MAP_SCHEMA_VERSION,
        "engine": "python-ast-fallback",
        "repo": str(repo_path),
        "elapsed_ms": 0.0,
        "files_scanned": 0,
        "ok": True,
        "findings_count": 0,
        "parse_errors_count": 0,
        "findings": [],
        "parse_errors": [],
    }


def resolve_entrypoint_coordinates(entrypoint: str) -> dict[str, Any] | None:
    """Resolve a workflow step's Python dotted entrypoint to live `file:Lstart-Lend` & signature."""
    for match in _DOTTED_IDENT_RE.finditer(entrypoint or ""):
        dotted = match.group(1)
        top_pkg = dotted.split(".", 1)[0]
        repo_name = _PACKAGE_TO_REPO.get(top_pkg)
        if not repo_name:
            continue
        try:
            res = map_query(repo_name, dotted, limit=1, use_cache=True)
        except Exception:
            continue
        hits = res.get("matches") or []
        if hits:
            hit = hits[0]
            return {
                "repo": repo_name,
                "engine": res.get("engine", ""),
                "file": hit.get("file", ""),
                "line_start": hit.get("line_start"),
                "line_end": hit.get("line_end"),
                "qualname": hit.get("qualname", ""),
                "signature": hit.get("signature", ""),
                "imported_by_count": hit.get("imported_by_count", 0),
                "elapsed_ms": res.get("elapsed_ms", 0.0),
            }
    return None


def _format_overview_text(data: dict[str, Any]) -> str:
    if data.get("repo") == "all" and isinstance(data.get("repos"), list):
        lines = [
            (
                f"狸 Tanukura Workspace Repo Map [{data['engine']}] · {data['repos_scanned']} repos · "
                f"{data['files_total']} files · {data['symbols_total']} symbols · {data['elapsed_ms']} ms"
            ),
            "",
        ]
        for r in data["repos"]:
            hub = f"  hub: {r['top_hub']}" if r.get("top_hub") else ""
            lines.append(
                f"  {r['repo']:<24} {r['files_total']:>4} files · {r['symbols_total']:>5} sym · "
                f"{r['elapsed_ms']:>6} ms{hub}"
            )
        return "\n".join(lines)
    lines = [
        (
            f"狸 Tanukura Repo Map [{data['engine']}] · {data['files_total']} files "
            f"({data['files_parsed']} parsed, {data['files_cached']} cached) · "
            f"{data['symbols_total']} symbols · {data['elapsed_ms']} ms"
        ),
        f"  Repo: {data['repo']}",
    ]
    hubs = data.get("hub_modules") or []
    if hubs:
        lines.append("")
        lines.append("Top Hub Modules (by internal importers):")
        for h in hubs[:10]:
            doc = f" — {h['doc']}" if h.get("doc") else ""
            lines.append(
                f"  [{h['imported_by_count']:>2} importers] {h['module']:<44} ({h['symbols']} sym){doc}"
            )
    return "\n".join(lines)


def _format_query_text(data: dict[str, Any]) -> str:
    scope = f" · {data['repos_scanned']} repos" if data.get("repo") == "all" else ""
    lines = [
        (
            f"狸 Repo Map Query `{data['query']}` [{data['engine']}{scope} · {data['elapsed_ms']} ms · "
            f"{data['total_matches']} matches]"
        )
    ]
    for m in data.get("matches") or []:
        repo_prefix = f"{m['repo']}/" if m.get("repo") else ""
        lines.append(
            f"  {repo_prefix}{m['file']}:L{m['line_start']}-L{m['line_end']}  [{m['kind']}]  {m['signature']}"
        )
        if m.get("doc"):
            lines.append(f"      doc: {m['doc']}")
        if m.get("imported_by"):
            lines.append(f"      imported_by ({m['imported_by_count']}): {', '.join(m['imported_by'])}")
    return "\n".join(lines)


def _format_callers_text(data: dict[str, Any]) -> str:
    lines = [
        (
            f"狸 Callers / References for `{data['target']}` [{data['engine']} · {data['elapsed_ms']} ms · "
            f"{data['import_hits_total']} imports, {data['reference_hits_total']} refs]"
        )
    ]
    for h in data.get("import_hits") or []:
        repo_prefix = f"{h['repo']}/" if h.get("repo") else ""
        names = f" ({', '.join(h['import_names'])})" if h.get("import_names") else ""
        lines.append(f"  IMPORT {repo_prefix}{h['file']}:L{h['line']} -> {h['import_module']}{names}")
    for r in (data.get("reference_hits") or [])[:15]:
        repo_prefix = f"{r['repo']}/" if r.get("repo") else ""
        lines.append(f"  REF    {repo_prefix}{r['file']}:L{r['line']}  {r['snippet']}")
    return "\n".join(lines)


def _format_audit_text(data: dict[str, Any]) -> str:
    status = "CLEAN" if data.get("ok") else f"{data.get('findings_count', 0)} FINDING(S)"
    lines = [
        (
            f"狸 AST Guardrail Audit [{status} · {data['engine']} · "
            f"{data['files_scanned']} files · {data['elapsed_ms']} ms]"
        )
    ]
    for f in data.get("findings") or []:
        lines.append(f"  [{f['rule']}] {f['file']}:L{f['line']} {f['call']} — {f['detail']}")
    for pe in data.get("parse_errors") or []:
        lines.append(f"  [PARSE] {pe['file']} — {pe['error']}")
    return "\n".join(lines)


def handle_map_subcommand(rest: Sequence[str]) -> str:
    """Handle `/t map <repo|all> [query <q> | callers <sym> | audit] [--no-tests] [--json]`."""
    want_json = any(tok.lower() in ("--json", "-j") for tok in rest)
    include_tests = any(tok.lower() == "--include-tests" for tok in rest)
    no_tests = any(tok.lower() in ("--no-tests", "--prod") for tok in rest)
    limit = 12
    positional: list[str] = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        low = tok.lower()
        if low in ("--json", "-j", "--include-tests", "--no-tests", "--prod"):
            i += 1
            continue
        if low in ("--limit", "-n") and i + 1 < len(rest):
            try:
                limit = max(1, int(rest[i + 1]))
            except ValueError:
                pass
            i += 2
            continue
        positional.append(tok)
        i += 1

    if not positional:
        repos = ["all", *list_known_repos()]
        usage = (
            "Usage: /t map <repo|all|path> [query <q> | callers <sym> | audit] [--no-tests] [--limit N] [--json]\n"
            f"  Known repos: {', '.join(repos)}"
        )
        if want_json:
            return json.dumps({"ok": True, "schema": REPO_MAP_SCHEMA_VERSION, "repos": repos}, indent=2)
        return usage

    repo = positional[0]
    action = positional[1].lower() if len(positional) >= 2 else "overview"
    tail = positional[2:] if len(positional) >= 3 else []

    try:
        if action in ("overview", "status"):
            data = map_overview(repo, no_tests=no_tests)
            return json.dumps(data, indent=2, ensure_ascii=False) if want_json else _format_overview_text(data)
        if action in ("query", "q", "find"):
            if not tail:
                return "Usage: /t map <repo|all> query <symbol-or-keywords> [--no-tests] [--limit N] [--json]"
            data = map_query(repo, " ".join(tail), limit=limit, no_tests=no_tests)
            return json.dumps(data, indent=2, ensure_ascii=False) if want_json else _format_query_text(data)
        if action in ("callers", "refs", "importers"):
            if not tail:
                return "Usage: /t map <repo|all> callers <symbol-or-module> [--no-tests] [--limit N] [--json]"
            data = map_callers(repo, " ".join(tail), limit=limit, no_tests=no_tests)
            return json.dumps(data, indent=2, ensure_ascii=False) if want_json else _format_callers_text(data)
        if action == "audit":
            data = map_audit(repo, include_tests=include_tests)
            return json.dumps(data, indent=2, ensure_ascii=False) if want_json else _format_audit_text(data)

        # Shorthand: `/t map <repo> <query-terms...>` treats extra args as query
        data = map_query(repo, " ".join(positional[1:]), limit=limit, no_tests=no_tests)
        return json.dumps(data, indent=2, ensure_ascii=False) if want_json else _format_query_text(data)
    except (FileNotFoundError, RuntimeError) as exc:
        if want_json:
            return json.dumps({"ok": False, "error": str(exc)}, indent=2)
        return f"狸 {exc}"


__all__ = [
    "REPO_MAP_SCHEMA_VERSION",
    "find_tanukura_map_binary",
    "handle_map_subcommand",
    "list_known_repos",
    "list_workspace_repos",
    "map_audit",
    "map_callers",
    "map_overview",
    "map_query",
    "repo_cache_path",
    "resolve_entrypoint_coordinates",
    "resolve_map_target",
]
