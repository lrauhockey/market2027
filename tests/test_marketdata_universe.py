import os
import subprocess
import sys
from pathlib import Path

import pytest

from marketdata.universe import UNIVERSE_DIR, load_universe

ROOT = Path(__file__).resolve().parent.parent


def test_sp500_has_about_500_symbols_with_dots_kept():
    symbols = load_universe("sp500")
    assert 495 <= len(symbols) <= 510
    assert "BRK.B" in symbols
    assert len(set(symbols)) == len(symbols)


def test_small_mid_has_1946_unique_symbols():
    symbols = load_universe("small_mid")
    assert len(symbols) == 1946
    assert len(set(symbols)) == 1946


def test_crypto_is_usd_pairs_only():
    symbols = load_universe("crypto")
    assert symbols
    assert all(symbol.endswith("/USD") for symbol in symbols)


def test_each_list_starts_with_source_and_date_comments():
    for path in sorted(UNIVERSE_DIR.glob("*.txt")):
        lines = path.read_text().splitlines()
        header = [line for line in lines[:3] if line.startswith("#")]
        assert lines[0].startswith("#"), path.name
        assert any("2026" in line for line in header), path.name


def test_unknown_universe_raises():
    with pytest.raises(ValueError):
        load_universe("nasdaq")


def test_check_data_without_keys_prints_clear_message(tmp_path):
    # Empty values win over .env because load_dotenv never overrides set variables.
    env = {**os.environ, "ALPACA_KEY1": "", "ALPACA_SECRET1": ""}
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check_data.py")],
        check=False,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1
    assert "ALPACA_KEY1" in result.stdout and "ALPACA_SECRET1" in result.stdout
    assert "Traceback" not in result.stdout + result.stderr
    assert list(tmp_path.iterdir()) == []
