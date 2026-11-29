stage: build
source: 015-congress-mirror-strategy round-1/review-code.md, finding 3
check: manual

## Symptom
A change added a new component of a kind the entry docs list by name (a
strategy), wrote its own docs section, but left the lists in `AGENTS.md`,
`README.md` and the shared reference doc (`docs/RUNNER.md`) naming only the
older ones, so a reader of those files would not find the new one or the
rules that apply to it.

## How to catch it
When a change adds a new member of a named set (strategy, report writer,
data source, command), grep `AGENTS.md`, `README.md` and `docs/*.md` for the
names of its existing siblings. Every list or sentence that names the siblings
must now name the new one too, or say why it does not apply.
