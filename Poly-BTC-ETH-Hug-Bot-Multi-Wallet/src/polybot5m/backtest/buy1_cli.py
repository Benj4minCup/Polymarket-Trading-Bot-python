"""CLI: hug buy1 backtest on History logs + localhost dashboard."""

from __future__ import annotations

import json
import socket
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import click

from polybot5m.backtest.buy1_dashboard import render_dashboard_html
from polybot5m.backtest.buy1_history import run_buy1_history_backtest, write_backtest_json
from polybot5m.config import load_config


def _free_port(preferred: int) -> int:
    for port in range(preferred, preferred + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    return preferred


class _DashboardHandler(SimpleHTTPRequestHandler):
    dashboard_html: str = ""
    result_json: str = "{}"

    def log_message(self, format: str, *args) -> None:  # noqa: A003
        return

    def do_GET(self) -> None:  # noqa: N802
        if self.path.split("?")[0] in ("/", "/index.html"):
            body = self.dashboard_html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.split("?")[0] in ("/api/results", "/buy1_backtest.json"):
            body = self.result_json.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)


@click.command("buy1-backtest")
@click.option("--config", "-c", default="config/default.yaml", help="YAML config (buy1 section)")
@click.option(
    "--history-dir",
    default="/root/Jipred/History",
    type=click.Path(exists=True, file_okay=False),
    show_default=True,
    help="Folder with polybot5m_*.log and trading_process.jsonl",
)
@click.option(
    "--out",
    default="exports/buy1_backtest.json",
    type=click.Path(),
    show_default=True,
    help="Write backtest JSON here",
)
@click.option("--serve/--no-serve", default=True, help="Start localhost dashboard after backtest")
@click.option("--port", default=8765, show_default=True, help="Dashboard HTTP port")
@click.option("--open-browser/--no-open-browser", default=True, help="Open dashboard in browser")
def main(
    config: str,
    history_dir: str,
    out: str,
    serve: bool,
    port: int,
    open_browser: bool,
) -> None:
    """Replay hug buy1 on archived monitor logs and show results table."""
    settings = load_config(config)
    hist = Path(history_dir).resolve()
    out_path = Path(out).resolve()

    click.echo(f"Backtesting buy1 on {hist} ...")
    result = run_buy1_history_backtest(hist, settings=settings)
    write_backtest_json(result, out_path)

    click.echo(
        f"epochs={result['epochs_parsed']} trades={result['trade_count']} "
        f"win_rate={result['win_rate_pct']}% total_pnl={result['total_pnl']} "
        f"gross={result.get('total_pnl_gross')} fees={result.get('total_fees_usdc')}"
    )
    click.echo(f"Wrote {out_path}")

    if not serve:
        return

    html = render_dashboard_html()
    result_json = json.dumps(result)
    handler = type(
        "Handler",
        (_DashboardHandler,),
        {"dashboard_html": html, "result_json": result_json},
    )
    bind_port = _free_port(int(port))
    server = ThreadingHTTPServer(("127.0.0.1", bind_port), handler)
    url = f"http://127.0.0.1:{bind_port}/"
    click.echo(f"Dashboard: {url}")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        click.echo("Stopped.")


if __name__ == "__main__":
    main()
