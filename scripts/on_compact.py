#!/usr/bin/env python3
"""
on_compact.py — Hook fired by Claude Code on PreCompact or PostCompact events.

Called via settings.json hooks with stdin JSON:
  {
    "hook_event_name": "PreCompact" | "PostCompact",
    "compaction_trigger": "auto" | "manual",
    "session_id": "...",
    "transcript_path": "..."
  }

Both events are logged to action_log. Telegram gets ONE message, on PostCompact only:
PreCompact also fires when no compact follows (5 "started" notices with no end,
19-24/12/2026), so a "started" notice is not sent.
"""

import sys
import json
import sqlite3
import urllib.request

import local_tz  # home timezone (travel-mode aware)

BOT_TOKEN = __import__("os").environ["KAI_TELEGRAM_BOT_TOKEN"]
CHAT_ID = __import__("os").environ.get("KAI_TELEGRAM_CHAT_ID", "")
DB_PATH = "D:/Kai/kai.db"


def send_telegram(text: str) -> None:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = json.dumps({"chat_id": CHAT_ID, "text": text}).encode()
    req = urllib.request.Request(url, payload, {"Content-Type": "application/json"})
    try:
        resp = urllib.request.urlopen(req, timeout=10)
        import tg_log  # keeps it in `messages`
        tg_log.save_response(resp, text)
    except Exception as e:
        print(f"[on_compact] Telegram send failed: {e}", file=sys.stderr)


def log_to_db(event: str, trigger: str, session_id: str) -> None:
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.text_factory = str
        conn.execute(
            "INSERT INTO action_log (agent, action, details) VALUES (?, ?, ?)",
            ("on_compact", event, f"trigger={trigger} session={session_id}"),
        )
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[on_compact] DB log failed: {e}", file=sys.stderr)


def main() -> None:
    # Read hook input from stdin
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
    except Exception:
        data = {}

    event = data.get("hook_event_name", "PostCompact")
    trigger = data.get("trigger") or data.get("compaction_trigger") or "auto"
    session_id = data.get("session_id", "unknown")

    now_local = local_tz.now_local().strftime("%H:%M")

    if trigger == "auto":
        trigger_label = "אוטומטי"
        emoji = "🗜️"
    else:
        trigger_label = "ידני"
        emoji = "📦"

    log_to_db(event, trigger, session_id)
    if event != "PostCompact":
        return

    msg = f"\u200F{emoji} קומפקט הסתיים ({trigger_label}) — {now_local}\nהיסטוריית השיחה סוכמה. הקונטקסט אופס."
    send_telegram(msg)


if __name__ == "__main__":
    main()
