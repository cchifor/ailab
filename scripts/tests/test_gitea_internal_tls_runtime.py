"""The forge pod's in-cluster TLS listener at run time (kubernetes/apps/apps/gitea/internal-tls.yaml): the committed
internal-tls.Caddyfile and internal-tls-reloader.sh, run with the commands, env and security settings that gitea.yaml
gives the two sidecars, in the pinned Caddy image. Real TLS connections check what the listener DOES:

- it serves the mounted pair for gitea-tls.gitea.svc.cluster.local over TLS 1.3 only, verified against the CA that
  issued it, and refuses another SNI, a TLS 1.2 client and another Host (421);
- it proxies to Gitea over the pod's loopback (a stand-in on 127.0.0.1:3000) with X-Forwarded-Proto https, the TCP peer
  as X-Forwarded-For whatever the client sent, and no X-WEBAUTH-* header;
- the reloader loads a renewed pair WITHOUT a restart; a pair whose key does not match its certificate is never loaded,
  and the old certificate goes on serving; the next valid pair is loaded again.

Needs docker, and fails rather than skips without it. ONE long-lived container holds the pod: the stand-in (a second
Caddy with its admin API off), the gitea-tls command and the reloader's command. The pod runs the last two as
containers of their own, sharing one network namespace and the same mounts; here they share the container's. The test
talks to it through a port published on 127.0.0.1, and creates no docker network. The PKI is made once, before, in the
pinned openssl image of the edge proxy's cert-probe (edge_runtime.probe_image()). NOT covered, by construction:
cert-manager, the Secret volume's own update (the test rewrites the mounted files in place), NetworkPolicy.
"""
import hashlib
import json
import os
import pathlib
import secrets
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
FORGE = ROOT / "kubernetes/apps/apps/gitea"
SUPPORT = pathlib.Path(__file__).resolve().parent / "gitea_internal_tls_runtime"
sys.path.insert(0, str(ROOT / "scripts/tests"))
import edge_runtime as er  # noqa: E402  docker(), probe_image(), user_args()

NAME = "gitea-tls.gitea.svc.cluster.local"
LABEL = "ailab.gitea-internal-tls-runtime"  # every container: LABEL=<run id>, LABEL.started=<unix time>
STALE_AFTER = 2 * 3600  # older than this, a run died without cleanup (a cancelled job): its container is removed
RUN = secrets.token_hex(4)
POD = f"gitea-itls-{RUN}"
WAIT = 30  # seconds for a state the reloader (RELOAD_INTERVAL=1 here) reaches within two passes
# The stand-in for Gitea answers with what it was sent, as JSON (placeholders of Caddy's static_response).
ECHO = json.dumps({"proto": "{http.request.header.X-Forwarded-Proto}", "host": "{http.request.hostport}",
                   "xfh": "{http.request.header.X-Forwarded-Host}", "xff": "{http.request.header.X-Forwarded-For}",
                   "webauth": "{http.request.header.X-Webauth-User}|{http.request.header.X-Webauth-Email}|"
                              "{http.request.header.X-Webauth-Fullname}|{http.request.header.X-Webauth-Other}",
                   "authorization": "{http.request.header.Authorization}"})
UPSTREAM = {"admin": {"disabled": True},
            "apps": {"http": {"servers": {"gitea": {"listen": ["127.0.0.1:3000"], "automatic_https": {"disable": True},
                                                    "routes": [{"handle": [{"handler": "static_response",
                                                                            "status_code": 200, "body": ECHO}]}]}}}}}
FORGED = [("X-Forwarded-For", "203.0.113.66"), ("X-Forwarded-Proto", "http"), ("X-Webauth-User", "admin"),
          ("X-Webauth-Email", "admin@example.invalid"), ("X-Webauth-Fullname", "Admin"), ("X-Webauth-Other", "x"),
          ("Authorization", "token reader-credential")]


def sidecars():
    (release,) = [d for d in yaml.safe_load_all((FORGE / "gitea.yaml").read_text(encoding="utf-8"))
                  if d and d.get("kind") == "HelmRelease"]
    return {c["name"]: c for c in release["spec"]["values"]["extraContainers"]}


def labels():
    return ["--label", f"{LABEL}={RUN}", "--label", f"{LABEL}.started={int(time.time())}"]


def remove_stale_runs():
    now = int(time.time())
    for cid in er.docker("ps", "-a", "--filter", f"label={LABEL}", "--format", "{{.ID}}", check=False).stdout.split():
        started = er.docker("inspect", "--format", "{{index .Config.Labels \"" + LABEL + ".started\"}}", cid,
                            check=False).stdout.strip()
        if started.isdigit() and now - int(started) > STALE_AFTER:
            er.docker("rm", "-f", cid, check=False)


def der_sha256(pem_file):
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pathlib.Path(pem_file).read_text(encoding="ascii"))).hexdigest()


class ListenerAtRunTime(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("docker"):
            raise AssertionError("docker is required for the listener's runtime test; it does not skip")
        cls.containers = sidecars()
        images = {c["image"] for c in cls.containers.values()}
        assert len(images) == 1, f"both sidecars run one pinned image, found {sorted(images)}"
        cls.image = images.pop()
        assert "@sha256:" in cls.image, cls.image
        remove_stale_runs()
        cls.work = pathlib.Path(tempfile.mkdtemp(prefix="gitea-internal-tls-runtime-"))
        cls.addClassCleanup(shutil.rmtree, cls.work, ignore_errors=True)
        cls.addClassCleanup(er.docker, "rm", "-f", POD, check=False)
        for d in ("pki", "etc", "certs", "support"):
            (cls.work / d).mkdir()
        er.docker("run", "--rm", *labels(), *er.user_args(), "-v", f"{cls.work / 'pki'}:/o", "-v", f"{SUPPORT}:/t:ro",
                  "--entrypoint", "sh", er.probe_image(), "/t/pki.sh", NAME)
        cls.pki = cls.work / "pki"
        # The ConfigMap's two files, under the names the Kustomization gives them, and the Secret's pair.
        shutil.copy(FORGE / "internal-tls.Caddyfile", cls.work / "etc" / "Caddyfile")
        shutil.copy(FORGE / "internal-tls-reloader.sh", cls.work / "etc" / "internal-tls-reloader.sh")
        (cls.work / "support" / "upstream.json").write_text(json.dumps(UPSTREAM), encoding="utf-8")
        cls.mount("a")
        for path in (cls.work, *cls.work.rglob("*")):
            path.chmod(0o755 if path.is_dir() else 0o644)
        cls.start()

    # -- the pod ---------------------------------------------------------------------------------------------------
    @classmethod
    def start(cls):
        tls, reloader = cls.containers["gitea-tls"], cls.containers["gitea-tls-reloader"]
        env = {e["name"]: e["value"] for c in (tls, reloader) for e in c.get("env") or []}
        env["RELOAD_INTERVAL"] = "1"
        upstream = "XDG_DATA_HOME=/gitea-tls-run/upstream XDG_CONFIG_HOME=/gitea-tls-run/upstream " \
                   "caddy run --config /t/upstream.json"
        script = f"{upstream} & {shlex.join(tls['command'])} & exec {shlex.join(reloader['command'])}"
        sc = tls["securityContext"]
        assert sc == reloader["securityContext"], "both sidecars run under the same settings"
        args = ["--user", f"{sc['runAsUser']}:{sc['runAsGroup']}", "--security-opt", "no-new-privileges",
                *(["--read-only"] if sc["readOnlyRootFilesystem"] else []),
                *[x for cap in sc["capabilities"]["drop"] for x in ("--cap-drop", cap)],
                *[x for cap in sc["capabilities"].get("add", []) for x in ("--cap-add", cap)]]
        mounts = {m["name"]: m["mountPath"] for m in tls["volumeMounts"]}
        er.docker("run", "-d", *labels(), "--name", POD, *args, "--tmpfs", f"{mounts['gitea-tls-run']}:mode=1777",
                  *[x for k, v in env.items() for x in ("-e", f"{k}={v}")],
                  "-v", f"{cls.work / 'etc'}:{mounts['gitea-tls-config']}:ro",
                  "-v", f"{cls.work / 'certs'}:{mounts['gitea-tls-certs']}:ro",
                  "-v", f"{cls.work / 'support'}:/t:ro", "-p", "127.0.0.1::3443",
                  "--entrypoint", "sh", cls.image, "-c", script)
        cls.port = int(er.docker("port", POD, "3443/tcp").stdout.split()[0].rsplit(":", 1)[1])
        cls.started_at = er.docker("inspect", "--format", "{{.State.StartedAt}}", POD).stdout.strip()
        # The reloader's first pass always reloads Caddy (it has no hash yet), and a reload can close a connection that
        # has not yet been answered. So the tests begin after that pass, and after one answer.
        deadline = time.monotonic() + WAIT
        while time.monotonic() < deadline:
            if any(e.get("cert_reloader") == "loaded" for e in cls.reloader_events()):
                try:
                    cls.serve()
                    return
                except (OSError, ssl.SSLError):
                    pass
            time.sleep(0.5)
        raise AssertionError("the listener never served after the reloader's first pass:\n" + cls.logs()[-3000:])

    @classmethod
    def logs(cls):
        r = er.docker("logs", POD, check=False)
        return r.stdout + r.stderr

    @classmethod
    def reloader_events(cls):
        events = []
        for line in er.docker("logs", POD, check=False).stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and "cert_reloader" in event:
                events.append(event)
        return events

    @classmethod
    def mount(cls, pair, key_of=None):
        """The pair `pair` (or its certificate with `key_of`'s key) where the Secret's files are, each file replaced
        in one rename. Returns the sha256 the reloader prints for it (tls.crt then tls.key)."""
        crt = (cls.pki / pair / "tls.crt").read_bytes()
        key = (cls.pki / (key_of or pair) / "tls.key").read_bytes()
        for name, data in (("tls.key", key), ("tls.crt", crt)):
            tmp = cls.work / "certs" / f".{name}.new"
            tmp.write_bytes(data)
            tmp.chmod(0o644)
            os.replace(tmp, cls.work / "certs" / name)
        return hashlib.sha256(crt + key).hexdigest()

    @classmethod
    def serve(cls, sni=NAME, host=f"{NAME}:3443", headers=(), tls_max=None):
        """One fresh connection: (sha256 of the served certificate, TLS version, status, body)."""
        ctx = ssl.create_default_context(cafile=str(cls.pki / "ca.crt"))
        ctx.check_hostname = sni == NAME
        if tls_max:
            ctx.maximum_version = tls_max
        with socket.create_connection(("127.0.0.1", cls.port), timeout=5) as raw:
            with ctx.wrap_socket(raw, server_hostname=sni) as s:
                served = hashlib.sha256(s.getpeercert(binary_form=True)).hexdigest()
                version = s.version()
                lines = [f"GET /api/healthz?token=query-credential HTTP/1.1", f"Host: {host}",
                         *(f"{k}: {v}" for k, v in headers), "Connection: close", "", ""]
                s.sendall("\r\n".join(lines).encode())
                data = b""
                while chunk := s.recv(65536):
                    data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        status = head.split()[1:2]
        if not status or not status[0].isdigit():  # a reload closed the connection before the answer
            raise ConnectionError(f"no HTTP answer on the connection: {data[:80]!r}")
        return served, version, int(status[0]), body.decode(errors="replace")

    def wait_for(self, what, predicate):
        """Until `predicate` holds. A connection that a reload closes while the state changes counts as not yet."""
        deadline = time.monotonic() + WAIT
        while time.monotonic() < deadline:
            try:
                if predicate():
                    return
            except (OSError, ssl.SSLError):
                pass
            time.sleep(0.5)
        self.fail(f"{what} within {WAIT} s:\n{self.logs()[-3000:]}")

    def loaded(self, digest):
        return any(e == {"cert_reloader": "loaded", "sha256": digest} for e in self.reloader_events())

    # -- the listener ----------------------------------------------------------------------------------------------
    def test_1_serves_the_pair_over_tls13_and_proxies_over_loopback(self):
        served, version, status, body = self.serve(headers=FORGED)
        self.assertEqual(served, der_sha256(self.pki / "a" / "tls.crt"))
        self.assertEqual(version, "TLSv1.3")
        self.assertEqual(status, 200, body)
        seen = json.loads(body)
        self.assertEqual(seen["proto"], "https", "X-Forwarded-Proto is the listener's, never the client's")
        self.assertEqual((seen["host"], seen["xfh"]), (f"{NAME}:3443", f"{NAME}:3443"))
        self.assertNotIn("203.0.113.66", seen["xff"], "X-Forwarded-For is the TCP peer, never the client's")
        self.assertRegex(seen["xff"], r"^[0-9a-f.:]+$")
        self.assertEqual(seen["webauth"], "|||", "no X-WEBAUTH-* header reaches Gitea")
        self.assertEqual(seen["authorization"], "token reader-credential", "the reader's token does reach Gitea")

    def test_2_refuses_another_name_an_older_tls_and_another_host(self):
        with self.assertRaises(ssl.SSLError):
            self.serve(sni="gitea-tls.gitea.svc")
        with self.assertRaises(ssl.SSLError):
            self.serve(tls_max=ssl.TLSVersion.TLSv1_2)
        self.assertEqual(self.serve(host="git.chifor.me")[2], 421)

    def test_3_logs_no_credential(self):
        self.serve(headers=FORGED)
        time.sleep(1)
        text = self.logs()
        for credential in ("reader-credential", "query-credential"):
            self.assertNotIn(credential, text)

    def test_4_a_renewal_is_loaded_without_a_restart_a_broken_pair_never_and_the_next_one_again(self):
        self.wait_for("the reloader's first pass loads the mounted pair", lambda: self.loaded(
            hashlib.sha256((self.pki / "a" / "tls.crt").read_bytes() + (self.pki / "a" / "tls.key").read_bytes())
            .hexdigest()))
        # a renewal: another pair, the same name
        b = self.mount("b")
        self.wait_for("the renewed pair is loaded", lambda: self.loaded(b))
        self.wait_for("the renewed certificate is served",
                      lambda: self.serve()[0] == der_sha256(self.pki / "b" / "tls.crt"))
        # a broken pair: c's certificate with d's key
        invalid = sum(e["cert_reloader"] == "invalid" for e in self.reloader_events())
        self.mount("c", key_of="d")
        self.wait_for("the broken pair is refused",
                      lambda: sum(e["cert_reloader"] == "invalid" for e in self.reloader_events()) > invalid)
        time.sleep(3)  # three more passes of the reloader
        served, _, status, _ = self.serve()
        self.assertEqual(served, der_sha256(self.pki / "b" / "tls.crt"), "the last good certificate goes on serving")
        self.assertEqual(status, 200)
        self.assertFalse(any(e.get("sha256") == hashlib.sha256((self.pki / "c" / "tls.crt").read_bytes()
                                                               + (self.pki / "d" / "tls.key").read_bytes()).hexdigest()
                             for e in self.reloader_events()), "the broken pair is never loaded")
        # the next valid pair
        e = self.mount("e")
        self.wait_for("the next valid pair is loaded", lambda: self.loaded(e))
        self.wait_for("the next certificate is served",
                      lambda: self.serve()[0] == der_sha256(self.pki / "e" / "tls.crt"))
        # all of it without a restart: the same container, started once, and each Caddy started once
        state = er.docker("inspect", "--format", "{{.State.StartedAt}} {{.RestartCount}} {{.State.Running}}",
                          POD).stdout.split()
        self.assertEqual(state, [self.started_at, "0", "true"])
        self.assertEqual(self.logs().count('"serving initial configuration"'), 2, "the stand-in and the listener")


if __name__ == "__main__":
    unittest.main()
