"""A new bot's series are filled and checked BEFORE it starts (the collector only follows running bots)."""
from __future__ import annotations

import sys

from botsgeneral import collect
from live_candles.reader import window_state
from test_collector_window_complete import bars

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1] / "scripts"))
import candle_check  # noqa: E402


def test_pair_option_fills_a_series_no_running_bot_asks_for(tmp_path, monkeypatch, capsys):
    db = str(tmp_path / "c.db")
    monkeypatch.setenv("SHARED_CANDLES_DB", db)
    asked = []

    def fill(self, pair, need):
        asked.append((pair.exchange, pair.symbol, pair.timeframe, need))
        return self.db.upsert_candles(bars(range(need)))

    monkeypatch.setattr(collect.Collector, "_ensure_needed_history", fill)
    monkeypatch.setattr(collect.Collector, "_refresh_recent", lambda self, pair: None)
    assert candle_check.main(["--pair", "XUSDT:1h"]) == 0
    assert asked == [("binance", "XUSDT", "1h", 500)]  # the 1h default lookback
    assert window_state("binance", "XUSDT", "1h", 500, db_path=db)["holes"] == 0
    assert "CANDLES_OK" in capsys.readouterr().out


def test_pair_option_says_missing_when_the_exchange_gives_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SHARED_CANDLES_DB", str(tmp_path / "c.db"))
    monkeypatch.setattr(collect.Collector, "_ensure_needed_history", lambda self, p, n: 0)
    monkeypatch.setattr(collect.Collector, "_refresh_recent", lambda self, pair: None)
    assert candle_check.main(["--pair", "XUSDT:1h:700"]) == 1
    assert "need=700" in capsys.readouterr().out
