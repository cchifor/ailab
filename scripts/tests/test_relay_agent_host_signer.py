"""The in-cluster signer, its report, and the client of the report (relay issue 1051, host tier).

    python3 -m unittest scripts.tests.test_relay_agent_host_signer -v

Offline. scripts/relay_agent_host_signer.py signs tags of a repository made here, through an object that stands for
OpenBao (it signs with a THROWAWAY key made here by openssl, the way transit answers) and one that stands for
kubectl. scripts/relay_agent_report.py reads the real server of that script over TLS on 127.0.0.1, with a
throwaway CA. No cluster, no OpenBao, no mirror, no credential.

What stays unproved: that OpenBao's Kubernetes login, transit and the API server answer as the stand-ins do.
"""
import base64
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import relay_agent_fleet_policy as fleet  # noqa: E402
import relay_agent_host_release as release  # noqa: E402
import relay_agent_host_signer as signer  # noqa: E402
import relay_agent_report as report  # noqa: E402

OPENSSL, GIT = shutil.which("openssl"), shutil.which("git")
PATTERN = "^sample-host-([1-9][0-9]*)$"
FACTS = {"captured_at": "2026-01-02T11:00:00Z", "corosync_link_networks": ["192.0.2.0/25"],
         "migration_networks": ["192.0.2.0/25"],
         "proxmox_ca_certificate": "-----BEGIN CERTIFICATE-----\nQUJD\n-----END CERTIFICATE-----\n"}
KEY = "sample-host-release"
JWT, TOKEN = "CANARY.service.account", "CANARYbaoTOKEN0123456789"  # made up


def run(*args, **kwargs):
    done = subprocess.run([str(a) for a in args], capture_output=True, timeout=120, check=False, **kwargs)
    if done.returncode != 0:
        raise AssertionError(f"{args[:3]}: {done.stderr.decode(errors='replace')}")
    return done.stdout


def condition(kind, **over):
    """A change of one condition of the verified source."""
    return lambda source: [row.update(over) for row in source["status"]["conditions"] if row["type"] == kind]


class FakeBao:
    """The five calls the signer makes, answered as OpenBao does; every request is recorded."""

    facts = None  # the document the owner bootstrap writes

    def __init__(self, key_file, pem):
        self.key_file, self.pem, self.calls, self.key = key_file, pem, [], {}

    def __call__(self, method, path, body, headers):
        body = json.loads(body) if body else None
        self.calls.append((method, path, body, headers.get("X-Vault-Token")))
        if path == "/v1/auth/kubernetes/login":
            return 200, json.dumps({"auth": {"client_token": TOKEN}}).encode()
        if headers.get("X-Vault-Token") != TOKEN:
            return 403, b'{"errors": ["permission denied"]}'
        if path == f"/v1/transit/keys/{KEY}":
            data = {"type": "ecdsa-p256", "exportable": False, "latest_version": 1,
                    "keys": {"1": {"public_key": self.pem}}, **self.key}
            return 200, json.dumps({"data": data}).encode()
        if path == f"/v1/transit/sign/{KEY}/sha2-256":
            assert body["marshaling_algorithm"] == "asn1", "a host verifies DER with openssl"
            with tempfile.NamedTemporaryFile(delete=False) as handle:
                handle.write(base64.b64decode(body["input"]))
            try:
                der = run(OPENSSL, "dgst", "-sha256", "-sign", self.key_file, handle.name)
            finally:
                os.unlink(handle.name)
            return 200, json.dumps({"data": {"signature": "vault:v1:" + base64.b64encode(der).decode()}}).encode()
        if path == "/v1/auth/token/revoke-self":
            return 204, b""
        if path == "/v1/af/data/relay-agent-iac/host-facts" and self.facts is not None:
            return 200, json.dumps({"data": {"data": self.facts, "metadata": {"version": 1}}}).encode()
        return 404, b"{}"


@unittest.skipUnless(OPENSSL and GIT, "openssl or git is not installed")
class Sign(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self.repo = self.dir / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "uploadpack.allowFilter", "true")
        self.first = self.commit("one")
        run(OPENSSL, "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", self.dir / "key.pem")
        self.pem = run(OPENSSL, "pkey", "-in", self.dir / "key.pem", "-pubout").decode()
        (self.dir / "jwt").write_text(JWT + "\n", encoding="ascii")
        self.stored, self.writes = {}, 0
        # The object as Flux made it: its owner labels, and what keeps it from being pruned.
        self.metadata = {"name": "cm", "namespace": "ns", "uid": "u-1", "resourceVersion": "7",
                         "labels": {"kustomize.toolkit.fluxcd.io/name": "unit"},
                         "annotations": {"kustomize.toolkit.fluxcd.io/prune": "disabled"}}
        self.source = self.verified  # what the API server answers for the verified source
        self.meanwhile = lambda: None  # what somebody else does between the signer's read and its write
        self.bao = FakeBao(self.dir / "key.pem", self.pem)

        def kubectl(args, stdin=None):
            namespace, verb, *rest = args[1:]
            if verb == "get" and rest[0] == signer.SOURCES:
                self.assertEqual((namespace, *rest[1:]), ("flux", "source", "-o", "json"))
                return self.source()
            self.assertEqual(namespace, "ns")
            if verb == "replace":
                self.meanwhile()
                document = json.loads(stdin)
                if document["metadata"].get("resourceVersion", "") != self.metadata["resourceVersion"]:
                    raise signer.Refusal("kubectl replace failed with exit 1")  # the API server's 409
                self.metadata = {**document["metadata"], "resourceVersion": str(int(self.metadata["resourceVersion"]) + 1)}
                self.stored, self.writes = document["data"], self.writes + 1
                return b""
            self.assertEqual((verb, *rest), ("get", "configmap", "cm", "-o", "json"))
            return json.dumps({"apiVersion": "v1", "kind": "ConfigMap", "metadata": self.metadata,
                               **({"data": self.stored} if self.stored else {})}).encode()

        patcher = mock.patch.object(signer, "kubectl", kubectl)
        patcher.start()
        self.addCleanup(patcher.stop)

    def verified(self, commit=None, change=lambda source: None):
        """GitRepository relay-agent-verified as source-controller leaves it: main at this commit, its signature checked."""
        source = {"metadata": {"name": "source", "generation": 2},
                  "spec": {"ref": {"branch": "main"}, "verify": {"mode": "HEAD"}},
                  "status": {"observedGeneration": 2, "artifact": {"revision": f"main@sha1:{commit or self.git('rev-parse', 'main')}"},
                             "conditions": [{"type": kind, "status": "True", "observedGeneration": 2}
                                            for kind in ("Ready", "ArtifactInStorage", "SourceVerified")]}}
        change(source)
        return json.dumps(source).encode()

    def git(self, *args):
        return run(GIT, "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c",
                   "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args).decode().strip()

    def commit(self, text):
        (self.repo / "file").write_text(text, encoding="ascii")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", text)
        return self.git("rev-parse", "HEAD")

    def sign(self, **over):
        work = os.path.join(tempfile.mkdtemp(dir=self.dir), "mirror")  # not there yet, as in the pod
        environ = {"SIGNING_KEY_NAME": KEY, "RELEASE_TAG_PATTERN": PATTERN, "RELEASE_MIRROR_URL": "https://m.invalid/r.git",
                   "OPENBAO_ADDR": "https://bao.invalid:8200", "OPENBAO_CA": "/none", "OPENBAO_ROLE": "role",
                   "SERVICEACCOUNT_TOKEN_FILE": str(self.dir / "jwt"), "RESULT_NAMESPACE": "ns", "RESULT_CONFIGMAP": "cm",
                   "SOURCE_NAMESPACE": "flux", "SOURCE_NAME": "source", "WORK_DIR": work, **over}
        out = io.StringIO()
        with redirect_stdout(out):
            try:
                code = signer.sign(environ, signer.Mirror(work, self.repo.as_uri(), allow=("file",)),
                                   signer.Bao(environ["OPENBAO_ADDR"], "/none", self.bao))
            except signer.Refusal as refusal:
                code = refusal
        self.assertNotIn(TOKEN, out.getvalue())
        self.assertNotIn(JWT, out.getvalue())
        return code

    def signatures(self):
        return json.loads(self.stored["signatures.json"])

    def refused(self):
        return json.loads(self.stored["refused.json"])

    def test_a_release_tag_on_main_is_signed_and_a_host_accepts_the_message(self):
        self.git("tag", "-a", "-m", "annotated", "sample-host-3")
        for name in ("v1.0", "sample-host-0", "sample-host-3.sig", "sample-host-9999999999"):
            self.git("tag", name)  # none of them is a release
        self.assertEqual(self.sign(), 0)
        self.assertEqual(list(self.signatures()), ["sample-host-3"])
        document, signature = release.decode_signature_message(self.signatures()["sample-host-3"])
        self.assertEqual(document, release.manifest("sample-host-3", self.first, self.git("rev-parse", "HEAD^{tree}"), 3))
        (self.dir / "m").write_bytes(release.canonical(document))
        (self.dir / "s").write_bytes(signature)
        (self.dir / "p").write_text(self.stored["public-key.pem"], encoding="ascii")
        run(OPENSSL, "dgst", "-sha256", "-verify", self.dir / "p", "-signature", self.dir / "s", self.dir / "m")
        self.assertEqual([(m, p) for m, p, _, _ in self.bao.calls], [
            ("POST", "/v1/auth/kubernetes/login"), ("GET", f"/v1/transit/keys/{KEY}"),
            ("POST", f"/v1/transit/sign/{KEY}/sha2-256"), ("GET", "/v1/af/data/relay-agent-iac/host-facts"),
            ("POST", "/v1/auth/token/revoke-self")])
        self.assertEqual(self.bao.calls[0][2], {"role": "role", "jwt": JWT})
        # The next run signs nothing, looks for the facts nobody has reported yet, and writes nothing.
        self.bao.calls.clear()
        self.assertEqual((self.sign(), self.writes), (0, 1))
        self.assertFalse([path for _, path, _, _ in self.bao.calls if "/sign/" in path])
        # With key and facts published a run has nothing to ask for an hour: no login and no write.
        self.bao.facts = FACTS
        self.assertEqual((self.sign(), self.writes), (0, 2))
        self.bao.calls.clear()
        self.assertEqual((self.sign(), self.bao.calls, self.writes), (0, [], 2))

    def test_the_hosts_public_facts_are_published_and_followed(self):
        self.bao.facts = FACTS
        self.assertEqual(self.sign(), 0)
        self.assertEqual(json.loads(self.stored["host-facts.json"]), FACTS)
        renewed = {**FACTS, "proxmox_ca_certificate": FACTS["proxmox_ca_certificate"].replace("QUJD", "REVG")}
        self.bao.facts = renewed
        self.assertEqual(self.sign(), 0)
        self.assertEqual(json.loads(self.stored["host-facts.json"]), FACTS, "read again after an hour, not on every run")
        for past in ("2020-01-01T00:00:00Z", "2099-01-01T00:00:00Z", "", "x"):
            self.stored["read-at"], self.stored["host-facts.json"] = past, json.dumps(FACTS)
            self.assertEqual(self.sign(), 0)
            self.assertEqual(json.loads(self.stored["host-facts.json"]), renewed, past)

    def test_a_document_that_is_not_the_facts_is_not_published_and_stops_no_signature(self):
        self.git("tag", "sample-host-1")
        for odd in ({**FACTS, "token": "x"}, {**FACTS, "captured_at": ""}, {**FACTS, "proxmox_ca_certificate": "x"}, {}, []):
            self.stored = {}
            self.bao.facts = odd
            self.assertEqual(self.sign(), 1)
            self.assertNotIn("host-facts.json", self.stored)
            self.assertEqual(list(self.signatures()), ["sample-host-1"])

    def test_a_bad_document_beside_good_facts_is_said_on_every_run_until_it_is_right(self):
        for age in ("2020-01-01T00:00:00Z", None):  # the hour is over, or a new release made this run read them early
            self.bao.facts = FACTS
            self.stored.pop("read-at", None)
            self.assertEqual(self.sign(), 0)
            self.stored["read-at"] = age or self.stored["read-at"]
            if age is None:
                self.git("tag", "sample-host-1")
            self.bao.facts = {**FACTS, "token": "x"}
            self.assertEqual([self.sign(), self.sign(), self.sign()], [1, 1, 1], age)
            writes = self.writes
            self.assertEqual((self.sign(), self.writes), (1, writes), "it is said again, and written once")
            self.assertEqual(json.loads(self.stored["host-facts.json"]), FACTS, "the last good facts stay")
            self.bao.facts = FACTS
            self.assertEqual(self.sign(), 0)
        self.assertEqual(list(self.signatures()), ["sample-host-1"])

    def test_the_public_key_is_published_before_the_first_release(self):
        self.assertEqual(self.sign(), 0)
        self.assertEqual((self.stored["public-key.pem"], self.signatures(), self.refused()), (self.pem, {}, {}))

    def test_a_tag_off_main_is_refused_by_name_and_the_run_fails(self):
        self.git("checkout", "-q", "-b", "side")
        self.commit("side")
        self.git("tag", "sample-host-4")
        self.git("checkout", "-q", "main")
        self.git("tag", "sample-host-5")
        self.assertEqual(self.sign(), 1)
        self.assertEqual(list(self.signatures()), ["sample-host-5"], "one bad tag does not stop a good one")
        self.assertIn("not on the verified main", self.refused()["sample-host-4"])

    def test_a_commit_that_only_the_mirror_has_is_not_main(self):
        """Whoever can write to the mirror can put a commit on its main, and a release tag on that commit."""
        self.git("tag", "sample-host-1")
        self.commit("on the mirror alone")
        self.git("tag", "sample-host-2")
        self.source = lambda: self.verified(self.first)
        self.assertEqual(self.sign(), 1)
        self.assertEqual(list(self.signatures()), ["sample-host-1"])
        self.assertIn("not on the verified main", self.refused()["sample-host-2"])
        self.source = self.verified  # the next signed merge: the tag needs nothing to be done to it
        self.assertEqual((self.sign(), list(self.signatures())), (0, ["sample-host-1", "sample-host-2"]))

    def test_a_source_that_works_on_a_new_commit_is_asked_again_for_a_minute(self):
        """Each merge makes it `Unknown` for some seconds. A run that met them would leave a failed Job for a day."""
        self.assertTrue(30 <= sum(signer.SOURCE_PAUSES) <= 120, "and long before the next run")
        self.git("tag", "sample-host-1")

        pauses = list(signer.SOURCE_PAUSES)

        def ready(*states):
            left, waited = list(states), []
            self.source = lambda: self.verified(change=condition("Ready", status=left.pop(0)))
            with mock.patch.object(signer, "time", mock.Mock(sleep=waited.append)):  # its own name alone: subprocess sleeps too
                return self.sign(), left, waited

        for states, waits in ((("Unknown",) * (len(pauses) + 1) + ("True",), pauses), (("False", "True"), []),
                              (("Unknown", "False", "True"), pauses[:1])):
            code, left, waited = ready(*states)
            self.assertIsInstance(code, signer.Refusal, states)
            self.assertEqual((left, waited, self.stored), (["True"], waits, {}), states)
        self.assertEqual(ready("Unknown", "Unknown", "True"), (0, [], pauses[:2]))
        self.assertEqual(list(self.signatures()), ["sample-host-1"])

    def test_without_a_verified_main_nothing_is_signed(self):
        self.git("tag", "sample-host-1")
        for what, change in {
                "never verified": lambda s: s["status"].pop("artifact"),
                "no status at all": lambda s: s.pop("status"),
                "the newest commit has no good signature": condition("SourceVerified", status="False"),
                "nobody said that it was checked": lambda s: s["status"].update(conditions=s["status"]["conditions"][:2]),
                "not ready": condition("Ready", status="False"),
                "ready before the last change": condition("Ready", observedGeneration=1),
                "not looked at since the last change": lambda s: s["status"].update(observedGeneration=1),
                "suspended": lambda s: s["spec"].update(suspend=True),
                "it checks no signature": lambda s: s["spec"].pop("verify"),
                "it follows a tag with the name main": lambda s: s["spec"].update(ref={"tag": "main"}),
                "it is pinned to one commit of main": lambda s: s["spec"]["ref"].update(commit=self.first),
                "another branch": lambda s: s["status"]["artifact"].update(revision=f"side@sha1:{self.first}"),
                "a revision that is no commit": lambda s: s["status"]["artifact"].update(revision="main@sha1:abc"),
                "a commit that is not on the mirror": lambda s: s["status"]["artifact"].update(revision=f"main@sha1:{'a' * 40}"),
        }.items():
            self.source = lambda: self.verified(change=change)
            self.assertIsInstance(self.sign(), signer.Refusal, what)
        for answer in (b"", b"[]", b"null", b"<html>"):
            self.source = lambda: answer
            self.assertIsInstance(self.sign(), signer.Refusal, answer)

        def denied():
            raise signer.Refusal("kubectl get failed with exit 1")

        self.source = denied
        self.assertIsInstance(self.sign(), signer.Refusal)
        self.assertEqual((self.stored, self.bao.calls), ({}, []), "it ends before it logs in")
        self.source = self.verified
        self.assertEqual((self.sign(), list(self.signatures())), (0, ["sample-host-1"]))

    def test_the_result_keeps_what_flux_wrote_on_it(self):
        before = dict(self.metadata)
        self.assertEqual(self.sign(), 0)
        self.assertEqual(self.metadata, {**before, "resourceVersion": "8"})

    def test_a_result_that_somebody_else_wrote_meanwhile_is_not_overwritten(self):
        """A Job that somebody starts by hand runs beside the scheduled one."""
        self.git("tag", "sample-host-1")

        def other():
            self.stored, self.meanwhile = {"signatures.json": "{}", "refused.json": "{}"}, lambda: None
            self.metadata = {**self.metadata, "resourceVersion": "9"}

        self.meanwhile = other
        self.assertIsInstance(self.sign(), signer.Refusal)
        self.assertEqual((self.stored["signatures.json"], self.writes), ("{}", 0))
        self.assertEqual((self.sign(), list(self.signatures())), (0, ["sample-host-1"]), "the next run signs it")
        del self.metadata["resourceVersion"]
        self.stored = {}
        self.assertIsInstance(self.sign(), signer.Refusal, "without the version the write would be unconditional")

    def test_a_tag_that_moved_a_lower_sequence_and_an_older_commit_are_refused(self):
        second = self.commit("two")
        self.git("tag", "sample-host-5")
        self.assertEqual(self.sign(), 0)
        before = self.signatures()
        self.commit("three")
        self.git("tag", "-f", "sample-host-5")
        self.git("tag", "sample-host-4")
        self.git("tag", "sample-host-6", self.first)
        self.assertEqual(self.sign(), 1)
        self.assertEqual(self.signatures(), before)
        self.assertIn("never moves", self.refused()["sample-host-5"])
        self.assertIn("not above 5", self.refused()["sample-host-4"])
        self.assertIn("does not descend", self.refused()["sample-host-6"])
        self.git("tag", "-f", "sample-host-5", second)
        self.git("tag", "-d", "sample-host-4")
        self.git("tag", "-d", "sample-host-6")
        self.assertEqual((self.sign(), self.refused()), (0, {}), "a repaired tag clears the refusal")

    def test_a_key_that_can_leave_openbao_signs_nothing(self):
        self.git("tag", "sample-host-1")
        for odd in ({"exportable": True}, {"type": "rsa-2048"}):
            self.bao.key = odd
            self.assertIsInstance(self.sign(), signer.Refusal)
            self.assertEqual(self.stored, {})
            self.assertEqual(self.bao.calls[-1][1], "/v1/auth/token/revoke-self", "the token ends with the run")

    def test_an_undecided_setting_refuses_before_anything_is_asked(self):
        for name in signer.SETTINGS:
            self.assertIsInstance(self.sign(**{name: ""}), signer.Refusal, name)
        self.assertEqual(self.bao.calls, [])
        for url in ("http://m.invalid/r.git", "https://user:pw@m.invalid/r.git", "file:///x", "https://m.invalid/r?x=1"):
            with self.assertRaises(signer.Refusal):
                signer.Mirror(str(self.dir), url)


class Wire(io.BytesIO):
    """What a connection brings; `taken` is how far it was read when it was closed."""
    taken = None

    def close(self):
        if not self.closed:
            self.taken = self.tell()
        super().close()


@unittest.skipUnless(OPENSSL, "openssl is not installed")
class Report(unittest.TestCase):
    """The client against the real server, on 127.0.0.1."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = pathlib.Path(cls.tmp.name)
        cls.name = report.endpoint()[2]
        authority = ("basicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign\nsubjectKeyIdentifier=hash\n"
                     "authorityKeyIdentifier=keyid:always\n")
        # Valid until two days from now, and since long ago: the client refuses one that begins now when the computer's
        # clock is set back by a moment after it was made.
        for one, key, signer, extensions in (
                ("ca", "ca", ("-selfsign",), authority), ("stranger", "stranger", ("-selfsign",), authority),
                ("good", "ca", ("-cert", "ca.crt"), f"subjectAltName=DNS:{cls.name}\n"),
                ("wrong", "ca", ("-cert", "ca.crt"), "subjectAltName=DNS:another.example.invalid\n")):
            run(OPENSSL, "req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-subj", f"/CN={one}",
                "-keyout", f"{one}.key", "-out", "csr", cwd=cls.dir)
            (cls.dir / f"{one}.txt").touch()
            (cls.dir / f"{one}.cnf").write_text(
                f"[ca]\ndefault_ca=d\n[d]\nnew_certs_dir=.\ndatabase={one}.txt\nrand_serial=yes\ndefault_md=sha256\n"
                f"policy=p\nx509_extensions=e\n[p]\ncommonName=supplied\n[e]\n{extensions}", encoding="ascii")
            run(OPENSSL, "ca", "-batch", "-notext", "-config", f"{one}.cnf", *signer, "-keyfile", f"{key}.key",
                "-startdate", "20200101000000Z", "-days", "2", "-in", "csr", "-out", f"{one}.crt", cwd=cls.dir)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def serve(self, leaf="good"):
        directory = pathlib.Path(tempfile.mkdtemp(dir=self.dir))
        for sub in ("signatures", "approvals", "policy"):
            (directory / sub).mkdir()
        server = signer.make_server(str(directory), str(self.dir / f"{leaf}.crt"), str(self.dir / f"{leaf}.key"),
                                    ("127.0.0.1", 0))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return directory, (["127.0.0.1"], server.server_address[1], self.name, self.dir / "ca.crt")

    def test_a_file_is_read_and_nothing_but_the_nine_is_served(self):
        directory, where = self.serve()
        (directory / "approvals/approvals.json").write_text('{"version": 1}', encoding="ascii")
        self.assertEqual(report.fetch_json("/v1/approvals.json", where), {"version": 1})
        (directory / "secret").write_text("x", encoding="ascii")
        for path in ("/v1/signatures.json", "/v1/site-approval-request.json", "/", "/v1/../secret", "/secret", "/v1/approvals.json?x"):
            with self.assertRaises(report.Problem, msg=path):
                report.fetch(path, where)
        self.assertEqual(len(signer.REPORTS), 9)
        (directory / "policy/signature.json").write_text('{"version": 1, "epoch": 9, "epoch": 0}', encoding="ascii")
        with self.assertRaisesRegex(report.Problem, "is not JSON"):
            report.fetch_json("/v1/fleet-policy-signature.json", where)

    def test_the_public_half_of_the_policys_key_is_read_from_its_own_file(self):
        directory, where = self.serve()
        half = fleet.public_pem(base64.b64encode(bytes(range(32))).decode("ascii"))
        for sub, text in (("signatures", "the host releases' key"), ("policy", half)):
            (directory / sub / "public-key.pem").write_text(text, encoding="ascii")
        for command, text in (("public-key", "the host releases' key"), ("policy-key", half)):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(report.main([command, "--out", str(self.dir / command)], where), 0)
            self.assertEqual((self.dir / command).read_text(encoding="ascii"), text)
        # Anything but one public Ed25519 key is refused, and the file that is there stays. What came is not printed.
        for text in ("", "OWNER-FILLS: not yet\n", half * 2, half[:-1], half.replace("PUBLIC", "PRIVATE"), half.replace("MCow", "MFkw")):
            with self.subTest(text), redirect_stderr(io.StringIO()) as said:
                (directory / "policy/public-key.pem").write_text(text, encoding="ascii")
                self.assertEqual(report.main(["policy-key", "--out", str(self.dir / "policy-key")], where), 1)
                self.assertEqual((self.dir / "policy-key").read_text(encoding="ascii"), half)
                self.assertEqual(said.getvalue(), "relay_agent_report: /v1/fleet-policy-key.pem is not one public Ed25519 key, and nothing was written\n")

    def test_another_name_or_another_ca_is_refused(self):
        _, where = self.serve("wrong")
        with self.assertRaisesRegex(report.Problem, "not valid for"):
            report.fetch("/v1/approvals.json", where)
        directory, where = self.serve()
        (directory / "approvals/approvals.json").write_text("{}", encoding="ascii")
        with self.assertRaisesRegex(report.Problem, "not valid for"):
            report.fetch("/v1/approvals.json", (*where[:3], self.dir / "stranger.crt"))
        self.assertEqual(report.fetch("/v1/approvals.json", where), b"{}")

    def test_a_node_that_is_down_is_passed_over(self):
        directory, (addresses, port, name, ca) = self.serve()
        (directory / "approvals/approvals.json").write_text("{}", encoding="ascii")
        self.assertEqual(report.fetch("/v1/approvals.json", (["127.0.0.2", *addresses], port, name, ca)), b"{}")

    def test_an_answer_that_breaks_off_or_is_too_long_writes_no_file(self):
        """A real answer of http.client over a stand-in for the connection. The key is read as bytes, so nothing else would notice."""
        key, out = b"-----BEGIN PUBLIC KEY-----\nQUJD\n-----END PUBLIC KEY-----\n", self.dir / "key.pem"

        def ask(*answers):
            """What `public-key` does when each node in turn sends its answer, and how much of the last one was read."""
            wires = []

            def connect(connection):
                wires.append(Wire(b"HTTP/1.1 200 OK\r\n" + answers[len(wires)]))
                connection.sock = mock.Mock(**{"makefile.return_value": wires[-1]})
            said = io.StringIO()
            out.unlink(missing_ok=True)
            with mock.patch.object(report._Connection, "connect", connect), redirect_stderr(said), redirect_stdout(io.StringIO()):
                code = report.main(["public-key", "--out", str(out)],
                                   ([f"node-{n}" for n in range(len(answers))], 1, self.name, self.dir / "ca.crt"))
            return code, said.getvalue(), wires[-1].taken

        def length(whole, part=None):
            return b"Content-Length: %d\r\n\r\n" % len(whole) + whole[:part]

        def chunks(whole, part=None):
            """Each with its length before it, and one of length 0 at the end of a whole body."""
            size, came = max(30, len(whole) // 8), whole[:part]
            each = [(at, min(at + size, len(whole))) for at in range(0, len(came), size)]
            return (b"Transfer-Encoding: chunked\r\n\r\n" + b"".join(
                b"%x\r\n" % (end - at) + came[at:end] + b"\r\n" * (len(came) >= end) for at, end in each) + b"0\r\n\r\n" * (len(came) == len(whole)))

        def neither(whole, part=None):
            return b"\r\n" + whole[:part]

        for form, parts in ((length, (0, 30, -1)), (chunks, (0, 30, -1)), (neither, (0, 30, -1, None))):
            for part in parts:
                with self.subTest(form.__name__, part=part):
                    code, said, _ = ask(form(key, part), form(key, part))
                    self.assertEqual((code, "(IncompleteRead, IncompleteRead)" in said, out.exists()), (1, True, False), said)
        most = report.MAX_BYTES
        for form in (length, chunks):
            for size in (most + 1, 3 * most):
                with self.subTest(form.__name__, size=size):
                    code, said, taken = ask(form(b"x" * size))
                    self.assertEqual((code, "(too long)" in said, out.exists()), (1, True, False), said)
                    self.assertLess(taken, most + 1024, "the rest stays where it is")
        for form in (length, chunks):
            with self.subTest(form.__name__):
                self.assertEqual(ask(form(key, 30), form(key))[:2], (0, ""), "the next node is asked")
                self.assertEqual(out.read_bytes(), key)
                self.assertEqual(ask(form(b"x" * most))[:2], (0, ""))
                self.assertEqual(out.stat().st_size, most)

    def test_a_signature_is_waited_for_and_a_refused_tag_ends_the_wait(self):
        directory, where = self.serve()
        (directory / "signatures/refused.json").write_text("{}", encoding="ascii")
        (directory / "signatures/signatures.json").write_text("{}", encoding="ascii")
        slept = []

        def sleep(seconds):
            slept.append(seconds)
            (directory / "signatures/signatures.json").write_text('{"t-1": "message"}', encoding="ascii")

        self.assertEqual(report.signature("t-1", 600, where, sleep), "message")
        self.assertEqual(len(slept), 1)
        # An answer that fails is no refusal, whatever file it was asked for: refused.json is not there yet (503).
        (directory / "signatures/signatures.json").write_text("{}", encoding="ascii")
        (directory / "signatures/refused.json").unlink()
        self.assertEqual(report.signature("t-1", 600, where, sleep), "message")
        self.assertEqual(len(slept), 2)
        (directory / "signatures/refused.json").write_text('{"t-2": "its commit is not on main"}', encoding="ascii")
        with self.assertRaisesRegex(report.Problem, "refused t-2: its commit is not on main"):
            report.signature("t-2", 600, where, lambda _: self.fail("it waited for a refused tag"))
        out = self.dir / "never"
        with redirect_stderr(io.StringIO()):
            self.assertEqual(report.main(["signature", "--tag", "t-3", "--out", str(out)], where), 1)
        self.assertFalse(out.exists())


class Source(unittest.TestCase):
    def test_the_address_the_port_and_the_name_are_read_from_the_files_that_own_them(self):
        addresses, port, name, ca_file = report.endpoint()
        # The rows of openbao_agent's defaults, in their order.
        self.assertEqual(addresses, ["192.168.2.42", "192.168.2.43", "192.168.2.41"])
        self.assertTrue(30000 <= port <= 32767)
        self.assertTrue(name.endswith(".relay-agent-release.svc"))
        self.assertTrue(ca_file.is_file())
        text = (ROOT / "scripts/relay_agent_report.py").read_text(encoding="utf-8")
        for literal in (*addresses, str(port), name):
            self.assertNotIn(literal, text, "typed twice")

    def test_the_signer_is_standard_library_only_and_never_verifies_nothing(self):
        import ast
        path = ROOT / "scripts/relay_agent_host_signer.py"
        names = set()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                names.add(node.module.split(".")[0])
        self.assertEqual(names - set(sys.stdlib_module_names), {"relay_agent_host_release", "relay_agent_host_facts"})
        # The pod has no YAML parser: the module it shares with the workstation imports one only to read the checkout.
        done = run(sys.executable, "-I", "-c", "import sys; sys.modules['yaml'] = None; sys.path.insert(0, sys.argv[1]); "
                   "import relay_agent_host_signer", str(ROOT / "kubernetes/apps/relay-agent-release"))
        self.assertEqual(done, b"")
        for script in (path, ROOT / "scripts/relay_agent_report.py", ROOT / "scripts/relay_agent_forge.py"):
            text = script.read_text(encoding="utf-8")
            for word in ("CERT_NONE", "_create_unverified", "check_hostname = False", "shell=True"):
                self.assertNotIn(word, text, script.name)


if __name__ == "__main__":
    unittest.main()
