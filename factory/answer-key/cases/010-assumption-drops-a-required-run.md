stage: spec
source: 005-strategy-runner rework-1.md, item 3
check: manual

## Symptom
A spec Assumption resolved a calendar edge case by letting a required
recurring event simply not happen: a fixed 15:45 daily check fell after an
early 13:00 close, so the spec said that slot "does not exist" and the
strategy skipped its check on those days. The human rejected this and asked
for the event to move (the same minutes before the close) instead, costing a
rework round after the branch was otherwise done.

## How to catch it
For every Assumption or edge-case rule in the spec (early closes, holidays,
DST, weekends, month ends), ask whether it makes a scheduled or required
action silently not happen for some competitor or day. If it does, the spec
must keep the action happening (shift it to an equivalent time, or to the next
valid day) or list the skip as an explicit question for the human, never as a
quiet assumption. The test names the affected days and asserts the action
still runs on each.
