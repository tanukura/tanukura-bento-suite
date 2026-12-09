"""CLI for inspecting, installing, and coordinating Tanukura · Bento Suite applications, TUI & MCP."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Annotated, Any

import typer
import uvicorn
from rich.console import Console
from rich.table import Table

from tanukura_bento.bus import BentoEventBus
from tanukura_bento.code_puppy import (
    handle_tanukura_command,
    install_into_code_puppy,
)
from tanukura_bento.code_puppy.tui import run_standalone_tui
from tanukura_bento.hub_api import DEFAULT_HUB_PORT, create_hub_app
from tanukura_bento.installer import (
    ALL_HARNESS_IDS,
    inspect_harness_installations,
    install_into_harnesses,
    install_pup_shim,
    uninstall_from_harnesses,
)
from tanukura_bento.manifest import BENTO_PORTS, BENTO_VERSION, get_bento_home
from tanukura_bento.mcp_server import create_standalone_mcp_http_app, run_stdio_mcp_server
from tanukura_bento.node_doctor import run_cluster_doctor
from tanukura_bento.pup_alias import install_pup_alias
from tanukura_bento.registry import BentoRegistry, sync_compat_registry_snapshot
from tanukura_bento.storage.sqlite_kit import (
    append_host_lifecycle_receipt,
    check_disk_watermarks,
    checkpoint_host_wals,
    create_hub_backup,
    initialize_host_stores,
    verify_backup,
)
from tanukura_bento.supervisor.breaker import BentodSupervisor
from tanukura_bento.supervisor.lock import read_active_endpoint
from tanukura_bento.supervisor.recover import run_recovery
from tanukura_bento.utf8 import ensure_utf8_output

ensure_utf8_output()  # before Typer renders help: 狸 is not in cp1252

app = typer.Typer(
    name="bento",
    help=(
        f"Tanukura Bento Suite (v{BENTO_VERSION}) platform CLI — launch TUI, MCP server, Web Hub, "
        "install across AI harnesses, and inspect peers, ports & events."
    ),
)
backup_app = typer.Typer(
    name="backup",
    help="Create and verify durable SQLite control-hub backups (DUR-08).",
)
app.add_typer(backup_app, name="backup")
policy_app = typer.Typer(
    name="policy",
    help="Compile, verify, and inspect local Google CEL policy bundles (.celbundle.jws).",
)
app.add_typer(policy_app, name="policy")
receipts_app = typer.Typer(
    name="receipts",
    help="Verify, reconcile, and export cryptographic ExecutionReceipt ledgers (WC-04).",
)
app.add_typer(receipts_app, name="receipts")
keys_app = typer.Typer(
    name="keys",
    help="Rotate and revoke host Ed25519 receipt signing keys in trust_root.jws & crl.jws.",
)
app.add_typer(keys_app, name="keys")
console = Console()

from tanukura_bento.cli_waved import register_wave_d_commands  # noqa: E402

register_wave_d_commands(app)


def mcp_stdio_entrypoint() -> None:
    """Direct console_scripts entrypoint for `tanukura-mcp`."""
    cp_only = "--control-plane-only" in sys.argv[1:]
    raise SystemExit(run_stdio_mcp_server(control_plane_only=cp_only))


_APP_BROWSER_CANDIDATES = (
    "msedge",
    "chrome",
    "chromium",
    "chromium-browser",
    "google-chrome",
)


def _validate_loopback_host(host: str) -> str:
    cleaned = host.strip()
    if cleaned.lower() not in {"127.0.0.1", "localhost", "::1", "[::1]"}:
        console.print(f"[bold red]Refusing non-loopback host[/bold red]: {cleaned!r}")
        raise typer.Exit(code=1)
    return cleaned


def _resolve_app_browser(browser: str | None = None) -> str:
    explicit = (browser or os.environ.get("BROWSER") or "").strip()
    if explicit:
        found = shutil.which(explicit)
        if found:
            return found
        cand = Path(explicit)
        if cand.is_file():
            return str(cand)
        console.print(f"[bold red]Browser binary not found[/bold red]: {explicit}")
        raise typer.Exit(code=1)

    for name in _APP_BROWSER_CANDIDATES:
        found = shutil.which(name)
        if found:
            return found

    if os.name == "nt":
        win_candidates = (
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        )
        for p in win_candidates:
            if p.is_file():
                return str(p)

    console.print("[bold red]Browser binary not found[/bold red]: install Edge/Chrome/Chromium or pass --browser.")
    raise typer.Exit(code=1)


def _probe_hub_health(url: str, *, timeout_sec: float = 0.5) -> bool:
    from tanukura_bento.auth import auth_headers

    health_url = f"{url.rstrip('/')}/api/health"
    req = urllib.request.Request(health_url, headers={"Accept": "application/json", **auth_headers()})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            return resp.status < 400
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError):
        return False


def _launch_app_window(browser_bin: str, url: str) -> subprocess.Popen[Any]:
    return subprocess.Popen(
        [browser_bin, f"--app={url}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
    )


@app.command()
def hub(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(DEFAULT_HUB_PORT, "--port", "-p"),
    no_browser: bool = typer.Option(False, "--no-browser"),
    app_mode: bool = typer.Option(False, "--app", help="Open the hub in standalone Chromium/Edge --app window mode"),
    browser: str | None = typer.Option(None, "--browser", help="Explicit browser executable for --app mode"),
) -> None:
    """Launch the Tanukura Bento Hub web control plane (+ `/mcp` endpoint) on port 8760."""
    _validate_loopback_host(host)
    url = f"http://{host}:{port}"
    browser_bin = _resolve_app_browser(browser) if app_mode else None
    console.print(f"[bold cyan]Tanukura Bento Hub[/bold cyan] v{BENTO_VERSION} starting at [link={url}]{url}[/link]")
    if app_mode and browser_bin is not None:
        def _open_app() -> None:
            time.sleep(1.0)
            _launch_app_window(browser_bin, url)
        threading.Thread(target=_open_app, daemon=True).start()
    elif not no_browser:
        def _open() -> None:
            time.sleep(1.0)
            webbrowser.open(url)
        threading.Thread(target=_open, daemon=True).start()
    uvicorn.run(create_hub_app(host=host, port=port, register_bento=True), host=host, port=port, log_level="warning")


@app.command("app")
def app_command(
    ctx: typer.Context,
    host: str = typer.Option("127.0.0.1", "--host", help="Loopback bind host"),
    port: int = typer.Option(DEFAULT_HUB_PORT, "--port", "-p", help="Hub/bentod port"),
    no_wait: bool = typer.Option(False, "--no-wait", help="Fail immediately if bentod/hub host is not already healthy"),
    browser: str | None = typer.Option(None, "--browser", help="Explicit Chromium/Edge binary for --app mode"),
) -> None:
    """Launch Tanukura Bento Hub in standalone PWA `--app={url}` window mode."""
    _validate_loopback_host(host)
    home = get_bento_home()
    port_explicit = getattr(ctx.get_parameter_source("port"), "name", "") == "COMMANDLINE"
    host_explicit = getattr(ctx.get_parameter_source("host"), "name", "") == "COMMANDLINE"
    if port_explicit or host_explicit:
        url = f"http://{host}:{port}"
    else:
        url = read_active_endpoint(home) or f"http://{host}:{port}"
    browser_bin = _resolve_app_browser(browser)

    if no_wait:
        if not _probe_hub_health(url, timeout_sec=0.5):
            console.print(f"[bold red]bentod / hub host unready[/bold red] at {url}")
            raise typer.Exit(code=1)
    elif not _probe_hub_health(url, timeout_sec=0.5):
        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
                subprocess, "DETACHED_PROCESS", 0
            )
        subprocess.Popen(
            [sys.executable, "-m", "tanukura_bento.cli", "up", "--host", host, "--port", str(port), "--no-open"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        deadline = time.monotonic() + 8.0
        ready = False
        while time.monotonic() < deadline:
            if _probe_hub_health(url, timeout_sec=0.4):
                ready = True
                break
            time.sleep(0.25)
        if not ready:
            console.print(f"[bold red]bentod / hub host unavailable[/bold red] at {url}")
            raise typer.Exit(code=1)

    _launch_app_window(browser_bin, url)
    console.print(f"[bold cyan]Tanukura Bento App[/bold cyan] launched at [link={url}]{url}[/link]")


@app.command("mcp")
def mcp_command(
    transport: str = typer.Option(
        "stdio",
        "--transport",
        "-t",
        help="MCP transport: `stdio` (default for local harnesses) or `http` (Streamable HTTP `/mcp`).",
    ),
    host: str = typer.Option("127.0.0.1", "--host", help="Bind host when `--transport http`."),
    port: int = typer.Option(8762, "--port", "-p", help="Bind port when `--transport http`."),
    watch_interval: float = typer.Option(
        1.0,
        "--watch-interval",
        help="Seconds between TUI loadout file checks for live `tools/list_changed` notifications.",
    ),
    control_plane_only: bool = typer.Option(
        False,
        "--control-plane-only",
        help="Expose only `tanukura_bento_loadout` + resources/templates/prompts (avoids duplicating native Code Puppy cartridge tools).",
    ),
) -> None:
    """Run the dynamic `tanukura-bento` MCP server (exposes only cartridges enabled in `bento tui`)."""
    mode = transport.strip().lower()
    if mode == "http":
        console.print(
            f"[bold #E03E26]狸[/bold #E03E26] [bold #F4E3C1]Tanukura · Bento MCP (Streamable HTTP)[/bold #F4E3C1] "
            f"listening at [cyan]http://{host}:{port}/mcp[/cyan]"
        )
        uvicorn.run(create_standalone_mcp_http_app(host=host, port=port), host=host, port=port, log_level="warning")
        return
    raise SystemExit(run_stdio_mcp_server(watch_interval_sec=watch_interval, control_plane_only=control_plane_only))


@app.command("install")
def install_command(
    harnesses: Annotated[
        list[str] | None,
        typer.Argument(
            help="Optional harness name(s), e.g. `code-puppy`, `cursor`, `all`, or `auto`.",
        ),
    ] = None,
    harness: Annotated[
        list[str] | None,
        typer.Option(
            "--harness",
            "--target",
            "-t",
            help=(
                "Harness target(s): `auto` (default, all detected), `all`, or any of: "
                + ", ".join(ALL_HARNESS_IDS)
            ),
        ),
    ] = None,
    check_status: bool = typer.Option(False, "--status", help="Inspect installation & Python ABI status across all harnesses"),
    uninstall: bool = typer.Option(False, "--uninstall", help="Cleanly remove Tanukura · Bento from target harness(es)"),
    tools_root: str | None = typer.Option(None, "--tools-root", help="Custom tanukura-tools monorepo path override"),
    no_uc_sync: bool = typer.Option(False, "--no-uc-sync", help="Skip syncing Code Puppy Universal Constructor wrappers"),
    target_version: str = typer.Option("auto", "--target-version", help="Code Puppy target mode: `auto`, `1.0`, or `0.0.x`"),
    project: str | None = typer.Option(
        None,
        "--project",
        help="Project root whose `.code_puppy/plugins/tanukura` is inspected by `--status` and removed by `--uninstall`",
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit machine-readable JSON summary"),
) -> None:
    """Durably install `tanukura-bento` (MCP server, skills, slash commands & ABI-safe runtime) into AI harnesses."""
    resolved_targets: list[str] = [*(harnesses or []), *(harness or [])]

    if check_status:
        audit = inspect_harness_installations(project_root=project)
        if json_out:
            typer.echo(json.dumps(audit, indent=2))
            return
        rt = audit["runtime"]
        console.print(
            f"[bold #E03E26]狸[/bold #E03E26] [bold #F4E3C1]Tanukura · Bento Harness & Runtime Doctor[/bold #F4E3C1]\n"
            f"  Runtime Python : [cyan]{rt['python_executable']}[/cyan] (ABI {rt['runtime_abi']}, {rt['source']})\n"
            f"  Current Host   : ABI {rt['host_abi']} · uv: {rt['uv_executable'] or 'not found'}"
        )
        tbl = Table(title="Supported AI Coding Harnesses")
        tbl.add_column("Harness", style="cyan")
        tbl.add_column("Name")
        tbl.add_column("Detected")
        tbl.add_column("Installed")
        tbl.add_column("Config Path", style="dim")
        for item in audit["harnesses"]:
            det_s = "[green]yes[/green]" if item["detected_on_system"] else "[dim]no[/dim]"
            inst_s = "[bold green]installed[/bold green]" if item["installed"] else "[dim]—[/dim]"
            tbl.add_row(item["harness"], item["display_name"], det_s, inst_s, item["config_file"])
        console.print(tbl)
        return

    if uninstall:
        rem = uninstall_from_harnesses(resolved_targets or ["all"], project_root=project)
        if json_out:
            typer.echo(json.dumps(rem, indent=2))
            return
        _print_uninstall_summary(rem)
        return

    res = install_into_harnesses(
        resolved_targets or ["auto"],
        tools_root=tools_root if tools_root else None,  # type: ignore[arg-type]
        sync_uc=not no_uc_sync,
        target_version=target_version,
    )
    if json_out:
        typer.echo(json.dumps(res, indent=2))
        return

    rt = res["runtime"]
    console.print(
        f"[bold #E03E26]狸[/bold #E03E26] [bold #F4E3C1]Tanukura · Bento Multi-Harness Installation Complete[/bold #F4E3C1]\n"
        f"  Runtime Python : [cyan]{rt['python']}[/cyan] (ABI {rt['abi']} · {rt['source']})\n"
        f"  MCP Launcher   : [cyan]{rt['mcp_entry']}[/cyan]\n"
        f"  Shared Loadout : [cyan]{rt['loadout_path']}[/cyan]\n"
        f"  TUI Control    : [bold]bento tui[/bold] (or [bold]uv run bento tui[/bold], or [bold]/t[/bold] in Code Puppy)"
    )
    tbl = Table(title=f"Configured Harnesses ({len(res['installed_harnesses'])})")
    tbl.add_column("Harness", style="cyan")
    tbl.add_column("Mechanism", style="green")
    tbl.add_column("Config File")
    for h in res["installed_harnesses"]:
        tbl.add_row(h["harness"], h["mechanism"], h["config_file"])
    console.print(tbl)


@app.command("uninstall")
def uninstall_command(
    harnesses: Annotated[
        list[str] | None,
        typer.Argument(help="Optional harness name(s) to remove, e.g. `code-puppy` or `all`."),
    ] = None,
    harness: Annotated[
        list[str] | None,
        typer.Option(
            "--harness",
            "--target",
            "-t",
            help="Harness target(s) to uninstall (`all` if omitted).",
        ),
    ] = None,
    project: str | None = typer.Option(
        None,
        "--project",
        help="Also remove a project-scoped Code Puppy plugin from <project>/.code_puppy/plugins/tanukura",
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit machine-readable JSON summary"),
) -> None:
    """Cleanly remove `tanukura-bento` hooks and MCP entries from target AI harness(es)."""
    resolved = [*(harnesses or []), *(harness or [])] or ["all"]
    rem = uninstall_from_harnesses(resolved, project_root=project)
    if json_out:
        typer.echo(json.dumps(rem, indent=2))
        return
    _print_uninstall_summary(rem)


def _print_uninstall_summary(rem: dict[str, Any]) -> None:
    """Report what the uninstall actually deleted, so a leftover folder is visible."""
    console.print(
        f"[bold #E03E26]狸[/bold #E03E26] Removed Tanukura · Bento from: "
        f"[cyan]{', '.join(rem['removed_from']) or 'none'}[/cyan]"
    )
    for path in rem.get("removed_paths", []):
        console.print(f"  [dim]deleted {path}[/dim]")
    for path in rem.get("revoked_approvals", []):
        console.print(f"  [dim]revoked approval {path}[/dim]")


def _run_install_puppy(
    *,
    puppy_home: str | None = None,
    project: str | None = None,
    tools_root: str | None = None,
    no_uc_sync: bool = False,
    target_version: str = "auto",
    json_out: bool = False,
) -> None:
    res = install_into_code_puppy(
        puppy_home=puppy_home,
        project_root=project,
        tools_root=tools_root,
        sync_uc=not no_uc_sync,
        clean_legacy_bridges=True,
        target_version=target_version,
    )
    res["pup_shim"] = install_pup_shim()
    res["pup_alias"] = install_pup_alias()
    if json_out:
        typer.echo(json.dumps(res, indent=2))
        return
    uc_count = res.get("uc_sync", {}).get("installed_count", 0)
    mode = res.get("target_version", "1.0")
    uc_note = (
        "[dim]skipped (Code Puppy 1.0 native Pax plugin)[/dim]"
        if mode == "1.0"
        else f"[green]{uc_count} bento.* cartridge wrappers[/green]"
    )
    shim = res["pup_shim"]
    launcher_note = (
        f"[cyan]{shim['cmd_shim']}[/cyan] — run [bold]tanukura-pup[/bold] for the splash takeover"
        if shim.get("installed")
        else f"[dim]skipped ({shim.get('reason', 'unknown')})[/dim]"
    )
    alias = res["pup_alias"]
    alias_note = (
        f"[cyan]{', '.join(alias['profiles'])}[/cyan] — [bold]pup[/bold] now runs the takeover"
        if alias.get("installed")
        else f"[dim]skipped ({alias.get('reason', 'unknown')})[/dim]"
    )
    trust_note = ""
    if res.get("scope") == "project":
        trust_note = (
            "\n  Trust      : [green]trusted automatically[/green]"
            if res.get("project_trusted")
            else "\n  Trust      : Run [bold]/puppy-plugins trust tanukura[/bold] inside `pup` to activate project plugin"
        )
    console.print(
        f"[bold #E03E26]狸[/bold #E03E26] [bold #F4E3C1]Tanukura · Bento Code Puppy Hub Installed ({res.get('scope', 'user')} · {mode})[/bold #F4E3C1]\n"
        f"  Plugin Dir : [cyan]{res['plugin_dir']}[/cyan]\n"
        f"  Config     : [cyan]{res['config_path']}[/cyan]\n"
        f"  UC Synced  : {uc_note}"
        f"{trust_note}\n"
        f"  Launcher   : {launcher_note}\n"
        f"  Alias      : {alias_note}\n"
        f"  Triggers   : [bold]/tanukura[/bold] · [bold]/t[/bold] · [bold]/t dash[/bold] · [bold]/狸[/bold]"
    )


@app.command("install-puppy")
def install_puppy(
    puppy_home: str | None = typer.Option(None, "--puppy-home", help="Custom ~/.code_puppy or $XDG_CONFIG_HOME/code_puppy override"),
    project: str | None = typer.Option(None, "--project", help="Install as a Code Puppy 1.0 project-scoped plugin in <project>/.code_puppy/plugins/tanukura"),
    tools_root: str | None = typer.Option(None, "--tools-root", help="Custom tanukura-tools monorepo path override"),
    no_uc_sync: bool = typer.Option(False, "--no-uc-sync", help="Skip syncing Universal Constructor bento.* wrappers"),
    target_version: str = typer.Option("auto", "--target-version", help="Code Puppy target mode: `auto`, `1.0`, or `0.0.x`"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON install summary"),
) -> None:
    """Install the unified 狸 Tanukura · Bento TUI, Command Center (`/t dash`), and cartridges into Code Puppy (`pup` 1.0 & 0.0.x)."""
    _run_install_puppy(
        puppy_home=puppy_home,
        project=project,
        tools_root=tools_root,
        no_uc_sync=no_uc_sync,
        target_version=target_version,
        json_out=json_out,
    )


@app.command("tui")
def tui_command() -> None:
    """Launch the interactive 狸 Tanukura · Bento TUI Control Center standalone (controls all harnesses!)."""
    run_standalone_tui()


@app.command("dash")
def dash_command(
    snapshot: bool = typer.Option(False, "--snapshot", "--once", help="Print a single Command Center frame and exit"),
    plain: bool = typer.Option(False, "--plain", help="Strip ANSI colors when using `--snapshot`"),
    view: str = typer.Option("0", "--view", help="Initial dashboard view index or name (0|overview, 1|mesh, 2|spark)"),
) -> None:
    """Launch the interactive 2D Command Center Dashboard (or emit a single frame with `--snapshot`)."""
    from tanukura_bento.code_puppy.dashboard import (
        render_code_puppy_dashboard_snapshot,
        run_code_puppy_dashboard,
    )

    v_norm = view.strip().lower()
    if v_norm in ("2", "spark", "sparks"):
        view_index = 2
    elif v_norm in ("1", "mesh", "harnesses"):
        view_index = 1
    else:
        try:
            view_index = max(0, min(2, int(v_norm)))
        except ValueError:
            view_index = 0

    if snapshot:
        typer.echo(render_code_puppy_dashboard_snapshot(plain=plain, view_index=view_index))
        return
    run_code_puppy_dashboard(use_terminal_session=True, view_index=view_index)


@app.command("puppy")
def puppy_cli(
    args: Annotated[list[str] | None, typer.Argument(help="Subcommand args, e.g. `status`, `preset visual`, `image standards`")] = None,
) -> None:
    """Run any `/tanukura` (`/t`) cartridge or loadout command from the Bento CLI (or `install` to wire Code Puppy)."""
    tokens = list(args or ["status"])
    if tokens[0].lower() == "install":
        _run_install_puppy()
        return
    typer.echo(handle_tanukura_command(tokens))


@app.command("puppy-doctor")
def puppy_doctor_cli(
    action: Annotated[str, typer.Argument(help="check | snapshot | list | restore")] = "check",
    target: Annotated[str | None, typer.Argument(help="Optional snapshot label (for `snapshot`) or snapshot ID/path (for `restore`)")] = None,
    dry_run: bool = typer.Option(False, "--dry-run", help="Verify snapshot checksums without modifying live files (for `restore`)"),
    json_out: bool = typer.Option(False, "--json", help="Emit machine-readable JSON only"),
) -> None:
    """Code Puppy / pydantic-ai-pax Upgrade Guard: verify all 10 integration seams, snapshot before upgrade, or restore."""
    from tanukura_bento.code_puppy.upgrade_guard import (
        create_upgrade_snapshot,
        format_seam_check_text,
        format_snapshot_text,
        list_upgrade_snapshots,
        restore_upgrade_snapshot,
        run_puppy_seam_check,
    )

    act = action.strip().lower()
    if act in ("check", "seams", "status"):
        report = run_puppy_seam_check()
        if json_out:
            typer.echo(json.dumps(report, indent=2, ensure_ascii=False))
        else:
            typer.echo(format_seam_check_text(report))
        if not report.get("ok"):
            raise typer.Exit(code=1)
        return

    if act in ("snapshot", "backup", "save"):
        res = create_upgrade_snapshot(label=target or "")
        if json_out:
            typer.echo(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            typer.echo(format_snapshot_text(res))
        return

    if act in ("list", "snapshots", "ls"):
        snaps = list_upgrade_snapshots()
        if json_out:
            typer.echo(json.dumps(snaps, indent=2, ensure_ascii=False))
            return
        if not snaps:
            typer.echo("No Code Puppy upgrade snapshots found. Run `bento puppy-doctor snapshot` before upgrading.")
            return
        for s in snaps:
            typer.echo(
                f"{s['snapshot_id']}  code-puppy={s['code_puppy_version']}  pax={s['pydantic_ai_pax_version']}  files={s['file_count']}  path={s['path']}"
            )
        return

    if act == "restore":
        if not target:
            typer.echo("Usage: bento puppy-doctor restore <snapshot-id-or-path> [--dry-run]", err=True)
            raise typer.Exit(code=2)
        res = restore_upgrade_snapshot(target, dry_run=dry_run)
        if json_out:
            typer.echo(json.dumps(res, indent=2, ensure_ascii=False))
        elif res.get("ok"):
            if dry_run:
                typer.echo(f"Dry-run OK: verified {res['verified_files']} files in {res['snapshot_id']}.")
            else:
                typer.echo(
                    f"Restored {res['restored_count']} files from {res['snapshot_id']} "
                    f"(safety backup saved at {res['pre_restore_backup']})."
                )
        else:
            typer.echo(f"Restore failed: {res.get('error')}", err=True)
            raise typer.Exit(code=1)
        return

    typer.echo(f"Unknown action {action!r}. Expected: check | snapshot | list | restore", err=True)
    raise typer.Exit(code=2)


@app.command(
    "oauth",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
def oauth_cli(ctx: typer.Context) -> None:
    """OAuth 2.0 Device Flow (RFC 8628) & Loopback PKCE (RFC 7636) via `key-keep` (same as `/t oauth`)."""
    from tanukura_bento.code_puppy.oauth_command import handle_oauth_subcommand

    typer.echo(handle_oauth_subcommand(list(ctx.args)))


@app.command()
def status() -> None:
    """Show all registered Bento apps and probe their live localhost health."""
    reg = BentoRegistry()
    peers = reg.discover_peers(verify_health=True)
    console.print(f"[bold cyan]Tanukura Bento Suite[/bold cyan] v{BENTO_VERSION} · home: {get_bento_home()}")
    if not peers:
        console.print("[yellow]No Bento apps currently registered.[/yellow]")
        return

    table = Table(title="Registered Bento Boxes")
    table.add_column("App ID", style="cyan")
    table.add_column("Version")
    table.add_column("URL")
    table.add_column("Status")
    table.add_column("Provides")
    for p in peers:
        m = p.manifest
        st = f"[green]online[/green] ({p.latency_ms}ms)" if p.online else f"[red]offline[/red] ({p.error})"
        table.add_row(m.app_id, m.version, m.base_url, st, ", ".join(m.provides) or "—")
    console.print(table)


@app.command()
def ports() -> None:
    """Display the reserved localhost port table for the Tanukura Bento Suite."""
    table = Table(title="Tanukura Bento Port Allocation")
    table.add_column("App ID", style="cyan")
    table.add_column("Port", style="bold")
    table.add_column("Default URL")
    for app_id, port in sorted(BENTO_PORTS.items(), key=lambda kv: kv[1]):
        table.add_row(app_id, str(port), f"http://127.0.0.1:{port}")
    table.add_row("future-boxes", "8771-8799", "Reserved for upcoming Bento tools")
    console.print(table)


@app.command()
def events(
    topic: str = typer.Option("*", "--topic", "-t", help="Glob pattern e.g. 'model.*' or 'pr.*'"),
    limit: int = typer.Option(25, "--limit", "-n"),
) -> None:
    """Tail recent cross-app events from the shared local Bento Event Bus."""
    bus = BentoEventBus()
    items, _ = bus.list_events(since_seq=0, topic_pattern=topic, limit=limit)
    if not items:
        console.print("[dim]No events recorded yet.[/dim]")
        return
    table = Table(title=f"Bento Event Bus ({len(items)})")
    table.add_column("Time", style="dim")
    table.add_column("Topic", style="cyan")
    table.add_column("Source", style="magenta")
    table.add_column("Payload")
    for e in items[-limit:]:
        table.add_row(e.timestamp[11:19], e.topic, e.source_app, str(e.payload)[:100])
    console.print(table)


@app.command("nodes-doctor")
def nodes_doctor(
    host: Annotated[
        list[str] | None,
        typer.Option("--host", "-H", help="SSH host alias(es); auto-discovered from ~/.ssh/config if omitted"),
    ] = None,
    rss_limit_mib: float = typer.Option(384.0, "--rss-limit-mib", help="Flag watched background daemons above this RSS (MiB)"),
    fix: bool = typer.Option(False, "--fix", help="Restart leaked background daemons to reclaim unified memory"),
    install_caps: bool = typer.Option(
        False,
        "--install-caps",
        help="Install durable systemd cgroup v2 MemoryMax drop-ins for polkit/bluetooth/wireplumber",
    ),
    cap_max_mib: int = typer.Option(256, "--cap-max-mib", help="systemd MemoryMax cap in MiB when --install-caps is set"),
    json_out: bool = typer.Option(False, "--json", help="Emit machine-readable JSON only"),
) -> None:
    """Check and heal leaked daemon memory on remote Linux / DGX Spark compute nodes."""
    bus = BentoEventBus()
    res = run_cluster_doctor(
        hosts=host or None,
        rss_limit_mib=rss_limit_mib,
        fix=fix,
        install_cgroup_caps=install_caps,
        cap_max_mib=cap_max_mib,
        event_bus=bus,
    )
    if json_out:
        typer.echo(json.dumps(res, indent=2))
        return
    if not res["nodes"]:
        console.print("[yellow]No SSH cluster hosts discovered or specified.[/yellow]")
        return
    table = Table(title="Bento Cluster Node Memory & Daemon Doctor")
    table.add_column("Host", style="cyan")
    table.add_column("MemAvail (GiB)")
    table.add_column("Reclaimed")
    table.add_column("Leaked Daemons")
    table.add_column("Actions")
    for n in res["nodes"]:
        if not n["reachable"]:
            table.add_row(n["target"], "—", "—", f"[red]{n['error']}[/red]", "unreachable")
            continue
        leaks_str = (
            ", ".join(f"{d['comm']} ({d['rss_mib']} MiB)" for d in n["leaked_daemons"])
            if n["leaked_daemons"]
            else "[green]clean[/green]"
        )
        acts = []
        if n["restarted_services"]:
            acts.append("restarted: " + ", ".join(n["restarted_services"]))
        if n["installed_cgroup_caps"]:
            acts.append(f"capped ({len(n['installed_cgroup_caps'])})")
        mem_str = (
            f"{n['mem_available_before_gib']} -> [green]{n['mem_available_after_gib']}[/green]"
            if n["reclaimed_mib"] > 0
            else f"{n['mem_available_after_gib']} / {n['mem_total_gib']}"
        )
        table.add_row(
            n["hostname"] or n["target"],
            mem_str,
            f"+{n['reclaimed_mib']} MiB" if n["reclaimed_mib"] > 0 else "0 MiB",
            leaks_str,
            "; ".join(acts) or "inspect-only",
        )
    console.print(table)


def _wait_for_active_endpoint(
    home: Path,
    *,
    timeout_sec: float = 1.5,
    poll_interval_sec: float = 0.025,
) -> str | None:
    """Poll `state/gateway.endpoint` briefly on lock contention for the lock winner to flush."""
    deadline = time.monotonic() + timeout_sec
    while True:
        active = read_active_endpoint(home)
        if active:
            return active
        if time.monotonic() >= deadline:
            return None
        time.sleep(poll_interval_sec)


@app.command("up")
def up_command(
    host: str = typer.Option("127.0.0.1", "--host", help="Loopback bind host"),
    port: int = typer.Option(DEFAULT_HUB_PORT, "--port", "-p", help="Bind port"),
    no_open: bool = typer.Option(False, "--no-open", help="Do not open browser automatically"),
    no_browser: bool = typer.Option(False, "--no-browser", help="Alias for --no-open"),
) -> None:
    """Boot the single-ingress `bentod` host (`DUR-01` lock, `DUR-02` recovery, Hub + `/c/*` proxy)."""
    from tanukura_bento.gateway.app import create_gateway_app

    home = get_bento_home()
    sup = BentodSupervisor(bento_home=home, host=host, port=port)
    try:
        boot_epoch = sup.acquire_lock(host=host, port=port)
    except (OSError, RuntimeError):
        active = _wait_for_active_endpoint(home) or f"http://{host}:{port}"
        console.print(f"[cyan]bentod already active[/cyan] at [link={active}]{active}[/link] (attached)")
        return

    stop_bg = threading.Event()
    try:
        run_recovery(home)
        initialize_host_stores(home)
        url = f"http://{host}:{port}"
        append_host_lifecycle_receipt(
            home,
            "host.booted.v1",
            {"boot_epoch": boot_epoch, "endpoint": url, "host": host, "port": port},
        )
        sync_compat_registry_snapshot(home)

        def _maintenance_loop() -> None:
            while not stop_bg.wait(60.0):
                try:
                    check_disk_watermarks(home)
                    checkpoint_host_wals(home, mode="PASSIVE")
                except Exception:
                    continue

        bg_thread = threading.Thread(target=_maintenance_loop, name="bentod-dur03", daemon=True)
        bg_thread.start()

        console.print(
            f"[bold cyan]Tanukura bentod[/bold cyan] v{BENTO_VERSION} (boot_epoch={boot_epoch}) "
            f"listening at [link={url}]{url}[/link]"
        )
        if not no_open and not no_browser:
            def _open() -> None:
                time.sleep(1.0)
                webbrowser.open(url)
            threading.Thread(target=_open, daemon=True).start()

        gw_app = create_gateway_app(
            bento_home=home,
            host=host,
            port=port,
            register_bento=True,
            supervisor=sup,
        )
        uvicorn.run(gw_app, host=host, port=port, log_level="warning")
    finally:
        stop_bg.set()
        sup.release_lock()


@app.command("recover")
def recover_command(
    json_out: bool = typer.Option(False, "--json", help="Emit machine-readable JSON recovery summary"),
) -> None:
    """Run the 5-step idempotent `DUR-02` host crash-recovery sweep."""
    res = run_recovery(get_bento_home())
    if json_out:
        typer.echo(json.dumps(res, indent=2))
        return
    console.print(
        f"[bold green]bentod recovery complete[/bold green] · "
        f"tmp={len(res['cleaned_tmp'])} · socks={len(res['cleaned_socks'])} · "
        f"reaped={len(res['reaped_workers'])} · spared={len(res['spared_pid_reuse'])}"
    )


@backup_app.command("create")
def backup_create_command(
    json_out: bool = typer.Option(False, "--json", help="Emit machine-readable JSON backup summary"),
) -> None:
    """Create a durable `VACUUM INTO` snapshot of `control/hub.db` (`DUR-08`)."""
    res = create_hub_backup(get_bento_home())
    if json_out:
        typer.echo(json.dumps(res, indent=2))
        return
    console.print(
        f"[bold green]Backup created[/bold green]: [cyan]{res['backup_path']}[/cyan] "
        f"(sha256={res['sha256'][:16]}...)"
    )


@backup_app.command("verify")
def backup_verify_command(
    path: str | None = typer.Option(None, "--path", "-p", help="Explicit backup .db path to verify"),
    json_out: bool = typer.Option(False, "--json", help="Emit machine-readable JSON verification result"),
) -> None:
    """Verify backup integrity in an isolated temp dir (`DUR-08`); logs `RISK-BACKUP-CORRUPT` on failure."""
    res = verify_backup(get_bento_home(), backup_path=path)
    if json_out:
        typer.echo(json.dumps(res, indent=2))
    elif res.get("verified"):
        console.print(
            f"[bold green]Backup verified OK[/bold green]: [cyan]{res['backup_path']}[/cyan]"
        )
    else:
        console.print(
            f"[bold red]Backup verification FAILED[/bold red] ({res.get('risk_id')}): {res.get('error')}"
        )
    if not res.get("verified"):
        raise typer.Exit(code=1)


@app.command("approve")
def approve_command(
    approval_id: str = typer.Argument(..., help="Pending PEP-5 approval ID to sign and approve"),
    approver: str = typer.Option("local-operator", "--approver", help="Human approver identifier"),
    bento_home: str | None = typer.Option(None, "--bento-home", help="Override BENTO_HOME directory"),
    json_out: bool = typer.Option(False, "--json", help="Emit machine-readable JSON approval summary"),
) -> None:
    """Sign and approve a pending `PEP-5` human approval request in `control/hub.db`."""
    from tanukura_bento.policy.approvals import approve_pending_approval

    home = Path(bento_home).resolve() if bento_home else get_bento_home()
    try:
        res = approve_pending_approval(home, approval_id, approver=approver)
    except ValueError as exc:
        if json_out:
            typer.echo(json.dumps({"ok": False, "approval_id": approval_id, "error": str(exc)}, indent=2))
        else:
            console.print(f"[bold red]Approval failed[/bold red]: {exc}")
        raise typer.Exit(code=1) from None

    if json_out:
        typer.echo(json.dumps(res, indent=2))
        return
    console.print(
        f"[bold green]Approved PEP-5 request[/bold green] [cyan]{res['approval_id']}[/cyan] "
        f"(sha256={res['approved_params_sha256'][:16]}...)"
    )


@policy_app.command("status")
def policy_status_command(
    bento_home: str | None = typer.Option(None, "--bento-home", help="Override BENTO_HOME directory"),
    json_out: bool = typer.Option(False, "--json", help="Emit machine-readable JSON status"),
) -> None:
    """Inspect active `.celbundle.jws` policy status (fail-safe read-only)."""
    from tanukura_bento.policy.port import PolicyEngine

    home = Path(bento_home).resolve() if bento_home else get_bento_home()
    engine = PolicyEngine(bento_home=home)
    ok, err = engine._ensure_active_bundle()
    payload = {
        "valid": ok,
        "error": err,
        "bundle_id": engine._active_bundle_id,
        "policy_bundle_sha256": engine._active_bundle_sha256,
        "min_accepted_bundle_epoch": engine.get_min_accepted_bundle_epoch(),
        "bundle_path": str(engine._explicit_bundle_path or engine.default_bundle_path),
    }
    if json_out:
        typer.echo(json.dumps(payload, indent=2))
        return
    if ok:
        console.print(
            f"[bold green]Policy bundle active[/bold green]: [cyan]{payload['bundle_id']}[/cyan] "
            f"(min_epoch={payload['min_accepted_bundle_epoch']}, sha256={payload['policy_bundle_sha256'][:16]}...)"
        )
    else:
        console.print(f"[bold yellow]Policy bundle fail-closed[/bold yellow]: {err}")


@policy_app.command("verify")
def policy_verify_command(
    bundle: str | None = typer.Option(None, "--bundle", "-b", help="Path to .celbundle.jws (defaults to active)"),
    bento_home: str | None = typer.Option(None, "--bento-home", help="Override BENTO_HOME directory"),
    json_out: bool = typer.Option(False, "--json", help="Emit machine-readable JSON verification result"),
) -> None:
    """Verify `.celbundle.jws` Ed25519 signature, staleness TTL, and epoch monotonicity."""
    from tanukura_bento.policy.port import PolicyEngine

    home = Path(bento_home).resolve() if bento_home else get_bento_home()
    target = Path(bundle).resolve() if bundle else (home / "policy" / "active.celbundle.jws")
    engine = PolicyEngine(bento_home=home, bundle_path=target)
    ok, err = engine._ensure_active_bundle()
    payload = {
        "verified": ok,
        "error": err,
        "bundle_id": engine._active_bundle_id,
        "policy_bundle_sha256": engine._active_bundle_sha256,
        "min_accepted_bundle_epoch": engine.get_min_accepted_bundle_epoch(),
        "bundle_path": str(target),
    }
    if json_out:
        typer.echo(json.dumps(payload, indent=2))
    elif ok:
        console.print(f"[bold green]Policy verified OK[/bold green]: [cyan]{target}[/cyan]")
    else:
        console.print(f"[bold red]Policy verification FAILED[/bold red]: {err}")
    if not ok:
        raise typer.Exit(code=1)


@policy_app.command("compile")
def policy_compile_command(
    input_path: str | None = typer.Option(None, "--input", "-i", help="JSON bundle/rules file (defaults to baseline rules)"),
    output_path: str | None = typer.Option(None, "--output", "-o", help="Output .celbundle.jws path (defaults to active bundle)"),
    epoch: int | None = typer.Option(None, "--epoch", help="Override bundle_epoch"),
    bento_home: str | None = typer.Option(None, "--bento-home", help="Override BENTO_HOME directory"),
    json_out: bool = typer.Option(False, "--json", help="Emit machine-readable JSON compile result"),
) -> None:
    """Compile CEL rules and sign a `.celbundle.jws` bundle with Ed25519."""
    from tanukura_bento.policy.cel_engine import DEFAULT_BUNDLE_ID, DEFAULT_CEL_RULES, compile_cel
    from tanukura_bento.policy.port import PolicyEngine
    from tanukura_bento.storage.atomic import atomic_write_text

    home = Path(bento_home).resolve() if bento_home else get_bento_home()
    engine = PolicyEngine(bento_home=home)
    spec_data: dict[str, object] = {}
    if input_path:
        spec_data = json.loads(Path(input_path).read_text(encoding="utf-8"))

    rules = list(spec_data.get("rules") if isinstance(spec_data.get("rules"), list) else DEFAULT_CEL_RULES)  # type: ignore[arg-type]
    for r in rules:
        if isinstance(r, dict) and r.get("condition"):
            compile_cel(str(r["condition"]))

    eff_epoch = int(epoch if epoch is not None else spec_data.get("bundle_epoch", max(1, engine.get_min_accepted_bundle_epoch())))
    jws = engine.build_signed_test_bundle(
        bundle_epoch=eff_epoch,
        bundle_id=str(spec_data.get("bundle_id") or DEFAULT_BUNDLE_ID),
        rules=rules,  # type: ignore[arg-type]
    )
    if output_path:
        out_p = Path(output_path).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(out_p, jws + "\n")
        res = {
            "compiled": True,
            "bundle_epoch": eff_epoch,
            "rule_count": len(rules),
            "output_path": str(out_p),
        }
    else:
        res = engine.load_signed_bundle(jws)
        res["compiled"] = True

    if json_out:
        typer.echo(json.dumps(res, indent=2))
        return
    console.print(f"[bold green]Compiled & signed CEL bundle[/bold green] (epoch={eff_epoch}, rules={len(rules)})")


@receipts_app.command("verify")
def receipts_verify_command(
    ledger: str | None = typer.Option(
        None,
        "--ledger",
        "-l",
        help="Path to ledger .db file OR receipts/ directory (defaults to ${BENTO_HOME}/receipts).",
    ),
    trust_root: str | None = typer.Option(
        None,
        "--trust-root",
        help="Path to trust_root.jws manifest (defaults alongside ledger).",
    ),
    anchors: str | None = typer.Option(
        None,
        "--anchors",
        help="Optional path to external anchors.jsonl witness log.",
    ),
    from_seq: int = typer.Option(0, "--from-seq", help="Verify receipts starting from sequence number."),
    json_out: bool = typer.Option(False, "--json", help="Emit machine-readable JSON verification report"),
) -> None:
    """Offline 6-step verification of ledger `.db` / `.jsonl.zst` segments and `trust_root.jws`."""
    from tanukura_bento.receipts.verify import verify_ledger

    target = Path(ledger).resolve() if ledger else (get_bento_home() / "receipts")
    res = verify_ledger(
        target,
        trust_root_path=trust_root,
        anchors_path=anchors,
        from_seq=from_seq,
    )
    if json_out:
        typer.echo(json.dumps(res, indent=2))
    elif res.get("verified"):
        console.print(
            f"[bold green]ReceiptLedger verified OK[/bold green] "
            f"(receipts={res['verified_count']}, seq={res['first_seq']}..{res['last_seq']})"
        )
    else:
        err_str = "; ".join(res.get("errors") or ["VERIFY_ERR_UNKNOWN"])
        console.print(f"[bold red]ReceiptLedger verification FAILED[/bold red]: {err_str}")
    if not res.get("verified"):
        raise typer.Exit(code=1)


@receipts_app.command("reconcile")
def receipts_reconcile_command(
    bento_home: str | None = typer.Option(None, "--bento-home", help="Override BENTO_HOME directory"),
    json_out: bool = typer.Option(False, "--json", help="Emit machine-readable JSON reconciliation summary"),
) -> None:
    """Reconcile external anchors, sealed segments, and `DUR-10` outbox cursors."""
    from tanukura_bento.receipts.outbox import reconcile_ledger

    home = Path(bento_home).resolve() if bento_home else get_bento_home()
    res = reconcile_ledger(home)
    if json_out:
        typer.echo(json.dumps(res, indent=2))
        return
    console.print(
        f"[bold green]ReceiptLedger reconciled[/bold green] "
        f"(local_max_seq={res['local_max_seq']}, anchored_last_seq={res['anchored_last_seq']}, "
        f"rollback_reconciled={res['rollback_reconciled']})"
    )


@receipts_app.command("export")
def receipts_export_command(
    workflow_run_id: str = typer.Option("", "--workflow-run-id", help="Filter exported receipts by workflow_run_id"),
    fmt: str = typer.Option("intoto", "--format", help="Export format: intoto or jsonl"),
    bento_home: str | None = typer.Option(None, "--bento-home", help="Override BENTO_HOME directory"),
    json_out: bool = typer.Option(False, "--json", help="Emit machine-readable JSON evidence bundle"),
) -> None:
    """Export signed in-toto ExecutionReceipt evidence bundle."""
    from tanukura_bento.receipts.ledger import ReceiptLedger

    home = Path(bento_home).resolve() if bento_home else get_bento_home()
    ledger = ReceiptLedger(bento_home=home)
    try:
        res = ledger.export_evidence(workflow_run_id=workflow_run_id, fmt=fmt)
    finally:
        ledger.close()
    if json_out or fmt == "intoto":
        typer.echo(json.dumps(res, indent=2))
        return
    for stmt in res["statements"]:
        typer.echo(json.dumps(stmt, sort_keys=True, ensure_ascii=False))


@keys_app.command("rotate")
def keys_rotate_command(
    bento_home: str | None = typer.Option(None, "--bento-home", help="Override BENTO_HOME directory"),
    json_out: bool = typer.Option(False, "--json", help="Emit machine-readable JSON key rotation summary"),
) -> None:
    """Rotate host Ed25519 signing key (`key.rotated.v1` dual-signed in `trust_root.jws`)."""
    from tanukura_bento.receipts.keys import rotate_host_key

    home = Path(bento_home).resolve() if bento_home else get_bento_home()
    res = rotate_host_key(home)
    if json_out:
        typer.echo(json.dumps(res, indent=2))
        return
    console.print(
        f"[bold green]Rotated host signing key[/bold green]: "
        f"[cyan]{res['old_kid']}[/cyan] -> [cyan]{res['new_kid']}[/cyan] (effective_seq={res['effective_seq']})"
    )


@keys_app.command("revoke")
def keys_revoke_command(
    kid: str = typer.Option(..., "--kid", help="Key ID (RFC 7638 thumbprint) to revoke"),
    compromised_at_seq: int = typer.Option(..., "--compromised-at-seq", help="Last valid sequence number before compromise"),
    reason: str = typer.Option("compromised", "--reason", help="Revocation reason"),
    bento_home: str | None = typer.Option(None, "--bento-home", help="Override BENTO_HOME directory"),
    json_out: bool = typer.Option(False, "--json", help="Emit machine-readable JSON revocation summary"),
) -> None:
    """Revoke *kid* effective ``seq > compromised_at_seq`` in `trust_root.jws` and `crl.jws`."""
    from tanukura_bento.receipts.keys import revoke_key

    home = Path(bento_home).resolve() if bento_home else get_bento_home()
    res = revoke_key(home, kid=kid, compromised_at_seq=compromised_at_seq, reason=reason)
    if json_out:
        typer.echo(json.dumps(res, indent=2))
        return
    console.print(
        f"[bold yellow]Revoked key[/bold yellow] [cyan]{res['kid']}[/cyan] "
        f"(compromised_at_seq={res['compromised_at_seq']})"
    )


if __name__ == "__main__":
    app()
