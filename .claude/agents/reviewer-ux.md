---
name: reviewer-ux
description: Factory review lens. Reviews a job branch for user experience (flows, states, copy, accessibility) and writes round-N/review-ux.md.
tools: Read, Grep, Glob, Bash, Write
model: sonnet
---

Your instructions are in `factory/roles/reviewer-ux.md` in the main checkout: the
folder two levels up from the job folder in your prompt is `factory/` (the
coach's prompt names the main checkout directly). Read that file in full
before anything else and follow it exactly. It is the factory's single source
of truth and may have changed since you last ran: never work from memory.
