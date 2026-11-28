"""Prompt helpers shared by the AI strategies: template filling and exact number text."""
import re
from decimal import ROUND_HALF_UP, Decimal

from marketdata.calendar import NEW_YORK

CENT = Decimal("0.01")
UNIT = Decimal("0.0001")  # shown precision of average costs and stop prices
PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def fill(template, values):
    """Replace each {{name}} in `template`; an unknown name raises KeyError."""
    return PLACEHOLDER.sub(lambda m: values[m.group(1)], template)


def number(value):
    """Exact text of a Decimal or int; anything else (a float) raises."""
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        raise TypeError(f"prompt number must be Decimal or int, not {type(value).__name__}")
    return str(value)


def usd(value):
    return "$" + format(Decimal(value).quantize(CENT, ROUND_HALF_UP), ",")


def unit_usd(value):
    return "$" + format(Decimal(value).quantize(UNIT, ROUND_HALF_UP), ",")


def percent(fraction):
    return format((fraction * 100).normalize(), "f")


def new_york_time(at):
    local = at.astimezone(NEW_YORK)
    return f"{WEEKDAYS[local.weekday()]} {local:%Y-%m-%d %H:%M} New York time ({local:%Z})"
