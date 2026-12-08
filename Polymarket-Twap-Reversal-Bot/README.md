# Polymarket TWAP Reversal Bot

Python bot for Polymarket crypto Up/Down markets. It compares the epoch strike with Chainlink TWAP (or the Polymarket RTDS relay) and can buy the side that disagrees with spot late in the slug.

Three entry gates ship in this folder. In `config/default.yaml` they are **disabled** and `bot.dry_run` is **true**, so a default run only monitors books, strike, and TWAP until you turn a gate on.

Collateral is **pUSD** on CLOB V2 (`py-clob-client-v2`). See [V2_MIGRATION.md](V2_MIGRATION.md).

## Strategy

All gates are under `liquidity_maker`.

**Buy1** (`buy1_logic.py`), default symbol `btc` / `5m`:

- Window: `buy1_t_minus_min_s` < time remaining ≤ `buy1_t_minus_max_s`.
- Spot distance from TWAP stays within `buy1_spot_abs_max`.
- TWAP and spot have opposite signs, and the TWAP magnitude is at least `buy1_twap_vs_spot_mult` times spot, over `buy1_lookback_ticks`.
- Buys that outcome at `buy1_limit_price`, up to `buy1_max_buys_per_slug`.

**Buy2** uses the same reversal test and also requires the target side’s best ask to be at least `buy2_min_best_ask`.

**Buy3** (`buy3_logic.py`), default `eth` / `5m`:

- Last seconds of the slug (`buy3_t_minus_*`).
- Spot within `buy3_spot_abs_max`.
- One side’s ask is rising for `buy3_rising_ask_ticks` and the spread stays within `buy3_max_spread`.
- Ask is at least `buy3_min_best_ask`.

Settlement labels used in research logs: YES if resolution TWAP is greater than or equal to the strike at slug end, otherwise NO.

## Requirements

- Python 3.11+
- For `spot_provider: chainlink_twap`: Chainlink Data Streams credentials in `.env`
- Default `polymarket_rtds` does not need those credentials
- A funded deposit wallet only when a buy gate is enabled and dry-run is off

## Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

## Run

```bash
polybot5m run
polybot5m run --dry-run
polybot5m run --paper
polybot5m-dashboard
```

Enable entries in `config/default.yaml` (`buy1_enabled`, `buy2_enabled`, `buy3_enabled`) and set `bot.dry_run` to `false` for live CLOB orders. `--paper` uses the virtual account and turns dry-run off for that process.

Markets are `liquidity_maker.markets` (symbol and epoch pairs).

## Layout

| Path | Role |
|------|------|
| `src/polybot5m/buy1_logic.py` | TWAP-versus-spot reversal |
| `src/polybot5m/buy2_logic.py` | Reversal plus minimum ask |
| `src/polybot5m/buy3_logic.py` | Late rising-ask entry |
| `src/polybot5m/data/chainlink_twap_feed.py` | Chainlink TWAP |
| `src/polybot5m/data/polymarket_rtds_feed.py` | RTDS TWAP relay |
| `src/polybot5m/engine.py` | Epoch loop |
| `dashboard/` | Local table for `exports/trading_process.jsonl` |

A disabled gate sends no orders. A live gate can lose the full order amount. Keep `dry_run: true` until the thresholds are the ones you intend to trade.
