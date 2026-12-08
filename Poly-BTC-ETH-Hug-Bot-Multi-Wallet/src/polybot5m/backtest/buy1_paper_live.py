"""Aggregate live paper buy1 trades from trading_process.jsonl + monitor logs."""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from polybot5m.backtest.buy1_history import (
    _epoch_end_from_slug,
    _leg_pnl,
    _slug_suffix,
    log_files_since,
    run_buy1_history_backtest,
)
from polybot5m.config import Buy1Config, Settings, load_config
from polybot5m.trading_process_log import infer_btc_win_outcome

_ETH_SLUG_RE = re.compile(r"\[eth/5m\]\s+slug=(\S+)")
_ETH_TICK_RE = re.compile(
    r"\[eth/5m\]\s+\[MARKET_TICK\]\s+"
    r"🟢YES best_ask=([\d.]+) best_bid=([\d.]+)\s+"
    r"🔴NO best_ask=([\d.]+) best_bid=([\d.]+)"
)
_ETH_SMS_RE = re.compile(r"\[eth/5m\]\s+\[STRIKE_SPOT\].*spot_minus_strike_eth=([-\d.]+)")
_ETH_STRIKE_RE = re.compile(r"\[eth/5m\]\s+\[STRIKE_SPOT\].*target=([\d.]+)")

_CHAINLINK_WIN_CACHE: dict[str, str] = {}
_RESULT_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_REPLAY_LOCK = threading.Lock()
_REPLAY_CACHE_TTL_S = 60.0
_ETH_LOG_CACHE: dict[str, tuple[float, tuple[dict[str, str], dict[str, float]]]] = {}
_CHAINLINK_TIMEOUT_S = 5.0
_ETH_LOG_CACHE_TTL_S = 45.0
_RESULT_CACHE_TTL_S = 1.0


def _chainlink_feed_ids(settings: Settings) -> dict[str, str]:
    return {
        k: str(v).strip()
        for k, v in (settings.price_feed.chainlink.feed_ids or {}).items()
        if v and str(v).strip()
    }


def _chainlink_winner_for_slug(
    *,
    slug: str,
    strike: float,
    symbol: str,
    settings: Settings,
) -> str | None:
    if slug in _CHAINLINK_WIN_CACHE:
        return _CHAINLINK_WIN_CACHE[slug]
    suffix = _slug_suffix(slug)
    if not suffix:
        return None
    start_unix = int(suffix)
    end_unix = start_unix + 300
    cl = settings.price_feed.chainlink
    uid = str(cl.streams_user_id or "").strip()
    secret = str(cl.streams_secret or "").strip()
    feed_ids = _chainlink_feed_ids(settings)
    if not uid or not secret or not feed_ids:
        return None
    from polybot5m.data.strike_price import fetch_epoch_resolution_spot

    async def _fetch() -> tuple[float | None, float | None]:
        use_strike = float(strike) if strike > 0 else None
        if use_strike is None:
            use_strike = await asyncio.wait_for(
                fetch_epoch_resolution_spot(
                    symbol,
                    start_unix,
                    uid,
                    secret,
                    feed_ids,
                    lead_delay_s=0.0,
                ),
                timeout=_CHAINLINK_TIMEOUT_S,
            )
        resolution_spot = await asyncio.wait_for(
            fetch_epoch_resolution_spot(
                symbol,
                end_unix,
                uid,
                secret,
                feed_ids,
            ),
            timeout=_CHAINLINK_TIMEOUT_S,
        )
        return use_strike, resolution_spot

    try:
        resolved_strike, resolution_spot = asyncio.run(_fetch())
    except (RuntimeError, asyncio.TimeoutError, OSError):
        try:
            loop = asyncio.new_event_loop()
            try:
                resolved_strike, resolution_spot = loop.run_until_complete(_fetch())
            finally:
                loop.close()
        except (asyncio.TimeoutError, OSError):
            return None
    win = infer_btc_win_outcome(strike=resolved_strike, spot=resolution_spot)
    if win in ("YES", "NO"):
        _CHAINLINK_WIN_CACHE[slug] = win
    return win


def _fill_missing_winners_from_chainlink(
    winners: dict[str, str],
    slug_strikes: dict[str, float],
    *,
    symbol: str,
    settings: Settings,
) -> dict[str, str]:
    """Only fetch Chainlink for slugs not already resolved from jsonl/logs."""
    out = dict(winners)
    for slug, strike in slug_strikes.items():
        if slug in out:
            continue
        if slug in _CHAINLINK_WIN_CACHE:
            out[slug] = _CHAINLINK_WIN_CACHE[slug]
            continue
        corrected = _chainlink_winner_for_slug(
            slug=slug,
            strike=strike,
            symbol=symbol,
            settings=settings,
        )
        if corrected in ("YES", "NO"):
            out[slug] = corrected
    return out


def _latest_logs_mtime(logs_dir: Path) -> float:
    if not logs_dir.is_dir():
        return 0.0
    mtimes = [p.stat().st_mtime for p in logs_dir.glob("polybot5m_*.log") if p.is_file()]
    return max(mtimes) if mtimes else 0.0


def _btc_to_eth_slug(btc_slug: str) -> str:
    return str(btc_slug or "").replace("btc-updown", "eth-updown", 1)


def _btc_slug_from_any(slug: str) -> str:
    s = str(slug or "").strip()
    if "eth-updown" in s:
        return s.replace("eth-updown", "btc-updown", 1)
    return s


def _infer_eth_winner_from_tick(
    *,
    yes_ask: float,
    yes_bid: float,
    no_ask: float,
    no_bid: float,
    last_eth_sms: float | None,
) -> str | None:
    if yes_bid >= 0.9 and yes_bid > no_bid:
        return "YES"
    if no_bid >= 0.9 and no_bid > yes_bid:
        return "NO"
    if yes_ask <= 0.05 and no_ask > 0.5:
        return "NO"
    if no_ask <= 0.05 and yes_ask > 0.5:
        return "YES"
    if last_eth_sms is not None:
        return "YES" if float(last_eth_sms) >= 0 else "NO"
    return None


def _scan_eth_epochs_from_logs(logs_dir: Path) -> tuple[dict[str, str], dict[str, float]]:
    """One pass over monitor logs — eth winner + strike per slug (TTL cache)."""
    cache_key = str(logs_dir.resolve())
    now = time.monotonic()
    cached = _ETH_LOG_CACHE.get(cache_key)
    if cached is not None and now - cached[0] < _ETH_LOG_CACHE_TTL_S:
        return cached[1]

    tick_state: dict[str, dict[str, float | None]] = {}
    strikes: dict[str, float] = {}
    current: str | None = None

    for log_path in sorted(logs_dir.glob("polybot5m_*.log")):
        with open(log_path, encoding="utf-8", errors="replace") as f:
            for raw in f:
                line = raw.strip()
                sm = _ETH_SLUG_RE.search(line)
                if sm:
                    current = sm.group(1)
                    tick_state.setdefault(
                        current,
                        {"yes_ask": 0.0, "yes_bid": 0.0, "no_ask": 0.0, "no_bid": 0.0, "sms": None},
                    )
                    continue
                if current is None:
                    continue
                tm = _ETH_STRIKE_RE.search(line)
                if tm:
                    strikes[current] = float(tm.group(1))
                    continue
                tick_m = _ETH_TICK_RE.search(line)
                if tick_m:
                    ya, yb, na, nb = (float(x) for x in tick_m.groups())
                    st = tick_state[current]
                    st["yes_ask"] = ya
                    st["yes_bid"] = yb
                    st["no_ask"] = na
                    st["no_bid"] = nb
                    continue
                em = _ETH_SMS_RE.search(line)
                if em:
                    tick_state[current]["sms"] = float(em.group(1))

    winners: dict[str, str] = {}
    for slug, st in tick_state.items():
        win = _infer_eth_winner_from_tick(
            yes_ask=float(st["yes_ask"] or 0),
            yes_bid=float(st["yes_bid"] or 0),
            no_ask=float(st["no_ask"] or 0),
            no_bid=float(st["no_bid"] or 0),
            last_eth_sms=st["sms"],
        )
        if win in ("YES", "NO"):
            winners[slug] = win

    result = (winners, strikes)
    _ETH_LOG_CACHE[cache_key] = (now, result)
    return result


def load_eth_strike_from_logs(logs_dir: Path, eth_slug: str) -> float | None:
    _, strikes = _scan_eth_epochs_from_logs(logs_dir)
    return strikes.get(eth_slug)


def _parse_ts(ts: str) -> str:
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return str(ts)


def _parse_since_utc(value: str | datetime | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value).strip()
        if not raw:
            return None
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _buy_time_dt(buy_time: str) -> datetime:
    return datetime.strptime(buy_time, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)


def _paper_result_from_log_replay(
    *,
    bt: dict[str, Any],
    jsonl_path: Path,
    logs_dir: Path,
    since_utc: datetime | None,
) -> dict[str, Any]:
    trades = [{**t, "status": "settled"} for t in bt.get("trades", [])]
    return {
        "mode": "paper_live_nosleep",
        "config": bt.get("config") or {},
        "jsonl_path": str(jsonl_path),
        "logs_dir": str(logs_dir),
        "log_files": bt.get("log_files", 0),
        "run_cycles": bt.get("epochs_parsed", 0),
        "epochs_parsed": bt.get("epochs_parsed", 0),
        "trade_count": len(trades),
        "settled_count": len(trades),
        "pending_count": 0,
        "win_count": bt.get("win_count", 0),
        "win_rate_pct": bt.get("win_rate_pct", 0.0),
        "total_pnl": bt.get("total_pnl", 0.0),
        "since_utc": since_utc.isoformat() if since_utc else None,
        "ignore_sleep": True,
        "updated_at": datetime.now(tz=UTC).isoformat(),
        "trades": trades,
    }


def load_paper_buy1_results(
    *,
    jsonl_path: Path,
    logs_dir: Path,
    settings: Settings | None = None,
    config_path: str = "config/default.yaml",
    since_utc: datetime | str | None = None,
    ignore_sleep: bool = False,
) -> dict[str, Any]:
    """Build dashboard payload from live paper trading_process.jsonl + logs.

    A trade is recorded on BUY1_TRIGGER (strategy signal = fill at trigger ask).
    BUY1_FAIL from paper simulation is ignored for PNL / win-rate.
    """
    cfg_root = settings or load_config(config_path)
    cfg = cfg_root.buy1
    btc_leg = bool(cfg.btc_buy_enable)
    eth_leg = bool(cfg.eth_buy_enable)
    jsonl_path = jsonl_path.resolve()
    logs_dir = logs_dir.resolve()
    since_dt = _parse_since_utc(since_utc)

    if ignore_sleep:
        jsonl_size = jsonl_path.stat().st_size if jsonl_path.is_file() else 0
        jsonl_mtime = jsonl_path.stat().st_mtime if jsonl_path.is_file() else 0.0
        replay_logs = log_files_since(logs_dir, since_dt)
        replay_bytes = sum(p.stat().st_size for p in replay_logs if p.is_file())
        cache_key = (
            f"replay:{logs_dir}:{replay_bytes}:{len(replay_logs)}:"
            f"{jsonl_path}:{jsonl_size}:{int(jsonl_mtime * 1000)}:"
            f"{since_dt.isoformat() if since_dt else ''}"
        )
        now = time.monotonic()
        with _REPLAY_LOCK:
            cached = _RESULT_CACHE.get(cache_key)
            if cached is not None and now - cached[0] < _REPLAY_CACHE_TTL_S:
                return cached[1]
            bt = run_buy1_history_backtest(
                logs_dir,
                settings=cfg_root,
                config_path=config_path,
                jsonl_path=jsonl_path,
                since_utc=since_dt,
                ignore_sleep=True,
            )
            result = _paper_result_from_log_replay(
                bt=bt,
                jsonl_path=jsonl_path,
                logs_dir=logs_dir,
                since_utc=since_dt,
            )
            _RESULT_CACHE[cache_key] = (now, result)
            if len(_RESULT_CACHE) > 16:
                _RESULT_CACHE.clear()
            return result

    jsonl_size = jsonl_path.stat().st_size if jsonl_path.is_file() else 0
    jsonl_mtime = jsonl_path.stat().st_mtime if jsonl_path.is_file() else 0.0
    cache_key = (
        f"{jsonl_path}:{jsonl_size}:{int(jsonl_mtime * 1000)}:"
        f"{since_dt.isoformat() if since_dt else ''}:{ignore_sleep}"
    )
    now = time.monotonic()
    cached = _RESULT_CACHE.get(cache_key)
    if cached is not None and now - cached[0] < _RESULT_CACHE_TTL_S:
        return cached[1]

    triggers: dict[str, dict[str, Any]] = {}
    btc_winners: dict[str, str] = {}
    eth_winners: dict[str, str] = {}
    btc_slug_strikes: dict[str, float] = {}
    eth_slug_strikes: dict[str, float] = {}
    run_cycles: set[int] = set()
    epoch_slugs: set[str] = set()

    if jsonl_path.is_file():
        with open(jsonl_path, encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ev = str(row.get("event") or "")
                slug = str(row.get("slug") or "").strip()
                sym = str(row.get("symbol") or "").lower()
                rc = row.get("run_cycle")
                if rc is not None:
                    run_cycles.add(int(rc))
                if slug:
                    epoch_suffix = _slug_suffix(slug)
                    if epoch_suffix:
                        epoch_slugs.add(epoch_suffix)

                btc_slug_key = _btc_slug_from_any(slug)
                if ev == "BUY1_TRIGGER" and slug:
                    triggers[btc_slug_key] = row
                elif ev == "SLUG_WINNER" and slug:
                    strike_raw = row.get("strike")
                    strike = float(strike_raw) if strike_raw is not None else 0.0
                    res_spot = row.get("resolution_spot")
                    spot = row.get("spot")
                    win = str(row.get("win_outcome") or "").upper()
                    if strike > 0:
                        if sym == "btc":
                            btc_slug_strikes[slug] = strike
                        elif sym == "eth":
                            eth_slug_strikes[slug] = strike
                    if strike > 0 and (res_spot is not None or spot is not None):
                        use_spot = res_spot if res_spot is not None else spot
                        recomputed = infer_btc_win_outcome(strike=strike, spot=use_spot)
                        if recomputed in ("YES", "NO"):
                            win = recomputed
                    if win not in ("YES", "NO"):
                        continue
                    if sym == "btc":
                        btc_winners[slug] = win
                    elif sym == "eth":
                        eth_winners[slug] = win

    trade_slugs = set(triggers.keys())

    eth_winners_from_logs, eth_strikes_from_logs = _scan_eth_epochs_from_logs(logs_dir)
    for slug, win in eth_winners_from_logs.items():
        eth_winners.setdefault(slug, win)
    for slug, strike in eth_strikes_from_logs.items():
        eth_slug_strikes.setdefault(slug, strike)

    if btc_leg:
        btc_winners = _fill_missing_winners_from_chainlink(
            btc_winners,
            {s: btc_slug_strikes.get(s, 0.0) for s in trade_slugs if s not in btc_winners},
            symbol="btc",
            settings=cfg_root,
        )
    if eth_leg:
        eth_need_chainlink: dict[str, float] = {}
        for btc_slug in trade_slugs:
            eth_slug = _btc_to_eth_slug(btc_slug)
            if eth_slug in eth_winners:
                continue
            strike = eth_slug_strikes.get(eth_slug, 0.0)
            if strike <= 0:
                strike = eth_strikes_from_logs.get(eth_slug, 0.0)
            eth_need_chainlink[eth_slug] = strike
        eth_winners = _fill_missing_winners_from_chainlink(
            eth_winners,
            eth_need_chainlink,
            symbol="eth",
            settings=cfg_root,
        )

    trades: list[dict[str, Any]] = []
    for btc_slug in sorted(triggers.keys(), key=lambda s: int(_slug_suffix(s) or 0)):
        trig = triggers.get(btc_slug, {})
        side = str(trig.get("buy_outcome") or trig.get("buy_side") or "").upper()
        if side not in ("YES", "NO"):
            side = str(trig.get("side") or "YES").upper()

        # Per-trigger enable flags (fall back to current config for older logs).
        btc_en = bool(trig.get("btc_buy_enable", btc_leg))
        eth_en = bool(trig.get("eth_buy_enable", eth_leg))
        yes_en = bool(trig.get("yes_buy_enable", cfg.yes_buy_enable))
        no_en = bool(trig.get("no_buy_enable", cfg.no_buy_enable))
        side_enabled = trig.get("side_enabled")
        if side_enabled is None:
            side_enabled = (side == "YES" and yes_en) or (side == "NO" and no_en)
        # Only count epochs where an actual order was placed on an enabled leg.
        # A trigger detected on a disabled side (e.g. YES while only NO is enabled)
        # logs the signal but never buys — it must not appear as a trade.
        if not (bool(side_enabled) and (btc_en or eth_en)):
            continue

        eth_slug = _btc_to_eth_slug(btc_slug)
        btc_ask = float(trig.get("btc_ask") or 0)
        eth_ask = float(trig.get("eth_ask") or 0)
        shares = float(trig.get("shares") or cfg.shares)
        ts = str(trig.get("ts_utc") or "")
        epoch_end = _epoch_end_from_slug(btc_slug)
        time_str = epoch_end.isoformat() if epoch_end else ""

        btc_win = btc_winners.get(btc_slug) if btc_en else None
        eth_win = eth_winners.get(eth_slug) if eth_en else None

        # Settle once every ENABLED leg has a resolved winner.
        have_btc = (not btc_en) or (btc_win in ("YES", "NO"))
        have_eth = (not eth_en) or (eth_win in ("YES", "NO"))
        pnl: float | None = None
        if have_btc and have_eth and side in ("YES", "NO"):
            pnl = 0.0
            if btc_en:
                pnl += _leg_pnl(side=side, win=btc_win, best_ask=btc_ask, shares=shares)
            if eth_en:
                pnl += _leg_pnl(side=side, win=eth_win, best_ask=eth_ask, shares=shares)
            pnl = round(pnl, 2)

        display_status = "settled" if pnl is not None else "pending"

        trades.append(
            {
                "no": 0,
                "btc_slug": btc_slug,
                "eth_slug": eth_slug if eth_en else "—",
                "time": time_str,
                "buy_time": _parse_ts(ts),
                "side": side,
                "btc_best_ask": round(btc_ask, 4) if btc_en else 0.0,
                "eth_best_ask": round(eth_ask, 4) if eth_en else 0.0,
                "btc_shares": shares if btc_en else 0.0,
                "eth_shares": shares if eth_en else 0.0,
                "btc_win_token": (btc_win or "—") if btc_en else "—",
                "eth_win_token": (eth_win or "—") if eth_en else "—",
                "pnl": pnl,
                "status": display_status,
            }
        )

    for i, t in enumerate(trades, start=1):
        t["no"] = i

    if since_dt is not None:
        trades = [t for t in trades if _buy_time_dt(t["buy_time"]) >= since_dt]
        for i, t in enumerate(trades, start=1):
            t["no"] = i

    settled = [t for t in trades if t["status"] == "settled"]
    pending_count = sum(1 for t in trades if t["status"] == "pending")
    win_count = sum(1 for t in settled if float(t["pnl"]) > 0)
    total_pnl = round(sum(float(t["pnl"]) for t in settled), 2)
    trade_count = len(trades)
    win_rate = round(100.0 * win_count / len(settled), 2) if settled else 0.0

    log_files = list(logs_dir.glob("polybot5m_*.log")) if logs_dir.is_dir() else []

    result: dict[str, Any] = {
        "mode": "paper_live",
        "config": cfg.model_dump(),
        "legs": {"btc": btc_leg, "eth": eth_leg},
        "buy_sides": {"yes": bool(cfg.yes_buy_enable), "no": bool(cfg.no_buy_enable)},
        "jsonl_path": str(jsonl_path),
        "logs_dir": str(logs_dir),
        "log_files": len(log_files),
        "run_cycles": len(run_cycles),
        "epochs_parsed": len(epoch_slugs),
        "trade_count": trade_count,
        "settled_count": len(settled),
        "pending_count": pending_count,
        "win_count": win_count,
        "win_rate_pct": win_rate,
        "total_pnl": total_pnl,
        "since_utc": since_dt.isoformat() if since_dt else None,
        "ignore_sleep": False,
        "updated_at": datetime.fromtimestamp(jsonl_mtime, tz=UTC).isoformat() if jsonl_mtime else None,
        "trades": [
            {
                **t,
                "pnl": round(float(t["pnl"]), 2) if t["pnl"] is not None else None,
            }
            for t in trades
        ],
    }
    _RESULT_CACHE[cache_key] = (now, result)
    if len(_RESULT_CACHE) > 16:
        _RESULT_CACHE.clear()
    return result
