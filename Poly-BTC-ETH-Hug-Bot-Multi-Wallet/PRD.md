# Hug Bot — product requirements

## Purpose

Place paired limit buys on Polymarket BTC and ETH Up/Down markets when both books show the same outcome inside a price band, and repeat that order across a set of deposit wallets.

## Users

An operator running one process against short-dated crypto markets (default epoch `5m`) with one or more Polymarket deposit wallets.

## Behavior

1. Resolve the current slug for each symbol in `liquidity_maker.symbols`.
2. Poll YES/NO books and record strike versus spot (Chainlink and Coinbase).
3. Evaluate buy1 only when BTC and ETH ticks are time-aligned.
4. After the streak, SMS, and sleep checks pass, submit one GTC buy per enabled leg and wallet.
5. Reset the once-per-epoch latch on the next cycle.

Merge, split, and redeem stay available behind `liquidity_maker` flags. The default configuration leaves them disabled.

## Configuration

- Strategy: `buy1` in `config/default.yaml`
- Secrets: `POLYBOT5M_EXECUTION__*` in `.env`, including numbered wallets `_1` … `_19`
- Collateral: pUSD on Polygon, CLOB V2

## Out of scope

Copy-trading, keyboard order entry, and TWAP reversal gates are separate bots in this repository.
