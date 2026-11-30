stage: spec
source: 017-operations-season-launch round-1/review-code.md, finding 3; round-1/review-ux.md, finding 3
check: manual

## Symptom
Two procedures in the same runbook were each right on their own but clashed
when run in the order the owner runs them: the dry run made a release tag by
the release procedure, which used the name reserved for the launch tag, so the
launch's `git tag` would fail because the tag already existed.

## How to catch it
Walk the doc's procedures in the order the owner will run them (rehearsal,
launch, release, rollback). For each command, list what earlier steps leave
behind (tags, files, running processes, changelog entries) and check the
command still succeeds and its expected output still holds. A rehearsal must
use names and entries that the real run never needs.
