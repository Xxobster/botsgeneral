"""MULTI-007: opt-in price of a Mark-triggered stop inside an episode (hand-calculated cases)."""

from __future__ import annotations

import pytest

from tradesim import Side
from tradesim.episode import EntryFill, EpisodeBracket

from test_episode_multi_fill import M, T0, build

SLIP = 0.00035  # market_exit_slippage of the shared test cost row
BRACKET = EpisodeBracket(stop_price=98.0, target_price=110.0)


def exit_price(rows, rule, *, side=Side.LONG, mark=None, bracket=BRACKET):
    sim = build(rows, mark=mark, stop_fill=rule)
    first = 100.0
    sim.step(T0, [EntryFill("a", first, 1.0, bracket)], side=side, max_hold_bars=10)
    sim.step(T0 + M)
    (trade,) = sim.result().trades
    return trade.exit_price


ENTRY = (100.2, 100.3, 99.9, 100.0)


def floor_tick(x):
    return int(x * 100 + 1e-9) / 100


@pytest.mark.parametrize("rule, raw", [("extreme", 96.0), ("level", 98.0), ("level_or_close", None)])
def test_interior_trigger(rule, raw):
    rows = [ENTRY, (99.5, 99.6, 96.0, 97.0)]
    expected = 97.0 if raw is None else floor_tick(raw * (1 - SLIP))
    assert exit_price(rows, rule) == pytest.approx(expected)


@pytest.mark.parametrize("rule", ["extreme", "level", "level_or_close"])
def test_open_gap_fills_at_the_open(rule):
    rows = [ENTRY, (97.0, 97.5, 96.0, 97.4)]
    assert exit_price(rows, rule) == pytest.approx(floor_tick(97.0 * (1 - SLIP)))


def test_level_is_clipped_into_the_last_range_when_only_mark_reaches_the_stop():
    last = [ENTRY, (99.5, 99.6, 98.5, 99.0)]
    mark = [ENTRY, (99.4, 99.5, 97.9, 99.0)]
    assert exit_price(last, "level", mark=mark) == pytest.approx(floor_tick(98.5 * (1 - SLIP)))


def test_short_side_mirrors():
    bracket = EpisodeBracket(stop_price=102.0, target_price=90.0)
    rows = [(99.8, 100.1, 99.7, 100.0), (100.5, 104.0, 100.4, 103.0)]
    level = exit_price(rows, "level", side=Side.SHORT, bracket=bracket)
    severe = exit_price(rows, "level_or_close", side=Side.SHORT, bracket=bracket)
    assert level == pytest.approx(102.04)  # 102.0357 rounded up, away from the short
    assert severe == pytest.approx(103.0)


def test_unknown_rule_refused():
    with pytest.raises(ValueError):
        build([ENTRY], stop_fill="middle")
