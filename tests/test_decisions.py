from datetime import UTC, datetime
from decimal import Decimal

import pytest

from engine.decisions import decide, portfolio_value, usable_price, validate_reply
from engine.strategy import Order
from marketdata.base import Quote

NOW = datetime(2027, 1, 9, 17, 0, tzinfo=UTC)
SYMBOLS = ("BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD", "DOGE/USD")
PRICES = {"BTC/USD": "10000.00", "ETH/USD": "2000.00", "SOL/USD": "100.00", "XRP/USD": "0.50",
          "DOGE/USD": "0.08"}


def quote(symbol, price, asset_class="crypto", timestamp=NOW, quoted_symbol=None):
    return Quote(quoted_symbol or symbol, asset_class, price if not isinstance(price, str) else Decimal(price),
                 None, None, timestamp, "fake")


QUOTES = {s: quote(s, p) for s, p in PRICES.items()}


def position(symbol, quantity, cost, asset_class="crypto"):
    quantity, cost = Decimal(quantity), Decimal(cost)
    return {"symbol": symbol, "asset_class": asset_class, "quantity": quantity, "cost_basis": cost,
            "average_cost": cost / quantity}


def run(trades, cash="1000.00", positions=(), quotes=QUOTES, asset_class="crypto", symbols=SYMBOLS):
    return decide(trades, asset_class=asset_class, symbols=symbols, cash=Decimal(cash),
                  positions=list(positions), quotes=quotes, slippage_bps=25,
                  max_position=Decimal("0.40"), min_cash=Decimal("0.02"))


def buy(symbol, usd, **extra):
    return {"symbol": symbol, "action": "buy", "usd": usd, **extra}


def sell(symbol, quantity, **extra):
    return {"symbol": symbol, "action": "sell", "quantity": quantity, **extra}


def reasons(decision):
    return [(seq, reason) for seq, _, reason in decision.rejections]


# ---- cash floor ----

def test_buy_leaving_cash_below_two_percent_is_rejected():
    # Portfolio value 1000: 40% per symbol is 400, 2% cash is 20.
    trades = [buy("BTC/USD", "400.00"), buy("ETH/USD", "400.00"), buy("SOL/USD", "180.01")]
    decision = run(trades)
    assert reasons(decision) == [(2, "cash_floor")]
    assert decision.orders == (Order("BTC/USD", "crypto", "buy", notional=Decimal("400.00")),
                               Order("ETH/USD", "crypto", "buy", notional=Decimal("400.00")))


def test_buy_leaving_exactly_two_percent_is_accepted():
    decision = run([buy("BTC/USD", "400.00"), buy("ETH/USD", "400.00"), buy("SOL/USD", "180.00")])
    assert decision.rejections == ()
    assert [o.notional for o in decision.orders] == [Decimal("400.00"), Decimal("400.00"), Decimal("180.00")]


def test_cash_floor_counts_sell_proceeds_listed_later():
    # Cash 20 (2% of 1000 exactly), 0.098 BTC worth 980. Proceeds of 0.03 BTC: 300 x 0.9975 = 299.25.
    positions = [position("BTC/USD", "0.098", "980.00")]
    trades = [buy("ETH/USD", "299.25"), sell("BTC/USD", "0.03")]
    decision = run(trades, cash="20.00", positions=positions)
    assert decision.rejections == ()
    assert decision.orders == (Order("BTC/USD", "crypto", "sell", quantity=Decimal("0.03")),
                               Order("ETH/USD", "crypto", "buy", notional=Decimal("299.25")))
    decision = run([buy("ETH/USD", "299.26"), sell("BTC/USD", "0.03")], cash="20.00", positions=positions)
    assert reasons(decision) == [(0, "cash_floor")]
    assert [o.side for o in decision.orders] == ["sell"]


# ---- position limit ----

def test_buy_above_forty_percent_is_rejected_and_exactly_forty_accepted():
    assert reasons(run([buy("BTC/USD", "400.01")])) == [(0, "position_limit")]
    assert run([buy("BTC/USD", "400.01")]).orders == ()
    decision = run([buy("BTC/USD", "400.00")])
    assert decision.rejections == () and len(decision.orders) == 1


def test_two_buys_of_one_symbol_together_over_the_limit():
    decision = run([buy("BTC/USD", "300.00"), buy("BTC/USD", "100.01")])
    assert reasons(decision) == [(1, "position_limit")]
    assert [o.notional for o in decision.orders] == [Decimal("300.00")]
    assert run([buy("BTC/USD", "300.00"), buy("btc/usd", "100.00")]).rejections == ()


def test_existing_holding_counts_toward_the_limit():
    positions = [position("BTC/USD", "0.01", "90.00")]  # worth 100 at 10000; value 900 + 100
    assert reasons(run([buy("BTC/USD", "300.01")], cash="900.00", positions=positions)) == [(0, "position_limit")]
    assert run([buy("BTC/USD", "300.00")], cash="900.00", positions=positions).rejections == ()


def test_holding_without_quote_counts_at_cost_basis():
    positions = [position("BTC/USD", "0.01", "100.00")]
    quotes = {s: q for s, q in QUOTES.items() if s != "BTC/USD"}
    assert portfolio_value(Decimal("900.00"), positions, quotes, "crypto") == Decimal("1000.00")
    assert portfolio_value(Decimal("900.00"), positions, QUOTES, "crypto") == Decimal("1000.0000")
    # The same symbol held as stock is not part of the crypto portfolio.
    stock = [position("BTC/USD", "1", "500.00", asset_class="stock")]
    assert portfolio_value(Decimal("900.00"), stock, QUOTES, "crypto") == Decimal("900.00")


# ---- symbols ----

@pytest.mark.parametrize("item", [
    buy("BNB/USD", "10.00"), buy("BTC", "10.00"), buy("AAPL", "10.00"), buy(5, "10.00"),
    {"action": "buy", "usd": "10.00"}, sell("BTCUSD", "0.001"),
])
def test_unknown_symbol(item):
    decision = run([item, buy("ETH/USD", "10.00")])
    assert reasons(decision) == [(0, "unknown_symbol")]
    assert decision.rejections[0][1] == item
    assert decision.orders == (Order("ETH/USD", "crypto", "buy", notional=Decimal("10.00")),)


def test_symbol_and_action_are_stripped_and_cased():
    decision = run([{"symbol": " eth/usd ", "action": " BUY ", "usd": "10.00"}])
    assert decision.orders == (Order("ETH/USD", "crypto", "buy", notional=Decimal("10.00")),)


# ---- other rejections ----

@pytest.mark.parametrize(("item", "reason"), [
    ("buy BTC", "invalid_item"),
    (["BTC/USD", "buy"], "invalid_item"),
    (None, "invalid_item"),
    ({"symbol": "BTC/USD", "action": "hold"}, "invalid_action"),
    ({"symbol": "BTC/USD", "usd": "10.00"}, "invalid_action"),
    ({"symbol": "BTC/USD", "action": 1, "usd": "10.00"}, "invalid_action"),
    (buy("BTC/USD", 0), "invalid_amount"),
    (buy("BTC/USD", "-5.00"), "invalid_amount"),
    (buy("BTC/USD", Decimal(-5)), "invalid_amount"),
    (buy("BTC/USD", "abc"), "invalid_amount"),
    (buy("BTC/USD", True), "invalid_amount"),
    (buy("BTC/USD", Decimal("NaN")), "invalid_amount"),
    (buy("BTC/USD", Decimal("Infinity")), "invalid_amount"),
    (buy("BTC/USD", "Infinity"), "invalid_amount"),
    (buy("BTC/USD", Decimal("0.004")), "invalid_amount"),
    (buy("BTC/USD", "1e999999"), "invalid_amount"),
    (buy("BTC/USD", "\ud800"), "invalid_amount"),
    (buy("BTC/USD", None), "invalid_amount"),
    (buy("BTC/USD", [5]), "invalid_amount"),
    ({"symbol": "BTC/USD", "action": "buy", "quantity": "0.01"}, "invalid_amount"),
    ({"symbol": "BTC/USD", "action": "sell", "usd": "10.00"}, "invalid_amount"),
    (sell("BTC/USD", "0.000000001"), "invalid_amount"),
    (buy("BTC/USD", 1.5), "invalid_amount"),
])
def test_invalid_items(item, reason):
    positions = [position("BTC/USD", "1", "100.00")]
    decision = run([item], positions=positions)
    assert reasons(decision) == [(0, reason)]
    assert decision.orders == ()


def test_amounts_round_down():
    positions = [position("BTC/USD", "1", "100.00")]
    decision = run([buy("ETH/USD", "10.009"), sell("BTC/USD", "0.123456789")], positions=positions)
    assert decision.orders == (Order("BTC/USD", "crypto", "sell", quantity=Decimal("0.12345678")),
                               Order("ETH/USD", "crypto", "buy", notional=Decimal("10.00")))
    stock = run([sell("XYZ", "2.9")], positions=[position("XYZ", "5", "500.00", "stock")],
                quotes={"XYZ": quote("XYZ", "100.00", "stock")}, asset_class="stock", symbols=("XYZ",))
    assert stock.orders == (Order("XYZ", "stock", "sell", quantity=Decimal(2)),)
    assert reasons(run([sell("XYZ", "0.5")], positions=[position("XYZ", "5", "500.00", "stock")],
                       quotes={"XYZ": quote("XYZ", "100.00", "stock")}, asset_class="stock",
                       symbols=("XYZ",))) == [(0, "invalid_amount")]


def test_int_and_decimal_amounts_are_accepted():
    decision = run([buy("ETH/USD", 10), buy("SOL/USD", Decimal("10.5"))])
    assert [o.notional for o in decision.orders] == [Decimal("10.00"), Decimal("10.50")]


def test_missing_quote():
    quotes = {s: q for s, q in QUOTES.items() if s != "SOL/USD"}
    decision = run([buy("SOL/USD", "10.00"), sell("SOL/USD", "1")], quotes=quotes,
                   positions=[position("SOL/USD", "1", "100.00")])
    assert reasons(decision) == [(0, "missing_quote"), (1, "missing_quote")]
    assert decision.orders == ()


def test_insufficient_position():
    positions = [position("BTC/USD", "0.01", "100.00")]
    assert reasons(run([sell("BTC/USD", "0.01000001")], positions=positions)) == [(0, "insufficient_position")]
    decision = run([sell("BTC/USD", "0.006"), sell("BTC/USD", "0.005")], positions=positions)
    assert reasons(decision) == [(1, "insufficient_position")]
    assert decision.orders == (Order("BTC/USD", "crypto", "sell", quantity=Decimal("0.006")),)
    assert reasons(run([sell("ETH/USD", "1")], positions=positions)) == [(0, "insufficient_position")]


def test_sell_of_symbol_held_only_as_stock_is_refused():
    positions = [position("BTC/USD", "3", "300.00", asset_class="stock")]
    decision = run([sell("BTC/USD", "1")], positions=positions)
    assert reasons(decision) == [(0, "insufficient_position")]
    assert decision.orders == ()


def test_first_failed_check_is_the_reason():
    # Unknown symbol and bad amount: the symbol check comes first.
    assert reasons(run([buy("BNB/USD", "abc")])) == [(0, "unknown_symbol")]
    # Bad amount and missing quote: the amount check comes first.
    quotes = {s: q for s, q in QUOTES.items() if s != "SOL/USD"}
    assert reasons(run([buy("SOL/USD", "0")], quotes=quotes)) == [(0, "invalid_amount")]
    # Over the limit and below the cash floor: position_limit comes first.
    assert reasons(run([buy("BTC/USD", "999.00")])) == [(0, "position_limit")]


# ---- model prices, order ----

def test_model_price_fields_are_ignored():
    decision = run([buy("BTC/USD", "100.00", price="1.00", limit="1.00", stop="0.50")])
    assert decision.orders == (Order("BTC/USD", "crypto", "buy", notional=Decimal("100.00")),)


def test_sells_come_before_buys_in_reply_order():
    positions = [position("BTC/USD", "0.01", "100.00"), position("ETH/USD", "0.1", "200.00")]
    trades = [buy("SOL/USD", "10.00"), sell("ETH/USD", "0.05"), buy("XRP/USD", "5.00"), sell("BTC/USD", "0.01")]
    decision = run(trades, cash="700.00", positions=positions)
    assert [(o.side, o.symbol) for o in decision.orders] == [
        ("sell", "ETH/USD"), ("sell", "BTC/USD"), ("buy", "SOL/USD"), ("buy", "XRP/USD")]


def test_rejections_are_in_reply_order():
    trades = [buy("BTC/USD", "400.00"), "junk", buy("BTC/USD", "1.00"), sell("BTC/USD", "5")]
    assert reasons(run(trades)) == [(1, "invalid_item"), (2, "position_limit"), (3, "insufficient_position")]


def test_empty_trades_is_hold():
    assert run([]) == run([])
    assert run([]).orders == () and run([]).rejections == ()


# ---- quote check ----

@pytest.mark.parametrize("bad", [
    quote("BTC/USD", "0"),
    quote("BTC/USD", "-1"),
    quote("BTC/USD", "10000.00", quoted_symbol="ETH/USD"),
    quote("BTC/USD", "10000.00", asset_class="stock"),
    quote("BTC/USD", Decimal("NaN")),
    quote("BTC/USD", 10000.0),
    quote("BTC/USD", "10000.00", timestamp=datetime(2027, 1, 9, 17, 0)),
    "10000.00",
    None,
])
def test_unusable_quote_is_missing(bad):
    quotes = {**QUOTES, "BTC/USD": bad}
    assert usable_price(quotes, "BTC/USD", "crypto") is None
    assert reasons(run([buy("BTC/USD", "10.00")], quotes=quotes)) == [(0, "missing_quote")]
    assert usable_price(QUOTES, "BTC/USD", "crypto") == Decimal("10000.00")


# ---- reply shape ----

@pytest.mark.parametrize("data", [{"trades": []}, {"trades": ["junk"], "commentary": 5}])
def test_validate_reply_accepts_a_trades_list(data):
    validate_reply(data)


@pytest.mark.parametrize("data", [{}, {"trades": {}}, {"trades": "buy"}, {"trade": []}, []])
def test_validate_reply_refuses_other_shapes(data):
    with pytest.raises(ValueError, match="trades"):
        validate_reply(data)
