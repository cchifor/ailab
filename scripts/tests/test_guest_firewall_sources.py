"""The guests' inbound firewalls (ufw) admit Home and Infra sources only, never the Lab VLAN (C1, 2026-12-29).

    python3 -m unittest scripts.tests.test_guest_firewall_sources

C1 moves the dev-workers, CI runners and reviewers from Home 192.168.0.0/24 to the Lab VLAN 192.168.3.0/24, and C2
moves the Kubernetes nodes from Home to Infra 192.168.2.0/24. The rule: every ufw allow source on these guests stays
outside Lab and is no broader than a /24, and together a guest's sources still admit the hosts it needs: the
dev-operator VM (SSH and the converge) and, for every guest the cluster calls, the Kubernetes nodes, as pods egress as
their node (Prometheus scrapes, Gitea webhooks, edge-proxy, cloudflared, Gatus). The workstation sits in Home's DHCP
range, also inside. A source is a list (one ufw rule per CIDR and port), so a guest admits Home and Infra while C2's
nodes are on either.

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
    "dev_worker_lan_cidrs": "ansible/roles/dev_worker/defaults/main.yml",
    "dev_operator_lan_cidr": "ansible/roles/dev_operator/defaults/main.yml",
    "journal_ship_allow_cidrs": "ansible/roles/journal_ship/defaults/main.yml",
    "pr_reviewer_allow_cidrs": "ansible/roles/pr_reviewer/defaults/main.yml",
    "reviewer_lan_cidrs": "ansible/reviewers.yml",
}
# The sources that are lists: a ufw task loops over them, so a plain string would loop over its characters.
LISTS = {"dev_worker_lan_cidrs", "journal_ship_allow_cidrs", "pr_reviewer_allow_cidrs", "reviewer_lan_cidrs"}
# The task files whose ufw allow rules must take their source from SOURCES.
UFW_TASKS = (
    "ansible/roles/dev_worker/tasks/firewall.yml",
    "ansible/roles/dev_operator/tasks/firewall.yml",
    "ansible/roles/journal_ship/tasks/main.yml",
    "ansible/roles/pr_reviewer/tasks/legacy.yml",
    "ansible/roles/pr_reviewer/tasks/remove-legacy.yml",
    "ansible/reviewers.yml",
)
# The hosts every guest must still admit: who they are and why.
OPERATOR = {
    "192.168.0.13": "dev-operator (stays on Home): SSH and the Ansible converge",
}
# The Kubernetes nodes after C2's S4 (docs/network-plan.md): pods egress as their node. relay-worker-1 is still on Home.
NODES = {
    "192.168.2.41": "talos-cp1: Prometheus, Gitea, edge-proxy, cloudflared and Gatus pods egress as the node",
    "192.168.2.42": "talos-cp2: the same",
    "192.168.2.43": "talos-cp3: the same",
    "192.168.2.47": "talos-agent-node-1: the same",
    "192.168.2.48": "talos-agent-node-2: the same",
    "192.168.2.49": "talos-agent-node-3: the same",
    "192.168.0.52": "relay-worker-1 (on Home): the same",
}
# Who must be admitted, per source. dev-operator is called by nothing in the cluster (no scrape target, no web
# terminal), so its own firewall needs only Home.
NEEDED = {var: ({**OPERATOR} if var == "dev_operator_lan_cidr" else {**OPERATOR, **NODES}) for var in SOURCES}
LAN_DEFAULT = re.compile(r"^\{\{\s*lan_cidr\s*\|\s*default\('([^']+)'\)\s*\}\}$")
VAR_ONLY = re.compile(r"^\{\{\s*([a-z_]+)\s*\}\}$")
LOOP_OVER = re.compile(r"^\{\{\s*([a-z_]+)\s*(\|\s*product\(\s*[a-z_]+\s*\)\s*\|\s*list\s*)?\}\}$")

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


def resolve_one(raw):
    """The CIDRs one value admits: a literal, or `{{ lan_cidr | default('...') }}` (both the inventory value and the
    fallback, since either can be in effect)."""
    match = LAN_DEFAULT.match(str(raw).strip())
    if match:
        return [lan_cidr(), match.group(1)]
    if "{{" in str(raw):
        raise AssertionError(f"{raw!r}: a template this test cannot resolve; give it a literal or lan_cidr")
    return [raw]


def resolve(raw):
    """[[alternatives] per element]: a list source has one element per CIDR, a string one element."""
    return [resolve_one(item) for item in (raw if isinstance(raw, list) else [raw])]


def admits(raw, ip):
    """True if some element admits ip whichever alternative of it is in effect."""
    return any(all(ipaddress.ip_address(ip) in ipaddress.ip_network(c) for c in alts) for alts in resolve(raw))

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
            yield task.get("name", "?"), ufw, task


class GuestFirewallSources(unittest.TestCase):
    def test_the_plan_names_the_lab_network(self):
        self.assertEqual(lab_network(), ipaddress.ip_network("192.168.3.0/24"))

    def test_the_list_sources_are_lists(self):
        for var, defs in definitions().items():
            for where, raw in defs:
                if var in LISTS:
                    self.assertIsInstance(raw, list, f"{where}: {var} must be a list (a ufw task loops over it)")
                    self.assertTrue(raw, f"{where}: {var} is empty")

    def test_no_allow_source_reaches_into_lab_or_is_broader_than_a_24(self):
        lab = lab_network()
        for var, defs in definitions().items():
            for where, raw in defs:
                for alts in resolve(raw):
                    for cidr in alts:
                        net = ipaddress.ip_network(cidr)
                        self.assertFalse(net.overlaps(lab), f"{where}: {var} = {cidr} admits Lab guests ({lab}), CI "
                                                            "runners among them; a Lab source needs a /32 for one port, with a reason")
                        self.assertGreaterEqual(net.prefixlen, 24, f"{where}: {var} = {cidr} is broader than a /24")

    def test_every_needed_source_is_still_admitted(self):
        for var, defs in definitions().items():
            for where, raw in defs:
                for ip, why in NEEDED[var].items():
                    self.assertTrue(admits(raw, ip), f"{where}: {var} = {raw} refuses {ip} ({why})")

    def test_every_ufw_allow_rule_takes_its_source_from_one_of_them(self):
        found = 0
        for rel in UFW_TASKS:
            for name, ufw, task in ufw_allow_tasks(rel):
                found += 1
                source = str(ufw.get("from_ip", "")).strip()
                match = VAR_ONLY.match(source)
                if match and match.group(1) in SOURCES:
                    self.assertNotIn(match.group(1), LISTS, f"{rel}: {name!r} uses the list {match.group(1)} as one source")
                    continue
                loop = LOOP_OVER.match(str(task.get("loop", "")).strip())
                ok = (loop and loop.group(1) in SOURCES and
                      ((source == "{{ item }}" and not loop.group(2)) or (source == "{{ item.0 }}" and loop.group(2))))
                self.assertTrue(ok, f"{rel}: {name!r} allows from {source or 'ANY'} (loop {task.get('loop')!r}); take "
                                    f"the source from one of {sorted(SOURCES)}, directly or as the loop's list")
        self.assertGreaterEqual(found, 5, "the task files were not read")

    def test_the_rules_refuse_what_they_should(self):
        # The checks above are not empty: a Lab source, a source that drops a node or the dev-operator, a string where
        # a list belongs, and a rule that loops over something else are all found.
        lab = lab_network()
        self.assertTrue(ipaddress.ip_network("192.168.0.0/22").overlaps(lab))
        self.assertFalse(admits(["192.168.0.0/24"], "192.168.2.43"), "a Home-only source must refuse an Infra node")
        self.assertFalse(admits("192.168.0.64/26", "192.168.0.13"))
        self.assertTrue(admits(["192.168.0.0/24", "192.168.2.0/24"], "192.168.2.43"))
        self.assertEqual(resolve("{{ lan_cidr | default('192.168.0.0/24') }}"), [[lan_cidr(), "192.168.0.0/24"]])
        with self.assertRaises(AssertionError):
            resolve("{{ some_other_var }}")
        self.assertIsNone(LOOP_OVER.match("{{ some_list | map('x') }}"))
        self.assertIsNotNone(LOOP_OVER.match("{{ reviewer_lan_cidrs | product(reviewer_ufw_ports) | list }}"))


if __name__ == "__main__":
    unittest.main()