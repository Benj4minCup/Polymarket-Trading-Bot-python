# Hook Bot — product requirements

## Purpose

Buy a rising ask in the final seconds of a Polymarket Up/Down slug, optionally buy the opposite token, and hedge a Buy1 fill when the ask collapses or spot-minus-strike crosses a threshold.

## Behavior

1. Resolve slugs for `liquidity_maker.symbols` (default epoch `5m`).
2. Poll YES/NO books and BTC/ETH spot versus strike.
3. When `buy1_enabled` and the symbol buy flag are on, fire Buy1 after a rising-ask streak inside the ask band.
4. When `buy2_enabled`, schedule the opposite-side buy (Buy2) up to `buy_max_pairs_per_slug`.
5. After a Buy1 fill, evaluate Risk1 (ask threshold) and Risk2 (spot-minus-strike) independently.

Split, merge, and redeem remain optional `liquidity_maker` phases. They are not the entry signal.

## Configuration

- `config/default.yaml` — buy and risk thresholds
- `.env` — `POLYBOT5M_EXECUTION__PRIVATE_KEY` and related CLOB fields
- Collateral: pUSD, CLOB V2, deposit wallet signature type 3

## Out of scope

This bot does not copy other traders and does not take keyboard hotkeys. Those are separate folders in this repository.
