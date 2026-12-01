stage: build
source: 018-graphical-pages-drilldown round-2/review-code.md, finding 1
check: manual

## Symptom
A review fix added a new bullet to a docs section by inserting it in the
middle of an existing bullet. The second half of the old bullet then read as
part of the new one, so the doc said the symbol page's price chart had a
benchmark line, ten competitor lines and a `No snapshots yet` message, none
of which it has.

## How to catch it
After any doc edit, reread the whole section that was edited, not only the
added lines, and check that every sentence in it still describes the thing
its bullet or heading names.
