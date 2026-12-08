"""Tests for Risk1 fill detection and race handling."""

from __future__ import annotations

from polybot5m.risk1_logic import Risk1Config, Risk1Tracker


def _cfg() -> Risk1Config:
    return Risk1Config(enabled=True, buy1_enabled=True, t_minus_max_s=10.0)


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


def test_matched_before_finalize_arms_watch() -> None:
    """Fill WS event can arrive while submit is in flight."""
    tracker = Risk1Tracker(_cfg())
    tracker.register_buy1("YES", order_id=None, size=5.0)

    tracker.on_user_trade(_matched_row(order_id="0xabc"), t_minus_s=8.0)

    assert tracker.to_summary()["risk1_watches_active"] == 1
    trigger = tracker.evaluate_tick(t_minus_s=2.0, best_ask_yes=0.4, best_ask_no=0.7)
    assert trigger is not None
    assert trigger.bought_outcome == "YES"


def test_finalize_replays_recent_trades() -> None:
    """Missed live callback is recovered from user_store replay."""
    tracker = Risk1Tracker(_cfg())
    tracker.register_buy1("YES", order_id=None, size=5.0)

    tracker.finalize_buy1(
        "YES",
        order_id="0xabc",
        recent_trades=[_matched_row(order_id="0xabc")],
        t_minus_s=8.0,
    )

    assert tracker.to_summary()["risk1_watches_active"] == 1


def test_mined_arms_watch_when_matched_missed() -> None:
    tracker = Risk1Tracker(_cfg())
    tracker.register_buy1("YES", order_id=None, size=5.0)

    row = _matched_row()
    row["status"] = "MINED"
    tracker.on_user_trade(row, t_minus_s=7.0)

    assert tracker.to_summary()["risk1_watches_active"] == 1


def test_cancel_pending_on_failed_submit() -> None:
    tracker = Risk1Tracker(_cfg())
    tracker.register_buy1("YES", order_id=None, size=5.0)
    tracker.cancel_pending_buy1("YES")

    tracker.on_user_trade(_matched_row(), t_minus_s=8.0)
    assert tracker.to_summary()["risk1_watches_active"] == 0


def test_outside_t_minus_window_does_not_arm() -> None:
    tracker = Risk1Tracker(_cfg())
    tracker.register_buy1("YES", order_id=None, size=5.0)

    tracker.on_user_trade(_matched_row(), t_minus_s=11.0)
    assert tracker.to_summary()["risk1_watches_active"] == 0
