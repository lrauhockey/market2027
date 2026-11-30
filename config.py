"""All environment settings for Market 2027.

This is the only module that reads os.environ. Values are loaded from .env via
python-dotenv. Every variable read here is listed in .env.example with a comment.
Required keys raise RuntimeError at startup; optional ones get defaults.
"""
import os

from dotenv import load_dotenv

load_dotenv()

# Alpaca market data keys (optional: market data is unavailable without them).
ALPACA_KEY1 = os.environ.get("ALPACA_KEY1", "")
ALPACA_SECRET1 = os.environ.get("ALPACA_SECRET1", "")
# Alpaca stock data feed: "iex" (free plan) or "sip" (paid plan).
ALPACA_FEED = os.environ.get("ALPACA_FEED", "iex")
# Alpaca options data feed: "indicative" (free plan) or "opra" (paid plan).
ALPACA_OPTIONS_FEED = os.environ.get("ALPACA_OPTIONS_FEED", "indicative")
# LLM provider keys (optional: a slot whose key is empty records missing_key and is skipped).
CLAUDE_API_KEY = os.environ.get("CLAUDE_API_KEY", "")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "")
# SEC EDGAR User-Agent: the contact the SEC asks for, a name and an email, for example
# "Market2027 admin@example.com" (optional: without it the oversold quality filter makes no
# SEC request and every candidate is no_user_agent, so oversold buys nothing).
SEC_USER_AGENT = os.environ.get("SEC_USER_AGENT", "")
# Which season the app, worker and scripts use: real (config/season.toml, data/season.db, the
# default), test (the dry run: data/season-test.toml, data/test.db) or dev
# (config/season-dev.toml, data/dev.db). Any other value fails at startup.
SEASON = os.environ.get("SEASON", "real")
if SEASON not in ("dev", "test", "real"):
    raise RuntimeError(f"SEASON must be dev, test or real, not {SEASON!r}")
