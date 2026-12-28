"""The Relay agent VMs' capped store: the alert on how full it is, against what makes and exports the store.

    python3 -m unittest scripts.tests.test_relay_agent_store -v

Offline. The store is made by scripts/relay-agent-owner-bootstrap.sh from identity.yaml, `storage.dedicated`
(tests: test_relay_agent_owner_bootstrap.py). Held here: the alert reads the series of THAT volume, from the
exporter that is already on the node, and its thresholds are below the point where the agent VMs' own thin pool is
full. The expressions themselves run in promtool (scripts/rules-lint.sh, relay-agent-store-rules.test.yaml).
"""
import re
import sys
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "edge"))
import relay_agent_bootstrap_lib as lib  # noqa: E402
import relay_agent_identity as identity  # noqa: E402

MONITORING = ROOT / "kubernetes/apps/infrastructure/monitoring"
RULES = MONITORING / "relay-agent-store-rules.yaml"
SERIES = re.compile(r'^pve_thin_lv_data_percent\{job="proxmox-node", lv="([^"]+)"\} > (\d+)$')


def load(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


class StoreAlert(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rules = {rule["alert"]: rule for group in load(RULES)["spec"]["groups"] for rule in group["rules"]}
        cls.spec, _vnets = identity.load(complete=True)
        cls.store = cls.spec["storage"]["dedicated"]

    def threshold(self, alert):
        found = SERIES.match(self.rules[alert]["expr"])
        self.assertTrue(found, self.rules[alert]["expr"])
        self.assertEqual(lib.STORE_LV, found[1], "the volume the bootstrap makes")
        return int(found[2])

    def test_it_reads_the_volume_the_bootstrap_makes_and_warns_before_it_is_critical(self):
        self.assertEqual({"RelayAgentStoreHigh": "warning", "RelayAgentStoreCritical": "critical", "RelayAgentOrphanDisks": "warning",
                          "RelayAgentOrphanDisksNotRead": "warning"},
                         {name: rule["labels"]["severity"] for name, rule in self.rules.items()})
        self.assertLess(self.threshold("RelayAgentStoreHigh"), self.threshold("RelayAgentStoreCritical"))

    def test_critical_comes_before_the_agents_thin_pool_is_full(self):
        # The inner pool full, its metadata written, and not one byte in the image volume: the lowest reading of
        # the store at which an agent VM's writes fail.
        full = 100 * (identity.store_pool_gib(self.store) + identity.STORE_METADATA_GIB) / self.store["size_gib"]
        self.assertLess(self.threshold("RelayAgentStoreCritical") + 5, full)
        # The whole pool of the host has its own alert; the preflight keeps it below that with the store full.
        pool_high = next(r for g in load(MONITORING / "thin-pool-rules.yaml")["spec"]["groups"] for r in g["rules"]
                         if r.get("alert") == "ProxmoxThinPoolDataHigh")
        self.assertLess(self.spec["capacity"]["source_pool_max_percent"], int(pool_high["expr"].rsplit("> ", 1)[1]))

    def test_the_vms_of_each_step_fit_at_their_full_size(self):
        site = load(ROOT / "kubernetes/infra/relay-agent-identity/site.yaml")
        guests, room, template = self.spec["capacity"]["guests"], identity.store_pool_gib(self.store), site["template"]["root_disk_gb"]
        test_vm, agent = (template + site[of]["workspace_disk_gb"] for of in ("test_vm", "relay"))
        # What the preflight counts, and 2 GiB for what it does not: the cloud-init drive and the release's disk of the build VM.
        self.assertLessEqual(template + (guests + 1) * test_vm + 2, room)
        # An agent has a workspace of its own size, and comes when the test VM is gone.
        self.assertLessEqual(template + guests * agent, room)

    def test_the_pages_name_the_committed_sizes(self):
        size, image, room = self.store["size_gib"], self.store["image_gib"], identity.store_pool_gib(self.store)
        runbooks = ROOT / "docs/runbooks"
        text = (runbooks / "relay-agent-bootstrap.md").read_text(encoding="utf-8")
        for said in (f"size_gib ({size} GiB)", f"thin pool, {room} GiB,", f" {image} GiB, ext4,", f"into the {room} GiB for VM disks"):
            self.assertIn(said, text)
        self.assertIn(f"which is a hard cap | {size} GiB (", (runbooks / "relay-agent-vm-proxmox-identity.md").read_text(encoding="utf-8"))

    def test_the_exporter_on_the_node_already_reads_the_pool_the_store_is_cut_from(self):
        defaults = load(ROOT / "ansible/roles/pve_base/defaults/main.yml")
        node = load(ROOT / f"ansible/host_vars/{self.spec['node']}.yml")
        self.assertIs(True, node.get("pve_thin_textfile_enabled", defaults["pve_thin_textfile_enabled"]))
        pools = node.get("pve_thin_textfile_pools", defaults["pve_thin_textfile_pools"])
        self.assertEqual(["{{ pve_thin_pool }}"], pools)
        self.assertEqual(f"{self.store['source_vg']}/{self.store['source_pool']}", node.get("pve_thin_pool", defaults["pve_thin_pool"]))
        script = (ROOT / "ansible/roles/pve_base/files/pve-thin-textfile.sh").read_text(encoding="utf-8")
        self.assertIn('sample pve_thin_lv_data_percent "$l" "$data"', script)

    def test_it_is_a_resource_and_its_fixtures_are_not(self):
        resources = load(MONITORING / "kustomization.yaml")["resources"]
        self.assertEqual(1, resources.count(RULES.name))
        self.assertNotIn("relay-agent-store-rules.test.yaml", resources)
        fixtures = load(MONITORING / "relay-agent-store-rules.test.yaml")
        self.assertEqual([RULES.name], fixtures["rule_files"])
        fired = {test["alertname"] for case in fixtures["tests"] for test in case["alert_rule_test"] if test["exp_alerts"]}
        self.assertEqual(set(self.rules), fired)

    def test_the_runbook_section_it_names_exists(self):
        text = (ROOT / "docs/runbooks/relay-agent-bootstrap.md").read_text(encoding="utf-8")
        for rule in self.rules.values():
            self.assertIn('docs/runbooks/relay-agent-bootstrap.md "The store"', rule["annotations"]["description"])
        self.assertRegex(text, r"(?m)^#+ The store$")


if __name__ == "__main__":
    unittest.main()
