# AI decisions

How an AI strategy's model reply becomes orders, and the AI crypto and AI stock
strategies. The checks live in `engine/decisions.py` (no Flask imports, not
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
  limit is stale; exactly at it is fresh). The quotes given to the checks and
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
