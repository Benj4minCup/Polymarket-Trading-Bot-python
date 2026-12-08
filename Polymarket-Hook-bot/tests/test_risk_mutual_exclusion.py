"""Tests for per-slug mutual exclusion between Risk1 and Risk2."""

from __future__ import annotations

from polybot5m.risk1_logic import Risk1Config, Risk1Tracker
from polybot5m.risk2_logic import Risk2Config, Risk2Tracker


def _matched_row(*, outcome: str = "YES", size: float = 5.0) -> dict:
    return {
        "outcome": outcome,
        "side": "BUY",
        "status": "MATCHED",
        "size": size,
        "taker_order_id": "0xabc",
        "maker_order_id": "",
    }


def test_risk1_wins_same_tick_risk2_disarmed() -> None:
    risk1 = Risk1Tracker(Risk1Config(enabled=True, buy1_enabled=True, t_minus_max_s=10.0))
    risk2 = Risk2Tracker(Risk2Config(enabled=True, buy1_enabled=True, t_minus_max_s=10.0))

    risk1.register_buy1("YES", order_id=None, size=5.0)
    risk2.register_buy1("YES", order_id=None, size=5.0)
    risk1.on_user_trade(_matched_row(), t_minus_s=8.0)
    risk2.on_user_trade(_matched_row(), t_minus_s=8.0)

    r1 = risk1.evaluate_tick(t_minus_s=2.0, best_ask_yes=0.4, best_ask_no=0.7)
    r2 = risk2.evaluate_tick(t_minus_s=2.0, spot_minus_strike_btc=1.0)
    assert r1 is not None
    assert r2 is not None

    risk1.mark_fired(r1)
    risk2.disarm_all()

    assert risk2.evaluate_tick(t_minus_s=2.0, spot_minus_strike_btc=1.0) is None


def test_risk2_wins_risk1_disarmed() -> None:
    risk1 = Risk1Tracker(Risk1Config(enabled=True, buy1_enabled=True, t_minus_max_s=10.0))
    risk2 = Risk2Tracker(Risk2Config(enabled=True, buy1_enabled=True, t_minus_max_s=10.0))

    risk1.register_buy1("YES", order_id=None, size=5.0)
    risk2.register_buy1("YES", order_id=None, size=5.0)
    risk1.on_user_trade(_matched_row(), t_minus_s=8.0)
    risk2.on_user_trade(_matched_row(), t_minus_s=8.0)

    r2 = risk2.evaluate_tick(t_minus_s=2.0, spot_minus_strike_btc=1.0)
    assert r2 is not None
    risk2.mark_fired(r2)
    risk1.disarm_all()

    assert risk1.evaluate_tick(t_minus_s=2.0, best_ask_yes=0.4, best_ask_no=0.7) is None
