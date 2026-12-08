"""Risk3 hedge after Buy1: opposite-side GTC buy on d_cb_btc vs scaled cl_twap gate."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

Risk3Outcome = Literal["YES", "NO"]


@dataclass
class Risk3Config:
    enabled: bool = False
    cl_twap_scale: float = 0.5
    opposite_ask_min: float = 0.06
    limit_price: float = 0.99
    symbol: str = "btc"
    epoch: str = "5m"


@dataclass
class Risk3Tracker:
    """Post-Buy1 hedge: d_cb_btc vs T = -scale * cl_btc_minus_twap_60s (inclusive bounds)."""

    config: Risk3Config
    buy1_outcome: str | None = None
    buy1_shares: float | None = None
    armed: bool = False
    hedged: bool = False
    waiting_for_ask: bool = False
    peer_frozen: bool = False
    defer_until_next_tick: bool = False
    last_threshold_t: float | None = None
    last_d_cb_btc: float | None = None
    last_arm_d_cb_btc: float | None = None

    @property
    def active(self) -> bool:
        return (
            bool(self.config.enabled)
            and self.buy1_outcome is not None
            and not self.hedged
            and not self.peer_frozen
        )

    def freeze_for_peer_risk(self) -> None:
        """Stop Risk3 for this slug after Risk1/Risk2 triggers (mutual exclusivity)."""
        self.peer_frozen = True

    def on_monitor_tick_start(self) -> None:
        """Allow evaluation from this monitor tick onward (not the Buy1 submit tick)."""
        self.defer_until_next_tick = False

    def on_buy1_submitted(self, outcome: str, shares: float) -> None:
        self.buy1_outcome = str(outcome or "").upper().strip() or None
        self.buy1_shares = float(shares)
        self.defer_until_next_tick = True

    def _opposite_outcome(self) -> Risk3Outcome | None:
        if self.buy1_outcome == "YES":
            return "NO"
        if self.buy1_outcome == "NO":
            return "YES"
        return None

    def _opposite_ask(self, *, best_ask_yes: float, best_ask_no: float) -> float:
        if self.buy1_outcome == "YES":
            return float(best_ask_no)
        return float(best_ask_yes)

    def evaluate(
        self,
        *,
        d_cb_btc: float | None,
        cl_btc_minus_twap_60s: float | None,
        best_ask_yes: float,
        best_ask_no: float,
    ) -> Risk3Outcome | None:
        """Return opposite hedge outcome when this tick should submit, else None."""
        if not self.active:
            return None
        if self.defer_until_next_tick:
            return None
        if self.buy1_shares is None or self.buy1_shares <= 0:
            return None

        ask_min = float(self.config.opposite_ask_min)

        if not self.armed:
            if d_cb_btc is None or cl_btc_minus_twap_60s is None:
                return None

            scale = float(self.config.cl_twap_scale)
            t = -scale * float(cl_btc_minus_twap_60s)
            d = float(d_cb_btc)
            self.last_threshold_t = t
            self.last_d_cb_btc = d

            if self.buy1_outcome == "YES":
                if not (d <= t):
                    return None
            elif self.buy1_outcome == "NO":
                if not (d >= t):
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
        if self.buy1_shares is None or self.buy1_shares <= 0:
            return None
        return float(self.buy1_shares)

    def to_summary(self, *, prefix: str = "risk3") -> dict[str, Any]:
        return {
            f"{prefix}_armed": self.armed,
            f"{prefix}_hedged": self.hedged,
            f"{prefix}_waiting_for_ask": self.waiting_for_ask,
            f"{prefix}_buy1_outcome": self.buy1_outcome,
            f"{prefix}_defer": self.defer_until_next_tick,
            f"{prefix}_threshold_t": self.last_threshold_t,
            f"{prefix}_d_cb_btc": self.last_d_cb_btc,
        }


__all__ = [
    "Risk3Config",
    "Risk3Outcome",
    "Risk3Tracker",
]
