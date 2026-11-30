"""Market 2027 Flask app: the read-only leaderboard, competitor and status pages (docs/LEADERBOARD.md)."""
import argparse
from datetime import UTC, datetime
from pathlib import Path

from flask import Flask

import config  # noqa: F401 - loads .env before the app is built
from blueprints.leaderboard.routes import bp as leaderboard_bp
from blueprints.status.routes import bp as status_bp

ROOT = Path(__file__).resolve().parent
DEFAULT_SEASON = ROOT / "config" / "season.toml"
CHANGELOG = ROOT / "docs" / "CHANGELOG-season.md"


def create_app(clock=None, db_path=None, season_file=None):
    """`clock`: a zero-argument callable returning an aware datetime (default: now).

    With `db_path` the pages read that database with `season_file` (default
    config/season.toml); without it, the active season (SEASON in .env) on each request.
    """
    if season_file is not None and db_path is None:
        raise ValueError("season_file needs db_path")
    app = Flask(__name__)
    app.config["LEADERBOARD_CLOCK"] = clock or (lambda: datetime.now(UTC))
    app.config["LEADERBOARD_DB"] = db_path
    app.config["LEADERBOARD_SEASON"] = None if db_path is None else season_file or DEFAULT_SEASON
    app.config["SEASON_CHANGELOG"] = CHANGELOG
    app.register_blueprint(leaderboard_bp)
    app.register_blueprint(status_bp)
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the Market 2027 dev server.")
    parser.add_argument("--port", type=int, default=5080, help="port to listen on (default: 5080)")
    parser.add_argument("--db", help="season database to show (default: the active season's, SEASON in .env)")
    parser.add_argument("--season", help="season file (needs --db; default with --db: config/season.toml)")
    args = parser.parse_args()
    if args.season is not None and args.db is None:
        parser.error("--season needs --db")
    create_app(db_path=args.db, season_file=args.season).run(host="127.0.0.1", port=args.port)
