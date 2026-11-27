"""Example for tests and dev: buy SPY with 98% of cash once, then hold."""
from datetime import time
from decimal import ROUND_DOWN, Decimal

from engine.schedule import market_days
from engine.strategy import Order, Strategy


class BuyHoldSpy(Strategy):
    id = "example-spy"
    schedules = (market_days("open", time(9, 35)),)

    def run(self, context):
        account = context.account
        held = any(p["symbol"] == "SPY" and p["asset_class"] == "stock" for p in account.positions())
        cash = account.cash()
        if held or cash <= 0:
            return []
        notional = (cash * Decimal("0.98")).quantize(Decimal("0.01"), ROUND_DOWN)
        return [Order("SPY", "stock", "buy", notional=notional)]
