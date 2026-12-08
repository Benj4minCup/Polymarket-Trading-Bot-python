#!/usr/bin/env python3
"""Patch SLUG_LAST_TICK rows in trading_process.jsonl from monitor stdout logs."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))

from log_backfill import load_last_tick_backfill_from_logs, merge_row_backfill  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Backfill SLUG_LAST_TICK fields from logs")
    parser.add_argument(
        "--jsonl",
        type=Path,
        default=ROOT / "exports" / "trading_process.jsonl",
        help="Path to trading_process.jsonl",
    )
    parser.add_argument(
        "--logs",
        type=Path,
        default=ROOT / "logs",
        help="Directory with polybot5m_*.log files",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print counts only; do not rewrite JSONL",
    )
    args = parser.parse_args(argv)

    jsonl_path = args.jsonl.expanduser().resolve()
    if not jsonl_path.is_file():
        print(f"JSONL not found: {jsonl_path}", file=sys.stderr)
        return 1

    backfill = load_last_tick_backfill_from_logs(args.logs)
    print(f"Loaded {len(backfill)} (epoch, strike) keys from logs")

    lines: list[str] = []
    patched = 0
    with jsonl_path.open(encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except json.JSONDecodeError:
                lines.append(line)
                continue

            if o.get("event") != "SLUG_LAST_TICK" or o.get("symbol") != "btc":
                lines.append(line)
                continue

            epoch = None
            tag = str(o.get("tag") or "")
            if "/5m]" in tag:
                epoch = "5m"
            elif "/15m]" in tag:
                epoch = "15m"
            if epoch is None:
                slug = str(o.get("slug") or "")
                if "-5m-" in slug:
                    epoch = "5m"
                elif "-15m-" in slug:
                    epoch = "15m"

            if epoch is None:
                lines.append(line)
                continue

            row = {
                "cl_btc_minus_twap_60s": o.get("cl_btc_minus_twap_60s"),
                f"{epoch}_min_yes_best_ask": o.get("min_yes_best_ask"),
                f"{epoch}_min_no_best_ask": o.get("min_no_best_ask"),
            }
            before = json.dumps(row, sort_keys=True)
            merge_row_backfill(row, epoch=epoch, strike=o.get("strike"), backfill=backfill)

            if json.dumps(row, sort_keys=True) == before:
                lines.append(line)
                continue

            if row.get("cl_btc_minus_twap_60s") is not None:
                o["cl_btc_minus_twap_60s"] = row["cl_btc_minus_twap_60s"]
            if row.get(f"{epoch}_min_yes_best_ask") is not None:
                o["min_yes_best_ask"] = row[f"{epoch}_min_yes_best_ask"]
            if row.get(f"{epoch}_min_no_best_ask") is not None:
                o["min_no_best_ask"] = row[f"{epoch}_min_no_best_ask"]

            lines.append(json.dumps(o, separators=(",", ": ")))
            patched += 1

    print(f"Patched {patched} SLUG_LAST_TICK rows")
    if args.dry_run:
        print("Dry run — JSONL not modified")
        return 0

    tmp = jsonl_path.with_suffix(jsonl_path.suffix + ".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(jsonl_path)
    print(f"Updated {jsonl_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
