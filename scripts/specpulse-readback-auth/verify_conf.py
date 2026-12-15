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

The copy rclone reads is not the file's text but a canonical rendering of the checked values, so no difference between this
parser and rclone's (comments, continuation lines, case-insensitive JSON keys) can smuggle anything past the check.

`verify_conf.py copy <stamp>` (the read-back) verifies, then downloads gdrive-crypt:specpulse-backups/<stamp> into /out with
that copy, so the token used is the one just checked.

Exit 0: verified (and downloaded). Exit 3: Google reports another grant (another scope or client; the scope names and the
client id it reported are printed, as they are public identifiers): the caller keeps the file unused, so a misread answer
costs no second sign-in. Exit 1: anything else. Only fixed codes are printed: no token, no config text, no exception
message, no listing, no other tokeninfo field, and of rclone's errors only which known causes appeared."""
import configparser
import json
import os
import re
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
TOKEN_KEYS = {"access_token", "token_type", "refresh_token", "expiry"}
PLAIN = re.compile(r"[A-Za-z0-9._~/+-]+")  # a refresh token; an obscured crypt value is the base64url subset
OBSCURED = re.compile(r"[A-Za-z0-9_-]+")
STAMP = re.compile(r"[0-9]{8}T[0-9]{6}Z")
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
    t = token_of(g["token"])
    if t is None:
        return "token-not-json-or-duplicate-keys"
    if not isinstance(t, dict) or set(t) != TOKEN_KEYS or not all(isinstance(v, str) for v in t.values()):
        return "token-keys"  # exactly these, case-sensitively: rclone's JSON decoding matches keys case-INsensitively
    if not PLAIN.fullmatch(t["refresh_token"]):
        return "token-has-no-refresh-token"
    if t["access_token"] != PLACEHOLDER or t["expiry"] != EXPIRED or t["token_type"] != "Bearer":
        return "token-carries-an-access-token"
    if set(c) != set(CRYPT) | {"password", "password2"} or any(c[k] != v for k, v in CRYPT.items()):
        return "gdrive-crypt"
    if not (OBSCURED.fullmatch(c["password"]) and OBSCURED.fullmatch(c["password2"])):
        return "gdrive-crypt"
    return None


def _unique(pairs):
    if len({k.lower() for k, _ in pairs}) != len(pairs):
        raise ValueError("duplicate key")
    return dict(pairs)


def token_of(text):
    try:
        return json.loads(text, object_pairs_hook=_unique)
    except ValueError:
        return None


def canonical(cp):
    """The config rclone reads: rendered from the checked values only (call after shape() passed)."""
    t, c = token_of(cp.get("gdrive", "token")), dict(cp.items("gdrive-crypt"))
    tok = json.dumps({k: t[k] for k in ("access_token", "token_type", "refresh_token", "expiry")}, separators=(",", ":"))
    return ("[gdrive]\ntype = drive\nscope = drive.readonly\ntoken = %s\n\n[gdrive-crypt]\ntype = crypt\nremote = %s\n"
            "filename_encryption = standard\ndirectory_name_encryption = true\npassword = %s\npassword2 = %s\n"
            % (tok, CRYPT["remote"], c["password"], c["password2"]))


def causes(stderr):
    return ", ".join(sorted({name for pattern, name in KNOWN_RCLONE_CAUSES if pattern in (stderr or "")})) or "unrecognised"


def access_token(path):
    with open(path, encoding="utf-8") as f:
        t = json.loads(parse(f.read()).get("gdrive", "token"))
    return t.get("access_token") if isinstance(t, dict) else None


def run_rclone():
    env = dict(os.environ, RCLONE_CONFIG=COPY)
    return subprocess.run(["rclone", "lsf", "gdrive-crypt:", "--dirs-only", "--max-depth", "1"], capture_output=True, text=True,
                          env=env, timeout=300)


def _public(v):
    v = v if isinstance(v, str) else ""
    return v[:120] if re.fullmatch(r"[A-Za-z0-9._:/-]+", v) else "<%d other characters>" % len(v)


def tokeninfo(token):
    req = urllib.request.Request(TOKENINFO, data=b"", method="POST", headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def _verify(src, copy):
    with open(src, encoding="utf-8") as f:
        text = f.read()
    cp = parse(text)
    why = shape(cp)
    if why:
        print("FAIL readback-conf-not-the-readback-shape (%s)" % why)
        return 1
    fd = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(canonical(cp))
    r = run_rclone()
    if r.returncode != 0:
        print("FAIL readback-conf-cannot-list (rclone exit %d; %s)" % (r.returncode, causes(r.stderr)))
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
    if scopes != [SCOPE] or client != RCLONE_CLIENT:
        # what Google reported, so a wrong grant can be told from a misread answer: scope names and the client id are
        # public identifiers, not credentials (shown only in a fixed character set, at most 8 scopes)
        print("FAIL readback-token-grant-is-not-drive.readonly-for-rclones-client: scopes %s; client (%s) %s" % (
            ", ".join(_public(s) for s in scopes[:8]) or "none", "azp" if info.get("azp") else "aud",
            "rclone's built-in" if client == RCLONE_CLIENT else _public(client)))
        return 3
    print("PASS readback-token-scope-is-exactly-drive.readonly, client rclone's built-in")
    return 0


def verify(src=None, copy=None):
    try:
        return _verify(src or SRC, copy or COPY)
    except Exception as e:  # noqa: BLE001 - a parser's message can quote the config line; only the class is printed
        print("FAIL readback-verify-error (%s)" % type(e).__name__)
        return 1


def run_copy(stamp, out):
    env = dict(os.environ, RCLONE_CONFIG=COPY)
    return subprocess.run(["rclone", "copy", "gdrive-crypt:specpulse-backups/" + stamp, out, "--immutable"],
                          capture_output=True, text=True, env=env)


def download(stamp, out="/out"):
    """The read-back: verify, then download with the verified copy; rclone's output is never printed (it can name decrypted
    objects), only a fixed code."""
    if not STAMP.fullmatch(stamp or ""):
        print("FAIL bad-stamp")
        return 1
    rc = verify()
    if rc:
        return rc
    try:
        r = run_copy(stamp, out)
    except Exception as e:  # noqa: BLE001 - only the class is printed
        print("FAIL readback-download-error (%s)" % type(e).__name__)
        return 1
    if r.returncode != 0:
        print("FAIL readback-download-failed (rclone exit %d; %s)" % (r.returncode, causes(r.stderr)))
        return 1
    print("PASS readback-downloaded")
    return 0


def main(argv):
    if not argv:
        return verify()
    if len(argv) == 2 and argv[0] == "copy":
        return download(argv[1])
    print("FAIL usage (verify_conf.py [copy <stamp>])")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
