"""Backtest hug buy1 on archived monitor logs + trading_process.jsonl."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from polybot5m.config import Buy1Config, Settings, load_config
from polybot5m.execution.buy1_sms import Buy1SmsSnapshot, buy1_sms_filters_pass
from polybot5m.execution.buy1_sleep import buy1_in_sleep_window

_EPOCH_END_RE = re.compile(r"CYCLE\s+\d+\s+epoch_end=([^\n]+)")
_SLUG_RE = re.compile(r"\[(btc|eth)/5m\]\s+slug=(\S+)")
_T_MINUS_RE = re.compile(r"⏰t_minus=([\d.]+)s")
_MARKET_TICK_RE = re.compile(
    r"\[(btc|eth)/5m\]\s+\[MARKET_TICK\]\s+"
    r"🟢YES best_ask=([\d.]+) best_bid=([\d.]+)\s+"
    r"🔴NO best_ask=([\d.]+) best_bid=([\d.]+)"
)
_BTC_SMS_RE = re.compile(
    r"\[btc/5m\]\s+\[STRIKE_SPOT\].*spot_minus_strike_btc=([-\d.]+).*averge_spot_minus_btc=([-\d.]+)"
)
_ETH_SMS_RE = re.compile(r"\[eth/5m\]\s+\[STRIKE_SPOT\].*spot_minus_strike_eth=([-\d.]+)")
_WAVE_BTC_EXTREMA_RE = re.compile(
    r"max_spot_minus_strike_btc\s*=\s*([-\d.]+).*min_spot_minus_strike_btc\s*=\s*([-\d.]+)"
)
_SLUG_SUFFIX_RE = re.compile(r"-(\d+)$")


@dataclass
class WaveTick:
    t_minus: float
    btc_yes_ask: float = 0.0
    btc_no_ask: float = 0.0
    eth_yes_ask: float = 0.0
    eth_no_ask: float = 0.0
    btc_yes_bid: float = 0.0
    btc_no_bid: float = 0.0
    eth_yes_bid: float = 0.0
    eth_no_bid: float = 0.0
    spot_minus_strike_btc: float | None = None
    averge_spot_minus_btc: float | None = None
    max_spot_minus_strike_btc: float | None = None
    min_spot_minus_strike_btc: float | None = None
    spot_minus_strike_eth: float | None = None
    eth_sms: float | None = None


@dataclass
class EpochRecord:
    slug_suffix: str
    btc_slug: str = ""
    eth_slug: str = ""
    epoch_end: datetime | None = None
    ticks: list[WaveTick] = field(default_factory=list)
    btc_winner: str | None = None
    eth_winner: str | None = None
    last_eth_sms: float | None = None
    source_log: str = ""


@dataclass
class Buy1Trade:
    no: int
    btc_slug: str
    eth_slug: str
    time: str
    buy_time: str
    side: str
    btc_best_ask: float
    eth_best_ask: float
    btc_shares: float
    eth_shares: float
    btc_win_token: str
    eth_win_token: str
    pnl: float
    pnl_gross: float = 0.0
    fee_usdc: float = 0.0
    trigger_t_minus: float = 0.0
    fill_t_minus: float = 0.0
    latency_s: float = 0.0

    def to_row(self) -> dict[str, Any]:
        return {
            "no": self.no,
            "btc_slug": self.btc_slug,
            "eth_slug": self.eth_slug,
            "time": self.time,
            "buy_time": self.buy_time,
            "side": self.side,
            "btc_best_ask": self.btc_best_ask,
            "eth_best_ask": self.eth_best_ask,
            "btc_shares": self.btc_shares,
            "eth_shares": self.eth_shares,
            "btc_win_token": self.btc_win_token,
            "eth_win_token": self.eth_win_token,
            "pnl": round(self.pnl, 2),
            "pnl_gross": round(self.pnl_gross, 2),
            "fee_usdc": round(self.fee_usdc, 5),
            "trigger_t_minus": round(self.trigger_t_minus, 3),
            "fill_t_minus": round(self.fill_t_minus, 3),
            "latency_s": self.latency_s,
        }


def _slug_suffix(slug: str) -> str:
    m = _SLUG_SUFFIX_RE.search(str(slug or "").strip())
    return m.group(1) if m else ""


def _epoch_end_from_slug(slug: str, *, interval_s: int = 300) -> datetime | None:
    suffix = _slug_suffix(slug)
    if not suffix:
        return None
    try:
        start = int(suffix)
    except ValueError:
        return None
    return datetime.fromtimestamp(start + interval_s, tz=UTC)


def _in_range(value: float, lo: float, hi: float) -> bool:
    if value <= 0:
        return False
    return float(lo) <= float(value) <= float(hi)


def load_btc_winners_from_jsonl(jsonl_path: Path) -> dict[str, str]:
    return _load_slug_winners_from_jsonl(jsonl_path, symbol="btc")


def load_eth_winners_from_jsonl(jsonl_path: Path) -> dict[str, str]:
    return _load_slug_winners_from_jsonl(jsonl_path, symbol="eth")


def _load_slug_winners_from_jsonl(jsonl_path: Path, *, symbol: str) -> dict[str, str]:
    from polybot5m.trading_process_log import infer_btc_win_outcome

    winners: dict[str, str] = {}
    if not jsonl_path.is_file():
        return winners
    sym = str(symbol).lower().strip()
    with open(jsonl_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if str(row.get("event") or "") != "SLUG_WINNER":
                continue
            row_sym = str(row.get("symbol") or "").lower().strip()
            if row_sym and row_sym != sym:
                continue
            slug = str(row.get("slug") or "").strip()
            if not slug:
                continue
            if row_sym == "" and sym == "eth" and not slug.startswith("eth-"):
                continue
            if row_sym == "" and sym == "btc" and not slug.startswith("btc-"):
                continue
            strike = row.get("strike")
            spot = row.get("spot")
            win = str(row.get("win_outcome") or "").upper()
            if strike is not None and spot is not None:
                recomputed = infer_btc_win_outcome(strike=strike, spot=spot)
                if recomputed in ("YES", "NO"):
                    winners[slug] = recomputed
                    continue
            if win in ("YES", "NO"):
                winners[slug] = win
    return winners


def _infer_eth_winner(epoch: EpochRecord) -> str | None:
    if epoch.ticks:
        last = min(epoch.ticks, key=lambda t: t.t_minus)
        if last.eth_yes_bid >= 0.9 and last.eth_yes_bid > last.eth_no_bid:
            return "YES"
        if last.eth_no_bid >= 0.9 and last.eth_no_bid > last.eth_yes_bid:
            return "NO"
        if last.eth_yes_ask <= 0.05 and last.eth_no_ask > 0.5:
            return "NO"
        if last.eth_no_ask <= 0.05 and last.eth_yes_ask > 0.5:
            return "YES"
    if epoch.last_eth_sms is not None:
        return "YES" if float(epoch.last_eth_sms) >= 0 else "NO"
    return None


def _parse_log_file(path: Path, epochs: dict[str, EpochRecord]) -> None:
    current_epoch_end: datetime | None = None
    current_t_minus: float | None = None
    current_tick: WaveTick | None = None
    slug_by_sym: dict[str, str] = {}

    def _flush_tick() -> None:
        nonlocal current_tick, current_t_minus
        if current_tick is None or current_t_minus is None:
            current_tick = None
            return
        suffix = _slug_suffix(slug_by_sym.get("btc", ""))
        if not suffix:
            current_tick = None
            return
        rec = epochs.setdefault(suffix, EpochRecord(slug_suffix=suffix, source_log=path.name))
        rec.btc_slug = slug_by_sym.get("btc", rec.btc_slug)
        rec.eth_slug = slug_by_sym.get("eth", rec.eth_slug)
        if current_epoch_end is not None:
            rec.epoch_end = current_epoch_end
        rec.ticks.append(current_tick)
        if len(rec.ticks) > 8000:
            rec.ticks = rec.ticks[-4000:]
        if current_tick.eth_sms is not None:
            rec.last_eth_sms = current_tick.eth_sms
        if current_tick.spot_minus_strike_eth is not None:
            rec.last_eth_sms = current_tick.spot_minus_strike_eth
        if not rec.source_log:
            rec.source_log = path.name
        current_tick = None

    with open(path, encoding="utf-8", errors="replace") as logf:
        for raw_line in logf:
            line = raw_line.strip()
            m_end = _EPOCH_END_RE.search(line)
            if m_end:
                _flush_tick()
                slug_by_sym.clear()
                try:
                    current_epoch_end = datetime.fromisoformat(m_end.group(1).replace("Z", "+00:00"))
                except ValueError:
                    current_epoch_end = None
                continue

            m_slug = _SLUG_RE.search(line)
            if m_slug:
                slug_by_sym[m_slug.group(1)] = m_slug.group(2)
                suffix = _slug_suffix(m_slug.group(2))
                if suffix:
                    rec = epochs.setdefault(suffix, EpochRecord(slug_suffix=suffix, source_log=path.name))
                    if m_slug.group(1) == "btc":
                        rec.btc_slug = m_slug.group(2)
                    else:
                        rec.eth_slug = m_slug.group(2)
                    if current_epoch_end is not None:
                        rec.epoch_end = current_epoch_end
                continue

            m_tm = _T_MINUS_RE.search(line)
            if m_tm:
                _flush_tick()
                current_t_minus = float(m_tm.group(1))
                current_tick = WaveTick(t_minus=current_t_minus)
                em = _WAVE_BTC_EXTREMA_RE.search(line)
                if em:
                    current_tick.max_spot_minus_strike_btc = float(em.group(1))
                    current_tick.min_spot_minus_strike_btc = float(em.group(2))
                continue

            m_btc_sms = _BTC_SMS_RE.search(line)
            if m_btc_sms and current_tick is not None:
                try:
                    current_tick.spot_minus_strike_btc = float(m_btc_sms.group(1))
                    current_tick.averge_spot_minus_btc = float(m_btc_sms.group(2))
                except ValueError:
                    pass
                continue

            m_eth = _ETH_SMS_RE.search(line)
            if m_eth and current_tick is not None:
                try:
                    current_tick.spot_minus_strike_eth = float(m_eth.group(1))
                    current_tick.eth_sms = current_tick.spot_minus_strike_eth
                except ValueError:
                    pass
                continue

            m_tick = _MARKET_TICK_RE.search(line)
            if m_tick and current_tick is not None:
                sym, ya, yb, na, nb = m_tick.groups()
                ya_f, yb_f, na_f, nb_f = float(ya), float(yb), float(na), float(nb)
                if sym == "btc":
                    current_tick.btc_yes_ask = ya_f
                    current_tick.btc_yes_bid = yb_f
                    current_tick.btc_no_ask = na_f
                    current_tick.btc_no_bid = nb_f
                else:
                    current_tick.eth_yes_ask = ya_f
                    current_tick.eth_yes_bid = yb_f
                    current_tick.eth_no_ask = na_f
                    current_tick.eth_no_bid = nb_f
                continue

    _flush_tick()


def _merge_epoch_batch(merged: dict[str, EpochRecord], batch: dict[str, EpochRecord]) -> None:
    for suffix, rec in batch.items():
        prev = merged.get(suffix)
        if prev is None or len(rec.ticks) > len(prev.ticks):
            merged[suffix] = rec


def load_epochs_from_logs(
    history_dir: Path,
    *,
    since_utc: datetime | None = None,
    log_files: list[Path] | None = None,
) -> dict[str, EpochRecord]:
    paths = log_files if log_files is not None else log_files_since(history_dir, since_utc)
    min_suffix = min_slug_suffix(since_utc) if since_utc else 0
    merged: dict[str, EpochRecord] = {}
    for log_path in paths:
        batch: dict[str, EpochRecord] = {}
        _parse_log_file(log_path, batch)
        batch = _dedupe_epochs(batch)
        if min_suffix > 0:
            batch = {k: v for k, v in batch.items() if k.isdigit() and int(k) >= min_suffix}
        _merge_epoch_batch(merged, batch)
    return merged


def log_files_since(history_dir: Path, since_utc: datetime | None) -> list[Path]:
    all_files = sorted(history_dir.glob("polybot5m_*.log"))
    if since_utc is None:
        return all_files
    min_prefix = f"polybot5m_{since_utc.astimezone(UTC).strftime('%Y%m%d')}"
    return [p for p in all_files if p.name >= min_prefix]


def min_slug_suffix(since_utc: datetime) -> int:
    ts = int(since_utc.astimezone(UTC).timestamp())
    return (ts // 300) * 300


def _dedupe_epochs(epochs: dict[str, EpochRecord]) -> dict[str, EpochRecord]:
    out: dict[str, EpochRecord] = {}
    for suffix, rec in epochs.items():
        if not rec.btc_slug or not rec.eth_slug:
            continue
        if not rec.ticks:
            continue
        prev = out.get(suffix)
        if prev is None or len(rec.ticks) > len(prev.ticks):
            out[suffix] = rec
    return out


def _in_window(t_minus: float, cfg: Buy1Config) -> bool:
    return float(cfg.trigger_time_end_sec) <= float(t_minus) <= float(cfg.trigger_time_start_sec)


def _detect_side(tick: WaveTick, cfg: Buy1Config) -> str | None:
    btc_lo = float(cfg.btc_ask_min)
    btc_hi = float(cfg.btc_ask_max)
    eth_lo = float(cfg.eth_ask_min)
    eth_hi = float(cfg.eth_ask_max)

    yes_btc = _in_range(tick.btc_yes_ask, btc_lo, btc_hi)
    no_btc = _in_range(tick.btc_no_ask, btc_lo, btc_hi)
    if yes_btc and no_btc:
        return None
    if yes_btc and _in_range(tick.eth_yes_ask, eth_lo, eth_hi):
        return "YES"
    if no_btc and _in_range(tick.eth_no_ask, eth_lo, eth_hi):
        return "NO"
    return None


def _sms_snapshot(tick: WaveTick) -> Buy1SmsSnapshot:
    eth = tick.spot_minus_strike_eth if tick.spot_minus_strike_eth is not None else tick.eth_sms
    return Buy1SmsSnapshot(
        spot_minus_strike_btc=tick.spot_minus_strike_btc,
        averge_spot_minus_btc=tick.averge_spot_minus_btc,
        max_spot_minus_strike_btc=tick.max_spot_minus_strike_btc,
        min_spot_minus_strike_btc=tick.min_spot_minus_strike_btc,
        spot_minus_strike_eth=eth,
    )


def polymarket_crypto_taker_fee(shares: float, price: float, *, fee_rate: float = 0.07) -> float:
    """Polymarket crypto taker fee: C × feeRate × p × (1-p), rounded to 5 decimals."""
    if shares <= 0 or price <= 0 or price >= 1 or fee_rate <= 0:
        return 0.0
    fee = float(shares) * float(fee_rate) * float(price) * (1.0 - float(price))
    fee = round(fee, 5)
    if fee <= 0:
        return 0.0
    if fee < 0.00001:
        return 0.00001
    return fee


def _fill_tick_at_latency(ticks: list[WaveTick], trigger: WaveTick, latency_s: float) -> WaveTick:
    """Pick the tick closest to trigger time minus latency (fill happens later → lower t_minus)."""
    if latency_s <= 0 or not ticks:
        return trigger
    target = float(trigger.t_minus) - float(latency_s)
    candidates = [
        t
        for t in ticks
        if t.t_minus <= float(trigger.t_minus) and t.btc_yes_ask > 0 and t.eth_yes_ask > 0
    ]
    if not candidates:
        return trigger
    return min(candidates, key=lambda t: abs(t.t_minus - target))


def _leg_pnl(
    *,
    side: str,
    win: str,
    best_ask: float,
    shares: float,
    fee_rate: float = 0.0,
) -> tuple[float, float]:
    """Return (net_pnl, fee_usdc) for one leg."""
    fee = polymarket_crypto_taker_fee(shares, best_ask, fee_rate=fee_rate) if fee_rate > 0 else 0.0
    cost = float(best_ask) * float(shares) + fee
    if side == win:
        return float(shares) - cost, fee
    return 0.0 - cost, fee


def _compute_pnl(
    *,
    side: str,
    shares: float,
    btc_best_ask: float,
    eth_best_ask: float,
    btc_winner: str,
    eth_winner: str,
    cfg: Buy1Config,
    fee_rate: float = 0.0,
) -> tuple[float, float, float]:
    """Return (net_pnl, gross_pnl, total_fee_usdc)."""
    pnl = 0.0
    gross = 0.0
    fees = 0.0
    if cfg.btc_buy_enable:
        net, fee = _leg_pnl(
            side=side, win=btc_winner, best_ask=btc_best_ask, shares=shares, fee_rate=fee_rate
        )
        pnl += net
        fees += fee
        gross += _leg_pnl(side=side, win=btc_winner, best_ask=btc_best_ask, shares=shares, fee_rate=0.0)[0]
    if cfg.eth_buy_enable:
        net, fee = _leg_pnl(
            side=side, win=eth_winner, best_ask=eth_best_ask, shares=shares, fee_rate=fee_rate
        )
        pnl += net
        fees += fee
        gross += _leg_pnl(side=side, win=eth_winner, best_ask=eth_best_ask, shares=shares, fee_rate=0.0)[0]
    return round(pnl, 2), round(gross, 2), round(fees, 5)


def simulate_buy1_epoch(
    epoch: EpochRecord,
    cfg: Buy1Config,
    *,
    latency_s: float = 0.0,
    fee_rate: float = 0.0,
) -> Buy1Trade | None:
    if not cfg.enabled:
        return None
    if not epoch.btc_winner or not epoch.eth_winner:
        return None
    epoch_end = epoch.epoch_end or _epoch_end_from_slug(epoch.btc_slug)
    if epoch_end is None:
        return None

    window_ticks = [
        t
        for t in epoch.ticks
        if _in_window(t.t_minus, cfg)
        and t.btc_yes_ask > 0
        and t.eth_yes_ask > 0
    ]
    window_ticks.sort(key=lambda t: -t.t_minus)

    need = max(1, int(cfg.monitoring_cycles))
    confirm_cycles = 0
    confirm_outcome = ""

    for tick in window_ticks:
        buy_dt = epoch_end - timedelta(seconds=float(tick.t_minus))
        if buy1_in_sleep_window(cfg, buy_dt):
            confirm_cycles = 0
            confirm_outcome = ""
            continue
        outcome = _detect_side(tick, cfg)
        if outcome is None:
            confirm_cycles = 0
            confirm_outcome = ""
            continue
        if not buy1_sms_filters_pass(cfg, outcome, _sms_snapshot(tick)):
            confirm_cycles = 0
            confirm_outcome = ""
            continue
        if outcome != confirm_outcome:
            confirm_outcome = outcome
            confirm_cycles = 1
        else:
            confirm_cycles += 1
        if confirm_cycles < need:
            continue

        side = outcome
        side_enabled = (side == "YES" and cfg.yes_buy_enable) or (side == "NO" and cfg.no_buy_enable)
        if not side_enabled:
            return None
        fill_tick = _fill_tick_at_latency(epoch.ticks, tick, latency_s)
        btc_ask = fill_tick.btc_yes_ask if side == "YES" else fill_tick.btc_no_ask
        eth_ask = fill_tick.eth_yes_ask if side == "YES" else fill_tick.eth_no_ask
        buy_dt = epoch_end - timedelta(seconds=float(fill_tick.t_minus))
        shares = float(cfg.shares)
        pnl, pnl_gross, fee_usdc = _compute_pnl(
            side=side,
            shares=shares,
            btc_best_ask=btc_ask,
            eth_best_ask=eth_ask,
            btc_winner=epoch.btc_winner,
            eth_winner=epoch.eth_winner,
            cfg=cfg,
            fee_rate=fee_rate,
        )
        return Buy1Trade(
            no=0,
            btc_slug=epoch.btc_slug,
            eth_slug=epoch.eth_slug,
            time=epoch_end.isoformat(),
            buy_time=buy_dt.strftime("%Y-%m-%d %H:%M:%S"),
            side=side,
            btc_best_ask=round(btc_ask, 4),
            eth_best_ask=round(eth_ask, 4),
            btc_shares=shares if cfg.btc_buy_enable else 0.0,
            eth_shares=shares if cfg.eth_buy_enable else 0.0,
            btc_win_token=epoch.btc_winner,
            eth_win_token=epoch.eth_winner,
            pnl=pnl,
            pnl_gross=pnl_gross,
            fee_usdc=fee_usdc,
            trigger_t_minus=float(tick.t_minus),
            fill_t_minus=float(fill_tick.t_minus),
            latency_s=float(latency_s),
        )
    return None


def _buy_time_dt(buy_time: str) -> datetime:
    return datetime.strptime(buy_time, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)


def run_buy1_history_backtest(
    history_dir: Path,
    *,
    settings: Settings | None = None,
    config_path: str = "config/default.yaml",
    jsonl_path: Path | None = None,
    since_utc: datetime | None = None,
    ignore_sleep: bool = False,
) -> dict[str, Any]:
    cfg_root = settings or load_config(config_path)
    cfg = cfg_root.buy1.model_copy()
    bt_cfg = cfg_root.backtest.buy1
    latency_s = float(bt_cfg.latency_s)
    fee_rate = float(bt_cfg.crypto_taker_fee_rate)
    if ignore_sleep:
        cfg = cfg.model_copy(update={"sleep_enabled": False})
    history_dir = history_dir.resolve()

    log_files = log_files_since(history_dir, since_utc)
    epochs: dict[str, EpochRecord] = load_epochs_from_logs(
        history_dir,
        since_utc=since_utc,
        log_files=log_files,
    )

    winners_jsonl = (jsonl_path or (history_dir / "trading_process.jsonl")).resolve()
    btc_winners = load_btc_winners_from_jsonl(winners_jsonl)
    eth_winners = load_eth_winners_from_jsonl(winners_jsonl)
    for suffix, rec in epochs.items():
        if rec.btc_slug in btc_winners:
            rec.btc_winner = btc_winners[rec.btc_slug]
        if rec.eth_slug in eth_winners:
            rec.eth_winner = eth_winners[rec.eth_slug]
        if rec.eth_winner is None:
            rec.eth_winner = _infer_eth_winner(rec)

    trades: list[Buy1Trade] = []
    for suffix in sorted(epochs.keys(), key=lambda s: int(s) if s.isdigit() else 0):
        trade = simulate_buy1_epoch(epochs[suffix], cfg, latency_s=latency_s, fee_rate=fee_rate)
        if trade is None:
            continue
        if since_utc is not None and _buy_time_dt(trade.buy_time) < since_utc:
            continue
        trades.append(trade)

    for i, t in enumerate(trades, start=1):
        t.no = i

    win_count = sum(1 for t in trades if t.pnl > 0)
    total_pnl = round(sum(t.pnl for t in trades), 2)
    total_pnl_gross = round(sum(t.pnl_gross for t in trades), 2)
    total_fees = round(sum(t.fee_usdc for t in trades), 5)
    win_rate = round(100.0 * win_count / len(trades), 2) if trades else 0.0

    return {
        "config": cfg.model_dump(),
        "backtest": {
            "latency_s": latency_s,
            "crypto_taker_fee_rate": fee_rate,
            "fee_formula": "C × rate × p × (1-p)",
        },
        "history_dir": str(history_dir),
        "log_files": len(log_files),
        "epochs_parsed": len(epochs),
        "trade_count": len(trades),
        "win_count": win_count,
        "win_rate_pct": win_rate,
        "total_pnl": total_pnl,
        "total_pnl_gross": total_pnl_gross,
        "total_fees_usdc": total_fees,
        "since_utc": since_utc.isoformat() if since_utc else None,
        "ignore_sleep": ignore_sleep,
        "trades": [t.to_row() for t in trades],
    }


def write_backtest_json(result: dict[str, Any], out_path: Path) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    return out_path
