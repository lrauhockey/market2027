stage: ux
source: 004-model-config-llm round-2/review-ux.md, finding 1
check: manual

## Symptom
A command-line report promised one line per item, but it appended raw error
text (an HTTP response body) that can hold newlines, so one item spread over
many lines and the results became hard to read. The round-1 review only tried
the happy and missing-key paths, where the text had no newlines.

## How to catch it
For every line-based output (CLI summaries, log lines, table cells), find each
value built from outside text: error bodies, exception messages, model
replies. Run the output with that text holding newlines, CRLF and tabs (an
indented JSON body, an HTML page) and check each item still prints on exactly
one line. Whitespace must be collapsed before printing.
