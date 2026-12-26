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
# (workbricks 7a3b62da4ecd3014d70ce4c00a9c757833abf20f; unchanged at main 67f75b492). The reconciler creates it,
# so RBAC escalation prevention requires it to hold each rule (it has no `escalate`).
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
WRITE_VERBS = {"create", "update", "patch", "delete", "deletecollection", "*"}
# ALL the cell's CiliumNetworkPolicies, operator-owned (cilium-policies.yaml); the cell's deployment carries none.
KUBE_API_EGRESS = {"toEntities": ["kube-apiserver"],
                   "toPorts": [{"ports": [{"port": "6443", "protocol": "TCP"}, {"port": "443", "protocol": "TCP"}]}]}
CILIUM_POLICIES = {
    ("workbricks-c1-sandbox", "cell-default-deny"): {"endpointSelector": {}, "ingress": [{}], "egress": [{}]},
    ("workbricks-c1", "sandbox-kube-apiserver"): {
        "endpointSelector": {"matchLabels": {"app.kubernetes.io/name": "sandbox"}}, "egress": [KUBE_API_EGRESS]},
    ("workbricks-c1-data", "kube-apiserver"): {"endpointSelector": {}, "egress": [KUBE_API_EGRESS]},
}


def objects() -> dict:
    found = {}
    for path in sorted(TREE.glob("*.yaml")):
        for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            if doc and doc.get("apiVersion", "").startswith("rbac.authorization.k8s.io/"):
                key = (doc["kind"], doc["metadata"].get("namespace"), doc["metadata"]["name"])
                assert key not in found, key
                found[key] = doc
    return found


def unit_objects() -> list[dict]:
    """Every object of the kustomization's resources (its generators add only the openbao-ca ConfigMaps)."""
    kustomization = yaml.safe_load((TREE / "kustomization.yaml").read_text(encoding="utf-8"))
    return [d for resource in kustomization["resources"]
            for d in yaml.safe_load_all((TREE / resource).read_text(encoding="utf-8")) if d]


def bound_rules(found: dict, subject: dict, namespace: str | None) -> list[dict]:
    """Every rule `subject` holds in `namespace` (None: cluster-wide) through the bindings in `found`."""
    rules = []
    for (kind, ns, _), binding in found.items():
        if kind not in ("RoleBinding", "ClusterRoleBinding") or not binds(binding, subject):
            continue
        if kind == "RoleBinding" and ns != namespace:
            continue
        ref = binding["roleRef"]
        rules += found[(ref["kind"], ns if ref["kind"] == "Role" else None, ref["name"])]["rules"]
    return rules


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
    names = {resource, "*"}
    if "/" in resource:  # RBAC's subresource wildcard: "*/proxy" grants pods/proxy
        names.add("*/" + resource.split("/", 1)[1])
    return any((group in rule.get("apiGroups", []) or "*" in rule.get("apiGroups", []))
               and names & set(rule.get("resources", []))
               for rule in rules)


def binds(binding: dict, subject: dict) -> bool:
    """Whether `binding` reaches the ServiceAccount `subject`: through its ServiceAccount entry (whatever extra keys
    it carries), the equivalent User, or a Group that every such ServiceAccount is in."""
    namespace, name = subject["namespace"], subject["name"]
    groups = {"system:serviceaccounts", f"system:serviceaccounts:{namespace}", "system:authenticated"}
    for entry in binding.get("subjects") or []:
        kind = entry.get("kind")
        if kind == "ServiceAccount" and (entry.get("name"), entry.get("namespace")) == (name, namespace):
            return True
        if kind == "User" and entry.get("name") == f"system:serviceaccount:{namespace}:{name}":
            return True
        if kind == "Group" and entry.get("name") in groups:
            return True
    return False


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
        return bound_rules(self.objects, subject, namespace)

    def test_reconciler_holds_the_chart_instance_role_in_the_instance_namespace(self):
        """The superset escalation prevention demands: the deployer ClusterRole (bound there) plus the runtime Role
        hold every (group, resource, verb, name) the chart's instance Role grants, so the Role can be created."""
        rules = self.rules_bound_to(RECONCILER, INSTANCES)
        for rule in CHART_INSTANCE_ROLE:
            for group, resource, verb, name in grants(rule):
                self.assertTrue(holds(rules, group, resource, verb, name), (group, resource, verb, name))

    def test_the_runtime_role_supplies_exactly_what_the_deployer_lacks(self):
        deployer = self.objects[("ClusterRole", None, "workbricks-c1-deployer")]["rules"]
        runtime = self.objects[("Role", INSTANCES, "workbricks-c1-sandbox-runtime")]["rules"]
        missing = [g for rule in CHART_INSTANCE_ROLE for g in grants(rule) if not holds(deployer, *g)]
        self.assertEqual(sorted(missing, key=str), sorted([
            ("agents.x-k8s.io", "sandboxes", verb, None) for verb in ("get", "list", "create", "patch", "delete")
        ] + [("cilium.io", "ciliumnetworkpolicies", "get", "cell-default-deny"),
             ("", "pods/log", "get", None), ("", "pods/proxy", "create", None)], key=str))
        for grant in missing:
            self.assertTrue(holds(runtime, *grant), grant)

    def test_reconciler_holds_no_cilium_write_in_any_cell_namespace(self):
        # cell-default-deny is the operator's: the cell may read it, never delete, override or add to it.
        for namespace in CELL:
            for rule in self.rules_bound_to(RECONCILER, namespace):
                if {"cilium.io", "*"} & set(rule["apiGroups"]):
                    self.assertFalse(WRITE_VERBS & set(rule["verbs"]), (namespace, rule))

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

    def test_a_grant_through_a_group_or_an_extra_keyed_subject_is_caught(self):
        rule = {"apiGroups": [""], "resources": ["pods/log"], "verbs": ["get"]}
        ns = "workbricks-c1-data"
        self.objects[("Role", ns, "via")] = {"kind": "Role", "metadata": {"name": "via", "namespace": ns},
                                             "rules": [rule]}
        for subject in ({"kind": "Group", "name": "system:serviceaccounts:flux-system"},
                        {"kind": "Group", "name": "system:serviceaccounts"},
                        {"kind": "Group", "name": "system:authenticated"},
                        {"kind": "User", "name": "system:serviceaccount:flux-system:workbricks-c1-reconciler"},
                        dict(RECONCILER, apiGroup="")):
            self.objects[("RoleBinding", ns, "via")] = {
                "kind": "RoleBinding", "metadata": {"name": "via", "namespace": ns}, "subjects": [subject],
                "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "via"}}
            self.assertEqual(self.runtime_kinds_outside_the_instance_namespace(), [(ns, "", "pods/log")], subject)
        for other in ({"kind": "Group", "name": "system:serviceaccounts:workbricks-c1"},
                      dict(RECONCILER, name="someone-else")):
            self.assertFalse(binds({"subjects": [other]}, RECONCILER), other)

    def test_a_subresource_wildcard_is_caught(self):
        rule = {"apiGroups": [""], "resources": ["*/proxy"], "verbs": ["create"]}
        self.assertTrue(mentions([rule], "", "pods/proxy"))
        self.assertFalse(mentions([rule], "", "pods/log"))
        self.assertFalse(mentions([rule], "", "pods"))

    def test_sandbox_runtime_role_is_exactly_its_rules(self):
        role = self.objects[("Role", INSTANCES, "workbricks-c1-sandbox-runtime")]
        self.assertEqual(role["rules"], [
            {"apiGroups": ["agents.x-k8s.io"], "resources": ["sandboxes"], "verbs": ["get", "list", "create", "patch", "delete"]},
            {"apiGroups": ["cilium.io"], "resources": ["ciliumnetworkpolicies"], "resourceNames": ["cell-default-deny"],
             "verbs": ["get"]},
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
                self.assertFalse(binds(binding, RECONCILER), name)
        for (kind, _, name), role in self.objects.items():
            if kind in ("Role", "ClusterRole"):
                for rule in role["rules"]:
                    self.assertFalse({"escalate", "bind", "impersonate", "*"} & set(rule["verbs"]), name)
                    self.assertNotIn("*", rule["resources"], name)
                    self.assertFalse([r for r in rule["resources"] if r.startswith("*/")], name)
                    self.assertNotIn("*", rule["apiGroups"], name)


class CellCiliumPoliciesTest(unittest.TestCase):
    """The operator ships ALL the cell's CiliumNetworkPolicies, and the cell cannot change them."""

    def setUp(self):
        self.objects = unit_objects()
        self.policies = {(d["metadata"]["namespace"], d["metadata"]["name"]): d
                         for d in self.objects if d["kind"] == "CiliumNetworkPolicy"}

    def test_the_operator_unit_ships_exactly_these_three_specs(self):
        self.assertEqual({key: policy["spec"] for key, policy in self.policies.items()}, CILIUM_POLICIES)
        self.assertEqual([d for d in self.objects if d["kind"] == "CiliumClusterwideNetworkPolicy"], [])
        for key, policy in self.policies.items():
            self.assertEqual(policy["apiVersion"], "cilium.io/v2", key)
            self.assertEqual(policy["metadata"]["labels"],
                             {"workbricks/cell": "c1", "workbricks/operator-owned": "true"}, key)
            # Pruned like the other operator objects (only the namespaces opt out).
            self.assertNotIn("kustomize.toolkit.fluxcd.io/prune", policy["metadata"].get("annotations") or {}, key)

    def test_the_default_deny_passes_the_sandbox_backends_check(self):
        # packages/sandbox-cluster-backend/src/network.rs default_deny_present: it exists and selects every endpoint.
        deny = self.policies[(INSTANCES, "cell-default-deny")]
        self.assertEqual(deny["spec"]["endpointSelector"], {})

    def test_the_operator_unit_applies_this_tree(self):
        unit = yaml.safe_load((ROOT / "kubernetes/apps/clusters/ai/workbricks-c1-operator.yaml").read_text(
            encoding="utf-8"))
        self.assertEqual(unit["spec"]["path"], "./" + str(TREE.relative_to(ROOT)))
        self.assertIs(unit["spec"]["prune"], True)

    def test_the_reconciler_can_neither_write_nor_delete_any_of_them(self):
        found = objects()
        for namespace, name in CILIUM_POLICIES:
            rules = bound_rules(found, RECONCILER, namespace)
            for verb in ("create", "update", "patch", "delete", "deletecollection"):
                self.assertFalse(holds(rules, "cilium.io", "ciliumnetworkpolicies", verb, name),
                                 (namespace, name, verb))
        self.assertEqual(bound_rules(found, RECONCILER, None), [])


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


class CellFluxUnitTest(unittest.TestCase):
    """The cell's own Flux unit (clusters/ai/workbricks-c1.yaml), unsuspended by the c1 unsuspend PR: it applies
    deploy/cells/c1 of cchifor/workbricks main as the reconciler, whose RBAC is the boundary, so its shape is pinned."""

    def setUp(self):
        docs = [d for d in yaml.safe_load_all((ROOT / "kubernetes/apps/clusters/ai/workbricks-c1.yaml").read_text()) if d]
        self.source = next(d for d in docs if d["kind"] == "GitRepository")
        self.unit = next(d for d in docs if d["kind"] == "Kustomization")

    def test_the_unit_runs_unsuspended_from_the_cells_repository(self):
        spec = self.unit["spec"]
        self.assertIs(spec["suspend"], False)
        self.assertEqual(spec["sourceRef"], {"kind": "GitRepository", "name": self.source["metadata"]["name"]})
        self.assertEqual((self.source["spec"]["url"], self.source["spec"]["ref"]),
                         ("ssh://git@gitea-ssh.gitea.svc.cluster.local:2222/cchifor/workbricks.git", {"branch": "main"}))
        self.assertEqual((spec["path"], spec["prune"], spec["wait"]), ("./deploy/cells/c1", True, True))

    def test_the_unit_applies_as_the_reconciler_and_nothing_wider(self):
        spec = self.unit["spec"]
        self.assertEqual((self.unit["metadata"]["namespace"], spec["serviceAccountName"]),
                         (RECONCILER["namespace"], RECONCILER["name"]))
        for field in ("targetNamespace", "dependsOn", "decryption", "postBuild", "patches", "components",
                      "kubeConfig", "namePrefix", "nameSuffix"):
            self.assertNotIn(field, spec, field)


if __name__ == "__main__":
    unittest.main()
