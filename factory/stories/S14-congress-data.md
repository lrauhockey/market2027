# S14 Congress data source

Depends on: S01. Read first: `docs/PLAN.md`, and `/Volumes/Crucial X9/myfolder/lrau/dev_god/src` `blueprints/alpaca/congress_data.py`.

## Story
As the owner I need proof of a reliable disclosure source before building the congress competitor.

## Requirements
1. Check whether the old Capitol Trades scraper returns real data today. Compare at least one other source, including official filings.
2. Respect each source's terms and robots rules. Do not disguise the client as a browser to get past a block.
3. Write `docs/CONGRESS-DATA.md`: sources tried, evidence, terms, cost, delay, recommendation.
4. Implement a provider interface and the recommended free source, storing disclosures without duplicates, with saved fixtures.
5. If no acceptable source exists, stop and report it as BLOCKED with options.

## Acceptance criteria
1. The document shows real sample records or the exact failure for each source.
2. Parser tests run on saved fixtures; repeat imports add no duplicates.
3. `venv/bin/python -m pytest` passes with no network access or API keys.

## Out of scope
- Trading rules.
- Paid subscriptions.
