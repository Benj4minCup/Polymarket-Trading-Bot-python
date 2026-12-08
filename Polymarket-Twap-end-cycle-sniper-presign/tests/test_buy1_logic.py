"""Buy1 reversal entry gate."""

from __future__ import annotations

from polybot5m.buy1_logic import Buy1Config, Buy1Tracker


def _tracker(**kwargs: object) -> Buy1Tracker:
    cfg = Buy1Config(
        enabled=True,
        lookback_ticks=5,
        spot_abs_max=20.0,
        twap_vs_spot_mult=3.0,
        **{k: v for k, v in kwargs.items() if k in Buy1Config.__dataclass_fields__},
    )
    return Buy1Tracker(cfg)


def _feed_yes_reversal(
    t: Buy1Tracker,
    *,
    yes_asks: list[float],
    t_minus_s: float = 30.0,
    sms: float = -10.0,
    cl: float = 35.0,
) -> str | None:
    """sms < 0 → YES reversal; cl opposite sign and |cl| > mult * |sms|."""
    last = None
    no_ask = 0.65
    for ay in yes_asks:
        last = t.evaluate(
            t_minus_s=t_minus_s,
            spot_minus_strike_btc=sms,
            cl_btc_minus_twap_60s=cl,
            best_ask_yes=ay,
            best_ask_no=no_ask,
        )
    return last


def test_target_ask_band_inclusive() -> None:
    t = _tracker(min_best_ask=0.30, max_best_ask=0.50)
    asks = [0.32, 0.34, 0.36, 0.38, 0.40, 0.50]
    assert _feed_yes_reversal(t, yes_asks=asks) == "YES"

    t2 = _tracker(min_best_ask=0.30, max_best_ask=0.50)
    assert _feed_yes_reversal(t2, yes_asks=[0.32, 0.34, 0.36, 0.38, 0.40, 0.51]) is None

    t3 = _tracker(min_best_ask=0.30, max_best_ask=0.50)
    assert _feed_yes_reversal(t3, yes_asks=[0.22, 0.24, 0.26, 0.27, 0.28, 0.29]) is None
