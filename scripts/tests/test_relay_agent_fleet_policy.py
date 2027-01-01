"""The policy of Relay's agents: its form, its bytes, its dates, and the two forms of its key (relay issue 1051).

    python3 -m unittest scripts.tests.test_relay_agent_fleet_policy -v

Offline, and NO KEY IS MADE HERE: the check of a signature is held against the published samples of RFC 8032 (section 7.1), and where a test
needs another text signed, it is signed with the first sample's seed, which everybody can read there. What OpenBao answers is asked where one
runs: scripts/tests/test-openbao-relay-agent-iac-provision.sh.
"""
import base64
import copy
import datetime
import hashlib
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import relay_agent_fleet_policy as fleet  # noqa: E402

#: RFC 8032, section 7.1, TEST 1 to 3: the public half, the message, the signature.
SAMPLES = (
    ("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a", "",
     "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"),
    ("3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c", "72",
     "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"),
    ("fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025", "af82",
     "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a"),
)
#: The published seed of TEST 1. It is in every copy of the RFC, so nothing is safe with it.
PUBLISHED_SEED = "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
NOW = datetime.datetime(2026, 2, 1, tzinfo=datetime.timezone.utc)
SITE_KEY = "k" * 43


def pem(half):
    """A public half, in hex, as the committed file has it."""
    return fleet.public_pem(base64.b64encode(bytes.fromhex(half)).decode("ascii"))


def _encoded(point):
    x, y = (value * pow(point[2], -1, fleet._P) % fleet._P for value in point[:2])
    return (y | (x & 1) << 255).to_bytes(32, "little")


def sign(message, seed=PUBLISHED_SEED):
    """The 128 hex digits of the signature over MESSAGE with a published seed: RFC 8032, section 5.1.6."""
    wide = hashlib.sha512(bytes.fromhex(seed)).digest()
    scalar = int.from_bytes(wide[:32], "little") & (1 << 254) - 8 | 1 << 254
    half = _encoded(fleet._times(scalar, fleet._BASE))
    nonce = int.from_bytes(hashlib.sha512(wide[32:] + message).digest(), "little") % fleet._L
    first = _encoded(fleet._times(nonce, fleet._BASE))
    challenge = int.from_bytes(hashlib.sha512(first + half + message).digest(), "little") % fleet._L
    return (first + ((nonce + challenge * scalar) % fleet._L).to_bytes(32, "little")).hex()


def request(epoch=1, now=NOW, days=14, **limits):
    """A policy in the narrow form, for the site whose public key is SITE_KEY."""
    day = datetime.timedelta(days=1)
    return {"schema": fleet.SCHEMA, "epoch": epoch, "validFrom": fleet.milliseconds(now), "expiresAt": fleet.milliseconds(now + days * day),
            "runExpiresAt": fleet.milliseconds(now + (days + 1) * day),
            "installations": [{"tenantId": "00000000-0000-4000-8000-000000000001", "installationId": fleet.installation_of(SITE_KEY),
                               "ownerId": "11111111-1111-4111-8111-111111111111", "maxFleets": 1, "maxAgents": 1, "busIds": [],
                               "maxLifetimeSeconds": 28800, "turnMinutes": 120, "maxUses": 40, "maxReplacements": 3, "allowNewBus": True,
                               "maxBuses": 20, **limits,
                               "templates": [{"templateId": "22222222-2222-4222-8222-222222222222", "templateDigest": "a" * 64,
                                              "inferenceDigest": "b" * 64, "profile": fleet.PROFILE, "tokenLimit": fleet.NO_LIMIT,
                                              "runtimeImage": "registry.example.invalid/relay/worker@sha256:" + "c" * 64}]}]}


def sample_forms(good):
    """Other files that say the same as GOOD, which is one of `fleet.pretty`: how they differ -> the text."""
    found = json.loads(good)
    return {
        "no newline at the end": good[:-1], "one more newline": good + "\n", "other white space": json.dumps(found, sort_keys=True) + "\n",
        "a blank at the end of a line": good.replace(",\n", ", \n", 1), "carriage returns": good.replace("\n", "\r\n"),
        "a carriage return alone": good.replace("\n", "\r"), "one carriage return": good.replace("\n", "\r\n", 1),
        "another order": json.dumps(dict(reversed(found.items())), indent=2) + "\n", "an escaped letter": good.replace('"relay', '"\\u0072elay', 1),
        "a member twice": re.sub(r'( *"epoch": \d+,\n)', r"\1\1", good), "a member of the site twice": re.sub(r'( *"maxUses": \d+,\n)', r"\1\1", good)}


class TheSignature(unittest.TestCase):
    def test_the_samples_of_the_rfc(self):
        for half, message, signature in SAMPLES:
            self.assertTrue(fleet.verifies(pem(half), bytes.fromhex(message), signature), half)
        self.assertEqual(sign(b""), SAMPLES[0][2], "and what signs in the tests is the RFC's algorithm")

    def test_one_other_bit_anywhere_is_no_signature(self):
        half, message, signature = SAMPLES[2]
        raw = bytes.fromhex(signature)
        for at in (0, 31, 32, 63):
            other = bytes(byte ^ (1 if index == at else 0) for index, byte in enumerate(raw))
            self.assertFalse(fleet.verifies(pem(half), bytes.fromhex(message), other.hex()), at)
        self.assertFalse(fleet.verifies(pem(half), b"\xaf\x83", signature))
        self.assertFalse(fleet.verifies(pem(SAMPLES[0][0]), bytes.fromhex(message), signature))
        # The same scalar and one more turn: a second signature of the same text, which the RFC refuses.
        turned = int.from_bytes(raw[32:], "little") + fleet._L
        self.assertFalse(fleet.verifies(pem(half), bytes.fromhex(message), (raw[:32] + turned.to_bytes(32, "little")).hex()))
        for form in ("", signature.upper(), signature[:-2], signature + "00", "vault:v1:" + signature):
            self.assertFalse(fleet.verifies(pem(half), bytes.fromhex(message), form), form[:12])
        # Two halves that are no point of the curve: 2 is no y of one, and p + 1 is written too large.
        for number in (2, fleet._P + 1):
            self.assertFalse(fleet.verifies(pem(number.to_bytes(32, "little").hex()), b"", SAMPLES[0][2]), number)

    @unittest.skipUnless(shutil.which("openssl"), "openssl is not installed")
    def test_openssl_says_the_same(self):
        """The checks of the forge ask it, and the signer cannot: its image has none."""
        cases = [(half, bytes.fromhex(message), signature) for half, message, signature in SAMPLES]
        text = fleet.message(request())
        cases += [(SAMPLES[0][0], text, sign(text)), (SAMPLES[0][0], text + b" ", sign(text)), (SAMPLES[1][0], text, sign(text)),
                  (SAMPLES[1][0], b"\x72", SAMPLES[2][2])]
        said = []
        for half, message, signature in cases:
            with tempfile.TemporaryDirectory() as work:
                names = [pathlib.Path(work, name) for name in ("key", "message", "signature")]
                for name, data in zip(names, (pem(half).encode("ascii"), message, bytes.fromhex(signature))):
                    name.write_bytes(data)
                done = subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", names[0], "-rawin", "-in", names[1], "-sigfile",
                                       names[2]], capture_output=True, text=True, timeout=60, check=False)
            if done.returncode and not message:
                continue  # openssl before 3.2 takes no empty text at all
            said.append(done.returncode == 0)
            self.assertEqual(fleet.verifies(pem(half), message, signature), said[-1], done.stderr)
        self.assertEqual(said[-6:], [True, True, True, False, False, False])


class TheForms(unittest.TestCase):
    """What OpenBao says of an Ed25519 key, turned into what Relay reads. A refusal names the form it got, and not the value."""

    def test_the_public_half(self):
        text = pem(SAMPLES[0][0])
        self.assertEqual(text, "-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEA11qYAYKxCrfVS/7TyWQHOg7hcvPapiMlrwIaaPcHURo=\n-----END PUBLIC KEY-----\n")
        self.assertEqual(fleet.key_of(text), text)
        self.assertIsNone(fleet.key_of("OWNER-FILLS: not yet\n"))
        for size in (0, 31, 33, 44):
            given = base64.b64encode(b"\x07" * size).decode("ascii")
            with self.assertRaisesRegex(fleet.Problem, f"is {size} bytes and not 32: {len(given)} characters that begin with") as caught:
                fleet.public_pem(given)
            self.assertTrue(size == 0 or given not in str(caught.exception))
        for given, said in ((text, "is not base64: [0-9]+ characters that begin with '-----BEGIN'"), (None, "no text \\(NoneType\\)"),
                            ({"x": 1}, "no text \\(dict\\)"), ("Zürich", "is not base64")):
            with self.assertRaisesRegex(fleet.Problem, said):
                fleet.public_pem(given)

    def test_the_committed_half(self):
        text = pem(SAMPLES[0][0])
        for other in (text + "\n", text * 2, text.replace("PUBLIC", "PRIVATE"), text.replace("MCowBQYDK2VwAyEA", "MFkwEwYHKoZIzj0C"), "", " " + text):
            with self.assertRaises(fleet.Problem):
                fleet.key_of(other)

    def test_the_signature(self):
        half, message, signature = SAMPLES[1]
        given = "vault:v7:" + base64.b64encode(bytes.fromhex(signature)).decode("ascii")
        self.assertEqual(fleet.signature_of(given), (7, signature))
        self.assertTrue(fleet.verifies(pem(half), bytes.fromhex(message), fleet.signature_of(given)[1]))
        body = given.split(":")[2]
        for wrong, said in (
                (f"bao:v1:{body}", "is not `vault:v<version>:` and base64: 95 characters that begin with 'bao:v1:"),
                (f"vault:{body}", "is not `vault:v<version>:`"), (f"vault:v0:{body}", "is not `vault:v<version>:`"),
                (f"vault:v1:v2:{body}", "is not `vault:v<version>:`"), (signature, "128 characters that begin with"), (None, "no text"),
                (f"vault:v1:{body[:-4]}", "behind vault:v1: is not 64 bytes in base64: 84 characters that begin with"),
                ("vault:v1:" + base64.b64encode(b"\x30" * 72).decode("ascii"), "is not 64 bytes in base64: 96 characters"),
                (f"vault:v1:{body[:-1]}!", "is not 64 bytes in base64")):
            with self.subTest(wrong=str(wrong)[:16]), self.assertRaises(fleet.Problem) as caught:
                fleet.signature_of(wrong)
            self.assertIn(said, str(caught.exception))
            self.assertNotIn(body[:40], str(caught.exception))


class ThePolicy(unittest.TestCase):
    def test_what_is_signed_is_the_schema_a_zero_byte_and_the_policy(self):
        self.assertEqual(fleet.message({"b": [1, {"z": None, "ä": True}], "a": "x"}),
                         b'relay.standard-fleets/v1\x00{"a":"x","b":[1,{"z":null,"\xc3\xa4":true}]}')
        one = request()
        self.assertEqual(fleet.digest(one), fleet.digest(json.loads(json.dumps(dict(reversed(one.items())), indent=4))))
        self.assertNotEqual(fleet.digest(one), fleet.digest(request(epoch=2)))

    def test_the_installation_is_what_relay_makes_of_the_key(self):
        told = json.loads((ROOT / "scripts/relay-agent-chart-contract.json").read_text(encoding="utf-8"))["installation"]
        self.assertEqual(fleet.installation_of(told["public_key"]), told["id"])

    def test_a_member_twice_is_no_policy(self):
        self.assertIsNone(fleet.document('{"OPERATOR-FILLS": "x"}', "f"))
        self.assertEqual(fleet.document('{"epoch": 1}', "f"), {"epoch": 1})
        for text, said in (('{"epoch": 1, "epoch": 2}', "f: a member is there twice"), ('{"a": {"b": 1, "b": 1}}', "twice"), ("[]", "is not a JSON object"),
                           ("", "is not JSON"), ("[" * 100000, "is not JSON")):
            with self.assertRaisesRegex(fleet.Problem, said):
                fleet.document(text, "f")

    def test_a_policy_stands_in_git_in_one_form_only(self):
        """Byte for byte. Each of the others says the same policy, or one reader says so and another one does not."""
        one = request()
        good = fleet.pretty(one)
        self.assertEqual(fleet.ours(good, "f"), one)
        self.assertEqual(fleet.pretty(dict(reversed(one.items()))), good, "the order in which it was made is no difference")
        self.assertEqual(fleet.pretty({"b": [1], "a": "ä"}), '{\n  "a": "ä",\n  "b": [\n    1\n  ]\n}\n')
        for name, text in sample_forms(good).items():
            with self.subTest(form=name):
                self.assertNotEqual(text, good)
                with self.assertRaisesRegex(fleet.Problem, "^f: a member is there twice$" if "twice" in name else "^f is not written as scripts/"):
                    fleet.ours(text, "f")
        for free in ('{"OPERATOR-FILLS": "x"}', '{\n\n "OPERATOR-FILLS": "x" }'):
            self.assertIsNone(fleet.ours(free, "f"), "nobody signs the placeholder")

    def test_the_form(self):
        self.assertEqual(fleet.problems_of_the_form(request()), [])
        site = ("installations", 0)
        template = (*site, "templates", 0)
        for where, member, value, said in (
                ((), "epoch", 0, "epoch must be"), ((), "epoch", True, "epoch must be"), ((), "epoch", "1", "epoch must be"),
                ((), "schema", "relay.other/v1", "schema must be"), ((), "installations", [], "must be one site"),
                ((), "expiresAt", fleet.milliseconds(NOW), "validFrom comes before"), ((), "validFrom", 1770000000, "a time in milliseconds"),
                ((), "note", "x", "has note, which no policy of this estate has"),
                (site, "maxAgents", 2, "one VM agent may vouch"), (site, "maxFleets", 2, "one fleet"), (site, "maxUses", 0, "maxUses must be"),
                (site, "maxBuses", 257, "maxBuses must be"), (site, "allowNewBus", 1, "true or false"), (site, "busIds", ["x"], "an empty list"),
                (site, "maxLifetimeSeconds", 604801, "maxLifetimeSeconds must be"), (site, "turnMinutes", 721, "turnMinutes must be"),
                (site, "extendedLifetime", True, "has extendedLifetime"), (site, "capacity", 2, "has capacity"), (site, "turnSenders", ["x"], "has turnSenders"),
                (site, "ownerId", "somebody", "ownerId must be an id"), (site, "templates", [], "one template"),
                (template, "tokenLimit", 999999999, "stands for no token limit"), (template, "profile", "standard-v1", "profile must be"),
                (template, "profile", "pi-managed-v1", "profile must be devvm-standard-v1"),  # a name of Relay's too, and no VM's
                (template, "runtimeImage", "registry.example.invalid/relay/worker:latest", "an image by its digest"),
                (template, "templateDigest", "A" * 64, "a digest"), (template, "standard", {}, "has standard")):
            with self.subTest(member=member, value=value):
                one = request()
                place = one
                for step in where:
                    place = place[step]
                place[member] = value
                left = fleet.problems_of_the_form(one)
                self.assertEqual(len(left), 1, left)
                self.assertIn(said, left[0])

    def test_no_member_may_be_left_out(self):
        """Relay fills two of them in: `maxUses` with four starts for the whole life of the policy."""
        whole, count = request(), 0
        for at in ((), ("installations", 0), ("installations", 0, "templates", 0)):
            place = whole
            for step in at:
                place = place[step]
            for member in list(place):
                one = copy.deepcopy(whole)
                cut = one
                for step in at:
                    cut = cut[step]
                del cut[member]
                self.assertTrue([line for line in fleet.problems_of_the_form(one) if f"has no {member}" in line], member)
                count += 1
        self.assertEqual(count, 6 + 13 + 6)
        self.assertEqual(set(fleet.PLACEMENT), set(whole["installations"][0]))
        for other in (None, [], "x", {"installations": [1]}):
            self.assertTrue(fleet.problems_of_the_form(other), other)

    def test_the_dates(self):
        day = datetime.timedelta(days=1)
        for days, at, said in ((14, 0, None), (14, 6.9, None), (14, 7.1, "less than half"), (14, 14, "has ended"), (14, -0.9, None),
                               (14, -1.1, "begins later than in a day"), (31, 0, None), (32, 0, "longer than 31 days")):
            with self.subTest(days=days, at=at):
                left = fleet.problems_of_the_dates(request(days=days), NOW + at * day)
                self.assertEqual(left == [], said is None, left)
                self.assertIn(said or "", "".join(left))
        self.assertEqual([fleet.ended(request(), NOW + at * day) for at in (-2, 13.9, 14, 15)], [False, False, True, True])
        late = {**request(), "runExpiresAt": fleet.milliseconds(NOW + 22 * day)}
        self.assertIn("more than 7 days after it", fleet.problems_of_the_dates(late, NOW)[0])


if __name__ == "__main__":
    unittest.main()
