"""golink (the link shortener) running inside the bot host (06/12/2026, migration phase 1, Omer msg 23670).

The bot is NOT rewritten. Its own code in D:/Kai/bots/golink stays the single source of its behaviour:
golink_core routing (roles, allowed_users by id, Omer-only answers, MFA codes, stranger reports),
golink_guard (pre-filter + output check), golink_platform (Playwright + the DPAPI login), its system prompt,
config/golink.json, D:/KaiBots/golink/golink.db (history, questions, offset, session id) and golink.log.
Only two parts are swapped:

  polling        the host polls the token (each update is stored in the host inbox BEFORE golink's offset
                 moves), then hands the message to golink's own Bot.handle()
  the brain      golink_session.Session ran `claude -p --resume` as a new process per message, with the four
                 tools behind golink_mcp.py + a local HTTP server. Here: ONE persistent SDK session
                 (host_session.PersistentSession, closed after 10 idle min), the same four tools as
                 in-process SDK tools named mcp__golink__* that call golink's Bot.tool() directly, and the
                 same isolation (no built-ins, no settings / plugins / hooks / CLAUDE.md, strict MCP,
                 dontAsk, a PreToolUse deny hook) and the same cwd, so the old session id resumes as is.

Mutual exclusion with the old runner: this runtime holds D:/KaiBots/golink/golink.lock with the HOST's pid,
and the old `golink_bot.py run` exits "already running" while it is held - the two can never poll at once.
Rollback = `bothost.py rollback golink` (disable here, wait for the lock, re-enable + start KaiGolinkBot).
"""
import asyncio
import os
import queue
import sys
import threading
import time
import traceback

GOLINK_DIR = os.environ.get("GOLINK_CODE_DIR", "D:/Kai/bots/golink")
if GOLINK_DIR not in sys.path:
    sys.path.insert(0, GOLINK_DIR)

import golink_bot as gb  # noqa: E402  (its module import has no side effects beyond net_ipv4)
import golink_core  # noqa: E402
import golink_session  # noqa: E402

from host_session import PersistentSession  # noqa: E402

TOOL_SCHEMAS = {   # same names / descriptions as golink_mcp.py, so a resumed session sees the same tools
    "reply": ("Send a short plain-text message (Hebrew) to the guest in the group, as a reply to the message you "
              "are handling. Use it once per handled message with the final answer.", {"text": str}),
    "ask_omer": ("Ask Omer (the bot's manager) a question: tags him in the group. Use whenever you are unsure what "
                 "to do. His answer will arrive later as a new [MANAGER] turn.", {"question": str}),
    "shorten": ("Shorten one item of the current message on the platform and record it in the history. item = the "
                "item id, e.g. \"#1\". Returns the short link (or that it was shortened before).", {"item": str}),
    "history_lookup": ("Check the history of short links. query = an item id (\"#1\"), a link, or a few words of a "
                       "file name. Returns matches with date and short link.", {"query": str}),
}
STOP = object()


def retryable(e):
    """browser-level failures worth one retry on a fresh browser; never a login / not-ready / no-link error
    (a retry there would only send Omer a second MFA prompt)."""
    name = type(e).__name__
    if name in ("PlatformNotReady", "LoginFailed"):
        return False
    s = repr(e)
    return name == "error" or any(k in s for k in ("different thread", "Target closed", "has been closed",
                                                   "Event loop is closed", "Connection closed", "Browser closed"))


def kill_profile_browser():
    """kill only the Chromium processes started with golink's own profile dir (never Omer's Chrome)."""
    import subprocess
    prof = os.path.normpath(os.environ.get("GOLINK_PROFILE_DIR", "D:/KaiBots/golink/browser_profile")).lower()
    nw = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:   # wmic, not Get-CimInstance (minutes on this PC)
        out = subprocess.run(["wmic", "process", "where", "name='chrome.exe'", "get", "processid,commandline",
                              "/format:list"], capture_output=True, text=True, timeout=60,
                             creationflags=nw).stdout
        pids, cmd = [], ""
        for line in out.splitlines():
            if line.startswith("CommandLine="):
                cmd = line[12:]
            elif line.startswith("ProcessId=") and line[10:].strip().isdigit():
                if prof.replace("\\", "/") in cmd.lower().replace("\\", "/"):
                    pids.append(line[10:].strip())
                cmd = ""
        for pid in pids:
            subprocess.run(["taskkill", "/F", "/T", "/PID", pid], capture_output=True, timeout=30, creationflags=nw)
        gb.log("killed golink browser pids", pids)
    except Exception as e:
        gb.log("kill_profile_browser failed", repr(e)[:200])


class HostedBot(gb.Bot):
    """golink's Bot with stoppable worker loops (the originals loop forever; a host must be able to remove a
    bot without restarting the others)."""

    def job_loop(self):
        while True:
            a = self.jobs.get()
            if a is STOP:
                return
            try:
                self.process(a)
            except Exception as e:
                gb.log("job failed", a.get("do"), repr(e), traceback.format_exc()[-1500:])
                try:
                    reply_to = (a.get("msg") or {}).get("message_id") or a.get("reply_to") or \
                        (a.get("q") or {}).get("guest_msg_id")
                    self.dm_omer(f"נכשלתי בטיפול בהודעה {reply_to} בקבוצה: {type(e).__name__}: {str(e)[:300]}")
                    lt = self.last_turn or {}
                    if not (lt.get("reply_to") == reply_to and (lt.get("replied") or lt.get("asked"))):
                        self.reply(golink_core.T_FAILED, reply_to)
                except Exception:
                    pass
            finally:
                self.jobs.task_done()

    PLATFORM_IDLE_CLOSE_S = 120

    def _drop_platform(self):
        """close the browser on this (the platform) thread; if Playwright cannot close it, kill the Chromium
        that still holds the profile, or the next launch fails on the locked profile (08/12/2026)."""
        if not self._platform:
            return
        try:
            self._platform.close()
        except Exception as e:
            gb.log("platform close failed, killing its browser", repr(e)[:200])
            kill_profile_browser()
        self._platform = None

    def platform_loop(self):
        """08/12/2026 fix: the browser stayed open from 18:45 to 13:30 the next day and Playwright's sync API
        then failed with greenlet 'Cannot switch to a different thread' (a script.google.com link Omer sent).
        Now the browser closes after PLATFORM_IDLE_CLOSE_S idle (the login lives in the profile, so the next
        job reopens it signed in), and a failed job is retried once on a fresh browser."""
        self._platform = None
        while True:
            try:
                item = self.pjobs.get(timeout=self.PLATFORM_IDLE_CLOSE_S)
            except queue.Empty:
                self._drop_platform()
                continue
            if item is STOP:
                self._drop_platform()       # Playwright objects are closed on their own thread
                return
            fn, args, fut = item
            for attempt in (1, 2):
                try:
                    fut.set_result(fn(*args))
                    break
                except Exception as e:
                    gb.log("platform job failed", f"attempt {attempt}", repr(e), traceback.format_exc()[-1200:])
                    self._drop_platform()
                    if attempt == 2 or not retryable(e):
                        fut.set_exception(e)
                        break

    def idle(self):
        # unfinished_tasks counts a job from put() until task_done(), so a job just taken off the queue
        # still counts (no window where the bot looks idle mid-handover)
        return self.jobs.unfinished_tasks == 0 and self.turn is None


class SDKSessionBridge:
    """Drop-in for golink_session.Session: run(prompt, port, run_token) -> (rc, out). Called on golink's job
    thread; the turn itself runs on the host's event loop, where the persistent SDK client lives."""

    def __init__(self, rt):
        self.rt = rt

    def run(self, prompt, port, run_token):
        fut = asyncio.run_coroutine_threadsafe(self.rt.sdk_turn(prompt), self.rt.loop)
        return fut.result(timeout=golink_session.TURN_TIMEOUT_S + 120)


class GolinkRuntime:
    kind = "golink"

    def __init__(self, host, name, bcfg, log):
        self.host, self.name, self.cfg, self.hlog = host, name, bcfg, log
        self.store = host.store                     # the host store (inbox only)
        self.loop = None
        self.bot = None
        self.session = None
        self.tasks = []
        self.threads = []
        self.lock_held = False
        self.stopping = False

    # ---------------------------------------------------------------- lifecycle
    async def start(self):
        self.loop = asyncio.get_running_loop()
        if not await asyncio.to_thread(gb.acquire_lock):
            pid = open(gb.LOCK).read().strip() if os.path.exists(gb.LOCK) else "?"
            raise RuntimeError(f"golink.lock held by pid {pid} (the old runner is still running)")
        self.lock_held = True
        try:
            with open(gb.LOCK, "w") as f:           # the host's pid (acquire_lock already wrote it; be explicit)
                f.write(str(os.getpid()))
            cfg = gb.load_cfg()
            store = golink_core.Store(os.path.join(gb.DATA, "golink.db"))
            tg = gb.TG(gb.golink_secrets.bot_token())
            from golink_platform import Platform
            self.bot = HostedBot(cfg, tg, store, lambda c: Platform(c, log=gb.log), SDKSessionBridge(self))
            self.session = PersistentSession(
                self.name, self.options, self._load_sid, self._save_sid, log=self.hlog,
                rotate_turns=golink_session.MAX_TURNS_PER_SESSION,
                idle_close_s=int(self.cfg.get("idle_close_s", 600)))
            for fn in (self.bot.job_loop, self.bot.platform_loop):
                t = threading.Thread(target=fn, daemon=True, name=f"golink-{fn.__name__}")
                t.start()
                self.threads.append(t)
            self.me = await asyncio.to_thread(tg.call, "getMe")
            for iid, upd, _ra in self.store.inbox_open(self.name):   # stored, never handed over (a crash)
                await self.handle_update(iid, upd)
            self.tasks.append(asyncio.create_task(self.poll()))
            gb.log("started in bothost, pid", os.getpid())
        except BaseException:
            self._release_lock()
            raise

    async def stop(self, wait_s=900):
        """stop polling at once; let a running turn / shorten finish (up to wait_s); then close the session,
        the browser and the threads, and release the lock."""
        self.stopping = True
        for t in self.tasks:
            t.cancel()
        t0 = time.time()
        while self.bot and not self.bot.idle() and time.time() - t0 < wait_s:
            await asyncio.sleep(1)
        if self.session:
            await self.session.close("bot stopped")
        if self.bot:
            self.bot.jobs.put(STOP)
            self.bot.pjobs.put(STOP)
            for t in self.threads:
                await asyncio.to_thread(t.join, 30)
        self._release_lock()
        gb.log("stopped in bothost")

    def _release_lock(self):
        if self.lock_held:
            try:
                if open(gb.LOCK).read().strip() == str(os.getpid()):
                    os.remove(gb.LOCK)
            except OSError:
                pass
            self.lock_held = False

    # ---------------------------------------------------------------- polling
    async def poll(self):
        offset = int(self.bot.store.get("offset", 0) or 0)
        while True:
            try:
                ups = await asyncio.to_thread(self.bot.tg.call, "getUpdates", 40, timeout=25, offset=offset,
                                              allowed_updates=["message"])
            except asyncio.CancelledError:
                raise
            except Exception as e:
                gb.log("getUpdates", repr(e)[:300])
                await asyncio.sleep(5)
                continue
            for u in ups:
                iid = self.store.inbox_add(self.name, u)          # stored first ...
                offset = u["update_id"] + 1
                self.bot.store.put("offset", offset)              # ... then acknowledged (golink's own offset)
                if iid:
                    await self.handle_update(iid, u)

    async def handle_update(self, iid, u):
        msg = u.get("message")
        self.store.inbox_set(iid, "running")
        try:
            if msg:
                def _h():
                    self.bot.cfg = gb.load_cfg()     # allowed_users / flows edited on disk take effect at once
                    self.bot.handle(msg)
                await asyncio.to_thread(_h)
            self.store.inbox_set(iid, "done")
        except Exception as e:
            gb.log("handle failed", repr(e), traceback.format_exc()[-1500:])
            self.store.inbox_set(iid, "failed", repr(e)[:300])

    # ---------------------------------------------------------------- the brain
    def _load_sid(self):
        return self.bot.store.get("session_id"), int(self.bot.store.get("session_turns", 0) or 0)

    def _save_sid(self, sid, turns):
        if sid:
            self.bot.store.put("session_id", sid)
        self.bot.store.put("session_turns", turns)

    def build_tools(self):
        from claude_agent_sdk import tool
        bot = self.bot

        def make(name, desc, schema):
            @tool(name, desc, schema)
            async def _t(args):
                t = bot.turn
                res = await asyncio.to_thread(bot.tool, t["token"] if t else None, name, dict(args or {}))
                text, err = res.get("result", ""), bool(res.get("error"))
                if err:
                    text = res["error"]
                out = {"content": [{"type": "text", "text": str(text)}]}
                if err:
                    out["is_error"] = True
                return out
            return _t
        return [make(n, d, s) for n, (d, s) in TOOL_SCHEMAS.items()]

    def options(self, resume):
        from claude_agent_sdk import ClaudeAgentOptions, HookMatcher, create_sdk_mcp_server
        allowed = list(golink_session.ALLOWED)

        async def pre_tool(inp, _tid, _c):
            name = inp.get("tool_name")
            if name in allowed:
                return {}
            self.store.deny(self.name, self.bot.group, "tool_denied", name)
            gb.log("tool denied", name)
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": "this tool is not available to this bot"}}

        os.makedirs(golink_session.SESSION_DIR, exist_ok=True)
        with open(golink_session.SYSTEM_PROMPT, encoding="utf-8") as f:
            sp = f.read()
        return ClaudeAgentOptions(
            tools=[], setting_sources=[], strict_mcp_config=True,
            mcp_servers={"golink": create_sdk_mcp_server("golink", tools=self.build_tools())},
            allowed_tools=allowed, disallowed_tools=list(golink_session.DENIED),
            permission_mode="dontAsk", hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[pre_tool])]},
            system_prompt=sp, model=self.cfg.get("model", golink_session.MODEL), cwd=golink_session.SESSION_DIR,
            max_turns=int(self.cfg.get("max_turns", 15)), resume=resume,
            stderr=lambda line: gb.log("cli:", line[:300]))

    async def sdk_turn(self, prompt):
        """-> (rc, out) like golink_session.Session.run. A failed RESUMED turn that sent nothing is retried once
        in a fresh session (the old runner did the same)."""
        t0 = time.time()
        for attempt in (1, 2):
            resumed = self.session.client is not None or bool(self._load_sid()[0])
            try:
                res = await self.session.turn(prompt, timeout=golink_session.TURN_TIMEOUT_S)
                out = {"session_id": getattr(res, "session_id", None),
                       "total_cost_usd": getattr(res, "total_cost_usd", None),
                       "num_turns": getattr(res, "num_turns", None),
                       "is_error": getattr(res, "is_error", None)}
                gb.log("session turn", 0, "cost", out["total_cost_usd"], "turns", out["num_turns"],
                       "%.1fs" % (time.time() - t0), "(bothost)")
                return (1 if out["is_error"] else 0), out
            except Exception as e:
                t = self.bot.turn or {}
                gb.log("session turn failed", "attempt", attempt, repr(e)[:300])
                if attempt == 1 and resumed and not (t.get("replied") or t.get("asked")):
                    self._save_sid(None, golink_session.MAX_TURNS_PER_SESSION)   # force a fresh session
                    continue
                return 1, {"error": repr(e)[:300]}

    # ---------------------------------------------------------------- status
    def status(self):
        s = self.session
        return {"kind": self.kind, "session_open": bool(s and s.is_open()), "session_busy": bool(s and s.busy()),
                "idle_s": int(s.idle_for()) if s and s.last_used else None, "cli_starts": s.opened if s else 0,
                "jobs_waiting": self.bot.jobs.qsize() if self.bot else None}
