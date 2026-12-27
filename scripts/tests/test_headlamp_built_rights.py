"""Headlamp's ServiceAccount only reads, and reads no Secret (ADR 0015): computed from what Flux applies.

test_headlamp_rights.py reads the files and runs everywhere. This module builds every Flux unit of this repository, as
Flux does, takes every role that is bound to the account or to a group it is in, and refuses each verb but get, list and
watch, each read of a Secret, and each subresource that opens a pod or a node. No name of a role or of a file counts.

What it does not see: what a chart renders (but for Headlamp's own release, whose values are checked here), what a Flux unit
changes after the build (spec.patches), what the trees of other repositories bind, and the defaults of Kubernetes itself.
The answer for those is the cluster's:
kubectl --context admin@ai auth can-i --list --as=system:serviceaccount:headlamp:headlamp \
  --as-group=system:serviceaccounts --as-group=system:serviceaccounts:headlamp --as-group=system:authenticated

Run: python -m unittest scripts.tests.test_headlamp_built_rights
It needs kustomize. HEADLAMP_RIGHTS_KUSTOMIZE=docker takes manifest-lint's pinned image (.gitea/workflows/manifests.yaml).
"""
import concurrent.futures
import functools
import importlib.util
import os
import pathlib
import re
import shutil
import subprocess
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
CLUSTER = "kubernetes/apps/clusters/ai"  # what Flux itself is pointed at: plain files, and flux-system as a unit
LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
READS = {"get", "list", "watch"}
# For exec, attach, port-forward and proxy a GET is enough, so a subresource is named here or refused.
TO_LOOK_AT = {"pods/log"}
RBAC = {"ClusterRole", "ClusterRoleBinding", "Role", "RoleBinding"}


def docker():
    return os.environ.get("HEADLAMP_RIGHTS_KUSTOMIZE") == "docker"


def kustomize(path):
    """What `kustomize build` makes of a unit. A build that fails is an error, never an empty answer."""
    command = ["kustomize", "build", path]
    if docker():
        image, = re.findall(r'^KUSTOMIZE_IMAGE="(.*)"$', (ROOT / "scripts/manifest-lint.sh").read_text(encoding="utf-8"), re.M)
        command = ["docker", "run", "--rm", "--network", "none", "-v", f"{ROOT}:/work:ro", "-w", "/work", image, "build", path]
    done = subprocess.run(command, cwd=ROOT, capture_output=True, timeout=300)
    if done.returncode:
        raise AssertionError(f"{path}: kustomize build failed: {done.stderr.decode()}")
    return done.stdout.decode()


def units():
    """The folders that Flux applies from this repository: manifest-lint's list, and Flux's own unit."""
    spec = importlib.util.spec_from_file_location("manifest_paths", ROOT / "scripts/manifest-paths.py")
    paths = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(paths)
    return [f"{CLUSTER}/flux-system", *paths.discover_paths()]


def inside(value):
    """Every mapping in an object: a List's items, a role that a chart takes as a value, a template of another operator."""
    if isinstance(value, dict):
        yield value
        value = list(value.values())
    for one in value if isinstance(value, list) else []:
        yield from inside(one)


def chart(release):
    return (((release.get("spec") or {}).get("chart") or {}).get("spec") or {}).get("chart")


def pick(text):
    """The roles, the bindings and Headlamp's release in a stream of manifests."""
    for doc in re.split(r"(?m)^---.*$", text):
        if "Role" in doc or "roleRef" in doc or "headlamp" in doc:
            for one in inside(yaml.load(doc, Loader=LOADER)):
                if one.get("kind") in RBAC and isinstance(one.get("metadata"), dict):
                    yield one
                elif one.get("kind") == "HelmRelease" and chart(one) == "headlamp":
                    yield one


@functools.lru_cache(maxsize=None)
def built():
    """(the units, what pick() finds in all of them)."""
    names = units()
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        texts = list(pool.map(kustomize, names))
    texts += [path.read_text(encoding="utf-8") for path in sorted((ROOT / CLUSTER).glob("*.yaml"))]
    return names, [one for text in texts for one in pick(text)]


def rights(found, name="headlamp", namespace="headlamp"):
    """(role, rule) of everything that is bound to the account, in the cluster or in one namespace. The rule is None where
    nobody can read here what the role holds: it is not in the build, or the cluster puts it together from others."""
    groups = {"system:serviceaccounts", f"system:serviceaccounts:{namespace}", "system:authenticated"}
    rules = {}
    for d in found:
        if d["kind"] in ("ClusterRole", "Role"):
            key = d["kind"], d["metadata"].get("namespace") if d["kind"] == "Role" else None, d["metadata"]["name"]
            rules.setdefault(key, []).extend([None] if "aggregationRule" in d else d.get("rules") or [])
    for d in found:
        if d["kind"] not in ("ClusterRoleBinding", "RoleBinding"):
            continue
        for subject in d.get("subjects") or []:
            kind, who = subject.get("kind"), subject.get("name")
            if (kind == "ServiceAccount" and (who, subject.get("namespace", namespace)) == (name, namespace)
                    or kind == "User" and who == f"system:serviceaccount:{namespace}:{name}"
                    or kind == "Group" and who in groups):
                ref = d["roleRef"]
                where = d["metadata"].get("namespace") if ref["kind"] == "Role" else None
                yield from ((ref["name"], rule) for rule in rules.get((ref["kind"], where, ref["name"]), [None]))
                break


def too_much(rule):
    """Why the account may not have this rule, or nothing."""
    if rule is None:
        return "what this role holds is not in the build"
    verbs, groups, resources = (set(rule.get(key) or []) for key in ("verbs", "apiGroups", "resources"))
    if verbs - READS:
        return f"more than reading: {', '.join(sorted(verbs - READS))}"
    if groups & {"", "*"} and resources & {"secrets", "*"}:
        return "a read of Secrets"
    ways = {name for name in resources if "/" in name} - TO_LOOK_AT
    return f"a way into a pod, a node or a service: {', '.join(sorted(ways))}" if ways else ""


def faults(found, **account):
    return [f"{role}: {why}: {rule}" for role, rule in rights(found, **account) for why in [too_much(rule)] if why]


class Built(unittest.TestCase):
    def setUp(self):
        if not docker() and not shutil.which("kustomize"):
            self.skipTest("no kustomize here; .gitea/workflows/manifests.yaml runs this with manifest-lint's image")

    def release(self):
        release, = (d for d in built()[1] if d["kind"] == "HelmRelease")
        return release

    def test_the_account_only_reads_and_reads_no_secret(self):
        release = self.release()
        account = {"name": release["spec"]["values"]["serviceAccount"]["name"], "namespace": release["metadata"]["namespace"]}
        names, found = built()
        self.assertGreater(len(names), 40)
        self.assertIn("cluster-reconciler-flux-system", {d["metadata"]["name"] for d in found}, "Flux's own unit was not read")
        self.assertGreater(len(list(rights(found, **account))), 3, "the account's own role was not found")
        self.assertEqual(faults(found, **account), [])

    def test_the_chart_adds_no_right(self):
        """The chart makes a binding of its own unless it is told not to, and takes whole manifests as a value."""
        spec = self.release()["spec"]
        self.assertIs(spec["values"]["clusterRoleBinding"]["create"], False)
        self.assertEqual({"extraManifests"} & set(spec["values"]), set())
        self.assertEqual({"valuesFrom", "postRenderers"} & set(spec), set())


class TheCheckItself(unittest.TestCase):
    """What `faults` refuses, on roles made here. It needs no build."""

    ACCOUNT = {"kind": "ServiceAccount", "name": "headlamp", "namespace": "headlamp"}

    @staticmethod
    def bound(subject, *rules, kind="ClusterRole", binding="ClusterRoleBinding", **role):
        return [{"kind": kind, "metadata": {"name": "any-name", "namespace": "a"}, "rules": list(rules), **role},
                {"kind": binding, "metadata": {"name": "b", "namespace": "a"}, "roleRef": {"kind": kind, "name": "any-name"},
                 "subjects": [{"kind": "ServiceAccount", "name": "somebody", "namespace": "else"}, subject]}]

    @staticmethod
    def rule(group, name, *verbs, **more):
        return {"apiGroups": [group], "resources": [name], "verbs": list(verbs), **more}

    def test_a_rule_that_is_too_much_is_refused(self):
        rule = self.rule
        for one in (
                rule("kustomize.toolkit.fluxcd.io", "kustomizations", "patch"),
                rule("helm.toolkit.fluxcd.io", "helmreleases", "get", "patch"),
                rule("source.toolkit.fluxcd.io", "gitrepositories", "update"),
                rule("source.toolkit.fluxcd.io", "gitrepositories", "patch", resourceNames=["one"]),
                rule("", "pods", "create"), rule("batch", "jobs", "create"), rule("", "events", "delete"),
                rule("", "serviceaccounts/token", "create"), rule("", "serviceaccounts", "impersonate"),
                rule("rbac.authorization.k8s.io", "clusterroles", "bind"), rule("rbac.authorization.k8s.io", "roles", "escalate"),
                rule("apps", "deployments", "*"), {"nonResourceURLs": ["*"], "verbs": ["*"]},
                rule("", "secrets", "get"), rule("", "secrets", "watch"), rule("", "secrets", "list", resourceNames=["one"]),
                rule("*", "secrets", "get"), rule("*", "*", "get", "list", "watch"), rule("", "*", "get"),
                rule("", "pods/exec", "get"), rule("", "pods/portforward", "get"), rule("", "pods/proxy", "get"),
                rule("", "services/proxy", "get"), rule("", "nodes/proxy", "get"), rule("", "*/proxy", "get")):
            with self.subTest(rule=one):
                self.assertEqual(len(faults(self.bound(self.ACCOUNT, one))), 1)

    def test_reading_is_accepted(self):
        for one in (self.rule("", "pods", "get", "list", "watch"), self.rule("", "pods/log", "get"),
                    self.rule("kustomize.toolkit.fluxcd.io", "*", "get", "list", "watch"),
                    {"nonResourceURLs": ["*"], "verbs": ["get"]}):
            with self.subTest(rule=one):
                self.assertEqual(faults(self.bound(self.ACCOUNT, one)), [])

    def test_every_way_to_be_bound_counts(self):
        patch = self.rule("kustomize.toolkit.fluxcd.io", "kustomizations", "patch")
        subjects = [self.ACCOUNT, {"kind": "User", "name": "system:serviceaccount:headlamp:headlamp"}] + [
            {"kind": "Group", "name": name} for name in (
                "system:serviceaccounts", "system:serviceaccounts:headlamp", "system:authenticated")]
        for subject in subjects:
            for kind, binding in (("ClusterRole", "ClusterRoleBinding"), ("ClusterRole", "RoleBinding"), ("Role", "RoleBinding")):
                with self.subTest(subject=subject, role=kind, binding=binding):
                    self.assertEqual(len(faults(self.bound(subject, patch, kind=kind, binding=binding))), 1)
        for subject in ({**self.ACCOUNT, "namespace": "else"}, {"kind": "Group", "name": "system:serviceaccounts:else"}):
            with self.subTest(subject=subject):
                self.assertEqual(faults(self.bound(subject, patch)), [])

    def test_a_role_that_cannot_be_read_here_is_refused(self):
        together = {"aggregationRule": {"clusterRoleSelectors": [{"matchLabels": {"a": "b"}}]}}
        self.assertEqual(len(faults(self.bound(self.ACCOUNT, **together))), 1)
        self.assertEqual(len(faults(self.bound(self.ACCOUNT)[1:])), 1)  # cluster-admin, admin, edit, view: Kubernetes's own

    def test_a_binding_inside_another_object_is_found(self):
        role, binding = self.bound(self.ACCOUNT, self.rule("", "secrets", "get"))
        for holder in ({"kind": "List", "items": [role, binding]},
                       {"kind": "HelmRelease", "spec": {"values": {"extraObjects": [role, binding]}}}):
            with self.subTest(holder["kind"]):
                self.assertEqual(len(faults(list(pick("---\n" + yaml.safe_dump(holder))))), 1)


class BuiltInCi(unittest.TestCase):
    def test_the_manifests_workflow_runs_it_with_the_pinned_image(self):
        workflow = yaml.safe_load((ROOT / ".gitea/workflows/manifests.yaml").read_text(encoding="utf-8"))
        step, = (s for s in workflow["jobs"]["manifests"]["steps"] if "test_headlamp_built_rights" in s.get("run", ""))
        self.assertEqual({k: v for k, v in step.items() if k != "name"}, {"shell": "bash", "run": (  # no `if`, no `|| true`
            "set -euo pipefail\ncd scripts/tests\n"
            "HEADLAMP_RIGHTS_KUSTOMIZE=docker python3 -B -m unittest -v test_headlamp_built_rights.Built\n")})


if __name__ == "__main__":
    unittest.main()
