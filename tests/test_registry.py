import tomllib
from datetime import time

import pytest

from engine.registry import build_registry
from engine.schedule import market_days
from strategies import IMPLEMENTATIONS
from strategies.ai_crypto import AICrypto
from strategies.ai_stocks import AIStocks
from strategies.congress import CongressMirror
from strategies.example_spy import BuyHoldSpy
from strategies.oversold import Oversold
from strategies.trailing_stop import TrailingStop
from strategies.wheel import Wheel
from tests.runner_fakes import DEV_SEASON, ROOT, SEASON, A, B, FakeStrategy

CRYPTO = {"ai-claude-crypto": "claude", "ai-openai-crypto": "openai", "ai-nemotron-crypto": "nemotron"}
STOCKS = {"ai-claude-stocks": "claude", "ai-openai-stocks": "openai", "ai-nemotron-stocks": "nemotron"}


def test_real_season_lists_every_competitor_implemented():
    registry = build_registry(SEASON)
    entries = registry.entries()
    assert [e.competitor_id for e in entries] == [c.id for c in SEASON.competitors]
    assert len(entries) == 10
    assert registry.implemented() == (*STOCKS, *CRYPTO, "trailing-stop", "wheel", "congress", "oversold")
    assert [e.competitor_id for e in entries if not e.implemented] == []
    wheel = registry.strategy("wheel")
    assert type(wheel) is Wheel
    assert (wheel.id, wheel.slot) == ("wheel", "picker")
    congress = registry.strategy("congress")
    assert type(congress) is CongressMirror
    assert (congress.id, congress.slot) == ("congress", "picker")
    assert type(registry.strategy("oversold")) is Oversold
    trailing = registry.strategy("trailing-stop")
    assert type(trailing) is TrailingStop
    assert (trailing.id, trailing.slot) == ("trailing-stop", "picker")
    for kind, competitors in ((AIStocks, STOCKS), (AICrypto, CRYPTO)):
        for competitor_id, slot in competitors.items():
            strategy = registry.strategy(competitor_id)
            assert type(strategy) is kind
            assert (strategy.id, strategy.slot) == (competitor_id, slot)
    assert "example-spy" not in [e.competitor_id for e in entries]
    with pytest.raises(ValueError, match="unknown competitor"):
        registry.strategy("example-spy")


def test_real_season_file_lists_no_example():
    with open(ROOT / "config" / "season.toml", "rb") as f:
        ids = [c["id"] for c in tomllib.load(f)["competitors"]]
    assert not any(i.startswith("example-") for i in ids)


def test_dev_season_has_example_implemented():
    registry = build_registry(DEV_SEASON)
    [entry] = registry.entries()
    assert (entry.competitor_id, entry.implemented) == ("example-spy", True)
    assert isinstance(registry.strategy("example-spy"), BuyHoldSpy)
    assert registry.implemented() == ("example-spy",)


def test_dev_season_matches_real_season_settings():
    for field in ("timezone", "end", "starting_cash", "slippage_bps", "stale_quote_seconds"):
        assert getattr(DEV_SEASON, field) == getattr(SEASON, field)
    assert DEV_SEASON.name == "dev"
    assert DEV_SEASON.start.isoformat() == "2026-11-30T09:30:00-05:00"
    assert [(c.id, c.market) for c in DEV_SEASON.competitors] == [("example-spy", "stocks")]


def test_implementations_hold_the_example_three_crypto_three_stocks_trailing_stop_oversold_congress_and_wheel():
    assert list(IMPLEMENTATIONS) == ["example-spy", *CRYPTO, *STOCKS, "trailing-stop", "oversold", "congress",
                                     "wheel"]
    assert IMPLEMENTATIONS["wheel"] is Wheel
    assert IMPLEMENTATIONS["example-spy"] is BuyHoldSpy
    assert IMPLEMENTATIONS["trailing-stop"] is TrailingStop
    assert IMPLEMENTATIONS["oversold"] is Oversold
    assert IMPLEMENTATIONS["congress"] is CongressMirror


def test_every_implementation_is_a_real_competitor_or_an_example():
    # build_registry skips ids a season does not list, so a mistyped id is caught here.
    ids = {c.id for c in SEASON.competitors}
    assert all(key in ids or key.startswith("example-") for key in IMPLEMENTATIONS)


def test_strategy_errors_are_distinct():
    registry = build_registry(SEASON, {A: lambda: FakeStrategy(A)})
    assert registry.strategy(A).id == A
    assert registry.implemented() == (A,)
    with pytest.raises(ValueError, match="not implemented"):
        registry.strategy(B)
    with pytest.raises(ValueError, match="unknown competitor"):
        registry.strategy("nobody")


def test_class_or_factory():
    class Impl(FakeStrategy):
        def __init__(self):
            super().__init__(A)

    assert build_registry(SEASON, {A: Impl}).strategy(A).id == A


@pytest.mark.parametrize("impls", [
    {A: lambda: FakeStrategy(B)},
    {A: lambda: FakeStrategy(A, schedules=(market_days("d", time(9, 45)), market_days("d", time(10, 0))))},
])
def test_bad_registrations_raise(impls):
    with pytest.raises(ValueError):
        build_registry(SEASON, impls)


def test_strategy_needs_schedules():
    s = FakeStrategy(A)
    s.schedules = ()
    with pytest.raises(ValueError):
        build_registry(SEASON, {A: lambda: s})
    s.schedules = [market_days("d", time(9, 45))]
    with pytest.raises(ValueError):
        build_registry(SEASON, {A: lambda: s})
    s.schedules = ("d",)
    with pytest.raises(TypeError):
        build_registry(SEASON, {A: lambda: s})


def test_id_not_in_season_is_skipped():
    registry = build_registry(SEASON, {"nobody": lambda: FakeStrategy("nobody"), A: lambda: FakeStrategy(A)})
    assert registry.implemented() == (A,)


def test_unknown_example_is_skipped():
    registry = build_registry(SEASON, {"example-x": lambda: FakeStrategy("example-x"), A: lambda: FakeStrategy(A)})
    assert registry.implemented() == (A,)
