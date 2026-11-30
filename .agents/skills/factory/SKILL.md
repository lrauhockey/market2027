---
name: factory
description: Run the self-improving software factory. Use when the user types /factory <feature>, /factory next, /factory answer <job-id> <answers>, /factory approve <job-id>, /factory rework <job-id> <note>, /factory audit, or /factory improve [approve|reject|revert <id> | note "<text>"]. This conversation becomes the orchestrator of the spec → build → review → approve → learn loop and plays every role in turn.
---

# Factory (Antigravity)

Read `factory/playbook.md` in full and follow it. It is the factory's single
source of truth and the coach may have changed it since your last run, so
never work from memory. This file only says how Antigravity carries it out.

- **Runtime**: write `"runtime": "antigravity"` in `job.json` and metrics.
- **Running a role**: there are no separate subagents, so you play each role
  yourself, one at a time:
  1. Say `▶ <role>` so the user can follow along.
  2. Read `factory/roles/<role>.md` in full. For as long as you play the role,
     those are your only instructions, and the playbook's prompt for it is your
     input.
  3. Do exactly what it says and write exactly the file it says, then check
     the file exists and its first line is what the playbook expects.
  4. Step back out to orchestrator and continue the playbook.
- **Stay honest across roles.** When you review or approve, judge only from the
  files, the diff and what you run or see, as if someone else built it. Don't
  give the build credit for what you meant to do as builder. When you build,
  don't soften the work to get past the review you know is coming.
- **Review round**: run the reviewers one after another, in this order:
  security, ux, ui, code, then any added reviewers. Write each verdict to `job.json` as soon as its file
  exists.
- **Resuming the builder** means playing `builder` again with the playbook's
  resume message as input. Re-read `build.md` and the round's reviews first.
- **Browser**: where a role says `agent-browser`, use Antigravity's built-in
  browser instead, on the role's port, without signing in or submitting forms.
- **Shell**: run every command for the job from its worktree
  (`cd <worktree> && …`); you stay in the main checkout between commands.
