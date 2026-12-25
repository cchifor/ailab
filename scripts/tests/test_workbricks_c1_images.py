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
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
TREE = ROOT / "kubernetes/apps/infrastructure/workbricks-c1-images"
UNIT = ROOT / "kubernetes/apps/clusters/ai/workbricks-c1-images.yaml"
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
    "[a-f0-9]{64}$') || i in variables.allowlist)",
    "variables.matched.all(i, verifyImageSignatures(i, [attestors.active]) > 0 || "
    "verifyImageSignatures(i, [attestors.standby]) > 0)",
]
SPEC_IMAGES = ("object.spec.containers.map(c, c.image) + (has(object.spec.initContainers) ? "
               "object.spec.initContainers.map(c, c.image) : []) + (has(object.spec.ephemeralContainers) ? "
               "object.spec.ephemeralContainers.map(c, c.image) : [])")
MATCHED = ("images.containers + (has(images.initContainers) ? images.initContainers : []) + "
           "(has(images.ephemeralContainers) ? images.ephemeralContainers : [])")
IMPERSONATE_RULE = {"apiGroups": [""], "resources": ["serviceaccounts"], "resourceNames": ["workbricks-c1-reconciler"],
                    "verbs": ["impersonate"]}
TEST_SA = {"kind": "ServiceAccount", "name": "workbricks-c1-images-test", "namespace": "workbricks-release"}


def docs(path: Path) -> list[dict]:
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


def norm(expr: str) -> str:
    return re.sub(r"\s+", " ", expr).replace("( ", "(").strip()


def load_runner():
    spec = importlib.util.spec_from_file_location("admission_cases", TREE / "admission_cases.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Policy(unittest.TestCase):
    def setUp(self):
        self.pol, self.eph = docs(TREE / "image-policy.yaml")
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
        self.assertEqual([re.search(r"\[(\w+)\]", v["message"]).group(1) for v in self.spec["validations"]],
                         ["annotation", "digest", "signature"])
        variables = {v["name"]: norm(v["expression"]) for v in self.spec["variables"]}
        self.assertEqual(list(variables), ["allowlist", "specImages", "matched"])
        self.assertEqual(variables["specImages"], norm(SPEC_IMAGES))
        self.assertEqual(variables["matched"], norm(MATCHED))

    def test_the_allowlist_starts_empty(self):
        allow = next(v for v in self.spec["variables"] if v["name"] == "allowlist")
        self.assertEqual(allow["expression"], "[]")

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


class CaseList(unittest.TestCase):
    def setUp(self):
        self.doc = json.loads((TREE / "cases.json").read_text(encoding="utf-8"))
        self.cases = self.doc["cases"]
        self.runner = load_runner()

    def test_the_runner_accepts_it(self):
        self.assertEqual(self.runner.load_cases(str(TREE / "cases.json"))["policies"],
                         [d["metadata"]["name"] for d in docs(TREE / "image-policy.yaml")])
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
        pol = docs(TREE / "image-policy.yaml")[0]
        controllers = pol["spec"]["autogen"]["podControllers"]["controllers"]
        for c in self.cases:
            if c["kind"] != "Pod":
                self.assertIn(c["kind"].lower() + "s", controllers, c["id"])

    def test_kyverno_reasons_name_a_policy_message(self):
        for c in self.cases:
            if c["expect"] == "kyverno":
                self.assertTrue(set(c["reasons"]) <= {"annotation", "digest", "signature"}, c["id"])

    def test_live_roles_are_never_served_and_signed_is_empty(self):
        live = json.loads((TREE / "live-images.json").read_text(encoding="utf-8"))
        digest = hashlib.sha256(b"workbricks-c1-images negative test: no such image").hexdigest()
        self.assertEqual(live["unsigned"], f"registry.chifor.me/workbricks/sandbox@sha256:{digest}")
        self.assertEqual(live["unlisted"], f"registry.chifor.me/workbricks/unlisted@sha256:{digest}")
        self.assertEqual(live["foreign"], f"mirror.gcr.io/library/busybox@sha256:{digest}")
        self.assertEqual(live["tag"], "registry.chifor.me/workbricks/sandbox:latest")
        self.assertEqual((live["signed"], live["signed-standby"]), ("", ""))

    def test_one_file_read_by_both_runners(self):
        kz = yaml.safe_load((TREE / "kustomization.yaml").read_text(encoding="utf-8"))
        (gen,) = kz["configMapGenerator"]
        self.assertEqual(gen["files"], ["admission_cases.py", "cases.json", "live-images.json"])
        jobs = [d for d in docs(TREE / "negative-tests.yaml") if d["kind"] == "Job"]
        for j in jobs:
            cmd = j["spec"]["template"]["spec"]["containers"][0]["command"]
            self.assertIn("/cases/admission_cases.py", cmd)
            self.assertEqual(cmd[cmd.index("--cases") + 1], "/cases/cases.json")
        kind = KIND_TEST.read_text(encoding="utf-8")
        self.assertIn('DIR="$REPO_ROOT/kubernetes/apps/infrastructure/workbricks-c1-images"', kind)
        self.assertIn('"$PY" "$DIR/admission_cases.py" --cases "$DIR/cases.json"', kind)
        self.assertIn('k kustomize "$DIR"', kind)  # the in-kind Jobs mount the same generated ConfigMap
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
        self.assertFalse([d for d in docs(TREE / "image-policy.yaml") if "rbac" in d["apiVersion"]])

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
        self.assertEqual(ks["spec"]["path"], "./kubernetes/apps/infrastructure/workbricks-c1-images")
        self.assertEqual([d["name"] for d in ks["spec"]["dependsOn"]],
                         ["platform-kyverno", "workbricks-c1-operator", "workbricks-release"])
        self.assertIs(ks["spec"]["wait"], True)
        self.assertIs(ks["spec"]["prune"], True)
        self.assertNotIn("serviceAccountName", ks["spec"])


class FakeApi:
    """Answers by case: every request is recorded; `answers` maps an object-name fragment to (code, body)."""

    def __init__(self, answers, items=None):
        self.answers, self.items, self.calls = answers, items or {}, []

    def call(self, method, path, body=None, as_user=None, content_type="application/json"):
        self.calls.append((method, path, as_user))
        if method == "GET":
            return 200, {"items": [{"metadata": {"name": n}} for n in self.items.get(path.split("/")[-1].split("?")[0], [])]}
        assert "dryRun=All" in path, path
        name = (body or {}).get("metadata", {}).get("name", "") if isinstance(body, dict) else ""
        for frag, ans in self.answers.items():
            if frag in name or frag in path:
                return ans
        return 500, {"message": "unexpected"}


POLICIES = ["workbricks-c1-images", "workbricks-c1-images-ephemeral"]
DENY = lambda token: (400, {"message": f"admission webhook denied: Policy workbricks-c1-images failed: "
                                       f"workbricks-c1-images[{token}]: no"})
RBAC = (403, {"reason": "Forbidden", "message": "pods is forbidden: User \"x\" cannot create resource \"pods\""})


class Runner(unittest.TestCase):
    def setUp(self):
        self.mod = load_runner()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_cases(self, cases, answers, images=None, extra=(), items=None):
        d = Path(self.tmp.name)
        (d / "cases.json").write_text(json.dumps({"policies": POLICIES, "canary": cases[0]["id"],
                                                  "reconciler": "system:serviceaccount:flux-system:r", "cases": cases}))
        (d / "images.json").write_text(json.dumps(images or {"unsigned": "r/u@sha256:" + "0" * 64, "tag": "r/u:t",
                                                             "signed": "r/s@sha256:" + "1" * 64}))
        fake = FakeApi(answers, items)
        self.mod.Api = lambda base: fake
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = self.mod.main(["--cases", str(d / "cases.json"), "--images", str(d / "images.json"), "--namespace",
                                "ns", "--api", "http://x", "--wait-seconds", "0", *extra])
        result = json.loads(out.getvalue().splitlines()[-1].removeprefix("RESULT "))
        return rc, result, fake

    def test_classify(self):
        c = self.mod.classify
        self.assertEqual(c(*DENY("digest"), POLICIES)[:2], ("kyverno", "digest"))
        self.assertEqual(c(400, {"message": "Policy workbricks-c1-images-ephemeral failed: [signature]"}, POLICIES)[:2],
                         ("kyverno", "signature"))
        self.assertEqual(c(400, {"message": "Policy workbricks-c1-images error: GET x 404"}, POLICIES)[:2],
                         ("kyverno", "fetch-error"))
        self.assertEqual(c(*RBAC, POLICIES)[0], "rbac")
        self.assertEqual(c(201, {}, POLICIES)[0], "admit")
        self.assertEqual(c(400, {"message": "Policy another failed: x"}, POLICIES)[0], "other")
        self.assertEqual(c(0, {"message": "transport: timed out"}, POLICIES)[0], "other")

    def test_an_unexpected_admit_fails_the_run(self):
        cases = [{"id": "tag", "as": "reconciler", "op": "create", "kind": "Deployment", "containers": ["tag"],
                  "expect": "kyverno", "reasons": ["digest"]}]
        rc, result, fake = self.run_cases(cases, {"wbimg-tag": (201, {})})
        self.assertEqual((rc, result["ok"], result["cases"][0]["status"]), (1, False, "fail"))
        self.assertTrue(all(a == "system:serviceaccount:flux-system:r" for m, p, a in fake.calls))

    def test_an_inconclusive_answer_fails(self):
        cases = [{"id": "tag", "as": "reconciler", "op": "create", "kind": "Deployment", "containers": ["tag"],
                  "expect": "kyverno", "reasons": ["digest"]}]
        rc, result, _ = self.run_cases(cases, {"wbimg-tag": (500, {"message": "etcd"})})
        self.assertEqual((rc, result["cases"][0]["outcome"]), (1, "other"))

    def test_the_expected_refusals_pass_and_reasons_are_checked(self):
        cases = [{"id": "tag", "as": "reconciler", "op": "create", "kind": "Deployment", "containers": ["tag"],
                  "expect": "kyverno", "reasons": ["digest"]},
                 {"id": "pod", "as": "reconciler", "op": "create", "kind": "Pod", "containers": ["signed"],
                  "expect": "rbac"}]
        rc, result, _ = self.run_cases(cases, {"wbimg-tag": DENY("digest"), "wbimg-pod": RBAC}, extra=["--check-reasons"])
        self.assertEqual((rc, result["summary"]), (0, {"pass": 2, "fail": 0, "skip": 0}))
        rc, result, _ = self.run_cases(cases, {"wbimg-tag": DENY("signature"), "wbimg-pod": RBAC},
                                       extra=["--check-reasons"])
        self.assertEqual((rc, result["cases"][0]["status"]), (1, "fail"))

    def test_admin_cases_and_missing_signed_images(self):
        cases = [{"id": "tag", "as": "reconciler", "op": "create", "kind": "Deployment", "containers": ["tag"],
                  "expect": "kyverno", "reasons": ["digest"]},
                 {"id": "adm", "as": "admin", "op": "create", "kind": "Pod", "containers": ["unsigned"],
                  "expect": "kyverno", "reasons": ["signature"]},
                 {"id": "ok", "as": "reconciler", "op": "create", "kind": "Deployment", "containers": ["signed"],
                  "expect": "admit"},
                 {"id": "init", "as": "reconciler", "op": "create", "kind": "Deployment", "containers": ["signed"],
                  "initContainers": ["unsigned"], "expect": "kyverno", "reasons": ["signature"]}]
        images = {"unsigned": "r/u@sha256:" + "0" * 64, "tag": "r/u:t", "signed": ""}
        rc, result, fake = self.run_cases(cases, {"wbimg-tag": DENY("digest"), "wbimg-init": DENY("digest")},
                                          images=images, extra=["--check-reasons"])
        by = {c["id"]: c for c in result["cases"]}
        self.assertEqual(by["adm"]["status"], "skip")
        self.assertEqual(by["ok"]["status"], "skip")
        # The signed helper became the unsigned image: still refused, but no longer isolated, so no reason check.
        self.assertEqual((by["init"]["status"], by["init"]["isolated"]), ("pass", False))
        self.assertEqual(rc, 0)

    def test_set_image_without_a_target_is_skipped_not_passed(self):
        cases = [{"id": "tag", "as": "reconciler", "op": "create", "kind": "Deployment", "containers": ["tag"],
                  "expect": "kyverno", "reasons": ["digest"]},
                 {"id": "set", "as": "reconciler", "op": "set-image", "kind": "Deployment", "image": "unsigned",
                  "expect": "kyverno", "reasons": ["signature"]}]
        rc, result, _ = self.run_cases(cases, {"wbimg-tag": DENY("digest")})
        self.assertEqual(result["cases"][1]["status"], "skip")
        rc, result, fake = self.run_cases(cases, {"wbimg-tag": DENY("digest"), "/deployments/web": DENY("signature")},
                                          items={"deployments": ["web"]})
        self.assertEqual((rc, result["cases"][1]["status"]), (0, "pass"))
        self.assertIn(("PATCH", "/apis/apps/v1/namespaces/ns/deployments/web?dryRun=All&fieldManager=wbimg-test",
                       "system:serviceaccount:flux-system:r"), fake.calls)


if __name__ == "__main__":
    unittest.main()
