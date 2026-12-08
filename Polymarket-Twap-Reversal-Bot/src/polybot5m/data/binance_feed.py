"""Binance — WebSocket ticker for spot; REST klines for epoch open (strike fallback)."""

from __future__ import annotations

import asyncio
import json
import logging

import aiohttp
import websockets

from polybot5m.constants import BINANCE_REST_URL, BINANCE_WS_BASE_URL

log = logging.getLogger(__name__)

READ_TIMEOUT = 10.0
PING_INTERVAL = 20.0
RECONNECT_BASE = 3.0
RECONNECT_MAX = 30.0


def asset_to_product_id(asset: str) -> str:
    """Price-store key (BTC-USD style)."""
    return f"{asset.upper().strip()}-USD"


def product_id_to_binance_symbol(product_id: str) -> str:
    """Map BTC-USD → btcusdt."""
    p = product_id.upper().replace("-", "").replace("_", "").strip()
    if p.endswith("USDT"):
        return p.lower()
    if p.endswith("USD"):
        return f"{p[:-3].lower()}usdt"
    return f"{p.lower()}usdt"


def _combined_stream_url(symbols: list[str]) -> str:
    streams = "/".join(f"{s}@ticker" for s in symbols)
    return f"{BINANCE_WS_BASE_URL}/stream?streams={streams}"


def _interval_to_binance_kline(granularity_s: int) -> str:
    """Map epoch seconds to Binance kline interval string."""
    mapping = {
        60: "1m",
        180: "3m",
        300: "5m",
        900: "15m",
        1800: "30m",
        3600: "1h",
    }
    return mapping.get(int(granularity_s), "5m")


async def fetch_candle_open(
    product_id: str,
    epoch_unix: int,
    granularity: int = 300,
) -> float | None:
    """Open price of the Binance kline that starts at epoch_unix."""
    symbol = product_id_to_binance_symbol(product_id).upper()
    interval = _interval_to_binance_kline(granularity)
    url = f"{BINANCE_REST_URL}/api/v3/klines"
    params = {
        "symbol": symbol,
        "interval": interval,
        "startTime": int(epoch_unix) * 1000,
        "limit": 1,
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, params=params) as resp:
                resp.raise_for_status()
                body = await resp.json()
        if isinstance(body, list) and body:
            candle = body[0]
            # [openTime, open, high, low, close, ...]
            if isinstance(candle, list) and len(candle) > 1:
                return float(candle[1])
    except Exception as e:
        log.warning("Binance kline fetch failed for %s@%s: %s", product_id, epoch_unix, e)
    return None


async def run_binance_ws(
    product_ids: list[str],
    price_store: dict[str, float],
    stop_event: asyncio.Event,
    price_notify: asyncio.Event | None = None,
) -> None:
    """Subscribe to Binance 24hr ticker streams; write into price_store under product_ids."""
    key_by_symbol: dict[str, str] = {}
    binance_symbols: list[str] = []
    for pid in product_ids:
        sym = product_id_to_binance_symbol(pid)
        key_by_symbol[sym] = pid
        binance_symbols.append(sym)

    if not binance_symbols:
        log.warning("Binance WS: no symbols to subscribe")
        return

    reconnect_delay = RECONNECT_BASE
    url = _combined_stream_url(binance_symbols)

    while not stop_event.is_set():
        ws = None
        try:
            ws = await websockets.connect(
                url,
                ping_interval=PING_INTERVAL,
                ping_timeout=READ_TIMEOUT,
                close_timeout=5,
            )
            log.info("Binance WS connected: %s → %s", binance_symbols, list(product_ids))
            reconnect_delay = RECONNECT_BASE

            async for raw in ws:
                if stop_event.is_set():
                    break
                try:
                    msg = json.loads(raw) if isinstance(raw, str) else raw
                except (json.JSONDecodeError, TypeError):
                    continue
                if not isinstance(msg, dict):
                    continue
                data = msg.get("data") if "data" in msg else msg
                if not isinstance(data, dict):
                    continue
                symbol = str(data.get("s", "") or "").lower()
                price_s = data.get("c") or data.get("p") or ""
                store_key = key_by_symbol.get(symbol)
                if not store_key or not price_s:
                    continue
                try:
                    price_store[store_key] = float(price_s)
                    if price_notify is not None:
                        price_notify.set()
                except (ValueError, TypeError):
                    pass

        except asyncio.CancelledError:
            break
        except (websockets.ConnectionClosed, OSError, Exception) as e:
            if stop_event.is_set():
                break
            log.warning("Binance WS error: %s, reconnecting in %ss", e, reconnect_delay)
        finally:
            if ws is not None:
                try:
                    await asyncio.wait_for(ws.close(), timeout=2.0)
                except Exception:
                    pass

        if stop_event.is_set():
            break
        await asyncio.sleep(reconnect_delay)
        reconnect_delay = min(reconnect_delay * 2, RECONNECT_MAX)

    log.info("Binance WS stopped")
