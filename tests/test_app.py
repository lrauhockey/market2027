import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from app import create_app

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def client():
    return create_app().test_client()


def test_home_page_says_season_not_started(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "The season has not started" in response.get_data(as_text=True)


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
    for name in ("templates", "static"):
        shutil.copytree(ROOT / name, tmp_path / name)
    code = (
        "from app import create_app\n"
        "r = create_app().test_client().get('/')\n"
        "assert r.status_code == 200, r.status_code\n"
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
