#!/usr/bin/env python3
"""Fast SMS grid search — precompute tick features once per epoch."""
from __future__ import annotations

import json
import random
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from polybot5m.backtest.buy1_history import (
    EpochRecord,
    _compute_pnl,
    _detect_side,
    _epoch_end_from_slug,
    _in_window,
    _infer_eth_winner,
    load_btc_winners_from_jsonl,
    load_eth_winners_from_jsonl,
    load_epochs_from_logs,
)
from polybot5m.config import Buy1Config, load_config


@dataclass
class TickFeat:
    t_minus: float
    outcome: str | None
    sms_btc: float | None
    sms_avg: float | None
    max_btc: float | None
    min_btc: float | None
    sms_eth: float | None
    btc_yes_ask: float
    btc_no_ask: float
    eth_yes_ask: float
    eth_no_ask: float


@dataclass
class EpochFeat:
    btc_winner: str
    eth_winner: str
    ticks: list[TickFeat]


def _eth_sms(t) -> float | None:
    return t.spot_minus_strike_eth if t.spot_minus_strike_eth is not None else t.eth_sms


def build_features(rec: EpochRecord, cfg: Buy1Config) -> EpochFeat | None:
    if not rec.btc_winner or not rec.eth_winner:
        return None
    ticks: list[TickFeat] = []
    for t in rec.ticks:
        if not _in_window(t.t_minus, cfg) or t.btc_yes_ask <= 0 or t.eth_yes_ask <= 0:
            continue
        ticks.append(
            TickFeat(
                t_minus=t.t_minus,
                outcome=_detect_side(t, cfg),
                sms_btc=t.spot_minus_strike_btc,
                sms_avg=t.averge_spot_minus_btc,
                max_btc=t.max_spot_minus_strike_btc,
                min_btc=t.min_spot_minus_strike_btc,
                sms_eth=_eth_sms(t),
                btc_yes_ask=t.btc_yes_ask,
                btc_no_ask=t.btc_no_ask,
                eth_yes_ask=t.eth_yes_ask,
                eth_no_ask=t.eth_no_ask,
            )
        )
    if not ticks:
        return None
    ticks.sort(key=lambda tf: -tf.t_minus)
    return EpochFeat(rec.btc_winner, rec.eth_winner, ticks)


def sms_pass(side: str, tf: TickFeat, p: "SmsParams") -> bool:
    if (
        tf.sms_btc is None
        or tf.max_btc is None
        or tf.min_btc is None
        or tf.sms_eth is None
    ):
        return False
    sms_btc = float(tf.sms_btc)
    sms_eth = float(tf.sms_eth)
    max_btc = float(tf.max_btc)
    min_btc = float(tf.min_btc)
    avg_btc = tf.sms_avg
    if side == "YES":
        if sms_btc < p.yes_spot:
            return False
        if max_btc < p.yes_max:
            return False
        if avg_btc is None or float(avg_btc) < p.yes_avg:
            return False
        if abs(sms_eth) > p.yes_eth:
            return False
        return True
    if side == "NO":
        if sms_btc > p.no_spot:
            return False
        if min_btc > p.no_min:
            return False
        if avg_btc is None or float(avg_btc) > p.no_avg:
            return False
        if abs(sms_eth) > p.no_eth:
            return False
        return True
    return False


@dataclass(frozen=True)
class SmsParams:
    yes_spot: float
    yes_max: float
    yes_avg: float
    yes_eth: float
    no_spot: float
    no_min: float
    no_avg: float
    no_eth: float


def simulate(feats: list[EpochFeat], cfg: Buy1Config, p: SmsParams | None) -> tuple[int, int, float]:
    need = max(1, int(cfg.monitoring_cycles))
    shares = float(cfg.shares)
    sms_on = p is not None
    wins = n = 0
    pnl = 0.0
    for ep in feats:
        confirm_cycles = 0
        confirm_outcome = ""
        trade_pnl: float | None = None
        for tf in ep.ticks:
            outcome = tf.outcome
            if outcome is None:
                confirm_cycles = 0
                confirm_outcome = ""
                continue
            if sms_on and not sms_pass(outcome, tf, p):  # type: ignore[arg-type]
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
            btc_ask = tf.btc_yes_ask if side == "YES" else tf.btc_no_ask
            eth_ask = tf.eth_yes_ask if side == "YES" else tf.eth_no_ask
            trade_pnl = _compute_pnl(
                side=side,
                shares=shares,
                btc_best_ask=btc_ask,
                eth_best_ask=eth_ask,
                btc_winner=ep.btc_winner,
                eth_winner=ep.eth_winner,
                cfg=cfg,
            )
            break
        if trade_pnl is None:
            continue
        n += 1
        pnl += trade_pnl
        if trade_pnl > 0:
            wins += 1
    return n, wins, round(pnl, 2)


def rank(n: int, wins: int, pnl: float) -> float:
    if n < 10:
        return -1e9
    return pnl * 0.5 + (wins / n) * 100 * 0.5


def params_dict(p: SmsParams) -> dict[str, float | bool]:
    return {
        "sms_filters_enabled": True,
        "yes_spot_minus_strike_btc_min": p.yes_spot,
        "yes_max_spot_minus_strike_btc_min": p.yes_max,
        "yes_averge_spot_minus_btc_min": p.yes_avg,
        "yes_abs_spot_minus_strike_eth_max": p.yes_eth,
        "no_spot_minus_strike_btc_max": p.no_spot,
        "no_min_spot_minus_strike_btc_max": p.no_min,
        "no_averge_spot_minus_btc_max": p.no_avg,
        "no_abs_spot_minus_strike_eth_max": p.no_eth,
    }


def load_feats(hist: Path, cfg: Buy1Config) -> list[EpochFeat]:
    epochs = load_epochs_from_logs(hist)
    jsonl = hist / "trading_process.jsonl"
    btc_w = load_btc_winners_from_jsonl(jsonl)
    eth_w = load_eth_winners_from_jsonl(jsonl)
    out: list[EpochFeat] = []
    for rec in epochs.values():
        if rec.btc_slug in btc_w:
            rec.btc_winner = btc_w[rec.btc_slug]
        if rec.eth_slug in eth_w:
            rec.eth_winner = eth_w[rec.eth_slug]
        if rec.eth_winner is None:
            rec.eth_winner = _infer_eth_winner(rec)
        ef = build_features(rec, cfg)
        if ef is not None:
            out.append(ef)
    return out


def main() -> None:
    hist = Path("/root/Jipred/History")
    base = load_config(str(ROOT / "config/default.yaml")).buy1
    print("Loading features...", flush=True)
    feats = load_feats(hist, base)
    print(f"epochs={len(feats)}", flush=True)

    n0, w0, pnl0 = simulate(feats, base, None)
    print(f"BASELINE (no SMS) n={n0} wr={100*w0/n0:.2f}% pnl={pnl0}", flush=True)

    rows: list[tuple[float, SmsParams, int, int, float]] = []

    def try_p(p: SmsParams) -> None:
        tn, tw, tpnl = simulate(feats, base, p)
        rows.append((rank(tn, tw, tpnl), p, tn, tw, tpnl))

    for yes_spot in [-10.0, 0.0, 5.0]:
        for yes_max in [-10.0, 0.0, 5.0]:
            for yes_avg in [-10.0, 0.0, 5.0]:
                for yes_eth in [0.5, 1.0, 2.0]:
                    for no_spot in [10.0, 20.0, 25.0]:
                        for no_min in [-30.0, -20.0, -15.0]:
                            for no_avg in [10.0, 20.0, 25.0]:
                                for no_eth in [1.5, 2.0, 3.0]:
                                    try_p(
                                        SmsParams(
                                            yes_spot, yes_max, yes_avg, yes_eth,
                                            no_spot, no_min, no_avg, no_eth,
                                        )
                                    )

    rng = random.Random(42)
    for _ in range(800):
        try_p(
            SmsParams(
                rng.uniform(-20, 15),
                rng.uniform(-20, 15),
                rng.uniform(-20, 10),
                rng.choice([0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0, 4.0]),
                rng.uniform(0, 35),
                rng.uniform(-40, -5),
                rng.uniform(0, 35),
                rng.choice([1.0, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0]),
            )
        )

    rows.sort(key=lambda x: x[0], reverse=True)
    print(f"\nsearched {len(rows)} combos", flush=True)
    print("TOP 15:", flush=True)
    for sc, p, tn, tw, tpnl in rows[:15]:
        wr = 100 * tw / tn if tn else 0
        print(f"  score={sc:.1f} n={tn} wr={wr:.1f}% pnl={tpnl:.2f}  {p}", flush=True)

    _, bp, bn, bw, bpnl = rows[0]
    payload: dict[str, Any] = {
        "trade_count": bn,
        "win_rate_pct": round(100 * bw / bn, 2) if bn else 0,
        "total_pnl": bpnl,
        "baseline_no_sms": {"trade_count": n0, "win_rate_pct": round(100 * w0 / n0, 2), "total_pnl": pnl0},
        "params": params_dict(bp),
    }
    out = ROOT / "scripts" / "best_buy1_hug_sms.json"
    out.write_text(json.dumps(payload, indent=2))
    print(f"\nBEST -> {out}", flush=True)
    print(json.dumps(payload, indent=2), flush=True)


if __name__ == "__main__":
    main()
