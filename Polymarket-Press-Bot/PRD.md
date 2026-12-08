# Press Bot — product requirements

## Purpose

Give an operator a terminal to select a Polymarket slug and send or cancel limit orders without an automated signal.

## Behavior

1. `polybot5m press` opens a raw-keyboard session.
2. A slug plus Enter loads the event from Gamma and resolves YES and NO token ids.
3. Keys `1`, `2`, `4`, and `5` submit GTC limits using `keyboard_trading` size and price.
4. Key `0` cancels resting orders on that slug.
5. `polybot5m run` is the separate monitor process (strike, TWAP, books). It is not the keyboard UI.

## Configuration

- `config/default.yaml` — `keyboard_trading`
- `.env` — deposit wallet and CLOB credentials
- Collateral: pUSD, CLOB V2

## Constraints

The session needs a TTY. Do not start `press` from a non-interactive supervisor.

## Out of scope

Buy1 streaks, TWAP reversal, and copy-trading are other bots in this repository.
