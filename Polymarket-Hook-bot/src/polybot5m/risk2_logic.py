"""Risk2: after Buy1 fill, hedge opposite when spot_minus_strike_btc crosses side thresholds."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from polybot5m.buy_arb_logic import opposite_outcome
from polybot5m.data.user_channel_store import normalize_yes_no_outcome

_FILL_STATUSES = frozenset({"MATCHED", "MINED", "CONFIRMED"})


@dataclass(frozen=True)
class Risk2Config:
    enabled: bool = False
    buy1_enabled: bool = False
    t_minus_max_s: float = 10.0
    hedge_buy_price: float = 0.99
    yes_max_spot_minus_strike_btc: float = 3.5
    no_min_spot_minus_strike_btc: float = -3.6
    yes_hedge_size_mult: float = 2.0
    no_hedge_size_mult: float = 2.1


@dataclass
class _PendingBuy1:
    outcome: str
    order_id: str | None
    size: float
    matched: bool = False


@dataclass
class _Risk2Watch:
    outcome: str
    size: float
    fired: bool = False


@dataclass(frozen=True)
class Risk2Trigger:
    """One-shot risk2 opposite buy for a Buy1 fill."""

    bought_outcome: str
    size: float
    hedge_buy_price: float
    hedge_size: float
    spot_minus_strike_btc: float


@dataclass
class Risk2Tracker:
    """Track Buy1 fills and fire risk2 when spot_minus_strike_btc crosses thresholds."""

    config: Risk2Config
    _pending_buy1s: list[_PendingBuy1] = field(default_factory=list)
    _watches: list[_Risk2Watch] = field(default_factory=list)
    risk2_count: int = 0

    @property
    def active(self) -> bool:
        cfg = self.config
        return bool(cfg.enabled and cfg.buy1_enabled)

    def register_buy1(
        self,
        outcome: str,
        *,
        order_id: str | None,
        size: float,
        immediate_fill: bool = False,
    ) -> None:
        """Record a Buy1 before or after submit; arm risk2 on fill (or immediately in paper/dry_run)."""
        if not self.active:
            return
        o = str(outcome or "").upper().strip()
        if o not in ("YES", "NO"):
            return
        sz = float(size)
        if sz <= 0:
            return
        oid = str(order_id).strip() if order_id else None
        pending = _PendingBuy1(outcome=o, order_id=oid, size=sz)
        self._pending_buy1s.append(pending)
        if immediate_fill:
            pending.matched = True
            self._arm_watch(o, sz)

    def finalize_buy1(
        self,
        outcome: str,
        *,
        order_id: str | None,
        recent_trades: list[dict[str, Any]] | None = None,
        immediate_fill: bool = False,
        t_minus_s: float | None = None,
    ) -> None:
        """Attach order_id after submit and replay any fill events that arrived during submit."""
        if not self.active:
            return
        o = str(outcome or "").upper().strip()
        if o not in ("YES", "NO"):
            return
        pending = self._find_open_pending(o)
        if pending is None:
            return
        if order_id:
            pending.order_id = str(order_id).strip()
        if immediate_fill:
            if not pending.matched:
                pending.matched = True
                self._arm_watch(o, pending.size)
            return
        for row in recent_trades or ():
            self._try_match_fill(row, t_minus_s=t_minus_s)

    def cancel_pending_buy1(self, outcome: str) -> None:
        """Drop unmatched pending Buy1 after a failed submit."""
        o = str(outcome or "").upper().strip()
        self._pending_buy1s = [
            p for p in self._pending_buy1s if not (p.outcome == o and not p.matched)
        ]

    def on_user_trade(self, row: dict[str, Any], *, t_minus_s: float | None = None) -> None:
        """Arm risk2 when a Buy1 limit order fill arrives on the user channel."""
        if not self.active:
            return
        self._try_match_fill(row, t_minus_s=t_minus_s)

    def evaluate_tick(
        self,
        *,
        t_minus_s: float,
        spot_minus_strike_btc: float | None,
    ) -> Risk2Trigger | None:
        if not self.active:
            return None
        if spot_minus_strike_btc is None:
            return None
        if t_minus_s > float(self.config.t_minus_max_s):
            return None
        sms = float(spot_minus_strike_btc)
        cfg = self.config
        for watch in self._watches:
            if watch.fired:
                continue
            o = watch.outcome
            if o == "YES":
                threshold = float(cfg.yes_max_spot_minus_strike_btc)
                if not (sms < threshold):
                    continue
                mult = float(cfg.yes_hedge_size_mult)
            elif o == "NO":
                threshold = float(cfg.no_min_spot_minus_strike_btc)
                if not (sms > threshold):
                    continue
                mult = float(cfg.no_hedge_size_mult)
            else:
                continue
            return Risk2Trigger(
                bought_outcome=o,
                size=float(watch.size),
                hedge_buy_price=float(cfg.hedge_buy_price),
                hedge_size=float(watch.size) * mult,
                spot_minus_strike_btc=sms,
            )
        return None

    def mark_fired(self, trigger: Risk2Trigger) -> None:
        o = str(trigger.bought_outcome or "").upper().strip()
        for watch in self._watches:
            if watch.fired:
                continue
            if watch.outcome == o and abs(float(watch.size) - float(trigger.size)) < 1e-6:
                watch.fired = True
                self.risk2_count += 1
                return
        for watch in self._watches:
            if not watch.fired and watch.outcome == o:
                watch.fired = True
                self.risk2_count += 1
                return

    def disarm_all(self) -> None:
        """Cancel all active watches (e.g. when the other risk module fired first)."""
        for watch in self._watches:
            watch.fired = True

    def _find_open_pending(self, outcome: str) -> _PendingBuy1 | None:
        for pending in reversed(self._pending_buy1s):
            if pending.matched:
                continue
            if pending.outcome == outcome:
                return pending
        return None

    def _in_arm_window(self, t_minus_s: float | None) -> bool:
        if t_minus_s is None:
            return True
        return float(t_minus_s) <= float(self.config.t_minus_max_s)

    def _try_match_fill(self, row: dict[str, Any], *, t_minus_s: float | None) -> bool:
        if not self._in_arm_window(t_minus_s):
            return False
        status = str(row.get("status") or "").upper().strip()
        if status not in _FILL_STATUSES:
            return False
        if str(row.get("side") or "").upper().strip() != "BUY":
            return False
        outcome = normalize_yes_no_outcome(str(row.get("outcome") or ""))
        if not outcome:
            return False
        try:
            fill_size = float(row.get("size") or 0)
        except (TypeError, ValueError):
            fill_size = 0.0

        taker_oid = str(row.get("taker_order_id") or "").strip().lower()
        maker_oid = str(row.get("maker_order_id") or "").strip().lower()
        trade_oids = {oid for oid in (taker_oid, maker_oid) if oid}

        for pending in self._pending_buy1s:
            if pending.matched:
                continue
            if pending.outcome != outcome:
                continue
            pending_oid = str(pending.order_id or "").strip().lower()
            if pending_oid and pending_oid not in ("", "dry_run"):
                if trade_oids and pending_oid not in trade_oids:
                    continue
            pending.matched = True
            sz = fill_size if fill_size > 0 else pending.size
            self._arm_watch(outcome, sz)
            return True
        return False

    def _arm_watch(self, outcome: str, size: float) -> None:
        o = str(outcome or "").upper().strip()
        sz = float(size)
        if o not in ("YES", "NO") or sz <= 0:
            return
        self._watches.append(_Risk2Watch(outcome=o, size=sz))

    def to_summary(self) -> dict[str, Any]:
        return {
            "risk2_count": self.risk2_count,
            "risk2_watches_active": sum(1 for w in self._watches if not w.fired),
        }


__all__ = [
    "Risk2Config",
    "Risk2Tracker",
    "Risk2Trigger",
    "opposite_outcome",
]
