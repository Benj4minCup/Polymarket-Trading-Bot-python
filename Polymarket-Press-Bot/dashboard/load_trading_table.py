"""Load per-epoch BTC slug rows from exports/trading_process.jsonl."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from log_backfill import load_last_tick_backfill_from_logs, merge_row_backfill

EPOCHS = ("5m", "15m")
BLOCK_SECONDS = 900  # 15m window groups one 15m slug + three 5m slugs

# JSONL field -> dashboard column (epoch prefix applied at load time for per-epoch tables).
EPOCH_METRIC_FIELDS = (
    "max_spot_minus_strike_btc",
    "min_spot_minus_strike_btc",
    "min_yes_best_ask",
    "min_no_best_ask",
)

BASE_COLUMNS = (
    "ts_utc",
    "slug",
    "tag",
    "epoch",
    "spot_minus_strike_btc",
    "cl_btc_minus_twap_60s",
)

WIN_COLUMN = "win_outcome"

MIXED_COLUMNS = (*BASE_COLUMNS, *EPOCH_METRIC_FIELDS, WIN_COLUMN)

_TAG_EPOCH_RE = re.compile(r"\[(?:[^/]+/)?(5m|15m)\]")


def table_columns_for_epoch(epoch: str) -> tuple[str, ...]:
    ep = str(epoch).strip()
    if ep not in EPOCHS:
        raise ValueError(f"unsupported epoch: {epoch!r}")
    prefixed = tuple(f"{ep}_{field}" for field in EPOCH_METRIC_FIELDS)
    return (*BASE_COLUMNS, *prefixed, WIN_COLUMN)


def table_columns_mixed() -> tuple[str, ...]:
    return MIXED_COLUMNS


def _block_key(slug: str, *, epoch: str) -> int:
    """15m block start unix: one 15m row + three 5m rows per block."""
    slug_u = _slug_unix(slug)
    if epoch == "15m":
        return slug_u
    return (slug_u // BLOCK_SECONDS) * BLOCK_SECONDS


def _mixed_row_order_in_block(slug: str, *, epoch: str) -> int:
    """15m first, then 5m rows newest-to-oldest within the block."""
    if epoch == "15m":
        return 0
    block = _block_key(slug, epoch=epoch)
    slot = (_slug_unix(slug) - block) // 300
    return 1 + (2 - slot)


def _mixed_sort_key(row: dict[str, Any]) -> tuple[int, int]:
    epoch = str(row.get("epoch") or "")
    slug = str(row.get("slug") or "")
    block = _block_key(slug, epoch=epoch)
    return (-block, _mixed_row_order_in_block(slug, epoch=epoch))


def _slug_unix(slug: str) -> int:
    try:
        return int(str(slug).rsplit("-", 1)[-1])
    except (ValueError, IndexError):
        return 0


def _epoch_from_tag(tag: str | None, slug: str | None = None) -> str | None:
    if tag:
        m = _TAG_EPOCH_RE.search(str(tag))
        if m:
            return m.group(1)
    if slug:
        parts = str(slug).split("-")
        for part in parts:
            if part in EPOCHS:
                return part
    return None


def _tag_for_epoch(epoch: str) -> str:
    return f"[btc/{epoch}]"


def _row_from_last_tick(o: dict[str, Any], *, epoch: str) -> dict[str, Any]:
    row: dict[str, Any] = {
        "ts_utc": o.get("ts_utc"),
        "slug": o.get("slug"),
        "tag": o.get("tag") or _tag_for_epoch(epoch),
        "epoch": epoch,
        "spot_minus_strike_btc": o.get("spot_minus_strike_btc"),
        "cl_btc_minus_twap_60s": o.get("cl_btc_minus_twap_60s"),
        "win_outcome": None,
    }
    for field in EPOCH_METRIC_FIELDS:
        row[f"{epoch}_{field}"] = o.get(field)
    return row


def _load_rows_by_epoch(
    jsonl_path: str | Path,
    *,
    logs_dir: str | Path | None = None,
) -> dict[str, dict[str, dict[str, Any]]]:
    path = Path(jsonl_path).expanduser().resolve()
    rows_by_epoch: dict[str, dict[str, dict[str, Any]]] = {ep: {} for ep in EPOCHS}
    strikes_by_slug: dict[str, float | None] = {}
    backfill = load_last_tick_backfill_from_logs(logs_dir)

    if not path.is_file():
        return rows_by_epoch

    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except json.JSONDecodeError:
                continue
            if o.get("symbol") != "btc":
                continue

            tag = str(o.get("tag") or "")
            slug = str(o.get("slug") or "")
            if not slug:
                continue

            row_epoch = _epoch_from_tag(tag, slug)
            if row_epoch not in EPOCHS:
                continue

            ev = o.get("event")
            if ev == "SLUG_LAST_TICK":
                rows_by_epoch[row_epoch][slug] = _row_from_last_tick(o, epoch=row_epoch)
                strike = o.get("strike")
                strikes_by_slug[slug] = float(strike) if strike is not None else None
                merge_row_backfill(
                    rows_by_epoch[row_epoch][slug],
                    epoch=row_epoch,
                    strike=strikes_by_slug[slug],
                    backfill=backfill,
                )
            elif ev == "SLUG_WINNER" and row_epoch in rows_by_epoch and slug in rows_by_epoch[row_epoch]:
                rows_by_epoch[row_epoch][slug]["win_outcome"] = o.get("win_outcome")

    return rows_by_epoch


def load_market_slug_table(
    jsonl_path: str | Path,
    *,
    epoch: str,
    logs_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """
    One row per BTC slug for the given epoch (5m or 15m).

    Rows are built from SLUG_LAST_TICK joined with SLUG_WINNER on slug.
    Missing cl_btc / min-ask fields are filled from monitor stdout logs when available.
    Newest slugs first.
    """
    ep = str(epoch).strip()
    if ep not in EPOCHS:
        raise ValueError(f"unsupported epoch: {epoch!r}")

    rows_by_epoch = _load_rows_by_epoch(jsonl_path, logs_dir=logs_dir)
    columns = table_columns_for_epoch(ep)
    table = sorted(
        rows_by_epoch[ep].values(),
        key=lambda r: _slug_unix(str(r.get("slug", ""))),
        reverse=True,
    )
    return [{col: row.get(col) for col in columns} for row in table]


def load_mixed_slug_table(
    jsonl_path: str | Path,
    *,
    logs_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """
    Mixed 5m + 15m rows grouped by 15-minute windows.

    Order within each block (newest blocks first):
      15m → 5m (newest) → 5m → 5m (oldest)
    """
    rows_by_epoch = _load_rows_by_epoch(jsonl_path, logs_dir=logs_dir)
    mixed_rows: list[dict[str, Any]] = []

    for ep in EPOCHS:
        for row in rows_by_epoch[ep].values():
            mixed: dict[str, Any] = {
                "ts_utc": row.get("ts_utc"),
                "slug": row.get("slug"),
                "tag": row.get("tag"),
                "epoch": ep,
                "spot_minus_strike_btc": row.get("spot_minus_strike_btc"),
                "cl_btc_minus_twap_60s": row.get("cl_btc_minus_twap_60s"),
                "win_outcome": row.get("win_outcome"),
            }
            for field in EPOCH_METRIC_FIELDS:
                mixed[field] = row.get(f"{ep}_{field}")
            mixed_rows.append(mixed)

    mixed_rows.sort(key=_mixed_sort_key)
    columns = table_columns_mixed()
    return [{col: row.get(col) for col in columns} for row in mixed_rows]


def compute_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    resolved = [r for r in rows if r.get("win_outcome") in ("YES", "NO")]
    yes_count = sum(1 for r in resolved if r.get("win_outcome") == "YES")
    no_count = sum(1 for r in resolved if r.get("win_outcome") == "NO")
    count_5m = sum(1 for r in rows if r.get("epoch") == "5m")
    count_15m = sum(1 for r in rows if r.get("epoch") == "15m")
    return {
        "row_count": len(rows),
        "resolved_count": len(resolved),
        "yes_count": yes_count,
        "no_count": no_count,
        "count_5m": count_5m,
        "count_15m": count_15m,
    }
