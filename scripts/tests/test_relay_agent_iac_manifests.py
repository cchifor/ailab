"""The in-cluster applier of the Relay agent VM provider: two tofu-controller instances and three workspaces.

Offline. Reads the committed manifests of
  kubernetes/apps/clusters/ai/relay-agent-iac{,-sdn,-vm}.yaml
  kubernetes/apps/relay-agent-iac/
and holds the properties the design rests on (docs/runbooks/relay-agent-applier.md, and ADR 0052, whose controller
kubernetes/apps/tofu-controller/ is another change's: this tree installs instances of it and no copy of the CRDs):

  * only merged main is ever planned, from one pinned commit, and nothing is applied without a commit that
    names the plan and the spec it was made from, and that changes nothing else;
  * the Talos control planes have no Terraform object;
  * the two Proxmox tokens are never readable from the same namespace, ServiceAccount or OpenBao role;
  * no address, VMID or credential is in Git, and nothing renders or plans while a site value is unset;
  * the token never rides in the runner's environment as TF_VAR_* (terraform-exec refuses that) and the
    file it does ride in is on a memory-backed volume;
  * teardown destroys one workspace at a time, in reverse order.

Run: python -m unittest scripts.tests.test_relay_agent_iac_manifests
"""

import ast
import hashlib
import importlib.util
import io
import ipaddress
import itertools
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

import yaml

REPO = Path(__file__).resolve().parents[2]
APPS = REPO / "kubernetes" / "apps"
CLUSTER = APPS / "clusters" / "ai"
REVIEWED_CONTROLLER = APPS / "tofu-controller"  # arrives with the change this one depends on
IAC = APPS / "relay-agent-iac"
INFRA = REPO / "kubernetes" / "infra"

FLUX_FILES = [CLUSTER / f"relay-agent-iac{suffix}.yaml" for suffix in ("", "-sdn", "-vm")]
MANIFESTS = FLUX_FILES + sorted(IAC.rglob("*.yaml"))

SDN_NS, VM_NS = "relay-agent-sdn", "relay-agent-vm"
# The module of ADR 0052 that can touch nothing (kubernetes/apps/tofu-controller-proof), when that change is in the tree.
NOOP_PROOF = "./kubernetes/infra/tofu-controller-proof"
# name -> (namespace, module path, the one token Secret it may read)
WORKSPACES = {
    "relay-agent-sdn": (SDN_NS, "./kubernetes/infra/relay-agent-sdn", "relay-agent-iac-pve-sdn"),
    "relay-agent-template": (VM_NS, "./kubernetes/infra/relay-agent-template", "relay-agent-iac-pve-vm"),
    "relay-agent-pool": (VM_NS, "./kubernetes/infra/relay-agent-pool", "relay-agent-iac-pve-vm"),
}
CHAIN = ["relay-agent-sdn", "relay-agent-template", "relay-agent-pool"]
PLAN_ID = re.compile(r"plan-main-[0-9a-f]{10}")  # api/planid of tofu-controller v0.17.0
UNSET = "UNSET"
SOURCE = {"kind": "GitRepository", "name": "relay-agent-iac"}  # no namespace: a reference never leaves its own
UNIT_OF = {"relay-agent-sdn": "sdn", "relay-agent-template": "vm", "relay-agent-pool": "vm"}
CONTROLLERS = {SDN_NS: IAC / "controller-sdn.yaml", VM_NS: IAC / "controller-vm.yaml"}
ANNOTATION = "relay-agent-iac/approved-spec-sha256"
SPEC_ANNOTATION = "relay-agent-iac/spec-sha256"  # generated; scripts/tests/test_relay_agent_site.py holds its value
KUSTOMIZE = (["kustomize", "build"] if shutil.which("kustomize") else
             ["kubectl", "kustomize"] if shutil.which("kubectl") else None)


def _load_script(name):
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


approval = _load_script("relay_agent_approval")
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(Path(__file__).parent))
import relay_agent_final_cut as final_cut  # noqa: E402
import relay_agent_site as site  # noqa: E402
import relay_agent_unset as unset  # noqa: E402


def docs_of(path):
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


def load(paths):
    return [d for p in paths for d in docs_of(p)]


def base_files():
    kust = docs_of(IAC / "kustomization.yaml")[0]
    return kust, [IAC / name for name in kust["resources"]]


def base_docs():
    """The base unit and the two workspace units, as they are written: before any replacement."""
    units = [IAC / "source" / "source.yaml", *(IAC / rel for rel in approval.WORKSPACES.values())]
    return load(base_files()[1] + units)


def built(site_data=None, teardown=False):
    """The three units as Flux applies them. approval.build is compared with the real kustomize below."""
    return approval.built(IAC, site_data) + approval.render(IAC, teardown, site_data)


def of_kind(docs, kind):
    return [d for d in docs if d.get("kind") == kind]


def terraforms(docs=None):
    return {d["metadata"]["name"]: d for d in of_kind(docs if docs is not None else base_docs(), "Terraform")}


def site_values():
    (site,) = docs_of(IAC / "site" / "site-values.yaml")
    return site


def refusals(rendered):
    """Why this render must not reach Proxmox: what the API server or a module refuses. Empty = nothing."""
    out = []
    for doc in of_kind(rendered, "NetworkPolicy"):
        for rule in doc["spec"].get("egress", []):
            for peer in rule.get("to", []):
                if "ipBlock" not in peer:
                    continue
                cidr = peer["ipBlock"]["cidr"]
                try:
                    net = ipaddress.ip_network(cidr, strict=True)
                    if net.prefixlen == 0:
                        raise ValueError("the whole address space")
                except (ValueError, TypeError) as exc:
                    out.append(f"NetworkPolicy {doc['metadata']['namespace']}/{doc['metadata']['name']}: {cidr!r} ({exc})")
    for name, doc in terraforms(rendered).items():
        for var in doc["spec"].get("vars", []):
            if var["value"] in ("", UNSET, None):
                out.append(f"Terraform {name}: variable {var['name']} is unset")
    for doc in of_kind(rendered, "ConfigMap"):
        if doc["data"].get("pve-ca", "set") == "":
            out.append(f"ConfigMap {doc['metadata']['namespace']}/{doc['metadata']['name']}: no CA, so no server is trusted")
        if doc["data"].get("RELAY_AGENT_HOST_SIGNING_KEY", "set") == "":
            out.append(f"ConfigMap {doc['metadata']['name']}: the provision Job refuses an empty key name")
        if doc["data"].get("RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL", "set") == "":
            out.append(f"ConfigMap {doc['metadata']['name']}: without a time the two logins of the bootstrap are closed")
        if doc["data"].get("RELAY_AGENT_IAC_STATE_MAY_GENERATE", "set") == "":
            out.append(f"ConfigMap {doc['metadata']['name']}: anything but `true` generates no passphrase")
    for doc in of_kind(rendered, "GitRepository"):
        commit = doc["spec"]["ref"].get("commit")
        if not (isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit)):
            # Refused in the repository (relay_agent_approval.py), not by the cluster: see source.yaml.
            out.append(f"GitRepository {doc['metadata']['namespace']}/{doc['metadata']['name']}: the pinned commit is unset")
    return out


SAMPLE_SITE = {
    # Documentation values only (RFC 5737, example.com); nothing here is the estate's.
    "plan_commit": "c" * 40,
    "signing_key_name": "sample-host-release",
    "state_may_generate": "false",
    "bootstrap_open_until": "2026-12-27T02:00:00Z",
    "pve_endpoint": "https://pve.example.com:8006/",
    "pve_insecure": "false",
    "pve_api_cidr": "192.0.2.10/32",
    "pve_ca_certificate": "-----BEGIN CERTIFICATE-----\nQUJD\n-----END CERTIFICATE-----\n",
    "node_name": "node-a",
    "build_pool_id": "pool-build",
    "vm_datastore_id": "store-a",
    "image_datastore_id": "store-b",
    "template_vmid": "999999901",
    "test_vm_id": "999999902",
    "image_url": "https://images.example.com/noble.img",
    "image_sha256": "a" * 64,
    "image_file_name": "noble.qcow2",
    "apt_snapshot": "20261224T000000Z",
    "source_commit": "b" * 40,
    "seed_file_name": "seed.yaml",
    "seed_version": "v1",
    "cores": "2",
    "memory_mib": "4096",
    "root_disk_gb": "20",
    "workspace_disk_gb": "10",
    "protection": "true",
    "test_vm_enabled": "false",
}


class Parse(unittest.TestCase):
    def test_every_manifest_parses_and_every_object_is_complete(self):
        self.assertGreaterEqual(len(MANIFESTS), 20)
        for path in MANIFESTS:
            with self.subTest(path=path.relative_to(REPO).as_posix()):
                for doc in docs_of(path):
                    self.assertIn("kind", doc)
                    self.assertIn("apiVersion", doc)
                    self.assertTrue(doc.get("metadata", {}).get("name") or doc["kind"] in ("Kustomization", "Component"))

    def test_the_kustomizations_list_every_file_and_nothing_else(self):
        for kust_file in sorted(IAC.rglob("kustomization.yaml")):
            (kust,) = docs_of(kust_file)
            root = kust_file.parent
            listed = sorted(name for name in kust["resources"] if name.endswith(".yaml"))
            present = sorted(p.name for p in root.glob("*.yaml") if p.name != "kustomization.yaml")
            self.assertEqual(listed, present, root.name)
        self.assertEqual(sorted(p.parent.relative_to(IAC).as_posix() for p in IAC.rglob("kustomization.yaml")),
                         [".", "sdn", "site", "source", "teardown/sdn", "teardown/vm", "vm"])

    def test_objects_are_namespaced_where_they_must_be(self):
        cluster_scoped = {"Namespace", "ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding"}
        for doc in built():
            if doc["kind"] not in cluster_scoped:
                self.assertIn("namespace", doc["metadata"], f"{doc['kind']}/{doc['metadata']['name']}")

    def test_no_cluster_wide_rbac_and_no_custom_resource_definition_is_written(self):
        kinds = {d["kind"] for d in built()}
        self.assertFalse(kinds & {"ClusterRole", "ClusterRoleBinding", "ClusterSecretStore", "ClusterExternalSecret",
                                  "CustomResourceDefinition"})


class FluxKustomizations(unittest.TestCase):
    def setUp(self):
        self.flux = {d["metadata"]["name"]: d for d in load(FLUX_FILES)}

    def test_all_read_merged_main_from_the_flux_system_source(self):
        self.assertEqual(sorted(self.flux), ["relay-agent-iac", "relay-agent-iac-sdn", "relay-agent-iac-vm"])
        for name, doc in self.flux.items():
            spec = doc["spec"]
            self.assertEqual(doc["metadata"]["namespace"], "flux-system")
            self.assertEqual(spec["sourceRef"], {"kind": "GitRepository", "name": "relay-agent-verified"}, name)
            self.assertTrue(spec["prune"])
            self.assertNotIn("decryption", spec, "no SOPS file is added")
            self.assertNotIn("postBuild", spec)
        sync = docs_of(CLUSTER / "flux-system" / "gotk-sync.yaml")
        (git,) = [d for d in sync if d["kind"] == "GitRepository"]
        self.assertEqual(git["spec"]["ref"], {"branch": "main"})
        self.assertNotIn("secretRef", git["spec"])

    def test_no_unit_runs_before_the_units_it_needs(self):
        """Each ships suspended, and a reviewed commit switches it on, in the order of docs/runbooks/relay-agent-applier.md.
        Held for every state of the tree: one that runs has all that it depends on running too. (Without a controller that
        somebody reviewed none runs: scripts/relay_agent_site.py, `controllers`.)"""
        units = {d["metadata"]["name"]: d["spec"] for d in load(sorted(CLUSTER.glob("relay-agent-*.yaml")))}
        self.assertLessEqual(set(self.flux), set(units))
        for name, spec in units.items():
            self.assertIsInstance(spec.get("suspend", False), bool, f"{name}: said in one place, as a word")
            if not spec.get("suspend", False):
                for needed in (d["name"] for d in spec.get("dependsOn", ())):
                    self.assertFalse(units.get(needed, {}).get("suspend", False), f"{name} runs and {needed} does not")

    def test_paths_order_and_wait(self):
        base, sdn, vm = (self.flux[f"relay-agent-iac{suffix}"]["spec"] for suffix in ("", "-sdn", "-vm"))
        self.assertEqual(base["path"], "./kubernetes/apps/relay-agent-iac")
        for unit, spec in (("sdn", sdn), ("vm", vm)):
            self.assertIn(spec["path"], (f"./kubernetes/apps/relay-agent-iac/{unit}",
                                         f"./kubernetes/apps/relay-agent-iac/teardown/{unit}"))
        self.assertFalse(base["wait"], "ExternalSecrets are not-Ready until the owner bootstrap has run")
        self.assertEqual([d["name"] for d in base["dependsOn"]],
                         ["relay-agent-guards", "infrastructure", "tofu-controller", "external-secrets"])
        # The order across the two namespaces is the units': the VM unit waits for the SDN unit, whose health IS the
        # SDN workspace. No object refers to one of the other namespace (ADR 0052).
        self.assertEqual(sdn["dependsOn"], [{"name": "relay-agent-iac"}])
        self.assertEqual(vm["dependsOn"], [{"name": "relay-agent-iac-sdn"}])
        self.assertEqual(sdn["healthChecks"], [{"apiVersion": "infra.contrib.fluxcd.io/v1alpha2", "kind": "Terraform",
                                                "name": "relay-agent-sdn", "namespace": SDN_NS}])
        for dep in [d["name"] for spec in (base, sdn, vm) for d in spec["dependsOn"]]:
            if dep != "tofu-controller":  # the change this one depends on brings it
                self.assertTrue((CLUSTER / f"{dep}.yaml").is_file(), dep)


class Controller(unittest.TestCase):
    """One instance of the reviewed controller in each credential namespace (ADR 0052), and no other copy of it."""

    def setUp(self):
        self.docs = {namespace: docs_of(path) for namespace, path in CONTROLLERS.items()}

    def test_the_two_instances_differ_in_their_namespace_only(self):
        """... and in the names of their workspaces: every list of them, in the Role and in the admission rule."""
        def neutral(node, ns, names):
            if isinstance(node, dict):
                return {k: neutral(v, ns, names) for k, v in node.items()}
            if isinstance(node, list):
                return list(dict.fromkeys(item if isinstance(item, str) and not isinstance(item, dict) else json.dumps(item, sort_keys=True)
                                          for item in (neutral(v, ns, names) for v in node)))
            if isinstance(node, str):
                for name in names:  # before the namespace: one workspace has its name
                    node = re.sub(rf"(tfstate|tfplan)-default-{name}\b", r"\1-default-WORKSPACE", node)
                node = node.replace(ns, "NAMESPACE")
                while re.search(r"('[a-zA-Z-]+-WORKSPACE'), \1", node):
                    node = re.sub(r"('[a-zA-Z-]+-WORKSPACE'), \1", r"\1", node)
            return node

        texts = {ns: [neutral(d, ns, [n for n, w in WORKSPACES.items() if w[0] == ns]) for d in docs]
                 for ns, docs in self.docs.items()}
        self.assertEqual(texts[SDN_NS], texts[VM_NS])

    def test_the_controller_never_shares_a_namespace_with_module_code(self):
        """Whoever may create Secrets in a namespace can have a token made for every ServiceAccount of it (ADR 0052)."""
        for namespace, docs in self.docs.items():
            own = site.controller_namespace(namespace)
            (release,) = of_kind(docs, "HelmRelease")
            self.assertEqual(release["metadata"]["namespace"], own)
            self.assertEqual({d["metadata"]["namespace"] for d in docs if d["kind"] not in (
                "ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding")}, {own, namespace, "flux-system"})
            (rename,) = [op for patch in release["spec"]["postRenderers"][0]["kustomize"]["patches"]
                         for op in yaml.safe_load(patch["patch"]) if op["op"] == "replace"]
            self.assertEqual(rename["value"], {"name": "RUNTIME_NAMESPACE", "value": namespace}, "what it watches")
            for role in (d for d in of_kind(docs, "Role") if d["metadata"]["namespace"] == own):
                self.assertNotIn("secrets", [r for rule in role["rules"] for r in rule["resources"]])

    def test_a_runner_writes_the_state_the_plan_and_the_lock_of_its_workspaces_and_nothing_else(self):
        for namespace, docs in self.docs.items():
            names = [n for n, w in WORKSPACES.items() if w[0] == namespace]
            wanted = {"secrets": {f"{kind}-default-{n}" for n in names for kind in ("tfstate", "tfplan")},
                      "configmaps": {f"tfplan-default-{n}" for n in names},
                      "leases": {f"lock-tfstate-default-{n}" for n in names}}
            (role,) = [d for d in of_kind(docs, "Role") if d["metadata"]["name"] == "tf-runner"]
            named, free = set(), set()
            for rule in role["rules"]:
                if set(rule["verbs"]) - {"get", "list", "create"}:
                    self.assertTrue(rule.get("resourceNames"), rule)
                named |= set(rule.get("resourceNames", []))
                if "create" in rule["verbs"]:
                    free |= set(rule["resources"])
            self.assertEqual(named, set().union(*wanted.values()))
            # `create` cannot be tied to a name by RBAC: the admission rule does it, for the same names.
            (policy,), (binding,) = of_kind(docs, "ValidatingAdmissionPolicy"), of_kind(docs, "ValidatingAdmissionPolicyBinding")
            spec = policy["spec"]
            self.assertEqual((binding["spec"]["policyName"], binding["spec"]["validationActions"], spec["failurePolicy"]),
                             (policy["metadata"]["name"], ["Deny"], "Fail"))
            self.assertEqual(spec["matchConstraints"]["namespaceSelector"],
                             {"matchLabels": {"kubernetes.io/metadata.name": namespace}})
            self.assertEqual({r for rule in spec["matchConstraints"]["resourceRules"] for r in rule["resources"]}, free)
            tokens, runner = (v["expression"] for v in spec["validations"])
            self.assertIn("'kubernetes.io/service-account-token'", tokens)
            self.assertIn(f"'system:serviceaccount:{namespace}:tf-runner'", runner)
            listed = {key: set(re.findall(r"'([^']+)'", names_)) for key, names_ in
                      re.findall(r"'(secrets|configmaps|leases)': \[([^\]]*)\]", runner)}
            self.assertEqual(listed, wanted)

    def test_a_document_the_generator_cannot_place_is_refused(self):
        for doc in ({"kind": "Role", "metadata": {"name": "x", "namespace": "kube-system"}},
                    {"kind": "ValidatingAdmissionPolicy", "metadata": {"name": "of-everybody"}},
                    {"kind": "Role", "metadata": {"name": "x", "namespace": "tofu-controller"},
                     "rules": [{"resourceNames": ["noop-proof"]}]}):
            with self.assertRaises(site.Problem):
                site.controller_text([doc], SDN_NS)

    def test_this_change_brings_no_controller_of_its_own(self):
        for path in APPS.rglob("*.yaml"):
            if REVIEWED_CONTROLLER in path.parents or "charts" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if "tofu-controller-chart" in text:
                self.assertIn(path, CONTROLLERS.values(), path)

    @unittest.skipUnless(REVIEWED_CONTROLLER.is_dir(), "kubernetes/apps/tofu-controller arrives with the change this one depends on")
    def test_the_instances_are_what_the_generator_makes_of_the_reviewed_controller(self):
        kept = (IAC / "namespaces.yaml").read_text(encoding="utf-8")
        for namespace, path in CONTROLLERS.items():
            documents = load(REVIEWED_CONTROLLER / name for name in site.CONTROLLER_FILES)
            self.assertEqual(site.controller_text(documents, namespace, site.prune_word(kept, namespace)), path.read_text(encoding="utf-8"))

    def test_chart_and_images_are_pinned_and_come_from_the_mirror(self):
        for namespace, docs in self.docs.items():
            (chart,), (release,) = of_kind(docs, "OCIRepository"), of_kind(docs, "HelmRelease")
            self.assertEqual({d["metadata"]["namespace"] for d in (chart, release)}, {site.controller_namespace(namespace)})
            self.assertRegex(chart["spec"]["ref"]["digest"], r"^sha256:[0-9a-f]{64}$")
            self.assertEqual(release["spec"]["chartRef"]["name"], chart["metadata"]["name"])
            self.assertNotIn("namespace", release["spec"]["chartRef"])
            for phase in ("install", "upgrade"):
                self.assertEqual(release["spec"][phase]["crds"], "Skip", "one unit owns the CRDs: tofu-controller")
            values = release["spec"]["values"]
            registry = re.fullmatch(r"oci://(registry\.[a-z.]+)/flux-iac/charts/tofu-controller", chart["spec"]["url"]).group(1)
            for image in (values["image"], values["runner"]["image"]):
                self.assertTrue(image["repository"].startswith(f"{registry}/flux-iac/"), image)
            tags = [image["tag"] for image in (values["image"], values["runner"]["image"])]
            self.assertEqual(len(set(tags)), 2)
            for tag in tags:
                self.assertRegex(tag, r"^v\d+\.\d+\.\d+@sha256:[0-9a-f]{64}$")

    def test_nothing_starts_a_controller_that_the_emergency_stop_scaled_to_0(self):
        """relay-agent-applier.md, "The emergency stop": only a Helm upgrade brings the replica back. Drift detection would do it as
        well, and a chart that no digest names can bring an upgrade that nobody merged."""
        def faults(docs):
            (chart,), (release,) = of_kind(docs, "OCIRepository"), of_kind(docs, "HelmRelease")
            ref, spec = release["spec"].get("chartRef") or {}, release["spec"]
            return [name for name, wrong in {
                "drift detection": (spec.get("driftDetection") or {}).get("mode", "disabled") != "disabled",
                "the chart": "chart" in spec or (ref.get("kind"), ref.get("name")) != ("OCIRepository", chart["metadata"]["name"])
                             or ref.get("namespace", release["metadata"]["namespace"]) != chart["metadata"]["namespace"],
                "the digest": not re.fullmatch(r"sha256:[0-9a-f]{64}", str((chart["spec"].get("ref") or {}).get("digest"))),
            }.items() if wrong]

        changes = {
            "drift detection": [lambda c, r, mode=mode: r["spec"].update(driftDetection={"mode": mode}) for mode in ("enabled", "warn")],
            "the digest": [lambda c, r: c["spec"]["ref"].pop("digest"), lambda c, r: c["spec"].update(ref={"semver": ">=0.17.0"})],
            "the chart": [lambda c, r: r["spec"]["chartRef"].update(name="another"),
                          lambda c, r: r["spec"].update(chart={"spec": {"chart": "tofu-controller", "version": "0.17.0"}})],
        }
        runbook = (REPO / "docs/runbooks/relay-agent-applier.md").read_text(encoding="utf-8")
        for namespace, docs in self.docs.items():
            self.assertEqual(faults(docs), [], namespace)
            for fault, ways in changes.items():
                for number, change in enumerate(ways):
                    with self.subTest(namespace, fault=fault, way=number):
                        other = json.loads(json.dumps(docs))
                        change(*of_kind(other, "OCIRepository"), *of_kind(other, "HelmRelease"))
                        self.assertEqual(faults(other), [fault])
            # The runbook names the objects, and the intervals after which the replicas are read again.
            for doc in of_kind(docs, "OCIRepository") + of_kind(docs, "HelmRelease"):
                self.assertIn(f"{doc['kind'].lower()}/{doc['metadata']['name']}", runbook)
            self.assertIn(f"`{site.controller_namespace(namespace)}`", runbook)
            self.assertEqual(of_kind(docs, "HelmRelease")[0]["spec"]["interval"], "1h", "the runbook says one hour")
            self.assertEqual(of_kind(docs, "OCIRepository")[0]["spec"]["interval"], "12h", "the runbook says 13 hours")

    def test_a_stopped_controller_has_an_alert_and_it_reads_these_two(self):
        """The expression runs in promtool (relay-agent-controller-rules.test.yaml). Here: the names in it are those of the tree, and
        what it says can be read on the phone and found in the runbook. The rule comes with the alerts of the verified source."""
        section = (REPO / "docs/runbooks/relay-agent-applier.md").read_text(encoding="utf-8").split("\n### The emergency stop\n")[1].split("\n## ")[0]
        self.assertIn("`RelayAgentControllerStopped`", section)
        self.assertIn("13 hours after the stop", section)
        monitoring = REPO / "kubernetes/apps/infrastructure/monitoring"
        if not (monitoring / "relay-agent-controller-rules.yaml").exists():
            self.skipTest("relay-agent-controller-rules.yaml is not in this tree yet")
        (group,) = docs_of(monitoring / "relay-agent-controller-rules.yaml")[0]["spec"]["groups"]
        rules = {rule["alert"]: rule for rule in group["rules"]}
        self.assertEqual({name: rule["labels"] for name, rule in rules.items()}, {"RelayAgentControllerStopped": {"severity": "warning"}})
        rule = rules["RelayAgentControllerStopped"]
        # By namespace alone: each has one Deployment while the branch planner is off (test_values_that_decide_the_trust_boundary).
        selectors = [re.findall(r'(\w+)(=~|!=|=)"([^"]*)"', labels)
                     for labels in re.findall(r"kube_deployment_spec_replicas\{([^}]*)\}", rule["expr"])]
        controllers = {site.controller_namespace(namespace) for namespace in self.docs}
        (both,) = [value for ((_, how, value),) in selectors if how == "=~"]
        for namespace in controllers | {"tofu-controller", SDN_NS, VM_NS}:
            self.assertEqual(bool(re.fullmatch(both, namespace)), namespace in controllers, namespace)
        # One by one as well: only a selector that names its namespace says which controller nothing is known of.
        self.assertEqual(sorted(selectors), sorted([[("namespace", "=~", both)], *([("namespace", "=", ns)] for ns in controllers)]))
        # The unit that says whether the applier is switched on is the one that brings both controllers.
        (unit,) = docs_of(REPO / "kubernetes/apps/clusters/ai/relay-agent-iac.yaml")
        self.assertEqual(unit["spec"]["path"], "./" + IAC.relative_to(REPO).as_posix())
        self.assertLessEqual({path.name for path in CONTROLLERS.values()}, set(docs_of(IAC / "kustomization.yaml")[0]["resources"]))
        self.assertEqual(set(re.findall(r'[^_]name="([^"]+)"', rule["expr"])), {unit["metadata"]["name"]})

        resources = docs_of(monitoring / "kustomization.yaml")[0]["resources"]
        self.assertEqual([r for r in resources if r.startswith("relay-agent-controller")], ["relay-agent-controller-rules.yaml"])
        fixtures = yaml.safe_load((monitoring / "relay-agent-controller-rules.test.yaml").read_text(encoding="utf-8"))
        self.assertEqual(fixtures["rule_files"], ["relay-agent-controller-rules.yaml"])
        self.assertEqual({test["alertname"] for case in fixtures["tests"] for test in case["alert_rule_test"] if test["exp_alerts"]}, set(rules))
        for namespace in controllers:  # the phone shows 240 bytes of the summary (ntfy.yaml)
            self.assertLessEqual(len(rule["annotations"]["summary"].replace("{{ $labels.namespace }}", namespace).encode()), 240)
        self.assertIn('docs/runbooks/relay-agent-applier.md "The emergency stop"', rule["annotations"]["description"])

    def test_values_that_decide_the_trust_boundary(self):
        for docs in self.docs.values():
            (release,) = of_kind(docs, "HelmRelease")
            v = release["spec"]["values"]
            self.assertIs(v["allowCrossNamespaceRefs"], False)
            self.assertIs(v["watchAllNamespaces"], False)
            self.assertIs(v["allowBreakTheGlass"], False)
            self.assertIs(v["branchPlanner"]["enabled"], False, "only merged main is planned, never a branch")
            self.assertIs(v["awsPackage"]["install"], False)
            self.assertIs(v["rbac"]["create"], False, "the Role is written here, for one namespace")
            self.assertIs(v["runner"]["serviceAccount"]["create"], False)
            self.assertNotIn("extraEnv", v)

    def test_the_artifact_rule_admits_the_controller_of_one_namespace(self):
        for namespace, docs in self.docs.items():
            (flux,) = [p for p in of_kind(docs, "NetworkPolicy") if p["metadata"]["namespace"] == "flux-system"]
            self.assertEqual(flux["metadata"]["name"], f"allow-{namespace}-controller-artifacts")
            (rule,) = flux["spec"]["ingress"]
            (peer,) = rule["from"]
            self.assertEqual(peer["namespaceSelector"], {"matchLabels": {"kubernetes.io/metadata.name": f"{namespace}-controller"}})
            self.assertIn("podSelector", peer)


class TerraformObjects(unittest.TestCase):
    def setUp(self):
        self.tf = terraforms()

    def test_exactly_the_three_workspaces_in_their_namespaces(self):
        self.assertEqual(sorted(self.tf), sorted(WORKSPACES))
        for name, (namespace, path, _) in WORKSPACES.items():
            doc = self.tf[name]
            self.assertEqual(doc["apiVersion"], "infra.contrib.fluxcd.io/v1alpha2")
            self.assertEqual(doc["metadata"]["namespace"], namespace, name)
            self.assertEqual(doc["spec"]["path"], path, name)

    def test_the_one_dependson_edge_stays_in_its_namespace(self):
        edges = {}
        for name, doc in self.tf.items():
            deps = doc["spec"].get("dependsOn", [])
            edges[name] = [(d.get("namespace", doc["metadata"]["namespace"]), d["name"]) for d in deps]
        self.assertEqual(edges["relay-agent-sdn"], [])
        # No reference crosses a namespace: sdn before template is the order of the Flux units (FluxKustomizations).
        self.assertEqual(edges["relay-agent-template"], [])
        self.assertEqual(edges["relay-agent-pool"], [(VM_NS, "relay-agent-template")])

    def test_nothing_is_applied_without_a_commit_that_names_the_plan(self):
        for name, doc in self.tf.items():
            spec = doc["spec"]
            self.assertIn("approvePlan", spec, name)
            approve = spec["approvePlan"]
            # "" = plan and wait. The only other value a commit may carry is the id of ONE stored plan.
            self.assertTrue(approve == "" or PLAN_ID.fullmatch(approve), f"{name}: approvePlan {approve!r}")
            for forbidden in ("force", "breakTheGlass", "planOnly", "destroy", "targets", "suspend"):
                self.assertNotIn(forbidden, spec, f"{name}: {forbidden}")
            self.assertIs(spec["destroyResourcesOnDeletion"], False, name)
            # The runner runs `tofu init -upgrade` by default, which ignores the committed .terraform.lock.hcl: the lock
            # file is what decides WHICH provider archive runs with the token.
            self.assertIs(spec["upgradeOnInit"], False, name)
            self.assertEqual(spec["storeReadablePlan"], "human", name)
            self.assertRegex(spec["interval"], r"^\d+[mh]$")
            self.assertRegex(spec["retryInterval"], r"^\d+[mh]$")
            # The second line of an approval; both empty in the draft (class Approval holds the rule).
            self.assertIn(ANNOTATION, doc["metadata"]["annotations"], name)
            self.assertEqual(approve == "", doc["metadata"]["annotations"][ANNOTATION] == "", name)

    def test_a_commit_that_drops_a_workspace_does_not_remove_it(self):
        """Its approval-serial is on the object alone (approval-admission.yaml). The word is that of its namespace, in the units and in
        their teardown overlays: stage 4 of the teardown changes both. No other word to Flux is on it."""
        prune = "kustomize.toolkit.fluxcd.io/prune"
        kept = {d["metadata"]["name"]: d["metadata"].get("annotations", {}).get(prune) for d in docs_of(IAC / "namespaces.yaml")}
        for teardown in (False, True):
            for name, doc in terraforms(built(teardown=teardown)).items():
                notes = doc["metadata"]["annotations"]
                self.assertEqual(notes.get(prune), kept[WORKSPACES[name][0]], f"{name}, teardown {teardown}")
                self.assertEqual(set(notes), {prune, ANNOTATION, SPEC_ANNOTATION, approval.SERIAL}, name)
                # Flux reads its words in the labels as well.
                self.assertEqual([key for key in doc["metadata"].get("labels", {}) if "toolkit.fluxcd.io" in key], [], name)

    def test_the_form_of_the_plan_is_the_same_as_built(self):
        """As Flux applies them, in an apply and in a teardown: no patch and no replacement gives a plan another form."""
        for teardown in (False, True):
            objects = terraforms(built(teardown=teardown))
            self.assertEqual({name: doc["spec"]["storeReadablePlan"] for name, doc in objects.items()}, dict.fromkeys(WORKSPACES, "human"))

    def test_source_is_merged_main_at_one_pinned_commit_of_the_public_mirror(self):
        for name, doc in self.tf.items():
            self.assertEqual(doc["spec"]["sourceRef"], SOURCE, name)
        (source,) = docs_of(IAC / "source" / "source.yaml")
        self.assertEqual(source["metadata"]["name"], "relay-agent-iac")
        self.assertNotIn("namespace", source["metadata"], "one file, one object per unit")
        self.assertEqual([d["metadata"]["namespace"] for d in of_kind(built(), "GitRepository")], [SDN_NS, VM_NS])
        (flux,) = [d for d in docs_of(CLUSTER / "flux-system" / "gotk-sync.yaml") if d["kind"] == "GitRepository"]
        self.assertEqual(source["spec"]["url"], flux["spec"]["url"], "the Git source Flux already uses")
        self.assertNotIn("secretRef", source["spec"], "a source with no credential cannot write")
        # Branch AND commit: the commit is checked out from main, so only merged main is ever planned. A source
        # that follows the head of main moves under every approval commit (source.yaml has the reasoning).
        self.assertEqual(source["spec"]["ref"], {"branch": "main", "commit": UNSET})
        # The artifact holds the four module directories, the pin of the relay release and nothing else: no Talos module,
        # no SOPS file.
        kept = [line[1:] for line in source["spec"]["ignore"].split() if line.startswith("!")]
        self.assertEqual(
            sorted(kept),
            sorted(["/ansible/", "/ansible/relay-agent-vm-image-inputs.yml",
                    "/kubernetes/", "/kubernetes/infra/", "/kubernetes/infra/relay-agent-identity/"]
                   + [f"/{w[1][2:]}/" for w in WORKSPACES.values()]),
        )
        self.assertEqual([line for line in source["spec"]["ignore"].split() if not line.startswith("!")],
                         ["/*", "/ansible/*", "/kubernetes/*", "/kubernetes/infra/*"])
        for module in (w[1] for w in WORKSPACES.values()):
            for match in re.finditer(r'file\("\$\{path\.module\}/([^"]+)"\)', "".join(
                    p.read_text(encoding="utf-8") for p in (REPO / module).glob("*.tf"))):
                read = (REPO / module / match.group(1)).resolve().relative_to(REPO.resolve())
                carried = {f"/{read.as_posix()}", f"/{read.parent.as_posix()}/"} & set(kept)
                self.assertTrue(carried, f"{module} reads {match.group(1)}")

    def test_no_terraform_object_anywhere_points_at_the_talos_control_planes(self):
        found = []
        for path in APPS.rglob("*.yaml"):
            text = path.read_text(encoding="utf-8", errors="replace")
            if "kind: Terraform" not in text:
                continue
            try:
                docs = docs_of(path)
            except yaml.YAMLError:
                continue  # a Helm template; no Terraform object of ours lives in one
            for doc in docs:
                if isinstance(doc, dict) and doc.get("kind") == "Terraform":
                    if doc["spec"]["path"] == NOOP_PROOF:
                        continue  # ADR 0052's own proof, held by that change's test
                    found.append((path.relative_to(REPO).as_posix(), doc["spec"]["path"]))
        self.assertEqual(sorted(p for _, p in found), sorted(w[1] for w in WORKSPACES.values()), found)
        for _, tf_path in found:
            module = (REPO / tf_path).resolve()
            self.assertNotEqual(module, INFRA.resolve())
            self.assertEqual(module.parent, INFRA.resolve(), tf_path)
            self.assertTrue(module.name.startswith("relay-agent-"), tf_path)
            self.assertFalse((module / "talos.tf").exists(), tf_path)
        self.assertTrue((INFRA / "talos.tf").is_file(), "the root module is the Talos one this test keeps out")

    def test_state_is_per_workspace_in_the_cluster_and_encrypted_client_side(self):
        suffixes = []
        for name, doc in self.tf.items():
            spec = doc["spec"]
            self.assertEqual(spec["backendConfig"], {"secretSuffix": name, "inClusterConfig": True}, name)
            suffixes.append(spec["backendConfig"]["secretSuffix"])
            self.assertEqual(spec["serviceAccountName"], "tf-runner")
            pod = spec["runnerPodTemplate"]["spec"]
            env = {e["name"]: e for e in pod["env"]}
            self.assertEqual(
                env["TF_ENCRYPTION"]["valueFrom"]["secretKeyRef"],
                {"name": "relay-agent-iac-state-encryption", "key": "TF_ENCRYPTION", "optional": False},
                name,
            )
            self.assertNotIn("envFrom", pod, name)
            self.assertNotIn("image", pod, "the runner image is the digest-pinned one of the HelmRelease")
        self.assertEqual(len(set(suffixes)), 3)

    def test_the_token_is_a_variable_file_in_memory_never_an_environment_variable(self):
        for name, doc in self.tf.items():
            namespace, _, token_secret = WORKSPACES[name]
            spec = doc["spec"]
            pod = spec["runnerPodTemplate"]["spec"]
            for e in pod["env"]:
                # terraform-exec refuses a process environment with TF_VAR_* or TF_CLI_ARGS*: every run would fail.
                self.assertFalse(e["name"].startswith(("TF_VAR_", "TF_CLI_ARGS")), f"{name}: {e['name']}")
                self.assertNotIn("PROXMOX", e["name"])
                if "valueFrom" in e:
                    self.assertNotIn("pve", e["valueFrom"].get("secretKeyRef", {}).get("name", ""), name)
            secrets = [v for v in spec["varsFrom"] if v["kind"] == "Secret"]
            self.assertEqual(secrets, [{"kind": "Secret", "name": token_secret, "varsKeys": ["pve_api_token"]}], name)
            # The controller writes the variables to a file in the runner's working directory, which the
            # runner takes from os.TempDir(): TMPDIR moves it onto a memory-backed volume.
            env = {e["name"]: e.get("value") for e in pod["env"]}
            mount, ca_mount = pod["volumeMounts"]
            volume, ca = pod["volumes"]
            self.assertEqual(env["TMPDIR"], mount["mountPath"], name)
            self.assertEqual(mount["name"], volume["name"])
            self.assertEqual(volume["emptyDir"]["medium"], "Memory", name)
            self.assertIn("sizeLimit", volume["emptyDir"])
            self.assertIn("memory", pod["resources"]["limits"], "a memory volume counts against the pod")
            self.assertNotIn(mount["mountPath"], ("/tmp", "/home/runner"), "the controller's own volumes")

            # The CA of the API, public: a directory of trusted certificates, beside the image's own bundle.
            self.assertEqual(ca, {"name": ca_mount["name"], "configMap": {"name": "relay-agent-iac-pve-ca", "optional": False}})
            self.assertEqual(env["SSL_CERT_DIR"], ca_mount["mountPath"], name)
            self.assertIs(ca_mount["readOnly"], True)

    def test_the_runner_has_three_variables_and_no_other(self):
        """The provider reads PROXMOX_VE_* and PM_VE_* for each setting that it takes for not given, and `insecure = false` is
        one: with PROXMOX_VE_INSECURE or PM_VE_INSECURE in the pod, nobody would verify the certificate of the Proxmox API.
        SSL_CERT_FILE is not one of the three: it would take away the public CAs, and `tofu init` in the same environment asks
        the registry (terraform-sdn.yaml, THE FIELDS)."""
        for name, doc in self.tf.items():
            pod = doc["spec"]["runnerPodTemplate"]["spec"]
            self.assertEqual(sorted(e["name"] for e in pod["env"]), ["SSL_CERT_DIR", "TF_ENCRYPTION", "TMPDIR"], name)
            self.assertEqual(set(pod), {"env", "volumes", "volumeMounts", "resources"}, name)

    def test_a_pin_needs_the_committed_lock_file_of_every_module(self):
        """A condition of ADR 0052: the archive that runs beside the token is one this repository names by hash."""
        missing = [w[1][2:] for w in WORKSPACES.values() if not (REPO / w[1] / ".terraform.lock.hcl").is_file()]
        if site_values()["data"]["plan_commit"] == "":
            return  # nothing is planned from anywhere
        self.assertEqual(missing, [], "run .gitea/workflows/relay-agent-site-render.yaml: it prints them as a patch")

    def test_no_workspace_can_be_handed_the_other_namespaces_token(self):
        text = {name: yaml.safe_dump(doc) for name, doc in self.tf.items()}
        self.assertNotIn("pve-vm", text["relay-agent-sdn"])
        self.assertNotIn("pve-sdn", text["relay-agent-template"])
        self.assertNotIn("pve-sdn", text["relay-agent-pool"])

    def test_outputs_and_the_image_gate(self):
        for doc in self.tf.values():  # nothing reads one, and the runner's Role has no name for it
            self.assertNotIn("writeOutputsToSecret", doc["spec"])
        (gate,) = [v for v in self.tf["relay-agent-pool"]["spec"]["varsFrom"] if v["kind"] == "ConfigMap"]
        self.assertEqual(gate["name"], "relay-agent-vm-image")
        self.assertFalse(gate.get("optional", False), "the pool must not plan before a verified template exists")
        self.assertEqual(gate["varsKeys"], ["template_vmid", "image_digest"])
        for name in ("relay-agent-sdn", "relay-agent-template"):
            self.assertEqual([v for v in self.tf[name]["spec"]["varsFrom"] if v["kind"] == "ConfigMap"], [], name)
        # No ConfigMap named relay-agent-vm-image is created here: only the image-build Job writes it.
        self.assertNotIn("relay-agent-vm-image", [d["metadata"]["name"] for d in of_kind(built(), "ConfigMap")])

    def test_apply_nodes_is_empty_while_no_host_is_marked_apply(self):
        vnets = yaml.safe_load((INFRA / "relay-agent-sdn" / "vnets.yaml").read_text(encoding="utf-8"))
        marked = sorted(n for n, row in vnets["hosts"].items() if row["apply"])
        (var,) = [v for v in self.tf["relay-agent-sdn"]["spec"]["vars"] if v["name"] == "apply_nodes"]
        self.assertEqual(sorted(var["value"]), marked, "apply_nodes must be exactly the hosts with apply: true")

    def test_every_required_module_variable_is_supplied_and_nothing_else(self):
        """The contract with the modules: variables.tf on one side, vars/varsFrom on the other."""
        for name, (_, path, _) in WORKSPACES.items():
            variables = REPO / path / "variables.tf"
            declared = {}
            for block in re.finditer(r'(?ms)^variable\s+"([^"]+)"\s*\{(.*?)^\}', variables.read_text(encoding="utf-8")):
                declared[block.group(1)] = re.search(r"(?m)^\s+default\s*=", block.group(2)) is not None
            spec = self.tf[name]["spec"]
            supplied = [v["name"] for v in spec.get("vars", [])]
            for ref in spec.get("varsFrom", []):
                supplied += [k.split(":")[-1] for k in ref["varsKeys"]]
            self.assertEqual(len(supplied), len(set(supplied)), f"{name}: a variable is supplied twice")
            required = {v for v, has_default in declared.items() if not has_default}
            with self.subTest(workspace=name):
                self.assertEqual(sorted(set(supplied) - set(declared)), [], "supplied but not declared by the module")
                self.assertEqual(sorted(required - set(supplied)), [], "required by the module but not supplied")


class SiteValues(unittest.TestCase):
    def setUp(self):
        self.site = site_values()
        self.replacements = [rule for path in sorted(IAC.rglob("kustomization.yaml"))
                             for rule in docs_of(path)[0].get("replacements") or []]

    # What a SET value must look like. An empty value is "not chosen yet" and is always allowed here: the
    # render refuses it (below). So the pull request that records the site values needs no change to this test.
    SHAPES = {
        "plan_commit": r"[0-9a-f]{40}",
        "state_may_generate": r"true|false",
        "bootstrap_open_until": r"closed|\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ",
        "pve_endpoint": r"https://[A-Za-z0-9.-]+(:\d+)?/?",
        "pve_insecure": r"false",  # the certificate is verified: there is no other decision
        "pve_ca_certificate": r"-----BEGIN CERTIFICATE-----\n(?:[A-Za-z0-9+/=]{1,64}\n)+-----END CERTIFICATE-----\n",
        "node_name": r"[a-z][a-z0-9-]*",
        "build_pool_id": r"[A-Za-z][A-Za-z0-9_.-]*",
        "vm_datastore_id": r"[A-Za-z][A-Za-z0-9_.-]*",
        "image_datastore_id": r"[A-Za-z][A-Za-z0-9_.-]*",
        "template_vmid": r"[1-9]\d{2,8}",
        "test_vm_id": r"[1-9]\d{2,8}",
        "image_url": r"https://[^/@\s]+/\S+",
        "image_sha256": r"[0-9a-f]{64}",
        "image_file_name": r"[A-Za-z0-9][A-Za-z0-9._-]*\.qcow2",
        "apt_snapshot": r"none|\d{8}T\d{6}Z",
        "source_commit": r"[0-9a-f]{40}",
        "signing_key_name": r"[a-z][a-z0-9-]{1,61}[a-z0-9]",
        "seed_file_name": r"[A-Za-z0-9][A-Za-z0-9._-]*\.ya?ml",
        "seed_version": r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}",
        "cores": r"[1-9]\d?",
        "memory_mib": r"[1-9]\d{3,6}",
        "root_disk_gb": r"[1-9]\d{1,3}",
        "workspace_disk_gb": r"[1-9]\d{0,3}",
        "protection": r"true|false",
        "test_vm_enabled": r"true|false",
    }
    # site value -> where kubernetes/infra/relay-agent-identity/identity.yaml records the same decision
    MIRRORS = {
        "node_name": ("node",),
        "build_pool_id": ("pools", "build"),
        "vm_datastore_id": ("storage", "vm_disk"),
        "image_datastore_id": ("storage", "image"),
        "template_vmid": ("vmid", "template"),
    }

    def test_the_site_values_are_data_only_and_never_applied(self):
        self.assertEqual(self.site["metadata"]["annotations"]["config.kubernetes.io/local-config"], "true")
        self.assertNotIn("namespace", self.site["metadata"])
        self.assertEqual(sorted(self.site["data"]), sorted(SAMPLE_SITE))
        self.assertEqual(sorted(list(self.SHAPES) + ["pve_api_cidr"]), sorted(SAMPLE_SITE), "every site value has a shape")
        for key, value in self.site["data"].items():
            self.assertIsInstance(value, str, f"{key}: ConfigMap data is strings; quote it")

    def test_a_set_site_value_is_well_formed(self):
        for key, value in self.site["data"].items():
            if value == "":
                continue
            with self.subTest(key=key):
                if key == "pve_api_cidr":
                    net = ipaddress.ip_network(value, strict=True)
                    self.assertEqual(net.version, 4)
                    self.assertGreaterEqual(net.prefixlen, 24, "the API hosts, not a network")
                else:
                    self.assertRegex(value, rf"\A(?:{self.SHAPES[key]})\Z")
        for key, pattern in self.SHAPES.items():
            self.assertRegex(SAMPLE_SITE[key], rf"\A(?:{pattern})\Z", f"the sample {key}")

    def test_a_set_site_value_is_what_the_identity_file_records(self):
        identity_file = INFRA / "relay-agent-identity" / "identity.yaml"
        identity = yaml.safe_load(identity_file.read_text(encoding="utf-8"))
        for key, where in self.MIRRORS.items():
            value = self.site["data"][key]
            if value == "":
                continue
            node = identity
            for part in where:
                node = node.get(part) if isinstance(node, dict) else None
            # The owner bootstrap grants from identity.yaml; a site value that says something else, or that is
            # set while identity.yaml still has a null there, names a place the tokens have no right in.
            self.assertEqual(value, "" if node is None else str(node), f"{key} is not identity.yaml {'.'.join(where)}")
        agent_pool = (identity.get("pools") or {}).get("agent")
        if self.site["data"]["build_pool_id"]:
            self.assertNotEqual(self.site["data"]["build_pool_id"], agent_pool, "the test VM never goes to the agent pool")

    def test_the_committed_render_refuses_exactly_while_a_value_is_empty(self):
        rendered = built()
        found = refusals(rendered)
        empty = sorted(k for k, v in self.site["data"].items() if v == "")
        if not empty:
            self.assertEqual(found, [])
            return
        if "pve_api_cidr" in empty:
            # Flux applies NOTHING of the Kustomization while the API server refuses one of its objects.
            self.assertEqual(len([f for f in found if f.startswith("NetworkPolicy")]), 2, found)
        for name, doc in terraforms(rendered).items():
            for var in doc["spec"]["vars"]:
                if var["value"] == "":
                    self.assertIn(f"Terraform {name}: variable {var['name']} is unset", found)

    def test_every_site_value_is_used_and_every_placeholder_is_replaced(self):
        sources = {}
        for rule in self.replacements:
            self.assertEqual(rule["source"]["kind"], "ConfigMap")
            sources.setdefault(rule["source"]["name"], []).append(rule["source"]["fieldPath"])
        # The endpoint and the certificate check are the two values both workspace units need.
        self.assertEqual(sorted(sources.pop("relay-agent-iac-site")),
                         sorted([f"data.{k}" for k in self.site["data"]] + ["data.pve_endpoint", "data.pve_insecure"]))
        # The provision Job's other three inputs, into its own pod template (OpenBaoProvision).
        self.assertEqual(sources, {"openbao-relay-agent-iac-provision-config": [
            "data.RELAY_AGENT_HOST_SIGNING_KEY_PREVIOUS", "data.RELAY_AGENT_IAC_PROVISION_MODE", "data.RELAY_AGENT_IAC_ABSENT_CONFIRM"]})
        self.assertIn(UNSET, yaml.safe_dump(base_docs()))
        rendered = built(SAMPLE_SITE)
        self.assertNotIn(UNSET, yaml.safe_dump(rendered), "a placeholder has no replacement")
        self.assertEqual([d for d in rendered if d["metadata"]["name"] == "relay-agent-iac-site"], [])

    def test_a_render_without_kustomize_refuses(self):
        docs = [dict(d, metadata=dict({"namespace": "none"}, **d["metadata"])) for d in base_docs()]
        found = refusals(docs)
        self.assertEqual(len([f for f in found if f.startswith("NetworkPolicy")]), 2, found)
        unset_vars = sum(len([v for v in d["spec"]["vars"] if v["value"] == UNSET]) for d in terraforms(docs).values())
        self.assertEqual(len([f for f in found if f.startswith("Terraform")]), unset_vars)
        self.assertGreaterEqual(unset_vars, 27)

    def test_a_complete_sample_renders_and_one_missing_value_refuses_alone(self):
        rendered = built(SAMPLE_SITE)
        self.assertEqual(refusals(rendered), [])
        policies = [p for p in of_kind(rendered, "NetworkPolicy") if p["metadata"]["name"] == "relay-agent-iac-runner"]
        self.assertEqual(len(policies), 2)
        for policy in policies:
            self.assertEqual(policy["spec"]["egress"][0]["to"], [{"ipBlock": {"cidr": SAMPLE_SITE["pve_api_cidr"]}}])
        pool = {v["name"]: v["value"] for v in terraforms(rendered)["relay-agent-pool"]["spec"]["vars"]}
        self.assertEqual(pool["pool_id"], SAMPLE_SITE["build_pool_id"], "the test VM goes to the BUILD pool")
        kinds = {"pve_api_cidr": "NetworkPolicy", "signing_key_name": "ConfigMap openbao", "plan_commit": "GitRepository",
                 "pve_ca_certificate": "ConfigMap relay-agent", "state_may_generate": "ConfigMap openbao",
                 "bootstrap_open_until": "ConfigMap openbao"}
        for key in SAMPLE_SITE:
            found = refusals(built(dict(SAMPLE_SITE, **{key: ""})))
            self.assertTrue(found, f"an empty {key} was accepted")
            self.assertTrue(all(f.startswith(kinds.get(key, "Terraform")) for f in found), found)
        for bad in ("0.0.0.0/0", "not-a-cidr", "192.0.2.10/24"):
            self.assertTrue(refusals(built(dict(SAMPLE_SITE, pve_api_cidr=bad))), bad)

    @unittest.skipUnless(KUSTOMIZE, "needs a kustomize or kubectl command (the render is offline)")
    def test_the_real_kustomize_agrees_with_the_render_of_the_tools(self):
        # Both commands build locally and contact no cluster. The default load restrictor, as kustomize-controller and
        # scripts/manifest-lint.sh have it. The required check `manifests` asks the same (test_relay_agent_guards.py, BuiltElsewhere).
        key = lambda d: (d["kind"], d["metadata"].get("namespace", ""), d["metadata"]["name"])
        for rel in (".", "sdn", "vm", "teardown/sdn", "teardown/vm"):
            with self.subTest(unit=rel):
                out = subprocess.run([*KUSTOMIZE, str(IAC / rel)], capture_output=True, text=True,
                                     encoding="utf-8", timeout=120)
                self.assertEqual(out.returncode, 0, out.stderr)
                real = [d for d in yaml.safe_load_all(out.stdout) if d]
                self.assertEqual(sorted(real, key=key), sorted(approval.built(IAC / rel), key=key))


class NoLiteralSiteData(unittest.TestCase):
    IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
    TOKEN_SHAPES = [
        re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I),  # a PVE token secret
        re.compile(r"\b[\w.-]+@(?:pve|pam)![\w.-]+\s*="),  # user@realm!id=
        re.compile(r"\b(?:hvs|hvb|s|b)\.[A-Za-z0-9_-]{20,}"),  # an OpenBao token
        re.compile(r"-----BEGIN [A-Z ]+-----"),
        re.compile(r"(?<!sha256:)(?<![0-9a-f])[0-9a-f]{40,}(?![0-9a-f])"),  # a long hex string that is not an image digest
        re.compile(r"(?<!sha256:)(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{48,}={0,2}(?![A-Za-z0-9+/])"),  # a long base64 run
    ]
    VMID = re.compile(r"(?i)\b(?:vmid|vm_id|template_vmid|test_vm_id)\b[\"']?\s*[:=]\s*[\"']?\d")

    def test_no_address_vmid_or_token_shaped_string_in_any_manifest(self):
        for path in MANIFESTS:
            text = path.read_text(encoding="utf-8")
            if path == IAC / "site" / "site-values.yaml":
                # The one file whose VALUES are site data, by design, once a reviewed pull request sets them
                # (SiteValues holds their shape). Its comments are still scanned.
                text = re.sub(r'(?m)^(  [a-z_0-9]+): (?:".*"|\|\n(?:    .*\n)+)$', r'\1: ""', text)
            if path == IAC / "openbao-ca.yaml":  # the public root CA, compared with its one source in class Credentials
                text = re.sub(r"(?s)    -----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----\n", "", text)
            # The two hashes of a committed spec: generated, or written by an approval (class Approval).
            text = re.sub(r'(spec-sha256(?:: |, value: ))"[0-9a-f]{64}"', r'\1""', text)
            with self.subTest(path=path.relative_to(REPO).as_posix()):
                self.assertEqual(self.IPV4.findall(text), [], "a literal address")
                self.assertEqual(self.VMID.findall(text), [], "a literal VMID")
                for shape in self.TOKEN_SHAPES:
                    self.assertEqual(shape.findall(text), [], shape.pattern)

    def test_the_patterns_do_catch_what_they_are_for(self):
        self.assertTrue(self.IPV4.search("cidr: 192.0.2.10/32"))
        self.assertFalse(self.IPV4.search("version 0.17.0 and v1.12.1"))
        self.assertTrue(self.VMID.search('template_vmid: "9000"'))
        self.assertFalse(self.VMID.search('template_vmid: ""'))
        samples = [
            "iac@pve!vm=0f8fad5b-d9cb-469f-a165-70867728950e",
            "token hvs." + "A" * 24,
            "-----BEGIN PRIVATE KEY-----",
            "passphrase " + "ab" * 32,
        ]
        for sample in samples:
            self.assertTrue(any(s.search(sample) for s in self.TOKEN_SHAPES), sample)
        self.assertFalse(any(s.search("tag: v0.17.0@sha256:" + "ab" * 32) for s in self.TOKEN_SHAPES))


class Namespaces(unittest.TestCase):
    def setUp(self):
        self.docs = approval.built(IAC)

    def test_two_pairs_of_namespaces_and_the_ones_with_the_state_go_last_of_all(self):
        """Stage 4 of the teardown, by two reviewed values: Flux's garbage collection skips a namespace that says `disabled`,
        and it may say `enabled` only when every workspace is destroyed, which the OpenBao side's `absent` stands for."""
        namespaces = {d["metadata"]["name"]: d for d in of_kind(self.docs, "Namespace")}
        self.assertEqual(sorted(namespaces), sorted(n + end for n in (SDN_NS, VM_NS) for end in ("", "-controller")))
        (config,) = [d["data"] for d in self.docs if d["metadata"]["name"] == "openbao-relay-agent-iac-provision-config"]
        gone = config["RELAY_AGENT_IAC_PROVISION_MODE"] == "absent" and config["RELAY_AGENT_IAC_ABSENT_CONFIRM"].startswith("workspaces-destroyed")
        prune = {namespaces[name]["metadata"]["annotations"]["kustomize.toolkit.fluxcd.io/prune"] for name in (SDN_NS, VM_NS)}
        self.assertEqual(len(prune), 1, "both or neither")
        self.assertLessEqual(prune, {"disabled", "enabled"} if gone else {"disabled"})
        for name, doc in namespaces.items():
            self.assertEqual(doc["metadata"]["labels"]["pod-security.kubernetes.io/enforce"], "restricted", name)

    def test_every_job_placed_beside_the_runners_meets_the_restricted_standard(self):
        """The namespace enforces it, so a pod that does not is refused by the API server and its Job never runs."""
        def pods(node):
            if isinstance(node, dict):
                if isinstance(node.get("containers"), list):
                    yield node
                for value in node.values():
                    yield from pods(value)
            elif isinstance(node, list):
                for value in node:
                    yield from pods(value)

        found = 0
        for path in sorted((APPS / "relay-agent-jobs").rglob("*.yaml")):
            for doc in docs_of(path):
                if doc.get("kind") not in ("Job", "CronJob", "Pod", "Deployment"):
                    continue
                if doc["metadata"].get("namespace") != VM_NS:
                    continue
                for pod in pods(doc):
                    found += 1
                    label = f"{path.name}: {doc['metadata']['name']}"
                    level = pod.get("securityContext") or {}
                    for field in ("hostNetwork", "hostPID", "hostIPC"):
                        self.assertFalse(pod.get(field), label)
                    for volume in pod.get("volumes") or []:
                        self.assertTrue(set(volume) - {"name"} <= {"configMap", "csi", "downwardAPI", "emptyDir", "ephemeral",
                                                                   "persistentVolumeClaim", "projected", "secret"}, label)
                    for container in pod["containers"] + (pod.get("initContainers") or []):
                        own = container.get("securityContext") or {}
                        self.assertIs(own.get("allowPrivilegeEscalation"), False, label)
                        self.assertEqual(own.get("capabilities", {}).get("drop"), ["ALL"], label)
                        self.assertIs(own.get("runAsNonRoot", level.get("runAsNonRoot")), True, label)
                        self.assertNotEqual(own.get("runAsUser", level.get("runAsUser")), 0, label)
                        self.assertEqual((own.get("seccompProfile") or level.get("seccompProfile") or {}).get("type"),
                                         "RuntimeDefault", label)
                        self.assertFalse(any("hostPort" in port for port in container.get("ports") or []), label)
        self.assertGreaterEqual(found, 3)

    def test_every_identity_of_the_applier_ends_at_its_own_namespace(self):
        for namespace in (SDN_NS, VM_NS):
            here = [d for d in self.docs if d["metadata"].get("namespace") == namespace]
            roles = {d["metadata"]["name"]: d for d in of_kind(here, "Role")}
            self.assertEqual(sorted(roles), ["tf-runner", "tofu-controller"])
            self.assertIn("tf-runner", [d["metadata"]["name"] for d in of_kind(here, "ServiceAccount")])
            for binding in of_kind(here, "RoleBinding"):
                name = binding["metadata"]["name"]
                self.assertEqual(binding["roleRef"], {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": name})
                home = site.controller_namespace(namespace) if name == "tofu-controller" else namespace
                self.assertEqual(binding["subjects"], [{"kind": "ServiceAccount", "name": name, "namespace": home}])
            for role in roles.values():
                for rule in role["rules"]:
                    self.assertNotIn("*", rule["resources"] + rule["verbs"] + rule["apiGroups"])

    def test_default_deny_and_the_runner_allowance(self):
        for namespace in (SDN_NS, VM_NS):
            here = [d for d in self.docs if d["metadata"].get("namespace") == namespace]
            policies = {d["metadata"]["name"]: d["spec"] for d in of_kind(here, "NetworkPolicy")}
            deny = policies["default-deny"]
            self.assertEqual(deny["podSelector"], {}, "every pod of the namespace, not only runners")
            self.assertEqual(sorted(deny["policyTypes"]), ["Egress", "Ingress"])
            self.assertFalse({"ingress", "egress"} & set(deny))
            # Only the controller of the SAME pair speaks to a runner.
            for rule in policies["tf-runner"]["ingress"]:
                for peer in rule["from"]:
                    self.assertEqual(peer["namespaceSelector"], {"matchLabels": {"kubernetes.io/metadata.name": f"{namespace}-controller"}})
                    self.assertIn("podSelector", peer)
            (own,) = [d["spec"] for d in of_kind(self.docs, "NetworkPolicy") if d["metadata"]["name"] == "default-deny"
                      and d["metadata"]["namespace"] == f"{namespace}-controller"]
            self.assertEqual((own["podSelector"], sorted(own["policyTypes"])), ({}, ["Egress", "Ingress"]))
            runner = policies["relay-agent-iac-runner"]
            self.assertEqual(runner["podSelector"], {"matchLabels": {"app.kubernetes.io/name": "tf-runner"}})
            self.assertEqual(runner["policyTypes"], ["Egress"])
            self.assertNotIn("ingress", runner)
            (rule,) = runner["egress"]
            self.assertEqual(rule["ports"], [{"port": 8006, "protocol": "TCP"}])
            (block,) = rule["to"]
            self.assertEqual(list(block), ["ipBlock"], "one address block: the Proxmox API")
            self.assertNotIn("except", block["ipBlock"])
            for name, spec in policies.items():
                if name != "relay-agent-iac-runner":
                    self.assertNotIn("ipBlock", yaml.safe_dump(spec), "nothing else is reached by address")
            (cilium,) = [d for d in of_kind(here, "CiliumNetworkPolicy") if d["metadata"]["name"] == "relay-agent-iac-runner-provider"]
            self.assertEqual(cilium["spec"]["endpointSelector"], {"matchLabels": {"app.kubernetes.io/name": "tf-runner"}})
            names = [f for rule in cilium["spec"]["egress"] for f in rule.get("toFQDNs", [])]
            self.assertTrue(names)
            for fqdn in names:
                self.assertEqual(list(fqdn), ["matchName"], "an exact name, never a pattern")
            # DNS is no way out (ADR 0052, condition 11): the names it connects to and the cluster's own, and no second
            # allowance of port 53 for the runner, which Cilium would add up to "every name".
            lookups = [n for rule in cilium["spec"]["egress"] for p in rule["toPorts"] for n in p.get("rules", {}).get("dns", [])]
            self.assertEqual(lookups, [{"matchPattern": "**.cluster.local"}, *names])
            others = [spec for name, spec in policies.items()] + [
                d["spec"] for d in of_kind(here, "CiliumNetworkPolicy") if d["metadata"]["name"] != "relay-agent-iac-runner-provider"]
            self.assertFalse([s for s in others if re.search(r"port: '?53'?\b", yaml.safe_dump(s))])
            for rule in cilium["spec"]["egress"]:
                self.assertFalse({"toCIDR", "toCIDRSet"} & set(rule))
                self.assertNotIn("world", rule.get("toEntities", []))
                self.assertNotIn("all", rule.get("toEntities", []))
        for doc in docs_of(IAC / "networkpolicy.yaml"):
            if doc["kind"] == "NetworkPolicy":
                with self.assertRaises(ValueError):  # the committed literal is not a CIDR
                    ipaddress.ip_network(doc["spec"]["egress"][0]["to"][0]["ipBlock"]["cidr"])


class Credentials(unittest.TestCase):
    def setUp(self):
        self.docs = approval.built(IAC)

    def test_each_namespace_reads_its_own_token_and_never_the_other(self):
        expected = {
            SDN_NS: {"relay-agent-iac/pve-sdn", "relay-agent-iac/state-encryption-sdn"},
            VM_NS: {"relay-agent-iac/pve-vm", "relay-agent-iac/state-encryption-vm"},
        }
        for namespace, short in ((SDN_NS, "sdn"), (VM_NS, "vm")):
            here = [d for d in self.docs if d["metadata"].get("namespace") == namespace]
            (store,) = of_kind(here, "SecretStore")
            vault = store["spec"]["provider"]["vault"]
            self.assertEqual(vault["server"], "https://openbao.openbao.svc:8200")
            self.assertEqual((vault["path"], vault["version"]), ("af", "v2"))
            auth = vault["auth"]["kubernetes"]
            self.assertEqual(auth["mountPath"], "kubernetes")
            self.assertEqual(auth["role"], f"af-app-relay-agent-iac-{short}")
            self.assertEqual(auth["serviceAccountRef"], {"name": f"relay-agent-iac-{short}-eso"})
            (sa,) = [d for d in of_kind(here, "ServiceAccount") if d["metadata"]["name"].endswith("-eso")]
            self.assertEqual(sa["metadata"]["name"], f"relay-agent-iac-{short}-eso")
            self.assertIs(sa["automountServiceAccountToken"], False)
            # The public CA, never a certificate of it with its key: module code reads every Secret of this namespace.
            self.assertEqual(of_kind(here, "Certificate"), [])
            self.assertEqual(vault["caProvider"], {"type": "ConfigMap", "name": "relay-agent-iac-openbao-ca", "key": "ca.crt"})
            (ca,) = [d for d in of_kind(here, "ConfigMap") if d["metadata"]["name"] == vault["caProvider"]["name"]]
            self.assertEqual(ca["data"], {"ca.crt": (REPO / "ansible/roles/openbao_agent/files/ailab-root-ca.crt").read_text(encoding="utf-8")})
            remote = set()
            for es in of_kind(here, "ExternalSecret"):
                self.assertEqual(es["spec"]["secretStoreRef"], {"name": store["metadata"]["name"], "kind": "SecretStore"})
                self.assertNotIn("dataFrom", es["spec"], "named fields only, never a whole document or a search")
                remote |= {d["remoteRef"]["key"] for d in es["spec"]["data"]}
            self.assertEqual(remote, expected[namespace], namespace)

    def test_every_credential_secret_is_kept_out_of_backups_and_holds_exactly_its_keys(self):
        externals = of_kind(self.docs, "ExternalSecret")
        self.assertEqual(len(externals), 4, "per namespace the Proxmox token and the state passphrase, and nothing else")
        for es in externals:
            target = es["spec"]["target"]
            name = f"{es['metadata']['namespace']}/{target['name']}"
            self.assertEqual(target["template"]["metadata"]["labels"]["velero.io/exclude-from-backup"], "true", name)
            self.assertEqual(target["template"]["mergePolicy"], "Replace", name)
            self.assertEqual(target["creationPolicy"], "Owner", name)
            self.assertEqual(target["name"], es["metadata"]["name"])
        # No Secret object is committed: every credential is rendered by ESO from OpenBao.
        self.assertEqual(of_kind(self.docs, "Secret"), [])

    def test_the_state_encryption_document_is_enforced_for_state_and_plan(self):
        for es in of_kind(self.docs, "ExternalSecret"):
            if es["metadata"]["name"] != "relay-agent-iac-state-encryption":
                continue
            hcl = es["spec"]["target"]["template"]["data"]["TF_ENCRYPTION"]
            self.assertIn('key_provider "pbkdf2"', hcl)
            self.assertIn('method "aes_gcm"', hcl)
            self.assertEqual(hcl.count("enforced = true"), 2)
            self.assertRegex(hcl, r"(?s)state \{.*?enforced = true.*?\}.*plan \{.*?enforced = true")
            self.assertEqual(hcl.count("{{ .passphrase }}"), 1)
            self.assertNotIn("fallback", hcl, "no unencrypted fallback")
            self.assertTrue(hcl.startswith('{{- if not (regexMatch "^[0-9a-f]{64}$" .passphrase) }}{{ fail '), "no escaping needed")


class OpenBaoProvision(unittest.TestCase):
    def setUp(self):
        docs = docs_of(IAC / "openbao-provision-job.yaml")
        self.config = next(d for d in docs if d["metadata"]["name"].endswith("-provision-config"))
        self.script = next(d for d in docs if "provision.sh" in d.get("data", {}))["data"]["provision.sh"]
        (self.job,) = of_kind(docs, "Job")

    def test_each_k8s_auth_role_is_bound_to_exactly_one_serviceaccount_and_one_namespace(self):
        whole = re.findall(r"(?m)^write_role +(\S+) +(\S+) +(\S+)(?: +(\S+))?$", self.script)
        calls = [call[:3] for call in whole]
        audiences = {call[0]: call[3] for call in whole}
        self.assertEqual(
            sorted(calls),
            [
                ("af-app-relay-agent-iac-sdn", "relay-agent-iac-sdn-eso", SDN_NS),
                ("af-app-relay-agent-iac-vm", "relay-agent-iac-vm-eso", VM_NS),
                ("af-app-relay-agent-vm-gate", "relay-agent-gate-eso", "relay-agent-gate"),
                ("af-app-relay-vm-agent", "relay-vm-agent-eso", "relay-vm-agent"),
                ("relay-agent-host-signer", "relay-agent-host-signer", "relay-agent-release"),
            ],
        )
        for field in [f for call in calls for f in call]:
            self.assertNotRegex(field, r"[,*]", "one name, never a list or a glob")
        self.assertEqual(len({c[0] for c in calls}), 5)
        self.assertEqual(len({c[1] for c in calls}), 5, "one ServiceAccount per role")
        # Every k8s-auth role write in the script goes through write_role, which pins every binding field, or through short_login,
        # which does the same for the policy signer's and the two of the bootstrap: the account has the role's name.
        self.assertEqual(len(re.findall(r'bao write "\$role"', self.script)), 2)
        self.assertNotRegex(self.script, r"bao write\s+\"?auth/kubernetes/role")
        body = self.script[self.script.index("short_login() {") :]
        body = body[: body.index("\n}\n")]
        for pinned in ('bound_service_account_names="$1"', 'bound_service_account_namespaces="$2"',
                       'bound_service_account_namespace_selector=""', 'audience="$3"', 'token_bound_cidrs=""', 'token_policies="$1"',
                       "token_no_default_policy=true", "token_ttl=10m", "token_max_ttl=10m", "token_explicit_max_ttl=10m", "token_period=0",
                       'token_num_uses="$4"'):
            self.assertIn(pinned, body)
        self.assertEqual(re.findall(r"(?m)^ *short_login (.+?) \|\|", self.script),
                         ['"$FLEET_POLICY" relay-agent-release openbao-relay-fleet-policy 2', '"$1" "$LOGIN_NAMESPACE" "$LOGIN_AUDIENCE" "$2"'])
        body = self.script[self.script.index("write_role() {") :]
        for pinned in (
            'bound_service_account_names="$2"',
            'bound_service_account_namespaces="$3"',
            'bound_service_account_namespace_selector=""',
            'token_bound_cidrs=""',
            'token_policies="$1"',
            'audience="${4:-}"',
            '[ "$got" = "${4:-}" ]',
        ):
            self.assertIn(pinned, body)
        for check in ('"[$1]"', '"[$2]"', '"[$3]"'):
            self.assertIn(check, body, "read back as the exact list")
        # ... and each role is the one a SecretStore of that namespace logs in with: the two applier stores
        # here, the R1 gate's store in kubernetes/apps/relay-agent-jobs and the VM agent's in
        # kubernetes/apps/relay-agent-runtime. The fifth is the signer's: below.
        jobs_rbac = APPS / "relay-agent-jobs" / "rbac.yaml"
        stores = of_kind(base_docs(), "SecretStore") + (of_kind(docs_of(jobs_rbac), "SecretStore") if jobs_rbac.is_file() else [])
        stores += of_kind(docs_of(APPS / "relay-agent-runtime" / "credentials.yaml"), "SecretStore")
        logins = {(d["metadata"]["namespace"], d["spec"]["provider"]["vault"]["auth"]["kubernetes"]["role"]):
                  d["spec"]["provider"]["vault"]["auth"]["kubernetes"]["serviceAccountRef"]["name"] for d in stores}
        if jobs_rbac.is_file():
            self.assertEqual(sorted(logins), sorted((namespace, role) for role, _, namespace in calls
                                                    if role != "relay-agent-host-signer"),
                             "every SecretStore login has a role, and every role a SecretStore")
        for role, sa, namespace in calls:
            if (namespace, role) in logins:
                self.assertEqual(logins[(namespace, role)], sa)
        # The audience of a login (ADR 0051) is the one its store asks the token for, and External Secrets adds no other.
        asked = {d["spec"]["provider"]["vault"]["auth"]["kubernetes"]["role"]:
                 d["spec"]["provider"]["vault"]["auth"]["kubernetes"]["serviceAccountRef"].get("audiences", []) for d in stores}
        for role, audience in audiences.items():
            self.assertEqual(asked.get(role, []), [audience] if audience else [], role)
        self.assertEqual(audiences["af-app-relay-vm-agent"], "openbao-relay-vm-agent")

    def policies(self):
        found = {}
        for match in re.finditer(r'(?ms)^bao policy write "\$(\w+)" - <<\'?EOF\'?\n(.*?)^EOF$', self.script):
            found[match.group(1)] = match.group(2)
        return found

    def test_the_policies_grant_what_the_design_says_and_nothing_wider(self):
        p = self.policies()
        self.assertEqual(sorted(p), ["AGENT_POLICY", "BOOTSTRAP_POLICY", "FLEET_POLICY", "GATE_POLICY", "KEY_POLICY", "SDN_POLICY", "SIGNER_POLICY",
                                     "VM_POLICY"])
        paths = {k: re.findall(r'path "([^"]+)" \{ capabilities = \[([^\]]*)\] \}', v) for k, v in p.items()}
        self.assertIn("\nFACTS=host-facts\nFACTS_PATH=relay-agent-iac/$FACTS\n", self.script)
        for name, body in p.items():
            self.assertEqual(len(paths[name]), len(body.strip().splitlines()), f"{name}: a line is not a plain path grant")
            for path, _ in paths[name]:
                self.assertNotRegex(path, r"[*+]", f"{name}: no glob")
        self.assertEqual(
            paths["SDN_POLICY"],
            [("af/data/relay-agent-iac/pve-sdn", '"read"'), ("af/data/relay-agent-iac/state-encryption-sdn", '"read"')],
        )
        self.assertEqual(
            paths["VM_POLICY"],
            [
                ("af/data/relay-agent-iac/pve-vm", '"read"'),
                ("af/data/relay-agent-iac/state-encryption-vm", '"read"'),
            ],
        )
        token_paths = [
            "af/data/relay-agent-iac/pve-sdn",
            "af/data/relay-agent-iac/pve-vm",
            "af/data/relay-agent-vm/provider-test",
            "af/data/relay-agent-vm/provider",
        ]
        self.assertEqual(
            paths["BOOTSTRAP_POLICY"],
            [(t, '"create", "update"') for t in token_paths + ["af/data/relay-agent-iac/host-facts"]]
            # A token may ask about ITSELF (so that the bootstrap can refuse a wrong token before it creates
            # anything on Proxmox) and end itself. It reads the DEFINITION of the logins this Job writes and the
            # METADATA of two documents, so that the bootstrap refuses when a part is missing. It reads no
            # document, not even one it wrote.
            + [("auth/token/lookup-self", '"read"'), ("sys/capabilities-self", '"update"')]
            + [(f"auth/kubernetes/role/{role}", '"read"') for role in
               ("af-app-relay-agent-iac-sdn", "af-app-relay-agent-iac-vm", "af-app-relay-agent-vm-gate", "af-app-relay-vm-agent",
                "relay-agent-host-signer")]
            + [(f"af/metadata/relay-agent-iac/{name}", '"read"') for name in ("state-encryption-sdn", "state-encryption-vm")]
            + [("auth/token/revoke-self", '"update"')],
        )
        self.assertNotRegex(p["BOOTSTRAP_POLICY"], r'af/data/[^"]*" \{ capabilities = \[[^\]]*"read"')
        self.assertEqual(
            paths["SIGNER_POLICY"],
            [("transit/sign/${KEY}/sha2-256", '"update"'), ("transit/keys/${KEY}", '"read"'),
             # The hosts' public facts, which its report publishes. It can write none of them.
             ("af/data/relay-agent-iac/${FACTS}", '"read"')],
        )
        # The login that every Proxmox host makes reads one public key.
        self.assertEqual(paths["KEY_POLICY"], [("transit/keys/${KEY}", '"read"')])
        self.assertIn("\nKEY_POLICY=relay-agent-release-key-read\n", self.script)
        # The R1 gate reads the provider's TEST token and nothing else; never the production one.
        self.assertEqual(paths["GATE_POLICY"], [("af/data/relay-agent-vm/provider-test", '"read"')])
        # The VM agent's login reads the production one and nothing else.
        self.assertEqual(paths["AGENT_POLICY"], [("af/data/relay-agent-vm/provider", '"read"')])
        # The runtime tokens of the Relay provider are not readable by either applier role.
        for name in ("SDN_POLICY", "VM_POLICY"):
            self.assertNotIn("relay-agent-vm/", p[name])
        self.assertNotIn("relay-agent-iac/", p["GATE_POLICY"])

    def test_the_signer_of_the_agents_policy_may_sign_and_read_and_nothing_else(self):
        """Word for word: no export, no backup, no setting, no turn of the key, no other key and no list."""
        self.assertEqual(self.policies()["FLEET_POLICY"], 'path "transit/sign/relay-fleet-policy" { capabilities = ["update"] }\n'
                                                          'path "transit/keys/relay-fleet-policy" { capabilities = ["read"] }\n')
        self.assertIn("\nFLEET_KEY=relay-fleet-policy\nFLEET_POLICY=relay-agent-policy-signer\n", self.script)
        # What may be written to the keys, in the teardown too: that one gets its creation, while the list says that it is not there.
        writes = [line.strip() for line in re.findall(r"(?m)^ *bao (?:write|delete)[^\n]*/keys/[^\n]*$", self.script)]
        made = 'bao write -f "${TRANSIT}/keys/${FLEET_KEY}" type=ed25519 exportable=false allow_plaintext_backup=false auto_rotate_period=0 >/dev/null'
        self.assertEqual(writes, [
            'bao write "${TRANSIT}/keys/${KEY}/config" deletion_allowed=true >/dev/null', 'bao delete "${TRANSIT}/keys/${KEY}" >/dev/null',
            'bao write -f "${TRANSIT}/keys/${KEY}" type=ecdsa-p256 exportable=false allow_plaintext_backup=false >/dev/null', made])
        self.assertIn(f'\nif not_in "${{TRANSIT}}/keys" "$FLEET_KEY"; then\n  {made}\nfi\n', self.script)

    def test_the_signer_is_a_serviceaccount_and_no_token_of_it_exists(self):
        """The login is the CronJob's own ServiceAccount: nothing that signs is stored, in the forge least of all."""
        self.assertNotIn("auth/token/roles/$SIGNER_POLICY", self.script)
        self.assertNotRegex(self.script, r"bao token create|auth/token/create", "the Job mints no token")
        release = load(sorted((APPS / "relay-agent-release").glob("*.yaml")))
        (cron,) = [d for d in of_kind(release, "CronJob") if d["metadata"]["name"] == "relay-agent-host-signer"]
        pod = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        env = {e["name"]: e["value"] for e in pod["containers"][0]["env"]}
        self.assertIn(f"\nwrite_role {env['OPENBAO_ROLE']} {pod['serviceAccountName']} {cron['metadata']['namespace']}\n",
                      self.script)
        self.assertIn(f"\nSIGNER_POLICY={env['OPENBAO_ROLE']}\n", self.script)

    def test_the_two_logins_of_the_bootstrap(self):
        """What the Job makes of them is in the two tests of its script; here, that the parts of the repository agree."""
        names = ["relay-agent-iac-bootstrap", "relay-agent-release-key-read"]
        self.assertIn('\nLOGIN_ROLES="$BOOTSTRAP_POLICY $KEY_POLICY"\nLOGIN_NAMESPACE=relay-agent-bootstrap\nLOGIN_AUDIENCE=relay-agent-bootstrap ',
                      self.script)
        self.assertIn("\nOPEN_AT_MOST_S=43200 ", self.script)
        self.assertIn(f"\nBOOTSTRAP_POLICY={names[0]}\n", self.script)
        self.assertNotRegex(self.script, r"bao write \S*auth/token/roles", "nobody mints a token with the root login")
        # Closed before anything that can refuse, opened as the last thing.
        run = self.script[self.script.index("# ---- 1. The mounts") :]
        self.assertLess(run.index("\nclose_logins\n"), run.index("mount_is "))
        self.assertGreater(run.index('open_login "$BOOTSTRAP_POLICY" 0 && open_login "$KEY_POLICY" 1'), run.index("# ---- 7. No Proxmox token"))
        accounts = {d["metadata"]["name"]: d for d in of_kind(load(sorted((APPS / "relay-agent-release").glob("*.yaml"))), "ServiceAccount")}
        bound = {s["name"] for d in load(sorted((APPS / "relay-agent-release").glob("*.yaml"))) if d["kind"].endswith("RoleBinding")
                 for s in d["subjects"]}
        for name in names:
            self.assertEqual(accounts[name]["metadata"]["namespace"], "relay-agent-bootstrap")
            self.assertIs(accounts[name]["automountServiceAccountToken"], False)
            self.assertNotIn(name, bound, "it holds no right in the cluster")
        # A teardown that waits for its confirm value does not keep them.
        absent = self.script[self.script.index("# ---- absent: teardown") : self.script.index("# ---- 1. The mounts")]
        self.assertLess(absent.index("\n  close_logins\n"), absent.index("REFUSING: absent mode"))

    def test_the_script_writes_no_proxmox_token_and_no_secret_reaches_argv(self):
        present = self.script[self.script.index("# ---- 1. The mounts") :]
        self.assertNotRegex(present, r"pve-sdn\"? [a-z_]+=|pve-vm\"? [a-z_]+=")
        puts = re.findall(r"bao kv put -[^\n]*", self.script)
        self.assertEqual(len(puts), 1, puts)
        self.assertIn('-cas=0 -mount="$KV" "$STATE_PATH" passphrase=-', puts[0])
        # One passphrase per namespace (ADR 0052): a runner that leaks its own opens no other state.
        self.assertIn('\nSTATE_PATHS="relay-agent-iac/state-encryption-sdn relay-agent-iac/state-encryption-vm"\n', self.script)
        self.assertNotRegex(self.script, r"echo[^\n]*\$pp\b")
        self.assertNotRegex(self.script, r"set -x|xtrace")
        self.assertIn("sys/tools/random/32", self.script)
        self.assertNotIn("urandom", self.script, "the passphrase is generated inside OpenBao")

    def test_the_draft_inputs_refuse(self):
        data = self.config["data"]
        self.assertEqual(data["RELAY_AGENT_HOST_SIGNING_KEY"], "", "replaced from site-values.yaml, never typed here")
        self.assertIn(data["RELAY_AGENT_IAC_PROVISION_MODE"], ("present", "absent"))
        if data["RELAY_AGENT_IAC_PROVISION_MODE"] == "present":
            self.assertEqual(data["RELAY_AGENT_IAC_ABSENT_CONFIRM"], "")
        refuse = self.script.index("REFUSING: RELAY_AGENT_HOST_SIGNING_KEY is empty")
        self.assertLess(refuse, self.script.index("bao token lookup"), "refused before the vault is touched")

    def test_a_changed_input_replaces_the_job_without_a_hand_bumped_annotation(self):
        """And the container has each from the Job's own annotations: a new pod can be given the ConfigMap as it was before the merge."""
        for values, config in ((SAMPLE_SITE, {}), (dict(SAMPLE_SITE, signing_key_name="another-key"), {}),
                               (dict(SAMPLE_SITE, signing_key_name="another-key"), {"RELAY_AGENT_HOST_SIGNING_KEY_PREVIOUS": "the-key-before"}),
                               (dict(SAMPLE_SITE, bootstrap_open_until="closed"), {}),
                               (SAMPLE_SITE, {"RELAY_AGENT_IAC_PROVISION_MODE": "absent",
                                              "RELAY_AGENT_IAC_ABSENT_CONFIRM": "workspaces-destroyed"})):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "relay-agent-iac"
                shutil.copytree(IAC, root)
                job_file = root / "openbao-provision-job.yaml"
                text = job_file.read_text(encoding="utf-8")
                for key, value in config.items():
                    text, count = re.subn(rf"(?m)^  {key}: .*$", f'  {key}: "{value}"', text)
                    self.assertEqual(count, 1, key)
                job_file.write_bytes(text.encode("utf-8"))
                rendered = approval.built(root, values)
            data = next(d for d in rendered if d["metadata"]["name"].endswith("-provision-config"))["data"]
            (job,) = of_kind(rendered, "Job")
            notes = job["spec"]["template"]["metadata"]["annotations"]
            self.assertEqual(data["RELAY_AGENT_HOST_SIGNING_KEY"], values["signing_key_name"])
            self.assertEqual(data["RELAY_AGENT_IAC_STATE_MAY_GENERATE"], values["state_may_generate"])
            self.assertEqual(data["RELAY_AGENT_BOOTSTRAP_OPEN_UNTIL"], values["bootstrap_open_until"])
            self.assertEqual({key: data[key] for key in config}, config)
            # Every setting of the ConfigMap has its row, the next one that somebody adds too, and an annotation of its own.
            (container,) = job["spec"]["template"]["spec"]["containers"]
            rows = {e["name"]: re.fullmatch(r"metadata\.annotations\['(.+)'\]", e["valueFrom"]["fieldRef"]["fieldPath"])[1]
                    for e in container["env"] if "fieldRef" in e.get("valueFrom", {})}
            self.assertEqual(rows.pop("SCRIPT_HASH"), "checksum/provision-script")
            self.assertEqual({name: notes.get(key) for name, key in rows.items()}, data)
            self.assertEqual(sorted(rows.values()), sorted(key for key in notes if key.startswith("relay-agent-iac/provision-")))
            self.assertNotIn("envFrom", container)
        # And what the script asks for is what the ConfigMap has.
        self.assertEqual(set(re.findall(r'(?m)^[A-Z_]+="\$\{(RELAY_\w+):-\}"$', self.script)), set(self.config["data"]))

    def test_the_job_runs_the_script_of_its_annotation_or_none(self):
        """Its own command, with another directory for the mount: a new pod can be given the ConfigMap as it was before the merge, and the
        kubelet can bring another one while the command runs."""
        (container,) = self.job["spec"]["template"]["spec"]["containers"]
        (given,) = [e for e in container["env"] if e["name"] == "SCRIPT_HASH"]
        self.assertEqual(given["valueFrom"], {"fieldRef": {"fieldPath": "metadata.annotations['checksum/provision-script']"}})
        self.assertEqual((container["command"][:2], "args" in container), (["/bin/sh", "-c"], False))
        self.assertLess(len(self.script.encode("utf-8")), 128 * 1024, "the most that Linux takes as one argument")
        text = self.script.replace("set -eu\n", "echo 'the script ran'; exit 0\n", 1)
        self.assertNotEqual(text, self.script)

        def recipe(content):  # as in the test below
            return hashlib.sha256((content + "\n").encode("utf-8")).hexdigest()[:12]
        right, empty = recipe(text), recipe("")
        another = "#!/bin/sh\ncommand -p cat \"$@\" || exit 1\necho 'echo another one' > provision.sh\n"
        fails, says = "#!/bin/sh\nexit 1\n", f"#!/bin/sh\ncommand -p cat >/dev/null\necho '{right}  -'\nexit 1\n"
        no_hash, no_script = "the Job's annotation has no hash of its script: '{}'", "the script cannot be read"
        no_sum = "the sum of the script cannot be made"
        other = "this pod was given the script '{}', and its Job is for '{}'"
        for wanted, tools, refusal in (
                (right, {}, None), (right, {"cat": another}, None),
                *((wanted, {}, other.format(right, wanted)) for wanted in (hashlib.sha256(text.encode("utf-8")).hexdigest()[:12], "0" * 12)),
                *((wanted, {}, no_hash.format(wanted)) for wanted in ("", right[:11], right + "0", "g" * 12)),
                *(("", {name: fails}, no_hash.format("")) for name in ("cat", "sha256sum")),
                *((right, {"sha256sum": stage}, no_sum) for stage in (fails, says)),
                *((wanted, {"cat": fails}, no_script) for wanted in (right, empty))):
            with self.subTest(wanted=wanted, tools=tools), tempfile.TemporaryDirectory() as tmp:
                Path(tmp, "provision.sh").write_bytes(text.encode("utf-8"))
                for name, content in tools.items():
                    Path(tmp, name).write_bytes(content.encode("utf-8"))
                    Path(tmp, name).chmod(0o755)
                done = subprocess.run(["sh", *(part.replace("/scripts/", "./") for part in container["command"][1:])], cwd=tmp, text=True,
                                      env={"PATH": f"{tmp}{os.pathsep}{os.environ['PATH']}", "SCRIPT_HASH": wanted}, timeout=60,
                                      stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                self.assertEqual((done.returncode, done.stdout, done.stderr),
                                 (1, "", f"REFUSING: {refusal}\n") if refusal else (0, "the script ran\n", ""))
                if "cat" in tools and refusal is None:
                    self.assertEqual(Path(tmp, "provision.sh").read_text(encoding="utf-8"), "echo another one\n", "it was there in time")

    def test_a_changed_script_replaces_the_job(self):
        """The recipe is in the Job's comment; `yq -r` writes a newline after the value."""
        want = hashlib.sha256((self.script + "\n").encode("utf-8")).hexdigest()[:12]
        self.assertEqual(self.job["spec"]["template"]["metadata"]["annotations"]["checksum/provision-script"], want)
        # Nothing else of that ConfigMap is mounted, and the Job's own annotations are not in its template.
        (script,) = [d for d in docs_of(IAC / "openbao-provision-job.yaml") if "provision.sh" in d.get("data", {})]
        self.assertEqual((set(script["data"]), "binaryData" in script), ({"provision.sh"}, False))
        self.assertNotIn("checksum/provision-script", self.job["metadata"]["annotations"])

    def test_the_job_follows_the_sibling_provision_jobs(self):
        self.assertEqual(self.job["metadata"]["namespace"], "openbao")
        self.assertEqual(self.job["metadata"]["annotations"]["kustomize.toolkit.fluxcd.io/force"], "enabled")
        pod = self.job["spec"]["template"]["spec"]
        self.assertIs(pod["automountServiceAccountToken"], False)
        (container,) = pod["containers"]
        sibling = (APPS / "infrastructure" / "security" / "openbao" / "relay-budget-provision-job.yaml").read_text(encoding="utf-8")
        version, _, digest = container["image"].partition("@")
        self.assertIn(f"image: {version}\n", sibling, "the same version of the CLI as the sibling Jobs")
        self.assertRegex(digest, r"^sha256:[0-9a-f]{64}$", "no tag decides what runs this script")
        env = {e["name"]: e for e in container["env"]}
        self.assertEqual(
            env["BAO_TOKEN"]["valueFrom"]["secretKeyRef"],
            {"name": "openbao-breakglass-token", "key": "root_token", "optional": False},
        )
        self.assertNotIn("envFrom", container, "its settings are rows of their own, out of its annotations")
        self.assertIs(container["securityContext"]["readOnlyRootFilesystem"], True)


class WhoMayApprove(unittest.TestCase):
    """Merging is the approval, and this estate has a reviewer that merges by itself (role pr_reviewer): a pull
    request of an author on its list, once both review bots are content and CI is green. An owner-only path is
    what it leaves to the owner.

    WHAT THIS HOLDS AND WHAT IT DOES NOT. It finds a file of this work that is missing from the list in this repository.
    The reviewers do not read that list: they run in packaged mode and read `policy.json` of the repository
    chifor/reviewer-coord, which no test here can see. So a green test says that the list the owner copies is complete, and
    never that a path is held."""

    # An approval; the overlay that destroys; the key the hosts trust; what starts the applier.
    OWNER_ONLY = tuple(f"kubernetes/apps/relay-agent-iac/{rel}" for rel in (
        "sdn/terraform-sdn.yaml", "vm/terraform-template.yaml", "vm/terraform-pool.yaml", "teardown/sdn/kustomization.yaml",
        "teardown/vm/kustomization.yaml", "site/site-values.yaml", "approval-admission.yaml")) + (
        "kubernetes/apps/clusters/ai/relay-agent-iac.yaml", "docs/keys/relay-agent-host-release.pub")
    # Every file of these families makes, shows, checks or carries out a decision: a new one is found here, not in an
    # incident. The two families of the other change are in the list before the files are in the tree.
    FAMILIES = (".gitea/workflows/relay-agent-*.yaml", "scripts/relay_agent_*.py", "scripts/relay-agent-*", "scripts/relay-agent-*/**/*",
                "kubernetes/apps/clusters/ai/relay-agent-*.yaml", "kubernetes/apps/relay-agent-*/**/*",
                "kubernetes/infra/relay-agent-*/**/*", "kubernetes/components/relay-vm-site-approvals/*", "kubernetes/components/relay-vm-sites/*",
                "kubernetes/components/relay-fleet-policy/*", "ansible/relay-agent-host.yml", "ansible/relay-agent-vm-*.yml",
                "ansible/roles/relay_agent_vm*/**/*", "ansible/roles/relay_agent_host_pull/**/*",
                "ansible/roles/relay_agent_outer_filter/**/*", "ansible/roles/relay_agent_sdn_guard/**/*",
                "ansible/roles/relay_agent_vnet_dns/**/*", "ansible/roles/openbao_agent/**/*", "ansible/host_vars/ai-node*.yml",
                "inventory/hosts.yml", "ansible/ansible.cfg", "ansible/group_vars/all.yml", "docs/keys/relay-*.pub",
                "kubernetes/edge/hostnames.yaml", "kubernetes/apps/apps/edge/proxy/**/*",
                "scripts/edge/agent_pins.py", "scripts/edge/render.py", "scripts/edge/smoke.py",
                "kubernetes/apps/infrastructure/monitoring/relay-agent-*-rules.yaml",
                "scripts/owner-ops/relay-agent-*", "scripts/tests/*relay_agent*", "scripts/tests/test-*relay-agent-*.sh",
                "scripts/tests/test_agent_pins.py", "tofu/relay-agent-*.tf",
                # What applies it, what starts and runs its checks, and what is done with the owner's token.
                "kubernetes/apps/clusters/ai/**/*", "kubernetes/apps/infrastructure/monitoring/kustomization.yaml",
                "kubernetes/apps/infrastructure/security/external-secrets/*", "kubernetes/apps/infrastructure/sources/external-secrets.yaml",
                "scripts/tests/test_workbricks_release.py", "ansible/roles/gitea_runner/**/*",
                "scripts/gitea-owner-*.sh", "scripts/owner-ops/*")
    # The checks the merge rule requires (feat/ailab-main-merge-rule), for as long as the file that lists them has none.
    REQUIRED = ("manifests / kustomize build + kubeconform (pull_request)", "rules-lint / promtool check rules (pull_request)",
                "script-tests / script unit tests (pull_request)")
    # What does the whole work of a file that is held: the same rule for it. Not every script a check runs (manifests.yaml
    # runs more than 30, most of other work): ADR 0052, condition 6, keeps the owner out of everybody's pull requests.
    DOES_THE_WORK = {".gitea/workflows/manifests.yaml": ("scripts/manifest-lint.sh",),
                     "scripts/manifest-lint.sh": ("scripts/manifest-paths.py",),
                     ".gitea/workflows/rules-lint.yaml": ("scripts/rules-lint.sh", "scripts/alertmanager-routes-lint.sh"),
                     ".gitea/workflows/gitea-merge-signing.yaml": ("scripts/tests/test-gitea-merge-signing.sh",),
                     "scripts/gitea-owner-merge.sh": ("scripts/gitea-api.sh", "scripts/fleet_pin_hold.py")}

    def setUp(self):
        self.reviewer = docs_of(REPO / "ansible/roles/pr_reviewer/defaults/main.yml")[0]

    def test_the_reviewer_never_merges_what_the_automation_proposes(self):
        listed = self.reviewer["pr_reviewer_merge_authors"] + [
            author for authors in self.reviewer["pr_reviewer_merge_authors_by_repo"].values() for author in authors]
        self.assertNotIn("gitea-actions", listed, "the login of the job token's user")

    def uncovered(self, reviewer, paths=None):
        """The paths a pull request may change without the owner. An entry ending in `/` covers what is under it."""
        entries = reviewer["pr_reviewer_owner_approval_paths_by_repo"].get("cchifor/ailab", [])
        return [path for path in (paths or self.OWNER_ONLY)
                if not any(path == entry or (entry.endswith("/") and path.startswith(entry)) for entry in entries)]

    def test_nobody_but_the_owner_can_merge_an_approval(self):
        self.assertEqual(self.uncovered(self.reviewer), [],
                         "add these to pr_reviewer_owner_approval_paths_by_repo (cchifor/ailab) in ansible/roles/pr_reviewer/"
                         "defaults/main.yml: without it a pull request of a bot that approves a plan is merged with no person")
        self.assertIn("chifor", self.reviewer["pr_reviewer_owner_approvers_by_repo"]["cchifor/ailab"])

    def test_every_file_that_decides_is_owner_only(self):
        for family in self.FAMILIES:
            files = sorted(p.relative_to(REPO).as_posix() for p in REPO.glob(family)
                           if p.is_file() and "__pycache__" not in p.parts and ".terraform" not in p.parts)
            self.assertTrue(files, family)
            self.assertEqual(self.uncovered(self.reviewer, files), [], family)
        # What dsh may do in the cluster: nothing. The file goes when dsh is retired, so no family names it.
        self.assertEqual(self.uncovered(self.reviewer, ["kubernetes/apps/apps/dsh/k8s-admin.yaml"]), [])
        # What the approval of a VM site consists of; two of these files are the hub's own.
        import relay_agent_pairing as pairing
        self.assertEqual(self.uncovered(self.reviewer, list(pairing.FILES)), [])

    def test_every_file_a_host_reads_as_root_is_owner_only(self):
        """The play a Proxmox host runs on itself, the roles it takes, and every file they name outside of themselves."""
        play = REPO / "ansible/relay-agent-host.yml"
        roles = set(re.findall(r"import_role:\n\s+name: (\w+)", play.read_text(encoding="utf-8")))
        self.assertIn("relay_agent_outer_filter", roles)
        files = [path for role in roles for path in (REPO / "ansible/roles" / role).rglob("*")
                 if path.is_file() and not {"tests", "__pycache__"} & set(path.parts)]
        named = set()
        for path in (play, *files):
            for up, rel in re.findall(r"playbook_dir(?: \}\}| ~ ')/(\.\./)?([\w./-]+)", path.read_text(encoding="utf-8")):
                named.add(rel if up else f"ansible/{rel}")
        named -= {"ansible/none", "ansible/roles"}  # a path that is not there on purpose, and the directory above the roles
        self.assertLess({"kubernetes/edge/lan-hosts.json", "scripts/relay_agent_firewall.py", "ansible/relay-agent-vm-image-inputs.yml"}, named)
        self.assertEqual([name for name in sorted(named) if not (REPO / name).exists()],
                         ["kubernetes/infra/relay-agent-firewall/generated/relay-agent-egress.sha256"], "generated in R3")
        paths = sorted(named | {path.relative_to(REPO).as_posix() for path in (play, *files)})
        self.assertEqual(self.uncovered(self.reviewer, [f"{p}/" if (REPO / p).is_dir() else p for p in paths]), [])

    def test_the_checks_that_main_requires_are_owner_only(self):
        """A check is the last thing before a merge, and its file says what it checks. Each one runs for every pull request, and
        on `reopened` too: that event starts it on a pull request of the automation."""
        lines = (REPO / "scripts/owner-ops/required-contexts-ailab.txt").read_text(encoding="utf-8").splitlines()
        required = [line.strip() for line in lines if line.strip() and not line.startswith("#")] or list(self.REQUIRED)
        names = {}
        for path in (REPO / ".gitea/workflows").glob("*.y*ml"):
            names.setdefault(yaml.safe_load(path.read_text(encoding="utf-8"))["name"], []).append(path.relative_to(REPO).as_posix())
        required = [context for context in required if not context.startswith("*")]
        files = [path for context in required for path in names[context.split(" / ")[0]]]
        for context in required:
            workflow, job = context.removesuffix(" (pull_request)").split(" / ")
            (path,) = names[workflow]
            doc = yaml.safe_load((REPO / path).read_text(encoding="utf-8"))
            events = doc.get("on", doc.get(True))  # YAML 1.1 reads `on` as true
            self.assertIn("pull_request", events, path)
            self.assertFalse(events["pull_request"], f"{path}: a filter leaves some pull requests without the check")
            self.assertIn(job, [entry.get("name", key) for key, entry in doc["jobs"].items()], path)
        self.assertGreaterEqual(len(files), 3)
        self.assertEqual(self.uncovered(self.reviewer, files), [])

    def test_what_does_the_work_of_a_held_file_is_held_too(self):
        for path, scripts in self.DOES_THE_WORK.items():
            text = (REPO / path).read_text(encoding="utf-8")
            for script in scripts:
                self.assertIn(script.rpartition("/")[2], text, path)
            self.assertEqual(self.uncovered(self.reviewer, [path, *scripts]), [])

    def test_what_starts_changes_or_carries_the_rest_is_owner_only_before_it_is_there(self):
        """A file that is not in the tree yet belongs to no family, and nothing would miss its entry."""
        self.assertEqual(self.uncovered(self.reviewer, [
            "kubernetes/apps/clusters/ai/a-new-unit.yaml", "kubernetes/apps/infrastructure/security/external-secrets/helmrelease.yaml",
            "kubernetes/apps/infrastructure/sources/external-secrets.yaml", "scripts/reviewer-policy-edit.py",
            "scripts/tests/test_reviewer_policy_edit.py", "scripts/relay_agent_host_run.py", "scripts/relay_agent_host_run.known_hosts",
            "scripts/tests/test_relay_agent_host_run.py", "kubernetes/apps/apps/gitea/merge-key/make-key.sh"]), [])

    def test_a_listed_test_takes_its_rules_from_listed_files(self):
        """A test imports others, and a helper that is not listed could say for it that all is well."""
        listed = self.reviewer["pr_reviewer_owner_approval_paths_by_repo"]["cchifor/ailab"]
        used = set()
        for entry in listed:
            if entry.startswith("scripts/tests/") and entry.endswith(".py") and (REPO / entry).exists():
                for node in ast.walk(ast.parse((REPO / entry).read_text(encoding="utf-8"))):
                    names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
                    used |= {f"{place}/{name.rpartition('.')[2]}.py" for name in names for place in ("scripts", "scripts/tests", "scripts/edge")}
        used = sorted(path for path in used if (REPO / path).exists())
        self.assertIn("scripts/tests/test_registry_zot_retention.py", used)
        self.assertEqual(self.uncovered(self.reviewer, used), [])

    def test_the_image_role_takes_only_listed_files_from_outside_itself(self):
        role = "ansible/roles/relay_agent_vm"
        outside = {posixpath.normpath(f"{role}/{rel}") for path in (REPO / role).rglob("*.y*ml")
                   for rel in re.findall(r"role_path \}\}/((?:\.\./)+[\w./-]+)", path.read_text(encoding="utf-8"))}
        self.assertLessEqual({"ansible/roles/dev_worker/files/tool-manifest.json", "scripts/tools-parity.py"}, outside)
        self.assertEqual(self.uncovered(self.reviewer, sorted(outside)), [])

    def test_a_page_that_the_list_sends_a_reader_to_exists(self):
        text = (REPO / "ansible/roles/pr_reviewer/defaults/main.yml").read_text(encoding="utf-8")
        pages = set(re.findall(r"docs/[\w./-]+\.md", text))
        self.assertIn("docs/runbooks/relay-agent-automation.md", pages)
        self.assertEqual(sorted(page for page in pages if not (REPO / page).exists()), [])

    def test_a_new_file_that_ansible_loads_by_its_place_needs_the_owner(self):
        """No play names it, so nobody who reads the play sees it, and it runs as root on a Proxmox host. The host refuses it
        too, in every spelling (scripts/tests/test_relay_agent_host_pull.py measures the places with the real Ansible)."""
        directories = ("action_plugins", "become_plugins", "cache_plugins", "callback_plugins", "cliconf_plugins", "collections",
                       "connection_plugins", "doc_fragments", "filter_plugins", "httpapi_plugins", "inventory_plugins", "library",
                       "lookup_plugins", "module_utils", "netconf_plugins", "shell_plugins", "strategy_plugins",
                       "terminal_plugins", "test_plugins", "vars_plugins")
        hosts = yaml.safe_load((REPO / "kubernetes/infra/relay-agent-sdn/vnets.yaml").read_text(encoding="utf-8"))["hosts"]
        places = ["ansible.cfg", "inventory/group_vars/pve_nodes.yml", "inventory/x.yml", "ansible/group_vars/all/x.yml",
                  "ansible/group_vars/pve_nodes.yml", "ansible/group_vars/pve_nodes/x.yml",
                  *(f"ansible/{name}/x.py" for name in directories), *(f"ansible/host_vars/{host}/x.yml" for host in hosts)]
        self.assertEqual(self.uncovered(self.reviewer, places), [])
        for place in places:
            self.assertTrue(final_cut.stays_empty(place), place)

    def test_every_file_that_may_name_the_applier_is_there(self):
        """scripts/tests/test_tofu_controller.py says which files may. A line for a file that is gone would let a new one of
        that name in unseen. It is asked here, because that test is on main before the files are."""
        import test_tofu_controller as first
        self.assertEqual([name for name in (*first.NAME_IT, *first.SECOND, *first.SECOND_PIN, first.SECOND_SOURCE)
                          if not (REPO / name).exists()], [])

    def test_every_exact_entry_of_this_work_names_a_file(self):
        """An entry of a file that was renamed protects nothing. The release key arrives with the automation. The entries of
        the controller are the owner list's own block, and its files arrive with the controller. And some places stay empty."""
        listed = self.reviewer["pr_reviewer_owner_approval_paths_by_repo"]["cchifor/ailab"]
        self.assertEqual(len(listed), len(set(listed)))
        self.assertLessEqual({"kubernetes/apps/tofu-controller/", "kubernetes/apps/clusters/ai/tofu-controller.yaml"}, set(listed))
        # Each of these files is in a pull request of its own that merges before the owner's act: `make` refuses until they are there.
        later = {"docs/keys/relay-agent-host-release.pub", "kubernetes/apps/infrastructure/monitoring/relay-agent-source-rules.yaml",
                 "kubernetes/apps/infrastructure/monitoring/relay-agent-controller-rules.yaml",
                 "kubernetes/apps/infrastructure/monitoring/relay-agent-host-pull-rules.yaml",
                 "scripts/tests/test_headlamp_built_rights.py", "scripts/tests/test_headlamp_rights.py",
                 "scripts/reviewer-policy-edit.py", "scripts/tests/test_reviewer_policy_edit.py", *final_cut.NAMED_BEFORE}
        self.assertEqual([e for e in listed if (REPO / e).exists() == final_cut.stays_empty(e) and e not in later and "tofu-controller" not in e
                          and e != "scripts/tests/test_tofu_controller.py"], [])

    def test_an_approval_pull_request_carries_the_hold_the_bots_obey(self):
        import relay_agent_plan_review as review

        bot = (REPO / "ansible/roles/pr_reviewer/files/reviewbot.py").read_text(encoding="utf-8")
        self.assertIn(review.HOLD, bot, "the label the review bots never merge")

    def test_the_rule_can_fail(self):
        def listing(*entries):
            return {"pr_reviewer_owner_approval_paths_by_repo": {"cchifor/ailab": list(entries)}}
        self.assertEqual(self.uncovered({"pr_reviewer_owner_approval_paths_by_repo": {}}), list(self.OWNER_ONLY))
        self.assertEqual(self.uncovered(listing("kubernetes/apps/relay-agent-iac/")), list(self.OWNER_ONLY[-2:]))
        self.assertEqual(self.uncovered(listing("kubernetes/apps/relay-agent-iac/", *self.OWNER_ONLY[-2:])), [])


class ApprovalAdmission(unittest.TestCase):
    """approval-admission.yaml: the API server refuses an approval that names another spec than its object's. Offline
    this can only hold the policy's shape; no CEL evaluator is installed (docs/runbooks/relay-agent-applier.md)."""

    def setUp(self):
        self.policy, self.binding, self.pinned, self.pinned_binding = docs_of(IAC / "approval-admission.yaml")

    def test_it_covers_every_workspace_namespace_and_denies(self):
        for policy, binding in ((self.policy, self.binding), (self.pinned, self.pinned_binding)):
            spec = policy["spec"]
            self.assertEqual(spec["failurePolicy"], "Fail")
            (rule,) = spec["matchConstraints"]["resourceRules"]
            self.assertEqual((rule["apiGroups"], rule["resources"], sorted(rule["operations"])),
                             (["infra.contrib.fluxcd.io"], ["terraforms"], ["CREATE", "UPDATE"]))
            bound = binding["spec"]
            self.assertEqual((bound["policyName"], bound["validationActions"]), (policy["metadata"]["name"], ["Deny"]))
            # By name: a label of ours can be taken off a namespace, and the rule with it.
            chosen, = bound["matchResources"]["namespaceSelector"]["matchExpressions"]
            self.assertEqual((chosen["key"], chosen["operator"]), ("kubernetes.io/metadata.name", "In"))
            namespaces = of_kind(docs_of(IAC / "namespaces.yaml"), "Namespace")
            self.assertEqual(set(chosen["values"]), {d["metadata"]["name"] for d in namespaces})
            self.assertLessEqual({SDN_NS, VM_NS}, set(chosen["values"]))

    def test_an_approval_is_compared_with_the_pin_of_the_source(self):
        """The pin is in another object: the annotations are the commit's word for it, the source beside the workspace is not."""
        (source,) = docs_of(IAC / "source" / "source.yaml")
        self.assertEqual(self.pinned["spec"]["paramKind"], {"apiVersion": source["apiVersion"], "kind": source["kind"]})
        self.assertEqual(self.pinned_binding["spec"]["paramRef"],
                         {"name": source["metadata"]["name"], "parameterNotFoundAction": "Allow"})  # in the object's own namespace
        (rule,), (condition,) = self.pinned["spec"]["validations"], self.pinned["spec"]["matchConditions"]
        self.assertIn("object.spec.approvePlan == 'plan-main-' + params.spec.ref.commit.substring(0, 10)", rule["expression"])
        self.assertIn("object.spec.sourceRef.name == params.metadata.name", rule["expression"])
        # Only what is new is compared, and whatever is new is: every approval that the other rule lets through begins so.
        self.assertEqual(condition["expression"],
                         "has(object.spec.approvePlan) && object.spec.approvePlan.startsWith('plan-main-') && (oldObject == null || "
                         "!has(oldObject.spec.approvePlan) || oldObject.spec.approvePlan != object.spec.approvePlan)")

    def test_nothing_is_applied_without_an_approval(self):
        """v0.17.0 asks for none when `force` is set, and for none when it destroys what a deleted object had made."""
        rules = [v["expression"] for v in self.policy["spec"]["validations"]]
        self.assertIn("(!has(object.spec.force) || object.spec.force == false) && "
                      "(!has(object.spec.destroyResourcesOnDeletion) || object.spec.destroyResourcesOnDeletion == false)", rules)

    #: What kustomize-controller 1.8 looks for on the object in the cluster, as a label or as an annotation, before it applies a commit.
    MARKS = ("kustomize.toolkit.fluxcd.io/reconcile", "kustomize.toolkit.fluxcd.io/ssa")

    def test_no_mark_keeps_a_commit_from_the_object(self):
        """With one of them Flux leaves the object as it is and says Ready. What the API server answers: relay_agent_guards_measure.py."""
        rules = [v["expression"] for v in self.policy["spec"]["validations"]]
        self.assertIn("!['{}', '{}'].exists(k, k in variables.notes || k in variables.labels)".format(*self.MARKS), rules)
        variables = {v["name"]: v["expression"] for v in self.policy["spec"]["variables"]}
        for name, field in (("notes", "annotations"), ("labels", "labels")):
            self.assertEqual(variables[name], f"has(object.metadata.{field}) ? object.metadata.{field} : {{}}")
        for path in site.TERRAFORM_FILES.values():  # what is committed is admitted
            metadata = docs_of(REPO / path)[0]["metadata"]
            self.assertFalse({*metadata.get("labels", {}), *metadata["annotations"]} & set(self.MARKS), path)

    def test_the_emergency_stop_may_still_set_its_mark(self):
        """relay-agent-applier.md: it sets the first of the two on the release and the chart of a controller, which no rule here matches."""
        section = (REPO / "docs/runbooks/relay-agent-applier.md").read_text(encoding="utf-8").split("\n### The emergency stop\n")[1].split("\n## ")[0]
        self.assertEqual(re.findall(r"`NOTE` is `([^`]+)`", section), [self.MARKS[0]])
        lines = [line.split() for line in re.findall(r" annotate (.+?) \$NOTE", section)]
        self.assertEqual(lines, [["helmrelease/tofu-controller", "ocirepository/tofu-controller-chart"]] * 2, "the stop, and the way back")
        matched = {name for policy in (self.policy, self.pinned) for rule in policy["spec"]["matchConstraints"]["resourceRules"]
                   for name in rule["resources"]}
        self.assertEqual(matched, {"terraforms"})

    def test_it_reads_the_two_annotations_the_tools_write(self):
        text = yaml.safe_dump(self.policy["spec"]["variables"], width=10000)
        for name in (ANNOTATION, SPEC_ANNOTATION):
            self.assertIn(name, text)
        self.assertIn("plan-main-[0-9a-f]{10}", yaml.safe_dump(self.policy["spec"]["validations"], width=10000))

    def test_an_approval_is_compared_with_the_spec_that_the_cluster_had(self):
        """Both annotations are texts of the commit that approves, so they alone would let it bring a spec that nobody read."""
        waited, = [v["expression"] for v in self.policy["spec"]["variables"] if v["name"] == "waited"]
        for part in ("oldObject != null &&", f"variables.old['{SPEC_ANNOTATION}']", "object.spec.all(k, k == 'approvePlan' || ",
                     "object.spec[k] == oldObject.spec[k]", "oldObject.spec.all(k, k == 'approvePlan' || k in object.spec)"):
            self.assertIn(part, waited)
        self.assertIn("variables.approve == '' || variables.waited", [v["expression"] for v in self.policy["spec"]["validations"]])
        for rule in (*self.policy["spec"]["variables"], *self.policy["spec"]["validations"]):
            self.assertNotIn("\n", rule["expression"], "a line that is indented deeper keeps its line end, and kustomize writes that text anew")


class Teardown(unittest.TestCase):
    ORDER = ["relay-agent-pool", "relay-agent-template", "relay-agent-sdn"]  # reverse of the dependsOn chain

    def setUp(self):
        self.overlays = {unit: docs_of(IAC / "teardown" / unit / "kustomization.yaml")[0] for unit in approval.UNITS}

    def test_an_overlay_is_its_unit_and_patches(self):
        for unit, overlay in self.overlays.items():
            self.assertEqual(overlay["resources"], [f"../../{unit}"])
            self.assertEqual(sorted(overlay), ["apiVersion", "kind", "patches", "resources"])

    @staticmethod
    def uncomment(text, stage):
        head, *blocks = re.split(r"(?m)^(?=  # ---- stage \d)", text)
        for index, block in enumerate(blocks):
            title, _, body = block.partition("\n")
            if f"stage {stage}:" in title:
                blocks[index] = title + "\n" + re.sub(r"(?m)^  # ", "  ", body)
        return head + "".join(blocks)

    def test_the_second_stage_is_right_once_it_is_uncommented(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / site.IAC
            shutil.copytree(IAC, root)
            unset.iac(root)
            path = root / "teardown" / "vm" / "kustomization.yaml"
            path.write_bytes(self.uncomment(path.read_text(encoding="utf-8"), 2).encode("utf-8"))
            self.overlays["vm"] = docs_of(path)[0]
            self.check_order(["relay-agent-pool", "relay-agent-template"])
            for name in self.ORDER:  # the tools that edit an overlay by line find each stage once
                approval._rewrite_overlay(root, name, "", "")
            state = approval.state(root, teardown=True)
            docs = [d for d in approval.render(root, teardown=True) if d["kind"] == "Terraform"]
            self.assertEqual([d["metadata"]["name"] for d in docs if d["spec"].get("destroy")],
                             ["relay-agent-sdn", "relay-agent-template", "relay-agent-pool"])
            texts = {rel: (Path(tmp) / rel).read_text(encoding="utf-8")
                     for rel in (*site.TERRAFORM_FILES.values(), *site.TEARDOWNS.values())}
            written = site.spec_annotations(Path(tmp), texts)
            hashes = {patch["target"]["name"]: op["value"] for rel in site.TEARDOWNS.values()
                      for patch in yaml.safe_load(written[rel])["patches"]
                      for op in yaml.safe_load(patch["patch"]) if op["path"].endswith("~1spec-sha256")}
            self.assertEqual(hashes, {name: state[name]["sha256"] for name in self.ORDER})

    def test_destroy_goes_one_workspace_at_a_time_in_reverse_order(self):
        self.assertEqual(self.ORDER, CHAIN[::-1])
        committed = [p["target"]["name"] for p in self.overlays["vm"]["patches"]]
        self.assertIn(committed, (["relay-agent-pool"], ["relay-agent-pool", "relay-agent-template"]))
        self.check_order(committed)

    def check_order(self, vm_stages):
        for unit, names in (("vm", vm_stages), ("sdn", ["relay-agent-sdn"])):
            self.assertEqual([p["target"]["name"] for p in self.overlays[unit]["patches"]], names)
            for patch in self.overlays[unit]["patches"]:
                target = patch["target"]
                self.assertEqual((target["group"], target["kind"]), ("infra.contrib.fluxcd.io", "Terraform"))
                self.assertEqual(target["namespace"], WORKSPACES[target["name"]][0])
                self.assertEqual(approval.unit_of(target["name"]), unit)
                ops = yaml.safe_load(patch["patch"])
                self.assertEqual(ops[0], {"op": "add", "path": "/spec/destroy", "value": True})
                # The approval of a destroy is its own value, in the overlay: an apply's approval never carries over.
                self.assertEqual({k: ops[1][k] for k in ("op", "path")}, {"op": "replace", "path": "/spec/approvePlan"})
                self.assertTrue(ops[1]["value"] == "" or PLAN_ID.fullmatch(ops[1]["value"]))
                # ... and so is its annotation: the id of a destroy plan is the id of the apply plan of the same pin.
                self.assertEqual({k: ops[2][k] for k in ("op", "path")},
                                 {"op": "replace", "path": "/metadata/annotations/" + ANNOTATION.replace("/", "~1")})
                self.assertEqual(ops[1]["value"] == "", ops[2]["value"] == "")
                self.assertEqual({k: ops[3][k] for k in ("op", "path")},
                                 {"op": "replace", "path": "/metadata/annotations/" + SPEC_ANNOTATION.replace("/", "~1")})
                self.assertEqual(len(ops), 4)

    @staticmethod
    def out_of_order(vm, sdn, stages, test_vm):
        """What a commit skips, or None. VM and SDN: the unit is on its teardown overlay; STAGES: what the VM overlay
        destroys. Only this and the review keep the order: the module of the SDN does not look for a guest that names a VNet."""
        if not vm:
            if sdn:
                return "the SDN goes after the VM unit"
            return None if stages == ["relay-agent-pool"] else "a teardown starts at stage 1"
        if test_vm != "false":
            return "stage 1 needs the test VM to be gone"
        if sdn and stages != ["relay-agent-pool", "relay-agent-template"]:
            return "the SDN goes after the template: stage 2 was skipped"
        return None

    def test_flux_tears_down_the_vm_unit_before_the_sdn_and_leaves_no_test_vm(self):
        live = {unit: docs_of(CLUSTER / f"relay-agent-iac-{unit}.yaml")[0]["spec"]["path"].endswith(f"/teardown/{unit}")
                for unit in approval.UNITS}
        stages = [p["target"]["name"] for p in self.overlays["vm"]["patches"]]
        self.assertIsNone(self.out_of_order(live["vm"], live["sdn"], stages, site_values()["data"]["test_vm_enabled"]))

    def test_no_stage_is_skipped(self):
        one, two = ["relay-agent-pool"], ["relay-agent-pool", "relay-agent-template"]
        for right in ((False, False, one, "true"), (True, False, one, "false"), (True, False, two, "false"),
                      (True, True, two, "false")):
            self.assertIsNone(self.out_of_order(*right), right)
        for wrong, said in (((True, True, one, "false"), "stage 2 was skipped"), ((False, True, two, "false"), "after the VM unit"),
                            ((False, False, two, "false"), "starts at stage 1"), ((True, False, one, "true"), "test VM")):
            self.assertIn(said, self.out_of_order(*wrong) or "", wrong)

    def test_an_overlay_changes_only_the_workspaces_it_names(self):
        for unit, overlay in self.overlays.items():
            key = lambda d: (d["kind"], d["metadata"]["name"])
            base = {key(d): d for d in approval.built(IAC / unit)}
            torn = {key(d): d for d in approval.built(IAC / "teardown" / unit)}
            self.assertEqual(sorted(base), sorted(torn))
            self.assertEqual(sorted(name for kind, name in base if base[(kind, name)] != torn[(kind, name)]),
                             sorted(p["target"]["name"] for p in overlay["patches"]))


class Approval(unittest.TestCase):
    """scripts/relay_agent_approval.py: an approval is three lines, names the plan of the pin, and changes nothing else."""

    PIN = "0123456789abcdef0123456789abcdef01234567"  # a made-up commit id

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="relay-agent-approval-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "relay-agent-iac"
        shutil.copytree(IAC, self.root)
        unset.iac(self.root)  # no pin, no approval, whatever is approved on main now
        self.site = self.root / "site" / "site-values.yaml"
        self.sdn = self.root / "sdn" / "terraform-sdn.yaml"
        self.set_site(state_may_generate="false")  # as after the owner's word that the passphrases are recoverable

    def test_no_approval_while_a_state_passphrase_may_still_be_generated(self):
        self.set_site(plan_commit=self.PIN)
        approval.set_approval("relay-agent-sdn", True, root=self.root)
        for word in ("true", ""):
            self.set_site(state_may_generate=word)
            found = approval.problems(self.root)
            self.assertEqual(len(found), 1, found)
            self.assertIn("may still be generated", found[0])
            with self.assertRaisesRegex(approval.Problem, "may still be generated"):
                approval.set_approval("relay-agent-template", True, root=self.root)
        approval.set_approval("relay-agent-sdn", False, root=self.root)
        self.assertEqual(approval.problems(self.root), [], "clearing is always possible")

    def test_a_clearing_is_refused_only_for_what_it_brings_or_what_is_left_of_its_own_approval(self):
        """The pin moved under three approvals, and the pool has a fourth, of its destroy. Each has to go, so one has to go first."""
        self.set_site(plan_commit=self.PIN)
        places = [(name, False) for name in approval.WORKSPACES] + [("relay-agent-pool", True)]
        for name, teardown in places:
            approval.set_approval(name, True, root=self.root, teardown=teardown)
        self.assertEqual(approval.problems(self.root), [])
        self.set_site(plan_commit="f" * 40)
        files = {path: path.read_bytes() for path in self.root.rglob("*.yaml")}

        def restore():
            for path, data in files.items():
                path.write_bytes(data)

        for order in itertools.permutations(places):
            left = len(approval.problems(self.root))
            for name, teardown in order:
                approval.set_approval(name, False, root=self.root, teardown=teardown)
                now = len(approval.problems(self.root))
                self.assertLess(now, left, order)
                left = now
            self.assertEqual(left, 0, order)
            restore()
        self.assertEqual(sorted(approval.outdated(self.root)), sorted(places))
        self.set_site(plan_commit=self.PIN)
        self.assertEqual(approval.outdated(self.root), [], "each is for this pin")
        self.set_site(state_may_generate="true")
        self.assertEqual(sorted(approval.outdated(self.root)), sorted(places), "none may stand while a passphrase may be generated")
        restore()
        # Nothing of this holds for an approval: with another one that is wrong, none is given.
        for name, teardown in places:
            with self.assertRaisesRegex(approval.Problem, "refused after the edit"):
                approval.set_approval(name, True, root=self.root, teardown=teardown)
            restore()
        # What is wrong about something else stays aside; what is left of its own object, or is new, refuses the clearing.
        pool = self.root / "vm" / "terraform-pool.yaml"
        text = pool.read_text(encoding="utf-8")
        pool.write_bytes(text.replace("    name: relay-agent-iac\n", "    name: flux-system\n").encode("utf-8"))
        self.assertEqual(approval.set_approval("relay-agent-sdn", False, root=self.root), ("", ""))
        with self.assertRaisesRegex(approval.Problem, "units: relay-agent-pool: sourceRef is not the pinned"):
            approval.set_approval("relay-agent-pool", False, root=self.root)
        restore()
        self.sdn.write_bytes(approval.SERIAL_LINE.sub(f'    {approval.SERIAL}: "999999999"', self.sdn.read_text(encoding="utf-8")).encode("utf-8"))
        with self.assertRaisesRegex(approval.Problem, "'1000000000', not a number"):
            approval.set_approval("relay-agent-sdn", False, root=self.root)
        restore()
        with mock.patch.object(approval, "problems", side_effect=[["units: old"], ["units: old", "units: new"]]), \
                self.assertRaisesRegex(approval.Problem, "refused after the edit:\n  units: new$"):
            approval.set_approval("relay-agent-sdn", False, root=self.root)

    def set_site(self, **values):
        text = self.site.read_text(encoding="utf-8")
        for key, value in values.items():
            text, count = re.subn(rf'(?m)^  {key}: ".*"$', f'  {key}: "{value}"', text)
            self.assertEqual(count, 1, key)
        self.site.write_bytes(text.encode("utf-8"))

    def test_the_committed_tree_is_accepted(self):
        self.assertEqual(approval.problems(), [])
        self.assertEqual(approval.main(["check"]), 0)
        self.assertEqual(sorted(approval.WORKSPACES), sorted(WORKSPACES))
        for name, file_name in approval.WORKSPACES.items():
            self.assertIn(name, terraforms(docs_of(IAC / file_name)))

    def test_the_plan_id_is_the_controllers_and_the_units_share_one_pin(self):
        rows = approval.state(site=SAMPLE_SITE)
        self.assertEqual({row["plan_id"] for row in rows.values()}, {"plan-main-" + "c" * 10})
        self.assertRegex(rows["relay-agent-sdn"]["plan_id"], PLAN_ID)

    def test_nothing_can_be_approved_without_a_pin(self):
        with self.assertRaises(approval.Problem):
            approval.set_approval("relay-agent-sdn", True, root=self.root)
        text = self.sdn.read_text(encoding="utf-8")
        self.sdn.write_bytes(
            text.replace('approvePlan: ""', 'approvePlan: "plan-main-0123456789"').encode("utf-8"))
        found = approval.problems(self.root)
        self.assertTrue(any("both empty or both set" in line for line in found), found)

    def serial(self):
        return int(approval.SERIAL_LINE.search(self.sdn.read_text(encoding="utf-8"))[1])

    def test_an_approval_is_three_lines_names_the_plan_of_the_pin_and_survives_nothing_else(self):
        self.set_site(plan_commit=self.PIN, pve_endpoint="https://pve.example.com:8006/")
        before = {p.relative_to(self.root).as_posix(): p.read_bytes() for p in self.root.rglob("*.yaml")}
        approve, annotation = approval.set_approval("relay-agent-sdn", True, root=self.root)
        self.assertEqual(approve, "plan-main-" + self.PIN[:10])
        self.assertRegex(annotation, r"^[0-9a-f]{64}$")
        changed = [name for name, data in before.items() if (self.root / name).read_bytes() != data]
        self.assertEqual(changed, ["sdn/terraform-sdn.yaml"])
        old, new = before["sdn/terraform-sdn.yaml"].decode().split("\n"), (self.root / "sdn/terraform-sdn.yaml").read_text(encoding="utf-8").split("\n")
        self.assertEqual(len(old), len(new))
        self.assertEqual(len([1 for a, b in zip(old, new) if a != b]), 3, "exactly three lines")
        self.assertEqual(self.serial(), 1)
        self.assertEqual(approval.problems(self.root), [])
        approved = (self.root / "sdn/terraform-sdn.yaml").read_bytes()

        # A site value of that workspace changes under the approval: refused (it would be applied unread).
        self.set_site(pve_endpoint="https://other.example.com:8006/")
        found = approval.problems(self.root)
        self.assertTrue(any("relay-agent-sdn" in line and "changed under a standing approval" in line for line in found), found)
        self.set_site(pve_endpoint="https://pve.example.com:8006/")
        self.assertEqual(approval.problems(self.root), [])

        # The object's own spec changes under it (apply_nodes is inline): refused.
        text = approved.decode()
        (self.root / "sdn/terraform-sdn.yaml").write_bytes(text.replace("value: []", "value: [node-a]").encode("utf-8"))
        self.assertTrue(any("changed under a standing approval" in line for line in approval.problems(self.root)))
        (self.root / "sdn/terraform-sdn.yaml").write_bytes(approved)

        # The pin moves under it: the id no longer names a plan of the pin, and the spec hash differs too.
        self.set_site(plan_commit="f" * 40)
        found = approval.problems(self.root)
        self.assertTrue(any("is not 'plan-main-ffffffffff'" in line for line in found), found)
        self.set_site(plan_commit=self.PIN)

        # A value of ANOTHER workspace changes: this approval stands.
        self.set_site(test_vm_enabled="true")
        self.assertEqual(approval.problems(self.root), [])

        # Cleared after the apply: the file is what it was, and its number says that an approval was used.
        self.assertEqual(approval.set_approval("relay-agent-sdn", False, root=self.root), ("", ""))
        self.assertEqual((self.root / "sdn/terraform-sdn.yaml").read_bytes(),
                         before["sdn/terraform-sdn.yaml"].replace(b'approval-serial: "0"', b'approval-serial: "2"'))
        # The number goes up with each of the two, and a tree without a number is refused: an older commit of main could
        # bring a used approval back (approval-admission.yaml; measured by scripts/relay_agent_guards_measure.py).
        approval.set_approval("relay-agent-sdn", True, root=self.root)
        self.assertEqual(self.serial(), 3)
        text = self.sdn.read_text(encoding="utf-8")
        for wrong in ("", "3a", "-1", "1234567890"):
            self.sdn.write_bytes(text.replace('approval-serial: "3"', f'approval-serial: "{wrong}"').encode("utf-8"))
            self.assertTrue(any(approval.SERIAL in line for line in approval.problems(self.root)), wrong)

    def test_a_refusal_leaves_every_file_as_it_was(self):
        """An approval without a new serial passes `check`, and the API server refuses it."""
        self.set_site(plan_commit=self.PIN)
        pool = self.root / "vm" / "terraform-pool.yaml"
        for path, name, teardown in ((self.sdn, "relay-agent-sdn", False), (pool, "relay-agent-pool", False), (pool, "relay-agent-pool", True)):
            right = path.read_text(encoding="utf-8")
            line = approval.SERIAL_LINE.search(right)[0]
            for wrong, said in ((right.replace(line, line.replace('"', "'")), "expected exactly one"), (right.replace(line, "    # none"), "is None, not a number"),
                                (right.replace(line, line.replace('"0"', '"x"')), "is 'x', not a number"),
                                (right.replace("    name: relay-agent-iac\n", "    name: flux-system\n"), "refused after the edit")):
                path.write_bytes(wrong.encode("utf-8"))
                before = {file: file.read_bytes() for file in self.root.rglob("*.yaml")}
                for approved in (True, False):
                    with self.subTest(name=name, teardown=teardown, said=said, approved=approved):
                        with self.assertRaisesRegex(approval.Problem, said):
                            approval.set_approval(name, approved, root=self.root, teardown=teardown)
                        self.assertEqual([file.name for file, data in before.items() if file.read_bytes() != data], [])
            path.write_bytes(right.encode("utf-8"))

    def test_a_file_that_cannot_be_written_leaves_every_file_as_it_was(self):
        """A destroy is approved in two files. Whichever of them cannot be written, the other one keeps nothing of the edit."""
        self.set_site(plan_commit=self.PIN)
        name, write = "relay-agent-pool", Path.write_bytes
        workspace, overlay = self.root / approval.WORKSPACES[name], approval.overlay_path(self.root, name)
        for approved in (True, False):
            before = {file: file.read_bytes() for file in self.root.rglob("*.yaml")}
            for locked, order in ((workspace, [workspace]), (overlay, [workspace, overlay, workspace])):
                tried = []

                def stand_in(path, data):
                    tried.append(path)
                    if path == locked:
                        raise PermissionError(13, "Permission denied", str(path))
                    return write(path, data)

                with self.subTest(approved=approved, locked=locked.name):
                    with mock.patch.object(Path, "write_bytes", stand_in), self.assertRaisesRegex(PermissionError, re.escape(locked.name)):
                        approval.set_approval(name, approved, root=self.root, teardown=True)
                    self.assertEqual([file.name for file, data in before.items() if file.read_bytes() != data], [])
                    self.assertEqual(tried, order, "the serial first, and only what has changed is put back")
                for file, data in before.items():
                    file.write_bytes(data)
            approval.set_approval(name, True, root=self.root, teardown=True)  # what the clearing takes away

    def test_a_file_that_cannot_be_written_is_a_sentence_and_no_traceback(self):
        said = io.StringIO()
        with mock.patch.object(approval, "set_approval", side_effect=PermissionError(13, "Permission denied", "x.yaml")), redirect_stderr(said):
            self.assertEqual(approval.main(["approve", "relay-agent-pool", "--teardown"]), 1)
        self.assertEqual(said.getvalue(), "relay_agent_approval: [Errno 13] Permission denied: 'x.yaml'\n")

    def test_two_plans_of_one_pin_have_one_id_and_two_annotations(self):
        # R0: the test VM on, then off, at the same pin. The id is the same; the annotation is what differs.
        self.set_site(plan_commit=self.PIN, test_vm_enabled="true")
        on = approval.set_approval("relay-agent-pool", True, root=self.root)
        self.set_site(test_vm_enabled="false")
        self.assertTrue(approval.problems(self.root), "the first approval does not carry over to the second plan")
        approval.set_approval("relay-agent-pool", False, root=self.root)
        off = approval.set_approval("relay-agent-pool", True, root=self.root)
        self.assertEqual(on[0], off[0])
        self.assertNotEqual(on[1], off[1])

    def test_a_destroy_is_approved_in_the_overlay_and_never_by_the_base(self):
        self.set_site(plan_commit=self.PIN)
        base = approval.set_approval("relay-agent-pool", True, root=self.root)
        row = approval.state(self.root, teardown=True)["relay-agent-pool"]
        self.assertEqual((row["approve"], row["annotation"]), ("", ""), "the overlay replaces both values")
        serial = int(row["serial"])
        destroy = approval.set_approval("relay-agent-pool", True, root=self.root, teardown=True)
        self.assertEqual(approval.state(self.root, teardown=True)["relay-agent-pool"]["serial"], str(serial + 1),
                         "one number for both trees: a destroy that was approved once is not approved again by an older commit")
        self.assertEqual(destroy[0], base[0], "the same id ...")
        self.assertNotEqual(destroy[1], base[1], "... and another annotation: it covers `destroy`")
        overlay = docs_of(self.root / "teardown" / "vm" / "kustomization.yaml")[0]
        ops = yaml.safe_load(overlay["patches"][0]["patch"])
        self.assertEqual([op["value"] for op in ops][:3], [True, destroy[0], destroy[1]])
        self.assertEqual(approval.problems(self.root), [])
        # A stage that is still commented out has nothing to approve.
        with self.assertRaises(approval.Problem):
            approval.set_approval("relay-agent-template", True, root=self.root, teardown=True)
        approval.set_approval("relay-agent-pool", False, root=self.root, teardown=True)
        self.assertEqual(approval.state(self.root, teardown=True)["relay-agent-pool"]["approve"], "")

    def test_a_malformed_pin_or_another_source_is_refused(self):
        self.set_site(plan_commit="main")
        self.assertTrue(any("neither empty nor 40" in line for line in approval.problems(self.root)))
        self.set_site(plan_commit="")
        pool = self.root / "vm" / "terraform-pool.yaml"
        text = pool.read_text(encoding="utf-8")
        for wrong in ("    name: flux-system\n", "    name: relay-agent-iac\n    namespace: relay-agent-sdn\n"):
            changed = text.replace("  sourceRef:\n    kind: GitRepository\n    name: relay-agent-iac\n",
                                   "  sourceRef:\n    kind: GitRepository\n" + wrong)
            self.assertNotEqual(changed, text)
            pool.write_bytes(changed.encode("utf-8"))
            self.assertTrue(any("sourceRef is not the pinned" in line for line in approval.problems(self.root)), wrong)
        pool.write_bytes(text.encode("utf-8"))
        self.assertEqual(approval.problems(self.root), [])


if __name__ == "__main__":
    sys.exit(unittest.main())
