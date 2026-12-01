stage: ui
source: 018-graphical-pages-drilldown round-1/review-ui.md, finding 4
check: manual

## Symptom
A row of summary tiles used `repeat(auto-fill, minmax(180px, 1fr))` with
fewer tiles than tracks, so at 1280 px the tiles filled only two thirds of
the row while every card above and below spanned the full width.

## How to catch it
For every grid of a fixed, small number of items, check at 1280 px that the
last item ends at the container edge like its neighbours. Use `auto-fit` (or
a column count) where the item count is smaller than the tracks that fit.
