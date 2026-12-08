#!/usr/bin/env python3
"""Buy1 improvement lab.

Parses the monitor logs once (cached), then:
  1. Reproduces the baseline (current config/default.yaml buy1 section).
  2. Breaks down where the baseline loses money (ask bucket / side / hour).
  3. Sweeps the structural knobs (ask ranges, confirmation cycles, entry
     window) to find configs that beat the baseline on win rate AND PNL.
  4. Tests dynamic position-sizing rules on the best config's trades.
  5. Optionally serves a localhost comparison dashboard.

PNL model matches the live backtest engine: a win pays shares*(1-ask),
a loss costs shares*ask (so high-ask trades are very asymmetric).
"""
from __future__ import annotations

import json
import pickle
import socket
import sys
import webbrowser
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import click

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from polybot5m.backtest.buy1_history import (  # noqa: E402
    _epoch_end_from_slug,
    _infer_eth_winner,
    load_btc_winners_from_jsonl,
    load_eth_winners_from_jsonl,
    load_epochs_from_logs,
)
from polybot5m.config import Buy1Config, load_config  # noqa: E402

WIDE_WINDOW_LO = 0.0
WIDE_WINDOW_HI = 70.0


@dataclass
class RawTick:
    t_minus: float
    btc_yes_ask: float
    btc_no_ask: float
    eth_yes_ask: float
    eth_no_ask: float
    sms_btc: float | None
    sms_avg: float | None
    max_btc: float | None
    min_btc: float | None
    sms_eth: float | None
    # Precomputed once (sleep schedule + buy clock are cfg-independent across the sweep).
    in_sleep: bool = False
    hour: int = 0


@dataclass
class RawEpoch:
    btc_winner: str
    eth_winner: str
    epoch_end: datetime
    ticks: list[RawTick] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Load + cache
# --------------------------------------------------------------------------- #
def _eth_sms(t) -> float | None:
    return t.spot_minus_strike_eth if t.spot_minus_strike_eth is not None else t.eth_sms


def build_raw(history_dir: Path, sleep_cfg: Buy1Config) -> list[RawEpoch]:
    from polybot5m.execution.buy1_sleep import buy1_in_sleep_window

    epochs = load_epochs_from_logs(history_dir)
    jsonl = history_dir / "trading_process.jsonl"
    btc_w = load_btc_winners_from_jsonl(jsonl)
    eth_w = load_eth_winners_from_jsonl(jsonl)
    out: list[RawEpoch] = []
    for rec in epochs.values():
        if rec.btc_slug in btc_w:
            rec.btc_winner = btc_w[rec.btc_slug]
        if rec.eth_slug in eth_w:
            rec.eth_winner = eth_w[rec.eth_slug]
        if rec.eth_winner is None:
            rec.eth_winner = _infer_eth_winner(rec)
        if not rec.btc_winner or not rec.eth_winner:
            continue
        epoch_end = rec.epoch_end or _epoch_end_from_slug(rec.btc_slug)
        if epoch_end is None:
            continue
        ticks: list[RawTick] = []
        for t in rec.ticks:
            if t.t_minus < WIDE_WINDOW_LO or t.t_minus > WIDE_WINDOW_HI:
                continue
            if t.btc_yes_ask <= 0 or t.eth_yes_ask <= 0:
                continue
            buy_dt = epoch_end - timedelta(seconds=t.t_minus)
            ticks.append(
                RawTick(
                    t_minus=t.t_minus,
                    btc_yes_ask=t.btc_yes_ask,
                    btc_no_ask=t.btc_no_ask,
                    eth_yes_ask=t.eth_yes_ask,
                    eth_no_ask=t.eth_no_ask,
                    sms_btc=t.spot_minus_strike_btc,
                    sms_avg=t.averge_spot_minus_btc,
                    max_btc=t.max_spot_minus_strike_btc,
                    min_btc=t.min_spot_minus_strike_btc,
                    sms_eth=_eth_sms(t),
                    in_sleep=buy1_in_sleep_window(sleep_cfg, buy_dt),
                    hour=buy_dt.hour,
                )
            )
        if not ticks:
            continue
        ticks.sort(key=lambda x: -x.t_minus)
        out.append(RawEpoch(rec.btc_winner, rec.eth_winner, epoch_end, ticks))
    return out


CACHE_VERSION = 2


def load_or_build(history_dir: Path, base: Buy1Config, *, refresh: bool) -> list[RawEpoch]:
    cache = ROOT / "exports" / ".buy1_raw_cache.pkl"
    if cache.is_file() and not refresh:
        try:
            with open(cache, "rb") as f:
                data = pickle.load(f)
            if (
                data.get("history_dir") == str(history_dir.resolve())
                and data.get("version") == CACHE_VERSION
            ):
                print(f"Loaded {len(data['epochs'])} epochs from cache", flush=True)
                return data["epochs"]
        except Exception:  # noqa: BLE001
            pass
    print("Parsing logs (first run is slow ~90s)...", flush=True)
    epochs = build_raw(history_dir, base)
    cache.parent.mkdir(parents=True, exist_ok=True)
    with open(cache, "wb") as f:
        pickle.dump(
            {"history_dir": str(history_dir.resolve()), "version": CACHE_VERSION, "epochs": epochs},
            f,
        )
    print(f"Parsed + cached {len(epochs)} epochs", flush=True)
    return epochs


# --------------------------------------------------------------------------- #
# Simulation
# --------------------------------------------------------------------------- #
def _in_range(value: float, lo: float, hi: float) -> bool:
    return value > 0 and lo <= value <= hi


def _detect_side(tk: RawTick, c: Buy1Config) -> str | None:
    yes_btc = _in_range(tk.btc_yes_ask, c.btc_ask_min, c.btc_ask_max)
    no_btc = _in_range(tk.btc_no_ask, c.btc_ask_min, c.btc_ask_max)
    if yes_btc and no_btc:
        return None
    if yes_btc and _in_range(tk.eth_yes_ask, c.eth_ask_min, c.eth_ask_max):
        return "YES"
    if no_btc and _in_range(tk.eth_no_ask, c.eth_ask_min, c.eth_ask_max):
        return "NO"
    return None


def _sms_pass(side: str, tk: RawTick, c: Buy1Config) -> bool:
    if not c.sms_filters_enabled:
        return True
    if tk.sms_btc is None or tk.max_btc is None or tk.min_btc is None or tk.sms_eth is None:
        return False
    if side == "YES":
        if tk.sms_btc < c.yes_spot_minus_strike_btc_min:
            return False
        if tk.max_btc < c.yes_max_spot_minus_strike_btc_min:
            return False
        if tk.sms_avg is None or tk.sms_avg < c.yes_averge_spot_minus_btc_min:
            return False
        return abs(tk.sms_eth) <= c.yes_abs_spot_minus_strike_eth_max
    if side == "NO":
        if tk.sms_btc > c.no_spot_minus_strike_btc_max:
            return False
        if tk.min_btc > c.no_min_spot_minus_strike_btc_max:
            return False
        if tk.sms_avg is None or tk.sms_avg > c.no_averge_spot_minus_btc_max:
            return False
        return abs(tk.sms_eth) <= c.no_abs_spot_minus_strike_eth_max
    return False


@dataclass
class Trade:
    ask: float
    side: str
    win: bool
    pnl: float
    hour: int


def simulate(epochs: list[RawEpoch], c: Buy1Config, side_filter: str | None = None) -> list[Trade]:
    need = max(1, int(c.monitoring_cycles))
    lo, hi = float(c.trigger_time_end_sec), float(c.trigger_time_start_sec)
    shares = float(c.shares)
    sleep_on = bool(c.sleep_enabled)
    trades: list[Trade] = []
    for ep in epochs:
        confirm_cycles = 0
        confirm_outcome = ""
        for tk in ep.ticks:
            if tk.t_minus < lo or tk.t_minus > hi:
                continue
            if sleep_on and tk.in_sleep:
                confirm_cycles = 0
                confirm_outcome = ""
                continue
            outcome = _detect_side(tk, c)
            if outcome is None or (side_filter and outcome != side_filter) \
                    or not _sms_pass(outcome, tk, c):
                confirm_cycles = 0
                confirm_outcome = ""
                continue
            if outcome != confirm_outcome:
                confirm_outcome = outcome
                confirm_cycles = 1
            else:
                confirm_cycles += 1
            if confirm_cycles < need:
                continue
            side = outcome
            ask = tk.btc_yes_ask if side == "YES" else tk.btc_no_ask
            winner = ep.btc_winner
            win = side == winner
            pnl = shares * (1.0 - ask) if win else -shares * ask
            trades.append(Trade(round(ask, 4), side, win, round(pnl, 2), tk.hour))
            break
    return trades


def stats(trades: list[Trade]) -> dict[str, Any]:
    n = len(trades)
    wins = sum(1 for t in trades if t.win)
    pnl = round(sum(t.pnl for t in trades), 2)
    return {
        "trade_count": n,
        "win_count": wins,
        "win_rate_pct": round(100 * wins / n, 2) if n else 0.0,
        "total_pnl": pnl,
        "avg_pnl": round(pnl / n, 2) if n else 0.0,
    }


# --------------------------------------------------------------------------- #
# Loss analysis
# --------------------------------------------------------------------------- #
def loss_analysis(trades: list[Trade]) -> dict[str, Any]:
    buckets = [(0.70, 0.75), (0.75, 0.80), (0.80, 0.85), (0.85, 1.01)]
    by_ask = []
    for lo, hi in buckets:
        sel = [t for t in trades if lo <= t.ask < hi]
        if not sel:
            by_ask.append({"range": f"{lo:.2f}-{hi:.2f}", "n": 0, "wr": 0, "pnl": 0})
            continue
        w = sum(1 for t in sel if t.win)
        by_ask.append(
            {
                "range": f"{lo:.2f}-{hi:.2f}",
                "n": len(sel),
                "wr": round(100 * w / len(sel), 1),
                "pnl": round(sum(t.pnl for t in sel), 2),
            }
        )
    by_side = []
    for s in ("YES", "NO"):
        sel = [t for t in trades if t.side == s]
        if not sel:
            continue
        w = sum(1 for t in sel if t.win)
        by_side.append(
            {"side": s, "n": len(sel), "wr": round(100 * w / len(sel), 1),
             "pnl": round(sum(t.pnl for t in sel), 2)}
        )
    by_hour = []
    for h in range(24):
        sel = [t for t in trades if t.hour == h]
        if not sel:
            continue
        w = sum(1 for t in sel if t.win)
        by_hour.append(
            {"hour": h, "n": len(sel), "wr": round(100 * w / len(sel), 1),
             "pnl": round(sum(t.pnl for t in sel), 2)}
        )
    return {"by_ask": by_ask, "by_side": by_side, "by_hour": by_hour}


# --------------------------------------------------------------------------- #
# Position sizing experiment
# --------------------------------------------------------------------------- #
def sizing_experiment(trades: list[Trade]) -> list[dict[str, Any]]:
    """Apply size rules to the per-trade ask/win outcomes (base 100 shares)."""

    def evaluate(name: str, size_fn, keep_fn=lambda t: True) -> dict[str, Any]:
        n = w = 0
        pnl = 0.0
        shares_total = 0.0
        for t in trades:
            if not keep_fn(t):
                continue
            s = size_fn(t)
            if s <= 0:
                continue
            n += 1
            shares_total += s
            if t.win:
                w += 1
                pnl += s * (1.0 - t.ask)
            else:
                pnl -= s * t.ask
        return {
            "name": name,
            "trade_count": n,
            "win_rate_pct": round(100 * w / n, 2) if n else 0.0,
            "total_pnl": round(pnl, 2),
            "shares_deployed": int(shares_total),
            "pnl_per_100sh": round(pnl / (shares_total / 100), 2) if shares_total else 0.0,
        }

    def inv_ask(t: Trade) -> float:
        # fixed ~75 risk per trade -> fewer shares when ask high
        return max(20.0, min(150.0, round(75.0 / t.ask)))

    def cheaper_more(t: Trade) -> float:
        # linear: 150 sh at ask .70 down to ~30 sh at ask .90
        s = 150.0 - (t.ask - 0.70) / (0.90 - 0.70) * 120.0
        return max(20.0, min(150.0, round(s)))

    return [
        evaluate("flat 100 (current)", lambda t: 100.0),
        evaluate("skip ask>0.80, flat 100", lambda t: 100.0, lambda t: t.ask <= 0.80),
        evaluate("skip ask>0.82, flat 100", lambda t: 100.0, lambda t: t.ask <= 0.82),
        evaluate("inverse-ask (fixed risk)", inv_ask),
        evaluate("cheaper=bigger (linear)", cheaper_more),
    ]


# --------------------------------------------------------------------------- #
# Sweep
# --------------------------------------------------------------------------- #
SWEEP = {
    "btc_ask_min": [0.68, 0.70, 0.72, 0.75],
    "btc_ask_max": [0.78, 0.80, 0.82, 0.85],
    "eth_ask_min": [0.40, 0.50],
    "eth_ask_max": [0.75, 0.80],
    "monitoring_cycles": [3, 4, 5],
    "trigger_time_end_sec": [10.0, 15.0, 20.0],
}


def run_sweep(
    epochs: list[RawEpoch], base: Buy1Config, min_trades: int, side_mode: str
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    side_filter = None if side_mode == "both" else side_mode
    combos = 1
    for v in SWEEP.values():
        combos *= len(v)
    print(f"Sweeping {combos} configs (sides={side_mode})...", flush=True)
    done = 0
    for bmin in SWEEP["btc_ask_min"]:
        for bmax in SWEEP["btc_ask_max"]:
            if bmax <= bmin:
                continue
            for emin in SWEEP["eth_ask_min"]:
                for emax in SWEEP["eth_ask_max"]:
                    if emax <= emin:
                        continue
                    for cyc in SWEEP["monitoring_cycles"]:
                        for tend in SWEEP["trigger_time_end_sec"]:
                            cfg = base.model_copy(
                                update={
                                    "btc_ask_min": bmin,
                                    "btc_ask_max": bmax,
                                    "eth_ask_min": emin,
                                    "eth_ask_max": emax,
                                    "monitoring_cycles": cyc,
                                    "trigger_time_end_sec": tend,
                                }
                            )
                            tr = simulate(epochs, cfg, side_filter)
                            st = stats(tr)
                            done += 1
                            if st["trade_count"] < min_trades:
                                continue
                            rows.append(
                                {
                                    "side_mode": side_mode,
                                    "btc_ask_min": bmin,
                                    "btc_ask_max": bmax,
                                    "eth_ask_min": emin,
                                    "eth_ask_max": emax,
                                    "monitoring_cycles": cyc,
                                    "trigger_time_end_sec": tend,
                                    **st,
                                }
                            )
                            if done % 100 == 0:
                                print(f"  {done}/{combos}", flush=True)
    return rows


# --------------------------------------------------------------------------- #
# Dashboard
# --------------------------------------------------------------------------- #
def render_html() -> str:
    return """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>Buy1 Improvement Lab</title><style>
:root{--bg:#0f1419;--panel:#1a2332;--border:#2d3a4f;--text:#e7ecf3;--muted:#8b9cb3;--win:#22c55e;--loss:#ef4444;--acc:#60a5fa;}
*{box-sizing:border-box}body{margin:0;font-family:ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--text);line-height:1.45}
.wrap{max-width:1200px;margin:0 auto;padding:24px 20px 60px}
h1{margin:0 0 6px;font-size:1.5rem}h2{margin:28px 0 12px;font-size:1.1rem;border-bottom:1px solid var(--border);padding-bottom:6px}
.sub{color:var(--muted);font-size:.9rem;margin-bottom:18px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:14px}
.card{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:16px}
.card h3{margin:0 0 10px;font-size:.85rem;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}
.kv{display:flex;justify-content:space-between;margin:4px 0;font-size:.95rem}
.kv span:first-child{color:var(--muted)}
.big{font-size:1.5rem;font-weight:700}
.pos{color:var(--win)}.neg{color:var(--loss)}.acc{color:var(--acc)}
.delta{font-size:.8rem;margin-left:6px}
table{width:100%;border-collapse:collapse;font-size:.85rem;background:var(--panel);border:1px solid var(--border);border-radius:10px;overflow:hidden}
th,td{padding:8px 10px;border-bottom:1px solid var(--border);text-align:right;white-space:nowrap}
th:first-child,td:first-child{text-align:left}
th{position:sticky;top:0;background:#243044;color:var(--muted);font-size:.72rem;text-transform:uppercase;cursor:pointer}
tr:hover td{background:rgba(96,165,250,.07)}
.tbl-wrap{max-height:520px;overflow:auto;border-radius:10px}
.bar{height:10px;background:#243044;border-radius:5px;overflow:hidden;display:inline-block;width:120px;vertical-align:middle}
.bar>i{display:block;height:100%}
.best{outline:2px solid var(--win)}
.err{color:var(--loss);padding:16px}
.note{color:var(--muted);font-size:.82rem;margin:6px 0 0}
</style></head><body><div class="wrap">
<h1>Buy1 Improvement Lab</h1>
<p class="sub" id="meta">Loading…</p>

<h2>Baseline vs Best Found</h2>
<div class="cards" id="compare"></div>

<h2>Strategy variants (highest-leverage ideas)</h2>
<div class="tbl-wrap"><table id="t-var"><thead><tr><th>strategy</th><th>trades</th><th>win%</th><th>total pnl</th><th>avg pnl</th></tr></thead><tbody></tbody></table></div>
<p class="note">YES entries historically lose money; restricting to NO-only lifts both win rate and PNL.</p>

<h2>Where the baseline wins / loses</h2>
<div class="cards">
  <div class="card"><h3>By BTC ask bucket</h3><table id="t-ask"><thead><tr><th>ask</th><th>trades</th><th>win%</th><th>pnl</th></tr></thead><tbody></tbody></table>
  <p class="note">High-ask trades pay little on a win (1−ask) but cost a lot on a loss (ask).</p></div>
  <div class="card"><h3>By side</h3><table id="t-side"><thead><tr><th>side</th><th>trades</th><th>win%</th><th>pnl</th></tr></thead><tbody></tbody></table></div>
  <div class="card"><h3>By hour (UTC)</h3><div class="tbl-wrap"><table id="t-hour"><thead><tr><th>hr</th><th>trades</th><th>win%</th><th>pnl</th></tr></thead><tbody></tbody></table></div></div>
</div>

<h2>Position sizing on the best config's trades</h2>
<div class="tbl-wrap"><table id="t-size"><thead><tr><th>rule</th><th>trades</th><th>win%</th><th>shares</th><th>total pnl</th><th>pnl / 100sh</th></tr></thead><tbody></tbody></table></div>
<p class="note">Same entry signals, different bet sizing. "pnl / 100sh" normalizes for capital deployed.</p>

<h2>Top configs (sweep) — sorted by total PNL</h2>
<p class="note">Click a header to re-sort. Rows beating the baseline on BOTH win-rate and PNL are highlighted.</p>
<div class="tbl-wrap"><table id="t-sweep"><thead><tr>
<th data-k="side_mode">sides</th><th data-k="btc_ask_min">btc min</th><th data-k="btc_ask_max">btc max</th><th data-k="eth_ask_min">eth min</th><th data-k="eth_ask_max">eth max</th>
<th data-k="monitoring_cycles">cycles</th><th data-k="trigger_time_end_sec">end s</th>
<th data-k="trade_count">trades</th><th data-k="win_rate_pct">win%</th><th data-k="total_pnl">total pnl</th><th data-k="avg_pnl">avg pnl</th>
</tr></thead><tbody></tbody></table></div>

<script>
let DATA=null, sweepKey='total_pnl', sweepDesc=true;
function n2(x){return Number(x).toFixed(2);}
function cls(x){return Number(x)>0?'pos':(Number(x)<0?'neg':'');}
function card(title,s,base){
  const dPnl=base?` <span class="delta ${cls(s.total_pnl-base.total_pnl)}">${s.total_pnl-base.total_pnl>=0?'+':''}${n2(s.total_pnl-base.total_pnl)}</span>`:'';
  const dWr=base?` <span class="delta ${cls(s.win_rate_pct-base.win_rate_pct)}">${s.win_rate_pct-base.win_rate_pct>=0?'+':''}${n2(s.win_rate_pct-base.win_rate_pct)}pp</span>`:'';
  return `<div class="card ${base?'best':''}"><h3>${title}</h3>
   <div class="kv"><span>Win rate</span><b class="acc">${s.win_rate_pct}%${dWr}</b></div>
   <div class="kv"><span>Total PNL</span><b class="${cls(s.total_pnl)}">${n2(s.total_pnl)}${dPnl}</b></div>
   <div class="kv"><span>Trades</span><b>${s.trade_count}</b></div>
   <div class="kv"><span>Avg PNL/trade</span><b class="${cls(s.avg_pnl)}">${n2(s.avg_pnl)}</b></div>
   ${s.params?`<div class="kv"><span>config</span><b style="font-size:.78rem">${s.params}</b></div>`:''}
   </div>`;
}
function fillSimple(id,rows,cols){
  const tb=document.querySelector(id+' tbody');
  tb.innerHTML=rows.map(r=>'<tr>'+cols.map(c=>{
    const v=r[c.k];const cl=c.pnl?cls(v):'';return `<td class="${cl}">${c.fmt?c.fmt(v):v}</td>`;
  }).join('')+'</tr>').join('');
}
function renderSweep(){
  const base=DATA.baseline.stats;
  const rows=[...DATA.sweep].sort((a,b)=>sweepDesc?b[sweepKey]-a[sweepKey]:a[sweepKey]-b[sweepKey]).slice(0,150);
  const tb=document.querySelector('#t-sweep tbody');
  tb.innerHTML=rows.map(r=>{
    const better=(r.win_rate_pct>=base.win_rate_pct&&r.total_pnl>=base.total_pnl);
    return `<tr class="${better?'best':''}">
    <td>${r.side_mode}</td><td>${r.btc_ask_min}</td><td>${r.btc_ask_max}</td><td>${r.eth_ask_min}</td><td>${r.eth_ask_max}</td>
    <td>${r.monitoring_cycles}</td><td>${r.trigger_time_end_sec}</td>
    <td>${r.trade_count}</td><td class="acc">${r.win_rate_pct}</td>
    <td class="${cls(r.total_pnl)}">${n2(r.total_pnl)}</td><td class="${cls(r.avg_pnl)}">${n2(r.avg_pnl)}</td></tr>`;
  }).join('');
}
async function load(){
  try{
    DATA=await (await fetch('/api/results?_='+Date.now())).json();
    const b=DATA.baseline.stats;
    document.getElementById('meta').textContent=`history: ${DATA.history_dir} · epochs: ${DATA.epochs} · sweep configs kept: ${DATA.sweep.length} · generated ${DATA.generated_at}`;
    document.getElementById('compare').innerHTML=
      card('Baseline (current config)',b)+
      card('Best by total PNL',{...DATA.best_by_pnl.stats,params:DATA.best_by_pnl.label},b)+
      card('Best by win rate (≥'+DATA.min_trades+' trades)',{...DATA.best_by_winrate.stats,params:DATA.best_by_winrate.label},b);
    const vrows=DATA.variants.map(v=>({name:v.name,...v.stats}));
    fillSimple('#t-var',vrows,[{k:'name'},{k:'trade_count'},{k:'win_rate_pct'},{k:'total_pnl',pnl:1,fmt:n2},{k:'avg_pnl',pnl:1,fmt:n2}]);
    fillSimple('#t-ask',DATA.loss_analysis.by_ask,[{k:'range'},{k:'n'},{k:'wr'},{k:'pnl',pnl:1,fmt:n2}]);
    fillSimple('#t-side',DATA.loss_analysis.by_side,[{k:'side'},{k:'n'},{k:'wr'},{k:'pnl',pnl:1,fmt:n2}]);
    fillSimple('#t-hour',DATA.loss_analysis.by_hour,[{k:'hour'},{k:'n'},{k:'wr'},{k:'pnl',pnl:1,fmt:n2}]);
    fillSimple('#t-size',DATA.sizing,[{k:'name'},{k:'trade_count'},{k:'win_rate_pct'},{k:'shares_deployed'},{k:'total_pnl',pnl:1,fmt:n2},{k:'pnl_per_100sh',pnl:1,fmt:n2}]);
    renderSweep();
    document.querySelectorAll('#t-sweep th').forEach(th=>th.onclick=()=>{
      const k=th.dataset.k;if(!k)return;if(sweepKey===k)sweepDesc=!sweepDesc;else{sweepKey=k;sweepDesc=true;}renderSweep();
    });
  }catch(e){document.getElementById('meta').innerHTML='<span class="err">Failed: '+e+'</span>';}
}
load();
</script></div></body></html>"""


class _Handler(SimpleHTTPRequestHandler):
    html = ""
    payload = "{}"

    def log_message(self, *a):  # noqa: A003
        return

    def do_GET(self):  # noqa: N802
        p = self.path.split("?")[0]
        if p in ("/", "/index.html"):
            body = self.html.encode()
            ct = "text/html; charset=utf-8"
        elif p == "/api/results":
            body = self.payload.encode()
            ct = "application/json"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ct)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _free_port(pref: int) -> int:
    for port in range(pref, pref + 30):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    return pref


def _config_label(c: dict[str, Any]) -> str:
    side = c.get("side_mode", "both")
    side_txt = "" if side == "both" else f" · {side}-only"
    return (
        f"btc {c['btc_ask_min']}-{c['btc_ask_max']} · eth {c['eth_ask_min']}-{c['eth_ask_max']} · "
        f"cyc {c['monitoring_cycles']} · end {c['trigger_time_end_sec']}s{side_txt}"
    )


@click.command()
@click.option("--config", "-c", default=str(ROOT / "config/default.yaml"))
@click.option("--history-dir", default=str(ROOT / ".backtest_history"))
@click.option("--out", default=str(ROOT / "exports/buy1_improve.json"))
@click.option("--min-trades", default=100, show_default=True)
@click.option("--refresh/--no-refresh", default=False, help="Re-parse logs ignoring cache")
@click.option("--serve/--no-serve", default=True)
@click.option("--serve-only", is_flag=True, help="Serve existing --out JSON without recomputing")
@click.option("--port", default=8780, show_default=True)
@click.option("--open-browser/--no-open-browser", default=False)
def main(config, history_dir, out, min_trades, refresh, serve, serve_only, port, open_browser):
    out_path = Path(out).resolve()
    if serve_only:
        payload = json.loads(out_path.read_text())
        _serve(payload, port, open_browser)
        return

    hist = Path(history_dir).resolve()
    base = load_config(config).buy1
    epochs = load_or_build(hist, base, refresh=refresh)

    base_trades = simulate(epochs, base)
    base_stats = stats(base_trades)
    print(f"BASELINE  n={base_stats['trade_count']} wr={base_stats['win_rate_pct']}% "
          f"pnl={base_stats['total_pnl']}", flush=True)

    la = loss_analysis(base_trades)

    # Named strategy variants (the highest-leverage ideas), evaluated directly.
    no_only_stats = stats(simulate(epochs, base, "NO"))
    yes_only_stats = stats(simulate(epochs, base, "YES"))
    variants = [
        {"name": "Baseline (current)", "stats": base_stats},
        {"name": "NO-only (skip YES entries)", "stats": no_only_stats},
        {"name": "YES-only (for reference)", "stats": yes_only_stats},
    ]

    sweep = run_sweep(epochs, base, min_trades, "both")
    sweep += run_sweep(epochs, base, min_trades, "NO")

    best_pnl = max(sweep, key=lambda r: r["total_pnl"]) if sweep else None
    best_wr = max(sweep, key=lambda r: (r["win_rate_pct"], r["total_pnl"])) if sweep else None

    # Sizing experiment on best-by-pnl config's trades.
    if best_pnl:
        bcfg = base.model_copy(update={k: best_pnl[k] for k in (
            "btc_ask_min", "btc_ask_max", "eth_ask_min", "eth_ask_max",
            "monitoring_cycles", "trigger_time_end_sec")})
        bfilter = None if best_pnl.get("side_mode", "both") == "both" else best_pnl["side_mode"]
        best_trades = simulate(epochs, bcfg, bfilter)
    else:
        best_trades = base_trades
    sizing = sizing_experiment(best_trades)

    payload = {
        "generated_at": datetime.now(tz=UTC).strftime("%Y-%m-%d %H:%M:%SZ"),
        "history_dir": str(hist),
        "epochs": len(epochs),
        "min_trades": min_trades,
        "baseline": {"stats": base_stats},
        "variants": variants,
        "loss_analysis": la,
        "sweep": sweep,
        "best_by_pnl": {"stats": {k: best_pnl[k] for k in
                        ("trade_count", "win_count", "win_rate_pct", "total_pnl", "avg_pnl")},
                        "label": _config_label(best_pnl)} if best_pnl else None,
        "best_by_winrate": {"stats": {k: best_wr[k] for k in
                            ("trade_count", "win_count", "win_rate_pct", "total_pnl", "avg_pnl")},
                            "label": _config_label(best_wr)} if best_wr else None,
        "sizing": sizing,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2))
    print(f"Wrote {out_path}", flush=True)
    if best_pnl:
        print(f"BEST PNL  {_config_label(best_pnl)} -> wr={best_pnl['win_rate_pct']}% "
              f"pnl={best_pnl['total_pnl']} n={best_pnl['trade_count']}", flush=True)
    if best_wr:
        print(f"BEST WR   {_config_label(best_wr)} -> wr={best_wr['win_rate_pct']}% "
              f"pnl={best_wr['total_pnl']} n={best_wr['trade_count']}", flush=True)

    if not serve:
        return
    _serve(payload, port, open_browser)


def _serve(payload: dict[str, Any], port: int, open_browser: bool) -> None:
    handler = type("H", (_Handler,), {"html": render_html(), "payload": json.dumps(payload)})
    bind = _free_port(int(port))
    srv = ThreadingHTTPServer(("127.0.0.1", bind), handler)
    url = f"http://127.0.0.1:{bind}/"
    print(f"Dashboard: {url}", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("Stopped.")


if __name__ == "__main__":
    main()
