status: proposed
target: factory/lessons.md
scope: kit
targets: 015, 036, 037
source: coach
applied_after:

## Why
Job 017-operations-season-launch needed a second round for four runbook
defects that all started in `spec.md` R7 and R5 item 17: the launch-morning
next runs and the "slots of the gap are recorded `missed`" contradicted R4 and
the 15-minute rule, the dry run took the launch tag name, and the rollback
started the app without stopping it (`round-1/review-code.md` findings 1-4,
`round-1/review-ux.md` findings 1-4; cases 015, 036, 037). Case 015 also
recurred in job 016. Proposal 003 covers edge-case combinations in a manual
procedure, not expected results or the order procedures run in.

## Expected effect
Over the next 3 runs, no review finds a doc step whose expected result
contradicts the code, or a procedure that fails because of what an earlier one
left (cases 015, 036, 037).

## Change
### With
```
- Specs: for every expected result a doc step must state (what a page,
  command or log shows), name the code or doc rule that produces it and check
  they agree. Walk the procedures in the order the owner runs them (rehearsal,
  launch, release, rollback) and check each command still succeeds given what
  earlier steps left (tags, files, running processes).
```
