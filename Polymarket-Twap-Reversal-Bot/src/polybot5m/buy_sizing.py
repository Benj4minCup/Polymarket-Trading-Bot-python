"""Shared Buy1 position sizing."""

from __future__ import annotations


def fixed_size_shares(size_coeff: float) -> float | None:
    """Return fixed share count from size_coeff; None when invalid or non-positive."""
    try:
        shares = float(size_coeff)
    except (TypeError, ValueError):
        return None
    if shares <= 0:
        return None
    return shares


__all__ = ["fixed_size_shares"]
