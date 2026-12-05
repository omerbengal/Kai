#!/usr/bin/env python
"""Secrets of the link-shortener bot, encrypted with Windows DPAPI (05/12/2026).

Only Omer's Windows user on this PC can decrypt them. The files live in D:/KaiBots/golink/secrets/
(outside every git repo); Kai-public-tools/sanitize.py decrypts them in memory so the public scanner
blocks the values anywhere they might leak.

  python golink_secrets.py status              which secrets exist (never prints a value)
  python golink_secrets.py set-token --file F  store the bot token from a file (then delete the file)
"""
import json
import os
import sys

import win32crypt

SECRETS_DIR = os.environ.get("GOLINK_SECRETS_DIR", "D:/KaiBots/golink/secrets")
CRED_FILE = "platform_cred.dpapi"     # {"user": ..., "password": ...}
TOKEN_FILE = "bot_token.dpapi"   # {"token": ...}


def _path(name):
    return os.path.join(SECRETS_DIR, name)


def save(name, data: dict):
    os.makedirs(SECRETS_DIR, exist_ok=True)
    blob = win32crypt.CryptProtectData(json.dumps(data).encode("utf-8"), "kai-golink", None, None, None, 0)
    tmp = _path(name) + ".tmp"
    with open(tmp, "wb") as f:
        f.write(blob)
    os.replace(tmp, _path(name))


def load(name) -> dict:
    with open(_path(name), "rb") as f:
        return json.loads(win32crypt.CryptUnprotectData(f.read(), None, None, None, 0)[1].decode("utf-8"))


def credentials():
    d = load(CRED_FILE)
    return d["user"], d["password"]


def bot_token():
    return load(TOKEN_FILE)["token"]


def main(argv):
    if len(argv) >= 2 and argv[1] == "status":
        for n in (CRED_FILE, TOKEN_FILE):
            print(n, "present" if os.path.exists(_path(n)) else "missing")
        return 0
    if len(argv) >= 4 and argv[1] == "set-token" and argv[2] == "--file":
        tok = open(argv[3], encoding="utf-8").read().strip()
        if ":" not in tok:
            print("not a bot token")
            return 1
        save(TOKEN_FILE, {"token": tok})
        print("token saved, bot id", tok.split(":", 1)[0])
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
