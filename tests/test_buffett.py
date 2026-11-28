import json
from datetime import date
from decimal import Decimal

import pytest

from engine.strategy import _encode
from marketdata.sec import CompanyFacts, Unavailable, extract, reduce
from strategies.oversold import buffett
from strategies.oversold.quality import BuffettFilter, result
from tests.sec_fakes import NOW, FakeResponse, facts_url, fixture, make_client

D = Decimal
B = 10 ** 9
M = 10 ** 6


class Ctx:
    """The only part of a RunContext the filter uses."""

    @staticmethod
    def clock():
        return NOW


def statuses(detail):
    return [(f["key"], f["status"], f["value"]) for f in detail["formulas"]]


def full_path(tmp_path, symbol):
    """SecClient (fake session) -> extraction -> BuffettFilter, for one fixture company."""
    client, _session, _time = make_client(tmp_path)
    [(sym, check)] = BuffettFilter(client)([symbol], Ctx()).items()
    assert sym == symbol
    return check


def walk(value):
    """Every leaf of a report value."""
    if isinstance(value, dict):
        for item in value.values():
            yield from walk(item)
    elif isinstance(value, list):
        for item in value:
            yield from walk(item)
    else:
        yield value


def assert_no_float(detail):
    for leaf in walk(detail):
        assert not isinstance(leaf, float)
    _encode(detail)  # the report encoder raises TypeError on a float or another type


# ---- the old app's sample company ----

def test_old_sample_company_scores_7(tmp_path):
    # formulas.py __main__ (in billions): cash 60, short-term investments 30, liabilities 300,
    # equity 60, operating cash flow 120, capex 10, net income 95, current assets 140,
    # current liabilities 160, operating income 120, revenue 400, assets 350, interest 3,
    # and 10 positive earnings years (2015-2024).
    check = full_path(tmp_path, "SAMP")
    assert check.passed is True
    assert check.detail["score"] == 7 and check.detail["unknown"] == 0
    assert (check.detail["reason"], check.detail["cik"], check.detail["period_end"]) == (
        None, "0000320193", "2024-12-31")
    assert statuses(check.detail) == [
        ("cash_test", "fail", D("0.3000")),  # (60 + 30) / 300 = 0.3, not > 1.0
        ("debt_to_equity", "fail", D("5.0000")),  # 300 / 60 = 5, not < 0.5
        ("free_cash_flow", "pass", D("0.3667")),  # (120 - 10) / 300 = 0.36666.. > 0.25
        ("roe", "pass", D("158.3333")),  # 95 / 60 x 100 = 158.333.. > 15
        ("current_ratio", "fail", D("0.8750")),  # 140 / 160 = 0.875, not > 1.5
        ("operating_margin", "pass", D("30.0000")),  # 120 / 400 x 100 = 30 > 12
        ("asset_turnover", "pass", D("1.1429")),  # 400 / 350 = 1.142857.. > 0.5
        ("interest_coverage", "pass", D("40.0000")),  # 120 / 3 = 40 > 3
        ("earnings_stability", "pass", 10),  # 10 of 10 years positive, 8 needed
        ("capital_allocation", "pass", D("158.3333")),  # the ROE result again
    ]
    assert_no_float(check.detail)


# ---- more fixture companies, full path ----

def test_score_exactly_5_passes(tmp_path):
    check = full_path(tmp_path, "FIVE")
    assert check.passed is True and check.detail["score"] == 5 and check.detail["unknown"] == 0
    assert check.detail["period_end"] == "2024-12-31"
    assert statuses(check.detail) == [
        ("cash_test", "fail", D("0.6000")),  # (50 + 10) / 100
        ("debt_to_equity", "pass", D("0.2500")),  # 100 / 400
        ("free_cash_flow", "pass", D("0.3500")),  # (40 - 5) / 100
        ("roe", "fail", D("7.5000")),  # 30 / 400 x 100
        ("current_ratio", "fail", D("1.2000")),  # 120 / 100
        ("operating_margin", "fail", D("10.0000")),  # 50 / 500 x 100 (2024 ASC 606 revenue, not the quarter)
        ("asset_turnover", "pass", D("1.0000")),  # 500 / 500
        ("interest_coverage", "pass", D("10.0000")),  # 50 / 5
        ("earnings_stability", "pass", 8),  # 8 positive of 9 years
        ("capital_allocation", "fail", D("7.5000")),
    ]
    assert_no_float(check.detail)


def test_score_exactly_4_fails(tmp_path):
    check = full_path(tmp_path, "FOUR")
    assert check.passed is False and check.detail["score"] == 4 and check.detail["unknown"] == 0
    assert statuses(check.detail) == [
        ("cash_test", "pass", D("1.2500")),  # (200 + 50) / 200 (the 10-K/A restated 250 to 200)
        ("debt_to_equity", "fail", D("2.0000")),  # 200 / 100
        ("free_cash_flow", "fail", D("0.0500")),  # (30 - 20) / 200
        ("roe", "fail", D("10.0000")),  # 10 / 100 x 100
        ("current_ratio", "pass", D("3.0000")),  # 300 / 100
        ("operating_margin", "fail", D("5.0000")),  # 10 / 200 x 100
        ("asset_turnover", "pass", D("0.6667")),  # 200 / 300 = 0.66666..
        ("interest_coverage", "pass", D("5.0000")),  # 10 / 2
        ("earnings_stability", "fail", 7),  # 7 positive of 10 years
        ("capital_allocation", "fail", D("10.0000")),
    ]
    assert_no_float(check.detail)


def test_missing_concepts_are_unknown_and_do_not_pass(tmp_path):
    check = full_path(tmp_path, "MISS")
    assert check.passed is False and check.detail["score"] == 2 and check.detail["unknown"] == 4
    assert statuses(check.detail) == [
        ("cash_test", "unknown", None),  # no ShortTermInvestments
        ("debt_to_equity", "fail", None),  # equity -200
        ("free_cash_flow", "fail", D("0.2083")),  # (300 - 50) / 1200 = 0.208333..
        ("roe", "fail", None),  # equity -200
        ("current_ratio", "unknown", None),  # AssetsCurrent ends 2023, no LiabilitiesCurrent
        ("operating_margin", "pass", D("25.0000")),  # 200 / 800 x 100
        ("asset_turnover", "pass", D("0.8000")),  # 800 / 1000
        ("interest_coverage", "unknown", None),  # no InterestExpense
        ("earnings_stability", "unknown", None),  # 7 years
        ("capital_allocation", "fail", None),
    ]
    assert_no_float(check.detail)


@pytest.mark.parametrize("reason,cik", [("no_user_agent", None), ("no_cik", None), ("no_facts", "0004444444"),
                                        ("sec_error", "0001111111")])
def test_a_reason_scores_0_with_10_unknowns(reason, cik):
    check = result(Unavailable(reason, cik))
    assert check.passed is False
    assert check.detail == {"score": 0, "unknown": 10, "reason": reason, "cik": cik, "period_end": None,
                            "formulas": [{"key": key, "status": "unknown", "value": None} for key in buffett.KEYS]}


def test_the_filter_makes_one_lookup_and_returns_every_symbol():
    calls = []

    class Client:
        def lookup(self, symbols, now):
            calls.append((symbols, now))
            return {s: Unavailable("no_cik") for s in symbols}

    checks = BuffettFilter(Client())(("B", "A"), Ctx())
    assert calls == [(["B", "A"], NOW)] and list(checks) == ["B", "A"]


# ---- extraction rules ----

def entry(end, val, start=None, form="10-K", filed=None):
    return {"form": form, "val": str(val), "start": start, "end": end, "filed": filed or end[:4] + "-12-31"}


def year(y, val, **kw):
    return entry(f"{y}-12-31", val, start=f"{y}-01-01", filed=f"{y + 1}-02-15", **kw)


def test_a_quarterly_duration_in_a_10k_is_ignored():
    facts = {"Revenues": [year(2024, 500), entry("2024-12-31", 140, start="2024-10-01", filed="2025-02-15")]}
    assert extract("0000000001", facts).values == {"Revenue": D(500)}
    # And from the raw fixture reply.
    reduced = reduce(json.loads(fixture("five.json"), parse_float=D))
    assert extract("0001111111", reduced).values["Revenue"] == D(500 * M)


def test_duration_bounds_are_350_to_380_days_and_other_forms_are_ignored():
    def revenue(start, form="10-K"):
        return extract("1", {"Revenues": [entry("2024-12-31", 7, start=start, form=form)]}).values

    assert revenue("2024-01-16") == {"Revenue": D(7)}  # 350 days
    assert revenue("2024-01-17") == {}  # 349
    assert revenue("2023-12-17") == {"Revenue": D(7)}  # 380
    assert revenue("2023-12-16") == {}  # 381
    assert revenue("2024-01-01", form="10-K/A") == {"Revenue": D(7)}
    assert revenue("2024-01-01", form="10-Q") == {}


def test_a_restated_value_wins_and_a_tie_takes_the_later_entry():
    restated = [entry("2024-12-31", 250, filed="2025-02-15"), entry("2024-12-31", 200, form="10-K/A",
                                                                   filed="2025-06-30")]
    assert extract("1", {"Liabilities": restated}).values == {"Liabilities": D(200)}
    assert extract("1", {"Liabilities": restated[::-1]}).values == {"Liabilities": D(200)}
    tie = [entry("2024-12-31", 1, filed="2025-02-15"), entry("2024-12-31", 2, filed="2025-02-15")]
    assert extract("1", {"Liabilities": tie}).values == {"Liabilities": D(2)}


def test_asc_606_revenue_is_used_when_revenues_is_absent_or_ends_earlier():
    asc = "RevenueFromContractWithCustomerExcludingAssessedTax"
    assert extract("1", {asc: [year(2024, 9)]}).values == {"Revenue": D(9)}
    assert extract("1", {"Revenues": [year(2022, 5)], asc: [year(2024, 9)]}).values == {"Revenue": D(9)}
    # Same end: the concept earlier in the list wins.
    assert extract("1", {"Revenues": [year(2024, 5)], asc: [year(2024, 9)]}).values == {"Revenue": D(5)}
    assert extract("1", {"SalesRevenueNet": [year(2024, 3)]}).values == {"Revenue": D(3)}
    flows = {"NetCashProvidedByOperatingActivities": [year(2024, 4)]}
    assert extract("1", flows).values == {"OperatingCashFlow": D(4)}


def test_an_input_ending_before_the_period_end_is_missing():
    facts = extract("1", {"Assets": [entry("2024-12-31", 10)], "AssetsCurrent": [entry("2023-12-31", 4)],
                          "Revenues": [year(2024, 8)]})
    assert facts.period_end == date(2024, 12, 31)
    assert facts.values == {"Assets": D(10), "Revenue": D(8)}
    assert extract("1", {}) == CompanyFacts("1", None, {}, ())


def test_comparative_prior_years_give_one_value_per_end_newest_first_at_most_10():
    entries = []
    for filed in range(2013, 2025):  # 12 10-Ks, each with its year and the two before
        for y in (filed - 2, filed - 1, filed):
            entries.append({**year(y, y - 2000), "filed": f"{filed + 1}-02-15"})
    entries.append(entry("2024-12-31", 999))  # an instant is not an earnings year
    facts = extract("1", {"NetIncomeLoss": entries})
    assert facts.earnings == tuple(D(y - 2000) for y in range(2024, 2014, -1))
    assert facts.values == {"NetIncome": D(24)}


def test_non_numbers_and_non_finite_values_are_not_annual():
    raw = {"facts": {"us-gaap": {"Assets": {"units": {"USD": [
        {"form": "10-K", "val": True, "end": "2024-12-31", "filed": "2025-01-01"},
        {"form": "10-K", "val": "5", "end": "2024-12-31", "filed": "2025-01-01"},
        {"form": "10-K", "val": D("NaN"), "end": "2024-12-31", "filed": "2025-01-01"},
        {"form": "10-K", "val": D("Infinity"), "end": "2024-12-31", "filed": "2025-01-01"},
        {"form": "10-K", "val": 5, "end": 20241231, "filed": "2025-01-01"},
        {"form": "10-K", "val": 5, "end": "2024-13-31", "filed": "2025-01-01"},
    ]}}}}}
    assert extract("1", reduce(raw)).values == {}


def evaluate(**values):
    earnings = values.pop("earnings", ())
    return {f.key: (f.status, f.value) for f in buffett.evaluate({k: D(v) for k, v in values.items()}, earnings)}


def test_earnings_stability_needs_8_years_and_8_positive():
    assert evaluate(earnings=(D(1),) * 7)["earnings_stability"] == ("unknown", None)
    assert evaluate(earnings=(D(1),) * 8 + (D(-1),))["earnings_stability"] == ("pass", 8)
    assert evaluate(earnings=(D(1),) * 7 + (D(0),) * 3)["earnings_stability"] == ("fail", 7)


@pytest.mark.parametrize("equity", ["0", "-50"])
def test_equity_at_or_below_zero_fails_de_roe_and_capital_allocation(equity):
    result_ = evaluate(Liabilities=10, Equity=equity, NetIncome=-5)
    assert [result_[k] for k in ("debt_to_equity", "roe", "capital_allocation")] == [("fail", None)] * 3


def test_cash_test_rules():
    assert evaluate(Cash=10, Liabilities=5)["cash_test"] == ("unknown", None)  # no ShortTermInvestments
    assert evaluate(Cash=10, ShortTermInvestments=0, Liabilities=0)["cash_test"] == ("pass", None)
    assert evaluate(Cash=10, ShortTermInvestments=0, Liabilities=10)["cash_test"] == ("fail", D("1.0000"))
    assert evaluate(Cash=10, ShortTermInvestments=1, Liabilities=10)["cash_test"] == ("pass", D("1.1000"))


def test_a_zero_denominator_is_unknown():
    result_ = evaluate(Liabilities=0, OperatingCashFlow=5, CapEx=1, CurrentAssets=5, CurrentLiabilities=0,
                       OperatingIncome=5, Revenue=0, Assets=0, InterestExpense=0)
    for key in ("free_cash_flow", "current_ratio", "operating_margin", "asset_turnover", "interest_coverage"):
        assert result_[key] == ("unknown", None), key


def test_ratios_round_half_even_and_compare_the_rounded_value():
    # 0.50005 rounds half-even to 0.5000 (not > 0.5: fail); 0.50015 to 0.5002.
    assert evaluate(Revenue="0.50005", Assets=1)["asset_turnover"] == ("fail", D("0.5000"))
    assert evaluate(Revenue="0.50015", Assets=1)["asset_turnover"] == ("pass", D("0.5002"))
    # 1.50004999.. rounds to 1.5000 with no double rounding through a guard digit.
    assert evaluate(CurrentAssets="1.500049999999999999999999999999999", CurrentLiabilities=1)[
        "current_ratio"] == ("fail", D("1.5000"))
    # Negative capex and interest are taken as absolute values, as in the old code.
    assert evaluate(OperatingIncome=30, InterestExpense=-10)["interest_coverage"] == ("fail", D("3.0000"))
    big = evaluate(OperatingIncome="1E+40", InterestExpense="1E-30")["interest_coverage"]
    assert big == ("pass", D("1E+70")) and big[1].as_tuple().exponent == -4  # no overflow at 74 digits


def test_every_value_is_a_decimal_or_an_int():
    for f in buffett.evaluate({"Cash": D(1), "ShortTermInvestments": D(2), "Liabilities": D(3), "Equity": D(4),
                               "NetIncome": D(5), "OperatingCashFlow": D(6), "CapEx": D(7),
                               "CurrentAssets": D(8), "CurrentLiabilities": D(9), "OperatingIncome": D(10),
                               "Revenue": D(11), "Assets": D(12), "InterestExpense": D(13)}, (D(1),) * 10):
        assert type(f.value) in (Decimal, int), f


@pytest.mark.parametrize("val", ["1e2000000000000000", "-1e2000000000000000", "1e999999999999999999",
                                 "1e100000000", "1e31", "1e-31", "-1e-2000000000000000"])
def test_an_absurd_value_never_reaches_the_formulas(tmp_path, val):
    """Through the full path: the absurd Revenue is dropped, so revenue formulas are unknown."""
    body = fixture("five.json").replace('"val": 500000000,', f'"val": {val},')
    assert body != fixture("five.json")
    client, _session, _time = make_client(tmp_path, {facts_url("FIVE"): FakeResponse(text=body)})
    [check] = BuffettFilter(client)(["FIVE"], Ctx()).values()
    rows = {f["key"]: (f["status"], f["value"]) for f in check.detail["formulas"]}
    assert rows["operating_margin"] == ("unknown", None) and rows["asset_turnover"][0] != "pass"
    assert_no_float(check.detail)
    assert all(len(str(leaf)) < 40 for leaf in walk(check.detail))


def test_values_up_to_the_exponent_limit_are_kept():
    reduced = reduce({"facts": {"us-gaap": {"Assets": {"units": {"USD": [
        {"form": "10-K", "val": D("9.9e30"), "end": "2024-12-31", "filed": "2025-01-01"}]}}}}})
    assert extract("1", reduced).values == {"Assets": D("9.9e30")}
