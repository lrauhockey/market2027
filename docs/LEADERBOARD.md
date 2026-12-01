# Leaderboard, competitor, symbol, trade and status pages

The Flask app shows the contest, read-only, as charts alongside the data, with a
drill-down from a competitor to a symbol to a single trade. The pages live in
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
| `GET /competitor/<competitor_id>/symbol/<asset_class>/<path:symbol>` | one symbol of one competitor (below) |
| `GET /competitor/<competitor_id>/trade/<int:fill_id>` | one fill of one competitor (below) |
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
`metrics.series`, `Ledger.cash`/`starting_cash`/`positions`/`fills`/`reserved_cash`,
`Runner.runs`/`run_orders`/`run_rejections`/`run_report`/`latest_report`, and plain
SELECTs on `engine.ledger.connect` (among them `runs`, `orders`, `cash_journal`,
`llm_calls` and `valuation_prices`). A `Runner` (built
with an empty registry and no market data, so no strategy is made) is used only
when all five runner tables exist; without them the pages show no runs and no
scan. Opening the database in WAL mode may create its `-wal` and `-shm` files.

What a page shows when it cannot read:
- no season file: `Season <name> is not initialised.` (200);
- a season file but no database: the header strip with the season items and
  `No season database yet: run venv/bin/python scripts/season.py init` (200);
- a read error, as one escaped line `error: <message>` in a card, status 500,
  no traceback: `ValueError` (the season and database do not match, for
  example a database of another season file), `RuntimeError` (the schema
  version) or `sqlite3.Error` (for example locked). A season file that cannot be
  loaded is shown the same way. The schema version is checked where the ledger
  is opened, so on the competitor pages only: the leaderboard reads through
  `engine.metrics`, which does not check it.

## Header strip
Right after the nav, the leaderboard, competitor, symbol and trade pages and
`/status` show one compact strip (`templates/_strip.html`, a `card strip`
section labelled `Season and status`). Its items, in this order, each only
under its condition:

1. `Season <name>`; the season named `test` adds a `Test run` info badge. This
   is the contest's dry run (`docs/TEST-RUN.md`): its end is the real season's
   start, when the real season replaces it. Manual dry runs are marked in the
   run history instead.
2. The state from the clock, compared in UTC, as one badge: `Pre-season`
   (warning) before the start, `Running` (success) until the end, `Ended`
   (muted) from the end on.
3. `<start> – <end> ET`, both in New York time.
4. `Last snapshot <time> ET` (the newest non-missed snapshot) or `No snapshot
   yet`.
5. When the newest snapshot is `stale`: a `Stale` warning badge and
   `carried-over prices`. A competitor whose newest snapshot used a
   carried-over price has its own `stale` badge in its row and on its page.
6. Overdue: from the season start on, take the newest scheduled snapshot time
   `t` that is at least 15 minutes old (`LATE_LIMIT`). When `t` has no
   `valuations` row of any status, a danger `Overdue` badge and `No snapshot
   recorded for <t> ET: the worker may be stopped`.
7. `Last run <time> ET` (the newest `runs.created_at` of any competitor) or `No
   run yet`.
8. `Missed snapshots <n>`: the number of missed snapshots, as a warning badge
   when above 0. The status page's Data failures card lists the newest 20 with
   their times.
9. `Missed runs <n>`: the number of missed runs of all competitors, shown the
   same way.
10. With no season database: `No season database yet: run venv/bin/python
    scripts/season.py init`.

On the four contest pages, items 1-3 always show, items 4-9 when the season
database exists and item 10 when it does not. `/status` shows items 1-3 and 10
only: its health tiles already show the worker, the snapshots and the
failures. The strip wraps onto more lines in a narrow window; no time,
count or badge with its label is split across lines, and a long season name
wraps anywhere.

## Season changes
After the header strip the leaderboard page (only) has a **Season changes**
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
After the header strip, **summary cards**: `Leader` (the first row's name, market
and return; `No snapshot yet` before the first snapshot), `S&P 500` (the
benchmark's return, or `not started`), `Beating the S&P 500` (`N of M`: the rows
whose return minus the S&P 500 is above 0, of all competitors; `—` while the
benchmark has no return) and `AI cost` (the exact sum of every row's AI cost,
with ` (N unpriced)` when calls have no price). Returns are green above 0 and red
below.

Then, after the Season changes card, **Return against the S&P 500**: one
horizontal bar per competitor in leaderboard order, from 0 to its return (green
above 0, red below), with its name (a link), market and signed return. The scale
runs from the lowest to the highest of 0, every return and the benchmark's return,
with a zero line; a vertical marker labelled `S&P 500 <return>` sits at the
benchmark's return, or the card says `S&P 500 not started`. When every value is 0
every bar has zero length.

Table: one row per competitor, in exactly the order `metrics.leaderboard` returns
(unrounded return, ties in season file order); the page never re-sorts. The
`S&P 500 (SPY)` row with a `benchmark` badge comes first, with no rank: its
value, return and maximum drawdown, `—` elsewhere, or `not started` with no
baseline or SPY price yet.

Columns: rank; name (a link to its page) with its market, a `not implemented`
badge when it has no strategy code and a `stale` badge; **trend**, a small line of
its snapshot values scaled to its own low and high (green, red or grey by the sign
of its return; the benchmark row's in white; one point is a dot, none is `—`); value; return; return
minus the S&P 500; maximum drawdown; closed trades; win rate with `wins /
closed trades`; days in market; AI tokens in and out; AI cost with ` (N
unpriced)` when calls have no price; and missed runs (that competitor's runs
with status `missed`).

## Competitor page
- **Header**: name, market, source, implemented or not, the same measures as its
  leaderboard row and its cash (`Ledger.cash`), its `stale` badge and missed
  runs.
  The measures are tiles; Return and vs S&P 500 are green above 0 and red below.
- **Value chart**: the competitor and the benchmark (Chart, below).
- **Drawdown**: the competitor's and the benchmark's fall from their running
  peak at each snapshot, in %, as `metrics.max_drawdown` computes it (the peak
  starts at the starting cash). The axis runs from `0%` at the top down to the
  nice ceiling of the deepest fall (`1%` when it never falls); the deepest point
  of each line, rounded to 2 places, is the Max drawdown shown on the page.
  Hover and keys as on the value chart; `No snapshots yet` with none.
- **Holdings (at cost)**: one bar per position with a quantity above 0 at its
  cost basis, largest first, then cash (`Ledger.cash`); each with its symbol (a
  link to its symbol page), asset class, cost basis and share of the total (cash
  plus those cost bases, rounded half up to 0.01). Short positions (the wheel's
  options) are listed under it as `Short <symbol>: premium received <money>`.
  `No holdings` when the total is 0. Values are at cost, never market value.
- **Positions** (`Ledger.positions`): symbol (a link to its symbol page), asset
  class, quantity, average cost and cost basis, or `No positions`. No market
  price or unrealized P&L is shown: values come from the snapshots.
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
- **Trades**: every fill, newest first: time (a link to its trade page), side,
  symbol (a link to its symbol page), asset class,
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

## Symbol page
`/competitor/<id>/symbol/<asset_class>/<symbol>` (the symbol may hold a slash,
`BTC/USD`). A 404 when the competitor is not in the season, the asset class is
not `stock`, `crypto` or `option`, or the competitor has neither a fill nor a
position with that symbol **and** that asset class: a stock and a crypto with
the same symbol text never mix. It shows the header strip; the symbol,
its asset class and a link back to the competitor; the open position (quantity,
average cost, cost basis) or `No open position`; tiles with its fills, buys,
sells, closed trades, wins and realized P&L (the exact sum of its fills'
realized P&L, green above 0, red below); a **Price** chart of its snapshot
prices from `valuation_prices` with source `quote` or `last_good` (never
`average_cost`, which can pool several holders' costs) with one marker per fill
at its fill price (buys green, sells red, each with a tooltip of side, quantity,
price and time), or `No prices yet`; and its Trades, newest first, with the
competitor page's columns and reasons.

## Trade page
`/competitor/<id>/trade/<fill_id>`. A 404 when the competitor is not in the
season or the fill does not exist or is another competitor's. It shows the
header strip; links back to the competitor and the symbol page; the
**fill** (time, side, symbol, asset class, quantity, price, gross, realized P&L,
order id) and its **reason**, made by the same code as the Trades row (below).

- **Run**: the run found as in Trade reasons: id, schedule, slot time or
  `manual`, trigger, status and `dry run` badges, started, ended, order count and
  error; then its orders (`Runner.run_orders`: seq, symbol, asset class, side,
  quantity, notional, status, reject reason) with this fill's row marked `this
  fill`, and its rejections (`Runner.run_rejections`: seq, item, reason) or `No
  rejections`. A settlement fill shows `No run: option settlement` and its
  journal note; any other fill without a run shows `No run recorded`.
- **Model reply**: every `llm_calls` row of that run (same competitor and
  `run_id = CAST(runs.id AS TEXT)`), oldest first: time, outcome, slot,
  provider, model, backup used, attempt, tokens in / out, latency, cost (or
  `unpriced`), error and the reply text in a wrapping block (`No reply` when
  there is none). The newest `ok` call, the one the model reason is read from,
  has a `reason source` badge. `No model call in this run` with none. Prompts
  are never shown.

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

All text from models, reports, errors, journal notes, rejections and the
database's symbols is HTML-escaped, and wraps so a long token never widens the
page (a symbol or model id longer than 40 characters may wrap anywhere; shorter
ones never break). A lone surrogate in a reason (a JSON `\ud800`
escape in a reply) is shown escaped as `\ud800`, never an error.

## Status page
`GET /status` (`blueprints/status/`: `routes.py` HTTP only, `service.py` with no
Flask import) shows how the contest is running, starting with six **health
tiles** after the header strip. It resolves the season and
handles a missing season file, a missing database and read errors exactly as
the other pages (a database without a competitor of the season file is the same
500 card as on the leaderboard: `error: database <db> has no competitor ...`), and follows the same read-only rules: plain SELECTs only, no
table, file or lock is created or taken, no strategy runs and no market data or
model is called. A registry is built from the season only to read the
strategies' schedules. Every time is computed in UTC and shown in New York
time; outside text is escaped and wraps; every table sits in a `.table-wrap`.

Each tile links to its card and has one line in a semantic colour. "Last 24 h"
is `[now - 24 h, now]` by the page clock, in UTC:
- **Worker** (`#worker`): green running, red not responding, amber stopped, as
  the Worker card.
- **Snapshots** (`#runs`): red `Overdue <t>` when the leaderboard's Overdue rule
  fires (the same code); else the latest snapshot's time and status, amber when
  `stale` or `missed`, green when `ok`; grey `No snapshot yet`.
- **Runs (24 h)** (`#errors`): runs created in the last 24 h with status `error`
  or `interrupted`, and `missed`: red when the first is above 0, else amber when
  the second is, else green.
- **Backups** (`#backups`): red on a backup read error, else amber when `Backup
  overdue`, else green with the newest backup time, else grey `No backup yet`.
- **Data failures (24 h)** (`#data-failures`): `missing_quote` and `stale_quote`
  orders of runs created in the last 24 h, and `stale` and `missed` snapshots
  taken in it: amber above 0, else green.
- **Model failures (24 h)** (`#model-failures`): calls in the last 24 h whose
  outcome is not `ok`, of all calls in it: amber above 0, else green.

The cards:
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
- **Run timeline (7 days)**: one lane per competitor in season order over
  `[now - 7 days, now]`, each run a mark at its slot time (its created time for a
  manual run): green `ok`, red `error`, amber `missed` or `interrupted`, blue
  `running`, hollow for a dry run, each with a tooltip `<competitor id>
  <schedule> <time ET> <status>[ dry run]`. Marks are painted `ok` first and
  `error` last, so a failure is never hidden under frequent `ok` runs. Each New
  York midnight is a tick: a day line, drawn in every lane at every window
  width, and a label `MM-DD` under the lanes. Whether a label shows depends on
  the tick's place along the track (0 % at the left edge, 100 % at `now`) and
  on the window width (`EDGE_START`, `NOW_ROOM` and `NOW_ROOM_NARROW` in
  `blueprints/status/service.py`). In a window wider than 900 px, a label
  within 4 % of the left edge is left-aligned, and one past 93 %, where it
  would reach the `now` label, is left out. In a window 900 px wide or less,
  only the labels from 4 % to 85 % show: the left-edge label is left out too,
  and labels are left out from further away from `now`. `now` is the right
  edge, and a legend explains the colours.
  `No runs in the last 7 days` with none.
- **Backups**: the newest backup of this season (`engine.backup.latest_backup`)
  with its time and path, or `No backup yet`; a `Backup overdue` warning when
  the season has started and the newest backup (or, with none, the season
  start) is more than 26 hours old. A backup `.toml` that cannot be read (a
  `.toml` that is a folder, for example) is one escaped `error:` line in this
  card while the rest of the page shows. A season file that cannot be read
  fails the whole page with a 500, as in "Read-only". A `backups/`
  folder that cannot be listed reads as empty (`Path.glob` drops the error), so
  the card shows `No backup yet`, and `Backup overdue` once the season start is
  more than 26 hours old.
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
The value chart is a server-rendered inline SVG of `metrics.series`: one line
per competitor and one for the benchmark over snapshot time, with a `viewBox` and
`width: 100%`. There is no external script, CDN or chart library. Every
coordinate, tick and percentage is computed in `service.py` with `Decimal` and
written with 2 places; scripts only place what the server computed. The drawdown
and price charts use the same component.

- **Axes**: the y axis has tick labels in the money format (`%` on the drawdown
  chart) and grid lines; a tick label has as many decimal places as the step
  needs, at least cents (`$0.155` for a step of 0.005), so no two labels are
  equal. The step is the smallest 1, 2 or 5 times a power of ten
  that is at least `(high - low) / 4`, and the axis runs from
  `floor(low / step) * step` to `ceil(high / step) * step`: 3 to 7 ticks with
  every value inside. When `low == high` it first widens to `low - d` ..
  `high + d`, `d = max(|low| / 100, 1)`. The x axis has at most 6 date labels
  (`YYYY-MM-DD`, New York), evenly spaced in time from the first to the last
  point (on the price chart the fill markers count as points), a repeated date
  dropped; on a phone every other one is hidden. The low
  and high values and the first and last dates are shown under the chart.
- **Hover**: moving the pointer (mouse, pen or touch) over the plot shows a
  guide at the nearest snapshot time and a tooltip with the time and, for each
  line shown, its value then or `—`. The plot takes focus: Left and Right move
  the guide from snapshot to snapshot, Escape hides it. Leaving the plot with a
  mouse, tapping or clicking outside it, or moving the focus away also hides it.
  On a phone the tooltip spans the plot's width just under its x axis. The
  data comes from the server as JSON (`|tojson`) and is written with
  `textContent`.
- **Filters**: each line has a legend entry (the name and market) with a
  checkbox, checked by default; the leaderboard also has one checkbox per market
  of the season, in season order. A competitor line shows only when its own and
  its market's boxes are checked (the benchmark has only its own); hidden lines
  leave the tooltip, and the y scale never changes. With scripts off every line
  shows.
- **Lines**: on the value chart the benchmark line is `--text-primary` and
  thicker; competitors cycle through the info, success, warning and danger
  colours and `--text-secondary`, solid then dashed, by season order, so all
  ten differ. A line with one point is a dot. With no snapshot the chart says
  `No snapshots yet`.
- **Price chart** (symbol page): one line of the symbol's prices with the fill
  markers. The tooltip, `Low` and `High` show each price with its own decimal
  places, at least cents (`$0.1523`), so a sub-dollar price is never rounded;
  tick labels follow the axis rule above. With no price it says `No prices yet`.

## Layout
`static/css/base.css` holds every colour as a variable in `:root`
(`docs/design.md`); checkboxes use a token `accent-color` and `color-scheme:
dark`. Bars, tiles and lanes are HTML with positions as server-computed
percentages; tick labels are HTML so they stay readable on a phone. Every table sits in a `.table-wrap` with `overflow-x: auto`,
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
and losing sells, open positions, and in its last trading days (so the status
page's run timeline shows them) one `error` run, one `missed` run and one manual
dry run; `wheel` and `congress` have none. The same clock time gives the
same data. Exit codes: 0 written; 1 refused or failed (the directory is removed); 2
an existing or unusable `--dir`.
