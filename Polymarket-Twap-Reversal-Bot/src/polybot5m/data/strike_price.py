"""Epoch strike (target) vs spot — Polymarket Price to Beat, exchange kline fallback."""

from __future__ import annotations

import logging
from typing import Literal

from polybot5m.data.binance_feed import asset_to_product_id
from polybot5m.data.binance_feed import fetch_candle_open as fetch_binance_candle_open
from polybot5m.data.bybit_feed import fetch_candle_open as fetch_bybit_candle_open

log = logging.getLogger(__name__)

# Assets without a Binance spot USDT pair — use Bybit for kline strike fallback.
_BYBIT_STRIKE_ASSETS = frozenset({"hype"})

StrikeSource = Literal["polymarket", "binance", "bybit", "live_spot", "none"]


async def fetch_epoch_strike(
    asset: str,
    epoch_unix: int,
    price_store: dict[str, float],
    provider: str,
    interval_secs: int,
    market_slug: str = "",
    *,
    allow_exchange_fallback: bool = True,
    return_source: bool = False,
) -> float | tuple[float, StrikeSource]:
    """Strike at epoch: Polymarket Price to Beat (TWAP open); else exchange kline; else live spot.

    Polymarket's crypto-price ``openPrice`` is often null for a few seconds after
    the window opens; the fetch waits/retries before falling back. Binance/Bybit
    kline open is NOT the UI Price to Beat — only use it when Polymarket never
    publishes ``openPrice``.
    """
    product_id = asset_to_product_id(asset)
    asset_key = str(asset or "").lower().strip()
    p = (provider or "polymarket").lower().strip()

    def _out(price: float, source: StrikeSource) -> float | tuple[float, StrikeSource]:
        if return_source:
            return float(price), source
        return float(price)

    if market_slug and p in ("polymarket", "binance", "bybit", ""):
        from polybot5m.data.polymarket_strike import fetch_price_to_beat

        try:
            pm = await fetch_price_to_beat(
                slug=market_slug,
                symbol=asset_key,
                epoch_unix=int(epoch_unix or 0),
                interval_secs=int(interval_secs or 0),
            )
        except Exception as e:
            log.warning("Polymarket Price to Beat fetch failed for %s: %s", market_slug, e)
            pm = None
        if pm is not None and pm > 0:
            log.info(
                "Using Polymarket Price to Beat as strike for %s slug=%s → %.10f",
                asset,
                market_slug,
                pm,
            )
            return _out(pm, "polymarket")
        if p == "polymarket":
            log.warning(
                "Polymarket priceToBeat empty for %s slug=%s — %s",
                asset,
                market_slug,
                "trying exchange kline" if allow_exchange_fallback else "no exchange fallback",
            )
            if not allow_exchange_fallback:
                return _out(0.0, "none")

    if not allow_exchange_fallback and p == "polymarket":
        return _out(0.0, "none")

    use_bybit = asset_key in _BYBIT_STRIKE_ASSETS
    try:
        if use_bybit:
            open_price = await fetch_bybit_candle_open(
                product_id, epoch_unix, granularity=interval_secs
            )
            venue: StrikeSource = "bybit"
            venue_label = "Bybit"
        else:
            open_price = await fetch_binance_candle_open(
                product_id, epoch_unix, granularity=interval_secs
            )
            venue = "binance"
            venue_label = "Binance"
        if open_price and open_price > 0:
            log.warning(
                "Using %s kline open as strike fallback for %s@%s (not Polymarket Price to Beat)",
                venue_label,
                asset,
                epoch_unix,
            )
            return _out(open_price, venue)
    except Exception as e:
        log.warning("Exchange kline strike failed for %s: %s", asset, e)

    fallback = price_store.get(product_id, 0.0)
    if fallback and fallback > 0:
        return _out(fallback, "live_spot")
    return _out(0.0, "none")
