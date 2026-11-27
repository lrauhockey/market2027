# S12 AI crypto portfolios

Depends on: S04, S07. Read first: `docs/PLAN.md`, and `/Volumes/Crucial X9/myfolder/lrau/dev_god/src` `blueprints/microcap/crypto_predictor_service.py`.

## Story
As the owner I want the same three-model comparison in crypto.

## Requirements
1. One strategy, three competitors, rules per PLAN 'AI crypto', prompt in a file with recent price history.
2. Same validation, rejection recording and sell-before-buy order as stock decisions.

## Acceptance criteria
1. Tests cover the cash floor, position limit, unknown symbol, fractional fills, weekend runs and a triggered stop.
2. The three competitors send identical prompts for identical accounts.
3. `venv/bin/python -m pytest` passes with no network access or API keys.

## Out of scope
- Leverage, shorting, more symbols.
