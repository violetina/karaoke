#!/usr/bin/env python3
"""Basic-auth login for https://app.karaoke.internal/docs-violetina/ , kept in the local OpenBao, rendered for nginx.

  scripts/docs_auth.py setup   # idempotent: create kv-work/karaoke/docs-violetina {username,password} if missing, render the htpasswd file
  scripts/docs_auth.py render  # re-render the htpasswd file from OpenBao (after a manual password change in the OpenBao UI)
  scripts/docs_auth.py show    # print the login to YOUR terminal (never run by agents)

The password is generated here (24 random chars), stored only in OpenBao and as an apr1 hash in /etc/nginx/htpasswd-docs-violetina
(root:nginx 640). It is never printed except by `show`. Rotation = change the value in OpenBao, then `render`.
"""
from __future__ import annotations

import secrets
import string
import subprocess
import sys
import urllib.error

from pki_setup import call, root_token, sudo_write

PATH = "kv-work/data/karaoke/docs-violetina"
HTPASSWD = "/etc/nginx/htpasswd-docs-violetina"
USER = "tina"


def read(token: str) -> dict:
    try:
        return call("GET", PATH, token)["data"]["data"]
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {}
        raise


def render(creds: dict) -> None:
    h = subprocess.run(["openssl", "passwd", "-apr1", "-stdin"], input=creds["password"], capture_output=True, text=True, check=True).stdout.strip()
    sudo_write(HTPASSWD, f"{creds['username']}:{h}\n")
    subprocess.run(["sudo", "chown", "root:nginx", HTPASSWD], check=True)
    subprocess.run(["sudo", "chmod", "640", HTPASSWD], check=True)
    print(f"rendered {HTPASSWD} (root:nginx 640, apr1 hash)")


def main(cmd: str) -> int:
    t = root_token()
    creds = read(t)
    if cmd == "setup":
        if not creds.get("password"):
            alphabet = string.ascii_letters + string.digits
            creds = {"username": USER, "password": "".join(secrets.choice(alphabet) for _ in range(24))}
            call("POST", PATH, t, {"data": creds})
            print(f"created {PATH.replace('/data/', '/')} (username {USER}, 24-char password; value not shown)")
        else:
            print(f"{PATH.replace('/data/', '/')} already exists, kept")
        render(creds)
    elif cmd == "render":
        if not creds.get("password"):
            print("nothing in OpenBao yet: run setup", file=sys.stderr)
            return 1
        render(creds)
    elif cmd == "show":
        print(f"username: {creds['username']}\npassword: {creds['password']}")
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else ""))
