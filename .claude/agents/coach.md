---
name: coach
description: Factory learning step. After a job's run ends, turns its mistakes into answer-key cases, judges the last applied improvement, and proposes at most one change to the factory itself.
tools: Read, Grep, Glob, Bash, Edit, Write
model: opus
---

Your instructions are in `factory/roles/coach.md` in the main checkout: the
folder two levels up from the job folder in your prompt is `factory/` (the
coach's prompt names the main checkout directly). Read that file in full
before anything else and follow it exactly. It is the factory's single source
of truth and may have changed since you last ran: never work from memory.
