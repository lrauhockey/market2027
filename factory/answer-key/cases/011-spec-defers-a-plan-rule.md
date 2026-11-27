stage: spec
source: 005-strategy-runner rework-1.md, item 5
check: manual

## Symptom
The spec added a path that breaks a rule in `docs/PLAN.md` and deferred the
guard to a later story: the manual run command could place real (filled)
trades, although the contest rules say no manual trades, with a note that
"only `--dry-run` should be used" until S16/S17. The human required the
command to be dry-run only, costing a rework round.

## How to catch it
For every new entry point the spec adds (command, route, function), check it
against each rule in `docs/PLAN.md` (no manual trades, no broker orders,
fairness rules). If the entry point could break a rule, the spec must make it
impossible now (refuse the call, drop the parameter) and require a test that
the forbidden action is refused and changes nothing; "should only be used
with" or "a guard belongs with a later story" is a defect. The reviewer tries
the forbidden action through every entry point.
