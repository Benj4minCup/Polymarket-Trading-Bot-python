"""Parse monitor stdout logs for last-tick fields missing from older JSONL rows."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

EPOCHS = ("5m", "15m")

STRIKE_SPOT_RE = re.compile(
    r"\[(?:btc/)?(5m|15m)\]\s*\[STRIKE_SPOT\]\s*"
    r"target=([\d.]+).*?"
    r"spot_minus_strike_btc=([-\d.]+)"
)
CL_DELTA_RE = re.compile(r"cl_btc_minus_twap_60s\s*=\s*([-\d.]+)")
MIN_YES_RE = re.compile(r"(5m|15m)_min_yes_best_ask\s*=\s*([\d.]+)")
MIN_NO_RE = re.compile(r"(5m|15m)_min_no_best_ask\s*=\s*([\d.]+)")

BackfillKey = tuple[str, float]
BackfillMap = dict[BackfillKey, dict[str, float]]


def _strike_key(strike: float | str) -> float:
    return round(float(strike), 6)


def parse_last_tick_backfill_from_log(path: Path, backfill: BackfillMap) -> None:
    """Scan one log file; latest STRIKE_SPOT + following CL line wins per (epoch, strike)."""
    pending: tuple[str, float] | None = None

    with path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            strike_match = STRIKE_SPOT_RE.search(line)
            if strike_match:
                pending = (strike_match.group(1), _strike_key(strike_match.group(2)))
                continue

            if pending is None or "cl_btc_minus_twap_60s" not in line:
                continue

            epoch, strike = pending
            entry: dict[str, float] = {}

            cl_match = CL_DELTA_RE.search(line)
            if cl_match:
                entry["cl_btc_minus_twap_60s"] = float(cl_match.group(1))

            for ep, val in MIN_YES_RE.findall(line):
                if ep == epoch:
                    entry["min_yes_best_ask"] = float(val)
            for ep, val in MIN_NO_RE.findall(line):
                if ep == epoch:
                    entry["min_no_best_ask"] = float(val)

            if entry:
                key = (epoch, strike)
                merged = backfill.setdefault(key, {})
                merged.update(entry)

            pending = None


def load_last_tick_backfill_from_logs(logs_dir: str | Path | None) -> BackfillMap:
    """Build (epoch, strike) -> last-tick monitor fields from polybot5m_*.log files."""
    if logs_dir is None:
        return {}

    root = Path(logs_dir).expanduser().resolve()
    if not root.is_dir():
        return {}

    backfill: BackfillMap = {}
    log_files = sorted(root.glob("polybot5m_*.log"))
    for log_path in log_files:
        parse_last_tick_backfill_from_log(log_path, backfill)
    return backfill


def merge_row_backfill(
    row: dict[str, Any],
    *,
    epoch: str,
    strike: float | None,
    backfill: BackfillMap,
) -> None:
    """Fill missing dashboard columns from parsed log last ticks."""
    if strike is None or not backfill:
        return

    data = backfill.get((epoch, _strike_key(strike)))
    if not data:
        return

    if row.get("cl_btc_minus_twap_60s") is None and "cl_btc_minus_twap_60s" in data:
        row["cl_btc_minus_twap_60s"] = data["cl_btc_minus_twap_60s"]

    for field in ("min_yes_best_ask", "min_no_best_ask"):
        col = f"{epoch}_{field}"
        if row.get(col) is None and field in data:
            row[col] = data[field]
