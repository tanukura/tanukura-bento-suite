"""CLI for inspecting and coordinating running Tanukura Bento Suite applications."""

from __future__ import annotations

import threading
import time
import webbrowser

import typer
import uvicorn
from rich.console import Console
from rich.table import Table

from tanukura_bento.bus import BentoEventBus
from tanukura_bento.hub_api import DEFAULT_HUB_PORT, create_hub_app
from tanukura_bento.manifest import BENTO_PORTS, BENTO_VERSION, get_bento_home
from tanukura_bento.registry import BentoRegistry

app = typer.Typer(
    name="bento",
    help=f"Tanukura Bento Suite (v{BENTO_VERSION}) platform CLI — launch Hub, inspect peers, ports, and cross-app events.",
)
console = Console()


@app.command()
def hub(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(DEFAULT_HUB_PORT, "--port", "-p"),
    no_browser: bool = typer.Option(False, "--no-browser"),
) -> None:
    """Launch the Tanukura Bento Hub web control plane on port 8760 (dogfoods Bento SDK)."""
    url = f"http://{host}:{port}"
    console.print(f"[bold cyan]Tanukura Bento Hub[/bold cyan] v{BENTO_VERSION} starting at [link={url}]{url}[/link]")
    if not no_browser:
        def _open() -> None:
            time.sleep(1.0)
            webbrowser.open(url)
        threading.Thread(target=_open, daemon=True).start()
    uvicorn.run(create_hub_app(host=host, port=port, register_bento=True), host=host, port=port, log_level="warning")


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


if __name__ == "__main__":
    app()
