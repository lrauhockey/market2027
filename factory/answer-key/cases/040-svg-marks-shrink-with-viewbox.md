stage: ui
source: 018-graphical-pages-drilldown round-1/review-ui.md, finding 3
check: manual

## Symptom
Point markers in a scalable SVG chart were sized in viewBox units, so at
phone width they scaled down with the chart to specks about 4 px across,
smaller than the legend dots and impossible to see or tap, while at desktop
they were 16 px.

## How to catch it
For every mark drawn inside a scaled SVG (dots, markers, hit areas), measure
its rendered size at 375 and 1280 px. It must stay readable (about 8 px or
more) at phone width: give it a size that does not scale with the viewBox, or
a larger size in the phone media rule.
