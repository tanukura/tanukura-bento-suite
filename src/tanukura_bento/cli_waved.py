"""Wave D CLI surface: `bento guard|wrap|conform|eval|graph|cartridge`."""

from __future__ import annotations

import json
import os
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

console = Console()

guard_app = typer.Typer(name="guard", help="4-layer clean-room scanner: paths, secrets, lexical/concept leaks, dead stubs.")
wrap_app = typer.Typer(name="wrap", help="Wrap an MCP server, OpenAPI service or CLI as a quarantined draft Cartridge.")
cartridge_app = typer.Typer(name="cartridge", help="Sign, verify and approve Cartridge manifests.")


def _fail(message: str) -> None:
    """Domain failure: message on stderr, exit 1 — never Typer's usage rc=2."""
    typer.echo(message, err=True)
    raise typer.Exit(code=1)


def _emit_guard(report, *, json_out: bool, accept_warnings: bool, signoff_required: bool, receipt_home: str | None, label: str) -> None:
    emitted = False
    if receipt_home is not None and report.verdict == "PASS":
        from tanukura_bento.receipts.ledger import ReceiptLedger

        ledger = ReceiptLedger(bento_home=receipt_home or None)
        try:
            ledger.append_event_receipt(
                topic="clean_room.verified.v1",
                payload={"scope": label, "ok": report.ok, "files_scanned": report.files_scanned,
                         "errors": len(report.errors), "warnings": len(report.warnings)},
                cartridge_id="bento-guard", capability="tanukura.receipt.v1")
            ledger.flush()
            emitted = True
        finally:
            ledger.close()
    if json_out:
        typer.echo(json.dumps(report.to_dict(receipt_emitted=emitted), indent=2))
    else:
        for f in report.findings:
            colour = "red" if f.severity == "error" else "yellow"
            console.print(f"[{colour}]{f.code}[/{colour}] {f.path}:{f.line}  {f.message}", highlight=False)
        verdict = {"PASS": "[bold green]CLEAN[/bold green]", "FAIL": "[bold red]BLOCKED[/bold red]"}.get(
            report.verdict, "[bold yellow]NEEDS SIGN-OFF[/bold yellow]")
        console.print(f"{verdict} - {report.files_scanned} file(s), {len(report.errors)} error(s), {len(report.warnings)} warning(s)")
    if not report.ok:
        raise typer.Exit(code=1)
    if report.warnings and signoff_required and not accept_warnings:
        raise typer.Exit(code=2)


def _load_policy(config: str | None, denylist: str | None, root: str | None = None):
    """Load `--policy`/`--config` (or the root's `bento-guard.yaml`) plus any private deny-list reference."""
    from tanukura_bento.guard import apply_denylist_file, load_guard_policy

    path = config
    if path is None and root is not None:
        candidate = Path(root) / "bento-guard.yaml"
        if candidate.is_file():
            path = str(candidate)
    try:
        pol = load_guard_policy(path)
        if denylist:
            pol = apply_denylist_file(pol, denylist)
    except Exception as exc:  # noqa: BLE001 - a broken guard config must never traceback at the user
        _fail(f"bento guard config error (invalid or unreadable yaml/json): {path or denylist}: {exc}")
    return pol, (Path(path).resolve().parent if path else None)


@guard_app.command("scan-all")
def guard_scan_all(
    path: str = typer.Argument(".", help="Repository root to scan"),
    path_opt: str | None = typer.Option(None, "--path", help="Repository root to scan (alias of PATH)"),
    policy: str | None = typer.Option(None, "--policy", help="bento-guard.yaml / JSON policy file"),
    config: str | None = typer.Option(None, "--config", help="Alias of --policy"),
    denylist: str | None = typer.Option(None, "--denylist", help="External private deny-list reference (JSON/YAML)"),
    denylist_ref: str | None = typer.Option(None, "--denylist-ref", help="Alias of --denylist"),
    ast_layer: bool = typer.Option(True, "--ast/--no-ast", help="Run Layer 4 AST dead-stub verification"),
    json_out: bool = typer.Option(False, "--json"),
    accept_warnings: bool = typer.Option(False, "--accept-warnings", help="Human sign-off for GUARD_WARN_* findings"),
    receipt: str | None = typer.Option(None, "--receipt", help="BENTO_HOME dir: emit signed clean_room.verified.v1 receipt"),
) -> None:
    """Scan every tracked and untracked file under PATH (Layers 1-4)."""
    from tanukura_bento.guard import scan_tree

    root = path_opt or path
    pol, pdir = _load_policy(config or policy, denylist or denylist_ref, root)
    rep = scan_tree(root, pol, ast_layer=ast_layer, policy_dir=pdir)
    _emit_guard(rep, json_out=json_out, accept_warnings=accept_warnings, signoff_required=pol.require_human_signoff_on_flag,
                receipt_home=receipt, label=f"scan-all:{Path(root).resolve().name}")


@guard_app.command("scan-diff")
def guard_scan_diff(
    path: str = typer.Argument(".", help="Git repository root"),
    path_opt: str | None = typer.Option(None, "--path", help="Repository root (alias of PATH)"),
    ref: str | None = typer.Option(None, "--ref", help="Diff against this ref instead of the staged index"),
    policy: str | None = typer.Option(None, "--policy"),
    config: str | None = typer.Option(None, "--config", help="Alias of --policy"),
    denylist: str | None = typer.Option(None, "--denylist"),
    denylist_ref: str | None = typer.Option(None, "--denylist-ref", help="Alias of --denylist"),
    json_out: bool = typer.Option(False, "--json"),
    accept_warnings: bool = typer.Option(False, "--accept-warnings"),
    receipt: str | None = typer.Option(None, "--receipt"),
) -> None:
    """Scan the added lines of the staged diff (or `git diff REF`); non-git roots fall back to a full scan."""
    from tanukura_bento.guard import scan_diff

    pol, pdir = _load_policy(config or policy, denylist or denylist_ref, path_opt or path)
    rep = scan_diff(path_opt or path, pol, ref=ref, policy_dir=pdir)
    _emit_guard(rep, json_out=json_out, accept_warnings=accept_warnings, signoff_required=pol.require_human_signoff_on_flag,
                receipt_home=receipt, label="scan-diff")


@guard_app.command("scan-history")
def guard_scan_history(
    path: str = typer.Argument(".", help="Git repository root"),
    policy: str | None = typer.Option(None, "--policy"),
    config: str | None = typer.Option(None, "--config", help="Alias of --policy"),
    max_commits: int = typer.Option(2000, "--max-commits"),
    json_out: bool = typer.Option(False, "--json"),
    accept_warnings: bool = typer.Option(False, "--accept-warnings"),
) -> None:
    """Prove zero Zone 0 / secret / path leaks in every historical commit (Playbook 07 §1)."""
    from tanukura_bento.guard import scan_history

    pol, pdir = _load_policy(config or policy, None, path)
    rep = scan_history(path, pol, max_commits=max_commits, policy_dir=pdir)
    _emit_guard(rep, json_out=json_out, accept_warnings=accept_warnings, signoff_required=pol.require_human_signoff_on_flag,
                receipt_home=None, label="scan-history")


@guard_app.command("scan-spec")
def guard_scan_spec(
    spec: str = typer.Argument(None, help="SanitizedTechnicalSpec JSON/Markdown file (Stage A output)"),
    spec_opt: str | None = typer.Option(None, "--spec", help="Stage A spec file (alias of SPEC)"),
    policy: str | None = typer.Option(None, "--policy"),
    config: str | None = typer.Option(None, "--config", help="Alias of --policy"),
    denylist: str | None = typer.Option(None, "--denylist"),
    denylist_ref: str | None = typer.Option(None, "--denylist-ref", help="Alias of --denylist"),
    json_out: bool = typer.Option(False, "--json"),
    accept_warnings: bool = typer.Option(False, "--accept-warnings"),
) -> None:
    """Validate a Stage A spec envelope and scan it before Stage B is ever spawned."""
    from tanukura_bento.guard import scan_spec

    target = spec_opt or spec
    if not target:
        _fail("bento guard scan-spec requires a spec file (SPEC or --spec)")
    pol, pdir = _load_policy(config or policy, denylist or denylist_ref)
    rep = scan_spec(target, pol, policy_dir=pdir)
    _emit_guard(rep, json_out=json_out, accept_warnings=accept_warnings, signoff_required=pol.require_human_signoff_on_flag,
                receipt_home=None, label="scan-spec")


def _print_wrap(res: dict, json_out: bool) -> None:
    if json_out:
        typer.echo(json.dumps(res, indent=2))
        return
    console.print(f"[bold yellow]Quarantined draft[/bold yellow] [cyan]{res['cartridge_id']}[/cyan] -> {res['cartridge_dir']}")
    console.print(f"Review cartridge.yaml, then run: bento cartridge approve-manifest {res['cartridge_dir']}")


@wrap_app.command("mcp")
def wrap_mcp_cmd(
    name: str = typer.Option(..., "--name"),
    cmd: str = typer.Option(..., "--cmd", help="Command that starts the MCP server over stdio"),
    egress: list[str] = typer.Option([], "--egress", help="Allowed egress domain (repeatable); default deny_all"),
    out: str = typer.Option("cartridges", "--out"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    from tanukura_bento.wrap import wrap_mcp

    _print_wrap(wrap_mcp(name, cmd, out, egress=list(egress), flat=True), json_out)


@wrap_app.command("openapi")
def wrap_openapi_cmd(
    name: str = typer.Option(..., "--name"),
    spec: str = typer.Option(..., "--spec", help="OpenAPI JSON file or URL"),
    read_only: bool = typer.Option(False, "--read-only"),
    out: str = typer.Option("cartridges", "--out"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    from tanukura_bento.wrap import wrap_openapi

    _print_wrap(wrap_openapi(name, spec, out, read_only=read_only, flat=True), json_out)


@wrap_app.command("cli")
def wrap_cli_cmd(
    name: str = typer.Option(..., "--name"),
    bin_path: str | None = typer.Option(None, "--bin", help="Executable to wrap; defaults to the cartridge name"),
    allow_read: list[str] = typer.Option([], "--allow-read"),
    deny_network: bool = typer.Option(True, "--deny-network/--allow-network"),
    out: str = typer.Option("cartridges", "--out"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    from tanukura_bento.wrap import wrap_cli

    _print_wrap(wrap_cli(name, bin_path or name, out, allow_read=list(allow_read), deny_network=deny_network, flat=True), json_out)


@cartridge_app.command("sign")
def cartridge_sign(
    path: str = typer.Argument(None, help="Cartridge directory"),
    path_opt: str | None = typer.Option(None, "--path", help="Cartridge directory (alias of PATH)"),
    bento_home: str | None = typer.Option(None, "--bento-home"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Write cartridge.sig (Ed25519 JWS over manifest + executable Merkle root + SBOM digest)."""
    from tanukura_bento.cartridge import sign_cartridge

    target = path_opt or path
    if not target:
        _fail("bento cartridge sign requires a cartridge directory (PATH or --path)")
    try:
        res = sign_cartridge(target, bento_home=bento_home)
    except (PermissionError, FileNotFoundError, ValueError) as exc:
        _fail(f"BENTO_ERR_CARTRIDGE_UNTRUSTED: {exc}")
    typer.echo(json.dumps(res, indent=2)) if json_out else console.print(f"[bold green]Signed[/bold green] {target} (kid={res['kid']})")


@cartridge_app.command("verify")
def cartridge_verify(
    path: str = typer.Argument(None, help="Cartridge directory"),
    path_opt: str | None = typer.Option(None, "--path", help="Cartridge directory (alias of PATH)"),
    crl: str | None = typer.Option(None, "--crl", help="Revocation list: {\"revoked_digests\": [<manifest sha256>]}"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Verify manifest digest, JWS signature, executable Merkle root, SBOM digest and CRL revocation."""
    from tanukura_bento.cartridge import verify_supply_chain

    target = path_opt or path
    if not target:
        _fail("bento cartridge verify requires a cartridge directory (PATH or --path)")
    try:
        res = verify_supply_chain(target, crl_path=crl)
    except (PermissionError, FileNotFoundError, ValueError) as exc:
        if json_out:
            typer.echo(json.dumps({"verified": False, "trust_level": "UNTRUSTED", "error": str(exc)}, indent=2))
        console.print(f"[bold red]UNTRUSTED[/bold red] {exc}", highlight=False)
        raise typer.Exit(code=1) from exc
    typer.echo(json.dumps(res, indent=2)) if json_out else console.print(
        f"[bold green]VERIFIED[/bold green] {target} (trust_level={res['trust_level']})")


@cartridge_app.command("verify-trust")
def cartridge_verify_trust(
    path: str = typer.Argument(None, help="Cartridge directory"),
    path_opt: str | None = typer.Option(None, "--path", help="Cartridge directory (alias of PATH)"),
    crl: str | None = typer.Option(None, "--crl"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Supervisor trust gate: quarantine status, signature, Merkle root, SBOM digest and CRL."""
    from tanukura_bento.cartridge import verify_supply_chain
    from tanukura_spec.manifest import _parse_yaml_subset

    target = path_opt or path
    if not target:
        _fail("bento cartridge verify-trust requires a cartridge directory (PATH or --path)")
    cdir = Path(target)
    try:
        doc = _parse_yaml_subset((cdir / "cartridge.yaml").read_text(encoding="utf-8-sig"))
        status = str((doc.get("lifecycle") or {}).get("status") or "") if isinstance(doc, dict) else ""
        if status == "quarantined_draft":
            raise PermissionError(
                f"BENTO_ERR_CARTRIDGE_UNTRUSTED: {cdir.name} is a quarantined_draft; review it and run "
                "`bento cartridge approve-manifest <id> --path <dir>` first"
            )
        res = verify_supply_chain(cdir, crl_path=crl)
    except (PermissionError, FileNotFoundError, ValueError, OSError) as exc:
        message = str(exc)
        if "BENTO_ERR_CARTRIDGE_UNTRUSTED" not in message:
            message = f"BENTO_ERR_CARTRIDGE_UNTRUSTED: {message}"
        if json_out:
            typer.echo(json.dumps({"verified": False, "trust_level": "UNTRUSTED", "error": message}, indent=2))
        console.print(f"[bold red]UNTRUSTED[/bold red] {message}", highlight=False)
        raise typer.Exit(code=1) from exc
    typer.echo(json.dumps(res, indent=2)) if json_out else console.print(
        f"[bold green]TRUSTED[/bold green] {cdir} (trust_level={res['trust_level']})")


@cartridge_app.command("approve-manifest")
def cartridge_approve(
    ident: str = typer.Argument(None, help="Cartridge id (with --path) or the cartridge directory"),
    path_opt: str | None = typer.Option(None, "--path", help="Cartridge directory"),
    bento_home: str | None = typer.Option(None, "--bento-home"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Human gate: promote a quarantined_draft to experimental and sign it."""
    from tanukura_bento.cartridge import approve_manifest

    target = path_opt or ident
    if not target:
        _fail("bento cartridge approve-manifest requires a cartridge directory (PATH or --path)")
    try:
        res = approve_manifest(target, bento_home=bento_home)
    except (ValueError, FileNotFoundError, PermissionError) as exc:
        _fail(f"bento cartridge approve-manifest: {exc}")
    if json_out:
        typer.echo(json.dumps(res, indent=2))
    else:
        console.print(f"[bold green]Approved[/bold green] {res['cartridge_dir']} -> {res['status']}")


def conform_command(
    path: str = typer.Argument(None, help="Cartridge directory containing cartridge.yaml"),
    strict: bool = typer.Option(False, "--strict", help="Treat SKIP as failure (required for `certified`)"),
    only: list[str] = typer.Option([], "--only", "--checks", help="Run only these check ids (e.g. C-04 or C-04,C-13)"),
    pythonpath: list[str] = typer.Option([], "--pythonpath", help="Extra PYTHONPATH entries for the worker"),
    self_test: bool = typer.Option(False, "--self-test", help="Scaffold, sign and conform the reference cartridge"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Run the 14-check conformance suite (C-01..C-14) against a Cartridge."""
    import tempfile

    from tanukura_bento.conform import run_conformance, scaffold_reference_cartridge
    from tanukura_bento.policy.cel_engine import _load_cipher_crest_engine

    if self_test:
        tmp = Path(tempfile.mkdtemp(prefix="bento-conform-ref-"))
        cc = _load_cipher_crest_engine()
        if cc is None:
            raise typer.BadParameter("cipher_crest.engine is required for --self-test signing")
        target = scaffold_reference_cartridge(tmp / "reference-worker", keypair=cc.generate_ed25519_keypair())
    elif path:
        target = Path(path)
    else:
        raise typer.BadParameter("PATH or --self-test is required")
    selected = [part.strip() for value in only for part in str(value).split(",") if part.strip()]
    rep = run_conformance(target, only=selected or None, pythonpath=list(pythonpath) or None)
    if json_out:
        typer.echo(json.dumps(rep.to_dict(), indent=2))
    else:
        t = Table(title=f"bento conform: {rep.cartridge_id}")
        for col in ("Check", "Status", "Detail"):
            t.add_column(col)
        for r in rep.results:
            colour = {"PASS": "green", "FAIL": "red", "SKIP": "yellow"}[r.status]
            t.add_row(f"{r.check_id} {r.title}", f"[{colour}]{r.status}[/{colour}]", r.detail)
        console.print(t)
        console.print(f"certified={rep.certified} passed={sum(r.status == 'PASS' for r in rep.results)} "
                      f"failed={len(rep.failed)} skipped={len(rep.skipped)}")
    if rep.failed or (strict and rep.skipped):
        raise typer.Exit(code=1)


def eval_command(
    path: str = typer.Argument(None, help="Cartridge directory, or a directory holding evals/golden.yaml"),
    cartridge: str | None = typer.Option(None, "--cartridge", "--path", help="Cartridge directory (alias of PATH)"),
    certify: bool = typer.Option(False, "--certify", help="Enforce N>=30, Wilson 95% LB, flake, drift and snap-off gates"),
    suite: str | None = typer.Option(None, "--suite", help="Override evals/golden.yaml"),
    trials: int | None = typer.Option(None, "--trials", help="Override trials per case"),
    canary: str | None = typer.Option(None, "--canary", help="Baseline/current token-probability canary JSON"),
    simulate_kl_drift: float | None = typer.Option(None, "--simulate-kl-drift", help="Drill: inject this KL divergence as the canary result"),
    offline_mock: bool = typer.Option(False, "--offline-mock", help="Certify from declared observations without a live provider"),
    pythonpath: list[str] = typer.Option([], "--pythonpath"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Run a Cartridge's golden eval suite; `--certify` applies the statistical certification criteria."""
    from tanukura_bento.evaluation import canary_drift, certify_offline_suite, run_eval

    path = cartridge or path
    if path is None and suite is None and simulate_kl_drift is None:
        _fail("bento eval requires PATH or --suite")
    suite_file = Path(suite) if suite else (Path(path) / "evals" / "golden.yaml" if path else None)
    cartridge_dir = Path(path) if path else None
    offline = offline_mock or cartridge_dir is None or not (cartridge_dir / "cartridge.yaml").is_file()
    if certify and offline:
        if suite_file is not None and suite_file.is_file():
            cert = certify_offline_suite(suite_file, canary_path=canary, simulated_drift=simulate_kl_drift)
        elif canary is not None or simulate_kl_drift is not None:
            cert = certify_offline_suite(None, canary_path=canary, simulated_drift=simulate_kl_drift)
        else:
            _fail(f"bento eval --certify: eval suite not found at {suite_file}")
        doc = cert.to_dict()
        _print_eval_gates(doc["gates"], json_out, doc)
        if not cert.certified:
            raise typer.Exit(code=1)
        return
    rep = run_eval(path, suite_path=suite, certify=certify, trials=trials, pythonpath=list(pythonpath) or None)
    if certify and canary is not None:
        drift = canary_drift(canary)
        rep.gates["model_drift"] = {"ok": drift is None, "detail": drift or "no silent model-provider drift"}
        rep.certified = all(g["ok"] for g in rep.gates.values())
    if json_out:
        typer.echo(json.dumps(rep.to_dict(), indent=2))
    else:
        for c in rep.cases:
            console.print(f"{c.case_id}: {c.passes}/{c.trials} wilson_lb={c.wilson_lower:.3f}")
        for name, g in rep.gates.items():
            console.print(f"[{'green' if g['ok'] else 'red'}]{name}[/{'green' if g['ok'] else 'red'}]: {g['detail']}")
        if certify:
            console.print(f"certified={rep.certified}")
    if certify and not rep.certified:
        raise typer.Exit(code=1)


def _print_eval_gates(gates: dict[str, dict], json_out: bool, doc: dict) -> None:
    if json_out:
        typer.echo(json.dumps(doc, indent=2))
        return
    for name, gate in gates.items():
        console.print(f"[{'green' if gate['ok'] else 'red'}]{name}[/{'green' if gate['ok'] else 'red'}]: {gate['detail']}")
    console.print(f"certified={doc['certified']}")


def graph_command(
    root: str = typer.Argument(".", help="Workspace root containing the repositories"),
    check: bool = typer.Option(False, "--check", help="Exit non-zero on Major or >1-Minor version skew"),
    out: str | None = typer.Option(None, "--out", help="Write PLATFORM_DEPENDENCY_GRAPH.json here"),
    workspace: str | None = typer.Option(None, "--workspace", help="Workspace of Cartridge manifests to graph"),
    manifest: str | None = typer.Option(None, "--manifest", "--input", help="JSON dependency manifest {packages: {name: {pkg: version}}}"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Build the cross-repo dependency graph and enforce the max-1-minor-version skew rule."""
    from tanukura_bento.graph import build_graph, build_graph_from_manifest, build_graph_from_workspace, write_graph

    try:
        if manifest:
            g = build_graph_from_manifest(manifest)
        elif workspace:
            g = build_graph_from_workspace(workspace)
        else:
            g = build_graph(root)
    except (OSError, ValueError) as exc:
        _fail(f"bento graph: {exc}")
    dest = Path(out) if out else Path(os.environ.get("BENTO_HOME") or ".") / "PLATFORM_DEPENDENCY_GRAPH.json"
    write_graph(g, dest)
    g["artifact"] = str(dest)
    if json_out:
        typer.echo(json.dumps(g, indent=2, default=list))
    else:
        console.print(f"{len(g['projects'])} project(s); {len(g['skew_errors'])} skew violation(s)")
        for s in g["skew_errors"]:
            console.print(f"[red]{s['code']}[/red] {s['package']}: " + ", ".join(
                f"{u['project']}>={'.'.join(map(str, u['min']))}" for u in s["users"]), highlight=False)
    if check and g["skew_errors"]:
        raise typer.Exit(code=1)


def register_wave_d_commands(app: typer.Typer) -> None:
    app.add_typer(guard_app, name="guard")
    app.add_typer(wrap_app, name="wrap")
    app.add_typer(cartridge_app, name="cartridge")
    app.command("conform")(conform_command)
    app.command("eval")(eval_command)
    app.command("graph")(graph_command)
