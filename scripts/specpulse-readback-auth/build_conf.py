"""Builds the read-back rclone config (SP_RCLONE_CONF) from `rclone authorize` output and the offline crypt escrow.

Runs in a NETWORK-LESS container. stdin: the stdout of `rclone authorize drive <blob>` (its paste block). /escrow: the offline
escrow file (`crypt_password` and `crypt_salt`, `key: value` or `key=value`). Writes /out/rclone.conf.unverified exclusively,
mode 0600 (the caller renames it to rclone.conf only after verify_conf.py passes), and prints only names and lengths. The crypt
values are stored the way rclone stores them, obscured by `rclone obscure -` (on stdin, never argv). Obscure is reversible,
so the file is as secret as the plaintext.

The authorization's access token is NOT kept: the stored token holds the refresh token and a fixed placeholder marked expired,
so every use refreshes first, and the refresh token, which verify_conf.py checks, is the only credential in the file."""
import base64
import json
import os
import re
import subprocess
import sys

OUT = "/out/rclone.conf.unverified"
FINAL = "/out/rclone.conf"
ESCROW = "/escrow"
REMOTE = "gdrive:ailab-backups"  # the cluster's gdrive-crypt remote (kubernetes/apps/backup/backup-offsite, ADR 0010)
PLACEHOLDER, EXPIRED = "none-refresh-first", "2000-01-01T00:00:00Z"  # as verify_conf.py requires


def fail(code):
    print("FAIL " + code, flush=True)
    sys.exit(1)


def paste_block(text):
    m = re.search(r"Paste the following into your remote machine --->\s*\n(.*?)\n\s*<---End paste", text, re.S)
    if not m:
        fail("authorize-output-has-no-paste-block")
    return m.group(1).strip()


def token_of(paste):
    """The token JSON. With a config blob argument, rclone returns a blob (base64 of a JSON map holding `token`); with a
    client id and secret it returns the token JSON itself. Both are accepted; anything else refuses."""
    if paste.startswith("{"):
        tok = paste
    else:
        try:
            m = json.loads(base64.b64decode(paste + "=" * (-len(paste) % 4), validate=True))
        except Exception:
            fail("authorize-blob-undecodable")
        tok = m.get("token") if isinstance(m, dict) else None
        if not isinstance(tok, str):
            fail("authorize-blob-has-no-token")
    try:
        t = json.loads(tok)
    except Exception:
        fail("token-not-json")
    if not (isinstance(t, dict) and isinstance(t.get("refresh_token"), str) and t["refresh_token"] and t.get("access_token")):
        fail("token-has-no-refresh-token")
    return json.dumps({"access_token": PLACEHOLDER, "token_type": "Bearer", "refresh_token": t["refresh_token"],
                       "expiry": EXPIRED}, separators=(",", ":"))


def escrow(path):
    vals = {}
    with open(path, encoding="utf-8") as f:
        for ln in f.read().splitlines():
            m = re.match(r"^\s*(crypt_password|crypt_salt)\s*[:=]\s*(.*?)\s*$", ln)
            if m:
                if m.group(1) in vals:
                    fail("escrow-duplicate-" + m.group(1))
                vals[m.group(1)] = m.group(2).strip().strip("'\"")
    if not (vals.get("crypt_password") and vals.get("crypt_salt")):
        fail("escrow-incomplete")
    return vals["crypt_password"], vals["crypt_salt"]


def obscure(v):
    # exactly the value on stdin, no line end (rclone reads the first line; nothing then depends on how it trims one)
    if "\n" in v or "\r" in v:
        fail("escrow-value-has-a-line-break")
    r = subprocess.run(["rclone", "obscure", "-"], input=v.encode(), capture_output=True)
    out = r.stdout.decode().strip()
    if r.returncode != 0 or not out or v in out:
        fail("obscure-failed")
    return out


def render(token, pw_obscured, salt_obscured):
    return ("[gdrive]\ntype = drive\nscope = drive.readonly\ntoken = %s\n\n"
            "[gdrive-crypt]\ntype = crypt\nremote = %s\nfilename_encryption = standard\ndirectory_name_encryption = true\n"
            "password = %s\npassword2 = %s\n" % (token, REMOTE, pw_obscured, salt_obscured))


def main():
    if os.path.lexists(OUT) or os.path.lexists(FINAL):
        fail("readback-conf-exists")
    token = token_of(paste_block(sys.stdin.read()))
    pw, salt = escrow(ESCROW)
    conf = render(token, obscure(pw), obscure(salt))
    os.umask(0o077)
    fd = os.open(OUT, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.write(fd, conf.encode())
    os.fsync(fd)
    os.close(fd)
    print("PASS readback-conf-written (unverified): [gdrive] scope drive.readonly, the refresh token only, rclone's own"
          " OAuth client (no client_id); [gdrive-crypt] remote %s, password and password2 from the escrow (%d and %d"
          " characters), obscured" % (REMOTE, len(pw), len(salt)), flush=True)


def cli():
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001 - a message could quote the input; only the class is printed
        print("FAIL build-error (%s)" % type(e).__name__, flush=True)
        sys.exit(1)


if __name__ == "__main__":
    cli()
