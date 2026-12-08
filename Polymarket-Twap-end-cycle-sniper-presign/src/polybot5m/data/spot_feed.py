"""Resilient TWAP spot feeds: RTDS / Chainlink with reconnect + runtime failover."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from polybot5m.constants import CHAINLINK_REST_URL, CHAINLINK_WS_URL, POLYMARKET_RTDS_WS_URL
from polybot5m.data.chainlink_twap_feed import (
    chainlink_streams_auth_disabled,
    resolve_twap_feed_id,
    run_chainlink_twap_feed,
    run_chainlink_twap_loop,
)
from polybot5m.data.polymarket_rtds_feed import run_polymarket_rtds_twap_loop

log = logging.getLogger(__name__)

FAILOVER_STALE_S = 25.0
HEALTH_POLL_S = 2.0


def _last_price_age_s(meta_store: dict[str, Any], product_id: str) -> float | None:
    row = meta_store.get(product_id) if meta_store else None
    if not isinstance(row, dict):
        return None
    ts = row.get("last_price_ts")
    try:
        t = float(ts)
    except (TypeError, ValueError):
        return None
    if t <= 0:
        return None
    return max(0.0, time.time() - t)


def _active_source(meta_store: dict[str, Any], product_id: str) -> str:
    row = meta_store.get(product_id) if meta_store else None
    if isinstance(row, dict):
        return str(row.get("source") or "")
    return ""


async def run_twap_spot_with_failover(
    *,
    preferred: str,
    asset: str,
    window_seconds: int,
    product_id: str,
    price_store: dict[str, float],
    stop_event: asyncio.Event,
    meta_store: dict[str, Any] | None = None,
    # Chainlink (optional backup / primary)
    chainlink_user_id: str = "",
    chainlink_secret: str = "",
    chainlink_feed_id: str = "",
    chainlink_rest_url: str = CHAINLINK_REST_URL,
    chainlink_ws_url: str = CHAINLINK_WS_URL,
    chainlink_poll_interval_s: float = 1.0,
    chainlink_prefer_ws: bool = True,
    rtds_ws_url: str = POLYMARKET_RTDS_WS_URL,
    failover_stale_s: float = FAILOVER_STALE_S,
) -> None:
    """Run preferred TWAP feed; if stale, start the other as runtime backup.

    - preferred ``polymarket_rtds`` → RTDS primary, Chainlink backup (if creds)
    - preferred ``chainlink_twap`` → Chainlink primary, RTDS backup
    """
    meta: dict[str, Any] = meta_store if meta_store is not None else {}
    pref = (preferred or "polymarket_rtds").lower().strip()
    stale_limit = max(8.0, float(failover_stale_s or FAILOVER_STALE_S))
    has_chainlink = bool(
        (chainlink_user_id or "").strip()
        and (chainlink_secret or "").strip()
        and (chainlink_feed_id or "").strip()
    ) and not chainlink_streams_auth_disabled()

    primary_stop = asyncio.Event()
    backup_stop = asyncio.Event()
    primary_task: asyncio.Task | None = None
    backup_task: asyncio.Task | None = None
    backup_kind: str | None = None

    def _start_rtds(stop: asyncio.Event) -> asyncio.Task:
        return asyncio.create_task(
            run_polymarket_rtds_twap_loop(
                asset=asset,
                window_seconds=window_seconds,
                product_id=product_id,
                price_store=price_store,
                stop_event=stop,
                meta_store=meta,
                ws_url=rtds_ws_url,
            ),
            name=f"rtds-{product_id}",
        )

    def _start_chainlink(stop: asyncio.Event) -> asyncio.Task:
        if chainlink_prefer_ws:
            return asyncio.create_task(
                run_chainlink_twap_feed(
                    product_id=product_id,
                    feed_id=chainlink_feed_id,
                    user_id=chainlink_user_id,
                    secret=chainlink_secret,
                    price_store=price_store,
                    stop_event=stop,
                    poll_interval_s=chainlink_poll_interval_s,
                    meta_store=meta,
                    rest_url=chainlink_rest_url,
                    ws_url=chainlink_ws_url,
                    prefer_ws=True,
                ),
                name=f"chainlink-{product_id}",
            )
        return asyncio.create_task(
            run_chainlink_twap_loop(
                product_id=product_id,
                feed_id=chainlink_feed_id,
                user_id=chainlink_user_id,
                secret=chainlink_secret,
                price_store=price_store,
                stop_event=stop,
                poll_interval_s=chainlink_poll_interval_s,
                meta_store=meta,
                rest_url=chainlink_rest_url,
            ),
            name=f"chainlink-rest-{product_id}",
        )

    async def _stop_task(task: asyncio.Task | None, stop: asyncio.Event) -> None:
        stop.set()
        if task is None:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    try:
        if pref in ("chainlink_twap", "chainlink", "twap") and has_chainlink:
            primary_task = _start_chainlink(primary_stop)
            primary_kind = "chainlink"
        else:
            primary_task = _start_rtds(primary_stop)
            primary_kind = "rtds"
            if pref in ("chainlink_twap", "chainlink", "twap") and not has_chainlink:
                log.warning(
                    "Chainlink preferred but unavailable for %s — starting RTDS primary",
                    product_id,
                )

        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=HEALTH_POLL_S)
                break
            except asyncio.TimeoutError:
                pass

            age = _last_price_age_s(meta, product_id)
            src = _active_source(meta, product_id)
            unhealthy = age is None or age >= stale_limit

            if unhealthy and backup_task is None:
                # Start the other feed as backup.
                if primary_kind == "rtds" and has_chainlink:
                    backup_stop = asyncio.Event()
                    backup_task = _start_chainlink(backup_stop)
                    backup_kind = "chainlink"
                    log.warning(
                        "TWAP failover: RTDS stale (age=%s) for %s — starting Chainlink backup",
                        f"{age:.1f}s" if age is not None else "n/a",
                        product_id,
                    )
                elif primary_kind == "chainlink":
                    backup_stop = asyncio.Event()
                    backup_task = _start_rtds(backup_stop)
                    backup_kind = "rtds"
                    log.warning(
                        "TWAP failover: Chainlink stale (age=%s) for %s — starting RTDS backup",
                        f"{age:.1f}s" if age is not None else "n/a",
                        product_id,
                    )

            # If primary recovered and is actively feeding, stop backup.
            if (
                backup_task is not None
                and age is not None
                and age < stale_limit * 0.4
                and (
                    (primary_kind == "rtds" and src == "polymarket_rtds")
                    or (primary_kind == "chainlink" and src == "chainlink_twap")
                )
            ):
                log.info(
                    "TWAP failover: primary %s healthy again for %s — stopping %s backup",
                    primary_kind,
                    product_id,
                    backup_kind,
                )
                await _stop_task(backup_task, backup_stop)
                backup_task = None
                backup_kind = None

            # Restart primary if it crashed.
            if primary_task is not None and primary_task.done() and not stop_event.is_set():
                exc = primary_task.exception() if not primary_task.cancelled() else None
                log.warning(
                    "TWAP primary %s exited for %s (%s) — restarting",
                    primary_kind,
                    product_id,
                    exc or "cancelled/done",
                )
                primary_stop = asyncio.Event()
                primary_task = (
                    _start_chainlink(primary_stop)
                    if primary_kind == "chainlink"
                    else _start_rtds(primary_stop)
                )

    finally:
        await _stop_task(backup_task, backup_stop)
        await _stop_task(primary_task, primary_stop)


def resolve_chainlink_feed_for_asset(
    *,
    asset: str,
    window_seconds: int,
    twap_30s_feed_ids: dict[str, str] | None,
    twap_60s_feed_ids: dict[str, str] | None,
) -> str:
    return (
        resolve_twap_feed_id(
            symbol=asset,
            window_seconds=window_seconds,
            twap_30s_feed_ids=twap_30s_feed_ids,
            twap_60s_feed_ids=twap_60s_feed_ids,
        )
        or ""
    )
