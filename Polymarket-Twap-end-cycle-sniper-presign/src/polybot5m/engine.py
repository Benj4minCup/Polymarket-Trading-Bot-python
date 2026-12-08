"""Split -> monitor orderbook -> redeem."""

from __future__ import annotations

import asyncio
import enum
import json
import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiohttp

from polybot5m.config import MarketTarget, Settings, StrikeSpotContext
from polybot5m.constants import INTERVAL_SECONDS, PUSD_ADDRESS
from polybot5m.data.chainlink_spot_feed import asset_to_product_id, run_chainlink_spot_feeds
from polybot5m.data.coinbase_feed import run_coinbase_ws
from polybot5m.data.gamma import GammaClient
from polybot5m.data.models import resolve_outcome_token_ids
from polybot5m.data.orderbook_influence import pair_depth_metrics_for_monitor
from polybot5m.data.clob_rest import poll_books_into_store
from polybot5m.data.slug_builder import compute_epoch_slugs
from polybot5m.data.strike_price import fetch_epoch_strike
from polybot5m.data.chainlink_twap_feed import twap_window_seconds_for_interval
from polybot5m.execution.executor import (
    MonitorWavePrintGate,
    MonitorWavePart,
    _best_ask_from_book,
    _best_bid_from_book,
    _calibrated_spot_for_strike_compare,
    _exchange_spot_applies_delta,
    _fmt_strike_spot_price,
    _record_min_best_ask,
    _spot_delta_for_symbol,
    _start_spot_feed_task,
    clob_monitor_session,
    format_chainlink_spot_line,
    format_coinbase_spot_line,
    monitor_orderbook_until_epoch_end,
    monitor_wave_gate_key,
    resolve_clob_ws_auth,
    post_redeem_monitor_orderbooks,
)
from polybot5m.execution.deposit_wallet import resolve_deposit_wallet_address
from polybot5m.execution.exit_strategy import BtcMonitorCoordinator
from polybot5m.execution.paper_exchange import PaperSessionLedger, PaperV2Account
from polybot5m.execution.redeem_scheduler import RedeemJob, RedeemScheduler
from polybot5m.execution.split import (
    SplitBatchLeg,
    resolve_collateral_adapter,
    split_position,
    split_positions_batch,
)
from polybot5m.time_utils import format_utc_iso_z
from polybot5m.sleep_schedule import SleepCoordinator
from polybot5m.trading_process_log import (
    SpotMinusStrikeDifferenceRate,
    SpotMinusStrikeEpochAverage,
    SpotMinusStrikeEpochExtrema,
    TradingCycleJournal,
    TradingCycleKey,
    append_trading_jsonl,
    averge_spot_minus_btc_rate,
    format_average_spot_minus_for_log,
    format_difference_rate_for_log,
    load_last_btc_slug_last_tick_from_jsonl,
    resolve_trading_process_path,
    spot_minus_strike_usd,
    utc_iso_z,
)


@dataclass
class MarketSplitInfo:
    symbol: str
    epoch: str
    tag: str
    slug: str
    condition_id: str
    yes_token: str
    no_token: str
    adapter_address: str
    epoch_start: datetime


@dataclass
class CycleSplitOutcome:
    split_tx: str | None = None
    split_inv_yes: float = 0.0
    split_inv_no: float = 0.0
    error: str | None = None


class Phase(enum.Enum):
    IDLE = "IDLE"
    SPLIT = "SPLIT"
    MONITOR = "MONITOR"
    REDEEM = "REDEEM"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _tag(symbol: str, epoch: str) -> str:
    return f"[{symbol}/{epoch}]"


def _optional_positive_float(raw: Any) -> float | None:
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0.0 else None


def _strike_spot_context(
    settings: Settings,
    *,
    symbol: str,
    epoch: str,
    epoch_start_unix: int,
    market_slug: str = "",
) -> StrikeSpotContext:
    """Build StrikeSpotContext including Chainlink TWAP / RTDS settings."""
    pf = settings.price_feed
    cl = getattr(pf, "chainlink", None)
    interval_secs = INTERVAL_SECONDS.get(epoch, 300)
    user_id = str(getattr(cl, "streams_user_id", "") or "").strip()
    secret = str(getattr(cl, "streams_secret", "") or "").strip()
    # Aliases from Polymarket / Chainlink docs naming.
    user_id = user_id or (os.getenv("CHAINLINK_CLIENT_ID") or "").strip()
    secret = secret or (os.getenv("CHAINLINK_CLIENT_SECRET") or "").strip()
    candle_key = str(getattr(cl, "candlestick_api_key", "") or "").strip()
    candle_key = candle_key or (os.getenv("CHAINLINK_CANDLESTICK_API_KEY") or "").strip()
    twap_30 = dict(getattr(cl, "twap_30s_feed_ids", None) or {})
    twap_60 = dict(getattr(cl, "twap_60s_feed_ids", None) or {})
    return StrikeSpotContext(
        symbol=str(symbol).lower().strip(),
        epoch_start_unix=int(epoch_start_unix),
        interval_secs=int(interval_secs),
        strike_provider=pf.provider,
        market_slug=market_slug,
        spot_provider=pf.spot_provider,
        spot_difference_delta_usd=float(pf.spot_difference_delta_usd or 0.0),
        spot_difference_delta_usd_btc=float(
            getattr(pf, "spot_difference_delta_usd_btc", 0.0) or 0.0
        ),
        spot_difference_delta_usd_eth=float(
            getattr(pf, "spot_difference_delta_usd_eth", 0.0) or 0.0
        ),
        spot_difference_delta_usd_sol=float(
            getattr(pf, "spot_difference_delta_usd_sol", 0.0) or 0.0
        ),
        spot_difference_delta_usd_xrp=float(
            getattr(pf, "spot_difference_delta_usd_xrp", 0.0) or 0.0
        ),
        spot_difference_delta_usd_doge=float(
            getattr(pf, "spot_difference_delta_usd_doge", 0.0) or 0.0
        ),
        spot_difference_delta_usd_hype=float(
            getattr(pf, "spot_difference_delta_usd_hype", 0.0) or 0.0
        ),
        spot_difference_delta_usd_bnb=float(
            getattr(pf, "spot_difference_delta_usd_bnb", 0.0) or 0.0
        ),
        chainlink_user_id=user_id,
        chainlink_secret=secret,
        chainlink_candlestick_api_key=candle_key,
        chainlink_twap_30s_feed_ids=twap_30,
        chainlink_twap_60s_feed_ids=twap_60,
        chainlink_rest_url=str(getattr(cl, "rest_url", "") or "https://api.dataengine.chain.link"),
        chainlink_ws_url=str(getattr(cl, "ws_url", "") or "wss://ws.dataengine.chain.link"),
        chainlink_poll_interval_s=float(getattr(cl, "poll_interval_s", 1.0) or 1.0),
        chainlink_prefer_ws=bool(getattr(cl, "prefer_ws", True)),
        twap_failover_stale_s=float(getattr(cl, "failover_stale_s", 25.0) or 25.0),
        twap_window_seconds=twap_window_seconds_for_interval(int(interval_secs)),
    )


def _append_export(export_path: Path | None, record: dict[str, Any]) -> None:
    if export_path is None:
        return
    try:
        export_path.parent.mkdir(parents=True, exist_ok=True)
        rows: list[dict[str, Any]] = []
        if export_path.exists() and export_path.stat().st_size > 0:
            with open(export_path) as f:
                rows = json.load(f)
        rows.append(record)
        with open(export_path, "w") as f:
            json.dump(rows, f, indent=2)
    except Exception as e:
        print(f"  Export write error: {e}")


async def _run_btc_wave_monitor(
    settings: Settings,
    epoch: str,
    epoch_end: datetime,
    monitor_wave_gate: MonitorWavePrintGate,
    *,
    poll_interval_s: float,
    clob_ws_url: str | None = None,
    clob_client: Any | None = None,
    btc_monitor: BtcMonitorCoordinator | None = None,
    chainlink_spot_store: dict[str, float] | None = None,
    chainlink_spot_log_enabled: bool = False,
    coinbase_spot_store: dict[str, float] | None = None,
    coinbase_spot_log_enabled: bool = False,
) -> None:
    """Sidecar BTC monitor for merged wave logs when BTC is not in active symbols."""
    tag = _tag("btc", epoch)
    lm = settings.liquidity_maker
    exe = settings.execution
    user_auth = resolve_clob_ws_auth(
        api_key=exe.api_key,
        api_secret=exe.api_secret,
        api_passphrase=exe.api_passphrase,
        clob_client=clob_client,
    )
    monitor_user_ws = bool(getattr(lm, "monitor_user_ws_enabled", True))
    rest_timeout_s = max(0.5, float(getattr(lm, "monitor_rest_book_timeout_s", 3.0) or 3.0))
    diff_rate_lookback = max(
        0.0,
        float(getattr(lm, "spot_minus_strike_difference_rate_lookback_s", 0.0) or 0.0),
    )
    btc_sms_diff_rate = (
        SpotMinusStrikeDifferenceRate(diff_rate_lookback) if diff_rate_lookback > 0 else None
    )
    btc_sms_epoch_avg = SpotMinusStrikeEpochAverage()
    btc_sms_epoch_extrema = SpotMinusStrikeEpochExtrema()
    min_yes_best_ask: float | None = None
    min_no_best_ask: float | None = None
    prev_cb_btc: float | None = None
    stop_oracle: asyncio.Event | None = None
    oracle_task: asyncio.Task[Any] | None = None
    try:
        slugs = compute_epoch_slugs("btc", epoch)
        async with aiohttp.ClientSession() as session:
            gamma = GammaClient(settings.api.gamma_url, session)
            try:
                event = await gamma.fetch_event_by_slug(slugs.current_slug)
            except ValueError as e:
                print(f"  {tag} BTC wave monitor skipped: {e}")
                return
        asset_ids = event.all_asset_ids()
        if len(asset_ids) != 2:
            print(f"  {tag} BTC wave monitor skipped: invalid asset IDs")
            return
        yes_token_id, no_token_id = asset_ids[0], asset_ids[1]
        btc_condition_id = ""
        if event.markets:
            btc_condition_id = (event.markets[0].condition_id or "").strip()

        strike_spot_feed = _strike_spot_context(
            settings,
            symbol="btc",
            epoch=epoch,
            epoch_start_unix=int(slugs.current_start.timestamp()),
            market_slug=slugs.current_slug,
        )
        spot_delta = _spot_delta_for_symbol(strike_spot_feed)
        price_store: dict[str, float] = {}
        stop_oracle = asyncio.Event()
        product_id = "BTC-USD"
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
        strike = await fetch_epoch_strike(
            strike_spot_feed.symbol.lower(),
            strike_spot_feed.epoch_start_unix,
            price_store,
            strike_spot_feed.strike_provider,
            strike_spot_feed.interval_secs,
            market_slug=strike_spot_feed.market_slug or "",
        )

        async with clob_monitor_session(
            clob_ws_url=clob_ws_url,
            yes_token_id=yes_token_id,
            no_token_id=no_token_id,
            condition_id=btc_condition_id,
            user_ws_auth=user_auth,
            user_ws_enabled=monitor_user_ws and not settings.bot.paper_trading,
            tag=tag,
            remaining_s_fn=lambda: max(0.0, (epoch_end - _utc_now()).total_seconds()),
        ) as monitor_bundle:
            book_store = monitor_bundle.book_store
            async with aiohttp.ClientSession() as rest_session:
                while _utc_now() < epoch_end:
                        remaining_s = max(0.0, (epoch_end - _utc_now()).total_seconds())

                        if not await poll_books_into_store(
                            rest_session,
                            book_store,
                            yes_token_id,
                            no_token_id,
                            base_url=settings.api.clob_url,
                            timeout_s=rest_timeout_s,
                        ):
                            await asyncio.sleep(poll_interval_s)
                            continue

                        book_yes = book_store.book_as_executor_view(yes_token_id)
                        book_no = book_store.book_as_executor_view(no_token_id)
                        best_ask_yes = _best_ask_from_book(book_yes)
                        best_ask_no = _best_ask_from_book(book_no)
                        min_yes_best_ask = _record_min_best_ask(min_yes_best_ask, best_ask_yes)
                        min_no_best_ask = _record_min_best_ask(min_no_best_ask, best_ask_no)
                        depth_metrics = pair_depth_metrics_for_monitor(book_yes, book_no, top_n=5)
                        spot_this_raw = price_store.get(product_id)
                        tick_strike = float(strike) if strike and strike > 0 else None
                        tick_spot = _calibrated_spot_for_strike_compare(
                            spot_this_raw,
                            spot_log_key=spot_log_key,
                            spot_difference_delta_usd=spot_delta,
                        )
                        ts = _fmt_strike_spot_price(float(strike)) if strike and strike > 0 else "—"
                        if spot_this_raw and spot_this_raw > 0:
                            if _exchange_spot_applies_delta(spot_log_key) and spot_delta:
                                ss = (
                                    f"{_fmt_strike_spot_price(spot_this_raw)}→{_fmt_strike_spot_price(tick_spot)}"
                                    if tick_spot is not None
                                    else f"{_fmt_strike_spot_price(spot_this_raw)}→—"
                                )
                            else:
                                ss = _fmt_strike_spot_price(spot_this_raw)
                        else:
                            ss = "—"
                        sms_value_btc = spot_minus_strike_usd(
                            tick_strike,
                            tick_spot,
                            interval_secs=strike_spot_feed.interval_secs,
                        )
                        sms = "—"
                        if sms_value_btc is not None:
                            sms = f"{float(sms_value_btc):.6f}"
                        avg_suffix = format_average_spot_minus_for_log(
                            "btc",
                            btc_sms_epoch_avg.record(sms_value_btc),
                        )
                        diff_rate_suffix = ""
                        diff_rate_value: float | None = None
                        if btc_sms_diff_rate is not None:
                            diff_rate_value = btc_sms_diff_rate.record(
                                time.monotonic(), sms_value_btc
                            )
                            diff_rate_suffix = format_difference_rate_for_log("btc", diff_rate_value)
                        if btc_monitor is not None:
                            btc_monitor.update_btc_strategy_context(
                                spot_minus_strike_btc=sms_value_btc,
                                averge_spot_minus_btc=btc_sms_epoch_avg.average(),
                                difference_rate_btc=diff_rate_value,
                                best_bid_yes=_best_bid_from_book(book_yes),
                                best_bid_no=_best_bid_from_book(book_no),
                                best_ask_yes=best_ask_yes,
                                best_ask_no=best_ask_no,
                            )
                        strike_line = (
                            f"{tag} [STRIKE_SPOT] target={ts} {spot_log_key}={ss} "
                            f"spot_minus_strike_btc={sms}{avg_suffix}{diff_rate_suffix}"
                        )
                        chainlink_line = (
                            format_chainlink_spot_line(
                                monitor_wave_gate_key("btc", epoch),
                                chainlink_spot_store,
                                twap=spot_this_raw if spot_this_raw and spot_this_raw > 0 else None,
                                spot_log_key=spot_log_key,
                                min_yes_best_ask=min_yes_best_ask,
                                min_no_best_ask=min_no_best_ask,
                            )
                            if chainlink_spot_log_enabled
                            else None
                        )
                        coinbase_line = None
                        if coinbase_spot_log_enabled:
                            coinbase_line, cb_px = format_coinbase_spot_line(
                                monitor_wave_gate_key("btc", epoch),
                                coinbase_spot_store,
                                twap=spot_this_raw if spot_this_raw and spot_this_raw > 0 else None,
                                spot_log_key=spot_log_key,
                                previous_cb_btc=prev_cb_btc,
                            )
                            if cb_px is not None:
                                prev_cb_btc = cb_px
                        btc_avg = btc_sms_epoch_avg.average()
                        btc_rate = averge_spot_minus_btc_rate(sms_value_btc, btc_avg)
                        min_sms, max_sms = btc_sms_epoch_extrema.record(sms_value_btc)
                        btc_gate_key = monitor_wave_gate_key("btc", epoch)
                        await monitor_wave_gate.submit_wave(
                            btc_gate_key,
                            MonitorWavePart(
                                symbol=btc_gate_key,
                                t_minus_s=remaining_s,
                                averge_spot_minus_btc_rate=btc_rate,
                                max_spot_minus_strike_btc=max_sms,
                                min_spot_minus_strike_btc=min_sms,
                                strike_spot_line=strike_line,
                                chainlink_spot_line=chainlink_line,
                                coinbase_spot_line=coinbase_line,
                                influence_value=float(depth_metrics["influence_rate"]),
                                status_line=None,
                                market_line="",
                                monitoring=monitoring_label,
                            ),
                        )
                        await asyncio.sleep(poll_interval_s)
    finally:
        if stop_oracle is not None:
            stop_oracle.set()
        if oracle_task is not None:
            try:
                await asyncio.wait_for(oracle_task, timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                oracle_task.cancel()
        await monitor_wave_gate.deactivate(monitor_wave_gate_key("btc", epoch))


async def _resolve_market_split_info(
    target: MarketTarget,
    settings: Settings,
    clob_client: Any | None,
) -> MarketSplitInfo | None:
    """Load condition + tokens for cycle batch split."""
    tag = _tag(target.symbol, target.epoch)
    slugs = compute_epoch_slugs(target.symbol, target.epoch)
    try:
        async with aiohttp.ClientSession() as session:
            gamma = GammaClient(settings.api.gamma_url, session)
            event = await gamma.fetch_event_by_slug(slugs.current_slug)
    except (ValueError, aiohttp.ClientResponseError) as e:
        print(f"  {tag} SPLIT resolve skip: gamma event ({e})")
        return None

    market = event.markets[0]
    if len(market.asset_ids) != 2:
        print(f"  {tag} SPLIT resolve skip: expected 2 asset IDs, got {len(market.asset_ids)}")
        return None
    try:
        yes_token, no_token = resolve_outcome_token_ids(market)
    except ValueError as e:
        print(f"  {tag} SPLIT resolve skip: {e}")
        return None

    adapter_address = await resolve_collateral_adapter(
        yes_token,
        clob_client,
        ctf_adapter_override=getattr(settings.execution, "ctf_collateral_adapter", "") or "",
        neg_risk_adapter_override=getattr(settings.execution, "neg_risk_ctf_collateral_adapter", "") or "",
    )
    return MarketSplitInfo(
        symbol=str(target.symbol).lower().strip(),
        epoch=target.epoch,
        tag=tag,
        slug=slugs.current_slug,
        condition_id=market.condition_id,
        yes_token=yes_token,
        no_token=no_token,
        adapter_address=adapter_address,
        epoch_start=slugs.current_start,
    )


async def run_cycle_batch_split(
    targets: list[MarketTarget],
    settings: Settings,
    *,
    clob_client: Any | None = None,
    paper_session: PaperSessionLedger | None = None,
) -> dict[str, CycleSplitOutcome] | None:
    """
    Split all configured markets once per cycle (same shares each), via one relayer batch on-chain.
    Returns per-symbol outcomes, or None when split is disabled.
    """
    lm = settings.liquidity_maker
    exe = settings.execution
    if not bool(getattr(lm, "split_enabled", False)):
        return None

    split_usdc = float(getattr(lm, "split_collateral_usdc", 0.0) or 0.0)
    if split_usdc <= 0:
        return None

    paper_trading = bool(getattr(settings.bot, "paper_trading", False))
    infos_raw = await asyncio.gather(
        *[_resolve_market_split_info(t, settings, clob_client) for t in targets]
    )
    infos = [info for info in infos_raw if info is not None]
    if not infos:
        return {}

    delay_s = max(0.0, float(getattr(lm, "split_delay_seconds_after_epoch_start", 0.0) or 0.0))
    split_at = infos[0].epoch_start + timedelta(seconds=delay_s)
    now = _utc_now()
    if now < split_at:
        wait_s = (split_at - now).total_seconds()
        syms = ", ".join(info.symbol for info in infos)
        print(
            f"  BATCH SPLIT waiting {wait_s:.1f}s until epoch_start+{delay_s:g}s "
            f"({len(infos)} markets: {syms})…",
        )
        await asyncio.sleep(wait_s)

    outcomes: dict[str, CycleSplitOutcome] = {}
    symbols_line = ", ".join(f"{info.symbol}/{info.epoch}" for info in infos)
    print(
        f"  BATCH SPLIT {len(infos)} markets @ {split_usdc:g} pUSD each "
        f"(total {split_usdc * len(infos):g} pUSD) → [{symbols_line}]",
    )

    if paper_trading:
        for info in infos:
            if paper_session is not None:
                paper_session.credit_split_position(info.yes_token, info.no_token, split_usdc)
            outcomes[info.symbol] = CycleSplitOutcome(
                split_tx="paper",
                split_inv_yes=split_usdc,
                split_inv_no=split_usdc,
            )
            print(
                f"  {info.tag} SPLIT (paper): ~{split_usdc:g} YES + ~{split_usdc:g} NO "
                f"(simulated rem_YES={split_usdc:.4f} rem_NO={split_usdc:.4f})",
            )
        return outcomes

    if settings.bot.dry_run:
        for info in infos:
            outcomes[info.symbol] = CycleSplitOutcome(
                split_tx="dry_run",
                split_inv_yes=split_usdc,
                split_inv_no=split_usdc,
            )
            print(
                f"  {info.tag} SPLIT (dry-run): would splitPosition ~{split_usdc:g} pUSD "
                f"→ ~{split_usdc:g} YES + ~{split_usdc:g} NO",
            )
        return outcomes

    wallet_addr = ""
    if (exe.private_key or "").strip():
        wallet_addr = resolve_deposit_wallet_address(
            private_key=exe.private_key,
            chain_id=exe.chain_id,
            configured_funder=exe.funder or "",
        )

    builder_api_key = os.getenv("POLYBOT5M_EXECUTION__BUILDER_API_KEY", "")
    builder_api_secret = os.getenv("POLYBOT5M_EXECUTION__BUILDER_API_SECRET", "")
    builder_api_passphrase = os.getenv("POLYBOT5M_EXECUTION__BUILDER_API_PASSPHRASE", "")
    collateral = (getattr(exe, "collateral_token", "") or "").strip() or PUSD_ADDRESS

    if not (exe.private_key or "").strip():
        err = "no execution.private_key"
        for info in infos:
            outcomes[info.symbol] = CycleSplitOutcome(error=err)
            print(f"  {info.tag} SPLIT skip: {err}")
        return outcomes

    if not (builder_api_key and builder_api_secret and builder_api_passphrase):
        err = "Missing builder relayer credentials"
        for info in infos:
            outcomes[info.symbol] = CycleSplitOutcome(error=err)
            print(f"  {info.tag} SPLIT skip: set POLYBOT5M_EXECUTION__BUILDER_API_KEY/SECRET/PASSPHRASE")
        return outcomes

    if clob_client is None:
        err = "CLOB client not initialized"
        for info in infos:
            outcomes[info.symbol] = CycleSplitOutcome(error=err)
            print(f"  {info.tag} SPLIT skip: {err}")
        return outcomes

    legs = [
        SplitBatchLeg(
            condition_id=info.condition_id,
            collateral_amount_usdc=split_usdc,
            adapter_address=info.adapter_address,
        )
        for info in infos
    ]
    def _is_wallet_busy_error(msg: str) -> bool:
        m = str(msg or "").lower()
        return "wallet busy" in m and "active action exists" in m

    async def _submit_batch_split_once() -> dict[str, Any]:
        try:
            return await split_positions_batch(
                legs,
                private_key=exe.private_key,
                chain_id=exe.chain_id,
                clob_client=clob_client,
                api_key=builder_api_key or None,
                api_secret=builder_api_secret or None,
                api_passphrase=builder_api_passphrase or None,
                approve_first=bool(getattr(lm, "split_approve_first", False)),
                collateral_token=collateral,
                deposit_wallet_address=wallet_addr or "",
                builder_cred_rotation_seconds=float(
                    getattr(exe, "builder_cred_rotation_seconds", 0.0) or 0.0
                ),
                split_relayer_mode=str(getattr(lm, "split_relayer_mode", "auto") or "auto"),
                submit_approve_separately=bool(getattr(lm, "split_submit_approve_separately", True)),
            )
        except Exception as e:
            return {"tx_hash": None, "error": str(e)}

    batch_result: dict[str, Any] = await _submit_batch_split_once()
    first_err = str(batch_result.get("error") or "")
    if _is_wallet_busy_error(first_err):
        retry_delay_s = 10.0
        print(f"  BATCH SPLIT retry in {retry_delay_s:.0f}s (wallet busy: active action exists)")
        await asyncio.sleep(retry_delay_s)
        batch_result = await _submit_batch_split_once()

    batch_tx = batch_result.get("tx_hash")
    batch_err = batch_result.get("error")
    if batch_err:
        print(f"  BATCH SPLIT ERROR: {batch_err}")
    else:
        print(f"  BATCH SPLIT OK tx={batch_tx} ({batch_result.get('leg_count', len(legs))} markets)")

    sync_delay = float(getattr(lm, "split_clob_balance_sync_delay_s", 3.0) or 3.0)
    if batch_tx and clob_client is not None and sync_delay > 0:
        await asyncio.sleep(sync_delay)

    async def _sync_one(info: MarketSplitInfo) -> tuple[str, CycleSplitOutcome]:
        inv_yes, inv_no = split_usdc, split_usdc
        err: str | None = str(batch_err) if batch_err else None
        if batch_tx and clob_client is not None:
            try:
                post_bal = await clob_client.fetch_conditional_outcome_balances_shares(
                    info.yes_token,
                    info.no_token,
                    sync=True,
                    condition_id=info.condition_id,
                    log_tag=info.tag.strip(),
                    rpc_url=exe.rpc_url,
                    wallet_address=wallet_addr or None,
                )
                if post_bal is not None:
                    inv_yes, inv_no = float(post_bal[0]), float(post_bal[1])
                    if max(inv_yes, inv_no) <= 0:
                        inv_yes, inv_no = split_usdc, split_usdc
            except Exception as e:
                err = f"balance sync: {e}"
                print(f"  {info.tag} SPLIT CLOB balance sync warning: {e}")
        elif batch_tx:
            pass
        elif err:
            inv_yes, inv_no = 0.0, 0.0
        return info.symbol, CycleSplitOutcome(
            split_tx=str(batch_tx) if batch_tx else None,
            split_inv_yes=inv_yes,
            split_inv_no=inv_no,
            error=err,
        )

    synced = await asyncio.gather(*[_sync_one(info) for info in infos])
    for sym, outcome in synced:
        outcomes[sym] = outcome
        info = next(i for i in infos if i.symbol == sym)
        if outcome.split_tx and not outcome.error:
            print(
                f"  {info.tag} SPLIT inventory YES={outcome.split_inv_yes:.4f} "
                f"NO={outcome.split_inv_no:.4f}",
            )
    return outcomes


async def run_market_cycle(
    target: MarketTarget,
    settings: Settings,
    export_path: Path | None = None,
    market_index: int = 0,
    *,
    monitor_wave_gate: MonitorWavePrintGate | None = None,
    redeem_scheduler: RedeemScheduler | None = None,
    clob_client: Any | None = None,
    paper_session: PaperSessionLedger | None = None,
    cycle_split: CycleSplitOutcome | None = None,
    batch_split_ran: bool = False,
    btc_monitor: BtcMonitorCoordinator | None = None,
    run_cycle: int = 0,
    chainlink_spot_store: dict[str, float] | None = None,
    chainlink_spot_log_enabled: bool = False,
    coinbase_spot_store: dict[str, float] | None = None,
    coinbase_spot_log_enabled: bool = False,
) -> dict[str, Any]:
    lm = settings.liquidity_maker
    exe = settings.execution
    tag = _tag(target.symbol, target.epoch)
    sym_key = str(target.symbol).lower().strip()
    gate_key = monitor_wave_gate_key(sym_key, target.epoch)
    paper_trading = bool(getattr(settings.bot, "paper_trading", False))
    slugs = compute_epoch_slugs(target.symbol, target.epoch)
    epoch_start = slugs.current_start
    epoch_end = epoch_start + timedelta(seconds=INTERVAL_SECONDS.get(target.epoch, 300))

    summary: dict[str, Any] = {
        "symbol": target.symbol,
        "epoch": target.epoch,
        "slug": slugs.current_slug,
        "epoch_start": epoch_start.isoformat(),
        "epoch_end": epoch_end.isoformat(),
        "phase": Phase.IDLE.value,
        "split_tx": None,
        "redeem_tx": None,
        "error": None,
    }

    tp_path = resolve_trading_process_path(settings)
    epoch_start_unix = int(epoch_start.timestamp())
    epoch_end_unix = int(epoch_end.timestamp())
    trading_journal: TradingCycleJournal | None = None
    _tp_mode = str(getattr(lm, "trading_process_log_mode", "trades") or "trades").strip().lower()
    if _tp_mode not in ("full", "trades"):
        _tp_mode = "trades"
    _tp_full_log = _tp_mode == "full"
    poll_interval = float(getattr(lm, "monitor_poll_interval_s", 0.5) or 0.5)
    balance_poll_interval = float(getattr(lm, "monitor_balance_poll_interval_s", 0.3) or 0.3)
    log_interval = float(getattr(lm, "monitor_log_interval_s", 1.0) or 1.0)
    verbose_before = float(getattr(lm, "monitor_verbose_seconds_before_end", 5.0) or 5.0)
    log_strike_spot_iv = float(getattr(lm, "log_strike_spot_interval_s", 0.0) or 0.0)
    diff_rate_lookback_lm = float(
        getattr(lm, "spot_minus_strike_difference_rate_lookback_s", 0.0) or 0.0
    )
    print(f"  {tag} slug={slugs.current_slug}")

    async with aiohttp.ClientSession() as session:
        gamma = GammaClient(settings.api.gamma_url, session)
        try:
            event = await gamma.fetch_event_by_slug(slugs.current_slug)
        except (ValueError, aiohttp.ClientResponseError) as e:
            summary["error"] = f"No event for slug: {e}"
            if monitor_wave_gate:
                await monitor_wave_gate.deactivate(gate_key)
            return summary

    market = event.markets[0]
    if len(market.asset_ids) != 2:
        summary["error"] = f"Expected 2 asset IDs (YES/NO), got {len(market.asset_ids)}"
        if monitor_wave_gate:
            await monitor_wave_gate.deactivate(gate_key)
        return summary

    condition_id = market.condition_id
    try:
        yes_token, no_token = resolve_outcome_token_ids(market)
    except ValueError as e:
        summary["error"] = str(e)
        if monitor_wave_gate:
            await monitor_wave_gate.deactivate(gate_key)
        return summary
    print(f"  {tag} condition_id={condition_id[:24]}...")
    wallet_addr = ""
    if (exe.private_key or "").strip():
        wallet_addr = resolve_deposit_wallet_address(
            private_key=exe.private_key,
            chain_id=exe.chain_id,
            configured_funder=exe.funder or "",
        )

    strike_spot_feed: StrikeSpotContext | None = None
    _want_strike_spot = log_strike_spot_iv > 0 or diff_rate_lookback_lm > 0
    if _want_strike_spot:
        strike_spot_feed = _strike_spot_context(
            settings,
            symbol=target.symbol.lower(),
            epoch=str(target.epoch),
            epoch_start_unix=int(slugs.current_start.timestamp()),
            market_slug=slugs.current_slug,
        )

    if tp_path is not None:
        trading_journal = TradingCycleJournal(
            tp_path,
            TradingCycleKey(
                run_cycle=int(run_cycle),
                symbol=sym_key,
                epoch=str(target.epoch),
                slug=slugs.current_slug,
                epoch_start_unix=epoch_start_unix,
                epoch_end_unix=epoch_end_unix,
                condition_id=condition_id,
                paper_trading=paper_trading,
                yes_token_id=yes_token,
                no_token_id=no_token,
            ),
            tag=tag,
            next_slug_prediction_enabled=bool(
                getattr(lm, "next_slug_prediction_enabled", False)
            ),
            next_slug_prediction_min_strength=float(
                getattr(lm, "next_slug_prediction_min_strength", 3.0) or 3.0
            ),
            slug_early_prediction_enabled=bool(
                getattr(lm, "slug_early_prediction_enabled", True)
            ),
            slug_early_prediction_min_strength=float(
                getattr(lm, "slug_early_prediction_min_strength", 1.5) or 1.5
            ),
            slug_early_prediction_min_spot_btc=float(
                getattr(lm, "slug_early_prediction_min_spot_btc", 15.0) or 15.0
            ),
            slug_prediction_model=str(
                getattr(lm, "slug_prediction_model", "ns_mrs_v3") or "ns_mrs_v3"
            ),
        )
        trading_journal.log_cycle_start(dry_run=settings.bot.dry_run)

    adapter_address = await resolve_collateral_adapter(
        yes_token,
        clob_client,
        ctf_adapter_override=getattr(settings.execution, "ctf_collateral_adapter", "") or "",
        neg_risk_adapter_override=getattr(settings.execution, "neg_risk_ctf_collateral_adapter", "") or "",
    )
    collateral = (getattr(exe, "collateral_token", "") or "").strip() or PUSD_ADDRESS
    split_inv_yes = 0.0
    split_inv_no = 0.0

    async def _run_split() -> None:
        nonlocal split_inv_yes, split_inv_no
        if not bool(getattr(lm, "split_enabled", False)):
            return
        split_usdc = float(getattr(lm, "split_collateral_usdc", 0.0) or 0.0)
        if split_usdc <= 0:
            return

        delay_s = max(0.0, float(getattr(lm, "split_delay_seconds_after_epoch_start", 0.0) or 0.0))
        split_at = epoch_start + timedelta(seconds=delay_s)
        now = _utc_now()
        if now < split_at:
            wait_s = (split_at - now).total_seconds()
            print(f"  {tag} SPLIT waiting {wait_s:.1f}s until epoch_start+{delay_s:g}s…")
            await asyncio.sleep(wait_s)

        summary["phase"] = Phase.SPLIT.value
        split_result: dict[str, Any] = {"error": None}
        if tp_path and _tp_full_log:
            append_trading_jsonl(
                tp_path,
                {"event": "PHASE_SPLIT", "ts_utc": utc_iso_z(), "tag": tag},
            )

        if paper_trading:
            if paper_session is not None and split_usdc > 0:
                paper_session.credit_split_position(yes_token, no_token, split_usdc)
                split_inv_yes, split_inv_no = split_usdc, split_usdc
                if trading_journal is not None:
                    trading_journal.append(
                        {
                            "event": "SPLIT",
                            "split_collateral_usdc": split_usdc,
                            "rem_yes": split_inv_yes,
                            "rem_no": split_inv_no,
                            "mode": "paper",
                        },
                    )
                print(
                    f"  {tag} SPLIT (paper): ~{split_usdc:g} YES + ~{split_usdc:g} NO "
                    f"(simulated rem_YES={split_inv_yes:.4f} rem_NO={split_inv_no:.4f})",
                )
            else:
                print(f"  {tag} SPLIT (paper): skipped")
            summary["split_tx"] = "paper"
        elif settings.bot.dry_run:
            print(
                f"  {tag} SPLIT (dry-run): would splitPosition ~{split_usdc:g} pUSD "
                f"→ ~{split_usdc:g} YES + ~{split_usdc:g} NO (adapter {adapter_address[:10]}…)",
            )
            summary["split_tx"] = "dry_run"
        elif not (exe.private_key or "").strip():
            print(f"  {tag} SPLIT skip: no execution.private_key")
        else:
            builder_api_key = os.getenv("POLYBOT5M_EXECUTION__BUILDER_API_KEY", "")
            builder_api_secret = os.getenv("POLYBOT5M_EXECUTION__BUILDER_API_SECRET", "")
            builder_api_passphrase = os.getenv("POLYBOT5M_EXECUTION__BUILDER_API_PASSPHRASE", "")
            split_result: dict[str, Any] = {"tx_hash": None, "error": None}
            if not (builder_api_key and builder_api_secret and builder_api_passphrase):
                print(f"  {tag} SPLIT skip: set POLYBOT5M_EXECUTION__BUILDER_API_KEY/SECRET/PASSPHRASE")
                split_result["error"] = "Missing builder relayer credentials"
            elif clob_client is None:
                print(f"  {tag} SPLIT skip: CLOB client required (Polymarket SDK)")
                split_result["error"] = "CLOB client not initialized"
            else:
                print(
                    f"  {tag} SPLIT adapter={adapter_address} collateral={collateral} "
                    f"notional={split_usdc:g} → ~{split_usdc:g} YES + ~{split_usdc:g} NO",
                )
                try:
                    split_result = await split_position(
                        condition_id,
                        split_usdc,
                        private_key=exe.private_key,
                        chain_id=exe.chain_id,
                        clob_client=clob_client,
                        cred_index=market_index,
                        api_key=builder_api_key or None,
                        api_secret=builder_api_secret or None,
                        api_passphrase=builder_api_passphrase or None,
                        approve_first=bool(getattr(lm, "split_approve_first", False)),
                        adapter_address=adapter_address,
                        collateral_token=collateral,
                        deposit_wallet_address=wallet_addr or "",
                        builder_cred_rotation_seconds=float(
                            getattr(exe, "builder_cred_rotation_seconds", 0.0) or 0.0
                        ),
                        builder_cred_rotation_stagger_markets=bool(
                            getattr(exe, "builder_cred_rotation_stagger_markets", False)
                        ),
                        split_relayer_mode=str(getattr(lm, "split_relayer_mode", "auto") or "auto"),
                        submit_approve_separately=bool(
                            getattr(lm, "split_submit_approve_separately", True)
                        ),
                    )
                except Exception as e:
                    split_result = {"tx_hash": None, "error": str(e)}
                if split_result.get("error"):
                    err = str(split_result["error"])
                    print(f"  {tag} SPLIT ERROR: {err}")
                    if summary["error"] is None:
                        summary["error"] = f"Split failed: {err}"
                else:
                    summary["split_tx"] = split_result.get("tx_hash")
                    print(f"  {tag} SPLIT OK tx={summary['split_tx']}")
                    if clob_client is not None:
                        sync_delay = float(
                            getattr(lm, "split_clob_balance_sync_delay_s", 3.0) or 3.0
                        )
                        try:
                            if sync_delay > 0:
                                await asyncio.sleep(sync_delay)
                            post_bal = await clob_client.fetch_conditional_outcome_balances_shares(
                                yes_token,
                                no_token,
                                sync=True,
                                condition_id=condition_id,
                                log_tag=tag.strip(),
                                rpc_url=exe.rpc_url,
                                wallet_address=wallet_addr or None,
                            )
                            if post_bal is not None and max(post_bal[0], post_bal[1]) > 0:
                                split_inv_yes, split_inv_no = float(post_bal[0]), float(post_bal[1])
                            elif post_bal is not None:
                                print(
                                    f"  {tag} SPLIT balance read YES={post_bal[0]:.4f} "
                                    f"NO={post_bal[1]:.4f}",
                                )
                        except Exception as e:
                            print(f"  {tag} SPLIT CLOB balance sync warning: {e}")

        if tp_path and _tp_full_log:
            append_trading_jsonl(
                tp_path,
                {
                    "event": "PHASE_SPLIT_DONE",
                    "ts_utc": utc_iso_z(),
                    "tag": tag,
                    "split_tx": summary.get("split_tx"),
                    "split_collateral_usdc": split_usdc,
                    "adapter": adapter_address,
                    "error": split_result.get("error"),
                },
            )

        _append_export(
            export_path,
            {
                "ts_utc": format_utc_iso_z(_utc_now()),
                "type": "split",
                "symbol": target.symbol,
                "epoch": target.epoch,
                "slug": slugs.current_slug,
                "condition_id": condition_id,
                "split_collateral_usdc": split_usdc,
                "adapter": adapter_address,
                "tx_hash": summary.get("split_tx"),
                "error": split_result.get("error"),
            },
        )

    if batch_split_ran:
        if cycle_split is not None:
            split_inv_yes = float(cycle_split.split_inv_yes)
            split_inv_no = float(cycle_split.split_inv_no)
            if cycle_split.split_tx:
                summary["split_tx"] = cycle_split.split_tx
            if cycle_split.error and summary.get("error") is None:
                summary["error"] = cycle_split.error
        summary["phase"] = Phase.MONITOR.value
    else:
        await _run_split()

        if max(split_inv_yes, split_inv_no) <= 0 and summary.get("split_tx"):
            split_amt = float(getattr(lm, "split_collateral_usdc", 0.0) or 0.0)
            if split_amt > 0:
                split_inv_yes = split_amt
                split_inv_no = split_amt

    paper_account: PaperV2Account | None = None
    if paper_trading and paper_session is not None:
        paper_account = PaperV2Account(
            yes_token,
            no_token,
            session=paper_session,
        )

    summary["phase"] = Phase.MONITOR.value
    strike_log_iv = log_strike_spot_iv
    if _want_strike_spot and strike_log_iv <= 0:
        strike_log_iv = poll_interval
    monitor_summary = await monitor_orderbook_until_epoch_end(
        settings.api.clob_url,
        yes_token,
        no_token,
        epoch_end,
        tag=tag,
        poll_interval_s=poll_interval,
        market_log_interval_s=log_interval,
        monitor_verbose_seconds_before_end=verbose_before,
        strike_spot_feed=strike_spot_feed,
        log_strike_spot_interval_s=strike_log_iv,
        run_strike_spot_oracle=_want_strike_spot,
        trading_process_path=tp_path,
        trading_journal=trading_journal,
        trading_process_log_mode=_tp_mode,
        trading_process_log_interval_s=float(getattr(lm, "trading_process_log_interval_s", 0.0) or 0.0),
        trading_process_log_stdout=bool(getattr(lm, "trading_process_log_stdout", False))
        and monitor_wave_gate is None,
        monitor_wave_gate=monitor_wave_gate,
        monitor_gate_symbol=gate_key,
        spot_minus_strike_difference_rate_lookback_s=float(
            getattr(lm, "spot_minus_strike_difference_rate_lookback_s", 0.0) or 0.0
        ),
        clob_client=clob_client,
        paper_account=paper_account,
        balance_poll_interval_s=balance_poll_interval,
        condition_id=condition_id,
        split_inventory_yes=split_inv_yes,
        split_inventory_no=split_inv_no,
        balance_rpc_url=exe.rpc_url,
        balance_wallet_address=wallet_addr,
        clob_ws_url=settings.api.ws_url,
        clob_api_key=exe.api_key,
        clob_api_secret=exe.api_secret,
        clob_api_passphrase=exe.api_passphrase,
        monitor_user_ws_enabled=bool(getattr(lm, "monitor_user_ws_enabled", True))
        and not paper_trading,
        btc_monitor=btc_monitor,
        rest_book_timeout_s=float(getattr(lm, "monitor_rest_book_timeout_s", 3.0) or 3.0),
        balance_refresh_timeout_s=float(
            getattr(lm, "monitor_balance_refresh_timeout_s", 3.0) or 3.0
        ),
        balance_force_refresh_min_s=float(
            getattr(lm, "monitor_balance_force_refresh_min_s", 1.0) or 1.0
        ),
        slug_early_prediction_enabled=bool(
            getattr(lm, "slug_early_prediction_enabled", True)
        ),
        slug_early_prediction_t_minus_min=float(
            getattr(lm, "slug_early_prediction_t_minus_min", 180.0) or 180.0
        ),
        slug_early_prediction_t_minus_max=float(
            getattr(lm, "slug_early_prediction_t_minus_max", 183.0) or 183.0
        ),
        slug_early_prediction_late_join_enabled=bool(
            getattr(lm, "slug_early_prediction_late_join_enabled", True)
        ),
        slug_early_prediction_t_minus_late_min=float(
            getattr(lm, "slug_early_prediction_t_minus_late_min", 40.0) or 40.0
        ),
        dry_run=settings.bot.dry_run,
        market_slug=slugs.current_slug,
        chainlink_spot_store=chainlink_spot_store,
        chainlink_spot_log_enabled=chainlink_spot_log_enabled,
        coinbase_spot_store=coinbase_spot_store,
        coinbase_spot_log_enabled=coinbase_spot_log_enabled,
        buy1_enabled=bool(getattr(lm, "buy1_enabled", False)),
        buy1_t_minus_max_s=float(getattr(lm, "buy1_t_minus_max_s", 60.0) or 60.0),
        buy1_t_minus_min_s=float(getattr(lm, "buy1_t_minus_min_s", 0.0) or 0.0),
        buy1_spot_abs_max=float(getattr(lm, "buy1_spot_abs_max", 30.0) or 30.0),
        buy1_twap_vs_spot_mult=float(getattr(lm, "buy1_twap_vs_spot_mult", 2.0) or 2.0),
        buy1_lookback_ticks=int(getattr(lm, "buy1_lookback_ticks", 10) or 10),
        buy1_min_best_ask=float(getattr(lm, "buy1_min_best_ask", 0.65) or 0.65),
        buy1_max_best_ask=float(getattr(lm, "buy1_max_best_ask", 0.50) or 0.50),
        buy1_limit_price=float(getattr(lm, "buy1_limit_price", 0.99) or 0.99),
        buy1_size_shares=float(getattr(lm, "buy1_size_shares", 5.0) or 5.0),
        buy1_max_buys_per_slug=int(getattr(lm, "buy1_max_buys_per_slug", 1) or 1),
        buy1_symbol=str(getattr(lm, "buy1_symbol", "btc") or "btc").strip().lower(),
        buy1_epoch=str(getattr(lm, "buy1_epoch", "5m") or "5m").strip().lower(),
        buy1_presign_enabled=bool(getattr(lm, "buy1_presign_enabled", True)),
        buy2_enabled=bool(getattr(lm, "buy2_enabled", False)),
        buy2_t_minus_max_s=float(getattr(lm, "buy2_t_minus_max_s", 5.0) or 5.0),
        buy2_t_minus_min_s=float(getattr(lm, "buy2_t_minus_min_s", 0.0) or 0.0),
        buy2_rising_ticks=int(getattr(lm, "buy2_rising_ticks", 3) or 3),
        buy2_min_best_ask=float(getattr(lm, "buy2_min_best_ask", 0.6) or 0.6),
        buy2_limit_price=float(getattr(lm, "buy2_limit_price", 0.99) or 0.99),
        buy2_size_shares=float(getattr(lm, "buy2_size_shares", 50.0) or 50.0),
        buy2_max_buy2s_per_slug=int(getattr(lm, "buy2_max_buy2s_per_slug", 1) or 1),
        buy2_symbol=str(getattr(lm, "buy2_symbol", "btc") or "btc").strip().lower(),
        buy2_epoch=str(getattr(lm, "buy2_epoch", "5m") or "5m").strip().lower(),
        risk1_enabled=bool(getattr(lm, "risk1_enabled", False)),
        risk1_d_cb_btc_threshold=float(getattr(lm, "risk1_d_cb_btc_threshold", 2.5) or 2.5),
        risk1_opposite_ask_min=float(getattr(lm, "risk1_opposite_ask_min", 0.08) or 0.08),
        risk1_limit_price=float(getattr(lm, "risk1_limit_price", 0.99) or 0.99),
        risk1_symbol=str(getattr(lm, "risk1_symbol", "btc") or "btc").strip().lower(),
        risk1_epoch=str(getattr(lm, "risk1_epoch", "5m") or "5m").strip().lower(),
        risk2_enabled=bool(getattr(lm, "risk2_enabled", False)),
        risk2_bid_max=float(getattr(lm, "risk2_bid_max", 0.5) or 0.5),
        risk2_low_bid_ticks=int(getattr(lm, "risk2_low_bid_ticks", 2) or 2),
        risk2_limit_price=float(getattr(lm, "risk2_limit_price", 0.01) or 0.01),
        risk2_symbol=str(getattr(lm, "risk2_symbol", "btc") or "btc").strip().lower(),
        risk2_epoch=str(getattr(lm, "risk2_epoch", "5m") or "5m").strip().lower(),
        risk3_enabled=bool(getattr(lm, "risk3_enabled", False)),
        risk3_cl_twap_scale=float(getattr(lm, "risk3_cl_twap_scale", 0.5) or 0.5),
        risk3_opposite_ask_min=float(getattr(lm, "risk3_opposite_ask_min", 0.06) or 0.06),
        risk3_limit_price=float(getattr(lm, "risk3_limit_price", 0.99) or 0.99),
        risk3_symbol=str(getattr(lm, "risk3_symbol", "btc") or "btc").strip().lower(),
        risk3_epoch=str(getattr(lm, "risk3_epoch", "5m") or "5m").strip().lower(),
        buy3_enabled=bool(getattr(lm, "buy3_enabled", False)),
        buy3_t_minus_max_s=float(getattr(lm, "buy3_t_minus_max_s", 100.0) or 100.0),
        buy3_t_minus_min_s=float(getattr(lm, "buy3_t_minus_min_s", 90.0) or 90.0),
        buy3_min_best_ask=float(getattr(lm, "buy3_min_best_ask", 0.6) or 0.6),
        buy3_max_best_ask=float(getattr(lm, "buy3_max_best_ask", 0.9) or 0.9),
        buy3_limit_price=float(getattr(lm, "buy3_limit_price", 0.99) or 0.99),
        buy3_size_shares=float(getattr(lm, "buy3_size_shares", 50.0) or 50.0),
        buy3_max_buy3s_per_slug=int(getattr(lm, "buy3_max_buy3s_per_slug", 1) or 1),
        buy3_symbol=str(getattr(lm, "buy3_symbol", "btc") or "btc").strip().lower(),
        buy3_epoch=str(getattr(lm, "buy3_epoch", "5m") or "5m").strip().lower(),
        buy3_spot_cl_compare_enabled=bool(
            getattr(lm, "buy3_spot_cl_compare_enabled", False)
        ),
        buy3_spot_cl_threshold_yes=float(
            getattr(lm, "buy3_spot_cl_threshold_yes", None)
            or getattr(lm, "buy3_spot_cl_threshold", 1.0)
            or 1.0
        ),
        buy3_spot_cl_threshold_no=float(
            getattr(lm, "buy3_spot_cl_threshold_no", None)
            if getattr(lm, "buy3_spot_cl_threshold_no", None) is not None
            else -float(getattr(lm, "buy3_spot_cl_threshold", 1.0) or 1.0)
        ),
        sell1_enabled=bool(getattr(lm, "sell1_enabled", False)),
        sell1_d_cb_btc_threshold=float(getattr(lm, "sell1_d_cb_btc_threshold", 2.5) or 2.5),
        sell1_opposite_ask_min=float(getattr(lm, "sell1_opposite_ask_min", 0.08) or 0.08),
        sell1_limit_price=float(getattr(lm, "sell1_limit_price", 0.99) or 0.99),
        sell1_symbol=str(getattr(lm, "sell1_symbol", "btc") or "btc").strip().lower(),
        sell1_epoch=str(getattr(lm, "sell1_epoch", "5m") or "5m").strip().lower(),
        sell2_enabled=bool(getattr(lm, "sell2_enabled", False)),
        sell2_bid_max=float(getattr(lm, "sell2_bid_max", 0.5) or 0.5),
        sell2_low_bid_ticks=int(getattr(lm, "sell2_low_bid_ticks", 2) or 2),
        sell2_limit_price=float(getattr(lm, "sell2_limit_price", 0.01) or 0.01),
        sell2_symbol=str(getattr(lm, "sell2_symbol", "btc") or "btc").strip().lower(),
        sell2_epoch=str(getattr(lm, "sell2_epoch", "5m") or "5m").strip().lower(),
    )
    summary["monitor"] = monitor_summary

    if monitor_wave_gate:
        await monitor_wave_gate.deactivate(gate_key)

    redeem_enabled = bool(getattr(lm, "redeem_enabled", False))
    redeem_async = bool(getattr(lm, "redeem_async_enabled", False))

    if redeem_enabled and redeem_scheduler is not None:
        job = RedeemJob(
            condition_id=condition_id,
            adapter_address=adapter_address,
            collateral=collateral,
            symbol=sym_key,
            epoch=str(target.epoch),
            tag=tag,
            market_index=market_index,
            epoch_end=epoch_end,
            slug=slugs.current_slug,
            summary=summary,
            export_path=export_path,
            yes_token=yes_token,
            no_token=no_token,
            poll_interval=poll_interval,
            clob_url=settings.api.clob_url,
            paper_trading=paper_trading,
            dry_run=settings.bot.dry_run,
        )
        await redeem_scheduler.schedule(job, wait=not redeem_async)
    elif not redeem_enabled:
        summary["phase"] = Phase.IDLE.value
        print(f"  {tag} REDEEM skipped (redeem_enabled=false)")

    if trading_journal is not None:
        trading_journal.log_cycle_end(
            error=summary.get("error"),
            split_tx=summary.get("split_tx"),
            redeem_tx=summary.get("redeem_tx"),
            phase=summary.get("phase"),
        )
    elif tp_path and _tp_full_log:
        append_trading_jsonl(
            tp_path,
            {
                "event": "MARKET_CYCLE_END",
                "ts_utc": utc_iso_z(),
                "tag": tag,
                "error": summary.get("error"),
                "split_tx": summary.get("split_tx"),
                "redeem_tx": summary.get("redeem_tx"),
            },
        )
    return summary


async def run_all_markets(
    targets: list[MarketTarget],
    settings: Settings,
    export_path: Path | None = None,
    *,
    redeem_scheduler: RedeemScheduler | None = None,
    clob_client: Any | None = None,
    paper_session: PaperSessionLedger | None = None,
    run_cycle: int = 0,
    max_cycles: int = 0,
    sleep_coordinator: SleepCoordinator | None = None,
) -> list[dict[str, Any]]:
    """Run every market target; each rolls to its next epoch independently.

    Previously all markets shared one outer cycle: 5m finished early and sat idle
    until 15m ended. Now each ``symbol/epoch`` loops on its own clock so the next
    5m market starts as soon as the current one ends.
    """
    lm = settings.liquidity_maker
    stagger = int(getattr(lm, "stagger_delay_seconds", 0) or 0)
    redeem_enabled = bool(getattr(lm, "redeem_enabled", False))
    if sleep_coordinator is None:
        sleep_coordinator = SleepCoordinator(settings.bot.sleep)

    symbols = {str(t.symbol).lower().strip() for t in targets if t.symbol}
    keys_for_wave = {
        monitor_wave_gate_key(t.symbol, t.epoch) for t in targets if t.symbol and t.epoch
    }
    # Sidecar BTC wave metrics when BTC is not among active markets.
    if "btc" not in symbols:
        keys_for_wave.add("btc/5m")

    monitor_wave_gate = (
        MonitorWavePrintGate(
            keys_for_wave,
            wave_collect_timeout_s=float(
                getattr(lm, "monitor_wave_collect_timeout_s", 3.0) or 3.0
            ),
        )
        if targets
        else None
    )
    if monitor_wave_gate:
        monitor_wave_gate.start()

    poll_iv = float(getattr(lm, "monitor_poll_interval_s", 0.5) or 0.5)
    chainlink_spot_log_enabled = bool(getattr(lm, "chainlink_spot_log_enabled", True))
    # Buy1 needs cl_*_minus_twap from the Chainlink mid sidecar.
    if (
        bool(getattr(lm, "buy1_enabled", False))
        or bool(getattr(lm, "risk1_enabled", False))
        or bool(getattr(lm, "risk3_enabled", False))
        or bool(getattr(lm, "sell1_enabled", False))
    ):
        chainlink_spot_log_enabled = True
    chainlink_spot_store: dict[str, float] = {}
    stop_chainlink_spot: asyncio.Event | None = None
    chainlink_spot_task: asyncio.Task[Any] | None = None
    chainlink_spot_symbols = sorted(set(symbols))
    if "btc" not in chainlink_spot_symbols and keys_for_wave:
        chainlink_spot_symbols.append("btc")
    if chainlink_spot_log_enabled and chainlink_spot_symbols:
        pf = settings.price_feed
        cl = getattr(pf, "chainlink", None)
        user_id = str(getattr(cl, "streams_user_id", "") or "").strip()
        secret = str(getattr(cl, "streams_secret", "") or "").strip()
        user_id = user_id or (os.getenv("CHAINLINK_CLIENT_ID") or "").strip()
        secret = secret or (os.getenv("CHAINLINK_CLIENT_SECRET") or "").strip()
        mid_ids = dict(getattr(cl, "mid_price_feed_ids", None) or {})
        stop_chainlink_spot = asyncio.Event()
        chainlink_spot_task = asyncio.create_task(
            run_chainlink_spot_feeds(
                chainlink_spot_symbols,
                mid_price_feed_ids=mid_ids,
                user_id=user_id,
                secret=secret,
                price_store=chainlink_spot_store,
                stop_event=stop_chainlink_spot,
                poll_interval_s=float(getattr(cl, "poll_interval_s", 1.0) or 1.0),
                rest_url=str(getattr(cl, "rest_url", "") or "https://api.dataengine.chain.link"),
                ws_url=str(getattr(cl, "ws_url", "") or "wss://ws.dataengine.chain.link"),
                prefer_ws=bool(getattr(cl, "prefer_ws", True)),
            ),
        )
        print(
            f"  Chainlink spot log (cl_*): "
            f"{[asset_to_product_id(s) for s in chainlink_spot_symbols]}"
        )

    coinbase_spot_log_enabled = bool(getattr(lm, "coinbase_spot_log_enabled", True)) or bool(
        getattr(lm, "risk1_enabled", False)
    ) or bool(getattr(lm, "risk3_enabled", False)) or bool(getattr(lm, "sell1_enabled", False))
    coinbase_spot_store: dict[str, float] = {}
    stop_coinbase_spot: asyncio.Event | None = None
    coinbase_spot_task: asyncio.Task[Any] | None = None
    coinbase_spot_symbols = sorted(set(symbols))
    if "btc" not in coinbase_spot_symbols and keys_for_wave:
        coinbase_spot_symbols.append("btc")
    if coinbase_spot_log_enabled and coinbase_spot_symbols:
        cb_product_ids = [asset_to_product_id(s) for s in coinbase_spot_symbols]
        stop_coinbase_spot = asyncio.Event()
        coinbase_spot_task = asyncio.create_task(
            run_coinbase_ws(
                cb_product_ids,
                coinbase_spot_store,
                stop_coinbase_spot,
                None,
            )
        )
        print(f"  Coinbase spot log (cb_*): {cb_product_ids}")

    btc_monitor: BtcMonitorCoordinator | None = BtcMonitorCoordinator()
    btc_monitor.reset_btc_epoch_stats()
    tp_path = resolve_trading_process_path(settings)
    prev_tick = load_last_btc_slug_last_tick_from_jsonl(tp_path)
    if prev_tick is not None and btc_monitor is not None:
        btc_monitor.set_prev_slug_last_tick(prev_tick)
        print("  BTC predictor: restored previous slug last-tick from trading_process.jsonl")

    await sleep_coordinator.wait_until_active()

    btc_wave_task: asyncio.Task[Any] | None = None
    if monitor_wave_gate is not None and "btc" not in symbols:
        epoch_for_btc = targets[0].epoch if targets else "5m"
        epoch_end_btc = compute_epoch_slugs("btc", epoch_for_btc).current_start + timedelta(
            seconds=INTERVAL_SECONDS.get(epoch_for_btc, 300)
        )
        btc_wave_task = asyncio.create_task(
            _run_btc_wave_monitor(
                settings,
                epoch_for_btc,
                epoch_end_btc,
                monitor_wave_gate,
                poll_interval_s=poll_iv,
                clob_ws_url=settings.api.ws_url,
                clob_client=clob_client,
                btc_monitor=btc_monitor,
                chainlink_spot_store=chainlink_spot_store if chainlink_spot_log_enabled else None,
                chainlink_spot_log_enabled=chainlink_spot_log_enabled,
                coinbase_spot_store=coinbase_spot_store if coinbase_spot_log_enabled else None,
                coinbase_spot_log_enabled=coinbase_spot_log_enabled,
            )
        )

    cycle_splits: dict[str, CycleSplitOutcome] | None = await run_cycle_batch_split(
        targets,
        settings,
        clob_client=clob_client,
        paper_session=paper_session,
    )
    batch_split_ran = cycle_splits is not None

    async def _run_market_epochs(i: int, target: MarketTarget) -> dict[str, Any]:
        if i > 0 and stagger > 0:
            delay = i * stagger
            print(f"  [{target.symbol}/{target.epoch}] waiting {delay}s before monitor...")
            await asyncio.sleep(delay)
        sym_key = str(target.symbol).lower().strip()
        gate_key = monitor_wave_gate_key(target.symbol, target.epoch)
        tag = _tag(target.symbol, target.epoch)
        last_summary: dict[str, Any] = {
            "symbol": target.symbol,
            "epoch": target.epoch,
        }
        epoch_n = 0
        while max_cycles == 0 or epoch_n < max_cycles:
            await sleep_coordinator.wait_until_active(tag)
            epoch_n += 1
            if epoch_n > 1:
                if monitor_wave_gate is not None:
                    await monitor_wave_gate.activate(gate_key)
                print(
                    f"\n  [{target.symbol}/{target.epoch}] next epoch "
                    f"(local_cycle={epoch_n})"
                )
                # Ensure wall-clock is past the previous epoch before resolving the next slug.
                prev_end_raw = last_summary.get("epoch_end")
                if prev_end_raw:
                    try:
                        prev_end = datetime.fromisoformat(str(prev_end_raw).replace("Z", "+00:00"))
                        while _utc_now() < prev_end + timedelta(seconds=1):
                            await asyncio.sleep(0.2)
                    except ValueError:
                        await asyncio.sleep(1.0)
                else:
                    await asyncio.sleep(1.0)
            # Batch split applies to the first epoch only; later epochs resolve live.
            use_batch = bool(batch_split_ran and epoch_n == 1)
            pre_split = (cycle_splits or {}).get(sym_key) if use_batch else None
            local_cycle = epoch_n if run_cycle <= 0 else run_cycle
            try:
                last_summary = await run_market_cycle(
                    target,
                    settings,
                    export_path=export_path,
                    market_index=i,
                    monitor_wave_gate=monitor_wave_gate,
                    redeem_scheduler=redeem_scheduler if redeem_enabled else None,
                    clob_client=clob_client,
                    paper_session=paper_session,
                    cycle_split=pre_split,
                    batch_split_ran=use_batch,
                    btc_monitor=btc_monitor,
                    run_cycle=local_cycle,
                    chainlink_spot_store=chainlink_spot_store if chainlink_spot_log_enabled else None,
                    chainlink_spot_log_enabled=chainlink_spot_log_enabled,
                    coinbase_spot_store=coinbase_spot_store if coinbase_spot_log_enabled else None,
                    coinbase_spot_log_enabled=coinbase_spot_log_enabled,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_summary = {
                    "symbol": target.symbol,
                    "epoch": target.epoch,
                    "error": str(exc),
                }
                print(f"  [{target.symbol}/{target.epoch}] epoch error: {exc}")
                await asyncio.sleep(2.0)
        return last_summary

    try:
        results = await asyncio.gather(
            *[_run_market_epochs(i, t) for i, t in enumerate(targets)],
            return_exceptions=True,
        )
    finally:
        if stop_chainlink_spot is not None:
            stop_chainlink_spot.set()
        if chainlink_spot_task is not None:
            chainlink_spot_task.cancel()
            try:
                await asyncio.wait_for(chainlink_spot_task, timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
        if stop_coinbase_spot is not None:
            stop_coinbase_spot.set()
        if coinbase_spot_task is not None:
            coinbase_spot_task.cancel()
            try:
                await asyncio.wait_for(coinbase_spot_task, timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
        if btc_wave_task is not None:
            btc_wave_task.cancel()
            try:
                await btc_wave_task
            except asyncio.CancelledError:
                pass
        if monitor_wave_gate:
            await monitor_wave_gate.shutdown()

    summaries: list[dict[str, Any]] = []
    for i, result in enumerate(results):
        if isinstance(result, BaseException):
            summaries.append({"symbol": targets[i].symbol, "epoch": targets[i].epoch, "error": str(result)})
        else:
            summaries.append(result)

    return summaries
