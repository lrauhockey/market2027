"""HTTP for the status page (`/status`). GET only; season resolution and errors as on the leaderboard."""
from flask import Blueprint

from blueprints.leaderboard.routes import _page, _paths
from blueprints.status import service

bp = Blueprint("status", __name__)


@bp.get("/status")
def index():
    _name, season_file, _db_path = _paths()
    return _page("status/index.html",
                 lambda db_path, season, clock: service.status_page(db_path, season_file, season, clock))
