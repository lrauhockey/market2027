# Oversold strategy

The `oversold` competitor (PLAN section 4 "Oversold"): buy the most oversold
S&P 500 stocks by 21-day Williams %R, and sell on recovery, a 10% stop or after
20 trading days. Code: `strategies/oversold/` (`__init__.py` the strategy,
`indicators.py` %R and trend, `quality.py` the quality filter, `buffett.py` the
Buffett formulas), with SEC data from `marketdata/sec.py`. It makes no model
call and keeps no state: every run works from the ledger.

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
4. One quality check (the Buffett filter, below), then one `latest_quotes`
   call, for the candidates not held (neither when there are none). A quote is
   fresh under the ledger's stale limit at the clock's time, judged after the
   SEC lookups.
5. Each candidate gets exactly one outcome, the first that applies, in rank
   order: `already_held`, `quality_failed`, `no_free_slot`, `not_enough_cash`
   (remaining cash below the position size: no smaller position is bought),
   `no_fresh_quote`, else `buy` (a notional buy of the position size; one slot
   and the position size of cash are used).

The buys are returned in rank order. A held stock is never bought again; a
stock sold earlier can be bought at a later scan. A scan with no free slot
still analyses and reports (every non-held candidate is `no_free_slot`).

## Quality filter (S09)
PLAN D6: "Buffett score 5 of 10 or better, then most oversold first". The score
only filters: candidates keep their %R rank and order, and a higher score never
moves a candidate up. A candidate whose score is below 5, or whose SEC data is
missing, is `quality_failed` and never bought.

`Oversold(quality=None)` takes a callable `quality(symbols, context)` returning
`{symbol: QualityResult(passed, detail)}`. The default is `BuffettFilter` on a
`SecClient` built from `config.SEC_USER_AGENT` (read when the strategy is built)
and the cache `data/sec_cache.db`; building it makes no request and creates no
file. `pass_all` (every symbol passes, `detail` None) stays for tests. The filter
is called once per scan with the non-held candidates in rank order, and not at
all when there are none. Candidates past the free slots are still checked, so
the scan shows their result. It makes one `SecClient.lookup` call per scan
(`docs/DATA.md` "SEC EDGAR"). `exits` and `stops` never call the filter or the
SEC.

### Inputs from SEC companyfacts
Each input is read from the us-gaap `units.USD` entries of its concepts:

| Input | Concepts, in priority order |
| --- | --- |
| Assets | `Assets` |
| Liabilities | `Liabilities` |
| Equity | `StockholdersEquity` |
| CurrentAssets | `AssetsCurrent` |
| CurrentLiabilities | `LiabilitiesCurrent` |
| Cash | `CashAndCashEquivalentsAtCarryingValue` |
| ShortTermInvestments | `ShortTermInvestments` |
| Revenue | `Revenues`, `RevenueFromContractWithCustomerExcludingAssessedTax`, `SalesRevenueNet` |
| OperatingIncome | `OperatingIncomeLoss` |
| InterestExpense | `InterestExpense` |
| NetIncome | `NetIncomeLoss` |
| OperatingCashFlow | `NetCashProvidedByUsedInOperatingActivities`, `NetCashProvidedByOperatingActivities` |
| CapEx | `PaymentsToAcquirePropertyPlantAndEquipment` |

An entry is **annual** when its `form` is `10-K` or `10-K/A`, its `val` is an
int or a finite number (never a bool; one with an exponent beyond +-30 is
dropped as absurd), and it is an instant (no `start`) or a
duration of 350 to 380 days (`end - start`, inclusive). A quarterly duration
inside a 10-K is not annual. When several annual entries share an `end`, the one
with the latest `filed` wins (a restatement), and on a tie the later one in the
reply.

- Each input takes the annual value with the latest `end` across its concepts;
  on a tie the concept earlier in the list wins (so the ASC 606 revenue concept
  is used when `Revenues` is absent or ends earlier).
- The **period end** is the latest `end` among the inputs found. An input whose
  latest value ends before it counts as missing: fiscal years are never mixed.
- The **earnings history** is the `NetIncomeLoss` annual durations, one per
  distinct `end` (a 10-K's two comparative prior years count once), newest
  first, at most 10.
- Everything is `Decimal`; no float is used.

### Formulas
Ported from the old app's `formulas.py`, same keys, order, thresholds and
comparisons. A ratio is rounded half-even to 4 places and the comparison uses
the rounded value (`roe` and `operating_margin` are percentages).

| # | Key | Formula | Passes when |
| --- | --- | --- | --- |
| 1 | `cash_test` | (Cash + ShortTermInvestments) / Liabilities | > 1.0 (Liabilities 0 passes, value None) |
| 2 | `debt_to_equity` | Liabilities / Equity | < 0.5 |
| 3 | `free_cash_flow` | (OperatingCashFlow - abs(CapEx)) / Liabilities | > 0.25 |
| 4 | `roe` | NetIncome / Equity x 100 | > 15 |
| 5 | `current_ratio` | CurrentAssets / CurrentLiabilities | > 1.5 |
| 6 | `operating_margin` | OperatingIncome / Revenue x 100 | > 12 |
| 7 | `asset_turnover` | Revenue / Assets | > 0.5 |
| 8 | `interest_coverage` | OperatingIncome / abs(InterestExpense) | > 3 |
| 9 | `earnings_stability` | positive years in the earnings history (value: the int count) | 8 or more, of at least 8 years |
| 10 | `capital_allocation` | the `roe` result again | > 15 |

Each formula is `pass`, `fail` or `unknown`:

- A missing input, a zero denominator, or fewer than 8 earnings years gives
  `unknown` with value None. A missing ShortTermInvestments makes `cash_test`
  `unknown` (missing data does not pass).
- Equity at or below 0 makes `debt_to_equity`, `roe` and `capital_allocation`
  `fail` with value None (the old float code passed D/E on negative equity).

The **score** is the number of `pass` results (0 to 10). A candidate passes when
its score is 5 or more; `unknown` and `fail` both count as not passing.

### `detail` and reasons
`QualityResult.detail`, stored in the scan report:

```python
{"score": 7, "unknown": 0, "reason": None, "cik": "0000320193", "period_end": "2025-09-27",
 "formulas": [{"key": "cash_test", "status": "fail", "value": Decimal("0.3000")},
              ...,  # 10 in the order above
              {"key": "capital_allocation", "status": "pass", "value": Decimal("158.3333")}]}
```

`unknown` counts the `unknown` formulas. When the SEC lookup gives a reason
instead of facts, `score` is 0, `unknown` 10, `period_end` None, every formula
`unknown` with value None, `cik` the CIK when one was found, and `reason` one of:

- `no_user_agent`: `SEC_USER_AGENT` is empty, so no request is made. The
  strategy then buys nothing;
- `no_cik`: the symbol is not in the SEC ticker map;
- `no_facts`: the SEC has no companyfacts for the CIK (HTTP 404);
- `sec_error`: a request or reply failed, or the SEC rate-limited or blocked us.

### Old-code defects fixed
The port fixes the old SEC client, which would have made most S&P 500
candidates `unknown`: the CIK comes from the SEC ticker map (dots become
dashes: `BRK.B` is `BRK-B`) instead of 33 hard-coded tickers and an invalid URL;
the concept names are the real us-gaap ones (`AssetsCurrent`,
`LiabilitiesCurrent`, `PaymentsToAcquirePropertyPlantAndEquipment`, the
operating cash flow and ASC 606 revenue concepts); earnings are one value per
fiscal year end instead of 10 entries by `fy` with duplicates; flows must be
annual durations, not any duration in a 10-K; and HTTP 429 stops the lookup
instead of retrying without limit. The old app's ranking (`screening.py`) is
not used.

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
                 "close": Decimal("104.50"),
                 "quality": {"passed": True, "detail": {"score": 7, "unknown": 0, "reason": None,
                                                         "cik": "0000320193", "period_end": "2025-09-27",
                                                         "formulas": [...]}},
                 "outcome": "buy"}]}
```

`williams_r_ema` may be None. `quality` is None for an `already_held`
candidate; its `detail` is described in "Quality filter (S09)". `free_slots` and `cash` are before buying.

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
