# S11 AI stock portfolios

Depends on: S04, S07. Read first: `docs/PLAN.md`, and `/Volumes/Crucial X9/myfolder/lrau/dev_god/src` `blueprints/microcap/ai_predictor_service.py`, `technical_analysis_service.py`.

## Story
As the owner I want three models managing identical stock portfolios so that I can compare them.

## Requirements
1. One strategy, three competitors that differ only by model slot. Rules: PLAN 'AI stocks'.
2. The prompt lives in a file, includes today's date, account, current prices and technical analysis, and states the limits. Show its version on the competitor page.
3. The engine validates each decision: in universe, within limits, enough cash. Invalid items are rejected and recorded; valid ones proceed. Sells execute before buys.
4. Stops are enforced by code, not the model.

## Acceptance criteria
1. Tests show the three competitors send identical prompts for identical accounts.
2. Tests cover an out-of-universe ticker, oversized position, model-supplied price being ignored, empty reply and a triggered stop.
3. `venv/bin/python -m pytest` passes with no network access or API keys.

## Out of scope
- Crypto.
- Web search or news feeds for models.
