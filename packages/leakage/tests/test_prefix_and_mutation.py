"""Prefix-invariance and future-mutation catch centered / forward-looking features."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from leakage import run_leakage_audit
from leakage.checks import check_future_mutation, check_prefix_invariance
from leakage.types import CheckId


def _synth_ohlcv(n: int = 800, seed: int = 0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    # random walk close
    ret = rng.normal(0, 0.01, size=n)
    close = 100 * np.exp(np.cumsum(ret))
    high = close * (1 + rng.uniform(0, 0.005, size=n))
    low = close * (1 - rng.uniform(0, 0.005, size=n))
    open_ = close * (1 + rng.normal(0, 0.001, size=n))
    vol = rng.uniform(1, 10, size=n)
    idx = pd.date_range("2020-01-01", periods=n, freq="h", tz="UTC")
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": vol},
        index=idx,
    )


def build_causal(ohlcv: pd.DataFrame, *, interval: str = "1h") -> pd.DataFrame:
    c = ohlcv["close"]
    out = pd.DataFrame(index=ohlcv.index)
    out["ret_1"] = c.pct_change(1)
    out["sma_20"] = c.rolling(20, min_periods=20).mean()
    out["ema_12"] = c.ewm(span=12, adjust=False).mean()
    return out


def build_leaky_centered(ohlcv: pd.DataFrame, *, interval: str = "1h") -> pd.DataFrame:
    """Mimic pandas_ta DPO centered=True: subtract centered MA then shift -t."""
    c = ohlcv["close"]
    length = 20
    t = int(0.5 * length) + 1  # 11
    # centered MA via shift(-t) after rolling mean
    ma = c.rolling(length, min_periods=length).mean().shift(-t)
    dpo = c - ma
    out = build_causal(ohlcv, interval=interval)
    out["dpo_leaky"] = dpo
    return out


def test_prefix_passes_causal():
    ohlcv = _synth_ohlcv()
    findings = check_prefix_invariance(
        ohlcv, build_causal, cuts=2, compare_rows=100
    )
    assert findings == []


def test_prefix_fails_leaky_dpo():
    ohlcv = _synth_ohlcv()
    findings = check_prefix_invariance(
        ohlcv, build_leaky_centered, cuts=2, compare_rows=100
    )
    cols = {f.column for f in findings}
    assert "dpo_leaky" in cols
    assert all(f.check is CheckId.PREFIX_INVARIANCE for f in findings)


def test_future_mutation_fails_leaky():
    ohlcv = _synth_ohlcv()
    findings = check_future_mutation(
        ohlcv, build_leaky_centered, compare_rows=100
    )
    assert any(f.column == "dpo_leaky" for f in findings)


def test_future_mutation_passes_causal():
    ohlcv = _synth_ohlcv()
    findings = check_future_mutation(ohlcv, build_causal, compare_rows=100)
    assert findings == []


def test_audit_marks_registry(tmp_path):
    ohlcv = _synth_ohlcv()
    reg = tmp_path / "leakage_registry.json"
    report = run_leakage_audit(
        ohlcv=ohlcv,
        build_features=build_leaky_centered,
        registry_path=reg,
        compare_rows=100,
        cuts=2,
        symbol="TEST",
    )
    assert not report.ok
    assert "dpo_leaky" in report.leakage_potential
    text = reg.read_text(encoding="utf-8")
    assert "LEAKAGE_POTENTIAL" in text
    assert "dpo_leaky" in text


def test_audit_pass_causal(tmp_path):
    ohlcv = _synth_ohlcv()
    reg = tmp_path / "leakage_registry.json"
    report = run_leakage_audit(
        ohlcv=ohlcv,
        build_features=build_causal,
        registry_path=reg,
        compare_rows=100,
        cuts=2,
        run_forward_corr=False,
    )
    assert report.ok, report.summary()


# -- leaks of a few bars in sparse columns (audit 2026-12-23): the evenly spaced cuts alone let these through -----


def _sparse_leaks(ohlcv: pd.DataFrame, *, interval: str = "1h") -> pd.DataFrame:
    c, low = ohlcv["close"], ohlcv["low"]
    out = build_causal(ohlcv, interval=interval)
    jump = np.log(c).diff()
    fires = jump.abs() > 2.2 * jump.rolling(100).std()
    out["event_kept_if_next_bar_agrees"] = np.where(fires & (np.sign(c.shift(-1) - c) == np.sign(jump)), 1.0, 0.0)
    pivot = (low < low.shift(1)) & (low < low.shift(2)) & (low < low.shift(-1)) & (low < low.shift(-2))
    out["pivot_one_bar_early"] = pivot.shift(1, fill_value=False).astype(float)
    out["withheld_before_a_fall"] = np.log(c).diff(24).where(~(c.shift(-3) / c - 1 < -0.02))
    out["text_direction"] = np.where(c.shift(-1) > c, "up", "down")
    return out


def _sparse_causal(ohlcv: pd.DataFrame, *, interval: str = "1h") -> pd.DataFrame:
    out = build_causal(ohlcv, interval=interval)
    jump = np.log(ohlcv["close"]).diff()
    out["event"] = (jump.abs() > 2.2 * jump.rolling(100).std()).astype(float)
    out["sometimes_missing"] = jump.where(jump > 0)
    out["text"] = np.where(jump > 0, "up", "down")
    return out


@pytest.mark.parametrize("seed", range(5))
def test_short_leaks_in_sparse_columns_are_caught(seed):
    ohlcv = _synth_ohlcv(n=1500, seed=seed)
    leaks = set(_sparse_leaks(ohlcv).columns) - set(build_causal(ohlcv).columns)
    assert {f.column for f in check_prefix_invariance(ohlcv, _sparse_leaks, compare_rows=100)} == leaks
    assert check_prefix_invariance(ohlcv, _sparse_causal, compare_rows=100) == []


def test_the_previous_check_missed_them():
    missed = 0
    for seed in range(5):
        ohlcv = _synth_ohlcv(n=1500, seed=seed)
        found = {f.column for f in check_prefix_invariance(ohlcv, _sparse_leaks, compare_rows=100, tail_cuts=0)}
        missed += "event_kept_if_next_bar_agrees" not in found
    assert missed >= 3
