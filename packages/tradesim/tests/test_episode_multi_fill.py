"""Multi-entry episode: golden fixtures, MULTI identifiers and the single-entry reference."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from tradesim import (
    BarSeries,
    BreakEvenConfig,
    CostConfig,
    InstrumentSpec,
    Liquidity,
    MarginConfig,
    Side,
    Signal,
    SimConfig,
    TakeProfitLeg,
    simulate,
)
from tradesim.contracts import EntryOrder, default_role_liquidity
from tradesim.episode import (
    REJECT_AFTER_EXIT,
    REJECT_STOPPED_FIRST,
    EntryFill,
    EpisodeBracket,
    EpisodeSimulator,
    risk_if_all_filled,
)

M = 60_000
H = 3_600_000
T0 = 1_700_006_400_000  # a UTC hour boundary
GOLDEN = sorted((Path(__file__).parent / "fixtures_episode").glob("*.json"))

SPEC = InstrumentSpec(symbol="TESTUSDT", tick_size=0.01, qty_step=0.1, min_qty=0.1, min_notional=5.0)
COSTS = CostConfig(
    taker_rate=0.00055, maker_rate=0.0002, market_exit_slippage=0.00035,
    role_liquidity=default_role_liquidity(entry=Liquidity.MAKER, take_profit=Liquidity.MAKER),
)
MARGIN = MarginConfig(leverage=5.0)
SIM = SimConfig(stop_trigger="mark", stop_is_stop_market=True, starting_equity=1000.0)


def series(rows, tf=M, t0=T0):
    return BarSeries.from_rows([[t0 + k * tf, *row, 0.0] for k, row in enumerate(rows)], tf, symbol=SPEC.symbol)


def build(rows, *, mark=None, **kw):
    kw.setdefault("decision_bar_ms", H)
    return EpisodeSimulator(bars=series(rows), mark_bars=series(mark or rows), instrument=SPEC, costs=COSTS,
                            margin=MARGIN, sim=kw.pop("sim", SIM), **kw)


def bracket_from(raw):
    raw = dict(raw)
    legs = tuple(TakeProfitLeg(qty_fraction=f, price_offset=o, label=l) for l, f, o in raw.pop("tp_legs", []))
    be = raw.pop("break_even_offset", None)
    return EpisodeBracket(tp_legs=legs, break_even=None if be is None else
                          BreakEvenConfig(trigger_on_leg=0, stop_offset=be), **raw)


def run_golden(case, upto=None):
    sim = build(case["last"], mark=case.get("mark"), mark_available=case.get("mark_available"),
                decision_bar_ms=case.get("decision_bar_ms", H),
                mark_fallback_buffer=case.get("buffer"),
                funding_ts_ms=np.array([T0 + k * M for k, _ in case.get("funding", [])], dtype=np.int64),
                funding_rate=np.array([r for _, r in case.get("funding", [])], dtype=float))
    reports = []
    for k in range(len(case["last"]) if upto is None else upto):
        fills = [EntryFill(f[0], f[1], f[2], bracket_from(case["brackets"][f[3]]))
                 for f in case["fills"].get(str(k), [])]
        reports.append(sim.step(T0 + k * M, fills, side=Side.coerce(case["side"]) if fills else None,
                                max_hold_bars=case.get("max_hold_bars", 100)))
    return sim, reports


@pytest.mark.parametrize("path", GOLDEN, ids=[p.stem for p in GOLDEN])
def test_golden_episode(path):
    """MULTI-003 MULTI-004: hand-computed multi-fill fixtures."""
    case = json.loads(path.read_text(encoding="utf-8"))
    sim, reports = run_golden(case)
    want = case["expect"]
    result = sim.result()
    got_rejects = [list(x) for r in reports for x in r.rejected]
    assert got_rejects == want.get("rejected", [])
    assert len(result.trades) == len(want["trades"])
    for trade, exp in zip(result.trades, want["trades"]):
        assert trade.exit_reason == exp["exit_reason"]
        assert trade.exit_ts_ms == T0 + exp["exit_minute"] * M
        for key in ("qty", "entry_price", "exit_price", "stop_price", "target_price", "gross_pnl", "fees",
                    "funding"):
            if key in exp:
                assert getattr(trade, key) == pytest.approx(exp[key], abs=1e-9), key
        assert trade.realized_pnl == pytest.approx(trade.gross_pnl - trade.fees + trade.funding, abs=1e-12)
        for key, value in exp.get("meta", {}).items():
            assert trade.meta[key] == pytest.approx(value, abs=1e-9) if isinstance(value, float) else \
                trade.meta[key] == value, key
    assert result.ending_equity == pytest.approx(1000.0 + sum(t.realized_pnl for t in result.trades))


def test_golden_pack_is_present():
    assert len(GOLDEN) >= 7


@pytest.mark.parametrize("path", GOLDEN, ids=[p.stem for p in GOLDEN])
def test_multi_005_truncated_data_gives_the_same_prefix(path):
    """MULTI-005: what happened before minute m does not depend on any later bar."""
    case = json.loads(path.read_text(encoding="utf-8"))
    _, full = run_golden(case)
    for m in range(1, len(case["last"])):
        cut = dict(case, last=case["last"][:m], mark=case.get("mark", case["last"])[:m])
        if "mark_available" in case:
            cut["mark_available"] = case["mark_available"][:m]
        _, part = run_golden(cut)
        assert part == full[:m]


def test_multi_002_risk_counts_every_prefix_of_resting_orders():
    """MULTI-002"""
    br = EpisodeBracket(stop_offset=0.10, target_offset=0.10)
    pending = [EntryFill("b", 90.0, 2.0, br), EntryFill("a", 100.0, 1.0, br)]
    # a alone: 1 x 100 x 10 % = 10 ; a + b: avg 93.333.. stop 84.00 -> 3 x 9.333.. = 28
    assert risk_if_all_filled(Side.LONG, 0.0, None, None, pending[1:], 0.01) == pytest.approx(10.0)
    assert risk_if_all_filled(Side.LONG, 0.0, None, None, pending, 0.01) == pytest.approx(28.0)
    sim = build([[101, 101, 99, 100]])
    sim.step(T0, [EntryFill("a", 100.0, 1.0, br)], side=1, max_hold_bars=5)
    assert sim.worst_case_risk([pending[0]]) == pytest.approx(28.0)
    assert sim.worst_case_risk([]) == pytest.approx(10.0)
    # absolute stop: loss of every share to the same level
    fixed = EpisodeBracket(stop_price=80.0, target_price=120.0)
    both = [EntryFill("a", 100.0, 1.0, fixed), EntryFill("b", 90.0, 2.0, fixed)]
    assert risk_if_all_filled(1, 0.0, None, None, both, 0.01) == pytest.approx(40.0)


def test_clock_and_input_refusals():
    br = EpisodeBracket(stop_offset=0.10, target_offset=0.10)
    flat = [[101, 101, 99, 100]] + [[100, 101, 99, 100]] * 3
    sim = build(flat)
    with pytest.raises(ValueError, match="not touched"):
        sim.step(T0, [EntryFill("a", 90.0, 1.0, br)], side=1, max_hold_bars=5)
    with pytest.raises(ValueError, match="nearness"):
        sim.step(T0, [EntryFill("a", 99.0, 1.0, br), EntryFill("b", 100.0, 1.0, br)], side=1, max_hold_bars=5)
    sim.step(T0, [EntryFill("a", 100.0, 1.0, br)], side=1, max_hold_bars=5)
    with pytest.raises(ValueError, match="every minute"):
        sim.step(T0 + 2 * M)
    with pytest.raises(ValueError, match="duplicate"):
        sim.step(T0 + M, [EntryFill("a", 100.0, 1.0, br)])
    with pytest.raises(ValueError, match="opposite side"):
        sim.step(T0 + M, [EntryFill("z", 100.0, 1.0, br)], side=-1)
    with pytest.raises(ValueError):
        build(flat, mark_available=[True, False, True, True])
    with pytest.raises(ValueError):
        EpisodeBracket(stop_offset=0.1)


def test_infeasible_rung_is_skipped_not_resized():
    br = EpisodeBracket(stop_offset=0.10, target_offset=0.10)
    sim = build([[101, 101, 99, 100]])
    report = sim.step(T0, [EntryFill("a", 100.0, 0.05, br)], side=1, max_hold_bars=5)
    assert report.rejected == (("a", "SKIP_BELOW_MIN_QTY"),) and report.position_qty == 0
    assert sim.result().skip_counts == {"SKIP_BELOW_MIN_QTY": 1}


def test_close_at_open_is_a_taker_exit_and_frees_the_minute():
    br = EpisodeBracket(stop_offset=0.10, target_offset=0.10)
    sim = build([[101, 101, 99, 100], [104, 105, 103, 104]])
    sim.step(T0, [EntryFill("a", 100.0, 1.0, br)], side=1, max_hold_bars=5)
    sim.close_at_open(T0 + M, label="fold_end")
    trade = sim.result().trades[0]
    assert trade.exit_price == pytest.approx(103.96) and trade.legs[-1][0] == "fold_end"
    assert trade.fees == pytest.approx(100 * 0.0002 + 103.96 * 0.00055)
    sim.step(T0 + M, [EntryFill("b", 104.0, 1.0, br)], side=1, max_hold_bars=5)
    assert sim.position is not None


# --------------------------------------------------------------------------------------
# Single entry: identical to the bar engine (the V0 reference)
# --------------------------------------------------------------------------------------


def random_case(seed: int):
    rng = np.random.default_rng(seed)
    n = 60 * 14
    vol = (0.0004, 0.001, 0.0022)[seed % 3]
    close = 100 * np.exp(np.cumsum(rng.normal(0, vol, n)))
    open_ = np.concatenate(([100.0], close[:-1])) * np.exp(rng.normal(0, 0.0004, n) * (rng.random(n) < 0.1))
    high = np.maximum(open_, close) * np.exp(np.abs(rng.normal(0, vol / 2, n)))
    low = np.minimum(open_, close) * np.exp(-np.abs(rng.normal(0, vol / 2, n)))
    last = np.round(np.column_stack([open_, high, low, close]), 2)
    shift = np.exp(rng.normal(0, vol / 3, n))[:, None]
    mark = np.round(last * shift, 2)
    last[:, 1], last[:, 2] = last.max(axis=1), last.min(axis=1)
    mark[:, 1], mark[:, 2] = mark.max(axis=1), mark.min(axis=1)
    return rng, last, mark


@pytest.mark.parametrize("seed", range(900))
def test_single_fill_matches_the_bar_engine(seed):
    rng, last, mark = random_case(seed)
    side = Side.LONG if seed % 2 == 0 else Side.SHORT
    scale = seed % 4 < 2
    hours = len(last) // 60
    hourly = [[last[k * 60, 0], last[k * 60:(k + 1) * 60, 1].max(), last[k * 60:(k + 1) * 60, 2].min(),
               last[(k + 1) * 60 - 1, 3]] for k in range(hours)]
    ref_price = hourly[1][0]
    limit = round(float(ref_price * (1 - int(side) * abs(rng.normal(0, 0.002)))), 2)
    sl, tp = float(rng.uniform(0.004, 0.02)), float(rng.uniform(0.006, 0.03))
    hold = int(rng.integers(1, 9))
    qty = 1.0 if seed % 7 else 0.1  # 0.1 cannot be split: both engines use one exit
    legs = (TakeProfitLeg(0.5, price_offset=tp / 2, label="tp_scale"),
            TakeProfitLeg(0.5, price_offset=tp, label="tp_runner"))
    split = scale and qty >= 0.2
    be = BreakEvenConfig(trigger_on_leg=0, stop_offset=0.0004)
    funding_ts = np.arange(T0, T0 + hours * H, H, dtype=np.int64)
    funding_rate = rng.normal(0, 0.0003, len(funding_ts))
    signal = Signal(T0, side, symbol=SPEC.symbol, entry_order=EntryOrder.LIMIT, limit_price=limit,
                    stop_offset=sl, target_offset=None if split else tp, tp_legs=legs if split else (),
                    break_even=be if split else None, qty=qty)
    sim_cfg = SimConfig(stop_trigger="mark", stop_is_stop_market=True, starting_equity=1000.0, max_hold_bars=hold)
    ref = simulate(bars=series(hourly, H), signals=[signal], instrument=SPEC, costs=COSTS, margin=MARGIN,
                   sim=sim_cfg, touch_bars=series(last.tolist()), mark_bars=series(mark.tolist()),
                   funding_ts_ms=funding_ts, funding_rate=funding_rate, attach_stamp=False)

    episode = build(last.tolist(), mark=mark.tolist(), funding_ts_ms=funding_ts, funding_rate=funding_rate,
                    sim=sim_cfg)
    window = last[60:120]
    touched = np.flatnonzero(window[:, 2] <= limit if side == Side.LONG else window[:, 1] >= limit)
    if not ref.trades:
        assert len(touched) == 0 or ref.skips
        return
    first = 60 + int(touched[0])
    bracket = EpisodeBracket(stop_offset=sl, target_offset=tp, tp_legs=legs if scale else (),
                             break_even=be if scale else None)
    episode.step(T0 + first * M, [EntryFill("x", limit, qty, bracket)], side=side, max_hold_bars=hold)
    k = first + 1
    while episode.position is not None and k < len(last):
        episode.step(T0 + k * M)
        k += 1
    if episode.position is not None:
        assert ref.trades[0].exit_reason.startswith("end_of_data")
        return
    a, b = ref.trades[0], episode.result().trades[0]
    for name in ("entry_ts_ms", "entry_price", "exit_ts_ms", "exit_price", "exit_reason", "qty", "stop_price",
                 "target_price", "fees", "funding", "gross_pnl", "realized_pnl", "hold_bars", "legs",
                 "liquidation_price", "leverage"):
        if name == "target_price" and split:
            continue  # the bar engine stores None for a signal that only has legs
        left, right = getattr(a, name), getattr(b, name)
        if isinstance(left, float):
            assert right == pytest.approx(left, abs=1e-9), name
        else:
            assert right == left, name
