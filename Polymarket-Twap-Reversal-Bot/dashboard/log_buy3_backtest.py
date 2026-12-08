"""Replay Buy3 from polybot5m stdout logs (MARKET_TICK + strike/spot)."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from polybot5m.buy3_logic import Buy3Config  # noqa: E402
from polybot5m.config import load_config  # noqa: E402

from load_buy1_table import (  # noqa: E402
    BUY1_TABLE_COLUMNS,
    _build_row,
    _format_b1_t_m_s,
    _replay_slug_ticks,
    _target_label,
    compute_buy1_stats,
)

SLUG_RE = re.compile(r"\[eth/5m\] slug=(eth-updown-5m-\d+)")
T_MINUS_RE = re.compile(r"⏰5min_t_minus=([\d.]+)s")
ETH_STRIKE_RE = re.compile(
    r"\[eth/5m\] \[STRIKE_SPOT\] target=([\d.]+).*?spot_minus_strike_eth=([-\d.]+)"
)
MARKET_TICK_RE = re.compile(
    r"\[eth/5m\] \[MARKET_TICK\] 🟢YES best_ask=([\d.]+) best_bid=([\d.]+) "
    r"🔴NO best_ask=([\d.]+) best_bid=([\d.]+)"
)
MONITOR_END_RE = re.compile(r"\[eth/5m\] \[MONITOR_END\]")


def buy3_config_from_yaml(config_path: str | Path | None = None) -> Buy3Config:
    path = Path(config_path or ROOT / "config" / "default.yaml")
    settings = load_config(str(path))
    lm = settings.liquidity_maker
    return Buy3Config(
        enabled=True,
        t_minus_max_s=float(lm.buy3_t_minus_max_s),
        t_minus_min_s=float(lm.buy3_t_minus_min_s),
        spot_abs_max=float(lm.buy3_spot_abs_max),
        rising_ask_ticks=int(lm.buy3_rising_ask_ticks),
        spread_lookback_ticks=int(lm.buy3_spread_lookback_ticks),
        max_spread=float(lm.buy3_max_spread),
        min_best_ask=float(lm.buy3_min_best_ask),
        limit_price=float(lm.buy3_limit_price),
        size_shares=float(lm.buy3_size_shares),
        max_buys_per_slug=int(lm.buy3_max_buys_per_slug),
        symbol=str(lm.buy3_symbol).strip().lower(),
        epoch=str(lm.buy3_epoch).strip().lower(),
    )


def _infer_win_outcome(*, strike: float | None, sms: float | None) -> str | None:
    if strike is None or sms is None:
        return None
    try:
        st = float(strike)
        delta = float(sms)
    except (TypeError, ValueError):
        return None
    if st <= 0:
        return None
    return "YES" if delta >= 0.0 else "NO"


class _SlugSession:
    __slots__ = ("slug", "ticks", "last_bid_yes", "last_bid_no", "last_strike", "last_sms")

    def __init__(self, slug: str) -> None:
        self.slug = slug
        self.ticks: list[dict[str, Any]] = []
        self.last_bid_yes: float | None = None
        self.last_bid_no: float | None = None
        self.last_strike: float | None = None
        self.last_sms: float | None = None


def parse_eth_log_sessions(path: Path) -> dict[str, _SlugSession]:
    """Scan one stdout log; return slug -> ticks + resolution fields."""
    sessions: dict[str, _SlugSession] = {}
    current_slug: str | None = None
    current_t_minus: float | None = None
    pending_sms: float | None = None
    log_name = path.name

    with path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            slug_match = SLUG_RE.search(line)
            if slug_match:
                current_slug = slug_match.group(1)
                sessions.setdefault(current_slug, _SlugSession(current_slug))
                continue

            t_match = T_MINUS_RE.search(line)
            if t_match:
                current_t_minus = float(t_match.group(1))
                continue

            strike_match = ETH_STRIKE_RE.search(line)
            if strike_match and current_slug is not None:
                pending_sms = float(strike_match.group(2))
                sess = sessions[current_slug]
                sess.last_strike = float(strike_match.group(1))
                sess.last_sms = pending_sms
                continue

            tick_match = MARKET_TICK_RE.search(line)
            if tick_match and current_slug is not None and current_t_minus is not None:
                sess = sessions[current_slug]
                ask_yes = float(tick_match.group(1))
                bid_yes = float(tick_match.group(2))
                ask_no = float(tick_match.group(3))
                bid_no = float(tick_match.group(4))
                sess.ticks.append(
                    {
                        "t_minus_s": current_t_minus,
                        "bid_yes": bid_yes,
                        "bid_no": bid_no,
                        "ask_yes": ask_yes,
                        "ask_no": ask_no,
                        "spot_minus_strike": pending_sms,
                        "log_file": log_name,
                    }
                )
                sess.last_bid_yes = bid_yes
                sess.last_bid_no = bid_no
                continue

            if MONITOR_END_RE.search(line):
                current_slug = None
                current_t_minus = None
                pending_sms = None

    return sessions


def load_buy3_backtest_from_logs(
    log_paths: list[str | Path],
    *,
    buy3_cfg: Buy3Config | None = None,
    config_path: str | Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Replay Buy3 on ETH 5m slugs parsed from stdout monitor logs."""
    cfg = buy3_cfg or buy3_config_from_yaml(config_path)
    merged: dict[str, _SlugSession] = {}

    for raw in log_paths:
        path = Path(raw).expanduser().resolve()
        if not path.is_file():
            continue
        for slug, sess in parse_eth_log_sessions(path).items():
            if slug not in merged:
                merged[slug] = sess
                continue
            dst = merged[slug]
            dst.ticks.extend(sess.ticks)
            if sess.last_bid_yes is not None:
                dst.last_bid_yes = sess.last_bid_yes
            if sess.last_bid_no is not None:
                dst.last_bid_no = sess.last_bid_no
            if sess.last_strike is not None:
                dst.last_strike = sess.last_strike
            if sess.last_sms is not None:
                dst.last_sms = sess.last_sms

    rows: list[dict[str, Any]] = []
    slugs_with_ticks = 0
    last5_ticks = 0
    for slug, sess in merged.items():
        if not sess.ticks:
            continue
        slugs_with_ticks += 1
        last5_ticks += sum(
            1 for t in sess.ticks if 0 < float(t.get("t_minus_s") or 0) <= cfg.t_minus_max_s
        )
        replay = _replay_slug_ticks(slug, sess.ticks, cfg=cfg, kind="buy3")
        if replay is None:
            continue
        win = _infer_win_outcome(strike=sess.last_strike, sms=sess.last_sms)
        last_tick = None
        if sess.last_bid_yes is not None or sess.last_bid_no is not None:
            last_tick = {
                "btc_yes_best_bid": sess.last_bid_yes,
                "btc_no_best_bid": sess.last_bid_no,
            }
        row = _build_row(
            slug=slug,
            source="backtest",
            buy1=replay,
            last_tick=last_tick,
            win_outcome=win,
        )
        log_files = sorted({str(t.get("log_file") or "") for t in sess.ticks if t.get("log_file")})
        payload = {col: row.get(col) for col in BUY1_TABLE_COLUMNS} | {
            "source": row["source"],
            "log_file": log_files[0] if len(log_files) == 1 else ",".join(log_files),
        }
        rows.append(payload)

    rows.sort(key=lambda r: int(str(r.get("slug") or "0").rsplit("-", 1)[-1]), reverse=True)
    scan = {
        "slugs_total": len(merged),
        "slugs_with_ticks": slugs_with_ticks,
        "last5_ticks": last5_ticks,
        "log_files": [str(Path(p).name) for p in log_paths],
        "buy3_config": cfg.__dict__,
    }
    return rows, scan


def compute_buy3_backtest_stats(
    rows: list[dict[str, Any]],
    *,
    scan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    stats = compute_buy1_stats(rows)
    stats["live_count"] = 0
    stats["backtest_count"] = len(rows)
    if scan:
        stats.update(
            {
                "slugs_total": scan.get("slugs_total", 0),
                "slugs_with_ticks": scan.get("slugs_with_ticks", 0),
                "last5_ticks": scan.get("last5_ticks", 0),
                "log_files": scan.get("log_files", []),
            }
        )
    return stats


def _format_config_summary(cfg: Buy3Config) -> str:
    return (
        f"t=({cfg.t_minus_min_s:g},{cfg.t_minus_max_s:g}]s "
        f"|sms|<{cfg.spot_abs_max:g} rise={cfg.rising_ask_ticks} "
        f"spread<{cfg.max_spread:g}x{cfg.spread_lookback_ticks} "
        f"ask>={cfg.min_best_ask:g} px={cfg.limit_price:.2f} sz={cfg.size_shares:g}"
    )


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Buy3 backtest from polybot5m stdout logs")
    parser.add_argument(
        "logs",
        nargs="+",
        type=Path,
        help="polybot5m_*.log files to replay",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=ROOT / "config" / "default.yaml",
        help="YAML config for buy3_* params",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Optional path to write backtest rows + stats JSON",
    )
    args = parser.parse_args(argv)

    cfg = buy3_config_from_yaml(args.config)
    rows, scan = load_buy3_backtest_from_logs(args.logs, buy3_cfg=cfg, config_path=args.config)
    stats = compute_buy3_backtest_stats(rows, scan=scan)

    print(f"Buy3 config: {_format_config_summary(cfg)}")
    print(f"Logs: {len(args.logs)} file(s)")
    print(f"Slugs scanned: {stats.get('slugs_with_ticks', 0)}/{stats.get('slugs_total', 0)}")
    print(f"Last-{cfg.t_minus_max_s:g}s ticks: {stats.get('last5_ticks', 0)}")
    print(f"Trades: {stats['row_count']}  Resolved: {stats['resolved_count']}")
    if stats.get("target_win_rate") is not None:
        print(
            f"Win rate: {stats['target_win_count']}/{stats['resolved_count']} "
            f"({stats['target_win_rate'] * 100:.1f}%)"
        )
    if stats.get("total_pnl") is not None:
        print(f"Total PnL (@ limit {cfg.limit_price:.2f}): {stats['total_pnl']:.4f}")

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        payload = {"config": cfg.__dict__, "scan": scan, "stats": stats, "rows": rows}
        args.json_out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"Wrote {args.json_out}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
