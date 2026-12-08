# Polymarket Hook Bot

Python bot for Polymarket crypto Up/Down markets. It watches the order book into the last seconds of a slug and trades a two-step limit sequence: **Buy1** when one side’s best ask rises for several ticks inside a price band, then **Buy2** on the opposite outcome. **Risk1** and **Risk2** can hedge after a Buy1 fill.

Collateral is **pUSD** on CLOB V2 (`py-clob-client-v2`). See [V2_MIGRATION.md](V2_MIGRATION.md).

`config/default.yaml` enables Buy1, Risk1, and Risk2. Buy2 is off until `buy2_enabled` is set. `bot.dry_run` is `false`.

## Strategy

Buy1 and Buy2 (`buy_arb_logic.py`), per symbol that has `*_buy_enable`:

- Active only when time remaining is at most `buy1_t_minus_max_s`.
- A side qualifies when its best ask rises for `buy_consecutive_ticks` and stays inside `[buy1_min_best_ask, buy1_max_best_ask]`.
- Optional BTC spot-minus-strike filter: YES requires spot in `[min, max]`; NO requires the mirrored negative band.
- Buy1 is a GTC limit at `buy_limit_price` for `buy_size_shares`.
- Buy2, when enabled, buys the opposite outcome on a later tick. Pairs per slug stop at `buy_max_pairs_per_slug`.

Risk1, after a Buy1 fill and while time remaining is inside the risk window: if the bought side’s best ask falls below `risk1_best_ask_threshold`, sell that side and/or buy the opposite side. Each leg has its own enable flag.

Risk2, after a Buy1 fill: if BTC spot-minus-strike crosses the YES or NO threshold, buy the opposite outcome with the configured size multiple.

The process also logs strike, spot, and optional slug-prediction fields. Those logs are research output. They are not the order trigger.

## Requirements

- Python 3.11+
- A Polymarket deposit wallet funded with pUSD for live buys
- Builder relayer credentials when split, merge, or redeem is enabled

## Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

## Configure

Strategy keys live under `liquidity_maker` in `config/default.yaml` (`buy1_*`, `buy2_*`, `risk1_*`, `risk2_*`, and `btc_buy_enable` / `eth_buy_enable` / `sol_buy_enable` / `xrp_buy_enable`).

Wallet and CLOB secrets use the `POLYBOT5M_` prefix in `.env`.

## Run

```bash
polybot5m run
polybot5m run --dry-run
polybot5m run --paper
polybot5m --config config/default.yaml run --cycles 1
```

`--dry-run` logs orders and skips live submission. `--paper` turns on the paper account and clears dry-run.

## Layout

| Path | Role |
|------|------|
| `src/polybot5m/buy_arb_logic.py` | Buy1 / Buy2 ask-streak gate |
| `src/polybot5m/risk1_logic.py` | Post-fill ask dump and hedge |
| `src/polybot5m/risk2_logic.py` | Post-fill spot hedge |
| `src/polybot5m/execution/executor.py` | Monitor loop and order calls |
| `src/polybot5m/engine.py` | Epoch orchestration |
| `config/default.yaml` | Flags and thresholds |

Trading crypto prediction markets can lose the full amount committed to an order. Run `--dry-run` or `--paper` before a funded wallet.
