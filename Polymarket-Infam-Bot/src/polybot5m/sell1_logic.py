"""Sell1: after Buy1 fill, peak-ask trail → GTC sell when ask drops for N ticks."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from polybot5m.data.user_channel_store import normalize_yes_no_outcome

_FILL_STATUSES = frozenset({"MATCHED", "MINED", "CONFIRMED"})


@dataclass
class Sell1Config:
    enabled: bool = False
    drop_ticks: int = 2
    limit_price: float = 0.01


@dataclass
class _PendingBuy1:
    outcome: str
    order_id: str | None
    size: float
    matched: bool = False


@dataclass
class _Sell1Watch:
    outcome: str
    size: float
    max_best_ask: float
    drop_streak: int = 0
    sell_submitted: bool = False
    sell_order_id: str | None = None


@dataclass(frozen=True)
class Sell1Trigger:
    bought_outcome: str
    size: float
    sell_price: float
    max_best_ask: float
    best_ask: float


@dataclass
class Sell1Tracker:
    """Arm on Buy1 fill; trail peak best_ask; fire sell after N ticks below peak."""

    config: Sell1Config
    _pending_buy1s: list[_PendingBuy1] = field(default_factory=list)
    _watch: _Sell1Watch | None = None
    sell1_count: int = 0
    # True while holding an open Buy1 fill awaiting Sell1 fill (blocks Buy1 re-entry).
    position_locked: bool = False

    @property
    def active(self) -> bool:
        return bool(self.config.enabled)

    @property
    def watching(self) -> bool:
        return self._watch is not None and not bool(self._watch.sell_submitted)

    def register_buy1(
        self,
        outcome: str,
        *,
        order_id: str | None,
        size: float,
        immediate_fill: bool = False,
        best_ask: float = 0.0,
    ) -> None:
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
            self._arm_watch(o, sz, best_ask=best_ask)

    def finalize_buy1(
        self,
        outcome: str,
        *,
        order_id: str | None,
        recent_trades: list[dict[str, Any]] | None = None,
        immediate_fill: bool = False,
        best_ask: float = 0.0,
    ) -> None:
        if not self.active:
            return
        o = str(outcome or "").upper().strip()
        pending = self._find_open_pending(o)
        if pending is None:
            return
        if order_id:
            pending.order_id = str(order_id).strip()
        if immediate_fill:
            if not pending.matched:
                pending.matched = True
                self._arm_watch(o, pending.size, best_ask=best_ask)
            return
        # Prefer fill-time peak from caller (bought-side ask at submit/fill).
        yes_ask = float(best_ask) if o == "YES" and float(best_ask or 0) > 0 else None
        no_ask = float(best_ask) if o == "NO" and float(best_ask or 0) > 0 else None
        for row in recent_trades or ():
            self.on_user_trade(row, best_ask_yes=yes_ask, best_ask_no=no_ask)

    def cancel_pending_buy1(self, outcome: str) -> None:
        o = str(outcome or "").upper().strip()
        self._pending_buy1s = [
            p for p in self._pending_buy1s if not (p.outcome == o and not p.matched)
        ]

    def on_user_trade(
        self,
        row: dict[str, Any],
        *,
        best_ask_yes: float | None = None,
        best_ask_no: float | None = None,
    ) -> str | None:
        """
        Handle USER_TRADE fills.
        Returns ``\"buy_fill\"`` / ``\"sell_fill\"`` when a tracked order fills, else None.
        """
        if not self.active:
            return None
        status = str(row.get("status") or "").upper().strip()
        if status not in _FILL_STATUSES:
            return None
        side = str(row.get("side") or "").upper().strip()
        outcome = normalize_yes_no_outcome(str(row.get("outcome") or ""))
        if not outcome:
            return None
        try:
            fill_size = float(row.get("size") or 0)
        except (TypeError, ValueError):
            fill_size = 0.0

        if side == "BUY":
            if self._try_match_buy_fill(row, outcome=outcome, fill_size=fill_size,
                                       best_ask_yes=best_ask_yes, best_ask_no=best_ask_no):
                return "buy_fill"
            return None

        if side == "SELL":
            if self._try_match_sell_fill(row, outcome=outcome):
                return "sell_fill"
            return None
        return None

    def evaluate_tick(
        self,
        *,
        best_ask_yes: float,
        best_ask_no: float,
    ) -> Sell1Trigger | None:
        if not self.active or self._watch is None:
            return None
        watch = self._watch
        if watch.sell_submitted:
            return None
        ask = float(best_ask_yes) if watch.outcome == "YES" else float(best_ask_no)
        if not (ask > 0):
            return None

        if ask > float(watch.max_best_ask):
            watch.max_best_ask = ask
            watch.drop_streak = 0
            return None

        if ask < float(watch.max_best_ask):
            watch.drop_streak += 1
        else:
            # ask == peak: not a drop
            watch.drop_streak = 0
            return None

        need = max(1, int(self.config.drop_ticks))
        if watch.drop_streak < need:
            return None
        return Sell1Trigger(
            bought_outcome=watch.outcome,
            size=float(watch.size),
            sell_price=float(self.config.limit_price),
            max_best_ask=float(watch.max_best_ask),
            best_ask=ask,
        )

    def mark_sell_submitted(self, *, order_id: str | None = None) -> None:
        if self._watch is None:
            return
        self._watch.sell_submitted = True
        if order_id:
            self._watch.sell_order_id = str(order_id).strip()

    def mark_sell_filled_immediate(self) -> None:
        """Paper/dry_run: treat sell submit as filled and unlock Buy1."""
        if self._watch is None:
            return
        self.sell1_count += 1
        self._watch = None
        self.position_locked = False

    def _arm_watch(self, outcome: str, size: float, *, best_ask: float) -> None:
        o = str(outcome or "").upper().strip()
        sz = float(size)
        if o not in ("YES", "NO") or sz <= 0:
            return
        peak = float(best_ask) if float(best_ask or 0) > 0 else 0.0
        self._watch = _Sell1Watch(outcome=o, size=sz, max_best_ask=peak)
        self.position_locked = True

    def _find_open_pending(self, outcome: str) -> _PendingBuy1 | None:
        for pending in reversed(self._pending_buy1s):
            if pending.matched:
                continue
            if pending.outcome == outcome:
                return pending
        return None

    def _try_match_buy_fill(
        self,
        row: dict[str, Any],
        *,
        outcome: str,
        fill_size: float,
        best_ask_yes: float | None,
        best_ask_no: float | None,
    ) -> bool:
        if self._watch is not None:
            return False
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
            ask = 0.0
            if outcome == "YES" and best_ask_yes is not None:
                ask = float(best_ask_yes)
            elif outcome == "NO" and best_ask_no is not None:
                ask = float(best_ask_no)
            self._arm_watch(outcome, sz, best_ask=ask)
            return True
        return False

    def _try_match_sell_fill(self, row: dict[str, Any], *, outcome: str) -> bool:
        watch = self._watch
        if watch is None or not watch.sell_submitted:
            return False
        if watch.outcome != outcome:
            return False
        sell_oid = str(watch.sell_order_id or "").strip().lower()
        if sell_oid and sell_oid not in ("", "dry_run"):
            taker_oid = str(row.get("taker_order_id") or "").strip().lower()
            maker_oid = str(row.get("maker_order_id") or "").strip().lower()
            trade_oids = {oid for oid in (taker_oid, maker_oid) if oid}
            if trade_oids and sell_oid not in trade_oids:
                return False
        self.sell1_count += 1
        self._watch = None
        self.position_locked = False
        return True

    def to_summary(self) -> dict[str, Any]:
        w = self._watch
        return {
            "sell1_count": self.sell1_count,
            "sell1_position_locked": self.position_locked,
            "sell1_watching": bool(w is not None and not w.sell_submitted),
            "sell1_max_best_ask": None if w is None else float(w.max_best_ask),
            "sell1_drop_streak": None if w is None else int(w.drop_streak),
        }


__all__ = [
    "Sell1Config",
    "Sell1Tracker",
    "Sell1Trigger",
]
