# Market 2027: strategy contest plan

One app in which ten trading strategies each start with $100,000 of simulated
money and compete during 2027, measured against the S&P 500.

## 1. Competitors

| id | Competitor | Market | Where the rules come from |
| --- | --- | --- | --- |
| `ai-claude-stocks` | AI portfolio, Claude | Stocks | Microcap |
| `ai-openai-stocks` | AI portfolio, OpenAI | Stocks | Microcap |
| `ai-nemotron-stocks` | AI portfolio, Nemotron | Stocks | Microcap |
| `ai-claude-crypto` | AI portfolio, Claude | Crypto | Microcap |
| `ai-openai-crypto` | AI portfolio, OpenAI | Crypto | Microcap |
| `ai-nemotron-crypto` | AI portfolio, Nemotron | Crypto | Microcap |
| `trailing-stop` | Weekly pick with ladder and trailing stop | Stocks | Alpaca strategy 1 |
| `wheel` | Cash-secured puts and covered calls | Options | Alpaca strategy 2 |
| `congress` | Mirror a politician's disclosed trades | Stocks | Alpaca strategy 3 |
| `oversold` | Oversold S&P 500 stocks that pass a quality filter | Stocks | Oversold Scans + Stock Screener |

All ten are on one leaderboard. Each is compared with the S&P 500.

## 2. Decisions

### Made by the user
- Everyone competes, stocks and crypto together.
- Benchmark: the S&P 500.
- $100,000 starting cash each.
- Oversold Scans and Stock Screener are one competitor, with new trading rules.
- Models: Claude, OpenAI and Nemotron, changeable by configuration.

### Proposed defaults (change here before building the story that uses them)

| # | Decision | Default |
| --- | --- | --- |
| D1 | Execution | Our own simulated ledger. No orders are ever sent to a broker. |
| D2 | Market data | Alpaca market data for stocks, options and crypto. |
| D3 | Season | Starts Monday 2027-01-04 09:30 ET for everyone, crypto included. Ends 2027-12-31 16:00 ET, open positions valued at that price. |
| D4 | Benchmark | SPY price from the same start, no dividends. No competitor receives dividends either. Cash earns nothing. |
| D5 | Costs | No commissions. Slippage against the trader: 5 bps stocks, 25 bps crypto. Options sell at bid and buy at ask. |
| D6 | Oversold quality filter | Buffett score 5 of 10 or better, then most oversold first. |
| D7 | Model for the non-AI-contest picks (trailing stop, wheel, congress) | Claude |
| D8 | Where the season runs | A separate clone pinned to a release tag, so factory merges never change the running contest. |

## 3. Fairness rules
1. The engine sets every price. A model or strategy never supplies a fill price.
2. Same cash, price source, slippage and start time for all.
3. The three AI models get the same prompt, data and schedule in each market.
4. No backdating. A missed run is recorded and skipped, never replayed at old prices.
5. No manual trades during the season.
6. Rules freeze on 2027-01-01. Later changes are bug fixes, logged in
   `docs/CHANGELOG-season.md` and shown on the leaderboard. So is a model swap.
7. Long only, no margin. The only short positions are the wheel's covered options.

## 4. Strategy rules

Percentages are of the $100,000 starting cash unless stated.

### AI stocks (3)
- Universe: a ticker list of US small and mid caps kept in the repo (started from
  the old app's Russell 2000 file).
- One decision each market day at 09:45 ET: buy, sell, trim or hold.
- Largest position 20% of current portfolio value. Keep at least 2% cash.
- Each buy has a stop price (default 15% below fill), checked every 30 minutes in
  market hours.
- Technical analysis of holdings is given to the model, as the old app does.
- Holding cash is allowed. The old prompt forces buys and assumes 2024 prices:
  do not copy those lines. Give today's date and current prices.

### AI crypto (3)
- Symbols: BTC, ETH, SOL, XRP, DOGE, BNB (configurable; S03 drops any with no data).
- A decision every 4 hours, every day. Fractional units. At least 2% cash.
- Largest position 40%. Default stop 15% below average cost, checked every 30 minutes.

### Trailing stop
- Mondays 09:35 ET: if fewer than 3 open positions, the model picks one liquid
  mid or large cap not already held. Buy 20%.
- Thresholds are relative to the first entry price, checked every 5 minutes, in
  this order: -25% sell all; -20% add 8% (once); -15% add 5% (once); -10% sell
  all if no add has happened; +10% start trailing 5% below the highest price,
  sell when breached.

### Wheel
- 5 slots of 20%. Mondays 09:40 ET: open at most one new cycle if a slot is free.
- Model picks a liquid large cap priced $20 to $150, not already in a cycle.
- Sell a cash-secured put about 10% below the price, about 14 days to expiry.
  Contracts = floor(slot / (strike x 100)).
- Buy back when the option costs 50% of the premium, then sell a new one.
- At expiry in the money: assigned at the strike. Then sell covered calls 10%
  above cost, same 50% rule, until called away. The slot is then free.

### Congress mirror
- On the 1st of each month the model chooses one politician from the most active.
- Each market day at 09:35 ET: mirror new disclosed buys and sells.
- At most 10 positions, 6% initial buy, same ladder and trailing rules as
  trailing stop with adds of 25% and 40% of the initial buy.
- A disclosed sell closes our position.
- Risk: the old app's database holds no disclosures, so its scraper may not
  work. S14 proves a data source first.

### Oversold
- Universe: S&P 500. Signal: Williams %R (21 days) below -80 on the last close.
- Quality filter (D6). Rank most oversold first.
- Mondays 09:45 ET: fill free slots, 5 positions maximum, 20% each.
- Sell, checked daily at 15:45 ET: %R above -20, or 10% below fill, or held 20
  trading days. The 10% stop is also checked every 30 minutes.

## 5. Leaderboard measures
Portfolio value, return %, return minus S&P 500, maximum drawdown, closed
trades, win rate, days in market, and AI cost in tokens and dollars.

## 6. Architecture

```
app.py                     Flask app (leaderboard and detail pages)
worker.py                  scheduler process; the only writer of trades
config.py                  all environment settings
config/season.toml         dates, cash, slippage, competitors
config/models.toml         model slots -> provider and model
engine/                    ledger, fills, valuation, metrics, runner
marketdata/                price, option and universe providers, calendar
llm/                       provider calls, usage logging
strategies/<name>/         one folder per strategy; decides orders only
blueprints/leaderboard/    routes.py + service.py
data/                      SQLite files (not in git)
```

A strategy receives a read-only view of its own account and market data, and
returns order requests. Only the engine changes cash or positions.

## 7. Schedule

| Milestone | Stories | Target |
| --- | --- | --- |
| M1 Engine and leaderboard | S01-S06 | 2026-12-06 |
| M2 All competitors | S07-S15 | 2026-12-20 |
| Test run | S17 | from late November until the 2027-01-01 reset |
| M3 Dry run | S16 | 2026-12-21 to 12-31 |
| Season | | 2027-01-04 |

## 8. Old app reference
`/Volumes/Crucial X9/myfolder/lrau/dev_god/src` is **read-only reference**. Port
logic, don't import from it, never modify it, and never copy its secrets or
database contents. Known problems to avoid copying:
- `blueprints/buffet/screening.py` mixes a 0-1 technical score with a 0-100
  fundamental score, and ranks more oversold stocks lower.
- The microcap prompt forces buys and tells the model to assume September 2024 prices.
