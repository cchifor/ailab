#!/usr/bin/env python3
"""Offline tests of scripts/relay_agent_chart_contract.py: the live hub's VM parts and the installer are what Relay's chart
renders for the same values, a difference on either side is found, and the committed file holds digests and nothing else of Relay.

RELAY_CHECKOUT=<a Relay checkout at the hub's release> and RELAY_INSTALLER_CHECKOUT=<one at the VM agent's>, each with its node_modules, also
render that chart and that installer's bundle and compare the file with them (needs helm, kustomize, git and node). Without them those
tests are skipped: this repository's CI has no access to Relay.
"""
import contextlib
import hashlib
import io
import json
import tempfile
import os
import pathlib
import re
import subprocess
import sys
import unittest
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "scripts/tests")]
import relay_agent_chart_contract as tool  # noqa: E402
import relay_agent_runtime as runtime  # noqa: E402
import relay_agent_unset as unset  # noqa: E402
from test_relay_agent_runtime import HUB, Tree  # noqa: E402

CHECKOUTS = {part: pathlib.Path(os.environ[name]).resolve() for part, name in (("relay", "RELAY_CHECKOUT"), ("installer", "RELAY_INSTALLER_CHECKOUT"))
             if os.environ.get(name)}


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
        # Nor is the run's in the name of its input: the chart counts it in ten places, and this estate in twelve. The guards ask for those here.
        given = tool.runtime.SITE_INPUT
        self.assertEqual({tool.numbered(given.format(run)) for run in ("unset", "1" * 12)}, {given.format("N")})
        self.assertEqual(tool.numbered(given.format("0" * 10), tool.CHARTS_RUN), given.format("N"))
        for other in ("other", "0" * 10, "0" * 11 + "g"):
            self.assertEqual(tool.numbered(given.format(other)), given.format(other))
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
                     "job.pod.ofThePod.securityContext", "job.name", "job.namespace", "objects.ConfigMap/relay/relay-vm-site",
                     "objects.ConfigMap/relay/relay-vm-site-approvals", "objects.ConfigMap/relay/relay-vm-site-policy-key",
                     "objects.ConfigMap/relay-vm-agent/" + runtime.SITE_INPUT.format("N")):
            self.assertIn(path, self.chart)
            self.assertIn(path, self.here)
            self.assertFalse(any(tool.covers(row, path) for row in tool.DELIBERATE), path)

    def test_an_object_under_another_name_is_found(self):
        """A ConfigMap, a file in one and the Job itself: the chart has each, and the guards know the Job by its name."""
        sites, maps = f"{runtime.SITES}/kustomization.yaml", "objects.ConfigMap/"
        run = re.search(runtime.SITE_INPUT.format("(unset|[0-9a-f]{12})") + "\n", runtime.text_of(ROOT, runtime.GENERATED))[1]
        job = "kind: Job\nmetadata:\n  name: relay-vm-agent-install\n  namespace: relay-vm-agent\n"
        for rel, old, new, paths in (
                (sites, "- name: relay-vm-site\n", "- name: relay-vm-place\n", [f"{maps}relay/relay-vm-place", f"{maps}relay/relay-vm-site"]),
                (sites, "  - site.json\n", "  - place.json\n", [f"{maps}relay/relay-vm-site"]),
                (sites, "configMapGenerator:\n", "configMapGenerator:\n- {name: more, namespace: relay, files: [x]}\n", [f"{maps}relay/more"]),
                (f"{runtime.POLICY}/kustomization.yaml", "- name: relay-vm-site-policy-key\n  namespace: relay\n",
                 "- name: relay-vm-site-policy-key\n  namespace: other\n", [f"{maps}{where}/relay-vm-site-policy-key" for where in ("other", "relay")]),
                (runtime.GENERATED, f"  name: {runtime.SITE_INPUT.format(run)}\n", f"  name: {runtime.SITE_INPUT.format('0' * 10)}\n",
                 [f"{maps}relay-vm-agent/{runtime.SITE_INPUT.format(end)}" for end in ("0" * 10, "N")]),
                (tool.INSTALLER, job, job.replace("install\n", "install-0123456789\n"), ["job.name"]),
                (tool.INSTALLER, job, job.replace("  namespace: relay-vm-agent\n", "  namespace: relay\n"), ["job.namespace"])):
            text = runtime.text_of(ROOT, rel)
            self.assertEqual(text.count(old), 1, old)
            with self.subTest(new=new), mock.patch.object(runtime, "text_of", lambda root, one, rel=rel, text=text.replace(old, new), real=runtime.text_of: (
                    text if one == rel else real(root, one))):
                self.assertEqual([line.split(": ")[0] for line in tool.differences(self.chart, tool.estate(ROOT))], paths)
        # A key that comes from somewhere else than `files`, or a member of the ConfigMap itself, is not overlooked: nor one for all of a file.
        for rel, old, more, said in (
                (sites, "  files:\n", "  literals: [a=b]\n  files:\n", "literals"), (sites, "  files:\n", "  envs: [x.env]\n  files:\n", "envs"),
                (sites, "  options:\n", "  options:\n    immutable: true\n", "options.immutable"),
                *((f"{tree}/kustomization.yaml", "configMapGenerator:\n", "generatorOptions:\n  immutable: true\nconfigMapGenerator:\n", "options.immutable")
                  for tree in (runtime.SITES, tool.pairing.COMPONENT, runtime.POLICY, runtime.RUNTIME))):
            text = runtime.text_of(ROOT, rel)
            self.assertEqual(text.count(old), 1, rel)
            with self.subTest(rel=rel, more=more), self.assertRaisesRegex(tool.Problem, f"generated with `{said}`"), mock.patch.object(
                    runtime, "text_of", lambda root, one, rel=rel, new=text.replace(old, more), real=runtime.text_of: new if one == rel else real(root, one)):
                tool.estate(ROOT)

    def test_two_of_one_name_are_refused_here(self):
        """The last of each two is the one that the chart has, so nothing else would say that the other is there."""
        sites, policy, live = (f"{rel}/deployment.yaml" for rel in (
            runtime.SITES, runtime.POLICY, "kubernetes/components/relay-infrastructure-installations"))
        env, volumes = "        env:\n", "      volumes:\n"
        role = ("apiVersion: rbac.authorization.k8s.io/v1\nkind: Role\nmetadata: {name: relay-vm-agent-install, namespace: relay-vm-agent}\n"
                "rules: []\n---\n")
        with Tree() as tree:
            self.complete(tree)
            tree.include("relay-infrastructure-installations")
            was = tool.estate(tree.root)
            for rel, at, more, said in (
                    (sites, env, env + '        - name: RELAY_VM_SITES\n          value: "0"\n', "the same name, of .*RELAY_VM_SITES"),
                    (live, env, env + '        - name: RELAY_INFRASTRUCTURE_INSTALLATIONS\n          value: "0"\n',
                     "the same name, of RELAY_INFRASTRUCTURE_INSTALLATIONS"),
                    *((sites, f"        - name: {name}\n          mountPath: /etc/relay/{name}\n",
                       f"        - name: other\n          mountPath: /etc/relay/{name}\n        - name: {name}\n          mountPath: /etc/relay/{name}\n",
                       f"the same mountPath, of .*/etc/relay/{name}") for name in ("vm-site", "fleet-binding-pin")),  # the hub's, and the link's
                    (tool.INSTALLER, f"            - {{ name: site, mountPath: {tool.INPUT_AT}, readOnly: true }}\n",
                     f"            - {{ name: tmp, mountPath: {tool.INPUT_AT} }}\n            - {{ name: site, mountPath: {tool.INPUT_AT}, readOnly: true }}\n",
                     f"the same mountPath, of .*{tool.INPUT_AT}"),
                    # What two components of the hub say.
                    (policy, env, env + '        - name: RELAY_VM_SITES\n          value: "1"\n', "settings of the hub's components are RELAY_VM_SITES"),
                    (policy, volumes, volumes + "      - name: vm-site\n        configMap: {name: x}\n", "settings of the hub's components are vm-site"),
                    (tool.INSTALLER, "apiVersion: v1\n", role + "apiVersion: v1\n", "two of the objects are Role/relay-vm-agent/relay-vm-agent-install"),
                    (f"{runtime.RUNTIME}/networkpolicy.yaml", "apiVersion: networking.k8s.io/v1\n",
                     "kind: NetworkPolicy\nmetadata: {name: relay-vm-agent-install, namespace: relay-vm-agent}\nspec: {}\n---\n"
                     "apiVersion: networking.k8s.io/v1\n", f"two of the objects are {tool.WAY_OUT}")):
                text = tree.read(rel)
                with self.subTest(rel=rel, said=said):
                    tree.swap(rel, (at, more))
                    with self.assertRaisesRegex(tool.Problem, said):
                        tool.estate(tree.root)
                tree.write(rel, text)
            volume, path = tool.guards.AGENT["mounts"][0].split(" ")
            with mock.patch.dict(tool.guards.AGENT, mounts=[f"other {path}", *tool.guards.AGENT["mounts"]]), \
                    self.assertRaisesRegex(tool.Problem, f"the same mountPath, of .*{path}"):
                tool.estate(tree.root)
            self.assertEqual(tool.estate(tree.root), was)

    def test_the_file_holds_digests_and_nothing_else_of_relay(self):
        """This repository is mirrored in public. A part's name is one that the manifests here have too, or a row of DELIBERATE."""
        self.assertRegex(self.document["relay_commit_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(self.document["installation"]["public_key"], tool.SAMPLE_KEY, "nobody's")
        self.assertRegex(self.document["installation"]["id"], r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
        for path, value in self.chart.items():
            self.assertRegex(value, r"^[0-9a-f]{64}$", path)
            self.assertTrue(path in self.here or any(tool.covers(row, path) for row in tool.DELIBERATE), path)
        for path, value in self.document["installer"]["objects"].items():
            self.assertRegex(value, r"^[0-9a-f]{64}$", path)
        self.assertLessEqual(set(self.document["installer"]["objects"]), set(tool.applied(tool.measure.agent_objects())))
        self.assertRegex(self.document["installer"]["relay_commit_sha256"], r"^[0-9a-f]{64}$")

    def test_another_way_to_the_installation_is_found(self):
        with mock.patch.object(runtime, "installation_of", return_value="another"):
            self.assertIn("Relay makes another installation", "\n".join(tool.check(ROOT)))

    def test_the_guards_know_the_agents_container(self):
        for part in ("container", "args", "mounts./run/relay/proxmox"):
            self.assertIn(f"guard.agent.{part}", self.chart)

    @staticmethod
    def complete(tree):
        for rel in (tool.CONTRACT, tool.INSTALLER, f"{runtime.SITES}/installer-role.yaml", f"{runtime.SITES}/client-certificate.yaml",
                    f"{runtime.RUNTIME}/networkpolicy.yaml", f"{runtime.SITES}/kustomization.yaml", f"{runtime.POLICY}/kustomization.yaml",
                    "kubernetes/components/relay-vm-site-approvals/deployment.yaml",
                    "kubernetes/components/relay-infrastructure-installations/deployment.yaml"):
            (tree.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (tree.root / rel).write_bytes((ROOT / rel).read_bytes())

    def test_a_hub_with_vm_sites_needs_the_file_of_its_own_release(self):
        with Tree() as tree:
            self.complete(tree)
            self.assertEqual(tool.check(tree.root), [])
            (rests, line), = tool.moved(tree.root, tool.contract(tree.root))
            self.assertIn("and the hub is relay-0.29.0-", line)
            self.assertFalse(rests, "it is said, and it is no error before the hub has VM sites on")
            tree.include("relay-infrastructure-installations", *HUB)
            self.assertEqual(tool.check(tree.root), [line])
            self.assertIn("git -C <relay> checkout v0.29.0 && npm --prefix <relay> ci && "
                          "python3 scripts/relay_agent_chart_contract.py generate --relay <relay>", line)
            document = json.loads(tree.read(tool.CONTRACT))
            for release, fine in (("v0.29.0", True), ("v0.28.0", False)):
                tree.write(tool.CONTRACT, json.dumps({**document, "relay_release": release}))
                self.assertEqual(tool.check(tree.root) == [], fine, release)

    def test_the_guards_need_the_objects_of_the_installer_that_comes(self):
        """The hub is of another release than the guest, so the chart's release says nothing of the installer's."""
        digest = hashlib.sha256
        with Tree() as tree:
            self.complete(tree)
            document = json.loads(tree.read(tool.CONTRACT))

            def made_from(release, commit):
                tree.write(tool.CONTRACT, json.dumps({**document, "installer": {
                    **document["installer"], "relay_release": release, "relay_commit_sha256": digest(commit.encode()).hexdigest()}}))

            made_from("v0.29.0", "e" * 40)
            tree.pin("v0.29.0", "e" * 40)
            self.assertEqual(tool.check(tree.root), [], "the one that is pinned")
            for release, commit, said in (("v0.28.0", "e" * 40, "is from v0.28.0, and"), ("v0.29.0", "d" * 40, "is from v0.29.0 at another commit, and")):
                made_from(release, commit)
                (line,) = tool.check(tree.root)
                self.assertIn(said, line)
                self.assertIn("git -C <relay> checkout v0.29.0 && npm --prefix <relay> ci && "
                              "python3 scripts/relay_agent_chart_contract.py generate --installer <relay>", line)
            # Or the agent's own of a pair, while the guest image stays.
            pinned = yaml.safe_load(tree.read(runtime.guest_units.INPUTS))[runtime.guest_units.RELEASE_KEY]
            tree.write(runtime.guest_units.PAIR, runtime.guest_units.pair_text({
                "guest_release": "v0.29.0", "guest_artifact": pinned["artifact"], "agent_release": "v0.30.0", "agent_commit": "a" * 40,
                "agent_artifact": "sha256:" + "a" * 64, "differs": "none"}))
            made_from("v0.29.0", "e" * 40)
            self.assertIn("is of v0.30.0, commit " + "a" * 40, "\n".join(tool.check(tree.root)))
            made_from("v0.30.0", "a" * 40)
            self.assertEqual(tool.check(tree.root), [])
            # It is an error from the first rule that refuses on, or when the hub has VM sites on. Before that `check` only says it.
            made_from("v0.28.0", "a" * 40)
            unset.agents_rules(tree.root, "Warn, Audit")
            self.assertEqual(tool.check(tree.root), [])
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(tool.main(["check"], root=tree.root), 0)
            self.assertRegex(out.getvalue(), "nothing rests on it yet.*the installer's part of .* is from v0.28.0")
            rules = tree.read(runtime.guards.AGENT_GUARDS)
            tree.write(runtime.guards.AGENT_GUARDS, rules.replace("[Warn, Audit]", "[Deny]", 1))
            self.assertEqual(len(tool.check(tree.root)), 1)
            tree.write(runtime.guards.AGENT_GUARDS, rules)
            tree.include("relay-infrastructure-installations", *HUB)
            self.assertEqual(len(tool.check(tree.root)), 2, "the chart's part too")

    def test_one_part_is_made_without_the_other(self):
        document, checkout = tool.contract(ROOT), pathlib.Path("relay")
        new = {"relay_commit_sha256": "1" * 64, "relay_release": "v9.9.9"}
        with mock.patch.multiple(tool, from_checkout=lambda _: dict(new), rendered_chart=lambda *_: {"a": 1}, installation=lambda _: {"id": "x"},
                                 local_model=lambda *_: None, installers_objects=lambda *_: {"b": 2}):
            for given, other in (({"relay": checkout}, ["installer"]), ({"installer": checkout}, [name for name in document if name != "installer"])):
                made = json.loads(tool.generated(ROOT, **given)[0])
                self.assertEqual([name for name in document if made[name] == document[name]], [name for name in document if name in (*other, "generated_by")])
            self.assertEqual(made["installer"], {**new, "objects": tool.digests({"b": 2})})
            both = json.loads(tool.generated(ROOT, relay=checkout, installer=checkout)[0])
            self.assertEqual((list(both), both["chart"], both["installer"]), (list(document), tool.digests({"a": 1}), made["installer"]))
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            tool.main(["generate"])


class TheInstallersObjects(unittest.TestCase):
    """What the admission guards are measured with is what Relay's installer applies."""
    DEPLOYMENT = "Deployment/relay-vm-agent/relay-vm-agent"

    def setUp(self):
        self.theirs = tool.contract(ROOT)["installer"]["objects"]
        self.ours = tool.applied(tool.measure.agent_objects())

    def again(self, *pairs):
        """The objects that the guards are measured with, with other words in them."""
        text = json.dumps(tool.measure.agent_objects())
        for old, new in pairs:
            self.assertIn(old, text)
            text = text.replace(old, new)
        return json.loads(text)

    def found(self, documents, **options):
        """Which of DOCUMENTS is not what the installer applies."""
        mine = tool.digests(tool.applied(documents, **options))
        return sorted(path for path in {*mine, *self.theirs} - set(tool.WRITTEN) if mine.get(path) != self.theirs.get(path))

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
        path = self.DEPLOYMENT
        changed = json.loads(json.dumps(self.ours[path]))
        changed["spec"]["template"]["spec"]["hostNetwork"] = True
        (line,) = tool.measured({**self.theirs, path: "0" * 64}, {path: changed})
        self.assertTrue(line.endswith("\n    .spec.template.spec.hostNetwork: false here, true there"), line)
        self.assertEqual(tool.places({"a": [1, 2]}, {"a": [1, 3], "b": None}), [".a[1]: 2 here, 3 there"])

    def test_another_pairing_another_release_and_another_site_are_no_difference(self):
        """Each only as the guards admit it: by the form of a name, the image of the release, and the ways out of this site."""
        image = tool.guards.release_images(tool.measure.read)[0]
        others = self.again(("relay-89abcdef-control", "relay-01234567-control"), ("config-5tm4gc4m6m", "config-2222222222"),
                            ("installation-key-0123456789ab", "installation-key-ba9876543210"), (json.dumps(image), '"x"'))
        self.assertEqual(tool.applied(others, image="x"), self.ours)
        self.assertEqual(self.found(others), [self.DEPLOYMENT], "the image of no release that runs")
        ways = json.loads(re.sub(r'"cidr": "[0-9.]+/32"', '"cidr": "192.0.2.77/32"', json.dumps(tool.guards.ways_out(tool.measure.read))))
        with mock.patch.object(tool.guards, "ways_out", return_value=ways):
            elsewhere = self.again()
            self.assertEqual(tool.applied(elsewhere), self.ours)
        self.assertEqual(len(self.found(elsewhere)), 3, "the three that open an address, which is not this site's")

    def test_another_way_out_is_found(self):
        """Complete and in order, as the guards compare it."""
        ways = tool.guards.ways_out(tool.measure.read)
        for name, change in (
                ("egress-kubernetes-api", lambda rules: rules[0]["to"].reverse()), ("egress-kubernetes-api", lambda rules: rules[0]["to"].pop()),
                ("egress-hub", lambda rules: rules[0]["to"][0]["ipBlock"].update(cidr="0.0.0.0/0")),
                ("egress-hub", lambda rules: rules.extend(ways["relay-vm-agent-egress-proxmox"])),
                ("egress-hub", lambda rules: rules.__setitem__(slice(None), ways["relay-vm-agent-egress-proxmox"])),
                ("egress-proxmox", lambda rules: rules[0]["to"].append({"ipBlock": {"cidr": "192.0.2.77/32"}})),
                ("egress-proxmox", lambda rules: rules[0]["to"][0]["ipBlock"].update({"except": []})),
                ("egress-proxmox", lambda rules: rules[0]["ports"][0].update(port=1)),
                ("egress-dns", lambda rules: rules[0]["ports"].reverse()), ("default-deny", lambda rules: rules.append({}))):
            documents = self.again()
            (policy,) = [d for d in documents if d["kind"] == "NetworkPolicy" and d["metadata"]["name"] == f"relay-vm-agent-{name}"]
            change(policy["spec"]["egress"])
            with self.subTest(name=name, now=policy["spec"]["egress"]):
                self.assertEqual(self.found(documents), [f"NetworkPolicy/relay-vm-agent/relay-vm-agent-{name}"])

    def test_a_generated_name_is_one_that_the_guards_admit_and_has_its_object(self):
        rules = runtime.text_of(ROOT, tool.guards.AGENT_GUARDS)
        for neutral, (_, form) in tool.GENERATED.items():
            self.assertIn(form, rules, neutral)
        config, key, control = "config-5tm4gc4m6m", "installation-key-0123456789ab", "relay-89abcdef-control"
        # A name of no such form stays, in the object and in what names it: the N of both is missing, and another one is there.
        for old, new, paths in ((config, "config-aaaaaaaaaa", 3), (config, config + "-x", 3), (control, "relay-89abcde-control", 4), (key, "installation-key-unset", 2)):
            self.assertEqual(len(self.found(self.again((old, new)))), paths, new)
        # One that points elsewhere, or nowhere.
        for kind, name, new, said in (("ConfigMap", config, "config-2222222222", "more than one relay-vm-agent-config-N"),
                                      ("ConfigMap", config, "config", "no ConfigMap has that name"),
                                      ("Secret", key, "installation-key-ba9876543210", "more than one .*key-N"), ("Secret", key, "other", "no Secret has that name"),
                                      ("Namespace", control, "relay-01234567-control", "more than one relay-N-control")):
            documents = self.again()
            (doc,) = [d for d in documents if d["kind"] == kind and d["metadata"]["name"].endswith(name)]
            doc["metadata"]["name"] = doc["metadata"]["name"].replace(name, new)
            with self.subTest(kind=kind, new=new), self.assertRaisesRegex(tool.Problem, said):
                tool.applied(documents)
        # An object of another kind that has the name is not what the reference means.
        documents = self.again()
        (doc,) = [d for d in documents if d["metadata"]["name"].endswith(config)]
        doc["kind"] = "Secret"
        with self.assertRaisesRegex(tool.Problem, "no ConfigMap has that name"):
            tool.applied(documents)
        # Two that would be one object without the part that is another one at each pairing.
        documents = self.again()
        (doc,) = [d for d in documents if d["metadata"]["name"].endswith(config)]
        with self.assertRaisesRegex(tool.Problem, "two of the objects are ConfigMap/relay-vm-agent/relay-vm-agent-config-N"):
            tool.applied([*documents, doc])
        with self.assertRaisesRegex(tool.Problem, "more than one relay-vm-agent-config-N"):
            tool.applied([*documents, {**doc, "metadata": {**doc["metadata"], "name": "relay-vm-agent-config-2222222222"}}])
        # The installer's bundle has no Secret: the installer writes that one itself, and its input has the name.
        bundle = [d for d in documents if d["kind"] != "Secret"]
        with self.assertRaisesRegex(tool.Problem, "no Secret has that name"):
            tool.applied(bundle)
        self.assertEqual(self.found(bundle, given=[runtime.KEY_SECRET.format("0123456789ab")]), [])

    def test_a_word_that_stands_for_something_is_refused_in_an_object(self):
        """It would look like what it stands for: an object that says it and one where it was put in have the same digest."""
        text = json.dumps(tool.measure.agent_objects())
        start = re.search(r'read-at-start": "[0-9a-f]{64}"', text)[0]
        for old, new in (('"namespace": "relay-89abcdef-control"', '"namespace": "relay-N-control"'), ("config-5tm4gc4m6m", "config-N"),
                         ("installation-key-0123456789ab", "installation-key-N"), (start, 'read-at-start": "N"'),
                         (json.dumps(tool.guards.release_images(tool.measure.read)[0]), json.dumps(tool.THE_RELEASES))):
            with self.subTest(new=new), self.assertRaisesRegex(tool.Problem, "stands for something else here"):
                tool.applied(self.again((old, new)))
        documents = self.again()
        policies = [d for d in documents if d["kind"] == "NetworkPolicy" and d["spec"].get("egress")]
        policies[0]["spec"]["egress"] = tool.THE_SITES
        with self.assertRaisesRegex(tool.Problem, "stands for something else here"):
            tool.applied(documents)
        # A text may have the words, and a list of the names in a ConfigMap is no ConfigMap.
        documents = self.again()
        config = next(d for d in documents if d["kind"] == "ConfigMap")
        config["data"] = {name: 'it is "the site\'s"' for name in config["data"]}
        self.assertEqual(self.found(documents), [])
        config["data"] = sorted(config["data"])
        with self.assertRaises(AttributeError):
            tool.applied(documents)

    def test_two_volumes_or_mounts_of_one_name_are_refused(self):
        for member, row in (("volumes", {"name": "config", "emptyDir": {}}), ("volumeMounts", {"name": "tmp", "mountPath": "/tmp"})):
            documents = self.again()
            (pod,) = [d["spec"]["template"]["spec"] for d in documents if d["kind"] == "Deployment"]
            (pod if member == "volumes" else pod["containers"][0])[member].append(row)
            with self.subTest(member=member), self.assertRaisesRegex(tool.Problem, "two rows of one list"):
                tool.applied(documents)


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

    def test_two_of_one_name_are_refused_in_the_chart(self):
        """In each container that the chart has for VM sites. The last of each two is the expected one: a mapping would keep that one alone."""
        env, mount = [{"name": "B", "value": "2"}], [{"name": "v", "mountPath": "/v"}]
        wrong = {"env": [{"name": "B", "value": "1"}, *env], "volumeMounts": [{"name": "other", "mountPath": "/v"}, *mount]}

        def hub(**more):
            return tool.hub_additions(self.BEFORE, self.after(**{name: [*self.BEFORE["containers"][0][name], *rows] for name, rows in more.items()}))

        def link(**more):
            after = self.after()
            after["containers"][1].update(more)
            return tool.hub_additions(self.BEFORE, after)["containers"]["link"]

        def job(**more):
            documents = self.added(mounts=[self.INPUT, *more.get("volumeMounts", [])])
            documents[-1]["spec"]["template"]["spec"]["containers"][0]["env"] = more.get("env", [])
            return tool.job_of(tool.without_run(documents))["pod"]

        for made in (hub, link, job):
            got = made(env=env, volumeMounts=mount)
            self.assertEqual((got["env"], got["mounts"]["/v"]), ({"B": "2"}, {"name": "v"}))
            for member, key in (("env", "name"), ("volumeMounts", "mountPath")):
                with self.subTest(made=made.__name__, member=member), self.assertRaisesRegex(tool.Problem, f"two rows of one list have the same {key}"):
                    made(**{member: wrong[member]})
        self.assertEqual(tool.guarded("agent", [], [("v", "/v")])["mounts"], {"/v": "v"})
        with self.assertRaisesRegex(tool.Problem, "two rows of one list have the same mountPath, of /v"):
            tool.guarded("agent", [], [("other", "/v"), ("v", "/v")])

    def test_nothing_else_of_the_deployment_may_change(self):
        def whole(pod, **spec):
            return {"kind": "Deployment", "metadata": {"name": "relay"}, "spec": {
                "replicas": 1, "strategy": {"type": "Recreate"}, "template": {"metadata": {"labels": {"a": "b"}}, "spec": pod}, **spec}}
        got = tool.deployment_additions(whole(self.BEFORE), whole(self.after()))
        self.assertEqual(got, tool.hub_additions(self.BEFORE, self.after()))
        for change in ({"replicas": 2}, {"paused": True}, {"strategy": {"type": "RollingUpdate"}}, {"template": {"metadata": {"labels": {"a": "c"}}, "spec": self.after()}}):
            with self.subTest(change=change), self.assertRaisesRegex(tool.Problem, "than its pod"):
                tool.deployment_additions(whole(self.BEFORE), whole(self.after(), **change))

    INPUT, TMP = {"name": "site-input", "mountPath": tool.INPUT_AT, "readOnly": True}, {"name": "tmp", "mountPath": "/tmp"}

    @staticmethod
    def added(job="0123456789", inputs=("0123456789",), mounted="0123456789", mounts=(INPUT, TMP)):
        """What the chart adds in the agent's namespace: the site input and the Job that mounts it."""
        def meta(name):
            return {"name": name, "namespace": "relay-vm-agent", "labels": {"a": "b"}}
        volumes = [{"name": "tmp", "emptyDir": {}}, {"name": "site-input", "configMap": {"name": runtime.SITE_INPUT.format(mounted)}}]
        pod = {"volumes": volumes, "containers": [{"name": "installer", "volumeMounts": list(mounts)}]}
        return [*({"kind": "ConfigMap", "metadata": meta(runtime.SITE_INPUT.format(run)), "data": {"site.json": "{}"}} for run in inputs),
                {"kind": "Job", "metadata": meta(f"relay-vm-agent-install-{job}"), "spec": {"template": {"metadata": {"labels": {"a": "b"}}, "spec": pod}}}]

    def test_the_charts_run_is_one_in_all_of_its_names(self):
        self.assertEqual(tool.without_run(self.added())["metadata"]["name"], "relay-vm-agent-install")
        other = "9876543210"
        for bad in ({"job": other}, {"inputs": (other,)}, {"mounted": other}, {"inputs": ()}, {"inputs": ("0123456789", other)},
                    {"job": "N", "inputs": ("N",), "mounted": "N"}):
            with self.subTest(bad=bad), self.assertRaisesRegex(tool.Problem, "they have to be one, of one run"):
                tool.without_run(self.added(**bad))
        for name in (runtime.SITE_INPUT, runtime.KEY_SECRET):
            with self.assertRaisesRegex(tool.Problem, "ends with N already"):
                tool.numbered({"a": name.format("N")})

    def test_the_charts_installer_reads_the_input_that_it_mounts(self):
        """The comparison leaves this one mount out, because the Job here mounts the completed input at the same place."""
        for mounts in ((), (self.TMP,), ({**self.INPUT, "mountPath": "/etc/other"}, self.TMP), ({**self.INPUT, "subPath": "site.json"}, self.TMP),
                       (self.INPUT, {**self.INPUT, "mountPath": "/etc/other"}), (self.INPUT, {**self.TMP, "mountPath": tool.INPUT_AT}),
                       ({**self.TMP, "mountPath": tool.INPUT_AT}, {**self.INPUT, "mountPath": "/etc/other"}),
                       ({"name": "site-input", "mountPath": tool.INPUT_AT}, self.TMP), ({**self.INPUT, "readOnly": False}, self.TMP),
                       ({**self.INPUT, "readOnly": 1}, self.TMP)):
            with self.subTest(mounts=mounts), self.assertRaisesRegex(tool.Problem, "reads the site input at /etc/relay-vm-agent-install, and its mounts"):
                tool.without_run(self.added(mounts=mounts))

    def test_two_objects_of_one_name_in_a_render_are_refused(self):
        """Through the way that the render is read: later only the last of the two would be there."""
        def hub(pod, **metadata):
            return {"kind": "Deployment", "metadata": {"name": "relay", **metadata}, "spec": {"template": {"spec": pod}}}

        agent = {"kind": "Deployment", "spec": {"template": {"spec": {"containers": [{"name": "agent", "args": ["run"], "volumeMounts": [self.TMP]}]}}}}
        before, after, added = hub(self.BEFORE), hub(self.after()), self.added()
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "deploy/vm-agent/manifests/deployment.yaml")
            path.parent.mkdir(parents=True)
            path.write_text(yaml.safe_dump(agent), encoding="utf-8")

            def read(off, on):
                with mock.patch.multiple(tool, input_text=lambda _: "", chart_values=lambda *_: {},
                                         run=lambda argv: yaml.safe_dump_all(on if "--values" in argv else off)):
                    return tool.rendered_chart(pathlib.Path(directory), ROOT)

            got = read([before], [after, *added])
            self.assertEqual((got["job.name"], got["objects.ConfigMap/relay-vm-agent/" + runtime.SITE_INPUT.format("N")]),
                             ("relay-vm-agent-install", {"data": ["site.json"]}))
            named = [f"{d['kind']}/relay-vm-agent/{d['metadata']['name']}" for d in added]
            for off, on, who in (*(([before], [after, *added, again], name) for again, name in zip(added, named)),
                                 ([before], [after, hub(self.after(), namespace="relay"), *added], "Deployment/relay/relay"),
                                 ([before, before], [after, *added], "Deployment/relay/relay")):
                with self.subTest(who=who), self.assertRaisesRegex(tool.Problem, f"the chart makes two objects {who}$"):
                    read(off, on)

            # A role of the cluster has no namespace. With one it would be another object here, and its rules would stand for both.
            def role(verb, **metadata):
                return {"kind": "ClusterRole", "metadata": {"name": "reads", **metadata},
                        "rules": [{"apiGroups": [""], "resources": ["nodes"], "verbs": [verb]}]}

            binding = {"kind": "ClusterRoleBinding", "metadata": {"name": "reads"}, "roleRef": {"kind": "ClusterRole", "name": "reads"},
                       "subjects": [{"kind": "ServiceAccount", "namespace": "relay-vm-agent", "name": "x"}]}
            got = read([before], [after, *added, role("delete"), binding])
            self.assertEqual((got["rights.ClusterRole/reads"], got["rights.ClusterRoleBinding/reads"]["to"]), (role("delete")["rules"], "ClusterRole/reads"))
            there = {**binding, "metadata": {"name": "reads", "namespace": "relay-vm-agent"}}
            for more, kind in (([role("delete"), role("get", namespace="relay-vm-agent")], "ClusterRole"), ([binding, there], "ClusterRoleBinding"),
                               ([there], "ClusterRoleBinding")):
                with self.subTest(more=more), self.assertRaisesRegex(tool.Problem, f"names a namespace for the {kind} reads, which has none$"):
                    read([before], [after, *added, *more])

    def test_an_object_of_a_new_kind_is_refused(self):
        """Nothing here would compare it, and it would be missing in this estate."""
        made = [{"kind": kind, "metadata": {"name": "x"}, "spec": {"a": 1}} for kind in ("Job", "Role", "Certificate", "NetworkPolicy")]
        made.append({"kind": "ConfigMap", "metadata": {"name": "x", "labels": {"a": "b"}}, "data": {"b": "1", "a": "2"}, "immutable": True})
        self.assertEqual(tool.specs(made, "relay"), {"Certificate/relay/x": {"a": 1}, "NetworkPolicy/relay/x": {"a": 1},
                                                     "ConfigMap/relay/x": {"data": ["a", "b"], "immutable": True}})
        with self.assertRaisesRegex(tool.Problem, "makes a CronJob"):
            tool.specs([*made, {"kind": "CronJob", "metadata": {"name": "x"}, "spec": {}}], "relay")
        with self.assertRaises(AttributeError):  # a list of its names is no ConfigMap, here as in `applied`
            tool.specs([{**made[-1], "data": ["a", "b"]}], "relay")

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
        """Wherever they are: the installer's program takes sources from half of the repository. Only its modules are not in it."""
        files = ("deploy/helm/values.yaml", "scripts/vm-agent-install.ts", "packages/vm-agent/config.ts", "server/workers/release.ts", "package-lock.json")
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ):
            for name in [name for name in os.environ if name.startswith("GIT_")]:
                del os.environ[name]
            os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")  # no signing, no hooks: nobody's own settings
            checkout = pathlib.Path(directory)

            def git(*argv):
                return tool.run(["git", "-C", directory, "-c", "user.name=x", "-c", "user.email=x@example.org", *argv]).strip()

            for rel in files:
                (checkout / rel).parent.mkdir(parents=True, exist_ok=True)
                (checkout / rel).write_text("a\n", encoding="utf-8")
            (checkout / ".gitignore").write_text("dist/\n__pycache__/\n*.log\n", encoding="utf-8")
            git("init", "-q")
            git("add", "-A")
            git("commit", "-q", "-m", "x")
            (checkout / "node_modules/tsx").mkdir(parents=True)
            (checkout / "node_modules/tsx/a").write_text("a\n", encoding="utf-8")
            digest = hashlib.sha256(git("rev-parse", "HEAD").encode()).hexdigest()
            self.assertEqual(tool.from_checkout(checkout), {"relay_commit_sha256": digest, "relay_release": None})
            git("tag", "v1.2.3")
            self.assertEqual(tool.from_checkout(checkout), {"relay_commit_sha256": digest, "relay_release": "v1.2.3"})
            for rel in files:
                (checkout / rel).write_text("b\n", encoding="utf-8")
                with self.subTest(rel=rel), self.assertRaisesRegex(tool.Problem, f"changes of its own: {re.escape(rel)}$"):
                    tool.from_checkout(checkout)
                (checkout / rel).write_text("a\n", encoding="utf-8")
            # What Git ignores is a build of Relay's own, but for the directories that helm and kustomize read whole.
            for rel, fine in (("packages/vm-agent/dist/config.js", True), ("deploy/ci/__pycache__/a.pyc", True), ("npm.log", True),
                              ("deploy/helm/templates/dist/local.yaml", False), ("deploy/vm-agent/manifests/a.log", False)):
                (checkout / rel).parent.mkdir(parents=True, exist_ok=True)
                (checkout / rel).write_text("a\n", encoding="utf-8")
                with self.subTest(rel=rel):
                    if fine:
                        tool.from_checkout(checkout)
                    else:
                        with self.assertRaisesRegex(tool.Problem, f"changes of its own: {re.escape(rel)}$"):
                            tool.from_checkout(checkout)
                (checkout / rel).unlink()
            (checkout / "packages/vm-provider").mkdir()
            (checkout / "packages/vm-provider/new.ts").write_text("a\n", encoding="utf-8")
            with self.assertRaisesRegex(tool.Problem, "packages/vm-provider"):
                tool.from_checkout(checkout)

    def test_a_program_that_fails_is_a_problem_with_its_words(self):
        with self.assertRaisesRegex(tool.Problem, "no-such-program-anywhere did not run"):
            tool.run(["no-such-program-anywhere"])
        with self.assertRaisesRegex(tool.Problem, "failed: words"):
            tool.run([sys.executable, "-c", "import sys; sys.exit('words')"])

    @unittest.skipUnless(CHECKOUTS, "neither RELAY_CHECKOUT nor RELAY_INSTALLER_CHECKOUT names a Relay checkout")
    def test_the_file_is_what_the_checkouts_render(self):
        self.assertEqual(tool.generated(ROOT, **CHECKOUTS)[0], runtime.text_of(ROOT, tool.CONTRACT))
        for checkout in CHECKOUTS.values():
            tool.installer_reads(checkout, ROOT)


if __name__ == "__main__":
    unittest.main()
