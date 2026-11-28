# S06 Leaderboard pages

Depends on: S05. Read first: `docs/PLAN.md`, `docs/design.md`.

## Story
As the owner I want to see who is winning and why.

## Requirements
1. Leaderboard: all competitors ranked by return, with the S&P 500 as a marked reference row and the section 5 measures.
2. Chart of value over time for all competitors and the benchmark, with each series toggleable.
3. Competitor page: positions, trades with reasons, value chart, run history and errors, and the oversold competitor's latest scan (`Runner.latest_report`).
4. Show last update time, stale data, missed runs, and pre-season and dry-run state clearly.
5. A dev command seeds a temporary database with sample data for review.
6. Read only: no page can place or change a trade.

## Acceptance criteria
1. With seeded data the order and numbers match the service.
2. Pages work with an empty season and at phone width.
3. UI follows `docs/design.md`; numbers are monospace.
4. `venv/bin/python -m pytest` passes with no network access or API keys.

## Out of scope
- Login, editing, notifications.
