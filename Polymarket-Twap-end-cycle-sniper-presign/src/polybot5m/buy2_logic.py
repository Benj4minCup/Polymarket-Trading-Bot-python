"""Buy2: last seconds — 3 consecutive best_ask up-moves (4 samples) and last ask >= floor."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any, Literal

from polybot5m.buy_sizing import fixed_size_shares

Buy2Outcome = Literal["YES", "NO"]


@dataclass
class Buy2Config:
    enabled: bool = False
    t_minus_max_s: float = 5.0
    t_minus_min_s: float = 0.0
    # Consecutive strict up-moves required (3 → 4 samples: a < b < c < d).
    rising_ticks: int = 3
    min_best_ask: float = 0.6
    limit_price: float = 0.99
    size_shares: float = 50.0
    max_buy2s_per_slug: int = 1
    symbol: str = "btc"
    epoch: str = "5m"


@dataclass
class Buy2Tracker:
    """Per-slug Buy2 state: late window + rolling ask history; higher ask if both qualify."""

    config: Buy2Config
    buys_fired: int = 0
    last_outcome: str | None = None
    slug_locked: bool = False
    _ask_yes_hist: deque[float] = field(default_factory=deque)
    _ask_no_hist: deque[float] = field(default_factory=deque)

    def __post_init__(self) -> None:
        n = max(1, int(self.config.rising_ticks)) + 1
        self._ask_yes_hist = deque(maxlen=n)
        self._ask_no_hist = deque(maxlen=n)

    @property
    def active(self) -> bool:
        return bool(self.config.enabled) and not self.slug_locked

    def freeze_slug(self) -> None:
        """Stop further Buy2 on this slug."""
        self.slug_locked = True
        cap = max(1, int(self.config.max_buy2s_per_slug))
        if self.buys_fired < cap:
            self.buys_fired = cap

    def _in_window(self, t_minus_s: float) -> bool:
        lo = float(self.config.t_minus_min_s)
        hi = float(self.config.t_minus_max_s)
        t = float(t_minus_s)
        return lo < t <= hi

    def _hist_len(self) -> int:
        return max(1, int(self.config.rising_ticks)) + 1

    def _record_side(self, hist: deque[float], ask: float) -> None:
        if ask <= 0.0:
            hist.clear()
            return
        hist.append(ask)

    def _record(self, *, best_ask_yes: float, best_ask_no: float) -> None:
        self._record_side(self._ask_yes_hist, float(best_ask_yes))
        self._record_side(self._ask_no_hist, float(best_ask_no))

    @staticmethod
    def _strictly_rising(hist: deque[float], need: int) -> bool:
        if len(hist) < need:
            return False
        samples = list(hist)
        for i in range(1, len(samples)):
            if samples[i] <= samples[i - 1]:
                return False
        return True

    def _side_qualifies(self, hist: deque[float], last_ask: float) -> bool:
        need = self._hist_len()
        if last_ask <= 0.0:
            return False
        if last_ask < float(self.config.min_best_ask):
            return False
        return self._strictly_rising(hist, need)

    def evaluate(
        self,
        *,
        t_minus_s: float,
        best_ask_yes: float,
        best_ask_no: float,
    ) -> Buy2Outcome | None:
        if not self.active:
            return None
        cap = max(1, int(self.config.max_buy2s_per_slug))
        if self.buys_fired >= cap:
            return None
        try:
            ay = float(best_ask_yes)
            an = float(best_ask_no)
        except (TypeError, ValueError):
            return None

        self._record(best_ask_yes=ay, best_ask_no=an)

        if not self._in_window(t_minus_s):
            return None

        yes_ok = self._side_qualifies(self._ask_yes_hist, ay)
        no_ok = self._side_qualifies(self._ask_no_hist, an)
        if yes_ok and no_ok:
            return "YES" if ay >= an else "NO"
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

    def to_summary(self) -> dict[str, Any]:
        return {
            "buy2_count": self.buys_fired,
            "buy2_last_outcome": self.last_outcome,
        }


__all__ = [
    "Buy2Config",
    "Buy2Outcome",
    "Buy2Tracker",
]
