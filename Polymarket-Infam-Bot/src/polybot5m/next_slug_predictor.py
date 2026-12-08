"""Backward-compatible re-exports for ns_mrs_v1."""

from __future__ import annotations

from polybot5m.slug_predictor import (
    DEFAULT_MIN_STRENGTH,
    MODEL_V1 as MODEL_NAME,
    next_slug_score_from_last_tick,
    predict_next_slug_outcome,
)

__all__ = [
    "DEFAULT_MIN_STRENGTH",
    "MODEL_NAME",
    "next_slug_score_from_last_tick",
    "predict_next_slug_outcome",
]
