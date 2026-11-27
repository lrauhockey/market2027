"""Typed LLM errors. Callers catch LLMError and skip the run."""


class LLMError(Exception):
    """Base class for every LLM failure."""


class UnknownSlotError(LLMError):
    """The slot is not in config/models.toml."""


class MissingKeyError(LLMError):
    """The provider's API key is empty; no request was sent."""


class LLMTimeoutError(LLMError):
    """The request took longer than timeout_seconds."""


class ProviderError(LLMError):
    """Network error, non-2xx status, or a response body missing expected fields."""

    def __init__(self, message, retryable):
        super().__init__(message)
        self.retryable = retryable


class InvalidReplyError(LLMError):
    """The reply is not a JSON object, or validate() rejected it."""

    def __init__(self, message, outcome):
        super().__init__(message)
        self.outcome = outcome  # "invalid_json" or "invalid_reply"
