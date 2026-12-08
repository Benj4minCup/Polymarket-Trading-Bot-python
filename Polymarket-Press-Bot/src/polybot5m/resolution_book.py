"""Detect near-settled / winning-side order book (high bid, empty or tiny ask)."""

from __future__ import annotations


def is_resolution_book(
    best_bid: float,
    best_ask: float,
    *,
    bid_min: float = 0.99,
    ask_max: float = 0.01,
) -> bool:
    """True when a side looks resolved (e.g. bid=0.99, ask=0.00 empty book)."""
    return float(best_bid) >= float(bid_min) and float(best_ask) <= float(ask_max)


__all__ = ["is_resolution_book"]
