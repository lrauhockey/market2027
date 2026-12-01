status: proposed
target: factory/lessons.md
scope: kit
targets: 036, 044
source: coach
applied_after:

## Why
Job 018-graphical-pages-drilldown escalated only because of its docs: both
later code-review rounds were doc-only findings. Round 2 (`round-2/review-code.md`
finding 1, case 044) found a review fix's new bullet inserted mid-bullet in
`docs/LEADERBOARD.md`, so the value chart's sentences described the price
chart. Round 3 (`round-3/review-code.md` finding 1, case 036) found the round-3
fix to the timeline labels changed the code but not the doc sentence
describing that rule, and the job ran out of rounds with every other reviewer
passing. Proposals 003 and 007 cover what the spec tells the docs, not doc
sentences that a later fix makes wrong.

## Expected effect
Over the next 3 runs, no review finds a doc that a fix left stale or a doc
edit that broke the text around it (cases 036, 044), and no job needs an extra
round or escalates for a doc-only finding.

## Change
### With
```
- Builds: when a fix changes behaviour, grep the docs for the sentences that
  describe it (its names, numbers and thresholds) and update them in the same
  commit. After any doc edit, reread the whole section and check each sentence
  still describes the thing its bullet or heading names.
```
