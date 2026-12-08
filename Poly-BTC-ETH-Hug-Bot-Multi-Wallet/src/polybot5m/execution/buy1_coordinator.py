"""Cross-market buy1: paired BTC + ETH limit buys on the same outcome side."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from polybot5m.config import Buy1Config, Settings
from polybot5m.execution.buy1_sms import Buy1SmsSnapshot, buy1_sms_filters_pass
from polybot5m.execution.buy1_sleep import buy1_in_sleep_window
from polybot5m.trading_process_log import (
    TradingCycleJournal,
    enrich_strategy_row_t_minus,
    format_t_minus_suffix,
)

_MIN_PRICE = 0.01
_MAX_PRICE = 0.99
_BUY1_SYMBOLS = frozenset({"btc", "eth"})
_TICK_SYNC_MAX_REMAINING_S = 2.0


def _clamp_price(price: float) -> float:
    return min(_MAX_PRICE, max(_MIN_PRICE, round(float(price), 4)))


def _log(tag: str, msg: str, *, remaining_s: float | None = None) -> None:
    print(f"  {tag} {msg}{format_t_minus_suffix(remaining_s)}")


def _in_range(value: float, lo: float, hi: float) -> bool:
    if value <= 0:
        return False
    return float(lo) <= float(value) <= float(hi)


@dataclass
class _MarketSlot:
    tag: str = ""
    yes_token_id: str = ""
    no_token_id: str = ""
    clob_client: Any | None = None
    paper_account: Any | None = None
    trading_journal: TradingCycleJournal | None = None


@dataclass
class _TickSnapshot:
    remaining_s: float
    best_ask_yes: float
    best_ask_no: float
    rem_yes: float
    rem_no: float
    mono: float
    spot_minus_strike: float | None = None
    averge_spot_minus: float | None = None
    max_spot_minus_strike_btc: float | None = None
    min_spot_minus_strike_btc: float | None = None


class HugBuy1Coordinator:
    """
    When BTC and ETH books align on the same side for N ticks inside the time window,
    submit GTC limit BUY orders on both markets (once per epoch).
    Multi-wallet: when wallet_clients is set, each wallet buys BTC+ETH on trigger.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        wallet_clients: list[Any] | None = None,
    ) -> None:
        self._cfg: Buy1Config = settings.buy1
        self._eps = float(getattr(settings.execution, "balance_epsilon", 0.01) or 0.01)
        self._wallet_clients: list[tuple[int, Any]] = []
        for wr in wallet_clients or []:
            if hasattr(wr, "clob_client") and wr.clob_client is not None:
                idx = int(getattr(wr, "index", len(self._wallet_clients)))
                self._wallet_clients.append((idx, wr.clob_client))
            elif wr is not None and not hasattr(wr, "clob_client"):
                self._wallet_clients.append((len(self._wallet_clients), wr))
        self._slots: dict[str, _MarketSlot] = {}
        self._ticks: dict[str, _TickSnapshot] = {}
        self._lock = asyncio.Lock()
        self._confirm_cycles: int = 0
        self._confirm_outcome: str = ""
        self._done: bool = False
        self._busy: bool = False

    def reset_epoch(self) -> None:
        self._slots.clear()
        self._ticks.clear()
        self._confirm_cycles = 0
        self._confirm_outcome = ""
        self._done = False
        self._busy = False

    def register_market(
        self,
        *,
        symbol: str,
        tag: str,
        yes_token_id: str,
        no_token_id: str,
        clob_client: Any | None = None,
        paper_account: Any | None = None,
        trading_journal: TradingCycleJournal | None = None,
    ) -> None:
        sym = str(symbol).lower().strip()
        if sym not in _BUY1_SYMBOLS:
            return
        self._slots[sym] = _MarketSlot(
            tag=tag,
            yes_token_id=yes_token_id,
            no_token_id=no_token_id,
            clob_client=clob_client,
            paper_account=paper_account,
            trading_journal=trading_journal,
        )

    def unregister_market(self, symbol: str) -> None:
        sym = str(symbol).lower().strip()
        self._slots.pop(sym, None)
        self._ticks.pop(sym, None)

    async def on_monitor_tick(
        self,
        *,
        symbol: str,
        remaining_s: float,
        best_ask_yes: float,
        best_ask_no: float,
        rem_yes: float,
        rem_no: float,
        now_mono: float | None = None,
        spot_minus_strike: float | None = None,
        averge_spot_minus: float | None = None,
        max_spot_minus_strike_btc: float | None = None,
        min_spot_minus_strike_btc: float | None = None,
    ) -> None:
        if not self._cfg.enabled or self._done or self._busy:
            return
        sym = str(symbol).lower().strip()
        if sym not in _BUY1_SYMBOLS:
            return
        mono = float(now_mono if now_mono is not None else time.monotonic())
        self._ticks[sym] = _TickSnapshot(
            remaining_s=float(remaining_s),
            best_ask_yes=float(best_ask_yes),
            best_ask_no=float(best_ask_no),
            rem_yes=float(rem_yes),
            rem_no=float(rem_no),
            mono=mono,
            spot_minus_strike=spot_minus_strike,
            averge_spot_minus=averge_spot_minus,
            max_spot_minus_strike_btc=max_spot_minus_strike_btc,
            min_spot_minus_strike_btc=min_spot_minus_strike_btc,
        )
        if sym == "eth":
            await self._maybe_evaluate()

    def _shares_for(self, position: int) -> float:
        """Per-wallet share size by wallet position; falls back to cfg.shares."""
        default = float(self._cfg.shares)
        wl = getattr(self._cfg, "wallet_shares", None) or []
        if position < len(wl) and wl[position] is not None:
            return float(wl[position])
        return default

    def _reset_confirm(self) -> None:
        self._confirm_cycles = 0
        self._confirm_outcome = ""

    def _ticks_aligned(self) -> tuple[_TickSnapshot, _TickSnapshot] | None:
        btc = self._ticks.get("btc")
        eth = self._ticks.get("eth")
        if btc is None or eth is None:
            return None
        if abs(btc.remaining_s - eth.remaining_s) > _TICK_SYNC_MAX_REMAINING_S:
            return None
        if abs(btc.mono - eth.mono) > 1.5:
            return None
        return btc, eth

    def _in_trigger_window(self, remaining_s: float) -> bool:
        start = float(self._cfg.trigger_time_start_sec)
        end = float(self._cfg.trigger_time_end_sec)
        return float(end) <= float(remaining_s) <= float(start)

    def _detect_outcome(self, btc: _TickSnapshot, eth: _TickSnapshot) -> str | None:
        btc_lo = float(self._cfg.btc_ask_min)
        btc_hi = float(self._cfg.btc_ask_max)
        eth_lo = float(self._cfg.eth_ask_min)
        eth_hi = float(self._cfg.eth_ask_max)

        yes_btc = _in_range(btc.best_ask_yes, btc_lo, btc_hi)
        no_btc = _in_range(btc.best_ask_no, btc_lo, btc_hi)
        if yes_btc and no_btc:
            return None
        if yes_btc:
            if _in_range(eth.best_ask_yes, eth_lo, eth_hi):
                return "YES"
            return None
        if no_btc:
            if _in_range(eth.best_ask_no, eth_lo, eth_hi):
                return "NO"
            return None
        return None

    def _already_holding(self, outcome: str, btc: _TickSnapshot, eth: _TickSnapshot) -> bool:
        if outcome == "YES":
            return btc.rem_yes > self._eps or eth.rem_yes > self._eps
        return btc.rem_no > self._eps or eth.rem_no > self._eps

    async def _maybe_evaluate(self) -> None:
        aligned = self._ticks_aligned()
        if aligned is None:
            return
        btc, eth = aligned
        remaining_s = min(btc.remaining_s, eth.remaining_s)

        if not self._in_trigger_window(remaining_s):
            self._reset_confirm()
            return

        if buy1_in_sleep_window(self._cfg, datetime.now(tz=UTC)):
            self._reset_confirm()
            return

        outcome = self._detect_outcome(btc, eth)
        if outcome is None:
            self._reset_confirm()
            return

        if self._already_holding(outcome, btc, eth):
            self._reset_confirm()
            return

        snap = Buy1SmsSnapshot(
            spot_minus_strike_btc=btc.spot_minus_strike,
            averge_spot_minus_btc=btc.averge_spot_minus,
            max_spot_minus_strike_btc=btc.max_spot_minus_strike_btc,
            min_spot_minus_strike_btc=btc.min_spot_minus_strike_btc,
            spot_minus_strike_eth=eth.spot_minus_strike,
        )
        if not buy1_sms_filters_pass(self._cfg, outcome, snap):
            self._reset_confirm()
            return

        if outcome != self._confirm_outcome:
            self._confirm_outcome = outcome
            self._confirm_cycles = 1
        else:
            self._confirm_cycles += 1

        need = max(1, int(self._cfg.monitoring_cycles))
        if self._confirm_cycles < need:
            return

        async with self._lock:
            if self._done or self._busy:
                return
            self._busy = True
            try:
                await self._execute_buy(outcome, remaining_s, btc, eth)
            finally:
                self._busy = False

    async def _execute_buy(
        self,
        outcome: str,
        remaining_s: float,
        btc: _TickSnapshot,
        eth: _TickSnapshot,
    ) -> None:
        self._done = True
        self._reset_confirm()

        btc_slot = self._slots.get("btc")
        eth_slot = self._slots.get("eth")
        if btc_slot is None or eth_slot is None:
            return

        price = _clamp_price(float(self._cfg.limit_price))
        size = round(float(self._cfg.shares), 4)
        order_type = str(self._cfg.order_type or "GTC").upper()
        wallet_sizes = [round(self._shares_for(p), 4) for p in range(len(self._wallet_clients))]
        btc_ask = btc.best_ask_yes if outcome == "YES" else btc.best_ask_no
        eth_ask = eth.best_ask_yes if outcome == "YES" else eth.best_ask_no

        btc_buy = bool(self._cfg.btc_buy_enable)
        eth_buy = bool(self._cfg.eth_buy_enable)
        yes_buy = bool(self._cfg.yes_buy_enable)
        no_buy = bool(self._cfg.no_buy_enable)
        side_enabled = (outcome == "YES" and yes_buy) or (outcome == "NO" and no_buy)
        buy_slots: list[tuple[str, _MarketSlot]] = []
        if side_enabled:
            if btc_buy:
                buy_slots.append(("btc", btc_slot))
            if eth_buy:
                buy_slots.append(("eth", eth_slot))

        sz_desc = f"{size:.4f}" if len(wallet_sizes) <= 1 else f"{size:.4f} wallets={wallet_sizes}"
        _log(
            btc_slot.tag,
            f"[BUY1_TRIGGER] outcome={outcome} btc_ask={btc_ask:.4f} eth_ask={eth_ask:.4f} "
            f"px={price:.4f} sz={sz_desc} type={order_type} "
            f"btc_buy={btc_buy} eth_buy={eth_buy} yes_buy={yes_buy} no_buy={no_buy}",
            remaining_s=remaining_s,
        )
        self._jsonl(
            btc_slot,
            {
                "event": "BUY1_TRIGGER",
                "buy_outcome": outcome,
                "btc_ask": round(btc_ask, 4),
                "eth_ask": round(eth_ask, 4),
                "price": price,
                "shares": size,
                "wallet_shares": wallet_sizes,
                "order_type": order_type,
                "btc_buy_enable": btc_buy,
                "eth_buy_enable": eth_buy,
                "yes_buy_enable": yes_buy,
                "no_buy_enable": no_buy,
                "side_enabled": side_enabled,
            },
            remaining_s=remaining_s,
        )

        # Trigger = strategy success (fill at trigger ask for dashboard / PNL).
        for sym, slot in buy_slots:
            self._jsonl(
                slot,
                {
                    "event": "BUY1_DONE",
                    "symbol": sym,
                    "buy_outcome": outcome,
                    "btc_ask": round(btc_ask, 4),
                    "eth_ask": round(eth_ask, 4),
                    "price": price,
                    "size": size,
                    "filled_at_trigger": True,
                },
                remaining_s=remaining_s,
            )

        if not buy_slots:
            if not side_enabled:
                reason = (
                    f"{outcome}_buy_enable=false"
                    if outcome in ("YES", "NO")
                    else "side_disabled"
                )
            else:
                reason = "btc_buy_enable=false eth_buy_enable=false"
            _log(
                btc_slot.tag,
                f"[BUY1] trigger logged; no orders ({reason})",
                remaining_s=remaining_s,
            )
            return

        clients = self._wallet_clients
        if not clients:
            fallback = btc_slot.clob_client or eth_slot.clob_client
            clients = [(0, fallback)] if fallback is not None else []

        tasks: list[tuple[int, _MarketSlot, Any, float]] = []
        for pos, (wi, client) in enumerate(clients):
            if client is None:
                continue
            wsize = round(self._shares_for(pos), 4)
            if wsize <= 0:
                continue
            for _sym, slot in buy_slots:
                tasks.append((wi, slot, client, wsize))

        results = await asyncio.gather(
            *[
                self._place_buy(
                    slot,
                    outcome,
                    price,
                    wsize,
                    order_type,
                    remaining_s,
                    clob_client=client,
                    wallet_index=wi,
                )
                for wi, slot, client, wsize in tasks
            ],
            return_exceptions=True,
        )

        for (wi, slot, _client, _wsize), result in zip(tasks, results):
            sym = "btc" if slot is btc_slot else "eth"
            wtag = f"wallet={wi} " if len(self._wallet_clients) > 1 else ""
            if isinstance(result, BaseException):
                _log(slot.tag, f"[BUY1] {wtag}{sym} err={result}", remaining_s=remaining_s)
            elif not result:
                _log(
                    slot.tag,
                    f"[BUY1] {wtag}{sym} order_rejected (trigger fill still counted)",
                    remaining_s=remaining_s,
                )
            else:
                _log(slot.tag, f"[BUY1_DONE] {wtag}{sym} outcome={outcome}", remaining_s=remaining_s)

    def _jsonl(
        self,
        slot: _MarketSlot,
        row: dict[str, Any],
        *,
        remaining_s: float | None = None,
    ) -> None:
        if slot.trading_journal is None:
            return
        row = enrich_strategy_row_t_minus(row, remaining_s=remaining_s)
        row = {**row, "strategy": "buy1"}
        slot.trading_journal.append_strategy(row)

    async def _place_buy(
        self,
        slot: _MarketSlot,
        outcome: str,
        price: float,
        shares: float,
        order_type: str,
        remaining_s: float,
        *,
        clob_client: Any | None = None,
        wallet_index: int = 0,
    ) -> bool:
        if shares <= 0:
            return False
        token_id = slot.yes_token_id if outcome == "YES" else slot.no_token_id
        sym = "btc" if "btc" in slot.tag.lower() else "eth"
        wtag = f"wallet={wallet_index} " if len(self._wallet_clients) > 1 else ""
        _log(
            slot.tag,
            f"[BUY1] {wtag}limit BUY {sym} outcome={outcome} px={price:.4f} sz={shares:.4f} type={order_type}",
            remaining_s=remaining_s,
        )
        if slot.paper_account is not None:
            ok, _meta = slot.paper_account.place_limit_order(
                token_id,
                "BUY",
                price,
                shares,
                order_type=order_type,
            )
            return bool(ok)
        client = clob_client if clob_client is not None else slot.clob_client
        if client is None:
            return False
        try:
            neg_risk = await client.get_neg_risk(token_id)
            tick_size = await client.get_tick_size(token_id)
            signed = client.create_order(
                token_id,
                "BUY",
                price,
                shares,
                neg_risk=neg_risk,
                tick_size=tick_size,
            )
            resp = await client.post_order(signed, order_type)
            if isinstance(resp, dict) and resp.get("error"):
                err = str(resp.get("error") or "order_error")
                _log(slot.tag, f"[BUY1] order error: {err}", remaining_s=remaining_s)
                return False
            return True
        except Exception as e:
            err = str(e).strip() or type(e).__name__
            _log(slot.tag, f"[BUY1] order exception: {err}", remaining_s=remaining_s)
            return False
