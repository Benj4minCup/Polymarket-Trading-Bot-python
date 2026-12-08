"""Tests for Buy1 inf_btc magnitude-streak trigger."""

from __future__ import annotations

from polybot5m.buy1_logic import Buy1Config, Buy1Tracker


def _tracker(**kwargs) -> Buy1Tracker:
    defaults = dict(
        enabled=True,
        t_minus_max_s=290.0,
        t_minus_min_s=15.0,
        consecutive_ticks=4,
        yes_min_inf_btc=0.6,
        no_max_inf_btc=-0.6,
        min_best_ask=0.2,
        max_best_ask=0.8,
        max_buys_per_slug=1,
    )
    defaults.update(kwargs)
    return Buy1Tracker(Buy1Config(**defaults))


def _eval(
    t: Buy1Tracker,
    *,
    t_minus_s: float,
    inf_btc: float,
    best_ask_yes: float = 0.50,
    best_ask_no: float = 0.50,
):
    return t.evaluate(
        t_minus_s=t_minus_s,
        inf_btc=inf_btc,
        best_ask_yes=best_ask_yes,
        best_ask_no=best_ask_no,
    )


def test_yes_trigger_on_rising_abs_above_threshold() -> None:
    t = _tracker()
    assert _eval(t, t_minus_s=100.0, inf_btc=0.61) is None
    assert _eval(t, t_minus_s=99.0, inf_btc=0.70) is None
    assert _eval(t, t_minus_s=98.0, inf_btc=0.80) is None
    assert _eval(t, t_minus_s=97.0, inf_btc=0.90) == "YES"


def test_no_trigger_on_rising_abs_below_threshold() -> None:
    t = _tracker()
    assert _eval(t, t_minus_s=100.0, inf_btc=-0.61) is None
    assert _eval(t, t_minus_s=99.0, inf_btc=-0.70) is None
    assert _eval(t, t_minus_s=98.0, inf_btc=-0.80) is None
    assert _eval(t, t_minus_s=97.0, inf_btc=-0.90) == "NO"


def test_blocks_when_abs_not_strictly_rising() -> None:
    t = _tracker()
    _eval(t, t_minus_s=100.0, inf_btc=0.61)
    _eval(t, t_minus_s=99.0, inf_btc=0.80)
    _eval(t, t_minus_s=98.0, inf_btc=0.75)  # abs drop
    assert _eval(t, t_minus_s=97.0, inf_btc=0.90) is None


def test_outside_window_resets_history() -> None:
    t = _tracker()
    _eval(t, t_minus_s=100.0, inf_btc=0.61)
    _eval(t, t_minus_s=99.0, inf_btc=0.70)
    _eval(t, t_minus_s=98.0, inf_btc=0.80)
    assert _eval(t, t_minus_s=10.0, inf_btc=0.95) is None  # below min
    assert _eval(t, t_minus_s=100.0, inf_btc=0.61) is None
    assert _eval(t, t_minus_s=99.0, inf_btc=0.70) is None
    assert _eval(t, t_minus_s=98.0, inf_btc=0.80) is None
    assert _eval(t, t_minus_s=97.0, inf_btc=0.90) == "YES"


def test_one_buy_per_slug() -> None:
    t = _tracker()
    assert _eval(t, t_minus_s=100.0, inf_btc=0.61) is None
    assert _eval(t, t_minus_s=99.0, inf_btc=0.70) is None
    assert _eval(t, t_minus_s=98.0, inf_btc=0.80) is None
    assert _eval(t, t_minus_s=97.0, inf_btc=0.90) == "YES"
    t.on_buy_submitted("YES")
    assert _eval(t, t_minus_s=96.0, inf_btc=0.61) is None
    assert _eval(t, t_minus_s=95.0, inf_btc=0.70) is None
    assert _eval(t, t_minus_s=94.0, inf_btc=0.80) is None
    assert _eval(t, t_minus_s=93.0, inf_btc=0.99) is None


def test_disabled() -> None:
    t = _tracker(enabled=False)
    assert _eval(t, t_minus_s=100.0, inf_btc=0.61) is None
    assert _eval(t, t_minus_s=99.0, inf_btc=0.70) is None
    assert _eval(t, t_minus_s=98.0, inf_btc=0.80) is None
    assert _eval(t, t_minus_s=97.0, inf_btc=0.90) is None


def test_yes_blocked_when_any_streak_ask_outside_range() -> None:
    t = _tracker()
    assert _eval(t, t_minus_s=100.0, inf_btc=0.61, best_ask_yes=0.50) is None
    assert _eval(t, t_minus_s=99.0, inf_btc=0.70, best_ask_yes=0.50) is None
    assert _eval(t, t_minus_s=98.0, inf_btc=0.80, best_ask_yes=0.50) is None
    # final tick ask out of range
    assert _eval(t, t_minus_s=97.0, inf_btc=0.90, best_ask_yes=0.85) is None


def test_yes_blocked_when_mid_streak_ask_outside_range() -> None:
    t = _tracker()
    assert _eval(t, t_minus_s=100.0, inf_btc=0.61, best_ask_yes=0.50) is None
    assert _eval(t, t_minus_s=99.0, inf_btc=0.70, best_ask_yes=0.15) is None  # below min
    assert _eval(t, t_minus_s=98.0, inf_btc=0.80, best_ask_yes=0.50) is None
    assert _eval(t, t_minus_s=97.0, inf_btc=0.90, best_ask_yes=0.50) is None


def test_no_requires_no_ask_in_range_all_ticks() -> None:
    t = _tracker()
    assert _eval(t, t_minus_s=100.0, inf_btc=-0.61, best_ask_no=0.40) is None
    assert _eval(t, t_minus_s=99.0, inf_btc=-0.70, best_ask_no=0.45) is None
    assert _eval(t, t_minus_s=98.0, inf_btc=-0.80, best_ask_no=0.50) is None
    assert _eval(t, t_minus_s=97.0, inf_btc=-0.90, best_ask_no=0.55) == "NO"


def test_position_lock_blocks_buy1() -> None:
    t = _tracker(max_buys_per_slug=5)
    t.lock_position()
    assert t.position_locked is True
    assert _eval(t, t_minus_s=100.0, inf_btc=0.61) is None
    assert _eval(t, t_minus_s=99.0, inf_btc=0.70) is None
    assert _eval(t, t_minus_s=98.0, inf_btc=0.80) is None
    assert _eval(t, t_minus_s=97.0, inf_btc=0.90) is None
    t.unlock_position()
    assert t.position_locked is False
    assert _eval(t, t_minus_s=100.0, inf_btc=0.61) is None
    assert _eval(t, t_minus_s=99.0, inf_btc=0.70) is None
    assert _eval(t, t_minus_s=98.0, inf_btc=0.80) is None
    assert _eval(t, t_minus_s=97.0, inf_btc=0.90) == "YES"
