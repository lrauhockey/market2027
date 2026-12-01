stage: ux
source: 018-graphical-pages-drilldown round-1/review-ux.md, finding 3
check: manual

## Symptom
A timeline drew one fixed-width mark per run in id order. With real run
density (every 5 minutes, under a pixel apart) every later `ok` mark painted
over the earlier `error` and `missed` marks, so a lane with failures read all
green. The sparse sample data never showed it.

## How to catch it
For any view that draws many overlapping marks, build a scratch dataset at
the densest real rate (a week of the most frequent schedule) with a few
failures in it, and check each failure is visible and hoverable at 375 and
1280 px. The most severe status must be painted last.
