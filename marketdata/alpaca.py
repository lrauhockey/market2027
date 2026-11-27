"""Alpaca market data over HTTP. Reads the data host only; never trades."""
import json
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import requests

from marketdata.base import Bar, MarketDataError, Quote
from marketdata.calendar import NEW_YORK, MarketCalendar

BASE_URL = "https://data.alpaca.markets"
BATCH_SIZE = 200
TIMEOUT = 30  # seconds per HTTP call
RETRY_DELAYS = (1, 2, 4)  # seconds to wait after each 429 without Retry-After
CRYPTO_FEED = "crypto-us"


def _timestamp(text):
    # Python 3.13 parses the trailing Z and drops digits past microseconds.
    return datetime.fromisoformat(text).astimezone(UTC)


class AlpacaProvider:
    def __init__(self, key, secret, feed="iex", session=None, sleep=time.sleep):
        if not key or not secret:
            raise MarketDataError("Alpaca keys missing: set ALPACA_KEY1 and ALPACA_SECRET1 in .env")
        self.feed = feed
        self.calendar = MarketCalendar()
        self.retries_seen = 0  # 429 responses retried, for check_data.py
        self._headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
        self._session = session or requests.Session()
        self._sleep = sleep

    def get(self, path, params):
        """One GET on the data host, retrying HTTP 429. Returns parsed JSON."""
        for attempt in range(len(RETRY_DELAYS) + 1):
            try:
                response = self._session.get(
                    BASE_URL + path, params=params, headers=self._headers, timeout=TIMEOUT
                )
            except requests.RequestException as exc:
                raise MarketDataError(f"request to {path} failed: {type(exc).__name__}") from None
            if response.status_code != 429:
                break
            if attempt == len(RETRY_DELAYS):
                raise MarketDataError(f"Alpaca rate limit (HTTP 429) on {path}: gave up after {attempt + 1} attempts")
            self.retries_seen += 1
            retry_after = response.headers.get("Retry-After", "")
            self._sleep(int(retry_after) if retry_after.isdigit() else RETRY_DELAYS[attempt])
        if not 200 <= response.status_code < 300:
            raise MarketDataError(f"Alpaca returned HTTP {response.status_code} for {path}: {response.text[:200]}")
        return json.loads(response.text, parse_float=Decimal)

    def latest_quotes(self, symbols, asset_class):
        result = {}
        for batch in _batches(symbols):
            params = {"symbols": ",".join(batch)}
            if asset_class == "stock":
                snapshots = self.get("/v2/stocks/snapshots", {**params, "feed": self.feed})
                feed = self.feed
            elif asset_class == "crypto":
                snapshots = self.get("/v1beta3/crypto/us/snapshots", params).get("snapshots") or {}
                feed = CRYPTO_FEED
            else:
                raise ValueError(f"unknown asset class {asset_class!r}")
            for symbol in batch:
                snapshot = snapshots.get(symbol) or {}
                if asset_class == "crypto":
                    quote = _crypto_quote(symbol, snapshot.get("latestQuote") or {})
                    if quote:
                        result[symbol] = quote
                    continue
                trade = snapshot.get("latestTrade")
                if not trade:
                    continue
                quote = snapshot.get("latestQuote") or {}
                result[symbol] = Quote(
                    symbol=symbol,
                    asset_class=asset_class,
                    price=Decimal(trade["p"]),
                    bid=Decimal(quote["bp"]) if "bp" in quote else None,
                    ask=Decimal(quote["ap"]) if "ap" in quote else None,
                    timestamp=_timestamp(trade["t"]),
                    feed=feed,
                )
        return result

    def daily_bars(self, symbols, asset_class, start, end):
        if asset_class == "stock":
            path, extra, zone = "/v2/stocks/bars", {"adjustment": "split", "feed": self.feed}, NEW_YORK
        elif asset_class == "crypto":
            path, extra, zone = "/v1beta3/crypto/us/bars", {}, UTC
        else:
            raise ValueError(f"unknown asset class {asset_class!r}")
        result = {}
        for batch in _batches(symbols):
            # Ask one day wider on each side, then keep bars whose own day is in range.
            params = {
                "symbols": ",".join(batch),
                "timeframe": "1Day",
                "start": (start - timedelta(days=1)).isoformat(),
                "end": (end + timedelta(days=1)).isoformat(),
                "limit": 10000,
                **extra,
            }
            while True:
                page = self.get(path, params)
                for symbol, rows in (page.get("bars") or {}).items():
                    for row in rows:
                        day = _timestamp(row["t"]).astimezone(zone).date()
                        if start <= day <= end:
                            result.setdefault(symbol, []).append(Bar(
                                day=day,
                                open=Decimal(row["o"]),
                                high=Decimal(row["h"]),
                                low=Decimal(row["l"]),
                                close=Decimal(row["c"]),
                                volume=Decimal(row["v"]),
                            ))
                token = page.get("next_page_token")
                if not token:
                    break
                params = {**params, "page_token": token}
        for rows in result.values():
            rows.sort(key=lambda bar: bar.day)
        return result


def _crypto_quote(symbol, quote):
    """A crypto quote priced at the bid/ask midpoint, stamped with the bid/ask time.

    Returns None when the bid or ask is missing, not a finite positive number or
    crossed (bid above ask), or the time is missing or unreadable. The last trade
    is never used: crypto-us trades are often minutes old while bid and ask are current.
    """
    bid, ask = _positive(quote.get("bp")), _positive(quote.get("ap"))
    if bid is None or ask is None or bid > ask:
        return None
    try:
        timestamp = _timestamp(quote["t"])
        price = (bid + ask) / 2
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return None
    return Quote(
        symbol=symbol,
        asset_class="crypto",
        price=price,
        bid=bid,
        ask=ask,
        timestamp=timestamp,
        feed=CRYPTO_FEED,
    )


def _positive(value):
    """value as a finite Decimal above zero, or None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(value)
    except (ArithmeticError, TypeError, ValueError):
        return None
    return number if number.is_finite() and number > 0 else None


def _batches(symbols):
    symbols = list(dict.fromkeys(symbols))
    for i in range(0, len(symbols), BATCH_SIZE):
        yield symbols[i:i + BATCH_SIZE]
