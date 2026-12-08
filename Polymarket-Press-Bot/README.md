# Polymarket Press Bot

Manual keyboard trading for Polymarket Up/Down markets. You select a market slug, then place or cancel GTC limit orders with number keys. There is no automatic entry strategy on the `press` command.

The same package can still run the epoch monitor (`polybot5m run`) for strike, Chainlink TWAP, and order-book logs. Use `press` when you want to send orders yourself.

Collateral is **pUSD** on CLOB V2 (`py-clob-client-v2`). See [V2_MIGRATION.md](V2_MIGRATION.md).

## Keys

| Input | Action |
|-------|--------|
| Type a slug, then Enter | Load that market and show the selection |
| `1` | Buy limit on Yes / Up |
| `2` | Buy limit on No / Down |
| `4` | Sell limit on Yes / Up |
| `5` | Sell limit on No / Down |
| `0` | Cancel unfilled limit orders on the selected slug |

Size and price come from `keyboard_trading` in `config/default.yaml` (`buy_shares`, `buy_price`, `sell_shares`, `sell_price`, `order_type`). Default order type is GTC.

## Requirements

- Python 3.11+
- An interactive terminal. Hotkeys read stdin and will not work under a background process manager.
- For live orders: deposit-wallet private key, pUSD for buys, and outcome tokens for sells

## Install

From this folder:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

## Run

```bash
polybot5m press
polybot5m press --dry-run
```

`--dry-run` prints the order and does not submit it.

The monitor loop is separate:

```bash
polybot5m run
polybot5m run --paper
```

`run` follows `liquidity_maker` (books, strike, TWAP). It does not read the keyboard.

A local table over `exports/trading_process.jsonl` is available when the `dashboard/` app is present:

```bash
polybot5m-dashboard
```

## Layout

| Path | Role |
|------|------|
| `src/polybot5m/keyboard_trading.py` | Slug select and hotkeys |
| `src/polybot5m/cli.py` | `press` and `run` commands |
| `config/default.yaml` | `keyboard_trading` sizes and prices |
| `.env` | `POLYBOT5M_EXECUTION__*` wallet fields |

Limit orders rest until they fill or you cancel them. A live keypress spends collateral or tokens immediately when `dry_run` is off.
