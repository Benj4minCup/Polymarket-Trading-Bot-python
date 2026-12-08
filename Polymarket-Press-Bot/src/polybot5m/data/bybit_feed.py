"""Bybit spot — WebSocket ticker + REST klines (used for HYPE; not on Binance spot)."""

from __future__ import annotations

import asyncio
import json
import logging

import aiohttp
import websockets

from polybot5m.constants import BYBIT_REST_URL, BYBIT_WS_SPOT_URL

log = logging.getLogger(__name__)

READ_TIMEOUT = 10.0
PING_INTERVAL = 20.0
RECONNECT_BASE = 3.0
RECONNECT_MAX = 30.0


def product_id_to_bybit_symbol(product_id: str) -> str:
    """Map HYPE-USD → HYPEUSDT."""
    p = product_id.upper().replace("-", "").replace("_", "").strip()
    if p.endswith("USDT"):
        return p
    if p.endswith("USD"):
        return f"{p[:-3]}USDT"
    return f"{p}USDT"


def _interval_to_bybit_kline(granularity_s: int) -> str:
    """Map epoch seconds to Bybit spot kline interval (minutes as string)."""
    mapping = {
        60: "1",
        180: "3",
        300: "5",
        900: "15",
        1800: "30",
        3600: "60",
    }
    return mapping.get(int(granularity_s), "5")


async def fetch_candle_open(
    product_id: str,
    epoch_unix: int,
    granularity: int = 300,
) -> float | None:
    """Open price of the Bybit spot kline that starts at epoch_unix."""
    symbol = product_id_to_bybit_symbol(product_id)
    interval = _interval_to_bybit_kline(granularity)
    url = f"{BYBIT_REST_URL}/v5/market/kline"
    params = {
        "category": "spot",
        "symbol": symbol,
        "interval": interval,
        "start": int(epoch_unix) * 1000,
        "limit": 1,
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, params=params) as resp:
                resp.raise_for_status()
                body = await resp.json()
        result = body.get("result") if isinstance(body, dict) else None
        rows = result.get("list") if isinstance(result, dict) else None
        if isinstance(rows, list) and rows:
            candle = rows[0]
            # [startTime, open, high, low, close, volume, turnover]
            if isinstance(candle, list) and len(candle) > 1:
                return float(candle[1])
    except Exception as e:
        log.warning("Bybit kline fetch failed for %s@%s: %s", product_id, epoch_unix, e)
    return None


async def run_bybit_ws(
    product_ids: list[str],
    price_store: dict[str, float],
    stop_event: asyncio.Event,
    price_notify: asyncio.Event | None = None,
) -> None:
    """Subscribe to Bybit spot tickers; write into price_store under product_ids."""
    key_by_symbol: dict[str, str] = {}
    bybit_symbols: list[str] = []
    for pid in product_ids:
        sym = product_id_to_bybit_symbol(pid)
        key_by_symbol[sym] = pid
        bybit_symbols.append(sym)

    if not bybit_symbols:
        log.warning("Bybit WS: no symbols to subscribe")
        return

    reconnect_delay = RECONNECT_BASE
    args = [f"tickers.{s}" for s in bybit_symbols]

    while not stop_event.is_set():
        ws = None
        try:
            ws = await websockets.connect(
                BYBIT_WS_SPOT_URL,
                ping_interval=PING_INTERVAL,
                ping_timeout=READ_TIMEOUT,
                close_timeout=5,
            )
            await ws.send(json.dumps({"op": "subscribe", "args": args}))
            log.info("Bybit WS connected: %s → %s", bybit_symbols, list(product_ids))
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
                if msg.get("op") == "subscribe":
                    continue
                data = msg.get("data")
                rows: list[dict] = []
                if isinstance(data, dict):
                    rows = [data]
                elif isinstance(data, list):
                    rows = [r for r in data if isinstance(r, dict)]
                for row in rows:
                    symbol = str(row.get("symbol", "") or "").upper()
                    price_s = row.get("lastPrice") or row.get("usdIndexPrice") or ""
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
            log.warning("Bybit WS error: %s, reconnecting in %ss", e, reconnect_delay)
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

    log.info("Bybit WS stopped")
