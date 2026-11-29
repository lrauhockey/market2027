import sqlite3
import subprocess
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from engine.registry import build_registry
from engine.runner import Runner, RunResult
from marketdata.calendar import NEW_YORK
from scripts.run_strategy import main, parse_args, run_command
from strategies import IMPLEMENTATIONS
from tests.runner_fakes import (
    DEV_SEASON,
    ROOT,
    SEASON,
    A,
    FakeClock,
    FakeStrategy,
    FreshQuotes,
    dump,
    make_db,
    make_runner,
)

ORDER = {"seq": 0, "side": "buy", "symbol": "SPY", "quantity": None, "notional_cents": 9800000,
         "status": "filled", "reject_reason": None}


class FakeRunner:
    def __init__(self, result=None, error=None):
        self.season = DEV_SEASON
        self.db_path = "dev.db"
        self.registry = build_registry(DEV_SEASON)
        self.result = result
        self.error = error
        self.calls = []

    def run_now(self, competitor_id, schedule_name=None):
        self.calls.append((competitor_id, schedule_name))
        if self.error is not None:
            raise self.error
        return self.result


def run(runner, *argv):
    out = []
    code = run_command(runner, parse_args(["--db", "x.db", *argv]), out.append)
    return code, out


def test_ok_run_prints_summary_and_orders():
    runner = FakeRunner(RunResult(7, "ok", (ORDER,)))
    code, out = run(runner, "example-spy", "--dry-run")
    assert code == 0
    assert out == ["run 7 example-spy open dry run ok 1 orders", "  0 buy SPY $98000.00 filled"]
    assert runner.calls == [("example-spy", None)]


def test_run_with_schedule_and_quantity():
    order = {**ORDER, "quantity": Decimal(3), "notional_cents": None, "status": "dry_run"}
    runner = FakeRunner(RunResult(8, "ok", (order,)))
    code, out = run(runner, "example-spy", "--dry-run", "--schedule", "open")
    assert code == 0
    assert out == ["run 8 example-spy open dry run ok 1 orders", "  0 buy SPY 3 dry_run"]
    assert runner.calls == [("example-spy", "open")]


def test_run_without_dry_run_is_refused(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        parse_args(["--db", "x.db", "example-spy"])
    assert exc.value.code == 2
    assert "manual runs are dry runs only (no manual trades): add --dry-run" in capsys.readouterr().err
    db = make_db(tmp_path, DEV_SEASON)
    before = dump(db)
    with pytest.raises(SystemExit) as exc:
        main(["example-spy", "--db", str(db), "--season", str(ROOT / "config" / "season-dev.toml")])
    assert exc.value.code == 2
    assert dump(db) == before
    names = {r[0] for r in sqlite3.connect(db).execute("SELECT name FROM sqlite_master")}
    assert "runs" not in names


def test_busy_exits_1():
    code, out = run(FakeRunner(RunResult(None, "busy")), "example-spy", "--dry-run")
    assert code == 1
    assert out == ["example-spy is already running"]


def test_error_exits_1_and_every_item_is_one_line():
    error = "RuntimeError: a b c"
    order = {**ORDER, "symbol": "S\nP\tY", "reject_reason": "why\r\nnot", "status": "error"}
    code, out = run(FakeRunner(RunResult(9, "error", (order,), "RuntimeError: a\nb\r\n\tc")), "example-spy",
                    "--dry-run")
    assert code == 1
    assert out == ["run 9 example-spy open dry run error 1 orders", "  0 buy S P Y $98000.00 error why not",
                   f"error: {error}"]
    assert all("\n" not in line and "\r" not in line and "\t" not in line for line in out)


@pytest.mark.parametrize("error", [
    ValueError("unknown competitor 'nobody'"),
    ValueError("competitor 'x' is not implemented yet"),
    ValueError("strategy 'example-spy' has no schedule named 'x\nthere'"),
])
def test_bad_requests_exit_2(error):
    code, out = run(FakeRunner(error=error), "nobody", "--dry-run")
    assert code == 2
    [line] = out
    assert line.startswith("error: ")
    assert "\n" not in line


def test_with_real_runner(tmp_path):
    db = make_db(tmp_path, DEV_SEASON)
    clock = FakeClock(datetime(2026, 11, 30, 9, 40, tzinfo=NEW_YORK))
    runner = Runner(db, DEV_SEASON, build_registry(DEV_SEASON), FreshQuotes(clock), clock)
    before = dump(db)
    code, out = run(runner, "example-spy", "--dry-run")
    assert code == 0
    assert out == ["run 1 example-spy open dry run ok 1 orders", "  0 buy SPY $98000.00 dry_run"]
    assert dump(db) == before
    for argv in (["nobody", "--dry-run"], ["example-spy", "--dry-run", "--schedule", "nope"]):
        assert run(runner, *argv)[0] == 2
    assert len(runner.runs()) == 1


def test_not_implemented_with_real_runner(tmp_path):
    db = make_db(tmp_path)
    clock = FakeClock(datetime(2027, 1, 4, 9, 40, tzinfo=NEW_YORK))
    # Every real competitor is implemented: leave one out to see the refusal.
    without_wheel = {k: v for k, v in IMPLEMENTATIONS.items() if k != "wheel"}
    runner = Runner(db, SEASON, build_registry(SEASON, without_wheel), FreshQuotes(clock), clock)
    code, out = run(runner, "wheel", "--dry-run")
    assert code == 2
    assert "not implemented" in out[0]
    assert runner.runs() == []


def test_list():
    code, out = run(FakeRunner(), "--list")
    assert code == 0
    assert out == ["season dev, database dev.db", "example-spy implemented"]


def test_main_list_on_real_database(tmp_path):
    db = make_db(tmp_path, DEV_SEASON)
    out = []
    code = main(["--list", "--db", str(db), "--season", str(ROOT / "config" / "season-dev.toml")], out.append)
    assert code == 0
    assert out == [f"season dev, database {db}", "example-spy implemented"]


def test_main_list_on_real_season_shows_the_wheel_implemented(tmp_path):
    db = make_db(tmp_path)
    out = []
    assert main(["--list", "--db", str(db)], out.append) == 0
    assert "wheel implemented" in out
    assert not any(line.endswith("not implemented") for line in out)


def test_main_missing_database(tmp_path):
    out = []
    path = tmp_path / "none.db"
    assert main(["example-spy", "--dry-run", "--db", str(path)], out.append) == 2
    assert not path.exists()


def test_needs_competitor_or_list():
    with pytest.raises(SystemExit) as exc:
        parse_args(["--db", "x.db"])
    assert exc.value.code == 2


def test_cli_list_missing_database_exits_2_without_creating():
    path = "/nonexistent.db"
    result = subprocess.run([sys.executable, "scripts/run_strategy.py", "--list", "--db", path],
                            check=False, cwd=ROOT, env={"ALPACA_KEY1": "", "ALPACA_SECRET1": ""},
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 2
    assert "no database" in result.stdout
    assert not Path(path).exists()


def test_main_mismatched_db_and_season_exits_2(tmp_path):
    db = make_db(tmp_path)
    out = []
    code = main(["example-spy", "--dry-run", "--db", str(db), "--season",
                 str(ROOT / "config" / "season-dev.toml")], out.append)
    assert code == 2
    assert out[-1] == f"error: database {db} has no competitor 'example-spy'; check --db and --season"
    names = {r[0] for r in sqlite3.connect(db).execute("SELECT name FROM sqlite_master")}
    assert "runs" not in names


def test_main_bad_season_file_exits_2(tmp_path):
    db = make_db(tmp_path)
    out = []
    assert main(["--list", "--db", str(db), "--season", str(tmp_path / "none.toml")], out.append) == 2
    [line] = out
    assert line.startswith("error: ")


def test_surrogate_error_prints(tmp_path):
    def fail(ctx):
        raise RuntimeError("bad \ud800")

    db = make_db(tmp_path)
    clock = FakeClock(datetime(2027, 1, 4, 9, 40, tzinfo=NEW_YORK))
    code, out = run(make_runner(db, [FakeStrategy(A, action=fail)], clock), A, "--dry-run")
    assert code == 1
    assert out[-1] == "error: RuntimeError: bad \\ud800"
    for line in out:
        line.encode("utf-8")


def test_main_bad_number_in_season_file_exits_2(tmp_path):
    db = make_db(tmp_path)
    text = (ROOT / "config" / "season-dev.toml").read_text()
    bad = tmp_path / "bad.toml"
    bad.write_text(text.replace('starting_cash = "100000.00"', 'starting_cash = "abc"'))
    out = []
    assert main(["--list", "--db", str(db), "--season", str(bad)], out.append) == 2
    [line] = out
    assert line.startswith("error: ")


def test_rejections_print_after_the_orders():
    rejected = (
        {"id": 1, "run_id": 9, "seq": 1, "item": '{"symbol":"BNB/USD","action":"buy","usd":"5.00"}',
         "reason": "unknown_symbol"},
        {"id": 2, "run_id": 9, "seq": 2, "item": '"new\\nline"', "reason": "invalid_item"},
    )
    order = {**ORDER, "symbol": "BTC/USD", "notional_cents": 100000, "status": "dry_run"}
    runner = FakeRunner(RunResult(9, "ok", (order,), None, rejected))
    runner.registry = build_registry(SEASON)
    code, out = run(runner, "ai-claude-crypto", "--dry-run")
    assert code == 0
    assert out == [
        "run 9 ai-claude-crypto decide dry run ok 1 orders",
        "  0 buy BTC/USD $1000.00 dry_run",
        '  rejected 1 unknown_symbol {"symbol":"BNB/USD","action":"buy","usd":"5.00"}',
        '  rejected 2 invalid_item "new\\nline"',
    ]


def test_main_bad_models_file_exits_2(tmp_path, monkeypatch):
    import worker

    db = make_db(tmp_path)
    for bad in (tmp_path / "none.toml", tmp_path / "junk.toml"):
        (tmp_path / "junk.toml").write_text("junk = [")
        monkeypatch.setattr(worker, "MODELS_FILE", bad)
        out = []
        assert main(["ai-claude-crypto", "--dry-run", "--db", str(db)], out.append) == 2
        assert out[-1].startswith("error: ")
        assert len([line for line in out if line.startswith("error")]) == 1
    assert main(["--list", "--db", str(db)], out.append) == 0
