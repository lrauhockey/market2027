# S02 Ledger and fills

Depends on: S01. Read first: `docs/PLAN.md`.

## Story
As the contest I need one ledger so that every competitor's money is counted the same way.

## Requirements
1. SQLite schema: competitors, cash, positions, orders, fills, and an append-only cash journal. Schema versioned.
2. `config/season.toml` holds dates, starting cash, slippage and the ten competitors of PLAN section 1.
3. Initialising a season creates each competitor with $100,000. It refuses to overwrite an existing season database.
4. An order has competitor, symbol, asset class (stock, crypto), side and quantity or dollar amount. The engine fills it from a quote it is given, applying D5 slippage. Callers cannot pass a fill price.
5. Reject, with a stored reason: insufficient cash, selling more than held, non-positive amounts, missing or stale quote, market closed (as told by a calendar interface).
6. Positions keep average cost; sells record realized profit. Fractional crypto, whole shares for stocks.
7. Stock splits adjust quantity and average cost through an explicit engine call, recorded in the journal.
8. Fills are atomic and safe if two processes touch the database. A repeated order key fills once.

## Acceptance criteria
1. Tests show buy, partial sell and full sell produce hand-calculated cash, cost and profit, including slippage.
2. Tests show every rejection reason leaves cash and positions unchanged.
3. For any competitor, starting cash plus journal entries equals current cash.
4. Money arithmetic uses no floats.
5. `venv/bin/python -m pytest` passes with no network access or API keys.

## Out of scope
- Options (S13).
- Fetching prices (S03).
- UI.
