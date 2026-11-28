stage: ui
source: 013-leaderboard-pages round-1/review-ui.md, finding 3
check: grep -q 'color-scheme: *dark' static/css/base.css

## Symptom
Native form controls (legend checkboxes, scrollbars) used the browser's
light-theme defaults on the dark pages: an unchecked box was a bright white
square and a checked box used a browser blue that is not a design token.

## How to catch it
`static/css/base.css` sets `color-scheme: dark` on `:root`, and checkboxes,
radios and range inputs set `accent-color` to a token. The reviewer looks at
every native control on the page, checked and unchecked. The `check` command
fails if the dark colour scheme is removed.
