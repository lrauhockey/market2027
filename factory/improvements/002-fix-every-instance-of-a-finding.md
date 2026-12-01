status: revert-proposed
target: factory/lessons.md
scope: kit
targets: 004, 008
measure: rounds
source: coach
applied_after: 016-wheel-strategy-options

## Why
Job 005-strategy-runner needed a third round only because the round-1 fix for
New York times in the fall-back hour (`round-1/review-code.md`, finding 3) was
applied to `run_slot` and `tick` but not to `schedule.slots`, which
`round-2/review-code.md` finding 1 then reported as the same bug. Job
004-model-config-llm went the same way: untyped exceptions escaping the LLM
contract were found one review round at a time (answer-key case 004). Rounds
were 3, 5 and 3 over the last three runs.

## Expected effect
`rounds` drops to 2 or fewer over the next 3 runs, with no review finding that
repeats an earlier round's finding in another function.

## Change
### With
```
- Builds: when you fix a review finding, search the whole change for the same
  pattern (other functions taking that input, other catches of that exception,
  other places doing that conversion), fix and test each one, and list them
  under the finding in build.md.
```

## Result
revert: 3 runs after 016 (017-operations-season-launch, 018-graphical-pages-drilldown, 019-docs-gaps-compact-header). Target 004 recurred in 017; 008 did not recur in any of them. (The `measure: rounds` it also names went 3, 3, 2 over those runs, but the `targets:` rule decides.)
