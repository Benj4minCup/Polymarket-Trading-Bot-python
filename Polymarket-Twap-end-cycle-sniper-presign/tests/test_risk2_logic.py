"""Risk2 post-Buy1 fill exit gate."""

from __future__ import annotations

from polybot5m.risk2_logic import Risk2Config, Risk2Tracker


def _tracker(**kwargs: object) -> Risk2Tracker:
    cfg = Risk2Config(
        enabled=True,
        **{k: v for k, v in kwargs.items() if k in Risk2Config.__dataclass_fields__},
    )
    return Risk2Tracker(cfg)


def test_inactive_until_buy1_submitted() -> None:
    t = _tracker()
    assert t.evaluate(rem_yes=50.0, rem_no=0.0, best_bid_yes=0.4, best_bid_no=0.5) is None


def test_waits_for_fill_before_counting_bid() -> None:
    t = _tracker()
    t.on_buy1_submitted("YES", rem_yes=0.0, rem_no=0.0)
    assert t.evaluate(rem_yes=0.0, rem_no=0.0, best_bid_yes=0.4, best_bid_no=0.5) is None
    assert t.low_bid_streak == 0


def test_sells_after_two_low_bid_ticks_post_fill() -> None:
    t = _tracker()
    t.on_buy1_submitted("YES", rem_yes=0.0, rem_no=0.0)
    assert t.evaluate(rem_yes=50.0, rem_no=0.0, best_bid_yes=0.49, best_bid_no=0.5) is None
    assert t.low_bid_streak == 1
    assert t.evaluate(rem_yes=50.0, rem_no=0.0, best_bid_yes=0.48, best_bid_no=0.5) == "YES"


def test_resets_streak_when_bid_recovers() -> None:
    t = _tracker()
    t.on_buy1_submitted("NO", rem_yes=0.0, rem_no=0.0)
    assert t.evaluate(rem_yes=0.0, rem_no=25.0, best_bid_yes=0.5, best_bid_no=0.49) is None
    assert t.low_bid_streak == 1
    assert t.evaluate(rem_yes=0.0, rem_no=25.0, best_bid_yes=0.5, best_bid_no=0.51) is None
    assert t.low_bid_streak == 0
    assert t.evaluate(rem_yes=0.0, rem_no=25.0, best_bid_yes=0.5, best_bid_no=0.49) is None
    assert t.low_bid_streak == 1


def test_bid_boundary_is_strict() -> None:
    t = _tracker()
    t.on_buy1_submitted("YES", rem_yes=0.0, rem_no=0.0)
    assert t.evaluate(rem_yes=10.0, rem_no=0.0, best_bid_yes=0.5, best_bid_no=0.5) is None
    assert t.low_bid_streak == 0
    t2 = _tracker()
    t2.on_buy1_submitted("YES", rem_yes=0.0, rem_no=0.0)
    assert t2.evaluate(rem_yes=10.0, rem_no=0.0, best_bid_yes=0.4999, best_bid_no=0.5) is None
    assert t2.evaluate(rem_yes=10.0, rem_no=0.0, best_bid_yes=0.4998, best_bid_no=0.5) == "YES"


def test_only_one_sell_per_buy1() -> None:
    t = _tracker()
    t.on_buy1_submitted("YES", rem_yes=0.0, rem_no=0.0)
    assert t.evaluate(rem_yes=10.0, rem_no=0.0, best_bid_yes=0.4, best_bid_no=0.5) is None
    assert t.evaluate(rem_yes=10.0, rem_no=0.0, best_bid_yes=0.4, best_bid_no=0.5) == "YES"
    t.on_sell_submitted()
    assert t.evaluate(rem_yes=10.0, rem_no=0.0, best_bid_yes=0.1, best_bid_no=0.5) is None
