"""The guests' inbound firewalls (ufw) admit Home sources only, never the Lab VLAN (C1, 2026-12-29).

    python3 -m unittest scripts.tests.test_guest_firewall_sources

C1 moves the dev-workers, CI runners and reviewers from Home 192.168.0.0/24 to the Lab VLAN 192.168.3.0/24. The rule:
every ufw allow source on these guests stays outside Lab, and still admits the Home sources the guests need: the
dev-operator VM and the Kubernetes nodes (pods egress as their node: Prometheus scrapes, Gitea webhooks, edge-proxy,
cloudflared, Gatus). The workstation sits in Home's DHCP range, also inside.

Read from: docs/network-plan.md (the Lab network), inventory/hosts.yml (lan_cidr), the roles' defaults, the reviewer
playbook, and every group_vars / host_vars file (an override is checked like a default).
"""
import ipaddress
import pathlib
import re
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]

# The variables that feed a ufw `from_ip` on a guest, and the file that defines each.
SOURCES = {
    "dev_worker_lan_cidr": "ansible/roles/dev_worker/defaults/main.yml",
    "dev_operator_lan_cidr": "ansible/roles/dev_operator/defaults/main.yml",
    "journal_ship_allow_cidr": "ansible/roles/journal_ship/defaults/main.yml",
    "pr_reviewer_allow_cidr": "ansible/roles/pr_reviewer/defaults/main.yml",
    "reviewer_lan_cidr": "ansible/reviewers.yml",
}
# The task files whose ufw allow rules must take their source from SOURCES.
UFW_TASKS = (
    "ansible/roles/dev_worker/tasks/firewall.yml",
    "ansible/roles/dev_operator/tasks/firewall.yml",
    "ansible/roles/journal_ship/tasks/main.yml",
    "ansible/roles/pr_reviewer/tasks/legacy.yml",
    "ansible/roles/pr_reviewer/tasks/remove-legacy.yml",
    "ansible/reviewers.yml",
)
# Home sources that must still reach the guests after C1 (the C1 flow list): who they are and why.
NEEDED = {
    "192.168.0.13": "dev-operator (stays on Home): SSH and the Ansible converge",
    "192.168.0.41": "talos-cp1: Prometheus, Gitea, edge-proxy, cloudflared and Gatus pods egress as the node",
    "192.168.0.42": "talos-cp2: the same",
    "192.168.0.43": "talos-cp3: the same",
}
LAN_DEFAULT = re.compile(r"^\{\{\s*lan_cidr\s*\|\s*default\('([^']+)'\)\s*\}\}$")
VAR_ONLY = re.compile(r"^\{\{\s*([a-z_]+)\s*\}\}$")


def load(rel):
    return yaml.safe_load((ROOT / rel).read_text(encoding="utf-8"))


def lab_network():
    """The Lab VLAN, from the plan's Existing networks table: the row whose purpose names UniFi network `Lab`."""
    text = (ROOT / "docs/network-plan.md").read_text(encoding="utf-8")
    section = text.split("## Existing networks", 1)[1].split("\n### ", 1)[0]
    rows = [[c.strip() for c in line.strip().strip("|").split("|")] for line in section.splitlines()
            if line.startswith("|") and "UniFi network `Lab`" in line]
    if len(rows) != 1:
        raise AssertionError(f"docs/network-plan.md: {len(rows)} Existing networks rows name UniFi network `Lab`")
    return ipaddress.ip_network(re.fullmatch(r"`([^`]+)`", rows[0][0]).group(1))


def lan_cidr():
    return load("inventory/hosts.yml")["all"]["vars"]["lan_cidr"]


def definitions():
    """{var: [(where, raw value)]}: the default and every override in group_vars and host_vars."""
    out = {var: [] for var in SOURCES}
    for var, rel in SOURCES.items():
        doc = load(rel)
        if rel == "ansible/reviewers.yml":
            doc = next(play for play in doc if play.get("hosts") == "reviewers")["vars"]
        out[var].append((rel, doc[var]))
    for path in sorted([*(ROOT / "ansible/group_vars").rglob("*.yml"), *(ROOT / "ansible/host_vars").rglob("*.yml")]):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for var in SOURCES:
            if isinstance(doc, dict) and var in doc:
                out[var].append((path.relative_to(ROOT).as_posix(), doc[var]))
    return out


def resolve(raw):
    """The CIDRs a value admits: a literal, or `{{ lan_cidr | default('...') }}` (both the inventory value and the
    fallback, since either can be in effect)."""
    match = LAN_DEFAULT.match(str(raw).strip())
    if match:
        return [lan_cidr(), match.group(1)]
    if "{{" in str(raw):
        raise AssertionError(f"{raw!r}: a template this test cannot resolve; give it a literal or lan_cidr")
    return [raw]


def ufw_allow_tasks(rel):
    doc = load(rel)
    tasks = []
    if rel == "ansible/reviewers.yml":
        for play in doc:
            tasks += (play.get("pre_tasks") or []) + (play.get("tasks") or []) + (play.get("post_tasks") or [])
    else:
        tasks = doc or []

    def walk(items):
        for task in items:
            for key in ("block", "rescue", "always"):
                yield from walk(task.get(key) or [])
            yield task

    for task in walk(tasks):
        ufw = task.get("community.general.ufw")
        if isinstance(ufw, dict) and ufw.get("rule") == "allow" and not ufw.get("delete"):
            yield task.get("name", "?"), ufw


class GuestFirewallSources(unittest.TestCase):
    def test_the_plan_names_the_lab_network(self):
        self.assertEqual(lab_network(), ipaddress.ip_network("192.168.3.0/24"))

    def test_no_allow_source_reaches_into_lab(self):
        lab = lab_network()
        for var, defs in definitions().items():
            for where, raw in defs:
                for cidr in resolve(raw):
                    net = ipaddress.ip_network(cidr)
                    self.assertFalse(net.overlaps(lab), f"{where}: {var} = {cidr} admits Lab guests ({lab}), CI runners "
                                                        "among them; a Lab source needs a /32 for one port, with a reason")

    def test_every_needed_home_source_is_still_admitted(self):
        for var, defs in definitions().items():
            for where, raw in defs:
                for cidr in resolve(raw):
                    net = ipaddress.ip_network(cidr)
                    for ip, why in NEEDED.items():
                        self.assertIn(ipaddress.ip_address(ip), net, f"{where}: {var} = {cidr} refuses {ip} ({why})")

    def test_every_ufw_allow_rule_takes_its_source_from_one_of_them(self):
        found = 0
        for rel in UFW_TASKS:
            for name, ufw in ufw_allow_tasks(rel):
                found += 1
                source = str(ufw.get("from_ip", "")).strip()
                match = VAR_ONLY.match(source)
                self.assertTrue(match and match.group(1) in SOURCES,
                                f"{rel}: {name!r} allows from {source or 'ANY'}; take the source from one of {sorted(SOURCES)}")
        self.assertGreaterEqual(found, 5, "the task files were not read")

    def test_the_rules_refuse_what_they_should(self):
        # The checks above are not empty: a Lab source, or a source that drops the dev-operator, is found.
        lab = lab_network()
        self.assertTrue(ipaddress.ip_network("192.168.0.0/22").overlaps(lab))
        self.assertNotIn(ipaddress.ip_address("192.168.0.13"), ipaddress.ip_network("192.168.0.64/26"))
        self.assertEqual(resolve("{{ lan_cidr | default('192.168.0.0/24') }}"), [lan_cidr(), "192.168.0.0/24"])
        with self.assertRaises(AssertionError):
            resolve("{{ some_other_var }}")


if __name__ == "__main__":
    unittest.main()
