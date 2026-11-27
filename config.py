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
# LLM provider keys (optional: a slot whose key is empty records missing_key and is skipped).
CLAUDE_API_KEY = os.environ.get("CLAUDE_API_KEY", "")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "")
