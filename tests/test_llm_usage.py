import sqlite3
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest
from llm_fakes import KEYS, NOW, FakeMonotonic, FakeSession, clock, models

from engine.ledger import SCHEMA_VERSION, Ledger
from engine.season import init_season, load_season
from llm.client import LLMClient
from llm.errors import ProviderError
from llm.usage import UsageStore

ROOT = Path(__file__).resolve().parent.parent
SEASON = load_season(ROOT / "config" / "season.toml")
PRICES = {"input_usd_per_mtok": "2.00", "output_usd_per_mtok": "10.00"}


class FakeCalendar:
    def is_open(self, asset_class, at):
        return True


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "usage.db"
    path.touch()
    return path


def priced_models(tmp_path):
    return models(tmp_path, {
        "claude": {"provider": "anthropic", "model": "claude-test", **PRICES},
        "openai": {"provider": "openai", "model": "gpt-test", **PRICES},
    })


def llm(tmp_path, store, session):
    return LLMClient(priced_models(tmp_path), keys=KEYS, usage=store, clock=clock,
                     monotonic=FakeMonotonic(), session=session)


def test_totals_per_competitor(tmp_path, db):
    store = UsageStore(db, clock)
    session = FakeSession(tokens=(1000, 100))
    client = llm(tmp_path, store, session)
    client.complete_json("claude", "s", "p1", lambda d: None, "ai-claude-stocks", "run-1")
    client.complete_json("claude", "s", "p2", lambda d: None, "ai-claude-stocks", "run-2")
    session.replies = [404]
    with pytest.raises(ProviderError):
        client.complete_json("claude", "s", "p3", lambda d: None, "ai-claude-stocks", "run-3")
    client.complete_json("openai", "s", "p4", lambda d: None, "ai-openai-stocks", "run-4")
    # 1000 * 2.00 / 1e6 + 100 * 10.00 / 1e6 = 0.003 per ok call; the 404 sent no tokens.
    assert store.totals() == [
        {"competitor_id": "ai-claude-stocks", "calls": 3, "failed_calls": 1, "input_tokens": 2000,
         "output_tokens": 200, "cost_usd": Decimal("0.006"), "unpriced_calls": 0},
        {"competitor_id": "ai-openai-stocks", "calls": 1, "failed_calls": 0, "input_tokens": 1000,
         "output_tokens": 100, "cost_usd": Decimal("0.003"), "unpriced_calls": 0},
    ]
    assert [t["competitor_id"] for t in store.totals("ai-openai-stocks")] == ["ai-openai-stocks"]
    assert isinstance(store.totals()[0]["cost_usd"], Decimal)
    store.close()


def test_totals_count_unpriced_calls(tmp_path, db):
    store = UsageStore(db, clock)
    client = LLMClient(models(tmp_path), keys=KEYS, usage=store, clock=clock,
                       monotonic=FakeMonotonic(), session=FakeSession())
    client.complete_json("claude", "s", "p", lambda d: None, "ai-claude-stocks")
    [total] = store.totals()
    assert (total["cost_usd"], total["unpriced_calls"]) == (Decimal(0), 1)
    assert store.totals("nobody") == []
    store.close()


def test_calls_returns_prompt_and_reply_of_a_run(tmp_path, db):
    store = UsageStore(db, clock)
    client = llm(tmp_path, store, FakeSession('{"pick": "AAPL"}', '{"pick": "MSFT"}'))
    client.complete_json("claude", "sys-1", "prompt-1", lambda d: None, "ai-claude-stocks", "run-1")
    client.complete_json("claude", "sys-2", "prompt-2", lambda d: None, "ai-claude-stocks", "run-2")
    [row] = store.calls("ai-claude-stocks", "run-2")
    assert (row["system_prompt"], row["prompt"], row["reply"]) == ("sys-2", "prompt-2", '{"pick": "MSFT"}')
    assert row["created_at"] == NOW.isoformat()
    assert datetime.fromisoformat(row["created_at"]).utcoffset().total_seconds() == 0
    assert [r["run_id"] for r in store.calls("ai-claude-stocks")] == ["run-1", "run-2"]
    store.close()


def test_naive_clock_is_refused(db):
    store = UsageStore(db, lambda: datetime(2027, 1, 4))
    with pytest.raises(ValueError, match="naive"):
        store.record(competitor_id="c", run_id=None, slot="claude", provider="anthropic", model="m",
                     used_backup=False, attempt=1, outcome="ok", error=None, input_tokens=0,
                     output_tokens=0, latency_ms=0, cost_usd=None, system_prompt="s", prompt="p",
                     reply=None)
    store.close()


def test_usage_store_shares_a_season_database(tmp_path):
    path = tmp_path / "season.db"
    init_season(path, SEASON)
    store = UsageStore(path, clock)
    llm(tmp_path, store, FakeSession()).complete_json("claude", "s", "p", lambda d: None, "ai-claude-stocks", "r")
    store.close()
    UsageStore(path, clock).close()  # opening again keeps the table
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert conn.execute("SELECT COUNT(*) FROM llm_calls").fetchone()[0] == 1
    conn.close()
    ledger = Ledger(path, SEASON, FakeCalendar(), clock)
    ledger.close()


def test_usage_store_never_creates_a_database(tmp_path):
    with pytest.raises(sqlite3.OperationalError):
        UsageStore(tmp_path / "missing.db", clock)
