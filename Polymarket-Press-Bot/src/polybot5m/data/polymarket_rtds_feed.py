"""Polymarket RTDS — public WebSocket relay of Chainlink TWAP prices.

Recommended production path after Aug 4 2026 (no Chainlink credentials).
Docs: https://docs.polymarket.com/market-data/chainlink-twap

Reconnect: exponential backoff on disconnect; force reconnect when price updates
go stale (silent hang). Backoff resets only after a valid TWAP price is received.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import websockets

from polybot5m.constants import (
    POLYMARKET_RTDS_WS_URL,
    RTDS_TWAP_TOPIC_30S,
    RTDS_TWAP_TOPIC_60S,
)
from polybot5m.data.chainlink_twap_feed import e18_string_to_float

log = logging.getLogger(__name__)

PING_INTERVAL_S = 5.0
RECONNECT_BASE_S = 2.0
RECONNECT_MAX_S = 30.0
# No TWAP price for this long → treat socket as dead and reconnect.
STALE_TIMEOUT_S = 20.0


def asset_to_rtds_symbol(asset: str) -> str:
    """btc → btc/usd (lowercase slash form required by RTDS filters)."""
    a = str(asset or "").lower().strip()
    if "/" in a:
        return a
    return f"{a}/usd"


def rtds_topic_for_window(window_seconds: int) -> str:
    return RTDS_TWAP_TOPIC_30S if int(window_seconds) <= 30 else RTDS_TWAP_TOPIC_60S


def _parse_price(payload: dict[str, Any]) -> float | None:
    full = payload.get("full_accuracy_value")
    p = e18_string_to_float(full)
    if p is not None:
        return p
    return e18_string_to_float(payload.get("value"))


def _mark_meta(
    meta_store: dict[str, Any] | None,
    product_id: str,
    *,
    price: float | None = None,
    symbol: str = "",
    window_seconds: int = 0,
    observations_timestamp: Any = None,
    healthy: bool | None = None,
    reconnecting: bool | None = None,
) -> None:
    if meta_store is None:
        return
    row = dict(meta_store.get(product_id) or {})
    row["source"] = "polymarket_rtds"
    if symbol:
        row["symbol"] = symbol
    if window_seconds:
        row["window_seconds"] = int(window_seconds)
    if price is not None and price > 0:
        row["price"] = float(price)
        row["last_price_ts"] = time.time()
        row["healthy"] = True
        row["reconnecting"] = False
    if observations_timestamp is not None:
        row["observations_timestamp"] = observations_timestamp
    if healthy is not None:
        row["healthy"] = bool(healthy)
    if reconnecting is not None:
        row["reconnecting"] = bool(reconnecting)
    meta_store[product_id] = row


async def run_polymarket_rtds_twap_loop(
    *,
    asset: str,
    window_seconds: int,
    product_id: str,
    price_store: dict[str, float],
    stop_event: asyncio.Event,
    meta_store: dict[str, Any] | None = None,
    ws_url: str = POLYMARKET_RTDS_WS_URL,
    stale_timeout_s: float = STALE_TIMEOUT_S,
) -> None:
    """Subscribe to RTDS TWAP updates for one asset/window (auto-reconnect)."""
    symbol = asset_to_rtds_symbol(asset)
    topic = rtds_topic_for_window(window_seconds)
    # filters must be compact JSON with no spaces.
    filters = json.dumps({"symbol": symbol}, separators=(",", ":"))
    sub = {
        "action": "subscribe",
        "subscriptions": [
            {
                "topic": topic,
                "type": "update",
                "filters": filters,
            }
        ],
    }
    backoff = RECONNECT_BASE_S
    stale_limit = max(5.0, float(stale_timeout_s or STALE_TIMEOUT_S))

    while not stop_event.is_set():
        got_price = False
        _mark_meta(
            meta_store,
            product_id,
            symbol=symbol,
            window_seconds=window_seconds,
            reconnecting=True,
            healthy=False,
        )
        try:
            async with websockets.connect(
                ws_url,
                ping_interval=None,
                open_timeout=15,
                close_timeout=5,
                max_size=2**22,
            ) as ws:
                await ws.send(json.dumps(sub))
                log.info(
                    "RTDS TWAP subscribed topic=%s symbol=%s window=%ss",
                    topic,
                    symbol,
                    window_seconds,
                )
                last_ping = time.monotonic()
                last_price_mono = time.monotonic()

                while not stop_event.is_set():
                    now = time.monotonic()
                    if got_price and (now - last_price_mono) >= stale_limit:
                        log.warning(
                            "RTDS TWAP stale (no price %.1fs) symbol=%s — reconnecting",
                            now - last_price_mono,
                            symbol,
                        )
                        break

                    timeout = max(
                        0.5,
                        min(
                            PING_INTERVAL_S - (now - last_ping),
                            stale_limit - (now - last_price_mono) if got_price else PING_INTERVAL_S,
                        ),
                    )
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
                    except asyncio.TimeoutError:
                        await ws.send("PING")
                        last_ping = time.monotonic()
                        continue

                    if isinstance(raw, bytes):
                        raw = raw.decode("utf-8", errors="replace")
                    text = str(raw).strip()
                    if not text or text.upper() in ("PONG", "PING"):
                        continue
                    try:
                        msg = json.loads(text)
                    except json.JSONDecodeError:
                        continue

                    if isinstance(msg, dict) and msg.get("status") == "error":
                        log.warning("RTDS error: %s", msg)
                        # Pre-launch / bad topic — wait and reconnect later.
                        break

                    topic_msg = str(msg.get("topic") or "") if isinstance(msg, dict) else ""
                    if topic_msg and topic_msg != topic:
                        continue
                    payload = msg.get("payload") if isinstance(msg, dict) else None
                    if not isinstance(payload, dict):
                        continue
                    sym = str(payload.get("symbol") or "").lower().strip()
                    if sym and sym != symbol:
                        continue
                    price = _parse_price(payload)
                    if price is None:
                        continue
                    price_store[product_id] = float(price)
                    last_price_mono = time.monotonic()
                    got_price = True
                    backoff = RECONNECT_BASE_S
                    _mark_meta(
                        meta_store,
                        product_id,
                        price=float(price),
                        symbol=symbol,
                        window_seconds=window_seconds,
                        observations_timestamp=payload.get("timestamp"),
                    )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if stop_event.is_set():
                break
            log.warning("RTDS TWAP disconnected (%s); retry in %.1fs", e, backoff)

        if stop_event.is_set():
            break
        _mark_meta(
            meta_store,
            product_id,
            symbol=symbol,
            window_seconds=window_seconds,
            reconnecting=True,
            healthy=False,
        )
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=backoff)
        except asyncio.TimeoutError:
            pass
        backoff = min(RECONNECT_MAX_S, backoff * 1.7)
