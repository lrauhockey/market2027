"""Symbol lists kept in config/universe/, one symbol per line."""
from pathlib import Path

UNIVERSE_DIR = Path(__file__).resolve().parent.parent / "config" / "universe"
NAMES = ("sp500", "small_mid", "crypto")


def load_universe(name):
    if name not in NAMES:
        raise ValueError(f"unknown universe {name!r}: choose one of {', '.join(NAMES)}")
    lines = (UNIVERSE_DIR / f"{name}.txt").read_text().splitlines()
    return [line.strip() for line in lines if line.strip() and not line.startswith("#")]
