"""CLI for inspecting, installing, and coordinating Tanukura · Bento Suite applications, TUI & MCP."""

from __future__ import annotations

import json
import threading
import time
import webbrowser
from typing import Annotated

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
    uninstall_from_harnesses,
)
from tanukura_bento.manifest import BENTO_PORTS, BENTO_VERSION, get_bento_home
from tanukura_bento.mcp_server import create_standalone_mcp_http_app, run_stdio_mcp_server
from tanukura_bento.node_doctor import run_cluster_doctor
from tanukura_bento.registry import BentoRegistry

app = typer.Typer(
    name="bento",
    help=(
        f"Tanukura Bento Suite (v{BENTO_VERSION}) platform CLI — launch TUI, MCP server, Web Hub, "
        "install across AI harnesses, and inspect peers, ports & events."
    ),
)
console = Console()


def mcp_stdio_entrypoint() -> None:
    """Direct console_scripts entrypoint for `tanukura-mcp`."""
    raise SystemExit(run_stdio_mcp_server())


@app.command()
def hub(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(DEFAULT_HUB_PORT, "--port", "-p"),
    no_browser: bool = typer.Option(False, "--no-browser"),
) -> None:
    """Launch the Tanukura Bento Hub web control plane (+ `/mcp` endpoint) on port 8760."""
    url = f"http://{host}:{port}"
    console.print(f"[bold cyan]Tanukura Bento Hub[/bold cyan] v{BENTO_VERSION} starting at [link={url}]{url}[/link]")
    if not no_browser:
        def _open() -> None:
            time.sleep(1.0)
            webbrowser.open(url)
        threading.Thread(target=_open, daemon=True).start()
    uvicorn.run(create_hub_app(host=host, port=port, register_bento=True), host=host, port=port, log_level="warning")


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
) -> None:
    """Run the dynamic `tanukura-bento` MCP server (exposes only cartridges enabled in `bento tui`)."""
    mode = transport.strip().lower()
    if mode == "http":
        console.print(
            f"[bold #E03E26]狸[/bold #E03E26] [bold #F4E3C1]Tanukura · Bento MCP (Streamable HTTP)[/bold #F4E3C1] "
            f"listening at [cyan]http://{host}:{port}/mcp[/cyan]"
        )
        uvicorn.run(create_standalone_mcp_http_app(), host=host, port=port, log_level="warning")
        return
    raise SystemExit(run_stdio_mcp_server(watch_interval_sec=watch_interval))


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
    json_out: bool = typer.Option(False, "--json", help="Emit machine-readable JSON summary"),
) -> None:
    """Durably install `tanukura-bento` (MCP server, skills, slash commands & ABI-safe runtime) into AI harnesses."""
    resolved_targets: list[str] = [*(harnesses or []), *(harness or [])]

    if check_status:
        audit = inspect_harness_installations()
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
        rem = uninstall_from_harnesses(resolved_targets or ["all"])
        if json_out:
            typer.echo(json.dumps(rem, indent=2))
            return
        console.print(
            f"[bold #E03E26]狸[/bold #E03E26] Removed Tanukura · Bento from: "
            f"[cyan]{', '.join(rem['removed_from']) or 'none'}[/cyan]"
        )
        return

    res = install_into_harnesses(
        resolved_targets or ["auto"],
        tools_root=tools_root if tools_root else None,  # type: ignore[arg-type]
        sync_uc=not no_uc_sync,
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
    json_out: bool = typer.Option(False, "--json", help="Emit machine-readable JSON summary"),
) -> None:
    """Cleanly remove `tanukura-bento` hooks and MCP entries from target AI harness(es)."""
    resolved = [*(harnesses or []), *(harness or [])] or ["all"]
    rem = uninstall_from_harnesses(resolved)
    if json_out:
        typer.echo(json.dumps(rem, indent=2))
        return
    console.print(
        f"[bold #E03E26]狸[/bold #E03E26] Removed Tanukura · Bento from: "
        f"[cyan]{', '.join(rem['removed_from']) or 'none'}[/cyan]"
    )


@app.command("install-puppy")
def install_puppy(
    puppy_home: str | None = typer.Option(None, "--puppy-home", help="Custom ~/.code_puppy or $XDG_CONFIG_HOME/code_puppy override"),
    project: str | None = typer.Option(None, "--project", help="Install as a Code Puppy 1.0 project-scoped plugin in <project>/.code_puppy/plugins/tanukura"),
    tools_root: str | None = typer.Option(None, "--tools-root", help="Custom tanukura-tools monorepo path override"),
    no_uc_sync: bool = typer.Option(False, "--no-uc-sync", help="Skip syncing Universal Constructor bento.* wrappers"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON install summary"),
) -> None:
    """Install the unified 狸 Tanukura · Bento TUI, Command Center (`/t dash`), and cartridges into Code Puppy (`pup` 1.0 & 0.0.x)."""
    res = install_into_code_puppy(
        puppy_home=puppy_home,
        project_root=project,
        tools_root=tools_root,
        sync_uc=not no_uc_sync,
        clean_legacy_bridges=True,
    )
    if json_out:
        typer.echo(json.dumps(res, indent=2))
        return
    uc_count = res.get("uc_sync", {}).get("installed_count", 0)
    trust_note = ""
    if res.get("scope") == "project":
        trust_note = (
            "\n  Trust      : [green]trusted automatically[/green]"
            if res.get("project_trusted")
            else "\n  Trust      : Run [bold]/puppy-plugins trust tanukura[/bold] inside `pup` to activate project plugin"
        )
    console.print(
        f"[bold #E03E26]狸[/bold #E03E26] [bold #F4E3C1]Tanukura · Bento Code Puppy Hub Installed ({res.get('scope', 'user')})[/bold #F4E3C1]\n"
        f"  Plugin Dir : [cyan]{res['plugin_dir']}[/cyan]\n"
        f"  Config     : [cyan]{res['config_path']}[/cyan]\n"
        f"  UC Synced  : [green]{uc_count} bento.* cartridge wrappers[/green]"
        f"{trust_note}\n"
        f"  Triggers   : [bold]/tanukura[/bold] · [bold]/t[/bold] · [bold]/t dash[/bold] · [bold]/狸[/bold]"
    )


@app.command("tui")
def tui_command() -> None:
    """Launch the interactive 狸 Tanukura · Bento TUI Control Center standalone (controls all harnesses!)."""
    run_standalone_tui()


@app.command("dash")
def dash_command(
    snapshot: bool = typer.Option(False, "--snapshot", "--once", help="Print a single Command Center frame and exit"),
    plain: bool = typer.Option(False, "--plain", help="Strip ANSI colors when using `--snapshot`"),
) -> None:
    """Launch the interactive 2D Command Center Dashboard (or emit a single frame with `--snapshot`)."""
    from tanukura_bento.code_puppy.dashboard import (
        render_code_puppy_dashboard_snapshot,
        run_code_puppy_dashboard,
    )

    if snapshot:
        typer.echo(render_code_puppy_dashboard_snapshot(plain=plain))
        return
    run_code_puppy_dashboard(use_terminal_session=True)


@app.command("puppy")
def puppy_cli(
    args: Annotated[list[str] | None, typer.Argument(help="Subcommand args, e.g. `status`, `preset visual`, `image standards`")] = None,
) -> None:
    """Run any `/tanukura` (`/t`) cartridge or loadout command from the Bento CLI (or `install` to wire Code Puppy)."""
    tokens = list(args or ["status"])
    if tokens[0].lower() == "install":
        install_puppy(puppy_home=None, tools_root=None, no_uc_sync=False, json_out=False)
        return
    typer.echo(handle_tanukura_command(tokens))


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


if __name__ == "__main__":
    app()
