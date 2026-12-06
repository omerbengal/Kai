"""Bot host migration phase 1 (06/12/2026, Omer msg 23670): persistent session per bot, hot add / remove,
night mode per bot, golink running inside the host. Run with the host's venv:

  D:/KaiBots/bothost/venv/Scripts/python.exe -m pytest D:/Kai/tests/test_bothost_phase1.py -q
"""
import asyncio
import json
import os
import sys
import tempfile
import threading
import time

import pytest

_TMP = tempfile.mkdtemp()
os.environ["GOLINK_DATA"] = _TMP                      # golink_bot reads these at import time
os.environ["GOLINK_SESSION_DIR"] = os.path.join(_TMP, "session")
sys.path.insert(0, "D:/Kai/bothost")
import host_core as core  # noqa: E402
import bothost  # noqa: E402
import host_session  # noqa: E402
import host_golink  # noqa: E402
from claude_agent_sdk import ResultMessage  # noqa: E402


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ PersistentSession
class FakeClient:
    instances = []

    def __init__(self, options):
        self.options, self.connected, self.queries = options, False, []
        self.fail = False
        FakeClient.instances.append(self)

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.connected = False

    async def query(self, prompt):
        if self.fail:
            raise RuntimeError("cli died")
        self.queries.append(prompt)

    async def receive_response(self):
        yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                            session_id="sid-new", total_cost_usd=0.01)


def mk_session(stored=("sid-old", 3), rotate=40, idle=600):
    FakeClient.instances = []
    saved, resumes = {}, []

    def opts(resume):
        resumes.append(resume)
        return {"resume": resume}
    s = host_session.PersistentSession("t", opts, lambda: stored, lambda sid, n: saved.update(sid=sid, n=n),
                                       log=lambda *a: None, rotate_turns=rotate, idle_close_s=idle,
                                       client_cls=FakeClient)
    return s, saved, resumes


def test_one_cli_for_many_turns_and_resume_of_the_stored_session():
    s, saved, resumes = mk_session()

    async def go():
        await s.turn("a", 5)
        await s.turn("b", 5)
    run(go())
    assert s.opened == 1 and len(FakeClient.instances) == 1
    assert resumes == ["sid-old"]                       # the bot's stable session continues
    assert FakeClient.instances[0].queries == ["a", "b"]
    assert saved == {"sid": "sid-new", "n": 5}


def test_reaper_closes_only_after_idle_and_never_while_busy():
    s, _, _ = mk_session(idle=600)

    async def go():
        await s.turn("a", 5)
        assert not await s.reap(now=time.time() + 60)          # 1 min idle: stays
        s.active = 1
        assert not await s.reap(now=time.time() + 3600)        # busy: never closed
        s.active = 0
        assert await s.reap(now=time.time() + 601)             # 10 min idle: closed
        assert not s.is_open()
        await s.turn("b", 5)                                   # the next message reopens it
    run(go())
    assert s.opened == 2


def test_rotation_starts_a_fresh_session():
    s, _, resumes = mk_session(stored=("sid-old", 40), rotate=40)
    run(s.turn("a", 5))
    assert resumes == [None]


def test_cli_failure_closes_the_client_and_raises():
    s, _, _ = mk_session()

    async def go():
        await s.turn("a", 5)
        FakeClient.instances[0].fail = True
        with pytest.raises(RuntimeError):
            await s.turn("b", 5)
        assert not s.is_open() and not s.busy()
    run(go())


# ------------------------------------------------------------------ Host: hot add / remove / night
class FakeRT:
    log = []

    def __init__(self, name, bcfg):
        self.name, self.cfg = name, bcfg

    async def start(self):
        FakeRT.log.append(("start", self.name))

    async def stop(self):
        FakeRT.log.append(("stop", self.name))


def mk_host(cfg):
    box = {"cfg": cfg}
    store = core.Store(os.path.join(tempfile.mkdtemp(), "h.db"))
    h = bothost.Host(cfg, store, cfg_loader=lambda: box["cfg"])
    h.make_runtime = lambda name, bcfg: FakeRT(name, bcfg)
    FakeRT.log = []
    return h, box


def bots(**kw):
    return {"owner_id": 1, "bots": kw}


def test_add_remove_and_change_touch_only_that_bot(monkeypatch):
    monkeypatch.setattr(bothost, "night_now", lambda: False)
    h, box = mk_host(bots(a={"enabled": True}, b={"enabled": True}))

    async def go():
        await h.reconcile()
        assert sorted(FakeRT.log) == [("start", "a"), ("start", "b")]
        FakeRT.log.clear()
        box["cfg"] = bots(a={"enabled": True}, b={"enabled": False}, c={"enabled": True})
        await h.reconcile()
        await asyncio.sleep(0.01)
        assert sorted(FakeRT.log) == [("start", "c"), ("stop", "b")]      # a untouched
        FakeRT.log.clear()
        box["cfg"] = bots(a={"enabled": True, "model": "haiku"}, c={"enabled": True})
        await h.reconcile()
        await asyncio.sleep(0.01)
        await h.reconcile()
        assert FakeRT.log == [("stop", "a"), ("start", "a")]              # only a restarts
        assert sorted(h.bots) == ["a", "c"]
    run(go())


def test_night_mode_bot_sleeps_others_do_not(monkeypatch):
    night = {"v": False}
    monkeypatch.setattr(bothost, "night_now", lambda: night["v"])
    h, _ = mk_host(bots(day={"enabled": True}, sleepy={"enabled": True, "night_mode": True}))

    async def go():
        await h.reconcile()
        night["v"] = True
        await h.reconcile()
        await asyncio.sleep(0.01)
        assert sorted(h.bots) == ["day"]
        night["v"] = False
        await h.reconcile()
        assert sorted(h.bots) == ["day", "sleepy"]
    run(go())


def test_failed_start_does_not_stop_the_others_and_is_not_retried_in_a_tight_loop(monkeypatch):
    monkeypatch.setattr(bothost, "night_now", lambda: False)
    h, _ = mk_host(bots(ok={"enabled": True}, bad={"enabled": True}))
    calls = []

    class Bad(FakeRT):
        async def start(self):
            calls.append(1)
            raise RuntimeError("lock held")
    h.make_runtime = lambda n, b: Bad(n, b) if n == "bad" else FakeRT(n, b)

    async def go():
        await h.reconcile()
        await h.reconcile()
    run(go())
    assert sorted(h.bots) == ["ok"] and len(calls) == 1 and "bad" in h.failed


def test_set_enabled_writes_config_atomically(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps(bots(g={"enabled": False})), encoding="utf-8")
    bothost.set_enabled("g", True, str(p))
    assert json.loads(p.read_text(encoding="utf-8"))["bots"]["g"]["enabled"] is True
    with pytest.raises(SystemExit):
        bothost.set_enabled("nope", True, str(p))


# ------------------------------------------------------------------ golink inside the host
class FakeGolinkBot:
    def __init__(self):
        self.turn = {"token": "tok", "replied": False, "asked": False}
        self.calls = []
        self.store = {}

    def tool(self, token, name, args):
        self.calls.append((token, name, args))
        if name == "shorten":
            return {"error": "unknown item id"}
        return {"result": "sent"}


def mk_golink():
    host = type("H", (), {"store": core.Store(os.path.join(tempfile.mkdtemp(), "g.db"))})()
    rt = host_golink.GolinkRuntime(host, "golink", {"kind": "golink"}, lambda *a: None)
    rt.bot = FakeGolinkBot()
    return rt


def test_golink_tools_keep_their_names_and_call_the_bot_with_the_turn_token():
    rt = mk_golink()
    tools = rt.build_tools()
    assert [t.name for t in tools] == ["reply", "ask_omer", "shorten", "history_lookup"]
    by = {t.name: t for t in tools}
    ok = run(by["reply"].handler({"text": "שלום"}))
    bad = run(by["shorten"].handler({"item": "#9"}))
    assert ok == {"content": [{"type": "text", "text": "sent"}]}
    assert bad["is_error"] is True and "unknown item" in bad["content"][0]["text"]
    assert rt.bot.calls[0] == ("tok", "reply", {"text": "שלום"})


def test_golink_options_are_the_old_sandbox():
    rt = mk_golink()
    o = rt.options("sid-x")
    assert o.tools == [] and o.setting_sources == [] and o.strict_mcp_config is True
    assert list(o.mcp_servers) == ["golink"]
    assert sorted(o.allowed_tools) == sorted(f"mcp__golink__{t}" for t in
                                             ["reply", "ask_omer", "shorten", "history_lookup"])
    assert "Bash" in o.disallowed_tools and o.permission_mode == "dontAsk" and o.resume == "sid-x"
    assert o.cwd == host_golink.golink_session.SESSION_DIR
    with open(host_golink.golink_session.SYSTEM_PROMPT, encoding="utf-8") as f:
        assert o.system_prompt == f.read()                   # golink's own prompt, unchanged


def test_golink_pre_tool_hook_denies_anything_else():
    rt = mk_golink()
    rt.bot.group = -1
    hook = rt.options(None).hooks["PreToolUse"][0].hooks[0]
    assert run(hook({"tool_name": "mcp__golink__reply"}, None, None)) == {}
    d = run(hook({"tool_name": "Bash"}, None, None))
    assert d["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_failed_resumed_turn_retries_once_fresh_unless_already_answered():
    rt = mk_golink()
    saved = {}
    rt._load_sid = lambda: ("sid-old", 3)
    rt._save_sid = lambda sid, n: saved.update(sid=sid, n=n)
    calls = []

    class S:
        client = None

        async def turn(self, prompt, timeout):
            calls.append(prompt)
            if len(calls) == 1:
                raise RuntimeError("resume failed")
            return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                                 num_turns=2, session_id="sid-2", total_cost_usd=0.02)
    rt.session = S()
    rc, out = run(rt.sdk_turn("p"))
    assert rc == 0 and out["session_id"] == "sid-2" and len(calls) == 2
    assert saved == {"sid": None, "n": host_golink.golink_session.MAX_TURNS_PER_SESSION}

    rt.bot.turn["replied"] = True                         # a reply already went out: never run it twice

    class S2(S):
        async def turn(self, prompt, timeout):
            calls.append(prompt)
            raise RuntimeError("died after replying")
    rt.session = S2()
    calls.clear()
    rc, out = run(rt.sdk_turn("p"))
    assert rc == 1 and len(calls) == 1


def test_hosted_bot_idle_counts_a_job_being_handled():
    b = host_golink.HostedBot.__new__(host_golink.HostedBot)
    import queue
    b.jobs, b.turn = queue.Queue(), None
    assert b.idle()
    b.jobs.put({"do": "guest"})
    b.jobs.get()                                          # taken off the queue, not finished
    assert not b.idle()
    b.jobs.task_done()
    assert b.idle()


def test_lock_excludes_the_old_runner(tmp_path, monkeypatch):
    """the host holds golink.lock with its own pid, so `golink_bot.py run` would exit 'already running'."""
    lock = tmp_path / "golink.lock"
    monkeypatch.setattr(host_golink.gb, "LOCK", str(lock))
    monkeypatch.setattr(host_golink.gb, "DATA", str(tmp_path))
    assert host_golink.gb.acquire_lock() is True                   # the host takes it
    assert lock.read_text() == str(os.getpid())
    assert host_golink.gb.acquire_lock() is False                  # the old runner's check: held, alive
    rt = mk_golink()
    rt.lock_held = True
    rt._release_lock()
    assert not lock.exists()
