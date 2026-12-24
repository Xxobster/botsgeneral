"""A pair that comes back after months gets its whole lookback before anything reads it (ETH on ln1, 2026-12-24)."""
from __future__ import annotations

import json
import time

from botsgeneral import collect
from botsgeneral.db import CandleDB
from botsgeneral.models import CandlePair, CandleRow
from live_candles.reader import window_state

H = 3_600_000
PAIR = CandlePair("binance", "XUSDT", "1h")


def tip():
    return int(time.time() * 1000) // H * H - H


def bars(back):
    return [CandleRow("binance", "XUSDT", "1h", tip() - k * H, 1, 1, 1, 1, 1) for k in back]


def collector(tmp_path, available=range(1000)):
    c = collect.Collector.__new__(collect.Collector)
    c.db_path = str(tmp_path / "c.db")
    c.db = CandleDB(c.db_path)
    c._repair_retry, c._bootstrapped = {}, set()
    c.fills = []

    def fill(pair, need):
        c.fills.append(need)
        return c.db.upsert_candles(bars([k for k in available if k < need]))

    c._ensure_needed_history = fill
    return c


def flags(c):
    rows = c.db._conn.execute("select key, value from meta where key like 'data_unsafe:%:hole'").fetchall()
    return {k: json.loads(v) for k, v in rows}


def test_stale_series_plus_fresh_tip_is_backfilled_even_with_enough_rows(tmp_path):
    c = collector(tmp_path)
    c.db.upsert_candles(bars(range(600, 900)) + bars(range(5)))  # 305 rows >= need, months missing in between
    c._complete_window(PAIR, 300)
    state = window_state("binance", "XUSDT", "1h", 300, db_path=c.db_path)
    assert c.fills == [300] and state["holes"] == 0 and state["short"] == 0 and not flags(c)


def test_complete_series_costs_no_download(tmp_path):
    c = collector(tmp_path)
    c.db.upsert_candles(bars(range(300)))
    c._complete_window(PAIR, 300)
    assert c.fills == [] and not flags(c) and PAIR.key() in c._bootstrapped


def test_hole_that_cannot_be_filled_is_flagged_and_not_hammered_then_cleared(tmp_path):
    c = collector(tmp_path, available=[k for k in range(1000) if k not in (50, 51)])
    c.db.upsert_candles(bars([k for k in range(300) if k not in (50, 51)]))
    c._complete_window(PAIR, 300)
    c._complete_window(PAIR, 300)
    assert c.fills == [300]
    assert flags(c)["data_unsafe:binance:XUSDT:1h:hole"]["reason"] == "CANDLE_HOLE"
    c.db.upsert_candles(bars([50, 51]))
    c._complete_window(PAIR, 300)
    assert not flags(c)


def test_new_listing_is_short_but_not_an_alert(tmp_path):
    c = collector(tmp_path, available=range(100))
    c._complete_window(PAIR, 300)
    assert window_state("binance", "XUSDT", "1h", 300, db_path=c.db_path)["short"] == 200 and not flags(c)


def test_flags_of_pairs_no_longer_served_are_removed(tmp_path):
    c = collector(tmp_path)
    c.db.set_meta("data_unsafe:binance:OLDUSDT:1h:hole", "{}")
    c.db.set_meta("data_unsafe:binance:OLDUSDT:1h", "{}")
    c._drop_hole_flags(keep={PAIR.key()})
    assert not flags(c) and c.db.get_meta("data_unsafe:binance:OLDUSDT:1h") == "{}"


def test_discovery_tick_refreshes_the_tip_before_completing(tmp_path, monkeypatch):
    c = collector(tmp_path)
    c.registry, c.vps_id, c._active, c._need_schema_bump = {}, "x", set(), False
    c._ws = c._binance_ws = type("W", (), {"set_pairs": lambda self, p: None})()
    c._reload_registry = lambda: None
    order = []
    c._refresh_recent = lambda p: order.append("tip")
    c._complete_window = lambda p, need: order.append(("window", need))
    monkeypatch.setattr(collect, "discover_pairs", lambda r, v: ([(PAIR, "bot")], []))
    monkeypatch.setattr(collect, "required_bars_by_pair", lambda i, r: {PAIR.key(): 300})
    c._discovery_and_bootstrap()
    assert order == ["tip", ("window", 300)]
