#!/usr/bin/env python3
"""Offline tests of scripts/relay_agent_chart_contract.py: the live hub's VM parts and the installer are what Relay's chart
renders for the same values, a difference on either side is found, and the committed file holds digests and nothing else of Relay.

RELAY_CHECKOUT=<a Relay checkout with node_modules> also renders that chart and compares the file with it (needs helm, kustomize, git
and node). Without it that one test is skipped: this repository's CI has no access to Relay.
"""
import hashlib
import json
import tempfile
import os
import pathlib
import sys
import unittest
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "scripts/tests")]
import relay_agent_chart_contract as tool  # noqa: E402
import relay_agent_runtime as runtime  # noqa: E402
from test_relay_agent_runtime import HUB, Tree  # noqa: E402


class TheManifestsAreTheCharts(unittest.TestCase):
    def setUp(self):
        self.document = tool.contract(ROOT)
        self.chart, self.here = self.document["chart"], tool.estate(ROOT)

    def test_they_are(self):
        self.assertEqual(tool.check(ROOT), [])

    def test_a_drift_of_any_part_is_found(self):
        """Each compared path on its own: changed here, missing here, and new in the chart."""
        common = [path for path in self.chart if not any(tool.covers(row, path) for row in tool.DELIBERATE)]
        self.assertGreater(len(common), 40)
        for path in common:
            self.assertEqual([line.split(": ")[0] for line in tool.differences(self.chart, {**self.here, path: "x"})], [path])
            self.assertIn("missing here", tool.differences(self.chart, {k: v for k, v in self.here.items() if k != path})[0])
        self.assertIn("missing here", tool.differences({**self.chart, "hub.env.RELAY_NEW": "1"}, self.here)[0])
        # Whoever has the checkout reads what the chart says.
        self.assertIn(': "theirs"', tool.differences(self.chart, {**self.here, common[0]: "x"}, said={common[0]: "theirs"})[0])

    def test_the_number_of_the_pairing_is_no_difference(self):
        key = tool.runtime.KEY_SECRET
        self.assertEqual(tool.numbered({"a": [key.format("unset"), "x"]}), tool.numbered({"a": [key.format("0123456789ab"), "x"]}))
        self.assertNotEqual(tool.numbered(key.format("other")), tool.numbered(key.format("0" * 12)))
        # Nor is the run's in the name of its input: the chart counts it in ten places, and this estate in twelve.
        given = tool.runtime.SITE_INPUT
        self.assertEqual({tool.numbered(given.format(run)) for run in ("unset", "0" * 10, "1" * 12)}, {given.format("N")})
        self.assertNotEqual(tool.numbered(given.format("other")), given.format("N"))
        self.assertIn("not in the chart", tool.differences(self.chart, {**self.here, "job.pod.volumes.new": {}})[0])

    def test_every_deliberate_difference_is_one_and_says_why(self):
        for row, why in tool.DELIBERATE.items():
            self.assertTrue(why.strip())
            self.assertIn("there is none", "\n".join(tool.differences(self.chart, self.here, {**tool.DELIBERATE, f"{row}-x": why})))
        # What the deliberate ones about the live hub claim is so: it has the setting, under its own path.
        have = {row["name"]: row.get("value") for row in tool.live_env(ROOT)}
        for name in ("RELAY_RECOVERY_GENERATION_FILE", "RELAY_ROUTER_CONNECTIONS_FILE", "RELAY_INFRASTRUCTURE_INSTALLATIONS"):
            self.assertTrue(have.get(name), name)

    def test_what_is_compared(self):
        """The parts the audit named: the site file, the link, the objects, the rights, the exception, the Job."""
        for path in ("hub.env.RELAY_VM_SITES", "hub.env.RELAY_VM_SITE_FILE", "hub.env.RELAY_FLEET_BINDING_DIRECTORY",
                     "hub.env.RELAY_VM_AGENT_ASSERTED_BINDING", "hub.env.RELAY_VM_SITE_APPROVALS_FILE", "hub.env.RELAY_FLEET_POLICY_EPOCH",
                     "hub.volumes.fleet-binding-pin", "hub.volumes.fleet-binding-site", "hub.mounts./etc/relay/fleet-binding-site",
                     f"hub.containers.{tool.LINK}.args", f"hub.containers.{tool.LINK}.resources", "rights.Role/relay/relay-vm-agent-install",
                     "rights.Role/relay-vm-agent/relay-vm-agent-install", "rights.ClusterRole/relay-vm-agent-control",
                     "rights.ClusterRole/relay-vm-agent-install", "rights.ClusterRoleBinding/relay-vm-agent-install",
                     "hub.volumes.fleet-policy", "objects.Certificate/relay/relay-vm-site-binding-client", f"objects.{tool.WAY_OUT}.podSelector",
                     f"objects.{tool.WAY_OUT}.policyTypes", f"objects.{tool.WAY_OUT}.ingress", "job.pod.volumes.site-input",
                     "job.spec.podFailurePolicy", "job.pod.command", "job.pod.args", "job.pod.securityContext",
                     "job.pod.ofThePod.securityContext"):
            self.assertIn(path, self.chart)
            self.assertIn(path, self.here)
            self.assertFalse(any(tool.covers(row, path) for row in tool.DELIBERATE), path)

    def test_the_file_holds_digests_and_nothing_else_of_relay(self):
        """This repository is mirrored in public. A part's name is one that the manifests here have too, or a row of DELIBERATE."""
        self.assertRegex(self.document["relay_commit_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(self.document["installation"]["public_key"], tool.SAMPLE_KEY, "nobody's")
        self.assertRegex(self.document["installation"]["id"], r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
        for path, value in self.chart.items():
            self.assertRegex(value, r"^[0-9a-f]{64}$", path)
            self.assertTrue(path in self.here or any(tool.covers(row, path) for row in tool.DELIBERATE), path)
        for path, value in self.document["installer"].items():
            self.assertRegex(value, r"^[0-9a-f]{64}$", path)
        self.assertLessEqual(set(self.document["installer"]), set(tool.applied(tool.measure.agent_objects())))

    def test_another_way_to_the_installation_is_found(self):
        with mock.patch.object(runtime, "installation_of", return_value="another"):
            self.assertIn("Relay makes another installation", "\n".join(tool.check(ROOT)))

    def test_the_guards_know_the_agents_container(self):
        for part in ("container", "args", "mounts./run/relay/proxmox"):
            self.assertIn(f"guard.agent.{part}", self.chart)

    def test_a_hub_with_vm_sites_needs_the_file_of_its_own_release(self):
        with Tree() as tree:
            for rel in (tool.CONTRACT, tool.INSTALLER, f"{runtime.SITES}/installer-role.yaml", f"{runtime.SITES}/client-certificate.yaml",
                        f"{runtime.RUNTIME}/networkpolicy.yaml",
                        "kubernetes/components/relay-vm-site-approvals/deployment.yaml",
                        "kubernetes/components/relay-infrastructure-installations/deployment.yaml"):
                (tree.root / rel).parent.mkdir(parents=True, exist_ok=True)
                (tree.root / rel).write_bytes((ROOT / rel).read_bytes())
            self.assertEqual(tool.check(tree.root), [])
            tree.include("relay-infrastructure-installations", *HUB)
            self.assertIn("run `generate`", "\n".join(tool.check(tree.root)))
            document = json.loads(tree.read(tool.CONTRACT))
            for release, fine in (("v0.29.0", True), ("v0.28.0", False)):
                tree.write(tool.CONTRACT, json.dumps({**document, "relay_release": release}))
                self.assertEqual(tool.check(tree.root) == [], fine, release)


class TheInstallersObjects(unittest.TestCase):
    """What the admission guards are measured with is what Relay's installer applies."""

    def setUp(self):
        self.theirs = tool.contract(ROOT)["installer"]
        self.ours = tool.applied(tool.measure.agent_objects())

    def test_the_guards_are_measured_with_them(self):
        self.assertEqual(tool.measured(self.theirs), [])
        kinds = {path.split("/")[0] for path in self.theirs}
        self.assertLessEqual({"Namespace", "RoleBinding", "ClusterRole", "ClusterRoleBinding", "Certificate", "NetworkPolicy", "ServiceAccount",
                              "Service", "ConfigMap", "Deployment"}, kinds)

    def test_each_that_differs_is_found(self):
        for path in self.theirs:
            self.assertEqual(len(tool.measured({**self.theirs, path: "0" * 64})), 1, path)
            self.assertIn("the installer does not apply it", tool.measured({k: v for k, v in self.theirs.items() if k != path})[0])
        self.assertIn("Role/x/y: it is not asked about", tool.measured({**self.theirs, "Role/x/y": "0" * 64})[0])
        # One of its own that comes with the bundle now is compared from then on.
        (row, *_) = tool.WRITTEN
        self.assertIn(f"{row}: the installer applies another one", tool.measured({**self.theirs, row: "0" * 64})[0])
        with mock.patch.dict(tool.WRITTEN, {"Secret/relay-vm-agent/x": "as above"}):
            self.assertEqual(tool.measured(self.theirs), ["Secret/relay-vm-agent/x: listed as written by the installer itself, and nobody asks about it"])

    def test_whoever_has_the_checkout_reads_where_they_differ(self):
        path = "Deployment/relay-vm-agent/relay-vm-agent"
        changed = json.loads(json.dumps(self.ours[path]))
        changed["spec"]["template"]["spec"]["hostNetwork"] = True
        (line,) = tool.measured({**self.theirs, path: "0" * 64}, {path: changed})
        self.assertTrue(line.endswith("\n    .spec.template.spec.hostNetwork: false here, true there"), line)
        self.assertEqual(tool.places({"a": [1, 2]}, {"a": [1, 3], "b": None}), [".a[1]: 2 here, 3 there"])

    def test_another_pairing_and_another_release_are_no_difference(self):
        """And nothing else is left out: a right, a port or a label that changes is another object."""
        again = json.loads(json.dumps(tool.measure.agent_objects()).replace("relay-89abcdef-control", "relay-01234567-control")
                           .replace("installation-key-0123456789ab", "installation-key-ba9876543210"))
        for doc in again:
            if doc["kind"] == "Deployment":
                doc["spec"]["template"]["spec"]["containers"][0]["image"] = "x"
            if doc["kind"] == "NetworkPolicy":
                for block in (peer["ipBlock"] for rule in doc["spec"].get("egress", []) for peer in rule["to"] if "ipBlock" in peer):
                    block["cidr"] = "192.0.2.77/32"
        self.assertEqual(tool.applied(again), self.ours)
        for doc in again:
            if doc["kind"] == "NetworkPolicy" and doc["spec"].get("egress"):
                doc["spec"]["egress"][0]["ports"][0]["port"] = 1
                self.assertNotIn(tool.applied([doc]).popitem()[1], self.ours.values())


class TheStatement(unittest.TestCase):
    """Since which release a hub knows a site without a token limit: `check` of the switches reads it from this file."""

    def test_it_is_read_from_the_checkout_and_keeps_its_first_release(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = pathlib.Path(directory)
            path = checkout / "packages/contracts/vm-sites.ts"
            self.assertIsNone(tool.local_model(checkout, "v0.29.0", None))
            path.parent.mkdir(parents=True)
            path.write_text("export const OTHER = 1;\n", encoding="utf-8")
            self.assertIsNone(tool.local_model(checkout, "v0.29.0", None))
            path.write_text(f'export const VM_LOCAL_MODEL_STATEMENT =\n  "{runtime.STATEMENT}";\n', encoding="utf-8")
            digest = hashlib.sha256(runtime.STATEMENT.encode()).hexdigest()
            untagged = tool.local_model(checkout, None, None)
            self.assertEqual(untagged, {"statement_sha256": digest, "since": None})
            first = tool.local_model(checkout, "v0.30.0", untagged)
            self.assertEqual(first, {"statement_sha256": digest, "since": "v0.30.0"})
            self.assertEqual(tool.local_model(checkout, "v0.31.0", first), first)
            self.assertEqual(tool.local_model(checkout, "v0.31.0", {**first, "statement_sha256": "0" * 64})["since"], "v0.31.0")


class TheChart(unittest.TestCase):
    BEFORE = {"containers": [{"name": "relay", "image": "i", "env": [{"name": "A", "value": "1"}], "volumeMounts": [{"name": "d", "mountPath": "/d"}],
                              "livenessProbe": {"periodSeconds": 10}}], "volumes": [{"name": "d"}]}

    def after(self, **relay):
        after = json.loads(json.dumps(self.BEFORE))
        after["containers"][0]["env"].append({"name": "B", "value": "2"})
        after["containers"][0].update(relay)
        after["containers"].append({"name": "link", "image": "i", "args": ["x"]})
        after["volumes"].append({"name": "v", "emptyDir": {}})
        return after

    def test_only_additions_are_accepted(self):
        got = tool.hub_additions(self.BEFORE, self.after())
        self.assertEqual((got["env"], got["volumes"], list(got["containers"])), ({"B": "2"}, {"v": {"emptyDir": {}}}, ["link"]))
        for change in ({"livenessProbe": {"periodSeconds": 60}}, {"image": "j"}, {"env": [{"name": "A", "value": "other"}, {"name": "B", "value": "2"}]}):
            with self.subTest(change=change), self.assertRaises(tool.Problem):
                tool.hub_additions(self.BEFORE, self.after(**change))

    def test_nothing_else_of_the_deployment_may_change(self):
        def whole(pod, **spec):
            return {"kind": "Deployment", "metadata": {"name": "relay"}, "spec": {
                "replicas": 1, "strategy": {"type": "Recreate"}, "template": {"metadata": {"labels": {"a": "b"}}, "spec": pod}, **spec}}
        got = tool.deployment_additions(whole(self.BEFORE), whole(self.after()))
        self.assertEqual(got, tool.hub_additions(self.BEFORE, self.after()))
        for change in ({"replicas": 2}, {"strategy": {"type": "RollingUpdate"}}, {"template": {"metadata": {"labels": {"a": "c"}}, "spec": self.after()}}):
            with self.subTest(change=change), self.assertRaisesRegex(tool.Problem, "than its pod"):
                tool.deployment_additions(whole(self.BEFORE), whole(self.after(), **change))

    def test_an_object_of_a_new_kind_is_refused(self):
        """Nothing here would compare it, and it would be missing in this estate."""
        made = [{"kind": kind, "metadata": {"name": "x"}, "spec": {"a": 1}} for kind in ("Job", "ConfigMap", "Role", "Certificate", "NetworkPolicy")]
        self.assertEqual(tool.specs(made, "relay"), {"Certificate/relay/x": {"a": 1}, "NetworkPolicy/relay/x": {"a": 1}})
        with self.assertRaisesRegex(tool.Problem, "makes a CronJob"):
            tool.specs([*made, {"kind": "CronJob", "metadata": {"name": "x"}, "spec": {}}], "relay")

    def test_the_pods_own_security_is_compared_beside_the_containers(self):
        (job,) = [d for d in yaml.safe_load_all((ROOT / tool.INSTALLER).read_text(encoding="utf-8")) if d and d["kind"] == "Job"]
        was = tool.flat({"job": tool.job_of(job)})
        pod = job["spec"]["template"]["spec"]
        for where, path in ((pod, "job.pod.ofThePod.securityContext"), (pod["containers"][0], "job.pod.securityContext")):
            kept = where["securityContext"]
            where["securityContext"] = {}
            now = tool.flat({"job": tool.job_of(job)})
            self.assertEqual([key for key in was if was[key] != now[key]], [path])
            where["securityContext"] = kept

    def test_a_checkout_with_changes_of_its_own_is_refused(self):
        with mock.patch.object(tool, "run", return_value=" M deploy/helm/values.yaml\n"), self.assertRaises(tool.Problem):
            tool.from_checkout(pathlib.Path("relay"), ROOT)

    def test_a_program_that_fails_is_a_problem_with_its_words(self):
        with self.assertRaisesRegex(tool.Problem, "no-such-program-anywhere did not run"):
            tool.run(["no-such-program-anywhere"])
        with self.assertRaisesRegex(tool.Problem, "failed: words"):
            tool.run([sys.executable, "-c", "import sys; sys.exit('words')"])

    @unittest.skipUnless(os.environ.get("RELAY_CHECKOUT"), "RELAY_CHECKOUT names no Relay checkout")
    def test_the_file_is_what_the_checkout_renders(self):
        checkout = pathlib.Path(os.environ["RELAY_CHECKOUT"])
        rendered = json.loads(tool.from_checkout(checkout, ROOT)[0])
        self.assertEqual([rendered[part] for part in ("chart", "installer")], [tool.contract(ROOT)[part] for part in ("chart", "installer")])
        tool.installer_reads(checkout.resolve(), ROOT)


if __name__ == "__main__":
    unittest.main()
