"""Link-shortener bot: pure routing logic + history store (05/12/2026).

The bot serves people OTHER than Omer (first: one guest) in its own Telegram group. It turns a link, an
image (jpg/png) or a PDF into a short link on the organisation's shortener platform, keeps a history of
every short link, and asks Omer (tagged, in the group) whenever it is unsure.

Hard rules (Omer, msgs 23516 / 23531), enforced in code, not in a prompt:
  * never a message with inline buttons (a guest could press them) - the sender has no reply_markup at all
  * a question to Omer waits for OMER's answer only; a guest answering it gets a polite "waiting for the
    bot's manager" line
  * the bot reads no personal data: no kai.db, no memory, no other Kai bot; its own store only
  * users = Omer + config allowed_users; everyone else is ignored (and reported to Omer once)

Everything here is I/O-free so tests/test_golink.py can drive it with plain dicts.
"""
import hashlib
import json
import re
import sqlite3
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit

RLM = "\u200f"
OMER_ID = ${KAI_TELEGRAM_CHAT_ID}

IMAGE_EXT = {".jpg", ".jpeg", ".png"}
DOC_EXT = {".pdf"} | IMAGE_EXT
MIME_OK = {"application/pdf", "image/jpeg", "image/png"}

URL_RE = re.compile(r"(?i)\b((?:https?://|www\.)[^\s<>\"']+)")
TRAIL = ".,;:!?)]}>\u05f3\u05f4'\""
# a question about the past ("did we shorten this before?")
HISTORY_RE = re.compile(r"(קיצרנו|קצרנו|עשינו|עשית|כבר|בעבר|קודם|פעם|היה|יש לנו|קיים|did we|before|already)", re.I)
# a plain request to shorten (text that adds nothing to decide)
SHORTEN_RE = re.compile(r"^(?:תקצר|לקצר|קצר|קיצור|תעשה קיצור|תעשה קישור|קישור|בבקשה|תודה|פליז|please|"
                        r"short(?:en)?|link|\s|[!.,?🙏🏻🙏])*$", re.I)
TRIVIAL_RE = re.compile(r"^(?:תודה(?: רבה)?|תודה רבה!?|היי|הי|שלום|בוקר טוב|ערב טוב|אחלה|מעולה|סבבה|"
                        r"thanks|thank you|hi|hello|👍🏻?|🙏🏻?|❤️|♥️|\s|[!.])+$", re.I)
YES_RE = re.compile(r"^(?:כן|תקצר|לקצר|תעשה|סבבה|אוקיי|אוקי|ok|okay|yes|יאללה|בטח|קדימה)\b", re.I)
NO_RE = re.compile(r"^(?:לא|אל ת|תדלג|דלג|עזוב|no|skip)", re.I)
CODE_RE = re.compile(r"^\D*(\d{4,8})\D*$")
MFA_RE = re.compile(r"(?i)^/mfa\s+(sms|call|app)\s*$")


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def rtl(text):
    return "\n".join(RLM + ln if ln and not ln.startswith(RLM) else ln for ln in text.split("\n"))


# ------------------------------------------------------------------ URLs
def normalize_url(u: str) -> str:
    """Key for 'did we shorten this before': scheme/host case-folded, no fragment, no trailing slash."""
    u = u.strip().rstrip(TRAIL)
    if u.lower().startswith("www."):
        u = "https://" + u
    try:
        p = urlsplit(u)
    except ValueError:
        return u
    scheme = "https" if p.scheme.lower() in ("http", "https") else p.scheme.lower()
    path = p.path.rstrip("/") or ""
    return urlunsplit((scheme, p.netloc.lower(), path, p.query, ""))


def _utf16_slice(text, offset, length):
    b = text.encode("utf-16-le")
    return b[offset * 2:(offset + length) * 2].decode("utf-16-le", "ignore")


def message_urls(msg: dict):
    """URLs in text/caption: Telegram entities first (they catch bare domains), then a regex sweep."""
    text = msg.get("text") or msg.get("caption") or ""
    ents = msg.get("entities") or msg.get("caption_entities") or []
    out = []
    for e in ents:
        if e.get("type") == "url":
            out.append(_utf16_slice(text, e["offset"], e["length"]))
        elif e.get("type") == "text_link" and e.get("url"):
            out.append(e["url"])
    for m in URL_RE.finditer(text):
        out.append(m.group(1))
    seen, res = set(), []
    for u in out:
        u = u.strip().rstrip(TRAIL)
        k = normalize_url(u)
        if u and k not in seen:
            seen.add(k)
            res.append(u)
    return res


def text_without_urls(msg: dict, urls):
    text = msg.get("text") or msg.get("caption") or ""
    for u in urls:
        text = text.replace(u, " ")
    text = URL_RE.sub(" ", text)
    return re.sub(r"\s+", " ", text.replace(RLM, "")).strip(" .,;:")


def extract(msg: dict):
    """(items, unsupported, rest_text). item = {'kind': 'url'|'image'|'pdf', ...}."""
    items, unsupported = [], []
    urls = message_urls(msg)
    for u in urls:
        items.append({"kind": "url", "url": u, "key": normalize_url(u)})
    if msg.get("photo"):
        big = max(msg["photo"], key=lambda p: p.get("file_size") or p.get("width", 0) * p.get("height", 0))
        items.append({"kind": "image", "file_id": big["file_id"], "name": f"photo_{msg.get('message_id')}.jpg",
                      "size": big.get("file_size")})
    doc = msg.get("document")
    if doc:
        name = doc.get("file_name") or "file"
        ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
        mime = (doc.get("mime_type") or "").lower()
        if ext in DOC_EXT and (not mime or mime in MIME_OK):
            items.append({"kind": "pdf" if ext == ".pdf" else "image", "file_id": doc["file_id"], "name": name,
                          "size": doc.get("file_size")})
        else:
            unsupported.append({"kind": "document", "file_id": doc["file_id"], "name": name, "mime": mime,
                                "size": doc.get("file_size")})
    for k in ("video", "voice", "audio", "animation", "sticker", "video_note", "contact", "location", "poll"):
        if msg.get(k):
            v = msg[k] if isinstance(msg[k], dict) else {}
            unsupported.append({"kind": k, "file_id": v.get("file_id"), "name": v.get("file_name") or k})
    return items, unsupported, text_without_urls(msg, urls)


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ------------------------------------------------------------------ store
SCHEMA = """
CREATE TABLE IF NOT EXISTS links (
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, source TEXT NOT NULL, key TEXT NOT NULL,
  short_url TEXT NOT NULL, created_at TEXT NOT NULL, requested_by INTEGER, chat_id INTEGER, msg_id INTEGER);
CREATE INDEX IF NOT EXISTS links_key ON links(key);
CREATE TABLE IF NOT EXISTS questions (
  id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, bot_msg_id INTEGER, guest_msg_id INTEGER,
  payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open', created_at TEXT NOT NULL, answer TEXT);
CREATE TABLE IF NOT EXISTS seen_users (user_id INTEGER PRIMARY KEY, name TEXT, first_seen TEXT, reported INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS injections (
  id INTEGER PRIMARY KEY, user_id INTEGER, msg_id INTEGER, text TEXT, hits TEXT, created_at TEXT NOT NULL);
"""


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript(SCHEMA)
        self.db.commit()

    # links
    def add_link(self, kind, source, key, short_url, user=None, chat=None, msg=None):
        self.db.execute("INSERT INTO links (kind, source, key, short_url, created_at, requested_by, chat_id, msg_id)"
                        " VALUES (?,?,?,?,?,?,?,?)", (kind, source, key, short_url, now_iso(), user, chat, msg))
        self.db.commit()

    def find(self, key):
        r = self.db.execute("SELECT kind, source, short_url, created_at FROM links WHERE key=? ORDER BY id DESC"
                            " LIMIT 1", (key,)).fetchone()
        return dict(zip(("kind", "source", "short_url", "created_at"), r)) if r else None

    def recent(self, n=10):
        rows = self.db.execute("SELECT kind, source, short_url, created_at FROM links ORDER BY id DESC LIMIT ?", (n,))
        return [dict(zip(("kind", "source", "short_url", "created_at"), r)) for r in rows]

    def search_source(self, words, n=5):
        rows = self.db.execute("SELECT kind, source, short_url, created_at FROM links WHERE source LIKE ? "
                               "ORDER BY id DESC LIMIT ?", ("%" + words[:100] + "%", n))
        return [dict(zip(("kind", "source", "short_url", "created_at"), r)) for r in rows]

    def log_injection(self, user_id, msg_id, text, hits):
        self.db.execute("INSERT INTO injections (user_id, msg_id, text, hits, created_at) VALUES (?,?,?,?,?)",
                        (user_id, msg_id, text, hits, now_iso()))
        self.db.commit()

    # questions to Omer
    def open_question(self, chat_id, guest_msg_id, payload: dict):
        cur = self.db.execute("INSERT INTO questions (chat_id, guest_msg_id, payload, created_at) VALUES (?,?,?,?)",
                              (chat_id, guest_msg_id, json.dumps(payload, ensure_ascii=False), now_iso()))
        self.db.commit()
        return cur.lastrowid

    def set_question_msg(self, qid, bot_msg_id):
        self.db.execute("UPDATE questions SET bot_msg_id=? WHERE id=?", (bot_msg_id, qid))
        self.db.commit()

    def question_by_bot_msg(self, chat_id, bot_msg_id):
        r = self.db.execute("SELECT id, guest_msg_id, payload, status FROM questions WHERE chat_id=? AND bot_msg_id=?",
                            (chat_id, bot_msg_id)).fetchone()
        return {"id": r[0], "guest_msg_id": r[1], "payload": json.loads(r[2]), "status": r[3]} if r else None

    def open_questions(self, chat_id):
        rows = self.db.execute("SELECT id, guest_msg_id, payload, bot_msg_id FROM questions WHERE chat_id=? AND "
                               "status='open' ORDER BY id", (chat_id,)).fetchall()
        return [{"id": r[0], "guest_msg_id": r[1], "payload": json.loads(r[2]), "bot_msg_id": r[3]} for r in rows]

    def close_question(self, qid, answer):
        self.db.execute("UPDATE questions SET status='closed', answer=? WHERE id=?", (answer, qid))
        self.db.commit()

    # strangers
    def note_stranger(self, user_id, name):
        """True the first time this user is seen (so Omer is told once)."""
        if self.db.execute("SELECT 1 FROM seen_users WHERE user_id=?", (user_id,)).fetchone():
            return False
        self.db.execute("INSERT INTO seen_users (user_id, name, first_seen) VALUES (?,?,?)", (user_id, name, now_iso()))
        self.db.commit()
        return True

    def get(self, k, default=None):
        r = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return r[0] if r else default

    def put(self, k, v):
        self.db.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?,?)", (k, str(v)))
        self.db.commit()


# ------------------------------------------------------------------ texts (Hebrew, RTL)
def fmt_date(iso_utc):
    try:
        import sys
        sys.path.insert(0, "D:/Kai/scripts")
        import local_tz  # Israel, or the travel-mode destination
        return local_tz.fmt_local(iso_utc)
    except Exception:
        return iso_utc[:16]


T_WAIT_MANAGER = "תודה! 🙏🏻 השאלה הזו מחכה לתשובה מעומר, המנהל של הבוט. ברגע שהוא יענה אמשיך."
T_ASKED_OMER = "לא הייתי בטוח מה לעשות פה, אז שאלתי את עומר ⏳"
T_TRIVIAL = "בכיף 🙂 שלחו קישור, תמונה (jpg / png) או PDF ואחזיר קישור מקוצר."
T_OMER_SAID_NO = "עומר ביקש לא לטפל בזה."
T_HELD = "ההודעה הועברה לבדיקה של עומר, המנהל של הבוט ⏳"
T_FAILED = "משהו השתבש, עדכנתי את עומר ⏳"


def describe(item):
    if item["kind"] == "url":
        return item["url"]
    return item.get("name") or item["kind"]


def history_answer(lines):
    return "\n\n".join(lines)


# ------------------------------------------------------------------ routing
def role(user_id, cfg):
    if user_id == OMER_ID:
        return "omer"
    if user_id in set(int(x) for x in cfg.get("allowed_users", [])):
        return "guest"
    return "stranger"


# Omer's own link-free message counts as a request only when it is aimed at the bot (17/12/2026, Omer msgs
# 23742 / 23746: his "קאי שאלה, ..." at 12:06 was dropped as chat). Aimed = the bot's name anywhere in the text
# (not only at the start: "לא חייב להתחיל במילה קאי"), with a Hebrew prefix letter or two (לקאי, שקאי,
# וקאי), or Kai in English; an @...bot mention; or a reply to one of the bot's own messages. Chat with the
# guest that names none of these stays unanswered, as before.
BOT_NAME_RE = re.compile(r"(?<![\u05d0-\u05eaA-Za-z])(?:[\u05d5\u05d4\u05dc\u05e9\u05d1\u05de\u05db]{0,2}"
                         r"\u05e7\u05d0\u05d9|kai)(?![\u05d0-\u05eaA-Za-z])", re.I)
BOT_MENTION_RE = re.compile(r"@\w*bot\b", re.I)


def addressed_to_bot(msg: dict) -> bool:
    text = msg.get("text") or msg.get("caption") or ""
    if BOT_NAME_RE.search(text) or BOT_MENTION_RE.search(text):
        return True
    rt = msg.get("reply_to_message") or {}
    return bool((rt.get("from") or {}).get("is_bot"))


def display_name(frm):
    return " ".join(x for x in (frm.get("first_name"), frm.get("last_name")) if x) or str(frm.get("id"))


def route(msg: dict, cfg: dict, store: Store):
    """Decide what to do with one incoming Telegram message (code only, before any model sees anything):
      {'do': 'reply', 'text', 'reply_to'}           plain text (this bot never sends buttons)
      {'do': 'guest', 'msg', 'name'}                 -> injection pre-filter, then a session turn
      {'do': 'manager', 'q', 'answer'}               Omer answered a session question -> a [MANAGER] turn
      {'do': 'shorten_direct', 'items', 'reply_to'}  Omer approved a message the filter held (no session)
      {'do': 'close_q', 'qid', 'answer'} / {'do': 'report_stranger', 'user_id', 'name'}
      {'do': 'mfa_code' | 'mfa_method' | 'dm_status' | 'dm_history' | 'dm_reply', ...}  Omer's DM only
    """
    chat = msg.get("chat") or {}
    frm = msg.get("from") or {}
    uid = frm.get("id")
    who = role(uid, cfg)
    group_id = int(cfg.get("group_id") or 0)
    mid = msg.get("message_id")

    # ---- private chat: only Omer, only for MFA codes and a few commands
    if chat.get("type") == "private":
        if who != "omer":
            return []
        text = (msg.get("text") or "").strip()
        m = MFA_RE.match(text)
        if m:
            return [{"do": "mfa_method", "method": m.group(1).lower()}]
        m = CODE_RE.match(text)
        if m:
            return [{"do": "mfa_code", "code": m.group(1), "msg_id": mid}]
        if text in ("/status", "/start"):
            return [{"do": "dm_status"}]
        if text.startswith("/history"):
            return [{"do": "dm_history"}]
        return [{"do": "dm_reply", "text": "פה אני מקבל רק קוד אימות (ספרות בלבד), ‎/mfa sms|call|app, ‎/status, ‎/history."}]

    if not group_id or chat.get("id") != group_id:
        return []
    pending = {str(u).lstrip("@").lower() for u in cfg.get("pending_usernames", [])}

    def _pending(u):
        return bool(u.get("username")) and u["username"].lower() in pending and role(u.get("id"), cfg) == "stranger"
    if msg.get("new_chat_members"):
        # Omer named a guest by @username (the Bot API cannot turn it into an id): pin the numeric id the
        # first time that username shows up, then it is an ordinary allowed_users entry (06/12/2026)
        appr = [{"do": "approve_pending", "user_id": m["id"], "username": m["username"], "name": display_name(m)}
                for m in msg["new_chat_members"] if not m.get("is_bot") and _pending(m)]
        if appr:
            return appr
    if who == "stranger" and not frm.get("is_bot") and _pending(frm):
        return [{"do": "approve_pending", "user_id": uid, "username": frm["username"], "name": display_name(frm),
                 "msg": msg}]
    if msg.get("new_chat_members"):
        # someone was added (06/12/2026: the join was consumed silently, so the guest's id was lost until he
        # wrote). Report each new non-allowed person at once, with the id, so Omer can approve right away.
        return [{"do": "report_stranger", "user_id": m["id"], "name": display_name(m), "joined": True}
                for m in msg["new_chat_members"] if not m.get("is_bot") and role(m.get("id"), cfg) == "stranger"]
    if who == "stranger":
        if frm.get("is_bot") or uid is None:
            return []
        return [{"do": "report_stranger", "user_id": uid, "name": display_name(frm)}]

    reply_to = msg.get("reply_to_message") or {}
    q = store.question_by_bot_msg(group_id, reply_to.get("message_id")) if reply_to else None

    # ---- a guest answering a question meant for Omer: never an answer
    if who == "guest" and q and q["status"] == "open":
        return [{"do": "reply", "text": T_WAIT_MANAGER, "reply_to": mid}]

    if who == "omer":
        m = CODE_RE.match((msg.get("text") or "").strip())
        if m and store.get("awaiting_code") == "1":
            return [{"do": "mfa_code", "code": m.group(1), "msg_id": mid, "chat": group_id}]
        if re.fullmatch(r"\d{4,8}", (msg.get("text") or "").strip()):
            return []   # a bare login code nobody asked for never goes to the model
        items, unsupported, rest = extract(msg)
        openq = store.open_questions(group_id)
        target = q if (q and q["status"] == "open") else (openq[0] if len(openq) == 1 and not reply_to else None)
        if target and not items and not unsupported:
            return omer_answer(target, msg.get("text") or "", mid)
        if items or unsupported:
            return [{"do": "guest", "msg": msg, "name": "עומר (המנהל)"}]
        # every other message of Omer's reaches the session too (22/12/2026, Omer a message button: his
        # "בוקר טוב לשניכם" was dropped as chat while the guest's "האא חבר" got an answer). Before, only a
        # message aimed at the bot (addressed_to_bot, 17/12) passed.
        return [{"do": "guest", "msg": msg, "name": "עומר (המנהל)", "owner_q": True}]

    return [{"do": "guest", "msg": msg, "name": display_name(frm)}]


def omer_answer(q, text, mid):
    t = (text or "").strip()
    p = q["payload"]
    acts = [{"do": "close_q", "qid": q["id"], "answer": t[:500]}]
    if p.get("type") == "injection":
        # the filter held this message: Omer decides in code, the session never sees it
        if YES_RE.match(t):
            acts.append({"do": "shorten_direct", "items": p.get("items", []), "reply_to": q["guest_msg_id"]})
        elif NO_RE.match(t):
            acts.append({"do": "reply", "text": T_OMER_SAID_NO, "reply_to": q["guest_msg_id"]})
        return acts
    acts.append({"do": "manager", "q": q, "answer": t[:1000]})
    return acts


def assign_ids(items, unsupported):
    for n, it in enumerate(items, 1):
        it["id"] = f"#{n}"
    for n, u in enumerate(unsupported, len(items) + 1):
        u["id"] = f"#{n}"
    return items, unsupported


def ask_omer_text(question):
    return f"עומר, {question}"
