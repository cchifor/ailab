"""Velero keeps every Relay Kubernetes environment out of both backup schedules, by namespace pattern.

An environment's control and slot Namespaces (relay-<inst8>-control, relay-<inst8>-s00..s04) hold its
installation key, enrollment, install record and bootstrap Secrets. Velero v1.18.1 honours the
velero.io/exclude-from-backup label per item only, so the schedules exclude the Namespaces by name. The names
derive from the installation key and exist from the render on, so the schedules carry glob patterns (matched
by gobwas/glob against the live namespaces at backup time) rather than one environment's names.
docs/runbooks/relay-kubernetes-environment.md, I1.

inst8 is the first 8 lowercase hex digits of the installation id (Relay clusterNames). Among the characters a
namespace may contain ([a-z0-9-]), the range [0-f] matches exactly 0-9 and a-f. fnmatch has the same semantics
as gobwas/glob for '?'-free patterns made of literals and single ranges.

The hub's VM site (relay issue 1051) has the same keys in a namespace with a fixed name, which the schedules name too.
"""
from fnmatch import fnmatchcase
import json
from pathlib import Path
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
K8S = ROOT / "kubernetes"
HEX8 = "[0-f]" * 8
PATTERNS = [f"relay-{HEX8}-control", f"relay-{HEX8}-s[0-9][0-9]"]
INSTALLATION_LABEL = "relay.chifor.me/installation-id"
# The OpenTofu state is a Secret that its runner and controller write. It is encrypted, and the backup is its only copy.
KEEPS_STATE = {"tf-runner", "tofu-controller"}


def stays_out(doc):
    """Whether the Secret that External Secrets or cert-manager writes for this object carries Velero's label."""
    spec = doc["spec"]
    made = spec["target"].get("template", {}).get("metadata", {}) if doc["kind"] == "ExternalSecret" else spec.get("secretTemplate", {})
    return made.get("labels", {}).get("velero.io/exclude-from-backup") == "true"


def may_create_secrets(rule):
    return bool({"", "*"} & set(rule.get("apiGroups", ())) and {"secrets", "*"} & set(rule.get("resources", ()))
                and {"create", "*"} & set(rule["verbs"]))


def schedules():
    for doc in yaml.safe_load_all((K8S / "apps/backup/velero/helmrelease.yaml").read_text()):
        if doc and doc.get("kind") == "HelmRelease":
            return doc["spec"]["values"]["schedules"]
    raise AssertionError("no HelmRelease in the Velero helmrelease.yaml")


def declared_namespaces():
    """Every Namespace document under kubernetes/: YAML manifests and rendered per-object JSON."""
    found = []
    for path in sorted(K8S.rglob("*")):
        if path.suffix not in (".yaml", ".yml", ".json") or not path.is_file():
            continue
        try:
            text = path.read_text()
            docs = [json.loads(text)] if path.suffix == ".json" else list(yaml.safe_load_all(text))
        except (ValueError, yaml.YAMLError):
            continue  # templated or non-manifest files are not Namespace declarations
        for doc in docs:
            if isinstance(doc, dict) and doc.get("kind") == "Namespace":
                meta = doc.get("metadata") or {}
                if isinstance(meta.get("name"), str):
                    found.append((meta["name"], (meta.get("labels") or {}).get(INSTALLATION_LABEL)))
    return found


def environment_namespace(name, installation_id):
    """A Relay environment's own control or slot Namespace: the name derives from its installation id label."""
    if not isinstance(installation_id, str):
        return False
    prefix = "relay-" + installation_id.replace("-", "")[:8]
    return name == prefix + "-control" or (
        name.startswith(prefix + "-s") and len(name) == len(prefix) + 4 and name[-2:].isdigit())


def excluded(name):
    return any(fnmatchcase(name, p) for p in PATTERNS)


class VeleroRelayEnvironmentExclusion(unittest.TestCase):
    def test_both_schedules_carry_the_patterns(self):
        s = dict(schedules())
        # The third schedule names its one namespace, so no environment can be in it.
        self.assertEqual(s.pop("specpulse-identity")["template"]["includedNamespaces"], ["specpulse-hosted"])
        self.assertEqual(set(s), {"daily", "weekly"})
        for name, schedule in s.items():
            for pattern in PATTERNS:
                self.assertIn(pattern, schedule["template"]["excludedNamespaces"], name)

    def test_a_namespace_where_a_program_makes_keys_is_in_both(self):
        """In the namespaces of the VM provider and its agent, a Secret comes from External Secrets with the label, or from
        an account that may create one. Such an account makes keys that no label keeps out. The third way is cert-manager,
        which writes the key of a certificate, with the label that the Certificate gives it."""
        makes, unlabelled = set(), []
        in_both = set.intersection(*(set(schedules()[name]["template"]["excludedNamespaces"]) for name in ("daily", "weekly")))
        for path in sorted((K8S / "apps").glob("relay-agent-*/**/*.yaml")):
            for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")):
                if not doc or doc.get("kind") not in ("Role", "ClusterRole", "ExternalSecret", "Certificate"):
                    continue
                name, where = doc["metadata"]["name"], doc["metadata"].get("namespace")
                if doc["kind"] in ("ExternalSecret", "Certificate"):
                    if where not in in_both and not stays_out(doc):
                        unlabelled.append(f"{where}/{name}")
                elif name not in KEEPS_STATE and any(map(may_create_secrets, doc["rules"])):
                    makes.add(where)
        self.assertEqual(unlabelled, [])
        ours = {"relay-vm-agent"}  # its backup rule is on main before its manifests are
        self.assertEqual(makes, ours if (K8S / "apps/relay-agent-runtime").is_dir() else set())
        self.assertLessEqual(ours, in_both)

    def test_what_lets_an_account_create_a_secret(self):
        for groups, resources, verbs, wanted in (
                ([""], ["secrets"], ["create"], True), ([""], ["configmaps", "secrets"], ["get", "*"], True), ([""], ["*"], ["create"], True),
                (["*"], ["*"], ["*"], True), (["apps"], ["*"], ["create"], False), ([""], ["configmaps"], ["create"], False),
                ([""], ["secrets"], ["get"], False)):
            self.assertIs(may_create_secrets({"apiGroups": groups, "resources": resources, "verbs": verbs}), wanted, (groups, resources, verbs))
        self.assertIs(may_create_secrets({"nonResourceURLs": ["*"], "verbs": ["*"]}), False)

    def test_what_keeps_a_written_secret_out(self):
        label, other = {"velero.io/exclude-from-backup": "true"}, {"velero.io/exclude-from-backup": "false"}
        for kind, spec, wanted in (
                ("Certificate", {"secretName": "x"}, False), ("Certificate", {"secretTemplate": {"annotations": label}}, False),
                ("Certificate", {"secretTemplate": {"labels": other}}, False), ("Certificate", {"secretTemplate": {"labels": label}}, True),
                ("ExternalSecret", {"target": {"name": "x"}}, False), ("ExternalSecret", {"target": {"template": {"metadata": {"labels": other}}}}, False),
                ("ExternalSecret", {"target": {"template": {"metadata": {"labels": label}}}}, True)):
            self.assertIs(stays_out({"kind": kind, "metadata": {"labels": label}, "spec": spec}), wanted, (kind, spec))

    def test_patterns_fit_velero_namespace_validation(self):
        # Velero validates each entry as a namespace name with [, ], ? and * replaced: 63 characters at most.
        for pattern in PATTERNS:
            self.assertLessEqual(len(pattern), 63, pattern)

    def test_patterns_cover_an_environment(self):
        for inst8 in ("0123abcd", "deadbeef", "99999999"):
            for ns in [f"relay-{inst8}-control"] + [f"relay-{inst8}-s{i:02d}" for i in range(5)]:
                self.assertTrue(excluded(ns), ns)

    def test_patterns_exclude_only_environment_namespaces_among_declared_ones(self):
        declared = declared_namespaces()
        self.assertIn("relay-infra-control", [n for n, _ in declared])  # the walk found the Relay namespaces
        wrong = sorted(n for n, iid in declared if excluded(n) and not environment_namespace(n, iid))
        self.assertEqual(wrong, [])

    def test_patterns_spare_near_misses(self):
        for ns in ("relay-research-control", "relay-registry-control", "relay-platform-control",
                   "relay-infra-control", "relay-researcher-1", "relay-budget-authority",
                   "relay-0123abcd-pause", "relay-0123abcd-sql", "relay-0123abcd-np-probe",
                   "relay-0123abcd-control-x", "x-relay-0123abcd-control", "relay-0123abc-control",
                   "relay-0123abcde-control", "relay-0123abcd-s1", "relay-0123abcd-s100"):
            self.assertFalse(excluded(ns), ns)

    def test_carve_out_accepts_relays_rendered_namespaces(self):
        # Namespace metadata exactly as the Relay hub renders it (v0.18.x cluster-bundle.ts: the label is the dashed
        # installation id; cluster-pairing.ts: inst8 is its first eight hex digits), from a rendered approved bundle.
        iid = "00542667-fe22-45cc-b6c0-e75f92c3f61d"
        rendered = [("relay-00542667-control", "control")] + [(f"relay-00542667-s{i:02d}", "slot") for i in range(5)]
        for name, role in rendered:
            doc = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": name, "labels": {
                INSTALLATION_LABEL: iid, "relay.chifor.me/namespace-role": role,
                "pod-security.kubernetes.io/enforce": "restricted"}}}
            labels = doc["metadata"]["labels"]
            self.assertTrue(excluded(name), name)
            self.assertTrue(environment_namespace(name, labels[INSTALLATION_LABEL]), name)

    def test_environment_namespace_carve_out(self):
        iid = "0123abcd-4567-489a-8bcd-ef0123456789"
        self.assertTrue(environment_namespace("relay-0123abcd-control", iid))
        self.assertTrue(environment_namespace("relay-0123abcd-s04", iid))
        self.assertFalse(environment_namespace("relay-0123abcd-control", None))
        self.assertFalse(environment_namespace("relay-deadbeef-control", iid))


if __name__ == "__main__":
    unittest.main()
