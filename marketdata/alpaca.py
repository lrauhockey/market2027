"""Alpaca market data over HTTP. Reads the data host only; never trades."""
import json
import re
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import requests

from engine.options import parse_contract
from marketdata.base import Bar, MarketDataError, Quote, check_adjustment
from marketdata.calendar import NEW_YORK, MarketCalendar

BASE_URL = "https://data.alpaca.markets"
BATCH_SIZE = 200
OPTION_BATCH_SIZE = 100  # Alpaca: "symbol limit is 100" on /v1beta1/options/quotes/latest
CHAIN_LIMIT = 1000  # the largest page /v1beta1/options/snapshots allows
# The contract symbols Alpaca accepts; any other symbol fails the whole request with HTTP 400.
ALPACA_OPTION = re.compile(r"[A-Z]{1,5}[0-9]{6,7}[CP][0-9]{8}")
ALPACA_ROOT = re.compile(r"[A-Z]{1,5}")
TIMEOUT = 30  # seconds per HTTP call
RETRY_DELAYS = (1, 2, 4)  # seconds to wait after each 429 without Retry-After
CRYPTO_FEED = "crypto-us"


def _timestamp(text):
    # Python 3.13 parses the trailing Z and drops digits past microseconds.
    return datetime.fromisoformat(text).astimezone(UTC)


class AlpacaProvider:
    def __init__(self, key, secret, feed="iex", session=None, sleep=time.sleep, options_feed="indicative"):
        if not key or not secret:
            raise MarketDataError("Alpaca keys missing: set ALPACA_KEY1 and ALPACA_SECRET1 in .env")
        self.feed = feed
        self.options_feed = options_feed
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
        if asset_class == "option":
            return self._option_quotes(symbols)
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
                    quote = _midpoint_quote(symbol, "crypto", CRYPTO_FEED, snapshot.get("latestQuote") or {})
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

    def _option_quotes(self, symbols):
        """Latest quotes of option contracts, at most OPTION_BATCH_SIZE per request.

        A symbol not in the form Alpaca accepts is absent (never sent: one would fail
        the whole batch). An unknown or expired contract is absent from Alpaca's reply.
        """
        accepted = [s for s in symbols if isinstance(s, str) and ALPACA_OPTION.fullmatch(s)]
        result = {}
        for batch in _batches(accepted, OPTION_BATCH_SIZE):
            path = "/v1beta1/options/quotes/latest"
            reply = self.get(path, {"symbols": ",".join(batch), "feed": self.options_feed})
            quotes = reply.get("quotes") if isinstance(reply, dict) else None
            if not isinstance(quotes, dict):
                raise MarketDataError(f"Alpaca reply for {path} has no quotes object")
            for symbol in batch:
                quote = _midpoint_quote(symbol, "option", self.options_feed, quotes.get(symbol))
                if quote:
                    result[symbol] = quote
        return result

    def option_chain(self, underlying, kind, expiry_from, expiry_to, strike_low, strike_high):
        """{contract symbol: Quote} of the underlying's puts or calls in the expiry and strike ranges.

        Only contracts with a usable quote (the bid/ask rule) are returned. Rows whose
        symbol does not parse or does not match the request are dropped. An underlying
        Alpaca cannot take as a root (`BRK.B`) has no standard contracts: no request, {}.
        """
        if kind not in ("put", "call"):
            raise ValueError(f"kind must be put or call, not {kind!r}")
        if not isinstance(underlying, str) or not ALPACA_ROOT.fullmatch(underlying):
            return {}
        path = f"/v1beta1/options/snapshots/{underlying}"
        params = {
            "feed": self.options_feed, "type": kind,
            "expiration_date_gte": expiry_from.isoformat(), "expiration_date_lte": expiry_to.isoformat(),
            "strike_price_gte": str(strike_low), "strike_price_lte": str(strike_high), "limit": CHAIN_LIMIT,
        }
        result = {}
        while True:
            page = self.get(path, params)
            snapshots = page.get("snapshots") if isinstance(page, dict) else None
            if not isinstance(snapshots, dict):
                raise MarketDataError(f"Alpaca reply for {path} has no snapshots object")
            for symbol, snapshot in snapshots.items():
                contract = parse_contract(symbol)
                if (contract is None or contract.underlying != underlying or contract.kind != kind
                        or not expiry_from <= contract.expiry <= expiry_to
                        or not strike_low <= contract.strike <= strike_high):
                    continue
                quote = _midpoint_quote(symbol, "option", self.options_feed,
                                        snapshot.get("latestQuote") if isinstance(snapshot, dict) else None)
                if quote:
                    result[symbol] = quote
            token = page.get("next_page_token")
            if not token:
                break
            params = {**params, "page_token": token}
        return result

    def daily_bars(self, symbols, asset_class, start, end, adjustment="split"):
        check_adjustment(adjustment)
        if asset_class == "stock":
            path, extra, zone = "/v2/stocks/bars", {"adjustment": adjustment, "feed": self.feed}, NEW_YORK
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


def _midpoint_quote(symbol, asset_class, feed, quote):
    """A crypto or option quote priced at the bid/ask midpoint, stamped with the bid/ask time.

    Returns None when the quote is not an object, the bid or ask is missing, not a
    finite positive number or crossed (bid above ask), or the time is missing or
    unreadable. The last trade is never used: crypto-us trades are often minutes
    old while bid and ask are current, and most option contracts trade rarely.
    """
    if not isinstance(quote, dict):
        return None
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
        asset_class=asset_class,
        price=price,
        bid=bid,
        ask=ask,
        timestamp=timestamp,
        feed=feed,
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


def _batches(symbols, size=BATCH_SIZE):
    symbols = list(dict.fromkeys(symbols))
    for i in range(0, len(symbols), size):
        yield symbols[i:i + size]
