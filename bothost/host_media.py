"""Media of the bot host (06/12/2026, Omer msg 23650): voice transcription and a per-chat file sandbox.

Every file a user sends is saved under D:/KaiBots/bothost/sandbox/<bot>/<chat_id>/, and the session reads files
ONLY through safe_path(): the resolved real path must stay inside that chat's folder (no "..", no absolute or
drive paths, no links pointing out), so a bot can never read D:/Kai, another chat's files or anything else.

Voice / audio: D:/Kai/scripts/transcribe.py is called as a subprocess (local Hebrew ASR, then Groq) with
--no_ack_lookup, so it never touches main Kai's Telegram messages.
"""
import base64
import json
import os
import re
import subprocess
import urllib.request
import uuid
import zipfile

import host_core as core

TRANSCRIBE = "D:/Kai/scripts/transcribe.py"
TRANSCRIBE_PY = r"C:\Users\Omer\AppData\Local\Programs\Python\Python39\python.exe"
MAX_DOWNLOAD = 20 * 2**20            # the Bot API's own getFile limit
MAX_TEXT = 30_000
TEXT_EXT = {".txt", ".md", ".csv", ".json", ".log", ".py", ".html", ".xml", ".yaml", ".yml", ".ini", ".tsv"}
IMAGE_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
              ".gif": "image/gif"}


class SandboxError(ValueError):
    pass


def sandbox_dir(bot, chat_id):
    d = os.path.join(core.DATA, "sandbox", bot, str(chat_id))
    os.makedirs(d, exist_ok=True)
    return d


def safe_path(base, name):
    """The file `name` inside `base`, or SandboxError. Enforced in code, not by the prompt."""
    name = (name or "").strip().strip('"').strip("'")
    if not name or "\x00" in name:
        raise SandboxError("empty name")
    if os.path.isabs(name) or re.match(r"^[A-Za-z]:", name) or name.startswith(("\\\\", "//", "~")):
        raise SandboxError("absolute paths are not allowed")
    if any(part == ".." for part in re.split(r"[\\/]+", name)):
        raise SandboxError("'..' is not allowed")
    root = os.path.realpath(base)
    p = os.path.realpath(os.path.join(root, name))
    if os.path.commonpath([root, p]) != root or p == root:
        raise SandboxError("outside the sandbox")
    return p


def safe_name(name):
    keep = "".join(c for c in (name or "") if c.isalnum() or c in "._- ").strip(" .")
    return keep[:80] or "file"


def download(tg, file_id, dest_dir, name):
    f = tg.call("getFile", file_id=file_id)
    if (f.get("file_size") or 0) > MAX_DOWNLOAD:
        raise ValueError("file too large")
    path = os.path.join(dest_dir, f"{uuid.uuid4().hex[:6]}_{safe_name(name)}")
    url = tg.base.replace("/bot", "/file/bot", 1) + f["file_path"]
    with urllib.request.urlopen(url, timeout=120) as r, open(path, "wb") as out:
        out.write(r.read(MAX_DOWNLOAD + 1))
    return path


def transcribe(path, runner=subprocess.run):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TELEGRAM", "CLAUDECODE"))}
    env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    r = runner([TRANSCRIBE_PY, TRANSCRIBE, path, "--no_ack_lookup"], capture_output=True, text=True,
               encoding="utf-8", timeout=180, env=env, stdin=subprocess.DEVNULL)
    text = (r.stdout or "").strip().splitlines()
    return text[-1].strip() if r.returncode == 0 and text else ""


def attachments(msg):
    """[(kind, file_id, name)] of a Telegram message."""
    out = []
    if msg.get("photo"):
        out.append(("photo", msg["photo"][-1]["file_id"], f"photo_{msg['message_id']}.jpg"))
    if msg.get("document"):
        d = msg["document"]
        out.append(("document", d["file_id"], d.get("file_name") or "document"))
    if msg.get("voice"):
        out.append(("voice", msg["voice"]["file_id"], f"voice_{msg['message_id']}.oga"))
    if msg.get("audio"):
        a = msg["audio"]
        out.append(("audio", a["file_id"], a.get("file_name") or f"audio_{msg['message_id']}.mp3"))
    return out


def read_content(path, page=None):
    """("text", str) | ("image", b64, mime) | ("unsupported", reason)."""
    ext = os.path.splitext(path)[1].lower()
    if ext in IMAGE_MIME:
        with open(path, "rb") as f:
            data = f.read()
        if len(data) > 5 * 2**20:
            return ("unsupported", "image larger than 5MB")
        return ("image", base64.b64encode(data).decode(), IMAGE_MIME[ext])
    if ext == ".pdf":
        return ("text", pdf_text(path, page))
    if ext == ".docx":
        with zipfile.ZipFile(path) as z:
            xml = z.read("word/document.xml").decode("utf-8", "replace")
        xml = re.sub(r"</w:p>", "\n", xml)
        return ("text", re.sub(r"<[^>]+>", "", xml)[:MAX_TEXT])
    if ext in TEXT_EXT:
        with open(path, encoding="utf-8", errors="replace") as f:
            return ("text", f.read(MAX_TEXT))
    return ("unsupported", f"{ext or 'no extension'} files cannot be read")


def pdf_text(path, page=None, max_pages=30):
    from pypdf import PdfReader
    r = PdfReader(path)
    n = len(r.pages)
    pages = [int(page) - 1] if page else range(min(n, max_pages))
    parts = []
    for i in pages:
        if 0 <= i < n:
            parts.append(f"--- page {i + 1}/{n} ---\n" + (r.pages[i].extract_text() or ""))
    return "\n".join(parts)[:MAX_TEXT] or "(no extractable text - maybe a scanned PDF)"


def list_files(base):
    out = []
    for n in sorted(os.listdir(base)):
        p = os.path.join(base, n)
        if os.path.isfile(p):
            out.append({"name": n, "kb": round(os.path.getsize(p) / 1024, 1)})
    return json.dumps(out, ensure_ascii=False)
