"""What the Tailscale operator may do in the cluster (kubernetes/apps/apps/edge/tailscale.yaml)."""
import re
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
RELEASE = ROOT / "kubernetes/apps/apps/edge/tailscale.yaml"
# The chart whose ClusterRole was read. A new chart may have another rule in the place that the patch names, another name for
# the role, or one more rule on admission policies. Only the first of the three fails the release. So read
# cmd/k8s-operator/deploy/chart/templates/operator-rbac.yaml at its tag, correct the patch, and write the version here.
READ = "1.106.6"


class Operator(unittest.TestCase):
    def setUp(self):
        self.spec, = (doc["spec"] for doc in yaml.safe_load_all(RELEASE.read_text(encoding="utf-8")) if doc and doc["kind"] == "HelmRelease")

    def test_its_role_reads_admission_policies_and_changes_none(self):
        self.assertEqual(self.spec["chart"]["spec"]["version"], READ)
        renderer, = self.spec["postRenderers"]
        patch, = renderer["kustomize"]["patches"]
        self.assertEqual(patch["target"], {"kind": "ClusterRole", "name": "tailscale-operator"})
        *tests, change = yaml.safe_load(patch["patch"])
        rule = change["path"].removesuffix("/verbs")
        self.assertRegex(rule, r"^/rules/\d+$")
        self.assertEqual(tests, [
            {"op": "test", "path": f"{rule}/apiGroups", "value": ["admissionregistration.k8s.io"]},
            {"op": "test", "path": f"{rule}/resources", "value": ["validatingadmissionpolicies", "validatingadmissionpolicybindings"]}])
        self.assertEqual(change, {"op": "replace", "path": f"{rule}/verbs", "value": ["get", "list", "watch"]})

    def test_nothing_here_needs_the_right_that_is_taken_away(self):
        files = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z", "kubernetes"], capture_output=True, text=True, check=True).stdout
        self.assertEqual([rel for rel in files.split("\0") if rel.endswith((".yaml", ".yml")) and re.search(
            r"(?m)^\s*-?\s*kind:\s*[\"']?ProxyGroupPolicy\b", (ROOT / rel).read_text(encoding="utf-8"))], [])

    def test_its_proxy_of_the_api_is_off(self):
        self.assertEqual(self.spec["values"]["apiServerProxyConfig"], {"mode": "false"})


if __name__ == "__main__":
    unittest.main()
