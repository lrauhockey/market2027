stage: spec
source: 008-valuation-benchmark-metrics round-1/review-code.md, finding 1
check: manual

## Symptom
A value that must belong to one owner was computed from data pooled across
owners. Here a never-priced symbol held by two competitors was valued at their
combined average cost, so each competitor's value depended on what the other
paid: a phantom gain for one and a phantom loss for the other, written into
the stored history. The spec asked for "one price per symbol for every
competitor holding it" and, in the same requirement, for each position's "own
average cost", without saying which wins when the fallback is per owner.

## How to catch it
For every shared lookup the spec defines (one price, one rate, one row per
symbol used by all owners), check each fallback or derived value it can hold:
if the value comes from one owner's own records (cost basis, entry price, fees),
the spec must say each owner uses its own value and the shared row is only
informational. The reviewer gives two owners the same item at different
costs, takes the fallback path, and checks each owner's result equals what it
would be alone, exactly.
