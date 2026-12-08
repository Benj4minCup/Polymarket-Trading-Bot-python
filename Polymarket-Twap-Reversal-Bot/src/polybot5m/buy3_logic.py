"""Buy3: ETH 5m late-book momentum — rising ask + tight spread in last seconds."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any, Literal

from polybot5m.buy_sizing import fixed_size_shares

Buy3Outcome = Literal["YES", "NO"]


@dataclass
class Buy3Config:
    enabled: bool = False
    # Active when t_minus_min_s < t_minus_s <= t_minus_max_s.
    t_minus_max_s: float = 5.0
    t_minus_min_s: float = 0.0
    spot_abs_max: float = 1.5
    rising_ask_ticks: int = 4
    spread_lookback_ticks: int = 4
    max_spread: float = 0.1
    min_best_ask: float = 0.7
    limit_price: float = 0.99
    size_shares: float = 10.0
    max_buys_per_slug: int = 1
    symbol: str = "eth"
    epoch: str = "5m"


@dataclass
class Buy3Tracker:
    """Per-slug Buy3 state with rolling YES/NO top-of-book history."""

    config: Buy3Config
    buys_fired: int = 0
    last_outcome: str | None = None
    _yes_ask_hist: deque[float] = field(default_factory=deque)
    _yes_bid_hist: deque[float] = field(default_factory=deque)
    _no_ask_hist: deque[float] = field(default_factory=deque)
    _no_bid_hist: deque[float] = field(default_factory=deque)

    def __post_init__(self) -> None:
        rising = max(1, int(self.config.rising_ask_ticks))
        spread_n = max(1, int(self.config.spread_lookback_ticks))
        hist_len = max(rising + 1, spread_n)
        self._yes_ask_hist = deque(maxlen=hist_len)
        self._yes_bid_hist = deque(maxlen=hist_len)
        self._no_ask_hist = deque(maxlen=hist_len)
        self._no_bid_hist = deque(maxlen=hist_len)

    @property
    def active(self) -> bool:
        return bool(self.config.enabled)

    def _in_window(self, t_minus_s: float) -> bool:
        lo = float(self.config.t_minus_min_s)
        hi = float(self.config.t_minus_max_s)
        t = float(t_minus_s)
        return lo < t <= hi

    def _record(
        self,
        *,
        best_ask_yes: float,
        best_bid_yes: float,
        best_ask_no: float,
        best_bid_no: float,
    ) -> None:
        self._yes_ask_hist.append(float(best_ask_yes))
        self._yes_bid_hist.append(float(best_bid_yes))
        self._no_ask_hist.append(float(best_ask_no))
        self._no_bid_hist.append(float(best_bid_no))

    @staticmethod
    def _strictly_rising(values: deque[float], n_increases: int) -> bool:
        need = n_increases + 1
        if len(values) < need:
            return False
        recent = list(values)[-need:]
        for i in range(1, len(recent)):
            if recent[i] <= recent[i - 1]:
                return False
        return True

    def _spreads_under_cap(
        self,
        ask_hist: deque[float],
        bid_hist: deque[float],
    ) -> bool:
        n = max(1, int(self.config.spread_lookback_ticks))
        cap = float(self.config.max_spread)
        if len(ask_hist) < n or len(bid_hist) < n:
            return False
        asks = list(ask_hist)[-n:]
        bids = list(bid_hist)[-n:]
        for ask, bid in zip(asks, bids, strict=True):
            if ask - bid >= cap:
                return False
        return True

    def _side_qualifies(
        self,
        outcome: Buy3Outcome,
        *,
        best_ask: float,
        ask_hist: deque[float],
        bid_hist: deque[float],
    ) -> bool:
        if best_ask < float(self.config.min_best_ask):
            return False
        rising = max(1, int(self.config.rising_ask_ticks))
        if not self._strictly_rising(ask_hist, rising):
            return False
        if not self._spreads_under_cap(ask_hist, bid_hist):
            return False
        return True

    def evaluate(
        self,
        *,
        t_minus_s: float,
        spot_minus_strike: float | None,
        best_ask_yes: float,
        best_bid_yes: float,
        best_ask_no: float,
        best_bid_no: float,
    ) -> Buy3Outcome | None:
        if not self.active:
            return None
        if self.buys_fired >= max(1, int(self.config.max_buys_per_slug)):
            return None
        if spot_minus_strike is None:
            return None
        try:
            sms = float(spot_minus_strike)
            ay = float(best_ask_yes)
            by = float(best_bid_yes)
            an = float(best_ask_no)
            bn = float(best_bid_no)
        except (TypeError, ValueError):
            return None

        self._record(
            best_ask_yes=ay,
            best_bid_yes=by,
            best_ask_no=an,
            best_bid_no=bn,
        )

        if not self._in_window(t_minus_s):
            return None

        spot_cap = float(self.config.spot_abs_max)
        abs_sms = abs(sms)
        if not (0.0 < abs_sms < spot_cap):
            return None

        yes_ok = self._side_qualifies(
            "YES",
            best_ask=ay,
            ask_hist=self._yes_ask_hist,
            bid_hist=self._yes_bid_hist,
        )
        no_ok = self._side_qualifies(
            "NO",
            best_ask=an,
            ask_hist=self._no_ask_hist,
            bid_hist=self._no_bid_hist,
        )
        if yes_ok and no_ok:
            return None
        if yes_ok:
            return "YES"
        if no_ok:
            return "NO"
        return None

    def on_buy_submitted(self, outcome: str) -> None:
        self.buys_fired += 1
        self.last_outcome = str(outcome or "").upper().strip() or None

    def size_shares(self) -> float | None:
        return fixed_size_shares(self.config.size_shares)

    def to_summary(self, *, prefix: str = "buy3") -> dict[str, Any]:
        return {
            f"{prefix}_count": self.buys_fired,
            f"{prefix}_last_outcome": self.last_outcome,
        }


__all__ = [
    "Buy3Config",
    "Buy3Outcome",
    "Buy3Tracker",
]
