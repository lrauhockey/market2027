# Lessons (any repo)

Rules the factory has learned that apply to every repo. Every role reads this
file before it starts. Lines are added through `/factory improve` and come back
to the template with `sync-back.sh`. Keep each one short and testable.

- Specs: when an input must pass a check on one path (positive, finite,
  matching id), require the same check on every other path that takes it. When
  records are keyed by some fields, say what happens when a request matches the
  key but differs in another field that changes its meaning (include it in the
  key or reject it).
- Builds: when you fix a review finding, search the whole change for the same
  pattern (other functions taking that input, other catches of that exception,
  other places doing that conversion), fix and test each one, and list them
  under the finding in build.md.
