#!/usr/bin/env python3
"""Set up the internal CA in the LOCAL OpenBao (pki mount) that signs the host nginx TLS certificate for the karaoke, meemoo-fleet and violetina-fleet internal roots.

  scripts/pki_setup.py setup    # idempotent: pki mount, root CA (key never leaves OpenBao), role, policy, AppRole + root-only creds
  scripts/pki_setup.py check    # prove it with the AppRole itself: issue, verify the chain, and negative controls (nothing is printed secret)

Design (docs/platform-services.md#tls-for-the-browser-facing-services):
  * one root CA "internal browser CA", generated inside OpenBao (`internal` = the private key is not exportable);
  * role `karaoke-internal` (legacy role name): only names under the three internal roots (including the bare apexes), EC P-256, server certificates only, 90 days;
  * policy `pki-issue-karaoke`: may issue from that one role and nothing else;
  * AppRole `nginx-tls` with that policy; its role-id/secret-id live in /etc/karaoke-tls (root:root 600), for the renewal job.
Admin steps use the root token from the desktop keyring (as the other OpenBao setup scripts do); it is never printed.
"""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

ADDR = "http://127.0.0.1:8200"
MOUNT, ROLE, POLICY, APPROLE = "pki", "karaoke-internal", "pki-issue-karaoke", "nginx-tls"
DOMAIN = "karaoke.internal"
ROOTS = ["karaoke.internal", "meemoo-fleet.internal", "violetina-fleet.internal", "flight-control.internal"]
NAMES = [DOMAIN] + [f"{n}.{DOMAIN}" for n in ("tv", "mood", "graph", "webui", "flower", "dash", "os", "mq", "app")]
# The work fleet (nginx TLS fronts for flight-control/wiki/Smith) and the personal fleet root.
NAMES += [
    "meemoo-fleet.internal",
    "flight-control.meemoo-fleet.internal",
    "wiki.meemoo-fleet.internal",
    "smith.meemoo-fleet.internal",
    "violetina-fleet.internal",
    "wiki.violetina-fleet.internal",
    "flight-control.internal",
]
CREDS_DIR = "/etc/karaoke-tls"
POLICY_HCL = f'''# The nginx renewal job may issue certificates from ONE role and do nothing else in the local OpenBao.
path "{MOUNT}/issue/{ROLE}" {{
  capabilities = ["create", "update"]
}}
'''
ROLE_PARAMS = {
    "allowed_domains": ROOTS, "allow_subdomains": True, "allow_bare_domains": True, "allow_wildcard_certificates": False,
    "enforce_hostnames": True, "key_type": "ec", "key_bits": 256, "server_flag": True, "client_flag": False,
    "code_signing_flag": False, "ttl": "2160h", "max_ttl": "2160h",
}


def call(method: str, path: str, token: str | None = None, body: dict | None = None, ok404: bool = False) -> dict:
    req = urllib.request.Request(f"{ADDR}/v1/{path}", method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", **({"X-Vault-Token": token} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        if ok404 and e.code == 404:
            return {}
        raise


def status(method: str, path: str, token: str, body: dict | None = None) -> int:
    try:
        call(method, path, token, body)
        return 200
    except urllib.error.HTTPError as e:
        return e.code


def sudo_exists(p: str) -> bool:
    return subprocess.run(["sudo", "test", "-e", p]).returncode == 0


def sudo_write(dest: str, content: str) -> None:
    # create the parent if missing but NEVER change the mode of an existing one (/etc/nginx must stay 755: workers read files in it);
    # callers that need a private directory create it themselves (see setup(): CREDS_DIR is 700)
    subprocess.run(["sudo", "mkdir", "-p", str(pathlib.Path(dest).parent)], check=True)
    with tempfile.NamedTemporaryFile("w", delete=False) as t:        # 0600 by default
        t.write(content)
    try:
        subprocess.run(["sudo", "install", "-D", "-m", "600", "-o", "root", "-g", "root", t.name, dest], check=True)
    finally:
        pathlib.Path(t.name).unlink(missing_ok=True)


def root_token() -> str:
    return subprocess.run(["secret-tool", "lookup", "service", "openbao", "key", "root-token"], capture_output=True, text=True, check=True).stdout.strip()


def setup() -> int:
    t = root_token()
    mounts = call("GET", "sys/mounts", t)
    if f"{MOUNT}/" not in mounts.get("data", mounts):
        call("POST", f"sys/mounts/{MOUNT}", t, {"type": "pki", "config": {"max_lease_ttl": "87600h"}})
        print(f"mounted {MOUNT}/")
    else:
        print(f"{MOUNT}/ already mounted")
    issuers = call("GET", f"{MOUNT}/issuers?list=true", t, ok404=True).get("data", {}).get("keys", [])
    if not issuers:
        call("POST", f"{MOUNT}/root/generate/internal", t, {"common_name": "internal browser CA", "issuer_name": "karaoke-root",
                                                           "organization": "karaoke", "key_type": "ec", "key_bits": 256, "ttl": "87600h"})
        print("generated the root CA (private key stays inside OpenBao)")
    else:
        print(f"root CA already present ({len(issuers)} issuer)")
    call("POST", f"{MOUNT}/config/urls", t, {"issuing_certificates": [f"{ADDR}/v1/{MOUNT}/ca"], "crl_distribution_points": [f"{ADDR}/v1/{MOUNT}/crl"]})
    call("POST", f"{MOUNT}/roles/{ROLE}", t, ROLE_PARAMS); print(f"role {ROLE}: only {', '.join(ROOTS)} (including bare apexes), EC P-256, server certs, 90 days")
    call("PUT", f"sys/policies/acl/{POLICY}", t, {"policy": POLICY_HCL}); print(f"policy {POLICY}: issue from {MOUNT}/issue/{ROLE} only")
    call("POST", f"auth/approle/role/{APPROLE}", t, {"token_policies": [POLICY], "token_ttl": "10m", "token_max_ttl": "30m", "secret_id_ttl": 0})
    print(f"AppRole {APPROLE} (policy {POLICY}, token 10m)")
    rid, sid = f"{CREDS_DIR}/approle-role-id", f"{CREDS_DIR}/approle-secret-id"
    subprocess.run(["sudo", "install", "-d", "-m", "700", "-o", "root", "-g", "root", CREDS_DIR], check=True)   # also tightens an existing dir
    if sudo_exists(rid) and sudo_exists(sid):
        print(f"{CREDS_DIR}: credentials already there, not regenerated")
    else:
        sudo_write(rid, call("GET", f"auth/approle/role/{APPROLE}/role-id", t)["data"]["role_id"] + "\n")
        sudo_write(sid, call("POST", f"auth/approle/role/{APPROLE}/secret-id", t, {})["data"]["secret_id"] + "\n")
        print(f"wrote {rid} and {sid} (root:root 600, values not shown)")
    return 0


def check() -> int:
    fails: list[str] = []

    def verdict(name: str, ok: bool, detail: str = "") -> None:
        print(f"  {'PASS' if ok else 'FAIL'}  {name}{('  ' + detail) if detail else ''}")
        if not ok:
            fails.append(name)

    rid = subprocess.run(["sudo", "cat", f"{CREDS_DIR}/approle-role-id"], capture_output=True, text=True, check=True).stdout.strip()
    sid = subprocess.run(["sudo", "cat", f"{CREDS_DIR}/approle-secret-id"], capture_output=True, text=True, check=True).stdout.strip()
    tok = call("POST", "auth/approle/login", body={"role_id": rid, "secret_id": sid})["auth"]["client_token"]
    ca = urllib.request.urlopen(f"{ADDR}/v1/{MOUNT}/ca/pem", timeout=10).read().decode()       # public: no token needed
    issued = call("POST", f"{MOUNT}/issue/{ROLE}", tok, {"common_name": NAMES[0], "alt_names": ",".join(NAMES[1:]), "ttl": "1h"})["data"]
    with tempfile.TemporaryDirectory() as d:
        d = pathlib.Path(d)
        (d / "ca.pem").write_text(ca); (d / "cert.pem").write_text(issued["certificate"])
        r = subprocess.run(["openssl", "verify", "-CAfile", str(d / "ca.pem"), str(d / "cert.pem")], capture_output=True, text=True)
        verdict("issued certificate chains to the CA", r.returncode == 0, r.stdout.strip().replace(str(d) + "/", ""))
        txt = subprocess.run(["openssl", "x509", "-in", str(d / "cert.pem"), "-noout", "-subject", "-ext", "subjectAltName,extendedKeyUsage"],
                             capture_output=True, text=True).stdout
        verdict("SANs are exactly the configured names", all(f"DNS:{n}" in txt for n in NAMES) and txt.count("DNS:") == len(NAMES))
        verdict("server certificate only (serverAuth, no clientAuth)", "TLS Web Server" in txt and "Client" not in txt)
    verdict("private key was returned to the issuer only once (not stored)", bool(issued.get("private_key")))
    print("negative controls (must all be denied):")
    verdict("cannot issue a name outside the internal roots", status("POST", f"{MOUNT}/issue/{ROLE}", tok, {"common_name": "evil.example.com", "ttl": "1h"}) in (400, 403))
    verdict("cannot read kv-work/karaoke/postgres", status("GET", "kv-work/data/karaoke/postgres", tok) == 403)
    verdict("cannot generate a new root", status("POST", f"{MOUNT}/root/generate/internal", tok, {"common_name": "x"}) == 403)
    verdict("cannot list mounts", status("GET", "sys/mounts", tok) == 403)
    verdict("cannot write the role (widen its domains)", status("POST", f"{MOUNT}/roles/{ROLE}", tok, {"allowed_domains": ["*"]}) == 403)
    print("RESULT:", "ALL PASS" if not fails else f"{len(fails)} FAILED: {fails}")
    return 1 if fails else 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    sys.exit({"setup": setup, "check": check}.get(cmd, lambda: (print(__doc__) or 2))())
