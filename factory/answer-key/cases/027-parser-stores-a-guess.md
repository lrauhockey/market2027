stage: build
source: 014-congress-data-source round-1/review-code.md, findings 1 and 3; round-2/review-code.md, finding 1
check: manual

## Symptom
A parser for outside documents (PDF text, scraped tables) decided where one
record ends and the next begins by a weak rule (line length, "no code on this
line"), so wrapped label text was glued onto the next record, or a record's
first line was swallowed by the label before it. The filing was stored as
`parsed` with wrong fields (owner lost, asset name holding comment text), and
since stored filings are never re-read the wrong rows were permanent. A layout
the rule did not expect (an amendment ID column before the owner code) was
also read silently as wrong data. The fix was found one layout at a time: in
a page, then again across a page break.

## How to catch it
For every parser of outside text that stores its result, list each boundary
decision it makes (record start, label continuation, column split) and check
each holds in every position a record can be in: mid-page, first after a page
break or repeated header, after a long or wrapped label, after a blank line.
Where the input cannot tell two readings apart, the parser must mark the
document as a parse error, never store a guess. Test both directions of each
boundary (a tail glued to the next record, and a record start swallowed by a
label), each at a page break as well as inside a page, and assert the stored
fields (owner, name, code) exactly, not just the row count.
