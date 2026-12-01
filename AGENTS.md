# AGENTS.md

Every factory role reads this file.

## Overview
Market 2027: a personal Flask app where ten simulated trading strategies compete
during 2027 against the S&P 500. **Read `docs/PLAN.md` before any work**: it
holds the rules, decisions and layout. Work is defined by the user stories in
`factory/stories/`, listed in order in `factory/backlog.md`.
Market data limits (feed, staleness, batching, calendar) are in `docs/DATA.md`.
The strategy interface, schedules, runs and the worker are in `docs/RUNNER.md`.
Read `docs/AI-DECISIONS.md` before touching AI strategies or model-picked strategies (trailing stop, congress mirror, wheel): reply format, validation, rejections.
Read `docs/OPTIONS.md` before touching options or the wheel: OCC contracts, the ledger's short puts and covered calls, collateral, settlement, splits and valuation (the options feed's limits are in `docs/DATA.md`).
Read `docs/OVERSOLD.md` before touching the oversold strategy: Williams %R, scan, exits, reports, and the Buffett quality filter on SEC data (SEC limits are in `docs/DATA.md`).
Congressional trade disclosures (sources checked, the House Clerk source, request rules, the store) are in `docs/CONGRESS-DATA.md`.
The test season, `SEASON` (dev, test or real), init, reset and the ops commands are in `docs/TEST-RUN.md`.
Read `docs/RUNBOOK.md` before ops work: the dry run, the launch, sleep and power, failure recovery, the release procedure (tags `season-2027-rN`, `docs/CHANGELOG-season.md`), backups and restore, and `scripts/preflight.py`.
Valuation snapshots, the SPY benchmark and the leaderboard measures are in `docs/METRICS.md`.
The read-only leaderboard, competitor and status (`/status`) pages, their charts (value, drawdown, holdings, return bars, health tiles, run timeline), the drill-down symbol and trade pages, the header strip, trade reasons, the Season changes card and the sample data command are in `docs/LEADERBOARD.md`.

Layout: the contest engine (ledger, fills, runner, schedules) lives in `engine/`;
each strategy lives in `strategies/<name>/` and is registered in
`strategies/__init__.py`; `worker.py` is the scheduler process; season dates,
cash, slippage and competitors are in `config/season.toml` (dev season:
`config/season-dev.toml`).

## Fresh checkout setup
```bash
python3 -m venv venv
if [ -f requirements.txt ]; then venv/bin/pip install -r requirements.txt; fi
main="$(dirname "$(git rev-parse --path-format=absolute --git-common-dir)")"
if [ -f "$main/.env" ]; then cp "$main/.env" .env; fi
```
Always use `venv/bin/python`.

## Dev server
`venv/bin/python app.py --port <port> [--db PATH [--season FILE]]` (default 5080,
bound to 127.0.0.1; without `--db` it shows the active season, `SEASON` in
`.env`). The dev server never starts the scheduler.

## Validation
- Tests: `venv/bin/python -m pytest`
- Build: `venv/bin/python -c "from app import create_app; create_app()"`
- Lint (single file): `venv/bin/ruff check <file>`
- Lint (whole repo): `venv/bin/ruff check .`
- Type-check: none
- Ping every configured model with the real keys: `venv/bin/python scripts/ping_models.py`
- Run the worker (scheduler): `venv/bin/python worker.py [--db PATH [--season config/season.toml]]`
  (without `--db`: the active season, `SEASON` in `.env`; one worker per database)
- Initialise, reset (test season only) or report on the active season: `venv/bin/python scripts/season.py init|reset|report [--db PATH [--season FILE]]`
- Take an on-demand valuation snapshot (never trades): `venv/bin/python scripts/season.py snapshot [--db PATH [--season FILE]]`
- Back up the season database and season file, or restore a backup: `venv/bin/python scripts/season.py backup [--db PATH [--season FILE]]`, `venv/bin/python scripts/season.py restore BACKUP [--db PATH [--season FILE]]`
- Start, stop or check the app and the worker: `venv/bin/python scripts/ops.py start|stop|status [app|worker] [--port N]`
- Install or uninstall the LaunchAgent that starts both at login: `venv/bin/python scripts/ops.py install [--port N]`, `venv/bin/python scripts/ops.py uninstall`
- Check the season is ready to run (real model, Alpaca and SEC requests; writes nothing): `venv/bin/python scripts/preflight.py [--db PATH [--season FILE]]`
- Import new House trade disclosures once, live, into a congress store (never trades): `venv/bin/python scripts/import_congress.py --db PATH [--limit N]`
- Seed a sample season to look at the pages (a new temporary directory; prints the `app.py --db ... --season ...` command): `venv/bin/python scripts/seed_sample.py [--dir DIR]`
- Dry-run one strategy once (manual runs never trade): `venv/bin/python scripts/run_strategy.py COMPETITOR --dry-run --db PATH [--season FILE] [--schedule NAME]`
  (`--list` lists the competitors)

## Safety
- Never send an order to a broker. No code may call a trading or order endpoint;
  Alpaca is used for market data only.
- Tests never use the network or real API keys: mock every external call.
- Dev and test runs use a temporary or dev database, never a season database.
- Never commit `.env`, `data/` or keys.
- The old app at `/Volumes/Crucial X9/myfolder/lrau/dev_god/src` is read-only.

## Conventions
- Python, Flask, SQLite (files under `data/`).
- One blueprint per feature: `routes.py` handles HTTP only, logic lives in
  `service.py` with no Flask imports. APIs return
  `{"success": bool, "data": ..., "error": "..."}`.
- All environment variables are read in `config.py` (python-dotenv) and listed in
  `.env.example` with a comment. Required keys fail loudly at startup; optional
  ones degrade gracefully.
- Model slots live in `config/models.toml`; changing a model is a TOML edit only,
  never a code change.
- LLM calls go only through `llm/`. Each logs model, input tokens, output tokens
  and latency. A failed call never crashes a run or a request.
- UI follows `docs/design.md` strictly: dark theme, CSS variables in
  `static/css/base.css`, monospace for numbers.
- Money is stored and computed exactly (integer or `Decimal`), never float.
- Ledger money is stored as integer cents; quantities and prices as `Decimal`
  text. Only `engine/ledger.py` changes cash or positions.
- Times are stored in UTC and scheduled in America/New_York. Code takes an
  injected clock so tests control time.
- Tests cover the service and engine layers.
