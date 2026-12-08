"""Monitor YES/NO CLOB books until epoch end (REST poll + fixed-interval evaluation)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from collections.abc import Callable
from pathlib import Path
from typing import Any

import aiohttp

from polybot5m.config import StrikeSpotContext
from polybot5m.constants import WS_URL
from polybot5m.data.clob_rest import poll_books_into_store
from polybot5m.data.clob_user_ws import (
    ClobUserWebSocket,
    ClobWsCredentials,
    UserWsAuthError,
    credentials_from_clob_client,
    normalize_condition_id,
    probe_user_ws_auth,
)
from polybot5m.data.orderbook import InMemoryOrderbookStore
from polybot5m.data.user_channel_store import UserChannelStore
from polybot5m.trading_process_log import (
    TradingCycleJournal,
    append_trading_jsonl,
    averge_spot_minus_btc_rate,
    enrich_strategy_row_t_minus,
    format_average_spot_minus_for_log,
    format_btc_avg_rate_wave_header,
    format_difference_rate_for_log,
    format_epoch_t_minus_clocks_line,
    format_spot_minus_strike_for_log,
    format_t_minus_suffix,
    spot_minus_strike_usd,
    SpotMinusStrikeDifferenceRate,
    SpotMinusStrikeEpochAverage,
    SpotMinusStrikeEpochExtrema,
    utc_iso_z,
)

from polybot5m.data.orderbook_influence import pair_depth_metrics_for_monitor
from polybot5m.execution.exit_strategy import BtcMonitorCoordinator
from polybot5m.slug_predictor import in_early_prediction_window
from polybot5m.buy1_logic import Buy1Config, Buy1Tracker, ReversalBuyTracker
from polybot5m.buy1_presign import Buy1PresignStore
from polybot5m.buy2_logic import Buy2Config, Buy2Tracker
from polybot5m.buy3_logic import Buy3Config, Buy3Tracker
from polybot5m.risk1_logic import Risk1Config, Risk1Tracker
from polybot5m.risk2_logic import Risk2Config, Risk2Tracker
from polybot5m.risk3_logic import Risk3Config, Risk3Tracker
from polybot5m.sell1_logic import Sell1Config, Sell1Tracker
from polybot5m.sell2_logic import Sell2Config, Sell2Tracker
from polybot5m.data.binance_feed import run_binance_ws
from polybot5m.data.bybit_feed import run_bybit_ws
from polybot5m.data.strike_price import fetch_epoch_strike
# Printed once per successful order-book poll so multi-market logs are easier to scan.
MONITOR_LOG_SEPARATOR = "-----------------------------------------------------------"
# Multi-market merged wave (see MonitorWavePrintGate).
MONITOR_WAVE_SEP_OUTER = "-" * 62
MONITOR_WAVE_SEP_INNER = "-" * 23
MONITOR_WAVE_SEP_CLOSE = "-" * 66

log = logging.getLogger(__name__)


# Wave print order; keys are ``symbol/epoch`` (e.g. btc/5m).
CANONICAL_MONITOR_LOG_SYMBOLS = ("btc", "eth", "sol", "xrp", "doge", "hype", "bnb")
CANONICAL_MONITOR_LOG_EPOCHS = ("5m", "15m")

# Strike / spot columns in STRIKE_SPOT and strike_spot init lines.
STRIKE_SPOT_LOG_DECIMALS = 6


def _fmt_strike_spot_price(v: float | None) -> str:
    """Format a positive strike or spot for logs; missing or non-positive → em dash."""
    if v is None:
        return "—"
    try:
        x = float(v)
    except (TypeError, ValueError):
        return "—"
    if not (x > 0):
        return "—"
    return f"{x:.{STRIKE_SPOT_LOG_DECIMALS}f}"


def monitor_wave_gate_key(symbol: str, epoch: str) -> str:
    return f"{str(symbol).lower().strip()}/{str(epoch).lower().strip()}"


def monitor_wave_gate_symbol(gate_key: str) -> str:
    k = str(gate_key or "").lower().strip()
    return k.split("/", 1)[0] if "/" in k else k


def monitor_wave_gate_epoch(gate_key: str) -> str:
    k = str(gate_key or "").lower().strip()
    return k.split("/", 1)[1] if "/" in k else ""


def monitor_bundle_print_order(keys_present: set[str]) -> tuple[str, ...]:
    """Order wave rows: canonical assets × epochs, then any leftovers sorted."""
    present = {str(x).lower().strip() for x in keys_present if x and str(x).strip()}
    ordered: list[str] = []
    for sym in CANONICAL_MONITOR_LOG_SYMBOLS:
        for ep in CANONICAL_MONITOR_LOG_EPOCHS:
            key = f"{sym}/{ep}"
            if key in present:
                ordered.append(key)
        if sym in present:
            ordered.append(sym)
    rest = tuple(sorted(present.difference(ordered)))
    return tuple(ordered) + rest


@dataclass
class MonitorWavePart:
    """One market's contribution to a merged monitor stdout wave."""

    symbol: str = ""
    t_minus_s: float = 0.0
    averge_spot_minus_btc_rate: float | None = None
    max_spot_minus_strike_btc: float | None = None
    min_spot_minus_strike_btc: float | None = None
    strike_spot_line: str | None = None
    chainlink_spot_line: str | None = None
    coinbase_spot_line: str | None = None
    influence_value: float | None = None
    status_line: str | None = None
    market_line: str = ""
    # Actual live TWAP/spot source after fallback: "chainlink" | "RTDS" | ...
    monitoring: str | None = None


class MonitorWavePrintGate:
    """Collect one row per active market per poll; print a single merged block."""

    def __init__(
        self,
        keys_present: set[str],
        *,
        wave_collect_timeout_s: float = 3.0,
    ):
        self._wave_collect_timeout_s = max(0.1, float(wave_collect_timeout_s))
        self._order = monitor_bundle_print_order(keys_present)
        self._queues: dict[str, asyncio.Queue] = {s: asyncio.Queue(maxsize=2) for s in self._order}
        self._active: set[str] = set(self._order)
        self._lock = asyncio.Lock()
        self._writer_task: asyncio.Task[None] | None = None
        self._closed = asyncio.Event()

    def start(self) -> None:
        if self._writer_task is None:
            self._writer_task = asyncio.create_task(self._writer_loop())

    async def shutdown(self) -> None:
        self._closed.set()
        for s in self._order:
            q = self._queues[s]
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                try:
                    _ = q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    q.put_nowait(None)
                except asyncio.QueueFull:
                    pass
        if self._writer_task is not None:
            try:
                await asyncio.wait_for(self._writer_task, timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._writer_task.cancel()

    async def deactivate(self, sym: str) -> None:
        sym = str(sym).lower().strip()
        async with self._lock:
            self._active.discard(sym)
        q = self._queues.get(sym)
        if q is None:
            return
        dummy = MonitorWavePart(t_minus_s=0.0, market_line="")
        try:
            q.put_nowait(dummy)
        except asyncio.QueueFull:
            try:
                _ = q.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                q.put_nowait(dummy)
            except asyncio.QueueFull:
                pass

    async def activate(self, sym: str) -> None:
        """Re-join the wave after an epoch ends so the next market can print again."""
        sym = str(sym).lower().strip()
        if sym not in self._queues:
            return
        async with self._lock:
            self._active.add(sym)

    async def submit_wave(self, sym: str, part: MonitorWavePart) -> None:
        sym = str(sym).lower().strip()
        q = self._queues.get(sym)
        if q is None:
            return
        await q.put(part)

    def _btc_part(self, parts: dict[str, MonitorWavePart]) -> MonitorWavePart | None:
        for key in ("btc/5m", "btc/15m", "btc"):
            p = parts.get(key)
            if p is not None:
                return p
        for k, p in parts.items():
            if monitor_wave_gate_symbol(k) == "btc":
                return p
        return None

    def _t_minus_for_epoch(self, parts: dict[str, MonitorWavePart], epoch: str) -> float | None:
        """Prefer BTC for the epoch; else first active market sharing that epoch."""
        ep = str(epoch).lower().strip()
        preferred = f"btc/{ep}"
        p = parts.get(preferred)
        if p is not None:
            return float(p.t_minus_s)
        for s in self._order:
            if monitor_wave_gate_epoch(s) != ep:
                continue
            part = parts.get(s)
            if part is not None:
                return float(part.t_minus_s)
        return None

    def _monitoring_label(self, parts: dict[str, MonitorWavePart]) -> str | None:
        """Prefer BTC part's live source; else first non-empty among wave parts."""
        btc_part = self._btc_part(parts)
        if btc_part is not None and (btc_part.monitoring or "").strip():
            return str(btc_part.monitoring).strip()
        for s in self._order:
            p = parts.get(s)
            if p is not None and (p.monitoring or "").strip():
                return str(p.monitoring).strip()
        return None

    def _print_merged_wave(self, parts: dict[str, MonitorWavePart]) -> None:
        print(MONITOR_WAVE_SEP_OUTER)
        t5 = self._t_minus_for_epoch(parts, "5m")
        t15 = self._t_minus_for_epoch(parts, "15m")
        monitoring = self._monitoring_label(parts)
        p5 = parts.get("btc/5m")
        p15 = parts.get("btc/15m")
        has_btc_stats = (p5 is not None and p5.averge_spot_minus_btc_rate is not None) or (
            p15 is not None and p15.averge_spot_minus_btc_rate is not None
        )
        if has_btc_stats:
            print(
                format_btc_avg_rate_wave_header(
                    t_minus_5m_s=t5,
                    t_minus_15m_s=t15,
                    monitoring=monitoring,
                    rate_5m=p5.averge_spot_minus_btc_rate if p5 is not None else None,
                    max_spot_minus_strike_btc_5m=(
                        p5.max_spot_minus_strike_btc if p5 is not None else None
                    ),
                    min_spot_minus_strike_btc_5m=(
                        p5.min_spot_minus_strike_btc if p5 is not None else None
                    ),
                    rate_15m=p15.averge_spot_minus_btc_rate if p15 is not None else None,
                    max_spot_minus_strike_btc_15m=(
                        p15.max_spot_minus_strike_btc if p15 is not None else None
                    ),
                    min_spot_minus_strike_btc_15m=(
                        p15.min_spot_minus_strike_btc if p15 is not None else None
                    ),
                )
            )
        else:
            print(format_epoch_t_minus_clocks_line(t5, t15, monitoring=monitoring))
        for s in self._order:
            p = parts.get(s)
            if p is not None and p.strike_spot_line:
                print(p.strike_spot_line)
                if p.chainlink_spot_line:
                    print(p.chainlink_spot_line)
                if p.coinbase_spot_line:
                    print(p.coinbase_spot_line)
        inf_chunks: list[str] = []
        for s in self._order:
            p = parts.get(s)
            if p is not None and p.influence_value is not None:
                label = s.replace("/", "_")
                inf_chunks.append(f"inf_{label}={float(p.influence_value):.6f}")
        if inf_chunks:
            print(MONITOR_WAVE_SEP_INNER)
            print(f"[INFLUENCE] {'   '.join(inf_chunks)}")
        print(MONITOR_WAVE_SEP_INNER)
        for s in self._order:
            p = parts.get(s)
            if p is not None and p.market_line:
                print(p.market_line)
        print(MONITOR_WAVE_SEP_CLOSE)

    async def _writer_loop(self) -> None:
        while True:
            if self._closed.is_set() and all(self._queues[s].empty() for s in self._order):
                break
            async with self._lock:
                wave_syms = [s for s in self._order if s in self._active]
            if not wave_syms:
                await asyncio.sleep(0.02)
                continue
            parts: dict[str, MonitorWavePart] = {}
            for s in wave_syms:
                try:
                    item = await asyncio.wait_for(
                        self._queues[s].get(),
                        timeout=self._wave_collect_timeout_s,
                    )
                except asyncio.TimeoutError:
                    break
                if item is None:
                    if self._closed.is_set():
                        return
                    continue
                parts[s] = item
            if len(parts) < len(wave_syms):
                if not parts:
                    continue
                for s in wave_syms:
                    if s in parts:
                        continue
                    parts[s] = MonitorWavePart(
                        symbol=s,
                        t_minus_s=float(parts[next(iter(parts))].t_minus_s),
                        market_line=(
                            f"  [{s}] [MARKET_TICK] — (no tick within "
                            f"{self._wave_collect_timeout_s:.1f}s)"
                        ),
                    )
            if parts:
                self._print_merged_wave(parts)

def _best_bid_from_book(book: Any) -> float:
    """Extract best (highest) bid price from order book. Returns 0.0 if empty."""
    if not book:
        return 0.0
    bids = getattr(book, "bids", None)
    if not bids or len(bids) == 0:
        return 0.0
    prices: list[float] = []
    for b in bids:
        p = getattr(b, "price", None) or (b.get("price") if isinstance(b, dict) else None)
        if p is not None and 0 < float(p) <= 1:
            prices.append(float(p))
    return max(prices) if prices else 0.0


def _best_ask_from_book(book: Any) -> float:
    """Extract best (lowest) ask price from order book. Returns 0.0 if empty."""
    if not book:
        return 0.0
    asks = getattr(book, "asks", None)
    if not asks or len(asks) == 0:
        return 0.0
    prices: list[float] = []
    for a in asks:
        p = getattr(a, "price", None) or (a.get("price") if isinstance(a, dict) else None)
        if p is not None and 0 < float(p) <= 1:
            prices.append(float(p))
    return min(prices) if prices else 0.0


def _record_min_best_ask(current: float | None, ask: float) -> float | None:
    """Running minimum best_ask for the current slug (ignores empty-book 0.0)."""
    if ask <= 0:
        return current
    if current is None or ask < current:
        return ask
    return current


def _clob_order_id_from_response(resp: Any) -> str | None:
    if not isinstance(resp, dict):
        return None
    for key in ("orderID", "orderId", "order_id", "id"):
        raw = resp.get(key)
        if raw is None:
            continue
        s = str(raw).strip()
        if s:
            return s
    return None


def outcome_label(outcome: str) -> str:
    """YES/NO → Up/Down for stdout (matches USER_TRADE logs)."""
    o = str(outcome or "").upper().strip()
    return "Up" if o == "YES" else "Down" if o == "NO" else o


async def _submit_buy_limit_order(
    *,
    token_id: str,
    price: float,
    shares: float,
    clob_client: Any | None,
    paper_account: Any | None,
    dry_run: bool,
    book_bid: float | None = None,
    book_ask: float | None = None,
    presigned: Any | None = None,
) -> tuple[bool, str | None]:
    """Submit GTC limit BUY (live CLOB, paper, or dry_run log-only)."""
    if not (price > 0 and shares > 0):
        return False, None
    if paper_account is not None:
        ok, _meta = paper_account.place_limit_order(
            token_id,
            "BUY",
            price,
            shares,
            book_bid=book_bid,
            book_ask=book_ask,
            order_type="GTC",
        )
        return bool(ok), None
    if dry_run:
        return True, "dry_run_presigned" if presigned is not None else "dry_run"
    if clob_client is None:
        return False, None
    if presigned is not None:
        try:
            resp = await clob_client.post_order(presigned, order_type="GTC")
            return True, _clob_order_id_from_response(resp)
        except Exception as e:
            print(f"  [BUY] presigned post error: {e}; retrying sign+post")
    try:
        neg_risk = bool(await clob_client.get_neg_risk(token_id))
        tick_size = await clob_client.get_tick_size(token_id)
        signed = clob_client.create_order(
            token_id,
            "BUY",
            price,
            shares,
            neg_risk=neg_risk,
            tick_size=tick_size,
        )
        resp = await clob_client.post_order(signed, order_type="GTC")
        return True, _clob_order_id_from_response(resp)
    except Exception as e:
        print(f"  [BUY] order error: {e}")
        return False, None


async def _submit_sell_limit_order(
    *,
    token_id: str,
    price: float,
    shares: float,
    clob_client: Any | None,
    paper_account: Any | None,
    dry_run: bool,
    book_bid: float | None = None,
    book_ask: float | None = None,
    presigned: Any | None = None,
) -> tuple[bool, str | None]:
    """Submit GTC limit SELL (live CLOB, paper, or dry_run log-only)."""
    if not (price > 0 and shares > 0):
        return False, None
    if paper_account is not None:
        ok, _meta = paper_account.place_limit_order(
            token_id,
            "SELL",
            price,
            shares,
            book_bid=book_bid,
            book_ask=book_ask,
            order_type="GTC",
        )
        return bool(ok), None
    if dry_run:
        return True, "dry_run_presigned" if presigned is not None else "dry_run"
    if clob_client is None:
        return False, None
    if presigned is not None:
        try:
            resp = await clob_client.post_order(presigned, order_type="GTC")
            return True, _clob_order_id_from_response(resp)
        except Exception as e:
            print(f"  [SELL] presigned post error: {e}; retrying sign+post")
    try:
        neg_risk = bool(await clob_client.get_neg_risk(token_id))
        tick_size = await clob_client.get_tick_size(token_id)
        signed = clob_client.create_order(
            token_id,
            "SELL",
            price,
            shares,
            neg_risk=neg_risk,
            tick_size=tick_size,
        )
        resp = await clob_client.post_order(signed, order_type="GTC")
        return True, _clob_order_id_from_response(resp)
    except Exception as e:
        print(f"  [SELL] order error: {e}")
        return False, None


async def _process_reversal_buy_tick(
    *,
    leg: str,
    tracker: ReversalBuyTracker,
    tag: str,
    symbol: str,
    remaining_s: float,
    best_bid_yes: float,
    best_bid_no: float,
    best_ask_yes: float,
    best_ask_no: float,
    yes_token_id: str,
    no_token_id: str,
    clob_client: Any | None,
    paper_account: Any | None,
    dry_run: bool,
    trading_process_path: Path | None,
    spot_minus_strike: float | None,
    cl_btc_minus_twap_60s: float | None = None,
    market_slug: str = "",
    risk1_tracker: Risk1Tracker | None = None,
    risk2_tracker: Risk2Tracker | None = None,
    risk3_tracker: Risk3Tracker | None = None,
    rem_yes: float = 0.0,
    rem_no: float = 0.0,
    buy1_presign_store: Buy1PresignStore | None = None,
) -> None:
    if not tracker.active:
        return
    outcome = tracker.evaluate(
        t_minus_s=remaining_s,
        spot_minus_strike_btc=spot_minus_strike,
        cl_btc_minus_twap_60s=cl_btc_minus_twap_60s,
        best_ask_yes=best_ask_yes,
        best_ask_no=best_ask_no,
    )
    if outcome is None:
        return
    shares = tracker.size_shares()
    if shares is None:
        return

    token_id = yes_token_id if outcome == "YES" else no_token_id
    px = float(tracker.config.limit_price)
    side_ask = best_ask_yes if outcome == "YES" else best_ask_no
    side_bid = best_bid_yes if outcome == "YES" else best_bid_no
    avg_cl = tracker.avg_cl_btc_minus_twap_60s()
    sms_txt = (
        f" sms={float(spot_minus_strike):.4f}" if spot_minus_strike is not None else ""
    )
    avg_txt = f" avg_cl_twap={float(avg_cl):.4f}" if avg_cl is not None else ""
    min_ask = tracker.config.min_best_ask
    min_txt = f" min_ask>={float(min_ask):.2f}" if min_ask is not None else ""
    print(
        f"  {tag} [{leg}_TRIGGER] outcome={outcome_label(outcome)} "
        f"best_ask={side_ask:.4f}{sms_txt}{avg_txt}{min_txt} "
        f"px={px:.4f} sz={shares:.4f} type=GTC"
        f"{format_t_minus_suffix(remaining_s)}",
    )
    presigned_buy: Any | None = None
    if leg == "BUY1" and buy1_presign_store is not None:
        presigned_buy = buy1_presign_store.take_buy1_presigned(outcome)
    ok, order_id = await _submit_buy_limit_order(
        token_id=token_id,
        price=px,
        shares=shares,
        clob_client=clob_client,
        paper_account=paper_account,
        dry_run=dry_run,
        book_bid=side_bid,
        book_ask=side_ask,
        presigned=presigned_buy,
    )
    oid_txt = f" order_id={order_id}" if order_id else ""
    presign_txt = " presigned=1" if presigned_buy is not None else ""
    print(
        f"  {tag} [{leg}] limit BUY {symbol} outcome={outcome_label(outcome)} "
        f"px={px:.4f} sz={shares:.4f} type=GTC ok={ok}{presign_txt}{oid_txt}"
        f"{format_t_minus_suffix(remaining_s)}",
    )
    if ok:
        tracker.on_buy_submitted(outcome)
        if leg == "BUY1" and buy1_presign_store is not None and clob_client is not None:
            try:
                await buy1_presign_store.on_buy1_submitted(clob_client, outcome)
            except Exception as e:
                print(f"  {tag} [BUY1] presign sell error: {e}")
        if leg == "BUY1" and risk1_tracker is not None:
            risk1_tracker.on_buy1_submitted(outcome, float(shares))
        if leg == "BUY1" and risk2_tracker is not None:
            risk2_tracker.on_buy1_submitted(
                outcome,
                rem_yes=float(rem_yes),
                rem_no=float(rem_no),
            )
        if leg == "BUY1" and risk3_tracker is not None:
            risk3_tracker.on_buy1_submitted(outcome, float(shares))
    if trading_process_path is not None:
        append_trading_jsonl(
            trading_process_path,
            enrich_strategy_row_t_minus(
                {
                    "event": leg,
                    "ts_utc": utc_iso_z(),
                    "tag": tag,
                    "symbol": symbol,
                    "slug": market_slug or None,
                    "outcome": outcome,
                    "best_ask": float(side_ask),
                    "best_ask_yes": float(best_ask_yes),
                    "best_ask_no": float(best_ask_no),
                    "spot_minus_strike": (
                        float(spot_minus_strike) if spot_minus_strike is not None else None
                    ),
                    "spot_minus_strike_btc": (
                        float(spot_minus_strike) if spot_minus_strike is not None else None
                    ),
                    "cl_btc_minus_twap_60s": (
                        float(cl_btc_minus_twap_60s)
                        if cl_btc_minus_twap_60s is not None
                        else None
                    ),
                    "avg_cl_btc_minus_twap_60s": (
                        float(avg_cl) if avg_cl is not None else None
                    ),
                    "min_best_ask": (
                        float(min_ask) if min_ask is not None else None
                    ),
                    "px": px,
                    "sz": shares,
                    "ok": bool(ok),
                    "order_id": order_id,
                },
                remaining_s=remaining_s,
            ),
        )


async def _process_buy1_tick(
    *,
    tracker: Buy1Tracker,
    tag: str,
    symbol: str,
    remaining_s: float,
    best_bid_yes: float,
    best_bid_no: float,
    best_ask_yes: float,
    best_ask_no: float,
    yes_token_id: str,
    no_token_id: str,
    clob_client: Any | None,
    paper_account: Any | None,
    dry_run: bool,
    trading_process_path: Path | None,
    spot_minus_strike: float | None,
    cl_btc_minus_twap_60s: float | None = None,
    market_slug: str = "",
    risk1_tracker: Risk1Tracker | None = None,
    risk2_tracker: Risk2Tracker | None = None,
    risk3_tracker: Risk3Tracker | None = None,
    rem_yes: float = 0.0,
    rem_no: float = 0.0,
    buy1_presign_store: Buy1PresignStore | None = None,
) -> None:
    await _process_reversal_buy_tick(
        leg="BUY1",
        tracker=tracker,
        tag=tag,
        symbol=symbol,
        remaining_s=remaining_s,
        best_bid_yes=best_bid_yes,
        best_bid_no=best_bid_no,
        best_ask_yes=best_ask_yes,
        best_ask_no=best_ask_no,
        yes_token_id=yes_token_id,
        no_token_id=no_token_id,
        clob_client=clob_client,
        paper_account=paper_account,
        dry_run=dry_run,
        trading_process_path=trading_process_path,
        spot_minus_strike=spot_minus_strike,
        cl_btc_minus_twap_60s=cl_btc_minus_twap_60s,
        market_slug=market_slug,
        risk1_tracker=risk1_tracker,
        risk2_tracker=risk2_tracker,
        risk3_tracker=risk3_tracker,
        rem_yes=rem_yes,
        rem_no=rem_no,
        buy1_presign_store=buy1_presign_store,
    )


async def _process_risk2_tick(
    *,
    tracker: Risk2Tracker,
    tag: str,
    symbol: str,
    remaining_s: float,
    best_bid_yes: float,
    best_bid_no: float,
    best_ask_yes: float,
    best_ask_no: float,
    yes_token_id: str,
    no_token_id: str,
    clob_client: Any | None,
    paper_account: Any | None,
    dry_run: bool,
    trading_process_path: Path | None,
    market_slug: str = "",
    rem_yes: float = 0.0,
    rem_no: float = 0.0,
    peer_risk1_tracker: Risk1Tracker | None = None,
    peer_risk3_tracker: Risk3Tracker | None = None,
    buy1_presign_store: Buy1PresignStore | None = None,
) -> None:
    if not tracker.active:
        return
    outcome = tracker.evaluate(
        rem_yes=rem_yes,
        rem_no=rem_no,
        best_bid_yes=best_bid_yes,
        best_bid_no=best_bid_no,
    )
    if outcome is None:
        return
    shares = tracker.sell_shares()
    if shares is None:
        return

    token_id = yes_token_id if outcome == "YES" else no_token_id
    px = float(tracker.config.limit_price)
    side_bid = best_bid_yes if outcome == "YES" else best_bid_no
    side_ask = best_ask_yes if outcome == "YES" else best_ask_no
    buy1_outcome = tracker.buy1_outcome or "?"
    print(
        f"  {tag} [RISK2_TRIGGER] sell={outcome_label(outcome)} "
        f"after_buy1={outcome_label(buy1_outcome)} "
        f"best_bid={side_bid:.4f} streak={tracker.low_bid_streak} "
        f"filled_sz={shares:.4f} px={px:.4f} type=GTC"
        f"{format_t_minus_suffix(remaining_s)}",
    )
    if peer_risk1_tracker is not None:
        peer_risk1_tracker.freeze_for_peer_risk()
    if peer_risk3_tracker is not None:
        peer_risk3_tracker.freeze_for_peer_risk()
    presigned_sell: Any | None = None
    if buy1_presign_store is not None:
        presigned_sell = buy1_presign_store.take_risk2_presigned(shares)
        if presigned_sell is None and clob_client is not None:
            try:
                await buy1_presign_store.refresh_sell_presigned(
                    clob_client,
                    outcome=outcome,
                    shares=shares,
                )
                presigned_sell = buy1_presign_store.take_risk2_presigned(shares)
            except Exception as e:
                print(f"  {tag} [RISK2] presign sell refresh error: {e}")
    ok, order_id = await _submit_sell_limit_order(
        token_id=token_id,
        price=px,
        shares=shares,
        clob_client=clob_client,
        paper_account=paper_account,
        dry_run=dry_run,
        book_bid=side_bid,
        book_ask=side_ask,
        presigned=presigned_sell,
    )
    oid_txt = f" order_id={order_id}" if order_id else ""
    presign_txt = " presigned=1" if presigned_sell is not None else ""
    print(
        f"  {tag} [RISK2] limit SELL {symbol} outcome={outcome_label(outcome)} "
        f"px={px:.4f} sz={shares:.4f} type=GTC ok={ok}{presign_txt}{oid_txt}"
        f"{format_t_minus_suffix(remaining_s)}",
    )
    if ok:
        tracker.on_sell_submitted()
    if trading_process_path is not None:
        append_trading_jsonl(
            trading_process_path,
            enrich_strategy_row_t_minus(
                {
                    "event": "RISK2",
                    "ts_utc": utc_iso_z(),
                    "tag": tag,
                    "symbol": symbol,
                    "slug": market_slug or None,
                    "outcome": outcome,
                    "buy1_outcome": buy1_outcome,
                    "best_bid": float(side_bid),
                    "best_bid_yes": float(best_bid_yes),
                    "best_bid_no": float(best_bid_no),
                    "best_ask_yes": float(best_ask_yes),
                    "best_ask_no": float(best_ask_no),
                    "rem_yes": float(rem_yes),
                    "rem_no": float(rem_no),
                    "filled_shares": float(shares),
                    "low_bid_streak": int(tracker.low_bid_streak),
                    "bid_max": float(tracker.config.bid_max),
                    "px": px,
                    "sz": shares,
                    "ok": bool(ok),
                    "order_id": order_id,
                },
                remaining_s=remaining_s,
            ),
        )


async def _process_sell2_tick(
    *,
    tracker: Sell2Tracker,
    tag: str,
    symbol: str,
    remaining_s: float,
    best_bid_yes: float,
    best_bid_no: float,
    best_ask_yes: float,
    best_ask_no: float,
    yes_token_id: str,
    no_token_id: str,
    clob_client: Any | None,
    paper_account: Any | None,
    dry_run: bool,
    trading_process_path: Path | None,
    market_slug: str = "",
    rem_yes: float = 0.0,
    rem_no: float = 0.0,
) -> None:
    if not tracker.active:
        return
    outcome = tracker.evaluate(
        rem_yes=rem_yes,
        rem_no=rem_no,
        best_bid_yes=best_bid_yes,
        best_bid_no=best_bid_no,
    )
    if outcome is None:
        return
    shares = tracker.sell_shares()
    if shares is None:
        return

    token_id = yes_token_id if outcome == "YES" else no_token_id
    px = float(tracker.config.limit_price)
    side_bid = best_bid_yes if outcome == "YES" else best_bid_no
    side_ask = best_ask_yes if outcome == "YES" else best_ask_no
    buy3_outcome = tracker.buy3_outcome or "?"
    print(
        f"  {tag} [SELL2_TRIGGER] sell={outcome_label(outcome)} "
        f"after_buy3={outcome_label(buy3_outcome)} "
        f"best_bid={side_bid:.4f} streak={tracker.low_bid_streak} "
        f"filled_sz={shares:.4f} px={px:.4f} type=GTC"
        f"{format_t_minus_suffix(remaining_s)}",
    )
    ok, order_id = await _submit_sell_limit_order(
        token_id=token_id,
        price=px,
        shares=shares,
        clob_client=clob_client,
        paper_account=paper_account,
        dry_run=dry_run,
        book_bid=side_bid,
        book_ask=side_ask,
    )
    oid_txt = f" order_id={order_id}" if order_id else ""
    print(
        f"  {tag} [SELL2] limit SELL {symbol} outcome={outcome_label(outcome)} "
        f"px={px:.4f} sz={shares:.4f} type=GTC ok={ok}{oid_txt}"
        f"{format_t_minus_suffix(remaining_s)}",
    )
    if ok:
        tracker.on_sell_submitted()
    if trading_process_path is not None:
        append_trading_jsonl(
            trading_process_path,
            enrich_strategy_row_t_minus(
                {
                    "event": "SELL2",
                    "ts_utc": utc_iso_z(),
                    "tag": tag,
                    "symbol": symbol,
                    "slug": market_slug or None,
                    "outcome": outcome,
                    "buy3_outcome": buy3_outcome,
                    "best_bid": float(side_bid),
                    "best_bid_yes": float(best_bid_yes),
                    "best_bid_no": float(best_bid_no),
                    "best_ask_yes": float(best_ask_yes),
                    "best_ask_no": float(best_ask_no),
                    "rem_yes": float(rem_yes),
                    "rem_no": float(rem_no),
                    "filled_shares": float(shares),
                    "low_bid_streak": int(tracker.low_bid_streak),
                    "bid_max": float(tracker.config.bid_max),
                    "px": px,
                    "sz": shares,
                    "ok": bool(ok),
                    "order_id": order_id,
                },
                remaining_s=remaining_s,
            ),
        )


async def _process_risk1_tick(
    *,
    tracker: Risk1Tracker,
    tag: str,
    symbol: str,
    remaining_s: float,
    best_bid_yes: float,
    best_bid_no: float,
    best_ask_yes: float,
    best_ask_no: float,
    yes_token_id: str,
    no_token_id: str,
    clob_client: Any | None,
    paper_account: Any | None,
    dry_run: bool,
    trading_process_path: Path | None,
    market_slug: str = "",
    d_cb_btc: float | None = None,
    peer_risk2_tracker: Risk2Tracker | None = None,
    peer_risk3_tracker: Risk3Tracker | None = None,
    buy1_presign_store: Buy1PresignStore | None = None,
) -> None:
    if not tracker.active:
        return
    outcome = tracker.evaluate(
        d_cb_btc=d_cb_btc,
        best_ask_yes=best_ask_yes,
        best_ask_no=best_ask_no,
    )
    if outcome is None:
        return
    shares = tracker.hedge_shares()
    if shares is None:
        return

    token_id = yes_token_id if outcome == "YES" else no_token_id
    px = float(tracker.config.limit_price)
    side_ask = best_ask_yes if outcome == "YES" else best_ask_no
    side_bid = best_bid_yes if outcome == "YES" else best_bid_no
    buy1_outcome = tracker.buy1_outcome or "?"
    d_txt = f" d_cb_btc={float(d_cb_btc):.4f}" if d_cb_btc is not None else ""
    arm_txt = (
        f" arm_d_cb_btc={float(tracker.last_arm_d_cb_btc):.4f}"
        if tracker.last_arm_d_cb_btc is not None
        else ""
    )
    print(
        f"  {tag} [RISK1_TRIGGER] hedge={outcome_label(outcome)} "
        f"after_buy1={outcome_label(buy1_outcome)} "
        f"best_ask={side_ask:.4f}{d_txt}{arm_txt} "
        f"px={px:.4f} sz={shares:.4f} type=GTC"
        f"{format_t_minus_suffix(remaining_s)}",
    )
    if peer_risk2_tracker is not None:
        peer_risk2_tracker.freeze_for_peer_risk()
    if peer_risk3_tracker is not None:
        peer_risk3_tracker.freeze_for_peer_risk()
    presigned_buy: Any | None = None
    if buy1_presign_store is not None:
        presigned_buy = buy1_presign_store.take_hedge_presigned(outcome)
    ok, order_id = await _submit_buy_limit_order(
        token_id=token_id,
        price=px,
        shares=shares,
        clob_client=clob_client,
        paper_account=paper_account,
        dry_run=dry_run,
        book_bid=side_bid,
        book_ask=side_ask,
        presigned=presigned_buy,
    )
    oid_txt = f" order_id={order_id}" if order_id else ""
    presign_txt = " presigned=1" if presigned_buy is not None else ""
    print(
        f"  {tag} [RISK1] limit BUY {symbol} outcome={outcome_label(outcome)} "
        f"px={px:.4f} sz={shares:.4f} type=GTC ok={ok}{presign_txt}{oid_txt}"
        f"{format_t_minus_suffix(remaining_s)}",
    )
    if ok:
        tracker.on_hedge_submitted()
    if trading_process_path is not None:
        append_trading_jsonl(
            trading_process_path,
            enrich_strategy_row_t_minus(
                {
                    "event": "RISK1",
                    "ts_utc": utc_iso_z(),
                    "tag": tag,
                    "symbol": symbol,
                    "slug": market_slug or None,
                    "outcome": outcome,
                    "buy1_outcome": buy1_outcome,
                    "best_ask": float(side_ask),
                    "best_ask_yes": float(best_ask_yes),
                    "best_ask_no": float(best_ask_no),
                    "d_cb_btc": float(d_cb_btc) if d_cb_btc is not None else None,
                    "arm_d_cb_btc": (
                        float(tracker.last_arm_d_cb_btc)
                        if tracker.last_arm_d_cb_btc is not None
                        else None
                    ),
                    "opposite_ask_min": float(tracker.config.opposite_ask_min),
                    "px": px,
                    "sz": shares,
                    "ok": bool(ok),
                    "order_id": order_id,
                },
                remaining_s=remaining_s,
            ),
        )


async def _process_risk3_tick(
    *,
    tracker: Risk3Tracker,
    tag: str,
    symbol: str,
    remaining_s: float,
    best_bid_yes: float,
    best_bid_no: float,
    best_ask_yes: float,
    best_ask_no: float,
    yes_token_id: str,
    no_token_id: str,
    clob_client: Any | None,
    paper_account: Any | None,
    dry_run: bool,
    trading_process_path: Path | None,
    market_slug: str = "",
    d_cb_btc: float | None = None,
    cl_btc_minus_twap_60s: float | None = None,
    peer_risk1_tracker: Risk1Tracker | None = None,
    peer_risk2_tracker: Risk2Tracker | None = None,
    buy1_presign_store: Buy1PresignStore | None = None,
) -> None:
    if not tracker.active:
        return
    outcome = tracker.evaluate(
        d_cb_btc=d_cb_btc,
        cl_btc_minus_twap_60s=cl_btc_minus_twap_60s,
        best_ask_yes=best_ask_yes,
        best_ask_no=best_ask_no,
    )
    if outcome is None:
        return
    shares = tracker.hedge_shares()
    if shares is None:
        return

    token_id = yes_token_id if outcome == "YES" else no_token_id
    px = float(tracker.config.limit_price)
    side_ask = best_ask_yes if outcome == "YES" else best_ask_no
    side_bid = best_bid_yes if outcome == "YES" else best_bid_no
    buy1_outcome = tracker.buy1_outcome or "?"
    d_txt = f" d_cb_btc={float(d_cb_btc):.4f}" if d_cb_btc is not None else ""
    t_txt = (
        f" T={float(tracker.last_threshold_t):.4f}"
        if tracker.last_threshold_t is not None
        else ""
    )
    cl_txt = (
        f" cl_twap={float(cl_btc_minus_twap_60s):.4f}"
        if cl_btc_minus_twap_60s is not None
        else ""
    )
    print(
        f"  {tag} [RISK3_TRIGGER] hedge={outcome_label(outcome)} "
        f"after_buy1={outcome_label(buy1_outcome)} "
        f"best_ask={side_ask:.4f}{d_txt}{cl_txt}{t_txt} "
        f"px={px:.4f} sz={shares:.4f} type=GTC"
        f"{format_t_minus_suffix(remaining_s)}",
    )
    if peer_risk1_tracker is not None:
        peer_risk1_tracker.freeze_for_peer_risk()
    if peer_risk2_tracker is not None:
        peer_risk2_tracker.freeze_for_peer_risk()
    presigned_buy: Any | None = None
    if buy1_presign_store is not None:
        presigned_buy = buy1_presign_store.take_hedge_presigned(outcome)
    ok, order_id = await _submit_buy_limit_order(
        token_id=token_id,
        price=px,
        shares=shares,
        clob_client=clob_client,
        paper_account=paper_account,
        dry_run=dry_run,
        book_bid=side_bid,
        book_ask=side_ask,
        presigned=presigned_buy,
    )
    oid_txt = f" order_id={order_id}" if order_id else ""
    presign_txt = " presigned=1" if presigned_buy is not None else ""
    print(
        f"  {tag} [RISK3] limit BUY {symbol} outcome={outcome_label(outcome)} "
        f"px={px:.4f} sz={shares:.4f} type=GTC ok={ok}{presign_txt}{oid_txt}"
        f"{format_t_minus_suffix(remaining_s)}",
    )
    if ok:
        tracker.on_hedge_submitted()
    if trading_process_path is not None:
        append_trading_jsonl(
            trading_process_path,
            enrich_strategy_row_t_minus(
                {
                    "event": "RISK3",
                    "ts_utc": utc_iso_z(),
                    "tag": tag,
                    "symbol": symbol,
                    "slug": market_slug or None,
                    "outcome": outcome,
                    "buy1_outcome": buy1_outcome,
                    "best_ask": float(side_ask),
                    "best_ask_yes": float(best_ask_yes),
                    "best_ask_no": float(best_ask_no),
                    "d_cb_btc": float(d_cb_btc) if d_cb_btc is not None else None,
                    "cl_btc_minus_twap_60s": (
                        float(cl_btc_minus_twap_60s)
                        if cl_btc_minus_twap_60s is not None
                        else None
                    ),
                    "threshold_t": (
                        float(tracker.last_threshold_t)
                        if tracker.last_threshold_t is not None
                        else None
                    ),
                    "cl_twap_scale": float(tracker.config.cl_twap_scale),
                    "opposite_ask_min": float(tracker.config.opposite_ask_min),
                    "arm_d_cb_btc": (
                        float(tracker.last_arm_d_cb_btc)
                        if tracker.last_arm_d_cb_btc is not None
                        else None
                    ),
                    "px": px,
                    "sz": shares,
                    "ok": bool(ok),
                    "order_id": order_id,
                },
                remaining_s=remaining_s,
            ),
        )


async def _process_sell1_tick(
    *,
    tracker: Sell1Tracker,
    tag: str,
    symbol: str,
    remaining_s: float,
    best_bid_yes: float,
    best_bid_no: float,
    best_ask_yes: float,
    best_ask_no: float,
    yes_token_id: str,
    no_token_id: str,
    clob_client: Any | None,
    paper_account: Any | None,
    dry_run: bool,
    trading_process_path: Path | None,
    market_slug: str = "",
    d_cb_btc: float | None = None,
) -> None:
    if not tracker.active:
        return
    outcome = tracker.evaluate(
        d_cb_btc=d_cb_btc,
        best_ask_yes=best_ask_yes,
        best_ask_no=best_ask_no,
    )
    if outcome is None:
        return
    shares = tracker.hedge_shares()
    if shares is None:
        return

    token_id = yes_token_id if outcome == "YES" else no_token_id
    px = float(tracker.config.limit_price)
    side_ask = best_ask_yes if outcome == "YES" else best_ask_no
    side_bid = best_bid_yes if outcome == "YES" else best_bid_no
    buy3_outcome = tracker.buy3_outcome or "?"
    d_txt = f" d_cb_btc={float(d_cb_btc):.4f}" if d_cb_btc is not None else ""
    arm_txt = (
        f" arm_d_cb_btc={float(tracker.last_arm_d_cb_btc):.4f}"
        if tracker.last_arm_d_cb_btc is not None
        else ""
    )
    print(
        f"  {tag} [SELL1_TRIGGER] hedge={outcome_label(outcome)} "
        f"after_buy3={outcome_label(buy3_outcome)} "
        f"best_ask={side_ask:.4f}{d_txt}{arm_txt} "
        f"px={px:.4f} sz={shares:.4f} type=GTC"
        f"{format_t_minus_suffix(remaining_s)}",
    )
    ok, order_id = await _submit_buy_limit_order(
        token_id=token_id,
        price=px,
        shares=shares,
        clob_client=clob_client,
        paper_account=paper_account,
        dry_run=dry_run,
        book_bid=side_bid,
        book_ask=side_ask,
    )
    oid_txt = f" order_id={order_id}" if order_id else ""
    print(
        f"  {tag} [SELL1] limit BUY {symbol} outcome={outcome_label(outcome)} "
        f"px={px:.4f} sz={shares:.4f} type=GTC ok={ok}{oid_txt}"
        f"{format_t_minus_suffix(remaining_s)}",
    )
    if ok:
        tracker.on_hedge_submitted()
    if trading_process_path is not None:
        append_trading_jsonl(
            trading_process_path,
            enrich_strategy_row_t_minus(
                {
                    "event": "SELL1",
                    "ts_utc": utc_iso_z(),
                    "tag": tag,
                    "symbol": symbol,
                    "slug": market_slug or None,
                    "outcome": outcome,
                    "buy3_outcome": buy3_outcome,
                    "best_ask": float(side_ask),
                    "best_ask_yes": float(best_ask_yes),
                    "best_ask_no": float(best_ask_no),
                    "d_cb_btc": float(d_cb_btc) if d_cb_btc is not None else None,
                    "arm_d_cb_btc": (
                        float(tracker.last_arm_d_cb_btc)
                        if tracker.last_arm_d_cb_btc is not None
                        else None
                    ),
                    "opposite_ask_min": float(tracker.config.opposite_ask_min),
                    "px": px,
                    "sz": shares,
                    "ok": bool(ok),
                    "order_id": order_id,
                },
                remaining_s=remaining_s,
            ),
        )


async def _process_buy2_tick(
    *,
    tracker: Buy2Tracker,
    tag: str,
    symbol: str,
    remaining_s: float,
    best_bid_yes: float,
    best_bid_no: float,
    best_ask_yes: float,
    best_ask_no: float,
    yes_token_id: str,
    no_token_id: str,
    clob_client: Any | None,
    paper_account: Any | None,
    dry_run: bool,
    trading_process_path: Path | None,
    market_slug: str = "",
) -> None:
    if not tracker.active:
        return
    outcome = tracker.evaluate(
        t_minus_s=remaining_s,
        best_ask_yes=best_ask_yes,
        best_ask_no=best_ask_no,
    )
    if outcome is None:
        return
    shares = tracker.size_shares()
    if shares is None:
        return

    token_id = yes_token_id if outcome == "YES" else no_token_id
    px = float(tracker.config.limit_price)
    side_ask = best_ask_yes if outcome == "YES" else best_ask_no
    side_bid = best_bid_yes if outcome == "YES" else best_bid_no
    n_up = int(tracker.config.rising_ticks)
    floor = float(tracker.config.min_best_ask)
    print(
        f"  {tag} [BUY2_TRIGGER] outcome={outcome_label(outcome)} "
        f"best_ask={side_ask:.4f} rising={n_up} last_ask>={floor:.2f} "
        f"px={px:.4f} sz={shares:.4f} type=GTC"
        f"{format_t_minus_suffix(remaining_s)}",
    )
    ok, order_id = await _submit_buy_limit_order(
        token_id=token_id,
        price=px,
        shares=shares,
        clob_client=clob_client,
        paper_account=paper_account,
        dry_run=dry_run,
        book_bid=side_bid,
        book_ask=side_ask,
    )
    oid_txt = f" order_id={order_id}" if order_id else ""
    print(
        f"  {tag} [BUY2] limit BUY {symbol} outcome={outcome_label(outcome)} "
        f"px={px:.4f} sz={shares:.4f} type=GTC ok={ok}{oid_txt}"
        f"{format_t_minus_suffix(remaining_s)}",
    )
    if ok:
        tracker.on_buy_submitted(outcome)
    if trading_process_path is not None:
        append_trading_jsonl(
            trading_process_path,
            enrich_strategy_row_t_minus(
                {
                    "event": "BUY2",
                    "ts_utc": utc_iso_z(),
                    "tag": tag,
                    "symbol": symbol,
                    "slug": market_slug or None,
                    "outcome": outcome,
                    "best_ask": float(side_ask),
                    "best_ask_yes": float(best_ask_yes),
                    "best_ask_no": float(best_ask_no),
                    "min_best_ask": floor,
                    "rising_ticks": n_up,
                    "px": px,
                    "sz": shares,
                    "ok": bool(ok),
                    "order_id": order_id,
                },
                remaining_s=remaining_s,
            ),
        )


async def _process_buy3_tick(
    *,
    tracker: Buy3Tracker,
    tag: str,
    symbol: str,
    remaining_s: float,
    best_bid_yes: float,
    best_bid_no: float,
    best_ask_yes: float,
    best_ask_no: float,
    yes_token_id: str,
    no_token_id: str,
    clob_client: Any | None,
    paper_account: Any | None,
    dry_run: bool,
    trading_process_path: Path | None,
    market_slug: str = "",
    spot_minus_strike: float | None = None,
    cl_btc_minus_twap_60s: float | None = None,
    sell1_tracker: Sell1Tracker | None = None,
    sell2_tracker: Sell2Tracker | None = None,
    rem_yes: float = 0.0,
    rem_no: float = 0.0,
) -> None:
    if not tracker.active:
        return
    outcome = tracker.evaluate(
        t_minus_s=remaining_s,
        best_ask_yes=best_ask_yes,
        best_ask_no=best_ask_no,
        spot_minus_strike_btc=spot_minus_strike,
        cl_btc_minus_twap_60s=cl_btc_minus_twap_60s,
    )
    if outcome is None:
        return
    shares = tracker.size_shares()
    if shares is None:
        return

    token_id = yes_token_id if outcome == "YES" else no_token_id
    px = float(tracker.config.limit_price)
    side_ask = best_ask_yes if outcome == "YES" else best_ask_no
    side_bid = best_bid_yes if outcome == "YES" else best_bid_no
    lo = float(tracker.config.min_best_ask)
    hi = float(tracker.config.max_best_ask)
    print(
        f"  {tag} [BUY3_TRIGGER] outcome={outcome_label(outcome)} "
        f"best_ask={side_ask:.4f} band=[{lo:.2f},{hi:.2f}] "
        f"px={px:.4f} sz={shares:.4f} type=GTC"
        f"{format_t_minus_suffix(remaining_s)}",
    )
    ok, order_id = await _submit_buy_limit_order(
        token_id=token_id,
        price=px,
        shares=shares,
        clob_client=clob_client,
        paper_account=paper_account,
        dry_run=dry_run,
        book_bid=side_bid,
        book_ask=side_ask,
    )
    oid_txt = f" order_id={order_id}" if order_id else ""
    print(
        f"  {tag} [BUY3] limit BUY {symbol} outcome={outcome_label(outcome)} "
        f"px={px:.4f} sz={shares:.4f} type=GTC ok={ok}{oid_txt}"
        f"{format_t_minus_suffix(remaining_s)}",
    )
    if ok:
        tracker.on_buy_submitted(outcome)
        if sell1_tracker is not None:
            sell1_tracker.on_buy3_submitted(outcome, float(shares))
        if sell2_tracker is not None:
            sell2_tracker.on_buy3_submitted(
                outcome,
                rem_yes=float(rem_yes),
                rem_no=float(rem_no),
            )
    if trading_process_path is not None:
        append_trading_jsonl(
            trading_process_path,
            enrich_strategy_row_t_minus(
                {
                    "event": "BUY3",
                    "ts_utc": utc_iso_z(),
                    "tag": tag,
                    "symbol": symbol,
                    "slug": market_slug or None,
                    "outcome": outcome,
                    "best_ask": float(side_ask),
                    "best_ask_yes": float(best_ask_yes),
                    "best_ask_no": float(best_ask_no),
                    "min_best_ask": lo,
                    "max_best_ask": hi,
                    "px": px,
                    "sz": shares,
                    "ok": bool(ok),
                    "order_id": order_id,
                    "spot_minus_strike_btc": (
                        float(spot_minus_strike) if spot_minus_strike is not None else None
                    ),
                    "cl_btc_minus_twap_60s": (
                        float(cl_btc_minus_twap_60s)
                        if cl_btc_minus_twap_60s is not None
                        else None
                    ),
                },
                remaining_s=remaining_s,
            ),
        )


def _format_yes_no_book_prices(
    best_ask_yes: float,
    best_bid_yes: float,
    best_ask_no: float,
    best_bid_no: float,
) -> str:
    """YES/NO top-of-book for monitor stdout (ask + bid on one line)."""
    return (
        f"🟢YES best_ask={best_ask_yes:.4f} best_bid={best_bid_yes:.4f} "
        f"🔴NO best_ask={best_ask_no:.4f} best_bid={best_bid_no:.4f}"
    )


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _rem_inventory_suffix(
    rem_yes: float,
    rem_no: float,
    *,
    show_inventory: bool,
) -> str:
    """Format remaining YES/NO shares for monitor logs."""
    if not show_inventory:
        return ""
    return f" rem_YES={float(rem_yes):.4f} rem_NO={float(rem_no):.4f}"


def _rem_inventory_market_tick_suffix(
    symbol: str,
    rem_yes: float,
    rem_no: float,
    *,
    show_inventory: bool,
) -> str:
    """Per-asset suffix for wave [MARKET_TICK], e.g. 🟢rem_YES_btc=1.0000 🔴rem_NO_btc=0.0000."""
    sym = symbol.lower().strip()
    if not sym or not show_inventory:
        return ""
    return f" 🟢rem_YES_{sym}={float(rem_yes):.4f} 🔴rem_NO_{sym}={float(rem_no):.4f}"


def _calibrated_spot_for_strike_compare(
    raw: float | None,
    *,
    spot_log_key: str,
    spot_difference_delta_usd: float,
) -> float | None:
    """Raw live price → value used for spot_minus_strike (optional USD offset for exchange spot)."""
    if raw is None or raw <= 0:
        return None
    out = float(raw)
    if spot_log_key == "spot":
        d = float(spot_difference_delta_usd or 0.0)
        if d:
            out -= d
    if out <= 0:
        return None
    return out


def _exchange_spot_applies_delta(spot_log_key: str) -> bool:
    return spot_log_key == "spot"


# Assets without Binance spot USDT — live spot from Bybit instead.
_BYBIT_SPOT_ASSETS = frozenset({"hype"})


def _resolve_chainlink_creds(feed: StrikeSpotContext | None) -> tuple[str, str]:
    """User ID + secret from context, with CHAINLINK_CLIENT_* env aliases."""
    import os

    uid = ""
    secret = ""
    if feed is not None:
        uid = str(feed.chainlink_user_id or "").strip()
        secret = str(feed.chainlink_secret or "").strip()
    uid = uid or (os.getenv("CHAINLINK_CLIENT_ID") or "").strip()
    uid = uid or (os.getenv("POLYBOT5M_PRICE_FEED__CHAINLINK__STREAMS_USER_ID") or "").strip()
    secret = secret or (os.getenv("CHAINLINK_CLIENT_SECRET") or "").strip()
    secret = secret or (os.getenv("POLYBOT5M_PRICE_FEED__CHAINLINK__STREAMS_SECRET") or "").strip()
    return uid, secret


def compute_chainlink_minus_twap(
    chainlink_spot_store: dict[str, float] | None,
    *,
    symbol: str,
    twap: float | None = None,
    spot_log_key: str | None = None,
) -> float | None:
    """Chainlink mid minus TWAP spot (e.g. cl_btc_minus_twap_60s)."""
    if not chainlink_spot_store:
        return None
    sym = monitor_wave_gate_symbol(str(symbol or "").strip().strip("[]"))
    if not sym:
        return None
    twap_key = str(spot_log_key or "").strip()
    if twap is None or float(twap) <= 0 or not twap_key.startswith("twap_"):
        return None
    product_id = f"{sym.upper()}-USD"
    price = chainlink_spot_store.get(product_id)
    if price is None or float(price) <= 0:
        return None
    return float(price) - float(twap)


def format_chainlink_spot_line(
    symbol: str,
    chainlink_spot_store: dict[str, float] | None,
    *,
    twap: float | None = None,
    spot_log_key: str | None = None,
    min_yes_best_ask: float | None = None,
    min_no_best_ask: float | None = None,
) -> str | None:
    """Display-only Chainlink mid/ref spot line with optional TWAP delta.

    e.g. ``🪙cl_btc=63321.3243   💰cl_btc_minus_twap_60s = 0.442135 🟢5m_min_yes_best_ask = 0.12``
    """
    if not chainlink_spot_store:
        return None
    sym_raw = str(symbol or "").strip().strip("[]")
    sym = monitor_wave_gate_symbol(sym_raw) if sym_raw else ""
    if not sym:
        return None
    product_id = f"{sym.upper()}-USD"
    price = chainlink_spot_store.get(product_id)
    if price is None or float(price) <= 0:
        return None
    line = f"🪙cl_{sym}={float(price):.4f}"
    twap_key = str(spot_log_key or "").strip()
    if twap is not None and float(twap) > 0 and twap_key.startswith("twap_"):
        delta = float(price) - float(twap)
        line += f"   💰cl_{sym}_minus_{twap_key} = {delta:.6f}"
    ep = monitor_wave_gate_epoch(sym_raw)
    if ep:
        if min_yes_best_ask is not None:
            line += f" 🟢{ep}_min_yes_best_ask = {float(min_yes_best_ask):.2f}"
        if min_no_best_ask is not None:
            line += f" 🔴{ep}_min_no_best_ask = {float(min_no_best_ask):.2f}"
    return line


def _coinbase_spot_price(
    symbol: str,
    coinbase_spot_store: dict[str, float] | None,
) -> float | None:
    if not coinbase_spot_store:
        return None
    sym_raw = str(symbol or "").strip().strip("[]")
    sym = monitor_wave_gate_symbol(sym_raw) if sym_raw else ""
    if not sym:
        return None
    product_id = f"{sym.upper()}-USD"
    price = coinbase_spot_store.get(product_id)
    if price is None or float(price) <= 0:
        return None
    return float(price)


def format_coinbase_spot_line(
    symbol: str,
    coinbase_spot_store: dict[str, float] | None,
    *,
    twap: float | None = None,
    spot_log_key: str | None = None,
    previous_cb_btc: float | None = None,
) -> tuple[str | None, float | None]:
    """Display-only Coinbase ticker with tick delta and TWAP delta.

    e.g. ``🪙cb_btc=77660.6800    💰d_cb_btc = 1.6700  💰cb_btc_minus_twap_60s = 6.2181``

    Returns ``(line, current_price)`` so callers can track ``previous_cb_btc``.
    """
    price = _coinbase_spot_price(symbol, coinbase_spot_store)
    if price is None:
        return None, None
    sym_raw = str(symbol or "").strip().strip("[]")
    sym = monitor_wave_gate_symbol(sym_raw) if sym_raw else ""
    line = f"🪙cb_{sym}={price:.4f}"
    if previous_cb_btc is not None:
        d_cb = price - float(previous_cb_btc)
        line += f"    💰d_cb_{sym} = {d_cb:.4f}"
    twap_key = str(spot_log_key or "").strip()
    if twap is not None and float(twap) > 0 and twap_key.startswith("twap_"):
        cb_minus_twap = price - float(twap)
        line += f"  💰cb_{sym}_minus_{twap_key} = {cb_minus_twap:.4f}"
    return line, price


def _monitoring_label_for_spot_provider(provider: str) -> str:
    """Human label for wave header: chainlink | RTDS | binance | bybit."""
    sp = str(provider or "").lower().strip()
    if sp in ("chainlink_twap", "chainlink", "twap"):
        return "chainlink"
    if sp in ("polymarket_rtds", "rtds"):
        return "RTDS"
    if sp in ("bybit",):
        return "bybit"
    if sp in ("binance",):
        return "binance"
    return sp or "unknown"


def _start_spot_feed_task(
    *,
    product_id: str,
    price_store: dict[str, float],
    stop_oracle: asyncio.Event,
    strike_spot_feed: StrikeSpotContext | None = None,
) -> tuple[str, str, asyncio.Task]:
    """Start live price feed. Returns (spot_log_key, monitoring_label, task).

    Providers:
      chainlink_twap  — Chainlink Data Streams TWAP (WS + REST backup; creds + feed ID)
      polymarket_rtds — Polymarket RTDS TWAP (WS reconnect; Chainlink backup if creds)
      binance/bybit   — exchange ticker (legacy)

    ``monitoring_label`` is the *preferred* source after startup fallback (e.g. RTDS when
    Chainlink creds/feed IDs are missing). Runtime failover may switch transports mid-run.
    """
    from polybot5m.data.chainlink_twap_feed import twap_window_seconds_for_interval
    from polybot5m.data.spot_feed import (
        resolve_chainlink_feed_for_asset,
        run_twap_spot_with_failover,
    )

    asset = str(product_id or "").split("-", 1)[0].lower().strip()
    sp = (
        str(getattr(strike_spot_feed, "spot_provider", "") or "binance").lower().strip()
        if strike_spot_feed is not None
        else "binance"
    )
    interval_secs = int(getattr(strike_spot_feed, "interval_secs", 300) or 300) if strike_spot_feed else 300
    window = int(
        getattr(strike_spot_feed, "twap_window_seconds", 0) or 0
    ) if strike_spot_feed else 0
    if window not in (30, 60):
        window = twap_window_seconds_for_interval(interval_secs)

    if sp in ("chainlink_twap", "chainlink", "twap", "polymarket_rtds", "rtds"):
        uid, secret = _resolve_chainlink_creds(strike_spot_feed)
        feed_id = resolve_chainlink_feed_for_asset(
            asset=asset,
            window_seconds=window,
            twap_30s_feed_ids=dict(getattr(strike_spot_feed, "chainlink_twap_30s_feed_ids", None) or {}),
            twap_60s_feed_ids=dict(getattr(strike_spot_feed, "chainlink_twap_60s_feed_ids", None) or {}),
        )
        preferred = sp
        if preferred in ("chainlink_twap", "chainlink", "twap") and not (uid and secret and feed_id):
            print(
                f"  [spot] chainlink_twap unavailable for {asset}/{window}s "
                f"(creds={'ok' if uid and secret else 'missing'}, feed_id={'ok' if feed_id else 'missing'}) "
                f"— falling back to polymarket_rtds"
            )
            preferred = "polymarket_rtds"

        poll_s = float(getattr(strike_spot_feed, "chainlink_poll_interval_s", 1.0) or 1.0)
        rest = str(getattr(strike_spot_feed, "chainlink_rest_url", "") or "") or None
        ws = str(getattr(strike_spot_feed, "chainlink_ws_url", "") or "") or None
        prefer_ws = bool(getattr(strike_spot_feed, "chainlink_prefer_ws", True))
        failover_stale = float(getattr(strike_spot_feed, "twap_failover_stale_s", 25.0) or 25.0)
        meta_store: dict[str, Any] = {}
        label_provider = (
            "chainlink_twap" if preferred in ("chainlink_twap", "chainlink", "twap") else "polymarket_rtds"
        )
        return (
            f"twap_{window}s",
            _monitoring_label_for_spot_provider(label_provider),
            asyncio.create_task(
                run_twap_spot_with_failover(
                    preferred=preferred,
                    asset=asset,
                    window_seconds=window,
                    product_id=product_id,
                    price_store=price_store,
                    stop_event=stop_oracle,
                    meta_store=meta_store,
                    chainlink_user_id=uid,
                    chainlink_secret=secret,
                    chainlink_feed_id=feed_id,
                    chainlink_rest_url=rest or "https://api.dataengine.chain.link",
                    chainlink_ws_url=ws or "wss://ws.dataengine.chain.link",
                    chainlink_poll_interval_s=poll_s,
                    chainlink_prefer_ws=prefer_ws,
                    failover_stale_s=failover_stale,
                )
            ),
        )

    if asset in _BYBIT_SPOT_ASSETS:
        return (
            "spot",
            _monitoring_label_for_spot_provider("bybit"),
            asyncio.create_task(
                run_bybit_ws([product_id], price_store, stop_oracle, None),
            ),
        )
    return (
        "spot",
        _monitoring_label_for_spot_provider("binance"),
        asyncio.create_task(
            run_binance_ws([product_id], price_store, stop_oracle, None),
        ),
    )


def _spot_delta_for_symbol(strike_spot_feed: StrikeSpotContext | None) -> float:
    """Resolve USD spot delta using per-symbol config with global fallback."""
    if strike_spot_feed is None:
        return 0.0
    sym = str(strike_spot_feed.symbol or "").lower().strip()
    m = {
        "btc": float(getattr(strike_spot_feed, "spot_difference_delta_usd_btc", 0.0) or 0.0),
        "eth": float(getattr(strike_spot_feed, "spot_difference_delta_usd_eth", 0.0) or 0.0),
        "sol": float(getattr(strike_spot_feed, "spot_difference_delta_usd_sol", 0.0) or 0.0),
        "xrp": float(getattr(strike_spot_feed, "spot_difference_delta_usd_xrp", 0.0) or 0.0),
        "doge": float(getattr(strike_spot_feed, "spot_difference_delta_usd_doge", 0.0) or 0.0),
        "hype": float(getattr(strike_spot_feed, "spot_difference_delta_usd_hype", 0.0) or 0.0),
        "bnb": float(getattr(strike_spot_feed, "spot_difference_delta_usd_bnb", 0.0) or 0.0),
    }
    if sym in m:
        return m[sym]
    return float(getattr(strike_spot_feed, "spot_difference_delta_usd", 0.0) or 0.0)


@dataclass
class MonitorBookBundle:
    book_store: InMemoryOrderbookStore
    user_store: UserChannelStore | None = None


def resolve_clob_ws_auth(
    *,
    api_key: str = "",
    api_secret: str = "",
    api_passphrase: str = "",
    clob_client: Any | None = None,
) -> ClobWsCredentials | None:
    """CLOB API creds for user-channel WebSocket — must match the signing wallet."""
    from_client = credentials_from_clob_client(clob_client)
    if from_client is not None:
        return from_client
    key = (api_key or "").strip()
    secret = (api_secret or "").strip()
    passphrase = (api_passphrase or "").strip()
    auth = ClobWsCredentials(api_key=key, api_secret=secret, api_passphrase=passphrase)
    return auth if auth.valid() else None


def _log_user_trade_event(
    *,
    tag: str,
    trading_process_path: Path | None,
    trading_journal: TradingCycleJournal | None,
    user_store: UserChannelStore,
    data: dict[str, Any],
    remaining_s: float | None = None,
) -> None:
    row = user_store.trade_row_for_log(data)
    row["tag"] = tag
    row = enrich_strategy_row_t_minus(row, remaining_s=remaining_s)
    if trading_journal is not None:
        trading_journal.log_user_trade(row)
    elif trading_process_path is not None:
        row["ts_utc"] = utc_iso_z()
        append_trading_jsonl(trading_process_path, row)
    print(
        f"  {tag} [USER_TRADE] {outcome_label(str(row.get('outcome') or ''))} "
        f"{row.get('side')} "
        f"px={row.get('price')} sz={row.get('size')} "
        f"status={row.get('status')} trader_side={row.get('trader_side')}"
        f"{format_t_minus_suffix(remaining_s)}",
    )


@contextlib.asynccontextmanager
async def clob_monitor_session(
    *,
    clob_ws_url: str | None,
    yes_token_id: str,
    no_token_id: str,
    condition_id: str = "",
    user_ws_auth: ClobWsCredentials | None = None,
    user_ws_enabled: bool = True,
    trading_process_path: Path | None = None,
    trading_journal: TradingCycleJournal | None = None,
    tag: str = "",
    remaining_s_fn: Callable[[], float] | None = None,
    on_user_trade: Callable[[dict[str, Any]], Any] | None = None,
):
    """Book store for REST polling; optional authenticated user WS for fills on this condition."""
    _ws = (clob_ws_url or "").strip() or WS_URL
    store = InMemoryOrderbookStore()
    user_store: UserChannelStore | None = None
    user_client: ClobUserWebSocket | None = None
    cid = normalize_condition_id(condition_id)

    try:
        if user_ws_enabled and user_ws_auth is not None and user_ws_auth.valid() and cid:
            user_store = UserChannelStore(
                condition_id=cid,
                yes_token_id=yes_token_id,
                no_token_id=no_token_id,
            )

            async def _on_trade(data: dict[str, Any]) -> None:
                user_store.apply_trade(data)
                rem = remaining_s_fn() if remaining_s_fn is not None else None
                row = user_store.trade_row_for_log(data)
                _log_user_trade_event(
                    tag=tag,
                    trading_process_path=trading_process_path,
                    trading_journal=trading_journal,
                    user_store=user_store,
                    data=data,
                    remaining_s=rem,
                )
                if on_user_trade is not None:
                    try:
                        result = on_user_trade(row)
                        if asyncio.iscoroutine(result):
                            await result
                    except Exception as e:
                        print(f"  {tag} strategy on_user_trade error: {e}")

            user_client = ClobUserWebSocket(_ws, auth=user_ws_auth, on_trade=_on_trade)
            try:
                await user_client.connect([cid])
                print(f"  {tag} MONITOR user WS {_ws}/ws/user condition={cid[:24]}...")
            except UserWsAuthError as e:
                print(f"  {tag} MONITOR user WS auth failed: {e}")
                user_store = None
                user_client = None

        yield MonitorBookBundle(book_store=store, user_store=user_store)
    finally:
        if user_client is not None:
            await user_client.disconnect()


async def post_redeem_monitor_orderbooks(
    clob_base_url: str,
    yes_token_id: str,
    no_token_id: str,
    duration_s: float,
    tag: str,
    poll_interval_s: float,
) -> None:
    """After redeem: poll public order books for `duration_s` seconds."""
    if duration_s <= 0:
        return
    from polybot5m.data.clob_rest import fetch_order_book

    end = time.monotonic() + duration_s
    print(f"  {tag} POST_REDEEM monitor {duration_s:g}s")
    while time.monotonic() < end:
        try:
            book_yes, book_no = await asyncio.gather(
                fetch_order_book(yes_token_id, clob_base_url),
                fetch_order_book(no_token_id, clob_base_url),
            )
            ay = _best_ask_from_book(book_yes)
            an = _best_ask_from_book(book_no)
            line = f"  {tag} [POST_REDEEM] 🟢YES best_ask={ay:.4f} 🔴NO best_ask={an:.4f} sum={ay + an:.4f}"
            print(MONITOR_LOG_SEPARATOR)
            print(line)
        except Exception as e:
            print(f"  {tag} [POST_REDEEM] book error: {e}")
        await asyncio.sleep(poll_interval_s)


async def monitor_orderbook_until_epoch_end(
    clob_base_url: str,
    yes_token_id: str,
    no_token_id: str,
    epoch_end: datetime,
    tag: str = "",
    poll_interval_s: float = 0.5,
    market_log_interval_s: float = 1.0,
    monitor_verbose_seconds_before_end: float = 5.0,
    *,
    strike_spot_feed: StrikeSpotContext | None = None,
    log_strike_spot_interval_s: float = 0.0,
    run_strike_spot_oracle: bool = False,
    trading_process_path: Path | None = None,
    trading_journal: TradingCycleJournal | None = None,
    trading_process_log_mode: str = "trades",
    trading_process_log_interval_s: float = 0.0,
    trading_process_log_stdout: bool = False,
    monitor_wave_gate: MonitorWavePrintGate | None = None,
    monitor_gate_symbol: str = "",
    spot_minus_strike_difference_rate_lookback_s: float = 0.0,
    clob_client: Any | None = None,
    paper_account: Any | None = None,
    balance_poll_interval_s: float | None = None,
    condition_id: str = "",
    split_inventory_yes: float = 0.0,
    split_inventory_no: float = 0.0,
    balance_rpc_url: str = "",
    balance_wallet_address: str = "",
    clob_ws_url: str | None = None,
    clob_api_key: str = "",
    clob_api_secret: str = "",
    clob_api_passphrase: str = "",
    monitor_user_ws_enabled: bool = True,
    btc_monitor: BtcMonitorCoordinator | None = None,
    rest_book_timeout_s: float = 3.0,
    balance_refresh_timeout_s: float = 3.0,
    balance_force_refresh_min_s: float = 1.0,
    slug_early_prediction_enabled: bool = True,
    slug_early_prediction_t_minus_min: float = 180.0,
    slug_early_prediction_t_minus_max: float = 183.0,
    slug_early_prediction_late_join_enabled: bool = True,
    slug_early_prediction_t_minus_late_min: float = 40.0,
    dry_run: bool = False,
    market_slug: str = "",
    chainlink_spot_store: dict[str, float] | None = None,
    chainlink_spot_log_enabled: bool = False,
    coinbase_spot_store: dict[str, float] | None = None,
    coinbase_spot_log_enabled: bool = False,
    buy1_enabled: bool = False,
    buy1_t_minus_max_s: float = 60.0,
    buy1_t_minus_min_s: float = 0.0,
    buy1_spot_abs_max: float = 30.0,
    buy1_twap_vs_spot_mult: float = 2.0,
    buy1_lookback_ticks: int = 10,
    buy1_min_best_ask: float = 0.65,
    buy1_max_best_ask: float = 0.50,
    buy1_limit_price: float = 0.99,
    buy1_size_shares: float = 5.0,
    buy1_max_buys_per_slug: int = 1,
    buy1_symbol: str = "btc",
    buy1_epoch: str = "5m",
    buy1_presign_enabled: bool = True,
    buy2_enabled: bool = False,
    buy2_t_minus_max_s: float = 5.0,
    buy2_t_minus_min_s: float = 0.0,
    buy2_rising_ticks: int = 3,
    buy2_min_best_ask: float = 0.6,
    buy2_limit_price: float = 0.99,
    buy2_size_shares: float = 50.0,
    buy2_max_buy2s_per_slug: int = 1,
    buy2_symbol: str = "btc",
    buy2_epoch: str = "5m",
    buy3_enabled: bool = False,
    buy3_t_minus_max_s: float = 100.0,
    buy3_t_minus_min_s: float = 90.0,
    buy3_min_best_ask: float = 0.6,
    buy3_max_best_ask: float = 0.9,
    buy3_limit_price: float = 0.99,
    buy3_size_shares: float = 50.0,
    buy3_max_buy3s_per_slug: int = 1,
    buy3_symbol: str = "btc",
    buy3_epoch: str = "5m",
    buy3_spot_cl_compare_enabled: bool = False,
    buy3_spot_cl_threshold_yes: float = 1.0,
    buy3_spot_cl_threshold_no: float = -1.0,
    risk1_enabled: bool = False,
    risk1_d_cb_btc_threshold: float = 2.5,
    risk1_opposite_ask_min: float = 0.08,
    risk1_limit_price: float = 0.99,
    risk1_symbol: str = "btc",
    risk1_epoch: str = "5m",
    sell1_enabled: bool = False,
    sell1_d_cb_btc_threshold: float = 2.5,
    sell1_opposite_ask_min: float = 0.08,
    sell1_limit_price: float = 0.99,
    sell1_symbol: str = "btc",
    sell1_epoch: str = "5m",
    risk2_enabled: bool = False,
    risk2_bid_max: float = 0.5,
    risk2_low_bid_ticks: int = 2,
    risk2_limit_price: float = 0.01,
    risk2_symbol: str = "btc",
    risk2_epoch: str = "5m",
    risk3_enabled: bool = False,
    risk3_cl_twap_scale: float = 0.5,
    risk3_opposite_ask_min: float = 0.06,
    risk3_limit_price: float = 0.99,
    risk3_symbol: str = "btc",
    risk3_epoch: str = "5m",
    sell2_enabled: bool = False,
    sell2_bid_max: float = 0.5,
    sell2_low_bid_ticks: int = 2,
    sell2_limit_price: float = 0.01,
    sell2_symbol: str = "btc",
    sell2_epoch: str = "5m",
) -> dict[str, Any]:
    """
    Poll YES/NO CLOB books via REST until `epoch_end` (UTC).
    Evaluation runs every ``poll_interval_s`` using the latest polled snapshot.
    """
    _tp_mode = str(trading_process_log_mode or "trades").strip().lower()
    if _tp_mode not in ("full", "trades"):
        _tp_mode = "trades"
    _tp_trades_only = _tp_mode == "trades"

    last_market_log = 0.0
    rem_yes = max(0.0, float(split_inventory_yes))
    rem_no = max(0.0, float(split_inventory_no))
    rem_state: dict[str, float] = {"yes": rem_yes, "no": rem_no}
    book_state: dict[str, float] = {
        "best_bid_yes": 0.0,
        "best_bid_no": 0.0,
        "best_ask_yes": 0.0,
        "best_ask_no": 0.0,
    }

    og_line = ""
    if strike_spot_feed is not None:
        og_line = (
            f"; strike_feed={strike_spot_feed.strike_provider}+spot={strike_spot_feed.spot_provider} "
            f"({strike_spot_feed.symbol.upper()}-USD)"
        )
    user_auth = resolve_clob_ws_auth(
        api_key=clob_api_key,
        api_secret=clob_api_secret,
        api_passphrase=clob_api_passphrase,
        clob_client=clob_client,
    )
    user_ws_line = ""
    if monitor_user_ws_enabled and user_auth and (condition_id or "").strip():
        user_ws_line = f" + user WS (api_key={user_auth.api_key[:8]}...)"
    elif monitor_user_ws_enabled and not user_auth:
        user_ws_line = " (user WS off: no valid CLOB API_KEY/SECRET/PASSPHRASE)"
    print(
        f"  {tag} MONITOR (REST /book every {poll_interval_s:g}s{user_ws_line}{og_line}) until epoch end",
    )

    buy1_tracker: Buy1Tracker | None = None
    if buy1_enabled and monitor_gate_symbol == f"{buy1_symbol}/{buy1_epoch}":
        buy1_tracker = Buy1Tracker(
            Buy1Config(
                enabled=True,
                t_minus_max_s=buy1_t_minus_max_s,
                t_minus_min_s=buy1_t_minus_min_s,
                spot_abs_max=buy1_spot_abs_max,
                twap_vs_spot_mult=buy1_twap_vs_spot_mult,
                lookback_ticks=buy1_lookback_ticks,
                min_best_ask=buy1_min_best_ask,
                max_best_ask=buy1_max_best_ask,
                limit_price=buy1_limit_price,
                size_shares=buy1_size_shares,
                max_buys_per_slug=buy1_max_buys_per_slug,
                symbol=buy1_symbol,
                epoch=buy1_epoch,
            )
        )
        print(
            f"  {tag} BUY1 armed t=({buy1_t_minus_min_s:g},{buy1_t_minus_max_s:g}]s "
            f"|sms|<{buy1_spot_abs_max:g} |avg_cl|>{buy1_twap_vs_spot_mult:g}*|sms| "
            f"target_ask=[{buy1_min_best_ask:g},{buy1_max_best_ask:g}] lookback={buy1_lookback_ticks} "
            f"px={buy1_limit_price:.2f} sz={buy1_size_shares:g} dry_run={dry_run}",
        )

    buy1_presign_store: Buy1PresignStore | None = None
    if (
        buy1_presign_enabled
        and buy1_tracker is not None
        and clob_client is not None
        and paper_account is None
        and not dry_run
    ):
        buy1_presign_store = Buy1PresignStore(
            yes_token_id=yes_token_id,
            no_token_id=no_token_id,
            buy_limit_price=float(buy1_limit_price),
            sell_limit_price=float(risk2_limit_price),
            size_shares=float(buy1_size_shares),
        )
        try:
            await buy1_presign_store.prepare_slug_buy_presigns(clob_client)
            print(
                f"  {tag} BUY1 presign ready: YES/NO BUY @ {buy1_limit_price:.2f} "
                f"sz={buy1_size_shares:g} (opposite reserved for Risk1/Risk3)",
            )
        except Exception as e:
            print(f"  {tag} BUY1 presign failed ({e}); sign-on-submit fallback")
            buy1_presign_store = None

    buy2_tracker: Buy2Tracker | None = None
    if buy2_enabled and monitor_gate_symbol == f"{buy2_symbol}/{buy2_epoch}":
        buy2_tracker = Buy2Tracker(
            Buy2Config(
                enabled=True,
                t_minus_max_s=buy2_t_minus_max_s,
                t_minus_min_s=buy2_t_minus_min_s,
                rising_ticks=buy2_rising_ticks,
                min_best_ask=buy2_min_best_ask,
                limit_price=buy2_limit_price,
                size_shares=buy2_size_shares,
                max_buy2s_per_slug=buy2_max_buy2s_per_slug,
                symbol=buy2_symbol,
                epoch=buy2_epoch,
            )
        )
        print(
            f"  {tag} BUY2 armed t=({buy2_t_minus_min_s:g},{buy2_t_minus_max_s:g}]s "
            f"rising={buy2_rising_ticks} ticks last_ask>={buy2_min_best_ask:g} "
            f"(higher ask if both) px={buy2_limit_price:.2f} sz={buy2_size_shares:g} "
            f"dry_run={dry_run}",
        )

    buy3_tracker: Buy3Tracker | None = None
    if buy3_enabled and monitor_gate_symbol == f"{buy3_symbol}/{buy3_epoch}":
        buy3_tracker = Buy3Tracker(
            Buy3Config(
                enabled=True,
                t_minus_max_s=buy3_t_minus_max_s,
                t_minus_min_s=buy3_t_minus_min_s,
                min_best_ask=buy3_min_best_ask,
                max_best_ask=buy3_max_best_ask,
                limit_price=buy3_limit_price,
                size_shares=buy3_size_shares,
                max_buy3s_per_slug=buy3_max_buy3s_per_slug,
                symbol=buy3_symbol,
                epoch=buy3_epoch,
                spot_cl_compare_enabled=buy3_spot_cl_compare_enabled,
                spot_cl_threshold_yes=buy3_spot_cl_threshold_yes,
                spot_cl_threshold_no=buy3_spot_cl_threshold_no,
            )
        )
        spot_cl_line = ""
        if buy3_spot_cl_compare_enabled:
            th_yes = float(buy3_spot_cl_threshold_yes)
            th_no = float(buy3_spot_cl_threshold_no)
            spot_cl_line = (
                f" spot/cl YES>({th_yes:g},{th_yes:g}) NO<({th_no:g},{th_no:g})"
            )
        print(
            f"  {tag} BUY3 armed t=({buy3_t_minus_min_s:g},{buy3_t_minus_max_s:g}]s "
            f"ask=[{buy3_min_best_ask:g},{buy3_max_best_ask:g}] (higher ask if both)"
            f"{spot_cl_line} "
            f"px={buy3_limit_price:.2f} sz={buy3_size_shares:g} dry_run={dry_run}",
        )

    risk1_tracker: Risk1Tracker | None = None
    if risk1_enabled and monitor_gate_symbol == f"{risk1_symbol}/{risk1_epoch}":
        risk1_tracker = Risk1Tracker(
            Risk1Config(
                enabled=True,
                d_cb_btc_threshold=risk1_d_cb_btc_threshold,
                opposite_ask_min=risk1_opposite_ask_min,
                limit_price=risk1_limit_price,
                symbol=risk1_symbol,
                epoch=risk1_epoch,
            )
        )
        print(
            f"  {tag} RISK1 armed after Buy1 |d_cb_btc|>{risk1_d_cb_btc_threshold:g} "
            f"opposite_ask>{risk1_opposite_ask_min:g} px={risk1_limit_price:.2f} "
            f"dry_run={dry_run}",
        )

    risk2_tracker: Risk2Tracker | None = None
    if risk2_enabled and monitor_gate_symbol == f"{risk2_symbol}/{risk2_epoch}":
        risk2_tracker = Risk2Tracker(
            Risk2Config(
                enabled=True,
                bid_max=risk2_bid_max,
                low_bid_ticks=risk2_low_bid_ticks,
                limit_price=risk2_limit_price,
                symbol=risk2_symbol,
                epoch=risk2_epoch,
            )
        )
        print(
            f"  {tag} RISK2 armed after Buy1 fill best_bid<{risk2_bid_max:g} "
            f"for {risk2_low_bid_ticks} ticks px={risk2_limit_price:.2f} "
            f"dry_run={dry_run}",
        )

    risk3_tracker: Risk3Tracker | None = None
    if risk3_enabled and monitor_gate_symbol == f"{risk3_symbol}/{risk3_epoch}":
        risk3_tracker = Risk3Tracker(
            Risk3Config(
                enabled=True,
                cl_twap_scale=risk3_cl_twap_scale,
                opposite_ask_min=risk3_opposite_ask_min,
                limit_price=risk3_limit_price,
                symbol=risk3_symbol,
                epoch=risk3_epoch,
            )
        )
        print(
            f"  {tag} RISK3 armed after Buy1 "
            f"YES:d_cb<=-{risk3_cl_twap_scale:g}*cl_twap NO:d_cb>=-{risk3_cl_twap_scale:g}*cl_twap "
            f"opposite_ask>{risk3_opposite_ask_min:g} px={risk3_limit_price:.2f} "
            f"dry_run={dry_run}",
        )

    sell1_tracker: Sell1Tracker | None = None
    if sell1_enabled and monitor_gate_symbol == f"{sell1_symbol}/{sell1_epoch}":
        sell1_tracker = Sell1Tracker(
            Sell1Config(
                enabled=True,
                d_cb_btc_threshold=sell1_d_cb_btc_threshold,
                opposite_ask_min=sell1_opposite_ask_min,
                limit_price=sell1_limit_price,
                symbol=sell1_symbol,
                epoch=sell1_epoch,
            )
        )
        print(
            f"  {tag} SELL1 armed after Buy3 |d_cb_btc|>{sell1_d_cb_btc_threshold:g} "
            f"opposite_ask>{sell1_opposite_ask_min:g} px={sell1_limit_price:.2f} "
            f"dry_run={dry_run}",
        )

    sell2_tracker: Sell2Tracker | None = None
    if sell2_enabled and monitor_gate_symbol == f"{sell2_symbol}/{sell2_epoch}":
        sell2_tracker = Sell2Tracker(
            Sell2Config(
                enabled=True,
                bid_max=sell2_bid_max,
                low_bid_ticks=sell2_low_bid_ticks,
                limit_price=sell2_limit_price,
                symbol=sell2_symbol,
                epoch=sell2_epoch,
            )
        )
        print(
            f"  {tag} SELL2 armed after Buy3 fill best_bid<{sell2_bid_max:g} "
            f"for {sell2_low_bid_ticks} ticks px={sell2_limit_price:.2f} "
            f"dry_run={dry_run}",
        )

    diff_rate_lookback = max(0.0, float(spot_minus_strike_difference_rate_lookback_s or 0.0))
    sms_diff_rate = (
        SpotMinusStrikeDifferenceRate(diff_rate_lookback) if diff_rate_lookback > 0 else None
    )
    sms_epoch_avg = SpotMinusStrikeEpochAverage()
    sms_epoch_extrema = SpotMinusStrikeEpochExtrema()
    min_yes_best_ask: float | None = None
    min_no_best_ask: float | None = None

    last_tp_mono = 0.0
    spot_delta = _spot_delta_for_symbol(strike_spot_feed)
    sms_interval_secs = (
        int(getattr(strike_spot_feed, "interval_secs", 300) or 300)
        if strike_spot_feed is not None
        else 300
    )

    stop_oracle: asyncio.Event | None = None
    oracle_task: asyncio.Task | None = None
    price_store: dict[str, float] = {}
    strike = 0.0
    strike_source = "none"
    strike_refresh_task: asyncio.Task | None = None
    product_id: str | None = None
    last_strike_spot_log = 0.0
    prev_cb_btc: float | None = None
    spot_log_key = "spot"
    monitoring_label: str | None = None
    need_oracle = strike_spot_feed is not None and (
        log_strike_spot_interval_s > 0 or run_strike_spot_oracle
    )
    if need_oracle:
        stop_oracle = asyncio.Event()
        product_id = f"{strike_spot_feed.symbol.upper()}-USD"
        spot_log_key, monitoring_label, oracle_task = _start_spot_feed_task(
            product_id=product_id,
            price_store=price_store,
            stop_oracle=stop_oracle,
            strike_spot_feed=strike_spot_feed,
        )
        for _ in range(50):
            if price_store.get(product_id):
                break
            await asyncio.sleep(0.1)
        strike, strike_source = await fetch_epoch_strike(
            strike_spot_feed.symbol.lower(),
            strike_spot_feed.epoch_start_unix,
            price_store,
            strike_spot_feed.strike_provider,
            strike_spot_feed.interval_secs,
            market_slug=strike_spot_feed.market_slug or "",
            return_source=True,
        )
        spot0 = price_store.get(product_id)
        sk = _fmt_strike_spot_price(float(strike)) if strike and strike > 0 else "—"
        spot0_cal = _calibrated_spot_for_strike_compare(
            spot0,
            spot_log_key=spot_log_key,
            spot_difference_delta_usd=spot_delta,
        )
        if spot0 and spot0 > 0:
            if _exchange_spot_applies_delta(spot_log_key) and spot_delta:
                sp = (
                    f"{_fmt_strike_spot_price(spot0)}→{_fmt_strike_spot_price(spot0_cal)}"
                    if spot0_cal is not None
                    else f"{_fmt_strike_spot_price(spot0)}→invalid_after_delta"
                )
            else:
                sp = _fmt_strike_spot_price(spot0)
        else:
            sp = "—"
        _sep_top = MONITOR_WAVE_SEP_OUTER if monitor_wave_gate else MONITOR_LOG_SEPARATOR
        print(_sep_top)
        print(
            f"  {tag} strike_spot init target={sk} {spot_log_key}={sp} "
            f"provider={strike_spot_feed.strike_provider} source={strike_source}",
        )

        # If we had to use Binance/Bybit kline (not UI Price to Beat), keep
        # polling Polymarket until openPrice appears and correct the strike.
        if strike_source != "polymarket" and str(
            strike_spot_feed.strike_provider or ""
        ).lower().strip() in ("polymarket", ""):

            async def _upgrade_strike_from_polymarket() -> None:
                nonlocal strike, strike_source
                from polybot5m.data.polymarket_strike import fetch_price_to_beat_from_crypto_price_api

                prev_source = strike_source
                try:
                    pm = await fetch_price_to_beat_from_crypto_price_api(
                        symbol=str(strike_spot_feed.symbol or ""),
                        epoch_unix=int(strike_spot_feed.epoch_start_unix),
                        interval_secs=int(strike_spot_feed.interval_secs or 300),
                        slug=str(strike_spot_feed.market_slug or ""),
                        retries=60,
                        retry_delay_s=0.5,
                        wait_after_epoch_s=0.0,
                        max_wait_after_epoch_s=45.0,
                    )
                except Exception as e:
                    log.warning("%s strike upgrade failed: %s", tag, e)
                    return
                if pm is None or pm <= 0:
                    return
                if abs(float(pm) - float(strike or 0.0)) > 1e-9 or prev_source != "polymarket":
                    old = strike
                    strike = float(pm)
                    strike_source = "polymarket"
                    print(
                        f"  {tag} strike_spot upgraded target="
                        f"{_fmt_strike_spot_price(old)}→{_fmt_strike_spot_price(strike)} "
                        f"source=polymarket (was {prev_source})",
                    )

            strike_refresh_task = asyncio.create_task(
                _upgrade_strike_from_polymarket(),
                name=f"strike-upgrade-{tag}",
            )

    _bal_poll_cfg = float(balance_poll_interval_s) if balance_poll_interval_s is not None else 0.0
    balance_poll_iv = max(0.05, _bal_poll_cfg) if _bal_poll_cfg > 0 else 0.0
    show_rem_inventory = bool(
        paper_account is not None
        or (clob_client is not None and balance_poll_iv > 0)
        or rem_yes > 0
        or rem_no > 0
        or risk2_enabled
        or sell2_enabled
    )
    last_balance_poll_mono = 0.0

    _balance_log_once = True

    async def _refresh_rem_balances() -> tuple[float, float]:
        nonlocal rem_yes, rem_no, _balance_log_once
        prev_yes, prev_no = rem_yes, rem_no
        if paper_account is not None:
            paper_account.advance_monitor_tick(poll_interval_s=poll_interval_s)
            paper_account.settle_pending()
            ry, rn = paper_account.balances()
            rem_yes, rem_no = float(ry), float(rn)
        elif clob_client is not None:
            bal = await clob_client.fetch_conditional_outcome_balances_shares(
                yes_token_id,
                no_token_id,
                min_poll_s=balance_poll_iv,
                sync=False,
                condition_id=condition_id,
                log_tag=tag.strip() if _balance_log_once else "",
                rpc_url=balance_rpc_url or None,
                wallet_address=balance_wallet_address or None,
            )
            _balance_log_once = False
            if bal is not None:
                rem_yes, rem_no = float(bal[0]), float(bal[1])
        rem_state["yes"] = rem_yes
        rem_state["no"] = rem_no
        return prev_yes, prev_no

    if show_rem_inventory:
        await _refresh_rem_balances()
        last_balance_poll_mono = time.monotonic()

    rest_timeout_s = max(0.5, float(rest_book_timeout_s or 3.0))
    bal_refresh_timeout_s = max(0.5, float(balance_refresh_timeout_s or 3.0))
    bal_force_min_s = max(0.0, float(balance_force_refresh_min_s or 1.0))
    last_force_balance_mono = 0.0
    _balance_timeout_logged = False
    btc_last_tick: dict[str, Any] | None = None


    try:
        async with clob_monitor_session(
            clob_ws_url=clob_ws_url,
            yes_token_id=yes_token_id,
            no_token_id=no_token_id,
            condition_id=condition_id,
            user_ws_auth=user_auth,
            user_ws_enabled=monitor_user_ws_enabled,
            trading_process_path=trading_process_path,
            trading_journal=trading_journal,
            tag=tag,
            remaining_s_fn=lambda: max(0.0, (epoch_end - _utc_now()).total_seconds()),
            on_user_trade=None,
        ) as monitor_bundle:
            book_store = monitor_bundle.book_store
            user_store = monitor_bundle.user_store
            async with aiohttp.ClientSession() as rest_session:
                while _utc_now() < epoch_end:
                    remaining_s = max(0.0, (epoch_end - _utc_now()).total_seconds())
                    now_mono = time.monotonic()
                    loop_prev_yes, loop_prev_no = rem_yes, rem_no

                    if not await poll_books_into_store(
                        rest_session,
                        book_store,
                        yes_token_id,
                        no_token_id,
                        base_url=clob_base_url,
                        timeout_s=rest_timeout_s,
                    ):
                        await asyncio.sleep(poll_interval_s)
                        continue

                    book_yes = book_store.book_as_executor_view(yes_token_id)
                    book_no = book_store.book_as_executor_view(no_token_id)

                    best_bid_yes = _best_bid_from_book(book_yes)
                    best_bid_no = _best_bid_from_book(book_no)
                    best_ask_yes = _best_ask_from_book(book_yes)
                    best_ask_no = _best_ask_from_book(book_no)
                    book_state["best_bid_yes"] = best_bid_yes
                    book_state["best_bid_no"] = best_bid_no
                    book_state["best_ask_yes"] = best_ask_yes
                    book_state["best_ask_no"] = best_ask_no
                    min_yes_best_ask = _record_min_best_ask(min_yes_best_ask, best_ask_yes)
                    min_no_best_ask = _record_min_best_ask(min_no_best_ask, best_ask_no)
                    depth_metrics = pair_depth_metrics_for_monitor(book_yes, book_no, top_n=5)

                    spot_this_raw: float | None = None
                    if strike_spot_feed is not None and product_id is not None:
                        spot_this_raw = price_store.get(product_id)
        
                    tick_strike = float(strike) if strike and strike > 0 else None
                    tick_spot = _calibrated_spot_for_strike_compare(
                        spot_this_raw,
                        spot_log_key=spot_log_key,
                        spot_difference_delta_usd=spot_delta,
                    )
                    sms_value_tick = spot_minus_strike_usd(
                        tick_strike,
                        tick_spot,
                        interval_secs=sms_interval_secs,
                    )
                    sym_for_sms = monitor_wave_gate_symbol(monitor_gate_symbol) or (
                        str(strike_spot_feed.symbol).lower().strip() if strike_spot_feed else ""
                    )
                    epoch_avg_value = sms_epoch_avg.record(sms_value_tick)
                    avg_suffix = format_average_spot_minus_for_log(sym_for_sms, epoch_avg_value)
                    diff_rate_value: float | None = None
                    diff_rate_suffix = ""
                    if sms_diff_rate is not None:
                        diff_rate_value = sms_diff_rate.record(now_mono, sms_value_tick)
                        diff_rate_suffix = format_difference_rate_for_log(
                            sym_for_sms,
                            diff_rate_value,
                        )

                    if monitor_wave_gate_symbol(monitor_gate_symbol) == "btc" and sms_value_tick is not None:
                        min_sms, max_sms = sms_epoch_extrema.record(sms_value_tick)
                        if btc_monitor is not None:
                            btc_monitor.update_btc_strategy_context(
                                spot_minus_strike_btc=sms_value_tick,
                                averge_spot_minus_btc=epoch_avg_value,
                                difference_rate_btc=diff_rate_value,
                                best_bid_yes=best_bid_yes,
                                best_bid_no=best_bid_no,
                                best_ask_yes=best_ask_yes,
                                best_ask_no=best_ask_no,
                            )
                        btc_last_tick = {
                            "spot_minus_strike_btc": sms_value_tick,
                            "averge_spot_minus_btc": epoch_avg_value,
                            "difference_rate_btc": diff_rate_value,
                            "max_spot_minus_strike_btc": max_sms,
                            "min_spot_minus_strike_btc": min_sms,
                            "cl_btc_minus_twap_60s": compute_chainlink_minus_twap(
                                chainlink_spot_store,
                                symbol=monitor_gate_symbol,
                                twap=tick_spot,
                                spot_log_key=spot_log_key,
                            ),
                            "min_yes_best_ask": min_yes_best_ask,
                            "min_no_best_ask": min_no_best_ask,
                            "strike": tick_strike,
                            "spot": tick_spot,
                            "t_minus_s": remaining_s,
                            "btc_yes_best_ask": best_ask_yes,
                            "btc_yes_best_bid": best_bid_yes,
                            "btc_no_best_ask": best_ask_no,
                            "btc_no_best_bid": best_bid_no,
                        }
                        if (
                            slug_early_prediction_enabled
                            and trading_journal is not None
                            and btc_monitor is not None
                            and not btc_monitor.early_prediction_logged
                            and btc_monitor.prev_slug_last_tick is not None
                            and in_early_prediction_window(
                                remaining_s,
                                t_minus_min=slug_early_prediction_t_minus_min,
                                t_minus_max=slug_early_prediction_t_minus_max,
                                t_minus_late_min=slug_early_prediction_t_minus_late_min,
                                late_join_enabled=slug_early_prediction_late_join_enabled,
                            )
                        ):
                            phase = (
                                "t120"
                                if slug_early_prediction_t_minus_min
                                <= remaining_s
                                <= slug_early_prediction_t_minus_max
                                else "late_join"
                            )
                            trading_journal.log_btc_slug_early_prediction(
                                prev_tick=btc_monitor.prev_slug_last_tick,
                                early_tick=btc_last_tick,
                                prediction_phase=phase,
                            )
                            btc_monitor.mark_early_prediction_logged()
        
                    ir = float(depth_metrics["influence_rate"])
                    yir = float(depth_metrics["yes_influence_rate"])
                    nir = float(depth_metrics["no_influence_rate"])
                    tp_line_for_stdout: str | None = None
                    if not _tp_trades_only and trading_process_path is not None:
                        _inf_row: dict[str, Any] = {
                            "event": "INFLUENCE_TICK",
                            "ts_utc": utc_iso_z(),
                            "tag": tag,
                            "t_minus_s": remaining_s,
                            **depth_metrics,
                        }
                        if monitor_wave_gate_symbol(monitor_gate_symbol) == "btc":
                            mx, mn = sms_epoch_extrema.maximum(), sms_epoch_extrema.minimum()
                            if mx is not None:
                                _inf_row["max_spot_minus_strike_btc"] = round(float(mx), 4)
                            if mn is not None:
                                _inf_row["min_spot_minus_strike_btc"] = round(float(mn), 4)
                        append_trading_jsonl(trading_process_path, _inf_row)
                        now_tp = time.monotonic()
                        if trading_process_log_interval_s <= 0 or (
                            now_tp - last_tp_mono >= trading_process_log_interval_s
                        ):
                            last_tp_mono = now_tp
                            _tick_row: dict[str, Any] = {
                                "event": "MONITOR_TICK",
                                "ts_utc": utc_iso_z(),
                                "tag": tag,
                                "bid_yes": best_bid_yes,
                                "bid_no": best_bid_no,
                                "sum_bids": best_bid_yes + best_bid_no,
                                "t_minus_s": remaining_s,
                                "rem_yes": rem_yes,
                                "rem_no": rem_no,
                                "strike": tick_strike,
                                "spot": tick_spot,
                                "spot_minus_strike": spot_minus_strike_usd(
                                    tick_strike,
                                    tick_spot,
                                    interval_secs=sms_interval_secs,
                                ),
                                **depth_metrics,
                            }
                            if _exchange_spot_applies_delta(spot_log_key) and spot_delta:
                                _tick_row[f"spot_raw_{spot_log_key.replace('_spot', '')}"] = spot_this_raw
                            if monitor_wave_gate_symbol(monitor_gate_symbol) == "btc":
                                mx, mn = sms_epoch_extrema.maximum(), sms_epoch_extrema.minimum()
                                if mx is not None:
                                    _tick_row["max_spot_minus_strike_btc"] = round(float(mx), 4)
                                if mn is not None:
                                    _tick_row["min_spot_minus_strike_btc"] = round(float(mn), 4)
                            append_trading_jsonl(trading_process_path, _tick_row)
                            if trading_process_log_stdout and not monitor_wave_gate:
                                sms = format_spot_minus_strike_for_log(
                                    tick_strike,
                                    tick_spot,
                                    interval_secs=sms_interval_secs,
                                )
                                tp_line_for_stdout = (
                                    f"  {tag} [TRADING_PROCESS] t={remaining_s:.1f}s YES={best_bid_yes:.4f} "
                                    f"NO={best_bid_no:.4f} sum={best_bid_yes + best_bid_no:.4f} "
                                    f"inf={ir:.4f} yes_ir={yir:.4f} no_ir={nir:.4f}{sms}"
                                )
    
                    rem_suffix = _rem_inventory_suffix(
                        rem_yes,
                        rem_no,
                        show_inventory=show_rem_inventory,
                    )
                    if paper_account is not None and paper_account._session.pending_count() > 0:
                        rem_suffix += f" paper_pending={paper_account._session.pending_count()}"
                    # Wave MARKET_TICK always prints rem_* (0.0000 when not polling wallet).
                    rem_tick_sym_suffix = _rem_inventory_market_tick_suffix(
                        monitor_wave_gate_symbol(monitor_gate_symbol) or monitor_gate_symbol,
                        rem_yes,
                        rem_no,
                        show_inventory=True if monitor_wave_gate else show_rem_inventory,
                    )
        
                    in_verbose = (
                        monitor_verbose_seconds_before_end > 0
                        and 0 < remaining_s <= monitor_verbose_seconds_before_end
                    )
        
                    if monitor_wave_gate and monitor_gate_symbol:
                        strike_line: str | None = None
                        influence_value: float | None = None
                        if strike_spot_feed is not None and product_id is not None and log_strike_spot_interval_s > 0:
                            spot_cur = price_store.get(product_id)
                            spot_cur_cal = _calibrated_spot_for_strike_compare(
                                spot_cur,
                                spot_log_key=spot_log_key,
                                spot_difference_delta_usd=spot_delta,
                            )
                            ts = _fmt_strike_spot_price(float(strike)) if strike and strike > 0 else "—"
                            if spot_cur and spot_cur > 0:
                                if _exchange_spot_applies_delta(spot_log_key) and spot_delta:
                                    ss = (
                                        f"{_fmt_strike_spot_price(spot_cur)}→{_fmt_strike_spot_price(spot_cur_cal)}"
                                        if spot_cur_cal is not None
                                        else f"{_fmt_strike_spot_price(spot_cur)}→—"
                                    )
                                else:
                                    ss = _fmt_strike_spot_price(spot_cur)
                            else:
                                ss = "—"
                            sms_value = spot_minus_strike_usd(
                                strike if strike and strike > 0 else None,
                                spot_cur_cal,
                                interval_secs=sms_interval_secs,
                            )
                            sms = "—" if sms_value is None else f"{float(sms_value):.6f}"
                            strike_line = (
                                f"{tag} [STRIKE_SPOT] target={ts} {spot_log_key}={ss} "
                                f"spot_minus_strike_{monitor_wave_gate_symbol(monitor_gate_symbol)}={sms}{avg_suffix}{diff_rate_suffix}"
                            )
                        chainlink_line: str | None = None
                        if chainlink_spot_log_enabled and strike_line:
                            chainlink_line = format_chainlink_spot_line(
                                monitor_gate_symbol,
                                chainlink_spot_store,
                                twap=spot_cur if spot_cur and spot_cur > 0 else None,
                                spot_log_key=spot_log_key,
                                min_yes_best_ask=min_yes_best_ask,
                                min_no_best_ask=min_no_best_ask,
                            )
                        coinbase_line: str | None = None
                        if coinbase_spot_log_enabled and strike_line:
                            coinbase_line, _cb_px = format_coinbase_spot_line(
                                monitor_gate_symbol,
                                coinbase_spot_store,
                                twap=spot_cur if spot_cur and spot_cur > 0 else None,
                                spot_log_key=spot_log_key,
                                previous_cb_btc=prev_cb_btc,
                            )
                        influence_value = ir
        
                        market_line = ""
                        book_px = _format_yes_no_book_prices(
                            best_ask_yes, best_bid_yes, best_ask_no, best_bid_no
                        )
                        if in_verbose:
                            market_line = f"  {tag} [MARKET_TICK] {book_px}{rem_tick_sym_suffix}"
                        elif now_mono - last_market_log >= market_log_interval_s:
                            market_line = f"  {tag} [MARKET_TICK] {book_px}{rem_tick_sym_suffix}"
                            last_market_log = now_mono
                        elif rem_suffix:
                            market_line = (
                                f"  {tag} [REM]{rem_suffix} ⏰t_minus={remaining_s:.2f}s"
                            )
        
                        btc_rate: float | None = None
                        max_sms: float | None = None
                        min_sms: float | None = None
                        if monitor_wave_gate_symbol(monitor_gate_symbol) == "btc" and btc_last_tick is not None:
                            max_sms = btc_last_tick.get("max_spot_minus_strike_btc")
                            min_sms = btc_last_tick.get("min_spot_minus_strike_btc")
                            btc_rate = averge_spot_minus_btc_rate(
                                btc_last_tick.get("spot_minus_strike_btc"),
                                btc_last_tick.get("averge_spot_minus_btc"),
                            )
                        await monitor_wave_gate.submit_wave(
                            monitor_gate_symbol,
                            MonitorWavePart(
                                symbol=monitor_gate_symbol,
                                t_minus_s=remaining_s,
                                averge_spot_minus_btc_rate=btc_rate,
                                max_spot_minus_strike_btc=max_sms,
                                min_spot_minus_strike_btc=min_sms,
                                strike_spot_line=strike_line,
                                chainlink_spot_line=chainlink_line,
                                coinbase_spot_line=coinbase_line,
                                influence_value=influence_value,
                                status_line=None,
                                market_line=market_line,
                                monitoring=monitoring_label,
                            ),
                        )
                    else:
                        tick_lines: list[str] = [MONITOR_LOG_SEPARATOR]
                        if strike_spot_feed is not None and product_id is not None and log_strike_spot_interval_s > 0:
                            tick_mono = time.monotonic()
                            if tick_mono - last_strike_spot_log >= log_strike_spot_interval_s:
                                spot_cur = price_store.get(product_id)
                                spot_cur_cal = _calibrated_spot_for_strike_compare(
                                    spot_cur,
                                    spot_log_key=spot_log_key,
                                    spot_difference_delta_usd=spot_delta,
                                )
                                ts = _fmt_strike_spot_price(float(strike)) if strike and strike > 0 else "—"
                                if spot_cur and spot_cur > 0:
                                    if _exchange_spot_applies_delta(spot_log_key) and spot_delta:
                                        ss = (
                                            f"{_fmt_strike_spot_price(spot_cur)}→{_fmt_strike_spot_price(spot_cur_cal)}"
                                            if spot_cur_cal is not None
                                            else f"{_fmt_strike_spot_price(spot_cur)}→—"
                                        )
                                    else:
                                        ss = _fmt_strike_spot_price(spot_cur)
                                else:
                                    ss = "—"
                                sms = format_spot_minus_strike_for_log(
                                    strike if strike and strike > 0 else None,
                                    spot_cur_cal,
                                    interval_secs=sms_interval_secs,
                                )
                                tick_lines.append(
                                    f"  {tag} [STRIKE_SPOT] target={ts} {spot_log_key}={ss}{sms}{avg_suffix}{diff_rate_suffix}",
                                )
                                if chainlink_spot_log_enabled:
                                    cl_sym = monitor_gate_symbol or (
                                        strike_spot_feed.symbol if strike_spot_feed else tag
                                    )
                                    cl_line = format_chainlink_spot_line(
                                        monitor_gate_symbol or cl_sym,
                                        chainlink_spot_store,
                                        twap=spot_cur if spot_cur and spot_cur > 0 else None,
                                        spot_log_key=spot_log_key,
                                        min_yes_best_ask=min_yes_best_ask,
                                        min_no_best_ask=min_no_best_ask,
                                    )
                                    if cl_line:
                                        tick_lines.append(f"  {cl_line}")
                                if coinbase_spot_log_enabled:
                                    cb_sym = monitor_gate_symbol or (
                                        strike_spot_feed.symbol if strike_spot_feed else tag
                                    )
                                    cb_line, _cb_px = format_coinbase_spot_line(
                                        monitor_gate_symbol or cb_sym,
                                        coinbase_spot_store,
                                        twap=spot_cur if spot_cur and spot_cur > 0 else None,
                                        spot_log_key=spot_log_key,
                                        previous_cb_btc=prev_cb_btc,
                                    )
                                    if cb_line:
                                        tick_lines.append(f"  {cb_line}")
                                last_strike_spot_log = tick_mono
        
                        tick_lines.append(
                            f"  {tag} [INFLUENCE] ⏰t={remaining_s:.2f}s inf={ir:.6f} yes_ir={yir:.6f} no_ir={nir:.6f}",
                        )
                        if tp_line_for_stdout:
                            tick_lines.append(tp_line_for_stdout)
                        if in_verbose:
                            tick_extra = ""
                            if strike_spot_feed is not None and product_id is not None:
                                ts = _fmt_strike_spot_price(float(strike)) if strike and strike > 0 else "—"
                                sp_used = _fmt_strike_spot_price(tick_spot) if tick_spot is not None else "—"
                                tick_extra = f" strike={ts} spot={sp_used}"
                                if (
                                    _exchange_spot_applies_delta(spot_log_key)
                                    and spot_delta
                                    and spot_this_raw is not None
                                    and spot_this_raw > 0
                                ):
                                    tick_extra += (
                                        f" {spot_log_key.replace('_spot', '')}_raw="
                                        f"{_fmt_strike_spot_price(spot_this_raw)}"
                                    )
                                tick_extra += format_spot_minus_strike_for_log(
                                    tick_strike,
                                    tick_spot,
                                    interval_secs=sms_interval_secs,
                                )
                            book_px = _format_yes_no_book_prices(
                                best_ask_yes, best_bid_yes, best_ask_no, best_bid_no
                            )
                            tick_lines.append(
                                f"  {tag} [MARKET_TICK] {book_px} ⏰t_minus={remaining_s:.2f}s{tick_extra}"
                                f"{rem_suffix}",
                            )
                        elif now_mono - last_market_log >= market_log_interval_s:
                            sms_m = format_spot_minus_strike_for_log(
                                tick_strike,
                                tick_spot,
                                interval_secs=sms_interval_secs,
                            )
                            book_px = _format_yes_no_book_prices(
                                best_ask_yes, best_bid_yes, best_ask_no, best_bid_no
                            )
                            tick_lines.append(
                                f"  {tag} [MARKET] {book_px} ⏰t_minus={remaining_s:.1f}s{rem_suffix}{sms_m}",
                            )
                            last_market_log = now_mono
                        elif rem_suffix:
                            tick_lines.append(
                                f"  {tag} [REM]{rem_suffix} ⏰t_minus={remaining_s:.2f}s",
                            )
                        for ln in tick_lines:
                            print(ln)
    
                    if show_rem_inventory:
                        force_bal = False
                        if user_store is not None and user_store.consume_balance_refresh():
                            if (now_mono - last_force_balance_mono) >= bal_force_min_s:
                                force_bal = True
                                last_force_balance_mono = now_mono
                        if force_bal or (
                            balance_poll_iv > 0
                            and now_mono - last_balance_poll_mono >= balance_poll_iv
                        ):
                            try:
                                await asyncio.wait_for(
                                    _refresh_rem_balances(),
                                    timeout=bal_refresh_timeout_s,
                                )
                            except asyncio.TimeoutError:
                                if not _balance_timeout_logged:
                                    _balance_timeout_logged = True
                                    print(
                                        f"  {tag} [BALANCE] refresh timed out after "
                                        f"{bal_refresh_timeout_s:g}s (using last rem_*)",
                                        flush=True,
                                    )
                            last_balance_poll_mono = now_mono

                    if paper_account is not None:
                        paper_account.advance_monitor_tick(poll_interval_s=poll_interval_s)
                        paper_account.settle_pending()
                        ry, rn = paper_account.balances()
                        rem_yes, rem_no = float(ry), float(rn)
                        rem_state["yes"] = rem_yes
                        rem_state["no"] = rem_no

                    cl_twap_f: float | None = None
                    if btc_last_tick is not None:
                        cl_raw = btc_last_tick.get("cl_btc_minus_twap_60s")
                        cl_twap_f = float(cl_raw) if cl_raw is not None else None
                    elif strike_spot_feed is not None:
                        cl_raw = compute_chainlink_minus_twap(
                            chainlink_spot_store,
                            symbol=monitor_gate_symbol,
                            twap=tick_spot,
                            spot_log_key=spot_log_key,
                        )
                        cl_twap_f = float(cl_raw) if cl_raw is not None else None

                    cb_px_tick = _coinbase_spot_price(
                        monitor_gate_symbol, coinbase_spot_store
                    )
                    d_cb_btc_tick: float | None = None
                    if cb_px_tick is not None and prev_cb_btc is not None:
                        d_cb_btc_tick = float(cb_px_tick) - float(prev_cb_btc)

                    if risk3_tracker is not None:
                        risk3_tracker.on_monitor_tick_start()

                    if (
                        buy1_presign_store is not None
                        and risk2_tracker is not None
                        and clob_client is not None
                        and risk2_tracker.buy1_submitted
                        and risk2_tracker.buy1_outcome
                    ):
                        filled = risk2_tracker.detect_fill(
                            rem_yes=rem_yes,
                            rem_no=rem_no,
                        )
                        if filled is not None:
                            try:
                                await buy1_presign_store.refresh_sell_presigned(
                                    clob_client,
                                    outcome=risk2_tracker.buy1_outcome,
                                    shares=filled,
                                )
                            except Exception as e:
                                log.warning("%s presign sell refresh: %s", tag, e)

                    if buy2_tracker is not None:
                        await _process_buy2_tick(
                            tracker=buy2_tracker,
                            tag=tag,
                            symbol=monitor_wave_gate_symbol(monitor_gate_symbol) or buy2_symbol,
                            remaining_s=remaining_s,
                            best_bid_yes=best_bid_yes,
                            best_bid_no=best_bid_no,
                            best_ask_yes=best_ask_yes,
                            best_ask_no=best_ask_no,
                            yes_token_id=yes_token_id,
                            no_token_id=no_token_id,
                            clob_client=clob_client,
                            paper_account=paper_account,
                            dry_run=dry_run,
                            trading_process_path=trading_process_path,
                            market_slug=market_slug,
                        )

                    if buy3_tracker is not None:
                        await _process_buy3_tick(
                            tracker=buy3_tracker,
                            tag=tag,
                            symbol=monitor_wave_gate_symbol(monitor_gate_symbol) or buy3_symbol,
                            remaining_s=remaining_s,
                            best_bid_yes=best_bid_yes,
                            best_bid_no=best_bid_no,
                            best_ask_yes=best_ask_yes,
                            best_ask_no=best_ask_no,
                            yes_token_id=yes_token_id,
                            no_token_id=no_token_id,
                            clob_client=clob_client,
                            paper_account=paper_account,
                            dry_run=dry_run,
                            trading_process_path=trading_process_path,
                            market_slug=market_slug,
                            spot_minus_strike=sms_value_tick,
                            cl_btc_minus_twap_60s=cl_twap_f,
                            sell1_tracker=sell1_tracker,
                            sell2_tracker=sell2_tracker,
                            rem_yes=rem_yes,
                            rem_no=rem_no,
                        )

                    if sell2_tracker is not None:
                        sym = monitor_wave_gate_symbol(monitor_gate_symbol) or sell2_symbol
                        await _process_sell2_tick(
                            tracker=sell2_tracker,
                            tag=tag,
                            symbol=sym,
                            remaining_s=remaining_s,
                            best_bid_yes=best_bid_yes,
                            best_bid_no=best_bid_no,
                            best_ask_yes=best_ask_yes,
                            best_ask_no=best_ask_no,
                            yes_token_id=yes_token_id,
                            no_token_id=no_token_id,
                            clob_client=clob_client,
                            paper_account=paper_account,
                            dry_run=dry_run,
                            trading_process_path=trading_process_path,
                            market_slug=market_slug,
                            rem_yes=rem_yes,
                            rem_no=rem_no,
                        )

                    if sell1_tracker is not None:
                        sym = monitor_wave_gate_symbol(monitor_gate_symbol) or sell1_symbol
                        await _process_sell1_tick(
                            tracker=sell1_tracker,
                            tag=tag,
                            symbol=sym,
                            remaining_s=remaining_s,
                            best_bid_yes=best_bid_yes,
                            best_bid_no=best_bid_no,
                            best_ask_yes=best_ask_yes,
                            best_ask_no=best_ask_no,
                            yes_token_id=yes_token_id,
                            no_token_id=no_token_id,
                            clob_client=clob_client,
                            paper_account=paper_account,
                            dry_run=dry_run,
                            trading_process_path=trading_process_path,
                            market_slug=market_slug,
                            d_cb_btc=d_cb_btc_tick,
                        )

                    if buy1_tracker is not None:
                        sym = monitor_wave_gate_symbol(monitor_gate_symbol) or buy1_symbol
                        await _process_buy1_tick(
                            tracker=buy1_tracker,
                            tag=tag,
                            symbol=sym,
                            remaining_s=remaining_s,
                            best_bid_yes=best_bid_yes,
                            best_bid_no=best_bid_no,
                            best_ask_yes=best_ask_yes,
                            best_ask_no=best_ask_no,
                            yes_token_id=yes_token_id,
                            no_token_id=no_token_id,
                            clob_client=clob_client,
                            paper_account=paper_account,
                            dry_run=dry_run,
                            trading_process_path=trading_process_path,
                            spot_minus_strike=sms_value_tick,
                            cl_btc_minus_twap_60s=cl_twap_f,
                            market_slug=market_slug,
                            risk1_tracker=risk1_tracker,
                            risk2_tracker=risk2_tracker,
                            risk3_tracker=risk3_tracker,
                            rem_yes=rem_yes,
                            rem_no=rem_no,
                            buy1_presign_store=buy1_presign_store,
                        )

                    if risk2_tracker is not None:
                        sym = monitor_wave_gate_symbol(monitor_gate_symbol) or risk2_symbol
                        await _process_risk2_tick(
                            tracker=risk2_tracker,
                            tag=tag,
                            symbol=sym,
                            remaining_s=remaining_s,
                            best_bid_yes=best_bid_yes,
                            best_bid_no=best_bid_no,
                            best_ask_yes=best_ask_yes,
                            best_ask_no=best_ask_no,
                            yes_token_id=yes_token_id,
                            no_token_id=no_token_id,
                            clob_client=clob_client,
                            paper_account=paper_account,
                            dry_run=dry_run,
                            trading_process_path=trading_process_path,
                            market_slug=market_slug,
                            rem_yes=rem_yes,
                            rem_no=rem_no,
                            peer_risk1_tracker=risk1_tracker,
                            peer_risk3_tracker=risk3_tracker,
                            buy1_presign_store=buy1_presign_store,
                        )

                    if risk1_tracker is not None:
                        sym = monitor_wave_gate_symbol(monitor_gate_symbol) or risk1_symbol
                        await _process_risk1_tick(
                            tracker=risk1_tracker,
                            tag=tag,
                            symbol=sym,
                            remaining_s=remaining_s,
                            best_bid_yes=best_bid_yes,
                            best_bid_no=best_bid_no,
                            best_ask_yes=best_ask_yes,
                            best_ask_no=best_ask_no,
                            yes_token_id=yes_token_id,
                            no_token_id=no_token_id,
                            clob_client=clob_client,
                            paper_account=paper_account,
                            dry_run=dry_run,
                            trading_process_path=trading_process_path,
                            market_slug=market_slug,
                            d_cb_btc=d_cb_btc_tick,
                            peer_risk2_tracker=risk2_tracker,
                            peer_risk3_tracker=risk3_tracker,
                            buy1_presign_store=buy1_presign_store,
                        )

                    if risk3_tracker is not None:
                        sym = monitor_wave_gate_symbol(monitor_gate_symbol) or risk3_symbol
                        await _process_risk3_tick(
                            tracker=risk3_tracker,
                            tag=tag,
                            symbol=sym,
                            remaining_s=remaining_s,
                            best_bid_yes=best_bid_yes,
                            best_bid_no=best_bid_no,
                            best_ask_yes=best_ask_yes,
                            best_ask_no=best_ask_no,
                            yes_token_id=yes_token_id,
                            no_token_id=no_token_id,
                            clob_client=clob_client,
                            paper_account=paper_account,
                            dry_run=dry_run,
                            trading_process_path=trading_process_path,
                            market_slug=market_slug,
                            d_cb_btc=d_cb_btc_tick,
                            cl_btc_minus_twap_60s=cl_twap_f,
                            peer_risk1_tracker=risk1_tracker,
                            peer_risk2_tracker=risk2_tracker,
                            buy1_presign_store=buy1_presign_store,
                        )

                    cb_end = cb_px_tick if cb_px_tick is not None else _coinbase_spot_price(
                        monitor_gate_symbol, coinbase_spot_store
                    )
                    if cb_end is not None:
                        prev_cb_btc = cb_end

                    await asyncio.sleep(poll_interval_s)
    finally:
        if stop_oracle is not None:
            stop_oracle.set()
        if strike_refresh_task is not None and not strike_refresh_task.done():
            strike_refresh_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await strike_refresh_task
        if oracle_task is not None:
            try:
                await asyncio.wait_for(oracle_task, timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                oracle_task.cancel()

    print(f"  {tag} [MONITOR_END] epoch end reached")
    if (
        monitor_wave_gate_symbol(monitor_gate_symbol) == "btc"
        and trading_journal is not None
        and btc_last_tick is not None
    ):
        trading_journal.log_btc_slug_research_end(last_tick=btc_last_tick)
        if btc_monitor is not None:
            btc_monitor.set_prev_slug_last_tick(btc_last_tick)
    if trading_process_path is not None and not _tp_trades_only:
        append_trading_jsonl(
            trading_process_path,
            {"event": "MONITOR_END", "ts_utc": utc_iso_z(), "tag": tag},
        )
    out: dict[str, Any] = {}
    if buy2_tracker is not None:
        out.update(buy2_tracker.to_summary())
    if buy3_tracker is not None:
        out.update(buy3_tracker.to_summary())
    if risk1_tracker is not None:
        out.update(risk1_tracker.to_summary())
    if sell1_tracker is not None:
        out.update(sell1_tracker.to_summary())
    if risk2_tracker is not None:
        out.update(risk2_tracker.to_summary())
    if sell2_tracker is not None:
        out.update(sell2_tracker.to_summary())
    return out
