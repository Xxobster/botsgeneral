#!/usr/bin/env python3
"""Every series a bot of this server asks for has its whole lookback: no hole, up to date. Read-only; exit 1 if not.

Run before starting a bot on a new pair (after it is in the registry), and after any collector change:
  python scripts/candle_check.py

The collector only follows RUNNING bots, so a new bot's series are filled and checked before it starts with
(one --pair per series, optional third field = bars needed):
  python scripts/candle_check.py --pair ETHUSDT:1h --pair ETHUSDT:1m
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT, ROOT / "packages" / "live_candles" / "src"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from botsgeneral.discover import detect_vps_id, discover_pairs, load_registry, unique_pairs  # noqa: E402
from botsgeneral.discover.demand import required_bars_by_pair, required_history_bars  # noqa: E402
from botsgeneral.models import CandlePair, normalize_symbol, normalize_timeframe  # noqa: E402
from live_candles.reader import window_state  # noqa: E402


def fill(series: list[tuple[CandlePair, int]], db: str) -> None:
    """Same download as the collector's own, for series it does not follow yet."""
    from botsgeneral.collect import Collector

    collector = Collector(db_path=db)
    for pair, n in series:
        collector._refresh_recent(pair)
        collector._complete_window(pair, n)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pair", action="append", default=[], metavar="SYMBOL:TF[:BARS]")
    ap.add_argument("--exchange", default="binance", choices=["binance", "bybit"])
    args = ap.parse_args(argv)
    db = os.environ.get("SHARED_CANDLES_DB") or "/var/lib/botsgeneral/shared_candles.db"
    series: list[tuple[CandlePair, int]] = []
    if args.pair:
        for spec in args.pair:
            symbol, tf, *bars = spec.split(":")
            pair = CandlePair(args.exchange, normalize_symbol(symbol), normalize_timeframe(tf))
            series.append((pair, int(bars[0]) if bars else required_history_bars(None, pair.timeframe)))
        fill(series, db)
    else:
        registry = load_registry(None)
        items, _ = discover_pairs(registry, detect_vps_id(registry))
        need = required_bars_by_pair(items, registry)
        series = [(pair, need.get(pair.key(), 500)) for pair in unique_pairs(items)]
    bad = 0
    for pair, n in series:
        try:
            s = window_state(pair.exchange, pair.symbol, pair.timeframe, n, db_path=db)
        except sqlite3.Error as exc:
            print("ERROR", pair, exc)
            return 2
        ok = not s["holes"] and s["behind"] <= 1
        bad += not ok
        print("OK     " if ok else "MISSING", pair, f"need={n} holes={s['holes']} behind={s['behind']} short={s['short']}")
    print("CANDLES_OK" if not bad else f"CANDLES_MISSING in {bad} series")
    return 1 if bad or not series else 0


if __name__ == "__main__":
    raise SystemExit(main())
