# S15 Congress mirror strategy

Depends on: S10, S14. Read first: `docs/PLAN.md`, `docs/CONGRESS-DATA.md`, and `/Volumes/Crucial X9/myfolder/lrau/dev_god/src` `blueprints/alpaca/congress_strategy.py`.

## Story
As a competitor I mirror one politician's disclosed trades.

## Requirements
1. Implement the PLAN 'Congress mirror' rules as `congress`, choosing monthly with the `picker` slot.
2. Act only on disclosures published since the last processed one, and on the season's first run only those from the previous 45 days.
3. Reuse the S10 rule check. Skip options, cash funds and symbols without data, recording why.
4. Changing politician keeps current positions, managed by the stop rules.

## Acceptance criteria
1. Tests cover new buy, sell, duplicate, ten-position limit, politician change and source outage.
2. `venv/bin/python -m pytest` passes with no network access or API keys.

## Out of scope
- Following several politicians.
