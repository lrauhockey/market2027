"""The oversold strategy's quality filter: where S09's D6 filter goes.

PLAN D6: "Buffett score 5 of 10 or better, then most oversold first": the score
filters, %R ranks. Until S09 replaces it, `pass_all` lets every candidate pass.
A filter is called once per scan with the non-held candidates in rank order and
returns {symbol: QualityResult} for each of them.
"""
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class QualityResult:
    passed: bool
    detail: Any = None  # shown in the scan report: a state store value (None, str, int, Decimal, ...)


def pass_all(symbols, context):
    return {symbol: QualityResult(passed=True, detail=None) for symbol in symbols}
