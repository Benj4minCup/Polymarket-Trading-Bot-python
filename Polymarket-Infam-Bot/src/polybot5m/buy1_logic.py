"""Buy1: BTC inf_btc magnitude streak → GTC limit buy YES or NO (one per slug)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Buy1Outcome = Literal["YES", "NO"]


@dataclass
class Buy1Config:
    enabled: bool = False
    # Active when buy1_t_minus_min_s <= t_minus_s <= buy1_t_minus_max_s.
    t_minus_max_s: float = 290.0
    t_minus_min_s: float = 15.0
    consecutive_ticks: int = 4
    yes_min_inf_btc: float = 0.6
    no_max_inf_btc: float = -0.6
    # Chosen-side best_ask must stay in [min, max] on every tick of the streak.
    min_best_ask: float = 0.2
    max_best_ask: float = 0.8
    limit_price: float = 0.99
    size_shares: float = 5.0
    # Future: raise above 1 to allow multiple Buy1s per slug.
    max_buys_per_slug: int = 1


@dataclass
class Buy1Tracker:
    """Per-slug state: rolling inf_btc + ask history and one-shot (or N) Buy1 fires."""

    config: Buy1Config
    _inf_history: list[float] = field(default_factory=list)
    _yes_ask_history: list[float] = field(default_factory=list)
    _no_ask_history: list[float] = field(default_factory=list)
    buys_fired: int = 0
    last_outcome: str | None = None
    # Set by Sell1 after Buy1 fill; cleared after Sell1 fill (allows re-entry).
    position_locked: bool = False

    @property
    def active(self) -> bool:
        return bool(self.config.enabled)

    def reset_history(self) -> None:
        self._inf_history.clear()
        self._yes_ask_history.clear()
        self._no_ask_history.clear()

    def lock_position(self) -> None:
        self.position_locked = True
        self.reset_history()

    def unlock_position(self) -> None:
        self.position_locked = False
        self.reset_history()

    def _in_window(self, t_minus_s: float) -> bool:
        lo = float(self.config.t_minus_min_s)
        hi = float(self.config.t_minus_max_s)
        return lo <= float(t_minus_s) <= hi

    def _ask_in_range(self, best_ask: float) -> bool:
        lo = float(self.config.min_best_ask)
        hi = float(self.config.max_best_ask)
        try:
            px = float(best_ask)
        except (TypeError, ValueError):
            return False
        return px > 0 and lo <= px <= hi

    def _asks_in_range(self, asks: list[float]) -> bool:
        return all(self._ask_in_range(a) for a in asks)

    def evaluate(
        self,
        *,
        t_minus_s: float,
        inf_btc: float,
        best_ask_yes: float,
        best_ask_no: float,
    ) -> Buy1Outcome | None:
        """
        Record inf_btc + asks and optionally return YES/NO when:
        - not position_locked (open Buy1 awaiting Sell1)
        - inside [t_minus_min, t_minus_max]
        - |inf| strictly rises across consecutive_ticks values (N values → N-1 increases)
        - all raw values > yes_min (YES) or all < no_max (NO)
        - chosen-side best_ask in [min_best_ask, max_best_ask] on all N streak ticks
        - buys_fired < max_buys_per_slug
        """
        if not self.active:
            return None
        if self.position_locked:
            return None
        if self.buys_fired >= max(1, int(self.config.max_buys_per_slug)):
            return None
        if not self._in_window(t_minus_s):
            self.reset_history()
            return None

        try:
            v = float(inf_btc)
            ay = float(best_ask_yes)
            an = float(best_ask_no)
        except (TypeError, ValueError):
            self.reset_history()
            return None

        n = max(2, int(self.config.consecutive_ticks))
        self._inf_history.append(v)
        self._yes_ask_history.append(ay)
        self._no_ask_history.append(an)
        if len(self._inf_history) > n:
            self._inf_history = self._inf_history[-n:]
            self._yes_ask_history = self._yes_ask_history[-n:]
            self._no_ask_history = self._no_ask_history[-n:]
        if len(self._inf_history) < n:
            return None

        seg = self._inf_history[-n:]
        yes_asks = self._yes_ask_history[-n:]
        no_asks = self._no_ask_history[-n:]
        abs_rising = all(abs(seg[i]) < abs(seg[i + 1]) for i in range(n - 1))
        if not abs_rising:
            return None

        yes_thr = float(self.config.yes_min_inf_btc)
        no_thr = float(self.config.no_max_inf_btc)
        if all(x > yes_thr for x in seg) and self._asks_in_range(yes_asks):
            return "YES"
        if all(x < no_thr for x in seg) and self._asks_in_range(no_asks):
            return "NO"
        return None

    def on_buy_submitted(self, outcome: str) -> None:
        self.buys_fired += 1
        self.last_outcome = str(outcome or "").upper().strip() or None
        self.reset_history()

    def to_summary(self) -> dict[str, Any]:
        return {
            "buy1_count": self.buys_fired,
            "buy1_last_outcome": self.last_outcome,
            "buy1_inf_history_len": len(self._inf_history),
            "buy1_position_locked": self.position_locked,
        }


__all__ = [
    "Buy1Config",
    "Buy1Outcome",
    "Buy1Tracker",
]
