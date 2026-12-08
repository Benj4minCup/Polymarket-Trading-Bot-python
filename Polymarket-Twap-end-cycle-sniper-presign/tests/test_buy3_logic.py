"""Buy3 ask-band entry gate."""

from __future__ import annotations

from polybot5m.buy3_logic import Buy3Config, Buy3Tracker


def _tracker(**kwargs: object) -> Buy3Tracker:
    cfg = Buy3Config(enabled=True, **{k: v for k, v in kwargs.items() if k in Buy3Config.__dataclass_fields__})
    return Buy3Tracker(cfg)


def test_in_window_picks_higher_ask_when_both_qualify() -> None:
    t = _tracker()
    assert t.evaluate(t_minus_s=95.0, best_ask_yes=0.75, best_ask_no=0.80) == "NO"


def test_in_window_picks_only_qualifying_side() -> None:
    t = _tracker()
    assert t.evaluate(t_minus_s=95.0, best_ask_yes=0.55, best_ask_no=0.70) == "NO"
    assert t.evaluate(t_minus_s=95.0, best_ask_yes=0.65, best_ask_no=0.95) == "YES"


def test_outside_window_does_not_fire() -> None:
    t = _tracker()
    assert t.evaluate(t_minus_s=100.0, best_ask_yes=0.70, best_ask_no=0.30) == "YES"
    assert t.evaluate(t_minus_s=90.0, best_ask_yes=0.70, best_ask_no=0.30) is None
    assert t.evaluate(t_minus_s=50.0, best_ask_yes=0.70, best_ask_no=0.30) is None


def test_max_buy3s_per_slug_and_freeze() -> None:
    t = _tracker(max_buy3s_per_slug=1)
    t.on_buy_submitted("NO")
    assert t.evaluate(t_minus_s=95.0, best_ask_yes=0.70, best_ask_no=0.70) is None
    t.freeze_slug()
    assert t.active is False


def test_spot_cl_disabled_ignores_signals() -> None:
    t = _tracker(spot_cl_compare_enabled=False)
    assert (
        t.evaluate(
            t_minus_s=95.0,
            best_ask_yes=0.65,
            best_ask_no=0.36,
            spot_minus_strike_btc=-0.57,
            cl_btc_minus_twap_60s=-3.49,
        )
        == "YES"
    )


def test_yes_requires_both_signals_above_threshold() -> None:
    t = _tracker(
        spot_cl_compare_enabled=True,
        spot_cl_threshold_yes=1.0,
        spot_cl_threshold_no=-1.0,
    )
    # Both below yes threshold → YES blocked; NO blocked too (-0.57 > -1).
    assert (
        t.evaluate(
            t_minus_s=95.0,
            best_ask_yes=0.65,
            best_ask_no=0.36,
            spot_minus_strike_btc=-0.57,
            cl_btc_minus_twap_60s=-3.49,
        )
        is None
    )
    # Both above yes threshold → YES qualifies.
    assert (
        t.evaluate(
            t_minus_s=95.0,
            best_ask_yes=0.65,
            best_ask_no=0.36,
            spot_minus_strike_btc=1.57,
            cl_btc_minus_twap_60s=3.49,
        )
        == "YES"
    )


def test_no_requires_both_signals_below_negative_threshold() -> None:
    t = _tracker(
        spot_cl_compare_enabled=True,
        spot_cl_threshold_yes=1.0,
        spot_cl_threshold_no=-1.0,
    )
    # Both above yes threshold → NO blocked.
    assert (
        t.evaluate(
            t_minus_s=95.0,
            best_ask_yes=0.36,
            best_ask_no=0.65,
            spot_minus_strike_btc=1.57,
            cl_btc_minus_twap_60s=3.49,
        )
        is None
    )
    # One signal above no threshold → NO blocked.
    assert (
        t.evaluate(
            t_minus_s=95.0,
            best_ask_yes=0.36,
            best_ask_no=0.65,
            spot_minus_strike_btc=-0.57,
            cl_btc_minus_twap_60s=-3.49,
        )
        is None
    )
    # Both below no threshold → NO qualifies.
    assert (
        t.evaluate(
            t_minus_s=95.0,
            best_ask_yes=0.36,
            best_ask_no=0.65,
            spot_minus_strike_btc=-1.57,
            cl_btc_minus_twap_60s=-3.49,
        )
        == "NO"
    )


def test_spot_cl_falls_back_to_other_side_when_both_in_band() -> None:
    t = _tracker(
        spot_cl_compare_enabled=True,
        spot_cl_threshold_yes=1.0,
        spot_cl_threshold_no=-1.0,
    )
    # YES would win on ask, but bearish sms+cl → buy NO.
    assert (
        t.evaluate(
            t_minus_s=95.0,
            best_ask_yes=0.80,
            best_ask_no=0.70,
            spot_minus_strike_btc=-1.57,
            cl_btc_minus_twap_60s=-3.49,
        )
        == "NO"
    )
    # NO would win on ask, but bullish sms+cl → buy YES.
    assert (
        t.evaluate(
            t_minus_s=95.0,
            best_ask_yes=0.70,
            best_ask_no=0.80,
            spot_minus_strike_btc=1.57,
            cl_btc_minus_twap_60s=3.49,
        )
        == "YES"
    )


def test_mixed_spot_cl_signals_do_not_qualify_either_side() -> None:
    t = _tracker(
        spot_cl_compare_enabled=True,
        spot_cl_threshold_yes=1.0,
        spot_cl_threshold_no=-1.0,
    )
    assert (
        t.evaluate(
            t_minus_s=95.0,
            best_ask_yes=0.65,
            best_ask_no=0.36,
            spot_minus_strike_btc=-0.57,
            cl_btc_minus_twap_60s=3.49,
        )
        is None
    )
