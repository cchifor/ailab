"""The guests' inbound firewalls (ufw) admit Home and the nodes' Infra zone only, never the Lab VLAN (C1/C2, 2026-12-30).

    python3 -m unittest scripts.tests.test_guest_firewall_sources

C1 moves the dev-workers, CI runners and reviewers from Home 192.168.0.0/24 to the Lab VLAN 192.168.3.0/24, and C2
moves the Kubernetes nodes from Home to Infra 192.168.2.0/24. Each guest has two kinds of ufw source:

- its Home source (a string), on every service port: the workstation (in Home's DHCP range), dev-operator .13, and any
  node still on Home;
- its cluster source (a list, one rule per CIDR), the nodes' zone, on the ports the cluster calls only: pods egress as
  their node (Prometheus scrapes, Gitea webhooks, edge-proxy, cloudflared, Gatus). Never SSH or the HTTP redirect;
- on a guest the operator SSHes to, its operator source (a list of /32s): the operator VM on Infra, on SSH (22) only.

The rules: no source reaches into Lab or is broader than a /24; a guest's Home source admits dev-operator; its Home and
cluster sources together admit every node; every ufw allow rule takes its source from one of them.

Read from: docs/network-plan.md (the Lab network), inventory/hosts.yml (lan_cidr), the roles' defaults, the reviewer
playbook, and every group_vars / host_vars file (an override is checked like a default).
"""
import ipaddress
import pathlib
import re
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]

# The Home sources (strings) that feed a ufw `from_ip` on a guest, and the file that defines each.
SOURCES = {
    "dev_worker_lan_cidr": "ansible/roles/dev_worker/defaults/main.yml",
    "dev_operator_lan_cidr": "ansible/roles/dev_operator/defaults/main.yml",
    "journal_ship_allow_cidr": "ansible/roles/journal_ship/defaults/main.yml",
    "pr_reviewer_allow_cidr": "ansible/roles/pr_reviewer/defaults/main.yml",
    "reviewer_lan_cidr": "ansible/reviewers.yml",
}
# The cluster sources (lists): {list: (its file, the Home source of the same guest)}. dev-operator has none: nothing in
# the cluster calls it (no scrape target, no web terminal).
CLUSTER = {
    "dev_worker_cluster_cidrs": ("ansible/roles/dev_worker/defaults/main.yml", "dev_worker_lan_cidr"),
    "journal_ship_cluster_cidrs": ("ansible/roles/journal_ship/defaults/main.yml", "journal_ship_allow_cidr"),
    "pr_reviewer_cluster_cidrs": ("ansible/roles/pr_reviewer/defaults/main.yml", "pr_reviewer_allow_cidr"),
    "reviewer_cluster_cidrs": ("ansible/reviewers.yml", "reviewer_lan_cidr"),
}
# The task files whose ufw allow rules must take their source from SOURCES or CLUSTER.
UFW_TASKS = (
    "ansible/roles/dev_worker/tasks/firewall.yml",
    "ansible/roles/dev_operator/tasks/firewall.yml",
    "ansible/roles/journal_ship/tasks/main.yml",
    "ansible/roles/pr_reviewer/tasks/legacy.yml",
    "ansible/roles/pr_reviewer/tasks/remove-legacy.yml",
    "ansible/reviewers.yml",
)
# The operator sources (lists of /32s, SSH only): {list: (its file, the Home source of the same guest)}. The operator VM
# moves to Infra in C2 (192.168.2.13) and keeps the SSH reach it had from Home, and nothing else.
OPERATOR_SOURCES = {
    "dev_worker_operator_cidrs": ("ansible/roles/dev_worker/defaults/main.yml", "dev_worker_lan_cidr"),
    "reviewer_operator_cidrs": ("ansible/reviewers.yml", "reviewer_lan_cidr"),
}
OPERATOR_INFRA = "192.168.2.13"  # dev-operator on Infra (C2)
OPERATOR_PORTS = ("22",)
# Who every Home source must admit.
OPERATOR = {
    "192.168.0.13": "dev-operator on Home (held for the undo of its C2 move): SSH and the Ansible converge",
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
# Ports a cluster source never opens: nothing in the cluster uses SSH or the HTTP redirect on a guest.
NOT_FROM_CLUSTER = {"22", "80"}
LAN_DEFAULT = re.compile(r"^\{\{\s*lan_cidr\s*\|\s*default\('([^']+)'\)\s*\}\}$")
VAR_ONLY = re.compile(r"^\{\{\s*([a-z_]+)\s*\}\}$")
LOOP_OVER = re.compile(r"^\{\{\s*([a-z_]+)\s*(?:\|\s*product\(\s*([a-z_]+)\s*\)\s*\|\s*list\s*)?\}\}$")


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
    """{var: [(where, raw value)]}: the default and every override in group_vars and host_vars, for both kinds."""
    files = {**SOURCES, **{var: rel for var, (rel, _home) in {**CLUSTER, **OPERATOR_SOURCES}.items()}}
    out = {var: [] for var in files}
    for var, rel in files.items():
        doc = load(rel)
        if rel == "ansible/reviewers.yml":
            doc = next(play for play in doc if play.get("hosts") == "reviewers")["vars"]
        out[var].append((rel, doc[var]))
    for path in sorted([*(ROOT / "ansible/group_vars").rglob("*.yml"), *(ROOT / "ansible/host_vars").rglob("*.yml")]):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for var in files:
            if isinstance(doc, dict) and var in doc:
                out[var].append((path.relative_to(ROOT).as_posix(), doc[var]))
    return out


def resolve(raw):
    """The CIDRs one string value admits: a literal, or `{{ lan_cidr | default('...') }}` (both the inventory value and
    the fallback, since either can be in effect)."""
    match = LAN_DEFAULT.match(str(raw).strip())
    if match:
        return [lan_cidr(), match.group(1)]
    if "{{" in str(raw):
        raise AssertionError(f"{raw!r}: a template this test cannot resolve; give it a literal or lan_cidr")
    return [raw]


def only_32(cidr):
    """True for one host: an operator source admits single addresses only."""
    return ipaddress.ip_network(cidr).prefixlen == 32


def admits(raw, ip):
    """True if the string value admits ip whichever alternative of it is in effect."""
    return all(ipaddress.ip_address(ip) in ipaddress.ip_network(c) for c in resolve(raw))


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


def source_of(ufw, task):
    """(kind, var, ports) of a ufw allow rule: kind "home" or "cluster", or (None, why, ()) if it fits neither."""
    source = str(ufw.get("from_ip", "")).strip()
    match = VAR_ONLY.match(source)
    if match and match.group(1) in SOURCES:
        return "home", match.group(1), (str(ufw.get("to_port", "")),)
    loop = LOOP_OVER.match(str(task.get("loop", "")).strip())
    if loop and loop.group(1) in OPERATOR_SOURCES and not loop.group(2):
        if source != "{{ item }}":
            return None, "an operator rule must use item as the source", ()
        return "operator", loop.group(1), (str(ufw.get("to_port", "")),)
    if not loop or loop.group(1) not in CLUSTER:
        return None, f"allows from {source or 'ANY'} (loop {task.get('loop')!r})", ()
    if loop.group(2):
        if source != "{{ item.0 }}" or str(ufw.get("to_port", "")).strip() != "{{ item.1.port }}":
            return None, "a product loop must use item.0 as the source and item.1.port as the port", ()
        ports = (task.get("vars") or {}).get(loop.group(2))
        if not isinstance(ports, list) or not ports:
            return None, f"the product's ports {loop.group(2)} are not a list in the task's vars", ()
        return "cluster", loop.group(1), tuple(str(p.get("port")) for p in ports)
    if source != "{{ item }}":
        return None, "a list loop must use item as the source", ()
    return "cluster", loop.group(1), (str(ufw.get("to_port", "")),)


class GuestFirewallSources(unittest.TestCase):
    def test_the_plan_names_the_lab_network(self):
        self.assertEqual(lab_network(), ipaddress.ip_network("192.168.3.0/24"))

    def test_the_kinds_have_their_shapes(self):
        for var, defs in definitions().items():
            for where, raw in defs:
                if var in CLUSTER or var in OPERATOR_SOURCES:
                    self.assertIsInstance(raw, list, f"{where}: {var} must be a list (a ufw task loops over it)")
                    self.assertTrue(raw, f"{where}: {var} is empty")
                else:
                    self.assertIsInstance(raw, str, f"{where}: {var} must be one CIDR")

    def test_no_allow_source_reaches_into_lab_or_is_broader_than_a_24(self):
        lab = lab_network()
        for var, defs in definitions().items():
            for where, raw in defs:
                for cidr in [c for item in (raw if isinstance(raw, list) else [raw]) for c in resolve(item)]:
                    net = ipaddress.ip_network(cidr)
                    self.assertFalse(net.overlaps(lab), f"{where}: {var} = {cidr} admits Lab guests ({lab}), CI "
                                                        "runners among them; a Lab source needs a /32 for one port, with a reason")
                    self.assertGreaterEqual(net.prefixlen, 24, f"{where}: {var} = {cidr} is broader than a /24")

    def test_every_home_source_admits_the_operator(self):
        for var in SOURCES:
            for where, raw in definitions()[var]:
                for ip, why in OPERATOR.items():
                    self.assertTrue(admits(raw, ip), f"{where}: {var} = {raw} refuses {ip} ({why})")

    def test_a_guest_admits_every_node_from_home_or_its_cluster_source(self):
        defs = definitions()
        for var, (_rel, home) in CLUSTER.items():
            for ip, why in NODES.items():
                for hwhere, hraw in defs[home]:
                    for cwhere, craw in defs[var]:
                        ok = admits(hraw, ip) or any(admits(c, ip) for c in craw)
                        self.assertTrue(ok, f"{hwhere}: {home} = {hraw} and {cwhere}: {var} = {craw} refuse {ip} ({why})")

    def test_every_ufw_allow_rule_takes_its_source_from_one_of_them(self):
        found = {"home": 0, "cluster": 0, "operator": 0}
        for rel in UFW_TASKS:
            for name, ufw, task in ufw_allow_tasks(rel):
                kind, var, ports = source_of(ufw, task)
                self.assertIsNotNone(kind, f"{rel}: {name!r} {var}; take the source from one of {sorted(SOURCES)}, "
                                           f"or loop over one of {sorted(CLUSTER)} or {sorted(OPERATOR_SOURCES)}")
                found[kind] += 1
                if kind == "cluster":
                    self.assertFalse(set(ports) & NOT_FROM_CLUSTER,
                                     f"{rel}: {name!r} opens {sorted(set(ports) & NOT_FROM_CLUSTER)} to {var}")
                if kind == "operator":
                    self.assertEqual(ports, OPERATOR_PORTS, f"{rel}: {name!r} opens {ports} to {var}: SSH (22) only")
        self.assertGreaterEqual(found["home"], 5, "the Home rules were not read")
        self.assertGreaterEqual(found["cluster"], 4, "the cluster rules were not read")
        self.assertEqual(found["operator"], len(OPERATOR_SOURCES), "one operator SSH rule per operator source")

    def test_an_operator_source_holds_only_32s_and_admits_the_operator(self):
        defs = definitions()
        for var in OPERATOR_SOURCES:
            for where, raw in defs[var]:
                for cidr in raw:
                    self.assertTrue(only_32(cidr), f"{where}: {var} holds {cidr}: an operator source is /32s only")
                self.assertTrue(any(admits(c, OPERATOR_INFRA) for c in raw), f"{where}: {var} = {raw} refuses {OPERATOR_INFRA}")

    def test_the_rules_refuse_what_they_should(self):
        # The checks above are not empty: a Lab source, a source that drops dev-operator or a node, a cluster rule on
        # SSH, and a rule that loops over a string source are all found.
        lab = lab_network()
        self.assertTrue(ipaddress.ip_network("192.168.0.0/22").overlaps(lab))
        self.assertFalse(admits("192.168.0.0/24", "192.168.2.43"), "a Home source alone must refuse an Infra node")
        self.assertFalse(admits("192.168.0.64/26", "192.168.0.13"))
        self.assertEqual(resolve("{{ lan_cidr | default('192.168.0.0/24') }}"), [lan_cidr(), "192.168.0.0/24"])
        with self.assertRaises(AssertionError):
            resolve("{{ some_other_var }}")
        ssh = {"from_ip": "{{ item.0 }}", "to_port": "{{ item.1.port }}"}
        task = {"loop": "{{ dev_worker_cluster_cidrs | product(p) | list }}", "vars": {"p": [{"port": "22"}]}}
        self.assertEqual(source_of(ssh, task), ("cluster", "dev_worker_cluster_cidrs", ("22",)))
        self.assertIsNone(source_of({"from_ip": "{{ item }}", "to_port": "1"}, {"loop": "{{ dev_worker_lan_cidr }}"})[0])
        self.assertIsNone(source_of({"from_ip": "{{ item }}", "to_port": "1"}, {"loop": "{{ x | map('y') }}"})[0])
        # an operator source that is not a /32, and an operator rule on another port than SSH
        self.assertFalse(only_32("192.168.2.0/24"))
        self.assertFalse(only_32("192.168.2.12/31"))
        self.assertTrue(only_32("192.168.2.13/32"))
        op = source_of({"from_ip": "{{ item }}", "to_port": "443"}, {"loop": "{{ dev_worker_operator_cidrs }}"})
        self.assertEqual(op, ("operator", "dev_worker_operator_cidrs", ("443",)))
        self.assertNotEqual(op[2], OPERATOR_PORTS)
        self.assertIsNone(source_of({"from_ip": "192.168.2.13", "to_port": "22"}, {"loop": "{{ dev_worker_operator_cidrs }}"})[0])


if __name__ == "__main__":
    unittest.main()