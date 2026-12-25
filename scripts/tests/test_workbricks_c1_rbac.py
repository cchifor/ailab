"""The Workbricks cell c1's RBAC (docs/runbooks/workbricks-cell.md): the reconciler's write boundary and the
`sandbox` service's cluster-scoped reads.

Static checks over kubernetes/apps/infrastructure/workbricks-c1-operator: the reconciler can create the sandbox
chart's instance-namespace Role without `escalate` (it holds every rule in it, in that namespace only), and the
cluster-scoped grant to the service is read-only and limited to the two reads the cluster backend makes.
"""
from __future__ import annotations

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
TREE = ROOT / "kubernetes/apps/infrastructure/workbricks-c1-operator"
CELL = ("workbricks-c1", "workbricks-c1-data", "workbricks-c1-sandbox")
INSTANCES = "workbricks-c1-sandbox"
RECONCILER = {"kind": "ServiceAccount", "name": "workbricks-c1-reconciler", "namespace": "flux-system"}
SANDBOX_SA = {"kind": "ServiceAccount", "name": "sandbox", "namespace": "workbricks-c1"}

# The Role cchifor/workbricks deploy/charts/sandbox/templates/rbac.yaml renders in its instanceNamespace
# (workbricks 7a3b62da4ecd3014d70ce4c00a9c757833abf20f). The reconciler creates it, so it must hold each rule.
CHART_INSTANCE_ROLE = [
    {"apiGroups": ["agents.x-k8s.io"], "resources": ["sandboxes"], "verbs": ["get", "list", "create", "patch", "delete"]},
    {"apiGroups": ["networking.k8s.io"], "resources": ["networkpolicies"], "verbs": ["get", "list", "create", "delete"]},
    {"apiGroups": ["cilium.io"], "resources": ["ciliumnetworkpolicies"], "resourceNames": ["cell-default-deny"], "verbs": ["get"]},
    {"apiGroups": [""], "resources": ["configmaps"], "verbs": ["get", "create"]},
    {"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list"]},
    {"apiGroups": [""], "resources": ["pods/log"], "verbs": ["get"]},
    {"apiGroups": [""], "resources": ["pods/proxy"], "verbs": ["create"]},
]
# The chart's ClusterRole, which the operator provides instead (the cell's charts carry no cluster-scoped object).
CHART_CLUSTER_ROLE = [
    {"apiGroups": ["node.k8s.io"], "resources": ["runtimeclasses"], "verbs": ["get"]},
    {"apiGroups": [""], "resources": ["nodes"], "verbs": ["get", "list"]},
]
SANDBOX_RUNTIME_ONLY = {("agents.x-k8s.io", "sandboxes"), ("cilium.io", "ciliumnetworkpolicies"),
                        ("", "pods/log"), ("", "pods/proxy")}


def objects() -> dict:
    found = {}
    for path in sorted(TREE.glob("*.yaml")):
        for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            if doc and doc.get("apiVersion", "").startswith("rbac.authorization.k8s.io/"):
                key = (doc["kind"], doc["metadata"].get("namespace"), doc["metadata"]["name"])
                assert key not in found, key
                found[key] = doc
    return found


def holds(rules: list[dict], group: str, resource: str, verb: str, name: str | None = None) -> bool:
    for rule in rules:
        names = rule.get("resourceNames")
        if (group in rule.get("apiGroups", []) and resource in rule.get("resources", [])
                and verb in rule.get("verbs", []) and (not names or name in names)):
            return True
    return False


def mentions(rules: list[dict], group: str, resource: str) -> bool:
    """Whether any rule names (group, resource) at all, whatever its verbs and resourceNames.

    `holds()` without a name skips name-restricted rules (it asks for a grant on every name), so a negative check
    built on it misses a grant such as `get` on one named object; this one does not.
    """
    return any((group in rule.get("apiGroups", []) or "*" in rule.get("apiGroups", []))
               and (resource in rule.get("resources", []) or "*" in rule.get("resources", []))
               for rule in rules)


def grants(rule: dict):
    for group in rule["apiGroups"]:
        for resource in rule["resources"]:
            for verb in rule["verbs"]:
                for name in rule.get("resourceNames") or [None]:
                    yield group, resource, verb, name


class ReconcilerTest(unittest.TestCase):
    def setUp(self):
        self.objects = objects()

    def rules_bound_to(self, subject: dict, namespace: str | None) -> list[dict]:
        """Every rule `subject` holds in `namespace` (None: cluster-wide) through this tree's bindings."""
        rules = []
        for (kind, ns, _), binding in self.objects.items():
            if kind not in ("RoleBinding", "ClusterRoleBinding") or subject not in binding["subjects"]:
                continue
            if kind == "RoleBinding" and ns != namespace:
                continue
            ref = binding["roleRef"]
            role = self.objects[(ref["kind"], ns if ref["kind"] == "Role" else None, ref["name"])]
            rules += role["rules"]
        return rules

    def test_reconciler_holds_the_chart_instance_role_in_the_instance_namespace(self):
        rules = self.rules_bound_to(RECONCILER, INSTANCES)
        for rule in CHART_INSTANCE_ROLE:
            for group, resource, verb, name in grants(rule):
                self.assertTrue(holds(rules, group, resource, verb, name), (group, resource, verb, name))

    def runtime_kinds_outside_the_instance_namespace(self) -> list[tuple]:
        """Each (where, group, resource) of SANDBOX_RUNTIME_ONLY the reconciler is granted anything on, in any verb
        or for any resource name, outside the instance namespace."""
        found = []
        for namespace in CELL[:2]:
            rules = self.rules_bound_to(RECONCILER, namespace)
            found += [(namespace, g, r) for g, r in sorted(SANDBOX_RUNTIME_ONLY) if mentions(rules, g, r)]
        deployer = self.objects[("ClusterRole", None, "workbricks-c1-deployer")]["rules"]
        found += [("workbricks-c1-deployer", g, r) for g, r in sorted(SANDBOX_RUNTIME_ONLY) if mentions(deployer, g, r)]
        return found

    def test_sandbox_runtime_kinds_reach_only_the_instance_namespace(self):
        self.assertEqual(self.runtime_kinds_outside_the_instance_namespace(), [])

    def test_a_name_restricted_grant_outside_the_instance_namespace_is_caught(self):
        rule = {"apiGroups": ["cilium.io"], "resources": ["ciliumnetworkpolicies"],
                "resourceNames": ["cell-default-deny"], "verbs": ["get"]}
        self.assertTrue(mentions([rule], "cilium.io", "ciliumnetworkpolicies"))
        self.assertFalse(mentions([rule], "cilium.io", "ciliumclusterwidenetworkpolicies"))
        # The blind spot this replaces: without a name, holds() treats the name-restricted rule as absent.
        self.assertFalse(any(holds([rule], "cilium.io", "ciliumnetworkpolicies", verb)
                             for verb in ("get", "list", "watch", "create", "update", "patch", "delete")))
        name, ns = "name-restricted-grant", "workbricks-c1-data"
        self.objects[("Role", ns, name)] = {"kind": "Role", "metadata": {"name": name, "namespace": ns},
                                            "rules": [rule]}
        self.objects[("RoleBinding", ns, name)] = {
            "kind": "RoleBinding", "metadata": {"name": name, "namespace": ns}, "subjects": [RECONCILER],
            "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": name}}
        self.assertEqual(self.runtime_kinds_outside_the_instance_namespace(),
                         [(ns, "cilium.io", "ciliumnetworkpolicies")])

    def test_sandbox_runtime_role_is_exactly_its_rules(self):
        role = self.objects[("Role", INSTANCES, "workbricks-c1-sandbox-runtime")]
        self.assertEqual(role["rules"], [
            {"apiGroups": ["agents.x-k8s.io"], "resources": ["sandboxes"], "verbs": ["get", "list", "create", "patch", "delete"]},
            {"apiGroups": ["cilium.io"], "resources": ["ciliumnetworkpolicies"],
             "verbs": ["get", "list", "watch", "create", "update", "patch", "delete"]},
            {"apiGroups": [""], "resources": ["pods/log"], "verbs": ["get"]},
            {"apiGroups": [""], "resources": ["pods/proxy"], "verbs": ["create"]},
        ])
        binding = self.objects[("RoleBinding", INSTANCES, "workbricks-c1-sandbox-runtime")]
        self.assertEqual(binding["subjects"], [RECONCILER])
        self.assertEqual(binding["roleRef"], {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role",
                                              "name": "workbricks-c1-sandbox-runtime"})
        for obj in (role, binding):
            self.assertEqual(obj["metadata"]["labels"].get("workbricks/operator-owned"), "true")

    def test_reconciler_has_no_cluster_wide_grant_and_no_escalation_verbs(self):
        for (kind, _, name), binding in self.objects.items():
            if kind == "ClusterRoleBinding":
                self.assertNotIn(RECONCILER, binding["subjects"], name)
        for (kind, _, name), role in self.objects.items():
            if kind in ("Role", "ClusterRole"):
                for rule in role["rules"]:
                    self.assertFalse({"escalate", "bind", "impersonate", "*"} & set(rule["verbs"]), name)
                    self.assertNotIn("*", rule["resources"], name)
                    self.assertNotIn("*", rule["apiGroups"], name)


class SandboxClusterReaderTest(unittest.TestCase):
    def setUp(self):
        self.objects = objects()

    def test_cluster_reader_is_exactly_the_two_reads(self):
        role = self.objects[("ClusterRole", None, "workbricks-c1-sandbox-cluster-reader")]
        self.assertEqual(role["rules"], [
            {"apiGroups": ["node.k8s.io"], "resources": ["runtimeclasses"], "resourceNames": ["kata", "gvisor"],
             "verbs": ["get"]},
            {"apiGroups": [""], "resources": ["nodes"], "verbs": ["get", "list"]},
        ])
        binding = self.objects[("ClusterRoleBinding", None, "workbricks-c1-sandbox-cluster-reader")]
        self.assertEqual(binding["subjects"], [SANDBOX_SA])
        self.assertEqual(binding["roleRef"], {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole",
                                              "name": "workbricks-c1-sandbox-cluster-reader"})

    def test_it_covers_the_chart_cluster_role_for_the_cells_runtime_classes(self):
        rules = self.objects[("ClusterRole", None, "workbricks-c1-sandbox-cluster-reader")]["rules"]
        for rule in CHART_CLUSTER_ROLE:
            for group, resource, verb, _ in grants(rule):
                names = ["kata", "gvisor"] if resource == "runtimeclasses" else [None]
                for name in names:
                    self.assertTrue(holds(rules, group, resource, verb, name), (resource, verb, name))
        self.assertFalse(holds(rules, "node.k8s.io", "runtimeclasses", "get", "relay-gvisor"))

    def test_the_classes_it_names_are_the_ones_the_operator_provides(self):
        path = ROOT / "kubernetes/apps/infrastructure/agentforge-runtimeclasses/runtimeclasses.yaml"
        provided = {d["metadata"]["name"] for d in yaml.safe_load_all(path.read_text(encoding="utf-8"))
                    if d and d.get("kind") == "RuntimeClass"}
        self.assertLessEqual({"kata", "gvisor"}, provided)

    def test_kustomization_lists_the_file(self):
        kustomization = yaml.safe_load((TREE / "kustomization.yaml").read_text(encoding="utf-8"))
        self.assertIn("sandbox-runtime-rbac.yaml", kustomization["resources"])


if __name__ == "__main__":
    unittest.main()
