"""In-memory market data for tests and offline development."""
from marketdata.calendar import MarketCalendar


class FakeProvider:
    def __init__(self, quotes=None, bars=None):
        """quotes: {symbol: Quote}. bars: {symbol: [Bar, ...]}."""
        self.calendar = MarketCalendar()
        self._quotes = dict(quotes or {})
        self._bars = {symbol: list(rows) for symbol, rows in (bars or {}).items()}

    def set_quote(self, quote):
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

    def daily_bars(self, symbols, asset_class, start, end):
        result = {}
        for symbol in symbols:
            rows = sorted(
                (bar for bar in self._bars.get(symbol, []) if start <= bar.day <= end),
                key=lambda bar: bar.day,
            )
            if rows:
                result[symbol] = rows
        return result
