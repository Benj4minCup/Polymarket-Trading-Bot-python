"""CLI: live buy1 paper trading dashboard."""

from __future__ import annotations

import json
import socket
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import click

from polybot5m.backtest.buy1_paper_dashboard import render_paper_dashboard_html
from polybot5m.backtest.buy1_paper_live import load_paper_buy1_results
from polybot5m.config import load_config


def _free_port(preferred: int, host: str = "127.0.0.1") -> int:
    for port in range(preferred, preferred + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            # Match ThreadingHTTPServer (allow_reuse_address=True) so a port stuck
            # in TIME_WAIT from a just-restarted dashboard is still considered free.
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((host, port))
            except OSError:
                continue
            return port
    return preferred


class _PaperDashboardHandler(SimpleHTTPRequestHandler):
    jsonl_path: Path = Path(".")
    logs_dir: Path = Path(".")
    config_path: str = "config/default.yaml"
    since_utc: str | None = None
    ignore_sleep: bool = False
    dashboard_title: str = "Buy1 Paper Trading Dashboard"

    def log_message(self, format: str, *args) -> None:  # noqa: A003
        return

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/api/results"):
            result = load_paper_buy1_results(
                jsonl_path=self.jsonl_path,
                logs_dir=self.logs_dir,
                settings=load_config(self.config_path),
                since_utc=self.since_utc,
                ignore_sleep=self.ignore_sleep,
            )
            body = json.dumps(result).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path in ("/", "/index.html"):
            body = render_paper_dashboard_html(title=self.dashboard_title).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)


@click.command("buy1-paper-dashboard")
@click.option("--config", "-c", default="config/default.yaml", help="YAML config (buy1 section)")
@click.option(
    "--jsonl",
    default="exports/trading_process.jsonl",
    type=click.Path(),
    show_default=True,
    help="Live trading_process.jsonl from paper bot",
)
@click.option(
    "--logs-dir",
    default="logs",
    type=click.Path(file_okay=False),
    show_default=True,
    help="Folder with polybot5m_*.log files",
)
@click.option(
    "--since",
    default=None,
    help="Only include trades on/after this UTC datetime (e.g. 2026-06-22T01:00:00)",
)
@click.option(
    "--no-sleep",
    is_flag=True,
    help="Replay monitor logs without sleep window (not jsonl triggers only)",
)
@click.option("--title", default=None, help="Dashboard page title")
@click.option("--port", default=8768, show_default=True, help="Dashboard HTTP port")
@click.option(
    "--host",
    default="127.0.0.1",
    show_default=True,
    help="Bind address (use 0.0.0.0 to allow access from other machines)",
)
@click.option("--open-browser/--no-open-browser", default=True, help="Open dashboard in browser")
def main(
    config: str,
    jsonl: str,
    logs_dir: str,
    since: str | None,
    no_sleep: bool,
    title: str | None,
    port: int,
    host: str,
    open_browser: bool,
) -> None:
    """Live buy1 paper dashboard — reads trading_process.jsonl + logs on each refresh."""
    jsonl_path = Path(jsonl).resolve()
    logs_path = Path(logs_dir).resolve()
    settings = load_config(config)
    dashboard_title = title or (
        "Buy1 Paper Dashboard" if no_sleep else "Buy1 Paper Trading Dashboard"
    )

    preview = load_paper_buy1_results(
        jsonl_path=jsonl_path,
        logs_dir=logs_path,
        settings=settings,
        since_utc=since,
        ignore_sleep=no_sleep,
    )
    click.echo(
        f"Paper trades={preview['trade_count']} settled={preview['settled_count']} "
        f"win_rate={preview['win_rate_pct']}% total_pnl={preview['total_pnl']}"
    )
    if since:
        click.echo(f"Since UTC: {since}")
    if no_sleep:
        click.echo("Mode: log replay without sleep window")

    handler = type(
        "Handler",
        (_PaperDashboardHandler,),
        {
            "jsonl_path": jsonl_path,
            "logs_dir": logs_path,
            "config_path": config,
            "since_utc": since,
            "ignore_sleep": no_sleep,
            "dashboard_title": dashboard_title,
        },
    )
    bind_port = _free_port(int(port), host)
    server = ThreadingHTTPServer((host, bind_port), handler)
    display_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
    url = f"http://{display_host}:{bind_port}/"
    click.echo(f"Paper dashboard: {url}")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        click.echo("Stopped.")


if __name__ == "__main__":
    main()
