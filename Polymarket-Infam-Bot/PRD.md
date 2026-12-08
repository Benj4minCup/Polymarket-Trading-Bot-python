# Infam Bot — product requirements

## Purpose

Enter a Polymarket Up/Down outcome when BTC order-book influence persists, then exit when the bought side’s ask falls off its peak.

## Behavior

1. Resolve the current slug and poll YES/NO books.
2. Compute `inf_btc` from book depth.
3. Buy1 fires once per slug when the influence streak and ask band both hold inside the time window.
4. Sell1 waits for the Buy1 fill, then sells after `sell1_drop_ticks` below the peak ask.
5. A filled Sell1 unlocks Buy1 for a later entry.

Default market epoch is `5m`. Split, merge, and redeem are optional and are not the entry rule.

## Configuration

- `config/default.yaml` — `buy1_*`, `sell1_*`, symbol enable flags
- `.env` — `POLYBOT5M_EXECUTION__*`
- Collateral: pUSD on CLOB V2

## Out of scope

Keyboard trading, copy-trading, and TWAP reversal entries live in other folders.
