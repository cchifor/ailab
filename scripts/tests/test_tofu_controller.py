"""The in-cluster pull applier (ADR 0052): every condition the ADR states about the manifests, the no-op proof
module (the working tree's and the one at the pin), and the OpenBao provision script run against a STAND-IN `bao`. No
cluster, no vault, no network. It needs the full git history: for the module at the pin, and to know that the
passphrase Job's generation, once closed, was not opened again.

THE STAND-IN MUST BE THE FIRST `bao` ON PATH. The test aborts before it runs anything if it is not: a real `bao`
with a real BAO_ADDR in the environment must never be reached from here. What the stand-in proves is the
script's logic (order, refusals, what is written, what never reaches an argument), not OpenBao's behaviour.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

from test_registry_zot_retention import _render_config

ROOT = Path(__file__).resolve().parents[2]
APPS = ROOT / "kubernetes/apps"
TREE = APPS / "tofu-controller"
PROOF = APPS / "tofu-controller-proof"
MODULE = ROOT / "kubernetes/infra/tofu-controller-proof"
NS = "tofu-controller"  # the controller
WORK = "tofu-controller-proof"  # the workspace: Terraform object, runner, state, plan, passphrase
MODULE_PATH = "kubernetes/infra/tofu-controller-proof"
JOB_PATH = "kubernetes/apps/tofu-controller-proof/openbao-provision-job.yaml"
ROOT_CA = ROOT / "ansible/roles/openbao_agent/files/ailab-root-ca.crt"
MIRROR = "registry.chifor.me/"
VERSION = "v0.17.0"
UNSET = "0" * 40
SCRIPT = "openbao-tofu-controller-provision-script"
CONTROLLER = {"app.kubernetes.io/name": NS, "app.kubernetes.io/instance": NS}
RUNNER = {"app.kubernetes.io/name": "tf-runner"}


def load(path):
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


def tree(directory):
    """Every object of a unit, read through its kustomization.yaml, which must list every file."""
    names = yaml.safe_load((directory / "kustomization.yaml").read_text(encoding="utf-8"))["resources"]
    files = sorted(p.name for p in directory.glob("*.yaml") if p.name != "kustomization.yaml")
    assert sorted(names) == files, "%s: kustomization.yaml does not list every file" % directory.name
    return [d for n in names for d in load(directory / n)]


def one(objects, kind, name=None, namespace=None):
    found = [o for o in objects if o["kind"] == kind and name in (None, o["metadata"]["name"])
             and namespace in (None, o["metadata"].get("namespace"))]
    assert len(found) == 1, "expected one %s %s, found %d" % (kind, name, len(found))
    return found[0]


def unit(name):
    return load(APPS / "clusters/ai" / (name + ".yaml"))[0]["spec"]


def approval_ok(approve, pin):
    """'' or exactly the id of a set pin. The controller itself accepts `auto`, `disable` and ANY PREFIX of the id."""
    if approve == "":
        return True
    return pin != UNSET and approve == "plan-main-" + pin[:10]


def generation_problems(repo, approve, flag):
    """Why the passphrase Job may not run with this MAY_GENERATE. An approval makes the first state that counts, so it
    closes generation, and FOR GOOD: `yes` is refused when any commit behind HEAD has said `no`, so taking the approval
    back by reverting its commit does not reopen it. A clone that cannot prove that fails."""
    if flag == "no":
        return []
    if flag != "yes":
        return ["MAY_GENERATE is %r, neither yes nor no" % flag]
    if approve:
        return ["an approval is open and generation is not closed"]
    shallow = git(repo, "rev-parse", "--is-shallow-repository")
    closed = git(repo, "log", "--full-history", "--format=%H", "-G", "^ *MAY_GENERATE=no$", "HEAD", "--", JOB_PATH)
    if shallow.stdout.strip() != b"false" or closed.returncode:
        return ["the full history is needed to know that generation was never closed"]
    if closed.stdout.strip():
        return ["generation was closed before, and stays closed: %s" % closed.stdout.decode().split()]
    return []


def module_problems(files):
    """Why these files (name -> text) are not the no-op module: one main.tf, a `terraform` and an `output` block, and a
    literal for the output's value. The same rule for the working tree and for the commit the cluster executes."""
    if set(files) != {"main.tf"}:
        return ["the module is %s, not main.tf alone" % sorted(files)]
    code = "\n".join(line.split("#", 1)[0] for line in files["main.tf"].splitlines())
    problems = []
    blocks = re.findall(r"^\s*(\w+)[^=\n]*\{", code, re.M)  # HCL opens a block on its header's line, at any indentation
    if blocks != ["terraform", "output"] or re.findall(r"^(\w+)", code, re.M) != ["terraform", "output"]:
        problems.append("blocks other than terraform and output: %s" % blocks)
    if not re.fullmatch(r'"\w+"', (re.findall(r"^\s*value\s*=\s*(.*?)\s*$", code, re.M) or [""])[0]):
        problems.append("the output is not a literal")
    if re.search(r"required_providers|backend|provisioner|file\(|templatefile|http|/\*|<<|\$\{|%\{", code):
        problems.append("a provider, a backend, a function, an interpolation, a heredoc or a block comment")
    return problems


def git(repo, *args):
    # safe.directory: CI may run as another user than the owner of the clone. Reading only.
    return subprocess.run(["git", "-c", "safe.directory=*", "-C", str(repo), *args], capture_output=True,
                          env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})


def pin_problems(repo, pin, approve, tested):
    """Why the module at the pin is not one the cluster may execute. The runner gets the PINNED tree, so checking the
    working tree alone says nothing about it. A commit that this clone lacks is a problem, never a skip."""
    if pin == UNSET:
        return []
    listing = git(repo, "ls-tree", "-r", "-z", pin, "--", MODULE_PATH + "/")
    if listing.returncode:
        return ["commit %s is not in this clone (full history needed): %s" % (pin, listing.stderr.decode().strip())]
    files = {}
    for entry in filter(None, listing.stdout.decode().split("\0")):
        (mode, _, blob), path = entry.split("\t")[0].split(), entry.split("\t")[1]
        if mode != "100644":
            return ["%s at the pin has mode %s, not a plain file" % (path, mode)]
        files[path.removeprefix(MODULE_PATH + "/")] = git(repo, "cat-file", "blob", blob).stdout.decode()
    problems = ["at the pin: " + p for p in module_problems(files)]
    if approve and files != tested:
        problems.append("an approval is open for a module that differs from the one on this branch")
    return problems


def working_module():
    return {p.name: p.read_text(encoding="utf-8") for p in MODULE.iterdir() if not p.name.startswith(".terraform")}


class FluxUnits(unittest.TestCase):
    def setUp(self):
        self.controller, self.proof = unit("tofu-controller"), unit("tofu-controller-proof")
        objects = tree(PROOF)
        self.pin = one(objects, "GitRepository")["spec"]["ref"]["commit"]
        self.approve = one(objects, "Terraform")["spec"]["approvePlan"]

    def test_paths_and_order(self):
        self.assertEqual(ROOT / self.controller["path"], TREE)
        self.assertEqual(ROOT / self.proof["path"], PROOF)
        self.assertIs(self.controller["wait"], True)  # the proof needs the CRD
        self.assertIs(self.proof["wait"], False)  # a plan waiting for approval is not Ready
        self.assertEqual({d["name"] for d in self.proof["dependsOn"]},
                         {"tofu-controller", "external-secrets"})

    def test_nothing_runs_until_the_pin_is_set(self):
        self.assertRegex(self.pin, r"^[0-9a-f]{40}$")
        if self.pin == UNSET:
            self.assertIs(self.proof.get("suspend"), True, "the proof is unsuspended without a source pin")
        if not self.proof.get("suspend"):
            self.assertFalse(self.controller.get("suspend"), "the proof runs without its controller")

    def test_approval_is_empty_or_the_exact_id(self):
        self.assertTrue(approval_ok(self.approve, self.pin), "approvePlan %r for pin %s" % (self.approve, self.pin))

    def test_the_approval_rule_itself(self):
        pin = "0123456789abcdef0123456789abcdef01234567"
        self.assertTrue(approval_ok("plan-main-0123456789", pin))
        for bad in ("auto", "disable", "plan", "plan-main-", "plan-main-0123", "plan-main-0123456789a",
                    "plan-main-ffffffffff", None):
            self.assertFalse(approval_ok(bad, pin), bad)
        self.assertFalse(approval_ok("plan-main-0000000000", UNSET))

    def test_the_module_that_runs_is_a_tested_one(self):
        self.assertEqual(pin_problems(ROOT, self.pin, self.approve, working_module()), [])


class Repository(unittest.TestCase):
    """A throwaway repository, for the rules that read history."""

    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.repo, ignore_errors=True)
        self.run_git("init", "-q")

    def run_git(self, *args):
        done = git(self.repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
                   "-c", "core.autocrlf=false", *args)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.decode().strip()


class ClosedGeneration(Repository):
    """The rule of test_generation_closes_with_the_first_approval, over the life of the unit."""

    def commit(self, flag):
        job = self.repo / JOB_PATH
        job.parent.mkdir(parents=True, exist_ok=True)
        job.write_bytes(("data:\n  provision.sh: |\n    # `yes`, then MAY_GENERATE=no for good\n"
                         "    MAY_GENERATE=%s\n" % flag).encode())
        self.run_git("add", "-A")
        self.run_git("commit", "-q", "--allow-empty", "-m", flag)

    def test_closing_is_one_way(self):
        approval = "plan-main-0123456789"
        self.commit("yes")
        self.assertEqual(generation_problems(self.repo, "", "yes"), [])
        self.assertIn("not closed", generation_problems(self.repo, approval, "yes")[0])
        self.commit("no")  # the approval
        self.assertEqual(generation_problems(self.repo, approval, "no"), [])
        self.assertEqual(generation_problems(self.repo, "", "no"), [])  # cleared as the runbook says
        self.assertIn("stays closed", generation_problems(self.repo, "", "yes")[0])  # an edit not committed yet
        self.run_git("revert", "--no-edit", "HEAD")  # cleared by reverting the whole approval commit
        self.assertIn("MAY_GENERATE=yes", (self.repo / JOB_PATH).read_text(encoding="utf-8"))
        self.assertIn("stays closed", generation_problems(self.repo, "", "yes")[0])

    def test_a_close_that_came_by_a_merge_counts(self):
        self.commit("yes")
        trunk = self.run_git("rev-parse", "--abbrev-ref", "HEAD")
        self.run_git("checkout", "-q", "-b", "approval")
        self.commit("no")
        self.run_git("checkout", "-q", trunk)
        self.run_git("merge", "-q", "--no-ff", "-m", "merge", "approval")
        self.run_git("revert", "--no-edit", "-m", "1", "HEAD")
        self.assertIn("stays closed", generation_problems(self.repo, "", "yes")[0])

    def test_a_clone_without_the_history_proves_nothing(self):
        self.commit("yes")
        self.commit("no")
        self.commit("yes")
        shallow = self.repo / "shallow"
        self.run_git("clone", "-q", "--depth=1", self.repo.as_uri(), str(shallow))
        self.assertIn("full history", generation_problems(shallow, "", "yes")[0])
        self.assertEqual(generation_problems(shallow, "", "no"), [])

    def test_only_yes_and_no(self):
        self.commit("yes")
        for flag in ("", "true", '"yes"', "YES"):
            self.assertIn("neither", generation_problems(self.repo, "", flag)[0])


class PinnedModule(Repository):
    """The rule of test_the_module_that_runs_is_a_tested_one, in a repository of its own: main moves on after the pin."""

    good = 'terraform {\n  required_version = ">= 1.7.0"\n}\n\noutput "proof" {\n  value = "noop"\n}\n'

    def setUp(self):
        super().setUp()
        self.module = self.repo / MODULE_PATH
        self.module.mkdir(parents=True)
        self.pin = self.commit(self.good)

    def commit(self, main_tf, **others):
        for name, text in {"main.tf": main_tf, **{k.replace("_", "."): v for k, v in others.items()}}.items():
            (self.module / name).write_bytes(text.encode())
        self.run_git("add", "-A")
        self.run_git("commit", "-q", "--allow-empty", "-m", "x")
        return self.run_git("rev-parse", "HEAD")

    def problems(self, pin, approve="", tested=None):
        return pin_problems(self.repo, pin, approve, tested or {"main.tf": self.good})

    def test_a_good_pin(self):
        self.assertEqual(self.problems(self.pin), [])
        self.assertEqual(self.problems(self.pin, "plan-main-" + self.pin[:10]), [])
        self.assertEqual(self.problems(UNSET), [])

    def test_a_pin_whose_module_does_something_is_refused_whatever_the_branch_has(self):
        literal = 'value = "noop"'
        self.assertIn(literal, self.good)
        for bad in (self.good + 'resource "terraform_data" "x" {}\n',
                    self.good + '  resource "terraform_data" "x" {}\n',
                    self.good + 'module "x" {\n  source = "./x"\n}\n',
                    self.good + 'data "external" "x" {\n  program = ["sh"]\n}\n',
                    self.good + '/*\n*/ resource "terraform_data" "x" {}\n',
                    self.good.replace(literal, 'value = filebase64("/var/run/secrets/kubernetes.io/serviceaccount/token")'),
                    self.good.replace(literal, 'value = "${path.module}"')):
            self.assertNotEqual(self.problems(self.commit(bad)), [], bad[-120:])
        self.assertNotEqual(self.problems(self.commit(self.good, more_tf="")), [])

    def test_an_approval_needs_the_pin_and_the_branch_to_agree(self):
        moved_on = {"main.tf": self.good.replace('"noop"', '"noop2"')}
        self.assertEqual(module_problems(moved_on), [])
        self.assertEqual(self.problems(self.pin, "", moved_on), [])  # the module may change on main without a new pin
        self.assertNotEqual(self.problems(self.pin, "plan-main-" + self.pin[:10], moved_on), [])

    def test_a_missing_commit_or_directory_is_refused(self):
        self.assertIn("full history", self.problems("1" * 40)[0])
        (self.module / "main.tf").unlink()
        self.run_git("add", "-A")
        self.run_git("commit", "-q", "-m", "x")
        self.assertNotEqual(self.problems(self.run_git("rev-parse", "HEAD")), [])

    def test_ci_has_the_history(self):
        workflow = yaml.safe_load((ROOT / ".gitea/workflows/script-tests.yaml").read_text(encoding="utf-8"))
        checkout, = (s for s in workflow["jobs"]["tests"]["steps"] if s.get("uses", "").startswith("actions/checkout@"))
        self.assertEqual(checkout["with"], {"fetch-depth": 0})


class Controller(unittest.TestCase):
    def setUp(self):
        self.objects = tree(TREE)
        self.values = one(self.objects, "HelmRelease")["spec"]["values"]

    def test_everything_is_pulled_by_digest_through_the_mirror(self):
        chart = one(self.objects, "OCIRepository")["spec"]
        self.assertRegex(chart["ref"]["digest"], r"^sha256:[0-9a-f]{64}$")
        self.assertEqual("v" + chart["ref"]["tag"], VERSION)
        self.assertEqual(one(self.objects, "HelmRelease")["spec"]["chartRef"],
                         {"kind": "OCIRepository", "name": "tofu-controller-chart"})
        used = [chart["url"].removeprefix("oci://")]
        for image in (self.values["image"], self.values["runner"]["image"]):
            # One version for the controller and the runner: upstream supports no other pairing.
            self.assertRegex(image["tag"], "^" + re.escape(VERSION) + r"@sha256:[0-9a-f]{64}$")
            used.append(image["repository"])
        self.assertTrue(all(u.startswith(MIRROR) for u in used), used)
        ghcr, = (r for r in json.loads(_render_config())["extensions"]["sync"]["registries"]
                 if r["urls"] == ["https://ghcr.io"])
        # By exact name. The entry's whole content is pinned in test_registry_zot_sync_allowlist.py.
        self.assertEqual({c["prefix"] for c in ghcr["content"] if c["prefix"].startswith(("flux-iac", "*"))},
                         {u.removeprefix(MIRROR) for u in used})
        self.assertEqual((ghcr["onDemand"], ghcr["tlsVerify"]), (True, True))

    def test_values_keep_the_controller_in_its_namespace(self):
        v = self.values
        self.assertIs(v["watchAllNamespaces"], False)
        self.assertIs(v["allowCrossNamespaceRefs"], False)
        self.assertIs(v["rbac"]["create"], False)
        self.assertIs(v["runner"]["serviceAccount"]["create"], False)
        self.assertEqual(v["runner"]["serviceAccount"]["allowedNamespaces"], [])
        self.assertIs(v["allowBreakTheGlass"], False)
        self.assertIs(v["branchPlanner"]["enabled"], False)
        self.assertIs(v["awsPackage"]["install"], False)
        self.assertEqual(v["eventsAddress"], "")
        self.assertEqual((v["replicaCount"], v["concurrency"]), (1, 1))
        self.assertEqual(set(v["resources"]["limits"]), {"cpu", "memory"})

    def test_it_watches_the_workspace_namespace(self):
        # The chart always renders RUNTIME_NAMESPACE as the pod's own namespace. `test` stops the release, rather than
        # overwriting another variable, if a new chart moves it. extraEnv would render a second variable of that name.
        patches, = (r["kustomize"]["patches"] for r in one(self.objects, "HelmRelease")["spec"]["postRenderers"])
        patch, = patches
        self.assertEqual(patch["target"], {"kind": "Deployment", "name": NS})
        env = "/spec/template/spec/containers/0/env/0"
        self.assertEqual(yaml.safe_load(patch["patch"]), [
            {"op": "test", "path": env + "/name", "value": "RUNTIME_NAMESPACE"},
            {"op": "replace", "path": env, "value": {"name": "RUNTIME_NAMESPACE", "value": WORK}}])
        self.assertNotIn("extraEnv", self.values)
        self.assertEqual(one(self.objects, "HelmRelease")["metadata"]["namespace"], NS)

    def test_authority_is_three_namespaced_roles(self):
        everything = self.objects + tree(PROOF)
        self.assertEqual([o["metadata"]["name"] for o in everything if o["kind"].startswith("ClusterRole")], [])
        roles = {(o["metadata"]["namespace"], o["metadata"]["name"]): o for o in everything if o["kind"] == "Role"}
        bindings = [o for o in everything if o["kind"] == "RoleBinding"]
        self.assertEqual(set(roles), {(NS, "tofu-controller"), (WORK, "tofu-controller"), (WORK, "tf-runner")})
        self.assertEqual(sum(o["kind"] == "Role" for o in everything), 3)
        self.assertEqual({(b["metadata"]["namespace"], b["roleRef"]["kind"], b["roleRef"]["name"]) for b in bindings},
                         {(ns, "Role", name) for ns, name in roles})
        self.assertEqual(len(bindings), 3)
        home = {"tofu-controller": NS, "tf-runner": WORK}  # the namespace of each account
        for b in bindings:
            name = b["roleRef"]["name"]
            self.assertEqual(b["subjects"], [{"kind": "ServiceAccount", "name": name, "namespace": home[name]}])
        for role in roles.values():
            for rule in role["rules"]:
                self.assertNotIn("*", rule["verbs"] + rule["resources"] + rule["apiGroups"])
                self.assertFalse({"impersonate", "bind", "escalate"} & set(rule["verbs"]))
        # Module code can neither approve a plan, start a pod nor mint a token.
        self.assertEqual({r for rule in roles[WORK, "tf-runner"]["rules"] for r in rule["resources"]},
                         {"secrets", "configmaps", "leases"})
        # In its own namespace the controller has a lease and events: nobody reads or writes a Secret there.
        self.assertEqual({r for rule in roles[NS, "tofu-controller"]["rules"] for r in rule["resources"]},
                         {"leases", "events"})

    def test_whoever_can_approve_is_out_of_the_runners_reach(self):
        # The indirect path: `create` on Secrets in a namespace is a token for EVERY ServiceAccount of it (type
        # kubernetes.io/service-account-token). So no account that may patch a Terraform object, start a pod or write
        # another Secret may live where module code may create one.
        everything = self.objects + tree(PROOF)
        roles = {(o["metadata"]["namespace"], o["metadata"]["name"]): o for o in everything if o["kind"] == "Role"}

        def rights(verb, resource):
            return {(b["metadata"]["namespace"], s["namespace"], s["name"]) for b in everything if b["kind"] == "RoleBinding"
                    for s in b["subjects"] for rule in roles[b["metadata"]["namespace"], b["roleRef"]["name"]]["rules"]
                    if verb in rule["verbs"] and resource in rule["resources"]}

        reach = {where for where, _, name in rights("create", "secrets") if name == "tf-runner"}
        self.assertEqual(reach, {WORK})
        for verb, resource in (("patch", "terraforms"), ("create", "pods"), ("delete", "pods")):
            self.assertEqual({(ns, name) for _, ns, name in rights(verb, resource)}, {(NS, "tofu-controller")})
        accounts = {o["metadata"]["name"] for o in everything
                    if o["kind"] == "ServiceAccount" and o["metadata"]["namespace"] in reach}
        self.assertEqual(accounts, {"tf-runner", "tofu-controller-state-eso"})

    def test_the_runner_writes_one_workspace_by_name(self):
        tf = one(tree(PROOF), "Terraform")
        state = "tfstate-default-" + tf["spec"]["backendConfig"]["secretSuffix"]
        plan = "tfplan-default-" + tf["metadata"]["name"]
        lock = "lock-" + state
        named, unnamed = set(), set()
        for rule in one(self.objects, "Role", "tf-runner", WORK)["rules"]:
            for resource in rule["resources"]:
                for verb in rule["verbs"]:
                    names = rule.get("resourceNames")
                    (named if names else unnamed).add((resource, verb, *(names or ())))
        self.assertEqual(named, {("secrets", "update", state), ("secrets", "delete", plan), ("configmaps", "delete", plan),
                                 ("leases", "get", lock), ("leases", "update", lock)})
        # RBAC can narrow neither of these by name. `create` is narrowed by the admission rule; reading is the residual.
        self.assertEqual(unnamed, {(r, v) for r in ("secrets", "configmaps") for v in ("get", "list", "create")}
                         | {("leases", "create")})
        policy = one(self.objects, "ValidatingAdmissionPolicy")
        self.assertEqual(one(self.objects, "ValidatingAdmissionPolicyBinding")["spec"],
                         {"policyName": policy["metadata"]["name"], "validationActions": ["Deny"]})
        self.assertEqual(policy["spec"]["failurePolicy"], "Fail")
        self.assertEqual(policy["spec"]["matchConstraints"], {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": WORK}},
            "resourceRules": [
                {"apiGroups": [""], "apiVersions": ["*"], "operations": ["CREATE"], "resources": ["secrets", "configmaps"]},
                {"apiGroups": ["coordination.k8s.io"], "apiVersions": ["*"], "operations": ["CREATE"],
                 "resources": ["leases"]}]})
        self.assertFalse({"matchConditions", "paramKind"} & set(policy["spec"]))  # nothing that exempts a request
        tokens, names = (re.sub(r"\s+", " ", v["expression"]) for v in policy["spec"]["validations"])
        self.assertEqual(tokens, "request.resource.resource != 'secrets' || !has(object.type) || "
                                 "object.type != 'kubernetes.io/service-account-token'")
        self.assertEqual(names, "request.userInfo.username != 'system:serviceaccount:%s:tf-runner' || "
                                "object.metadata.name in { 'secrets': ['%s', '%s'], 'configmaps': ['%s'], 'leases': ['%s'] }"
                                "[request.resource.resource]" % (WORK, state, plan, plan, lock))

    def test_the_controller_never_updates_a_secret(self):
        # v0.17.0 keeps its CA in memory and creates each runner mTLS Secret once, immutable (mtls/rotator.go).
        verbs = [r["verbs"] for r in one(self.objects, "Role", "tofu-controller", WORK)["rules"] if "secrets" in r["resources"]]
        self.assertEqual(verbs, [["get", "list", "watch", "create", "delete"]])

    def test_namespaces_are_restricted_and_the_state_survives_the_unit(self):
        for name in (NS, WORK):
            meta = one(self.objects, "Namespace", name)["metadata"]
            self.assertEqual(meta["labels"]["pod-security.kubernetes.io/enforce"], "restricted")
        self.assertEqual(sum(o["kind"] == "Namespace" for o in self.objects), 2)
        meta = one(self.objects, "Namespace", WORK)["metadata"]
        self.assertEqual(meta["annotations"]["kustomize.toolkit.fluxcd.io/prune"], "disabled")

    def test_the_workspace_namespace_holds_no_other_secret(self):
        # The runner can LIST the Secrets of this namespace, so what makes one there is a closed list: the ExternalSecret
        # of the passphrase, which the runner is handed anyway. No Certificate: it would bring a key of the estate's CA.
        makers = {"Secret", "ExternalSecret", "Certificate", "HelmRelease", "SealedSecret", "PushSecret"}
        self.assertEqual([(o["kind"], o["metadata"]["name"]) for o in self.objects + tree(PROOF)
                          if o["kind"] in makers and o["metadata"].get("namespace") == WORK],
                         [("ExternalSecret", "tofu-controller-state-encryption")])

    def test_no_workspace_in_the_controller_unit(self):
        self.assertFalse([o for o in self.objects if o["kind"] == "Terraform"])


class Network(unittest.TestCase):
    def setUp(self):
        self.objects = tree(TREE)

    def policy(self, name, namespace=NS):
        return one(self.objects, "NetworkPolicy", name, namespace)["spec"]

    def test_default_deny(self):
        for namespace in (NS, WORK):
            self.assertEqual(self.policy("default-deny", namespace),
                             {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]})

    def test_exact_flows(self):
        def ns(name):
            return {"matchLabels": {"kubernetes.io/metadata.name": name}}

        dns = {"to": [{"namespaceSelector": ns("kube-system"),
                       "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}],
               "ports": [{"port": 53, "protocol": "UDP"}, {"port": 53, "protocol": "TCP"}]}
        controller = self.policy("tofu-controller")
        self.assertEqual(controller["podSelector"]["matchLabels"], CONTROLLER)
        self.assertEqual(controller["policyTypes"], ["Egress"])
        self.assertEqual(controller["egress"], [
            {"to": [{"namespaceSelector": ns("flux-system"),
                     "podSelector": {"matchLabels": {"app": "source-controller"}}}],
             "ports": [{"port": 9090, "protocol": "TCP"}]},
            {"to": [{"namespaceSelector": ns(WORK), "podSelector": {"matchLabels": RUNNER}}],
             "ports": [{"port": 30000, "protocol": "TCP"}]},
            dns])
        runner = self.policy("tf-runner", WORK)
        self.assertEqual(runner["podSelector"]["matchLabels"], RUNNER)
        self.assertEqual(runner["policyTypes"], ["Ingress", "Egress"])
        self.assertEqual(runner["ingress"], [
            {"from": [{"namespaceSelector": ns(NS), "podSelector": {"matchLabels": CONTROLLER}}],
             "ports": [{"port": 30000, "protocol": "TCP"}]}])
        self.assertEqual(runner["egress"], [dns])  # no internet, no Proxmox, no OpenBao
        artifacts = self.policy("allow-tofu-controller-artifacts", "flux-system")
        self.assertEqual(artifacts, {
            "podSelector": {"matchLabels": {"app": "source-controller"}}, "policyTypes": ["Ingress"],
            "ingress": [{"from": [{"namespaceSelector": ns(NS), "podSelector": {"matchLabels": CONTROLLER}}],
                         "ports": [{"port": 9090, "protocol": "TCP"}]}]})
        for namespace, pod in ((NS, CONTROLLER), (WORK, RUNNER)):
            api = one(self.objects, "CiliumNetworkPolicy", namespace=namespace)["spec"]
            self.assertEqual(api, {"endpointSelector": {"matchLabels": pod}, "egress": [
                {"toEntities": ["kube-apiserver"], "toPorts": [{"ports": [
                    {"port": "443", "protocol": "TCP"}, {"port": "6443", "protocol": "TCP"}]}]}]})

    def test_no_other_policy(self):
        # Allow rules add up, so one more policy in either unit would open what the exact flows above deny.
        found = sorted((o["metadata"]["namespace"], o["metadata"]["name"]) for o in self.objects + tree(PROOF)
                       if o["kind"].endswith("NetworkPolicy"))
        self.assertEqual(found, [("flux-system", "allow-tofu-controller-artifacts"), (NS, "default-deny"),
                                 (NS, "kube-apiserver-egress"), (NS, "tofu-controller"), (WORK, "default-deny"),
                                 (WORK, "kube-apiserver-egress"), (WORK, "tf-runner")])


class Proof(unittest.TestCase):
    def setUp(self):
        self.objects = tree(PROOF)

    def test_source_is_merged_main_at_one_commit_without_a_credential(self):
        self.assertEqual(one(self.objects, "GitRepository")["metadata"]["namespace"], WORK)
        spec = one(self.objects, "GitRepository")["spec"]
        sync = one(load(APPS / "clusters/ai/flux-system/gotk-sync.yaml"), "GitRepository")["spec"]
        self.assertEqual(spec["url"], sync["url"])
        self.assertEqual(set(spec["ref"]), {"branch", "commit"})
        self.assertEqual(spec["ref"]["branch"], "main")
        self.assertNotIn("secretRef", spec)
        self.assertEqual(spec["ignore"].split(), ["/*", "!/kubernetes", "/kubernetes/*", "!/kubernetes/infra",
                                                  "/kubernetes/infra/*", "!/kubernetes/infra/tofu-controller-proof"])

    def test_terraform_object(self):
        tf = one(self.objects, "Terraform")
        spec = tf["spec"]
        self.assertEqual((tf["metadata"]["name"], tf["metadata"]["namespace"]), ("noop-proof", WORK))
        # A closed set: no force, destroy, breakTheGlass, varsFrom, vars, writeOutputsToSecret, cliConfigSecretRef, webhooks.
        self.assertIn(spec["suspend"], (True, False))  # always written out: it is the durable stop (runbook, "Stop it")
        self.assertEqual(set(spec), {"approvePlan", "suspend", "interval", "retryInterval", "sourceRef", "path", "storeReadablePlan",
                                     "destroyResourcesOnDeletion", "backendConfig", "serviceAccountName",
                                     "runnerPodTemplate"})
        self.assertEqual(ROOT / spec["path"], MODULE)
        self.assertEqual(spec["sourceRef"], {"kind": "GitRepository", "name": "noop-proof"})
        self.assertEqual(spec["storeReadablePlan"], "human")
        self.assertIs(spec["destroyResourcesOnDeletion"], False)
        self.assertEqual(spec["backendConfig"], {"inClusterConfig": True, "secretSuffix": "noop-proof"})
        self.assertEqual(spec["serviceAccountName"], "tf-runner")
        pod = spec["runnerPodTemplate"]["spec"]
        self.assertEqual(set(pod), {"env", "resources"})  # no image, volume or securityContext override
        self.assertEqual(set(pod["resources"]["limits"]), {"cpu", "memory"})
        self.assertEqual(pod["env"], [{"name": "TF_ENCRYPTION", "valueFrom": {"secretKeyRef": {
            "name": "tofu-controller-state-encryption", "key": "TF_ENCRYPTION", "optional": False}}}])

    def test_the_module_can_touch_nothing(self):
        self.assertEqual(ROOT / MODULE_PATH, MODULE)
        self.assertEqual(module_problems(working_module()), [])

    def test_this_is_the_only_workspace_and_never_a_control_plane(self):
        # A new workspace is a review decision. The root module (kubernetes/infra) is the Talos control planes: a
        # controller that runs on the cluster must not be able to plan the machines the cluster runs on.
        found = []
        for path in sorted((ROOT / "kubernetes").rglob("*.yaml")):
            text = path.read_text(encoding="utf-8")
            if re.search(r"^\s*-?\s*kind:\s*[\"']?Terraform\b", text, re.M):
                found += [(d["metadata"]["namespace"], d["metadata"]["name"], d["spec"]["path"])
                          for d in load(path) if d.get("kind") == "Terraform"]
        self.assertEqual(found, [(WORK, "noop-proof", "./kubernetes/infra/tofu-controller-proof")])

    def test_no_provider_credential(self):
        for directory in (TREE, PROOF, MODULE):
            for path in directory.iterdir():
                if path.is_file():
                    code = "\n".join(line.split("#", 1)[0] for line in path.read_text(encoding="utf-8").splitlines())
                    self.assertNotRegex(code.lower(), r"proxmox|pve_|api_token|cloudflare|talos", path.name)
        self.assertFalse([o for o in self.objects + tree(TREE) if o["kind"] == "Secret"])


class StateEncryption(unittest.TestCase):
    def setUp(self):
        self.objects = tree(PROOF)
        self.script = one(self.objects, "ConfigMap", SCRIPT)["data"]["provision.sh"]

    def test_generation_closes_with_the_first_approval(self):
        flag, = re.findall(r"^MAY_GENERATE=(.*)$", self.script, re.M)
        approve = one(self.objects, "Terraform")["spec"]["approvePlan"]
        self.assertEqual(ROOT / JOB_PATH, PROOF / "openbao-provision-job.yaml")
        self.assertEqual(generation_problems(ROOT, approve, flag), [])

    def test_the_ca_is_the_public_root_and_no_key_comes_with_it(self):
        ca = one(self.objects, "ConfigMap", "openbao-ca")
        self.assertEqual(ca["metadata"]["namespace"], WORK)
        self.assertEqual(ca["data"], {"ca.crt": ROOT_CA.read_text(encoding="utf-8")})

    def test_delivery(self):
        for kind in ("ServiceAccount", "SecretStore", "ExternalSecret"):
            self.assertEqual(one(self.objects, kind)["metadata"]["namespace"], WORK)
        sa = one(self.objects, "ServiceAccount")
        self.assertIs(sa["automountServiceAccountToken"], False)
        store, secret = one(self.objects, "SecretStore"), one(self.objects, "ExternalSecret")
        vault = store["spec"]["provider"]["vault"]
        self.assertEqual((vault["path"], vault["version"]), ("af", "v2"))
        self.assertEqual(vault["caProvider"], {"type": "ConfigMap", "name": "openbao-ca", "key": "ca.crt"})
        self.assertEqual(vault["auth"]["kubernetes"], {"mountPath": "kubernetes", "role": "af-app-tofu-controller-state",
                                                       "serviceAccountRef": {"name": sa["metadata"]["name"]}})
        spec = secret["spec"]
        self.assertEqual(spec["secretStoreRef"], {"name": store["metadata"]["name"], "kind": "SecretStore"})
        self.assertEqual(spec["data"], [{"secretKey": "passphrase", "remoteRef": {
            "key": "tofu-controller/state-encryption", "property": "passphrase"}}])
        template = spec["target"]["template"]
        self.assertEqual(template["mergePolicy"], "Replace")
        self.assertEqual(template["metadata"]["labels"]["velero.io/exclude-from-backup"], "true")
        body = template["data"]["TF_ENCRYPTION"]
        self.assertTrue(body.startswith('{{- if not (regexMatch "^[0-9a-f]{64}$" .passphrase) }}{{ fail '))
        for block in ("state", "plan"):
            self.assertRegex(body, r"%s \{\n  method   = method\.aes_gcm\.openbao\n  enforced = true\n\}" % block)
        self.assertNotIn("unencrypted", body)
        self.assertNotIn("fallback", body)

    def test_job(self):
        job = one(self.objects, "Job")
        self.assertEqual(job["metadata"]["namespace"], "openbao")
        self.assertEqual(job["metadata"]["annotations"]["kustomize.toolkit.fluxcd.io/force"], "enabled")
        pod = job["spec"]["template"]["spec"]
        self.assertIs(pod["automountServiceAccountToken"], False)
        self.assertEqual(pod["volumes"][1]["configMap"]["name"], SCRIPT)
        sibling = load(APPS / "infrastructure/security/openbao/router-sessions-provision-job.yaml")[1]
        mine, = pod["containers"]
        theirs, = sibling["spec"]["template"]["spec"]["containers"]
        for key in ("image", "command", "env", "resources", "securityContext", "volumeMounts"):
            self.assertEqual(mine[key], theirs[key], key)

    def test_policy_is_one_read(self):
        policies = re.findall(r'bao policy write (\S+) - <<\'EOF\'\n(.*?)\nEOF', self.script, re.S)
        grant = 'path "af/data/tofu-controller/state-encryption" { capabilities = ["read"] }'
        self.assertEqual(policies, [('"$name"', grant)])
        self.assertIn("DESIRED='" + grant.replace(" ", "") + "'", self.script)


STUB = r'''#!%s
"""Stand-in `bao`: one JSON file is the vault. Exit 2 = error, like the CLI."""
import json, os, sys

state_file, log = os.environ["STUB_BAO_STATE"], os.environ["STUB_BAO_LOG"]
argv = sys.argv[1:]
with open(log, "a") as fh:
    fh.write(json.dumps(argv) + "\n")
with open(state_file) as fh:
    S = json.load(fh)


def die(message):
    sys.stderr.write(message + "\n")
    sys.exit(2)


def save():
    with open(state_file, "w") as fh:
        json.dump(S, fh)


args = [a for a in argv if not a.startswith("-") or a == "-"]
if args[:2] == ["token", "lookup"]:
    print("ok")
elif args[:2] == ["policy", "list"]:
    print(json.dumps(sorted(S["policies"]), indent=2))
elif args[:2] == ["policy", "read"]:
    print(S["policies"][args[2]]) if args[2] in S["policies"] else die("no policy")
elif args[:2] == ["policy", "write"] and args[3] == "-":
    S["policies"][args[2]] = sys.stdin.read()
    save()
elif args[0] == "write":
    role = S["roles"].setdefault(args[1], {})  # an update keeps omitted fields
    role.update(a.split("=", 1) for a in args[2:])
    save()
elif args[0] == "read":
    field, = (a.split("=", 1)[1] for a in argv if a.startswith("-field="))
    value = S["roles"][args[1]].get(field, "")
    listed = field in ("token_policies", "bound_service_account_names", "bound_service_account_namespaces")
    sys.stdout.write("[%%s]" %% value.replace(",", " ") if listed else value)
elif args[:2] == ["kv", "get"] and "-mount=af" in argv:
    doc = S["kv"].get(args[2])
    if doc is None:
        die("No value found")
    print(json.dumps({"data": {"data": doc["data"]}} if doc["data"] else {"data": None}, indent=2))
elif args[:2] == ["kv", "put"] and "-mount=af" in argv and "-cas=0" in argv:
    if args[2] in S["kv"]:
        die("check-and-set parameter did not match the current version")
    field, value = args[3].split("=", 1)
    S["kv"][args[2]] = {"data": {field: sys.stdin.read() if value == "-" else value}}
    save()
else:
    die("stand-in: unexpected call %%r" %% (argv,))
'''

NAME = "af-app-tofu-controller-state"
ROLE = "auth/kubernetes/role/" + NAME
DOC = "tofu-controller/state-encryption"


def require_stub_first(env, stub):
    """Abort unless `bao` resolves to the stand-in in exactly the environment the script will run in."""
    found = subprocess.run(["sh", "-c", "command -v bao"], env=env, capture_output=True, text=True).stdout.strip()
    if found != str(stub):
        raise RuntimeError("ABORT: the first `bao` on PATH is %r, not the stand-in" % found)


@unittest.skipIf(os.name == "nt", "needs a POSIX sh; CI and WSL run it")
class ProvisionScript(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.work)
        (self.work / "bin").mkdir()
        self.stub = self.work / "bin/bao"
        self.stub.write_text(STUB % sys.executable, encoding="utf-8")
        self.stub.chmod(0o755)
        self.state, self.log = self.work / "vault.json", self.work / "argv.log"
        self.write({"policies": {"default": ""}, "roles": {}, "kv": {}})
        self.generation("yes")  # both settings are tested whichever one is committed
        # Built from nothing: no BAO_* or VAULT_* of the caller reaches the script.
        self.env = {"PATH": "%s:/usr/bin:/bin" % (self.work / "bin"), "BAO_ADDR": "http://127.0.0.1:1",
                    "STUB_BAO_STATE": str(self.state), "STUB_BAO_LOG": str(self.log)}
        require_stub_first(self.env, self.stub)

    def generation(self, flag):
        script, n = re.subn(r"^MAY_GENERATE=.*$", "MAY_GENERATE=" + flag,
                            one(tree(PROOF), "ConfigMap", SCRIPT)["data"]["provision.sh"], flags=re.M)
        self.assertEqual(n, 1)
        (self.work / "provision.sh").write_text(script, encoding="utf-8")

    def write(self, vault):
        self.state.write_text(json.dumps(vault), encoding="utf-8")

    def vault(self):
        return json.loads(self.state.read_text(encoding="utf-8"))

    def run_script(self, ok=True):
        done = subprocess.run(["sh", str(self.work / "provision.sh")], env=self.env, capture_output=True, text=True,
                              timeout=60)
        self.assertEqual(done.returncode == 0, ok, done.stdout + done.stderr)
        return done.stdout + done.stderr

    def test_the_guard_aborts_without_the_stand_in(self):
        with self.assertRaisesRegex(RuntimeError, "ABORT"):
            require_stub_first(dict(self.env, PATH="/usr/bin:/bin"), self.stub)

    def test_first_run_then_again(self):
        output = self.run_script()
        vault = self.vault()
        self.assertEqual(vault["policies"][NAME].strip(),
                         'path "af/data/%s" { capabilities = ["read"] }' % DOC)
        self.assertEqual(vault["roles"], {ROLE: {
            "bound_service_account_names": "tofu-controller-state-eso", "bound_service_account_namespaces": WORK,
            "bound_service_account_namespace_selector": "", "audience": "", "token_bound_cidrs": "",
            "token_policies": NAME, "token_ttl": "1h", "alias_name_source": "serviceaccount_uid"}})
        self.assertEqual(list(vault["kv"]), [DOC])
        passphrase = vault["kv"][DOC]["data"]["passphrase"]
        self.assertRegex(passphrase, r"^[0-9a-f]{64}$")
        output += self.run_script()
        self.assertEqual(self.vault(), vault)  # idempotent, and the passphrase is never rewritten
        self.assertNotIn(passphrase, output)
        self.assertNotIn(passphrase, self.log.read_text(encoding="utf-8"))

    def test_role_drift_is_cleared(self):
        self.run_script()
        vault = self.vault()
        vault["roles"][ROLE].update(bound_service_account_names="tofu-controller-state-eso,other",
                                    bound_service_account_namespace_selector="{}", token_policies=NAME + ",root")
        self.write(vault)
        self.run_script()
        role = self.vault()["roles"][ROLE]
        self.assertEqual((role["bound_service_account_names"], role["bound_service_account_namespace_selector"],
                          role["token_policies"]), ("tofu-controller-state-eso", "", NAME))

    def test_a_policy_changed_by_hand_is_refused(self):
        vault = self.vault()
        vault["policies"][NAME] = 'path "af/*" { capabilities = ["read"] }'
        self.write(vault)
        self.assertIn("REFUSING", self.run_script(ok=False))
        self.assertEqual(self.vault(), vault)

    def test_a_deleted_passphrase_is_not_replaced(self):
        vault = self.vault()
        vault["kv"][DOC] = {"data": None}
        self.write(vault)
        self.assertIn("operator action needed", self.run_script(ok=False))
        self.assertEqual(self.vault()["kv"], vault["kv"])

    def test_after_the_first_apply_a_wiped_vault_gets_no_new_passphrase(self):
        # The rendered Secret in the cluster is then the last copy of the old one, and it stays only while this fails.
        self.run_script()
        kept = self.vault()
        self.generation("no")
        self.run_script()
        self.assertEqual(self.vault(), kept)  # with the document in place it is a normal run
        self.write({"policies": {"default": ""}, "roles": {}, "kv": {}})
        self.assertIn("generation is closed", self.run_script(ok=False))
        self.assertEqual(self.vault()["kv"], {})
        self.assertEqual(self.vault()["roles"], kept["roles"])  # delivery works as soon as the old value is back


if __name__ == "__main__":
    unittest.main()
