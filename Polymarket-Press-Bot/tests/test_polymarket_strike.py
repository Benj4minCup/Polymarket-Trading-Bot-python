"""Polymarket strike fetch — aiohttp must tolerate oversized CSP headers."""

from __future__ import annotations

import pytest

from polybot5m.data.polymarket_strike import (
    POLYMARKET_AIOHTTP_MAX_LINE,
    fetch_price_to_beat_from_crypto_price_api,
)


@pytest.mark.asyncio
async def test_crypto_price_api_parses_polymarket_csp_headers() -> None:
    """Regression: default aiohttp max_line_size=8190 fails on ~8241-byte CSP header."""
    assert POLYMARKET_AIOHTTP_MAX_LINE > 8190
    px = await fetch_price_to_beat_from_crypto_price_api(
        symbol="BTC",
        epoch_unix=1788444900,
        interval_secs=300,
        slug="btc-updown-5m-1788444900",
        retries=3,
        retry_delay_s=0.2,
        wait_after_epoch_s=0.0,
        max_wait_after_epoch_s=5.0,
    )
    assert px is not None
    assert px > 70_000
