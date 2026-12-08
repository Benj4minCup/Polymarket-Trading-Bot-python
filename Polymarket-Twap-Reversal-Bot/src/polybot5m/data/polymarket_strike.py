"""Fetch resolution strike ("Price to beat") from Polymarket.

Primary source (post–Chainlink TWAP upgrade): ``GET /api/crypto/crypto-price``
with ``twapEnabled=true`` — same openPrice the UI shows as Price to Beat.

Fallbacks: Gamma ``eventMetadata.priceToBeat`` (often only after close), then
legacy HTML / RSC scrape.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

import aiohttp

from polybot5m.constants import GAMMA_API_URL

log = logging.getLogger(__name__)

POLYMARKET_EVENT_URL = "https://polymarket.com/event"
POLYMARKET_CRYPTO_PRICE_URL = "https://polymarket.com/api/crypto/crypto-price"
USER_AGENT = "Mozilla/5.0 (compatible; polybot5m/1.0; +https://polymarket.com)"

_VARIANT_BY_SECS: dict[int, str] = {
    # Must match Polymarket UI crypto-prices queryKey variants exactly
    # e.g. ["crypto-prices","price","BTC",start,"fifteen",end,true,60]
    300: "fiveminute",
    900: "fifteen",
    3600: "hourly",
    14400: "fourhour",
}


def _interval_variant(interval_secs: int) -> str:
    iv = int(interval_secs or 0)
    if iv in _VARIANT_BY_SECS:
        return _VARIANT_BY_SECS[iv]
    if iv <= 300:
        return "fiveminute"
    if iv <= 900:
        return "fifteen"
    if iv <= 3600:
        return "hourly"
    return "fourhour"


def _twap_lookback_seconds(interval_secs: int) -> int:
    """Polymarket rule: 5m and 15m → 60s TWAP (5m was 30s before Aug 14 2026 UTC)."""
    from polybot5m.data.chainlink_twap_feed import twap_window_seconds_for_interval

    return twap_window_seconds_for_interval(int(interval_secs or 0))


def _iso_z(unix_ts: int) -> str:
    return datetime.fromtimestamp(int(unix_ts), tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _symbol_from_slug(slug: str) -> str:
    parts = (slug or "").strip().lower().split("-")
    return (parts[0] if parts else "").upper()


def _find_price_to_beat(obj: Any, target_slug: str) -> float | None:
    """Find first object with matching slug and numeric priceToBeat (embedded Next.js data)."""
    if isinstance(obj, dict):
        if obj.get("slug") == target_slug:
            ptb = obj.get("priceToBeat")
            if isinstance(ptb, (int, float)) and ptb > 0:
                return float(ptb)
            markets = obj.get("markets")
            if isinstance(markets, list):
                for mkt in markets:
                    if isinstance(mkt, dict) and mkt.get("slug") == target_slug:
                        ptb = mkt.get("priceToBeat")
                        if isinstance(ptb, (int, float)) and ptb > 0:
                            return float(ptb)
            meta = obj.get("eventMetadata")
            if isinstance(meta, dict):
                ptb = meta.get("priceToBeat")
                if isinstance(ptb, (int, float)) and ptb > 0:
                    return float(ptb)
        for v in obj.values():
            r = _find_price_to_beat(v, target_slug)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for item in obj:
            r = _find_price_to_beat(item, target_slug)
            if r is not None:
                return r
    return None


def _price_to_beat_regex_fallback(html: str, target_slug: str) -> float | None:
    """Scan HTML/RSC for crypto-prices openPrice matching this slug's window."""
    u = html.replace('\\"', '"')
    # Prefer dehydrated React Query payload keyed by window start (from slug unix).
    parts = target_slug.rsplit("-", 1)
    if len(parts) == 2 and parts[1].isdigit():
        start_iso = _iso_z(int(parts[1]))
        m2 = re.search(
            rf'"queryKey"\s*:\s*\["crypto-prices","price","[A-Z]+","{re.escape(start_iso)}"[^\]]*\]',
            u,
        )
        if m2:
            # openPrice state sits just before this queryKey in dehydrated queries array.
            window = u[max(0, m2.start() - 500) : m2.end()]
            om = re.search(r'"openPrice"\s*:\s*([0-9.]+)', window)
            if om:
                try:
                    v = float(om.group(1))
                    if v > 0:
                        return v
                except ValueError:
                    pass

    for needle in (f'"slug":"{target_slug}"', f'\\"slug\\":\\"{target_slug}\\"'):
        idx = html.find(needle)
        if idx < 0:
            continue
        window = html[idx : idx + 8000]
        for pm in re.finditer(r'"priceToBeat"\s*:\s*([0-9.]+(?:e[+-]?\d+)?)', window):
            try:
                v = float(pm.group(1))
                if v > 0:
                    return v
            except ValueError:
                continue
    return None


async def fetch_price_to_beat_from_crypto_price_api(
    *,
    symbol: str,
    epoch_unix: int,
    interval_secs: int,
    session: aiohttp.ClientSession | None = None,
    retries: int = 40,
    retry_delay_s: float = 0.5,
    wait_after_epoch_s: float = 0.5,
    max_wait_after_epoch_s: float = 25.0,
) -> float | None:
    """UI Price to Beat via Polymarket crypto-price API (TWAP-aware openPrice).

    This ``openPrice`` (with ``twapEnabled=true``) is the same Price to Beat the
    UI shows — i.e. the Chainlink TWAP reference at market open — not Binance.

    At epoch boundaries Polymarket often returns ``openPrice: null`` for several
    seconds; callers must wait past ``epoch_unix`` and retry until the TWAP
    open is published (do not treat early null as a permanent miss).
    """
    import asyncio
    import time

    sym = (symbol or "").strip().upper()
    if not sym or epoch_unix <= 0 or interval_secs <= 0:
        return None
    params = {
        "symbol": sym,
        "eventStartTime": _iso_z(epoch_unix),
        "variant": _interval_variant(interval_secs),
        "endDate": _iso_z(epoch_unix + int(interval_secs)),
        "twapEnabled": "true",
        "twapLookbackSeconds": str(_twap_lookback_seconds(interval_secs)),
    }
    url = f"{POLYMARKET_CRYPTO_PRICE_URL}?{urlencode(params)}"
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Referer": "https://polymarket.com/",
    }
    owns = session is None
    session = session or aiohttp.ClientSession()
    attempts = max(1, int(retries or 1))
    delay = max(0.1, float(retry_delay_s or 0.5))
    ready_at = float(epoch_unix) + max(0.0, float(wait_after_epoch_s or 0.0))
    max_wait = max(0.0, float(max_wait_after_epoch_s or 0.0))
    try:
        # Bot often starts a beat early; openPrice is never ready before epoch open.
        now = time.time()
        if now < ready_at:
            await asyncio.sleep(ready_at - now)

        timeout = aiohttp.ClientTimeout(total=20)
        last_err = ""
        attempt = 0
        # Budget is from when we start polling (not epoch absolute), so late joins
        # still get retries; early joins still wait through the post-open null window.
        poll_started = time.time()
        deadline = poll_started + max(max_wait, delay)
        while attempt < attempts and time.time() <= deadline:
            attempt += 1
            try:
                async with session.get(url, headers=headers, timeout=timeout) as resp:
                    if resp.status != 200:
                        body = await resp.text()
                        last_err = f"HTTP {resp.status} {body[:160]}"
                        log.warning(
                            "crypto-price API %s symbol=%s epoch=%s attempt=%s/%s",
                            last_err,
                            sym,
                            epoch_unix,
                            attempt,
                            attempts,
                        )
                    else:
                        data = await resp.json()
                        if isinstance(data, dict):
                            open_px = data.get("openPrice")
                            try:
                                v = float(open_px)
                            except (TypeError, ValueError):
                                v = 0.0
                            if v > 0:
                                log.info(
                                    "Polymarket Price to Beat openPrice=%.10f "
                                    "symbol=%s epoch=%s incomplete=%s source=crypto-price-api",
                                    v,
                                    sym,
                                    epoch_unix,
                                    data.get("incomplete"),
                                )
                                return v
                            # null openPrice right after open is expected — keep polling
                            last_err = f"empty openPrice in {data!r}"[:200]
                            if attempt == 1 or attempt % 5 == 0:
                                log.info(
                                    "crypto-price openPrice not ready yet symbol=%s "
                                    "epoch=%s attempt=%s (%s)",
                                    sym,
                                    epoch_unix,
                                    attempt,
                                    last_err,
                                )
                        else:
                            last_err = f"non-dict response {type(data)}"
            except Exception as e:
                last_err = str(e)
                log.warning(
                    "crypto-price API failed symbol=%s epoch=%s attempt=%s/%s: %s",
                    sym,
                    epoch_unix,
                    attempt,
                    attempts,
                    e,
                )
            if attempt < attempts and time.time() + delay <= deadline:
                await asyncio.sleep(delay)
        log.warning(
            "crypto-price API gave no Price to Beat for %s@%s after %s tries (%s)",
            sym,
            epoch_unix,
            attempt,
            last_err,
        )
        return None
    finally:
        if owns:
            await session.close()


async def fetch_price_to_beat_from_gamma(
    slug: str,
    *,
    gamma_url: str = GAMMA_API_URL,
    session: aiohttp.ClientSession | None = None,
) -> float | None:
    """Gamma eventMetadata.priceToBeat (often populated after market close)."""
    if not slug or not slug.strip():
        return None
    slug = slug.strip()
    url = f"{gamma_url.rstrip('/')}/events"
    owns = session is None
    session = session or aiohttp.ClientSession()
    try:
        timeout = aiohttp.ClientTimeout(total=20)
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        async with session.get(url, params={"slug": slug}, headers=headers, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            data = await resp.json()
    except Exception as e:
        log.warning("Gamma priceToBeat fetch %s failed: %s", slug, e)
        return None
    finally:
        if owns:
            await session.close()

    rows: list[Any]
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        rows = [data]
    else:
        return None
    if not rows:
        return None
    ptb = _find_price_to_beat(rows[0], slug)
    if ptb is not None:
        return ptb
    meta = rows[0].get("eventMetadata") if isinstance(rows[0], dict) else None
    if isinstance(meta, dict):
        raw = meta.get("priceToBeat")
        try:
            v = float(raw)
            return v if v > 0 else None
        except (TypeError, ValueError):
            return None
    return None


async def fetch_price_to_beat_from_event_page(slug: str) -> float | None:
    """GET polymarket.com/event/{slug}, parse embedded openPrice / priceToBeat."""
    if not slug or not slug.strip():
        return None
    slug = slug.strip()
    url = f"{POLYMARKET_EVENT_URL}/{slug}"
    try:
        timeout = aiohttp.ClientTimeout(total=25)
        headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"}
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers=headers) as resp:
                if resp.status != 200:
                    log.warning("Polymarket event page %s: HTTP %s", slug, resp.status)
                    return None
                html = await resp.text()
    except Exception as e:
        log.warning("Polymarket event fetch %s failed: %s", slug, e)
        return None

    m = re.search(r'<script[^>]+id="__NEXT_DATA__"[^>]*>([^<]+)</script>', html)
    if m:
        try:
            data = json.loads(m.group(1))
        except json.JSONDecodeError:
            data = None
        if data is not None:
            p = _find_price_to_beat(data, slug)
            if p is not None:
                return p

    p = _price_to_beat_regex_fallback(html, slug)
    if p is not None:
        return p

    log.warning("Could not parse priceToBeat for slug=%s", slug)
    return None


async def fetch_price_to_beat(
    *,
    slug: str = "",
    symbol: str = "",
    epoch_unix: int = 0,
    interval_secs: int = 0,
) -> float | None:
    """Resolve Price to Beat: crypto-price API → Gamma → HTML scrape."""
    sym = (symbol or _symbol_from_slug(slug) or "").upper()
    if sym and epoch_unix > 0 and interval_secs > 0:
        v = await fetch_price_to_beat_from_crypto_price_api(
            symbol=sym,
            epoch_unix=epoch_unix,
            interval_secs=interval_secs,
        )
        if v is not None and v > 0:
            return v

    if slug:
        v = await fetch_price_to_beat_from_gamma(slug)
        if v is not None and v > 0:
            log.info("Using Gamma eventMetadata.priceToBeat for slug=%s", slug)
            return v
        v = await fetch_price_to_beat_from_event_page(slug)
        if v is not None and v > 0:
            return v
    return None
