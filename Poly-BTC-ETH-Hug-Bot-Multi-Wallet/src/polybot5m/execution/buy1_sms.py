"""Shared spot-minus-strike filters for hug buy1 entry (live + backtest)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from polybot5m.config import Buy1Config


@dataclass(frozen=True)
class Buy1SmsSnapshot:
    spot_minus_strike_btc: float | None = None
    averge_spot_minus_btc: float | None = None
    max_spot_minus_strike_btc: float | None = None
    min_spot_minus_strike_btc: float | None = None
    spot_minus_strike_eth: float | None = None


def buy1_sms_filters_pass(cfg: Buy1Config, side: str, snap: Buy1SmsSnapshot) -> bool:
    """Return True when SMS metrics pass configured filters for the buy side."""
    if not cfg.sms_filters_enabled:
        return True
    if (
        snap.spot_minus_strike_btc is None
        or snap.max_spot_minus_strike_btc is None
        or snap.min_spot_minus_strike_btc is None
        or snap.spot_minus_strike_eth is None
    ):
        return False
    sms_btc = float(snap.spot_minus_strike_btc)
    sms_eth = float(snap.spot_minus_strike_eth)
    max_btc = float(snap.max_spot_minus_strike_btc)
    min_btc = float(snap.min_spot_minus_strike_btc)
    avg_btc = snap.averge_spot_minus_btc
    side_u = str(side or "").upper()
    if side_u == "YES":
        if sms_btc < float(cfg.yes_spot_minus_strike_btc_min):
            return False
        if max_btc < float(cfg.yes_max_spot_minus_strike_btc_min):
            return False
        if avg_btc is None or float(avg_btc) < float(cfg.yes_averge_spot_minus_btc_min):
            return False
        if abs(sms_eth) > float(cfg.yes_abs_spot_minus_strike_eth_max):
            return False
        return True
    if side_u == "NO":
        if sms_btc > float(cfg.no_spot_minus_strike_btc_max):
            return False
        if min_btc > float(cfg.no_min_spot_minus_strike_btc_max):
            return False
        if avg_btc is None or float(avg_btc) > float(cfg.no_averge_spot_minus_btc_max):
            return False
        if abs(sms_eth) > float(cfg.no_abs_spot_minus_strike_eth_max):
            return False
        return True
    return False
