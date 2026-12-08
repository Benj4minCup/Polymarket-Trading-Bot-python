"""Sell1 post-Buy3 hedge gate."""

from __future__ import annotations

from polybot5m.sell1_logic import Sell1Config, Sell1Tracker


def _tracker(**kwargs: object) -> Sell1Tracker:
    cfg = Sell1Config(
        enabled=True,
        **{k: v for k, v in kwargs.items() if k in Sell1Config.__dataclass_fields__},
    )
    return Sell1Tracker(cfg)


def test_inactive_until_buy3_submitted() -> None:
    t = _tracker()
    assert t.evaluate(d_cb_btc=-3.0, best_ask_yes=0.9, best_ask_no=0.2) is None


def test_yes_buy3_arms_on_d_cb_and_hedges_no_when_ask_high() -> None:
    t = _tracker()
    t.on_buy3_submitted("YES", 50.0)
    assert t.evaluate(d_cb_btc=-3.0, best_ask_yes=0.9, best_ask_no=0.09) == "NO"


def test_yes_buy3_waits_for_opposite_ask_then_hedges() -> None:
    t = _tracker()
    t.on_buy3_submitted("YES", 50.0)
    assert t.evaluate(d_cb_btc=-3.0, best_ask_yes=0.9, best_ask_no=0.08) is None
    assert t.armed is True
    assert t.waiting_for_ask is True
    assert t.evaluate(d_cb_btc=0.0, best_ask_yes=0.9, best_ask_no=0.081) == "NO"


def test_no_buy3_arms_on_positive_d_cb() -> None:
    t = _tracker()
    t.on_buy3_submitted("NO", 25.0)
    assert t.evaluate(d_cb_btc=3.0, best_ask_yes=0.09, best_ask_no=0.9) == "YES"


def test_threshold_boundaries_are_strict() -> None:
    t = _tracker()
    t.on_buy3_submitted("YES", 10.0)
    assert t.evaluate(d_cb_btc=-2.5, best_ask_yes=0.9, best_ask_no=0.09) is None
    assert t.evaluate(d_cb_btc=-2.5001, best_ask_yes=0.9, best_ask_no=0.09) == "NO"


def test_opposite_ask_boundary_is_strict() -> None:
    t = _tracker()
    t.on_buy3_submitted("YES", 10.0)
    assert t.evaluate(d_cb_btc=-3.0, best_ask_yes=0.9, best_ask_no=0.08) is None
    t2 = _tracker()
    t2.on_buy3_submitted("YES", 10.0)
    assert t2.evaluate(d_cb_btc=-3.0, best_ask_yes=0.9, best_ask_no=0.0801) == "NO"


def test_only_one_hedge_per_buy3() -> None:
    t = _tracker()
    t.on_buy3_submitted("YES", 10.0)
    assert t.evaluate(d_cb_btc=-3.0, best_ask_yes=0.9, best_ask_no=0.09) == "NO"
    t.on_hedge_submitted()
    assert t.evaluate(d_cb_btc=-10.0, best_ask_yes=0.9, best_ask_no=0.09) is None
