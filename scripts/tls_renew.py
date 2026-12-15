#!/usr/bin/env python3
"""Issue/renew the nginx certificate from the local OpenBao PKI (run as root; credentials in /etc/karaoke-tls).

  tls_renew.py          # renew only when missing or < 30 days left
  tls_renew.py --force  # issue now

Logs in with the AppRole nginx-tls (policy: issue from pki/issue/karaoke-internal only), writes key+cert atomically to /etc/nginx/tls
(key 600), then tests the nginx config and reloads nginx if it is running. A failed issue leaves the old certificate untouched.
The certificate covers the karaoke names plus the meemoo-fleet and violetina-fleet internal roots/components.
"""
import json, os, subprocess, sys, tempfile, urllib.request

ADDR, CREDS, OUT = "http://127.0.0.1:8200", "/etc/karaoke-tls", "/etc/nginx/tls"
NAMES = ["karaoke.internal", "tv.karaoke.internal", "mood.karaoke.internal", "graph.karaoke.internal",
         "webui.karaoke.internal", "flower.karaoke.internal", "dash.karaoke.internal",
         "os.karaoke.internal", "mq.karaoke.internal", "app.karaoke.internal",
         "meemoo-fleet.internal", "flight-control.meemoo-fleet.internal", "wiki.meemoo-fleet.internal",
         "smith.meemoo-fleet.internal", "violetina-fleet.internal", "wiki.violetina-fleet.internal",
         "flight-control.internal"]
RENEW_BEFORE = 30 * 86400


def api(path, body, token=None):
    req = urllib.request.Request(f"{ADDR}/v1/{path}", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", **({"X-Vault-Token": token} if token else {})})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def needs_renewal() -> bool:
    crt = f"{OUT}/karaoke.crt"
    if not os.path.exists(crt):
        return True
    if subprocess.run(["openssl", "x509", "-in", crt, "-noout", "-checkend", str(RENEW_BEFORE)]).returncode != 0:
        return True
    # a name was added to NAMES: re-issue now instead of waiting for expiry (openssl prints "does NOT match" and still exits 0)
    for n in NAMES:
        out = subprocess.run(["openssl", "x509", "-in", crt, "-noout", "-checkhost", n], capture_output=True, text=True).stdout
        if "does match" not in out:
            return True
    return False


def write_atomic(path, data, mode):
    fd, tmp = tempfile.mkstemp(dir=OUT)
    with os.fdopen(fd, "w") as f:
        f.write(data)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def main() -> int:
    if "--force" not in sys.argv and not needs_renewal():
        print("certificate still valid for more than 30 days: nothing to do")
        return 0
    rid, sid = (open(f"{CREDS}/approle-{n}").read().strip() for n in ("role-id", "secret-id"))
    tok = api("auth/approle/login", {"role_id": rid, "secret_id": sid})["auth"]["client_token"]
    d = api("pki/issue/karaoke-internal", {"common_name": NAMES[0], "alt_names": ",".join(NAMES[1:]), "ttl": "2160h"}, tok)["data"]
    os.makedirs(OUT, mode=0o755, exist_ok=True)
    chain = d["certificate"] + "\n" + "\n".join(d.get("ca_chain") or [d["issuing_ca"]]) + "\n"
    write_atomic(f"{OUT}/karaoke.key", d["private_key"] + "\n", 0o600)
    write_atomic(f"{OUT}/karaoke.crt", chain, 0o644)
    print("issued a new certificate, expires", d.get("expiration"))
    if subprocess.run(["systemctl", "is-active", "--quiet", "nginx"]).returncode == 0:
        if subprocess.run(["nginx", "-t"]).returncode != 0:
            print("nginx -t FAILED after renewal; not reloading", file=sys.stderr)
            return 1
        subprocess.run(["systemctl", "reload", "nginx"], check=True)
        print("nginx reloaded")
    return 0


if __name__ == "__main__":
    sys.exit(main())
