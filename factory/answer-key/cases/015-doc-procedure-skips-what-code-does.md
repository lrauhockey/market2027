stage: build
source: 007-test-run round-1/review-code.md, finding 1
check: manual

## Symptom
A manual procedure in the docs did by hand an operation the code already does
safely, but left out part of it: the code's reset moved a WAL-mode database
with its `-wal` and `-shm` side files, while the documented archive step moved
only the `.db`, so after a crash the archive could silently lack the latest
rows. The doc also let the next step run when the previous one had not
succeeded.

## How to catch it
For every manual step in the docs that moves, copies, deletes or edits data or
processes, find the code path that does the same thing (reset, archive,
migrate, stop) and compare: every file it handles (side files, lock and pid
files), every refusal it makes (target exists, process still running) and
every precondition it checks must appear in the doc step too, or the doc must
call that command instead. Each step must say what output to wait for before
the next one.
