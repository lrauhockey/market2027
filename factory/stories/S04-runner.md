# S04 Strategy runner and scheduler

Depends on: S02, S03. Read first: `docs/PLAN.md`.

## Story
As the owner I want strategies to run on their own schedules so that the contest needs no manual work.

## Requirements
1. Strategy interface: id, schedules, and `run(context)` returning order requests. Context gives a read-only account view, market data, clock and a per-strategy state store.
2. Registry built from `config/season.toml`. Competitors without code yet are listed as not implemented.
3. Runner records every run (start, end, status, orders, error). One strategy failing never stops others. The same strategy never runs twice at once, and a scheduled slot runs at most once.
4. `worker.py` runs the schedules in America/New_York with market-calendar awareness. A missed slot is recorded as missed and not replayed, except that a run less than 15 minutes late still executes.
5. A command runs one strategy once, with a dry-run mode that records orders without filling them.
6. A buy-and-hold SPY example strategy, usable only in tests and dev.

## Acceptance criteria
1. Tests with a fake clock show correct run times across a weekend, a holiday and a daylight-saving change.
2. Tests show failure isolation, no double run and missed-slot handling.
3. A dry run leaves cash and positions unchanged.
4. `venv/bin/python -m pytest` passes with no network access or API keys.

## Out of scope
- Real strategies.
