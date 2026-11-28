"""Turn a model's decision into orders and rejections, for any AI strategy.

A reply is `{"trades": [...], "commentary": "..."}`. Each trade is a buy
`{"symbol", "action": "buy", "usd"}` or a sell `{"symbol", "action": "sell",
"quantity"}`; any other field (a price, a limit) is ignored, since the engine
sets every price. Each item is accepted whole or rejected with the first failed
check; accepted sells come before accepted buys. See docs/AI-DECISIONS.md.
"""
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal

from engine.ledger import CRYPTO_STEP
from engine.strategy import Order
from marketdata.base import Quote

CENT = Decimal("0.01")
STEPS = {"crypto": CRYPTO_STEP, "stock": Decimal(1)}
ACTIONS = ("buy", "sell")
AMOUNT_FIELDS = {"buy": "usd", "sell": "quantity"}


@dataclass(frozen=True)
class Decision:
    orders: tuple  # accepted sells in reply order, then accepted buys in reply order
    rejections: tuple  # (seq, item, reason), by seq


def validate_reply(data):
    """The `validate` callback for complete_json: checks the shape only."""
    if not isinstance(data, dict) or not isinstance(data.get("trades"), list):
        raise ValueError('the reply must be an object with a "trades" list')  # noqa: TRY004


def usable_price(quotes, symbol, asset_class):
    """The quote price for `symbol`, or None when its quote is missing or unusable.

    The one quote check for prompts, decisions and stops: a `Quote` for this
    symbol and asset class, a finite Decimal price > 0 and an aware timestamp.
    """
    quote = quotes.get(symbol)
    if not isinstance(quote, Quote) or quote.symbol != symbol or quote.asset_class != asset_class:
        return None
    price = quote.price
    if not isinstance(price, Decimal) or not price.is_finite() or price <= 0:
        return None
    stamp = quote.timestamp
    if not isinstance(stamp, datetime) or stamp.tzinfo is None or stamp.utcoffset() is None:
        return None
    return price


def fresh_symbols(quotes, symbols, asset_class, now, stale_seconds):
    """`symbols`, in order, with a usable quote no older than the ledger allows at `now`.

    The ledger's stale rule: older than `stale_seconds` is stale, exactly at it is fresh.
    """
    limit = timedelta(seconds=stale_seconds)
    now = now.astimezone(UTC)
    return [s for s in symbols if usable_price(quotes, s, asset_class) is not None
            and now - quotes[s].timestamp.astimezone(UTC) <= limit]


def held(positions, asset_class):
    """The positions of one asset class (a holding of another class counts as none)."""
    return [p for p in positions if p["asset_class"] == asset_class]


def portfolio_value(cash, positions, quotes, asset_class):
    """Cash plus each holding of `asset_class` at its usable price, or at cost basis without one."""
    total = Decimal(cash)
    for p in held(positions, asset_class):
        price = usable_price(quotes, p["symbol"], asset_class)
        total += p["cost_basis"] if price is None else p["quantity"] * price
    return total


def _amount(value, step):
    """The amount rounded down to `step`, or None when it is not a usable positive number."""
    if isinstance(value, bool) or not isinstance(value, (int, Decimal, str)):
        return None
    try:
        number = Decimal(value)
        if not number.is_finite() or number <= 0:
            return None
        number = number.quantize(step, ROUND_DOWN)
    except (ArithmeticError, ValueError):  # not a number, or too many digits to round
        return None
    return number if number > 0 else None


def decide(trades, *, asset_class, symbols, cash, positions, quotes, slippage_bps,
           max_position, min_cash):
    """Check each trade of a reply (in order) and return a Decision.

    `positions`: the account's positions (dicts from the ledger); `quotes`:
    {symbol: Quote}; `max_position` and `min_cash`: fractions of portfolio value.
    """
    allowed = set(symbols)
    mine = {p["symbol"]: p for p in held(positions, asset_class)}
    value = portfolio_value(cash, positions, quotes, asset_class)
    slip = Decimal(slippage_bps) / 10000
    rejections = []
    sells = []
    buys = []  # (seq, item, symbol, usd, price), checked once every sell is known
    sold = {}
    proceeds = Decimal(0)

    for seq, item in enumerate(trades):
        if not isinstance(item, dict):
            rejections.append((seq, item, "invalid_item"))
            continue
        action = item.get("action")
        action = action.strip().lower() if isinstance(action, str) else None
        if action not in ACTIONS:
            rejections.append((seq, item, "invalid_action"))
            continue
        symbol = item.get("symbol")
        symbol = symbol.strip().upper() if isinstance(symbol, str) else None
        if symbol not in allowed:
            rejections.append((seq, item, "unknown_symbol"))
            continue
        step = CENT if action == "buy" else STEPS[asset_class]
        amount = _amount(item.get(AMOUNT_FIELDS[action]), step)
        if amount is None:
            rejections.append((seq, item, "invalid_amount"))
            continue
        price = usable_price(quotes, symbol, asset_class)
        if price is None:
            rejections.append((seq, item, "missing_quote"))
            continue
        if action == "buy":
            buys.append((seq, item, symbol, amount, price))
            continue
        holding = mine[symbol]["quantity"] if symbol in mine else Decimal(0)
        if sold.get(symbol, Decimal(0)) + amount > holding:
            rejections.append((seq, item, "insufficient_position"))
            continue
        sold[symbol] = sold.get(symbol, Decimal(0)) + amount
        proceeds += (amount * price * (1 - slip)).quantize(CENT, ROUND_DOWN)
        sells.append(Order(symbol, asset_class, "sell", quantity=amount))

    bought = {}
    spent = Decimal(0)
    accepted_buys = []
    for seq, item, symbol, usd, price in buys:
        holding = mine[symbol]["quantity"] if symbol in mine else Decimal(0)
        if holding * price + bought.get(symbol, Decimal(0)) + usd > max_position * value:
            rejections.append((seq, item, "position_limit"))
            continue
        if Decimal(cash) + proceeds - spent - usd < min_cash * value:
            rejections.append((seq, item, "cash_floor"))
            continue
        bought[symbol] = bought.get(symbol, Decimal(0)) + usd
        spent += usd
        accepted_buys.append(Order(symbol, asset_class, "buy", notional=usd))

    rejections.sort(key=lambda r: r[0])
    return Decision(tuple(sells + accepted_buys), tuple(rejections))
