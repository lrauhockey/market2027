# S03 Market data and calendar

Depends on: S01. Read first: `docs/PLAN.md`, and `/Volumes/Crucial X9/myfolder/lrau/dev_god/src` `blueprints/buffet/price_data.py`.

## Story
As the engine I need current and historical prices from one source so that fills and values are consistent.

## Requirements
1. Provider interface: latest quote with timestamp, daily bars, and market calendar, for stocks and crypto.
2. Alpaca implementation using market data and calendar reads only. Keys from `config.py`, using the names already in the owner's `.env`: `ALPACA_KEY1` and `ALPACA_SECRET1`. Do not use `ALPACA_ENDPOINT` (a trading endpoint).
3. A fake provider for tests and offline development.
4. Caching, batching for about 500 symbols, rate-limit retry, and a staleness limit per asset class.
5. US market hours, holidays and early closes for 2026 and 2027.
6. Ticker lists in the repo: S&P 500, the small and mid cap universe (converted from the old app's `data/microcap/russell_2000.xlsx`), and crypto symbols.
7. `scripts/check_data.py` reports, with real keys, which symbols return data and which feed is used. Record any limits of the account's data plan in `docs/DATA.md`; drop crypto symbols with no data from config.

## Acceptance criteria
1. Tests cover stale quotes, a missing symbol, retry, a holiday and an early close.
2. No code references a trading or order endpoint.
3. `check_data.py` runs without keys by printing a clear message.
4. `venv/bin/python -m pytest` passes with no network access or API keys.

## Out of scope
- Options data (S13).
- Fundamentals (S09).
