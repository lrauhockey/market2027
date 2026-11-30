stage: spec
source: 017-operations-season-launch round-1/review-code.md, findings 1 and 2; round-1/review-ux.md, findings 1 and 2
check: manual

## Symptom
A spec told the docs what a page or command would show after a step (every
first run listed as a next run; every slot of a stopped gap recorded
`missed`), but the existing code does otherwise (one next run per row; slots
under the 15-minute late limit still run at restart). The build copied the
promise into the runbook, so the owner would read correct behaviour as a
failure.

## How to catch it
For every expected result a spec or doc step promises (a page value, a status,
a printed line, a log line), name the code or documented rule that produces
it and check they agree, including limits defined elsewhere (late limits,
one-row-per-item displays, list lengths). The reviewer runs the step on a
scratch database at the stated time and compares the real output with the
doc's words.
