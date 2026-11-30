stage: spec
source: 016-wheel-strategy-options decision.md, "For the human" (Assumptions 3, 8, 9 and 11)
check: manual

## Symptom
The spec wrote decisions only the user can make as Assumptions tagged
"Product decision", "Question for the human" or "Flagged for the human", and
had no Questions section. Nothing asked the user before the build. The branch
was built on those guesses, and after five review rounds with every review
passing, the approver still had to escalate because nobody had approved them.

## How to catch it
Read every Assumption in the spec. If one asks for the user's confirmation,
flags something for the user, or is a product, business, data-source-quality
or known-limitation choice the approver would escalate, it is a question. It
must be under `## Questions` with `Recommended: <answer>`, so the question gate
asks it before the build. An Assumption that hedges ("the human may prefer",
"confirm that this is acceptable") is a spec defect. So is a spec with no
`## Questions` section.
