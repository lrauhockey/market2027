stage: build
source: 015-congress-mirror-strategy round-1/review-code.md, finding 1
check: manual

## Symptom
A run read the clock once at its start, then did slow outside work (a batch of
spaced HTTP requests), and later used that old time to judge whether quotes
were fresh. A quote that was already too old at decision time passed as fresh,
the order was rejected downstream, and the input was still marked processed,
so the action was lost for good.

## How to catch it
For every time-based check (staleness, age limits, deadlines, "older than N
seconds"), find where its "now" was read and list every call between that
read and the check. If any of them can take a long time (network, imports,
retries, locks), "now" must be read again right after the data being judged
was fetched. Keep the start time only for what must be tied to the run start
(the import window, a `first_seen_at` filter). Test with a fake that advances
the injected clock during the slow step and data that is fresh at the start
but stale at the check: the check must reject it.
