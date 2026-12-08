"""Risk3 post-Buy1 hedge gate."""

from __future__ import annotations

from polybot5m.risk3_logic import Risk3Config, Risk3Tracker


def _tracker(**kwargs: object) -> Risk3Tracker:
    cfg = Risk3Config(
        enabled=True,
        **{k: v for k, v in kwargs.items() if k in Risk3Config.__dataclass_fields__},
    )
    return Risk3Tracker(cfg)


def _asks_yes_buy1(*, opp: float = 0.10) -> dict[str, float]:
    return {"best_ask_yes": 0.9, "best_ask_no": opp}


def _asks_no_buy1(*, opp: float = 0.10) -> dict[str, float]:
    return {"best_ask_yes": opp, "best_ask_no": 0.9}


def test_inactive_until_buy1_submitted() -> None:
    t = _tracker()
    t.on_monitor_tick_start()
    assert (
        t.evaluate(
            d_cb_btc=-1.0,
            cl_btc_minus_twap_60s=2.0,
            **_asks_yes_buy1(),
        )
        is None
    )


def test_deferred_on_buy1_tick() -> None:
    t = _tracker()
    t.on_buy1_submitted("YES", 50.0)
    assert (
        t.evaluate(
            d_cb_btc=-10.0,
            cl_btc_minus_twap_60s=2.0,
            **_asks_yes_buy1(),
        )
        is None
    )


def test_yes_buy1_hedges_no_when_d_cb_at_or_below_threshold() -> None:
    t = _tracker()
    t.on_buy1_submitted("YES", 50.0)
    t.on_monitor_tick_start()
    # T = -0.5 * 2 = -1.0; need d <= -1
    assert (
        t.evaluate(
            d_cb_btc=-1.0,
            cl_btc_minus_twap_60s=2.0,
            **_asks_yes_buy1(),
        )
        == "NO"
    )
    t2 = _tracker()
    t2.on_buy1_submitted("YES", 50.0)
    t2.on_monitor_tick_start()
    assert (
        t2.evaluate(
            d_cb_btc=-1.0001,
            cl_btc_minus_twap_60s=2.0,
            **_asks_yes_buy1(),
        )
        == "NO"
    )
    t3 = _tracker()
    t3.on_buy1_submitted("YES", 50.0)
    t3.on_monitor_tick_start()
    assert (
        t3.evaluate(
            d_cb_btc=-0.9999,
            cl_btc_minus_twap_60s=2.0,
            **_asks_yes_buy1(),
        )
        is None
    )


def test_no_buy1_hedges_yes_when_d_cb_at_or_above_threshold() -> None:
    t = _tracker()
    t.on_buy1_submitted("NO", 25.0)
    t.on_monitor_tick_start()
    assert (
        t.evaluate(
            d_cb_btc=-1.0,
            cl_btc_minus_twap_60s=2.0,
            **_asks_no_buy1(),
        )
        == "YES"
    )
    t2 = _tracker()
    t2.on_buy1_submitted("NO", 25.0)
    t2.on_monitor_tick_start()
    assert (
        t2.evaluate(
            d_cb_btc=-0.9999,
            cl_btc_minus_twap_60s=2.0,
            **_asks_no_buy1(),
        )
        == "YES"
    )
    t3 = _tracker()
    t3.on_buy1_submitted("NO", 25.0)
    t3.on_monitor_tick_start()
    assert (
        t3.evaluate(
            d_cb_btc=-1.0001,
            cl_btc_minus_twap_60s=2.0,
            **_asks_no_buy1(),
        )
        is None
    )


def test_yes_buy1_waits_for_opposite_ask_then_hedges() -> None:
    t = _tracker()
    t.on_buy1_submitted("YES", 50.0)
    t.on_monitor_tick_start()
    assert (
        t.evaluate(
            d_cb_btc=-5.0,
            cl_btc_minus_twap_60s=2.0,
            **_asks_yes_buy1(opp=0.06),
        )
        is None
    )
    assert t.armed is True
    assert t.waiting_for_ask is True
    assert (
        t.evaluate(
            d_cb_btc=0.0,
            cl_btc_minus_twap_60s=0.0,
            **_asks_yes_buy1(opp=0.0601),
        )
        == "NO"
    )


def test_opposite_ask_boundary_is_strict() -> None:
    t = _tracker()
    t.on_buy1_submitted("YES", 10.0)
    t.on_monitor_tick_start()
    assert (
        t.evaluate(
            d_cb_btc=-5.0,
            cl_btc_minus_twap_60s=2.0,
            **_asks_yes_buy1(opp=0.06),
        )
        is None
    )
    t2 = _tracker()
    t2.on_buy1_submitted("YES", 10.0)
    t2.on_monitor_tick_start()
    assert (
        t2.evaluate(
            d_cb_btc=-5.0,
            cl_btc_minus_twap_60s=2.0,
            **_asks_yes_buy1(opp=0.0601),
        )
        == "NO"
    )


def test_skips_when_cl_twap_missing() -> None:
    t = _tracker()
    t.on_buy1_submitted("YES", 10.0)
    t.on_monitor_tick_start()
    assert (
        t.evaluate(
            d_cb_btc=-5.0,
            cl_btc_minus_twap_60s=None,
            **_asks_yes_buy1(),
        )
        is None
    )


def test_only_one_hedge_per_buy1() -> None:
    t = _tracker()
    t.on_buy1_submitted("YES", 10.0)
    t.on_monitor_tick_start()
    assert (
        t.evaluate(
            d_cb_btc=-5.0,
            cl_btc_minus_twap_60s=2.0,
            **_asks_yes_buy1(),
        )
        == "NO"
    )
    t.on_hedge_submitted()
    assert (
        t.evaluate(
            d_cb_btc=-10.0,
            cl_btc_minus_twap_60s=2.0,
            **_asks_yes_buy1(),
        )
        is None
    )


def test_peer_frozen_blocks_eval() -> None:
    t = _tracker()
    t.on_buy1_submitted("YES", 10.0)
    t.on_monitor_tick_start()
    t.freeze_for_peer_risk()
    assert (
        t.evaluate(
            d_cb_btc=-10.0,
            cl_btc_minus_twap_60s=2.0,
            **_asks_yes_buy1(),
        )
        is None
    )
