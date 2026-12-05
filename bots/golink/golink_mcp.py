#!/usr/bin/env python
"""The ONLY tools the link-shortener's Claude session has (05/12/2026): a minimal stdio MCP server.

Four tools, each a thin call to the running bot process (golink_bot.py, 127.0.0.1, per-run token):
  reply(text)                 send a plain text message to the guest (no buttons exist)
  ask_omer(question)          tag Omer in the group and wait for HIS answer (comes back as a new turn)
  shorten(item)               shorten item "#N" of the current message (the platform login lives in the bot)
  history_lookup(query)       "#N", a link, or free text -> did we shorten it before, and the short link

No file, shell, network or Kai tool is reachable from here: the server holds no secret and can only POST
to the bot, which checks the run token and the item ids again.
"""
import json
import os
import sys
import urllib.request

PORT = os.environ.get("GOLINK_PORT", "")
TOKEN = os.environ.get("GOLINK_RUN_TOKEN", "")

TOOLS = [
    {"name": "reply", "description": "Send a short plain-text message (Hebrew) to the guest in the group, as a reply "
     "to the message you are handling. Use it once per handled message with the final answer.",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "ask_omer", "description": "Ask Omer (the bot's manager) a question: tags him in the group. Use whenever "
     "you are unsure what to do. His answer will arrive later as a new [MANAGER] turn.",
     "inputSchema": {"type": "object", "properties": {"question": {"type": "string"}}, "required": ["question"]}},
    {"name": "shorten", "description": "Shorten one item of the current message on the platform and record it in "
     "the history. item = the item id, e.g. \"#1\". Returns the short link (or that it was shortened before).",
     "inputSchema": {"type": "object", "properties": {"item": {"type": "string"}}, "required": ["item"]}},
    {"name": "history_lookup", "description": "Check the history of short links. query = an item id (\"#1\"), a "
     "link, or a few words of a file name. Returns matches with date and short link.",
     "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
]


def call_bot(name, args):
    data = json.dumps({"tool": name, "args": args}).encode("utf-8")
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}/tool", data=data,
                                 headers={"Content-Type": "application/json", "X-Run-Token": TOKEN})
    with urllib.request.urlopen(req, timeout=900) as r:
        return json.loads(r.read().decode("utf-8"))


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle(req):
    mid, method = req.get("id"), req.get("method")
    if method == "initialize":
        ver = (req.get("params") or {}).get("protocolVersion") or "2024-11-05"
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": ver, "capabilities": {"tools": {}},
            "serverInfo": {"name": "golink", "version": "1.0"}}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        p = req.get("params") or {}
        name = p.get("name")
        if name not in {t["name"] for t in TOOLS}:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "unknown tool"}}
        try:
            res = call_bot(name, p.get("arguments") or {})
            text, err = res.get("result", ""), bool(res.get("error"))
            if err:
                text = res["error"]
        except Exception as e:
            text, err = f"bot unreachable: {type(e).__name__}", True
        return {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": text}], "isError": err}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if mid is None:      # notifications
        return None
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found"}}


def main():
    # Claude Code speaks UTF-8 JSON over stdio; Windows would decode it with the code page (cp1255) and every
    # Hebrew reply came out as mojibake + lone surrogates -> UnicodeEncodeError (06/12/2026)
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.reconfigure(encoding="utf-8")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            out = handle(json.loads(line))
        except Exception as e:
            out = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(e)[:200]}}
        if out is not None:
            send(out)


if __name__ == "__main__":
    main()
