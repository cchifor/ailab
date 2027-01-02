#!/usr/bin/env python3
"""Offline tests of the wiring between the live Relay hub and the VM agent (relay issue 1051; docs/runbooks/relay-agent-runtime.md):
scripts/relay_agent_runtime.py and what it writes, the hub's components, the agent's tree, the two small programs that run in
the cluster, and the order of the switches. No cluster, no hub, no Proxmox, no network.

The comparison with Relay's chart is test_relay_agent_chart_contract.py; the render with the real kustomize is
test-relay-vm-sites-render.sh.
"""
import contextlib
import fnmatch
import hashlib
import io
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "kubernetes/apps/relay-agent-runtime"), str(ROOT / "scripts/tests"),
                str(ROOT / "kubernetes/apps/relay-agent-runtime/recovery")]
import relay_agent_pairing as pairing  # noqa: E402
import relay_agent_recovery as recovery  # noqa: E402
import relay_agent_runtime as tool  # noqa: E402
import relay_agent_runtime_input as completing  # noqa: E402
import relay_agent_unset as unset  # noqa: E402
import relay_guest_release as made  # noqa: E402
import test_relay_agent_fleet_policy as sample  # noqa: E402

COMPONENTS = (tool.SITES, tool.POLICY)
# What a person wrote here. The generated files are the other half.
RECOVERY = f"{tool.RUNTIME}/recovery"
WRITTEN = sorted(path.relative_to(ROOT).as_posix() for rel in (*COMPONENTS, tool.RUNTIME, RECOVERY) for path in (ROOT / rel).iterdir()
                 if path.is_file() and path.relative_to(ROOT).as_posix() not in (tool.SITE_FILE, tool.GENERATED, tool.ALERT)) + [
    tool.UNIT, "scripts/relay_agent_runtime.py",
    "scripts/relay_agent_chart_contract.py", "scripts/relay-agent-chart-contract.json", "docs/runbooks/relay-agent-runtime.md"]
GENERATION = "3f0c2a52-6d0e-4c1b-9a53-0d6a0a8f3a11"
ENCRYPTED = json.dumps({"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "relay-vm-site-approver", "namespace": "relay"}, "stringData": {
    pairing.SUBJECT_KEY: "ENC[AES256_GCM,data:eA==,iv:eA==,tag:eA==,type:str]"}, "sops": {"mac": "ENC[x]"}})  # what `approver` leaves
IMAGE = {"template_name": "relay-agent-vm-0123456789ab", "image_digest": "c" * 64, "relay_commit": "e" * 40}


def docs(rel):
    return [d for d in yaml.safe_load_all((ROOT / rel).read_text(encoding="utf-8")) if d]


def of(rel, kind, name=None):
    found = [d for d in docs(rel) if d["kind"] == kind and name in (None, d["metadata"]["name"])]
    if len(found) != 1:
        raise AssertionError(f"{rel}: {len(found)} {kind} {name}")
    return found[0]


def of_text(text, name):
    found, = [d for d in yaml.safe_load_all(text) if d and d["metadata"]["name"] == name]
    return found


def input_of(text):
    """The input of the run that TEXT, the generated file, is for."""
    values = of_text(text, "relay-agent-runtime-values")["data"]
    if values["site_input"] != tool.SITE_INPUT.format(values["run"]):
        raise AssertionError(f"the input {values['site_input']} is not that of the run {values['run']}")
    return json.loads(of_text(text, values["site_input"])["data"]["site.json"])


class NothingIsOn(unittest.TestCase):
    """Merging this changes nothing that runs. A pull request that turns a switch on edits no test: what is on is let through
    here, and `check` holds the order."""

    ON = {name for name, on in tool.switches(ROOT).items() if on}

    def test_the_committed_tree_is_current_and_in_order(self):
        problems, said = tool.check(ROOT)
        self.assertEqual(problems, [])
        self.assertIn("switches on: " + (", ".join(n for n in tool.switches(ROOT) if n in self.ON) or "none"), said)

    @unittest.skipIf(ON, "a switch is on")
    def test_no_kustomization_includes_a_part_of_it(self):
        parts = [pathlib.PurePosixPath(rel).name for rel in (*COMPONENTS, tool.RUNTIME, RECOVERY)]
        for path in sorted((ROOT / "kubernetes").rglob("kustomization.yaml")):
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
            rows = [row for key in ("resources", "components", "bases") for row in document.get(key) or []]
            self.assertEqual([row for row in rows if pathlib.PurePosixPath(row).name in parts], [], path)

    def test_the_one_new_object_of_the_cluster_is_a_suspended_unit(self):
        """And it waits for the guards. That their unit is Ready only with its objects, and lists vm-agent.yaml: test_relay_agent_guards.py."""
        unit = of(tool.UNIT, "Kustomization")
        spec = unit["spec"]
        self.assertIs(spec["suspend"], "agent" not in self.ON)
        self.assertEqual((spec["path"], spec["wait"], unit["metadata"]["namespace"]), ("./" + tool.RUNTIME, False, "flux-system"))
        naming = [path for path in (ROOT / "kubernetes/apps/clusters/ai").rglob("*.yaml")
                  if tool.RUNTIME in path.read_text(encoding="utf-8")]
        self.assertEqual([path.relative_to(ROOT).as_posix() for path in naming], [tool.UNIT])
        # The units it waits for exist in this cluster, those that they wait for too, and the one of the guards is among them.
        def named(one):
            return one["metadata"]["namespace"], one["metadata"]["name"]
        found = [d for path in (ROOT / "kubernetes/apps/clusters/ai").rglob("*.yaml")
                 if "kustomize.toolkit.fluxcd.io/v1\n" in path.read_text(encoding="utf-8")
                 for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d and d["kind"] == "Kustomization"]
        known, before = {named(d): d["spec"] for d in found}, [named(unit)]
        self.assertEqual(len(known), len(found), "two units have one name")
        for one in before:  # it grows while it is read
            self.assertIn(one, known)
            before += {(row.get("namespace", one[0]), row["name"]) for row in known[one].get("dependsOn", [])}.difference(before)
        self.assertIn(named(of(tool.GUARDS_UNIT, "Kustomization")), before)

    @unittest.skipUnless("unset" in json.loads((ROOT / tool.SITE_FILE).read_text(encoding="utf-8")), "every value is set")
    def test_what_would_run_by_accident_is_refused_by_the_hub_and_the_installer(self):
        """While a value is unset, both files say so and nothing else."""
        site = json.loads((ROOT / tool.SITE_FILE).read_text(encoding="utf-8"))
        given = input_of((ROOT / tool.GENERATED).read_text(encoding="utf-8"))
        self.assertEqual((set(site), site), ({"unset"}, given))
        with self.assertRaises(completing.Refusal):
            completing.completed(json.dumps(given), GENERATION)
        values = of(tool.GENERATED, "ConfigMap", "relay-agent-runtime-values")
        self.assertEqual(values["data"]["installer_image"], tool.NO_IMAGE)
        self.assertIn(".invalid/", tool.NO_IMAGE)
        self.assertEqual(values["metadata"]["annotations"], {"config.kubernetes.io/local-config": "true"})


class TheInput(unittest.TestCase):
    """What the installer and the hub read, once every value is set."""

    def setUp(self):
        self.input = tool.example(ROOT)
        self.v = {name: value for name, value, _ in tool.sources(ROOT)}
        self.half = self.v["half"]

    def test_the_members_the_release_plan_rules_on(self):
        text, site, proxmox = json.dumps(self.input), self.input["site"], self.input["proxmox"]
        for word in ("maxWorkspaceGiB", "caFile", "tokenFile", "approval"):
            self.assertNotIn(word, text)
        self.assertNotIn("policy", self.input, "every member of it is derived by the installer")
        self.assertGreater(site["workspace"]["sizeGiB"], 0)
        band, volumes = proxmox["scope"]["vmidBand"], proxmox["volumeVmids"]
        self.assertTrue(band["min"] < volumes["min"] < volumes["max"] <= band["max"], proxmox)
        # The one slot counts from 1: its VMIDs end below the disks' (scripts/relay_agent_site.py holds the bands).
        self.assertLess(band["min"] + 2 * proxmox["slotWidth"] - 1, volumes["min"])
        # `scsi2` with a cache disk in the template, and no member without one.
        self.assertEqual(proxmox.get("templateDisks"), ["scsi2"] if tool.site_values.cache_disk(ROOT) else None)
        self.assertLessEqual(tool.number(site["release"]["minAgent"]), (0, 1, 0))
        (size,) = site["release"]["sizeProfiles"]
        self.assertEqual(set(size), {"profile", "minimum"}, "no `templates`")
        self.assertEqual((site["enrolment"], proxmox["scope"]["features"]),
                         ("delivered-secret", {"firewallApply": False, "guestFileWrite": True, "guestFileRead": False}))

    def test_the_estates_half_is_in_it_unchanged(self):
        """relay-site-input.json is the home of these, and the R1 gate is told the same."""
        def within(part, whole, at=""):
            for key, value in part.items():
                if isinstance(value, dict):
                    within(value, whole[key], f"{at}.{key}")
                else:
                    self.assertEqual(whole[key], value, f"{at}.{key}")
        within(self.half, self.input)

    def test_one_slot(self):
        install = self.input["install"]
        self.assertEqual((install["slots"], len(install["providerSlots"])), (1, 1))
        self.assertIn(install["sizeProfile"], self.input["proxmox"]["profiles"])

    def test_two_homes_that_disagree_are_refused(self):
        with Tree() as tree:
            for old, new, said in (('"namespace": "relay-vm-agent"', '"namespace": "other"', "two namespaces"),
                                   ('"origin": "https://relay.', '"origin": "https://other.', "two hubs")):
                text = tree.read(tool.site_values.RELAY_SITE)
                tree.swap(tool.site_values.RELAY_SITE, (old, new))
                self.assertIn(said, tree.run("check")[1])
                tree.write(tool.site_values.RELAY_SITE, text)

    def test_the_half_may_still_be_open(self):
        with Tree() as tree:
            tree.write(tool.site_values.RELAY_SITE, "null\n")
            tree.render()
            self.assertIn('"half"', tree.read(tool.SITE_FILE))

    def test_the_guest_reaches_the_hub_and_the_router_at_the_edge_and_what_the_firewall_opens(self):
        site = self.input["site"]
        self.assertEqual({e["name"] for e in site["release"]["endpoints"]}, {"hub", "router"})
        pinned = {(e["pinnedAddresses"][0], e["port"]) for e in site["release"]["endpoints"]}
        pins = {(p["address"], p["port"]) for p in site["egress"]["pins"]}
        self.assertLessEqual(pinned, pins)
        self.assertEqual(len(pins), 1, "an agent VM reaches one address of the estate")
        self.assertEqual(site["egress"]["ingress"], "deny-all")

    def test_the_guest_has_no_pin_of_a_ca_for_the_router(self):
        """A guest refuses a pinned CA file with more than 64 certificates, or with anything beside them, and its turn driver stops then.
        The file of its image (`hub.ca_file`) is the whole public list. The hub's own release has a pin, which is for its pods."""
        members = {"deploymentId", "routes", "access", "executionIdentity", "protocol", "selection"}
        hub = json.loads((ROOT / tool.HUB_RELEASE).read_text(encoding="utf-8"))["router"]
        self.assertEqual((set(hub), set(self.input["site"]["release"]["router"])), (members | {"caSha256"}, members))

    def test_the_recovery_generation_is_never_here(self):
        self.assertIsNone(self.input["fleetBinding"]["issuer"]["recoveryGeneration"])

    def test_no_private_key_belongs_to_the_issuer_key(self):
        """The two digests and the key follow from what makes the site this site, and from nothing that changes later."""
        issuer = self.input["fleetBinding"]["issuer"]
        self.assertRegex(issuer["issuerPublicKey"], r"^[A-Za-z0-9_-]{43}$")
        v = {**self.v, **tool.manifests(ROOT), "attempt": 7, "run": 3,
             "release_part": tool.example_part(ROOT, "x", "v9.9.9", "0" * 40, "0" * 64)}
        again = tool.site_input(v)["fleetBinding"]
        self.assertEqual((again["siteDigest"], again["issuer"]), (self.input["fleetBinding"]["siteDigest"], issuer))
        self.assertNotEqual(tool.site_input({**v, "name": "other"})["fleetBinding"]["siteDigest"], again["siteDigest"])


class OneHome(unittest.TestCase):
    """No value is typed twice."""

    def test_no_written_file_repeats_a_value_of_the_site(self):
        v = {name: value for name, value, _ in tool.sources(ROOT)}
        proxmox = v["half"]["proxmox"]
        words = {name: str(v[name]) for name in ("name", "cluster_uid")}
        if v["release_part"]:
            words["runtime_digest"] = v["release_part"]["runtimeDigest"]
        words.update({f"control plane {a}": a for a in v["control_planes"]}, edge=tool.edge(v), hub=v["half"]["hub"]["origin"],
                     proxmox=proxmox["origin"].split(":")[1][2:], pool=proxmox["scope"]["pool"], node=next(iter(proxmox["scope"]["nodes"])),
                     vnet=next(iter(proxmox["firewall"]["bridge"].values())), resolver=v["half"]["site"]["egress"]["resolvers"][0],
                     **{f"vmid {n}": str(n) for part in ("vmidBand",) for n in proxmox["scope"][part].values()},
                     **{f"disk vmid {n}": str(n) for n in proxmox["volumeVmids"].values()})
        for rel in WRITTEN:
            text = (ROOT / rel).read_text(encoding="utf-8")
            for name, word in words.items():
                self.assertIsNone(re.search(rf"(?<![\w.-]){re.escape(word)}(?![\w-])", text), f"{rel} repeats {name} = {word}")

    def test_no_written_policy_names_an_address(self):
        for rel in (f"{tool.RUNTIME}/networkpolicy.yaml", f"{tool.SITES}/network-policy.yaml"):
            self.assertNotIn("ipBlock:", "\n".join(line for line in (ROOT / rel).read_text(encoding="utf-8").splitlines()
                                                  if not line.lstrip().startswith("#")))
            self.assertIsNone(re.search(r"\d+\.\d+\.\d+\.\d+", (ROOT / rel).read_text(encoding="utf-8")), rel)

    def test_every_source_is_read(self):
        """A value changed in its one file reaches the input: none is a copy that somebody forgot."""
        with Tree() as tree:
            before = json.dumps(tool.example(tree.root))
            for rel, old, new in (
                    (tool.site_values.INPUTS, "name: ailab-vm-1", "name: other-vm-1"),
                    (tool.site_values.INPUTS, "attempt: 1", "attempt: 2"),
                    (tool.site_values.RELAY_SITE, '"cores": 4', '"cores": 6'),
                    (tool.CLUSTER, "faf3a521", "00000000"),
                    (tool.HUB_RELEASE, "canary-pi-qwen", "other-model")):
                with self.subTest(rel=rel, new=new):
                    text = tree.read(rel)
                    self.assertIn(old, text)
                    tree.write(rel, text.replace(old, new))
                    self.assertNotEqual(json.dumps(tool.example(tree.root)), before)
                    tree.write(rel, text)

    def test_the_statement_is_relays_form_and_only_there_when_the_owner_says_it(self):
        with Tree() as tree:
            tree.fill()
            router = json.loads(tree.read(tool.HUB_RELEASE))["router"]
            for value in (False, True):
                tree.state(value)
                tree.render()
                release = json.loads(tree.read(tool.SITE_FILE))["release"]
                self.assertEqual(release.get("localModel"), {"statement": tool.STATEMENT, "model": router["routes"][0], "startsPerDay": 20} if value else None)
                self.assertEqual(input_of(tree.read(tool.GENERATED))["site"]["release"], release)
            self.assertIn(router["routes"][0], tree.read(tool.ALERT))
            for name, wrong in (("routes", router["routes"] + ["default"]), ("access", ["local", "api"]), ("access", ["api"]),
                                ("selection", {"kind": "route", "alias": router["routes"][0]})):
                with self.subTest(name=name, wrong=wrong):
                    whole = json.loads(tree.read(tool.HUB_RELEASE))
                    tree.write(tool.HUB_RELEASE, json.dumps({**whole, "router": {**router, name: wrong}}))
                    self.assertIn("not exactly one local route", tree.run("render")[1])
                    tree.write(tool.HUB_RELEASE, json.dumps(whole))

    def test_the_alert_asks_for_the_labels_that_the_router_has(self):
        """The Router's own rules read the same counter by these labels (kubernetes/apps/infrastructure/monitoring/llm-router-rules.yaml)."""
        rule, = of(tool.ALERT, "PrometheusRule")["spec"]["groups"][0]["rules"]
        series = set(re.findall(r"(llm_router_\w+)\{([^}]*)\}", rule["expr"]))
        self.assertEqual(len(series), 1)
        (metric, matchers), = series
        known = (ROOT / "kubernetes/apps/infrastructure/monitoring/llm-router-rules.test.yaml").read_text(encoding="utf-8")
        there = {name for row in re.findall(metric + r"\{([^}]*)\}", known) for name in re.findall(r"(\w+)=", row)}
        self.assertLessEqual(set(re.findall(r'(\w+)[!=]=?~?"', matchers)), there)
        lan = re.compile(re.search(r'account!~"([^"]+)"', matchers).group(1))
        self.assertEqual([bool(lan.fullmatch(name)) for name in ("lan-192.0.2.7-18020", "codex-2", "claude", "lan-openai")], [True, False, False, False])

    def test_the_copies_are_copies(self):
        self.assertEqual(of(tool.GENERATED, "ConfigMap", "relay-vm-agent-openbao-ca")["data"]["ca.crt"],
                         (ROOT / tool.AILAB_CA).read_text(encoding="utf-8"))

    def test_the_names_two_files_have_to_share(self):
        installer = f"{tool.RUNTIME}/installer.yaml"
        role = of(installer, "Role")
        secrets = {name for rule in role["rules"] if rule["resources"] == ["secrets"] for name in rule.get("resourceNames", [])}
        unset = tool.KEY_SECRET.format("unset")
        self.assertEqual(secrets, {unset, *(tool.REFERENCES[k] for k in ("livenessKeySecret", "enrollmentTokenSecret"))})
        # kustomization.yaml writes the pairing's own name over that one.
        role = of(f"{tool.RUNTIME}/installer.yaml", "Role")
        self.assertEqual(role["rules"][0]["resourceNames"][0], unset)
        (written,) = [row["targets"] for row in yaml.safe_load((ROOT / tool.RUNTIME / "kustomization.yaml").read_text(encoding="utf-8"))["replacements"]
                      if row["source"]["fieldPath"] == "data.installation_key"]
        self.assertEqual(written, [{"select": {"kind": "Role", "name": role["metadata"]["name"], "namespace": role["metadata"]["namespace"]},
                                    "fieldPaths": ["rules.0.resourceNames.0"]}])
        values = of(tool.GENERATED, "ConfigMap", "relay-agent-runtime-values")["data"]
        external = of(f"{tool.RUNTIME}/credentials.yaml", "ExternalSecret")
        self.assertEqual(external["spec"]["target"]["name"], tool.REFERENCES["proxmoxTokenSecret"])
        namespace = tool.manifests(ROOT)["agent_namespace"]
        (cluster,) = [name for rule in of(installer, "ClusterRole", "relay-vm-agent-install")["rules"]
                      for name in rule.get("resourceNames", []) if name.endswith("-cluster-uid")]
        self.assertEqual(cluster, f"relay-vm-agent-{namespace}-cluster-uid")
        for path in sorted((ROOT / tool.RUNTIME).glob("*.yaml")):
            for d in yaml.safe_load_all(path.read_text(encoding="utf-8")):
                if d and "namespace" in d.get("metadata", {}):
                    self.assertEqual(d["metadata"]["namespace"], namespace, path)
        # The hub's objects of the site, which the installer may write there by name.
        binding = tool.manifests(ROOT)["binding_object"]
        granted = {name for rule in of(f"{tool.SITES}/installer-role.yaml", "Role", "relay-vm-agent-install")["rules"]
                   for name in rule.get("resourceNames", [])}
        self.assertEqual(granted, {binding, binding + "-client"})
        client = of(f"{tool.SITES}/client-certificate.yaml", "Certificate")
        self.assertEqual({client["metadata"]["name"], client["spec"]["secretName"], client["spec"]["commonName"]}, {binding + "-client"})
        issuer = tool.example(ROOT)["fleetBinding"]["hubClientCertificate"]["issuer"]
        self.assertEqual({key: client["spec"]["issuerRef"].get(key) for key in issuer}, issuer)
        # And the installer only waits for it: a Certificate writes the Secret of whatever name it states.
        rights = [rule["verbs"] for rule in of(f"{tool.SITES}/installer-role.yaml", "Role", "relay-vm-agent-install")["rules"]
                  if rule["resources"] == ["certificates"]]
        self.assertEqual(rights, [["get", "list", "watch"]])
        # The run's own input: kustomization.yaml writes its name into the Job.
        (written,) = [row["targets"] for row in yaml.safe_load((ROOT / tool.RUNTIME / "kustomization.yaml").read_text(encoding="utf-8"))["replacements"]
                      if row["source"]["fieldPath"] == "data.site_input"]
        self.assertEqual(written, [{"select": {"kind": "Job", "name": "relay-vm-agent-install"},
                                    "fieldPaths": ["spec.template.spec.volumes.[name=site-input].configMap.name"]}])
        # The generation: the ConfigMap the hub mounts, the right to read it, and the program that does.
        (read,) = of(f"{tool.SITES}/installer-role.yaml", "Role", "relay-vm-agent-recovery-generation")["rules"]
        self.assertEqual(read, {"apiGroups": [""], "resources": ["configmaps"], "resourceNames": [completing.CONFIGMAP], "verbs": ["get"]})
        fencing = (ROOT / "kubernetes/components/relay-restore-fencing/deployment.yaml").read_text(encoding="utf-8")
        self.assertIn(completing.CONFIGMAP, fencing)
        self.assertIn(completing.KEY, fencing)


class Credentials(unittest.TestCase):
    def test_no_secret_is_in_the_tree(self):
        for rel in [*WRITTEN, *tool.RENDERED, tool.GUEST_RELEASE, tool.RELEASE_PART]:
            text = (ROOT / rel).read_text(encoding="utf-8")
            for pattern in (r"BEGIN (?:[A-Z]+ )?PRIVATE KEY", r"PVEAPIToken=", r"(?m)^kind: Secret$", r"\bhvs\.", r"\bs\.[A-Za-z0-9]{24}\b",
                            r"[a-z0-9-]+@pve![a-z0-9-]+=", r"rly_[a-z]+_[A-Za-z0-9]{16}"):
                self.assertIsNone(re.search(pattern, text), f"{rel}: {pattern}")

    def test_git_takes_every_file(self):
        """A file that .gitignore names is there for who wrote it and for nobody else: *.pem, for one."""
        ignored = [line for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines() if line and line[0] not in "#!"]
        self.assertIn("*.pem", ignored)
        for folder in (tool.SITES, tool.POLICY, tool.RUNTIME):
            for path in (ROOT / folder).rglob("*"):
                if "__pycache__" in path.parts:  # what running the program here leaves
                    continue
                self.assertEqual([p for p in ignored if fnmatch.fnmatch(path.name, p.rstrip("/"))], [], path)

    def test_the_one_credential_is_the_providers_token_by_a_login_of_its_own(self):
        rel = f"{tool.RUNTIME}/credentials.yaml"
        account, store, external = of(rel, "ServiceAccount"), of(rel, "SecretStore"), of(rel, "ExternalSecret")
        self.assertIs(account["automountServiceAccountToken"], False)
        login = store["spec"]["provider"]["vault"]["auth"]["kubernetes"]
        (audience,) = login["serviceAccountRef"].pop("audiences")
        self.assertEqual(login["serviceAccountRef"], {"name": account["metadata"]["name"]})
        self.assertEqual([row["remoteRef"] for row in external["spec"]["data"]], [{"key": "relay-agent-vm/provider", "property": "api_token"}])
        self.assertNotIn("dataFrom", external["spec"])
        self.assertEqual(external["spec"]["target"]["template"]["mergePolicy"], "Replace")
        job = (ROOT / "kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml").read_text(encoding="utf-8")
        self.assertIn(f"write_role {login['role']} {account['metadata']['name']} {account['metadata']['namespace']} {audience}\n", job)

    def test_the_installer_cannot_read_the_proxmox_token(self):
        documents = docs(f"{tool.RUNTIME}/installer.yaml") + docs(f"{tool.SITES}/installer-role.yaml")
        for d in documents:
            for rule in d.get("rules", []):
                self.assertNotIn("*", [*rule["verbs"], *rule["resources"], *rule["apiGroups"]])
                self.assertNotIn(tool.REFERENCES["proxmoxTokenSecret"], rule.get("resourceNames", []))
                if "secrets" in rule["resources"]:
                    self.assertEqual(d["metadata"]["namespace"], "relay-vm-agent")
                    self.assertTrue(rule.get("resourceNames") or rule["verbs"] == ["create"], "a read of a Secret names it")
        mounted = json.dumps(of(f"{tool.RUNTIME}/installer.yaml", "Job"))
        self.assertNotIn(tool.REFERENCES["proxmoxTokenSecret"], mounted)
        self.assertNotIn('"secret"', mounted)


class Network(unittest.TestCase):
    """Least access: the installer and the agent to DNS, the API server and the edge; the hub to the agent's two listeners.
    The one path to Proxmox is the agent's, in Relay's bundle, from the site input."""

    DNS = ("kube-system", {"k8s-app": "kube-dns"})
    EDGE = ("edge", {"app.kubernetes.io/name": "edge-proxy"})

    def setUp(self):
        self.agent = {d["metadata"]["name"]: d["spec"] for d in docs(f"{tool.RUNTIME}/networkpolicy.yaml")}

    def rules(self, spec):
        out = []
        for rule in spec.get("egress", []):
            (peer,) = rule["to"]
            self.assertEqual(set(peer), {"namespaceSelector", "podSelector"}, "never a whole namespace, never an address")
            where = peer["namespaceSelector"]["matchLabels"]
            self.assertEqual(set(where), {"kubernetes.io/metadata.name"})
            out.append(((where["kubernetes.io/metadata.name"], peer["podSelector"]["matchLabels"]),
                        sorted((p["protocol"], p["port"]) for p in rule["ports"])))
        return out

    def test_the_agents_namespace(self):
        self.assertEqual(set(self.agent), {"relay-vm-agent-namespace", "relay-vm-agent-install", "relay-vm-agent-edge",
                                           "relay-vm-agent-kubernetes-api"})
        self.assertEqual(self.agent["relay-vm-agent-namespace"], {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]}, "default deny")
        self.assertEqual(self.agent["relay-vm-agent-install"]["podSelector"], {"matchLabels": {"app.kubernetes.io/name": "relay-vm-agent-install"}})
        self.assertEqual(self.rules(self.agent["relay-vm-agent-install"]), [(self.DNS, [("TCP", 53), ("UDP", 53)])])
        both = [{"key": "app.kubernetes.io/name", "operator": "In", "values": ["relay-vm-agent", "relay-vm-agent-install"]}]
        self.assertEqual(self.agent["relay-vm-agent-edge"]["podSelector"], {"matchExpressions": both})
        self.assertEqual(self.rules(self.agent["relay-vm-agent-edge"]), [(self.EDGE, [("TCP", 8443)])])
        api = self.agent["relay-vm-agent-kubernetes-api"]
        self.assertEqual(api["endpointSelector"], {"matchExpressions": both})
        self.assertEqual(api["egress"], [{"toEntities": ["kube-apiserver"], "toPorts": [{"ports": [
            {"port": "443", "protocol": "TCP"}, {"port": "6443", "protocol": "TCP"}]}]}])
        for name, spec in self.agent.items():
            self.assertFalse(spec.get("ingress"), f"{name}: who may call the agent is in Relay's bundle, from the site input")
        self.assertEqual(self.agent["relay-vm-agent-install"]["policyTypes"], ["Ingress", "Egress"], "nobody calls the installer")
        labels = of(f"{tool.RUNTIME}/installer.yaml", "Job")["spec"]["template"]["metadata"]["labels"]
        self.assertEqual(labels["app.kubernetes.io/name"], "relay-vm-agent-install")

    def test_the_hub_opens_the_agents_two_ports_and_admits_nobody(self):
        spec = of(f"{tool.SITES}/network-policy.yaml", "NetworkPolicy")["spec"]
        hub = tool.manifests(ROOT)
        self.assertEqual((spec["podSelector"], spec["policyTypes"]), ({"matchLabels": hub["hub_labels"]}, ["Egress"]))
        self.assertNotIn("ingress", spec)
        self.assertEqual(self.rules(spec), [((hub["agent_namespace"], {"app.kubernetes.io/name": "relay-vm-agent"}),
                                             [("TCP", tool.BINDING_PORT), ("TCP", tool.LIVENESS_PORT)])])

    def test_the_input_gives_the_agent_proxmox_and_the_hub_the_agent(self):
        network, binding = (tool.example(ROOT)[key] for key in ("network", "fleetBinding"))
        self.assertEqual(network["proxmox"], {"cidrs": [tool.example(ROOT)["proxmox"]["origin"][len("https://"):].split(":")[0] + "/32"]})
        self.assertEqual(network["hubIngress"], {"namespace": "relay", "podLabels": tool.manifests(ROOT)["hub_labels"]})
        for cidrs in (network["hub"]["cidrs"], network["kubernetesApi"]["cidrs"]):
            self.assertTrue(cidrs and all(c.endswith("/32") for c in cidrs))
        self.assertTrue(binding["origin"].endswith(f":{tool.BINDING_PORT}") and binding["livenessOrigin"].endswith(f":{tool.LIVENESS_PORT}"))


class Tree:
    """A copy of the files the tool reads and writes, to change one. It starts with every value unset, every switch off and a
    hub of 0.29.0, whatever main has by now: the tests must not stop the pull requests that they are about."""

    def __enter__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        hub_ca = yaml.safe_load((ROOT / tool.site_values.INPUTS).read_text(encoding="utf-8"))["hub"]["ca_file"]
        for rel in {*tool.SOURCES, *tool.RENDERED, tool.UNIT, tool.APPLIER_UNIT, tool.SIGNER, pairing.SWITCH, hub_ca, tool.site_values.VNETS,
                    pairing.KUSTOMIZATION, tool.guards.AGENT_GUARDS, *tool.LOOKING.values()}:
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / rel, self.root / rel)
        self.suspend(tool.SIGNER, True)
        self.looking(False)
        unset.agents_rules(self.root)
        self.suspend(tool.GUARDS_UNIT, False)
        self.reset()
        return self

    def reset(self):
        unset.vm_site(self.root)
        self.state(False, None)
        self.render()

    def sub(self, rel, pattern, new):
        self.write(rel, re.sub(pattern, new, self.read(rel)))

    def __exit__(self, *_):
        self.tmp.cleanup()

    def read(self, rel):
        return (self.root / rel).read_text(encoding="utf-8")

    def write(self, rel, text):
        (self.root / rel).write_bytes(text.encode("utf-8"))

    def swap(self, rel, *pairs):
        text = self.read(rel)
        for old, new in pairs:
            if old not in text:
                raise AssertionError(f"{rel}: no {old!r}")
            text = text.replace(old, new, 1)
        self.write(rel, text)

    def run(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tool.main(list(argv), root=self.root)
        return code, out.getvalue() + err.getvalue()

    def include(self, *names):
        """The hub's overlay as text, so that it stays the file a person wrote."""
        text = re.sub(rf"(?m)^- \.\./\.\./\.\./components/({'|'.join(OURS)})\n", "", self.read(pairing.HUB_OVERLAY))
        self.write(pairing.HUB_OVERLAY, text + "".join(f"- ../../../components/{name}\n" for name in names))

    def looking(self, value):
        """The schedules of the workflows that look by themselves."""
        for rel in tool.LOOKING.values():
            self.write(rel, tool.schedule(self.read(rel), value))

    def run_two(self, value):
        self.write(tool.AGENT_OVERLAY, tool.recovery(self.read(tool.AGENT_OVERLAY), value))

    def suspend(self, rel, value):
        document = yaml.safe_load(self.read(rel))
        document["spec"]["suspend"] = value
        self.write(rel, yaml.safe_dump(document))

    def network(self, value):
        hosts = yaml.safe_load(self.read(tool.site_values.VNETS))
        for node in json.loads(self.read(tool.site_values.RELAY_SITE))["proxmox"]["scope"]["nodes"]:
            hosts["hosts"][node]["apply"] = value
        self.write(tool.site_values.VNETS, yaml.safe_dump(hosts))

    def fill(self):
        """Every value set, as the pull requests of the runbook would, and everything still off."""
        facts = f"proxmox_ca_certificate: {json.dumps((ROOT / tool.AILAB_CA).read_text(encoding='utf-8'))}"
        self.write(tool.host_facts.FILE, re.sub(r'(?m)^proxmox_ca_certificate: .*$', lambda _: facts, self.read(tool.host_facts.FILE)))
        self.pin()
        self.take(IMAGE)
        self.write(f"{tool.POLICY}/policy-public-key.pub", made.owner()[1])
        self.limits()
        self.render()

    def limits(self, **over):
        """The owner's limits for the agents, or null for a name that OVER gives as None."""
        unset.limits(self.root, **over)

    def manifest(self, version="0.29.0", managed=1, digest="9" * 64, **over):
        """Another worker runtime manifest in the part of the release that is pinned and runs."""
        part, pinned = json.loads(self.read(tool.RELEASE_PART)), json.loads(self.read(tool.GUEST_RELEASE))
        manifest = {**part["runtime"]["manifest"], "version": version, "supervisorConfig": {"terminal": {"harness": "pi", "managedPi": managed}}, **over}
        part = {**part, "runtimeDigest": digest, "runtime": {"manifest": manifest}}
        self.write(tool.RELEASE_PART, tool.pretty(part))
        self.write(tool.GUEST_RELEASE, tool.pretty({**pinned, "part": part}))

    def state(self, value=True, since="v0.29.0", statement=tool.STATEMENT):
        """The owner's statement, and the first release that `generate` saw with it."""
        self.sub(tool.site_values.INPUTS, r"(?m)^  no_token_limit: \w+$", f"  no_token_limit: {str(value).lower()}")
        self.write(tool.CHART, tool.pretty({**json.loads(self.read(tool.CHART)), "local_model": since and {
            "statement_sha256": hashlib.sha256(statement.encode()).hexdigest(), "since": since}}))

    def pin(self, version="v0.29.0", commit="e" * 40, agent="sha256:" + "a" * 64, installer="sha256:" + "b" * 64):
        """What CI writes for a pinned Relay release. Each has an artifact of its own."""
        digest = "sha256:" + ("d" * 64 if version == "v0.29.0" else hashlib.sha256(version.encode()).hexdigest())
        text = self.read(tool.guest_units.INPUTS)
        for name, value in (("relay_artifact", digest), ("version", version), ("commit", commit), ("artifact", digest)):
            text = re.sub(rf"(?m)^  {name}: \S+$", f"  {name}: {value}", text)
        self.write(tool.guest_units.INPUTS, text)
        image = agent and tool.guest_units.reference("relay/vm-agent", agent)
        self.write(tool.GUEST_RELEASE, tool.pretty({"artifact": digest, "turnDriver": "f" * 64,
                                                    **dict(zip(tool.guest_units.AGENT_IMAGES, (agent, installer))),
                                                    "part": image and made.part(version, commit, image, "f" * 64)}))

    def take(self, image):
        """What the merged pull request `relay-agent/vm-image` does."""
        release, why = tool.next_release(self.root, image)
        if release is None:
            raise AssertionError(why)
        tool.take_release(self.root, release)

    def render(self):
        code, said = self.run("render")
        if code:
            raise AssertionError(said)

    def approve(self, name="ailab-vm-1", key="k"):
        """An approvals file as the pairing tool writes one for the site of this tree, and the record beside it."""
        rows = [{**tool.entry_of(tool.documents(self.root)[2]), "name": name, "publicKey": key * 43, "approvedBy": approval(name)["approvedBy"]}] if name else []
        self.write(pairing.APPROVALS, json.dumps({"version": 1, "approvals": rows}))
        left, late = pairing.record(self.root)
        left = [line for line in left if not any(part in line for part in ("switch", "are off"))]
        if left:
            raise AssertionError(left)
        return late

    def everything_on(self):
        """Switch 1 to 4 and run 2, as text edits, so that the overlay stays the file a person wrote. The signer runs since before."""
        self.state()
        self.fill()
        self.write(pairing.HUB_OVERLAY, self.read(pairing.HUB_OVERLAY) + "# VM sites (docs/runbooks/relay-agent-runtime.md).\n"
                   + "".join(f"- ../../../components/{name}\n" for name in OURS))
        self.network(True)
        for rel in (tool.APPLIER_UNIT, tool.SIGNER):
            self.suspend(rel, False)
        for unit in (tool.UNIT, pairing.SWITCH):
            self.swap(unit, ("  suspend: true\n", "  suspend: false\n"))
        self.looking(True)
        self.run_two(True)
        self.approve()
        self.sign()
        self.render()

    def sign(self, **over):
        """The policy for the sites that the tree approves, as it was merged and as it is signed."""
        whole = sample.request(epoch=4)
        sites = [{**whole["installations"][0], "tenantId": tool.tenant(self.root), "installationId": tool.installation_of(row["publicKey"])}
                 for row in tool.approvals(self.root)]
        signed = made.policy(**{**whole, "installations": sites, **over})
        self.write(tool.REQUEST, tool.pretty(json.loads(signed)["policy"]))
        self.write(f"{tool.POLICY}/policy.json", signed)


OURS = ("relay-vm-sites", "relay-vm-site-approvals", "relay-fleet-policy")
HUB = OURS[:2]


def approval(name):
    """One row in the form of scripts/relay_agent_pairing.py, whatever its members are."""
    import test_relay_agent_pairing as rows
    return {**rows.ENTRY, "name": name, "approvedBy": rows.BY}


class Rendering(unittest.TestCase):
    def test_a_stale_file_is_found_and_render_repairs_it(self):
        with Tree() as tree:
            for rel in (tool.SITE_FILE, tool.GENERATED):
                before = tree.read(rel)
                tree.write(rel, before + "\n")
                code, said = tree.run("check")
                self.assertEqual(code, 1)
                self.assertIn(f"{rel} is stale", said)
                tree.render()
                self.assertEqual(tree.run("check")[0], 0)
                self.assertEqual(tree.read(rel), before)

    def test_the_whole_input_with_every_value_set(self):
        with Tree() as tree:
            tree.fill()
            self.assertEqual(tree.run("check"), (0, "relay_agent_runtime: OK (switches on: none)\n"))
            made_docs = {d["metadata"]["name"]: d for d in yaml.safe_load_all(tree.read(tool.GENERATED))}
            given = input_of(tree.read(tool.GENERATED))
            self.assertEqual(given["site"], json.loads(tree.read(tool.SITE_FILE)), "the hub reads what the installer reads")
            self.assertEqual(set(given), set(tool.example(ROOT)))
            values = made_docs["relay-agent-runtime-values"]["data"]
            self.assertEqual((values["installer_image"][-8:], values["policy_epoch"]), ("b" * 8, ""))
            self.assertNotIn(tool.REFERENCES["fleetPolicyConfigMap"], made_docs, "the installer waits for it")
            self.assertIn('value: "unset"', tree.read(tool.POLICY_PATCH))

            # A new policy is another run of the installer; so is another image, another input and a higher `run`.
            runs = {values["run"]}
            tree.sign()
            tree.render()
            made_docs = {d["metadata"]["name"]: d for d in yaml.safe_load_all(tree.read(tool.GENERATED))}
            self.assertEqual(made_docs[tool.REFERENCES["fleetPolicyConfigMap"]]["data"]["policy.json"], tree.read(f"{tool.POLICY}/policy.json"))
            self.assertEqual(made_docs["relay-agent-runtime-values"]["data"]["policy_epoch"], "4")
            self.assertIn('RELAY_FLEET_POLICY_EPOCH\n          value: "4"', tree.read(tool.POLICY_PATCH))
            runs.add(made_docs["relay-agent-runtime-values"]["data"]["run"])
            for rel, old, new in ((tool.RELEASE, "install@sha256:b", "install@sha256:c"), (tool.site_values.INPUTS, "  run: 1", "  run: 2"),
                                  (tool.site_values.INPUTS, "attempt: 1", "attempt: 2")):
                tree.swap(rel, (old, new))
                tree.render()
                runs.add(next(yaml.safe_load_all(tree.read(tool.GENERATED)))["data"]["run"])
            self.assertEqual(len(runs), 5)

    def test_a_malformed_source_writes_nothing(self):
        bad = ((tool.RELEASE, "agent_image: null", "agent_image: registry.chifor.me/relay/vm-agent@sha256:" + "a" * 64),
               (tool.RELEASE, "turn_driver: null\n", ""),
               (tool.RELEASE, "turn_driver: null\n", "turn_driver: null\nfirst_hub_release: null\n"),
               (tool.GUEST_RELEASE, '"relay/vm-agent": null', '"relay/vm-client": null'),
               (tool.GUEST_RELEASE, '"artifact": null', '"artifact": "sha256:00"'),
               (tool.GUEST_RELEASE, '"part": null', '"part": {}'),
               (tool.RELEASE_PART, "{}", '{"version": 1}'),
               (tool.site_values.INPUTS, "slots: 1", "slots: 2"),
               (f"{tool.POLICY}/policy-public-key.pub", "OWNER-FILLS", "-----BEGIN PRIVATE KEY-----"),
               (f"{tool.POLICY}/policy.json", "OPERATOR-FILLS", "policy"),
               (tool.HUB_RELEASE, '"router": {', '"rooter": {'))
        for rel, old, new in bad:
            with self.subTest(rel=rel, new=new), Tree() as tree:
                tree.swap(rel, (old, new))
                before = {rel: tree.read(rel) for rel in tool.RENDERED}
                for command in ("check", "render"):
                    code, said = tree.run(command)
                    self.assertEqual(code, 1, said)
                    self.assertTrue(said.startswith("relay_agent_runtime: "), said)
                self.assertEqual({rel: tree.read(rel) for rel in tool.RENDERED}, before)

    def test_a_policy_without_the_key_that_verifies_it_is_refused(self):
        with Tree() as tree:
            tree.sign()
            self.assertIn("without the key", tree.run("render")[1])

    def test_only_what_the_owner_signed_is_a_policy(self):
        """The hub would take anything else for none, after a rollout. The key and the signature are real ones, made for this run."""
        with Tree() as tree:
            tree.fill()
            tree.sign(note="Zürich")
            signed = json.loads(tree.read(f"{tool.POLICY}/policy.json"))
            self.assertEqual(tree.run("render")[0], 0)
            wrong = [{**signed, "signature": value} for value in (None, "", "x", ["0" * 128], "0" * 128, signed["signature"].upper(), signed["signature"][:-2])]
            wrong += [{**signed, "policy": {**signed["policy"], **other}} for other in ({"epoch": 5}, {"note": "Zurich"}, {"more": None})]
            for document in (*wrong, json.loads(made.policy(by=2, note="Zürich"))):
                with self.subTest(document=document):
                    tree.write(f"{tool.POLICY}/policy.json", json.dumps(document))
                    for command in ("check", "render"):
                        code, said = tree.run(command)
                        self.assertEqual((code, "its signature over this policy does not verify" in said), (1, True), said)
            # Another order of the members is the same policy, and another key is another owner.
            tree.write(f"{tool.POLICY}/policy.json", json.dumps({"signature": signed["signature"], "policy": dict(reversed(signed["policy"].items()))}))
            self.assertEqual(tree.run("render")[0], 0)
            tree.write(f"{tool.POLICY}/policy-public-key.pub", made.owner(2)[1])
            self.assertIn("its signature over this policy does not verify", tree.run("check")[1])
            rsa = made.openssl("pkey", "-pubout", data=made.openssl("genpkey", "-algorithm", "rsa")).decode("ascii")
            tree.write(f"{tool.POLICY}/policy-public-key.pub", rsa)
            self.assertIn("is not one PEM public key", tree.run("check")[1])

    @unittest.skipUnless(os.name == "posix", "the stand-in openssl is a script with a shebang")
    def test_a_signature_that_could_not_be_checked_is_no_wrong_one(self):
        with Tree() as tree, tempfile.TemporaryDirectory() as directory:
            tree.fill()
            tree.sign(note="not asked before")
            with mock.patch.dict(os.environ, {"PATH": directory}):
                self.assertIn("could not be checked: openssl did not run", tree.run("check")[1])
                pathlib.Path(directory, "openssl").write_text("#!/bin/sh\necho 'pkeyutl: Unknown option: -rawin' >&2\nexit 1\n", encoding="ascii")
                pathlib.Path(directory, "openssl").chmod(0o755)
                self.assertIn("openssl 3 is needed (exit 1: pkeyutl: Unknown option", tree.run("check")[1])
            self.assertEqual(tree.run("render")[0], 0, "and it is asked again")

    def test_the_guests_part_comes_from_the_pinned_artifact(self):
        with Tree() as tree, tempfile.TemporaryDirectory() as directory:
            made.write(directory, made.make())
            artifact = tool.guest_units.Artifact(directory)
            tree.swap(tool.guest_units.INPUTS, ("relay_artifact: null", f"relay_artifact: {artifact.digest}"),
                      ("  artifact: null", f"  artifact: {artifact.digest}"))
            self.assertIn("is not of the guest artifact", tree.run("check")[1])
            self.assertEqual(tree.run("guest")[0], 1, "a pinned artifact is not guessed")
            images = pathlib.Path(directory, tool.guest_units.IMAGES)
            self.assertEqual(tree.run("guest", "--artifact", directory)[0], 1, "and neither are the images")
            part_file = pathlib.Path(directory, tool.guest_units.PART)
            part_file.write_text("null", encoding="utf-8")
            images.write_text('{"relay/vm-agent": null}', encoding="utf-8")
            self.assertIn("is not what relay_agent_guest_units.py `images` writes", tree.run("guest", "--artifact", directory)[1])
            found = dict(zip(tool.guest_units.AGENT_IMAGES, ("sha256:" + "a" * 64, "sha256:" + "b" * 64)))
            images.write_text(json.dumps(found), encoding="utf-8")
            before = tree.read(tool.GUEST_RELEASE)
            self.assertIn("release-part.json is", tree.run("guest", "--artifact", directory)[1], "and neither is what the release says of a site")
            self.assertEqual(tree.read(tool.GUEST_RELEASE), before)
            driver = made.digest(made.content()[tool.guest_units.TURN_DRIVER]).removeprefix("sha256:")
            tree.sub(tool.guest_units.INPUTS, r"(?m)^  version: null$", f"  version: {artifact.version}")
            tree.sub(tool.guest_units.INPUTS, r"(?m)^  commit: null$", f"  commit: {artifact.commit}")
            image = tool.guest_units.reference("relay/vm-agent", found["relay/vm-agent"])
            for commit, fine in (("0" * 40, False), (artifact.commit, True)):
                part = made.part(artifact.version, commit, image, driver)
                part_file.write_text(json.dumps(part), encoding="utf-8")
                code, said = tree.run("guest", "--artifact", directory)
                self.assertEqual(code == 0, fine, said)
            wanted = {"artifact": artifact.digest, "turnDriver": driver, **found, "part": part}
            self.assertEqual(json.loads(tree.read(tool.GUEST_RELEASE)), wanted)
            tree.render()
            self.assertEqual(tree.run("check")[0], 0, "and the files made from it are current")
            # The releases of the hosts' tree wait for this command, so it needs and writes nothing of the VM site.
            tree.write(tool.APPROVED, '{"ailab-vm-1": {}}')
            self.assertIn("is not of its form", tree.run("render")[1])
            tree.write(tool.GUEST_RELEASE, before)
            others = {rel: tree.read(rel) for rel in tool.RENDERED}
            self.assertEqual(tree.run("guest", "--artifact", directory), (0, ""))
            self.assertEqual(json.loads(tree.read(tool.GUEST_RELEASE)), wanted)
            self.assertEqual({rel: tree.read(rel) for rel in tool.RENDERED}, others)
            # Of a link git keeps the name that it points to, so CI would compare that and not what was written.
            path = tree.root / tool.GUEST_RELEASE
            path.rename(path.with_name("old.json"))
            path.symlink_to("old.json")
            code, said = tree.run("guest", "--artifact", directory)
            self.assertEqual((code, f"{tool.GUEST_RELEASE} is a link" in said), (1, True), said)


class TheReleaseThatRuns(unittest.TestCase):
    """vm-agent-release.yaml moves as one piece, and only when the image of the pinned release is built."""

    def test_it_is_the_image_and_everything_of_its_release(self):
        with Tree() as tree:
            tree.pin()
            release, why = tool.next_release(tree.root, IMAGE)
            self.assertEqual((why, release), (None, {
                "relay.version": "v0.29.0", "relay.commit": "e" * 40, "relay.artifact": "sha256:" + "d" * 64,
                "agent_image": "registry.chifor.me/relay/vm-agent@sha256:" + "a" * 64,
                "installer_image": "registry.chifor.me/relay/vm-agent-install@sha256:" + "b" * 64,
                "turn_driver": "f" * 64, "guest_image.name": IMAGE["template_name"], "guest_image.digest": IMAGE["image_digest"],
                "guest_image.release": "v0.29.0", "guest_image.artifact": "sha256:" + "d" * 64}))
            tree.take(IMAGE)
            self.assertEqual(tool.release_of(tree.root), release)
            self.assertEqual(tool.next_release(tree.root, IMAGE), (None, None), "main has it")
            # What the release says of a site goes with it, and the site file states it without a change.
            part = json.loads(tree.read(tool.GUEST_RELEASE))["part"]
            self.assertEqual(json.loads(tree.read(tool.RELEASE_PART)), part)
            site = tool.example(tree.root)["site"]["release"]
            self.assertEqual({key: site[key] for key in part if key != "template"}, {key: part[key] for key in part if key != "template"})
            policy = json.loads(tree.read(tool.HUB_RELEASE))["template"]["harness"]["modelPolicy"]
            self.assertEqual(site["template"], {**part["template"], "harness": {**part["template"]["harness"], "modelPolicy": policy}})

    def test_a_release_that_runs_before_the_last_value_of_a_person_starts_nothing(self):
        """The image is most often there before the owner's policy key. The unit is off then, and the Job has no image."""
        with Tree() as tree:
            tree.pin()
            tree.take(IMAGE)
            tree.render()
            code, said = tree.run("check")
            self.assertEqual(code, 0, said)
            self.assertIn("policy_owner_key", said)
            made_docs = {d["metadata"]["name"]: d for d in yaml.safe_load_all(tree.read(tool.GENERATED))}
            self.assertEqual(made_docs["relay-agent-runtime-values"]["data"]["installer_image"], tool.NO_IMAGE)
            self.assertIn("unset", input_of(tree.read(tool.GENERATED)))

    def test_the_two_files_of_the_release_are_one_piece(self):
        for change in (lambda part: part.update(hubRelease="0.28.0"), lambda part: part["turnDriver"].update(digest="0" * 64),
                       lambda part: part["agentImage"].update(ref="registry.chifor.me/relay/vm-agent@sha256:" + "0" * 64),
                       lambda part: part["runtime"]["manifest"].update(sourceCommit="0" * 40), lambda part: part.pop("template"),
                       lambda part: part["template"]["harness"].update(modelPolicy="mine"), lambda part: part.clear()):
            with Tree() as tree:
                tree.pin()
                tree.take(IMAGE)
                part = json.loads(tree.read(tool.RELEASE_PART))
                change(part)
                tree.write(tool.RELEASE_PART, json.dumps(part))
                self.assertIn(f"{tool.RELEASE_PART} is not of the release in {tool.RELEASE}", tree.run("check")[1])
            self.assertEqual(tool.next_release(tree.root, None), (None, None), "nothing is built")

    def test_a_new_pin_changes_nothing_that_runs(self):
        with Tree() as tree:
            tree.fill()
            before = {rel: tree.read(rel) for rel in tool.RENDERED}
            tree.pin("v0.30.0", "a1" * 20, "sha256:" + "2" * 64, "sha256:" + "3" * 64)
            self.assertEqual(tree.run("check")[0], 0)
            self.assertEqual({rel: tree.read(rel) for rel in tool.RENDERED}, before)
            # The image of the old release still stands, and says so. The next one brings the whole new release.
            release, why = tool.next_release(tree.root, {**IMAGE, "template_name": "relay-agent-vm-aaaaaaaaaaaa"})
            self.assertEqual(release, None)
            self.assertIn("another Relay release than the pinned one", why)
            release, _ = tool.next_release(tree.root, {**IMAGE, "relay_commit": "a1" * 20})
            self.assertEqual((release["relay.version"], release["agent_image"][-4:]), ("v0.30.0", "2222"))

    def test_what_runs_is_what_is_pinned_until_the_pin_goes_on(self):
        """Another digest in the file would run on with a green check, and the guards are made from the same file."""
        with Tree() as tree:
            tree.everything_on()
            self.assertEqual(tree.run("check")[0], 0)
            for old, new, name in (("install@sha256:b", "install@sha256:c", "installer_image"), ("turn_driver: f", "turn_driver: 0", None),
                                   ("relay/vm-agent@sha256:a", "relay/vm-agent@sha256:0", None)):
                before = tree.read(tool.RELEASE)
                tree.swap(tool.RELEASE, (old, new))
                if name:  # the others do not fit the part, which is refused before
                    tree.render()
                code, said = tree.run("check")
                self.assertEqual((code, (f"another {name} than {tool.GUEST_RELEASE}" if name else "is not of the release in") in said), (1, True), said)
                tree.write(tool.RELEASE, before)
            tree.render()
            # The agent's image together with its part: two files, and still not the pinned one.
            before = {rel: tree.read(rel) for rel in (tool.RELEASE, tool.RELEASE_PART)}
            for rel in before:
                tree.swap(rel, ("relay/vm-agent@sha256:a", "relay/vm-agent@sha256:0"))
            tree.render()
            said = tree.run("check")[1]
            self.assertIn("another agent_image than", said)
            self.assertIn(f"{tool.RELEASE_PART} is not the part that", said)
            for rel, text in before.items():
                tree.write(rel, text)
            tree.render()
            # A newer pin has nothing to compare with. Whether that image is signed is asked for in CI (`running`).
            tree.pin("v0.30.0", "a1" * 20, "sha256:" + "2" * 64, "sha256:" + "3" * 64)
            self.assertEqual(tree.run("check")[0], 0)
            tree.swap(tool.RELEASE, ("install@sha256:b", "install@sha256:c"))
            tree.render()
            self.assertEqual(tree.run("check")[0], 0)

    NEWER = {"guest_release": "v0.29.0", "guest_artifact": "sha256:" + "d" * 64, "agent_release": "v0.30.0", "agent_commit": "a1" * 20,
             "agent_artifact": "sha256:" + "8" * 64, "differs": "none"}

    def named(self, tree, **over):
        """The merge that says yes to an agent of v0.30.0 in the image of v0.29.0, but for what runs."""
        pair = {**self.NEWER, **over}
        tree.write(tool.guest_units.PAIR, tool.guest_units.pair_text(pair))
        image = tool.guest_units.reference("relay/vm-agent", "sha256:" + "2" * 64)
        tree.write(tool.GUEST_RELEASE, tool.pretty({
            "artifact": "sha256:" + "d" * 64, "turnDriver": "f" * 64, "relay/vm-agent": "sha256:" + "2" * 64,
            "relay/vm-agent-install": "sha256:" + "3" * 64, "part": made.part(pair["agent_release"], pair["agent_commit"], image, "f" * 64)}))

    def test_a_newer_agent_runs_from_the_older_image_that_stands_when_the_two_are_named(self):
        with Tree() as tree:
            tree.pin(agent=None, installer=None)
            tree.write(tool.GUEST_RELEASE, tool.pretty({**json.loads(tree.read(tool.GUEST_RELEASE)), "turnDriver": None}))
            self.assertEqual(tool.next_release(tree.root, IMAGE), (None, "relay v0.29.0 has no VM agent"))
            self.named(tree)
            # The image of the older release and no other: what it was built from is the pin.
            self.assertIn("another Relay release than the pinned one", tool.next_release(tree.root, {**IMAGE, "relay_commit": "a1" * 20})[1])
            tree.take(IMAGE)
            tree.render()
            code, said = tree.run("check")
            self.assertEqual(code, 0, said)
            runs = tool.release_of(tree.root)
            self.assertEqual([runs[name] for name in ("relay.version", "relay.commit", "relay.artifact", "guest_image.release", "guest_image.artifact")],
                             ["v0.30.0", "a1" * 20, "sha256:" + "8" * 64, "v0.29.0", "sha256:" + "d" * 64])
            self.assertEqual((runs["agent_image"][-4:], runs["installer_image"][-4:]), ("2222", "3333"), "both of the newer release")
            before = tree.read(tool.RELEASE)

            def refused(*words):
                tree.render()
                code, said = tree.run("check")
                self.assertEqual(code, 1, said)
                for word in words:
                    self.assertIn(word, said)

            # Nobody said yes to it, or to another one.
            tree.write(tool.guest_units.PAIR, tool.guest_units.pair_text())
            tree.pin("v0.31.0", "c3" * 20)
            refused("the VM image is of relay v0.29.0 and the VM agent of v0.30.0", "names no pair")
            for over in ({"guest_release": "v0.28.0"}, {"guest_artifact": "sha256:" + "5" * 64}, {"agent_artifact": "sha256:" + "7" * 64},
                         {"agent_commit": "0" * 40}):
                tree.write(tool.guest_units.PAIR, tool.guest_units.pair_text({**self.NEWER, **over}))
                refused("by another digest or commit")
            # The pin has gone on, and the pair still runs. It ends with the image of the next release.
            tree.write(tool.guest_units.PAIR, tool.guest_units.pair_text(self.NEWER))
            self.assertEqual((tree.run("render")[0], tree.run("check")[0], tree.read(tool.RELEASE)), (0, 0, before))
            tree.take({**IMAGE, "template_name": "relay-agent-vm-aaaaaaaaaaaa", "relay_commit": "c3" * 20})
            tree.render()
            self.assertEqual((tree.run("check")[0], tool.guest_units.pair(tree.root)), (0, None))

    def test_a_second_artifact_of_the_older_release_is_another_pin(self):
        """The yes was to one artifact. The pair runs on, nothing of the new pin is compared for it, and the image of the new pin ends it."""
        with Tree() as tree:
            tree.pin()
            self.named(tree)
            tree.take(IMAGE)
            tree.render()
            before = tree.read(tool.RELEASE)
            tree.pin()
            for rel in (tool.guest_units.INPUTS, tool.GUEST_RELEASE):
                tree.write(rel, tree.read(rel).replace("sha256:" + "d" * 64, "sha256:" + "5" * 64))
            code, said = tree.run("check")
            self.assertEqual((code, tree.read(tool.RELEASE)), (0, before), said)
            tree.take({**IMAGE, "template_name": "relay-agent-vm-bbbbbbbbbbbb"})
            tree.render()
            code, said = tree.run("check")
            self.assertEqual((code, tool.guest_units.pair(tree.root)), (0, None), said)
            self.assertEqual(tool.release_of(tree.root)["guest_image.artifact"], "sha256:" + "5" * 64)

    def test_everything_but_the_image_of_a_pair_is_of_one_release(self):
        """The agent, its installer and the part of the newer release; and a hub that is not older than they are."""
        with Tree() as tree:
            tree.pin()
            self.named(tree)
            tree.take(IMAGE)
            tree.render()
            before = tree.read(tool.RELEASE)
            for old, new, said in ((f"install@sha256:{'3' * 64}", f"install@sha256:{'b' * 64}", "another installer_image than"),
                                   (f"vm-agent@sha256:{'2' * 64}", f"vm-agent@sha256:{'a' * 64}", "is not of the release in"),
                                   ("  version: v0.30.0", "  version: v0.29.0", "is not of the release in"),
                                   (f"  digest: {IMAGE['image_digest']}", "  digest: " + "0" * 64, None)):
                tree.swap(tool.RELEASE, (old, new))
                tree.run("render")
                code, answer = tree.run("check")
                if said:  # the digest of the image is the cluster's word, and nothing here has another copy of it
                    self.assertEqual((code, said in answer), (1, True), answer)
                tree.write(tool.RELEASE, before)
            tree.write(tool.guest_units.PAIR, tool.guest_units.pair_text())
            tree.everything_on()  # with the images of v0.29.0 and a hub of it
            self.assertEqual(tree.run("check")[0], 0)
            self.named(tree)
            tree.take(IMAGE)
            tree.sub(tool.site_values.INPUTS, r"(?m)^  attempt: 1$", "  attempt: 2")
            tree.render()
            self.assertIn("is older than the VM agent's release", tree.run("check")[1])

    def test_the_two_guests_of_a_pair_are_compared(self):
        """By code, from both artifacts. The driver and the harness decide. Another file that differs, as the connector does at every
        release, is named in the pair, and a pair that names it wrongly is refused."""
        units = tool.guest_units
        with Tree() as tree, tempfile.TemporaryDirectory() as directory:
            where = pathlib.Path(directory)
            made.write(where / "older", made.make())
            older = units.Artifact(where / "older")
            text = tree.read(units.INPUTS)
            tree.write(units.INPUTS, re.sub(r"(?s)# BEGIN GENERATED.*# END GENERATED\n", lambda _: units.block(older.release()),
                                            text.replace("relay_artifact: null", f"relay_artifact: {older.digest}")))
            needs = json.loads(json.dumps(made.NEEDS))
            next(need for need in needs if "screensOf" in need)["screensOf"]["pi"] = "1.2.0"
            driver, connector, found = units.TURN_DRIVER, units.CONNECTOR, dict(zip(units.AGENT_IMAGES, ("sha256:" + "2" * 64, "sha256:" + "3" * 64)))
            for name, over, said in (("same", {}, None), ("driver", {"files": {driver: b"another\n"}}, "the turn driver in the guest artifact of relay v1.2.3"),
                                     ("harness", {"needs": needs}, "has the harness"),
                                     ("connector", {"files": {connector: b"1.3.0\n"}}, None),
                                     ("not named", {"files": {connector: b"1.3.0\n"}}, f"differ: none. In the two artifacts it is: {connector}")):
                with self.subTest(name):
                    digest = made.write(where / name, made.make(version="v1.3.0", commit="b2" * 20, **over))
                    pair = {"guest_release": "v1.2.3", "guest_artifact": older.digest, "agent_release": "v1.3.0", "agent_commit": "b2" * 20,
                            "agent_artifact": digest, "differs": connector if name == "connector" else "none"}
                    tree.write(units.PAIR, units.pair_text(pair))
                    image, sha = units.reference("relay/vm-agent", found["relay/vm-agent"]), units.turn_driver(units.Artifact(where / name))
                    (where / name / units.IMAGES).write_text(json.dumps(found), encoding="utf-8")
                    (where / name / units.PART).write_text(json.dumps(made.part("v1.3.0", "b2" * 20, image, sha)), encoding="utf-8")
                    code, answer = tree.run("guest", "--artifact", str(where / "older"), "--agent", str(where / name))
                    self.assertEqual((code, (said or "") in answer), (1 if said else 0, True), answer)
                    if not said:
                        self.assertEqual(tool.pinned_release(tree.root)["relay.version"], "v1.3.0")
            self.assertIn("exactly while it names one", tree.run("guest", "--artifact", str(where / "older"))[1], "a pair is not left out in silence")
            self.assertIn("vm-agent-pair.yaml pins", tree.run("guest", "--artifact", str(where / "older"), "--agent", str(where / "same"))[1])
            tree.write(units.PAIR, units.pair_text())
            self.assertIn("exactly while it names one", tree.run("guest", "--artifact", str(where / "older"), "--agent", str(where / "same"))[1])
            self.assertIn("relay-connector", units.PAIR_HEADER, "the words of the file that a person merges name it")

    def test_a_release_without_a_vm_agent_is_no_release_to_run(self):
        with Tree() as tree:
            tree.pin(agent=None, installer=None)
            self.assertEqual(tool.next_release(tree.root, IMAGE), (None, "relay v0.29.0 has no VM agent"))
            # Of a release that has one the same file is what was merged without CI's patch. With a pair that is the release of the agent.
            tree.write(tool.guest_units.PAIR, tool.guest_units.pair_text({**self.NEWER, "agent_release": "v0.31.3"}))
            for version in ("v0.29.0", "v0.31.3"):
                tree.pin(version=version, agent=None, installer=None)
                for command in ("check", "render"):
                    code, said = tree.run(command)
                    self.assertEqual((code, "has no value of relay v0.31.3, and that release has a VM agent" in said), (1, True), said)

    def test_a_built_image_that_is_not_of_its_form_is_a_fault(self):
        with Tree() as tree:
            tree.pin()
            for over in ({"template_name": "a b"}, {"image_digest": "sha256:" + "c" * 64}, {"image_digest": "C" * 64}):
                with self.subTest(over=over), self.assertRaises(tool.Problem):
                    tool.next_release(tree.root, {**IMAGE, **over})


class Switches(unittest.TestCase):
    """The order of the runbook, forward and back. Each state is a pull request somebody could open."""

    def problems(self, tree):
        rows = tool.rendered(tree.root)[1]
        return tool.problems_of_the_switches(tree.root, rows)

    def refused(self, tree, *words):
        said = "\n".join(self.problems(tree))
        for word in words:
            self.assertIn(word, said)

    def test_the_whole_way_forward_and_back(self):
        with Tree() as tree:
            tree.state()
            tree.fill()
            tree.include(*HUB)                                                   # 1. the hub
            self.assertEqual(self.problems(tree), [])
            tree.suspend(tool.APPLIER_UNIT, False)
            tree.network(True)
            tree.suspend(tool.UNIT, False)                                       # 2. the agent
            self.assertEqual(self.problems(tree), [])
            tree.suspend(pairing.SWITCH, False)                                  # 3. the pairing, and the approval
            self.assertEqual(self.problems(tree), [])
            tree.approve()
            self.assertEqual(self.problems(tree), [])
            tree.sign()                                                          # 4. the owner's policy
            tree.render()
            tree.include(*HUB, "relay-fleet-policy")
            self.assertEqual(self.problems(tree), [])
            tree.run_two(True)                                                   # run 2, from its start to its end
            self.assertEqual(self.problems(tree), [])
            self.assertIs(tool.switches(tree.root)["recovery"], True)
            tree.run_two(False)
            self.assertEqual(self.problems(tree), [])

            tree.include(*HUB)                                                   # and back
            self.refused(tree, "policy.json is signed, switch `agent` is on and switch `policy` is off", "The two are one change")
            tree.write(f"{tool.POLICY}/policy.json", unset.NO_POLICY)
            tree.render()
            self.assertEqual(self.problems(tree), [])
            tree.approve(None)
            tree.suspend(pairing.SWITCH, True)
            tree.suspend(tool.UNIT, True)
            self.assertEqual(self.problems(tree), [])
            tree.include()
            self.assertEqual(self.problems(tree), [])

    def test_the_hub_waits_for_its_release_and_every_value(self):
        with Tree() as tree:
            tree.include(*HUB)
            self.refused(tree, "these values are unset", "release_part")
            tree.fill()
            for name in HUB:
                tree.include(name)
                self.refused(tree, "go on and off together")
            tree.include(*HUB)
            tree.pin("v0.29.1")
            tree.take({**IMAGE, "template_name": "relay-agent-vm-111111111111"})
            self.refused(tree, "older than the VM agent's release", "the hub goes first")

    def test_no_image_only_way_back(self):
        """A hub image older than the VM agent's release is refused while VM sites are on, and so is one that names no release."""
        with Tree() as tree:
            tree.fill()
            tree.include(*HUB)
            tree.swap(pairing.HUB, ("chifor.me/release: relay-0.29.0-", "chifor.me/release: relay-0.28.9-"))
            self.refused(tree, "it does not start on a newer one's database")
            tree.swap(pairing.HUB, ("chifor.me/release: relay-0.28.9-", "chifor.me/release: main-0.28.9-"))
            self.refused(tree, "the hub goes first, and back last")

    def test_the_agent_waits_for_the_hub_and_for_the_login(self):
        with Tree() as tree:
            tree.fill()
            tree.suspend(tool.UNIT, False)
            tree.network(False)
            self.refused(tree, "the hub's VM sites are off", "relay-agent-iac.yaml is suspended", "does not apply the network of")

    def test_the_agent_waits_for_rules_that_refuse(self):
        with Tree() as tree:
            tree.everything_on()
            self.assertEqual(self.problems(tree), [])
            rules = tree.read(tool.guards.AGENT_GUARDS)
            tree.write(tool.guards.AGENT_GUARDS, rules.replace("validationActions: [Deny]", "validationActions: [Warn, Audit]", 1))
            self.refused(tree, "switch `agent` is on", "refuse nothing: relay-agent-guard-agent. Each is there once, with one binding and `Deny`")
            unset.agents_rules(tree.root, "Warn, Audit")
            every = "refuse nothing: relay-agent-guard-agent, relay-agent-guard-hub, relay-agent-guard-installer."
            self.refused(tree, every)
            # One that is not there warns nobody either, and a second one of a name says something else than the first.
            bindings = [part for part in rules.split("---\n") if "\nkind: ValidatingAdmissionPolicyBinding\n" in part]
            self.assertEqual(len(bindings), 3)
            for text, name in ((rules.replace(bindings[1], ""), "installer"), (f"{rules}---\n{bindings[2]}", "hub"),
                               (rules.replace(bindings[0], bindings[0] + "  matchResources: { namespaceSelector: { matchLabels: { a: b } } }\n"), "agent"),
                               (f"{rules}---\n{bindings[2].replace('[Deny]', '[Warn, Audit]')}", "hub")):
                tree.write(tool.guards.AGENT_GUARDS, text)
                self.refused(tree, f"refuse nothing: relay-agent-guard-{name}. Each")
            # A binding whose rule is gone does nothing, and says nothing of it.
            alone = [part for part in rules.split("---\n") if "\nkind: ValidatingAdmissionPolicy\n" in part]
            self.assertEqual(len(alone), 3)
            for part in alone:
                name = yaml.safe_load(part)["metadata"]["name"]
                for text in (rules.replace(part, ""), f"{rules}---\n{part}"):
                    tree.write(tool.guards.AGENT_GUARDS, text)
                    self.refused(tree, f"refuse nothing: {name}. Each")
            tree.write(tool.guards.AGENT_GUARDS, "---\n".join(part for part in rules.split("---\n") if part not in bindings))
            self.refused(tree, every)
            tree.suspend(tool.UNIT, True)
            self.assertNotIn("refuse nothing", "\n".join(self.problems(tree)), "nothing is there that they would hold")

    def test_the_agent_waits_for_the_unit_that_brings_the_rules(self):
        """Right files that nobody applies hold nothing."""
        with Tree() as tree:
            tree.everything_on()
            tree.suspend(tool.GUARDS_UNIT, True)
            self.assertEqual(tool.rules_that_refuse_nothing(tree.root), [], "each of the three says `Deny`")
            (said,) = self.problems(tree)
            self.assertIn(f"switch `agent` is on, and {tool.GUARDS_UNIT} is suspended", said)

    def test_the_pairing_waits_for_the_agent(self):
        with Tree() as tree:
            tree.suspend(pairing.SWITCH, False)
            self.refused(tree, "the agent's unit is off")

    def test_no_site_is_paired_without_the_statement(self):
        """It keeps what it was paired with, so the statement would need a second pairing."""
        with Tree() as tree:
            tree.everything_on()
            self.assertEqual(self.problems(tree), [])
            tree.state(False)
            self.refused(tree, "switch `pairing` is on", "does not say `no_token_limit`")

    def test_no_site_is_paired_while_a_limit_is_not_said(self):
        """The approval comes with the policy, and the policy is made of these."""
        with Tree() as tree:
            tree.everything_on()
            tree.limits(owner=None, max_uses=None)
            self.refused(tree, "switch `pairing` is on", "does not say agent_policy.owner, agent_policy.max_uses")

    def test_the_statement_waits_for_a_hub_and_an_installer_that_know_it(self):
        with Tree() as tree:
            tree.fill()
            tree.state()
            tree.include(*HUB)
            self.assertEqual(self.problems(tree), [])
            tree.state(since=None)
            self.refused(tree, "knows no release with that statement", "refuses the whole site file")
            tree.state(statement=tool.STATEMENT + ".")
            self.refused(tree, "knows no release with that statement")
            tree.state(since="v0.29.1")  # the hub may be newer: the installer is of v0.29.0
            tree.swap(pairing.HUB, ("chifor.me/release: relay-0.29.0-", "chifor.me/release: relay-0.29.1-"))
            self.refused(tree, "knows that statement since v0.29.1")
            tree.state(False, None)
            self.assertEqual(self.problems(tree), [], "nothing is stated")

    def test_the_policy_waits_for_the_approval(self):
        with Tree() as tree:
            tree.fill()
            tree.include(*HUB, "relay-fleet-policy")
            self.refused(tree, "policy.json is the placeholder", "the site is not approved")

    def test_run_2_waits_for_an_agent_that_makes_vms(self):
        with Tree() as tree:
            tree.fill()
            tree.run_two(True)
            self.refused(tree, "switch `recovery` is on", "switch `agent` or switch `policy` is off")

    def test_the_cluster_sites_runtime_manifest_opens_nothing(self):
        """Relay makes the owner's policy from the manifest. It refuses the cluster site's, and after the approval it is too late."""
        with Tree() as tree:
            tree.fill()
            cluster = json.loads(tree.read(tool.HUB_RELEASE))["runtime"]["manifest"]
            tree.manifest(**{key: value for key, value in cluster.items() if key != "sourceCommit"})
            self.assertEqual(self.problems(tree), [], "nothing is on")
            tree.include(*HUB)
            self.refused(tree, f"the worker runtime manifest of {tool.RELEASE_PART} states no managed Pi and is of release", "end before switch 4")
            tree.manifest(managed=1, version="0.28.0")
            self.refused(tree, "is of release 0.28.0, and the VM agent of v0.29.0")
            tree.manifest()
            self.assertEqual(self.problems(tree), [])

    def test_the_owners_exception_has_one_file(self):
        """An inline patch in the hub's overlay would do the same as the component, and that file is not the owner's alone."""
        name = tool.EXCEPTION
        for rel, text in ((pairing.HUB_OVERLAY, f"patches:\n- patch: |-\n    - op: add\n      value: {{ name: {name}, value: 'true' }}\n"),
                          ("kubernetes/components/relay-cluster-release/extra.env", f"{name}=true\n"),
                          (pairing.HUB, f"        - {{ name: {name}, value: 'false' }}  # off\n")):
            with self.subTest(rel=rel), Tree() as tree:
                (tree.root / rel).parent.mkdir(parents=True, exist_ok=True)
                before = tree.read(rel) if (tree.root / rel).exists() else ""
                tree.write(rel, before + f"# {name} in a comment\n")
                self.assertEqual(tool.exceptions(tree.root), [])
                tree.write(rel, before + text)
                self.assertEqual(tool.exceptions(tree.root), [rel])
        self.assertEqual(tool.exceptions(ROOT), [])
        with Tree() as tree:
            tree.write("kubernetes/x.yaml", f"env: {name}\n")
            self.assertIn(f"kubernetes/x.yaml names {name}", tree.run("check")[1])

    def test_an_approved_site_keeps_the_hub_side_on(self):
        with Tree() as tree:
            tree.fill()
            tree.approve()
            self.refused(tree, "its installation is revoked at the hub")

    def test_two_sites_are_one_too_many(self):
        with Tree() as tree:
            tree.fill()
            tree.include(*HUB)
            rows = [{**approval(name), "publicKey": letter * 43} for name, letter in (("ailab-vm-1", "k"), ("ailab-vm-2", "n"))]
            tree.write(tool.APPROVED, tool.pretty({row["name"]: {"publicKey": row["publicKey"], "attempt": 1, "values": None, "pod": tool.agent_pod()}
                                                   for row in rows}))
            original, pairing.approvals_of = pairing.approvals_of, lambda _: rows
            try:
                self.refused(tree, "approves 2 sites")
            finally:
                pairing.approvals_of = original


class AnApproval(unittest.TestCase):
    """The hub keeps what a site was approved with. Another value needs another pairing, and `check` says so before the merge."""

    def paired(self, tree):
        tree.everything_on()
        code, said = tree.run("check")
        self.assertEqual((code, "to be paired anew" in said), (0, False), said)

    def test_every_value_that_an_approval_holds_is_compared(self):
        """The members are those that Relay's installer compares before it goes on (`binding_mismatch`)."""
        whole = tool.example(ROOT)
        values = tool.approved_values(whole)
        self.assertEqual(set(values), {"clusterUid", "enrolment", "runtimeDigest", "guestImage", "egressDigest", "sizeProfiles", "workspace", "slots",
                                       "localModel"})  # the last one is not compared by Relay: the site would keep the old one
        with Tree() as tree:
            self.paired(tree)
            row, = json.loads(tree.read(tool.APPROVED)).values()
            self.assertEqual((set(row["values"]), row["attempt"], row["publicKey"]), (set(values), 1, "k" * 43))
            for name in values:
                for changed in ({**row["values"], name: "other"}, {key: value for key, value in row["values"].items() if key != name}):
                    tree.write(tool.APPROVED, tool.pretty({"ailab-vm-1": {**row, "values": changed}}))
                    self.assertIn(f"approved with another {name} (", "\n".join(tool.problems_of_the_approval(tree.root)))
            tree.write(tool.APPROVED, tool.pretty({"ailab-vm-1": {**row, "pod": {}}}))
            self.assertIn(f"approved with another {', '.join(row['pod'])} of", "\n".join(tool.problems_of_the_pod(tree.root)))

    def test_a_new_runtime_or_image_is_refused_without_a_new_pairing(self):
        with Tree() as tree:
            self.paired(tree)
            tree.manifest(digest="8" * 64)
            tree.render()
            code, said = tree.run("check")
            self.assertEqual(code, 1)
            self.assertIn("was approved with another runtimeDigest", said)
            self.assertIn("Raise agent_site.attempt", said)
            tree.swap(tool.site_values.INPUTS, ("  attempt: 1\n", "  attempt: 2\n"))
            tree.render()
            code, said = tree.run("check")
            self.assertEqual((code, "to be paired anew: ailab-vm-1" in said), (0, True), said)
            given = input_of(tree.read(tool.GENERATED))
            self.assertEqual((given["references"]["installationKeySecret"], given["install"]["attempt"]), (tool.key_secret(given), 2))
            # The new approval brings the new record, with the policy for the new key, and the number never goes back.
            tree.approve(key="n")
            tree.sign(epoch=5)
            tree.render()
            code, said = tree.run("check")
            self.assertEqual((code, "to be paired anew" in said), (0, False), said)
            tree.swap(tool.site_values.INPUTS, ("  attempt: 2\n", "  attempt: 1\n"))
            tree.render()
            self.assertIn("the number only goes up", tree.run("check")[1])

    def test_another_form_of_the_agents_pod_waits_until_no_site_is_approved(self):
        """The guards admit one form, so the pod that runs could not come back, and its VM would stay. A higher number is no way around it."""
        agent, way = tool.guards.AGENT, "First the old VM goes and the approval is taken out"
        for part, value in (("container", "vm-agent"), ("args", [*agent["args"], "--x"]), ("mounts", agent["mounts"][1:]),
                            ("volumes", ["config secret x", *agent["volumes"][1:]]),
                            ("mounts", [*agent["mounts"], "x /x"])):  # one more would pass today, and the release after it takes it away
            with self.subTest(part=part, value=value), Tree() as tree:
                self.paired(tree)
                with mock.patch.dict(agent, {part: value}):
                    self.assertIn(f"with another {part} of the VM agent's pod", "\n".join(tool.check(tree.root)[0]))
                    tree.swap(tool.site_values.INPUTS, ("  attempt: 1\n", "  attempt: 2\n"))
                    tool.render(tree.root)
                    self.assertIn(way, "\n".join(tool.check(tree.root)[0]))
                    # Without an approval the release may come, and the next approval records the form of then.
                    tree.write(pairing.APPROVALS, json.dumps({"version": 1, "approvals": []}))
                    tool.render(tree.root)
                    self.assertNotIn(way, "\n".join(tool.check(tree.root)[0]))
                    tree.approve(key="n")
                    tool.render(tree.root)
                    self.assertEqual(json.loads(tree.read(tool.APPROVED))["ailab-vm-1"]["pod"][part], value)
                    self.assertNotIn(way, "\n".join(tool.check(tree.root)[0]))

    def test_a_hub_that_is_down_gets_a_release_with_another_pod_by_off(self):
        """The way above needs the hub, and this release is what repairs it. So `off` comes first, and a revert of it is refused."""
        agent = tool.guards.AGENT
        with Tree() as tree:
            tree.everything_on()
            tree.write(pairing.APPROVER, ENCRYPTED)
            tree.swap(pairing.KUSTOMIZATION, ("\nresources: []\n", "\nresources:\n- approver.yaml\n- approver.sops.yaml\n"))
            before = {rel: tree.read(rel) for rel in (pairing.HUB_OVERLAY, pairing.APPROVALS, tool.APPROVED, tool.UNIT, pairing.SWITCH,
                                                      tool.AGENT_OVERLAY, *tool.LOOKING.values())}
            with mock.patch.dict(agent, {"args": [*agent["args"], "--x"]}):
                refused, = tool.check(tree.root)[0]
                self.assertIn("with another args of the VM agent's pod", refused)
                self.assertIn("If the hub is down and this release repairs it, `scripts/relay_agent_runtime.py off` comes first, and it is not reverted", refused)
                tool.off(tree.root)
                self.assertEqual(tool.check(tree.root)[0], [], "the release may come")
                after = {rel: tree.read(rel) for rel in before}
                for rel, text in before.items():
                    tree.write(rel, text)
                self.assertEqual(tool.check(tree.root)[0], [refused], "the revert of `off` brings the old form back")
                # On again without it: the signed policy goes, its request stays because the next epoch counts on from it, and one command.
                for rel, text in after.items():
                    tree.write(rel, text)
                with self.assertRaisesRegex(tool.Problem, "nothing was written: .*policy.json is signed"):
                    tool.on(tree.root)
                tree.write(f"{tool.POLICY}/policy.json", tool.pretty({tool.PLACEHOLDER: "not yet"}))
                tool.on(tree.root)
                self.assertEqual((tool.check(tree.root)[0], tool.approvals(tree.root)), ([], []))

    def test_a_new_entry_is_of_the_site_of_now(self):
        """It comes from a ConfigMap, made from the input that the installer had. What is recorded is what the estate has now."""
        with Tree() as tree:
            tree.fill()
            tree.include(*HUB)
            entry = {**tool.entry_of(tool.documents(tree.root)[2]), "publicKey": "k" * 43, "approvedBy": approval("x")["approvedBy"]}
            self.assertEqual(set(entry), set(approval("x")), "every member of an entry is one of the site, the key or the approver")
            for key, value in (("name", "ailab-vm-2"), ("clusterUid", "0f0e0d0c-0b0a-4908-8706-050403020100"), ("slots", 2), ("sizeProfile", "default")):
                with self.subTest(key=key):
                    self.assertNotEqual(entry[key], value)
                    tree.write(pairing.APPROVALS, json.dumps({"version": 1, "approvals": [{**entry, key: value}]}))
                    self.assertIn(f"has another {key} than the site of now", tree.run("check")[1])
                    self.assertIn(f"has another {key} than the site of now", "".join(pairing.record(tree.root)[0]))
                    self.assertEqual(json.loads(tree.read(tool.APPROVED)), {})
            tree.write(pairing.APPROVALS, json.dumps({"version": 1, "approvals": [entry]}))
            self.assertEqual(pairing.record(tree.root), ([], []))
            # An old record stays what it is: the site can change afterwards, and `check` then asks for another pairing.
            tree.write(pairing.APPROVALS, json.dumps({"version": 1, "approvals": [{**entry, "slots": 2}]}))
            self.assertEqual(tree.run("check")[0], 0)

    def test_the_proposal_of_a_new_image_raises_the_number_by_itself(self):
        with Tree() as tree:
            tree.fill()
            self.assertFalse(tool.pair_anew(tree.root), "no site is approved")
        with Tree() as tree:
            self.paired(tree)
            self.assertFalse(tool.pair_anew(tree.root), "nothing changed")
            tree.take({**IMAGE, "template_name": "relay-agent-vm-aaaaaaaaaaaa", "image_digest": "2" * 64})
            self.assertTrue(tool.pair_anew(tree.root))
            tree.render()
            self.assertEqual(tree.run("check")[0], 0)
            self.assertIn("\n  attempt: 2\n", tree.read(tool.site_values.INPUTS))

    def test_the_key_is_another_one_exactly_when_the_approval_is(self):
        """The hub approves a key once and for these values. A name that came back would ask for a used one."""
        whole, names = tool.example(ROOT), set()
        first = whole["references"]["installationKeySecret"]
        self.assertEqual(first, tool.key_secret(whole))
        site, release = whole["site"], whole["site"]["release"]
        attempt = whole["install"]["attempt"] + 1  # the tree's own number goes up with each pairing
        for part, key, value in ((whole["install"], "attempt", attempt), (whole["install"], "slots", 2), (whole["identity"], "clusterUid", "other"),
                                 (site, "enrolment", "other"), (site, "workspace", {"sizeGiB": 1}), (site["egress"], "digest", "0" * 64),
                                 (release, "runtimeDigest", "0" * 64), (release, "guestImage", {}), (release, "sizeProfiles", [])):
            before, part[key] = part[key], value
            names.add(tool.key_secret(whole))
            part[key] = before
        self.assertEqual((len(names | {first}), tool.key_secret(whole)), (10, first))
        # What the approval does not hold leaves the key, and with it the pairing.
        whole["proxmox"], whole["install"]["trust"], release["agentImage"] = None, None, None
        self.assertEqual(tool.key_secret(whole), first)

    def test_every_place_that_names_the_key_follows(self):
        """The input, the installer's right, the guards and what measures them: one that stays behind stops the next pairing."""
        prefix, name = tool.KEY_SECRET.format(""), re.compile(tool.KEY_SECRET.format("[0-9a-f]{12}"))
        found = {}
        for base in ("scripts", "kubernetes", "docs/runbooks", ".gitea"):
            for path in (ROOT / base).rglob("*"):
                if path.suffix in (".py", ".sh", ".yaml", ".yml", ".json", ".md") and path.name != pathlib.Path(__file__).name:
                    for after in re.findall(re.escape(prefix) + r"([^\s'\"`,]*)", path.read_text(encoding="utf-8")):
                        found.setdefault(path.relative_to(ROOT).as_posix(), []).append(after)
        guards = "kubernetes/apps/relay-agent-guards/vm-agent.yaml"
        self.assertEqual(found.pop(guards), [tool.guards.ended("relay-vm-agent-installation-key").removeprefix(prefix), "[0-9a-f]{12}$"],
                         "who mounts it, as the program writes it, and the guard on the Secret")
        self.assertEqual(found.pop("scripts/relay_agent_runtime.py"), ["{}"], "the one place that makes it")
        self.assertEqual(found.pop("scripts/relay_agent_chart_contract.py"), [")(?:unset|[0-9a-f]{12})(?![0-9a-z-])"])
        self.assertEqual(found.pop(f"{tool.RUNTIME}/installer.yaml"), ["unset"], "kustomization.yaml writes the name over it")
        rows = json.loads((ROOT / tool.APPROVED).read_text(encoding="utf-8"))
        self.assertEqual(found.pop(tool.APPROVED, []), [tool.guards.ended("relay-vm-agent-installation-key").removeprefix(prefix)] * len(rows),
                         "the record of each approved site, as the guards have the agent's pod. `check` compares the two")
        measured = found.pop("scripts/relay_agent_guards_measure.py")
        self.assertEqual([bool(name.fullmatch(prefix + after)) for after in measured], [True, True, False], "two that pass and one that must not")
        with Tree() as tree:
            now = tool.rendered(ROOT)[0][tool.GENERATED]
            tree.fill()
            for text in (now, tree.read(tool.GENERATED)):
                made_docs = {d["metadata"]["name"]: d for d in yaml.safe_load_all(text)}
                given = input_of(text)
                key = prefix + "unset" if "unset" in given else given["references"]["installationKeySecret"]
                self.assertEqual(made_docs["relay-agent-runtime-values"]["data"]["installation_key"], key)
                self.assertEqual(set(re.findall(re.escape(prefix) + r"[a-z0-9-]+", text)), {key})
            self.assertRegex(key, name)
        found.pop(tool.GENERATED)
        self.assertEqual(found, {}, "a new place: make it follow, and name it here")

    def test_the_record_comes_with_the_approval_and_goes_with_it(self):
        with Tree() as tree:
            self.paired(tree)
            before = tree.read(tool.APPROVED)
            tree.manifest(digest="8" * 64)
            tree.render()
            self.assertEqual(tree.read(tool.APPROVED), before, "it says what was approved, not what is wanted")
            tree.write(pairing.APPROVALS, json.dumps({"version": 1, "approvals": []}))
            tree.render()
            self.assertEqual(json.loads(tree.read(tool.APPROVED)), {})
            tree.write(tool.APPROVED, '{"ailab-vm-1": {}}')
            self.assertIn("is not of its form", tree.run("check")[1])


class ThePolicyIsForTheSite(unittest.TestCase):
    """One merge may approve a site and bring its policy, because a pair that does not fit is refused."""

    def test_the_installation_follows_from_the_key_as_in_relay(self):
        told = json.loads((ROOT / tool.CHART).read_text(encoding="utf-8"))["installation"]
        self.assertEqual(tool.installation_of(told["public_key"]), told["id"], "what Relay's own code said for that key")
        self.assertNotEqual(tool.installation_of("n" * 43), told["id"])

    def test_the_tenant_is_the_hubs(self):
        with Tree() as tree:
            self.assertEqual(tool.tenant(tree.root), tool.TENANT)
            tree.swap(pairing.HUB, ("        - name: OIDC_ISSUER\n", "        - name: RELAY_TENANT_ID\n          value: another\n        - name: OIDC_ISSUER\n"))
            self.assertEqual(tool.tenant(tree.root), "another")

    def test_a_policy_of_another_site_is_refused(self):
        with Tree() as tree:
            tree.everything_on()
            self.assertEqual(tree.run("check")[0], 0)
            (fine,) = json.loads(tree.read(f"{tool.POLICY}/policy.json"))["policy"]["installations"]
            other = tool.installation_of("n" * 43)
            for named in ([], None, ["x"], [{**fine, "installationId": other}], [{**fine, "tenantId": other}], [fine, fine],
                          [fine, {**fine, "installationId": other}]):
                with self.subTest(named=named):
                    tree.sign(installations=named)
                    tree.render()
                    code, said = tree.run("check")
                    # What is no such policy at all is said beside it.
                    said = "".join(line + "\n" for line in said.splitlines() if f"{tool.POLICY}/policy.json: " not in line)
                    self.assertEqual((code, said.count("\n")), (1, 1), said)
                    self.assertIn(f"{tool.REQUEST} is not for the site that", said)
                    self.assertIn(fine["installationId"], said)

    def test_the_approval_of_another_key_needs_the_request_of_that_key(self):
        """And the policy of the site before goes on until the new one is signed: the hub has no other."""
        with Tree() as tree:
            tree.everything_on()
            signed = tree.read(f"{tool.POLICY}/policy.json")
            tree.swap(tool.site_values.INPUTS, ("  attempt: 1\n", "  attempt: 2\n"))
            tree.render()
            # The policy for the new key can only be made once the key is there: `propose_into` of relay_agent_pairing.py writes it next.
            (late,) = tree.approve(key="n")
            self.assertIn(f"{tool.REQUEST} is not for the site that", late)
            self.assertIn(tool.installation_of("n" * 43), late)
            self.assertEqual(tree.run("check"), (1, f"relay_agent_runtime: {late}\n"))
            tree.sign(epoch=5)
            self.assertEqual(pairing.record(tree.root)[1], [])
            merged = tree.read(f"{tool.POLICY}/policy.json")
            tree.write(f"{tool.POLICY}/policy.json", signed)
            tree.render()
            code, said = tree.run("check")
            self.assertEqual((code, "waits for its signature: the policy of epoch 5" in said), (0, True), said)
            tree.write(f"{tool.POLICY}/policy.json", merged)
            tree.render()
            code, said = tree.run("check")
            self.assertEqual((code, "waits for its signature" in said), (0, False), said)

    def test_only_a_site_that_is_paired_anew_is_proposed_before_its_policy(self):
        """A key that nobody asked for, and a merged policy that is not the one of the approval before, stay a refusal."""
        none = json.dumps({"version": 1, "approvals": []})
        with Tree() as tree:
            tree.everything_on()
            approved, record = tree.read(pairing.APPROVALS), tree.read(tool.APPROVED)
            (fine,), other = json.loads(tree.read(tool.REQUEST))["installations"], tool.installation_of("o" * 43)
            for why, attempt, named, main, proposed in (
                    ("the number is higher", 2, [fine], approved, True), ("the number is the approved one", 1, [fine], approved, False),
                    ("no list", 2, None, approved, False), ("a list of something else", 2, ["x"], approved, False), ("two", 2, [fine, fine], approved, False),
                    ("another tenant", 2, [{**fine, "tenantId": other}], approved, False),
                    ("another site's policy", 2, [{**fine, "installationId": other}], approved, False),
                    # After `off` or a way back main approves nothing, and the last policy is still there for its epoch.
                    ("a first key", 1, [fine], none, True), ("a first key, no list", 1, None, none, False),
                    ("a first key, another tenant", 1, [{**fine, "tenantId": other}], none, False)):
                with self.subTest(why=why):
                    tree.sub(tool.site_values.INPUTS, r"(?m)^  attempt: \d+$", f"  attempt: {attempt}")
                    tree.sign(installations=named)
                    tree.write(tool.APPROVED, record)
                    tree.write(pairing.APPROVALS, main)
                    tree.render()
                    tree.write(pairing.APPROVALS, approved.replace("k" * 43, "n" * 43))
                    left, late = pairing.record(tree.root)
                    left = [line for line in left if f"{tool.POLICY}/policy.json: " not in line]  # what is no such policy at all is said beside it
                    self.assertEqual((len(left), len(late)), (0, 1) if proposed else (1, 0), left)
                    self.assertIn(f"{tool.REQUEST} is not for the site that", *left, *late)

    def test_what_is_signed_is_what_was_merged(self):
        with Tree() as tree:
            tree.everything_on()
            request, signed = tree.read(tool.REQUEST), tree.read(f"{tool.POLICY}/policy.json")
            other, wrong = {"runExpiresAt": json.loads(request)["runExpiresAt"] + 1}, "is not the policy that was merged"
            # An older one with another content is good here: main's own file is one, until the new signature is merged. That it is main's file
            # and nothing else is asked where main can be read: scripts/tests/test_relay_agent_policy_request.py, AgainstMain.
            for epoch, over, why in ((4, {}, None), (4, other, wrong), (3, {}, None), (3, other, None), (5, {}, wrong),
                                     (3, {"note": "x"}, "policy.json: the policy has note, which no policy of this estate has")):
                with self.subTest(epoch=epoch, over=over):
                    tree.sign(epoch=epoch, **over)
                    tree.write(tool.REQUEST, request)
                    tree.render()
                    code, said = tree.run("check")
                    self.assertEqual(code, 1 if why else 0, said)
                    self.assertIn(why or "OK", said)
            tree.write(f"{tool.POLICY}/policy.json", signed)
            tree.render()
            # The order of the members and the white space are no difference: the signature is over neither.
            tree.write(tool.REQUEST, json.dumps(dict(reversed(json.loads(request).items()))))
            self.assertEqual(tree.run("check")[0], 0)
            tree.write(tool.REQUEST, unset.NO_POLICY)
            self.assertIn("nobody merged what it says", tree.run("check")[1])
            for document in ({"epoch": 4}, {**json.loads(request), "epoch": "4"}, {**json.loads(request), "schema": "relay.other/v1"}):
                tree.write(tool.REQUEST, json.dumps(document))
                self.assertIn(f"{tool.REQUEST} is not a fleet policy", tree.run("check")[1])


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class AgainstMain(unittest.TestCase):
    """`check --against-main`: in each of these trees the files fit each other, and only main says that one is not what it was."""

    def setUp(self):
        self.tree = Tree().__enter__()
        self.addCleanup(self.tree.__exit__)
        self.tree.everything_on()
        self.git("init", "-q", "-b", "main")
        self.merged()

    def git(self, *args):
        return subprocess.run(["git", "-C", self.tree.root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
                               "-c", "core.autocrlf=false", *args], capture_output=True, check=True, text=True, timeout=60).stdout.strip()

    def merged(self):
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "x")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def refused(self, *words):
        """The tree alone is taken; against main it is refused with WORDS, or taken too when there are none."""
        self.assertEqual(self.tree.run("check")[0], 0)
        code, said = self.tree.run("check", "--against-main")
        self.assertEqual(code, len(words), said)
        self.assertIn("".join(words), said)

    def raised(self, number):
        self.tree.swap(tool.site_values.INPUTS, (f"  attempt: {number - 1}\n", f"  attempt: {number}\n"))
        self.tree.render()

    def test_what_was_approved_is_not_recorded_anew(self):
        tree, agent, record = self.tree, tool.guards.AGENT, self.tree.read(tool.APPROVED)
        again = f"{tool.APPROVED}: the row of ailab-vm-1 has the key that main approves, and is not main's row"
        self.refused()
        # The row is taken out, and `render` makes it of the pod of now. The same row can be typed.
        with mock.patch.dict(agent, {"args": [*agent["args"], "--x"]}):
            tree.write(tool.APPROVED, "{}\n")
            tree.render()
            self.refused(again)
        # And of the values of now, for which `check` has just asked for a new pairing.
        tree.write(tool.APPROVED, record)
        tree.manifest(digest="8" * 64)
        tree.render()
        self.assertIn("Raise agent_site.attempt", tree.run("check")[1])
        tree.write(tool.APPROVED, "{}\n")
        tree.render()
        self.refused(again)
        # An approval that goes takes its row along, a broken one too.
        tree.write(tool.APPROVED, '{"ailab-vm-1": {}}\n')
        self.merged()
        self.assertEqual(tree.run("off")[0], 0)
        self.refused()

    def test_a_new_approval_is_of_the_site_of_now(self):
        tree, signed = self.tree, f"{tool.POLICY}/policy.json"
        stale = f"{tool.APPROVED}: the row of ailab-vm-1 has a key that main does not approve yet, and is not what the site is now"
        # `off`, and its revert. A number that goes up in the same change would approve a key of before.
        self.assertEqual(tree.run("off")[0], 0)
        self.merged()
        self.git("checkout", "-q", "HEAD~1", "--", ".")
        self.refused()
        self.raised(2)
        self.refused(stale)
        # The site is paired anew: the number is merged, and then the new key is, with the request of its policy.
        self.merged()
        self.git("branch", "change")
        fourth = tree.read(signed)
        tree.approve(key="n")
        tree.sign(epoch=5)
        tree.write(signed, fourth)
        tree.render()
        self.refused()
        entry, = json.loads(tree.read(pairing.APPROVALS))["approvals"]
        tree.write(pairing.APPROVALS, json.dumps({"version": 1, "approvals": [{**entry, "slots": 2}]}))
        self.refused("the new entry ailab-vm-1 has another slots than the site of now")
        tree.write(pairing.APPROVALS, json.dumps({"version": 1, "approvals": [entry]}))
        # The site changes on that branch, after the approval was proposed.
        self.raised(3)
        self.refused(stale)
        tree.manifest(digest="7" * 64)
        tree.render()
        self.refused(stale)
        # A change that began before main got another key, and does not touch the record, is not asked.
        self.merged()
        self.git("checkout", "-q", "-f", "change")
        self.refused()

    def test_a_signed_policy_is_of_the_request_that_main_has(self):
        tree, signed = self.tree, f"{tool.POLICY}/policy.json"
        fourth, request = tree.read(signed), tree.read(tool.REQUEST)
        another = f"{signed} is neither main's nor the signature of the request that main has"

        def holds(text, *words):
            tree.write(signed, text)
            tree.render()
            self.refused(*words)
        site, = json.loads(request)["installations"]
        tree.sign(epoch=3, installations=[{**site, "installationId": tool.installation_of("o" * 43)}])  # good once, for another site
        third = tree.read(signed)
        tree.sign(epoch=5)
        fifth = tree.read(signed)
        holds(fifth, another)  # the request and its signature in one change
        holds(fourth)  # the request alone: the signed policy of before stays until the new one is signed
        self.merged()
        holds(third, another)
        holds(fifth)
        self.git("branch", "change")
        self.merged()
        tree.write(tool.REQUEST, request)  # both go back in one change
        holds(fourth, another)
        tree.sign(epoch=6)
        holds(fifth)
        self.merged()
        # A change that began before main got the signature and does not touch the file may go on, and brings no other one than main's.
        self.git("checkout", "-q", "-f", "change")
        self.refused()
        holds(third, another)
        holds(fifth)

    def test_without_main_there_is_no_answer(self):
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        self.refused("what is new in it is not known")

    def test_a_record_of_main_that_git_cannot_read_is_not_an_empty_one(self):
        """With an empty one every key is new to main, and a row that was made anew of the site of now is taken."""
        tree, record = self.tree, self.tree.read(tool.APPROVED)
        self.git("branch", "change")
        (tree.root / tool.APPROVED).unlink()
        self.merged()
        without = self.git("rev-parse", "HEAD")
        tree.write(tool.APPROVED, record + "\n")
        self.merged()
        blob = self.git("rev-parse", f"HEAD:{tool.APPROVED}")
        self.git("checkout", "-q", "change")
        tree.write(tool.APPROVED, "{}\n")
        self.raised(2)
        self.refused("has the key that main approves, and is not main's row")
        (tree.root / ".git/objects" / blob[:2] / blob[2:]).unlink()
        self.assertEqual(tree.run("check", "--against-main"), (1, f"relay_agent_runtime: git cannot read {tool.APPROVED} at refs/remot\n"))
        self.git("update-ref", "refs/remotes/origin/main", without)  # a main that has no such file approves nothing
        self.refused()

    def test_each_question_that_git_does_not_answer_ends_it_red(self):
        """All four that the comparison asks. One object at a time is gone from the clone, and with it back the same tree is taken."""
        tree, record, main = self.tree, self.tree.read(tool.APPROVED), "refs/remotes/origin/main"
        tree.write(tool.APPROVED, record + "\n")
        self.merged()
        began = self.git("rev-parse", "HEAD")
        tree.write(tool.APPROVED, record + "\n\n")
        self.merged()
        self.git("checkout", "-q", began)
        tree.write(tool.APPROVED, record)  # the change touches the record, and its row is main's
        unread = f"git cannot read {tool.APPROVED} at {main[:10]}"
        for question, gone, words in (
                ("merge-base", main, "the commit of origin/main at which this change began cannot be read: what is new in it is not known"),
                ("diff", f"{began}^{{tree}}", f"git cannot compare this checkout with {began[:10]}"),
                ("ls-tree", f"{main}^{{tree}}", unread), ("show", f"{main}:{tool.APPROVED}", unread)):
            self.refused()
            name = self.git("rev-parse", gone)
            there = tree.root / ".git/objects" / name[:2] / name[2:]
            aside = there.rename(there.with_suffix(".aside"))
            self.assertEqual(tree.run("check", "--against-main"), (1, f"relay_agent_runtime: {words}\n"), question)
            aside.rename(there)
        self.refused()

    def test_every_pull_request_is_compared(self):
        jobs = yaml.safe_load((ROOT / ".gitea/workflows/relay-agent-site-render.yaml").read_text(encoding="utf-8"))["jobs"]
        for job, option in (("relay-agent-site-render", " --against-main"), ("relay-agent-site-values", "")):
            asked = re.findall(r"relay_agent_runtime\.py check([^|\n]*?)(?: \|\| .*)?$", jobs[job]["steps"][-1]["run"], re.MULTILINE)
            self.assertEqual(asked, [option] * 2, job)


class TheHubIsDown(unittest.TestCase):
    """`off`: the way back when nobody can do anything at the hub."""

    def files(self, tree):
        """What the hub is made of: everything its overlay reaches, but for the components that are switched."""
        return {path.relative_to(tree.root).as_posix(): path.read_bytes() for path in tree.root.rglob("*") if path.is_file()}

    def test_it_makes_the_hub_what_it_was_before_the_first_switch(self):
        with Tree() as tree:
            before = self.files(tree)
            tree.everything_on()
            on = self.files(tree)
            self.assertNotEqual(on[pairing.HUB_OVERLAY], before[pairing.HUB_OVERLAY])
            self.assertEqual(tree.run("check")[0], 0)
            code, said = tree.run("off")
            self.assertEqual(code, 0, said)
            after = self.files(tree)
            wrote = {path for path in on if on[path] != after[path]}
            self.assertEqual(wrote, {pairing.HUB_OVERLAY, pairing.APPROVALS, tool.APPROVED, tool.UNIT, pairing.SWITCH, tool.AGENT_OVERLAY,
                                     *tool.LOOKING.values()})
            for rel in tool.LOOKING.values():
                self.assertIn("schedule", yaml.safe_load(on[rel])[True])
                self.assertNotIn("schedule", yaml.safe_load(after[rel])[True])
            for rel in wrote:
                self.assertIn(f"wrote {rel}", said)
                self.assertEqual(after[rel], before[rel], f"{rel} is byte for byte what it was before switch 1")
            # The image stays: an older hub does not start on a newer database.
            self.assertEqual(after[pairing.HUB], on[pairing.HUB])
            self.assertEqual(tree.run("check"), (0, "relay_agent_runtime: OK (switches on: none)\n"))
            self.assertEqual(tree.run("off"), (0, ""), "a second time there is nothing to do")

    def test_a_file_that_it_cannot_edit_is_named(self):
        with Tree() as tree:
            tree.everything_on()
            tree.suspend(tool.UNIT, False)
            fine = tree.read(tool.UNIT)
            tree.write(tool.UNIT, fine.replace("suspend: false", "suspend:   false"))
            before = self.files(tree)
            code, said = tree.run("off")
            self.assertEqual(code, 1)
            self.assertIn("nothing was written: still on after the change: agent", said)
            self.assertEqual(self.files(tree), before, "half a way back is none")
            tree.write(tool.UNIT, fine)
            before = self.files(tree)
            with mock.patch.object(tool, "render", side_effect=tool.Problem("a source is not of its form")):
                self.assertIn("a source is not of its form", tree.run("off")[1])
            self.assertEqual(self.files(tree), before)
            # One file cannot be written, and one that was written cannot be written again. The others are what they were.
            real, wrote = pathlib.Path.write_bytes, []

            def write_bytes(path, data):
                wrote.append(path.relative_to(tree.root).as_posix())
                if wrote[-1] == tool.UNIT or wrote.count(pairing.APPROVALS) > 1 and wrote[-1] == pairing.APPROVALS:
                    raise PermissionError("not this one")
                return real(path, data)
            with mock.patch.object(pathlib.Path, "write_bytes", write_bytes):
                code, said = tree.run("off")
            self.assertEqual((code, said), (1, f"relay_agent_runtime: not this one. NOT PUT BACK, take it from the commit: {pairing.APPROVALS}\n"))
            self.assertEqual({rel for rel, data in self.files(tree).items() if data != before[rel]}, {pairing.APPROVALS})

    def test_a_broken_record_of_the_approval_does_not_stop_it(self):
        with Tree() as tree:
            tree.everything_on()
            on = self.files(tree)
            for broken in (b'{"ailab-vm-1": {}}', b"", b"\xff"):
                with self.subTest(broken=broken):
                    for rel, data in {**on, tool.APPROVED: broken}.items():
                        (tree.root / rel).write_bytes(data)
                    code, said = tree.run("off")
                    self.assertEqual((code, tree.read(tool.APPROVED)), (0, "{}\n"), said)
                    self.assertEqual(tree.run("check"), (0, "relay_agent_runtime: OK (switches on: none)\n"))


class R2On(unittest.TestCase):
    """`on`: the whole change by one command, or nothing."""

    def files(self, tree):
        return {path.relative_to(tree.root).as_posix(): path.read_bytes() for path in tree.root.rglob("*") if path.is_file()}

    def test_it_makes_the_whole_change(self):
        with Tree() as tree, tempfile.TemporaryDirectory() as directory:
            key = pathlib.Path(directory, "key.pem")
            key.write_text(made.owner()[1], encoding="utf-8")
            tree.state()
            tree.fill()
            tree.state(False)  # known to the release, and not said yet
            tree.write(f"{tool.POLICY}/policy-public-key.pub", "OWNER-FILLS: not yet\n")
            tree.render()
            before = self.files(tree)
            for missing in ("is suspended: its Job", "there is no approver"):
                code, said = tree.run("on", "--policy-key", str(key))
                self.assertEqual(code, 1, said)
                self.assertIn("nothing was written", said)
                self.assertIn(missing, said)
                self.assertEqual(self.files(tree), before)
                tree.suspend(tool.APPLIER_UNIT, False)
                tree.network(True)
                before = self.files(tree)
            tree.write(pairing.APPROVER, ENCRYPTED)
            tree.swap(pairing.KUSTOMIZATION, ("\nresources: []\n", "\nresources:\n- approver.yaml\n- approver.sops.yaml\n"))
            before = self.files(tree)
            code, said = tree.run("on", "--policy-key", str(key))
            self.assertEqual((code, self.files(tree)), (1, before), said)
            self.assertIn(f"nothing was written: {tool.SIGNER} is suspended", said, "the one thing that is missing now")
            tree.suspend(tool.SIGNER, False)
            before = self.files(tree)
            code, said = tree.run("on")
            self.assertEqual((code, "policy_owner_key" in said, self.files(tree)), (1, True, before), said)
            unset.agents_rules(tree.root, "Warn, Audit")
            warn = self.files(tree)
            code, said = tree.run("on", "--policy-key", str(key))
            self.assertEqual((code, "nothing was written" in said, "refuse nothing" in said, self.files(tree)), (1, True, True, warn), said)
            unset.agents_rules(tree.root)
            code, said = tree.run("on", "--policy-key", str(key))
            self.assertEqual(code, 0, said)
            after = self.files(tree)
            wrote = {rel for rel in after if after[rel] != before[rel]}
            self.assertEqual(wrote, {pairing.HUB_OVERLAY, tool.site_values.INPUTS, f"{tool.POLICY}/policy-public-key.pub", tool.UNIT, pairing.SWITCH,
                                     tool.SITE_FILE, tool.GENERATED, *tool.LOOKING.values()})
            self.assertEqual({line.split("wrote ")[1] for line in said.splitlines()}, wrote)
            self.assertEqual({name for name, value in tool.switches(tree.root).items() if value}, {"hub", "approvals", "agent", "pairing"})
            self.assertEqual(tree.run("check")[0], 0)
            self.assertEqual(tree.run("on"), (0, ""), "a second time there is nothing to do")
            tree.suspend(tool.SIGNER, True)
            self.assertEqual(tree.run("check")[0], 0, "to stop the signer is a change that the check takes")

    def test_nothing_is_on_in_a_copy_of_the_tree_that_has_it(self):
        """`unset.vm_site` on what `on` and the command before it leave, the file of the approver with it: main has that from merge C on, and the
        path of merges begins with a copy of main."""
        with Tree() as tree:
            tree.everything_on()
            tree.write(pairing.APPROVER, ENCRYPTED)
            tree.swap(pairing.KUSTOMIZATION, ("\nresources: []\n", "\nresources:\n- approver.yaml\n- approver.sops.yaml\n"))
            self.assertIsNotNone(pairing.approver(tree.root))
            unset.vm_site(tree.root)
            tree.render()
            self.assertEqual((pairing.approver(tree.root), pairing.problems(tree.root)), (None, []))
            self.assertEqual({name for name, value in tool.switches(tree.root).items() if value}, set())

    def test_a_key_that_is_none_is_refused(self):
        with Tree() as tree, tempfile.TemporaryDirectory() as directory:
            key = pathlib.Path(directory, "key.pem")
            key.write_text("-----BEGIN PUBLIC KEY-----\nAAAA\n-----END PUBLIC KEY-----\n", encoding="utf-8")
            before = self.files(tree)
            self.assertIn("is not one PEM public key", tree.run("on", "--policy-key", str(key))[1])
            self.assertEqual(self.files(tree), before)
            # The other half of a key by mistake: no file of the checkout has it, not even for a moment, and no message.
            good = "-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEA" + "A" * 43 + "=\n-----END PUBLIC KEY-----\n"
            private = f"-----BEGIN {'PRIVATE'} KEY-----\nCANARY\n-----END {'PRIVATE'} KEY-----\n"
            for data in (private.encode(), (good + private).encode(), (private + good).encode(), b"CANARY\xff\xfe", b"", (good + good).encode(),
                         good.replace("MCow", "CANA").encode()):
                key.write_bytes(data)
                with self.subTest(data=data), mock.patch.object(pathlib.Path, "write_bytes") as wrote, mock.patch.object(pathlib.Path, "write_text") as text:
                    code, said = tree.run("on", "--policy-key", str(key))
                self.assertEqual((code, wrote.call_count, text.call_count), (1, 0, 0), said)
                self.assertIn("is not one PEM public key", said)
                for part in ("CANARY", "PRIVATE", "xff", "MCow", "\ufffd"):
                    self.assertNotIn(part, said)
            self.assertEqual(self.files(tree), before)


class CompletingTheInput(unittest.TestCase):
    """The init containers: the hub's recovery generation goes into the reviewed input, and nothing else changes."""

    HUB = json.dumps({"data": {completing.KEY: json.dumps({"version": 1, "generation": GENERATION})}})

    def run_it(self, text, configmap):
        with tempfile.TemporaryDirectory() as directory:
            source, hub, target = (pathlib.Path(directory, name) for name in ("in.json", "hub.json", "out.json"))
            source.write_text(text, encoding="utf-8")
            hub.write_text(configmap, encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = completing.main([str(source), str(hub), str(target)])
            return code, out.getvalue(), target.read_text(encoding="utf-8") if target.exists() else None

    def test_it_fills_the_one_member(self):
        given = tool.example(ROOT)
        code, said, text = self.run_it(json.dumps(given), self.HUB)
        self.assertEqual((code, json.loads(said)), (0, {"event": "site_input_completed"}))
        given["fleetBinding"]["issuer"]["recoveryGeneration"] = GENERATION
        self.assertEqual(json.loads(text), given)
        self.assertNotIn(GENERATION, said)

    def test_it_refuses_everything_else(self):
        good = tool.example(ROOT)
        named = json.loads(json.dumps(good))
        named["fleetBinding"]["issuer"]["recoveryGeneration"] = GENERATION
        hub = lambda document: json.dumps({"data": {completing.KEY: json.dumps(document)}})  # noqa: E731
        for text, configmap in ((json.dumps({"unset": ["turn_driver"]}), self.HUB), (json.dumps(named), self.HUB),
                                ("not json", self.HUB), (json.dumps(good), ""), (json.dumps(good), "CANARY"),
                                (json.dumps(good), '{"data":{}}'), (json.dumps(good), '["CANARY"]'),
                                (json.dumps(good), hub({"version": 2, "generation": GENERATION})),
                                (json.dumps(good), hub({"version": 1, "generation": "CANARY"})),
                                (json.dumps(good), hub({"version": 1, "generation": GENERATION, "x": 1})),
                                (json.dumps(good), " " * completing.MAX_INPUT + self.HUB)):
            code, said, written = self.run_it(text, configmap)
            self.assertEqual((code, written), (1, None))
            self.assertEqual(json.loads(said)["event"], "refused")
            self.assertNotIn("CANARY", said)

    def test_each_container_reads_what_the_one_before_it_wrote(self):
        pod = of(f"{tool.RUNTIME}/installer.yaml", "Job")["spec"]["template"]["spec"]
        (asks, fills), (installer,) = pod["initContainers"], pod["containers"]
        at = lambda c: {m["name"]: m for m in c["volumeMounts"]}  # noqa: E731
        (command,) = asks["args"]
        self.assertEqual(asks["command"], ["sh", "-euc"])
        self.assertEqual(command, f"exec kubectl --namespace {completing.NAMESPACE} get configmap {completing.CONFIGMAP} --output json "
                                  f">{at(asks)['hub']['mountPath']}/configmap.json")
        self.assertEqual(fills["args"], [at(fills)["site-input"]["mountPath"] + "/site.json", at(fills)["hub"]["mountPath"] + "/configmap.json",
                                         at(fills)["site"]["mountPath"] + "/site.json"])
        self.assertEqual(installer["args"][:2], ["run", at(installer)["site"]["mountPath"] + "/site.json"])
        self.assertIs(at(installer)["site"]["readOnly"], True)
        self.assertEqual(fills["command"][-1], at(fills)["scripts"]["mountPath"] + "/relay_agent_runtime_input.py")
        self.assertRegex(fills["image"], r"@sha256:[0-9a-f]{64}$")
        for c in (asks, fills, installer):
            self.assertEqual(c["securityContext"], {"allowPrivilegeEscalation": False, "privileged": False, "readOnlyRootFilesystem": True,
                                                    "capabilities": {"drop": ["ALL"]}})

    def test_the_accounts_token_goes_to_relays_installer_image_alone(self):
        pod = of(f"{tool.RUNTIME}/installer.yaml", "Job")["spec"]["template"]["spec"]
        self.assertIs(pod["automountServiceAccountToken"], False)
        tokens = [v["name"] for v in pod["volumes"] if "serviceAccountToken" in json.dumps(v)]
        self.assertEqual(tokens, ["kubernetes"])
        everybody = [*pod["initContainers"], *pod["containers"]]
        holders = [c["name"] for c in everybody if tokens[0] in {m["name"] for m in c["volumeMounts"]}]
        self.assertEqual(holders, ["recovery-generation", "installer"])
        # One image for both, from one generated value: kustomization.yaml writes it into each.
        self.assertEqual({c["image"] for c in everybody if c["name"] in holders}, {tool.NO_IMAGE})
        replaced = [path for row in yaml.safe_load((ROOT / tool.RUNTIME / "kustomization.yaml").read_text(encoding="utf-8"))["replacements"]
                    if row["source"]["fieldPath"] == "data.installer_image" for target in row["targets"] for path in target["fieldPaths"]]
        self.assertEqual({re.search(r"name=([a-z-]+)", path)[1] for path in replaced}, set(holders))


class RunTwo(unittest.TestCase):
    """recovery/relay_agent_recovery.py: the one deletion of the agent's pod, against an API that is made up here."""

    SENT = "destroy_sent"
    NO_LINE = {"event": "recovery", "result": "no line", "deleted": False, "reason": "the line destroy_sent did not come in time"}

    class Log:
        """The answer to a request: a body, or lines. An exception among the lines is raised where it stands."""

        def __init__(self, *lines, body=b""):
            self.lines, self.body = list(lines), body

        def read(self):
            return self.body

        def readline(self, most):
            line = self.lines.pop(0) if self.lines else b""
            if isinstance(line, BaseException) or (isinstance(line, type) and issubclass(line, BaseException)):
                raise line
            return line[:most]

    @staticmethod
    def line(event, operation="op-1", **more):
        return json.dumps({"ts": "2026-12-29T01:00:00.000Z", "event": event, "operationId": operation, **more}).encode() + b"\n"

    def evidence(self, operation="op-1"):
        """The agent's line that the VM is gone, as Relay writes it."""
        return self.line("operation_result", operation, outcome="succeeded")

    @staticmethod
    def pod(name="relay-vm-agent-aaaaa", uid="u-1", phase="Running", labels=None, **more):
        return {"metadata": {"name": name, "uid": uid, "labels": labels or {"app.kubernetes.io/name": "relay-vm-agent"}, **more}, "status": {"phase": phase}}

    def run_it(self, follow, now=(), pods=None, delete=202, limit=30, first=()):
        """FOLLOW: the lines of each opened log, in their order. NOW: the lines that a read of the whole log finds. FIRST: what the first of
        these reads get instead, each a status or an exception. -> (exit, what it printed, the requests). `self.printed` is what it had
        printed when the deletion was asked for. The Job's own pod runs in the same namespace, and a list leaves out what was not asked for."""
        asked, seconds, follow, first = [], iter(range(10 ** 6)), [list(lines) for lines in follow], list(first)
        own = self.pod("relay-vm-agent-recovery-bbbbb", "u-0", labels=of(TheJobOfRunTwo.REL, "Job")["spec"]["template"]["metadata"]["labels"])
        pods = [own, *([self.pod()] if pods is None else pods)]

        def api(method, path, body=None):
            asked.append((method, path, body))
            self.assertRegex(path, r"^/api/v1/namespaces/relay-vm-agent/pods(\?|/(?!relay-vm-agent-recovery)[a-z-]+($|/log\?))")
            if method == "DELETE":
                self.printed = [json.loads(row) for row in out.getvalue().splitlines()]
                if isinstance(delete, BaseException):
                    raise delete
                return delete, self.Log()
            self.assertEqual(method, "GET")
            if "/log?" not in path:
                query = urllib.parse.parse_qs(path.partition("?")[2], strict_parsing=True)
                wanted = dict(row.split("=") for selector in query.pop("labelSelector", []) for row in selector.split(","))
                self.assertEqual(query, {})
                return 200, self.Log(body=json.dumps({"items": [pod for pod in pods if wanted.items() <= pod["metadata"]["labels"].items()]}).encode())
            if path.endswith("&follow=true"):
                return 200, self.Log(*(follow.pop(0) if follow else ()))
            if first:
                answer = first.pop(0)
                if isinstance(answer, BaseException):
                    raise answer
                return answer, self.Log()
            return (200, self.Log(*now)) if now is not None else (404, self.Log())

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = recovery.main({}, api, limit=limit, clock=lambda: next(seconds), sleep=lambda _: None)
        return code, [json.loads(row) for row in out.getvalue().splitlines()], asked

    def deletions(self, asked):
        return [row for row in asked if row[0] == "DELETE"]

    def test_the_pod_goes_once_at_the_line_and_by_its_uid(self):
        code, said, asked = self.run_it([[b"no json\n", b'["a"]\n', self.line("started"), self.line(self.SENT), self.line("later")]],
                                        now=[self.line(self.SENT)])
        self.assertEqual((code, said), (0, [
            {"event": "following", "pod": "relay-vm-agent-aaaaa", "uid": "u-1"},
            {"event": "deleting", "pod": "relay-vm-agent-aaaaa", "uid": "u-1", "operation": "op-1"},
            {"event": "recovery", "pod": "relay-vm-agent-aaaaa", "uid": "u-1", "operation": "op-1", "result": "hit", "deleted": True, "whole_log": True}]))
        self.assertEqual(self.printed, said[:2], "a Job that is stopped after the request has said for which delete it was")
        self.assertEqual(self.deletions(asked), [("DELETE", "/api/v1/namespaces/relay-vm-agent/pods/relay-vm-agent-aaaaa", {
            "apiVersion": "v1", "kind": "DeleteOptions", "gracePeriodSeconds": 1, "preconditions": {"uid": "u-1"}})])

    def test_an_evidence_that_was_there_first_keeps_the_pod(self):
        code, said, asked = self.run_it([[self.line(self.SENT)]], now=[self.line(self.SENT), self.evidence()])
        self.assertEqual((code, said[-1]["result"], said[-1]["deleted"], self.deletions(asked)), (0, "missed", False, []))
        # One of another operation is none of this one.
        code, said, asked = self.run_it([[self.line(self.SENT)]], now=[self.evidence("op-0"), self.line(self.SENT)])
        self.assertEqual((said[-1]["result"], len(self.deletions(asked))), ("hit", 1))
        # A log that is not there any more: the pod has gone by itself.
        code, said, asked = self.run_it([[self.line(self.SENT)]], now=None)
        self.assertEqual((said[-1]["result"], self.deletions(asked)), ("missed", []))
        self.assertEqual([row["event"] for row in said], ["following", "recovery"], "nothing is said to be deleted")

    def test_a_log_that_cannot_be_read_is_no_evidence(self):
        """It is asked for again. When it stays like that the Job ends with the fault, and deletes nothing."""
        sent, done = self.line(self.SENT), self.evidence()
        for answer in (429, 500, 400, TimeoutError(), ConnectionResetError(), recovery.http.client.BadStatusLine("")):
            with self.subTest(answer=repr(answer)):
                code, said, asked = self.run_it([[sent]], now=[sent], first=[answer] * recovery.TRIES)
                self.assertEqual((code, said[-1]["event"], self.deletions(asked)), (2, "refused", []), said)
                self.assertIn(f"HTTP {answer}" if isinstance(answer, int) else "no answer", said[-1]["reason"])
                self.assertEqual(sum("/log?" in path and "&follow=" not in path for _, path, _ in asked), recovery.TRIES)
                code, said, asked = self.run_it([[sent]], now=[sent], first=[answer])
                self.assertEqual((code, said[-1]["result"], len(self.deletions(asked))), (0, "hit", 1), said)
        # What the next read finds counts, and a log that breaks off has no end.
        code, said, asked = self.run_it([[sent]], now=[sent, done], first=[500])
        self.assertEqual((code, said[-1]["result"], self.deletions(asked)), (0, "missed", []))
        code, said, asked = self.run_it([[sent]], now=[sent, ConnectionResetError()])
        self.assertEqual((code, said[-1]["event"], self.deletions(asked)), (2, "refused", []))

    def test_an_evidence_that_still_came_is_said(self):
        _, said, asked = self.run_it([[self.line(self.SENT), self.evidence()]], now=[self.line(self.SENT)])
        self.assertEqual((said[-1]["result"], said[-1]["deleted"], len(self.deletions(asked))), ("missed", True, 1))

    def test_a_log_that_breaks_off_after_the_deletion_is_said(self):
        for broken in (ConnectionResetError(), TimeoutError()):
            _, said, asked = self.run_it([[self.line(self.SENT), broken]], now=[self.line(self.SENT)])
            self.assertEqual((said[-1]["result"], said[-1]["whole_log"], len(self.deletions(asked))), ("hit", False, 1))

    def test_a_pod_that_another_took_away_is_a_miss(self):
        for status in (404, 409):
            code, said, asked = self.run_it([[self.line(self.SENT)]], delete=status)
            self.assertEqual((code, said[-1]["result"], said[-1]["deleted"], len(self.deletions(asked))), (0, "missed", False, 1))

    def test_nothing_is_sent_a_second_time(self):
        """Neither after an answer that never came, nor after one that is no deletion, nor at the next line."""
        twice = [[self.line(self.SENT), self.line(self.SENT, "op-2")], [self.line(self.SENT, "op-3")]]
        for delete, code in ((202, 0), (500, 2), (TimeoutError(), 2), (ConnectionResetError(), 2), (recovery.Refusal("x"), 2)):
            got, said, asked = self.run_it(twice, delete=delete)
            self.assertEqual((got, len(self.deletions(asked))), (code, 1), said)
            self.assertEqual(said[-1]["event"], "refused" if code else "recovery")

    def test_a_quiet_or_a_broken_log_is_opened_again(self):
        code, said, asked = self.run_it([[self.line("started"), TimeoutError()], [ConnectionResetError()], [], [self.line(self.SENT)]])
        self.assertEqual((code, said[-1]["result"]), (0, "hit"))
        self.assertEqual([row["event"] for row in said], ["following", "deleting", "recovery"], "the same pod is said once")
        logs = {path for _, path, _ in asked if path.endswith("&follow=true")}
        self.assertEqual(len(logs), 1, "each from the same second on, so no line is lost between two")
        self.assertRegex(logs.pop(), r"/log\?container=agent&sinceTime=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ&follow=true$")

    def test_only_the_one_running_pod_is_followed(self):
        """Never one that is on its way out, and never one of two."""
        for pods in ([], [self.pod(phase="Pending")], [self.pod(deletionTimestamp="x")], [self.pod(), self.pod("b", "u-2")]):
            code, said, asked = self.run_it([[self.line(self.SENT)]], pods=pods)
            self.assertEqual((code, said, self.deletions(asked)), (0, [self.NO_LINE], []))
        _, said, _ = self.run_it([[self.line(self.SENT)]], pods=[self.pod(deletionTimestamp="x"), self.pod("b", "u-2")])
        self.assertEqual((said[-1]["pod"], said[-1]["uid"]), ("b", "u-2"))

    def test_without_the_line_it_ends_by_itself(self):
        code, said, asked = self.run_it([[self.evidence(), self.line("destroy_refused")] for _ in range(99)])
        self.assertEqual((code, said[-1], self.deletions(asked)), (0, self.NO_LINE, []))
        # One log with no end, and no line of an operation in it.
        code, said, _ = self.run_it([[b"x\n"] * 1000])
        self.assertEqual((code, said[-1]), (0, self.NO_LINE))

    def test_a_delete_that_is_sent_without_the_line_keeps_the_pod_and_is_not_denied(self):
        """An agent that ended between its declaration and the delete: the next one sends the delete, writes no `destroy_sent`, and logs its
        evidence. The Job deletes neither pod, and its record does not say that no delete was sent."""
        code, said, asked = self.run_it([[self.line("destroy_declared"), ConnectionResetError()], [self.evidence()]])
        self.assertEqual((code, said[-1], self.deletions(asked)), (0, self.NO_LINE, []))

    def test_nothing_of_the_log_and_of_an_answer_is_repeated(self):
        for operation in ("CANARY CANARY", "x" * 97, 7, None, "a\nCANARY"):
            code, said, asked = self.run_it([[self.line(self.SENT, operation, note="CANARY")]])
            self.assertEqual((code, said[-1]["result"], self.deletions(asked)), (0, "no line", []))
            self.assertNotIn("CANARY", json.dumps(said))
        for error in (ValueError("CANARY"), KeyError("CANARY"), PermissionError("CANARY")):
            code, said, asked = self.run_it([[error]])
            self.assertNotIn("CANARY", json.dumps(said))
            self.assertEqual(self.deletions(asked), [])

    def test_a_right_that_is_missing_ends_it(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(recovery.http.client, "HTTPSConnection") as connection, \
                mock.patch.object(recovery.ssl, "create_default_context") as context:
            pathlib.Path(directory, "token").write_text("TOKEN\n", encoding="utf-8")
            api = recovery.Api("192.0.2.1", "443", directory)
            for status in (401, 403):
                connection.return_value.getresponse.return_value.status = status
                with self.assertRaises(recovery.Refusal) as error:
                    api("DELETE", "/x", {"a": 1})
                self.assertNotIn("TOKEN", str(error.exception))
            connection.return_value.getresponse.return_value.status = 200
            self.assertEqual(api("GET", "/x")[0], 200)
            context.assert_called_with(cafile=os.path.join(directory, "ca.crt"))
            self.assertEqual(connection.call_args.kwargs["timeout"], recovery.QUIET)
            (method, path), sent = connection.return_value.request.call_args_list[0]
            self.assertEqual((method, path, sent), ("DELETE", "/x", {"body": b'{"a": 1}', "headers": {
                "Authorization": "Bearer TOKEN", "Content-Type": "application/json"}}))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(recovery.main({}), 2)
        self.assertEqual(json.loads(out.getvalue()), {"event": "refused", "reason": "there is no address of the API"})


class TheJobOfRunTwo(unittest.TestCase):
    """recovery/recovery.yaml: what the program may do, and that nothing starts it but the one line."""

    REL = f"{RECOVERY}/recovery.yaml"

    def test_it_is_a_component_that_only_the_agents_overlay_can_take(self):
        made_here = yaml.safe_load((ROOT / RECOVERY / "kustomization.yaml").read_text(encoding="utf-8"))
        self.assertEqual((made_here["kind"], made_here["resources"]), ("Component", ["recovery.yaml"]))
        overlay = (ROOT / tool.AGENT_OVERLAY).read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"(?m)^(?:# )?components: \[recovery\]$", overlay)), 1)
        off, on = tool.recovery(overlay, False), tool.recovery(overlay, True)
        self.assertEqual((yaml.safe_load(off).get("components"), yaml.safe_load(on)["components"]), (None, ["recovery"]))
        self.assertEqual(tool.recovery(on, False), off)

    def test_it_lists_and_deletes_pods_of_one_namespace_and_reads_their_logs(self):
        role, binding = of(self.REL, "Role"), of(self.REL, "RoleBinding")
        self.assertEqual(role["rules"], [{"apiGroups": [""], "resources": ["pods"], "verbs": ["list", "delete"]},
                                         {"apiGroups": [""], "resources": ["pods/log"], "verbs": ["get"]}])
        name = {"name": "relay-vm-agent-recovery", "namespace": recovery.NAMESPACE}
        self.assertEqual(binding["roleRef"], {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": role["metadata"]["name"]})
        self.assertEqual(binding["subjects"], [{"kind": "ServiceAccount", **name}])
        for document in docs(self.REL):
            self.assertEqual({key: document["metadata"][key] for key in name}, name)
        self.assertEqual([document["kind"] for document in docs(self.REL)], ["ServiceAccount", "Role", "RoleBinding", "CiliumNetworkPolicy", "Job"])

    def test_its_pod_runs_once_and_reaches_the_api_alone(self):
        job, policy = of(self.REL, "Job"), of(self.REL, "CiliumNetworkPolicy")["spec"]
        spec, pod = job["spec"], job["spec"]["template"]["spec"]
        self.assertEqual((spec["backoffLimit"], pod["restartPolicy"]), (0, "Never"))
        self.assertNotIn("ttlSecondsAfterFinished", spec, "Flux would make it again")
        self.assertEqual(spec["activeDeadlineSeconds"], recovery.LIMIT + 300)
        (container,), volumes = pod["containers"], {v["name"]: v for v in pod["volumes"]}
        self.assertEqual({m["name"]: m["mountPath"] for m in container["volumeMounts"]}, {"kubernetes": recovery.IDENTITY, "scripts": "/scripts"})
        self.assertEqual(set(volumes), {"kubernetes", "scripts"})
        self.assertNotIn('"secret', json.dumps(pod))
        self.assertEqual(container["command"][-1], "/scripts/" + pathlib.Path(recovery.__file__).name)
        labels = spec["template"]["metadata"]["labels"]
        self.assertNotEqual(labels["app.kubernetes.io/name"], recovery.NAME, "it would find its own pod")
        self.assertEqual(policy, {"endpointSelector": {"matchLabels": {"app.kubernetes.io/name": labels["app.kubernetes.io/name"]}}, "egress": [
            {"toEntities": ["kube-apiserver"], "toPorts": [{"ports": [{"port": "443", "protocol": "TCP"}, {"port": "6443", "protocol": "TCP"}]}]}]})

    def test_what_it_follows_is_the_agent(self):
        import relay_agent_guards as guards
        self.assertEqual((recovery.NAMESPACE, recovery.NAME, recovery.CONTAINER), tuple(guards.AGENT[key] for key in ("namespace", "name", "container")))


class TheHubsPatch(unittest.TestCase):
    def test_every_part_is_a_component_of_the_hubs_one_deployment(self):
        for rel in COMPONENTS:
            kustomization = yaml.safe_load((ROOT / rel / "kustomization.yaml").read_text(encoding="utf-8"))
            self.assertEqual(kustomization["kind"], "Component")
            self.assertEqual(kustomization["patches"], [{"path": "deployment.yaml"}])
            patch = of(f"{rel}/deployment.yaml", "Deployment")
            self.assertEqual((patch["metadata"]["name"], patch["metadata"]["namespace"]), ("relay", "relay"))

    def test_the_owners_exception_is_for_one_vm(self):
        """RELAY_VM_AGENT_ASSERTED_BINDING goes with one slot, and only the VM sites' component sets it."""
        setting = [path for path in (ROOT / "kubernetes").rglob("*.yaml")
                   if re.search(r"(?m)^\s*- name: RELAY_VM_AGENT_ASSERTED_BINDING$", path.read_text(encoding="utf-8"))]
        self.assertEqual([path.relative_to(ROOT).as_posix() for path in setting], [f"{tool.SITES}/deployment.yaml"])
        self.assertEqual(tool.site_values.INPUT_SHAPES["agent_site"]["slots"], (int, (1, 1)))

    def test_what_a_missing_object_may_do(self):
        """The hub starts before the site is paired: the installer's object and the certificate are optional, and the reviewed file is not."""
        volumes = {v["name"]: v for v in of(f"{tool.SITES}/deployment.yaml", "Deployment")["spec"]["template"]["spec"]["volumes"]}
        self.assertNotIn("optional", volumes["vm-site"]["configMap"])
        self.assertIs(volumes["fleet-binding-pin"]["configMap"]["optional"], True)
        for source in volumes["fleet-binding-site"]["projected"]["sources"]:
            self.assertIs(next(iter(source.values()))["optional"], True)

    def test_the_policy_and_the_key_that_verifies_it_are_two_objects(self):
        """Whoever could write one object with both would sign their own policy."""
        rows = yaml.safe_load((ROOT / tool.POLICY / "kustomization.yaml").read_text(encoding="utf-8"))["configMapGenerator"]
        # Whole: the hub gets the file behind the `=`, whatever the name before it says.
        self.assertEqual(rows, [{"name": name, "namespace": "relay", "files": [file], "options": {"labels": {"app.kubernetes.io/part-of": "relay"}}}
                                for name, file in (("relay-fleet-policy", "policy.json"),
                                                   ("relay-vm-site-policy-key", "policy-public-key.pem=policy-public-key.pub"))])
        made_here = {row["name"]: [name.split("=")[0] for name in row["files"]] for row in rows}
        (volume,) = of(f"{tool.POLICY}/deployment.yaml", "Deployment")["spec"]["template"]["spec"]["volumes"]
        sources = [source["configMap"] for source in volume["projected"]["sources"]]
        self.assertEqual([[row["key"] for row in source["items"]] for source in sources], [["policy.json"], ["policy-public-key.pem"]])
        self.assertEqual({source["name"]: [row["key"] for row in source["items"]] for source in sources}, made_here)


if __name__ == "__main__":
    unittest.main()
