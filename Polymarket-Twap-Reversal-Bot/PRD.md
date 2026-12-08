# TWAP Reversal Bot — product requirements

## Purpose

Monitor Polymarket Up/Down slugs against strike and TWAP, and optionally buy when TWAP and spot disagree near the end of the slug.

## Behavior

1. Resolve each configured symbol and epoch.
2. Poll YES/NO books and a TWAP spot (`chainlink_twap` or `polymarket_rtds`).
3. If `buy1_enabled`, apply the opposite-sign TWAP-versus-spot test on `buy1_symbol` / `buy1_epoch`.
4. If `buy2_enabled`, apply that test plus a minimum best ask.
5. If `buy3_enabled`, apply the late rising-ask and spread test on `buy3_symbol` / `buy3_epoch`.

The shipped YAML leaves all three gates off and `bot.dry_run` true. That run is monitor-only until an operator enables a gate.

## Configuration

- `config/default.yaml` — `buy1_*`, `buy2_*`, `buy3_*`, `price_feed`
- `.env` — wallet fields and optional Chainlink stream credentials
- Collateral: pUSD, CLOB V2

## Out of scope

Pre-signed sniper orders, keyboard hotkeys, and copy-trading are other folders.
