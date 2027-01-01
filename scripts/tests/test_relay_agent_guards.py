"""The admission guards of the Relay agent VM applier and of the VM agent (kubernetes/apps/relay-agent-guards).

Offline, in eight parts:
  Guards      the policies fail closed, deny, and see every namespace, Flux unit, workload and account of the five trees;
  TheAgent    what vm-agent.yaml says of the VM agent is what its manifests and its site input say;
  TheEndOfRunTwo  the Job of run 2 deletes no pod once its time is over;
  Order       no namespace, credential store or token role of this work comes before the guards;
  Measured    a change of a file that the measurement reads starts it;
  Source      everything of this work but its source is read from a commit with the forge's signature (ADR 0052, condition 8);
  Elsewhere   no manifest of the rest of the repository names one of these namespaces, builds from these trees or takes
              the name of one of these units; none runs as an account the guards trust, names our documents in OpenBao or,
              off the list, its breakglass token; and none brings what cannot be read here (a remote base, `postBuild`);
  BuiltElsewhere  the same of every object as kustomize builds it, because a patch changes one after its file was read. It
              needs a build (scripts/relay_agent_built.py): .gitea/workflows/manifests.yaml has one.

`Elsewhere` AND `BuiltElsewhere` ARE A TRIPWIRE AND NOT THE CONTROL. Whoever can change those files can change this one, and it does not see the
other repositories that Flux applies here. The control is the admission rule, in the cluster. What the API server makes of
the expressions is measured with scripts/relay_agent_guards_measure.py; a file cannot say it.

Run: python -m unittest scripts.tests.test_relay_agent_guards
"""
import base64
import contextlib
import copy
import functools
import io
import json
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import urllib.parse
from pathlib import Path
from unittest import mock

import yaml

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "scripts/tests"))
sys.path.insert(0, str(REPO / "kubernetes/apps/relay-agent-runtime/recovery"))
import relay_agent_approval as approval  # noqa: E402
import relay_agent_built as build  # noqa: E402
import relay_agent_final_cut as final_cut  # noqa: E402
import relay_agent_forge_key as sample  # noqa: E402
import relay_agent_guards as guards  # noqa: E402
import relay_agent_merge_rule as gate  # noqa: E402
import relay_agent_recovery as recovery  # noqa: E402
import relay_agent_source as source  # noqa: E402

CLUSTER = "kubernetes/apps/clusters/ai/"
FIRST = "relay-agent-guards"
BRINGS_SOURCE = "relay-agent-source"  # the one unit that reads what nobody has signed: it brings the source of the others
SOURCE_TREE = f"kubernetes/apps/{BRINGS_SOURCE}"
VERIFIED = {"kind": "GitRepository", "name": "relay-agent-verified"}
NAMESPACED = ("never", "workloads", "objects", "tokens")
THE_AGENTS = ("agent", "installer", "hub")
OUTSIDE = ("accounts", "identities", "readers")  # estate.yaml: they look at live parts of the estate
LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def read(rel):
    return (REPO / rel).read_text(encoding="utf-8")


def open_to_others(paths):
    """Those of PATHS that a pull request changes without the owner. An entry ending in `/` holds what is below it."""
    listed = yaml.safe_load(read("ansible/roles/pr_reviewer/defaults/main.yml"))["pr_reviewer_owner_approval_paths_by_repo"]["cchifor/ailab"]
    return [path for path in sorted(paths) if not any(path == entry or entry.endswith("/") and path.startswith(entry) for entry in listed)]


def units():
    return {path.stem: yaml.safe_load(path.read_text(encoding="utf-8"))
            for path in sorted((REPO / CLUSTER).glob("relay-agent-*.yaml"))}


def tree_objects():
    """(the Flux unit's tree, object) for all that the trees hold, sub-units (sdn/, vm/) included."""
    for tree in guards.TREES:
        for path in sorted((REPO / tree).rglob("*.yaml")):
            for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")):
                if doc and "metadata" in doc:
                    yield tree, doc


class Policies(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        docs = [doc for rel in (guards.GUARDS, guards.AGENT_GUARDS, guards.ESTATE) for doc in yaml.safe_load_all(read(rel)) if doc]
        cls.policies = {d["metadata"]["name"].removeprefix("relay-agent-guard-"): d["spec"] for d in docs
                        if d["kind"] == "ValidatingAdmissionPolicy"}
        cls.bindings = [d["spec"] for d in docs if d["kind"] == "ValidatingAdmissionPolicyBinding"]
        cls.count = len(docs)

    def variable(self, policy, name):
        found, = [v["expression"] for v in self.policies[policy]["variables"] if v["name"] == name]
        return found

    @staticmethod
    def words(expression):
        """The quoted words of a CEL expression: names, accounts, images."""
        return set(re.findall(r"'([^']*)'", expression))


class Guards(Policies):
    def test_every_guard_fails_closed_and_denies_without_exception(self):
        self.assertEqual(set(self.policies), {*NAMESPACED, "stores", "units", "source", *THE_AGENTS, *OUTSIDE})
        self.assertEqual(yaml.safe_load(read(posixpath.dirname(guards.GUARDS) + "/kustomization.yaml"))["resources"],
                         [posixpath.basename(rel) for rel in (guards.GUARDS, guards.AGENT_GUARDS, guards.ESTATE)])
        self.assertEqual(self.count, 2 * len(self.policies))
        self.assertEqual({spec["failurePolicy"] for spec in self.policies.values()}, {"Fail"})
        self.assertFalse([p for p, spec in self.policies.items() if "matchConditions" in spec or "paramKind" in spec])
        self.assertEqual(sorted(self.bindings, key=str), sorted(
            ({"policyName": f"relay-agent-guard-{name}", "validationActions": ["Deny"]} for name in self.policies), key=str))

    def test_every_namespace_of_the_trees_is_guarded(self):
        made = {doc["metadata"]["name"] for _, doc in tree_objects() if doc["kind"] == "Namespace"}
        self.assertEqual(made, set(guards.NAMESPACES))
        for name in NAMESPACED:
            self.assertEqual(self.policies[name]["matchConstraints"]["namespaceSelector"], {"matchExpressions": [
                {"key": "kubernetes.io/metadata.name", "operator": "In", "values": list(guards.NAMESPACES)}]}, name)
        self.assertLessEqual(made, self.words(self.variable("objects", "inside")))
        self.assertLessEqual(made, self.words(self.policies["stores"]["validations"][0]["expression"]))

    def test_every_unit_of_the_trees_is_known_and_no_other(self):
        writers = set(units()) - {FIRST, BRINGS_SOURCE}
        labels = {"kustomize.toolkit.fluxcd.io/name", "kustomize.toolkit.fluxcd.io/namespace", "flux-system"}
        for policy in ("workloads", "objects"):
            self.assertEqual(self.words(self.variable(policy, "ours")), writers | labels, policy)
        # The first applier and its proof have their own namespaces, and only a commit resumes them (ADR 0052, condition 6).
        applier = {"tofu-controller", "tofu-controller-proof"}
        self.assertEqual(self.words(self.variable("units", "ours")), writers | applier | {FIRST, BRINGS_SOURCE, "flux-system"})
        self.assertEqual({spec["metadata"]["name"] for spec in units().values()}, writers | {FIRST, BRINGS_SOURCE})
        # What comes before the verified source reads its own tree of `flux-system`, in fields that rewrite nothing.
        plain = self.words(self.variable("units", "plain"))
        for name in (*applier, BRINGS_SOURCE):
            unit = yaml.safe_load(read(f"{CLUSTER}{name}.yaml"))
            self.assertEqual(unit["metadata"], {"name": name, "namespace": "flux-system"})
            self.assertEqual(unit["spec"]["sourceRef"], {"kind": "GitRepository", "name": "flux-system"}, name)
            self.assertEqual(unit["spec"]["path"], f"./kubernetes/apps/{name}")
            self.assertLessEqual(set(unit["spec"]), plain, name)

    def test_no_unit_replaces_an_object_that_it_cannot_apply(self):
        """Flux's definition writes `force: false` into every unit, so the rule has to know the field, with that one value. Another
        field with a default would be refused in every unit: that is for the change that brings it."""
        definition, = [doc for doc in yaml.load_all(read(FLUX_COMPONENTS), Loader=LOADER)
                       if doc and doc["metadata"]["name"] == "kustomizations.kustomize.toolkit.fluxcd.io"]
        fields, = [version["schema"]["openAPIV3Schema"]["properties"]["spec"]["properties"] for version in definition["spec"]["versions"]]
        self.assertEqual({name: field["default"] for name, field in fields.items() if "default" in field}, {"force": False})
        rule = " ".join(self.variable("units", "plain").split())
        listed, rest = re.fullmatch(r"object\.spec\.all\(k, k in \[([^]]*)\](.*)\)", rule).groups()
        self.assertNotIn("force", self.words(listed))
        self.assertEqual(rest, " || (k == 'force' && object.spec[k] == false)")
        for name in self.words(self.variable("units", "ours")) - {"flux-system"}:
            self.assertNotIn("force", yaml.safe_load(read(f"{CLUSTER}{name}.yaml"))["spec"], name)

    def test_no_mark_keeps_a_commit_from_a_unit_or_from_the_source(self):
        """With one of the two keys on an object in the cluster Flux leaves it as it is, and says Ready. What the API server answers:
        relay_agent_guards_measure.py."""
        import relay_agent_guards_measure as measure
        listed = "['{}', '{}'].exists(k, ".format(*measure.MARKS)
        noted = "(has(object.metadata.annotations) && k in object.metadata.annotations)"
        rules = {name: [" ".join(v["expression"].split()) for v in self.policies[name]["validations"]] for name in ("units", "source")}
        self.assertIn("!variables.ours || !variables.marked", rules["units"])
        self.assertEqual(" ".join(self.variable("units", "marked").split()), f"{listed}k in variables.labels || {noted})")
        self.assertEqual(self.variable("units", "labels"), "has(object.metadata.labels) ? object.metadata.labels : {}")
        self.assertIn(f"!{listed}(has(object.metadata.labels) && k in object.metadata.labels) || {noted})", rules["source"])
        # What is committed is admitted, and says `suspend` itself: a stop by hand ends when Flux applies the file again.
        ours = self.words(self.variable("units", "ours")) - {"flux-system"}
        committed = [yaml.safe_load(read(f"{CLUSTER}{name}.yaml")) for name in sorted(ours)] + [yaml.safe_load(read(f"{SOURCE_TREE}/source.yaml"))]
        self.assertEqual(len(committed), 12)
        for doc in committed:
            metadata = doc["metadata"]
            self.assertFalse({*metadata.get("labels", {}), *metadata.get("annotations", {})} & set(measure.MARKS), metadata["name"])
            self.assertIn(doc["spec"].get("suspend"), (True, False), metadata["name"])

    def test_the_known_workloads_are_the_manifests_own(self):
        self.assertEqual(guards.text(read), read(guards.GUARDS), "run `python3 scripts/relay_agent_site.py render`")
        names, known = guards.table(read)
        self.assertEqual(self.words(self.variable("workloads", "names")), {*names, *(n for v in names.values() for n in v)})
        running = {(doc["metadata"]["namespace"], doc["metadata"]["name"]) for _, doc in tree_objects()
                   if doc["kind"] in ("CronJob", "Job", "Deployment", "StatefulSet", "DaemonSet", "Pod")
                   and doc["metadata"]["namespace"] != "openbao" and doc["metadata"]["name"] != guards.GATE_JOB}
        self.assertLessEqual(running, {(ns, name) for ns, listed in names.items() for name in listed})
        images = {image for accounts in known.values() for listed in accounts.values() for image in listed}
        loose = {i for i in images if not re.search(r"@sha256:[0-9a-f]{64}$", i)}
        self.assertLessEqual(loose, {"registry.invalid/relay-vm-provider-cli:unset", *(
            guards.UNSET.format(name) for name in ("relay-vm-agent", "relay-vm-agent-install"))}, "an image without a digest")

    def test_the_accounts_that_may_get_a_token_are_the_credential_stores_own(self):
        stores = {f"{doc['metadata']['namespace']}/{doc['spec']['provider']['vault']['auth']['kubernetes']['serviceAccountRef']['name']}"
                  for _, doc in tree_objects() if doc["kind"] == "SecretStore"}
        rule = self.policies["tokens"]["validations"][0]["expression"]
        self.assertEqual({w for w in self.words(rule) if re.match(r"relay-[a-z-]+/", w)}, stores)
        self.assertEqual(len(stores), 4)

    def test_no_store_of_the_cluster_reads_openbao_and_none_exists(self):
        """Who reads OpenBao has a SecretStore in its own namespace, so the rule needs no list of the ones that may not."""
        rules = [v["expression"] for v in self.policies["stores"]["validations"]]
        self.assertEqual(self.words(rules[1]), {"vault", "openbao"})
        self.assertLessEqual({"flux-system", "external-secrets"}, self.words(rules[2]))
        found = [path.relative_to(REPO).as_posix() for path in sorted((REPO / "kubernetes").rglob("*.yaml"))
                 if re.search(r"(?m)^\s*(- )?kind: Cluster(SecretStore|Generator)\s*$", path.read_text(encoding="utf-8"))]
        self.assertEqual(found, [], "a store of the whole cluster: which secrets does it read, and with whose account?")

    def test_nobody_else_runs_as_an_account_that_the_guards_trust(self):
        """Which accounts: every one that gotk-components.yaml binds for the whole cluster, and the two of External Secrets that
        read every Secret. The rule sees each kind that starts a pod, and each names its owner by unit or release."""
        flux = {s["name"] for doc in yaml.safe_load_all(read(CLUSTER + "flux-system/gotk-components.yaml"))
                if doc and doc["kind"] == "ClusterRoleBinding" for s in doc["subjects"]}
        self.assertLessEqual({"kustomize-controller", "helm-controller", "source-controller"}, flux)
        self.assertEqual(self.words(self.variable("accounts", "trusted")), flux | {"external-secrets", "external-secrets-cert-controller"})
        rule = self.policies["accounts"]["matchConstraints"]
        self.assertEqual(rule["namespaceSelector"]["matchExpressions"][0]["values"], ["external-secrets", "flux-system"])
        self.assertLessEqual({"pods", "secrets", "replicationcontrollers", "daemonsets", "deployments", "replicasets", "statefulsets",
                              "cronjobs", "jobs"}, {resource for r in rule["resourceRules"] for resource in r["resources"]})
        release, = [doc for doc in yaml.safe_load_all(read(ROOTS["HelmRelease", "external-secrets"])) if doc]
        self.assertEqual((release["metadata"]["namespace"], release["metadata"]["name"]), ("external-secrets", "external-secrets"))
        self.assertNotIn("serviceAccountName", release["spec"], "then another account than helm-controller applies it")
        # The unit `flux-system` applies all of clusters/ai: which Deployment has such an account is a matter of its name.
        self.assertIn("object.metadata.name == variables.pod.serviceAccountName", self.variable("accounts", "owner"))
        for doc in yaml.safe_load_all(read(CLUSTER + "flux-system/gotk-components.yaml")):
            if doc and doc["kind"] == "Deployment":
                self.assertEqual(doc["spec"]["template"]["spec"]["serviceAccountName"], doc["metadata"]["name"], "the rule would refuse it")

    def test_nobody_else_takes_a_token_of_such_an_account_or_enters_its_pod(self):
        """Without a workload that names the account: by the API server's token request, in a pod that runs already, or by a unit
        or a release that names it as its own (`spec.serviceAccountName`), for which Flux then writes. People and kubelets are no service accounts, and neither is asked (measured: scripts/relay_agent_guards_measure.py)."""
        rule = self.policies["identities"]
        self.assertEqual(self.variable("identities", "trusted"), self.variable("accounts", "trusted"))
        self.assertEqual(self.variable("identities", "person"), "!request.userInfo.username.startsWith('system:serviceaccount:')")
        self.assertEqual(rule["matchConstraints"]["namespaceSelector"], self.policies["accounts"]["matchConstraints"]["namespaceSelector"])
        self.assertEqual({(operation, resource) for r in rule["matchConstraints"]["resourceRules"] for operation in r["operations"]
                          for resource in r["resources"]}, {
            ("CREATE", "serviceaccounts/token"), ("CONNECT", "pods/exec"), ("CONNECT", "pods/attach"),
            ("CREATE", "pods/ephemeralcontainers"), ("UPDATE", "pods/ephemeralcontainers"),
            *((operation, resource) for operation in ("CREATE", "UPDATE") for resource in ("helmreleases", "kustomizations"))})
        # Without `has` it is an error for every unit and release, and the rule would refuse them all.
        self.assertEqual(self.variable("identities", "part"), "has(request.subResource) ? request.subResource : ''")
        rules = [" ".join(v["expression"].split()) for v in rule["validations"]]
        self.assertEqual(rules, [
            "variables.person || variables.part != 'token' || !(request.name in variables.trusted)",
            "variables.person || variables.part != 'ephemeralcontainers' || !has(object.spec.serviceAccountName) || "
            "!(object.spec.serviceAccountName in variables.trusted)",
            "variables.person || !(variables.part in ['attach', 'exec'])",
            "variables.person || !(request.kind.kind in ['HelmRelease', 'Kustomization']) || !has(object.spec.serviceAccountName) || "
            "!(object.spec.serviceAccountName in variables.trusted)"])

    def test_what_the_guards_trust_comes_from_files_that_only_the_owner_approves(self):
        """The account of a release is as good as the chart, the values and the unit that bring it."""
        release = posixpath.dirname(ROOTS["HelmRelease", "external-secrets"])
        carriers = [path.relative_to(REPO).as_posix() for path in sorted((REPO / CLUSTER).glob("*.yaml"))
                    if any(doc and doc["kind"] == "Kustomization" and doc["spec"]["path"] == "./" + release
                           for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")))]
        self.assertEqual(carriers, [CLUSTER + "external-secrets.yaml"])
        files = {*ROOTS.values(), *carriers, CLUSTER + "a-new-unit.yaml", CLUSTER + "flux-system/gotk-components.yaml",
                 *(path.relative_to(REPO).as_posix() for path in (REPO / release).rglob("*") if path.is_file())}
        self.assertEqual(open_to_others(files), [])

    def test_who_elsewhere_reads_openbao_is_judged_by_our_names(self):
        rule = self.policies["readers"]
        self.assertEqual(rule["matchConstraints"]["namespaceSelector"], {"matchExpressions": [
            {"key": "kubernetes.io/metadata.name", "operator": "NotIn", "values": list(guards.NAMESPACES)}]})
        refused = self.words(rule["validations"][0]["expression"]) - {"relay-"}  # it only spares the search in most objects
        keys = {entry["remoteRef"]["key"].split("/")[0] for _, doc in tree_objects() if doc["kind"] == "ExternalSecret"
                for entry in doc["spec"]["data"]}
        self.assertEqual(keys, {"relay-agent-iac", "relay-agent-vm"})
        for name in (*guards.NAMESPACES, *keys, "openbao-breakglass-token"):
            self.assertTrue(any(word in name for word in refused), name)
            self.assertTrue(name.startswith(("relay-", "openbao-")), name)
        # A Secret can be asked for without its name: by a store that reads the namespace, by a pattern, or by labels.
        others = " ".join(v["expression"] for v in rule["validations"][2:])
        self.assertIn("object.spec.provider.kubernetes.remoteNamespace != 'openbao'", others)
        self.assertIn("!object.spec.dataFrom.exists(d, has(d.find))", others)
        self.assertIn("!has(object.spec.selector.secret.selector)", others)

    def test_the_two_accounts_of_the_bootstrap_are_alone_and_no_pods(self):
        # What the rule admits is asked of a real API server (scripts/relay_agent_guards_measure.py). Here: its names are the
        # objects' own, the namespace holds nothing else, and the audience is the one that OpenBao's role asks for.
        there = {(doc["kind"], doc["metadata"]["name"]) for _, doc in tree_objects() if doc["metadata"].get("namespace") == "relay-agent-bootstrap"}
        names = {"relay-agent-iac-bootstrap", "relay-agent-release-key-read"}
        self.assertEqual(there, {("ServiceAccount", name) for name in names})
        rule = self.policies["tokens"]["validations"][0]["expression"]
        self.assertLessEqual(names, self.words(rule))
        self.assertIn("object.spec.audiences == ['relay-agent-bootstrap']", rule)
        self.assertIn("\n    LOGIN_AUDIENCE=relay-agent-bootstrap ", read("kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml"))
        self.assertIn("expirationSeconds <= 600", rule)
        self.assertIn('("admin", ["system:masters", "system:authenticated"])', read("scripts/tests/test_talos_apiserver_audit_policy.py"))
        self.assertIn("request.userInfo.username == 'admin'", rule)
        listed, known = guards.table(read)
        self.assertEqual((listed["relay-agent-bootstrap"], known["relay-agent-bootstrap"]), ([], {}), "no workload is known there")

    def test_every_kind_of_the_trees_that_lends_a_right_is_matched(self):
        matched = {(group, resource) for name in ("workloads", "objects")
                   for rule in self.policies[name]["matchConstraints"]["resourceRules"]
                   for group in rule["apiGroups"] for resource in rule["resources"]}
        for rule in (r for p in self.policies.values() for r in p["matchConstraints"]["resourceRules"]):
            self.assertIn(sorted(rule["operations"]), (["CREATE", "UPDATE"], ["CONNECT"], ["CREATE"]))
        # A kind that is not matched is a decision: a Namespace is no object of a namespace, and a Certificate only makes
        # cert-manager write the report's own certificate.
        for _, doc in tree_objects():
            if doc["metadata"].get("namespace") not in guards.NAMESPACES or doc["kind"] == "Certificate":
                continue
            group = doc["apiVersion"].rpartition("/")[0]
            plural = doc["kind"].lower()[:-1] + "ies" if doc["kind"].endswith("y") else doc["kind"].lower() + "s"
            self.assertTrue({(group, plural), (group, "*")} & matched, f"{doc['kind']} of {group or 'core'} is not guarded")


class TheAgent(Policies):
    """vm-agent.yaml: who writes each object of the VM agent's namespace, and what the installer may make elsewhere."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tree = [doc for doc in yaml.safe_load_all("---\n".join(
            path.read_text(encoding="utf-8") for path in sorted((REPO / guards.TREES[-1]).rglob("*.yaml"))  # with what run 2 adds
            if path.name != "kustomization.yaml")) if doc]
        cls.rules = "\n".join(v["expression"] for name in THE_AGENTS for v in cls.policies[name]["validations"])

    def test_the_known_containers_are_the_manifests_own(self):
        self.assertEqual(guards.agent_text(read), read(guards.AGENT_GUARDS), "run `python3 scripts/relay_agent_site.py render`")

    def test_a_generated_name_has_the_end_that_kustomize_writes(self):
        """In a projected volume too, and in no other letters."""
        alone = "          configMap:\n            name: relay-vm-agent-recovery-scripts\n            defaultMode: 365 # 0555\n"
        job, form = guards.AGENT_JOBS[1], "relay-vm-agent-recovery-scripts-[2456789bcdfghkmt]{10}"
        projected = read(job).replace(alone, "          projected: { sources: [{ configMap: { name: relay-vm-agent-recovery-scripts } }] }\n")
        self.assertNotEqual(projected, read(job))
        for text in (read(job), projected):
            made = guards.objects(lambda rel, text=text: text if rel == job else read(rel), [job])[-1]
            self.assertIn(f"scripts configMap {form}", guards.volumes(guards.pod_of(made)))
        self.assertIsNone(re.fullmatch(form, "relay-vm-agent-recovery-scripts-0123456789"))

    def test_the_agents_ways_out_are_the_sites(self):
        """Each of the six policies of Relay's bundle has its own, and two of them have none."""
        def ways(given):
            found = guards.ways_out(lambda rel: {guards.SITE_INPUT: json.dumps(given)}[rel])
            return {name.removeprefix("relay-vm-agent-"): [(peer.get("ipBlock", {}).get("cidr"), port["protocol"], port["port"]) for rule in egress
                                                          for peer in rule["to"] for port in rule["ports"]] for name, egress in found.items()}

        found = ways({"proxmox": {"origin": "https://192.0.2.9:8006"}, "hub": {"origin": "https://hub.example.invalid:444"}, "site": {
            "egress": {"pins": [{"address": address, "port": 443} for address in ("192.0.2.8", "192.0.2.7", "192.0.2.8")]}}})
        planes = [(f"{address}/32", "TCP", 6443) for address, name in guards.firewall.KUBERNETES_NODES.items() if name.startswith("talos-cp")]
        self.assertEqual(len(planes), 3)
        self.assertEqual(found, {
            "default-deny": [], "ingress-hub": [], "egress-dns": [(None, "UDP", 53), (None, "TCP", 53)], "egress-kubernetes-api": planes,
            "egress-hub": [("192.0.2.7/32", "TCP", 444), ("192.0.2.8/32", "TCP", 444)], "egress-proxmox": [("192.0.2.9/32", "TCP", 8006)]})
        unset = ways(None)
        self.assertEqual((unset["egress-hub"], unset["egress-proxmox"]), ([("192.0.2.2/32", "TCP", 443)], [("192.0.2.1/32", "TCP", 443)]))
        named = self.words(self.policies["agent"]["validations"][0]["expression"])
        self.assertLessEqual({f"relay-vm-agent-{name}" for name in found}, named, "the installer may write each of them")
        with self.assertRaises(ValueError):
            guards.cel(["a'b"])

    def test_each_object_of_the_tree_has_its_writer(self):
        """Flux may write what the tree holds in this namespace and what the generator adds to it, and the installer may not."""
        first = " ".join(self.policies["agent"]["validations"][0]["expression"].split())
        by_flux = self.words(" ".join(re.findall(
            r"variables\.flux && [^&|]*?(?:'[^']*'|\[[^]]*\])(?:\) \|\| variables\.name(?:\.(?:matches|startsWith)\('[^']*'| in \[[^]]*\]))*", first)))
        form, = [word for word in by_flux if word.startswith("^")]  # the input of a run has the run in its name
        mine = {form if re.fullmatch(form, doc["metadata"]["name"]) else doc["metadata"]["name"] for doc in self.tree
                if doc["metadata"].get("namespace") == guards.AGENT["namespace"]
                and doc["kind"] in ("ConfigMap", "ServiceAccount", "NetworkPolicy", "Job")}
        # By kustomize; once there is a policy.
        generated = {"relay-vm-agent-runtime-scripts-", "relay-vm-agent-recovery-scripts-", "relay-vm-agent-fleet-policy"}
        self.assertEqual(by_flux, mine | generated)

    def test_the_installers_rights_are_all_named_here(self):
        """A kind that the installer may create, here or in the cluster, is a kind that one of these policies asks about."""
        asked = {(group, resource) for name in (*THE_AGENTS, "objects", "tokens") for rule in self.policies[name]["matchConstraints"]["resourceRules"]
                 for group in rule["apiGroups"] for resource in rule["resources"]}
        component = [doc for doc in yaml.safe_load_all(read("kubernetes/components/relay-vm-sites/installer-role.yaml")) if doc]
        for doc in [*self.tree, *component]:
            if doc["kind"] in ("Role", "ClusterRole") and doc["metadata"]["name"] == guards.INSTALL_JOB:
                for rule in doc["rules"]:
                    if {"create", "patch", "update"} & set(rule["verbs"]):
                        for group in rule["apiGroups"]:
                            self.assertLessEqual({(group, r) for r in rule["resources"]}, asked, doc["metadata"])

    def test_the_names_are_those_of_the_site_input(self):
        import relay_agent_runtime as runtime  # it reads this module
        named = self.words(self.rules)
        self.assertLessEqual(set(runtime.REFERENCES.values()), named)
        given = runtime.example(REPO)["fleetBinding"]
        client = given["hubClientCertificate"]["objectName"]
        self.assertLessEqual({client, given["origin"].split("/")[2].split(":")[0]}, named)
        self.assertNotIn(client + "-client", named, "the hub's certificate comes with its component, and not from the installer")
        self.assertEqual(guards.AGENT["namespace"], runtime.manifests(REPO)["agent_namespace"])
        # The Proxmox token has one writer, External Secrets, and it is mounted in the agent's own pod.
        token = runtime.REFERENCES["proxmoxTokenSecret"]
        self.assertEqual(self.rules.count(token), 1)
        self.assertIn(f"proxmox-token secret {token}", guards.AGENT["volumes"])

    def test_the_agents_ways_are_those_of_the_installers_input(self):
        """What the installer makes the agent's network policies of is what the guard admits. What the API server makes of the rules: the
        measurement."""
        import relay_agent_runtime as runtime
        given = runtime.example(REPO)
        network, ways = given["network"], guards.ways_out(read)
        for name, peer, ports in (("egress-kubernetes-api", "kubernetesApi", network["kubernetesApi"]["ports"]),
                                  *((f"egress-{name}", name, [urllib.parse.urlsplit(given[name]["origin"]).port or 443]) for name in ("hub", "proxmox"))):
            self.assertEqual(ways[f"relay-vm-agent-{name}"], [{"to": [{"ipBlock": {"cidr": cidr}} for cidr in network[peer]["cidrs"]],
                                                               "ports": [{"protocol": "TCP", "port": port} for port in ports]}], name)
        (peer,) = ways["relay-vm-agent-egress-dns"][0]["to"]
        self.assertEqual((peer["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"], peer["podSelector"]["matchLabels"]),
                         (network["dns"]["namespace"], network["dns"]["podLabels"]))
        held = [v["expression"] for v in self.policies["agent"]["validations"] if "object.spec.egress" in v["expression"] or "object.spec.ingress" in v["expression"]]
        self.assertEqual(len(held), 2)
        self.assertIn(f"{{'kubernetes.io/metadata.name': '{network['hubIngress']['namespace']}'}}", held[1])
        self.assertNotIn("variables.same", " ".join(held), "an update is asked about as a whole")

    def test_the_root_ca_comes_from_its_controller_alone(self):
        rule = " ".join(self.policies["agent"]["validations"][0]["expression"].split())
        self.assertEqual(rule.count("'kube-root-ca.crt'"), 1)
        self.assertIn("(variables.user == 'system:serviceaccount:kube-system:root-ca-cert-publisher' && "
                      "variables.name == 'kube-root-ca.crt')", rule)


class TheEndOfRunTwo(unittest.TestCase):
    """recovery/relay_agent_recovery.py: when its time is over it deletes no pod any more."""

    LIMIT = 10

    def run_it(self, line, read_again, written=0):
        """The line comes at second LINE, and the whole log has been read once more at second READ_AGAIN. WRITTEN: how long the line `deleting`
        takes. -> (the record, the deletions)"""
        now, deletions = [0], []

        class Answer:
            def __init__(self, at=0, body=b""):
                self.at, self.lines = at, [body, b""]

            def read(self):
                return self.lines[0]

            def readline(self, _):
                now[0] = max(now[0], self.at)
                return self.lines.pop(0) if self.lines else b""

        def api(method, path, body=None):
            if method == "DELETE":
                deletions.append(now[0])
                return 202, Answer()
            if "/log?" not in path:
                return 200, Answer(body=json.dumps({"items": [{"metadata": {"name": "a", "uid": "u"}, "status": {"phase": "Running"}}]}).encode())
            return 200, Answer(line if path.endswith("&follow=true") else read_again, json.dumps({
                "event": "destroy_sent", "operationId": "op-1"}).encode() + b"\n")

        def passes(seconds):
            now[0] += seconds

        with mock.patch.object(recovery, "emit", lambda event, **_: passes(written if event == "deleting" else 0)):
            record = recovery.watch(api, self.LIMIT, lambda: now[0], passes)
        return record["result"], record["deleted"], deletions

    def test_a_second_pod_waits_for_the_end_of_the_first(self):
        job, = [doc for doc in yaml.safe_load_all(read(guards.AGENT_JOBS[1])) if doc["kind"] == "Job"]
        self.assertEqual([job["spec"][key] for key in ("backoffLimit", "podReplacementPolicy")], [0, "Failed"])

    def test_nothing_is_deleted_after_the_end(self):
        self.assertEqual(self.run_it(5, 6), ("hit", True, [6]))
        self.assertEqual(self.run_it(self.LIMIT, self.LIMIT), ("no line", False, []), "the line came at the end, in a log that was opened before it")
        self.assertEqual(self.run_it(self.LIMIT - 1, self.LIMIT), ("missed", False, []), "the time was over while the log was read again")
        self.assertEqual(self.run_it(5, 6, 1), ("hit", True, [7]))
        self.assertEqual(self.run_it(5, 6, self.LIMIT - 6), ("missed", False, []), "the time was over while the line `deleting` was written")


class Admission(unittest.TestCase):
    """Every admission object of this work: the guards, and the rules that the trees bring."""

    @classmethod
    def setUpClass(cls):
        cls.docs = [doc for rel in (guards.GUARDS, guards.AGENT_GUARDS, guards.ESTATE) for doc in yaml.safe_load_all(read(rel)) if doc] + [
            doc for _, doc in tree_objects() if doc["kind"].startswith("ValidatingAdmission")]

    def test_none_selects_by_a_label_that_somebody_can_take_off(self):
        """The API server sets kubernetes.io/metadata.name itself at every write. Any other label is in the hand
        of whoever may write the namespace."""
        def selectors(node):
            for key, value in (node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()):
                if key in ("namespaceSelector", "objectSelector"):
                    yield value
                else:
                    yield from selectors(value)
        found = {}
        for doc in self.docs:
            for selector in selectors(doc["spec"]):
                found.setdefault(f"{doc['kind']} {doc['metadata']['name']}", set()).update(
                    selector.get("matchLabels", {}), (e["key"] for e in selector.get("matchExpressions", ())))
        self.assertGreater(len(found), 5)
        self.assertEqual({name: keys for name, keys in found.items() if keys != {"kubernetes.io/metadata.name"}}, {})

    def test_none_goes_with_a_line_of_git_before_the_teardown_says_so(self):
        """Flux deletes what a commit takes out of a tree, except an object that says `prune: disabled`. Stage 4 of the teardown
        changes the word for the namespaces that hold the state and for these rules, in one commit. The two rules `-creates`
        get it from their namespaces (scripts/relay_agent_site.py)."""
        def word(doc):
            return doc["metadata"].get("annotations", {}).get("kustomize.toolkit.fluxcd.io/prune")
        state = {doc["metadata"]["name"]: word(doc) for _, doc in tree_objects()
                 if doc["kind"] == "Namespace" and doc["metadata"]["name"] in ("relay-agent-sdn", "relay-agent-vm", "relay-agent-release")}
        stage = set(state.values())
        self.assertEqual((len(state), len(stage)), (3, 1), state)
        self.assertEqual({f"{doc['kind']} {doc['metadata']['name']}": word(doc) for doc in self.docs if {word(doc)} != stage}, {})


class Order(unittest.TestCase):
    def test_every_unit_waits_for_the_guards(self):
        found = {name: unit["spec"] for name, unit in units().items()}

        def before(name, seen=()):
            needs = {d["name"] for d in found[name].get("dependsOn", [])} & set(found)
            return needs.union(*(before(n) for n in needs)) if needs else set()

        for name in set(found) - {FIRST, BRINGS_SOURCE}:
            self.assertIn(FIRST, before(name), f"{name} may start before the guards")
        guard = found[FIRST]
        self.assertNotIn("dependsOn", guard, "a rule that is wrong could hold up the unit that it waits for, and then the commit that "
                                             "corrects the rule would never arrive")
        self.assertIs(guard["wait"], True, "a unit that does not wait is Ready before its objects are")
        self.assertEqual(guard["path"], "./" + posixpath.dirname(guards.GUARDS))
        self.assertEqual({str(s["sourceRef"]) for n, s in found.items() if n != BRINGS_SOURCE}, {str(VERIFIED)},
                         "Flux compares the revision of a dependency only when both have one source")
        self.assertFalse({"healthChecks", "healthCheckExprs", "patches", "postBuild"} & set(guard))
        if guard.get("suspend"):  # a suspended unit never becomes Ready, so this is one more lock and not the only one
            self.assertEqual({n for n, s in found.items() if not s.get("suspend")} - {BRINGS_SOURCE}, set())
        if found[BRINGS_SOURCE].get("suspend"):  # nor has any of them a source then
            self.assertEqual({n for n, s in found.items() if not s.get("suspend")}, set())

    def test_no_proxmox_token_can_be_written_before_the_guards(self):
        # The owner bootstrap writes the tokens with a login of this role, and refuses without it. The Job that makes the
        # role is an object of relay-agent-iac, which waits for the guards.
        holder = [(tree, doc["kind"]) for tree, doc in tree_objects() if "relay-agent-iac-bootstrap" in str(doc.get("data"))]
        self.assertEqual(holder, [("kubernetes/apps/relay-agent-iac", "ConfigMap")])
        self.assertIn('role="auth/kubernetes/role/$1"', read("kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml"))
        self.assertEqual(units()["relay-agent-iac"]["spec"]["path"], "./kubernetes/apps/relay-agent-iac")

    def test_the_guards_come_from_a_path_that_only_the_owner_approves(self):
        self.assertEqual(open_to_others({"kubernetes/apps/relay-agent-guards/a-new-file.yaml", CLUSTER + "relay-agent-guards.yaml",
                                         "scripts/relay_agent_guards.py", "scripts/relay_agent_guards_measure.py",
                                         "scripts/relay_agent_built.py", "scripts/tests/test_relay_agent_guards.py"}), [])


class Measured(unittest.TestCase):
    """What starts .gitea/workflows/relay-agent-guards.yaml, which runs the measurement."""

    WORKFLOW = ".gitea/workflows/relay-agent-guards.yaml"

    class Server:
        """In the place of the API server: it says yes to everything, so the measurement goes through to its end."""
        def __init__(self, *_):
            pass

        def call(self, method, *_, **__):
            return 201 if method == "POST" else 200, {"metadata": {"uid": "x"}}

        def stop(self):
            pass

    def setUp(self):
        doc = yaml.safe_load(read(self.WORKFLOW))
        events = doc.get("on", doc.get(True))  # YAML 1.1 reads `on` as a boolean
        self.paths = events["pull_request"]["paths"]
        self.assertEqual(self.paths, events["push"]["paths"])

    def starts(self, rel):
        """As the forge reads a path filter: `*` ends at a slash, `**` does not."""
        return any(re.fullmatch(re.escape(pattern).replace(r"\*\*", ".*").replace(r"\*", "[^/]*"), rel) for pattern in self.paths)

    def test_a_star_ends_at_a_slash(self):
        self.assertTrue(self.starts("kubernetes/apps/relay-agent-iac/sdn/source.yaml"))
        self.assertFalse(self.starts("kubernetes/apps/apps/x/bootstrap.yaml"))

    def test_every_file_that_the_measurement_reads_starts_it(self):
        """All but the ExternalSecrets elsewhere: a new one must not hold up its application (the workflow's first lines)."""
        import relay_agent_guards_measure as measure
        others, found, read_text = measure.of_others(), set(), Path.read_text

        def reading(path, *args, **kwargs):
            if path.is_relative_to(REPO):
                found.add(path.relative_to(REPO).as_posix())
            return read_text(path, *args, **kwargs)

        with mock.patch.object(measure, "of_others", lambda: others), mock.patch.object(measure, "Server", self.Server), \
                mock.patch.object(measure, "every", functools.cache(measure.every)), mock.patch.object(measure.time, "sleep"), \
                mock.patch.object(sys, "argv", ["measure", "--bin", "."]), mock.patch.object(Path, "read_text", reading), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            measure.main()
        self.assertIn("RESULT ", said.getvalue(), "it went through to its end")
        self.assertLess({guards.GUARDS, guards.ESTATE, measure.GOTK, f"{CLUSTER}tofu-controller.yaml"}, found)
        found |= {Path(module.__file__).relative_to(REPO).as_posix()
                  for module in (measure, measure.guards, measure.guards.source, measure.guards.firewall)}
        self.assertEqual([rel for rel in sorted({*found, self.WORKFLOW}) if not self.starts(rel)], [])

    def test_a_write_that_has_to_be_admitted_is_one_that_no_guard_warns_of(self):
        """What a guard warns of it refuses with `Deny`: the case is wrong today, and not on that day."""
        import relay_agent_guards_measure as measure
        probe, rule = measure.Measure(self.Server()), "relay-agent-guard-agent"
        probe.warning = {rule}
        its, another = (f"299 - \"Validation failed for ValidatingAdmissionPolicy '{name}' with binding '{name}': no\"" for name in (rule, "of-others"))
        for ask, answers in ((lambda: probe.expect("a write", None, (201, {})), {(): 0, (another,): 0, (its,): 1}),
                             (lambda: probe.asked("a write", (500, {})), {(): 0, (another,): 0, (its,): 1}),
                             (lambda: probe.expect("a write", rule, (201, {})), {(): 1, (another,): 1, (its,): 0})):
            for warnings, wrong in answers.items():
                probe.server.warnings, probe.wrong = warnings, 0
                with contextlib.redirect_stdout(io.StringIO()) as said:
                    ask()
                self.assertEqual(probe.wrong, wrong, said.getvalue())

    def test_beside_a_rule_that_refuses_a_warning_is_not_enough(self):
        """A case can name a rule that refuses and one that warns. Then the first has to refuse today, and the second to warn: with the warning
        alone the write is admitted."""
        import relay_agent_guards_measure as measure
        warns, refuses = "relay-agent-guard-agent", "relay-agent-guard-workloads"
        warning = [f"299 - \"Validation failed for ValidatingAdmissionPolicy '{warns}' with binding '{warns}': no\""]
        refused = (422, {"message": f"ValidatingAdmissionPolicy '{refuses}' with binding '{refuses}' denied request: no"})
        for answer, warnings, wrong in ((refused, warning, 0), ((201, {}), warning, 1), ((409, {}), warning, 1), (refused, [], 1)):
            probe = measure.Measure(self.Server())
            probe.warning, probe.server.warnings = {warns}, warnings
            with contextlib.redirect_stdout(io.StringIO()) as said:
                probe.expect("a write", (refuses, warns), answer)
            self.assertEqual(probe.wrong, wrong, said.getvalue())

    def test_the_image_of_the_agents_jobs_is_held_by_either_rule_and_no_case_passes_without_one(self):
        """Two rules refuse another image in these Jobs, and the API server names either. And from a server that refuses nothing, every case
        that names a rule is wrong, these two with the others."""
        import relay_agent_guards_measure as measure
        others, every, expect = measure.of_others(), functools.cache(measure.every), measure.Measure.expect
        jobs = {"the installer's Job with another image", "the Job of run 2 with another image"}

        def measured(rule):
            """(title, does it name a rule, is it as expected) of each case, when this RULE refuses each write with another image, or None."""
            said = f"ValidatingAdmissionPolicy '{rule}' with binding '{rule}' denied request: no"

            class Server(self.Server):
                def call(self, method, path, body=None, *_, **__):
                    return (422, {"message": said}) if rule and "'docker.io/library/alpine:3'" in str(body) else super().call(method)

            def noted(probe, title, guard, *answers):
                before = probe.wrong
                expect(probe, title, guard, *answers)
                cases.append((title, guard is not None, probe.wrong == before))

            cases = []
            with mock.patch.object(measure, "of_others", lambda: others), mock.patch.object(measure, "Server", Server), \
                    mock.patch.object(measure, "every", every), mock.patch.object(measure.time, "sleep"), \
                    mock.patch.object(measure.Measure, "expect", noted), mock.patch.object(sys, "argv", ["measure", "--bin", "."]), \
                    contextlib.redirect_stdout(io.StringIO()):
                measure.main()
            return cases

        for rule in (measure.WORKLOADS, measure.AGENTS):
            self.assertEqual({title for title, _, right in measured(rule) if title in jobs and right}, jobs, rule)
        nobody = measured(None)
        self.assertLessEqual(jobs, {title for title, named, _ in nobody if named})
        self.assertEqual([title for title, named, right in nobody if named and right], [])

    def test_a_name_that_is_taken_is_admitted_and_a_conflict_is_not(self):
        import relay_agent_guards_measure as measure
        rule = "relay-agent-guard-agent"
        for reason, wrong in (("AlreadyExists", 0), ("Conflict", 1)):
            probe = measure.Measure(self.Server())
            probe.warning, probe.server.warnings = {rule}, [f"299 - \"Validation failed for ValidatingAdmissionPolicy '{rule}'\""]
            with contextlib.redirect_stdout(io.StringIO()) as said:
                probe.expect("a write", rule, (409, {"reason": reason}))
            self.assertEqual(probe.wrong, wrong, said.getvalue())

    def test_a_warning_counts_from_each_answer_of_a_case(self):
        """Two cases ask twice before they judge, and the server keeps the warnings of its last answer only."""
        import relay_agent_guards_measure as measure
        warns = "relay-agent-guard-agent"

        class Server(self.Server):
            at = calls = 0

            def call(self, method, *_, **__):
                self.calls += 1
                self.warnings = [f"299 - \"Validation failed for ValidatingAdmissionPolicy '{warns}'\""] if self.calls == self.at else []
                return 404 if method == "GET" else 200, {"spec": {}}

        def wrong(cases, at):
            probe = measure.Measure(Server())
            probe.warning, probe.server.at = {warns}, at
            with contextlib.redirect_stdout(io.StringIO()):
                cases(probe)
            return probe.wrong

        doc = {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "x", "namespace": "x"}, "spec": {}}
        for name, cases, first in (("goes_on", lambda m: measure.goes_on(m, "a write", doc, "x"), 1), ("units_before", measure.units_before, 5)):
            self.assertEqual(wrong(cases, first) - wrong(cases, None), 1, f"{name}: the warning of the first answer is lost")

    def test_an_approval_in_the_tree_is_measured_as_an_update_of_a_workspace_that_waits(self):
        """No object is made with an approval, whichever workspace holds one. The approval comes once, as the file has it, to the
        workspace as it was before, and while the one source of its namespace has the pin of the tree. Without an approval there is no
        such case."""
        import relay_agent_guards_measure as measure
        base, pin, spec = "kubernetes/apps/relay-agent-iac/", "ab" * 20, "c" * 64
        others, every = measure.of_others(), functools.cache(measure.every)

        def measured(approved):
            files, sent = {base + "site/site-values.yaml": {"data": {"plan_commit": pin}}}, []
            for rel in approval.WORKSPACES.values():
                files[base + rel] = doc = yaml.safe_load(read(base + rel))
                doc["spec"]["approvePlan"] = f"plan-main-{pin[:10]}" if approved else ""
                doc["metadata"]["annotations"].update({
                    approval.ANNOTATION: spec if approved else "", approval.SPEC_ANNOTATION: spec, approval.SERIAL: "7" if approved else "6"})

            class Server(self.Server):
                def call(self, method, path, body=None, *_, **__):
                    if "dryRun" not in path:
                        sent.append((method, path.partition("?")[0], copy.deepcopy(body)))
                    return super().call(method)

            with mock.patch.object(measure, "of_others", lambda: others), mock.patch.object(measure, "Server", Server), \
                    mock.patch.object(measure, "every", every), mock.patch.object(measure.time, "sleep"), \
                    mock.patch.object(measure, "read", lambda rel: yaml.safe_dump(files[rel]) if rel in files else read(rel)), \
                    mock.patch.object(sys, "argv", ["measure", "--bin", "."]), contextlib.redirect_stdout(io.StringIO()) as said:
                measure.main()
            return [files[base + rel] for rel in approval.WORKSPACES.values()], sent, int(re.search(r"RESULT (\d+)", said.getvalue())[1])

        waiting, sent, without = measured(False)
        self.assertNotIn(f"plan-main-{pin[:10]}", str(sent))
        approving, sent, answers = measured(True)
        made = [body for method, path, body in sent if method == "POST" and re.search(r"/relay-agent-[a-z]+/terraforms$", path)]
        self.assertEqual({(body["spec"]["approvePlan"], body["metadata"]["annotations"][approval.ANNOTATION],
                           body["metadata"]["annotations"][approval.SERIAL]) for body in made}, {("", "", "6")})

        def at(verb, end, holds=lambda body: True):
            """The places in SENT where VERB went to a path with that END."""
            return [i for i, (method, path, body) in enumerate(sent) if method == verb and path.endswith(end) and holds(body)]

        for before, after in zip(waiting, approving):
            name, namespace = (after["metadata"][key] for key in ("name", "namespace"))
            with self.subTest(name):
                given, = at("PATCH", f"/{namespace}/terraforms/{name}",
                            lambda body: body.get("spec", {}).get("approvePlan") == after["spec"]["approvePlan"])
                self.assertEqual({key: sent[given][2]["metadata"]["annotations"][key] for key in after["metadata"]["annotations"]},
                                 after["metadata"]["annotations"])
                self.assertEqual(sent[given][2]["spec"], after["spec"])
                was = at("POST", f"/{namespace}/terraforms", lambda body: body["metadata"]["name"] == name)[0]
                self.assertEqual((sent[was][2]["spec"], sent[was][2]["metadata"]["annotations"]),
                                 (before["spec"], before["metadata"]["annotations"]))
                brought = at("POST", f"/{namespace}/gitrepositories", lambda body: body["spec"]["ref"].get("commit") == pin)
                self.assertEqual(len(brought), 1, "one source for the workspaces of a namespace")
                gone = at("DELETE", f"/{namespace}/gitrepositories/{sent[brought[0]][2]['metadata']['name']}")[0]
                self.assertLess(max(was, brought[0]), given)
                self.assertLess(given, gone)
        self.assertEqual(answers, without + 3 * len(approving) + len({doc["metadata"]["namespace"] for doc in approving}))

    def test_the_gates_job_is_measured_with_its_run_and_its_image(self):
        """As Flux gets it from kustomize, whatever run is named: its file has neither, and the list of known workloads has both. The list
        and the measurement have them from one function, so that one is compared with what kustomize is told to write."""
        import relay_agent_guards_measure as measure
        tree, job = "kubernetes/apps/relay-agent-jobs", {"kind": "Job", "name": guards.GATE_JOB}
        written = [(one["source"]["name"], one["source"]["fieldPath"], path, target.get("options"))
                   for one in yaml.safe_load(read(f"{tree}/kustomization.yaml"))["replacements"] for target in one["targets"]
                   if all(job.get(key, value) == value for key, value in target["select"].items())
                   for path in target["fieldPaths"] if ".env." not in path]
        self.assertEqual(written, [
            ("relay-agent-jobs-site", "data.gate_image", "spec.template.spec.containers.[name=gate].image", None),
            ("relay-agent-jobs-site", "data.gate_run", "metadata.name", {"delimiter": "-", "index": guards.GATE_JOB.count("-")})])
        image = "registry.invalid/a-cli@sha256:" + "ab" * 32
        site, runs = re.subn(r"(?m)^  gate_run: .+$", '  gate_run: "r1-9"', read(guards.SITE))
        site, images = re.subn(r"(?m)^  gate_image: .+$", f'  gate_image: "{image}"', site)
        self.assertEqual((runs, images), (1, 1))
        with mock.patch.object(measure, "read", lambda rel: site if rel == guards.SITE else read(rel)):
            job, = [doc for doc in measure.documents(tree) if doc["kind"] == "Job"]
            names, known = guards.table(measure.read)
        pod, namespace = guards.pod_of(job), job["metadata"]["namespace"]
        self.assertEqual(job["metadata"]["name"], "relay-agent-vm-gate-r1-r1-9")
        self.assertEqual([job["metadata"]["name"]], names[namespace])
        used = {one["image"] for one in (*pod["initContainers"], *pod["containers"])}
        self.assertIn(image, used)
        self.assertEqual(sorted(used), known[namespace][pod["serviceAccountName"]])

    def test_the_external_secrets_of_other_applications_are_named(self):
        """Those of one day, by their files. None is asked for here that comes later, moves or goes."""
        there = [rel for rel in self.paths if (REPO / rel).is_file() and re.search(r"(?m)^apiVersion: external-secrets\.io/", read(rel))]
        self.assertTrue(there)


class Source(unittest.TestCase):
    """ADR 0052, condition 8. What the API server makes of the rules is measured (scripts/relay_agent_guards_measure.py); what
    source-controller makes of a commit without the signature is in docs/runbooks/relay-agent-applier.md, "Condition 8"."""

    @classmethod
    def setUpClass(cls):
        cls.object = yaml.safe_load(read(f"{SOURCE_TREE}/source.yaml"))
        cls.tree = yaml.safe_load(read(f"{SOURCE_TREE}/kustomization.yaml"))
        cls.policy, = [d["spec"] for d in yaml.safe_load_all(read(guards.GUARDS)) if d["kind"] == "ValidatingAdmissionPolicy"
                       and d["metadata"]["name"] == "relay-agent-guard-source"]

    def test_the_source_takes_main_only_with_the_forges_signature(self):
        parent, = [d["spec"] for d in yaml.safe_load_all(read(CLUSTER + "flux-system/gotk-sync.yaml")) if d["kind"] == "GitRepository"]
        self.assertEqual({k: self.object["metadata"][k] for k in ("name", "namespace")},
                         {"name": VERIFIED["name"], "namespace": "flux-system"})
        # `suspend` may be either: a stop that has to last is a commit of that one line. That the file says it is asked above.
        self.assertEqual({k: v for k, v in self.object["spec"].items() if k != "suspend"}, {
            "interval": "1m", "timeout": "60s", "url": parent["url"], "ref": {"branch": "main"},
            "verify": {"mode": "HEAD", "secretRef": {"name": "relay-agent-forge-key"}}})
        modules = yaml.safe_load(read("kubernetes/apps/relay-agent-iac/source/source.yaml"))["spec"]
        self.assertEqual(modules["url"], parent["url"])

    def test_the_key_is_the_one_file_and_no_other_is_beside_it(self):
        """source-controller takes a signature of ANY key in the Secret."""
        self.assertEqual(self.tree["resources"], ["source.yaml"])
        self.assertEqual(self.tree["secretGenerator"], [{
            "name": self.object["spec"]["verify"]["secretRef"]["name"], "files": [source.KEY.rpartition("/")[2]],
            "options": {"disableNameSuffixHash": True, "labels": {"app.kubernetes.io/part-of": BRINGS_SOURCE}}}])
        self.assertEqual({p.name for p in (REPO / SOURCE_TREE).iterdir()}, {"source.yaml", "kustomization.yaml", "forge.asc"})
        source.pinned(read(source.KEY))  # no key yet, or exactly one

    def test_every_other_unit_reads_that_source_and_rewrites_nothing_of_it(self):
        found = {name: unit["spec"] for name, unit in units().items()}
        self.assertEqual(found.pop(BRINGS_SOURCE)["sourceRef"], {"kind": "GitRepository", "name": "flux-system"})
        self.assertGreater(len(found), 6)
        for name, spec in found.items():
            self.assertEqual(spec["sourceRef"], VERIFIED, f"{name} would take a commit that nobody signed")
            self.assertNotIn(BRINGS_SOURCE, [d["name"] for d in spec.get("dependsOn", [])],
                             f"Flux would stop {name}, and not go on at the last verified commit, while the newest one is not signed")
        rule, = [v["expression"] for d in yaml.safe_load_all(read(guards.GUARDS)) if d["kind"] == "ValidatingAdmissionPolicy"
                 for v in d["spec"].get("variables", []) if v["name"] == "plain"]
        self.assertLessEqual({key for spec in found.values() for key in spec}, Guards.words(rule))
        self.assertFalse({"patches", "postBuild", "components", "images", "targetNamespace", "commonMetadata", "kubeConfig",
                          "serviceAccountName", "namePrefix", "nameSuffix", "decryption"} & Guards.words(rule))

    def test_the_guard_holds_the_source_to_what_is_committed(self):
        texts = " ".join(v["expression"] for v in self.policy["validations"])
        for value in (self.object["spec"]["url"], "main", "HEAD", "relay-agent-forge-key", "forge.asc"):
            self.assertIn(value, Guards.words(texts))
        self.assertEqual({name for rule in self.policy["matchConstraints"]["resourceRules"] for name in rule["resourceNames"]},
                         {self.object["metadata"]["name"], "relay-agent-forge-key"})

    def test_it_is_not_switched_on_without_the_key(self):
        if not units()[BRINGS_SOURCE]["spec"].get("suspend"):
            self.assertIsNotNone(source.pinned(read(source.KEY)), "merge relay-agent/forge-key first")

    def test_only_the_owner_approves_it(self):
        self.assertEqual(open_to_others({SOURCE_TREE + "/a-new-file.yaml", CLUSTER + BRINGS_SOURCE + ".yaml", "scripts/relay_agent_source.py"}), [])

    def test_what_a_key_is(self):
        self.assertEqual(source.fingerprint(sample.KEY), sample.FINGERPRINT)
        self.assertEqual(source.pinned(sample.KEY), sample.FINGERPRINT)
        self.assertIsNone(source.pinned(source.UNSET))
        body = sample.KEY.split("\n")
        broken = {
            "nothing": "", "two keys": sample.KEY * 2, "a word before it": "x\n" + sample.KEY, "a word after it": sample.KEY + "x\n",
            "the private half": sample.KEY.replace("PUBLIC", "PRIVATE"), "a key of ssh": "ssh-ed25519 AAAA x\n",
            "cut off": "\n".join(body[:4] + body[-3:]), "one byte more": "\n".join([*body[:-4], body[-4][:-1] + "QUFB", *body[-3:]]),
            "not base64": sample.KEY.replace("mDME", "m-ME"),
            "a version of the placeholder": source.UNSET.replace("UNSET", "unset")}
        for title, text in broken.items():
            with self.subTest(title), self.assertRaises(source.Problem):
                source.pinned(text)

        def armored(data):
            text = base64.b64encode(data).decode()
            return ("-----BEGIN PGP PUBLIC KEY BLOCK-----\n\n" + "".join(text[i:i + 64] + "\n" for i in range(0, len(text), 64))
                    + "-----END PGP PUBLIC KEY BLOCK-----\n")

        data = base64.b64decode("".join(body[2:-3]))
        self.assertEqual(source.fingerprint(armored(data)), sample.FINGERPRINT)
        for title, extra in (("a second key in one block", data), ("a subkey", b"\xb8" + data[1:2 + data[1]]),
                             ("a private key", b"\x94" + data[1:2 + data[1]])):
            with self.subTest(title), self.assertRaises(source.Problem):
                source.fingerprint(armored(data + extra))


#: A namespace of ours as a Kubernetes object names it: the whole value, a part of a service account's name or of a DNS
#: name, or a word in a sentence or an expression. Not the path of a file.
NAMED = re.compile(r"(?<![\w/-])(relay-agent-guard-[a-z]+|relay-agent-iac-approval(?:-pin)?|relay-agent-(?:sdn|vm)-creates|relay-agent-verified|relay-agent-forge-key|{})(?![\w-]|\.(ya?ml|md|py|nft)\b)".format(
    "|".join(sorted(guards.NAMESPACES, key=len, reverse=True))))
#: A file with nothing but alert rules may name one: a rule reads metrics and lends nobody a right.
READS_ONLY = {"PrometheusRule"}
#: Helm templates: not YAML before Helm renders them. Their text is searched.
TEMPLATES = "kubernetes/apps/infrastructure/helmtest/hack/smoke-chart/templates/"
#: The hub's side of the VM site names the agent's namespace: its policy opens a way there, and its Role is for the installer.
OWN = tuple(tree + "/" for tree in (*guards.TREES, posixpath.dirname(guards.GUARDS), SOURCE_TREE, "kubernetes/components/relay-vm-sites"))
#: But switch 1 of the VM site is this: the hub's one overlay builds from the one component. No other file and no other tree.
SWITCH_1 = ("kubernetes/apps/apps/relay/kustomization.yaml", "kubernetes/components/relay-vm-sites/")
HUB_TREE = "kubernetes/apps/apps"  # what Flux builds that overlay in
BUILDS_FROM = ("resources", "bases", "components", "crds", "generators", "transformers", "patches", "patchesstrategicmerge",
               "patchesjson6902", "replacements")
#: What everything here comes through, and the one file that may define it.
ROOTS = {("GitRepository", "flux-system"): CLUSTER + "flux-system/gotk-sync.yaml",
         ("Kustomization", "flux-system"): CLUSTER + "flux-system/gotk-sync.yaml",
         ("HelmRepository", "external-secrets"): "kubernetes/apps/infrastructure/sources/external-secrets.yaml",
         ("HelmRelease", "external-secrets"): "kubernetes/apps/infrastructure/security/external-secrets/helmrelease.yaml"}
#: Who may name OpenBao's breakglass token, which reads everything: the Jobs that write policies, and what watches over it.
BREAKGLASS = (
    *("kubernetes/apps/infrastructure/security/openbao/" + name for name in (
        "backup-exclusion.yaml", "chatgpt-provision-job.yaml", "devworker-provision-job.yaml", "dsh-provision-job.yaml",
        "estate-provision-job.yaml", "home-net-unifi-provision-job.yaml", "loki-push-provision-job.yaml",
        "raft-snapshot-provision-job.yaml", "raft-snapshot.yaml",
        "relay-budget-provision-job.yaml", "relay-image-signing-provision-job.yaml", "relay-router-provision-job.yaml", "router-sessions-provision-job.yaml",
        "sp-identity-dump-provision-job.yaml", "strive-pg-harness-provision-job.yaml", "workbricks-c1-provision-job.yaml")),
    "kubernetes/apps/tofu-controller-proof/openbao-provision-job.yaml")
EVERYONE = ("system:serviceaccounts", "system:authenticated", "system:unauthenticated")


#: Our documents in OpenBao, wherever they stand in a string (`af/data/relay-agent-iac/...`). Not a directory of this repository.
KEYS = re.compile(r"(?<![\w-])(?<!kubernetes/apps/)(?<!kubernetes/infra/)(relay-agent-(?:iac|vm)/[\w-]*)")
#: These see or change every object that is written, Secrets too. Charts bring theirs; no manifest of this repository is one.
SEES_ALL = ("MutatingWebhookConfiguration", "ValidatingWebhookConfiguration", "MutatingAdmissionPolicy")
TOKEN = "kubernetes.io/service-account"
#: What says who somebody is, and what they may. A patch by operations or a replacement that writes one is not read as an object.
WHO = {"roleRef", "subjects", "serviceAccountName", "serviceAccount"}
#: The one file that may: it takes accounts out of a binding of Flux. test_tofu_controller.py holds each of its patches to the
#: letter, and BuiltElsewhere asks what comes out.
FLUX_PATCHES = build.FLUX_SYSTEM + "/kustomization.yaml"
FLUX_COMPONENTS = build.FLUX_SYSTEM + "/gotk-components.yaml"


@functools.cache
def trusted():
    """The names of the service accounts that the guards let through, as the guards themselves say them."""
    accounts, = [doc["spec"]["variables"] for doc in yaml.safe_load_all(read(guards.ESTATE))
                 if doc["kind"] == "ValidatingAdmissionPolicy" and doc["metadata"]["name"] == "relay-agent-guard-accounts"]
    listed, = [v["expression"] for v in accounts if v["name"] == "trusted"]
    return frozenset(re.findall(r"'system:serviceaccount:[a-z-]+:([a-z0-9-]+)'", read(guards.GUARDS))) | (
        frozenset(re.findall(r"'([^']+)'", listed)))


class Text(LOADER):
    """An unknown tag changes nothing, and `!!binary` is text again."""


Text.add_multi_constructor(None, lambda loader, tag, node: {
    yaml.ScalarNode: loader.construct_scalar, yaml.SequenceNode: lambda n: loader.construct_sequence(n, True),
    yaml.MappingNode: lambda n: loader.construct_mapping(n, True)}[type(node)](node))
Text.add_constructor("tag:yaml.org,2002:binary", lambda loader, node: loader.construct_yaml_binary(node).decode(errors="replace"))


def walk(value):
    """Every value of a document, the keys, and what a string holds that is YAML itself (a patch, a chart's values)."""
    yield value
    if isinstance(value, dict):
        for key, inner in value.items():
            yield key
            if key != "excludedNamespaces":  # what a backup leaves out gives nobody anything
                yield from walk(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from walk(inner)
    elif isinstance(value, str) and re.search("apiVersion|" + build.STRUCTURE, value):
        try:
            for inner in yaml.load_all(value, Text):
                if isinstance(inner, (dict, list)):
                    yield from walk(inner)
        except (yaml.YAMLError, ValueError):
            return  # a script or prose; the string itself was yielded


def rooted(path):
    return posixpath.normpath("/" + str(path).lstrip("/")).rstrip("/") + "/"


def reads_secrets(rules):
    """Do these rules of a role read Secrets that they do not name?"""
    return any({"", "*"} & set(rule.get("apiGroups") or ()) and {"secrets", "*"} & set(rule.get("resources") or ())
               and {"get", "list", "watch", "*"} & set(rule.get("verbs") or ()) and not rule.get("resourceNames") for rule in rules or ())


#: Roles of Kubernetes itself that read no Secret. Another role that no manifest here defines is one that nobody here can read.
HARMLESS = {"view", "system:auth-delegator"}
#: The label by which a role gives its rules to `view`, `edit` or `admin`.
JOINS = "rbac.authorization.k8s.io/aggregate-to-"


def readers_of_secrets(roles, bindings):
    """{(namespace or "-", name)} of each binding that lets somebody read every Secret of the cluster, or of the namespace openbao,
    or that nobody can judge: its role is put together by the API server, or comes from a chart or from Kubernetes."""
    reads, defined = {"cluster-admin", "admin", "edit"}, {role["metadata"]["name"] for role in roles}
    for role in roles:
        if "aggregationRule" in role or reads_secrets(role.get("rules")):
            joins = [key for key, value in (role["metadata"].get("labels") or {}).items() if value == "true"]
            reads |= {role["metadata"]["name"], *(key.removeprefix(JOINS) for key in joins if key.startswith(JOINS))}
    return {(binding["metadata"].get("namespace", "-"), binding["metadata"]["name"]) for binding in bindings
            if (binding["kind"] == "ClusterRoleBinding" or binding["metadata"].get("namespace") == "openbao")
            and binding["roleRef"]["kind"] == "ClusterRole"
            and (binding["roleRef"]["name"] in reads or binding["roleRef"]["name"] not in defined | HARMLESS)}


def problems(name, raw):
    """Why a file outside the trees reaches into them."""
    if name.startswith(TEMPLATES):
        return [f"{name}: names {m[1]}" for m in NAMED.finditer(raw)]
    try:
        found = [value for doc in yaml.load_all(raw, Text) for value in walk(doc)]
    except (yaml.YAMLError, ValueError) as error:
        return [f"{name}: cannot be read, so nobody knows what it holds: {str(error)[:200]}"]
    kinds = {v["kind"] for v in found if isinstance(v, dict) and isinstance(v.get("kind"), str) and {"apiVersion", "metadata"} & set(v)}
    builds = posixpath.basename(name).lower() in ("kustomization.yaml", "kustomization.yml", "kustomization")
    operations = any(isinstance(v, dict) and ({"op", "path"} <= set(v) or "fieldPaths" in v) for v in found)
    if not kinds and not builds and not operations:
        return []  # a workflow, a playbook, a data file: nothing that Flux applies
    return judged(name, found, kinds) + (built_from(name, raw) if builds else [])


def judged(name, found, kinds):
    """The same of the values FOUND in one file, or in one object of a build. NAME is the file, or the path of the unit."""
    out = []
    for value in found:
        if isinstance(value, str):
            named = NAMED.search(value)
            if named and kinds != READS_ONLY:
                out.append(f"{name}: names {named[1]}: {value[:120]!r}")
            if KEYS.search(value):
                out.append(f"{name}: names our document {KEYS.search(value)[1]} of OpenBao")
            if "openbao-breakglass-token" in value and kinds != READS_ONLY and name not in BREAKGLASS:
                out.append(f"{name}: names OpenBao's breakglass token, and is not on the list BREAKGLASS")
            if value.startswith("ENC[") and "Secret" not in kinds:
                out.append(f"{name}: an encrypted value outside a Secret")
        if not isinstance(value, dict):
            continue
        spec = value.get("spec") if isinstance(value.get("spec"), dict) else {}
        metadata = value.get("metadata") if isinstance(value.get("metadata"), dict) else {}
        kind = str(value.get("kind", ""))
        if str(value.get("op", "test")) != "test" and WHO & set(str(value.get("path", "")).split("/")) and name != FLUX_PATCHES:
            out.append(f"{name}: an operation on {value['path']}: write the object as it is to be")
        if any(WHO & set(re.split(r"[.\[\]]", str(field))) for field in value.get("fieldPaths") or ()):
            out.append(f"{name}: a replacement in {value['fieldPaths']}: write the object as it is to be")
        if kind == "Role" and metadata.get("namespace") == "openbao" and reads_secrets(value.get("rules")):
            out.append(f"{name}: the Role {metadata.get('name')} reads Secrets of the namespace openbao that it does not name")
        used = {str(value[field]) for field in ("serviceAccountName", "serviceAccount") if isinstance(value.get(field), str)}
        if str(value.get("type")) == TOKEN + "-token":
            used.add(str((metadata.get("annotations") or {}).get(TOKEN + ".name")))
        if used & trusted() and name != FLUX_COMPONENTS:
            out.append(f"{name}: uses the account {', '.join(sorted(used & trusted()))}, which the guards trust")
        if name != ROOTS.get((kind, str(metadata.get("name"))), name):
            out.append(f"{name}: a second {kind} {metadata['name']}, which everything here comes through")
        if kind in SEES_ALL or (kind == "Restore" and "velero.io" in str(value.get("apiVersion"))):
            out.append(f"{name}: a {kind}, which reads, changes or brings any object of the cluster")
        if value.get("kind") == "Kustomization" and "sourceRef" in spec:
            if name != CLUSTER + "flux-system/gotk-sync.yaml" and any(
                    rooted(spec.get("path") or "").startswith("/" + o) or ("/" + o).startswith(rooted(spec.get("path") or ""))
                    for o in (*OWN, CLUSTER)):
                out.append(f"{name}: a Flux unit over {spec.get('path')}")
            if "postBuild" in spec:
                out.append(f"{name}: `postBuild` puts values in after every check of the files, so nobody can read what is applied")
            if (value.get("metadata") or {}).get("name") in units():
                out.append(f"{name}: a Flux unit with one of our names")
        if str(value.get("kind", "")).endswith("RoleBinding") and any(
                str(s.get("name", "")).startswith(EVERYONE) for s in value.get("subjects") or []):
            out.append(f"{name}: a binding for every account, ours too")
    return out


def built_from(name, raw):
    """What the kustomization NAME takes that nobody may, or that no test reads."""
    out = []
    for doc in yaml.load_all(raw, Text):
        for field, entries in (doc or {}).items():
            for entry in (entries if isinstance(entries, list) else [entries]) if field.lower() in BUILDS_FROM else []:
                for target in [entry] if isinstance(entry, str) else [v for k, v in entry.items() if k.lower() == "path"]:
                    if "\n" in target:
                        continue
                    path = posixpath.normpath(posixpath.join(posixpath.dirname(name), target)) + "/"
                    if (name, path) == SWITCH_1:
                        continue
                    if path.startswith(OWN) or (path.startswith(CLUSTER) and not name.startswith(CLUSTER)):
                        out.append(f"{name}: builds from {target}")
                    elif not (REPO / path).is_dir() and not (
                            target.lower().endswith((".yaml", ".yml", ".json")) and (REPO / path.rstrip("/")).is_file()):
                        out.append(f"{name}: builds from {target}, which is no directory and no YAML file of this repository")
    return out


class Sent(unittest.TestCase):
    """What scripts/relay_agent_guards_measure.py sends is what kustomize would, or it measures a Job that no guard knows."""

    def test_every_job_that_is_sent_is_one_that_the_guards_know(self):
        import relay_agent_guards_measure as measure
        images = {name: f"registry.chifor.me/relay/{name}@sha256:" + "7" * 64 for name in ("vm-agent", "vm-agent-install", "vm-provider-cli")}

        def later(rel):
            """The repository after the first promotion, and with a run of the gate."""
            text = read(rel)
            if rel == guards.RELEASE:
                release = yaml.safe_load(text)
                text = yaml.safe_dump({**release, "agent_image": images["vm-agent"], "installer_image": images["vm-agent-install"]})
            if rel == guards.SITE:
                docs = list(yaml.safe_load_all(text))
                site, = [doc["data"] for doc in docs if doc["metadata"]["name"] == "relay-agent-jobs-site"]
                site.update(gate_run="r1-7", gate_image=images["vm-provider-cli"])
                text = yaml.safe_dump_all(docs)
            return text

        for now in (read, later):
            names, known = guards.table(now)
            with unittest.mock.patch.object(measure, "read", now):
                docs = [doc for tree in guards.TREES for doc in measure.documents(tree)]
            sent = [doc for doc in docs if doc["kind"] in ("Job", "CronJob", "Deployment") and doc["metadata"]["namespace"] != "openbao"]
            self.assertGreater(len(sent), 5)
            for doc in sent:
                pod, namespace = guards.pod_of(doc), doc["metadata"]["namespace"]
                with self.subTest(name=doc["metadata"]["name"], later=now is later):
                    self.assertIn(doc["metadata"]["name"], names[namespace])
                    for container in (*pod.get("initContainers", ()), *pod["containers"]):
                        self.assertIn(container["image"], known[namespace][pod["serviceAccountName"]])
            if now is later:
                self.assertLessEqual({images["vm-agent-install"], images["vm-provider-cli"]}, {
                    c["image"] for doc in sent for c in (*guards.pod_of(doc).get("initContainers", ()), *guards.pod_of(doc)["containers"])})


class Elsewhere(unittest.TestCase):
    """A tripwire (see the top of the file)."""

    def test_no_manifest_of_the_rest_of_the_repository_reaches_into_these_namespaces(self):
        listed = subprocess.run(["git", "-c", "safe.directory=*", "-C", str(REPO), "ls-files", "-z", "--cached", "--others",
                                 "--exclude-standard"], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        names = [n for n in listed.stdout.split("\0") if n.lower().endswith((".yaml", ".yml", ".json", "kustomization"))]
        self.assertGreater(len(names), 500, "the list of files is not the repository's")
        self.assertEqual([n for n in BREAKGLASS if "openbao-breakglass-token" not in read(n)], [], "no longer a reader: take it off")
        found = []
        for name in names:
            if name.startswith(OWN) or re.fullmatch(re.escape(CLUSTER) + r"relay-agent-[a-z-]+\.yaml", name):
                continue
            if (REPO / name).is_file():
                found += problems(name, (REPO / name).read_text(encoding="utf-8", errors="replace"))
        self.assertEqual(found, [])

    def test_a_proxmox_token_has_no_place_in_git_not_even_encrypted(self):
        """OpenBao holds it and nothing else does: whoever has the SOPS key reads every encrypted file of this repository."""
        identity = yaml.safe_load(read("kubernetes/infra/relay-agent-identity/identity.yaml"))
        ours = [part for token in identity["tokens"].values()
                for part in (token["user"], token["openbao"]["path"], token["user"].split("@")[0] + "!")]
        self.assertEqual([doc["metadata"]["name"] for _, doc in tree_objects() if doc["kind"] in ("Secret", "SopsSecret")], [])
        listed = subprocess.run(["git", "-c", "safe.directory=*", "-C", str(REPO), "ls-files", "-z", "--cached", "--others",
                                 "--exclude-standard"], capture_output=True, text=True, encoding="utf-8").stdout.split("\0")
        encrypted = 0
        for name in listed:
            path = REPO / name
            if not name or not path.is_file() or path.is_symlink():
                continue
            text = path.read_bytes().decode("utf-8", "replace")
            # An example of zeros is none, nor is a test's sample. The value itself is never in the message.
            if not name.startswith("scripts/tests/") and re.search(r"@(?:pve|pam)![A-Za-z0-9._-]+=(?!00000000-0000)[0-9a-f]{8}-[0-9a-f]{4}-", text):
                self.fail(f"{name} holds a Proxmox API token")
            if "ENC[" in text and re.search(r'(?m)^\s*"?sops"?:', text):
                encrypted += 1
                self.assertEqual([part for part in ours if part in text], [], name)
        self.assertGreater(encrypted, 20, "the encrypted files of this repository were not found")

    def test_it_can_fail(self):
        pod = "apiVersion: v1\nkind: Pod\nmetadata: {name: x, namespace: %s}\nspec: {}\n"
        unit = ("apiVersion: kustomize.toolkit.fluxcd.io/v1\nkind: Kustomization\nmetadata: {name: %s, namespace: flux-system}\n"
                "spec: {path: %s, sourceRef: {kind: GitRepository, name: flux-system}}\n")
        account = "apiVersion: v1\nkind: Pod\nmetadata: {name: x, namespace: %s}\nspec: {serviceAccountName: %s, containers: []}\n"
        inner = "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: x, namespace: y}\ndata:\n  patch: |\n    metadata:\n      namespace: relay-agent-vm\n"
        for title, name, raw in (
                ("a namespace", "kubernetes/x.yaml", pod % "relay-agent-vm"),
                ("escaped", "kubernetes/x.yaml", pod % r'"relay-agent-\x76m"'),
                ("in JSON", "anywhere/x.json", '{"apiVersion":"v1","kind":"Pod","metadata":{"namespace":"relay-agent-gate"}}'),
                ("inside a string", "kubernetes/x.yaml", inner),
                *((f"escaped inside a string with {end} for the line end", "kubernetes/x.yaml", "apiVersion: v1\nkind: ConfigMap\ndata:\n"
                   rf'  patch: "metadata:{end}  namespace: \"relay-agent-\\x76m\""' + "\n") for end in (r"\r", r"\x85", r"\u2028", r"\u2029")),
                ("an account", "x.yaml", pod % "y" + "---\napiVersion: v1\nkind: X\nuser: system:serviceaccount:relay-agent-release:a\n"),
                ("a DNS name", "x.yaml", pod % "y" + "---\napiVersion: v1\nkind: X\nhost: a.relay-agent-release.svc\n"),
                ("a guard replaced", "x.yaml", "apiVersion: a/v1\nkind: ValidatingAdmissionPolicy\nmetadata: {name: relay-agent-guard-never}\n"),
                ("the rule of the approvals replaced", "x.yaml", "apiVersion: a/v1\nkind: ValidatingAdmissionPolicyBinding\nmetadata: {name: relay-agent-iac-approval}\n"),
                ("our tree in another unit", "x.yaml", unit % ("other", "./kubernetes/apps/relay-agent-jobs")),
                ("a directory above it", "x.yaml", unit % ("other", "./kubernetes/apps")),
                ("the verified source replaced", "x.yaml", "apiVersion: a/v1\nkind: GitRepository\nmetadata: {name: relay-agent-verified}\n"),
                ("another key", "x.yaml", "apiVersion: v1\nkind: Secret\nmetadata: {name: relay-agent-forge-key}\n"),
                ("our unit twice", "x.yaml", unit % ("relay-agent-guards", "./kubernetes/x")),
                ("an overlay", "kubernetes/apps/x/kustomization.yaml", "resources: [../relay-agent-iac/vm]\n"),
                ("the hub's VM sites in another overlay", "kubernetes/apps/apps/x/kustomization.yaml", "components: [../../../components/relay-vm-sites]\n"),
                ("a file of them in the hub's overlay", SWITCH_1[0], "resources: [../../../components/relay-vm-sites/alert.yaml]\n"),
                ("the agent's tree in the hub's overlay", SWITCH_1[0], "resources: [../../relay-agent-runtime]\n"),
                ("a pod as kustomize-controller", "x.yaml", account % ("flux-system", "kustomize-controller")),
                ("a pod as External Secrets", "x.yaml", account % ("external-secrets", "external-secrets")),
                ("a pod as a controller of Kubernetes", "x.yaml", account % ("kube-system", "job-controller")),
                ("a pod as Velero, in the old field", "x.yaml", (account % ("velero", "velero-server")).replace("AccountName", "Account")),
                ("a Secret with a token of Flux", "x.yaml", "apiVersion: v1\nkind: Secret\ntype: kubernetes.io/service-account-token\n"
                 "metadata: {name: x, namespace: flux-system, annotations: {kubernetes.io/service-account.name: helm-controller}}\n"),
                ("a Job with the breakglass token", "x.yaml", pod % "openbao" + "---\napiVersion: batch/v1\nkind: Job\nspec: {template: {spec: "
                 "{containers: [{env: [{valueFrom: {secretKeyRef: {name: openbao-breakglass-token, key: root_token}}}]}]}}}\n"),
                ("an ExternalSecret for our path", "x.yaml", "apiVersion: external-secrets.io/v1\nkind: ExternalSecret\n"
                 "metadata: {name: x, namespace: y}\nspec: {data: [{remoteRef: {key: relay-agent-iac/pve-vm}}]}\n"),
                ("a script for our path", "x.yaml", "apiVersion: v1\nkind: ConfigMap\ndata: {x: 'bao kv get af/relay-agent-iac/pve-sdn'}\n"),
                ("a remote base", "kubernetes/apps/x/kustomization.yaml", "resources: ['https://example.invalid/pod.yaml']\n"),
                ("a remote repository", "kubernetes/apps/x/kustomization.yaml", "resources: [example.invalid/x/y//z?ref=main]\n"),
                ("a resource without a yaml name", "kubernetes/apps/x/kustomization.yaml", "resources: [pod.txt]\n"),
                ("a patch file of operations", "kubernetes/apps/x/patch.yaml", "- {op: replace, path: /metadata/namespace, value: relay-agent-vm}\n"),
                ("a patch file without a version", "kubernetes/apps/x/patch.yaml", "kind: Pod\nmetadata: {name: x, namespace: relay-agent-vm}\n"),
                ("a value that Flux puts in later", "x.yaml", (unit % ("other", "./kubernetes/x")).replace("spec: {", "spec: {postBuild: {substitute: {WHAT: vm}}, ")),
                ("a second source with the root's name", "x.yaml", "apiVersion: source.toolkit.fluxcd.io/v1\nkind: GitRepository\n"
                 "metadata: {name: flux-system, namespace: flux-system}\nspec: {url: 'https://example.invalid/x'}\n"),
                ("a second release of External Secrets", "x.yaml", "apiVersion: helm.toolkit.fluxcd.io/v2\nkind: HelmRelease\n"
                 "metadata: {name: external-secrets, namespace: external-secrets}\nspec: {}\n"),
                ("a unit over every unit", "x.yaml", unit % ("other", "./kubernetes/apps/clusters/ai")),
                ("a webhook that sees every object", "x.yaml", "apiVersion: a/v1\nkind: MutatingWebhookConfiguration\nmetadata: {name: x}\n"),
                ("a restore out of Git", "x.yaml", "apiVersion: velero.io/v1\nkind: Restore\nmetadata: {name: x, namespace: velero}\n"
                 "spec: {backupName: b, namespaceMapping: {a: flux-system}}\n"),
                ("everybody", "x.yaml", "apiVersion: a/v1\nkind: ClusterRoleBinding\nsubjects: [{name: 'system:serviceaccounts'}]\n"),
                ("an operation on a binding", "kubernetes/apps/x/kustomization.yaml", "patches: [{target: {kind: ClusterRoleBinding}, patch: "
                 "'[{op: replace, path: /roleRef/name, value: x}]'}]\n"),
                ("an operation on an account", "kubernetes/apps/x/p.yaml", "- {op: add, path: /spec/template/spec/serviceAccountName, value: x}\n"),
                ("a replacement in a binding", "kubernetes/apps/x/kustomization.yaml", "replacements: [{source: {kind: ConfigMap}, targets: "
                 "[{select: {kind: RoleBinding}, fieldPaths: ['subjects.[name=x].namespace']}]}]\n"),
                ("the same in a file of its own", "kubernetes/apps/x/r.yaml", "source: {kind: ConfigMap}\ntargets: [{select: {kind: RoleBinding}, "
                 "fieldPaths: [roleRef.name]}]\n"),
                ("a Role for every Secret of OpenBao", "x.yaml", "apiVersion: a/v1\nkind: Role\nmetadata: {name: x, namespace: openbao}\n"
                 "rules: [{apiGroups: [''], resources: [secrets], verbs: [list]}]\n"),
                ("unreadable", "x.yaml", "a: [\n"),
                ("another object beside an alert rule", "x.yaml", pod % "relay-agent-vm" + "---\napiVersion: v1\nkind: PrometheusRule\n")):
            with self.subTest(title):
                self.assertTrue(problems(name, raw))
        for title, name, raw in (
                ("a longer name", "x.yaml", pod % "relay-agent-vms" + "# relay-agent-vm\n"),
                ("a Job in Flux's namespace with its own account", "x.yaml", account % ("flux-system", "trueswarm-git-bootstrap")),
                ("the breakglass token where it is known", BREAKGLASS[0], pod % "openbao" + "# x\n---\napiVersion: v1\nkind: X\nname: openbao-breakglass-token\n"),
                ("a directory of the repository", "kubernetes/apps/x/kustomization.yaml", "resources: [../node-fstrim/base, ../tofu-controller/admission.yaml]\n"),
                ("switch 1 of the VM site", SWITCH_1[0], "components: [../../../components/relay-vm-sites, ../../../components/relay-vm-site-approvals]\n"),
                ("operations on something else", "x.yaml", "- {op: replace, path: /spec/replicas, value: 1}\n"),
                ("an operation that only compares", "x.yaml", "- {op: test, path: /roleRef/name, value: x}\n"),
                ("a Role for one Secret of OpenBao", "x.yaml", "apiVersion: a/v1\nkind: Role\nmetadata: {name: x, namespace: openbao}\n"
                 "rules: [{apiGroups: [''], resources: [secrets], resourceNames: [x], verbs: [get]}, {apiGroups: [''], resources: [secrets], verbs: [create]}]\n"),
                ("another store of the same kind", "x.yaml", "apiVersion: external-secrets.io/v1\nkind: SecretStore\nmetadata: {name: external-secrets, namespace: y}\n")):
            with self.subTest(title):
                self.assertEqual(problems(name, raw), [])


class BuiltElsewhere(unittest.TestCase):
    """The same questions to every object as kustomize builds it for Flux (scripts/relay_agent_built.py)."""

    #: Present on main, goes with its file: {file: (account, binding, binding)}, one for each of the two questions below.
    STILL_THERE = {gate.DSH: ("ServiceAccount dsh/dsh-k8s-admin ", "dsh-k8s-admin", "dsh-k8s-admin"),
                   "kubernetes/apps/apps/headlamp/rbac-flux.yaml": (
                       "ServiceAccount headlamp/headlamp ", "headlamp-flux-safeops", "headlamp-readonly")}

    @classmethod
    def still_there(cls):
        return [said for rel, said in cls.STILL_THERE.items() if (REPO / rel).is_file()
                and (rel != gate.DSH or gate.dsh_rights(read(rel)))]

    @classmethod
    def setUpClass(cls):
        cls.all = build.objects()
        # Who is let through is a file. An object of the build is that file's as long as it is what the file says, and one of
        # Flux's own by its kind and name: Flux's directory patches two of them.
        files = {rel: build.documents(read(rel)) for rel in (*BREAKGLASS, *ROOTS.values())}
        of_flux = {(doc["kind"], doc["metadata"].get("namespace"), doc["metadata"]["name"]) for doc in build.documents(read(FLUX_COMPONENTS))}

        def origin(where, doc):
            if where == build.FLUX_SYSTEM and (doc["kind"], doc["metadata"].get("namespace"), doc["metadata"]["name"]) in of_flux:
                return FLUX_COMPONENTS
            return next((rel for rel, docs in files.items() if doc in docs), where)

        cls.sites = [doc for path in sorted((REPO / SWITCH_1[1]).glob("*.yaml")) for doc in build.documents(path.read_text(encoding="utf-8"))]
        cls.elsewhere = [(origin(where, doc), doc) for where, doc in cls.all if not cls.of_switch_1(where, doc)
                         and not (where + "/").startswith(OWN) and not re.fullmatch(re.escape(CLUSTER) + r"relay-agent-[a-z-]+\.yaml", where)]

    @classmethod
    def of_switch_1(cls, where, doc):
        """An object of the component of the VM site, in the tree of the hub, as its file says it. What something changed on the way is none."""
        return where == HUB_TREE and doc in cls.sites

    def test_no_object_that_flux_applies_reaches_into_these_namespaces(self):
        self.assertGreater(len(self.elsewhere), 600)
        self.assertEqual([p for name, doc in self.elsewhere for p in judged(name, list(walk(doc)), {doc["kind"]})], [])

    def test_switch_1_of_the_vm_site_brings_its_objects_as_their_files_say_and_no_other(self):
        """While the switch is off none of them is built, and this says all the same what will be let through."""
        ours = [doc for doc in self.sites if "apiVersion" in doc and judged(HUB_TREE, list(walk(doc)), {doc["kind"]})]
        self.assertGreater(len(ours), 2)
        for doc in ours:
            with self.subTest(kind=doc["kind"], name=doc["metadata"]["name"]):
                self.assertTrue(self.of_switch_1(HUB_TREE, doc))
                self.assertFalse(self.of_switch_1("kubernetes/apps/infrastructure", doc))
                self.assertFalse(self.of_switch_1(HUB_TREE, {**doc, "metadata": {**doc["metadata"], "labels": {"x": "y"}}}))

    def test_what_everything_comes_through_is_built_once_and_as_its_file_says(self):
        for (kind, name), rel in ROOTS.items():
            wanted = [doc for doc in build.documents(read(rel)) if (doc["kind"], doc["metadata"]["name"]) == (kind, name)]
            self.assertEqual(len(wanted), 1)
            self.assertEqual([doc for _, doc in self.all if (doc["kind"], doc["metadata"]["name"]) == (kind, name)], wanted, rel)

    def test_the_forge_is_built_once_and_as_its_files_say(self):
        """What the forge signs, and with which key. Only the owner approves the files that say it, so nothing that is built may say it
        otherwise, or a second time. The release is the document of gitea.yaml, whatever kustomization it goes through. The objects of
        merge-key/ are those of their file, with the namespace and the name of the script that the kustomization there gives them."""
        apps, key = "kubernetes/apps/apps", "kubernetes/apps/apps/gitea/merge-key"
        script, = [doc["metadata"]["name"] for where, doc in self.all if where == key and doc["kind"] == "ConfigMap"]
        text = read(key + "/merge-key.yaml")
        self.assertEqual(text.count("gitea-merge-key-script"), 1)
        ours = [*build.documents(text.replace("gitea-merge-key-script", script)), {
            "apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": script}, "data": {"make-key.sh": read(key + "/make-key.sh")}}]
        wanted = [(apps, doc) for doc in build.documents(read(apps + "/gitea/gitea.yaml"))]
        self.assertEqual([doc["kind"] for _, doc in wanted], ["HelmRepository", "HelmRelease"])
        release = wanted[1][1]
        wanted += [(key, {**doc, "metadata": {**doc["metadata"], "namespace": "gitea"}}) for doc in ours]

        def named(doc):
            return f"{doc['kind']} {doc['metadata'].get('namespace', '-')}/{doc['metadata']['name']}"

        def installs(release):
            spec = release.get("spec") or {}
            return "gitea" in (release["metadata"].get("namespace"), spec.get("targetNamespace"),
                               ((spec.get("chart") or {}).get("spec") or {}).get("chart"))

        def otherwise(everything):
            names = {named(doc) for _, doc in wanted}
            found = [(where, doc) for where, doc in everything if where == key or named(doc) in names
                     or any(map(installs, build.embedded(doc, ("HelmRelease",))))]
            return [f"{where} builds {named(doc)}, which is not what the forge's files say" for where, doc in found if (where, doc) not in wanted] + [
                f"{where} builds {named(doc)} as its file says it {found.count((where, doc))} times" for where, doc in wanted
                if found.count((where, doc)) != 1]
        self.assertEqual(otherwise(self.all), [])

        without = [(where, doc) for where, doc in self.all if doc != release]
        patched = {**release, "spec": {**release["spec"], "values": {**release["spec"]["values"], "one more": "value"}}}
        other, not_ours = {"kind": "HelmRelease", "metadata": {"name": "x", "namespace": "y"}}, "which is not what the forge's files say"
        gone = f"{apps} builds HelmRelease gitea/gitea as its file says it 0 times"
        for title, everything, said in (
                ("no release", without, [gone]),
                ("a patched value", [*without, (apps, patched)], [f"{apps} builds HelmRelease gitea/gitea, {not_ours}", gone]),
                ("the release from another tree", [*without, ("a", release)], [f"a builds HelmRelease gitea/gitea, {not_ours}", gone]),
                ("the release twice", [*self.all, (apps, release)], [gone.replace("0", "2")]),
                ("another one into its namespace", [*self.all, ("a", {**other, "spec": {"targetNamespace": "gitea"}})],
                 [f"a builds HelmRelease y/x, {not_ours}"]),
                ("another one of its chart, inside an object", [*self.all, ("a", {"kind": "X", "metadata": {"name": "x"}, "spec": [
                    {**other, "spec": {"chart": {"spec": {"chart": "gitea"}}}}]})], [f"a builds X -/x, {not_ours}"]),
                ("another Secret of the key", [*self.all, ("a", {"kind": "Secret", "metadata": {"name": "gitea-merge-key", "namespace": "gitea"}})],
                 [f"a builds Secret gitea/gitea-merge-key, {not_ours}"]),
                ("one more object beside the key", [*self.all, (key, {"kind": "Role", "metadata": {"name": "x"}})],
                 [f"{key} builds Role -/x, {not_ours}"])):
            with self.subTest(title):
                self.assertEqual(otherwise(everything), said)

    def test_the_tools_render_the_applier_as_kustomize_builds_it(self):
        """An approval names the hash of what scripts/relay_agent_approval.py renders, and Flux applies what kustomize builds. A folded
        text with a line that is indented deeper is one that the two write differently."""
        def by_name(doc):
            return doc["kind"], doc["metadata"].get("namespace", ""), doc["metadata"]["name"]
        image = None if os.environ.get(build.BUILT) is None else build.pinned_image()  # the choice of build.built
        for unit in ("", "/sdn", "/vm", "/teardown/sdn", "/teardown/vm"):
            path = "kubernetes/apps/relay-agent-iac" + unit
            with self.subTest(path):
                built = sorted(build.documents(build.kustomize(path, REPO, image)), key=by_name)
                self.assertTrue(built)
                self.assertEqual(built, sorted(approval.built(REPO / path), key=by_name))

    def test_the_hub_gets_the_reviewed_vm_sites_from_one_tree(self):
        """scripts/relay_agent_pairing.py builds the hub's tree and no other. A second unit with one of these objects would write it in
        turn with the first one: the ConfigMap of the reviewed file, the Secret that the hub reads, and what fills the one from the other."""
        import relay_agent_pairing as pairing
        name = "relay-vm-site-approvals"

        def given(objects):
            return [(where, o["kind"], o.get("data")) for where, doc in objects
                    for o in build.embedded(doc, ("ConfigMap", "Secret", "ExternalSecret")) if o["metadata"].get("namespace") == "relay"
                    and name in (o["metadata"].get("name"), ((o.get("spec") or {}).get("target") or {}).get("name"))]
        reviewed = [(pairing.HUB_BUILT, "ConfigMap", {"approvals.json": read(pairing.APPROVALS)})]
        if pairing.approver(REPO) is not None:
            reviewed.append((pairing.HUB_BUILT, "ExternalSecret", None))
        included = f"components/{name}\n" in read(pairing.HUB_OVERLAY)
        self.assertLessEqual(pairing.switched_on(REPO), included)
        found = given(self.all)
        self.assertCountEqual(found, reviewed if included else [])
        for second in ({"kind": "ConfigMap", "data": {"approvals.json": "{}"}}, {"kind": "Secret"}, {"kind": "ExternalSecret"},
                       {"kind": "ExternalSecret", "metadata": {"name": "x"}, "spec": {"target": {"name": name}}}):
            second = {**second, "metadata": {"name": name, **second.get("metadata", {}), "namespace": "relay"}}
            for doc in (second, {"kind": "HelmRelease", "spec": {"values": {"extraObjects": [second]}}}):
                self.assertEqual(given([*self.all, ("another/unit", doc)]), [*found, ("another/unit", second["kind"], second.get("data"))])

    def test_nobody_new_is_an_administrator(self):
        """By the rules of a role and not by its name: scripts/relay_agent_final_cut.py asks the same of the live cluster."""
        kinds = {f"{kind.lower()}s": kind for kind in ("Role", "ClusterRole", "RoleBinding", "ClusterRoleBinding")}
        found = {kind: [o for _, doc in self.all for o in build.embedded(doc, (kind,))] for kind in kinds.values()}
        self.assertGreater(min(map(len, found.values())), 10, "the build was not read")
        said = final_cut.administrators(lambda resource: found[kinds[resource.partition(".")[0]]], say=lambda line: None)
        known = [[line for line in said if line.startswith(account) and f" -/{binding}:" in line] for account, binding, _ in self.still_there()]
        self.assertEqual([len(lines) for lines in known], [1] * len(known), said)
        self.assertEqual([line for line in said if [line] not in known], [])

    def test_nobody_new_reads_every_secret(self):
        """Neither in the whole cluster nor in the namespace of OpenBao. test_headlamp_rights.py asks the same of the files."""
        def every(*kinds):
            return [o for _, doc in self.all for o in build.embedded(doc, kinds)]
        roles, bindings = every("ClusterRole"), every("ClusterRoleBinding", "RoleBinding")
        known = {("-", name) for name in ("cluster-reconciler-flux-system", "crd-controller-flux-system", *(name for _, _, name in self.still_there()))}
        self.assertEqual(readers_of_secrets(roles, bindings), known)  # each of these too, or nothing was built, or its line here is old

    def test_the_question_who_reads_secrets_can_fail(self):
        """A role by its rules, by a label that joins it to a built-in one, and one that no manifest here defines: a chart brings
        that, or Kubernetes itself, and nobody here reads its rules."""
        def role(name, resources, verbs=("get",), labels=None):
            return {"kind": "ClusterRole", "metadata": {"name": name, "labels": labels or {}}, "rules": [
                {"apiGroups": [""], "resources": [resources], "verbs": list(verbs)}]}

        def binding(name, to, namespace=None):
            return {"kind": "RoleBinding" if namespace else "ClusterRoleBinding", "roleRef": {"kind": "ClusterRole", "name": to},
                    "metadata": {"name": "b", **({"namespace": namespace} if namespace else {})}}
        plain, secret = role("plain", "pods"), role("secret", "secrets")
        joins = role("joins", "secrets", labels={"rbac.authorization.k8s.io/aggregate-to-view": "true"})
        for title, roles, to, namespace, hit in (
                ("no Secret", [plain], "plain", None, False), ("every Secret", [secret], "secret", None, True),
                ("a role of a chart", [plain], "external-secrets-controller", None, True),
                ("a role of Kubernetes", [plain], "system:controller:clusterrole-aggregation-controller", None, True),
                ("`view`, which reads no Secret", [plain], "view", None, False), ("`view`, that another role joins", [joins], "view", None, True),
                ("the review of tokens", [plain], "system:auth-delegator", None, False), ("in OpenBao's namespace", [secret], "secret", "openbao", True),
                ("a role of a chart in that namespace", [plain], "x", "openbao", True), ("in another namespace", [secret], "secret", "y", False)):
            with self.subTest(title):
                self.assertEqual(bool(readers_of_secrets(roles, [binding("b", to, namespace)])), hit)


class BuiltInCi(unittest.TestCase):
    def test_a_required_check_asks_the_build_and_skips_nothing(self):
        steps = yaml.safe_load(read(".gitea/workflows/manifests.yaml"))["jobs"]["manifests"]["steps"]
        at, = (n for n, step in enumerate(steps) if "bash scripts/manifest-lint.sh" in step.get("run", ""))
        self.assertEqual({k: v for k, v in steps[at + 1].items() if k != "name"}, {  # no `if`, no `|| true`
            "shell": "bash", "env": {build.BUILT: "out"}, "run": (
                "set -euo pipefail\npython3 -B -m unittest -v scripts.tests.test_relay_agent_guards.BuiltElsewhere\n")})

    def test_a_build_that_is_not_whole_is_an_error(self):
        """What manifest-lint wrote, and Flux's own directory beside it, which is not in that: with the image that it pins, also where
        the runner has a kustomize of its own."""
        def docker(command, **_):
            self.assertEqual((command[:2], command[-3:]), (["docker", "run"], [build.pinned_image(), "build", build.FLUX_SYSTEM]))
            return subprocess.CompletedProcess(command, code, "kind: Own\n", "why")
        for here in (None, "/usr/local/bin/kustomize"):
            with self.subTest(here), tempfile.TemporaryDirectory() as out, mock.patch.object(build, "paths", return_value=["./a/b", "./c"]), \
                    mock.patch.object(build.shutil, "which", return_value=here), mock.patch.object(build.subprocess, "run", docker):
                for name in ("01-a__b.yaml", "02-c.yaml"):
                    with self.assertRaisesRegex(build.Problem, "not the whole build"):
                        build.built(REPO, out)
                    (Path(out) / name).write_text(f"kind: X\nof: {name}\n", encoding="utf-8")
                code = 0
                self.assertEqual(build.built(REPO, out), {
                    build.FLUX_SYSTEM: [{"kind": "Own"}], "a/b": [{"kind": "X", "of": "01-a__b.yaml"}], "c": [{"kind": "X", "of": "02-c.yaml"}]})
                code = 1
                with self.assertRaisesRegex(build.Problem, "kustomize build .*flux-system: why"):
                    build.built(REPO, out)
                if not here:
                    self.assertIsNone(build.built(REPO))  # nothing here builds, and nobody promised it

    def test_the_tools_are_compared_with_the_same_kustomize(self):
        """With the image that manifest-lint pins where its build is given, also where the runner has a kustomize of its own."""
        def kustomize(path, repo, image=None):
            asked.add(image)
            return yaml.safe_dump_all(approval.built(repo / path))
        for given, image in (({build.BUILT: "out"}, build.pinned_image()), ({}, None)):
            asked = set()
            with self.subTest(given), mock.patch.dict(os.environ, given), mock.patch.object(build, "kustomize", kustomize), \
                    mock.patch.object(build.shutil, "which", return_value="/usr/local/bin/kustomize"):
                if not given:
                    os.environ.pop(build.BUILT, None)
                BuiltElsewhere("test_the_tools_render_the_applier_as_kustomize_builds_it").debug()
                self.assertEqual(asked, {image})

    def test_what_flux_builds_otherwise_than_it_is_built_here_is_an_error(self):
        def unit(name, path, **more):
            return {"apiVersion": "kustomize.toolkit.fluxcd.io/v1", "kind": "Kustomization", "metadata": {"name": name},
                    "spec": {"path": path, "sourceRef": {"kind": "GitRepository", "name": "flux-system"}, **more}}
        root, plain, thing = unit("flux-system", "./" + CLUSTER), unit("a", "./a"), {"apiVersion": "v1", "kind": "ConfigMap"}
        for title, files, trees, said in (
                ("as it is", [plain], ([root], [thing]), None),
                ("a unit with a patch", [unit("a", "./a", patches=[])], ([root], [thing]), "Flux changes the build of ./a by patches"),
                ("the root with a patch", [plain], ([unit("flux-system", CLUSTER, components=["x"])], [thing]), "Flux changes the build of"),
                ("a unit whose path nobody built", [plain, unit("b", "./b")], ([root], [thing]), "the unit b applies b, which was not built"),
                ("a unit over everything", [plain, unit("b", "./")], ([root], [thing]), "the unit b applies the whole repository"),
                ("a unit that brings a unit", [plain], ([root], [unit("b", "./b")]), "a brings the Flux units b"),
                ("Flux's directory brings a second unit", [plain], ([root, unit("b", "./b")], [thing]), "brings the Flux units flux-system, b")):
            with self.subTest(title), mock.patch.object(build, "unit_files", return_value={"x.yaml": files}), \
                    mock.patch.object(build, "built", return_value={build.FLUX_SYSTEM: trees[0], "a": trees[1]}):
                if said:
                    with self.assertRaisesRegex(build.Problem, re.escape(said)):
                        build.applied()
                else:
                    self.assertEqual(build.applied(), (("x.yaml", plain), (build.FLUX_SYSTEM, root), ("a", thing)))
        with tempfile.TemporaryDirectory() as repo:
            for name in ("a.yaml", "flux-system/kustomization.yaml", "observer/deployment.yaml"):
                path = Path(repo) / CLUSTER / name
                path.parent.mkdir(parents=True, exist_ok=True)
                if name.startswith("observer"):
                    self.assertEqual(build.unit_files(Path(repo)), {CLUSTER + "a.yaml": [{"kind": "X"}]})
                path.write_text("kind: X\n", encoding="utf-8")
            with self.assertRaisesRegex(build.Problem, "holds observer/deployment.yaml"):
                build.unit_files(Path(repo))
        with tempfile.TemporaryDirectory() as repo:
            path = Path(repo) / CLUSTER / "a.yaml"
            path.parent.mkdir(parents=True)
            path.write_text("apiVersion: v1\nkind: List\nitems: [{kind: Kustomization}]\n", encoding="utf-8")
            with self.assertRaisesRegex(build.Problem, "a.yaml: write each object of the list"):
                build.unit_files(Path(repo))

    def test_what_is_written_inside_a_text_is_read_or_it_is_an_error(self):
        """The values of a chart may hold whole objects as a text."""
        binding = "kind: ClusterRoleBinding\nmetadata: {name: x}\nroleRef: {name: cluster-admin}\n"
        for title, text, names in (
                ("one", binding, ["x"]), ("in JSON", '{"kind":"ClusterRoleBinding","metadata":{"name":"x"},"roleRef":{}}', ["x"]),
                ("with an escaped word", '{"kind":"Cluster\\u0052oleBinding","metadata":{"name":"x"}}', ["x"]),
                ("with an escaped key", '{"k\\u0069nd":"ClusterRoleBinding","metadata":{"name":"x"}}', ["x"]),
                *((f"with an escaped key and {end!r} for the line end", f'"k\\u0069nd": ClusterRoleBinding{end}"metadata":{end}  "name": x', ["x"])
                  for end in "\r\x85\u2028\u2029"),
                ("in a text of a text", "a: |\n  " + binding.replace("\n", "\n  "), ["x"]),
                ("prose", "a kind of text: with: colons", []), ("a script", "kind=$(x)\n[ -n \"$kind\" ] || {\n", [])):
            with self.subTest(title):
                self.assertEqual([o["metadata"]["name"] for o in build.embedded({"values": [text]}, ("ClusterRoleBinding",))], names)
        template = binding.replace("name: x", "name: {{ .Release.Name }}")
        for text in (template, *(template.replace("roleRef", key) for key in ('"role\\u0052ef"', '"role\\x52ef"', '"role\\U00000052ef"'))):
            with self.subTest(text), self.assertRaisesRegex(build.Problem, "a roleRef cannot be read"):
                list(build.embedded({"values": [text]}, ("ClusterRoleBinding",)))
        # The expression of an admission rule asks about a binding and is none. In any other object the same words are the error.
        rule = {"apiVersion": "admissionregistration.k8s.io/v1", "kind": "ValidatingAdmissionPolicy", "metadata": {"name": "x"},
                "spec": {"validations": [{"expression": "!variables.one || request.kind.kind != 'RoleBinding' || object.roleRef.name == 'x'"}]}}
        self.assertEqual(list(build.embedded([rule], ("RoleBinding", "ClusterRoleBinding"))), [])
        with self.assertRaisesRegex(build.Problem, "a roleRef cannot be read"):
            list(build.embedded([{**rule, "kind": "ConfigMap"}], ("RoleBinding",)))


if __name__ == "__main__":
    unittest.main()
