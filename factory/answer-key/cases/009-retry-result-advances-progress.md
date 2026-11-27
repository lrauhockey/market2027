stage: build
source: 005-strategy-runner round-1/review-code.md, finding 4
check: manual

## Symptom
A loop over due work items moved on when one item returned a "try again later"
result (`busy`, lock held). A later item then succeeded and advanced the
progress cursor (`last_slot_at`) past the skipped one, so that item was never
run and never recorded as missed, breaking the rule that every missed run is
recorded.

## How to catch it
For every loop that walks pending items in order and keeps a high-water mark,
check what each non-final result does (`busy`, timeout, transient error). It
must stop the loop, or at least keep the mark behind that item, so the next
pass retries it. Test with the first item busy and a later one free, then run
the next pass: every item ends with a recorded row.
