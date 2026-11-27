# S09 Buffett quality filter

Depends on: S08. Read first: `docs/PLAN.md`, and `/Volumes/Crucial X9/myfolder/lrau/dev_god/src` `blueprints/buffet/formulas.py`, `sec_api.py`.

## Story
As the oversold competitor I only buy companies with sound fundamentals.

## Requirements
1. Port the Buffett formulas and SEC data client; apply D6 to oversold candidates.
2. Cache SEC data, obey SEC fair-access limits, and take the contact string for the User-Agent from config.
3. Missing data counts as not passing and is shown as such.
4. Show each candidate's score and per-formula result.

## Acceptance criteria
1. Fixture companies get hand-checked scores.
2. Tests show a failing or unknown company is not bought, and ranking among passers is by %R.
3. `venv/bin/python -m pytest` passes with no network access or API keys.

## Out of scope
- Changing formula thresholds.
