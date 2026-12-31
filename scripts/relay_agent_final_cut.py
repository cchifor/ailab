#!/usr/bin/env python3
"""Is what the owner-only list begins to protect the code that was reviewed? Asked at the owner's act and before a token.

    python3 relay_agent_final_cut.py make <commit> <list before> > relay-agent-final-cut.json
    printf '%s\\n' "$FORGE_TOKEN" | python3 relay_agent_final_cut.py compare --manifest relay-agent-final-cut.json
    printf '%s\\n' "$FORGE_TOKEN" | python3 relay_agent_final_cut.py compare
    python3 relay_agent_final_cut.py live                                             # exit 0: nothing stands against it
    python3 relay_agent_final_cut.py administrators                                   # exit 0: nobody but those that are accepted below, each with a reason

WHY. The parts of this work are merged by the review bots, and the paths of its files go on the reviewers' owner-only list
after the last of them. The owner's act that fills the list
carries the MANIFEST: every file below the new entries, as the final reviewed cut has it. It stands beside `policy.json`
in chifor/reviewer-coord, where only the owner merges. It is a
file of its own because the reviewers refuse a policy with a member they do not know.

`make`   reads git alone. The entries are the paths of the list at <commit> that the list at <list before> has not. For the
         owner's act, scripts/reviewer-list-complete.py asks for the same against the list that is LIVE. So the manifest
         covers every path that the act begins to protect. The other paths need the owner's approval already, and they
         change every day.
`compare`  refuses BY NAME a file that is missing, changed or ADDED below an entry, and any other file that is new and has our
         name in its path. The forge's tree gives every path with its mode and its git blob id, so nothing is downloaded.
         It also refuses while the merge rule of main is not what the owner decided (scripts/relay_agent_merge_rule.py).
         With --manifest, before the owner's act: main as it is now, and its tests have to be green on that commit.
         Without, after it, and by the bootstrap before the first token: the list has to hold every path, and main is judged as
         it was WHEN THE ACT WAS MERGED. What the owner approved since then is no difference; it is shown.
`live`   reads the cluster, before the first unit is unsuspended: every Flux unit of ours is suspended or not there, none of our
         namespaces exists, and nothing aims at one of them. The bootstrap cannot do it: a Proxmox host has no access to
         the cluster and gets none. It needs `list` on the kinds of `AIMING` and on namespaces; it reads no Secret.

A forge token (scope read:repository) comes on standard input and is never shown. Nothing here writes to the forge or the
cluster. `make` and `compare` need the standard library only, because a Proxmox host runs the second.
"""
import argparse
import datetime
import fnmatch
import hashlib
import importlib.util
import json
import posixpath
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import relay_agent_merge_rule as gate  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
API = "https://git.chifor.me/api/v1/repos/"
COORDINATION = "chifor/reviewer-coord"
FILE = "relay-agent-final-cut.json"  # beside policy.json
OUR_NAME = re.compile(r"relay[-_]agent|relay-vm-")
TESTS = "script-tests / "
PAGES = 200  # of 50 commits each. More is no answer to "what was main then" but a manifest that is too old
SHA = re.compile(r"[0-9a-f]{40}")
#: Every kind that can lend a right in a namespace, open its network, or change or refuse what is made there.
AIMING = ("rolebindings.rbac.authorization.k8s.io", "clusterrolebindings.rbac.authorization.k8s.io",
          "networkpolicies.networking.k8s.io", "ciliumnetworkpolicies.cilium.io", "ciliumclusterwidenetworkpolicies.cilium.io",
          "clusterpolicies.kyverno.io", "policies.kyverno.io", "policyexceptions.kyverno.io", "clustercleanuppolicies.kyverno.io",
          "cleanuppolicies.kyverno.io", *(f"{kind}policies.policies.kyverno.io" for kind in (
              "validating", "mutating", "generating", "deleting", "imagevalidating")), "policyexceptions.policies.kyverno.io",
          "mutatingadmissionpolicies.admissionregistration.k8s.io", "mutatingadmissionpolicybindings.admissionregistration.k8s.io",
          "validatingadmissionpolicies.admissionregistration.k8s.io", "validatingadmissionpolicybindings.admissionregistration.k8s.io",
          "validatingwebhookconfigurations.admissionregistration.k8s.io", "mutatingwebhookconfigurations.admissionregistration.k8s.io",
          "kustomizations.kustomize.toolkit.fluxcd.io", "helmreleases.helm.toolkit.fluxcd.io")
UNITS = "kustomizations.kustomize.toolkit.fluxcd.io"
WRAPPER = ROOT / "ansible/roles/relay_agent_host_pull/files/relay-agent-host-pull.py"
HOSTS = ("ai-node1", "ai-node2", "ai-node3")


#: Entries that are on the owner-only list BEFORE their files are in the tree, because the files come by a pull request of their own
#: after the owner's act: were the names added to the list only then, the bootstrap would refuse until a second act. `make` accepts
#: these names, says so, and refuses every other entry without a file. The pull request that brings a file takes its name out of
#: here: scripts/tests/test_relay_agent_final_cut.py fails while a file is there and its name is too. Today none waits.
NAMED_BEFORE = ()
#: The one cluster this is about. The context that kubectl has chosen may be another one, and its answer would say nothing.
CONTEXT = "admin@ai"


def stays_empty(entry):
    """Is this a place that a Proxmox host refuses to have in a release, because Ansible would load the file unasked?"""
    bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec = importlib.util.spec_from_file_location("relay_agent_host_pull", WRAPPER)
        wrapper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(wrapper)
    finally:
        sys.dont_write_bytecode = bytecode
    name = entry + "x" if entry.endswith("/") else entry
    return entry != "inventory/" and any(wrapper.loaded_by_place([name], host) for host in HOSTS)


def below(path, entries):
    return any(path == entry or entry.endswith("/") and path.startswith(entry) for entry in entries)


def covered(tree, entries):
    """({path: mode and blob id} of the files below the entries, [other paths with our name])."""
    files = {path: value for path, value in tree.items() if below(path, entries)}
    return files, sorted(path for path in tree if path not in files and OUR_NAME.search(path) and not path.startswith("docs/"))


def git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, check=True).stdout.decode("utf-8")


def listed_at(ref):
    return set(gate.paths_of(git("show", f"{ref}:{gate.OWNER_ONLY}")))


def make(commit, protected):
    """The manifest of the list at COMMIT. Its entries are the paths of that list without those in PROTECTED."""
    commit = git("rev-parse", "--verify", f"{commit}^{{commit}}").strip()
    entries = sorted(listed_at(commit) - set(protected))
    tree = {}
    for row in git("ls-tree", "-r", "-z", commit).split("\0"):
        if row:
            meta, path = row.split("\t", 1)
            tree[path] = " ".join((meta.split()[0], meta.split()[2]))
    files, others = covered(tree, entries)
    empty = [entry for entry in entries if not any(below(path, [entry]) for path in files)]
    before_they_exist = [entry for entry in empty if entry in NAMED_BEFORE]
    # A key is made later: the owner merges the release key after the signer exists. A place that must stay empty is
    # listed because it is: `compare` names a file that appears there. And dsh's file goes when dsh is retired.
    empty = [entry for entry in empty if not entry.endswith(".pub") and entry != gate.DSH and entry not in NAMED_BEFORE
             and not stays_empty(entry)]
    if empty or not entries:
        raise gate.Problem(f"these entries of the owner-only list name nothing at {commit}: {', '.join(empty) or 'none is new'}")
    for entry in before_they_exist:
        print(f"named before they exist: {entry}", file=sys.stderr)
    return {"version": 1, "repository": gate.REPOSITORY, "commit": commit, "entries": entries, "files": files, "others": others}


def differences(manifest, tree):
    """What main has that the final cut has not, by name."""
    files, others = covered(tree, manifest["entries"])
    want = manifest["files"]
    return ([f"missing: {path}" for path in sorted(set(want) - set(files))] +
            [f"changed: {path}" for path in sorted(want) if path in files and files[path] != want[path]] +
            [f"added: {path}" for path in sorted(set(files) - set(want))] +
            [f"added, with our name: {path}" for path in sorted(set(others) - set(manifest["others"]))])


def valid(manifest):
    good = (isinstance(manifest, dict) and manifest.get("version") == 1 and manifest.get("repository") == gate.REPOSITORY
            and SHA.fullmatch(str(manifest.get("commit"))) and isinstance(manifest.get("files"), dict) and manifest["files"]
            and all(isinstance(manifest.get(key), list) for key in ("entries", "others")) and manifest["entries"])
    if not good:
        raise gate.Problem(f"{FILE} is not a manifest of a final cut")
    return manifest


# ---- the forge ---------------------------------------------------------------------------------------------------------

class Forge:
    def __init__(self, token, opener=None):
        self.get = lambda path: gate.read_forge(API + path, token, opener, (dict, list))

    def tree(self, repository, commit):
        found, page = {}, 1
        while True:
            answer = self.get(f"{repository}/git/trees/{commit}?recursive=true&per_page=1000&page={page}")
            rows = answer.get("tree") or []
            found.update({row["path"]: f"{row['mode']} {row['sha']}" for row in rows if row["type"] == "blob"})
            if not answer.get("truncated"):
                return found
            if not rows:
                raise gate.Problem(f"the forge did not give the whole tree of {repository} {commit}")
            page += 1

    def line(self, repository, until):
        """main's own commits [(id, date or None)], newest first: a merge's first parent is what main was before it. A
        branch's own commits are not on it. The forge dates a merge commit when it merges; the date of any other commit is
        what its author wrote, so it is None here. The last one is the first for which UNTIL(id) is true."""
        known, head, at, line = {}, "main", None, []
        for page in range(1, PAGES + 1):
            rows = self.get(f"{repository}/commits?sha={head}&limit=50&page={page}&stat=false&verification=false&files=false")
            if not rows:
                break
            for row in rows:
                parents = [parent["sha"] for parent in row.get("parents") or []]
                known[row["sha"]] = (parents[0] if parents else None,
                                     moment(row["commit"]["committer"]["date"]) if len(parents) > 1 else None)
            if at is None:
                head = at = rows[0]["sha"]  # the pages after it are of this commit, even when main moves on
            while at in known:
                line.append((at, known[at][1]))
                if until(at):
                    return line
                at = known[at][0]
        raise gate.Problem(f"the commit that is looked for is not on main of {repository}, or too far back: make the manifest anew")

    def tests_are_green(self, commit):
        newest = {}
        for page in range(1, 20):
            rows = self.get(f"{gate.REPOSITORY}/commits/{commit}/statuses?limit=50&page={page}")
            for row in rows:
                newest.setdefault(row["context"], row["status"])
            if len(rows) < 50:
                break
        ours = {state for context, state in newest.items() if context.startswith(TESTS) and context.endswith("(push)")}
        return ours == {"success"}


def moment(text):
    """An RFC 3339 time, comparable whatever its zone."""
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


def compare(token, given=None, opener=None, say=print):
    """-> what stands against it, in lines."""
    forge = Forge(token, opener)
    rule = forge.get(gate.RULE_URL.removeprefix(API))
    if given is not None:
        manifest, open_paths = valid(json.loads(given)), []
    else:
        manifest = valid(forge.get(f"{COORDINATION}/raw/{FILE}?ref=main"))
        open_paths = gate.uncovered(forge.get(gate.POLICY_URL.removeprefix(API)), sorted({*gate.our_paths(), *manifest["entries"]}))
    dsh = gate.dsh_manifest(token, opener, say)
    against = gate.missing(rule, gate.required_contexts(), open_paths, dsh)
    say(gate.NOT_READ)
    line = forge.line(gate.REPOSITORY, lambda commit: commit == manifest["commit"])
    judged = line[0][0]
    if given is not None:
        if not forge.tests_are_green(judged):
            against.append(f"the tests of main ({TESTS}...) are not green on {judged}: wait for them, or for the next merge")
        say(f"{FILE}: SHA-256 {hashlib.sha256(given.encode()).hexdigest()}, final cut {manifest['commit']}")
    else:
        acted = enacted(forge, manifest["entries"])
        # The newest merge up to the owner's act, with what was pushed behind it and has no date that counts.
        at = next((n for n, (_, date) in enumerate(line) if date and date <= acted), None)
        if at is None:
            raise gate.Problem("the final cut did not come to main before the owner's act, or not by a merge")
        while at and line[at - 1][1] is None:
            at -= 1
        judged = line[at][0]
        say(f"the owner's act of {acted.isoformat()}: main was {judged}")
    against += differences(manifest, forge.tree(gate.REPOSITORY, judged))
    if judged != line[0][0]:
        for change in differences(manifest, forge.tree(gate.REPOSITORY, line[0][0])):
            say(f"since then, with the owner's approval: {change}")
    return against


def enacted(forge, entries):
    """When the owner's act came into force: since then main of the coordination repository has had this manifest, and a
    policy that holds every entry, without a break."""
    now, holds = [], {}

    def not_yet(commit):
        rows = {row["path"]: row["sha"] for row in forge.get(f"{COORDINATION}/git/trees/{commit}").get("tree") or []}
        policy = rows.get("policy.json")
        if policy not in holds:
            holds[policy] = bool(policy) and not gate.uncovered(forge.get(f"{COORDINATION}/raw/policy.json?ref={commit}"), entries)
        now.append(rows.get(FILE))
        return now[-1] != now[0] or not holds[policy]

    line = forge.line(COORDINATION, not_yet)
    if len(line) < 2:
        raise gate.Problem(f"main of {COORDINATION} has no policy that holds every entry of {FILE}")
    if line[-2][1] is None:
        raise gate.Problem(f"the owner's act {line[-2][0]} is no merge commit, so nobody can say when it came into force")
    return line[-2][1]


# ---- the cluster -------------------------------------------------------------------------------------------------------

def strings(value):
    if isinstance(value, dict):
        for key, inner in value.items():
            yield key
            yield from strings(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from strings(inner)
    elif isinstance(value, str):
        yield value


def aims(item, namespaces):
    """The namespace of ours that an object names: as a word in any of its strings, or by a pattern that is not just `*`."""
    named = re.compile(r"(?<![\w/-])({})(?![\w-])".format("|".join(sorted(map(re.escape, namespaces), key=len, reverse=True))))
    meta = {key: value for key, value in item["metadata"].items() if key not in ("managedFields", "annotations")}
    for text in strings({**item, "metadata": meta}):
        if match := named.search(text):
            return match[1]
        if re.fullmatch(r"[\w*?-]*[*?][\w*?-]*", text) and text.strip("*?"):
            if hit := [name for name in namespaces if fnmatch.fnmatchcase(name, text)]:
                return hit[0]
    return None


#: Who may have every right in the cluster, and why. Everybody else is a no, by name.
_FLUX = "a controller of Flux: it applies main, and what is merged there is what the owner or the operator approved"
ADMINISTRATORS = {
    ("Group", None, "system:masters"): "the certificate of the operator's own kubeconfig",
    ("ServiceAccount", "flux-system", "kustomize-controller"): _FLUX,
    ("ServiceAccount", "flux-system", "helm-controller"): _FLUX,
    ("ServiceAccount", "velero", "velero-server"): "it restores the whole cluster from a backup, so it writes every kind",
}
FULL = "is a full administrator: every right on every kind"
EVERY_KIND, POLICIES, WEBHOOKS = "writes every kind", "may change admission policies", "may change webhook configurations"
GIVES, ACTS = "may give out rights that it does not have", "may act as somebody else"
TOKENS, RUNS = "may make tokens of service accounts", "may run a pod under the account of an administrator"
#: {reason: (its group, its kinds)}. What Flux applies comes from main, so its objects are written by Flux alone.
OF_FLUX = {f"writes Flux's {what}, which come from main alone": (f"{group}.toolkit.fluxcd.io", kinds) for what, group, kinds in (
    ("kustomizations", "kustomize", ("kustomizations",)), ("helmreleases", "helm", ("helmreleases",)),
    ("sources", "source", ("gitrepositories", "ocirepositories", "buckets", "helmrepositories", "helmcharts", "externalartifacts")))}
#: The parts of Flux that are no administrators. Flux's own installation gives all its controllers one role.
FLUX_PARTS = {("ServiceAccount", "flux-system", name) for name in (
    "source-controller", "notification-controller", "image-reflector-controller", "image-automation-controller", "source-watcher")}
#: Who is accepted for the reasons that stand here, and for no other: a second one is a no.
_CERTIFICATE = "it keeps the certificate of its own webhooks"
ACCEPTED_FOR = {
    ("ServiceAccount", "kro-system", "kro"): {
        FULL: "its own role gives it that, and it makes what its definitions ask for, of any kind; the definitions come from main"},
    ("ServiceAccount", "kyverno", "kyverno-admission-controller"): {
        POLICIES: "it makes admission policies as its work", WEBHOOKS: "it makes the webhooks through which the API server asks it"},
    ("ServiceAccount", "kyverno", "kyverno-cleanup-controller"): {WEBHOOKS: "it makes the webhook that checks its own policies"},
    ("ServiceAccount", "cert-manager", "cert-manager-cainjector"): {
        WEBHOOKS: "it writes the certificate authority into the webhooks that ask for it"},
    ("ServiceAccount", "cnpg-system", "cnpg-operator-cloudnative-pg"): {WEBHOOKS: _CERTIFICATE},
    ("ServiceAccount", "external-secrets", "external-secrets-cert-controller"): {WEBHOOKS: _CERTIFICATE},
    ("ServiceAccount", "metallb-system", "metallb-controller"): {WEBHOOKS: _CERTIFICATE},
    ("ServiceAccount", "external-secrets", "external-secrets"): {TOKENS: "it logs in to a secret store as the account that the store names"},
    ("ServiceAccount", "kube-system", "cilium-operator"): {RUNS: "the network operator of the chart: it makes its own daemon sets in kube-system"},
    ("User", None, "system:kube-controller-manager"): {
        TOKENS: "a part of the control plane: it runs each of the API server's controllers under an account of its own"},
    **{who: dict.fromkeys((*OF_FLUX, TOKENS), "Flux's own installation gives this role to each of its controllers") for who in FLUX_PARTS},
}
#: Who is accepted by one role alone: {who: (the namespace of a Role, None for a ClusterRole; its name)}.
BY_ROLE = {("User", None, "system:kube-controller-manager"): (None, "system:kube-controller-manager"),
           ("ServiceAccount", "kube-system", "cilium-operator"): ("kube-system", "cilium-operator-ztunnel")}
#: Where the API server's own controllers have their accounts.
CONTROL_PLANE = "kube-system"
#: Their names. For each the API server writes the ClusterRole `system:controller:<name>` and its binding. Read in the source of
#: Kubernetes v1.35.9, plugin/pkg/auth/authorizer/rbac/bootstrappolicy: controller_policy.go names 42, and these are the 37 of
#: testdata/controller-role-bindings.yaml. The other five need a feature gate that is off by default, so the API server writes no
#: role for them. An account that is not here is judged like any other: a name that a newer Kubernetes brings is a no, by name.
CONTROLLERS = frozenset("""
    attachdetach-controller certificate-controller clusterrole-aggregation-controller cronjob-controller daemon-set-controller
    deployment-controller disruption-controller endpoint-controller endpointslice-controller endpointslicemirroring-controller
    ephemeral-volume-controller expand-controller generic-garbage-collector horizontal-pod-autoscaler job-controller
    legacy-service-account-token-cleaner namespace-controller node-controller persistent-volume-binder pod-garbage-collector
    pv-protection-controller pvc-protection-controller replicaset-controller replication-controller resource-claim-controller
    resourcequota-controller root-ca-cert-publisher route-controller selinux-warning-controller service-account-controller
    service-cidrs-controller service-controller statefulset-controller ttl-after-finished-controller ttl-controller
    validatingadmissionpolicy-status-controller volumeattributesclass-protection-controller""".split())
#: The namespaces where an administrator's account lives, and an account that may make every token is one: more is asked for there.
HOMES = {CONTROL_PLANE, *(who[1] for who in (*ADMINISTRATORS, *(who for who, whys in ACCEPTED_FOR.items() if {FULL, TOKENS} & set(whys))) if who[1])}
ROLES, NAMESPACED_ROLES = "clusterroles.rbac.authorization.k8s.io", "roles.rbac.authorization.k8s.io"
#: The API server writes some of each of these itself, so an answer without any is not the cluster's.
NEVER_NONE = (ROLES, NAMESPACED_ROLES, *AIMING[:2])
WRITING = {"*", "create", "update", "patch"}
CHANGING = {*WRITING, "delete", "deletecollection"}
#: The API server's own roles that reach over everything. A binding to one of them is an administrator's, whatever its rules say.
FAR = ("cluster-admin", "admin", "edit")
#: {verb: (its groups, its kinds)}: three verbs that are looked at by themselves. The verb `*` holds them too.
_ON_ROLES = {"*", "rbac.authorization.k8s.io"}, {"*", "roles", "clusterroles"}
SPECIAL = {"escalate": _ON_ROLES, "bind": _ON_ROLES, "impersonate": ({"*", ""}, {"*", "users", "groups", "serviceaccounts"})}
ADMISSION = "admissionregistration.k8s.io"
#: The guards of this work are policies, so `rights` looks for who may change one.
POLICY_KINDS = [f"{kind}admission{what}" for kind in ("validating", "mutating") for what in ("policies", "policybindings")]
#: Webhook configurations are in no namespace, so only a binding for the whole cluster counts.
WEBHOOK_KINDS = ["validatingwebhookconfigurations", "mutatingwebhookconfigurations"]
#: ((group, its kinds that run a pod or get into one), ...)
PODS = (("", ("pods", "pods/exec", "pods/attach", "pods/ephemeralcontainers", "replicationcontrollers")),
        ("apps", ("deployments", "daemonsets", "statefulsets", "replicasets")), ("batch", ("jobs", "cronjobs")))
NO_AUDIT = ("asked for: the rights that docs/runbooks/relay-agent-bootstrap.md lists under \"No agent administers the cluster\". "
            "It is no audit of every right in the cluster.")


def built_in(who, given):
    """One of `CONTROLLERS` with its own role. GIVEN is the roleRef of the binding."""
    return (who[:2] == ("ServiceAccount", CONTROL_PLANE) and who[2] in CONTROLLERS
            and (given.get("kind", "ClusterRole"), given["name"]) == ("ClusterRole", f"system:controller:{who[2]}"))


def names_of(who):
    """What a rule can call this account: its name, and the user name that the API server gives it."""
    return {who[2], *([f"system:serviceaccount:{who[1]}:{who[2]}"] if who[1] else [])}


#: Acting as one of these, or making its token, counts like doing it for all accounts.
KNOWN = set().union(*map(names_of, (*ADMINISTRATORS, *ACCEPTED_FOR)))


def rules_of(role):
    return [{key: set(rule.get(key) or ()) for key in ("apiGroups", "resources", "verbs", "resourceNames")} for rule in role.get("rules") or []]


def on(rule, group, kinds, verbs):
    """Whether RULE gives one of VERBS on one of KINDS, for all objects or for some names. `*/token` holds the part `token` of every kind."""
    asked = {"*", *kinds, *("*/" + kind.partition("/")[2] for kind in kinds if "/" in kind)}
    return bool({"*", group} & rule["apiGroups"] and asked & rule["resources"] and {"*", *verbs} & rule["verbs"])


def special(rule, verb):
    """Whether RULE gives VERB, one of `SPECIAL`, on what it is for."""
    groups, kinds = SPECIAL[verb]
    return bool({"*", verb} & rule["verbs"] and groups & rule["apiGroups"] and kinds & rule["resources"])


def tokens(rule):
    return on(rule, "", ["serviceaccounts/token"], {"create"})


def writes_flux(role):
    return [reason for reason, (group, kinds) in OF_FLUX.items() if any(on(rule, group, kinds, WRITING) for rule in rules_of(role))]


def rights(role, place=None, known=frozenset(KNOWN)):
    """-> every reason, in words, for which the holder of a role is an administrator. By its rules, so a role with a name of its own
    (kro-cluster-role) is seen as well. All of them, because one reason is the work of some accounts and another is not. A rule for
    some names alone counts like any other, because the guards of this work and Flux's objects have fixed names. For acting as
    somebody and for tokens one of the names has to be among KNOWN, and `bind` for some names is left to `administrators`, which looks
    at the roles they are. PLACE is the namespace that the role is bound for, None the whole cluster."""
    rules = rules_of(role)
    every = [rule for rule in rules if "*" in rule["apiGroups"] and "*" in rule["resources"]]
    if any("*" in rule["verbs"] and not rule["resourceNames"] for rule in every):
        return [FULL]  # every other reason is a part of it
    found = {}
    for rule in rules:
        names = rule["resourceNames"]
        if special(rule, "escalate") or special(rule, "bind") and not names:
            found[GIVES] = True
        if special(rule, "impersonate") and (not names or names & known):
            found[ACTS] = True
    if any(WRITING & rule["verbs"] for rule in every):
        return [EVERY_KIND, *found]  # what follows is a part of it
    found.update(dict.fromkeys(writes_flux(role)))
    for rule in rules:
        names = rule["resourceNames"]
        if on(rule, ADMISSION, POLICY_KINDS, CHANGING):
            found[POLICIES] = True
        if place is None and on(rule, ADMISSION, WEBHOOK_KINDS, CHANGING):
            found[WEBHOOKS] = True
        if (place is None or place in HOMES) and tokens(rule) and (not names or names & known):
            found[TOKENS] = True
        if place in HOMES and not names and on(rule, "", ["secrets"], {"create"}):  # a token can be a Secret
            found[TOKENS] = True
        if place in HOMES and any(on(rule, group, kinds, WRITING) for group, kinds in PODS):
            found[RUNS] = True
    return list(found)


def by_name(role, given):
    """The names for which alone a role gives what GIVEN(rule) finds."""
    return {name for rule in rules_of(role) if given(rule) for name in rule["resourceNames"]}


def given_out(role):
    """{(whether it is a ClusterRole, its name)} of the roles that a role may give out, each for itself alone."""
    return {(kind == "clusterroles", name) for rule in rules_of(role) if special(rule, "bind")
            for kind in ("roles", "clusterroles") if {"*", kind} & rule["resources"] for name in rule["resourceNames"]}


def beyond(who, key, why):
    """The reasons for which WHO is not accepted, when it holds the role KEY."""
    return [one for one in why if one not in ACCEPTED_FOR.get(who, ()) or BY_ROLE.get(who, key) != key]


def administrators(ask, say=print):
    """Who holds one of `FAR` somewhere, or a role with the same reach under another name, and is not named above. The first token of
    this work is made only when there is none. SAY gets each full administrator that is accepted, with the reason, and what is only
    worth knowing."""
    roles = {(role["metadata"].get("namespace"), role["metadata"]["name"]): role
             for kind in (ROLES, NAMESPACED_ROLES) for role in ask(kind)}
    # A service account that is named without a namespace is one of the binding's own.
    bindings = [(resource, item, [(one["kind"], one.get("namespace") or (item["metadata"].get("namespace") if one["kind"] == "ServiceAccount" else None),
                                   one["name"]) for one in item.get("subjects") or []])
                for resource in AIMING[:2] for item in ask(resource)]
    known = KNOWN.union(*(names_of(who) for _, item, subjects in bindings for who in subjects if built_in(who, item["roleRef"])))
    # Of a role of any other namespace only Flux's objects are asked for.
    near = {key for key in roles if key[0] is None or key[0] in HOMES}
    # A ClusterRole can be given out for the whole cluster and in one of `HOMES`: either may make it an administrator's.
    reach = {key for key, role in roles.items() if (
        rights(role, key[0], known) or key[0] is None and rights(role, CONTROL_PLANE, known) if key in near else writes_flux(role))}
    # `bind` for some names alone counts when one of these roles is an administrator's itself. A Role gives out what counts in its own
    # namespace, a ClusterRole what counts in any.
    binds, gives = {key: names for key in near if (names := given_out(roles[key]))}, set()
    while far := [key for key, names in binds.items() if names & {*((True, name) for name in FAR), *(
            (place is None, name) for place, name in reach | gives if key[0] is None or place in (None, key[0]))}]:
        for key in far:
            del binds[key]
            gives.add(key)
    against, accepted = [], {}
    for resource, item, subjects in bindings:
        name = item["roleRef"]["name"]
        place = item["metadata"].get("namespace") if resource == AIMING[0] else None
        # A role of one namespace has its rules there, and not those of a ClusterRole with the same name.
        of_the_cluster = item["roleRef"].get("kind", "ClusterRole") == "ClusterRole"
        key = (None if of_the_cluster else place, name)
        role = roles.get(key, {})
        why = rights(role, place, known) if key in near else writes_flux(role)
        if key in gives and not {FULL, GIVES} & set(why):
            why.append(GIVES)
        by = name + (f" in the namespace {place} alone" if place else "")
        for who in subjects:
            full = FULL in why or of_the_cluster and name == "cluster-admin"
            if who in ADMINISTRATORS or built_in(who, item["roleRef"]):
                if full and who in ADMINISTRATORS:
                    accepted[who] = by, ADMINISTRATORS[who]
                continue
            holds = (f"{who[0]} {who[1] or '-'}/{who[2]} holds {name} by the {resource.partition('.')[0]} "
                     f"{item['metadata'].get('namespace', '-')}/{item['metadata']['name']}" + (", for that namespace" if place else ""))
            if of_the_cluster and name in FAR:
                against.append(f"{holds}: it {', and '.join(why or ['has a role of the API server that reaches over everything'])}")
                continue
            if more := beyond(who, key, why):
                against.append(f"{holds}: it {', and '.join(more)}")
                continue
            if full:
                accepted[who] = by, ACCEPTED_FOR[who][FULL]
                continue
            notes = []
            if key in binds:
                notes.append(("may give out these roles alone", {one for _, one in binds[key]}))
            if key in near:
                notes.append(("may act as these alone", by_name(role, lambda rule: special(rule, "impersonate"))))
            if place is None or place in HOMES:
                notes.append(("may make tokens of these accounts alone", by_name(role, tokens)))
            for note, names in notes:
                if names:
                    say(f"for information, no refusal: {holds}: it {note}: {', '.join(sorted(names))}")
    for (kind, namespace, name), (role, reason) in sorted(accepted.items(), key=str):
        say(f"accepted: {kind} {namespace or '-'}/{name} {FULL}, by {role}. The reason: {reason}")
    say(NO_AUDIT)
    return against


def live(ask, units, namespaces, trees):
    """ASK(resource) -> the list of that kind. -> what stands against the first unsuspend, in lines."""
    against = [f"the namespace {item['metadata']['name']} exists already" for item in ask("namespaces")
               if item["metadata"]["name"] in namespaces]
    for resource in AIMING:
        for item in ask(resource):
            name = f"{resource.partition('.')[0]} {item['metadata'].get('namespace', '-')}/{item['metadata']['name']}"
            spec = item.get("spec") or {}
            if resource == UNITS and item["metadata"].get("namespace") == "flux-system" and item["metadata"]["name"] in units:
                if spec.get("suspend") is not True:
                    against.append(f"{name} is not suspended")
                continue
            if hit := aims(item, namespaces):
                against.append(f"{name} aims at {hit}")
            # As Flux takes it: a path that is not there, or is empty, `./`, `.` or `/`, is the root of the source. Which source a unit
            # has is not asked, so one that applies the root of another repository is named too.
            path = posixpath.normpath("/" + str(spec.get("path") or "").lstrip("/")).rstrip("/") + "/"
            if resource == UNITS and any(f"/{tree}/".startswith(path) or path.startswith(f"/{tree}/") for tree in trees):
                against.append(f"{name} applies {spec.get('path') or 'the root of its source'}, which holds files of this work")
    return against


def kubectl(resource):
    done = subprocess.run(["kubectl", "--context", CONTEXT, "get", resource, "--all-namespaces", "--output", "json"],
                          capture_output=True, text=True, encoding="utf-8", timeout=120)
    if done.returncode and resource not in NEVER_NONE and re.fullmatch(r"error: the server doesn't have a resource type \"[\w.-]+\"\s*", done.stderr):
        return []  # a kind that this cluster does not serve
    if done.returncode:
        # What cannot be read is a no, and the message names the right that is missing.
        raise gate.Problem(f"{resource} cannot be listed: {done.stderr.strip()[-300:]}")
    items = json.loads(done.stdout)["items"]
    if not items and resource in NEVER_NONE:
        raise gate.Problem(f"{resource}: the list is empty, and the API server writes some of them itself")
    return items


def main(argv=None, stdin=None, opener=None, ask=kubectl):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    verbs = parser.add_subparsers(dest="verb", required=True)
    made = verbs.add_parser("make")
    made.add_argument("commit")
    made.add_argument("before")
    verbs.add_parser("compare").add_argument("--manifest")
    verbs.add_parser("live")
    verbs.add_parser("administrators")
    args = parser.parse_args(argv)
    try:
        if args.verb == "make":
            print(json.dumps(make(args.commit, listed_at(args.before)), indent=1, sort_keys=True))
            return 0
        if args.verb == "compare":
            token = (sys.stdin if stdin is None else stdin).readline().strip()
            given = Path(args.manifest).read_bytes().decode("utf-8") if args.manifest else None
            against = compare(token, given, opener)
        elif args.verb == "administrators":
            against = administrators(ask)
        else:
            import relay_agent_guards as guards
            units = {path.stem for path in (ROOT / "kubernetes/apps/clusters/ai").glob("relay-agent-*.yaml")}
            against = live(ask, units, set(guards.NAMESPACES), (*guards.TREES, guards.GUARDS.rpartition("/")[0]))
    except (gate.Problem, KeyError, ValueError, OSError, subprocess.SubprocessError) as problem:
        print(f"the final cut: {type(problem).__name__}: {problem}", file=sys.stderr)
        return 2
    for line in against:
        print(f"REFUSED: {line}", file=sys.stderr)
    print("the final cut: " + (f"{len(against)} against it" if against else "nothing stands against it"))
    return 1 if against else 0


if __name__ == "__main__":
    sys.exit(main())
