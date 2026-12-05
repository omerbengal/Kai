"""finviz.py - read finviz.com (free site, no login): per-ticker news, quote basics, market news, screener.

Trading bot tool (Omer topic 117, 02/12/2026). Polite by design: a normal browser User-Agent, at least
2 seconds between requests (shared across processes via a small stamp file), a 10-minute disk cache, one
retry on 429 / 5xx with backoff. Never hammer it: one ticker = one request for news + quote together.

Usage (run with D:/Kai/.venv/Scripts/python.exe):
  finviz.py --news JEM [--days 3] [--date 2026-12-01] [--limit 20] [--text 2]
        headlines with time (New York + Israel), source, link. --date = only that NY day.
        --text N = also print the body of the first N stories hosted on finviz (press releases).
  finviz.py --quote JEM            name, sector / industry, price, change, float, short float, rel volume ...
                                   + finviz's "why is it moving" note when the page has one
  finviz.py --article URL          the body text of one finviz-hosted story (/news/<id>/<slug>)
  finviz.py --market-news [--limit 30]   finviz's general market news page (headlines + links)
  finviz.py --screener "sh_price_u5,ta_change_u20" [--limit 50]   tickers matching finviz screener filters
  --json   machine-readable output for any of the above
  --fresh  skip the cache

Import: from finviz import news, quote, why_moving, article, market_news, screener
News times on finviz are New York (ET). "Today" rows and time-only rows (same day as the row above) are
resolved here, so every item carries a full date.
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta

import requests
from bs4 import BeautifulSoup
from zoneinfo import ZoneInfo

BASE = "https://finviz.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")
NY = ZoneInfo("America/New_York")
IL = ZoneInfo("Asia/Jerusalem")
CACHE_DIR = "D:/Kai/data/finviz_cache"
STAMP = os.path.join(CACHE_DIR, ".last_request")
MIN_GAP = 2.0
CACHE_TTL = 600

_session = None


def _sess():
    global _session
    if _session is None:
        _session = requests.Session()
        _session.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9",
                                 "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
    return _session


def _wait_turn():
    os.makedirs(CACHE_DIR, exist_ok=True)
    try:
        last = os.path.getmtime(STAMP)
        gap = time.time() - last
        if gap < MIN_GAP:
            time.sleep(MIN_GAP - gap)
    except OSError:
        pass
    with open(STAMP, "w") as f:
        f.write(str(time.time()))


def fetch(path, fresh=False):
    """GET a finviz page (path or full URL), cached for CACHE_TTL seconds. Returns HTML text."""
    url = path if path.startswith("http") else BASE + path
    os.makedirs(CACHE_DIR, exist_ok=True)
    cpath = os.path.join(CACHE_DIR, hashlib.sha1(url.encode()).hexdigest() + ".html")
    if not fresh and os.path.exists(cpath) and time.time() - os.path.getmtime(cpath) < CACHE_TTL:
        with open(cpath, encoding="utf-8") as f:
            return f.read()
    for attempt in range(3):
        _wait_turn()
        r = _sess().get(url, timeout=20, allow_redirects=True)
        if r.status_code == 200:
            with open(cpath, "w", encoding="utf-8") as f:
                f.write(r.text)
            return r.text
        if r.status_code == 404:
            raise LookupError(f"finviz 404: {url}")
        if r.status_code in (429, 500, 502, 503) and attempt < 2:
            time.sleep(10 * (attempt + 1))
            continue
        raise RuntimeError(f"finviz HTTP {r.status_code}: {url}")
    raise RuntimeError(f"finviz failed: {url}")


def _soup(html):
    return BeautifulSoup(html, "lxml")


def _quote_html(sym, fresh=False):
    return fetch(f"/quote.ashx?t={sym.upper()}&p=d", fresh)


# ---------------------------------------------------------------- news
_DT_FULL = re.compile(r"^([A-Z][a-z]{2}-\d{2}-\d{2})\s+(\d{1,2}:\d{2}[AP]M)$")
_DT_TODAY = re.compile(r"^Today\s+(\d{1,2}:\d{2}[AP]M)$")
_DT_TIME = re.compile(r"^(\d{1,2}:\d{2}[AP]M)$")


def _parse_rows_dt(raw, cur_day, today_ny):
    raw = " ".join(raw.split())
    m = _DT_FULL.match(raw)
    if m:
        day = datetime.strptime(m.group(1), "%b-%d-%y").date()
        return day, m.group(2)
    m = _DT_TODAY.match(raw)
    if m:
        return today_ny, m.group(1)
    m = _DT_TIME.match(raw)
    if m:
        return cur_day or today_ny, m.group(1)
    return cur_day, None


def news(sym, days=None, date=None, limit=None, fresh=False, html=None):
    """Headlines for one ticker, newest first: dicts with ny / il (datetime), source, title, url, hosted."""
    html = html or _quote_html(sym, fresh)
    s = _soup(html)
    table = s.find(id="news-table")
    if table is None:
        return []
    today_ny = datetime.now(NY).date()
    out, cur_day = [], None
    for tr in table.find_all("tr"):
        tds = tr.find_all("td")
        a = tr.find("a", class_="tab-link-news")
        if len(tds) < 2 or a is None:
            continue
        cur_day, hm = _parse_rows_dt(tds[0].get_text(" ", strip=True), cur_day, today_ny)
        if hm is None or cur_day is None:
            continue
        ny = datetime.strptime(f"{cur_day} {hm}", "%Y-%m-%d %I:%M%p").replace(tzinfo=NY)
        src = None
        m = re.search(r"trackAndOpenNews\(event,\s*'([^']*)'", tr.get("onclick", "") or "")
        if m:
            src = m.group(1)
        if not src:
            sp = tr.find("span", class_=re.compile("news-link-right"))
            src = sp.get_text(" ", strip=True).strip("()") if sp else ""
        href = a.get("href", "")
        url = href if href.startswith("http") else BASE + href
        out.append({"symbol": sym.upper(), "ny": ny, "il": ny.astimezone(IL), "source": src,
                    "title": " ".join(a.get_text(" ", strip=True).split()), "url": url,
                    "hosted": url.startswith(BASE + "/news/")})
    if date:
        d = datetime.strptime(date, "%Y-%m-%d").date() if isinstance(date, str) else date
        out = [n for n in out if n["ny"].date() == d]
    if days:
        cut = datetime.now(NY) - timedelta(days=days)
        out = [n for n in out if n["ny"] >= cut]
    return out[:limit] if limit else out


def article(url, fresh=False):
    """Body text of a finviz-hosted story. Returns (title, text)."""
    s = _soup(fetch(url, fresh))
    title = s.title.get_text(strip=True) if s.title else ""
    box = s.select_one("div.news-content") or s
    paras = [" ".join(p.get_text(" ", strip=True).split()) for p in box.find_all("p")]
    paras = [p for p in paras if p and "premium features" not in p]
    return title, "\n".join(paras)


# ---------------------------------------------------------------- why moving
def why_moving(sym, fresh=False, html=None):
    """finviz's own "why is it moving" note (shown on the quote page when there is one): dict with
    time (NY, ISO), headline, summary (bullet lines), sentiment, catalyst. None when the page has none."""
    html = html or _quote_html(sym, fresh)
    s = _soup(html)
    tag = s.find("script", id=re.compile(r"^why-stock-moving-init-data"))
    if tag is None or not tag.string:
        return None
    try:
        w = (json.loads(tag.string) or {}).get("whyMoving")
    except ValueError:
        return None
    if not w:
        return None
    return {"symbol": sym.upper(), "time_ny": w.get("dateTime"), "headline": w.get("headline", ""),
            "summary": (w.get("summary") or "").replace("**", ""), "sentiment": w.get("sentiment"),
            "catalyst": w.get("catalyst")}


# ---------------------------------------------------------------- quote
QUOTE_KEYS = ["Price", "Change %", "Prev Close", "Volume", "Avg Volume", "Rel Volume", "Market Cap",
              "Shs Float", "Shs Outstand", "Short Float", "Short Ratio", "Insider Own", "Inst Own",
              "52W High", "52W Low", "ATR (14)", "RSI (14)", "Perf Week", "Perf Month", "Earnings",
              "Option/Short", "IPO"]


def quote(sym, fresh=False, html=None):
    """Quote page basics: name, sector, industry, country, exchange, snapshot (all fields as text)."""
    html = html or _quote_html(sym, fresh)
    s = _soup(html)
    snap = {}
    cells = s.select("table.snapshot-table2 td")
    for i in range(0, len(cells) - 1, 2):
        snap[cells[i].get_text(strip=True)] = cells[i + 1].get_text(" ", strip=True)
    name = ""
    if s.title:
        t = s.title.get_text(strip=True)
        name = re.sub(r"\s+Stock Price and Quote$", "", t)
        name = name.split(" - ", 1)[-1]

    def link(prefix):
        a = s.select_one(f'a[href*="f={prefix}_"]')
        return a.get_text(strip=True) if a else ""
    return {"symbol": sym.upper(), "name": name, "sector": link("sec"), "industry": link("industry"),
            "country": link("geo"), "exchange": link("exch"), "snapshot": snap}


# ---------------------------------------------------------------- market news / screener
def market_news(limit=30, fresh=False):
    s = _soup(fetch("/news.ashx", fresh))
    out = []
    for tr in s.select("tr.news_table-row"):
        a = tr.select_one("td.news_link-cell a")
        t = tr.select_one("td.news_date-cell")
        if not a:
            continue
        href = a.get("href", "")
        out.append({"time": t.get_text(strip=True) if t else "",
                    "title": " ".join(a.get_text(" ", strip=True).split()),
                    "url": href if href.startswith("http") else BASE + href})
        if limit and len(out) >= limit:
            break
    return out


def screener(filters, limit=50, fresh=False):
    """Tickers matching finviz screener filter codes (e.g. 'sh_price_u5,ta_change_u20'). First page only
    unless limit > 20 (then it pages, 20 per page)."""
    rows, start = [], 1
    while True:
        s = _soup(fetch(f"/screener.ashx?v=111&f={filters}&r={start}", fresh))
        page = []
        for row in s.select("div.fv-table_row[data-row-key]"):
            rec = {"ticker": row.get("data-row-key")}
            for c in row.select("[data-column-id]"):
                col = c.get("data-column-id")
                if col and col not in ("row", "ticker"):
                    rec[col] = c.get_text(" ", strip=True)
            if len(rec) > 1:
                page.append(rec)
        rows.extend(page)
        if len(page) < 20 or (limit and len(rows) >= limit):
            break
        start += 20
    return rows[:limit] if limit else rows


# ---------------------------------------------------------------- CLI
def _fmt_news(items):
    lines = []
    for n in items:
        lines.append(f"{n['ny']:%Y-%m-%d %H:%M} NY | {n['il']:%d/%m %H:%M} IL | {n['source']} | {n['title']}")
        lines.append(f"    {n['url']}")
    return "\n".join(lines)


def _jsonable(o):
    if isinstance(o, datetime):
        return o.isoformat()
    raise TypeError


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--news")
    g.add_argument("--quote")
    g.add_argument("--article")
    g.add_argument("--market-news", action="store_true")
    g.add_argument("--screener")
    p.add_argument("--days", type=float)
    p.add_argument("--date")
    p.add_argument("--limit", type=int)
    p.add_argument("--text", type=int, default=0)
    p.add_argument("--json", action="store_true")
    p.add_argument("--fresh", action="store_true")
    a = p.parse_args()

    if a.news:
        items = news(a.news, days=a.days, date=a.date, limit=a.limit, fresh=a.fresh)
        bodies = []
        for n in [x for x in items if x["hosted"]][:a.text]:
            try:
                bodies.append((n["url"],) + article(n["url"], a.fresh))
            except Exception as e:  # noqa: BLE001
                bodies.append((n["url"], "", f"(could not read: {e})"))
        if a.json:
            print(json.dumps({"news": items, "articles": [dict(url=u, title=t, text=x) for u, t, x in bodies]},
                             default=_jsonable, ensure_ascii=False, indent=1))
        else:
            print(_fmt_news(items) if items else "no news")
            for u, t, x in bodies:
                print(f"\n=== {t}\n{u}\n{x}")
    elif a.quote:
        q = quote(a.quote, fresh=a.fresh)
        if a.json:
            q["why_moving"] = why_moving(a.quote)
            print(json.dumps(q, ensure_ascii=False, indent=1))
        else:
            print(f"{q['symbol']} - {q['name']} | {q['sector']} / {q['industry']} | {q['country']} | {q['exchange']}")
            for k in QUOTE_KEYS:
                if k in q["snapshot"]:
                    print(f"  {k}: {q['snapshot'][k]}")
            w = why_moving(a.quote)
            if w:
                print(f"\nWHY MOVING ({w['time_ny']} NY, {w['sentiment']}): {w['headline']}\n{w['summary']}")
    elif a.article:
        t, x = article(a.article, a.fresh)
        print(json.dumps({"title": t, "text": x}, ensure_ascii=False, indent=1) if a.json else f"{t}\n\n{x}")
    elif a.market_news:
        items = market_news(limit=a.limit or 30, fresh=a.fresh)
        if a.json:
            print(json.dumps(items, ensure_ascii=False, indent=1))
        else:
            for n in items:
                print(f"{n['time']:>8} | {n['title']}\n           {n['url']}")
    elif a.screener:
        rows = screener(a.screener, limit=a.limit or 50, fresh=a.fresh)
        if a.json:
            print(json.dumps(rows, ensure_ascii=False, indent=1))
        else:
            for r in rows:
                print(" | ".join(f"{k}={v}" for k, v in r.items() if k))
            print(f"{len(rows)} rows")


if __name__ == "__main__":
    main()
