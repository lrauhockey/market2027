stage: build
source: 012-buffett-quality-filter round-1/review-code.md, finding 1
check: manual

## Symptom
A call that promised at most one outside request per distinct key (and no
retry) filled its per-call de-duplication map only on success. When the first
request for a key failed, the next item sharing that key (another symbol with
the same company id) sent the request again, so the "no retry" rule broke and
two items with the same key got different results.

## How to catch it
For every per-call or per-run map that de-duplicates outside requests by key,
check what is stored when the request fails (error, timeout, bad reply). The
failure result must be stored for the rest of that call too, even when it is
never written to the lasting cache. Test with two items that share one key and
a fake that fails the first request and would succeed on a second: exactly one
request is made, both items get the same failure, and the next call fetches
again.
