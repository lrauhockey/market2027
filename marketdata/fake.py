"""In-memory market data for tests and offline development."""
from engine.options import parse_contract, usable_option_quote
from marketdata.base import check_adjustment
from marketdata.calendar import MarketCalendar


class FakeProvider:
    def __init__(self, quotes=None, bars=None):
        """quotes: {symbol: Quote}. bars: {symbol: [Bar, ...]}."""
        self.calendar = MarketCalendar()
        self._quotes = dict(quotes or {})
        self._bars = {symbol: list(rows) for symbol, rows in (bars or {}).items()}

    def set_quote(self, quote):
        """Store one quote of any asset class; option quotes use their OCC contract symbol."""
        self._quotes[quote.symbol] = quote

    def set_quotes(self, quotes):
        """Replace every quote with {symbol: Quote}."""
        self._quotes = dict(quotes)

    def set_bars(self, symbol, bars):
        self._bars[symbol] = list(bars)

    def latest_quotes(self, symbols, asset_class):
        return {
            symbol: self._quotes[symbol]
            for symbol in symbols
            if symbol in self._quotes and self._quotes[symbol].asset_class == asset_class
        }

    def option_chain(self, underlying, kind, expiry_from, expiry_to, strike_low, strike_high):
        """The stored option quotes of that underlying and kind in the ranges, with a usable quote."""
        result = {}
        for symbol, quote in self._quotes.items():
            contract = parse_contract(symbol)
            if (contract is None or contract.underlying != underlying or contract.kind != kind
                    or not expiry_from <= contract.expiry <= expiry_to
                    or not strike_low <= contract.strike <= strike_high):
                continue
            if usable_option_quote(quote, symbol):
                result[symbol] = quote
        return result

    def daily_bars(self, symbols, asset_class, start, end, adjustment="split"):
        """The stored bars, for either adjustment."""
        check_adjustment(adjustment)
        result = {}
        for symbol in symbols:
            rows = sorted(
                (bar for bar in self._bars.get(symbol, []) if start <= bar.day <= end),
                key=lambda bar: bar.day,
            )
            if rows:
                result[symbol] = rows
        return result
