status: proposed
target: factory/lessons.md
scope: kit
targets: 035
source: coach
applied_after:

## Why
Job 016-wheel-strategy-options escalated at the end even though all four
round-5 reviews passed. `decision.md` stopped the job only because spec
Assumptions 3, 8, 9 and 11 were tagged "Product decision", "Question for the
human" or "Flagged for the human", and no answer approved them (case 035). The
new question gate in `spec-writer.md` reads only `## Questions`, so a question
written as an Assumption still skips the gate and reaches the human only after
the build and every review round.

## Expected effect
Over the next 3 runs, no spec has an Assumption that asks for or flags
something for the user (case 035), and no job escalates only because an
Assumption was never approved.

## Change
### With
```
- Specs: an Assumption never asks the user anything. If you would tag it
  "question for the human", "product decision", "confirm" or "flagged for the
  human", move it to `## Questions` with `Recommended: <answer>`, so it is asked
  before the build and not found by the approver after it.
```
