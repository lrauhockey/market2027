status: applied
target: factory/roles/builder.md
scope: kit
targets: 005, 024, 026, 033
source: auditor
applied_after: 019-docs-gaps-compact-header

## Why
The builder reads only cases whose `stage:` is `build` or `all`, so it never
reads the ux, ui, code or spec cases. In job 016-wheel-strategy-options, 3 of
the 5 recurred cases were ones the builder never reads: 005 (stage ux, raw error
text in one-line output: round-1 code finding 3 and UX findings 1 and 2), 024 and
026 (stage ui: round-1 UI findings 2 and 1). Case 005 was written in job 004, 12
jobs earlier. The reviewers caught each one, but it cost a review round each
time. In the same job 033 (stage ui) came from fixing 024 at one width only.

## Expected effect
Over the next 3 runs, none of cases 005, 024, 026 or 033 recurs in a round-1
review. Cost per run: the builder reads about 20 more short case files (about
20 KB) once at the start.

## Change
### Replace
```
and follow them. Then read every file in `factory/answer-key/cases/` whose `stage:` line is `build` or `all`.
```
### With
```
and follow them. Then read every file in `factory/answer-key/cases/`, whatever
its `stage:` line: a case a reviewer is meant to catch is still a mistake you
must not make.
```
