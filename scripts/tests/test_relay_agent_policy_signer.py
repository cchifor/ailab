"""The in-cluster signer of the policy of Relay's agents (relay issue 1051).

    python3 -m unittest scripts.tests.test_relay_agent_policy_signer -v

Offline: a repository made here, an object that stands for OpenBao, and one that stands for kubectl. NO KEY IS MADE: the stand-in signs with
the published seed of RFC 8032's first sample (scripts/tests/test_relay_agent_fleet_policy.py). No cluster, no OpenBao, no mirror, no credential.

What stays unproved here: that OpenBao's login and transit answer as the stand-in does. The test with a real one is
scripts/tests/test-openbao-relay-agent-iac-provision.sh, which CI runs.
"""
import base64
import contextlib
import datetime
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[2]
for place in ("scripts", "scripts/tests"):
    sys.path.insert(0, str(ROOT / place))
import relay_agent_fleet_policy as fleet  # noqa: E402
import relay_agent_policy_signer as signer  # noqa: E402
import test_relay_agent_fleet_policy as sample  # noqa: E402

GIT = shutil.which("git")
PUBLIC = sample.pem(sample.SAMPLES[0][0])
OTHER = sample.SAMPLES[1][0]
JWT, TOKEN = "CANARY.service.account", "CANARYbaoTOKEN0123456789"  # made up
ENTRY = {"name": "ailab-vm-1", "publicKey": sample.SITE_KEY}
EMPTY = json.dumps({fleet.PLACEHOLDER: "not yet"})
NOTHING = {signer.SIGNATURE: '{"epoch": 0, "version": 1}'}  # what the report says before the first signature
READ_NOW = {signer.READ_AT: "2026-02-01T00:00:00Z"}  # at sample.NOW


class FakeBao:
    """The three calls the signer makes, answered as OpenBao does; every request is recorded. A token is good for two, and there is one for the
    role and the token of the account alone."""

    def __init__(self):
        self.calls, self.key, self.half, self.left = [], {}, sample.SAMPLES[0][0], 0
        self.signed = lambda message: "vault:v1:" + base64.b64encode(bytes.fromhex(sample.sign(message))).decode("ascii")

    def __call__(self, method, path, body, headers):
        body = json.loads(body) if body else None
        self.calls.append((method, path, body))
        if (method, path, body) == ("POST", "/v1/auth/kubernetes/login", {"role": "role", "jwt": JWT}):
            self.left = 2
            return 200, json.dumps({"auth": {"client_token": TOKEN}}).encode()
        if headers.get("X-Vault-Token") != TOKEN or not self.left:
            return 403, b'{"errors": ["permission denied"]}'
        self.left -= 1
        if (method, path) == ("GET", "/v1/transit/keys/relay-fleet-policy"):
            return 200, json.dumps({"data": {**signer.KEY, "latest_version": 1, "keys": {
                "1": {"public_key": base64.b64encode(bytes.fromhex(self.half)).decode("ascii")}}, **self.key}}).encode()
        if (method, path) == ("POST", "/v1/transit/sign/relay-fleet-policy"):
            return 200, json.dumps({"data": {"signature": self.signed(base64.b64decode(body["input"], validate=True))}}).encode()
        return 403, b'{"errors": ["permission denied"]}'


@unittest.skipUnless(GIT, "git is not installed")
class Sign(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self.repo = self.dir / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        for setting in ("allowFilter", "allowAnySHA1InWant"):
            self.git("config", f"uploadpack.{setting}", "true")
        self.git("config", "core.autocrlf", "false")
        (self.dir / "token").write_text(JWT + "\n", encoding="ascii")
        self.files = {fleet.REQUEST: EMPTY, fleet.SIGNED: EMPTY, fleet.PUBLIC: "OWNER-FILLS: not yet\n",
                      fleet.APPROVALS: json.dumps({"version": 1, "approvals": []})}
        self.merge()
        self.stored, self.writes, self.now, self.bao = {}, 0, sample.NOW, FakeBao()
        self.metadata = {"name": "cm", "namespace": "ns", "resourceVersion": "7", "labels": {"kustomize.toolkit.fluxcd.io/name": "unit"}}
        self.verified, self.meanwhile = lambda: self.git("rev-parse", "main"), lambda: None

        def verified_main(namespace, name):
            self.assertEqual((namespace, name), ("flux", "source"))
            return self.verified()

        def kubectl(args, stdin=None):
            self.assertEqual(args[:2], ["--namespace", "ns"])
            if args[2] == "replace":
                self.meanwhile()
                document = json.loads(stdin)
                if document["metadata"].get("resourceVersion") != self.metadata["resourceVersion"]:
                    raise signer.Refusal("kubectl replace failed with exit 1")  # the API server's 409
                self.metadata = {**document["metadata"], "resourceVersion": str(int(self.metadata["resourceVersion"]) + 1)}
                self.stored, self.writes = document["data"], self.writes + 1
                return b""
            self.assertEqual(args[2:], ["get", "configmap", "cm", "-o", "json"])
            return json.dumps({"apiVersion": "v1", "kind": "ConfigMap", "metadata": self.metadata, **({"data": self.stored} if self.stored else {})}).encode()

        for name, stand_in in (("verified_main", verified_main), ("kubectl", kubectl)):
            patcher = mock.patch.object(signer.host, name, stand_in)
            patcher.start()
            self.addCleanup(patcher.stop)

    def git(self, *args):
        done = subprocess.run([GIT, "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],
                              capture_output=True, text=True, timeout=120, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def merge(self, **files):
        """A commit on main with these files: request, signed, public or approvals."""
        for name, text in files.items():
            self.files[getattr(fleet, name.upper())] = text if isinstance(text, str) else fleet.pretty(text)
        for rel, text in self.files.items():
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / rel).write_text(text, encoding="utf-8", newline="\n")
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "x")
        return self.git("rev-parse", "HEAD")

    def approve(self, request, **more):
        """What merges C and D bring: the public half, the approval and the policy, not signed."""
        return self.merge(public=PUBLIC, approvals={"version": 1, "approvals": [ENTRY]}, request=request, **more)

    def run_it(self, **over):
        """-> (the exit code or the refusal, the objects that were printed)."""
        work = os.path.join(tempfile.mkdtemp(dir=self.dir), "mirror")  # not there yet, as in the pod
        environ = {"RELEASE_MIRROR_URL": "https://m.invalid/r.git", "OPENBAO_ADDR": "https://bao.invalid:8200", "OPENBAO_CA": "/none", "OPENBAO_ROLE": "role",
                   "OPENBAO_TOKEN_FILE": str(self.dir / "token"), "RESULT_NAMESPACE": "ns", "RESULT_CONFIGMAP": "cm", "SOURCE_NAMESPACE": "flux",
                   "SOURCE_NAME": "source", "WORK_DIR": work, **over}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            try:
                code = signer.sign(environ, signer.Tree(work, self.repo.as_uri(), allow=("file",)),
                                   signer.Bao(environ["OPENBAO_ADDR"], "/none", self.bao), self.now)
            except signer.Refusal as refusal:
                code = refusal
        for word in (TOKEN, JWT, sample.PUBLISHED_SEED):
            self.assertNotIn(word, out.getvalue() + json.dumps(self.stored))
        return code, [json.loads(line) for line in out.getvalue().splitlines()]

    def signature(self):
        return json.loads(self.stored[signer.SIGNATURE])

    def reason(self):
        return json.loads(self.stored[signer.REFUSED])["reason"]

    def asked(self):
        calls, self.bao.calls = [(method, path) for method, path, _ in self.bao.calls], []
        return calls

    LOGIN, KEY, SIGN = (("POST", "/v1/auth/kubernetes/login"), ("GET", "/v1/transit/keys/relay-fleet-policy"),
                        ("POST", "/v1/transit/sign/relay-fleet-policy"))

    def test_the_public_half_first_and_then_the_merged_policy(self):
        """Its whole life: the key before merge C, nothing to sign, the merged policy, and nothing any more."""
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual((self.stored, self.asked()), ({signer.HALF: PUBLIC, **NOTHING, **READ_NOW}, [self.LOGIN, self.KEY]))
        self.assertEqual((self.run_it()[0], self.writes, self.asked()), (0, 1, [self.LOGIN, self.KEY]), "it looks again, and writes nothing")
        request = sample.request()
        commit = self.approve(request)
        code, said = self.run_it()
        self.assertEqual(self.bao.calls[-1][2], {"input": base64.b64encode(fleet.message(request)).decode("ascii"), "key_version": 1})
        self.assertEqual((code, self.asked()), (0, [self.LOGIN, self.KEY, self.SIGN]))
        found = self.signature()
        self.assertEqual(found, {"version": 1, "epoch": 1, "digest": fleet.digest(request), "signature": sample.sign(fleet.message(request)), "key_version": 1,
                                 "commit": commit})
        self.assertTrue(fleet.verifies(PUBLIC, fleet.message(request), found["signature"]))
        self.assertIn({"event": "signed", "commit": commit, "epoch": 1, "digest": fleet.digest(request), "key_version": 1}, said)
        self.assertEqual((self.run_it()[0], self.writes, self.asked()), (0, 3, []), "nobody logs in for nothing")
        # The signed file is merged, and the ConfigMap is lost: Git says that nothing is left to sign, and which epoch was the last.
        self.merge(signed={"policy": request, "signature": found["signature"]})
        self.stored = {}
        self.assertEqual((self.run_it()[0], self.asked(), self.stored),
                         (0, [self.LOGIN, self.KEY], {signer.HALF: PUBLIC, signer.SIGNATURE: self.took(request), **READ_NOW}))
        self.assertEqual(self.metadata["labels"], {"kustomize.toolkit.fluxcd.io/name": "unit"}, "what Flux wrote on it stays")

    @staticmethod
    def took(request):
        """What the ConfigMap has of an epoch that is taken and has no signature."""
        return json.dumps({"digest": fleet.digest(request), "epoch": request["epoch"], "version": 1})

    @staticmethod
    def gone(*_):
        raise signer.Refusal("the node went away")

    def test_a_run_that_is_cut_off_leaves_at_most_the_epoch_that_it_took(self):
        """Its node goes away before the epoch is written, before the signature, and before the result. The next run, on another node, goes on
        each time, and publishes the signature that the first one got."""
        request, whole = sample.request(), [self.LOGIN, self.KEY, self.SIGN]
        self.approve(request)
        self.meanwhile, good = self.gone, self.bao.signed
        self.assertIsInstance(self.run_it()[0], signer.Refusal)
        self.assertEqual((self.asked(), self.stored), (whole[:2], {}), "nobody asks for a signature before the epoch is taken")
        self.meanwhile, self.bao.signed = lambda: None, self.gone
        self.assertIsInstance(self.run_it()[0], signer.Refusal)
        self.assertEqual((self.asked(), self.writes, self.stored[signer.SIGNATURE]), (whole, 1, self.took(request)))
        self.meanwhile, self.bao.signed = self.gone, good
        self.assertIsInstance(self.run_it()[0], signer.Refusal)
        self.assertEqual((self.asked(), self.writes, self.stored[signer.SIGNATURE]), (whole, 1, self.took(request)))
        self.meanwhile = lambda: None
        self.assertEqual((self.run_it()[0], self.writes, self.signature()["signature"]), (0, 2, sample.sign(fleet.message(request))))

    def test_an_epoch_that_was_taken_is_for_no_other_policy(self):
        """A run is cut off, and nobody knows whether it got its signature. Then the merge is taken back, and another policy comes."""
        self.approve(sample.request(epoch=3))
        good, self.bao.signed = self.bao.signed, self.gone
        self.assertIsInstance(self.run_it()[0], signer.Refusal)
        self.bao.signed = good
        self.asked()
        self.merge(request=sample.request(epoch=3, maxUses=41))
        self.refuses("epoch 3 was taken by another policy")
        self.merge(request=sample.request(epoch=2))
        self.refuses("epoch 2 is below 3")
        self.merge(request=sample.request(epoch=4, maxUses=41))
        self.assertEqual((self.run_it()[0], self.signature()["epoch"], "signature" in self.signature()), (0, 4, True))

    def test_of_two_runs_one_takes_the_epoch(self):
        """Both have read the same version, and the second one is through before the first one writes."""
        self.approve(sample.request())
        codes = []

        def other():
            self.meanwhile = lambda: None
            codes.append(self.run_it()[0])

        self.meanwhile = other
        self.assertIsInstance(self.run_it()[0], signer.Refusal)
        self.assertEqual((codes, self.writes, self.asked().count(self.SIGN)), ([0], 2, 1), "the other one got no signature")
        self.assertIn("signature", self.signature())

    def test_a_run_that_waits_for_its_signature_does_not_go_back(self):
        """A newer policy is merged and signed by another run meanwhile: the result of the first one is not written over it."""
        newer, good, codes = sample.request(epoch=2), self.bao.signed, []
        self.approve(sample.request())

        def signed(message):
            self.bao.signed = good
            self.merge(request=newer)
            codes.append(self.run_it()[0])
            return good(message)

        self.bao.signed = signed
        self.assertIsInstance(self.run_it()[0], signer.Refusal)
        self.assertEqual((codes, self.signature()["digest"]), ([0], fleet.digest(newer)))

    def test_a_result_that_changed_after_the_epoch_was_taken_ends_the_run(self):
        """Another run writes between the first write of this one and its look at it: the version that it reads then is not its own."""
        self.approve(sample.request())
        newer, real = sample.request(epoch=2), signer.read_result

        def read(config):
            if self.writes == 1:
                self.stored = {**self.stored, signer.SIGNATURE: self.took(newer)}
            return real(config)

        with mock.patch.object(signer, "read_result", read):
            code = self.run_it()[0]
        self.assertIsInstance(code, signer.Refusal)
        self.assertEqual((self.asked().count(self.SIGN), self.stored[signer.SIGNATURE]), (0, self.took(newer)))

    def test_the_text_comes_from_the_verified_commit_and_from_nowhere_else(self):
        """Whoever writes to the mirror can put another policy on its main. And nothing can be handed to the program."""
        good = self.approve(sample.request())
        self.verified = lambda: good
        self.merge(request=sample.request(epoch=2, maxUses=999))
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual((self.signature()["epoch"], self.signature()["commit"]), (1, good))
        for name in ("POLICY", "REQUEST", "MESSAGE", "INPUT", "COMMIT", "EPOCH"):
            self.assertNotIn(name, " ".join(signer.SETTINGS))
        for argument in (["sign"], ["policy.json"], ["--help"], [""]):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(signer.main(argument, {}), 2)
            self.assertEqual(json.loads(out.getvalue()), {"code": "usage", "event": "refused"})

    def test_without_a_verified_commit_nothing_is_read_and_nobody_logs_in(self):
        self.approve(sample.request())

        def refused():
            raise signer.Refusal("the verified source is not ready with a checked commit of main")

        self.verified = refused
        with mock.patch.object(signer.Tree, "fetch", lambda *_: self.fail("the mirror was asked")):
            self.assertIsInstance(self.run_it()[0], signer.Refusal)
        self.assertEqual((self.asked(), self.stored), ([], {}))
        self.verified = lambda: "a" * 40  # a commit that the mirror does not have
        self.assertIsInstance(self.run_it()[0], signer.Refusal)
        self.assertEqual((self.asked(), self.stored), ([], {}))

    def refuses(self, said, asked=()):
        self.stored = {signer.HALF: PUBLIC, **NOTHING, **READ_NOW, **self.stored}
        before = self.stored.get(signer.SIGNATURE)
        code, printed = self.run_it()
        self.assertEqual(code, 1, printed)
        self.assertRegex(self.reason(), said)
        self.assertEqual((self.stored.get(signer.SIGNATURE), self.asked()), (before, list(asked)), "nothing is signed")
        self.assertEqual(printed[-1 if printed[-1]["event"] == "failed" else -2]["reason"], self.reason())

    def test_an_epoch_goes_up_and_stands_for_one_policy(self):
        self.approve(sample.request(epoch=5))
        self.assertEqual(self.run_it()[0], 0)
        self.asked()
        self.merge(request=sample.request(epoch=5, maxUses=41))
        self.refuses("epoch 5 was taken by another policy")
        self.merge(request=sample.request(epoch=4))
        self.refuses("epoch 4 is below 5, the highest that was taken")
        writes = self.writes
        self.merge()  # another commit with the same refusal is not written again
        self.assertEqual((self.run_it()[0], self.writes), (1, writes))
        # Git is the second memory: with the ConfigMap lost, or an older one, the signed policy says how far it went, and the report says it on.
        five = sample.request(epoch=5)
        self.merge(signed={"policy": five, "signature": self.signature()["signature"]})
        for memory in ({}, NOTHING, {signer.SIGNATURE: self.took(sample.request(epoch=3))}):
            with self.subTest(memory=memory):
                self.stored = {signer.HALF: PUBLIC, **READ_NOW, **memory}
                self.assertEqual((self.run_it()[0], self.asked(), self.stored[signer.SIGNATURE]), (1, [], self.took(five)))
                self.assertIn("epoch 4 is below 5", self.reason())
        # Going back is a newer request with the older content.
        self.merge(request=sample.request(epoch=6))
        self.assertEqual((self.run_it()[0], self.signature()["epoch"], signer.REFUSED in self.stored), (0, 6, False))

    def test_a_signature_in_git_that_verifies_nothing_is_no_memory(self):
        """With an empty ConfigMap nobody knows then which epoch was the last, and the report does not say that there was none. It stops nothing
        while the ConfigMap has its own."""
        self.approve(sample.request(), signed={"policy": sample.request(), "signature": "0" * 128})
        self.assertEqual((self.run_it()[0], sorted(self.stored), self.asked()), (1, [signer.REFUSED], []))
        self.assertIn("which epoch was taken last is not known", self.reason())
        self.stored = {signer.HALF: PUBLIC, **NOTHING, **READ_NOW}
        self.assertEqual((self.run_it()[0], self.signature()["epoch"], "signature" in self.signature()), (0, 1, True))

    def test_a_file_is_byte_for_byte_what_the_tool_writes(self):
        """What the person who merges it reads is what is signed: no second member of a name, and no other form in which one could hide."""
        request = sample.request()
        for name, document in (("request", request), ("signed", {"policy": request, "signature": sample.sign(fleet.message(request))})):
            for form, text in sample.sample_forms(fleet.pretty(document)).items():
                with self.subTest(file=name, form=form):
                    self.stored = {}
                    self.approve(**{"request": request, "signed": EMPTY, name: text})
                    self.refuses("has a carriage return" if "carriage" in form else "a member is there twice" if "twice" in form else "is not written as")
        (self.repo / fleet.REQUEST).write_bytes(fleet.pretty(request).encode("utf-8").replace(b"relay", b"rel\xffay", 1))
        self.git("commit", "-q", "-a", "-m", "x")
        self.refuses("is not UTF-8")

    def test_what_it_refuses_before_it_logs_in(self):
        self.approve(sample.request())
        for files, said in (
                ({"public": "OWNER-FILLS: not yet\n"}, "holds no key yet"),
                ({"public": PUBLIC.replace("MCow", "MFkw")}, "is not one PEM public key"),
                ({"approvals": {"version": 1, "approvals": []}}, "is not for the one site"),
                ({"approvals": {"version": 1, "approvals": [ENTRY, {**ENTRY, "publicKey": "n" * 43}]}}, "is not for the one site"),
                ({"approvals": {"version": 1, "approvals": [{**ENTRY, "publicKey": "n" * 43}]}}, "is not for the one site"),
                ({"approvals": {"version": 1}}, "is not of its form"),
                ({"approvals": "{"}, "is not JSON"),
                ({"request": sample.request(maxAgents=2)}, "one VM agent may vouch"),
                ({"request": {**sample.request(), "epoch": "1"}}, "epoch must be"),
                ({"request": '{"epoch": 1, "epoch": 2}'}, "a member is there twice"),
                ({"signed": {"policy": 1, "signature": "x"}}, "is not a signed policy")):
            with self.subTest(said=said):
                kept = dict(self.files)
                self.merge(**files)
                self.refuses(said)
                self.files = kept
        for days, said in ((7.5, "less than half"), (14, "has ended"), (-2, "begins later")):
            self.merge()
            self.now = sample.NOW + datetime.timedelta(days=days)
            self.refuses(said)

    def test_a_key_that_is_not_the_committed_one_signs_nothing(self):
        self.approve(sample.request())
        for setting, value in (("exportable", True), ("allow_plaintext_backup", True), ("deletion_allowed", True), ("imported_key", True),
                               ("type", "ecdsa-p256"), ("auto_rotate_period", 2592000)):
            self.bao.key = {setting: value}
            self.refuses(f"has another {setting} than the provision Job gives it", [self.LOGIN, self.KEY])
        # Somebody turned it: the newest version has another half.
        self.bao.key = {"latest_version": 2, "keys": {"1": {"public_key": "x"}, "2": {"public_key": base64.b64encode(bytes.fromhex(OTHER)).decode("ascii")}}}
        self.refuses("has another public half than", [self.LOGIN, self.KEY])
        self.bao.key = {"keys": {"1": {"public_key": base64.b64encode(b"\x01" * 31).decode("ascii")}}}
        self.refuses("is 31 bytes and not 32: 44 characters that begin with 'AQEBAQEBAQ'", [self.LOGIN, self.KEY])
        self.bao.key = {"latest_version": None}
        self.assertIsInstance(self.run_it()[0], signer.Refusal)

    def test_a_key_that_is_turned_after_it_was_read_signs_with_the_version_that_was_compared(self):
        """OpenBao takes the newest version when a request names none."""
        self.approve(sample.request())
        good = self.bao.signed
        self.bao.signed = lambda message: good(message).replace("vault:v1:", f"vault:v{self.bao.calls[-1][2].get('key_version', 2)}:")
        self.assertEqual((self.run_it()[0], self.signature().get("key_version")), (0, 1))

    def test_the_same_reason_for_another_epoch_is_another_refusal(self):
        for epoch in (4, 5):
            commit = self.approve(sample.request(epoch=epoch, maxAgents=2))
            self.assertEqual(self.run_it()[0], 1)
            said = json.loads(self.stored[signer.REFUSED])
            self.assertEqual((said["epoch"], said["commit"]), (epoch, commit))

    def test_a_committed_half_that_is_not_the_published_one_is_said_before_a_policy_is_merged(self):
        """Merge C with a wrong half: the next run says so, and not only the first one that has something to sign."""
        self.assertEqual((self.run_it()[0], self.stored[signer.HALF]), (0, PUBLIC))
        self.asked()
        self.merge(public=sample.pem(OTHER))
        self.refuses("has another public half than")  # and nobody logs in
        self.merge(public=PUBLIC)
        self.assertEqual((self.run_it()[0], signer.REFUSED in self.stored, self.asked()), (0, False, []))
        # Nothing was published yet: the first run asks for the half, publishes it and compares it.
        self.stored = {}
        self.merge(public=sample.pem(OTHER))
        self.assertEqual((self.run_it()[0], self.stored[signer.HALF], self.asked()), (1, PUBLIC, [self.LOGIN, self.KEY]))
        self.assertIn("has another public half than", self.reason())

    def after(self, minutes):
        """A run at that time -> (its code, whether it wrote, what it asked OpenBao for)."""
        self.now, writes = sample.NOW + datetime.timedelta(minutes=minutes), self.writes
        return self.run_it()[0], self.writes - writes, self.asked()

    def test_a_key_that_was_made_anew_is_seen_with_nothing_to_sign(self):
        """OpenBao lost its storage, or came back without the key, and the provision Job made another one under the same name."""
        looked = [self.LOGIN, self.KEY]
        self.assertEqual(self.after(0), (0, 1, looked))
        # No half is committed yet, and the merge that commits one takes it from the report: each run looks. One write an hour is enough.
        self.assertEqual([self.after(minutes) for minutes in (5, 55)], [(0, 0, looked)] * 2)
        self.assertEqual((self.after(60), self.stored[signer.READ_AT]), ((0, 1, looked), "2026-02-01T01:00:00Z"))
        self.bao.half = OTHER
        self.assertEqual((self.after(65), self.stored[signer.HALF]), ((0, 1, looked), sample.pem(OTHER)))
        # The half is committed: it is read again after an hour, and the run says that the key is another one.
        self.merge(public=sample.pem(OTHER))
        self.assertEqual([self.after(minutes) for minutes in (70, 124)], [(0, 0, [])] * 2)
        self.bao.half = sample.SAMPLES[0][0]
        self.assertEqual((self.after(125), self.stored[signer.HALF]), ((1, 1, looked), PUBLIC))
        self.assertIn("has another public half than", self.reason())
        self.assertEqual(self.after(130), (1, 0, []))
        self.bao.half = OTHER
        self.assertEqual((self.after(185), signer.REFUSED in self.stored), ((0, 1, looked), False))
        # A time that cannot be is no reason to believe the half.
        for wrong in ("", "yesterday", "2027-01-01T00:00:00Z"):
            self.stored[signer.READ_AT] = wrong
            self.assertEqual(self.after(186), (0, 1, looked))

    def test_it_checks_its_own_signature_and_names_a_wrong_form(self):
        self.approve(sample.request())
        self.stored = {signer.SIGNATURE: self.took(sample.request())}  # the epoch stays taken, and nothing else is published of it
        text = fleet.message(sample.request())
        good = base64.b64encode(bytes.fromhex(sample.sign(text))).decode("ascii")
        for answer, said in (
                (f"vault:v2:{good}", "does not verify"),  # of a version that was not looked at
                ("vault:v1:" + base64.b64encode(bytes.fromhex(sample.sign(text + b" "))).decode("ascii"), "does not verify"),
                (f"vault:v1:{good[:-4]}", "is not 64 bytes in base64: 84 characters"), (f"bao:v1:{good}", "is not `vault:v<version>:`"), (None, "no text")):
            with self.subTest(said=said):
                self.bao.signed = lambda message, answer=answer: answer
                self.refuses(said, [self.LOGIN, self.KEY, self.SIGN])
                self.assertNotIn(good[:40], self.reason())

    def test_a_memory_that_it_did_not_write_ends_the_run(self):
        self.approve(sample.request())
        good = {"version": 1, "epoch": 1, "digest": "a" * 64, "signature": "b" * 128, "key_version": 1, "commit": "c" * 40}
        took = {name: good[name] for name in ("version", "epoch", "digest")}
        for text in ("", "{}", "[]", "x", '{"version": 1, "epoch": 9, "epoch": 0}', *(json.dumps(other) for other in (
                {**good, "epoch": "1"}, {**good, "digest": None}, {**good, "more": 1}, {**good, "signature": None}, {**took, "epoch": "1"},
                {**took, "digest": None}, {**took, "version": 2}, {**took, "signature": good["signature"]}, {"version": 1, "epoch": 1},
                {"version": True, "epoch": 0}, {"version": 1, "epoch": False}, {**took, "version": True}, {**took, "epoch": True}))):
            self.stored = {signer.SIGNATURE: text}
            code, _ = self.run_it()
            self.assertIsInstance(code, signer.Refusal, text)
            self.assertIn("its memory of the highest epoch", str(code))
            self.assertEqual((self.stored, self.asked()), ({signer.SIGNATURE: text}, []))

    def test_an_answer_that_is_no_answer_is_no_refusal_of_the_policy(self):
        self.approve(sample.request())
        self.bao = lambda *_: (503, b"")
        self.assertIsInstance(self.run_it()[0], signer.Refusal)
        self.assertEqual(self.stored, {}, "OpenBao is sealed: the report blames nobody")

    def test_an_undecided_setting_ends_it_before_anything_is_asked(self):
        for name in signer.SETTINGS:
            self.assertIsInstance(self.run_it(**{name: ""})[0], signer.Refusal, name)
        self.assertIsInstance(self.run_it(OPENBAO_ADDR="http://bao.invalid:8200")[0], signer.Refusal)
        self.assertEqual(self.asked(), [])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(signer.main([], {}), 2)
        self.assertIn("not decided", out.getvalue())


class Source(unittest.TestCase):
    def test_it_is_standard_library_only_and_the_copies_are_the_same(self):
        import ast
        ours = {"relay_agent_fleet_policy", "relay_agent_host_signer"}
        for name in ("relay_agent_policy_signer.py", "relay_agent_fleet_policy.py"):
            path = ROOT / "scripts" / name
            names = set()
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    names |= {alias.name.split(".")[0] for alias in node.names}
                elif isinstance(node, ast.ImportFrom):
                    names.add(node.module.split(".")[0])
            self.assertLessEqual(names - set(sys.stdlib_module_names), ours, name)
            self.assertEqual((ROOT / "kubernetes/apps/relay-agent-release" / name).read_bytes(), path.read_bytes())
        done = subprocess.run([sys.executable, "-I", "-c", "import sys; sys.modules['yaml'] = None; sys.path.insert(0, sys.argv[1]); "
                               "import relay_agent_policy_signer", str(ROOT / "kubernetes/apps/relay-agent-release")], capture_output=True, text=True,
                              timeout=60, check=False)
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))


if __name__ == "__main__":
    unittest.main()
