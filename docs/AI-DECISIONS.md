# AI decisions

How an AI strategy's model reply becomes orders, and the AI crypto strategy.
The checks live in `engine/decisions.py` (no Flask imports, not crypto-specific,
so the AI stock strategy can reuse them). Runner details are in `docs/RUNNER.md`.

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
