# AI decisions

How an AI strategy's model reply becomes orders, and the AI crypto, AI stock,
trailing stop, congress mirror and wheel strategies. The checks live in `engine/decisions.py` (no Flask imports, not
crypto-specific, so both strategies use them). Runner details are in `docs/RUNNER.md`.

## Reply format
The prompt asks for one JSON object:

```json
{"trades": [
  {"symbol": "BTC/USD", "action": "buy", "usd": "1000.00", "reason": "..."},
  {"symbol": "ETH/USD", "action": "sell", "quantity": "0.5", "reason": "..."}
], "commentary": "..."}
```

- `trades` is a list; it may be empty (hold). `commentary` is optional.
- A buy gives `usd`, the dollars to spend. A sell gives `quantity`, the units to
  sell.
- Any other field (`price`, `limit`, `stop`, ...) is ignored: the engine sets
  every price (fairness rule 1).

The `validate` callback given to `complete_json` (`decisions.validate_reply`)
checks only the shape: an object whose `trades` is a list. Anything else is an
invalid reply: `complete_json` retries once, then raises `InvalidReplyError` and
the run is `error` with nothing submitted. One bad item never fails the reply.

## Validation
`decisions.decide(trades, asset_class=, symbols=, cash=, positions=, quotes=,
slippage_bps=, max_position=, min_cash=)` checks each item in this order. The
first failure is the item's rejection reason; the item makes no order and is
recorded with `RunContext.reject` in `run_rejections`.

| # | Check | Reason |
| --- | --- | --- |
| 1 | the item is a JSON object | `invalid_item` |
| 2 | `action`, after `strip().lower()`, is exactly `buy` or `sell` | `invalid_action` |
| 3 | `symbol` is a str and, after `strip().upper()`, one of the allowed symbols (no other normalisation: `BTC` is not `BTC/USD`) | `unknown_symbol` |
| 4 | a buy has `usd`, a sell has `quantity`: an int or `Decimal` (not bool) or a str that parses as a `Decimal`, finite and > 0. `usd` is rounded down to cents, `quantity` down to the asset's step (`0.00000001` for crypto, whole units for stock); 0 after rounding is refused | `invalid_amount` |
| 5 | the symbol has a usable quote (below) | `missing_quote` |
| 6 | a sell is not more than is held of that symbol in this asset class, counting earlier accepted sells of it in this reply (a holding of the same symbol in another asset class counts as none) | `insufficient_position` |
| 7 | after a buy, the symbol's value (held quantity x quote price, plus earlier accepted buys of it in this reply, plus this `usd`) is at most the largest position fraction x portfolio value | `position_limit` |
| 8 | after a buy, cash (account cash + estimated proceeds of all accepted sells - earlier accepted buys - this `usd`) is at least the minimum cash fraction x portfolio value | `cash_floor` |

- Portfolio value = cash + each holding of that asset class at quantity x quote
  price; a holding without a usable quote counts at its cost basis. It is the
  value before this decision's trades.
- A sell's estimated proceeds are quantity x quote price x (1 - slippage),
  rounded down to cents. All sells of the reply count, wherever they appear.
- Every limit compares exact `Decimal`s; no float anywhere. Items are accepted
  whole or rejected, never clipped to a limit.
- Exactly at a limit is allowed: a buy to exactly 40%, or leaving exactly 2%
  cash, is accepted.

**Sell before buy**: the orders are every accepted sell, in reply order, then
every accepted buy, in reply order. The runner submits them in that order, so
`run_orders` seq 0.. are the sells. Buys are notional orders (`usd`), sells are
quantity orders. If a sell is then rejected at submit (for example
`stale_quote`), a buy already approved can leave cash slightly under the floor;
never below zero (the ledger refuses).

## The quote rule
`decisions.usable_price(quotes, symbol, asset_class)` is the one check, used by
the prompt, the decision validation and the stop check. A quote is usable only
if it is a `Quote` whose `symbol` is the requested symbol, whose `asset_class`
is the strategy's, whose `price` is a finite `Decimal` > 0 and whose
`timestamp` is timezone-aware. An unusable quote counts as missing on every
path: "no data" in the prompt, `missing_quote` for a trade, no stop sell.
Staleness is not checked here: the ledger rejects stale quotes at submit
(`stale_quote`, recorded in `run_orders`).

## Shared prompt helpers
`strategies/prompt_text.py` holds what both AI strategies use to build their
prompts: `fill` (replaces each `{{name}}`; an unknown name raises), `number`
(exact text of a `Decimal` or int; a float raises), `usd` (dollars rounded
half-up to cents), `unit_usd` (to 4 decimal places, for average costs and stop
prices), `percent` and `new_york_time` (weekday, date and time in New York).

## AI crypto strategy
`strategies/ai_crypto/` (`AICrypto(competitor_id, slot)`), registered in
`strategies/__init__.py`:

| Competitor | Model slot (`config/models.toml`) |
| --- | --- |
| `ai-claude-crypto` | `claude` |
| `ai-openai-crypto` | `openai` |
| `ai-nemotron-crypto` | `nemotron` |

The three differ only in id and slot, so they get the same prompt, data and
schedule (fairness rule 3). A slot never falls back to another company's model.

- **Symbols**: `config/universe/crypto.txt` (via `load_universe("crypto")`), in
  file order. Asset class `crypto`; fractional units (8 decimal places).
- **Schedules**: `decide`, `every_day("decide", 240)`: 00:00, 04:00, 08:00,
  12:00, 16:00 and 20:00 New York, every calendar day, weekends and market
  holidays included. `stops`, `every_day("stops", 30)`. The first slots of the
  2027 season are 2027-01-04 09:30 (`stops`) and 12:00 (`decide`) New York.
- **Limits** (constants at the top of `strategies/ai_crypto/__init__.py`, used
  by both the prompt and the validation): largest position 40%
  (`LARGEST_POSITION`), minimum cash 2% (`MIN_CASH`), stop 15% below average
  cost (`STOP`). Slippage is `context.account.slippage_bps("crypto")`: the
  `slippage_bps.crypto` of the season the runner and ledger were given (25 in
  `config/season.toml`), so the prompt and the cash check use what fills use.
- **`decide` run**: reads cash, positions, the quotes of every symbol (one
  `latest_quotes` call) and daily bars from 14 days before to the decision date
  (UTC dates, one `daily_bars` call); fills the prompt; calls
  `context.llm.complete_json(slot, system, prompt, validate_reply,
  competitor_id=..., run_id=...)`; records the rejections and returns the
  orders. With no LLM client (`context.llm` is `None`), or on any `LLMError` or
  `MarketDataError`, the run is `error` and nothing is submitted. The prompt and
  raw reply are stored with the run in `llm_calls`.
- **`stops` run**: no model call. Each crypto holding with a usable quote whose
  price is at or below average cost x (1 - 0.15) is sold whole. A holding
  without a usable quote is left alone and checked again 30 minutes later. No
  stop state is stored: the stop is recomputed from the ledger's average cost
  each check. The model cannot change it.
- **Prompt files**: `strategies/ai_crypto/system.txt` and `prompt.txt`, with
  `{{name}}` placeholders. The prompt holds the decision time (`slot_at` in New
  York time; the clock for a manual run), starting cash, cash, portfolio value,
  each holding (quantity, average cost, price or "no data", value, percent of
  portfolio value, stop price), every symbol's current price or "no data", the
  daily bars (oldest first), the rules with the numbers above, and the reply
  format. It never says the model must trade, and holds no competitor id, slot
  or model name. Numbers are written from `Decimal`/int exactly, in a fixed
  order, so identical inputs give a byte-identical prompt.
- The strategy never places an order or touches the database itself; the
  runner and ledger do. Manual runs (`scripts/run_strategy.py ... --dry-run`)
  are dry runs that still call the model.

**DST note**: with `every_day("stops", 30)` and the schedule rule that a
repeated wall time runs once, on the fall-back night (2027-11-07) the second
01:00 and 01:30 stop checks do not happen, so there are 90 real minutes between
two checks. Spring forward (2027-03-14) loses no real time. The 4-hour
decisions keep all six slots on both days. Adding the two checks would need a
UTC-interval schedule kind (a separate story).

**Crypto prices**: a crypto quote is the midpoint of Alpaca's latest bid and
ask, stamped with the time of that bid/ask quote, not the last trade, which is
often minutes old on `crypto-us` (`docs/DATA.md`). The prompt, the decision
checks, the fills (with the season's slippage) and the stop check all read
this one `latest_quotes` price. A symbol whose bid or ask is missing, not
positive or crossed has no quote. The 300-second `stale_quote_seconds` still
applies; an order or stop sell that meets an old bid/ask is rejected
`stale_quote` and recorded, and a stop is retried 30 minutes later.

## AI stock strategy
`strategies/ai_stocks/` (`AIStocks(competitor_id, slot)`), registered in
`strategies/__init__.py`:

| Competitor | Model slot (`config/models.toml`) |
| --- | --- |
| `ai-claude-stocks` | `claude` |
| `ai-openai-stocks` | `openai` |
| `ai-nemotron-stocks` | `nemotron` |

The three differ only in id and slot, so they get the same prompt, data and
schedule (fairness rule 3). A slot never falls back to another company's model.

- **Universe**: `config/universe/small_mid.txt` (via `load_universe("small_mid")`,
  1,946 US small and mid caps), in file order, loaded once when the strategy is
  built. Asset class `stock`; whole shares only.
- **Schedules**: `decide`, `market_days("decide", time(9, 45))`: once each
  trading day at 09:45 New York, early-close days included (09:45 is before the
  13:00 close). `stops`, `market_interval("stops", 30)`: 09:30, 10:00, ...,
  15:30 on a full day (13 checks), 09:30 ... 12:30 on an early-close day (7).
  Neither runs on weekends or market holidays. The first `decide` slot of the
  2027 season is 2027-01-04 09:45 New York.
- **Limits** (constants at the top of `strategies/ai_stocks/__init__.py`, used
  by both the prompt and the validation): largest position 20%
  (`LARGEST_POSITION`), minimum cash 2% (`MIN_CASH`), stop 15% below average
  cost (`STOP`), decision time 09:45 (`DECIDE_AT`), stop interval 30 minutes
  (`STOP_MINUTES`). Season values come only from the runner's account view:
  slippage `context.account.slippage_bps("stock")` (5 in `config/season.toml`)
  and the stale-quote limit `context.account.stale_quote_seconds("stock")` (300),
  so the prompt and the checks use what the ledger fills with. Nothing under
  `strategies/` reads a season file.
- **Buyable symbols** (the fresh-quote rule): stock quotes are the latest IEX
  trade, which lags for thinly traded names, and the ledger rejects an order on
  a quote older than `stale_quote_seconds`. So a `decide` run lists, and lets the
  model buy, only universe symbols whose quote is usable (the quote rule above)
  and not stale at `context.clock()` by the ledger's own rule (older than the
  limit is stale; exactly at it is fresh). The rule is
  `decisions.fresh_symbols(quotes, symbols, asset_class, now, stale_seconds)`,
  shared with the trailing stop strategy. The quotes given to the checks and
  the portfolio value are every held stock's quote (fresh or not) plus the
  buyable symbols' quotes: a buy of any other universe symbol is
  `missing_quote`, and a holding is valued at its latest usable price even when
  stale (at cost basis with no usable quote). A sell or stop sell on a stale
  holding is still rejected `stale_quote` by the ledger and recorded.
- **`decide` run**: reads cash, positions and the quotes of every universe
  symbol plus every held stock symbol (one `latest_quotes` call). If it holds
  any stock, it reads daily bars for the held symbols only (one `daily_bars`
  call) from 120 days before to the day before the decision's New York date, so
  only completed sessions count; a bar dated on or after the decision date is
  ignored. It fills the prompt; calls `context.llm.complete_json(slot, system,
  prompt, validate_reply, competitor_id=..., run_id=...)`; checks the trades with
  `decisions.decide` (20%, 2%, the season's slippage); records the rejections;
  sets state `prompt_version`; and returns the orders, sells first. With no LLM
  client, or on any `LLMError` or `MarketDataError`, the run is `error` and
  nothing is submitted. The prompt and raw reply are stored with the run in
  `llm_calls`.
- **`stops` run**: no model call. Each stock holding (`asset_class == "stock"`
  only) with a usable quote whose price is at or below average cost x (1 - 0.15)
  is sold whole. A holding without a usable quote is left alone and checked at
  the next 30-minute slot; a stop sell refused at submit (for example
  `stale_quote`) is recorded in `run_orders` and checked again at the next slot.
  No stop state is stored: the stop is recomputed from the ledger's average cost
  each check, so the model cannot change it. After an add to a holding the stop
  moves to 15% below the new average cost. With no stock holding it makes no
  market data call.
- **Technical analysis** (`strategies/ai_stocks/technical.py`, `analyze(closes)`,
  ported from the old app; pure, `Decimal` only): from a holding's daily closes,
  oldest first. With fewer than 50 closes there is no analysis (the prompt says
  "not enough data (N daily closes)"). Otherwise SMA20 and SMA50 are the means
  of the last 20 and 50 closes, and the percentile rank is (L + (E + 1) / 2) / 21
  over the last 21 closes, L being how many are below the last close and E how
  many equal it (the last close included), as pandas' average-rank
  `rolling(21).rank(pct=True)`. The signal is the first match of: `SELL` if the
  rank is above 0.9; `SELL` if SMA20 < SMA50; `HOLD` if SMA20 > SMA50 and the
  rank is below 0.75; else `NEUTRAL`. Comparisons are exact; the prompt shows
  the SMAs rounded half-up to cents and the rank to 2 decimal places. The prompt
  gives it as information for the model's own judgement, never as a mandate.
- **Prompt files**: `strategies/ai_stocks/system.txt` and `prompt.txt`, with
  `{{name}}` placeholders. The prompt holds the decision time (`slot_at` in New
  York time with weekday and date; the clock for a manual run), starting cash,
  cash, portfolio value, each stock holding in ledger order (shares, average
  cost, price or "no data", value, gain or loss in dollars and percent against
  cost basis, percent of portfolio value, stop price, and its technical analysis
  line), one price line per buyable symbol in universe order and a line counting
  the universe symbols with no recent price, the rules with the numbers above
  (universe only, long only, no margin or shorting, whole shares, 20%, 2%, the
  slippage in bps, the engine sets every price and ignores any sent, the 15% stop
  every 30 minutes in market hours, sells before buys, rejected whole, trim,
  holding cash and an empty `trades` list are valid, the next decision at 09:45
  on the next market day) and the reply format above, with `"usd"` for a buy
  and `"quantity"` in whole shares for a sell. It never says the model must
  trade or buy, holds no "assume" date, and holds no competitor id, slot or model
  name. Numbers are written from `Decimal`/int exactly, in a fixed order, so
  identical inputs give a byte-identical prompt.
- **Prompt version**: `AIStocks.prompt_version` is the first 12 hex characters
  of the SHA-256 of the `system.txt` bytes, a zero byte, then the `prompt.txt`
  bytes, computed when the strategy is built. Each `decide` run sets the state
  key `prompt_version` to it (in `strategy_state`, saved in real runs only, as
  all state). It is the same for the three competitors and changes whenever
  either file changes. The competitor page (S06) shows it; until that page is
  built it is in `strategy_state`.
- The strategy never places an order or touches the database itself; the
  runner and ledger do. Manual runs (`scripts/run_strategy.py ... --dry-run`)
  are dry runs that still call the model.

## Trailing stop strategy
`strategies/trailing_stop/` (`TrailingStop`), registered in
`strategies/__init__.py` as `trailing-stop` (PLAN section 4, "Trailing stop").
The model only picks a symbol; fixed rules decide every add and exit.

- **Competitor and slot**: `trailing-stop`, model slot `picker`
  (`config/models.toml`, Claude, D7). The slot has no backup, so an invalid
  reply means exactly two attempts.
- **Universe and eligibility**: `config/universe/sp500.txt` then
  `config/universe/small_mid.txt`, in file order, duplicates removed. A symbol
  is eligible when its quote is usable (the quote rule above) and fresh by the
  ledger's rule (`decisions.fresh_symbols`, as the AI stock strategy's buyable
  symbols), and no stock of that symbol is held. The small and mid cap list is
  mostly small caps; the prompt asks for a liquid mid or large cap, but the
  model may still pick a small cap from it.
- **Schedules**: `pick`, `weekly("pick", time(9, 35))`: the first trading day
  of each ISO week at 09:35 New York (Monday, or Tuesday 2027-01-19 after the
  MLK holiday). `checks`, `market_interval("checks", 5)`: 09:30, 09:35, ...,
  15:55 on a full day (78), up to 12:55 on a 13:00 early-close day. Neither runs
  on weekends or market holidays.
- **Sizes** (constants at the top of `strategies/trailing_stop/__init__.py`):
  the first buy is 20% of `account.starting_cash()` (`INITIAL`), the adds 5%
  (`ADD_15`) and 8% (`ADD_20`), each rounded down to cents: $20,000, $5,000 and
  $8,000 with $100,000. At most 3 stock positions (`MAX_POSITIONS`). Asset class
  `stock`, whole shares. Season values come only from the account view:
  `starting_cash()`, `slippage_bps("stock")` and `stale_quote_seconds("stock")`.
- **Rules** (`strategies/trailing_stop/rules.py`, pure, `Decimal` only):
  `check(ladder, price, *, add_15, add_20)` takes a
  `Ladder(entry_price, added_15, added_20, trailing, high)` and returns a
  `Step(action, reason, notional, ladder)`. Thresholds are relative to the first
  entry price `e`; "at or below" includes equality; exactly one rule applies
  per call, the first that matches:

  | # | Condition | Action | Reason |
  | --- | --- | --- | --- |
  | 1 | price <= e x 0.75 (trailing or not) | `sell_all` | `hard_exit` |
  | 2 | trailing: high' = max(high, price); price <= high' x 0.95 | `sell_all` | `trailing_stop` |
  | 2 | trailing, otherwise (the ladder keeps high') | `hold` | `trailing` |
  | 3 | price <= e x 0.80 and the -20% add not done | `add` of `add_20` | `add_20` |
  | 4 | price <= e x 0.85 and the -15% add not done | `add` of `add_15` | `add_15` |
  | 5 | price <= e x 0.90 and no add done | `sell_all` | `stop_loss` |
  | 6 | price >= e x 1.10 (the ladder starts trailing with high = price; no order) | `hold` | `trail_start` |
  | 7 | otherwise | `hold` | `hold` |

  While trailing only the -25% exit and the trail apply: no add and no -10%
  stop. `notional` is set only for an add. The returned ladder differs from the
  input only in `trailing` and `high`; `check` never marks an add done.
  `entry_price`, `price`, `add_15`, `add_20` and (when trailing) `high` must be
  `Decimal` or int (not bool), finite and > 0: another type raises `TypeError`,
  a non-finite or non-positive value `ValueError`, and trailing with no `high`
  `ValueError`.
- **Gaps**: one rule per check. A price that gaps past -20% gets the -20% add
  now and, if still at or below -15% at the next check (5 minutes later), the
  -15% add then. A gap to -25% or below sells all, with no add. With an add
  done, -10% no longer sells.
- **Shared with the congress mirror**: `check` is used unchanged with the
  congress add sizes, and the module functions `reconcile(context)` and
  `ladder_checks(context, ladders, mine, add_15, add_20, closing=())` (the
  reconciliation and the checks loop below) are called by both strategies
  ("Congress mirror strategy").
- **`pick` run**: reconciles (below); with 3 or more stock positions returns no
  order with no model or market data call; with cash below the initial size
  returns no order with no model call; reads one `latest_quotes` call for the
  whole universe; with no eligible symbol returns no order with no model call;
  otherwise fills the prompt and calls `context.llm.complete_json("picker",
  system, prompt, validate, competitor_id=..., run_id=...)` and returns one
  notional buy of the initial size, with a pending `entry` for it.
- **Reply format**: `{"symbol": "XXXX", "reason": "one sentence"}`. `validate`
  accepts only a JSON object whose `symbol` is a str that, after
  `strip().upper()`, is an eligible symbol; other fields (a price included) are
  ignored. It refuses anything else, so `complete_json` asks once more with the
  same prompt. Each refused reply is recorded with `RunContext.reject` (seq 0,
  1 in the order seen; the item is the reply) with the first matching reason:

  | Reason | Reply |
  | --- | --- |
  | `invalid_pick` | not an object, or `symbol` missing or not a str |
  | `unknown_symbol` | not in either list |
  | `already_held` | a held stock |
  | `no_data` | in a list, but with no fresh usable quote |

  There is no regex or free-text extraction: a reply that is not JSON (`I pick
  AAPL`) is invalid and never read as a ticker; it is not seen by `validate`, so
  it records no rejection. **Skip the week**: when both attempts are refused
  (`InvalidReplyError`) the run is `ok` with no order and the rejections
  recorded; missed picks are never replayed. A refused first reply followed by a
  valid one is recorded at seq 0 and the pick goes ahead. With no LLM client, or
  on any other `LLMError` or a `MarketDataError`, the run is `error` and nothing
  is submitted.
- **Prompt files**: `strategies/trailing_stop/system.txt` and `prompt.txt`,
  filled with `prompt_text.fill`. The prompt holds the decision time (`slot_at`
  in New York; the clock for a manual run), the held symbols to avoid (or
  "none"), the rules (one liquid mid or large cap, not held, from the listed
  symbols only; moderate swing; long only; the engine sets the price), the buy
  size and the ladder and trailing rules with their numbers, the eligible
  symbols as one comma-separated list in universe order, and the reply format.
  It holds no competitor id, slot or model name; identical inputs give
  byte-identical text.
- **State** (`context.state`): `ladders` is `{symbol: {"entry_price",
  "added_15", "added_20", "trailing", "high"}}`; `pending` is a list of
  `{"order_key", "symbol", "kind"}` with kind `entry`, `add_15` or `add_20`,
  using the runner's order key (`docs/RUNNER.md`). Only stock holdings count.
- **Reconciliation** (first, in every `pick` and `checks` run): each pending
  item is applied only when the order with its key is `filled` and is a stock
  buy of the same symbol. An `entry` creates the ladder with the entry price =
  that order's ledger fill price (slippage included); an add sets its flag. A
  rejected or missing order (not submitted, or the run errored), or one for
  another symbol or side, is dropped and changes nothing, so a rejected add is
  not done and is tried again at a later check. Then `pending` is cleared,
  ladders of symbols no longer held are dropped, and a held stock with no ladder
  is **adopted**: entry price = its ledger average cost, no adds, not trailing.
- **`checks` run**: reconciles; with no stock held returns no order with no
  market data call; otherwise reads one `latest_quotes` call for the held
  stocks and goes through them in symbol order. A holding with no usable fresh
  quote is left alone (its ladder, `high` included, is unchanged). Otherwise
  `rules.check` runs with the dollar add sizes and the ladder's `trailing` and
  `high` are saved. `sell_all` sells the whole held quantity. An `add` is placed
  as a notional buy with a pending add only when the cash left after earlier
  buys in this run (sell proceeds not counted) covers it and floor(notional /
  (price x (1 + slippage))) is at least 1 share. An **unaffordable or zero-share
  add** is not placed and not marked done: the position holds at that check and
  the rule is evaluated again at the next one. Sells come first, then buys; each
  pending key uses the order's final index in that list.
- **`checks` report**: a `checks` run that returns at least one order stores
  `{"kind": "checks", "orders": [{"seq": 0, "symbol": "AAPL", "reason":
  "stop_loss"}, ...]}` with `RunContext.report`: one entry per returned order,
  `seq` its final index (the same index the pending keys use) and `reason` the
  `rules.Step.reason` that made it (`hard_exit`, `trailing_stop`, `stop_loss`,
  `add_20` or `add_15`). A run with no order stores no report. Dry runs store
  it too. The competitor page shows it as the trade's reason
  (`docs/LEADERBOARD.md`); fills from before this report show `—`.
- The strategy never places an order or touches the database itself; the
  runner and ledger do. Manual runs (`scripts/run_strategy.py trailing-stop
  --dry-run ...`) are dry runs: a dry `pick` still calls the model, and no
  state is saved.

## Congress mirror strategy
`strategies/congress/` (`CongressMirror`), registered in
`strategies/__init__.py` as `congress` (PLAN section 4, "Congress mirror"). The
model only chooses which House member to follow; fixed rules decide every buy,
add and exit. Data comes from `marketdata/congress/` (`docs/CONGRESS-DATA.md`).

- **Competitor and slot**: `congress`, model slot `picker` (`config/models.toml`,
  Claude, D7), no backup: an invalid reply means exactly two attempts.
  `CongressMirror(source=None, store=None)`: `source` is a `DisclosureSource`
  (default `HouseClerkSource()`), `store` a `CongressStore` (default
  `data/congress.db`). Constructing it makes no request and creates no file;
  tests inject a fake source and a temporary store.
- **Schedules**, in this order: `pick`, `monthly("pick", time(9, 30))`: the
  first trading day of each month at 09:30 New York; `mirror`,
  `market_days("mirror", time(9, 35))`: every trading day at 09:35; `checks`,
  `market_interval("checks", 5)`: 09:30 to 15:55 every 5 minutes (as the
  trailing stop). On the first trading day of a month the worker runs pick
  09:30, checks 09:30, mirror 09:35, then checks 09:35 (time order, then
  schedule order).
- **Sizes** (constants at the top of `strategies/congress/__init__.py`): the
  buy is 6% of `account.starting_cash()` (`INITIAL`), the adds 25% (`ADD_15`)
  and 40% (`ADD_20`) of that buy, each rounded down to cents: $6,000, $1,500
  and $2,400 with $100,000. At most 10 stock positions (`MAX_POSITIONS`). Asset
  class `stock`, whole shares. Season values come only from the account view:
  `starting_cash()`, `slippage_bps("stock")` and `stale_quote_seconds("stock")`.
- **Member**: `(source, state_district, last_name)` from the `filings` table.
  Two filings with that key are the same member whatever their first name or
  suffix spelling; the display name is the first name, last name and suffix of
  the member's newest filing.
- **Candidates** for a pick at New York date D and clock time now: members
  with at least one `parsed` filing whose `filing_date` is in
  `[D - 60 days, D]` and whose `first_seen_at <= now`. Activity is the number
  of transactions in those parsed filings with `asset_type` `ST` or `EF` and a
  ticker; members with 0 (paper-only filers, members with no stock rows) are
  not candidates. Ranked by activity, then parsed filing count (both
  descending), then the newest `filing_date` of any of the member's filings in
  the window (descending), then `state_district`, then `last_name`; the top 10
  (`CANDIDATES`) get ids `P1`..`P10` in rank order.
- **Pick** (in the `pick` run, and in the mirror catch-up below): one
  `import_disclosures(source, store, clock())`, then the candidates. With none,
  no model call and the followed member stays. Otherwise
  `context.llm.complete_json("picker", system, prompt, validate,
  competitor_id=..., run_id=...)`.
- **Prompt files**: `strategies/congress/system.txt` and `prompt.txt`, filled
  with `prompt_text.fill`. The prompt holds the decision time (`slot_at` in New
  York; the clock for a manual run), the followed member's name and district
  (or "none"), the window dates, the mirror rules with their numbers (the buy
  in dollars, 10 positions, "a disclosed sell closes our position",
  disclosures are usually 2 to 7 weeks old, long only, the engine sets the
  price, the ladder thresholds from `rules` and the add dollars, changing
  member keeps positions), and for each candidate its id, name, district,
  parsed and paper filing counts in the window, purchase and sale counts of its
  stock rows (a partial sale counts as a sale), newest filing date and its 15
  newest mirrorable trades (traded date, ticker, `purchase` or `sale`, amount
  range such as `$1,001-$15,000` or `over $1,000,000`), then the reply format.
  It holds no competitor id, slot or model name (the word "congress" does not
  appear); identical inputs give byte-identical text
  (`tests/fixtures/congress/pick_prompt.txt`).
- **Reply format**: `{"member": "P3", "reason": "one sentence"}`. `validate`
  accepts only a JSON object whose `member` is a str that, after
  `strip().upper()`, is a listed id; other fields are ignored. Each refused
  reply is recorded with `RunContext.reject` (seq 0, then 1):

  | Reason | Reply |
  | --- | --- |
  | `invalid_pick` | not an object, or `member` missing or not a str |
  | `unknown_member` | a str that is not a listed id |

  Both refused (`InvalidReplyError`): the member is unchanged. A valid reply
  saves the followed member (key, display name and the model's `reason` when it
  is a str, else null) and `pick_month`, the New York `YYYY-MM` of the
  decision time.
- **`pick` run**: always attempts a pick and stores a report
  `{"kind": "pick", "decision_time", "import", "candidates": [{"id", "member":
  {"source", "state_district", "last_name"}, "name", "activity"}], "outcome",
  "previous", "member"}` with outcome `picked`, `unchanged` (the followed
  member chosen again), `refused` or `no_candidates`. `import` is the
  `ImportSummary` (`new_filings` by status, `new_transactions`, `conflicts`,
  `fetched`, `errors`, `blocked`). With no LLM client or any other `LLMError`
  the run is `error` and nothing is saved.
- **Catch-up pick**: a `mirror` run whose `pick_month` is not the current New
  York month first attempts a pick the same way. There a missing LLM client
  (`NoLLMClient`) or any `LLMError` is caught: the mirror report's `pick` gets
  outcome `error` and the exception type name (never its text), and the mirror
  goes on with the current member. `pick_month` is set only by a valid reply,
  so a missed, failed or refused monthly pick is tried again by every
  following mirror run of the month, and the first month gets a member on the
  first mirror run. A store error in the pick makes the run `error`.
- **Changing member** keeps every position, ladder, pending order and the
  closing list. Only the new member's disclosures are mirrored from then on;
  the old member's later sells close nothing, and the ladder keeps managing
  every position.
- **`mirror` run**: reconciles (as the trailing stop, same state keys); drops
  closing-list symbols no longer held; runs the catch-up pick if needed. With
  no followed member it returns no order, imports nothing, processes no filing
  and reports outcome `no_member`. Otherwise it runs one
  `import_disclosures(...)` with `clock()` and processes filings.
- **Which filings**: state `processed` is the set of `(source, doc_id)` already
  considered (any status, any member). A run considers every stored filing not
  in it with `first_seen_at <= now`; of these, the followed member's filings
  with `filing_date` in `[D - 45 days, D]` (D the New York date of the run) are
  acted on, in (filing date, doc id) order; every considered filing is then
  added to `processed` when the run's state is saved. So the season's first run
  acts on exactly the previous 45 days, and later runs only on filings first
  seen since. A filing never acts twice; one first seen in a dry run is still
  new to the next real run. A new member's filings first seen while someone
  else was followed are already processed and are not acted on.
- **Which rows**: each row of an acted-on `parsed` filing gets the first
  matching outcome (paper and parse_error filings are listed in the report's
  `filings` with their status and give no rows):

  | # | Condition | Outcome |
  | --- | --- | --- |
  | 1 | `transaction_type` `exchange` | `exchange` |
  | 2 | `asset_type` `OP` | `option` |
  | 3 | `asset_type` `BA` (bank, money market and CD accounts) | `cash_fund` |
  | 4 | `asset_type` not `ST` or `EF` | `not_stock` |
  | 5 | no ticker | `no_ticker` |
  | 6 | trade key (member key, ticker, side, traded date) processed in an earlier run or by an earlier row of this run | `duplicate` |
  | 7 | a later row of the same ticker in this run decides | `superseded` |
  | 8 | the deciding row (latest traded date, then filing date, doc id, row number) | buy or sell below |

  Side is `buy` for `purchase` and `sell` for `sale` and `partial_sale`. Every
  row past rule 6 records its trade key, whatever its final outcome; state
  `trades` keeps them and is never pruned. So an amendment that repeats a
  processed trade is `duplicate`, also after the position was sold, and two
  real same-day trades of one ticker by one member mirror once. Every owner
  (member, spouse, joint, dependent child) is mirrored.
- **Buy** (deciding purchase), first failure wins: `already_held` (no add:
  adds come only from the ladder); `no_data` (no usable quote,
  `decisions.usable_price`, or a ticker that is not a possible US stock symbol:
  letters with an optional `.` class suffix, so `BRK.B` is asked for and
  `BRK-B` or `9988` are not); `stale_quote` (older than the stale limit,
  `decisions.fresh_symbols`); `position_limit` (held stock positions plus
  buys accepted earlier in this run >= 10; sells in this run free no slot);
  `cash` (cash minus earlier accepted buys < the buy; sell proceeds not
  counted); `too_expensive` (floor(buy / (price x (1 + slippage))) < 1);
  otherwise `buy`: a notional buy of the initial size with a pending `entry`
  keyed by its final order index, so the ladder's entry price is its fill
  price.
- **Sell** (deciding sale or partial sale): `not_held` when no stock of it is
  held. Otherwise the symbol joins the closing list (`closing` in state) and,
  with a fresh usable quote, is sold whole in this run (`sell`); without one
  it is left for the checks runs (`closing`). A partial sale closes the whole
  position.
- **Market data**: one `latest_quotes` call per mirror run for the deciding
  buys not held and the held stocks to sell, leaving out tickers that are not
  possible US stock symbols (Alpaca fails the whole call on an invalid symbol);
  none when there are none. Quote age is measured with the clock read after
  that call, not the run's start, since the import before it can take minutes. A
  `MarketDataError` or store error makes the run `error`: nothing is
  submitted and no state is saved, so the next run processes the same filings
  again. A source outage (`ImportSummary` errors or `blocked`) never fails the
  run: it goes on with what is stored, and a filing whose PDF failed is acted
  on when a later import stores it (if still within 45 days). Orders: sells
  first, then buys, each in row order; at most one order per symbol.
- **`checks` run**: reconciles, drops closing-list symbols no longer held, and
  with no stock held returns no order with no market data call. Otherwise it
  runs the trailing stop's checks loop (`ladder_checks`, `rules.check`
  unchanged, with the congress add dollars) on every held stock, adopted or
  mirrored, with one change: a held stock on the closing list with a fresh
  usable quote is sold whole with reason `disclosed_sale` instead of its
  ladder step (one order per symbol). Its report is the trailing stop's
  `{"kind": "checks", "orders": [...]}`, so the competitor page shows the
  reasons.
- **State** (`context.state`): `ladders` and `pending` (as the trailing
  stop), `member` (`{"source", "state_district", "last_name", "name",
  "reason"}`), `pick_month`, `processed` (`[[source, doc_id], ...]`), `trades`
  (`[[source, state_district, last_name, ticker, side, traded date], ...]`) and
  `closing` (symbols).
- **`mirror` report**: every mirror run stores `{"kind": "mirror",
  "decision_time", "member", "outcome"}` (`mirrored` or `no_member`), plus
  `pick` (the catch-up pick's report) when one ran, and when a member is
  followed `import`, `considered`, `acted_on`, `filings` (`doc_id`,
  `filing_date`, `status` of each acted-on filing), `rows` (each row's
  `doc_id`, `row_number`, `owner`, `ticker`, `asset_type`,
  `transaction_type`, `traded`, `amount_low`, `amount_high`, `filing_status`
  and `outcome`) and `orders: [{"seq", "symbol", "reason"}]` with reason
  `mirror_buy` or `mirror_sell`. Dates are ISO strings. The competitor page
  does not read it: mirror fills show `—`.
- The strategy never places an order, touches the season database or writes
  state itself; the runner and ledger do. Manual runs
  (`scripts/run_strategy.py congress --dry-run ...`) are dry runs: a dry `pick`
  or `mirror` may import into the congress store and call the model, and no
  state is saved, so the filings it saw are still new to the next real run.

## Wheel strategy
`strategies/wheel/` (`Wheel`), registered in `strategies/__init__.py` as
`wheel` (PLAN section 4, "Wheel"). The model only picks the stock of a new
cycle; fixed rules choose every contract, size and buy-back. The options
ledger, settlement and split rules are in `docs/OPTIONS.md`.

- **Competitor and slot**: `wheel` (market `options`), model slot `picker`
  (`config/models.toml`, Claude, D7). The slot has no backup, so an invalid
  reply means exactly two attempts.
- **Universe and eligibility**: `config/universe/sp500.txt` in file order
  (the repo's large-cap list). A symbol is eligible when its stock quote is
  usable and fresh by the ledger's stock rule (`decisions.fresh_symbols`,
  judged with the clock read after the fetch), its price is from $20 to $150
  inclusive (`PRICE_MIN`, `PRICE_MAX`), and it is not in a cycle.
- **Schedules**: `open`, `weekly("open", time(9, 40))`: the first trading day
  of each ISO week at 09:40 New York. `checks`, `market_interval("checks",
  5)`: 09:30, 09:35, ..., 15:55 on a full day.
- **Sizes** (constants at the top of `strategies/wheel/__init__.py`): 5 cycles
  at most (`SLOTS`); a slot is 20% of `account.starting_cash()` rounded down
  to cents (`SLOT`, $20,000). Contracts = floor(slot / (strike x 100)); the
  count is never shrunk to fit the cash. Asset classes `option` and `stock`
  only. Season values come only from the account view: `starting_cash()`,
  `reserved_cash()`, `stale_quote_seconds("stock")` and
  `stale_quote_seconds("option")`.
- **State** (`context.state`): only `cycles`, `{underlying: {"started_at":
  <UTC ISO of the opening run's slot>, "phase": "put" | "call"}}`. The
  contract, contracts, strike, premium, shares and cost are read from the
  ledger on every run, so a settlement or a split needs no state change. Each
  run first reconciles: a cycle whose underlying's stock is held gets phase
  `call`; a `call` cycle holding neither shares nor an option on its
  underlying was called away and is dropped, freeing its slot.
- **`open` run**: reconciles; with 5 cycles reports `no_free_slot` (no model or
  market data call). Free cash = `cash() - reserved_cash()`. One
  `latest_quotes` call for the universe; with no eligible symbol it reports
  `no_candidates` (no model call). With no LLM client the run is `error`.
  Otherwise it asks `picker`. The model call can take minutes, so the pick's
  stock quote is then fetched again; it must be usable, fresh by
  `stale_quote_seconds("stock")` with the clock read after that fetch, and
  priced $20 to $150. Otherwise (a `MarketDataError` from that fetch too) the
  run reports `no_price` with no order and no cycle. From that price it
  selects a put on the pick (below) at target strike price x 0.90
  (`PUT_BELOW`). No contract (an empty or unusable chain,
  or a `MarketDataError` from it): `no_contract`. Contracts 0, or collateral
  (strike x 100 x contracts) above free cash: `insufficient_cash`. Otherwise
  the cycle is added with phase `put` and one order sells the contracts
  (`Order(contract, "option", "sell", quantity=n)`). An opening sale the
  ledger later rejects keeps its cycle; the next `checks` run sells the put
  again (it still counts as the week's new cycle). A `MarketDataError` from
  the universe quotes, or an `LLMError`, makes the run `error`.
- **Reply format**: `{"symbol": "XXXX", "reason": "one sentence"}`. `validate`
  accepts only an object whose `symbol` is a str that, after
  `strip().upper()`, is eligible; other fields (a price, a strike) are
  ignored. Each refused reply is recorded with `RunContext.reject` (seq 0, 1)
  with the first matching reason:

  | Reason | Reply |
  | --- | --- |
  | `invalid_pick` | not an object, or `symbol` missing or not a str |
  | `unknown_symbol` | not in the S&P 500 list |
  | `already_in_cycle` | a stock already in a cycle |
  | `not_eligible` | in the list, but with no fresh usable quote or priced outside $20 to $150 |

  There is no regex or free-text extraction. When both attempts are refused
  (`InvalidReplyError`) the run is `ok`, reports `no_pick` and orders nothing:
  no new cycle that week.
- **`checks` run**: reconciles; with no cycle returns no order with no market
  data call. Then, for each cycle in underlying order:
  - an option open and its expiry passed (before its date's New York day, or
    at or after its session close): **awaiting settlement**, nothing (the
    runner settles it at the next real run, `docs/RUNNER.md`);
  - an option open, not expired: one `latest_quotes` call for all such
    contracts. With a usable quote no older than `stale_quote_seconds("option")`
    (judged with the clock read after the fetch) whose `ask x 100 x contracts
    <= 0.50 x premium` (`CLOSE_AT`; premium = minus the position's cost basis,
    exact `Decimal`), it buys all the contracts back, reason `close_50`.
    Otherwise nothing, and it is checked again next time;
  - no option, phase `put`: the underlying's stock quote (one call for these
    cycles) must be usable and fresh by the stock limit. A put is selected at
    target price x 0.90; contracts as above; it is sold, reason `sell_put`,
    when its collateral fits the free cash left after the puts sold earlier in
    this run. Otherwise nothing, and it is tried again next check;
  - no option, phase `call`, 100 shares or more: a call is selected at target
    ledger average cost x 1.10 (`CALL_ABOVE`); contracts = floor(shares /
    100), reason `sell_call`;
  - no option, phase `call`, 1 to 99 shares (only after a reverse split, see
    `docs/OPTIONS.md`): the shares are sold, reason `sell_leftover`, and the
    cycle ends at the next run.

  Orders come as buys to close, then option sales, then stock sales. A
  `MarketDataError` from a quote or chain call leaves the cycles it concerns
  unchanged for this run; it is not a run error.
- **Contract selection** (`select_contract`, pure, tested on its own): the
  chain is fetched with `option_chain(underlying, kind, d + 7, d + 21,
  target x 0.95, target x 1.05)` (`EXPIRY_WINDOW`, `STRIKE_BAND`; the strike
  bounds rounded inward to 0.001), `d` the run's New York date. A candidate is
  kept when its root equals the underlying (a standard contract), its expiry is
  a trading day 7 to 21 days after `d` (an expiry outside the calendar's years
  is excluded, so from about 2027-12-27 no new contract can be opened before
  the season ends), its strike is in the band, its quote is usable and fresh by
  `stale_quote_seconds("option")` with the clock read after the chain fetch,
  its bid is above 0, and for a put its strike is below the underlying's price.
  The choice is by `(|days - 14|, days, |strike - target|, tie)`, the tie
  being the lower strike for a put and the higher for a call. None left: no
  contract.
- **Reports**: every `open` run stores `{"kind": "open", "outcome", "symbol",
  "contract", "contracts", "orders": [{"seq", "symbol", "reason": "open_put"}]}`
  with outcome `open_put`, `no_free_slot`, `no_candidates`, `no_pick`,
  `no_price`, `no_contract` or `insufficient_cash` (`symbol`, `contract` and `contracts`
  are `null` until known). A `checks` run that orders stores `{"kind":
  "checks", "orders": [{"seq", "symbol", "reason"}]}` with reasons
  `close_50`, `sell_put`, `sell_call` and `sell_leftover`; one with no order
  stores none. The competitor page reads both (`docs/LEADERBOARD.md`).
- **Prompt files**: `strategies/wheel/system.txt` and `prompt.txt`, filled
  with `prompt_text.fill`. The prompt holds the decision time (`slot_at` in
  New York; the clock for a manual run), the underlyings in a cycle to avoid
  (or "none"), the slot size and the cycle limit, the price range, the put about
  10% below the price at about 14 days, the contracts formula, the 50%
  buy-back rule, assignment and covered calls 10% above cost until called
  away, that the engine sets every price and chooses the contract, the eligible
  symbols in universe order and the reply format. It asks for a liquid large
  cap with an active options chain, and to prefer another stock when the model
  knows of earnings within the next 14 days; it says the list is already
  filtered on current prices, so no pick rests on prices from another date.
  Identical inputs give byte-identical text.
- The strategy never places an order or touches the database itself; the
  runner and ledger do. Manual runs (`scripts/run_strategy.py wheel --dry-run
  ...`) are dry runs: a dry `open` still calls the model, nothing settles, and
  no state is saved.
