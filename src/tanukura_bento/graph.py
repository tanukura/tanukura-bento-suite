"""`bento graph --check`: cross-repo dependency graph and max-1-minor-version skew gate (Playbook 04 §6.A)."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from typing import Any

from tanukura_bento.manifest import utc_now_iso
from tanukura_bento.storage.atomic import atomic_write_text

_SKIP_DIRS = {
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".pytest_tmp",
    ".ruff_cache", "dist", "build", "web_dist",
}
_REQ = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(\[[^\]]*\])?\s*(.*)$")
_VER = re.compile(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?")
SHARED_EXTRA = {"pydantic", "pydantic-ai-slim", "pydantic-ai-pax"}


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _lower_bound(spec: str) -> tuple[int, int, int] | None:
    """Lowest pinned/minimum version in a requirement spec (`>=2.9.0`, `==1.2`, `~=3.1`)."""
    for part in spec.split(","):
        part = part.strip()
        if part.startswith((">=", "==", "~=", ">")) or (part and part[0].isdigit()):
            m = _VER.search(part)
            if m:
                return int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0)
    return None


def _dep(name: str, spec: str) -> dict[str, Any]:
    return {"name": _norm(name), "spec": spec.strip(), "min": _lower_bound(spec)}


def _projects(root: Path) -> list[Path]:
    found = []
    for p in root.rglob("pyproject.toml"):
        if any(part in _SKIP_DIRS for part in p.relative_to(root).parts[:-1]):
            continue
        found.append(p)
    return sorted(found)


def _finish(projects: dict[str, dict[str, Any]], root_name: str, shared: set[str] | None = None) -> dict[str, Any]:
    """Shared usage + skew verdict over an already-built `projects` mapping (one schema for every source)."""
    shared_names = set(shared or set()) | set(projects) | SHARED_EXTRA | {
        n for n in _all_dep_names(projects) if n.startswith("tanukura-")
    }
    usage: dict[str, list[dict[str, Any]]] = {}
    for pname, info in projects.items():
        for d in info["dependencies"]:
            if d["name"] in shared_names and d["min"] is not None:
                usage.setdefault(d["name"], []).append({"project": pname, "min": d["min"], "spec": d["spec"]})
    skews: list[dict[str, Any]] = []
    for pkg, uses in sorted(usage.items()):
        if len(uses) < 2:
            continue
        majors = [u["min"][0] for u in uses]
        minors = [u["min"][1] for u in uses]
        if max(majors) != min(majors):
            skews.append({"package": pkg, "code": "SKEW_ERR_MAJOR", "users": uses})
        elif max(minors) - min(minors) > 1:
            skews.append({"package": pkg, "code": "SKEW_ERR_MINOR", "users": uses})
    return {
        "schema": "tanukura.platform_dependency_graph/v1", "generated_at": utc_now_iso(), "root": root_name,
        "projects": projects, "shared_usage": usage, "skews": skews, "skew_errors": skews,
        "ok": not skews,
    }


def _all_dep_names(projects: dict[str, dict[str, Any]]) -> set[str]:
    return {d["name"] for p in projects.values() for d in p["dependencies"]}


def build_graph(root: str | Path, *, shared: set[str] | None = None) -> dict[str, Any]:
    """Graph from every `pyproject.toml` under ROOT."""
    root_p = Path(root).resolve()
    projects: dict[str, dict[str, Any]] = {}
    for pp in _projects(root_p):
        try:
            doc = tomllib.loads(pp.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError:
            continue
        proj = doc.get("project") or {}
        name = proj.get("name")
        if not name:
            continue
        reqs: list[str] = list(proj.get("dependencies") or [])
        for extra in (proj.get("optional-dependencies") or {}).values():
            reqs += list(extra)
        deps = []
        for r in reqs:
            m = _REQ.match(r.split(";")[0])
            if m:
                deps.append(_dep(m.group(1), m.group(3)))
        lic = proj.get("license")
        projects[_norm(name)] = {
            "name": name, "version": proj.get("version"), "path": pp.relative_to(root_p).as_posix(),
            "license": lic.get("text") if isinstance(lic, dict) else lic, "dependencies": deps,
        }
    return _finish(projects, root_p.name, shared)


def _requires_of(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """`spec.requires` is a `{package: version}` map in specs and a `[{name, version}]` list in manifests."""
    spec = manifest.get("spec") or {}
    requires = spec.get("requires") if isinstance(spec, dict) else None
    if isinstance(requires, dict):
        return [_dep(str(k), str(v)) for k, v in requires.items()]
    if isinstance(requires, list):
        return [
            _dep(str(r["name"]), str(r.get("version", "")))
            for r in requires if isinstance(r, dict) and r.get("name")
        ]
    return []


def build_graph_from_workspace(root: str | Path) -> dict[str, Any]:
    """Graph from `<root>/<project>/cartridge.yaml` manifests (`spec.requires`)."""
    from tanukura_spec.manifest import _parse_yaml_subset

    root_p = Path(root).resolve()
    projects: dict[str, dict[str, Any]] = {}
    for manifest_file in sorted(root_p.rglob("cartridge.yaml")):
        if any(part in _SKIP_DIRS for part in manifest_file.relative_to(root_p).parts[:-1]):
            continue
        doc = _parse_yaml_subset(manifest_file.read_text(encoding="utf-8-sig"))
        if not isinstance(doc, dict):
            continue
        meta = doc.get("metadata") or {}
        name = str(meta.get("id") or manifest_file.parent.name)
        projects[_norm(name)] = {
            "name": name, "version": str(meta.get("version") or ""),
            "path": manifest_file.parent.relative_to(root_p).as_posix(),
            "license": meta.get("license"), "dependencies": _requires_of(doc),
        }
    return _finish(projects, root_p.name)


def build_graph_from_manifest(path: str | Path) -> dict[str, Any]:
    """Graph from a JSON manifest of the shape `{"repos": {name: {package: version}}}`."""
    manifest_p = Path(path).resolve()
    doc = json.loads(manifest_p.read_text(encoding="utf-8-sig"))
    repos = doc.get("packages") or doc.get("repos") or {}
    if not isinstance(repos, dict):
        raise ValueError(f"dependency manifest {manifest_p} must carry a `packages`/`repos` mapping")
    projects: dict[str, dict[str, Any]] = {}
    for name, requires in repos.items():
        projects[_norm(str(name))] = {
            "name": str(name), "version": None, "path": str(name), "license": None,
            "dependencies": [_dep(str(k), str(v)) for k, v in (requires or {}).items()],
        }
    return _finish(projects, manifest_p.stem)


def write_graph(graph: dict[str, Any], out: str | Path) -> Path:
    return atomic_write_text(Path(out), json.dumps(graph, indent=2, sort_keys=True, default=list) + "\n")
