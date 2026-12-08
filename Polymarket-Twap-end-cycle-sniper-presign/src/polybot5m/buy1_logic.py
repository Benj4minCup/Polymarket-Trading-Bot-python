"""Reversal buy gate: last-minute TWAP-vs-spot opposite-sign entry on BTC 5m."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any, Literal

from polybot5m.buy_sizing import fixed_size_shares

ReversalBuyOutcome = Literal["YES", "NO"]
Buy1Outcome = ReversalBuyOutcome


@dataclass
class ReversalBuyConfig:
    enabled: bool = False
    # Active when t_minus_min_s < t_minus_s <= t_minus_max_s.
    t_minus_max_s: float = 60.0
    t_minus_min_s: float = 0.0
    spot_abs_max: float = 30.0
    twap_vs_spot_mult: float = 2.0
    lookback_ticks: int = 10
    limit_price: float = 0.99
    size_shares: float = 5.0
    max_buys_per_slug: int = 1
    symbol: str = "btc"
    epoch: str = "5m"
    min_best_ask: float | None = None
    max_best_ask: float = 0.50


Buy1Config = ReversalBuyConfig


@dataclass
class ReversalBuyTracker:
    """Per-slug reversal buy state (BTC 5m) with rolling tick history."""

    config: ReversalBuyConfig
    buys_fired: int = 0
    last_outcome: str | None = None
    slug_locked: bool = False
    _twap_hist: deque[float] = field(default_factory=deque)
    _ask_yes_hist: deque[float] = field(default_factory=deque)
    _ask_no_hist: deque[float] = field(default_factory=deque)

    def __post_init__(self) -> None:
        n = max(1, int(self.config.lookback_ticks))
        self._twap_hist = deque(maxlen=n)
        self._ask_yes_hist = deque(maxlen=n + 1)
        self._ask_no_hist = deque(maxlen=n + 1)

    @property
    def active(self) -> bool:
        return bool(self.config.enabled) and not self.slug_locked

    def freeze_slug(self) -> None:
        """Stop further Buy1/Buy2 evaluates on this slug (e.g. after Risk3 trigger)."""
        self.slug_locked = True
        cap = max(1, int(self.config.max_buys_per_slug))
        if self.buys_fired < cap:
            self.buys_fired = cap

    def _in_window(self, t_minus_s: float) -> bool:
        lo = float(self.config.t_minus_min_s)
        hi = float(self.config.t_minus_max_s)
        t = float(t_minus_s)
        return lo < t <= hi

    def _record(
        self,
        *,
        cl_btc_minus_twap_60s: float,
        best_ask_yes: float,
        best_ask_no: float,
    ) -> None:
        self._twap_hist.append(float(cl_btc_minus_twap_60s))
        self._ask_yes_hist.append(float(best_ask_yes))
        self._ask_no_hist.append(float(best_ask_no))

    def _passes_target_ask_band(self, outcome: ReversalBuyOutcome, ay: float, an: float) -> bool:
        try:
            side_ask = an if outcome == "NO" else ay
            floor = self.config.min_best_ask
            if floor is not None and side_ask < float(floor):
                return False
            if side_ask > float(self.config.max_best_ask):
                return False
            return True
        except (TypeError, ValueError):
            return False

    def evaluate(
        self,
        *,
        t_minus_s: float,
        spot_minus_strike_btc: float | None,
        cl_btc_minus_twap_60s: float | None,
        best_ask_yes: float,
        best_ask_no: float,
    ) -> ReversalBuyOutcome | None:
        if not self.active or self.slug_locked:
            return None
        if self.buys_fired >= max(1, int(self.config.max_buys_per_slug)):
            return None
        if cl_btc_minus_twap_60s is None or spot_minus_strike_btc is None:
            return None
        try:
            sms = float(spot_minus_strike_btc)
            cl = float(cl_btc_minus_twap_60s)
            ay = float(best_ask_yes)
            an = float(best_ask_no)
        except (TypeError, ValueError):
            return None

        self._record(cl_btc_minus_twap_60s=cl, best_ask_yes=ay, best_ask_no=an)

        if not self._in_window(t_minus_s):
            return None

        n = max(1, int(self.config.lookback_ticks))
        if len(self._twap_hist) < n:
            return None
        if len(self._ask_yes_hist) < n + 1 or len(self._ask_no_hist) < n + 1:
            return None

        avg_cl = sum(self._twap_hist) / float(len(self._twap_hist))
        spot_cap = float(self.config.spot_abs_max)
        mult = float(self.config.twap_vs_spot_mult)
        abs_sms = abs(sms)
        if not (0.0 < abs_sms < spot_cap):
            return None
        if abs(avg_cl) <= mult * abs_sms:
            return None
        if sms * avg_cl >= 0.0:
            return None

        outcome: ReversalBuyOutcome | None = None
        if sms > 0.0:
            ask_ago = float(self._ask_no_hist[0])
            if an <= 0.0 or ask_ago <= 0.0:
                return None
            if an <= ask_ago:
                return None
            outcome = "NO"
        else:
            ask_ago = float(self._ask_yes_hist[0])
            if ay <= 0.0 or ask_ago <= 0.0:
                return None
            if ay <= ask_ago:
                return None
            outcome = "YES"

        if outcome is None or not self._passes_target_ask_band(outcome, ay, an):
            return None
        return outcome

    def avg_cl_btc_minus_twap_60s(self) -> float | None:
        if not self._twap_hist:
            return None
        return sum(self._twap_hist) / float(len(self._twap_hist))

    def on_buy_submitted(self, outcome: str) -> None:
        self.buys_fired += 1
        self.last_outcome = str(outcome or "").upper().strip() or None

    def size_shares(self) -> float | None:
        return fixed_size_shares(self.config.size_shares)

    def to_summary(self, *, prefix: str = "buy1") -> dict[str, Any]:
        return {
            f"{prefix}_count": self.buys_fired,
            f"{prefix}_last_outcome": self.last_outcome,
        }


Buy1Tracker = ReversalBuyTracker


__all__ = [
    "Buy1Config",
    "Buy1Outcome",
    "Buy1Tracker",
    "ReversalBuyConfig",
    "ReversalBuyOutcome",
    "ReversalBuyTracker",
]
