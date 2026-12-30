"""The workstation's scoped UniFi key reader (owner decision 2026-12-26): the OpenBao policy and k8s-auth role
(openbao/home-net-unifi-provision-job.yaml), the identity-only namespace (openbao/openbao-clients.yaml), and the
workstation's client (scripts/edge/unifi_key.py), which scripts/edge/gateway.py uses instead of the breakglass token.
What the Job's script does against a real OpenBao, the login through a stand-in TokenReview included, is in
test-home-net-unifi-provision.sh.

    python3 -m unittest scripts.tests.test_openbao_home_net_unifi
"""
import contextlib
import getpass
import http.client
import inspect
import io
import json
import os
import pathlib
import re
import ssl
import subprocess
import sys
import tempfile
import unittest
import warnings
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
OPENBAO = ROOT / "kubernetes/apps/infrastructure/security/openbao"
JOB_FILE = "home-net-unifi-provision-job.yaml"
CLIENTS_FILE = "openbao-clients.yaml"
RUNBOOK = ROOT / "docs/runbooks/openbao-estate-credentials.md"
BREAKGLASS = "openbao-breakglass-token"
sys.path.insert(0, str(ROOT / "scripts" / "edge"))
import gateway  # noqa: E402
import unifi_key  # noqa: E402

# Every deciding field of the role, as the script must write it (a role write keeps what it omits).
ROLE_FIELDS = {
    "bound_service_account_names": '"$SA"',
    "bound_service_account_namespaces": '"$NS"',
    "bound_service_account_namespace_selector": '""',
    "audience": '"$AUD"',
    "token_bound_cidrs": '""',
    "token_policies": '"$WIFI_POLICY,$POLICY"',
    "token_ttl": "15m",
    "token_max_ttl": "15m",
    "token_explicit_max_ttl": "0",
    "token_period": "0",
    "token_num_uses": "0",
    "token_type": "batch",
    "token_no_default_policy": "true",
    "alias_name_source": "serviceaccount_uid",
}
POLICY_LINE = 'path "af/data/estate/unifi" { capabilities = ["read"] }'
WIFI_POLICY_LINE = 'path "af/data/estate/unifi-guest-wifi" { capabilities = ["read", "update"] }'
BOTH = '"token_policies":["home-net-unifi-guest-wifi","home-net-unifi-read"]'


def provision():
    cm, job = yaml.safe_load_all((OPENBAO / JOB_FILE).read_text(encoding="utf-8"))
    return cm, job, cm["data"]["provision.sh"]


def assigned(script, name):
    m = re.search(rf"^{name}=(.*)$", script, re.M)
    return m.group(1) if m else None


def role_write(script):
    """{field: value} of the one `bao write "$R"` block."""
    blocks = re.findall(r'^bao write "\$R" \\\n((?:  .*\\\n)*  .*)$', script, re.M)
    if len(blocks) != 1:
        raise AssertionError(f"expected one role write, found {len(blocks)}")
    return dict(line.strip().rstrip("\\").strip().split("=", 1) for line in blocks[0].splitlines())


def sh_function(script, name):
    return re.search(rf"^{name}\(\) \{{.*?^\}}", script, re.S | re.M).group(0)


class Manifests(unittest.TestCase):
    def setUp(self):
        self.cm, self.job, self.script = provision()

    def test_both_files_are_listed(self):
        listed = yaml.safe_load((OPENBAO / "kustomization.yaml").read_text(encoding="utf-8"))["resources"]
        self.assertIn(CLIENTS_FILE, listed)
        self.assertIn(JOB_FILE, listed)

    def test_the_names_are_the_clients(self):
        for variable, constant in (("POLICY", unifi_key.POLICY), ("WIFI_POLICY", unifi_key.WIFI_POLICY),
                                   ("ROLE", unifi_key.ROLE),
                                   ("SA", unifi_key.SERVICE_ACCOUNT), ("NS", unifi_key.NAMESPACE),
                                   ("AUD", unifi_key.AUDIENCE)):
            self.assertEqual(assigned(self.script, variable), constant, variable)
        self.assertEqual(assigned(self.script, "R"), '"auth/kubernetes/role/$ROLE"')
        self.assertEqual(unifi_key.SECRET_PATH, "af/data/estate/unifi")
        self.assertEqual(unifi_key.FIELD, "api_token")
        self.assertEqual(unifi_key.WIFI_PATH, "af/data/estate/unifi-guest-wifi")
        self.assertEqual(unifi_key.POLICIES, ["home-net-unifi-guest-wifi", "home-net-unifi-read"])
        self.assertEqual(unifi_key.TOKEN_TTL, 15 * 60)
        self.assertEqual(unifi_key.JWT_DURATION, "10m")

    def test_each_policy_is_its_reviewed_document_on_one_path(self):
        self.assertEqual(re.findall(r"bao policy write \"\$(\w+)\" - <<'EOF'\n(.*?)\nEOF", self.script, re.S),
                         [("POLICY", POLICY_LINE), ("WIFI_POLICY", WIFI_POLICY_LINE)])
        self.assertEqual(self.script.count("bao policy write"), 2)
        normalised = re.sub(r"\s", "", POLICY_LINE)
        wifi_normalised = re.sub(r"\s", "", WIFI_POLICY_LINE)
        self.assertEqual(assigned(self.script, "BASELINE"), f"'{normalised}'")
        self.assertEqual(assigned(self.script, "DESIRED"), '"$BASELINE"')
        # Nothing wrote the guest Wi-Fi policy before this Job, so its one reviewed form is the desired one.
        self.assertEqual(assigned(self.script, "WIFI_BASELINE"), f"'{wifi_normalised}'")
        self.assertEqual(assigned(self.script, "WIFI_DESIRED"), '"$WIFI_BASELINE"')
        # The script's own normalise() gives the same forms.
        for line, form in ((POLICY_LINE, normalised), (WIFI_POLICY_LINE, wifi_normalised)):
            got = subprocess.run(["sh", "-c", sh_function(self.script, "normalise") + "\nnormalise"], input=line,
                                 capture_output=True, text=True, check=True).stdout
            self.assertEqual(got, form)
        # Each verified after the write against its own desired form.
        for name, desired in (("POLICY", "DESIRED"), ("WIFI_POLICY", "WIFI_DESIRED")):
            self.assertEqual(self.script.count(f'[ "$(bao policy read "${name}" | normalise)" = "${desired}" ]'), 1)

    def test_the_guest_wifi_grant_is_read_and_update_on_one_exact_path(self):
        """`update` rewrites the document that exists; `create` could make another, `patch` merge without a read,
        the delete, destroy, undelete and metadata endpoints drop or reveal versions on demand. A glob would reach
        other paths. (Updates still count against KV v2's max_versions; the runbook says so.)"""
        path, capabilities = re.fullmatch(r'path "([^"]+)" \{ capabilities = \[(.*)\] \}', WIFI_POLICY_LINE).groups()
        self.assertEqual(path, unifi_key.WIFI_PATH)
        self.assertNotRegex(path, r"[*+]")
        self.assertEqual(re.findall(r'"(\w+)"', capabilities), ["read", "update"])

    def test_both_policies_are_guarded_before_anything_is_written(self):
        """A drifted guest Wi-Fi policy must stop the Job before the read policy or the role is rewritten."""
        guards = [m.start() for m in re.finditer(r'^guard "\$(?:POLICY|WIFI_POLICY)" ', self.script, re.M)]
        self.assertEqual(len(guards), 2)
        self.assertIn('guard "$POLICY" "$BASELINE" "$DESIRED"', self.script)
        self.assertIn('guard "$WIFI_POLICY" "$WIFI_BASELINE" "$WIFI_DESIRED"', self.script)
        first_write = min(self.script.index("bao policy write"), self.script.index('bao write "$R"'))
        self.assertLess(max(guards), first_write)
        guard = sh_function(self.script, "guard")
        self.assertIn("exit 1", guard)
        self.assertIn('[ "$prev_norm" != "$2" ] && [ "$prev_norm" != "$3" ]', guard)

    def test_every_role_field_is_written_and_read_back(self):
        self.assertEqual(role_write(self.script), ROLE_FIELDS)
        # The read-back list as the Job's shell expands it.
        source = re.search(r"for want in (.*?); do", self.script, re.S).group(1)
        names = "\n".join(f"{v}={assigned(self.script, v)}" for v in ("POLICY", "WIFI_POLICY", "SA", "NS", "AUD"))
        wants = subprocess.run(["sh", "-c", f'{names}\nfor want in {source}; do echo "$want"; done'],
                               capture_output=True, text=True, check=True).stdout.splitlines()
        self.assertEqual(wants, [
            BOTH, '"bound_service_account_names":["home-net-unifi"]',
            '"bound_service_account_namespaces":["openbao-clients"]', '"bound_service_account_namespace_selector":""',
            '"audience":"openbao-home-net-unifi"', '"token_bound_cidrs":[]', '"token_ttl":900', '"token_max_ttl":900',
            '"token_explicit_max_ttl":0', '"token_period":0', '"token_num_uses":0', '"token_type":"batch"',
            '"token_no_default_policy":true', '"alias_name_source":"serviceaccount_uid"'])
        self.assertEqual(sorted(w.split(":")[0].strip('"') for w in wants), sorted(ROLE_FIELDS))
        self.assertEqual(self.script.count('has "$rj" "$want"'), 1)

    def test_a_value_that_only_starts_alike_does_not_pass(self):
        function = sh_function(self.script, "has")

        def has(document, want):
            return subprocess.run(["sh", "-c", function + '\nhas "$1" "$2"', "sh", document, want]).returncode == 0

        for want, right, wrongs in (
                ('"token_ttl":900', '"token_ttl":900', ('"token_ttl":9000', '"token_ttl":90')),
                ('"token_policies":["home-net-unifi-read"]', '"token_policies":["home-net-unifi-read"]',
                 ('"token_policies":["home-net-unifi-read","default"]', '"token_policies":["default"]')),
                (BOTH, BOTH, (BOTH[:-1] + ',"default"]', '"token_policies":["home-net-unifi-guest-wifi"]',
                              '"token_policies":["home-net-unifi-read","home-net-unifi-guest-wifi"]')),
                ('"bound_service_account_names":["home-net-unifi"]', '"bound_service_account_names":["home-net-unifi"]',
                 ('"bound_service_account_names":["home-net-unifi","intruder"]',))):
            for document in ('{%s,"x":1}', '{"x":1,%s}'):
                self.assertTrue(has(document % right, want), right)
                for wrong in wrongs:
                    self.assertFalse(has(document % wrong, want), wrong)

    def test_the_job_has_its_siblings_shape(self):
        sibling = yaml.safe_load_all((OPENBAO / "sp-identity-dump-provision-job.yaml").read_text(encoding="utf-8"))
        sibling_image = list(sibling)[1]["spec"]["template"]["spec"]["containers"][0]["image"]
        self.assertEqual((self.cm["metadata"]["namespace"], self.job["metadata"]["namespace"]), ("openbao", "openbao"))
        self.assertEqual(self.job["metadata"]["annotations"]["kustomize.toolkit.fluxcd.io/force"], "enabled")
        self.assertEqual(self.job["spec"]["ttlSecondsAfterFinished"], 86400)
        pod = self.job["spec"]["template"]["spec"]
        self.assertIs(pod["automountServiceAccountToken"], False)
        self.assertEqual((pod["securityContext"]["runAsUser"], pod["securityContext"]["runAsNonRoot"]), (100, True))
        [container] = pod["containers"]
        self.assertEqual(container["image"], sibling_image)
        env = {e["name"]: e for e in container["env"]}
        self.assertEqual(env["BAO_TOKEN"]["valueFrom"]["secretKeyRef"],
                         {"name": BREAKGLASS, "key": "root_token", "optional": False})
        self.assertEqual([v["configMap"]["name"] for v in pod["volumes"] if "configMap" in v],
                         [self.cm["metadata"]["name"]])
        # It makes no KV document, no token, no mount and no auth method.
        self.assertNotRegex(self.script, r"\bbao (kv|delete|secrets|auth)\b|\bbao token (create|revoke)")

    def test_the_estate_path_holds_the_key_alone(self):
        """A grant is per path: a second field under estate/unifi would reach this reader too."""
        docs = yaml.safe_load_all((OPENBAO / "estate-provision-job.yaml").read_text(encoding="utf-8"))
        estate = next(d for d in docs if d and d.get("kind") == "ConfigMap")["data"]["provision.sh"]
        matrix = re.search(r'^\s*MATRIX="([^"]*)"', estate, re.M).group(1).replace("\\\n", " ").split()
        self.assertEqual([t for t in matrix if t.split(":")[0] == "unifi"], ["unifi:api_token"])
        self.assertRegex(RUNBOOK.read_text(encoding="utf-8"), r"(?m)^\| `af/estate/unifi` \| `api_token` \|")


class Namespace(unittest.TestCase):
    def test_the_namespace_holds_the_service_account_alone(self):
        docs = list(yaml.safe_load_all((OPENBAO / CLIENTS_FILE).read_text(encoding="utf-8")))
        self.assertEqual([(d["kind"], d["metadata"]["name"]) for d in docs],
                         [("Namespace", "openbao-clients"), ("ServiceAccount", "home-net-unifi")])
        namespace, account = docs
        for mode in ("enforce", "audit", "warn"):
            self.assertEqual(namespace["metadata"]["labels"][f"pod-security.kubernetes.io/{mode}"], "restricted")
        self.assertEqual(account["metadata"]["namespace"], unifi_key.NAMESPACE)
        self.assertEqual(account["metadata"]["name"], unifi_key.SERVICE_ACCOUNT)
        self.assertIs(account["automountServiceAccountToken"], False)
        self.assertEqual(set(account), {"apiVersion", "kind", "metadata", "automountServiceAccountToken"})

    def test_nothing_else_names_the_namespace(self):
        """No workload, RoleBinding, SecretStore or ClusterSecretStore may use these accounts: ESO, for one, mints a
        token for any ServiceAccount a store names. Only the namespace, its accounts, the provision script and the
        kustomization's file name may say openbao-clients."""
        allowed = {("Namespace", "", "openbao-clients"), ("ServiceAccount", "openbao-clients", "home-net-unifi"),
                   ("ConfigMap", "openbao", "openbao-home-net-unifi-provision-script")}
        bad = []
        for path in sorted(p for p in (ROOT / "kubernetes").rglob("*") if p.is_file()):
            text = path.read_text(encoding="utf-8", errors="replace")
            if "openbao-clients" not in text:
                continue
            rel = str(path.relative_to(ROOT))
            if path.suffix not in (".yaml", ".yml"):
                bad.append(f"{rel}: not a manifest")
                continue
            for doc in yaml.safe_load_all(text):
                if not isinstance(doc, dict) or "openbao-clients" not in json.dumps(doc):
                    continue
                meta = doc.get("metadata") or {}
                key = (doc.get("kind"), meta.get("namespace") or "", meta.get("name"))
                if key in allowed:
                    continue
                if doc.get("kind") == "Kustomization" and str(doc.get("apiVersion")).startswith("kustomize.config"):
                    rest = {k: v for k, v in doc.items() if k != "resources"}
                    if "openbao-clients" not in json.dumps(rest) and \
                            all(r == CLIENTS_FILE or "openbao-clients" not in r for r in doc["resources"]):
                        continue
                bad.append(f"{rel}: {key}")
        self.assertEqual(bad, [])


# Synthetic stand-ins: shaped like the real thing, valid nowhere.
JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJzeW50aGV0aWMifQ.c3ludGhldGljLXNpZ25hdHVyZQ"
JWT_NO_AUD = "eyJhbGciOiJSUzI1NiJ9.eyJhdWQiOiJhcGlzZXJ2ZXIifQ.c3ludGhldGljLXNpZ25hdHVyZTI"
VAULT_TOKEN = "b.AAAAAQsyntheticbatchtokenvalue"
KEY = "synthetic0unifi0key0abcdef012345"
OLD_PSK = "synthetic0old0guest0passphrase"
NEW_PSK = "synthetic new guest passphrase!"
CHILD_TOKEN = "s.syntheticchildtokenvalue"
IP = "192.0.2.10"
NO_VERSION = 2 ** 53 - 1  # a check-and-set version that no KV v2 document reaches
# The guest Wi-Fi document as the 2026-12-25 guest-network script wrote it (names; synthetic values).
WIFI = {"ssid": "Synthetic Guest SSID", "network": "SyntheticGuestNet", "vlan": "60", "passphrase": OLD_PSK}


def kubectl(argv, **kwargs):
    if argv[:1] != ["kubectl"]:
        raise AssertionError(f"unexpected command {argv}")
    out = JWT if any(a.startswith("--audience=") for a in argv) else JWT_NO_AUD
    return subprocess.CompletedProcess(argv, 0, (out + "\n").encode(), b"")


class FakeBao:
    """The answers of a correctly provisioned OpenBao to the role's token, changeable per test. A call that a drifted
    policy allows is answered as OpenBao answers it (test-home-net-unifi-provision.sh shows both): a batch token
    cannot create tokens (400), and a KV v2 write with a check-and-set version lands only if that version is the
    document's current one, 0 when there is none. What would have landed is kept in `minted` and `written`."""

    def __init__(self):
        self.calls = []
        self.auth = {"client_token": VAULT_TOKEN, "policies": ["home-net-unifi-guest-wifi", "home-net-unifi-read"],
                     "token_policies": ["home-net-unifi-guest-wifi", "home-net-unifi-read"], "token_type": "batch",
                     "renewable": False,
                     "lease_duration": 900, "orphan": True,
                     "metadata": {"role": "home-net-unifi", "service_account_name": "home-net-unifi",
                                  "service_account_namespace": "openbao-clients"}}
        self.document = {"api_token": KEY}
        self.read_status = 200
        self.version = 1  # the document's current version when the write arrives; 0: removed since the read
        self.allowed = set()  # (method, path) the token may do on top of the read
        self.accepts_apiserver_audience = False
        # The guest Wi-Fi document, which the role may read and update (a check-and-set on its version).
        self.wifi = dict(WIFI)
        self.wifi_version = 3
        self.wifi_read_status = 200
        self.wifi_write_answer = None  # (status, payload) instead of a correct vault's answer to the write
        self.readback = None  # what a read after a write returns instead of the stored document
        self.readback_version = None  # the version a read after a write reports instead of the stored one
        self.wifi_read_payload = None  # a 200 read answer to return as it is
        self.wifi_read_error = {"errors": ["permission denied"]}  # the answer to a read that is not 200
        self.readback_status = None  # the status of a read after a write, instead of 200
        self.writes = []
        self.minted, self.written = [], []

    def __call__(self, ip, method, path, token=None, body=None):
        self.calls.append((ip, method, path, token, body))
        if path == "auth/kubernetes/login":
            if body.get("jwt") == JWT or self.accepts_apiserver_audience:
                return 200, {"auth": self.auth}
            return 403, {"errors": ["invalid audience (aud) claim: audience claim does not match any expected "
                                    "audience"]}
        if token != VAULT_TOKEN:
            return 403, {"errors": ["permission denied"]}
        if (method, path) == ("GET", unifi_key.SECRET_PATH):
            if self.read_status != 200:
                return self.read_status, {"errors": ["permission denied"]}
            return 200, {"data": {"data": dict(self.document), "metadata": {"version": 1}}}
        if (method, path) == ("GET", unifi_key.WIFI_PATH):
            if self.wifi_read_status != 200:
                return self.wifi_read_status, self.wifi_read_error
            if self.readback_status is not None and self.writes:
                return self.readback_status, {"errors": ["internal error"]}
            if self.wifi_read_payload is not None:
                return 200, self.wifi_read_payload
            document = self.readback if self.readback is not None and self.writes else self.wifi
            version = self.readback_version if self.readback_version is not None and self.writes else self.wifi_version
            return 200, {"data": {"data": dict(document), "metadata": {"version": version}}}
        if (method, path) == ("POST", unifi_key.WIFI_PATH):
            self.writes.append(body)
            if self.wifi_write_answer is not None:
                return self.wifi_write_answer
            if (body.get("options") or {}).get("cas") != self.wifi_version:
                return 400, {"errors": ["check-and-set parameter did not match the current version"]}
            self.wifi, self.wifi_version = dict(body["data"]), self.wifi_version + 1
            return 200, {"data": {"version": self.wifi_version, "destroyed": False, "deletion_time": ""}}
        if (method, path) == ("POST", "auth/token/create") and (method, path) in self.allowed:
            if self.auth.get("token_type") == "batch":
                return 400, {"errors": ["batch tokens cannot create more tokens"]}
            self.minted.append(body)
            return 200, {"auth": {"client_token": CHILD_TOKEN}}
        if (method, path) == ("POST", unifi_key.SECRET_PATH) and (method, path) in self.allowed:
            cas = (body.get("options") or {}).get("cas")
            if cas is not None and cas != self.version:
                return 400, {"errors": ["check-and-set parameter did not match the current version"]}
            self.written.append(body)
            return 200, {"data": {"version": self.version + 1}}
        if (method, path) in self.allowed:
            return 200, {"data": {}}
        return 403, {"errors": ["permission denied"]}


@contextlib.contextmanager
def openbao(fake):
    with mock.patch.object(unifi_key.subprocess, "run", side_effect=kubectl) as run, \
            mock.patch.object(unifi_key, "openbao_ip", return_value=IP), \
            mock.patch.object(unifi_key, "request", side_effect=fake):
        yield run


def is_read_only(call, fake):
    """A call the live check may send: a read, a list, a login; a write whose check-and-set version no document has,
    which OpenBao refuses whether the document exists or not (cas=0 is not one: it creates a document that is gone);
    or a token creation by a batch token, which OpenBao refuses whatever the policy says."""
    _, method, path, _, body = call
    return (method in ("GET", "LIST")
            or (method, path) == ("POST", "auth/kubernetes/login")
            or ((method, path) == ("POST", unifi_key.SECRET_PATH) and body["options"] == {"cas": NO_VERSION})
            or ((method, path) == ("POST", "auth/token/create") and fake.auth.get("token_type") == "batch"))


def no_credential(testcase, *texts):
    for text in texts:
        for secret in (JWT, JWT_NO_AUD, VAULT_TOKEN, KEY, CHILD_TOKEN, OLD_PSK, NEW_PSK):
            testcase.assertNotIn(secret, text)


class Client(unittest.TestCase):
    def test_the_token_request_asks_for_the_audience_and_ten_minutes(self):
        with mock.patch.object(unifi_key.subprocess, "run", side_effect=kubectl) as run:
            self.assertEqual(unifi_key.mint_jwt(), JWT)
        argv, kwargs = run.call_args
        self.assertEqual(argv[0], ["kubectl", "--context", "admin@ai", "-n", "openbao-clients", "create", "token",
                                   "home-net-unifi", "--duration=10m", "--audience=openbao-home-net-unifi"])
        self.assertTrue(kwargs.get("capture_output"))
        self.assertNotIn("input", kwargs)

    def test_a_failed_token_request_shows_no_jwt(self):
        failed = subprocess.CompletedProcess([], 1, b"", f"error: something about {JWT}\n".encode())
        with mock.patch.object(unifi_key.subprocess, "run", return_value=failed):
            with self.assertRaises(unifi_key.UnifiKeyError) as e:
                unifi_key.mint_jwt()
        self.assertIn("exited 1", str(e.exception))
        no_credential(self, str(e.exception))
        for answer in (subprocess.CompletedProcess([], 0, b"Error from server (NotFound)\n", b""),
                       FileNotFoundError("kubectl")):
            with mock.patch.object(unifi_key.subprocess, "run", side_effect=[answer]):
                with self.assertRaises(unifi_key.UnifiKeyError):
                    unifi_key.mint_jwt()

    def test_fetch_logs_in_and_reads_one_path(self):
        fake = FakeBao()
        fake.document["another"] = "field"
        with openbao(fake):
            self.assertEqual(unifi_key.fetch(), KEY)
        self.assertEqual(fake.calls, [
            (IP, "POST", "auth/kubernetes/login", None, {"role": "home-net-unifi", "jwt": JWT}),
            (IP, "GET", "af/data/estate/unifi", VAULT_TOKEN, None)])

    def test_no_failure_shows_a_credential(self):
        def login_echoes_the_jwt(ip, method, path, token=None, body=None):
            return 400, {"errors": [f"login failed for {body['jwt']}"]}

        unreadable, no_field = FakeBao(), FakeBao()
        unreadable.read_status = 403
        no_field.document = {"other": KEY}
        for name, fake in (("login", login_echoes_the_jwt), ("read", unreadable), ("field", no_field)):
            with self.subTest(name):
                out, err = io.StringIO(), io.StringIO()
                with openbao(fake), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    with self.assertRaises(unifi_key.UnifiKeyError) as e:
                        unifi_key.fetch()
                no_credential(self, str(e.exception), out.getvalue(), err.getvalue())

    def test_the_check_passes_on_a_correct_vault_and_shows_names_and_lengths_only(self):
        fake, out = FakeBao(), io.StringIO()
        with openbao(fake):
            self.assertEqual(unifi_key.check(out), 0, out.getvalue())
        text = out.getvalue()
        self.assertIn(f"api_token: {len(KEY)} characters", text)
        self.assertIn("fields ['api_token']", text)
        self.assertIn(f"GET {unifi_key.WIFI_PATH}: 200, fields ['network', 'passphrase', 'ssid', 'vlan']", text)
        self.assertIn("put-guest-wifi writes field passphrase", text)
        for value in (WIFI["ssid"], WIFI["network"], OLD_PSK):
            self.assertNotIn(value, text)
        self.assertEqual(fake.writes, [])
        self.assertNotIn("FAIL", text)
        no_credential(self, text)
        sent = {(m, p) for _, m, p, _, _ in fake.calls}
        for method, path, _ in unifi_key.DENIED:
            self.assertIn((method, path), sent)
        write = [c for c in fake.calls if c[1] == "POST" and c[2] == unifi_key.SECRET_PATH]
        self.assertEqual([c[4] for c in write], [{"options": {"cas": NO_VERSION}, "data": {"probe": "x"}}])
        self.assertIn(("POST", "auth/token/create"), sent)

    def test_the_check_fails_on_each_wider_grant(self):
        def default_policy(f):
            f.auth["policies"] = f.auth["token_policies"] = ["default", "home-net-unifi-read"]

        def service_token(f):
            f.auth.update(token_type="service", renewable=True)

        def long_life(f):
            f.auth["lease_duration"] = 14400

        def another_identity(f):
            f.auth["metadata"]["service_account_namespace"] = "default"

        def second_field(f):
            f.document["password"] = "x"

        def metadata(f):
            f.allowed.add(("GET", "af/metadata/estate/unifi"))

        def listing(f):
            f.allowed.add(("LIST", "af/metadata/estate"))

        def writing(f):
            f.allowed.add(("POST", "af/data/estate/unifi"))

        def other_path(f):
            f.allowed.add(("GET", "af/data/estate/proxmox"))

        def apiserver_audience(f):
            f.accepts_apiserver_audience = True

        def guest_metadata(f):
            f.allowed.add(("GET", "af/metadata/estate/unifi-guest-wifi"))

        def guest_unreadable(f):
            f.wifi_read_status = 403

        def guest_without_version(f):
            f.wifi_read_payload = {"data": {"data": dict(WIFI), "metadata": {}}}

        for change in (default_policy, service_token, long_life, another_identity, second_field, metadata, listing,
                       writing, other_path, apiserver_audience, guest_metadata, guest_unreadable,
                       guest_without_version):
            with self.subTest(change.__name__):
                fake, out = FakeBao(), io.StringIO()
                change(fake)
                with openbao(fake):
                    self.assertEqual(unifi_key.check(out), 1, out.getvalue())
                self.assertIn("FAIL", out.getvalue())
                no_credential(self, out.getvalue())

    def test_a_gone_guest_document_is_reported_and_the_check_passes(self):
        """After a vault wipe the guest document is gone (404, a read the policy allowed): that says nothing against
        the login, so the check passes and says how the document comes back."""
        fake, out = FakeBao(), io.StringIO()
        fake.wifi_read_status = 404
        with openbao(fake):
            self.assertEqual(unifi_key.check(out), 0, out.getvalue())
        self.assertIn(f"ok   GET {unifi_key.WIFI_PATH}: 404, the document is gone", out.getvalue())
        self.assertIn("re-creates it once with their own login", out.getvalue())
        self.assertNotIn("put-guest-wifi writes field", out.getvalue())

    def test_the_write_probe_is_not_sent_without_a_readable_document(self):
        fake, out = FakeBao(), io.StringIO()
        fake.read_status = 403
        with openbao(fake):
            self.assertEqual(unifi_key.check(out), 1)
        self.assertEqual([c for c in fake.calls if c[1] == "POST" and c[2] == unifi_key.SECRET_PATH], [])
        self.assertIn("not sent", out.getvalue())

    def test_the_check_changes_nothing_even_on_a_drifted_vault(self):
        """The check is run to find drift, so it must change nothing on a vault whose role or policy has drifted,
        and fail there: no token minted, no document written, the document removed between the check's read and
        its write included."""
        def correct(f):
            pass

        def service_token_that_may_create(f):
            f.auth.update(token_type="service", renewable=True)
            f.auth["policies"] = f.auth["token_policies"] = ["default", "home-net-unifi-read"]
            f.allowed.add(("POST", "auth/token/create"))

        def policy_allows_token_creation(f):
            f.allowed.add(("POST", "auth/token/create"))

        def policy_allows_writing(f):
            f.allowed.add(("POST", unifi_key.SECRET_PATH))

        def document_removed_before_the_write(f):
            f.allowed.add(("POST", unifi_key.SECRET_PATH))
            f.version = 0

        for change in (correct, service_token_that_may_create, policy_allows_token_creation, policy_allows_writing,
                       document_removed_before_the_write):
            with self.subTest(change.__name__):
                fake, out = FakeBao(), io.StringIO()
                change(fake)
                with openbao(fake):
                    code = unifi_key.check(out)
                self.assertEqual((fake.minted, fake.written), ([], []), out.getvalue())
                self.assertEqual([c[1:3] for c in fake.calls if not is_read_only(c, fake)], [])
                self.assertEqual(code, 0 if change is correct else 1, out.getvalue())
                no_credential(self, out.getvalue())

    def test_a_policy_that_allows_token_creation_fails_the_check(self):
        """The policy keeps its name and gains auth/token/create; the login still gives the batch token with that
        policy alone. The check sends the creation itself, which a batch token cannot do: 403 is the policy's
        refusal, and OpenBao's 400 (the policy allows it, the token type does not) fails."""
        fake, out = FakeBao(), io.StringIO()
        fake.allowed.add(("POST", "auth/token/create"))
        with openbao(fake):
            self.assertEqual(unifi_key.check(out), 1, out.getvalue())
        self.assertIn("FAIL POST auth/token/create: 400", out.getvalue())
        self.assertEqual([c[3:] for c in fake.calls if c[2] == "auth/token/create"], [(VAULT_TOKEN, {})])
        self.assertEqual(fake.minted, [])
        self.assertNotIn("sys/capabilities-self", [c[2] for c in fake.calls])

    def test_the_write_probe_matches_no_version(self):
        """cas=0 creates a document that is gone; the probe's version matches no document, present or not."""
        self.assertEqual(unifi_key.WRITE_PROBE, {"options": {"cas": NO_VERSION}, "data": {"probe": "x"}})
        for version in (0, 1):
            with self.subTest(version=version):
                fake, out = FakeBao(), io.StringIO()
                fake.allowed.add(("POST", unifi_key.SECRET_PATH))
                fake.version = version
                with openbao(fake):
                    self.assertEqual(unifi_key.check(out), 1, out.getvalue())
                self.assertIn(f"FAIL POST {unifi_key.SECRET_PATH}: 400", out.getvalue())
                self.assertEqual(fake.written, [])

    def test_the_dev_server_test_sends_the_checks_own_probes(self):
        """test-home-net-unifi-provision.sh sends the check's write body and its token creation, to the scoped token
        and to one whose policy allows both."""
        script = (ROOT / "scripts/tests/test-home-net-unifi-provision.sh").read_text(encoding="utf-8")
        self.assertIn(f"WRITE='{json.dumps(unifi_key.WRITE_PROBE, separators=(',', ':'))}'", script)
        for part in ("batch tokens cannot create more tokens", "check-and-set parameter did not match",
                     "bao kv metadata delete -mount=af estate/unifi"):
            self.assertIn(part, script)

    def test_a_wrong_token_type_or_policy_stops_the_check_at_the_login(self):
        """Once the login shows a token other than the batch token with the two policies alone, nothing more is
        sent: not the read, not a probe, not a second token request."""
        def service_token(f):
            f.auth.update(token_type="service", renewable=True)

        def no_token_type(f):
            del f.auth["token_type"]

        def default_policy(f):
            f.auth["policies"] = f.auth["token_policies"] = ["default", "home-net-unifi-read"]

        def another_policy(f):
            f.auth["token_policies"] = ["admin"]

        def read_policy_alone(f):  # the role as it was before the guest Wi-Fi policy
            f.auth["policies"] = f.auth["token_policies"] = ["home-net-unifi-read"]

        def a_third_policy(f):
            f.auth["policies"] = f.auth["token_policies"] = ["home-net-unifi-guest-wifi", "home-net-unifi-read", "x"]

        def not_a_list(f):
            f.auth["policies"] = "home-net-unifi-guest-wifi,home-net-unifi-read"

        for change in (service_token, no_token_type, default_policy, another_policy, read_policy_alone,
                       a_third_policy, not_a_list):
            with self.subTest(change.__name__):
                fake, out = FakeBao(), io.StringIO()
                change(fake)
                with openbao(fake) as run:
                    self.assertEqual(unifi_key.check(out), 1, out.getvalue())
                self.assertEqual(fake.calls, [
                    (IP, "POST", "auth/kubernetes/login", None, {"role": "home-net-unifi", "jwt": JWT})])
                self.assertEqual(run.call_count, 1)
                self.assertIn("nothing more is sent", out.getvalue())
                # The login's own token is the one thing the check leaves behind, and it says so.
                self.assertIn("is not revoked", out.getvalue())
                self.assertIn("valid until its TTL ends", out.getvalue())
                self.assertIn("check FAILED", out.getvalue())
                no_credential(self, out.getvalue())

    def test_the_check_and_the_reader_take_the_same_keys(self):
        """`check passed` must mean that fetch() would return the key: a string that is not empty once stripped,
        as read_key() takes it. A field of the right name holding anything else fails both."""
        for n, (value, usable) in enumerate((
                ("", False), ("   \n", False), (None, False), (123, False), (True, False), ([KEY], False),
                ({"k": KEY}, False), (KEY, True), (f"  {KEY}\n", True))):
            with self.subTest(n, type=type(value).__name__):
                fake, out = FakeBao(), io.StringIO()
                fake.document = {"api_token": value}
                with openbao(fake):
                    passed = unifi_key.check(out) == 0
                    try:
                        read = unifi_key.read_key(IP, VAULT_TOKEN) == KEY
                    except unifi_key.UnifiKeyError:
                        read = False
                self.assertEqual((passed, read), (usable, usable), out.getvalue())
                if not usable:
                    self.assertIn(f"FAIL GET {unifi_key.SECRET_PATH}", out.getvalue())
                no_credential(self, out.getvalue())

    def test_run_hands_the_key_to_the_command_in_its_environment_only(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(unifi_key, "fetch", return_value=KEY), \
                mock.patch.object(unifi_key.subprocess, "run",
                                  return_value=subprocess.CompletedProcess([], 7)) as run, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(unifi_key.main(["run", "--", "tool", "--flag"]), 7)
        argv, kwargs = run.call_args
        self.assertEqual(argv[0], ["tool", "--flag"])
        self.assertEqual(kwargs["env"]["UNIFI_API_KEY"], KEY)
        no_credential(self, out.getvalue(), err.getvalue(), json.dumps(argv[0]))

    def test_tls_is_verified_for_the_vault_name_at_a_pinned_ip(self):
        c = unifi_key._PinnedHTTPS(IP)
        self.assertEqual(c._context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(c._context.check_hostname)
        # The ailab root CA alone, not the system store.
        self.assertEqual(len(c._context.get_ca_certs()),
                         unifi_key.OPENBAO_CA.read_text(encoding="utf-8").count("BEGIN CERTIFICATE"))
        c._context = mock.Mock()
        with mock.patch.object(unifi_key.socket, "create_connection", return_value="raw") as dial:
            c.connect()
        dial.assert_called_once_with((IP, 30820), 10)
        c._context.wrap_socket.assert_called_once_with("raw", server_hostname="openbao.lan.chifor.me")

    def test_each_control_plane_ip_is_tried_in_turn(self):
        # The order is the contract (C2, after S3): the live addresses first, cp1's Infra one last.
        expected = ["192.168.2.42", "192.168.2.43", "192.168.0.41", "192.168.2.41"]
        tried = []

        def connect(self):
            tried.append(self._ip)
            if self._ip != "192.168.2.41":
                raise ssl.SSLError("certificate verify failed")

        with mock.patch.object(unifi_key._PinnedHTTPS, "connect", connect):
            self.assertEqual(unifi_key.openbao_ip(), "192.168.2.41")
        self.assertEqual(tried, expected)
        with mock.patch.object(unifi_key._PinnedHTTPS, "connect", side_effect=OSError("unreachable")):
            with self.assertRaises(unifi_key.UnifiKeyError):
                unifi_key.openbao_ip()


def put(fake, passphrase=NEW_PSK, **kwargs):
    """put_guest_wifi() against `fake`: (result or the UnifiKeyError, its output, the kubectl mock)."""
    out = io.StringIO()
    with openbao(fake) as run:
        try:
            result = unifi_key.put_guest_wifi(passphrase, out=out, **kwargs)
        except unifi_key.UnifiKeyError as e:
            result = e
    return result, out.getvalue(), run


def sent(fake):
    return [(m, p) for _, m, p, _, _ in fake.calls]


LOGIN = ("POST", "auth/kubernetes/login")
READ = ("GET", unifi_key.WIFI_PATH)
WRITE = ("POST", unifi_key.WIFI_PATH)


class GuestWifi(unittest.TestCase):
    """put_guest_wifi(): the copy of the guest Wi-Fi passphrase in af/estate/unifi-guest-wifi (owner decision
    2026-12-26). One field changes, every other field is written back as read, the write is a check-and-set on the
    version read, and the result is compared, never shown."""

    def test_the_one_passphrase_field_is_written_and_the_others_kept(self):
        fake = FakeBao()
        result, out, _ = put(fake)
        self.assertEqual(result, "written", out)
        self.assertEqual(sent(fake), [LOGIN, READ, WRITE, READ])
        self.assertEqual(fake.writes, [{"options": {"cas": 3}, "data": dict(WIFI, passphrase=NEW_PSK)}])
        self.assertEqual((fake.wifi, fake.wifi_version), (dict(WIFI, passphrase=NEW_PSK), 4))
        self.assertTrue(all(c[3] == VAULT_TOKEN for c in fake.calls[1:]))
        self.assertIn(f"{unifi_key.WIFI_PATH}: version 3, fields ['network', 'passphrase', 'ssid', 'vlan']", out)
        self.assertIn("written: version 4; field passphrase holds the new passphrase", out)
        self.assertIn("['network', 'ssid', 'vlan'] are unchanged (compared, not shown)", out)
        for value in (WIFI["ssid"], WIFI["network"]):
            self.assertNotIn(value, out)
        no_credential(self, out)

    def test_the_field_is_found_by_name_or_named(self):
        def two(f):
            f.wifi = dict(WIFI, wifi_password=OLD_PSK)

        WRITES, REFUSES = "writes", "refuses"
        for name, change, field, kind, outcome in (
                ("upper case", lambda f: f.wifi.update({"Guest_PSK": f.wifi.pop("passphrase")}), None, WRITES,
                 "Guest_PSK"),
                ("password", lambda f: f.wifi.update({"password": f.wifi.pop("passphrase")}), None, WRITES, "password"),
                ("the usual name", lambda f: None, None, WRITES, "passphrase"),
                ("two candidates", two, None, REFUSES, "2 passphrase-like fields"),
                ("two, one named", two, "wifi_password", WRITES, "wifi_password"),
                ("none", lambda f: f.wifi.pop("passphrase"), None, REFUSES, "0 passphrase-like fields"),
                ("a named field that is absent", lambda f: None, "guest_key", REFUSES,
                 "has no field of the name given with --field"),
                ("a named field that is not passphrase-like", lambda f: None, "ssid", REFUSES,
                 "holds none of ['passphrase', 'password', 'psk']"),
                ("a passphrase-like field named in another case", lambda f: None, "PassPhrase", REFUSES,
                 "has no field of the name given with --field")):
            with self.subTest(name):
                fake = FakeBao()
                change(fake)
                before = dict(fake.wifi)
                result, out, _ = put(fake, field=field)
                if kind == REFUSES:
                    self.assertIsInstance(result, unifi_key.UnifiKeyError, out)
                    self.assertIn(outcome, str(result))
                    self.assertEqual(fake.writes, [])
                    self.assertEqual(fake.wifi, before)
                    no_credential(self, str(result), out)
                else:
                    self.assertEqual(result, "written", out)
                    self.assertEqual(fake.wifi, dict(before, **{outcome: NEW_PSK}))
                    no_credential(self, out)
        # A name given with --field that is not a field is not repeated: it may be a passphrase put there by mistake.
        result, out, _ = put(FakeBao(), field=NEW_PSK)
        self.assertIn("has no field of the name given with --field", str(result))
        no_credential(self, str(result), out)
        fake = FakeBao()
        two(fake)
        result, _, _ = put(fake)
        self.assertIn("--field NAME", str(result))

    def test_a_passphrase_that_is_no_wpa_passphrase_sends_nothing(self):
        for value, why in (("short12", "8 to 63"), ("x" * 64, "8 to 63"), ("", "8 to 63"),
                           ("two\nlines-pass", "more than one line"), ("carriage\rreturn", "more than one line"),
                           ("tab\tinside-it", "printable ASCII"), ("ünicode-passphrase", "printable ASCII"),
                           (None, "not a string"), (12345678, "not a string")):
            with self.subTest(why=why, length=len(value) if isinstance(value, str) else None):
                fake = FakeBao()
                result, out, run = put(fake, passphrase=value)
                self.assertIsInstance(result, unifi_key.UnifiKeyError)
                self.assertIn(why, str(result))
                self.assertIn("nothing was sent", str(result))
                self.assertEqual((fake.calls, run.call_count, out), ([], 0, ""))
        for value in ("x" * 8, "y" * 63, "with spaces ~ and !@#$%^&*()"):
            with self.subTest(length=len(value)):
                result, out, _ = put(FakeBao(), passphrase=value)
                self.assertEqual(result, "written", out)

    def test_the_same_value_is_not_written_again(self):
        fake = FakeBao()
        fake.wifi["passphrase"] = NEW_PSK
        result, out, _ = put(fake)
        self.assertEqual(result, "unchanged")
        self.assertEqual(sent(fake), [LOGIN, READ])
        self.assertIn("already holds this passphrase; nothing written", out)

    def test_a_dry_run_reads_and_names_the_field_and_writes_nothing(self):
        fake = FakeBao()
        result, out, _ = put(fake, passphrase=None, dry_run=True)
        self.assertEqual(result, "dry run")
        self.assertEqual(sent(fake), [LOGIN, READ])
        self.assertIn("dry run: would write field passphrase as a check-and-set on version 3; nothing written", out)
        no_credential(self, out)

    def test_an_unreadable_document_gets_no_write(self):
        """Before the provision Job has run, the login carries home-net-unifi-read alone, which grants nothing on the
        guest document: its read is refused (403), and the error says to wait for the Job. A 404 is a document gone
        after a wipe, which this login cannot create."""
        for status, hint in ((403, "has the provision Job run"), (404, "the owner re-creates it once"),
                             (500, "")):
            with self.subTest(status=status):
                fake = FakeBao()
                fake.wifi_read_status = status
                result, out, _ = put(fake)
                self.assertIn(f"GET {unifi_key.WIFI_PATH} answered {status}", str(result))
                self.assertIn(hint, str(result))
                if not hint:
                    self.assertNotIn("(", str(result).split("answered 500")[1])
                self.assertEqual(sent(fake), [LOGIN, READ])

    def test_a_refused_or_stale_write_is_an_error_that_shows_no_value(self):
        def stale(f):  # another writer got there between the read and the write
            f.wifi_version = 3
            f.wifi_write_answer = (400, {"errors": ["check-and-set parameter did not match the current version"]})

        def refused(f):
            f.wifi_write_answer = (403, {"errors": ["1 error occurred:\n\t* permission denied\n\n"]})

        def echoes_the_value(f):  # OpenBao does not, but an error text never carries a value out
            f.wifi_write_answer = (400, {"errors": [f"cannot store {NEW_PSK} over {OLD_PSK}"]})

        def no_version(f):  # a 200 means OpenBao took the write, so the outcome is unknown, not "nothing changed"
            f.wifi_write_answer = (200, {"data": {}})

        for change, wanted in ((stale, "answered 400: check-and-set"), (refused, "answered 403: 1 error occurred"),
                               (echoes_the_value, "<value>"), (no_version, "whether it wrote is not known")):
            with self.subTest(change.__name__):
                fake = FakeBao()
                change(fake)
                result, out, _ = put(fake)
                self.assertIsInstance(result, unifi_key.UnifiKeyError)
                self.assertIn(wanted, str(result))
                self.assertIn("check-and-set on version 3", str(result))
                self.assertEqual(sent(fake), [LOGIN, READ, WRITE])
                self.assertEqual("nothing was changed" in str(result), change is not no_version)
                no_credential(self, str(result), out)

    def test_a_value_is_taken_out_of_an_error_before_the_text_is_collapsed_or_cut(self):
        """_scrub() collapses whitespace and cuts at 300 characters: a value must go BEFORE that, or a double space
        or a cut through it would leave it, or a prefix of it, in the text."""
        for name, passphrase, errors in (
                ("a double space", "ab  cdefgh-guest", lambda v: [f"cannot store {v}"]),
                ("a run of spaces and a tab-free gap", "x   y   z   w", lambda v: [f"cannot store {v}"]),
                ("a cut through it", "straddling-the-cut-passphrase", lambda v: ["p" * 280 + v]),
                ("the old value at the cut", NEW_PSK, lambda v: ["q" * 285 + OLD_PSK])):
            with self.subTest(name):
                fake = FakeBao()
                fake.wifi_write_answer = (400, {"errors": errors(passphrase)})
                result, out, _ = put(fake, passphrase=passphrase)
                text = str(result)
                self.assertIsInstance(result, unifi_key.UnifiKeyError)
                for value in (passphrase, OLD_PSK):
                    for form in (value, " ".join(value.split()), value[:6]):
                        self.assertNotIn(form, text, form)

    def test_a_value_inside_another_is_taken_out_whole(self):
        """Values leave an error text longest first. A new passphrase inside the old one, taken out first, would
        turn the old one into `<value>` plus its rest, which then matches nothing and stays (reviewer-claude)."""
        text = unifi_key._errors({"errors": ["old guestpass2026tail new guestpass"]},
                                 hide=("guestpass", "guestpass2026tail"))
        self.assertNotIn("2026tail", text)
        self.assertNotIn("guestpass", text)
        old = NEW_PSK + "2026tail"
        fake = FakeBao()
        fake.wifi = dict(WIFI, passphrase=old)
        fake.wifi_write_answer = (400, {"errors": [f"cannot store {NEW_PSK} over {old}"]})
        result, out, _ = put(fake)
        self.assertIsInstance(result, unifi_key.UnifiKeyError)
        self.assertNotIn("2026tail", str(result))
        no_credential(self, str(result), out)

    def test_a_failed_read_back_after_the_write_says_the_write_landed(self):
        """By the read-back the write is confirmed (200 with version + 1). A read that then fails must say that the
        new value is stored and only its comparison failed, without the hints meant for a read before any write."""
        for status in (403, 404, 500):
            with self.subTest(status=status):
                fake = FakeBao()
                fake.readback_status = status
                result, out, _ = put(fake)
                self.assertIsInstance(result, unifi_key.UnifiKeyError)
                self.assertIn("the write landed as version 4", str(result))
                self.assertIn("only the read-back failed", str(result))
                self.assertNotIn("provision Job", str(result))
                self.assertNotIn("re-creates", str(result))
                self.assertEqual(sent(fake), [LOGIN, READ, WRITE, READ])
                self.assertEqual(fake.wifi_version, 4)
                no_credential(self, str(result), out)

    def test_a_deleted_or_destroyed_version_is_told_apart_from_a_gone_document(self):
        """KV v2 answers 404 for a document that is not there, and also for one whose current version is
        soft-deleted or destroyed, with that version's metadata. A deleted version is undeleted by the owner, not
        re-created; a destroyed one is written again by the owner (reviewer-codex)."""
        meta = {"version": 3, "created_time": "2026-12-25T13:00:00Z", "custom_metadata": None}
        gone_at = dict(meta, deletion_time="2026-12-26T21:00:00Z", destroyed=False)
        deleted = {"errors": [], "data": {"data": None, "metadata": gone_at}}
        destroyed = {"errors": [], "data": {"data": None, "metadata": dict(meta, deletion_time="", destroyed=True)}}
        for name, answer, wanted, unwanted in (
                ("deleted", deleted, "version 3 is deleted, not gone", "re-creates"),
                ("destroyed", destroyed, "version 3 is destroyed", "undelete"),
                ("gone", {"errors": []}, "the owner re-creates it once", "undelete")):
            with self.subTest(name):
                fake = FakeBao()
                fake.wifi_read_status, fake.wifi_read_error = 404, answer
                result, out, _ = put(fake)
                self.assertIn(wanted, str(result))
                self.assertNotIn(unwanted, str(result))
                self.assertEqual(sent(fake), [LOGIN, READ])
                fake, out = FakeBao(), io.StringIO()
                fake.wifi_read_status, fake.wifi_read_error = 404, answer
                with openbao(fake):
                    self.assertEqual(unifi_key.check(out), 0, out.getvalue())
                self.assertIn(f"ok   GET {unifi_key.WIFI_PATH}: 404, ", out.getvalue())
                self.assertIn(wanted, out.getvalue())
                self.assertNotIn(unwanted, out.getvalue())
        # The deleted case names the owner's command, with the version from the answer.
        fake = FakeBao()
        fake.wifi_read_status, fake.wifi_read_error = 404, deleted
        result, _, _ = put(fake)
        self.assertIn("bao kv undelete -mount=af -versions=3 estate/unifi-guest-wifi", str(result))

    def test_a_prompt_that_would_echo_is_refused_before_any_input(self):
        """getpass falls back to an echoing read, with a GetPassWarning, when it cannot turn echo off. That warning
        must stop the command before anything is read or any vault call is made (reviewer-codex)."""
        def echoing(prompt):
            warnings.warn("Can not control echo on the terminal.", getpass.GetPassWarning)
            return NEW_PSK

        fake, err = FakeBao(), io.StringIO()
        with openbao(fake), mock.patch.object(unifi_key, "_is_terminal", return_value=True), \
                mock.patch.object(unifi_key.getpass, "getpass", side_effect=echoing), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(unifi_key.main(["put-guest-wifi"]), 1)
        self.assertIn("cannot turn echo off", err.getvalue())
        self.assertEqual(fake.calls, [])
        no_credential(self, err.getvalue())

    def test_a_read_back_that_differs_is_an_error(self):
        for name, readback in (("another field changed", dict(WIFI, passphrase=NEW_PSK, vlan="61")),
                               ("the old passphrase", dict(WIFI)),
                               ("a field gone", {"passphrase": NEW_PSK})):
            with self.subTest(name):
                fake = FakeBao()
                fake.readback = readback
                result, out, _ = put(fake)
                self.assertIsInstance(result, unifi_key.UnifiKeyError)
                self.assertIn("does not read back as written", str(result))
                self.assertIn(f"matches: {readback.get('passphrase') == NEW_PSK}", str(result))
                no_credential(self, str(result), out)
        # The right fields at the wrong version: another write landed too, so this one is not proven.
        for version in (5, 3):
            with self.subTest(read_back_version=version):
                fake = FakeBao()
                fake.readback_version = version
                result, out, _ = put(fake)
                self.assertIsInstance(result, unifi_key.UnifiKeyError)
                self.assertIn(f"version {version} (wanted 4)", str(result))

    def test_the_command_reads_the_passphrase_from_stdin_or_a_silent_prompt_never_argv(self):
        class Tty(io.StringIO):
            def isatty(self):
                return True

        for name, stdin, prompt, argv, wanted in (
                ("a line", io.StringIO(NEW_PSK + "\n"), None, [], (NEW_PSK, None, False)),
                ("a CRLF line", io.StringIO(NEW_PSK + "\r\n"), None, [], (NEW_PSK, None, False)),
                ("no line end", io.StringIO(NEW_PSK), None, [], (NEW_PSK, None, False)),
                ("a terminal", Tty("never read"), NEW_PSK, [], (NEW_PSK, None, False)),
                ("a named field", io.StringIO(NEW_PSK + "\n"), None, ["--field", "psk"], (NEW_PSK, "psk", False)),
                ("a dry run", Tty("never read"), None, ["--dry-run"], (None, None, True))):
            with self.subTest(name):
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(unifi_key.sys, "stdin", stdin), \
                        mock.patch.object(unifi_key, "_is_terminal", side_effect=lambda s: s.isatty()), \
                        mock.patch.object(unifi_key.getpass, "getpass", return_value=prompt) as ask, \
                        mock.patch.object(unifi_key, "put_guest_wifi", return_value="written") as write, \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self.assertEqual(unifi_key.main(["put-guest-wifi", *argv]), 0)
                (passphrase,), kwargs = write.call_args
                self.assertEqual((passphrase, kwargs["field"], kwargs["dry_run"]), wanted)
                self.assertEqual(ask.call_count, 1 if prompt else 0)
                no_credential(self, out.getvalue(), err.getvalue())

        fake, err = FakeBao(), io.StringIO()
        with openbao(fake), mock.patch.object(unifi_key.sys, "stdin", io.StringIO(NEW_PSK + "\nsecond line\n")), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(unifi_key.main(["put-guest-wifi"]), 1)
        self.assertIn("more than one line", err.getvalue())
        self.assertEqual(fake.calls, [])
        no_credential(self, err.getvalue())
        # A value put on the command line by mistake is refused and never repeated, wherever it is.
        for argv in (["put-guest-wifi", NEW_PSK], ["put-guest-wifi", "--passphrase", NEW_PSK],
                     ["put-guest-wifi", f"--dry-run={NEW_PSK}"], [NEW_PSK, "put-guest-wifi"],
                     ["put-guest-wifi", "--field"], ["put-guest-wifi", "--dry-run", NEW_PSK]):
            with self.subTest(argv=len(argv)):
                err, fake = io.StringIO(), FakeBao()
                with self.assertRaises(SystemExit) as e, openbao(fake), contextlib.redirect_stderr(err), \
                        contextlib.redirect_stdout(io.StringIO()):
                    unifi_key.main(argv)
                self.assertEqual(e.exception.code, 2)
                self.assertIn("they are not repeated here", err.getvalue())
                self.assertEqual(fake.calls, [])
                no_credential(self, err.getvalue())
        # The other commands keep argparse's usual errors.
        err = io.StringIO()
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(err):
            unifi_key.main(["check", "extra"])
        self.assertIn("unrecognized arguments: extra", err.getvalue())

    def test_a_prompt_only_on_a_real_terminal(self):
        """Windows reports isatty() for any character device, the NUL device included: getpass would then wait on the
        console for ever. A stream that says it is a terminal but has no console behind it is read, not prompted."""
        class Tty(io.StringIO):
            def isatty(self):
                return True

        self.assertFalse(unifi_key._is_terminal(io.StringIO("x")))
        with mock.patch.object(unifi_key.os, "name", "posix"):
            self.assertTrue(unifi_key._is_terminal(Tty("x")))
        with mock.patch.object(unifi_key.os, "name", "nt"):
            self.assertFalse(unifi_key._is_terminal(Tty("x")))  # no file descriptor, so no console
        with mock.patch.object(unifi_key, "_is_terminal", return_value=False), \
                mock.patch.object(unifi_key.getpass, "getpass", side_effect=AssertionError("no prompt wanted")):
            self.assertEqual(unifi_key.read_passphrase(Tty("")), "")


class Gateway(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("UNIFI_API_KEY", None)

    def test_the_environment_wins(self):
        os.environ["UNIFI_API_KEY"] = "from-env"
        with mock.patch.object(gateway.unifi_key, "fetch", side_effect=AssertionError("no login wanted")):
            self.assertEqual(gateway.api_key(), "from-env")

    def test_the_scoped_login_is_next_and_nothing_else_runs(self):
        with mock.patch.object(gateway.unifi_key, "fetch", return_value=KEY), \
                mock.patch.object(gateway.subprocess, "run", side_effect=AssertionError("no command wanted")):
            self.assertEqual(gateway.api_key(), KEY)

    def test_the_seeds_are_the_offline_fallback(self):
        seeds = yaml.safe_dump({"stringData": {"unifi.json": json.dumps({"api_token": KEY})}}).encode()
        err = io.StringIO()
        with mock.patch.object(gateway.unifi_key, "fetch",
                               side_effect=unifi_key.UnifiKeyError("login as role home-net-unifi answered 403")), \
                mock.patch.object(gateway.subprocess, "run",
                                  return_value=subprocess.CompletedProcess([], 0, seeds, b"")) as run, \
                contextlib.redirect_stderr(err):
            self.assertEqual(gateway.api_key(), KEY)
        self.assertEqual(run.call_args[0][0][:2], ["sops", "-d"])
        self.assertIn("answered 403", err.getvalue())
        no_credential(self, err.getvalue())

    def test_no_breakglass_token_and_no_exec(self):
        for path in (ROOT / "scripts/edge/gateway.py", ROOT / "scripts/edge/unifi_key.py"):
            self.assertNotIn(BREAKGLASS, path.read_text(encoding="utf-8"), path.name)
        source = inspect.getsource(gateway.api_key)
        self.assertNotIn('"exec"', source)
        self.assertIn("unifi_key.fetch()", source)

    def test_the_runbook_says_what_the_check_does(self):
        text = RUNBOOK.read_text(encoding="utf-8")
        section = text.split("## The UniFi key from the workstation (scoped login)")[1].split("\n## ")[0]
        for part in ("nothing more is sent", "not empty", "the SOPS estate seeds", "batch tokens cannot create more "
                     "tokens", f"`cas={NO_VERSION}`", "not revoked", "valid until its TTL ends",
                     "`af/estate/unifi-guest-wifi` readable", "its update is not tried"):
            self.assertIn(part, section)
        self.assertNotIn("sys/capabilities-self", section)

    def test_the_runbook_says_what_put_guest_wifi_does_and_names_the_fields(self):
        text = RUNBOOK.read_text(encoding="utf-8")
        section = text.split("## The UniFi key from the workstation (scoped login)")[1].split("\n## ")[0]
        for part in ("put-guest-wifi --dry-run", "**check-and-set on the version it read**", "`--field NAME`",
                     "never from argv", "`home-net-unifi-guest-wifi`", "cannot create it", "`check` fails until then",
                     "only among passphrase-like fields", "soft-deleted", "bao kv undelete"):
            self.assertIn(part, section)
        # The layout table names the entry and its fields, names only, and says it is a copy that is not seeded.
        row = re.search(r"(?m)^\| `af/estate/unifi-guest-wifi` \| `ssid`, `network`, `vlan`, `passphrase` \|.*$", text)
        self.assertIsNotNone(row)
        self.assertIn("NOT seeded", row.group(0))
        self.assertIn("the UniFi controller itself", row.group(0))
        docs = yaml.safe_load_all((OPENBAO / "estate-provision-job.yaml").read_text(encoding="utf-8"))
        estate = next(d for d in docs if d and d.get("kind") == "ConfigMap")["data"]["provision.sh"]
        self.assertNotIn("unifi-guest-wifi", estate)
        self.assertEqual(unifi_key.PASSPHRASE_NAMES, ("passphrase", "password", "psk"))

    def test_the_recovery_runbook_names_the_job_by_its_file(self):
        text = (ROOT / "docs/runbooks/openbao-recovery.md").read_text(encoding="utf-8")
        self.assertNotRegex(text, r"`openbao-home-net-unifi-provision` Job")
        self.assertIn("home-net-unifi-provision-job.yaml", text)

    def test_the_runbook_shows_the_same_login(self):
        text = RUNBOOK.read_text(encoding="utf-8")
        section = text.split("## The UniFi key from the workstation (scoped login)")[1].split("\n## ")[0]
        for part in ("-n openbao-clients create token home-net-unifi", "--duration=10m",
                     "--audience=openbao-home-net-unifi", "auth/kubernetes/login role=home-net-unifi jwt=-",
                     "python scripts/edge/unifi_key.py check", "home-net-unifi-read", "**10 minutes**",
                     "**15 minutes**"):
            self.assertIn(part, section)
        self.assertNotIn(BREAKGLASS, section)


SEEDS = yaml.safe_dump({"stringData": {"unifi.json": json.dumps({"api_token": KEY})}}).encode()


def kubectl_and_sops(argv, **kwargs):
    if argv[:2] == ["sops", "-d"]:
        return subprocess.CompletedProcess(argv, 0, SEEDS, b"")
    return kubectl(argv, **kwargs)


class Transport(unittest.TestCase):
    """Every failure on the way to OpenBao, the CA file and the HTTP exchange included, is an UnifiKeyError, so
    gateway.api_key() goes on to the SOPS estate seeds; and TLS is not relaxed to get there."""

    def setUp(self):
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("UNIFI_API_KEY", None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)

    def ca(self, text):
        """OPENBAO_CA pointed at a file holding `text`, or at no file for None."""
        path = self.tmp / ("absent.crt" if text is None else f"ca-{len(list(self.tmp.iterdir()))}.crt")
        if text is not None:
            path.write_text(text, encoding="utf-8")
        return mock.patch.object(unifi_key, "OPENBAO_CA", path)

    BAD_CAS = (("missing", None), ("empty", ""), ("not PEM", "not a certificate\n"),
               ("a broken PEM", "-----BEGIN CERTIFICATE-----\nbm90IGEgY2VydGlmaWNhdGU=\n-----END CERTIFICATE-----\n"))

    def falls_back(self, *patches):
        """gateway.api_key() under `patches`: the seeds' key, after a note naming the scoped login. The note."""
        err = io.StringIO()
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            run = stack.enter_context(mock.patch.object(gateway.subprocess, "run", side_effect=kubectl_and_sops))
            stack.enter_context(contextlib.redirect_stderr(err))
            self.assertEqual(gateway.api_key(), KEY)
        self.assertEqual(run.call_args[0][0][:2], ["sops", "-d"])
        self.assertIn("the scoped OpenBao login gave no UniFi key", err.getvalue())
        no_credential(self, err.getvalue())
        return err.getvalue()

    def no_dial(self):
        return mock.patch.object(unifi_key.socket, "create_connection",
                                 side_effect=AssertionError("a connection without the pinned CA"))

    def test_a_bad_ca_reaches_the_offline_fallback_without_a_connection(self):
        for name, text in self.BAD_CAS:
            with self.subTest(name):
                note = self.falls_back(self.ca(text), self.no_dial())
                self.assertIn("CA", note)

    def test_a_bad_ca_after_the_handshake_is_an_unifi_key_error_too(self):
        """request() builds its own connection: the CA going between openbao_ip() and the call is handled there."""
        for name, text in self.BAD_CAS:
            with self.subTest(name):
                with self.ca(text), self.no_dial(), \
                        mock.patch.object(unifi_key.subprocess, "run", side_effect=kubectl), \
                        mock.patch.object(unifi_key, "openbao_ip", return_value=IP):
                    with self.assertRaises(unifi_key.UnifiKeyError):
                        unifi_key.fetch()
                    self.falls_back()

    def test_the_check_reports_a_bad_ca_and_fails(self):
        for name, text in self.BAD_CAS:
            with self.subTest(name):
                out = io.StringIO()
                with self.ca(text), self.no_dial():
                    self.assertEqual(unifi_key.check(out), 1)
                self.assertIn("FAIL", out.getvalue())
                self.assertIn("check FAILED", out.getvalue())

    def test_an_http_protocol_failure_reaches_the_offline_fallback(self):
        partial = json.dumps({"auth": {"client_token": VAULT_TOKEN}}).encode()[:-3]

        def response(read_error):
            r = mock.Mock(status=200)
            r.read.side_effect = read_error
            return r

        for name, sent, answer in (
                ("an incomplete body", None, response(http.client.IncompleteRead(partial, 3))),
                ("a garbled status line", None, http.client.BadStatusLine("HTTP/9 ???")),
                ("a header line too long", None, http.client.LineTooLong("header line")),
                ("an unknown protocol", None, http.client.UnknownProtocol("HTTP/2.5")),
                ("a closed connection", None, http.client.RemoteDisconnected("closed")),
                ("a reset on send", ConnectionResetError(104, "reset"), None)):
            with self.subTest(name):
                getresponse = mock.Mock(side_effect=[answer]) if isinstance(answer, BaseException) else \
                    mock.Mock(return_value=answer)
                exchange = (mock.patch.object(unifi_key._PinnedHTTPS, "connect", lambda c: None),
                            mock.patch.object(unifi_key._PinnedHTTPS, "request", side_effect=sent),
                            mock.patch.object(unifi_key._PinnedHTTPS, "getresponse", getresponse))
                with contextlib.ExitStack() as stack:
                    for p in exchange + (mock.patch.object(unifi_key.subprocess, "run", side_effect=kubectl),):
                        stack.enter_context(p)
                    with self.assertRaises(unifi_key.UnifiKeyError) as e:
                        unifi_key.fetch()
                no_credential(self, str(e.exception))
                self.assertIn("auth/kubernetes/login", str(e.exception))
                self.assertNotIn(partial.decode(), str(e.exception))
                getresponse.side_effect, getresponse.return_value = \
                    ([answer] if isinstance(answer, BaseException) else None), answer
                self.falls_back(*exchange)

    def test_tls_verification_is_not_relaxed(self):
        source = pathlib.Path(unifi_key.__file__).read_text(encoding="utf-8")
        self.assertNotRegex(source, r"CERT_NONE|_create_unverified_context|check_hostname\s*=\s*False|verify_mode")
        self.assertEqual(source.count("ssl.create_default_context(cafile=str(OPENBAO_CA))"), 1)


if __name__ == "__main__":
    unittest.main()
