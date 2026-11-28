stage: build
source: 007-test-run round-2/review-code.md, finding 1; round-2/review-ux.md, finding 1
check: ! git ls-files '*.md' ':!factory/' ':!.*' | xargs awk '/^```(bash|sh|zsh|shell|console)[[:space:]]*$/{b=1;next} /^```/{b=0;next} b && /(^|[[:space:]])#/{print FILENAME": "FNR": "$0}' | grep .

## Symptom
A docs command block meant to be pasted into a terminal held `#` comments,
including a trailing comment on a command. The Mac's interactive zsh does not
treat `#` as a comment by default, so the commented command got `#` and the
words after it as arguments and failed, and the lines after it still ran (here
a `mv` of a live database ran after a failed `stop`). The bug came in with a
fix for an earlier review finding.

## How to catch it
No fenced `bash`/`sh`/`zsh`/`shell`/`console` block in the repo docs may hold a
`#` comment: explanations and conditions ("go on only once it prints ...") go in
prose between blocks. A step that must succeed before the next one (stop before
move) ends its block, so pasting one block cannot run past a failure. The
`check` command lists any such line.
