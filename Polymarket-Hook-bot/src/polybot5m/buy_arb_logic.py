"""Buy1/Buy2 late-slug limit-buy logic (N-tick best_ask rise → GTC buy → opposite buy)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

BuyAction = Literal["BUY1", "BUY2"]


def opposite_outcome(outcome: str) -> str:
    o = str(outcome or "").upper().strip()
    return "NO" if o == "YES" else "YES"


@dataclass
class BuyArbConfig:
    buy1_enabled: bool = False
    buy2_enabled: bool = False
    symbol_enabled: bool = False
    t_minus_max_s: float = 5.0
    consecutive_ticks: int = 3
    max_pairs_per_slug: int = 5
    limit_price: float = 0.99
    size_shares: float = 100.0
    min_best_ask: float = 0.10
    max_best_ask: float = 0.95
    spot_filter_enabled: bool = False
    min_spot_minus_strike_btc: float = 5.0
    max_spot_minus_strike_btc: float = 23.0


def spot_ok_for_buy1_outcome(
    spot_minus_strike_btc: float | None,
    outcome: str,
    *,
    min_spot: float,
    max_spot: float,
) -> bool:
    """YES: spot in [min, max]; NO: spot in [-max, -min] (USD vs strike)."""
    if spot_minus_strike_btc is None:
        return False
    sms = float(spot_minus_strike_btc)
    lo = float(min_spot)
    hi = float(max_spot)
    o = str(outcome or "").upper().strip()
    if o == "YES":
        return lo <= sms <= hi
    if o == "NO":
        return -hi <= sms <= -lo
    return False


@dataclass
class BuyArbTracker:
    """Per-slug state: ask streak detection, buy1/buy2 scheduling (max N pairs)."""

    config: BuyArbConfig
    _yes_asks: list[float] = field(default_factory=list)
    _no_asks: list[float] = field(default_factory=list)
    pairs_fired: int = 0
    buy1_count: int = 0
    buy2_count: int = 0
    _scheduled_buy2_outcome: str | None = None

    @property
    def active(self) -> bool:
        cfg = self.config
        return bool(cfg.symbol_enabled and (cfg.buy1_enabled or cfg.buy2_enabled))

    def reset_ask_history(self) -> None:
        self._yes_asks.clear()
        self._no_asks.clear()

    def record_asks(self, *, t_minus_s: float, best_ask_yes: float, best_ask_no: float) -> None:
        if t_minus_s > float(self.config.t_minus_max_s):
            self.reset_ask_history()
            return
        n = max(2, int(self.config.consecutive_ticks))
        if best_ask_yes > 0:
            self._yes_asks.append(float(best_ask_yes))
            if len(self._yes_asks) > n:
                self._yes_asks = self._yes_asks[-n:]
        else:
            self._yes_asks.clear()
        if best_ask_no > 0:
            self._no_asks.append(float(best_ask_no))
            if len(self._no_asks) > n:
                self._no_asks = self._no_asks[-n:]
        else:
            self._no_asks.clear()

    def _is_rising(self, history: list[float]) -> bool:
        n = int(self.config.consecutive_ticks)
        if len(history) < n:
            return False
        seg = history[-n:]
        return all(seg[i] < seg[i + 1] for i in range(n - 1))

    def _ask_in_range(self, best_ask: float) -> bool:
        lo = float(self.config.min_best_ask)
        hi = float(self.config.max_best_ask)
        px = float(best_ask)
        return lo <= px <= hi

    def _passes_spot_filter(self, outcome: str, spot_minus_strike_btc: float | None) -> bool:
        cfg = self.config
        if not cfg.spot_filter_enabled:
            return True
        return spot_ok_for_buy1_outcome(
            spot_minus_strike_btc,
            outcome,
            min_spot=cfg.min_spot_minus_strike_btc,
            max_spot=cfg.max_spot_minus_strike_btc,
        )

    def pop_scheduled_buy2(self) -> str | None:
        """Return opposite outcome scheduled on the previous tick (buy2), if any."""
        if not self.config.buy2_enabled or not self.config.buy1_enabled:
            self._scheduled_buy2_outcome = None
            return None
        outcome = self._scheduled_buy2_outcome
        self._scheduled_buy2_outcome = None
        return outcome

    def evaluate_buy1(
        self,
        *,
        t_minus_s: float,
        best_ask_yes: float,
        best_ask_no: float,
        spot_minus_strike_btc: float | None = None,
    ) -> str | None:
        cfg = self.config
        if not cfg.buy1_enabled or not cfg.symbol_enabled:
            return None
        if self._scheduled_buy2_outcome is not None:
            return None
        if self.pairs_fired >= int(cfg.max_pairs_per_slug):
            return None
        if t_minus_s > float(cfg.t_minus_max_s):
            return None
        if (
            self._is_rising(self._yes_asks)
            and self._ask_in_range(best_ask_yes)
            and self._passes_spot_filter("YES", spot_minus_strike_btc)
        ):
            return "YES"
        if (
            self._is_rising(self._no_asks)
            and self._ask_in_range(best_ask_no)
            and self._passes_spot_filter("NO", spot_minus_strike_btc)
        ):
            return "NO"
        return None

    def on_buy1_submitted(self, outcome: str) -> None:
        self.pairs_fired += 1
        self.buy1_count += 1
        if self.config.buy2_enabled and self.config.buy1_enabled:
            self._scheduled_buy2_outcome = opposite_outcome(outcome)

    def on_buy2_submitted(self) -> None:
        self.buy2_count += 1

    def to_summary(self) -> dict[str, Any]:
        return {
            "buy1_count": self.buy1_count,
            "buy2_count": self.buy2_count,
            "buy_pairs_fired": self.pairs_fired,
        }


def symbol_buy_enabled(
    *,
    symbol: str,
    btc_buy_enable: bool,
    eth_buy_enable: bool,
    sol_buy_enable: bool,
    xrp_buy_enable: bool,
) -> bool:
    sym = str(symbol or "").lower().strip()
    flags = {
        "btc": bool(btc_buy_enable),
        "eth": bool(eth_buy_enable),
        "sol": bool(sol_buy_enable),
        "xrp": bool(xrp_buy_enable),
    }
    return bool(flags.get(sym, False))
