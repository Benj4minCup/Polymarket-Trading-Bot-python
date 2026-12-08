"""HTML dashboard for hug buy1 history backtest results."""

from __future__ import annotations

from polybot5m.backtest.buy1_dashboard_shared import (
    dashboard_css,
    dashboard_table_html,
    fmt_helpers_js,
)


def render_dashboard_html() -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Buy1 Backtest Dashboard</title>
  <style>
{dashboard_css()}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>Buy1 Backtest Dashboard</h1>
    <p class="sub" id="meta">Loading…</p>
    <div class="stats">
      <div class="stat win"><label>Win rate</label><strong id="win-rate">—</strong></div>
      <div class="stat"><label>Trades</label><strong id="trade-count">—</strong></div>
      <div class="stat win"><label>Wins</label><strong id="win-count">—</strong></div>
      <div class="stat"><label>Total PNL (net)</label><strong id="total-pnl">—</strong></div>
      <div class="stat"><label>Gross PNL</label><strong id="total-pnl-gross">—</strong></div>
      <div class="stat"><label>Total fees</label><strong id="total-fees">—</strong></div>
      <div class="stat"><label>Epochs parsed</label><strong id="epochs">—</strong></div>
    </div>
    {dashboard_table_html()}
  </div>
  <script>
{fmt_helpers_js()}
    async function load() {{
      try {{
        const res = await fetch('/api/results?_=' + Date.now());
        const data = await res.json();
        document.getElementById('win-rate').textContent = `${{data.win_rate_pct}}%`;
        document.getElementById('trade-count').textContent = data.trade_count;
        document.getElementById('win-count').textContent = data.win_count;
        const pnl = Number(data.total_pnl);
        const pnlEl = document.getElementById('total-pnl');
        pnlEl.textContent = pnl.toFixed(2);
        pnlEl.parentElement.classList.remove('win', 'loss');
        pnlEl.parentElement.classList.add(pnl >= 0 ? 'win' : 'loss');
        const gross = Number(data.total_pnl_gross || 0);
        const grossEl = document.getElementById('total-pnl-gross');
        grossEl.textContent = gross.toFixed(2);
        grossEl.parentElement.classList.remove('win', 'loss');
        grossEl.parentElement.classList.add(gross >= 0 ? 'win' : 'loss');
        document.getElementById('total-fees').textContent = Number(data.total_fees_usdc || 0).toFixed(2);
        document.getElementById('epochs').textContent = data.epochs_parsed;
        const c = data.config || {{}};
        const bt = data.backtest || {{}};
        let extra = `History: ${{data.history_dir}} · logs: ${{data.log_files}} · epochs: ${{data.epochs_parsed}}`;
        if (bt.latency_s != null) {{
          extra += ` · latency ${{bt.latency_s}}s · crypto fee rate ${{bt.crypto_taker_fee_rate}} (${{bt.fee_formula || 'C×rate×p×(1-p)'}})`;
        }}
        const meta = buildConfigMeta(c, extra);
        document.getElementById('meta').textContent = meta;
        document.getElementById('rows').innerHTML = (data.trades || [])
          .map(t => renderTradeRow(t, false))
          .join('');
      }} catch (e) {{
        document.getElementById('meta').innerHTML = `<span class="err">Failed to load: ${{e}}</span>`;
      }}
    }}
    load();
  </script>
</body>
</html>
"""
