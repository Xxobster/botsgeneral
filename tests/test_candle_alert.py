import importlib.util
from pathlib import Path

SPEC = importlib.util.spec_from_file_location("a", Path(__file__).resolve().parents[1] / "scripts" / "candle_alert.py")
a = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(a)

NOW = a.stamp("2026-12-24T12:00:00Z")


def bot(lines, tf="1h", started=NOW - 90000):
    return {"u": {"sym": "XUSDT", "tf": tf, "started": started, **a.read_bot(lines)}}


def run(state, bots, holes=(), ok=True, now=NOW):
    sent = []
    state = a.step(state, bots, list(holes), now, lambda m: sent.append(m) or ok)
    return state, sent


def test_refusal_is_told_once_then_its_end_once():
    bad = bot(["2026-12-24T10:00:05Z DECIDE {}", "2026-12-24T11:00:05Z LOAD_FAIL XUSDT 1h: hole in shared candles and ..."])
    state, sent = run({}, bad)
    assert len(sent) == 1 and "refuse" in sent[0] and "XUSDT 1h" in sent[0]
    state, sent = run(state, bad)
    assert sent == []
    state, sent = run(state, bot(["2026-12-24T11:00:05Z LOAD_FAIL x: hole in shared candles", "2026-12-24T11:59:00Z DECIDE {}"]))
    assert len(sent) == 1 and sent[0].startswith("✅") and not state["open"]


def test_blocked_entry_right_after_decide_counts_as_refusal():
    b = bot(["2026-12-24T11:00:05Z DECIDE {}", "2026-12-24T11:00:05Z DATA_UNSAFE block_entry code=CANDLE_STALE"])
    assert "refused:u" in a.problems(b, [], NOW)


def test_transient_heartbeat_is_not_an_alert_but_silence_is():
    flap = bot(["2026-12-24T11:00:05Z DECIDE {}", "2026-12-24T11:30:00Z DATA_UNSAFE heartbeat code=CLOCK_SKEW"])
    assert a.problems(flap, [], NOW) == {}
    assert "silent:u" in a.problems(bot(["2026-12-24T08:00:05Z DECIDE {}"]), [], NOW)
    assert a.problems(bot([], tf="4h", started=NOW - 600), [], NOW) == {}


def test_unsent_message_is_retried_and_holes_and_self_repairs_are_reported():
    hole = [{"symbol": "XUSDT", "timeframe": "1h", "updated_ms": NOW * 1000}]
    state, _ = run({}, {}, hole, ok=False)
    assert not state["open"]
    state, sent = run(state, {}, hole)
    assert len(sent) == 1 and "combler" in sent[0]
    healed = bot(["2026-12-24T11:30:00Z CANDLE_GAP_HEALED XUSDT 1h bars=3000", "2026-12-24T11:30:02Z DECIDE {}"])
    state, sent = run({}, healed)
    assert len(sent) == 1 and "rechargées" in sent[0] and run(state, healed)[1] == []
