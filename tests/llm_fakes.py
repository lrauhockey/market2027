"""Fakes for the LLM tests: an HTTP session, a clock, a monotonic timer, TOML files."""
from datetime import UTC, datetime

from llm.models import load_models

NOW = datetime(2027, 1, 4, 15, 0, tzinfo=UTC)
KEYS = {
    "CLAUDE_API_KEY": "sk-ant-test-claude-key",
    "OPENAI_API_KEY": "sk-test-openai-key",
    "OPENROUTER_API_KEY": "sk-or-test-openrouter-key",
}
DEFAULT_SLOTS = {
    "claude": {"provider": "anthropic", "model": "claude-test"},
    "openai": {"provider": "openai", "model": "gpt-test"},
    "nemotron": {"provider": "openrouter", "model": "nvidia/nemotron-test"},
    "picker": {"provider": "anthropic", "model": "claude-test"},
}


def clock():
    return NOW


class FakeMonotonic:
    """Each call moves time forward by `step` seconds."""

    def __init__(self, step=0.25):
        self.now = 0.0
        self.step = step

    def __call__(self):
        self.now += self.step
        return self.now


class FakeResponse:
    def __init__(self, status_code, body=None, text=""):
        self.status_code = status_code
        self.body = body
        self.text = text

    def json(self):
        if self.body is None:
            raise ValueError("no JSON body")
        return self.body


def ok_body(url, text, input_tokens=10, output_tokens=5):
    if "anthropic" in url:
        return {
            "content": [{"type": "text", "text": text}],
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
        }
    return {
        "choices": [{"message": {"role": "assistant", "content": text}}],
        "usage": {"prompt_tokens": input_tokens, "completion_tokens": output_tokens},
    }


class FakeSession:
    """Answers each post with the next item of `replies`, or `default` when they run out.

    An item is reply text (wrapped in the provider's body format for the URL), an
    int HTTP status, an exception to raise, or a FakeResponse.
    """

    def __init__(self, *replies, default='{"ok": true}', tokens=(10, 5)):
        self.replies = list(replies)
        self.default = default
        self.tokens = tokens
        self.calls = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        item = self.replies.pop(0) if self.replies else self.default
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, FakeResponse):
            return item
        if isinstance(item, int):
            return FakeResponse(item, {"error": {"message": "fake error"}}, '{"error": "fake error"}')
        return FakeResponse(200, ok_body(url, item, *self.tokens))


def toml_text(slots=None, timeout_seconds=120, max_output_tokens=4096):
    """TOML for config/models.toml; `slots` overrides DEFAULT_SLOTS by name."""
    merged = dict(DEFAULT_SLOTS)
    merged.update(slots or {})
    lines = [f"timeout_seconds = {_value(timeout_seconds)}", f"max_output_tokens = {_value(max_output_tokens)}"]
    for name, table in merged.items():
        if table is None:
            continue
        table = dict(table)
        backup = table.pop("backup", None)
        lines.append(f"[slots.{name}]")
        lines += [f"{key} = {_value(value)}" for key, value in table.items()]
        if backup is not None:
            lines.append(f"[slots.{name}.backup]")
            lines += [f"{key} = {_value(value)}" for key, value in backup.items()]
    return "\n".join(lines) + "\n"


def _value(value):
    if isinstance(value, str):
        return '"' + value + '"'
    return repr(value).lower() if isinstance(value, bool) else repr(value)


def write_models(path, slots=None, **top):
    path.write_text(toml_text(slots, **top))
    return path


def models(tmp_path, slots=None, **top):
    return load_models(write_models(tmp_path / "models.toml", slots, **top))
