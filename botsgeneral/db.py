from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Iterable

from botsgeneral.models import CandlePair, CandleRow, TF_MS

SCHEMA = """
CREATE TABLE IF NOT EXISTS candles (
  exchange TEXT NOT NULL,
  symbol TEXT NOT NULL,
  timeframe TEXT NOT NULL,
  ts_ms INTEGER NOT NULL,
  open REAL NOT NULL,
  high REAL NOT NULL,
  low REAL NOT NULL,
  close REAL NOT NULL,
  volume REAL NOT NULL,
  quote_volume REAL,
  trades INTEGER,
  taker_buy_base REAL,
  taker_buy_quote REAL,
  updated_at_ms INTEGER NOT NULL,
  PRIMARY KEY (exchange, symbol, timeframe, ts_ms)
);
CREATE INDEX IF NOT EXISTS idx_candles_lookup
  ON candles (exchange, symbol, timeframe, ts_ms DESC);

CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS discovered_pairs (
  exchange TEXT NOT NULL,
  symbol TEXT NOT NULL,
  timeframe TEXT NOT NULL,
  bot_name TEXT NOT NULL,
  updated_at_ms INTEGER NOT NULL,
  PRIMARY KEY (exchange, symbol, timeframe, bot_name)
);
"""


class CandleDB:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), timeout=60, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def set_meta(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        self._conn.commit()

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def upsert_candles(self, rows: Iterable[CandleRow]) -> int:
        """Insert new bars; on conflict update only when OHLCV/aux fields differ.

        Never deletes history. Corrected exchange bars (same ts_ms, new OHLCV)
        overwrite the previous row and bump ``updated_at_ms``.
        """
        now = int(time.time() * 1000)
        payload = [r.as_db_tuple(now) for r in rows]
        if not payload:
            return 0
        self._conn.executemany(
            """
            INSERT INTO candles (
              exchange, symbol, timeframe, ts_ms,
              open, high, low, close, volume,
              quote_volume, trades, taker_buy_base, taker_buy_quote,
              updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(exchange, symbol, timeframe, ts_ms) DO UPDATE SET
              open=excluded.open,
              high=excluded.high,
              low=excluded.low,
              close=excluded.close,
              volume=excluded.volume,
              quote_volume=excluded.quote_volume,
              trades=excluded.trades,
              taker_buy_base=excluded.taker_buy_base,
              taker_buy_quote=excluded.taker_buy_quote,
              updated_at_ms=excluded.updated_at_ms
            WHERE
              candles.open IS NOT excluded.open
              OR candles.high IS NOT excluded.high
              OR candles.low IS NOT excluded.low
              OR candles.close IS NOT excluded.close
              OR candles.volume IS NOT excluded.volume
              OR ifnull(candles.quote_volume, -1) IS NOT ifnull(excluded.quote_volume, -1)
              OR ifnull(candles.trades, -1) IS NOT ifnull(excluded.trades, -1)
              OR ifnull(candles.taker_buy_base, -1) IS NOT ifnull(excluded.taker_buy_base, -1)
              OR ifnull(candles.taker_buy_quote, -1) IS NOT ifnull(excluded.taker_buy_quote, -1)
            """,
            payload,
        )
        self._conn.commit()
        return len(payload)

    def replace_discovered(self, items: list[tuple[CandlePair, str]]) -> None:
        now = int(time.time() * 1000)
        self._conn.execute("DELETE FROM discovered_pairs")
        self._conn.executemany(
            """
            INSERT INTO discovered_pairs(exchange, symbol, timeframe, bot_name, updated_at_ms)
            VALUES (?, ?, ?, ?, ?)
            """,
            [(p.exchange, p.symbol, p.timeframe, bot, now) for p, bot in items],
        )
        self._conn.commit()
        self.set_meta("discovered_pairs_json", json.dumps([
            {"exchange": p.exchange, "symbol": p.symbol, "timeframe": p.timeframe, "bot": bot}
            for p, bot in items
        ]))

    def list_discovered(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT exchange, symbol, timeframe, bot_name, updated_at_ms FROM discovered_pairs "
            "ORDER BY exchange, symbol, timeframe, bot_name"
        ).fetchall()
        return [
            {
                "exchange": r[0],
                "symbol": r[1],
                "timeframe": r[2],
                "bot": r[3],
                "updated_at_ms": r[4],
            }
            for r in rows
        ]

    def latest_ts(self, pair: CandlePair) -> int | None:
        row = self._conn.execute(
            "SELECT MAX(ts_ms) FROM candles WHERE exchange=? AND symbol=? AND timeframe=?",
            (pair.exchange, pair.symbol, pair.timeframe),
        ).fetchone()
        return int(row[0]) if row and row[0] is not None else None

    def delete_meta(self, key: str) -> None:
        self._conn.execute("DELETE FROM meta WHERE key=?", (key,))
        self._conn.commit()

    def meta_keys(self, pattern: str) -> list[str]:
        return [r[0] for r in self._conn.execute("SELECT key FROM meta WHERE key LIKE ?", (pattern,))]

    def candle_count(self, pair: CandlePair) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM candles WHERE exchange=? AND symbol=? AND timeframe=?",
            (pair.exchange, pair.symbol, pair.timeframe),
        ).fetchone()
        return int(row[0] if row else 0)

    def list_series(self) -> list[tuple[str, str, str, int]]:
        rows = self._conn.execute(
            """
            SELECT exchange, symbol, timeframe, COUNT(*)
            FROM candles
            GROUP BY exchange, symbol, timeframe
            ORDER BY exchange, symbol, timeframe
            """
        ).fetchall()
        return [(str(r[0]), str(r[1]), str(r[2]), int(r[3])) for r in rows]

    def delete_incomplete_tips(self, pairs: Iterable[CandlePair] | None = None) -> int:
        """Remove still-forming tip bars (open + tf duration > now). Returns rows deleted."""
        now = int(time.time() * 1000)
        if pairs is None:
            series = [(e, s, t) for e, s, t, _n in self.list_series()]
        else:
            series = [(p.exchange, p.symbol, p.timeframe) for p in pairs]
        deleted = 0
        for ex, sym, tf in series:
            step = TF_MS.get(tf)
            if not step:
                continue
            # Keep only bars whose close time is strictly in the past
            cur = self._conn.execute(
                """
                DELETE FROM candles
                WHERE exchange=? AND symbol=? AND timeframe=?
                  AND (ts_ms + ?) > ?
                """,
                (ex, sym, tf, int(step), now),
            )
            deleted += int(cur.rowcount or 0)
        self._conn.commit()
        return deleted

    def delete_timeframe(self, timeframe: str, *, vacuum: bool = True) -> dict:
        """Drop every series on this timeframe (e.g. leftover 1m). Frees disk if vacuum."""
        tf = str(timeframe).strip()
        rows = self._conn.execute(
            "SELECT exchange, symbol, COUNT(*) FROM candles WHERE timeframe=? "
            "GROUP BY exchange, symbol",
            (tf,),
        ).fetchall()
        cur = self._conn.execute("DELETE FROM candles WHERE timeframe=?", (tf,))
        deleted = int(cur.rowcount or 0)
        self._conn.commit()
        if vacuum:
            self._conn.execute("VACUUM")
        return {
            "timeframe": tf,
            "deleted_bars": deleted,
            "series": [
                {"exchange": r[0], "symbol": r[1], "bars": int(r[2])} for r in rows
            ],
        }

    def delete_series_except(self, keep: set[tuple[str, str, str]]) -> dict:
        """Delete candle series not in keep={(exchange,symbol,timeframe)}. Returns purge stats."""
        before = self.list_series()
        removed: list[tuple[str, str, str, int]] = []
        for ex, sym, tf, n in before:
            key = (ex, sym, tf)
            if key in keep:
                continue
            self._conn.execute(
                "DELETE FROM candles WHERE exchange=? AND symbol=? AND timeframe=?",
                (ex, sym, tf),
            )
            removed.append((ex, sym, tf, n))
        self._conn.commit()
        self._conn.execute("VACUUM")
        return {
            "kept": sorted(keep),
            "removed": [{"exchange": e, "symbol": s, "timeframe": t, "bars": n} for e, s, t, n in removed],
            "removed_series": len(removed),
            "removed_bars": sum(n for *_, n in removed),
        }

    def freshness_report(self) -> list[dict]:
        rows = self._conn.execute(
            """
            SELECT exchange, symbol, timeframe, MAX(ts_ms), COUNT(*)
            FROM candles
            GROUP BY exchange, symbol, timeframe
            ORDER BY exchange, symbol, timeframe
            """
        ).fetchall()
        now = int(time.time() * 1000)
        out = []
        for ex, sym, tf, last_ts, n in rows:
            lag_ms = now - int(last_ts) if last_ts else None
            expected = TF_MS.get(tf, 3_600_000)
            stale = lag_ms is not None and lag_ms > expected * 2.5
            out.append(
                {
                    "exchange": ex,
                    "symbol": sym,
                    "timeframe": tf,
                    "last_ts_ms": last_ts,
                    "bars": n,
                    "lag_sec": round(lag_ms / 1000, 1) if lag_ms is not None else None,
                    "stale": stale,
                }
            )
        return out
