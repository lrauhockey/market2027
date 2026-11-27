stage: spec
source: 002-ledger-fills round-1/review-code.md, finding 1
check: manual

## Symptom
An input was validated on one entry point but not on another that takes the
same kind of input. Here a quote price had to be positive for order fills, but
the split path accepted a zero or negative quote price and pushed cash below
zero. The spec listed the check for one method only, so the builder copied that
gap.

## How to catch it
For every input type the change accepts (a quote, a price, an amount, an id),
list each function or route that takes it. Check that every validation the spec
requires for it on one path (positive, finite, matching symbol, right type)
is also required, implemented and tested on every other path. The reviewer
tries the bad value (zero, negative, NaN) on each path. Each one must refuse
it and change nothing.
