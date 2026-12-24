#!/usr/bin/env python3
"""Every series a bot of this server asks for has its whole lookback: no hole, up to date. Read-only; exit 1 if not.

Run before starting a bot on a new pair (after it is in the registry), and after any collector change:
  python scripts/candle_check.py
"""
from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT, ROOT / "packages" / "live_candles" / "src"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from botsgeneral.discover import detect_vps_id, discover_pairs, load_registry, unique_pairs  # noqa: E402
from botsgeneral.discover.demand import required_bars_by_pair  # noqa: E402
from live_candles.reader import window_state  # noqa: E402


def main() -> int:
    registry = load_registry(None)
    items, _ = discover_pairs(registry, detect_vps_id(registry))
    need = required_bars_by_pair(items, registry)
    db = os.environ.get("SHARED_CANDLES_DB") or "/var/lib/botsgeneral/shared_candles.db"
    bad = 0
    for pair in unique_pairs(items):
        n = need.get(pair.key(), 500)
        try:
            s = window_state(pair.exchange, pair.symbol, pair.timeframe, n, db_path=db)
        except sqlite3.Error as exc:
            print("ERROR", pair, exc)
            return 2
        ok = not s["holes"] and s["behind"] <= 1
        bad += not ok
        print("OK     " if ok else "MISSING", pair, f"need={n} holes={s['holes']} behind={s['behind']} short={s['short']}")
    print("CANDLES_OK" if not bad else f"CANDLES_MISSING in {bad} series")
    return 1 if bad or not items else 0


if __name__ == "__main__":
    raise SystemExit(main())
