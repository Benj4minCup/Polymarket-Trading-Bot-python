"""Buy2 (reversal): Buy1 gate + target-side best_ask >= min_best_ask."""

from __future__ import annotations

from dataclasses import dataclass

from polybot5m.buy1_logic import (
    Buy1Outcome,
    ReversalBuyConfig,
    ReversalBuyTracker,
)

Buy2Outcome = Buy1Outcome
Buy2Tracker = ReversalBuyTracker


@dataclass
class Buy2Config(ReversalBuyConfig):
    min_best_ask: float = 0.9


__all__ = [
    "Buy2Config",
    "Buy2Outcome",
    "Buy2Tracker",
]
