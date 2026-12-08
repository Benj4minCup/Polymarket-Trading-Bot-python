"""Risk3 mutual exclusivity with Risk1 and Risk2."""

from __future__ import annotations

from polybot5m.risk1_logic import Risk1Config, Risk1Tracker
from polybot5m.risk2_logic import Risk2Config, Risk2Tracker
from polybot5m.risk3_logic import Risk3Config, Risk3Tracker


def test_risk3_blocked_after_risk1_peer_freeze() -> None:
    r3 = Risk3Tracker(Risk3Config(enabled=True))
    r3.on_buy1_submitted("YES", 50.0)
    r3.on_monitor_tick_start()
    r3.freeze_for_peer_risk()
    assert not r3.active
    assert (
        r3.evaluate(
            d_cb_btc=-10.0,
            cl_btc_minus_twap_60s=2.0,
            best_ask_yes=0.9,
            best_ask_no=0.10,
        )
        is None
    )


def test_risk1_blocked_after_risk3_peer_freeze() -> None:
    r1 = Risk1Tracker(Risk1Config(enabled=True))
    r1.on_buy1_submitted("YES", 50.0)
    r1.freeze_for_peer_risk()
    assert r1.evaluate(d_cb_btc=-10.0, best_ask_yes=0.9, best_ask_no=0.09) is None


def test_risk2_blocked_after_risk3_peer_freeze() -> None:
    r2 = Risk2Tracker(Risk2Config(enabled=True))
    r2.on_buy1_submitted("YES", rem_yes=0.0, rem_no=0.0)
    r2.freeze_for_peer_risk()
    assert r2.evaluate(rem_yes=10.0, rem_no=0.0, best_bid_yes=0.1, best_bid_no=0.5) is None
