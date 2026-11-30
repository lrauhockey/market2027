status: proposed
target: factory/lessons.md
scope: kit
targets: 015, 034
source: coach
applied_after:

## Why
Job 016-wheel-strategy-options escalated after 3 rounds only because of
`docs/OPTIONS.md`'s split procedure. `spec.md` item 19 asked the docs to say
what to do about a refused split and gave one line. The build designed the
steps itself, and each code review found another wrong or missing case:
`round-1/review-code.md` finding 1, `round-2/review-code.md` finding 1 and
`round-3/review-code.md` finding 1 (cases 015 and 034). Some of those cases
gave ledger results the code cannot undo.

## Expected effect
Over the next 3 runs, no code review reports a manual procedure in the docs
with a missing or wrong case (cases 015, 034), and no job needs an extra round
for one.

## Change
### With
```
- Specs: when a requirement asks the docs for a manual procedure (an edge case
  the code refuses or does not handle), list the inputs that change the steps
  (kinds, ratios, the order of the relevant dates and scheduled runs) and give
  the steps and expected result for every combination, or mark it unsupported
  and say how the owner detects it. Never leave the cases for the build to
  work out.
```
