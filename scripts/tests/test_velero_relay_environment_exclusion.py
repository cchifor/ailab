"""Velero keeps every Relay Kubernetes environment out of both backup schedules, by namespace pattern.

An environment's control and slot Namespaces (relay-<inst8>-control, relay-<inst8>-s00..s04) hold its
installation key, enrollment, install record and bootstrap Secrets. Velero v1.18.1 honours the
velero.io/exclude-from-backup label per item only, so the schedules exclude the Namespaces by name. The names
derive from the installation key and exist from the render on, so the schedules carry glob patterns (matched
by gobwas/glob against the live namespaces at backup time) rather than one environment's names.
docs/runbooks/relay-kubernetes-environment.md, I1.

fnmatch has the same semantics as gobwas/glob for these patterns ('?' and a plain character list).
"""
from fnmatch import fnmatchcase
from pathlib import Path
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
K8S = ROOT / "kubernetes"
PATTERNS = ["relay-????????-control", "relay-????????-s[0123456789][0123456789]"]


def schedules():
    for doc in yaml.safe_load_all((K8S / "apps/backup/velero/helmrelease.yaml").read_text()):
        if doc and doc.get("kind") == "HelmRelease":
            return doc["spec"]["values"]["schedules"]
    raise AssertionError("no HelmRelease in the Velero helmrelease.yaml")


def declared_namespaces():
    names = set()
    for path in K8S.rglob("*.yaml"):
        try:
            docs = list(yaml.safe_load_all(path.read_text()))
        except yaml.YAMLError:
            continue  # templated or multi-format files are not Namespace declarations
        for doc in docs:
            if isinstance(doc, dict) and doc.get("kind") == "Namespace":
                name = (doc.get("metadata") or {}).get("name")
                if isinstance(name, str):
                    names.add(name)
    return names


def excluded(name, patterns):
    return any(fnmatchcase(name, p) for p in patterns)


class VeleroRelayEnvironmentExclusion(unittest.TestCase):
    def test_both_schedules_carry_the_patterns(self):
        s = schedules()
        self.assertEqual(set(s), {"daily", "weekly"})
        for name, schedule in s.items():
            for pattern in PATTERNS:
                self.assertIn(pattern, schedule["template"]["excludedNamespaces"], name)

    def test_patterns_cover_an_environment(self):
        for inst8 in ("0123abcd", "deadbeef"):
            for ns in [f"relay-{inst8}-control"] + [f"relay-{inst8}-s{i:02d}" for i in range(5)]:
                self.assertTrue(excluded(ns, PATTERNS), ns)

    def test_patterns_spare_every_declared_namespace(self):
        declared = declared_namespaces()
        self.assertIn("relay-infra-control", declared)  # the walk found the Relay namespaces
        self.assertEqual(sorted(n for n in declared if excluded(n, PATTERNS)), [])

    def test_patterns_spare_near_misses(self):
        for ns in ("relay-0123abcd-pause", "relay-0123abcd-sql", "relay-0123abcd-np-probe",
                   "relay-0123abcd-control-x", "x-relay-0123abcd-control", "relay-infra-control",
                   "relay-researcher-1", "relay-budget-authority"):
            self.assertFalse(excluded(ns, PATTERNS), ns)


if __name__ == "__main__":
    unittest.main()
