# Options: short puts and covered calls

The wheel (`docs/AI-DECISIONS.md` "Wheel strategy") is the only competitor
that trades options, and only two kinds: cash-secured puts and covered calls,
both sold to open and bought back to close (PLAN rule 7: "the only short
positions are the wheel's covered options"). There are no long options, no
naked calls, no spreads and no early assignment. Everything here is in
`engine/options.py` (contracts, the quote rule, settlement timing) and
`engine/ledger.py` (fills, collateral, settlement, splits). Prices come from
Alpaca's options market data (`docs/DATA.md` "Options").

## Contracts
An option is named by its OCC symbol: the root, the expiry as `YYMMDD`, `C` or
`P`, and the strike x 1000 in 8 digits. `XYZ270125P00045000` is the XYZ put
with strike 45.000 expiring 2027-01-25.

- `parse_contract(symbol)` returns a `Contract(underlying, expiry, kind,
  strike)` (`kind` is `put` or `call`, `strike` a `Decimal`), or `None` for
  anything else: lower case, a root that is not 1 to 6 letters and digits
  starting with a letter, a bad date, a zero strike, extra characters
  (whitespace included), non-ASCII digits or a non-str. The 6 digits before
  `C`/`P` are always the date, so a root ending in a digit (`XYZ1`) is read
  unambiguously.
- `contract_symbol(underlying, expiry, kind, strike)` is the inverse; it raises
  `ValueError` when the strike is not a positive multiple of 0.001 below
  100,000, or the parts make no OCC symbol.
- **Standard contracts only**: the wheel trades a contract only when its root
  equals the stock symbol. An adjusted contract (`XYZ1...`, after a corporate
  action, with non-standard deliverables) is skipped.
- `MULTIPLIER = 100` shares per contract. `collateral_cents(contract, n)` is
  `strike x 100 x n` dollars in exact cents.

Option orders and positions use the asset class `option`.

## Positions
Short options live in the existing `positions` table (no new table, schema
version 1): `asset_class = 'option'`, the contract symbol, a **negative** whole
`quantity` (contracts short) and a **negative** `cost_basis_cents` (minus the
net premium received). `Ledger.positions()` returns them like any other row;
their `average_cost` (cost basis / quantity) is therefore the premium per
contract, a positive `Decimal` (4 contracts sold for 320.00 show `-4`,
`-320.00` and `80`).

## Order rules
Only a competitor whose season `market` is `options` may trade options; any
other's option order is rejected `options_not_allowed` and changes nothing.
Every option order is checked in this order; a rejection is recorded on the
order and changes no cash, position or journal row:

1. The symbol must parse (`ValueError` otherwise, as for an unknown asset
   class). A `notional` raises `ValueError`: options give a `quantity` of
   contracts.
2. The quantity must be above 0 (`non_positive_amount`) and whole
   (`invalid_quantity`). The runner already refuses both, so a strategy's run
   is `error` before the ledger sees them.
3. A symbol held as another asset class raises `ValueError` (for option buys
   and sells alike).
4. `options_not_allowed`, as above.
5. `market_closed`: options trade in the stock session, 09:30 to the day's
   close, New York.
6. `expired_contract`: the expiry date is before the New York date of now. The
   expiry day itself trades until the close.
7. `missing_quote`: the quote fails `usable_option_quote(quote, symbol)`: an
   option `Quote` for this symbol with a finite `Decimal` bid and ask both
   above 0, the bid at most the ask, and an aware timestamp. A float anywhere
   in the quote raises `TypeError`, a naive timestamp `ValueError`, as for
   every order. The wheel and valuation use the same function, so every path
   refuses the same bad quote.
8. `stale_quote`: the quote is older than the season's
   `stale_quote_seconds.option` (1200 s, `docs/DATA.md`). A season that lists
   an options competitor without that entry fails to load:
   `stale_quote_seconds has no option entry, ... add option = <seconds> under
   [stale_quote_seconds]`.
9. The side's own rule, below.

**Sell to open** (`side = "sell"`) fills at the **bid**, with no slippage (D5).
Gross = bid x 100 x contracts, rounded down to cents. Cash goes up by the gross;
the position's quantity goes down by the contracts and its cost basis down by
the gross. `realized_pnl_cents` is NULL. Selling more of a contract already
short is allowed.
- A put is rejected `insufficient_collateral` unless its collateral is at most
  `cash - reserved` before the fill.
- A call is rejected `insufficient_shares` unless the competitor holds at least
  100 x contracts **uncovered** shares of the underlying: shares held minus 100
  x the contracts of its open short calls on that underlying. A naked call is
  impossible.

**Buy to close** (`side = "buy"`) fills at the **ask**, with no slippage. Gross
= ask x 100 x contracts, rounded up to cents.
- Rejected `insufficient_position` unless the competitor is short at least that
  many contracts of that symbol (there are no long options).
- The cost removed is pro rata, as for stock sells, rounded half up;
  `realized_pnl_cents = -removed cost - gross` (the premium share kept minus
  the price paid).
- Rejected `insufficient_cash` unless `cash - gross` is at least the collateral
  still reserved after the close.

## Reserved collateral and covered shares
`Ledger.reserved_cash(competitor)` (and `Account.reserved_cash()`) is the sum
of `collateral_cents` over the competitor's open short puts, in dollars. It
binds every other path too:
- a stock or crypto **buy** is rejected `insufficient_cash` when its gross is
  above `cash - reserved`;
- a stock **sell** is rejected `insufficient_position` when its quantity is
  above the uncovered shares;
- for competitors with no options both are 0 and nothing changes.

After every fill and settlement `cash >= reserved` and every short call is
covered (tested).

## Settlement
`Ledger.settle_option(competitor, symbol, close)` settles one expired short in
one `BEGIN IMMEDIATE` transaction. `close` is the underlying's **raw** closing
price on the expiry day: a finite `Decimal` or int above 0, never a float or
bool (`TypeError` or `ValueError`, nothing changed). It raises `ValueError`,
changing nothing, before that day's session close or when the expiry day is
not a trading day. Holding no such short returns `None`, so a second call is a
no-op. With `n` contracts and strike `K`:

| Contract and close | Outcome | Option leg | Stock leg |
| --- | --- | --- | --- |
| put, close < K | `assigned` | buy n at 0 | buy 100n shares at exactly K: cash - K x 100n, cost basis + K x 100n, realized NULL |
| call, close > K | `called_away` | buy n at 0 | sell 100n shares at exactly K: cash + K x 100n, realized as for stock sells |
| put, close >= K; call, close <= K | `expired` | buy n at 0 | none |

The option leg is an `orders` row (status `filled`) and a `fills` row with
side `buy`, the contracts, price 0, gross 0 and `realized_pnl_cents` = the
premium in the cost basis; the position is removed. Order keys are
`settle:<competitor>:<symbol>:option` and `settle:<competitor>:<symbol>:stock`.
Journal rows: kind `expire` for the option leg (amount 0) and `assign` or
`call_away` for the stock leg, each with a note giving the outcome, the
contract, the expiry and the close, for example `assigned: XYZ put 45 expired
2027-01-25, close 44.00`. The competitor page shows that note as the trade's
reason. An assignment uses the put's own collateral, so `cash >= reserved`
still holds after it.

**Timing**: an option is due from its expiry day's session close.
`engine.options.settle_due(ledger, market_data, competitor, now)` settles every
due short of a competitor: one `daily_bars(underlyings, "stock", day, day,
adjustment="raw")` call per expiry day, and `settle_option` with the close of
the bar for exactly that day. An underlying with no such bar or an unusable
close stays open and is logged on the `runner` logger; a `MarketDataError`
leaves every option open. Both are retried at the next run. The runner calls
it before every **real** run of the competitor (`docs/RUNNER.md`), so an option
expiring on a Friday settles at the wheel's first run on the next trading day
(09:30 Monday, its first `checks` slot). Dry runs and `scripts/run_strategy.py`
never settle. Until then the expired option is valued by the usual quote or
last good price (about its last session's price), not its settlement value.

The close is the IEX daily bar's (`docs/DATA.md`), which can differ by cents
from the official close; a close within cents of the strike can settle
differently than at a broker. There is no early assignment and no exercise fee.

## Splits
`Ledger.apply_split(symbol, numerator, denominator, quote=None)` also adjusts
every competitor's open short options on `symbol`, in the same transaction as
the shares:

- **A whole forward split** (`numerator % denominator == 0`, k = numerator /
  denominator): each position of n contracts at strike K becomes n x k
  contracts of `contract_symbol(underlying, expiry, kind, K / k)`, the way the
  OCC adjusts standard contracts. The cost basis is unchanged, so reserved
  collateral and coverage are unchanged too (the shares become 100n x k). One
  journal row per contract, kind `split`, amount 0, for example `split 2-for-1:
  XYZ270125P00045000 x4 -> XYZ270125P00022500 x8`. If K / k is not a multiple
  of 0.001 it raises `ValueError` and changes nothing; apply such a split as
  the table below says for a refused split.
- **Any other ratio** (3-for-2, any reverse split) while an option on `symbol`
  is open raises `ValueError` naming the competitor and the contract, and
  changes nothing, shares included. Such splits are rare for $20 to $150 large
  caps. This is a known limit (wheel spec Assumption 8), open for the owner to
  confirm or to ask for deliverable-adjusted contracts. Apply such a split
  as the table below says.
- A split with no option open behaves exactly as before. The `quote`, when
  given, must be a stock quote of `symbol` with a `Decimal` or int price above
  0 (never a float or bool), or the split raises and changes nothing.

**Why the order matters.** Settlement compares the expiry day's raw close with
the contract's strike as the ledger holds it. That is right only when both are
on the same side of the split:
- A refused split that took effect **on or before** the expiry day leaves the
  strike pre-split while the raw close is post-split. `settle_due` (the
  runner's settlement) can then give the wrong outcome. For example, after a
  3-for-2 a close of 32.00 (48.00 pre-split) settles the 45 put `assigned`
  instead of `expired`.
- A split that takes effect **after** the expiry day but is applied before the
  option settles moves the strike while the raw close is still pre-split.
  `apply_split` accepts a whole forward split of an expired but unsettled
  option, so a 2-for-1 turns the 45 put into a 22.50 put and an assigned put
  would settle `expired`.

The ledger cannot undo a settlement. If the runner has already settled an
option on the wrong side of a split, its outcome stands. These commands cannot
correct it; that is left to the owner.

### Applying a split while the wheel holds options
In the table, E is the held option's expiry day, N is the first trading day
after E, and S is the split's effective date (the first session at post-split
prices). The runner settles at the wheel's 09:30 `checks` run on N. That same
run can at once sell a new option on the stock (`sell_put` after a worthless
expiry, `sell_call` after an assignment), and a refused split (below) is then
refused again. So every case that settles by hand does it with the worker
stopped, in the evening of E (after 16:00 New York), before the 09:30 run on
N. A slot the stopped worker misses by 15 minutes or more is recorded `missed`
and never replayed (`docs/RUNNER.md`), so do not wait for the morning.

A split is **adjustable** when it is a whole forward split (k = numerator /
denominator) and the strike / k of every contract held on the stock is a
multiple of 0.001. `apply_split` refuses every other split while an option on
the stock is held: any non-whole ratio, and a whole forward split that would
give a strike such as 50 / 3 = 16.666... In the table, every split that is
not adjustable is **refused**.

| Split | Effective date | What to do |
| --- | --- | --- |
| Any, no option held on the stock | any | Step 4 alone, on S, before 09:30. |
| Adjustable | S on or before E | Step 4 alone, on S, before 09:30. The option is adjusted, and settlement on E is right. |
| Any | S = N | Evening of E: steps 1, 2, 3, 4, 5. The raw close of E is pre-split, as is the strike. |
| Refused | S on or before E | Evening of E: steps 1, 2, 3b, 4, 5. Step 3b settles on pre-split terms; for a refused whole forward split use NUMERATOR = k and DENOMINATOR = 1. Until then the ledger holds the shares unsplit, for every competitor. |
| Any | S after N | Nothing for this option: the runner settles it correctly on N. Do not apply the split before S. Then choose the row again (see below). |

An option is held from its sale until it settles, so an expired option that
has not settled yet is still held. Choose the row again whenever the held
option changes: when S is after N, the run on N, or any later run before S,
can sell a new option on the stock, and a buy-back at half the premium before
E can be followed by a new sale. A new option sold before S has pre-split
terms. Choose its row with its own E and N:
- S on or before its E: the adjustable or the refused row;
- S = its N: the S = N row;
- S after its N: this row again, and the runner settles it correctly.

When no option on the stock is held on S, follow the first row.

If the worker was not stopped and the runner settled an option after a
refused split (non-whole, or whole forward with a strike that does not
divide) that took effect on or before its expiry day, see the paragraph
above: it cannot be corrected with these commands. The same holds when the
runner then sold a new option at post-split prices against unsplit shares. Do
not apply the split a second time to shares that were assigned at a
post-split strike: leave the case to the owner.

The commands use the active season (`SEASON` in `.env`). The examples use XYZ,
the put `XYZ270125P00045000` and a 3-for-2 split.

1. Stop the worker. It prints `stopped worker (pid N)` or `worker is not
   running`.

```bash
venv/bin/python scripts/ops.py stop worker
```

2. Check that it is stopped. The last line must be `worker stopped`.

```bash
venv/bin/python scripts/ops.py status worker
```

3. (S = N only.) Settle the wheel's due options. This uses the same code and
   the same raw daily close as the runner, and places no other order.

```bash
venv/bin/python - <<'EOF'
from datetime import UTC, datetime

import config
from engine.ledger import Ledger
from engine.options import settle_due
from engine.season import load_season, season_paths
from marketdata.calendar import MarketCalendar
from worker import build_market_data


def clock():
    return datetime.now(UTC)


season_file, db = season_paths(config.SEASON)
ledger = Ledger(db, load_season(season_file), MarketCalendar(), clock)
print("settled:", settle_due(ledger, build_market_data(clock), "wheel", clock()))
print("open options:", [p["symbol"] for p in ledger.positions("wheel") if p["asset_class"] == "option"])
ledger.close()
EOF
```

   It prints the outcome of each option settled, for example `settled:
   {'XYZ270125P00045000': 'assigned'}`, then `open options: [...]`. The
   option must be in the first line with `assigned`, `called_away` or
   `expired`, and absent from the second.
   - `settled: {}` with the option still open means no usable raw close for
     the expiry day yet: a `no settlement close` or `no usable ... close`
     warning is printed. Wait a few minutes after the close and run this step
     again.
   - Before the expiry day's 16:00 close nothing is due: `settled: {}` with no
     warning. Wait for the close.

3b. (A refused split effective on or before E only.) Settle each of the
   wheel's options on the stock that expired on E, one at a time, on
   pre-split terms. The command reads the raw close of E and converts it to
   pre-split terms (close x numerator / denominator: 32.00 x 3 / 2 = 48.00).
   Then it settles with `Ledger.settle_option`. Change the contract and the
   ratio; for a refused whole forward split of k-for-1, NUMERATOR is k and
   DENOMINATOR is 1.

```bash
venv/bin/python - <<'EOF'
from datetime import UTC, datetime
from decimal import Decimal

import config
from engine.ledger import Ledger
from engine.options import parse_contract
from engine.season import load_season, season_paths
from marketdata.calendar import MarketCalendar
from worker import build_market_data

CONTRACT, NUMERATOR, DENOMINATOR = "XYZ270125P00045000", 3, 2


def clock():
    return datetime.now(UTC)


contract = parse_contract(CONTRACT)
bars = build_market_data(clock).daily_bars([contract.underlying], "stock", contract.expiry, contract.expiry,
                                           adjustment="raw")
close = next(b.close for b in bars[contract.underlying] if b.day == contract.expiry)
pre_split = close * NUMERATOR / DENOMINATOR
print("raw close:", close, "pre-split:", pre_split)
season_file, db = season_paths(config.SEASON)
ledger = Ledger(db, load_season(season_file), MarketCalendar(), clock)
print("settled:", ledger.settle_option("wheel", CONTRACT, pre_split))
ledger.close()
EOF
```

   It prints the raw and pre-split closes, then `settled: assigned`,
   `called_away` or `expired`, compared with the pre-split strike. The command
   stops with an error and changes nothing in two cases:
   - before 16:00 on E, a `ValueError` from `settle_option`;
   - with no raw bar for E yet, a `KeyError` or `StopIteration`.

   Run it again later. `settled: None` means the option is no longer open:
   it was already settled. Check how in the journal: if the runner settled it,
   see the paragraph above.
4. Apply the split. The quote is the stock's price **after** the split. It pays
   cash in lieu of a fraction of a share; a whole forward split with no
   fraction may pass `None` instead. Change the symbol, ratio and price.

```bash
venv/bin/python - <<'EOF'
from datetime import UTC, datetime
from decimal import Decimal

import config
from engine.ledger import Ledger
from engine.season import load_season, season_paths
from marketdata.base import Quote
from marketdata.calendar import MarketCalendar


def clock():
    return datetime.now(UTC)


season_file, db = season_paths(config.SEASON)
ledger = Ledger(db, load_season(season_file), MarketCalendar(), clock)
ledger.apply_split("XYZ", 3, 2, Quote("XYZ", "stock", Decimal("32.00"), None, None, clock(), "manual"))
print("positions:", [(p["symbol"], str(p["quantity"])) for p in ledger.positions("wheel")])
ledger.close()
EOF
```

   It prints the wheel's positions with the split shares. A `ValueError`
   naming a contract means an option on the stock is still open: no change was
   made. Settle it (step 3 or 3b, as the table says) and run this step again.
5. Start the worker. It prints `started worker (pid N), log ...`.

```bash
venv/bin/python scripts/ops.py start worker
```

Fewer than 100 shares in a call-phase cycle come only from a reverse split
applied after settlement, for example 1-for-2 of 100 shares leaves 50. The
wheel sells such leftover shares (`sell_leftover`) and ends the cycle.

## Valuation
Short options are valued at the bid/ask midpoint by the snapshot rules of
`docs/METRICS.md` ("Prices"): value in cents = quantity x midpoint x 100 x 100,
rounded half up, negative for a short. A missing price carries the last good
midpoint over; with no price ever, each holder's short is valued at its own
cost basis. Metrics count option buys to close and settlement option legs as
closed trades (`docs/METRICS.md` "Measures").

## Worked example: one full cycle
Starting cash $100,000.00, one slot $20,000.00. These are the numbers of
`tests/test_wheel.py::test_full_cycle_put_assignment_call_called_away`.

1. **Open** (Monday 2027-01-11 09:40). XYZ trades at $50.00, so the target
   strike is 50.00 x 0.90 = 45.00. The 45 put expiring 2027-01-25 (14 days)
   bids 0.80 and asks 0.90. Contracts = floor(20,000 / (45 x 100)) = 4.
   - Premium: 4 x 0.80 x 100 = **+$320.00**. Cash $100,320.00.
   - Reserved: 4 x 45 x 100 = $18,000.00.
   - Position: `XYZ270125P00045000`, quantity -4, cost basis -$320.00.
2. **Assigned** (XYZ closes at 44.00 on 2027-01-25; settled at 09:30 on
   2027-01-26). 400 shares are bought at 45.00.
   - Cash: 100,320.00 - 400 x 45.00 = **$82,320.00**. Reserved $0.
   - Position: 400 XYZ, cost basis $18,000.00 (average cost 45.00).
   - The put's settlement leg realizes **+$320.00**.
3. **Covered call** (a later check that day). Target 45.00 x 1.10 = 49.50; the
   49 and 50 calls expiring 2027-02-09 are equally near, so the higher strike,
   50, is chosen. It bids 0.60: 4 x 0.60 x 100 = +$240.00. Cash **$82,560.00**.
4. **Called away** (XYZ closes at 51.00 on 2027-02-09; settled 2027-02-10
   09:30). 400 shares are sold at 50.00.
   - Cash: 82,560.00 + 400 x 50.00 = **$102,560.00**. No position left.
   - The stock sale realizes 20,000.00 - 18,000.00 = **+$2,000.00**; the
     call's settlement leg **+$240.00**.
5. The cycle has no shares and no option: it leaves the state, and its slot is
   free for the next `open` run.

Total: +$2,560.00 = $320.00 + $240.00 of premium + $2,000.00 on the shares.

Two other paths, from the same open put:
- **Early 50% close**: at an ask of 0.40, 4 x 0.40 x 100 = $160.00 is 50% of
  the $320.00 premium, so the wheel buys it back: cash $100,160.00, realized
  +$160.00, reserved $0. The next check sells a new put. At 0.41 ($164.00) it
  waits.
- **Worthless expiry**: a close of exactly 45.00 is not below the strike: the
  put expires, cash stays $100,320.00, realized +$320.00, reserved $0, and a
  new put is sold.
