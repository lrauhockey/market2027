# S08 Oversold strategy

Depends on: S04. Read first: `docs/PLAN.md`, and `/Volumes/Crucial X9/myfolder/lrau/dev_god/src` `blueprints/buffet/technical_indicators.py`, `technical_only.py`.

## Story
As a competitor I buy oversold S&P 500 stocks and sell on recovery, loss or time.

## Requirements
1. Implement the PLAN 'Oversold' rules as the `oversold` competitor, without the quality filter (S09 adds it) but with a clear place for it.
2. Williams %R and trend values ported from the old scanner, computed with pandas (no TA-Lib).
3. Each scan stores its candidates and why each was bought or skipped. Show the latest scan on the competitor page.

## Acceptance criteria
1. %R matches hand-calculated values on fixture data.
2. Tests show each of the three exits, the five-position limit, ranking order and no re-buy of a held stock.
3. `venv/bin/python -m pytest` passes with no network access or API keys.

## Out of scope
- Buffett filter.
