"""Tests for Buy1/Buy2 spot filter and ask-streak logic."""

from polybot5m.buy_arb_logic import (
    BuyArbConfig,
    BuyArbTracker,
    spot_ok_for_buy1_outcome,
)


def _rising_tracker(*, spot_filter_enabled: bool = False) -> BuyArbTracker:
    cfg = BuyArbConfig(
        buy1_enabled=True,
        symbol_enabled=True,
        t_minus_max_s=10.0,
        consecutive_ticks=3,
        min_best_ask=0.50,
        max_best_ask=0.95,
        spot_filter_enabled=spot_filter_enabled,
        min_spot_minus_strike_btc=5.0,
        max_spot_minus_strike_btc=23.0,
    )
    tracker = BuyArbTracker(cfg)
    tracker.record_asks(t_minus_s=5.0, best_ask_yes=0.60, best_ask_no=0.40)
    tracker.record_asks(t_minus_s=4.0, best_ask_yes=0.65, best_ask_no=0.40)
    tracker.record_asks(t_minus_s=3.0, best_ask_yes=0.70, best_ask_no=0.40)
    return tracker


def test_spot_ok_yes_and_no_ranges() -> None:
    assert spot_ok_for_buy1_outcome(10.0, "YES", min_spot=5.0, max_spot=23.0)
    assert spot_ok_for_buy1_outcome(5.0, "YES", min_spot=5.0, max_spot=23.0)
    assert not spot_ok_for_buy1_outcome(4.9, "YES", min_spot=5.0, max_spot=23.0)
    assert not spot_ok_for_buy1_outcome(23.1, "YES", min_spot=5.0, max_spot=23.0)

    assert spot_ok_for_buy1_outcome(-10.0, "NO", min_spot=5.0, max_spot=23.0)
    assert spot_ok_for_buy1_outcome(-5.0, "NO", min_spot=5.0, max_spot=23.0)
    assert not spot_ok_for_buy1_outcome(-4.9, "NO", min_spot=5.0, max_spot=23.0)
    assert not spot_ok_for_buy1_outcome(-23.1, "NO", min_spot=5.0, max_spot=23.0)


def test_buy1_without_spot_filter_ignores_spot() -> None:
    tracker = _rising_tracker(spot_filter_enabled=False)
    assert (
        tracker.evaluate_buy1(
            t_minus_s=3.0,
            best_ask_yes=0.70,
            best_ask_no=0.40,
            spot_minus_strike_btc=1.0,
        )
        == "YES"
    )


def test_buy1_spot_filter_blocks_yes_outside_range() -> None:
    tracker = _rising_tracker(spot_filter_enabled=True)
    assert (
        tracker.evaluate_buy1(
            t_minus_s=3.0,
            best_ask_yes=0.70,
            best_ask_no=0.40,
            spot_minus_strike_btc=2.0,
        )
        is None
    )
    assert (
        tracker.evaluate_buy1(
            t_minus_s=3.0,
            best_ask_yes=0.70,
            best_ask_no=0.40,
            spot_minus_strike_btc=12.0,
        )
        == "YES"
    )


def test_buy1_spot_filter_requires_no_side_negative_range() -> None:
    cfg = BuyArbConfig(
        buy1_enabled=True,
        symbol_enabled=True,
        t_minus_max_s=10.0,
        consecutive_ticks=3,
        min_best_ask=0.50,
        max_best_ask=0.95,
        spot_filter_enabled=True,
        min_spot_minus_strike_btc=5.0,
        max_spot_minus_strike_btc=23.0,
    )
    tracker = BuyArbTracker(cfg)
    tracker.record_asks(t_minus_s=5.0, best_ask_yes=0.40, best_ask_no=0.60)
    tracker.record_asks(t_minus_s=4.0, best_ask_yes=0.40, best_ask_no=0.65)
    tracker.record_asks(t_minus_s=3.0, best_ask_yes=0.40, best_ask_no=0.70)
    assert (
        tracker.evaluate_buy1(
            t_minus_s=3.0,
            best_ask_yes=0.40,
            best_ask_no=0.70,
            spot_minus_strike_btc=12.0,
        )
        is None
    )
    assert (
        tracker.evaluate_buy1(
            t_minus_s=3.0,
            best_ask_yes=0.40,
            best_ask_no=0.70,
            spot_minus_strike_btc=-12.0,
        )
        == "NO"
    )
