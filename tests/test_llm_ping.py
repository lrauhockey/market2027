import importlib.util
from pathlib import Path

from llm_fakes import KEYS, FakeMonotonic, FakeResponse, FakeSession, models

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("ping_models", ROOT / "scripts" / "ping_models.py")
ping_models = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ping_models)


def run(loaded, keys, session):
    lines = []
    status = ping_models.ping(loaded, keys, session, out=lines.append, monotonic=FakeMonotonic())
    return status, lines


def test_every_model_ok(tmp_path):
    session = FakeSession(default='{"ok": true}')
    status, lines = run(models(tmp_path), KEYS, session)
    assert status == 0
    assert [line.split()[:2] for line in lines] == [
        ["claude", "primary"], ["openai", "primary"], ["nemotron", "primary"], ["picker", "primary"],
    ]
    assert all(": ok " in line for line in lines)
    assert len(session.calls) == 4
    assert "claude primary anthropic claude-test: ok 250 ms, tokens 10 in / 5 out" in lines


def test_missing_key_sends_nothing_for_that_slot(tmp_path):
    session = FakeSession()
    status, lines = run(models(tmp_path), {**KEYS, "OPENAI_API_KEY": ""}, session)
    assert status == 1
    assert "missing_key" in lines[1] and lines[1].startswith("openai primary")
    assert sum("missing_key" in line for line in lines) == 1
    assert [c["url"] for c in session.calls if "openai.com" in c["url"]] == []
    assert len(session.calls) == 3


def test_backup_is_pinged_as_its_own_line(tmp_path):
    slot = {"provider": "anthropic", "model": "claude-main", "backup": {"provider": "anthropic", "model": "claude-b"}}
    session = FakeSession()
    status, lines = run(models(tmp_path, {"claude": slot}), KEYS, session)
    assert status == 0
    assert lines[0].startswith("claude primary anthropic claude-main: ok")
    assert lines[1].startswith("claude backup anthropic claude-b: ok")
    assert len(session.calls) == 5


def test_wrong_answer_or_failure_is_not_ok_and_not_retried(tmp_path):
    session = FakeSession('{"ok": false}', 500)
    status, lines = run(models(tmp_path), KEYS, session)
    assert status == 1
    assert ": invalid_reply " in lines[0]
    assert ": provider_error " in lines[1]
    assert len(session.calls) == 4


def test_multi_line_error_body_stays_on_one_line(tmp_path):
    body = '{\n  "error": {\n    "message": "Invalid API key",\n    "type": "auth"\n  }\n}'
    session = FakeSession(default=FakeResponse(401, None, body))
    status, lines = run(models(tmp_path), KEYS, session)
    assert status == 1
    assert len(lines) == 4
    assert all("\n" not in line and ": provider_error " in line for line in lines)
    assert '"message": "Invalid API key"' in lines[0]
