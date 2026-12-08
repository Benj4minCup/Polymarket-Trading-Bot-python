#!/usr/bin/env python3
"""Backfill SLUG_EARLY_TICK + SLUG_PREDICTION (ns_mrs_v3 @ ~120s) into trading_process.jsonl."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from polybot5m.slug_predictor import (  # noqa: E402
    DEFAULT_PREDICTION_T_MINUS_LATE_MIN,
    DEFAULT_PREDICTION_T_MINUS_MAX,
    DEFAULT_PREDICTION_T_MINUS_MIN,
    DEFAULT_PREDICTION_T_MINUS_TARGET,
    MODEL_V3,
    predict_current_slug_outcome,
)
from polybot5m.trading_process_log import (  # noqa: E402
    build_btc_research_last_tick_fields,
    utc_iso_z,
)

T_TARGET = DEFAULT_PREDICTION_T_MINUS_TARGET
T_LATE_MIN = DEFAULT_PREDICTION_T_MINUS_LATE_MIN

pat_slug = re.compile(r"\[btc/5m\] slug=(btc-updown-5m-\d+)")
pat_strike = re.compile(
    r"\[btc/5m\] \[STRIKE_SPOT\].*spot_minus_strike_btc=([-\d.]+) "
    r"averge_spot_minus_btc=([-\d.]+)(?: difference_rate_btc = ([\d.]+))?"
)
pat_wave = re.compile(
    r"t_minus=([\d.]+)s.*?max_spot_minus_strike_btc = ([-\d.]+).*?"
    r"min_spot_minus_strike_btc = ([-\d.]+)"
)
pat_market = re.compile(
    r"\[btc/5m\] \[MARKET_TICK\].*best_bid=([\d.]+).*best_bid=([\d.]+)"
)


def _slug_unix(slug: str) -> int:
    return int(str(slug).rsplit("-", 1)[-1])


def parse_snapshot_ticks_from_logs(log_paths: list[Path]) -> dict[str, dict[str, Any]]:
    """Best ~120s (t_minus 180–183) STRIKE_SPOT snapshot per BTC slug from log files."""
    snap: dict[str, dict[str, Any]] = {}
    current_slug: str | None = None
    pending_wave: tuple[float, float, float] | None = None
    pending_bids: tuple[float, float] = (0.0, 0.0)

    for log in log_paths:
        if not log.is_file():
            continue
        with log.open(errors="replace") as f:
            for line in f:
                m_slug = pat_slug.search(line)
                if m_slug:
                    current_slug = m_slug.group(1)
                    continue
                if not current_slug:
                    continue
                if "max_spot_minus_strike_btc" in line and "t_minus=" in line:
                    mw = pat_wave.search(line)
                    if mw:
                        pending_wave = (float(mw.group(1)), float(mw.group(2)), float(mw.group(3)))
                    continue
                mm = pat_market.search(line)
                if mm:
                    pending_bids = (float(mm.group(1)), float(mm.group(2)))
                    continue
                if "[btc/5m] [STRIKE_SPOT]" not in line:
                    continue
                ms = pat_strike.search(line)
                if not ms or pending_wave is None:
                    continue
                t_minus, mx, mn = pending_wave
                if not (T_LATE_MIN <= t_minus <= DEFAULT_PREDICTION_T_MINUS_MAX):
                    continue
                spot, avg = float(ms.group(1)), float(ms.group(2))
                diff = float(ms.group(3)) if ms.group(3) else None
                yes_bid, no_bid = pending_bids
                cur = snap.get(current_slug)
                if cur is None or abs(t_minus - T_TARGET) < abs(cur["t_minus_s"] - T_TARGET):
                    tick: dict[str, Any] = {
                        "spot_minus_strike_btc": spot,
                        "averge_spot_minus_btc": avg,
                        "max_spot_minus_strike_btc": mx,
                        "min_spot_minus_strike_btc": mn,
                        "t_minus_s": t_minus,
                        "btc_yes_best_bid": yes_bid,
                        "btc_no_best_bid": no_bid,
                    }
                    if diff is not None:
                        tick["difference_rate_btc"] = diff
                    phase = (
                        "t120"
                        if DEFAULT_PREDICTION_T_MINUS_MIN <= t_minus <= DEFAULT_PREDICTION_T_MINUS_MAX
                        else "late_join"
                    )
                    tick["prediction_phase"] = phase
                    snap[current_slug] = tick
    return snap


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def build_prev_ticks(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    last_by_slug: dict[str, dict[str, Any]] = {}
    prev_for: dict[str, dict[str, Any]] = {}
    slugs_ordered: list[str] = []
    for o in rows:
        if o.get("symbol") != "btc" or o.get("event") != "SLUG_LAST_TICK":
            continue
        slug = str(o["slug"])
        slugs_ordered.append(slug)
        last_by_slug[slug] = {
            "spot_minus_strike_btc": o.get("spot_minus_strike_btc"),
            "averge_spot_minus_btc": o.get("averge_spot_minus_btc"),
            "max_spot_minus_strike_btc": o.get("max_spot_minus_strike_btc"),
            "min_spot_minus_strike_btc": o.get("min_spot_minus_strike_btc"),
            "difference_rate_btc": o.get("difference_rate_btc"),
            "strike": o.get("strike"),
            "spot": o.get("spot"),
            "t_minus_s": o.get("t_minus_s"),
            "btc_yes_best_ask": o.get("btc_yes_best_ask") or 0,
            "btc_yes_best_bid": o.get("btc_yes_best_bid") or 0,
            "btc_no_best_ask": o.get("btc_no_best_ask") or 0,
            "btc_no_best_bid": o.get("btc_no_best_bid") or 0,
        }
    ordered = sorted(set(slugs_ordered), key=_slug_unix)
    for i in range(1, len(ordered)):
        prev_for[ordered[i]] = last_by_slug[ordered[i - 1]]
    return prev_for


def slugs_with_prediction(rows: list[dict[str, Any]]) -> set[str]:
    have: set[str] = set()
    for o in rows:
        if o.get("symbol") == "btc" and o.get("event") == "SLUG_PREDICTION":
            have.add(str(o["slug"]))
    return have


def strip_prediction_events(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        o
        for o in rows
        if o.get("symbol") != "btc"
        or o.get("event") not in ("SLUG_PREDICTION", "SLUG_EARLY_TICK")
    ]


def make_backfill_rows(
    template: dict[str, Any],
    snap_tick: dict[str, Any],
    pred: dict[str, Any],
    *,
    seq_start: int,
) -> list[dict[str, Any]]:
    base = {
        k: template[k]
        for k in ("run_cycle", "symbol", "slug", "paper_trading", "tag")
        if k in template
    }
    phase = snap_tick.get("prediction_phase", "backfill")
    tick_fields = {k: v for k, v in snap_tick.items() if k != "prediction_phase"}
    fields = build_btc_research_last_tick_fields(**tick_fields)
    early_row = {
        **base,
        "seq": seq_start,
        "ts_utc": utc_iso_z(),
        "event": "SLUG_EARLY_TICK",
        "backfilled": True,
        **fields,
    }
    if phase != "t120":
        early_row["prediction_phase"] = phase
    else:
        early_row["prediction_phase"] = "backfill"
    pred_row = {
        **base,
        "seq": seq_start + 1,
        "ts_utc": utc_iso_z(),
        "event": "SLUG_PREDICTION",
        "backfilled": True,
        **pred,
    }
    if phase != "t120":
        pred_row["prediction_phase"] = phase
    else:
        pred_row["prediction_phase"] = "backfill"
    return [early_row, pred_row]


def backfill_jsonl(
    jsonl_path: Path,
    log_paths: list[Path],
    *,
    min_strength: float = 1.5,
    min_spot_btc: float = 15.0,
    dry_run: bool = False,
    replace: bool = False,
) -> tuple[int, int, int]:
    rows = load_jsonl(jsonl_path)
    if replace:
        rows = strip_prediction_events(rows)
    snap_by_slug = parse_snapshot_ticks_from_logs(log_paths)
    prev_by_slug = build_prev_ticks(rows)
    already = slugs_with_prediction(rows)

    inserted = 0
    skipped_no_snap = 0
    skipped_no_prev = 0
    out: list[dict[str, Any]] = []

    for o in rows:
        if (
            o.get("symbol") == "btc"
            and o.get("event") == "SLUG_LAST_TICK"
            and str(o.get("slug")) not in already
        ):
            slug = str(o["slug"])
            snap = snap_by_slug.get(slug)
            prev = prev_by_slug.get(slug)
            if snap is None:
                skipped_no_snap += 1
                out.append(o)
                continue
            if prev is None:
                skipped_no_prev += 1
                out.append(o)
                continue
            pred = predict_current_slug_outcome(
                prev,
                snap,
                min_strength=min_strength,
                min_spot_btc=min_spot_btc,
                model=MODEL_V3,
            )
            if pred is None:
                out.append(o)
                continue
            pred["model"] = f"{MODEL_V3}_backfill"
            backfill = make_backfill_rows(o, snap, pred, seq_start=int(o.get("seq", 0)))
            out.extend(backfill)
            inserted += 1
            already.add(slug)
        out.append(o)

    if not dry_run and inserted > 0:
        backup = jsonl_path.with_suffix(".jsonl.bak")
        if not backup.exists():
            backup.write_text(jsonl_path.read_text(encoding="utf-8"), encoding="utf-8")
        with jsonl_path.open("w", encoding="utf-8") as f:
            for row in out:
                f.write(json.dumps(row, default=str) + "\n")

    return inserted, skipped_no_snap, skipped_no_prev


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill ns_mrs_v3 predictions into JSONL")
    parser.add_argument(
        "--jsonl",
        type=Path,
        default=ROOT / "exports" / "trading_process.jsonl",
    )
    parser.add_argument(
        "--logs",
        type=Path,
        nargs="*",
        default=[],
        help="Log files (default: all logs/polybot5m_20260616_*.log)",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--replace",
        action="store_true",
        help="Remove existing SLUG_PREDICTION/SLUG_EARLY_TICK rows and re-backfill",
    )
    parser.add_argument("--min-strength", type=float, default=1.5)
    parser.add_argument("--min-spot-btc", type=float, default=15.0)
    args = parser.parse_args()

    log_paths = args.logs or sorted((ROOT / "logs").glob("polybot5m_20260616_*.log"))
    inserted, skip_snap, skip_prev = backfill_jsonl(
        args.jsonl.expanduser().resolve(),
        [p.expanduser().resolve() for p in log_paths],
        min_strength=args.min_strength,
        min_spot_btc=args.min_spot_btc,
        dry_run=args.dry_run,
        replace=args.replace,
    )
    print(f"backfilled slugs: {inserted}")
    print(f"skipped (no ~120s log tick): {skip_snap}")
    print(f"skipped (no previous slug): {skip_prev}")
    if args.dry_run:
        print("(dry run — JSONL not written)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
