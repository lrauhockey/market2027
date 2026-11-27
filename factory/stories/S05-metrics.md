# S05 Valuation, benchmark and metrics

Depends on: S02, S03. Read first: `docs/PLAN.md`.

## Story
As the owner I want every competitor valued the same way so that the ranking is trustworthy.

## Requirements
1. Value each competitor at 16:00 ET each market day, plus on demand. Weekends and holidays also snapshot daily at 16:00 ET so crypto is tracked.
2. Benchmark per D4, from the season start.
3. Service computing the PLAN section 5 measures (AI cost may be zero until S07 provides it).
4. A missing price uses the last good one and marks the snapshot as stale.

## Acceptance criteria
1. Tests compare each measure against hand-calculated fixtures, including a competitor with no trades.
2. Running a snapshot twice for one time stores one row.
3. `venv/bin/python -m pytest` passes with no network access or API keys.

## Out of scope
- UI (S06).
