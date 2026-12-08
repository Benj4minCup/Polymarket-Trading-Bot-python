"""Tests for Sell1 peak-ask trail and Buy1 position lock."""

from __future__ import annotations

from polybot5m.buy1_logic import Buy1Config, Buy1Tracker
from polybot5m.sell1_logic import Sell1Config, Sell1Tracker


def _sell(**kwargs) -> Sell1Tracker:
    defaults = dict(enabled=True, drop_ticks=2, limit_price=0.01)
    defaults.update(kwargs)
    return Sell1Tracker(Sell1Config(**defaults))


def test_peak_init_on_immediate_fill() -> None:
    s = _sell()
    s.register_buy1("YES", order_id="oid1", size=5.0)
    s.finalize_buy1("YES", order_id="oid1", immediate_fill=True, best_ask=0.55)
    assert s.position_locked is True
    assert s._watch is not None
    assert s._watch.max_best_ask == 0.55
    assert s._watch.drop_streak == 0


def test_raises_peak_then_requires_two_drops() -> None:
    s = _sell()
    s.register_buy1("YES", order_id=None, size=5.0, immediate_fill=True, best_ask=0.50)
    assert s.evaluate_tick(best_ask_yes=0.50, best_ask_no=0.40) is None  # flat
    assert s._watch is not None and s._watch.drop_streak == 0
    assert s.evaluate_tick(best_ask_yes=0.60, best_ask_no=0.40) is None  # new peak
    assert s._watch.max_best_ask == 0.60
    assert s.evaluate_tick(best_ask_yes=0.55, best_ask_no=0.40) is None  # drop 1
    assert s._watch.drop_streak == 1
    trig = s.evaluate_tick(best_ask_yes=0.54, best_ask_no=0.40)  # drop 2
    assert trig is not None
    assert trig.bought_outcome == "YES"
    assert trig.size == 5.0
    assert trig.sell_price == 0.01
    assert trig.max_best_ask == 0.60


def test_equal_to_peak_resets_streak() -> None:
    s = _sell()
    s.register_buy1("NO", order_id=None, size=3.0, immediate_fill=True, best_ask=0.40)
    assert s.evaluate_tick(best_ask_yes=0.5, best_ask_no=0.35) is None  # drop 1
    assert s._watch is not None and s._watch.drop_streak == 1
    assert s.evaluate_tick(best_ask_yes=0.5, best_ask_no=0.40) is None  # back to peak
    assert s._watch.drop_streak == 0


def test_user_trade_buy_fill_arms_with_book_ask() -> None:
    s = _sell()
    s.register_buy1("YES", order_id="abc", size=5.0)
    kind = s.on_user_trade(
        {
            "status": "MATCHED",
            "side": "BUY",
            "outcome": "Yes",
            "size": 5.0,
            "taker_order_id": "abc",
        },
        best_ask_yes=0.62,
        best_ask_no=0.38,
    )
    assert kind == "buy_fill"
    assert s.position_locked is True
    assert s._watch is not None
    assert s._watch.max_best_ask == 0.62


def test_user_trade_sell_fill_unlocks() -> None:
    s = _sell()
    s.register_buy1("YES", order_id=None, size=5.0, immediate_fill=True, best_ask=0.50)
    # Force sell submitted path
    assert s.evaluate_tick(best_ask_yes=0.40, best_ask_no=0.5) is None
    trig = s.evaluate_tick(best_ask_yes=0.39, best_ask_no=0.5)
    assert trig is not None
    s.mark_sell_submitted(order_id="sell1")
    kind = s.on_user_trade(
        {
            "status": "CONFIRMED",
            "side": "SELL",
            "outcome": "Yes",
            "size": 5.0,
            "taker_order_id": "sell1",
        },
        best_ask_yes=0.39,
        best_ask_no=0.5,
    )
    assert kind == "sell_fill"
    assert s.position_locked is False
    assert s._watch is None
    assert s.sell1_count == 1


def test_buy1_blocked_while_locked_then_unlocks() -> None:
    buy = Buy1Tracker(
        Buy1Config(
            enabled=True,
            consecutive_ticks=4,
            yes_min_inf_btc=0.6,
            no_max_inf_btc=-0.6,
            min_best_ask=0.2,
            max_best_ask=0.8,
            max_buys_per_slug=5,
        )
    )
    buy.lock_position()
    assert (
        buy.evaluate(
            t_minus_s=100.0,
            inf_btc=0.61,
            best_ask_yes=0.5,
            best_ask_no=0.5,
        )
        is None
    )
    buy.unlock_position()
    assert (
        buy.evaluate(
            t_minus_s=100.0,
            inf_btc=0.61,
            best_ask_yes=0.5,
            best_ask_no=0.5,
        )
        is None
    )
    assert (
        buy.evaluate(
            t_minus_s=99.0,
            inf_btc=0.70,
            best_ask_yes=0.5,
            best_ask_no=0.5,
        )
        is None
    )
    assert (
        buy.evaluate(
            t_minus_s=98.0,
            inf_btc=0.80,
            best_ask_yes=0.5,
            best_ask_no=0.5,
        )
        is None
    )
    assert (
        buy.evaluate(
            t_minus_s=97.0,
            inf_btc=0.90,
            best_ask_yes=0.5,
            best_ask_no=0.5,
        )
        == "YES"
    )


def test_paper_mark_sell_filled_immediate() -> None:
    s = _sell()
    s.register_buy1("NO", order_id=None, size=5.0, immediate_fill=True, best_ask=0.44)
    s.mark_sell_submitted(order_id="dry_run")
    s.mark_sell_filled_immediate()
    assert s.position_locked is False
    assert s._watch is None
    assert s.sell1_count == 1
