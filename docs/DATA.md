# Market data

Every price in Market 2027 comes from one source, Alpaca market data, through
`marketdata/` (fairness rules 1 and 2). Nothing here ever calls Alpaca's trading
host.

## Provider interface
`marketdata/base.py` defines the `MarketDataProvider` protocol:

- `latest_quotes(symbols, asset_class) -> {symbol: Quote}`: a price
  (`Decimal`), bid and ask (`Decimal` or `None`), the UTC time the price is
  from, and the feed. For stocks the price is the latest trade and the time is
  that trade's. For crypto the price is the midpoint of the latest bid and ask,
  `(bid + ask) / 2`, and the time is that bid/ask quote's; the last trade is
  not used. A crypto symbol whose bid or ask is missing, zero, negative, not a
  finite number or crossed (bid above ask), or whose quote time is missing, has
  no quote: it is absent from the result.
  For options the price is the bid/ask midpoint and the time is the bid/ask
  quote's, by the same rule as crypto (see "Options").
- `daily_bars(symbols, asset_class, start, end, adjustment="split") ->
  {symbol: [Bar]}`: daily OHLCV as `Decimal`, `start` to `end` inclusive,
  oldest first. `adjustment` is `"split"` (the default) or `"raw"` (unadjusted,
  for option settlement); any other value raises `ValueError`.
- `option_chain(underlying, kind, expiry_from, expiry_to, strike_low,
  strike_high) -> {contract symbol: Quote}`: the underlying's puts or calls in
  those inclusive ranges that have a usable quote (see "Options").
- `calendar`: a `MarketCalendar`.

`asset_class` is `"stock"`, `"crypto"` or `"option"`. Crypto symbols use
Alpaca's pair form (`BTC/USD`); option symbols are OCC contract symbols
(`docs/OPTIONS.md`). A symbol with no data is absent from the result; it is not
an error. Implementations:

- `AlpacaProvider` (`marketdata/alpaca.py`): HTTP via `requests`, base URL
  `https://data.alpaca.markets` only. Keys `ALPACA_KEY1` and `ALPACA_SECRET1`
  come from `config.py`.
- `FakeProvider` (`marketdata/fake.py`): in-memory quotes and bars for tests and
  offline work.
- `CachedProvider` (`marketdata/cache.py`): wraps either one. Its bar cache
  key includes the adjustment; `option_chain` is passed through uncached.
- The worker wraps the provider in `LockedProvider` (one call at a time) and,
  with empty keys, uses `NoKeysProvider`, whose every call (the chain included)
  raises `MarketDataError`.

## Feed and plan limits
Found by `scripts/check_data.py` on 2026-11-27 with the owner's keys:

- Stocks use the `iex` feed (`ALPACA_FEED`, default `iex`). IEX is one exchange,
  so its last trade and quote can lag the consolidated market, and after hours
  the IEX ask was `0` for SPY.
- The `sip` feed is **not allowed** on this plan: the SPY snapshot returned
  HTTP 403 `subscription does not permit querying recent SIP data`. Recent SIP
  data needs a paid plan; set `ALPACA_FEED=sip` only after upgrading.
- History: daily bars for the last 30 days came back for SPY (IEX) and BTC/USD
  with no delay; the latest bar was today's.
- Crypto uses Alpaca's `crypto-us` venue. Its last trades are sparse: at
  18:32 UTC the latest trade ages were BTC 4 min, ETH and SOL 6 min, XRP 23 min
  and DOGE 87 min, while bid and ask were current. With a 5 minute limit most
  last-trade prices read as stale, so crypto quotes are priced from the bid/ask
  midpoint instead (S12 rework, see Provider interface).
- Rate limit: no HTTP 429 was seen in the run (19 requests in a few seconds). Alpaca documents
  200 requests per minute for the free plan; this was not tested.

## Limits and policies
- Staleness (`STALENESS_LIMITS`, measured from the quote's timestamp: the
  latest trade for stocks, the latest bid/ask for crypto and options): stocks
  15 minutes, crypto 5 minutes, options 1200 seconds. A quote is stale when it
  is older than the limit. These limits are `check_data.py`'s only; the ledger
  and the strategies use the season's `stale_quote_seconds`.
- Batching: at most `BATCH_SIZE = 200` symbols per request; results are merged.
  The S&P 500 takes 3 requests, the small and mid cap list 10.
- Bars use `adjustment=split` for stocks and follow `next_page_token` until it
  is empty.
- Bar dates: stocks take the New York date of the bar timestamp, crypto the UTC
  date. The run confirmed this: SPY's latest bar was stamped
  `2026-11-27T05:00:00Z` (midnight New York) and BTC/USD's
  `2026-11-27T00:00:00Z` (midnight UTC).
- Cache (in memory, per symbol): quotes 60 seconds, bars 1 hour per
  `(start, end)`. Only uncached or expired symbols are fetched; missing symbols
  are not cached.
- Retry: HTTP 429 only, up to 3 retries (4 attempts), waiting `Retry-After`
  seconds when given, else 1, 2 and 4 seconds. Then `MarketDataError`. Every
  other non-2xx status raises `MarketDataError` with the status and path. HTTP
  calls time out after 30 seconds.

## Options
The wheel's short puts and covered calls (`docs/OPTIONS.md`) use Alpaca's
options market data, on the same data host and keys. Nothing calls the
trading host's `/v2/options/contracts`: the chain comes from the market-data
snapshots instead.

- **Endpoints**, GET only:
  - `/v1beta1/options/quotes/latest?symbols=...&feed=...`: the latest bid/ask
    of named contracts, reply `{"quotes": {symbol: {"bp", "ap", "t", ...}}}`.
  - `/v1beta1/options/snapshots/{underlying}?feed=&type=&expiration_date_gte=&expiration_date_lte=&strike_price_gte=&strike_price_lte=&limit=1000`:
    the chain, reply `{"snapshots": {symbol: {"latestQuote", ...}},
    "next_page_token"}`, followed until the token is empty or null. Rows may
    also hold `latestTrade`, `dailyBar`, `minuteBar`, `prevDailyBar`, `greeks`
    and `impliedVolatility`; only `latestQuote` is read. `limit` above 1000 is
    HTTP 400.
- **Feed and plan** (`ALPACA_OPTIONS_FEED`, default `indicative`): the free
  plan's `indicative` feed works. `opra` answers HTTP 403 `OPRA agreement is
  not signed`: it needs a paid plan and Alpaca's OPRA agreement. Indicative
  prices are Alpaca's own indicative bid and ask, derived from OPRA and
  possibly delayed; they are **not** OPRA's national best bid and offer.
- **The quote rule** (the crypto rule, shared code): an option quote's price is
  the bid/ask midpoint and its time is the bid/ask time. It is absent when the
  quote is not an object, the bid or ask is missing, not a finite number or 0
  or less, the bid is above the ask, or the time is missing or unreadable. The
  last trade is never used. On 2026-11-28 most far out-of-the-money contracts
  had a bid of `0` (no bidder): they have no quote.
- **Batching**: at most 100 symbols per quotes request (`OPTION_BATCH_SIZE`;
  101 is HTTP 400 `symbol limit is 100`, measured). Results are merged.
- **Bad symbols**: an expired contract (`KO250117P00060000`) or an unknown root
  (`ZZZZ270115P00060000`) is simply absent from the reply and the others are
  quoted. A symbol not in the form Alpaca accepts, `^[A-Z]{1,5}\d{6,7}[CP]\d{8}$`
  (a 6-letter root, lower case, `BAD`), fails the **whole** request with HTTP
  400 `invalid symbol`. So `latest_quotes` never sends such a symbol: it is
  absent from the result and the other symbols of the batch keep their quotes
  (case 030). `option_chain` on an underlying that is not 1 to 5 capital
  letters (`BRK.B`, whose contracts use the root `BRKB`) has no standard
  contracts: it makes no request and returns `{}`. Any other non-2xx reply, or a
  reply without a `quotes` or `snapshots` object, raises `MarketDataError`.
- **Chain rows**: every returned symbol must parse with
  `engine.options.parse_contract` and match the request (root equal to the
  underlying, kind, expiry and strike range); other rows are dropped. In the
  sample below every one of 172 symbols parsed and matched.
- **Settlement close**: settlement reads the underlying's daily bar for the
  expiry day with `adjustment=raw`, so a split between the expiry day and the
  settlement run cannot change the close compared with the unadjusted strike.
  It is the IEX daily bar's close (the stock feed), which can differ from the
  official consolidated close by a few cents: a close within cents of the
  strike can settle differently than at a real broker.
- **No usable quote means no trade**: the ledger refuses an option order whose
  quote fails the rule (`missing_quote`) or is older than the season's
  `stale_quote_seconds.option` (`stale_quote`); the wheel only places orders
  from quotes that pass both, judged with the clock read after the fetch.
- **Stale limit: 1200 s** (`option = 1200` in both season files),
  provisional. Indicative quotes may be delayed by about 15 minutes, so the
  stock limit of 300 s could reject every option trade; 1200 s allows a
  15-minute delay plus a 5-minute check interval. It must be confirmed by a
  market-hours run of `check_data.py` (below).

### Measured
`scripts/check_data.py` probes the puts and calls of 6 liquid S&P 500
underlyings priced $20 to $150 (KO, PFE, BAC, CSCO, T, WFC), in the wheel's
window: expiries 7 to 21 days out, strikes within 5% of 10% below (puts) and
10% above (calls) the price. It prints the contracts returned and parsed, those
with a usable quote, the latest-quote ages and median spread, the feed, the
`opra` result and how bad symbols are answered.

Run 2026-11-29 01:05 UTC (Saturday 2026-11-28 20:05 ET, market closed; the
last session was Friday's 13:00 early close), feed `indicative`:

| Contracts returned | Parsed | Usable quote (chain) | Usable latest quote | Quote age min / median / max | Median spread |
| --- | --- | --- | --- | --- | --- |
| 172 | 172 (0 failures) | 125 | 125 (72%) | 111,270 s / 111,906 s / 273,908 s | $0.08 |

The ages are those of Friday's last quotes, about 31 hours old at a weekend
run, so they say nothing about delay in market hours. **The 1200 s limit is
not confirmed yet**: run `venv/bin/python scripts/check_data.py` during market
hours on a trading day and record the ages here. If the median age of usable
quotes is above 1200 s, or fewer than half of the sampled contracts have a
usable quote, the wheel would rarely trade: that is a decision for the owner
(a longer limit, or the paid `opra` feed), never a silent change.

## SEC EDGAR
The oversold strategy's quality filter (`docs/OVERSOLD.md` "Quality filter
(S09)") reads company fundamentals from SEC EDGAR through `marketdata/sec.py`,
the only code that talks to the SEC. It is used only by the weekly scan.

- Endpoints, GET only:
  `https://www.sec.gov/files/company_tickers.json` (ticker to CIK map) and
  `https://data.sec.gov/api/xbrl/companyfacts/CIK##########.json` (10-digit,
  zero-padded CIK). A symbol is looked up uppercased with `.` replaced by `-`
  (`BRK.B` is `BRK-B` in the map).
- `SEC_USER_AGENT` in `.env` (via `config.py`) is the contact the SEC asks for,
  a name and an email, for example `Market2027 admin@example.com`. It is sent
  as the `User-Agent` header, with `Accept-Encoding: gzip, deflate` and a 30 s
  timeout; redirects are not followed (a 3xx is `sec_error`). It is optional:
  when empty, no request is made, a warning is logged on each lookup and every
  symbol is `no_user_agent`, so the oversold strategy buys nothing.
- Spacing: one client never starts two requests less than 0.1 s apart (10 per
  second at most, the SEC fair-access limit).
- No retry. HTTP 429 or 403 means rate-limited or blocked: that symbol and every
  later symbol of the same lookup get `sec_error`, with no further request. Any
  other non-2xx status (except a companyfacts 404), a network error or a reply
  that is not JSON of the expected shape gives `sec_error` for that symbol only,
  logs a warning on the `marketdata.sec` logger and goes on; another symbol with
  the same CIK in that lookup gets the same `sec_error` with no new request. The
  expected shape is an object with a `facts` object for companyfacts (a missing
  `us-gaap` inside it means no concepts), and a non-empty object of
  `{ticker, cik_str}` rows for the ticker map. If the ticker map fails, every
  symbol is `sec_error`. Lookups never raise for these.
- Cache: the SQLite file `data/sec_cache.db` (table `sec_cache`, created with
  its folder on the first write; a file without the table reads as an empty
  cache), separate from the season database. It holds
  the ticker map and, per CIK, only the `units.USD` entries of the concepts the
  formulas use (not the multi-megabyte reply). An entry whose `val` has an
  adjusted exponent beyond +-30 (absurd for a US dollar amount) is dropped. An entry is fresh for 7 days
  from its `fetched_at` (UTC); an expired one is fetched again and replaced. A
  companyfacts 404 is cached as `no_facts` for 7 days; errors are never cached.
  Symbols sharing a CIK (`GOOG`, `GOOGL`) share one entry and one request. A
  weekly scan needs at most about 1 + 60 requests. Dry runs may write the cache:
  it is public SEC data, not ledger or state.
- Reasons: `no_user_agent`, `no_cik` (not in the map), `no_facts` (HTTP 404) and
  `sec_error`.

## Congress disclosures
Congressional trade disclosures for the congress strategy come from the House
Clerk's periodic transaction reports through `marketdata/congress/`, the only
code that talks to a disclosure source. It keeps its own store,
`data/congress.db`, apart from the season database. The sources checked, the
request rules, the stored schema and the limits are in `docs/CONGRESS-DATA.md`.

## Calendar
`marketdata/calendar.py` is a static table of NYSE holidays and early closes
for **2026 and 2027 only**, written from NYSE rules (not fetched from Alpaca,
whose calendar lives on the trading host). Regular session 09:30 to 16:00
America/New_York; early closes end at 13:00 (2026-11-27, 2026-12-24,
2027-11-26). 2027-12-31 is a full day. Dates outside 2026 to 2027 raise
`ValueError`. **Extend the table before 2028.** The dates should be confirmed
against nyse.com.

## Universe lists
Plain text in `config/universe/`, one symbol per line, read by
`marketdata/universe.py`'s `load_universe(name)`.

- `sp500.txt` (503 symbols): the `Symbol` column of
  `https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv`,
  downloaded 2026-11-27 (upstream file last changed 2026-11-05, commit
  `05c998c`). Dots are kept (`BRK.B`, `BF.B`).
- `small_mid.txt` (1,946 symbols): column A (`Ticker`) of the sheet
  "Characteristics", rows 2 to 1947, of the old app's
  `data/microcap/russell_2000.xlsx` (file dated 2025-10-15), converted once on
  2026-11-27 with the standard library. The converter is not kept.
- `crypto.txt` (5 pairs): the PLAN section 4 symbols as `/USD` pairs, minus
  BNB/USD, which had no data.

## check_data.py results
Run 2026-11-27 18:32 UTC (13:32 ET, after the day's 13:00 early close), stock
feed `iex`, exit code 0.

| Universe | Quotes returned | No data | Stale at run time | Feed |
| --- | --- | --- | --- | --- |
| sp500 | 503 of 503 | none | 497 | iex |
| small_mid | 1,936 of 1,946 | 10 | 1,934 | iex |
| crypto | 5 of 6 | BNB/USD | 4 | crypto-us |

- Stock staleness is expected: the market had closed.
- The crypto row was measured when crypto quotes used the last trade. With the
  bid/ask midpoint now used, its "Stale at run time" count is from the older
  rule; rerun the script for current numbers.
- small_mid symbols with no data: CRDA, GEFB, GTXI, INH, LGFA, LGFB, MOGA,
  MSFUT, PDLI, WLLBW. They are left in the list (old or unusual tickers); a
  later universe refresh can remove them.
- Crypto dropped from `config/universe/crypto.txt`: **BNB/USD**.
- sip probe for SPY: not allowed (HTTP 403).
- Daily bars, 2026-10-28 to 2026-11-27: SPY 22 bars, latest raw timestamp
  `2026-11-27T05:00:00Z`; BTC/USD 31 bars, latest raw timestamp
  `2026-11-27T00:00:00Z`.
- 429 retries seen: 0.
- A second run at 18:35 UTC, after dropping BNB/USD, returned 5 of 5 crypto
  pairs and the same stock counts.
