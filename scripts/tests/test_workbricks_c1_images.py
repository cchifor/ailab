"""The Workbricks cell's image admission (ADR 0051, decision 3): the ImageValidatingPolicy, the ONE case list, the
negative-test Jobs and their impersonation grant (kubernetes/apps/infrastructure/workbricks-c1-images).

Static checks pin the policy's exact expressions and both public keys, prove the case list is the single file both
runners read (the in-cluster Jobs and scripts/tests/test-workbricks-c1-images-kind.sh), and that the Jobs' identity can
do one thing: impersonate flux-system/workbricks-c1-reconciler. The runner (admission_cases.py) is exercised against
a fake API: an unexpected admit or an inconclusive answer fails the run; only the expected refusal passes.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import re
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[2]
TREE = ROOT / "kubernetes/apps/infrastructure/workbricks-c1-images"
UNIT = ROOT / "kubernetes/apps/clusters/ai/workbricks-c1-images.yaml"
POLICY = TREE / "policy/image-policy.yaml"
GUARD = TREE / "policy/replicaset-guard.yaml"
CLUSTER = ROOT / "kubernetes/apps/clusters/ai"
RELEASE_UNIT = CLUSTER / "workbricks-release.yaml"
RELEASE_GUARDS = ROOT / "kubernetes/apps/infrastructure/workbricks-release/admission-guards.yaml"
KIND_TEST = ROOT / "scripts/tests/test-workbricks-c1-images-kind.sh"
RECONCILER_RBAC = ROOT / "kubernetes/apps/infrastructure/workbricks-c1-operator/reconciler-rbac.yaml"
PROBE_JOB = ROOT / "kubernetes/apps/infrastructure/s2s-phase4-probe/job.yaml"
CELL = ("workbricks-c1", "workbricks-c1-data", "workbricks-c1-sandbox")
# sha256 of each PEM without its trailing newline, as the provision Job logged them (operator check, 2026-12-25).
KEY_SHA256 = {
    "active": "6fa96d2be665cb620ba79cfd2c453eadda29c7bdabc137694900dbb0128d230b",
    "standby": "f814ff84da320bb8661c6aea5fffd6dbf5d9ee5f105817e4b7cf63aff417c002",
}
KEY_FILES = {"active": "docs/keys/workbricks-c1-image.pub", "standby": "docs/keys/workbricks-c1-image-standby.pub"}
EXPRESSIONS = [
    "!has(object.metadata.annotations) || !('kyverno.io/verify-images' in object.metadata.annotations)",
    "variables.specImages.all(i, i.matches('^registry\\\\.chifor\\\\.me/workbricks/(sandbox|sandbox-router)@sha256:"
    "[a-f0-9]{64}$') || (request.namespace == 'workbricks-c1-data' && i in variables.allowlist))",
    "variables.matched.all(i, verifyImageSignatures(i, [attestors.active]) > 0 || "
    "verifyImageSignatures(i, [attestors.standby]) > 0)",
]
# The policy's validation messages, exactly as Kyverno quotes them after "Policy <name> failed: ". cases.json's
# `messages` must equal them: a changed message fails this test, not the cell's live negative tests.
MESSAGES = {
    "annotation": "workbricks-c1-images[annotation]: a pod may not carry kyverno.io/verify-images",
    "digest": "workbricks-c1-images[digest]: every image must be registry.chifor.me/workbricks/<unit>@sha256:<hex> or "
              "an allowlisted digest",
    "signature": "workbricks-c1-images[signature]: every registry.chifor.me/workbricks image must carry a signature "
                 "from the active or standby key",
}
# The policy's allowlist, entry for entry and in order, in both policies: the cell's database (the CloudNativePG
# Cluster's imageName: the tag stays, CloudNativePG reads the major version from it), pooler and object store.
# Third-party images we pin and review, unsigned by design, through the registry.chifor.me mirror by digest.
# Admitted in workbricks-c1-data only. Adding an image is one line here, the same line in each policy's allowlist, and
# an allowlisted-* role: in live-images.json, in the allowlisted-* cases of cases.json and in the role pins below.
ALLOWLIST = (
    "registry.chifor.me/cloudnative-pg/postgresql:17.11@sha256:70664ebcfa1100361b5bdc28bbf06fdbe08db2dc4ad7bd14de33c5e05fe8ea8e",
    "registry.chifor.me/cloudnative-pg/pgbouncer@sha256:9bce905b0be1ce9c0de8c694ef0cfb8d3707f7dbfb4b51213fc867b5d66b87c3",
    "registry.chifor.me/rustfs/rustfs@sha256:9ca9559533b537d10482fe923288b676ad08f92a7069d9a17327fbae3cab688b",
)
SPEC_IMAGES = ("object.spec.containers.map(c, c.image) + (has(object.spec.initContainers) ? "
               "object.spec.initContainers.filter(c, !(variables.cnpgWrite && c.name == 'bootstrap-controller' && "
               "c.image in variables.cnpgImages)).map(c, c.image) : []) + (has(object.spec.ephemeralContainers) ? "
               "object.spec.ephemeralContainers.map(c, c.image) : [])")
# ADR 0051, decision 3 as amended (the operator's ruling, 2026-12-26): CloudNativePG's bootstrap-controller init
# container, by exact tag, in workbricks-c1-data, for the writes its REQUESTER makes: the operator's own (Pod, Job,
# Deployment), the job/replicaset-controller's CREATE of a Pod it controls, and the controllers' and the garbage
# collector's UPDATEs (the job-tracking finalizer, the revision annotation, ownerReferences).
CNPG_IMAGES = ["ghcr.io/cloudnative-pg/cloudnative-pg:1.30.1"]
CNPG_OPERATOR_SA = "system:serviceaccount:cnpg-system:cnpg-operator-cloudnative-pg"
CNPG_UPDATERS = ["system:serviceaccount:kube-system:job-controller",
                 "system:serviceaccount:kube-system:replicaset-controller",
                 "system:serviceaccount:kube-system:deployment-controller",
                 "system:serviceaccount:kube-system:generic-garbage-collector"]
CNPG_WRITE = ("request.namespace == 'workbricks-c1-data' && ("
              f"(request.userInfo.username == '{CNPG_OPERATOR_SA}' && request.kind.kind in ['Pod', 'Job', 'Deployment']) || "
              "(request.operation == 'CREATE' && request.kind.kind == 'Pod' && has(object.metadata.ownerReferences) && "
              "object.metadata.ownerReferences.exists(r, has(r.controller) && r.controller && ("
              "(r.apiVersion == 'batch/v1' && r.kind == 'Job' && "
              "request.userInfo.username == 'system:serviceaccount:kube-system:job-controller') || "
              "(r.apiVersion == 'apps/v1' && r.kind == 'ReplicaSet' && "
              "request.userInfo.username == 'system:serviceaccount:kube-system:replicaset-controller')))) || "
              "(request.operation == 'UPDATE' && request.kind.kind in ['Pod', 'Job', 'Deployment'] && "
              "request.userInfo.username in [" + ", ".join(f"'{u}'" for u in CNPG_UPDATERS) + "]))")
MATCHED = ("images.containers + (has(images.initContainers) ? images.initContainers : []) + "
           "(has(images.ephemeralContainers) ? images.ephemeralContainers : [])")
IMPERSONATE_RULE = {"apiGroups": [""], "resources": ["serviceaccounts"], "resourceNames": ["workbricks-c1-reconciler"],
                    "verbs": ["impersonate"]}
TEST_SA = {"kind": "ServiceAccount", "name": "workbricks-c1-images-test", "namespace": "workbricks-release"}


def docs(path: Path) -> list[dict]:
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


def norm(expr: str) -> str:
    return re.sub(r"\s+", " ", expr).replace("( ", "(").strip()


def flux_units() -> dict[str, dict]:
    """Every Flux Kustomization under clusters/ai, by name."""
    out = {}
    for path in sorted(CLUSTER.rglob("*.yaml")):
        for d in docs(path):
            if d.get("kind") == "Kustomization" and str(d.get("apiVersion", "")).startswith("kustomize.toolkit.fluxcd.io/"):
                out[d["metadata"]["name"]] = d
    return out


def rendered_files(directory: Path) -> set[Path]:
    """The local resource files a kustomization directory renders, through every directory it lists."""
    kz = yaml.safe_load((directory / "kustomization.yaml").read_text(encoding="utf-8"))
    out = set()
    for r in [*(kz.get("resources") or []), *(kz.get("components") or [])]:
        target = (directory / r).resolve()
        if target.is_dir() and (target / "kustomization.yaml").is_file():
            out |= rendered_files(target)
        elif target.is_file():
            out.add(target)
    return out


def load_runner():
    spec = importlib.util.spec_from_file_location("admission_cases", TREE / "admission_cases.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Policy(unittest.TestCase):
    def setUp(self):
        self.pol, self.eph = docs(POLICY)
        self.spec = self.pol["spec"]

    def test_two_policies_identical_but_for_name_resource_and_autogen(self):
        # Kyverno 1.19.1 autogens only for a policy that matches `pods` alone; ephemeral containers come through
        # the subresource. Anything else that differs between the two is a drift.
        self.assertEqual((self.pol["metadata"]["name"], self.eph["metadata"]["name"]),
                         ("workbricks-c1-images", "workbricks-c1-images-ephemeral"))
        self.assertEqual(self.pol["metadata"]["labels"], self.eph["metadata"]["labels"])
        self.assertEqual(self.eph["spec"]["matchConstraints"]["resourceRules"][0]["resources"], ["pods/ephemeralcontainers"])
        self.assertNotIn("autogen", self.eph["spec"])
        a, b = json.loads(json.dumps(self.spec)), json.loads(json.dumps(self.eph["spec"]))
        a.pop("autogen")
        a["matchConstraints"]["resourceRules"][0]["resources"] = ["pods/ephemeralcontainers"]
        self.assertEqual(a, b)

    def test_kind_and_scope(self):
        self.assertEqual(self.pol["apiVersion"], "policies.kyverno.io/v1")
        self.assertEqual(self.pol["kind"], "ImageValidatingPolicy")
        self.assertEqual(self.spec["validationActions"], ["Deny"])
        self.assertEqual(self.spec["failurePolicy"], "Fail")
        self.assertEqual(self.spec["webhookConfiguration"], {"timeoutSeconds": 15})
        self.assertEqual(self.spec["evaluation"], {"background": {"enabled": False}})
        self.assertEqual(self.spec["matchConstraints"], {
            "namespaceSelector": {"matchLabels": {"workbricks/cell": "c1"}},
            "resourceRules": [{"apiGroups": [""], "apiVersions": ["v1"], "operations": ["CREATE", "UPDATE"],
                               "resources": ["pods"]}]})
        self.assertNotIn("matchConditions", self.spec)

    def test_autogen_covers_every_workload_kind_the_reconciler_writes(self):
        # Never replicasets: Kyverno's resourceFilters drop every ReplicaSet request (replicaset-guard.yaml checks them).
        controllers = self.spec["autogen"]["podControllers"]["controllers"]
        self.assertEqual(controllers, ["deployments", "statefulsets", "daemonsets", "jobs", "cronjobs"])
        writable = set()
        for d in docs(RECONCILER_RBAC):
            if d["kind"] == "ClusterRole":
                for r in d["rules"]:
                    if {"create", "update", "patch"} & set(r["verbs"]) and set(r["apiGroups"]) & {"apps", "batch"}:
                        writable |= set(r["resources"])
        self.assertEqual(writable, set(controllers))

    def test_only_workbricks_is_fetched_and_nothing_is_mutated(self):
        self.assertEqual(self.spec["matchImageReferences"], [{"glob": "registry.chifor.me/workbricks/*"}])
        self.assertEqual(self.spec["validationConfigurations"],
                         {"required": False, "mutateDigest": False, "verifyDigest": False})
        self.assertNotIn("credentials", self.spec)  # anonymous read over TLS; never allowInsecureRegistry
        self.assertNotIn("attestations", self.spec)

    def test_exact_expressions(self):
        self.assertEqual([norm(v["expression"]) for v in self.spec["validations"]], [norm(e) for e in EXPRESSIONS])
        self.assertEqual([v["message"] for v in self.spec["validations"]], list(MESSAGES.values()))
        variables = {v["name"]: norm(v["expression"]) for v in self.spec["variables"]}
        self.assertEqual(list(variables), ["allowlist", "cnpgImages", "cnpgWrite", "specImages", "matched"])
        self.assertEqual(variables["specImages"], norm(SPEC_IMAGES))
        self.assertEqual(variables["matched"], norm(MATCHED))
        self.assertEqual(variables["cnpgWrite"], norm(CNPG_WRITE))
        self.assertEqual(variables["cnpgImages"], json.dumps(CNPG_IMAGES).replace('"', "'"))

    def test_the_cnpg_exception_is_per_container_and_names_its_trust_roots(self):
        # Both policies hold the same exception (test_two_policies_identical... pins the rest); the live gate reads
        # these two values back from the live policies, so the parser must see exactly them.
        runner = load_runner()
        for pol in docs(POLICY):
            self.assertEqual(runner.cnpg_trust(pol), (CNPG_IMAGES, CNPG_OPERATOR_SA), pol["metadata"]["name"])
        self.assertEqual(CNPG_OPERATOR_SA, "system:serviceaccount:{}:{}".format(*runner.CNPG_OPERATOR))
        self.assertEqual(json.loads((TREE / "cases.json").read_text(encoding="utf-8"))["cnpgOperator"], CNPG_OPERATOR_SA)
        # Exact tags only: no digest-less repository match, no wildcard, no second name.
        self.assertTrue(all(re.fullmatch(r"ghcr\.io/cloudnative-pg/cloudnative-pg:\d+\.\d+\.\d+", i) for i in CNPG_IMAGES))
        text = POLICY.read_text(encoding="utf-8")
        self.assertEqual(text.count("c.name == 'bootstrap-controller'"), 2)
        kinds = {d.get("kind") for f in TREE.rglob("*.yaml") for d in docs(f)}
        self.assertNotIn("PolicyException", kinds)
        for pol in docs(POLICY):
            self.assertNotIn("matchConditions", pol["spec"])
            # The exception touches initContainers only: containers and ephemeral containers map every image.
            spec_images = next(v["expression"] for v in pol["spec"]["variables"] if v["name"] == "specImages")
            self.assertEqual(norm(spec_images).count("variables.cnpgWrite"), 1)
            self.assertIn("object.spec.containers.map(c, c.image) +", norm(spec_images))
        # The live and kind image roles: the one string the exception admits, and two it must not.
        live = json.loads((TREE / "live-images.json").read_text(encoding="utf-8"))
        self.assertEqual(live["cnpg"], CNPG_IMAGES[0])
        self.assertNotIn(live["cnpg-next"], CNPG_IMAGES)
        self.assertNotIn(live["cnpg-digest"], CNPG_IMAGES)
        self.assertTrue(live["cnpg-digest"].startswith(CNPG_IMAGES[0] + "@sha256:"))
        self.assertFalse({"cnpg", "cnpg-next", "cnpg-digest"} & set(live["unserved"]))

    def test_the_allowlist_is_exactly_the_cells_pinned_third_party_digests(self):
        # A CEL list of single-quoted strings, one per line, each with its comma: whitespace aside, exactly ALLOWLIST.
        for pol in docs(POLICY):
            allow = next(v for v in pol["spec"]["variables"] if v["name"] == "allowlist")
            self.assertEqual(re.sub(r"\s+", "", allow["expression"]), "[" + "".join(f"'{e}'," for e in ALLOWLIST) + "]",
                             pol["metadata"]["name"])
        self.assertEqual(len(set(ALLOWLIST)), len(ALLOWLIST))
        for e in ALLOWLIST:
            # Through the mirror, by digest, and outside matchImageReferences' workbricks/*: Kyverno never fetches an
            # entry, so the [digest] rule alone admits it (under workbricks/ it would still need a signature).
            self.assertRegex(e, r"^registry\.chifor\.me/[a-z0-9._/-]+(:[A-Za-z0-9_.-]+)?@sha256:[a-f0-9]{64}$")
            self.assertFalse(e.startswith("registry.chifor.me/workbricks/"), e)

    def test_both_keys_pinned_offline(self):
        attestors = self.spec["attestors"]
        self.assertEqual([a["name"] for a in attestors], ["active", "standby"])
        for a in attestors:
            self.assertEqual(set(a), {"name", "cosign"})
            self.assertEqual(set(a["cosign"]), {"key", "ctlog"})
            self.assertEqual(a["cosign"]["ctlog"], {"insecureIgnoreTlog": True, "insecureIgnoreSCT": True})
            pem = a["cosign"]["key"]["data"]
            self.assertEqual(hashlib.sha256(pem.rstrip("\n").encode()).hexdigest(), KEY_SHA256[a["name"]])
            committed = (ROOT / KEY_FILES[a["name"]]).read_text(encoding="utf-8")
            self.assertEqual(committed, pem)
        self.assertNotEqual(attestors[0]["cosign"]["key"]["data"], attestors[1]["cosign"]["key"]["data"])


class ReplicaSetGuard(unittest.TestCase):
    """ADR 0051, decision 3 (the ReplicaSet guard, staged first): a ReplicaSet in workbricks-c1-data whose pod template
    carries an init container named bootstrap-controller only from the deployment-controller (UPDATEs also from the
    replicaset-controller and the garbage collector). Kyverno never sees a ReplicaSet (its resourceFilters drop them), so
    a native ValidatingAdmissionPolicy carries it. It lands before the bootstrap-controller exception it exists for; the
    kind run proves it with the real deployment-controller."""

    DEPLOYMENT_CONTROLLER = "system:serviceaccount:kube-system:deployment-controller"
    UPDATERS = ["system:serviceaccount:kube-system:replicaset-controller",
                "system:serviceaccount:kube-system:generic-garbage-collector"]

    def setUp(self):
        self.vap, self.binding = docs(GUARD)

    def test_scope_is_the_data_namespace_and_replicasets_only(self):
        self.assertEqual((self.vap["apiVersion"], self.vap["kind"], self.vap["metadata"]["name"]),
                         ("admissionregistration.k8s.io/v1", "ValidatingAdmissionPolicy", "workbricks-c1-data-replicasets"))
        spec = self.vap["spec"]
        self.assertEqual(spec["failurePolicy"], "Fail")
        self.assertEqual(spec["matchConstraints"], {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "workbricks-c1-data"}},
            "resourceRules": [{"apiGroups": ["apps"], "apiVersions": ["*"], "operations": ["CREATE", "UPDATE"],
                               "resources": ["replicasets"]}]})
        self.assertNotIn("matchConditions", spec)
        self.assertNotIn("paramKind", spec)
        # One of the cell's namespaces (the image policies cover all three by label).
        self.assertIn("workbricks-c1-data", CELL)
        # The namespace the live gate reads (replicaset_gate) and the one the image policy's exception names.
        self.assertEqual(load_runner().CNPG_DATA, "workbricks-c1-data")
        self.assertTrue(CNPG_WRITE.startswith("request.namespace == 'workbricks-c1-data' && ("))

    def test_exact_expressions(self):
        spec = self.vap["spec"]
        self.assertEqual({v["name"]: norm(v["expression"]) for v in spec["variables"]}, {
            "user": "request.userInfo.username",
            "carriesBootstrap": "has(object.spec.template) && has(object.spec.template.spec) && "
                                "has(object.spec.template.spec.initContainers) && "
                                "object.spec.template.spec.initContainers.exists(c, c.name == 'bootstrap-controller')",
            # The UPDATE allowance needs the OLD object to carry it: the replicaset-controller and the garbage collector
            # touch metadata only, and must not turn an ordinary ReplicaSet into a carrying one (review of #2743).
            "carriedBootstrap": "request.operation == 'UPDATE' && has(oldObject.spec.template) && "
                                "has(oldObject.spec.template.spec) && has(oldObject.spec.template.spec.initContainers) && "
                                "oldObject.spec.template.spec.initContainers.exists(c, c.name == 'bootstrap-controller')"})
        (rule,) = spec["validations"]
        self.assertEqual(norm(rule["expression"]).replace("[ ", "["),
                         "!variables.carriesBootstrap || "
                         f"variables.user == '{self.DEPLOYMENT_CONTROLLER}' || "
                         "(variables.carriedBootstrap && variables.user in ["
                         + ", ".join(f"'{u}'" for u in self.UPDATERS) + "])")
        # carriesBootstrap reads `object` (the result of the write) and carriedBootstrap `oldObject`: never swapped.
        self.assertNotIn("oldObject", spec["variables"][1]["expression"])
        self.assertEqual(rule["message"], "A ReplicaSet in workbricks-c1-data that carries the init container "
                         "bootstrap-controller comes only from the deployment-controller (an UPDATE of one that already "
                         "carried it also from the replicaset-controller and the garbage collector): ADR 0051, decision 3.")
        self.assertNotIn("reason", rule)
        # Only kube-controller-manager's own controllers: no human, no operator, no Flux.
        self.assertEqual(set(re.findall(r"'(system:[^']+)'", rule["expression"])),
                         {self.DEPLOYMENT_CONTROLLER, *self.UPDATERS})
        # The same init container name the image policy exempts, and the controllers' usernames its cnpgWrite names.
        self.assertIn("c.name == 'bootstrap-controller'", SPEC_IMAGES)
        self.assertTrue(set(re.findall(r"'(system:[^']+)'", rule["expression"])) <= set(CNPG_UPDATERS))

    def test_the_binding_denies_with_the_policys_own_scope(self):
        self.assertEqual((self.binding["kind"], self.binding["metadata"]["name"]),
                         ("ValidatingAdmissionPolicyBinding", "workbricks-c1-data-replicasets"))
        self.assertEqual(self.binding["spec"], {"policyName": "workbricks-c1-data-replicasets", "validationActions": ["Deny"]})
        self.assertEqual(self.vap["metadata"]["labels"], self.binding["metadata"]["labels"])
        self.assertEqual(self.vap["metadata"]["labels"], docs(POLICY)[0]["metadata"]["labels"])



class CaseList(unittest.TestCase):
    def setUp(self):
        self.doc = json.loads((TREE / "cases.json").read_text(encoding="utf-8"))
        self.cases = self.doc["cases"]
        self.runner = load_runner()

    def test_the_runner_accepts_it(self):
        self.assertEqual(self.runner.load_cases(str(TREE / "cases.json"))["policies"],
                         [d["metadata"]["name"] for d in docs(POLICY)])
        self.assertEqual(self.doc["reconciler"], "system:serviceaccount:flux-system:workbricks-c1-reconciler")

    def test_the_required_cases_run_as_the_reconciler(self):
        rec = [c for c in self.cases if c["as"] == "reconciler"]
        roles = lambda c: set(c.get("containers", [])) | set(c.get("initContainers", [])) | {c.get("image")}
        need = {
            "unsigned digest": lambda c: c["op"] == "create" and c.get("containers") == ["unsigned"],
            "tag": lambda c: c["op"] == "create" and "tag" in roles(c),
            "foreign registry": lambda c: c["op"] == "create" and "foreign" in roles(c),
            "init container": lambda c: "unsigned" in c.get("initContainers", []),
            "ephemeral container": lambda c: c["op"] == "ephemeral",
            "pre-annotated": lambda c: bool(c.get("annotate")),
            "set image to an unsigned digest": lambda c: c["op"] == "set-image" and c["image"] == "unsigned",
        }
        for what, pred in need.items():
            hits = [c for c in rec if pred(c)]
            self.assertTrue(hits, what)
            self.assertTrue(all(c["expect"] != "admit" for c in hits), what)
        self.assertTrue(any(c["expect"] == "admit" for c in rec))

    def test_the_reconciler_cannot_write_pods_so_its_pod_cases_expect_rbac(self):
        (role,) = [d for d in docs(RECONCILER_RBAC) if d["kind"] == "ClusterRole"]
        pod_verbs = {v for r in role["rules"] if "" in r["apiGroups"] and "pods" in r["resources"] for v in r["verbs"]}
        self.assertEqual(pod_verbs, {"get", "list", "watch"})
        self.assertFalse(any("pods/ephemeralcontainers" in r["resources"] for r in role["rules"]))
        for c in self.cases:
            if c["as"] == "reconciler" and c["kind"] == "Pod":
                self.assertEqual(c["expect"], "rbac", c["id"])
            if c["expect"] == "rbac":
                self.assertEqual((c["as"], c["kind"]), ("reconciler", "Pod"), c["id"])

    def test_every_workload_case_kind_is_in_autogen(self):
        pol = docs(POLICY)[0]
        controllers = pol["spec"]["autogen"]["podControllers"]["controllers"]
        for c in self.cases:
            if c["kind"] != "Pod":
                self.assertIn(c["kind"].lower() + "s", controllers, c["id"])

    def test_the_expected_messages_are_the_policys_own(self):
        # Both policies, rule for rule: the runner matches a refusal against these strings exactly.
        for pol in docs(POLICY):
            msgs = [v["message"] for v in pol["spec"]["validations"]]
            self.assertEqual(self.doc["messages"], {re.match(r"workbricks-c1-images\[(\w+)\]: ", m).group(1): m
                                                    for m in msgs}, pol["metadata"]["name"])
        self.assertEqual(self.doc["messages"], MESSAGES)

    def test_every_case_names_its_one_expected_reason(self):
        for c in self.cases:
            self.assertNotIn("reasons", c, c["id"])
            want = {"kyverno": set(MESSAGES) | {"missing-image"}, "rbac": {"forbidden"}}.get(c["expect"])
            if want is None:
                self.assertNotIn("reason", c, c["id"])
            else:
                self.assertIn(c["reason"], want, c["id"])
        # An unsigned subject is refused by the signature rule and nothing else: not a fetch or a digest rule.
        by = {c["id"]: c for c in self.cases}
        for cid in ("unsigned-digest", "statefulset-unsigned", "daemonset-unsigned", "init-container",
                    "set-image-unsigned", "pod-unsigned", "pod-init-unsigned", "pod-ephemeral-unsigned",
                    "pod-set-image-unsigned"):
            self.assertEqual(by[cid]["reason"], "signature", cid)
        for cid in ("tag", "foreign-registry", "unlisted-repository", "job-tag", "cronjob-foreign-init",
                    "allowlisted-repository-tag", "allowlisted-repository-other-digest"):
            self.assertEqual(by[cid]["reason"], "digest", cid)

    def test_the_runner_refuses_an_unknown_or_missing_reason(self):
        rbac = next(c for c in self.cases if c["expect"] == "rbac")
        sig = next(c for c in self.cases if c.get("reason") == "signature")
        bad_docs = []
        for case, change in ((sig, {"reason": "missing"}), (sig, {"reason": None}), (rbac, {"reason": "signature"}),
                             (sig, {"reasons": ["signature"]})):
            bad_docs.append(dict(self.doc, cases=[dict(c, **change) if c is case else c for c in self.cases]))
        bad_docs.append({k: v for k, v in self.doc.items() if k != "messages"})
        bad_docs.append(dict(self.doc, messages={k: v for k, v in MESSAGES.items() if k != "digest"}))
        for doc in bad_docs:
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
                json.dump(doc, fh)
            self.addCleanup(Path(fh.name).unlink)
            with self.assertRaises(self.runner.InputError):
                self.runner.load_cases(fh.name)

    def test_the_cnpg_cases(self):
        # The operator's ruling (2026-12-26): admitted as the operator in workbricks-c1-data only; refused with
        # [digest] in the other cell namespaces, as admin, under another name, as a main container, by another tag
        # or a digest variant, and as the reconciler in every namespace.
        by = {c["id"]: c for c in self.cases}
        init = (["cnpg"], ["bootstrap-controller"])
        shape = lambda c: (c["as"], c["kind"], c.get("containers"), c.get("containerNames"), c.get("initContainers"),
                           c.get("initContainerNames"), c["expect"], c.get("reason"), c.get("admitIn"))
        want = {
            "cnpg-operator-pod": ("cnpg-operator", "Pod", ["signed"], None, *init, "kyverno", "digest", ["workbricks-c1-data"]),
            "cnpg-operator-job": ("cnpg-operator", "Job", ["signed"], None, *init, "kyverno", "digest", ["workbricks-c1-data"]),
            "cnpg-operator-deployment": ("cnpg-operator", "Deployment", ["signed"], None, *init, "kyverno", "digest",
                                         ["workbricks-c1-data"]),
            "cnpg-operator-other-name": ("cnpg-operator", "Pod", ["signed"], None, ["cnpg"], ["bootstrap"], "kyverno",
                                         "digest", None),
            "cnpg-operator-deployment-other-name": ("cnpg-operator", "Deployment", ["signed"], None, ["cnpg"], ["manager"],
                                                    "kyverno", "digest", None),
            "cnpg-operator-main-container": ("cnpg-operator", "Pod", ["signed", "cnpg"], ["c0", "bootstrap-controller"],
                                             None, None, "kyverno", "digest", None),
            "cnpg-operator-next-tag": ("cnpg-operator", "Pod", ["signed"], None, ["cnpg-next"], ["bootstrap-controller"],
                                       "kyverno", "digest", None),
            "cnpg-operator-job-next-tag": ("cnpg-operator", "Job", ["signed"], None, ["cnpg-next"],
                                           ["bootstrap-controller"], "kyverno", "digest", None),
            "cnpg-operator-digest": ("cnpg-operator", "Pod", ["signed"], None, ["cnpg-digest"], ["bootstrap-controller"],
                                     "kyverno", "digest", None),
            # An eligible write still checks every sibling: an unsigned main container ([signature] in -data, where
            # the exempt init container passes; [digest] elsewhere, where it does not), a foreign second init.
            "cnpg-operator-unsigned-main": ("cnpg-operator", "Pod", ["unsigned"], None, *init, "kyverno", "digest", None),
            "cnpg-operator-deployment-unsigned-main": ("cnpg-operator", "Deployment", ["unsigned"], None, *init,
                                                       "kyverno", "digest", None),
            "cnpg-operator-foreign-init": ("cnpg-operator", "Pod", ["signed"], None, ["cnpg", "foreign"],
                                           ["bootstrap-controller", "i1"], "kyverno", "digest", None),
            "cnpg-reconciler-job": ("reconciler", "Job", ["signed"], None, *init, "kyverno", "digest", None),
            "cnpg-reconciler-deployment": ("reconciler", "Deployment", ["signed"], None, *init, "kyverno", "digest", None),
            "cnpg-admin-pod": ("admin", "Pod", ["signed"], None, *init, "kyverno", "digest", None),
            "cnpg-admin-job": ("admin", "Job", ["signed"], None, *init, "kyverno", "digest", None),
            "cnpg-admin-deployment": ("admin", "Deployment", ["signed"], None, *init, "kyverno", "digest", None),
        }
        for cid, w in want.items():
            self.assertEqual(shape(by[cid]), w, cid)
        # Nothing else uses the cnpg roles, names a container or carries admitIn.
        cnpg = lambda c: any(r.startswith("cnpg") for r in c.get("containers", []) + c.get("initContainers", []))
        self.assertEqual(sorted(c["id"] for c in self.cases if cnpg(c) or c["as"] == "cnpg-operator"), sorted(want))
        self.assertEqual(sorted(c["id"] for c in self.cases if "admitIn" in c),
                         ["allowlisted-admin-ephemeral", "allowlisted-admin-pod", "allowlisted-digests",
                          "cnpg-operator-deployment", "cnpg-operator-job", "cnpg-operator-pod"])
        self.assertEqual({c["id"]: c["reasonIn"] for c in self.cases if "reasonIn" in c},
                         {"cnpg-operator-unsigned-main": {"workbricks-c1-data": "signature"},
                          "cnpg-operator-deployment-unsigned-main": {"workbricks-c1-data": "signature"}})
        self.assertEqual([self.runner.expected_reason(by["cnpg-operator-unsigned-main"], ns) for ns in CELL],
                         ["digest", "signature", "digest"])
        self.assertEqual([self.runner.expected_reason(by["cnpg-operator-pod"], ns) for ns in CELL],
                         ["digest", None, "digest"])
        # Every operator case names its identity the way the policies do, and runs on kind only.
        self.assertEqual(self.doc["cnpgOperator"], CNPG_OPERATOR_SA)
        self.assertEqual(self.runner.KIND_ONLY["cnpg-operator"], "as=cnpg-operator runs on the kind cluster only")

    def test_the_runner_refuses_bad_names_or_admit_in(self):
        op = next(c for c in self.cases if c["id"] == "cnpg-operator-pod")
        rbac = next(c for c in self.cases if c["expect"] == "rbac")
        bad_docs = [dict(self.doc, cases=[dict(c, **change) if c is case else c for c in self.cases])
                    for case, change in ((op, {"initContainerNames": ["a", "b"]}), (op, {"initContainerNames": ["c0"]}),
                                         (op, {"initContainerNames": ["Bad_Name"]}), (op, {"admitIn": []}),
                                         (op, {"admitIn": "workbricks-c1-data"}), (rbac, {"admitIn": ["ns"]}),
                                         (op, {"as": "operator"}), (rbac, {"reasonIn": {"ns": "digest"}}),
                                         (op, {"reasonIn": {"ns": "nope"}}), (op, {"reasonIn": {}}),
                                         (op, {"reasonIn": {"workbricks-c1-data": "signature"}}))]
        bad_docs.append({k: v for k, v in self.doc.items() if k != "cnpgOperator"})
        for doc in bad_docs:
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
                json.dump(doc, fh)
            self.addCleanup(Path(fh.name).unlink)
            with self.assertRaises(self.runner.InputError):
                self.runner.load_cases(fh.name)

    def test_the_runner_refuses_a_case_list_without_a_reconciler(self):
        for bad in ({}, {"reconciler": ""}, {"reconciler": None}):
            doc = {k: v for k, v in self.doc.items() if k != "reconciler"} | bad
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
                json.dump(doc, fh)
            self.addCleanup(Path(fh.name).unlink)
            with self.assertRaises(self.runner.InputError, msg=repr(bad)):
                self.runner.load_cases(fh.name)

    def test_a_policy_change_reruns_the_jobs(self):
        # A completed Job is re-run only when its pod template changes: every file of the unit that decides a
        # verdict, the policy included, feeds the content-hashed ConfigMap the Jobs mount.
        kz = yaml.safe_load((TREE / "kustomization.yaml").read_text(encoding="utf-8"))
        (gen,) = kz["configMapGenerator"]
        self.assertNotIn("generatorOptions", kz)  # disableNameSuffixHash would void the trigger
        self.assertEqual(kz["resources"], ["negative-tests.yaml"])
        # The policies' unit lives in policy/ and every file of it feeds the generator, from its own path.
        # The ReplicaSet guard decides no Job verdict (the reconciler writes no ReplicaSets), so it does not feed it.
        policy_kz = yaml.safe_load((POLICY.parent / "kustomization.yaml").read_text(encoding="utf-8"))
        self.assertEqual(policy_kz["resources"], ["image-policy.yaml", "replicaset-guard.yaml"])
        self.assertIn("policy/image-policy.yaml", gen["files"])
        self.assertNotIn("policy/replicaset-guard.yaml", gen["files"])
        for j in [d for d in docs(TREE / "negative-tests.yaml") if d["kind"] == "Job"]:
            self.assertEqual(j["spec"]["template"]["spec"]["volumes"][0]["configMap"]["name"], gen["name"])

    def test_live_roles_are_never_served_and_signed_is_empty(self):
        live = json.loads((TREE / "live-images.json").read_text(encoding="utf-8"))
        digest = hashlib.sha256(b"workbricks-c1-images negative test: no such image").hexdigest()
        # `unsigned`: any registry.chifor.me reference, by digest. Either the no-such-image digest (declared
        # unserved), or a served unsigned image, then off the `unserved` list. Its cases' reasons stay their own.
        self.assertRegex(live["unsigned"], r"^registry\.chifor\.me/[a-z0-9._/-]+@sha256:[a-f0-9]{64}$")
        served = live["unsigned"] != f"registry.chifor.me/workbricks/sandbox@sha256:{digest}"
        self.assertEqual("unsigned" not in live["unserved"], served)
        live["unserved"] = sorted(set(live["unserved"]) | {"unsigned"})
        self.assertEqual(live["unlisted"], f"registry.chifor.me/workbricks/unlisted@sha256:{digest}")
        self.assertEqual(live["foreign"], f"mirror.gcr.io/library/busybox@sha256:{digest}")
        self.assertEqual(live["tag"], "registry.chifor.me/workbricks/sandbox:latest")
        # `missing` has its own digest: it stays unserved (a true missing-image check) when `unsigned` gets served.
        missing = hashlib.sha256(b"workbricks-c1-images negative test: missing digest").hexdigest()
        self.assertEqual(live["missing"], f"registry.chifor.me/workbricks/sandbox@sha256:{missing}")
        self.assertNotEqual(live["missing"], live["unsigned"])
        self.assertIn("missing", live["unserved"])
        self.assertEqual((live["signed"], live["signed-standby"]), ("", ""))
        # The only roles a missing-image refusal may come from: exactly the ones the registry does not serve.
        self.assertEqual(sorted(live["unserved"]), ["missing", "tag", "unlisted", "unsigned"])
        self.runner.load_images(str(TREE / "live-images.json"))

    def test_the_allowlist_admits_its_entries_and_nothing_else_of_their_repositories(self):
        # The entries are admitted in workbricks-c1-data only (the CloudNativePG Cluster's pods and the object store run
        # there), and refused by the [digest] rule in the other cell namespaces: as the reconciler's Deployment, an
        # admin's Pod and an ephemeral container. The database's repository by its tag alone, or by another digest, is
        # refused everywhere. The roles are entries of ALLOWLIST, so a removed entry fails here, not in the live Jobs.
        # The Pod case is the admin's: the reconciler may not create Pods (RBAC refuses it before admission).
        live = json.loads((TREE / "live-images.json").read_text(encoding="utf-8"))
        by = {c["id"]: c for c in self.cases}
        entries = ["allowlisted-database", "allowlisted-pooler", "allowlisted-store"]
        scoped = {"allowlisted-digests": ("reconciler", "create", "Deployment", entries, None),
                  "allowlisted-admin-pod": ("admin", "create", "Pod", entries, None),
                  "allowlisted-admin-ephemeral": ("admin", "ephemeral", "Pod", None, "allowlisted-database")}
        for cid, want in scoped.items():
            c = by[cid]
            self.assertEqual(tuple(c.get(k) for k in ("as", "op", "kind", "containers", "image")), want, cid)
            self.assertEqual([self.runner.expected(c, ns) for ns in CELL], ["kyverno", "admit", "kyverno"], cid)
            self.assertEqual([self.runner.expected_reason(c, ns) for ns in CELL], ["digest", None, "digest"], cid)
        self.assertEqual([live[r] for r in by["allowlisted-digests"]["containers"]], list(ALLOWLIST))
        database, digest = live["allowlisted-database"].split("@")
        nosuch = hashlib.sha256(b"workbricks-c1-images negative test: no such image").hexdigest()
        self.assertEqual(live["allowlisted-tag"], database)
        self.assertEqual(live["allowlisted-other-digest"], f"{database}@sha256:{nosuch}")
        self.assertNotEqual(digest, f"sha256:{nosuch}")
        for cid, role in (("allowlisted-repository-tag", "allowlisted-tag"),
                          ("allowlisted-repository-other-digest", "allowlisted-other-digest")):
            self.assertEqual({k: by[cid][k] for k in ("as", "op", "kind", "containers", "expect", "reason")},
                             {"as": "reconciler", "op": "create", "kind": "Deployment", "containers": [role],
                              "expect": "kyverno", "reason": "digest"}, cid)
            self.assertNotIn(live[role], ALLOWLIST)
        # Never fetched by Kyverno (outside workbricks/*), so never `unserved`: a rule decides each, on every runner.
        allow = [r for r in live if r.startswith("allowlisted")]
        self.assertEqual(sorted(allow), sorted(["allowlisted-database", "allowlisted-pooler", "allowlisted-store",
                                                "allowlisted-tag", "allowlisted-other-digest"]))
        self.assertFalse(set(allow) & set(live["unserved"]))
        self.assertFalse([r for r in allow if live[r].startswith("registry.chifor.me/workbricks/")])

    def test_every_role_a_case_names_is_declared_by_both_runners(self):
        # live-images.json, and the kind harness's own images.json: its heredoc plus the allowlisted-* and cnpg* roles
        # it copies from live-images.json. A role neither declares would be a skip, which the kind gate fails.
        live = json.loads((TREE / "live-images.json").read_text(encoding="utf-8"))
        kind = KIND_TEST.read_text(encoding="utf-8")
        start = kind.index('cat >"$WORK/images.json" <<EOF')
        end = kind.index("\nEOF\n", start)
        heredoc = kind[start:end]
        for want in ('"$PY" - "$WORK/images.json" "$DIR/live-images.json" "$ZOT" <<\'PYX\'',
                     'allow = {r: v for r, v in live.items() if r.startswith("allowlisted")}', "kind.update(allow)",
                     'cnpg = {r: v for r, v in live.items() if r.startswith("cnpg")}', "kind.update(cnpg)"):
            self.assertIn(want, kind[end:kind.index('cp "$WORK/images.json" "$ART/kind-images.json"')])
        kind_roles = set(re.findall(r'"([a-z-]+)": ', heredoc)) | {r for r in live if r.startswith(("allowlisted", "cnpg"))}
        for c in self.cases:
            for role in self.runner.case_roles(c):
                self.assertIn(role, live, c["id"])
                self.assertIn(role, kind_roles, c["id"])

    def test_a_wrongly_signed_digest_is_refused_for_its_signature(self):
        # The checklist's "unsigned or wrongly signed": `wrong-key` is a unit image (workbricks/sandbox, so it reaches the
        # [signature] rule) with a valid signature from a key that is neither attestor. Only kind makes one
        # (KindHarness pins how); live has none, so the case is skipped there and never stands in for anything.
        by = {c["id"]: c for c in self.cases}
        self.assertEqual(by["wrong-key-digest"], {"id": "wrong-key-digest", "as": "reconciler", "op": "create",
                                                  "kind": "Deployment", "containers": ["wrong-key"],
                                                  "expect": "kyverno", "reason": "signature"})
        self.assertEqual([c["id"] for c in self.cases if "wrong-key" in self.runner.case_roles(c)], ["wrong-key-digest"])
        self.assertNotIn("wrong-key", self.runner.HELPER_ROLES)
        live = self.runner.load_images(str(TREE / "live-images.json"))
        self.assertEqual(live["wrong-key"], "")
        self.assertNotIn("wrong-key", live["unserved"])
        self.assertEqual(self.runner.resolve(by["wrong-key-digest"], live), (None, "no wrong-key image on this runner",
                                                                             True))

    def test_a_missing_image_case_and_isolated_reasons(self):
        by = {c["id"]: c for c in self.cases}
        self.assertEqual({k: by["missing-digest"][k] for k in ("as", "op", "containers", "expect", "reason")},
                         {"as": "reconciler", "op": "create", "containers": ["missing"], "expect": "kyverno",
                          "reason": "missing-image"})
        self.assertEqual([c["id"] for c in self.cases if c.get("reason") == "missing-image"], ["missing-digest"])
        # A pre-annotated case's only defect is the annotation: a signed image, so the reason check isolates it.
        for c in self.cases:
            if c.get("annotate"):
                self.assertEqual((c["containers"], c["annotate"], c["reason"]), (["signed"], "signed", "annotation"),
                                 c["id"])
        self.assertEqual(by["unlisted-repository"]["reason"], "digest")  # signed on kind: the digest rule alone

    def test_the_cases_the_registry_step_requires_to_pass(self):
        # live_gate.py --require-pass: the unsigned subjects whose signature rule must be proven live, all on the
        # one `unsigned` role (live-images.json: workbricks/sandbox by digest today, never sandbox-router).
        by = {c["id"]: c for c in self.cases}
        self.assertEqual(self.runner.REGISTRY_PASS, ("unsigned-digest", "statefulset-unsigned", "daemonset-unsigned"))
        for cid in self.runner.REGISTRY_PASS:
            self.assertEqual((by[cid]["as"], by[cid]["op"], by[cid]["containers"], by[cid].get("initContainers"),
                              by[cid]["reason"]), ("reconciler", "create", ["unsigned"], None, "signature"), cid)

    def test_one_file_read_by_both_runners(self):
        kz = yaml.safe_load((TREE / "kustomization.yaml").read_text(encoding="utf-8"))
        (gen,) = kz["configMapGenerator"]
        self.assertEqual(gen["files"], ["admission_cases.py", "cases.json", "policy/image-policy.yaml", "live-images.json"])
        jobs = [d for d in docs(TREE / "negative-tests.yaml") if d["kind"] == "Job"]
        for j in jobs:
            cmd = j["spec"]["template"]["spec"]["containers"][0]["command"]
            self.assertIn("/cases/admission_cases.py", cmd)
            self.assertEqual(cmd[cmd.index("--cases") + 1], "/cases/cases.json")
        kind = KIND_TEST.read_text(encoding="utf-8")
        self.assertIn('DIR="$REPO_ROOT/kubernetes/apps/infrastructure/workbricks-c1-images"', kind)
        self.assertIn('"$PY" "$DIR/admission_cases.py" --cases "$DIR/cases.json"', kind)
        self.assertIn('k kustomize "$DIR"', kind)  # the in-kind Jobs mount the same generated ConfigMap
        self.assertIn('fail "signed targets refused in $ns"', kind)  # not the script's own (unset) $1
        self.assertIn("ac.kind_gate(runs, ac.load_cases(", kind)
        for want in ('as-test-sa-$kindname.json', 'create token workbricks-c1-images-test', 'docker stop "$ZOT"',
                     '"unserved": ["missing"]'):
            self.assertIn(want, kind)
        copies = [p for p in ROOT.rglob("*.json") if ".git" not in p.parts and p.name == "cases.json"
                  and "workbricks-c1-images" in p.read_text(encoding="utf-8", errors="replace")]
        self.assertEqual(copies, [TREE / "cases.json"])


class TestJobs(unittest.TestCase):
    def setUp(self):
        self.docs = docs(TREE / "negative-tests.yaml")

    def test_impersonation_is_that_narrow(self):
        rbac = [d for d in self.docs if d["apiVersion"].startswith("rbac.authorization.k8s.io")]
        self.assertEqual(sorted(d["kind"] for d in rbac), ["Role", "RoleBinding"])
        role = next(d for d in rbac if d["kind"] == "Role")
        binding = next(d for d in rbac if d["kind"] == "RoleBinding")
        self.assertEqual(role["metadata"]["namespace"], "flux-system")
        self.assertEqual(role["rules"], [IMPERSONATE_RULE])
        self.assertEqual(binding["metadata"]["namespace"], "flux-system")
        self.assertEqual(binding["roleRef"], {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role",
                                              "name": role["metadata"]["name"]})
        self.assertEqual(binding["subjects"], [TEST_SA])
        # Nothing else in the unit grants anything.
        self.assertFalse([d for d in docs(POLICY) if "rbac" in d["apiVersion"]])

    def test_the_service_account_is_outside_the_cell(self):
        (sa,) = [d for d in self.docs if d["kind"] == "ServiceAccount"]
        self.assertEqual(sa["metadata"], {"name": TEST_SA["name"], "namespace": TEST_SA["namespace"]})
        self.assertNotIn(sa["metadata"]["namespace"], CELL)
        self.assertIs(sa["automountServiceAccountToken"], False)

    def test_one_job_per_cell_namespace_identical_otherwise(self):
        jobs = [d for d in self.docs if d["kind"] == "Job"]
        self.assertEqual(len(jobs), 3)
        targets = []
        for j in jobs:
            self.assertEqual(j["metadata"]["namespace"], "workbricks-release")
            self.assertEqual(j["metadata"]["annotations"], {"kustomize.toolkit.fluxcd.io/force": "enabled"})
            cmd = j["spec"]["template"]["spec"]["containers"][0]["command"]
            targets.append(cmd[cmd.index("--namespace") + 1])
            self.assertNotIn("--admin", cmd)
            self.assertEqual(cmd[cmd.index("--images") + 1], "/cases/live-images.json")
        self.assertEqual(sorted(targets), sorted(CELL))
        strip = lambda j: json.dumps({**j, "metadata": {**j["metadata"], "name": ""}, "spec": json.loads(
            json.dumps(j["spec"]).replace(json.dumps(targets[jobs.index(j)]), '"NS"'))}, sort_keys=True)
        self.assertEqual(len({strip(j) for j in jobs}), 1)

    def test_the_jobs_check_every_reason(self):
        # Without --check-reasons a refusal by any rule (or for a missing image) would pass: RESULT reasons_checked.
        jobs = [d for d in self.docs if d["kind"] == "Job"]
        self.assertEqual(len(jobs), 3)
        for j in jobs:
            self.assertIn("--check-reasons", j["spec"]["template"]["spec"]["containers"][0]["command"])

    def test_job_shape(self):
        job = next(d for d in self.docs if d["kind"] == "Job")
        spec, pod = job["spec"], job["spec"]["template"]["spec"]
        self.assertEqual((spec["backoffLimit"], spec["activeDeadlineSeconds"], spec["ttlSecondsAfterFinished"]),
                         (0, 600, 604800))
        self.assertEqual(pod["serviceAccountName"], TEST_SA["name"])
        self.assertIs(pod["automountServiceAccountToken"], True)
        self.assertEqual(pod["restartPolicy"], "Never")
        (c,) = pod["containers"]
        probe = next(d for d in docs(PROBE_JOB) if d["kind"] == "Job")
        self.assertEqual(c["image"], probe["spec"]["template"]["spec"]["containers"][0]["image"])
        self.assertRegex(c["image"], r"@sha256:[a-f0-9]{64}$")
        self.assertEqual(c["securityContext"]["capabilities"], {"drop": ["ALL"]})
        self.assertIs(c["securityContext"]["allowPrivilegeEscalation"], False)
        self.assertIs(c["securityContext"]["readOnlyRootFilesystem"], True)
        self.assertIs(pod["securityContext"]["runAsNonRoot"], True)
        self.assertEqual(pod["volumes"], [{"name": "cases", "configMap": {"name": "workbricks-c1-images-cases",
                                                                           "defaultMode": 0o444}}])

    def test_egress_is_the_api_server_only(self):
        (cnp,) = [d for d in self.docs if d["kind"] == "CiliumNetworkPolicy"]
        self.assertEqual(cnp["metadata"]["namespace"], "workbricks-release")
        self.assertEqual(cnp["spec"], {
            "endpointSelector": {"matchLabels": {"app.kubernetes.io/name": "workbricks-c1-images-test"}},
            "egress": [{"toEntities": ["kube-apiserver"], "toPorts": [{"ports": [
                {"port": "443", "protocol": "TCP"}, {"port": "6443", "protocol": "TCP"}]}]}]})

    def test_flux_unit(self):
        (ks,) = docs(UNIT)
        self.assertEqual(ks["spec"]["path"], "./kubernetes/apps/infrastructure/workbricks-c1-images/policy")
        self.assertEqual([d["name"] for d in ks["spec"]["dependsOn"]], ["platform-kyverno"])
        self.assertIs(ks["spec"]["wait"], True)
        self.assertIs(ks["spec"]["prune"], True)
        self.assertNotIn("serviceAccountName", ks["spec"])


class ReleaseUnit(unittest.TestCase):
    """The Jobs ship from the Flux unit whose labels workbricks-release's guards admit, after the policies (#2687)."""

    def setUp(self):
        self.units = flux_units()

    def test_the_unit_that_renders_the_jobs_is_the_one_the_guards_admit(self):
        jobs = (TREE / "negative-tests.yaml").resolve()
        shipping = sorted(name for name, ks in self.units.items()
                          if (ks["spec"]["sourceRef"].get("kind"), ks["spec"]["sourceRef"].get("name"))
                          == ("GitRepository", "flux-system")
                          and (ROOT / ks["spec"]["path"] / "kustomization.yaml").is_file()
                          and jobs in rendered_files((ROOT / ks["spec"]["path"]).resolve()))
        guard = next(d for d in docs(RELEASE_GUARDS) if d["kind"] == "ValidatingAdmissionPolicy"
                     and d["metadata"]["name"] == "workbricks-release-workloads")
        unit = {v["name"]: v["expression"] for v in guard["spec"]["variables"]}["fromThisUnit"]
        name = re.search(r"\['kustomize\.toolkit\.fluxcd\.io/name'\] == '([^']+)'", unit).group(1)
        namespace = re.search(r"\['kustomize\.toolkit\.fluxcd\.io/namespace'\] == '([^']+)'", unit).group(1)
        self.assertEqual(shipping, [name])
        self.assertEqual(self.units[name]["metadata"]["namespace"], namespace)
        # The policies' unit renders the two policies and the ReplicaSet guard, nothing else.
        policies = (ROOT / self.units["workbricks-c1-images"]["spec"]["path"]).resolve()
        self.assertEqual(rendered_files(policies), {POLICY.resolve(), GUARD.resolve()})

    def test_the_jobs_run_after_the_policies_and_the_cell_without_a_cycle(self):
        release = self.units["workbricks-release"]
        self.assertEqual([d["name"] for d in release["spec"]["dependsOn"]],
                         ["workbricks-c1-images", "workbricks-c1-operator"])
        graph = {n: [d["name"] for d in ks["spec"].get("dependsOn") or []] for n, ks in self.units.items()}

        def reaches(start, goal, seen=()):
            return any(d == goal or (d not in seen and reaches(d, goal, (*seen, d))) for d in graph.get(start, []))

        self.assertEqual([n for n in graph if reaches(n, n)], [])
        # wait: a failed Job leaves the unit not Ready; the timeout covers the Jobs' deadline.
        self.assertIs(release["spec"]["wait"], True)
        job = next(d for d in docs(TREE / "negative-tests.yaml") if d["kind"] == "Job")
        timeout = re.fullmatch(r"(\d+)m", release["spec"]["timeout"])
        self.assertGreaterEqual(int(timeout.group(1)) * 60, job["spec"]["activeDeadlineSeconds"])


class FakeApi:
    """Answers by case: every request is recorded; `answers` maps an object-name fragment to (code, body)."""

    def __init__(self, answers, items=None, lookup=None):
        self.answers, self.items, self.calls, self.lookup = answers, items or {}, [], lookup

    def call(self, method, path, body=None, as_user=None, content_type="application/json"):
        self.calls.append((method, path, as_user))
        if method == "GET" and self.lookup:
            return self.lookup
        if method == "GET":
            return 200, {"items": [{"metadata": {"name": n}} for n in self.items.get(path.split("/")[-1].split("?")[0], [])]}
        assert "dryRun=All" in path, path
        name = (body or {}).get("metadata", {}).get("name", "") if isinstance(body, dict) else ""
        for frag, ans in self.answers.items():
            if frag in name or frag in path:
                return ans
        return 500, {"message": "unexpected"}


POLICIES = ["workbricks-c1-images", "workbricks-c1-images-ephemeral"]
HOOK = 'admission webhook "ivpol.validate.kyverno.svc-fail-finegrained-workbricks-c1-images" denied the request: '
DENY = lambda token, policy="workbricks-c1-images": (400, {"message": f"{HOOK}Policy {policy} failed: {MESSAGES[token]}"})
RECONCILER = "system:serviceaccount:flux-system:r"
RBAC = (403, {"reason": "Forbidden", "message": f'pods is forbidden: User "{RECONCILER}" cannot create resource "pods" '
                                                'in API group "" in the namespace "ns"'})
NO_IMPERSONATION = (403, {"reason": "Forbidden", "message": 'serviceaccounts "r" is forbidden: User '
                          '"system:serviceaccount:workbricks-release:workbricks-c1-images-test" cannot impersonate '
                          'resource "serviceaccounts" in API group "" in the namespace "flux-system"'})
# The shapes Kyverno 1.19.1 answered on the kind run (2026-12-25): a digest zot never received, then zot stopped.
HOOK_ERROR = ('admission webhook "ivpol.validate.kyverno.svc-fail-finegrained-workbricks-c1-images" denied the request: '
              "Policy workbricks-c1-images error: failed to evaluate policy: ")
MISSING_REF = "zot:5000/workbricks/sandbox@sha256:" + "0" * 64
MISSING = (400, {"message": HOOK_ERROR + "GET http://zot:5000/v2/workbricks/sandbox/manifests/sha256:" + "0" * 64 +
                 ": MANIFEST_UNKNOWN: manifest unknown; map[description:This error is returned when the manifest"})


def missing_for(ref, scheme="https", code="MANIFEST_UNKNOWN: manifest unknown"):
    """Kyverno's answer when the registry does not serve `ref` (the kind run's shape, for any reference)."""
    host, path = load_runner().manifest_url(ref)
    return 400, {"message": f"{HOOK_ERROR}GET {scheme}://{host}{path}: {code}"}

UNREACHABLE = (400, {"message": 'admission webhook "ivpol.validate.kyverno.svc-fail-finegrained-workbricks-c1-images" '
                                "denied the request: Policy workbricks-c1-images error: failed to evaluate policy: Get "
                                '"https://zot:5000/v2/": dial tcp 172.20.0.2:5000: i/o timeout; Get "http://zot:5000/v2/": '
                                "dial tcp: lookup zot on 10.96.0.10:53: server misbehaving"})
TAG = {"id": "tag", "as": "reconciler", "op": "create", "kind": "Deployment", "containers": ["tag"],
       "expect": "kyverno", "reason": "digest"}


class Runner(unittest.TestCase):
    def setUp(self):
        self.mod = load_runner()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_cases(self, cases, answers, images=None, extra=(), items=None, lookup=None):
        d = Path(self.tmp.name)
        (d / "cases.json").write_text(json.dumps({"policies": POLICIES, "canary": cases[0]["id"], "messages": MESSAGES,
                                                  "reconciler": "system:serviceaccount:flux-system:r", "cases": cases}))
        (d / "images.json").write_text(json.dumps(images or {"unsigned": "r/u@sha256:" + "0" * 64, "tag": "r/u:t",
                                                             "signed": "r/s@sha256:" + "1" * 64}))
        fake = FakeApi(answers, items, lookup)
        self.mod.Api = lambda base: fake
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = self.mod.main(["--cases", str(d / "cases.json"), "--images", str(d / "images.json"), "--namespace",
                                "ns", "--api", "http://x", "--wait-seconds", "0", *extra])
        result = json.loads(out.getvalue().splitlines()[-1].removeprefix("RESULT "))
        return rc, result, fake

    def test_the_canary_counts_its_unserved_references(self):
        # Live, the canary's tag is a reference the registry does not serve: Kyverno's missing-manifest answer is the
        # policy at work, so the cases start at once instead of after --wait-seconds.
        with mock.patch.object(self.mod.time, "sleep", lambda s: None):
            rc, result, fake = self.run_cases([TAG], {"wbimg-tag": missing_for("r/u:t")},
                                              images={"tag": "r/u:t", "unserved": ["tag"]}, extra=("--wait-seconds", "1"))
        self.assertEqual(result["canary_wait_s"], 0)
        self.assertEqual(sum(1 for m, p, a in fake.calls if m == "POST"), 2)  # the canary once, then the case
        self.assertEqual((rc, result["cases"][0]["reason"]), (0, "missing-image"))

    def test_classify(self):
        c = lambda *a, **kw: self.mod.classify(*a, **{"messages": MESSAGES, **kw})
        self.assertEqual(c(*DENY("digest"), POLICIES)[:2], ("kyverno", "digest"))
        self.assertEqual(c(*DENY("signature", "workbricks-c1-images-ephemeral"), POLICIES)[:2], ("kyverno", "signature"))
        # The reason is the policy's whole message, not a token in it: anything else is a refusal with no reason.
        for text in ("workbricks-c1-images[signature]: no", "[signature]", MESSAGES["signature"] + "; and more",
                     MESSAGES["signature"].replace("active or standby", "active"), "no matching signatures"):
            self.assertEqual(c(400, {"message": f"{HOOK}Policy workbricks-c1-images failed: {text}"}, POLICIES)[:2],
                             ("kyverno", None), text)
        self.assertEqual(self.mod.classify(*DENY("digest"), POLICIES)[:2], ("kyverno", None))  # no messages given
        self.assertEqual(c(*MISSING, POLICIES, None, {MISSING_REF})[:2], ("kyverno", "missing-image"))
        self.assertEqual(c(*missing_for("reg.example/wb/x:t", "http", "NAME_UNKNOWN: repository name not known to "
                                        "registry"), POLICIES, None, {"reg.example/wb/x:t"})[:2],
                         ("kyverno", "missing-image"))
        # Without the request's unserved references, a missing manifest is a policy error like any other.
        self.assertEqual(c(*MISSING, POLICIES)[:2], ("policy-error", None))
        # Any other policy error (an unreachable registry, a CEL evaluation error) is never a refusal that passes.
        self.assertEqual(c(*UNREACHABLE, POLICIES)[:2], ("policy-error", None))
        self.assertEqual(c(400, {"message": "Policy workbricks-c1-images error: failed to evaluate: no such key: "
                                            "images"}, POLICIES)[:2], ("policy-error", None))
        self.assertEqual(c(*RBAC, POLICIES, RECONCILER)[0], "rbac")
        # RBAC's reason: the API server's exact forbidden text for this request's verb, resource and namespace.
        self.assertEqual(c(*RBAC, POLICIES, RECONCILER, rbac=("create", "pods", "", "ns"))[:2], ("rbac", "forbidden"))
        for want in (("patch", "pods", "", "ns"), ("create", "pods/ephemeralcontainers", "", "ns"),
                     ("create", "pods", "", "other"), ("create", "deployments", "apps", "ns")):
            self.assertEqual(c(*RBAC, POLICIES, RECONCILER, rbac=want)[:2], ("rbac", None), want)
        eph = (403, {"reason": "Forbidden", "message": f'pods "t" is forbidden: User "{RECONCILER}" cannot patch resource '
                                                       '"pods/ephemeralcontainers" in API group "" in the namespace "ns"'})
        self.assertEqual(c(*eph, POLICIES, RECONCILER, rbac=("patch", "pods/ephemeralcontainers", "", "ns"))[:2],
                         ("rbac", "forbidden"))
        # A 403 is RBAC's answer only when it names the impersonated user; a refused impersonation is not.
        self.assertEqual(c(*RBAC, POLICIES)[0], "other")
        self.assertEqual(c(*RBAC, POLICIES, "system:serviceaccount:flux-system:someone-else")[0], "other")
        self.assertEqual(c(*NO_IMPERSONATION, POLICIES, RECONCILER)[0], "other")
        self.assertEqual(c(403, {"reason": "Forbidden", "message": f'User "{RECONCILER}" cannot impersonate resource '
                                 '"users"'}, POLICIES, RECONCILER)[0], "other")
        self.assertEqual(c(201, {}, POLICIES)[0], "admit")
        self.assertEqual(c(400, {"message": "Policy another failed: x"}, POLICIES)[0], "other")
        self.assertEqual(c(0, {"message": "transport: timed out"}, POLICIES)[0], "other")

    def test_admit_in_and_the_operator_identity(self):
        # In a namespace on its admitIn list the case must be admitted (a refusal fails it); elsewhere refused by its
        # reason. as=cnpg-operator impersonates cnpgOperator, and runs only with --admin (kind); in-cluster it skips.
        case = {"id": "op", "as": "cnpg-operator", "op": "create", "kind": "Pod", "containers": ["signed"],
                "initContainers": ["cnpg"], "initContainerNames": ["bootstrap-controller"], "expect": "kyverno",
                "reason": "digest", "admitIn": ["ns"]}
        images = {"signed": "r/s@sha256:" + "1" * 64, "cnpg": "g/c:1"}
        d = Path(self.tmp.name)

        def go(cases, answers, extra=(), op_user="system:serviceaccount:cnpg-system:o"):
            (d / "cases.json").write_text(json.dumps({"policies": POLICIES, "canary": "tag", "messages": MESSAGES,
                                                      "reconciler": RECONCILER, "cnpgOperator": op_user,
                                                      "cases": [TAG] + cases}))
            (d / "images.json").write_text(json.dumps(dict(images, tag="r/u:t")))
            fake = FakeApi(dict(answers, **{"wbimg-tag": DENY("digest")}))
            self.mod.Api = lambda base: fake
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = self.mod.main(["--cases", str(d / "cases.json"), "--images", str(d / "images.json"),
                                    "--namespace", "ns", "--api", "http://x", "--wait-seconds", "0", "--check-reasons",
                                    *extra])
            return rc, json.loads(out.getvalue().splitlines()[-1].removeprefix("RESULT ")), fake

        rc, result, fake = go([case], {"wbimg-op": (201, {})}, ("--admin",))
        self.assertEqual((rc, result["cases"][1]["status"], result["cases"][1]["expect"]), (0, "pass", "admit"))
        self.assertIn(("POST", "/api/v1/namespaces/ns/pods?dryRun=All&fieldManager=wbimg-test",
                       "system:serviceaccount:cnpg-system:o"), fake.calls)
        rc, result, _ = go([case], {"wbimg-op": DENY("digest")}, ("--admin",))
        self.assertEqual((rc, result["cases"][1]["status"]), (1, "fail"))
        other = dict(case, admitIn=["workbricks-c1-data"])
        rc, result, _ = go([other], {"wbimg-op": DENY("digest")}, ("--admin",))
        self.assertEqual((rc, result["cases"][1]["status"], result["cases"][1]["expect"]), (0, "pass", "kyverno"))
        rc, result, _ = go([other], {"wbimg-op": (201, {})}, ("--admin",))
        self.assertEqual((rc, result["cases"][1]["status"]), (1, "fail"))
        # reasonIn: in its namespace the case's reason is that one, and its plain `reason` fails there.
        sib = dict(other, reasonIn={"ns": "signature"})
        rc, result, _ = go([sib], {"wbimg-op": DENY("signature")}, ("--admin",))
        self.assertEqual((rc, result["cases"][1]["status"]), (0, "pass"))
        rc, result, _ = go([sib], {"wbimg-op": DENY("digest")}, ("--admin",))
        self.assertEqual((rc, result["cases"][1]["status"]), (1, "fail"))
        rc, result, fake = go([case], {"wbimg-op": (201, {})})
        self.assertEqual((rc, result["cases"][1]["status"], result["cases"][1]["why"]),
                         (0, "skip", self.mod.CNPG_ONLY))
        self.assertFalse([c for c in fake.calls if c[2] == "system:serviceaccount:cnpg-system:o"])
        # The containers carry the case's names, and the defaults stay c0.. and i0...
        body = self.mod.manifest(case, {"signed": "s", "cnpg": "c"}, "ns")
        self.assertEqual([(c["name"], c["image"]) for c in body["spec"]["initContainers"]], [("bootstrap-controller", "c")])
        self.assertEqual([c["name"] for c in body["spec"]["containers"]], ["c0"])
        body = self.mod.manifest(dict(case, containers=["signed", "cnpg"], containerNames=["c0", "bootstrap-controller"],
                                      initContainers=["signed"], initContainerNames=None, kind="Job"),
                                 {"signed": "s", "cnpg": "c"}, "ns")
        tpl = body["spec"]["template"]["spec"]
        self.assertEqual([(c["name"], c["image"]) for c in tpl["containers"]], [("c0", "s"), ("bootstrap-controller", "c")])
        self.assertEqual([c["name"] for c in tpl["initContainers"]], ["i0"])

    def test_an_unexpected_admit_fails_the_run(self):
        cases = [{"id": "tag", "as": "reconciler", "op": "create", "kind": "Deployment", "containers": ["tag"],
                  "expect": "kyverno", "reason": "digest"}]
        rc, result, fake = self.run_cases(cases, {"wbimg-tag": (201, {})})
        self.assertEqual((rc, result["ok"], result["cases"][0]["status"]), (1, False, "fail"))
        self.assertTrue(all(a == "system:serviceaccount:flux-system:r" for m, p, a in fake.calls))

    def test_an_inconclusive_answer_fails(self):
        cases = [{"id": "tag", "as": "reconciler", "op": "create", "kind": "Deployment", "containers": ["tag"],
                  "expect": "kyverno", "reason": "digest"}]
        rc, result, _ = self.run_cases(cases, {"wbimg-tag": (500, {"message": "etcd"})})
        self.assertEqual((rc, result["cases"][0]["outcome"]), (1, "other"))

    def test_the_expected_refusals_pass_and_reasons_are_checked(self):
        cases = [{"id": "tag", "as": "reconciler", "op": "create", "kind": "Deployment", "containers": ["tag"],
                  "expect": "kyverno", "reason": "digest"},
                 {"id": "pod", "as": "reconciler", "op": "create", "kind": "Pod", "containers": ["signed"],
                  "expect": "rbac", "reason": "forbidden"}]
        rc, result, _ = self.run_cases(cases, {"wbimg-tag": DENY("digest"), "wbimg-pod": RBAC}, extra=["--check-reasons"])
        self.assertEqual((rc, result["summary"]), (0, {"pass": 2, "fail": 0, "skip": 0}))
        self.assertIs(result["reasons_checked"], True)
        rc, result, _ = self.run_cases(cases, {"wbimg-tag": DENY("signature"), "wbimg-pod": RBAC},
                                       extra=["--check-reasons"])
        self.assertEqual((rc, result["cases"][0]["status"]), (1, "fail"))
        # The right outcome is not enough: RBAC refusing another verb or resource is another reason.
        other = (403, {"reason": "Forbidden", "message": f'pods is forbidden: User "{RECONCILER}" cannot list resource '
                                                         '"pods" in API group "" in the namespace "ns"'})
        rc, result, _ = self.run_cases(cases, {"wbimg-tag": DENY("digest"), "wbimg-pod": other},
                                       extra=["--check-reasons"])
        self.assertEqual((rc, result["cases"][1]["outcome"], result["cases"][1]["status"]), (1, "rbac", "fail"))

    def test_an_unsigned_case_passes_on_the_signature_rule_alone(self):
        unsigned = {"id": "unsigned", "as": "reconciler", "op": "create", "kind": "Deployment",
                    "containers": ["unsigned"], "expect": "kyverno", "reason": "signature"}
        served = {"unsigned": "r/u@sha256:" + "0" * 64}  # the registry serves it: nothing may stand in for its rule
        wrong = {
            "the digest rule": DENY("digest"), "the annotation rule": DENY("annotation"),
            "a token, not the message": (400, {"message": f"{HOOK}Policy workbricks-c1-images failed: "
                                                         "workbricks-c1-images[signature]: no"}),
            "a manifest fetch (not found)": missing_for(served["unsigned"]),
            "an unreachable registry": UNREACHABLE,
            "registry auth": (400, {"message": HOOK_ERROR + "GET https://r/v2/u/manifests/sha256:" + "0" * 64 +
                                    ": UNAUTHORIZED: authentication required"}),
            "a webhook timeout": (500, {"message": TIMEOUT_MSG}),
            "kyverno's verification error": (400, {"message": HOOK_ERROR + "no matching signatures"}),
        }
        for what, answer in wrong.items():
            rc, result, _ = self.run_cases([unsigned], {"wbimg-unsigned": answer}, images=served,
                                           extra=["--check-reasons"])
            self.assertEqual((rc, result["ok"], result["cases"][0]["status"]), (1, False, "fail"), what)
        rc, result, _ = self.run_cases([unsigned], {"wbimg-unsigned": DENY("signature")}, images=served,
                                       extra=["--check-reasons"])
        self.assertEqual((rc, result["ok"], result["cases"][0]["status"], result["cases"][0]["reason"]),
                         (0, True, "pass", "signature"))

    def test_a_reference_in_any_repository_is_checked_against_its_cases_own_reason(self):
        # The runner never infers a reason from a reference's repository: a future served unsigned image outside the
        # units (workbricks/negative-test) is refused by the digest rule first, so a case expecting the signature
        # rule fails on it, and one stating `digest` passes. Declared unserved, it is the same unprovable skip.
        ref = "registry.chifor.me/workbricks/negative-test@sha256:" + "a" * 64
        sig = {"id": "sig", "as": "reconciler", "op": "create", "kind": "Deployment", "containers": ["unsigned"],
               "expect": "kyverno", "reason": "signature"}
        dig = dict(sig, id="dig", reason="digest")
        rc, result, _ = self.run_cases([sig, dig], {"wbimg-sig": DENY("digest"), "wbimg-dig": DENY("digest")},
                                       images={"unsigned": ref}, extra=["--check-reasons"])
        by = {c["id"]: c for c in result["cases"]}
        self.assertEqual((rc, by["sig"]["status"], by["dig"]["status"]), (1, "fail", "pass"))
        rc, result, _ = self.run_cases([sig, dig], {"wbimg-": missing_for(ref, code="NAME_UNKNOWN: repository name "
                                                                          "not known to registry")},
                                       images={"unsigned": ref, "unserved": ["unsigned"]}, extra=["--check-reasons"])
        self.assertEqual((rc, [c["status"] for c in result["cases"]], result["reasons_unproven"]),
                         (0, ["skip", "skip"], ["sig", "dig"]))

    def test_a_rule_this_runner_cannot_reach_is_unproven_never_passed(self):
        # Live, the registry serves no workbricks image: Kyverno fetches before its rules run, so an unserved subject
        # is refused for the missing image. That proves the refusal, not the rule: `skip`, with the answer kept.
        unsigned = {"id": "unsigned", "as": "reconciler", "op": "create", "kind": "Deployment",
                    "containers": ["unsigned"], "expect": "kyverno", "reason": "signature"}
        missing = {"id": "missing", "as": "reconciler", "op": "create", "kind": "Deployment",
                   "containers": ["missing"], "expect": "kyverno", "reason": "missing-image"}
        ref = "r/u@sha256:" + "0" * 64
        images = {"unsigned": ref, "missing": ref, "unserved": ["unsigned", "missing"]}
        rc, result, _ = self.run_cases([unsigned, missing], {"wbimg-unsigned": missing_for(ref),
                                                             "wbimg-missing": missing_for(ref)},
                                       images=images, extra=["--check-reasons"])
        by = {c["id"]: c for c in result["cases"]}
        self.assertEqual((by["unsigned"]["status"], by["unsigned"]["outcome"], by["unsigned"]["reason"]),
                         ("skip", "kyverno", "missing-image"))
        self.assertIn("signature unprovable", by["unsigned"]["why"])
        self.assertEqual(by["missing"]["status"], "pass")  # its expected reason IS the missing image
        self.assertEqual((rc, result["ok"], result["reasons_checked"], result["reasons_unproven"]),
                         (0, True, True, ["unsigned"]))
        # A declared-unserved reference refused by a rule was fetched: the declaration is stale, so it fails.
        rc, result, _ = self.run_cases([unsigned], {"wbimg-unsigned": DENY("signature")}, images=images,
                                       extra=["--check-reasons"])
        self.assertEqual((rc, result["cases"][0]["status"]), (1, "fail"))
        self.assertIn("declared unserved", result["cases"][0]["message"])
        # Any other failed fetch of that unserved reference still fails it.
        rc, result, _ = self.run_cases([unsigned], {"wbimg-unsigned": UNREACHABLE}, images=images,
                                       extra=["--check-reasons"])
        self.assertEqual((rc, result["cases"][0]["status"]), (1, "fail"))

    def test_admin_cases_and_missing_signed_images(self):
        cases = [{"id": "tag", "as": "reconciler", "op": "create", "kind": "Deployment", "containers": ["tag"],
                  "expect": "kyverno", "reason": "digest"},
                 {"id": "adm", "as": "admin", "op": "create", "kind": "Pod", "containers": ["unsigned"],
                  "expect": "kyverno", "reason": "signature"},
                 {"id": "ok", "as": "reconciler", "op": "create", "kind": "Deployment", "containers": ["signed"],
                  "expect": "admit"},
                 {"id": "init", "as": "reconciler", "op": "create", "kind": "Deployment", "containers": ["signed"],
                  "initContainers": ["unsigned"], "expect": "kyverno", "reason": "signature"}]
        images = {"unsigned": "r/u@sha256:" + "0" * 64, "tag": "r/u:t", "signed": ""}
        rc, result, fake = self.run_cases(cases, {"wbimg-tag": DENY("digest"), "wbimg-init": DENY("signature")},
                                          images=images, extra=["--check-reasons"])
        by = {c["id"]: c for c in result["cases"]}
        self.assertEqual(by["adm"]["status"], "skip")
        self.assertEqual(by["ok"]["status"], "skip")
        # The signed helper became the unsigned image: no longer isolated. Its ordinary container alone draws the
        # same signature refusal, so the init container's check is not shown: unproven (a skip), never a pass.
        self.assertEqual((by["init"]["status"], by["init"]["isolated"], by["init"]["reason"]), ("skip", False, "signature"))
        self.assertIn("signature unprovable", by["init"]["why"])
        self.assertIn("signed helper", by["init"]["why"])
        self.assertEqual((rc, result["ok"], result["reasons_unproven"]), (0, True, ["init"]))
        # Without --check-reasons too: the stand-in's own refusal proves nothing about the subject.
        rc, result, _ = self.run_cases(cases, {"wbimg-tag": DENY("digest"), "wbimg-init": DENY("signature")},
                                       images=images)
        self.assertEqual((rc, result["cases"][3]["status"], result["reasons_unproven"]), (0, "skip", ["init"]))
        # Nor does a rule the runner cannot name.
        unknown = (400, {"message": f"{HOOK}Policy workbricks-c1-images failed: another message"})
        rc, result, _ = self.run_cases(cases, {"wbimg-tag": DENY("digest"), "wbimg-init": unknown}, images=images)
        self.assertEqual((rc, result["cases"][3]["status"], result["cases"][3]["outcome"]), (0, "skip", "kyverno"))
        # Nor the stand-in's own missing manifest, when the runner declares it unserved.
        unserved = dict(images, unserved=["unsigned"])
        rc, result, _ = self.run_cases(cases, {"wbimg-tag": DENY("digest"), "wbimg-init": missing_for(images["unsigned"])},
                                       images=unserved)
        self.assertEqual((rc, result["cases"][3]["status"], result["cases"][3]["reason"]), (0, "skip", "missing-image"))
        # Another rule's refusal still fails it.
        rc, result, _ = self.run_cases(cases, {"wbimg-tag": DENY("digest"), "wbimg-init": DENY("digest")},
                                       images=images, extra=["--check-reasons"])
        self.assertEqual((rc, {c["id"]: c for c in result["cases"]}["init"]["status"]), (1, "fail"))
        # A reason the stand-in cannot draw (a foreign init container's digest rule) is still the subject's: a pass.
        foreign = {"id": "init", "as": "reconciler", "op": "create", "kind": "CronJob", "containers": ["signed"],
                   "initContainers": ["foreign"], "expect": "kyverno", "reason": "digest"}
        rc, result, _ = self.run_cases([cases[0], foreign], {"wbimg-tag": DENY("digest"), "wbimg-init": DENY("digest")},
                                       images=dict(images, foreign="f/b@sha256:" + "0" * 64), extra=["--check-reasons"])
        self.assertEqual((rc, result["cases"][1]["status"], result["cases"][1]["isolated"]), (0, "pass", False))
        # With a signed helper the case is isolated and passes on its own reason.
        rc, result, _ = self.run_cases(cases, {"wbimg-tag": DENY("digest"), "wbimg-init": DENY("signature"),
                                               "wbimg-ok": (201, {})},
                                       images=dict(images, signed="r/s@sha256:" + "1" * 64), extra=["--check-reasons"])
        self.assertEqual((rc, result["cases"][3]["status"], result["cases"][3]["isolated"]), (0, "pass", True))

    def test_set_image_without_a_target_is_skipped_not_passed(self):
        cases = [{"id": "tag", "as": "reconciler", "op": "create", "kind": "Deployment", "containers": ["tag"],
                  "expect": "kyverno", "reason": "digest"},
                 {"id": "set", "as": "reconciler", "op": "set-image", "kind": "Deployment", "image": "unsigned",
                  "expect": "kyverno", "reason": "signature"}]
        rc, result, _ = self.run_cases(cases, {"wbimg-tag": DENY("digest")})
        self.assertEqual(result["cases"][1]["status"], "skip")
        rc, result, fake = self.run_cases(cases, {"wbimg-tag": DENY("digest"), "/deployments/web": DENY("signature")},
                                          items={"deployments": ["web"]})
        self.assertEqual((rc, result["cases"][1]["status"]), (0, "pass"))
        self.assertIn(("PATCH", "/apis/apps/v1/namespaces/ns/deployments/web?dryRun=All&fieldManager=wbimg-test",
                       "system:serviceaccount:flux-system:r"), fake.calls)

    def test_a_missing_image_passes_only_for_an_unserved_role(self):
        foreign = {"id": "foreign", "as": "reconciler", "op": "create", "kind": "Deployment", "containers": ["foreign"],
                   "expect": "kyverno", "reason": "digest"}
        unsigned = {"id": "unsigned", "as": "reconciler", "op": "create", "kind": "Deployment",
                    "containers": ["unsigned"], "expect": "kyverno", "reason": "signature"}
        images = {"unsigned": "r/u@sha256:" + "0" * 64, "tag": "r/u:t", "foreign": "f/b@sha256:" + "0" * 64,
                  "unserved": ["unsigned", "tag"]}
        rc, result, _ = self.run_cases([TAG, foreign, unsigned], {
            "wbimg-tag": missing_for("r/u:t"), "wbimg-foreign": missing_for("f/b@sha256:" + "0" * 64),
            "wbimg-unsigned": missing_for("r/u@sha256:" + "0" * 64)}, images=images)
        by = {c["id"]: c for c in result["cases"]}
        self.assertEqual((by["tag"]["status"], by["unsigned"]["status"]), ("pass", "pass"))
        self.assertEqual((by["foreign"]["status"], by["foreign"]["outcome"]), ("fail", "policy-error"))
        self.assertEqual(rc, 1)
        # A helper role replaced by an unserved image is still an unserved reference.
        init = {"id": "init", "as": "reconciler", "op": "create", "kind": "Deployment", "containers": ["signed"],
                "initContainers": ["foreign"], "expect": "kyverno", "reason": "digest"}
        rc, result, _ = self.run_cases([TAG, init], {"wbimg-tag": missing_for("r/u:t"),
                                                     "wbimg-init": missing_for("f/b@sha256:" + "0" * 64)},
                                       images=dict(images, signed="", unserved=["tag", "foreign"]))
        self.assertEqual((rc, result["cases"][1]["status"], result["cases"][1]["isolated"]), (0, "pass", False))

    def test_a_missing_image_is_only_the_manifest_lookup_of_that_reference(self):
        c, ref = self.mod.classify, "registry.chifor.me/workbricks/sandbox@sha256:" + "e" * 64
        manifest = "https://registry.chifor.me/v2/workbricks/sandbox/manifests/sha256:" + "e" * 64
        for msg in (f"GET {manifest}: MANIFEST_UNKNOWN: manifest unknown",
                    f"GET {manifest}: NAME_UNKNOWN: repository name not known to registry"):
            self.assertEqual(c(400, {"message": HOOK_ERROR + msg}, POLICIES, None, {ref})[:2], ("kyverno", "missing-image"))
        for msg in (
                # a generic endpoint or a proxy in front of the registry answering 404
                "GET https://registry.chifor.me/v2/: unexpected status code 404 Not Found: 404 page not found",
                "GET https://registry.chifor.me/v2/: 404 Not Found <html><center>nginx</center></html>",
                f"GET {manifest}: unexpected status code 404 Not Found",
                # the right code, but not that reference's manifest lookup
                "GET https://registry.chifor.me/v2/workbricks/sandbox/manifests/sha256:" + "f" * 64 +
                ": MANIFEST_UNKNOWN: manifest unknown",
                "GET https://registry.chifor.me/v2/workbricks/sandbox/tags/list: NAME_UNKNOWN: repository name not known",
                "GET https://mirror.example/v2/workbricks/sandbox/manifests/sha256:" + "e" * 64 + ": MANIFEST_UNKNOWN: x",
                "MANIFEST_UNKNOWN NAME_UNKNOWN 404 Not Found"):
            self.assertEqual(c(400, {"message": HOOK_ERROR + msg}, POLICIES, None, {ref})[:2], ("policy-error", None), msg)
        # Through the runner: a 404 from anything but the manifest lookup fails a case whose role is unserved.
        rc, result, _ = self.run_cases([TAG], {"wbimg-tag": (400, {"message": HOOK_ERROR + "GET https://r/v2/: "
                                                                   "unexpected status code 404 Not Found"})},
                                       images={"tag": "r/u:t", "unserved": ["tag"]})
        self.assertEqual((rc, result["cases"][0]["status"], result["cases"][0]["outcome"]), (1, "fail", "policy-error"))

    def test_the_whole_denial_message_is_kept(self):
        # Kyverno's own log and the events do not keep it: RESULT is the only record of why a case was refused.
        long_error = HOOK_ERROR + "GET https://r/v2/x/manifests/sha256:" + "0" * 64 + ": UNAUTHORIZED: " + "d" * 3000
        rc, result, _ = self.run_cases([TAG], {"wbimg-tag": (400, {"message": long_error})}, extra=["--check-reasons"])
        self.assertEqual((rc, result["cases"][0]["outcome"], result["cases"][0]["message"]), (1, "policy-error", long_error))
        rc, result, _ = self.run_cases([TAG], {"wbimg-tag": DENY("digest")}, extra=["--check-reasons"])
        self.assertEqual(result["cases"][0]["message"], DENY("digest")[1]["message"])

    def test_result_names_the_files_the_job_mounted(self):
        rc, result, _ = self.run_cases([TAG], {"wbimg-tag": DENY("digest")})
        d = Path(self.tmp.name)
        self.assertEqual(result["inputs"], {"admission_cases.py": None, "image-policy.yaml": None,
                                            "live-images.json": None,
                                            "cases.json": hashlib.sha256((d / "cases.json").read_bytes()).hexdigest()})
        # As the Jobs run it: every generator file sits next to cases.json under its own name (the ConfigMap's mount).
        kz = yaml.safe_load((TREE / "kustomization.yaml").read_text(encoding="utf-8"))
        files = kz["configMapGenerator"][0]["files"]
        self.assertEqual(list(self.mod.INPUT_FILES), [Path(f).name for f in files])
        mount = d / "mount"
        mount.mkdir()
        for f in files:
            (mount / Path(f).name).write_bytes((TREE / f).read_bytes())
        self.assertEqual(self.mod.input_hashes(str(mount)),
                         {Path(f).name: hashlib.sha256((TREE / f).read_bytes()).hexdigest() for f in files})

    def test_a_policy_error_fails_every_case(self):
        rc, result, _ = self.run_cases([TAG], {"wbimg-tag": UNREACHABLE},
                                       images={"tag": "r/u:t", "unserved": ["tag"]})
        self.assertEqual((rc, result["cases"][0]["status"], result["cases"][0]["outcome"]), (1, "fail", "policy-error"))

    def test_a_refused_impersonation_is_not_an_rbac_pass(self):
        pod = {"id": "pod", "as": "reconciler", "op": "create", "kind": "Pod", "containers": ["signed"],
               "expect": "rbac", "reason": "forbidden"}
        other_user = (403, {"reason": "Forbidden", "message": 'pods is forbidden: User "system:serviceaccount:'
                            'workbricks-release:workbricks-c1-images-test" cannot create resource "pods"'})
        for answer in (NO_IMPERSONATION, other_user):
            rc, result, _ = self.run_cases([TAG, pod], {"wbimg-tag": DENY("digest"), "wbimg-pod": answer})
            self.assertEqual((rc, result["cases"][1]["status"], result["cases"][1]["outcome"]), (1, "fail", "other"))

    def test_a_failed_target_lookup_fails_instead_of_skipping(self):
        cases = [TAG, {"id": "set", "as": "reconciler", "op": "set-image", "kind": "Deployment", "image": "unsigned",
                       "expect": "kyverno", "reason": "signature"},
                 {"id": "eph", "as": "reconciler", "op": "ephemeral", "kind": "Pod", "image": "unsigned",
                  "expect": "rbac", "reason": "forbidden"}]
        for lookup in ((403, {"reason": "Forbidden", "message": f'User "{RECONCILER}" cannot list resource "x"'}),
                       (0, {"message": "transport: timed out"})):
            rc, result, _ = self.run_cases(cases, {"wbimg-tag": DENY("digest")}, lookup=lookup)
            by = {c["id"]: c for c in result["cases"]}
            for cid in ("set", "eph"):
                self.assertEqual((by[cid]["status"], by[cid]["outcome"]), ("fail", "other"), (cid, lookup))
                self.assertIn("listing", by[cid]["message"])
            self.assertEqual(rc, 1)

    def test_images_file_is_validated(self):
        d = Path(self.tmp.name)
        for bad in ({"unserved": ["nope"]}, {"unsigned": "r/u@x", "unserved": "unsigned"}, {"unsigned": 3}, []):
            (d / "bad.json").write_text(json.dumps(bad))
            with self.assertRaises(self.mod.InputError, msg=repr(bad)):
                self.mod.load_images(str(d / "bad.json"))


def run(cid, status="pass", isolated=True, why=None):
    c = {"id": cid, "status": status}
    if status == "skip":
        c["why"] = why
    else:
        c["isolated"] = isolated
    return c


class KindGate(unittest.TestCase):
    """The kind harness's verdict: every required case ran and passed, not just zero failures."""

    def setUp(self):
        self.mod = load_runner()
        self.doc = self.mod.load_cases(str(TREE / "cases.json"))
        self.admin = {c["id"] for c in self.doc["cases"] if c["as"] == "admin"}
        self.kind_only = {c["id"]: self.mod.KIND_ONLY[c["as"]] for c in self.doc["cases"] if c["as"] != "reconciler"}
        self.expected = [f"job-workbricks-c1-images-test-{j}" for j in ("c1", "data", "sandbox")] + \
                        [f"host-{ns}" for ns in CELL]

    def good(self):
        runs = {}
        for name in self.expected:
            host = name.startswith("host-")
            cases = [run(c["id"]) if host or c["id"] not in self.kind_only
                     else run(c["id"], "skip", why=self.kind_only[c["id"]]) for c in self.doc["cases"]]
            runs[name] = {"ok": True, "reasons_checked": True, "cases": cases}
        return runs

    def test_complete_runs_pass(self):
        self.assertEqual(self.mod.kind_gate(self.good(), self.doc, self.expected), [])

    def test_a_skip_in_a_host_run_fails(self):
        runs = self.good()
        runs["host-workbricks-c1"]["cases"][0] = run(self.doc["cases"][0]["id"], "skip", why="no signed image")
        self.assertTrue(self.mod.kind_gate(runs, self.doc, self.expected))
        # Not even an admin case with the in-cluster reason: the host runs are the ones that run them.
        runs = self.good()
        i = [c["id"] for c in self.doc["cases"]].index(sorted(self.admin)[0])
        runs["host-workbricks-c1"]["cases"][i] = run(sorted(self.admin)[0], "skip", why=self.mod.ADMIN_ONLY)
        self.assertTrue(self.mod.kind_gate(runs, self.doc, self.expected))

    def test_a_job_may_skip_only_the_admin_cases(self):
        runs = self.good()
        rec = next(c for c in self.doc["cases"] if c["op"] == "set-image" and c["as"] == "reconciler")
        i = [c["id"] for c in self.doc["cases"]].index(rec["id"])
        runs["job-workbricks-c1-images-test-data"]["cases"][i] = run(rec["id"], "skip", why="no Deployment")
        self.assertTrue(self.mod.kind_gate(runs, self.doc, self.expected))
        runs = self.good()
        i = [c["id"] for c in self.doc["cases"]].index(sorted(self.admin)[0])
        runs["job-workbricks-c1-images-test-c1"]["cases"][i]["why"] = "something else"
        self.assertTrue(self.mod.kind_gate(runs, self.doc, self.expected))

    def test_a_job_skips_the_operator_cases_for_their_own_reason(self):
        ids = [c["id"] for c in self.doc["cases"]]
        op = next(c["id"] for c in self.doc["cases"] if c["as"] == "cnpg-operator")
        self.assertEqual(self.kind_only[op], self.mod.CNPG_ONLY)
        for name, why in (("job-workbricks-c1-images-test-data", self.mod.ADMIN_ONLY),
                          ("host-workbricks-c1-data", self.mod.CNPG_ONLY)):
            runs = self.good()
            runs[name]["cases"][ids.index(op)] = run(op, "skip", why=why)
            self.assertTrue(self.mod.kind_gate(runs, self.doc, self.expected), name)

    def test_a_non_isolated_case_fails(self):
        runs = self.good()
        runs["host-workbricks-c1-data"]["cases"][4]["isolated"] = False
        self.assertTrue(self.mod.kind_gate(runs, self.doc, self.expected))

    def test_a_missing_run_or_case_or_unchecked_reasons_fails(self):
        runs = self.good()
        del runs["host-workbricks-c1-sandbox"]
        self.assertTrue(self.mod.kind_gate(runs, self.doc, self.expected))
        runs = self.good()
        runs["job-workbricks-c1-images-test-sandbox"]["cases"].pop()
        self.assertTrue(self.mod.kind_gate(runs, self.doc, self.expected))
        for name in ("host-workbricks-c1", "job-workbricks-c1-images-test-data"):
            runs = self.good()
            runs[name]["reasons_checked"] = False
            self.assertTrue(self.mod.kind_gate(runs, self.doc, self.expected), name)



def status(code, message, reason="BadRequest"):
    return code, {"kind": "Status", "apiVersion": "v1", "status": "Failure", "code": code, "reason": reason,
                  "message": message}


# The label patch's answer on the kind run with zot stopped (2026-12-25, round 2): the webhook's 15 s timeout.
TIMEOUT_MSG = ('Internal error occurred: failed calling webhook "ivpol.validate.kyverno.svc-fail-finegrained-'
               'workbricks-c1-images": failed to call webhook: Post "https://kyverno-svc.kyverno.svc:443/ivpol/'
               'validate/workbricks-c1-images?timeout=15s": context deadline exceeded')


class FailClosed(unittest.TestCase):
    """The kind run's registry-down probes pass only on the API server's answer from the pods policy itself."""

    def setUp(self):
        self.f = load_runner().fail_closed

    def test_the_policy_error_naming_the_registry_or_its_webhook_timeout(self):
        self.assertEqual(self.f(*status(400, UNREACHABLE[1]["message"]), "workbricks-c1-images", "zot"), "policy-error")
        self.assertEqual(self.f(*status(500, TIMEOUT_MSG, "InternalError"), "workbricks-c1-images", "zot"),
                         "webhook-timeout")

    def test_inconclusive_or_unrelated_answers_fail(self):
        f, pol = self.f, "workbricks-c1-images"
        unreachable = UNREACHABLE[1]["message"]
        for code, body in (
                (0, {"message": "transport: <urlopen error [Errno 111] Connection refused>"}),  # proxy gone
                (502, {"message": "Error trying to reach service: dial tcp 127.0.0.1:6443: connect: refused"}),
                (400, {"message": unreachable}),  # not a Status: no API server said it
                (400, {"kind": "Status", "code": 500, "message": unreachable}),  # a body no API server sent
                status(404, 'pods "wbimg-target" not found', "NotFound"),  # a missing update target
                status(403, 'pods "wbimg-target" is forbidden: User "x" cannot patch resource "pods"', "Forbidden"),
                # another admission guard, another policy, the ephemeral policy's own webhook
                status(400, 'admission webhook "validate.kyverno.svc-fail" denied the request: Policy cell-guard '
                       "error: zot down"),
                status(422, 'pods "wbimg-target" is forbidden: ValidatingAdmissionPolicy \'workbricks-cell\' denied '
                       "request: zot"),
                status(400, unreachable.replace("svc-fail-finegrained-workbricks-c1-images",
                                                "svc-fail-finegrained-workbricks-c1-images-ephemeral")),
                status(400, unreachable.replace("Policy workbricks-c1-images error",
                                                "Policy workbricks-c1-images-ephemeral error")),
                status(400, HOOK_ERROR + "failed to evaluate: no such key: images"),  # a CEL error, no registry
                status(400, MISSING[1]["message"]),  # the registry answered: it is not down
                status(500, TIMEOUT_MSG.replace("-workbricks-c1-images\":", "-cell-guard\":"), "InternalError"),
                status(500, TIMEOUT_MSG.replace("context deadline exceeded", "connection refused"), "InternalError"),
                (200, {"kind": "Pod", "metadata": {"name": "wbimg-target"}}),
                (201, {})):
            self.assertIsNone(f(code, body, pol, "zot"), (code, body))

    def test_the_kind_run_requires_it_for_both_probes(self):
        kind = KIND_TEST.read_text(encoding="utf-8")
        down = kind[kind.index('docker stop "$ZOT"'):kind.index("ac.kind_gate(")]
        self.assertIn('api.call("GET", "/api/v1/namespaces/workbricks-c1/pods/wbimg-target")', down)
        self.assertIn('assert code == 200 and body.get("metadata", {}).get("name") == "wbimg-target"', down)
        self.assertIn("create, label = ac.fail_closed(ccode, cbody, pol, zot), ac.fail_closed(lcode, lbody, pol, zot)",
                      down)
        self.assertIn('assert create in ("policy-error", "webhook-timeout") and label in ("policy-error", '
                      '"webhook-timeout"), rec', down)
        self.assertNotIn("classify(", down)


class KindHarness(unittest.TestCase):
    """What the kind script pins beyond the cases: its network, the webhooks' scope, Flux's labels on the Jobs."""

    def setUp(self):
        self.kind = KIND_TEST.read_text(encoding="utf-8")

    def test_the_network_is_a_pinned_10_251_subnet(self):
        # Never docker's default pool: a used-up runner gets 192.168.x.0/20, which overlaps the LAN.
        self.assertIn('  s="10.251.$((160 + RANDOM % 64)).0/24"\n', self.kind)
        self.assertEqual(re.findall(r"docker network create[^)]*", self.kind),
                         ['docker network create --subnet "$s" "$NET" 2>&1'])

    def test_every_fine_grained_webhook_selects_the_cell_only(self):
        self.assertIn('for h in mine + eph:\n    assert (h.get("namespaceSelector") or {}).get("matchLabels") == '
                      '{"workbricks/cell": "c1"}, ', self.kind)

    def test_a_third_key_signs_the_wrong_key_image_and_is_never_an_attestor(self):
        # The wrong-key-digest case's subject: a unit image signed, in the signer's format and path, by a third transit
        # key. Its signature verifies under that key and under neither pinned one, so the refusal is for the key alone,
        # never for a missing or broken signature; and that key's public half is never one of the policies' attestors.
        for want in ("for key in throwaway-active throwaway-standby throwaway-unpinned; do\n",
                     'cos public-key --key hashivault://throwaway-unpinned >"$WORK/unpinned.pem"\n',
                     '"127.0.0.1:$ZPORT/workbricks/sandbox:wrong-key"',
                     'WRONGKEY="$(push workbricks/sandbox wrong-key)"\n',
                     'sign throwaway-unpinned "$WRONGKEY"\n',
                     'verify throwaway-unpinned "$WRONGKEY" || { cat "$WORK/verify.log" >&2; fail ',
                     'if verify throwaway-active "$WRONGKEY" || verify throwaway-standby "$WRONGKEY"; then fail ',
                     '"wrong-key": "$WRONGKEY"',
                     '    assert open(f"{work}/unpinned.pem").read() not in [a["cosign"]["key"]["data"] for a in '
                     'spec["attestors"]], "the third key is an attestor"\n'):
            self.assertIn(want, self.kind)
        self.assertEqual(re.findall(r'^sign throwaway-unpinned "\$(\w+)"$', self.kind, re.M), ["WRONGKEY"])
        # The public keys are read before the policy is written, and the third key's is checked after the substitution.
        self.assertLess(self.kind.index('"$WORK/unpinned.pem"'), self.kind.index('a["cosign"]["key"]["data"] = open('))
        self.assertLess(self.kind.index('a["cosign"]["key"]["data"] = open('),
                        self.kind.index('assert open(f"{work}/unpinned.pem").read() not in'))

    def test_the_cnpg_exception_runs_through_the_real_controllers(self):
        # The operator's ruling: the real job, replicaset and deployment controllers, not only hand-made patches.
        for want in ('k -n cnpg-system create serviceaccount cnpg-operator-cloudnative-pg',
                     'k -n "$ns" create rolebinding wbimg-cnpg-operator --clusterrole=wbimg-cnpg-operator',
                     'config_path = "/etc/containerd/certs.d"',
                     'RUNNABLE="$(push workbricks/sandbox runnable "$BUSYBOX_IMAGE")"',
                     'sign throwaway-active "$RUNNABLE"',
                     'command=["/manager", "bootstrap", "/controller/manager"]',
                     'if ac.condition(j, "Complete"):',
                     'rev = d["metadata"].get("annotations", {}).get("deployment.kubernetes.io/revision")',
                     'assert "batch.kubernetes.io/job-tracking" not in jpod["metadata"].get("finalizers", [])',
                     'write("bootstrap-controller image change as the job-controller", "PATCH", jp,',
                     'write("label patch on the Job\'s pod as admin", "PATCH", jp, label, None, merge, "kyverno/digest")',
                     'write("finalizer patch on the Deployment\'s pod as admin", "PATCH", dp,',
                     'cnpg = json.load(open(f"{art}/cnpg-controllers.json"))',
                     'CNPG_AMD64=ghcr.io/cloudnative-pg/cloudnative-pg@sha256:b0f9805bd5f98592e7320b5ea624dd10a7a6ef8e477df5650655c94f0b242497',
                     '"$KIND" load docker-image "$CNPG_TAG" --name "$CL" >/dev/null',
                     'volumeMounts=mount, imagePullPolicy="Never",',
                     'need = {"pods", "deployments", "statefulsets", "daemonsets", "jobs", "cronjobs"}'):
            self.assertIn(want, self.kind)
        # Before the registry is stopped: the real pods pull the runnable image from it.
        self.assertLess(self.kind.index('"$ART/cnpg-controllers.json" <<\'PYX\''), self.kind.index('docker stop "$ZOT"'))

    def test_the_replicaset_guard_runs_through_the_real_controllers(self):
        # Staged first (ADR 0051, decision 3): the guard, applied from the policies' unit as it is, refuses a standalone
        # ReplicaSet carrying bootstrap-controller (its whole message, real writes, also scaled to 0) and an admin's
        # patch of the deployment-controller's one, admits the real deployment-controller's CREATE and scale-down, and
        # leaves an ordinary ReplicaSet alone. Nothing in it needs an image exception: every image there is signed.
        for want in ('k apply -f "$WORK/replicaset-guard.json" >/dev/null',
                     '("ValidatingAdmissionPolicy", "workbricks-c1-data-replicasets"),',
                     '("ValidatingAdmissionPolicyBinding", "workbricks-c1-data-replicasets")], "the policies\' unit holds the '
                     'guard, nothing else"',
                     '(vap,) = [d for d in yaml.safe_load_all(open(f"{sys.argv[1]}/policy/replicaset-guard.yaml"))',
                     'refusal = f"ValidatingAdmissionPolicy \'{vap[\'metadata\'][\'name\']}\' with binding '
                     '\'{vap[\'metadata\'][\'name\']}\' denied request: {guard_msg}"',
                     'outcome = "admit" if 200 <= code < 300 else ("guard" if code >= 400 and refusal in msg else "other")',
                     'rs_write("standalone ReplicaSet carrying bootstrap-controller as admin", "POST", rs_path, carrying(1),',
                     'rs_write("standalone ReplicaSet carrying bootstrap-controller, scaled to 0, as admin", "POST", rs_path,',
                     'rs_write("label patch on the Deployment\'s ReplicaSet as admin", "PATCH",',
                     'rs_write("ordinary ReplicaSet as admin", "POST", rs_path, ordinary, None, "application/json", "admit")',
                     'rs_write("label patch on the ordinary ReplicaSet as admin", "PATCH",',
                     'rs_write("init container added to the ordinary ReplicaSet as admin", "PATCH", ordinary_path, add_init,',
                     'rs_write("init container added to the ordinary ReplicaSet as the garbage collector", "PATCH", '
                     'ordinary_path, add_init,',
                     'put("init container added to the ordinary ReplicaSet as the replicaset-controller", ordinary_path,',
                     'put("label update on the Deployment\'s ReplicaSet as the replicaset-controller", dpath_rs, relabel,',
                     'assert "initContainers" not in get(ordinary_path)["spec"]["template"]["spec"]',
                     'rs_write("label patch on the Deployment\'s ReplicaSet as the garbage collector", "PATCH",',
                     'atexit.register(save)',
                     '"$ART/replicaset-guard-status.json"',
                     'and old["spec"].get("replicas") == 0',
                     'guard = json.load(open(f"{art}/replicaset-guard.json"))'):
            self.assertIn(want, self.kind)
        # Applied with the policies, long before its cases; no write in them is a dry run.
        self.assertLess(self.kind.index('k apply -f "$WORK/replicaset-guard.json"'), self.kind.index('# ---- run 1:'))
        section = self.kind[self.kind.index("def rs_write("):self.kind.index("# ---- the bootstrap-controller exception through the REAL controllers")]
        self.assertIn('api.call(method, f"{path}?fieldManager=wbimg-test", body, user, ctype)', section)
        self.assertNotIn("dryRun", section)
        # Before the registry is stopped (the deployment-controller's pods are admitted on signed images).
        self.assertLess(self.kind.index('"$ART/replicaset-guard.json" <<\'PYX\''), self.kind.index('docker stop "$ZOT"'))

    def test_the_replicaset_guard_holds_against_the_operator_and_through_a_rollout(self):
        # The operator's ruling (A): the guard, applied from the policies' unit as it is, refuses a standalone ReplicaSet
        # carrying bootstrap-controller (its whole message, real writes), admits the deployment-controller's through a
        # rollout, and leaves an ordinary ReplicaSet alone: its scale-down as the deployment-controller is admitted.
        for want in ('k apply -f "$WORK/replicaset-guard.json" >/dev/null',
                     '("ValidatingAdmissionPolicy", "workbricks-c1-data-replicasets"),',
                     '("ValidatingAdmissionPolicyBinding", "workbricks-c1-data-replicasets")], "the policies\' unit holds the '
                     'guard, nothing else"',
                     '(vap,) = [d for d in yaml.safe_load_all(open(f"{sys.argv[1]}/policy/replicaset-guard.yaml"))',
                     'refusal = f"ValidatingAdmissionPolicy \'{vap[\'metadata\'][\'name\']}\' with binding '
                     '\'{vap[\'metadata\'][\'name\']}\' denied request: {guard_msg}"',
                     'outcome = "admit" if 200 <= code < 300 else ("guard" if code >= 400 and refusal in msg else "other")',
                     'rs_write("standalone ReplicaSet carrying bootstrap-controller as admin", "POST", rs_path, carrying, None,',
                     'rs_write("standalone ReplicaSet carrying bootstrap-controller as the operator", "POST", rs_path, carrying, '
                     'OPERATOR,',
                     'rs_write("label patch on the Deployment\'s ReplicaSet as admin", "PATCH",',
                     '{"spec": {"template": {"metadata": {"annotations": {"wbimg/rollout": "2"}}}}}, OPERATOR, merge)',
                     'and old["spec"].get("replicas") == 0 and old.get("status", {}).get("replicas", 0) == 0)',
                     'rs_write("ordinary ReplicaSet whose pods the policy refuses, as admin", "POST", rs_path, ordinary, None,',
                     'write("the ordinary ReplicaSet\'s pod as the replicaset-controller", "POST", pods_path,',
                     'put("scale-down of the ordinary ReplicaSet as the deployment-controller", f"{rs_path}/wbimg-cnpg-ordinary",',
                     'lambda b: b["spec"].update(replicas=0), SA + "deployment-controller", "admit"),',
                     '--resource=pods,jobs.batch,deployments.apps,replicasets.apps',
                     'assert rec["ok"], [k for k, v in rec["checks"].items() if v.get("pass") is False]'):
            self.assertIn(want, self.kind)
        # Applied with the policies, long before the real controllers' section; no write in it is a dry run.
        self.assertLess(self.kind.index('k apply -f "$WORK/replicaset-guard.json"'), self.kind.index('# ---- run 2:'))
        section = self.kind[self.kind.rindex("def rs_write("):self.kind.rindex("# An ordinary ReplicaSet")]
        self.assertIn('api.call(method, f"{path}?fieldManager=wbimg-test", body, user, ctype)', section)
        self.assertNotIn("dryRun", section)

    def test_a_controller_race_is_retried_and_each_failed_check_prints_its_answer(self):
        # Both real-write sections UPDATE a ReplicaSet that its controller writes meanwhile. Each section's put(), run
        # here on stubs: every try reads the object again and writes what it just read, changed; only a 409 is tried
        # again, after a pause, at most five times; any other answer ends it. The heredoc that holds it imports time.
        # Each failed check prints its HTTP code and the API server's message before the section's assert.
        start = self.kind.rindex("def rs_write(")
        sections = {"guard": self.kind[self.kind.index("def rs_write("):self.kind.index(
                        "# ---- the bootstrap-controller exception through the REAL controllers")],
                    "cnpg": self.kind[start:self.kind.index("\nPYX\n", start)]}
        shown = "\n        print(f\"FAILED CHECK {k}: HTTP {v.get('code', '-')}, {v.get('outcome')}, wanted {v.get('want')}: "
        for name, section in sections.items():
            at = section.index("def put(")
            source = section[at:section.index("\n\n", at)]
            begin = self.kind.index(section)
            header = self.kind[self.kind.rindex("<<'PYX'", 0, begin):begin]
            self.assertRegex(header[:header.index("\n\n")], r"\nimport [a-z, ]*\btime\b", name)
            for codes, writes, result in (([200], 1, True), ([403], 1, False), ([409, 200], 2, True),
                                          ([409, 409, 403], 3, False), ([409] * 9, 5, False)):
                with self.subTest(section=name, codes=codes):
                    reads, sent, sleeps, answers, ns = [], [], [], list(codes), {}

                    def get(path):
                        reads.append({"metadata": {"resourceVersion": str(len(reads) + 1)}, "spec": {"replicas": 1}})
                        return reads[-1]

                    def rs_write(n, method, path, body, user, ctype, want):
                        sent.append((method, path, body))
                        ns["rec"]["checks"][n] = {"code": answers.pop(0)}
                        return ns["rec"]["checks"][n]["code"] == 200

                    ns.update(get=get, rs_write=rs_write, rec={"checks": {}}, time=types.SimpleNamespace(sleep=sleeps.append))
                    exec(source, ns)
                    ok = ns["put"]("probe", "/rs/x", lambda b: b["spec"].update(replicas=0), "someone", "admit")
                    self.assertIs(ok, result)
                    self.assertEqual(len(sent), writes)
                    self.assertEqual(len(reads), writes)  # one read for each write
                    for i, (method, path, body) in enumerate(sent):  # each write sends the object read just before it
                        self.assertIs(body, reads[i])
                        self.assertEqual((method, path, body["spec"]["replicas"]), ("PUT", "/rs/x", 0))
                    self.assertEqual(len(sleeps), writes - 1)  # a pause before each retry, none before the first try
                    self.assertTrue(all(s > 0 for s in sleeps), sleeps)
            with self.subTest(section=name):
                self.assertIn(shown, section)
                self.assertLess(section.index(shown), section.index('assert rec["ok"]'))
        self.assertIn('put("scale-down of the ordinary ReplicaSet as the deployment-controller"', sections["cnpg"])
        self.assertNotIn("scaled_to_zero", self.kind)

    def test_the_jobs_carry_the_labels_flux_sets_for_the_unit_that_renders_them(self):
        for want in ('(flux,) = load(f"{root}/kubernetes/apps/clusters/ai/workbricks-release.yaml")',
                     'assert tests <= {ident(d) for d in release}, "the workbricks-release unit does not ship the '
                     'negative tests"',
                     'k kustomize "$POL" >"$WORK/policy-unit.yaml"',
                     'k kustomize "$REL" >"$WORK/release.yaml"',
                     'j["metadata"].setdefault("labels", {}).update(labels)',
                     'kflux create --dry-run=server -o name -f "$WORK/job-other-unit.json"',
                     '*"only from the flux-system/workbricks-release Kustomization"*'):
            self.assertIn(want, self.kind)


REV = "a" * 40


def load_live_gate():
    spec = importlib.util.spec_from_file_location("live_gate", TREE / "live_gate.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class LiveGate(unittest.TestCase):
    """The operator's gate: Flux applied the intended revision, and the Jobs tested that revision's files."""

    def setUp(self):
        self.mod = load_runner()
        self.files = {f: hashlib.sha256(f.encode()).hexdigest() for f in self.mod.INPUT_FILES}
        self.op = self.operator()
        # workbricks-c1-data's ReplicaSets: none (the cell is suspended); the ReplicaSet guard, live and enforcing.
        self.data = ([], *self.guard())
        self.gate = lambda *a, **k: self.mod.live_gate(*a, **dict({"operator": self.op, "data": self.data}, **k))

    def operator(self, image="ghcr.io/cloudnative-pg/cloudnative-pg:1.30.1", sa="cnpg-operator-cloudnative-pg",
                 namespace="cnpg-system"):
        # CloudNativePG's operator Deployment as the chart renders it: the manager container sets OPERATOR_IMAGE_NAME.
        return {"metadata": {"name": "cnpg-operator-cloudnative-pg", "namespace": namespace},
                "spec": {"template": {"spec": {"serviceAccountName": sa, "containers": [
                    {"name": "manager", "image": image, "env": [{"name": "OPERATOR_IMAGE_NAME", "value": image},
                                                                {"name": "OPERATOR_NAMESPACE", "value": namespace}]}]}}}}

    def good(self):
        # Both Flux units: the policies' (workbricks-c1-images) and the one that ships the Jobs (workbricks-release).
        kust = {u: {"metadata": {"generation": 3}, "status": {
            "observedGeneration": 3, "lastAppliedRevision": f"main@sha1:{REV}",
            "conditions": [{"type": "Ready", "status": "True"}]}} for u in ("workbricks-c1-images", "workbricks-release")}
        spec = docs(POLICY)[0]["spec"]  # the live policies hold the repository's variables and validations
        pols = {p: {"spec": {"validationActions": ["Deny"], "variables": json.loads(json.dumps(spec["variables"])),
                             "validations": json.loads(json.dumps(spec["validations"]))},
                    "status": {"conditionStatus": {"ready": True}}}
                for p in ("workbricks-c1-images", "workbricks-c1-images-ephemeral")}
        jobs = {j: ({"status": {"conditions": [{"type": "Complete", "status": "True"}]}},
                    {"ok": True, "reasons_checked": True, "summary": {"pass": 20, "fail": 0, "skip": 3},
                     "inputs": dict(self.files),
                     "cases": [{"id": c, "status": "pass"} for c in self.mod.REGISTRY_PASS]})
                for j in self.mod.LIVE_JOBS}
        return kust, pols, jobs

    def test_verified_at_the_revision(self):
        self.assertEqual(self.gate(*self.good(), REV, dict(self.files)), [])

    def test_stale_or_failed_reconciliation_fails(self):
        for unit in ("workbricks-c1-images", "workbricks-release"):  # each unit, the Jobs' as much as the policies'
            for change in (lambda k: k["status"].update(lastAppliedRevision="main@sha1:" + "b" * 40),
                           lambda k: k["status"].update(lastAppliedRevision=REV),
                           lambda k: k["status"].pop("lastAppliedRevision"),
                           lambda k: k["status"]["conditions"][0].update(status="False"),
                           lambda k: k["status"].update(observedGeneration=2)):
                kust, pols, jobs = self.good()
                change(kust[unit])
                self.assertTrue(self.gate(kust, pols, jobs, REV, dict(self.files)), unit)
            kust, pols, jobs = self.good()
            kust.pop(unit)
            self.assertTrue(self.gate(kust, pols, jobs, REV, dict(self.files)), unit)
        for change in (lambda p: p["workbricks-c1-images-ephemeral"]["status"]["conditionStatus"].update(ready=False),
                       lambda p: p.pop("workbricks-c1-images")):
            kust, pols, jobs = self.good()
            change(pols)
            self.assertTrue(self.gate(kust, pols, jobs, REV, dict(self.files)))

    def test_jobs_must_have_tested_the_revisions_files(self):
        name = self.mod.LIVE_JOBS[1]
        for change in (lambda j: j[name][1]["inputs"].update({"image-policy.yaml": "c" * 64}),  # an older policy
                       lambda j: j[name][1].pop("inputs"),
                       lambda j: j[name][1].update(ok=False),
                       lambda j: j[name][1].update(reasons_checked=False),
                       lambda j: j[name][1].pop("reasons_checked"),
                       lambda j: j[name][1]["summary"].update(fail=1),
                       lambda j: j.update({name: (j[name][0], None)}),
                       lambda j: j[name][0]["status"]["conditions"][0].update(type="Failed"),
                       lambda j: j.pop(name)):
            kust, pols, jobs = self.good()
            change(jobs)
            self.assertTrue(self.gate(kust, pols, jobs, REV, dict(self.files)))
        self.assertTrue(self.gate(*self.good(), "a" * 12, dict(self.files)))
        self.assertTrue(self.gate(*self.good(), REV, dict(self.files, **{"cases.json": None})))

    def test_the_live_operator_is_the_one_the_exception_names(self):
        # ADR 0051, decision 3 as amended: the operator's OPERATOR_IMAGE_NAME and ServiceAccount are the exception's
        # trust roots; the gate fails when the running operator is not the one both live policies name.
        def var(pols, policy, name, expr):
            next(v for v in pols[policy]["spec"]["variables"] if v["name"] == name)["expression"] = expr
        bad_ops = [self.operator(image="ghcr.io/cloudnative-pg/cloudnative-pg:1.30.2"),
                   self.operator(image="ghcr.io/cloudnative-pg/cloudnative-pg:1.30.1@sha256:" + "0" * 64),
                   self.operator(sa="default"), self.operator(namespace="kube-system"), None]
        no_env = self.operator()
        no_env["spec"]["template"]["spec"]["containers"][0]["env"].pop(0)
        two = self.operator()
        two["spec"]["template"]["spec"]["containers"].append(
            {"name": "x", "env": [{"name": "OPERATOR_IMAGE_NAME", "value": "ghcr.io/cloudnative-pg/cloudnative-pg:1.30.1"}]})
        for op in bad_ops + [no_env, two]:
            self.assertTrue(self.gate(*self.good(), REV, dict(self.files), operator=op), op)
        for policy in ("workbricks-c1-images", "workbricks-c1-images-ephemeral"):
            for name, expr in (("cnpgImages", "['ghcr.io/cloudnative-pg/cloudnative-pg:1.30.2']"),
                               ("cnpgImages", "[]"),
                               ("cnpgWrite", CNPG_WRITE.replace(CNPG_OPERATOR_SA, "system:serviceaccount:x:y"))):
                kust, pols, jobs = self.good()
                var(pols, policy, name, expr)
                self.assertTrue(self.gate(kust, pols, jobs, REV, dict(self.files)), (policy, name))
        # An upgrade's overlap: both strings on the list, the operator on either one.
        kust, pols, jobs = self.good()
        for policy in pols:
            var(pols, policy, "cnpgImages",
                "[\n  'ghcr.io/cloudnative-pg/cloudnative-pg:1.30.1',\n  'ghcr.io/cloudnative-pg/cloudnative-pg:1.31.0',\n]")
        for image in ("ghcr.io/cloudnative-pg/cloudnative-pg:1.30.1", "ghcr.io/cloudnative-pg/cloudnative-pg:1.31.0"):
            self.assertEqual(self.gate(kust, pols, jobs, REV, dict(self.files), operator=self.operator(image=image)), [])

    def test_a_retired_string_on_cnpg_images_is_noted_not_failed(self):
        kust, pols, jobs = self.good()
        for p in pols.values():
            next(v for v in p["spec"]["variables"] if v["name"] == "cnpgImages")["expression"] = (
                "['ghcr.io/cloudnative-pg/cloudnative-pg:1.30.1', 'ghcr.io/cloudnative-pg/cloudnative-pg:1.31.0']")
        op = self.operator(image="ghcr.io/cloudnative-pg/cloudnative-pg:1.31.0")
        self.assertEqual(self.gate(kust, pols, jobs, REV, dict(self.files), operator=op), [])
        self.assertEqual(self.mod.cnpg_extra(pols, op), ["ghcr.io/cloudnative-pg/cloudnative-pg:1.30.1"])
        self.assertEqual(self.mod.cnpg_extra(self.good()[1], self.op), [])

    GUARD_AT = "2026-12-26T12:00:00Z"  # the guard's binding and policy were created then (enforcing from 12:01:00Z)

    @staticmethod
    def pooler(name="pooler-rw", uid="d-uid", replicas=2, bootstrap="ghcr.io/cloudnative-pg/cloudnative-pg:1.30.1",
               main="registry.chifor.me/workbricks/sandbox@sha256:" + "a" * 64, owner=True,
               created="2026-12-26T13:00:00Z"):
        # The ReplicaSet the deployment-controller made for a Pooler Deployment in workbricks-c1-data, after the guard.
        return {"metadata": {"name": f"{name}-6d4f", "namespace": "workbricks-c1-data", "creationTimestamp": created,
                             "ownerReferences": [{"apiVersion": "apps/v1", "kind": "Deployment", "name": name, "uid": uid,
                                                  "controller": True, "blockOwnerDeletion": True}] if owner else []},
                "spec": {"replicas": replicas, "template": {"spec": {
                    "initContainers": [{"name": "bootstrap-controller", "image": bootstrap}],
                    "containers": [{"name": "pgbouncer", "image": main}]}}},
                "status": {"replicas": replicas}}

    def guard(self, policy_at=None, binding_at=None):
        # The ReplicaSet guard as `kubectl get -o json` returns it: the repository's objects, created, type-checked.
        vap, binding = docs(GUARD)
        vap["metadata"].update(creationTimestamp=policy_at or self.GUARD_AT, generation=1, uid="vap-uid")
        vap["status"] = {"observedGeneration": 1, "typeChecking": {}}
        binding["metadata"].update(creationTimestamp=binding_at or self.GUARD_AT, generation=1, uid="vapb-uid")
        return vap, binding

    def test_a_carrying_replicaset_must_postdate_the_enforcing_guard(self):
        # Review of #2732 (reviewer-codex 211220, the coordinator's ruling): a ReplicaSet stored before the guard never
        # met it, and an ownerReference is no provenance. So every ReplicaSet in workbricks-c1-data that carries
        # bootstrap-controller, also one scaled to 0, must be created after the guard enforced: 60 s after the later of
        # its policy's and binding's creationTimestamp. None at all (the first run) passes.
        good = lambda rs: self.gate(*self.good(), REV, dict(self.files), data=([rs], *self.guard()))
        self.assertEqual(self.gate(*self.good(), REV, dict(self.files)), [])  # none
        self.assertEqual(good(self.pooler()), [])
        self.assertEqual(good(self.pooler(created="2026-12-26T12:01:01Z")), [])
        for created in ("2026-12-26T11:59:59Z", self.GUARD_AT, "2026-12-26T12:00:30Z",  # before, or in the settle window
                        "2026-12-26T12:01:00Z", None, "2026-12-26 13:00:00", "yesterday"):
            for replicas in (2, 0):  # scaled to 0 too: a /scale request does not reach the guard
                rs = self.pooler(replicas=replicas, created=created)
                if created is None:
                    rs["metadata"].pop("creationTimestamp")
                with self.subTest(created=created, replicas=replicas):
                    problems = good(rs)
                    self.assertEqual(len(problems), 1, problems)
                    self.assertIn("replicaset workbricks-c1-data/pooler-rw-6d4f: carries bootstrap-controller and was "
                                  "created", problems[0])
                    self.assertIn("never met the guard", problems[0])
        # A ReplicaSet without the init container raises no provenance question (its pods get no exception), whenever
        # and by whoever it was written; its template is still re-evaluated when it has replicas.
        plain = self.pooler(created="2026-01-01T00:00:00Z", owner=False, replicas=0)
        plain["spec"]["template"]["spec"].pop("initContainers")
        self.assertEqual(good(plain), [])
        plain["spec"]["template"]["spec"]["initContainers"] = [{"name": "bootstrap", "image": "x"}]
        self.assertEqual(good(plain), [])
        # Not read is not none.
        for data in (None, (None, *self.guard()), ([], None, self.guard()[1]), ([], self.guard()[0], None)):
            self.assertTrue(self.gate(*self.good(), REV, dict(self.files), data=data), data)

    def test_a_forged_but_valid_deployment_owner_reference_does_not_pass(self):
        # The forged case: a standalone ReplicaSet written before the guard, by someone who set a real Deployment's name
        # and uid as its controller ownerReference by hand. The old gate (ownership) passed it; this one does not.
        forged = self.pooler(name="pooler-rw", uid="d-uid", created="2026-12-26T11:00:00Z")
        self.assertEqual(forged["metadata"]["ownerReferences"][0]["uid"], "d-uid")  # a valid, existing Deployment's
        problems = self.gate(*self.good(), REV, dict(self.files), data=([forged], *self.guard()))
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("never met the guard", problems[0])
        # The same object written after the guard enforced passes: only the deployment-controller could have made it.
        forged["metadata"]["creationTimestamp"] = "2026-12-26T12:05:00Z"
        self.assertEqual(self.gate(*self.good(), REV, dict(self.files), data=([forged], *self.guard())), [])

    def test_the_reverse_order_a_guard_newer_than_the_replicaset_fails(self):
        # The guard re-created after the ReplicaSet (deleted and applied again, the policy or the binding alone): the later
        # creationTimestamp counts, so a ReplicaSet made while either was gone predates it.
        rs = self.pooler(created="2026-12-26T13:00:00Z")
        for policy_at, binding_at in (("2026-12-26T14:00:00Z", None), (None, "2026-12-26T14:00:00Z"),
                                      ("2026-12-26T12:59:30Z", None), ("2026-12-26T14:00:00Z", "2026-12-26T14:00:00Z")):
            with self.subTest(policy_at=policy_at, binding_at=binding_at):
                problems = self.gate(*self.good(), REV, dict(self.files), data=([rs], *self.guard(policy_at, binding_at)))
                self.assertEqual(len(problems), 1, problems)
                self.assertIn("never met the guard", problems[0])
        # And in the right order (the guard first, both 13:00:00Z; the ReplicaSet at 13:01:01Z) it passes.
        later = self.pooler(created="2026-12-26T13:01:01Z")
        self.assertEqual(self.gate(*self.good(), REV, dict(self.files),
                                   data=([later], *self.guard("2026-12-26T13:00:00Z", "2026-12-26T13:00:00Z"))), [])

    def test_the_guard_must_be_enforcing(self):
        # Its binding Deny for that policy, unnarrowed; the policy Fail, its generation type-checked without warnings.
        self.assertEqual(self.mod.GUARD, "workbricks-c1-data-replicasets")
        self.assertEqual(self.mod.GUARD, docs(GUARD)[0]["metadata"]["name"])
        changes = [lambda v, b: b["spec"].update(validationActions=["Warn"]),
                   lambda v, b: b["spec"].update(validationActions=["Audit"]),
                   lambda v, b: b["spec"].update(validationActions=["Deny", "Audit"]),
                   lambda v, b: b["spec"].update(policyName="something-else"),
                   lambda v, b: b["spec"].update(paramRef={"name": "x"}),
                   lambda v, b: b["spec"].update(matchResources={"namespaceSelector": {"matchLabels": {"a": "b"}}}),
                   lambda v, b: b["spec"].update(matchResources={"objectSelector": {"matchLabels": {"a": "b"}}}),
                   lambda v, b: b["spec"].update(matchResources={"excludeResourceRules": [{"resources": ["replicasets"]}]}),
                   lambda v, b: b["metadata"].update(name="other"),
                   lambda v, b: v["spec"].update(failurePolicy="Ignore"),
                   lambda v, b: v["spec"].pop("failurePolicy"),
                   lambda v, b: v["status"].update(observedGeneration=0),
                   lambda v, b: v.pop("status"),
                   lambda v, b: v["status"].update(typeChecking={"expressionWarnings": [{"fieldRef": "x", "warning": "y"}]}),
                   lambda v, b: v["metadata"].pop("creationTimestamp"),
                   lambda v, b: b["metadata"].update(creationTimestamp="soon")]
        for i, change in enumerate(changes):
            vap, binding = self.guard()
            change(vap, binding)
            with self.subTest(change=i):
                problems = self.gate(*self.good(), REV, dict(self.files), data=([], vap, binding))
                self.assertTrue(problems)
                self.assertTrue(all("ReplicaSet guard" in p for p in problems), problems)
        # The API server's defaulted matchResources narrows nothing.
        vap, binding = self.guard()
        binding["spec"]["matchResources"] = {"matchPolicy": "Equivalent", "namespaceSelector": {}, "objectSelector": {}}
        self.assertEqual(self.gate(*self.good(), REV, dict(self.files), data=([self.pooler()], vap, binding)), [])

    def test_a_running_replicaset_carrying_a_value_no_longer_admitted_fails(self):
        # The ruling's ordering: retire a cnpgImages string, an allowlist digest or a key only after every ReplicaSet
        # carrying it has scaled to 0. One with replicas that the live policy refuses gets no new pod.
        kust, pols, jobs = self.good()
        old_digest = "registry.chifor.me/library/pgbouncer@sha256:" + "b" * 64
        for bootstrap, main in (("ghcr.io/cloudnative-pg/cloudnative-pg:1.29.0", None),  # a retired cnpgImages string
                                (None, old_digest),  # a retired allowlist digest
                                (None, "registry.chifor.me/workbricks/sandbox:latest")):
            for replicas, status in ((2, 2), (0, 1), (0, 0)):
                rs = self.pooler(**{k: v for k, v in (("bootstrap", bootstrap), ("main", main)) if v})
                rs["spec"]["replicas"], rs["status"]["replicas"] = replicas, status
                problems = self.gate(kust, pols, jobs, REV, dict(self.files), data=([rs], *self.guard()))
                with self.subTest(bootstrap=bootstrap, main=main, replicas=replicas, status=status):
                    if replicas or status:  # spec or status above 0: pods still run or are going away
                        self.assertEqual(len(problems), 1, problems)
                        self.assertIn("no longer admits: no new pod of it is admitted", problems[0])
                        self.assertIn(bootstrap or main, problems[0])
                    else:  # scaled to 0: no pod, and a scale-up's pods are checked by the pods policy
                        self.assertEqual(problems, [])
        # The allowlist and cnpgImages are the live policy's own: once the digest is on the allowlist it passes.
        rs = self.pooler(main=old_digest)
        next(v for v in pols["workbricks-c1-images"]["spec"]["variables"] if v["name"] == "allowlist")[
            "expression"] = f"['{old_digest}']"
        self.assertEqual(self.gate(kust, pols, jobs, REV, dict(self.files), data=([rs], *self.guard())), [])
        rs["spec"]["template"]["metadata"] = {"annotations": {"kyverno.io/verify-images": "{}"}}
        self.assertIn("the annotation kyverno.io/verify-images",
                      self.gate(kust, pols, jobs, REV, dict(self.files), data=([rs], *self.guard()))[0])
        # An unreadable rule fails closed.
        rs = self.pooler()
        pols["workbricks-c1-images"]["spec"]["validations"] = []
        self.assertIn("is unreadable", " ".join(self.gate(kust, pols, jobs, REV, dict(self.files), data=([rs], *self.guard()))))

    def test_the_gate_re_evaluates_the_policys_own_digest_rule(self):
        for pol in docs(POLICY):
            self.assertEqual(self.mod.digest_pattern(pol),
                             r"^registry\.chifor\.me/workbricks/(sandbox|sandbox-router)@sha256:[a-f0-9]{64}$")
            self.assertEqual(self.mod.cel_strings(self.mod.policy_variables(pol)["allowlist"]), list(ALLOWLIST))
            ok = {"spec": {"containers": [{"name": "a", "image": "registry.chifor.me/workbricks/sandbox-router@sha256:"
                                           + "c" * 64}],
                           "initContainers": [{"name": "bootstrap-controller", "image": CNPG_IMAGES[0]}]}}
            self.assertEqual(self.mod.template_refused(ok, pol), [])
            ok["spec"]["initContainers"][0]["name"] = "copy"  # the exception is per container name
            self.assertEqual(self.mod.template_refused(ok, pol), [CNPG_IMAGES[0]])
            ok["spec"]["ephemeralContainers"] = [{"name": "d", "image": "mirror.gcr.io/library/busybox:1.38.0"}]
            self.assertEqual(len(self.mod.template_refused(ok, pol)), 2)

    def test_the_registry_step_requires_the_unsigned_cases_to_pass(self):
        need = list(self.mod.REGISTRY_PASS)
        self.assertEqual(self.gate(*self.good(), REV, dict(self.files), need), [])
        name = self.mod.LIVE_JOBS[2]
        for change in (lambda j, p: j[name][1]["cases"][1].update(status="skip", why="reason signature unprovable"),
                       lambda j, p: j[name][1]["cases"].pop(),
                       lambda j, p: j[name][1].pop("cases"),
                       lambda j, p: p["workbricks-c1-images-ephemeral"]["spec"].update(validationActions=["Audit"]),
                       lambda j, p: p["workbricks-c1-images"].pop("spec")):
            kust, pols, jobs = self.good()
            change(jobs, pols)
            self.assertTrue(self.gate(kust, pols, jobs, REV, dict(self.files), need))
            # Without --require-pass a skip (an unprovable reason) keeps the live gate green.
            if "cases" in jobs[name][1] and len(jobs[name][1]["cases"]) == len(need) and "spec" in pols[
                    "workbricks-c1-images"] and pols["workbricks-c1-images-ephemeral"]["spec"]["validationActions"] == [
                    "Deny"]:
                self.assertEqual(self.gate(kust, pols, jobs, REV, dict(self.files)), [])

    def test_the_cli_reads_flux_the_jobs_and_the_revisions_files(self):
        gate, (kust, pols, jobs) = load_live_gate(), self.good()
        rs, guard = self.pooler(), list(self.guard())
        data = [rs]
        blobs = {f: f.encode() for f in self.mod.INPUT_FILES}
        calls = []

        def runner(argv):
            calls.append(argv)
            if argv[0] == "git":
                self.assertEqual(argv[:4], ["git", "-C", "/repo", "show"])
                rev, path = argv[4].split(":", 1)
                self.assertEqual(rev, REV)
                self.assertIn(path, gate.SOURCES.values())
                return blobs[path.rsplit("/", 1)[1]]
            self.assertEqual(argv[:3], ["kubectl", "--context", "admin@ai"])
            if "kustomizations.kustomize.toolkit.fluxcd.io" in argv:
                return json.dumps(kust[argv[-3]]).encode()
            if "imagevalidatingpolicies.policies.kyverno.io" in argv:
                return json.dumps(pols[argv[-3]]).encode()
            if "logs" in argv:
                return ("CASE {}\nRESULT " + json.dumps(jobs[argv[-1].split("/")[1]][1]) + "\n").encode()
            if argv[3:5] == ["-n", "workbricks-c1-data"]:
                self.assertEqual(argv[5:], ["get", "replicasets", "-o", "json"])
                return json.dumps({"items": data}).encode()
            if argv[4] in ("validatingadmissionpolicies.admissionregistration.k8s.io",
                           "validatingadmissionpolicybindings.admissionregistration.k8s.io"):
                self.assertEqual((argv[3], argv[5:]), ("get", ["workbricks-c1-data-replicasets", "-o", "json"]))
                obj = guard[argv[4].startswith("validatingadmissionpolicybindings")]
                if obj is None:  # kubectl's NotFound: run() raises ReadError
                    raise gate.ReadError("Error from server (NotFound)")
                return json.dumps(obj).encode()
            if "deployment" in argv:
                self.assertEqual(argv[3:], ["-n", "cnpg-system", "get", "deployment", "cnpg-operator-cloudnative-pg",
                                            "-o", "json"])
                return json.dumps(self.op).encode()
            return json.dumps(jobs[argv[-3]][0]).encode()

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(gate.main(["--revision", REV, "--repo", "/repo"], runner=runner), 0, out.getvalue())
        self.assertIn(f"OK: workbricks-c1-images verified live at {REV}", out.getvalue())
        self.assertEqual(sum(1 for c in calls if c[0] == "git"), len(self.mod.INPUT_FILES))
        self.assertEqual(sorted(c[-3] for c in calls if "kustomizations.kustomize.toolkit.fluxcd.io" in c),
                         ["workbricks-c1-images", "workbricks-release"])
        self.assertEqual(sum(1 for c in calls if "deployment" in c), 1)
        self.assertEqual(sum(1 for c in calls if "workbricks-c1-data" in c), 1)
        self.assertEqual(sum(1 for c in calls if "workbricks-c1-data-replicasets" in c), 2)
        rs["metadata"]["creationTimestamp"] = "2026-12-26T11:00:00Z"  # stored before the guard: the gate fails
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(gate.main(["--revision", REV, "--repo", "/repo"], runner=runner), 1)
        rs["metadata"]["creationTimestamp"] = "2026-12-26T13:00:00Z"
        guard[1] = None  # no binding: a read failure, never OK
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(gate.main(["--revision", REV, "--repo", "/repo"], runner=runner), 2)
        guard[1] = self.guard()[1]
        self.op = self.operator(image="ghcr.io/cloudnative-pg/cloudnative-pg:1.30.2")  # an upgrade not in cnpgImages
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(gate.main(["--revision", REV, "--repo", "/repo"], runner=runner), 1)
        self.op = self.operator()
        need = ["--require-pass", ",".join(self.mod.REGISTRY_PASS)]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(gate.main(["--revision", REV, "--repo", "/repo", *need], runner=runner), 0)
            jobs[self.mod.LIVE_JOBS[0]][1]["cases"][0]["status"] = "skip"
            self.assertEqual(gate.main(["--revision", REV, "--repo", "/repo", *need], runner=runner), 1)
            self.assertEqual(gate.main(["--revision", REV, "--repo", "/repo"], runner=runner), 0)
        blobs["image-policy.yaml"] = b"the policy at the intended revision differs"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(gate.main(["--revision", REV, "--repo", "/repo"], runner=runner), 1)
            self.assertEqual(gate.main(["--revision", "main", "--repo", "/repo"], runner=runner), 1)

    def test_an_empty_or_malformed_require_pass_is_a_usage_error(self):
        # `--require-pass "$UNSET"` must not turn into no required case (and no Deny-mode check) and print OK.
        gate, calls = load_live_gate(), []
        for bad in ("", ",", ",,", "unsigned-digest,", ",unsigned-digest", "unsigned-digest,,daemonset-unsigned",
                    " unsigned-digest", "unsigned-digest daemonset-unsigned"):
            err = io.StringIO()
            with self.subTest(bad=bad), contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    gate.main(["--revision", REV, "--repo", "/repo", "--require-pass", bad], runner=calls.append)
                self.assertEqual(cm.exception.code, 2)
                self.assertIn("--require-pass", err.getvalue())
        self.assertEqual(calls, [])  # refused before reading the cluster or the repository

    def test_the_revisions_files_are_the_ones_the_generator_mounts(self):
        # The policy lives in policy/, apart from the other three: each file is read from the generator's own path.
        gate = load_live_gate()
        self.assertEqual(gate.UNIT_PATH, TREE.relative_to(ROOT).as_posix())
        kz = yaml.safe_load((TREE / "kustomization.yaml").read_text(encoding="utf-8"))
        self.assertEqual(gate.SOURCES, {Path(f).name: f"{gate.UNIT_PATH}/{f}" for f in kz["configMapGenerator"][0]["files"]})
        self.assertEqual(list(gate.SOURCES), list(self.mod.INPUT_FILES))

    def test_the_runbook_gate_runs_it_at_the_intended_revision(self):
        book = (ROOT / "docs/runbooks/workbricks-cell.md").read_text(encoding="utf-8")
        self.assertIn('git fetch https://git.chifor.me/cchifor/ailab main && REV="$(git rev-parse FETCH_HEAD)"', book)
        self.assertIn("python3 kubernetes/apps/infrastructure/workbricks-c1-images/live_gate.py --context admin@ai "
                      '--revision "$REV"', book)
        # The REGISTRY_* step: the unsigned cases must PASS live (their signature rule proven), not skip.
        self.assertIn("python3 kubernetes/apps/infrastructure/workbricks-c1-images/live_gate.py --context admin@ai "
                      '--revision "$REV" --require-pass unsigned-digest,statefulset-unsigned,daemonset-unsigned', book)
        self.assertIn("A wrong-key signature and the admission of a signed image are proven on kind only", book)
        # The migration precondition and the retirement order (review of #2732, the operator's ruling).
        self.assertIn("**The ReplicaSet check: the bootstrap-controller exception may be relied on only once it passes, "
                      "and the cell's unit\n`workbricks-c1` stays suspended until then**", book)
        self.assertIn("**Retire an admitted value only after every ReplicaSet that carries it has scaled to 0", book)


if __name__ == "__main__":
    unittest.main()
