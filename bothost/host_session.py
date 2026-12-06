"""One persistent Claude session per bot (06/12/2026, migration phase 1).

A `PersistentSession` keeps ONE ClaudeSDKClient (one Claude Code CLI child) open across the bot's turns:
  - opened on the first turn (resuming the bot's stored session id, so the conversation is stable across
    idle closes and host restarts; a fresh session after `rotate_turns` turns, like golink's 40),
  - kept alive while a turn runs - `busy()` is true and the reaper never closes a busy session,
  - closed by `Host.reaper` after `idle_close_s` (default 600 = 10 min) with no turn: an idle bot costs no
    CLI process, the next message reopens it with `resume` (~2 s).
A lost / broken CLI (an exception mid-turn) closes the client; the caller decides whether to retry fresh.

`options_factory(resume_sid)` returns the ClaudeAgentOptions; `on_session(sid, turns)` persists the id.
The class owns no Telegram, no tools and no policy - every bot kind (golink now, the Claude Code domain bots
later) plugs its own options into it.
"""
import asyncio
import time


class PersistentSession:
    def __init__(self, name, options_factory, load_session, save_session, log=print, rotate_turns=40,
                 idle_close_s=600, client_cls=None):
        self.name = name
        self.options_factory = options_factory
        self.load_session, self.save_session = load_session, save_session
        self.log = log
        self.rotate_turns, self.idle_close_s = rotate_turns, idle_close_s
        self.client_cls = client_cls
        self.client = None
        self.sid, self.turns = None, 0
        self.last_used = 0.0
        self.active = 0
        self.opened = 0          # how many times a CLI child was started (tests / status)
        self.lock = asyncio.Lock()

    def busy(self):
        return self.active > 0

    def is_open(self):
        return self.client is not None

    def idle_for(self, now=None):
        return (now or time.time()) - self.last_used

    async def _open(self):
        if self.client_cls is None:
            from claude_agent_sdk import ClaudeSDKClient
            self.client_cls = ClaudeSDKClient
        sid, turns = self.load_session()
        resume = sid if sid and int(turns or 0) < self.rotate_turns else None
        self.sid, self.turns = (sid, int(turns or 0)) if resume else (None, 0)
        client = self.client_cls(self.options_factory(resume))
        await client.connect()
        self.client = client
        self.opened += 1
        self.log(self.name, "session opened", "resume" if resume else "fresh")

    async def close(self, why="idle"):
        c, self.client = self.client, None
        if c is not None:
            try:
                await c.disconnect()
            except Exception as e:
                self.log(self.name, "session close error", repr(e)[:200])
            self.log(self.name, "session closed", why)

    async def turn(self, prompt, timeout):
        """-> the ResultMessage (or None). Raises on a CLI failure / timeout (the client is closed first)."""
        from claude_agent_sdk import ResultMessage
        async with self.lock:                      # one turn at a time per session
            self.active += 1
            try:
                if self.client is None:
                    await self._open()
                elif self.turns >= self.rotate_turns:
                    await self.close("rotate")
                    self.save_session(None, self.rotate_turns)
                    await self._open()

                async def run():
                    await self.client.query(prompt)
                    res = None
                    async for m in self.client.receive_response():
                        if isinstance(m, ResultMessage):
                            res = m
                    return res
                try:
                    res = await asyncio.wait_for(run(), timeout=timeout)
                except BaseException:
                    await self.close("error")
                    raise
                if res is not None and getattr(res, "session_id", None):
                    self.sid = res.session_id
                self.turns += 1
                self.save_session(self.sid, self.turns)
                return res
            finally:
                self.active -= 1
                self.last_used = time.time()

    async def reap(self, now=None):
        """close if open, not busy and idle long enough. -> True if closed."""
        if self.client is not None and not self.busy() and self.idle_for(now) >= self.idle_close_s:
            await self.close("idle %ds" % int(self.idle_for(now)))
            return True
        return False
