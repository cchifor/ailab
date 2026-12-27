"""workbricks-release, the image signer's guarded namespace (ADR 0051): what its admission guards trust and refuse.

1. R4 names every trust root the guards rely on: the kustomize-controller identity they admit is every Flux
   Kustomization without a spec.serviceAccountName, so R4 lists exactly the ones sourced from another repository,
   and exactly the in-repo RBAC that can change a Flux object (roles with Flux write verbs, their bindings, and
   bindings to cluster-admin, admin or edit, which Flux aggregates its write verbs into). Every manifest under
   kubernetes/apps is read; one that does not parse fails the test unless it is a known non-manifest.
2. A Job or CronJob Flux writes must carry the workbricks-release Kustomization's labels (name and namespace). An
   accident stop only: any Flux source can set the labels.
3. Every CONNECT subresource that reaches a pod (exec, attach, port-forward, pod and service proxy) is matched and
   refused.
4. ConfigMaps, which hold the signer's code and pinned keys, come only from Flux, and kube-root-ca.crt also from the
   controller-manager's root-ca-cert-publisher (creates and updates; the kind test runs both paths).
5. The Workbricks provision Job's pod template carries its script's hash, so a script-only change re-creates the Job
   (its kustomize.toolkit.fluxcd.io/force annotation makes Flux delete and re-create it).
6. The runbook's token steps for the signer's forge user (C6) mint a token only when OpenBao will take it, revoke one
   that was minted and not stored, and never the one OpenBao holds.
"""
from __future__ import annotations

import copy
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from functools import cache
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
APPS = ROOT / "kubernetes/apps"
GUARDS = APPS / "infrastructure/workbricks-release/admission-guards.yaml"
UNIT = APPS / "clusters/ai/workbricks-release.yaml"
ADR = ROOT / "docs/decisions/0051-workbricks-image-signing-and-admission.md"
RUNBOOK = ROOT / "docs/runbooks/workbricks-cell.md"
OPENBAO = APPS / "infrastructure/security/openbao/helmrelease.yaml"
PROVISION = APPS / "infrastructure/security/openbao/workbricks-c1-provision-job.yaml"
FLUX = "system:serviceaccount:flux-system:kustomize-controller"
FLUX_LABEL = "kustomize.toolkit.fluxcd.io/name"
FLUX_NS_LABEL = "kustomize.toolkit.fluxcd.io/namespace"
WRITE_VERBS = {"create", "update", "patch", "delete", "deletecollection", "*"}
# Files under kubernetes/apps that are not Kubernetes manifests, so they do not parse as one: a Helm chart's
# templates, and dsh's Cordis agent definitions (configMapGenerator inputs with custom YAML tags). Exact: a new
# unparsable file fails the test, and so does one of these once it parses.
NOT_MANIFESTS = {
    "apps/dsh/agent-teams/team-conductor.agent.cordis.yml",
    "apps/dsh/agent-teams/team-dsh-conductor.agent.cordis.yml",
    "apps/dsh/agent-teams/team-review.agent.cordis.yml",
    "apps/dsh/agent-teams/team-solo.agent.cordis.yml",
    "apps/dsh/cordis.patch.yml",
    "infrastructure/helmtest/hack/smoke-chart/templates/deployment.yaml",
    "infrastructure/helmtest/hack/smoke-chart/templates/service.yaml",
    "infrastructure/helmtest/hack/smoke-chart/templates/tests/test-connection.yaml",
}


def docs(path: Path) -> list[dict]:
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


@cache
def manifests() -> tuple[tuple[tuple[str, dict], ...], frozenset[str]]:
    """Every object in every manifest under kubernetes/apps (List items included), and the files that do not parse."""
    objects, unparsable = [], set()
    for path in sorted([*APPS.rglob("*.yaml"), *APPS.rglob("*.yml")]):
        rel = path.relative_to(APPS).as_posix()
        try:
            found = docs(path)
        except yaml.YAMLError:
            unparsable.add(rel)
            continue
        if not all(isinstance(d, dict) for d in found):
            unparsable.add(rel)
            continue
        for d in found:
            if str(d.get("kind", "")).endswith("List") and isinstance(d.get("items"), list):
                objects.extend((rel, item) for item in d["items"])
            else:
                objects.append((rel, d))
    return tuple(objects), frozenset(unparsable)


def identity(d: dict) -> tuple[str, str | None, str]:
    metadata = d.get("metadata") or {}
    return d["kind"], metadata.get("namespace"), metadata["name"]


FLUX_COMPONENTS = "clusters/ai/flux-system/gotk-components.yaml"


def flux_system_patched(objects):
    """The objects as Flux applies them: clusters/ai/flux-system/kustomization.yaml's JSON6902 patches applied to their
    targets in gotk-components.yaml (by kind and name). Only the operations it uses are known (test, add, remove); a
    target that is not exactly one object, or another operation, fails."""
    (kustomization,) = docs(APPS / "clusters/ai/flux-system/kustomization.yaml")
    out = [(path, copy.deepcopy(d) if path == FLUX_COMPONENTS else d) for path, d in objects]
    for entry in kustomization.get("patches") or []:
        target = entry["target"]
        (obj,) = [d for path, d in out if path == FLUX_COMPONENTS and d.get("kind") == target["kind"]
                  and d["metadata"]["name"] == target["name"]]
        for op in yaml.safe_load(entry["patch"]):
            *parents, last = op["path"].lstrip("/").split("/")
            node = obj
            for key in parents:
                node = node[int(key)] if isinstance(node, list) else node[key]
            if isinstance(node, list):
                index = len(node) if last == "-" else int(last)
            else:
                index = last
            if op["op"] == "test":
                assert node[index] == op["value"], f"{target}: {op}"
            elif op["op"] == "remove":
                del node[index]
            elif op["op"] == "add" and isinstance(node, list):
                node.insert(index, op["value"])
            elif op["op"] == "add":
                node[index] = op["value"]
            else:
                raise AssertionError(f"{target}: an operation this reader does not know: {op}")
    return out


def policy(name: str) -> dict:
    (found,) = [d for d in docs(GUARDS) if d["kind"] == "ValidatingAdmissionPolicy" and d["metadata"]["name"] == name]
    return found


def r4() -> str:
    text = ADR.read_text(encoding="utf-8")
    return text[text.index("- **R4, trust roots.**"):text.index("- **R5, availability.**")]


def named(text: str) -> set[str]:
    return set(re.findall(r"`([^`]+)`", text))


def r4_sources() -> dict[str, set[str]]:
    """R4's bullets "- from `source` ...: `unit`, ..., and `unit`;" as {source: units}."""
    return {source: named(units) for source, units in re.findall(r"- from `([^`]+)`[^:\n]*:(.*?);", r4(), re.S)}


class TrustRootsTest(unittest.TestCase):
    """ADR 0051, R4: every identity and object the guards end up trusting is named."""

    def test_every_manifest_parses_except_the_known_non_manifests(self):
        _, unparsable = manifests()
        self.assertEqual(set(unparsable), NOT_MANIFESTS)

    def test_the_guards_trust_the_kustomize_controller_and_r4_names_it(self):
        # If the trusted identity changes, R4's list below has to be redone for the new one.
        workloads = {v["name"]: v["expression"] for v in policy("workbricks-release-workloads")["spec"]["variables"]}
        stores = {v["name"]: v["expression"] for v in policy("workbricks-release-secret-stores")["spec"]["variables"]}
        self.assertEqual(workloads["flux"], f"variables.user == '{FLUX}'")
        self.assertIn(f"variables.user == '{FLUX}'", stores["fromFlux"])
        self.assertIn(FLUX, named(r4()))

    def test_r4_lists_exactly_the_kustomizations_that_apply_as_flux_from_another_repository(self):
        found: dict[str, set[str]] = {}
        own_account, trusted = set(), set()
        objects, _ = manifests()
        for _, d in objects:
            if d.get("kind") != "Kustomization" or not str(d.get("apiVersion", "")).startswith("kustomize.toolkit.fluxcd.io/"):
                continue
            kind, namespace, name = identity(d)
            spec = d["spec"]
            if spec.get("serviceAccountName"):
                own_account.add(name)
                continue
            source = spec["sourceRef"]
            key = f"{source['kind']}/{source.get('namespace', namespace)}/{source['name']}"
            trusted.add(key)
            # ailab itself, through its GitHub mirror; the second one takes main only with the forge's signature
            if key in ("GitRepository/flux-system/flux-system", "GitRepository/flux-system/relay-agent-verified"):
                continue
            found.setdefault(key, set()).add(name)
        listed = r4_sources()
        # R4's list was parsed, so the comparison below is not vacuous.
        self.assertTrue({"trueswarm-admin", "cloudlab", "muse-stream", "platform"} <= set(listed))
        self.assertEqual(found, {f"GitRepository/flux-system/{source}": units for source, units in listed.items()})
        (own,) = re.findall(r"On `clusters/ai` only ([^.]*?) apply as a ServiceAccount\s+of\s+their\s+own", r4())
        self.assertEqual(own_account, named(own))
        self.assertEqual(own_account, {"envoy-gateway-crds-upstream", "workbricks-c1"})
        # Each trusted source resolves to the repository R4 means: pointing one elsewhere needs a review here.
        urls = {f"{d['kind']}/{(d.get('metadata') or {}).get('namespace')}/{d['metadata']['name']}": d["spec"].get("url")
                for _, d in objects if str(d.get("apiVersion", "")).startswith("source.toolkit.fluxcd.io/")}
        gitea = "ssh://git@gitea-ssh.gitea.svc.cluster.local:2222/cchifor"
        self.assertEqual({key: urls.get(key) for key in trusted}, {
            "GitRepository/flux-system/flux-system": "https://github.com/cchifor/ailab.git",
            "GitRepository/flux-system/relay-agent-verified": "https://github.com/cchifor/ailab.git",
            "GitRepository/flux-system/trueswarm-admin": f"{gitea}/trueswarm-admin.git",
            "GitRepository/flux-system/cloudlab": f"{gitea}/cloudlab.git",
            "GitRepository/flux-system/muse-stream": f"{gitea}/muse-stream.git",
            "GitRepository/flux-system/platform": "ssh://git@github.com/cchifor/platform",
        })

    def test_r4_names_every_role_that_can_change_a_flux_object_and_every_binding_to_one(self):
        objects, _ = manifests()
        roles = {}
        for path, d in objects:
            if d.get("kind") not in ("Role", "ClusterRole"):
                continue
            # An aggregated role's rules are filled in by the cluster, so its file says nothing about them.
            self.assertNotIn("aggregationRule", d, f"{path}: {identity(d)}")
            for rule in d.get("rules") or []:
                groups = rule.get("apiGroups") or []
                if (any(g == "*" or g.endswith("toolkit.fluxcd.io") for g in groups)
                        and WRITE_VERBS & set(rule.get("verbs") or [])):
                    roles[identity(d)] = path
        self.assertEqual(roles, {
            ("ClusterRole", None, "crd-controller-flux-system"): "clusters/ai/flux-system/gotk-components.yaml",
            ("ClusterRole", None, "flux-edit-flux-system"): "clusters/ai/flux-system/gotk-components.yaml",
            ("ClusterRole", None, "headlamp-flux-safeops"): "apps/headlamp/rbac-flux.yaml",
        })
        # flux-edit-flux-system aggregates into the built-in admin and edit, so a binding to either is a grant too.
        flux_edit = next(d for _, d in objects if d.get("kind") == "ClusterRole"
                         and identity(d) == ("ClusterRole", None, "flux-edit-flux-system"))
        labels = flux_edit["metadata"]["labels"]
        self.assertEqual(labels["rbac.authorization.k8s.io/aggregate-to-admin"], "true")
        self.assertEqual(labels["rbac.authorization.k8s.io/aggregate-to-edit"], "true")
        granting = {name for _, _, name in roles} | {"cluster-admin", "admin", "edit"}
        # Each binding with its whole subject list, so a subject added to an existing binding fails too. As Flux
        # applies it: flux-system/kustomization.yaml patches crd-controller-flux-system.
        bindings = {identity(d): (d["roleRef"]["name"], {(s["kind"], s.get("namespace"), s["name"])
                                                         for s in d.get("subjects") or []})
                    for _, d in flux_system_patched(objects)
                    if d.get("kind") in ("RoleBinding", "ClusterRoleBinding") and d["roleRef"]["name"] in granting}

        def accounts(namespace: str, *names: str) -> set[tuple[str, str, str]]:
            return {("ServiceAccount", namespace, name) for name in names}

        self.assertEqual(bindings, {  # Flux's own controllers, then dsh and Headlamp
            ("ClusterRoleBinding", None, "cluster-reconciler-flux-system"):
                ("cluster-admin", accounts("flux-system", "kustomize-controller", "helm-controller")),
            ("ClusterRoleBinding", None, "crd-controller-flux-system"):
                ("crd-controller-flux-system", accounts("flux-system", "kustomize-controller", "helm-controller",
                                                        "source-controller", "notification-controller")),
            ("ClusterRoleBinding", None, "dsh-k8s-admin"): ("cluster-admin", accounts("dsh", "dsh-k8s-admin")),
            ("ClusterRoleBinding", None, "headlamp-flux-safeops"):
                ("headlamp-flux-safeops", accounts("headlamp", "headlamp")),
        })
        self.assertTrue({"headlamp-flux-safeops", "flux-edit-flux-system", "dsh-k8s-admin"} <= named(r4()))

    def test_the_flux_system_patches_refuse_remote_bases_and_name_no_missing_account(self):
        objects, _ = manifests()
        patched = flux_system_patched(objects)

        def one(found, kind, name):
            (d,) = [d for path, d in found if path == FLUX_COMPONENTS and d.get("kind") == kind
                    and d["metadata"]["name"] == name]
            return d

        # The file Flux generates names the three; the patch is what takes them out.
        raw = {s["name"] for s in one(objects, "ClusterRoleBinding", "crd-controller-flux-system")["subjects"]}
        gone = {"image-reflector-controller", "image-automation-controller", "source-watcher"}
        self.assertTrue(gone <= raw)
        kept = [s["name"] for s in one(patched, "ClusterRoleBinding", "crd-controller-flux-system")["subjects"]]
        self.assertEqual(kept, ["kustomize-controller", "helm-controller", "source-controller", "notification-controller"])
        # Every account the cluster-wide bindings of flux-system name is one this repository defines.
        defined = {d["metadata"]["name"] for _, d in patched
                   if d.get("kind") == "ServiceAccount" and (d.get("metadata") or {}).get("namespace") == "flux-system"}
        for binding in ("crd-controller-flux-system", "cluster-reconciler-flux-system"):
            named_here = {s["name"] for s in one(patched, "ClusterRoleBinding", binding)["subjects"]}
            self.assertLessEqual(named_here, defined, binding)
        self.assertFalse(gone & defined)
        (manager,) = one(patched, "Deployment", "kustomize-controller")["spec"]["template"]["spec"]["containers"]
        self.assertEqual(manager["name"], "manager")
        self.assertIn("--no-remote-bases=true", manager["args"])


class FluxLabelTest(unittest.TestCase):
    """A Job or CronJob Flux writes must come from the workbricks-release Kustomization (an accident stop)."""

    def setUp(self):
        self.policy = policy("workbricks-release-workloads")
        self.variables = {v["name"]: v["expression"] for v in self.policy["spec"]["variables"]}

    def test_the_labels_are_the_ones_flux_sets_for_the_workbricks_release_unit(self):
        # Flux labels what a Kustomization applies with its name and its namespace: both, so a Kustomization named
        # workbricks-release in another namespace (another tree's) does not pass either.
        (unit,) = docs(UNIT)
        self.assertEqual((unit["metadata"]["name"], unit["metadata"]["namespace"]), ("workbricks-release", "flux-system"))
        self.assertEqual(
            self.variables["fromThisUnit"],
            f"has(object.metadata.labels) && '{FLUX_LABEL}' in object.metadata.labels && "
            f"object.metadata.labels['{FLUX_LABEL}'] == 'workbricks-release' && "
            f"'{FLUX_NS_LABEL}' in object.metadata.labels && "
            f"object.metadata.labels['{FLUX_NS_LABEL}'] == 'flux-system'")

    def test_flux_writes_of_jobs_and_cronjobs_need_the_label(self):
        expressions = [v["expression"] for v in self.policy["spec"]["validations"]]
        self.assertIn("!(request.kind.kind in ['Job', 'CronJob']) || !variables.flux || variables.fromThisUnit",
                      expressions)
        jobs = [r for r in self.policy["spec"]["matchConstraints"]["resourceRules"] if r["apiGroups"] == ["batch"]]
        self.assertEqual(jobs, [{"apiGroups": ["batch"], "apiVersions": ["*"], "operations": ["CREATE", "UPDATE"],
                                 "resources": ["jobs", "cronjobs"]}])


class ConnectTest(unittest.TestCase):
    """No exec, attach, port-forward or pod or service proxy in workbricks-release: the signer's pod holds a token."""

    def setUp(self):
        self.policy = policy("workbricks-release-workloads")

    def test_every_connect_subresource_that_reaches_a_pod_is_matched(self):
        # services/proxy reaches the ports of the pods a Service here selects, as pods/proxy does.
        connect = [r for r in self.policy["spec"]["matchConstraints"]["resourceRules"] if r["operations"] == ["CONNECT"]]
        self.assertEqual(connect, [{"apiGroups": [""], "apiVersions": ["*"], "operations": ["CONNECT"],
                                    "resources": ["pods/exec", "pods/attach", "pods/portforward", "pods/proxy",
                                                  "services/proxy"]}])

    def test_every_matched_connect_subresource_is_refused(self):
        connect = [r for r in self.policy["spec"]["matchConstraints"]["resourceRules"] if r["operations"] == ["CONNECT"]]
        subresources = {res.split("/", 1)[1] for rule in connect for res in rule["resources"]}
        (deny,) = [v["expression"] for v in self.policy["spec"]["validations"] if "variables.sub in" in v["expression"]]
        refused = set(re.findall(r"'([a-z]+)'", re.search(r"variables\.sub in \[([^\]]*)\]", deny).group(1)))
        self.assertTrue(deny.startswith("!("))
        self.assertEqual(subresources - refused, set())
        self.assertIn("proxy", refused)



class ConfigMapGuardTest(unittest.TestCase):
    """ADR 0051: whoever writes a ConfigMap in workbricks-release chooses the signer's code (configMapGenerator
    workbricks-image-signer), so the guard admits Flux and, for kube-root-ca.crt alone, the root-CA publisher."""

    def test_configmaps_come_only_from_flux_and_the_root_ca_publisher(self):
        guard = policy("workbricks-release-configmaps")
        spec = guard["spec"]
        self.assertEqual(spec["failurePolicy"], "Fail")
        self.assertEqual(spec["matchConstraints"]["namespaceSelector"],
                         {"matchLabels": {"kubernetes.io/metadata.name": "workbricks-release"}})
        self.assertEqual(spec["matchConstraints"]["resourceRules"], [
            {"apiGroups": [""], "apiVersions": ["*"], "operations": ["CREATE", "UPDATE"], "resources": ["configmaps"]}])
        (rule,) = spec["validations"]
        expr = " ".join(rule["expression"].split())
        self.assertEqual(set(re.findall(r"'(system:[^']+)'", expr)),
                         {FLUX, "system:serviceaccount:kube-system:root-ca-cert-publisher"})
        self.assertIn("(request.userInfo.username == 'system:serviceaccount:kube-system:root-ca-cert-publisher' && "
                      "object.metadata.name == 'kube-root-ca.crt')", expr)
        (binding,) = [d for d in docs(GUARDS) if d["kind"] == "ValidatingAdmissionPolicyBinding"
                      and d["spec"]["policyName"] == "workbricks-release-configmaps"]
        self.assertEqual(binding["spec"]["validationActions"], ["Deny"])
        # The signer's ConfigMap is in the guarded namespace.
        unit = yaml.safe_load((GUARDS.parent / "kustomization.yaml").read_text())
        (gen,) = [g for g in unit["configMapGenerator"] if g["name"] == "workbricks-image-signer"]
        self.assertEqual(gen["namespace"], "workbricks-release")

class ProvisionScriptHashTest(unittest.TestCase):
    """The provision Job's pod template carries its script's hash, so a script-only change re-creates the Job."""

    def setUp(self):
        objects = docs(PROVISION)
        (self.configmap,) = [d for d in objects if d["kind"] == "ConfigMap"]
        (self.job,) = [d for d in objects if d["kind"] == "Job"]

    def test_the_pod_template_carries_the_scripts_hash(self):
        # The recipe in the Job's comment: yq -r '... .data."provision.sh"' | sha256sum | cut -c1-12. `yq -r` adds a
        # newline after the value, so the hashed bytes are the value plus one newline.
        script = self.configmap["data"]["provision.sh"]
        want = hashlib.sha256((script + "\n").encode("utf-8")).hexdigest()[:12]
        self.assertEqual(self.job["spec"]["template"]["metadata"]["annotations"]["checksum/provision-script"], want)

    def test_the_script_is_the_configmaps_only_key(self):
        # The hash covers provision.sh only, which is enough while nothing else the Job mounts from the ConfigMap.
        self.assertEqual(set(self.configmap["data"]), {"provision.sh"})
        self.assertNotIn("binaryData", self.configmap)

    def test_flux_re_creates_the_job_when_its_template_changes(self):
        # A Job's pod template is immutable: without force, Flux fails to apply the new hash instead of re-running.
        self.assertEqual(self.job["metadata"]["annotations"]["kustomize.toolkit.fluxcd.io/force"], "enabled")
        self.assertNotIn("checksum/provision-script", self.job["metadata"]["annotations"])
        volumes = {v["name"]: v for v in self.job["spec"]["template"]["spec"]["volumes"]}
        self.assertEqual(volumes["script"]["configMap"]["name"], self.configmap["metadata"]["name"])


class ForgeReaderTokenTest(unittest.TestCase):
    """The runbook's own steps 3 and 4 for C6, run in bash against fake kubectl, bao and curl. The fake bao answers as
    the pinned OpenBao 2.6.2 does: `put -cas=0` writes only when the document has no version (a deleted one counts, a
    document with metadata alone does not), and `patch` only over a live version."""

    NEW, OLD = "a" * 32 + "11112222", "b" * 32 + "deadbeef"
    # MINT_RC=1: Gitea makes the token and its answer is lost.
    # Files the fakes share: tokens (Gitea's list), stored (what OpenBao holds), log (what was done), argv.
    # STORE=down: a write fails; lost: it is made and its answer lost; late: made after the read-back (`mv pending stored`).
    # LAND=list: a late write is made when step 4 lists the tokens, after its own look at OpenBao.
    # LIST=after: the list fails once a revoke was sent.
    FAKES = {
        "kubectl": """
            for a; do [ "$p" = --token-name ] && n=$a; p=$a; done
            echo "mint $n" >> log; echo "$((6 + $(grep -c ^mint log))) $n 11112222" >> tokens
            [ "${MINT_RC:-0}" = 0 ] || exit "$MINT_RC"; echo """ + NEW,
        "bao": """
            case "$*" in
            "kv metadata get"*) v=2; at=; gone=false
              case $DOC in
              none) echo "No value found at af/metadata/workbricks/release/forge" >&2; exit 2;;
              unreadable) echo "Error making API request." >&2; exit 2;;
              empty) echo '{"data":{"current_version":0,"versions":{}}}'; exit;;
              deleted) at=2026-12-26T10:17:32Z;;
              destroyed) gone=true;; esac
              echo '{"data":{"current_version":2,"versions":{"1":{"deletion_time":"","destroyed":false},
                "2":{"deletion_time":"'$at'","destroyed":'$gone'}}}}';;
            "kv get"*) [ "${READ:-up}" = up ] || { echo "Error making API request." >&2; exit 2; }
              cat stored 2>/dev/null || { echo "No value found at af/data/workbricks/release/forge" >&2; exit 2; };;
            "kv put"*|"kv patch"*) new=$(cat)
              case "$DOC/$*" in none/"kv put -cas=0 "*|empty/"kv put -cas=0 "*|live/"kv patch "*) ;; *) exit 2;; esac
              case $STORE in up|lost) echo "$new" > stored; echo store >> log;; late) echo "$new" > pending;; esac
              [ $STORE = up ] || { echo "context deadline exceeded" >&2; exit 2; };;
            esac""",
        "curl": """
            cat >/dev/null; for url; do :; done
            case "$*" in
            *"-X DELETE"*) echo "revoke ${url##*/}" >> log; [ "${REVOKE:-up}" = up ] && sed -i "/^${url##*/} /d" tokens;;
            */tokens) [ "$LAND" != list ] || mv pending stored 2>/dev/null
              case ${LIST:-up} in down) exit 22;; after) ! grep -q ^revoke log || exit 22;; esac
              jq -Rn '[inputs / " " | {id: .[0] | tonumber, name: .[1], token_last_eight: .[2]}]' tokens;;
            esac""",
    }

    LATER = "SECONDS=$SAFE_AT"  # the wait after a failed step 3 is over (SECONDS: bash's clock of the shell)

    @classmethod
    def setUpClass(cls):
        missing = [tool for tool in ("bash", "jq", "openssl", "sha256sum") if not shutil.which(tool)]
        if not shutil.which("base64") or subprocess.run(["base64", "-w0"], input=b"", capture_output=True).returncode:
            missing.append("GNU base64 (-w0)")
        if missing:  # a failure, not a skip: a run without these checks must not look like a passed one
            raise AssertionError(f"the runbook's token steps need these on PATH: {', '.join(missing)}")

    def steps(self, w: str, doc: str, *order: int | str, created: str = "1", **env: str) -> tuple[list[str], str]:
        """What the steps in `order` (3, 4, or shell to run between them; 3 then 4 unless given), pasted into one shell,
        did (mint, store, revoke <id>) and what they printed. self.names: the token names minted; self.live: Gitea's
        token ids at the end."""
        section = RUNBOOK.read_text(encoding="utf-8").split("## ADR 0051: the signer's forge user (C6)")[1]
        block = section.split("```bash\n")[1].split("```")[0]
        three, four = re.fullmatch(r".*?(# 3\. Its token.*?)(# 4\. A rotation.*)", block, re.S).groups()
        if w == "patch":
            self.assertEqual(three.count("\n# W=patch "), 1)
            three = three.replace("\n# W=patch ", "\nW=patch ")
        order = order or (3, 4)
        script = "\n".join({3: three, 4: four}.get(step, step) for step in order)
        with tempfile.TemporaryDirectory() as tmp:
            at = Path(tmp)
            for name, body in self.FAKES.items():
                (at / name).write_text('#!/bin/bash\necho "$*" >> argv' + body + "\n", encoding="utf-8")
                (at / name).chmod(0o755)
            (at / "log").touch()
            (at / "tokens").write_text("3 wbrr-old deadbeef\n")
            if doc == "live":
                (at / "stored").write_text(self.OLD + "\n")
            r = subprocess.run(["bash", "-c", f"U=workbricks-release-reader; K=kubectl; GP=g; CREATED={created}\n{script}"],
                               input="admin\npw\n\n" * order.count(4), capture_output=True, text=True, cwd=tmp, timeout=60,
                               env={**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}", "DOC": doc, "STORE": "up", **env})
            log, out = (at / "log").read_text().splitlines(), r.stdout + r.stderr
            self.names = [line.split(" ", 1)[1] for line in log if line.startswith("mint ")]
            self.live = [line.split()[0] for line in (at / "tokens").read_text().splitlines()]
            for token in (self.NEW, self.OLD):  # neither printed nor in a command line
                self.assertNotIn(token, out + (at / "argv").read_text())
            return ["mint" if line.startswith("mint ") else line for line in log], out

    def test_a_token_is_minted_only_when_openbao_will_take_it(self):
        for w, doc in (("put", "none"), ("put", "empty"), ("patch", "live")):
            with self.subTest(w=w, doc=doc):
                did, out = self.steps(w, doc)
                self.assertEqual((did, self.live), (["mint", "store", "revoke 3"], ["7"]), out)
        for w, doc in (("put", "live"), ("put", "deleted"), ("put", "destroyed"), ("put", "unreadable"),
                       ("patch", "none"), ("patch", "empty"), ("patch", "deleted"), ("patch", "destroyed"),
                       ("patch", "unreadable")):
            with self.subTest(w=w, doc=doc):
                did, out = self.steps(w, doc)
                self.assertEqual(did, [], out)
                self.assertRegex(out, "NOTHING MINTED.*" + {"empty": "none", "unreadable": "not readable"}.get(doc, doc))
                self.assertNotIn("GENERATE FAILED", out)
                self.assertIn("NOTHING REVOKED: what OpenBao holds was not minted in this shell", out)
        did, out = self.steps("patch", "live", created="0")  # an account nobody confirmed
        self.assertEqual(did, [], out)
        self.assertIn("ACCOUNT NOT CONFIRMED", out)
        self.assertNotIn("GENERATE FAILED", out)

    def test_a_token_that_was_not_stored_is_the_only_one_revoked(self):
        for env, said in (({"STORE": "down"}, "STORE FAILED"), ({"MINT_RC": "1"}, "GENERATE FAILED")):
            for w, doc in (("put", "none"), ("patch", "live")):
                with self.subTest(said=said, w=w):
                    did, out = self.steps(w, doc, 3, self.LATER, 4, **env)
                    self.assertEqual((did, self.live), (["mint", "revoke 7"], ["3"]), out)
                    self.assertRegex(out, f"{said}.*{self.names[0]}")

    def test_a_failed_write_that_was_made_all_the_same_does_not_cost_the_stored_token(self):
        for w, doc in (("put", "none"), ("patch", "live")):
            with self.subTest(w=w):  # the read-back finds the new token: a rotation like any other
                did, out = self.steps(w, doc, STORE="lost")
                self.assertEqual((did, self.live), (["mint", "store", "revoke 3"], ["7"]), out)
                self.assertNotIn("STORE FAILED", out)
        # Made only after step 3 looked: step 4 looks again, and leaves the old token until the new one is checked.
        did, out = self.steps("patch", "live", 3, "mv pending stored", self.LATER, 4, STORE="late")
        self.assertEqual((did, self.live), (["mint"], ["3", "7"]), out)
        self.assertIn(f"{self.names[0]} IS STORED", out)
        did, out = self.steps("patch", "live", 3, "mv pending stored", self.LATER, 4, 4, STORE="late")
        self.assertEqual((did, self.live), (["mint", "revoke 3"], ["7"]), out)

    def test_step_4_revokes_nothing_while_a_failed_write_may_still_be_made(self):
        # The write is made between step 4's look at OpenBao and its revoke. Looking again cannot close that gap, waiting
        # does: step 4 looks only when OpenBao has given the request up.
        did, out = self.steps("patch", "live", 3, 4, "mv pending stored", self.LATER, 4, 4, STORE="late", LAND="list")
        self.assertEqual((did, self.live), (["mint", "revoke 3"], ["7"]), out)
        self.assertRegex(out, f"(?s)NOTHING REVOKED: .*{self.names[0]} may still .*{self.names[0]} IS STORED.*GONE")
        # Up to the last seconds of the wait, and from step 4's first run on when step 3 was cut off (Ctrl-C) before it
        # noted the time.
        for before in ("SECONDS=$((SAFE_AT - 20))", "SAFE_AT="):
            with self.subTest(before=before):
                did, out = self.steps("patch", "live", 3, before, 4, STORE="down")
                self.assertEqual((did, self.live), (["mint"], ["3", "7"]), out)
                did, out = self.steps("patch", "live", 3, before, 4, self.LATER, 4, STORE="down")
                self.assertEqual((did, self.live), (["mint", "revoke 7"], ["3"]), out)

    def test_the_wait_is_longer_than_openbao_lets_a_request_run(self):
        # OpenBao 2.6.2 cancels a request after 90 s, unless its configuration says otherwise (default_max_request_duration,
        # or max_request_duration of a listener). Ours does not; whoever sets one looks at the wait in step 3 as well.
        self.assertNotIn("max_request_duration", OPENBAO.read_text(encoding="utf-8"))
        _, out = self.steps("patch", "live", 3, 'echo "wait: $((SAFE_AT - SECONDS))."', STORE="down")
        wait = int(re.search(r"wait: (-?\d+)\.", out).group(1))
        self.assertTrue(110 <= wait <= 120, out)  # 90 s and a margin of 30 s, less what this test took

    def test_nothing_is_revoked_while_openbao_does_not_say_what_it_holds(self):
        for store, then in (("lost", ["mint", "store"]), ("down", ["mint", "revoke 7"])):
            with self.subTest(store=store):
                did, out = self.steps("patch", "live", 3, self.LATER, 4, STORE=store, READ="down")
                self.assertEqual(self.live, ["3", "7"], out)
                self.assertRegex(out, f"STORE UNCLEAR.*{self.names[0]}")
                self.assertIn("NOTHING REVOKED", out)
                did, out = self.steps("patch", "live", 3, self.LATER, 4, "export READ=up", 4, STORE=store, READ="down")
                self.assertEqual(did, then, out)
        did, out = self.steps("patch", "live", 3, self.LATER, 4, MINT_RC="1", READ="down")
        self.assertEqual((did, self.live), (["mint"], ["3", "7"]), out)
        self.assertRegex(out, f"NOTHING REVOKED.*{self.names[0]}")
        # A name set by hand in a new shell: nothing there says it is not the stored token's.
        did, out = self.steps("patch", "live", "N=wbrr-old", 3, 4)
        self.assertEqual((did, self.live), ([], ["3"]), out)

    def test_two_runs_in_the_same_second_mint_under_different_names(self):
        same = "date() { echo 20261226101732; }"
        did, out = self.steps("patch", "live", same, 3, 3)
        self.assertEqual(did, ["mint", "store"] * 2, out)
        for name in self.names:
            self.assertRegex(name, r"^wbrr-20261226101732-[0-9a-f]{8}$")
        self.assertEqual(len(set(self.names)), 2, self.names)
        did, out = self.steps("patch", "live", "openssl() { return 1; }", 3, 4)  # no suffix, no token
        self.assertEqual(did, [], out)
        self.assertIn("NOTHING MINTED", out)

    def test_step_4_says_whether_the_token_is_gone_and_keeps_its_name_until_then(self):
        kept = 'echo "kept: $N."'
        for env, said, did_first in (({"LIST": "down"}, "LIST FAILED", []), ({"LIST": "after"}, "LIST FAILED", ["revoke 7"]),
                                     ({"REVOKE": "down"}, "STILL LIVE", ["revoke 7"]), ({}, "GONE", ["revoke 7"])):
            with self.subTest(env=env):
                did, out = self.steps("patch", "live", 3, self.LATER, 4, kept, STORE="down", **env)
                self.assertEqual(did, ["mint", *did_first], out)
                self.assertRegex(out, f"{said}.*{self.names[0]}")
                self.assertIn(f"kept: {'' if said == 'GONE' else self.names[0]}.", out)
        did, out = self.steps("patch", "live", 3, self.LATER, 4, "export LIST=up", 4, kept, STORE="down", LIST="down")
        self.assertEqual((did, self.live), (["mint", "revoke 7"], ["3"]), out)
        self.assertRegex(out, r"(?s)LIST FAILED.*GONE.*kept: \.")
        # The same for the tokens a rotation revokes.
        self.assertIn("LIST FAILED", self.steps("patch", "live", LIST="down")[1])
        self.assertIn("STILL LIVE", self.steps("patch", "live", REVOKE="down")[1])

    def test_step_3_again_does_not_lose_the_name_of_a_token_not_stored(self):
        did, out = self.steps("patch", "live", 3, "export STORE=up", 3, self.LATER, 4, STORE="down")
        self.assertEqual((did, self.live), (["mint", "revoke 7"], ["3"]), out)
        did, out = self.steps("patch", "live", 3, self.LATER, 4, "export STORE=up", 3, STORE="down")
        self.assertEqual(did, ["mint", "revoke 7", "mint", "store"], out)


if __name__ == "__main__":
    unittest.main()
