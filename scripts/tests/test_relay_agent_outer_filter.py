"""relay_agent_outer_filter: the host outer filter of the Relay agent VNets (stage S20e of the relay
VM-per-agent provider plan).

    python3 -m unittest discover -s scripts/tests -p "test_relay_agent_outer_filter.py" -v

Offline: no host, no Proxmox, no Ansible, and no `nft`. Pinned here:

  * the rendered table (scripts/relay_agent_outer_filter.py) for three sample subnets, against a copy typed
    by hand, so that any change to a rule shows up in review as a change to this file;
  * `verify`: the plan's CI measure. A missing rule fails; an accept with no destination fails, the one DHCP
    rule excepted; and the rule that keeps the table off the host's own traffic: both base chains are
    `policy accept` and hold only jumps guarded by the agent VNet names;
  * what the rules decide, with a small reader of exactly the grammar the renderer writes. It is this file's
    reading of nftables, not nftables: the role proves the file on the host before it loads it;
  * the host tool (ansible/roles/relay_agent_outer_filter/files/relay-agent-outer-filter.py), loaded as the
    real file and run against a fake `nft`, `unshare`, `systemctl` and `systemd-run`: the check and the
    dead-man timer;
  * the role: off by default and then inert, a load refused without the armed timer, the unit enabled only by
    a later converge, a rollback that is refused while a VM is attached, and site.yml, the justfile and the
    runbook carrying the role.
"""
import ast
import copy
import fnmatch
import hashlib
import importlib.util
import io
import ipaddress
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "edge"))
import agent_pins  # noqa: E402
import relay_agent_identity  # noqa: E402
import relay_agent_outer_filter as rof  # noqa: E402
import relay_agent_sdn  # noqa: E402

ROLE = ROOT / "ansible/roles/relay_agent_outer_filter"
TOOL = ROLE / "files/relay-agent-outer-filter.py"
UNIT_FILE = ROLE / "files/relay-agent-outer-filter.service"
RUNBOOK = ROOT / "docs/runbooks/relay-agent-outer-filter.md"

# No bytecode next to the tool: the role's files directory holds what is copied to the host and nothing else.
_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
try:
    _spec = importlib.util.spec_from_file_location("relay_agent_outer_filter_tool", TOOL)
    tool = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(tool)
finally:
    sys.dont_write_bytecode = _bytecode

# Test-only values, the same sample range as scripts/tests/test_relay_agent_sdn.py. They are NOT the estate's
# choice: the operator picks the three /24s after S21a.
SUBNETS = {
    "ai-node1": {"zone": "agentz1", "vnet": "agentv1", "cidr": "172.31.251.0/24", "gateway": "172.31.251.1",
                 "dhcp_start": "172.31.251.100"},
    "ai-node2": {"zone": "agentz2", "vnet": "agentv2", "cidr": "172.31.252.0/24", "gateway": "172.31.252.1",
                 "dhcp_start": "172.31.252.100"},
    "ai-node3": {"zone": "agentz3", "vnet": "agentv3", "cidr": "172.31.253.0/24", "gateway": "172.31.253.1",
                 "dhcp_start": "172.31.253.100"},
}
PINS = agent_pins.load_yaml(agent_pins.TABLE)
VMIDS = [9100, 9101, 9300]
ADDRESSES = {"ai-node1": "192.0.2.1", "ai-node2": "192.0.2.2", "ai-node3": "192.0.2.3"}
REGISTRY = ["192.168.2.36"]
MODEL = rof.build_model(SUBNETS, PINS, VMIDS, ADDRESSES, REGISTRY)
TEXT = rof.render_nft(MODEL)
FIRST = TEXT.partition("\ntable bridge relay_agent_ports {")[0]

# Plan A5 "Hard-deny set", typed from the plan a second time.
PLAN_HARD_DENY = [
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
    "192.0.0.0/24", "192.168.0.0/16", "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4",
]

# The table for the sample, typed by hand. Two spaces here stand for one tab in the file.
GOLDEN_BODY = """\
table inet relay_agent_outer
delete table inet relay_agent_outer
table bridge relay_agent_ports
delete table bridge relay_agent_ports
table arp relay_agent_arp
delete table arp relay_agent_arp

table inet relay_agent_outer {
  set hard_deny {
    type ipv4_addr
    flags interval
    elements = { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.0.0.0/24, 192.168.0.0/16, 198.18.0.0/15, 224.0.0.0/4, 240.0.0.0/4 }
  }

  set agent_fwbr {
    type ifname
    flags interval
    elements = { "fwbr9100i*", "fwbr9101i*", "fwbr9300i*" }
  }

  set agent_tap {
    type ifname
    flags interval
    elements = { "tap9100i*", "tap9101i*", "tap9300i*" }
  }

  chain drop_logged {
    limit rate 5/second burst 20 packets log prefix "relay-agent-outer drop: " level info
    counter drop
  }

  chain drop_registry {
    limit rate 5/second burst 20 packets log prefix "relay-agent-outer registry: " level info
    counter drop
  }

  chain forward_from_agent {
    meta nfproto ipv6 counter goto drop_logged
    ip daddr 192.168.2.36 counter goto drop_registry
    oifname != "vmbr0v2" counter goto drop_logged
    iifname "agentv1" ip saddr != 172.31.251.0/24 counter goto drop_logged
    iifname "agentv2" ip saddr != 172.31.252.0/24 counter goto drop_logged
    iifname "agentv3" ip saddr != 172.31.253.0/24 counter goto drop_logged
    ct state invalid counter goto drop_logged
    ct state new ct count over 4096 counter goto drop_logged
    ip daddr 192.168.2.51 tcp dport 443 ct state new limit rate 20/second burst 100 packets log prefix "relay-agent-outer new: " level info
    ip daddr 192.168.2.51 tcp dport 443 counter accept
    ip daddr @hard_deny counter goto drop_logged
    tcp dport 25 counter goto drop_logged
    udp dport 25 counter goto drop_logged
    tcp dport 53 counter goto drop_logged
    udp dport 53 counter goto drop_logged
    tcp dport 465 counter goto drop_logged
    udp dport 465 counter goto drop_logged
    tcp dport 587 counter goto drop_logged
    udp dport 587 counter goto drop_logged
    tcp dport 853 counter goto drop_logged
    udp dport 853 counter goto drop_logged
    ct state new limit rate 20/second burst 100 packets log prefix "relay-agent-outer new: " level info
  }

  chain forward_to_agent {
    meta nfproto ipv6 counter goto drop_logged
    oifname "agentv1" ip daddr 172.31.251.0/24 ct original ip daddr 192.168.2.51 ct original proto-dst 443 ct state established,related counter accept
    oifname "agentv2" ip daddr 172.31.252.0/24 ct original ip daddr 192.168.2.51 ct original proto-dst 443 ct state established,related counter accept
    oifname "agentv3" ip daddr 172.31.253.0/24 ct original ip daddr 192.168.2.51 ct original proto-dst 443 ct state established,related counter accept
    ct direction reply ct original ip daddr @hard_deny counter goto drop_logged
    ct direction reply ct original proto-dst { 25, 53, 465, 587, 853 } counter goto drop_logged
    oifname "agentv1" ip daddr 172.31.251.0/24 ct state established,related counter accept
    oifname "agentv2" ip daddr 172.31.252.0/24 ct state established,related counter accept
    oifname "agentv3" ip daddr 172.31.253.0/24 ct state established,related counter accept
    counter goto drop_logged
  }

  chain input_from_agent {
    meta nfproto ipv6 counter goto drop_logged
    udp sport 68 udp dport 67 counter accept
    ct state new ct count over 4096 counter goto drop_logged
    iifname "agentv1" ip saddr 172.31.251.0/24 ip daddr 172.31.251.1 udp dport 53 counter accept
    iifname "agentv1" ip saddr 172.31.251.0/24 ip daddr 172.31.251.1 tcp dport 53 counter accept
    iifname "agentv2" ip saddr 172.31.252.0/24 ip daddr 172.31.252.1 udp dport 53 counter accept
    iifname "agentv2" ip saddr 172.31.252.0/24 ip daddr 172.31.252.1 tcp dport 53 counter accept
    iifname "agentv3" ip saddr 172.31.253.0/24 ip daddr 172.31.253.1 udp dport 53 counter accept
    iifname "agentv3" ip saddr 172.31.253.0/24 ip daddr 172.31.253.1 tcp dport 53 counter accept
    counter goto drop_logged
  }

  chain forward {
    type filter hook forward priority 10; policy accept;
    iifname @agent_fwbr oifname != @agent_fwbr counter goto drop_logged
    iifname @agent_fwbr ct state new ct count over 8192 counter goto drop_logged
    iifname { "agentv1", "agentv2", "agentv3" } jump forward_from_agent
    oifname { "agentv1", "agentv2", "agentv3" } jump forward_to_agent
  }

  chain input {
    type filter hook input priority 10; policy accept;
    iifname @agent_fwbr counter goto drop_logged
    iifname @agent_tap counter goto drop_logged
    iifname { "agentv1", "agentv2", "agentv3" } jump input_from_agent
  }

  chain ct_zone_agent {
    type filter hook prerouting priority -300; policy accept;
    iifname @agent_fwbr counter ct zone set 1
  }

  chain snat_from_agent {
    type nat hook postrouting priority 100; policy accept;
    ip saddr 172.31.251.0/24 oifname "vmbr0v2" counter snat ip to 192.0.2.1
    ip saddr 172.31.252.0/24 oifname "vmbr0v2" counter snat ip to 192.0.2.2
    ip saddr 172.31.253.0/24 oifname "vmbr0v2" counter snat ip to 192.0.2.3
  }
}

table bridge relay_agent_ports {
  set agent_tap {
    type ifname
    flags interval
    elements = { "tap9100i*", "tap9101i*", "tap9300i*" }
  }

  set tap_address {
    type ifname . ipv4_addr
    elements = { "tap9100i0" . 172.31.251.100, "tap9101i0" . 172.31.251.101, "tap9300i0" . 172.31.251.102, "tap9100i0" . 172.31.252.100, "tap9101i0" . 172.31.252.101, "tap9300i0" . 172.31.252.102, "tap9100i0" . 172.31.253.100, "tap9101i0" . 172.31.253.101, "tap9300i0" . 172.31.253.102 }
  }

  set agent_fwbr {
    type ifname
    flags interval
    elements = { "fwbr9100i*", "fwbr9101i*", "fwbr9300i*" }
  }

  chain from_tap {
    ether type ip iifname . ip saddr @tap_address accept
    ether type ip ip saddr 0.0.0.0 udp sport 68 udp dport 67 accept
    ether type arp iifname . arp saddr ip @tap_address accept
    ether type arp arp operation request arp saddr ip 0.0.0.0 accept
    limit rate 5/second burst 20 packets log prefix "relay-agent-outer port: " level info
    counter drop
  }

  chain prerouting {
    type filter hook prerouting priority -300; policy accept;
    iifname @agent_tap jump from_tap
  }

  chain input {
    type filter hook input priority -300; policy accept;
    meta ibrname @agent_fwbr ether type arp counter drop
  }
}

table arp relay_agent_arp {
  set agent_tap {
    type ifname
    flags interval
    elements = { "tap9100i*", "tap9101i*", "tap9300i*" }
  }

  chain input {
    type filter hook input priority 0; policy accept;
    iifname @agent_tap counter drop
  }
}
"""


def tabbed(text):
    out = []
    for line in text.splitlines():
        body = line.lstrip(" ")
        out.append("\t" * ((len(line) - len(body)) // 2) + body)
    return "\n".join(out) + "\n"


def body_of(text):
    """The file without its comment header."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line and not line.startswith("#"))
    return "\n".join(lines[start:]) + "\n"


def rule_lines(text):
    """(index, line) of every rule line of the table `inet`: inside a chain, not the hook line."""
    out, chain = [], False
    for index, line in enumerate(text.splitlines()):
        stripped = line.strip()
        if stripped == "table bridge relay_agent_ports {":
            break
        if stripped.startswith("chain "):
            chain = True
        elif stripped == "}":
            chain = False
        elif chain and stripped and not stripped.startswith("type "):
            out.append((index, stripped))
    return out


def without_line(text, index):
    lines = text.splitlines()
    del lines[index]
    return "\n".join(lines) + "\n"


class Rendered(unittest.TestCase):
    def test_the_table_is_the_one_typed_by_hand(self):
        self.maxDiff = None
        self.assertEqual(tabbed(GOLDEN_BODY), body_of(TEXT))

    def test_the_hard_deny_set_is_the_plans_and_the_inner_layers(self):
        self.assertEqual(PLAN_HARD_DENY, list(rof.HARD_DENY))
        firewall = ROOT / "scripts/relay_agent_firewall.py"
        if firewall.exists():  # S21b's draft: the two layers must deny the same networks
            spec = importlib.util.spec_from_file_location("relay_agent_firewall_for_outer", firewall)
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            try:
                spec.loader.exec_module(module)
            finally:
                del sys.modules[spec.name]
            self.assertEqual(list(module.HARD_DENY), list(rof.HARD_DENY))

    def test_the_edge_pin_is_read_from_the_pin_table(self):
        self.assertEqual(((PINS["edge_vip"], "tcp", 443),), MODEL.edge)
        self.assertEqual("192.168.2.51", PINS["edge_vip"])

    def test_it_is_plain_lf_text_that_replaces_the_table_in_one_transaction(self):
        self.assertNotIn("\r", TEXT)
        self.assertTrue(TEXT.endswith("}\n"))
        self.assertTrue(TEXT.startswith("#!/usr/sbin/nft -f\n"))
        statements = [line for line in TEXT.splitlines() if line and not line.startswith(("#", "\t", "}"))]
        self.assertEqual(["table inet relay_agent_outer", "delete table inet relay_agent_outer",
                          "table bridge relay_agent_ports", "delete table bridge relay_agent_ports",
                          "table arp relay_agent_arp", "delete table arp relay_agent_arp",
                          "table inet relay_agent_outer {", "table bridge relay_agent_ports {", "table arp relay_agent_arp {"], statements)
        self.assertNotIn("flush", body_of(TEXT))

    def test_the_header_names_each_host(self):
        for node, row in SUBNETS.items():
            self.assertIn(f"#   {node}: bridge {row['vnet']}, {row['cidr']}, gateway {row['gateway']}", TEXT)

    def test_the_sysctl_file_disables_ipv6_on_each_bridge_and_nothing_else(self):
        lines = [line for line in rof.render_sysctl(MODEL).splitlines() if not line.startswith("#")]
        self.assertEqual([f"-net.ipv6.conf.agentv{n}.disable_ipv6 = 1" for n in (1, 2, 3)], lines)
        for line in lines:
            self.assertTrue(tool.SYSCTL_LINE.match(line), line)

    def test_the_hash_file_is_the_hash_of_the_table_bytes(self):
        files = rof.render_files(MODEL)
        digest = hashlib.sha256(files[rof.NFT_FILE].encode("utf-8")).hexdigest()
        self.assertEqual(f"{digest}  relay-agent-outer.nft\n", files[rof.HASH_FILE])
        self.assertEqual(TEXT, files[rof.NFT_FILE])

    def test_log_prefixes_fit_the_kernel_limit(self):
        for prefix in (rof.NEW_PREFIX, rof.DROP_PREFIX, rof.REGISTRY_PREFIX, rof.PORTS_PREFIX):
            self.assertLess(len(prefix), 64)
            self.assertTrue(prefix.startswith("relay-agent-outer "))

    def test_an_incomplete_list_cannot_be_rendered(self):
        subnets = {node: dict(row) for node, row in SUBNETS.items()}
        subnets["ai-node2"]["cidr"] = None
        with self.assertRaises(rof.OuterFilterError) as caught:
            rof.build_model(subnets, PINS, VMIDS, ADDRESSES, REGISTRY)
        self.assertIn("hosts.ai-node2", caught.exception.errors[0])
        for vmids in ([], [99], [None], ["9100"], range(9000, 9000 + rof.MAX_VMIDS + 1)):
            with self.assertRaises(rof.OuterFilterError):
                rof.build_model(SUBNETS, PINS, vmids, ADDRESSES, REGISTRY)
        for addresses in ({}, ADDRESSES | {"ai-node2": None}, ADDRESSES | {"ai-node2": "ai-node2.example"}):
            with self.assertRaisesRegex(rof.OuterFilterError, "inventory/hosts.yml names no IPv4 address"):
                rof.build_model(SUBNETS, PINS, VMIDS, addresses, REGISTRY)

    def test_a_vnet_named_like_the_lan_bridge_or_holding_the_edge_pin_is_refused(self):
        for bridge in ("vmbr0", "vmbr0v2"):
            subnets = {node: dict(row) for node, row in SUBNETS.items()}
            subnets["ai-node1"]["vnet"] = bridge
            with self.assertRaisesRegex(rof.OuterFilterError, f"{bridge} is a bridge of the LAN"):
                rof.build_model(subnets, PINS, VMIDS, ADDRESSES, REGISTRY)
        subnets = {node: dict(row) for node, row in SUBNETS.items()}
        subnets["ai-node1"].update(cidr="192.168.2.0/24", gateway="192.168.2.1", dhcp_start="192.168.2.100")
        with self.assertRaises(rof.OuterFilterError) as caught:
            rof.build_model(subnets, PINS, VMIDS, ADDRESSES, REGISTRY)
        self.assertIn("inside the agent VNet", " ".join(caught.exception.errors))

    def test_the_registrys_address_is_the_inventorys_and_cannot_be_missing_a_guest_or_a_pin(self):
        inventory = agent_pins.load_yaml(agent_pins.INVENTORY)["all"]["children"]["registry"]["hosts"]
        self.assertEqual(REGISTRY, [row["relay_agent_lan_address"] for row in inventory.values()])
        self.assertEqual(tuple(REGISTRY), rof.load_model().registry)
        self.assertIn(REGISTRY[0], agent_pins.DENIED_ADDRESSES, "nor can it become a pin (scripts/edge/agent_pins.py)")
        for registry in ([], [None], ["registry.example"]):
            with self.assertRaisesRegex(rof.OuterFilterError, "names no IPv4 address of the LAN registry"):
                rof.build_model(SUBNETS, PINS, VMIDS, ADDRESSES, registry)
        with self.assertRaisesRegex(rof.OuterFilterError, "is inside an agent VNet"):
            rof.build_model(SUBNETS, PINS, VMIDS, ADDRESSES, ["172.31.253.9"])
        with self.assertRaisesRegex(rof.OuterFilterError, "is the LAN registry, which no agent may reach"):
            rof.build_model(SUBNETS, PINS, VMIDS, ADDRESSES, [PINS["edge_vip"]])


class LanAddress(unittest.TestCase):
    """The address with which a host's agents leave it has a key of its own in the inventory, and so has the registry's, which they may
    not reach. The hosts compare the table by its hash, so a machine that gets another `ansible_host` must not make another table."""

    HOSTS, REGISTRY = ("ai-node1", "ai-node2", "ai-node3"), "ai-registry"

    @staticmethod
    def rows(inventory):
        """[(name, row)] of the machines whose address is in the table."""
        return [item for group in ("pve_nodes", "registry") for item in inventory["all"]["children"][group]["hosts"].items()]

    @classmethod
    def inventory_with(cls, change):
        """The committed inventory, with `change(name, row)` made to the row of each of these machines."""
        real, inventory = agent_pins.load_yaml, agent_pins.load_yaml(agent_pins.INVENTORY)
        for name, row in cls.rows(inventory):
            change(name, row)
        return mock.patch.object(agent_pins, "load_yaml", lambda path: inventory if path == agent_pins.INVENTORY else real(path))

    def test_ansible_host_alone_does_not_move_the_table(self):
        for moved in (("ai-node2",), (self.REGISTRY,), (*self.HOSTS, self.REGISTRY)):
            def move(node, row, moved=moved):
                if node in moved:
                    row["ansible_host"] = "192.0.2." + row["ansible_host"].rpartition(".")[2]

            with self.subTest(moved), self.inventory_with(move):
                self.assertEqual(set(moved), {name for name, row in self.rows(agent_pins.load_yaml(agent_pins.INVENTORY))
                                              if row["ansible_host"].startswith("192.0.2.")})
                for path, text in rof.render_files(rof.load_model()).items():
                    self.assertEqual(path.read_bytes(), text.encode("utf-8"), path.name)
                self.assertEqual(0, rof.check()[0])
                self.assertEqual([row["address"] for row in rof.host_rules().values()], [v.address for v in rof.load_model().vnets])

    def test_the_key_moves_it(self):
        committed = {v.node: v for v in rof.load_model().vnets}
        for moved, old, line in (
                ("ai-node2", committed["ai-node2"].address, f'\t\tip saddr {committed["ai-node2"].cidr} oifname "vmbr0v2" counter snat ip to %s'),
                (self.REGISTRY, REGISTRY[0], "\t\tip daddr %s counter goto drop_registry")):
            def change(name, row, moved=moved):
                if name == moved:
                    row["relay_agent_lan_address"] = "192.0.2.3"

            with self.subTest(moved), self.inventory_with(change):
                files = rof.render_files(rof.load_model())
                self.assertEqual(1, rof.check()[0])
                before, after = rof.NFT_FILE.read_text(encoding="utf-8").splitlines(), files[rof.NFT_FILE].splitlines()
                self.assertEqual([(a, b) for a, b in zip(before, after, strict=True) if a != b], [(line % old, line % "192.0.2.3")])
                self.assertNotEqual(rof.HASH_FILE.read_text(encoding="utf-8"), files[rof.HASH_FILE])

    def test_a_host_without_the_key_is_an_error_and_not_its_ansible_host(self):
        for gone in self.HOSTS:
            with self.subTest(gone), self.inventory_with(lambda node, row, gone=gone: node == gone and row.pop("relay_agent_lan_address")):
                with self.assertRaises(rof.OuterFilterError) as caught:
                    rof.load_model()
                self.assertEqual([f"hosts.{gone}: inventory/hosts.yml names no IPv4 address of this host for its agents to leave with "
                                  "(relay_agent_lan_address)"], caught.exception.errors)
                self.assertEqual(1, rof.check()[0])

    def test_a_registry_without_the_key_is_an_error_and_not_its_ansible_host(self):
        with self.inventory_with(lambda name, row: name == self.REGISTRY and row.pop("relay_agent_lan_address")):
            with self.assertRaises(rof.OuterFilterError) as caught:
                rof.load_model()
            self.assertEqual(["inventory/hosts.yml names no IPv4 address of the LAN registry (group `registry`, relay_agent_lan_address)"],
                             caught.exception.errors)
            self.assertEqual(1, rof.check()[0])

    def test_the_rule_sets_page_refuses_such_a_host_with_the_same_words(self):
        """host_rules() reads the inventory by itself. A row without the key, with a value that is no address, and an empty row."""
        real = agent_pins.load_yaml(agent_pins.INVENTORY)
        rows = real["all"]["children"]["pve_nodes"]["hosts"]
        for gone in self.HOSTS:
            without = {key: value for key, value in rows[gone].items() if key != "relay_agent_lan_address"}
            for row in (without, without | {"relay_agent_lan_address": "ai-node.example"}, {}, None):
                inventory = copy.deepcopy(real)
                inventory["all"]["children"]["pve_nodes"]["hosts"][gone] = row
                with self.subTest(host=gone, row=row):
                    with self.assertRaises(rof.OuterFilterError) as caught:
                        rof.host_rules(inventory)
                    self.assertEqual([f"hosts.{gone}: inventory/hosts.yml names no IPv4 address of this host for its agents to leave "
                                      "with (relay_agent_lan_address)"], caught.exception.errors)

    def test_the_key_is_the_machines_address(self):
        """The renderer does not compare the two (above). That they are one is what this and the site values' check hold."""
        machines = dict(self.rows(agent_pins.load_yaml(agent_pins.INVENTORY)))
        self.assertEqual([*self.HOSTS, self.REGISTRY], sorted(machines))
        self.assertEqual({name: row["relay_agent_lan_address"] for name, row in machines.items()},
                         {name: row["ansible_host"] for name, row in machines.items()})


class Verify(unittest.TestCase):
    """The plan's CI measure. Each test changes ONE thing in a good table and expects a finding."""

    def refused(self, text, needle):
        found = rof.verify(text, MODEL)
        self.assertTrue(found, "the change was accepted")
        self.assertTrue(any(needle in line for line in found), found)

    def test_the_rendered_table_is_good(self):
        self.assertEqual([], rof.verify(TEXT, MODEL))

    def test_every_single_missing_rule_fails(self):
        rules = rule_lines(TEXT)
        self.assertEqual(57, len(rules))
        for index, rule in rules:
            found = rof.verify(without_line(TEXT, index), MODEL)
            self.assertTrue(any("missing rule" in line and rule in line for line in found), (rule, found))

    def test_every_accept_but_dhcp_names_a_destination(self):
        accepts = [(i, rule) for i, rule in rule_lines(TEXT) if rule.endswith(" accept")]
        self.assertEqual(14, len(accepts))
        without_destination = [rule for _, rule in accepts if "ip daddr " not in rule]
        self.assertEqual([rof.DHCP_RULE], without_destination)
        for index, rule in accepts:
            if rule == rof.DHCP_RULE:
                continue
            stripped = re.sub(r"(ct original )?ip daddr \S+ ", "", rule)
            lines = TEXT.splitlines()
            lines[index] = "\t\t" + stripped
            self.refused("\n".join(lines) + "\n", "an accept with no destination")

    def test_an_added_accept_with_no_destination_fails_in_every_chain(self):
        for chain in (rof.FROM_CHAIN, rof.TO_CHAIN, rof.INPUT_CHAIN):
            for rule in ("counter accept", "tcp dport 22 counter accept", 'iifname "agentv3" accept',
                         "ip saddr 172.31.253.0/24 accept", "ct state established,related accept"):
                text = TEXT.replace(f"\tchain {chain} {{\n", f"\tchain {chain} {{\n\t\t{rule}\n")
                self.refused(text, "an accept with no destination")

    def test_the_dhcp_exemption_is_one_exact_rule_in_one_chain(self):
        self.refused(TEXT.replace(rof.DHCP_RULE, "udp dport 67 counter accept"), "an accept with no destination")
        self.refused(TEXT.replace(rof.DHCP_RULE, "udp sport 68 udp dport 53 counter accept"),
                     "an accept with no destination")
        moved = TEXT.replace(f"\tchain {rof.FROM_CHAIN} {{\n", f"\tchain {rof.FROM_CHAIN} {{\n\t\t{rof.DHCP_RULE}\n")
        self.refused(moved, "an accept with no destination")
        twice = TEXT.replace(f"\t\t{rof.DHCP_RULE}\n", f"\t\t{rof.DHCP_RULE}\n\t\t{rof.DHCP_RULE}\n")
        self.refused(twice, "exactly once, found 2")

    def test_an_accept_to_a_set_or_a_wide_network_fails(self):
        base = "ip daddr 192.168.2.51 tcp dport 443 counter accept"
        self.refused(TEXT.replace(base, "ip daddr @hard_deny tcp dport 443 counter accept"), "not an IPv4 address")
        self.refused(TEXT.replace(base, "ip daddr 192.168.0.0/16 tcp dport 443 counter accept"), "wider than a /24")
        self.refused(TEXT.replace(base, "ip daddr 0.0.0.0/0 tcp dport 443 counter accept"), "wider than a /24")

    def test_a_base_chain_must_be_policy_accept(self):
        for name in ("forward", "input"):
            hook = rof.BASE_CHAINS[name]
            self.refused(TEXT.replace(hook, hook.replace("policy accept", "policy drop")), f"base chain {name}: hook")

    def test_a_base_chain_holds_only_jumps_guarded_by_the_agent_vnets(self):
        # Added after the firewall-bridge guard, in each base chain.
        for name in ("forward", "input"):
            guard = f"\t\t{rof.FWBR_RULES[name]}\n"
            self.assertEqual(1, TEXT.count(guard))
            for rule in ("ip daddr @hard_deny counter goto drop_logged", "ct state invalid drop",
                         "jump forward_from_agent", 'iifname "vmbr0v2" jump forward_from_agent',
                         "meta nfproto ipv6 drop", 'iifname "tap*" counter goto drop_logged',
                         'iifname "fwbr*" counter goto drop_logged', 'iifname "vmbr0v2" counter goto drop_logged',
                         "iifname @hard_deny counter goto drop_logged",
                         'oifname "fwbr*" counter goto drop_logged'):
                self.refused(TEXT.replace(guard, f"{guard}\t\t{rule}\n"), "not a jump guarded by the agent VNet names")

    def test_the_firewall_bridge_guard_is_the_first_rule_of_each_base_chain_and_exact(self):
        # A guest NIC with firewall=1 sits behind fwbr<vmid>i<n>, a host device: what the host's IP stack
        # receives on it, or routes from it, never passes a VNet guard. One fixed rule per base chain.
        self.assertEqual({"forward": "iifname @agent_fwbr oifname != @agent_fwbr counter goto drop_logged",
                          "input": "iifname @agent_fwbr counter goto drop_logged"}, rof.FWBR_RULES)
        chains = rof.parse_nft(TEXT).chains
        for name in ("forward", "input"):
            self.assertEqual(rof.FWBR_RULES[name], chains[name]["rules"][0])
            guard = f"\t\t{rof.FWBR_RULES[name]}\n"
            # Missing, moved below the jumps, or widened: each is refused.
            self.refused(TEXT.replace(guard, ""), "the first rule must be the firewall-bridge guard")
            hook = f"\t\t{rof.BASE_CHAINS[name]}\n"
            first_jump = TEXT[TEXT.index(hook + guard) + len(hook + guard):].split("\n", 1)[0] + "\n"
            moved = TEXT.replace(hook + guard + first_jump, hook + first_jump + guard)
            self.assertNotEqual(TEXT, moved)
            self.refused(moved, "the first rule must be the firewall-bridge guard")
            for other in ("iifname @agent_fwbr counter accept", "iifname @agent_fwbr counter drop",
                          "iifname @agent_fwbr limit rate 5/second burst 20 packets counter goto drop_logged",
                          'iifname "fwbr*" counter goto drop_logged', 'iifname "fwbr*" oifname != "fwbr*" counter goto drop_logged',
                          'iifname "fwbr100i0" counter goto drop_logged', 'iifname "fw*" counter goto drop_logged',
                          'iifname "*" counter goto drop_logged', "counter goto drop_logged"):
                if other == rof.FWBR_RULES[name]:
                    continue
                self.refused(TEXT.replace(guard, f"\t\t{other}\n"), "the first rule must be the firewall-bridge guard")
        # The forward guard must leave bridged frames alone: without the oifname test it is the input rule.
        self.assertNotEqual(rof.FWBR_RULES["forward"], rof.FWBR_RULES["input"])
        self.assertIn("oifname != @agent_fwbr", rof.FWBR_RULES["forward"])

    def test_the_tap_guard_is_the_second_rule_of_input_and_of_no_other_chain(self):
        # What a bridge hands to the host itself comes in on the tap: neither the firewall-bridge guard nor a VNet's jump names it.
        rule, guard = f"\t\t{rof.TAP_RULE}\n", f"\t\t{rof.FWBR_RULES['input']}\n"
        self.assertEqual("iifname @agent_tap counter goto drop_logged", rof.TAP_RULE)
        self.assertEqual(1, TEXT.count(rule))
        self.refused(TEXT.replace(rule, ""), "missing rule: " + rof.TAP_RULE)
        jump = '\t\tiifname { "agentv1", "agentv2", "agentv3" } jump input_from_agent\n'
        for moved in (TEXT.replace(guard + rule, rule + guard), TEXT.replace(rule + jump, jump + rule), TEXT.replace(rule, rule + rule),
                      TEXT.replace(f"\t\t{rof.FWBR_COUNT_RULE}\n", f"\t\t{rof.FWBR_COUNT_RULE}\n{rule}"),
                      TEXT.replace(f"\t\t{rof.FWBR_COUNT_RULE}\n", rule)):
            self.assertNotEqual(TEXT, moved)
            self.refused(moved, "not a jump guarded by the agent VNet names: iifname @agent_")
        for other in ("iifname @agent_tap counter accept", 'iifname "tap*" counter goto drop_logged', "iifname @agent_tap counter drop"):
            self.refused(TEXT.replace(rule, f"\t\t{other}\n"), "not a jump guarded by the agent VNet names")

    def test_the_sets_of_tap_devices_are_the_agent_vmids_and_nobody_elses(self):
        elements = '{ "tap9100i*", "tap9101i*", "tap9300i*" }'
        parts = re.split(r"\n(?=table (?:bridge|arp) \w+ \{)", TEXT)
        self.assertEqual([1, 1, 1], [part.count(elements) for part in parts], "one in each table")
        for index in range(3):
            for wide in ('"tap*"', '"tap91*"', '"tap910*"', '"vmbr0v2"', '"tap9100*"', '"fwbr9100i*"'):
                text = [part.replace(elements, "{ " + wide + " }") if place == index else part for place, part in enumerate(parts)]
                self.refused("\n".join(text), "is not the tap devices of one VMID")
            text = [part.replace(elements, elements.replace("}", ', "tap4003i*" }')) if place == index else part
                    for place, part in enumerate(parts)]
            self.assertTrue(rof.verify("\n".join(text), MODEL))
        self.refused(TEXT.replace("\tset agent_tap {", "\tset other {", 1), "sets: expected")

    def test_the_firewall_bridge_set_is_the_agent_vmids_and_nobody_elses(self):
        elements = '{ "fwbr9100i*", "fwbr9101i*", "fwbr9300i*" }'
        self.assertEqual(2, TEXT.count(elements), "one in each table")
        # Wider than one VMID: another guest's bridge would be judged. `fwbr910*` is VMID 910 too.
        for wide in ('"fwbr*"', '"fwbr91*"', '"fwbr910*"', '"vmbr0v2"', '"fwbr9100*"', '"tap9100i*"'):
            self.refused(TEXT.replace(elements, "{ " + wide + " }"), "is not the firewall bridge of one VMID")
        for other in ('{ "fwbr9100i*", "fwbr9300i*" }', '{ "fwbr9100i*", "fwbr9101i*", "fwbr9300i*", "fwbr4003i*" }'):
            self.refused(TEXT.replace(elements, other), "is not exactly the firewall bridges of the agent VMIDs")
        self.refused(TEXT.replace("\tset agent_fwbr {", "\tset other {"), "sets: expected")
        # The second table has a set of its own.
        first, second = FIRST, TEXT[len(FIRST):]
        for other, found in (('"fwbr*"', "is not the firewall bridge of one VMID"), ('"vmbr0v2"', "is not the firewall bridge of one VMID"),
                             ('"fwbr9100i*", "fwbr4003i*"', "is not the one of the inputs")):
            self.refused(first + second.replace('"fwbr9100i*"', other), found)

    def test_the_committed_set_holds_no_control_plane_and_no_guest_of_the_estate(self):
        identity, _vnets = relay_agent_identity.load(complete=True)
        vmids = rof.agent_vmids(identity)
        bands = identity["vmid"]
        for vmid in (bands["agent_band"]["lower"], bands["agent_band"]["upper"], bands["build_band"]["upper"], bands["template"]):
            self.assertIn(vmid, vmids)
        self.assertFalse([v for v in vmids if relay_agent_identity.ESTATE_VMIDS[0] <= v <= relay_agent_identity.ESTATE_VMIDS[1]])
        # The three Talos control planes, from the module that makes them.
        planes = {int(v) for v in re.findall(r"\b(400\d)\b", (ROOT / "kubernetes/infra/variables.tf").read_text(encoding="utf-8"))}
        self.assertEqual({4001, 4002, 4003}, planes)
        self.assertFalse(planes & set(vmids))

    def test_no_vnet_can_be_named_like_a_firewall_bridge(self):
        # The guard matches by name prefix; S20b's validator keeps the prefix for Proxmox.
        self.assertIn("fwbr", relay_agent_sdn.RESERVED_PREFIXES)

    def test_a_guard_that_names_another_interface_or_misses_a_vnet_fails(self):
        guard = '{ "agentv1", "agentv2", "agentv3" }'
        self.refused(TEXT.replace(guard, '{ "agentv1", "agentv2", "agentv3", "vmbr0v2" }'), "guards [")
        self.refused(TEXT.replace(guard, '{ "agentv1", "agentv3" }'), "guards [")

    def test_no_other_hook_and_no_other_statement(self):
        extra = "\n\tchain output {\n\t\ttype filter hook output priority 10; policy accept;\n\t}\n}\n"
        self.refused(FIRST[: FIRST.rindex("}")] + extra.lstrip("\n"), "unexpected chain output")
        hooked = TEXT.replace(f"\tchain {rof.TO_CHAIN} {{\n",
                              f"\tchain {rof.TO_CHAIN} {{\n\t\ttype nat hook postrouting priority 100;\n")
        self.refused(hooked, "has a hook")
        self.refused("flush ruleset\n" + TEXT, "outside the table block")
        self.refused(TEXT + "table ip nat {\n}\n", "table arp relay_agent_arp is not the one of the inputs")
        self.refused("table ip nat {\n}\n" + TEXT, "outside the table block")

    def test_only_an_agent_24_is_translated_and_only_to_its_own_host(self):
        rule = 'ip saddr 172.31.253.0/24 oifname "vmbr0v2" counter snat ip to 192.0.2.3'
        self.assertEqual(1, TEXT.count(rule))
        for other in ('ip saddr 192.168.0.0/24 oifname "vmbr0v2" counter snat ip to 192.0.2.3',      # the LAN
                      'ip saddr 172.31.253.0/24 oifname "enp99s0" counter snat ip to 192.0.2.3',   # the storage link
                      'ip saddr 172.31.253.0/24 oifname "vmbr0" counter snat ip to 192.0.2.3',     # the bridge of the other guests
                      'ip saddr 172.31.253.0/24 counter snat ip to 192.0.2.3',                     # every interface
                      'ip saddr 172.31.253.0/24 oifname "vmbr0v2" counter snat ip to 192.0.2.1',     # another host's address
                      'oifname "vmbr0v2" counter masquerade'):
            self.refused(TEXT.replace(rule, other), "not one agent /24 leaving through vmbr0v2")
            self.refused(TEXT.replace(rule, f"{rule}\n\t\t{other}"), "not one agent /24 leaving through vmbr0v2")
        hook = rof.NETWORK_CHAINS["snat_from_agent"]
        self.refused(TEXT.replace(hook, hook.replace("100", "-100")), "chain snat_from_agent: hook line")

    def test_only_an_agent_vms_firewall_bridge_gets_a_conntrack_zone(self):
        # Proxmox's own form of this rule names `fwbr+`: every guest of the host, the control planes included.
        self.assertEqual(1, TEXT.count(rof.CT_RULE))
        for other in ('iifname "fwbr*" counter ct zone set 1', "ct zone set 1", 'iifname "vmbr0v2" ct zone set 1'):
            self.refused(TEXT.replace(rof.CT_RULE, other), "only the agent VMs' firewall bridges get a zone")
            self.refused(TEXT.replace(rof.CT_RULE, f"{rof.CT_RULE}\n\t\t{other}"), "only the agent VMs' firewall bridges")

    def test_proxmox_writes_neither_because_snat_is_off_in_the_sdn_module(self):
        guard = (ROOT / "kubernetes/infra/relay-agent-sdn/guard.tf").read_text(encoding="utf-8")
        self.assertRegex(guard, r"(?m)^    snat          = false$")
        self.assertIn("snat = local.fixed.snat", (ROOT / "kubernetes/infra/relay-agent-sdn/main.tf").read_text(encoding="utf-8"))

    def test_a_rate_limit_never_shares_a_rule_with_a_verdict(self):
        for prefix in (rof.DROP_PREFIX, rof.REGISTRY_PREFIX):
            log = f'log prefix "{prefix}" level info\n\t\t'
            self.assertIn(log + "counter drop\n", TEXT)
            self.refused(TEXT.replace(log + "counter drop\n", log + "limit rate 5/second burst 20 packets counter drop\n"),
                         "lets the excess through")
            self.refused(TEXT.replace(log, log.replace("info\n", "info drop\n")), "lets the excess through")

    def test_a_drop_that_is_not_logged_fails(self):
        self.refused(TEXT.replace("meta nfproto ipv6 counter goto drop_logged", "meta nfproto ipv6 counter drop", 1),
                     "is not logged")

    def test_the_registrys_drop_stands_before_every_other_ipv4_rule(self):
        rule = "\t\tip daddr 192.168.2.36 counter goto drop_registry\n"
        self.assertEqual(1, TEXT.count(rule))
        first = "the first rules must be the LAN registry's"
        self.refused(TEXT.replace(rule, ""), first)
        accept = "\t\tip daddr 192.168.2.51 tcp dport 443 counter accept\n"
        self.refused(TEXT.replace(rule, "").replace(accept, accept + rule), first)
        self.refused(TEXT.replace(rule, rule.replace("counter ", "")), first)
        self.refused(TEXT.replace(rule, rule.replace("drop_registry", "drop_logged")), first)
        # No accept may cover it, wherever it stands and whatever port it names.
        for allow in ("ip daddr 192.168.2.36 tcp dport 443 counter accept", "ip daddr 192.168.2.0/24 counter accept"):
            self.refused(TEXT.replace(accept, accept + f"\t\t{allow}\n"), "an accept to the LAN registry 192.168.2.36")

    def test_the_hard_deny_set_is_compared_with_the_plan(self):
        self.refused(TEXT.replace("100.64.0.0/10, ", ""), "set hard_deny differs")
        self.refused(TEXT.replace("192.168.0.0/16", "192.168.0.0/23"), "set hard_deny differs")

    def test_the_order_of_the_rules_is_part_of_the_table(self):
        accept = "\t\tip daddr 192.168.2.51 tcp dport 443 counter accept\n"
        deny = "\t\tip daddr @hard_deny counter goto drop_logged\n"
        self.assertIn(accept, TEXT)
        self.refused(TEXT.replace(accept, "").replace(deny, deny + accept), "out of order")

    def test_a_rule_that_is_there_twice_is_not_the_table(self):
        for index, rule in rule_lines(TEXT):
            lines = TEXT.split("\n")
            self.assertTrue(rof.verify("\n".join(lines[:index + 1] + lines[index:]), MODEL), rule)
        deny = "\t\tip daddr @hard_deny counter goto drop_logged\n"
        self.refused(TEXT.replace(deny, deny + deny), "out of order or doubled")

    def test_a_carriage_return_fails(self):
        self.refused(TEXT.replace("\n", "\r\n"), "carriage return")


class Packet:
    def __init__(self, iif, oif=None, saddr="172.31.253.100", daddr="1.1.1.1", proto="tcp", sport=40000,
                 dport=443, ct="new", family=4, held=1):
        self.iif, self.oif, self.family = iif, oif, family
        self.saddr = ipaddress.ip_address(saddr) if family == 4 else saddr
        self.daddr = ipaddress.ip_address(daddr) if family == 4 else daddr
        self.proto, self.sport, self.dport, self.ct = proto, sport, dport, ct
        self.held = held  # the connections a counting rule has seen that still have an entry, with this one
        # conntrack's view: a packet that is not the first of its connection is an answer here.
        self.reply = ct != "new"
        self.asked = (self.saddr, sport) if self.reply else (self.daddr, dport)


class Reader:
    """Decides one packet with the rendered text. It knows the renderer's grammar and fails on any other word,
    so a new kind of rule cannot be rendered without this reader, and a test, learning it."""

    MATCHERS = [
        (r"meta nfproto ipv6", lambda p, m, r: p.family == 6),
        # A trailing `*` is nft's interface-name prefix match. A packet with no outgoing interface (the input
        # hook) has the name None, which is equal to nothing.
        (r"(iifname|oifname) != @agent_fwbr", lambda p, m, r: not (getattr(p, m[1][:3]) or "").startswith(r.fwbr)),
        (r"(iifname|oifname) @agent_fwbr", lambda p, m, r: (getattr(p, m[1][:3]) or "").startswith(r.fwbr)),
        (r"iifname @agent_tap", lambda p, m, r: (p.iif or "").startswith(r.tap)),
        (r'(iifname|oifname) != "(\w+)"', lambda p, m, r: getattr(p, m[1][:3]) != m[2]),
        (r'(iifname|oifname) "(\w+)"', lambda p, m, r: getattr(p, m[1][:3]) == m[2]),
        (r"(iifname|oifname) \{ ([^}]*) \}",
         lambda p, m, r: getattr(p, m[1][:3]) in re.findall(r'"(\w+)"', m[2])),
        (r"ip (saddr|daddr) != ([\d./]+)",
         lambda p, m, r: p.family == 4 and getattr(p, m[1]) not in ipaddress.ip_network(m[2])),
        (r"ip (saddr|daddr) @hard_deny",
         lambda p, m, r: p.family == 4 and any(getattr(p, m[1]) in net for net in r.hard_deny)),
        (r"ip (saddr|daddr) ([\d./]+)",
         lambda p, m, r: p.family == 4 and getattr(p, m[1]) in ipaddress.ip_network(m[2])),
        (r"(tcp|udp) (sport|dport) (\d+)", lambda p, m, r: p.proto == m[1] and getattr(p, m[2]) == int(m[3])),
        (r"ct state ([a-z,]+)", lambda p, m, r: p.ct in m[1].split(",")),
        (r"ct direction reply", lambda p, m, r: p.reply),
        (r"ct count over (\d+)", lambda p, m, r: p.held > int(m[1])),
        (r"ct original ip daddr @hard_deny",
         lambda p, m, r: p.family == 4 and any(p.asked[0] in net for net in r.hard_deny)),
        (r"ct original ip daddr ([\d./]+)", lambda p, m, r: p.family == 4 and p.asked[0] in ipaddress.ip_network(m[1])),
        (r"ct original proto-dst (\d+)", lambda p, m, r: p.asked[1] == int(m[1])),
        (r"ct original proto-dst \{ ([\d, ]+) \}", lambda p, m, r: p.asked[1] in map(int, m[1].split(", "))),
        (r"limit rate \S+ burst \d+ packets", lambda p, m, r: True),
        (r"counter", lambda p, m, r: True),
    ]

    def __init__(self, text):
        parsed = rof.parse_nft(text)
        assert not parsed.errors, parsed.errors
        self.chains = parsed.chains
        elements = parsed.sets["hard_deny"][2][len("elements = "):].strip("{} ")
        self.hard_deny = [ipaddress.ip_network(item.strip()) for item in elements.split(",")]
        self.fwbr = tuple(re.findall(r'"(\w+)\*"', parsed.sets["agent_fwbr"][2]))
        self.tap = tuple(re.findall(r'"(\w+)\*"', parsed.sets["agent_tap"][2]))
        assert self.fwbr and self.tap, parsed.sets
        self.logs = []
        self.changes = []  # what the two chains that change a packet did to it

    def chain(self, name, packet):
        for rule in self.chains[name]["rules"]:
            verdict = self.rule(rule, packet)
            if verdict is not None:
                return verdict
        return None

    def rule(self, rule, packet):
        rest = rule
        while rest:
            rest = rest.lstrip()
            log = re.match(r'log prefix "([^"]*)" level info', rest)
            if log:
                self.logs.append(log[1])
                rest = rest[log.end():]
                continue
            change = re.match(r"(ct zone set \d+|snat ip to [\d.]+)$", rest)
            if change:
                self.changes.append(change[1])
                return None
            verdict = re.match(r"(accept|drop)$", rest)
            if verdict:
                return verdict[1]
            go = re.match(r"(goto|jump) (\w+)$", rest)
            if go:
                inner = self.chain(go[2], packet)
                if go[1] == "goto":
                    return inner or "policy"
                return inner
            for pattern, test in self.MATCHERS:
                match = re.match(pattern + r"(?= |$)", rest)
                if match:
                    if not test(packet, match, self):
                        return None
                    rest = rest[match.end():]
                    break
            else:
                raise AssertionError(f"the reader does not know: {rest!r} (in {rule!r})")
        return None

    def decide(self, hook, packet):
        self.logs, self.changes = [], []
        policy = re.search(r"policy (\w+);", self.chains[hook]["hook"])[1]
        verdict = self.chain(hook, packet)
        return policy if verdict in (None, "policy") else verdict


class Decisions(unittest.TestCase):
    """Plan A5 "Outer layer", rule by rule, on the sample. `agentv3` is ai-node3's VNet, 172.31.253.0/24."""

    @classmethod
    def setUpClass(cls):
        cls.reader = Reader(TEXT)

    def decide(self, hook, **packet):
        verdict = self.reader.decide(hook, Packet(**packet))
        return verdict, list(self.reader.logs)

    def test_the_reader_understands_every_rule(self):
        probe = Packet("agentv3", "vmbr0v2")
        for name, chain in self.reader.chains.items():
            for rule in chain["rules"]:
                self.reader.rule(rule, probe)

    def changed(self, chain, **packet):
        self.assertEqual("accept", self.reader.decide(chain, Packet(**packet)))
        return list(self.reader.changes)

    def test_an_agent_leaves_with_its_hosts_address_and_nobody_else_is_translated(self):
        self.assertEqual(["snat ip to 192.0.2.3"], self.changed(rof.SNAT_CHAIN, iif="agentv3", oif="vmbr0v2"))
        self.assertEqual(["snat ip to 192.0.2.1"],
                         self.changed(rof.SNAT_CHAIN, iif="agentv1", oif="vmbr0v2", saddr="172.31.251.9"))
        for packet in ({"saddr": "192.168.2.4", "oif": "vmbr0v2"}, {"saddr": "192.168.2.41", "oif": "enp99s0"},
                       {"saddr": "192.168.0.41", "oif": "vmbr0"}, {"saddr": "172.31.253.9", "oif": "vmbr0"},
                       {"saddr": "172.31.253.9", "oif": "enp99s0"}, {"saddr": "10.244.1.9", "oif": "vmbr0v2"},
                       {"saddr": "fe80::1", "daddr": "fe80::2", "family": 6, "oif": "vmbr0v2"}):
            self.assertEqual([], self.changed(rof.SNAT_CHAIN, iif=None, **packet), packet)

    def test_a_packet_conntrack_calls_invalid_does_not_leave_with_the_vms_own_address(self):
        """It is not translated. Also not to the edge, which has an accept of its own."""
        for daddr in ("1.1.1.1", "192.168.2.51"):
            self.assertEqual(("drop", [rof.DROP_PREFIX]),
                             self.decide("forward", iif="agentv3", oif="vmbr0v2", daddr=daddr, ct="invalid"))
        self.assertEqual("drop", self.decide("forward", iif="vmbr0v2", oif="agentv3", saddr="1.1.1.1", daddr="172.31.253.100",
                                             sport=443, dport=40000, ct="invalid")[0])
        for bridge in rof.LAN_BRIDGES:
            self.assertEqual("accept", self.decide("forward", iif=bridge, oif="tap4003i0", saddr="1.1.1.1", ct="invalid")[0])

    def test_an_agent_vnet_cannot_fill_the_hosts_connection_table(self):
        """In every chain that lets a new connection of an agent go on, and before the rule that does."""
        internet, edge = {"oif": "vmbr0v2"}, {"oif": "vmbr0v2", "daddr": "192.168.2.51"}
        dns = {"daddr": "172.31.253.1", "dport": 53, "proto": "udp"}
        for hook, packet, most in (("forward", internet, 4096), ("forward", edge, 4096), ("input", dns, 4096)):
            with self.subTest(packet):
                self.assertEqual("accept", self.decide(hook, iif="agentv3", held=most, **packet)[0])
                self.assertEqual(("drop", [rof.DROP_PREFIX]), self.decide(hook, iif="agentv3", held=most + 1, **packet))
                self.assertEqual("accept", self.decide(hook, iif="agentv3", held=most + 1, ct="established", **packet)[0])
        # Bridged across the firewall bridge, and tracked there before any of the above.
        for bridge, held, verdict in (("fwbr9100i0", 8192, "accept"), ("fwbr9100i0", 8193, "drop"), ("fwbr4003i0", 9999, "accept")):
            self.assertEqual(verdict, self.decide("forward", iif=bridge, oif=bridge, held=held)[0], bridge)
        # Nobody else's connection is counted or refused.
        for bridge, plane in (("vmbr0", "192.168.0.43"), ("vmbr0v2", "192.168.2.43")):
            self.assertEqual("accept", self.decide("forward", iif="tap4003i0", oif=bridge, saddr=plane, held=99999)[0])
            self.assertEqual("accept", self.decide("input", iif=bridge, saddr=plane, dport=2049, held=99999)[0])

    def test_a_conntrack_zone_for_an_agent_vms_firewall_bridge_and_no_other_guests(self):
        self.assertEqual(["ct zone set 1"], self.changed(rof.CT_CHAIN, iif="fwbr9100i0"))
        for iif in ("fwbr4003i0", "fwbr4001i0", "fwbr910i0", "tap9100i0", *rof.LAN_BRIDGES, "agentv3", "enp99s0"):
            self.assertEqual([], self.changed(rof.CT_CHAIN, iif=iif), iif)

    def test_the_edge_pin_is_admitted_and_logged_as_a_new_connection(self):
        self.assertEqual(("accept", [rof.NEW_PREFIX]),
                         self.decide("forward", iif="agentv3", oif="vmbr0v2", daddr="192.168.2.51", dport=443))
        self.assertEqual(("accept", []), self.decide("forward", iif="agentv3", oif="vmbr0v2", daddr="192.168.2.51",
                                                     dport=443, ct="established"))

    def test_the_edge_address_on_any_other_port_or_protocol_is_dropped(self):
        for proto, dport in (("tcp", 80), ("tcp", 8443), ("tcp", 22), ("udp", 443), ("udp", 53)):
            self.assertEqual(("drop", [rof.DROP_PREFIX]),
                             self.decide("forward", iif="agentv3", oif="vmbr0v2", daddr="192.168.2.51",
                                         proto=proto, dport=dport))

    def test_the_internet_passes_and_each_new_connection_is_logged_once(self):
        self.assertEqual(("accept", [rof.NEW_PREFIX]), self.decide("forward", iif="agentv3", oif="vmbr0v2"))
        self.assertEqual(("accept", []), self.decide("forward", iif="agentv3", oif="vmbr0v2", ct="established"))

    def test_mail_and_dns_to_the_internet_are_dropped_and_nothing_near_them(self):
        """DNS to the VNet's own gateway does not come through here (test_dns_reaches_the_vnets_own_gateway_only)."""
        for port in (25, 465, 587, 53, 853):
            for proto in ("tcp", "udp"):
                for ct in ("new", "established"):
                    self.assertEqual(("drop", [rof.DROP_PREFIX]), self.decide(
                        "forward", iif="agentv3", oif="vmbr0v2", daddr="1.1.1.1", proto=proto, dport=port, ct=ct), (proto, port))
        for proto, port in (("tcp", 443), ("udp", 443), ("tcp", 80), ("tcp", 22), ("tcp", 2525), ("udp", 123), ("udp", 5353)):
            self.assertEqual("accept", self.decide("forward", iif="agentv3", oif="vmbr0v2", proto=proto, dport=port)[0])
        # Each has a rule, and so a counter, of its own.
        rules = [rule for rule in self.reader.chains[rof.FROM_CHAIN]["rules"] if re.match(r"(tcp|udp) dport", rule)]
        self.assertEqual(len(rules), len(set(rules)))
        self.assertEqual(len(rules), 10)

    def test_every_hard_denied_network_is_dropped(self):
        samples = ["0.0.0.1", "10.55.0.254", "10.96.0.1", "10.244.1.1", "100.64.0.1", "127.0.0.1",
                   "169.254.169.254", "172.16.0.1", "172.31.252.1", "192.0.0.1", "192.168.0.1", "192.168.0.2",
                   "192.168.0.4", "192.168.0.36", "192.168.0.40", "192.168.0.41", "192.168.0.51", "192.168.1.225", "192.168.2.1",
                   "192.168.2.2", "192.168.2.4", "192.168.2.40", "192.168.2.41", "192.168.2.254", "192.168.50.1",
                   "192.168.99.1", "198.18.0.1", "224.0.0.251", "255.255.255.255"]
        for net in PLAN_HARD_DENY:
            self.assertTrue(any(ipaddress.ip_address(s) in ipaddress.ip_network(net) for s in samples), net)
        for daddr in samples:
            for dport in (22, 443, 2049, 6443, 8006, 30820):
                self.assertEqual(("drop", [rof.DROP_PREFIX]),
                                 self.decide("forward", iif="agentv3", oif="vmbr0v2", daddr=daddr, dport=dport), daddr)

    def test_no_address_of_any_vnet_reaches_the_registry_on_any_port(self):
        """The estate's own table, as it is committed: every address of the three /24s, a sample of every kind of port,
        TCP, UDP and ICMP, a new connection and one that claims to be established, by whatever interface it would leave.
        Every one is dropped, in the chain that counts it alone, and logged with its prefix."""
        model = rof.load_model()
        (registry,) = model.registry
        reader = Reader((rof.GENERATED / rof.NFT_FILE.name).read_text(encoding="utf-8"))
        ports = (22, 53, 80, 443, 5000, 8006, 8443, 65535)

        def judged(**packet):
            verdict = reader.decide("forward", Packet(daddr=registry, **packet))
            self.assertEqual(("drop", [rof.REGISTRY_PREFIX]), (verdict, reader.logs), packet)

        for vnet in model.vnets:
            for address in ipaddress.ip_network(vnet.cidr):
                judged(iif=vnet.name, oif="vmbr0v2", saddr=str(address), dport=443)
            guest = str(ipaddress.ip_network(vnet.cidr)[100])
            for proto in ("tcp", "udp", "icmp"):
                for port in ports:
                    for state in ("new", "established", "related", "invalid"):
                        judged(iif=vnet.name, oif="vmbr0v2", saddr=guest, proto=proto, dport=port, ct=state)
            for oif in (*rof.LAN_BRIDGES, "enp99s0", "agentv1"):  # and a source that is not the VNet's, by any way out
                judged(iif=vnet.name, oif=oif, saddr="192.0.2.77")
        # A guest's frame that the host routes from its firewall bridge is the guard's; it does not pass either.
        self.assertEqual("drop", reader.decide("forward", Packet("fwbr9100i0", "vmbr0v2", daddr=registry)))
        # Nobody else is touched: the nodes and every other guest reach the registry as before.
        for iif in (*rof.LAN_BRIDGES, "enp99s0", "fwbr4003i0"):
            for oif, node in zip(rof.LAN_BRIDGES, ("192.168.0.41", "192.168.2.41"), strict=True):
                self.assertEqual("accept", reader.decide("forward", Packet(iif, oif, saddr=node, daddr=registry)))
                self.assertEqual([], reader.logs)

    def test_no_address_of_the_lan_is_reached_but_the_edge_on_its_port(self):
        """The acceptance of the negative probe on the committed table: the LAN is 192.168.0.0/23 and 192.168.2.0/24, and what passes
        of it is 192.168.2.51 on tcp 443, from each VNet. The address that the edge had before is one of the others."""
        model = rof.load_model()
        (registry,) = model.registry
        reader = Reader((rof.GENERATED / rof.NFT_FILE.name).read_text(encoding="utf-8"))
        passed = set()
        for vnet in model.vnets:
            guest = str(ipaddress.ip_network(vnet.cidr)[100])
            for address in (*ipaddress.ip_network("192.168.0.0/23"), *ipaddress.ip_network("192.168.2.0/24")):
                for proto, dport in (("tcp", 443), ("tcp", 22), ("tcp", 8006), ("tcp", 1), ("udp", 443), ("udp", 53), ("icmp", 0)):
                    packet = Packet(vnet.name, "vmbr0v2", saddr=guest, daddr=str(address), proto=proto, dport=dport)
                    if reader.decide("forward", packet) != "drop":
                        passed.add((vnet.name, str(address), proto, dport))
            for host in (vnet.address, registry):  # the host's own LAN address is not forwarded but delivered
                for proto, dport in (("tcp", 443), ("tcp", 22), ("tcp", 8006), ("tcp", 53), ("udp", 53), ("udp", 67), ("icmp", 0)):
                    packet = Packet(vnet.name, None, saddr=guest, daddr=host, proto=proto, dport=dport)
                    self.assertEqual("drop", reader.decide("input", packet), packet)
        self.assertEqual({(vnet.name, "192.168.2.51", "tcp", 443) for vnet in model.vnets}, passed)

    def test_the_registrys_counter_counts_nothing_else(self):
        """Its neighbours, and the drops of every other kind, take the general drop."""
        for daddr in ("192.168.2.35", "192.168.2.37", "192.168.2.51", "192.168.2.4", "192.168.0.36", "10.55.0.254"):
            self.assertEqual(("drop", [rof.DROP_PREFIX]),
                             self.decide("forward", iif="agentv3", oif="vmbr0v2", daddr=daddr, dport=5000), daddr)
        jumps = [rule for chain in self.reader.chains.values() for rule in chain["rules"] if "drop_registry" in rule]
        self.assertEqual(["ip daddr 192.168.2.36 counter goto drop_registry"], jumps)
        self.assertEqual([f'{rof.DROP_LIMIT} log prefix "{rof.REGISTRY_PREFIX}" level info', "counter drop"],
                         self.reader.chains["drop_registry"]["rules"], "its own counter, and a line that is limited")

    def test_nothing_leaves_an_agent_vnet_except_through_the_bridge_with_the_hosts_address(self):
        """`vmbr0`, the bridge of the other guests on the same card, is no way out."""
        for oif in ("vmbr0", "enp99s0", "thunderbolt0", "tbtbr0", "agentv3", "agentv1", "lo"):
            for daddr in ("1.1.1.1", "10.55.1.254", "192.168.2.51"):
                self.assertEqual("drop", self.decide("forward", iif="agentv3", oif=oif, daddr=daddr)[0], (oif, daddr))

    def test_a_source_outside_the_vnets_own_subnet_is_dropped(self):
        for saddr in ("192.168.0.4", "192.168.2.4", "172.31.251.100", "172.31.254.1", "1.1.1.1", "0.0.0.0"):
            self.assertEqual("drop", self.decide("forward", iif="agentv3", oif="vmbr0v2", saddr=saddr)[0], saddr)
        self.assertEqual("accept", self.decide("forward", iif="agentv1", oif="vmbr0v2", saddr="172.31.251.100")[0])

    def test_ipv6_is_dropped_in_every_direction(self):
        v6 = {"family": 6, "saddr": "fe80::1", "daddr": "2606:4700::1111"}
        self.assertEqual("drop", self.decide("forward", iif="agentv3", oif="vmbr0v2", **v6)[0])
        self.assertEqual("drop", self.decide("forward", iif="vmbr0v2", oif="agentv3", ct="established", **v6)[0])
        self.assertEqual("drop", self.decide("input", iif="agentv3", proto="udp", sport=68, dport=67, **v6)[0])
        self.assertEqual("drop", self.decide("input", iif="agentv3", proto="udp", dport=53, **v6)[0])

    def test_into_an_agent_vnet_only_replies_pass(self):
        back = {"iif": "vmbr0v2", "oif": "agentv3", "saddr": "1.1.1.1", "daddr": "172.31.253.100", "sport": 443}
        self.assertEqual(("accept", []), self.decide("forward", ct="established", **back))
        self.assertEqual(("accept", []), self.decide("forward", ct="related", **back))
        for state in ("new", "invalid", "untracked"):
            self.assertEqual(("drop", [rof.DROP_PREFIX]), self.decide("forward", ct=state, **back), state)
        self.assertEqual("drop", self.decide("forward", ct="established", **dict(back, daddr="172.31.251.100"))[0])
        self.assertEqual("drop", self.decide("forward", ct="established", **dict(back, daddr="192.168.0.9"))[0])

    def test_an_answer_of_what_an_agent_may_not_reach_is_dropped_and_counted_on_its_own(self):
        """So a reset by a machine of the LAN is not taken for a drop of this table: its counter moves, and the run fails."""
        back = {"iif": "vmbr0v2", "oif": "agentv3", "daddr": "172.31.253.100"}
        rules = self.reader.chains[rof.TO_CHAIN]["rules"]
        for saddr, sport, proto in (("192.168.2.4", 8006, "tcp"), ("192.168.2.36", 443, "tcp"), ("192.168.2.51", 80, "tcp"),
                                    ("192.168.0.51", 443, "tcp"),  # where the edge was
                                    ("10.96.0.10", 53, "udp"), ("1.1.1.1", 25, "tcp"), ("1.1.1.1", 53, "udp"),
                                    ("8.8.8.8", 853, "tcp")):
            for state in ("established", "related"):
                packet = Packet(saddr=saddr, sport=sport, proto=proto, ct=state, **back)
                self.assertEqual("drop", self.reader.decide("forward", packet), (saddr, sport, state))
                (first, *_) = [rule for rule in rules if self.reader.rule(rule, packet) is not None]
                self.assertTrue(first.startswith("ct direction reply ct original "), first)
        self.assertEqual(("accept", []), self.decide("forward", saddr="192.168.2.51", sport=443, ct="established", **back))
        # A connection FROM the LAN is refused by the last rule and does not move the two counters.
        packet = Packet(saddr="192.168.0.9", sport=40000, dport=22, **back)
        self.assertEqual(["counter goto drop_logged"], [rule for rule in rules if self.reader.rule(rule, packet) is not None])

    def test_the_hosts_own_traffic_is_never_judged(self):
        # The control planes bridged on either bridge of the LAN, talos-cp3's storage path through ai-node3 (storage_router),
        # corosync, NFS, the API and SSH: no rule but the three guards sees them, and nothing is logged.
        for bridge, net in (("vmbr0", "192.168.0"), ("vmbr0v2", "192.168.2")):
            for packet in (
                {"iif": bridge, "oif": bridge, "saddr": f"{net}.41", "daddr": f"{net}.42", "dport": 2380},
                {"iif": bridge, "oif": "enp99s0", "saddr": f"{net}.43", "daddr": "10.55.1.254", "dport": 2049},
                {"iif": "enp99s0", "oif": bridge, "saddr": "10.55.1.254", "daddr": f"{net}.43", "ct": "established"},
                {"iif": bridge, "oif": bridge, "family": 6, "saddr": "fe80::1", "daddr": "ff02::1"},
                {"iif": "fwbr100i0", "oif": "fwbr100i0", "saddr": "172.31.253.100", "daddr": f"{net}.4"},
                # A Talos guest behind its own firewall bridge, routed by the host to the storage link.
                {"iif": "fwbr4003i0", "oif": "enp99s0", "saddr": f"{net}.43", "daddr": "10.55.0.254", "dport": 2049},
            ):
                self.assertEqual(("accept", []), self.decide("forward", **packet), packet)
            for packet in (
                {"iif": bridge, "saddr": f"{net}.3", "daddr": f"{net}.4", "proto": "udp", "dport": 5405},
                {"iif": bridge, "saddr": f"{net}.100", "daddr": f"{net}.4", "dport": 8006},
                {"iif": bridge, "saddr": f"{net}.100", "daddr": f"{net}.4", "dport": 22},
                {"iif": bridge, "family": 6, "saddr": "fe80::1", "daddr": "fe80::2"},
                # What the host receives on ANOTHER guest's firewall bridge: a broadcast, or anything else.
                {"iif": "fwbr4003i0", "saddr": f"{net}.43", "daddr": f"{net}.255", "proto": "udp", "dport": 137},
                {"iif": "fwbr4003i0", "saddr": f"{net}.43", "daddr": f"{net}.4", "dport": 8006},
            ):
                self.assertEqual(("accept", []), self.decide("input", **packet), packet)
        for packet in (
            {"iif": "enp99s0", "saddr": "10.55.1.254", "daddr": "10.55.1.9", "sport": 2049, "ct": "established"},
            {"iif": "lo", "saddr": "127.0.0.1", "daddr": "127.0.0.1", "dport": 85},
            {"iif": "fwbr910i0", "saddr": "192.168.0.9", "daddr": "192.168.0.4", "dport": 8006},
            {"iif": "fwbr91000i0", "saddr": "192.168.0.9", "daddr": "192.168.0.4", "dport": 8006},
        ):
            self.assertEqual(("accept", []), self.decide("input", **packet), packet)

    def test_what_the_host_receives_on_a_firewall_bridge_is_dropped_and_logged(self):
        # A guest with firewall=1 on its NIC, frames addressed to its own fwbr's MAC: the host's IP stack sees
        # IN=fwbr9100i0. Nothing of it is for the host, whatever the address or the port.
        for daddr in ("192.168.0.4", "172.31.253.1", "10.55.1.9", "127.0.0.1", "255.255.255.255"):
            for proto, dport in (("tcp", 8006), ("tcp", 22), ("udp", 5405), ("udp", 53), ("tcp", 53), ("udp", 111)):
                self.assertEqual(("drop", [rof.DROP_PREFIX]),
                                 self.decide("input", iif="fwbr9100i0", daddr=daddr, proto=proto, dport=dport),
                                 (daddr, proto, dport))
        # Not even DHCP or an established flow: the host answers DHCP on the VNet bridge, where the same
        # broadcast also arrives.
        self.assertEqual("drop", self.decide("input", iif="fwbr9100i0", saddr="0.0.0.0", daddr="255.255.255.255",
                                             proto="udp", sport=68, dport=67)[0])
        self.assertEqual("drop", self.decide("input", iif="fwbr9100i0", daddr="192.168.0.4", dport=8006,
                                             ct="established")[0])
        self.assertEqual("drop", self.decide("input", iif="fwbr9100i0", family=6, saddr="fe80::1", daddr="fe80::2")[0])
        # Every NIC of every agent, build and template VMID.
        for iif in ("fwbr9100i1", "fwbr9101i0", "fwbr9300i12"):
            self.assertEqual("drop", self.decide("input", iif=iif, daddr="192.168.0.4", dport=8006)[0], iif)

    def test_what_the_host_receives_on_an_agent_vms_tap_is_dropped_and_logged(self):
        # A frame to 01:80:c2:00:00:0e: the bridge does not forward it, the host takes it with IN=tap9100i0 (tests/lab).
        for iif in ("tap9100i0", "tap9101i1", "tap9300i0"):
            for packet in ({"proto": "udp", "dport": 5405}, {"proto": "udp", "saddr": "192.168.0.77", "dport": 111}, {"proto": "icmp"},
                           {"dport": 8006, "ct": "established"}, {"proto": "udp", "saddr": "0.0.0.0", "sport": 68, "dport": 67},
                           {"family": 6, "saddr": "fe80::1", "daddr": "fe80::2"}):
                self.assertEqual(("drop", [rof.DROP_PREFIX]),
                                 self.decide("input", iif=iif, **{"daddr": "192.168.0.4", **packet}), (iif, packet))
        for iif in ("tap4003i0", "tap910i0", "tap91000i0", *rof.LAN_BRIDGES, "lo"):
            self.assertEqual(("accept", []), self.decide("input", iif=iif, saddr="192.168.0.43", daddr="192.168.0.4", proto="udp"), iif)

    def test_nothing_is_routed_from_a_firewall_bridge(self):
        # To the LAN, a storage link, an agent VNet or loopback; the edge pin and the internet included, since
        # the source was never checked against a VNet's /24 on this path.
        for oif in (*rof.LAN_BRIDGES, "enp99s0", "thunderbolt0", "agentv3", "agentv1", "lo"):
            for daddr in ("192.168.0.1", "192.168.2.51", "10.55.1.254", "1.1.1.1", "172.31.253.100"):
                for state in ("new", "established"):
                    self.assertEqual(("drop", [rof.DROP_PREFIX]),
                                     self.decide("forward", iif="fwbr9100i0", oif=oif, daddr=daddr, ct=state),
                                     (oif, daddr, state))
        self.assertEqual("drop", self.decide("forward", iif="fwbr9100i0", oif="vmbr0v2", family=6, saddr="fe80::1",
                                             daddr="2606:4700::1111")[0])

    def test_a_frame_bridged_across_a_firewall_bridge_is_not_judged(self):
        # With bridge-nf-call-iptables on, a bridged frame passes the forward hook with the bridge as both
        # interfaces. An agent's, a control plane's, any guest's: this table leaves it to the VNet rules.
        for packet in (
            {"iif": "fwbr9100i0", "oif": "fwbr9100i0", "saddr": "172.31.253.100", "daddr": "1.1.1.1"},
            {"iif": "fwbr4003i0", "oif": "fwbr4003i0", "saddr": "192.168.0.43", "daddr": "192.168.0.41", "dport": 2380},
            {"iif": "fwbr4003i0", "oif": "fwbr4003i0", "saddr": "192.168.0.43", "daddr": "10.55.1.254", "dport": 2049},
            {"iif": "fwbr4003i0", "oif": "fwbr4003i0", "family": 6, "saddr": "fe80::1", "daddr": "ff02::1"},
        ):
            self.assertEqual(("accept", []), self.decide("forward", **packet), packet)
        # And what a guest routes through its gateway still arrives on the VNet and takes the VNet rules.
        self.assertEqual(("accept", [rof.NEW_PREFIX]), self.decide("forward", iif="agentv3", oif="vmbr0v2"))
        self.assertEqual("drop", self.decide("forward", iif="agentv3", oif="vmbr0v2", daddr="192.168.2.2", dport=8006)[0])

    def test_a_dhcp_discover_and_a_renewal_reach_the_host(self):
        self.assertEqual(("accept", []), self.decide("input", iif="agentv3", saddr="0.0.0.0", daddr="255.255.255.255",
                                                     proto="udp", sport=68, dport=67))
        self.assertEqual(("accept", []), self.decide("input", iif="agentv3", saddr="172.31.253.100",
                                                     daddr="172.31.253.1", proto="udp", sport=68, dport=67))
        self.assertEqual("drop", self.decide("input", iif="agentv3", saddr="172.31.253.100", daddr="172.31.253.1",
                                             proto="udp", sport=1234, dport=67)[0])
        self.assertEqual("drop", self.decide("input", iif="agentv3", saddr="172.31.253.100", daddr="172.31.253.1",
                                             proto="tcp", sport=68, dport=67)[0])

    def test_dns_reaches_the_vnets_own_gateway_only(self):
        ask = {"iif": "agentv3", "saddr": "172.31.253.100", "daddr": "172.31.253.1", "dport": 53}
        self.assertEqual(("accept", []), self.decide("input", proto="udp", **ask))
        self.assertEqual(("accept", []), self.decide("input", proto="tcp", **ask))
        for change in ({"daddr": "172.31.251.1"}, {"daddr": "192.168.0.4"}, {"saddr": "192.168.0.77"},
                       {"saddr": "172.31.251.100"}, {"iif": "agentv1"}, {"dport": 5353}):
            self.assertEqual("drop", self.decide("input", proto="udp", **dict(ask, **change))[0], change)

    def test_the_host_itself_is_closed_to_an_agent_vnet(self):
        for daddr in ("172.31.253.1", "192.168.0.4", "10.55.1.9", "127.0.0.1"):
            for proto, dport in (("tcp", 8006), ("tcp", 22), ("tcp", 3128), ("udp", 5405), ("tcp", 111), ("udp", 123)):
                self.assertEqual(("drop", [rof.DROP_PREFIX]),
                                 self.decide("input", iif="agentv3", daddr=daddr, proto=proto, dport=dport),
                                 (daddr, proto, dport))
        # A reply to a connection the host opened to a guest is dropped too: the plan's input list has no
        # established rule. The runbook says so ("What the table does not allow").
        self.assertEqual("drop", self.decide("input", iif="agentv3", daddr="172.31.253.1", sport=22, dport=50000,
                                             ct="established")[0])


class Ports(unittest.TestCase):
    """The table of the family `bridge`: each agent VM sends from the address of its VMID, and from no other."""

    def test_the_addresses_are_the_ones_the_hosts_dhcp_service_gives(self):
        path = ROOT / "ansible/roles/relay_agent_vnet_dns/files/relay-agent-vnet-dns.py"
        before, sys.dont_write_bytecode = sys.dont_write_bytecode, True
        try:
            spec = importlib.util.spec_from_file_location("vnet_dns_for_outer", path)
            service = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(service)
        finally:
            sys.dont_write_bytecode = before
        model = rof.load_model()
        rows = relay_agent_sdn.load(complete=True)["hosts"]
        given = []
        for vnet in model.vnets:
            with tempfile.TemporaryDirectory() as root:
                config = Path(root) / service.CONFIG
                config.parent.mkdir(parents=True)
                config.write_text(json.dumps({"interface": vnet.name, "gateway": rows[vnet.node]["gateway"], "node": vnet.node,
                                              "vmids": list(model.vmids),
                                              "range": [rows[vnet.node]["dhcp_start"], rows[vnet.node]["dhcp_end"]]}))
                given += [(f"tap{vmid}i0", address) for vmid, address in service.read_config(Path(root))["addresses"].items()]
        self.assertEqual(given, rof.tap_addresses(model))
        self.assertIn(("tap9200i0", "10.66.1.200"), rof.tap_addresses(model))

    def test_a_range_too_small_for_the_vmids_is_refused(self):
        for start in ("172.31.253.253", "172.31.252.100", "172.31.253.0"):
            subnets = {node: dict(row) for node, row in SUBNETS.items()}
            subnets["ai-node3"]["dhcp_start"] = start
            with self.assertRaisesRegex(rof.OuterFilterError, "has no address for each of the 3 VMIDs"):
                rof.build_model(subnets, PINS, VMIDS, ADDRESSES, REGISTRY)

    def test_every_change_of_the_table_is_refused(self):
        changes = {
            "another guest's card": ('"tap9100i*"', '"tap4003i*", "tap9100i*"'),
            "every card": ('"tap9100i*"', '"tap*"'),
            "two cards, one address": ("172.31.253.101", "172.31.253.100"),
            "an address of the LAN": ('"tap9100i0" . 172.31.253.100', '"tap9100i0" . 192.168.0.4'),
            "no check of ARP": (" iifname . arp saddr ip @tap_address accept", " accept"),
            "any address": (" iifname . ip saddr @tap_address accept", " accept"),
            "a pass at the end": ("\t\tcounter drop\n\t}\n\n\tchain prerouting", "\t\tcounter accept\n\t}\n\n\tchain prerouting"),
            "every device": ("iifname @agent_tap jump from_tap", "jump from_tap"),
            "a drop policy": ("priority -300; policy accept;\n\t\tiifname @agent_tap", "priority -300; policy drop;\n\t\tiifname @agent_tap"),
            "the firewall bridge answers as the host": (rof.STACK_RULE, rof.STACK_RULE.replace("drop", "accept")),
            "nobody's ARP is answered": (rof.STACK_RULE, "ether type arp counter drop"),
            "the VNet itself is cut off": (rof.STACK_RULE, rof.STACK_RULE + '\n\t\tmeta ibrname "agentv3" drop'),
        }
        ports, mark, arp = TEXT[len(FIRST):].partition("\ntable arp relay_agent_arp {\n")

        def changed(name):
            self.assertEqual(1, ports.count(changes[name][0]), name)
            return FIRST + ports.replace(*changes[name]) + mark + arp

        for name in changes:
            with self.subTest(name):
                self.assertTrue(rof.verify(changed(name), MODEL))
        self.assertTrue(rof.verify(FIRST + mark + arp, MODEL))  # the whole table is gone
        self.assertTrue(rof.verify(FIRST + ports, MODEL))  # the third one is
        # By shape, also when the renderer itself learned the wider rule.
        for name in ("another guest's card", "every card", "two cards, one address", "an address of the LAN", "every device"):
            found = rof.verify(changed(name), MODEL)
            if name != "another guest's card":
                self.assertGreater(len(found), 1, (name, found))


class Arp(unittest.TestCase):
    def test_every_change_of_the_table_is_refused(self):
        rest, mark, arp = TEXT.partition("\ntable arp relay_agent_arp {\n")
        for name, old, new in (("nothing is dropped", "counter drop", "counter accept"), ("every device", "iifname @agent_tap ", ""),
                               ("the LAN bridge", "iifname @agent_tap", 'iifname "vmbr0v2"'), ("a drop policy", "policy accept", "policy drop"),
                               ("another hook", "hook input", "hook output"), ("a second rule", "counter drop\n", "counter drop\n\t\tdrop\n")):
            with self.subTest(name):
                self.assertEqual(1, arp.count(old))
                found = rof.verify(rest + mark + arp.replace(old, new), MODEL)
                self.assertTrue(any("its one chain may only judge the agent VMs' tap devices" in line for line in found), found)


class Bridges(unittest.TestCase):
    """The hosts have two bridges on the card of the LAN. Their names stand in five files, and the table alone would not say that one
    of them was forgotten."""

    def test_every_place_that_names_a_bridge_of_the_lan_names_the_same_ones(self):
        # ONE PLACE LACKS THE NEW ONE: the switches that the program on the host reads before and after a load. The program of the release
        # before arms the timer and this one judges, so a release with a new table cannot bring another name (Deadman, "one program takes
        # the reading"). vmbr0v2 comes in with the next release that loads no new table, and then this exception goes.
        switches = tuple(name.split("/")[2] for name in tool.FORWARDING if name.startswith("ipv4/conf/") and "/all/" not in name)
        self.assertEqual(tuple(name for name in rof.LAN_BRIDGES if name != "vmbr0v2"), switches)
        dns = ROOT / "ansible/roles/relay_agent_vnet_dns"
        check = (dns / "files/relay-agent-vnet-dns-check.py").read_text(encoding="utf-8")
        self.assertEqual(("lo", *rof.LAN_BRIDGES), ast.literal_eval(re.search(r"(?m)^EXCLUDED_INTERFACES = (\(.*\))$", check)[1]))
        conf = (dns / "templates/dnsmasq.conf.j2").read_text(encoding="utf-8")
        self.assertEqual(["lo", *rof.LAN_BRIDGES], re.findall(r"(?m)^except-interface=(\S+)$", conf))
        config = (ROOT / "kubernetes/apps/relay-agent-jobs/probe-config.yaml").read_text(encoding="utf-8")
        self.assertEqual([" ".join(rof.LAN_BRIDGES)], re.findall(r'"LAN_BRIDGES": "([^"]+)"', config),
                         "where the proof tries to move a VM's card to")

    def test_the_bridge_with_the_hosts_address_is_the_one_way_out_everywhere(self):
        self.assertEqual("vmbr0v2", rof.UPLINK)
        self.assertEqual(("vmbr0", "vmbr0v2"), rof.LAN_BRIDGES)
        table = (rof.GENERATED / rof.NFT_FILE.name).read_text(encoding="utf-8")
        self.assertEqual({rof.UPLINK}, set(re.findall(r'"(vmbr[^"]*)"', table)))
        lab = (ROOT / "ansible/roles/relay_agent_outer_filter/tests/lab/gateway.sh").read_text(encoding="utf-8")
        self.assertEqual({rof.UPLINK}, set(re.findall(r"\bvmbr\w*", lab)))

    def test_the_hosts_own_address_is_in_the_network_of_that_bridge_together_with_the_edge_and_the_registry(self):
        """The table names one bridge for all of them. A machine that is left behind in the other network would be behind the other one."""
        model = rof.load_model()
        named = [*(v.address for v in model.vnets), *model.registry, *(address for address, _proto, _port in model.edge)]
        self.assertEqual(5, len(named))
        self.assertEqual([], [address for address in named if ipaddress.ip_address(address) not in ipaddress.ip_network("192.168.2.0/24")])


class Committed(unittest.TestCase):
    def test_the_committed_state_is_consistent(self):
        code, lines = rof.check()
        self.assertEqual(0, code, lines)

    def test_nothing_is_rendered_while_the_vnet_list_holds_a_null(self):
        spec = agent_pins.load_yaml(relay_agent_sdn.VNETS)
        unset = any(value is None for row in spec["hosts"].values() for value in row.values())
        self.assertEqual(unset, not rof.GENERATED.exists())

    def test_generated_files_without_complete_inputs_fail(self):
        def incomplete():
            raise rof.OuterFilterError(["hosts.ai-node1: cidr not set"])

        with tempfile.TemporaryDirectory() as scratch:
            generated = Path(scratch)
            self.assertEqual(0, rof.check(generated=generated / "absent", loader=incomplete)[0])
            (generated / rof.NFT_FILE.name).write_text(TEXT, encoding="utf-8")
            code, lines = rof.check(generated=generated, loader=incomplete)
            self.assertEqual(1, code)
            self.assertIn("cannot have been rendered", lines[0])

    def test_complete_inputs_need_a_fresh_render(self):
        with tempfile.TemporaryDirectory() as scratch:
            generated = Path(scratch) / "generated"
            code, lines = rof.check(generated=generated, loader=lambda: MODEL)
            self.assertEqual(1, code)
            self.assertEqual(4, len(lines), lines)
            generated.mkdir()
            for path, body in rof.render_files(MODEL).items():
                (generated / path.name).write_bytes(body.encode("utf-8"))
            self.assertEqual(0, rof.check(generated=generated, loader=lambda: MODEL)[0])
            (generated / rof.NFT_FILE.name).write_bytes(TEXT.replace("443", "8443").encode("utf-8"))
            code, lines = rof.check(generated=generated, loader=lambda: MODEL)
            self.assertEqual(1, code)
            self.assertIn("differs from a fresh render", lines[0])
            (generated / rof.NFT_FILE.name).write_bytes(TEXT.encode("utf-8"))
            (generated / "extra.nft").write_text("", encoding="utf-8")
            self.assertEqual(1, rof.check(generated=generated, loader=lambda: MODEL)[0])

    def test_the_renderer_and_the_tool_name_the_same_things(self):
        self.assertEqual(((rof.FAMILY, rof.TABLE), (rof.PORTS_FAMILY, rof.PORTS_TABLE), (rof.ARP_FAMILY, rof.ARP_TABLE)), tool.TABLES)
        paths = tool.Paths()
        self.assertEqual(rof.NFT_FILE.name, paths.nft_file.name)
        self.assertEqual(rof.HASH_FILE.name, paths.hash_file.name)
        self.assertEqual(rof.SYSCTL_FILE.name, paths.sysctl_file.name)


INET = "table inet relay_agent_outer {\n\tchain forward {\n\t}\n}\n"
PORTS = "table bridge relay_agent_ports {\n\tchain prerouting {\n\t}\n}\n"
ARP = "table arp relay_agent_arp {\n\tchain input {\n\t}\n}\n"
LISTING = INET + PORTS + ARP
MUTATING = ("delete", "add", "flush", "-f", "systemd-run", "stop", "disable", "enable", "start", "restart",
            "reload", "-w", "mask")


RULESET = """\
# Warning: table ip nat is managed by iptables-nft, do not touch!
table ip nat {
\tchain POSTROUTING {
\t\ttype nat hook postrouting priority srcnat; policy accept;
\t\tip saddr 192.168.0.0/24 ip daddr 10.55.0.254 oifname "enp99s0" counter snat to 10.55.1.9
\t}
}
table ip filter {
\tchain PVEFW-FWBR-IN {
\t\tiifname "tap4003i0" counter jump tap4003i0-IN
\t}
}
"""
SAVED = """\
# Generated by iptables-save
*nat
:POSTROUTING ACCEPT [12:3456]
[7:420] -A POSTROUTING -s 192.168.0.0/24 -d 10.55.0.254/32 -o enp99s0 -j SNAT --to-source 10.55.1.9
COMMIT
"""
# What another program adds, and builds again when it likes.
MORE = """\
table ip docker {
\tchain FORWARD {
\t\ttype filter hook forward priority filter; policy accept;
\t\ttcp dport 22 accept
\t\ttcp dport 22 drop
\t}
\tchain DOCKER-USER {
\t\tip saddr 172.17.0.0/16 return
\t}
}
"""
SAVED_MORE = """\
*raw
:PREROUTING ACCEPT [1:2]
:FORWARD ACCEPT [1:2]
-A FORWARD -i a0 -j ACCEPT
-A FORWARD -i a0 -j DROP
COMMIT
"""
COUNTERS = 'table inet relay_agent_outer {\n\tchain input {\n\t\tiifname @agent_fwbr counter packets 0 bytes 0 goto drop_logged\n\t}\n}\n'


class Host:
    """A fake Proxmox host: a scratch directory for the files, and answers for the commands the tool runs."""

    def __init__(self, root, live=LISTING, scratch=LISTING, active="active", enabled="enabled",
                 flusher="disabled", timer=False, run_makes_timer=True, bridges=("agentv3",), ipv6="1"):
        self.paths = tool.Paths(root=Path(root), test=True)
        self.live, self.scratch = live, scratch
        self.active, self.enabled, self.flusher = active, enabled, flusher
        self.timer, self.run_makes_timer = timer, run_makes_timer
        self.service, self.job, self.answers = "inactive", "", True  # the timer's own service, and whether systemd answers
        self.when = {}  # {the first words of a command: what happens on the host just before it, once}
        self.calls = []
        self.ruleset, self.saved, self.counters, self.port_counters, self.arp_counters = RULESET, SAVED, COUNTERS, PORTS, ARP
        self.before, self.after, self.breaks = ("shutdown.target network-pre.target pve-guests.service",
                                                "network-pre.target local-fs.target", False)
        for name in tool.FORWARDING:
            (self.paths.proc_net / name).parent.mkdir(parents=True, exist_ok=True)
            (self.paths.proc_net / name).write_text("1\n", encoding="utf-8")
        self.device("enp99s0", card=True)
        if timer:  # armed before the test: the reading of that moment is there
            self.paths.state_dir.mkdir(parents=True)
            self.paths.before_file.write_text("\n".join(tool.other_rules(self, self.paths)) + "\n", encoding="utf-8")
            self.calls = []
        self.paths.nft_file.parent.mkdir(parents=True)
        self.paths.nft_file.write_bytes(TEXT.encode("utf-8"))
        self.digest = hashlib.sha256(TEXT.encode("utf-8")).hexdigest()
        self.paths.hash_file.write_text(f"{self.digest}  relay-agent-outer.nft\n", encoding="utf-8")
        self.paths.sysctl_file.parent.mkdir(parents=True)
        self.paths.sysctl_file.write_text(rof.render_sysctl(MODEL), encoding="utf-8")
        for bridge in bridges:
            (self.paths.proc_ipv6 / bridge).mkdir(parents=True, exist_ok=True)
            (self.paths.proc_ipv6 / bridge / "disable_ipv6").write_text(ipv6 + "\n", encoding="utf-8")
            (self.paths.sys_net / bridge / "brif").mkdir(parents=True)

    def plug(self, bridge, port):
        (self.paths.sys_net / bridge / "brif" / port).write_text("", encoding="utf-8")

    def device(self, name, card=False):
        """A network device: a card of the host, or one that a guest brings."""
        (self.paths.sys_net / name / ("device" if card else "queues")).mkdir(parents=True)
        (self.paths.proc_net / "ipv4/conf" / name).mkdir(parents=True)
        (self.paths.proc_net / "ipv4/conf" / name / "forwarding").write_text("1\n", encoding="utf-8")

    def table(self, family):
        """The text of one loaded table, or None."""
        found = re.search(rf"(?ms)^table {family} .*?^\}}\n", self.live or "")
        return found and found[0]

    def __call__(self, argv):
        self.calls.append(list(argv))
        for words in [words for words in self.when if argv[:len(words)] == list(words)]:
            self.when.pop(words)()
        timer = f"{tool.DEADMAN}.timer"
        if argv[0] in ("systemctl", "systemd-run") and not self.answers:
            return tool.Result(1, "", "Failed to connect to system scope bus via local transport: No such file or directory\n")
        if argv == ["nft", "-s", "list", "ruleset"]:
            return tool.Result(1, "", "Error: Operation not permitted\n") if self.ruleset is None else tool.Result(0, self.ruleset)
        if argv[0] == "nft" and argv[-4:-2] == ["list", "table"]:
            assert tuple(argv[-2:]) in tool.TABLES and argv[1:-4] in ([], ["-s"]), argv
            if self.live == "EPERM":
                return tool.Result(1, "", "Error: Could not process rule: Operation not permitted\n")
            listed = self.table(argv[-2])
            if listed is None:
                return tool.Result(1, "", f"Error: No such file or directory\n{' '.join(argv[-4:])}\n")
            counters = {"inet": self.counters, "bridge": self.port_counters, "arp": self.arp_counters}
            return tool.Result(0, listed if argv[1] == "-s" else counters[argv[-2]])
        if argv == ["iptables-save"]:
            return tool.Result(0, self.saved)
        if argv == ["ip6tables-save"]:
            raise tool.Missing("ip6tables-save: not found")
        if argv[:4] == ["unshare", "--net", "sh", "-c"]:
            assert argv[4] == tool.SCRATCH and argv[5] == "sh", argv
            if self.scratch is None:
                return tool.Result(1, "", f"{argv[6]}:12:3-9: Error: syntax error, unexpected string\n")
            return tool.Result(0, self.scratch)
        if argv[:3] == ["nft", "delete", "table"] and tuple(argv[3:]) in tool.TABLES:
            if self.table(argv[3]) is None:
                return tool.Result(1, "", "Error: No such file or directory\n")
            self.live = self.live.replace(self.table(argv[3]), "") or None
            return tool.Result(0, "")
        if argv == ["nft", "-f", str(self.paths.nft_file)]:
            if self.breaks:
                return tool.Result(1, "", "Error: syntax error")
            self.live = LISTING
            return tool.Result(0, "")
        if argv[:2] == ["systemctl", "show"] and argv[3] == "--property=UnitFileState":
            shown = {tool.UNIT: ("Before", self.before), tool.NETWORK_UNIT: ("After", self.after)}[argv[2]]
            assert argv[4] == f"--property={shown[0]}", argv
            return tool.Result(0, f"{shown[0]}={shown[1]}\nUnitFileState={self.enabled}\n")
        if argv == ["systemctl", "is-active", tool.UNIT]:
            return tool.Result(0 if self.active == "active" else 3, self.active + "\n")
        if argv == ["systemctl", "is-enabled", tool.UNIT]:
            return tool.Result(0 if self.enabled == "enabled" else 1, self.enabled + "\n")
        if argv == ["systemctl", "is-enabled", tool.FLUSHING_UNIT]:
            return tool.Result(0 if self.flusher == "enabled" else 1, self.flusher + "\n")
        if argv == ["systemctl", "is-active", "--quiet", timer]:
            return tool.Result(0 if self.timer else 3, "")
        if argv[:2] == ["systemctl", "reset-failed"]:
            return tool.Result(0, "")
        if argv == ["systemctl", "list-timers", timer, "--no-pager"]:
            return tool.Result(0, f"NEXT LEFT LAST PASSED UNIT ACTIVATES\n- 9min - - {timer} {tool.DEADMAN}.service\n")
        if argv == ["systemctl", "show", f"{tool.DEADMAN}.service", "--property=ActiveState", "--property=Job"]:
            return tool.Result(0, f"Job={self.job}\nActiveState={self.service}\n")
        if argv == ["systemctl", "stop", timer]:
            self.timer = False
            return tool.Result(0, "")
        if argv == ["systemctl", "disable", tool.UNIT]:
            self.enabled = "disabled"
            return tool.Result(0, "")
        if argv == ["systemctl", "stop", tool.UNIT]:
            self.active = "inactive"
            return tool.Result(0, "")
        if argv[0] == "systemd-run":
            self.timer = self.run_makes_timer
            return tool.Result(0, "")
        raise AssertionError(f"unexpected command: {argv}")

    def run(self, *argv):
        out = io.StringIO()
        code = tool.main(list(argv), runner=self, paths=self.paths, out=out)
        return code, out.getvalue()


class ToolCase(unittest.TestCase):
    def host(self, **settings):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        return Host(scratch.name, **settings)

    def limit(self):
        """What `run` says of a command that took too long."""
        raise tool.Unreadable("timed out after 30 seconds")


class Run(unittest.TestCase):
    def test_a_command_that_does_not_die_is_not_waited_for(self):
        """`nft` that waits for a lock in the kernel does not end by a kill either. The timer's next step must come all the same."""
        case, killed = self, []

        class Stuck:
            def __init__(self, argv, **_):
                self.args, self.returncode = argv, None

            def __enter__(self):
                return self

            def __exit__(self, *_):
                self.wait()

            def communicate(self, input=None, timeout=None):
                case.assertEqual(tool.READ_TIMEOUT_S, timeout)
                raise subprocess.TimeoutExpired(self.args, timeout)

            def kill(self):
                killed.append(self.args)

            def poll(self):
                return None

            def wait(self, timeout=None):
                raise AssertionError("waited for a command that does not end")

        with mock.patch.object(tool.subprocess, "Popen", Stuck):
            with self.assertRaisesRegex(tool.Unreadable, "nft delete: .*timed out"):
                tool.run(["nft", "delete"])
        self.assertEqual([["nft", "delete"]], killed)

    def test_only_a_program_that_is_not_there_is_missing(self):
        self.assertEqual((3, "out\n", "err\n"), tool.run([sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"]))
        with self.assertRaises(tool.Missing):
            tool.run(["/there/is/no/such/program"])
        with mock.patch.object(tool, "READ_TIMEOUT_S", 0.2), self.assertRaises(tool.Unreadable) as caught:
            tool.run([sys.executable, "-c", "import time; time.sleep(5)"])
        self.assertNotIsInstance(caught.exception, tool.Missing)
        # A byte that is no text is an answer all the same: `fire` has steps after this one.
        self.assertEqual((0, "\ufffd", ""), tool.run([sys.executable, "-c", "import os; os.write(1, bytes([255]))"]))


class Check(ToolCase):
    def test_a_loaded_table_equal_to_the_file_passes(self):
        host = self.host()
        code, out = host.run("check", "--vnet", "agentv3", "--require-enabled", "--sha256", host.digest)
        self.assertEqual(0, code, out)
        self.assertIn("relay-agent-outer-filter check: 0 failed", out)
        self.assertIn("note: net.ipv6.conf.agentv3.disable_ipv6 = 1", out)

    def test_it_only_reads(self):
        host = self.host()
        host.run("check", "--vnet", "agentv3")
        host.run("attached")
        self.assertTrue(host.calls)
        for argv in host.calls:
            if argv[0] == "unshare":  # the scratch namespace: `nft -f` runs inside it, never on the host
                continue
            self.assertFalse(set(argv) & set(MUTATING), argv)

    def test_a_table_that_is_not_loaded_fails(self):
        code, out = self.host(live=None).run("check")
        self.assertEqual(1, code)
        self.assertIn("FAIL: table inet relay_agent_outer or bridge relay_agent_ports or arp relay_agent_arp is not loaded", out)

    def test_a_loaded_table_that_differs_from_the_file_fails_with_the_difference(self):
        code, out = self.host(live=LISTING.replace("forward", "forward_changed")).run("check")
        self.assertEqual(1, code)
        self.assertIn("FAIL: the loaded table differs from the file:", out)
        self.assertIn("+\tchain forward_changed {", out)

    def test_a_file_that_does_not_load_fails(self):
        host = self.host(scratch=None)
        code, out = host.run("check")
        self.assertEqual(1, code)
        self.assertIn("does not load", out)
        self.assertEqual(1, host.run("check-file")[0])

    def test_check_file_passes_without_asking_the_kernel_for_the_live_table(self):
        host = self.host(live=None)
        code, out = host.run("check-file")
        self.assertEqual(0, code, out)
        self.assertEqual([["unshare", "--net", "sh", "-c", tool.SCRATCH, "sh", str(host.paths.nft_file)]], host.calls)

    def test_a_changed_file_fails_against_the_installed_and_the_pinned_hash(self):
        host = self.host()
        host.paths.nft_file.write_bytes(TEXT.replace("443", "8443").encode("utf-8"))
        code, out = host.run("check")
        self.assertEqual(1, code)
        self.assertIn("relay-agent-outer.sha256 says", out)
        host = self.host()
        code, out = host.run("check", "--sha256", "0" * 64)
        self.assertEqual(1, code)
        self.assertIn("the caller pins", out)

    def test_a_missing_file_fails(self):
        host = self.host()
        host.paths.nft_file.unlink()
        code, out = host.run("check")
        self.assertEqual(1, code)
        self.assertIn("relay-agent-outer.nft is missing", out)

    def test_the_unit_must_be_active_and_enabled_when_asked(self):
        code, out = self.host(active="inactive").run("check")
        self.assertEqual(1, code)
        self.assertIn(f"FAIL: {tool.UNIT} is inactive, not active", out)
        code, out = self.host(enabled="disabled").run("check")
        self.assertEqual(0, code, out)
        self.assertIn(f"note: {tool.UNIT} is disabled at boot, not enabled", out)
        code, out = self.host(enabled="disabled").run("check", "--require-enabled")
        self.assertEqual(1, code)

    def test_an_enabled_nftables_service_fails(self):
        code, out = self.host(flusher="enabled").run("check")
        self.assertEqual(1, code)
        self.assertIn("flush ruleset", out)
        self.assertEqual(0, self.host(flusher="not-found").run("check")[0])
        code, out = self.host(flusher="").run("check")
        self.assertEqual(1, code, "no answer is not a no")
        self.assertIn(f"FAIL: whether {tool.FLUSHING_UNIT} is enabled cannot be read", out)

    def test_ipv6_must_be_off_on_a_bridge_that_exists(self):
        code, out = self.host(ipv6="0").run("check")
        self.assertEqual(1, code)
        self.assertIn("FAIL: net.ipv6.conf.agentv3.disable_ipv6 is 0, not 1", out)

    def test_a_named_vnet_must_exist_and_be_an_agent_vnet(self):
        code, out = self.host(bridges=()).run("check")
        self.assertEqual(0, code, out)
        code, out = self.host(bridges=()).run("check", "--vnet", "agentv3")
        self.assertEqual(1, code)
        self.assertIn("VNet bridge agentv3 does not exist on this host", out)
        code, out = self.host().run("check", "--vnet", "other9")
        self.assertEqual(1, code)
        self.assertIn("--vnet other9 is not an agent VNet", out)

    def test_what_cannot_be_read_is_not_a_pass(self):
        self.assertEqual(2, self.host(live="EPERM").run("check")[0])
        host = self.host()
        host.paths.sysctl_file.unlink()
        self.assertEqual(2, host.run("check")[0])
        self.assertEqual(2, host.run("attached")[0])

    def test_bad_arguments_are_refused_before_any_command_runs(self):
        host = self.host()
        for argv in (["check", "--vnet", "vmbr0v2; reboot"], ["check", "--sha256", "abc"], ["nonsense"], []):
            self.assertEqual(2, host.run(*argv)[0], argv)
        self.assertEqual([], host.calls)

    def test_attached_lists_the_ports_of_the_agent_bridges(self):
        host = self.host()
        self.assertEqual(0, host.run("attached")[0])
        host.plug("agentv3", "tap900i0")
        code, out = host.run("attached")
        self.assertEqual(1, code)
        self.assertIn("agentv3/tap900i0", out)


class Deadman(ToolCase):
    def test_arm_starts_a_transient_timer_that_runs_fire(self):
        host = self.host(live=None)
        code, out = host.run("deadman", "arm")
        self.assertEqual(0, code, out)
        started = [argv for argv in host.calls if argv[0] == "systemd-run"]
        self.assertEqual(1, len(started))
        self.assertIn(f"--unit={tool.DEADMAN}", started[0])
        self.assertIn("--on-active=10min", started[0])
        self.assertEqual([str(TOOL.resolve()), "deadman", "fire"], [str(Path(started[0][-3]).resolve())] + started[0][-2:])
        self.assertIn("armed for 10 minutes", out)
        self.assertEqual(0, host.run("deadman", "status")[0])
        self.assertTrue((host.paths.state_dir / "armed-at").exists())

    def test_arm_refuses_while_anything_is_attached_to_an_agent_vnet(self):
        host = self.host()
        host.plug("agentv3", "fwpr900p0")
        code, out = host.run("deadman", "arm")
        self.assertEqual(1, code)
        self.assertIn("Stop every agent VM first", out)
        self.assertFalse([argv for argv in host.calls if argv[0] == "systemd-run"])

    def test_arm_fails_loudly_when_no_timer_appears(self):
        code, out = self.host(run_makes_timer=False).run("deadman", "arm")
        self.assertEqual(1, code)
        self.assertIn("DO NOT LOAD THE TABLE", out)

    def test_arm_is_refused_twice_and_outside_two_to_thirty_minutes(self):
        host = self.host()
        self.assertEqual(0, host.run("deadman", "arm", "--minutes", "5")[0])
        self.assertIn("--on-active=5min", [a for a in host.calls if a[0] == "systemd-run"][0])
        code, out = host.run("deadman", "arm")
        self.assertEqual(1, code)
        self.assertIn("already armed", out)
        for minutes in ("1", "31", "0"):
            self.assertEqual(2, self.host().run("deadman", "arm", "--minutes", minutes)[0], minutes)

    def test_arm_needs_the_staged_files(self):
        host = self.host()
        host.paths.sysctl_file.unlink()
        self.assertEqual(2, host.run("deadman", "arm")[0])

    def test_fire_removes_the_table_then_disables_and_stops_the_unit(self):
        host = self.host(timer=False)
        code, out = host.run("deadman", "fire")
        self.assertEqual(0, code, out)
        self.assertEqual(self.FIRING, host.calls)
        self.assertIsNone(host.live)
        self.assertTrue((host.paths.state_dir / "fired").read_text(encoding="utf-8").endswith("Z\n"))
        code, out = host.run("deadman", "status")
        self.assertEqual(3, code)
        self.assertIn("it FIRED at", out)
        code, out = host.run("check")
        self.assertEqual(1, code)
        self.assertIn("note: the dead-man timer FIRED at", out)

    DELETES = [["nft", "delete", "table", "inet", "relay_agent_outer"], ["nft", "delete", "table", "bridge", "relay_agent_ports"],
               ["nft", "delete", "table", "arp", "relay_agent_arp"]]
    FIRING = [*DELETES, ["systemctl", "disable", tool.UNIT], ["systemctl", "stop", tool.UNIT], *DELETES]

    def test_fire_does_every_step_whatever_became_of_the_others(self):
        """It is the only thing that takes the table back on a host that nobody can reach, and it runs once."""
        for name, trouble in (("no answer", None), ("an error", tool.Result(1, "", "Error: Device or resource busy"))):
            for broken in range(len(self.FIRING)):
                with self.subTest(name, step=self.FIRING[broken], broken=broken):
                    host, asked = self.host(), []

                    def runner(argv):
                        asked.append(argv)
                        if len(asked) - 1 == broken:
                            return trouble or self.limit()
                        return host(argv)

                    out = io.StringIO()
                    with mock.patch.object(tool, "time", Clock()):
                        self.assertEqual(1, tool.main(["deadman", "fire"], runner=runner, paths=host.paths, out=out), out.getvalue())
                    self.assertEqual(self.FIRING, asked)
                    self.assertIsNone(host.live, "the second try takes what the first one left")
                    self.assertTrue((host.paths.state_dir / "fired").exists())
                    self.assertEqual("enabled" if asked[broken][1] == "disable" else "disabled", host.enabled)
        host = self.host()
        host.paths.state_dir.parent.mkdir(parents=True)
        host.paths.state_dir.write_text("a file where the directory should be", encoding="utf-8")
        self.assertEqual(1, host.run("deadman", "fire")[0], "a mark that cannot be written")
        self.assertEqual((None, "disabled"), (host.live, host.enabled))

        class Closed(io.StringIO):
            def write(self, _):
                raise BrokenPipeError

        host = self.host()
        self.assertEqual(0, tool.main(["deadman", "fire"], runner=host, paths=host.paths, out=Closed()), "a journal that is gone")
        self.assertEqual(self.FIRING, host.calls)

    def test_a_table_that_is_loaded_in_the_same_second_does_not_stay(self):
        """A converge that is just loading: its table lands after the first delete. From the mark on the unit loads none."""
        host = self.host(live=None)
        host.when[("systemctl", "disable")] = lambda: setattr(host, "live", LISTING)
        self.assertEqual(0, host.run("deadman", "fire")[0])
        self.assertIsNone(host.live)

    def test_a_load_that_goes_on_after_a_stop_that_failed_does_not_stay(self):
        """systemd does not take the stop, so the unit's `nft` ends in its own time, and its tables land after every delete."""
        for name, trouble in (("no answer", None), ("an error", tool.Result(1, "", "Failed to stop: Connection timed out"))):
            with self.subTest(name):
                host, landed = self.host(live=None), []
                clock = Clock(30, lambda host=host, landed=landed: (setattr(host, "live", LISTING), landed.append(True)))

                def runner(argv, host=host, trouble=trouble):
                    return (trouble or self.limit()) if argv == ["systemctl", "stop", tool.UNIT] else host(argv)

                with mock.patch.object(tool, "time", clock):
                    self.assertEqual(1, tool.main(["deadman", "fire"], runner=runner, paths=host.paths, out=io.StringIO()))
                self.assertEqual(([True], None), (landed, host.live))
        limit, after = (int(re.findall(rf"^Timeout{name}Sec=(\d+)$", UNIT_FILE.read_text(encoding="utf-8"), re.M)[0]) for name in ("Start", "Stop"))
        self.assertGreater(tool.LOAD_ENDS_S, limit + 2 * after, "the limit, the time after the first signal, and after the kill")
        host, clock = self.host(), Clock()
        with mock.patch.object(tool, "time", clock):
            self.assertEqual(0, host.run("deadman", "fire")[0])
        self.assertEqual(1000.0, clock.now, "a stop that was taken is waited for by systemctl")

    def test_fire_goes_on_when_the_table_is_already_gone(self):
        host = self.host(live=None)
        self.assertEqual(0, host.run("deadman", "fire")[0])
        self.assertEqual("disabled", host.enabled)

    def test_cancel_stops_the_timer_and_reports_a_firing(self):
        host = self.host(timer=True)
        code, out = host.run("deadman", "cancel")
        self.assertEqual(0, code, out)
        self.assertFalse(host.timer)
        self.assertEqual(3, host.run("deadman", "status")[0])
        self.assertEqual(3, host.run("deadman", "cancel")[0])
        host.run("deadman", "fire")
        code, out = host.run("deadman", "cancel")
        self.assertEqual(1, code)
        self.assertIn("it FIRED at", out)

    def test_a_timer_that_fires_while_it_is_being_cancelled_is_no_cancel(self):
        host = self.host(timer=True)
        host.when[("nft", "-s", "list", "ruleset")] = lambda: (host.run("deadman", "fire"), setattr(host, "timer", False))
        code, out = host.run("deadman", "cancel")
        self.assertEqual((1, None), (code, host.live), out)
        self.assertIn("it FIRED at", out)
        self.assertNotIn("cancelled", out)
        # It has just begun and there is no mark yet, or it ended badly and could write none. Also when it was not armed at the start.
        for service, job in (("active", ""), ("activating", ""), ("deactivating", ""), ("failed", ""), ("inactive", "4711")):
            for timer in (True, False):
                with self.subTest(service, job=job, timer=timer):
                    host = self.host(timer=timer)
                    host.service, host.job = service, job
                    code, out = host.run("deadman", "cancel")
                    self.assertEqual(1, code, out)
                    self.assertIn("ERROR: it FIRED", out)
        # It fires just before the timer is stopped, or its program ends while `cancel` asks: either is seen, whatever the order.
        for words in (("systemctl", "stop"), ("systemctl", "show", f"{tool.DEADMAN}.service")):
            host = self.host(timer=True)
            host.when[words] = lambda host=host: host.run("deadman", "fire")
            self.assertEqual((1, None), (host.run("deadman", "cancel")[0], host.live), words)

    def test_no_timer_is_cancelled_while_a_table_is_away(self):
        """A table that is gone has counted nothing, and it is no other rule: nothing else that `cancel` reads shows it."""
        for family, name in tool.TABLES:
            with self.subTest(family):
                host = self.host()
                self.assertEqual(0, host.run("deadman", "arm")[0])
                host.live = host.live.replace(host.table(family), "")
                code, out = host.run("deadman", "cancel")
                self.assertEqual((1, True), (code, host.timer), out)
                self.assertIn("NOT cancelled", out)
                self.assertNotIn(f"{tool.DEADMAN} cancelled", out)
                self.assertEqual(0, host.run("deadman", "fire")[0], "and the timer takes the rest away")
                self.assertIsNone(host.live)
        host = self.host(timer=True)
        host.live = "EPERM"
        self.assertEqual((2, True), (host.run("deadman", "cancel")[0], host.timer), "nor while they cannot be read")
        host = self.host(timer=True, live=None)  # somebody stops it in that moment, by `systemctl` and with nothing judged
        host.when[("nft", "-s", "list", "table")] = lambda: setattr(host, "timer", False)
        code, out = host.run("deadman", "cancel")
        self.assertEqual((1, True), (code, "NOT cancelled" in out), out)

    def test_a_cancel_with_no_timer_armed_is_not_a_good_one(self):
        """Somebody stopped it by `systemctl` before: it did not fire, and nobody has judged the tables and the other rules."""
        away = [(family, lambda h, family=family: setattr(h, "live", h.live.replace(h.table(family), ""))) for family, _ in tool.TABLES]
        for name, change in (("nothing changed", lambda h: None), *away, *(case[:2] for case in self.CHANGES)):
            with self.subTest(name):
                host = self.host()
                self.assertEqual(0, host.run("deadman", "arm")[0])
                host.timer = False
                change(host)
                code, out = host.run("deadman", "cancel")
                self.assertEqual(3, code, out)
                self.assertNotIn(f"{tool.DEADMAN} cancelled", out)

    def test_a_timer_whose_program_has_taken_the_tables_away_is_not_called_armed(self):
        """systemd calls the timer active until its program is over, and that can wait for a load that goes on."""
        for left in (None, LISTING.replace(self.host().table("inet"), "")):
            for mark in (True, False):
                with self.subTest(left=left and "two", mark=mark):
                    host = self.host(timer=True, live=left)
                    host.service = "active"
                    if mark:
                        (host.paths.state_dir / "fired").write_text("2026-12-26T00:00:00Z\n", encoding="utf-8")
                    code, out = host.run("deadman", "cancel")
                    self.assertEqual(1, code, out)
                    self.assertIn("ERROR: it FIRED", out)
                    self.assertNotIn("NOT cancelled", out)

    def test_a_systemd_that_does_not_answer_is_no_unarmed_timer(self):
        for action in ("status", "cancel", "arm"):
            for timer in (True, False):
                host = self.host(timer=timer)
                host.answers = False
                code, out = host.run("deadman", action)
                self.assertEqual((2, timer), (code, host.timer), out)
                self.assertNotIn("NOT ARMED", out)
                self.assertNotIn("nothing to cancel", out)
                self.assertFalse([argv for argv in host.calls if argv[0] == "systemd-run"])
        host = self.host(timer=True)
        host.answers = False
        self.assertEqual(2, host.run("record")[0])

    def test_an_armed_timer_that_cannot_be_shown_is_armed(self):
        host = self.host()
        host.when[("systemctl", "list-timers")] = self.limit
        code, out = host.run("deadman", "arm")
        self.assertEqual((0, True), (code, host.timer), out)
        self.assertIn("armed for 10 minutes", out)
        host.when[("systemctl", "list-timers")] = self.limit
        self.assertEqual(0, host.run("deadman", "status")[0])

    def test_arming_again_clears_an_old_firing(self):
        host = self.host()
        host.run("deadman", "fire")
        self.assertEqual(0, host.run("deadman", "arm")[0])
        self.assertFalse((host.paths.state_dir / "fired").exists())

    def test_no_boot_loads_a_table_whose_timer_fired(self):
        """`disable` keeps the boot from pulling the unit in, and any other unit may still do it. The mark keeps it out
        whoever starts it, and the two readings of "is it there at boot" know the mark."""
        host = self.host()
        self.assertEqual(0, host.run("deadman", "fire")[0])
        mark = host.paths.state_dir / "fired"
        self.assertTrue(mark.exists())
        self.assertIn(f"\nConditionPathExists=!/{mark.relative_to(host.paths.root).as_posix()}\n",
                      UNIT_FILE.read_text(encoding="utf-8").split("[Service]")[0])
        # Somebody loaded the table by hand and enabled the unit: it is there now and will not be after a boot.
        host.live, host.active, host.enabled = LISTING, "active", "enabled"
        for text in (mark.read_text(encoding="utf-8"), ""):  # a full disk or a power loss leaves it empty, and the unit's condition holds
            mark.write_text(text, encoding="utf-8")
            code, out = host.run("check")
            self.assertEqual(0, code, out)
            code, out = host.run("check", "--require-enabled")
            self.assertEqual(1, code)
            self.assertIn("no boot loads the table", out)
            self.assertFalse(tool.boot_order(host, host.paths))
            code, out = host.run("deadman", "cancel")
            self.assertEqual(1, code)
            self.assertIn("ERROR: it FIRED at ", out)
        mark.unlink()
        self.assertEqual(0, host.run("check", "--require-enabled")[0])
        self.assertTrue(tool.boot_order(host, host.paths))

    def test_the_mark_goes_only_when_the_new_timer_runs(self):
        host = self.host(run_makes_timer=False)
        host.run("deadman", "fire")
        self.assertEqual(1, host.run("deadman", "arm")[0])
        self.assertTrue((host.paths.state_dir / "fired").exists())
        host.run_makes_timer = True
        self.assertEqual(0, host.run("deadman", "arm")[0])
        self.assertFalse((host.paths.state_dir / "fired").exists())

    # ---- the table changed nothing else ----
    CHANGES = (
        ("a rule is gone", lambda h: setattr(h, "ruleset", RULESET.replace(
            '\t\tip saddr 192.168.0.0/24 ip daddr 10.55.0.254 oifname "enp99s0" counter snat to 10.55.1.9\n', "")), "snat to 10.55.1.9"),
        ("a table is new", lambda h: setattr(h, "ruleset", RULESET + "table inet other {\n}\n"), "table inet other"),
        ("a legacy rule differs", lambda h: setattr(h, "saved", SAVED.replace("10.55.1.9", "10.55.1.10")), "10.55.1.10"),
        ("forwarding of vmbr0 moved", lambda h: (h.paths.proc_net / "ipv4/conf/vmbr0/forwarding").write_text("0\n", encoding="utf-8"),
         "ipv4/conf/vmbr0/forwarding = 0"),
        # The storage link: the disk of a control plane goes over it.
        ("forwarding of a card moved", lambda h: (h.paths.proc_net / "ipv4/conf/enp99s0/forwarding").write_text("0\n", encoding="utf-8"),
         "ipv4/conf/enp99s0/forwarding = 0"),
        ("the table counted a packet", lambda h: setattr(h, "counters", COUNTERS.replace("packets 0", "packets 3")), "counted packets"),
        ("the ports' table counted a frame", lambda h: setattr(h, "port_counters", PORTS + "\tcounter packets 1 bytes 60 drop\n"),
         "counter packets 1"),
        ("the third table counted a frame", lambda h: setattr(h, "arp_counters", ARP + "\tcounter packets 2 bytes 92 drop\n"),
         "counter packets 2"),
    )

    def test_a_side_effect_of_the_load_refuses_the_cancel_and_fails_the_check(self):
        for name, change, needle in self.CHANGES:
            with self.subTest(name):
                host = self.host()
                self.assertEqual(0, host.run("deadman", "arm")[0])
                self.assertEqual(0, host.run("check")[0])
                change(host)
                code, out = host.run("check")
                self.assertEqual(1, code)
                self.assertIn(needle, out)
                code, out = host.run("deadman", "cancel")
                self.assertEqual(1, code)
                self.assertIn(needle, out)
                self.assertIn("NOT cancelled", out)
                self.assertTrue(host.timer, "the timer must still run, so that it removes the table")

    # ---- one program takes the reading, another one judges it ----
    # What the program that lies on the hosts, the one of host release 5, writes for the stand-in host when it arms the timer.
    SWITCHES_ON_THE_HOSTS = ("ipv4/ip_forward", "ipv4/conf/all/forwarding", "ipv4/conf/vmbr0/forwarding", "ipv6/conf/all/forwarding")
    RULES_ON_THE_HOSTS = (
        "ip6tables-save: not on this host",
        "iptables-save: nat: :POSTROUTING ACCEPT",
        "iptables-save: nat: -A POSTROUTING -s 192.168.0.0/24 -d 10.55.0.254/32 -o enp99s0 -j SNAT --to-source 10.55.1.9",
        "nft: table ip filter: table ip filter {",
        "nft: table ip nat: table ip nat {",
        "nft: table ip nat / chain POSTROUTING: chain POSTROUTING {",
        "nft: table ip nat / chain POSTROUTING: type nat hook postrouting priority srcnat; policy accept;",
        'nft: table ip nat / chain POSTROUTING: ip saddr 192.168.0.0/24 ip daddr 10.55.0.254 oifname "enp99s0" counter snat to 10.55.1.9',
    )

    def test_the_reading_is_the_one_of_the_program_that_lies_on_the_hosts(self):
        """`relay-agent-host-pull` arms the timer with the program that is on the host. Then the converge lays down the one of the new
        release, and that one compares. The next test shows what another reading does."""
        what_to_do = ("The hosts' program of the release before arms the timer, and this one judges: with another reading the trial ends red "
                      "and the timer takes the table away. Such a change comes only with a host release that loads NO NEW TABLE "
                      "(relay-agent-outer.nft is the one that the hosts have): it arms no timer, and at its end it takes the first new "
                      "reading. Change the lines beside this test in that release's request, not in another one.")
        self.assertEqual(self.SWITCHES_ON_THE_HOSTS, tool.FORWARDING, what_to_do)
        host = self.host()
        switches = [f"{name} = 1" for name in (*self.SWITCHES_ON_THE_HOSTS, "ipv4/conf/enp99s0/forwarding")]
        self.assertEqual([*self.RULES_ON_THE_HOSTS, *switches], tool.other_rules(host, host.paths), what_to_do)

    def test_a_longer_list_ends_a_trial_red_that_the_program_before_it_armed(self):
        """Nothing has moved on the host. There is one line more, and that is a difference."""
        name = "ipv4/conf/vmbr0v2/forwarding"
        longer = mock.patch.object(tool, "FORWARDING", (*tool.FORWARDING, name))
        host = self.host()
        (host.paths.proc_net / name).parent.mkdir(parents=True, exist_ok=True)
        (host.paths.proc_net / name).write_text("1\n", encoding="utf-8")
        self.assertEqual(0, host.run("deadman", "arm")[0])
        with longer:
            for words in (("check",), ("deadman", "cancel")):
                code, out = host.run(*words)
                self.assertEqual(1, code, words)
                self.assertIn(f"+{name} = 1", out)
            self.assertTrue(host.timer, "the timer goes on, and takes the table away")
        self.assertEqual(0, host.run("deadman", "cancel")[0], "with the list that armed it the same trial ends well")
        # The way in: a release that loads no new table arms nothing, so nothing is compared, and `record` at its end reads anew.
        with longer:
            self.assertEqual(0, host.run("check")[0])
            code, out = host.run("record")
            self.assertEqual(0, code)
            self.assertIn(f"+{name} = 1", out)
            for words in (("deadman", "arm"), ("check",), ("deadman", "cancel")):
                code, out = host.run(*words)
                self.assertEqual(0, code, out)

    def test_what_is_nobodys_change_is_not_a_side_effect(self):
        host = self.host()
        self.assertEqual(0, host.run("deadman", "arm")[0])
        # Counters move, the table itself appears, and pve-firewall writes a chain for a guest that started.
        host.saved = SAVED.replace("[12:3456]", "[99:9999]").replace("[7:420]", "[8:480]")
        host.ruleset = RULESET.replace("tap4003i0", "tap4004i0") + LISTING
        host.device("tap4004i0")
        self.assertEqual(0, host.run("deadman", "cancel")[0])
        self.assertFalse(host.timer)

    def test_a_rule_set_that_cannot_be_read_arms_nothing_and_cancels_nothing(self):
        host = self.host()
        host.ruleset = None
        self.assertEqual(2, host.run("deadman", "arm")[0])
        self.assertFalse(host.timer)
        host = self.host(timer=True)
        host.ruleset = None
        self.assertEqual(2, host.run("deadman", "cancel")[0])
        self.assertTrue(host.timer)
        # A program that took too long is not a program that is not there: ip6tables-save here is.
        host = self.host()
        host.when[("iptables-save",)] = self.limit
        self.assertEqual(2, host.run("deadman", "arm")[0])
        self.assertFalse(host.timer)
        self.assertEqual(0, host.run("deadman", "arm")[0])
        self.assertIn("ip6tables-save: not on this host\n", host.paths.before_file.read_text(encoding="utf-8"))
        host = self.host(timer=True)
        host.paths.before_file.unlink()
        self.assertEqual(2, host.run("deadman", "cancel")[0])
        self.assertTrue(host.timer)

    def test_an_armed_timer_is_a_note_of_the_check(self):
        code, out = self.host(timer=True).run("check")
        self.assertEqual(0, code, out)
        self.assertIn("note: the dead-man timer is ARMED", out)


def kernel_text(model=MODEL, packets=0):
    """The tables as `nft list table` prints them, with every counter at `packets`."""
    text = rof.render_nft(model).replace("counter ", f"counter packets {packets} bytes 0 ")
    return re.findall(r"(?ms)^table \w+ \w+ \{.*?^\}\n", text)


class Watch(ToolCase):
    """The numbers for the Jobs of the cluster, and the drill."""

    def watch(self, host, *argv):
        code, out = host.run("watch", *argv)
        file = host.paths.textfile_dir / tool.TEXTFILE
        samples = {}
        for line in file.read_text(encoding="utf-8").splitlines() if file.exists() else ():
            name, labels, value = re.fullmatch(r"(\w+)\{(.*)\} (\S+)", line).groups()
            labels = dict(re.findall(r'(\w+)="((?:[^"\\]|\\.)*)"', labels))
            self.assertEqual("sample", labels.pop("pve_node"))
            samples[(name.removeprefix(tool.METRIC), *(v.replace('\\"', '"') for v in labels.values()))] = float(value)
        return code, out, samples

    def loaded(self, **settings):
        host = self.host(**settings)
        host.counters, host.port_counters, host.arp_counters = kernel_text(packets=7)
        return host

    def test_every_counted_rule_is_a_sample_with_the_text_it_has_in_the_file(self):
        """The Jobs name a rule by this text (scripts/relay_agent_site.py takes it from the rendered file)."""
        code, out, samples = self.watch(self.loaded())
        self.assertEqual(0, code, out)
        found = {key[1:]: value for key, value in samples.items() if key[0] == "rule_packets"}
        wanted = {(rof.TABLE, chain, rof.rule_label(rule)) for chain, rules in rof.build_chains(MODEL).items()
                  for rule in rules if "counter" in rule}
        self.assertEqual(wanted | {(rof.PORTS_TABLE, "from_tap", "drop"), (rof.ARP_TABLE, "input", "iifname @agent_tap drop"),
                                   (rof.PORTS_TABLE, "input", "meta ibrname @agent_fwbr ether type arp drop")}, set(found))
        self.assertGreater(len(wanted), 35)
        # A rule that stands twice in one chain is one sample, their sum. Only the last word of a chain can be.
        self.assertEqual({7.0}, set(found.values()))
        self.assertIn((rof.TABLE, "forward_from_agent", 'oifname != "vmbr0v2" goto drop_logged'), found)
        self.assertEqual(1.0, samples[("loaded",)])
        self.assertEqual(int(hashlib.sha256(TEXT.encode()).hexdigest()[:12], 16), samples[("table_id",)])

    def test_it_only_reads_and_a_missing_table_is_a_number_too(self):
        host = self.loaded()
        self.watch(host)
        for argv in host.calls:
            self.assertFalse(set(argv) & set(MUTATING), argv)
        code, _, samples = self.watch(self.host(live=None))
        self.assertEqual((0, 0.0), (code, samples[("loaded",)]))
        self.assertFalse([key for key in samples if key[0] == "rule_packets"])

    def test_the_boot_order_is_read_from_systemd(self):
        self.assertEqual(1.0, self.watch(self.loaded())[2][("boot_order",)])
        for change in ({"enabled": "disabled"}, {"before": "shutdown.target pve-guests.service"},
                       {"before": "network-pre.target"}, {"after": "local-fs.target"}):
            host = self.loaded()
            for name, value in change.items():
                setattr(host, name, value)
            self.assertEqual(0.0, self.watch(host)[2][("boot_order",)], change)

    def test_the_other_rules_of_the_host_are_one_number_before_and_now(self):
        host = self.loaded(timer=True)
        samples = self.watch(host)[2]
        self.assertEqual(samples[("host_rules", "armed")], samples[("host_rules", "now")])
        self.assertGreater(samples[("host_rule_lines", "now")], 3)
        host.saved = host.saved.replace("COMMIT", "-A FORWARD -j ACCEPT\nCOMMIT", 1)
        samples = self.watch(host)[2]
        self.assertNotEqual(samples[("host_rules", "armed")], samples[("host_rules", "now")])

    def moved(self, change):
        """Whether the two numbers differ after `change` on a host that was equal before it."""
        host = self.loaded(timer=True)
        host.ruleset = RULESET + MORE
        host.saved = SAVED + SAVED_MORE
        host.timer = False
        self.assertEqual(0, host.run("deadman", "arm")[0])
        change(host)
        samples = self.watch(host)[2]
        return samples[("host_rules", "armed")] != samples[("host_rules", "now")]

    def test_a_table_that_was_built_again_is_no_change(self):
        """pve-firewall and Docker take their tables away and write them again. The kernel then lists the same rules elsewhere."""
        def tables(host):
            host.ruleset = MORE + RULESET
            host.saved = SAVED_MORE + SAVED

        def chains(host):
            forward, user, end = MORE.index("\tchain FORWARD "), MORE.index("\tchain DOCKER-USER "), MORE.rindex("}\n")
            host.ruleset = RULESET + MORE[:forward] + MORE[user:end] + MORE[forward:user] + MORE[end:]
            self.assertNotEqual(RULESET + MORE, host.ruleset)
        self.assertFalse(self.moved(lambda host: None))
        self.assertFalse(self.moved(tables))
        self.assertFalse(self.moved(chains))

    def test_the_order_inside_a_chain_is_what_a_packet_meets(self):
        def swap(name, first, second):
            def change(host):
                text = getattr(host, name)
                self.assertEqual((1, 1), (text.count(first), text.count(second)))
                setattr(host, name, text.replace(first, "@").replace(second, first).replace("@", second))
            return change
        self.assertTrue(self.moved(swap("ruleset", "tcp dport 22 accept", "tcp dport 22 drop")))
        self.assertTrue(self.moved(swap("saved", "-A FORWARD -i a0 -j ACCEPT", "-A FORWARD -i a0 -j DROP")))
        # ... and a rule that went to another chain or another table is another rule.
        self.assertTrue(self.moved(swap("ruleset", "chain FORWARD {", "chain DOCKER-USER {")))
        self.assertTrue(self.moved(swap("saved", "*raw", "*nat")))

    def test_a_good_release_takes_a_new_reading_and_says_what_moved(self):
        host = self.loaded(timer=True)
        host.timer = False
        host.saved = host.saved.replace("COMMIT", "-A FORWARD -j ACCEPT\nCOMMIT", 1)
        code, out = host.run("record")
        self.assertEqual(0, code, out)
        self.assertIn("+iptables-save: nat: -A FORWARD -j ACCEPT", out)
        samples = self.watch(host)[2]
        self.assertEqual(samples[("host_rules", "armed")], samples[("host_rules", "now")])
        code, out = host.run("record")
        self.assertEqual((0, True), (code, "as they were" in out), out)
        for argv in host.calls:
            self.assertFalse(set(argv) & set(MUTATING), argv)

    def test_no_reading_is_taken_over_while_the_timer_is_armed(self):
        """The reading of the arming is what `cancel` compares with: a release cannot excuse itself."""
        host = self.loaded(timer=True)
        before = host.paths.before_file.read_text(encoding="utf-8")
        host.saved = host.saved.replace("COMMIT", "-A FORWARD -j ACCEPT\nCOMMIT", 1)
        self.assertEqual(1, host.run("record")[0])
        self.assertEqual(before, host.paths.before_file.read_text(encoding="utf-8"))
        host.timer, host.ruleset = False, None
        self.assertEqual(2, host.run("record")[0])
        self.assertEqual(before, host.paths.before_file.read_text(encoding="utf-8"))

    def test_what_cannot_be_read_leaves_the_last_numbers_with_their_time(self):
        host = self.loaded()
        self.watch(host)
        before = (host.paths.textfile_dir / tool.TEXTFILE).read_text(encoding="utf-8")
        host.ruleset = None
        self.assertEqual(2, self.watch(host)[0])
        self.assertEqual(before, (host.paths.textfile_dir / tool.TEXTFILE).read_text(encoding="utf-8"))


class Clock:
    """Time that only passes when somebody sleeps; `at` seconds later, `then` happens."""

    def __init__(self, at=None, then=None):
        self.now, self.at, self.then = 1000.0, at, then

    def time(self):
        return self.now + 1.7e9

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        if self.at is not None and self.now - 1000 >= self.at:
            self.at = None
            self.then()


@unittest.skipUnless(importlib.util.find_spec("fcntl"), "file locks need a POSIX system")
class Drill(ToolCase):
    """R0, step 4: the tables go while the test VM runs, and the guard stops the VM within three minutes."""

    WORD = "#relay-agent-vm R0/R1 test VM. relay-image-digest=sha256%3A00 relay-outer-drill=r0-1\n"

    def ready(self, vmid=9200, asked=WORD, ports=("fwpr9200p0",), run="r0-1", **settings):
        host = self.host(**settings)
        host.paths.watch_file.write_text(json.dumps({"drill_vmid": vmid, "drill_run": run}), encoding="utf-8")
        host.paths.guest_config.mkdir(parents=True)
        (host.paths.guest_config / "9200.conf").write_text(asked + "name: relay-agent-vm-test\n", encoding="utf-8")
        for port in ports:
            host.plug("agentv3", port)
        return host

    def run_watch(self, host, clock=None, *argv):
        out = io.StringIO()
        args = type("Args", (), {"restore": "--restore" in argv})
        return tool.cmd_watch(args, host, host.paths, out, clock or Clock()), out.getvalue()

    def stops(self, host, at):
        def stop():
            self.assertIsNone(host.live, "the tables are away while the guard is waited for")
            (host.paths.sys_net / "agentv3/brif/fwpr9200p0").unlink()
        return Clock(at, stop)

    def state(self, host):
        return tool.drill_state(host.paths)

    def test_the_guard_stops_the_vm_and_the_tables_come_back(self):
        host = self.ready()
        code, out = self.run_watch(host, self.stops(host, 95))
        self.assertEqual((0, LISTING), (code, host.live), out)
        self.assertEqual(("r0-1", 96.0), (self.state(host)["run"], self.state(host)["seconds"]))
        text = (host.paths.textfile_dir / tool.TEXTFILE).read_text(encoding="utf-8")
        self.assertIn('relay_agent_outer_filter_drill_seconds{pve_node="sample",run="r0-1"} 96.0\n', text)
        self.assertFalse([argv for argv in host.calls if argv[0] in ("qm", "pvesh")], "it stops no VM itself")

    def test_the_drill_is_over_by_itself(self):
        def says(host):
            text = (host.paths.textfile_dir / tool.TEXTFILE).read_text(encoding="utf-8")
            return re.search(r'drill_vmid\{pve_node="sample"\} (\d+)\n', text)[1]

        host = self.ready(asked="#nobody asks yet\n")
        self.run_watch(host)
        self.assertEqual("9200", says(host), "before it")
        for stopped in (True, False):
            with self.subTest(stopped=stopped):
                host = self.ready()
                self.run_watch(host, self.stops(host, 95) if stopped else None)
                self.assertEqual("0", says(host), "at once, in the reading that has its seconds")
                if stopped:
                    host.plug("agentv3", "fwpr9200p0")
                # The VM runs again and the word is still there. What the host remembers is a file that outlives a restart.
                self.assertTrue(host.paths.state_dir.relative_to(host.paths.root).as_posix().startswith("var/lib/"))
                host.calls.clear()
                self.run_watch(host)
                self.assertEqual("0", says(host))
                self.assertFalse([argv for argv in host.calls if "delete" in argv])
                # Another run only when the host's own release names it.
                (host.paths.guest_config / "9200.conf").write_text(self.WORD.replace("r0-1", "r0-2"), encoding="utf-8")
                self.run_watch(host)
                self.assertFalse([argv for argv in host.calls if "delete" in argv])
                host.paths.watch_file.write_text(json.dumps({"drill_vmid": 9200, "drill_run": "r0-2"}), encoding="utf-8")
                self.run_watch(host)
                self.assertTrue([argv for argv in host.calls if "delete" in argv])
        # A drill that had to wait is not over.
        host = self.ready(timer=True)
        self.run_watch(host)
        self.assertEqual("9200", says(host))

    def test_a_configuration_that_names_no_run_is_said_and_makes_no_drill(self):
        for run in (None, "", "R0", "a b", 1):
            host = self.ready(run=run)
            with self.subTest(run), self.assertRaisesRegex(tool.Unreadable, "drill_run"):
                self.run_watch(host)
            self.assertEqual(LISTING, host.live)

    def test_a_vm_that_is_not_stopped_is_a_failed_drill_and_the_tables_come_back(self):
        host = self.ready()
        code, out = self.run_watch(host)
        self.assertEqual((0, LISTING, None), (code, host.live, self.state(host)["seconds"]), out)
        self.assertIn('drill_seconds{pve_node="sample",run="r0-1"} -1\n',
                      (host.paths.textfile_dir / tool.TEXTFILE).read_text(encoding="utf-8"))

    def test_nothing_is_taken_away_unless_everything_holds(self):
        cases = {
            "no VM may ask": dict(vmid=None),
            "another VM's word": dict(vmid=9201),
            "another run's word": dict(run="r0-2"),
            "nobody asked": dict(asked="#relay-image-digest=x\n"),
            "the word is no word of the description": dict(asked="name: relay-outer-drill=r0-1\n"),
            "a snapshot's description": dict(asked="cores: 4\n[old]\n#relay-outer-drill=r0-1\n"),
            "two words": dict(asked="#relay-outer-drill=r0-1 relay-outer-drill=r0-2\n"),
            "the VM does not run": dict(ports=()),
            "another VM runs beside it": dict(ports=("fwpr9200p0", "fwpr9100p0")),
            "a port that is no guest's": dict(ports=("fwpr9200p0", "veth0")),
            "the dead-man timer is armed": dict(timer=True),
            "a table is not loaded": dict(live=None),
        }
        for name, settings in cases.items():
            with self.subTest(name):
                host = self.ready(**settings)
                live = host.live
                self.run_watch(host)
                self.assertEqual(live, host.live)
                self.assertFalse([argv for argv in host.calls if argv[:2] == ["nft", "delete"]])
                self.assertEqual({}, self.state(host))
        # Loaded by hand after the timer fired: nothing would bring these tables back after the drill.
        host = self.ready()
        host.paths.state_dir.mkdir(parents=True)
        (host.paths.state_dir / "fired").write_text("2026-12-26T00:00:00Z\n", encoding="utf-8")
        self.run_watch(host)
        self.assertEqual((LISTING, {}), (host.live, self.state(host)))
        import fcntl
        host = self.ready()
        host.paths.release_lock.parent.mkdir(parents=True)
        with open(host.paths.release_lock, "w", encoding="utf-8") as release:
            fcntl.flock(release, fcntl.LOCK_EX)
            self.assertIn("a release is being applied", self.run_watch(host)[1])
        self.assertEqual({}, self.state(host))

    def test_a_drill_that_was_cut_off_gets_its_tables_back(self):
        host = self.ready()

        def killed():
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.run_watch(host, Clock(10, killed))
        self.assertEqual(LISTING, host.live, "by the program itself")
        # A kill that no `finally` sees: the unit's ExecStopPost.
        host.live = None
        (host.paths.state_dir / "drill-running").write_text("r0-1\n", encoding="utf-8")
        host.breaks = True
        self.assertEqual(1, self.run_watch(host, None, "--restore")[0], "and it says so while it cannot")
        host.breaks = False
        self.assertEqual((0, LISTING), (self.run_watch(host, None, "--restore")[0], host.live))
        self.assertFalse((host.paths.state_dir / "drill-running").exists())
        self.assertEqual(0, self.run_watch(self.host(live=None), None, "--restore")[0], "without a drill it touches nothing")

    def test_tables_that_do_not_come_back_are_a_number_at_once(self):
        def loaded(host):
            return re.search(r'filter_loaded\{pve_node="sample"\} (\d)\n',
                             (host.paths.textfile_dir / tool.TEXTFILE).read_text(encoding="utf-8"))[1]

        host = self.ready(asked="#nobody asks\n")
        self.assertEqual((0, "1"), (self.run_watch(host)[0], loaded(host)))
        # A drill was cut off, and its tables cannot be loaded: an error, or no answer in time.
        (host.paths.state_dir).mkdir(parents=True, exist_ok=True)
        (host.paths.state_dir / "drill-running").write_text("r0-1\n", encoding="utf-8")
        host.live, host.breaks = None, True
        self.assertEqual((1, "0"), (self.run_watch(host)[0], loaded(host)))
        host.breaks = False
        host.when[("nft", "-f")] = self.limit
        self.assertEqual((1, "0"), (self.run_watch(host)[0], loaded(host)))
        self.assertEqual((0, "1", LISTING), (self.run_watch(host)[0], loaded(host), host.live))
        # The drill's own reload.
        host = self.ready()
        host.breaks = True
        self.assertEqual((1, "0"), (self.run_watch(host)[0], loaded(host)))

    def test_a_drill_does_not_bring_back_a_table_whose_timer_fired(self):
        host = self.ready(asked="#nobody asks\n")
        self.assertEqual(0, host.run("deadman", "fire")[0])
        (host.paths.state_dir / "drill-running").write_text("r0-1\n", encoding="utf-8")
        host.calls.clear()
        for argv in ((None, "--restore"), (None,)):
            code, out = self.run_watch(host, *argv)
            self.assertEqual((0, None), (code, host.live), out)
        self.assertFalse([argv for argv in host.calls if argv[:2] == ["nft", "-f"]])
        self.assertFalse((host.paths.state_dir / "drill-running").exists())

    def test_a_drill_does_not_bring_back_a_table_that_a_newer_timer_decides_about(self):
        """Its tables could not be loaded again, and a release has come since: the file is that release's by now. After a power
        loss there is no timer any more, and the watch would load what nobody has judged."""
        host = self.ready(asked="#nobody asks\n", ports=(), live=None)
        mark = tool.drill_mark(host.paths)
        mark.parent.mkdir(parents=True)
        mark.write_text("r0-1\n", encoding="utf-8")
        host.run_makes_timer = False
        code, out = host.run("deadman", "arm")
        self.assertEqual(1, code)
        self.assertIn("DO NOT LOAD THE TABLE", out)
        self.assertTrue(mark.exists(), "no new timer, and the watch goes on trying")
        host.run_makes_timer = True
        self.assertEqual(0, host.run("deadman", "arm")[0])
        self.assertFalse(mark.exists())
        for timer in (True, False):  # during the trial, and after the boot
            host.timer = timer
            for argv in ((None, "--restore"), (None,)):
                code, out = self.run_watch(host, *argv)
                self.assertEqual((0, None), (code, host.live), out)
        self.assertFalse([argv for argv in host.calls if argv[:2] == ["nft", "-f"]])

    def test_no_moment_of_the_arming_leaves_the_mark_of_a_drill_without_the_one_of_the_timer_that_fired(self):
        """In such a moment, or after a cut in it, the watch would load the tables."""
        host = self.ready(asked="#nobody asks\n", ports=(), live=None)
        host.paths.state_dir.mkdir(parents=True)
        fired, mark = host.paths.state_dir / "fired", tool.drill_mark(host.paths)
        for file in (fired, mark):
            file.write_text("2026-12-26T00:00:00Z\n", encoding="utf-8")
        gone, real = [], Path.unlink

        def unlink(path, *args, **options):
            real(path, *args, **options)
            gone.append((path.name, fired.exists(), mark.exists()))

        with mock.patch.object(Path, "unlink", unlink):
            self.assertEqual(0, host.run("deadman", "arm")[0])
        self.assertEqual([("drill-running", True, False), ("fired", False, False)], [one for one in gone if one[0] in (fired.name, mark.name)])

    def test_a_timer_that_is_armed_while_the_watch_restores_takes_the_mark_first(self):
        for fired in (False, True):
            with self.subTest(fired=fired):
                host = self.ready(asked="#nobody asks\n", live=None)
                host.paths.state_dir.mkdir(parents=True)
                mark = tool.drill_mark(host.paths)
                mark.write_text("r0-1\n", encoding="utf-8")
                if fired:
                    (host.paths.state_dir / "fired").write_text("2026-12-26T00:00:00Z\n", encoding="utf-8")
                    with mock.patch.object(tool, "fired_at", lambda paths, real=tool.fired_at: (real(paths), mark.unlink(missing_ok=True))[0]):
                        self.assertTrue(tool.restore(host, host.paths, io.StringIO()))
                else:
                    host.when[("nft", "-f")] = mark.unlink
                    self.assertTrue(tool.restore(host, host.paths, io.StringIO()))
                self.assertFalse(mark.exists())

    def test_the_unit_restores_after_every_end_and_has_the_time_for_a_drill(self):
        unit = (ROLE / "files/relay-agent-outer-filter-watch.service").read_text(encoding="utf-8")
        program = yaml.safe_load((ROLE / "defaults/main.yml").read_text(encoding="utf-8"))["relay_agent_outer_filter_tool_path"]
        self.assertIn(f"\nExecStart={program} watch\n", unit)
        self.assertIn(f"\nExecStopPost={program} watch --restore\n", unit)
        self.assertGreater(int(re.search(r"TimeoutStartSec=(\d+)", unit)[1]), tool.DRILL_SECONDS + 200)
        timer = (ROLE / "files/relay-agent-outer-filter-watch.timer").read_text(encoding="utf-8")
        self.assertIn("\nOnUnitActiveSec=30s\n", timer)
        # The release's own bound: the guard needs two bad readings, one interval apart, and then stops the VM.
        guard = yaml.safe_load((ROOT / "ansible/roles/relay_agent_vm_deadline_stop/defaults/main.yml").read_text(encoding="utf-8"))
        self.assertLessEqual(2 * guard["relay_agent_vm_deadline_stop_interval_s"] + 30, tool.DRILL_SECONDS)
        self.assertEqual(180, tool.DRILL_SECONDS)


class RuleSets(unittest.TestCase):
    """generated/rule-sets.md: the rules before and after, for the pull request."""

    def test_the_rules_before_are_the_storage_routers_with_the_inventorys_values(self):
        hosts = rof.host_rules()
        # Typed by hand from ansible/roles/storage_router/templates/storage-router.sh.j2 and inventory/hosts.yml.
        # All three hosts run the role (ai-node1/2 since C2 put the live reconcile in their host_vars), each for the
        # Home subnet and the Infra VLAN the nodes move to (vm_subnet, vm_subnet_infra).
        for node, address, iface, source in (("ai-node1", "192.168.2.2", "thunderbolt0", "10.55.0.1"),
                                              ("ai-node2", "192.168.2.3", "thunderbolt0", "10.55.0.2"),
                                              ("ai-node3", "192.168.2.4", "enp99s0", "10.55.1.9")):
            rules = []
            for net in ("192.168.0.0/24", "192.168.2.0/24"):
                rules += [
                    f"iptables -t nat -A POSTROUTING -s {net} -d 10.55.0.254 -o {iface} -j SNAT --to-source {source}",
                    f"iptables -t filter -A FORWARD -s {net} -d 10.55.0.254 -o {iface} -j ACCEPT",
                    f"iptables -t filter -A FORWARD -d {net} -i {iface} -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT",
                ]
            self.assertEqual({"address": address, "forwarding": True, "rules": rules}, hosts[node], node)

    def test_no_other_role_of_the_repository_writes_a_rule_on_a_proxmox_host(self):
        # If one appears, "before" is no longer complete and host_rules must learn it.
        writers = set()
        for path in (ROOT / "ansible/roles").rglob("*"):
            if path.is_file() and path.suffix in (".yml", ".j2", ".sh", ".py", ".conf"):
                text = path.read_text(encoding="utf-8")
                if re.search(r"iptables(-nft|-legacy)?\b[^\n]*( -A | -I |-restore)|\$IPT |ansible.builtin.iptables|\bnft (add|insert|-f)", text):
                    writers.add(path.relative_to(ROOT / "ansible/roles").parts[0])
        # gitea_light_runner loads only its own table (inet gitea_light) on the light runner VMs, not on a Proxmox host: each
        # play that names it is for gitea_light_runners and nothing else, which the second assertion holds.
        self.assertEqual({"storage_router", "relay_agent_outer_filter", "gitea_light_runner"}, writers)

        def names_the_light_role(node):
            """A role of the play, or an include_role or import_role of a task in it, also inside a block."""
            if isinstance(node, list):
                return any(names_the_light_role(item) for item in node)
            if not isinstance(node, dict):
                return False
            if node.get("role") == "gitea_light_runner" or "gitea_light_runner" in (node.get("roles") or []):
                return True
            if any(key.split(".")[-1] in ("include_role", "import_role") and isinstance(value, dict)
                   and value.get("name") == "gitea_light_runner" for key, value in node.items()):
                return True
            return any(names_the_light_role(value) for value in node.values())

        hosts = {str(play.get("hosts")) for path in sorted((ROOT / "ansible").glob("*.yml"))
                 for play in yaml.safe_load(path.read_text(encoding="utf-8")) or [] if names_the_light_role(play)}
        self.assertEqual({"gitea_light_runners"}, hosts)

    def test_the_document_shows_both_states_and_the_whole_table(self):
        text = rof.render_files(MODEL)[rof.RULE_SETS]
        for v in MODEL.vnets:
            self.assertIn(f"## {v.node}\n", text)
            self.assertIn(f"net.ipv4.conf.{v.name}.forwarding = 1", text)
            self.assertIn(f"What the table does for `{v.cidr}` on this host, beside the filter: `vmbr0v2` traffic leaves with "
                          f"{v.address}.", text)
        self.assertNotIn("-j SNAT --to-source 192.0.2", text, "Proxmox's own rule is not part of the change")
        for rule in rof.host_rules()["ai-node3"]["rules"]:
            self.assertIn(rule + "\n", text)
        self.assertIn(body_of(TEXT).strip(), text)
        self.assertIn("(9100-9101, 9300)", text)
        self.assertIn("/var/lib/relay-agent-bootstrap/before/", text)

    def test_the_bootstrap_records_what_the_document_says_it_records(self):
        bootstrap = (ROOT / "scripts/relay-agent-owner-bootstrap.sh").read_text(encoding="utf-8")
        text = rof.render_files(MODEL)[rof.RULE_SETS]
        for name in ("nft-ruleset.txt", "iptables-save.txt", "ip6tables-save.txt", "forwarding.txt", "address.json", "route.json"):
            self.assertIn(f"`{name}`", text)
            self.assertIn(f"$dir/{name}", bootstrap)


class Workflows(unittest.TestCase):
    @staticmethod
    def modules_of_the_renderer():
        """Its own file and every module of this repository that it imports, also through another one."""
        names, found = [rof.__name__], set()
        for name in names:  # the list grows while it is read
            for path in (f"scripts/{name}.py", f"scripts/edge/{name}.py"):
                if path not in found and (ROOT / path).is_file():
                    found.add(path)
                    for node in ast.walk(ast.parse((ROOT / path).read_text(encoding="utf-8"))):
                        if isinstance(node, ast.Import):
                            names += [part.name for part in node.names]
                        elif isinstance(node, ast.ImportFrom):
                            names.append(node.module)
        return found

    def test_a_change_to_any_input_starts_the_check_and_the_render(self):
        modules = self.modules_of_the_renderer()
        self.assertIn("scripts/relay_agent_firewall.py", modules)  # the blocked ports, by `from ... import`
        self.assertIn("scripts/edge/agent_pins.py", modules)
        for path in modules:
            self.assertIn(path, rof.__doc__, "the head of the renderer names what it renders from")
        for name in ("relay-agent-outer-filter", "relay-agent-site-render"):
            doc = yaml.safe_load((ROOT / f".gitea/workflows/{name}.yaml").read_text(encoding="utf-8"))
            for event in ("pull_request", "push"):
                paths = doc[True][event]["paths"]  # YAML 1.1 reads the key `on` as true
                for needed in ("kubernetes/infra/relay-agent-sdn/vnets.yaml", "kubernetes/infra/relay-agent-identity/agent-pins.yaml",
                               "kubernetes/infra/relay-agent-identity/identity.yaml", "inventory/hosts.yml",
                               "ansible/host_vars/ai-node*.yml", "ansible/roles/storage_router/**",
                               *sorted(modules)):
                    self.assertTrue(needed in paths or any(fnmatch.fnmatch(needed, path) for path in paths), (needed, name, event))

    @unittest.skipUnless(importlib.util.find_spec("fcntl"), "bash and a POSIX system")
    def test_the_lint_step_leaves_no_file_in_the_runners_checkout(self):
        doc = yaml.safe_load((ROOT / ".gitea/workflows/relay-agent-outer-filter.yaml").read_text(encoding="utf-8"))
        step = doc["jobs"]["relay-agent-outer-filter"]["steps"][-1]["run"]
        with tempfile.TemporaryDirectory() as scratch:
            checkout, stand_ins = Path(scratch, "checkout"), Path(scratch, "bin")
            (checkout / "ansible").mkdir(parents=True)
            stand_ins.mkdir()
            # `python3 -m venv DIR` makes DIR with the programs of the step, and each of them only succeeds.
            (stand_ins / "python3").write_text(
                '#!/bin/sh\nmkdir -p "$3/bin"\nfor name in pip yamllint ansible-playbook ansible-lint; do\n'
                '  printf "#!/bin/sh\\n" >"$3/bin/$name"\n  chmod 755 "$3/bin/$name"\ndone\n', encoding="utf-8")
            (stand_ins / "python3").chmod(0o755)
            done = subprocess.run(["bash", "-c", step], cwd=checkout, text=True, capture_output=True, check=False,
                                  env={"PATH": f"{stand_ins}:/usr/bin:/bin"})
            self.assertEqual(0, done.returncode, done.stderr)
            self.assertEqual(["ansible"], sorted(path.name for path in checkout.iterdir()))


class Role(unittest.TestCase):
    PREFIX = "relay_agent_outer_filter_"

    @classmethod
    def setUpClass(cls):
        cls.defaults = yaml.safe_load((ROLE / "defaults/main.yml").read_text(encoding="utf-8"))
        cls.tasks_text = (ROLE / "tasks/main.yml").read_text(encoding="utf-8")
        cls.tasks = yaml.safe_load(cls.tasks_text)
        cls.blocks = {task["when"]: task["block"] for task in cls.tasks if "block" in task}
        cls.install = cls.blocks["relay_agent_outer_filter_state in ['staged', 'present']"]
        cls.absent = cls.blocks["relay_agent_outer_filter_state == 'absent'"]
        cls.unit = UNIT_FILE.read_text(encoding="utf-8")

    def index(self, block, name):
        names = [task["name"] for task in block]
        self.assertIn(name, names)
        return names.index(name)

    def task(self, block, name):
        return block[self.index(block, name)]

    def test_it_is_off_by_default_and_then_inert(self):
        self.assertEqual("off", self.defaults["relay_agent_outer_filter_state"])
        self.assertEqual(3, len(self.tasks))
        self.assertEqual("ansible.builtin.assert", next(k for k in self.tasks[0] if k.startswith("ansible.")))
        self.assertNotIn("when", self.tasks[0])
        self.assertEqual(2, len(self.blocks))

    def test_every_task_carries_the_tag(self):
        for task in self.tasks:
            self.assertEqual(["relay_agent_outer_filter"], task["tags"], task["name"])

    def test_the_vnet_list_follows_the_dns_role(self):
        self.assertEqual("{{ relay_agent_vnet_dns_vnets | default([]) }}",
                         self.defaults["relay_agent_outer_filter_vnets"])

    def test_the_role_installs_no_package_and_renders_no_template(self):
        self.assertNotIn("ansible.builtin.apt", self.tasks_text)
        self.assertNotIn("ansible.builtin.template", self.tasks_text)
        self.assertFalse((ROLE / "templates").exists())

    def test_the_rendered_files_are_required_and_hash_checked_before_anything_is_copied(self):
        required = self.index(self.install, "Require the rendered files in the repository")
        hashed = self.index(self.install, "Require the rendered table to have its committed hash")
        first_copy = min(i for i, t in enumerate(self.install) if "ansible.builtin.copy" in t)
        self.assertEqual(0, required)
        self.assertLess(hashed, first_copy)
        sources = sorted(source for t in self.install for source in t.get("loop", [t.get("ansible.builtin.copy", {}).get("src")])
                         if "src" in t.get("ansible.builtin.copy", {}))
        self.assertEqual(["generated/90-relay-agent-vnet-ipv6.conf", "generated/relay-agent-outer.nft",
                          "generated/relay-agent-outer.sha256", "relay-agent-outer-filter-watch.service",
                          "relay-agent-outer-filter-watch.timer", "relay-agent-outer-filter.py",
                          "relay-agent-outer-filter.service"], sources)

    def test_no_vm_may_ask_for_a_drill_unless_the_hosts_own_vars_say_so(self):
        self.assertEqual("", self.defaults["relay_agent_outer_filter_drill_vmid"])
        play = (ROOT / "ansible/relay-agent-host.yml").read_text(encoding="utf-8")
        self.assertIn('outer_drill: "{{ relay_agent_host_outer_drill | default(false) | bool }}"', play)
        self.assertIn("{{ relay_agent_host_test_vmid if relay_agent_host_want.outer_drill else '' }}", play)
        self.assertIn("not (relay_agent_host_want.outer_drill | bool) or relay_agent_host_want.outer_filter == 'present'", play)
        # The run is the one R0 has, from the same file, and typed nowhere else.
        self.assertEqual("", self.defaults["relay_agent_outer_filter_drill_run"])
        self.assertIn("| from_yaml).runs.probe }}", play)
        self.assertEqual(2, play.count("""_run: "{{ relay_agent_host_drill_run if relay_agent_host_want.outer_drill else '' }}\""""))
        probe = yaml.safe_load((ROOT / "kubernetes/infra/relay-agent-identity/site.yaml").read_text(encoding="utf-8"))["runs"]["probe"]
        self.assertRegex(probe, f"^{tool.DRILL_RUN}$")
        # It is a change of the host's network, with its notice.
        self.assertIn('outer_drill: "{{ relay_agent_host_want.outer_drill }}"', play.split("relay_agent_host_network_inputs:")[1])
        for node in ("ai-node1", "ai-node2", "ai-node3"):
            values = yaml.safe_load((ROOT / f"ansible/host_vars/{node}.yml").read_text(encoding="utf-8"))
            self.assertIsNone(self.drill_problem(node, values), node)

    @staticmethod
    def drill_problem(node, values):
        """Why these host_vars may not hold what they say of the drill, or None. R0 needs it on, and the R1 gate off."""
        drill = values.get("relay_agent_host_outer_drill", False)
        if not isinstance(drill, bool):
            return "neither true nor false"
        if drill and node != "ai-node3":
            return "the test VM of R0 is on ai-node3 alone"
        if drill and values.get("relay_agent_host_outer_filter_state") != "present":
            return "there is no table that could be taken away"
        return None

    def test_the_drill_is_allowed_only_where_the_table_and_the_test_vm_are(self):
        on, there = {"relay_agent_host_outer_drill": True}, {"relay_agent_host_outer_filter_state": "present"}
        self.assertIsNone(self.drill_problem("ai-node3", {**on, **there}))
        self.assertIsNone(self.drill_problem("ai-node3", {**there, "relay_agent_host_outer_drill": False}))
        for node, values in (("ai-node3", on), ("ai-node3", {**on, "relay_agent_host_outer_filter_state": "off"}),
                             ("ai-node3", {**on, "relay_agent_host_outer_filter_state": "absent"}),
                             ("ai-node3", {**there, "relay_agent_host_outer_drill": "true"}),
                             ("ai-node1", {**on, **there}), ("ai-node2", {**on, **there})):
            with self.subTest(node, values=values):
                self.assertIsNotNone(self.drill_problem(node, values))

    def test_a_host_with_an_enabled_nftables_service_is_refused(self):
        refuse = self.task(self.install, "Refuse a host whose nftables.service would flush the table")
        self.assertEqual(["relay_agent_outer_filter_flusher.stdout | trim | length > 0",  # no answer is not a no
                          "not (relay_agent_outer_filter_flusher.stdout | trim).startswith('enabled')"],
                         refuse["ansible.builtin.assert"]["that"])
        self.assertLess(self.index(self.install, refuse["name"]), self.index(self.install, "Install the rendered table"))

    # What nft says of a table that is not there. Every other failure of a read says nothing about the table.
    ABSENT = "No such file or directory"

    def test_the_table_is_loaded_when_all_of_its_parts_are(self):
        read = self.task(self.install, "Read whether the table is loaded")
        self.assertEqual(["/usr/sbin/nft", "list", "table", "{{ item.0 }}", "{{ item.1 }}"], read["ansible.builtin.command"]["argv"])
        self.assertEqual([list(table) for table in tool.TABLES], read["loop"])
        self.assertEqual(["relay_agent_outer_filter_live.rc != 0", f"'{self.ABSENT}' not in relay_agent_outer_filter_live.stderr | default('')"],
                         read["failed_when"])
        self.assertIs(False, read["check_mode"])
        loaded = self.task(self.install, "Record whether this converge has to load the table")["ansible.builtin.set_fact"]
        self.assertEqual("{{ relay_agent_outer_filter_live.results | selectattr('rc', 'ne', 0) | list | length == 0 }}",
                         loaded["relay_agent_outer_filter_loaded"])
        # A part that is there alone is a loaded table too for what must not be replaced under it.
        self.assertEqual(["not (relay_agent_outer_filter_file_differs | bool) or relay_agent_outer_filter_live.results | selectattr('rc', 'eq', 0) | list | length == 0"],
                         self.task(self.install, "Refuse to stage a different file under a loaded table")["ansible.builtin.assert"]["that"])

    def test_ipv6_is_switched_off_on_agent_vnets_only(self):
        only = self.task(self.install, "Refuse a VNet that is no agent VNet")
        self.assertEqual(["relay_agent_outer_filter_vnets | map('regex_replace', '^(.*)$', '-net.ipv6.conf.\\\\1.disable_ipv6 = 1')"
                          " | difference(lookup('ansible.builtin.file', role_path ~ '/files/generated/90-relay-agent-vnet-ipv6.conf').splitlines())"
                          " | length == 0"], [" ".join(line.split()) for line in only["ansible.builtin.assert"]["that"]])
        self.assertNotIn("when", only)
        self.assertLess(self.index(self.install, only["name"]), self.index(self.install, "Set disable_ipv6 on this host's agent VNet bridges"))
        self.assertLess(self.index(self.install, only["name"]), min(i for i, t in enumerate(self.install) if "ansible.builtin.copy" in t))
        # The lines that it compares with are the ones the renderer writes.
        self.assertEqual(["-net.ipv6.conf.agentv1.disable_ipv6 = 1", "-net.ipv6.conf.agentv2.disable_ipv6 = 1", "-net.ipv6.conf.agentv3.disable_ipv6 = 1"],
                         [line for line in (ROLE / "files/generated/90-relay-agent-vnet-ipv6.conf").read_text(encoding="utf-8").splitlines() if not line.startswith("#")])

    def test_the_tools_path_is_the_one_in_the_watchs_unit(self):
        path = self.defaults["relay_agent_outer_filter_tool_path"]
        self.assertIn(f"relay_agent_outer_filter_tool_path == '{path}'", self.tasks[0]["ansible.builtin.assert"]["that"])
        watch = (ROLE / f"files/{tool.WATCH}.service").read_text(encoding="utf-8")
        self.assertEqual([path, path], re.findall(r"^Exec\w+=(\S+) watch", watch, re.M))

    def test_a_load_is_refused_unless_the_dead_man_timer_is_armed(self):
        refuse = self.task(self.install, "Refuse to load or change the table unless the dead-man timer is armed")
        self.assertEqual(["relay_agent_outer_filter_deadman.rc | default(-1) == 0"],
                         refuse["ansible.builtin.assert"]["that"])
        self.assertEqual(["relay_agent_outer_filter_needs_load | bool", "not ansible_check_mode"], refuse["when"])
        read = self.task(self.install, "Read the dead-man timer")
        self.assertEqual(["{{ relay_agent_outer_filter_tool_path }}", "deadman", "status"],
                         read["ansible.builtin.command"]["argv"])
        load = self.index(self.install, "Load the table (the dead-man timer is armed)")
        copy = self.index(self.install, "Install the rendered table")
        self.assertLess(self.index(self.install, refuse["name"]), copy)
        self.assertLess(copy, load)

    def test_the_file_is_proved_in_a_scratch_namespace_before_the_load(self):
        prove = self.index(self.install, "Prove that the installed file loads, in a scratch network namespace")
        self.assertLess(self.index(self.install, "Install the rendered table"), prove)
        self.assertLess(prove, self.index(self.install, "Load the table (the dead-man timer is armed)"))
        self.assertEqual(["{{ relay_agent_outer_filter_tool_path }}", "check-file"],
                         self.install[prove]["ansible.builtin.command"]["argv"])
        self.assertEqual("not ansible_check_mode", self.install[prove]["when"])  # in `staged` too

    def test_only_one_task_loads_and_only_in_state_present(self):
        loaders = [t for t in self.install
                   if t.get("ansible.builtin.systemd", {}).get("state") in ("started", "restarted", "reloaded")]
        self.assertEqual(["Load the table (the dead-man timer is armed)"], [t["name"] for t in loaders])
        self.assertEqual(["relay_agent_outer_filter_needs_load | bool", "not ansible_check_mode"], loaders[0]["when"])
        needs = self.task(self.install, "Record whether this converge loads")["ansible.builtin.set_fact"]
        self.assertIn("relay_agent_outer_filter_state == 'present'", needs["relay_agent_outer_filter_needs_load"])
        # No task runs `nft -f` or a flush itself: the unit loads the file, and nothing flushes.
        for block in (self.install, self.absent):
            for task in block:
                argv = task.get("ansible.builtin.command", {}).get("argv", [])
                self.assertFalse({"-f", "flush"} & set(argv if isinstance(argv, list) else argv.split()), task["name"])

    def test_a_converge_that_loads_leaves_the_unit_disabled_and_a_later_one_enables_it(self):
        disable = self.task(self.install, "Keep the unit disabled at boot while the table is being loaded")
        self.assertIs(False, disable["ansible.builtin.systemd"]["enabled"])
        # Before the file that a boot loads is replaced: a boot from then on comes up without the table, not with one that
        # nobody has proved and no timer watches. A host may not have the unit yet.
        self.assertLess(self.index(self.install, disable["name"]), self.index(self.install, "Install the rendered table"))
        self.assertLess(self.index(self.install, "Refuse to load or change the table unless the dead-man timer is armed"),
                        self.index(self.install, disable["name"]))
        self.assertEqual(["relay_agent_outer_filter_unit_file.stat.exists",
                          "(relay_agent_outer_filter_needs_load | bool) or (relay_agent_outer_filter_file_differs | bool)", "not ansible_check_mode"], disable["when"])
        look = self.task(self.install, "Look for the installed unit")
        self.assertEqual(f"/etc/systemd/system/{tool.UNIT}", look["ansible.builtin.stat"]["path"])
        self.assertLess(self.index(self.install, look["name"]), self.index(self.install, disable["name"]))
        enablers = [t for t in self.install if t.get("ansible.builtin.systemd", {}).get("enabled") is True
                    and t["ansible.builtin.systemd"]["name"] == tool.UNIT]
        self.assertEqual(1, len(enablers))
        self.assertEqual(["relay_agent_outer_filter_state == 'present'",
                          "not (relay_agent_outer_filter_needs_load | bool)", "not ansible_check_mode"],
                         enablers[0]["when"])
        self.assertNotIn("state", enablers[0]["ansible.builtin.systemd"])
        cancelled = self.task(self.install, "Refuse to enable the unit at boot while the dead-man timer is armed")
        self.assertEqual(["relay_agent_outer_filter_deadman.rc | default(-1) == 3"],
                         cancelled["ansible.builtin.assert"]["that"])
        self.assertLess(self.index(self.install, cancelled["name"]), self.index(self.install, enablers[0]["name"]))
        # A converge that stopped between the file and the load leaves another table in the kernel than a boot would load.
        equal = self.task(self.install, "Check that the loaded table is the one of the file that a boot will load")
        self.assertEqual("{{ [relay_agent_outer_filter_tool_path, 'check']"
                         " + (relay_agent_outer_filter_vnets | map('regex_replace', '^', '--vnet=') | list) }}",
                         " ".join(equal["ansible.builtin.command"]["argv"].split()))
        self.assertNotIn("failed_when", equal)
        self.assertEqual(enablers[0]["when"], equal["when"])
        self.assertEqual(self.index(self.install, equal["name"]) + 1, self.index(self.install, enablers[0]["name"]))

    def test_staging_never_replaces_the_file_under_a_loaded_table(self):
        refuse = self.task(self.install, "Refuse to stage a different file under a loaded table")
        self.assertEqual("relay_agent_outer_filter_state == 'staged'", refuse["when"])
        self.assertLess(self.index(self.install, refuse["name"]), self.index(self.install, "Install the rendered table"))
        # It is staged there because the tool or its names were lost. Both are back when the role refuses, so the next run arms.
        self.assertLess(self.index(self.install, "Install the check and dead-man tool"), self.index(self.install, refuse["name"]))

    def test_the_tool_is_never_on_a_host_without_the_names_it_asks_about(self):
        """`deadman arm` and `attached` read the VNets' names, and a tool that lies there alone could neither arm nor say that
        nothing is attached: no release would load the tables on such a host, and none would remove them."""
        named = self.index(self.install, "Install disable_ipv6 for the agent VNet bridges")
        self.assertEqual(tool.Paths().sysctl_file.as_posix(), self.install[named]["ansible.builtin.copy"]["dest"])
        # What can fail comes before the two. The names are on the disk before the tool begins: a power cut leaves no empty ones.
        self.assertLess(self.index(self.install, "Read whether the table is loaded"), named)
        flush, install = self.install[named + 1:named + 3]
        self.assertEqual(["sync", tool.Paths().sysctl_file.as_posix()], flush["ansible.builtin.command"]["argv"])
        self.assertFalse({"when", "failed_when"} & set(flush))
        self.assertEqual("Install the check and dead-man tool", install["name"])
        self.assertEqual("{{ relay_agent_outer_filter_tool_path }}", install["ansible.builtin.copy"]["dest"])
        # The timer is asked with the tool that armed it, and the refusal of an unarmed load changes nothing on the host.
        order = [self.index(self.install, name) for name in (
            "Read the dead-man timer", "Refuse to load or change the table unless the dead-man timer is armed",
            "Refuse to enable the unit at boot while the dead-man timer is armed", "Install disable_ipv6 for the agent VNet bridges")]
        self.assertEqual(sorted(order), order)
        # The removal ends with the names, so that one that was cut off can be made again.
        removed = self.task(self.absent, "Remove the unit, the files, the tool and the timer's state")["loop"]
        self.assertLess(removed.index("{{ relay_agent_outer_filter_tool_path }}"), removed.index(tool.Paths().sysctl_file.as_posix()))

    def test_the_removal_asks_the_tool_unless_a_power_cut_left_it_empty(self):
        """An empty file is what is left of a new one. It cannot be asked, and a removal that insists on its answer is refused for
        ever. The boot after such a cut has no timer and no table, and the role's own look at the bridge does not need the tool."""
        self.assertEqual("{{ relay_agent_outer_filter_tool_path }}", self.task(self.absent, "Look for the installed tool")["ansible.builtin.stat"]["path"])
        for name in ("Read what is attached to the agent VNet bridges", "Read the dead-man timer"):
            self.assertEqual("relay_agent_outer_filter_tool.stat.size | default(0) > 0", self.task(self.absent, name)["when"], name)
        self.assertEqual("relay_agent_outer_filter_vnets | length > 0", self.task(self.absent, "Read the ports of this host's agent VNet bridges")["when"])

    def test_the_last_acting_task_of_present_is_the_check(self):
        check = self.install[-2]
        self.assertEqual("Check the loaded table against the file", check["name"])
        argv = check["ansible.builtin.command"]["argv"]
        self.assertIn("[relay_agent_outer_filter_tool_path, 'check']", argv)
        self.assertIn("relay_agent_outer_filter_vnets", argv)
        self.assertIn("'--require-enabled'", argv)
        self.assertFalse(check["changed_when"])
        self.assertNotIn("failed_when", check)
        self.assertIn("ansible.builtin.debug", self.install[-1])

    def test_the_rollback_is_refused_while_a_vm_is_attached_or_the_timer_is_armed(self):
        refuse = self.index(self.absent, "Refuse the removal while an agent VM is attached or the dead-man timer is armed")
        for task in self.absent[:refuse]:
            self.assertFalse(task.get("changed_when", False), task["name"])
            self.assertTrue({"ansible.builtin.stat", "ansible.builtin.command", "ansible.builtin.find"} & set(task))
        that = self.absent[refuse]["ansible.builtin.assert"]["that"]
        self.assertEqual(["relay_agent_outer_filter_attached.rc | default(0) == 0",
                          "relay_agent_outer_filter_ports.matched | default(0) == 0",
                          "relay_agent_outer_filter_deadman.rc | default(3) == 3"], that)
        self.assertLess(refuse, self.index(self.absent, "Delete the tables"))

    def test_the_rollback_takes_every_table_and_takes_no_failed_read_for_gone(self):
        tables = [list(table) for table in tool.TABLES]
        read, back = self.task(self.absent, "Read which tables are loaded"), self.absent[-1]
        self.assertEqual("Read back that the tables are gone", back["name"])
        for task in (read, back):
            self.assertEqual(["nft", "list", "table", "{{ item.0 }}", "{{ item.1 }}"], task["ansible.builtin.command"]["argv"])
            self.assertEqual(tables, task["loop"])
            self.assertIs(False, task["check_mode"])
        self.assertIs(False, read["failed_when"])
        delete = self.task(self.absent, "Delete the tables")
        # Each is made first, as in the file of the table: a part that is not there does not keep the others.
        self.assertEqual(["nft", "; ".join(f"table {family} {name}; delete table {family} {name}" for family, name in tool.TABLES)],
                         delete["ansible.builtin.command"]["argv"])
        self.assertEqual("relay_agent_outer_filter_live.results | map(attribute='stderr', default='')"
                         f" | select('search', '{self.ABSENT}') | list | length < {len(tables)}", delete["when"])
        self.assertNotIn("failed_when", delete)
        self.assertEqual(f"relay_agent_outer_filter_gone.rc == 0 or '{self.ABSENT}' not in relay_agent_outer_filter_gone.stderr | default('')",
                         back["failed_when"])

    def test_no_run_of_the_watch_is_left_when_its_files_go(self):
        """A run that ends after them would write its numbers once more, and they would be served from then on."""
        stops = [(t["ansible.builtin.systemd"]["name"], t["when"]) for t in self.absent[:self.index(self.absent, "Delete the tables")]
                 if t.get("ansible.builtin.systemd", {}).get("state") == "stopped"]
        there = "relay_agent_outer_filter_watch_files.results[%d].stat.exists"
        self.assertEqual([(f"{tool.WATCH}.timer", there % 0), (f"{tool.WATCH}.service", there % 1),
                          (tool.UNIT, "relay_agent_outer_filter_unit_file.stat.exists")], stops)
        look = self.task(self.absent, "Look for the installed watch")
        self.assertEqual("/etc/systemd/system/{{ item }}", look["ansible.builtin.stat"]["path"])
        self.assertEqual([f"{tool.WATCH}.timer", f"{tool.WATCH}.service"], look["loop"])

    def test_the_rollback_removes_every_path_the_role_writes(self):
        written = set()
        for task in self.install:
            for module in ("ansible.builtin.copy", "ansible.builtin.file"):
                dest = task.get(module, {}).get("dest") or task.get(module, {}).get("path")
                if dest:
                    written.add(dest)
        written.remove("/etc/systemd/system/{{ item }}")
        written |= {f"/etc/systemd/system/{tool.WATCH}.{kind}" for kind in ("service", "timer")}
        written.add((tool.Paths().textfile_dir / tool.TEXTFILE).as_posix())  # by the watch
        self.assertEqual(10, len(written), written)
        removed = self.task(self.absent, "Remove the unit, the files, the tool and the timer's state")["loop"]
        for path in written:
            self.assertIn(path, removed)
        self.assertIn("/" + tool.Paths().state_dir.relative_to(tool.Paths().root).as_posix(), removed)

    def test_the_paths_of_the_role_are_the_paths_of_the_tool(self):
        paths = tool.Paths()
        for path in (paths.nft_file, paths.hash_file, paths.sysctl_file, paths.watch_file):
            self.assertIn("dest: " + path.as_posix(), self.tasks_text)
        self.assertIn(f"ExecStart=/usr/sbin/nft -f {paths.nft_file.as_posix()}", self.unit)
        self.assertIn(f"/etc/systemd/system/{tool.UNIT}", self.tasks_text)

    def test_the_unit_loads_before_the_network_and_the_guests_and_never_removes_the_table(self):
        lines = [line for line in self.unit.splitlines() if line and not line.startswith("#")]
        self.assertIn("Before=network-pre.target pve-guests.service shutdown.target", lines)
        self.assertIn("DefaultDependencies=no", lines)
        self.assertIn("Type=oneshot", lines)
        self.assertIn("RemainAfterExit=yes", lines)
        self.assertIn("WantedBy=sysinit.target", lines)
        # The network and the guests of the host wait for it, and systemd sets a oneshot no limit by itself. A load that does
        # not end gets the limit, the time after the first signal, and the same once more after the kill.
        limit, after = (int(re.findall(rf"^Timeout{name}Sec=(\d+)$", self.unit, re.M)[0]) for name in ("Start", "Stop"))
        self.assertLessEqual(limit + 2 * after, 60)
        self.assertGreaterEqual(limit, 20)
        self.assertFalse([line for line in lines if line.startswith("ExecStop")])
        self.assertFalse([line for line in lines if "flush" in line or "delete" in line])
        # Ordering only: a failed load must not keep pve-guests, and so the control planes, from starting.
        self.assertFalse([line for line in lines if line.startswith(("RequiredBy=", "BindsTo=", "PartOf="))])
        self.assertEqual(2, len([line for line in lines if line.startswith("Exec")]))

    def test_every_default_is_used_and_every_variable_has_a_source(self):
        used = set(re.findall(r"relay_agent_outer_filter_[a-z0-9_]+", self.tasks_text))
        registered = set(re.findall(r"register: (relay_agent_outer_filter_[a-z0-9_]+)", self.tasks_text))
        facts = {self.PREFIX + name for name in ("loaded", "file_differs", "needs_load")}
        self.assertEqual(set(self.defaults), used - registered - facts)

    def test_the_role_uses_builtin_modules_only(self):
        modules = set(re.findall(r"^\s+(?:- )?([a-z_]+\.[a-z_.]+):", self.tasks_text, re.M))
        self.assertTrue(modules)
        for module in modules:
            self.assertTrue(module.startswith("ansible.builtin."), module)

    def test_site_yml_and_the_justfile_do_not_apply_the_role(self):
        # The host tier applies this role: ansible/relay-agent-host.yml, run on the host by its own pull timer,
        # sets the role's switch as a play fact. In ansible/site.yml the role would run with its defaults on a
        # plain `just net`, from a workstation, and a justfile recipe would be a second way to apply it.
        plays = yaml.safe_load((ROOT / "ansible/site.yml").read_text(encoding="utf-8"))
        for play in plays:
            names = [role["role"] if isinstance(role, dict) else role for role in play.get("roles", [])]
            self.assertNotIn("relay_agent_outer_filter", names)
        site = (ROOT / "ansible/site.yml").read_text(encoding="utf-8")
        live = [line for line in site.splitlines() if not line.lstrip().startswith("#")]
        self.assertEqual([], [line for line in live if "relay_agent_outer_filter" in line])
        self.assertNotIn("just relay-agent-outer-filter", site)
        justfile = (ROOT / "justfile").read_text(encoding="utf-8")
        self.assertNotRegex(justfile, r"(?m)^relay-agent-outer-filter\b[^\n]*:")
        self.assertNotIn("--tags relay_agent_outer_filter", justfile)
        host_play = (ROOT / "ansible/relay-agent-host.yml").read_text(encoding="utf-8")
        self.assertIn("name: relay_agent_outer_filter\n", host_play)

    def test_the_runbook_has_the_sections_an_apply_needs(self):
        text = RUNBOOK.read_text(encoding="utf-8")
        for word in ("## Preconditions", "## Apply", "## Read-back", "## Rollback", "## Not proved",
                     "## If the timer fired", "## The lease check", "relay_agent_outer_filter_state",
                     "deadman arm", "deadman cancel", "results/s20e-outer.md", "OA1", "pvecm status",
                     "etcd status", "qnap-nfs", "--check --diff", "nft list table inet relay_agent_outer",
                     "disable_ipv6", "nftables.service", "relay_agent_outer_filter.py render",
                     # The firewall-bridge path: the precondition reads, the proof with a flagged NIC, and
                     # what a count on the guard means for a host's own guests.
                     "@agent_fwbr", "rule-sets.md", "net.ipv4.conf.all.arp_ignore", "net.ipv4.conf.all.rp_filter",
                     "firewall=1", "IN=fwbr", "host-local journal"):
            self.assertIn(word, text, word)
        # The host loads a table that is gone again by itself (`live_drift` of its pull), so by hand the pull goes first.
        console = text.split("**On the host, at once.**", 1)[1].split("```")[1]
        self.assertLess(console.index("systemctl stop relay-agent-host-pull.timer"), console.index("nft 'delete table"))
        # The watch does so too while the mark of a drill is there, and its stop at once: so it stops, the mark goes, and only
        # then the tables. It runs again at the end, or node_exporter keeps the numbers of before.
        stop = next(line for line in console.splitlines() if line.startswith("systemctl stop relay-agent-outer-filter-watch.timer"))
        self.assertIn(" relay-agent-outer-filter-watch.service", stop)
        order = [console.index(stop), console.index("rm -f /var/lib/relay-agent-outer-filter/drill-running"),
                 console.index("nft 'delete table"), console.rindex("nft 'delete table"),
                 console.index("systemctl start relay-agent-outer-filter-watch.timer")]
        self.assertEqual(sorted(order), order)
        # What `cancel` says there is what test_cancel_stops_the_timer_and_reports_a_firing holds: the mark stays.
        fired = " ".join(text.split("## If the timer fired\n", 1)[1].split("\n## ")[0].split())
        for word in ("With no timer armed and none fired it ends with 3", "from then on until the next `deadman arm`"):
            self.assertIn(word, fired)
        # The play refuses the table's switch alone: the page names what it wants with it.
        by_code = text.split("**By code.**", 1)[1].split("**On the host, at once.**")[0]
        for word in ("relay_agent_host_outer_filter_state", "relay_agent_host_vnet_dns_state", "relay_agent_host_outer_drill", "`apply: true`"):
            self.assertIn(word, by_code)


if __name__ == "__main__":
    unittest.main()
