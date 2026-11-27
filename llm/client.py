"""The one LLM interface: complete_json(slot, ...) returns a validated JSON object.

For each model of the slot (its primary, then its own backup if configured) a
call makes one attempt and at most one retry. There is no other chain, default
model or cross-company fallback. Every attempt is logged on the `llm` logger and,
when a UsageStore is given, stored with its prompt and raw reply.
"""
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

import requests

from llm import providers
from llm.errors import (
    InvalidReplyError,
    LLMError,
    LLMTimeoutError,
    MissingKeyError,
    ProviderError,
    UnknownSlotError,
)

log = logging.getLogger("llm")
FENCE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)
ERROR_CHARS = 200
OUTCOMES = {
    LLMTimeoutError: "timeout",
    ProviderError: "provider_error",
    MissingKeyError: "missing_key",
}


@dataclass(frozen=True)
class LLMResult:
    data: dict
    slot: str
    provider: str
    model: str
    used_backup: bool
    input_tokens: int
    output_tokens: int
    latency_ms: int
    cost_usd: Decimal | None
    raw_reply: str


@dataclass(frozen=True)
class Attempt:
    """One request to one model, successful or not."""

    outcome: str
    error: LLMError | None
    data: dict | None
    input_tokens: int
    output_tokens: int
    latency_ms: int
    cost_usd: Decimal | None
    raw_reply: str | None


def parse_reply(text):
    """Parse reply text as a JSON object. Raises InvalidReplyError."""
    body = text.strip()
    fenced = FENCE.fullmatch(body)
    if fenced:
        body = fenced.group(1)
    try:
        data = json.loads(body, parse_float=Decimal, parse_constant=_refuse_constant)
    except (ValueError, ArithmeticError, RecursionError) as exc:
        # ArithmeticError: a number Decimal cannot hold; RecursionError: absurd nesting.
        raise InvalidReplyError(f"reply is not JSON: {type(exc).__name__} {exc}"[:ERROR_CHARS],
                                "invalid_json") from None
    if not isinstance(data, dict):
        raise InvalidReplyError("reply is not a JSON object", "invalid_json")
    return data


def _refuse_constant(name):
    raise ValueError(f"{name} is not allowed")


def _default_keys():
    import config

    return {
        "CLAUDE_API_KEY": config.CLAUDE_API_KEY,
        "OPENAI_API_KEY": config.OPENAI_API_KEY,
        "OPENROUTER_API_KEY": config.OPENROUTER_API_KEY,
    }


def _now_utc():
    return datetime.now(UTC)


class LLMClient:
    def __init__(self, models, keys=None, usage=None, clock=None, monotonic=None, session=None):
        self.models = models
        self.keys = _default_keys() if keys is None else keys
        self.usage = usage
        self.clock = clock or _now_utc
        self.monotonic = monotonic or time.monotonic
        self.session = session or requests.Session()

    def complete_json(self, slot, system, prompt, validate, competitor_id, run_id=None):
        if slot not in self.models.slots:
            raise UnknownSlotError(f"unknown model slot {slot!r}")
        config = self.models.slots[slot]
        chain = [(config.primary, False)]
        if config.backup is not None:
            chain.append((config.backup, True))
        number = 0
        last = None
        for spec, used_backup in chain:
            for _ in range(2):
                number += 1
                attempt = self.try_model(
                    slot, spec, system, prompt, validate, competitor_id, run_id, used_backup, number
                )
                if attempt.error is None:
                    return LLMResult(
                        data=attempt.data,
                        slot=slot,
                        provider=spec.provider,
                        model=spec.model,
                        used_backup=used_backup,
                        input_tokens=attempt.input_tokens,
                        output_tokens=attempt.output_tokens,
                        latency_ms=attempt.latency_ms,
                        cost_usd=attempt.cost_usd,
                        raw_reply=attempt.raw_reply,
                    )
                last = attempt.error
                if not _retryable(last):
                    break
        raise last

    def try_model(self, slot, spec, system, prompt, validate, competitor_id,
                  run_id=None, used_backup=False, number=1):
        """Send one request to `spec` (no retry), validate the reply, log and store it."""
        key = self.keys.get(providers.KEY_NAMES[spec.provider], "")
        started_at = self.clock()
        input_tokens = output_tokens = latency_ms = 0
        reply = None
        data = None
        try:
            if not key:
                raise MissingKeyError(f"{providers.KEY_NAMES[spec.provider]} is empty")
            start = self.monotonic()
            try:
                answer = providers.send(
                    self.session, spec, key, system, prompt,
                    self.models.max_output_tokens, self.models.timeout_seconds,
                )
            finally:
                latency_ms = round((self.monotonic() - start) * 1000)
            reply = answer.text
            input_tokens, output_tokens = answer.input_tokens, answer.output_tokens
            data = parse_reply(reply)
            try:
                validate(data)
            except Exception as exc:  # noqa: BLE001 - any rejection means an invalid reply
                raise InvalidReplyError(
                    f"reply rejected by validate: {exc}"[:ERROR_CHARS], "invalid_reply"
                ) from None
            error = None
            outcome = "ok"
        except LLMError as exc:
            error = exc
            outcome = exc.outcome if isinstance(exc, InvalidReplyError) else OUTCOMES[type(exc)]
            data = None
        cost = spec.cost(input_tokens, output_tokens)
        attempt = Attempt(outcome, error, data, input_tokens, output_tokens, latency_ms, cost, reply)
        self._report(slot, spec, used_backup, number, competitor_id, run_id, system, prompt,
                     attempt, started_at)
        return attempt

    def _report(self, slot, spec, used_backup, number, competitor_id, run_id, system, prompt,
                attempt, started_at):
        error = None
        if attempt.error:
            # backslashreplace: a lone surrogate from validate's message cannot go into SQLite.
            error = str(attempt.error).encode("utf-8", "backslashreplace").decode("utf-8")
        log.log(
            logging.INFO if attempt.error is None else logging.WARNING,
            "llm call at=%s slot=%s provider=%s model=%s backup=%s attempt=%d competitor=%s run=%s"
            " input_tokens=%d output_tokens=%d latency_ms=%d cost_usd=%s outcome=%s error=%s",
            started_at.astimezone(UTC).isoformat(), slot, spec.provider, spec.model, used_backup,
            number, competitor_id, run_id, attempt.input_tokens, attempt.output_tokens,
            attempt.latency_ms, attempt.cost_usd, attempt.outcome,
            # One record per line: outside text such as an error body may hold newlines.
            " ".join(error.split()) if error else None,
        )
        if self.usage is not None:
            self.usage.record(
                competitor_id=competitor_id,
                run_id=run_id,
                slot=slot,
                provider=spec.provider,
                model=spec.model,
                used_backup=used_backup,
                attempt=number,
                outcome=attempt.outcome,
                error=error,
                input_tokens=attempt.input_tokens,
                output_tokens=attempt.output_tokens,
                latency_ms=attempt.latency_ms,
                cost_usd=attempt.cost_usd,
                system_prompt=system,
                prompt=prompt,
                reply=attempt.raw_reply,
            )


def _retryable(error):
    if isinstance(error, (LLMTimeoutError, InvalidReplyError)):
        return True
    if isinstance(error, ProviderError):
        return error.retryable
    return False
