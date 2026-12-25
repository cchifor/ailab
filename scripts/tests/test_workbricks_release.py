"""workbricks-release, the image signer's guarded namespace (ADR 0051): what its admission guards trust and refuse.

1. R4 names every trust root the guards rely on: the kustomize-controller identity they admit is every Flux
   Kustomization on clusters/ai without a spec.serviceAccountName, so each one sourced from another repository is
   named, and so is every in-repo RBAC grant that can change a Flux object.
2. A Job or CronJob Flux writes must carry the workbricks-release Kustomization's label. An accident stop only: any
   Flux source can set the label.
3. Every pod CONNECT subresource (exec, attach, port-forward, proxy) is matched and refused.
4. The Workbricks provision Job's pod template carries its script's hash, so a script-only change re-creates the Job
   (its kustomize.toolkit.fluxcd.io/force annotation makes Flux delete and re-create it).
"""
from __future__ import annotations

import hashlib
import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
APPS = ROOT / "kubernetes/apps"
GUARDS = APPS / "infrastructure/workbricks-release/admission-guards.yaml"
UNIT = APPS / "clusters/ai/workbricks-release.yaml"
CLUSTER = APPS / "clusters/ai"
ADR = ROOT / "docs/decisions/0051-workbricks-image-signing-and-admission.md"
PROVISION = APPS / "infrastructure/security/openbao/workbricks-c1-provision-job.yaml"
FLUX = "system:serviceaccount:flux-system:kustomize-controller"
FLUX_LABEL = "kustomize.toolkit.fluxcd.io/name"
WRITE_VERBS = {"create", "update", "patch", "delete", "deletecollection", "*"}


def docs(path: Path) -> list[dict]:
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


def policy(name: str) -> dict:
    (found,) = [d for d in docs(GUARDS) if d["kind"] == "ValidatingAdmissionPolicy" and d["metadata"]["name"] == name]
    return found


def r4() -> str:
    text = ADR.read_text(encoding="utf-8")
    return text[text.index("- **R4, trust roots.**"):text.index("- **R5, availability.**")]


def named(text: str) -> set[str]:
    return set(re.findall(r"`([^`]+)`", text))


class TrustRootsTest(unittest.TestCase):
    """ADR 0051, R4: every identity and object the guards end up trusting is named."""

    def test_the_guards_trust_the_kustomize_controller_and_r4_names_it(self):
        # If the trusted identity changes, R4's list below has to be redone for the new one.
        workloads = {v["name"]: v["expression"] for v in policy("workbricks-release-workloads")["spec"]["variables"]}
        stores = {v["name"]: v["expression"] for v in policy("workbricks-release-secret-stores")["spec"]["variables"]}
        self.assertEqual(workloads["flux"], f"variables.user == '{FLUX}'")
        self.assertIn(f"variables.user == '{FLUX}'", stores["fromFlux"])
        self.assertIn(FLUX, named(r4()))

    def test_r4_names_every_kustomization_that_applies_as_flux_from_another_repository(self):
        sources, unnamed = set(), []
        for path in sorted(CLUSTER.glob("*.yaml")):
            for d in docs(path):
                if d["kind"] != "Kustomization" or not d["apiVersion"].startswith("kustomize.toolkit.fluxcd.io/"):
                    continue
                spec = d["spec"]
                if spec.get("serviceAccountName") or spec["sourceRef"]["name"] == "flux-system":
                    continue
                sources.add(spec["sourceRef"]["name"])
                if d["metadata"]["name"] not in named(r4()):
                    unnamed.append(f"{path.name}: {d['metadata']['name']}")
        self.assertEqual(unnamed, [])
        self.assertEqual(sources - named(r4()), set())
        # The scan found the units the operator listed (2026-12-25), so it is not vacuous.
        self.assertTrue({"trueswarm-admin", "cloudlab", "muse-stream", "platform"} <= sources)

    def test_r4_names_every_role_that_can_change_a_flux_object(self):
        grants = []
        for path in sorted(APPS.rglob("*.yaml")):
            if path.name == "gotk-components.yaml":  # Flux's own controllers
                continue
            try:
                objects = docs(path)
            except yaml.YAMLError:
                continue
            for d in objects:
                if not isinstance(d, dict) or d.get("kind") not in ("Role", "ClusterRole"):
                    continue
                for rule in d.get("rules") or []:
                    groups = rule.get("apiGroups") or []
                    if (any(g == "*" or g.endswith("toolkit.fluxcd.io") for g in groups)
                            and WRITE_VERBS & set(rule.get("verbs") or [])):
                        grants.append(path.relative_to(APPS).as_posix())
        self.assertEqual(sorted(set(grants)), ["apps/headlamp/rbac-flux.yaml"])
        self.assertIn("apps/headlamp/rbac-flux.yaml", named(r4()))


class FluxLabelTest(unittest.TestCase):
    """A Job or CronJob Flux writes must come from the workbricks-release Kustomization (an accident stop)."""

    def setUp(self):
        self.policy = policy("workbricks-release-workloads")
        self.variables = {v["name"]: v["expression"] for v in self.policy["spec"]["variables"]}

    def test_the_label_is_the_one_flux_sets_for_the_workbricks_release_unit(self):
        (unit,) = docs(UNIT)
        self.assertEqual(unit["metadata"]["name"], "workbricks-release")
        self.assertEqual(
            self.variables["fromThisUnit"],
            f"has(object.metadata.labels) && '{FLUX_LABEL}' in object.metadata.labels && "
            f"object.metadata.labels['{FLUX_LABEL}'] == 'workbricks-release'")

    def test_flux_writes_of_jobs_and_cronjobs_need_the_label(self):
        expressions = [v["expression"] for v in self.policy["spec"]["validations"]]
        self.assertIn("!(request.kind.kind in ['Job', 'CronJob']) || !variables.flux || variables.fromThisUnit",
                      expressions)
        jobs = [r for r in self.policy["spec"]["matchConstraints"]["resourceRules"] if r["apiGroups"] == ["batch"]]
        self.assertEqual(jobs, [{"apiGroups": ["batch"], "apiVersions": ["*"], "operations": ["CREATE", "UPDATE"],
                                 "resources": ["jobs", "cronjobs"]}])


class ConnectTest(unittest.TestCase):
    """No exec, attach, port-forward or proxy into a pod of workbricks-release: the signer's pod holds a token."""

    def setUp(self):
        self.policy = policy("workbricks-release-workloads")

    def test_every_pod_connect_subresource_is_matched(self):
        connect = [r for r in self.policy["spec"]["matchConstraints"]["resourceRules"] if r["operations"] == ["CONNECT"]]
        self.assertEqual(connect, [{"apiGroups": [""], "apiVersions": ["*"], "operations": ["CONNECT"],
                                    "resources": ["pods/exec", "pods/attach", "pods/portforward", "pods/proxy"]}])

    def test_every_matched_connect_subresource_is_refused(self):
        connect = [r for r in self.policy["spec"]["matchConstraints"]["resourceRules"] if r["operations"] == ["CONNECT"]]
        subresources = {res.split("/", 1)[1] for rule in connect for res in rule["resources"]}
        (deny,) = [v["expression"] for v in self.policy["spec"]["validations"] if "variables.sub in" in v["expression"]]
        refused = set(re.findall(r"'([a-z]+)'", re.search(r"variables\.sub in \[([^\]]*)\]", deny).group(1)))
        self.assertTrue(deny.startswith("!("))
        self.assertEqual(subresources - refused, set())
        self.assertIn("proxy", refused)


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

    def test_flux_re_creates_the_job_when_its_template_changes(self):
        # A Job's pod template is immutable: without force, Flux fails to apply the new hash instead of re-running.
        self.assertEqual(self.job["metadata"]["annotations"]["kustomize.toolkit.fluxcd.io/force"], "enabled")
        self.assertNotIn("checksum/provision-script", self.job["metadata"]["annotations"])
        volumes = {v["name"]: v for v in self.job["spec"]["template"]["spec"]["volumes"]}
        self.assertEqual(volumes["script"]["configMap"]["name"], self.configmap["metadata"]["name"])


if __name__ == "__main__":
    unittest.main()
