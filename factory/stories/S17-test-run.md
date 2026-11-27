# S17 Test run before the season

Depends on: S04. Read first: `docs/PLAN.md`.

## Story
As the owner I want to run the contest for real-time testing now, and start over with a clean season on 2027-01-01.

## Requirements
1. A test season with its own config and database, starting when it is initialised, with the same cash, slippage and competitors as the real season. The real season config keeps its start of 2027-01-04 09:30 ET.
2. Config chooses which season the app and worker use. Both show or print which one is active.
3. A command initialises the test season. A reset command moves the old test database to a dated archive file and creates a fresh one. Reset refuses to touch the real season database.
4. Scripts to start, stop and check the app and the worker, preventing a second worker. The worker keeps the Mac awake while it runs (`caffeinate`).
5. A command prints each competitor's cash, positions, recent fills and recent runs, for use before the leaderboard exists.
6. `docs/TEST-RUN.md`: run the test from a separate clone, how to update that clone after later merges, when a reset is needed (a database layout change), and the 2027-01-01 reset to the real season.
7. Competitors whose strategy arrives after the test starts begin trading once the clone is updated, without a reset.

## Acceptance criteria
1. Tests show initialise and reset, that the archive keeps the old data, and that reset refuses the real season.
2. Tests show a second worker is refused.
3. `venv/bin/python -m pytest` passes with no network access or API keys.

## Out of scope
- Restart after reboot (launchd), scheduled backups, status page and release tags (S16).
