---
name: factory
description: Run the self-improving software factory. Use when the user types /factory <feature>, /factory next, /factory approve <job-id>, /factory rework <job-id> <note>, or /factory improve [approve|reject|revert <id> | note "<text>"]. The session that runs it becomes the orchestrator of the spec → build → review → approve → learn loop.
---

# Factory (Claude Code)

Read `factory/playbook.md` in full and follow it. It is the factory's single
source of truth and the coach may have changed it since your last run, so
never work from memory. This file only says how Claude Code carries it out.

- **Runtime**: write `"runtime": "claude-code"` in `job.json` and metrics.
- **Running a role** means spawning the subagent of the same name with the
  Agent tool (`subagent_type: "<role>"`) and the prompt the playbook gives.
  Each subagent reads its own `factory/roles/<role>.md`.
- **Builder**: spawn it with the name `builder-<job-id>`. To resume it after a
  review round, send the playbook's resume message with `SendMessage` to
  `builder-<job-id>`. For a rework, spawn a fresh one with the same name.
- **Review round**: spawn all four reviewers **in one message**, so they run in
  parallel, then wait for all four.
- **Coach**: spawn `coach` once per run, at **Run ends**, after the metrics
  line is written.
