"""Tests for trades PnL dashboard loader."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))

from load_trades_pnl_table import (  # noqa: E402
    _compute_pnl_and_formula,
    load_trades_pnl_table,
)


def test_compute_pnl_win_hold() -> None:
    pnl, formula = _compute_pnl_and_formula(
        ask=0.67,
        shares=50.0,
        exit_bid=None,
        buy_outcome="YES",
        win_outcome="YES",
    )
    assert pnl == 16.5
    assert formula == "(1-0.67)×50"


def test_compute_pnl_early_exit() -> None:
    pnl, formula = _compute_pnl_and_formula(
        ask=0.68,
        shares=50.0,
        exit_bid=0.22,
        buy_outcome="YES",
        win_outcome="NO",
    )
    assert pnl == -23.0
    assert formula == "(0.22-0.68)×50"


def test_load_trades_pnl_table(tmp_path: Path) -> None:
    slug = "btc-updown-5m-1789285500"
    lines = [
        {
            "event": "BUY3",
            "tag": "[btc/5m]",
            "slug": slug,
            "outcome": "YES",
            "best_ask": 0.68,
            "sz": 50.0,
            "ok": True,
        },
        {
            "event": "SELL2",
            "tag": "[btc/5m]",
            "slug": slug,
            "outcome": "YES",
            "best_bid": 0.22,
            "ok": True,
        },
        {
            "event": "SLUG_WINNER",
            "tag": "[btc/5m]",
            "slug": slug,
            "win_outcome": "NO",
        },
        {
            "event": "BUY3",
            "tag": "[btc/5m]",
            "slug": "btc-updown-5m-1789279800",
            "outcome": "YES",
            "best_ask": 0.67,
            "sz": 50.0,
            "ok": True,
        },
        {
            "event": "SLUG_WINNER",
            "tag": "[btc/5m]",
            "slug": "btc-updown-5m-1789279800",
            "win_outcome": "YES",
        },
    ]
    jsonl = tmp_path / "trading_process.jsonl"
    jsonl.write_text("\n".join(json.dumps(row) for row in lines) + "\n", encoding="utf-8")

    rows = load_trades_pnl_table(jsonl)
    assert len(rows) == 2

    exited = next(r for r in rows if r["slugid"] == 1789285500)
    assert exited["leg"] == "BUY3"
    assert exited["buy"] == "Up"
    assert exited["ask"] == 0.68
    assert exited["exit"] == "SELL2"
    assert exited["exit_bid"] == 0.22
    assert exited["win"] == "Down"
    assert exited["pnl"] == -23.0

    held = next(r for r in rows if r["slugid"] == 1789279800)
    assert held["exit"] is None
    assert held["exit_bid"] is None
    assert held["win"] == "Up"
    assert held["pnl"] == 16.5
