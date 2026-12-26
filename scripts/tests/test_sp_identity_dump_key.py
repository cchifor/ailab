"""The OpenBao side of hosted SpecPulse's encrypted identity dumps (openbao/sp-identity-dump-provision-job.yaml): one
transit key, a role that may only encrypt with it and one that may only decrypt. What the script does against a real
OpenBao is in test-sp-identity-dump-provision.sh. The two CronJobs that log in are in specpulse-hosted/identity-dump,
whose test pins the same names.

Also the recovery runbook's list of everything that reads OpenBao's breakglass token, of which this Job is one."""
import copy
import pathlib
import re
import subprocess
import unittest

import yaml

OPENBAO = pathlib.Path(__file__).resolve().parents[2] / "kubernetes/apps/infrastructure/security/openbao"
FILE = "sp-identity-dump-provision-job.yaml"
REPO = OPENBAO.parents[4]
TOKEN = "openbao-breakglass-token"


def reads(node, key=None):
    """True if this part of a manifest hands out the Secret's value. By the shape of the reference, not by the kind of
    the object or the name of its file, so a Deployment, a HelmRelease's values or a custom resource count too."""
    if isinstance(node, list):
        return any(reads(v, key) for v in node)
    if isinstance(node, str):  # fetched by a command: `kubectl get secret ...`
        return key in ("command", "args", "value") and TOKEN in node
    if not isinstance(node, dict):
        return False
    if key in ("secretKeyRef", "secretRef", "secret"):  # env, envFrom, a projected source
        if node.get("name") == TOKEN:
            return True
    if node.get("secretName") == TOKEN:  # a volume
        return True
    if node.get("kind") == "Secret" and node.get("name") == TOKEN:  # e.g. a HelmRelease's valuesFrom
        return True
    if TOKEN in (node.get("resourceNames") or []) and set(node.get("verbs") or []) & {"get", "list", "watch", "*"}:
        return True  # RBAC: read through the API
    return any(reads(v, k) for k, v in node.items())


def objects(text):
    for doc in yaml.safe_load_all(text):
        if isinstance(doc, dict):
            yield from doc["items"] if doc.get("kind") == "List" else [doc]


def consumers(root):
    """{name: file name} of every object under `root` that reads the token."""
    found = {}
    for path in sorted(p for p in root.rglob("*") if p.suffix in (".yaml", ".yml", ".json") and p.is_file()):
        text = path.read_text(encoding="utf-8")
        if TOKEN in text:  # a file that names it and does not parse is an error, not a pass
            found.update({d["metadata"]["name"]: path.name for d in objects(text) if "metadata" in d and reads(d)})
    return found


def listed(runbook):
    """{name: its entry} of the runbook's list."""
    part = runbook.split("### Privileged consumers to account for before a wipe")[1].split("\n## ")[0]
    return {m[1]: m[0] for m in re.finditer(r"^- \*\*`([a-z0-9-]+)`\*\*.*?(?=^- |^$)", part, re.M | re.S)}


class IdentityDumpKey(unittest.TestCase):
    def setUp(self):
        self.cm, self.job = yaml.safe_load_all((OPENBAO / FILE).read_text(encoding="utf-8"))
        self.script = self.cm["data"]["provision.sh"]

    def test_the_job_is_listed_and_runs_this_script(self):
        listed = yaml.safe_load((OPENBAO / "kustomization.yaml").read_text(encoding="utf-8"))["resources"]
        self.assertIn(FILE, listed)
        volumes = self.job["spec"]["template"]["spec"]["volumes"]
        self.assertEqual([v["configMap"]["name"] for v in volumes if "configMap" in v], [self.cm["metadata"]["name"]])

    def test_one_role_encrypts_only_and_the_other_decrypts_only(self):
        policies = re.findall(r"bao policy write (\S+) - <<'EOF'\n(.*?)\nEOF", self.script, re.S)
        self.assertEqual(policies, [
            ("sp-identity-dump-encrypt", 'path "transit/encrypt/sp-identity-dump" { capabilities = ["update"] }'),
            ("sp-identity-dump-decrypt", 'path "transit/decrypt/sp-identity-dump" { capabilities = ["update"] }')])
        self.assertIn("encrypt) sa=sp-identity-pg-dump ;; decrypt) sa=sp-identity-pg-open ;;", self.script)
        self.assertIn("bound_service_account_namespaces=specpulse-hosted ", self.script)
        self.assertIn('token_policies="$name" ', self.script)

    def test_the_key_is_created_and_never_changed_or_exported(self):
        self.assertIn("key=sp-identity-dump\n", self.script)
        self.assertEqual(re.findall(r'bao (\S+)(?: -\S+)* "?(transit/\S*?)"? ', self.script),
                         [("write", "transit/keys/$key"), ("read", "transit/keys/$key")])
        self.assertNotRegex(self.script, r"transit/(export|backup)|/rotate|/config|\bbao (kv|delete)\b")

    def test_the_version_floor_is_pinned_and_the_latest_version_is_not(self):
        wants = re.search(r'kj="\$\(.*?for want in (.*?); do', self.script, re.S).group(1)
        self.assertIn('"min_decryption_version":1', wants)
        self.assertIn('"min_available_version":0', wants)
        self.assertNotIn("latest_version", wants)

    def test_a_number_that_only_starts_alike_does_not_pass(self):
        function = re.search(r"^has\(\) \{.*?^\}", self.script, re.S | re.M).group(0)

        def has(document, want):
            return subprocess.run(["sh", "-c", function + '\nhas "$1" "$2"', "sh", document, want]).returncode == 0

        for field, right, wrong in (("min_decryption_version", "1", ("0", "2", "10", "11")),
                                    ("min_available_version", "0", ("1", "2", "10")),
                                    ("token_ttl", "1800", ("18000", "180"))):
            for document in ('{"%s":%s,"x":1}', '{"x":1,"%s":%s}'):
                self.assertTrue(has(document % (field, right), f'"{field}":{right}'))
                for value in wrong:
                    self.assertFalse(has(document % (field, value), f'"{field}":{right}'), value)
        # Every field is compared by it, none as a part of the text.
        self.assertEqual(self.script.count('has "$'), 2)
        self.assertNotIn('grep -qF "$want"', self.script)


class BreakglassConsumers(unittest.TestCase):
    """docs/runbooks/openbao-recovery.md names every workload that reads the breakglass token, and no other: a rotation
    or a wipe has to account for each."""

    def test_the_runbook_lists_exactly_the_workloads_that_read_the_token(self):
        found = consumers(REPO / "kubernetes")
        entries = listed((REPO / "docs/runbooks/openbao-recovery.md").read_text(encoding="utf-8"))
        self.assertEqual(sorted(set(found) - set(entries)), [], "read the token, and the runbook does not list them")
        self.assertEqual(sorted(set(entries) - set(found)), [], "in the runbook, and do not read the token")
        for name, file in found.items():
            self.assertIn(file, entries[name], f"{name}: the entry names another file")
        self.assertIn("**suspended**", " ".join(entries["openbao-snapshot-drill"].split()))

    def test_every_way_to_read_the_token_counts(self):
        for spec in ({"env": [{"name": "T", "valueFrom": {"secretKeyRef": {"name": TOKEN, "key": "root_token"}}}]},
                     {"envFrom": [{"secretRef": {"name": TOKEN}}]},
                     {"volumes": [{"name": "t", "secret": {"secretName": TOKEN}}]},
                     {"volumes": [{"name": "t", "projected": {"sources": [{"secret": {"name": TOKEN}}]}}]},
                     {"args": [f"kubectl -n openbao get secret {TOKEN} -o json"]},
                     {"valuesFrom": [{"kind": "Secret", "name": TOKEN}]},
                     {"rules": [{"resources": ["secrets"], "resourceNames": [TOKEN], "verbs": ["get"]}]}):
            self.assertTrue(reads({"kind": "Any", "spec": {"template": {"spec": spec}}}), spec)
            other = yaml.safe_load(yaml.safe_dump(spec).replace(TOKEN, "openbao-keys"))
            self.assertFalse(reads({"kind": "Any", "spec": {"template": {"spec": other}}}), other)

    def test_the_job_that_labels_the_secret_is_no_consumer(self):
        """backup-exclusion.yaml names the Secret and reads no value: no pod gets it, its Role may only `patch`, and its
        script asks for the metadata alone. With `get` it would count."""
        text = (OPENBAO / "backup-exclusion.yaml").read_text(encoding="utf-8")
        self.assertIn(TOKEN, text)
        docs = list(objects(text))
        self.assertEqual([d["metadata"]["name"] for d in docs if reads(d)], [])
        role = copy.deepcopy(next(d for d in docs if d["kind"] == "Role"))
        role["rules"][0]["verbs"].append("get")
        self.assertTrue(reads(role))


if __name__ == "__main__":
    unittest.main()
