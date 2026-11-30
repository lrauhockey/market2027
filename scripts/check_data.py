"""Report what the Alpaca market data plan returns for our universes.

Run from the repo root: venv/bin/python scripts/check_data.py
Reads market data only. Sends no order and writes no file.
"""
import statistics
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from engine.options import parse_contract
from marketdata.alpaca import CHAIN_LIMIT, AlpacaProvider, _midpoint_quote
from marketdata.base import STALENESS_LIMITS, MarketDataError, is_stale
from marketdata.calendar import NEW_YORK
from marketdata.universe import load_universe
from strategies.wheel import (
    CALL_ABOVE,
    EXPIRY_WINDOW,
    PRICE_MAX,
    PRICE_MIN,
    PUT_BELOW,
    STRIKE_BAND,
)
from worker import one_line

UNIVERSES = (("sp500", "stock"), ("small_mid", "stock"), ("crypto", "crypto"))
BAR_PATHS = {"stock": "/v2/stocks/bars", "crypto": "/v1beta3/crypto/us/bars"}
# Liquid S&P 500 names usually priced $20 to $150; the first OPTION_SAMPLE in that range are probed.
OPTION_CANDIDATES = ("KO", "PFE", "BAC", "CSCO", "T", "WFC", "INTC", "VZ", "CMCSA", "MRK", "DIS", "NKE")
OPTION_SAMPLE = 6
UNKNOWN_CONTRACTS = ("KO250117P00060000", "ZZZZ270115P00060000")  # expired; no such root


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
        print(f"sip feed for SPY: not allowed ({one_line(exc)})")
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
        print(one_line(f"{symbol} daily bars {start} to {end}: {len(bars)} bars, latest day {last_day},"
                       f" raw timestamp {latest}"))


def _raw_chain(provider, underlying, kind, low, high, start, end):
    """Every snapshot row of the chain request, unfiltered: [(symbol, latestQuote)]."""
    params = {"feed": provider.options_feed, "type": kind, "expiration_date_gte": start.isoformat(),
              "expiration_date_lte": end.isoformat(), "strike_price_gte": str(low),
              "strike_price_lte": str(high), "limit": CHAIN_LIMIT}
    rows = []
    while True:
        page = provider.get(f"/v1beta1/options/snapshots/{underlying}", params)
        rows += [(symbol, (snap or {}).get("latestQuote")) for symbol, snap in (page.get("snapshots") or {}).items()]
        if not page.get("next_page_token"):
            return rows
        params = {**params, "page_token": page["next_page_token"]}


def _why_unparsed(symbol, underlying):
    if not isinstance(symbol, str):
        return "not a string"
    contract = parse_contract(symbol)
    if contract is None:
        return "not an OCC symbol"
    if contract.underlying != underlying:
        return f"root {contract.underlying} is not {underlying} (adjusted contract)"
    return None


def check_options(provider):
    """The options probe: chains around the wheel's strikes, quote ages and spreads, opra, bad symbols."""
    print(f"Options, feed {provider.options_feed}:")
    stocks = provider.latest_quotes(list(OPTION_CANDIDATES), "stock")
    sample = [s for s in OPTION_CANDIDATES if s in stocks and PRICE_MIN <= stocks[s].price <= PRICE_MAX]
    sample = sample[:OPTION_SAMPLE]
    today = datetime.now(NEW_YORK).date()
    start, end = today + timedelta(days=EXPIRY_WINDOW[0]), today + timedelta(days=EXPIRY_WINDOW[1])
    returned, failed, contracts = 0, {}, []
    for symbol in sample:
        price = stocks[symbol].price
        for kind, target in (("put", price * (1 - PUT_BELOW)), ("call", price * (1 + CALL_ABOVE))):
            low = (target * (1 - STRIKE_BAND)).quantize(Decimal("0.001"))
            high = (target * (1 + STRIKE_BAND)).quantize(Decimal("0.001"))
            rows = _raw_chain(provider, symbol, kind, low, high, start, end)
            returned += len(rows)
            for contract_symbol, quote in rows:
                why = _why_unparsed(contract_symbol, symbol)
                if why:
                    failed[why] = failed.get(why, 0) + 1
                    continue
                contracts.append((contract_symbol, _midpoint_quote(contract_symbol, "option",
                                                                    provider.options_feed, quote)))
        print(f"  {symbol} at {price}: window {start} to {end}")
    usable = [q for _s, q in contracts if q is not None]
    print(f"  chain: {returned} contracts returned for {', '.join(sample)}, {len(contracts)} parsed,"
          f" {len(usable)} with a usable quote")
    print(f"  parse failures: {sum(failed.values())}"
          + "".join(f"; {why}: {count}" for why, count in sorted(failed.items())))
    latest = provider.latest_quotes([s for s, _q in contracts], "option")
    now = datetime.now(UTC)
    print(f"  latest quotes: {len(latest)} of {len(contracts)} contracts have a usable quote"
          f" ({len(latest) * 100 // max(len(contracts), 1)}%)")
    if latest:
        ages = sorted((now - q.timestamp).total_seconds() for q in latest.values())
        spreads = sorted(q.ask - q.bid for q in latest.values())
        limit = STALENESS_LIMITS["option"].total_seconds()
        print(f"  quote age (s): min {ages[0]:.0f}, median {statistics.median(ages):.0f}, max {ages[-1]:.0f};"
              f" older than {limit:.0f} s: {sum(1 for a in ages if a > limit)}")
        print(f"  median bid/ask spread: {statistics.median(spreads)}")
    feeds = sorted({q.feed for q in latest.values()})
    print(f"  feed: {', '.join(feeds) or 'none'}")
    probe = next(iter(latest), None) or (contracts[0][0] if contracts else None)
    if probe is not None:
        opra = AlpacaProvider(config.ALPACA_KEY1, config.ALPACA_SECRET1, options_feed="opra")
        try:
            got = opra.latest_quotes([probe], "option")
        except MarketDataError as exc:
            print(f"  opra feed for {probe}: not allowed ({one_line(exc)})")
        else:
            print(f"  opra feed for {probe}: allowed, {len(got)} quote returned")
        provider.retries_seen += opra.retries_seen
        reply = provider.get("/v1beta1/options/quotes/latest",
                             {"symbols": ",".join((probe, *UNKNOWN_CONTRACTS)), "feed": provider.options_feed})
        answered = sorted(reply.get("quotes") or {})
        print("  " + one_line(f"expired or unknown contracts {', '.join(UNKNOWN_CONTRACTS)} with {probe}:"
                              f" reply holds {', '.join(answered) or 'nothing'}"))
    try:
        provider.get("/v1beta1/options/quotes/latest", {"symbols": "BAD", "feed": provider.options_feed})
    except MarketDataError as exc:
        print(f"  a symbol not in Alpaca's form (BAD): {one_line(exc)}")


def main():
    if not config.ALPACA_KEY1 or not config.ALPACA_SECRET1:
        print("ALPACA_KEY1 and ALPACA_SECRET1 are not set in .env: add them to check market data.")
        return 1
    provider = AlpacaProvider(config.ALPACA_KEY1, config.ALPACA_SECRET1, feed=config.ALPACA_FEED,
                              options_feed=config.ALPACA_OPTIONS_FEED)
    print(f"Market data check at {datetime.now(UTC):%Y-%m-%d %H:%M} UTC, stock feed {provider.feed}")
    try:
        check_universes(provider)
        check_sip(provider)
        check_bars(provider)
        check_options(provider)
    except MarketDataError as exc:
        print(f"error: {one_line(exc)}")
        return 1
    print(f"429 retries seen: {provider.retries_seen}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
