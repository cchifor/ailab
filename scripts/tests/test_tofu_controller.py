"""The in-cluster pull applier (ADR 0052): every condition the ADR states about the manifests, the no-op proof
module, and the OpenBao provision script run against a STAND-IN `bao`. No cluster, no vault, no network.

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
NS = "tofu-controller"
MIRROR = "registry.chifor.me/"
VERSION = "v0.17.0"
UNSET = "0" * 40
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
                         {"tofu-controller", "external-secrets", "cert-manager-config"})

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

    def test_authority_is_two_namespaced_roles(self):
        everything = self.objects + tree(PROOF)
        self.assertEqual([o["metadata"]["name"] for o in everything if o["kind"].startswith("ClusterRole")], [])
        roles = {o["metadata"]["name"]: o for o in everything if o["kind"] == "Role"}
        bindings = [o for o in everything if o["kind"] == "RoleBinding"]
        self.assertEqual(set(roles), {"tofu-controller", "tf-runner"})
        for o in list(roles.values()) + bindings:
            self.assertEqual(o["metadata"]["namespace"], NS)
        for b in bindings:
            self.assertEqual(b["roleRef"]["kind"], "Role")
            self.assertEqual(b["subjects"], [{"kind": "ServiceAccount", "name": b["roleRef"]["name"], "namespace": NS}])
        self.assertEqual(len(bindings), 2)
        for role in roles.values():
            for rule in role["rules"]:
                self.assertNotIn("*", rule["verbs"] + rule["resources"] + rule["apiGroups"])
                self.assertFalse({"impersonate", "bind", "escalate"} & set(rule["verbs"]))
        # Module code can neither approve a plan, start a pod nor mint a token.
        self.assertEqual({r for rule in roles["tf-runner"]["rules"] for r in rule["resources"]},
                         {"secrets", "configmaps", "leases"})

    def test_namespace_is_restricted_and_survives_the_unit(self):
        meta = one(self.objects, "Namespace")["metadata"]
        self.assertEqual(meta["name"], NS)
        self.assertEqual(meta["labels"]["pod-security.kubernetes.io/enforce"], "restricted")
        self.assertEqual(meta["annotations"]["kustomize.toolkit.fluxcd.io/prune"], "disabled")

    def test_no_workspace_in_the_controller_unit(self):
        self.assertFalse([o for o in self.objects if o["kind"] == "Terraform"])


class Network(unittest.TestCase):
    def setUp(self):
        self.objects = tree(TREE)

    def policy(self, name, namespace=NS):
        return one(self.objects, "NetworkPolicy", name, namespace)["spec"]

    def test_default_deny(self):
        self.assertEqual(self.policy("default-deny"), {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]})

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
            {"to": [{"podSelector": {"matchLabels": RUNNER}}], "ports": [{"port": 30000, "protocol": "TCP"}]},
            dns])
        runner = self.policy("tf-runner")
        self.assertEqual(runner["podSelector"]["matchLabels"], RUNNER)
        self.assertEqual(runner["ingress"], [{"from": [{"podSelector": {"matchLabels": CONTROLLER}}],
                                              "ports": [{"port": 30000, "protocol": "TCP"}]}])
        self.assertEqual(runner["egress"], [dns])  # no internet, no Proxmox, no OpenBao
        artifacts = self.policy("allow-tofu-controller-artifacts", "flux-system")
        self.assertEqual(artifacts, {
            "podSelector": {"matchLabels": {"app": "source-controller"}}, "policyTypes": ["Ingress"],
            "ingress": [{"from": [{"namespaceSelector": ns(NS), "podSelector": {"matchLabels": CONTROLLER}}],
                         "ports": [{"port": 9090, "protocol": "TCP"}]}]})
        api = one(self.objects, "CiliumNetworkPolicy")["spec"]
        self.assertEqual(api["egress"], [{"toEntities": ["kube-apiserver"], "toPorts": [{"ports": [
            {"port": "443", "protocol": "TCP"}, {"port": "6443", "protocol": "TCP"}]}]}])
        self.assertNotIn("ingress", api)

    def test_no_other_policy(self):
        # Allow rules add up, so one more policy in either unit would open what the exact flows above deny.
        found = sorted(o["metadata"]["name"] for o in self.objects + tree(PROOF) if o["kind"].endswith("NetworkPolicy"))
        self.assertEqual(found, ["allow-tofu-controller-artifacts", "default-deny", "kube-apiserver-egress",
                                 "tf-runner", "tofu-controller"])


class Proof(unittest.TestCase):
    def setUp(self):
        self.objects = tree(PROOF)

    def test_source_is_merged_main_at_one_commit_without_a_credential(self):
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
        self.assertEqual((tf["metadata"]["name"], tf["metadata"]["namespace"]), ("noop-proof", NS))
        # A closed set: no force, destroy, breakTheGlass, varsFrom, vars, writeOutputsToSecret, cliConfigSecretRef, webhooks.
        self.assertEqual(set(spec), {"approvePlan", "interval", "retryInterval", "sourceRef", "path", "storeReadablePlan",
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
        self.assertEqual([p.name for p in MODULE.iterdir() if not p.name.startswith(".terraform")], ["main.tf"])
        code = "\n".join(line.split("#", 1)[0] for line in (MODULE / "main.tf").read_text(encoding="utf-8").splitlines())
        self.assertEqual(re.findall(r"^(\w+)", code, re.M), ["terraform", "output"])
        self.assertNotRegex(code, r"required_providers|backend|provisioner|file\(|templatefile|http")

    def test_this_is_the_only_workspace_and_never_a_control_plane(self):
        # A new workspace is a review decision. The root module (kubernetes/infra) is the Talos control planes: a
        # controller that runs on the cluster must not be able to plan the machines the cluster runs on.
        found = []
        for path in sorted((ROOT / "kubernetes").rglob("*.yaml")):
            text = path.read_text(encoding="utf-8")
            if re.search(r"^\s*-?\s*kind:\s*[\"']?Terraform\b", text, re.M):
                found += [(d["metadata"]["namespace"], d["metadata"]["name"], d["spec"]["path"])
                          for d in load(path) if d.get("kind") == "Terraform"]
        self.assertEqual(found, [(NS, "noop-proof", "./kubernetes/infra/tofu-controller-proof")])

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
        self.script = one(self.objects, "ConfigMap")["data"]["provision.sh"]

    def test_delivery(self):
        sa = one(self.objects, "ServiceAccount")
        self.assertIs(sa["automountServiceAccountToken"], False)
        store, secret = one(self.objects, "SecretStore"), one(self.objects, "ExternalSecret")
        vault = store["spec"]["provider"]["vault"]
        self.assertEqual((vault["path"], vault["version"]), ("af", "v2"))
        self.assertEqual(vault["caProvider"]["name"], one(self.objects, "Certificate")["spec"]["secretName"])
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
        self.assertEqual(pod["volumes"][1]["configMap"]["name"], one(self.objects, "ConfigMap")["metadata"]["name"])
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
        script = self.work / "provision.sh"
        script.write_text(one(tree(PROOF), "ConfigMap")["data"]["provision.sh"], encoding="utf-8")
        # Built from nothing: no BAO_* or VAULT_* of the caller reaches the script.
        self.env = {"PATH": "%s:/usr/bin:/bin" % (self.work / "bin"), "BAO_ADDR": "http://127.0.0.1:1",
                    "STUB_BAO_STATE": str(self.state), "STUB_BAO_LOG": str(self.log)}
        require_stub_first(self.env, self.stub)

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
            "bound_service_account_names": "tofu-controller-state-eso", "bound_service_account_namespaces": NS,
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


if __name__ == "__main__":
    unittest.main()
