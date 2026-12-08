# Polymarket Hug Bot (multi-wallet)

Python bot for Polymarket crypto Up/Down markets. The active strategy is **buy1**: when BTC and ETH best asks on the same outcome (YES or NO) sit inside configured bands, the bot places a GTC limit buy on every configured wallet.

Collateral is **pUSD** on CLOB V2 (`py-clob-client-v2`). See [V2_MIGRATION.md](V2_MIGRATION.md).

Optional epoch phases (`merge`, `split`, `redeem`) are implemented and **off** in `config/default.yaml`.

## Strategy

On each aligned BTC and ETH monitor tick:

1. Remaining time is inside `trigger_time_end_sec` … `trigger_time_start_sec`.
2. The clock is outside the per-weekday UTC sleep windows (`buy1.sleep_schedule`).
3. BTC YES (or NO) ask is inside `[btc_ask_min, btc_ask_max]` and the ETH ask on that same side is inside `[eth_ask_min, eth_ask_max]`. If both BTC sides qualify, the tick is skipped.
4. Spot-minus-strike filters pass when `sms_filters_enabled` is true.
5. The condition holds for `monitoring_cycles` consecutive ticks.
6. One GTC limit buy is sent per enabled leg (`BTC_buy_enable`, `ETH_buy_enable`) and side (`yes_buy_enable`, `no_buy_enable`), once per epoch, on wallet 0 and each extra wallet (`_1` … `_19`).

The bot skips a side it already holds above `balance_epsilon`.

## Requirements

- Python 3.11+
- Polygon deposit wallet (signature type 3) funded with pUSD for live orders
- Builder relayer credentials if split, merge, redeem, or deposit-wallet deploy is enabled

## Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

## Configure

| File | Role |
|------|------|
| `config/default.yaml` | Markets, buy1 bands, sleep windows, paper settings |
| `.env` | Wallet keys and CLOB credentials (`POLYBOT5M_` prefix) |

`bot.dry_run` in the default config is `false`. Use `--dry-run` to log orders without sending them, or `--paper` to run the paper path.

Extra buy1 wallets are `POLYBOT5M_EXECUTION__PRIVATE_KEY_1` (through `_19`) plus matching API credentials and funder addresses.

## Run

```bash
polybot5m run
polybot5m run --dry-run
polybot5m run --paper
polybot5m run --cycles 1
```

Config path: `polybot5m --config config/default.yaml run`.

Buy1 research tools:

```bash
polybot5m-buy1-backtest
polybot5m-buy1-paper-dashboard
```

## Layout

| Path | Role |
|------|------|
| `src/polybot5m/engine.py` | Epoch loop |
| `src/polybot5m/execution/executor.py` | Per-market monitor |
| `src/polybot5m/execution/buy1_coordinator.py` | BTC+ETH trigger and multi-wallet orders |
| `src/polybot5m/execution/buy1_sms.py` | Spot-minus-strike filters |
| `src/polybot5m/execution/buy1_sleep.py` | Weekday sleep windows |
| `src/polybot5m/execution/wallets.py` | Numbered wallet clients |
| `config/default.yaml` | Runtime configuration |

Trading crypto prediction markets can lose the full amount committed to an order. Confirm `dry_run` or `paper` before using a funded wallet.
