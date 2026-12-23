"""Audit of 2026-12-23: each corrected behaviour (rules "1.6") next to what 1.5.1 did (rules "1.5").

Every scenario is small enough to be checked by hand. The "1.5" half is here so that a job registered before 1.6.0
can be proven to reproduce, not because the old answer is right.
"""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest

from tradesim import (
    BarSeries, BreakEvenConfig, CostConfig, InstrumentSpec, MarginConfig, MarginMode, Side, Signal, SimConfig,
    SizingConfig, SizingMode, TakeProfitLeg, TrailConfig, simulate,
)
from tradesim.contracts import ENGINE_RULES_ENV
from tradesim.engine import DataValidationError, SymbolStream, simulate_portfolio
from tradesim.episode import EntryFill, EpisodeBracket

from test_episode_multi_fill import M as EP_M, SIM as EP_SIM, T0, build

M = 60_000
TF = 5 * M
SPEC = InstrumentSpec(symbol="T", tick_size=0.01, qty_step=0.001, min_qty=0.001, min_notional=1.0,
                      max_leverage=100.0, maintenance_rate=0.005, funding_interval_ms=28_800_000)
FREE = CostConfig(taker_rate=0.0, maker_rate=0.0, entry_slippage=0.0, market_exit_slippage=0.0)
MARGIN = MarginConfig(mode=MarginMode.ISOLATED, leverage=5.0)
ONE = SizingConfig(mode=SizingMode.FIXED_QTY, fixed_qty=1.0)
FLAT = (100.0, 100.0, 100.0, 100.0)


def series(rows, tf, symbol="T"):
    return BarSeries.from_rows([[i * tf, *r] for i, r in enumerate(rows)], tf, symbol=symbol)


def cfg(rules, **kw):
    return SimConfig(starting_equity=10_000.0, engine_rules=rules, **kw)


def bars_run(rows, signals, rules, *, costs=FREE, **kw):
    return simulate(bars=series(rows, M), signals=signals, instrument=SPEC, costs=costs, margin=MARGIN, sizing=ONE,
                    sim=cfg(rules, **kw))


def limit_run(minutes, rules, *, drop=(), **signal):
    """One limit signal at 0, filled inside the next 5-minute bar(s) described minute by minute."""
    minutes = [FLAT] * 5 + list(minutes)
    a = np.asarray(minutes, dtype=float)
    rows = [(a[i, 0], a[i:i + 5, 1].max(), a[i:i + 5, 2].min(), a[i + 4, 3]) for i in range(0, len(a), 5)]
    touch = series(minutes, M)
    keep = np.array([i not in drop for i in range(len(touch))])
    touch = BarSeries(touch.ts_ms[keep], touch.open[keep], touch.high[keep], touch.low[keep], touch.close[keep], M,
                      symbol="T")
    sig = Signal(0, signal.pop("side", Side.LONG), symbol="T", entry_order="limit", **signal)
    return simulate(bars=series(rows, TF), signals=[sig], instrument=SPEC, costs=FREE, margin=MARGIN, sizing=ONE,
                    sim=cfg(rules), touch_bars=touch)


def mirror(rows):
    return [(200 - o, 200 - l, 200 - h, 200 - c) for o, h, l, c in rows]


# -- 1. an empty position must not stay open ---------------------------------------------------------------------


@pytest.mark.parametrize("side", [1, -1])
def test_second_leg_after_a_gapped_first_leg_closes_the_position(side):
    rows = [FLAT, FLAT, (101.2, 102.5, 101.1, 102.2), (102, 102.2, 101.8, 102), (102, 102, 101.5, 102),
            (102, 103, 101, 102), (102, 102, 94, 95)]
    px = (lambda p: p) if side > 0 else (lambda p: 200 - p)
    rows = rows if side > 0 else mirror(rows)
    legs = (TakeProfitLeg(0.5, price=px(101.0), label="a"), TakeProfitLeg(0.5, price=px(102.0), label="b"))
    signals = [Signal(0, side, symbol="T", stop_price=px(95.0), tp_legs=legs),
               Signal(3 * M, side, symbol="T", stop_price=px(95.0), target_price=px(103.0))]
    fixed, old = (bars_run(rows, signals, r) for r in ("1.6", "1.5"))
    assert [t.exit_reason for t in fixed.trades] == ["target", "target"]
    assert fixed.trades[0].exit_ts_ms == 2 * M and not fixed.skips
    assert [t.exit_reason for t in old.trades] == ["stop"]  # an empty position, closed four bars later
    assert old.trades[0].legs[-1][2] == 0.0 and len(old.skips) == 1  # and the second trade is lost


# -- 2. EXEC-022 when the fill minute opens beyond the target ----------------------------------------------------


@pytest.mark.parametrize("side", [1, -1])
def test_stop_wins_in_a_fill_minute_that_opened_beyond_the_target(side):
    quiet = (101, 101, 100.9, 101)
    minutes = [(101.8, 101.9, 101.7, 101.8), (101.5, 101.6, 94, 101.2), quiet, quiet, quiet]
    px = (lambda p: p) if side > 0 else (lambda p: 200 - p)
    minutes = minutes if side > 0 else mirror(minutes)
    kw = dict(side=side, limit_price=px(98.0), stop_price=px(95.0), target_price=px(101.0))
    assert limit_run(minutes, "1.6", **kw).trades[0].realized_pnl == pytest.approx(-3.0)
    assert limit_run(minutes, "1.5", **kw).trades[0].realized_pnl == pytest.approx(+3.0)


# -- 3. trailing, price-triggered break-even and excursions start at the fill ------------------------------------

BEFORE_FILL_HIGH = [(100, 110, 100, 105), (105, 105, 98, 98.5), (98.5, 98.6, 98.2, 98.3), (98.3, 98.4, 98.2, 98.3),
                    (98.3, 98.4, 98.2, 98.3)] + [(98.3, 98.5, 98.1, 98.3)] * 5


@pytest.mark.parametrize("rule", [
    dict(trail=TrailConfig(distance=0.02)),
    dict(break_even=BreakEvenConfig(trigger_offset=0.01, stop_offset=0.005)),
])
def test_levels_ignore_prices_printed_before_the_fill(rule):
    kw = dict(limit_price=98.0, stop_price=90.0, **rule)
    fixed, old = (limit_run(BEFORE_FILL_HIGH, r, **kw) for r in ("1.6", "1.5"))
    assert fixed.trades[0].exit_reason == "end_of_data"
    assert fixed.trades[0].mfe == pytest.approx(0.6)  # 98.6 after the fill, not 110 before it
    assert old.trades[0].realized_pnl > fixed.trades[0].realized_pnl
    assert old.trades[0].mfe == pytest.approx(12.0)


# -- 4. missing minutes ------------------------------------------------------------------------------------------

HIDDEN_STOP = [(100, 100, 99.5, 99.6), (99.6, 99.6, 94, 99), (99, 99, 97.5, 99), (99, 101.5, 99, 101.2),
               (101, 101, 100.9, 101)]
TARGET_ONLY_BEFORE = [(100, 102, 100, 100), (100, 100, 97.9, 98), (98, 98, 97.9, 98), (98, 98, 97.9, 98),
                      (98, 98, 97.9, 98)]


@pytest.mark.parametrize("minutes, missing", [(HIDDEN_STOP, 6), (TARGET_ONLY_BEFORE, 8)])
def test_a_missing_minute_never_pays(minutes, missing):
    kw = dict(limit_price=98.0, stop_price=95.0, target_price=101.0)
    fixed, old = (limit_run(minutes, r, drop=(missing,), **kw) for r in ("1.6", "1.5"))
    assert not fixed.trades and fixed.skips[0].reason == "SKIP_TOUCH_INCOMPLETE"
    assert any("incomplete touch" in w for w in fixed.warnings)
    assert old.trades[0].realized_pnl == pytest.approx(+3.0)


def test_minutes_absent_for_the_whole_bar_are_named():
    r = limit_run(HIDDEN_STOP, "1.6", drop=range(5, 10), limit_price=98.0, stop_price=95.0, target_price=101.0)
    assert [s.reason for s in r.skips] == ["SKIP_TOUCH_INCOMPLETE"]


# -- 5. one symbol must not be sized on what another earns later in the same bar ---------------------------------


def portfolio_qty(winner, rules):
    win = [FLAT, FLAT, (100, 120, 100, 120), FLAT]
    streams = [
        SymbolStream(symbol=winner, instrument=replace(SPEC, symbol=winner), bars=series(win, TF, winner),
                     signals=(Signal(0, 1, symbol=winner, stop_price=90.0, target_price=120.0, qty=100.0),)),
        SymbolStream(symbol="B", instrument=replace(SPEC, symbol="B"), bars=series([FLAT] * 4, TF, "B"),
                     signals=(Signal(TF, 1, symbol="B", stop_price=90.0),)),
    ]
    result = simulate_portfolio(streams=streams, costs=FREE, margin=MARGIN, sim=cfg(rules),
                                sizing=SizingConfig(mode=SizingMode.RISK_FRACTION, risk_fraction=0.01))
    return next(t.qty for t in result.trades if t.symbol == "B")


def test_portfolio_size_does_not_depend_on_the_symbol_name():
    assert portfolio_qty("A", "1.6") == portfolio_qty("Z", "1.6") == pytest.approx(10.0)
    assert portfolio_qty("A", "1.5") == pytest.approx(12.0)  # sized on the 2,000 won later in that bar


# -- 6. requests that no exchange order could follow -------------------------------------------------------------


def test_target_behind_a_market_fill_is_skipped():
    rows = [FLAT, (103, 103, 102.5, 103), FLAT, FLAT]
    sig = [Signal(0, 1, symbol="T", stop_price=95.0, target_price=102.0)]
    fixed, old = (bars_run(rows, sig, r) for r in ("1.6", "1.5"))
    assert not fixed.trades and fixed.skips[0].reason == "SKIP_INVALID_TARGET_GEOMETRY"
    assert old.trades[0].exit_reason.startswith("target") and old.trades[0].realized_pnl == pytest.approx(-1.0)


def test_legs_sharing_a_label_are_refused():
    legs = (TakeProfitLeg(0.5, price=101.0), TakeProfitLeg(0.5, price=102.0))
    with pytest.raises(ValueError, match="share a label"):
        bars_run([FLAT] * 4, [Signal(0, 1, symbol="T", stop_price=95.0, tp_legs=legs)], "1.6")


def test_zero_hold_with_a_limit_entry_is_refused():
    with pytest.raises(ValueError, match="before its fill"):
        limit_run([FLAT] * 5, "1.6", limit_price=98.0, stop_price=95.0, max_hold_bars=0)


def test_zero_size_multiplier_does_not_trade():
    sig = [Signal(0, 1, symbol="T", stop_price=95.0, meta={"size_mult": 0.0})]
    assert not bars_run([FLAT] * 4, sig, "1.6").trades
    assert bars_run([FLAT] * 4, sig, "1.5").trades[0].qty == 1.0


def test_two_streams_for_one_symbol_are_refused():
    s = SymbolStream(symbol="T", instrument=SPEC, bars=series([FLAT] * 4, TF), signals=())
    with pytest.raises(DataValidationError, match="two streams"):
        simulate_portfolio(streams=[s, s], costs=FREE, margin=MARGIN, sizing=ONE, sim=cfg("1.6"))


# -- 7. slippage report ------------------------------------------------------------------------------------------


def test_exit_slippage_is_reported_and_profit_is_unchanged():
    costs = replace(FREE, entry_slippage=0.001, market_exit_slippage=0.001)
    sig = [Signal(0, 1, symbol="T", stop_price=90.0, max_hold_bars=1)]
    fixed, old = (bars_run([FLAT] * 4, sig, r, costs=costs) for r in ("1.6", "1.5"))
    assert fixed.trades[0].slippage_cost == pytest.approx(0.2)
    assert old.trades[0].slippage_cost == pytest.approx(0.1)
    assert fixed.trades[0].realized_pnl == old.trades[0].realized_pnl


# -- 8. several entries in one position (tradesim.episode) -------------------------------------------------------

BRACKET = EpisodeBracket(stop_price=98.0, target_price=110.0)
ENTRY = (100.2, 100.3, 99.9, 100.0)


def episode_exit(rows, rung, rules, bracket=BRACKET, sim_kw=None, **kw):
    sim = build(rows, sim=replace(EP_SIM, engine_rules=rules, **(sim_kw or {})), **kw)
    sim.step(T0, [EntryFill("a", 100.0, 1.0, bracket)], side=Side.LONG, max_hold_bars=10)
    sim.step(T0 + EP_M, [EntryFill("b", rung, 1.0, bracket)] if rung else [])
    return sim


@pytest.mark.parametrize("stop_fill", ["level", "level_or_close", "extreme"])
def test_stop_price_does_not_depend_on_a_rejected_rung(stop_fill):
    last, mark = [ENTRY, (98.6, 98.7, 96.5, 97.0)], [ENTRY, (97.9, 98.0, 96.5, 97.0)]

    def price(rung, rules):
        return episode_exit(last, rung, rules, mark=mark, stop_fill=stop_fill).result().trades[0].exit_price

    assert price(97.5, "1.6") == price(None, "1.6") == price(None, "1.5")
    if stop_fill != "extreme":
        assert price(97.5, "1.5") > price(None, "1.5")


def test_buffered_stop_precedes_a_rung_beyond_it():
    kw = dict(bracket=EpisodeBracket(stop_offset=0.02, target_price=110.0),
              mark_available=np.array([True, False]), mark_fallback_buffer=0.01)
    rows = [ENTRY, (99.5, 99.6, 98.4, 98.45)]  # stop 98, triggers at 98.98 on Last; the rung rests at 98.5
    assert len(episode_exit(rows, 98.5, "1.6", **kw).result().trades) == 1
    assert len(episode_exit(rows, 98.5, "1.5", **kw).result().trades) == 0


def test_episode_honours_the_funding_boundary():
    kw = dict(sim_kw=dict(funding_exit_boundary="bar_start"), funding_ts_ms=np.array([T0 + EP_M]),
              funding_rate=np.array([0.001]))
    rows = [ENTRY, (99.5, 99.6, 96.0, 97.0)]
    paid = [episode_exit(rows, rung, "1.6", **kw).result().trades[0].funding for rung in (None, 97.5)]
    assert paid == [0.0, 0.0]


def test_new_episode_may_start_in_the_minute_an_open_gap_ended_the_last():
    rows = [ENTRY, (97.0, 97.5, 96.0, 97.0)]
    again = [EntryFill("c", 96.0, 1.0, EpisodeBracket(stop_offset=0.02, target_offset=0.05))]
    sim = episode_exit(rows, None, "1.6")
    assert sim.step(T0 + EP_M, again, side=Side.LONG, max_hold_bars=5).filled == ("c",)
    with pytest.raises(ValueError):
        episode_exit(rows, None, "1.5").step(T0 + EP_M, again, side=Side.LONG, max_hold_bars=5)


# -- the switch --------------------------------------------------------------------------------------------------


def test_rules_are_selected_by_environment_and_validated(monkeypatch):
    monkeypatch.delenv(ENGINE_RULES_ENV, raising=False)
    assert SimConfig().engine_rules == "1.6"
    monkeypatch.setenv(ENGINE_RULES_ENV, "1.5")
    assert SimConfig().engine_rules == "1.5"
    monkeypatch.setenv(ENGINE_RULES_ENV, "1.7")
    with pytest.raises(ValueError):
        SimConfig()
