stage: ui
source: 018-graphical-pages-drilldown round-1/review-ui.md, finding 2; round-1/review-ux.md, finding 4; round-2/review-ui.md, finding 1; round-2/review-ux.md, finding 1
check: manual

## Symptom
Labels placed at computed positions along an axis (day ticks on a time
window that ends at `now`) printed over each other, over the `now` label, or
past the card edge, depending on the page width and the time of day. Each
fix was checked at one width and one clock, so the next round found the
overlap at another (a left-aligned first label running into the second in the
evening at 375 px, the last label over `now` between 601 and 850 px). It took
three rounds.

## How to catch it
For any axis whose label positions depend on the clock or on data, render it
with an injected clock stepped across a whole day (every 15 to 30 minutes)
at a sweep of widths (320, 375, 600/601, 768, 900/901, 1280 px), and measure
the gap between every pair of neighbouring labels and each label against the
card edges. Every gap must be positive at every combination.
