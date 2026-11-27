# S16 Operations and season launch

Depends on: S06, S09-S13, S15. Read first: `docs/PLAN.md`.

## Story
As the owner I want a dry run and a clean, safe season launch on my Mac.

## Requirements
1. Separate dev, dry-run and season databases chosen by config.
2. Scripts to start, stop and check app and worker, restarting after reboot (launchd), preventing duplicate workers.
3. Daily database backup and a tested restore.
4. A status page: worker heartbeat, last and next runs, errors, data and model failures.
5. Release procedure per D8: tag, update the season clone, record it in `docs/CHANGELOG-season.md`.
6. A preflight command checks keys, data, every model slot, calendar and all ten competitors.
7. `docs/RUNBOOK.md`: dry run, launch on 2027-01-04, sleep and power settings, failure recovery.

## Acceptance criteria
1. Preflight passes with fakes and reports each failure clearly.
2. A simulated week over a weekend and holiday with all ten competitors and fake data completes with no errors.
3. A restore from backup reproduces the leaderboard.
4. `venv/bin/python -m pytest` passes with no network access or API keys.

## Out of scope
- Cloud hosting, notifications.
