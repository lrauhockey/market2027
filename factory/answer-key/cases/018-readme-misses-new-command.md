stage: build
source: 008-valuation-benchmark-metrics round-1/review-code.md, finding 3
check: for f in scripts/*.py worker.py; do grep -qF "$f" README.md || { echo "README.md misses $f"; exit 1; }; done; for c in $(sed -n "s/.*add_parser(\"\([^\"]*\)\".*/\1/p" scripts/*.py); do grep -qw -- "$c" README.md || { echo "README.md misses command $c"; exit 1; }; done

## Symptom
A change added a new command-line subcommand and its docs page and updated
AGENTS.md, but left the README's Commands list naming only the old
subcommands, so the user's own entry point did not show the new command.

## How to catch it
Every script under `scripts/`, `worker.py` and every `add_parser` subcommand
name must appear in `README.md`, and a new docs page a command depends on is
linked from there. The `check` command lists any script or subcommand missing
from the README.
