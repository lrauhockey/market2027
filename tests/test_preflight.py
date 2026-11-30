"""scripts/preflight.py: every check with fakes, each one broken alone, and that it writes nothing."""
import dataclasses
import re
import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from engine.options import contract_symbol
from engine.season import init_season, load_season, season_toml
from marketdata.base import Bar, MarketDataError, Quote
from marketdata.congress.store import CongressStore
from marketdata.fake import FakeProvider
from marketdata.sec import TICKERS_URL
from marketdata.universe import load_universe
from scripts import preflight
from strategies import IMPLEMENTATIONS
from strategies.wheel import Wheel
from tests import sec_fakes
from tests.llm_fakes import FakeSession, write_models
from tests.runner_fakes import ROOT, SEASON

NOW = datetime(2027, 1, 4, 15, 0, tzinfo=UTC)  # 10:00 New York, the first trading day
KEYS = {
    "ALPACA_KEY1": "AKFAKEKEYID000001", "ALPACA_SECRET1": "fake-alpaca-secret-000002",
    "CLAUDE_API_KEY": "sk-ant-fake-000003", "OPENAI_API_KEY": "sk-fake-openai-000004",
    "OPENROUTER_API_KEY": "sk-or-fake-000005", "SEC_USER_AGENT": "Market2027 test@example.com",
}
SECRET_VALUES = [KEYS[name] for name in preflight.SECRETS]
CHECKS = ["keys", "season", "competitors", "calendar", "models", "data", "sec", "congress"]
D = Decimal


def quote(symbol, asset_class, price, at=NOW - timedelta(seconds=30)):
    return Quote(symbol, asset_class, D(price), None, None, at, "fake")


def market():
    """SPY, every crypto pair, KO, SPY bars and two KO puts in the wheel's window."""
    data = FakeProvider()
    data.set_quote(quote("SPY", "stock", "580.00"))
    data.set_quote(quote("KO", "stock", "60.00"))
    for pair in load_universe("crypto"):
        data.set_quote(quote(pair, "crypto", "100.00"))
    for strike in ("53", "55"):
        symbol = contract_symbol("KO", date(2027, 1, 15), "put", D(strike))
        data.set_quote(Quote(symbol, "option", D("0.50"), D("0.45"), D("0.55"), NOW, "fake"))
    data.set_bars("SPY", [Bar(date(2026, 12, d), D(580), D(581), D(579), D(580), D(1000)) for d in (29, 30, 31)])
    return data


class Setup:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.season_file = tmp_path / "season.toml"
        self.season_file.write_text((ROOT / "config" / "season.toml").read_text())
        self.db = tmp_path / "season.db"
        init_season(self.db, SEASON)
        self.keys = dict(KEYS)
        self.models = write_models(tmp_path / "models.toml")
        self.market = market()
        self.llm = FakeSession()
        self.sec = sec_fakes.FakeSession()
        self.store = CongressStore(tmp_path / "congress" / "congress.db")
        self.implementations = IMPLEMENTATIONS

    def run(self, argv=None):
        out = []
        code = preflight.main(
            argv if argv is not None else ["--db", str(self.db), "--season", str(self.season_file)], out.append,
            keys=self.keys, models_file=self.models, market_data=self.market, llm_session=self.llm,
            sec_session=self.sec, congress_store=self.store, clock=lambda: NOW,
            implementations=self.implementations)
        for line in out:
            for secret in SECRET_VALUES:
                assert secret not in line
            assert "\n" not in line
        return code, out


@pytest.fixture
def s(tmp_path):
    return Setup(tmp_path)


def check_lines(out):
    """{check: its line} of the lines that name a check."""
    found = {}
    for line in out:
        match = re.fullmatch(r"(ok  |FAIL) (\w+): .*", line)
        if match:
            found[match[2]] = line
    return found


def assert_only_fails(out, code, name, *reason):
    lines = check_lines(out)
    assert list(lines) == CHECKS
    for check, line in lines.items():
        if check == name:
            assert line.startswith(f"FAIL {name}: "), line
            for part in reason:
                assert part in line, line
        else:
            assert line.startswith(f"ok   {check}: "), line
    assert out[-1] == f"preflight failed: 1 of {len(CHECKS)} checks"
    assert code == 1


def test_everything_healthy_passes(s):
    code, out = s.run()
    lines = check_lines(out)
    assert list(lines) == CHECKS
    assert all(line.startswith("ok   ") for line in lines.values())
    assert out[-1] == "preflight passed" and code == 0
    assert lines["competitors"] == "ok   competitors: 10 of 10 implemented"
    assert lines["calendar"] == "ok   calendar: 251 trading days, 9 holidays, 1 early closes in the season"
    assert lines["models"] == "ok   models: 4 models answered ok"
    assert lines["congress"].startswith("ok   congress: no store yet")
    assert lines["data"] == ("ok   data: SPY quote, 5 of 5 crypto pairs, 3 SPY daily bars, 2 KO put contracts")
    assert "  SPY quote 30 s old" in out
    assert any(line.startswith("  claude primary anthropic claude-test: ok ") for line in out)
    assert len(s.llm.calls) == 4
    assert [c["url"] for c in s.sec.calls] == [TICKERS_URL]
    assert s.sec.calls[0]["headers"]["User-Agent"] == KEYS["SEC_USER_AGENT"]


def test_an_empty_claude_key(s):
    s.keys["CLAUDE_API_KEY"] = ""
    code, out = s.run()
    assert_only_fails(out, code, "keys", "CLAUDE_API_KEY (needed by slot claude, picker)")
    assert "  claude: skipped, its key is empty (see keys)" in out
    assert all("anthropic" not in c["url"] for c in s.llm.calls)


def test_an_empty_sec_user_agent(s):
    s.keys["SEC_USER_AGENT"] = " "
    code, out = s.run()
    assert_only_fails(out, code, "keys", "SEC_USER_AGENT")
    assert check_lines(out)["sec"] == "ok   sec: skipped, SEC_USER_AGENT is empty (see keys)"
    assert s.sec.calls == []


def test_a_sec_user_agent_without_an_email(s):
    s.keys["SEC_USER_AGENT"] = "Market2027"
    code, out = s.run()
    assert_only_fails(out, code, "keys", "SEC_USER_AGENT needs a name and an email")


def test_no_database(s):
    s.db.unlink()
    code, out = s.run()
    assert_only_fails(out, code, "season", f"no database at {s.db}: run venv/bin/python scripts/season.py init")
    assert not s.db.exists()


def test_a_season_file_missing_wheel(s):
    season = load_season(s.season_file)
    s.season_file.write_text(season_toml(dataclasses.replace(
        season, competitors=tuple(c for c in season.competitors if c.id != "wheel"))))
    code, out = s.run()
    assert_only_fails(out, code, "competitors", "missing wheel")


def test_a_strategy_slot_absent_from_the_models_file(s):
    class Gemini(Wheel):
        slot = "gemini"

    s.implementations = {**IMPLEMENTATIONS, "wheel": Gemini}
    code, out = s.run()
    assert_only_fails(out, code, "competitors", "wheel uses model slot 'gemini'")


def test_a_calendar_year_out_of_range(s):
    text = s.season_file.read_text().replace("end = 2027-12-31T16:00:00", "end = 2028-01-07T16:00:00")
    s.season_file.write_text(text)
    code, out = s.run()
    assert_only_fails(out, code, "calendar", "ValueError: no market calendar for 2028-01-01")


def test_one_model_replying_wrong(s):
    s.llm = FakeSession('{"ok": true}', '{"ok": false}')
    code, out = s.run()
    assert_only_fails(out, code, "models", "not ok: openai primary openai gpt-test")


def test_a_market_data_error_on_the_option_chain(s):
    def broken(*args):
        raise MarketDataError("Alpaca returned HTTP 500 for /v1beta1/options/snapshots/KO: oops")

    s.market.option_chain = broken
    code, out = s.run()
    assert_only_fails(out, code, "data", "option chain: Alpaca returned HTTP 500")


def test_spy_missing(s):
    s.market._quotes.pop("SPY")
    code, out = s.run()
    assert_only_fails(out, code, "data", "SPY latest quote: no quote")


def test_a_sec_403(s):
    s.sec = sec_fakes.FakeSession({TICKERS_URL: sec_fakes.FakeResponse(403, "Forbidden")})
    code, out = s.run()
    assert_only_fails(out, code, "sec", "sec_error: 403")


def test_a_congress_store_holding_other_tables(s):
    s.store.path.parent.mkdir()
    conn = sqlite3.connect(s.store.path)
    conn.execute("CREATE TABLE fills (x)")
    conn.close()
    code, out = s.run()
    assert_only_fails(out, code, "congress", "holds other tables")


def test_a_check_raising_anything_is_one_line(s, monkeypatch):
    def boom(self, notes):
        raise KeyError("odd\nthing")

    monkeypatch.setattr(preflight.Preflight, "check_calendar", boom)
    code, out = s.run()
    assert_only_fails(out, code, "calendar", "KeyError: 'odd\\nthing'")


def test_a_key_in_an_error_is_hidden(s):
    def leaky(*args):
        raise MarketDataError(f"bad reply quoting {KEYS['ALPACA_SECRET1']}")

    s.market.daily_bars = leaky
    code, out = s.run()  # Setup.run asserts no line holds a key
    assert_only_fails(out, code, "data", "bad reply quoting [hidden]")


def listing(folder):
    return sorted(str(p.relative_to(folder)) for p in folder.rglob("*")) if folder.exists() else None


def test_preflight_writes_nothing(s):
    before = s.db.read_bytes()
    tmp_before = listing(s.tmp)
    data_before = listing(ROOT / "data")
    code, _out = s.run()
    assert code == 0
    assert s.db.read_bytes() == before
    assert listing(s.tmp) == tmp_before
    assert listing(ROOT / "data") == data_before
    tables = {r[0] for r in sqlite3.connect(s.db).execute("SELECT name FROM sqlite_master")}
    assert "llm_calls" not in tables


def test_without_alpaca_keys_data_is_skipped(s):
    s.market = None
    s.keys["ALPACA_KEY1"] = ""
    code, out = s.run()
    assert_only_fails(out, code, "keys", "ALPACA_KEY1")
    assert check_lines(out)["data"] == "ok   data: skipped, the Alpaca keys are empty (see keys)"


def test_bad_arguments_exit_2(s):
    with pytest.raises(SystemExit) as exc:
        preflight.main(["--season", str(s.season_file)], lambda line: None)
    assert exc.value.code == 2

