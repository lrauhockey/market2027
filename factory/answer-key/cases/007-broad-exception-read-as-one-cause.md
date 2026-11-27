stage: build
source: 005-strategy-runner round-1/review-code.md, finding 1; round-1/review-ux.md, finding 1
check: manual

## Symptom
Code caught a broad exception class to mean one specific, harmless condition
(`sqlite3.IntegrityError` read as "this row already exists"), so a different
failure of the same class (a foreign key failure from a database that does not
match the config) was reported as success-like `already_done` on every retry,
and the real error never surfaced. The same mismatched setup crashed the
command-line path with a raw traceback.

## How to catch it
For every `except` that maps an exception to a normal result (`already_done`,
`not_found`, `skip`), list every cause that can raise that class (unique key,
foreign key, NOT NULL, CHECK; missing file vs permission). Only the intended
cause may map to the normal result: use `ON CONFLICT ... DO NOTHING`, or
re-check the condition and re-raise otherwise. Try a mismatched config pair
(wrong database for the settings file) through every entry point: each must
print one clear error line, exit with the bad-arguments code and record
nothing.
