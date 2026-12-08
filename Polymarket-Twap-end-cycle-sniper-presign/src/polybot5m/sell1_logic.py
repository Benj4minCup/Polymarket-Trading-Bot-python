"""Sell1 hedge after Buy3: Coinbase tick delta triggers opposite-side GTC buy."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

Sell1Outcome = Literal["YES", "NO"]


@dataclass
class Sell1Config:
    enabled: bool = False
    d_cb_btc_threshold: float = 2.5
    opposite_ask_min: float = 0.08
    limit_price: float = 0.99
    symbol: str = "btc"
    epoch: str = "5m"


@dataclass
class Sell1Tracker:
    """Post-Buy3 hedge: arm on Coinbase tick delta, hedge opposite side at ask gate."""

    config: Sell1Config
    buy3_outcome: str | None = None
    buy3_shares: float | None = None
    armed: bool = False
    hedged: bool = False
    waiting_for_ask: bool = False
    last_arm_d_cb_btc: float | None = None

    @property
    def active(self) -> bool:
        return bool(self.config.enabled) and self.buy3_outcome is not None and not self.hedged

    def on_buy3_submitted(self, outcome: str, shares: float) -> None:
        self.buy3_outcome = str(outcome or "").upper().strip() or None
        self.buy3_shares = float(shares)

    def _opposite_outcome(self) -> Sell1Outcome | None:
        if self.buy3_outcome == "YES":
            return "NO"
        if self.buy3_outcome == "NO":
            return "YES"
        return None

    def _opposite_ask(self, *, best_ask_yes: float, best_ask_no: float) -> float:
        if self.buy3_outcome == "YES":
            return float(best_ask_no)
        return float(best_ask_yes)

    def evaluate(
        self,
        *,
        d_cb_btc: float | None,
        best_ask_yes: float,
        best_ask_no: float,
    ) -> Sell1Outcome | None:
        """Return opposite hedge outcome when this tick should submit, else None."""
        if not self.active:
            return None
        if self.buy3_shares is None or self.buy3_shares <= 0:
            return None

        threshold = float(self.config.d_cb_btc_threshold)
        ask_min = float(self.config.opposite_ask_min)

        if not self.armed:
            if d_cb_btc is None:
                return None
            d = float(d_cb_btc)
            if self.buy3_outcome == "YES":
                if not (d < -threshold):
                    return None
            elif self.buy3_outcome == "NO":
                if not (d > threshold):
                    return None
            else:
                return None
            self.armed = True
            self.last_arm_d_cb_btc = d

        opp_ask = self._opposite_ask(best_ask_yes=best_ask_yes, best_ask_no=best_ask_no)
        if opp_ask > ask_min:
            return self._opposite_outcome()
        self.waiting_for_ask = True
        return None

    def on_hedge_submitted(self) -> None:
        self.hedged = True
        self.waiting_for_ask = False

    def hedge_shares(self) -> float | None:
        if self.buy3_shares is None or self.buy3_shares <= 0:
            return None
        return float(self.buy3_shares)

    def to_summary(self, *, prefix: str = "sell1") -> dict[str, Any]:
        return {
            f"{prefix}_armed": self.armed,
            f"{prefix}_hedged": self.hedged,
            f"{prefix}_waiting_for_ask": self.waiting_for_ask,
            f"{prefix}_buy3_outcome": self.buy3_outcome,
        }


__all__ = [
    "Sell1Config",
    "Sell1Outcome",
    "Sell1Tracker",
]
