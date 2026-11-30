"""In-memory, per-symbol cache in front of any market data provider."""
from datetime import timedelta

from marketdata.base import check_adjustment


class CachedProvider:
    def __init__(self, provider, now, quote_ttl=timedelta(seconds=60), bars_ttl=timedelta(hours=1)):
        """now: a callable returning the current aware datetime."""
        self.calendar = provider.calendar
        self._provider = provider
        self._now = now
        self._quote_ttl = quote_ttl
        self._bars_ttl = bars_ttl
        self._quotes = {}  # (asset_class, symbol) -> (fetched_at, Quote)
        self._bars = {}  # (asset_class, symbol, start, end, adjustment) -> (fetched_at, [Bar])

    def latest_quotes(self, symbols, asset_class):
        keys = {symbol: (asset_class, symbol) for symbol in symbols}
        self._fill(self._quotes, keys, self._quote_ttl,
                   lambda missing: self._provider.latest_quotes(missing, asset_class))
        return {symbol: self._quotes[key][1] for symbol, key in keys.items() if key in self._quotes}

    def daily_bars(self, symbols, asset_class, start, end, adjustment="split"):
        check_adjustment(adjustment)
        keys = {symbol: (asset_class, symbol, start, end, adjustment) for symbol in symbols}
        self._fill(self._bars, keys, self._bars_ttl,
                   lambda missing: self._provider.daily_bars(missing, asset_class, start, end,
                                                             adjustment=adjustment))
        return {symbol: list(self._bars[key][1]) for symbol, key in keys.items() if key in self._bars}

    def option_chain(self, underlying, kind, expiry_from, expiry_to, strike_low, strike_high):
        """Not cached: each call asks the provider."""
        return self._provider.option_chain(underlying, kind, expiry_from, expiry_to, strike_low, strike_high)

    def _fill(self, store, keys, ttl, fetch):
        """Fetch, in one call, every symbol not cached or expired, and store what comes back."""
        now = self._now()
        for key in keys.values():
            if key in store and now - store[key][0] >= ttl:
                del store[key]
        missing = [symbol for symbol, key in keys.items() if key not in store]
        if not missing:
            return
        for symbol, value in fetch(missing).items():
            store[keys[symbol]] = (now, value)
