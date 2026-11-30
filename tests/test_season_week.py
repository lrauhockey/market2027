"""A simulated week, 2027-01-01 to 01-08, of all ten real strategies driven by the worker.

Only outside services are fakes: market data (fresh quotes, bars and option
chains), the model HTTP session, the congress disclosure source and store, and
the oversold quality filter. The worker runs every job at once on a clock that
steps 5 minutes at a time, with the valuer and the daily backup.
"""
import dataclasses
import logging
import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from engine.backup import Backups, backup_time
from engine.options import parse_contract
from engine.registry import build_registry
from engine.runner import Runner
from engine.schedule import slots
from engine.season import init_season, load_season, season_toml
from engine.valuation import Valuer, valuation_slots
from marketdata.base import Bar, Quote
from marketdata.calendar import NEW_YORK, MarketCalendar
from marketdata.congress.base import PARSED, Filing, FilingResult, Transaction
from marketdata.congress.store import CongressStore
from strategies import IMPLEMENTATIONS
from strategies.congress import CongressMirror
from strategies.oversold import Oversold
from strategies.oversold.quality import pass_all
from tests.llm_fakes import FakeResponse, ok_body
from tests.runner_fakes import ROOT, FakeClock, SyncExecutor
from worker import Worker, build_llm

D = Decimal
START = datetime(2027, 1, 1, 0, 0, tzinfo=NEW_YORK)
END = datetime(2027, 1, 8, 16, 0, tzinfo=NEW_YORK)
LAST_TICK = datetime(2027, 1, 8, 17, 5, tzinfo=NEW_YORK)
STEP = timedelta(minutes=5)
KEYS = {"CLAUDE_API_KEY": "sk-ant-sim", "OPENAI_API_KEY": "sk-sim", "OPENROUTER_API_KEY": "sk-or-sim"}
OVERSOLD = "MMM"  # an S&P 500 stock whose bars fall every day, so its Williams %R is near -100
CRYPTO = ("ai-claude-crypto", "ai-openai-crypto", "ai-nemotron-crypto")


class Market:
    """Every symbol has a fresh quote stamped with the clock; SPY and OVERSOLD have daily bars;
    every option chain has puts and calls at whole-dollar strikes expiring on trading Fridays."""

    def __init__(self, clock):
        self.clock = clock
        self.calendar = MarketCalendar()

    def latest_quotes(self, symbols, asset_class):
        now = self.clock()
        if asset_class == "option":
            return {s: Quote(s, "option", D("1.05"), D("1.00"), D("1.10"), now, "fake")
                    for s in symbols if parse_contract(s) is not None}
        return {s: Quote(s, asset_class, D("100.00"), None, None, now, "fake") for s in symbols}

    def daily_bars(self, symbols, asset_class, start, end, adjustment="split"):
        result = {}
        for symbol in symbols:
            if symbol not in ("SPY", OVERSOLD) or asset_class != "stock":
                continue
            rows = []
            day = start
            while day <= end:
                if self.calendar.is_trading_day(day):
                    close = D(500) if symbol == "SPY" else D(300) - D((day - date(2026, 1, 1)).days) / 2
                    rows.append(Bar(day, close, close + 1, close - 1, close, D(1000)))
                day += timedelta(days=1)
            if rows:
                result[symbol] = rows
        return result

    def option_chain(self, underlying, kind, expiry_from, expiry_to, strike_low, strike_high):
        from engine.options import contract_symbol

        now = self.clock()
        chain = {}
        day = expiry_from
        while day <= expiry_to:
            if day.weekday() == 4 and self.calendar.is_trading_day(day):
                strike = int(strike_low) + 1
                while strike <= strike_high:
                    symbol = contract_symbol(underlying, day, kind, D(strike))
                    chain[symbol] = Quote(symbol, "option", D("1.05"), D("1.00"), D("1.10"), now, "fake")
                    strike += 1
            day += timedelta(days=1)
        return chain


CRYPTO_REPLY = '{"trades": [{"symbol": "BTC/USD", "action": "buy", "usd": "1000", "reason": "sim"}]}'
STOCKS_REPLY = '{"trades": [{"symbol": "AAMI", "action": "buy", "usd": "5000", "reason": "sim"}]}'
REPLIES = (  # (text in the strategy's system prompt, the model's reply), first match wins
    ("House of Representatives", '{"member": "P1", "reason": "sim"}'),  # its prompt also says "trading strategy"
    ("crypto portfolio", CRYPTO_REPLY),
    ("small and mid cap", STOCKS_REPLY),
    ("simulated trading strategy", '{"symbol": "AAPL", "reason": "sim"}'),
    ("simulated options strategy", '{"symbol": "KO", "reason": "sim"}'),
)


class ModelSession:
    """Answers each model call with a valid decision for the strategy whose system prompt it carries."""

    def __init__(self):
        self.calls = 0

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls += 1
        system = json.get("system") or json["messages"][0]["content"]
        reply = next(text for marker, text in REPLIES if marker in system)
        return FakeResponse(200, ok_body(url, reply))

    def close(self):
        pass


class Source:
    """One House member's filing with a stock purchase, filed before the season."""

    name = "house_clerk"

    def __init__(self):
        self.filing = Filing("house_clerk", "20000001", "house", "Jane", "Doe", None, "CA01", date(2026, 12, 20), 2026)
        traded = date(2026, 12, 15)
        self.result = FilingResult(PARSED, (Transaction(1, None, "Microsoft Corp", "MSFT", "ST", "purchase", traded,
                                                        traded, 1001, 15000, "New", None),))

    def filings(self, year):
        return [self.filing] if year == self.filing.year else []

    def transactions(self, filing):
        return self.result


def ny(*args):
    return datetime(*args, tzinfo=NEW_YORK)


def test_a_simulated_week(tmp_path, caplog):
    season = dataclasses.replace(load_season(ROOT / "config" / "season.toml"), name="sim", start=START, end=END)
    season_file = tmp_path / "sim.toml"
    season_file.write_text(season_toml(season))
    season = load_season(season_file)
    db = tmp_path / "sim.db"
    init_season(db, season)
    clock = FakeClock(START)
    market = Market(clock)
    store = CongressStore(tmp_path / "congress" / "congress.db")
    implementations = {**IMPLEMENTATIONS,
                       "congress": lambda: CongressMirror(Source(), store),
                       "oversold": lambda: Oversold(quality=pass_all)}
    registry = build_registry(season, implementations)
    assert len(registry.implemented()) == 10
    session = ModelSession()
    runner = Runner(db, season, registry, market, clock, build_llm(db, clock, keys=KEYS, session=session))
    worker = Worker(runner, registry, season, clock, executor=SyncExecutor(),
                    valuer=Valuer(db, season, market, clock), backups=Backups(db, season_file, season))

    with caplog.at_level(logging.WARNING):
        while clock.now <= LAST_TICK:
            worker.tick()
            clock.now += STEP

    errors = [r for r in caplog.records if r.name in ("worker", "runner") and r.levelno >= logging.ERROR]
    assert errors == []
    conn = sqlite3.connect(db)
    try:
        runs = conn.execute("SELECT competitor_id, schedule, slot_at, status FROM runs").fetchall()
        snapshots = conn.execute("SELECT at, status FROM valuations ORDER BY at").fetchall()
        fills = dict(conn.execute("SELECT competitor_id, COUNT(*) FROM fills GROUP BY competitor_id").fetchall())
    finally:
        conn.close()

    assert {status for *_rest, status in runs} == {"ok"}
    calendar = MarketCalendar()
    recorded = {}
    for competitor_id, schedule, slot_at, _status in runs:
        recorded.setdefault((competitor_id, schedule), []).append(slot_at)
    expected = {}
    for competitor_id in registry.implemented():
        for schedule in registry.strategy(competitor_id).schedules:
            expected[(competitor_id, schedule.name)] = [
                s.isoformat() for s in slots(schedule, calendar, season.start, season.end)]
    assert set(recorded) == set(expected)
    for key, want in expected.items():
        assert sorted(recorded[key]) == want, key  # each slot once, none missing, none extra

    def days(competitor_id, schedule):
        return {datetime.fromisoformat(s).astimezone(NEW_YORK).date() for s in recorded[(competitor_id, schedule)]}

    holiday_weekend = {date(2027, 1, d) for d in (1, 2, 3)}
    for competitor_id, schedule in expected:
        if competitor_id in CRYPTO:
            assert holiday_weekend <= days(competitor_id, schedule), (competitor_id, schedule)
        else:
            assert not holiday_weekend & days(competitor_id, schedule), (competitor_id, schedule)
    assert recorded[("congress", "pick")] == [ny(2027, 1, 4, 9, 30).astimezone(UTC).isoformat()]
    for competitor_id, schedule, at in (("trailing-stop", "pick", (9, 35)), ("wheel", "open", (9, 40)),
                                        ("oversold", "scan", (9, 45))):
        assert recorded[(competitor_id, schedule)] == [ny(2027, 1, 4, *at).astimezone(UTC).isoformat()]

    assert snapshots == [(at.isoformat(), "ok") for at in valuation_slots(season, season.start,
                                                                         season.end + timedelta(microseconds=1))]
    assert len(snapshots) == 8  # 16:00 on each of the 8 days; the last is also the season end
    assert set(fills) == {c.id for c in season.competitors} and min(fills.values()) >= 1

    made = sorted(backup_time(p).astimezone(NEW_YORK).date() for p in (tmp_path / "backups").glob("*.db"))
    assert made == [date(2027, 1, d) for d in range(1, 9)]
    assert session.calls > 0
