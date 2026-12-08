"""Load Buy1 trade rows for the reversal bot dashboard."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from polybot5m.buy1_logic import Buy1Config, Buy1Tracker, ReversalBuyTracker  # noqa: E402
from polybot5m.buy2_logic import Buy2Config  # noqa: E402
from polybot5m.buy3_logic import Buy3Config, Buy3Tracker  # noqa: E402

BUY1_TABLE_COLUMNS = (
    "slug",
    "kind",
    "b1_y_b_a",
    "b1_n_b_a",
    "b1_px",
    "b1_sz",
    "b1_t_m_s",
    "b1_target",
    "l_y_b",
    "l_n_b",
    "result",
    "pnl",
)

DEFAULT_BUY1_CONFIG = Buy1Config(
    enabled=True,
    t_minus_max_s=60.0,
    t_minus_min_s=0.0,
    spot_abs_max=30.0,
    twap_vs_spot_mult=2.0,
    lookback_ticks=10,
    min_best_ask=0.65,
    limit_price=0.99,
    size_shares=5.0,
    max_buys_per_slug=1,
)
DEFAULT_BUY2_CONFIG = Buy2Config(
    enabled=True,
    t_minus_max_s=60.0,
    t_minus_min_s=0.0,
    spot_abs_max=30.0,
    twap_vs_spot_mult=2.0,
    lookback_ticks=10,
    min_best_ask=0.9,
    limit_price=0.99,
    size_shares=5.0,
    max_buys_per_slug=1,
)
DEFAULT_BUY3_CONFIG = Buy3Config(
    enabled=True,
    t_minus_max_s=5.0,
    t_minus_min_s=0.0,
    spot_abs_max=1.5,
    rising_ask_ticks=2,
    spread_lookback_ticks=3,
    max_spread=0.1,
    min_best_ask=0.7,
    limit_price=0.99,
    size_shares=10.0,
    max_buys_per_slug=1,
    symbol="eth",
    epoch="5m",
)
BTC_5M_TAG = "[btc/5m]"
ETH_5M_TAG = "[eth/5m]"
REVERSAL_TAGS = (BTC_5M_TAG, ETH_5M_TAG)


def table_columns_buy1() -> tuple[str, ...]:
    return BUY1_TABLE_COLUMNS


def _slug_unix(slug: str) -> int:
    try:
        return int(str(slug).rsplit("-", 1)[-1])
    except (ValueError, IndexError):
        return 0


def _float_or_none(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _format_b1_t_m_s(t_minus_s: float | None) -> str | None:
    if t_minus_s is None:
        return None
    try:
        return f"⏰{float(t_minus_s):.3f}s"
    except (TypeError, ValueError):
        return None


def _target_label(outcome: str | None) -> str | None:
    side = str(outcome or "").upper().strip()
    if side == "YES":
        return "yes"
    if side == "NO":
        return "no"
    return None


def _entry_ask(
    target: str | None,
    yes_a: float | None,
    no_a: float | None,
) -> float | None:
    side = str(target or "").upper().strip()
    if side == "YES":
        return yes_a
    if side == "NO":
        return no_a
    return None


def _asks_from_buy1(o: dict[str, Any]) -> tuple[float | None, float | None]:
    yes_a = _float_or_none(o.get("best_ask_yes"))
    no_a = _float_or_none(o.get("best_ask_no"))
    if yes_a is not None or no_a is not None:
        return yes_a, no_a
    target = str(o.get("outcome") or "").upper()
    side = _float_or_none(o.get("best_ask"))
    if target == "YES" and side is not None:
        return side, no_a
    if target == "NO" and side is not None:
        return yes_a, side
    return yes_a, no_a


def _implied_asks(bid_yes: float, bid_no: float) -> tuple[float, float]:
    ay = max(0.0, min(1.0, 1.0 - float(bid_no)))
    an = max(0.0, min(1.0, 1.0 - float(bid_yes)))
    return ay, an


def _find_trigger_tick(
    ticks: list[dict[str, Any]],
    t_minus_s: float | None,
    *,
    tolerance_s: float = 2.0,
) -> dict[str, Any] | None:
    if t_minus_s is None or not ticks:
        return None
    try:
        target = float(t_minus_s)
    except (TypeError, ValueError):
        return None

    best: dict[str, Any] | None = None
    best_delta = float("inf")
    for tick in ticks:
        try:
            tm = float(tick.get("t_minus_s"))
        except (TypeError, ValueError):
            continue
        delta = abs(tm - target)
        if delta < best_delta:
            best_delta = delta
            best = tick

    if best is None or best_delta > tolerance_s:
        return None
    return best


def _enrich_asks_from_ticks(
    buy1: dict[str, Any],
    buy_evt: dict[str, Any],
    ticks: list[dict[str, Any]] | None,
) -> None:
    if not ticks:
        return
    if buy1.get("b1_y_b_a") is not None and buy1.get("b1_n_b_a") is not None:
        return
    tick = _find_trigger_tick(ticks, _float_or_none(buy_evt.get("t_minus_s")))
    if tick is None:
        return
    try:
        bid_yes = float(tick.get("bid_yes", 0.0))
        bid_no = float(tick.get("bid_no", 0.0))
    except (TypeError, ValueError):
        return
    ask_yes, ask_no = _implied_asks(bid_yes, bid_no)
    if buy1.get("b1_y_b_a") is None:
        buy1["b1_y_b_a"] = ask_yes
    if buy1.get("b1_n_b_a") is None:
        buy1["b1_n_b_a"] = ask_no


def _last_tick_bids(last: dict[str, Any] | None) -> tuple[float | None, float | None]:
    if not last:
        return None, None
    return (
        _float_or_none(last.get("btc_yes_best_bid")),
        _float_or_none(last.get("btc_no_best_bid")),
    )


def compute_pnl(
    *,
    target: str | None,
    yes_a: float | None,
    no_a: float | None,
    win_outcome: str | None,
    shares: float = DEFAULT_BUY1_CONFIG.size_shares,
    entry_px: float | None = None,
) -> float | None:
    side = str(target or "").upper().strip()
    if side not in ("YES", "NO"):
        return None
    if entry_px is not None:
        px = entry_px
    else:
        px = _entry_ask(target, yes_a, no_a)
    if px is None:
        return None
    try:
        px = float(px)
        sz = float(shares)
    except (TypeError, ValueError):
        return None
    if px < 0 or sz <= 0:
        return None
    win = str(win_outcome or "").upper().strip()
    if win not in ("YES", "NO"):
        return None
    if side == win:
        return round((1.0 - px) * sz, 4)
    return round(-px * sz, 4)


def compute_result(
    *,
    target: str | None,
    win_outcome: str | None,
) -> str | None:
    side = str(target or "").upper().strip()
    win = str(win_outcome or "").upper().strip()
    if side not in ("YES", "NO") or win not in ("YES", "NO"):
        return None
    return "win" if side == win else "loss"


def _buy_fields_from_event(o: dict[str, Any], *, kind: str) -> dict[str, Any]:
    yes_a, no_a = _asks_from_buy1(o)
    target = _target_label(o.get("outcome"))
    if kind == "buy3":
        default_cfg = DEFAULT_BUY3_CONFIG
    elif kind == "buy2":
        default_cfg = DEFAULT_BUY2_CONFIG
    else:
        default_cfg = DEFAULT_BUY1_CONFIG
    size = _float_or_none(o.get("sz")) or default_cfg.size_shares
    px = _float_or_none(o.get("px")) or default_cfg.limit_price
    return {
        "kind": kind,
        "b1_y_b_a": yes_a,
        "b1_n_b_a": no_a,
        "b1_px": px,
        "b1_sz": size,
        "b1_t_m_s": _format_b1_t_m_s(_float_or_none(o.get("t_minus_s"))),
        "b1_target": target,
        "_target_outcome": str(o.get("outcome") or "").upper().strip() or None,
        "_shares": size,
    }


def _buy1_fields_from_event(o: dict[str, Any]) -> dict[str, Any]:
    return _buy_fields_from_event(o, kind="buy1")


def _build_row(
    *,
    slug: str,
    source: str,
    buy1: dict[str, Any],
    last_tick: dict[str, Any] | None,
    win_outcome: str | None,
) -> dict[str, Any]:
    l_y_b, l_n_b = _last_tick_bids(last_tick)
    target = buy1.get("_target_outcome")
    row = {
        "slug": slug,
        "kind": buy1.get("kind") or "buy1",
        "b1_y_b_a": buy1.get("b1_y_b_a"),
        "b1_n_b_a": buy1.get("b1_n_b_a"),
        "b1_px": buy1.get("b1_px"),
        "b1_sz": buy1.get("b1_sz"),
        "b1_t_m_s": buy1.get("b1_t_m_s"),
        "b1_target": buy1.get("b1_target"),
        "l_y_b": l_y_b,
        "l_n_b": l_n_b,
        "result": compute_result(target=target, win_outcome=win_outcome),
        "pnl": compute_pnl(
            target=target,
            yes_a=buy1.get("b1_y_b_a"),
            no_a=buy1.get("b1_n_b_a"),
            win_outcome=win_outcome,
            shares=float(buy1.get("_shares") or DEFAULT_BUY1_CONFIG.size_shares),
            entry_px=_float_or_none(buy1.get("b1_px")),
        ),
    }
    row["source"] = source
    return row


def _sms_from_tick(tick: dict[str, Any]) -> float | None:
    for key in ("spot_minus_strike", "spot_minus_strike_btc"):
        val = tick.get(key)
        if val is not None:
            try:
                return float(val)
            except (TypeError, ValueError):
                continue
    return None


def _replay_slug_ticks(
    slug: str,
    ticks: list[dict[str, Any]],
    *,
    cfg: Buy1Config | Buy2Config | Buy3Config,
    kind: str,
) -> dict[str, Any] | None:
    if not ticks:
        return None
    if kind == "buy3":
        tracker: ReversalBuyTracker | Buy3Tracker = Buy3Tracker(cfg)  # type: ignore[arg-type]
    else:
        tracker = ReversalBuyTracker(cfg)  # type: ignore[arg-type]
    ordered = sorted(ticks, key=lambda t: float(t.get("t_minus_s") or 0.0), reverse=True)
    for tick in ordered:
        try:
            t_minus = float(tick.get("t_minus_s"))
            bid_yes = float(tick.get("bid_yes", 0.0))
            bid_no = float(tick.get("bid_no", 0.0))
        except (TypeError, ValueError):
            continue
        ask_yes_raw = _float_or_none(tick.get("ask_yes"))
        ask_no_raw = _float_or_none(tick.get("ask_no"))
        if ask_yes_raw is not None and ask_no_raw is not None:
            ask_yes, ask_no = ask_yes_raw, ask_no_raw
        else:
            ask_yes, ask_no = _implied_asks(bid_yes, bid_no)
        sms = _sms_from_tick(tick)
        if kind == "buy3":
            outcome = tracker.evaluate(  # type: ignore[union-attr]
                t_minus_s=t_minus,
                spot_minus_strike=sms,
                best_ask_yes=ask_yes,
                best_bid_yes=bid_yes,
                best_ask_no=ask_no,
                best_bid_no=bid_no,
            )
        else:
            cl_twap = _float_or_none(tick.get("cl_btc_minus_twap_60s"))
            outcome = tracker.evaluate(  # type: ignore[union-attr]
                t_minus_s=t_minus,
                spot_minus_strike_btc=sms,
                cl_btc_minus_twap_60s=cl_twap,
                best_ask_yes=ask_yes,
                best_ask_no=ask_no,
            )
        if outcome is None:
            continue
        return {
            "kind": kind,
            "b1_y_b_a": ask_yes,
            "b1_n_b_a": ask_no,
            "b1_px": cfg.limit_price,
            "b1_sz": cfg.size_shares,
            "b1_t_m_s": _format_b1_t_m_s(t_minus),
            "b1_target": _target_label(outcome),
            "_target_outcome": outcome,
            "_shares": cfg.size_shares,
        }
    return None


def load_buy1_trade_table(
    jsonl_path: str | Path,
    *,
    buy1_cfg: Buy1Config | None = None,
    include_backtest: bool = True,
    logs_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """
    One row per Buy1/Buy2/Buy3 trade on BTC/ETH 5m.

    Live rows from BUY1/BUY2/BUY3 JSONL events; optional backtest rows from MONITOR_TICK
    replay when ``cl_btc_minus_twap_60s`` is present on ticks.
    """
    _ = logs_dir  # reserved for stdout backfill
    path = Path(jsonl_path).expanduser().resolve()
    buy1_cfg = buy1_cfg or DEFAULT_BUY1_CONFIG
    buy2_cfg = DEFAULT_BUY2_CONFIG
    buy3_cfg = DEFAULT_BUY3_CONFIG

    winners: dict[str, str] = {}
    last_ticks: dict[str, dict[str, Any]] = {}
    live_events: list[tuple[str, dict[str, Any], str]] = []
    ticks_by_slug: dict[str, list[dict[str, Any]]] = {}
    current_slug_by_tag: dict[str, str] = {}

    if path.is_file():
        with path.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    continue

                tag = str(o.get("tag") or "")
                slug = str(o.get("slug") or "")
                ev = o.get("event")

                if ev == "CYCLE_START" and tag in REVERSAL_TAGS and slug:
                    current_slug_by_tag[tag] = slug
                elif ev == "CYCLE_END" and tag in REVERSAL_TAGS:
                    current_slug_by_tag.pop(tag, None)

                sym = str(o.get("symbol") or "").lower()
                if sym in ("btc", "eth") and slug and "-5m-" in slug:
                    if ev == "SLUG_WINNER":
                        winners[slug] = str(o.get("win_outcome") or "")
                    elif ev == "SLUG_LAST_TICK":
                        last_ticks[slug] = o

                if tag not in REVERSAL_TAGS:
                    continue

                if ev in ("BUY1", "BUY2", "BUY3") and o.get("ok") is not False:
                    if not slug:
                        slug = current_slug_by_tag.get(tag, "")
                    if slug:
                        evt = dict(o)
                        if not evt.get("slug"):
                            evt["slug"] = slug
                        kind = {"BUY1": "buy1", "BUY2": "buy2", "BUY3": "buy3"}[ev]
                        live_events.append((slug, evt, kind))

                elif ev == "MONITOR_TICK":
                    slug = current_slug_by_tag.get(tag, "")
                    if not slug:
                        continue
                    if o.get("bid_yes") is None or o.get("bid_no") is None:
                        continue
                    ticks_by_slug.setdefault(slug, []).append(o)

    rows: list[dict[str, Any]] = []
    seen_live: set[tuple[str, str]] = set()

    for slug, buy_evt, kind in live_events:
        seen_live.add((slug, kind))
        buy_fields = _buy_fields_from_event(buy_evt, kind=kind)
        _enrich_asks_from_ticks(buy_fields, buy_evt, ticks_by_slug.get(slug))
        row = _build_row(
            slug=slug,
            source="live",
            buy1=buy_fields,
            last_tick=last_ticks.get(slug),
            win_outcome=winners.get(slug),
        )
        rows.append({col: row.get(col) for col in BUY1_TABLE_COLUMNS} | {"source": row["source"]})

    if include_backtest:
        for slug, tick_list in ticks_by_slug.items():
            replay_kinds: list[tuple[str, Buy1Config | Buy2Config | Buy3Config]]
            if "-eth-" in slug or slug.startswith("eth-"):
                replay_kinds = [("buy3", buy3_cfg)]
            else:
                replay_kinds = [("buy1", buy1_cfg), ("buy2", buy2_cfg)]
            for kind, cfg in replay_kinds:
                if (slug, kind) in seen_live:
                    continue
                replay = _replay_slug_ticks(slug, tick_list, cfg=cfg, kind=kind)
                if replay is None:
                    continue
                row = _build_row(
                    slug=slug,
                    source="backtest",
                    buy1=replay,
                    last_tick=last_ticks.get(slug),
                    win_outcome=winners.get(slug),
                )
                rows.append(
                    {col: row.get(col) for col in BUY1_TABLE_COLUMNS} | {"source": row["source"]}
                )
                seen_live.add((slug, kind))

    rows.sort(key=lambda r: _slug_unix(str(r.get("slug") or "")), reverse=True)
    return rows


def compute_buy1_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    live = [r for r in rows if r.get("source") == "live"]
    backtest = [r for r in rows if r.get("source") == "backtest"]
    resolved = [r for r in rows if r.get("result") in ("win", "loss")]
    wins = sum(1 for r in resolved if r.get("result") == "win")
    pnl_vals = [float(r["pnl"]) for r in rows if r.get("pnl") is not None]
    total_pnl = round(sum(pnl_vals), 4) if pnl_vals else None
    return {
        "row_count": len(rows),
        "live_count": len(live),
        "backtest_count": len(backtest),
        "resolved_count": len(resolved),
        "target_win_count": wins,
        "target_win_rate": round(wins / len(resolved), 4) if resolved else None,
        "total_pnl": total_pnl,
        "count_5m": len(rows),
        "count_15m": 0,
        "yes_count": sum(1 for r in rows if r.get("b1_target") == "yes"),
        "no_count": sum(1 for r in rows if r.get("b1_target") == "no"),
    }
