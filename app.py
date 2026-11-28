"""Market 2027 Flask app."""
import argparse
from datetime import UTC, datetime
from pathlib import Path

from flask import Flask, render_template

import config  # loads .env before the app is built
from engine.season import load_season, season_paths


def create_app(clock=None):
    """`clock`: a zero-argument callable returning an aware datetime (default: now)."""
    app = Flask(__name__)
    clock = clock or (lambda: datetime.now(UTC))

    @app.get("/")
    def index():
        # Reads the active season's file only; never creates one.
        season_file, _db_path = season_paths(config.SEASON)
        if not Path(season_file).is_file():
            return render_template("index.html", name=config.SEASON, season=None)
        season = load_season(season_file)
        started = clock().astimezone(UTC) >= season.start.astimezone(UTC)
        return render_template("index.html", name=season.name, season=season, started=started)

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the Market 2027 dev server.")
    parser.add_argument("--port", type=int, default=5080, help="port to listen on (default: 5080)")
    args = parser.parse_args()
    create_app().run(host="127.0.0.1", port=args.port)
