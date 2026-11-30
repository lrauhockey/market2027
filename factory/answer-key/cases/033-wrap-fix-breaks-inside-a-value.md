stage: ui
source: 016-wheel-strategy-options round-2/review-ux.md, finding 1; round-2/review-ui.md, finding 1
check: manual

## Symptom
A fix that let a text cell wrap (so a wide table fits at desktop width) set no
minimum width, so at phone width the column shrank until a timestamp broke
inside the date (`2027-` / `01-11` / `09:40` / `ET`) and every row grew to four
lines. The fix for one width caused a new defect at the other.

## How to catch it
When a cell is allowed to wrap, check it at 1280 px and at 375 px with real
values. A value that is read as one token (a date, a time, a symbol, an amount,
an id) must never break inside itself: wrapping may happen only between
tokens (date over time). Keep each token whole with a `min-width` on the cell
or `nowrap` spans around each token, and re-measure the table against its
wrapper at desktop width after the change.
