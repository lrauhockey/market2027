"""HTTP for the leaderboard (`/`) and competitor (`/competitor/<id>`) pages. GET only."""
import sqlite3
from pathlib import Path

from flask import Blueprint, abort, current_app, render_template

import config
from blueprints.leaderboard import service
from engine.season import load_season, season_paths

bp = Blueprint("leaderboard", __name__)
# What a read can raise: a season and database mismatch, the schema version, the database (locked).
READ_ERRORS = (ValueError, RuntimeError, sqlite3.Error)
# What a bad season file raises while it is loaded.
SEASON_ERRORS = (OSError, ValueError, KeyError, TypeError, ArithmeticError)

for _name, _format in service.FORMATS.items():
    bp.add_app_template_filter(_format, _name)


def _paths():
    """(name shown when not initialised, season file, database) from the app's settings."""
    db_path = current_app.config["LEADERBOARD_DB"]
    if db_path is None:
        season_file, db_path = season_paths(config.SEASON)
        return config.SEASON, season_file, db_path
    season_file = current_app.config["LEADERBOARD_SEASON"]
    return str(season_file), season_file, db_path


def _error(exc):
    message = " ".join(f"error: {exc}".split())  # one line
    return render_template("leaderboard/error.html", message=message), 500


def _page(template, read, competitor_id=None, **extra):
    name, season_file, db_path = _paths()
    if not Path(season_file).is_file():
        return render_template("leaderboard/missing.html", name=name)
    try:
        season = load_season(season_file)
    except SEASON_ERRORS as exc:
        return _error(exc)
    if competitor_id is not None and competitor_id not in {c.id for c in season.competitors}:
        abort(404)
    clock = current_app.config["LEADERBOARD_CLOCK"]
    now = clock()
    common = {"season": season, "state": service.season_state(season, now), "competitor_id": competitor_id, **extra}
    if not Path(db_path).is_file():
        return render_template(template, page=None, **common)
    try:
        page = read(db_path, season, clock)
    except READ_ERRORS as exc:
        return _error(exc)
    return render_template(template, page=page, **common)


@bp.get("/")
def index():
    changes = service.season_changes(current_app.config["SEASON_CHANGELOG"])
    return _page("leaderboard/index.html", service.leaderboard_page, changes=changes)


@bp.get("/competitor/<competitor_id>")
def competitor(competitor_id):
    return _page("leaderboard/competitor.html",
                 lambda db_path, season, clock: service.competitor_page(db_path, season, competitor_id, clock),
                 competitor_id)


@bp.app_errorhandler(404)
def not_found(_error):
    return render_template("leaderboard/not_found.html"), 404
