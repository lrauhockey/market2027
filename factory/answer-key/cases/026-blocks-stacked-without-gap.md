stage: ui
source: 013-leaderboard-pages round-1/review-ui.md, finding 4
check: manual

## Symptom
Two blocks inside one card (a summary grid and the table under it) had no
space between them, so the last line of the grid ran into the table header and
read as one block. It only showed when the grid's last value wrapped to a
second line.

## How to catch it
For every card that stacks different blocks (grid, table, list, paragraph),
check there is visible spacing between each pair, also when the upper block's
last value wraps to more lines. Fix with a margin on the adjacent-sibling pair,
not on one page's element.
