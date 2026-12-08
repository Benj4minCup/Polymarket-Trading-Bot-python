"""Tests for Chainlink spot sidecar + RTDS fallback."""

from __future__ import annotations

from polybot5m.data.chainlink_spot_feed import (
    asset_to_product_id,
    resolve_mid_price_feed_id,
)
from polybot5m.data.chainlink_twap_feed import (
    chainlink_streams_auth_disabled,
    is_chainlink_auth_http_status,
    mark_chainlink_streams_auth_disabled,
    reset_chainlink_streams_auth_state,
)
from polybot5m.data.polymarket_rtds_feed import parse_rtds_chainlink_spot_price


def test_asset_to_product_id() -> None:
    assert asset_to_product_id("btc") == "BTC-USD"
    assert asset_to_product_id("ETH") == "ETH-USD"


def test_resolve_mid_price_feed_id_from_defaults() -> None:
    fid = resolve_mid_price_feed_id("btc", {})
    assert fid == "0x00039d9e45394f473ab1f050a1b963e6b05351e52d71e507509ada0c95ed75b8"


def test_resolve_mid_price_feed_id_override() -> None:
    fid = resolve_mid_price_feed_id("btc", {"btc": "0xabc"})
    assert fid == "0xabc"


def test_parse_rtds_chainlink_spot_price_decimal() -> None:
    assert parse_rtds_chainlink_spot_price({"value": 85300.8962}) == 85300.8962
    assert parse_rtds_chainlink_spot_price({"value": "85300.8962"}) == 85300.8962


def test_parse_rtds_chainlink_spot_price_invalid() -> None:
    assert parse_rtds_chainlink_spot_price({}) is None
    assert parse_rtds_chainlink_spot_price({"value": 0}) is None
    assert parse_rtds_chainlink_spot_price({"value": "bad"}) is None


def test_is_chainlink_auth_http_status() -> None:
    assert is_chainlink_auth_http_status(401)
    assert is_chainlink_auth_http_status(403)
    assert not is_chainlink_auth_http_status(500)


def test_mark_chainlink_streams_auth_disabled_once() -> None:
    reset_chainlink_streams_auth_state()
    assert not chainlink_streams_auth_disabled()
    mark_chainlink_streams_auth_disabled(401, "0xfeed", '{"error":"feeds not authorized"}')
    assert chainlink_streams_auth_disabled()
    mark_chainlink_streams_auth_disabled(401, "0xfeed", '{"error":"feeds not authorized"}')
    assert chainlink_streams_auth_disabled()
    reset_chainlink_streams_auth_state()
