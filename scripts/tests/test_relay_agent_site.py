"""scripts/relay_agent_site.py: no site value of the Relay agent VM automation is typed twice (relay issue 1051).

    python3 -m unittest scripts.tests.test_relay_agent_site -v

Offline. Reads the committed files, and works on copies in a temporary directory. Where it asks Git, it asks a
stand-in object or a repository it makes itself in that directory; nothing is fetched and no network is used.
Held here:
  * the committed generated files are exactly what their sources say (the CI check, without the history);
  * a change of ONE source changes every copy, and a hand edit of a copy is found;
  * plan_commit and source_commit come from Git: the last commit OF MAIN that changed what is planned (a branch,
    a squash merge and the first merge of all are each held), and the commit of the release tag; a tag that is not
    a release, or not on main, is refused; a shallow clone is refused rather than guessed;
  * the forge's rule over the release tags covers exactly the names a host accepts;
  * nothing is written while a source has a problem.
"""
import datetime
import gzip
import hashlib
import io
import json
import pathlib
import random
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zlib
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(pathlib.Path(__file__).parent))
import relay_agent_site as site  # noqa: E402
import relay_agent_unset as unset  # noqa: E402

ADDRESS = "192.0.2.10"
CA = "-----BEGIN CERTIFICATE-----\nQUJD\n-----END CERTIFICATE-----\n"
PATTERN = "^sample-host-([1-9][0-9]*)$"
PIN, RELEASE = "c" * 40, "d" * 40
TAG = "sample-host-7"
GIT = shutil.which("git")
# Documentation values only (RFC 5737, RFC 2606); nothing here is the estate's.
INPUTS = {
    "version": 1,
    "proxmox": {"insecure": False},
    "release": {"signing_key": "sample-host-release"},
    "image": {"url": "https://images.example.com/noble.img", "sha256": "a" * 64, "file_name": "noble.qcow2", "apt_snapshot": "none"},
    "template": {"cores": 4, "memory_mib": 8192, "root_disk_gb": 40, "protection": True},
    "test_vm": {"vmid": 999999902, "workspace_disk_gb": 20, "enabled": True},
    "state_encryption": {"may_generate": True},
    "bootstrap_login": {"open_until": "closed"},
    "hub": {"ca_file": "kubernetes/sample/hub-ca.crt"},
    "relay": {"slot_width": 2, "agent_holders_from": 9160, "gate_from": 9180, "gate_holders_from": 9194,
              "gate_site_id": "5c000000-0000-4000-8000-000000000001", "workspace_disk_gb": 50},
    "agent_site": {"name": "sample-vm-1", "slots": 1, "attempt": 1, "run": 1, "no_token_limit": False, "starts_per_day": 20},
    "agent_policy": dict.fromkeys(site.INPUT_SHAPES["agent_policy"]),
    "runs": {"probe": "r0-1", "gate": site.GATE_RUN_UNSET, "gate_image": site.GATE_IMAGE_UNSET},
}
FACTS = {"captured_at": "2026-01-02T11:00:00Z", "proxmox_ca_certificate": CA, "corosync_link_networks": ["192.0.2.0/25"],
         "migration_networks": ["192.0.2.0/25"], "image_release_tag": TAG}
NO_FACTS = {key: type(value)() for key, value in FACTS.items()}


class FakeGit:
    """The answers of a full clone in which TAG is a release on this branch."""

    def __init__(self, shallow=False, tags=None):
        self.shallow, self.tags, self.asked = shallow, {TAG: RELEASE} if tags is None else tags, []

    def require_history(self):
        if self.shallow:
            raise site.Problem("this is a shallow clone")

    def pin(self, paths, committed):
        self.asked.append(tuple(paths))
        return PIN

    def ever(self, rel, line):
        return []

    def tag_commit(self, tag):
        if tag not in self.tags:
            raise site.Problem(f"release tag {tag} is not in this clone")
        return self.tags[tag]


class Tree(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="relay-agent-site-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        shutil.copytree(ROOT / site.IAC, self.root / site.IAC)
        for rel in site.SOURCES + site.GENERATED + site.FLUX_UNITS:
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_bytes((ROOT / rel).read_bytes().replace(b"\r\n", b"\n"))
        unset.applier(self.root)
        unset.gate(self.root)
        self.facts(**NO_FACTS)

    def edit(self, rel, change):
        doc = yaml.safe_load((self.root / rel).read_text(encoding="utf-8"))
        change(doc)
        (self.root / rel).write_bytes(yaml.safe_dump(doc, sort_keys=False).encode("utf-8"))

    def decide(self, **sections):
        """A complete sample site: every null of the sources this tool reads is replaced."""
        def identity(doc):
            doc["vmid"].update(template=999999901, build_band={"lower": 999999902, "upper": 999999909})
            doc["storage"].update(vm_disk="store-a", image="store-b")
            doc["host_pull"]["tag_pattern"] = PATTERN

        def inventory(doc):
            self.pve_hosts(doc)[node].update(ansible_host=ADDRESS, relay_agent_lan_address=ADDRESS)

        def vnets(doc):
            doc["hosts"][node].update(apply=True, zone="zagent3", vnet="vagent3", gateway="198.51.100.1")

        node = yaml.safe_load((ROOT / site.IDENTITY).read_text(encoding="utf-8"))["node"]
        self.edit(site.INVENTORY, inventory)
        self.edit(site.IDENTITY, identity)
        self.edit(site.VNETS, vnets)
        self.edit(site.INPUTS, lambda doc: (doc.clear(), doc.update({**INPUTS, **sections})))
        self.facts()

    def facts(self, **over):
        (self.root / site.HOST_FACTS).write_bytes(site.host_facts.text({**FACTS, **over}).encode("utf-8"))

    @staticmethod
    def pve_hosts(doc, group="pve_nodes"):
        def find(node):
            for key, value in ((node or {}).get("children") or {}).items():
                found = value["hosts"] if key == group else find(value)
                if found:
                    return found
        return find(doc["all"])

    def data(self, rel, name):
        docs = [d for d in yaml.safe_load_all((self.root / rel).read_text(encoding="utf-8")) if d]
        return [d for d in docs if d["metadata"]["name"] == name][0]["data"]


class Committed(unittest.TestCase):
    def test_the_committed_generated_files_are_what_the_sources_say(self):
        differ, problems = site.stale(ROOT, None)
        self.assertEqual(problems, [])
        self.assertEqual(differ, [], "stale: run python3 scripts/relay_agent_site.py render (CI does)")
        self.assertEqual(site.main(["check", "--no-git"]), 0)

    def test_every_generated_file_says_that_it_is(self):
        self.assertIn("GENERATED by scripts/relay_agent_site.py. DO NOT EDIT",
                      (ROOT / site.SITE_VALUES).read_text(encoding="utf-8").split("\n")[0])
        probe = (ROOT / site.PROBE_CONFIG).read_text(encoding="utf-8")
        self.assertEqual((probe.count(site.BEGIN), probe.count(site.END)), (1, 1))
        self.assertLess(probe.index(site.BEGIN), probe.index(site.END))
        self.assertIn("written by the same generator from vnets.yaml",
                      (ROOT / site.SITE_VALUES).read_text(encoding="utf-8"))

    def test_the_sources_are_the_only_inputs_and_none_is_generated(self):
        self.assertEqual(set(site.SOURCES) & set(site.GENERATED), set())
        for rel in site.SOURCES + site.GENERATED + site.PIN_PATHS:
            self.assertTrue((ROOT / rel).exists(), rel)
        # What is planned: the three modules, identity.yaml and the pin of the relay release. site.yaml is not, so a run name
        # never moves the pin (and never invalidates an approval).
        self.assertNotIn(site.INPUTS, site.PIN_PATHS)
        ignore = (ROOT / "kubernetes/apps/relay-agent-iac/source/source.yaml").read_text(encoding="utf-8")
        for path in site.PIN_PATHS:
            carried = {f"!/{path}", f"!/{path}/", f"!/{path.rsplit('/', 1)[0]}/"} & set(ignore.split())
            self.assertTrue(carried, f"{path}: the pin covers what the source carries")

    def test_the_draft_names_no_commit_and_needs_no_history(self):
        values, *_, problems = site.values(ROOT, FakeGit(shallow=True))
        if values["pve_endpoint"] == "" and values["seed_version"] == "":
            self.assertEqual((values["plan_commit"], values["source_commit"], problems), ("", "", []))
        inputs = yaml.safe_load((ROOT / site.INPUTS).read_text(encoding="utf-8"))
        self.assertEqual(set(inputs) - {"version"}, set(site.INPUT_SHAPES))

    def test_the_files_that_make_the_image_are_the_ones_that_its_build_reads(self):
        """A file that the build takes from its release and BUILD_FILES does not name could differ, and nobody would see it."""
        def text(rel):
            return (ROOT / rel).read_text(encoding="utf-8")

        def below(base, found):
            return {(ROOT / base / path).resolve().relative_to(ROOT.resolve()).as_posix() for path in found}

        role, seed = "ansible/roles/relay_agent_vm", "ansible/roles/relay_agent_vm_build_seed"
        beside = below(role, re.findall(r"\{\{ role_path \}\}/(\.\./[A-Za-z0-9_./-]+)", text(f"{role}/defaults/main.yml")))
        self.assertGreaterEqual(len(beside), 4)
        program = text("scripts/relay-agent-vm-build-guest.sh")
        inside = {rel.rstrip("/") for rel in re.findall(r"\$WORK/ailab/([a-z][A-Za-z0-9_./-]+)", program)}
        self.assertLessEqual({"scripts/relay_agent_guest_units.py", "ansible"}, inside)
        play = re.search(r'-i "\$WORK/inventory" (\S+\.yml)', program)[1]
        roles = {f"ansible/roles/{one['role']}" for one in yaml.safe_load(text(f"ansible/{play}"))[0]["roles"]}
        seeded = below("ansible", re.findall(r'"\{\{ playbook_dir \}\}/([A-Za-z0-9_./-]+)"', text(f"{seed}/defaults/main.yml")))
        self.assertEqual(len(seeded), 2)
        read = beside | (inside - {"ansible", "ansible/roles"}) | roles | seeded | {f"ansible/{play}", seed, "ansible/ansible.cfg"}
        missing = [rel for rel in sorted(read) if not any(rel == own or rel.startswith(own + "/") for own in site.BUILD_FILES)]
        self.assertEqual(missing, [])
        for rel in (*site.BUILD_FILES, *(one.removeprefix(":(exclude)") for one in site.NOT_BUILT)):
            self.assertTrue((ROOT / rel).exists(), rel)
        # Of site.yaml the play takes the one file that the comparison takes too.
        self.assertEqual(set(re.findall(r"relay_agent_vm_site\.([a-z_.]+)", text(f"ansible/{play}"))), {"hub.ca_file"})

    def test_a_variable_of_the_build_is_set_only_where_the_comparison_looks(self):
        """Beside the files of the two roles: in the values of all hosts and in those of a Proxmox host. The play of the hosts gives the seed
        role four, and none of them hides a difference: the first and the second are compared, and the others are the release itself."""
        found = {}
        for path in (ROOT / site.INVENTORY, *sorted((ROOT / "ansible").rglob("*.yml")), *sorted((ROOT / "ansible").rglob("*.yaml"))):
            rel = path.relative_to(ROOT).as_posix()
            if any(rel == own or rel.startswith(own + "/") for own in site.BUILD_FILES):
                continue
            for name, value in re.findall(r"(?m)^[ -]*([a-z0-9_]+): *(.*?)\s*$", path.read_text(encoding="utf-8")):
                if site.ROLE_VARIABLE.fullmatch(name):
                    found.setdefault(rel, {})[name] = value
        nodes = sorted(site._group(ROOT, "pve_nodes"))
        self.assertEqual(found.pop("ansible/relay-agent-host.yml"), {
            "relay_agent_vm_build_seed_state": '"{{ relay_agent_host_want.build_seed }}"',
            "relay_agent_vm_build_seed_storage": '"{{ relay_agent_host_identity.storage.image }}"',
            "relay_agent_vm_build_seed_commit": "\"{{ (relay_agent_host_release | default({})).commit | default('') }}\"",
            "relay_agent_vm_build_seed_release": "\"{{ (relay_agent_host_release | default({})).tag | default('') }}\""})
        self.assertLessEqual(set(found), {site.GROUP_VARS, *(site.HOST_VARS.format(node=node) for node in nodes)})
        own = found[site.HOST_VARS.format(node=yaml.safe_load((ROOT / site.IDENTITY).read_text(encoding="utf-8"))["node"])]
        self.assertIn("relay_agent_host_build_seed_state", own)

    def test_the_hubs_ca_is_a_file_of_this_repository_with_certificates_and_no_key(self):
        text = (ROOT / yaml.safe_load((ROOT / site.INPUTS).read_text(encoding="utf-8"))["hub"]["ca_file"]).read_text(encoding="utf-8")
        self.assertIn("-----BEGIN CERTIFICATE-----", text)
        self.assertNotIn("PRIVATE KEY", text)


class Generate(Tree):
    def test_a_decided_site_is_written_to_every_copy_from_its_one_source(self):
        self.decide()
        git = FakeGit()
        # The two controllers follow another change's files (Controllers below), and the applier's guards the workloads.
        self.assertEqual(sorted(site.render(self.root, git)),
                         sorted(set(site.GENERATED) - set(site.CONTROLLERS) - {site.guards.GUARDS}))
        self.assertEqual(site.stale(self.root, git), ([], []))
        self.assertEqual(site.render(self.root, git), [], "a second render writes nothing")
        identity = yaml.safe_load((self.root / site.IDENTITY).read_text(encoding="utf-8"))
        applier = self.data(site.SITE_VALUES, "relay-agent-iac-site")
        self.assertEqual(applier, {
            "plan_commit": PIN, "signing_key_name": "sample-host-release", "state_may_generate": "true",
            "bootstrap_open_until": "closed", "pve_endpoint": "https://192.0.2.10:8006/", "pve_insecure": "false",
            "pve_api_cidr": "192.0.2.10/32", "pve_ca_certificate": CA, "node_name": identity["node"], "build_pool_id": identity["pools"]["build"],
            "vm_datastore_id": "store-a", "image_datastore_id": "store-b", "template_vmid": "999999901",
            "test_vm_id": "999999902", "image_url": "https://images.example.com/noble.img", "image_sha256": "a" * 64,
            "image_file_name": "noble.qcow2", "apt_snapshot": "none", "source_commit": RELEASE,
            "seed_file_name": f"relay-agent-vm-build-user-data-{TAG}.yaml", "seed_version": TAG, "cores": "4",
            "memory_mib": "8192", "root_disk_gb": "40", "workspace_disk_gb": "20", "protection": "true",
            "test_vm_enabled": "true"})
        self.assertTrue(all(isinstance(value, str) for value in applier.values()))
        self.assertEqual(set(git.asked), {site.PIN_PATHS})
        self.assertEqual(self.data(site.RELEASE_VALUES, "relay-agent-release-site"), {
            "signing_key_name": "sample-host-release", "release_tag_pattern": PATTERN,
            "release_mirror_url": identity["host_pull"]["mirror_url"]})
        self.assertEqual(self.data(site.PROBE_CONFIG, "relay-agent-jobs-config")["pve-ca.crt"], CA)
        jobs = self.data(site.PROBE_CONFIG, "relay-agent-jobs-site")
        self.assertEqual(jobs, {"pve_api_cidr": "192.0.2.10/32", "probe_run": "r0-1", "gate_run": "unset",
                                "gate_image": site.GATE_IMAGE_UNSET})
        settings = json.loads(self.data(site.PROBE_CONFIG, "relay-agent-jobs-config")["jobs.json"])
        env = settings["gate"]["proof_env"]
        others = sorted(set(yaml.safe_load((self.root / site.VNETS).read_text(encoding="utf-8"))["hosts"]) - {identity["node"]})
        self.assertEqual((env["POOL"], env["OTHER_NODES"], env["STORAGE"], env["AGENT_BRIDGE"]),
                         (identity["pools"]["agent"], " ".join(others), "store-a", "vagent3"))
        self.assertEqual(settings["notice"]["guard_hosts_expected"], len(others) + 1)
        # The 403 proof's guest outside the pools: a VM of the node, and no control plane.
        self.assertEqual((env["FOREIGN_VMID"], env["FOREIGN_STORAGES"], env["FOREIGN_VOLUME"]),
                         ("4501", "local-lvm qnap-nfs", "local-lvm:vm-4501-disk-0"))
        (sdn,) = [d for d in yaml.safe_load_all((self.root / site.TERRAFORM_SDN).read_text(encoding="utf-8")) if d]
        (var,) = [v for v in sdn["spec"]["vars"] if v["name"] == "apply_nodes"]
        self.assertEqual(var["value"], [identity["node"]])

    def test_the_applier_site_file_keeps_the_form_the_approval_tool_and_its_tests_rewrite(self):
        self.decide()
        site.render(self.root, FakeGit())
        text = (self.root / site.SITE_VALUES).read_text(encoding="utf-8")
        for key, _ in site.SITE_KEYS:
            if key != "pve_ca_certificate":  # the one value of several lines
                self.assertRegex(text, rf'(?m)^  {key}: ".*"$')
        self.assertNotIn("\r", text)
        self.assertTrue(text.endswith("\n"))

    def test_a_change_of_one_source_makes_every_copy_stale_and_a_hand_edit_is_found(self):
        self.decide()
        git = FakeGit()
        site.render(self.root, git)
        node = yaml.safe_load((self.root / site.IDENTITY).read_text(encoding="utf-8"))["node"]
        self.edit(site.INVENTORY, lambda doc: self.pve_hosts(doc)[node].update(ansible_host="192.0.2.11", relay_agent_lan_address="192.0.2.11"))
        # The address reaches the vars of the three workspaces, so the hash of each committed spec moves too, and the guard of the
        # VM agent's way to Proxmox.
        self.assertEqual(sorted(site.stale(self.root, git)[0]), sorted(
            [site.SITE_VALUES, site.PROBE_CONFIG, *site.TERRAFORM_FILES.values(), *site.TEARDOWNS.values(), site.RELAY_SITE,
             site.guards.AGENT_GUARDS]))
        site.render(self.root, git)
        self.edit(site.INPUTS, lambda doc: doc["release"].update(signing_key="another-key"))
        self.assertEqual(site.stale(self.root, git)[0], [site.SITE_VALUES, site.RELEASE_VALUES], "no plan depends on it")
        site.render(self.root, git)
        self.edit(site.VNETS, lambda doc: [row.update(apply=False) for row in doc["hosts"].values()])
        self.assertEqual(site.stale(self.root, git)[0], [site.TERRAFORM_SDN, site.TEARDOWNS["sdn"]])
        site.render(self.root, git)
        # The certificate reaches the runners and the Jobs from one file, and is no part of a plan.
        self.facts(proxmox_ca_certificate=CA.replace("QUJD", "REVG"))
        self.assertEqual(sorted(site.stale(self.root, git)[0]), sorted([site.SITE_VALUES, site.PROBE_CONFIG]))
        self.facts()
        for rel, old, new in ((site.SITE_VALUES, 'node_name: "', 'node_name: "x'),
                              (site.PROBE_CONFIG, '"guard_hosts_expected": 3', '"guard_hosts_expected": 1'),
                              (site.PROBE_CONFIG, 'probe_run: "r0-1"', 'probe_run: "r0-2"'),
                              (site.PROBE_CONFIG, '  pve-ca.crt: "-', '  pve-ca.crt: "x-'),
                              (site.PROBE_CONFIG, '"guestFileRead": false', '"guestFileRead": true'),
                              (site.RELEASE_VALUES, 'signing_key_name: "', 'signing_key_name: "x'),
                              (site.TAG_RULE, "/^sample-host-", "/^sample-"),
                              (site.TERRAFORM_FILES["relay-agent-pool"], '/spec-sha256: "', '/spec-sha256: "0')):
            path = self.root / rel
            before = path.read_text(encoding="utf-8")
            self.assertIn(old, before, old)
            path.write_bytes(before.replace(old, new).encode("utf-8"))
            self.assertEqual(site.stale(self.root, git)[0], [rel], f"a hand edit of {old!r} is found")
            path.write_bytes(before.encode("utf-8"))
        path = self.root / site.TERRAFORM_SDN
        before = path.read_text(encoding="utf-8")
        path.write_bytes(before.replace("value: []", "value: [ai-node1]").encode("utf-8"))
        self.assertEqual(site.stale(self.root, git)[0], [site.TERRAFORM_SDN])
        path.write_bytes(before.encode("utf-8"))
        self.assertEqual(site.stale(self.root, git), ([], []))

    def test_the_spec_hash_is_the_number_an_approval_names_and_an_approval_does_not_change_it(self):
        self.decide()
        site.render(self.root, FakeGit())
        iac = self.root / site.IAC
        for teardown in (False, True):
            for name, row in site.approval.state(iac, teardown).items():
                docs = site.approval.render(iac, teardown)
                (doc,) = [d for d in docs if d["kind"] == "Terraform" and d["metadata"]["name"] == name]
                live = [d for d in yaml.safe_load(site.approval.overlay_path(iac, name).read_text(encoding="utf-8"))
                        ["patches"] if d["target"]["name"] == name]
                if not teardown or live:
                    self.assertEqual(doc["metadata"]["annotations"][site.approval.SPEC_ANNOTATION], row["sha256"])
        self.edit(site.INPUTS, lambda doc: doc["state_encryption"].update(may_generate=False))
        site.render(self.root, FakeGit())
        site.approval.set_approval("relay-agent-pool", True, iac)
        self.assertEqual(site.approval.problems(iac), [])
        self.assertEqual(site.stale(self.root, FakeGit()), ([], []))

    def test_the_forge_rule_covers_exactly_the_names_a_host_accepts(self):
        self.decide()
        site.render(self.root, FakeGit())
        rule = json.loads((self.root / site.TAG_RULE).read_text(encoding="utf-8"))
        self.assertEqual(set(rule), {"name_pattern", "whitelist_usernames", "whitelist_teams"})
        forge, host = re.compile(rule["name_pattern"].strip("/")), re.compile(PATTERN)
        for tag in ("sample-host-1", "sample-host-120", "sample-host-0", "sample-host-01",
                    "sample-host-7.sig", "xsample-host-7", "sample-host-", "sample-host-9999999999"):
            self.assertEqual(bool(forge.search(tag)), bool(host.search(tag)), tag)
        self.edit(site.IDENTITY, lambda doc: doc["host_pull"].update(tag_pattern=None))
        self.facts(image_release_tag="")
        site.render(self.root, FakeGit())
        self.assertIn(site.TAG_PREFIX_UNSET, (self.root / site.TAG_RULE).read_text(encoding="utf-8"))

    def test_what_the_hosts_have_not_reported_stays_empty_and_the_gate_stays_unset(self):
        self.decide()
        self.facts(**NO_FACTS)
        values, jobs, _, _, _, problems = site.values(self.root, FakeGit())
        self.assertEqual(problems, [])
        self.assertEqual([values[k] for k in ("pve_ca_certificate", "source_commit", "seed_version")], [""] * 3)
        self.assertEqual(values["plan_commit"], PIN, "the pin needs the API's address only")
        self.assertEqual((jobs["gate_run"], jobs["gate_image"]), (site.GATE_RUN_UNSET, site.GATE_IMAGE_UNSET))

    def test_no_value_may_be_null(self):
        for section, rows in INPUTS.items():
            if section in ("version", site.MAY_WAIT):
                continue
            for key in rows:
                self.decide(**{section: {**rows, key: None}})
                found = site.values(self.root, FakeGit())[-1]
                self.assertTrue(any(f"{section}.{key} is null" in line for line in found), (section, key, found))
        inputs = yaml.safe_load((ROOT / site.INPUTS).read_text(encoding="utf-8"))
        nulls = [(s, k) for s, rows in inputs.items() if s not in ("version", site.MAY_WAIT) for k, v in rows.items() if v is None]
        self.assertEqual(nulls, [])

    def test_the_limits_of_the_agents_may_wait_but_have_their_form(self):
        self.decide()
        self.assertEqual((site.values(self.root, FakeGit())[-1], site.not_said(self.root)), ([], list(site.INPUT_SHAPES[site.MAY_WAIT])))
        fine = {"owner": "11111111-1111-4111-8111-111111111111", "starts_for_days": 14, "runs_on_days": 1, "max_lifetime_seconds": 28800,
                "turn_minutes": 120, "max_uses": 40, "max_replacements": 3, "allow_new_bus": True, "max_buses": 20}
        self.decide(agent_policy=fine)
        self.assertEqual((site.values(self.root, FakeGit())[-1], site.not_said(self.root)), ([], []))
        for key, value in (("owner", "somebody"), ("max_uses", 0), ("max_uses", True), ("allow_new_bus", 1), ("starts_for_days", 1),
                           ("starts_for_days", 32), ("max_buses", "20")):
            self.decide(agent_policy={**fine, key: value})
            self.assertTrue(any(f"agent_policy.{key} " in line for line in site.values(self.root, FakeGit())[-1]), (key, value))

    def test_no_commit_and_no_address_is_named_before_the_api_is_decided(self):
        self.decide(proxmox={"insecure": None})
        values, *_, problems = site.values(self.root, FakeGit())
        self.assertEqual((values["plan_commit"], values["pve_endpoint"], values["pve_api_cidr"]), ("", "", ""))
        self.assertTrue(problems)


class RelayFiles(Tree):
    """What relay's own programs are told of this site (relay: deploy/vm-provider-cli/README.md)."""

    def cli(self):
        site.render(self.root, FakeGit())
        return json.loads(self.data(site.PROBE_CONFIG, "relay-agent-gate-config")["cli.json"])

    def test_the_clis_configuration_repeats_the_estates_sources(self):
        self.decide()
        identity = yaml.safe_load((self.root / site.IDENTITY).read_text(encoding="utf-8"))
        cli = self.cli()
        egress = cli.pop("egress")
        self.assertEqual(cli, {
            "version": 1, "siteId": "5c000000-0000-4000-8000-000000000001",
            "size": {"profile": "standard", "minimum": {"milliCpu": 4000, "memoryMiB": 8192, "rootGiB": 40}},
            "proxmox": {
                "origin": "https://192.0.2.10:8006",
                "scope": {"nodes": {identity["node"]: {"template": 999999901}}, "vmidBand": {"min": 9180, "max": 9199},
                          "pool": identity["pools"]["agent"], "storage": "store-a",
                          "features": {"firewallApply": False, "guestFileWrite": True, "guestFileRead": False}},
                "slotWidth": 2, "volumeVmids": {"min": 9194, "max": 9199},
                "profiles": {"standard": {"cores": 4, "memoryMiB": 8192}},
                "firewall": {"bridge": {identity["node"]: "vagent3"}, "group": "relay-agent-egress"}}})
        self.assertEqual(egress.pop("digest"), site.egress_digest(egress))
        self.assertEqual({key: egress[key] for key in ("pins", "internet", "resolvers", "ingress")}, {
            "pins": [{"address": "192.168.2.51", "port": 443, "protocol": "tcp"}],
            "internet": {"allowed": True, "exceptPorts": [25, 465, 587, 853]}, "resolvers": ["198.51.100.1"], "ingress": "deny-all"})

    def relay_site(self):
        site.render(self.root, FakeGit())
        return json.loads((self.root / site.RELAY_SITE).read_text(encoding="utf-8"))

    def test_the_site_input_is_what_the_estate_decides_and_no_more(self):
        """relay: docs/runbooks/vm-agent.md, "The site input file", and what its installer refuses in one."""
        self.decide()
        told, gate = self.relay_site(), self.cli()
        self.assertEqual(told["proxmox"], {
            **gate["proxmox"], "scope": {**gate["proxmox"]["scope"], "vmidBand": {"min": 9100, "max": 9179}},
            "volumeVmids": {"min": 9160, "max": 9179}})
        self.assertEqual({key: told[key] for key in told if key != "proxmox"}, {
            "version": 1, "kind": "relay-vm-agent-site", "namespace": "relay-vm-agent",
            "hub": {"origin": "https://relay.chifor.me", "guestUrl": "https://relay.chifor.me"},
            "site": {"release": {"sizeProfiles": [gate["size"]]},
                     "egress": gate["egress"], "enrolment": "delivered-secret",
                     "workspace": {"sizeGiB": 50}}})  # an agent's, not the test VM's 20
        # The installer writes these itself. The largest workspace is the site's own, and the size the approval's.
        self.assertNotIn("policy", told)
        self.assertEqual(list(told["proxmox"]["profiles"]), [told["site"]["release"]["sizeProfiles"][0]["profile"]])
        self.assertNotIn("templates", told["proxmox"]["profiles"]["standard"])

    def test_the_committed_site_input_is_of_this_estate(self):
        told = json.loads((ROOT / site.RELAY_SITE).read_text(encoding="utf-8"))
        self.assertEqual("templateDisks" in told["proxmox"], site.cache_disk(ROOT))
        self.assertEqual(told["site"]["workspace"], {"sizeGiB": 10}, "the guest reads it whole first, and the site's approval holds it")
        for file in ("rbac.yaml", "networkpolicy.yaml"):
            text = (ROOT / "kubernetes/apps/relay-agent-pairing" / file).read_text(encoding="utf-8")
            if "relay-vm-agent" in text:
                self.assertIn(f"namespace: {told['namespace']}", text)
        relay = (ROOT / "kubernetes/apps/apps/relay/relay.yaml").read_text(encoding="utf-8")
        self.assertIn(told["hub"]["guestUrl"], relay)

    def test_it_says_of_the_network_what_the_hosts_table_does(self):
        table = (ROOT / "ansible/roles/relay_agent_outer_filter/files/generated/relay-agent-outer.nft").read_text(encoding="utf-8")
        denied = re.search(r"set hard_deny \{.*?elements = \{([^}]*)\}", table, re.S)[1].replace(" ", "").split(",")
        egress = site.relay_egress(ROOT, "10.66.1.1")
        self.assertEqual(sorted(item.strip() for item in denied), egress["denied"])
        for pin in egress["pins"]:
            self.assertRegex(table, rf'ip daddr {re.escape(pin["address"])} {pin["protocol"]} dport {pin["port"]} ')
        dropped = set(re.findall(r"^\t\t(tcp|udp) dport (\d+) counter goto drop_logged$", table, re.M))
        self.assertEqual(dropped, {(proto, str(port)) for proto in ("tcp", "udp") for port in [*egress["internet"]["exceptPorts"], 53]})

    def test_the_digest_is_relays(self):
        # relay: deploy/vm-provider-cli/cli.example.json, which its own tests hold.
        example = {"pins": [], "denied": ["10.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16"], "internet": {"allowed": True, "exceptPorts": [25]}, "resolvers": ["192.0.2.53"], "ingress": "deny-all",
                   "digest": "ea36f966888430cb703c2c5f139d62f1e325a387cfedec23d3e632fd084c9bfe"}
        self.assertEqual(site.egress_digest(example), example["digest"])
        self.assertEqual(site.egress_digest({**example, "denied": example["denied"][::-1]}), example["digest"], "a set")

    def test_the_disk_of_the_cache_is_named_when_the_template_has_one(self):
        self.decide()
        self.assertNotIn("templateDisks", self.cli()["proxmox"])
        variables = self.root / site.TEMPLATE_VARIABLES
        text = variables.read_text(encoding="utf-8")
        head, block = text.split('variable "cache_disk_gb" {')
        variables.write_text(head + 'variable "cache_disk_gb" {' + block.replace("default     = null", "default     = 30", 1), encoding="utf-8")
        self.assertEqual(self.cli()["proxmox"]["templateDisks"], ["scsi2"])
        self.assertEqual(self.relay_site()["proxmox"]["templateDisks"], ["scsi2"])
        applied = self.root / site.TERRAFORM_FILES["relay-agent-template"]
        applied.write_text(applied.read_text(encoding="utf-8").replace(
            "    - { name: cores,", "    - { name: cache_disk_gb, value: null }\n    - { name: cores,"), encoding="utf-8")
        self.assertNotIn("templateDisks", self.cli()["proxmox"], "the applier's own word counts")

    def test_the_gate_and_the_agents_share_no_vmid(self):
        for change in ({"agent_holders_from": 9180}, {"gate_from": 9150}, {"gate_holders_from": 9200}, {"gate_from": 9192},
                       {"agent_holders_from": 9101}, {"gate_holders_from": 9199}):
            with self.subTest(change):
                self.decide(relay={**INPUTS["relay"], **change})
                problems = site.values(self.root, FakeGit())[-1]
                self.assertTrue([line for line in problems if "relay:" in line], problems)

    def test_the_gates_site_id_is_not_the_id_of_a_site(self):
        committed = yaml.safe_load((ROOT / site.INPUTS).read_text(encoding="utf-8"))["relay"]["gate_site_id"]
        found = subprocess.run([GIT, "-C", str(ROOT), "grep", "-l", committed], capture_output=True, text=True, timeout=60) if GIT else None
        if found is not None and found.returncode == 0:
            self.assertEqual(set(found.stdout.split()), {site.INPUTS, site.PROBE_CONFIG})
            self.assertNotIn(committed, (ROOT / site.RELAY_SITE).read_text(encoding="utf-8"))


class Refusals(Tree):
    def problems(self, git=None, **sections):
        self.decide(**sections)
        return site.values(self.root, git or FakeGit())[-1]

    def test_a_tag_that_is_not_a_release_or_not_in_the_clone_is_refused(self):
        self.decide()
        self.facts(image_release_tag="v1.2.3")
        found = site.values(self.root, FakeGit())[-1]
        self.assertTrue(any("does not match host_pull.tag_pattern" in line for line in found), found)
        before = (self.root / site.SITE_VALUES).read_bytes()
        found = self.problems(git=FakeGit(tags={}))
        self.assertTrue(any("is not in this clone" in line for line in found), found)
        with self.assertRaises(site.Problem):
            site.render(self.root, FakeGit(tags={}))
        self.assertEqual((self.root / site.SITE_VALUES).read_bytes(), before, "nothing was written")

    def test_a_release_cannot_be_named_while_no_pattern_is_decided(self):
        self.decide()
        self.edit(site.IDENTITY, lambda doc: doc["host_pull"].update(tag_pattern=None))
        self.assertTrue(any("tag_pattern" in line for line in site.values(self.root, FakeGit())[-1]))

    def test_a_tag_pattern_the_forge_rule_cannot_repeat_is_refused(self):
        for bad in ("^sample-host-([0-9]+)$", "sample-host-([1-9][0-9]*)", "^(a|b)-([1-9][0-9]*)$", "^([1-9][0-9]*)$"):
            self.decide()
            self.edit(site.IDENTITY, lambda doc, bad=bad: doc["host_pull"].update(tag_pattern=bad))
            self.assertTrue(any("protected-tag rule" in line for line in site.values(self.root, FakeGit())[-1]), bad)

    def test_a_shallow_clone_is_refused_not_guessed(self):
        found = self.problems(git=FakeGit(shallow=True))
        self.assertTrue(any("shallow" in line for line in found), found)
        self.assertEqual(site.main(["check"], root=self.root), 1)

    def test_malformed_inputs_are_named(self):
        for section, key, bad in (("proxmox", "insecure", "false"),
                                  ("release", "signing_key", "../sys/raw"), ("release", "signing_key", "Key"),
                                  ("image", "sha256", "A" * 64), ("image", "apt_snapshot", "2026-12-24"), ("template", "cores", True),
                                  ("template", "cores", "4"), ("test_vm", "vmid", 1000),
                                  ("hub", "ca_file", "/etc/ssl/ca.crt"), ("hub", "ca_file", "kubernetes/../secrets/ca.crt"),
                                  ("runs", "gate_image", "registry.example.com/cli:latest"),
                                  ("bootstrap_login", "open_until", "open"), ("bootstrap_login", "open_until", "2027-02-28"),
                                  ("bootstrap_login", "open_until", "2027-02-29T01:00:00Z")):  # no such day in 2027
            with self.subTest(section=section, key=key, bad=bad):
                found = self.problems(**{section: {**INPUTS[section], key: bad}})
                self.assertTrue(any(f"{section}.{key}" in line for line in found), found)
        self.assertEqual(self.problems(bootstrap_login={"open_until": "2028-02-29T01:00:00Z"}), [])

    def test_a_time_of_the_snapshot_archive_is_one_that_was_and_is_later_than_the_ubuntu_image(self):
        """The archive says nothing of either: it answers a time that is still to come with the newest state."""
        dated = {**INPUTS["image"], "url": "https://cloud-images.ubuntu.com/releases/noble/release-20260213/noble.img"}
        form = "%Y%m%dT%H%M%SZ"
        now = datetime.datetime.now(datetime.timezone.utc)
        for wrong, word in (("20260213T235959Z", "is not later than the day of the Ubuntu image, 2026-02-13"),
                            ("20250301T000000Z", "is not later than the day of the Ubuntu image, 2026-02-13"),
                            ("20260230T000000Z", "is a time that no calendar has"), ("20260214T240000Z", "is a time that no calendar has"),
                            ((now + datetime.timedelta(hours=1)).strftime(form), "is still to come")):
            with self.subTest(wrong):
                (said,) = self.problems(image={**dated, "apt_snapshot": wrong})
                self.assertIn(f"image.apt_snapshot {word}", said)
        for right in ("none", "20260214T000000Z", (now - datetime.timedelta(minutes=1)).strftime(form)):
            with self.subTest(right):
                self.assertEqual(self.problems(image={**dated, "apt_snapshot": right}), [])
                self.assertEqual(site.values(self.root, FakeGit())[0]["apt_snapshot"], right)

    def test_host_facts_that_are_not_of_their_form_are_refused(self):
        self.decide()
        path = self.root / site.HOST_FACTS
        text = path.read_text(encoding="utf-8")
        for old, new in (("QUJD", "not base64!"), ('"192.0.2.0/25"', '"192.0.2.1/25"'), (f'"{TAG}"', '"-rf"'),
                         ("version: 1", "version: 2"), ("captured_at:", "seen_at:")):
            self.assertIn(old, text)
            path.write_bytes(text.replace(old, new).encode("utf-8"))
            with self.assertRaises(site.Problem, msg=new):
                site.values(self.root, FakeGit())

    def test_an_unknown_or_missing_key_is_refused(self):
        self.decide()
        self.edit(site.INPUTS, lambda doc: doc["image"].update(source_commit="b" * 40))
        with self.assertRaises(site.Problem):
            site.values(self.root, FakeGit())
        self.assertEqual(site.main(["check", "--no-git"], root=self.root), 1)

    def test_a_seed_storage_in_host_vars_that_is_not_the_identitys_is_refused(self):
        self.decide()
        node = yaml.safe_load((self.root / site.IDENTITY).read_text(encoding="utf-8"))["node"]
        path = self.root / site.HOST_VARS.format(node=node)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("relay_agent_vm_build_seed_storage: store-b\nrelay_agent_vm_build_seed_snippet_prefix: seed\n",
                        encoding="utf-8")
        values, *_, problems = site.values(self.root, FakeGit())
        self.assertEqual((values["seed_file_name"], problems), (f"seed-{TAG}.yaml", []))
        self.facts(image_release_tag="")
        self.assertEqual(site.values(self.root, FakeGit())[0]["seed_file_name"], "", "no release is named yet")
        self.facts(image_release_tag=TAG)
        path.write_text("relay_agent_vm_build_seed_storage: local\n", encoding="utf-8")
        self.assertTrue(any("relay_agent_vm_build_seed_storage" in line for line in site.values(self.root, FakeGit())[-1]))

    def test_an_inventory_without_an_address_for_a_host_is_refused(self):
        self.decide()
        node = yaml.safe_load((self.root / site.IDENTITY).read_text(encoding="utf-8"))["node"]
        for wrong in ({"relay_agent_lan_address": "a-name"}, {"relay_agent_lan_address": None}, {"ansible_host": "a-name"}, {"ansible_host": None}):
            before = (self.root / site.INVENTORY).read_bytes()
            self.edit(site.INVENTORY, lambda doc: self.pve_hosts(doc)[node].update(wrong))
            with self.subTest(wrong), self.assertRaisesRegex(site.Problem, f"{next(iter(wrong))} of {node} is "):
                site.values(self.root, FakeGit())
            (self.root / site.INVENTORY).write_bytes(before)

    def test_a_host_has_one_address_and_everything_follows_it(self):
        """The one at which it is reached (`ansible_host`) is the one that the hosts' packet table has for it (the key)."""
        self.decide()
        site.render(self.root, FakeGit())
        node = yaml.safe_load((self.root / site.IDENTITY).read_text(encoding="utf-8"))["node"]
        committed = (self.root / site.INVENTORY).read_bytes()

        def says(**values):
            (self.root / site.INVENTORY).write_bytes(committed)
            self.edit(site.INVENTORY, lambda doc: self.pve_hosts(doc)[node].update(values))

        def counted():
            settings = json.loads(self.data(site.PROBE_CONFIG, "relay-agent-jobs-config")["jobs.json"])["outer"]["counted"]
            return {tuple(row["rules"]): row["packets"] for row in settings}

        says(ansible_host="192.168.2.4", relay_agent_lan_address="192.168.2.4")
        site.render(self.root, FakeGit())
        self.assertEqual(self.data(site.SITE_VALUES, "relay-agent-iac-site")["pve_api_cidr"], "192.168.2.4/32")
        before = counted()
        for other in ("192.168.0.4", "192.168.2.5", "192.0.2.4"):  # the first has the same last number
            for reached, key in ((other, "192.168.2.4"), ("192.168.2.4", other)):
                says(ansible_host=reached, relay_agent_lan_address=key)
                words = f"ansible_host of {node} is '{reached}', and its relay_agent_lan_address is {key}"
                with self.subTest(words), self.assertRaisesRegex(site.Problem, words):
                    site.stale(self.root, FakeGit())
        says(ansible_host="192.0.2.4", relay_agent_lan_address="192.0.2.4")
        self.assertNotEqual(site.stale(self.root, FakeGit())[0], [], "everything that has the host's address is made anew")
        site.render(self.root, FakeGit())
        self.assertEqual(site.stale(self.root, FakeGit()), ([], []))
        self.assertEqual(self.data(site.SITE_VALUES, "relay-agent-iac-site")["pve_api_cidr"], "192.0.2.4/32")
        self.assertEqual({rules for rules in before if before[rules] != counted()[rules]},
                         {rules for rules in before if rules[0].startswith("input_from_agent") or any("@hard_deny" in rule for rule in rules)})

    def test_the_registry_has_one_address_as_a_host_has(self):
        self.decide()
        site.render(self.root, FakeGit())
        committed = (self.root / site.INVENTORY).read_bytes()

        def says(**values):
            """The registry's row of the committed inventory, with these values."""
            (self.root / site.INVENTORY).write_bytes(committed)
            self.edit(site.INVENTORY, lambda doc: self.pve_hosts(doc, "registry")["ai-registry"].update(values))

        def tried():
            return json.loads(self.data(site.PROBE_CONFIG, "relay-agent-jobs-config")["probe-network.json"])["network"]["denyLive"]

        says(ansible_host="192.168.2.36", relay_agent_lan_address="192.168.2.36")
        self.assertEqual(site.stale(self.root, FakeGit()), ([], []))
        self.assertIn("192.168.2.36:443", tried())
        for wrong in ({"ansible_host": "192.168.0.36"}, {"ansible_host": "192.168.2.37"}, {"relay_agent_lan_address": "192.168.0.36"},
                      {"relay_agent_lan_address": "a-name"}, {"relay_agent_lan_address": None}):
            says(**wrong)
            with self.subTest(wrong), self.assertRaisesRegex(site.Problem, "(relay_agent_lan_address|ansible_host) of ai-registry is "):
                site.stale(self.root, FakeGit())

    def test_missing_markers_are_refused(self):
        self.decide()
        path = self.root / site.PROBE_CONFIG
        path.write_bytes(path.read_text(encoding="utf-8").replace(site.END + "\n", "").encode("utf-8"))
        with self.assertRaises(site.Problem):
            site.generated(self.root, FakeGit())

    def test_without_git_the_two_commits_are_taken_as_committed_and_everything_else_is_checked(self):
        self.decide()
        site.render(self.root, FakeGit())
        self.assertEqual(site.stale(self.root, None), ([], []))
        self.edit(site.INPUTS, lambda doc: doc["template"].update(cores=8))
        self.assertEqual(site.stale(self.root, None),
                         ([site.SITE_VALUES, site.PROBE_CONFIG, site.TERRAFORM_FILES["relay-agent-template"], site.RELAY_SITE], []))


class Controllers(Tree):
    """The two controller files are the reviewed controller of another change, once per pair of namespaces."""

    REVIEWED = {
        "rbac.yaml": {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding",
                      "metadata": {"name": "tofu-controller", "namespace": "tofu-controller-proof"},
                      "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "tofu-controller"},
                      "subjects": [{"kind": "ServiceAccount", "name": "tofu-controller", "namespace": "tofu-controller"}]},
        "admission.yaml": {"apiVersion": "admissionregistration.k8s.io/v1", "kind": "ValidatingAdmissionPolicy",
                           "metadata": {"name": "tofu-controller-proof-creates"},
                           "spec": {"validations": [{"expression": "x in ['tfstate-default-noop-proof']"}]}},
        "networkpolicy.yaml": {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
                               "metadata": {"name": "default-deny", "namespace": "tofu-controller"},
                               "spec": {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]}},
        "helmrelease.yaml": {"apiVersion": "helm.toolkit.fluxcd.io/v2", "kind": "HelmRelease",
                             "metadata": {"name": "tofu-controller", "namespace": "tofu-controller"},
                             "spec": {"install": {"crds": "CreateReplace"}, "upgrade": {"crds": "CreateReplace"},
                                      "values": {name: {"repository": f"registry.example/{name}", "tag": "v9@sha256:" + digit * 64}
                                                 for name, digit in (("image", "a"), ("other", "b"))}}},
    }

    REVIEWED["helmrelease.yaml"]["spec"]["values"]["runner"] = {"image": REVIEWED["helmrelease.yaml"]["spec"]["values"].pop("other")}

    def test_a_gate_is_not_rendered_before_the_hosts_ca_is_known(self):
        self.facts(image_release_tag="")
        self.edit(site.INPUTS, lambda doc: doc["runs"].update(gate="r1-7", gate_image="registry.example/cli@sha256:" + "c" * 64))
        self.assertFalse([line for line in site.stale(self.root, FakeGit())[1] if "gate_image" in line])
        self.facts(proxmox_ca_certificate="")
        (said,) = [line for line in site.stale(self.root, FakeGit())[1] if "gate_image" in line]
        self.assertIn("proxmox_ca_certificate of kubernetes/infra/relay-agent-identity/host-facts.yaml is empty", said)

    def test_the_guards_know_a_new_image_of_the_controller_and_a_new_workload_run(self):
        """What the admission guards admit follows the manifests in the same render (scripts/relay_agent_guards.py)."""
        self.facts(image_release_tag="")
        self.reviewed()
        self.edit(site.INPUTS, lambda doc: doc["runs"].update(gate="r1-7", gate_image="registry.example/cli@sha256:" + "c" * 64))
        path = self.root / "kubernetes/apps/relay-agent-jobs/change-notice-cronjob.yaml"
        old = re.search(r"python:3[^@\s]*@sha256:[0-9a-f]{64}", path.read_text(encoding="utf-8"))[0]
        path.write_text(path.read_text(encoding="utf-8").replace(old, "python:9@sha256:" + "d" * 64), encoding="utf-8")
        self.assertIn(site.guards.GUARDS, site.stale(self.root, FakeGit())[0])
        site.render(self.root, FakeGit())
        names, known = site.guards.table(lambda rel: (self.root / rel).read_text(encoding="utf-8"))
        text = (self.root / site.guards.GUARDS).read_text(encoding="utf-8")
        self.assertEqual(names["relay-agent-gate"], ["relay-agent-vm-gate-r1-r1-7"])
        for image in ("registry.example/image:v9@sha256:" + "a" * 64, "registry.example/other:v9@sha256:" + "b" * 64,
                      "registry.example/cli@sha256:" + "c" * 64, "python:9@sha256:" + "d" * 64):
            self.assertIn(image + "'", text)
        self.assertIn("mirror.gcr.io/library/python:9@sha256:" + "d" * 64, known["relay-agent-vm"]["relay-agent-change-notice"])

    def reviewed(self):
        for name, doc in self.REVIEWED.items():
            path = self.root / site.CONTROLLER / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(yaml.safe_dump(doc), encoding="utf-8")

    def test_they_are_rendered_from_it_with_another_namespace_and_no_crds(self):
        self.reviewed()
        self.assertLessEqual(set(site.CONTROLLERS), set(site.stale(self.root, FakeGit())[0]))
        site.render(self.root, FakeGit())
        for rel, namespace in site.CONTROLLERS.items():
            docs = [d for d in yaml.safe_load_all((self.root / rel).read_text(encoding="utf-8")) if d]
            binding, policy, deny, release = docs
            own = f"{namespace}-controller"
            self.assertEqual([d["metadata"].get("namespace") for d in docs], [namespace, None, own, own])
            self.assertEqual(binding["subjects"][0]["namespace"], own)
            self.assertEqual(policy["metadata"]["name"], f"{namespace}-creates")
            names = [n for n in site.approval.WORKSPACES if f"relay-agent-{site.approval.unit_of(n)}" == namespace]
            self.assertEqual(policy["spec"]["validations"][0]["expression"],
                             "x in [" + ", ".join(f"'tfstate-default-{n}'" for n in names) + "]")
            self.assertEqual((release["spec"]["install"]["crds"], release["spec"]["upgrade"]["crds"]), ("Skip", "Skip"))

    def test_the_admission_rule_stays_as_long_as_its_namespace(self):
        """`prune` of the two kinds is the word of the namespace: stage 4 of the teardown changes namespaces.yaml, and the render the rest."""
        self.reviewed()
        doc = {**self.REVIEWED["admission.yaml"], "kind": "ValidatingAdmissionPolicyBinding", "spec": {"policyName": "tofu-controller-proof-creates"}}
        rule = self.root / site.CONTROLLER / "admission.yaml"
        rule.write_text(yaml.safe_dump_all([self.REVIEWED["admission.yaml"], doc]), encoding="utf-8")
        path = self.root / site.NAMESPACES
        before = re.sub(rf"{re.escape(site.PRUNE)}: \w+", f"{site.PRUNE}: disabled", path.read_text(encoding="utf-8"))  # at any stage
        self.assertEqual(before.count(f"{site.PRUNE}: disabled"), 2)
        for word in ("disabled", "enabled"):
            path.write_text(before.replace(f"{site.PRUNE}: disabled", f"{site.PRUNE}: {word}"), encoding="utf-8")
            site.render(self.root, FakeGit())
            for rel in site.CONTROLLERS:
                docs = [d for d in yaml.safe_load_all((self.root / rel).read_text(encoding="utf-8")) if d]
                self.assertEqual({d["kind"]: d["metadata"]["annotations"] for d in docs if d["metadata"].get("annotations")},
                                 {kind: {site.PRUNE: word} for kind in ("ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding")}, rel)
        for title, text in (("no word", before.replace(f"    {site.PRUNE}: disabled\n", "    other: word\n")),
                            ("another word", before.replace(f"{site.PRUNE}: disabled", f"{site.PRUNE}: Disabled")),
                            ("no namespace", before.replace("  name: relay-agent-vm\n", "  name: relay-agent-other\n"))):
            path.write_text(text, encoding="utf-8")
            with self.subTest(title), self.assertRaisesRegex(site.Problem, "neither disabled nor enabled"):
                site.render(self.root, FakeGit())

    def test_the_runner_of_an_instance_has_no_dns_of_its_own(self):
        """An allowance of port 53 without names opens every name again (kubernetes/apps/relay-agent-iac/networkpolicy.yaml)."""
        rules = [{"to": [{"podSelector": {}}], "ports": [{"port": 53, "protocol": p} for p in ("UDP", "TCP")]},
                 {"to": [{"podSelector": {}}], "ports": [{"port": 443, "protocol": "TCP"}]}]
        for name, left in (("tf-runner", rules[1:]), ("tofu-controller", rules)):
            doc = {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy", "spec": {"egress": rules},
                   "metadata": {"name": name, "namespace": "tofu-controller-proof"}}
            made, = [d for d in yaml.safe_load_all(site.controller_text([doc], "relay-agent-vm")) if d]
            self.assertEqual(made["spec"]["egress"], left, name)

    def test_a_unit_does_not_run_from_a_controller_nobody_reviewed(self):
        unit = self.root / site.FLUX_UNITS[0]
        unit.write_bytes(unit.read_bytes().replace(b"suspend: true", b"suspend: false"))
        self.assertTrue(any(site.CONTROLLER in line for line in site.stale(self.root, FakeGit())[1]))
        self.reviewed()
        site.render(self.root, FakeGit())
        self.assertEqual(site.stale(self.root, FakeGit()), ([], []))


class ThePatch(unittest.TestCase):
    """What CI's job prints when a file is stale. test_relay_agent_ci_workflows.py runs its own step and the command of the runbook."""

    def test_it_comes_out_of_the_log_whole_or_not_at_all(self):
        patch = "".join(f"+{hashlib.sha256(bytes([number])).hexdigest()}\n" for number in range(99)).encode("ascii")
        packed = gzip.compress(patch).hex()
        rows = [packed[at:at + 160] for at in range(0, len(packed), 160)]
        total = hashlib.sha256(patch).hexdigest()
        begin = f"----- BEGIN PATCH: {len(rows)} rows, sha256 {total} -----"
        # The runner prints the text of the step before it runs it.
        whole = ['  echo "----- BEGIN PATCH: ${ROWS} rows, sha256 ${SUM%% *} -----"', begin, *rows, "----- END PATCH -----", "Cleaning", "Job failed"]
        self.assertEqual(site.patch_of("\n".join(whole)), patch)
        self.assertEqual(site.patch_of("\r\n".join(f"2027-01-01T18:32:30.7410547Z {line}" for line in whole)), patch)
        self.assertEqual(site.patch_of("\n".join([*whole[:4], "  a line of the runner", *whole[4:-3]])), patch, "the sum decides, not the last line")
        for what, lines, said in (
                ("the last row", whole[:len(rows) + 1], f"{len(rows) - 1} of {len(rows)} rows"), ("a row", whole[:3] + whole[4:], "NOT WHOLE"),
                ("the order", [*whole[:2], rows[1], rows[0], *whole[4:]], "NOT WHOLE"), ("every row", whole[:2], f"0 of {len(rows)} rows"),
                ("a word", [*whole[:2], rows[0][:9] + "***" + rows[0][11:], *whole[3:]], "NOT WHOLE"),
                ("the sum", [whole[0], begin.replace(begin[-20:], "0" * 14 + " -----"), *whole[2:]], "NOT WHOLE"),
                ("its first line", [whole[0], begin[:-30], *whole[2:]], "begins the patch in this log is NOT WHOLE"),
                ("no patch", ["a line of the step"], "0 lines that begin a patch"), ("two", whole + whole, "2 lines that begin a patch"),
                # A whole attempt, and a second one that is not: the first is not what this run ended with.
                ("a second, cut", [*whole, begin[:-30]], "2 lines that begin a patch"), ("a second, cut early", [*whole, begin[:18]], "2 lines"),
                ("a second, with a sum that is none", [*whole, begin.replace(total, total.upper()), *rows], "2 lines that begin a patch")):
            with self.subTest(what=what), self.assertRaisesRegex(site.Problem, said):
                site.patch_of("\n".join(lines))

    @staticmethod
    def log_of(patch, packed):
        digits = packed.hex()
        rows = [digits[at:at + site.ROW] for at in range(0, len(digits), site.ROW)]
        return "\n".join([f"----- BEGIN PATCH: {len(rows)} rows, sha256 {hashlib.sha256(patch).hexdigest()} -----", *rows, "----- END PATCH -----", ""])

    def command(self, log):
        """The command of the runbook, on a log of these bytes: its exit, and what it prints on both."""
        with tempfile.TemporaryDirectory() as tmp:
            pathlib.Path(tmp, "job.log").write_bytes(log)
            done = subprocess.run([sys.executable, "-B", site.__file__, "patch", f"{tmp}/job.log"], capture_output=True, timeout=60)
        return done.returncode, done.stdout, done.stderr.decode("utf-8")

    def test_a_log_of_any_size_is_not_read(self):
        """It is refused and not cut, so a second attempt at its end is found as before."""
        patch = b"+a line\n" * 9
        one = self.log_of(patch, gzip.compress(patch)).encode("ascii")
        for what, log, wanted, said in (
                ("the longest", one + b"x" * (site.LONGEST_LOG - len(one)), (0, patch), ""),
                ("a byte more", one + b"x" * (site.LONGEST_LOG + 1 - len(one)), (1, b""), "this log is larger than 16 MiB"),
                ("the longest, with a second attempt", one + b"x" * (site.LONGEST_LOG - 2 * len(one) - 1) + b"\n" + one, (1, b""), "2 lines that begin")):
            with self.subTest(what=what):
                code, out, err = self.command(log)
                self.assertEqual((code, out), wanted, err)
                self.assertIn(said, err)
        asked = []

        class Log(io.BytesIO):
            """It keeps what it was asked for: a limit that only looks at the result has read everything by then."""
            def read(self, most=-1):
                asked.append(most)
                return super().read(most)

        with mock.patch.object(site.pathlib.Path, "open", lambda path, mode: Log(one)):
            self.assertEqual(site.patch_of(site.log_at("job.log")), patch)
        self.assertEqual(asked, [site.LONGEST_LOG + 1])

    def test_no_row_and_no_number_of_rows_is_larger_than_the_job_prints(self):
        """Each of the two is a whole patch with the right sum, so nothing but its limit refuses it."""
        patch = random.Random(1).randbytes(1000)
        first, second, *others = self.log_of(patch, gzip.compress(patch)).splitlines()
        joined = "\n".join([first.replace(f" {len(others)} rows", f" {len(others) - 1} rows"), second + others[0], *others[1:], ""])
        self.assertNotIn(first, joined)
        big = random.Random(1).randbytes(site.ROWS * site.ROW // 2)
        for what, log, said in (("a row", joined, "one of its rows is longer than the 160 digits that the job prints"),
                                ("the rows", self.log_of(big, gzip.compress(big)), f"none of this job has more than {site.ROWS}")):
            with self.subTest(what=what):
                code, out, err = self.command(log.encode("ascii"))
                self.assertEqual((code, out), (1, b""), err)
                self.assertIn(said, err)
        small = big[:-4096]
        self.assertEqual(self.command(self.log_of(small, gzip.compress(small)).encode("ascii")), (0, small, ""))

    def test_the_end_of_the_gzip_counts_beside_the_sum(self):
        """Without its last eight bytes all of the patch comes out, and the sum is right: and the log has still lost something."""
        patch = b"+a line\n" * 9
        self.assertEqual(site.patch_of(self.log_of(patch, gzip.compress(patch))), patch)
        self.assertEqual(zlib.decompressobj(wbits=31).decompress(gzip.compress(patch)[:-8]), patch)
        with self.assertRaisesRegex(site.Problem, "NOT WHOLE"):
            site.patch_of(self.log_of(patch, gzip.compress(patch)[:-8]))

    def test_an_empty_patch_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            pathlib.Path(tmp, "job.log").write_text(self.log_of(b"", gzip.compress(b"")), encoding="utf-8")
            done = subprocess.run([sys.executable, "-B", site.__file__, "patch", f"{tmp}/job.log"], capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stdout), (1, ""), done.stderr)
        self.assertIn("the patch in this log is empty", done.stderr)

    def test_a_few_rows_do_not_become_any_size(self):
        given = []

        class Unpack:
            """zlib's own, and it keeps what it was asked for: a limit that only looks at the result has unpacked everything by then."""
            def __init__(self, **kind):
                self.real = made(**kind)

            def decompress(self, packed, most=0):
                given.append(most)
                return self.real.decompress(packed, most)

            @property
            def eof(self):
                return self.real.eof

        made = zlib.decompressobj
        for size in (site.LARGEST, site.LARGEST + 1):
            patch = bytes(size)
            packed = gzip.compress(patch)
            self.assertLess(len(packed), 25_000)
            with mock.patch.object(site.zlib, "decompressobj", Unpack):
                if size == site.LARGEST:
                    self.assertEqual(hashlib.sha256(site.patch_of(self.log_of(patch, packed))).hexdigest(), hashlib.sha256(patch).hexdigest())
                else:
                    with self.assertRaisesRegex(site.Problem, "larger than 16 MiB"):
                        site.patch_of(self.log_of(patch, packed))
        self.assertEqual(given, [site.LARGEST + 1] * 2)


@unittest.skipUnless(GIT, "git is not installed")
class RealGit(Tree):
    """The same questions, answered by a repository made here. Nothing is fetched."""

    def git(self, *args):
        done = subprocess.run([GIT, "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", "-c", "core.autocrlf=false",
                               *args], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def setUp(self):
        super().setUp()
        self.module = self.root / "kubernetes/infra/relay-agent-sdn/main.tf"
        self.module.write_text("# module\n", encoding="utf-8")
        self.git("init", "-q", "-b", "main")
        self.decide()
        # What a request for another Ubuntu image compares beside the files of the two roles.
        self.host = site.HOST_VARS.format(node=yaml.safe_load((self.root / site.IDENTITY).read_text(encoding="utf-8"))["node"])
        for rel in (site.GROUP_VARS, self.host):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_text("sample: 1\n", encoding="utf-8")
        self.first = self.commit("the decisions")
        self.git("tag", TAG)

    def pin(self):
        return self.data(site.SITE_VALUES, "relay-agent-iac-site")["plan_commit"]

    def check(self):
        return site.main(["check"], root=self.root)

    def test_the_pin_is_the_last_commit_of_main_that_changed_what_is_planned(self):
        real = site.Git(self.root)
        self.assertEqual(real.pin(site.PIN_PATHS, ""), self.first)
        # The commit that records the pin does not move it; neither does site.yaml.
        site.render(self.root, real)
        self.commit("generated")
        self.edit(site.INPUTS, lambda doc: doc["runs"].update(probe="r0-2"))
        site.render(self.root, real)
        self.commit("another probe run")
        self.assertEqual(real.pin(site.PIN_PATHS, self.pin()), self.first)
        self.assertEqual((site.stale(self.root, real), self.check()), (([], []), 0))
        # A module change on main leaves the pin behind: said, accepted, and rendered by the next run.
        self.module.write_text("# module, changed\n", encoding="utf-8")
        second = self.commit("module change")
        self.assertEqual(site.behind(self.root, real), second)
        self.assertEqual(self.check(), 0)
        site.render(self.root, real)
        self.assertEqual((self.pin(), self.data(site.SITE_VALUES, "relay-agent-iac-site")["source_commit"]),
                         (second, self.first))
        self.assertIsNone(site.behind(self.root, real))

    def test_behind_hides_nothing_else(self):
        site.render(self.root, site.Git(self.root))
        self.commit("generated")
        self.module.write_text("# module, changed\n", encoding="utf-8")
        self.commit("module change")
        self.edit(site.INPUTS, lambda doc: doc["template"].update(cores=8))
        self.assertIsNone(site.behind(self.root, site.Git(self.root)))
        self.assertEqual(self.check(), 1)
        self.edit(site.INPUTS, lambda doc: doc["template"].update(cores=4))
        path = self.root / site.SITE_VALUES
        path.write_bytes(path.read_bytes().replace(self.first.encode(), b"e" * 40, 1))
        self.assertEqual(self.check(), 1, "a pin that was never one of main is not `behind`")

    def test_the_passphrase_generation_closes_one_way(self):
        """ADR 0052: after a `false`, `true` is refused for good, however it comes back."""
        real = site.Git(self.root)

        def say(word, message):
            self.edit(site.INPUTS, lambda doc: doc["state_encryption"].update(may_generate=word))
            site.render(self.root, real)
            return self.commit(message)

        def refused():
            differ, problems = site.stale(self.root, real)
            with self.assertRaises(site.Problem):
                site.render(self.root, real)
            self.assertEqual(self.check(), 1)
            return any("may_generate was false before" in line for line in problems)

        site.render(self.root, real)
        self.commit("generated")
        self.assertEqual(self.check(), 0, "open, and never closed")
        self.git("checkout", "-q", "-b", "owner")
        say(False, "recoverable")
        self.assertEqual(self.check(), 0)
        self.edit(site.INPUTS, lambda doc: doc["state_encryption"].update(may_generate=True))
        self.assertTrue(refused(), "an edit that is not committed yet")
        self.git("checkout", "-q", "--", ".")
        self.git("revert", "--no-edit", "HEAD")
        self.assertTrue(refused(), "a revert of the whole commit")
        self.git("checkout", "-q", "main")
        self.assertEqual(self.check(), 0, "main never said false")
        self.git("merge", "-q", "--no-ff", "-m", "merge", "owner~1")
        self.assertEqual(self.check(), 0)
        self.git("revert", "--no-edit", "-m", "1", "HEAD")
        self.assertTrue(refused(), "the close came by a merge, and the merge was reverted")

    def test_every_spelling_of_false_closes_it(self):
        site.render(self.root, site.Git(self.root))
        self.commit("generated")
        path = self.root / site.INPUTS
        for word in ("false", "no", "Off", "FALSE  # the owner's word"):
            text = path.read_text(encoding="utf-8")
            self.assertIn("may_generate: true", text)
            path.write_bytes(text.replace("may_generate: true", f"may_generate: {word}").encode("utf-8"))
            self.assertIs(yaml.safe_load(path.read_text(encoding="utf-8"))["state_encryption"]["may_generate"], False)
            closed = self.commit(word)
            self.assertEqual(site.Git(self.root).ever(site.INPUTS, site.CLOSED), [closed], word)
            self.git("reset", "-q", "--hard", "HEAD~1")

    def test_a_branch_keeps_mains_pin_and_a_squash_merge_names_no_lost_commit(self):
        real = site.Git(self.root)
        site.render(self.root, real)
        self.commit("generated")
        self.git("checkout", "-q", "-b", "feature")
        self.module.write_text("# module, on a branch\n", encoding="utf-8")
        branch = self.commit("module change on a branch")
        self.assertEqual(real.pin(site.PIN_PATHS, self.pin()), self.first, "never its own commit")
        self.assertEqual((site.stale(self.root, real), self.check()), (([], []), 0))
        path = self.root / site.SITE_VALUES
        path.write_bytes(path.read_bytes().replace(self.first.encode(), branch.encode()))
        self.assertEqual(self.check(), 1, "a branch that pins its own commit is refused")
        self.git("checkout", "-q", "-f", "main")
        self.git("merge", "-q", "--squash", "feature")
        squashed = self.commit("squashed")
        self.assertNotEqual(squashed, branch)
        self.assertEqual((site.behind(self.root, real), self.check()), (squashed, 0))
        # ... and the pull request that moves the pin is current on its own branch.
        self.git("checkout", "-q", "-b", "relay-agent/site-values")
        site.render(self.root, site.Git(self.root))
        self.commit("move the pin")
        self.assertEqual((self.pin(), self.check()), (squashed, 0))

    def test_the_branch_that_brings_the_modules_to_main_names_no_commit(self):
        """From nothing: main has none of it, so there is no commit to pin until the first merge."""
        self.git("checkout", "-q", "--orphan", "fresh")
        self.git("rm", "-q", "-r", "--cached", ".")
        self.git("commit", "-q", "--allow-empty", "-m", "an estate without agent VMs")
        self.git("branch", "-q", "-f", "main", "fresh")
        self.git("tag", "-d", TAG)
        self.facts(image_release_tag="")
        site.render(self.root, site.Git(self.root))
        self.commit("everything")
        self.assertEqual((self.pin(), self.check()), ("", 0))
        self.git("branch", "-q", "-f", "main", "HEAD")
        self.git("checkout", "-q", "main")
        self.assertEqual(site.behind(self.root, site.Git(self.root)), self.git("rev-parse", "HEAD"))
        self.assertEqual(self.check(), 0)

    def test_another_image_is_asked_for_only_when_its_release_has_the_files_of_the_request(self):
        """The trial takes the role of the request, the build that of the release, and the template is gone before the build begins."""
        real = site.Git(self.root)

        def write(rel, text):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_text(text, encoding="utf-8")

        def refused():
            differ, problems = site.stale(self.root, real)
            wrong = [line for line in problems if "asks for another image" in line]
            self.assertEqual((wrong, self.check()), (problems, 1 if problems or differ else 0))
            return wrong

        ask = {"sha256": "b" * 64}
        inside = {path: path if pathlib.PurePath(path).suffix or "/files/" in path else f"{path}/tasks/main.yml"
                  for path in site.BUILD_FILES}
        self.assertEqual(set(inside) - set(inside.values()), {"ansible/roles/relay_agent_vm", "ansible/roles/relay_agent_vm_build_seed"})
        ca = INPUTS["hub"]["ca_file"]
        for rel in (*inside.values(), ca, "ansible/roles/relay_agent_vm/tests/x.sh"):
            write(rel, "of the release\n")
        host = self.host
        present, seed = "relay_agent_host_build_seed_state: present\n", "relay_agent_vm_build_seed_manage_content: false\n"
        write(host, present + seed)
        lacks = {"sample-host-4": site.IDENTITY, "sample-host-5": site.GROUP_VARS, "sample-host-6": host}
        for tag, rel in lacks.items():
            held = (self.root / rel).read_text(encoding="utf-8")
            (self.root / rel).unlink()
            self.commit(f"without {rel}")
            self.git("tag", tag)
            write(rel, held)
        self.commit("the role")
        self.git("tag", "sample-host-8")
        self.facts(image_release_tag="sample-host-8")
        site.render(self.root, real)
        self.commit("the image is built from it")
        self.assertEqual(refused(), [])

        # The same files: the three lines are enough. Tests are no part of an image.
        self.git("checkout", "-q", "-b", "ask")
        write("ansible/roles/relay_agent_vm/tests/x.sh", "of the request\n")
        self.edit(site.INPUTS, lambda doc: doc["image"].update(ask))
        site.render(self.root, real)
        self.assertEqual(refused(), [])
        asked = self.commit("a newer Ubuntu image")
        self.assertEqual(refused(), [])
        # Each of them that differs is named, committed or not, and nothing is rendered.
        for rel in (*inside.values(), ca):
            with self.subTest(rel):
                write(rel, "of the request\n")
                (said,) = refused()
                self.assertIn(f"sample-host-8 (image_release_tag of {site.HOST_FACTS}), which differs from this branch in {rel}. ", said)
                with self.assertRaises(site.Problem):
                    site.render(self.root, real)
                self.git("checkout", "-q", "--", ".")
        self.edit(site.INPUTS, lambda doc: doc["hub"].update(ca_file="kubernetes/sample/other-ca.crt"))
        write("kubernetes/sample/other-ca.crt", "of the release\n")
        (said,) = refused()
        self.assertIn(f"{site.INPUTS} (hub)", said)
        self.git("checkout", "-q", "--", ".")
        # So is what stands beside those files: the storage of the seed, and a variable of the two roles. Another one is not.
        self.edit(site.IDENTITY, lambda doc: doc["storage"].update(image="store-c"))
        self.assertIn(f"differs from this branch in {site.IDENTITY} (storage.image). ", refused()[0])
        self.git("checkout", "-q", "--", ".")
        for rel, text, name in ((host, present + seed + "relay_agent_vm_build_seed_snippet_prefix: other\n", "relay_agent_vm_build_seed_snippet_prefix"),
                                (host, "relay_agent_host_build_seed_state: 'off'\n" + seed, "relay_agent_host_build_seed_state"),
                                (host, present, "relay_agent_vm_build_seed_manage_content"),
                                (site.GROUP_VARS, "sample: 1\nrelay_agent_vm_sample: [1]\n", "relay_agent_vm_sample"),
                                (host, present + seed + "relay_agent_vm_deadline_stop_sample: 1\nsample: 2\n", None),
                                (site.GROUP_VARS, "sample: 2\n", None)):
            with self.subTest(rel, name=name):
                write(rel, text)
                said = refused()
                self.assertEqual(len(said), 1 if name else 0)
                self.assertTrue(not name or f"differs from this branch in {rel} ({name}). " in said[0], said)
                self.git("checkout", "-q", "--", ".")
        # A file of these that is not there never counts as an empty one: not in the release, not here, and not when both lack it.
        for tag, rel in lacks.items():
            with self.subTest(tag, lacks=rel):
                self.facts(image_release_tag=tag)
                self.assertIn(f"{rel} (is not there)", "".join(refused()), "the release lacks it")
                if rel != site.IDENTITY:  # without that one here nothing of this file is read at all
                    (self.root / rel).unlink()
                    self.assertIn(f"{rel} (is not there)", "".join(refused()), "both lack it")
                    self.facts(image_release_tag="sample-host-8")
                    self.assertIn(f"{rel} (is not there)", "".join(refused()), "this branch lacks it")
                self.git("checkout", "-q", "--", ".")
        for rel in inside.values():
            write(rel, "of the request\n")
        self.assertRegex(refused()[0], r" and [0-9]+ more\. A trial")
        self.git("checkout", "-q", "--", ".")

        # The role moves on main. That alone is no request, on main or on a branch; with the three lines it is refused.
        self.git("checkout", "-q", "main")
        write("ansible/roles/relay_agent_vm/tasks/main.yml", "of today\n")
        role = self.commit("the role moves on")
        self.assertEqual(refused(), [])
        self.git("checkout", "-q", "-b", "other")
        self.edit(site.INPUTS, lambda doc: doc["template"].update(cores=8))
        site.render(self.root, real)
        self.assertEqual(refused(), [])
        self.git("checkout", "-q", "--", ".")
        # Another state of the archives makes another image as well.
        self.edit(site.INPUTS, lambda doc: doc["image"].update(apt_snapshot="20261224T000000Z"))
        self.assertEqual(len(refused()), 1)
        self.git("checkout", "-q", "--", ".")
        self.git("merge", "-q", "--no-ff", "-m", "ask on today's main", asked)
        self.assertEqual(len(refused()), 1)
        # Until the same request names a release with that role.
        self.git("tag", "sample-host-9", role)
        self.facts(image_release_tag="sample-host-9")
        site.render(self.root, real)
        self.assertEqual(refused(), [])
        self.commit("and the release that has it")
        self.assertEqual(refused(), [])
        # Merged, it is no request any more: the role may go on.
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m", "merged", "other")
        write("ansible/roles/relay_agent_vm/tasks/main.yml", "of tomorrow\n")
        self.commit("the role moves on again")
        self.assertEqual(refused(), [])

    def test_a_merged_request_for_another_image_can_always_be_taken_back(self):
        """Its plan may wait for an approval that nobody gives, with the template's protection off. The role has moved on since."""
        real, role = site.Git(self.root), self.root / "ansible/roles/relay_agent_vm/tasks/main.yml"

        def moves_on(words, tag=None):
            role.parent.mkdir(parents=True, exist_ok=True)
            role.write_text(words, encoding="utf-8")
            self.commit(words)
            if tag:
                self.git("tag", tag)

        def ask(branch, image=None, release=None):
            """On a branch of its own: these lines of `image`, that release. -> what the check says of it, and it ends as the check does."""
            self.git("checkout", "-q", "-b", branch, "main")
            if image:
                self.edit(site.INPUTS, lambda doc: doc["image"].update(image))
            if release:
                self.facts(image_release_tag=release)
            differ, problems = site.stale(self.root, real)
            if not problems:
                site.render(self.root, real)
                self.commit(branch)
                differ, problems = site.stale(self.root, real)
                self.assertEqual((differ, self.check()), ([], 0))
            else:
                self.assertEqual(self.check(), 1)
                self.git("checkout", "-q", "--", ".")
            self.git("checkout", "-q", "main")
            return problems

        def merged(branch):
            self.git("merge", "-q", "--no-ff", "-m", f"merge {branch}", branch)
            return self.git("rev-parse", "HEAD")

        def taken_back(merge, branch):
            self.git("checkout", "-q", "-b", branch, "main")
            self.git("revert", "--no-edit", "-m", "1", merge)
            self.assertEqual((site.stale(self.root, real), self.check()), (([], []), 0), branch)
            self.git("checkout", "-q", "main")
            merged(branch)
            self.assertEqual(self.check(), 0)

        first, second = dict(INPUTS["image"]), {"sha256": "b" * 64, "file_name": "newer.qcow2"}
        moves_on("one", "sample-host-8")
        self.assertEqual(ask("from-8", release="sample-host-8"), [])
        merged("from-8")
        moves_on("two", "sample-host-9")
        # The request also names a release. Main has the role of that one; and then it goes on once more.
        self.assertEqual(ask("newer", second, "sample-host-9"), [])
        newer = merged("newer")
        taken_back(newer, "newer-back-at-once")
        self.assertEqual(ask("newer-again", second, "sample-host-9"), [])
        newer = merged("newer-again")
        moves_on("three", "sample-host-10")
        taken_back(newer, "newer-back")
        # It names none, and the role goes on.
        self.assertEqual(ask("from-10", release="sample-host-10"), [])
        merged("from-10")
        self.assertEqual(ask("third", {"sha256": "c" * 64}), [])
        third = merged("third")
        moves_on("four")
        taken_back(third, "third-back")

        # What main asked for once may be asked for anew, from the release that it was asked for with and from no other one.
        self.assertEqual(ask("newer-a-third-time", second, "sample-host-9"), [])
        refused = "asks for another image, and it is built from sample-host-{} "
        self.assertIn(refused.format(9), ask("third-from-9", {"sha256": "c" * 64}, "sample-host-9")[0])
        self.assertIn(refused.format(10), ask("never-asked-for", {"sha256": "d" * 64})[0])
        # A release that main left for a later one of the same Ubuntu image is none to go back to: that is how a failed build is replaced.
        moves_on("five", "sample-host-11")
        self.assertEqual(ask("failed", {"sha256": "e" * 64}, "sample-host-11"), [])
        merged("failed")
        moves_on("six", "sample-host-12")
        self.assertEqual(ask("repaired", release="sample-host-12"), [])
        repaired = merged("repaired")
        moves_on("seven", "sample-host-13")
        self.assertEqual(ask("another", {"sha256": "f" * 64}, "sample-host-13"), [])
        merged("another")
        self.assertEqual(ask("back-to-the-repaired", {"sha256": "e" * 64}, "sample-host-12"), [], "the role is of 13 already")
        self.assertIn(refused.format(11), ask("back-to-the-failed", {"sha256": "e" * 64}, "sample-host-11")[0])
        self.assertEqual(ask("back-to-the-first", first, "sample-host-10"), [])
        self.assertIn(refused.format(11), ask("the-first-from-11", first, "sample-host-11")[0], "its own commit has these lines")
        self.assertEqual(ask("only-a-release", release="sample-host-12"), [], "and that is no other image")
        # A state of the archives is taken back like an Ubuntu image, also the first one, and also over a main whose history knows no such
        # line in site-values.yaml.
        moves_on("eight", "sample-host-14")
        self.assertEqual(ask("a-state", {"apt_snapshot": "20261224T000000Z"}, "sample-host-14"), [])
        state = merged("a-state")
        moves_on("nine")
        self.assertIn(refused.format(14), ask("a-later-state", {"apt_snapshot": "20261225T000000Z"})[0])
        taken_back(state, "a-state-back")
        self.assertEqual(ask("the-state-again", {"apt_snapshot": "20261224T000000Z"}, "sample-host-14"), [])
        # A record that git cannot read is no other image: without the one of 12 that of 11 would look like one to go back to.
        blob = self.git("rev-parse", f"{repaired}:{site.SITE_VALUES}")
        (self.root / ".git/objects" / blob[:2] / blob[2:]).unlink()
        self.assertEqual(ask("the-failed-over-a-gap", {"sha256": "e" * 64}, "sample-host-11"),
                         [f"git cannot read {site.SITE_VALUES} at {repaired[:10]}"])
        self.assertEqual(real.text(repaired, "sample/no-such-file"), "", "and a file that was never there is empty")
        with self.assertRaisesRegex(site.Problem, "git cannot read sample/no-such-file at 0000000000"):
            real.has("0" * 40, "sample/no-such-file")  # a commit that is not here is not one without the file

    def test_what_main_asked_for_before_there_was_such_a_line_was_no_state_of_the_archives(self):
        class Before(site.Git):
            """A history in which neither file had the line while there was no state."""

            def text(self, commit, rel):
                return re.sub(r"(?m)^ *apt_snapshot: [\"']?none[\"']?\n", "", super().text(commit, rel))

        real, role = Before(self.root), self.root / "ansible/roles/relay_agent_vm/tasks/main.yml"
        role.parent.mkdir(parents=True, exist_ok=True)
        site.render(self.root, real)
        held = self.commit("the image is built from the first release")
        for rel in (site.INPUTS, site.SITE_VALUES):
            self.assertRegex(site.Git(self.root).text(held, rel), r"(?m)^ *apt_snapshot: ")
            self.assertNotRegex(real.text(held, rel), r"(?m)^ *apt_snapshot: ")
        role.write_text("of today\n", encoding="utf-8")
        self.commit("the role moves on")
        self.git("tag", "sample-host-8")
        self.assertEqual(site.stale(self.root, real), ([], []), "the line comes with `none`, and that is no other image")
        self.facts(image_release_tag="sample-host-8")
        role.write_text("of a branch\n", encoding="utf-8")
        self.assertEqual(site.stale(self.root, real)[1], [], "nor is it one when another release is named with it")
        self.git("checkout", "-q", "--", ".")
        self.edit(site.INPUTS, lambda doc: doc["image"].update(apt_snapshot="20261224T000000Z"))
        self.assertIn("asks for another image", " ".join(site.stale(self.root, real)[1]))
        self.facts(image_release_tag="sample-host-8")
        site.render(self.root, real)
        self.commit("the first state, from a release with the role of today")
        role.write_text("of tomorrow\n", encoding="utf-8")
        self.commit("the role moves on again")
        self.git("checkout", "-q", "-b", "back")
        self.git("revert", "--no-edit", "HEAD~1")
        self.assertEqual(site.stale(self.root, real), ([], []), "and what was asked for before may come back")

    def test_a_tag_that_is_missing_or_not_on_main_is_refused(self):
        real = site.Git(self.root)
        with self.assertRaises(site.Problem):
            real.tag_commit("sample-host-8")
        self.git("tag", "-a", "-m", "annotated", "sample-host-9")
        self.assertEqual(real.tag_commit("sample-host-9"), self.first, "an annotated tag is read through")
        self.git("checkout", "-q", "-b", "side")
        self.commit("a commit that is not on main")
        self.git("tag", "sample-host-8")
        for branch in ("side", "main"):
            self.git("checkout", "-q", branch)
            with self.assertRaises(site.Problem) as caught:
                real.tag_commit("sample-host-8")
            self.assertIn("not on main", str(caught.exception))

    def test_a_shallow_clone_is_refused(self):
        self.commit("second")
        clone = pathlib.Path(tempfile.mkdtemp(prefix="relay-agent-site-shallow-"))
        self.addCleanup(shutil.rmtree, clone, ignore_errors=True)
        done = subprocess.run([GIT, "clone", "-q", "--depth", "1", self.root.as_uri(), str(clone / "c")],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        with self.assertRaises(site.Problem) as caught:
            site.Git(clone / "c").require_history()
        self.assertIn("shallow", str(caught.exception))
        with self.assertRaises(site.Problem):
            site.Git(clone).require_history()


if __name__ == "__main__":
    unittest.main()
