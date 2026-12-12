"""Re-nag after downtime (12/12/2026: PC crashed 12:37 and sat at the login screen until 16:47).
trigger_at+5min was still hours in the past, so every heartbeat minute fired another ⏰.
NEXT_NAG_SQL must never schedule the next nag in the past, and must keep the no-drift
trigger_at+5 when on time."""
import os, sys, sqlite3
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import heartbeat


def next_nag(trigger_sql):
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE reminders (trigger_at TEXT)")
    c.execute(f"INSERT INTO reminders VALUES ({trigger_sql})")
    c.execute("UPDATE reminders SET trigger_at = " + heartbeat.NEXT_NAG_SQL)
    return c.execute("SELECT trigger_at, datetime('now') FROM reminders").fetchone()


def test_overdue_by_hours_moves_to_now_plus_5():
    nxt, now = next_nag("datetime('now', '-4 hours')")
    c = sqlite3.connect(":memory:")
    assert nxt > now
    assert nxt == c.execute("SELECT datetime(?, '+5 minutes')", (now,)).fetchone()[0]


def test_on_time_keeps_trigger_plus_5_no_drift():
    nxt, now = next_nag("datetime('now', '-30 seconds')")
    c = sqlite3.connect(":memory:")
    assert nxt == c.execute("SELECT datetime(?, '-30 seconds', '+5 minutes')", (now,)).fetchone()[0]


def test_both_update_paths_use_it():
    src = open(heartbeat.__file__, encoding="utf-8").read()
    assert src.count("trigger_at = \" + NEXT_NAG_SQL") == 2
    assert "trigger_at = datetime(trigger_at, '+5 minutes')" not in src
