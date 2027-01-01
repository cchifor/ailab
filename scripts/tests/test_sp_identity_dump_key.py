"""The OpenBao side of hosted SpecPulse's encrypted identity dumps (openbao/sp-identity-dump-provision-job.yaml): one
transit key, a role that may only encrypt with it and one that may only decrypt. What the script does against a real
OpenBao is in test-sp-identity-dump-provision.sh. The two CronJobs that log in are in specpulse-hosted/identity-dump,
whose test pins the same names.

Also the recovery runbook's list of everything that reads OpenBao's breakglass token, of which this Job is one."""
import copy
import json
import pathlib
import re
import subprocess
import tempfile
import unittest

import yaml

OPENBAO = pathlib.Path(__file__).resolve().parents[2] / "kubernetes/apps/infrastructure/security/openbao"
FILE = "sp-identity-dump-provision-job.yaml"
REPO = OPENBAO.parents[4]
TOKEN = "openbao-breakglass-token"
# Files that name the token and read no value of it. Anything else that names it must be a reader that `reads` knows.
NO_READERS = {
    "apps/infrastructure/security/openbao/backup-exclusion.yaml": "labels the Secret: `patch` only, metadata only",
    "apps/infrastructure/monitoring/openbao-backup-exclusion-rules.yaml": "an alert on the Secret's label",
    "apps/infrastructure/monitoring/openbao-backup-exclusion-rules.test.yaml": "that alert's test",
    "apps/infrastructure/monitoring/openbao-retired-credentials-rules.test.yaml": "a series in an alert's test",
    "apps/relay-agent-guards/estate.yaml": "an admission rule that looks for the name in what others write",
}


def reads(node, key=None):
    """True if this part of a manifest hands out the Secret's value. By the shape of the reference, not by the kind of
    the object or the name of its file, so a Deployment, a HelmRelease's values or a custom resource count too."""
    if isinstance(node, list):
        return any(reads(v, key) for v in node)
    if isinstance(node, str):
        if key in ("command", "args", "value"):
            return TOKEN in node
        if "secret" in (key or "").lower() and node == TOKEN:  # a volume's secretName, a chart's existingSecret
            return True
        # A script, e.g. in a ConfigMap. The reader is then the ConfigMap itself, whoever mounts it.
        return re.search(rf"\bget\s+secrets?[\s/][^\n|;]*{TOKEN}", node.replace("\\\n", " ")) is not None
    if not isinstance(node, dict):
        return False
    if key in ("secretKeyRef", "secretRef", "secret"):  # env, envFrom, a projected source
        if node.get("name") == TOKEN:
            return True
    if key in ("remoteRef", "extract") and node.get("key") == TOKEN:  # an ExternalSecret that copies it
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
    """{(kind, namespace, name): paths under `root`} of every object that reads the token. Never by name alone: a Job
    and a CronJob, or two namespaces, may share one, and the second would then hide the first."""
    found = {}
    for path in sorted(p for p in root.rglob("*") if p.suffix in (".yaml", ".yml", ".json") and p.is_file()):
        text = path.read_text(encoding="utf-8")
        if TOKEN in text:  # a file that names it and does not parse is an error, not a pass
            for d in objects(text):
                if "metadata" in d and reads(d):
                    meta = d["metadata"]
                    found.setdefault((d["kind"], meta.get("namespace") or "", meta["name"]), []).append(
                        str(path.relative_to(root)))
    return found


def unexplained(root):
    """Every object, or file, under `root` that names the token and is neither a known reader nor in NO_READERS. The
    backstop for `reads`: a new way of reading the token fails here instead of passing unseen."""
    bad = []
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        text, file = path.read_text(encoding="utf-8", errors="replace"), str(path.relative_to(root))
        if TOKEN not in text or file in NO_READERS:
            continue
        docs = list(objects(text)) if path.suffix in (".yaml", ".yml", ".json") else []
        named = [d for d in docs if TOKEN in json.dumps(d, default=str)]
        bad += [f"{file}: {d.get('kind')} {(d.get('metadata') or {}).get('name')}" for d in named if not reads(d)]
        if not named:
            bad.append(f"{file}: outside any object")
    return bad


def listed(runbook):
    """[(label, entry)] of the runbook's list. A label is an entry's bold start: `name`, or `name (Kind, namespace)`."""
    part = runbook.split("### Privileged consumers to account for before a wipe")[1].split("\n## ")[0]
    return [(m[1] + (m[2] or ""), m[0]) for m in
            re.finditer(r"^- \*\*`([a-z0-9.-]+)`( \([A-Za-z]+, [a-z0-9-]+\))?\*\*.*?(?=^- |^$)", part, re.M | re.S)]


def mismatches(found, entries):
    """What is wrong between the readers and the runbook, as sentences; [] if nothing. The runbook goes by name, because
    a person looks for a name. A name that two readers share would let one entry pass for both, so each of them then
    needs an entry of its own: **`name` (CronJob, openbao)**."""
    names = [name for _, _, name in found]
    want = {(f"{n} ({k}, {ns})" if names.count(n) > 1 else n): paths for (k, ns, n), paths in found.items()}
    labels = [label for label, _ in entries]
    bad = [f"{w}: reads the token, and the runbook does not list it" for w in want if w not in labels]
    bad += [f"{label}: in the runbook, and reads no token" for label in labels if label not in want]
    bad += [f"{label}: listed twice" for label in set(labels) if labels.count(label) > 1]
    bad += [f"{w}: made by two files: {paths}" for w, paths in want.items() if len(paths) > 1]
    bad += [f"{label}: the entry does not name {path}" for label, entry in entries for path in want.get(label, [])
            if pathlib.PurePath(path).name not in entry]
    return sorted(bad)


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
        self.assertGreater(len(found), 1)
        self.assertEqual(mismatches(found, entries), [])
        self.assertIn("**suspended**", dict(entries)["openbao-snapshot-drill"])

    def test_nothing_else_names_the_token_without_a_reason(self):
        self.assertEqual(unexplained(REPO / "kubernetes"), [])
        for file in NO_READERS:  # a reason that is no longer needed goes
            self.assertIn(TOKEN, (REPO / "kubernetes" / file).read_text(encoding="utf-8"), file)
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            known = {"kind": "Job", "metadata": {"name": "a"}, "spec": {"envFrom": [{"secretRef": {"name": TOKEN}}]}}
            odd = {"kind": "Widget", "metadata": {"name": "b"}, "spec": {"credentials": TOKEN}}
            (root / "both.yaml").write_text(yaml.safe_dump_all([known, odd]), encoding="utf-8")
            (root / "run.sh").write_text(f"curl .../secrets/{TOKEN}\n", encoding="utf-8")
            self.assertEqual(unexplained(root), ["both.yaml: Widget b", "run.sh: outside any object"])

    def test_two_readers_that_share_a_name_do_not_hide_each_other(self):
        def reader(kind, namespace):
            how = ({"rules": [{"resources": ["secrets"], "resourceNames": [TOKEN], "verbs": ["get"]}]} if kind == "Role"
                   else {"spec": {"envFrom": [{"secretRef": {"name": TOKEN}}]}})
            return {"kind": kind, "metadata": {"name": "same", "namespace": namespace}, **how}

        def runbook(*labels):
            return ("### Privileged consumers to account for before a wipe\n\n"
                    + "".join(f"- **{label}** (`one.yaml`, `two.yaml`)\n" for label in labels) + "\n## next\n")

        for first, second in ((("Job", "openbao"), ("CronJob", "openbao")), (("Job", "openbao"), ("Job", "other")),
                              (("Job", "openbao"), ("Role", "openbao"))):
            with self.subTest(first=first, second=second), tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp)
                for file, key in (("one.yaml", first), ("two.yaml", second)):
                    (root / file).write_text(yaml.safe_dump(reader(*key)), encoding="utf-8")
                found = consumers(root)
                self.assertEqual(found, {(*first, "same"): ["one.yaml"], (*second, "same"): ["two.yaml"]})
                one, two = (f"`same` ({kind}, {namespace})" for kind, namespace in (first, second))
                self.assertEqual(mismatches(found, listed(runbook(one, two))), [])
                self.assertEqual(len(mismatches(found, listed(runbook("`same`")))), 3)
                swapped = runbook(one, two).replace("(`one.yaml`, `two.yaml`)", "(`one.yaml`)")
                self.assertEqual(mismatches(found, listed(swapped)),
                                 [f"{two.replace('`', '')}: the entry does not name two.yaml"])
                self.assertEqual(mismatches(found, listed(runbook(one))),
                                 [f"{two.replace('`', '')}: reads the token, and the runbook does not list it"])

    def test_every_way_to_read_the_token_counts(self):
        for spec in ({"env": [{"name": "T", "valueFrom": {"secretKeyRef": {"name": TOKEN, "key": "root_token"}}}]},
                     {"envFrom": [{"secretRef": {"name": TOKEN}}]},
                     {"volumes": [{"name": "t", "secret": {"secretName": TOKEN}}]},
                     {"volumes": [{"name": "t", "projected": {"sources": [{"secret": {"name": TOKEN}}]}}]},
                     {"args": [f"kubectl -n openbao get secret {TOKEN} -o json"]},
                     {"valuesFrom": [{"kind": "Secret", "name": TOKEN}]},
                     {"values": {"auth": {"existingSecret": TOKEN}}},
                     {"data": [{"secretKey": "t", "remoteRef": {"key": TOKEN, "property": "root_token"}}]},
                     {"dataFrom": [{"extract": {"key": TOKEN}}]},
                     {"data": {"run.sh": f"set -eu\nT=$(kubectl -n openbao get secret {TOKEN} -o json)\n"}},
                     {"data": {"run.sh": f"kubectl get secret \\\n  {TOKEN} -o json\n"}},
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
