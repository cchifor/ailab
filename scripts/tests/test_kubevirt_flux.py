#!/usr/bin/env python3
"""KubeVirt v1.9.1 through Flux, for the relay-worker pool only (ADR 0049). Offline: no cluster, no network.

Subjects: kubernetes/apps/infrastructure/kubevirt (the vendored operator manifest, its patch, the namespace's egress
policy), kubernetes/apps/infrastructure/kubevirt-config (the vendored KubeVirt CR and its patch), and the Flux file
kubernetes/apps/clusters/ai/kubevirt.yaml.

The tests re-apply the JSON 6902 patches in Python (only the ops the files use: add, replace, test, remove) to the
vendored upstream files and check the result: pins, placement, the PodDisruptionBudget premise, the feature surface,
the RBAC aggregation, the egress policy and the Flux wiring. What only a live cluster can show is checked after the
install by scripts/kubevirt-acceptance.py (scripts/tests/test_kubevirt_acceptance.py). The python render refuses any kustomization field it does not model, so it
cannot silently diverge from `kustomize build`, which CI's manifest lint runs over the same trees.

    python3 -m unittest discover -s scripts/tests -p "test_kubevirt_flux.py" -v
"""
from __future__ import annotations

import copy
import hashlib
import json
import pathlib
import re
import sys
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "tests"))
from relay_kubevirt_spike import operator_bundle  # noqa: E402
import test_manifest_paths  # noqa: E402

PINS = json.loads((ROOT / "docs/relay-workers/runtime-pins.json").read_text(encoding="utf-8"))["kubevirt"]
OPERATOR = ROOT / "kubernetes/apps/infrastructure/kubevirt"
CONFIG = ROOT / "kubernetes/apps/infrastructure/kubevirt-config"
FLUX = ROOT / "kubernetes/apps/clusters/ai/kubevirt.yaml"
MIRROR, UPSTREAM = "registry.chifor.me/", "quay.io/"
MIRRORED_DIGEST = re.compile(r"^registry\.chifor\.me/kubevirt/[a-z0-9-]+@sha256:[0-9a-f]{64}$")

POOL, AGENT = "ailab.io/relay-worker-pool", "ailab.io/agent-pool"
CP = "node-role.kubernetes.io/control-plane"
POOL_TOLERATION = {"key": "dedicated", "operator": "Equal", "value": "relay-worker", "effect": "NoSchedule"}
CP_TOLERATION = {"key": CP, "operator": "Exists", "effect": "NoSchedule"}
# The control-plane nodes, never the pool or an agent node: one term, every condition must hold.
CONTROL_PLANE_TERM = [{"key": POOL, "operator": "NotIn", "values": ["true"]},
                      {"key": AGENT, "operator": "NotIn", "values": ["true"]},
                      {"key": CP, "operator": "Exists"}]
POOL_TERM = [{"key": POOL, "operator": "In", "values": ["true"]},
             {"key": AGENT, "operator": "NotIn", "values": ["true"]},
             {"key": CP, "operator": "DoesNotExist"}]

# Every Beta gate of v1.9.1: the `State: Beta` registrations in pkg/virt-config/featuregate/active.go at the v1.9.1 tag,
# commit c3d19093f9c7b843b3879b18dc088911c081c39e (file SHA-256 1e4b3dec840c86b29df562f7c831fec5d09dee1dcf38534038d43f4867c4a335,
# also in runtime-pins.json kubevirt.spike_bundle.source_facts.feature_gates). Beta is ON unless listed in
# disabledFeatureGates (featuregate/feature-gates.go IsEnabled). A new KubeVirt version means re-reading that file.
BETA_GATES = {
    "DeclarativeHotplugVolumes", "ExternalNetResourceInjection", "GPUsWithDRA", "HostDevicesWithDRA", "ImageVolume",
    "KubevirtSeccompProfile", "LibvirtHooksServerAndClient", "NodeRestriction", "OptOutRoleAggregation", "PasstBinding",
    "PodSecondaryInterfaceNamingUpgrade", "RebootPolicy", "Snapshot", "Template", "VmiMemoryOverheadReport",
    "WorkloadEncryptionSEV",
}
# The Beta gates this install keeps on, each justified in kubevirt-cr-patch.yaml.
KEPT_BETA_GATES = {"NodeRestriction", "OptOutRoleAggregation"}
VM_KINDS = {"VirtualMachine", "VirtualMachineInstance", "VirtualMachineInstanceReplicaSet", "VirtualMachinePool",
            "VirtualMachineInstanceMigration", "DataVolume", "VirtualMachineExport"}
PRUNE_DISABLED = {"kustomize.toolkit.fluxcd.io/prune": "disabled"}


def sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_docs(path: pathlib.Path) -> list:
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


def _pointer(path: str) -> list[str]:
    if not path.startswith("/"):
        raise AssertionError(f"not a JSON pointer: {path}")
    return [p.replace("~1", "/").replace("~0", "~") for p in path[1:].split("/")]


def json_patch(doc, ops):
    """RFC 6902 add/replace/test/remove, the only ops the KubeVirt patches use. A failed test raises, as in kustomize."""
    doc = copy.deepcopy(doc)
    for op in ops:
        kind, parts = op["op"], _pointer(op["path"])
        if not ((kind in ("add", "replace", "test") and set(op) == {"op", "path", "value"})
                or (kind == "remove" and set(op) == {"op", "path"})):
            raise AssertionError(f"unsupported patch op {op}")
        parent = doc
        for p in parts[:-1]:
            parent = parent[int(p)] if isinstance(parent, list) else parent[p]
        last = parts[-1]
        if kind == "remove":
            del parent[int(last) if isinstance(parent, list) else last]  # KeyError/IndexError: missing, as in RFC 6902
            continue
        if isinstance(parent, list):
            if kind == "add":
                if last == "-":
                    parent.append(copy.deepcopy(op["value"]))
                else:
                    parent.insert(int(last), copy.deepcopy(op["value"]))
                continue
            current = parent[int(last)]
        else:
            if kind == "add":
                parent[last] = copy.deepcopy(op["value"])
                continue
            current = parent[last]  # KeyError: replace/test of a missing member fails, as in RFC 6902
        if kind == "test":
            if current != op["value"]:
                raise AssertionError(f"patch test failed at {op['path']}: {current!r} != {op['value']!r}")
        elif isinstance(parent, list):
            parent[int(last)] = copy.deepcopy(op["value"])
        else:
            parent[last] = copy.deepcopy(op["value"])
    return doc


def _gvk(doc: dict) -> tuple[str, str]:
    group, _, version = doc["apiVersion"].rpartition("/")
    return group, version


def _targets(docs: list, target: dict) -> list[int]:
    if not set(target) <= {"group", "version", "kind", "name", "namespace"}:
        raise AssertionError(f"unmodelled patch target {target}")
    hits = []
    for i, d in enumerate(docs):
        group, version = _gvk(d)
        meta = d.get("metadata", {})
        want = {"group": group, "version": version, "kind": d["kind"], "name": meta.get("name"),
                "namespace": meta.get("namespace")}
        if all(want[k] == v for k, v in target.items()):
            hits.append(i)
    return hits


def render(directory: pathlib.Path) -> list:
    """What `kustomize build` produces for these two trees (resources + JSON 6902 + annotation-only patches)."""
    kz = yaml.safe_load((directory / "kustomization.yaml").read_text(encoding="utf-8"))
    if not set(kz) <= {"apiVersion", "kind", "resources", "patches"}:
        raise AssertionError(f"{directory}: kustomization field this render does not model: {sorted(kz)}")
    docs = []
    for resource in kz["resources"]:
        docs += load_docs(directory / resource)
    for patch in kz.get("patches", []):
        if set(patch) == {"path", "target"}:
            ops = yaml.safe_load((directory / patch["path"]).read_text(encoding="utf-8"))
            if not isinstance(ops, list):
                raise AssertionError(f"{patch['path']}: not a JSON 6902 patch")
            (hit,) = _targets(docs, patch["target"])
            docs[hit] = json_patch(docs[hit], ops)
        elif set(patch) == {"patch"}:
            smp = yaml.safe_load(patch["patch"])
            if set(smp) != {"apiVersion", "kind", "metadata"} or set(smp["metadata"]) != {"name", "annotations"}:
                raise AssertionError(f"inline patch is not annotation-only: {smp}")
            group, version = _gvk(smp)
            (hit,) = _targets(docs, {"group": group, "version": version, "kind": smp["kind"],
                                     "name": smp["metadata"]["name"]})
            docs[hit].setdefault("metadata", {}).setdefault("annotations", {}).update(smp["metadata"]["annotations"])
        else:
            raise AssertionError(f"unmodelled patch entry {patch}")
    return docs


def one(docs: list, kind: str, name: str) -> dict:
    (doc,) = [d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name]
    return doc


def walk(value, key: str):
    """Every value stored under `key`, anywhere in a document."""
    if isinstance(value, dict):
        for k, v in value.items():
            if k == key:
                yield v
            yield from walk(v, key)
    elif isinstance(value, list):
        for v in value:
            yield from walk(v, key)


OPERATOR_DOCS = render(OPERATOR)
CONFIG_DOCS = render(CONFIG)
# Every object that can run a pod or name an image: the CRD's schema has `image` and `tolerations` properties too.
WORKLOAD_DOCS = [d for d in OPERATOR_DOCS + CONFIG_DOCS if d["kind"] != "CustomResourceDefinition"]
(CR,) = CONFIG_DOCS
DEPLOYMENT = one(OPERATOR_DOCS, "Deployment", "virt-operator")
OPERATOR_POD = DEPLOYMENT["spec"]["template"]["spec"]
CONFIGURATION = CR["spec"]["configuration"]
DEV = CONFIGURATION["developerConfiguration"]


class VendoredUpstreamTest(unittest.TestCase):
    def test_bytes_match_the_pins(self):
        sources = {s["file"]: s["sha256"] for s in PINS["spike_bundle"]["sources"]}
        for path, name, spike_name in ((OPERATOR / "upstream/kubevirt-operator.yaml", "kubevirt-operator.yaml",
                                        "kubevirt-operator-v1.9.1.yaml"),
                                       (CONFIG / "upstream/kubevirt-cr.yaml", "kubevirt-cr.yaml",
                                        "kubevirt-cr-v1.9.1.yaml")):
            with self.subTest(name):
                self.assertEqual(sha256(path), PINS["upstream_manifests"][name])
                self.assertEqual(sha256(path), sources[spike_name], "the same bytes the spike qualified")
                self.assertNotIn(b"\r", path.read_bytes(), "LF only, or the hash moves")

    def test_upstream_directories_hold_only_the_assets(self):
        self.assertEqual(sorted(p.name for p in (OPERATOR / "upstream").iterdir()), ["kubevirt-operator.yaml"])
        self.assertEqual(sorted(p.name for p in (CONFIG / "upstream").iterdir()), ["kubevirt-cr.yaml"])
        self.assertEqual(PINS["version"], "v1.9.1")

    def test_operator_tree_is_upstream_plus_the_egress_policies(self):
        kinds = {(d["kind"], d["metadata"]["name"]) for d in OPERATOR_DOCS}
        self.assertEqual(kinds, operator_bundle.EXPECTED | {("CiliumNetworkPolicy", "kubevirt-egress"),
                                                            ("CiliumNetworkPolicy", "kubevirt-virt-api-to-launchers")})
        self.assertEqual(len(OPERATOR_DOCS), len(kinds))

    def test_only_the_operator_deployment_and_two_annotations_differ_from_upstream(self):
        upstream = {(d["kind"], d["metadata"]["name"]): d for d in load_docs(OPERATOR / "upstream/kubevirt-operator.yaml")}
        for doc in OPERATOR_DOCS:
            key = (doc["kind"], doc["metadata"]["name"])
            if doc["kind"] in ("CiliumNetworkPolicy", "Deployment"):
                continue
            with self.subTest(key):
                if key in (("CustomResourceDefinition", "kubevirts.kubevirt.io"), ("Namespace", "kubevirt")):
                    stripped = copy.deepcopy(doc)
                    self.assertEqual(stripped["metadata"].pop("annotations"), PRUNE_DISABLED)
                    self.assertEqual(stripped, upstream[key])
                elif key == ("ClusterRole", "kubevirt.io:operator"):
                    # The one RBAC change (operator-clusterrole-patch.yaml): the aggregate-to-admin label, nothing else.
                    restored = copy.deepcopy(doc)
                    restored["metadata"]["labels"]["rbac.authorization.k8s.io/aggregate-to-admin"] = "true"
                    self.assertEqual(restored, upstream[key])
                    self.assertEqual(doc["metadata"]["labels"], {"operator.kubevirt.io": ""})
                else:
                    self.assertEqual(doc, upstream[key], "upstream RBAC, PriorityClass and SA stay unchanged")

    def test_no_vendored_cluster_role_aggregates_into_a_default_role(self):
        # roleAggregationStrategy Manual covers the roles virt-operator creates; this covers the ones git applies.
        roles = [d for d in OPERATOR_DOCS if d["kind"] == "ClusterRole"]
        self.assertEqual({r["metadata"]["name"] for r in roles}, {"kubevirt.io:operator", "kubevirt-operator"})
        for role in roles:
            with self.subTest(role["metadata"]["name"]):
                labels = role["metadata"].get("labels") or {}
                self.assertFalse([k for k in labels if k.startswith("rbac.authorization.k8s.io/aggregate-to-")])
                self.assertNotIn("aggregationRule", role)

    def test_cr_matches_the_pinned_crd_schema(self):
        operator_bundle.check_cr_schema(OPERATOR_DOCS, CR)

    def test_this_creates_no_vm(self):
        for doc in OPERATOR_DOCS + CONFIG_DOCS:
            self.assertNotIn(doc["kind"], VM_KINDS)
        self.assertEqual((CR["kind"], CR["metadata"]["name"], CR["metadata"]["namespace"]),
                         ("KubeVirt", "kubevirt", "kubevirt"))


class ImagePinsTest(unittest.TestCase):
    def test_every_component_is_the_qualified_digest_through_the_mirror(self):
        (container,) = OPERATOR_POD["containers"]
        operator_image = MIRROR + PINS["operator_image"].removeprefix(UPSTREAM)
        self.assertEqual(container["image"], operator_image)
        env = {e["name"]: e for e in container["env"]}
        self.assertEqual([e["name"] for e in container["env"]],
                         ["VIRT_OPERATOR_IMAGE", "WATCH_NAMESPACE", "KUBEVIRT_VERSION",
                          *operator_bundle.REQUIRED_ENVS[1:]])
        components = {c["env"]: c["image"] for c in PINS["spike_bundle"]["components"]}
        self.assertEqual(set(components), set(operator_bundle.REQUIRED_ENVS))
        for name, image in components.items():
            with self.subTest(name):
                self.assertTrue(image.startswith(UPSTREAM + "kubevirt/"), image)
                self.assertEqual(env[name]["value"], MIRROR + image.removeprefix(UPSTREAM))
                self.assertRegex(env[name]["value"], MIRRORED_DIGEST)
        self.assertEqual(env["VIRT_OPERATOR_IMAGE"]["value"], operator_image)
        self.assertEqual(env["KUBEVIRT_VERSION"], {"name": "KUBEVIRT_VERSION", "value": PINS["version"]})
        self.assertEqual(env["WATCH_NAMESPACE"]["valueFrom"],
                         {"fieldRef": {"fieldPath": "metadata.annotations['olm.targetNamespaces']"}})

    def test_no_image_reference_is_a_tag_or_upstream(self):
        self.assertTrue(list(walk(DEPLOYMENT, "image")))
        for doc in WORKLOAD_DOCS:
            for image in walk(doc, "image"):
                self.assertRegex(image, MIRRORED_DIGEST)
        for e in OPERATOR_POD["containers"][0]["env"]:
            if e["name"].endswith("_IMAGE"):
                self.assertRegex(e["value"], MIRRORED_DIGEST)
        for field in ("imageRegistry", "imageTag", "imagePullSecrets", "productVersion"):
            self.assertNotIn(field, CR["spec"], f"spec.{field} would override the per-component digests")


class PlacementTest(unittest.TestCase):
    def test_virt_operator_runs_on_control_plane_nodes_only(self):
        self.assertEqual(DEPLOYMENT["spec"]["replicas"], 2)
        affinity = OPERATOR_POD["affinity"]
        self.assertEqual(affinity["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"],
                         {"nodeSelectorTerms": [{"matchExpressions": CONTROL_PLANE_TERM}]})
        self.assertEqual(OPERATOR_POD["nodeSelector"], {"kubernetes.io/os": "linux", CP: ""})
        # pod-template-hash: a rolling update's surge pod is not repelled by the old revision's pods.
        self.assertEqual(affinity["podAntiAffinity"],
                         {"requiredDuringSchedulingIgnoredDuringExecution": [
                             {"labelSelector": {"matchLabels": {"kubevirt.io": "virt-operator"}},
                              "matchLabelKeys": ["pod-template-hash"],
                              "topologyKey": "kubernetes.io/hostname"}]})
        self.assertEqual(set(affinity), {"nodeAffinity", "podAntiAffinity"})
        self.assertNotIn("dedicated", {t.get("key") for t in OPERATOR_POD["tolerations"]})

    def test_infra_runs_one_replica_per_control_plane_node(self):
        infra = CR["spec"]["infra"]
        # Three control-plane nodes (talos-cp1..3, .41-.43), three replicas: every node holds the images, and a
        # displaced replica waits for its node instead of pulling through zot elsewhere.
        self.assertEqual(infra["replicas"], 3)
        placement = infra["nodePlacement"]
        self.assertEqual(set(placement), {"nodeSelector", "affinity", "tolerations"})
        self.assertEqual(placement["nodeSelector"], {CP: ""})
        self.assertEqual(placement["tolerations"], [CP_TOLERATION])
        self.assertEqual(placement["affinity"]["nodeAffinity"],
                         {"requiredDuringSchedulingIgnoredDuringExecution":
                          {"nodeSelectorTerms": [{"matchExpressions": CONTROL_PLANE_TERM}]}})
        (term,) = placement["affinity"]["podAntiAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
        self.assertEqual(set(placement["affinity"]), {"nodeAffinity", "podAntiAffinity"})
        self.assertEqual(term["topologyKey"], "kubernetes.io/hostname")
        # One term for all infra Deployments: spread each Deployment's own pods (the incoming pod's kubevirt.io
        # value), not all nine pods, which three control-plane nodes cannot hold one per node. pod-template-hash: only
        # one ReplicaSet revision's pods repel each other, or with three replicas on three nodes every rolling update
        # would deadlock (the surge pod fits no node; maxUnavailable 25% of 3 rounds down to 0).
        self.assertEqual(term["matchLabelKeys"], ["kubevirt.io", "pod-template-hash"])
        self.assertEqual(term["labelSelector"], {"matchLabels": {"app.kubernetes.io/managed-by": "virt-operator"}})
        self.assertFalse(set(term["labelSelector"]["matchLabels"]) & set(term["matchLabelKeys"]),
                         "Kubernetes refuses a key in both labelSelector and matchLabelKeys")

    def test_virt_api_pdb_is_the_operators_own(self):
        """The static part only: the premise in git. virt-operator creates <deployment>-pdb with minAvailable =
        replicas - 1 (v1.9.1 generate/components/deployments.go, pinned in runtime-pins.json), so 3 replicas give
        virt-api-pdb minAvailable 2, and git must not add a second PDB. The live PDB (its minAvailable, that it allows a
        disruption, that it is the only one) is checked after the install by scripts/kubevirt-acceptance.py."""
        sources = {s["file"]: s for s in PINS["spike_bundle"]["sources"]}
        self.assertIn("kubevirt-deployments.go", sources)
        self.assertEqual(CR["spec"]["infra"]["replicas"] - 1, 2, "one control-plane drain at a time")
        # A second PDB over the virt-api pods would make every eviction of one fail.
        for path in sorted((ROOT / "kubernetes").rglob("*.yaml")):
            text = path.read_text(encoding="utf-8", errors="replace")
            if not re.search(r"^kind:\s*PodDisruptionBudget\b", text, re.M):
                continue
            for doc in yaml.safe_load_all(text):
                if isinstance(doc, dict) and doc.get("kind") == "PodDisruptionBudget":
                    self.assertNotIn("kubevirt", json.dumps(doc.get("spec", {})),
                                     f"{path.relative_to(ROOT)}: a PodDisruptionBudget for KubeVirt pods in git")
                    self.assertNotEqual(doc.get("metadata", {}).get("namespace"), "kubevirt", path.name)

    def test_virt_handler_runs_on_the_relay_worker_pool_only(self):
        placement = CR["spec"]["workloads"]["nodePlacement"]
        self.assertEqual(set(CR["spec"]["workloads"]), {"nodePlacement"})
        self.assertEqual(placement["nodeSelector"], {POOL: "true"})
        self.assertEqual(placement["tolerations"], [POOL_TOLERATION])
        self.assertEqual(placement["affinity"],
                         {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution":
                                           {"nodeSelectorTerms": [{"matchExpressions": POOL_TERM}]}}})
        # Every VM's launcher pod: the pool only, whatever the VM spec says.
        self.assertEqual(DEV["nodeSelectors"], {POOL: "true"})

    def test_nothing_schedules_on_the_agent_nodes(self):
        self.assertEqual(len([t for d in WORKLOAD_DOCS for t in walk(d, "tolerations")]), 3, "operator, infra, workloads")
        for doc in WORKLOAD_DOCS:
            for tolerations in walk(doc, "tolerations"):
                for t in tolerations:
                    with self.subTest(doc=doc["metadata"]["name"], toleration=t):
                        self.assertTrue(t.get("key"), "a key-less toleration tolerates every taint")
                        self.assertNotEqual((t.get("key"), t.get("value")), ("dedicated", "agent"))
                        if t.get("key") == "dedicated":
                            self.assertEqual(t, POOL_TOLERATION)
        # Each placement that admits a node also requires that it is not an agent node.
        for terms in [OPERATOR_POD["affinity"]["nodeAffinity"], CR["spec"]["infra"]["nodePlacement"]["affinity"]
                      ["nodeAffinity"], CR["spec"]["workloads"]["nodePlacement"]["affinity"]["nodeAffinity"]]:
            for term in terms["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]:
                self.assertIn({"key": AGENT, "operator": "NotIn", "values": ["true"]}, term["matchExpressions"])
        # The agent nodes are labelled out of the pool by value, the pool node into it (IaC).
        labels = (ROOT / "kubernetes/infra/agent-nodes/node-labels.tf").read_text(encoding="utf-8")
        block = re.search(r'resource "kubernetes_labels" "agent_pool" \{(.*?)\n\}', labels, re.S).group(1)
        self.assertRegex(block, r'"ailab\.io/relay-worker-pool"\s*=\s*"false"')
        self.assertRegex(block, r'"ailab\.io/agent-pool"\s*=\s*"true"')
        worker = (ROOT / "kubernetes/infra/agent-nodes/machine-config/relay-worker.yaml.tftpl").read_text()
        self.assertIn('ailab.io/relay-worker-pool: "true"', worker)
        self.assertNotIn("ailab.io/agent-pool", worker)


class FeatureSurfaceTest(unittest.TestCase):
    def test_no_feature_gate_is_enabled(self):
        self.assertEqual(DEV["featureGates"], [])

    def test_every_beta_gate_is_disabled_or_justified(self):
        disabled = DEV["disabledFeatureGates"]
        self.assertEqual(disabled, sorted(disabled))
        self.assertEqual(len(disabled), len(set(disabled)))
        self.assertEqual(set(disabled) | KEPT_BETA_GATES, BETA_GATES)
        self.assertFalse(set(disabled) & KEPT_BETA_GATES)
        self.assertLessEqual(set(operator_bundle.DISABLED_GATES), set(disabled), "the spike's own four stay off")
        text = (CONFIG / "kubevirt-cr-patch.yaml").read_text(encoding="utf-8")
        for gate in sorted(BETA_GATES):
            self.assertRegex(text, rf"#.*\b{gate}\b", f"{gate}: no reason recorded in the patch")

    def test_hardware_kvm_and_no_passthrough(self):
        self.assertNotIn("useEmulation", DEV)
        self.assertEqual(set(DEV), {"featureGates", "disabledFeatureGates", "nodeSelectors"})
        for field in ("permittedHostDevices", "mediatedDevicesConfiguration", "ksmConfiguration"):
            self.assertNotIn(field, CONFIGURATION)
        self.assertEqual(CR["spec"]["customizeComponents"], {})
        self.assertEqual(CONFIGURATION["network"],
                         {"defaultNetworkInterface": "masquerade", "permitBridgeInterfaceOnPodNetwork": False})

    def test_reviewed_cluster_settings(self):
        self.assertEqual(CONFIGURATION["evictionStrategy"], "None")
        self.assertEqual(CONFIGURATION["roleAggregationStrategy"], "Manual")
        self.assertIn("OptOutRoleAggregation", KEPT_BETA_GATES, "Manual needs this gate on")
        self.assertEqual(CONFIGURATION["commonInstancetypesDeployment"], {"enabled": False})
        self.assertEqual(CR["spec"]["uninstallStrategy"], "BlockUninstallIfWorkloadsExist")
        self.assertEqual(set(CONFIGURATION), {"developerConfiguration", "imagePullPolicy", "evictionStrategy",
                                              "roleAggregationStrategy", "network", "commonInstancetypesDeployment"})
        self.assertEqual(set(CR["spec"]), {"certificateRotateStrategy", "configuration", "customizeComponents",
                                           "imagePullPolicy", "workloadUpdateStrategy", "infra", "workloads",
                                           "uninstallStrategy"})


class EgressPolicyTest(unittest.TestCase):
    def setUp(self):
        self.policies = {d["metadata"]["name"]: d for d in OPERATOR_DOCS if d["kind"] == "CiliumNetworkPolicy"}

    def test_default_deny_egress_for_the_whole_namespace(self):
        policy = self.policies["kubevirt-egress"]
        self.assertEqual(policy["apiVersion"], "cilium.io/v2")
        self.assertEqual(policy["metadata"]["namespace"], "kubevirt")
        self.assertEqual(policy["spec"]["endpointSelector"], {})
        self.assertEqual(policy["spec"]["egress"], [
            {"toEndpoints": [{"matchLabels": {"k8s:io.kubernetes.pod.namespace": "kube-system",
                                              "k8s:k8s-app": "kube-dns"}}],
             "toPorts": [{"ports": [{"port": "53", "protocol": "UDP"}, {"port": "53", "protocol": "TCP"}]}]},
            {"toEntities": ["kube-apiserver"],
             "toPorts": [{"ports": [{"port": "443", "protocol": "TCP"}, {"port": "6443", "protocol": "TCP"}]}]},
            {"toEndpoints": [{}]},
        ])

    def test_virt_api_reaches_launchers_and_nothing_else_extra(self):
        policy = self.policies["kubevirt-virt-api-to-launchers"]
        self.assertEqual(policy["metadata"]["namespace"], "kubevirt")
        self.assertEqual(policy["spec"]["endpointSelector"], {"matchLabels": {"kubevirt.io": "virt-api"}})
        self.assertEqual(policy["spec"]["egress"], [{"toEndpoints": [{
            "matchLabels": {"kubevirt.io": "virt-launcher"},
            "matchExpressions": [{"key": "k8s:io.kubernetes.pod.namespace", "operator": "Exists"}]}]}])

    def test_egress_only_and_no_address_based_peer(self):
        self.assertEqual(set(self.policies), {"kubevirt-egress", "kubevirt-virt-api-to-launchers"})
        for name, policy in self.policies.items():
            with self.subTest(name):
                self.assertEqual(set(policy["spec"]), {"endpointSelector", "egress"},
                                 "no ingress rules: an ingress miss would fail every eviction (record F4)")
                for rule in policy["spec"]["egress"]:
                    self.assertLessEqual(set(rule), {"toEndpoints", "toEntities", "toPorts"})
                    self.assertLessEqual(set(rule.get("toEntities", [])), {"kube-apiserver"})

    def test_policy_ships_with_the_namespace(self):
        kz = yaml.safe_load((OPERATOR / "kustomization.yaml").read_text(encoding="utf-8"))
        self.assertIn("egress-cilium.yaml", kz["resources"])
        self.assertIn(("Namespace", "kubevirt"), {(d["kind"], d["metadata"]["name"]) for d in OPERATOR_DOCS})


class FluxWiringTest(unittest.TestCase):
    def setUp(self):
        self.kustomizations = {d["metadata"]["name"]: d for d in load_docs(FLUX)}

    def test_two_kustomizations_in_order(self):
        self.assertEqual(set(self.kustomizations), {"kubevirt", "kubevirt-config"})
        operator, config = self.kustomizations["kubevirt"], self.kustomizations["kubevirt-config"]
        for k in (operator, config):
            self.assertEqual(k["apiVersion"], "kustomize.toolkit.fluxcd.io/v1")
            self.assertEqual(k["metadata"]["namespace"], "flux-system")
            self.assertEqual(k["spec"]["sourceRef"], {"kind": "GitRepository", "name": "flux-system"})
            self.assertIs(k["spec"]["wait"], True)
            self.assertIs(k["spec"]["prune"], True)
        self.assertEqual(operator["spec"]["path"], "./kubernetes/apps/infrastructure/kubevirt")
        self.assertEqual(config["spec"]["path"], "./kubernetes/apps/infrastructure/kubevirt-config")
        # infrastructure carries cert-manager's raised cainjector limit (F15); the CR waits for the CRD + operator.
        self.assertEqual(operator["spec"]["dependsOn"], [{"name": "infrastructure"}])
        self.assertEqual(config["spec"]["dependsOn"], [{"name": "kubevirt"}])
        # The whole expression: a weakened one (an `||`, a dropped status check) must fail here.
        self.assertEqual(config["spec"]["healthCheckExprs"], [{
            "apiVersion": "kubevirt.io/v1",
            "kind": "KubeVirt",
            "current": "has(status.phase) && status.phase == 'Deployed' && has(status.conditions) && "
                       "status.conditions.exists(e, e.type == 'Available' && e.status == 'True')",
        }])

    def test_paths_are_registered_with_the_manifest_lint(self):
        for k in self.kustomizations.values():
            self.assertIn(k["spec"]["path"], test_manifest_paths.EXPECTED_LOCAL_PATHS)

    def test_no_other_flux_object_builds_these_trees(self):
        for path in sorted((ROOT / "kubernetes/apps/clusters/ai").rglob("*.yaml")):
            if path == FLUX:
                continue
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("infrastructure/kubevirt", text, path.name)
        kz = yaml.safe_load((ROOT / "kubernetes/apps/infrastructure/kustomization.yaml").read_text(encoding="utf-8"))
        self.assertFalse([r for r in kz["resources"] if "kubevirt" in r], "the infrastructure tree must not include it")

    def test_crd_and_namespace_survive_a_prune(self):
        for kind, name in (("CustomResourceDefinition", "kubevirts.kubevirt.io"), ("Namespace", "kubevirt")):
            self.assertEqual(one(OPERATOR_DOCS, kind, name)["metadata"]["annotations"], PRUNE_DISABLED)


class EstateTest(unittest.TestCase):
    def test_cainjector_has_the_f15_headroom(self):
        (release,) = [d for d in load_docs(ROOT / "kubernetes/apps/infrastructure/cert-manager/helmrelease.yaml")
                      if d["kind"] == "HelmRelease"]
        self.assertEqual(release["spec"]["values"]["cainjector"]["resources"]["limits"]["memory"], "256Mi")

    def test_zot_mirrors_kubevirt_from_quay(self):
        defaults = yaml.safe_load((ROOT / "ansible/roles/registry_zot/defaults/main.yml").read_text(encoding="utf-8"))
        self.assertIn("kubevirt/**", defaults["registry_zot_sync_quay_prefixes"])
        self.assertNotIn("kubevirt", defaults["registry_zot_local_namespaces"])
        self.assertFalse([p for p in defaults["registry_zot_sync_dockerhub_prefixes"] if p.startswith("kubevirt")],
                         "Docker Hub's kubevirt namespace must not shadow quay.io's")

    def test_priority_class_ranking_is_the_one_recorded(self):
        # ADR 0049 accepts that KubeVirt's pods outrank platform-critical (virt-api gates every eviction). If either
        # value moves, the ADR's reasoning has to be re-read.
        (kubevirt,) = [d for d in OPERATOR_DOCS if d["kind"] == "PriorityClass"]
        self.assertEqual((kubevirt["metadata"]["name"], kubevirt["value"]), ("kubevirt-cluster-critical", 1000000000))
        self.assertIs(kubevirt["globalDefault"], False)
        platform = {d["metadata"]["name"]: d["value"]
                    for d in load_docs(ROOT / "kubernetes/apps/infrastructure/core/priority-classes.yaml")
                    if d["kind"] == "PriorityClass"}
        self.assertEqual(platform["platform-critical"], 1000000)
        self.assertGreater(kubevirt["value"], max(platform.values()))
        self.assertEqual(OPERATOR_POD["priorityClassName"], "kubevirt-cluster-critical")

    def test_renovate_leaves_the_vendored_trees_alone(self):
        rules = json.loads((ROOT / "renovate.json").read_text(encoding="utf-8"))["packageRules"]
        globs = ["kubernetes/apps/infrastructure/kubevirt/**", "kubernetes/apps/infrastructure/kubevirt-config/**"]
        (rule,) = [r for r in rules if r.get("matchFileNames") == globs]
        self.assertEqual(set(rule), {"description", "matchFileNames", "enabled"})
        self.assertIs(rule["enabled"], False)


if __name__ == "__main__":
    unittest.main()
