stage: approve
source: 004-model-config-llm rework-1.md
check: git merge-tree --write-tree main HEAD >/dev/null

## Symptom
A job branch that waited for a human stopped merging cleanly because another
job merged into the base branch first and changed the same shared files
(`config.py`, `.env.example`, `README.md`, `AGENTS.md`, `requirements.txt`).
The human had to send it back with a rework note just to merge the base in and
keep both sets of settings and docs.

## How to catch it
Before deciding, and again before handing a branch to the human, run
`git merge-tree --write-tree <base> <branch>` against the current base, not
the base the job started from. If it reports conflicts, the branch is not
ready: send it back to merge the base and keep both sides of every shared
settings and docs file, rather than escalating a branch that cannot merge.
