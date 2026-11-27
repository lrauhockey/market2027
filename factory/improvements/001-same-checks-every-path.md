status: revert-proposed
target: factory/lessons.md
scope: kit
measure: changes.code
source: coach
applied_after: 004-model-config-llm

## Why
Job 002-ledger-fills needed a second round only because of two round-1
code-review findings (`jobs/002-ledger-fills/round-1/review-code.md`, findings 1
and 2). Both started in `spec.md`. Requirement 18.4 asked for a positive quote
price on `submit`, but requirement 23 (`apply_split`) left that check out.
Requirement 19 keyed positions by competitor and symbol and never said what a
different asset class should do. The builder followed the spec exactly in both
places. The same kind of gap will come back as later stories add paths into the
ledger (S04 runner, S13 options).

## Expected effect
`changes.code` stays at 0 over the next 3 runs, and those runs stop needing a
second round for an input check that is missing on one path or a key that
leaves out a field.

## Change
### With
```
- Specs: when an input must pass a check on one path (positive, finite,
  matching id), require the same check on every other path that takes it. When
  records are keyed by some fields, say what happens when a request matches the
  key but differs in another field that changes its meaning (include it in the
  key or reject it).
```

## Result
1.33 → 1.67 over 3 runs: revert
(`changes.code` per run: 003 0, 004 2, 004 2 before; 005 2, 005 2, 006 1 after.
The two kinds of gap the line targets, a check missing on one path and a key
missing a field, did not recur. The code findings after it were of other kinds:
exceptions, time zones, retries, a config source. Under the rule the measure
got worse, so this is a revert. The human may still choose to keep the line.)
