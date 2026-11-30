# Strategy runner and scheduler

Strategies decide orders; the engine fills them. `worker.py` runs every
implemented strategy on its schedules, and `scripts/run_strategy.py` dry-runs
one strategy once. Only the worker trades: manual runs are always dry runs (no
manual trades). Every run is recorded in the season database.

## Strategy interface
A strategy (`engine/strategy.py`, base class `Strategy`) is any object with:

- `id`: the competitor id from the season file;
- `schedules`: a tuple of at least one `Schedule`, names unique;
- `run(context)`: returns a list or tuple of `Order`.

`Order(symbol, asset_class, side, quantity=None, notional=None)` has no
competitor, order key or price: the runner sets the competitor and the key, and
the ledger sets the price (fairness rule 1). Give exactly one of `quantity` and
`notional` (dollars), as `Decimal` or `int`, never float. `asset_class` is
`stock`, `crypto` or `option`. An `option` order (the wheel only) names an OCC
contract symbol (`XYZ270125P00045000`) and gives a whole number of contracts
as `quantity`, never a `notional`: `sell` opens a short, `buy` closes one
(`docs/OPTIONS.md`). An order that breaks these rules makes the run `error`.

**Order keys** (a stable contract): the runner submits order number `seq` of
the list `run` returned (its index, from 0) with the ledger order key
`<competitor_id>:<run_id>:<seq>`, for example `trailing-stop:42:0`. A strategy
learns whether its order filled only at a later run: it can save the key in its
state and look it up then in `account.orders()` (`order_key`, `status`) and
`account.fills()` (`order_id`, `price`). A dry run submits nothing, so its keys
never appear in the ledger.

`run` gets a `RunContext` with:

- `competitor_id`, `run_id` (pass it to `complete_json(..., run_id=...)`),
  `schedule` (the schedule name), `slot_at` (aware datetime, `None` for a
  manual run), `dry_run`;
- `clock`: returns the current aware datetime (the runner's injected clock);
- `market_data`: the `MarketDataProvider` (quotes, bars, `calendar`);
- `account`: read-only view of this competitor only: `cash()`,
  `starting_cash()`, `positions()`, `orders()`, `fills()`, `reserved_cash()`
  (the cash the competitor's open short puts hold as collateral, in dollars;
  0 without options), `slippage_bps(asset_class)` (the slippage the ledger
  fills with, from the runner's season), and `stale_quote_seconds(asset_class)`
  (how old a quote may be when the ledger fills, in seconds, from the runner's
  season; `option` included);
- `state`: this competitor's state store: `get(key, default=None)`,
  `set(key, value)`, `delete(key)`. Keys are non-empty str. Values are `None`,
  bool, int, str, `Decimal` (round-trips exactly), and lists or str-keyed dicts
  of these; anything else, a float included, raises `TypeError`. Writes are
  buffered (`get` sees them) and saved only when `run` returns valid orders in a
  real run;
- `llm`: the run's LLM client (an object with `complete_json(...)`, the
  `llm.client.LLMClient` signature), or `None` when the runner has no `llm`;
- `reject(seq, item, reason)`: records that item number `seq` (an int >= 0, its
  index in the model's reply) of this run's decision was refused. `item` is
  what the model sent for that entry (any JSON value); `reason` is a non-empty
  str. Rejections are saved with the run's orders, in dry and real runs, and
  only when `run` returns a valid result. AI strategies get their rejections
  from `engine/decisions.py` (see `docs/AI-DECISIONS.md`).
- `report(value)`: sets this run's report, one value per run (a later call
  replaces an earlier one). It takes the state store's values (`None`, bool,
  int, str, `Decimal`, and lists or str-keyed dicts of these), encoded the same
  way, so `Decimal` round-trips exactly; anything else, a float included,
  raises `TypeError` at the call. The report is saved with the run's orders, in
  dry and real runs, and only when `run` returns a valid result. The oversold
  strategy reports each scan and exits run this way (see `docs/OVERSOLD.md`), and
  the trailing stop each `checks` run that orders, with each order's rule reason,
  the congress mirror each `pick` and `mirror` run and each `checks` run that
  orders, and the wheel each `open` run and each `checks` run that orders (see
  `docs/AI-DECISIONS.md`). The competitor pages read them
  (`docs/LEADERBOARD.md`).

Register a strategy in `strategies/__init__.py`: `IMPLEMENTATIONS` maps the
competitor id to a class or zero-argument factory. Each strategy lives in
`strategies/<name>/`. Competitors with no entry are listed as not implemented.
An entry whose id the season does not list is skipped (examples run only in
seasons that list them; the dev season lists no contest competitor);
`tests/test_registry.py` checks that every id is a competitor of
`config/season.toml` or starts with `example-`.

## Schedules
`engine/schedule.py`. Times are New York wall times, given as naive
`datetime.time` with zero seconds:

| Constructor | Slots |
| --- | --- |
| `market_days(name, *times)` | every trading day at each time |
| `weekly(name, at)` | first trading day of each ISO week (Monday, or the next trading day that week) |
| `monthly(name, at)` | first trading day of each month |
| `market_interval(name, minutes)` | each trading day at the open, then every `minutes` while before the close |
| `every_day(name, minutes)` | every calendar day from local midnight, every `minutes` (must divide 1440) |

Calendar rules: a fixed-time slot exists only inside that day's session,
`open <= t < close`. On an early-close day (13:00), a time from the early close
up to the normal 16:00 close moves earlier to stay the same number of minutes
before the close: 15:45 runs at 12:45, 13:00 at 10:00. A moved time that lands
on another time of the same schedule is one slot. `market_interval` slots are `open + k*minutes < close`. `every_day` ignores the
market calendar. DST: a wall time that does not exist (spring forward) has no
slot; one that occurs twice (fall back) runs once, at its first occurrence.
`slots(schedule, calendar, start, end)` lists the slots in `[start, end)`.

## Runs
`engine/runner.py`, `Runner(db_path, season, registry, market_data, clock, llm=None)`.

`llm` is `None` or a zero-argument callable returning an LLM client. The runner
calls it once per executed run (real or dry; not for a missed, busy or
already-done slot), in the thread doing the run, and passes the client as
`RunContext.llm`. When the client has a `close()` method the runner calls it
when the run ends, whatever the outcome (a failing `close` is logged and
leaves the run's status alone). A failing factory makes the run `error`.

- `run_slot(competitor_id, schedule, slot_at)`: the worker's call. Runs a
  scheduled slot at most once. `slot_at` must be a real, past slot of that
  schedule (`ValueError` otherwise, nothing recorded).
- `run_now(competitor_id, schedule=None)`: the command's call. Always a dry
  run: it places no order and changes no cash, positions or state. Manual runs
  never consume a scheduled slot.

Statuses: `running`, `ok`, `error`, `missed`, `interrupted`. A request that
does not run returns `already_done` (the slot is already recorded) or `busy`
(the strategy is running) and records nothing.

**The 15-minute rule**: a slot 15 minutes late or more when `run_slot` is
called is recorded `missed` and `run` is not called; less than 15 minutes late,
it runs. Missed slots are never replayed (fairness rule 4).

**The lock**: a strategy never runs twice at once, across threads and
processes. The runner holds an exclusive `flock` on
`<db_path>.locks/<competitor_id>.lock` for the whole run. When it takes the
lock, rows of that competitor still `running` (left by a crashed process) become
`interrupted`.

**Errors**: any exception from `run` (an `LLMError` included), or an invalid
result, makes the run `error`: nothing is submitted and state is not saved. The
error is stored as `<ExceptionType>: <message>` on one line, at most 500
characters, with unencodable characters escaped; the traceback goes to the
`runner` logger. Order rejections (`missing_quote`, `market_closed`, ...) are
normal outcomes and leave the run `ok`. If the ledger raises on an order, that
order is `error`, the run is `error`, and later orders stay `not_submitted`.

**Dry runs**: orders are validated as in a real run and recorded with status
`dry_run`; nothing is submitted, no state is saved, and cash, positions and
the ledger tables are unchanged.

**Option settlement**: in a real run only, after the lock is taken and before
`run` is called, the runner settles every expired short option of that
competitor with `engine.options.settle_due(ledger, market_data, competitor_id,
now)`: an option is due from its expiry day's session close. It makes one
`daily_bars(underlyings, "stock", day, day, adjustment="raw")` call per expiry
day and calls `Ledger.settle_option` with each underlying's close that day. An
underlying with no bar for that exact day or an unusable close is left open
and logged on the `runner` logger; a `MarketDataError` leaves every option
open and the run goes on. Either is retried at the next real run. The strategy
then runs on the settled ledger. Dry runs and the command never settle. For
competitors without options this reads their positions and does nothing else.
The outcomes and their ledger rows are in `docs/OPTIONS.md`.

## Tables
Created in the season database with `CREATE TABLE IF NOT EXISTS`; the ledger's
`user_version` is unchanged.

- `runs`: `id`, `competitor_id`, `schedule`, `slot_at` (UTC ISO, NULL for a
  manual run), `trigger` (`schedule` or `manual`), `dry_run`, `status`,
  `started_at`, `ended_at` (NULL for a missed slot), `order_count`, `error`,
  `created_at`. Unique on `(competitor_id, schedule, slot_at)`.
- `run_orders`: `run_id`, `seq`, `symbol`, `asset_class`, `side`, `quantity`,
  `notional_cents`, `status` (`dry_run`, `not_submitted`, `filled`,
  `rejected`, `error`), `reject_reason`, `ledger_order_id`.
- `run_rejections`: `id`, `run_id`, `seq`, `item` (the refused item as compact
  JSON text, `Decimal` written as its exact string), `reason`. Written in the
  same transaction as the run's `run_orders`, in dry and real runs alike; a run
  that raises or returns an invalid result writes none.
- `run_reports`: `run_id` (primary key, references `runs`), `report` (the
  value given to `RunContext.report`, as the state store's tagged JSON). Written
  in the same transaction as the run's `run_orders` and `run_rejections`, in dry
  and real runs alike; a run that raises or returns an invalid result writes
  none.
- `strategy_state`: `competitor_id`, `key`, `value` (JSON), `updated_at`.

`Runner.runs(competitor_id=None, limit=None)` (newest first),
`Runner.run_orders(run_id)` and `Runner.run_rejections(run_id)` (by `seq`) read
them. `Runner.run_report(run_id)` returns a run's decoded report, or `None`.
`Runner.latest_report(competitor_id, schedule)` returns `(run row as a dict,
decoded report)` for the newest run (highest id) of that competitor and
schedule that is not a dry run and has a report, or `None`: a newer dry run
never hides the last real one. `run_slot` and `run_now` return a
`RunResult(run_id, status, orders, error, rejections, report)`: `orders` and
`rejections` are that run's rows as dicts, by `seq` (both empty for `missed`,
`already_done` and `busy`), and `report` is its decoded report (`None` when it
has none, and for `missed`, `already_done` and `busy`).

## Worker
```bash
venv/bin/python worker.py [--db PATH [--season config/season.toml]]
```
Without `--db` the worker runs the active season: the season file and database
`engine.season.season_paths(SEASON)` gives (`SEASON` in `.env`, `real`,
`test` or `dev`; see `docs/TEST-RUN.md`); a missing database is `error: no database at
<db>: run venv/bin/python scripts/season.py init` and exit 2, and `--season`
without `--db` is exit 2. With `--db`, `--season` defaults to
`config/season.toml`. The database must exist and must hold every implemented
competitor of the season file (otherwise, or for a bad season file, one
`error:` line and exit 2).

One worker per database: right after checking the database, the worker takes
an exclusive non-blocking `flock` on `<db>.worker.lock`, writes its pid into it
and holds it until it exits. If another process holds it, the worker prints
`error: another worker is running on <db> (pid N)` and exits 2 before running
anything. `scripts/ops.py` and `scripts/season.py reset` use the same lock.

Keep awake: once setup has succeeded, the worker starts `caffeinate -i -s -w
<its pid>` and prints `keeping the Mac awake with caffeinate`; caffeinate ends
when the worker exits. Without `caffeinate` it prints a warning and carries on.

The worker prints the season, the database
and each competitor as `implemented` or `not implemented`, then ticks about
every 15 seconds. Each tick, for every implemented strategy not already
running, it runs (via `run_slot`, in time order) every slot since the latest
one recorded for that schedule, or since the season start. So overdue slots are
recorded `missed` and recent ones run. A slot refused as `busy` (a manual run
holds the lock) stops that job, so the next tick retries from it. Each strategy
has its own thread; a job that fails is logged and the others carry on.

Valuations: the worker also takes the 16:00 ET snapshots (`docs/METRICS.md`),
through `engine.valuation.Valuer` built from the same season file, database,
market data and clock (a failure there is one `error:` line and exit 2). Each
tick, if no valuation job is running, it submits one job that calls
`snapshot_slot` for every scheduled snapshot time after the newest scheduled
one (or from the season start) up to now, oldest first, skipping times that
already have a row (a manual snapshot at 16:00 counts), and logs
`valuation <at> <status>` for each. The 15-minute rule applies: a snapshot
15 minutes late or more is recorded `missed` and never replayed. A failing
valuation job is logged and never stops the strategy jobs, nor they it; it
runs even when no strategy is implemented. Market data is
`CachedProvider(AlpacaProvider(...))` behind a lock; with empty Alpaca keys the
worker warns and every quote is missing. Ctrl-C or SIGTERM waits for runs in
progress and exits 0. The dev server never starts the worker.

Heartbeat: before each tick the worker writes `<db>.worker.heartbeat`, one
line `<UTC ISO time from its clock> <pid>`, through a temporary file in the
same folder moved into place with `os.replace`, so the file is never
half-written. A failed write is logged on the `worker` logger and the worker
carries on. After a clean stop (SIGTERM or Ctrl-C, once the runs in progress
end) it removes the file. The status page (`docs/LEADERBOARD.md`) reads it to
show whether the worker is running.

Daily backup: each tick, when no backup job is running, the worker submits
one backup job (`engine.backup`, docs/RUNBOOK.md "Backups") when the newest
backup of the season is older than the most recent 17:00 ET, counting from the
first 17:00 at or after the season start. A worker stopped at 17:00 takes that
day's backup at its next tick, once. A failed job logs `backup failed` and is
tried again at most once per 10 minutes; it never stops the strategy or
valuation jobs. A success logs `backup <path>`.

LLM client: `worker.build_llm(db_path, clock)` loads `config/models.toml` once,
at startup (a missing or bad file is one `error:` line and exit 2), and returns
the runner's `llm` factory. Each run gets its own `LLMClient` with keys from
`config.py` and its own `UsageStore` on the season database, so every attempt
is stored in `llm_calls` with the run's id and no sqlite connection is shared
between threads; closing the client closes that `UsageStore`. The worker and
the command both use it (the command not for `--list`).

## Command
```bash
venv/bin/python scripts/run_strategy.py COMPETITOR --dry-run --db PATH [--season FILE] [--schedule NAME]
venv/bin/python scripts/run_strategy.py --list --db PATH [--season FILE]
```
Dry-runs one strategy once, now, and prints the run, its orders, its
rejections and any error. Each order is a line `  <seq> <side> <symbol>
<amount> <status> [<reject reason>]`; each refused decision item follows the
orders as `  rejected <seq> <reason> <item as compact JSON>`, one line each.
An AI strategy's dry run calls its model (the tokens are stored in
`llm_calls` with the dry run's id).
`--dry-run` is required: manual runs are dry runs only, for any season, and
without it the command exits 2 and records nothing. Exit 0 for `ok`, 1 for
`error` or `already running`, 2 for bad arguments, a missing or mismatched
database, a bad season file, or an unknown, not implemented or unknown-schedule
request.

## Trying the example in dev
`strategies/example_spy` (`example-spy`) buys SPY with 98% of cash at 09:35 on
the first trading day, then holds. It is listed only in
`config/season-dev.toml`, never in `config/season.toml`.

```bash
venv/bin/python -c "from engine.season import init_season, load_season; init_season('data/dev.db', load_season('config/season-dev.toml'))"
venv/bin/python scripts/run_strategy.py example-spy --db data/dev.db --season config/season-dev.toml --dry-run
venv/bin/python worker.py --db data/dev.db --season config/season-dev.toml
```

Or set `SEASON=dev` in `.env`: then `venv/bin/python scripts/season.py init`
creates `data/dev.db` from `config/season-dev.toml`, and `worker.py`,
`app.py` and `scripts/ops.py` use it without `--db`.
