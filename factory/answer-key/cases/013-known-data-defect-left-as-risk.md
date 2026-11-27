stage: spec
source: 006-ai-crypto-portfolios rework-1.md, item 3
check: manual

## Symptom
The spec knew from the repo's own docs that the data the feature depends on
was usually unusable: `docs/DATA.md` measured crypto last trades 4 to 87
minutes old against a 300-second stale limit, so most orders and stop sells
would be rejected. It listed this under "Risk for the human" and called the fix
"outside this story". The human asked for the fix (price crypto from the
bid/ask midpoint) after the branch was otherwise done, and the job needed a
rework round that widened it into the market data code.

## How to catch it
For every input the feature's main path depends on (quotes, bars, a config
value, an external reply), check the repo docs and earlier measurements for
known problems with it (staleness, gaps, missing symbols). If a known problem
would make the main path fail most of the time, the spec must not leave it as
a risk. It must either fix it in scope with tests, or ask the human about it as
an open question, offering the concrete fix, before the build starts. The
reviewer asks: with today's measured data, would the feature mostly do what the
story asks? If not, and the spec only notes it as a risk, that is a defect.
