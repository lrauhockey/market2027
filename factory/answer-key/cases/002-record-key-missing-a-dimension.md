stage: spec
source: 002-ledger-fills round-1/review-code.md, finding 2
check: manual

## Symptom
Stored records were looked up by a key that left out a field the inputs can
differ in. Here positions were keyed by owner and symbol only, so a crypto
order for `BTC` acted on a stock holding of `BTC`, and two asset classes were
merged into one row. The spec defined the key ("one row per competitor and
symbol") without saying what happens when the other field differs.

## How to catch it
For every table or map the change writes, compare its lookup key with the
fields of the requests that read or write it. If a request field changes what
the record means (asset class, market, currency, account) and is not part of
the key, the spec must say what happens on a mismatch: either the key includes
it, or the mismatch is rejected. The reviewer sends two requests that share the
key but differ in that field and checks they do not mix.
