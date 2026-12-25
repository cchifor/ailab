"""agent-sandbox for the Workbricks cell (ADR 0050, amending ADR 0037): the conditions the install carries.

1. The core release manifest only, byte-identical to upstream's v1.0.7 sandbox.yaml (sha256 pinned): the Sandbox CRD
   and its controller, no extension kind, no --extensions, and the controller image through zot by digest.
2. and 3. A Sandbox only in workbricks-c1-sandbox, only on the gvisor RuntimeClass (whose nodeSelector keeps it on
   the sandbox runtime nodes), never pinned to a node.
4. The CRD is prune-disabled, so removing the unit (the rollback) keeps every Sandbox.
5. The leftover half-manifest of the old install is gone.
"""
from __future__ import annotations

import hashlib
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
TREE = ROOT / "kubernetes/apps/infrastructure/agent-sandbox"
UNIT = ROOT / "kubernetes/apps/clusters/ai/agent-sandbox.yaml"
MANIFEST = TREE / "sandbox-v1.0.7.yaml"
MANIFEST_SHA256 = "437e6875cf7dfbd1c1230de3641f73bb9dad595a581366ef7f98f9b2813dd686"
CONTROLLER = "registry.k8s.io/agent-sandbox/agent-sandbox-controller"
MIRRORED = "registry.chifor.me/agent-sandbox/agent-sandbox-controller"
DIGEST = "sha256:f254384c24605436ce35d7077427559e24bda8f5691cff5a54a4c2e030d81083"
EXTENSION_KINDS = {"SandboxTemplate", "SandboxClaim", "SandboxWarmPool"}


def docs(path: Path) -> list[dict]:
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


class VendoredManifestTest(unittest.TestCase):
    def setUp(self):
        self.objects = docs(MANIFEST)

    def test_manifest_is_upstreams_core_release_byte_for_byte(self):
        self.assertEqual(hashlib.sha256(MANIFEST.read_bytes()).hexdigest(), MANIFEST_SHA256)

    def test_only_the_sandbox_crd_and_no_extension_kind(self):
        crds = [o for o in self.objects if o["kind"] == "CustomResourceDefinition"]
        self.assertEqual([c["metadata"]["name"] for c in crds], ["sandboxes.agents.x-k8s.io"])
        self.assertEqual([v["name"] for v in crds[0]["spec"]["versions"] if v.get("served")], ["v1beta1"])
        text = MANIFEST.read_text(encoding="utf-8")
        self.assertNotIn("extensions.agents.x-k8s.io", text)
        for kind in EXTENSION_KINDS:
            self.assertNotIn(f"kind: {kind}\n", text)

    def test_controller_runs_without_extensions(self):
        (deployment,) = [o for o in self.objects if o["kind"] == "Deployment"]
        (container,) = deployment["spec"]["template"]["spec"]["containers"]
        self.assertEqual(container["args"], ["--leader-elect=true"])
        self.assertEqual(container["image"], f"{CONTROLLER}:v1.0.7")

    def test_controller_rbac_has_no_extension_group(self):
        for role in (o for o in self.objects if o["kind"] == "ClusterRole"):
            for rule in role["rules"]:
                self.assertNotIn("extensions.agents.x-k8s.io", rule.get("apiGroups", []))


class KustomizationTest(unittest.TestCase):
    def setUp(self):
        self.kustomization = yaml.safe_load((TREE / "kustomization.yaml").read_text(encoding="utf-8"))

    def test_resources_are_the_core_manifest_and_the_placement_policy(self):
        self.assertEqual(self.kustomization["resources"], ["sandbox-v1.0.7.yaml", "placement-policy.yaml"])
        self.assertEqual(sorted(p.name for p in TREE.iterdir()),
                         ["kustomization.yaml", "placement-policy.yaml", "sandbox-v1.0.7.yaml"])

    def test_controller_image_comes_through_zot_by_digest(self):
        self.assertEqual(self.kustomization["images"], [{"name": CONTROLLER, "newName": MIRRORED, "digest": DIGEST}])

    def test_crds_are_prune_disabled(self):
        (patch,) = self.kustomization["patches"]
        self.assertEqual(patch["target"], {"kind": "CustomResourceDefinition"})
        body = yaml.safe_load(patch["patch"])
        self.assertEqual(body["metadata"]["annotations"], {"kustomize.toolkit.fluxcd.io/prune": "disabled"})


class PlacementPolicyTest(unittest.TestCase):
    def setUp(self):
        self.objects = {o["kind"]: o for o in docs(TREE / "placement-policy.yaml")}

    def test_policy_matches_sandbox_writes_and_denies(self):
        policy = self.objects["ValidatingAdmissionPolicy"]
        self.assertEqual(policy["spec"]["failurePolicy"], "Fail")
        self.assertEqual(policy["spec"]["matchConstraints"]["resourceRules"], [
            {"apiGroups": ["agents.x-k8s.io"], "apiVersions": ["*"], "operations": ["CREATE", "UPDATE"],
             "resources": ["sandboxes"]}])
        binding = self.objects["ValidatingAdmissionPolicyBinding"]
        self.assertEqual(binding["spec"], {"policyName": "agent-sandbox-placement", "validationActions": ["Deny"]})

    def test_policy_requires_the_namespace_gvisor_and_no_node_pin(self):
        expressions = [v["expression"] for v in self.objects["ValidatingAdmissionPolicy"]["spec"]["validations"]]
        self.assertEqual(len(expressions), 3)
        self.assertEqual(expressions[0], "request.namespace == 'workbricks-c1-sandbox'")
        self.assertIn("object.spec.podTemplate.spec.runtimeClassName == 'gvisor'", expressions[1])
        self.assertNotIn("kata", " ".join(expressions))
        self.assertIn("!has(object.spec.podTemplate.spec.nodeName)", expressions[2])

    def test_gvisor_class_keeps_pods_on_the_sandbox_runtime_nodes(self):
        classes = {d["metadata"]["name"]: d for d in
                   docs(ROOT / "kubernetes/apps/infrastructure/agentforge-runtimeclasses/runtimeclasses.yaml")}
        scheduling = classes["gvisor"]["scheduling"]
        self.assertEqual(scheduling["nodeSelector"], {"ailab.io/agent-pool": "true", "ailab.io/runtime-gvisor": "true"})
        self.assertEqual(scheduling["tolerations"], [
            {"key": "dedicated", "operator": "Equal", "value": "agent", "effect": "NoSchedule"}])


class UnitTest(unittest.TestCase):
    def test_flux_unit_applies_the_tree(self):
        unit = yaml.safe_load(UNIT.read_text(encoding="utf-8"))
        self.assertEqual(unit["kind"], "Kustomization")
        self.assertEqual(unit["spec"]["path"], "./kubernetes/apps/infrastructure/agent-sandbox")
        self.assertEqual(unit["spec"]["sourceRef"], {"kind": "GitRepository", "name": "flux-system"})
        self.assertIs(unit["spec"]["prune"], True)
        self.assertIs(unit["spec"]["wait"], True)
        self.assertNotIn("suspend", unit["spec"])

    def test_the_leftover_half_manifest_is_gone(self):
        self.assertFalse((TREE / "agent-sandbox-v1.0.0.yaml").exists())


if __name__ == "__main__":
    unittest.main()
