# Test run before the season

From late November until 2027-01-01 the contest runs for real time as a test
season: same starting cash, slippage and competitors as the real season, but
its own config and database. On 2027-01-01 it is replaced by the real season.

`SEASON` in `.env` chooses the active season for the app, the worker,
`scripts/season.py`, `scripts/ops.py` and `scripts/preflight.py`:

| `SEASON` | Season file | Database |
|---|---|---|
| `real` (default) | `config/season.toml` | `data/season.db` |
| `test` (the test run and the dry run) | `data/season-test.toml` | `data/test.db` |
| `dev` (development) | `config/season-dev.toml` | `data/dev.db` |

`init` with `SEASON=dev` creates `data/dev.db` from `config/season-dev.toml`
(the example strategy only) and refuses an existing file; `reset` refuses it.

`data/season-test.toml` is written when the test season is initialised, from
`config/season.toml`: name `test`, start = the time of `init` (New York,
floored to the minute), end = the real season start, 2027-01-04 09:30 ET. So
the test season ends on its own when the real one starts: a forgotten test
worker never trades into the real season. Every later run of the test season
reads `data/season-test.toml` only.

## Run the test from a separate clone

Run it from its own clone (`docs/PLAN.md` D8), never from the development
checkout, so factory merges never change the running test.

```bash
git clone <repo> ~/market2027-test
cd ~/market2027-test
python3 -m venv venv
venv/bin/pip install -r requirements.txt
cp <dev checkout>/.env .env
```

Edit `.env` so it has exactly one `SEASON` line: `SEASON=test`. Also set
`SEC_USER_AGENT` to a name and an email (for example
`SEC_USER_AGENT=Market2027 admin@example.com`, see `docs/DATA.md` "SEC EDGAR").
Without it the oversold competitor buys nothing: every candidate is then
`no_user_agent` and `quality_failed`. Then:

```bash
venv/bin/python scripts/season.py init
venv/bin/python scripts/ops.py start
venv/bin/python scripts/ops.py status
venv/bin/python scripts/season.py report
venv/bin/python scripts/season.py snapshot
```

- `ops.py start [app|worker] [--port N]` starts the app (port 5080 by default)
  and then the worker, in the background. `stop [app|worker]` stops the worker
  and then the app (SIGTERM, waiting up to 60 s for runs in progress). `status`
  shows the active season and whether each one runs.
- Only one worker runs per database: a second one (or `ops.py start worker`
  while one runs) is refused.
- `season.py report` prints each competitor's cash, positions, 5 latest fills
  and 5 latest runs. It changes nothing. `--db PATH [--season FILE]` reports on
  another database, for example an archive.
- `season.py snapshot` values every competitor now and stores the snapshot
  (`docs/METRICS.md`), then prints each value and the SPY benchmark. It never
  trades. A second run in the same minute prints `already recorded`. It takes
  the same `--db PATH [--season FILE]` as `report`.
- Output is appended to `logs/app.log` and `logs/worker.log`.
- To dry-run one strategy in the test clone, give both files:
  `venv/bin/python scripts/run_strategy.py COMPETITOR --dry-run --db data/test.db --season data/season-test.toml`.

The worker starts `caffeinate -i -s -w <worker pid>`, so the Mac stays awake
only while the worker runs (it prints `keeping the Mac awake with caffeinate`).
`-s` prevents system sleep only on AC power; on battery the Mac can still sleep.
If `caffeinate` is missing the worker warns and carries on.

## Update the clone after later merges

This is how the clone follows `main` during the test run. From the dry run on
(2026-12-21) the clone is updated only by the Release procedure in
`docs/RUNBOOK.md` (a tag, a backup, preflight), never by `git pull`.

```bash
venv/bin/python scripts/ops.py stop
git pull
venv/bin/pip install -r requirements.txt
venv/bin/python -m pytest
venv/bin/python scripts/ops.py start
```

No reset is needed for new strategies: every competitor is already in the test
database and new runner tables are created when missing. A strategy merged
after `init` starts trading at its next slot once the worker restarts; its
earlier slots, and every slot of the time the worker was stopped, are recorded
`missed` (never replayed).

The same holds for the update that adds valuations: its tables are new tables
only, created when missing, so no reset is needed. Once the worker restarts it
takes the 16:00 ET snapshots; the snapshots of the time before it restarted
(since the test season started) are recorded `missed`, never valued later.

The update that adds the leaderboard pages (S06) needs no reset either: the
pages only read, and the trailing stop's new `checks` report is a row in the
existing `run_reports` table. After `ops.py start` the leaderboard is at
`http://127.0.0.1:5080/` and each competitor's page is linked from it (see
`docs/LEADERBOARD.md`).

The update that adds the oversold quality filter (S09) needs `SEC_USER_AGENT`
in the clone's `.env`: add it before the `ops.py start` line above. Until it is
set, the oversold competitor buys nothing, because every candidate is
`no_user_agent`. The value is read when the worker starts, so adding it later
needs `ops.py stop` and `ops.py start` again. No reset is
needed: the SEC cache is its own file, `data/sec_cache.db`, created on the first
scan.

The update that adds the wheel and options (S13) needs **no reset**: short
options are rows of the existing `positions` table and the layout does not
change. It does need one line in the test season file, because the season now
requires an option stale limit when it lists the wheel. After `ops.py stop`
and `git pull` above, and before `ops.py start`, open `data/season-test.toml`
in an editor and add this line under `[stale_quote_seconds]`, after `crypto =
300`:

```toml
option = 1200
```

Without it the worker, `season.py` and `run_strategy.py` stop with one line,
`error: stale_quote_seconds has no option entry, needed by the options
competitor: add option = <seconds> under [stale_quote_seconds]`, and the
leaderboard shows the same error in a card. Check the file with:

```bash
venv/bin/python scripts/season.py report
```

It must print the competitors (`wheel implemented ...`) and no `error:` line;
then go on with the rest of the update. The wheel trades from its next slot
once the worker restarts.

## When a reset is needed

Only when the database layout changes: the worker's runs or `season.py report`
fail with `database schema version is N, this code expects M`, or a story says
its change needs a reset. New runner tables alone do not need one.

```bash
venv/bin/python scripts/ops.py stop worker
venv/bin/python scripts/season.py reset
venv/bin/python scripts/ops.py start worker
```

`reset` moves `data/test.db` (with any `-wal`/`-shm` files) and
`data/season-test.toml` to `data/archive/test-<UTC time>.db` and `.toml`, then
initialises a fresh test season starting now. The archive keeps all old rows;
read it with `venv/bin/python scripts/season.py report --db data/archive/test-<UTC time>.db --season data/archive/test-<UTC time>.toml`.
Reset refuses, changing nothing, while a worker runs, when there is no test
database, when `SEASON` is `real`, or when the test database is the real one.
The real season database is never reset.

## The 2027-01-01 switch to the real season

First stop both:

```bash
venv/bin/python scripts/ops.py stop
```

Go on only once it prints `stopped` or `is not running` for both the worker and
the app. If it says `is still stopping`, wait and run it again.

Optional: archive the test database. You can also leave `data/test.db` where it
is, because `SEASON=real` never uses it. When archiving, move its `-wal` and
`-shm` files too when they are present (after a crash they hold the latest
rows):

```bash
mkdir -p data/archive
mv data/test.db data/archive/test-final.db
for s in -wal -shm; do [ -e "data/test.db$s" ] && mv "data/test.db$s" "data/archive/test-final.db$s"; done
mv data/season-test.toml data/archive/test-final.toml
```

Edit `.env` so its one `SEASON` line is `SEASON=real`. Then:

```bash
venv/bin/python scripts/season.py init
venv/bin/python scripts/ops.py start
venv/bin/python scripts/ops.py status
```

`init` with `SEASON=real` creates `data/season.db` from `config/season.toml`
and refuses an existing one. The real season trades from 2027-01-04 09:30 ET;
before that the worker records nothing. The clone is pinned to a release tag
(D8) by the Release procedure in `docs/RUNBOOK.md`, which also has the rest of
the launch (preflight, the first day's checks).
