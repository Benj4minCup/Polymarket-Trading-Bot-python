#!/usr/bin/env python3
"""Backtest ns_mrs_v3 (model-V3) on trading_process.jsonl + log files."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from backfill_slug_predictions import (  # noqa: E402
    backfill_jsonl,
    build_prev_ticks,
    load_jsonl,
    parse_snapshot_ticks_from_logs,
    strip_prediction_events,
)
from polybot5m.slug_predictor import (  # noqa: E402
    DEFAULT_MIN_SPOT_BTC,
    MODEL_V3,
    predict_current_slug_outcome,
)
from polybot5m.trading_process_log import build_btc_research_last_tick_fields  # noqa: E402

BACKTEST_MODEL = "model-V3"
EXPORT_NAME = "backtest_model_v3.jsonl"
SUMMARY_NAME = "backtest_model_v3_summary.json"


def _slug_unix(slug: str) -> int:
    return int(str(slug).rsplit("-", 1)[-1])


def load_winners(rows: list[dict[str, Any]]) -> dict[str, str]:
    win: dict[str, str] = {}
    for o in rows:
        if o.get("symbol") == "btc" and o.get("event") == "SLUG_WINNER":
            win[str(o["slug"])] = str(o["win_outcome"])
    return win


def run_backtest(
    jsonl_path: Path,
    log_paths: list[Path],
    *,
    min_strength: float = 1.5,
    min_spot_btc: float = DEFAULT_MIN_SPOT_BTC,
    write_jsonl: bool = True,
    update_source_jsonl: bool = False,
) -> dict[str, Any]:
    rows = load_jsonl(jsonl_path)
    if update_source_jsonl:
        inserted, skip_snap, skip_prev = backfill_jsonl(
            jsonl_path,
            log_paths,
            min_strength=min_strength,
            min_spot_btc=min_spot_btc,
            replace=True,
        )
    else:
        inserted, skip_snap, skip_prev = 0, 0, 0
        rows = strip_prediction_events(rows)

    snap_by_slug = parse_snapshot_ticks_from_logs(log_paths)
    prev_by_slug = build_prev_ticks(rows if not update_source_jsonl else load_jsonl(jsonl_path))
    winners = load_winners(rows if not update_source_jsonl else load_jsonl(jsonl_path))

    results: list[dict[str, Any]] = []
    skipped_no_snap = 0
    skipped_no_prev = 0
    skipped_no_winner = 0

    slugs = sorted(snap_by_slug.keys(), key=_slug_unix)
    for slug in slugs:
        snap = snap_by_slug[slug]
        prev = prev_by_slug.get(slug)
        winner = winners.get(slug)
        if prev is None:
            skipped_no_prev += 1
            continue
        if winner is None:
            skipped_no_winner += 1
            continue
        pred = predict_current_slug_outcome(
            prev,
            snap,
            min_strength=min_strength,
            min_spot_btc=min_spot_btc,
            model=MODEL_V3,
        )
        if pred is None:
            skipped_no_snap += 1
            continue

        tick_fields = build_btc_research_last_tick_fields(
            **{k: v for k, v in snap.items() if k != "prediction_phase"}
        )
        pred_outcome = pred["pred_outcome"]
        correct = pred_outcome == winner
        row: dict[str, Any] = {
            "event": "BACKTEST_ROW",
            "symbol": "btc",
            "slug": slug,
            "model": BACKTEST_MODEL,
            "prediction_phase": snap.get("prediction_phase", "t120"),
            "win_outcome": winner,
            "pred_outcome": pred_outcome,
            "pred_score": pred["pred_score"],
            "pred_strength": pred["pred_strength"],
            "trade_signal": pred["trade_signal"],
            "pred_correct": correct,
            "ts_utc": datetime.now(tz=UTC).isoformat().replace("+00:00", "Z"),
            **tick_fields,
            "prev_spot_minus_strike_btc": prev.get("spot_minus_strike_btc"),
            "prev_averge_spot_minus_btc": prev.get("averge_spot_minus_btc"),
            "prev_max_spot_minus_strike_btc": prev.get("max_spot_minus_strike_btc"),
            "prev_min_spot_minus_strike_btc": prev.get("min_spot_minus_strike_btc"),
        }
        results.append(row)

    scored = [r for r in results if r.get("pred_correct") is not None]
    correct_n = sum(1 for r in scored if r["pred_correct"])
    trade = [r for r in scored if r.get("trade_signal") is True]
    trade_correct = sum(1 for r in trade if r["pred_correct"])

    summary: dict[str, Any] = {
        "model": BACKTEST_MODEL,
        "engine": MODEL_V3,
        "run_utc": datetime.now(tz=UTC).isoformat().replace("+00:00", "Z"),
        "jsonl_source": str(jsonl_path.resolve()),
        "log_files": [str(p.resolve()) for p in log_paths],
        "prediction_window_t_minus_s": "180–183 (~120s after slug start)",
        "trade_signal_rule": f"|spot_minus_strike_btc| >= {min_spot_btc}",
        "slugs_tested": len(results),
        "slugs_scored": len(scored),
        "accuracy_all": round(correct_n / len(scored), 4) if scored else None,
        "correct_all": correct_n,
        "trade_signal_count": len(trade),
        "trade_signal_accuracy": round(trade_correct / len(trade), 4) if trade else None,
        "trade_signal_correct": trade_correct,
        "skipped_no_prev": skipped_no_prev,
        "skipped_no_winner": skipped_no_winner,
        "skipped_no_snap": skipped_no_snap,
        "backfill_inserted": inserted,
    }

    export_dir = jsonl_path.parent
    export_path = export_dir / EXPORT_NAME
    summary_path = export_dir / SUMMARY_NAME

    if write_jsonl:
        with export_path.open("w", encoding="utf-8") as f:
            for row in results:
                f.write(json.dumps(row, default=str) + "\n")
        summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    return {"summary": summary, "rows": results, "export_path": export_path}


def main() -> int:
    default_logs = [
        ROOT / "logs" / "polybot5m_20260616_001318.log",
        ROOT / "logs" / "polybot5m_20260616_001741.log",
        ROOT / "logs" / "polybot5m_20260616_002454.log",
        ROOT / "logs" / "polybot5m_20260616_003106.log",
        ROOT / "logs" / "polybot5m_20260616_180144.log",
        ROOT / "logs" / "polybot5m_20260616_185135.log",
        ROOT / "logs" / "polybot5m_20260616_190445.log",
        ROOT / "logs" / "polybot5m_20260616_192841.log",
        ROOT / "logs" / "polybot5m_20260616_191038.log",
        ROOT / "logs" / "polybot5m_20260616_191149.log",
        ROOT / "logs" / "polybot5m_20260616_204052.log",
        ROOT / "logs" / "polybot5m_20260616_211407.log",
    ]
    parser = argparse.ArgumentParser(description="Backtest model-V3 (ns_mrs_v3)")
    parser.add_argument(
        "--jsonl",
        type=Path,
        default=ROOT / "exports" / "trading_process.jsonl",
    )
    parser.add_argument("--logs", type=Path, nargs="*", default=default_logs)
    parser.add_argument("--min-strength", type=float, default=1.5)
    parser.add_argument("--min-spot-btc", type=float, default=DEFAULT_MIN_SPOT_BTC)
    parser.add_argument(
        "--update-jsonl",
        action="store_true",
        help="Also rewrite SLUG_PREDICTION rows in trading_process.jsonl",
    )
    args = parser.parse_args()

    log_paths = [p.expanduser().resolve() for p in args.logs if p.is_file()]
    if not log_paths:
        print("No log files found.", file=sys.stderr)
        return 1

    out = run_backtest(
        args.jsonl.expanduser().resolve(),
        log_paths,
        min_strength=args.min_strength,
        min_spot_btc=args.min_spot_btc,
        update_source_jsonl=args.update_jsonl,
    )
    s = out["summary"]
    print(f"Model: {s['model']} ({s['engine']})")
    print(f"Slugs tested: {s['slugs_tested']}")
    if s["accuracy_all"] is not None:
        print(
            f"All predictions: {s['correct_all']}/{s['slugs_scored']} "
            f"= {100 * s['accuracy_all']:.1f}%"
        )
    if s["trade_signal_accuracy"] is not None:
        print(
            f"Trade signal: {s['trade_signal_correct']}/{s['trade_signal_count']} "
            f"= {100 * s['trade_signal_accuracy']:.1f}%"
        )
    print(f"Export: {out['export_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
