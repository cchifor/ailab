#!/usr/bin/env python3
"""relay_agent_host_signer.py: the in-cluster signer of the Proxmox host tier's releases, and its report.

VM-per-agent provider (relay issue 1051), host tier. docs/runbooks/relay-agent-automation.md, "The release
signature". Two commands, each its own pod of kubernetes/apps/relay-agent-release:

    python3 relay_agent_host_signer.py sign     the CronJob: sign every new release tag of the public mirror
    python3 relay_agent_host_signer.py serve    the Deployment: publish the results, read only, over TLS

WHY IN THE CLUSTER. The forge lets a workflow on any branch read every repository secret. A signing credential
there is readable by everybody who may push a branch. Here the login is a Kubernetes ServiceAccount bound to
ONE OpenBao role that may sign with ONE key; no person and no workflow holds anything that signs.

WHAT IS SIGNED: a tag of the mirror (the same public mirror the hosts pull, no credential) that
  * matches the release tag pattern of identity.yaml, with a sequence above every signed one;
  * points at a commit that is on the VERIFIED main, and that descends from the last signed release.
A tag that breaks a rule is refused by name, and the run FAILS so that somebody sees it. A tag that was signed
and now points somewhere else is refused for ever: a release is one commit.

THE VERIFIED MAIN is the commit that source-controller has checked with the forge's key: the revision of GitRepository
relay-agent-verified, the one source of this work (kubernetes/apps/relay-agent-source/source.yaml). The mirror gives the
commits and the tags, and says nothing about which of its commits are main. While that source is not ready, has no
revision, or gives an answer this cannot read, NOTHING is signed (exit 2). So nothing is signed either while the newest
commit of main has no good signature of the forge: the next merge that has one ends that.

WHAT THIS CANNOT SEE: who created the tag, and whether its tests passed. The first is the forge's protected-tag rule
(only the owner may create a release tag: scripts/owner-ops/relay-agent-host-tag-protection.ops), and the release
workflow proves on every release that the rule is in force. The second is asked before the tag is made
(scripts/relay-agent-host-tag-check.py). The signature says "a release tag on main", and not "tested".

WHAT IT PUBLISHES, all of it public: the message of each signature tag (manifest and signature,
scripts/relay_agent_host_release.py), the public key, and the public facts of the hosts that the owner bootstrap
recorded in OpenBao (the CA certificate of their API and the link networks, scripts/relay_agent_host_facts.py), in one
ConfigMap. The release workflow fetches them
through `serve`, verifies them under the COMMITTED public key and pushes the signature tag; the hosts verify
again. Nothing here holds a forge credential, a Proxmox credential or a route to a host.

FAIL CLOSED: an empty setting, a mirror that is not https, a key that is not a non-exportable ecdsa-p256, an
answer that is not a DER signature: exit 1 or 2 and nothing is published. One JSON object per line on stdout, of
this script's own words; never a token and never a response body. Standard library only, plus the `git` and
`kubectl` programs (`sign`).
"""
from __future__ import annotations

import base64
import datetime
import http.client
import http.server
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import relay_agent_host_facts as host_facts  # noqa: E402
import relay_agent_host_release as release  # noqa: E402

COMMIT = re.compile(r"[0-9a-f]{40}")
KEY_NAME = re.compile(r"[a-z][a-z0-9-]{1,61}[a-z0-9]")
MIRROR = re.compile(r"https://[A-Za-z0-9.-]+/[A-Za-z0-9._/-]+")
MAX_RELEASES = 5000
SETTINGS = ("SIGNING_KEY_NAME", "RELEASE_TAG_PATTERN", "RELEASE_MIRROR_URL", "OPENBAO_ADDR", "OPENBAO_CA",
            "OPENBAO_ROLE", "SERVICEACCOUNT_TOKEN_FILE", "RESULT_NAMESPACE", "RESULT_CONFIGMAP", "SOURCE_NAMESPACE",
            "SOURCE_NAME", "WORK_DIR")
SOURCES = "gitrepositories.source.toolkit.fluxcd.io"
SOURCE_PAUSES = (5, 10, 20, 30)  # seconds between two questions to a source that is at work


class Refusal(Exception):
    """A setting or an answer this script does not act on. The text is this script's own."""


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}, sort_keys=True), flush=True)


def settings(environ):
    found = {name: environ.get(name, "") for name in SETTINGS}
    empty = sorted(name for name, value in found.items() if not value)
    if empty:
        raise Refusal("not decided: " + ", ".join(empty))
    if not KEY_NAME.fullmatch(found["SIGNING_KEY_NAME"]):
        raise Refusal("SIGNING_KEY_NAME is not a transit key name")
    release.compile_pattern(found["RELEASE_TAG_PATTERN"])
    if not found["OPENBAO_ADDR"].startswith("https://"):
        raise Refusal("OPENBAO_ADDR is not https")
    return found


# ---- the mirror ------------------------------------------------------------------------------------------------------

class Mirror:
    """Commits and tags of the public mirror, in a bare clone that lives as long as the run. No tree and no file
    is fetched: the tree id is read from the commit."""

    def __init__(self, directory, url, allow=("https",)):
        if "https" in allow and not MIRROR.fullmatch(url):
            raise Refusal("the mirror is not a plain https URL without a credential")
        self.directory, self.url = directory, url
        self.environ = {"PATH": os.environ.get("PATH", ""), "HOME": directory, "GIT_CONFIG_NOSYSTEM": "1",
                        "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": ":".join(allow), "LC_ALL": "C"}

    def git(self, *args, ok=(0,)):
        binary = shutil.which("git")
        if binary is None:
            raise Refusal("no git program")
        try:
            done = subprocess.run([binary, "-C", self.directory, *args], capture_output=True, text=True,
                                  timeout=600, env=self.environ, check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise Refusal(f"git {args[0]} did not finish") from None
        if done.returncode not in ok:
            raise Refusal(f"git {args[0]} failed with exit {done.returncode}")
        return done.returncode, done.stdout

    def fetch(self):
        # Made here, never the root of the volume: that one belongs to root (fsGroup changes only its group), and git
        # works in no repository of another owner.
        os.makedirs(self.directory, mode=0o700, exist_ok=True)
        self.git("init", "--quiet", "--bare", ".")
        self.git("fetch", "--quiet", "--no-tags", "--filter=tree:0", self.url, "+refs/heads/main:refs/heads/main",
                 "+refs/tags/*:refs/tags/*")
        self.git("rev-parse", "--verify", "--quiet", "refs/heads/main^{commit}")

    def releases(self, pattern):
        """[(sequence, tag, commit, tree)] of every tag that is a release tag, lowest sequence first."""
        compiled, found = release.compile_pattern(pattern), []
        _, out = self.git("for-each-ref", "--format=%(refname:strip=2)", "refs/tags")
        for tag in out.splitlines():
            sequence = release.sequence_of(tag, compiled)
            if sequence is None:
                continue
            code, commit = self.git("rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}", ok=(0, 1, 128))
            commit = commit.strip()
            if code != 0 or not COMMIT.fullmatch(commit):
                raise Refusal(f"release tag {tag} does not name a commit")
            _, tree = self.git("log", "-1", "--format=%T", commit)
            found.append((sequence, tag, commit, tree.strip()))
            if len(found) > MAX_RELEASES:
                raise Refusal("more release tags than this signer reads")
        return sorted(found)

    def is_ancestor(self, older, newer):
        return self.git("merge-base", "--is-ancestor", older, newer, ok=(0, 1, 128))[0] == 0


def verified_main(namespace, name):
    """The commit of main whose signature source-controller has checked. Refuses everything that is not exactly that. After each
    merge the controller works on the new commit for some seconds, and `Ready` is Unknown: then it is asked again, for about a
    minute, so that a run does not fail because of the moment it began."""
    for pause in (*SOURCE_PAUSES, None):
        answer = kubectl(["--namespace", namespace, "get", SOURCES, name, "-o", "json"])
        try:
            source = json.loads(answer)
            spec, status, generation = source["spec"], source["status"], source["metadata"]["generation"]
            said = {row["type"]: row for row in status["conditions"]}
            # `Ready` is false while the newest commit fails the check, although the last artifact stays. Its generation is
            # compared, and not that of `SourceVerified`: the controller leaves that row alone while main has not moved.
            good = (spec["ref"] == {"branch": "main"} and spec["verify"]["mode"] == "HEAD" and not spec.get("suspend")
                    and said["SourceVerified"]["status"] == "True" and said["Ready"]["status"] == "True"
                    and said["Ready"]["observedGeneration"] == status["observedGeneration"] == generation)
            revision = re.fullmatch(r"main@sha1:([0-9a-f]{40})", status["artifact"]["revision"])
            busy = said["Ready"]["status"] == "Unknown"
        except (ValueError, KeyError, TypeError):
            raise Refusal("the verified source does not say which commit of main it has checked") from None
        if good and revision is not None:
            return revision[1]
        if pause is None or not busy:
            raise Refusal("the verified source is not ready with a checked commit of main")
        time.sleep(pause)


def select(mirror, main, releases, signed):
    """-> (the releases to sign now, {tag: why it is refused}). `main` is the verified commit, `signed` is
    {tag: message} as published."""
    refused, todo, records = {}, [], {}
    for tag, message in signed.items():
        records[tag] = release.decode_signature_message(message)[0]
    last = max(records.values(), key=lambda record: record["sequence"], default=None)
    top, tip = (last["sequence"], last["commit"]) if last else (0, None)
    seen = {}
    for sequence, tag, _, _ in releases:
        seen.setdefault(sequence, []).append(tag)
    for sequence, tag, commit, tree in releases:
        if tag in records:
            if records[tag] != release.manifest(tag, commit, tree, sequence):
                refused[tag] = "it was signed for another commit: a release tag never moves"
        elif len(seen[sequence]) > 1:
            refused[tag] = f"sequence {sequence} is carried by more than one tag"
        elif sequence <= top:
            refused[tag] = f"its sequence is not above {top}, the highest signed one"
        elif not mirror.is_ancestor(commit, main):
            refused[tag] = "its commit is not on the verified main"
        elif tip is not None and not mirror.is_ancestor(tip, commit):
            refused[tag] = "its commit does not descend from the last signed release"
        else:
            todo.append((sequence, tag, commit, tree))
            top, tip = sequence, commit
    return todo, refused


# ---- OpenBao ---------------------------------------------------------------------------------------------------------

class Bao:
    """One login, three paths: sign with the key, read its public half, read the hosts' public facts. The token never
    leaves this object."""

    def __init__(self, address, ca_file, transport=None):
        parsed = urllib.parse.urlsplit(address)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.path not in ("", "/"):
            raise Refusal("OPENBAO_ADDR is not https://host:port")
        self.host, self.port, self.ca_file = parsed.hostname, parsed.port or 8200, ca_file
        self.transport, self.token = transport or self._https, None

    def _https(self, method, path, body, headers):
        connection = http.client.HTTPSConnection(self.host, self.port, timeout=30,
                                                 context=ssl.create_default_context(cafile=self.ca_file))
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, response.read(1024 * 1024)
        finally:
            connection.close()

    def call(self, method, path, body=None, absent=False):
        """The answer. With `absent`, None for HTTP 404: OpenBao's word for a document nobody has written."""
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["X-Vault-Token"] = self.token
        try:
            status, raw = self.transport(method, "/v1/" + path,
                                         None if body is None else json.dumps(body).encode("utf-8"), headers)
        except (OSError, http.client.HTTPException) as error:
            raise Refusal(f"OpenBao could not be reached: {type(error).__name__}") from None
        if status == 204:
            return {}
        if status == 404 and absent:
            return None
        if status != 200:
            raise Refusal(f"OpenBao answered HTTP {status} for {method} {path.split('/')[0]}")
        try:
            document = json.loads(raw)
        except ValueError:
            raise Refusal("OpenBao's answer is not JSON") from None
        return document if isinstance(document, dict) else {}

    def login(self, role, jwt):
        token = (self.call("POST", "auth/kubernetes/login", {"role": role, "jwt": jwt}).get("auth") or {}).get("client_token")
        if not isinstance(token, str) or not token:
            raise Refusal("the login gave no token")
        self.token = token

    def revoke(self):
        if self.token:
            try:
                self.call("POST", "auth/token/revoke-self", {})
            finally:
                self.token = None

    def public_key(self, name):
        """(newest version, its PEM). Refuses a key that is not the kind the provision Job makes."""
        data = self.call("GET", f"transit/keys/{name}").get("data") or {}
        if data.get("type") != "ecdsa-p256" or data.get("exportable") is not False:
            raise Refusal("the signing key is not a non-exportable ecdsa-p256 key")
        version = data.get("latest_version")
        pem = ((data.get("keys") or {}).get(str(version)) or {}).get("public_key")
        if not isinstance(pem, str) or not pem.strip().startswith("-----BEGIN PUBLIC KEY-----"):
            raise Refusal("the signing key has no readable public half")
        return version, pem.strip() + "\n"

    def facts(self):
        """The hosts' facts as the bootstrap wrote them, or None while it has not. Refuses any other content."""
        answer = self.call("GET", "{}/data/{}".format(*host_facts.OPENBAO), absent=True)
        if answer is None:
            return None
        return host_facts.reported((answer.get("data") or {}).get("data"))

    def sign(self, name, message):
        data = self.call("POST", f"transit/sign/{name}/sha2-256",
                         {"input": base64.b64encode(message).decode("ascii"), "marshaling_algorithm": "asn1"}).get("data")
        signature = (data or {}).get("signature")
        if not isinstance(signature, str) or not re.fullmatch(r"vault:v[0-9]+:.+", signature):
            raise Refusal("OpenBao's answer holds no signature")
        return signature


# ---- the result ConfigMap --------------------------------------------------------------------------------------------

def kubectl(args, stdin=None):
    binary = shutil.which("kubectl")
    if binary is None:
        raise Refusal("no kubectl program")
    try:
        done = subprocess.run([binary, *args], input=stdin, capture_output=True, timeout=120, check=False)
    except (OSError, subprocess.SubprocessError):
        raise Refusal("kubectl did not finish") from None
    if done.returncode != 0:
        raise Refusal(f"kubectl {args[2]} failed with exit {done.returncode}")
    return done.stdout


def read_result(namespace, name):
    """(the object, {tag: message} of its signatures)."""
    try:
        document = json.loads(kubectl(["--namespace", namespace, "get", "configmap", name, "-o", "json"]))
    except ValueError:
        raise Refusal("the result ConfigMap is not JSON") from None
    if not isinstance(document, dict) or not (document.get("metadata") or {}).get("resourceVersion"):
        raise Refusal("the result ConfigMap has no version")
    signed = json.loads((document.get("data") or {}).get("signatures.json") or "{}")
    if not isinstance(signed, dict) or not all(isinstance(value, str) for value in signed.values()):
        raise Refusal("the result ConfigMap holds something other than signatures")
    return document, signed


def write_result(namespace, document, data):
    """The object as it was read, with other data. `replace` replaces the metadata too: what Flux wrote there stays, and with
    the version that was read the API server refuses the write when somebody else wrote meanwhile. That ends the run."""
    kubectl(["--namespace", namespace, "replace", "-f", "-"],
            stdin=json.dumps({**document, "data": data}, sort_keys=True).encode("utf-8"))


TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def now():
    return datetime.datetime.now(datetime.timezone.utc)


def stale(read_at, at):
    """Whether the key and the facts were read more than an hour ago, or at a time that cannot be."""
    try:
        read = datetime.datetime.strptime(read_at, TIME_FORMAT).replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return True
    return not datetime.timedelta(0) <= at - read < datetime.timedelta(hours=1)


def sign(environ, mirror=None, bao=None):
    config = settings(environ)
    if mirror is None:
        mirror = Mirror(config["WORK_DIR"], config["RELEASE_MIRROR_URL"])
    main = verified_main(config["SOURCE_NAMESPACE"], config["SOURCE_NAME"])  # first, so that the mirror already has it
    mirror.fetch()
    if not mirror.is_ancestor(main, "refs/heads/main"):
        raise Refusal("the verified commit is not on the mirror's main")
    releases = mirror.releases(config["RELEASE_TAG_PATTERN"])
    result, signed = read_result(config["RESULT_NAMESPACE"], config["RESULT_CONFIGMAP"])
    data = result.get("data") or {}
    todo, refused = select(mirror, main, releases, signed)
    emit("scan", main=main, releases=len(releases), signed=len(signed), to_sign=[row[1] for row in todo], refused=refused)
    wanted, failed = dict(data), ""
    # The hosts' facts are read with the key: once a run signs, until both are there, and then every hour, so that a
    # renewed CA certificate reaches the report by itself.
    read_at = data.get("read-at", "")
    if todo or not data.get("public-key.pem") or not data.get("host-facts.json") or stale(read_at, now()):
        bao = bao or Bao(config["OPENBAO_ADDR"], config["OPENBAO_CA"])
        with open(config["SERVICEACCOUNT_TOKEN_FILE"], encoding="utf-8") as handle:
            bao.login(config["OPENBAO_ROLE"], handle.read().strip())
        try:
            version, wanted["public-key.pem"] = bao.public_key(config["SIGNING_KEY_NAME"])
            for sequence, tag, commit, tree in todo:
                document = release.manifest(tag, commit, tree, sequence)
                signed[tag] = release.encode_signature_message(
                    document, bao.sign(config["SIGNING_KEY_NAME"], release.canonical(document)))
                emit("signed", tag=tag, sequence=sequence, commit=commit, key_version=version)
            try:
                facts = bao.facts()
                if facts is not None:
                    wanted["host-facts.json"] = json.dumps(facts, sort_keys=True)
            except (Refusal, host_facts.Problem) as error:
                failed = str(error)  # said below: a bad document must not keep a signature from the hosts
            if failed:  # the next run reads them again, and fails again, until the document is right
                wanted.pop("read-at", None)
            elif wanted != data or stale(read_at, now()):  # not on every run that finds no facts: it is a write to etcd
                wanted["read-at"] = now().strftime(TIME_FORMAT)
        finally:
            bao.revoke()
    wanted["signatures.json"] = json.dumps(signed, sort_keys=True)
    wanted["refused.json"] = json.dumps(refused, sort_keys=True)
    if wanted != data:
        write_result(config["RESULT_NAMESPACE"], result, wanted)
        emit("published", signatures=len(signed), host_facts="host-facts.json" in wanted)
    if failed:
        emit("failed", code="host_facts_refused", reason=failed)
    if refused:
        emit("failed", code="release_tag_refused", tags=sorted(refused))
    return 1 if failed or refused else 0


# ---- the report ------------------------------------------------------------------------------------------------------

# What is served, and nothing else: path -> file below REPORT_DIR (four ConfigMaps, mounted read only).
REPORTS = {
    "/v1/signatures.json": "signatures/signatures.json",
    "/v1/refused.json": "signatures/refused.json",
    "/v1/public-key.pem": "signatures/public-key.pem",
    "/v1/host-facts.json": "signatures/host-facts.json",
    "/v1/approvals.json": "approvals/approvals.json",
    "/v1/site-approval-request.json": "pairing/pairing.json",
    # Of scripts/relay_agent_policy_signer.py.
    "/v1/fleet-policy-signature.json": "policy/signature.json",
    "/v1/fleet-policy-key.pem": "policy/public-key.pem",
    "/v1/fleet-policy-refused.json": "policy/refused.json",
}


def handler(directory):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version, server_version, sys_version, timeout = "HTTP/1.1", "relay-agent-release", "", 15

        def answer(self, body_too):
            rel = REPORTS.get(self.path)
            status, body = 404, b"no such report\n"
            if rel is not None:
                try:
                    with open(os.path.join(directory, rel), "rb") as handle:
                        status, body = 200, handle.read()
                except OSError:
                    status, body = 503, b"not written yet\n"
            self.send_response(status)
            self.send_header("Content-Type", "application/json" if self.path.endswith(".json") else "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if body_too:
                self.wfile.write(body)

        def do_GET(self):  # noqa: N802 - the name http.server calls
            self.answer(True)

        def do_HEAD(self):  # noqa: N802
            self.answer(False)

        def log_message(self, *args):
            pass  # a path a client made up is not worth a log line

    return Handler


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    context = None

    def finish_request(self, request, client_address):
        # The handshake is the thread's work, never the accept loop's: a client that says nothing holds one thread.
        request.settimeout(15)
        try:
            with self.context.wrap_socket(request, server_side=True) as secured:
                self.RequestHandlerClass(secured, client_address, self)
        except (OSError, ssl.SSLError):
            pass


def make_server(directory, certificate, key, address=("", 8443)):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(certificate, key)
    server = Server(address, handler(directory))
    server.context = context
    return server


def serve(environ):
    directory, certificate, key = (environ.get(name, "") for name in ("REPORT_DIR", "TLS_CERT_FILE", "TLS_KEY_FILE"))
    if not directory or not certificate or not key:
        raise Refusal("not decided: REPORT_DIR, TLS_CERT_FILE or TLS_KEY_FILE")
    server = make_server(directory, certificate, key)
    born = os.stat(certificate).st_mtime_ns

    def stop_on_a_new_certificate():
        while os.stat(certificate).st_mtime_ns == born:
            time.sleep(60)
        server.shutdown()  # the pod's restart policy starts it again with the new certificate

    threading.Thread(target=stop_on_a_new_certificate, daemon=True).start()
    emit("serving", reports=sorted(REPORTS))
    server.serve_forever()
    return 0


def main(argv=None, environ=None):
    argv = sys.argv[1:] if argv is None else argv
    environ = os.environ if environ is None else environ
    if argv not in (["sign"], ["serve"]):
        emit("refused", code="usage")
        return 2
    try:
        return sign(environ) if argv == ["sign"] else serve(environ)
    except (Refusal, release.ReleaseError, host_facts.Problem) as error:
        emit("refused", reason=str(error))
        return 2
    except (OSError, ValueError) as error:
        emit("refused", reason=f"unexpected {type(error).__name__}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
