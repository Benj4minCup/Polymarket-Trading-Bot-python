"""Buy3: late-band entry when one side best_ask is in [min, max]; pick higher ask if both qualify."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from polybot5m.buy_sizing import fixed_size_shares

Buy3Outcome = Literal["YES", "NO"]


@dataclass
class Buy3Config:
    enabled: bool = False
    t_minus_max_s: float = 100.0
    t_minus_min_s: float = 90.0
    min_best_ask: float = 0.6
    max_best_ask: float = 0.9
    limit_price: float = 0.99
    size_shares: float = 50.0
    max_buy3s_per_slug: int = 1
    symbol: str = "btc"
    epoch: str = "5m"
    spot_cl_compare_enabled: bool = False
    spot_cl_threshold_yes: float = 1.0
    spot_cl_threshold_no: float = -1.0


@dataclass
class Buy3Tracker:
    """Per-slug Buy3 state: time window + ask band, prefer higher ask when both sides qualify."""

    config: Buy3Config
    buys_fired: int = 0
    last_outcome: str | None = None
    slug_locked: bool = False

    @property
    def active(self) -> bool:
        return bool(self.config.enabled) and not self.slug_locked

    def freeze_slug(self) -> None:
        """Stop further Buy3 on this slug (e.g. after exit sell submitted)."""
        self.slug_locked = True
        cap = max(1, int(self.config.max_buy3s_per_slug))
        if self.buys_fired < cap:
            self.buys_fired = cap

    def _in_window(self, t_minus_s: float) -> bool:
        lo = float(self.config.t_minus_min_s)
        hi = float(self.config.t_minus_max_s)
        t = float(t_minus_s)
        return lo < t <= hi

    @staticmethod
    def _in_ask_band(ask: float, lo: float, hi: float) -> bool:
        if ask <= 0.0:
            return False
        return lo <= ask <= hi

    @staticmethod
    def _qualifies_yes(
        spot_minus_strike_btc: float | None,
        cl_btc_minus_twap_60s: float | None,
        *,
        threshold: float,
    ) -> bool:
        """Both spot signals above threshold → YES side may qualify."""
        if spot_minus_strike_btc is None or cl_btc_minus_twap_60s is None:
            return False
        th = float(threshold)
        return float(spot_minus_strike_btc) > th and float(cl_btc_minus_twap_60s) > th

    @staticmethod
    def _qualifies_no(
        spot_minus_strike_btc: float | None,
        cl_btc_minus_twap_60s: float | None,
        *,
        threshold: float,
    ) -> bool:
        """Both spot signals below threshold → NO side may qualify."""
        if spot_minus_strike_btc is None or cl_btc_minus_twap_60s is None:
            return False
        th = float(threshold)
        return float(spot_minus_strike_btc) < th and float(cl_btc_minus_twap_60s) < th

    def evaluate(
        self,
        *,
        t_minus_s: float,
        best_ask_yes: float,
        best_ask_no: float,
        spot_minus_strike_btc: float | None = None,
        cl_btc_minus_twap_60s: float | None = None,
    ) -> Buy3Outcome | None:
        if not self.active:
            return None
        cap = max(1, int(self.config.max_buy3s_per_slug))
        if self.buys_fired >= cap:
            return None
        if not self._in_window(t_minus_s):
            return None
        try:
            ay = float(best_ask_yes)
            an = float(best_ask_no)
            lo = float(self.config.min_best_ask)
            hi = float(self.config.max_best_ask)
        except (TypeError, ValueError):
            return None

        yes_ok = self._in_ask_band(ay, lo, hi)
        no_ok = self._in_ask_band(an, lo, hi)
        if self.config.spot_cl_compare_enabled:
            yes_ok = yes_ok and self._qualifies_yes(
                spot_minus_strike_btc,
                cl_btc_minus_twap_60s,
                threshold=float(self.config.spot_cl_threshold_yes),
            )
            no_ok = no_ok and self._qualifies_no(
                spot_minus_strike_btc,
                cl_btc_minus_twap_60s,
                threshold=float(self.config.spot_cl_threshold_no),
            )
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
            "buy3_count": self.buys_fired,
            "buy3_last_outcome": self.last_outcome,
        }


__all__ = [
    "Buy3Config",
    "Buy3Outcome",
    "Buy3Tracker",
]
