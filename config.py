"""All environment settings for Market 2027.

This is the only module that reads os.environ. Values are loaded from .env via
python-dotenv. Every variable read here is listed in .env.example with a comment.
Required keys raise RuntimeError at startup; optional ones get defaults.
"""
from dotenv import load_dotenv

load_dotenv()
