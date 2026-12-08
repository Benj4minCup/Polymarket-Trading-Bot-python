# End-cycle sniper — product requirements

## Purpose

Trade Polymarket Up/Down slugs near resolution using TWAP-versus-spot reversal, a late rising ask, and an ask-band entry, with hedges and stops after Buy1 and Buy3. Pre-sign the fast path so submission does not wait on a fresh signature.

## Behavior

1. Resolve the slug and poll books, strike, TWAP, Chainlink mid, and Coinbase deltas.
2. When `buy1_presign_enabled`, keep signed Buy1 and risk orders ready.
3. Submit Buy1 when the reversal gate passes. Risk1 and Risk3 can hedge from submission; Risk2 sells after the fill shows up in balances.
4. Submit Buy2 on its own rising-ask gate.
5. Submit Buy3 on the ask-band gate. Sell1 hedges from submission; Sell2 sells after the fill.

Default YAML enables Buy1 and pre-sign and keeps `bot.dry_run: true`.

## Configuration

- `config/default.yaml` — `buy1_*`, `buy2_*`, `buy3_*`, `risk*`, `sell*`, `bot.sleep`
- `.env` — `POLYBOT5M_EXECUTION__*` and optional Chainlink credentials
- Collateral: pUSD, CLOB V2

## Out of scope

Multi-wallet hug entries, keyboard hotkeys, and Rust copy-trading are other folders.
