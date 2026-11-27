"""Ping every configured model with the real keys.

Run from the repo root: venv/bin/python scripts/ping_models.py
Sends one request to each slot's primary and to each configured backup (no
retry, no fallback), asking for {"ok": true}. Writes no file and no database.
Exit status 0 when every model answered ok, 1 otherwise.
"""
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import requests

from llm.client import LLMClient
from llm.models import load_models

SYSTEM = "You are a health check. Reply with JSON only."
PROMPT = 'Reply with exactly this JSON object and nothing else: {"ok": true}'


def check_ok(data):
    if data != {"ok": True}:
        raise ValueError(f"expected {{\"ok\": true}}, got {data!r}")


def ping(models, keys, session, out=print, monotonic=None):
    """Ping each model once. Returns the exit status."""
    client = LLMClient(models, keys=keys, session=session, monotonic=monotonic)
    all_ok = True
    for name, slot in models.slots.items():
        targets = [("primary", slot.primary)]
        if slot.backup is not None:
            targets.append(("backup", slot.backup))
        for role, spec in targets:
            attempt = client.try_model(name, spec, SYSTEM, PROMPT, check_ok, "ping",
                                       used_backup=role == "backup")
            all_ok = all_ok and attempt.outcome == "ok"
            line = (f"{name} {role} {spec.provider} {spec.model}: {attempt.outcome}"
                    f" {attempt.latency_ms} ms, tokens {attempt.input_tokens} in"
                    f" / {attempt.output_tokens} out")
            if attempt.error is not None:
                # One line per model, even when an error body spans several lines.
                line += f" ({' '.join(str(attempt.error).split())})"
            out(line)
    return 0 if all_ok else 1


def main():
    # The summary lines say it all; keep the llm warnings off stderr.
    logging.getLogger("llm").addHandler(logging.NullHandler())
    models = load_models(ROOT / "config" / "models.toml")
    return ping(models, None, requests.Session())


if __name__ == "__main__":
    sys.exit(main())
