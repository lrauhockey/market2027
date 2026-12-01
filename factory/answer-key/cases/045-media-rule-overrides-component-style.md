stage: ui
source: 019-docs-gaps-compact-header round-1/review-ui.md, finding 1
check: manual

## Symptom
A new component set its own spacing with a class of the same specificity as a
shared class it also carries (`.strip` on a `.card`). A later phone media rule
for the shared class (`.card { padding: 12px }` under `max-width: 600px`) came
after it in the stylesheet and won, so at phone width the component silently
lost its own style, exactly where it mattered most. The desktop check passed.

## How to catch it
For every new rule that overrides a shared class's property, search the
stylesheet for later rules, including inside every `@media` block, that set the
same property on the shared class. Measure the computed value at each side of
every breakpoint (for example 601 and 600 px, plus 375 and 1280 px): it must be
the component's value at all of them. Fix with a rule inside the media block or
a more specific selector (`.card.strip`).
