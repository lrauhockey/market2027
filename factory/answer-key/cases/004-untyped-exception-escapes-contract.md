stage: build
source: 004-model-config-llm round-1/review-code.md, finding 3; round-2/review-code.md, finding 1
check: manual

## Symptom
A module promised that every failure surfaces as its own error type (so a
caller can catch one base class and carry on), but some inputs raised other
exceptions straight through: `decimal.InvalidOperation` and `RecursionError`
from JSON parsing, `UnicodeEncodeError` from an HTTP library writing a header.
They skipped the logging and recording code, lost the paid result and would
crash the caller. Each was found one review round at a time.

## How to catch it
For each call into a parser or library inside the contract (`json.loads`,
`response.json()`, `session.post`, `Decimal(...)`, encoding), list what it can
raise, not just the common case: `ValueError`, `ArithmeticError`,
`RecursionError`, `UnicodeError`, the library's own base exception. Each must
be caught and turned into the typed error, still logged and recorded. Test
with a huge exponent, very deep nesting, a non-latin-1 character in a header
value and a lone surrogate, and assert only the typed error escapes.
