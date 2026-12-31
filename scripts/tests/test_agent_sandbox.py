"""agent-sandbox for the Workbricks cell (ADR 0050, amending ADR 0037): the conditions the install carries.

1. The core release manifest only, byte-identical to upstream's v1.0.7 sandbox.yaml (sha256 pinned): the Sandbox CRD
   and its controller, no extension kind, no --extensions, and the controller image through zot by digest. No PVC
   data source (clone or snapshot restore) on a Sandbox or on any PVC in workbricks-c1-sandbox.
2. and 3. A Sandbox only in workbricks-c1-sandbox, only on the gvisor RuntimeClass (whose nodeSelector keeps it on
   the sandbox runtime nodes), never pinned to a node; host-level pod fields are refused by the namespace's Pod
   Security `restricted`. The controller reads cluster-wide (every kind it lists or watches) but writes only in
   workbricks-c1-sandbox (and its leader-election Lease and events in agent-sandbox-system). The controller runs on
   the gvisor class's agent pool too, never on a control plane or relay-worker-1.
4. The CRD and the admission policies are prune-disabled, so removing the unit (the rollback) keeps every Sandbox
   and every check on it.
5. The leftover half-manifest of the old install is gone.
Rollout: the admission policies are their own unit, agent-sandbox-admission, which the agent-sandbox unit dependsOn,
so they enforce before the Sandbox CRD exists; the agent-sandbox unit ships suspended until the controller image is
in the zot mirror.
"""
from __future__ import annotations

import hashlib
import sys
import unittest
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_gvisor_holds import FIXED_GVISOR_BUILDS, GVISOR_LABEL  # noqa: E402  (the one list of allowed gVisor pins)

ROOT = Path(__file__).resolve().parents[2]
TREE = ROOT / "kubernetes/apps/infrastructure/agent-sandbox"
UNIT = ROOT / "kubernetes/apps/clusters/ai/agent-sandbox.yaml"
ADMISSION = ROOT / "kubernetes/apps/infrastructure/agent-sandbox-admission"
ADMISSION_UNIT = ROOT / "kubernetes/apps/clusters/ai/agent-sandbox-admission.yaml"
ADMISSION_KINDS = {"ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding"}
MANIFEST = TREE / "sandbox-v1.0.7.yaml"
MANIFEST_SHA256 = "437e6875cf7dfbd1c1230de3641f73bb9dad595a581366ef7f98f9b2813dd686"
CONTROLLER = "registry.k8s.io/agent-sandbox/agent-sandbox-controller"
MIRRORED = "registry.chifor.me/agent-sandbox/agent-sandbox-controller"
DIGEST = "sha256:f254384c24605436ce35d7077427559e24bda8f5691cff5a54a4c2e030d81083"
EXTENSION_KINDS = {"SandboxTemplate", "SandboxClaim", "SandboxWarmPool"}
INSTANCES = "workbricks-c1-sandbox"
CONTROLLER_SA = {"kind": "ServiceAccount", "name": "agent-sandbox-controller", "namespace": "agent-sandbox-system"}
READ_VERBS = {"get", "list", "watch"}
PRUNE_DISABLED = {"kustomize.toolkit.fluxcd.io/prune": "disabled"}


def docs(path: Path) -> list[dict]:
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


def kustomization(tree: Path = TREE) -> dict:
    return yaml.safe_load((tree / "kustomization.yaml").read_text(encoding="utf-8"))


def after_delete_patches(tree: Path = TREE) -> list[dict]:
    """The tree's resources with its `$patch: delete` patches applied, and nothing else: not the images
    transform and not the other patches (the manifests CI job renders and validates the full build).

    Each delete patch must remove exactly one object, as kustomize requires."""
    k = kustomization(tree)
    objects = [o for resource in k["resources"] for o in docs(tree / resource)]
    for patch in k.get("patches", []):
        body = yaml.safe_load(patch["patch"])
        if body.get("$patch") != "delete":
            continue
        key = (body["kind"], body["metadata"].get("namespace"), body["metadata"]["name"])
        kept = [o for o in objects if (o["kind"], o["metadata"].get("namespace"), o["metadata"]["name"]) != key]
        if len(kept) != len(objects) - 1:
            raise AssertionError(f"delete patch {key} must remove exactly one object")
        objects = kept
    return objects


def by_key(objects: list[dict]) -> dict:
    return {(o["kind"], o["metadata"].get("namespace"), o["metadata"]["name"]): o for o in objects}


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
        self.kustomization = kustomization()

    def test_resources_are_the_core_manifest_and_the_controller_rbac(self):
        self.assertEqual(self.kustomization["resources"], ["sandbox-v1.0.7.yaml", "controller-rbac.yaml"])
        self.assertEqual(sorted(p.name for p in TREE.iterdir()),
                         ["controller-rbac.yaml", "kustomization.yaml", "sandbox-v1.0.7.yaml"])

    def test_no_admission_policy_is_in_the_agent_sandbox_unit(self):
        # They are the agent-sandbox-admission unit, applied first; in this unit they would be applied after the CRD.
        self.assertEqual([o["metadata"]["name"] for o in after_delete_patches() if o["kind"] in ADMISSION_KINDS], [])

    def test_controller_image_comes_through_zot_by_digest(self):
        self.assertEqual(self.kustomization["images"], [{"name": CONTROLLER, "newName": MIRRORED, "digest": DIGEST}])

    def test_crds_are_prune_disabled(self):
        (patch,) = [p for p in self.kustomization["patches"] if p.get("target")]
        self.assertEqual(patch["target"], {"kind": "CustomResourceDefinition"})
        body = yaml.safe_load(patch["patch"])
        self.assertEqual(body["metadata"]["annotations"], PRUNE_DISABLED)

    def test_the_only_delete_patch_removes_upstreams_cluster_role_binding(self):
        deletes = [yaml.safe_load(p["patch"]) for p in self.kustomization["patches"]
                   if "$patch: delete" in p["patch"]]
        self.assertEqual(deletes, [{"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRoleBinding",
                                    "metadata": {"name": "agent-sandbox-controller"}, "$patch": "delete"}])
        self.assertEqual(len(self.kustomization["patches"]), 3)
        upstream = by_key(docs(MANIFEST))
        self.assertIn(("ClusterRoleBinding", None, "agent-sandbox-controller"), upstream)
        self.assertNotIn(("ClusterRoleBinding", None, "agent-sandbox-controller"), by_key(after_delete_patches()))


class ControllerPlacementTest(unittest.TestCase):
    """The controller runs on the agent pool, never on a control plane or relay-worker-1 (ADR 0050, condition 2)."""

    def test_upstreams_deployment_leaves_placement_to_the_patch(self):
        # So the patch below is the whole placement: a re-vendored release that adds affinity or tolerations fails here.
        (deployment,) = [o for o in docs(MANIFEST) if o["kind"] == "Deployment"]
        self.assertEqual({"nodeSelector", "affinity", "tolerations", "nodeName"} & set(deployment["spec"]["template"]["spec"]),
                         set())

    def test_controller_is_pinned_to_the_agent_pool_like_the_gvisor_class(self):
        patches = [yaml.safe_load(p["patch"]) for p in kustomization()["patches"]]
        (patch,) = [b for b in patches if b["kind"] == "Deployment"]
        self.assertEqual(patch["metadata"], {"name": "agent-sandbox-controller", "namespace": "agent-sandbox-system"})
        self.assertEqual(set(patch["spec"]), {"template"})
        self.assertEqual(set(patch["spec"]["template"]), {"spec"})
        spec = patch["spec"]["template"]["spec"]
        self.assertEqual(spec, {"nodeSelector": {"ailab.io/agent-pool": "true"}, "tolerations": [
            {"key": "dedicated", "operator": "Equal", "value": "agent", "effect": "NoSchedule"}]})
        classes = {d["metadata"]["name"]: d for d in
                   docs(ROOT / "kubernetes/apps/infrastructure/agentforge-runtimeclasses/runtimeclasses.yaml")}
        gvisor = classes["gvisor"]["scheduling"]
        self.assertEqual(gvisor["nodeSelector"]["ailab.io/agent-pool"], spec["nodeSelector"]["ailab.io/agent-pool"])
        self.assertEqual(gvisor["tolerations"], spec["tolerations"])


class ControllerRbacTest(unittest.TestCase):
    """The controller reads cluster-wide and writes only in workbricks-c1-sandbox (ADR 0050, condition 2)."""

    def setUp(self):
        self.objects = by_key(after_delete_patches())

    def role_of(self, binding: dict) -> dict:
        ref = binding["roleRef"]
        namespace = binding["metadata"].get("namespace") if ref["kind"] == "Role" else None
        return self.objects[(ref["kind"], namespace, ref["name"])]

    def bindings(self):
        return [o for (kind, _, _), o in self.objects.items() if kind in ("RoleBinding", "ClusterRoleBinding")]

    def test_read_cluster_role_is_exactly_get_list_watch(self):
        role = self.objects[("ClusterRole", None, "agent-sandbox-controller-read")]
        self.assertEqual(role["rules"], [
            {"apiGroups": [""], "resources": ["pods", "services", "persistentvolumeclaims"],
             "verbs": ["get", "list", "watch"]},
            {"apiGroups": ["agents.x-k8s.io"], "resources": ["sandboxes"], "verbs": ["get", "list", "watch"]},
        ])
        binding = self.objects[("ClusterRoleBinding", None, "agent-sandbox-controller-read")]
        self.assertEqual(binding["subjects"], [CONTROLLER_SA])

    def test_no_cluster_role_binding_grants_a_write_verb(self):
        cluster_bindings = [b for b in self.bindings() if b["kind"] == "ClusterRoleBinding"]
        self.assertEqual([b["metadata"]["name"] for b in cluster_bindings], ["agent-sandbox-controller-read"])
        for binding in cluster_bindings:
            for rule in self.role_of(binding)["rules"]:
                self.assertLessEqual(set(rule["verbs"]), READ_VERBS, (binding["metadata"]["name"], rule))

    def test_upstreams_write_role_is_bound_only_in_the_instance_namespace(self):
        writers = [b for b in self.bindings() if b["roleRef"]["name"] == "agent-sandbox-controller"]
        self.assertEqual([(b["kind"], b["metadata"].get("namespace")) for b in writers], [("RoleBinding", INSTANCES)])
        self.assertEqual(writers[0]["roleRef"], {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole",
                                                 "name": "agent-sandbox-controller"})
        self.assertEqual(writers[0]["subjects"], [CONTROLLER_SA])

    def test_every_write_is_namespaced_to_the_instances_or_leader_election(self):
        for binding in self.bindings():
            self.assertEqual(binding["subjects"], [CONTROLLER_SA], binding["metadata"]["name"])
            if any(set(r["verbs"]) - READ_VERBS for r in self.role_of(binding)["rules"]):
                self.assertEqual(binding["kind"], "RoleBinding", binding["metadata"]["name"])
                self.assertIn((binding["metadata"]["namespace"], binding["roleRef"]["name"]), {
                    (INSTANCES, "agent-sandbox-controller"),
                    ("agent-sandbox-system", "agent-sandbox-controller-leader-election")})

    def test_cluster_wide_reads_cover_every_kind_upstream_lists_or_watches(self):
        # The controller's informers list and watch cluster-wide: a kind upstream's ClusterRole lists or watches
        # that the read role lacks would never sync. Leases are the leader-election Role's, in its own namespace.
        upstream = self.objects[("ClusterRole", None, "agent-sandbox-controller")]["rules"]
        read = self.objects[("ClusterRole", None, "agent-sandbox-controller-read")]["rules"]
        election = self.objects[("Role", "agent-sandbox-system", "agent-sandbox-controller-leader-election")]["rules"]
        listed = sorted({(g, r) for rule in upstream if {"list", "watch"} & set(rule["verbs"])
                         for g in rule["apiGroups"] for r in rule["resources"]})
        self.assertEqual(listed, [("", "persistentvolumeclaims"), ("", "pods"), ("", "services"),
                                  ("agents.x-k8s.io", "sandboxes"), ("coordination.k8s.io", "leases")])
        for group, resource in listed:
            upstream_verbs = {v for rule in upstream if group in rule["apiGroups"] and resource in rule["resources"]
                              for v in rule["verbs"]}
            holder = election if resource == "leases" else read
            needed = upstream_verbs if resource == "leases" else READ_VERBS
            held = {v for rule in holder if group in rule["apiGroups"] and resource in rule["resources"]
                    for v in rule["verbs"]}
            self.assertLessEqual(needed, held, (group, resource))

    def test_leader_election_is_leases_and_events_in_the_controller_namespace(self):
        role = self.objects[("Role", "agent-sandbox-system", "agent-sandbox-controller-leader-election")]
        self.assertEqual(role["rules"], [
            {"apiGroups": ["coordination.k8s.io"], "resources": ["leases"],
             "verbs": ["create", "get", "list", "watch", "update", "patch"]},
            {"apiGroups": ["", "events.k8s.io"], "resources": ["events"], "verbs": ["create", "patch"]},
        ])
        binding = self.objects[("RoleBinding", "agent-sandbox-system", "agent-sandbox-controller-leader-election")]
        self.assertEqual(binding["roleRef"], {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role",
                                              "name": "agent-sandbox-controller-leader-election"})


class AdmissionPoliciesTest(unittest.TestCase):
    """The agent-sandbox-admission tree: the two policies, each with one Deny binding by its own name, both
    prune-disabled, and nothing else (in particular no CRD, so it can be applied before the Sandbox API exists)."""

    def setUp(self):
        self.objects = after_delete_patches(ADMISSION)

    def test_admission_tree_is_the_two_policies_and_their_bindings_only(self):
        self.assertEqual(kustomization(ADMISSION)["resources"],
                         ["placement-policy.yaml", "no-volume-sources-policy.yaml"])
        self.assertEqual(sorted(p.name for p in ADMISSION.iterdir()),
                         ["kustomization.yaml", "no-volume-sources-policy.yaml", "placement-policy.yaml"])
        self.assertEqual(sorted((o["kind"], o["metadata"]["name"]) for o in self.objects), [
            ("ValidatingAdmissionPolicy", "agent-sandbox-no-volume-sources"),
            ("ValidatingAdmissionPolicy", "agent-sandbox-placement"),
            ("ValidatingAdmissionPolicyBinding", "agent-sandbox-no-volume-sources"),
            ("ValidatingAdmissionPolicyBinding", "agent-sandbox-placement"),
        ])

    def test_each_policy_has_exactly_one_deny_binding_naming_it(self):
        policies = [o for o in self.objects if o["kind"] == "ValidatingAdmissionPolicy"]
        bindings = [o for o in self.objects if o["kind"] == "ValidatingAdmissionPolicyBinding"]
        self.assertEqual(sorted(p["metadata"]["name"] for p in policies),
                         ["agent-sandbox-no-volume-sources", "agent-sandbox-placement"])
        for policy in policies:
            name = policy["metadata"]["name"]
            self.assertEqual(policy["spec"]["failurePolicy"], "Fail", name)
            (binding,) = [b for b in bindings if b["spec"]["policyName"] == name]
            self.assertEqual(binding["metadata"]["name"], name)
            self.assertEqual(binding["spec"], {"policyName": name, "validationActions": ["Deny"]})
        self.assertEqual(len(bindings), len(policies))

    def test_policies_and_bindings_are_prune_disabled(self):
        for obj in self.objects:
            if obj["kind"] in ("ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding"):
                self.assertEqual(obj["metadata"].get("annotations"), PRUNE_DISABLED, obj["metadata"]["name"])


class PlacementPolicyTest(unittest.TestCase):
    def setUp(self):
        self.objects = {o["kind"]: o for o in docs(ADMISSION / "placement-policy.yaml")}

    def test_policy_matches_sandbox_writes_and_denies(self):
        policy = self.objects["ValidatingAdmissionPolicy"]
        self.assertEqual(policy["spec"]["failurePolicy"], "Fail")
        self.assertEqual(policy["spec"]["matchConstraints"], {"resourceRules": [
            {"apiGroups": ["agents.x-k8s.io"], "apiVersions": ["*"], "operations": ["CREATE", "UPDATE"],
             "resources": ["sandboxes"]}]})
        binding = self.objects["ValidatingAdmissionPolicyBinding"]
        self.assertEqual(binding["spec"]["policyName"], policy["metadata"]["name"])
        self.assertEqual(binding["spec"], {"policyName": "agent-sandbox-placement", "validationActions": ["Deny"]})

    def test_policy_expressions_are_exactly_these(self):
        expressions = [v["expression"] for v in self.objects["ValidatingAdmissionPolicy"]["spec"]["validations"]]
        self.assertEqual(expressions, [
            "request.namespace == 'workbricks-c1-sandbox'",
            "has(object.spec.podTemplate) && has(object.spec.podTemplate.spec) && "
            "has(object.spec.podTemplate.spec.runtimeClassName) && "
            "object.spec.podTemplate.spec.runtimeClassName == 'gvisor'",
            "!has(object.spec.podTemplate) || !has(object.spec.podTemplate.spec) || "
            "!has(object.spec.podTemplate.spec.nodeName)",
            "!has(object.spec.volumeClaimTemplates) || "
            "object.spec.volumeClaimTemplates.all(t, !has(t.spec) || "
            "(!has(t.spec.dataSource) && !has(t.spec.dataSourceRef)))",
            "!has(object.spec.podTemplate) || !has(object.spec.podTemplate.spec) || "
            "!has(object.spec.podTemplate.spec.volumes) || "
            "object.spec.podTemplate.spec.volumes.all(v, !has(v.ephemeral) || "
            "!has(v.ephemeral.volumeClaimTemplate) || !has(v.ephemeral.volumeClaimTemplate.spec) || "
            "(!has(v.ephemeral.volumeClaimTemplate.spec.dataSource) && "
            "!has(v.ephemeral.volumeClaimTemplate.spec.dataSourceRef)))",
        ])

    def test_the_volume_fields_it_reads_exist_in_the_vendored_crd(self):
        (crd,) = [o for o in docs(MANIFEST) if o["kind"] == "CustomResourceDefinition"]
        (version,) = [v for v in crd["spec"]["versions"] if v["name"] == "v1beta1"]
        spec = version["schema"]["openAPIV3Schema"]["properties"]["spec"]["properties"]
        template = spec["volumeClaimTemplates"]["items"]["properties"]["spec"]["properties"]
        ephemeral = (spec["podTemplate"]["properties"]["spec"]["properties"]["volumes"]["items"]["properties"]
                     ["ephemeral"]["properties"]["volumeClaimTemplate"]["properties"]["spec"]["properties"])
        for fields in (template, ephemeral):
            self.assertLessEqual({"dataSource", "dataSourceRef"}, set(fields))


    def test_gvisor_class_keeps_pods_on_the_sandbox_runtime_nodes(self):
        classes = {d["metadata"]["name"]: d for d in
                   docs(ROOT / "kubernetes/apps/infrastructure/agentforge-runtimeclasses/runtimeclasses.yaml")}
        scheduling = classes["gvisor"]["scheduling"]
        # extensions.talos.dev/gvisor: the gVisor hold (ailab#2700), a build on test_gvisor_holds.FIXED_GVISOR_BUILDS
        # only; the other two keys are unchanged.
        selector = dict(scheduling["nodeSelector"])
        self.assertIn(selector.pop(GVISOR_LABEL, None), FIXED_GVISOR_BUILDS)
        self.assertEqual(selector, {"ailab.io/agent-pool": "true", "ailab.io/runtime-gvisor": "true"})
        self.assertEqual(scheduling["tolerations"], [
            {"key": "dedicated", "operator": "Equal", "value": "agent", "effect": "NoSchedule"}])

    def test_the_instance_namespace_enforces_pod_security_restricted(self):
        # Host-level pod fields (hostPath, hostNetwork, hostPID, hostIPC, privileged, host ports, added
        # capabilities) are refused where the controller creates the Sandbox's Pod: workbricks-c1-sandbox enforces
        # Pod Security `restricted` (OR-5). The policy does not repeat that; this pins the label it relies on.
        operator = ROOT / "kubernetes/apps/infrastructure/workbricks-c1-operator"
        self.assertIn("namespaces.yaml", kustomization(operator)["resources"])
        (namespace,) = [d for d in docs(operator / "namespaces.yaml")
                        if d["kind"] == "Namespace" and d["metadata"]["name"] == INSTANCES]
        labels = namespace["metadata"]["labels"]
        for mode in ("enforce", "warn", "audit"):
            self.assertEqual(labels.get(f"pod-security.kubernetes.io/{mode}"), "restricted", mode)
        self.assertNotIn("pod-security.kubernetes.io/enforce-version", labels)


class NoVolumeSourcesPolicyTest(unittest.TestCase):
    """No PVC in workbricks-c1-sandbox is a clone or a snapshot restore (ADR 0050, condition 1)."""

    def setUp(self):
        self.objects = {o["kind"]: o for o in docs(ADMISSION / "no-volume-sources-policy.yaml")}

    def test_policy_matches_pvc_writes_in_the_instance_namespace(self):
        policy = self.objects["ValidatingAdmissionPolicy"]
        self.assertEqual(policy["metadata"]["name"], "agent-sandbox-no-volume-sources")
        self.assertEqual(policy["spec"]["failurePolicy"], "Fail")
        self.assertEqual(policy["spec"]["matchConstraints"], {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": INSTANCES}},
            "resourceRules": [{"apiGroups": [""], "apiVersions": ["v1"], "operations": ["CREATE", "UPDATE"],
                               "resources": ["persistentvolumeclaims"]}]})
        binding = self.objects["ValidatingAdmissionPolicyBinding"]
        self.assertEqual(binding["spec"]["policyName"], policy["metadata"]["name"])
        self.assertEqual(binding["spec"], {"policyName": "agent-sandbox-no-volume-sources",
                                           "validationActions": ["Deny"]})

    def test_policy_expression_is_exactly_no_data_source(self):
        validations = self.objects["ValidatingAdmissionPolicy"]["spec"]["validations"]
        self.assertEqual([v["expression"] for v in validations],
                         ["!has(object.spec.dataSource) && !has(object.spec.dataSourceRef)"])
        self.assertIn("ADR 0050", validations[0]["message"])


class UnitTest(unittest.TestCase):
    def test_flux_unit_applies_the_tree_once_unsuspended(self):
        unit = yaml.safe_load(UNIT.read_text(encoding="utf-8"))
        self.assertEqual(unit["kind"], "Kustomization")
        self.assertEqual(unit["spec"]["path"], "./kubernetes/apps/infrastructure/agent-sandbox")
        self.assertEqual(unit["spec"]["sourceRef"], {"kind": "GitRepository", "name": "flux-system"})
        self.assertIs(unit["spec"]["prune"], True)
        self.assertIs(unit["spec"]["wait"], True)
        # Unsuspended in a reviewed PR once the operator had restarted zot and seen the pinned digest through the
        # mirror (ADR 0050, Rollout, steps 3 to 5); the unit keeps the commands that showed it.
        self.assertIs(unit["spec"]["suspend"], False)
        text = UNIT.read_text(encoding="utf-8")
        self.assertIn("just registry -e registry_zot_config_allow_restart=true", text)
        self.assertIn(f"https://registry.chifor.me/v2/agent-sandbox/agent-sandbox-controller/manifests/{DIGEST}", text)

    def test_flux_unit_waits_for_the_admission_unit(self):
        unit = yaml.safe_load(UNIT.read_text(encoding="utf-8"))
        admission = yaml.safe_load(ADMISSION_UNIT.read_text(encoding="utf-8"))
        self.assertEqual(unit["spec"]["dependsOn"][0], {"name": admission["metadata"]["name"]})
        self.assertEqual(unit["spec"]["dependsOn"], [{"name": "agent-sandbox-admission"},
                                                     {"name": "workbricks-c1-operator"}])

    def test_flux_unit_waits_for_the_unit_that_owns_the_instance_namespace(self):
        # The controller's write RoleBinding is in workbricks-c1-sandbox, which workbricks-c1-operator creates.
        operator = yaml.safe_load((ROOT / "kubernetes/apps/clusters/ai/workbricks-c1-operator.yaml").read_text(
            encoding="utf-8"))
        self.assertEqual(operator["metadata"]["name"], "workbricks-c1-operator")
        tree = ROOT / operator["spec"]["path"]
        namespaces = [d["metadata"]["name"] for d in docs(tree / "namespaces.yaml") if d["kind"] == "Namespace"]
        self.assertIn(INSTANCES, namespaces)
        self.assertIn({"name": operator["metadata"]["name"]},
                      yaml.safe_load(UNIT.read_text(encoding="utf-8"))["spec"]["dependsOn"])
        bindings = [o for o in after_delete_patches() if o["kind"] == "RoleBinding"]
        self.assertIn(INSTANCES, {b["metadata"]["namespace"] for b in bindings})

    def test_admission_unit_applies_its_tree_unsuspended(self):
        admission = yaml.safe_load(ADMISSION_UNIT.read_text(encoding="utf-8"))
        self.assertEqual(admission["kind"], "Kustomization")
        self.assertEqual(admission["metadata"], {"name": "agent-sandbox-admission", "namespace": "flux-system"})
        self.assertEqual(admission["spec"]["path"], "./kubernetes/apps/infrastructure/agent-sandbox-admission")
        self.assertEqual(admission["spec"]["sourceRef"], {"kind": "GitRepository", "name": "flux-system"})
        self.assertIs(admission["spec"]["prune"], True)
        self.assertIs(admission["spec"]["wait"], True)
        # Applied at once (it must be Ready before agent-sandbox can reconcile), and never waits on another unit.
        self.assertNotIn("suspend", admission["spec"])
        self.assertNotIn("dependsOn", admission["spec"])

    def test_the_leftover_half_manifest_is_gone(self):
        self.assertFalse((TREE / "agent-sandbox-v1.0.0.yaml").exists())


if __name__ == "__main__":
    unittest.main()
