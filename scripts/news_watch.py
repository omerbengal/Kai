"""Real-time press-release alerts: a one-week WATCH-ONLY trial (trading bot, Omer topic 117, button
news_alert_build_yes on msg 9392, 04/12/2026).

Why: FGL 04/12/2026 published a GlobeNewswire release at 22:30 Israel and jumped in the same minute; the penny-watch
alert (price based) came only at 22:42. This job reads the press-release wires directly and posts within ~30 s.

Sources (checked 04/12/2026 from this PC, with a plain descriptive User-Agent; nothing here evades a block):
  PR Newswire   RSS news-releases-list.rss (newest 20), polled every POLL_S (15 s). Ticker from "(NASDAQ: X)" etc.
  Business Wire RSS: the all-news "home" feed is DEACTIVATED by Business Wire; only the Earnings feed is polled
                directly (15 s). The rest of Business Wire comes through finviz (below).
  finviz        the "stocks news" page (finviz.com/news.ashx?v=3, via scripts/finviz.py and its 2 s politeness gap),
                polled every FINVIZ_S (30 s). Used ONLY for press-release sources: GlobeNewswire, ACCESSWIRE /
                ACCESS Newswire, Newsfile, Business Wire, PR Newswire. finviz tags each story with its ticker.
                GlobeNewswire's and Accesswire's own feeds answer HTTP 403 / 404 to automated readers, so for them
                finviz is the only path: slower (finviz lists a release some time after it is out; the alert shows
                both times, kai.db keeps the lag per source).
Filter: a US ticker (Nasdaq / NYSE / NYSE American; OTC / TSX / CSE dropped), then the finviz quote page: exchange
  NASD / NYSE / AMEX, price $1-$50 (penny_watch universe), market cap <= MAX_CAP ($2B; "big caps" dropped), not an
  ETF, and (since 11/12/2026) already up >= MIN_PCT (10%) vs yesterday's close at news time. Price = finviz live last (premarket included), % vs yesterday's close, volume vs normal (finviz Rel Volume,
  regular hours only).
Alert (topic 117, scripts/topic_send.py, trading token): "🎯 שורה תחתונה", the headline as one everyday-Hebrew sentence
  (Groq, penny_watch.he_gist; English if that fails), publish time + source, price / % / volume, the link, and
  "watch alert, not a buy signal". Never a buy signal, no entry, no size.
Once: every release has one row in kai.db news_watch_seen (key = source + id); an alert row (news_watch_alerts) is
  written BEFORE the send, so a failed send is never repeated. Same symbol again within SAME_SYM_MIN minutes = skipped
  (the same release on two wires / finviz). On the first tick of a day (and after any gap > 10 min) everything
  already listed is marked seen without alerts (no backlog burst), except items published in the last 3 minutes.
Hours: weekdays 11:00-23:00 Israel time. Task KaiNewsWatch fires every minute; each run ticks every 15 s for ~55 s
  and exits; a file lock (msvcrt) means two runs never overlap. After END_DATE the task deletes itself.

Usage
  --run                 the scheduled entry point (never by hand while the task exists: it sends)
  --dry-run [--since M] one pass now, no Telegram, no DB writes: prints the alerts for releases of the last M
                        minutes (default 60), every candidate with the reason it was dropped
  --status              task state + the last alerts + lag per source
  --install-task / --remove-task (alias --stop)
"""
import argparse
import email.utils
import html as htmlmod
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import local_tz  # noqa: E402

NY = ZoneInfo("America/New_York")
IL = ZoneInfo("Asia/Jerusalem")
RLM = "\u200f"
LRM = "\u200e"
DB_PATH = "D:/Kai/kai.db"
TMP = "D:/Kai/tmp"
LOCK_PATH = f"{TMP}/news_watch.lock"
STATE_PATH = f"{TMP}/news_watch_state.json"
TASK_NAME = "KaiNewsWatch"
END_DATE = "2026-12-24"          # last day of the trial (Israel date); 2nd trial from 11/12 (narrow, MIN_PCT)
HOURS = ("11:00", "23:00")       # Israel time, weekdays
POLL_S, FINVIZ_S, RUN_S = 15, 30, 55
MIN_PX, MAX_PX, MAX_CAP = 1.0, 50.0, 2e9
MIN_PCT = 0.10                   # 11/12/2026 (Omer button news_back_move10): alert only if already up >= 10% vs
                                 # yesterday's close at news time (07-10/12: 123/day -> ~10/day, 20 of 25 movers kept)
MAX_AGE_MIN = 30                 # a release first seen later than this after publishing is not alerted
SAME_SYM_MIN = 20
UA = "KaiNewsWatch/1.0 (personal press-release reader; python-requests)"
PRN_URL = "https://www.prnewswire.com/rss/news-releases-list.rss"
BW_URLS = ["https://feed.businesswire.com/rss/home/?rss=G1QFDERJXkJeEF9YXA=="]   # Earnings; "home" is deactivated
FV_PATH = "/news.ashx?v=3"
FV_PR_SOURCES = {"globenewswire": "GlobeNewswire", "accesswire": "ACCESSWIRE", "access newswire": "ACCESSWIRE",
                 "newsfile": "Newsfile", "business wire": "Business Wire", "pr newswire": "PR Newswire"}
US_EXCH = re.compile(r"(?:NASDAQ|Nasdaq|NasdaqGM|NasdaqGS|NasdaqCM|NYSE American|NYSE MKT|NYSE AMERICAN|NYSE)"
                     r"(?:\s*(?:Capital Market|Global Select Market|Global Market|CM|GM|GS))?\s*:\s*\"?([A-Z]{1,5})\b")
OTHER_EXCH = re.compile(r"\b(?:OTC\w*|OTC Pink|TSX\w*|CSE|NYSE Arca|ASX|LSE|AIM|TASE|Euronext)\s*:\s*\"?([A-Z.]{1,8})\b")
COLLECT = None                   # dry run: list instead of Telegram
DRY = False


def log(msg):
    line = f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S}Z {msg}"
    try:
        os.makedirs(TMP, exist_ok=True)
        with open(f"{TMP}/news_watch.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    if sys.stdout is not None:
        try:
            print(line, flush=True)
        except Exception:
            pass


def db():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS news_watch_seen (
        key TEXT PRIMARY KEY, source TEXT, symbol TEXT, title TEXT, url TEXT, pub_utc TEXT, seen_utc TEXT,
        status TEXT, reason TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS news_watch_alerts (
        id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE, symbol TEXT, source TEXT, via TEXT, title TEXT,
        he TEXT, url TEXT, pub_utc TEXT, seen_utc TEXT, sent_utc TEXT, price REAL, prev_close REAL, pct REAL,
        rel_vol REAL, exchange TEXT, msg_id INTEGER)""")
    return conn


# ---------------------------------------------------------------- sources
def _get(url, timeout=10):
    import requests
    r = requests.get(url, headers={"User-Agent": UA}, timeout=timeout)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code} {url[:60]}")
    return r.text


def _tag(block, name):
    m = re.search(r"<%s[^>]*>(.*?)</%s>" % (name, name), block, re.S)
    if not m:
        return ""
    t = m.group(1).strip()
    t = re.sub(r"^<!\[CDATA\[(.*)\]\]>$", r"\1", t, flags=re.S)
    t = re.sub(r"<[^>]+>", " ", t)
    return " ".join(htmlmod.unescape(t).split())


def ticker_of(text):
    """(symbol, None) for the first Nasdaq / NYSE / NYSE American ticker in a release, else (None, reason)."""
    m = US_EXCH.search(text or "")
    if m:
        return m.group(1), None
    if OTHER_EXCH.search(text or ""):
        return None, "not a US exchange (OTC / foreign)"
    return None, "no ticker"


def rss_items(url, source):
    out = []
    for b in re.findall(r"<item>(.*?)</item>", _get(url), re.S):
        title, desc, link = _tag(b, "title"), _tag(b, "description"), _tag(b, "link")
        guid = _tag(b, "guid") or link
        try:
            pub = email.utils.parsedate_to_datetime(_tag(b, "pubDate").replace(" UT", " +0000")).astimezone(timezone.utc)
        except Exception:
            pub = None
        sym, why = ticker_of(title + " " + desc)
        out.append(dict(key=f"{source}:{guid}", source=source, via=source, title=title, url=link, pub=pub,
                        symbol=sym, drop=why, page=source == "PR Newswire" and why == "no ticker"))
    return out


def page_ticker(it):
    """PR Newswire's RSS text is cut after ~300 chars, often before "(Nasdaq: X)": read the release page itself
    (one GET, only for a new item with no ticker) and look in the 1,500 chars after the "/PRNewswire/" dateline."""
    try:
        t = re.sub(r"<[^>]+>", " ", _get(it["url"]))
        t = " ".join(htmlmod.unescape(t).split())
        i = t.find("/PRNewswire/")
        if i < 0:
            return
        it["symbol"], it["drop"] = ticker_of(t[i:i + 1500])
    except Exception as e:
        log(f"page ticker failed {it['url'][:80]}: {e}")


def _fv_age(txt, now):
    """finviz time cell ('4 min', '2 hours', '03:15PM', 'Dec-04 03:15PM') -> UTC datetime (approx), or None."""
    txt = txt.strip()
    m = re.match(r"(\d+)\s*(sec|min|hour)", txt)
    if m:
        n, u = int(m.group(1)), m.group(2)
        return now - timedelta(seconds=n if u == "sec" else n * 60 if u == "min" else n * 3600)
    if txt.lower() in ("now", "just now"):
        return now
    m = re.search(r"(\d{1,2}):(\d{2})(AM|PM)", txt)
    if m:
        h = int(m.group(1)) % 12 + (12 if m.group(3) == "PM" else 0)
        d = now.astimezone(NY)
        t = d.replace(hour=h, minute=int(m.group(2)), second=0, microsecond=0)
        md = re.match(r"([A-Za-z]{3})-(\d{2})", txt)
        if md:
            try:
                t = t.replace(month=datetime.strptime(md.group(1), "%b").month, day=int(md.group(2)))
            except ValueError:
                pass
        return t.astimezone(timezone.utc)
    return None


def finviz_items(now):
    import finviz
    s = finviz._soup(finviz.fetch(FV_PATH, fresh=True))
    out = []
    for tr in s.select("tr.news_table-row"):
        a = tr.select_one("a.nn-tab-link")
        spans = tr.select("span.news_date-cell")
        if not a or not spans:
            continue
        src = FV_PR_SOURCES.get(spans[-1].get_text(strip=True).lower())
        if not src:
            continue
        tick = tr.select_one("a.stock-news-label[data-boxover-ticker]")
        href = a.get("href", "")
        url = href if href.startswith("http") else finviz.BASE + href
        cell = tr.select_one("td.news_date-cell")
        title = " ".join(a.get_text(" ", strip=True).split())
        it = dict(key=f"{src}:{url}", source=src, via="finviz", title=title, url=url,
                  pub=_fv_age(cell.get_text(strip=True) if cell else "", now), symbol=None, drop="no ticker")
        if tick:
            it["symbol"], it["drop"] = tick["data-boxover-ticker"], None
            if "Exchange Traded Fund" in (tick.get("data-boxover-industry") or ""):
                it["drop"] = "ETF"
        out.append(it)
    return out


# ---------------------------------------------------------------- quote + filter
ROUTINE_RE = re.compile(
    r"class action|shareholders? who (lost|suffered)|investors? who lost|investor alert|shareholder alert|lawsuit|"
    r"law firm|securities fraud|investigation (of|on behalf)|deadline|rosen law|pomerantz|levi & korsinsky|bragar|"
    r"to (webcast|host|present|participate|report|announce|release)|conference call|earnings call|webcast|"
    r"investor (conference|day)|fireside chat|annual (general )?meeting|^retransmission|"
    # law-firm / lawsuit ads (08/12/2026, Omer msg 10616: "Sued for Securities Law Violations - Contact the DJS Law
    # Group", "Kaplan Fox Encourages ... Investors with Significant Losses to Contact the Firm")
    r"sued|securities (law|laws|litigation|claims?)|law (group|offices?)|llp|discuss your rights|"
    r"contact the firm|(investors?|shareholders?) (with|who have|that) (significant )?loss|lead plaintiff|"
    r"class period|breach of fiduciary|shareholder rights|investors? (are )?(encouraged|reminded)|"
    r"kaplan fox|faruqi|glancy|bernstein liebhard|robbins geller|hagens berman|schall law|gross law|"
    r"portnoy|bronstein|kessler topaz|rigrodsky|halper sadeh|ademi|monteverde|kirby mcinerney|block & leviton", re.I)


def routine(it):
    """routine / noise releases (law-firm ads, call schedules, conference appearances, unit / warrant symbols)."""
    if ROUTINE_RE.search(it["title"] or ""):
        return "routine release (call / conference / law-firm ad)"
    if it["symbol"] and len(it["symbol"]) == 5 and it["symbol"][-1] in "UWR":
        return "unit / warrant / right"
    return None


def _num(s):
    m = re.match(r"^\s*([0-9.]+)\s*([KMB]?)", s or "")
    if not m:
        return None
    return float(m.group(1)) * {"": 1, "K": 1e3, "M": 1e6, "B": 1e9}[m.group(2)]


def quote_of(sym, now):
    """price / prev close / % / rel volume / exchange / cap from the finviz quote page (fresh)."""
    import finviz
    html = finviz._quote_html(sym, fresh=True)
    q = finviz.quote(sym, html=html)
    snap = q["snapshot"]

    def g(k):
        m = re.search(r'"%s":([0-9.eE+-]+)' % k, html)
        return float(m.group(1)) if m else None
    last, lt, pc = g("lastClose"), g("lastTime"), g("prevClose")
    px = last if last and lt and abs(now.timestamp() - lt) < 3600 else _num(snap.get("Price"))
    pc = pc or _num(snap.get("Prev Close"))
    nyt = now.astimezone(NY).strftime("%H:%M")
    rel = _num(snap.get("Rel Volume")) if "09:30" <= nyt < "16:00" else None
    return dict(name=q.get("name") or sym, exchange=q.get("exchange"), industry=q.get("industry"), price=px,
                prev_close=pc, pct=(px / pc - 1) if px and pc else None, rel_vol=rel,
                cap=_num(snap.get("Market Cap")))


def why_not(q):
    if q["exchange"] not in ("NASD", "NYSE", "AMEX"):
        return f"exchange {q['exchange']}"
    if "Exchange Traded" in (q.get("industry") or ""):
        return "ETF"
    if not q["price"] or not (MIN_PX <= q["price"] <= MAX_PX):
        return f"price {q['price']}"
    if q["cap"] and q["cap"] > MAX_CAP:
        return f"big cap {q['cap'] / 1e9:.1f}B"
    if MIN_PCT is not None and (q["pct"] is None or q["pct"] < MIN_PCT):
        return f"move {q['pct'] * 100:+.1f}% < {MIN_PCT * 100:.0f}%" if q["pct"] is not None else "move unknown"
    return None


# ---------------------------------------------------------------- message
def fmt_px(x):
    return f"{x:.2f}" if x >= 1 else f"{x:.4f}".rstrip("0")


def hm(dt):
    return dt.astimezone(local_tz.home_tz()).strftime("%H:%M") if dt else "?"


def gist(title):
    try:
        import penny_watch
        return penny_watch.he_gist(title, 8.0)
    except Exception as e:
        log(f"gist failed: {e}")
        return None


def msg_alert(it, q, he, seen):
    sym = it["symbol"]
    pct = q["pct"]
    pct_txt = f"{LRM}{pct * 100:+.0f}%" if pct is not None else ""
    move = f" (המניה {pct_txt} מאתמול)" if pct_txt else ""
    lines = [f"🎯 שורה תחתונה: חדשה טרייה על {sym}{move}. כדאי להסתכל בגרף עכשיו",
             f"📰 {he or LRM + it['title']}"]
    late = it["pub"] and (seen - it["pub"]).total_seconds() > 120
    when = f"🕒 פורסם {hm(it['pub'])} ({it['source']})"
    if late:
        when += f", ראיתי אותה רק ב-{hm(seen)}"
    lines.append(when)
    px = f"💵 מחיר {fmt_px(q['price'])}"
    if q["prev_close"]:
        px += f" (אתמול {fmt_px(q['prev_close'])})"
    if q["rel_vol"]:
        px += f" · מחזור היום פי {q['rel_vol']:.1f} מיום רגיל"
    lines.append(px)
    lines.append(f"🔗 {it['url']} ")
    lines.append("התראת מעקב, לא איתות קנייה 👀")
    return "\n".join(RLM + ln for ln in lines)


def send(text, kind):
    if COLLECT is not None:
        COLLECT.append((kind, text))
        return None
    import topic_send
    for _ in range(2):
        mid, where = topic_send.send("trading", text)
        if mid:
            log(f"SENT {kind} id={mid} ({where})")
            return mid
    log(f"TELEGRAM SEND FAILED ({kind})")
    return None


# ---------------------------------------------------------------- loop
def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f)
    os.replace(tmp, STATE_PATH)


def collect(now, with_finviz):
    items, errs = [], []
    for name, fn in [("PR Newswire", lambda: rss_items(PRN_URL, "PR Newswire"))] + \
                    [("Business Wire", (lambda u: lambda: rss_items(u, "Business Wire"))(u)) for u in BW_URLS] + \
                    ([("finviz", lambda: finviz_items(now))] if with_finviz else []):
        try:
            items.extend(fn())
        except Exception as e:
            errs.append(f"{name}: {e}")
    for e in errs:
        log("source failed: " + e)
    return items


def recent_same_symbol(conn, sym, now):
    since = (now - timedelta(minutes=SAME_SYM_MIN)).isoformat()
    return conn.execute("SELECT 1 FROM news_watch_alerts WHERE symbol=? AND seen_utc>=?", (sym, since)).fetchone()


def handle(conn, items, now, seed=False, since_min=None):
    """new items -> filter -> alert. seed: mark old ones seen silently. since_min (dry run): treat items of the last
    since_min minutes as new (no DB)."""
    fired = 0
    for it in items:
        if since_min is None:
            if conn.execute("SELECT 1 FROM news_watch_seen WHERE key=?", (it["key"],)).fetchone():
                continue
        elif not it["pub"] or (now - it["pub"]).total_seconds() > since_min * 60:
            continue
        age = (now - it["pub"]).total_seconds() / 60 if it["pub"] else None
        if it.get("page") and not (seed and (age is None or age > 3)):
            page_ticker(it)
        status, reason = "dropped", it["drop"] or routine(it)
        if not reason and seed and (age is None or age > 3):
            status, reason = "seeded", "already listed at start"
        elif not reason and since_min is None and age is not None and age > MAX_AGE_MIN:
            reason = f"seen {age:.0f} min after publishing"
        q = None
        if not reason:
            if since_min is None and recent_same_symbol(conn, it["symbol"], now):
                reason = "same symbol alerted in the last 20 min"
            else:
                try:
                    q = quote_of(it["symbol"], now)
                    reason = why_not(q)
                except Exception as e:
                    reason = f"quote failed: {e}"
        if since_min is not None:
            print(f"  {hm(it['pub'])} {it['source']:<13} via {it['via']:<13} {it['symbol'] or '-':<6} "
                  f"{'ALERT' if not reason else reason}: {it['title'][:70]}")
        if not reason:
            he = gist(it["title"])
            seen = now
            text = msg_alert(it, q, he, seen)
            if since_min is None:
                conn.execute("INSERT OR IGNORE INTO news_watch_seen VALUES (?,?,?,?,?,?,?,?,?)",
                             (it["key"], it["source"], it["symbol"], it["title"], it["url"],
                              it["pub"].isoformat() if it["pub"] else None, now.isoformat(), "alerted", None))
                conn.execute("INSERT OR IGNORE INTO news_watch_alerts (key, symbol, source, via, title, he, url, "
                             "pub_utc, seen_utc, price, prev_close, pct, rel_vol, exchange) "
                             "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                             (it["key"], it["symbol"], it["source"], it["via"], it["title"], he, it["url"],
                              it["pub"].isoformat() if it["pub"] else None, now.isoformat(), q["price"],
                              q["prev_close"], q["pct"], q["rel_vol"], q["exchange"]))
                conn.commit()
            mid = send(text, "news_alert")
            if since_min is None:
                conn.execute("UPDATE news_watch_alerts SET sent_utc=?, msg_id=? WHERE key=?",
                             (datetime.now(timezone.utc).isoformat(), mid, it["key"]))
                if mid:
                    conn.execute("INSERT INTO action_log (agent, action, details) VALUES ('news_watch', "
                                 "'news_alert', ?)", (f"{it['symbol']} {it['source']}: {it['title'][:200]}",))
                conn.commit()
            fired += 1
        elif since_min is None:
            conn.execute("INSERT OR IGNORE INTO news_watch_seen VALUES (?,?,?,?,?,?,?,?,?)",
                         (it["key"], it["source"], it["symbol"], it["title"], it["url"],
                          it["pub"].isoformat() if it["pub"] else None, now.isoformat(), status, reason))
            conn.commit()
    return fired


def in_hours(now):
    loc = now.astimezone(local_tz.home_tz())
    return loc.weekday() < 5 and HOURS[0] <= loc.strftime("%H:%M") < HOURS[1]


def run_live():
    import msvcrt
    os.makedirs(TMP, exist_ok=True)
    now = datetime.now(timezone.utc)
    if now.astimezone(IL).strftime("%Y-%m-%d") > END_DATE:
        log("trial over: removing the task")
        subprocess.run(["schtasks", "/delete", "/tn", TASK_NAME, "/f"], capture_output=True)
        return
    if not in_hours(now):
        return
    lf = open(LOCK_PATH, "a+")
    try:
        msvcrt.locking(lf.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        log("another run holds the lock: exit")
        return
    try:
        conn = db()
        st = load_state()
        t0 = time.time()
        while True:
            now = datetime.now(timezone.utc)
            if not in_hours(now):
                break
            last = st.get("last_tick")
            seed = not last or (now - datetime.fromisoformat(last)).total_seconds() > 600
            fv = seed or time.time() - st.get("fv_ts", 0) >= FINVIZ_S - 1
            items = collect(now, fv)
            if fv:
                st["fv_ts"] = time.time()
            n = handle(conn, items, now, seed=seed)
            st["last_tick"] = now.isoformat()
            save_state(st)
            if seed:
                log(f"seeded {len(items)} listed items")
            if n:
                log(f"tick: {n} alerts")
            nxt = t0 + POLL_S * (int((time.time() - t0) / POLL_S) + 1)
            if nxt - t0 > RUN_S:
                break
            time.sleep(max(0.0, nxt - time.time()))
    finally:
        try:
            msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        lf.close()


TASK_XML = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Kai news watch (trial until {end}): press-release alerts (PR Newswire, Business Wire, GlobeNewswire / Accesswire / Newsfile via finviz) on $1-$50 US stocks, watch only. Every minute on weekdays 11:00-23:00 local; each run ticks every 15 s for ~55 s.</Description></RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <Repetition><Interval>PT1M</Interval><Duration>PT12H</Duration><StopAtDurationEnd>false</StopAtDurationEnd></Repetition>
      <StartBoundary>{start}</StartBoundary><EndBoundary>{end}T23:59:00</EndBoundary><Enabled>true</Enabled>
      <ScheduleByWeek><DaysOfWeek><Monday /><Tuesday /><Wednesday /><Thursday /><Friday /></DaysOfWeek><WeeksInterval>1</WeeksInterval></ScheduleByWeek>
    </CalendarTrigger>
  </Triggers>
  <Principals><Principal id="Author"><UserId>{user}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>false</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled><Hidden>false</Hidden>
    <ExecutionTimeLimit>PT3M</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec><Command>{pythonw}</Command><Arguments>"{script}" --run</Arguments><WorkingDirectory>D:\\Kai</WorkingDirectory></Exec>
  </Actions>
</Task>
"""


def install_task():
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    user = os.environ.get("USERDOMAIN", "") + "\\" + os.environ.get("USERNAME", "")
    start = datetime.now().strftime("%Y-%m-%dT11:00:00")
    xml = TASK_XML.format(start=start, user=user, pythonw=pyw, end=END_DATE,
                          script=os.path.abspath(__file__).replace("/", "\\"))
    os.makedirs(TMP, exist_ok=True)
    xp = f"{TMP}/news_watch_task.xml"
    with open(xp, "w", encoding="utf-16") as f:
        f.write(xml)
    r = subprocess.run(["schtasks", "/create", "/tn", TASK_NAME, "/xml", xp.replace("/", "\\"), "/f"],
                       capture_output=True, timeout=60)
    print(f"schtasks rc={r.returncode} {r.stdout.decode('cp862', 'replace').strip()} "
          f"{r.stderr.decode('cp862', 'replace').strip()}")


def status():
    r = subprocess.run(["schtasks", "/query", "/tn", TASK_NAME], capture_output=True)
    print("task:", "installed" if r.returncode == 0 else "NOT installed", "| trial ends", END_DATE,
          "| state", load_state())
    conn = db()
    for x in conn.execute("SELECT symbol, source, via, pub_utc, seen_utc, sent_utc, price, pct, msg_id, title "
                          "FROM news_watch_alerts ORDER BY id DESC LIMIT 15"):
        print(dict(x))
    print("lag (first seen - published), minutes, per source / path:")
    for x in conn.execute("SELECT source, COUNT(*) n, AVG((julianday(seen_utc)-julianday(pub_utc))*1440) lag "
                          "FROM news_watch_seen WHERE pub_utc IS NOT NULL AND status!='seeded' GROUP BY source"):
        print(f"  {x['source']}: {x['n']} releases, avg {x['lag'] or 0:.1f} min")


def main():
    global COLLECT, DRY
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--since", type=int, default=60)
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--install-task", action="store_true")
    ap.add_argument("--remove-task", "--stop", action="store_true", dest="remove")
    a = ap.parse_args()
    if a.run:
        try:
            run_live()
        except Exception:
            log("run crashed: " + traceback.format_exc()[-1500:])
    elif a.dry_run:
        COLLECT, DRY = [], True
        now = datetime.now(timezone.utc)
        items = collect(now, True)
        print(f"{len(items)} items listed now")
        handle(None, items, now, since_min=a.since)
        for _, t in COLLECT:
            print("\n" + t.replace(RLM, ""))
        print(f"\n{len(COLLECT)} alerts would be sent")
    elif a.install_task:
        install_task()
    elif a.remove:
        subprocess.run(["schtasks", "/delete", "/tn", TASK_NAME, "/f"])
    elif a.status:
        status()
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
