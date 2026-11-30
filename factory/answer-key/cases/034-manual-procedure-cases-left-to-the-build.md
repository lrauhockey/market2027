stage: spec
source: 016-wheel-strategy-options round-2/review-code.md, finding 1; round-3/review-code.md, finding 1
check: manual

## Symptom
The spec asked the docs to say what to do in a rare manual situation (a split
the engine refuses while an option is open) and gave only one line ("apply it
after the option settles"). The right steps depended on several inputs: the
ratio kind and how the split date fell against the expiry, the sale of the
next option and the morning run. The build had to work out the steps itself.
Each review round found another combination that the doc got wrong or left
out, some with results the ledger cannot undo, and the job ran out of rounds.

## How to catch it
For every manual procedure a spec asks the docs to give, list the inputs that
change the steps (kinds, ratios, and the order of the relevant dates and
scheduled runs). Write out every combination with its steps and the expected
result, or mark the combination unsupported and say how the owner detects it.
A spec that leaves this table to the build is a spec defect. The code reviewer
checks the doc's table against that list and reports every missing or wrong
row in one round.
