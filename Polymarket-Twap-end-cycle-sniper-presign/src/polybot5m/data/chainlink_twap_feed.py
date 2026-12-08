"""Chainlink Data Streams TWAP — HMAC REST poll + WebSocket + V2/V3 report decode.

Polymarket crypto Up/Down resolution:
  5m markets  → 60s TWAP (from Aug 14 2026 UTC; was 30s)
  15m markets → 60s TWAP

Docs: https://docs.polymarket.com/market-data/chainlink-twap
WS:   https://docs.chain.link/data-streams/reference/data-streams-api/interface-ws

``run_chainlink_twap_feed`` prefers WebSocket with auto-reconnect and falls back
to REST polling while WS is down or stale.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
from typing import Any
from urllib.parse import urlencode

import aiohttp
import websockets

from polybot5m.constants import CHAINLINK_PRICE_DECIMALS, CHAINLINK_REST_URL, CHAINLINK_WS_URL

log = logging.getLogger(__name__)

# Known CEX mid / RefPrice stream IDs (NOT TWAP). Using these under twap_*_feed_ids
# mislabels mid-price as twap_30s/60s and diverges from Polymarket UI Current Price.
KNOWN_MID_PRICE_FEED_IDS: frozenset[str] = frozenset(
    {
        "0x00039d9e45394f473ab1f050a1b963e6b05351e52d71e507509ada0c95ed75b8",  # BTC/USD mid
        "0x000362205e10b3a147d02792eccee483dca6c7b44ecce7012cb8c6e0b68b3ae9",  # ETH/USD mid
        "0x0003b778d3f6b2ac4991302b89cb313f99a42467d6c9c5f96f57c29c0d2bc24f",  # SOL/USD mid
        "0x0003c16c6aed42294f5cb4741f6e59ba2d728f0eae2eb9e6d3f555808c59fc45",  # XRP/USD mid
    }
)

RECONNECT_BASE_S = 2.0
RECONNECT_MAX_S = 30.0
REST_BACKOFF_BASE_S = 0.5
REST_BACKOFF_MAX_S = 10.0
WS_STALE_TIMEOUT_S = 20.0
WS_PATH = "/api/v1/ws"
CHAINLINK_AUTH_HTTP = frozenset({401, 403})

# Set after HTTP 401/403 or WS auth rejection — skips further Data Streams calls this run.
_streams_auth_disabled = False
_logged_http_failures: set[str] = set()


def is_chainlink_auth_http_status(status: int) -> bool:
    return int(status) in CHAINLINK_AUTH_HTTP


def chainlink_streams_auth_disabled() -> bool:
    return _streams_auth_disabled


def reset_chainlink_streams_auth_state() -> None:
    """Test helper: clear session auth-disable and dedupe log keys."""
    global _streams_auth_disabled
    _streams_auth_disabled = False
    _logged_http_failures.clear()


def mark_chainlink_streams_auth_disabled(
    status: int,
    feed_id: str,
    body: str = "",
) -> None:
    """Disable paid Chainlink streams for this process; log the reason once."""
    global _streams_auth_disabled
    if _streams_auth_disabled:
        return
    _streams_auth_disabled = True
    log.warning(
        "Chainlink Data Streams unauthorized (HTTP %s feed=%s… body=%s) — "
        "disabling paid stream for this session; using RTDS fallback",
        status,
        (feed_id or "")[:18],
        (body or "")[:200],
    )


def _log_chainlink_http_failure_once(
    status: int,
    feed_id: str,
    body: str,
) -> None:
    key = f"{int(status)}:{(feed_id or '')[:18]}"
    if key in _logged_http_failures:
        return
    _logged_http_failures.add(key)
    log.warning(
        "Chainlink TWAP latest HTTP %s feed=%s… body=%s",
        status,
        (feed_id or "")[:18],
        (body or "")[:200],
    )


def _is_ws_auth_rejection(exc: BaseException) -> bool:
    s = str(exc).lower()
    return "401" in s or "403" in s or "not authorized" in s or "unauthorized" in s


async def probe_chainlink_streams_access(
    *,
    feed_id: str,
    user_id: str,
    secret: str,
    rest_url: str = CHAINLINK_REST_URL,
) -> bool:
    """One REST probe at startup. Returns True when a report is readable."""
    if chainlink_streams_auth_disabled():
        return False
    feed_id = (feed_id or "").strip()
    user_id = (user_id or "").strip()
    secret = (secret or "").strip()
    if not feed_id or not user_id or not secret:
        return False
    path = f"/api/v1/reports/latest?feedID={feed_id}"
    url = f"{rest_url.rstrip('/')}{path}"
    headers = generate_auth_headers("GET", path, b"", user_id, secret)
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                url,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                body = await resp.text()
                if resp.status == 200:
                    return True
                if is_chainlink_auth_http_status(resp.status):
                    mark_chainlink_streams_auth_disabled(resp.status, feed_id, body)
                    return False
                _log_chainlink_http_failure_once(resp.status, feed_id, body)
                return False
    except Exception as e:
        _log_chainlink_http_failure_once(0, feed_id, str(e))
        return False


def is_known_mid_price_feed_id(feed_id: str | None) -> bool:
    fid = (feed_id or "").strip().lower()
    return bool(fid) and fid in KNOWN_MID_PRICE_FEED_IDS


def twap_window_seconds_for_interval(interval_secs: int) -> int:
    """Map market length → Chainlink TWAP lookback (Polymarket rule)."""
    # Both 5m and 15m use 60s TWAP as of Aug 14 2026 UTC.
    _ = int(interval_secs or 0)  # reserved for future per-interval rules
    return 60


def generate_auth_headers(
    method: str,
    path: str,
    body: bytes,
    user_id: str,
    secret: str,
) -> dict[str, str]:
    ts = str(int(time.time() * 1000))
    body_hash = hashlib.sha256(body).hexdigest()
    sig_data = f"{method} {path} {body_hash} {user_id} {ts}"
    signature = hmac.new(secret.encode(), sig_data.encode(), hashlib.sha256).hexdigest()
    return {
        "Authorization": user_id,
        "X-Authorization-Timestamp": ts,
        "X-Authorization-Signature-SHA256": signature,
    }


def decode_report_price(report_hex: str) -> float | None:
    """Decode benchmark/TWAP price from a Chainlink fullReport (V2 or V3 layout).

    Both V2 and V3 put ``price`` (int192 / E18) at word offset 6 of the inner
    report blob (bytes 192:224). TWAP feeds use schema V2 per Polymarket docs.
    """
    try:
        raw = bytes.fromhex(report_hex.removeprefix("0x"))
    except ValueError:
        return None
    if len(raw) < 224:
        return None
    try:
        blob_offset = int.from_bytes(raw[96:128], "big")
        blob_len = int.from_bytes(raw[blob_offset : blob_offset + 32], "big")
        blob = raw[blob_offset + 32 : blob_offset + 32 + blob_len]
    except Exception:
        return None
    if len(blob) < 224:
        return None
    bp_int = int.from_bytes(blob[192:224], "big", signed=True)
    price = bp_int / CHAINLINK_PRICE_DECIMALS
    return price if price > 0 else None


def e18_string_to_float(value: str | int | float | None) -> float | None:
    """Convert Chainlink E18 fixed-point (or decimal string) to float."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        x = float(value)
        return x if x > 0 else None
    s = str(value).strip()
    if not s:
        return None
    # Full-accuracy E18 integer string (no decimal point).
    if s.lstrip("-").isdigit() and len(s.lstrip("-")) > 18:
        try:
            return int(s) / CHAINLINK_PRICE_DECIMALS
        except ValueError:
            return None
    try:
        x = float(s)
    except ValueError:
        return None
    return x if x > 0 else None


def resolve_twap_feed_id(
    *,
    symbol: str,
    window_seconds: int,
    twap_30s_feed_ids: dict[str, str] | None = None,
    twap_60s_feed_ids: dict[str, str] | None = None,
) -> str | None:
    """Pick TWAP feed ID for symbol/window from config + env overrides.

    Rejects known mid-price feed IDs and identical 30s/60s IDs so the bot can
    fall back to Polymarket RTDS (real Chainlink TWAP relay).
    """
    sym = str(symbol or "").lower().strip()
    win = 30 if int(window_seconds) <= 30 else 60
    table = twap_30s_feed_ids if win == 30 else twap_60s_feed_ids
    other = twap_60s_feed_ids if win == 30 else twap_30s_feed_ids
    candidate = ""
    if isinstance(table, dict):
        candidate = (table.get(sym) or "").strip()
    if not candidate:
        env_keys = [
            f"CHAINLINK_TWAP_{win}S_FEED_ID_{sym.upper()}",
            f"POLYBOT5M_PRICE_FEED__CHAINLINK__TWAP_{win}S_FEED_IDS__{sym.upper()}",
        ]
        if sym == "btc":
            env_keys.insert(0, f"CHAINLINK_TWAP_{win}S_FEED_ID")
        for key in env_keys:
            v = (os.getenv(key) or "").strip()
            if v:
                candidate = v
                break
    if not candidate:
        return None
    if is_known_mid_price_feed_id(candidate):
        log.warning(
            "Rejecting mid-price feed ID for %s/%ss TWAP (not a TWAP stream) — use RTDS "
            "or catalog TWAP: 30s/60s IDs",
            sym,
            win,
        )
        return None
    other_id = ""
    if isinstance(other, dict):
        other_id = (other.get(sym) or "").strip()
    if other_id and other_id.lower() == candidate.lower():
        log.warning(
            "TWAP 30s and 60s feed IDs are identical for %s — likely mid-price misconfig; "
            "refusing direct Chainlink TWAP",
            sym,
        )
        return None
    return candidate


def _mark_meta(
    meta_store: dict[str, Any] | None,
    product_id: str,
    *,
    price: float | None = None,
    feed_id: str = "",
    observations_timestamp: Any = None,
    transport: str = "",
    healthy: bool | None = None,
    reconnecting: bool | None = None,
) -> None:
    if meta_store is None:
        return
    row = dict(meta_store.get(product_id) or {})
    row["source"] = "chainlink_twap"
    if feed_id:
        row["feed_id"] = feed_id
    if transport:
        row["transport"] = transport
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


async def fetch_latest_twap_price(
    *,
    feed_id: str,
    user_id: str,
    secret: str,
    rest_url: str = CHAINLINK_REST_URL,
    session: aiohttp.ClientSession | None = None,
) -> dict[str, Any] | None:
    """GET /api/v1/reports/latest and decode TWAP price."""
    feed_id = (feed_id or "").strip()
    user_id = (user_id or "").strip()
    secret = (secret or "").strip()
    if not feed_id or not user_id or not secret:
        return None
    if chainlink_streams_auth_disabled():
        return None
    path = f"/api/v1/reports/latest?feedID={feed_id}"
    url = f"{rest_url.rstrip('/')}{path}"
    headers = generate_auth_headers("GET", path, b"", user_id, secret)
    owns = session is None
    session = session or aiohttp.ClientSession()
    try:
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status != 200:
                body = await resp.text()
                if is_chainlink_auth_http_status(resp.status):
                    mark_chainlink_streams_auth_disabled(resp.status, feed_id, body)
                else:
                    _log_chainlink_http_failure_once(resp.status, feed_id, body)
                return None
            data = await resp.json()
    except Exception as e:
        _log_chainlink_http_failure_once(0, feed_id, str(e))
        return None
    finally:
        if owns:
            await session.close()

    report = data.get("report", {}) if isinstance(data, dict) else {}
    if not report and isinstance(data, dict):
        report = data
    full_report = report.get("fullReport") or ""
    price = decode_report_price(full_report) if full_report else None
    if price is None:
        return None
    return {
        "feed_id": report.get("feedID") or feed_id,
        "price": float(price),
        "observations_timestamp": report.get("observationsTimestamp"),
        "valid_from_timestamp": report.get("validFromTimestamp"),
        "full_report": full_report,
    }


async def run_chainlink_twap_loop(
    *,
    product_id: str,
    feed_id: str,
    user_id: str,
    secret: str,
    price_store: dict[str, float],
    stop_event: asyncio.Event,
    poll_interval_s: float = 1.0,
    meta_store: dict[str, Any] | None = None,
    rest_url: str = CHAINLINK_REST_URL,
) -> None:
    """Poll latest TWAP report into ``price_store[product_id]`` (REST, with backoff)."""
    interval = max(0.2, float(poll_interval_s or 1.0))
    backoff = REST_BACKOFF_BASE_S
    async with aiohttp.ClientSession() as session:
        while not stop_event.is_set():
            if chainlink_streams_auth_disabled():
                break
            row = await fetch_latest_twap_price(
                feed_id=feed_id,
                user_id=user_id,
                secret=secret,
                rest_url=rest_url,
                session=session,
            )
            if row is not None:
                price_store[product_id] = float(row["price"])
                _mark_meta(
                    meta_store,
                    product_id,
                    price=float(row["price"]),
                    feed_id=str(row.get("feed_id") or feed_id),
                    observations_timestamp=row.get("observations_timestamp"),
                    transport="rest",
                )
                backoff = REST_BACKOFF_BASE_S
                sleep_s = interval
            else:
                _mark_meta(
                    meta_store,
                    product_id,
                    feed_id=feed_id,
                    transport="rest",
                    healthy=False,
                    reconnecting=True,
                )
                sleep_s = max(interval, backoff)
                if not chainlink_streams_auth_disabled():
                    key = f"rest_poll:{feed_id[:18]}"
                    if key not in _logged_http_failures:
                        _logged_http_failures.add(key)
                        log.warning(
                            "Chainlink REST poll failed feed=%s…; retry in %.1fs",
                            feed_id[:18],
                            sleep_s,
                        )
                backoff = min(REST_BACKOFF_MAX_S, backoff * 2.0)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=sleep_s)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                break


def _ws_connect_url(ws_base: str, feed_id: str) -> tuple[str, str]:
    """Return (full_ws_url, path_with_query for HMAC)."""
    base = (ws_base or CHAINLINK_WS_URL).rstrip("/")
    query = urlencode({"feedIDs": feed_id})
    path = f"{WS_PATH}?{query}"
    # Allow either bare host base or base that already includes /api/v1/ws
    if base.endswith(WS_PATH):
        url = f"{base}?{query}"
        path = f"{WS_PATH}?{query}"
    else:
        url = f"{base}{path}"
    return url, path


async def run_chainlink_twap_ws_loop(
    *,
    product_id: str,
    feed_id: str,
    user_id: str,
    secret: str,
    price_store: dict[str, float],
    stop_event: asyncio.Event,
    meta_store: dict[str, Any] | None = None,
    ws_url: str = CHAINLINK_WS_URL,
    stale_timeout_s: float = WS_STALE_TIMEOUT_S,
    last_ws_price_mono: list[float] | None = None,
) -> None:
    """Chainlink Data Streams WebSocket TWAP with reconnect + stale watchdog."""
    feed_id = (feed_id or "").strip()
    user_id = (user_id or "").strip()
    secret = (secret or "").strip()
    if not feed_id or not user_id or not secret:
        log.warning("Chainlink WS skipped: missing feed_id/creds")
        return

    backoff = RECONNECT_BASE_S
    stale_limit = max(5.0, float(stale_timeout_s or WS_STALE_TIMEOUT_S))
    mono_box = last_ws_price_mono if last_ws_price_mono is not None else [0.0]

    while not stop_event.is_set():
        if chainlink_streams_auth_disabled():
            return
        got_price = False
        _mark_meta(
            meta_store,
            product_id,
            feed_id=feed_id,
            transport="ws",
            healthy=False,
            reconnecting=True,
        )
        try:
            url, path = _ws_connect_url(ws_url, feed_id)
            headers = generate_auth_headers("GET", path, b"", user_id, secret)
            async with websockets.connect(
                url,
                additional_headers=headers,
                ping_interval=20,
                ping_timeout=20,
                open_timeout=15,
                close_timeout=5,
                max_size=2**22,
            ) as ws:
                log.info("Chainlink TWAP WS connected feed=%s…", feed_id[:18])
                last_price_mono = time.monotonic()

                while not stop_event.is_set():
                    now = time.monotonic()
                    if got_price and (now - last_price_mono) >= stale_limit:
                        log.warning(
                            "Chainlink WS stale (no price %.1fs) feed=%s… — reconnecting",
                            now - last_price_mono,
                            feed_id[:18],
                        )
                        break
                    timeout = min(
                        5.0,
                        stale_limit - (now - last_price_mono) if got_price else 5.0,
                    )
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=max(0.5, timeout))
                    except asyncio.TimeoutError:
                        continue

                    if isinstance(raw, bytes):
                        raw = raw.decode("utf-8", errors="replace")
                    text = str(raw).strip()
                    if not text:
                        continue
                    try:
                        msg = json.loads(text)
                    except json.JSONDecodeError:
                        continue
                    report = msg.get("report") if isinstance(msg, dict) else None
                    if not isinstance(report, dict):
                        report = msg if isinstance(msg, dict) else {}
                    full_report = report.get("fullReport") or ""
                    price = decode_report_price(full_report) if full_report else None
                    if price is None:
                        continue
                    price_store[product_id] = float(price)
                    last_price_mono = time.monotonic()
                    mono_box[0] = last_price_mono
                    got_price = True
                    backoff = RECONNECT_BASE_S
                    _mark_meta(
                        meta_store,
                        product_id,
                        price=float(price),
                        feed_id=str(report.get("feedID") or feed_id),
                        observations_timestamp=report.get("observationsTimestamp"),
                        transport="ws",
                    )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if stop_event.is_set():
                break
            if _is_ws_auth_rejection(e):
                mark_chainlink_streams_auth_disabled(401, feed_id, str(e))
                return
            key = f"ws_disc:{feed_id[:18]}"
            if key not in _logged_http_failures:
                _logged_http_failures.add(key)
                log.warning("Chainlink WS disconnected (%s); retry in %.1fs", e, backoff)

        if stop_event.is_set() or chainlink_streams_auth_disabled():
            break
        _mark_meta(
            meta_store,
            product_id,
            feed_id=feed_id,
            transport="ws",
            healthy=False,
            reconnecting=True,
        )
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=backoff)
        except asyncio.TimeoutError:
            pass
        backoff = min(RECONNECT_MAX_S, backoff * 1.7)


async def run_chainlink_twap_feed(
    *,
    product_id: str,
    feed_id: str,
    user_id: str,
    secret: str,
    price_store: dict[str, float],
    stop_event: asyncio.Event,
    poll_interval_s: float = 1.0,
    meta_store: dict[str, Any] | None = None,
    rest_url: str = CHAINLINK_REST_URL,
    ws_url: str = CHAINLINK_WS_URL,
    prefer_ws: bool = True,
    stale_timeout_s: float = WS_STALE_TIMEOUT_S,
) -> None:
    """WS primary + REST backup while WS is disconnected/stale."""
    if chainlink_streams_auth_disabled():
        return
    if not prefer_ws:
        await run_chainlink_twap_loop(
            product_id=product_id,
            feed_id=feed_id,
            user_id=user_id,
            secret=secret,
            price_store=price_store,
            stop_event=stop_event,
            poll_interval_s=poll_interval_s,
            meta_store=meta_store,
            rest_url=rest_url,
        )
        return

    last_ws_price_mono = [0.0]
    stale_limit = max(5.0, float(stale_timeout_s or WS_STALE_TIMEOUT_S))
    interval = max(0.2, float(poll_interval_s or 1.0))

    async def _ws() -> None:
        await run_chainlink_twap_ws_loop(
            product_id=product_id,
            feed_id=feed_id,
            user_id=user_id,
            secret=secret,
            price_store=price_store,
            stop_event=stop_event,
            meta_store=meta_store,
            ws_url=ws_url,
            stale_timeout_s=stale_limit,
            last_ws_price_mono=last_ws_price_mono,
        )

    async def _rest_backup() -> None:
        backoff = REST_BACKOFF_BASE_S
        async with aiohttp.ClientSession() as session:
            while not stop_event.is_set():
                if chainlink_streams_auth_disabled():
                    break
                ws_age = time.monotonic() - float(last_ws_price_mono[0] or 0.0)
                ws_stale = last_ws_price_mono[0] <= 0.0 or ws_age >= stale_limit
                if ws_stale:
                    row = await fetch_latest_twap_price(
                        feed_id=feed_id,
                        user_id=user_id,
                        secret=secret,
                        rest_url=rest_url,
                        session=session,
                    )
                    if row is not None:
                        # Only overwrite if WS still stale (avoid racing a fresh WS tick).
                        ws_age2 = time.monotonic() - float(last_ws_price_mono[0] or 0.0)
                        if last_ws_price_mono[0] <= 0.0 or ws_age2 >= stale_limit:
                            price_store[product_id] = float(row["price"])
                            _mark_meta(
                                meta_store,
                                product_id,
                                price=float(row["price"]),
                                feed_id=str(row.get("feed_id") or feed_id),
                                observations_timestamp=row.get("observations_timestamp"),
                                transport="rest_backup",
                            )
                        backoff = REST_BACKOFF_BASE_S
                        sleep_s = interval
                    else:
                        sleep_s = max(interval, backoff)
                        backoff = min(REST_BACKOFF_MAX_S, backoff * 2.0)
                else:
                    sleep_s = interval
                    backoff = REST_BACKOFF_BASE_S
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=sleep_s)
                except asyncio.TimeoutError:
                    pass
                except asyncio.CancelledError:
                    break

    ws_task = asyncio.create_task(_ws(), name=f"chainlink-ws-{product_id}")
    rest_task = asyncio.create_task(_rest_backup(), name=f"chainlink-rest-{product_id}")
    try:
        await stop_event.wait()
    finally:
        for t in (ws_task, rest_task):
            t.cancel()
        await asyncio.gather(ws_task, rest_task, return_exceptions=True)
