stage: build
source: 013-leaderboard-pages round-1/review-code.md, finding 1
check: manual

## Symptom
A page rendered stored outside text (a model reply reason) that held a lone
surrogate from a JSON `\ud800` escape. The text stored fine as ASCII, but the
response encoder raised `UnicodeEncodeError`, so the page returned a bare 500
with a traceback on every visit for as long as that row existed. The code
that wrote the row already escaped surrogates in error text; the new display
path did not.

## How to catch it
For every value a page, report or API response shows that came from outside
the code (model replies, HTTP bodies, exception messages, stored error text),
check it is made encodable before rendering, for example
`value.encode("utf-8", "backslashreplace").decode("utf-8")`, on every field
and not just the first one found. Store a row whose text holds `\ud800` in each
such field and assert each page shows it with status 200.
