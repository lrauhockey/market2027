stage: build
source: 008-valuation-benchmark-metrics round-1/review-code.md, finding 2; round-1/review-ux.md, finding 2
check: manual

## Symptom
A new subcommand of an existing command-line script caught fewer error classes
than its sibling subcommands. Every other command turned `sqlite3.Error` into
one `error:` line, but the new `snapshot` caught only `ValueError`, so a locked
database (another process writing) ended in a raw traceback.

## How to catch it
For every new subcommand, route or job added beside existing ones, list the
error classes the siblings turn into their normal error output (one-line
errors and exit codes, error JSON, a logged failure) and check the new one
handles each of them the same way, around every call that touches the same
resources. Test it with the database locked by another connection
(`BEGIN IMMEDIATE` held open) and assert one error line and the documented
exit code.
