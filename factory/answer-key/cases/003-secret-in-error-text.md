stage: build
source: 004-model-config-llm round-1/review-code.md, findings 1 and 2
check: manual

## Symptom
A secret (API key, token, password) reached an exception message, a log line
or a stored error column through error text, even though the code tried to
scrub it. The scrub ran after the text was truncated, so a secret across the
cut kept its prefix, or the error came from a library exception whose text
shows the secret in another form (`repr` with escaped `\n`, a quoted header
value), so a plain string replace missed it.

## How to catch it
Find every place where error text from outside the code (an HTTP response
body, `str(exc)` of a library exception) goes into a message, a log or a row.
Scrubbing must run before any truncation. Prefer not to embed `str(exc)` from
libraries that handle the secret at all: name the exception type instead. Test
with a secret placed across the truncation boundary, and with a secret holding
a trailing newline or leading whitespace raised through the real library
(network stubbed), and assert the secret appears in no message, log record or
row.
