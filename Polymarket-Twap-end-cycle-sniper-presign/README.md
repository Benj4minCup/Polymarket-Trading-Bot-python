# Polymarket TWAP End-Cycle Sniper (pre-sign)

Python bot for Polymarket crypto Up/Down markets, aimed at the last portion of a slug. It logs strike, resolution TWAP, YES/NO books, Chainlink mid, and Coinbase tick changes, then runs two order tracks. Buy and hedge orders can be **signed ahead of the trigger** and submitted when the gate passes (`buy1_presign.py`).

Collateral is **pUSD** on CLOB V2 (`py-clob-client-v2`). See [V2_MIGRATION.md](V2_MIGRATION.md).

`config/default.yaml` enables Buy1 and pre-sign. `bot.dry_run` is `true`, so orders are built and logged until you set `dry_run: false` or pass `--paper`.

## Tracks

Configured under `liquidity_maker`. Defaults target `btc` / `5m` unless a `*_symbol` or `*_epoch` field says otherwise.

**Track A — Buy1, then Risk1 / Risk2 / Risk3**

- **Buy1:** late window, spot within `buy1_spot_abs_max`, TWAP and spot opposite in sign with TWAP at least `buy1_twap_vs_spot_mult` times spot, over `buy1_lookback_ticks`. Optional ask floor `buy1_min_best_ask`.
- **Pre-sign:** when `buy1_presign_enabled`, sign Buy1 and the related risk orders before the trigger and post the signed order on the signal.
- **Risk1:** after Buy1 is submitted, a Coinbase tick delta beyond `d_cb_btc_threshold` buys the opposite side if that ask is at least `opposite_ask_min`.
- **Risk2:** after the Buy1 fill (remaining balance versus baseline), sell the bought side when best bid stays at or below `bid_max` for `low_bid_ticks`.
- **Risk3:** after Buy1, hedge the opposite side when the Coinbase delta crosses a bound scaled from `cl_btc_minus_twap_60s`.

**Track B — Buy2**

- Last seconds. `buy2_rising_ticks` strict ask increases and last ask at least `buy2_min_best_ask`. Independent of Buy1.

**Track C — Buy3, then Sell1 / Sell2**

- **Buy3:** time remaining inside `buy3_t_minus_min_s` … `buy3_t_minus_max_s`, one side’s ask inside `[buy3_min_best_ask, buy3_max_best_ask]` (higher ask if both qualify). Optional spot-versus-Chainlink gate.
- **Sell1:** after Buy3 is submitted, Coinbase tick delta buys the opposite side (hedge buy, same shape as Risk1).
- **Sell2:** after the Buy3 fill, sell when best bid stays at or below `bid_max` for `low_bid_ticks`.

Research label at slug end: YES if resolution TWAP is greater than or equal to the strike, otherwise NO.

## Requirements

- Python 3.11+
- `price_feed.spot_provider` default is Chainlink TWAP style (`chainlink_twap`) or Polymarket RTDS, set in YAML
- Deposit wallet and pUSD only for live submission (`dry_run: false`)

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

Live CLOB submission requires `bot.dry_run: false` in config (or rely on `--paper` for virtual fills). Pre-sign still needs CLOB credentials so orders can be signed.

## Layout

| Path | Role |
|------|------|
| `src/polybot5m/buy1_logic.py` | Reversal entry |
| `src/polybot5m/buy1_presign.py` | Sign-ahead for Buy1 and risk orders |
| `src/polybot5m/buy2_logic.py` | Rising-ask entry |
| `src/polybot5m/buy3_logic.py` | Ask-band entry |
| `src/polybot5m/risk1_logic.py` | Coinbase hedge after Buy1 |
| `src/polybot5m/risk2_logic.py` | Bid stop after Buy1 fill |
| `src/polybot5m/risk3_logic.py` | TWAP-scaled Coinbase hedge after Buy1 |
| `src/polybot5m/sell1_logic.py` | Coinbase hedge after Buy3 |
| `src/polybot5m/sell2_logic.py` | Bid stop after Buy3 fill |
| `config/default.yaml` | Gates, sizes, sleep windows |

Signed live orders can fill as soon as they are posted. Leave `dry_run: true` until the gates match the risk you accept.
