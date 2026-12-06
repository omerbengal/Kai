"""06/12/2026: the PC crashed at ~09:35, the watchdog brought main Kai back but no bot (registration,
miluim, ...) came back until 05:00. Now kai_watchdog.check_bots revives a dead bot: one notice, at most
3 attempts, one give-up alert; disabled / stopped-on-purpose / no-token bots and night mode are left alone."""
import sys

sys.path.insert(0, "D:/Kai/scripts")
import kai_bots  # noqa: E402
import kai_watchdog as W  # noqa: E402


def setup(monkeypatch, tmp_path, bots, alive=()):
    for name, cfg in bots.items():
        sd = tmp_path / name / "telegram_state"
        sd.mkdir(parents=True)
        if cfg.pop("_token", True):
            (sd / ".env").write_text("TOKEN=x")
        cfg.setdefault("title", name.upper())
        cfg["state_dir"] = str(sd)
        cfg["home"] = str(tmp_path / name)
    monkeypatch.setattr(W, "BOT_WATCH_FILE", str(tmp_path / "bot_watch.json"))
    monkeypatch.setattr(kai_bots, "HELD_OFF_DIR", str(tmp_path / "held"))
    monkeypatch.setattr(kai_bots, "load_config", lambda *a, **k: bots)
    alive_set = set(alive)
    monkeypatch.setattr(kai_bots, "bot_session_pid",
                        lambda cfg, *a, **k: 1 if cfg["home"].replace("\\", "/").split("/")[-1] in alive_set else None)
    ev = {"starts": [], "texts": [], "logs": [], "alive": alive_set}

    def fake_start(name, cfg, **kw):
        assert kw.get("run") is W._schtasks_hidden  # no console window from the hidden watchdog
        ev["starts"].append(name)
        return f"{name}: up"
    monkeypatch.setattr(kai_bots, "start_bot", fake_start)
    monkeypatch.setattr(W, "send_telegram", lambda t: ev["texts"].append(t))
    monkeypatch.setattr(W, "log_to_db", lambda a, d: ev["logs"].append(a))
    return ev


def test_alive_bots_untouched(monkeypatch, tmp_path):
    ev = setup(monkeypatch, tmp_path, {"registration": {}, "miluim": {}}, alive=("registration", "miluim"))
    W.check_bots(now_ts=1000)
    assert ev["starts"] == [] and ev["texts"] == []


def test_dead_bots_restarted_with_one_notice(monkeypatch, tmp_path):
    ev = setup(monkeypatch, tmp_path, {"registration": {}, "miluim": {}, "jobs": {}}, alive=("jobs",))
    W.check_bots(now_ts=1000)
    assert ev["starts"] == ["registration", "miluim"]
    assert len(ev["texts"]) == 1 and "REGISTRATION" in ev["texts"][0] and "MILUIM" in ev["texts"][0]
    assert ev["texts"][0].startswith("\u200f")


def test_no_second_try_while_booting_then_recovery_notice(monkeypatch, tmp_path):
    ev = setup(monkeypatch, tmp_path, {"registration": {}})
    W.check_bots(now_ts=1000)
    W.check_bots(now_ts=1000 + 120)          # next watchdog cycle, still inside the boot grace
    assert ev["starts"] == ["registration"]
    ev["alive"].add("registration")
    W.check_bots(now_ts=1000 + 240)
    assert "חזר לפעול" in ev["texts"][-1] and "bot_restart_success" in ev["logs"]
    W.check_bots(now_ts=1000 + 360)
    assert len(ev["texts"]) == 2             # no repeat once it is back


def test_three_attempts_then_one_alert(monkeypatch, tmp_path):
    ev = setup(monkeypatch, tmp_path, {"registration": {}})
    for i in range(8):
        W.check_bots(now_ts=1000 + i * W.BOT_LOCK_TTL)
    assert ev["starts"] == ["registration"] * W.MAX_RESTART_ATTEMPTS
    assert len(ev["texts"]) == 2             # the first notice + ONE give-up alert
    assert "הפסקתי לנסות" in ev["texts"][-1]


def test_disabled_held_off_and_tokenless_bots_stay_off(monkeypatch, tmp_path):
    ev = setup(monkeypatch, tmp_path, {"a": {"enabled": False}, "b": {}, "c": {"_token": False}})
    kai_bots.set_held_off("b", True)
    W.check_bots(now_ts=1000)
    assert ev["starts"] == [] and ev["texts"] == []
    kai_bots.set_held_off("b", False)
    W.check_bots(now_ts=1000)
    assert ev["starts"] == ["b"]


def test_start_all_skips_held_off_but_single_start_forces(monkeypatch, tmp_path):
    monkeypatch.setattr(kai_bots, "HELD_OFF_DIR", str(tmp_path / "held"))
    sd = tmp_path / "st"
    sd.mkdir()
    (sd / ".env").write_text("x")
    cfg = {"state_dir": str(sd), "task": "T"}
    kai_bots.set_held_off("b", True)
    assert "on purpose" in kai_bots.start_bot("b", cfg, dry_run=True)
    assert "would" in kai_bots.start_bot("b", cfg, dry_run=True, force=True)


def test_night_mode_never_touches_bots(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(W.night_mode, "should_stand_down", lambda *a, **k: True)
    monkeypatch.setattr(W, "check_bots", lambda *a, **k: calls.append(1))
    for name in ("DOWN_FILE", "LOCK_FILE", "ATTEMPTS_FILE", "GAVE_UP_FILE", "BOT_WATCH_FILE"):
        monkeypatch.setattr(W, name, str(tmp_path / name.lower()))
    W.main()
    assert calls == []


def test_unknown_process_state_never_touches_bots(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(W.night_mode, "should_stand_down", lambda *a, **k: False)
    for fn in ("check_reaction_channel", "check_telegram_patch", "check_low_memory"):
        monkeypatch.setattr(W, fn, lambda: None)
    monkeypatch.setattr(W, "claude_state", lambda: None)
    monkeypatch.setattr(W, "log_to_db", lambda a, d: None)
    monkeypatch.setattr(W, "check_bots", lambda *a, **k: calls.append(1))
    W.main()
    assert calls == []
