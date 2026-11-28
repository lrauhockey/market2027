"""Warren Buffett's 10 formulas, ported from the old app's `formulas.py` in Decimal.

Pure: no I/O. Each formula gives a `Formula(key, status, value)` with status
`pass`, `fail` or `unknown`. A ratio is rounded half-even to 4 places and the
comparison uses that rounded value. The score is the number of passes; a company
passes with 5 or more (PLAN D6). See docs/OVERSOLD.md "Quality filter (S09)".
"""
from dataclasses import dataclass
from decimal import (
    MAX_EMAX,
    MIN_EMIN,
    ROUND_05UP,
    ROUND_HALF_EVEN,
    Decimal,
    localcontext,
)

PASS = "pass"
FAIL = "fail"
UNKNOWN = "unknown"
KEYS = ("cash_test", "debt_to_equity", "free_cash_flow", "roe", "current_ratio", "operating_margin",
        "asset_turnover", "interest_coverage", "earnings_stability", "capital_allocation")
PASS_SCORE = 5  # of 10 (D6)
EARNINGS_YEARS = 8  # needed, and positive ones needed to pass
PLACES = Decimal("0.0001")
HUNDRED = Decimal(100)


@dataclass(frozen=True)
class Formula:
    key: str
    status: str
    value: Decimal | int | None


def ratio(numerator, denominator):
    """numerator / denominator rounded half-even to 4 places, with no earlier rounding."""
    with localcontext() as ctx:
        ctx.Emax, ctx.Emin = MAX_EMAX, MIN_EMIN
        # Enough digits for the integer part, 4 places and a guard digit; ROUND_05UP keeps
        # the final half-even rounding correct (no double rounding).
        ctx.prec = max(numerator.adjusted() - denominator.adjusted(), 0) + 10
        ctx.rounding = ROUND_05UP
        quotient = numerator / denominator
        return quotient.quantize(PLACES, rounding=ROUND_HALF_EVEN)


def compare(key, value, above=None, below=None):
    passed = value > above if above is not None else value < below
    return Formula(key, PASS if passed else FAIL, value)


def unknown(key):
    return Formula(key, UNKNOWN, None)


def evaluate(values, earnings):
    """The 10 formulas, in order, from {input: Decimal} and the earnings history (newest first)."""
    get = values.get
    cash, short, liabilities = get("Cash"), get("ShortTermInvestments"), get("Liabilities")
    equity, net_income = get("Equity"), get("NetIncome")
    ocf, capex = get("OperatingCashFlow"), get("CapEx")
    current_assets, current_liabilities = get("CurrentAssets"), get("CurrentLiabilities")
    operating, revenue, assets = get("OperatingIncome"), get("Revenue"), get("Assets")
    interest = get("InterestExpense")

    with localcontext() as ctx:
        ctx.Emax, ctx.Emin = MAX_EMAX, MIN_EMIN
        if None in (cash, short, liabilities):
            cash_test = unknown("cash_test")
        elif liabilities == 0:
            cash_test = Formula("cash_test", PASS, None)
        else:
            cash_test = compare("cash_test", ratio(cash + short, liabilities), above=Decimal("1.0"))

        if None in (liabilities, equity):
            debt_to_equity = unknown("debt_to_equity")
        elif equity <= 0:
            debt_to_equity = Formula("debt_to_equity", FAIL, None)
        else:
            debt_to_equity = compare("debt_to_equity", ratio(liabilities, equity), below=Decimal("0.5"))

        if None in (ocf, capex, liabilities) or liabilities == 0:
            free_cash_flow = unknown("free_cash_flow")
        else:
            free_cash_flow = compare("free_cash_flow", ratio(ocf - abs(capex), liabilities), above=Decimal("0.25"))

        if None in (net_income, equity):
            roe = unknown("roe")
        elif equity <= 0:
            roe = Formula("roe", FAIL, None)
        else:
            roe = compare("roe", ratio(net_income * HUNDRED, equity), above=Decimal("15.0"))

        if None in (current_assets, current_liabilities) or current_liabilities == 0:
            current_ratio = unknown("current_ratio")
        else:
            current_ratio = compare("current_ratio", ratio(current_assets, current_liabilities), above=Decimal("1.5"))

        if None in (operating, revenue) or revenue == 0:
            operating_margin = unknown("operating_margin")
        else:
            operating_margin = compare("operating_margin", ratio(operating * HUNDRED, revenue), above=Decimal("12.0"))

        if None in (revenue, assets) or assets == 0:
            asset_turnover = unknown("asset_turnover")
        else:
            asset_turnover = compare("asset_turnover", ratio(revenue, assets), above=Decimal("0.5"))

        if None in (operating, interest) or interest == 0:
            interest_coverage = unknown("interest_coverage")
        else:
            interest_coverage = compare("interest_coverage", ratio(operating, abs(interest)), above=Decimal("3.0"))

    if len(earnings) < EARNINGS_YEARS:
        earnings_stability = unknown("earnings_stability")
    else:
        positive = sum(1 for value in earnings if value > 0)
        earnings_stability = Formula("earnings_stability", PASS if positive >= EARNINGS_YEARS else FAIL, positive)

    capital_allocation = Formula("capital_allocation", roe.status, roe.value)  # the ROE check again
    return [cash_test, debt_to_equity, free_cash_flow, roe, current_ratio, operating_margin, asset_turnover,
            interest_coverage, earnings_stability, capital_allocation]


def score(formulas):
    return sum(1 for f in formulas if f.status == PASS)
