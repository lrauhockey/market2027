# market2027

Market 2027 is a personal Flask app in which ten simulated trading strategies
compete during 2027 against the S&P 500. See `docs/PLAN.md` for the rules and
layout.

## Setup
```bash
python3 -m venv venv
if [ -f requirements.txt ]; then venv/bin/pip install -r requirements.txt; fi
main="$(dirname "$(git rev-parse --path-format=absolute --git-common-dir)")"
if [ -f "$main/.env" ]; then cp "$main/.env" .env; fi
```

## Commands
- Run the dev server (the leaderboard at `http://127.0.0.1:5080/`, the status page at `/status`): `venv/bin/python app.py --port 5080 [--db PATH [--season FILE]]` (without `--db`: the active season, `SEASON` in `.env`: `dev`, `test` or `real`)
- Write a sample season and print the `app.py` command that shows it: `venv/bin/python scripts/seed_sample.py [--dir DIR]`
- The leaderboard and competitor pages and their charts, the drill-down symbol and trade pages, the status page health tiles and run timeline, trade reasons and the sample data: see `docs/LEADERBOARD.md`
- Run the tests: `venv/bin/python -m pytest`
- Lint: `venv/bin/ruff check .`
- Check the interpreter: `venv/bin/python check_python.py`
- Check market data with the real keys, options included (run it in market hours for quote ages): `venv/bin/python scripts/check_data.py`
- Ping every configured model with the real keys: `venv/bin/python scripts/ping_models.py`
- Run the worker (scheduler): `venv/bin/python worker.py [--db PATH [--season config/season.toml]]` (without `--db`: the active season, `SEASON` in `.env`)
- Initialise, reset (test season only) or report on the active season: `venv/bin/python scripts/season.py init|reset|report [--db PATH [--season FILE]]`
- Take an on-demand valuation snapshot (never trades): `venv/bin/python scripts/season.py snapshot [--db PATH [--season FILE]]`
- Valuation snapshots, the SPY benchmark and the leaderboard measures: see `docs/METRICS.md`
- Start, stop or check the app and the worker: `venv/bin/python scripts/ops.py start|stop|status [app|worker] [--port N]`
- Install or uninstall the LaunchAgent that starts the app and the worker at each login: `venv/bin/python scripts/ops.py install [--port N]`, `venv/bin/python scripts/ops.py uninstall`
- Back up the season database now, or restore a backup: `venv/bin/python scripts/season.py backup [--db PATH [--season FILE]]`, `venv/bin/python scripts/season.py restore BACKUP [--db PATH [--season FILE]]`
- Check the season is ready to run (keys, database, competitors, calendar, models, market data, SEC, congress store; writes nothing): `venv/bin/python scripts/preflight.py [--db PATH [--season FILE]]`
- The dry run, the launch, sleep and power, failure recovery, releases and backups: see `docs/RUNBOOK.md`
- Changes to the season after the 2027-01-01 freeze (shown on the leaderboard): see `docs/CHANGELOG-season.md`
- Run the test season before 2027, and switch to the real season: see `docs/TEST-RUN.md`
- Dry-run one strategy once (manual runs never trade): `venv/bin/python scripts/run_strategy.py COMPETITOR --dry-run --db PATH [--season FILE] [--schedule NAME]`
- Try the example strategy in dev: see `docs/RUNNER.md`
- How AI strategies' model replies become orders, and the AI crypto, AI stock, trailing stop, congress mirror and wheel strategies: see `docs/AI-DECISIONS.md`
- The wheel's options (OCC contracts, short puts and covered calls, collateral, settlement, splits, a worked cycle): see `docs/OPTIONS.md`
- Import new House trade disclosures once, live, into a congress store (never trades): `venv/bin/python scripts/import_congress.py --db PATH [--limit N]`
- Congress disclosure sources, the House Clerk source and the store: see `docs/CONGRESS-DATA.md`
- The oversold strategy (Williams %R scan, exits, scan reports, the Buffett quality filter on SEC data; set `SEC_USER_AGENT` in `.env`): see `docs/OVERSOLD.md`
