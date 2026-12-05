#!/usr/bin/env python
"""Link-shortener bot for people other than Omer - the runtime (05/12/2026, Omer msgs 23516 / 23531).

The brain is a Claude Code session (golink_session.py) - sandboxed: no built-in tools, no plugins, no Kai
MCPs, only the four golink tools (golink_mcp.py) that call back into THIS process. Code around it:

  Telegram (long poll) -> route (golink_core: roles, Omer-only answers, DM codes)
     -> guest message: download files, injection/override pre-filter (golink_guard)
          hit  -> NOT passed to the session: polite "forwarded to the manager", Omer tagged with the exact text
          ok   -> one session turn; its tool calls arrive at the local tool server below
  tool server (127.0.0.1, per-turn token) -> reply / ask_omer (output-checked, never buttons),
     shorten (platform thread: Playwright + the DPAPI login, never visible to the session), history_lookup

  python golink_bot.py run           long-poll Telegram (single instance, lock file)
  python golink_bot.py discover      print the chats/users the bot saw (setup: group id, guest's user id)
  python golink_bot.py status
  python golink_bot.py install-task  Windows task KaiGolinkBot: at logon + every 5 min (IgnoreNew = the lock
                                     keeps one copy; a crashed bot is back within 5 minutes)

Config: D:/Kai/config/golink.json  (group_id, allowed_users, url, mfa_method, platform flows)
Data:   D:/KaiBots/golink/          golink.db (history, questions, injections), secrets/ (DPAPI),
                                    browser_profile/, files/, session/ (the Claude session's folder), logs/
"""
import json
import os
import queue
import secrets
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import Future
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, "D:/Kai/scripts")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import net_ipv4  # noqa: F401,E402  IPv4 first (api.telegram.org over IPv6 fails on this PC)

import golink_core as core  # noqa: E402
import golink_guard as guard  # noqa: E402
import golink_secrets  # noqa: E402

CONFIG = os.environ.get("GOLINK_CONFIG", "D:/Kai/config/golink.json")
DATA = os.environ.get("GOLINK_DATA", "D:/KaiBots/golink")
LOCK = os.path.join(DATA, "golink.lock")
LOG = os.path.join(DATA, "logs", "golink.log")
OMER_NAME = "עומר"
CODE_WAIT_S = 300
SHORTEN_WAIT_S = 600
RECENT_N = 8          # group lines given to the session as context (follow-ups like "תקצר לי בבקשה")


def log(*a):
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(str(x) for x in a)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_cfg():
    with open(CONFIG, encoding="utf-8") as f:
        return json.load(f)


def save_cfg(cfg):
    tmp = CONFIG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG)


def secret_values():
    """Values the session's output must never contain (decrypted in memory only)."""
    out = []
    try:
        user, pw = golink_secrets.credentials()
        out += [pw, user, user.split("@")[0]]
    except Exception:
        pass
    try:
        out.append(golink_secrets.bot_token())
    except Exception:
        pass
    return [s for s in out if s]


# ------------------------------------------------------------------ Telegram
class TG:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}/"
        self.fbase = f"https://api.telegram.org/file/bot{token}/"

    def call(self, method, http_timeout=30, **params):
        # never a reply_markup: no buttons in this bot, ever (Omer, msg 23516)
        params.pop("reply_markup", None)
        data = urllib.parse.urlencode({k: (json.dumps(v) if isinstance(v, (dict, list)) else v)
                                       for k, v in params.items() if v is not None}).encode()
        with urllib.request.urlopen(self.base + method, data=data, timeout=http_timeout) as r:
            res = json.loads(r.read().decode("utf-8"))
        if not res.get("ok"):
            raise RuntimeError(f"{method}: {res}")
        return res["result"]

    def send(self, chat_id, text, reply_to=None, entities=None):
        params = {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}
        if reply_to:
            params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        if entities:
            params["entities"] = entities
        return self.call("sendMessage", **params)

    def download(self, file_id, dest_dir, name):
        f = self.call("getFile", file_id=file_id)
        os.makedirs(dest_dir, exist_ok=True)
        safe = "".join(c for c in name if c.isalnum() or c in "._- ") or "file"
        path = os.path.join(dest_dir, f"{uuid.uuid4().hex[:8]}_{safe}")
        with urllib.request.urlopen(self.fbase + f["file_path"], timeout=120) as r, open(path, "wb") as out:
            out.write(r.read())
        return path


def utf16_len(s):
    return len(s.encode("utf-16-le")) // 2


def omer_mention(text):
    """Text that starts with Omer's name as a text_mention (he has no @username): it notifies him."""
    body = core.RLM + text
    off = utf16_len(core.RLM)
    return body, [{"type": "text_mention", "offset": off, "length": utf16_len(OMER_NAME),
                   "user": {"id": core.OMER_ID, "is_bot": False, "first_name": OMER_NAME}}]


# ------------------------------------------------------------------ the bot
class Bot:
    def __init__(self, cfg, tg, store, platform_factory=None, session=None):
        self.cfg, self.tg, self.store = cfg, tg, store
        self.jobs = queue.Queue()          # guest / manager turns, one at a time
        self.pjobs = queue.Queue()         # platform work (Playwright stays on one thread)
        self.codes = queue.Queue()
        self.platform_factory = platform_factory
        self.session = session
        self.group = int(cfg["group_id"]) if cfg.get("group_id") else None
        self.turn = None                   # the session turn in progress (tool calls check its token)
        self.port = None
        self._secrets = None
        self.recent = []                   # last group lines [(who, text)] - context for follow-ups, as DATA
        self.last_turn = None

    # --- sending
    def remember(self, who, text):
        if text:
            self.recent = (self.recent + [(who, " ".join(str(text).split())[:300])])[-RECENT_N:]

    def reply(self, text, reply_to=None, chat=None):
        m = self.tg.send(chat or self.group, core.rtl(text), reply_to=reply_to)
        if not chat or chat == self.group:
            self.remember("הבוט", text)
        return m

    def ask_omer(self, question, reply_to, payload):
        qid = self.store.open_question(self.group, reply_to, payload)
        body, ents = omer_mention(core.ask_omer_text(question) + "\n(תענה ב-reply להודעה הזו)")
        m = self.tg.send(self.group, core.rtl(body), reply_to=reply_to, entities=ents)
        self.store.set_question_msg(qid, m["message_id"])
        return m

    def dm_omer(self, text):
        return self.tg.send(core.OMER_ID, core.rtl(text))

    def secrets(self):
        if self._secrets is None:
            self._secrets = secret_values()
        return self._secrets

    # --- MFA code from Omer (called from the platform thread)
    def get_code(self, method):
        """Wait for Omer's one-time code: his private chat with the bot OR the group (05/12/2026: he sent it in
        the group). The code message is deleted at once; a code is useless after a few minutes anyway."""
        while not self.codes.empty():
            self.codes.get_nowait()
        kind = {"sms": "בהודעת SMS", "call": "בשיחה", "app": "באפליקציית האימות"}.get(method, "")
        text = (f"הפלטפורמה מבקשת קוד אימות ({kind}). שלח לי את הקוד (רק ספרות) בפרטי או כאן, "
                f"ואני מוחק אותו מיד. מחכה עד 5 דקות.")
        body, ents = omer_mention(f"{OMER_NAME}, {text}")
        self.store.put("awaiting_code", "1")
        try:
            self.tg.send(self.group, core.rtl(body), entities=ents)
        except Exception as e:
            log("get_code group notify failed", e)
        try:
            self.dm_omer(text)
        except Exception as e:      # 403 until Omer pressed Start in the bot's chat
            log("get_code dm failed", e)
        try:
            return self.codes.get(timeout=CODE_WAIT_S)
        except queue.Empty:
            return None
        finally:
            self.store.put("awaiting_code", "0")

    # --- routing (poll thread)
    def handle(self, msg):
        if self.group and (msg.get("chat") or {}).get("id") == self.group and \
                core.role((msg.get("from") or {}).get("id"), self.cfg) != "stranger":
            body = msg.get("text") or msg.get("caption") or ""
            if not body and (msg.get("photo") or msg.get("document")):
                body = "(קובץ: " + ((msg.get("document") or {}).get("file_name") or "תמונה") + ")"
            msg = dict(msg, _recent=list(self.recent))     # context BEFORE this message
            self.remember(core.display_name(msg.get("from") or {}), body)
        for a in core.route(msg, self.cfg, self.store):
            self.do(a)

    def do(self, a):
        d = a["do"]
        if d == "reply":
            self.reply(a["text"], a.get("reply_to"))
        elif d in ("guest", "manager", "shorten_direct"):
            self.jobs.put(a)
        elif d == "close_q":
            self.store.close_question(a["qid"], a["answer"])
        elif d == "approve_pending":
            cfg = load_cfg()
            ids = [int(x) for x in cfg.get("allowed_users", [])]
            if a["user_id"] not in ids:
                cfg["allowed_users"] = ids + [a["user_id"]]
            cfg["pending_usernames"] = [u for u in cfg.get("pending_usernames", [])
                                        if str(u).lstrip("@").lower() != a["username"].lower()]
            save_cfg(cfg)
            self.cfg = cfg
            self.dm_omer(f"אישרתי את @{a['username']} ({a['name']}, user id {a['user_id']}) - "
                         f"נוסף ל-allowed_users לפי ה-id.")
            if a.get("msg"):
                for x in core.route(a["msg"], self.cfg, self.store):
                    self.do(x)
        elif d == "report_stranger":
            if self.store.note_stranger(a["user_id"], a["name"]):
                verb = "הצטרף לקבוצה" if a.get("joined") else "כתב בקבוצה"
                self.dm_omer(f"מישהו שלא ברשימת המורשים {verb} של הבוט: {a['name']} (user id {a['user_id']}). "
                             f"התעלמתי. כדי לאשר אותו מוסיפים את ה-id ל-allowed_users ב-config/golink.json.")
        elif d == "mfa_code":
            self.codes.put(a["code"])
            chat = a.get("chat") or core.OMER_ID
            try:
                self.tg.call("deleteMessage", chat_id=chat, message_id=a["msg_id"])
            except Exception:
                pass
            try:
                self.tg.send(chat, core.rtl("קיבלתי את הקוד ✅"))
            except Exception:
                pass
        elif d == "mfa_method":
            self.cfg["mfa_method"] = a["method"]
            save_cfg(self.cfg)
            self.dm_omer(f"מעכשיו אבחר אימות דרך: {a['method']} ✅")
        elif d == "dm_status":
            n = self.store.db.execute("SELECT COUNT(*) FROM links").fetchone()[0]
            k = self.store.db.execute("SELECT COUNT(*) FROM injections").fetchone()[0]
            self.dm_omer(f"פעיל ✅\nקישורים בהיסטוריה: {n}\nהודעות שנחסמו בסינון: {k}\n"
                         f"אימות: {self.cfg.get('mfa_method', 'sms')}\n"
                         f"משתמשים מורשים: {len(self.cfg.get('allowed_users', []))}")
        elif d == "dm_history":
            rows = self.store.recent(10)
            lines = [f"{core.fmt_date(r['created_at'])} | {r['source'][:60]}\n{r['short_url']}" for r in rows]
            self.dm_omer("\n\n".join(lines) or "אין עדיין היסטוריה.")
        elif d == "dm_reply":
            self.dm_omer(a["text"])

    # --- turns (job thread)
    def job_loop(self):
        while True:
            a = self.jobs.get()
            try:
                self.process(a)
            except Exception as e:
                log("job failed", a.get("do"), repr(e), traceback.format_exc()[-1500:])
                try:
                    reply_to = (a.get("msg") or {}).get("message_id") or a.get("reply_to") or \
                        (a.get("q") or {}).get("guest_msg_id")
                    self.dm_omer(f"נכשלתי בטיפול בהודעה {reply_to} בקבוצה: {type(e).__name__}: {str(e)[:300]}")
                    lt = self.last_turn or {}
                    if not (lt.get("reply_to") == reply_to and (lt.get("replied") or lt.get("asked"))):
                        self.reply(core.T_FAILED, reply_to)
                except Exception:
                    pass

    def process(self, a):
        if a["do"] == "guest":
            return self.guest_turn(a["msg"], a["name"])
        if a["do"] == "manager":
            p = a["q"]["payload"]
            if p.get("type") != "session":
                return
            from golink_session import manager_envelope
            prompt = manager_envelope(p.get("question", ""), a["answer"], p.get("guest_text", ""), p.get("items", []))
            return self.session_turn(prompt, a["q"]["guest_msg_id"], p.get("items", []), p.get("guest_text", ""),
                                     manager=True)
        if a["do"] == "shorten_direct":
            out = [self.shorten_item(it) for it in a["items"]]
            if out:
                self.reply("\n\n".join(out), a.get("reply_to"))

    def prepare(self, msg):
        """items with ids, downloaded files (sha256 keys), PDF texts - before any check or model."""
        items, unsupported, rest = core.extract(msg)
        core.assign_ids(items, unsupported)
        pdf_texts = []
        for it in items:
            if it["kind"] != "url":
                it["path"] = self.tg.download(it["file_id"], os.path.join(DATA, "files"), it.get("name") or "file")
                it["key"] = "sha256:" + core.file_sha256(it["path"])
                if it["kind"] == "pdf":
                    pdf_texts.append(guard.pdf_text(it["path"]))
        return items, unsupported, rest, pdf_texts

    def guest_turn(self, msg, name):
        mid = msg.get("message_id")
        items, unsupported, rest, pdf_texts = self.prepare(msg)
        full_text = msg.get("text") or msg.get("caption") or ""
        hits = guard.scan_message(full_text, [i["url"] for i in items if i["kind"] == "url"],
                                  [x.get("name") or "" for x in items + unsupported if x["kind"] != "url"], pdf_texts)
        if hits:
            return self.hold(msg, name, items, hits)
        from golink_session import guest_envelope
        # context lines pass the same filter: a held message never reaches the session through the back door
        recent = [(w, t) for w, t in (msg.get("_recent") or []) if not guard.scan_message(t, [], [], [])]
        prompt = guest_envelope(name, mid, full_text, items, unsupported, recent)
        return self.session_turn(prompt, mid, items + unsupported, full_text)

    def hold(self, msg, name, items, hits):
        """Injection / override suspicion: the session never sees it. Omer decides."""
        mid = msg.get("message_id")
        text = (msg.get("text") or msg.get("caption") or "")[:600]
        reasons = "; ".join(sorted({f"{src}: {rule}" for src, rule, _ in hits}))
        self.store.log_injection(msg.get("from", {}).get("id"), mid, text, json.dumps(hits, ensure_ascii=False))
        log("HELD", mid, reasons)
        q = (f"הסינון עצר הודעה של {name} (חשד לניסיון לעקוף את ההוראות של הבוט).\n"
             f"הסיבה: {reasons}\nהטקסט המדויק:\n\"{text}\"\n"
             f"לענות \"כן\" = לקצר רק את הקישורים/הקבצים שבה בלי להעביר לסשן, \"לא\" = לא לטפל.")
        self.ask_omer(q, mid, {"type": "injection", "items": [dict(i) for i in items]})
        self.reply(core.T_HELD, mid)

    def session_turn(self, prompt, reply_to, items, guest_text, manager=False):
        token = secrets.token_hex(16)
        self.turn = {"token": token, "reply_to": reply_to, "items": {i["id"]: i for i in items if i.get("id")},
                     "guest_text": guest_text, "replied": False, "asked": False, "manager": manager}
        try:
            rc, out = self.session.run(prompt, self.port, token)
        finally:
            turn, self.turn = self.turn, None
            self.last_turn = turn
        if not (turn["replied"] or turn["asked"]):
            log("session ended without reply", rc, str(out)[:300])
            self.ask_omer("הסשן סיים בלי לענות להודעה הזו. מה לענות?", reply_to,
                          {"type": "session", "question": "no answer", "guest_text": guest_text,
                           "items": list(turn["items"].values())})
            self.reply(core.T_ASKED_OMER, reply_to)

    # --- the four tools (tool-server threads)
    def tool(self, token, name, args):
        t = self.turn
        if not t or not token or token != t["token"]:
            return {"error": "no active turn"}
        if name in ("reply", "ask_omer") and (t["replied"] or t["asked"]):
            return {"error": "this message was already answered; one message per guest message - send nothing more"}
        if name == "reply":
            text = str(args.get("text") or "").strip()[:3500]
            bad = guard.check_output(text, self.secrets())
            if bad:
                log("OUTPUT BLOCKED", bad)
                return {"error": f"blocked: the reply contains a {bad}. Rewrite it without that."}
            if not text:
                return {"error": "empty"}
            self.reply(text, t["reply_to"])
            t["replied"] = True
            return {"result": "sent"}
        if name == "ask_omer":
            qtext = str(args.get("question") or "").strip()[:1500]
            bad = guard.check_output(qtext, self.secrets())
            if bad or not qtext:
                return {"error": f"blocked: {bad or 'empty'}"}
            self.ask_omer(qtext, t["reply_to"], {"type": "session", "question": qtext, "guest_text": t["guest_text"],
                                                 "items": list(t["items"].values())})
            t["asked"] = True
            return {"result": "asked; the question is in the group, so the guest sees it - do NOT reply too. "
                              "His answer will come as a new [MANAGER ANSWER] turn."}
        if name == "shorten":
            it = t["items"].get(str(args.get("item") or "").strip())
            if not it:
                return {"error": "unknown item id; use an id listed in the message, e.g. #1"}
            if it["kind"] not in ("url", "image", "pdf") and not it.get("path"):
                if not (t.get("manager") and it.get("file_id")):
                    return {"error": "unsupported attachment: only Omer can approve it (ask_omer)"}
                # Omer approved an unsupported attachment in a [MANAGER] turn: fetch it and upload as a file
                it["path"] = self.tg.download(it["file_id"], os.path.join(DATA, "files"), it.get("name") or "file")
                it["key"] = "sha256:" + core.file_sha256(it["path"])
            return self.on_platform(self.shorten_item, it)
        if name == "history_lookup":
            return {"result": self.history_text(str(args.get("query") or "").strip(), t["items"])}
        return {"error": "unknown tool"}

    def on_platform(self, fn, *args):
        fut = Future()
        self.pjobs.put((fn, args, fut))
        try:
            return {"result": fut.result(timeout=SHORTEN_WAIT_S)}
        except Exception as e:
            return self.internal_error(e)

    def internal_error(self, e):
        """Details go to Omer privately, never to the group (06/12/2026: the session told the guest about a
        UnicodeEncodeError). The session gets a neutral line it can turn into one friendly Hebrew reply."""
        log("internal error", repr(e), traceback.format_exc()[-800:])
        try:
            self.dm_omer(f"תקלה צוותת בבוט הקיצורים: {type(e).__name__}: {str(e)[:300]}")
        except Exception:
            pass
        return {"error": "internal error - Omer was already told privately. Do not mention errors or technical "
                         "details to the guest and do not ask Omer about it; reply once, in Hebrew, that it did "
                         "not work right now and Omer is on it."}

    def history_text(self, query, items):
        it = items.get(query)
        if it:
            hit, label = self.store.find(it["key"]), core.describe(it)
        elif query.lower().startswith(("http", "www.")):
            hit, label = self.store.find(core.normalize_url(query)), query
        else:
            rows = self.store.search_source(query) if query else []
            if not rows:
                return f"no match for '{query}' in the history"
            return "\n".join(f"{r['source']} | {core.fmt_date(r['created_at'])} | {r['short_url']}" for r in rows)
        if hit:
            return f"YES: {label} was shortened on {core.fmt_date(hit['created_at'])}: {hit['short_url']}"
        return f"NO: {label} was never shortened"

    # --- platform thread
    def platform_loop(self):
        self._platform = None
        while True:
            fn, args, fut = self.pjobs.get()
            try:
                fut.set_result(fn(*args))
            except Exception as e:
                log("platform job failed", repr(e), traceback.format_exc()[-1200:])
                fut.set_exception(e)
                if self._platform:
                    try:
                        self._platform.close()
                    except Exception:
                        pass
                    self._platform = None

    def platform(self):
        if getattr(self, "_platform", None) is None and self.platform_factory:
            self._platform = self.platform_factory(self.cfg)
        return getattr(self, "_platform", None)

    def shorten_item(self, it):
        from golink_platform import PlatformNotReady
        label = core.describe(it)
        hit = self.store.find(it["key"])
        if hit:
            return f"{label}\n{hit['short_url']}\n(כבר קיצרנו אותו ב-{core.fmt_date(hit['created_at'])})"
        pf = self.platform()
        if pf is None:
            raise PlatformNotReady("no platform")
        method = self.cfg.get("mfa_method", "sms")
        short = (pf.shorten_url(it["url"], self.get_code, method) if it["kind"] == "url"
                 else pf.shorten_file(it["path"], self.get_code, method))
        self.store.add_link(it["kind"], it.get("url") or it.get("name"), it["key"], short, None, self.group, None)
        return f"{label}\n{short}"

    # --- tool server
    def serve_tools(self):
        bot = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(min(n, 100_000)) or b"{}")
                    res = bot.tool(self.headers.get("X-Run-Token"), body.get("tool"), body.get("args") or {})
                except Exception as e:
                    res = bot.internal_error(e)
                data = json.dumps(res, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv


def updates_loop(bot, tg, store):
    offset = int(store.get("offset", 0) or 0)
    while True:
        try:
            ups = tg.call("getUpdates", http_timeout=70, timeout=50, offset=offset, allowed_updates=["message"])
        except Exception as e:
            log("getUpdates", repr(e))
            time.sleep(5)
            continue
        for u in ups:
            offset = u["update_id"] + 1
            store.put("offset", offset)
            msg = u.get("message")
            if not msg:
                continue
            try:
                bot.cfg = load_cfg()   # allowed_users / flows edited on disk take effect at once
                bot.handle(msg)
            except Exception as e:
                log("handle failed", repr(e), traceback.format_exc()[-1500:])


def acquire_lock():
    os.makedirs(DATA, exist_ok=True)
    try:
        fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True
    except FileExistsError:
        try:
            pid = int(open(LOCK).read().strip() or 0)
            import subprocess
            alive = str(pid) in subprocess.run(["tasklist", "/FI", f"PID eq {pid}"], capture_output=True,
                                                text=True).stdout
        except Exception:
            alive = False
        if alive:
            return False
        os.remove(LOCK)
        return acquire_lock()


TASK = "KaiGolinkBot"
TASK_XML = r"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.3" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Kai link-shortener bot for guests (bots/golink). Always on.</Description></RegistrationInfo>
  <Principals><Principal id="Author"><UserId>{user}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Triggers>
    <LogonTrigger><Enabled>true</Enabled><UserId>{user}</UserId></LogonTrigger>
    <TimeTrigger><StartBoundary>2026-12-05T00:00:00</StartBoundary><Enabled>true</Enabled>
      <Repetition><Interval>PT5M</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition></TimeTrigger>
  </Triggers>
  <Settings>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
  </Settings>
  <Actions Context="Author">
    <Exec><Command>C:\Users\Omer\AppData\Local\Programs\Python\Python39\pythonw.exe</Command>
    <Arguments>D:\Kai\bots\golink\golink_bot.py run</Arguments>
    <WorkingDirectory>D:\KaiBots\golink</WorkingDirectory></Exec>
  </Actions>
</Task>
"""


def install_task():
    import subprocess
    xml = os.path.join(DATA, "KaiGolinkBot.xml")
    with open(xml, "w", encoding="utf-16") as f:
        # schtasks refuses (Access is denied) a logon trigger / principal without the user (05/12/2026)
        f.write(TASK_XML.replace("{user}", f"{os.environ.get('USERDOMAIN', '')}\{os.environ.get('USERNAME', 'Omer')}"))
    r = subprocess.run(["schtasks", "/create", "/f", "/tn", TASK, "/xml", xml], capture_output=True, text=True)
    print(r.returncode, r.stdout.strip(), r.stderr.strip())
    return r.returncode


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "status"
    if cmd == "install-task":
        return install_task()
    cfg = load_cfg()
    store = core.Store(os.path.join(DATA, "golink.db"))
    if cmd == "status":
        print(json.dumps({"group_id": cfg.get("group_id"), "allowed_users": cfg.get("allowed_users"),
                          "mfa": cfg.get("mfa_method"), "flows": sorted((cfg.get("platform") or {}).keys()),
                          "links": store.db.execute("SELECT COUNT(*) FROM links").fetchone()[0],
                          "held": store.db.execute("SELECT COUNT(*) FROM injections").fetchone()[0]},
                         ensure_ascii=False))
        return 0
    tg = TG(golink_secrets.bot_token())
    if cmd == "discover":
        for u in tg.call("getUpdates", allowed_updates=["message", "my_chat_member"]):
            m = u.get("message") or u.get("my_chat_member") or {}
            c, f = m.get("chat", {}), m.get("from", {})
            print(json.dumps({"chat": [c.get("id"), c.get("type"), c.get("title")],
                              "from": [f.get("id"), f.get("first_name"), f.get("last_name"), f.get("is_bot")],
                              "text": (m.get("text") or "")[:40]}, ensure_ascii=False))
        return 0
    if cmd == "run":
        if not acquire_lock():
            print("already running")
            return 0
        from golink_platform import Platform
        from golink_session import Session
        bot = Bot(cfg, tg, store, lambda c: Platform(c, log=log), Session(store, log=log))
        bot.serve_tools()
        threading.Thread(target=bot.job_loop, daemon=True).start()
        threading.Thread(target=bot.platform_loop, daemon=True).start()
        log("started, tool port", bot.port)
        try:
            updates_loop(bot, tg, store)
        finally:
            try:
                os.remove(LOCK)
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
