"""Season settings from config/season.toml and creating a season database."""
import os
import tomllib
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from engine import ledger

MARKETS = ("stocks", "crypto", "options")


@dataclass(frozen=True)
class Competitor:
    id: str
    name: str
    market: str
    source: str


@dataclass(frozen=True)
class Season:
    name: str
    timezone: str
    start: datetime
    end: datetime
    starting_cash: Decimal
    slippage_bps: dict
    stale_quote_seconds: dict
    competitors: tuple


def load_season(path):
    with open(path, "rb") as f:
        data = tomllib.load(f)
    tz = ZoneInfo(data["timezone"])
    if not isinstance(data["starting_cash"], str):
        # ValueError, as for any other bad setting in the file.
        raise ValueError("starting_cash must be a string, for example \"100000.00\"")  # noqa: TRY004
    competitors = []
    seen = set()
    for c in data["competitors"]:
        if c["id"] in seen:
            raise ValueError(f"competitor id {c['id']!r} repeats")
        if c["market"] not in MARKETS:
            raise ValueError(f"competitor {c['id']!r} has unknown market {c['market']!r}")
        seen.add(c["id"])
        competitors.append(Competitor(c["id"], c["name"], c["market"], c["source"]))
    return Season(
        name=data["name"],
        timezone=data["timezone"],
        start=data["start"].replace(tzinfo=tz),
        end=data["end"].replace(tzinfo=tz),
        starting_cash=Decimal(data["starting_cash"]),
        slippage_bps=dict(data["slippage_bps"]),
        stale_quote_seconds=dict(data["stale_quote_seconds"]),
        competitors=tuple(competitors),
    )


def init_season(db_path, season):
    """Create a new season database. Refuses to touch an existing file."""
    db_path = Path(db_path)
    if db_path.exists():
        raise FileExistsError(f"season database already exists: {db_path}")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive create, so a file appearing after the check above is never opened.
    os.close(os.open(db_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    conn = ledger.connect(db_path)
    try:
        ledger.create_schema(conn)
        ledger.add_competitors(conn, season.competitors, season.starting_cash)
    finally:
        conn.close()

