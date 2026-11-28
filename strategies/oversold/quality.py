"""The oversold strategy's quality filter: PLAN D6, the Buffett score.

PLAN D6: "Buffett score 5 of 10 or better, then most oversold first": the score
filters, %R ranks. A filter is called once per scan with the non-held candidates
in rank order and returns {symbol: QualityResult} for each of them. The default
is `BuffettFilter` on SEC data; `pass_all` lets every candidate pass (tests).
"""
from dataclasses import dataclass
from typing import Any

from marketdata.sec import DEFAULT_CACHE, CompanyFacts, SecClient
from strategies.oversold import buffett


@dataclass(frozen=True)
class QualityResult:
    passed: bool
    detail: Any = None  # shown in the scan report: a state store value (None, str, int, Decimal, ...)


def pass_all(symbols, context):
    return {symbol: QualityResult(passed=True, detail=None) for symbol in symbols}


class BuffettFilter:
    """Passes a candidate whose Buffett score is 5 or more; missing SEC data does not pass."""

    def __init__(self, client):
        self.client = client

    def __call__(self, symbols, context):
        found = self.client.lookup(list(symbols), context.clock())
        return {symbol: result(found[symbol]) for symbol in symbols}


def result(facts):
    """QualityResult from CompanyFacts, or from an Unavailable reason (score 0, all unknown)."""
    if isinstance(facts, CompanyFacts):
        formulas = buffett.evaluate(facts.values, facts.earnings)
        reason, cik = None, facts.cik
        period_end = None if facts.period_end is None else facts.period_end.isoformat()
    else:
        formulas = [buffett.unknown(key) for key in buffett.KEYS]
        reason, cik, period_end = facts.reason, facts.cik, None
    score = buffett.score(formulas)
    return QualityResult(passed=score >= buffett.PASS_SCORE, detail={
        "score": score, "unknown": sum(1 for f in formulas if f.status == buffett.UNKNOWN),
        "reason": reason, "cik": cik, "period_end": period_end,
        "formulas": [{"key": f.key, "status": f.status, "value": f.value} for f in formulas],
    })


def default_filter():
    """BuffettFilter on a SecClient with config.SEC_USER_AGENT (read here) and the default cache."""
    import config

    return BuffettFilter(SecClient(config.SEC_USER_AGENT, DEFAULT_CACHE))
