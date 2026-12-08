# Polymarket Monitoring Bot (5m Up/Down)

Polymarket **CLOB V2** monitor for Up/Down epoch markets (default `5m`). Tracks strike/spot, logs BTC slug research to JSONL, and runs an optional **BTC win-token predictor** (`ns_mrs_v2`). See [V2_MIGRATION.md](V2_MIGRATION.md).

Main runtime files:

- `src/polybot5m/engine.py` — cycle orchestration, restores previous slug state on startup
- `src/polybot5m/execution/executor.py` — per-market monitor loop, early prediction trigger
- `src/polybot5m/execution/exit_strategy.py` — `BtcMonitorCoordinator` (BTC metrics + prev slug memory)
- `src/polybot5m/slug_predictor.py` — `ns_mrs_v1` / `ns_mrs_v2` scoring
- `src/polybot5m/trading_process_log.py` — JSONL slug events
- `dashboard/` — localhost table UI over `exports/trading_process.jsonl`

## Epoch lifecycle (`liquidity_maker`)

```
[optional] MERGE at startup
    -> [optional] SPLIT after epoch start + delay
    -> MONITOR until epoch end
    -> [optional] REDEEM after delay
    -> next cycle
```

- **merge_enabled** — one-time startup merge of `merge_slugs` YES+NO back to pUSD.
- **split_enabled** — split `split_collateral_usdc` into equal YES+NO.
- **monitor** — REST-polls CLOB `/book` for YES/NO; optional CLOB user WS; strike/spot from Chainlink + Coinbase.
- **redeem_enabled** — redeem winner tokens after epoch end + `redeem_delay_seconds`.

Markets: `liquidity_maker.symbols` (default `btc`, `eth`, `sol`, `xrp`), epoch `5m`.

## Strike / spot metrics (BTC)

During each BTC monitor cycle the bot records per-slug:

| Field | Meaning |
|---|---|
| `spot_minus_strike_btc` | Coinbase-calibrated spot minus epoch strike (USD) |
| `averge_spot_minus_btc` | Running mean of `spot_minus_strike` since slug start |
| `max_spot_minus_strike_btc` / `min_spot_minus_strike_btc` | Running max/min since slug start |
| `difference_rate_btc` | `spot_minus_strike / mean(spot_minus_strike)` over lookback |
| `btc_yes_best_bid` / `btc_no_best_bid` | CLOB top-of-book at tick time |
| `t_minus_s` | Seconds until epoch end |

**Settlement rule** (logged as `SLUG_WINNER`): `YES` if `spot >= strike` at slug end, else `NO`.

## BTC slug prediction

Two models exist. **v2 is the primary path** in current config.

### ns_mrs_v2 — predict **current** slug (enabled by default)

**When:** first monitor tick in the early window (~**30–35 seconds** after slug start for `5m`).

Uses `t_minus_s` (seconds until slug end). For a 300s window:

| Config | `t_minus_s` | Time after slug start |
|---|---|---|
| `slug_early_prediction_t_minus_max` (270) | 270s left | **30s** in |
| `slug_early_prediction_t_minus_min` (265) | 265s left | **35s** in |

**Inputs:**

1. **Previous slug** — last `SLUG_LAST_TICK` (in memory; restored from JSONL on bot restart)
2. **Current slug** — `spot_minus_strike_btc`, `averge_spot_minus_btc`, `max_*`, `min_*` at prediction time

**Score (`pred_score`, −10..+10):**

- `> 0` → predict **YES** for **this** slug
- `< 0` → predict **NO**
- `|pred_score|` → `pred_strength`
- `trade_signal: true` when `pred_strength >= slug_early_prediction_min_strength` (default 3)

**Late join:** if the bot starts mid-slug and misses the 30–35s window, it predicts on the **first tick** while `t_minus_s` is between `slug_early_prediction_t_minus_late_min` (200) and `slug_early_prediction_t_minus_min` (265) — i.e. up to ~100s into the slug. Logged with `prediction_phase: late_join`.

**Implementation:** `src/polybot5m/slug_predictor.py` (`current_slug_score_v2`).

### ns_mrs_v1 — predict **next** slug (legacy, optional)

**When:** at **end** of current slug (with `SLUG_WINNER`), if `next_slug_prediction_enabled: true`.

Uses only the **current** slug's last tick; mean-reversion on previous-window momentum. Historically ~50% on next-slug accuracy. Disabled in favor of v2 when `next_slug_prediction_enabled: false`.

## JSONL events per BTC slug (`exports/trading_process.jsonl`)

Written when `liquidity_maker.trading_process_jsonl` is set (always for slug research rows, independent of `trading_process_log_mode`).

**Timeline for one BTC 5m slug:**

```
CYCLE_START
    ... monitor ticks ...
SLUG_EARLY_TICK          (~30–35s in, if v2 + prev slug available)
SLUG_PREDICTION          (model: ns_mrs_v2, pred_outcome for THIS slug)
    ... monitor continues ...
SLUG_LAST_TICK           (final tick at epoch end)
SLUG_WINNER              (actual win_outcome; spot vs strike)
SLUG_NEXT_PREDICTION     (optional v1 for NEXT slug, if enabled)
CYCLE_END
```

**`SLUG_PREDICTION` fields:** `pred_outcome`, `pred_score`, `pred_strength`, `trade_signal`, `model` (`ns_mrs_v2`).

**Dashboard `pred_correct`:** compares `SLUG_PREDICTION.pred_outcome` to `SLUG_WINNER.win_outcome` on the **same** slug.

On startup the bot prints:

```
BTC predictor: restored previous slug last-tick from trading_process.jsonl
```

when the last `SLUG_LAST_TICK` is loaded (so the first slug after restart can still get v2 predictions).

## Dashboard

Local table over `trading_process.jsonl` (one row per BTC slug):

```bash
cd dashboard
python3 app.py --port 8765
```

Open http://127.0.0.1:8765/ — auto-refresh every 5s, sortable columns, prediction accuracy in header.

### Backfill historical predictions

Slugs recorded before v2 was live have no `SLUG_PREDICTION` rows. Reconstruct them from logs + JSONL:

```bash
PYTHONPATH=src python3 scripts/backfill_slug_predictions.py
```

This inserts `SLUG_EARLY_TICK` + `SLUG_PREDICTION` (`model: ns_mrs_v2_backfill`) before each missing `SLUG_LAST_TICK`. Creates `exports/trading_process.jsonl.bak` on first run.

If port 8765 is in use:

```bash
ss -tlnp | grep 8765
kill <PID>
# or
python3 app.py --port 8766
```

## Current default parameters (`config/default.yaml`)

### Markets

- `liquidity_maker.epoch`: `5m`
- `liquidity_maker.symbols`: `[btc, eth, sol, xrp]`
- `liquidity_maker.cycles`: `0` (run forever)

### Split / merge / redeem

- `split_enabled`: `false`
- `merge_enabled`: `false`
- `redeem_enabled`: `false`

### Monitor / logging

- `monitor_poll_interval_s`: `0.1`
- `monitor_verbose_seconds_before_end`: `165`
- `log_strike_spot_interval_s`: `0.1`
- `spot_minus_strike_difference_rate_lookback_s`: `5`
- `trading_process_jsonl`: `exports/trading_process.jsonl`
- `trading_process_log_mode`: `trades` (`full` = extra INFLUENCE/MONITOR ticks)

### BTC prediction

- `slug_early_prediction_enabled`: `true` — **v2** at ~30–35s
- `slug_early_prediction_min_strength`: `3.0`
- `slug_early_prediction_t_minus_min`: `265.0`
- `slug_early_prediction_t_minus_max`: `270.0`
- `slug_early_prediction_late_join_enabled`: `true`
- `slug_early_prediction_t_minus_late_min`: `200.0`
- `next_slug_prediction_enabled`: `true` / `false` — **v1** at slug end (legacy; set `false` to log only v2)

## Setup

Python 3.11+:

```bash
cd Polymarket-monitoring-bot-6-15
python3 -m venv .venv
source .venv/bin/activate
pip install -U pip
pip install -e ".[relayer]"
```

**After code changes**, reinstall and restart the bot so v2 is loaded:

```bash
pip install -e .
```

## Usage

```bash
polybot5m run --paper                 # paper monitor (recommended)
polybot5m run -c config/default.yaml --paper
polybot5m run                         # live mode
polybot5m run --dry-run
polybot5m run --cycles 5
```

Without install:

```bash
PYTHONPATH=src python3 -m polybot5m.cli run --paper
```

Verify v2 is active after restart:

```bash
tail -f exports/trading_process.jsonl | grep -E 'SLUG_EARLY_TICK|SLUG_PREDICTION'
```

Config overrides use `POLYBOT5M_` with `__` nesting, for example:

- `POLYBOT5M_LIQUIDITY_MAKER__SLUG_EARLY_PREDICTION_ENABLED`
- `POLYBOT5M_EXECUTION__RPC_URL`
- `POLYBOT5M_PRICE_FEED__CHAINLINK__STREAMS_USER_ID`

## Quick config check

```bash
python3 -c "
from polybot5m.config import load_config
c = load_config('config/default.yaml')
lm = c.liquidity_maker
print('markets:', [(m.symbol, m.epoch) for m in lm.markets])
print('v2 early:', lm.slug_early_prediction_enabled, 't_minus', lm.slug_early_prediction_t_minus_min, '-', lm.slug_early_prediction_t_minus_max)
print('v1 next slug:', lm.next_slug_prediction_enabled)
print('jsonl:', lm.trading_process_jsonl)
"
```

## Notes

- Strike/spot metrics are **signals and logs**, not the on-chain settlement oracle.
- v2 backtest on historical logs: ~64% overall, ~71% when `|pred_score| >= 1` (slugs with full early-window coverage).
- First slug after a **cold** start needs a prior `SLUG_LAST_TICK` in JSONL (auto-restored on restart).
- Keep secrets (builder keys, Chainlink creds, private key) in env vars, not committed YAML.
- Test with `--paper` before live execution.
