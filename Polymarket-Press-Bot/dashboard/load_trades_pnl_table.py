"""Load live trade rows with PnL for the process dashboard."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

BTC_5M_TAG = "[btc/5m]"

ENTRY_EVENTS = frozenset({"BUY1", "BUY2", "BUY3"})
BUY3_EXIT_EVENTS = frozenset({"SELL1", "SELL2", "SELL3"})
BUY1_EXIT_EVENTS = frozenset({"RISK1"})

# Skip JSON parse on monitor ticks — 2GB+ JSONL is mostly MONITOR_TICK lines.
_RELEVANT_LINE_MARKERS = tuple(
    f'"event": "{ev}"'
    for ev in (
        *ENTRY_EVENTS,
        *BUY3_EXIT_EVENTS,
        *BUY1_EXIT_EVENTS,
        "SLUG_WINNER",
        "CYCLE_START",
        "CYCLE_END",
    )
)

TRADES_PNL_COLUMNS = (
    "slugid",
    "leg",
    "buy",
    "ask",
    "exit",
    "exit_bid",
    "win",
    "formula",
    "pnl",
)


def table_columns_trades_pnl() -> tuple[str, ...]:
    return TRADES_PNL_COLUMNS


def _slug_unix(slug: str) -> int:
    try:
        return int(str(slug).rsplit("-", 1)[-1])
    except (ValueError, IndexError):
        return 0


def _outcome_label(outcome: str | None) -> str | None:
    side = str(outcome or "").upper().strip()
    if side == "YES":
        return "Up"
    if side == "NO":
        return "Down"
    return None


def _float_or_none(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _fmt_price(val: float) -> str:
    text = f"{val:.4f}".rstrip("0").rstrip(".")
    if "." not in text:
        return f"{text}.0"
    parts = text.split(".")
    if len(parts[1]) == 1:
        return text
    return text


def _exit_bid_from_event(o: dict[str, Any]) -> float | None:
    bid = _float_or_none(o.get("best_bid"))
    if bid is not None:
        return bid
    return _float_or_none(o.get("best_ask"))


def _entry_ask(o: dict[str, Any]) -> float | None:
    ask = _float_or_none(o.get("best_ask"))
    if ask is not None:
        return ask
    outcome = str(o.get("outcome") or "").upper()
    if outcome == "YES":
        return _float_or_none(o.get("best_ask_yes"))
    if outcome == "NO":
        return _float_or_none(o.get("best_ask_no"))
    return None


def _exit_events_for_leg(leg: str) -> frozenset[str]:
    if leg == "BUY3":
        return BUY3_EXIT_EVENTS
    return BUY1_EXIT_EVENTS


def _compute_pnl_and_formula(
    *,
    ask: float,
    shares: float,
    exit_bid: float | None,
    buy_outcome: str,
    win_outcome: str | None,
) -> tuple[float | None, str | None]:
    buy = str(buy_outcome or "").upper().strip()
    if ask < 0 or shares <= 0 or buy not in ("YES", "NO"):
        return None, None

    if exit_bid is not None:
        pnl = round((exit_bid - ask) * shares, 2)
        formula = f"({_fmt_price(exit_bid)}-{_fmt_price(ask)})×{int(shares) if shares == int(shares) else shares}"
        return pnl, formula

    win = str(win_outcome or "").upper().strip()
    if win not in ("YES", "NO"):
        return None, None

    if buy == win:
        pnl = round((1.0 - ask) * shares, 2)
        formula = f"(1-{_fmt_price(ask)})×{int(shares) if shares == int(shares) else shares}"
        return pnl, formula

    pnl = round(-ask * shares, 2)
    formula = f"(-{_fmt_price(ask)})×{int(shares) if shares == int(shares) else shares}"
    return pnl, formula


def _build_row(
    *,
    slug: str,
    leg: str,
    buy_evt: dict[str, Any],
    exit_evt: dict[str, Any] | None,
    win_outcome: str | None,
) -> dict[str, Any]:
    ask = _entry_ask(buy_evt)
    shares = _float_or_none(buy_evt.get("sz")) or 50.0
    buy_outcome = str(buy_evt.get("outcome") or "")
    exit_name = None
    exit_bid = None
    if exit_evt is not None:
        exit_name = str(exit_evt.get("event") or "")
        exit_bid = _exit_bid_from_event(exit_evt)

    pnl, formula = (None, None)
    if ask is not None:
        pnl, formula = _compute_pnl_and_formula(
            ask=ask,
            shares=shares,
            exit_bid=exit_bid,
            buy_outcome=buy_outcome,
            win_outcome=win_outcome,
        )

    return {
        "slugid": _slug_unix(slug),
        "slug": slug,
        "leg": leg,
        "buy": _outcome_label(buy_outcome),
        "ask": ask,
        "exit": exit_name,
        "exit_bid": exit_bid,
        "win": _outcome_label(win_outcome),
        "formula": formula,
        "pnl": pnl,
    }


def load_trades_pnl_table(
    jsonl_path: str | Path,
    *,
    tag: str = BTC_5M_TAG,
) -> list[dict[str, Any]]:
    """One row per live BUY1/BUY2/BUY3 entry on BTC 5m with exit + resolution PnL."""
    path = Path(jsonl_path).expanduser().resolve()
    winners: dict[str, str] = {}
    current_slug_by_tag: dict[str, str] = {}
    entries: list[tuple[str, str, dict[str, Any], int]] = []
    exits_by_slug: dict[str, list[tuple[int, dict[str, Any]]]] = {}

    if not path.is_file():
        return []

    with path.open(encoding="utf-8") as f:
        for line_no, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            if not any(marker in line for marker in _RELEVANT_LINE_MARKERS):
                continue
            try:
                o = json.loads(line)
            except json.JSONDecodeError:
                continue

            ev = str(o.get("event") or "")
            row_tag = str(o.get("tag") or "")
            slug = str(o.get("slug") or "")

            if ev == "CYCLE_START" and row_tag == tag and slug:
                current_slug_by_tag[row_tag] = slug
            elif ev == "CYCLE_END" and row_tag == tag:
                current_slug_by_tag.pop(row_tag, None)

            if ev == "SLUG_WINNER" and slug:
                winners[slug] = str(o.get("win_outcome") or "")

            if row_tag != tag:
                continue

            if not slug:
                slug = current_slug_by_tag.get(tag, "")
            if not slug:
                continue

            if ev in ENTRY_EVENTS and o.get("ok") is not False:
                evt = dict(o)
                if not evt.get("slug"):
                    evt["slug"] = slug
                entries.append((slug, ev, evt, line_no))
            elif ev in BUY3_EXIT_EVENTS | BUY1_EXIT_EVENTS and o.get("ok") is not False:
                evt = dict(o)
                if not evt.get("slug"):
                    evt["slug"] = slug
                exits_by_slug.setdefault(slug, []).append((line_no, evt))

    rows: list[dict[str, Any]] = []
    for slug, leg, buy_evt, buy_line in entries:
        buy_outcome = str(buy_evt.get("outcome") or "").upper()
        allowed_exits = _exit_events_for_leg(leg)
        exit_evt: dict[str, Any] | None = None
        for exit_line, cand in exits_by_slug.get(slug, []):
            if exit_line <= buy_line:
                continue
            if str(cand.get("event") or "") not in allowed_exits:
                continue
            if str(cand.get("outcome") or "").upper() != buy_outcome:
                continue
            exit_evt = cand
            break

        row = _build_row(
            slug=slug,
            leg=leg,
            buy_evt=buy_evt,
            exit_evt=exit_evt,
            win_outcome=winners.get(slug),
        )
        rows.append({col: row.get(col) for col in TRADES_PNL_COLUMNS})

    rows.sort(key=lambda r: int(r.get("slugid") or 0), reverse=True)
    return rows


def compute_trades_pnl_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    pnl_vals = [float(r["pnl"]) for r in rows if r.get("pnl") is not None]
    resolved = [r for r in rows if r.get("pnl") is not None]
    wins = sum(
        1
        for r in resolved
        if r.get("pnl") is not None
        and float(r["pnl"]) > 0
    )
    return {
        "row_count": len(rows),
        "live_count": len(rows),
        "backtest_count": 0,
        "resolved_count": len(resolved),
        "target_win_count": wins,
        "target_win_rate": round(wins / len(resolved), 4) if resolved else None,
        "total_pnl": round(sum(pnl_vals), 2) if pnl_vals else None,
        "count_5m": len(rows),
        "count_15m": 0,
        "yes_count": sum(1 for r in rows if r.get("buy") == "Up"),
        "no_count": sum(1 for r in rows if r.get("buy") == "Down"),
    }
