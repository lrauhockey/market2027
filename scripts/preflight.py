"""Check that a season is ready to run, before a launch or a release. Never trades; writes nothing.

Run from the repo root:
  venv/bin/python scripts/preflight.py [--db PATH [--season FILE]]
Without --db it checks the active season (SEASON in .env). Every check runs, one
failing never stops the others, and each prints one line, `ok   <check>: <detail>`
or `FAIL <check>: <reason>`, then `preflight passed` (exit 0) or `preflight
failed: <n> of <m> checks` (exit 1). Exit 2 for bad arguments. It sends one
request per configured model (a few cents) and a few Alpaca and SEC requests;
it writes no file in data/, nothing to the season database, no llm_calls row,
and takes no lock. No line holds a key. See docs/RUNBOOK.md.
"""
import argparse
import dataclasses
import logging
import re
import shutil
import sqlite3
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import requests

import config
from engine.ledger import SCHEMA_VERSION
from engine.options import STRIKE_STEP
from engine.registry import build_registry
from engine.season import load_season, season_paths
from llm.models import load_models
from llm.providers import KEY_NAMES
from marketdata.alpaca import AlpacaProvider
from marketdata.base import MarketDataError
from marketdata.calendar import CLOSE, NEW_YORK, MarketCalendar
from marketdata.congress.store import CongressStore
from marketdata.sec import SecClient, SecError
from marketdata.universe import load_universe
from scripts.ping_models import ping
from strategies import IMPLEMENTATIONS
from strategies.wheel import EXPIRY_WINDOW, PUT_BELOW, STRIKE_BAND
from worker import DEFAULT_SEASON, MODELS_FILE, one_line

# docs/PLAN.md section 1.
PLAN_IDS = (
    "ai-claude-stocks", "ai-openai-stocks", "ai-nemotron-stocks", "ai-claude-crypto", "ai-openai-crypto",
    "ai-nemotron-crypto", "trailing-stop", "wheel", "congress", "oversold",
)
SECRETS = ("ALPACA_KEY1", "ALPACA_SECRET1", *KEY_NAMES.values())
EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
BAR_DAYS = 10
OPTION_UNDERLYING = "KO"


class CheckFailed(Exception):
    """The check's reason, printed after `FAIL <check>: `."""


def config_keys():
    """The settings the checks read, from config.py (tests pass their own)."""
    return {"ALPACA_KEY1": config.ALPACA_KEY1, "ALPACA_SECRET1": config.ALPACA_SECRET1,
            "CLAUDE_API_KEY": config.CLAUDE_API_KEY, "OPENAI_API_KEY": config.OPENAI_API_KEY,
            "OPENROUTER_API_KEY": config.OPENROUTER_API_KEY, "SEC_USER_AGENT": config.SEC_USER_AGENT}


def _set(keys, name):
    return bool(keys.get(name, "").strip())


class Preflight:
    """The checks for one season file and database. Every outside service is a parameter."""

    def __init__(self, season_file, db_path, keys, *, models_file=MODELS_FILE, market_data=None,
                 llm_session=None, sec_session=None, congress_store=None, clock=None,
                 implementations=IMPLEMENTATIONS, monotonic=None):
        """`market_data`: a provider, or None for AlpacaProvider from `keys` and config.py (no cache)."""
        self.season_file = Path(season_file)
        self.db_path = Path(db_path)
        self.keys = keys
        self.models_file = models_file
        self.market_data = market_data
        self.llm_session = llm_session
        self.sec_session = sec_session
        self.congress_store = congress_store
        self.clock = clock or (lambda: datetime.now(UTC))
        self.implementations = implementations
        self.monotonic = monotonic

    def checks(self):
        return (("keys", self.check_keys), ("season", self.check_season), ("competitors", self.check_competitors),
                ("calendar", self.check_calendar), ("models", self.check_models), ("data", self.check_data),
                ("sec", self.check_sec), ("congress", self.check_congress))

    def run(self, out):
        """Runs every check; returns the exit status."""
        secrets = [self.keys.get(name, "") for name in SECRETS]

        def say(prefix, text):
            text = str(text)
            for secret in secrets:  # before anything else is done to the text (case 003)
                for value in {secret, secret.strip()}:
                    if value:
                        text = text.replace(value, "[hidden]")
            out(prefix + one_line(text))

        checks = self.checks()
        failed = 0
        for name, check in checks:
            notes = []
            try:
                prefix, text = f"ok   {name}: ", check(notes)
            except CheckFailed as exc:
                prefix, text = f"FAIL {name}: ", exc
                failed += 1
            except Exception as exc:  # noqa: BLE001 - one failing check never stops the others
                prefix, text = f"FAIL {name}: ", f"{type(exc).__name__}: {exc}"
                failed += 1
            say(prefix, text)
            for note in notes:
                say("  ", note)
        if failed:
            say("", f"preflight failed: {failed} of {len(checks)} checks")
            return 1
        say("", "preflight passed")
        return 0

    # ---- the checks: each returns its detail, or raises ----

    def check_keys(self, notes):
        missing = [name for name in ("ALPACA_KEY1", "ALPACA_SECRET1") if not _set(self.keys, name)]
        needed = {}  # variable -> slots using it
        for name, slot in load_models(self.models_file).slots.items():
            for spec in (slot.primary, slot.backup):
                if spec is not None:
                    needed.setdefault(KEY_NAMES[spec.provider], []).append(name)
        for variable, slots in needed.items():
            if not _set(self.keys, variable):
                missing.append(f"{variable} (needed by slot {', '.join(dict.fromkeys(slots))})")
        agent = self.keys.get("SEC_USER_AGENT", "").strip()
        if not agent:
            missing.append("SEC_USER_AGENT")
        problems = [f"empty: {', '.join(missing)}"] if missing else []
        if agent and (not EMAIL.search(agent) or not EMAIL.sub("", agent).strip()):
            problems.append("SEC_USER_AGENT needs a name and an email, for example Market2027 admin@example.com")
        if problems:
            raise CheckFailed("; ".join(problems))
        return f"ALPACA_KEY1, ALPACA_SECRET1, {', '.join(needed)} and SEC_USER_AGENT are set"

    def check_season(self, notes):
        season = load_season(self.season_file)
        if not self.db_path.is_file():
            raise CheckFailed(f"no database at {self.db_path}: run venv/bin/python scripts/season.py init")
        # immutable: reads the file only, with no lock and no side file.
        conn = sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version != SCHEMA_VERSION:
                raise CheckFailed(f"database schema version is {version}, this code expects {SCHEMA_VERSION}")
            ids = {row[0] for row in conn.execute("SELECT id FROM competitors")}
        finally:
            conn.close()
        absent = [c.id for c in season.competitors if c.id not in ids]
        if absent:
            raise CheckFailed(f"{self.db_path} has no competitor {', '.join(absent)}: check --db and --season")
        return (f"season {season.name}, database {self.db_path}, schema version {version},"
                f" {len(season.competitors)} competitors")

    def check_competitors(self, notes):
        season = load_season(self.season_file)
        ids = [c.id for c in season.competitors]
        absent = [i for i in PLAN_IDS if i not in ids]
        extra = [i for i in ids if i not in PLAN_IDS]
        if absent or extra:
            parts = ([f"missing {', '.join(absent)}"] if absent else []) + ([f"not in docs/PLAN.md {', '.join(extra)}"]
                                                                              if extra else [])
            raise CheckFailed(f"the season does not list the ten competitors: {'; '.join(parts)}")
        registry = build_registry(season, implementations=self.implementations)
        absent = [e.competitor_id for e in registry.entries() if not e.implemented]
        if absent:
            raise CheckFailed(f"not implemented: {', '.join(absent)}")
        slots = load_models(self.models_file).slots
        for competitor_id in registry.implemented():
            slot = getattr(registry.strategy(competitor_id), "slot", None)
            if slot is not None and slot not in slots:
                raise CheckFailed(f"{competitor_id} uses model slot {slot!r}, which {self.models_file} does not have")
        return f"{len(registry.implemented())} of {len(ids)} implemented"

    def check_calendar(self, notes):
        season = load_season(self.season_file)
        calendar = MarketCalendar()
        calendar.is_trading_day(self.clock().astimezone(NEW_YORK).date())
        day, last = season.start.astimezone(NEW_YORK).date(), season.end.astimezone(NEW_YORK).date()
        trading = holidays = early = 0
        while day <= last:
            session = calendar.session(day)
            if session is not None:
                trading += 1
                early += session[1].time() != CLOSE
            elif day.weekday() < 5:
                holidays += 1
            day += timedelta(days=1)
        return f"{trading} trading days, {holidays} holidays, {early} early closes in the season"

    def check_models(self, notes):
        models = load_models(self.models_file)
        keyed = {name: slot for name, slot in models.slots.items()
                 if all(_set(self.keys, KEY_NAMES[spec.provider]) for spec in (slot.primary, slot.backup) if spec)}
        for name in models.slots:
            if name not in keyed:
                notes.append(f"{name}: skipped, its key is empty (see keys)")
        lines = []  # one per model: "<slot> <role> <provider> <model>: <outcome> ..."
        code = ping(dataclasses.replace(models, slots=keyed), self.keys, self.llm_session or requests.Session(),
                    lines.append, self.monotonic)
        notes[:0] = lines
        if not keyed:
            return "skipped, every model key is empty (see keys)"
        if code != 0:
            bad = [line.split(": ", 1)[0] for line in lines if not line.split(": ", 1)[1].startswith("ok ")]
            raise CheckFailed(f"not ok: {', '.join(bad)} (see below)")
        return f"{len(lines)} models answered ok"

    def check_data(self, notes):
        provider = self.market_data
        if provider is None:
            if not (_set(self.keys, "ALPACA_KEY1") and _set(self.keys, "ALPACA_SECRET1")):
                return "skipped, the Alpaca keys are empty (see keys)"
            provider = AlpacaProvider(self.keys["ALPACA_KEY1"], self.keys["ALPACA_SECRET1"], config.ALPACA_FEED,
                                      options_feed=config.ALPACA_OPTIONS_FEED)
        failures = []
        done = []

        def step(name, call):
            try:
                found = call()
            except MarketDataError as exc:
                failures.append(f"{name}: {exc}")
                return
            if found:
                done.append(found)

        def spy():
            quotes = provider.latest_quotes(["SPY"], "stock")
            if "SPY" not in quotes:
                failures.append("SPY latest quote: no quote")
                return None
            notes.append(f"SPY quote {_age(self.clock(), quotes['SPY'])} old")  # the age after the fetch
            return "SPY quote"

        def crypto():
            pairs = load_universe("crypto")
            quotes = provider.latest_quotes(pairs, "crypto")
            now = self.clock()
            absent = [p for p in pairs if p not in quotes]
            if absent:
                failures.append(f"crypto latest quotes: no quote for {', '.join(absent)}")
            if quotes:
                oldest = max(quotes.values(), key=lambda q: now - q.timestamp.astimezone(UTC))
                notes.append(f"crypto quotes: oldest {oldest.symbol} {_age(now, oldest)} old")
            return None if absent else f"{len(pairs)} of {len(pairs)} crypto pairs"

        def bars():
            today = self.clock().astimezone(NEW_YORK).date()
            found = provider.daily_bars(["SPY"], "stock", today - timedelta(days=BAR_DAYS), today).get("SPY", [])
            if not found:
                failures.append(f"SPY daily bars: none in the last {BAR_DAYS} days")
                return None
            return f"{len(found)} SPY daily bars"

        def chain():
            quotes = provider.latest_quotes([OPTION_UNDERLYING], "stock")
            if OPTION_UNDERLYING not in quotes:
                failures.append(f"option chain: no {OPTION_UNDERLYING} quote to center it on")
                return None
            target = quotes[OPTION_UNDERLYING].price * (1 - PUT_BELOW)
            today = self.clock().astimezone(NEW_YORK).date()
            found = provider.option_chain(
                OPTION_UNDERLYING, "put", today + timedelta(days=EXPIRY_WINDOW[0]),
                today + timedelta(days=EXPIRY_WINDOW[1]), (target * (1 - STRIKE_BAND)).quantize(STRIKE_STEP, ROUND_CEILING),
                (target * (1 + STRIKE_BAND)).quantize(STRIKE_STEP, ROUND_FLOOR))
            if not found:
                failures.append(f"option chain: no {OPTION_UNDERLYING} put in the wheel's window")
                return None
            return f"{len(found)} {OPTION_UNDERLYING} put contracts"

        step("SPY latest quote", spy)
        step("crypto latest quotes", crypto)
        step("SPY daily bars", bars)
        step("option chain", chain)
        if failures:
            raise CheckFailed("; ".join(failures))
        return ", ".join(done)

    def check_sec(self, notes):
        agent = self.keys.get("SEC_USER_AGENT", "")
        if not agent.strip():
            return "skipped, SEC_USER_AGENT is empty (see keys)"
        folder = tempfile.mkdtemp(prefix="market2027-preflight-")
        try:
            client = SecClient(agent, Path(folder) / "sec_cache.db", session=self.sec_session or requests.Session())
            try:
                tickers = client.tickers(self.clock())
            except SecError as exc:
                raise CheckFailed(f"sec_error: {exc}") from None
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        return f"ticker map with {len(tickers)} tickers"

    def check_congress(self, notes):
        store = self.congress_store or CongressStore()
        if not store.path.exists():
            return f"no store yet ({store.path})"
        store.check()
        return f"store {store.path}"


def _age(now, quote):
    seconds = int((now.astimezone(UTC) - quote.timestamp.astimezone(UTC)).total_seconds())
    return f"{seconds} s"


def main(argv=None, out=print, **settings):
    """Exit 0 passed, 1 failed, 2 bad arguments. `settings` are Preflight's (tests)."""
    parser = argparse.ArgumentParser(description="Check that the season is ready to run.")
    parser.add_argument("--db", help="season database (default: the active season's)")
    parser.add_argument("--season", help="season file (needs --db; default with --db: config/season.toml)")
    args = parser.parse_args(argv)
    if args.season is not None and args.db is None:
        parser.error("--season needs --db")
    if args.db is None:
        season_file, db_path = season_paths(config.SEASON)
    else:
        season_file, db_path = args.season or DEFAULT_SEASON, args.db
    logging.getLogger("llm").addHandler(logging.NullHandler())  # the model lines say it all
    keys = settings.pop("keys", None)
    return Preflight(season_file, db_path, config_keys() if keys is None else keys, **settings).run(out)


if __name__ == "__main__":
    sys.exit(main())
