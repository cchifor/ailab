#!/usr/bin/env python3
"""The UniFi controller API key, read with a scoped OpenBao login (owner decision 2026-12-26).

    python3 scripts/edge/unifi_key.py check            # prove the login: names, lengths and HTTP statuses only
    python3 scripts/edge/unifi_key.py run -- CMD ...   # run CMD with UNIFI_API_KEY in its environment

fetch(), which scripts/edge/gateway.py calls:
  1. mints a 10-minute token for the ServiceAccount openbao-clients/home-net-unifi with the audience
     openbao-home-net-unifi (`kubectl --context admin@ai create token`; the token arrives on kubectl's stdout);
  2. logs in to OpenBao's kubernetes auth method as role home-net-unifi over the LAN NodePort, with TLS verified
     against the ailab root CA for openbao.lan.chifor.me (that name is not in the LAN DNS, so each control-plane IP
     is tried in turn, as scripts/relay-image-sign.py does);
  3. reads af/data/estate/unifi and keeps its one field, api_token.
The login gives a 15-minute batch token whose only policy is home-net-unifi-read, `read` on that one path
(kubernetes/apps/infrastructure/security/openbao/home-net-unifi-provision-job.yaml). Neither token nor the key is
printed, written to a file or put on a command line; errors carry statuses and OpenBao's error text only. This
replaces the workstation's use of the breakglass token for the UniFi key (docs/runbooks/openbao-estate-credentials.md,
"The UniFi key from the workstation").
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import pathlib
import re
import socket
import ssl
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
KUBE_CONTEXT = "admin@ai"
NAMESPACE = "openbao-clients"
SERVICE_ACCOUNT = "home-net-unifi"
AUDIENCE = "openbao-home-net-unifi"
ROLE = "home-net-unifi"
POLICY = "home-net-unifi-read"
SECRET_PATH = "af/data/estate/unifi"
FIELD = "api_token"
JWT_DURATION = "10m"  # the TokenRequest API's minimum
TOKEN_TTL = 900  # seconds: the role's token_ttl and token_max_ttl
# The LAN NodePort (openbao-lan.yaml).
OPENBAO_NAME = "openbao.lan.chifor.me"
OPENBAO_PORT = 30820
OPENBAO_IPS = ("192.168.0.41", "192.168.0.42", "192.168.0.43")
OPENBAO_CA = ROOT / "ansible" / "roles" / "openbao_agent" / "files" / "ailab-root-ca.crt"

# What the check expects the token to be refused (403). The write is a check-and-set create (cas=0) and is only sent
# once the read has shown that the document exists, so even a token that could write would change nothing.
WRITE_PROBE = {"options": {"cas": 0}, "data": {"probe": "x"}}
DENIED = (
    ("GET", "af/data/estate/proxmox", None),
    ("GET", "af/data/estate/wifi", None),
    ("GET", "af/metadata/estate/unifi", None),
    ("LIST", "af/metadata/estate", None),
    ("POST", SECRET_PATH, WRITE_PROBE),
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


class _PinnedHTTPS(http.client.HTTPSConnection):
    """An HTTPS connection to one control-plane IP that verifies the certificate for OPENBAO_NAME."""

    def __init__(self, ip: str):
        super().__init__(OPENBAO_NAME, OPENBAO_PORT, timeout=30,
                         context=ssl.create_default_context(cafile=str(OPENBAO_CA)))
        self._ip = ip

    def connect(self):
        self.sock = self._context.wrap_socket(socket.create_connection((self._ip, OPENBAO_PORT), 10),
                                              server_hostname=OPENBAO_NAME)


def openbao_ip() -> str:
    """The first control-plane IP whose NodePort completes a verified TLS handshake."""
    for ip in OPENBAO_IPS:
        c = _PinnedHTTPS(ip)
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
    """(HTTP status, JSON payload or None) of one OpenBao API call. A transport failure is an UnifiKeyError."""
    headers = {"Accept": "application/json"}
    if token:
        headers["X-Vault-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    c = _PinnedHTTPS(ip)
    try:
        c.request(method, "/v1/" + path, body=data, headers=headers)
        r = c.getresponse()
        status, raw = r.status, r.read()
    except OSError as e:
        raise UnifiKeyError(f"OpenBao {method} {path}: {type(e).__name__}") from None
    finally:
        c.close()
    try:
        return status, (json.loads(raw) if raw else None)
    except ValueError:
        return status, None


def _errors(payload) -> str:
    errors = payload.get("errors") if isinstance(payload, dict) else None
    return _scrub("; ".join(map(str, errors))) if isinstance(errors, list) and errors else "no error text"


def _document(payload):
    """The KV v2 document's fields, or None."""
    outer = payload.get("data") if isinstance(payload, dict) else None
    inner = outer.get("data") if isinstance(outer, dict) else None
    return inner if isinstance(inner, dict) else None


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
    value = document.get(FIELD)
    if not isinstance(value, str) or not value.strip():
        raise UnifiKeyError(f"{SECRET_PATH} has no {FIELD}; its fields: {sorted(document)}")
    return value.strip()


def fetch() -> str:
    """The UniFi API key. Every failure is an UnifiKeyError whose text holds no credential."""
    jwt = mint_jwt()
    ip = openbao_ip()
    return read_key(ip, login(ip, jwt)["client_token"])


def check(out=None) -> int:
    """The post-merge verification of the scoped login, read-only. Prints names, lengths and statuses only."""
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
        report(auth.get("policies") == [POLICY] and auth.get("token_policies") == [POLICY],
               f"login: policies {auth.get('policies')}, token_policies {auth.get('token_policies')}")
        report(auth.get("token_type") == "batch", f"login: token type {auth.get('token_type')}")
        report(auth.get("renewable") is False, f"login: renewable {auth.get('renewable')}")
        lease = auth.get("lease_duration")
        report(isinstance(lease, int) and 0 < lease <= TOKEN_TTL, f"login: lease {lease} s (at most {TOKEN_TTL})")
        identity = f"{meta.get('service_account_name')}@{meta.get('service_account_namespace')}"
        report(identity == f"{SERVICE_ACCOUNT}@{NAMESPACE}", f"login: identity {identity}")
        token = auth["client_token"]

        status, payload = request(ip, "GET", SECRET_PATH, token=token)
        document = _document(payload)
        fields = sorted(document) if document is not None else None
        report(status == 200 and fields == [FIELD], f"GET {SECRET_PATH}: {status}, fields {fields}")
        if document is not None and isinstance(document.get(FIELD), str):
            print(f"     {FIELD}: {len(document[FIELD].strip())} characters", file=out)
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
    except UnifiKeyError as e:
        report(False, str(e))
    print(f"check {'FAILED: ' + str(len(failed)) + ' failure(s)' if failed else 'passed'}", file=out)
    return 1 if failed else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="The UniFi API key through the scoped OpenBao login home-net-unifi.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="verify the login and the policy; prints names, lengths and statuses only")
    run = sub.add_parser("run", help="run a command with UNIFI_API_KEY set in its environment")
    run.add_argument("command", nargs=argparse.REMAINDER, help="-- CMD [ARGS...]")
    args = ap.parse_args(argv)
    if args.cmd == "check":
        return check()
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
