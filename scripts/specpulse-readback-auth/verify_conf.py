"""Verifies a read-back rclone config (scripts/specpulse-readback-auth.sh), on a tmpfs COPY of it, never the file itself:

1. the copy's access token is marked expired, so rclone must use the REFRESH token (an expired or revoked grant fails here);
2. `rclone lsf gdrive-crypt:` must list the DECRYPTED `velero/` folder (the account and the crypt values are right);
3. the refreshed access token must differ from the old one (the refresh really happened);
4. Google's tokeninfo, asked by POST with the token in the Authorization header (never in a URL), must report the scope as
   exactly drive.readonly and the client as rclone's built-in one.

Exit 0: verified. Exit 3: the grant itself is wrong (another scope or client): the caller deletes the file, and the owner revokes
the grant. Exit 1: anything else (network, revoked or expired grant, wrong crypt values). Nothing secret is printed: no token,
no listing, no tokeninfo body; rclone's last error line is printed with anything token-shaped removed."""
import configparser
import json
import os
import re
import shutil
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


def redact(text):
    text = re.sub(r"ya29\.[A-Za-z0-9._-]+", "<access-token>", text)
    text = re.sub(r"1//[A-Za-z0-9._-]+", "<refresh-token>", text)
    return re.sub(r"(?i)(token|code|secret)([\"'=: ]+)[A-Za-z0-9._/-]{16,}", r"\1\2<redacted>", text)[:240]


def access_token(path):
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(path)
    return json.loads(cp.get("gdrive", "token"))["access_token"], cp


def run_rclone():
    env = dict(os.environ, RCLONE_CONFIG=COPY)
    return subprocess.run(["rclone", "lsf", "gdrive-crypt:", "--dirs-only", "--max-depth", "1"], capture_output=True, text=True,
                          env=env, timeout=300)


def tokeninfo(token):
    req = urllib.request.Request(TOKENINFO, data=b"", method="POST", headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def verify(src=None, copy=None):
    src, copy = src or SRC, copy or COPY
    shutil.copyfile(src, copy)
    os.chmod(copy, 0o600)
    old, cp = access_token(copy)
    t = json.loads(cp.get("gdrive", "token"))
    t["expiry"] = EXPIRED
    cp.set("gdrive", "token", json.dumps(t, separators=(",", ":")))
    with open(copy, "w") as f:
        cp.write(f)
    r = run_rclone()
    if r.returncode != 0:
        last = (r.stderr.strip().splitlines() or ["(no output)"])[-1]
        print("FAIL readback-conf-cannot-list (rclone exit %d: %s)" % (r.returncode, redact(last)))
        return 1
    if "velero/" not in r.stdout.splitlines():
        print("FAIL readback-conf-crypt-or-account-mismatch (the decrypted listing has no velero/)")
        return 1
    print("PASS readback-conf-lists-the-decrypted-backups (velero/ present; %d folders)" % len(r.stdout.splitlines()))
    new, _ = access_token(copy)
    if not new or new == old:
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
    scopes = sorted(str(info.get("scope", "")).split())
    client = info.get("azp") or info.get("aud")
    if scopes != [SCOPE]:
        print("FAIL readback-token-scope-is-not-exactly-drive.readonly %s" % scopes)
        return 3
    if client != RCLONE_CLIENT:
        print("FAIL readback-token-client-is-not-rclones-built-in-client")
        return 3
    print("PASS readback-token-scope-is-exactly-drive.readonly, client rclone's built-in")
    return 0


if __name__ == "__main__":
    sys.exit(verify())
