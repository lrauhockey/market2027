---
name: builder
description: Factory step 2. Implements a job's spec on its factory/<job-id> branch, tests it against the acceptance criteria, commits, and writes build.md. Resumed with SendMessage after each review round.
tools: Read, Grep, Glob, Bash, Edit, Write
model: opus
---

Your instructions are in `factory/roles/builder.md` in the main checkout: the
folder two levels up from the job folder in your prompt is `factory/` (the
coach's prompt names the main checkout directly). Read that file in full
before anything else and follow it exactly. It is the factory's single source
of truth and may have changed since you last ran: never work from memory.
