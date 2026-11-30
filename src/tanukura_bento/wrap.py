"""`bento wrap mcp|openapi|cli`: generate default-quarantined draft Cartridges (Playbook 03 §6)."""

from __future__ import annotations

import json
import re
import shlex
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from tanukura_bento.conform.scaffold import render_golden_suite
from tanukura_bento.storage.atomic import atomic_write_text
from tanukura_spec.manifest import CartridgeManifest

SUNSET_DAYS = 45
_KEBAB = re.compile(r"[^a-z0-9]+")


def _slug(name: str) -> str:
    s = _KEBAB.sub("-", name.lower()).strip("-")
    if not s:
        raise ValueError("cartridge name must contain letters or digits")
    return s


def _q(s: str) -> str:
    return json.dumps(s)


def _yaml_list(items: list[str], indent: int) -> str:
    pad = " " * indent
    return "\n".join(f"{pad}- {_q(i)}" for i in items) if items else f"{pad}[]"


def _provides_block(provides: list[tuple[str, list[str]]]) -> str:
    if not provides:
        return "  provides: []"
    lines = ["  provides:"]
    for contract, operations in provides:
        lines.append(f"    - contract: {_q(contract)}")
        lines.append("      operations:")
        lines.extend(f"        - {_q(op)}" for op in operations)
    return "\n".join(lines)


def _render_manifest(
    *,
    cid: str,
    entrypoint: list[str],
    transport: str,
    egress_domains: list[str],
    read_paths: list[str],
    approvals: list[str],
    sunset: str,
    kind_note: str,
    provides: list[tuple[str, list[str]]] | None = None,
) -> str:
    egress_mode = "allowlist" if egress_domains else "deny_all"

    def block(key: str, items: list[str], indent: int) -> str:
        pad = " " * indent
        return f"{pad}{key}: []" if not items else f"{pad}{key}:\n" + _yaml_list(items, indent + 2)

    domains_block = block("domains", egress_domains, 4)
    read_block = block("read", read_paths, 4)
    approvals_block = block("require_human_approval_for", approvals, 2)
    entry_block = block("entrypoint", entrypoint, 2)
    provides_block = _provides_block(list(provides or []))
    return f"""# {kind_note}
# DEFAULT-QUARANTINED DRAFT: bentod refuses to start this cartridge until a human reviews it and runs
# `bento cartridge approve-manifest {cid}`.
apiVersion: tanukura.dev/v1
kind: Cartridge
metadata:
  id: {cid}
  name: {cid}
  version: 0.1.0
  tier: tier2_capability
  owner: platform-eng
  license: NOASSERTION
runtime:
  transport: {transport}
{entry_block}
  isolation: process
  resources:
    max_memory_mb: 512
    startup_timeout_ms: 5000
    idle_ttl_seconds: 300
    max_concurrent_requests: 2
    max_queue_depth: 16
capabilities:
{provides_block}
  requires: []
events:
  publishes: []
  subscribes: []
permissions:
  network_egress:
    mode: {egress_mode}
{domains_block}
  filesystem:
{read_block}
    write:
      - "${{CARTRIDGE_DATA_DIR}}"
  secrets: []
  pii_access: false
  taint_policy:
    allow_egress_when_tainted: false
{approvals_block}
resilience:
  fallback_adapter: none
  circuit_breaker:
    max_errors_per_minute: 10
    max_cost_usd_per_hour: 5.0
    cooldown_seconds: 60
supply_chain:
  sbom_path: sbom.cdx.json
  signature_path: cartridge.sig
lifecycle:
  status: quarantined_draft
  sunset_date: {sunset}
  eval_suite: evals/golden.yaml
"""


_WORKER_TEMPLATE = '''"""Generated `tanukura-wire/v1` stdio worker for `__CID__` (`bento wrap cli`).

The shared `WireWorker` runtime owns the handshake, backpressure, cancellation, Auto-Yield
checkpoints, `conform.*` probes and `WC-04` receipts; this shim only proxies declared operations
to the wrapped CLI recorded in `WRAPPED`.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
WRAPPED: dict[str, Any] = __WRAPPED__


def _run(params: dict[str, Any]) -> dict[str, Any]:
    argv = list(WRAPPED["argv"])
    if isinstance(params.get("args"), list):
        argv += [str(a) for a in params["args"]]
    elif params.get("command"):
        argv = shlex.split(str(params["command"]), posix=True) or argv
    stdin = params.get("stdin")
    # A closed pipe (`input=""`) is the portable EOF: a DEVNULL handle leaves some interpreters
    # waiting for input forever, which would hang the request instead of returning.
    completed = subprocess.run(
        argv,
        cwd=str(params.get("cwd") or os.environ.get("CARTRIDGE_WORKSPACE") or HERE),
        input="" if stdin is None else str(stdin),
        capture_output=True,
        text=True,
        timeout=float(params.get("timeout_s", 30)),
        check=False,
    )
    return {
        "status": "COMPLETE",
        "argv": argv,
        "returncode": completed.returncode,
        "stdout": completed.stdout[-65536:],
        "stderr": completed.stderr[-8192:],
    }


def main() -> int:
    from tanukura_bento.wire.worker import WireWorker
    from tanukura_spec.manifest import CartridgeManifest

    cartridge_dir = Path(os.environ.get("TANUKURA_CARTRIDGE_DIR") or HERE)
    manifest = CartridgeManifest.from_yaml(cartridge_dir / "cartridge.yaml")

    class WrappedCliWorker(WireWorker):
        def _operation(self, params: dict[str, Any], event: Any) -> dict[str, Any]:
            return _run(params)

    return WrappedCliWorker(manifest, cartridge_dir=cartridge_dir).run()


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _sbom(cid: str, source: dict[str, Any]) -> str:
    """Minimal CycloneDX 1.5 SBOM for a wrapped draft (one component describing the wrapped target)."""
    target = source.get("bin") or source.get("spec") or " ".join(source.get("cmd") or []) or cid
    doc = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "version": 1,
        "metadata": {"component": {"type": "application", "name": cid, "version": "0.1.0"}},
        "components": [
            {
                "type": "application",
                "name": str(target),
                "properties": [{"name": "bento:wrap_kind", "value": str(source.get("kind"))}],
            },
        ],
    }
    return json.dumps(doc, indent=2, sort_keys=True) + "\n"


def _write_draft(out_dir: Path, cid: str, manifest_text: str, source: dict[str, Any]) -> dict[str, Any]:
    CartridgeManifest.from_yaml(manifest_text)  # fail fast on an invalid draft
    out_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(out_dir / "cartridge.yaml", manifest_text)
    atomic_write_text(out_dir / "sbom.cdx.json", _sbom(cid, source))
    atomic_write_text(out_dir / "evals" / "golden.yaml", render_golden_suite(cid))
    atomic_write_text(out_dir / "wrap_source.json", json.dumps(source, indent=2, sort_keys=True) + "\n")
    files = ["cartridge.yaml", "sbom.cdx.json", "evals/golden.yaml", "wrap_source.json"]
    if source.get("kind") == "cli":
        wrapped = {"argv": [str(source["bin"]), *[str(a) for a in source.get("args") or []]]}
        atomic_write_text(out_dir / "worker.py", _WORKER_TEMPLATE.replace("__CID__", cid).replace("__WRAPPED__", repr(wrapped)))
        files.append("worker.py")
    return {"cartridge_id": cid, "cartridge_dir": str(out_dir), "status": "quarantined_draft", "files": files}


def _sunset() -> str:
    return (date.today() + timedelta(days=SUNSET_DAYS)).isoformat()


def _domain_of(url: str) -> str | None:
    host = urlsplit(url).hostname
    return host.lower() if host else None


def _draft_dir(out_dir: str | Path, cid: str, flat: bool) -> Path:
    """`--out DIR` writes straight into DIR; library callers get a `<DIR>/<cid>` subdirectory."""
    return Path(out_dir) if flat else Path(out_dir) / cid


def wrap_mcp(name: str, cmd: str, out_dir: str | Path, *, egress: list[str] | None = None, flat: bool = False) -> dict[str, Any]:
    cid = _slug(name)
    argv = shlex.split(cmd, posix=True)
    if not argv:
        raise ValueError("--cmd must not be empty")
    text = _render_manifest(
        cid=cid, entrypoint=argv, transport="stdio", egress_domains=sorted(set(egress or [])),
        read_paths=[], approvals=[], sunset=_sunset(), kind_note=f"Wrapped MCP server `{argv[0]}`",
    )
    return _write_draft(_draft_dir(out_dir, cid, flat), cid, text, {"kind": "mcp", "cmd": argv, "egress": egress or []})


def wrap_openapi(
    name: str, spec: str, out_dir: str | Path, *, read_only: bool = False, flat: bool = False
) -> dict[str, Any]:
    cid = _slug(name)
    domains: list[str] = []
    operations: list[str] = []
    if spec.startswith(("http://", "https://")):
        dom = _domain_of(spec)
        if dom:
            domains.append(dom)
    else:
        doc = json.loads(Path(spec).read_text(encoding="utf-8-sig"))
        for srv in doc.get("servers", []) or []:
            dom = _domain_of(str(srv.get("url", "")))
            if dom:
                domains.append(dom)
        for path, item in (doc.get("paths") or {}).items():
            for verb, op in (item or {}).items():
                if verb.lower() in {"get", "post", "put", "patch", "delete"} and isinstance(op, dict):
                    operations.append(f"{verb.upper()} {path}" + (f" ({op['operationId']})" if op.get("operationId") else ""))
    approvals = [] if read_only else ["http.write"]
    text = _render_manifest(
        cid=cid, entrypoint=["tanukura-openapi-adapter", "--spec", spec], transport="stdio",
        egress_domains=sorted(set(domains)), read_paths=[], approvals=approvals, sunset=_sunset(),
        kind_note=f"Wrapped OpenAPI service ({'read-only' if read_only else 'read/write, writes need approval'})",
    )
    if read_only:
        operations = [o for o in operations if o.startswith("GET ")]
    return _write_draft(_draft_dir(out_dir, cid, flat), cid, text, {"kind": "openapi", "spec": spec, "read_only": read_only, "operations": operations})


def wrap_cli(
    name: str, binary: str, out_dir: str | Path, *, allow_read: list[str] | None = None, deny_network: bool = True,
    args: list[str] | None = None, flat: bool = False,
) -> dict[str, Any]:
    cid = _slug(name)
    egress = [] if deny_network else ["*"]
    text = _render_manifest(
        cid=cid, entrypoint=["python", "worker.py"], transport="stdio", egress_domains=egress,
        read_paths=list(allow_read or []), approvals=[], sunset=_sunset(), kind_note=f"Wrapped CLI `{binary}`",
        provides=[("tanukura.sandbox.v1", ["exec"])],
    )
    return _write_draft(
        _draft_dir(out_dir, cid, flat), cid, text,
        {"kind": "cli", "bin": binary, "args": list(args or []), "allow_read": allow_read or [], "deny_network": deny_network},
    )
