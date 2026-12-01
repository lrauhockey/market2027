stage: ux
source: 018-graphical-pages-drilldown round-1/review-ux.md, finding 2
check: manual

## Symptom
A hover tooltip opened on touch and keyboard focus but closed only on mouse
leave or Escape. On a phone, a tap elsewhere left it open over the content,
and a finger starting a scroll over the chart opened it; a keyboard user who
tabbed away also left it showing.

## How to catch it
For every popup, tooltip or overlay, open it with a mouse, a touch (device
emulation) and the keyboard, then close it the way each user would: a tap
outside, tabbing away (blur) and Escape. Each must close it.
