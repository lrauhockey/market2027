# S13 Wheel strategy and options

Depends on: S04, S07. Read first: `docs/PLAN.md`, and `/Volumes/Crucial X9/myfolder/lrau/dev_god/src` `blueprints/alpaca/wheel_strategy.py`.

## Story
As a competitor I sell cash-secured puts and covered calls.

## Requirements
1. Extend ledger, valuation and data for short puts and covered calls only: option chain and bid/ask quotes, collateral reserved, premium received, buy to close, expiry, assignment and call-away.
2. Expiry settles from the underlying's closing price on expiry day (in the money = assigned). No early assignment.
3. Implement the PLAN 'Wheel' rules as `wheel`, using the `picker` slot.
4. No usable quote means no trade. Record the limits of the options data feed in `docs/DATA.md`.
5. The competitor page shows open cycles and premium collected.

## Acceptance criteria
1. Tests walk a full cycle (put, assignment, call, called away) with hand-calculated cash.
2. Tests cover early 50% close, worthless expiry, collateral blocking a trade, a split during a cycle (documented handling) and missing quotes.
3. `venv/bin/python -m pytest` passes with no network access or API keys.

## Out of scope
- Any other options strategy, naked calls.
