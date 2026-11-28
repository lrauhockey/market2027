# Oversold strategy

The `oversold` competitor (PLAN section 4 "Oversold"): buy the most oversold
S&P 500 stocks by 21-day Williams %R, and sell on recovery, a 10% stop or after
20 trading days. Code: `strategies/oversold/` (`__init__.py` the strategy,
`indicators.py` %R and trend, `quality.py` the quality filter place). It makes
no model call and keeps no state: every run works from the ledger.

## Constants
At the top of `strategies/oversold/__init__.py`:

| Constant | Value | Meaning |
| --- | --- | --- |
| `UNIVERSE` | `"sp500"` | `config/universe/sp500.txt` |
| `PERIOD` | `21` | %R window, in daily bars |
| `ENTRY_BELOW` | `-80` | a candidate has %R strictly below this |
| `EXIT_ABOVE` | `-20` | sell when %R is strictly above this |
| `STOP` | `0.10` | sell at or below 10% under the average cost |
| `MAX_HOLD_DAYS` | `20` | sell after this many trading days held |
| `MAX_POSITIONS` | `5` | stock positions at most |
| `POSITION` | `0.20` | each buy is 20% of starting cash ($20,000.00 of $100,000) |
| `SCAN_AT` | `09:45` | New York |
| `EXIT_AT` | `15:45` | New York |
| `STOP_MINUTES` | `30` | the stop-only check interval |
| `BAR_DAYS` | `120` | calendar days of daily bars requested |

Season values come only from the run's `context.account` (`starting_cash()`,
`stale_quote_seconds("stock")`); nothing under `strategies/oversold/` reads a
season file.

## Schedules

| Schedule | Kind | When |
| --- | --- | --- |
| `scan` | `weekly` | 09:45 on the first trading day of each ISO week (Monday, or Tuesday after a Monday holiday) |
| `exits` | `market_days` | 15:45 every trading day; 12:45 on a 13:00 early close |
| `stops` | `market_interval` | every 30 minutes in market hours, from the open (09:30 to 15:30) |

Any other schedule name raises `ValueError`.

## Williams %R, EMA and trend
`strategies/oversold/indicators.py` is ported from the old scanner and uses
pandas (no TA-Lib). It is the only module that imports pandas.

- `williams_r(highs, lows, closes, period=21)`: `(HH - close) / (HH - LL) * -100`,
  with HH the `rolling(21).max()` of highs and LL the `rolling(21).min()` of
  lows. NaN for the first 20 rows and wherever HH equals LL.
- `ema(series, span=13)`: `series.ewm(span=13, adjust=False).mean()`, seeded at
  the first non-NaN value (`e = a x + (1 - a) e`, `a = 2 / 14`).
- `trend_confirmed` (the old `confirm_trend`): the last %R is below the last EMA
  and the EMA fell over the last two rows (`ema[-1] - ema[-3] < 0`); `False`
  with fewer than 3 EMA values. It is information only, never a buy or sell
  condition.

%R is a ratio, not money: it is computed in float64, then the last %R and EMA
are converted to `Decimal` and rounded half-even to 4 places. Every decision
(signal, ranking, recovery exit) uses that 4-place `Decimal`, so the stored
value and the decision agree. A %R of exactly -80 is not a candidate and
exactly -20 is not a recovery.

`analyze(bars)` (oldest first) returns an `Analysis(williams_r,
williams_r_ema, trend_confirmed, close, day)` or a skip reason:

- `bad_data`: a bar's high, low or close is not a finite `Decimal` > 0, or its
  high is below its low;
- `not_enough_data`: fewer than 21 bars;
- `no_range`: the last 21 bars' highest high equals their lowest low.

## Which bars
The run date is the New York date of the slot (of the clock for a manual run).
The last session is the latest trading day before the run date. Each scan or
exits run makes one `daily_bars` call from run date - 120 days to run date - 1
day; a bar dated on or after the run date is ignored, so %R is always on the
last completed session's close (never today's partial bar). A recovery on day D
therefore sells at the exits run of day D+1. A symbol missing from the result
is `no_data`; one whose latest bar is not the last session is
`no_recent_bar`.

## Scan
1. Analyze every universe symbol. Candidates have %R below -80; every other
   symbol is counted by reason: `no_data`, `no_recent_bar`, `bad_data`,
   `not_enough_data`, `no_range`, `not_oversold`.
2. Rank candidates by %R ascending (most oversold first), ties by symbol. Rank
   is 1-based.
3. Free slots = 5 minus the stock positions held. Position size = starting cash
   x 20%, rounded down to cents.
4. One `latest_quotes` call for the candidates not held (none when there are
   none). A quote is fresh under the ledger's stale limit at the clock's time.
5. Each candidate gets exactly one outcome, the first that applies, in rank
   order: `already_held`, `quality_failed`, `no_free_slot`, `not_enough_cash`
   (remaining cash below the position size: no smaller position is bought),
   `no_fresh_quote`, else `buy` (a notional buy of the position size; one slot
   and the position size of cash are used).

The buys are returned in rank order. A held stock is never bought again; a
stock sold earlier can be bought at a later scan. A scan with no free slot
still analyses and reports (every non-held candidate is `no_free_slot`).

## Quality filter (S09)
`strategies/oversold/quality.py` is where S09's D6 filter goes ("Buffett score
5 of 10 or better, then most oversold first": the score filters, %R ranks).
`Oversold(quality=None)` takes a callable `quality(symbols, context)` returning
`{symbol: QualityResult(passed, detail)}`; the default `pass_all` passes every
symbol with `detail` None. It is called once per scan with the non-held
candidates in rank order, and not at all when there are none. Candidates past
the free slots are still checked, so the scan shows their result. `detail` is
stored in the report, so it takes the report's value types.

## Exits
`exits` looks at each held stock (in ledger order, by symbol), with one
`daily_bars` and one `latest_quotes` call for the held symbols (no market data
call with no holding), and sells the whole quantity on the first that applies:

1. `stop`: the quote is fresh and its price is at or below average cost x 0.90;
2. `recovered`: the analysis exists and %R is above -20;
3. `time`: the trading days after the entry date, up to and including the run
   date, are 20 or more (bought on day D: sold at the exits run of the 20th
   trading day after D; holidays do not count).

"Fill price" is the ledger's `average_cost`: the strategy never adds to a
holding, so it equals the entry fill, and it stays right after a split. The
entry date is the New York date of the latest stock buy fill of that symbol.
`recovered` and `time` do not need a fresh quote: the sell is returned anyway
and the ledger's refusal (`stale_quote`, `missing_quote`) is recorded in
`run_orders`; the condition is checked again at the next exits run. A holding
whose analysis is a skip reason is not `recovered` that day.

`stops` reads no bars and writes no report: each held stock with a fresh quote
at or below average cost x 0.90 is sold whole; one with no fresh quote waits for
the next slot. With no holding it makes no market data call.

## Reports
Each scan and exits run stores a report with `RunContext.report` (table
`run_reports`, see `docs/RUNNER.md`). Numbers are `Decimal` or int, dates are
ISO strings.

Scan (values as decoded by `Runner.run_report`):

```python
{"kind": "scan", "run_date": "2027-01-04", "last_session": "2026-12-31",
 "universe": 503, "free_slots": 5, "cash": Decimal("100000.00"),
 "position_size": Decimal("20000.00"), "counts": {"no_data": 2, "not_oversold": 500},
 "candidates": [{"rank": 1, "symbol": "AAPL", "williams_r": Decimal("-95.5000"),
                 "williams_r_ema": Decimal("-90.1234"), "trend_confirmed": True,
                 "close": Decimal("104.50"), "quality": {"passed": True, "detail": None},
                 "outcome": "buy"}]}
```

`williams_r_ema` may be None. `quality` is None for an `already_held`
candidate. `free_slots` and `cash` are before buying.

Exits:

```python
{"kind": "exits", "run_date": "2027-02-02", "last_session": "2027-02-01",
 "holdings": [{"symbol": "AAPL", "quantity": Decimal("10"), "average_cost": Decimal("100"),
               "price": Decimal("95.00"), "williams_r": Decimal("-50.0000"), "skip": None,
               "trading_days_held": 20, "outcome": "sell", "reason": "time"}]}
```

`price` is the fresh quote price or None; `williams_r` is None and `skip` holds
the reason when the holding's analysis was skipped. `outcome` is `sell` or
`hold`; `reason` is `stop`, `recovered`, `time` or None.
`holdings` is empty with no holding.

The competitor page (S06) shows the latest scan with
`Runner.latest_report("oversold", "scan")`: the newest real (not dry) scan run
and its report. Dry runs store their report too, but never hide the last real
scan.

## Errors and manual runs
A `MarketDataError` or any other exception makes the run `error` (runner
behaviour): nothing is submitted and no report is stored. A failed scan is not
replayed: free slots wait for the next week's scan (fairness rule 4). Manual
runs are dry runs, for any schedule:
`venv/bin/python scripts/run_strategy.py oversold --dry-run --db PATH --schedule scan`.
A dry run records its orders and report but changes no cash, positions, ledger
rows or state.
