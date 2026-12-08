"""BTC 5m slug outcome predictors (v1 legacy, v2 early ~30s, v3 at ~120s)."""

from __future__ import annotations

from typing import Any

# ns_mrs_v1 — previous slug last tick only (predict next slug; ~50% accuracy).
_V1_STD = {"spot": 78.66, "avg": 50.44, "max": 51.96, "min": 60.26}
_V1_WEIGHTS = {"spot": 0.10, "avg": 0.50, "max": 0.25, "min": 0.15}
_V1_MOMENTUM_SCALE = 3.0
_V1_BID_FADE = 1.5
MODEL_V1 = "ns_mrs_v1"

# ns_mrs_v2 — previous + current at ~30–35s (~63% on logs). Superseded by v3 for live use.
_V2_STD = {
    "p_spot": 79.1263,
    "p_avg": 51.6627,
    "p_max": 54.2384,
    "p_min": 59.7487,
    "c_spot": 29.2255,
    "c_avg": 21.9642,
    "c_max": 25.8359,
    "c_min": 21.8764,
}
_V2_PREV_W = {"spot": 0.10, "avg": 0.40, "max": 0.25, "min": 0.15}
_V2_CUR_W = {"spot": 0.35, "avg": 0.35, "max": 0.15, "min": 0.15}
_V2_WP = 0.1
_V2_WC = 0.7
_V2_SCALE = 2.0
_V2_BID_FADE = 0.2
MODEL_V2 = "ns_mrs_v2"

# ns_mrs_v3 — previous last tick + current slug at ~120s (t_minus ~181s).
_V3_STD = {
    "p_spot": 79.1263,
    "p_avg": 51.6627,
    "p_max": 54.2384,
    "p_min": 59.7487,
    "c_spot": 50.5842,
    "c_avg": 34.2329,
    "c_max": 37.8147,
    "c_min": 37.5683,
}
_V3_PREV_W = {"spot": 0.05, "avg": 0.05, "max": 0.05, "min": 0.05}
_V3_CUR_W = {"spot": 0.45, "avg": 0.35, "max": 0.12, "min": 0.08}
_V3_WP = 0.05
_V3_WC = 0.95
_V3_SCALE = 3.5
MODEL_V3 = "ns_mrs_v3"

DEFAULT_MIN_STRENGTH = 1.5
DEFAULT_MIN_SPOT_BTC = 15.0
# 5m slug: predict at ~120s after start => t_minus = 300 - 120 = 180s.
DEFAULT_PREDICTION_T_MINUS_TARGET = 181.5
DEFAULT_PREDICTION_T_MINUS_MIN = 180.0
DEFAULT_PREDICTION_T_MINUS_MAX = 183.0
DEFAULT_PREDICTION_T_MINUS_LATE_MIN = 40.0

# v2 legacy window (30–35s in).
DEFAULT_EARLY_T_MINUS_MIN = 265.0
DEFAULT_EARLY_T_MINUS_MAX = 270.0


def clip10(x: float) -> float:
    return max(-10.0, min(10.0, x))


def _tick_fields(tick: dict[str, Any]) -> tuple[float, float, float, float] | None:
    spot = tick.get("spot_minus_strike_btc")
    avg = tick.get("averge_spot_minus_btc")
    mx = tick.get("max_spot_minus_strike_btc")
    mn = tick.get("min_spot_minus_strike_btc")
    if spot is None or avg is None or mx is None or mn is None:
        return None
    return float(spot), float(avg), float(mx), float(mn)


def next_slug_score_from_last_tick(last_tick: dict[str, Any]) -> float | None:
    """v1: mean-reversion on previous slug last tick (-10..+10)."""
    fields = _tick_fields(last_tick)
    if fields is None:
        return None
    spot, avg, mx, mn = fields
    z_spot = spot / _V1_STD["spot"]
    z_avg = avg / _V1_STD["avg"]
    z_max = mx / _V1_STD["max"]
    z_min = mn / _V1_STD["min"]
    momentum = (
        _V1_WEIGHTS["spot"] * z_spot
        + _V1_WEIGHTS["avg"] * z_avg
        + _V1_WEIGHTS["max"] * z_max
        + _V1_WEIGHTS["min"] * z_min
    )
    bid_edge = float(last_tick.get("btc_yes_best_bid") or 0) - float(
        last_tick.get("btc_no_best_bid") or 0
    )
    return clip10(-momentum * _V1_MOMENTUM_SCALE - bid_edge * _V1_BID_FADE)


def current_slug_score_v2(
    prev_tick: dict[str, Any],
    snap_tick: dict[str, Any],
) -> float | None:
    """v2: previous slug + early (~30s) current metrics."""
    prev = _tick_fields(prev_tick)
    cur = _tick_fields(snap_tick)
    if prev is None or cur is None:
        return None
    p_spot, p_avg, p_max, p_min = prev
    c_spot, c_avg, c_max, c_min = cur
    pr = -sum(
        _V2_PREV_W[k] * v / _V2_STD[f"p_{k}"]
        for k, v in zip(("spot", "avg", "max", "min"), (p_spot, p_avg, p_max, p_min))
    )
    cr = sum(
        _V2_CUR_W[k] * v / _V2_STD[f"c_{k}"]
        for k, v in zip(("spot", "avg", "max", "min"), (c_spot, c_avg, c_max, c_min))
    )
    bid = float(prev_tick.get("btc_yes_best_bid") or 0) - float(
        prev_tick.get("btc_no_best_bid") or 0
    )
    raw = _V2_WP * pr + _V2_WC * cr - _V2_BID_FADE * bid
    return clip10(raw * _V2_SCALE)


def current_slug_score_v3(
    prev_tick: dict[str, Any],
    snap_tick: dict[str, Any],
) -> float | None:
    """v3: previous last tick + current slug at ~120s (continuation on spot/avg)."""
    cur = _tick_fields(snap_tick)
    if cur is None:
        return None
    c_spot, c_avg, c_max, c_min = cur
    cr = sum(
        _V3_CUR_W[k] * v / _V3_STD[f"c_{k}"]
        for k, v in zip(("spot", "avg", "max", "min"), (c_spot, c_avg, c_max, c_min))
    )
    pr = 0.0
    prev = _tick_fields(prev_tick)
    if prev is not None:
        p_spot, p_avg, p_max, p_min = prev
        pr = -sum(
            _V3_PREV_W[k] * v / _V3_STD[f"p_{k}"]
            for k, v in zip(("spot", "avg", "max", "min"), (p_spot, p_avg, p_max, p_min))
        )
    return clip10((_V3_WP * pr + _V3_WC * cr) * _V3_SCALE)


def _outcome_from_score(score: float) -> str:
    return "YES" if score > 0 else "NO"


def _prediction_payload(
    score: float,
    *,
    model: str,
    min_strength: float,
    trade_signal: bool | None = None,
) -> dict[str, Any]:
    strength = abs(score)
    return {
        "pred_outcome": _outcome_from_score(score),
        "pred_score": round(score, 2),
        "pred_strength": round(strength, 2),
        "trade_signal": bool(trade_signal if trade_signal is not None else strength >= float(min_strength)),
        "model": model,
    }


def predict_next_slug_outcome(
    last_tick: dict[str, Any],
    *,
    min_strength: float = DEFAULT_MIN_STRENGTH,
) -> dict[str, Any] | None:
    """v1 JSONL fields for SLUG_NEXT_PREDICTION (legacy)."""
    score = next_slug_score_from_last_tick(last_tick)
    if score is None:
        return None
    return _prediction_payload(score, model=MODEL_V1, min_strength=min_strength)


def predict_current_slug_outcome(
    prev_tick: dict[str, Any],
    snap_tick: dict[str, Any],
    *,
    min_strength: float = DEFAULT_MIN_STRENGTH,
    min_spot_btc: float = DEFAULT_MIN_SPOT_BTC,
    model: str = MODEL_V3,
) -> dict[str, Any] | None:
    """JSONL fields for SLUG_PREDICTION (current slug). Default model: ns_mrs_v3 @ ~120s."""
    if model == MODEL_V2:
        score = current_slug_score_v2(prev_tick, snap_tick)
    else:
        score = current_slug_score_v3(prev_tick, snap_tick)
    if score is None:
        return None
    spot = snap_tick.get("spot_minus_strike_btc")
    trade = (
        abs(float(spot)) >= float(min_spot_btc)
        if spot is not None
        else abs(score) >= float(min_strength)
    )
    return _prediction_payload(
        score,
        model=model,
        min_strength=min_strength,
        trade_signal=trade,
    )


def in_prediction_window(
    t_minus_s: float,
    *,
    t_minus_min: float = DEFAULT_PREDICTION_T_MINUS_MIN,
    t_minus_max: float = DEFAULT_PREDICTION_T_MINUS_MAX,
    t_minus_late_min: float = DEFAULT_PREDICTION_T_MINUS_LATE_MIN,
    late_join_enabled: bool = True,
) -> bool:
    """True at ~120s into slug (t_minus 180–183), or late-join fallback."""
    t = float(t_minus_s)
    if float(t_minus_min) <= t <= float(t_minus_max):
        return True
    if late_join_enabled and float(t_minus_late_min) <= t < float(t_minus_min):
        return True
    return False


# Backward-compatible alias.
in_early_prediction_window = in_prediction_window
