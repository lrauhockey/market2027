stage: spec
source: 014-congress-data-source round-1/review-code.md, findings 1 to 3
check: manual

## Symptom
A parser for a real outside document format was specified and tested against
two or three saved sample documents only. The code reviewer then ran it on
160 real documents and found layouts the samples lacked (a wrapped amount
split by a page break, an amendment ID column, a full-width label line), which
gave wrong stored rows or whole-document parse errors in about 5% of them. The
job took three rounds to settle the parser.

## How to catch it
When a spec adds a parser for a real outside format, it must require the
builder to run it on a large recent sample of real documents (100 or more, or
all of a recent period) before review, and to report in `build.md` how many
parsed, how many were errors and why, plus a check that every parsed row's
fields look right (owner from the allowed codes, name with no label or ID
text, code present). Every distinct layout found there becomes a text-level
test. The reviewer re-runs the parser on that sample and on fresh documents
and checks the counts match.
