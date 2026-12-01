# Runbook: dry run, launch and running the season

How to run Market 2027 on the Mac: the seasons and their databases, the dry
run, the launch, sleep and power, what to do when something fails, releases and
backups. Every command runs from the clone's root folder. Paste one block at a
time and wait for the output each step names before going on.

## Seasons and databases

`SEASON` in `.env` chooses the season that the app, the worker,
`scripts/season.py`, `scripts/ops.py` and `scripts/preflight.py` use. The three
seasons never share a database.

| `SEASON` | Use | Season file | Database |
|---|---|---|---|
| `dev` | development (the example strategy only) | `config/season-dev.toml` | `data/dev.db` |
| `test` | the test run and the dry run before 2027 | `data/season-test.toml` | `data/test.db` |
| `real` (default) | the 2027 contest | `config/season.toml` | `data/season.db` |

`season.py reset` works on the test season only; the real season database is
never reset. Any other `SEASON` value stops every command at startup.

## Dry run (2026-12-21 to 2026-12-31)

The dry run is the test season (`SEASON=test`, see `docs/TEST-RUN.md`) run
from the season clone exactly as the real season will run.

1. Make a dry-run tag and check it out in the season clone by the Release
   procedure below. Dry-run tags are `season-2027-dry1`, `season-2027-dry2`,
   ... (one per dry-run fix), so `season-2027-r1` stays free for the launch.
   They get no changelog entry (skip Release step 2): the changelog logs
   changes after the 2027-01-01 freeze. Wait for `ops.py status` to show the
   app and the worker running.
2. Install the LaunchAgent, which starts the app and the worker at each login:

   ```bash
   venv/bin/python scripts/ops.py install
   ```

   Wait for `installed ...local.market2027.plist: starts app and worker at each
   login`. It starts nothing now. It writes `~/Library/LaunchAgents/local.market2027.plist`,
   which runs `venv/bin/python scripts/ops.py start` once at login (output in
   `logs/launchd.log`). A second clone cannot install over it: `uninstall` it
   from the first clone first (`ops.py uninstall` unloads it with `launchctl
   bootout` and removes the file; it stops nothing).
3. Check everything is ready:

   ```bash
   venv/bin/python scripts/preflight.py
   ```

   Wait for `preflight passed`. Every line is `ok   <check>: ...` or `FAIL
   <check>: <reason>`; fix each `FAIL` and run it again. It sends one request to
   each configured model (a few cents) and a few Alpaca and SEC requests, and
   writes nothing. Outside market hours the quote ages it prints are hours or
   days; that is normal and never fails it.
4. Reboot the Mac and log in. Then:

   ```bash
   venv/bin/python scripts/ops.py status
   ```

   Wait for `app running (pid N)` and `worker running (pid N)`. If either says
   `stopped`, read `logs/launchd.log`.
5. Every day, open `http://127.0.0.1:5080/status`: `Worker running`, recent
   last runs, no new errors, a newest backup from the last 17:00 ET.
6. Backup drill. Take a backup now:

   ```bash
   venv/bin/python scripts/season.py backup
   ```

   Wait for `backup data/backups/test-<UTC time>.db` (the full path). Note the
   time and look at the leaderboard. Then restore it into a scratch database,
   giving the backup path it printed and a new folder:

   ```bash
   mkdir -p /tmp/market2027-drill
   venv/bin/python scripts/season.py restore <backup path> --db /tmp/market2027-drill/drill.db --season data/season-test.toml
   ```

   Wait for `restored <backup> to /tmp/market2027-drill/drill.db`. Then show it
   on another port:

   ```bash
   venv/bin/python app.py --db /tmp/market2027-drill/drill.db --season data/season-test.toml --port 5081
   ```

   Open `http://127.0.0.1:5081/` and compare it with the live leaderboard as it
   was at the backup time: the same values, trades and runs (the live one may
   have newer rows). Stop it with Ctrl-C.
7. Stop drill. Stop the worker:

   ```bash
   venv/bin/python scripts/ops.py stop worker
   ```

   Wait for `stopped worker (pid N)`. The status page now shows `Worker
   stopped`. After 30 minutes start it again:

   ```bash
   venv/bin/python scripts/ops.py start worker
   ```

   Wait for `started worker (pid N)`. The status page shows `Worker running`
   again. The 15-minute rule (`docs/RUNNER.md`) decides what each slot of the
   gap became; the worker takes them in time order at the restart:
   - every slot of the gap that was 15 minutes late or more at the restart is
     recorded `missed` and never replayed, and a younger one runs at the
     restart (`ok`, or `error` if it fails);
   - during market hours, the 5-minute `checks` (trailing stop, congress and
     the wheel) show the gap's older slots as `missed` and the last two or
     three as run;
   - a 30-minute schedule (the AI stock and oversold `stops`, the AI crypto
     `stops`) has one or two slots in the gap, each `missed` or run by the same
     rule;
   - outside market hours only the AI crypto competitors have slots in the gap.

   So after a drill in market hours the leaderboard's missed runs count
   (`Missed runs` in the header strip) has grown; outside market hours it grows
   only if an AI crypto slot of the gap was 15 minutes late or more at the
   restart.

## Launch (2027-01-01 to 2027-01-04)

1. Confirm the 2027 market holidays and early closes in
   `marketdata/calendar.py` against the NYSE holiday page (nyse.com, "Holidays
   & Trading Hours"). A wrong date is a fix in the development checkout before
   the launch tag.
2. Release `season-2027-r1` by the Release procedure, with its changelog entry
   `- 2027-01-01 season-2027-r1 launch: the season starts 2027-01-04 09:30 ET`.
   The tag is made before 2027-01-01.
3. Switch the clone to the real season as in `docs/TEST-RUN.md` "The
   2027-01-01 switch": `ops.py stop` (wait for `stopped` or `is not running`
   for both), the optional archive of the test database with its `-wal` and
   `-shm` files, and `SEASON=real` in `.env`.
4. Create the real season database:

   ```bash
   venv/bin/python scripts/season.py init
   ```

   Wait for `initialised season 2027: database .../data/season.db, ... start
   2027-01-04 09:30 ET`.
5. Check it:

   ```bash
   venv/bin/python scripts/preflight.py
   ```

   It must print `preflight passed`. Do not start the season until it does.
6. Start and check:

   ```bash
   venv/bin/python scripts/ops.py start
   venv/bin/python scripts/ops.py status
   ```

   Wait for `active season 2027, ...`, `app running` and `worker running`.
7. Monday 2027-01-04, before 09:30 ET: the status page shows `Worker running`
   and every competitor's next run at `2027-01-04 09:30 ET` (the page shows the
   earliest slot of each competitor: `stops`, `checks` or the congress `pick`).
8. Between 10:00 and 12:00 ET: the status page shows `ok` last scheduled runs,
   and the first runs of the day are on each competitor's page as `ok`: the
   congress `pick` at 09:30, the trailing-stop `pick` and the congress `mirror`
   at 09:35, the wheel's `open` at 09:40, and the AI stock `decide` and the
   oversold `scan` at 09:45 ET. By 10:00 the 09:45 runs (the AI stock `decide`
   makes model calls) have ended, and before 12:00 the first runs are still
   among the newest 50 runs that a competitor's page lists: the 5-minute
   `checks` of trailing stop, congress and the wheel push them off the list
   after that.
9. After 16:00 ET: the first snapshot is on the leaderboard and the status page.
10. After 17:00 ET: the first backup is on the status page.

## Sleep and power

- Keep the Mac on AC power.
- In Terminal set the power settings, then check them:

  ```bash
  sudo pmset -c sleep 0
  sudo pmset -c disksleep 0
  sudo pmset autorestart 1
  pmset -g
  ```

  `pmset -g` must show `sleep 0`, `disksleep 0` and `autorestart 1`.
  `autorestart 1` starts the Mac again after a power failure.
- System Settings: turn on preventing automatic sleeping on power adapter when
  the display is off, and turn off automatic installation of macOS updates for
  the season.
- A laptop's lid stays open, or is closed only with an external display,
  keyboard and power attached.
- Keep the clone on the internal disk, for example `~/market2027-test`, not on
  an external drive that may unmount.
- The worker runs `caffeinate` while it runs (`docs/TEST-RUN.md`), which keeps
  the Mac awake on AC power.
- After a power cut someone must log in (FileVault stays on and there is no
  automatic login): at login the LaunchAgent runs `ops.py start`. The slots
  until then are recorded `missed` (those less than 15 minutes old at the
  start run once instead).

## Failure recovery

Every failure is visible on the status page (`/status`), in `ops.py status` or
in a log line (`logs/worker.log`, `logs/app.log`, `logs/launchd.log`). Nothing
is ever replayed. After a gap (worker stopped, Mac off or asleep) the
15-minute rule applies: a slot 15 minutes late or more is recorded `missed`,
a younger one runs once when the worker starts again.

| # | Case | How it shows | Steps | Expected result |
|---|---|---|---|---|
| 1 | Worker stopped | `Worker stopped` on the status page; `worker stopped` in `ops.py status` | Read the end of `logs/worker.log`; `venv/bin/python scripts/ops.py start worker` | `started worker (pid N)`; the gap's slots 15 minutes late or more are `missed`, never replayed; younger ones run once at the restart |
| 2 | Worker not responding | `Worker not responding` (heartbeat older than 60 s) while `ops.py status` says `worker running` | `venv/bin/python scripts/ops.py stop worker`, again if it says `is still stopping` (a worker finishing long runs after a stop writes no heartbeat, so the page says `Worker not responding` while it drains); as a last resort `kill -9 <pid>`; then `venv/bin/python scripts/ops.py start worker` | `Worker running`; runs left `running` by the killed worker become `interrupted` |
| 3 | App down | The page does not load; `app stopped` in `ops.py status` | `venv/bin/python scripts/ops.py start app` | `started app (pid N)`; the pages load |
| 4 | Reboot or power cut | `ops.py status` after logging in | Log in; the LaunchAgent runs `ops.py start`; check `venv/bin/python scripts/ops.py status`, else `venv/bin/python scripts/ops.py start`; read `logs/launchd.log` | Both running; the slots while it was off are `missed` (15-minute rule, as 1) |
| 5 | Mac slept | As 1, a gap of `missed` runs | As 1, then fix the settings in "Sleep and power" | As 1 |
| 6 | Market data failures | Data failures card (`missing_quote`, `stale_quote`, stale snapshots); `Alpaca keys missing` in `logs/worker.log` | Check `ALPACA_KEY1`/`ALPACA_SECRET1` in `.env` and Alpaca's status page; after a `.env` change `ops.py stop worker` and `ops.py start worker` | New runs fill again; the failed ones are not replayed |
| 7 | Model failures | Model failures card (`missing_key`, `provider_error`, `timeout`) | Check the key in `.env` (restart the worker after a change); a provider out for days is a model swap: edit `config/models.toml` in the development checkout and release it with a `model` changelog entry | New decisions are `ok` |
| 8 | SEC failures | The oversold scan report shows `no_user_agent` or `sec_error` and oversold buys nothing | Set `SEC_USER_AGENT` in `.env` to a name and an email; `ops.py stop worker`, `ops.py start worker` | The next scan has quality scores |
| 9 | Database damaged or lost | `sqlite3.DatabaseError` or `database disk image is malformed` in a log or a page; the database file missing | `venv/bin/python scripts/ops.py stop`; `venv/bin/python scripts/season.py restore <newest backup>`; `venv/bin/python scripts/ops.py start`; a `restore` changelog entry, released by the Release procedure, naming the lost window | `restored ...`; trades and runs after the backup are lost; at the start their slots 15 minutes late or more are recorded `missed` (younger ones run once); the replaced database is in `data/archive/` |
| 10 | Backup failed or overdue | `backup failed` in `logs/worker.log`; `Backup overdue` on the status page | Free disk space; `venv/bin/python scripts/season.py backup` | `backup data/backups/...`; the badge clears |
| 11 | Schema version mismatch after an update | `database schema version is N, this code expects M` | Roll back to the previous tag (Release, rollback) | The worker starts again |
| 12 | A second worker started by mistake | `another worker is running` | Nothing to do: it was refused | One worker runs |
| 13 | Tests or preflight fail during a release | A failing test or a `FAIL` line | Roll back (Release, rollback) | The previous tag runs again |

The newest backup is the one the status page shows; its path is also printed
by `ls data/backups`. A restore needs the app and the worker stopped (`ops.py
stop`): it refuses while a worker holds the database.

## Release

From 2027-01-01 the rules are frozen (PLAN rule 6): the season clone changes
only by this procedure, and every release has a changelog entry. A release
must not change `SCHEMA_VERSION` (`engine/ledger.py`) during the season. Season
tags are `season-2027-r1`, `season-2027-r2`, ...; the launch tag is
`season-2027-r1`, made before 2027-01-01. During the dry run use
`season-2027-dry1`, `season-2027-dry2`, ... in the same steps instead, and skip
step 2 (no changelog entry before the freeze).

In the development checkout:

1. Run the tests and the lint:

   ```bash
   venv/bin/python -m pytest
   venv/bin/ruff check .
   ```

   Wait for the tests to pass and `All checks passed!`.
2. Add the entry under `## Entries` in `docs/CHANGELOG-season.md`, for example
   `- 2027-02-10 season-2027-r2 fix: <what and why>` (kinds: `launch`, `fix`,
   `model`, `restore`).
3. Commit and push it to `main` as usual. Wait for the push to succeed.
4. Tag the release and push the tag, with the next number and a summary:

   ```bash
   git tag -a season-2027-r2 -m "Fix the congress parser"
   git push origin season-2027-r2
   ```

   Wait for `* [new tag] season-2027-r2 -> season-2027-r2`.

In the season clone:

5. Stop both:

   ```bash
   venv/bin/python scripts/ops.py stop
   ```

   Go on only once it prints `stopped` or `is not running` for both the worker
   and the app. If it says `is still stopping`, run it again.
6. Take a backup:

   ```bash
   venv/bin/python scripts/season.py backup
   ```

   What it prints decides what to do:

   - `backup data/backups/...` (the full path): the code has `backup` and the
     database exists. Go on.
   - `invalid choice: 'backup'` (exit 2): the code is older than this procedure
     (the test clone before its first dry-run tag) and has no `backup` command.
     Go on, and run this backup command after step 8 instead, before step 9
     (the new code backs up the same database; nothing runs in between). Wait
     there for `backup data/backups/...`; if it prints the `error: no database
     ...` line instead, follow the matching case below at that point.
   - With `SEASON=test`, `error: no database at .../data/test.db: run
     venv/bin/python scripts/season.py init` (exit 2): a new clone whose test
     season was never initialised. There is nothing to back up: go on, and
     after step 8, before step 9, create the test season with the new code:

     ```bash
     venv/bin/python scripts/season.py init
     ```

     Wait for `initialised season test: database .../data/test.db, ...`. Step
     9's preflight then finds the database.
   - With `SEASON=real`, `error: no database at .../data/season.db: run
     venv/bin/python scripts/season.py init` (exit 2). Never `init` a started
     real season. Before the season start (a release between Launch steps 3
     and 4) there is nothing to back up yet: go on, and after step 8, before
     step 9, create the database as in Launch step 4 (`season.py init`, wait for
     `initialised season 2027: ...`). Step 10 then starts the app and the
     worker, so when you go back to the Launch, skip Launch step 4 (the
     database exists: `init` would print `error: season database already
     exists: ...`), run step 5, and in step 6 run only `ops.py status` (both
     already run). From the season start on, the database is lost: stop the
     release here and follow Failure recovery case 9 (restore the newest
     backup).
7. Check the clone has no local changes:

   ```bash
   git status --porcelain
   ```

   It must print nothing. If it prints files, stop and find out why before going on.
8. Check out the tag:

   ```bash
   git fetch --tags origin
   git checkout --detach season-2027-r2
   ```

   Wait for `HEAD is now at ...`.
9. Install, test and check:

   ```bash
   venv/bin/pip install -r requirements.txt
   venv/bin/python -m pytest
   ```

   Wait for the tests to pass. Then:

   ```bash
   venv/bin/python scripts/preflight.py
   ```

   Wait for `preflight passed`.
10. Start and check:

    ```bash
    venv/bin/python scripts/ops.py start
    venv/bin/python scripts/ops.py status
    ```

    Wait for `app running` and `worker running`, then open `/status`:
    `Worker running`. For a season tag the Season changes card on the
    leaderboard shows the new entry; a dry-run tag has no entry (step 2 was
    skipped), so the card is unchanged.

Rollback, when the tests or preflight fail or the worker stops with `database
schema version is N, this code expects M`: stop, check out the previous tag,
reinstall and start. Never run `season.py reset` on the real season. First
stop both (the app may already run the rejected release):

```bash
venv/bin/python scripts/ops.py stop
```

Go on only once it prints `stopped` or `is not running` for both the worker
and the app; if it says `is still stopping`, run it again. Then check out the
previous tag (here `season-2027-r1`):

```bash
git checkout --detach season-2027-r1
```

Wait for `HEAD is now at ...`. Then reinstall:

```bash
venv/bin/pip install -r requirements.txt
```

Wait for it to end without an error. Then start:

```bash
venv/bin/python scripts/ops.py start
```

Wait for `started app` and `started worker`, then check `/status`.

## Backups

- The worker takes one backup a day, at its first tick at or after 17:00 ET
  (after the 16:00 snapshot), from the first 17:00 at or after the season
  start. If it was stopped at 17:00, it takes that day's backup at its next
  tick, once (never one per missed day). A failed backup is logged `backup
  failed` and retried at most once per 10 minutes; it never stops the runs or
  the snapshots. A success is logged `backup <path>`.
- A backup is `data/backups/<season name>-<UTC time>.db` with a copy of the
  season file beside it as `.toml`. It is made with SQLite's online backup API
  while the worker runs, checked with `PRAGMA integrity_check` and then moved
  into place, so a backup is never half-written; a cut-short `.partial` file is
  removed by the next backup.
- The 30 newest backups of the season are kept and older ones deleted. A backup
  belongs to a season when its `.toml` is byte-identical to the season file, so
  the backups of another season, or of an earlier test season with the same
  name, are never counted, deleted or restored into this one.
- Only the season database and the season file are backed up.
  `data/congress.db` and `data/sec_cache.db` are caches the strategies fetch
  again; `.env` and the logs are not backed up.
- Take one now: `venv/bin/python scripts/season.py backup [--db PATH [--season FILE]]`.
- Restore one: `venv/bin/python scripts/season.py restore BACKUP [--db PATH
  [--season FILE]]`. It refuses, changing nothing, while a worker holds the
  database, for a damaged backup, another schema version, other competitors, a
  missing or different `.toml`, or a database another process is writing.
  Otherwise it moves the current database with its `-wal` and `-shm` files to
  `data/archive/<season name>-replaced-<UTC time>.db` (never deleted) and puts
  the copy in its place. It works for the real season too: it is recovery, not
  a reset. Log each restore of the season database in `docs/CHANGELOG-season.md`.
- These backups are on the same disk as the database. Let Time Machine (or
  another disk) back up the clone folder, so `data/backups/` also has a copy
  off this disk.
