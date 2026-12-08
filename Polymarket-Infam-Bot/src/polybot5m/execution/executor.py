"""Monitor YES/NO CLOB books until epoch end (REST poll + fixed-interval evaluation)."""

from __future__ import annotations

import asyncio
import contextlib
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
    format_spot_minus_strike_for_log,
    format_t_minus_suffix,
    spot_minus_strike_usd,
    SpotMinusStrikeDifferenceRate,
    SpotMinusStrikeEpochAverage,
    utc_iso_z,
)

from polybot5m.data.chainlink_feed import run_chainlink_spot_loop
from polybot5m.data.orderbook_influence import pair_depth_metrics_for_monitor
from polybot5m.execution.exit_strategy import BtcMonitorCoordinator
from polybot5m.buy1_logic import Buy1Config, Buy1Tracker
from polybot5m.sell1_logic import Sell1Config, Sell1Tracker
from polybot5m.slug_predictor import in_early_prediction_window
from polybot5m.data.coinbase_feed import run_coinbase_ws
from polybot5m.data.strike_price import fetch_epoch_strike


def outcome_label(outcome: str) -> str:
    """YES/NO → Up/Down for stdout (matches USER_TRADE logs)."""
    o = str(outcome or "").upper().strip()
    return "Up" if o == "YES" else "Down" if o == "NO" else o

# Printed once per successful order-book poll so multi-market logs are easier to scan.
MONITOR_LOG_SEPARATOR = "-----------------------------------------------------------"
# Multi-market merged wave (see MonitorWavePrintGate).
MONITOR_WAVE_SEP_OUTER = "-" * 62
MONITOR_WAVE_SEP_INNER = "-" * 23
MONITOR_WAVE_SEP_CLOSE = "-" * 66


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

# Wave print order; only ``btc`` contributes STRIKE_SPOT + INFLUENCE lines.
CANONICAL_MONITOR_LOG_SYMBOL_ORDER = ("btc", "eth", "sol", "xrp")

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


def monitor_bundle_print_order(symbols_present: set[str]) -> tuple[str, ...]:
    s = {str(x).lower().strip() for x in symbols_present if x and str(x).strip()}
    ordered = tuple(sym for sym in CANONICAL_MONITOR_LOG_SYMBOL_ORDER if sym in s)
    rest = tuple(sorted(s.difference(ordered)))
    return ordered + rest


@dataclass
class MonitorWavePart:
    """One symbol’s contribution to a merged monitor stdout wave."""

    symbol: str = ""
    t_minus_s: float = 0.0
    averge_spot_minus_btc_rate: float | None = None
    max_spot_minus_strike_btc: float | None = None
    min_spot_minus_strike_btc: float | None = None
    strike_spot_line: str | None = None
    influence_value: float | None = None
    status_line: str | None = None
    market_line: str = ""


class MonitorWavePrintGate:
    """Collect one row per active symbol per poll; print a single merged block (btc oracle + all bids)."""

    def __init__(
        self,
        symbols_present: set[str],
        *,
        wave_collect_timeout_s: float = 3.0,
    ):
        self._wave_collect_timeout_s = max(0.1, float(wave_collect_timeout_s))
        self._order = monitor_bundle_print_order(symbols_present)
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

    async def submit_wave(self, sym: str, part: MonitorWavePart) -> None:
        sym = str(sym).lower().strip()
        q = self._queues.get(sym)
        if q is None:
            return
        await q.put(part)

    def _print_merged_wave(self, parts: dict[str, MonitorWavePart]) -> None:
        print(MONITOR_WAVE_SEP_OUTER)
        t0 = 0.0
        btc = parts.get("btc")
        if btc is not None:
            t0 = float(btc.t_minus_s)
        else:
            for s in self._order:
                p = parts.get(s)
                if p is not None:
                    t0 = float(p.t_minus_s)
                    break
        btc_part = parts.get("btc")
        if btc_part is not None and btc_part.averge_spot_minus_btc_rate is not None:
            print(
                format_btc_avg_rate_wave_header(
                    t0,
                    btc_part.averge_spot_minus_btc_rate,
                    max_spot_minus_strike_btc=btc_part.max_spot_minus_strike_btc,
                    min_spot_minus_strike_btc=btc_part.min_spot_minus_strike_btc,
                )
            )
        else:
            print(f"⏰t_minus={t0:.1f}s")
        for s in self._order:
            p = parts.get(s)
            if p is not None and p.strike_spot_line:
                print(p.strike_spot_line)
        inf_chunks: list[str] = []
        for s in self._order:
            p = parts.get(s)
            if p is not None and p.influence_value is not None:
                inf_chunks.append(f"inf_{s}={float(p.influence_value):.6f}")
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
                            f"  [{s}/5m] [MARKET_TICK] — (no tick within "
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


def _chainlink_feed_id_for_symbol(feed_ids: dict[str, str], symbol: str) -> str | None:
    k = symbol.lower().strip()
    v = feed_ids.get(k)
    if v is None:
        return None
    s = str(v).strip()
    return s if s else None


def _calibrated_spot_for_strike_compare(
    raw: float | None,
    *,
    spot_log_key: str,
    coinbase_spot_difference_delta_usd: float,
) -> float | None:
    """Raw exchange spot → value used for spot_minus_strike and sell logic (Coinbase-only offset)."""
    if raw is None or raw <= 0:
        return None
    out = float(raw)
    if spot_log_key == "coinbase_spot":
        d = float(coinbase_spot_difference_delta_usd or 0.0)
        if d:
            out -= d
    if out <= 0:
        return None
    return out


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
        f"  {tag} [USER_TRADE] {outcome_label(str(row.get('outcome') or ''))} {row.get('side')} "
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


def _coinbase_delta_for_symbol(strike_spot_feed: StrikeSpotContext | None) -> float:
    """Resolve Coinbase USD delta using per-symbol config with global fallback."""
    if strike_spot_feed is None:
        return 0.0
    sym = str(strike_spot_feed.symbol or "").lower().strip()
    m = {
        "btc": float(getattr(strike_spot_feed, "coinbase_spot_difference_delta_usd_btc", 0.0) or 0.0),
        "eth": float(getattr(strike_spot_feed, "coinbase_spot_difference_delta_usd_eth", 0.0) or 0.0),
        "sol": float(getattr(strike_spot_feed, "coinbase_spot_difference_delta_usd_sol", 0.0) or 0.0),
        "xrp": float(getattr(strike_spot_feed, "coinbase_spot_difference_delta_usd_xrp", 0.0) or 0.0),
    }
    if sym in m:
        return m[sym]
    return float(getattr(strike_spot_feed, "coinbase_spot_difference_delta_usd", 0.0) or 0.0)


def _symbol_from_tag(tag: str) -> str:
    """Extract symbol from tag like ``[btc/5m]``."""
    raw = str(tag or "").strip()
    if raw.startswith("[") and "/" in raw:
        inner = raw.lstrip("[").split("]", 1)[0]
        return inner.split("/", 1)[0].lower().strip()
    return ""


async def _submit_buy_limit_order(
    *,
    token_id: str,
    price: float,
    shares: float,
    yes_token_id: str,
    no_token_id: str,
    clob_client: Any | None,
    paper_account: Any | None,
    dry_run: bool,
    book_bid: float | None = None,
    book_ask: float | None = None,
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
        return True, "dry_run"
    if clob_client is None:
        return False, None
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
    yes_token_id: str,
    no_token_id: str,
    clob_client: Any | None,
    paper_account: Any | None,
    dry_run: bool,
    book_bid: float | None = None,
    book_ask: float | None = None,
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
        return True, "dry_run"
    if clob_client is None:
        return False, None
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


async def _process_buy1_tick(
    *,
    tracker: Buy1Tracker,
    sell1_tracker: Sell1Tracker | None,
    tag: str,
    symbol: str,
    remaining_s: float,
    inf_btc: float,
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
    user_store: Any | None = None,
) -> None:
    if not tracker.active:
        return
    outcome = tracker.evaluate(
        t_minus_s=remaining_s,
        inf_btc=inf_btc,
        best_ask_yes=best_ask_yes,
        best_ask_no=best_ask_no,
    )
    if outcome is None:
        return

    token_id = yes_token_id if outcome == "YES" else no_token_id
    px = float(tracker.config.limit_price)
    sz = float(tracker.config.size_shares)
    side_ask = best_ask_yes if outcome == "YES" else best_ask_no
    print(
        f"  {tag} [BUY1_TRIGGER] outcome={outcome_label(outcome)} "
        f"inf_btc={inf_btc:.6f} best_ask={side_ask:.4f} "
        f"ask_range=[{tracker.config.min_best_ask:.2f},{tracker.config.max_best_ask:.2f}] "
        f"px={px:.4f} sz={sz:.4f} type=GTC"
        f"{format_t_minus_suffix(remaining_s)}",
    )
    if sell1_tracker is not None and sell1_tracker.active:
        sell1_tracker.register_buy1(outcome, order_id=None, size=sz)
    ok, order_id = await _submit_buy_limit_order(
        token_id=token_id,
        price=px,
        shares=sz,
        yes_token_id=yes_token_id,
        no_token_id=no_token_id,
        clob_client=clob_client,
        paper_account=paper_account,
        dry_run=dry_run,
        book_bid=best_bid_yes if outcome == "YES" else best_bid_no,
        book_ask=best_ask_yes if outcome == "YES" else best_ask_no,
    )
    oid_txt = f" order_id={order_id}" if order_id else ""
    print(
        f"  {tag} [BUY1] limit BUY {symbol} outcome={outcome_label(outcome)} "
        f"px={px:.4f} sz={sz:.4f} type=GTC ok={ok}{oid_txt}"
        f"{format_t_minus_suffix(remaining_s)}",
    )
    if ok:
        tracker.on_buy_submitted(outcome)
        if sell1_tracker is not None and sell1_tracker.active:
            immediate = bool(dry_run or paper_account is not None)
            recent = user_store.recent_trade_rows() if user_store is not None else None
            sell1_tracker.finalize_buy1(
                outcome,
                order_id=order_id,
                recent_trades=recent,
                immediate_fill=immediate,
                best_ask=side_ask,
            )
            if sell1_tracker.position_locked:
                tracker.lock_position()
                print(
                    f"  {tag} [SELL1_ARM] bought={outcome_label(outcome)} "
                    f"sz={sz:.4f} max_best_ask={side_ask:.4f}"
                    f"{format_t_minus_suffix(remaining_s)}",
                )
    elif sell1_tracker is not None and sell1_tracker.active:
        sell1_tracker.cancel_pending_buy1(outcome)
    if trading_process_path is not None:
        append_trading_jsonl(
            trading_process_path,
            enrich_strategy_row_t_minus(
                {
                    "event": "BUY1",
                    "tag": tag,
                    "symbol": symbol,
                    "outcome": outcome,
                    "inf_btc": float(inf_btc),
                    "best_ask": float(side_ask),
                    "px": px,
                    "sz": sz,
                    "order_type": "GTC",
                    "ok": ok,
                    "order_id": order_id,
                },
                remaining_s=remaining_s,
            ),
        )


async def _process_sell1_tick(
    *,
    sell1_tracker: Sell1Tracker,
    buy1_tracker: Buy1Tracker,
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
) -> None:
    if not sell1_tracker.active:
        return
    trigger = sell1_tracker.evaluate_tick(
        best_ask_yes=best_ask_yes,
        best_ask_no=best_ask_no,
    )
    if trigger is None:
        return

    outcome = str(trigger.bought_outcome).upper().strip()
    token_id = yes_token_id if outcome == "YES" else no_token_id
    px = float(trigger.sell_price)
    sz = float(trigger.size)
    print(
        f"  {tag} [SELL1_TRIGGER] bought={outcome_label(outcome)} "
        f"best_ask={trigger.best_ask:.4f} max_best_ask={trigger.max_best_ask:.4f} "
        f"drop_ticks={sell1_tracker.config.drop_ticks} "
        f"px={px:.4f} sz={sz:.4f} type=GTC"
        f"{format_t_minus_suffix(remaining_s)}",
    )
    ok, order_id = await _submit_sell_limit_order(
        token_id=token_id,
        price=px,
        shares=sz,
        yes_token_id=yes_token_id,
        no_token_id=no_token_id,
        clob_client=clob_client,
        paper_account=paper_account,
        dry_run=dry_run,
        book_bid=best_bid_yes if outcome == "YES" else best_bid_no,
        book_ask=best_ask_yes if outcome == "YES" else best_ask_no,
    )
    oid_txt = f" order_id={order_id}" if order_id else ""
    print(
        f"  {tag} [SELL1] limit SELL {symbol} outcome={outcome_label(outcome)} "
        f"px={px:.4f} sz={sz:.4f} type=GTC ok={ok}{oid_txt}"
        f"{format_t_minus_suffix(remaining_s)}",
    )
    if ok:
        sell1_tracker.mark_sell_submitted(order_id=order_id)
        # Paper/dry_run: no USER_TRADE WS — unlock Buy1 immediately after accepted sell.
        if dry_run or paper_account is not None:
            sell1_tracker.mark_sell_filled_immediate()
            buy1_tracker.unlock_position()
            print(
                f"  {tag} [SELL1_FILL] bought={outcome_label(outcome)} "
                f"unlocked Buy1 (paper/dry_run)"
                f"{format_t_minus_suffix(remaining_s)}",
            )
    if trading_process_path is not None:
        append_trading_jsonl(
            trading_process_path,
            enrich_strategy_row_t_minus(
                {
                    "event": "SELL1",
                    "tag": tag,
                    "symbol": symbol,
                    "outcome": outcome,
                    "best_ask": float(trigger.best_ask),
                    "max_best_ask": float(trigger.max_best_ask),
                    "px": px,
                    "sz": sz,
                    "order_type": "GTC",
                    "ok": ok,
                    "order_id": order_id,
                },
                remaining_s=remaining_s,
            ),
        )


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
    buy1_enabled: bool = False,
    buy1_t_minus_max_s: float = 290.0,
    buy1_t_minus_min_s: float = 15.0,
    buy1_consecutive_ticks: int = 4,
    buy1_yes_min_inf_btc: float = 0.6,
    buy1_no_max_inf_btc: float = -0.6,
    buy1_min_best_ask: float = 0.2,
    buy1_max_best_ask: float = 0.8,
    buy1_limit_price: float = 0.99,
    buy1_size_shares: float = 5.0,
    buy1_max_buys_per_slug: int = 1,
    sell1_enabled: bool = False,
    sell1_drop_ticks: int = 2,
    sell1_limit_price: float = 0.01,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    Poll YES/NO CLOB books via REST until `epoch_end` (UTC).
    Trading logic runs every ``poll_interval_s`` using the latest polled snapshot.
    """
    _tp_mode = str(trading_process_log_mode or "trades").strip().lower()
    if _tp_mode not in ("full", "trades"):
        _tp_mode = "trades"
    _tp_trades_only = _tp_mode == "trades"

    last_market_log = 0.0
    rem_yes = max(0.0, float(split_inventory_yes))
    rem_no = max(0.0, float(split_inventory_no))
    rem_state: dict[str, float] = {"yes": rem_yes, "no": rem_no}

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

    diff_rate_lookback = max(0.0, float(spot_minus_strike_difference_rate_lookback_s or 0.0))
    sms_diff_rate = (
        SpotMinusStrikeDifferenceRate(diff_rate_lookback) if diff_rate_lookback > 0 else None
    )
    sms_epoch_avg = SpotMinusStrikeEpochAverage()

    last_tp_mono = 0.0
    cb_spot_delta = _coinbase_delta_for_symbol(strike_spot_feed)

    stop_oracle: asyncio.Event | None = None
    oracle_task: asyncio.Task | None = None
    price_store: dict[str, float] = {}
    strike = 0.0
    product_id: str | None = None
    last_strike_spot_log = 0.0
    spot_log_key = "spot"
    need_oracle = strike_spot_feed is not None and (
        log_strike_spot_interval_s > 0 or run_strike_spot_oracle
    )
    if need_oracle:
        stop_oracle = asyncio.Event()
        product_id = f"{strike_spot_feed.symbol.upper()}-USD"
        sp_cfg = strike_spot_feed.spot_provider.lower().strip()
        fid = _chainlink_feed_id_for_symbol(
            dict(strike_spot_feed.chainlink_feed_ids),
            strike_spot_feed.symbol,
        )
        use_chainlink_spot = (
            sp_cfg == "chainlink"
            and bool(strike_spot_feed.chainlink_user_id)
            and bool(strike_spot_feed.chainlink_secret)
            and fid is not None
        )
        if use_chainlink_spot:
            spot_log_key = "chainlink_spot"
            oracle_task = asyncio.create_task(
                run_chainlink_spot_loop(
                    strike_spot_feed.symbol,
                    fid,
                    strike_spot_feed.chainlink_user_id,
                    strike_spot_feed.chainlink_secret,
                    product_id,
                    price_store,
                    stop_oracle,
                    strike_spot_feed.chainlink_spot_poll_interval_s,
                ),
            )
        else:
            if sp_cfg == "chainlink":
                print(
                    f"  {tag} spot: chainlink requested but missing user/secret or feed_id for "
                    f"{strike_spot_feed.symbol} — falling back to Coinbase WebSocket",
                )
            spot_log_key = "coinbase_spot"
            oracle_task = asyncio.create_task(
                run_coinbase_ws([product_id], price_store, stop_oracle, None),
            )
        for _ in range(50):
            if price_store.get(product_id):
                break
            await asyncio.sleep(0.1)
        strike = await fetch_epoch_strike(
            strike_spot_feed.symbol.lower(),
            strike_spot_feed.epoch_start_unix,
            price_store,
            strike_spot_feed.strike_provider,
            strike_spot_feed.interval_secs,
            strike_spot_feed.chainlink_user_id,
            strike_spot_feed.chainlink_secret,
            dict(strike_spot_feed.chainlink_feed_ids),
            market_slug=strike_spot_feed.market_slug or "",
        )
        spot0 = price_store.get(product_id)
        sk = _fmt_strike_spot_price(float(strike)) if strike and strike > 0 else "—"
        spot0_cal = _calibrated_spot_for_strike_compare(
            spot0,
            spot_log_key=spot_log_key,
            coinbase_spot_difference_delta_usd=cb_spot_delta,
        )
        if spot0 and spot0 > 0:
            if spot_log_key == "coinbase_spot" and cb_spot_delta:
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
            f"  {tag} strike_spot init target={sk} {spot_log_key}={sp} provider={strike_spot_feed.strike_provider}",
        )

    _bal_poll_cfg = float(balance_poll_interval_s) if balance_poll_interval_s is not None else 0.0
    balance_poll_iv = max(0.05, _bal_poll_cfg) if _bal_poll_cfg > 0 else 0.0
    show_rem_inventory = bool(
        paper_account is not None
        or (clob_client is not None and balance_poll_iv > 0)
        or rem_yes > 0
        or rem_no > 0
    )
    last_balance_poll_mono = 0.0

    _balance_log_once = True

    async def _refresh_rem_balances() -> None:
        nonlocal rem_yes, rem_no, _balance_log_once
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

    if show_rem_inventory:
        await _refresh_rem_balances()
        last_balance_poll_mono = time.monotonic()

    rest_timeout_s = max(0.5, float(rest_book_timeout_s or 3.0))
    bal_refresh_timeout_s = max(0.5, float(balance_refresh_timeout_s or 3.0))
    bal_force_min_s = max(0.0, float(balance_force_refresh_min_s or 1.0))
    last_force_balance_mono = 0.0
    _balance_timeout_logged = False
    btc_last_tick: dict[str, Any] | None = None
    symbol = (monitor_gate_symbol or _symbol_from_tag(tag)).lower().strip()
    buy1_tracker = Buy1Tracker(
        Buy1Config(
            enabled=bool(buy1_enabled) and symbol == "btc",
            t_minus_max_s=float(buy1_t_minus_max_s),
            t_minus_min_s=float(buy1_t_minus_min_s),
            consecutive_ticks=max(2, int(buy1_consecutive_ticks)),
            yes_min_inf_btc=float(buy1_yes_min_inf_btc),
            no_max_inf_btc=float(buy1_no_max_inf_btc),
            min_best_ask=float(buy1_min_best_ask),
            max_best_ask=float(buy1_max_best_ask),
            limit_price=float(buy1_limit_price),
            size_shares=float(buy1_size_shares),
            max_buys_per_slug=max(1, int(buy1_max_buys_per_slug)),
        )
    )
    sell1_tracker = Sell1Tracker(
        Sell1Config(
            enabled=bool(sell1_enabled) and bool(buy1_enabled) and symbol == "btc",
            drop_ticks=max(1, int(sell1_drop_ticks)),
            limit_price=float(sell1_limit_price),
        )
    )
    # Latest book asks for USER_TRADE fill arming (peak init).
    book_ask_state: dict[str, float] = {"yes": 0.0, "no": 0.0}

    async def _on_user_trade(row: dict[str, Any]) -> None:
        if not sell1_tracker.active:
            return
        rem = max(0.0, (epoch_end - _utc_now()).total_seconds())
        kind = sell1_tracker.on_user_trade(
            row,
            best_ask_yes=book_ask_state["yes"],
            best_ask_no=book_ask_state["no"],
        )
        if kind == "buy_fill":
            buy1_tracker.lock_position()
            w = sell1_tracker._watch
            peak = float(w.max_best_ask) if w is not None else 0.0
            sz = float(w.size) if w is not None else 0.0
            outcome = str(w.outcome) if w is not None else ""
            print(
                f"  {tag} [SELL1_ARM] bought={outcome_label(outcome)} "
                f"sz={sz:.4f} max_best_ask={peak:.4f}"
                f"{format_t_minus_suffix(rem)}",
            )
        elif kind == "sell_fill":
            buy1_tracker.unlock_position()
            print(
                f"  {tag} [SELL1_FILL] unlocked Buy1"
                f"{format_t_minus_suffix(rem)}",
            )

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
            on_user_trade=_on_user_trade if sell1_tracker.active else None,
        ) as monitor_bundle:
            book_store = monitor_bundle.book_store
            user_store = monitor_bundle.user_store
            async with aiohttp.ClientSession() as rest_session:
                while _utc_now() < epoch_end:
                    remaining_s = max(0.0, (epoch_end - _utc_now()).total_seconds())
                    now_mono = time.monotonic()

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
                    book_ask_state["yes"] = best_ask_yes
                    book_ask_state["no"] = best_ask_no
                    depth_metrics = pair_depth_metrics_for_monitor(book_yes, book_no, top_n=5)

                    spot_this_raw: float | None = None
                    if strike_spot_feed is not None and product_id is not None:
                        spot_this_raw = price_store.get(product_id)

                    tick_strike = float(strike) if strike and strike > 0 else None
                    tick_spot = _calibrated_spot_for_strike_compare(
                        spot_this_raw,
                        spot_log_key=spot_log_key,
                        coinbase_spot_difference_delta_usd=cb_spot_delta,
                    )
                    sms_value_tick = spot_minus_strike_usd(tick_strike, tick_spot)
                    sym_for_sms = monitor_gate_symbol or (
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

                    ir = float(depth_metrics["influence_rate"])
                    if sell1_tracker.active:
                        await _process_sell1_tick(
                            sell1_tracker=sell1_tracker,
                            buy1_tracker=buy1_tracker,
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
                        )
                    if buy1_tracker.active:
                        await _process_buy1_tick(
                            tracker=buy1_tracker,
                            sell1_tracker=sell1_tracker if sell1_tracker.active else None,
                            tag=tag,
                            symbol=symbol,
                            remaining_s=remaining_s,
                            inf_btc=ir,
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
                            user_store=user_store,
                        )

                    if monitor_gate_symbol == "btc" and sms_value_tick is not None:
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
                            max_sms, min_sms = btc_monitor.btc_wave_extrema()
                        else:
                            max_sms, min_sms = None, None
                        btc_last_tick = {
                            "spot_minus_strike_btc": sms_value_tick,
                            "averge_spot_minus_btc": epoch_avg_value,
                            "difference_rate_btc": diff_rate_value,
                            "max_spot_minus_strike_btc": max_sms,
                            "min_spot_minus_strike_btc": min_sms,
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
                        if btc_monitor is not None:
                            mx, mn = btc_monitor.btc_wave_extrema()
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
                                "spot_minus_strike": spot_minus_strike_usd(tick_strike, tick_spot),
                                **depth_metrics,
                            }
                            if spot_log_key == "coinbase_spot" and cb_spot_delta:
                                _tick_row["spot_raw_coinbase"] = spot_this_raw
                            if btc_monitor is not None:
                                mx, mn = btc_monitor.btc_wave_extrema()
                                if mx is not None:
                                    _tick_row["max_spot_minus_strike_btc"] = round(float(mx), 4)
                                if mn is not None:
                                    _tick_row["min_spot_minus_strike_btc"] = round(float(mn), 4)
                            append_trading_jsonl(trading_process_path, _tick_row)
                            if trading_process_log_stdout and not monitor_wave_gate:
                                sms = format_spot_minus_strike_for_log(tick_strike, tick_spot)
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
                    rem_tick_sym_suffix = _rem_inventory_market_tick_suffix(
                        monitor_gate_symbol,
                        rem_yes,
                        rem_no,
                        show_inventory=show_rem_inventory,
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
                                coinbase_spot_difference_delta_usd=cb_spot_delta,
                            )
                            ts = _fmt_strike_spot_price(float(strike)) if strike and strike > 0 else "—"
                            if spot_cur and spot_cur > 0:
                                if spot_log_key == "coinbase_spot" and cb_spot_delta:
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
                            )
                            sms = "—" if sms_value is None else f"{float(sms_value):.6f}"
                            strike_line = (
                                f"{tag} [STRIKE_SPOT] target={ts} {spot_log_key}={ss} "
                                f"spot_minus_strike_{monitor_gate_symbol}={sms}{avg_suffix}{diff_rate_suffix}"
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
                        if monitor_gate_symbol == "btc" and btc_last_tick is not None:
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
                                influence_value=influence_value,
                                status_line=None,
                                market_line=market_line,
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
                                    coinbase_spot_difference_delta_usd=cb_spot_delta,
                                )
                                ts = _fmt_strike_spot_price(float(strike)) if strike and strike > 0 else "—"
                                if spot_cur and spot_cur > 0:
                                    if spot_log_key == "coinbase_spot" and cb_spot_delta:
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
                                )
                                tick_lines.append(
                                    f"  {tag} [STRIKE_SPOT] target={ts} {spot_log_key}={ss}{sms}{avg_suffix}{diff_rate_suffix}",
                                )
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
                                    spot_log_key == "coinbase_spot"
                                    and cb_spot_delta
                                    and spot_this_raw is not None
                                    and spot_this_raw > 0
                                ):
                                    tick_extra += f" coinbase_raw={_fmt_strike_spot_price(spot_this_raw)}"
                                tick_extra += format_spot_minus_strike_for_log(tick_strike, tick_spot)
                            book_px = _format_yes_no_book_prices(
                                best_ask_yes, best_bid_yes, best_ask_no, best_bid_no
                            )
                            tick_lines.append(
                                f"  {tag} [MARKET_TICK] {book_px} ⏰t_minus={remaining_s:.2f}s{tick_extra}"
                                f"{rem_suffix}",
                            )
                        elif now_mono - last_market_log >= market_log_interval_s:
                            sms_m = format_spot_minus_strike_for_log(tick_strike, tick_spot)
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
                        if balance_poll_iv > 0 and (
                            force_bal or now_mono - last_balance_poll_mono >= balance_poll_iv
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

                    await asyncio.sleep(poll_interval_s)
    finally:
        if stop_oracle is not None:
            stop_oracle.set()
        if oracle_task is not None:
            try:
                await asyncio.wait_for(oracle_task, timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                oracle_task.cancel()

    print(f"  {tag} [MONITOR_END] epoch end reached")
    if (
        monitor_gate_symbol == "btc"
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
    if buy1_tracker.active or buy1_tracker.buys_fired > 0:
        out["buy1"] = buy1_tracker.to_summary()
    if sell1_tracker.active or sell1_tracker.sell1_count > 0:
        out["sell1"] = sell1_tracker.to_summary()
    return out
