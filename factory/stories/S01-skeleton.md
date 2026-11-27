# S01 App skeleton

Depends on: nothing. Read first: `docs/PLAN.md`, `docs/design.md`.

## Story
As the owner I want a running, tested, empty app so that every later story has a base.

## Requirements
1. `app.py` with `create_app()`, `--port` (default 5080), bound to 127.0.0.1.
2. `config.py` and `.env.example` as AGENTS.md describes.
3. `requirements.txt` pinned, including Flask, python-dotenv, pytest and ruff.
4. `static/css/base.css` with the tokens from `docs/design.md`, and a base template with a home page saying the season has not started.
5. The folder layout in PLAN section 6, creating only what this story uses.
6. `check_python.py` in the root printing the interpreter path, and a `README.md` with setup and run commands.
7. `.gitignore` covers venv, `.env`, `data/`, logs and caches.

## Acceptance criteria
1. A fresh checkout runs the AGENTS.md setup, tests, build and lint without errors.
2. The home page returns 200 and is dark themed using CSS variables only.
3. `check_python.py` prints a path inside `venv/`.
4. `venv/bin/python -m pytest` passes with no network access or API keys.

## Out of scope
- Any ledger, data or strategy code.
