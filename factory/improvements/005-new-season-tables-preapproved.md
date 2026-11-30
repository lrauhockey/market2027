status: proposed
target: factory/lessons-repo.md
scope: repo
measure: escalated
source: auditor
applied_after:

## Why
The owner has accepted every new season-database table added with
`CREATE TABLE IF NOT EXISTS` and no `user_version` bump, every time it was
asked: `jobs/005-strategy-runner/rework-1.md` item 1 ("accepted, keep as is"),
`jobs/006-ai-crypto-portfolios/rework-1.md` item 1 ("accepted, keep as is"),
and jobs 004, 008 (item 1 of decision.md) and 011 (item 2) were escalated for
it and merged unchanged. It is one of the two most common reasons a job stops
for the owner (the other is a new dependency, which stays gated because each
one is different). The new question gate in `spec-writer.md` will still ask
about it before every such job. This line loosens that gate only for this one
pattern, on the evidence of the owner's own answers.

## Expected effect
Over the next 3 runs, no job stops (question or escalation) only because it adds
a new season-database table this way. Changes to existing tables or columns,
dropped tables and `user_version` bumps are still asked. No cost per run.

## Change
### With
```
- New tables in the season database, created with `CREATE TABLE IF NOT EXISTS`
  and leaving `user_version` unchanged, are already approved by the owner (jobs
  005 and 006 rework-1 item 1; jobs 004, 008 and 011 merged as escalated). Specs
  don't ask about them and approvers count this line as the owner's approval.
  Changing, dropping or renaming an existing table or column, or bumping
  `user_version`, still needs a question.
```
