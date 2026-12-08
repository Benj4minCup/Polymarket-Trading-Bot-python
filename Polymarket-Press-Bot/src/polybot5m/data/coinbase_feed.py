"""Coinbase — WebSocket ticker for display-only cb_* log lines."""

from __future__ import annotations

import asyncio
import json
import logging

import websockets

from polybot5m.constants import COINBASE_WS_URL

log = logging.getLogger(__name__)

READ_TIMEOUT = 10.0
PING_INTERVAL = 10.0
RECONNECT_BASE = 3.0
RECONNECT_MAX = 30.0


def asset_to_product_id(asset: str) -> str:
    return f"{asset.upper().strip()}-USD"


async def run_coinbase_ws(
    product_ids: list[str],
    price_store: dict[str, float],
    stop_event: asyncio.Event,
    price_notify: asyncio.Event | None = None,
) -> None:
    """Subscribe to Coinbase ticker channel and update price_store continuously."""
    ids = [str(p).strip() for p in product_ids if str(p).strip()]
    if not ids:
        log.warning("Coinbase WS: no symbols to subscribe")
        return

    reconnect_delay = RECONNECT_BASE

    while not stop_event.is_set():
        ws = None
        try:
            ws = await websockets.connect(
                COINBASE_WS_URL,
                ping_interval=PING_INTERVAL,
                ping_timeout=READ_TIMEOUT,
                close_timeout=5,
            )
            sub = json.dumps({
                "type": "subscribe",
                "channels": [{"name": "ticker", "product_ids": ids}],
            })
            await ws.send(sub)
            log.info("Coinbase WS connected: %s", ids)
            reconnect_delay = RECONNECT_BASE

            async for raw in ws:
                if stop_event.is_set():
                    break
                try:
                    data = json.loads(raw) if isinstance(raw, str) else raw
                except (json.JSONDecodeError, TypeError):
                    continue
                if not isinstance(data, dict):
                    continue
                if data.get("type") != "ticker":
                    continue
                pid = data.get("product_id", "")
                price_s = data.get("price", "")
                if not pid or not price_s:
                    continue
                try:
                    price_store[pid] = float(price_s)
                    if price_notify is not None:
                        price_notify.set()
                except (ValueError, TypeError):
                    pass

        except asyncio.CancelledError:
            break
        except (websockets.ConnectionClosed, OSError, Exception) as e:
            if stop_event.is_set():
                break
            log.warning("Coinbase WS error: %s, reconnecting in %ss", e, reconnect_delay)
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

    log.info("Coinbase WS stopped")
