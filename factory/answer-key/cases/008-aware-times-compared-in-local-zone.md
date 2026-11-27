stage: build
source: 005-strategy-runner round-1/review-code.md, finding 3; round-2/review-code.md, finding 1
check: manual

## Symptom
Timezone-aware datetimes in America/New_York were compared, subtracted or used
as keys without converting to UTC first. Python does same-zone arithmetic by
wall time and ignores `fold`, so in the repeated fall-back hour a valid slot was
rejected, a 70-minute-late run counted as on time, and range bounds returned a
slot before `start` and dropped others. The fix was made in two functions in
round 1 and missed in a third public one, found only in round 2.

## How to catch it
List every public function that takes an aware datetime (slot times, range
bounds, clock `now`). Each must convert to UTC right after the awareness check
and before any compare, subtract or key. Test each one with New York times in
the repeated hour (`fold=0` and `fold=1` on the fall-back day) against the same
instants given in UTC: the results must be identical.
