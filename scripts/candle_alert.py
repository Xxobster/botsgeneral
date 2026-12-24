#!/usr/bin/env python3
"""Push a phone alert when a bot refuses to decide because of candles (ntfy). Run every 5 minutes on each server.

Alerted: a refused decision (hole, stale data) not followed by a good one; no decision for two bars; a hole the
collector could not fill. One message when it starts, one when it ends. A hole the bot repaired itself: one message a
day per bot. Read-only on logs and the candle database; writes only its own state file.

  NTFY_URL=https://ntfy.sh/<topic>   (in /etc/botsgeneral/alert.env)
  python scripts/candle_alert.py [--test] [--dry-run]
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import socket
import sqlite3
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

LOCAL = timezone(timedelta(hours=7))  # Micah: Asia/Bangkok
STATE = Path("/var/lib/botsgeneral/candle_alert_state.json")
TAIL = 2_000_000
TF_SEC = {"15m": 900, "1h": 3600, "4h": 14400}
REFUSED = re.compile(
    r"^\S+ (DATA_UNSAFE (block_entry|pre_place)|DATA_UNSAFE \w+USDT bar=|LOAD_FAIL .*hole in shared candles"
    r"|DECIDE_REFUSED (candle_|not_enough_candles|4h_tip|15m_tip))"
)
GOOD = re.compile(r"^\S+ DECIDE \{")
HEALED = re.compile(r"^\S+ CANDLE_GAP_HEALED ")
ORDER_END = re.compile(r"^\S+ ORDER_RESULT ")


def resting_bars(decide_line: str) -> int:
    """Bars a new limit order may rest: the bot waits on it and writes no decision meanwhile."""
    try:
        d = json.loads(decide_line.split(" DECIDE ", 1)[1])
        return int(d.get("work_bars") or 0) if d.get("action") == "ENTER_LIMIT" else 0
    except (ValueError, TypeError, AttributeError):
        return 0


def stamp(line: str) -> float | None:
    try:
        return datetime.strptime(line[:20], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def read_bot(lines: list[str]) -> dict:
    """Last good decision, first refusal since it, last self-repair, bars of a limit order still awaited."""
    good = refused = healed = None
    waiting = 0
    for i, line in enumerate(lines):
        t = stamp(line)
        if t is None:
            continue
        if GOOD.match(line):
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            if not ("DATA_UNSAFE block_entry" in nxt and stamp(nxt) == t):
                good, refused, waiting = t, None, resting_bars(line)
        elif ORDER_END.match(line):
            good, waiting = t, 0
        elif REFUSED.match(line):
            refused = refused or t
        elif HEALED.match(line):
            healed = t
    return {"good": good, "refused": refused, "healed": healed, "waiting": waiting}


def problems(bots: dict[str, dict], holes: list[dict], now: float) -> dict[str, tuple[float, str]]:
    """key -> (since, what). ``bots``: unit -> {sym, tf, started, good, refused, healed}."""
    out = {}
    for unit, b in bots.items():
        name = f"{unit} ({b['sym']} {b['tf']})"
        bar = TF_SEC.get(b["tf"], 3600)
        last = max(x for x in (b["good"], b["started"], 0) if x is not None)
        if b["refused"]:
            out[f"refused:{unit}"] = (b["refused"], f"{name} refuse de décider (bougies)")
        elif now - last > (2 + b.get("waiting", 0)) * bar + 600:
            out[f"silent:{unit}"] = (last, f"{name} n'a rien décidé depuis deux bougies")
    for h in holes:
        out[f"hole:{h['symbol']}:{h['timeframe']}"] = (
            h["updated_ms"] / 1000, f"{h['symbol']} {h['timeframe']}: trou que le collecteur n'arrive pas à combler")
    return out


def clock(t: float) -> str:
    return datetime.fromtimestamp(t, LOCAL).strftime("%d/%m %H:%M")


def step(state: dict, bots: dict, holes: list[dict], now: float, send) -> dict:
    """Send what is new or over. A message that cannot be sent is retried at the next run."""
    open_, healed = dict(state.get("open", {})), dict(state.get("healed", {}))
    found = problems(bots, holes, now)
    for key, (since, what) in found.items():
        if key not in open_ and send(f"⚠ {what}. Depuis {clock(since)}. Pas encore réparé."):
            open_[key] = {"since": since, "what": what}
    for key, was in list(open_.items()):
        if key not in found:
            minutes = int((now - was["since"]) / 60)
            if send(f"✅ Réparé: {was['what']}. Début {clock(was['since'])}, fin avant {clock(now)} ({minutes} min)."):
                del open_[key]
    for unit, b in bots.items():
        day = clock(b["healed"])[:5] if b["healed"] else None
        if day and now - b["healed"] < 3600 and healed.get(unit) != day:
            if send(f"ℹ {unit} ({b['sym']} {b['tf']}): bougies manquantes rechargées automatiquement à {clock(b['healed'])}. Le robot a décidé normalement."):
                healed[unit] = day
    return {"open": open_, "healed": healed}


def collect_bots(now: float) -> dict[str, dict]:
    import subprocess

    out = {}
    for svc in glob.glob("/etc/systemd/system/llm2-*.service"):
        unit = Path(svc).stem
        text = Path(svc).read_text()
        pack = re.search(r"--pack\s+(\S+)", text)
        show = subprocess.run(["systemctl", "show", "-p", "ActiveState", "-p", "ActiveEnterTimestampMonotonic", unit],
                              capture_output=True, text=True).stdout
        kv = dict(x.split("=", 1) for x in show.split() if "=" in x)
        if not pack or kv.get("ActiveState") != "active":
            continue
        try:
            strat = json.loads((Path(pack[1]) / "strategy.json").read_text())
            sym, tf = strat["symbol"], strat["timeframe"]
        except (OSError, KeyError, json.JSONDecodeError):
            continue
        up = float(Path("/proc/uptime").read_text().split()[0]) - int(kv.get("ActiveEnterTimestampMonotonic", 0)) / 1e6
        lines: list[str] = []
        for log in sorted(glob.glob(f"/opt/{unit}/logs/*.log"), key=os.path.getmtime):
            with open(log, "rb") as f:
                f.seek(max(0, f.seek(0, 2) - TAIL))
                lines += f.read().decode("utf-8", "replace").splitlines()
        out[unit] = {"sym": sym, "tf": tf, "started": now - up, **read_bot(lines)}
    return out


def collect_holes(db: str) -> list[dict]:
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30) as con:
        rows = con.execute("select value from meta where key like 'data_unsafe:%:hole'").fetchall()
    return [json.loads(r[0]) for r in rows]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--test", action="store_true", help="send one test message and exit")
    ap.add_argument("--dry-run", action="store_true", help="print instead of sending; state untouched")
    args = ap.parse_args(argv)
    url, host = os.environ.get("NTFY_URL", ""), socket.gethostname()
    if not url and not args.dry_run:
        print("NTFY_URL missing", file=sys.stderr)
        return 2
    label = os.environ.get("ALERT_HOST", host)

    def send(message: str) -> bool:
        if args.dry_run:
            print(label, message)
            return True
        try:
            req = urllib.request.Request(url, data=f"{label} · {message}".encode(), headers={"Title": "Bots", "Priority": "high"})
            urllib.request.urlopen(req, timeout=15).read()
            return True
        except Exception as exc:  # noqa: BLE001
            print(f"send failed: {type(exc).__name__}", file=sys.stderr)  # never print the URL
            return False

    if args.test:
        return 0 if send("Test des alertes bougies: si tu lis ceci, tout marche.") else 1
    now = datetime.now(timezone.utc).timestamp()
    try:
        state = json.loads(STATE.read_text())
    except (OSError, json.JSONDecodeError):
        state = {}
    new = step(state, collect_bots(now), collect_holes(os.environ.get("SHARED_CANDLES_DB") or "/var/lib/botsgeneral/shared_candles.db"), now, send)
    if not args.dry_run:
        STATE.write_text(json.dumps(new))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
