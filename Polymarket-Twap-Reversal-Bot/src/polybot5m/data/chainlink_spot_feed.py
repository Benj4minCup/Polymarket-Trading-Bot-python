"""Chainlink Data Streams mid/ref spot — display-only prices for cl_* log lines."""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from polybot5m.data.chainlink_twap_feed import (
    KNOWN_MID_PRICE_FEED_IDS,
    run_chainlink_twap_feed,
)

log = logging.getLogger(__name__)

# Default mid-price feed IDs (BTC/USD CEX mid, etc.) from Chainlink Streams catalog.
DEFAULT_MID_PRICE_FEED_IDS: dict[str, str] = {
    "btc": "0x00039d9e45394f473ab1f050a1b963e6b05351e52d71e507509ada0c95ed75b8",
    "eth": "0x000362205e10b3a147d02792eccee483dca6c7b44ecce7012cb8c6e0b68b3ae9",
    "sol": "0x0003b778d3f6b2ac4991302b89cb313f99a42467d6c9c5f96f57c29c0d2bc24f",
    "xrp": "0x0003c16c6aed42294f5cb4741f6e59ba2d728f0eae2eb9e6d3f555808c59fc45",
}


def asset_to_product_id(asset: str) -> str:
    return f"{asset.upper()}-USD"


def resolve_mid_price_feed_id(
    symbol: str,
    mid_price_feed_ids: dict[str, str] | None = None,
) -> str | None:
    """Feed ID for Chainlink mid/ref spot (NOT TWAP)."""
    sym = str(symbol or "").lower().strip()
    if not sym:
        return None
    if isinstance(mid_price_feed_ids, dict):
        candidate = (mid_price_feed_ids.get(sym) or "").strip()
        if candidate:
            return candidate
    for key in (
        f"CHAINLINK_MID_FEED_ID_{sym.upper()}",
        f"POLYBOT5M_PRICE_FEED__CHAINLINK__MID_PRICE_FEED_IDS__{sym.upper()}",
    ):
        env_val = (os.getenv(key) or "").strip()
        if env_val:
            return env_val
    return DEFAULT_MID_PRICE_FEED_IDS.get(sym)


def is_mid_price_feed_id(feed_id: str | None) -> bool:
    fid = (feed_id or "").strip().lower()
    return bool(fid) and fid in KNOWN_MID_PRICE_FEED_IDS


async def run_chainlink_spot_feeds(
    symbols: list[str],
    *,
    mid_price_feed_ids: dict[str, str] | None,
    user_id: str,
    secret: str,
    price_store: dict[str, float],
    stop_event: asyncio.Event,
    poll_interval_s: float = 1.0,
    rest_url: str = "https://api.dataengine.chain.link",
    ws_url: str = "wss://ws.dataengine.chain.link",
    prefer_ws: bool = True,
) -> None:
    """Start one Chainlink Data Streams feed per symbol into ``price_store``."""
    uid = (user_id or "").strip()
    sec = (secret or "").strip()
    if not uid or not sec:
        log.warning("Chainlink spot feeds skipped: missing streams_user_id/secret")
        await stop_event.wait()
        return

    tasks: list[asyncio.Task[Any]] = []
    started: list[str] = []
    for sym in sorted({str(s).lower().strip() for s in symbols if s}):
        feed_id = resolve_mid_price_feed_id(sym, mid_price_feed_ids)
        if not feed_id:
            log.warning("Chainlink mid feed ID missing for %s", sym)
            continue
        product_id = asset_to_product_id(sym)
        tasks.append(
            asyncio.create_task(
                run_chainlink_twap_feed(
                    product_id=product_id,
                    feed_id=feed_id,
                    user_id=uid,
                    secret=sec,
                    price_store=price_store,
                    stop_event=stop_event,
                    poll_interval_s=poll_interval_s,
                    rest_url=rest_url,
                    ws_url=ws_url,
                    prefer_ws=prefer_ws,
                ),
                name=f"chainlink-spot-{sym}",
            )
        )
        started.append(sym)

    if started:
        log.info("Chainlink spot feeds started: %s", started)
    else:
        log.warning("No Chainlink spot feeds started")
        await stop_event.wait()
        return

    try:
        await asyncio.gather(*tasks)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
