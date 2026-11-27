#!/usr/bin/env bash
# Run every answer-key case that has a runnable `check:` command.
# Usage: run.sh <worktree>   (default: the current directory)
# Each check runs from the worktree root; exit code 0 means PASS.
# Exits 1 if any check fails.
set -u

cases_dir="$(cd "$(dirname "$0")" && pwd)/cases"
worktree="$(cd "${1:-.}" && pwd)" || { echo "no such worktree: ${1:-}" >&2; exit 2; }

fail=0 ran=0 manual=0
for case in "$cases_dir"/*.md; do
  [ -e "$case" ] || continue
  id="$(basename "$case" .md)"
  check="$(sed -n 's/^check:[[:space:]]*//p' "$case" | head -n 1)"
  if [ -z "$check" ] || [ "$check" = "manual" ]; then
    manual=$((manual + 1))
    continue
  fi
  ran=$((ran + 1))
  if output="$(cd "$worktree" && sh -c "$check" 2>&1)"; then
    echo "PASS $id"
  else
    echo "FAIL $id: $check"
    [ -n "$output" ] && printf '%s\n' "$output" | head -n 20 | sed 's/^/    /'
    fail=$((fail + 1))
  fi
done

echo "answer key: $ran run, $fail failed, $manual manual"
[ "$fail" -eq 0 ]
