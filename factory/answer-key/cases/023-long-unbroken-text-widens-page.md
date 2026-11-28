stage: ui
source: 013-leaderboard-pages round-1/review-ui.md, finding 2; round-1/review-ux.md, finding 2; round-1/review-code.md, finding 2
check: manual

## Symptom
Outside text shown on a page (run error text, a URL, a symbol list, model
reasons) held a long token with no spaces. With no wrapping rule it stretched
its list item or table cell, so the whole body scrolled sideways on a phone,
breaking the "no horizontal scroll at 375 px" rule. The sample data only had
short errors, so the build's own width check passed.

## How to catch it
For every element that shows outside text, outside a scrolling `.table-wrap`
or inside a table cell, check it has `overflow-wrap: anywhere` (cells also
need a bounded width). Put a 250-character unbroken token (a URL with a query
string, a JSON body) into each such field in a scratch copy of the data and
check `scrollWidth` equals `clientWidth` at 375 and 1280 px.
