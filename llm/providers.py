"""Provider adapters: one HTTPS request per call, plain requests, no vendor SDKs.

Each adapter sends the same system prompt and user prompt, with no JSON mode or
tools, and returns the reply text and the token counts the provider reported.
"""
from dataclasses import dataclass

import requests

from llm.errors import LLMTimeoutError, ProviderError

# Fixed in code: which environment key each provider uses.
KEY_NAMES = {
    "anthropic": "CLAUDE_API_KEY",
    "openai": "OPENAI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
}
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
ERROR_TEXT_CHARS = 200


@dataclass(frozen=True)
class Reply:
    text: str
    input_tokens: int
    output_tokens: int


def send(session, spec, key, system, prompt, max_tokens, timeout):
    """Send one request for `spec`. Raises LLMTimeoutError or ProviderError."""
    if spec.provider == "anthropic":
        url = ANTHROPIC_URL
        headers = {"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION}
        body = {
            "model": spec.model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": prompt}],
        }
        parse = _parse_anthropic
    else:
        url = OPENAI_URL if spec.provider == "openai" else OPENROUTER_URL
        headers = {"Authorization": f"Bearer {key}"}
        # max_completion_tokens: OpenAI's reasoning models reject max_tokens; OpenRouter accepts it too.
        body = {
            "model": spec.model,
            "max_completion_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
        }
        parse = _parse_chat
    try:
        response = session.post(url, headers=headers, json=body, timeout=timeout)
    except requests.Timeout:
        raise LLMTimeoutError(f"{spec.provider} {spec.model}: no reply within {timeout}s") from None
    except requests.RequestException as exc:
        # Only the type: the exception text can hold header values, the key among them.
        raise ProviderError(f"{spec.provider} {spec.model}: network error {type(exc).__name__}", True) from None
    except UnicodeError as exc:
        # A key with a non-latin-1 character cannot go in a header; a retry cannot fix it.
        raise ProviderError(f"{spec.provider} {spec.model}: request not sent ({type(exc).__name__})", False) from None
    status = response.status_code
    if not 200 <= status < 300:
        retryable = status == 429 or status >= 500
        text = _clean(str(response.text), key)[:ERROR_TEXT_CHARS]
        raise ProviderError(f"{spec.provider} {spec.model}: HTTP {status} {text}", retryable)
    try:
        return parse(response.json())
    except (ValueError, KeyError, IndexError, TypeError, RecursionError) as exc:
        raise ProviderError(f"{spec.provider} {spec.model}: unexpected response body ({type(exc).__name__})", False) from None


def _parse_anthropic(data):
    text = "".join(block["text"] for block in data["content"] if block["type"] == "text")
    usage = data["usage"]
    return Reply(_storable(text), _tokens(usage["input_tokens"]), _tokens(usage["output_tokens"]))


def _parse_chat(data):
    text = data["choices"][0]["message"]["content"]
    if not isinstance(text, str):
        raise TypeError("content is not text")
    usage = data["usage"]
    return Reply(_storable(text), _tokens(usage["prompt_tokens"]), _tokens(usage["completion_tokens"]))


def _storable(text):
    text.encode("utf-8")  # a lone surrogate raises UnicodeEncodeError, a ValueError
    return text


def _tokens(value):
    if type(value) is not int or value < 0:
        raise TypeError("token count is not a non-negative integer")
    return value


def _clean(text, key):
    """Keep the API key out of every error message."""
    return text.replace(key, "***") if key else text
