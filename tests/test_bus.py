"""bots/bus.py - the request bus between Kai bots (multi-bot stage 2, 05/11/2026)."""
import json
import os
import sys
import tempfile

sys.path.insert(0, "D:/Kai/bots")
sys.path.insert(0, "D:/Kai/scripts")
import bus  # noqa: E402
import kai_bots  # noqa: E402
import wa  # noqa: E402

CFG = {"bots": {
    "miluim": {"title": "קאי מילואים", "home": "x", "caps": [], "group_id": "-1", "topics": ["2"],
               "wa_policy": {"read": ["staff"], "send": ["staff"]}},
    "whatsapp": {"title": "קאי וואטסאפ", "home": "y", "caps": ["whatsapp", "contacts_owner"], "group_id": "-1",
                 "topics": ["121"], "wa_policy": {"read": ["*"], "send": ["*"]}},
}, "wa_aliases": {"staff": "111@g.us", "other": "222@g.us"}}


class FakeWa:
    sent = []

    @staticmethod
    def read(chat, limit=50, since_hours=None):
        return {"chat": "צוות", "messages": [{"from": "דנה", "text": "שלום"}]}

    @staticmethod
    def search(q, chat=None, limit=30):
        return {"count": 0}

    @staticmethod
    def send(chat, text):
        FakeWa.sent.append((chat, text))
        return {"sent": True}

    @staticmethod
    def verify_sent(chat, text):
        return {"verified": True, "chars": len(text)}


def setup(monkeypatch, tmp_path):
    cfgp = tmp_path / "bots.json"
    cfgp.write_text(json.dumps(CFG, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(kai_bots, "CONFIG", str(cfgp))
    monkeypatch.setattr(bus, "bots", lambda config_path=None: kai_bots.load_config(str(cfgp)))
    monkeypatch.setattr(wa, "aliases", lambda config_path=None: CFG["wa_aliases"])
    monkeypatch.setattr(wa, "resolve_chat", lambda chat, *a, **k: (CFG["wa_aliases"].get(chat, chat), "שם " + chat))
    posts = []
    monkeypatch.setattr(bus, "POST", lambda b, text, silent=True: posts.append((b, text.lstrip("\u200f"))))
    monkeypatch.delenv("KAI_BOT", raising=False)
    FakeWa.sent = []
    return str(tmp_path / "bus.db"), posts


def test_domain_bot_is_refused_whatsapp_goes_through_general(monkeypatch, tmp_path):
    """06/11/2026 (Omer msgs 358 / 361): no hidden bus for other bots. A bot without the whatsapp cap asks
    the WhatsApp bot by tagging it in General (bot_tg.py ask); the bus refuses it, reads and sends alike."""
    db, posts = setup(monkeypatch, tmp_path)
    for kind, payload in (("wa_read", {"chat": "staff"}), ("wa_search", {"query": "x", "chat": "staff"}),
                          ("wa_send", {"chat": "staff", "text": "היי"})):
        with __import__("pytest").raises(bus.BusError) as e:
            bus.create("miluim", kind, payload, "x", db)
        assert "General" in str(e.value) and "ask" in str(e.value)
    assert posts == [] and FakeWa.sent == []


def test_send_needs_hook_approval_by_omer(monkeypatch, tmp_path):
    db, posts = setup(monkeypatch, tmp_path)
    rid, _ = bus.create("whatsapp", "wa_send", {"chat": "staff", "text": "היי"}, "הודעה לצוות", db)
    assert bus.serve_once(db, FakeWa) == 0 and FakeWa.sent == []   # draft: nothing happens
    stranger = (f'<channel source="plugin:telegram:telegram" chat_id="-1" message_id="9" user_id="123" '
                f'callback_data="busok:{rid}">[callback: busok:{rid}]</channel>')
    assert "refused" in bus.approve_hook("whatsapp", stranger, db)[0]
    omer = stranger.replace('user_id="123"', f'user_id="{bus.OMER_ID}"')
    assert "refused" in bus.approve_hook("miluim", omer, db)[0]       # not miluim's request
    assert bus.serve_once(db, FakeWa) == 0 and FakeWa.sent == []
    assert "approved" in bus.approve_hook("whatsapp", omer, db)[0]
    assert bus.serve_once(db, FakeWa) == 1 and FakeWa.sent == [("111@g.us", "היי")]
    out = bus.wait(rid, "whatsapp", 5, db, sleep=lambda s: None)
    assert out["status"] == "done" and posts == []


def test_cancel_button(monkeypatch, tmp_path):
    db, posts = setup(monkeypatch, tmp_path)
    rid, _ = bus.create("whatsapp", "wa_send", {"chat": "staff", "text": "היי"}, "x", db)
    cb = (f'<channel source="plugin:telegram:telegram" chat_id="-1" message_id="9" user_id="{bus.OMER_ID}" '
          f'callback_data="busno:{rid}">[callback]</channel>')
    assert "cancelled" in bus.approve_hook("whatsapp", cb, db)[0]
    assert bus.serve_once(db, FakeWa) == 0 and FakeWa.sent == []


def test_own_capability_has_no_handoff_posts(monkeypatch, tmp_path):
    db, posts = setup(monkeypatch, tmp_path)
    rid, _ = bus.create("whatsapp", "wa_read", {"chat": "other"}, "x", db)
    bus.serve_once(db, FakeWa)
    assert bus.wait(rid, "whatsapp", 5, db, sleep=lambda s: None)["status"] == "done"
    assert posts == []


def test_failure_is_reported(monkeypatch, tmp_path):
    db, posts = setup(monkeypatch, tmp_path)

    class Broken(FakeWa):
        @staticmethod
        def read(*a, **k):
            raise RuntimeError("bridge down")
    rid, _ = bus.create("whatsapp", "wa_read", {"chat": "staff"}, "y", db)
    bus.serve_once(db, Broken)
    out = bus.wait(rid, "whatsapp", 5, db, sleep=lambda s: None)
    assert out["status"] == "failed" and "bridge down" in out["error"]


def test_caller_identity_from_env(monkeypatch, tmp_path):
    setup(monkeypatch, tmp_path)
    monkeypatch.setenv("KAI_BOT", "miluim")
    try:
        bus.check_caller("whatsapp")
        assert False
    except bus.BusError:
        pass
    bus.check_caller("miluim")


def test_signature_added_once():
    assert wa.with_signature("היי").endswith(wa.SIGNATURE)
    assert wa.with_signature(wa.with_signature("היי")).count(wa.SIGNATURE) == 1


# --- wa_send_media (07/11/2026, spec msg 840: images with captions) -----------------------------------------

class FakeWaMedia(FakeWa):
    media = []
    fail_at = None

    @staticmethod
    def send_media(chat, path, caption="", sign=True):
        if FakeWaMedia.fail_at is not None and len(FakeWaMedia.media) == FakeWaMedia.fail_at:
            raise wa.WaError("bridge refused")
        FakeWaMedia.media.append((chat, os.path.basename(path), caption, sign))
        return {"sent": True, "file": os.path.basename(path)}


def _imgs(tmp_path, n):
    out = []
    for i in range(n):
        p = tmp_path / f"shot{i}.png"
        p.write_bytes(b"\x89PNG")
        out.append(str(p))
    return out


def _approve(rid, db):
    omer = (f'<channel source="plugin:telegram:telegram" chat_id="-1" message_id="9" user_id="{bus.OMER_ID}" '
            f'callback_data="busok:{rid}">[callback: busok:{rid}]</channel>')
    assert "approved" in bus.approve_hook("whatsapp", omer, db)[0]


def test_media_send_in_order_signature_only_on_last(monkeypatch, tmp_path):
    db, posts = setup(monkeypatch, tmp_path)
    FakeWaMedia.media, FakeWaMedia.fail_at = [], None
    files = _imgs(tmp_path, 3)
    items = [{"file": f, "caption": f"כיתוב {i}"} for i, f in enumerate(files)]
    rid, p = bus.create("whatsapp", "wa_send_media", {"chat": "staff", "items": items}, "3 תמונות", db)
    assert [os.path.isabs(i["file"]) for i in p["items"]] == [True] * 3
    assert bus.serve_once(db, FakeWaMedia) == 0 and FakeWaMedia.media == []   # draft until Omer's button
    _approve(rid, db)
    assert bus.serve_once(db, FakeWaMedia) == 1
    assert FakeWaMedia.media == [("111@g.us", "shot0.png", "כיתוב 0", False),
                                 ("111@g.us", "shot1.png", "כיתוב 1", False),
                                 ("111@g.us", "shot2.png", "כיתוב 2", True)]
    out = bus.wait(rid, "whatsapp", 5, db, sleep=lambda s: None)
    assert out["status"] == "done" and out["result"]["count"] == 3


def test_media_partial_failure_reports_k_of_n_no_retry(monkeypatch, tmp_path):
    db, posts = setup(monkeypatch, tmp_path)
    FakeWaMedia.media, FakeWaMedia.fail_at = [], 1
    items = [{"file": f, "caption": "x"} for f in _imgs(tmp_path, 3)]
    rid, _ = bus.create("whatsapp", "wa_send_media", {"chat": "staff", "items": items}, "s", db)
    _approve(rid, db)
    bus.serve_once(db, FakeWaMedia)
    out = bus.wait(rid, "whatsapp", 5, db, sleep=lambda s: None)
    assert out["status"] == "failed" and "נשלחו 1 מתוך 3" in out["error"]
    assert bus.serve_once(db, FakeWaMedia) == 0 and len(FakeWaMedia.media) == 1   # never retried


def test_media_validation(monkeypatch, tmp_path):
    db, posts = setup(monkeypatch, tmp_path)
    import pytest
    prog = tmp_path / "run.exe"
    prog.write_bytes(b"MZ")
    for items in ([], [{"file": str(tmp_path / "missing.png")}], [{"file": str(prog)}],
                  [{"file": f} for f in _imgs(tmp_path, 11)]):
        with pytest.raises(bus.BusError):
            bus.create("whatsapp", "wa_send_media", {"chat": "staff", "items": items}, "s", db)
    with pytest.raises(bus.BusError):   # the policy still applies to images
        bus.create("miluim", "wa_send_media", {"chat": "other", "items": [{"file": _imgs(tmp_path, 1)[0]}]}, "s", db)


def test_media_needs_approval_even_if_status_forced(monkeypatch, tmp_path):
    db, posts = setup(monkeypatch, tmp_path)
    FakeWaMedia.media, FakeWaMedia.fail_at = [], None
    rid, _ = bus.create("whatsapp", "wa_send_media",
                        {"chat": "staff", "items": [{"file": _imgs(tmp_path, 1)[0]}]}, "s", db)
    c = bus.conn(db)
    c.execute("UPDATE requests SET status='new' WHERE id=?", (rid,))   # no approval_id
    c.commit()
    bus.serve_once(db, FakeWaMedia)
    assert FakeWaMedia.media == []


def test_parse_media_args():
    a = ["bus.py", "draft", "--file", "a.png", "--caption", "א", "--file", "b.png", "--caption", "ב"]
    assert bus.parse_media_args(a) == [{"file": "a.png", "caption": "א"}, {"file": "b.png", "caption": "ב"}]
    assert bus.parse_media_args(["draft", "--file", "a.png", "--text", "כיתוב"]) == [{"file": "a.png",
                                                                                       "caption": "כיתוב"}]


def test_wa_send_media_payload(tmp_path):
    img = tmp_path / "x.jpg"
    img.write_bytes(b"jpg")
    seen = {}

    class Resp:
        def read(self):
            return b'{"success": true, "message": "ok"}'

    def opener(req, timeout):
        seen["body"], seen["timeout"] = json.loads(req.data.decode("utf-8")), timeout
        return Resp()

    out = wa.send_media("1@g.us", str(img), "שלום", sign=True, opener=opener)
    assert out["sent"] and seen["timeout"] == 60
    assert seen["body"]["media_path"] == os.path.abspath(str(img))
    assert seen["body"]["message"] == "שלום\n" + wa.SIGNATURE
    wa.send_media("1@g.us", str(img), "שלום", sign=False, opener=opener)
    assert seen["body"]["message"] == "שלום"
    wa.send_media("1@g.us", str(img), "", sign=True, opener=opener)
    assert seen["body"]["message"] == wa.SIGNATURE


# 08/11/2026 (Tal, Vienna plan): a quote inside --text split the shell argument, 468 of 2109 chars went out,
# and the bot still reported "נשלחה".
def test_draft_refuses_text_split_by_shell_quotes():
    import pytest
    # what `--text "...לחפש "דירת מלון" עם מטבחון"` turns into in argv
    argv = ["bus.py", "draft", "--from", "whatsapp", "--chat", "tal", "--text", "לבישול בחדר: לחפש דירת",
            "מלון", "עם מטבחון", "--summary", "x"]
    with pytest.raises(bus.BusError) as e:
        bus.check_draft_argv(argv)
    assert "--text-file" in str(e.value)
    bus.check_draft_argv(["bus.py", "draft", "--from", "whatsapp", "--chat", "tal", "--text", "a b", "--summary", "x"])
    bus.check_draft_argv(["bus.py", "draft", "--from", "w", "--chat", "c", "--file", "a.png", "--caption", "x",
                          "--file", "b.png", "--caption", "y", "--summary", "s"])


def test_draft_text_file_keeps_long_text_with_quotes(monkeypatch, tmp_path, capsys):
    db, posts = setup(monkeypatch, tmp_path)
    monkeypatch.setattr(bus, "BUS_DB", db)
    monkeypatch.setenv("KAI_BOT", "whatsapp")
    long_text = ("לבישול בחדר: לחפש \"דירת מלון\" עם מטבחון.\n\n" + "שורה ארוכה של תוכנית 'וינה' 🇦🇹\n" * 120).strip()
    f = tmp_path / "plan.txt"
    f.write_text(long_text, encoding="utf-8")
    bus.main(["bus.py", "draft", "--from", "whatsapp", "--chat", "staff", "--text-file", str(f), "--summary", "x"])
    out = json.loads(capsys.readouterr().out)
    assert out["text"] == long_text and out["chars"] == len(long_text) > 3000
    c = bus.conn(db)
    assert json.loads(c.execute("SELECT payload_json FROM requests").fetchone()[0])["text"] == long_text


def test_partial_send_is_failed_not_done(monkeypatch, tmp_path):
    db, posts = setup(monkeypatch, tmp_path)

    class Truncated(FakeWa):
        @staticmethod
        def verify_sent(chat, text):
            raise wa.WaError("post-send check failed: WhatsApp holds 488 chars, approved text is 2130 chars")

    rid, _ = bus.create("whatsapp", "wa_send", {"chat": "staff", "text": "היי"}, "x", db)
    c = bus.conn(db)
    c.execute("UPDATE requests SET status='new', approval_id='t' WHERE id=?", (rid,))
    c.commit()
    bus.serve_once(db, Truncated)
    row = c.execute("SELECT status, error FROM requests WHERE id=?", (rid,)).fetchone()
    assert row["status"] == "failed" and "488" in row["error"]


def test_wa_verify_sent_compares_whole_text(tmp_path):
    import sqlite3
    import pytest
    p = tmp_path / "m.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE messages (id TEXT, chat_jid TEXT, content TEXT, timestamp TEXT, is_from_me BOOLEAN)")
    full = "תוכנית מלאה\n" * 50
    c.execute("INSERT INTO messages VALUES ('1','<email>',?, '2026-11-08 16:48', 1)",
              (wa.with_signature(full[:400]),))
    c.commit()
    with pytest.raises(wa.WaError) as e:
        wa.verify_sent("9@g.us", full, db_path=str(p), tries=2, sleep=lambda s: None)
    c.execute("UPDATE messages SET chat_jid='9@g.us'")
    c.commit()
    with pytest.raises(wa.WaError):
        wa.verify_sent("9@g.us", full, db_path=str(p), tries=1, sleep=lambda s: None)
    c.execute("INSERT INTO messages VALUES ('2','9@g.us',?, '2026-11-08 16:49', 1)", (wa.with_signature(full),))
    c.commit()
    assert wa.verify_sent("9@g.us", full, db_path=str(p), tries=1, sleep=lambda s: None)["verified"]


def test_read_name_rule_dvyomi_read_only(monkeypatch, tmp_path):
    """11/11/2026 (Omer msg 1815): miluim may READ any chat whose name contains 'ערב-חברים' (any spelling),
    never send by that rule; other names stay refused."""
    setup(monkeypatch, tmp_path)
    cfg = json.loads(json.dumps(CFG))
    cfg["bots"]["miluim"]["wa_policy"]["read_name_contains"] = ["ערב-חברים"]
    cfgp = tmp_path / "bots2.json"
    cfgp.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(bus, "bots", lambda config_path=None: kai_bots.load_config(str(cfgp)))
    for name in ("ערב חברים מפקדים ובנות זוג: 12-13.11", "ערב-חברים 14-15", "ערב־חברים", "מחזור ערבחברים"):
        assert bus.allowed("miluim", "wa_read", "999@g.us", chat_name=name), name
        assert bus.allowed("miluim", "wa_search", "999@g.us", chat_name=name), name
        assert not bus.allowed("miluim", "wa_send", "999@g.us", chat_name=name), name
    for name in ("נשות המגדים", "יומי", "דו שבועי"):
        assert not bus.allowed("miluim", "wa_read", "999@g.us", chat_name=name), name
    # no name passed: the current name is looked up
    monkeypatch.setattr(wa, "resolve_chat", lambda chat, *a, **k: (chat, "ערב חברים מפקדים"))
    assert bus.allowed("miluim", "wa_read", "999@g.us")
    # whatsapp ("*") and fixed aliases unchanged
    assert bus.allowed("miluim", "wa_send", "111@g.us")
    assert not bus.allowed("trading", "wa_read", "999@g.us", chat_name="ערב חברים")


# --- documents (13/11/2026, Omer: "לשלוח קבצים לוואטסאפ"; an xlsx with a Hebrew file name) -------------------

def test_document_draft_needs_button_then_sends_as_document(monkeypatch, tmp_path):
    db, posts = setup(monkeypatch, tmp_path)
    FakeWaMedia.media, FakeWaMedia.fail_at = [], None
    xlsx = tmp_path / "רשימת_נרשמים_13.11.xlsx"
    xlsx.write_bytes(b"PK\x03\x04" + b"x" * 3000)
    rid, p = bus.create("whatsapp", "wa_send_media",
                        {"chat": "staff", "items": [{"file": str(xlsx), "caption": "מצרף את האקסל 🙏🏻"}]}, "xlsx", db)
    it = p["items"][0]
    assert it["kind"] == "document" and it["name"] == xlsx.name and it["size_kb"] >= 3
    assert bus.serve_once(db, FakeWaMedia) == 0 and FakeWaMedia.media == []   # draft until Omer's button
    _approve(rid, db)
    assert bus.serve_once(db, FakeWaMedia) == 1
    assert FakeWaMedia.media == [("111@g.us", xlsx.name, "מצרף את האקסל 🙏🏻", True)]


def test_mixed_image_and_document_kinds(monkeypatch, tmp_path):
    db, posts = setup(monkeypatch, tmp_path)
    pdf = tmp_path / "plan.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    rid, p = bus.create("whatsapp", "wa_send_media",
                        {"chat": "staff", "items": [{"file": _imgs(tmp_path, 1)[0]}, {"file": str(pdf)}]}, "s", db)
    assert [i["kind"] for i in p["items"]] == ["image", "document"]


def test_check_media_refuses_programs_secrets_empty_and_no_ext(tmp_path):
    import pytest
    bad = {"a.bat": b"echo", "b.ps1": b"x", "k.pem": b"x", "google_token_docs.json": b"{}",
           "my_api_key.txt": b"x", "empty.xlsx": b"", "noext": b"x"}
    for name, data in bad.items():
        f = tmp_path / name
        f.write_bytes(data)
        with pytest.raises(wa.WaError):
            wa.check_media(str(f))
    for name in ("r.xlsx", "r.csv", "r.docx", "r.pdf", "r.zip", "r.txt"):
        f = tmp_path / name
        f.write_bytes(b"data")
        assert wa.check_media(str(f)) == os.path.abspath(str(f)) and wa.media_kind(f) == "document"


def test_check_media_size_limit(monkeypatch, tmp_path):
    import pytest
    f = tmp_path / "big.pdf"
    f.write_bytes(b"x" * 2048)
    monkeypatch.setattr(wa, "MAX_FILE_MB", 0.001)
    with pytest.raises(wa.WaError):
        wa.check_media(str(f))


def test_wa_send_document_payload(tmp_path):
    doc = tmp_path / "רשימה.xlsx"
    doc.write_bytes(b"PK")
    seen = {}

    class Resp:
        def read(self):
            return b'{"success": true, "message": "ok"}'

    def opener(req, timeout):
        seen["body"], seen["timeout"] = json.loads(req.data.decode("utf-8")), timeout
        return Resp()

    out = wa.send_media("1@g.us", str(doc), "כיתוב", sign=True, opener=opener)
    assert out["kind"] == "document" and out["file"] == "רשימה.xlsx"
    assert seen["body"]["media_path"] == os.path.abspath(str(doc)) and seen["timeout"] >= 60


def _auto_cfg(monkeypatch, tmp_path, auto):
    cfg = json.loads(json.dumps(CFG))
    cfg["bots"]["miluim"]["wa_policy"]["scheduled_auto_send"] = auto
    cfg["bots"]["miluim"]["wa_policy"]["send"] = ["staff", "other"]
    cfgp = tmp_path / "bots.json"
    cfgp.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(bus, "bots", lambda config_path=None: kai_bots.load_config(str(cfgp)))


def test_scheduled_send_goes_out_without_button(monkeypatch, tmp_path):
    """18/12/2026 (Omer): a scheduled task's update to an approved group is sent with no button."""
    db, posts = setup(monkeypatch, tmp_path)
    _auto_cfg(monkeypatch, tmp_path, ["staff"])
    sid, name = bus.schedule("miluim", "staff", "עדכון 08:00\nשורה \"עם מרכאות\"", db)
    rid = bus.send_scheduled("whatsapp", sid, "עדכון", db)
    assert bus.serve_once(db, FakeWa) == 1
    assert FakeWa.sent == [("111@g.us", "עדכון 08:00\nשורה \"עם מרכאות\"")]
    assert bus.wait(rid, "whatsapp", 5, db, sleep=lambda s: None)["status"] == "done"
    with __import__("pytest").raises(bus.BusError):   # one use only
        bus.send_scheduled("whatsapp", sid, "x", db)


def test_scheduled_refused_for_unlisted_chat_bot_session_and_non_owner(monkeypatch, tmp_path):
    pytest = __import__("pytest")
    db, posts = setup(monkeypatch, tmp_path)
    _auto_cfg(monkeypatch, tmp_path, ["staff"])
    with pytest.raises(bus.BusError):                 # "other" is on send, not on scheduled_auto_send
        bus.schedule("miluim", "other", "היי", db)
    monkeypatch.setenv("KAI_BOT", "miluim")
    with pytest.raises(bus.BusError):                 # a model in a bot session cannot register
        bus.schedule("miluim", "staff", "היי", db)
    monkeypatch.delenv("KAI_BOT")
    sid, _ = bus.schedule("miluim", "staff", "היי", db)
    with pytest.raises(bus.BusError):                 # only the WhatsApp owner sends it
        bus.send_scheduled("miluim", sid, "x", db)
    _auto_cfg(monkeypatch, tmp_path, [])              # Omer removed the group meanwhile
    with pytest.raises(bus.BusError):
        bus.send_scheduled("whatsapp", sid, "x", db)
    assert FakeWa.sent == []


def test_scheduled_too_old_is_refused(monkeypatch, tmp_path):
    db, posts = setup(monkeypatch, tmp_path)
    _auto_cfg(monkeypatch, tmp_path, ["staff"])
    sid, _ = bus.schedule("miluim", "staff", "היי", db)
    c = bus.conn(db)
    c.execute("UPDATE scheduled SET created_at=datetime('now','-2 hours') WHERE id=?", (sid,))
    c.commit()
    with __import__("pytest").raises(bus.BusError):
        bus.send_scheduled("whatsapp", sid, "x", db)
