"""Verifies a read-back rclone config (scripts/specpulse-readback-auth.sh, and `just sp-backup-readback`, which runs this in the
container that then downloads), on a tmpfs COPY of it, never the file itself:

1. the file must have exactly the shape build_conf.py writes: rclone's built-in client (no client_id, client_secret or service
   account), scope drive.readonly, the gdrive-crypt remote over gdrive:ailab-backups, and a token that carries NO usable
   access token (a fixed placeholder, expired), so the refresh token is the only credential in it;
2. `rclone lsf gdrive-crypt:` must therefore refresh through the refresh token (an expired or revoked grant fails here) and
   list the DECRYPTED `velero/` folder (the account and the crypt values are right);
3. the refreshed access token must be a new one (the refresh really happened); rclone writes it back to the copy;
4. Google's tokeninfo, asked by POST with that token in the Authorization header (never in a URL), must report the scope as
   exactly drive.readonly and the client as rclone's built-in one.

A caller that goes on to use the copy (RCLONE_CONFIG=/tmp/rc.conf) uses the token that was just checked.

Exit 0: verified. Exit 3: the grant itself is wrong (another scope or client): the caller deletes the file, and the owner revokes
the grant. Exit 1: anything else. Only fixed codes are printed: no token, no config text, no exception message, no listing, no
tokeninfo body, and of rclone's errors only which known causes appeared."""
import configparser
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

SRC = "/c/rclone.conf"
COPY = "/tmp/rc.conf"
TOKENINFO = "https://oauth2.googleapis.com/tokeninfo"
SCOPE = "https://www.googleapis.com/auth/drive.readonly"
RCLONE_CLIENT = "202264815644.apps.googleusercontent.com"  # rclone's built-in Drive client (the config sets no client_id)
EXPIRED = "2000-01-01T00:00:00Z"
PLACEHOLDER = "none-refresh-first"  # the stored "access token": not a credential; with EXPIRED, rclone refreshes before use
CRYPT = {"type": "crypt", "remote": "gdrive:ailab-backups", "filename_encryption": "standard",
         "directory_name_encryption": "true"}
KNOWN_RCLONE_CAUSES = (("invalid_grant", "invalid_grant"), ("invalid_client", "invalid_client"),
                       ("unauthorized_client", "unauthorized_client"), ("access_denied", "access_denied"),
                       ("insufficientPermissions", "insufficientPermissions"), ("rateLimitExceeded", "rateLimitExceeded"),
                       ("directory not found", "directory-not-found"), ("certificate", "certificate"),
                       ("dial tcp", "network"), ("no such host", "network"), ("network is unreachable", "network"),
                       ("i/o timeout", "network"), ("connection refused", "network"))


def parse(text):
    cp = configparser.ConfigParser(interpolation=None, strict=True)
    cp.optionxform = str  # rclone's keys are case-sensitive: a `Client_ID` must not pass as something else
    cp.read_string(text)
    return cp


def shape(cp):
    """None, or the name of the first way the config differs from what build_conf.py writes (names only, never values)."""
    if cp.defaults() or cp.sections() != ["gdrive", "gdrive-crypt"]:
        return "sections"
    g, c = dict(cp.items("gdrive")), dict(cp.items("gdrive-crypt"))
    if set(g) != {"type", "scope", "token"}:  # a client id or secret, a service account: not rclone's own client
        return "gdrive-keys"
    if (g["type"], g["scope"]) != ("drive", "drive.readonly"):
        return "gdrive-type-or-scope"
    try:
        t = json.loads(g["token"])
    except ValueError:
        return "token-not-json"
    if not isinstance(t, dict) or not isinstance(t.get("refresh_token"), str) or not t["refresh_token"]:
        return "token-has-no-refresh-token"
    if t.get("access_token") != PLACEHOLDER or t.get("expiry") != EXPIRED:
        return "token-carries-an-access-token"
    if set(c) != set(CRYPT) | {"password", "password2"} or any(c[k] != v for k, v in CRYPT.items()):
        return "gdrive-crypt"
    if not (c["password"] and c["password2"]):
        return "gdrive-crypt"
    return None


def access_token(path):
    with open(path, encoding="utf-8") as f:
        t = json.loads(parse(f.read()).get("gdrive", "token"))
    return t.get("access_token") if isinstance(t, dict) else None


def run_rclone():
    env = dict(os.environ, RCLONE_CONFIG=COPY)
    return subprocess.run(["rclone", "lsf", "gdrive-crypt:", "--dirs-only", "--max-depth", "1"], capture_output=True, text=True,
                          env=env, timeout=300)


def tokeninfo(token):
    req = urllib.request.Request(TOKENINFO, data=b"", method="POST", headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def _verify(src, copy):
    with open(src, encoding="utf-8") as f:
        text = f.read()
    why = shape(parse(text))
    if why:
        print("FAIL readback-conf-not-the-readback-shape (%s)" % why)
        return 1
    fd = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    r = run_rclone()
    if r.returncode != 0:
        causes = sorted({name for pattern, name in KNOWN_RCLONE_CAUSES if pattern in (r.stderr or "")}) or ["unrecognised"]
        print("FAIL readback-conf-cannot-list (rclone exit %d; %s)" % (r.returncode, ", ".join(causes)))
        return 1
    if "velero/" not in r.stdout.splitlines():
        print("FAIL readback-conf-crypt-or-account-mismatch (the decrypted listing has no velero/)")
        return 1
    print("PASS readback-conf-lists-the-decrypted-backups (velero/ present; %d folders)" % len(r.stdout.splitlines()))
    new = access_token(copy)
    if not isinstance(new, str) or not new or new == PLACEHOLDER:
        print("FAIL readback-token-not-refreshed (the refresh token was not exercised)")
        return 1
    print("PASS readback-refresh-token-works")
    try:
        info = tokeninfo(new)
    except urllib.error.HTTPError as e:
        print("FAIL readback-tokeninfo-http-%d" % e.code)
        return 1
    except Exception as e:  # noqa: BLE001 - only the class is printed
        print("FAIL readback-tokeninfo-unreachable (%s)" % type(e).__name__)
        return 1
    if not isinstance(info, dict):
        print("FAIL readback-tokeninfo-unexpected")
        return 1
    scopes = sorted(str(info.get("scope", "")).split())
    client = info.get("azp") or info.get("aud")
    if scopes != [SCOPE]:
        print("FAIL readback-token-scope-is-not-exactly-drive.readonly (%d scopes)" % len(scopes))
        return 3
    if client != RCLONE_CLIENT:
        print("FAIL readback-token-client-is-not-rclones-built-in-client")
        return 3
    print("PASS readback-token-scope-is-exactly-drive.readonly, client rclone's built-in")
    return 0


def verify(src=None, copy=None):
    try:
        return _verify(src or SRC, copy or COPY)
    except Exception as e:  # noqa: BLE001 - a parser's message can quote the config line; only the class is printed
        print("FAIL readback-verify-error (%s)" % type(e).__name__)
        return 1


if __name__ == "__main__":
    sys.exit(verify())
