"""The admission guards of the Relay agent VM applier (kubernetes/apps/relay-agent-guards).

Offline, in five parts:
  Guards      the policies fail closed, deny, and see every namespace, Flux unit, workload and account of the four trees;
  Order       no namespace, credential store or token role of this work comes before the guards;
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
import functools
import posixpath
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "scripts/tests"))
import relay_agent_forge_key as sample  # noqa: E402
import relay_agent_guards as guards  # noqa: E402
import relay_agent_source as source  # noqa: E402

CLUSTER = "kubernetes/apps/clusters/ai/"
FIRST = "relay-agent-guards"
BRINGS_SOURCE = "relay-agent-source"  # the one unit that reads what nobody has signed: it brings the source of the others
SOURCE_TREE = f"kubernetes/apps/{BRINGS_SOURCE}"
VERIFIED = {"kind": "GitRepository", "name": "relay-agent-verified"}
NAMESPACED = ("never", "workloads", "objects", "tokens")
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


class Guards(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        docs = [doc for rel in (guards.GUARDS, guards.ESTATE) for doc in yaml.safe_load_all(read(rel)) if doc]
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

    def test_every_guard_fails_closed_and_denies_without_exception(self):
        self.assertEqual(set(self.policies), {*NAMESPACED, "stores", "units", "source", *OUTSIDE})
        self.assertEqual(yaml.safe_load(read(posixpath.dirname(guards.GUARDS) + "/kustomization.yaml"))["resources"],
                         [posixpath.basename(rel) for rel in (guards.GUARDS, guards.ESTATE)])
        self.assertEqual(self.count, 2 * len(self.policies))
        self.assertEqual({spec["failurePolicy"] for spec in self.policies.values()}, {"Fail"})
        self.assertFalse([p for p, spec in self.policies.items() if "matchConditions" in spec or "paramKind" in spec])
        self.assertEqual(sorted(self.bindings, key=str), sorted(
            ({"policyName": f"relay-agent-guard-{name}", "validationActions": ["Deny"]} for name in self.policies), key=str))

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

class Admission(unittest.TestCase):
    """Every admission object of this work: the guards, and the rules that the trees bring."""

    @classmethod
    def setUpClass(cls):
        cls.docs = [doc for rel in (guards.GUARDS, guards.ESTATE) for doc in yaml.safe_load_all(read(rel)) if doc] + [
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
        are copies of ADR 0052's own (scripts/relay_agent_site.py) and go with the controllers."""
        def word(doc):
            return doc["metadata"].get("annotations", {}).get("kustomize.toolkit.fluxcd.io/prune")
        state = {doc["metadata"]["name"]: word(doc) for _, doc in tree_objects()
                 if doc["kind"] == "Namespace" and doc["metadata"]["name"] in ("relay-agent-sdn", "relay-agent-vm", "relay-agent-release")}
        stage = set(state.values())
        self.assertEqual((len(state), len(stage)), (3, 1), state)
        self.assertEqual({f"{doc['kind']} {doc['metadata']['name']}": word(doc) for doc in self.docs
                          if {word(doc)} != stage and not doc["metadata"]["name"].endswith("-creates")}, {})


class Order(unittest.TestCase):
    def test_every_unit_waits_for_the_guards(self):
        found = {name: unit["spec"] for name, unit in units().items()}

        def before(name, seen=()):
            needs = {d["name"] for d in found[name].get("dependsOn", [])} & set(found)
            return needs.union(*(before(n) for n in needs)) if needs else set()

        for name in set(found) - {FIRST, BRINGS_SOURCE}:
            self.assertIn(FIRST, before(name), f"{name} may start before the guards")
        self.assertEqual(before(FIRST), set())
        guard = found[FIRST]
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
        self.assertEqual(self.object["spec"], {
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
OWN = tuple(tree + "/" for tree in (*guards.TREES, posixpath.dirname(guards.GUARDS), SOURCE_TREE))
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
        "estate-provision-job.yaml", "home-net-unifi-provision-job.yaml", "raft-snapshot-provision-job.yaml", "raft-snapshot.yaml",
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
FLUX_PATCHES = CLUSTER + "flux-system/kustomization.yaml"
FLUX_COMPONENTS = CLUSTER + "flux-system/gotk-components.yaml"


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
            yield from walk(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from walk(inner)
    elif isinstance(value, str) and re.search(r"apiVersion|[\r\n\x85\u2028\u2029{\[]", value):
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
                    if path.startswith(OWN) or (path.startswith(CLUSTER) and not name.startswith(CLUSTER)):
                        out.append(f"{name}: builds from {target}")
                    elif not (REPO / path).is_dir() and not (
                            target.lower().endswith((".yaml", ".yml", ".json")) and (REPO / path.rstrip("/")).is_file()):
                        out.append(f"{name}: builds from {target}, which is no directory and no YAML file of this repository")
    return out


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
                ("operations on something else", "x.yaml", "- {op: replace, path: /spec/replicas, value: 1}\n"),
                ("an operation that only compares", "x.yaml", "- {op: test, path: /roleRef/name, value: x}\n"),
                ("a Role for one Secret of OpenBao", "x.yaml", "apiVersion: a/v1\nkind: Role\nmetadata: {name: x, namespace: openbao}\n"
                 "rules: [{apiGroups: [''], resources: [secrets], resourceNames: [x], verbs: [get]}, {apiGroups: [''], resources: [secrets], verbs: [create]}]\n"),
                ("another store of the same kind", "x.yaml", "apiVersion: external-secrets.io/v1\nkind: SecretStore\nmetadata: {name: external-secrets, namespace: y}\n")):
            with self.subTest(title):
                self.assertEqual(problems(name, raw), [])


if __name__ == "__main__":
    unittest.main()
