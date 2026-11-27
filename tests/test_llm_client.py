import logging
from decimal import Decimal

import pytest
import requests
from llm_fakes import (
    KEYS,
    FakeMonotonic,
    FakeResponse,
    FakeSession,
    clock,
    models,
    write_models,
)

from llm.client import LLMClient
from llm.errors import (
    InvalidReplyError,
    LLMError,
    LLMTimeoutError,
    MissingKeyError,
    ProviderError,
    UnknownSlotError,
)
from llm.models import load_models
from llm.usage import UsageStore

ANTHROPIC = "https://api.anthropic.com/v1/messages"
OPENAI = "https://api.openai.com/v1/chat/completions"
OPENROUTER = "https://openrouter.ai/api/v1/chat/completions"
COMPETITOR = "ai-claude-stocks"


def accept(data):
    return None


def needs_ok(data):
    if data.get("ok") is not True:
        raise ValueError("ok must be true")


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "usage.db"
    path.touch()
    usage = UsageStore(path, clock)
    yield usage
    usage.close()


def client(loaded, session, store=None, keys=KEYS):
    return LLMClient(loaded, keys=keys, usage=store, clock=clock, monotonic=FakeMonotonic(), session=session)


def call(llm, slot="claude", validate=accept, run_id="run-1"):
    return llm.complete_json(slot, "system text", "prompt text", validate, COMPETITOR, run_id)


# ---- configuration decides provider and model (AC1) ----

def test_changing_only_the_toml_changes_provider_and_model(tmp_path, store):
    path = tmp_path / "models.toml"
    cases = [
        ({"provider": "anthropic", "model": "model-a"}, ANTHROPIC),
        ({"provider": "openai", "model": "model-b"}, OPENAI),
        ({"provider": "openrouter", "model": "nvidia/model-c"}, OPENROUTER),
    ]
    for table, url in cases:
        write_models(path, {"claude": table})
        session = FakeSession()
        result = call(client(load_models(path), session, store))
        assert [c["url"] for c in session.calls] == [url]
        assert session.calls[0]["json"]["model"] == table["model"]
        assert (result.provider, result.model) == (table["provider"], table["model"])
    rows = store.calls(COMPETITOR)
    assert [(r["provider"], r["model"]) for r in rows] == [
        ("anthropic", "model-a"), ("openai", "model-b"), ("openrouter", "nvidia/model-c"),
    ]


def test_anthropic_request_shape(tmp_path):
    session = FakeSession()
    call(client(models(tmp_path), session))
    sent = session.calls[0]
    assert sent["headers"]["x-api-key"] == KEYS["CLAUDE_API_KEY"]
    assert "anthropic-version" in sent["headers"]
    assert sent["json"] == {
        "model": "claude-test",
        "max_tokens": 4096,
        "system": "system text",
        "messages": [{"role": "user", "content": "prompt text"}],
    }


@pytest.mark.parametrize(("slot", "key"), [("openai", "OPENAI_API_KEY"), ("nemotron", "OPENROUTER_API_KEY")])
def test_chat_request_shape(tmp_path, slot, key):
    session = FakeSession()
    call(client(models(tmp_path), session), slot)
    sent = session.calls[0]
    assert sent["headers"] == {"Authorization": f"Bearer {KEYS[key]}"}
    assert sent["json"]["max_completion_tokens"] == 4096
    assert sent["json"]["messages"] == [
        {"role": "system", "content": "system text"},
        {"role": "user", "content": "prompt text"},
    ]
    assert "temperature" not in sent["json"]
    assert "response_format" not in sent["json"]


def test_anthropic_reply_text_is_the_concatenated_text_blocks(tmp_path):
    body = {
        "content": [{"type": "text", "text": '{"a": '}, {"type": "thinking", "thinking": "x"},
                    {"type": "text", "text": "1}"}],
        "usage": {"input_tokens": 3, "output_tokens": 4},
    }
    result = call(client(models(tmp_path), FakeSession(FakeResponse(200, body))))
    assert result.data == {"a": 1}
    assert (result.input_tokens, result.output_tokens) == (3, 4)


def test_unknown_slot(tmp_path):
    session = FakeSession()
    with pytest.raises(UnknownSlotError):
        call(client(models(tmp_path), session), "gemini")
    assert session.calls == []


# ---- JSON parsing and validation (AC3) ----

@pytest.mark.parametrize(("reply", "outcome", "validate"), [
    ("not json", "invalid_json", accept),
    ("[1, 2]", "invalid_json", accept),
    ('{"x": NaN}', "invalid_json", accept),
    ('{"x": Infinity}', "invalid_json", accept),
    ('{"x": -Infinity}', "invalid_json", accept),
    ('{"ok": false}', "invalid_reply", needs_ok),
    ('{"x": 1e9999999999999999999}', "invalid_json", accept),
    ('{"x": ' + "[" * 100000 + "]" * 100000 + "}", "invalid_json", accept),
])
def test_invalid_reply_is_retried_once_then_raises(tmp_path, store, reply, outcome, validate):
    session = FakeSession(default=reply)
    with pytest.raises(InvalidReplyError):
        call(client(models(tmp_path), session, store), validate=validate)
    assert len(session.calls) == 2
    rows = store.calls(COMPETITOR)
    assert [(r["attempt"], r["outcome"], r["reply"]) for r in rows] == [(1, outcome, reply), (2, outcome, reply)]
    assert all(r["input_tokens"] == 10 and r["output_tokens"] == 5 for r in rows)


def test_invalid_then_valid_reply_succeeds_on_retry(tmp_path, store):
    session = FakeSession("not json", '{"ok": true}')
    result = call(client(models(tmp_path), session, store), validate=needs_ok)
    assert result.data == {"ok": True}
    assert [r["outcome"] for r in store.calls(COMPETITOR)] == ["invalid_json", "ok"]


@pytest.mark.parametrize("reply", ['```json\n{"q": 1.5}\n```', '  ```\n{"q": 1.5}\n```  ', '\n{"q": 1.5}\n'])
def test_fenced_reply_parses_and_floats_are_decimal(tmp_path, reply):
    result = call(client(models(tmp_path), FakeSession(reply)))
    assert result.data == {"q": Decimal("1.5")}
    assert isinstance(result.data["q"], Decimal)
    assert result.raw_reply == reply


def test_validate_gets_the_parsed_object(tmp_path):
    seen = []
    call(client(models(tmp_path), FakeSession('{"a": [1, 2.25]}')), validate=seen.append)
    assert seen == [{"a": [1, Decimal("2.25")]}]


# ---- timeout (AC4) ----

def test_timeout_is_retried_once_then_raises(tmp_path, store):
    session = FakeSession(default=requests.Timeout("slow"))
    loaded = models(tmp_path, timeout_seconds=7)
    with pytest.raises(LLMTimeoutError):
        call(client(loaded, session, store))
    assert [c["timeout"] for c in session.calls] == [7, 7]
    assert [r["outcome"] for r in store.calls(COMPETITOR)] == ["timeout", "timeout"]


def test_network_error_is_retried_once(tmp_path, store):
    session = FakeSession(default=requests.ConnectionError("refused"))
    with pytest.raises(ProviderError):
        call(client(models(tmp_path), session, store))
    assert len(session.calls) == 2
    assert [r["outcome"] for r in store.calls(COMPETITOR)] == ["provider_error"] * 2


# ---- missing key (AC5) ----

@pytest.mark.parametrize(("slot", "key"), [("claude", "CLAUDE_API_KEY"), ("openai", "OPENAI_API_KEY"),
                                           ("nemotron", "OPENROUTER_API_KEY")])
def test_missing_key_sends_nothing(tmp_path, store, slot, key):
    session = FakeSession()
    keys = {**KEYS, key: ""}
    with pytest.raises(MissingKeyError):
        call(client(models(tmp_path), session, store, keys), slot)
    assert session.calls == []
    rows = store.calls(COMPETITOR)
    assert [(r["outcome"], r["reply"], r["latency_ms"]) for r in rows] == [("missing_key", None, 0)]


def test_absent_key_counts_as_missing(tmp_path):
    session = FakeSession()
    with pytest.raises(MissingKeyError):
        call(client(models(tmp_path), session, keys={}))
    assert session.calls == []


# ---- HTTP statuses (AC6) ----

@pytest.mark.parametrize(("status", "requests_sent"), [(500, 2), (503, 2), (429, 2), (404, 1), (401, 1), (400, 1)])
def test_status_handling(tmp_path, store, status, requests_sent):
    session = FakeSession(default=status)
    with pytest.raises(ProviderError) as info:
        call(client(models(tmp_path), session, store))
    assert len(session.calls) == requests_sent
    assert f"HTTP {status}" in str(info.value)
    assert [r["outcome"] for r in store.calls(COMPETITOR)] == ["provider_error"] * requests_sent


def test_server_error_then_success(tmp_path):
    result = call(client(models(tmp_path), FakeSession(500, '{"ok": true}')))
    assert result.data == {"ok": True}


@pytest.mark.parametrize("body", [
    {}, {"content": []}, {"content": "x", "usage": {}}, {"content": [{"text": "x"}], "usage": {}},
    {"content": [{"type": "text", "text": "{}"}], "usage": {"input_tokens": "3", "output_tokens": 1}},
    [1],
])
def test_odd_anthropic_body_is_provider_error(tmp_path, body):
    with pytest.raises(ProviderError):
        call(client(models(tmp_path), FakeSession(default=FakeResponse(200, body))))


@pytest.mark.parametrize("body", [
    {}, {"choices": []}, {"choices": [{"message": {"content": None}}], "usage": {"prompt_tokens": 1,
                                                                               "completion_tokens": 1}},
    {"choices": [{"message": {"content": "{}"}}]}, None,
])
def test_odd_chat_body_is_provider_error(tmp_path, body):
    with pytest.raises(ProviderError):
        call(client(models(tmp_path), FakeSession(default=FakeResponse(200, body))), "openai")


# ---- backups and no cross-company fallback (AC7) ----

def backup_models(tmp_path, slot="claude"):
    tables = {
        "claude": {"provider": "anthropic", "model": "claude-main",
                   "backup": {"provider": "anthropic", "model": "claude-backup"}},
        "nemotron": {"provider": "openrouter", "model": "nvidia/main",
                     "backup": {"provider": "openrouter", "model": "nvidia/backup"}},
    }
    return models(tmp_path, {slot: tables[slot]})


def test_backup_after_primary_fails_twice(tmp_path, store):
    session = FakeSession(500, 500, '{"ok": true}')
    result = call(client(backup_models(tmp_path), session, store))
    assert result.used_backup is True
    assert result.model == "claude-backup"
    assert [c["json"]["model"] for c in session.calls] == ["claude-main", "claude-main", "claude-backup"]
    rows = store.calls(COMPETITOR)
    assert [(r["attempt"], r["used_backup"], r["model"]) for r in rows] == [
        (1, 0, "claude-main"), (2, 0, "claude-main"), (3, 1, "claude-backup"),
    ]


def test_not_retried_status_goes_straight_to_backup(tmp_path):
    session = FakeSession(404, '{"ok": true}')
    result = call(client(backup_models(tmp_path), session))
    assert result.used_backup is True
    assert len(session.calls) == 2


@pytest.mark.parametrize("slot", ["claude", "nemotron"])
@pytest.mark.parametrize("failure", [500, requests.Timeout("slow"), "not json"])
def test_primary_and_backup_failing_stays_with_the_slot_provider(tmp_path, slot, failure):
    session = FakeSession(default=failure)
    with pytest.raises(LLMError):
        call(client(backup_models(tmp_path, slot), session), slot)
    assert len(session.calls) == 4
    url, key = {"claude": (ANTHROPIC, "CLAUDE_API_KEY"), "nemotron": (OPENROUTER, "OPENROUTER_API_KEY")}[slot]
    assert {c["url"] for c in session.calls} == {url}
    others = [v for k, v in KEYS.items() if k != key]
    sent = repr([c["headers"] for c in session.calls])
    assert not any(other in sent for other in others)


@pytest.mark.parametrize("slot", ["claude", "openai", "nemotron"])
def test_no_backup_failure_sends_nothing_elsewhere(tmp_path, slot):
    session = FakeSession(default=500)
    with pytest.raises(ProviderError):
        call(client(models(tmp_path), session), slot)
    assert len(session.calls) == 2
    assert len({c["url"] for c in session.calls}) == 1


def test_backup_missing_key_is_one_row(tmp_path, store):
    # The backup shares the provider and so the key; an empty key records one row per model.
    session = FakeSession()
    with pytest.raises(MissingKeyError):
        call(client(backup_models(tmp_path), session, store, {**KEYS, "CLAUDE_API_KEY": ""}))
    assert session.calls == []
    assert [(r["outcome"], r["used_backup"]) for r in store.calls(COMPETITOR)] == [("missing_key", 0), ("missing_key", 1)]


# ---- cost and logging (AC9) ----

def priced(tmp_path):
    return models(tmp_path, {"claude": {"provider": "anthropic", "model": "claude-priced",
                                        "input_usd_per_mtok": "2.00", "output_usd_per_mtok": "10.00"}})


def test_cost_is_exact_and_logged(tmp_path, store, caplog):
    session = FakeSession(tokens=(1234, 567))
    with caplog.at_level(logging.INFO, logger="llm"):
        result = call(client(priced(tmp_path), session, store))
    assert result.cost_usd == Decimal("0.008138")
    assert result.latency_ms == 250
    row = store.calls(COMPETITOR)[0]
    assert Decimal(row["cost_usd"]) == Decimal("0.008138")
    assert (row["input_tokens"], row["output_tokens"], row["latency_ms"]) == (1234, 567, 250)
    [record] = [r for r in caplog.records if r.name == "llm"]
    message = record.getMessage()
    for part in ("slot=claude", "model=claude-priced", "input_tokens=1234", "output_tokens=567",
                 "latency_ms=250", "cost_usd=0.008138", "outcome=ok"):
        assert part in message


def raise_multi_line(data):
    raise ValueError("line one\nline two")


@pytest.mark.parametrize("failure, validate", [
    (FakeResponse(401, None, '{\r\n\t"error": {\r\n\t\t"message": "bad key"\r\n\t}\r\n}'), accept),
    ('{"ok": true}', raise_multi_line),
])
def test_log_record_with_multi_line_error_stays_on_one_line(tmp_path, store, caplog, failure, validate):
    session = FakeSession(default=failure)
    with caplog.at_level(logging.INFO, logger="llm"), pytest.raises(LLMError):
        call(client(models(tmp_path), session, store), validate=validate)
    records = [r for r in caplog.records if r.name == "llm"]
    assert records
    for record in records:
        message = record.getMessage()
        assert "\r" not in message and "\n" not in message
        assert "outcome=" in message


def test_unpriced_cost_is_null(tmp_path, store):
    result = call(client(models(tmp_path), FakeSession(), store))
    assert result.cost_usd is None
    assert store.calls(COMPETITOR)[0]["cost_usd"] is None


def test_invalid_reply_still_records_paid_tokens_and_cost(tmp_path, store):
    session = FakeSession(default="nope", tokens=(1234, 567))
    with pytest.raises(InvalidReplyError):
        call(client(priced(tmp_path), session, store))
    assert [Decimal(r["cost_usd"]) for r in store.calls(COMPETITOR)] == [Decimal("0.008138")] * 2


@pytest.mark.parametrize("failure", [401, 500, requests.ConnectionError("boom"), requests.Timeout("slow"), "bad"])
def test_key_never_appears_in_rows_logs_or_errors(tmp_path, store, caplog, failure):
    key = KEYS["CLAUDE_API_KEY"]
    # A provider that echoes the key back in its error body and in a network error.
    if isinstance(failure, int):
        failure = FakeResponse(failure, {"error": key}, f"invalid key {key}")
    elif isinstance(failure, requests.ConnectionError):
        failure = requests.ConnectionError(f"failed with {key}")
    session = FakeSession(default=failure)
    with caplog.at_level(logging.INFO, logger="llm"), pytest.raises(LLMError) as info:
        call(client(priced(tmp_path), session, store))
    assert key not in str(info.value)
    assert key not in caplog.text
    for row in store.calls(COMPETITOR):
        assert key not in repr(row)


def test_key_cut_at_the_error_text_limit_still_does_not_leak(tmp_path, store, caplog):
    key = KEYS["CLAUDE_API_KEY"]
    session = FakeSession(default=FakeResponse(401, None, "x" * 180 + key))
    with caplog.at_level(logging.INFO, logger="llm"), pytest.raises(ProviderError) as info:
        call(client(models(tmp_path), session, store))
    for text in (str(info.value), caplog.text, repr(store.calls(COMPETITOR))):
        assert key[:8] not in text


def test_key_with_whitespace_in_a_header_error_does_not_leak(tmp_path, store, caplog):
    key = KEYS["CLAUDE_API_KEY"] + "\n"
    error = requests.exceptions.InvalidHeader(f"Invalid leading whitespace in header value: {key!r}")
    session = FakeSession(default=error)
    with caplog.at_level(logging.INFO, logger="llm"), pytest.raises(ProviderError) as info:
        call(client(models(tmp_path), session, store, {**KEYS, "CLAUDE_API_KEY": key}))
    for text in (str(info.value), caplog.text, repr(store.calls(COMPETITOR))):
        assert KEYS["CLAUDE_API_KEY"] not in text


def test_real_session_header_error_does_not_leak(tmp_path, store, caplog):
    class NoNetwork(requests.adapters.BaseAdapter):
        def send(self, *args, **kwargs):
            raise AssertionError("no request may leave the test")

        def close(self):
            pass

    session = requests.Session()
    session.mount("https://", NoNetwork())
    key = KEYS["CLAUDE_API_KEY"] + "\n"
    with caplog.at_level(logging.INFO, logger="llm"), pytest.raises(ProviderError) as info:
        call(client(models(tmp_path), session, store, {**KEYS, "CLAUDE_API_KEY": key}))
    for text in (str(info.value), caplog.text, repr(store.calls(COMPETITOR))):
        assert KEYS["CLAUDE_API_KEY"] not in text


def test_reply_with_lone_surrogate_is_provider_error_and_stored(tmp_path, store):
    body = {"content": [{"type": "text", "text": "\ud800"}], "usage": {"input_tokens": 1, "output_tokens": 1}}
    with pytest.raises(ProviderError):
        call(client(models(tmp_path), FakeSession(default=FakeResponse(200, body)), store))
    assert [r["outcome"] for r in store.calls(COMPETITOR)] == ["provider_error"]


def test_validate_message_with_lone_surrogate_is_stored(tmp_path, store):
    def reject(data):
        raise ValueError(data["s"])

    with pytest.raises(InvalidReplyError):
        call(client(models(tmp_path), FakeSession(default='{"s": "\\ud800"}'), store), validate=reject)
    rows = store.calls(COMPETITOR)
    assert [r["outcome"] for r in rows] == ["invalid_reply"] * 2
    assert "\\ud800" in rows[0]["error"]


@pytest.mark.parametrize(("slot", "header"), [("claude", "sk-abc\u2026"), ("openai", "Bearer sk-abc\u2026")])
def test_key_that_cannot_go_in_a_header_is_provider_error(tmp_path, store, caplog, slot, header):
    # What http.client raises while writing a header that is not latin-1.
    error = UnicodeEncodeError("latin-1", header, len(header) - 1, len(header), "ordinal not in range(256)")
    session = FakeSession(default=error)
    key = "sk-abc\u2026"
    keys = {"CLAUDE_API_KEY": key, "OPENAI_API_KEY": key, "OPENROUTER_API_KEY": key}
    with caplog.at_level(logging.INFO, logger="llm"), pytest.raises(ProviderError) as info:
        call(client(models(tmp_path), session, store, keys), slot)
    assert len(session.calls) == 1  # not retried
    rows = store.calls(COMPETITOR)
    assert [r["outcome"] for r in rows] == ["provider_error"]
    assert info.value.__cause__ is None and info.value.__suppress_context__
    for text in (str(info.value), repr(info.value), caplog.text, repr(rows)):
        assert "sk-abc" not in text


def test_deeply_nested_response_body_is_provider_error(tmp_path):
    class Deep(FakeResponse):
        def json(self):
            raise RecursionError("maximum recursion depth exceeded")

    with pytest.raises(ProviderError):
        call(client(models(tmp_path), FakeSession(default=Deep(200))))
