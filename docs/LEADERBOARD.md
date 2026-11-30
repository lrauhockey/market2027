# Leaderboard, competitor and status pages

The Flask app shows the contest, read-only. The pages live in
`blueprints/leaderboard/`: `routes.py` handles HTTP only and `service.py`
(no Flask import) reads the season database. The measures come from
`engine.metrics` (`docs/METRICS.md`); the runs from `engine.runner`
(`docs/RUNNER.md`).

## Running it
```bash
venv/bin/python app.py --port 5080
```
shows the active season (`SEASON` in `.env`: `config/season.toml` with
`data/season.db`, `data/season-test.toml` with `data/test.db`, or
`config/season-dev.toml` with `data/dev.db`), resolved again on each request. `--db PATH` shows another database, with `--season FILE`
(default `config/season.toml`); `--season` without `--db` is an argparse error
(exit 2). The dev server never starts the worker. `scripts/ops.py start app`
runs the same app on the active season.

## Routes
| Route | Page |
| --- | --- |
| `GET /` | the leaderboard |
| `GET /competitor/<id>` | one competitor; an id that is not a competitor of the season is a 404 |
| `GET /status` | the status page (below) |

The nav at the top of every page links `Leaderboard` and `Status`.

Every route allows only GET, HEAD and OPTIONS (static files included): POST,
PUT, PATCH and DELETE return 405. There is no form, button or JSON API.

## Read-only
No page places, changes or deletes anything: no trade, order, run, state,
valuation or LLM call, and no table, file or directory is created. The service
never calls `Ledger.submit`, `Ledger.apply_split`, `Runner.run_slot`,
`Runner.run_now`, `Valuer.snapshot_slot`, `Valuer.snapshot_now` or
`UsageStore.record`, and never loads a season file: the route gives it the
season, the database path and the clock. It reads through `metrics.leaderboard`,
`metrics.series`, `Ledger.cash`/`positions`/`fills`/`reserved_cash`,
`Runner.runs`/`run_report`/`latest_report`, and plain SELECTs on
`engine.ledger.connect`. A `Runner` (built
with an empty registry and no market data, so no strategy is made) is used only
when all five runner tables exist; without them the pages show no runs and no
scan. Opening the database in WAL mode may create its `-wal` and `-shm` files.

What a page shows when it cannot read:
- no season file: `Season <name> is not initialised.` (200);
- a season file but no database: the season header and `No season database yet:
  run venv/bin/python scripts/season.py init` (200);
- a read error, as one escaped line `error: <message>` in a card, status 500,
  no traceback: `ValueError` (the season and database do not match, for
  example a database of another season file), `RuntimeError` (the schema
  version) or `sqlite3.Error` (for example locked). A season file that cannot be
  loaded is shown the same way. The schema version is checked where the ledger
  is opened, so on the competitor pages only: the leaderboard reads through
  `engine.metrics`, which does not check it.

## Header and status lines
Both pages start with the same two cards.

- **Season**: `Active season: <name>`, the start and end in New York time, and
  the state from the clock, compared in UTC: `The season has not started.` with
  a `Pre-season` badge before the start, `The season is running.` until the
  end, `The season has ended.` from the end on.
- **Test run**: the season named `test` gets a `Test run` badge and `Test
  season: replaced by the real season on <end> ET` (its end is the real
  season's start). This is the contest's dry run (`docs/TEST-RUN.md`); manual
  dry runs are marked in the run history.
- **Last update**: `Last snapshot: <time> ET` (the newest non-missed snapshot)
  or `No snapshot yet`, and `Last run: <time> ET` (the newest `runs.created_at`
  of any competitor) or `No run yet`.
- **Stale**: when the newest snapshot is `stale`, a `Stale` badge and `The latest
  snapshot used carried-over prices`. A competitor whose newest snapshot used a
  carried-over price has its own `stale` badge in its row and on its page.
- **Overdue**: from the season start on, take the newest scheduled snapshot time
  `t` that is at least 15 minutes old (`LATE_LIMIT`). When `t` has no
  `valuations` row of any status, a danger `Overdue` badge and `No snapshot
  recorded for <t> ET: the worker may be stopped`.
- **Missed**: the number of missed snapshots with the newest one, and the number
  of missed runs of all competitors, each as a warning badge when above 0.

## Season changes
After the header cards the leaderboard page (only) has a **Season changes**
card: the entries of `docs/CHANGELOG-season.md` (read from the app's repo root
by `service.season_changes(path)`; PLAN rule 6). Each line under `## Entries`
of the form `- YYYY-MM-DD <tag> <kind>: <text>` (kind `launch`, `fix`, `model`
or `restore`) is shown as its date, tag, a kind badge and its text, newest date
first (on the same date, the later line first). A `- ` line there that does not
match, or has an impossible date, is shown as escaped raw text with an
`unreadable entry` warning badge, after the readable ones in file order. A
missing file or no entries shows `No season changes logged`; a file that
cannot be read (`OSError`) or is not UTF-8 shows one escaped `error:` line in
the card while the rest of the page renders with 200. The card is shown even
before the season database exists.

## Leaderboard page
One row per competitor, in exactly the order `metrics.leaderboard` returns
(unrounded return, ties in season file order); the page never re-sorts. The
`S&P 500 (SPY)` row with a `benchmark` badge comes first, with no rank: its
value, return and maximum drawdown, `—` elsewhere, or `not started` with no
baseline or SPY price yet.

Columns: rank; name (a link to its page) with its market, a `not implemented`
badge when it has no strategy code and a `stale` badge; value; return; return
minus the S&P 500; maximum drawdown; closed trades; win rate with `wins /
closed trades`; days in market; AI tokens in and out; AI cost with ` (N
unpriced)` when calls have no price; and missed runs (that competitor's runs
with status `missed`).

## Competitor page
- **Header**: name, market, source, implemented or not, the same measures as its
  leaderboard row and its cash (`Ledger.cash`), its `stale` badge and missed
  runs.
- **Chart**: the competitor and the benchmark.
- **Positions** (`Ledger.positions`): symbol, asset class, quantity, average
  cost and cost basis, or `No positions`. No market price or unrealized P&L is
  shown: values come from the snapshots.
- **Open cycles** (`wheel` only, after Positions): `Premium collected`, the
  net option premium over the season (the gross of every option sale minus
  the gross of every option buy to close; settlement legs are 0), and
  `Collateral reserved` (`Ledger.reserved_cash`). Then one row per cycle of the
  wheel's `cycles` state, read with a plain SELECT on `strategy_state`
  (`competitor_id = 'wheel'`, `key = 'cycles'`) and decoded like the runner's
  state, in underlying order: underlying; started (ET); phase (`put`, `call`,
  or an `awaiting settlement` badge when its open option's expiry has passed);
  the open option's contract, put or call, strike, expiry, contracts and
  premium received (minus its cost basis), or `—`; the shares held and their
  average cost, or `—`; and the cycle's premium, the net option premium of the
  fills on contracts of that underlying filled at or after the cycle started.
  With no state, an empty one, or no `strategy_state` table: `No open cycles`.
  Other competitors' pages have no such card.
- **Trades**: every fill, newest first: time, side, symbol, asset class,
  quantity, price, gross, realized P&L (every fill that has one: sells, option
  buys to close and settlement legs; green above 0, red below), the run's
  schedule and the reason (below), or `No trades`.
- **Runs**: counts by status over the season; the newest 50 runs with id,
  schedule, slot time (or `manual`), status badge (`ok` green, `error` red,
  `missed` and `interrupted` amber, `running` blue), a `dry run` badge, order
  count and error; and **Errors**, the newest 20 `error` or `interrupted` runs
  with their time, schedule and error, or `No errors`. With no run, `No runs
  yet`.
- **Latest scan** (`oversold` only): `Runner.latest_report("oversold", "scan")`,
  the newest real scan (a newer dry run never hides it): run id, slot time,
  run date, last session, universe, free slots, cash, position size and counts,
  then the candidates (rank, symbol, Williams %R, its EMA, trend confirmed,
  close, quality passed and score, outcome), or `No scan yet`.

## Trade reasons
A fill whose order key starts with `settle:` (an option settlement, which has
no run) gets the note of its `cash_journal` row as its reason, for example
`assigned: XYZ put 45 expired 2027-01-15, close 44.00`. For any other fill, its
run is the `run_orders` row whose `ledger_order_id` is the fill's order id and
whose run belongs to the same competitor. Its reason is the first that applies:

1. **Model reason**: the run's newest `llm_calls` row with outcome `ok`, matched
   on both `competitor_id` and `run_id = CAST(runs.id AS TEXT)`, parsed with
   `llm.client.parse_reply`. With a `trades` list: the `reason` of the first
   object item whose `symbol` (`strip().upper()`) is the fill's symbol and
   whose `action` (`strip().lower()`) is the fill's side. Otherwise, for a buy,
   the reply's own `reason` when its `symbol` is the fill's symbol (the
   trailing-stop pick). The reason must be a non-empty string; an unparseable
   reply or a missing field gives no model reason, never an error.
2. **Report reason** (`Runner.run_report`): an `exits` report's holding with the
   fill's symbol and outcome `sell` gives `exit: <reason>`; a `scan` report's
   candidate with outcome `buy` gives `oversold scan: rank <rank>, Williams %R
   <value>`; a `checks` report (trailing stop, congress or wheel) or a wheel
   `open` report gives the `reason` of the order whose `seq` is the fill's
   `run_orders.seq` (`hard_exit`, `trailing_stop`, `stop_loss`, `add_20`,
   `add_15`, for congress `disclosed_sale`, and for the wheel `open_put`,
   `close_50`, `sell_put`, `sell_call` and `sell_leftover`).
3. A run of schedule `stops`: `stop loss`.
4. Otherwise `—` (also for trailing-stop checks fills from before the `checks`
   report existed, and for congress `mirror` buy and sell fills: the `mirror`
   report is not read).

All text from models, reports and errors is HTML-escaped, and wraps so a long
token never widens the page. A lone surrogate in a reason (a JSON `\ud800`
escape in a reply) is shown escaped as `\ud800`, never an error.

## Status page
`GET /status` (`blueprints/status/`: `routes.py` HTTP only, `service.py` with no
Flask import) shows how the contest is running. It resolves the season and
handles a missing season file, a missing database and read errors exactly as
the other pages (a database without a competitor of the season file is the same
500 card as on the leaderboard: `error: database <db> has no competitor ...`), and follows the same read-only rules: plain SELECTs only, no
table, file or lock is created or taken, no strategy runs and no market data or
model is called. A registry is built from the season only to read the
strategies' schedules. Every time is computed in UTC and shown in New York
time; outside text is escaped and wraps; every table sits in a `.table-wrap`.

- **Worker**: from `<db>.worker.heartbeat` (`docs/RUNNER.md` "Worker"), never
  from the worker lock: `Worker running` (success) with its pid and `last
  heartbeat <time> ET` when the heartbeat is at most 60 s old by the page's
  clock; `Worker not responding` (danger) with the last heartbeat when it is
  older; `Worker not responding` with `heartbeat unreadable` for a file that
  cannot be read or parsed; `Worker stopped` (warning) when there is no file.
- **Runs**: one row per competitor in season order: name, a `not implemented`
  badge when it has no strategy, its last scheduled run (slot time, schedule
  and status badge; manual runs do not count) or `No run yet`, and its next run:
  the earliest slot of any of its schedules from `max(now, season start)` to
  the season end, searched up to 35 days ahead (`engine.schedule.slots`), with
  its schedule, or `—`. Then the next valuation snapshot time
  (`engine.valuation.valuation_slots`) and the latest snapshot with its status.
- **Backups**: the newest backup of this season (`engine.backup.latest_backup`)
  with its time and path, or `No backup yet`; a `Backup overdue` warning when
  the season has started and the newest backup (or, with none, the season
  start) is more than 26 hours old. A backup folder or `.toml` that cannot be
  read is one escaped `error:` line in this card; the rest of the page shows.
- **Errors**: the newest 20 runs of any competitor with status `error` or
  `interrupted`: time, competitor, schedule, status and error, or `No errors`.
- **Data failures**: the season counts of `run_orders` rejected with
  `missing_quote` and `stale_quote` and of `stale` and `missed` snapshots, then
  the newest 20 such orders (time, competitor, schedule, symbol, asset class,
  reason) and the newest 20 such snapshots, or `No data failures`.
- **Model failures**: calls and failed calls per model slot over the season,
  then the newest 20 `llm_calls` rows whose outcome is not `ok` (time,
  competitor, slot, provider, model, outcome, error), or `No model failures`.

A table that does not exist yet (a fresh database) reads as empty. What to do
about each failure is in `docs/RUNBOOK.md` "Failure recovery".

## Number formats
Pure functions in `service.py`, used by both pages; no value is converted to
float. Every number, money value, percentage, count, time and quantity is in
the monospace font.

| Value | Format |
| --- | --- |
| money | `$1,234.56`, `-$1,234.56`, rounded half up to cents |
| return %, return minus S&P 500 | signed: `+1.23%`, `-0.50%`, `0.00%` |
| drawdown %, win rate % | `3.21%` |
| counts and tokens | `1,234` |
| AI cost | 4 places, rounded half up: `$0.0123` (`0.00005` is `$0.0001`) |
| quantity, fill price | the exact stored Decimal text: `0.12345678` |
| time | New York: `2027-01-04 16:00 ET` |
| none | `—` |

## Chart
A server-rendered inline SVG of `metrics.series`: one line per competitor and
one for the benchmark over snapshot time, with a `viewBox` and `width: 100%`.
There is no external script, CDN or chart library. Coordinates are computed
with `Decimal` and written with 2 places. The y axis runs from the lowest to
the highest value of all lines; the low and high values and the first and last
dates are shown under it. Each line has a legend entry (the name and market)
with a checkbox, checked by default:
unchecking it hides the line with no reload (a small inline script; with
scripts off every line shows). The benchmark line is `--text-primary` and
thicker; competitors cycle through the info, success, warning and danger
colours and `--text-secondary`, solid then dashed, by season order, so all ten
differ. A line with one point is a dot. With no snapshot the chart says `No
snapshots yet`.

## Layout
`static/css/base.css` holds every colour as a variable in `:root`
(`docs/design.md`). Every table sits in a `.table-wrap` with `overflow-x: auto`,
so on a phone only the table scrolls; a `@media (max-width: 600px)` rule
reduces the padding.

## Sample data
```bash
venv/bin/python scripts/seed_sample.py
```
writes a new sample season into a new temporary directory (`--dir DIR` for a
directory of your own, which must not exist: an existing one is refused with
exit 2 and left untouched). It prints the season file, the database and the
command to view them, for example:
```bash
venv/bin/python app.py --db /tmp/market2027-sample-abc/sample.db --season /tmp/market2027-sample-abc/sample-season.toml
```
Then open `http://127.0.0.1:5080/`.

The season is named `sample`: the competitors, cash, slippage and stale limits
of `config/season.toml`, starting 09:30 New York 28 days before today and
ending at the real season's end (refused, exit 1, from that end on). Everything
is written through the engine (runner, ledger, valuer, usage store) with fake
strategies and made-up prices from `scripts/seed_sample.py`; it uses no network,
no key and no `.env` value. It holds a snapshot for every 16:00 ET since the
start (one `missed`, one `stale`), the benchmark baseline, AI stock and crypto
decisions with model reasons (one unpriced call, one failed attempt), a
trailing-stop pick and `checks` sell, an oversold scan, exit and stop, winning
and losing sells, open positions, one `error` run, one `missed` run and one
manual dry run; `wheel` and `congress` have none. The same clock time gives the
same data. Exit codes: 0 written; 1 refused or failed (the directory is removed); 2
an existing or unusable `--dir`.
