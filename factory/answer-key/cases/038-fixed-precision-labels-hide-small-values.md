stage: build
source: 018-graphical-pages-drilldown round-1/review-code.md, finding 1
check: manual

## Symptom
A chart formatted its axis ticks, tooltip and low/high values with the app's
cent money format, but the values it plots can be far below a dollar (a
sub-dollar crypto price). Ticks 0.005 apart got repeated labels (`$0.16`,
`$0.16`), a tick read as a different value, and the tooltip disagreed with the
exact price shown in the table beside it.

## How to catch it
For every new label or tooltip that formats a number with a fixed precision,
find the smallest value and the smallest step the data can really have (look
at the configured universe or inputs, not the sample data). Render the chart
with such values: every tick label must be distinct and equal its tick, and a
value shown in two places must read the same in both.
