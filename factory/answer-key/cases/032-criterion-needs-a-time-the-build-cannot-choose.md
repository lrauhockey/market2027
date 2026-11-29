stage: spec
source: 016-wheel-strategy-options build.md, Blocked (acceptance criterion 18)
check: manual

## Symptom
An acceptance criterion could only be met at a certain wall-clock time (a live
data probe "during market hours on a trading day"). The spec gave no rule for
a build that runs outside that window. The build ran on a weekend, so it
finished every other criterion and still ended `STATUS: BLOCKED`. The probe
measured weekend quote ages, which mean nothing for the criterion.

## How to catch it
For every acceptance criterion, ask whether it depends on when the build runs:
market hours, a trading day, a scheduled job, a nightly feed or an outside
service window. The factory starts builds at any time, so such a criterion must
say what a build outside the window does. Either:
- the build runs what it can now, records the results as provisional, and
  leaves the timed run as a named follow-up for the human that does not block
  review; or
- the spec says the job must start inside the window, and why.

A timed criterion with no rule for runs outside its window is a spec defect.
