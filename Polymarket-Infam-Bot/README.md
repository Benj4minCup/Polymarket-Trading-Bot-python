# Polymarket Infam Bot

Python bot for Polymarket crypto Up/Down markets. **Buy1** buys YES or NO when the BTC order-book influence score (`inf_btc`) holds beyond a threshold for several ticks and the chosen side’s ask stays inside a band. **Sell1** then trails the fill and sells if the ask stays below its peak.

Collateral is **pUSD** on CLOB V2 (`py-clob-client-v2`). See [V2_MIGRATION.md](V2_MIGRATION.md).

`config/default.yaml` enables Buy1 and Sell1. `bot.dry_run` is `false`.

## Strategy

Buy1 (`buy1_logic.py`), inside `buy1_t_minus_min_s` … `buy1_t_minus_max_s`:

- YES when `inf_btc` stays at or above `buy1_yes_min_inf_btc` for `buy1_consecutive_ticks`, and the YES ask stays in `[buy1_min_best_ask, buy1_max_best_ask]`.
- NO when `inf_btc` stays at or below `buy1_no_max_inf_btc` for the same streak, with the NO ask in that band.
- One buy per slug by default (`buy1_max_buys_per_slug`), GTC at `buy1_limit_price`.
- While Sell1 still holds the position (`position_locked`), Buy1 does not re-enter.

Sell1 (`sell1_logic.py`), after the Buy1 fill is matched:

- Track the peak ask on the bought side.
- If the ask stays below that peak for `sell1_drop_ticks` monitor ticks, send a GTC sell at `sell1_limit_price`.
- After the sell fills, the Buy1 lock clears so another Buy1 can fire on a later slug.

Symbol gates are `btc_buy_enable`, `eth_buy_enable`, `sol_buy_enable`, and `xrp_buy_enable` under `liquidity_maker`. The influence input is the BTC book metric.

## Requirements

- Python 3.11+
- Deposit wallet funded with pUSD for live orders
- Builder relayer credentials if split, merge, or redeem is turned on

## Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

## Configure

Edit `liquidity_maker.buy1_*` and `sell1_*` in `config/default.yaml`. Put the private key and CLOB fields in `.env` (`POLYBOT5M_` prefix).

## Run

```bash
polybot5m run
polybot5m run --dry-run
polybot5m run --paper
polybot5m --config config/default.yaml run --cycles 1
```

## Layout

| Path | Role |
|------|------|
| `src/polybot5m/buy1_logic.py` | Influence streak entry |
| `src/polybot5m/sell1_logic.py` | Peak-ask trail exit |
| `src/polybot5m/execution/executor.py` | Monitor loop |
| `src/polybot5m/engine.py` | Epoch orchestration |
| `config/default.yaml` | Thresholds and sizes |

Trading crypto prediction markets can lose the full amount committed to an order. Use `--dry-run` or `--paper` before a funded wallet.
