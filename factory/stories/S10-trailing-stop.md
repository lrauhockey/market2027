# S10 Trailing stop strategy

Depends on: S04, S07. Read first: `docs/PLAN.md`, and `/Volumes/Crucial X9/myfolder/lrau/dev_god/src` `blueprints/alpaca/strategy.py`, `picker.py`.

## Story
As a competitor I take a weekly model pick and manage it with fixed ladder and trailing rules.

## Requirements
1. Implement the PLAN 'Trailing stop' rules as `trailing-stop`, using the `picker` slot.
2. The pick must be a symbol in the S&P 500 or mid cap list with data; otherwise ask once more, then skip the week. Never guess a ticker from free text.
3. Keep the rule check a pure function with sizes as parameters, so S15 can reuse it.

## Acceptance criteria
1. Tests cover every threshold in priority order, gaps through several thresholds, adds happening once, and trailing exits.
2. Tests cover an invalid pick and the three-position limit.
3. `venv/bin/python -m pytest` passes with no network access or API keys.

## Out of scope
- Other strategies.
