"""The trailing stop ladder: one pure rule check per price (PLAN section 4, "Trailing stop").

No I/O, clock, database, market data or LLM; `Decimal` only. Thresholds are
relative to the first entry price. The add sizes are parameters, so the congress
mirror (S15) can reuse `check` with its own sizes. See docs/AI-DECISIONS.md.
"""
from dataclasses import dataclass, replace
from decimal import Decimal

HARD_EXIT = Decimal("0.25")  # below entry: sell all, trailing or not
ADD_20_AT = Decimal("0.20")  # below entry: add (once)
ADD_15_AT = Decimal("0.15")  # below entry: add (once)
STOP_LOSS = Decimal("0.10")  # below entry: sell all if no add has happened
TRAIL_START = Decimal("0.10")  # above entry: start trailing
TRAIL_GAP = Decimal("0.05")  # below the highest price: sell all while trailing


@dataclass(frozen=True)
class Ladder:
    entry_price: Decimal
    added_15: bool = False
    added_20: bool = False
    trailing: bool = False
    high: Decimal | None = None  # highest price seen since trailing started


@dataclass(frozen=True)
class Step:
    action: str  # "hold", "add" or "sell_all"
    reason: str  # hold, trailing, trail_start, add_15, add_20, stop_loss, hard_exit or trailing_stop
    notional: Decimal | None  # dollars, for an add only
    ladder: Ladder  # the input with only `trailing` and `high` updated


def _check_amount(name, value):
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        raise TypeError(f"{name} must be a Decimal or int, not {type(value).__name__}")
    if isinstance(value, Decimal) and not value.is_finite():
        raise ValueError(f"{name} must be finite, not {value}")
    if value <= 0:
        raise ValueError(f"{name} must be > 0, not {value}")


def check(ladder, price, *, add_15, add_20) -> Step:
    """The first rule that matches `price`; at or past a threshold counts as reached.

    `add_15` and `add_20` are the dollar sizes of the two adds. `check` never
    marks an add done: the caller does that once the add's fill is seen.
    """
    if not isinstance(ladder, Ladder):
        raise TypeError(f"ladder must be a Ladder, not {type(ladder).__name__}")
    _check_amount("entry_price", ladder.entry_price)
    _check_amount("price", price)
    _check_amount("add_15", add_15)
    _check_amount("add_20", add_20)
    if ladder.trailing:
        if ladder.high is None:
            raise ValueError("a trailing ladder needs a high")
        _check_amount("high", ladder.high)

    entry = ladder.entry_price
    if price <= entry * (1 - HARD_EXIT):
        return Step("sell_all", "hard_exit", None, ladder)
    if ladder.trailing:
        high = max(ladder.high, price)
        moved = replace(ladder, high=high)
        if price <= high * (1 - TRAIL_GAP):
            return Step("sell_all", "trailing_stop", None, moved)
        return Step("hold", "trailing", None, moved)
    if price <= entry * (1 - ADD_20_AT) and not ladder.added_20:
        return Step("add", "add_20", add_20, ladder)
    if price <= entry * (1 - ADD_15_AT) and not ladder.added_15:
        return Step("add", "add_15", add_15, ladder)
    if price <= entry * (1 - STOP_LOSS) and not (ladder.added_15 or ladder.added_20):
        return Step("sell_all", "stop_loss", None, ladder)
    if price >= entry * (1 + TRAIL_START):
        return Step("hold", "trail_start", None, replace(ladder, trailing=True, high=price))
    return Step("hold", "hold", None, ladder)
