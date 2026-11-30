# Backlog

`/factory next` builds the first unchecked item that is ready, and checks it off
with its job id. The plan is in `docs/PLAN.md`.

## Test run first
- [x] S01 App skeleton (story: factory/stories/S01-skeleton.md) → 001-app-skeleton
- [x] S02 Ledger and fills (story: factory/stories/S02-ledger.md; after: S01) → 002-ledger-fills
- [x] S03 Market data and calendar (story: factory/stories/S03-market-data.md; after: S01) → 003-market-data-calendar
- [x] S07 Model configuration and LLM calls (story: factory/stories/S07-llm.md; after: S01) → 004-model-config-llm
- [x] S04 Strategy runner and scheduler (story: factory/stories/S04-runner.md; after: S02, S03) → 005-strategy-runner
- [x] S12 AI crypto portfolios (story: factory/stories/S12-ai-crypto.md; after: S04, S07) → 006-ai-crypto-portfolios
- [x] S17 Test run before the season (story: factory/stories/S17-test-run.md; after: S04) → 007-test-run

## Strategies first (so they trade in the test run)
- [x] S11 AI stock portfolios (story: factory/stories/S11-ai-stocks.md; after: S04, S07) → 009-ai-stock-portfolios
- [x] S10 Trailing stop strategy (story: factory/stories/S10-trailing-stop.md; after: S04, S07) → 010-trailing-stop-strategy
- [x] S08 Oversold strategy (story: factory/stories/S08-oversold.md; after: S04) → 011-oversold-strategy
- [x] S09 Buffett quality filter (story: factory/stories/S09-quality-filter.md; after: S08) → 012-buffett-quality-filter

## M1: engine and leaderboard (by 2026-12-06)
- [x] S05 Valuation, benchmark and metrics (story: factory/stories/S05-metrics.md; after: S02, S03) → 008-valuation-benchmark-metrics
- [x] S06 Leaderboard pages (story: factory/stories/S06-leaderboard.md; after: S05) → 013-leaderboard-pages

## M2: competitors (by 2026-12-20)
- [x] S14 Congress data source (story: factory/stories/S14-congress-data.md; after: S01) → 014-congress-data-source
- [x] S15 Congress mirror strategy (story: factory/stories/S15-congress-strategy.md; after: S10, S14) → 015-congress-mirror-strategy
- [x] S13 Wheel strategy and options (story: factory/stories/S13-wheel.md; after: S04, S07) → 016-wheel-strategy-options

## M3: dry run and season (2026-12-21 to 12-31)
- [x] S16 Operations and season launch (story: factory/stories/S16-operations.md; after: S06, S09, S10, S11, S12, S13, S15) → 017-operations-season-launch
