"""Live paper trading dashboard for buy1 (auto-refresh)."""

from __future__ import annotations

from polybot5m.backtest.buy1_dashboard_shared import (
    dashboard_css,
    dashboard_table_html,
    fmt_helpers_js,
)


def render_paper_dashboard_html(*, title: str = "Buy1 Paper Trading Dashboard") -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{title}</title>
  <style>
{dashboard_css(paper=True)}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>{title}</h1>
    <p class="sub" id="meta">Loading…</p>
    <div class="stats">
      <div class="stat win"><label>Win rate</label><strong id="win-rate">—</strong></div>
      <div class="stat"><label>Trades</label><strong id="trade-count">—</strong></div>
      <div class="stat win"><label>Wins</label><strong id="win-count">—</strong></div>
      <div class="stat"><label>Total PNL</label><strong id="total-pnl">—</strong></div>
      <div class="stat"><label>Epochs parsed</label><strong id="epochs">—</strong></div>
    </div>
    {dashboard_table_html()}
  </div>
  <script>
{fmt_helpers_js(paper=True)}
    function setColVisible(idx, visible) {{
      document
        .querySelectorAll(`table tr > *:nth-child(${{idx}})`)
        .forEach(el => {{ el.style.display = visible ? '' : 'none'; }});
    }}
    // Column order: 1 No, 2 btc slug, 3 eth slug, 4 time, 5 buy time, 6 side,
    // 7 btc ask, 8 eth ask, 9 btc shares, 10 eth shares,
    // 11 btc win token, 12 eth win token, 13 PNL.
    function applyLegVisibility(legs) {{
      const btcOn = !legs || legs.btc !== false;
      const ethOn = !legs || legs.eth !== false;
      [2, 7, 9, 11].forEach(i => setColVisible(i, btcOn));
      [3, 8, 10, 12].forEach(i => setColVisible(i, ethOn));
      // Keep the right-pinned win-token flush against PNL when a leg is hidden.
      document.querySelectorAll('table tr > *:nth-child(11)').forEach(el => {{
        el.classList.remove('sticky-right-1', 'sticky-right-2');
        el.classList.add(ethOn ? 'sticky-right-1' : 'sticky-right-2');
      }});
    }}
    async function load() {{
      try {{
        const res = await fetch('/api/results?_=' + Date.now());
        const data = await res.json();
        document.getElementById('win-rate').textContent = `${{data.win_rate_pct}}%`;
        document.getElementById('trade-count').textContent = data.trade_count;
        document.getElementById('win-count').textContent = data.win_count;
        const epochs = data.epochs_parsed ?? data.run_cycles ?? 0;
        document.getElementById('epochs').textContent = epochs;
        const pnl = Number(data.total_pnl);
        const pnlEl = document.getElementById('total-pnl');
        pnlEl.textContent = pnl.toFixed(2);
        pnlEl.parentElement.classList.remove('win', 'loss');
        pnlEl.parentElement.classList.add(pnl >= 0 ? 'win' : 'loss');
        const c = data.config || {{}};
        const sleepOff = data.ignore_sleep || !c.sleep_enabled;
        const cfgForMeta = sleepOff ? {{ ...c, sleep_enabled: false }} : c;
        let meta = buildConfigMeta(
          cfgForMeta,
          `JSONL: ${{data.jsonl_path}} · logs: ${{data.log_files}} · epochs: ${{epochs}}`
        );
        if (data.since_utc) {{
          meta += ` · since ${{data.since_utc}}`;
        }}
        if (sleepOff) {{
          meta += ' · SLEEP OFF';
        }}
        if (data.pending_count) {{
          meta += ` · pending: ${{data.pending_count}}`;
        }}
        const legs = data.legs || {{ btc: c.btc_buy_enable, eth: c.eth_buy_enable }};
        const sides = data.buy_sides || {{ yes: c.yes_buy_enable, no: c.no_buy_enable }};
        const legsTxt =
          [legs.btc ? 'BTC' : null, legs.eth ? 'ETH' : null].filter(Boolean).join('+') || 'none';
        const sideTxt =
          [sides.yes ? 'YES' : null, sides.no ? 'NO' : null].filter(Boolean).join('/') || 'none';
        meta += ` · legs: ${{legsTxt}} · buy side: ${{sideTxt}} · executed orders only`;
        document.getElementById('meta').textContent = meta;
        document.getElementById('rows').innerHTML = (data.trades || [])
          .map(t => renderTradeRow(t, true))
          .join('');
        applyLegVisibility(legs);
      }} catch (e) {{
        document.getElementById('meta').innerHTML = `<span class="err">Failed to load: ${{e}}</span>`;
      }}
    }}
    load();
    setInterval(load, 3000);
  </script>
</body>
</html>
"""
