"""Tests for Risk2 fill detection and spot threshold triggers."""

from __future__ import annotations

from polybot5m.risk2_logic import Risk2Config, Risk2Tracker


def _cfg() -> Risk2Config:
    return Risk2Config(enabled=True, buy1_enabled=True, t_minus_max_s=10.0)


def _matched_row(
    *,
    outcome: str = "YES",
    size: float = 5.0,
    order_id: str = "0xabc",
) -> dict:
    return {
        "outcome": outcome,
        "side": "BUY",
        "status": "MATCHED",
        "size": size,
        "taker_order_id": order_id,
        "maker_order_id": "",
    }


def test_yes_fill_triggers_when_spot_below_threshold() -> None:
    tracker = Risk2Tracker(_cfg())
    tracker.register_buy1("YES", order_id=None, size=5.0)
    tracker.on_user_trade(_matched_row(), t_minus_s=8.0)

    trigger = tracker.evaluate_tick(t_minus_s=2.0, spot_minus_strike_btc=3.0)
    assert trigger is not None
    assert trigger.bought_outcome == "YES"
    assert trigger.hedge_size == 10.0


def test_yes_fill_does_not_trigger_when_spot_at_threshold() -> None:
    tracker = Risk2Tracker(_cfg())
    tracker.register_buy1("YES", order_id=None, size=5.0)
    tracker.on_user_trade(_matched_row(), t_minus_s=8.0)

    assert tracker.evaluate_tick(t_minus_s=2.0, spot_minus_strike_btc=3.5) is None


def test_no_fill_triggers_when_spot_above_threshold() -> None:
    tracker = Risk2Tracker(_cfg())
    tracker.register_buy1("NO", order_id=None, size=5.0)
    tracker.on_user_trade(_matched_row(outcome="NO"), t_minus_s=8.0)

    trigger = tracker.evaluate_tick(t_minus_s=2.0, spot_minus_strike_btc=-3.0)
    assert trigger is not None
    assert trigger.bought_outcome == "NO"
    assert trigger.hedge_size == 10.5


def test_no_fill_does_not_trigger_when_spot_at_threshold() -> None:
    tracker = Risk2Tracker(_cfg())
    tracker.register_buy1("NO", order_id=None, size=5.0)
    tracker.on_user_trade(_matched_row(outcome="NO"), t_minus_s=8.0)

    assert tracker.evaluate_tick(t_minus_s=2.0, spot_minus_strike_btc=-3.6) is None


def test_disarm_all_prevents_trigger() -> None:
    tracker = Risk2Tracker(_cfg())
    tracker.register_buy1("YES", order_id=None, size=5.0)
    tracker.on_user_trade(_matched_row(), t_minus_s=8.0)
    tracker.disarm_all()

    assert tracker.evaluate_tick(t_minus_s=2.0, spot_minus_strike_btc=1.0) is None
    assert tracker.to_summary()["risk2_watches_active"] == 0
