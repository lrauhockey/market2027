import os
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from engine.ledger import Ledger
from engine.season import init_season, load_season

ROOT = Path(__file__).resolve().parent.parent
SEASON_TOML = ROOT / "config" / "season.toml"
PLAN_IDS = [
    "ai-claude-stocks", "ai-openai-stocks", "ai-nemotron-stocks",
    "ai-claude-crypto", "ai-openai-crypto", "ai-nemotron-crypto",
    "trailing-stop", "wheel", "congress", "oversold",
]
NY = ZoneInfo("America/New_York")


class _Open:
    def is_open(self, asset_class, at):
        return True


def test_load_season_matches_plan():
    season = load_season(SEASON_TOML)
    assert [c.id for c in season.competitors] == PLAN_IDS
    assert season.start == datetime(2027, 1, 4, 9, 30, tzinfo=NY)
    assert season.end == datetime(2027, 12, 31, 16, 0, tzinfo=NY)
    assert season.start.tzinfo is not None and season.end.tzinfo is not None
    assert season.slippage_bps == {"stock": 5, "crypto": 25}
    assert season.starting_cash == Decimal("100000.00")
    assert {c.market for c in season.competitors} == {"stocks", "crypto", "options"}


@pytest.mark.parametrize("change, message", [
    ('starting_cash = "100000.00"', "starting_cash = 100000"),
    ('id = "wheel"', 'id = "oversold"'),
    ('market = "options"', 'market = "forex"'),
])
def test_load_season_rejects_bad_config(tmp_path, change, message):
    path = tmp_path / "season.toml"
    path.write_text(SEASON_TOML.read_text().replace(change, message))
    with pytest.raises(ValueError):
        load_season(path)


def test_init_season_creates_competitors_and_refuses_overwrite(tmp_path):
    season = load_season(SEASON_TOML)
    db = tmp_path / "nested" / "season.db"
    init_season(db, season)
    ledger = Ledger(db, season, _Open(), lambda: datetime(2027, 1, 4, 10, tzinfo=NY))
    for cid in PLAN_IDS:
        assert ledger.cash(cid) == Decimal("100000.00")
        assert ledger.starting_cash(cid) == Decimal("100000.00")
    ledger.close()

    before = db.read_bytes()
    mtime = os.stat(db).st_mtime_ns
    with pytest.raises(FileExistsError):
        init_season(db, season)
    assert db.read_bytes() == before
    assert os.stat(db).st_mtime_ns == mtime


def test_ledger_never_creates_a_database(tmp_path):
    season = load_season(SEASON_TOML)
    db = tmp_path / "missing.db"
    with pytest.raises(FileNotFoundError):
        Ledger(db, season, _Open(), lambda: datetime(2027, 1, 4, 10, tzinfo=NY))
    assert not db.exists()


def test_options_competitor_needs_an_option_stale_limit(tmp_path):
    path = tmp_path / "season.toml"
    path.write_text(SEASON_TOML.read_text().replace("option = 1200\n", ""))
    with pytest.raises(ValueError, match=r"option = <seconds> under \[stale_quote_seconds\]"):
        load_season(path)
    assert load_season(SEASON_TOML).stale_quote_seconds == {"stock": 300, "crypto": 300, "option": 1200}
    # A season with no options competitor needs no option entry.
    dev = (ROOT / "config" / "season-dev.toml").read_text().replace("option = 1200\n", "")
    (tmp_path / "dev.toml").write_text(dev)
    assert "option" not in load_season(tmp_path / "dev.toml").stale_quote_seconds


def test_a_season_without_the_option_limit_is_one_error_line(tmp_path):
    from scripts.run_strategy import main
    path = tmp_path / "season.toml"
    path.write_text(SEASON_TOML.read_text().replace("option = 1200\n", ""))
    db = tmp_path / "season.db"
    init_season(db, load_season(SEASON_TOML))
    out = []
    assert main(["--list", "--db", str(db), "--season", str(path)], out.append) == 2
    assert len(out) == 1 and out[0].startswith("error: stale_quote_seconds has no option entry")
