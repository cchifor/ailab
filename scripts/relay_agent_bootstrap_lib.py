#!/usr/bin/env python3
"""relay_agent_bootstrap_lib.py: the logic of scripts/relay-agent-owner-bootstrap.sh, and the OpenBao client
that scripts/relay-agent-host-sign.py shares. docs/runbooks/relay-agent-bootstrap.md.

The shell script only runs commands; everything that decides is here, so that it can be tested with no host:

  plan-check                     stdin: the JSON of `relay_agent_identity.py plan`; stdout: the checked plan
  node --plan F                  the node everything but `host` runs on
  render --plan F --out D        write the files the store needs on the node (its unit and its script) into D
  reads KIND --plan F [--local]  the read-only calls KIND needs, one per line: KEY <US> argv... (--local: also the
                                 ones that describe this machine's own volumes, addresses and routes)
  preflight --plan F --state D   privileges, nodes and storages exist as the plan needs them; bands and names are
                                 free; no agent /24 overlaps a ring, address or route; memory and thin pool suffice
  host-network --plan F --state D --node N   the same network check with one host's own addresses and routes
  steps KIND --plan F --state D  the commands of identity | rotate | teardown, one per line: KIND <US> fields...
                                 (<US> is the unit separator 0x1f, so that an empty field survives the shell's read)
  verify --plan F --state D [--rotated T]   what the host holds against the plan; exit 1 on any difference. T: a token just
                                 replaced, beside which the one before it may still be there
  token-made --token U!T --expire N   stdin: `pvesh get /access/users --full 1`. Exit 0 when the token is there with this end
                                 date, which is how a run knows the one it made; 1 when not
  openbao-target --defaults F    the committed OpenBao address, and the addresses its name stands for
  bao-reach                      OpenBao answers at the address, with a certificate of the CA (no token)
  bao-login                      stdin: a token of the cluster's ServiceAccount relay-agent-iac-bootstrap; stdout: the login to
                                 OpenBao that it gives, for ten minutes at most. The one output here that is a secret: read
                                 it from a pipe. "The login" below is this one
  bao-check --plan F             stdin: the login; it must be able to write every delivery path, and the
                                 OpenBao side of the applier and of the release signer must be there
  deliver ...                    stdin: line 1 the login, then the JSON of `pveum user token add`, then the line
                                 `granted`, written when the new token has its rights
  host-facts --plan F --state D --ca C --out J   the public facts this host reports (scripts/relay_agent_host_facts.py):
                                 the CA certificate C, once the node's API answered with a certificate it signed, and
                                 the networks of the corosync rings and of migration. Printed, and written to J
  deliver-facts --facts J        stdin: the login. J is public and goes to OpenBao, where the automation's
                                 pull request takes it from
  bao-release-fingerprint --name K   stdin: a token of the cluster's ServiceAccount relay-agent-release-key-read, and no login. The
                                 fingerprint of the key OpenBao signs releases with: the newest version of its transit key K,
                                 whose public half is read with a login of its own, good for that one request
  bao-revoke-self                stdin: the login, which ends here
  host-source --plan F           the content of /etc/relay-agent-host/source.json
  fingerprint FILE               SHA-256 of the public key's DER, as the owner compares it
  apt-changes PACKAGE...         stdin: what `apt-get --simulate install` said about them. What would be new; exit 1 when a
                                 package that the host has would not stay as it is, 2 when the answer cannot be read

Secrets. Three kinds exist: a token of one of the two ServiceAccounts, the login to OpenBao that it gives, and each new
Proxmox token secret. They arrive on STDIN, or in OpenBao's answer, and stay in this process: never an argument, never an
environment variable, never a file, never printed, with the one exception of `bao-login`, whose output is the login. Every
message this module prints passes through `scrub`, which removes them. Core dumps are switched off before one is read.

OpenBao is reached over HTTPS only, verified against the CA file the caller names. There is no insecure mode,
no proxy and no redirect (a redirect would replay the token elsewhere). `--connect-to IP` only chooses the
address the connection goes to, for a machine whose DNS does not know OpenBao's name; the certificate is still
verified for the name.

Stdlib only: it runs on a Proxmox host as shipped.
"""
import argparse
import base64
import contextlib
import hashlib
import http.client
import ipaddress
import json
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import relay_agent_host_facts as host_facts

PLAN_SCHEMA = "relay-agent-identity-plan/1"

# ---- names -----------------------------------------------------------------------------------------------------------

ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
USER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}@pve")  # @pve, no password: only a token can act
TOKEN_ID_RE = re.compile(r"[A-Za-z][A-Za-z0-9._-]{0,62}")
PRIV_RE = re.compile(r"[A-Z][A-Za-z]+(\.[A-Z][A-Za-z]+)+")
ACL_PATH_RE = re.compile(r"/[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*")
KV_SEGMENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
TEXT_RE = re.compile(r"[\x20-\x7e]{0,200}")  # comments: printable ASCII, so no separator reaches a step line
KEY_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
CLUSTER_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{32,}\.[A-Za-z0-9_-]{32,}")
BAO_TOKEN_RE = re.compile(r"[A-Za-z0-9._-]{16,512}")
PVE_SECRET_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

# A second line of defence behind scripts/relay_agent_identity.py: no role of this plan may carry these, on any
# path. Permissions.Modify is how a token would give itself more; the rest are the "never" list of the design.
FORBIDDEN_PRIVILEGES = frozenset({
    "Permissions.Modify", "User.Modify", "Group.Allocate", "Realm.Allocate", "Realm.AllocateUser",
    "Sys.Console", "Sys.PowerMgmt", "Sys.Incoming", "Sys.Syslog",
    "VM.GuestAgent.Unrestricted", "VM.Console", "VM.Migrate",
    "Datastore.Allocate", "Pool.Allocate",
})
# The network-changing privileges belong to the SDN user alone (privilege separation between T-vm and T-sdn).
SDN_ADMIN_PRIVILEGES = frozenset({"SDN.Allocate", "Sys.Modify"})
VM_SIDE_PREFIXES = ("VM.", "Datastore.", "Pool.")
# No ACL of this plan sits on these paths: `/` and `/access` reach everything, `/vms` and `/nodes` every guest
# and node at once (a single /vms/<id> or /nodes/<node> is a different path and is allowed).
FORBIDDEN_ACL_PATHS = ("/", "/access", "/vms", "/nodes", "/pool", "/storage")

# The store: one thin volume of fixed size, mapped as a plain device, with a volume group of its own inside.
# scripts/relay-agent-store.sh says why it is mapped. The names here are on one host only and appear in no ACL.
GIB = 1024 ** 3
MIB = 1024 ** 2
STORE_LV = "relay-agent-store"
STORE_DM = "relayagentstore"
STORE_DEVICE = f"/dev/mapper/{STORE_DM}"
IMAGE_LV = "image"
IMAGE_DIR = "/var/lib/relay-agent-image"
STORE_UNIT = "relay-agent-store.service"
# name in the render directory -> (where it goes on the node, mode)
STORE_FILES = {
    "relay-agent-store": ("/usr/local/sbin/relay-agent-store", "0755"),
    STORE_UNIT: (f"/etc/systemd/system/{STORE_UNIT}", "0644"),
}
LVM_NAME_RE = re.compile(r"[a-z][a-z0-9]{0,30}")
SDN_ID_RE = re.compile(r"[a-z][a-z0-9]{0,7}")

GRANTED = "\ngranted\n"  # the script's word, behind a new token, that the token has its rows
STATE_DIR_NAME = "relay-agent-bootstrap"
PULL_UNITS = ("relay-agent-host-pull.timer", "relay-agent-host-pull.service")


class Refused(Exception):
    """An input or a check failed: nothing further is done."""


def require(cond, msg):
    if not cond:
        raise Refused(msg)


# ---- secrets ---------------------------------------------------------------------------------------------------------

_SECRETS = []


def remember_secret(value):
    """Register a value that must never be printed. Returns it."""
    if value and value not in _SECRETS:
        _SECRETS.append(value)
    return value


def scrub(text):
    text = str(text)
    for secret in _SECRETS:
        text = text.replace(secret, "<redacted>")
    return text


def no_core_dumps():
    try:
        import resource  # absent on Windows, where no host runs this

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ImportError, ValueError, OSError):
        pass


def read_bao_token(line):
    token = line.rstrip("\r\n")
    remember_secret(token)
    require(token != "", "no OpenBao token was given on stdin")
    require(BAO_TOKEN_RE.fullmatch(token) is not None, "the OpenBao token on stdin is not a token")
    return token


def read_cluster_token(line):
    """A ServiceAccount's token, as the API server makes one: three parts of base64url. Never a token of OpenBao: a login
    that is typed here by mistake is refused and goes nowhere."""
    token = line.rstrip("\r\n")
    remember_secret(token)
    require(token != "", "no token of the cluster was given on stdin")
    require(len(token) <= 8192 and CLUSTER_TOKEN_RE.fullmatch(token) is not None,
            "what is on stdin is not a token of a ServiceAccount (`kubectl create token`)")
    return token


def parse_minted_token(text, expect_full_id):
    """`pveum user token add ... --output-format json` -> the one-line credential `user@realm!id=secret`.

    Nothing of the input is ever put in an error message: it holds the secret.
    """
    try:
        doc = json.loads(text)
    except ValueError:
        raise Refused("pveum did not answer JSON for the new token (was it created? it is removed now)") from None
    require(isinstance(doc, dict), "pveum's answer for the new token is not an object")
    full_id, value = doc.get("full-tokenid"), doc.get("value")
    require(isinstance(value, str) and value != "", "pveum's answer for the new token has no `value`")
    remember_secret(value)
    require(full_id == expect_full_id, f"pveum answered for another token than {expect_full_id}")
    require(PVE_SECRET_RE.fullmatch(value) is not None, "the new token's secret does not have the Proxmox form")
    return remember_secret(f"{full_id}={value}")


# ---- OpenBao ---------------------------------------------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # never follow: the token would go to the new place
        return None


def check_addr(addr):
    require(bool(addr), "the OpenBao address is not set (RELAY_AGENT_OPENBAO_ADDR): refusing")
    parts = urllib.parse.urlsplit(addr)
    require(parts.scheme == "https", "the OpenBao address must be https://host[:port]; there is no insecure mode")
    require(bool(parts.hostname) and parts.username is None and parts.password is None,
            "the OpenBao address must be https://host[:port]")
    require(parts.path in ("", "/") and not parts.query and not parts.fragment,
            "the OpenBao address must be https://host[:port], with no path")
    return f"https://{parts.netloc}"


def check_ca_file(ca_file):
    require(bool(ca_file), "the OpenBao CA file is not set (RELAY_AGENT_OPENBAO_CA): refusing")
    require(Path(ca_file).is_file(), f"the OpenBao CA file {ca_file} does not exist")
    return str(ca_file)


def check_connect_to(connect_to):
    """Optional: the IP address the TCP connection goes to. The certificate is still verified for the NAME in
    the address, so this pins where a name leads on a machine whose DNS does not know it; it weakens nothing."""
    if not connect_to:
        return None
    try:
        return str(ipaddress.ip_address(connect_to))
    except ValueError:
        raise Refused("RELAY_AGENT_OPENBAO_CONNECT must be one IP address (or unset)") from None


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connects to a fixed IP address; TLS verifies the certificate for the host name of the URL."""

    def __init__(self, host, *, pinned_context, connect_to, **kwargs):
        super().__init__(host, context=pinned_context, **kwargs)
        self._pinned_context, self._connect_to = pinned_context, connect_to

    def connect(self):
        sock = socket.create_connection((self._connect_to, self.port), self.timeout)
        self.sock = self._pinned_context.wrap_socket(sock, server_hostname=self.host)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, context, connect_to):
        super().__init__(context=context)
        self._pinned_context, self._connect_to = context, connect_to

    def https_open(self, req):
        def connection(host, **kwargs):
            return _PinnedHTTPSConnection(host, pinned_context=self._pinned_context, connect_to=self._connect_to, **kwargs)

        return self.do_open(connection, req)


class Bao:
    """A minimal OpenBao client. The token never leaves this object except in the request header."""

    def __init__(self, addr, ca_file, token, opener=None, timeout=30, connect_to=None):
        self._addr = check_addr(addr)
        self._token = remember_secret(token)
        self._timeout = timeout
        connect_to = check_connect_to(connect_to)
        if opener is None:
            context = ssl.create_default_context(cafile=check_ca_file(ca_file))
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            https = (_PinnedHTTPSHandler(context, connect_to) if connect_to
                     else urllib.request.HTTPSHandler(context=context))
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), https, _NoRedirect)
        self._open = opener.open

    def __repr__(self):
        return f"Bao({self._addr})"

    def call(self, method, path, body=None):
        """-> (status, parsed JSON or None). Raises Refused on a transport error; never on a status."""
        require(re.fullmatch(r"/v1/[A-Za-z0-9._/-]+", path) is not None and ".." not in path,
                f"not an OpenBao API path: {path}")
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self._addr + path, data=data, method=method)
        if self._token:
            request.add_header("X-Vault-Token", self._token)
        request.add_header("X-Vault-Request", "true")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with self._open(request, timeout=self._timeout) as response:
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as err:
            with err:
                status, raw = err.code, err.read()
        except (urllib.error.URLError, OSError, ssl.SSLError) as err:
            raise Refused(scrub(f"OpenBao {method} {path}: {type(err).__name__}: {err}")) from None
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = None
        return status, parsed

    def expect(self, method, path, body=None, ok=(200,)):
        status, parsed = self.call(method, path, body)
        if status not in ok:
            errors = parsed.get("errors") if isinstance(parsed, dict) else None
            raise Refused(scrub(f"OpenBao {method} {path}: HTTP {status} {errors if errors else ''}".rstrip()))
        return parsed

    # -- the calls the bootstrap and the signer make

    def kv_put(self, mount, path, field, value):
        return self.kv_write(mount, path, {field: value})

    def kv_write(self, mount, path, data):
        """Replaces the whole document. -> its new version."""
        doc = self.expect("POST", f"/v1/{mount}/data/{path}", {"data": data})
        version = (doc or {}).get("data", {}).get("version") if isinstance(doc, dict) else None
        require(isinstance(version, int) and version >= 1,
                f"OpenBao did not confirm a version for {mount}/{path}: the write is not proven")
        return version

    def revoke_self(self):
        self.expect("POST", "/v1/auth/token/revoke-self", ok=(200, 204))

    def login(self, role, cluster_token, uses=None):
        """Logs in with a token of a ServiceAccount and keeps what OpenBao gives. -> that token. It must be the role's own
        and no more: its one policy, no other, an end within ten minutes, and good for `uses` requests where that is given.
        Otherwise it is given back at once."""
        status, doc = self.call("POST", "/v1/auth/kubernetes/login", {"role": role, "jwt": cluster_token})
        auth = doc.get("auth") if isinstance(doc, dict) else None
        if status != 200 or not isinstance(auth, dict) or not isinstance(auth.get("client_token"), str):
            errors = doc.get("errors") if isinstance(doc, dict) else None
            raise Refused(scrub(f"OpenBao did not log in as {role}: HTTP {status} {errors or ''}".rstrip() + ". " + _LOGIN_HINT))
        self._token = remember_secret(auth["client_token"])
        try:
            require(BAO_TOKEN_RE.fullmatch(self._token) is not None, "OpenBao answered the login with something that is no token")
            held = {*(auth.get("policies") or []), *(auth.get("token_policies") or []), *(auth.get("identity_policies") or [])}
            require(held == {role}, f"the login {role} holds the policies {sorted(held)}, and not {role} alone")
            ttl = auth.get("lease_duration")
            require(isinstance(ttl, int) and not isinstance(ttl, bool) and 0 < ttl <= 600,
                    f"the login {role} lives {ttl!r} s, and not ten minutes at most")
            require(uses is None or auth.get("num_uses") == uses,  # 0 is without a limit
                    f"the login {role} is good for {auth.get('num_uses')!r} requests, and not for {uses}")
        except BaseException:
            with contextlib.suppress(Refused):  # best effort: it ends by itself as well
                self.revoke_self()
            raise
        return self._token

    def transit_sign(self, key_name, message):
        require(KEY_NAME_RE.fullmatch(key_name or "") is not None, "the transit key name is empty or not a name")
        doc = self.expect("POST", f"/v1/transit/sign/{key_name}/sha2-256",
                          {"input": base64.b64encode(message).decode(), "marshaling_algorithm": "asn1"})
        data = doc.get("data") if isinstance(doc, dict) else None
        signature = data.get("signature") if isinstance(data, dict) else None
        match = re.fullmatch(r"vault:v(\d+):([A-Za-z0-9+/]+=*)", signature or "")
        require(match is not None, "OpenBao transit answered no signature of the form vault:v<n>:<base64>")
        return int(match.group(1)), base64.b64decode(match.group(2), validate=True)

    def transit_public_keys(self, key_name):
        """-> {version: PEM}. Needs `read` on transit/keys/<name>."""
        require(KEY_NAME_RE.fullmatch(key_name or "") is not None, "the transit key name is empty or not a name")
        doc = self.expect("GET", f"/v1/transit/keys/{key_name}")
        data = doc.get("data") if isinstance(doc, dict) else None
        require(isinstance(data, dict) and isinstance(data.get("keys"), dict), "OpenBao transit answered no keys")
        require(data.get("type") == "ecdsa-p256", f"transit key {key_name} is {data.get('type')}, not ecdsa-p256")
        require(data.get("exportable") is False, f"transit key {key_name} is exportable: refusing to use it")
        out = {}
        for version, entry in data["keys"].items():
            pem = entry.get("public_key") if isinstance(entry, dict) else None
            require(isinstance(pem, str) and "BEGIN PUBLIC KEY" in pem, f"transit key version {version} has no PEM")
            out[int(version)] = pem
        return out


def kv_capability_path(mount, path):
    return f"{mount}/data/{path}"


_LOGIN_HINT = ("The two logins of the bootstrap exist only until bootstrap_login.open_until of "
               "kubernetes/infra/relay-agent-identity/site.yaml, and a token of the cluster is good for ten minutes")
_NOT_PROVISIONED = ("the bootstrap policy lets a token look itself up (kubernetes/apps/relay-agent-iac/"
                    "openbao-provision-job.yaml), so this is a wrong or expired token, or an OpenBao side the "
                    "provision Job has not converged yet")


# What the provision Job makes in OpenBao for the applier and for the in-cluster release signer
# (kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml, whose own run checks every field). The bootstrap
# reads them back, so that a missing one is found here and not by the first plan or the first release.
# The two logins of the bootstrap: role, policy and ServiceAccount (namespace relay-agent-bootstrap) have one name each. They
# are there only until `bootstrap_login.open_until` of site.yaml.
BOOTSTRAP_ROLE = "relay-agent-iac-bootstrap"
KEY_READ_ROLE = "relay-agent-release-key-read"
K8S_AUTH_ROLES = {  # role (and policy) -> (ServiceAccount, namespace, the audience that its token must have, or "")
    "af-app-relay-agent-iac-sdn": ("relay-agent-iac-sdn-eso", "relay-agent-sdn", ""),
    "af-app-relay-agent-iac-vm": ("relay-agent-iac-vm-eso", "relay-agent-vm", ""),
    "af-app-relay-agent-vm-gate": ("relay-agent-gate-eso", "relay-agent-gate", ""),
    "af-app-relay-vm-agent": ("relay-vm-agent-eso", "relay-vm-agent", "openbao-relay-vm-agent"),
    "relay-agent-host-signer": ("relay-agent-host-signer", "relay-agent-release", ""),
}
# One for each credential namespace: no controller can read the other one's state.
STATE_PASSPHRASES = (("af", "relay-agent-iac/state-encryption-sdn"), ("af", "relay-agent-iac/state-encryption-vm"))


def _kv_exists(bao, mount, path):
    """Whether a KV v2 document has a readable current version. Asks for the METADATA: never the value."""
    status, doc = bao.call("GET", f"/v1/{mount}/metadata/{path}")
    if status == 404:
        return False
    require(status == 200 and isinstance(doc, dict) and isinstance(doc.get("data"), dict),
            f"OpenBao answered HTTP {status} for the metadata of {mount}/{path}")
    current = doc["data"].get("current_version")
    entry = (doc["data"].get("versions") or {}).get(str(current))
    return bool(current) and isinstance(entry, dict) and not entry.get("deletion_time") and not entry.get("destroyed")


def bao_objects(bao):
    """The OpenBao side, read back with the bootstrap's login. Refuses when a role or a state passphrase is missing,
    or is not the one the provision Job writes."""
    problems = []

    def role(path):
        status, doc = bao.call("GET", f"/v1/{path}")
        if status == 200 and isinstance(doc, dict) and isinstance(doc.get("data"), dict):
            return doc["data"]
        problems.append(f"{path}: HTTP {status}")
        return None

    for name, (account, namespace, audience) in K8S_AUTH_ROLES.items():
        data = role(f"auth/kubernetes/role/{name}")
        if data is not None:
            want = {"bound_service_account_names": [account], "bound_service_account_namespaces": [namespace],
                    "token_policies": [name]}
            problems += [f"auth/kubernetes/role/{name}: {key} is {data.get(key)!r}" for key, value in want.items()
                         if data.get(key) != value]
            # An empty one is not in the answer.
            problems += [f"auth/kubernetes/role/{name}: {key} is {data.get(key)!r}" for key, value in
                         (("bound_service_account_namespace_selector", ""), ("audience", audience)) if (data.get(key) or "") != value]
    problems += [f"{'/'.join(document)}: no state passphrase" for document in STATE_PASSPHRASES
                 if not _kv_exists(bao, *document)]
    require(not problems, "the OpenBao side is not what kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml "
                          "writes; let that Job finish first. " + "; ".join(problems))


def openbao_target(text):
    """(address, [IP addresses]) from ansible/roles/openbao_agent/defaults/main.yml: the address of OpenBao, and
    the hosts-file rows for its name. Read here, so that nobody types them on a host."""
    found = re.search(r'^openbao_agent_addr:\s*"([^"]+)"', text, re.M)
    require(found is not None, "the committed OpenBao address was not found")
    addr = check_addr(found.group(1))
    host = urllib.parse.urlsplit(addr).hostname
    rows = re.findall(r'^\s*-\s*"(\S+)\s+(\S+)"', text, re.M)
    return addr, [check_connect_to(ip) for ip, name in rows if name == host]


def delivery_paths(plan, only=None):
    """Every API path the bootstrap writes: the plan's tokens and the host facts. `only` names one."""
    facts = kv_capability_path(*host_facts.OPENBAO)
    if only is not None:
        return [{"host-facts": facts}[only]]
    return [kv_capability_path(t["openbao"]["mount"], t["openbao"]["path"]) for t in plan["tokens"]] + [facts]


def bao_check(bao, paths, min_ttl=120):
    """Before anything is created on the host: is the token alive long enough, and can it write every one of
    `paths` (delivery_paths)?

    The check needs `auth/token/lookup-self` and `sys/capabilities-self`, which the bootstrap policy grants.
    A 403 on either is therefore a refusal, BEFORE the first change on the host: an unchecked token would be
    found wrong only by the first delivery, after objects were made."""
    status, doc = bao.call("GET", "/v1/auth/token/lookup-self")
    require(status != 403, f"OpenBao refused the token's look at itself (HTTP 403): {_NOT_PROVISIONED}")
    require(status == 200 and isinstance(doc, dict) and isinstance(doc.get("data"), dict),
            f"OpenBao lookup-self answered HTTP {status}")
    ttl = doc["data"].get("ttl")
    # ttl 0 is a token that does not expire (root): this ceremony uses one of ten minutes.
    require(isinstance(ttl, int) and not isinstance(ttl, bool) and ttl >= min_ttl,
            f"the OpenBao token has {ttl!r} s left; log in again with a fresh token of the cluster (never a root token)")
    status, doc = bao.call("POST", "/v1/sys/capabilities-self", {"paths": paths})
    require(status != 403, f"OpenBao refused the token's question about its own rights (HTTP 403): {_NOT_PROVISIONED}")
    require(status == 200 and isinstance(doc, dict), f"OpenBao capabilities-self answered HTTP {status}")
    held = doc.get("data") if isinstance(doc.get("data"), dict) else doc
    for path in paths:
        caps = set(held.get(path) or [])
        require("deny" not in caps and {"create", "update"} <= caps,
                f"the OpenBao token cannot create and update {path} (it holds {sorted(caps)})")
    return {"checked": True, "ttl": ttl, "paths": paths}


# ---- the public key --------------------------------------------------------------------------------------------------

# SubjectPublicKeyInfo of an uncompressed NIST P-256 point: this 26-byte header, then 0x04 and 64 bytes.
_P256_SPKI_PREFIX = bytes.fromhex("3059301306072a8648ce3d020106082a8648ce3d030107034200")


def public_key_der(pem_text):
    match = re.fullmatch(r"\s*-----BEGIN PUBLIC KEY-----\s*([A-Za-z0-9+/=\s]+?)\s*-----END PUBLIC KEY-----\s*",
                         pem_text)
    require(match is not None, "not one PEM public key (-----BEGIN PUBLIC KEY-----)")
    try:
        der = base64.b64decode("".join(match.group(1).split()), validate=True)
    except ValueError:
        raise Refused("the public key's base64 does not decode") from None
    require(len(der) == 91 and der.startswith(_P256_SPKI_PREFIX) and der[26] == 4,
            "the public key is not an uncompressed ECDSA P-256 key")
    return der


def fingerprint(pem_text):
    """SHA-256 of the DER SubjectPublicKeyInfo, lower-case hex: `openssl pkey -pubin -outform DER | sha256sum`."""
    return hashlib.sha256(public_key_der(pem_text)).hexdigest()


def release_fingerprint(bao, name):
    """The fingerprint of the key the signer signs with: the newest version, as OpenBao itself shows it. The file in
    this repository came by a pull request of the automation; this does not ask the forge."""
    keys = bao.transit_public_keys(name)
    require(bool(keys), f"the transit key {name} has no version")
    return fingerprint(keys[max(keys)])


# ---- the plan --------------------------------------------------------------------------------------------------------

def _name(value, pattern, what):
    require(isinstance(value, str) and pattern.fullmatch(value) is not None, f"{what}: {value!r} is not valid")
    return value


def _whole(value, what, low, high):
    require(isinstance(value, int) and not isinstance(value, bool) and low <= value <= high,
            f"{what}: {value!r} is not a whole number from {low} to {high}")
    return value


def _band(value, what):
    require(isinstance(value, dict), f"{what} is not set")
    lower = _whole(value.get("lower"), f"{what}.lower", 100, 999999999)
    upper = _whole(value.get("upper"), f"{what}.upper", 100, 999999999)
    require(lower <= upper, f"{what}: lower is above upper")
    return {"lower": lower, "upper": upper}


def _networks(doc):
    require(isinstance(doc, dict), "networks is not an object")
    out = {}
    for node, row in doc.items():
        _name(node, ID_RE, "networks: node")
        require(isinstance(row, dict), f"networks.{node} is not an object")
        try:
            cidr, gateway = ipaddress.IPv4Network(row.get("cidr")), ipaddress.IPv4Address(row.get("gateway"))
        except ValueError:
            raise Refused(f"networks.{node}: cidr or gateway is not set") from None
        require(gateway in cidr, f"networks.{node}: the gateway is outside the network")
        out[node] = {"zone": _name(row.get("zone"), SDN_ID_RE, f"networks.{node}.zone"),
                     "vnet": _name(row.get("vnet"), SDN_ID_RE, f"networks.{node}.vnet"),
                     "cidr": str(cidr), "gateway": str(gateway)}
    return out


def _store(doc):
    require(isinstance(doc, dict), "store is not an object")
    store = {key: _name(doc.get(key), ID_RE, f"store.{key}") for key in ("vm_disk_id", "image_id")}
    store.update({key: _name(doc.get(key), LVM_NAME_RE, f"store.{key}") for key in ("source_vg", "source_pool", "vg", "pool")})
    store.update({key: _whole(doc.get(key), f"store.{key}", 1, 4096)
                  for key in ("size_gib", "image_gib", "pool_gib", "metadata_gib")})
    require(store["vm_disk_id"] != store["image_id"], "store: the two storages have one id")
    for key in ("vm_disk_id", "image_id"):
        require(store[key] not in ("local", "local-lvm", "qnap-nfs"), f"store.{key} is a storage other guests are on")
    require(store["vg"] != store["source_vg"], "store.vg is the volume group the store is cut from")
    require(store["pool"] != IMAGE_LV, "store.pool has the name of the image volume")
    # The cap holds only while everything inside fits into the one volume.
    require(store["pool_gib"] + store["image_gib"] + 2 * store["metadata_gib"] < store["size_gib"],
            "store: the disk pool, its metadata and the image volume do not fit into size_gib")
    return store


def check_plan(doc):
    """The JSON of `relay_agent_identity.py plan` -> the plan this module works from. Refuses anything unset,
    unknown or outside the privilege rules; never fills a gap with a default."""
    require(isinstance(doc, dict), "the identity plan is not a JSON object")
    require(doc.get("schema") == PLAN_SCHEMA, f"the identity plan's schema is {doc.get('schema')!r}, not {PLAN_SCHEMA}")
    known = {"schema", "node", "nodes", "networks", "store", "capacity", "guest", "api_address",
             "host_pull", "pools", "roles", "users", "tokens", "acls", "next_id", "vmid_bands", "template_vmid"}
    require(set(doc) <= known, f"the identity plan has keys this script does not know: {sorted(set(doc) - known)}")
    for key in ("node", "nodes", "networks", "store", "capacity", "guest", "host_pull", "pools", "roles", "users",
                "tokens", "acls", "vmid_bands"):
        require(doc.get(key) not in (None, "", [], {}), f"the identity plan has no `{key}`: a decision is not recorded")

    plan = {"schema": PLAN_SCHEMA}
    plan["nodes"] = [_name(n, ID_RE, "node") for n in doc["nodes"]]
    plan["node"] = _name(doc["node"], ID_RE, "node")
    require(plan["node"] in plan["nodes"], "the node of the agent VMs is not one of the plan's nodes")
    plan["networks"] = _networks(doc["networks"])
    require(plan["node"] in plan["networks"], f"the plan has no agent network for {plan['node']}")
    plan["store"] = _store(doc["store"])
    capacity = doc["capacity"]
    require(isinstance(capacity, dict), "capacity is not an object")
    plan["capacity"] = {
        "guests": _whole(capacity.get("guests"), "capacity.guests", 1, 16),
        "memory_reserve_mib": _whole(capacity.get("memory_reserve_mib"), "capacity.memory_reserve_mib", 1024, 65536),
        "source_pool_max_percent": _whole(capacity.get("source_pool_max_percent"),
                                          "capacity.source_pool_max_percent", 10, 84),
    }
    # The size of a guest is a choice of site.yaml. A null passes HERE, so that the plan can be printed; the preflight
    # refuses it by name.
    guest = doc["guest"]
    require(isinstance(guest, dict) and set(guest) == {"cores", "memory_mib", "root_gib", "workspace_gib"},
            "guest does not hold the size of one guest")
    plan["guest"] = {key: None if value is None else _whole(value, f"guest.{key}", 1, 1048576)
                     for key, value in guest.items()}
    address = doc.get("api_address")
    if address is not None:
        require(isinstance(address, str) and _ipv4_network(address, 32) is not None and "/" not in address,
                "api_address is not the IPv4 address of the node (ansible_host of inventory/hosts.yml)")
    plan["api_address"] = address

    pull = doc["host_pull"]
    require(isinstance(pull, dict), "host_pull is not an object")
    mirror, pattern = pull.get("mirror_url"), pull.get("tag_pattern")
    require(isinstance(mirror, str) and re.fullmatch(r"https://[A-Za-z0-9.-]+(/[A-Za-z0-9._-]+)+", mirror) is not None,
            "host_pull.mirror_url is not set to an https:// repository URL")
    require(isinstance(pattern, str) and 0 < len(pattern) <= 200 and TEXT_RE.fullmatch(pattern) is not None,
            "host_pull.tag_pattern is not set")
    try:
        groups = re.compile(pattern).groups
    except re.error:
        raise Refused("host_pull.tag_pattern is not a regular expression") from None
    # The contract of scripts/relay_agent_host_release.py: anchored, and exactly one group, the sequence.
    require(pattern.startswith("^") and pattern.endswith("$") and groups == 1,
            "host_pull.tag_pattern must be anchored (^...$) and have exactly one group, the release sequence")
    plan["host_pull"] = {"mirror_url": mirror, "tag_pattern": pattern}

    def unique(rows, key, what):
        seen = [r[key] for r in rows]
        require(len(seen) == len(set(seen)), f"{what} are not unique")

    plan["pools"] = [{"id": _name(p.get("id"), ID_RE, "pool id"),
                      "comment": _name(p.get("comment", ""), TEXT_RE, "pool comment")} for p in doc["pools"]]
    unique(plan["pools"], "id", "pool ids")

    plan["roles"] = []
    for role in doc["roles"]:
        role_id = _name(role.get("id"), ID_RE, "role id")
        privs = role.get("privileges")
        require(isinstance(privs, list) and privs, f"role {role_id} has no privileges")
        privs = [_name(p, PRIV_RE, f"privilege of role {role_id}") for p in privs]
        require(len(privs) == len(set(privs)), f"role {role_id} names a privilege twice")
        bad = sorted(set(privs) & FORBIDDEN_PRIVILEGES)
        require(not bad, f"role {role_id} carries {bad}: never granted by this bootstrap")
        plan["roles"].append({"id": role_id, "privileges": privs})
    unique(plan["roles"], "id", "role ids")
    role_privs = {r["id"]: set(r["privileges"]) for r in plan["roles"]}

    plan["users"] = [{"id": _name(u.get("id"), USER_RE, "user id (must be <name>@pve)"),
                      "comment": _name(u.get("comment", ""), TEXT_RE, "user comment")} for u in doc["users"]]
    unique(plan["users"], "id", "user ids")
    users = {u["id"] for u in plan["users"]}

    plan["tokens"] = []
    for token in doc["tokens"]:
        name = _name(token.get("name"), ID_RE, "token name")
        user = _name(token.get("user"), USER_RE, f"token {name}: user")
        require(user in users, f"token {name}: user {user} is not in the plan")
        bao = token.get("openbao")
        require(isinstance(bao, dict), f"token {name}: no openbao target")
        path = bao.get("path")
        require(isinstance(path, str) and path and all(KV_SEGMENT_RE.fullmatch(s) for s in path.split("/")),
                f"token {name}: openbao.path is not set")
        plan["tokens"].append({
            "name": name, "user": user,
            "token_id": _name(token.get("token_id"), TOKEN_ID_RE, f"token {name}: token_id"),
            "expire_days": _whole(token.get("expire_days"), f"token {name}: expire_days", 1, 366),
            "comment": _name(token.get("comment", ""), TEXT_RE, f"token {name}: comment"),
            "openbao": {"mount": _name(bao.get("mount"), KV_SEGMENT_RE, f"token {name}: openbao.mount"),
                        "path": path,
                        "field": _name(bao.get("field"), KV_SEGMENT_RE, f"token {name}: openbao.field")},
        })
    unique(plan["tokens"], "name", "token names")
    full_ids = [f"{t['user']}!{t['token_id']}" for t in plan["tokens"]]
    require(len(full_ids) == len(set(full_ids)), "two tokens of the plan have the same user and token id")
    targets = [(t["openbao"]["mount"], t["openbao"]["path"]) for t in plan["tokens"]]
    require(len(targets) == len(set(targets)), "two tokens of the plan are delivered to the same OpenBao path")
    # One token per user: a privilege-separated token holds the intersection with its user, so two tokens of
    # one user would each be able to hold the other's rights.
    token_users = [t["user"] for t in plan["tokens"]]
    require(len(token_users) == len(set(token_users)), "a user of the plan has two tokens: one user per token")
    require(set(token_users) == users, "a user of the plan has no token")
    tokens = {t["name"]: t for t in plan["tokens"]}

    plan["acls"] = []
    for row in doc["acls"]:
        token = _name(row.get("token"), ID_RE, "ACL row: token")
        require(token in tokens, f"ACL row names token {token}, which is not in the plan")
        path = _name(row.get("path"), ACL_PATH_RE, f"ACL row of {token}: path")
        require(path not in FORBIDDEN_ACL_PATHS and not path.startswith("/access/"),
                f"ACL row of {token}: {path} is never granted by this bootstrap")
        role = _name(row.get("role"), ID_RE, f"ACL row of {token}: role")
        require(role in role_privs, f"ACL row of {token} on {path}: role {role} is not in the plan")
        propagate = row.get("propagate", False)
        require(isinstance(propagate, bool), f"ACL row of {token} on {path}: propagate must be true or false")
        plan["acls"].append({"token": token, "path": path, "role": role, "propagate": propagate})
    keys = [(r["token"], r["path"], r["role"]) for r in plan["acls"]]
    require(len(keys) == len(set(keys)), "an ACL row of the plan is repeated")
    for name in tokens:
        held = set().union(*[role_privs[r["role"]] for r in plan["acls"] if r["token"] == name] or [set()])
        require(held, f"token {name} has no ACL row")
        if held & SDN_ADMIN_PRIVILEGES:
            mixed = sorted(p for p in held if p.startswith(VM_SIDE_PREFIXES))
            require(not mixed, f"token {name} holds {sorted(held & SDN_ADMIN_PRIVILEGES)} and also {mixed}: "
                               "the SDN token and the VM token are separate")
    used_roles = {r["role"] for r in plan["acls"]}
    require(used_roles == set(role_privs), f"roles with no ACL row: {sorted(set(role_privs) - used_roles)}")

    plan["vmid_bands"] = [_band(b, "vmid band") for b in doc["vmid_bands"]]
    template = doc.get("template_vmid")
    plan["template_vmid"] = None if template is None else _whole(template, "template_vmid", 100, 999999999)
    next_id = doc.get("next_id")
    plan["next_id"] = None if next_id is None else _band(next_id, "next_id")
    if plan["next_id"] is not None:
        for band in plan["vmid_bands"]:
            require(band["upper"] < plan["next_id"]["lower"] or band["lower"] > plan["next_id"]["upper"],
                    "next_id overlaps a VMID band: the range that hands out free ids must exclude the bands")
    return plan


def token_full_id(token):
    return f"{token['user']}!{token['token_id']}"


def desired_acl(plan):
    """-> {(type, ugid): {(path, role): propagate}}; each plan row holds for the user AND for its token."""
    tokens = {t["name"]: t for t in plan["tokens"]}
    out = {}
    for row in plan["acls"]:
        token = tokens[row["token"]]
        for principal in (("user", token["user"]), ("token", token_full_id(token))):
            out.setdefault(principal, {})[(row["path"], row["role"])] = row["propagate"]
    return out


# ---- what the host holds ---------------------------------------------------------------------------------------------

def _priv_set(value):
    if isinstance(value, str):
        return {p for p in re.split(r"[,;\s]+", value) if p}
    if isinstance(value, dict):
        return {k for k, v in value.items() if v}
    return set(value or [])


def _truthy(value):
    return value in (1, True, "1")


# This machine's own volumes, addresses and routes. JSON, read-only.
_LVM_REPORT = ["--reportformat", "json", "--units", "b", "--nosuffix", "-o"]
LOCAL_NETWORK_READS = [
    ("ip.address", ["ip", "-json", "-4", "address", "show"]),
    ("ip.route", ["ip", "-json", "-4", "route", "show", "table", "all"]),
]
LOCAL_STORE_READS = [
    ("lvs", ["lvs", *_LVM_REPORT, "vg_name,lv_name,lv_size,pool_lv,zero,data_percent"]),
    ("pvs", ["pvs", *_LVM_REPORT, "pv_name,vg_name"]),
    ("lsblk", ["lsblk", "--json", "--list", "--output", "PATH,FSTYPE,MOUNTPOINT"]),
]


def reads(kind, plan, local=False):
    """The read-only calls. Each answers JSON; the shell stores it as <state>/<key>.json. `local`: this machine is
    the plan's node, so its own volumes are read too."""
    if kind == "host-network":
        return list(LOCAL_NETWORK_READS)
    out = [
        ("version", ["pvesh", "get", "/version", "--output-format", "json"]),
        ("administrator", ["pvesh", "get", "/access/roles/Administrator", "--output-format", "json"]),
        ("nodes", ["pvesh", "get", "/nodes", "--output-format", "json"]),
        ("storage", ["pvesh", "get", "/storage", "--output-format", "json"]),
        ("pools", ["pvesh", "get", "/pools", "--output-format", "json"]),
        ("roles", ["pvesh", "get", "/access/roles", "--output-format", "json"]),
        ("users", ["pvesh", "get", "/access/users", "--full", "1", "--output-format", "json"]),
        ("acl", ["pvesh", "get", "/access/acl", "--output-format", "json"]),
        ("options", ["pvesh", "get", "/cluster/options", "--output-format", "json"]),
        ("resources", ["pvesh", "get", "/cluster/resources", "--type", "vm", "--output-format", "json"]),
    ]
    if local:
        out += LOCAL_STORE_READS
    if kind == "identity":
        node = plan["node"]
        out += [
            ("node_status", ["pvesh", "get", f"/nodes/{node}/status", "--output-format", "json"]),
            ("thinpools", ["pvesh", "get", f"/nodes/{node}/disks/lvmthin", "--output-format", "json"]),
            ("corosync", ["pvesh", "get", "/cluster/config/nodes", "--output-format", "json"]),
            ("cluster_status", ["pvesh", "get", "/cluster/status", "--output-format", "json"]),
            ("sdn_zones", ["pvesh", "get", "/cluster/sdn/zones", "--output-format", "json"]),
            ("sdn_vnets", ["pvesh", "get", "/cluster/sdn/vnets", "--output-format", "json"]),
        ]
        out += [(f"network.{name}", ["pvesh", "get", f"/nodes/{name}/network", "--output-format", "json"])
                for name in sorted(plan["networks"])]
        out += LOCAL_NETWORK_READS
    if kind == "verify":
        for token in plan["tokens"]:
            out.append((f"permissions.{token['name']}",
                        ["pveum", "user", "token", "permissions", token["user"], token["token_id"],
                         "--output-format", "json"]))
    return out


def _store_state(state_dir, get):
    """The node's volumes as {(vg, lv): {...}}, {pv: vg}, {device: {fstype, mountpoint}}, and the store's files."""
    def report(key, kind):
        rows = []
        for part in get(key, dict).get("report") or []:
            rows += part.get(kind) or []
        return rows

    lvs = {}
    for row in report("lvs", "lv"):
        size = int(float(row.get("lv_size") or 0))
        lvs[(row.get("vg_name"), row.get("lv_name"))] = {
            "size": size, "pool": row.get("pool_lv") or "", "zero": row.get("zero") == "zero",
            "taken": int(size * float(row.get("data_percent") or 0) / 100)}  # what a thin volume holds of its pool
    devices = {row.get("path"): {"fstype": row.get("fstype"), "mountpoint": row.get("mountpoint")}
               for row in get("lsblk", dict).get("blockdevices") or []}
    files = {}
    for name in STORE_FILES:
        path = Path(state_dir) / f"file.{name}"
        files[name] = path.read_bytes() if path.is_file() else None
    return {"lvs": lvs, "pvs": {row.get("pv_name"): row.get("vg_name") or "" for row in report("pvs", "pv")},
            "devices": devices, "files": files, "enabled": (Path(state_dir) / "file.enabled").is_file()}


def load_state(state_dir):
    """The stored answers -> one dict. A missing or unreadable answer refuses: nothing is decided on a guess."""
    state_dir = Path(state_dir)

    def get(key, kind):
        path = state_dir / f"{key}.json"
        require(path.is_file(), f"the host's answer `{key}` is missing")
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            raise Refused(f"the host's answer `{key}` is not JSON") from None
        require(isinstance(doc, kind), f"the host's answer `{key}` is not a {kind.__name__}")
        return doc

    state = {
        "version": str(get("version", dict).get("version", "")),
        "privileges": _priv_set(get("administrator", dict)),
        "nodes": {n.get("node") for n in get("nodes", list)},
        "storage": {s.get("storage"): s for s in get("storage", list)},
        "pools": {p.get("poolid"): p.get("comment") or "" for p in get("pools", list)},
        "roles": {r.get("roleid"): _priv_set(r.get("privs")) for r in get("roles", list)},
        "users": {},
        "acl": [],
        "vms": [],
        "permissions": {},
    }
    for user in get("users", list):
        tokens = {}
        for token in user.get("tokens") or []:
            tokens[token.get("tokenid")] = {"privsep": _truthy(token.get("privsep", 1)),
                                            "expire": int(token.get("expire") or 0), "comment": token.get("comment") or ""}
        state["users"][user.get("userid")] = {"tokens": tokens, "enable": _truthy(user.get("enable", 1)),
                                              "groups": _priv_set(user.get("groups")), "comment": user.get("comment") or ""}
    for row in get("acl", list):
        state["acl"].append({"path": row.get("path"), "type": row.get("type"), "ugid": row.get("ugid"),
                             "role": row.get("roleid"), "propagate": _truthy(row.get("propagate", 1))})
    for vm in get("resources", list):
        if vm.get("vmid") is not None:
            state["vms"].append({"vmid": int(vm["vmid"]), "pool": vm.get("pool") or "", "node": vm.get("node"),
                                 "running": vm.get("status") == "running", "memory": int(vm.get("maxmem") or 0),
                                 "cpus": int(vm.get("maxcpu") or 0)})
    options = get("options", dict)
    state["migration"] = options.get("migration")
    next_id = options.get("next-id")
    if isinstance(next_id, str):  # the property-string form: lower=<n>,upper=<n>
        next_id = dict(part.split("=", 1) for part in next_id.split(",") if "=" in part)
    if isinstance(next_id, dict) and next_id:
        try:
            state["next_id"] = {"lower": int(next_id["lower"]), "upper": int(next_id["upper"])}
        except (KeyError, TypeError, ValueError):
            raise Refused("the host's next-id range cannot be read") from None
    else:
        state["next_id"] = None
    for path in sorted(state_dir.glob("permissions.*.json")):
        name = path.name[len("permissions."):-len(".json")]
        doc = get(f"permissions.{name}", dict)
        # {path: {privilege: propagate flag}}: a privilege listed with flag 0 is held all the same.
        state["permissions"][name] = {p: set(v) if isinstance(v, dict) else _priv_set(v) for p, v in doc.items()}
    # What only some subcommands read. Absent = not read, and every user of it then refuses or says so.
    state["host"] = {key: get(key, kind) if (state_dir / f"{key}.json").is_file() else None
                     for key, kind in (("node_status", dict), ("thinpools", list), ("corosync", list),
                                       ("cluster_status", list), ("sdn_zones", list), ("sdn_vnets", list),
                                       ("ip.address", list), ("ip.route", list))}
    state["networks"] = {path.name[len("network."):-len(".json")]: get(path.name[:-len(".json")], list)
                         for path in sorted(state_dir.glob("network.*.json"))}
    state["store"] = _store_state(state_dir, get) if (state_dir / "lvs.json").is_file() else None
    config = state_dir / "file.kernel-config"
    state["kernel_config"] = config.read_text(encoding="utf-8", errors="replace") if config.is_file() else None
    # The script's own records: the next-id range from before, and each token it began to make and whose delivery was not
    # confirmed: {full token id: the end date it was made with}.
    state["saved_next_id"] = get("next-id.saved", dict) if (state_dir / "next-id.saved.json").is_file() else None
    records = [get(path.name[:-len(".json")], dict) for path in sorted(state_dir.glob("pending.*.json"))]
    state["pending"] = {record.get("token"): record.get("expire") for record in records}
    return state


def acl_rows_of(state, principal):
    kind, ugid = principal
    return {(r["path"], r["role"]): r["propagate"] for r in state["acl"] if r["type"] == kind and r["ugid"] == ugid}


#: The option of the kernel -> the table of the outer filter that needs it. Its third table is of the family inet, which the
#: firewall of Proxmox needs too (docs/runbooks/relay-agent-outer-filter.md).
KERNEL_OPTIONS = {"CONFIG_NF_TABLES_BRIDGE": "bridge relay_agent_ports", "CONFIG_NF_TABLES_ARP": "arp relay_agent_arp"}


def kernel_options(state):
    """{option: "y", "m" or "n"} of the running kernel. None: it has no file /boot/config-<version>, or that does not name the option."""
    said = {}
    for option in KERNEL_OPTIONS:
        found = re.findall(rf"(?m)^(?:{option}=([ymn])|# {option} is not set)\s*$", state["kernel_config"] or "")
        said[option] = (found[-1] or "n") if found else None
    return said


def kernel_problems(state):
    """Only what the file says refuses. What is not known shows later: the role loads the tables in a namespace of its own before it loads
    them on the host."""
    return [f"this host's kernel was built without {option}, and the outer filter needs it for its table `{KERNEL_OPTIONS[option]}`"
            for option, value in kernel_options(state).items() if value == "n"]


def not_ours(plan, state):
    """-> {("pool" | "user" | "role", id): why}: what has a name of the plan and was not made by this bootstrap. Nothing here is
    changed or removed. The mark is the comment written on every pool, user and token; a role carries none, and is somebody
    else's when a principal that is not ours holds it."""
    out, ours = {}, {u["id"] for u in plan["users"]}
    for pool in plan["pools"]:
        if state["pools"].get(pool["id"], pool["comment"]) != pool["comment"]:
            out["pool", pool["id"]] = f"its comment is {state['pools'][pool['id']]!r}, not the plan's"
    for user in plan["users"]:
        held = state["users"].get(user["id"])
        if held is None:
            continue
        marks = {t["comment"] for t in plan["tokens"] if t["user"] == user["id"]}
        strange = sorted(token_id for token_id, token in held["tokens"].items() if token["comment"] not in marks)
        if held["comment"] != user["comment"]:
            out["user", user["id"]] = f"its comment is {held['comment']!r}, not the plan's"
        elif strange:
            out["user", user["id"]] = f"it has the tokens {strange}, whose comment is not the plan's"
    ours -= {name for kind, name in out if kind == "user"}
    for role in plan["roles"]:
        others = sorted({str(r["ugid"]) for r in state["acl"] if r["role"] == role["id"]
                         and str(r["ugid"]).split("!")[0] not in ours})
        if role["id"] in state["roles"] and others:
            out["role", role["id"]] = f"it is granted to {others}"
        elif (state["roles"].get(role["id"], set(role["privileges"])) != set(role["privileges"])
              and role["id"] not in [r["role"] for r in state["acl"]]):
            out["role", role["id"]] = "it has other privileges than the plan's, and nobody holds it"
    return out


def planned_pool(plan, vmid):
    """The pool a VMID of the plan belongs in, or None. The planner names the agents' pool and band first, then the build's,
    where the template is as well."""
    for pool, band in zip(plan["pools"], plan["vmid_bands"]):
        if band["lower"] <= vmid <= band["upper"]:
            return pool["id"]
    return plan["pools"][-1]["id"] if vmid == plan["template_vmid"] else None


def preflight(plan, state):
    """-> list of problems. Nothing is created on a host that fails one."""
    problems = []
    wanted = set().union(*[set(r["privileges"]) for r in plan["roles"]])
    missing = sorted(wanted - state["privileges"])
    if missing:
        problems.append(f"this host's Administrator role does not know {missing} (Proxmox VE {state['version']}): "
                        "take the difference back to the privilege list, never substitute a wider name")
    for node in plan["nodes"]:
        if node not in state["nodes"]:
            problems.append(f"node {node} is not in this cluster")
    problems += storage_entry_problems(plan, state)
    problems += [f"the {kind} {name} exists and was not made by this bootstrap: {why}"
                 for (kind, name), why in not_ours(plan, state).items()]
    pools = {p["id"] for p in plan["pools"]}
    for vm in state["vms"]:
        want = planned_pool(plan, vm["vmid"])
        if want is not None and vm["pool"] not in pools:
            problems.append(f"VMID {vm['vmid']} is already used by a guest outside the plan's pools")
        elif vm["pool"] in pools and (vm["pool"], vm["node"]) != (want, plan["node"]):
            problems.append(f"VMID {vm['vmid']} is in the pool {vm['pool']} on {vm['node']}, where the plan has no such guest")
    for user in plan["users"]:
        held = state["users"].get(user["id"])
        if held and held["groups"]:
            problems.append(f"user {user['id']} is in groups {sorted(held['groups'])}: a group ACL would widen it")
    problems += cluster_network_problems(plan, state)
    problems += host_network_problems(plan, plan["node"], state["host"]["ip.address"], state["host"]["ip.route"])
    problems += capacity_problems(plan, state)
    problems += store_problems(plan, state)
    problems += kernel_problems(state)
    return problems


# ---- the network -----------------------------------------------------------------------------------------------------

def _ipv4_network(value, prefix=None):
    try:
        text = str(value) if "/" in str(value) or prefix is None else f"{value}/{prefix}"
        return ipaddress.IPv4Network(text, strict=False)
    except ValueError:
        return None


def network_problems(plan, found):
    """`found` is [(network, what it is, node or None, interface or None)]. Each one that overlaps an agent /24 is a
    problem, except a host's own agent VNet interface."""
    problems = []
    for node, row in plan["networks"].items():
        net = ipaddress.IPv4Network(row["cidr"])
        for other, what, where, interface in found:
            if other.prefixlen == 0 or not net.overlaps(other):
                continue
            if where == node and interface == row["vnet"]:
                continue
            problems.append(f"the agent network of {node}, {net}, overlaps {other}: {what}. Allocate another one in "
                            "docs/network-plan.md and kubernetes/infra/relay-agent-sdn/vnets.yaml")
    return problems


def cluster_network_problems(plan, state):
    """What every host can be asked for: the corosync rings, each host's configured interfaces, the SDN objects."""
    host = state["host"]
    for key in ("corosync", "cluster_status", "sdn_zones", "sdn_vnets"):
        require(host[key] is not None, f"the host's answer `{key}` is missing")
    problems, found = [], []
    members = {row.get("name"): row.get("ip") for row in host["cluster_status"] if row.get("type") == "node"}
    for row in host["corosync"]:
        node = row.get("node") or row.get("name")
        rings = {key: value for key, value in row.items() if re.fullmatch(r"ring\d+_addr", key) and value}
        if not rings:
            problems.append(f"corosync names no ring address for {node}: the cluster networks cannot be checked")
        for key, value in sorted(rings.items()):
            # A ring may be written as the name of a node; the cluster status then has its address. Any other name could be on
            # any network, and is refused.
            address = _ipv4_network(value) or _ipv4_network(members.get(value))
            if address is None:
                problems.append(f"corosync {key} of {node} is {value!r}, not an address: its network cannot be checked")
            else:
                found.append((address, f"corosync {key} of {node}", None, None))
    if not host["corosync"]:
        problems.append("corosync names no node: the cluster networks cannot be checked")
    ours = {row["vnet"]: node for node, row in plan["networks"].items()}
    vnets = {row.get("vnet"): row for row in host["sdn_vnets"]}
    for node in sorted(plan["networks"]):
        require(node in state["networks"], f"the host's answer `network.{node}` is missing")
        for row in state["networks"][node]:
            iface = row.get("iface")
            if ours.get(iface) and iface not in vnets:
                problems.append(f"{node} already has an interface {iface} that is not an SDN VNet: the name is taken")
            if row.get("cidr") or row.get("address"):
                net = _ipv4_network(row.get("cidr") or row.get("address"), row.get("netmask") or 24)
                if net is not None:
                    found.append((net, f"interface {iface} of {node}", node, iface))
    zones = {row.get("zone"): row for row in host["sdn_zones"]}
    for node, row in plan["networks"].items():
        zone = zones.get(row["zone"])
        if zone is not None and (zone.get("type") != "simple" or zone.get("nodes") != node):
            problems.append(f"an SDN zone {row['zone']} exists and is not the Simple zone of {node}")
        vnet = vnets.get(row["vnet"])
        if vnet is not None and vnet.get("zone") != row["zone"]:
            problems.append(f"an SDN VNet {row['vnet']} exists in zone {vnet.get('zone')!r}, not in {row['zone']}")
    return problems + network_problems(plan, found)


def host_network_problems(plan, node, addresses, routes):
    """One host's live addresses and routes, as `ip -json` prints them."""
    require(addresses is not None and routes is not None, "this host's addresses and routes were not read")
    found = []
    for link in addresses:
        for entry in link.get("addr_info") or []:
            net = _ipv4_network(entry.get("local"), entry.get("prefixlen"))
            if net is not None:
                found.append((net, f"address of {link.get('ifname')} on {node}", node, link.get("ifname")))
    for route in routes:
        net = _ipv4_network(route.get("dst")) if route.get("dst") != "default" else None
        if net is not None:
            found.append((net, f"route via {route.get('dev')} on {node}", node, route.get("dev")))
    return network_problems(plan, found)


# ---- the public facts of the hosts -------------------------------------------------------------------------------------
#
# docs/runbooks/relay-agent-automation.md, "Host facts". The bootstrap is the one run of this work that is on a host
# and may read /etc/pve; the applier, the Jobs and the plan review only ever see what it reported and a person merged.

API_PORT = 8006


def _interface_networks(state):
    """[(interface of a host, its network)] over every host's configured and this host's live addresses."""
    found = []
    for rows in state["networks"].values():
        for row in rows:
            if row.get("cidr") or row.get("address"):
                value, prefix = row.get("cidr") or row.get("address"), row.get("netmask")
                if "/" in str(value) or prefix:
                    found.append(_ipv4_network(value, prefix))
    for link in state["host"]["ip.address"] or []:
        for entry in link.get("addr_info") or []:
            if entry.get("prefixlen") is not None:
                found.append(_ipv4_network(entry.get("local"), entry["prefixlen"]))
    return {net for net in found if net is not None and net.prefixlen < 32}


def _networks_of(state, addresses, what):
    """The network of each address, as the hosts' interfaces have it: the smallest one that holds it."""
    known, out = _interface_networks(state), set()
    require(bool(addresses), f"the hosts name no address for {what}")
    for address in addresses:
        holding = [net for net in known if address in net]
        require(bool(holding), f"no interface of the hosts is in the network of {address} ({what}): it cannot be told")
        out.add(max(holding, key=lambda net: net.prefixlen))
    return [str(net) for net in sorted(out)]


def link_networks(plan, state):
    """(networks of the corosync rings, networks migration uses), read from the cluster's own answers."""
    host = state["host"]
    for key in ("corosync", "cluster_status", "ip.address"):
        require(host[key] is not None, f"the host's answer `{key}` is missing")
    members = {row.get("name"): row.get("ip") for row in host["cluster_status"] if row.get("type") == "node"}

    def address(value, what):
        try:
            return ipaddress.IPv4Address(str(value))
        except ValueError:
            raise Refused(f"{what} is {value!r}, not an IPv4 address: its network cannot be told") from None

    rings = []
    for row in host["corosync"]:
        node = row.get("node") or row.get("name")
        for key, value in sorted(row.items()):
            if re.fullmatch(r"ring\d+_addr", key) and value:
                # A ring may be written as the name of a node: the cluster status has its address. No other name is known here.
                rings.append(address(members.get(value, value), f"corosync {key} of {node}"))
    corosync = _networks_of(state, rings, "the corosync rings")
    # datacenter.cfg `migration: type=secure,network=<cidr>`; without a network Proxmox migrates between the addresses
    # the cluster knows its members by.
    migration = state["migration"]
    if isinstance(migration, str):
        migration = dict(part.split("=", 1) for part in migration.split(",") if "=" in part)
    require(migration is None or isinstance(migration, dict), "the cluster's `migration` option cannot be read")
    if (migration or {}).get("network"):
        net = _ipv4_network(migration["network"])
        require(net is not None, f"the migration network is {migration['network']!r}, not an IPv4 network")
        return corosync, [str(net)]
    return corosync, _networks_of(state, [address(ip, f"the cluster address of {name}") for name, ip in members.items()],
                                  "migration")


def read_ca(text):
    """The one certificate of /etc/pve/pve-root-ca.pem, in the form the facts have it."""
    text = text.replace("\r\n", "\n").strip() + "\n"
    require("PRIVATE KEY" not in text, "the CA file holds a private key: this is not /etc/pve/pve-root-ca.pem")
    blocks = host_facts.CERTIFICATE.findall(text)
    require(len(blocks) == 1 and text.count("-----BEGIN ") == 1, "the CA file does not hold exactly one certificate")
    return blocks[0]


def certificate_fingerprint(pem):
    return hashlib.sha256(base64.b64decode("".join(pem.strip().splitlines()[1:-1]))).hexdigest()


def api_answers(address, pem, connect=None, timeout=10):
    """The node's API answers at `address` with a certificate that `pem`, and nothing else, vouches for. Only a TLS
    handshake: no request, no credential. `connect` (host, port) is where a TEST has it instead."""
    context = ssl.create_default_context(cadata=pem)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    # Python 3.13 also wants a key usage in the CA certificate and an Authority Key Identifier in the server's, which
    # Proxmox's own CA does not write. The chain, the name and the dates are checked all the same, as the runners do.
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    try:
        with socket.create_connection(connect or (address, API_PORT), timeout=timeout) as raw:
            with context.wrap_socket(raw, server_hostname=address):
                return
    except (OSError, ssl.SSLError) as err:
        raise Refused(f"the API at https://{address}:{API_PORT} does not answer with a certificate of this cluster's CA "
                      f"(/etc/pve/pve-root-ca.pem): {type(err).__name__}: {err}. The runners and the Jobs would refuse it "
                      "too") from None


def read_facts(plan, state, ca_text, now, connect=None):
    """What this host reports, checked, in the form scripts/relay_agent_host_facts.py defines."""
    require(plan["api_address"] is not None, "inventory/hosts.yml names no ansible_host for the node: its API cannot be asked")
    pem = read_ca(ca_text)
    api_answers(plan["api_address"], pem, connect)
    corosync, migration = link_networks(plan, state)
    try:
        return host_facts.reported({
            "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "proxmox_ca_certificate": pem,
            "corosync_link_networks": corosync, "migration_networks": migration})
    except host_facts.Problem as err:
        raise Refused(str(err)) from None


# ---- capacity ----------------------------------------------------------------------------------------------------------

def _ours(plan, vm):
    pools = {p["id"] for p in plan["pools"]}
    return (vm["pool"] in pools or vm["vmid"] == plan["template_vmid"]
            or any(b["lower"] <= vm["vmid"] <= b["upper"] for b in plan["vmid_bands"]))


def _reading(row, key, what, most=None):
    """A figure the host must have answered: a missing one is not a zero."""
    try:
        value = int(float(row[key]))
    except (KeyError, TypeError, ValueError):
        raise Refused(f"the host did not answer `{key}` of {what}") from None
    require(0 <= value and (most is None or value <= most), f"`{key}` of {what} is {value}: that cannot be")
    return value


def _measure(plan, state):
    """The node's memory and thin pool in one dict; refuses an answer it cannot read."""
    status, pools = state["host"]["node_status"], state["host"]["thinpools"]
    require(status is not None and pools is not None, "the node's memory and thin pools were not read")
    memory = status.get("memory") or {}
    total = _reading(memory, "total", "its memory")
    # `available` is the kernel's own figure where this Proxmox version reports it.
    available = (_reading(memory, "available", "its memory", total) if memory.get("available") is not None
                 else total - _reading(memory, "used", "its memory", total))
    require(total > 0, "the node's memory cannot be read")
    store = plan["store"]
    row = next((p for p in pools if (p.get("vg"), p.get("lv")) == (store["source_vg"], store["source_pool"])), None)
    require(row is not None, f"{plan['node']} has no thin pool {store['source_vg']}/{store['source_pool']}")
    size, meta_size = _reading(row, "lv_size", "the source thin pool"), _reading(row, "metadata_size", "the source thin pool")
    data, meta = _reading(row, "used", "the source thin pool", size), _reading(row, "metadata_used", "the source thin pool", meta_size)
    require(size > 0 and meta_size > 0, "the size of the source thin pool cannot be read")
    here = [vm for vm in state["vms"] if vm["node"] == plan["node"] and vm["running"]]
    return {"total": total, "available": available, "pool_size": size, "pool_used": data,
            "metadata_percent": 100.0 * meta / meta_size, "guests": here,
            "cpus": int((status.get("cpuinfo") or {}).get("cpus") or 0)}


def capacity_problems(plan, state):
    seen, need, guest = _measure(plan, state), plan["capacity"], plan["guest"]
    problems = []
    unset = sorted(key for key, value in guest.items() if value is None)
    if unset:
        problems.append(f"the size of a guest is not chosen in kubernetes/infra/relay-agent-identity/site.yaml ({unset}): "
                        "its room on the node cannot be checked")
    else:
        running = sum(1 for vm in seen["guests"] if _ours(plan, vm))
        wanted = (max(need["guests"] - running, 0) * guest["memory_mib"] + need["memory_reserve_mib"]) * MIB
        if seen["available"] < wanted:
            problems.append(f"{plan['node']} has {seen['available'] // MIB} MiB of memory available; {need['guests']} "
                            f"guest(s) of {guest['memory_mib']} MiB and the reserve need {wanted // MIB} MiB")
        # The template, the test VM and `guests` more VMs of its size, each at its full size: the pool is thin, so this is the
        # worst case. An agent VM has a larger workspace, and comes when the test VM is gone (relay-agent-bootstrap.md, "The store").
        full = guest["root_gib"] + (need["guests"] + 1) * (guest["root_gib"] + guest["workspace_gib"])
        if full > plan["store"]["pool_gib"]:
            problems.append(f"the store has {plan['store']['pool_gib']} GiB for VM disks; the template, the test VM and "
                            f"{need['guests']} more of the test VM's size can grow to {full} GiB")
    store, limit = plan["store"], need["source_pool_max_percent"]
    volume = state["store"]["lvs"].get((store["source_vg"], STORE_LV)) if state["store"] is not None else None
    # As if the store were full: what is used now, and what the store has not taken yet.
    after = seen["pool_used"] + store["size_gib"] * GIB - (volume["taken"] if volume else 0)
    if 100.0 * after / seen["pool_size"] > limit:
        problems.append(f"{store['source_vg']}/{store['source_pool']} on {plan['node']} would be "
                        f"{100.0 * after / seen['pool_size']:.0f} % full with the store ({store['size_gib']} GiB) in use; "
                        f"the limit is {limit} %")
    if seen["metadata_percent"] > limit:
        problems.append(f"the metadata of {store['source_vg']}/{store['source_pool']} is {seen['metadata_percent']:.0f} % full")
    return problems


def readings(plan, state):
    """What the preflight measured, for the owner to see. Nothing here has to be typed anywhere."""
    seen, store = _measure(plan, state), plan["store"]
    configured = sum(vm["memory"] for vm in seen["guests"])
    held = state["next_id"]
    return [
        f"{plan['node']}: memory {seen['available'] // MIB} MiB available of {seen['total'] // MIB} MiB; its "
        f"{len(seen['guests'])} running guests are configured with {configured // MIB} MiB and "
        f"{sum(vm['cpus'] for vm in seen['guests'])} vCPU on {seen['cpus']} threads",
        f"{store['source_vg']}/{store['source_pool']}: {seen['pool_used'] // GIB} of {seen['pool_size'] // GIB} GiB used "
        f"({100.0 * seen['pool_used'] / seen['pool_size']:.0f} %), metadata {seen['metadata_percent']:.0f} %; the store "
        f"is {store['size_gib']} GiB of it",
        f"next-id range now: {'the default' if held is None else str(held['lower']) + '-' + str(held['upper'])}; "
        f"the plan: {plan['next_id']['lower']}-{plan['next_id']['upper']}" if plan["next_id"] else "next-id: not planned",
        "agent networks: " + ", ".join(f"{node} {row['cidr']}" for node, row in sorted(plan["networks"].items())),
        *(f"the kernel option {option} for the table `{KERNEL_OPTIONS[option]}` of the outer filter: {value or 'not known'}"
          for option, value in kernel_options(state).items()),
    ]


# ---- the store -------------------------------------------------------------------------------------------------------

def store_files(plan):
    """{name: content} of what the node gets in its root file system for the store."""
    store = plan["store"]
    unit = f"""# Written by scripts/relay-agent-owner-bootstrap.sh (identity) from identity.yaml. DO NOT EDIT.
# The store of the Relay agent VMs: docs/runbooks/relay-agent-bootstrap.md, "The store". No unit requires this
# one: when it fails, the agent storages are offline and the host starts as usual.
[Unit]
Description=Relay agent VM store ({store['source_vg']}/{STORE_LV}, {store['size_gib']} GiB) and its volume group {store['vg']}
After=lvm2-monitor.service lvm-activate-{store['source_vg']}.service
Before=pvedaemon.service pvestatd.service pve-guests.service
ConditionPathExists=/usr/local/sbin/relay-agent-store

[Service]
Type=oneshot
RemainAfterExit=yes
Environment=RELAY_AGENT_STORE_LV={store['source_vg']}/{STORE_LV}
Environment=RELAY_AGENT_STORE_DM={STORE_DM}
Environment=RELAY_AGENT_STORE_VG={store['vg']}
Environment=RELAY_AGENT_STORE_IMAGE_DIR={IMAGE_DIR}
ExecStart=/usr/local/sbin/relay-agent-store start
ExecReload=/usr/local/sbin/relay-agent-store start
ExecStop=/usr/local/sbin/relay-agent-store stop
TimeoutStartSec=120

[Install]
WantedBy=multi-user.target
"""
    script = Path(__file__).resolve().with_name("relay-agent-store.sh").read_text(encoding="utf-8")
    return {"relay-agent-store": script, STORE_UNIT: unit}


def storage_entries(plan):
    """The two Proxmox storages: {id: (type, {option: value})}."""
    store = plan["store"]
    return {
        store["vm_disk_id"]: ("lvmthin", {"vgname": store["vg"], "thinpool": store["pool"], "content": "images",
                                          "nodes": plan["node"]}),
        store["image_id"]: ("dir", {"path": IMAGE_DIR, "content": "import,snippets", "is_mountpoint": "yes",
                                    "nodes": plan["node"]}),
    }


def storage_entry_problems(plan, state):
    """A storage with one of our ids must be ours: the ACL rows name it."""
    problems = []
    for storage_id, (kind, options) in storage_entries(plan).items():
        held = state["storage"].get(storage_id)
        if held is None:
            continue
        if held.get("type") != kind:
            problems.append(f"storage {storage_id} exists and is of type {held.get('type')}, not {kind}")
            continue
        for key, value in options.items():
            got = held.get(key)
            same = (set(str(got or "").split(",")) == set(value.split(",")) if key in ("content", "nodes")
                    else str(got) in ("1", "yes") if key == "is_mountpoint" else got == value)
            if not same:
                problems.append(f"storage {storage_id} exists with {key} {got!r}, the plan says {value!r}")
    return problems


def store_problems(plan, state):
    """What is on the node under the store's names and is not the store."""
    held, store, problems = state["store"], plan["store"], []
    require(held is not None, f"the volumes of {plan['node']} were not read: run this on {plan['node']}")
    volume = held["lvs"].get((store["source_vg"], STORE_LV))
    if volume is not None:
        if volume["pool"] != store["source_pool"]:
            problems.append(f"{store['source_vg']}/{STORE_LV} exists and is not a volume of the pool {store['source_pool']}")
        elif volume["size"] != store["size_gib"] * GIB:
            problems.append(f"the store is {volume['size'] // GIB} GiB and the plan says {store['size_gib']}: the size of an "
                            "existing store is not changed here (docs/runbooks/relay-agent-bootstrap.md, \"The store\")")
    strangers = sorted(pv for pv, vg in held["pvs"].items() if vg == store["vg"] and pv != STORE_DEVICE)
    if strangers:
        problems.append(f"a volume group {store['vg']} exists on {strangers}, outside the store")
    if volume is None and STORE_DEVICE in held["devices"]:
        problems.append(f"{STORE_DEVICE} exists and {store['source_vg']}/{STORE_LV} does not")
    inside, signature = held["pvs"].get(STORE_DEVICE), (held["devices"].get(STORE_DEVICE) or {}).get("fstype")
    if inside not in (None, "", store["vg"]) or inside is None and signature:
        problems.append(f"{STORE_DEVICE} holds {inside or signature}, not the volume group {store['vg']}")
    pool, image = held["lvs"].get((store["vg"], store["pool"])), held["lvs"].get((store["vg"], IMAGE_LV))
    if pool is not None and not pool["zero"]:
        problems.append(f"the thin pool {store['vg']}/{store['pool']} does not zero its blocks: one agent could read "
                        "what another left")
    for name, made, gib in ((store["pool"], pool, store["pool_gib"]), (IMAGE_LV, image, store["image_gib"])):
        if made is not None and (made["pool"] or made["size"] != gib * GIB):
            problems.append(f"{store['vg']}/{name} is {made['size'] // GIB} GiB{' in ' if made['pool'] else ''}{made['pool']}, the "
                            f"plan says {gib} GiB: an existing store is not changed here")
    image = held["devices"].get(f"/dev/mapper/{store['vg']}-{IMAGE_LV}")
    if image is not None and image["fstype"] not in (None, "", "ext4"):
        problems.append(f"the image volume holds a {image['fstype']} file system")
    return problems


def store_steps(plan, state):
    """The store and its two storages, each part only when it is missing. Nothing existing is resized or formatted."""
    store, held = plan["store"], state["store"]
    require(held is not None, f"the volumes of {plan['node']} were not read: run this on {plan['node']}")
    steps, unit = [], ("systemctl", "reload-or-restart", STORE_UNIT)
    image, exists = held["devices"].get(f"/dev/mapper/{store['vg']}-{IMAGE_LV}"), (store["source_vg"], STORE_LV) in held["lvs"]
    # What is inside a store that is there and not mapped, or not active, cannot be seen: nothing is made in it on a guess.
    unseen = exists and (STORE_DEVICE not in held["devices"] or ((store["vg"], IMAGE_LV) in held["lvs"] and image is None))
    if not exists:
        steps.append(("run", "lvcreate", "--yes", "--type", "thin", "--virtualsize", f"{store['size_gib']}G",
                      "--thinpool", store["source_pool"], "--name", STORE_LV, store["source_vg"]))
    changed = [name for name, content in store_files(plan).items() if held["files"][name] != content.encode("utf-8")]
    for name in changed:
        steps.append(("install", name, *STORE_FILES[name]))
    if changed or not held["enabled"]:
        steps.append(("run", "systemctl", "daemon-reload"))
        steps.append(("run", "systemctl", "enable", STORE_UNIT))
    inside = []   # what is to be made in the store
    if store["vg"] not in held["pvs"].values():
        # Without --yes: LVM itself then refuses a device that holds something.
        inside.append(("run", "vgcreate", store["vg"], STORE_DEVICE))
    if (store["vg"], store["pool"]) not in held["lvs"]:
        # --zero y: a block an earlier guest wrote is zeroed before another guest can read it.
        inside.append(("run", "lvcreate", "--yes", "--type", "thin-pool", "--size", f"{store['pool_gib']}G",
                       "--poolmetadatasize", f"{store['metadata_gib']}G", "--zero", "y", "--name", store["pool"], store["vg"]))
    if (store["vg"], IMAGE_LV) not in held["lvs"]:
        inside.append(("run", "lvcreate", "--yes", "--type", "linear", "--size", f"{store['image_gib']}G",
                       "--name", IMAGE_LV, store["vg"]))
    if (store["vg"], IMAGE_LV) not in held["lvs"] or (image is not None and not image["fstype"]):
        inside.append(("empty", f"/dev/{store['vg']}/{IMAGE_LV}"))
        inside.append(("run", "mkfs.ext4", "-q", "-L", "relay-agent-img", f"/dev/{store['vg']}/{IMAGE_LV}"))
    # Before anything is made in the store: the unit's script refuses a device of that name which is not this volume.
    if changed or not exists or unseen or inside:
        steps.append(("run", *unit))
    if unseen:
        return [*steps, ("reread", "what is in the store, now that it is mapped")]
    steps += inside
    if image is None or image["mountpoint"] != IMAGE_DIR:
        steps.append(("run", *unit))
    for storage_id, (kind, options) in storage_entries(plan).items():
        if storage_id not in state["storage"]:
            flags = [part for key, value in options.items() for part in (f"--{key}", value)]
            steps.append(("run", "pvesm", "add", kind, storage_id, *flags))
    return steps


def store_teardown_steps(plan, state):
    """The reverse. Never while a guest of this work exists, or while the store holds a volume it did not make."""
    store, held = plan["store"], state["store"]
    require(held is not None, f"the volumes of {plan['node']} were not read: run this on {plan['node']}")
    guests = sorted(vm["vmid"] for vm in state["vms"] if _ours(plan, vm))
    others = sorted(lv for vg, lv in held["lvs"] if vg == store["vg"] and lv not in (store["pool"], IMAGE_LV))
    present = [storage_id for storage_id in storage_entries(plan) if storage_id in state["storage"]]
    volume = (store["source_vg"], STORE_LV) in held["lvs"]
    files = [name for name, content in held["files"].items() if content is not None]
    if not (present or volume or files):
        return []
    if guests or others:
        return [("blocked", f"the store may still hold disks (guests {guests}, volumes {others}): its storages and its "
                            "volume stay. Destroy the guests through the applier, never here")]
    wrong = storage_entry_problems(plan, state) + store_problems(plan, state)
    if volume and STORE_UNIT not in files:
        wrong.append(f"{STORE_UNIT}, which says what is mapped, is not installed")
    if wrong:
        return [("blocked", f"the store is not the plan's: {'; '.join(wrong)}. Its storages and its volume stay")]
    # The unit's script refuses a mapped device that is not this volume, so what is read inside it is what goes with it.
    steps = [("run", "systemctl", "reload-or-restart", STORE_UNIT)] if volume else []
    if volume and STORE_DEVICE not in held["devices"]:
        return [*steps, ("reread", "what is in the store, now that it is mapped")]
    if volume and held["pvs"].get(STORE_DEVICE) != store["vg"]:
        return [("blocked", f"no volume group {store['vg']} can be read in the store, so what it holds is not known: it stays. "
                            "`identity` finishes a store that was only begun")]
    steps += [("run", "pvesm", "remove", storage_id) for storage_id in reversed(present)]
    if STORE_UNIT in files:
        steps.append(("run", "systemctl", "disable", "--now", STORE_UNIT))
    if volume:
        steps.append(("run", "lvremove", "--yes", f"{store['source_vg']}/{STORE_LV}"))
    steps += [("uninstall", STORE_FILES[name][0]) for name in files]
    if files:
        steps.append(("run", "systemctl", "daemon-reload"))
    return steps


# ---- the commands ----------------------------------------------------------------------------------------------------

def _acl_flag(kind):
    return "--users" if kind == "user" else "--tokens"


def _acl_modify(principal, path, role, propagate):
    return ("run", "pveum", "acl", "modify", path, _acl_flag(principal[0]), principal[1],
            "--roles", role, "--propagate", "1" if propagate else "0")


def _acl_delete(principal, path, role):
    return ("run", "pveum", "acl", "delete", path, _acl_flag(principal[0]), principal[1], "--roles", role)


def _mint(plan, state, token, now):
    """The steps that make a token. Its rows are part of the mint: the script delivers the secret when the token has them. A
    token of that name can only be there when a run was cut off before it knew of a delivery; then it is replaced."""
    full_id, bao = token_full_id(token), token["openbao"]
    left = state["users"].get(token["user"], {}).get("tokens", {}).get(token["token_id"])
    steps = []
    if left is not None:
        require(left["expire"] == state["pending"].get(full_id),
                f"the token {full_id} exists and is not the one this bootstrap began to make: it is left alone")
        steps = [("note", f"token {full_id}: a run was cut off before its delivery was confirmed; it is replaced"),
                 ("run", "pveum", "user", "token", "remove", token["user"], token["token_id"])]
    rows = desired_acl(plan)[("token", full_id)].items()
    return [*steps, ("mint", token["name"], token["user"], token["token_id"], str(now + token["expire_days"] * 86400),
                     token["comment"], bao["mount"], bao["path"], bao["field"],
                     *[field for (path, role), propagate in rows for field in (path, role, "1" if propagate else "0")])]


def _delivered(state, token):
    """The token is there, and no record says that its delivery was not confirmed."""
    return (token["token_id"] in state["users"].get(token["user"], {}).get("tokens", {})
            and token_full_id(token) not in state["pending"])


def _token_acl_steps(plan, state, token):
    steps = []
    principal = ("token", token_full_id(token))
    held = acl_rows_of(state, principal)
    for (path, role), propagate in desired_acl(plan)[principal].items():
        if held.get((path, role)) != propagate:
            steps.append(_acl_modify(principal, path, role, propagate))
    return steps


def identity_steps(plan, state, now):
    """Everything `identity` does, in order. Empty on a host that already matches the plan."""
    steps = []
    for pool in plan["pools"]:
        if pool["id"] not in state["pools"]:
            steps.append(("run", "pveum", "pool", "add", pool["id"], "--comment", pool["comment"]))
    for role in plan["roles"]:
        privs = ",".join(role["privileges"])
        if role["id"] not in state["roles"]:
            steps.append(("run", "pveum", "role", "add", role["id"], "--privs", privs))
        elif state["roles"][role["id"]] != set(role["privileges"]):
            steps.append(("run", "pveum", "role", "modify", role["id"], "--privs", privs, "--append", "0"))
    for user in plan["users"]:
        if user["id"] not in state["users"]:
            steps.append(("run", "pveum", "user", "add", user["id"], "--comment", user["comment"]))
    steps.extend(store_steps(plan, state))
    if plan["next_id"] is not None and state["next_id"] != plan["next_id"]:
        steps.append(("save-next-id", json.dumps(state["next_id"], sort_keys=True)))
        steps.append(("run", "pvesh", "set", "/cluster/options", "--next-id",
                      f"lower={plan['next_id']['lower']},upper={plan['next_id']['upper']}"))
    wanted = desired_acl(plan)
    for token in plan["tokens"]:
        principal = ("user", token["user"])
        held = acl_rows_of(state, principal)
        for (path, role), propagate in wanted[principal].items():
            if held.get((path, role)) != propagate:
                steps.append(_acl_modify(principal, path, role, propagate))
    for token in plan["tokens"]:
        if _delivered(state, token):
            steps.append(("note", f"token {token_full_id(token)} exists and is not minted again; "
                                  f"to replace it, change its token_id by pull request and run: rotate {token['name']}"))
            steps.extend(_token_acl_steps(plan, state, token))
        else:
            steps.extend(_mint(plan, state, token, now))
    # Rows a principal of the plan still holds from an earlier plan (a moved path, a dropped role).
    for principal, rows in wanted.items():
        for (path, role) in sorted(set(acl_rows_of(state, principal)) - set(rows)):
            steps.append(_acl_delete(principal, path, role))
    return steps


def rotate_steps(plan, state, name, retire_old, now):
    tokens = {t["name"]: t for t in plan["tokens"]}
    require(name in tokens, f"no token named {name} in the plan (known: {sorted(tokens)})")
    token = tokens[name]
    existing = state["users"].get(token["user"])
    require(existing is not None, f"user {token['user']} does not exist: run identity first")
    steps = []
    if retire_old:
        require(_delivered(state, token),
                f"the planned token {token_full_id(token)} does not exist yet, or its delivery was not confirmed: rotate "
                "without --retire-old first")
        new = existing["tokens"][token["token_id"]]
        require(new["privsep"] and new["expire"] > now and not _token_acl_steps(plan, state, token),
                f"the token {token_full_id(token)} has expired or has not all of its rights: run identity first")
        for old in sorted(set(existing["tokens"]) - {token["token_id"]}):
            principal = ("token", f"{token['user']}!{old}")
            for (path, role) in sorted(acl_rows_of(state, principal)):
                steps.append(_acl_delete(principal, path, role))
            steps.append(("run", "pveum", "user", "token", "remove", token["user"], old))
        return steps
    require(not _delivered(state, token),
            f"token {token_full_id(token)} already exists. A rotation mints a NEW token id: change token_id in the "
            "identity file by pull request, then run rotate again")
    return _mint(plan, state, token, now)


def teardown_steps(plan, state):
    """Reverse of identity. Never a guest: no step names a VM, and while one of this work is there nothing is removed at
    all. What destroys it is the applier and the hub, and they need the tokens this would take away."""
    guests = sorted(vm["vmid"] for vm in state["vms"] if _ours(plan, vm))
    require(not guests, f"the guests {guests} of this work still exist. Destroy them first, through the hub and the applier: "
                        "their tokens are what a teardown removes")
    strange = not_ours(plan, state)
    steps = [("blocked", f"the {kind} {name} was not made by this bootstrap: {why}") for (kind, name), why in strange.items()]
    for user in reversed([u["id"] for u in plan["users"]]):
        if ("user", user) in strange:
            continue
        held = state["users"].get(user)
        for token_id in sorted(held["tokens"]) if held else []:
            principal = ("token", f"{user}!{token_id}")
            for (path, role) in sorted(acl_rows_of(state, principal)):
                steps.append(_acl_delete(principal, path, role))
            steps.append(("run", "pveum", "user", "token", "remove", user, token_id))
        for (path, role) in sorted(acl_rows_of(state, ("user", user))):
            steps.append(_acl_delete(("user", user), path, role))
        if held:
            steps.append(("run", "pveum", "user", "delete", user))
    for role in reversed(plan["roles"]):
        if role["id"] not in state["roles"] or ("role", role["id"]) in strange:
            continue
        if state["roles"][role["id"]] != set(role["privileges"]):
            steps.append(("blocked", f"the role {role['id']} does not hold the privileges of the plan: it stays"))
        else:
            steps.append(("run", "pveum", "role", "delete", role["id"]))
    for pool in reversed(plan["pools"]):
        if pool["id"] in state["pools"] and ("pool", pool["id"]) not in strange:
            steps.append(("run", "pveum", "pool", "delete", pool["id"]))
    steps.extend(store_teardown_steps(plan, state))
    if plan["next_id"] is not None and state["next_id"] == plan["next_id"]:
        saved = state.get("saved_next_id")
        if saved is None:
            steps.append(("blocked", "the next-id range from before the bootstrap is not recorded on this host: "
                                     "run teardown on the host `identity` ran on, or set it back by hand"))
        elif saved.get("value") is None:
            steps.append(("run", "pvesh", "set", "/cluster/options", "--delete", "next-id"))
        else:
            before = _band(saved["value"], "the saved next-id")
            steps.append(("run", "pvesh", "set", "/cluster/options", "--next-id",
                          f"lower={before['lower']},upper={before['upper']}"))
    return steps


def verify(plan, state, now, rotated=None):
    """-> list of differences between the host and the plan. Empty means the read-back equals the plan. `rotated` names a token
    that was just replaced: the one before it is still there, because its retirement is a run of its own."""
    problems = [f"the {kind} {name} was not made by this bootstrap: {why}" for (kind, name), why in not_ours(plan, state).items()]
    for pool in plan["pools"]:
        if pool["id"] not in state["pools"]:
            problems.append(f"pool {pool['id']} is missing")
    role_privs = {r["id"]: set(r["privileges"]) for r in plan["roles"]}
    for role_id, privs in role_privs.items():
        held = state["roles"].get(role_id)
        if held is None:
            problems.append(f"role {role_id} is missing")
        elif held != privs:
            problems.append(f"role {role_id}: extra {sorted(held - privs)}, missing {sorted(privs - held)}")
    wanted = desired_acl(plan)
    for token in plan["tokens"]:
        user = state["users"].get(token["user"])
        if user is None:
            problems.append(f"user {token['user']} is missing")
            continue
        if not user["enable"]:
            problems.append(f"user {token['user']} is disabled")
        if user["groups"]:
            problems.append(f"user {token['user']} is in groups {sorted(user['groups'])}")
        held_token = user["tokens"].get(token["token_id"])
        if held_token is None:
            problems.append(f"token {token_full_id(token)} is missing")
        else:
            if not held_token["privsep"]:
                problems.append(f"token {token_full_id(token)} is NOT privilege-separated")
            if held_token["expire"] == 0:
                problems.append(f"token {token_full_id(token)} never expires")
            elif held_token["expire"] <= now:
                problems.append(f"token {token_full_id(token)} has expired")
            if not _delivered(state, token):
                problems.append(f"token {token_full_id(token)}: no run confirmed that OpenBao has it (run identity again)")
        extra = sorted(set(user["tokens"]) - {token["token_id"]})
        if extra and not (token["name"] == rotated and len(extra) == 1):
            problems.append(f"user {token['user']} holds tokens outside the plan: {extra} "
                            f"(after a rotation: rotate {token['name']} --retire-old)")
        for principal in (("user", token["user"]), ("token", token_full_id(token))):
            held, want = acl_rows_of(state, principal), wanted[principal]
            for key in sorted(set(want) - set(held)):
                problems.append(f"{principal[0]} {principal[1]}: no ACL {key[1]} on {key[0]}")
            for key in sorted(set(held) - set(want)):
                problems.append(f"{principal[0]} {principal[1]}: ACL {key[1]} on {key[0]} is not in the plan")
            for key in sorted(set(held) & set(want)):
                if held[key] != want[key]:
                    problems.append(f"{principal[0]} {principal[1]}: ACL {key[1]} on {key[0]} has propagate "
                                    f"{int(held[key])}, the plan says {int(want[key])}")
        # The effective permissions Proxmox computes for the token, path by path.
        effective = state["permissions"].get(token["name"])
        if effective is None:
            problems.append(f"token {token_full_id(token)}: its effective permissions were not read")
            continue
        expected = {}
        for row in plan["acls"]:
            if row["token"] == token["name"]:
                expected.setdefault(row["path"], set()).update(role_privs[row["role"]])
        spreading = [r["path"] for r in plan["acls"] if r["token"] == token["name"] and r["propagate"]]
        for path, privs in sorted(expected.items()):
            if effective.get(path, set()) != privs:
                got = effective.get(path, set())
                problems.append(f"token {token_full_id(token)} on {path}: effective extra {sorted(got - privs)}, "
                                f"missing {sorted(privs - got)}")
        for path, privs in sorted(effective.items()):
            if path in expected or not privs:
                continue
            # A propagating row shows below its own path, and a pool grant on the pool's members, which are guests of
            # the plan. Anything else, or a privilege that the row or the token's row on that guest's pool does not carry, is a
            # finding.
            if any(path.startswith(parent + "/") and privs <= expected[parent] for parent in spreading):
                continue
            guest = re.fullmatch(r"/vms/([0-9]{1,9})", path)
            pool = planned_pool(plan, int(guest[1])) if guest else None
            if pool is None or not privs <= expected.get(f"/pool/{pool}", set()):
                problems.append(f"token {token_full_id(token)} holds {sorted(privs)} on {path}, outside the plan")
    if plan["next_id"] is not None and state["next_id"] != plan["next_id"]:
        problems.append(f"next-id is {state['next_id']}, the plan says {plan['next_id']}")
    problems += [f"storage {storage_id} is missing" for storage_id in storage_entries(plan)
                 if storage_id not in state["storage"]]
    problems += storage_entry_problems(plan, state)
    if state["store"] is not None:
        problems += store_problems(plan, state)
        problems += [f"the store is not complete: `{' '.join(step[1:])}` is still to do" for step in store_steps(plan, state)
                     if step[0] in ("run", "install") and step[1] != "pvesm"]
    return problems


def host_source(plan):
    """/etc/relay-agent-host/source.json, exactly what ansible/roles/relay_agent_host_pull's wrapper reads: where
    the host may fetch from and which tags are releases. No secret, no key material."""
    return {"mirror_url": plan["host_pull"]["mirror_url"], "tag_pattern": plan["host_pull"]["tag_pattern"]}


# ---- what apt would do on the host -----------------------------------------------------------------------------------

#: What `LC_ALL=C apt-get --simulate install` prints, as apt 3.0.4 of Debian 13 does. One line a step, `Inst NAME [VERSION THAT IS THERE]
#: (NEW VERSION FROM WHERE [ARCH])`, `Remv NAME [VERSION]`, `Conf NAME (VERSION ...)`, and one line with the sums.
APT_STEP_RE = re.compile(r"(Inst|Conf|Remv|Purg) ([a-z0-9][a-z0-9+.:-]*)(?: \[([^\] ]+)\])?(?: \(([^) ]+)(?: .*)?\))?(?: \[[^\]]*\])?")
APT_SUM_RE = re.compile(r"(\d+) upgraded, (\d+) newly installed, (?:(\d+) reinstalled, )?(?:(\d+) downgraded, )?(\d+) to remove and \d+ not upgraded\.")


def apt_changes(answer, wanted):
    """-> ([(name, version)] that would be new on the host, [text] for each package that is there and would not stay as it is).
    An answer that does not say both beyond doubt is refused: the steps have to be as many as the sums say, and add what was asked for."""
    new, replaced, removed, configured, sums = {}, {}, {}, {}, []
    for line in answer.splitlines():
        if line.startswith(("Inst ", "Conf ", "Remv ", "Purg ")):
            step = APT_STEP_RE.fullmatch(line)
            require(step is not None, f"apt's answer has a line that is not understood: {line}")
            kind, name, now, then = step.groups()
            require((now if kind in ("Remv", "Purg") else then) is not None, f"apt's answer has a line without its version: {line}")
            if kind == "Conf":
                configured[name] = then
            elif kind != "Inst":
                removed[name] = now
            elif now is None:
                new[name] = then
            else:
                replaced[name] = (now, then)
        elif APT_SUM_RE.fullmatch(line):
            sums.append([int(number or 0) for number in APT_SUM_RE.fullmatch(line).groups()])
    require(len(sums) == 1, "apt's answer does not say once how many packages it would change")
    upgraded, added, again, downgraded, gone = sums[0]
    require((len(replaced), len(new), len(removed)) == (upgraded + again + downgraded, added, gone),
            "apt's answer names other steps than its sums say")
    require(set(wanted) <= set(new), f"apt's answer does not install {', '.join(sorted(set(wanted) - set(new)))}")
    return list(new.items()), [
        *(f"WOULD CHANGE {name}, which this host has: {now} -> {then}" for name, (now, then) in replaced.items()),
        *(f"WOULD REMOVE {name}, which this host has: {now}" for name, now in removed.items()),
        *(f"WOULD FINISH the install of {name} {then}, which was left half done on this host" for name, then in configured.items()
          if name not in new and name not in replaced)]


# ---- command line ----------------------------------------------------------------------------------------------------

def _load_plan_file(path):
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except ValueError:
        raise Refused("the identity plan is not JSON") from None
    return check_plan(doc)


def _emit(rows):
    for row in rows:
        for field in row:
            require(not any(c in field for c in "\x1f\n\r"), "a step field holds a separator")
        sys.stdout.write("\x1f".join(row) + "\n")


def main(argv=None, stdin=None, opener=None):
    stdin = stdin or sys.stdin
    parser = argparse.ArgumentParser(prog="relay_agent_bootstrap_lib.py", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("plan-check")
    sub.add_parser("node").add_argument("--plan", required=True)
    p = sub.add_parser("render")
    p.add_argument("--plan", required=True)
    p.add_argument("--out", required=True)
    p = sub.add_parser("host-network")
    p.add_argument("--plan", required=True)
    p.add_argument("--state", required=True)
    p.add_argument("--node", required=True)
    sub.add_parser("openbao-target").add_argument("--defaults", required=True)
    for name in ("reads", "steps"):
        p = sub.add_parser(name)
        p.add_argument("kind", choices=("identity", "rotate", "teardown", "verify", "preflight", "host-network"))
        p.add_argument("--plan", required=True)
        p.add_argument("--local", action="store_true")
        if name == "steps":
            p.add_argument("--state", required=True)
            p.add_argument("--token")
            p.add_argument("--retire-old", action="store_true")
    for name in ("preflight", "verify"):
        p = sub.add_parser(name)
        p.add_argument("--plan", required=True)
        p.add_argument("--state", required=True)
    p.add_argument("--rotated")
    p = sub.add_parser("token-made")
    p.add_argument("--token", required=True)
    p.add_argument("--expire", required=True, type=int)
    p = sub.add_parser("host-facts")
    for arg in ("--plan", "--state", "--ca", "--out"):
        p.add_argument(arg, required=True)
    p.add_argument("--connect", default="")
    for name in ("bao-reach", "bao-login", "bao-check", "deliver", "deliver-facts", "bao-release-fingerprint", "bao-revoke-self"):
        p = sub.add_parser(name)
        p.add_argument("--addr", default="")
        p.add_argument("--ca-file", default="")
        p.add_argument("--connect-to", default="")
        if name == "bao-check":
            p.add_argument("--plan", required=True)
            p.add_argument("--only", choices=("host-facts",))
        elif name == "deliver-facts":
            p.add_argument("--facts", required=True)
        elif name == "bao-release-fingerprint":
            p.add_argument("--name", required=True)
        elif name == "deliver":
            for arg in ("--mount", "--path", "--field", "--expect"):
                p.add_argument(arg, required=True)
    sub.add_parser("host-source").add_argument("--plan", required=True)
    sub.add_parser("fingerprint").add_argument("file")
    sub.add_parser("apt-changes").add_argument("package", nargs="+")
    args = parser.parse_args(argv)

    try:
        if args.cmd == "plan-check":
            try:
                doc = json.load(stdin)
            except ValueError:
                raise Refused("the identity plan is not JSON") from None
            json.dump(check_plan(doc), sys.stdout, indent=1, sort_keys=True)
            sys.stdout.write("\n")
        elif args.cmd == "node":
            print(_load_plan_file(args.plan)["node"])
        elif args.cmd == "render":
            for name, content in store_files(_load_plan_file(args.plan)).items():
                (Path(args.out) / name).write_bytes(content.encode("utf-8"))
        elif args.cmd == "openbao-target":
            addr, addresses = openbao_target(Path(args.defaults).read_text(encoding="utf-8"))
            print("\n".join([addr, *addresses]))
        elif args.cmd == "host-network":
            plan, answers = _load_plan_file(args.plan), {}
            for key, _argv in LOCAL_NETWORK_READS:
                path = Path(args.state) / f"{key}.json"
                require(path.is_file(), f"the host's answer `{key}` is missing")
                try:
                    answers[key] = json.loads(path.read_text(encoding="utf-8"))
                except ValueError:
                    raise Refused(f"the host's answer `{key}` is not JSON") from None
            problems = host_network_problems(plan, args.node, answers["ip.address"], answers["ip.route"])
            for problem in problems:
                print(f"REFUSED: {problem}")
            if problems:
                return 1
            print(f"no address and no route of {args.node} overlaps an agent network")
        elif args.cmd == "reads":
            _emit([(key, *cmd) for key, cmd in reads(args.kind, _load_plan_file(args.plan), args.local)])
        elif args.cmd == "steps":
            plan, state, now = _load_plan_file(args.plan), load_state(args.state), int(time.time())
            if args.kind == "identity":
                _emit(identity_steps(plan, state, now))
            elif args.kind == "rotate":
                require(bool(args.token), "rotate needs the token's name")
                _emit(rotate_steps(plan, state, args.token, args.retire_old, now))
            elif args.kind == "teardown":
                _emit(teardown_steps(plan, state))
            else:
                raise Refused(f"no steps for {args.kind}")
        elif args.cmd in ("preflight", "verify"):
            plan, state = _load_plan_file(args.plan), load_state(args.state)
            if args.cmd == "preflight":
                for line in readings(plan, state):
                    print(f"READING: {line}")
            problems = preflight(plan, state) if args.cmd == "preflight" else verify(plan, state, int(time.time()), args.rotated)
            for problem in problems:
                print(f"DIFFERS: {problem}" if args.cmd == "verify" else f"REFUSED: {problem}")
            if problems:
                return 1
            print(f"{args.cmd}: ok ({len(plan['tokens'])} tokens, {len(plan['acls'])} ACL rows, "
                  f"Proxmox VE {state['version']})")
        elif args.cmd == "host-facts":
            connect = None
            if args.connect:
                where, port = args.connect.rsplit(":", 1)
                connect = (where, int(port))
            facts = read_facts(_load_plan_file(args.plan), load_state(args.state),
                               Path(args.ca).read_text(encoding="ascii") if Path(args.ca).is_file() else "",
                               time.time(), connect)
            Path(args.out).write_text(json.dumps(facts, indent=1) + "\n", encoding="ascii")
            print("FACT: CA certificate of the API, SHA-256 fingerprint "
                  f"{certificate_fingerprint(facts['proxmox_ca_certificate'])}; the node's API answers with a "
                  "certificate it signed")
            for key in ("corosync_link_networks", "migration_networks"):
                print(f"FACT: {key}: {', '.join(facts[key])}")
        elif args.cmd == "bao-reach":
            status, doc = Bao(args.addr, args.ca_file, "", opener=opener, timeout=10,
                              connect_to=args.connect_to).call("GET", "/v1/sys/health")
            require(status in (200, 429, 472, 473) and isinstance(doc, dict) and doc.get("sealed") is False,
                    f"OpenBao at {args.addr} answered HTTP {status}: sealed, not initialised, or not OpenBao")
            print(f"openbao: {args.addr} answers, unsealed, with a certificate of the CA")
        elif args.cmd == "bao-login":  # the one command whose output is a secret: the script reads it from a pipe
            no_core_dumps()
            check_addr(args.addr)
            if opener is None:
                check_ca_file(args.ca_file)
            jwt = read_cluster_token(stdin.readline())
            bao = Bao(args.addr, args.ca_file, "", opener=opener, connect_to=args.connect_to)
            token = bao.login(BOOTSTRAP_ROLE, jwt)
            try:
                print(token, flush=True)
            except BaseException:  # nobody took it: it is given back
                with contextlib.suppress(Refused):
                    bao.revoke_self()
                raise
        elif args.cmd == "bao-check":
            no_core_dumps()
            check_addr(args.addr)
            if opener is None:
                check_ca_file(args.ca_file)
            plan = _load_plan_file(args.plan)
            bao = Bao(args.addr, args.ca_file, read_bao_token(stdin.readline()), opener=opener,
                      connect_to=args.connect_to)
            result = bao_check(bao, delivery_paths(plan, args.only))
            print(f"openbao: the token can write {len(result['paths'])} paths and has {result['ttl']} s left")
            bao_objects(bao)
            print(f"openbao: the {len(K8S_AUTH_ROLES)} logins of the cluster (the release signer's among them) and "
                  "the state passphrases are there")
        elif args.cmd == "deliver-facts":
            no_core_dumps()
            check_addr(args.addr)
            if opener is None:
                check_ca_file(args.ca_file)
            try:
                facts = host_facts.reported(json.loads(Path(args.facts).read_text(encoding="ascii")))
            except (ValueError, host_facts.Problem) as err:
                raise Refused(f"these are not host facts: {err}") from None
            version = Bao(args.addr, args.ca_file, read_bao_token(stdin.readline()), opener=opener,
                          connect_to=args.connect_to).kv_write(*host_facts.OPENBAO, facts)
            print(f"delivered the host facts to openbao {'/'.join(host_facts.OPENBAO)} (version {version}): the "
                  "automation opens the pull request that commits them")
        elif args.cmd == "deliver":
            no_core_dumps()
            check_addr(args.addr)
            if opener is None:
                check_ca_file(args.ca_file)
            for value, pattern in ((args.mount, KV_SEGMENT_RE), (args.field, KV_SEGMENT_RE)):
                require(pattern.fullmatch(value) is not None, "the delivery target is not valid")
            require(all(KV_SEGMENT_RE.fullmatch(s) for s in args.path.split("/")), "the delivery path is not valid")
            bao = Bao(args.addr, args.ca_file, read_bao_token(stdin.readline()), opener=opener,
                      connect_to=args.connect_to)
            answer = stdin.read()
            # The script writes this line when the new token has its rights: what cannot do its work does not replace what can.
            require(answer.endswith(GRANTED), "the token was not made, or did not get its rights: it is not delivered")
            credential = parse_minted_token(answer[:-len(GRANTED)], args.expect)
            version = bao.kv_put(args.mount, args.path, args.field, credential)
            print(f"delivered {args.expect} to openbao {args.mount}/{args.path} field {args.field} "
                  f"(version {version}, {len(credential)} bytes)")
        elif args.cmd == "bao-release-fingerprint":
            no_core_dumps()
            check_addr(args.addr)
            if opener is None:
                check_ca_file(args.ca_file)
            jwt = read_cluster_token(stdin.readline())
            bao = Bao(args.addr, args.ca_file, "", opener=opener, connect_to=args.connect_to)
            bao.login(KEY_READ_ROLE, jwt, uses=1)  # the next request: this process is the only one that has it
            try:
                print(release_fingerprint(bao, args.name))
            except BaseException:  # that request may not have arrived: then this one ends the login, also when OpenBao refuses it
                with contextlib.suppress(Refused):
                    bao.revoke_self()
                raise
        elif args.cmd == "bao-revoke-self":
            no_core_dumps()
            check_addr(args.addr)
            if opener is None:
                check_ca_file(args.ca_file)
            Bao(args.addr, args.ca_file, read_bao_token(stdin.readline()), opener=opener,
                connect_to=args.connect_to).revoke_self()
            print("openbao: the bootstrap's login is given back")
        elif args.cmd == "token-made":
            user, _, token_id = args.token.partition("!")
            held = [t for u in json.load(stdin) if u.get("userid") == user for t in u.get("tokens") or [] if t.get("tokenid") == token_id]
            return 0 if held and int(held[0].get("expire") or 0) == args.expire else 1
        elif args.cmd == "host-source":
            json.dump(host_source(_load_plan_file(args.plan)), sys.stdout, indent=2, sort_keys=True)
            sys.stdout.write("\n")
        elif args.cmd == "fingerprint":
            print(fingerprint(Path(args.file).read_text(encoding="ascii")))
        elif args.cmd == "apt-changes":
            new, changes = apt_changes(stdin.read(), args.package)
            for name, version in new:
                print(f"apt: would install {name} {version}")
            for change in changes:
                print(f"apt: {change}")
            if changes:
                return 1
    except Refused as err:
        print(scrub(f"REFUSED: {err}"), file=sys.stderr)
        return 2
    except Exception as err:  # noqa: BLE001 - an unexpected error must not print a value it holds
        print(f"REFUSED: unexpected {type(err).__name__} (details withheld: they could hold a secret)", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
