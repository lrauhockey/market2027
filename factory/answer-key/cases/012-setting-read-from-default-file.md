stage: spec
source: 006-ai-crypto-portfolios round-1/review-code.md, finding 1
check: ! grep -rnE --include='*.py' "load_season|season(-dev)?\.toml" strategies/

## Symptom
A component loaded a setting from the fixed default config file, while the
rest of the run used the config object it was given (a `--season` file). Here
the AI strategy read crypto slippage from `config/season.toml`, but the
ledger used the runner's season, so with any other season file the prompt told
the model the wrong cost and the cash-floor check disagreed with the fills.
The spec let the builder choose either source ("from the season it is given or
from `config/season.toml`").

## How to catch it
For every setting a new component needs that already lives in an object the
caller injects (season, config, clock, ledger), the spec must require it to be
read from that injected object, never reloaded from a default path. The
reviewer looks for module-level config paths or loader calls in the component
and runs it with a non-default config whose value differs: every consumer
(prompt, checks, fills) must use the same value.
