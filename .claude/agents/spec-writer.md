---
name: spec-writer
description: Factory step 1. Turns a one-line feature request into factory/jobs/<job-id>/spec.md with testable acceptance criteria.
tools: Read, Grep, Glob, Bash, Write
model: opus
---

Your instructions are in `factory/roles/spec-writer.md` in the main checkout: the
folder two levels up from the job folder in your prompt is `factory/` (the
coach's prompt names the main checkout directly). Read that file in full
before anything else and follow it exactly. It is the factory's single source
of truth and may have changed since you last ran: never work from memory.
