"""The two gVisor holds (decision record ailab#2700): no workload starts on gVisor 20260831.0.

1. Every runsc RuntimeClass under kubernetes/apps (handler runsc, or named gvisor or relay-gvisor) pins
   extensions.talos.dev/gvisor, the label Talos writes from the installed extension, to a build on
   FIXED_GVISOR_BUILDS (20261207.1, from Talos v1.15.0, or later). A later gVisor build joins the allowlist
   in the reviewed PR that bumps the pin (docs/runbooks/talos-upgrade.md).
2. relay-gvisor-unpatched-hold, a ValidatingAdmissionPolicy with a Deny binding, refuses every new Pod with
   runtimeClassName relay-gvisor. That class is tofu's (kubernetes/infra/agent-nodes/relay-workers.tf) and
   carries no pin. The hold must exist while relay-worker-1's Talos version in kubernetes/infra/agent-nodes
   (relay_worker_talos_version's default, or talos_version's where that variable does not exist) is below
   v1.15.0. Its matchCondition keeps the has() guard and kube-system and flux-system are never matched, so
   with failurePolicy Fail a fault in it cannot refuse Pod creation cluster-wide.
3. Both are in the agentforge-runtimeclasses Flux unit, which nothing dependsOn, so a failed apply there
   cannot hold up another unit; the hold is not prune-disabled, so the reviewed PR that deletes it lifts it.
"""
from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
APPS = ROOT / "kubernetes/apps"
TREE = APPS / "infrastructure/agentforge-runtimeclasses"
HOLD = TREE / "relay-gvisor-hold.yaml"
UNIT = APPS / "clusters/ai/agentforge-runtimeclasses.yaml"
CLUSTER_AI = APPS / "clusters/ai"
AGENT_NODES = ROOT / "kubernetes/infra/agent-nodes"

GVISOR_LABEL = "extensions.talos.dev/gvisor"
# The first fixed build (ailab#2700) and every build allowed since. Add a build here in the reviewed PR that
# moves the pin to it; never add one older than FIRST_FIXED_BUILD.
FIRST_FIXED_BUILD = (20261207, 1)
FIXED_GVISOR_BUILDS = frozenset({"20261207.1"})
UNFIXED_BUILD = "20260831.0"  # on talos-agent-node-3 and relay-worker-1 at 2026-12-25 22:05Z
RUNSC_NAMES = frozenset({"gvisor", "relay-gvisor"})

HOLD_NAME = "relay-gvisor-unpatched-hold"
LIFT_TALOS = (1, 15, 0)
GUARD = "has(object.spec.runtimeClassName)"
MATCH = "has(object.spec.runtimeClassName) && object.spec.runtimeClassName == 'relay-gvisor'"
NEVER_MATCHED = ("kube-system", "flux-system")
HOLD_MESSAGE = "relay-worker-1 runs gVisor 20260831.0 until its Talos v1.15.0 upgrade"
PRUNE = "kustomize.toolkit.fluxcd.io/prune"

KIND_RUNTIME_CLASS = re.compile(r"""["']?kind["']?\s*:\s*["']?RuntimeClass["']?""")


def docs(path: Path) -> list[dict]:
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


def kustomization() -> dict:
    return yaml.safe_load((TREE / "kustomization.yaml").read_text(encoding="utf-8"))


def gvisor_build(value) -> tuple[int, int]:
    """A gVisor release as the extension labels it (YYYYMMDD.N), as a comparable tuple."""
    m = re.fullmatch(r"(\d{8})\.(\d+)", value) if isinstance(value, str) else None
    if not m:
        raise ValueError(f"not a gVisor build: {value!r}")
    return int(m.group(1)), int(m.group(2))


def talos_version(value: str) -> tuple[int, int, int]:
    m = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", value)
    if not m:
        raise ValueError(f"not a Talos version: {value!r}")
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def objects_in(doc) -> list[dict]:
    """The objects in one parsed document: itself, or the items of a List."""
    if not isinstance(doc, dict):
        return []
    if str(doc.get("kind", "")).endswith("List") and isinstance(doc.get("items"), list):
        return [o for item in doc["items"] for o in objects_in(item)]
    return [doc]


def runsc_runtime_classes(root: Path = APPS) -> list[tuple[Path, dict]]:
    """Every RuntimeClass under root that runs gVisor: handler runsc, or one of its names. A file that names
    the kind and does not parse fails the scan rather than hiding a class."""
    found = []
    for path in sorted(p for p in root.rglob("*") if p.suffix in (".yaml", ".yml", ".json") and p.is_file()):
        text = path.read_text(encoding="utf-8")
        if not KIND_RUNTIME_CLASS.search(text):
            continue
        try:
            parsed = [json.loads(text)] if path.suffix == ".json" else list(yaml.safe_load_all(text))
        except (ValueError, yaml.YAMLError) as exc:
            raise AssertionError(f"{path} names kind RuntimeClass and does not parse: {exc}") from exc
        for obj in (o for d in parsed for o in objects_in(d)):
            if obj.get("kind") != "RuntimeClass":
                continue
            if obj.get("handler") == "runsc" or obj.get("metadata", {}).get("name") in RUNSC_NAMES:
                found.append((path, obj))
    return found


def pin_problems(classes: list[tuple[Path, dict]]) -> list[str]:
    """Why each runsc class is not held to a fixed gVisor build (empty: all are)."""
    problems = []
    for path, obj in classes:
        name = obj.get("metadata", {}).get("name")
        selector = (obj.get("scheduling") or {}).get("nodeSelector") or {}
        value = selector.get(GVISOR_LABEL)
        if value is None:
            problems.append(f"{path.name}: RuntimeClass {name} does not pin {GVISOR_LABEL}")
        elif value not in FIXED_GVISOR_BUILDS:
            problems.append(f"{path.name}: RuntimeClass {name} pins {GVISOR_LABEL}={value!r}, not a fixed build")
    return problems


def relay_worker_talos_version(module: Path = AGENT_NODES) -> tuple[str, str]:
    """(variable, default) for relay-worker-1's Talos version: relay_worker_talos_version, else talos_version."""
    text = "\n".join(p.read_text(encoding="utf-8") for p in sorted(module.glob("*.tf")))
    for name in ("relay_worker_talos_version", "talos_version"):
        blocks = re.findall(rf'(?ms)^variable\s+"{name}"\s*\{{(.*?)^\}}', text)
        if not blocks:
            continue
        if len(blocks) != 1:
            raise AssertionError(f"variable {name} is declared {len(blocks)} times in {module}")
        default = re.search(r'(?m)^\s*default\s*=\s*"([^"]+)"', blocks[0])
        if not default:
            raise AssertionError(f"variable {name} in {module} has no string default")
        return name, default.group(1)
    raise AssertionError(f"neither relay_worker_talos_version nor talos_version is declared in {module}")


def hold_required() -> bool:
    return talos_version(relay_worker_talos_version()[1]) < LIFT_TALOS


def hold_problems(policy: dict) -> list[str]:
    """Why a relay hold policy could refuse more than relay-gvisor Pods, or none (empty: neither)."""
    spec = policy.get("spec", {})
    problems = []
    conditions = spec.get("matchConditions") or []
    if not conditions:
        problems.append("no matchConditions: the policy would match every Pod")
    for c in conditions:
        expr = c.get("expression", "")
        uses = [m.start() for m in re.finditer(r"object\.spec\.runtimeClassName\s*==", expr)]
        guard = expr.find(GUARD + " && ")
        if guard < 0 or not uses or any(u < guard for u in uses):
            problems.append(f"matchCondition {c.get('name')!r} does not guard runtimeClassName with {GUARD}")
    exprs = (spec.get("matchConstraints", {}).get("namespaceSelector") or {}).get("matchExpressions") or []
    excluded = {v for e in exprs if e.get("key") == "kubernetes.io/metadata.name" and e.get("operator") == "NotIn"
                for v in e.get("values", [])}
    for ns in NEVER_MATCHED:
        if ns not in excluded:
            problems.append(f"namespace {ns} is not excluded")
    return problems


class RuntimeClassPinTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.classes = runsc_runtime_classes()

    def test_the_scan_finds_the_gvisor_class_and_not_kata(self):
        # Not vacuous: the Flux-managed gvisor class is found and kata (handler kata) is not. relay-gvisor is
        # tofu's (relay-workers.tf), so it is not under kubernetes/apps today; the admission hold covers it.
        names = sorted(obj["metadata"]["name"] for _, obj in self.classes)
        self.assertIn("gvisor", names)
        self.assertNotIn("kata", names)
        self.assertIn("kubernetes/apps/infrastructure/agentforge-runtimeclasses/runtimeclasses.yaml",
                      {p.relative_to(ROOT).as_posix() for p, _ in self.classes})

    def test_every_runsc_class_pins_a_fixed_gvisor_build(self):
        self.assertEqual(pin_problems(self.classes), [])

    def test_the_allowlist_holds_only_fixed_builds(self):
        self.assertTrue(FIXED_GVISOR_BUILDS)
        for build in FIXED_GVISOR_BUILDS:
            self.assertGreaterEqual(gvisor_build(build), FIRST_FIXED_BUILD, build)
        self.assertLess(gvisor_build(UNFIXED_BUILD), FIRST_FIXED_BUILD)
        self.assertNotIn(UNFIXED_BUILD, FIXED_GVISOR_BUILDS)

    def test_the_check_refuses_a_missing_or_unfixed_pin(self):
        # The check itself, on classes that must fail: no pin, the unfixed build, and a later build that is
        # not on the allowlist yet. A class with the fixed pin passes.
        def runsc(name, selector):
            return Path("fixture.yaml"), {"kind": "RuntimeClass", "metadata": {"name": name}, "handler": "runsc",
                                          "scheduling": {"nodeSelector": selector}}
        bad = [runsc("a", {"ailab.io/runtime-gvisor": "true"}),
               runsc("b", {GVISOR_LABEL: UNFIXED_BUILD}),
               runsc("c", {GVISOR_LABEL: "20990101.0"}),
               (Path("fixture.yaml"), {"kind": "RuntimeClass", "metadata": {"name": "d"}, "handler": "runsc"})]
        self.assertEqual(len(pin_problems(bad)), 4)
        self.assertEqual(pin_problems([runsc("e", {GVISOR_LABEL: "20261207.1"})]), [])

    def test_the_scan_reads_lists_json_and_names(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "list.yaml").write_text(yaml.safe_dump({"apiVersion": "v1", "kind": "List", "items": [
                {"apiVersion": "node.k8s.io/v1", "kind": "RuntimeClass", "metadata": {"name": "x"}, "handler": "runsc"},
                {"apiVersion": "node.k8s.io/v1", "kind": "RuntimeClass", "metadata": {"name": "k"}, "handler": "kata"},
            ]}), encoding="utf-8")
            (root / "named.json").write_text(json.dumps({"apiVersion": "node.k8s.io/v1", "kind": "RuntimeClass",
                                                         "metadata": {"name": "relay-gvisor"}, "handler": "other"}),
                                             encoding="utf-8")
            self.assertEqual(sorted(o["metadata"]["name"] for _, o in runsc_runtime_classes(root)),
                             ["relay-gvisor", "x"])
            (root / "broken.yaml").write_text("kind: RuntimeClass\nmetadata: [\n", encoding="utf-8")
            with self.assertRaises(AssertionError):
                runsc_runtime_classes(root)

    def test_the_gvisor_class_keeps_its_selector_and_adds_the_pin(self):
        (gvisor,) = [obj for _, obj in self.classes if obj["metadata"]["name"] == "gvisor"]
        self.assertEqual(gvisor["handler"], "runsc")
        self.assertEqual(gvisor["scheduling"]["nodeSelector"], {
            "ailab.io/agent-pool": "true", "ailab.io/runtime-gvisor": "true", GVISOR_LABEL: "20261207.1"})
        self.assertEqual(gvisor["scheduling"]["tolerations"], [
            {"key": "dedicated", "operator": "Equal", "value": "agent", "effect": "NoSchedule"}])

    def test_the_pin_comment_names_the_record(self):
        text = (TREE / "runtimeclasses.yaml").read_text(encoding="utf-8")
        for needle in ("ailab#2700", "every later gVisor change bumps this in a reviewed PR"):
            self.assertTrue(needle in text, f"runtimeclasses.yaml does not say {needle!r}")


class RelayHoldRequiredTest(unittest.TestCase):
    def test_the_talos_version_is_read_from_the_agent_nodes_module(self):
        name, version = relay_worker_talos_version()
        self.assertIn(name, ("relay_worker_talos_version", "talos_version"))
        talos_version(version)  # parses

    def test_relay_worker_talos_version_wins_over_talos_version(self):
        with tempfile.TemporaryDirectory() as d:
            module = Path(d)
            (module / "variables.tf").write_text('variable "talos_version" {\n  type    = string\n'
                                                 '  default = "v1.14.2"\n}\n', encoding="utf-8")
            self.assertEqual(relay_worker_talos_version(module), ("talos_version", "v1.14.2"))
            (module / "relay-workers.tf").write_text('variable "relay_worker_talos_version" {\n'
                                                     '  type    = string\n  default = "v1.15.0"\n}\n',
                                                     encoding="utf-8")
            self.assertEqual(relay_worker_talos_version(module), ("relay_worker_talos_version", "v1.15.0"))
            # The shape ailab#2698 proposes: a heredoc description and a nested validation block.
            (module / "relay-workers.tf").write_text(
                'variable "relay_worker_talos_version" {\n  description = <<-EOT\n'
                '    The RUNNING Talos of the relay-worker pool only. Until then it is v1.14.2.\n  EOT\n'
                '  type        = string\n  default     = "v1.14.9"\n  validation {\n'
                '    condition     = can(regex("^v\\\\d+\\\\.\\\\d+\\\\.\\\\d+$", var.relay_worker_talos_version))\n'
                '    error_message = "relay_worker_talos_version must be a Talos release tag, vX.Y.Z."\n  }\n}\n'
                'variable "kubernetes_version" {\n  type    = string\n  default = "v1.35.9"\n}\n',
                encoding="utf-8")
            self.assertEqual(relay_worker_talos_version(module), ("relay_worker_talos_version", "v1.14.9"))
            (module / "empty").mkdir()
            with self.assertRaises(AssertionError):
                relay_worker_talos_version(module / "empty")

    def test_the_hold_exists_until_relay_worker_1_runs_v1_15(self):
        name, version = relay_worker_talos_version()
        if not hold_required():
            self.skipTest(f"{name} defaults to {version}: a reviewed PR may lift the hold")
        self.assertTrue(HOLD.is_file(), f"{name} defaults to {version}, so {HOLD.name} must exist (ailab#2700)")
        self.assertIn(HOLD.name, kustomization()["resources"])


class RelayHoldPolicyTest(unittest.TestCase):
    def setUp(self):
        if not HOLD.is_file():
            self.skipTest("the hold is lifted (RelayHoldRequiredTest says whether it may be)")
        self.objects = {o["kind"]: o for o in docs(HOLD)}
        self.policy = self.objects["ValidatingAdmissionPolicy"]
        self.binding = self.objects["ValidatingAdmissionPolicyBinding"]

    def test_the_file_is_one_policy_and_its_binding(self):
        self.assertEqual(sorted((o["kind"], o["metadata"]["name"]) for o in docs(HOLD)), [
            ("ValidatingAdmissionPolicy", HOLD_NAME), ("ValidatingAdmissionPolicyBinding", HOLD_NAME)])
        for obj in self.objects.values():
            self.assertEqual(obj["apiVersion"], "admissionregistration.k8s.io/v1")

    def test_the_policy_matches_pod_creates_outside_the_system_namespaces(self):
        spec = self.policy["spec"]
        self.assertEqual(spec["failurePolicy"], "Fail")
        # CREATE only: spec.runtimeClassName is immutable, so an UPDATE cannot give a Pod the class.
        self.assertEqual(spec["matchConstraints"], {
            "namespaceSelector": {"matchExpressions": [
                {"key": "kubernetes.io/metadata.name", "operator": "NotIn", "values": list(NEVER_MATCHED)}]},
            "resourceRules": [{"apiGroups": [""], "apiVersions": ["v1"], "operations": ["CREATE"],
                               "resources": ["pods"]}]})

    def test_the_match_condition_is_guarded(self):
        # Without has(), every Pod that sets no runtimeClassName is an evaluation error, and failurePolicy Fail
        # refuses it: all Pod creation outside kube-system and flux-system would stop.
        self.assertEqual([c["expression"] for c in self.policy["spec"]["matchConditions"]], [MATCH])
        self.assertIn(GUARD, MATCH)
        self.assertEqual(hold_problems(self.policy), [])

    def test_the_guard_check_refuses_an_unguarded_or_unscoped_policy(self):
        def policy(expression, values):
            return {"spec": {"matchConditions": [{"name": "c", "expression": expression}],
                             "matchConstraints": {"namespaceSelector": {"matchExpressions": [
                                 {"key": "kubernetes.io/metadata.name", "operator": "NotIn", "values": values}]}}}}
        self.assertEqual(hold_problems(policy(MATCH, ["kube-system", "flux-system"])), [])
        self.assertEqual(len(hold_problems(policy("object.spec.runtimeClassName == 'relay-gvisor'",
                                                  ["kube-system", "flux-system"]))), 1)
        self.assertEqual(len(hold_problems(policy(
            "object.spec.runtimeClassName == 'relay-gvisor' && has(object.spec.runtimeClassName)",
            ["kube-system", "flux-system"]))), 1)
        self.assertEqual(len(hold_problems(policy(MATCH, ["kube-system"]))), 1)
        self.assertEqual(len(hold_problems({"spec": {}})), 3)

    def test_every_matched_pod_is_refused_with_the_record(self):
        (validation,) = self.policy["spec"]["validations"]
        self.assertEqual(validation["expression"], "false")  # the string, not a YAML boolean
        self.assertIn("ailab#2700", validation["message"])
        self.assertIn(HOLD_MESSAGE, validation["message"])

    def test_the_binding_denies(self):
        self.assertEqual(self.binding["spec"], {"policyName": HOLD_NAME, "validationActions": ["Deny"]})

    def test_the_hold_is_not_prune_disabled(self):
        # The lift is a reviewed PR that deletes the file; Flux's prune must then remove the policy.
        for obj in self.objects.values():
            self.assertNotIn(PRUNE, obj["metadata"].get("annotations") or {}, obj["kind"])
        self.assertNotIn("prune: disabled", HOLD.read_text(encoding="utf-8"))


class FluxUnitTest(unittest.TestCase):
    def test_the_unit_applies_these_files_as_they_are(self):
        # No patches, components or generators: the files are what Flux applies.
        self.assertEqual(set(kustomization()), {"apiVersion", "kind", "resources"})
        resources = kustomization()["resources"]
        self.assertEqual(resources[0], "runtimeclasses.yaml")
        self.assertLessEqual(set(resources), {"runtimeclasses.yaml", HOLD.name})
        self.assertEqual(sorted(p.name for p in TREE.iterdir()), sorted(["kustomization.yaml", *resources]))

    def test_the_unit_prunes_waits_and_stands_alone(self):
        unit = yaml.safe_load(UNIT.read_text(encoding="utf-8"))
        self.assertEqual(unit["metadata"], {"name": "agentforge-runtimeclasses", "namespace": "flux-system"})
        self.assertEqual(unit["spec"]["path"], "./kubernetes/apps/infrastructure/agentforge-runtimeclasses")
        self.assertIs(unit["spec"]["prune"], True)
        self.assertIs(unit["spec"]["wait"], True)
        self.assertNotIn("dependsOn", unit["spec"])
        self.assertNotIn("postBuild", unit["spec"])
        self.assertNotIn("suspend", unit["spec"])

    def test_no_other_unit_depends_on_it(self):
        # So a failed apply of this unit (it is applied as one batch) holds up no other unit.
        dependants = []
        for path in sorted(CLUSTER_AI.rglob("*.yaml")):
            for doc in docs(path):
                if isinstance(doc, dict) and doc.get("kind") == "Kustomization":
                    for dep in (doc.get("spec") or {}).get("dependsOn") or []:
                        if dep.get("name") == "agentforge-runtimeclasses":
                            dependants.append(doc["metadata"]["name"])
        self.assertEqual(dependants, [])


if __name__ == "__main__":
    unittest.main()
