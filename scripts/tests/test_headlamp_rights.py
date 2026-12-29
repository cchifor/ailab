"""What Headlamp may read (kubernetes/apps/apps/headlamp/rbac.yaml), and that nobody else reads every Secret (relay#1051).

Headlamp answers with the rights of its own ServiceAccount, so all of this is about that one account. Offline; it sees this
repository's manifests, not what a chart renders.

Run: python -m unittest scripts.tests.test_headlamp_rights
"""
import functools
import json
import pathlib
import re
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
READS = {"get", "list", "watch", "*"}
READ_ONLY = READS - {"*"}
WAYS_IN = {"proxy", "exec", "attach", "portforward", "ephemeralcontainers", "token"}
# The bindings that test_nobody_new_reads_every_secret expects. A new one is a decision.
KNOWN = {"cluster-reconciler-flux-system", "crd-controller-flux-system"}
# Who the account is to the API server, besides its own name.
ITS_GROUPS = {"system:serviceaccounts", "system:serviceaccounts:headlamp", "system:authenticated"}
# Kinds that can hold a value and not only the name of a Secret (read in the definitions of the versions this repository pins).
# Headlamp gets none of them, so a group that has one is listed by resource. Others that can are shown all the same (rbac.yaml),
# and value_in() below looks at them.
HOLD_A_VALUE = {
    "": {"secrets"},
    "aquasecurity.github.io": {"exposedsecretreports"},
    "cilium.io": {"ciliumclusterwideenvoyconfigs", "ciliumenvoyconfigs"},
    "external-secrets.io": {"clusterexternalsecrets", "clusterpushsecrets", "clustersecretstores", "pushsecrets"},
    "gateway.envoyproxy.io": {"envoypatchpolicies"},
    "generators.external-secrets.io": {"clustergenerators", "fakes", "generatorstates", "vaultdynamicsecrets", "webhooks"},
    "internal.kro.run": {"graphrevisions"},
    "kro.run": {"resourcegraphdefinitions"},
    "kyverno.io": {"updaterequests"},  # another repository installs Kyverno, so this one is not from a pinned version
    "metallb.io": {"bgppeers"},
    "tailscale.com": {"proxyclasses", "recorders"},
    "trident.qnap.io": {"tridentbackends", "tridenttransactions", "tridentvolumes"},  # read in NetApp's Trident, which QNAP's is made from
    "velero.io": {"downloadrequests"},
}
# Kinds in the manifests that Headlamp does not show, on purpose. Any other one has to be in the role.
LEFT_OUT = {
    ("", "Secret"),
    ("generators.external-secrets.io", "VaultDynamicSecret"),  # its parameters take anything
    ("infra.contrib.fluxcd.io", "Terraform"),  # the OpenTofu applier's own, see rbac.yaml
    ("kustomize.config.k8s.io", "Component"), ("kustomize.config.k8s.io", "Kustomization"),  # files for kustomize, no objects
}


@functools.lru_cache(maxsize=None)
def manifests():
    return [path.read_text(encoding="utf-8") for path in sorted((ROOT / "kubernetes").rglob("*.yaml"))]


def objects(texts=None):
    """The roles and their bindings, of the cluster and of a namespace."""
    for text in manifests() if texts is None else texts:
        if "Role" in text:
            for doc in yaml.load_all(text, Loader=LOADER):
                for one in (doc.get("items") or [doc]) if isinstance(doc, dict) else []:  # a List holds them in its items
                    if isinstance(one, dict) and one.get("kind") in ("ClusterRole", "ClusterRoleBinding", "Role", "RoleBinding"):
                        yield one


def kinds():
    """(API group, kind) of every object in the manifests."""
    found = set()
    for text in manifests():
        for doc in text.split("\n---"):
            said = {key: value.partition("#")[0].strip(" '\"") for key, _, value in (
                line.partition(":") for line in doc.splitlines() if line.startswith(("apiVersion:", "kind:")))}
            if len(said) == 2:
                found.add((said["apiVersion"].rpartition("/")[0], said["kind"]))
    return found


def resource(kind):
    name = kind.lower()
    return name[:-1] + "ies" if name[-1] == "y" and name[-2] not in "aeiou" else name + "es" if name.endswith("ss") else name.removesuffix("s") + "s"


def reads_secrets(rule):
    return bool({"", "*"} & set(rule.get("apiGroups") or []) and {"secrets", "*"} & set(rule.get("resources") or [])
                and READS & set(rule.get("verbs") or []) and not rule.get("resourceNames"))


def is_headlamp(subject):
    kind, name = subject.get("kind"), subject.get("name")
    return (kind == "ServiceAccount" and name == "headlamp" and subject.get("namespace", "headlamp") == "headlamp"
            or kind == "User" and name == "system:serviceaccount:headlamp:headlamp" or kind == "Group" and name in ITS_GROUPS)


def rules_of(found):
    """The rules of each role. Several documents of one name add up: a patch beside its role, or one name in two folders whose
    namespace kustomize sets. A role that is put together from others has a rule None: the API server fills it."""
    rules = {}
    for d in found:
        if d["kind"] in ("ClusterRole", "Role"):
            where = d["metadata"].get("namespace") if d["kind"] == "Role" else None
            rules.setdefault((d["kind"], where, d["metadata"]["name"]), []).extend(
                (d.get("rules") or []) + [None] * ("aggregationRule" in d))
    return rules


def rights(found):
    """(role, rule) of everything that is bound to Headlamp's account, in the cluster or in one namespace. The rule is None
    where the role has none in this repository: cluster-admin, admin, edit, or one that is put together from others."""
    rules, out = rules_of(found), []
    for d in found:
        if d["kind"] in ("ClusterRoleBinding", "RoleBinding") and any(is_headlamp(s) for s in d.get("subjects") or []):
            ref = d["roleRef"]
            where = d["metadata"].get("namespace") if ref["kind"] == "Role" else None
            out += [(ref["name"], rule) for rule in rules.get((ref["kind"], where, ref["name"])) or [None]]
    return out


def refused(role, rule):
    """Why Headlamp's account may not have this rule, or nothing. A rule with resourceNames counts like one without: one Secret
    by its name is a Secret."""
    if rule is None:
        return "the rules of this role are not in this repository"
    verbs, groups, resources = (set(rule.get(key) or []) for key in ("verbs", "apiGroups", "resources"))
    if rule.get("nonResourceURLs"):
        return "" if verbs == {"get"} else "more than GET on a path"
    if not verbs <= READ_ONLY:
        return "a right to write"
    if "*" in groups:
        return "every API group"
    if "" in groups and "*" in resources:
        return "every resource of the core group: Secrets, and pods/exec and nodes/proxy too"
    if {name.partition("/")[2] for name in resources} & WAYS_IN:
        return "a way into a pod or a node"
    held = {f"{group}/{name}" for group in groups & set(HOLD_A_VALUE) for name in resources & (HOLD_A_VALUE[group] | {"*"})}
    return f"a value can be read in {', '.join(sorted(held))}" if held else ""


def faults(found):
    return [f"{role}: {why}: {rule}" for role, rule in rights(found) for why in [refused(role, rule)] if why]


# A text that names one of the kinds of value_in(), also where it stands in quotes inside another text.
NAMES_ONE = re.compile(r"""kind[\\"']*\s*:\s*[\\"']*((Cluster)?SecretStore|(Cluster)?(External|Push)Secret|(Cluster)?Policy|(Namespaced)?GeneratingPolicy|Provider)\b""")
# The keys of a Secret that a template of External Secrets may write as they stand. Any other key is filled from the store.
PLAIN_KEYS = {"username"}
# A name that says that its value is a credential. Not one that only ends in "secret": in this repository that is the name of a Secret.
CREDENTIAL = re.compile(r"(pass(word|wd|phrase)?|token|(api|access|private)[_-]?key|(client|initiator|target)[_-]?secret|credentials?|authorization|dsn)$", re.I)
NO_CREDENTIAL = set()  # names that say so and are none
FILLED_LATER = re.compile(r"\{\{|^\$[({]|^ENC\[")  # by a template, by kubelet or Flux, by SOPS


def inside(value):
    """Every mapping in a value: the items of a List, what a chart takes as values, and the YAML or JSON of a text that names
    one of the kinds: a file with one document or more, or a text inside an object."""
    if isinstance(value, str) and NAMES_ONE.search(value):
        try:
            value = [doc for doc in yaml.load_all(value, Loader=LOADER) if isinstance(doc, (dict, list))]
        except yaml.YAMLError:
            yield {"unreadable": True}
    if isinstance(value, dict):
        yield value
        value = list(value.values())
    for one in value if isinstance(value, list) else []:
        yield from inside(one)


@functools.lru_cache(maxsize=None)
def shown_whole():
    """The API groups of which Headlamp is shown every kind, so also the kinds that take anything: the values of a HelmRelease, the
    environment of a pod. And two that are listed by resource: of the kinds that it is shown there, some can hold a value too."""
    return {group for _, rule in rights(list(objects())) if rule and "*" in (rule.get("resources") or [])
            for group in rule.get("apiGroups") or []} | {"external-secrets.io", "trident.qnap.io"}


def value_in(one):
    """Where an object of a kind that Headlamp shows holds a value itself, or nothing. Of External Secrets it knows every kind."""
    if "unreadable" in one:
        return "a text that names one of these kinds and cannot be read"
    group, kind = str(one.get("apiVersion")).rpartition("/")[0], one.get("kind")
    spec = one["spec"] if isinstance(one.get("spec"), dict) else {}
    named = group in shown_whole() and next((key for part in inside(one) for key, text in (*part.items(), (part.get("name"), part.get("value")))
                                             if isinstance(text, str) and text and CREDENTIAL.search(str(key)) and key not in NO_CREDENTIAL
                                             and not FILLED_LATER.search(text)), "")
    if named:
        return (f"{named} is written as it stands, and Headlamp shows this kind. Take the value from a Secret (secretKeyRef, valuesFrom, "
                "an existing Secret of the chart). If it is no credential, add the name to NO_CREDENTIAL in this test")
    if group == "external-secrets.io" and kind in ("SecretStore", "ClusterSecretStore"):
        provider = spec.get("provider") or {}
        if set(provider) - {"vault"}:
            return "a provider that is not vault"
        if (provider.get("vault") or {}).get("headers"):
            return "provider.vault.headers"
    if group == "external-secrets.io" and kind in ("ExternalSecret", "ClusterExternalSecret", "PushSecret", "ClusterPushSecret"):
        for template in (part["template"] for part in inside(spec) if isinstance(part.get("template"), dict)):
            texts = [*(template.get("data") or {}).items(), *(("templateFrom", one.get("literal", "{{")) for one in template.get("templateFrom") or [])]
            for key, text in texts:
                if key not in PLAIN_KEYS and "{{" not in str(text):
                    return f"template: {key} is written as it stands"
    if group == "kyverno.io" and kind in ("Policy", "ClusterPolicy") and any(
            {"data", "clone", "cloneList"} & set(part) for rule in spec.get("rules") or [] for part in inside(rule.get("generate"))):
        return "generate with data or a clone"
    if group == "policies.kyverno.io" and kind in ("GeneratingPolicy", "NamespacedGeneratingPolicy"):
        return "a policy that generates: its expressions can hold what it writes"
    if (group, kind) == ("notification.toolkit.fluxcd.io", "Provider"):
        if spec.get("proxy"):
            return "spec.proxy; proxySecretRef names a Secret"
        if spec.get("address") and not spec.get("secretRef"):
            return "spec.address without a secretRef"
    return ""


def documents(text):
    """The documents of a file. One that is no YAML, a chart's template, stays a text: inside() says whether it matters."""
    try:
        return list(yaml.load_all(text, Loader=LOADER))
    except yaml.YAMLError:
        return text


def values_in(files):
    return [f"{name}: {one.get('kind')}: {why}" for name, text in files for one in inside(documents(text)) for why in [value_in(one)] if why]


def committed():
    """(name, text) of each file that can hold an object. Flux applies nothing of this repository from outside kubernetes/."""
    return [(path.relative_to(ROOT).as_posix(), path.read_text(encoding="utf-8"))
            for path in sorted((ROOT / "kubernetes").rglob("*")) if path.suffix in (".yaml", ".yml", ".json")]


class Headlamp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.found = list(objects())
        cls.roles = {name: rules for (kind, _, name), rules in rules_of(cls.found).items() if kind == "ClusterRole"}
        cls.bindings = [d for d in cls.found if d["kind"] == "ClusterRoleBinding"]
        cls.held = [rule for _, rule in rights(cls.found) if rule]

    def shown(self, group, name):
        return any(group in rule.get("apiGroups", []) and {name, "*"} & set(rule["resources"])
                   and READ_ONLY <= set(rule["verbs"]) for rule in self.held)

    def test_it_reads_no_secret_and_opens_no_way_into_a_pod(self):
        self.assertGreater(len(self.held), 3)
        self.assertEqual(faults(self.found), [])

    def test_the_role_that_reads_only_reads(self):
        self.assertEqual({verb for rule in self.roles["headlamp-readonly"] for verb in rule["verbs"]}, READ_ONLY)

    def test_a_rule_that_is_too_much_is_refused(self):
        def rule(group, name, *verbs, **more):
            return {"apiGroups": [group], "resources": [name], "verbs": list(verbs), **more}
        for role, one in (
                ("headlamp-readonly", rule("", "pods", "create")),
                ("headlamp-readonly", rule("rbac.authorization.k8s.io", "*", "*")),
                ("headlamp-readonly", rule("kustomize.toolkit.fluxcd.io", "kustomizations", "patch")),
                ("headlamp-readonly", rule("", "secrets", "get", resourceNames=["one"])),
                ("headlamp-readonly", rule("", "secrets", "list")),
                ("headlamp-readonly", rule("*", "*", "get", "list", "watch")),
                ("headlamp-readonly", rule("", "*", "get")),
                ("headlamp-readonly", rule("", "*/exec", "get")),
                ("headlamp-readonly", rule("", "nodes/proxy", "get")),
                ("headlamp-readonly", rule("cilium.io", "*", "get")),
                ("headlamp-readonly", rule("cilium.io", "ciliumclusterwideenvoyconfigs", "get")),
                ("headlamp-readonly", rule("cilium.io", "ciliumenvoyconfigs", "get")),
                ("headlamp-readonly", rule("trident.qnap.io", "*", "get")),
                ("headlamp-readonly", rule("trident.qnap.io", "tridentvolumes", "get")),
                ("headlamp-readonly", rule("external-secrets.io", "*", "get")),
                *(("headlamp-readonly", rule("external-secrets.io", name, "get")) for name in (
                    "clusterexternalsecrets", "clusterpushsecrets", "clustersecretstores", "pushsecrets")),
                ("headlamp-readonly", rule("metallb.io", "*", "get")),
                ("headlamp-readonly", rule("metallb.io", "bgppeers", "get")),
                ("headlamp-readonly", rule("tailscale.com", "*", "get")),
                ("headlamp-readonly", rule("tailscale.com", "proxyclasses", "get")),
                ("headlamp-readonly", rule("tailscale.com", "recorders", "get")),
                ("headlamp-readonly", rule("velero.io", "*", "get")),
                ("headlamp-readonly", rule("velero.io", "downloadrequests", "get")),
                ("headlamp-readonly", rule("generators.external-secrets.io", "*", "get")),
                ("headlamp-readonly", rule("internal.kro.run", "*", "get")),
                ("headlamp-readonly", rule("kyverno.io", "*", "get")),
                ("headlamp-readonly", rule("kyverno.io", "updaterequests", "get")),
                ("headlamp-readonly", {"nonResourceURLs": ["*"], "verbs": ["*"]}),
                ("a-role-of-its-own", rule("helm.toolkit.fluxcd.io", "helmreleases", "patch")),
                ("a-role-of-its-own", rule("rbac.authorization.k8s.io", "clusterroles", "patch"))):
            with self.subTest(role=role, rule=one):
                self.assertTrue(refused(role, one))
        for group, name in (("", "pods"), ("external-secrets.io", "externalsecrets"), ("external-secrets.io", "secretstores")):
            self.assertFalse(refused("headlamp-readonly", rule(group, name, "get", "list", "watch")))

    def test_a_right_in_one_namespace_counts_too(self):
        def bound(kind, name, subject, *rules):
            meta = {"name": "added", "namespace": "elsewhere"}
            return [{"kind": "Role", "metadata": {**meta, "name": "own"}, "rules": list(rules)},
                    {"kind": "RoleBinding", "metadata": meta, "roleRef": {"kind": kind, "name": name}, "subjects": [subject]}]
        account = {"kind": "ServiceAccount", "name": "headlamp", "namespace": "headlamp"}
        user = {"kind": "User", "name": "system:serviceaccount:headlamp:headlamp"}
        secrets = {"apiGroups": [""], "resources": ["secrets"], "verbs": ["get", "list"]}
        pods = {"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list"]}
        for what, added in (
                ("the account", bound("Role", "own", account, pods, secrets)),
                ("the account as a user", bound("Role", "own", user, secrets)),
                *((group, bound("Role", "own", {"kind": "Group", "name": group}, secrets)) for group in sorted(ITS_GROUPS)),
                *((name, bound("ClusterRole", name, account)) for name in ("cluster-admin", "admin", "edit"))):
            with self.subTest(what):
                self.assertEqual(len(faults(added)), 1)
        for what, seen, added in (("only pods", 1, bound("Role", "own", account, pods)),
                                  ("another account", 0, bound("Role", "own", {**account, "namespace": "elsewhere"}, secrets))):
            with self.subTest(what):
                self.assertEqual((len(rights(added)), faults(added)), (seen, []))

    def test_no_role_and_no_binding_is_overlooked(self):
        """In a file of their own, in a List, and of one name in more than one place, whichever is read first."""
        def text(kind, name, verb="get", more=""):
            return f"kind: {kind}\nmetadata: {{name: {name}}}\n{more}rules: [{{apiGroups: [''], resources: [{verb}], verbs: [get]}}]\n"
        binding = ("kind: {0}Binding\nmetadata: {{name: b}}\nroleRef: {{kind: {0}, name: own}}\n"
                   "subjects: [{{kind: ServiceAccount, name: headlamp, namespace: headlamp}}]\n")
        for kind in ("Role", "ClusterRole"):
            secrets, pods, bound = text(kind, "own", "secrets"), text(kind, "own", "pods"), binding.format(kind)
            listed = "kind: List\nitems:\n" + "".join(
                "- " + part.rstrip("\n").replace("\n", "\n  ") + "\n" for part in (secrets, bound))
            joined = text(kind, "own", "pods", "aggregationRule: {clusterRoleSelectors: []}\n")
            for what, wrong, texts in (("pods only", 0, [pods, bound]), ("files", 1, [secrets, bound]), ("a List", 1, [listed]),
                                       ("Secrets first", 1, [secrets, bound, pods]), ("Secrets last", 1, [pods + "---\n" + secrets, bound]),
                                       ("put together from others", 1, [joined, bound])):
                with self.subTest(kind=kind, what=what):
                    self.assertEqual(len(faults(list(objects(texts)))), wrong)

    def test_the_chart_makes_no_binding_of_its_own(self):
        """What a chart renders is not seen here, so its values are looked at: the account gets its rights from this folder."""
        path = ROOT / "kubernetes/apps/apps/headlamp/headlamp.yaml"
        values, = (d["spec"]["values"] for d in yaml.load_all(path.read_text(encoding="utf-8"), Loader=LOADER)
                   if d and d["kind"] == "HelmRelease")
        self.assertIs(values["clusterRoleBinding"]["create"], False)
        self.assertEqual(values["serviceAccount"]["name"], "headlamp")

    def test_it_still_shows_what_it_is_for(self):
        """The plain workloads, the nodes, what the Flux plugin lists, and the kinds that only a chart or an upstream brings."""
        for group, name in (("", "pods"), ("", "nodes"), ("", "configmaps"), ("apps", "deployments"), ("batch", "jobs"),
                            ("helm.toolkit.fluxcd.io", "helmreleases"), ("source.toolkit.fluxcd.io", "gitrepositories"),
                            ("kustomize.toolkit.fluxcd.io", "kustomizations"), ("notification.toolkit.fluxcd.io", "alerts"),
                            ("notification.toolkit.fluxcd.io", "providers"), ("notification.toolkit.fluxcd.io", "receivers"),
                            # Not installed. With the right the answer is 404, and the plugin's page says so (rbac.yaml).
                            ("image.toolkit.fluxcd.io", "imagerepositories"), ("image.toolkit.fluxcd.io", "imagepolicies"),
                            ("image.toolkit.fluxcd.io", "imageupdateautomations"),
                            ("velero.io", "backups"), ("velero.io", "restores"), ("velero.io", "schedules"),
                            ("aquasecurity.github.io", "vulnerabilityreports"), ("gateway.envoyproxy.io", "envoyproxies")):
            self.assertTrue(self.shown(group, name), (group, name))
        self.assertTrue([rule for rule in self.held if rule.get("resources") == ["pods/log"] and rule["verbs"] == ["get"]])

    def test_every_kind_in_the_manifests_is_shown_or_left_out_on_purpose(self):
        self.assertEqual([resource(kind) for kind in ("EnvoyProxy", "Gateway", "NetworkPolicy", "GatewayClass", "Endpoints")],
                         ["envoyproxies", "gateways", "networkpolicies", "gatewayclasses", "endpoints"])
        found = kinds()
        self.assertLessEqual({("", "Namespace"), ("apps", "Deployment"), ("kustomize.toolkit.fluxcd.io", "Kustomization")}, found)
        self.assertEqual({(group, kind) for group, kind in found - LEFT_OUT if not self.shown(group, resource(kind))}, set())

    def test_no_object_that_it_shows_holds_a_value(self):
        """Some kinds that Headlamp shows have a field for a value, or one that takes anything (value_in above). No object of
        them in this repository may use it for a credential.

        Read is what stands in the files under kubernetes/: every document, the items of a List, the values of a HelmRelease,
        and YAML inside a text. NOT SEEN: what a kustomize patch, a component or a substitution of Flux makes of an object
        afterwards; what a chart makes of its other values; objects that another repository, a program or a person makes; an
        address with a value in it beside a secretRef; a credential under a name that does not say so, also in what a Kyverno
        policy changes (mutate, MutatingPolicy) or in its context; a value beside a placeholder in one template."""
        files = committed()
        seen = {(str(one.get("apiVersion")).rpartition("/")[0], str(one.get("kind"))) for _, text in files for one in inside(documents(text))}
        self.assertLessEqual({("external-secrets.io", "SecretStore"), ("kyverno.io", "ClusterPolicy"), ("helm.toolkit.fluxcd.io", "HelmRelease"),
                              ("trident.qnap.io", "TridentBackendConfig")}, seen)
        self.assertEqual(values_in(files), [])

    def test_a_value_in_an_object_is_found(self):
        stores, policy, flux = "external-secrets.io/v1", "kyverno.io/v1", "notification.toolkit.fluxcd.io/v1beta3"
        generate = {"kind": "ConfigMap", "name": "made", "synchronize": True}
        wrong = [(stores, "SecretStore", {"provider": {"fake": {"data": [{"key": "a", "value": "x"}]}}}),
                 (stores, "ClusterSecretStore", {"provider": {"webhook": {"url": "https://a.example", "headers": {"A": "x"}}}}),
                 (stores, "SecretStore", {"provider": {"vault": {}, "fake": {"data": []}}}),
                 (stores, "SecretStore", {"provider": {"vault": {"server": "https://a.example", "headers": {"A": "x"}}}}),
                 (stores, "ExternalSecret", {"target": {"template": {"data": {"username": "a", "host": "x"}}}}),
                 (stores, "ExternalSecret", {"target": {"template": {"templateFrom": [{"literal": "host: x"}]}}}),
                 (stores, "ClusterExternalSecret", {"externalSecretSpec": {"target": {"template": {"data": {"host": "x"}}}}}),
                 ("external-secrets.io/v1alpha1", "PushSecret", {"template": {"data": {"host": "x"}}}),
                 (policy, "ClusterPolicy", {"rules": [{"name": "a"}, {"name": "b", "generate": {**generate, "data": {"data": {"A": "x"}}}}]}),
                 (policy, "Policy", {"rules": [{"name": "a", "generate": {**generate, "clone": {"name": "a", "namespace": "b"}}}]}),
                 (policy, "ClusterPolicy", {"rules": [{"name": "a", "generate": {"foreach": [{"list": "a", **generate, "data": {}}]}}]}),
                 ("policies.kyverno.io/v1", "GeneratingPolicy", {}), ("policies.kyverno.io/v1", "NamespacedGeneratingPolicy", {}),
                 (flux, "Provider", {"type": "generic", "address": "https://a.example/x"}),
                 (flux, "Provider", {"type": "generic", "secretRef": {"name": "a"}, "proxy": "http://a.example:3128"})]
        right = [(stores, "SecretStore", {"provider": {"vault": {"server": "https://a.example"}}}),
                 (stores, "ClusterSecretStore", {"provider": {"vault": {"server": "https://a.example"}}}),
                 (stores, "ExternalSecret", {"data": [{"secretKey": "a", "remoteRef": {"key": "b"}}]}),
                 (stores, "ExternalSecret", {"target": {"template": {"data": {"username": "a", "token": "{{ .a }}"},
                                                                     "templateFrom": [{"configMap": {"name": "a"}}, {"literal": "a: {{ .a }}"}]}}}),
                 (policy, "ClusterPolicy", {"rules": [{"name": "a", "validate": {"message": "no"}}, {"name": "b", "mutate": {}}]}),
                 ("policies.kyverno.io/v1", "ValidatingPolicy", {}), ("audit.k8s.io/v1", "Policy", {"rules": []}),
                 (flux, "Provider", {"type": "generic", "secretRef": {"name": "a"}}),
                 (flux, "Provider", {"type": "gitea", "address": "https://a.example/b/c", "secretRef": {"name": "a"}})]
        for found, cases in ((True, wrong), (False, right)):
            for version, kind, spec in cases:
                one = {"apiVersion": version, "kind": kind, "metadata": {"name": "one"}, "spec": spec}
                text, pod = yaml.safe_dump(one), {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "a"}}
                release = {"apiVersion": "helm.toolkit.fluxcd.io/v2", "kind": "HelmRelease", "spec": {"values": {}}}
                for where, whole in (
                        ("a file", text), ("the second document", f"{yaml.safe_dump(pod)}---\n{text}"), ("JSON", json.dumps(one)),
                        ("a blank before the colon", text.replace("kind:", "kind :")),
                        ("JSON with that blank", json.dumps(one, separators=(", ", " : "))),
                        ("a List", yaml.safe_dump({"apiVersion": "v1", "kind": "List", "items": [pod, one]})),
                        ("extraObjects", yaml.safe_dump({**release, "spec": {"values": {"sub": {"extraObjects": [one]}}}})),
                        ("extraDeploy, as a text", yaml.safe_dump({**release, "spec": {"values": {"extraDeploy": [text]}}}))):
                    with self.subTest(version=version, kind=kind, spec=spec, where=where):
                        self.assertEqual(bool(values_in([("a.yaml", whole)])), found)
        template = "extraDeploy:\n  - |\n    kind: SecretStore\n    {{ if .Values.a }}\n    spec: {}\n    {{ end }}\n"
        self.assertEqual(len(values_in([("a.yaml", "kind: HelmRelease\n" + template)])), 1, "what cannot be read is no pass")

    def test_a_credential_is_found_by_its_name(self):
        """In the groups that Headlamp is shown whole, and nowhere else: a rule for every file of this repository is not made here."""
        release, pods, postgres = "helm.toolkit.fluxcd.io/v2", "apps/v1", "postgresql.cnpg.io/v1"
        wrong = [(release, "HelmRelease", {"values": {"auth": {"password": "x"}}}),
                 (postgres, "Cluster", {"externalClusters": [{"connectionParameters": {"host": "a", "password": "x"}}]}),
                 ("cert-manager.io/v1", "Certificate", {"keystores": {"jks": {"create": True, "password": "x"}}}),
                 ("monitoring.coreos.com/v1", "Prometheus", {"remoteWrite": [{"bearerToken": "x"}]}),
                 ("monitoring.coreos.com/v1", "Prometheus", {"remoteWrite": [{"headers": {"Authorization": "x"}}]}),
                 ("gateway.networking.k8s.io/v1", "HTTPRoute", {"rules": [{"filters": [{"requestHeaderModifier": {"set": [{"name": "Authorization", "value": "x"}]}}]}]}),
                 (pods, "Deployment", {"template": {"spec": {"containers": [{"env": [{"name": "A_API_KEY", "value": "x"}]}]}}}),
                 ("external-secrets.io/v1", "ExternalSecret", {"target": {"template": {"metadata": {"annotations": {"token": "x"}}}}}),
                 ("trident.qnap.io/v1", "TridentBackendConfig", {"credentials": {"name": "a"}, "chapInitiatorSecret": "x"})]
        right = [(release, "HelmRelease", {"values": {"auth": {"existingSecret": "a", "password": ""}}}),
                 (release, "HelmRelease", {"values": {"a": {"password": "${a}"}, "b": {"token": "{{ .a }}"}, "c": {"password": {"name": "a", "key": "password"}}}}),
                 ("cert-manager.io/v1", "Certificate", {"keystores": {"jks": {"create": True, "passwordSecretRef": {"name": "a", "key": "b"}}}}),
                 (pods, "Deployment", {"env": [{"name": "A_TOKEN", "valueFrom": {"secretKeyRef": {"name": "a", "key": "token"}}},
                                               {"name": "B_TOKEN", "value": "$(A_TOKEN)"}, {"name": "NAME_OF_SECRET", "value": "a"}]}),
                 ("trident.qnap.io/v1", "TridentBackendConfig", {"credentials": {"name": "a"}}),
                 ("v1", "ConfigMap", {"password": "x"}), ("a.example/v1", "One", {"password": "x"})]
        for found, cases in ((True, wrong), (False, right)):
            for version, kind, spec in cases:
                with self.subTest(version=version, kind=kind, spec=spec):
                    text = yaml.safe_dump({"apiVersion": version, "kind": kind, "spec": spec})
                    self.assertEqual(bool(values_in([("a.yaml", text)])), found)

    def test_nobody_new_reads_every_secret(self):
        found = {d["metadata"]["name"] for d in self.bindings
                 if d["roleRef"]["name"] in ("cluster-admin", "admin", "edit")
                 or any(rule is None or reads_secrets(rule) for rule in self.roles.get(d["roleRef"]["name"], []))}
        self.assertIn("cluster-reconciler-flux-system", found, "the manifests of Flux were not read")
        self.assertEqual(found - KNOWN, set())


if __name__ == "__main__":
    unittest.main()
