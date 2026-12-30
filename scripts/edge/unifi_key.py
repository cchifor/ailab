#!/usr/bin/env python3
"""The UniFi controller API key, read with a scoped OpenBao login (owner decision 2026-12-26).

    python3 scripts/edge/unifi_key.py check            # prove the login: names, lengths and HTTP statuses only
    python3 scripts/edge/unifi_key.py run -- CMD ...   # run CMD with UNIFI_API_KEY in its environment
    python3 scripts/edge/unifi_key.py put-guest-wifi [--field NAME] [--dry-run]
                                                       # store the guest Wi-Fi passphrase, read from stdin (one
                                                       # line) or a prompt that does not echo; field names only

fetch(), which scripts/edge/gateway.py calls:
  1. mints a 10-minute token for the ServiceAccount openbao-clients/home-net-unifi with the audience
     openbao-home-net-unifi (`kubectl --context admin@ai create token`; the token arrives on kubectl's stdout);
  2. logs in to OpenBao's kubernetes auth method as role home-net-unifi over the LAN NodePort, with TLS verified
     against the ailab root CA for openbao.lan.chifor.me (that name is not in the LAN DNS, so each control-plane IP
     is tried in turn, as scripts/relay-image-sign.py does);
  3. reads af/data/estate/unifi and keeps its one field, api_token.
The login gives a 15-minute batch token with two policies and no other: home-net-unifi-read, `read` on that one
path, and home-net-unifi-guest-wifi, `read` and `update` on af/data/estate/unifi-guest-wifi, the copy of the guest
Wi-Fi passphrase that put_guest_wifi() keeps current
(kubernetes/apps/infrastructure/security/openbao/home-net-unifi-provision-job.yaml). Neither token, the key nor a
passphrase is printed, written to a file or put on a command line; errors carry statuses, field names and OpenBao's
error text only. This replaces the workstation's use of the breakglass token for the UniFi key
(docs/runbooks/openbao-estate-credentials.md, "The UniFi key from the workstation").
"""
from __future__ import annotations

import argparse
import getpass
import http.client
import json
import os
import pathlib
import re
import socket
import ssl
import subprocess
import sys
import warnings

ROOT = pathlib.Path(__file__).resolve().parents[2]
KUBE_CONTEXT = "admin@ai"
NAMESPACE = "openbao-clients"
SERVICE_ACCOUNT = "home-net-unifi"
AUDIENCE = "openbao-home-net-unifi"
ROLE = "home-net-unifi"
POLICY = "home-net-unifi-read"
WIFI_POLICY = "home-net-unifi-guest-wifi"
POLICIES = sorted((POLICY, WIFI_POLICY))  # the login's token carries these two and no other
SECRET_PATH = "af/data/estate/unifi"
FIELD = "api_token"
WIFI_PATH = "af/data/estate/unifi-guest-wifi"
# A field whose name holds one of these is the passphrase, when exactly one does; otherwise --field names it.
PASSPHRASE_NAMES = ("passphrase", "password", "psk")
JWT_DURATION = "10m"  # the TokenRequest API's minimum
TOKEN_TTL = 900  # seconds: the role's token_ttl and token_max_ttl
# The LAN NodePort (openbao-lan.yaml).
OPENBAO_NAME = "openbao.lan.chifor.me"
OPENBAO_PORT = 30820
# Home first, then Infra (C2, docs/runbooks/infra-zone-move.md): the Home ones go once the last CP has left Home.
OPENBAO_IPS = ("192.168.0.41", "192.168.0.42", "192.168.0.43", "192.168.2.41", "192.168.2.42", "192.168.2.43")
OPENBAO_CA = ROOT / "ansible" / "roles" / "openbao_agent" / "files" / "ailab-root-ca.crt"

# What the check expects the token to be refused (403). Neither probe that is not a read can change anything, even
# where a drifted policy allows it, as test-home-net-unifi-provision.sh shows against a real server: the write's
# check-and-set version is one no document reaches (KV v2 writes only at the current version, 0 for no document, so
# cas=0 would create a document removed after the read), and OpenBao answers 400 to a check-and-set mismatch; and
# the check sends these only with a batch token (check()'s gate), and OpenBao refuses any token creation by a batch
# token (400).
WRITE_PROBE = {"options": {"cas": 2 ** 53 - 1}, "data": {"probe": "x"}}
DENIED = (
    ("GET", "af/data/estate/proxmox", None),
    ("GET", "af/data/estate/wifi", None),
    ("GET", "af/metadata/estate/unifi", None),
    ("LIST", "af/metadata/estate", None),
    ("POST", SECRET_PATH, WRITE_PROBE),
    ("GET", "af/metadata/estate/unifi-guest-wifi", None),
    ("GET", "sys/policy", None),
    ("GET", "sys/auth", None),
    ("GET", "sys/mounts", None),
    ("GET", f"auth/kubernetes/role/{ROLE}", None),
    ("GET", "auth/token/lookup-self", None),
    ("POST", "auth/token/create", {}),
)

_JWT = re.compile(r"eyJ[\w-]*\.[\w-]*\.[\w-]*")


class UnifiKeyError(Exception):
    pass


def _scrub(text: str) -> str:
    """Error text from kubectl or OpenBao on one bounded line, with anything shaped like a JWT taken out."""
    return " ".join(_JWT.sub("<jwt>", text).split())[:300]


def mint_jwt(audience: str | None = AUDIENCE) -> str:
    """A 10-minute ServiceAccount token from kubectl's stdout, for `audience` (None: the API server's own)."""
    argv = ["kubectl", "--context", KUBE_CONTEXT, "-n", NAMESPACE, "create", "token", SERVICE_ACCOUNT,
            f"--duration={JWT_DURATION}"]
    if audience:
        argv.append(f"--audience={audience}")
    try:
        p = subprocess.run(argv, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        raise UnifiKeyError(f"kubectl create token: {type(e).__name__}") from None
    if p.returncode != 0:
        raise UnifiKeyError(f"kubectl create token exited {p.returncode}: "
                            f"{_scrub(p.stderr.decode(errors='replace'))}")
    jwt = p.stdout.decode(errors="replace").strip()
    if not re.fullmatch(r"eyJ[\w-]*\.[\w-]+\.[\w-]+", jwt):
        raise UnifiKeyError("kubectl create token returned no JWT")
    return jwt


def _tls_context() -> ssl.SSLContext:
    """A context that trusts the ailab root CA alone and checks the name. A CA file that is missing or does not load
    is an UnifiKeyError, so gateway.py goes on to the SOPS seeds; verification is never relaxed instead."""
    try:
        return ssl.create_default_context(cafile=str(OPENBAO_CA))
    except (OSError, ValueError) as e:  # ssl.SSLError is an OSError
        raise UnifiKeyError(f"the ailab root CA {OPENBAO_CA} does not load: {type(e).__name__}") from None


class _PinnedHTTPS(http.client.HTTPSConnection):
    """An HTTPS connection to one control-plane IP that verifies the certificate for OPENBAO_NAME. Building one
    raises UnifiKeyError if the CA does not load."""

    def __init__(self, ip: str):
        super().__init__(OPENBAO_NAME, OPENBAO_PORT, timeout=30, context=_tls_context())
        self._ip = ip

    def connect(self):
        self.sock = self._context.wrap_socket(socket.create_connection((self._ip, OPENBAO_PORT), 10),
                                              server_hostname=OPENBAO_NAME)


def openbao_ip() -> str:
    """The first control-plane IP whose NodePort completes a verified TLS handshake."""
    for ip in OPENBAO_IPS:
        c = _PinnedHTTPS(ip)  # a CA that does not load is an UnifiKeyError here: no IP could verify without it
        try:
            c.connect()
            return ip
        except OSError:  # ssl.SSLError included: a certificate that does not verify is no answer
            continue
        finally:
            c.close()
    raise UnifiKeyError(f"no control-plane IP answers OpenBao's LAN NodePort {OPENBAO_PORT} with a verified "
                        "certificate")


def request(ip: str, method: str, path: str, token: str | None = None, body=None):
    """(HTTP status, JSON payload or None) of one OpenBao API call. A transport failure (the CA, the connection, TLS
    or the HTTP exchange) is an UnifiKeyError."""
    headers = {"Accept": "application/json"}
    if token:
        headers["X-Vault-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    c = None
    try:
        c = _PinnedHTTPS(ip)
        c.request(method, "/v1/" + path, body=data, headers=headers)
        r = c.getresponse()
        status, raw = r.status, r.read()
    except (OSError, http.client.HTTPException) as e:  # IncompleteRead, BadStatusLine, LineTooLong, ...
        raise UnifiKeyError(f"OpenBao {method} {path}: {type(e).__name__}") from None
    finally:
        if c is not None:
            c.close()
    try:
        return status, (json.loads(raw) if raw else None)
    except ValueError:
        return status, None


def _hide(text: str, values) -> str:
    """`text` with each value taken out, as it came and with its whitespace collapsed, the longest form first: a
    value inside another, taken out first, would leave the rest of the longer one in the text."""
    forms = {form for value in values if isinstance(value, str) for form in (value, " ".join(value.split()))}
    for form in sorted(forms - {""}, key=len, reverse=True):
        text = text.replace(form, "<value>")
    return text


def _errors(payload, hide=()) -> str:
    """OpenBao's error text on one bounded line. Each value in `hide` is taken out first (_hide()), BEFORE
    _scrub() collapses and cuts the text, so no form or prefix of it is left."""
    errors = payload.get("errors") if isinstance(payload, dict) else None
    if not (isinstance(errors, list) and errors):
        return "no error text"
    return _scrub(_hide("; ".join(map(str, errors)), hide))


def _document(payload):
    """The KV v2 document's fields, or None."""
    outer = payload.get("data") if isinstance(payload, dict) else None
    inner = outer.get("data") if isinstance(outer, dict) else None
    return inner if isinstance(inner, dict) else None


def _key(document) -> str | None:
    """The document's api_token, stripped, if it is a string that is not empty once stripped; else None. read_key()
    and check() both take the key by this rule, so a check that passes means that fetch() works."""
    value = document.get(FIELD) if isinstance(document, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def _shape(document: dict) -> str:
    """What check() prints about the field: the key's length, or why it is no key. Never the value."""
    if FIELD not in document:
        return "absent"
    key = _key(document)
    if key is not None:
        return f"{len(key)} characters"
    value = document[FIELD]
    return "empty" if isinstance(value, str) else f"not a string ({type(value).__name__})"


def login(ip: str, jwt: str) -> dict:
    """The `auth` block of a kubernetes-auth login as ROLE."""
    status, payload = request(ip, "POST", "auth/kubernetes/login", body={"role": ROLE, "jwt": jwt})
    auth = payload.get("auth") if isinstance(payload, dict) else None
    if status != 200 or not isinstance(auth, dict) or not auth.get("client_token"):
        raise UnifiKeyError(f"login as role {ROLE} answered {status}: {_errors(payload)}")
    return auth


def read_key(ip: str, token: str) -> str:
    status, payload = request(ip, "GET", SECRET_PATH, token=token)
    document = _document(payload)
    if status != 200 or document is None:
        raise UnifiKeyError(f"GET {SECRET_PATH} answered {status}: {_errors(payload)}")
    value = _key(document)
    if value is None:
        raise UnifiKeyError(f"{SECRET_PATH} has no {FIELD}; its fields: {sorted(document)}")
    return value


def fetch() -> str:
    """The UniFi API key. Every failure is an UnifiKeyError whose text holds no credential."""
    jwt = mint_jwt()
    ip = openbao_ip()
    return read_key(ip, login(ip, jwt)["client_token"])


def _version(payload):
    """The KV v2 version of a read or a write answer, if it is a positive int; else None."""
    data = payload.get("data") if isinstance(payload, dict) else None
    meta = data.get("metadata") if isinstance(data, dict) else None
    version = meta.get("version") if isinstance(meta, dict) else None
    return version if type(version) is int and version > 0 else None


def passphrase_invalid(value) -> str | None:
    """Why `value` cannot be a WPA2/WPA3 passphrase (8 to 63 printable ASCII characters), or None if it can."""
    if not isinstance(value, str):
        return "not a string"
    if "\n" in value or "\r" in value:
        return "more than one line"
    if not 8 <= len(value) <= 63:
        return "not 8 to 63 characters long"
    if not all(" " <= c <= "~" for c in value):
        return "not printable ASCII alone"
    return None


def passphrase_field(document: dict, field: str | None = None) -> str:
    """The field put_guest_wifi() writes: `field`, which must exist and be passphrase-like, else the one field
    whose name holds one of PASSPHRASE_NAMES. --field only picks among passphrase-like fields: the secret never
    lands in a field such as `ssid`, which readers of the document treat as plain. Errors name fields, never
    values."""
    names = sorted(document)
    if field is not None:
        if field not in document:  # the name given is not repeated: a passphrase put there by mistake stays unshown
            raise UnifiKeyError(f"{WIFI_PATH} has no field of the name given with --field, and none is created; "
                                f"its fields: {names}")
        if not any(p in field.lower() for p in PASSPHRASE_NAMES):
            raise UnifiKeyError(f"--field names {field}, whose name holds none of {list(PASSPHRASE_NAMES)}: it picks "
                                f"only among passphrase-like fields, so nothing is written; its fields: {names}")
        return field
    found = [n for n in names if any(p in n.lower() for p in PASSPHRASE_NAMES)]
    if len(found) != 1:
        raise UnifiKeyError(f"{WIFI_PATH} has {len(found)} passphrase-like fields {found} among {names}: "
                            "name the one to write with --field NAME")
    return found[0]


def _not_found(payload) -> str:
    """What a 404 on the guest document means. KV v2 answers 404 for a document that is not there, and also for one
    whose current version is soft-deleted or destroyed, with that version's metadata."""
    data = payload.get("data") if isinstance(payload, dict) else None
    meta = data.get("metadata") if isinstance(data, dict) else None
    if isinstance(meta, dict):
        version = meta.get("version") if isinstance(meta.get("version"), int) else "N"
        if meta.get("destroyed") is True:
            return (f"its current version {version} is destroyed: the owner writes the document again with their own "
                    "login")
        if meta.get("deletion_time"):
            return (f"its current version {version} is deleted, not gone: the owner undeletes it with their own login "
                    f"(bao kv undelete -mount=af -versions={version} estate/unifi-guest-wifi); this login cannot")
    return ("the document is gone, after a vault wipe: the owner re-creates it once with their own login; this login "
            "cannot create it")


def _guest_document(ip: str, token: str, hide=(), hints=True):
    """(fields, version) of the guest Wi-Fi document. A 403 is what the login gets before the provision Job has
    given the role home-net-unifi-guest-wifi; a 404, a document gone or a current version deleted (_not_found()).
    `hints` False: no such reading, for a read after a write, where neither applies."""
    status, payload = request(ip, "GET", WIFI_PATH, token=token)
    document, version = _document(payload), _version(payload)
    if status != 200 or document is None or version is None:
        hint = ""
        if hints and status == 403:
            hint = (" (has the provision Job run since home-net-unifi-guest-wifi merged? Until it has, the login "
                    "carries home-net-unifi-read alone)")
        elif hints and status == 404:
            hint = f" ({_not_found(payload)})"
        raise UnifiKeyError(f"GET {WIFI_PATH} answered {status}: {_errors(payload, hide)}{hint}")
    return document, version


def put_guest_wifi(passphrase: str | None, field: str | None = None, dry_run: bool = False, out=None) -> str:
    """Store the guest Wi-Fi passphrase in af/estate/unifi-guest-wifi with the scoped login: read the document,
    print its field NAMES, write `passphrase` into the passphrase field (passphrase_field()) and every other field
    back unchanged, as a check-and-set on the version read, then read it back and compare. Returns "written",
    "unchanged" (it already held that value: nothing is sent) or "dry run" (nothing is written; no passphrase is
    needed). Nothing prints or raises a value: only names, versions, statuses and booleans."""
    out = out or sys.stdout
    hidden = []  # values to take out of any error text
    try:
        if not dry_run:
            why = passphrase_invalid(passphrase)
            if why:
                raise UnifiKeyError(f"the passphrase is {why}; nothing was sent")
            hidden.append(passphrase)
        ip = openbao_ip()
        token = login(ip, mint_jwt())["client_token"]
        document, version = _guest_document(ip, token, hidden)
        print(f"{WIFI_PATH}: version {version}, fields {sorted(document)}", file=out)
        name = passphrase_field(document, field)
        if isinstance(document[name], str) and document[name]:
            hidden.append(document[name])
        if dry_run:
            print(f"dry run: would write field {name} as a check-and-set on version {version}; nothing written",
                  file=out)
            return "dry run"
        if document[name] == passphrase:
            print(f"field {name} already holds this passphrase; nothing written", file=out)
            return "unchanged"
        wanted = dict(document, **{name: passphrase})
        status, payload = request(ip, "POST", WIFI_PATH, token=token,
                                  body={"options": {"cas": version}, "data": wanted})
        data = payload.get("data") if isinstance(payload, dict) else None
        if status != 200:  # refused: OpenBao wrote nothing
            raise UnifiKeyError(f"POST {WIFI_PATH} as a check-and-set on version {version} answered {status}: "
                                f"{_errors(payload, hidden)}; nothing was changed")
        if not isinstance(data, dict) or data.get("version") != version + 1:
            raise UnifiKeyError(f"POST {WIFI_PATH} as a check-and-set on version {version} answered 200 without "
                                f"version {version + 1}: whether it wrote is not known; run put-guest-wifi --dry-run "
                                "to see the document's version")
        try:
            after, after_version = _guest_document(ip, token, hidden, hints=False)
        except UnifiKeyError as e:
            raise UnifiKeyError(f"the write landed as version {version + 1} (OpenBao answered 200 with it); only the "
                                f"read-back failed, so the stored value is not compared: {e}") from None
        others = sorted(n for n in wanted if n != name)
        if after_version != version + 1 or after != wanted:
            raise UnifiKeyError(f"{WIFI_PATH} does not read back as written: version {after_version} (wanted "
                                f"{version + 1}), field {name} matches: {after.get(name) == passphrase}, fields "
                                f"{sorted(after)} (wanted {sorted(wanted)})")
        print(f"written: version {after_version}; field {name} holds the new passphrase and the other fields "
              f"{others} are unchanged (compared, not shown)", file=out)
        return "written"
    except UnifiKeyError as e:  # a second pass over the whole text: login and transport errors included
        raise UnifiKeyError(_hide(str(e), hidden)) from None


def _is_terminal(stdin) -> bool:
    """Whether to prompt: stdin is a terminal, and on Windows a real console. Windows reports isatty() for any
    character device, the NUL device included, where getpass would wait on the console for ever."""
    if not stdin.isatty():
        return False
    if os.name != "nt":
        return True
    try:
        handle_fd = stdin.fileno()
        import ctypes
        import msvcrt
        mode = ctypes.c_ulong()
        return bool(ctypes.windll.kernel32.GetConsoleMode(msvcrt.get_osfhandle(handle_fd), ctypes.byref(mode)))
    except (OSError, ValueError, AttributeError, ImportError):  # io.UnsupportedOperation is both of the first two
        return False


def read_passphrase(stdin=None) -> str:
    """The passphrase from a prompt that does not echo when stdin is a terminal (a console, on Windows), else
    stdin's one line (its line end taken off). Never argv. Anything else, a second line or an empty stdin included,
    fails put_guest_wifi()'s check."""
    stdin = stdin or sys.stdin
    if _is_terminal(stdin):
        # getpass falls back to a read WITH echo, warning GetPassWarning first, when it cannot turn echo off: that
        # warning is made an error here, so it stops the command before the read.
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                return getpass.getpass("guest Wi-Fi passphrase (not echoed): ")
            except getpass.GetPassWarning:
                raise UnifiKeyError("the prompt cannot turn echo off here, so nothing was read: pass the passphrase "
                                    "on stdin instead") from None
    text = stdin.read(1024)
    if text.endswith("\n"):
        text = text[:-1]
    if text.endswith("\r"):
        text = text[:-1]
    return text


def _probe(ip: str, token: str, report, out):
    """check()'s calls with the role's batch token: the read and the refusals; then a login with a token minted for
    the API server's audience."""
    status, payload = request(ip, "GET", SECRET_PATH, token=token)
    document = _document(payload)
    fields = sorted(document) if document is not None else None
    report(status == 200 and fields == [FIELD] and _key(document) is not None,
           f"GET {SECRET_PATH}: {status}, fields {fields}")
    if document is not None:
        print(f"     {FIELD}: {_shape(document)}", file=out)
    # The guest Wi-Fi document: readable, its field NAMES shown. Its update is not tried: that would change it. A
    # 404 is a read the policy allowed (a refused one is 403) of a document that is gone, after a vault wipe, or
    # whose current version is deleted or destroyed (_not_found()): the login is fine, and the runbook says how the
    # document comes back.
    status, payload = request(ip, "GET", WIFI_PATH, token=token)
    wifi = _document(payload)
    if status == 404:
        report(True, f"GET {WIFI_PATH}: 404, {_not_found(payload)} (a refused read would be 403)")
    else:
        report(status == 200 and wifi is not None and _version(payload) is not None,
               f"GET {WIFI_PATH}: {status}, fields {sorted(wifi) if wifi is not None else None}")
    if wifi is not None and status == 200:
        try:
            print(f"     put-guest-wifi writes field {passphrase_field(wifi)}", file=out)
        except UnifiKeyError as e:
            print(f"     put-guest-wifi needs --field: {e}", file=out)
    for method, path, body in DENIED:
        if body is WRITE_PROBE and document is None:
            report(False, f"{method} {path}: not sent, because the document was not readable")
            continue
        got, _ = request(ip, method, path, token=token, body=body)
        report(got == 403, f"{method} {path}: {got} (403 expected)")

    status, payload = request(ip, "POST", "auth/kubernetes/login",
                              body={"role": ROLE, "jwt": mint_jwt(audience=None)})
    refused = 400 <= status < 500 and not (isinstance(payload, dict) and payload.get("auth"))
    report(refused, f"login with a token for the API server's audience: {status} (refused expected)")


def _policies(value):
    """A login's policy list, sorted, if it is a list of strings; else None."""
    return sorted(value) if isinstance(value, list) and all(isinstance(p, str) for p in value) else None


def check(out=None) -> int:
    """The post-merge verification of the scoped login. Prints names, lengths and statuses only. Apart from the
    login itself, it changes nothing: past the login it sends reads and probes that OpenBao refuses before acting
    (DENIED), and only with the role's own token; a login that shows another kind of token (not a batch token with
    POLICIES alone, so one that might mint children) ends the check before any further call, and that token, which
    is not revoked, stays valid until its TTL ends."""
    out = out or sys.stdout
    failed = []

    def report(ok: bool, what: str):
        print(f"{'ok  ' if ok else 'FAIL'} {what}", file=out)
        if not ok:
            failed.append(what)

    try:
        ip = openbao_ip()
        print(f"OpenBao: {ip}:{OPENBAO_PORT}, certificate verified for {OPENBAO_NAME}", file=out)
        auth = login(ip, mint_jwt())
        meta = auth.get("metadata") if isinstance(auth.get("metadata"), dict) else {}
        scoped = _policies(auth.get("policies")) == POLICIES and _policies(auth.get("token_policies")) == POLICIES
        batch = auth.get("token_type") == "batch"
        report(scoped, f"login: policies {auth.get('policies')}, token_policies {auth.get('token_policies')}")
        report(batch, f"login: token type {auth.get('token_type')}")
        report(auth.get("renewable") is False, f"login: renewable {auth.get('renewable')}")
        lease = auth.get("lease_duration")
        report(isinstance(lease, int) and 0 < lease <= TOKEN_TTL, f"login: lease {lease} s (at most {TOKEN_TTL})")
        identity = f"{meta.get('service_account_name')}@{meta.get('service_account_namespace')}"
        report(identity == f"{SERVICE_ACCOUNT}@{NAMESPACE}", f"login: identity {identity}")
        if scoped and batch:
            _probe(ip, auth["client_token"], report, out)
        else:
            print(f"     the token is not a batch token with {' and '.join(POLICIES)} alone, and such a token may be "
                  "able to change things: the check stops here, nothing more is sent. The token this login minted "
                  "is not revoked (that would be one more call) and stays valid until its TTL ends: tell the owner",
                  file=out)
    except UnifiKeyError as e:
        report(False, str(e))
    print(f"check {'FAILED: ' + str(len(failed)) + ' failure(s)' if failed else 'passed'}", file=out)
    return 1 if failed else 0


class _QuietParser(argparse.ArgumentParser):
    """The parser for a put-guest-wifi command line: argparse repeats a bad argument in its error, and a passphrase
    put on the command line by mistake would be printed. This one says only that the arguments are wrong."""

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: these arguments are not valid; they are not repeated here, since a "
                     "passphrase may be among them. The passphrase comes from stdin or a prompt, never argv.\n")


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    parser = _QuietParser if "put-guest-wifi" in argv else argparse.ArgumentParser  # wherever it is on the line
    ap = parser(description="The UniFi API key through the scoped OpenBao login home-net-unifi.")
    sub = ap.add_subparsers(dest="cmd", required=True, parser_class=parser)
    sub.add_parser("check", help="verify the login and the policy; prints names, lengths and statuses only")
    run = sub.add_parser("run", help="run a command with UNIFI_API_KEY set in its environment")
    run.add_argument("command", nargs=argparse.REMAINDER, help="-- CMD [ARGS...]")
    put = sub.add_parser("put-guest-wifi", help="store the guest Wi-Fi passphrase, from stdin (one line) or a "
                                                "prompt that does not echo, in af/estate/unifi-guest-wifi")
    put.add_argument("--field", help="the field to write, among the passphrase-like ones; it must exist and its "
                                     "name hold passphrase, password or psk (default: the one such field)")
    put.add_argument("--dry-run", action="store_true",
                     help="show the field names and the field that would be written; read no passphrase, write nothing")
    args = ap.parse_args(argv)
    if args.cmd == "check":
        return check()
    if args.cmd == "put-guest-wifi":
        try:
            put_guest_wifi(None if args.dry_run else read_passphrase(), field=args.field, dry_run=args.dry_run)
        except UnifiKeyError as e:
            print(f"unifi_key: {e}", file=sys.stderr)
            return 1
        return 0
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        ap.error("run needs a command: run -- CMD [ARGS...]")
    try:
        key = fetch()
    except UnifiKeyError as e:
        print(f"unifi_key: {e}", file=sys.stderr)
        return 1
    return subprocess.run(command, env=dict(os.environ, UNIFI_API_KEY=key)).returncode


if __name__ == "__main__":
    sys.exit(main())
