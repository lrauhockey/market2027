stage: ui
source: 013-leaderboard-pages round-1/review-ui.md, finding 1; round-1/review-ux.md, finding 1
check: manual

## Symptom
Wide tables sat in a narrow fixed-width container with `white-space: nowrap`
on every cell, so at 1280 px half the leaderboard columns and the trades
Reason column were off screen. The cut fell on a column edge and macOS uses
overlay scrollbars, so nothing showed there was more. The spec and build only
checked phone width.

## How to catch it
At 1280 px (and 375 px), measure each table against its wrapper on every page
with real-length sample data. At desktop width every column must be visible
with no sideways scroll; keep `nowrap` for numbers only and let headers and
text cells wrap. At phone width a table may scroll inside `.table-wrap`, but
the name column must not push every value off screen.
