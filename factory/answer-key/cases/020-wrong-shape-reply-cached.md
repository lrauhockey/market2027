stage: build
source: 012-buffett-quality-filter round-1/review-code.md, finding 2
check: manual

## Symptom
An HTTP 200 reply whose body was valid JSON but not of the expected shape
(`{}`, `{"message": "error"}`, an empty map) was read as a valid empty result
and cached for days. Every lookup in that time then gave a misleading reason
(no data, no id) instead of an error, although the spec said a body of the
wrong shape is an error and errors are never cached.

## How to catch it
For every outside reply the change parses and caches, list the fields the code
needs and check each one is required before anything is stored: missing, null,
the wrong type, or empty where empty is impossible (a ticker map with no
entries) must be the error result, not an empty success. Test each such body
with a 200 status, assert the error result, assert nothing was cached, and
assert the next lookup fetches again and succeeds.
