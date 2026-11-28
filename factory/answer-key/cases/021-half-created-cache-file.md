stage: build
source: 012-buffett-quality-filter round-1/review-code.md, finding 4
check: manual

## Symptom
A local SQLite cache created its table only on the first write, but read
straight from the table whenever the file existed. A file left without the
table (the first write killed after `sqlite3.connect` created the file, a full
disk, or a reader racing the first writer) raised `no such table` on every
later read, and since the write was never reached, every later run failed until
someone deleted the file by hand.

## How to catch it
For every SQLite file the change opens lazily (cache, side database), check
that each path that reads it works on a file that exists but is empty or lacks
the table: run the same `CREATE TABLE IF NOT EXISTS` on open, or treat a
missing table as empty, without swallowing other SQLite errors. Test with an
empty file at the configured path (it must behave as an empty cache and then
fill) and with a file that is not SQLite (it must still raise).
