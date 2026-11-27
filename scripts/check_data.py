"""Report what the Alpaca market data plan returns for our universes.

Run from the repo root: venv/bin/python scripts/check_data.py
Reads market data only. Sends no order and writes no file.
"""
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from marketdata.alpaca import AlpacaProvider
from marketdata.base import MarketDataError, is_stale
from marketdata.universe import load_universe

UNIVERSES = (("sp500", "stock"), ("small_mid", "stock"), ("crypto", "crypto"))
BAR_PATHS = {"stock": "/v2/stocks/bars", "crypto": "/v1beta3/crypto/us/bars"}


def check_universes(provider):
    for name, asset_class in UNIVERSES:
        symbols = load_universe(name)
        quotes = provider.latest_quotes(symbols, asset_class)
        now = datetime.now(UTC)
        missing = [symbol for symbol in symbols if symbol not in quotes]
        stale = sum(1 for quote in quotes.values() if is_stale(quote, now))
        feeds = sorted({quote.feed for quote in quotes.values()})
        print(f"{name}: {len(quotes)} of {len(symbols)} symbols returned a quote")
        print(f"  no data ({len(missing)}): {', '.join(missing) or 'none'}")
        print(f"  stale now: {stale}")
        print(f"  feed: {', '.join(feeds) or 'none'}")


def check_sip(provider):
    sip = AlpacaProvider(config.ALPACA_KEY1, config.ALPACA_SECRET1, feed="sip")
    try:
        quotes = sip.latest_quotes(["SPY"], "stock")
    except MarketDataError as exc:
        print(f"sip feed for SPY: not allowed ({exc})")
    else:
        print(f"sip feed for SPY: allowed, {len(quotes)} quote returned")
    provider.retries_seen += sip.retries_seen


def check_bars(provider):
    end = date.today()
    start = end - timedelta(days=30)
    for symbol, asset_class in (("SPY", "stock"), ("BTC/USD", "crypto")):
        bars = provider.daily_bars([symbol], asset_class, start, end).get(symbol, [])
        params = {"symbols": symbol, "timeframe": "1Day", "start": start.isoformat(), "limit": 10000}
        if asset_class == "stock":
            params["feed"] = provider.feed
        raw = (provider.get(BAR_PATHS[asset_class], params).get("bars") or {}).get(symbol) or []
        latest = raw[-1]["t"] if raw else "none"
        last_day = bars[-1].day if bars else "none"
        print(f"{symbol} daily bars {start} to {end}: {len(bars)} bars, latest day {last_day}, raw timestamp {latest}")


def main():
    if not config.ALPACA_KEY1 or not config.ALPACA_SECRET1:
        print("ALPACA_KEY1 and ALPACA_SECRET1 are not set in .env: add them to check market data.")
        return 1
    provider = AlpacaProvider(config.ALPACA_KEY1, config.ALPACA_SECRET1, feed=config.ALPACA_FEED)
    print(f"Market data check at {datetime.now(UTC):%Y-%m-%d %H:%M} UTC, stock feed {provider.feed}")
    try:
        check_universes(provider)
        check_sip(provider)
        check_bars(provider)
    except MarketDataError as exc:
        print(f"error: {exc}")
        return 1
    print(f"429 retries seen: {provider.retries_seen}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
