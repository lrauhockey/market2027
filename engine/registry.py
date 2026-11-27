"""Which competitors of a season have strategy code, and the strategy for each."""
from dataclasses import dataclass

from engine.schedule import Schedule
from strategies import IMPLEMENTATIONS


@dataclass(frozen=True)
class Entry:
    competitor_id: str
    name: str
    implemented: bool


class Registry:
    def __init__(self, entries, strategies):
        self._entries = tuple(entries)
        self._strategies = dict(strategies)

    def entries(self):
        """Every competitor of the season, in file order."""
        return self._entries

    def implemented(self):
        """Ids of the competitors that have a strategy, in file order."""
        return tuple(e.competitor_id for e in self._entries if e.implemented)

    def strategy(self, competitor_id):
        if competitor_id in self._strategies:
            return self._strategies[competitor_id]
        if any(e.competitor_id == competitor_id for e in self._entries):
            raise ValueError(f"competitor {competitor_id!r} is not implemented yet")
        raise ValueError(f"unknown competitor {competitor_id!r}")


def _check_strategy(key, strategy):
    if strategy.id != key:
        raise ValueError(f"strategy registered as {key!r} has id {strategy.id!r}")
    schedules = strategy.schedules
    if not isinstance(schedules, tuple) or not schedules:
        raise ValueError(f"strategy {key!r} needs a tuple of at least one schedule")
    names = set()
    for schedule in schedules:
        if not isinstance(schedule, Schedule):
            raise TypeError(f"strategy {key!r} has a schedule that is not a Schedule")
        if schedule.name in names:
            raise ValueError(f"strategy {key!r} has two schedules named {schedule.name!r}")
        names.add(schedule.name)


def build_registry(season, implementations=IMPLEMENTATIONS):
    ids = {c.id for c in season.competitors}
    strategies = {}
    for key, factory in implementations.items():
        if key not in ids:
            # A season may list a subset: examples run only in dev and tests, and the dev
            # season lists no contest competitor. tests/test_registry.py checks every key.
            continue
        strategy = factory()
        _check_strategy(key, strategy)
        strategies[key] = strategy
    entries = [Entry(c.id, c.name, c.id in strategies) for c in season.competitors]
    return Registry(entries, strategies)
