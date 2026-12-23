"""Prefix-invariance: values at cutoff must not depend on future bars."""

from __future__ import annotations

import numpy as np
import pandas as pd

from ..types import CheckId, FeatureBuilder, Finding, Severity


def _as_number(values: pd.Series) -> np.ndarray:
    """Floats as they are; text as a stable code, so that a text column is compared instead of read as missing."""
    number = pd.to_numeric(values, errors="coerce").to_numpy(dtype=float)
    text = values.map(lambda v: isinstance(v, str)).to_numpy(dtype=bool)
    if text.any():
        codes = pd.util.hash_array(values[text].to_numpy(dtype=object), categorize=False) % (2**40)
        number = np.where(np.isfinite(number), number, np.nan)
        number[text] = codes.astype(float)
    return number


def _numeric_compare(
    full: pd.DataFrame,
    prefix: pd.DataFrame,
    *,
    compare_rows: int,
    tol: float,
) -> list[Finding]:
    idx = prefix.index[-compare_rows:]
    findings: list[Finding] = []
    for col in prefix.columns:
        if col not in full.columns:
            continue
        a = _as_number(prefix.loc[idx, col])
        b = _as_number(full.loc[idx, col])
        nan_a = np.isnan(a)
        nan_b = np.isnan(b)
        nan_only_in_prefix = int((nan_a & ~nan_b).sum())
        # A value visible live that the full history later withholds is a filter that knows the future.
        nan_only_in_full = int((~nan_a & nan_b).sum())
        both = ~nan_a & ~nan_b
        max_diff = float(np.max(np.abs(a[both] - b[both]))) if both.any() else 0.0
        if nan_only_in_prefix or nan_only_in_full or max_diff > tol:
            findings.append(
                Finding(
                    check=CheckId.PREFIX_INVARIANCE,
                    severity=Severity.HARD,
                    column=str(col),
                    message=(
                        f"depends on future bars "
                        f"(max_diff={max_diff:.3e}, nan_only_in_prefix={nan_only_in_prefix}, "
                        f"nan_only_in_full={nan_only_in_full})"
                    ),
                    detail={
                        "max_diff": max_diff,
                        "nan_only_in_prefix": nan_only_in_prefix,
                        "nan_only_in_full": nan_only_in_full,
                        "n_compared": int(both.sum()),
                    },
                )
            )
    return findings


def _tail_cuts(full: pd.DataFrame, lo: int, hi: int, n_cuts: int, seed: int) -> list[int]:
    """Cut positions for the tail test: random bars, plus bars where a mostly silent column speaks.

    A leak of k bars changes only the last k rows of a prefix, so a sparse signal is tested only when a cut lands on
    one of its own events.
    """
    if n_cuts <= 0 or hi <= lo:
        return []
    rng = np.random.default_rng(seed)
    cuts = set(rng.integers(lo, hi, n_cuts).tolist())
    events = []
    for col in full.columns:
        value = _as_number(full[col])[lo:hi]
        on = np.flatnonzero(np.isfinite(value) & (value != 0))
        off = np.flatnonzero(np.isnan(value))
        events += [part for part in (on, off) if 0 < part.size < 0.5 * (hi - lo)]
    for k in range(n_cuts if events else 0):
        cuts.add(lo + int(rng.choice(events[k % len(events)])))
    return sorted(int(c) for c in cuts)


def check_prefix_invariance(
    ohlcv: pd.DataFrame,
    build_features: FeatureBuilder,
    *,
    interval: str = "1h",
    cuts: int = 3,
    compare_rows: int = 300,
    tol: float = 1e-8,
    cut_frac_lo: float = 0.70,
    cut_frac_hi: float = 0.92,
    tail_cuts: int = 20,
    tail_rows: int = 10,
    seed: int = 7,
) -> list[Finding]:
    """Recompute features on truncated prefixes; hard-fail columns that change.

    ``cuts`` evenly spaced prefixes compare ``compare_rows`` rows. ``tail_cuts`` random prefixes, and as many ending on
    a bar where a sparse column has an event, compare only the last ``tail_rows`` rows: that is where a short leak is
    visible. ``tail_cuts=0`` gives the previous check.
    """
    if ohlcv.empty:
        raise ValueError("ohlcv is empty")
    n = len(ohlcv)
    if n < compare_rows + 50:
        raise ValueError(
            f"need at least {compare_rows + 50} bars for prefix check; got {n}"
        )

    full = build_features(ohlcv, interval=interval)
    if not isinstance(full, pd.DataFrame) or full.empty:
        raise ValueError("build_features returned empty / non-DataFrame")

    positions = [int(n * f) for f in np.linspace(cut_frac_lo, cut_frac_hi, cuts)]
    # de-dupe while preserving order
    seen: set[int] = set()
    uniq_pos: list[int] = []
    for p in positions:
        p = min(max(p, compare_rows), n - 1)
        if p not in seen:
            seen.add(p)
            uniq_pos.append(p)

    by_col: dict[str, Finding] = {}
    for pos in uniq_pos:
        prefix_ohlcv = ohlcv.iloc[: pos + 1]
        prefix = build_features(prefix_ohlcv, interval=interval)
        found = _numeric_compare(full, prefix, compare_rows=compare_rows, tol=tol)
        _keep_worst(by_col, found)
    for pos in _tail_cuts(full, compare_rows, n - 1, tail_cuts, seed):
        prefix = build_features(ohlcv.iloc[: pos + 1], interval=interval)
        _keep_worst(by_col, _numeric_compare(full, prefix, compare_rows=tail_rows, tol=tol))
    return list(by_col.values())


def _keep_worst(by_col: dict[str, Finding], found: list[Finding]) -> None:
    for f in found:
        prev = by_col.get(f.column or "")
        if prev is None or float(f.detail.get("max_diff", 0)) > float(prev.detail.get("max_diff", 0)):
            by_col[f.column or ""] = f
