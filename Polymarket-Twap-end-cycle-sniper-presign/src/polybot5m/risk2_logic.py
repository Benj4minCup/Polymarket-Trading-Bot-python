"""Risk2 exit after Buy1 fill: consecutive low best_bid triggers GTC sell."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

Risk2Outcome = Literal["YES", "NO"]


@dataclass
class Risk2Config:
    enabled: bool = False
    bid_max: float = 0.5
    low_bid_ticks: int = 2
    limit_price: float = 0.01
    symbol: str = "btc"
    epoch: str = "5m"


@dataclass
class Risk2Tracker:
    """Post-Buy1 fill exit: sell when bought-side best_bid stays below threshold."""

    config: Risk2Config
    buy1_outcome: str | None = None
    buy1_submitted: bool = False
    baseline_rem_yes: float = 0.0
    baseline_rem_no: float = 0.0
    filled_shares: float | None = None
    low_bid_streak: int = 0
    sold: bool = False
    peer_frozen: bool = False

    @property
    def active(self) -> bool:
        return (
            bool(self.config.enabled)
            and self.buy1_submitted
            and not self.sold
            and not self.peer_frozen
        )

    def freeze_for_peer_risk(self) -> None:
        """Stop Risk2 for this slug after Risk1/Risk3 triggers (mutual exclusivity)."""
        self.peer_frozen = True

    def on_buy1_submitted(self, outcome: str, *, rem_yes: float, rem_no: float) -> None:
        self.buy1_outcome = str(outcome or "").upper().strip() or None
        self.buy1_submitted = True
        self.baseline_rem_yes = float(rem_yes)
        self.baseline_rem_no = float(rem_no)

    def _side_rem(self, *, rem_yes: float, rem_no: float) -> float:
        if self.buy1_outcome == "YES":
            return float(rem_yes)
        return float(rem_no)

    def _baseline_rem(self) -> float:
        if self.buy1_outcome == "YES":
            return float(self.baseline_rem_yes)
        return float(self.baseline_rem_no)

    def _bought_best_bid(self, *, best_bid_yes: float, best_bid_no: float) -> float:
        if self.buy1_outcome == "YES":
            return float(best_bid_yes)
        return float(best_bid_no)

    def detect_fill(self, *, rem_yes: float, rem_no: float) -> float | None:
        """Return newly detected fill size from rem delta, else None."""
        if not self.buy1_submitted or self.buy1_outcome is None:
            return None
        if self.filled_shares is not None:
            return None
        delta = self._side_rem(rem_yes=rem_yes, rem_no=rem_no) - self._baseline_rem()
        if delta <= 1e-6:
            return None
        self.filled_shares = float(delta)
        return self.filled_shares

    def evaluate(
        self,
        *,
        rem_yes: float,
        rem_no: float,
        best_bid_yes: float,
        best_bid_no: float,
    ) -> Risk2Outcome | None:
        """Return bought-side outcome when this tick should submit sell, else None."""
        if not self.active or self.buy1_outcome is None:
            return None

        self.detect_fill(rem_yes=rem_yes, rem_no=rem_no)
        if self.filled_shares is None or self.filled_shares <= 0:
            return None

        bid_max = float(self.config.bid_max)
        need_ticks = max(1, int(self.config.low_bid_ticks))
        bid = self._bought_best_bid(best_bid_yes=best_bid_yes, best_bid_no=best_bid_no)

        if bid < bid_max:
            self.low_bid_streak += 1
        else:
            self.low_bid_streak = 0

        if self.low_bid_streak >= need_ticks:
            return self.buy1_outcome  # type: ignore[return-value]
        return None

    def on_sell_submitted(self) -> None:
        self.sold = True

    def sell_shares(self) -> float | None:
        if self.filled_shares is None or self.filled_shares <= 0:
            return None
        return float(self.filled_shares)

    def to_summary(self, *, prefix: str = "risk2") -> dict[str, Any]:
        return {
            f"{prefix}_submitted": self.buy1_submitted,
            f"{prefix}_filled": self.filled_shares is not None,
            f"{prefix}_filled_shares": self.filled_shares,
            f"{prefix}_low_bid_streak": self.low_bid_streak,
            f"{prefix}_sold": self.sold,
            f"{prefix}_buy1_outcome": self.buy1_outcome,
        }


__all__ = [
    "Risk2Config",
    "Risk2Outcome",
    "Risk2Tracker",
]
