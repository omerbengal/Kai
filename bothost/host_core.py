"""Bot host - storage, Telegram client, DPAPI secrets, routing helpers (06/12/2026, Omer msgs 23638-23646).

Everything here is synchronous and side-effect free at import time, so the tests can use it directly.
The async runtime (agent turns) lives in bothost.py.
"""
import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("BOTHOST_DATA", "D:/KaiBots/bothost")
CONFIG = os.environ.get("BOTHOST_CONFIG", "D:/Kai/config/bothost.json")
SECRETS_DIR = os.environ.get("BOTHOST_SECRETS_DIR", os.path.join(DATA, "secrets"))
RLM = "\u200f"
TOKEN_RE = re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{30,}\b")


def rtl(text):
    return "\n".join(RLM + ln if ln and not ln.startswith(RLM) else ln for ln in (text or "").split("\n"))


def load_cfg(path=None):
    with open(path or CONFIG, encoding="utf-8") as f:
        return json.load(f)


# ------------------------------------------------------------------ DPAPI (ctypes: no pywin32 in the venv)
class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _crypt(fn_name, data: bytes) -> bytes:
    buf = ctypes.create_string_buffer(data, len(data))
    inb = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = _Blob()
    fn = getattr(ctypes.windll.crypt32, fn_name)
    if fn_name == "CryptProtectData":
        ok = fn(ctypes.byref(inb), ctypes.c_wchar_p("kai-bothost"), None, None, None, 0, ctypes.byref(out))
    else:
        ok = fn(ctypes.byref(inb), None, None, None, None, 0, ctypes.byref(out))
    if not ok:
        raise OSError(f"{fn_name} failed")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def save_secret(name, data: dict):
    """D:/KaiBots/bothost/secrets/<name>.dpapi - Kai-public-tools/sanitize.py decrypts every
    D:/KaiBots/*/secrets/*.dpapi in memory, so the public scanner blocks these values anywhere."""
    os.makedirs(SECRETS_DIR, exist_ok=True)
    path = os.path.join(SECRETS_DIR, f"{name}.dpapi")
    with open(path + ".tmp", "wb") as f:
        f.write(_crypt("CryptProtectData", json.dumps(data).encode("utf-8")))
    os.replace(path + ".tmp", path)


def load_secret(name) -> dict:
    with open(os.path.join(SECRETS_DIR, f"{name}.dpapi"), "rb") as f:
        return json.loads(_crypt("CryptUnprotectData", f.read()).decode("utf-8"))


# ------------------------------------------------------------------ Telegram
class TG:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}/"

    def call(self, method, http_timeout=30, **params):
        params.pop("reply_markup", None)      # no buttons in host bots (same rule as golink)
        data = urllib.parse.urlencode({k: (json.dumps(v) if isinstance(v, (dict, list)) else v)
                                       for k, v in params.items() if v is not None}).encode()
        with urllib.request.urlopen(self.base + method, data=data, timeout=http_timeout) as r:
            res = json.loads(r.read().decode("utf-8"))
        if not res.get("ok"):
            raise RuntimeError(f"{method}: {res.get('description')}")
        return res["result"]

    def send(self, chat_id, text, reply_to=None, entities=None):
        p = {"chat_id": chat_id, "text": text[:4096], "disable_web_page_preview": "true"}
        if reply_to:
            p["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        if entities:
            p["entities"] = entities
        return self.call("sendMessage", **p)


def utf16_len(s):
    return len(s.encode("utf-16-le")) // 2


def mention(owner_id, name, text):
    """text that starts with a text_mention of the owner (he has no @username): it notifies him."""
    body = RLM + name + ", " + text
    return body, [{"type": "text_mention", "offset": utf16_len(RLM), "length": utf16_len(name),
                   "user": {"id": owner_id, "is_bot": False, "first_name": name}}]


# ------------------------------------------------------------------ store
SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS inbox (id INTEGER PRIMARY KEY, bot TEXT, update_id INTEGER, chat_id INTEGER,
  msg_id INTEGER, payload TEXT, status TEXT DEFAULT 'pending', received_at REAL, note TEXT,
  UNIQUE(bot, update_id));
CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY, bot TEXT, chat_id INTEGER, msg_id INTEGER,
  user_id INTEGER, who TEXT, direction TEXT, text TEXT, ts REAL, inbox_id INTEGER);
CREATE INDEX IF NOT EXISTS messages_chat ON messages(bot, chat_id, ts);
CREATE TABLE IF NOT EXISTS sessions (bot TEXT, chat_id INTEGER, session_id TEXT, turns INTEGER DEFAULT 0,
  PRIMARY KEY(bot, chat_id));
CREATE TABLE IF NOT EXISTS questions (id INTEGER PRIMARY KEY, bot TEXT, chat_id INTEGER, src_msg_id INTEGER,
  question TEXT, src_text TEXT, q_chat_id INTEGER, q_msg_id INTEGER, status TEXT DEFAULT 'open', created REAL);
CREATE TABLE IF NOT EXISTS chats (bot TEXT, chat_id INTEGER, type TEXT, title TEXT, approved INTEGER,
  added_by INTEGER, ts REAL, PRIMARY KEY(bot, chat_id));
CREATE TABLE IF NOT EXISTS turns (id INTEGER PRIMARY KEY, bot TEXT, chat_id INTEGER, inbox_id INTEGER,
  kind TEXT, msg_date REAL, received_at REAL, started_at REAL, first_reply_at REAL, done_at REAL, ok INTEGER,
  cost REAL, num_turns INTEGER, model TEXT, resumed INTEGER, err TEXT);
CREATE TABLE IF NOT EXISTS denials (id INTEGER PRIMARY KEY, bot TEXT, chat_id INTEGER, kind TEXT, detail TEXT,
  ts REAL);
"""


class Store:
    def __init__(self, path=None):
        path = path or os.path.join(DATA, "bothost.db")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.text_factory = str
        self.lock = threading.Lock()
        with self.lock:
            self.db.executescript(SCHEMA)

    def x(self, sql, args=()):
        with self.lock:
            return self.db.execute(sql, args)

    def q(self, sql, args=()):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def get(self, key, default=None):
        r = self.q("SELECT value FROM kv WHERE key=?", (key,))
        return r[0][0] if r else default

    def put(self, key, value):
        self.x("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, str(value)))

    # inbox: an update is stored BEFORE the offset moves past it, so a crash never loses a message
    def inbox_add(self, bot, update):
        m = update.get("message") or update.get("my_chat_member") or {}
        cur = self.x("INSERT OR IGNORE INTO inbox (bot, update_id, chat_id, msg_id, payload, received_at) "
                     "VALUES (?,?,?,?,?,?)", (bot, update["update_id"], (m.get("chat") or {}).get("id"),
                                              m.get("message_id"), json.dumps(update, ensure_ascii=False),
                                              time.time()))
        return cur.lastrowid if cur.rowcount else None

    def inbox_set(self, iid, status, note=None):
        self.x("UPDATE inbox SET status=?, note=COALESCE(?, note) WHERE id=?", (status, note, iid))

    def inbox_open(self, bot):
        """pending + running (a crash mid-turn): rerun unless a reply to it was already sent."""
        out = []
        for iid, status, payload, ra in self.q("SELECT id, status, payload, received_at FROM inbox WHERE bot=? "
                                               "AND status IN ('pending','running') ORDER BY id", (bot,)):
            if status == "running" and self.q("SELECT 1 FROM messages WHERE inbox_id=? AND direction='out'", (iid,)):
                self.inbox_set(iid, "done", "answered before restart")
                continue
            out.append((iid, json.loads(payload), ra))
        return out

    def log_msg(self, bot, chat_id, msg_id, user_id, who, direction, text, inbox_id=None):
        self.x("INSERT INTO messages (bot, chat_id, msg_id, user_id, who, direction, text, ts, inbox_id) "
               "VALUES (?,?,?,?,?,?,?,?,?)", (bot, chat_id, msg_id, user_id, who, direction, text, time.time(),
                                              inbox_id))

    def history(self, bot, chat_id, query="", limit=10, exclude_msg=None):
        """messages of THIS bot in THIS chat only - a session can never read another chat."""
        sql = "SELECT ts, who, direction, text FROM messages WHERE bot=? AND chat_id=?"
        args = [bot, chat_id]
        if exclude_msg:
            sql += " AND NOT (direction='in' AND msg_id=?)"
            args.append(exclude_msg)
        q = (query or "").strip()
        if q:
            sql += " AND text LIKE ?"
            args.append(f"%{q}%")
        sql += " ORDER BY ts DESC LIMIT ?"
        args.append(limit)
        return self.q(sql, args)

    # sessions
    def session(self, bot, chat_id):
        r = self.q("SELECT session_id, turns FROM sessions WHERE bot=? AND chat_id=?", (bot, chat_id))
        return (r[0][0], r[0][1]) if r else (None, 0)

    def set_session(self, bot, chat_id, sid, turns):
        self.x("INSERT OR REPLACE INTO sessions VALUES (?,?,?,?)", (bot, chat_id, sid, turns))

    # questions to the owner
    def open_question(self, bot, chat_id, src_msg_id, question, src_text):
        return self.x("INSERT INTO questions (bot, chat_id, src_msg_id, question, src_text, created) "
                      "VALUES (?,?,?,?,?,?)", (bot, chat_id, src_msg_id, question, src_text, time.time())).lastrowid

    def set_question_msg(self, qid, q_chat_id, q_msg_id):
        self.x("UPDATE questions SET q_chat_id=?, q_msg_id=? WHERE id=?", (q_chat_id, q_msg_id, qid))

    def question_for_reply(self, bot, q_chat_id, q_msg_id):
        r = self.q("SELECT id, chat_id, src_msg_id, question, src_text FROM questions WHERE bot=? AND q_chat_id=? "
                   "AND q_msg_id=? AND status='open'", (bot, q_chat_id, q_msg_id))
        return r[0] if r else None

    def close_question(self, qid):
        self.x("UPDATE questions SET status='answered' WHERE id=?", (qid,))

    # chats the owner approved by adding the bot
    def chat_approved(self, bot, chat_id):
        r = self.q("SELECT approved FROM chats WHERE bot=? AND chat_id=?", (bot, chat_id))
        return bool(r and r[0][0])

    def set_chat(self, bot, chat_id, type_, title, approved, added_by):
        self.x("INSERT OR REPLACE INTO chats VALUES (?,?,?,?,?,?,?)",
               (bot, chat_id, type_, title, int(approved), added_by, time.time()))

    def deny(self, bot, chat_id, kind, detail):
        self.x("INSERT INTO denials (bot, chat_id, kind, detail, ts) VALUES (?,?,?,?,?)",
               (bot, chat_id, kind, str(detail)[:500], time.time()))


# ------------------------------------------------------------------ routing (pure)
def role_of(bcfg, owner_id, user_id):
    if user_id == owner_id:
        return "owner"
    if user_id in (bcfg.get("allowed_users") or []):
        return "guest"
    return None


def authorized(bcfg, owner_id, store, bot, msg):
    """(role, reason). Private chat: owner or an allowed user. Group: an approved chat (config allowed_chats, or
    the owner added the bot) AND an allowed sender. Everything else is ignored, never answered."""
    chat, user = msg.get("chat") or {}, (msg.get("from") or {}).get("id")
    role = role_of(bcfg, owner_id, user)
    if (msg.get("from") or {}).get("is_bot"):
        return None, "from a bot"
    if chat.get("type") == "private":
        return (role, "ok") if role else (None, "private chat from a stranger")
    if chat.get("id") not in (bcfg.get("allowed_chats") or []) and not store.chat_approved(bot, chat.get("id")):
        return None, "group not approved"
    return (role, "ok") if role else (None, "sender not allowed in group")


def guard_applies(mode, role):
    return mode == "all" or (mode == "guests" and role == "guest")
