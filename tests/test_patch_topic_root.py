"""Topic-root reply is not a mention (01/12/2026, Omer msgs 23481 / 23486, topic 7819).

Main Kai creates the domain bots' topics, so every plain message in such a topic carries
reply_to_message = the topic's creation message "from" main, and the plugin's isMentioned()
delivered it to main (and typed in the topic). Runs on a COPY of the installed server.ts.
"""
import json
import os
import re
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import patch_telegram_plugin as p  # noqa: E402

BUN = os.path.expanduser(r"~\.bun\bin\bun.exe")


def _unpatched():
    files = p.find_server_files()
    if not files:
        pytest.skip("no installed server.ts")
    content = open(files[0], encoding="utf-8").read()
    if p.TOPIC_ROOT_MARKER in content:   # undo it so the test always exercises the patch
        content = content.replace(p.TOPIC_ROOT_PATCH, p.TOPIC_ROOT_ANCHOR, 1)
    return content


def test_patch_applies_and_is_idempotent():
    content = _unpatched()
    patched = p.topic_root_patch_text(content)
    assert patched is not None and p.TOPIC_ROOT_MARKER in patched
    assert p.TOPIC_ROOT_ANCHOR not in patched
    assert p.topic_root_patch_text(patched) == patched


def test_missing_anchor_returns_none():
    assert p.topic_root_patch_text("no anchor here") is None


@pytest.mark.skipif(not os.path.exists(BUN), reason="bun not installed")
def test_patched_file_still_parses(tmp_path):
    (tmp_path / "server.ts").write_text(p.topic_root_patch_text(_unpatched()), encoding="utf-8")
    r = subprocess.run([BUN, "build", "--no-bundle", "server.ts"], cwd=str(tmp_path),
                       capture_output=True, text=True, timeout=60, encoding="utf-8", errors="replace")
    assert r.returncode == 0, r.stderr[-500:]


def _is_mentioned_src(content):
    m = re.search(r"function isMentioned\(ctx: Context, extraPatterns\?: string\[\]\): boolean \{[\s\S]*?\n\}\n",
                  content)
    assert m, "isMentioned not found"
    return m.group(0).replace("ctx: Context", "ctx: any")


@pytest.mark.skipif(not os.path.exists(BUN), reason="bun not installed")
def test_topic_root_is_not_a_mention(tmp_path):
    src = _is_mentioned_src(p.topic_root_patch_text(_unpatched()))
    main = {"username": "kai_main_bot", "is_bot": True}
    cases = {
        # plain message in a bot topic main created: reply_to = topic root (id == thread id)
        "root": {"message_id": 7825, "message_thread_id": 7819, "is_topic_message": True, "text": "נעים להכיר",
                 "reply_to_message": {"message_id": 7819, "from": main, "forum_topic_created": {"name": "x"}}},
        # a real reply to one of main's messages inside the topic: still a mention
        "real": {"message_id": 7830, "message_thread_id": 7819, "is_topic_message": True, "text": "תענה",
                 "reply_to_message": {"message_id": 7829, "from": main}},
        # reply to main in a private chat / General: still a mention
        "plain": {"message_id": 5, "text": "כן", "reply_to_message": {"message_id": 4, "from": main}},
    }
    js = ("const botUsername = 'kai_main_bot'\n" + src +
          f"const cases = {json.dumps(cases, ensure_ascii=False)}\n"
          "const out = {}\nfor (const k in cases) out[k] = isMentioned({ message: cases[k] }, [])\n"
          "console.log(JSON.stringify(out))\n")
    (tmp_path / "t.ts").write_text(js, encoding="utf-8")
    r = subprocess.run([BUN, "run", "t.ts"], cwd=str(tmp_path), capture_output=True, text=True, timeout=60,
                       encoding="utf-8")
    assert r.returncode == 0, r.stderr[-500:]
    assert json.loads(r.stdout.strip().splitlines()[-1]) == {"root": False, "real": True, "plain": True}
