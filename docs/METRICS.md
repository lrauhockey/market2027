# Valuation, benchmark and leaderboard measures

Every competitor is valued the same way, by the engine, from one price source
(`docs/PLAN.md` fairness rules 1, 2 and 4). `engine/valuation.py` takes the
snapshots; `engine/metrics.py` computes the leaderboard measures from them. No
dividends are paid to anyone and cash earns nothing (D4).

## Snapshot schedule
- **Scheduled**: 16:00 New York time on every calendar day inside the season
  (`season.start <= t < season.end`), weekends, NYSE holidays and early-close
  days included (crypto trades every day), plus `season.end` itself. For the
  real season the last snapshot is 2027-12-31 16:00 ET, which values open
  positions at that price (D3). A test season that ends at 2027-01-04 09:30 ET
  has a final snapshot at that time. DST days still have exactly one 16:00
  snapshot. `engine.valuation.valuation_slots(season, start, end)` lists them.
- **The worker takes them** (`docs/RUNNER.md`, Worker): each tick, one job
  values every due time, oldest first, through `Valuer.snapshot_slot(at)`.
- **The 15-minute rule**: a scheduled snapshot 15 minutes late or more is
  recorded `missed` and nothing is valued (no market data call). It is never
  taken later and labelled with the old time. Missed snapshots are never
  replayed.
- **On demand**: `Valuer.snapshot_now()` (the `snapshot` command) values
  everyone now, at the current minute. It takes no time, so nothing is ever
  backdated or valued ahead. It is refused before the season start or after the
  season end. It never places an order and changes no ledger table.
- **One row per time**: a second snapshot for a time that already has a row
  (any trigger, any status) returns `already_done` and writes nothing. A manual
  snapshot at 16:00 therefore stands in for that day's scheduled one.

## Prices
For each snapshot the engine reads every competitor's cash and positions in one
read transaction, then asks `latest_quotes` once per asset class for every held
`(symbol, asset_class)` plus SPY (stock). Each `(symbol, asset_class)` gets one
price, used for every competitor holding it. A stock and a crypto holding with
the same symbol text never share a price.

A quote is usable only when its symbol and asset class equal the requested
ones, its price is a `Decimal` or `int` (not a float or bool), finite and > 0,
and its timestamp is timezone-aware. An absent or unusable quote is a missing
price; a `MarketDataError` makes every price of that asset class missing. A
missing price uses, in order:

1. **last good**: the price of the newest earlier non-missed snapshot whose
   price row for the same symbol and asset class came from a quote;
2. **average cost**: with no last good price, each position is valued at its
   own ledger cost basis (its average cost times its quantity, exactly), so no
   competitor's value depends on what another paid. The one stored price row
   holds the holders' total cost basis / total quantity: with one holder that
   is its average cost; with several it is informational only. SPY's average
   cost is never used for the benchmark;
3. for SPY with neither, SPY has no price row in that snapshot and the
   benchmark has no value there.

**Stale** means a price was missing: every carried-over price row is stale, a
competitor is stale when any of its positions used a carried-over price, and
the snapshot is `stale` when any price row is stale or SPY has no price, else
`ok`. The age of a usable quote never makes it stale: outside market hours a
stock's latest trade is hours or days old (`docs/DATA.md`), so an age rule
would mark nearly every evening and weekend snapshot stale. Off-hours stock
prices are the latest IEX trade, which can be an after-hours trade. A
carried-over price is not adjusted for a split.

Position value in cents is `quantity * price * 100` rounded half up, per
position; a competitor's value is cash plus its position values. No slippage
is applied to valuations. All arithmetic is exact (`Decimal` and integer
cents).

**Options** (the wheel's short puts and covered calls, `docs/OPTIONS.md`): the
held contracts are asked for in one `latest_quotes(contracts, "option")` call.
A quote is usable by `engine.options.usable_option_quote` (an option `Quote`
for that contract with a finite `Decimal` bid and ask both above 0, the bid at
most the ask, and an aware time), the same check the ledger and the wheel use;
its price is the bid/ask midpoint (Assumption 3 of the wheel spec: the
midpoint, not the ask a buy-back would pay). A contract stands for 100 shares,
so its value in cents is `quantity * price * 100 * 100`, rounded half up: a
short's quantity is negative, so its value is negative (a liability). Last good
prices work as above. With no price ever, each holder's short is valued at its
own cost basis (minus the premium it received), never another holder's; the
informational price row is the holders' total cost basis / (total contracts x
100), a price per share like a quote. An option held after its expiry day,
before the runner settles it, is valued by these same rules (its last quote or
carried-over price).

## Benchmark
SPY's price from the season start, no dividends (D4). The baseline day is the
first trading day whose 09:30 ET open is at or after `season.start`
(2027-01-04 for the real season; a test season started mid-session uses the
next open). The baseline price is the `open` of SPY's daily bar for that day.
It is fetched during a snapshot once the clock is at or after that open and no
baseline is stored; it is stored only when the bar is for that day and its
open passes the price check above. A `MarketDataError` or a missing bar stores
nothing and is retried at the next snapshot (the snapshot itself is still
recorded). Once stored it never changes. A `Valuer` or a measures read given a
season whose start differs from the stored baseline's raises `ValueError`.

Benchmark value at a snapshot = `starting cash * SPY price / baseline`, in
cents rounded half up. It is computed when read, so snapshots taken before the
baseline was stored get a benchmark value once it is.

## Measures
`engine.metrics.leaderboard(db_path, season)` and `series(db_path, season)`
read only; they create no table and write nothing. Money is `Decimal` dollars
with 2 places. Percentages are computed exactly from unrounded values, then
rounded to `0.01` half up (away from zero). "Snapshots" below means non-missed
ones of both triggers, stale included.

| Measure | Definition |
| --- | --- |
| Portfolio value | value of the newest snapshot; the starting cash with none |
| Return % | `(value - starting cash) / starting cash * 100` |
| Return minus S&P 500 | competitor return minus benchmark return, both unrounded at the newest snapshot, then rounded; none when that snapshot has no benchmark value |
| Benchmark return % | `(SPY price / baseline - 1) * 100` at the newest snapshot with a SPY price |
| Maximum drawdown % | over the starting cash then each snapshot value in time order, the largest `(running peak - value) / running peak * 100`; `0.00` when it never falls. The benchmark's uses the starting cash then each benchmark value |
| Closed trades | fills with a realized P&L: stock and crypto sells (a trim counts), option buys to close, and the option leg of each settlement (assigned, called away or expired). Stock buys, option sales and an assignment's share purchase have none. A called-away settlement's share sale is a sell and counts too |
| Wins, win rate % | those fills with realized P&L > 0; `wins / closed trades * 100`, none with no closed trades |
| Days in market | distinct New York dates of snapshots at which the competitor held any position |
| AI cost | `llm_calls` of the competitor's scheduled runs (`runs.trigger = 'schedule'`): input and output tokens of every attempt (failed ones included), the exact sum of priced `cost_usd`, and the count of unpriced calls. Manual dry runs and calls with no run are not counted |

Competitors are ranked by unrounded return, highest first, ties in season file
order. `series` gives each competitor's `(at, value, stale)` per snapshot and
the benchmark's `(at, value)` per snapshot with a SPY price, once a baseline
exists.

## Tables
Created in the season database with `CREATE TABLE IF NOT EXISTS`; the ledger's
`user_version` is unchanged, so an existing season database needs no reset.
Times are UTC ISO, money integer cents, prices Decimal text.

- `valuations`: `id`, `at` (unique, the snapshot time), `trigger` (`schedule`
  or `manual`), `status` (`ok`, `stale` or `missed`), `created_at`. A missed
  snapshot has this row only.
- `valuation_competitors`: `valuation_id`, `competitor_id`, `cash_cents`,
  `positions_value_cents`, `value_cents`, `position_count`, `stale`.
- `valuation_prices`: `valuation_id`, `symbol`, `asset_class`, `price`,
  `quote_at` (the quote's time, NULL when carried over), `source` (`quote`,
  `last_good` or `average_cost`), `stale`.
- `benchmark`: at most one row: `season_start`, `symbol` (`SPY`), `day`,
  `price` (the baseline), `created_at`.

All rows of one snapshot are written in one transaction.

## The snapshot command
```bash
venv/bin/python scripts/season.py snapshot [--db PATH [--season FILE]]
```
Takes an on-demand snapshot of the active season (`SEASON` in `.env`), or of
`--db` with `--season` (default `config/season.toml`; `--season` needs
`--db`). It uses the worker's market data setup, including its warning when the
Alpaca keys are empty. It prints `snapshot <at UTC ISO> <status>`, then one
line per competitor in season order, `<id> value $<value> cash $<cash>` with
` stale` appended when that competitor is stale, then
`benchmark SPY $<value> <return>%`, or `benchmark SPY not started` when there
is no baseline or SPY price. A second run in the same minute prints
`snapshot <at UTC ISO> already recorded`. It takes no time option.

Exit codes: 0 for a stored or already recorded snapshot; 1 when refused
(outside the season), for a database schema version mismatch, or when the
database fails while the snapshot is taken (for example it stays locked); 2 for bad
arguments, a missing or mismatched database or a bad season file.
