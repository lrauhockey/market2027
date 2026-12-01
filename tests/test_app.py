import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

import config
from app import create_app
from blueprints.leaderboard import routes
from engine.season import init_test_season

ROOT = Path(__file__).resolve().parent.parent
REAL_FILE = ROOT / "config" / "season.toml"


@pytest.fixture
def real(tmp_path, monkeypatch):
    # The real season file with a database that does not exist: never data/season.db.
    monkeypatch.setattr(config, "SEASON", "real")
    monkeypatch.setattr(routes, "season_paths", lambda name: (REAL_FILE, tmp_path / "absent.db"))


@pytest.fixture
def client(real):
    return create_app(lambda: datetime(2026, 12, 1, tzinfo=UTC)).test_client()


@pytest.fixture
def test_season(tmp_path, monkeypatch):
    paths = (tmp_path / "season-test.toml", tmp_path / "test.db")
    monkeypatch.setattr(config, "SEASON", "test")
    monkeypatch.setattr(routes, "season_paths", lambda name: paths if name == "test" else None)
    return paths


def test_home_page_says_season_not_started(client):
    response = client.get("/")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert '<span class="label">Season</span> 2027' in html
    assert '<span class="mono nowrap">2027-01-04 09:30</span> – <span class="nowrap"><span class="mono">2027-12-31 16:00</span> ET</span>' in html
    assert '<span class="badge badge-warning">Pre-season</span>' in html


def test_home_page_real_season_running(real):
    html = create_app(lambda: datetime(2027, 1, 4, 14, 30, tzinfo=UTC)).test_client().get("/").get_data(as_text=True)
    assert '<span class="badge badge-success">Running</span>' in html and "Pre-season" not in html


def test_home_page_shows_test_season(test_season):
    season_file, db_path = test_season
    init_test_season(season_file, db_path, REAL_FILE, datetime(2026, 12, 1, 14, 7, tzinfo=UTC))
    before = sorted(season_file.parent.iterdir())
    for now, text in ((datetime(2026, 12, 1, 14, 6, 59, tzinfo=UTC), '<span class="badge badge-warning">Pre-season</span>'),
                      (datetime(2026, 12, 1, 14, 7, tzinfo=UTC), '<span class="badge badge-success">Running</span>')):
        html = create_app(lambda now=now: now).test_client().get("/").get_data(as_text=True)
        assert '<span class="label">Season</span> test <span class="badge badge-info">Test run</span>' in html
        assert '<span class="mono nowrap">2026-12-01 09:07</span> – ' in html
        assert text in html
    assert sorted(season_file.parent.iterdir()) == before


def test_home_page_test_season_not_initialised(test_season):
    season_file, _db_path = test_season
    response = create_app().test_client().get("/")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "Season test is not initialised." in html
    assert "card strip" not in html
    assert list(season_file.parent.iterdir()) == []


def test_home_page_links_base_css(client):
    html = client.get("/").get_data(as_text=True)
    assert 'href="/static/css/base.css"' in html


def test_base_css_is_served(client):
    response = client.get("/static/css/base.css")
    assert response.status_code == 200
    css = response.get_data(as_text=True)
    assert "--surface-base" in css
    assert "#121212" in css


def test_create_app_without_env_file_or_keys(tmp_path):
    # Copy the app into a folder with no .env and run it with an empty environment.
    for name in ("app.py", "config.py"):
        shutil.copy(ROOT / name, tmp_path / name)
    for name in ("templates", "static", "engine", "blueprints", "marketdata", "strategies", "llm"):
        shutil.copytree(ROOT / name, tmp_path / name, ignore=shutil.ignore_patterns("__pycache__"))
    (tmp_path / "config").mkdir()
    shutil.copy(REAL_FILE, tmp_path / "config" / "season.toml")
    code = (
        "from app import create_app\n"
        "r = create_app().test_client().get('/')\n"
        "assert r.status_code == 200, r.status_code\n"
        "assert '<span class=\"label\">Season</span> 2027' in r.get_data(as_text=True)\n"
        "assert 'No season database yet' in r.get_data(as_text=True)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        check=False,
        cwd=tmp_path,
        env={},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "data").exists()
