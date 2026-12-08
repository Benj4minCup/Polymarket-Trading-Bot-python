"""Chainlink mid/ref spot for cl_* log lines — Data Streams + RTDS fallback."""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from polybot5m.constants import POLYMARKET_RTDS_WS_URL
from polybot5m.data.chainlink_twap_feed import (
    KNOWN_MID_PRICE_FEED_IDS,
    chainlink_streams_auth_disabled,
    probe_chainlink_streams_access,
    run_chainlink_twap_feed,
)
from polybot5m.data.polymarket_rtds_feed import run_polymarket_rtds_chainlink_spot_feeds

log = logging.getLogger(__name__)

FAILOVER_STALE_S = 25.0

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
    rtds_ws_url: str = POLYMARKET_RTDS_WS_URL,
    failover_stale_s: float = FAILOVER_STALE_S,
) -> None:
    """Start cl_* spot feeds: Chainlink Data Streams primary, RTDS fallback.

    When Chainlink credentials are missing or the paid stream is down/expired,
    Polymarket RTDS ``crypto_prices_chainlink`` keeps ``chainlink_spot_store`` live.
    """
    uid = (user_id or "").strip()
    sec = (secret or "").strip()
    syms = sorted({str(s).lower().strip() for s in symbols if s})
    if not syms:
        await stop_event.wait()
        return

    stale_limit = max(8.0, float(failover_stale_s or FAILOVER_STALE_S))
    primary_meta: dict[str, Any] = {}
    tasks: list[asyncio.Task[Any]] = []

    has_chainlink = bool(uid and sec) and not chainlink_streams_auth_disabled()
    started_chainlink: list[str] = []

    if has_chainlink:
        probe_sym = syms[0]
        probe_feed_id = resolve_mid_price_feed_id(probe_sym, mid_price_feed_ids)
        if not probe_feed_id:
            has_chainlink = False
            log.warning("Chainlink mid feed ID missing for probe symbol %s", probe_sym)
        elif not await probe_chainlink_streams_access(
            feed_id=probe_feed_id,
            user_id=uid,
            secret=sec,
            rest_url=rest_url,
        ):
            has_chainlink = False
            if chainlink_streams_auth_disabled():
                log.info(
                    "Chainlink spot (cl_*): RTDS primary (Data Streams unauthorized) symbols=%s",
                    syms,
                )
            else:
                log.warning(
                    "Chainlink spot probe failed for %s — cl_* via RTDS fallback only",
                    probe_sym,
                )

    if has_chainlink:
        for sym in syms:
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
                        meta_store=primary_meta,
                        rest_url=rest_url,
                        ws_url=ws_url,
                        prefer_ws=prefer_ws,
                    ),
                    name=f"chainlink-spot-{sym}",
                )
            )
            started_chainlink.append(sym)
        if started_chainlink:
            log.info("Chainlink spot feeds started: %s", started_chainlink)
        else:
            has_chainlink = False
            log.warning("Chainlink spot feeds unavailable — using RTDS only")

    if not has_chainlink:
        if not (uid and sec) and not chainlink_streams_auth_disabled():
            log.info(
                "Chainlink spot (cl_*): RTDS primary (no Data Streams creds) symbols=%s",
                syms,
            )
        await run_polymarket_rtds_chainlink_spot_feeds(
            syms,
            price_store=price_store,
            stop_event=stop_event,
            meta_store=primary_meta,
            ws_url=rtds_ws_url,
            write_only_if_stale=False,
        )
        return

    log.info(
        "Chainlink spot (cl_*): Data Streams primary + RTDS fallback symbols=%s",
        started_chainlink,
    )
    tasks.append(
        asyncio.create_task(
            run_polymarket_rtds_chainlink_spot_feeds(
                syms,
                price_store=price_store,
                stop_event=stop_event,
                meta_store=primary_meta,
                ws_url=rtds_ws_url,
                write_only_if_stale=True,
                primary_meta_store=primary_meta,
                primary_stale_s=stale_limit,
            ),
            name="chainlink-spot-rtds-fallback",
        )
    )

    try:
        await asyncio.gather(*tasks)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
