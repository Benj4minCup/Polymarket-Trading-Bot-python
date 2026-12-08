"""Shared HTML/CSS/JS for buy1 backtest and paper dashboards."""

from __future__ import annotations


def dashboard_css(*, paper: bool = False) -> str:
    pending = """
      --pending: #f59e0b;
    """ if paper else ""
    pending_rules = """
    .stat.pending strong { color: var(--pending); }
    tr.row-pending td { opacity: 0.85; }
    .pnl-pending { color: var(--pending); font-style: italic; }
    """ if paper else ""
    return f"""
    :root {{
      --bg: #0f1419;
      --panel: #1a2332;
      --border: #2d3a4f;
      --text: #e7ecf3;
      --muted: #8b9cb3;
      --win: #22c55e;
      --loss: #ef4444;
      {pending}
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.45;
    }}
    .wrap {{ max-width: 100%; margin: 0 auto; padding: 24px 20px 48px; }}
    h1 {{ margin: 0 0 8px; font-size: 1.5rem; font-weight: 600; }}
    .sub {{ color: var(--muted); margin-bottom: 20px; font-size: 0.92rem; }}
    .stats {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(130px, 1fr));
      gap: 12px;
      margin-bottom: 20px;
    }}
    .stat {{
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 14px 16px;
    }}
    .stat label {{
      display: block;
      color: var(--muted);
      font-size: 0.78rem;
      text-transform: uppercase;
      letter-spacing: 0.04em;
    }}
    .stat strong {{ display: block; margin-top: 4px; font-size: 1.25rem; }}
    .stat.win strong {{ color: var(--win); }}
    .stat.loss strong {{ color: var(--loss); }}
    {pending_rules}
    .table-hint {{ color: var(--muted); font-size: 0.8rem; margin: 0 0 8px; }}
    .table-wrap {{
      overflow-x: auto;
      border: 1px solid var(--border);
      border-radius: 10px;
      background: var(--panel);
    }}
    table {{
      width: max-content;
      min-width: 100%;
      border-collapse: separate;
      border-spacing: 0;
      font-size: 0.86rem;
    }}
    th, td {{
      padding: 10px 12px;
      border-bottom: 1px solid var(--border);
      text-align: left;
      white-space: nowrap;
      background: var(--panel);
    }}
    th.slug, td.slug {{ max-width: 160px; overflow: hidden; text-overflow: ellipsis; }}
    th.time-col, td.time-col {{ max-width: 170px; overflow: hidden; text-overflow: ellipsis; }}
    th.sticky-right, td.sticky-right {{
      position: sticky;
      z-index: 2;
      box-shadow: -4px 0 8px rgba(0, 0, 0, 0.25);
    }}
    th.sticky-right-3, td.sticky-right-3 {{ right: 0; min-width: 4.5rem; }}
    th.sticky-right-2, td.sticky-right-2 {{ right: 4.5rem; min-width: 5.5rem; }}
    th.sticky-right-1, td.sticky-right-1 {{ right: 10rem; min-width: 5.5rem; }}
    tr:hover td.sticky-right {{ background: #1e2a3d; }}
    th {{
      position: sticky;
      top: 0;
      z-index: 3;
      background: #243044;
      color: var(--muted);
      font-weight: 600;
      font-size: 0.75rem;
      text-transform: uppercase;
    }}
    th.sticky-right {{ background: #243044; z-index: 4; }}
    tr:hover td {{ background: rgba(59, 130, 246, 0.06); }}
    .pnl-pos {{ color: var(--win); font-weight: 600; }}
    .pnl-neg {{ color: var(--loss); font-weight: 600; }}
    .side-yes {{ color: #60a5fa; }}
    .side-no {{ color: #f472b6; }}
    .win-yes {{ color: #60a5fa; }}
    .win-no {{ color: var(--text); }}
    .err {{ color: var(--loss); padding: 16px; }}
    """


def dashboard_table_html() -> str:
    return """
    <p class="table-hint">Scroll horizontally — win tokens and PNL pinned on the right.</p>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>No</th>
            <th class="slug">btc slug</th>
            <th class="slug">eth slug</th>
            <th class="time-col">time</th>
            <th class="time-col">buy time</th>
            <th>side</th>
            <th>btc best_ask</th>
            <th>eth best_ask</th>
            <th>btc shares</th>
            <th>eth shares</th>
            <th>fee</th>
            <th class="sticky-right sticky-right-1">btc win token</th>
            <th class="sticky-right sticky-right-2">eth win token</th>
            <th class="sticky-right sticky-right-3">PNL</th>
          </tr>
        </thead>
        <tbody id="rows"></tbody>
      </table>
    </div>
    """


def fmt_helpers_js(*, paper: bool = False) -> str:
    pending_pnl = """
    function fmtPnl(v, status) {
      if (v === null || v === undefined || status === 'pending') {
        return '<span class="pnl-pending">pending</span>';
      }
      const n = Number(v);
      const cls = n > 0 ? 'pnl-pos' : (n < 0 ? 'pnl-neg' : '');
      return `<span class="${cls}">${n.toFixed(2)}</span>`;
    }
    """ if paper else """
    function fmtPnl(v) {
      const n = Number(v);
      const cls = n > 0 ? 'pnl-pos' : (n < 0 ? 'pnl-neg' : '');
      return `<span class="${cls}">${n.toFixed(2)}</span>`;
    }
    """
    return f"""
    {pending_pnl}
    function fmtSide(s) {{
      const u = String(s || '').toUpperCase();
      const cls = u === 'YES' ? 'side-yes' : 'side-no';
      return `<span class="${{cls}}">${{u}}</span>`;
    }}
    function fmtWinToken(s) {{
      const u = String(s || '').toUpperCase();
      if (u !== 'YES' && u !== 'NO') return s || '—';
      const cls = u === 'YES' ? 'win-yes' : 'win-no';
      return `<span class="${{cls}}">${{u}}</span>`;
    }}
    function buildConfigMeta(c, extra) {{
      let meta = extra;
      meta += ` · window ${{c.trigger_time_start_sec}}s→${{c.trigger_time_end_sec}}s · ` +
        `btc ask ${{c.btc_ask_min}}–${{c.btc_ask_max}} · eth ask ${{c.eth_ask_min}}–${{c.eth_ask_max}} · ` +
        `cycles ${{c.monitoring_cycles}} · shares ${{c.shares}} · limit ${{c.limit_price}} ${{c.order_type}}`;
      if (c.sms_filters_enabled) {{
        meta += ` · SMS ON · YES btc≥${{c.yes_spot_minus_strike_btc_min}} max≥${{c.yes_max_spot_minus_strike_btc_min}} avg≥${{c.yes_averge_spot_minus_btc_min}} |eth|≤${{c.yes_abs_spot_minus_strike_eth_max}}`;
        meta += ` · NO btc≤${{c.no_spot_minus_strike_btc_max}} min≤${{c.no_min_spot_minus_strike_btc_max}} avg≤${{c.no_averge_spot_minus_btc_max}} |eth|≤${{c.no_abs_spot_minus_strike_eth_max}}`;
      }} else {{
        meta += ' · SMS filters off';
      }}
      if (c.sleep_enabled && c.sleep_schedule) {{
        const z = (n) => String(n ?? 0).padStart(2, '0');
        const days = [['Mo','monday'],['Tu','tuesday'],['We','wednesday'],['Th','thursday'],['Fr','friday'],['Sa','saturday'],['Su','sunday']];
        const parts = days.map(([lbl, key]) => {{
          const w = c.sleep_schedule[key];
          if (!w) return '';
          const endLbl = w.end_day_offset === 2 ? '+2d' : (w.end_day_offset === 1 ? 'next' : `+${{w.end_day_offset}}d`);
          return `${{lbl}} ${{z(w.start_hour)}}:${{z(w.start_min)}}→${{endLbl}} ${{z(w.end_hour)}}:${{z(w.end_min)}}`;
        }}).filter(Boolean);
        if (parts.length) meta += ` · SLEEP ${{parts.join('; ')}} UTC`;
      }}
      return meta;
    }}
    function renderTradeRow(t, paper) {{
      const pendingCls = paper && t.status === 'pending' ? 'row-pending' : '';
      const pnl = paper ? fmtPnl(t.pnl, t.status) : fmtPnl(t.pnl);
      return `
        <tr class="${{pendingCls}}">
          <td>${{t.no}}</td>
          <td class="slug" title="${{t.btc_slug}}">${{t.btc_slug}}</td>
          <td class="slug" title="${{t.eth_slug}}">${{t.eth_slug}}</td>
          <td class="time-col" title="${{t.time}}">${{t.time}}</td>
          <td class="time-col" title="${{t.buy_time}}">${{t.buy_time}}</td>
          <td>${{fmtSide(t.side)}}</td>
          <td>${{Number(t.btc_best_ask).toFixed(4)}}</td>
          <td>${{Number(t.eth_best_ask).toFixed(4)}}</td>
          <td>${{t.btc_shares}}</td>
          <td>${{t.eth_shares}}</td>
          <td>${{Number(t.fee_usdc || 0).toFixed(5)}}</td>
          <td class="sticky-right sticky-right-1">${{fmtWinToken(t.btc_win_token)}}</td>
          <td class="sticky-right sticky-right-2">${{fmtWinToken(t.eth_win_token)}}</td>
          <td class="sticky-right sticky-right-3">${{pnl}}</td>
        </tr>`;
    }}
    """
