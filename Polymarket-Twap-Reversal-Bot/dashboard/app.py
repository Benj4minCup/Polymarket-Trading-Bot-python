#!/usr/bin/env python3
"""Localhost BTC dashboard (Buy1 reversal default, mixed legacy)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from load_buy1_table import (
    compute_buy1_stats,
    load_buy1_trade_table,
    table_columns_buy1,
)
from log_buy3_backtest import (
    buy3_config_from_yaml,
    compute_buy3_backtest_stats,
    load_buy3_backtest_from_logs,
)
from load_trading_table import (
    compute_stats,
    load_market_slug_table,
    load_mixed_slug_table,
    table_columns_for_epoch,
    table_columns_mixed,
)
ROOT = Path(__file__).resolve().parent.parent
DEFAULT_JSONL = ROOT / "exports" / "trading_process.jsonl"

DEFAULT_PORT = 8811
DEFAULT_PORTS = {"5m": 8811, "15m": 8899, "buy3": 8822}

_BUY3_ROWS_CACHE: list[dict] | None = None
_BUY3_SCAN_CACHE: dict[str, Any] | None = None
_BUY3_CACHE_KEY: tuple[str, ...] | None = None

HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='6' fill='%231a2332'/%3E%3Ctext x='16' y='22' text-anchor='middle' font-size='16' fill='%2360a5fa'%3EB%3C/text%3E%3C/svg%3E" />
  <title>__TITLE__</title>
  <style>
    :root {
      --bg: #0f1419;
      --panel: #1a2332;
      --border: #2d3a4f;
      --text: #e7ecf3;
      --muted: #8b9cb3;
      --yes: #3dd68c;
      --no: #f87171;
      --accent: #60a5fa;
      --row-5m: rgba(96, 165, 250, 0.10);
      --row-15m: rgba(167, 139, 250, 0.12);
      --row-5m-hover: rgba(96, 165, 250, 0.18);
      --row-15m-hover: rgba(167, 139, 250, 0.20);
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 12px;
      background: var(--bg);
      color: var(--text);
    }
    header {
      padding: 16px 20px;
      background: var(--panel);
      border-bottom: 1px solid var(--border);
      display: flex;
      flex-wrap: wrap;
      gap: 12px 24px;
      align-items: center;
      justify-content: space-between;
    }
    h1 { margin: 0; font-size: 16px; font-weight: 600; }
    .meta { color: var(--muted); font-size: 11px; }
    .stats { display: flex; gap: 16px; flex-wrap: wrap; }
    .stat b { color: var(--accent); }
    .wrap {
      padding: 12px 16px 24px;
      overflow: auto;
      max-height: calc(100vh - 72px);
    }
    table {
      border-collapse: collapse;
      width: max-content;
      min-width: 100%;
      background: var(--panel);
      border: 1px solid var(--border);
    }
    th, td {
      border: 1px solid var(--border);
      padding: 6px 8px;
      white-space: nowrap;
      text-align: right;
    }
    th {
      position: sticky;
      top: 0;
      background: #243044;
      color: var(--muted);
      font-weight: 600;
      cursor: pointer;
      user-select: none;
      z-index: 1;
    }
    th:hover { color: var(--text); }
    td.text, th.text { text-align: left; }
    tr.row-5m td { background: var(--row-5m); }
    tr.row-15m td { background: var(--row-15m); }
    tr.row-5m:hover td { background: var(--row-5m-hover); }
    tr.row-15m:hover td { background: var(--row-15m-hover); }
    .yes { color: var(--yes); font-weight: 600; }
    .no { color: var(--no); font-weight: 600; }
    .dim { color: var(--muted); }
    .slug { max-width: 260px; overflow: hidden; text-overflow: ellipsis; }
    .badge {
      display: inline-block;
      padding: 2px 8px;
      border-radius: 4px;
      font-size: 11px;
      font-weight: 600;
    }
    .badge-5m {
      background: rgba(96, 165, 250, 0.15);
      color: #93c5fd;
    }
    .badge-15m {
      background: rgba(167, 139, 250, 0.15);
      color: #c4b5fd;
    }
    .badge-mixed {
      background: rgba(96, 165, 250, 0.15);
      color: var(--accent);
    }
    .legend {
      display: inline-flex;
      gap: 10px;
      align-items: center;
      margin-left: 8px;
    }
    .legend span {
      display: inline-flex;
      align-items: center;
      gap: 4px;
    }
    .swatch {
      width: 10px;
      height: 10px;
      border-radius: 2px;
      display: inline-block;
    }
    .swatch-5m { background: var(--row-5m); border: 1px solid #60a5fa; }
    .swatch-15m { background: var(--row-15m); border: 1px solid #a78bfa; }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>__TITLE__</h1>
      <div class="meta">__SUBTITLE__</div>
    </div>
    <div class="stats">
      <span class="stat">Trades: <b id="row-count">0</b></span>
      <span class="stat" id="stats-slugs" style="display:none">Slugs: <b id="slug-count">0</b></span>
      <span class="stat" id="stats-ticks" style="display:none">Last-5s ticks: <b id="last5-ticks">0</b></span>
      <span class="stat" id="stats-live">Live: <b id="live-count">0</b></span>
      <span class="stat">Backtest: <b id="backtest-count">0</b></span>
      <span class="stat">Resolved: <b id="resolved-count">0</b></span>
      <span class="stat">Target win: <b id="target-win-count">0</b></span>
      <span class="stat">PnL: <b id="total-pnl">—</b></span>
      <span class="stat" id="stats-extra-5m" style="display:none">5m: <b id="count-5m">0</b></span>
      <span class="stat" id="stats-extra-15m" style="display:none">15m: <b id="count-15m">0</b></span>
      <span class="stat" id="stats-extra-yes" style="display:none">YES: <b id="yes-count">0</b></span>
      <span class="stat" id="stats-extra-no" style="display:none">NO: <b id="no-count">0</b></span>
      <span class="stat">Updated: <b id="updated">—</b></span>
      <span class="meta" id="status">Loading…</span>
    </div>
  </header>
  <div class="wrap">
    <table id="data-table">
      <thead><tr id="header-row"></tr></thead>
      <tbody id="body"></tbody>
    </table>
  </div>
  <script>
    const COLUMNS = __COLUMNS_JSON__;
    const MIXED_MODE = __MIXED_MODE__;
    const BUY1_MODE = __BUY1_MODE__;
    const BUY3_MODE = __BUY3_MODE__;
    const TEXT_COLS = new Set(["slug", "kind", "b1_t_m_s", "b1_target", "result", "target", "win_outcome", "log_file"]);
    let sortCol = null;
    let sortAsc = false;
    let rows = [];

    function fmt(val, col) {
      if (val === null || val === undefined || val === "") return "—";
      if (col === "ts_utc" && typeof val === "string") return val.replace("T", " ").replace("Z", "");
      if (typeof val === "number") {
        if (Number.isInteger(val)) return String(val);
        return val.toFixed(Math.abs(val) >= 100 ? 2 : 4);
      }
      return String(val);
    }

    function cellClass(col, val) {
      if (col === "win_outcome" || col === "target") {
        if (val === "YES") return "yes";
        if (val === "NO") return "no";
      }
      if (col === "b1_target") {
        if (val === "yes") return "yes";
        if (val === "no") return "no";
      }
      if (col === "result") {
        if (val === "win") return "yes";
        if (val === "loss") return "no";
      }
      if (col === "pnl" && typeof val === "number") {
        if (val > 0) return "yes";
        if (val < 0) return "no";
      }
      return "";
    }

    function rowClass(row) {
      if (BUY3_MODE) return "row-15m";
      if (BUY1_MODE) {
        return row.source === "live" ? "row-5m" : "row-15m";
      }
      if (row.epoch === "5m") return "row-5m";
      if (row.epoch === "15m") return "row-15m";
      return "";
    }

    function renderHeader() {
      const tr = document.getElementById("header-row");
      tr.innerHTML = COLUMNS.map(c => {
        const arrow = sortCol === c ? (sortAsc ? " ▲" : " ▼") : "";
        const cls = TEXT_COLS.has(c) ? "text" : "";
        return `<th class="${cls}" data-col="${c}">${c}${arrow}</th>`;
      }).join("");
      tr.querySelectorAll("th").forEach(th => {
        th.onclick = () => {
          const c = th.dataset.col;
          if (sortCol === c) sortAsc = !sortAsc;
          else { sortCol = c; sortAsc = true; }
          renderBody();
          renderHeader();
        };
      });
    }

    function cmp(a, b, col) {
      const va = a[col], vb = b[col];
      if (va == null && vb == null) return 0;
      if (va == null) return 1;
      if (vb == null) return -1;
      if (typeof va === "number" && typeof vb === "number") return va - vb;
      return String(va).localeCompare(String(vb));
    }

    function renderBody() {
      let sorted = rows;
      if (sortCol) {
        sorted = [...rows].sort((a, b) => {
          const d = cmp(a, b, sortCol);
          return sortAsc ? d : -d;
        });
      }
      const tbody = document.getElementById("body");
      tbody.innerHTML = sorted.map(row => {
        const trCls = rowClass(row);
        return `<tr class="${trCls}">` + COLUMNS.map(col => {
          const val = row[col];
          const cls = [TEXT_COLS.has(col) ? "text" : "", cellClass(col, val)];
          if (col === "slug") cls.push("slug");
          return `<td class="${cls.filter(Boolean).join(" ")}">${fmt(val, col)}</td>`;
        }).join("") + "</tr>";
      }).join("");
    }

    function updateStats(meta) {
      document.getElementById("row-count").textContent = meta.row_count ?? 0;
      if (BUY3_MODE) {
        document.getElementById("stats-slugs").style.display = "";
        document.getElementById("stats-ticks").style.display = "";
        document.getElementById("stats-live").style.display = "none";
        document.getElementById("slug-count").textContent =
          `${meta.slugs_with_ticks ?? 0}/${meta.slugs_total ?? 0}`;
        document.getElementById("last5-ticks").textContent = meta.last5_ticks ?? 0;
        document.getElementById("backtest-count").textContent = meta.backtest_count ?? 0;
        document.getElementById("target-win-count").textContent = meta.target_win_rate != null
          ? `${meta.target_win_count ?? 0} (${(meta.target_win_rate * 100).toFixed(1)}%)`
          : (meta.target_win_count ?? 0);
        document.getElementById("total-pnl").textContent = meta.total_pnl != null
          ? meta.total_pnl.toFixed(4)
          : "—";
      } else if (BUY1_MODE) {
        document.getElementById("stats-slugs").style.display = "none";
        document.getElementById("stats-ticks").style.display = "none";
        document.getElementById("stats-live").style.display = "";
        document.getElementById("live-count").textContent = meta.live_count ?? 0;
        document.getElementById("backtest-count").textContent = meta.backtest_count ?? 0;
        document.getElementById("target-win-count").textContent = meta.target_win_rate != null
          ? `${meta.target_win_count ?? 0} (${(meta.target_win_rate * 100).toFixed(1)}%)`
          : (meta.target_win_count ?? 0);
        document.getElementById("total-pnl").textContent = meta.total_pnl != null
          ? meta.total_pnl.toFixed(4)
          : "—";
      } else {
        document.getElementById("count-5m").textContent = meta.count_5m ?? 0;
        document.getElementById("count-15m").textContent = meta.count_15m ?? 0;
        document.getElementById("yes-count").textContent = meta.yes_count ?? 0;
        document.getElementById("no-count").textContent = meta.no_count ?? 0;
        ["stats-extra-5m", "stats-extra-15m", "stats-extra-yes", "stats-extra-no"].forEach(id => {
          const el = document.getElementById(id);
          if (el) el.style.display = "";
        });
      }
      document.getElementById("resolved-count").textContent = meta.resolved_count ?? 0;
      document.getElementById("updated").textContent = meta.updated ?? "—";
    }

    async function refresh() {
      const status = document.getElementById("status");
      try {
        const res = await fetch("/api/rows?" + Date.now());
        if (!res.ok) throw new Error("HTTP " + res.status);
        const data = await res.json();
        rows = data.rows || [];
        updateStats(data.meta || {});
        renderBody();
        status.textContent = BUY3_MODE
          ? "Buy3 log backtest · auto-refresh 5s"
          : (BUY1_MODE
          ? "Buy1 live + backtest · auto-refresh 5s"
          : (MIXED_MODE
            ? "Block order: 15m → 5m×3 · auto-refresh 5s"
            : "Auto-refresh 5s");
      } catch (e) {
        status.textContent = "Error: " + e.message;
      }
    }

    renderHeader();
    refresh();
    setInterval(refresh, 5000);
  </script>
</body>
</html>
"""


def _subtitle_for_mode(mode: str, *, buy3_config_line: str = "") -> str:
    if mode == "buy3":
        cfg = f" · {buy3_config_line}" if buy3_config_line else ""
        return (
            '<span class="badge badge-15m">ETH 5m Buy3 log backtest</span>'
            f'{cfg}'
            ' <span class="legend">'
            '<span><i class="swatch swatch-15m"></i>backtest</span>'
            '</span>'
        )
    if mode == "buy1":
        return (
            '<span class="badge badge-5m">BTC 5m Buy1 reversal</span>'
            ' · live JSONL + backtest replay'
            ' <span class="legend">'
            '<span><i class="swatch swatch-5m"></i>live</span>'
            '<span><i class="swatch swatch-15m"></i>backtest</span>'
            '</span>'
        )
    if mode == "mixed":
        return (
            '<span class="badge badge-mixed">5m + 15m mixed</span>'
            ' · slug last tick + win outcome · live JSONL'
            ' <span class="legend">'
            '<span><i class="swatch swatch-15m"></i>15m</span>'
            '<span><i class="swatch swatch-5m"></i>5m</span>'
            '</span>'
        )
    return (
        f'<span class="badge badge-{mode}">{mode}</span>'
        ' · slug last tick + win outcome · live JSONL'
    )


def _make_handler_class(
    *,
    jsonl_path: Path,
    logs_dir: Path,
    mode: str,
    log_files: list[Path] | None = None,
    config_path: Path | None = None,
) -> type[BaseHTTPRequestHandler]:
    buy1 = mode == "buy1"
    buy3 = mode == "buy3"
    mixed = mode == "mixed"
    if buy3:
        columns = (*table_columns_buy1(), "log_file")
        title = "ETH Buy3 backtest dashboard"
        buy3_cfg = buy3_config_from_yaml(config_path or ROOT / "config" / "default.yaml")
        buy3_config_line = (
            f"t≤{buy3_cfg.t_minus_max_s:g}s |sms|<{buy3_cfg.spot_abs_max:g} "
            f"rise={buy3_cfg.rising_ask_ticks} spread<{buy3_cfg.max_spread:g} "
            f"px={buy3_cfg.limit_price:.2f}"
        )
    elif buy1:
        columns = table_columns_buy1()
        title = "BTC Buy1 reversal dashboard"
        buy3_config_line = ""
    elif mixed:
        columns = table_columns_mixed()
        title = "BTC mixed market dashboard"
        buy3_config_line = ""
    else:
        columns = table_columns_for_epoch(mode)
        title = f"BTC {mode} market dashboard"
        buy3_config_line = ""
    html_page = (
        HTML_PAGE.replace("__TITLE__", title)
        .replace("__SUBTITLE__", _subtitle_for_mode(mode, buy3_config_line=buy3_config_line if buy3 else ""))
        .replace("__COLUMNS_JSON__", json.dumps(list(columns)))
        .replace("__MIXED_MODE__", "true" if mixed else "false")
        .replace("__BUY1_MODE__", "true" if buy1 else "false")
        .replace("__BUY3_MODE__", "true" if buy3 else "false")
    )

    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            sys.stderr.write("%s [%s] - %s\n" % (self.address_string(), mode, fmt % args))

        def _send_json(self, payload: object, status: int = 200) -> None:
            body = json.dumps(payload, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, html: str) -> None:
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _load_rows(self) -> list[dict]:
            global _BUY3_ROWS_CACHE, _BUY3_SCAN_CACHE, _BUY3_CACHE_KEY
            if mode == "buy3":
                paths = log_files or sorted(logs_dir.glob("polybot5m_*.log"))
                cache_key = tuple(str(p) for p in paths)
                if _BUY3_ROWS_CACHE is not None and _BUY3_CACHE_KEY == cache_key:
                    return _BUY3_ROWS_CACHE
                rows, scan = load_buy3_backtest_from_logs(
                    paths,
                    config_path=config_path or ROOT / "config" / "default.yaml",
                )
                _BUY3_SCAN_CACHE = scan
                _BUY3_ROWS_CACHE = rows
                _BUY3_CACHE_KEY = cache_key
                return rows
            if mode == "buy1":
                return load_buy1_trade_table(jsonl_path, logs_dir=logs_dir)
            if mixed:
                return load_mixed_slug_table(jsonl_path, logs_dir=logs_dir)
            return load_market_slug_table(jsonl_path, epoch=mode, logs_dir=logs_dir)

        def _compute_stats(self, rows: list[dict]) -> dict:
            if mode == "buy3":
                return compute_buy3_backtest_stats(rows, scan=_BUY3_SCAN_CACHE)
            if mode == "buy1":
                return compute_buy1_stats(rows)
            return compute_stats(rows)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                self._send_html(html_page)
                return

            if parsed.path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return

            if parsed.path == "/api/rows":
                rows = self._load_rows()
                stats = self._compute_stats(rows)
                mtime = ""
                if jsonl_path.is_file():
                    mtime = (
                        datetime.fromtimestamp(jsonl_path.stat().st_mtime, tz=UTC)
                        .isoformat()
                        .replace("+00:00", "Z")
                    )
                self._send_json(
                    {
                        "rows": rows,
                        "meta": {
                            "jsonl_path": str(jsonl_path),
                            "mode": mode,
                            "updated": mtime,
                            **stats,
                        },
                    }
                )
                return

            self.send_error(404)

        def do_HEAD(self) -> None:
            self.do_GET()

    return DashboardHandler


def _serve(
    *,
    host: str,
    port: int,
    jsonl_path: Path,
    logs_dir: Path,
    mode: str,
    log_files: list[Path] | None = None,
    config_path: Path | None = None,
) -> None:
    handler = _make_handler_class(
        jsonl_path=jsonl_path,
        logs_dir=logs_dir,
        mode=mode,
        log_files=log_files,
        config_path=config_path,
    )
    server = ThreadingHTTPServer((host, port), handler)
    label = "mixed" if mode == "mixed" else mode
    print(f"  {label} dashboard: http://{host}:{port}/")
    try:
        server.serve_forever()
    finally:
        server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BTC dashboard (Buy1 reversal default, mixed legacy)")
    parser.add_argument(
        "--jsonl",
        type=Path,
        default=Path(os.environ.get("POLYBOT5M_JSONL", DEFAULT_JSONL)),
        help="Path to trading_process.jsonl",
    )
    parser.add_argument(
        "--logs",
        type=Path,
        default=ROOT / "logs",
        help="Directory with polybot5m_*.log files for last-tick backfill",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Dashboard port (mixed mode)")
    parser.add_argument("--port-5m", type=int, default=DEFAULT_PORTS["5m"], help="5m dashboard port (legacy both mode)")
    parser.add_argument("--port-15m", type=int, default=DEFAULT_PORTS["15m"], help="15m dashboard port (legacy both mode)")
    parser.add_argument(
        "--log-files",
        type=Path,
        nargs="*",
        default=None,
        help="Explicit polybot5m_*.log files for buy3 backtest (default: all under --logs)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=ROOT / "config" / "default.yaml",
        help="YAML config for buy3_* params (buy3 mode)",
    )
    parser.add_argument(
        "--epoch",
        choices=("buy1", "buy3", "mixed", "5m", "15m", "both"),
        default="buy1",
        help="Dashboard mode (default: buy1 trade table)",
    )
    args = parser.parse_args(argv)

    jsonl_path = args.jsonl.expanduser().resolve()
    logs_dir = args.logs.expanduser().resolve()
    if not jsonl_path.is_file() and DEFAULT_JSONL.is_file():
        jsonl_path = DEFAULT_JSONL.resolve()

    print(f"JSONL: {jsonl_path}")
    print(f"Logs:  {logs_dir}")
    threads: list[threading.Thread] = []

    log_files = None
    if args.log_files:
        log_files = [p.expanduser().resolve() for p in args.log_files]
    config_path = args.config.expanduser().resolve()

    if args.epoch == "buy3":
        buy3_port = args.port if args.port != DEFAULT_PORT else DEFAULT_PORTS["buy3"]
        if log_files:
            print("Buy3 log files:")
            for p in log_files:
                print(f"  {p}")
            print("Preloading buy3 backtest (first load may take ~10s)...")
            global _BUY3_ROWS_CACHE, _BUY3_SCAN_CACHE, _BUY3_CACHE_KEY
            _BUY3_ROWS_CACHE, _BUY3_SCAN_CACHE = load_buy3_backtest_from_logs(
                log_files,
                config_path=config_path,
            )
            _BUY3_CACHE_KEY = tuple(str(p) for p in log_files)
            print(
                f"  Preloaded {len(_BUY3_ROWS_CACHE or [])} trades · "
                f"{(_BUY3_SCAN_CACHE or {}).get('slugs_with_ticks', 0)} slugs · "
                f"{(_BUY3_SCAN_CACHE or {}).get('last5_ticks', 0)} last-5s ticks"
            )
        t = threading.Thread(
            target=_serve,
            kwargs={
                "host": args.host,
                "port": buy3_port,
                "jsonl_path": jsonl_path,
                "logs_dir": logs_dir,
                "mode": "buy3",
                "log_files": log_files,
                "config_path": config_path,
            },
            name="dashboard-buy3",
            daemon=True,
        )
        t.start()
        threads.append(t)
    elif args.epoch == "buy1":
        t = threading.Thread(
            target=_serve,
            kwargs={
                "host": args.host,
                "port": args.port,
                "jsonl_path": jsonl_path,
                "logs_dir": logs_dir,
                "mode": "buy1",
            },
            name="dashboard-buy1",
            daemon=True,
        )
        t.start()
        threads.append(t)
    elif args.epoch == "mixed":
        t = threading.Thread(
            target=_serve,
            kwargs={
                "host": args.host,
                "port": args.port,
                "jsonl_path": jsonl_path,
                "logs_dir": logs_dir,
                "mode": "mixed",
            },
            name="dashboard-mixed",
            daemon=True,
        )
        t.start()
        threads.append(t)
    elif args.epoch == "both":
        for ep, port in (("5m", args.port_5m), ("15m", args.port_15m)):
            t = threading.Thread(
                target=_serve,
                kwargs={
                    "host": args.host,
                    "port": port,
                    "jsonl_path": jsonl_path,
                    "logs_dir": logs_dir,
                    "mode": ep,
                },
                name=f"dashboard-{ep}",
                daemon=True,
            )
            t.start()
            threads.append(t)
    else:
        t = threading.Thread(
            target=_serve,
            kwargs={
                "host": args.host,
                "port": args.port,
                "jsonl_path": jsonl_path,
                "logs_dir": logs_dir,
                "mode": args.epoch,
            },
            name=f"dashboard-{args.epoch}",
            daemon=True,
        )
        t.start()
        threads.append(t)

    if not threads:
        print("No dashboards started.", file=sys.stderr)
        return 1

    try:
        for t in threads:
            t.join()
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
