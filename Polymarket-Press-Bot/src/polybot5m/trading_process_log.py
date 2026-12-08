"""Append-only NDJSON for trading: `trades` mode = TRADE rows only; `full` = ticks + cycle events."""

from __future__ import annotations

import json
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def utc_iso_z() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def round_t_minus_s(remaining_s: float | None) -> float | None:
    """Seconds until epoch end, millisecond precision (3 decimals); None if unknown."""
    if remaining_s is None:
        return None
    try:
        t = float(remaining_s)
    except (TypeError, ValueError):
        return None
    if t < 0:
        t = 0.0
    return round(t, 3)


def format_t_minus_suffix(remaining_s: float | None) -> str:
    """Console suffix aligned with wave logs, e.g. `` ⏰t_minus=41.345s``."""
    t = round_t_minus_s(remaining_s)
    if t is None:
        return ""
    return f" ⏰t_minus={t:.3f}s"


def enrich_strategy_row_t_minus(
    row: dict[str, Any],
    *,
    remaining_s: float | None = None,
) -> dict[str, Any]:
    """Ensure JSONL strategy rows include ``t_minus_s`` (3 decimal places)."""
    out = dict(row)
    if "t_minus_s" in out:
        t = round_t_minus_s(float(out["t_minus_s"]))
        if t is not None:
            out["t_minus_s"] = t
        return out
    t = round_t_minus_s(remaining_s)
    if t is None and "remaining_s" in out:
        t = round_t_minus_s(float(out["remaining_s"]))
    if t is not None:
        out["t_minus_s"] = t
    return out


def is_five_minute_interval(interval_secs: int | None) -> bool:
    """True for 5m slug windows (300s)."""
    return interval_secs is not None and int(interval_secs) <= 300


def spot_minus_strike_usd(
    strike: float | None,
    spot: float | None,
    *,
    interval_secs: int | None = None,
) -> float | None:
    """Strike/spot gap in USD; None if either value is missing or non-positive.

    Always TWAP − target (spot − strike) for 5m and 15m, all assets.
    Positive ⇒ live TWAP is above Price to Beat; negative ⇒ TWAP is below.
    ``interval_secs`` is unused (kept for call-site compatibility).
    """
    _ = interval_secs
    if strike is None or spot is None:
        return None
    st, sp = float(strike), float(spot)
    if st <= 0 or sp <= 0:
        return None
    return sp - st


def format_spot_minus_strike_for_log(
    strike: float | None,
    spot: float | None,
    *,
    interval_secs: int | None = None,
) -> str:
    """Suffix fragment like ` spot_minus_strike=+12.345678` for monitor stdout lines; empty if unknown."""
    d = spot_minus_strike_usd(strike, spot, interval_secs=interval_secs)
    if d is None:
        return ""
    s = "+" if d >= 0 else ""
    return f" spot_minus_strike={s}{d:.6f}"


class SpotMinusStrikeDifferenceRate:
    """Rolling ratio: current spot_minus_strike / mean over the last `lookback_s` seconds."""

    __slots__ = ("_hist", "_lookback")

    def __init__(self, lookback_s: float) -> None:
        self._lookback = max(0.0, float(lookback_s))
        self._hist: deque[tuple[float, float]] = deque()

    def record(self, now_mono: float, sms: float | None) -> float | None:
        if self._lookback <= 0 or sms is None:
            return None
        now = float(now_mono)
        self._hist.append((now, float(sms)))
        cutoff = now - self._lookback
        while self._hist and self._hist[0][0] < cutoff:
            self._hist.popleft()
        if not self._hist:
            return None
        avg = sum(v for _, v in self._hist) / len(self._hist)
        if abs(avg) < 1e-12:
            return None
        return float(sms) / avg


def format_difference_rate_for_log(symbol: str, rate: float | None) -> str:
    """Suffix like ` difference_rate_btc = 1.03` for [STRIKE_SPOT] lines; empty when unavailable."""
    if rate is None:
        return ""
    sym = str(symbol).lower().strip()
    if not sym:
        return ""
    return f" difference_rate_{sym} = {float(rate):.2f}"


class SpotMinusStrikeEpochAverage:
    """Running mean of spot_minus_strike since monitor / epoch start."""

    __slots__ = ("_count", "_sum")

    def __init__(self) -> None:
        self._sum = 0.0
        self._count = 0

    def record(self, sms: float | None) -> float | None:
        if sms is not None:
            self._sum += float(sms)
            self._count += 1
        return self.average()

    def average(self) -> float | None:
        if self._count <= 0:
            return None
        return self._sum / self._count


class SpotMinusStrikeEpochExtrema:
    """Running min/max of spot_minus_strike since monitor / epoch start."""

    __slots__ = ("_min", "_max", "_has")

    def __init__(self) -> None:
        self._min: float | None = None
        self._max: float | None = None
        self._has = False

    def record(self, sms: float | None) -> tuple[float | None, float | None]:
        """Update extrema when ``sms`` is valid; return (min, max) after this sample."""
        if sms is None:
            return self.minimum(), self.maximum()
        v = float(sms)
        if not self._has:
            self._min = v
            self._max = v
            self._has = True
        else:
            if v > float(self._max):
                self._max = v
            if v < float(self._min):
                self._min = v
        return self.minimum(), self.maximum()

    def minimum(self) -> float | None:
        return self._min if self._has else None

    def maximum(self) -> float | None:
        return self._max if self._has else None


def format_average_spot_minus_for_log(symbol: str, avg: float | None) -> str:
    """Suffix like ` averge_spot_minus_btc=-50.30974` for [STRIKE_SPOT] lines."""
    if avg is None:
        return ""
    sym = str(symbol).lower().strip()
    if not sym:
        return ""
    return f" averge_spot_minus_{sym}={float(avg):.5f}"


def averge_spot_minus_btc_rate(
    spot_minus_strike_btc: float | None,
    averge_spot_minus_btc: float | None,
) -> float | None:
    """|spot_minus_strike_btc| / |averge_spot_minus_btc|; None when avg magnitude is zero."""
    if spot_minus_strike_btc is None or averge_spot_minus_btc is None:
        return None
    avg_abs = abs(float(averge_spot_minus_btc))
    if avg_abs < 1e-12:
        return None
    return abs(float(spot_minus_strike_btc)) / avg_abs


def format_monitoring_source_suffix(monitoring: str | None) -> str:
    """Suffix like `` monitoring : chainlink`` / `` monitoring : RTDS``; empty if unknown."""
    label = str(monitoring or "").strip()
    if not label:
        return ""
    return f" monitoring : {label}"


def format_epoch_t_minus_clocks_line(
    t_minus_5m_s: float | None,
    t_minus_15m_s: float | None,
    *,
    monitoring: str | None = None,
) -> str:
    """One-line dual countdown: ``⏰5min_t_minus=… ⏰15min_t_minus=… monitoring : …``."""
    t5 = round_t_minus_s(t_minus_5m_s)
    t15 = round_t_minus_s(t_minus_15m_s)
    left = f"⏰5min_t_minus={t5:.3f}s" if t5 is not None else "⏰5min_t_minus=—"
    right = f"⏰15min_t_minus={t15:.3f}s" if t15 is not None else "⏰15min_t_minus=—"
    return f"{left} {right}{format_monitoring_source_suffix(monitoring)}"


def _format_btc_epoch_stats_line(
    epoch_label: str,
    *,
    rate: float | None = None,
    max_spot_minus_strike_btc: float | None = None,
    min_spot_minus_strike_btc: float | None = None,
) -> str:
    """One epoch row: ``5m_averge_spot_minus_btc_rate`` / min / max."""
    ep = str(epoch_label).strip()
    rate_txt = f"{float(rate):.4f}" if rate is not None else "—"
    max_txt = (
        f"{float(max_spot_minus_strike_btc):.4f}"
        if max_spot_minus_strike_btc is not None
        else "—"
    )
    min_txt = (
        f"{float(min_spot_minus_strike_btc):.4f}"
        if min_spot_minus_strike_btc is not None
        else "—"
    )
    return (
        f"📈{ep}_averge_spot_minus_btc_rate = {rate_txt}    "
        f"📌{ep}_max_spot_minus_strike_btc = {max_txt}   "
        f"📌{ep}_min_spot_minus_strike_btc = {min_txt}"
    )


def format_btc_avg_rate_wave_header(
    t_minus_s: float | None = None,
    rate: float | None = None,
    *,
    max_spot_minus_strike_btc: float | None = None,
    min_spot_minus_strike_btc: float | None = None,
    t_minus_5m_s: float | None = None,
    t_minus_15m_s: float | None = None,
    monitoring: str | None = None,
    rate_5m: float | None = None,
    max_spot_minus_strike_btc_5m: float | None = None,
    min_spot_minus_strike_btc_5m: float | None = None,
    rate_15m: float | None = None,
    max_spot_minus_strike_btc_15m: float | None = None,
    min_spot_minus_strike_btc_15m: float | None = None,
) -> str:
    """Merged-wave header: dual epoch clocks, then per-epoch BTC rate / extrema lines.

    Prefer ``rate_5m`` / ``rate_15m`` with matching min/max. Legacy single ``rate`` /
    ``max_spot_minus_strike_btc`` / ``min_spot_minus_strike_btc`` fill the 5m row only.
    """
    t5 = t_minus_5m_s if t_minus_5m_s is not None else t_minus_s
    t15 = t_minus_15m_s
    clocks = format_epoch_t_minus_clocks_line(t5, t15, monitoring=monitoring)
    r5 = rate_5m if rate_5m is not None else rate
    mx5 = (
        max_spot_minus_strike_btc_5m
        if max_spot_minus_strike_btc_5m is not None
        else max_spot_minus_strike_btc
    )
    mn5 = (
        min_spot_minus_strike_btc_5m
        if min_spot_minus_strike_btc_5m is not None
        else min_spot_minus_strike_btc
    )
    lines = [
        _format_btc_epoch_stats_line(
            "5m",
            rate=r5,
            max_spot_minus_strike_btc=mx5,
            min_spot_minus_strike_btc=mn5,
        ),
    ]
    if (
        rate_15m is not None
        or max_spot_minus_strike_btc_15m is not None
        or min_spot_minus_strike_btc_15m is not None
    ):
        lines.append(
            _format_btc_epoch_stats_line(
                "15m",
                rate=rate_15m,
                max_spot_minus_strike_btc=max_spot_minus_strike_btc_15m,
                min_spot_minus_strike_btc=min_spot_minus_strike_btc_15m,
            ),
        )
    return f"{clocks}\n" + "\n".join(lines)


@dataclass
class TradingCycleKey:
    """Identifies one symbol's 5m (or other) epoch window within a bot run."""

    run_cycle: int
    symbol: str
    epoch: str
    slug: str
    epoch_start_unix: int
    epoch_end_unix: int
    condition_id: str = ""
    paper_trading: bool = False
    yes_token_id: str = ""
    no_token_id: str = ""

    @property
    def cycle_id(self) -> str:
        sym = str(self.symbol).lower().strip()
        ep = str(self.epoch).strip()
        return f"{sym}/{ep}/{int(self.epoch_start_unix)}"


class TradingCycleJournal:
    """
    Append-only NDJSON writer scoped to one market cycle.

    Every row includes ``cycle_id``, ``run_cycle``, ``slug``, ``seq``, etc. so
    trades can be grouped when reading ``trading_process.jsonl``.
    """

    def __init__(
        self,
        path: Path | None,
        key: TradingCycleKey,
        *,
        tag: str = "",
        next_slug_prediction_enabled: bool = False,
        next_slug_prediction_min_strength: float = 3.0,
        slug_early_prediction_enabled: bool = True,
        slug_early_prediction_min_strength: float = 1.5,
        slug_early_prediction_min_spot_btc: float = 15.0,
        slug_prediction_model: str = "ns_mrs_v3",
    ) -> None:
        self.path = path
        self.key = key
        self.tag = tag
        self.next_slug_prediction_enabled = bool(next_slug_prediction_enabled)
        self.next_slug_prediction_min_strength = float(next_slug_prediction_min_strength)
        self.slug_early_prediction_enabled = bool(slug_early_prediction_enabled)
        self.slug_early_prediction_min_strength = float(slug_early_prediction_min_strength)
        self.slug_early_prediction_min_spot_btc = float(slug_early_prediction_min_spot_btc)
        self.slug_prediction_model = str(slug_prediction_model or "ns_mrs_v3")
        self._seq = 0

    def update_key(self, **fields: Any) -> None:
        for name, value in fields.items():
            if hasattr(self.key, name):
                setattr(self.key, name, value)

    def base_fields(self, *, compact: bool = False) -> dict[str, Any]:
        k = self.key
        base: dict[str, Any] = {
            "run_cycle": int(k.run_cycle),
            "symbol": str(k.symbol).lower().strip(),
            "slug": k.slug,
            "paper_trading": bool(k.paper_trading),
            "tag": self.tag,
        }
        if compact:
            return base
        return {
            "cycle_id": k.cycle_id,
            **base,
            "epoch": str(k.epoch).strip(),
            "epoch_start_unix": int(k.epoch_start_unix),
            "epoch_end_unix": int(k.epoch_end_unix),
            "epoch_start_utc": datetime.fromtimestamp(
                int(k.epoch_start_unix), tz=UTC
            ).isoformat().replace("+00:00", "Z"),
            "epoch_end_utc": datetime.fromtimestamp(
                int(k.epoch_end_unix), tz=UTC
            ).isoformat().replace("+00:00", "Z"),
            "condition_id": k.condition_id,
        }

    def append(self, row: dict[str, Any], *, compact: bool = False) -> int:
        """Write one NDJSON line; return monotonic ``seq`` within this cycle."""
        if self.path is None:
            return 0
        self._seq += 1
        out = {
            **self.base_fields(compact=compact),
            "seq": self._seq,
            "ts_utc": utc_iso_z(),
            **row,
        }
        append_trading_jsonl(self.path, out)
        return self._seq

    def append_strategy(self, row: dict[str, Any]) -> int:
        """Compact cycle header + row (reserved for strategy-specific events)."""
        return self.append(row, compact=True)

    def log_cycle_start(self, **extra: Any) -> None:
        self.append({"event": "CYCLE_START", **extra}, compact=True)

    def log_cycle_end(self, **extra: Any) -> None:
        self.append({"event": "CYCLE_END", **extra}, compact=True)

    def log_user_trade(self, row: dict[str, Any]) -> None:
        """USER_TRADE from CLOB websocket during this cycle."""
        self.append(enrich_strategy_row_t_minus({"event": "USER_TRADE", **row}))

    def log_btc_slug_early_prediction(
        self,
        *,
        prev_tick: dict[str, Any],
        early_tick: dict[str, Any],
        prediction_phase: str = "t120",
    ) -> None:
        """
        ~120s into current slug: strike/spot snapshot + v3 prediction for this slug.

        SLUG_EARLY_TICK — metrics at t_minus ~181s (~120s after slug start).
        SLUG_PREDICTION — predicted win_outcome for the current slug (ns_mrs_v3).
        """
        from polybot5m.slug_predictor import predict_current_slug_outcome

        fields = build_btc_research_last_tick_fields(**early_tick)
        row: dict[str, Any] = {"event": "SLUG_EARLY_TICK", **fields}
        if prediction_phase != "t120":
            row["prediction_phase"] = prediction_phase
        self.append(row, compact=True)
        if not self.slug_early_prediction_enabled:
            return
        pred = predict_current_slug_outcome(
            prev_tick,
            early_tick,
            min_strength=self.slug_early_prediction_min_strength,
            min_spot_btc=self.slug_early_prediction_min_spot_btc,
            model=self.slug_prediction_model,
        )
        if pred is not None:
            pred_row: dict[str, Any] = {"event": "SLUG_PREDICTION", **pred}
            if prediction_phase != "t120":
                pred_row["prediction_phase"] = prediction_phase
            self.append(pred_row, compact=True)

    def log_btc_slug_research_end(
        self,
        *,
        last_tick: dict[str, Any],
        next_slug: str = "",
    ) -> None:
        """
        End-of-slug BTC research rows (always written, independent of log_mode).

        SLUG_LAST_TICK — last monitor tick strike/spot metrics for this slug.
        SLUG_WINNER — win token from final spot vs strike (YES if spot >= strike).
        SLUG_NEXT_PREDICTION — predicted win token for next_slug (ns_mrs_v1).
        """
        from polybot5m.data.slug_builder import build_structured_slug
        from polybot5m.next_slug_predictor import predict_next_slug_outcome

        fields = build_btc_research_last_tick_fields(**last_tick)
        self.append({"event": "SLUG_LAST_TICK", **fields}, compact=True)
        win = infer_btc_win_outcome(
            strike=last_tick.get("strike"),
            spot=last_tick.get("spot"),
        )
        k = self.key
        resolved_next = next_slug or build_structured_slug(
            k.symbol,
            k.epoch,
            int(k.epoch_end_unix),
        )
        winner_row: dict[str, Any] = {
            "event": "SLUG_WINNER",
            "win_outcome": win,
            "next_slug": resolved_next,
        }
        if win is not None:
            winner_row["strike"] = fields.get("strike")
            winner_row["spot"] = fields.get("spot")
        self.append(winner_row, compact=True)

        if self.next_slug_prediction_enabled:
            pred = predict_next_slug_outcome(
                last_tick,
                min_strength=self.next_slug_prediction_min_strength,
            )
            if pred is not None:
                self.append(
                    {
                        "event": "SLUG_NEXT_PREDICTION",
                        "next_slug": resolved_next,
                        **pred,
                    },
                    compact=True,
                )


def build_btc_strategy_fields(
    *,
    spot_minus_strike_btc: float | None = None,
    averge_spot_minus_btc: float | None = None,
    difference_rate_btc: float | None = None,
    max_spot_minus_strike_btc: float | None = None,
    min_spot_minus_strike_btc: float | None = None,
    btc_yes_best_ask: float = 0.0,
    btc_yes_best_bid: float = 0.0,
    btc_no_best_ask: float = 0.0,
    btc_no_best_bid: float = 0.0,
) -> dict[str, Any]:
    """BTC strike/spot metrics and top-of-book for strategy JSONL rows."""
    out: dict[str, Any] = {}
    if spot_minus_strike_btc is not None:
        out["spot_minus_strike_btc"] = round(float(spot_minus_strike_btc), 6)
    if averge_spot_minus_btc is not None:
        out["averge_spot_minus_btc"] = round(float(averge_spot_minus_btc), 5)
    if difference_rate_btc is not None:
        out["difference_rate_btc"] = round(float(difference_rate_btc), 2)
    if max_spot_minus_strike_btc is not None:
        out["max_spot_minus_strike_btc"] = round(float(max_spot_minus_strike_btc), 4)
    if min_spot_minus_strike_btc is not None:
        out["min_spot_minus_strike_btc"] = round(float(min_spot_minus_strike_btc), 4)
    if btc_yes_best_ask > 0:
        out["btc_yes_best_ask"] = round(float(btc_yes_best_ask), 4)
    if btc_yes_best_bid > 0:
        out["btc_yes_best_bid"] = round(float(btc_yes_best_bid), 4)
    if btc_no_best_ask > 0:
        out["btc_no_best_ask"] = round(float(btc_no_best_ask), 4)
    if btc_no_best_bid > 0:
        out["btc_no_best_bid"] = round(float(btc_no_best_bid), 4)
    return out


def build_btc_research_last_tick_fields(
    *,
    spot_minus_strike_btc: float | None = None,
    averge_spot_minus_btc: float | None = None,
    difference_rate_btc: float | None = None,
    max_spot_minus_strike_btc: float | None = None,
    min_spot_minus_strike_btc: float | None = None,
    cl_btc_minus_twap_60s: float | None = None,
    min_yes_best_ask: float | None = None,
    min_no_best_ask: float | None = None,
    strike: float | None = None,
    spot: float | None = None,
    t_minus_s: float | None = None,
    btc_yes_best_ask: float | None = None,
    btc_yes_best_bid: float | None = None,
    btc_no_best_ask: float | None = None,
    btc_no_best_bid: float | None = None,
) -> dict[str, Any]:
    """BTC last-tick strike/spot metrics for slug-to-slug research JSONL."""
    out = build_btc_strategy_fields(
        spot_minus_strike_btc=spot_minus_strike_btc,
        averge_spot_minus_btc=averge_spot_minus_btc,
        difference_rate_btc=difference_rate_btc,
        max_spot_minus_strike_btc=max_spot_minus_strike_btc,
        min_spot_minus_strike_btc=min_spot_minus_strike_btc,
        btc_yes_best_ask=float(btc_yes_best_ask or 0),
        btc_yes_best_bid=float(btc_yes_best_bid or 0),
        btc_no_best_ask=float(btc_no_best_ask or 0),
        btc_no_best_bid=float(btc_no_best_bid or 0),
    )
    rate = averge_spot_minus_btc_rate(spot_minus_strike_btc, averge_spot_minus_btc)
    if rate is not None:
        out["averge_spot_minus_btc_rate"] = round(float(rate), 4)
    if strike is not None and float(strike) > 0:
        out["strike"] = round(float(strike), 6)
    if spot is not None and float(spot) > 0:
        out["spot"] = round(float(spot), 6)
    if t_minus_s is not None:
        out["t_minus_s"] = round(float(t_minus_s), 3)
    if cl_btc_minus_twap_60s is not None:
        out["cl_btc_minus_twap_60s"] = round(float(cl_btc_minus_twap_60s), 6)
    if min_yes_best_ask is not None:
        out["min_yes_best_ask"] = round(float(min_yes_best_ask), 4)
    if min_no_best_ask is not None:
        out["min_no_best_ask"] = round(float(min_no_best_ask), 4)
    if btc_yes_best_ask is not None:
        out["btc_yes_best_ask"] = round(float(btc_yes_best_ask), 4)
    if btc_yes_best_bid is not None:
        out["btc_yes_best_bid"] = round(float(btc_yes_best_bid), 4)
    if btc_no_best_ask is not None:
        out["btc_no_best_ask"] = round(float(btc_no_best_ask), 4)
    if btc_no_best_bid is not None:
        out["btc_no_best_bid"] = round(float(btc_no_best_bid), 4)
    return out


def infer_btc_win_outcome(*, strike: float | None, spot: float | None) -> str | None:
    """YES when spot >= strike at epoch end; NO otherwise. None if inputs missing."""
    if strike is None or spot is None:
        return None
    if float(strike) <= 0 or float(spot) <= 0:
        return None
    return "YES" if float(spot) >= float(strike) else "NO"


@dataclass
class BtcStrategySnapshot:
    """Latest BTC strike/spot metrics and BTC market top-of-book for strategy JSONL."""

    spot_minus_strike_btc: float | None = None
    averge_spot_minus_btc: float | None = None
    difference_rate_btc: float | None = None
    max_spot_minus_strike_btc: float | None = None
    min_spot_minus_strike_btc: float | None = None
    yes_best_ask: float = 0.0
    yes_best_bid: float = 0.0
    no_best_ask: float = 0.0
    no_best_bid: float = 0.0
    _sms_extrema: SpotMinusStrikeEpochExtrema = field(
        default_factory=SpotMinusStrikeEpochExtrema,
        repr=False,
    )

    def record_spot_minus_strike_btc(self, sms: float | None) -> None:
        """Update epoch running min/max from a new spot_minus_strike sample."""
        lo, hi = self._sms_extrema.record(sms)
        self.min_spot_minus_strike_btc = lo
        self.max_spot_minus_strike_btc = hi

    def reset_epoch(self) -> None:
        """Clear per-epoch strike/spot accumulators (new 5m window)."""
        self.spot_minus_strike_btc = None
        self.averge_spot_minus_btc = None
        self.difference_rate_btc = None
        self.max_spot_minus_strike_btc = None
        self.min_spot_minus_strike_btc = None
        self._sms_extrema = SpotMinusStrikeEpochExtrema()

    def as_log_fields(self) -> dict[str, Any]:
        return build_btc_strategy_fields(
            spot_minus_strike_btc=self.spot_minus_strike_btc,
            averge_spot_minus_btc=self.averge_spot_minus_btc,
            difference_rate_btc=self.difference_rate_btc,
            max_spot_minus_strike_btc=self.max_spot_minus_strike_btc,
            min_spot_minus_strike_btc=self.min_spot_minus_strike_btc,
            btc_yes_best_ask=self.yes_best_ask,
            btc_yes_best_bid=self.yes_best_bid,
            btc_no_best_ask=self.no_best_ask,
            btc_no_best_bid=self.no_best_bid,
        )


def strategy_phase_from_event(event: str) -> str:
    """Map strategy event name prefix to a normalized phase label."""
    return ""


def resolve_trading_process_path(settings: Any) -> Path | None:
    """Read liquidity_maker.trading_process_jsonl."""
    lm = getattr(settings, "liquidity_maker", None)
    if lm is None:
        return None
    raw = getattr(lm, "trading_process_jsonl", "") or ""
    raw = str(raw).strip()
    if not raw:
        return None
    return Path(raw).expanduser().resolve()


def load_last_btc_slug_last_tick_from_jsonl(path: str | Path | None) -> dict[str, Any] | None:
    """Most recent BTC SLUG_LAST_TICK row — restores prev-slug state after bot restart."""
    if path is None:
        return None
    p = Path(path).expanduser()
    if not p.is_file():
        return None
    last: dict[str, Any] | None = None
    try:
        with p.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if o.get("symbol") == "btc" and o.get("event") == "SLUG_LAST_TICK":
                    last = o
    except OSError:
        return None
    if last is None:
        return None
    return {
        "spot_minus_strike_btc": last.get("spot_minus_strike_btc"),
        "averge_spot_minus_btc": last.get("averge_spot_minus_btc"),
        "difference_rate_btc": last.get("difference_rate_btc"),
        "max_spot_minus_strike_btc": last.get("max_spot_minus_strike_btc"),
        "min_spot_minus_strike_btc": last.get("min_spot_minus_strike_btc"),
        "strike": last.get("strike"),
        "spot": last.get("spot"),
        "t_minus_s": last.get("t_minus_s"),
        "btc_yes_best_ask": last.get("btc_yes_best_ask") or 0,
        "btc_yes_best_bid": last.get("btc_yes_best_bid") or 0,
        "btc_no_best_ask": last.get("btc_no_best_ask") or 0,
        "btc_no_best_bid": last.get("btc_no_best_bid") or 0,
    }


def append_trading_jsonl(path: str | Path | None, row: dict[str, Any]) -> None:
    if path is None:
        return
    raw = str(path).strip()
    if not raw:
        return
    p = Path(raw).expanduser()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(row, default=str) + "\n"
        with open(p, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception as e:
        print(f"  trading_process_jsonl write error: {e}")
