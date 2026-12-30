"""relay_agent_firewall: the Proxmox firewall as code, disabled, and the Relay agent VM security group (stage
S21b of the relay VM-per-agent provider plan).

Loads the real compiler (scripts/relay_agent_firewall.py), the real pin table reader (scripts/edge/agent_pins.py)
and the committed module (kubernetes/infra/relay-agent-firewall/). No provider, no Proxmox and no network are
needed. Pinned here, from the plan's S21b success measure:

  * the stage: the datacenter `enable` is 0, `policy_in` and `policy_out` are ACCEPT, each host.fw gets
    `nf_conntrack_allow_invalid: 1` and `nftables: 0`; each of those flipped is refused;
  * the group: the first rule is the IPv6 drop; every ACCEPT names an IPv4 destination; the hard-deny set is
    plan A5's, typed a second time below; each of those broken is refused;
  * what the group does, by evaluating it: first match over the compiled rules for a list of destinations
    (the edge VIP on 443 and on 80, a hypervisor, a control plane, the NAS, the metadata address, CGNAT, a
    public resolver, a public address on 443 and on 25, the VNet gateway on 53 and on 8006, IPv6);
  * the hash D14 pins: the same for Proxmox's own spelling of the same rules, different for every change that
    changes what is filtered, and an error when a section cannot be read;
  * the inputs: every value null as committed, so nothing is generated; a complete set compiles; relay-worker-1,
    a non-node address, the nftables backend and an unset value are refused;
  * the hosts' side, over every mix of networks the hosts may report: no set holds a CIDR twice, a Kubernetes
    node reaches 8006 at most, and the hosts reach each other;
  * the module: its variables are the keys the compiler writes, nothing enables the firewall in HCL, the
    certificate of the API is always verified, and the runbook names every input and the safety steps.

The gateway and link addresses below are TEST FIXTURES. They are not estate allocations and must never be
copied into inputs.yaml or the pin table.

    python3 -m unittest discover -s scripts/tests -p "test_relay_agent_firewall.py" -v
"""
import ast
import contextlib
import copy
import functools
import importlib.util
import io
import ipaddress
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/relay_agent_firewall.py"
PINS = ROOT / "scripts/edge/agent_pins.py"
MODULE = ROOT / "kubernetes/infra/relay-agent-firewall"
RUNBOOK = ROOT / "docs/runbooks/relay-agent-vm-firewall.md"


def _load(name, path):
    old, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.dont_write_bytecode = old


fw = _load("relay_agent_firewall", SCRIPT)
pins = _load("agent_pins_for_firewall_test", PINS)

# Plan A5 "Hard-deny set", typed from the plan a second time. Do not import it from the compiler.
PLAN_HARD_DENY = {
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24",
    "192.168.0.0/16", "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4",
}

NODES = ["ai-node1", "ai-node2", "ai-node3"]
# FIXTURES, not estate allocations.
FIXTURE_GATEWAYS = {"ai-node1": "172.31.241.1", "ai-node2": "172.31.242.1", "ai-node3": "172.31.243.1"}
FIXTURE_INPUTS = {
    "version": 1,
    "source": "fixture",
    "read_at": "2026-12-25T00:00:00Z",
    "pve_firewall_version": "fixture",
    "firewall_backend": "iptables",
    "bridge_nf_call_iptables": {n: 1 for n in NODES},
    "conntrack": {n: {"count": 1000, "max": 262144} for n in NODES},
    "nics_with_firewall": [],
    "corosync_link_networks": ["172.30.1.0/24"],
    "migration_networks": ["172.30.1.0/24", "172.30.2.0/24"],
    "storage_peers": [{"address": "172.30.9.254", "what": "fixture NFS"}],
    "vm_agent_node_addresses": ["192.168.0.47", "192.168.0.48"],
}


# Read once and parsed once: the tests below compile several hundred models.
committed_table = functools.lru_cache(maxsize=None)(lambda: pins.load(complete=False))
ip_network = functools.lru_cache(maxsize=None)(ipaddress.ip_network)


def fixture_allows():
    """group_allows() of the REAL pin table for each host, with the fixture gateway addresses filled in."""
    table = copy.deepcopy(committed_table())
    for row in table["pins"]:
        if row["kind"] == "vnet-gateway":
            row["address"] = FIXTURE_GATEWAYS[row["node"]]
    return {node: pins.group_allows(table, node) for node in NODES}


def fixture_model(inputs=None, stage=None):
    return fw.build_model(stage or copy.deepcopy(fw.S21B_STAGE), inputs or copy.deepcopy(FIXTURE_INPUTS), NODES,
                          fixture_allows())


def in_public_set(entries, address):
    """ipset hash:net semantics: the most specific entry that holds the address decides; nomatch means no."""
    best = None
    for entry in entries:
        net = ip_network(entry["cidr"])
        if address.version == net.version and address in net and (best is None or net.prefixlen > best[0]):
            best = (net.prefixlen, entry["nomatch"])
    return best is not None and not best[1]


def evaluate(rules, entries, dest, proto="tcp", port=443):
    """The action of the first rule that matches an outgoing packet. Written here, not in the compiler."""
    address = ipaddress.ip_address(dest)
    for rule in rules:
        if rule.get("proto") and rule["proto"] != proto:
            continue
        if rule.get("dport") and rule["dport"] != str(port):
            continue
        target = rule.get("dest")
        if target:
            if target.startswith("+"):
                assert target == "+dc/agent-public-v4", target
                if not in_public_set(entries, address):
                    continue
            else:
                net = ipaddress.ip_network(target)
                if net.version != address.version or address not in net:
                    continue
        return rule["action"]
    return "POLICY"


class Stage(unittest.TestCase):
    def test_committed_stage_is_s21b(self):
        stage = json.loads((MODULE / "stage.json").read_text(encoding="utf-8"))
        self.assertEqual(fw.verify_stage(stage), [])
        self.assertEqual(stage["datacenter"]["enable"], 0)
        self.assertEqual(stage["datacenter"]["policy_in"], "ACCEPT")
        self.assertEqual(stage["datacenter"]["policy_out"], "ACCEPT")
        self.assertEqual(stage["datacenter"]["policy_forward"], "ACCEPT")
        self.assertEqual(stage["host"]["nf_conntrack_allow_invalid"], 1)
        self.assertEqual(stage["host"]["nftables"], 0)

    def test_every_flip_is_refused(self):
        flips = [
            ("datacenter", "enable", 1),
            ("datacenter", "enable", True),
            ("datacenter", "policy_in", "DROP"),
            ("datacenter", "policy_out", "DROP"),
            ("datacenter", "policy_forward", "DROP"),
            ("host", "nf_conntrack_allow_invalid", 0),
            ("host", "nftables", 1),
            ("host", "enable", 0),
        ]
        for section, key, value in flips:
            with self.subTest(section=section, key=key, value=value):
                stage = copy.deepcopy(fw.S21B_STAGE)
                stage[section][key] = value
                self.assertTrue(fw.verify_stage(stage))
                with self.assertRaises(fw.FirewallError):
                    fixture_model(stage=stage)

    def test_another_stage_name_or_key_is_refused(self):
        stage = copy.deepcopy(fw.S21B_STAGE)
        stage["stage"] = "S21c"
        self.assertTrue(fw.verify_stage(stage))
        stage = copy.deepcopy(fw.S21B_STAGE)
        stage["datacenter"]["extra"] = 1
        self.assertTrue(fw.verify_stage(stage))

    def test_tfvars_carry_the_stage(self):
        tfvars = fixture_model()["tfvars"]
        self.assertIs(tfvars["datacenter"]["enable"], False)
        self.assertEqual({tfvars["datacenter"][k] for k in ("policy_in", "policy_out", "policy_forward")}, {"ACCEPT"})
        self.assertIs(tfvars["host_options"]["nf_conntrack_allow_invalid"], True)
        self.assertIs(tfvars["host_options"]["nftables"], False)
        self.assertEqual(tfvars["pve_nodes"], NODES)


class Group(unittest.TestCase):
    def setUp(self):
        self.model = fixture_model()
        self.rules, self.entries = self.model["rules"], self.model["entries"]

    def test_hard_deny_is_the_plans(self):
        self.assertEqual(set(fw.HARD_DENY), PLAN_HARD_DENY)
        drops = {r["dest"] for r in self.rules
                 if r["action"] == "DROP" and r.get("dest") and r["dest"] != "::/0" and not r.get("proto")}
        self.assertEqual(drops, PLAN_HARD_DENY)
        self.assertEqual({e["cidr"] for e in self.entries if e["nomatch"]}, PLAN_HARD_DENY)

    def test_first_rule_is_the_ipv6_drop(self):
        first = self.rules[0]
        self.assertEqual((first["type"], first["action"], first["dest"]), ("out", "DROP", "::/0"))
        self.assertNotIn("proto", first)

    def test_every_accept_names_an_ipv4_destination(self):
        accepts = [r for r in self.rules if r["action"] == "ACCEPT"]
        self.assertTrue(accepts)
        for rule in accepts:
            with self.subTest(rule=rule["comment"]):
                dest = rule.get("dest")
                self.assertTrue(dest)
                if dest.startswith("+"):
                    self.assertEqual(dest, "+dc/agent-public-v4")
                    for entry in self.entries:
                        self.assertEqual(ipaddress.ip_network(entry["cidr"]).version, 4)
                else:
                    self.assertEqual(ipaddress.ip_network(dest).version, 4)

    def test_order_is_a5(self):
        tags = [r["comment"].split()[0] for r in self.rules]
        self.assertEqual(tags, sorted(tags))
        self.assertEqual(sorted(set(tags)), ["A5.1", "A5.2", "A5.3", "A5.4", "A5.5", "A5.6"])
        self.assertTrue(all(r["type"] == "out" for r in self.rules))
        self.assertTrue(all(r["log"] != "nolog" for r in self.rules if r["action"] == "DROP"))

    def test_estate_allows_are_the_pin_table(self):
        literal = {(r["dest"], r["proto"], r["dport"]) for r in self.rules
                   if r["action"] == "ACCEPT" and not r["dest"].startswith("+")}
        want = {("192.168.2.51/32", "tcp", "443")}
        for gateway in FIXTURE_GATEWAYS.values():
            want |= {(f"{gateway}/32", "udp", "53"), (f"{gateway}/32", "tcp", "53")}
        self.assertEqual(literal, want)

    def test_public_set_has_no_slash_zero_and_covers_everything_else(self):
        matches = [ipaddress.ip_network(e["cidr"]) for e in self.entries if not e["nomatch"]]
        self.assertTrue(all(net.prefixlen > 0 for net in matches))
        self.assertEqual(list(ipaddress.collapse_addresses(matches)), [ipaddress.ip_network("0.0.0.0/0")])

    def test_what_the_group_does(self):
        gateway = FIXTURE_GATEWAYS["ai-node3"]
        rows = [
            ("192.168.2.51", "tcp", 443, "ACCEPT", "the edge VIP"),
            ("192.168.2.51", "tcp", 80, "DROP", "the edge VIP on another port"),
            ("192.168.2.51", "udp", 443, "DROP", "the edge VIP on udp"),
            ("192.168.0.51", "tcp", 443, "DROP", "where the edge was"),
            ("192.168.2.4", "tcp", 8006, "DROP", "a hypervisor's API"),
            ("192.168.0.4", "tcp", 8006, "DROP", "a hypervisor's API"),
            ("192.168.0.4", "tcp", 22, "DROP", "a hypervisor's SSH"),
            ("192.168.0.41", "tcp", 6443, "DROP", "a control plane"),
            ("192.168.0.47", "tcp", 30820, "DROP", "the OpenBao NodePort"),
            ("192.168.1.225", "tcp", 2049, "DROP", "the NAS"),
            ("192.168.0.1", "udp", 53, "DROP", "the LAN gateway as a resolver"),
            ("10.96.0.1", "tcp", 443, "DROP", "the Kubernetes API service"),
            ("10.244.1.5", "tcp", 80, "DROP", "a pod"),
            ("10.55.0.254", "tcp", 2049, "DROP", "the NAS storage address"),
            ("169.254.169.254", "tcp", 80, "DROP", "metadata"),
            ("100.64.0.1", "tcp", 443, "DROP", "CGNAT"),
            ("127.0.0.1", "tcp", 443, "DROP", "loopback"),
            ("224.0.0.251", "udp", 5353, "DROP", "multicast"),
            ("255.255.255.255", "udp", 9, "DROP", "broadcast"),
            (gateway, "udp", 53, "ACCEPT", "DNS to the VNet gateway"),
            (gateway, "tcp", 53, "ACCEPT", "DNS to the VNet gateway"),
            (gateway, "tcp", 8006, "DROP", "the VNet gateway is the host: its API"),
            (gateway, "tcp", 22, "DROP", "the VNet gateway is the host: its SSH"),
            ("172.31.243.7", "tcp", 443, "DROP", "a sibling agent VM"),
            ("8.8.8.8", "udp", 53, "DROP", "a public resolver"),
            ("8.8.8.8", "tcp", 53, "DROP", "a public resolver"),
            ("1.1.1.1", "tcp", 443, "ACCEPT", "the internet"),
            ("140.82.112.3", "tcp", 22, "ACCEPT", "the internet, ssh"),
            ("1.1.1.1", "icmp", 0, "ACCEPT", "the internet, icmp"),
            ("1.1.1.1", "tcp", 25, "DROP", "smtp (O14)"),
            ("1.1.1.1", "udp", 25, "DROP", "port 25 on udp"),
            ("1.1.1.1", "tcp", 465, "DROP", "mail over TLS"),
            ("1.1.1.1", "tcp", 587, "DROP", "mail submission"),
            ("1.1.1.1", "tcp", 853, "DROP", "DNS over TLS"),
            ("1.1.1.1", "udp", 853, "DROP", "DNS over QUIC"),
            ("2606:4700:4700::1111", "tcp", 443, "DROP", "IPv6"),
            ("fe80::1", "tcp", 8006, "DROP", "the host's link-local address"),
        ]
        for dest, proto, port, want, what in rows:
            with self.subTest(what=what, dest=dest, proto=proto, port=port):
                self.assertEqual(evaluate(self.rules, self.entries, dest, proto, port), want)

    def test_nothing_reaches_the_policy(self):
        # The group ends in a drop of its own, so the result does not rest on the VM's policy_out.
        for dest in ("203.0.113.9", "192.168.2.51", "2001:db8::1"):
            self.assertNotEqual(evaluate(self.rules, self.entries, dest, "sctp", 1), "POLICY")

    def test_mutants_are_refused(self):
        def mutate(fn):
            rules, entries = copy.deepcopy(self.rules), copy.deepcopy(self.entries)
            fn(rules, entries)
            return fw.verify_group(rules, entries)

        self.assertEqual(fw.verify_group(self.rules, self.entries), [])
        internet = next(i for i, r in enumerate(self.rules) if r.get("dest") == "+dc/agent-public-v4")
        deny = next(i for i, r in enumerate(self.rules) if r.get("dest") == "192.168.0.0/16")
        mutants = {
            "an accept with no destination": lambda r, e: r[internet].pop("dest"),
            "an accept to an unscoped set": lambda r, e: r[internet].update(dest="+agent-public-v4"),
            "an estate accept with no destination": lambda r, e: r[1].pop("dest"),
            "an estate accept that is a network": lambda r, e: r[1].update(dest="192.168.0.0/24"),
            "an estate accept with no port": lambda r, e: r[1].pop("dport"),
            "an IPv6 accept": lambda r, e: r.insert(1, {"type": "out", "action": "ACCEPT", "dest": "2001:db8::/32",
                                                        "log": "nolog"}),
            "the IPv6 drop not first": lambda r, e: r.append(r.pop(0)),
            "the IPv6 drop narrowed to tcp": lambda r, e: r[0].update(proto="tcp"),
            "a hard-deny entry missing": lambda r, e: r.pop(deny),
            "an extra deny": lambda r, e: r.insert(deny, {"type": "out", "action": "DROP", "dest": "8.8.8.0/24",
                                                          "log": "info"}),
            "the internet allow before the denies": lambda r, e: r.insert(1, r.pop(internet)),
            "an estate allow after the denies": lambda r, e: r.insert(internet - 1, r.pop(1)),
            "no drop of udp/53": lambda r, e: r.pop(next(i for i, x in enumerate(r) if x["action"] == "DROP"
                                                          and x.get("proto") == "udp" and x.get("dport") == "53")),
            "no drop of tcp/25": lambda r, e: r.pop(next(i for i, x in enumerate(r) if x["action"] == "DROP"
                                                          and x.get("proto") == "tcp" and x.get("dport") == "25")),
            "no default drop": lambda r, e: r.pop(),
            "an ingress rule": lambda r, e: r.insert(1, {"type": "in", "action": "ACCEPT", "dest": "192.168.2.51/32",
                                                         "proto": "tcp", "dport": "22", "log": "nolog"}),
            "a drop with no log": lambda r, e: r[deny].update(log="nolog"),
            "a disabled rule": lambda r, e: r[deny].update(enabled=False),
            "a public estate allow": lambda r, e: r[1].update(dest="8.8.8.8/32"),
            "a nomatch missing": lambda r, e: e.pop(next(i for i, x in enumerate(e) if x["cidr"] == "10.0.0.0/8")),
            "a /0 in the set": lambda r, e: e.insert(0, {"cidr": "0.0.0.0/0", "nomatch": False}),
            "half the internet": lambda r, e: e.pop(0),
            "an IPv6 entry": lambda r, e: e.append({"cidr": "::/1", "nomatch": False}),
        }
        for name, fn in mutants.items():
            with self.subTest(mutant=name):
                self.assertTrue(mutate(fn), f"{name} was accepted")


class Hash(unittest.TestCase):
    def setUp(self):
        self.model = fixture_model()
        self.text = fw.render_fragment(self.model["rules"], self.model["entries"])

    def test_round_trip(self):
        self.assertRegex(self.model["hash"], r"^[0-9a-f]{64}$")
        self.assertEqual(fw.hash_cluster_fw(self.text), self.model["hash"])
        self.assertEqual(self.model["tfvars"]["relay_agent_egress_sha256"], self.model["hash"])

    def test_inside_a_whole_cluster_fw(self):
        whole = (
            "[OPTIONS]\n\nenable: 0\npolicy_in: ACCEPT\n\n[IPSET management] # who\n\n192.168.0.0/23\n"
            "!192.168.0.41\n\n" + self.text + "\n[RULES]\n\nIN ACCEPT -source +dc/management -p tcp -dport 8006\n"
        )
        self.assertEqual(fw.hash_cluster_fw(whole), self.model["hash"])

    def test_proxmox_spelling_of_the_same_rules_is_the_same_hash(self):
        variants = {
            "no comments": re.sub(r" # .*", "", self.text),
            "a bare host for a /32": self.text.replace("192.168.2.51/32", "192.168.2.51"),
            "no -log on an accept": self.text.replace(" -log nolog", ""),
            "option order": self.text.replace("-dest 192.168.2.51/32 -p tcp -dport 443",
                                              "-p tcp -dport 443 -dest 192.168.2.51/32"),
            "long option names": self.text.replace(" -p tcp", " -proto tcp").replace(" -dest ", " --dest "),
            "upper case headers": self.text.replace("[group ", "[GROUP ").replace("[IPSET ", "[ipset "),
            "set entries in another order": re.sub(r"(0\.0\.0\.0/1.*\n)(128\.0\.0\.0/1.*\n)", r"\2\1", self.text),
            "extra spacing": self.text.replace("OUT DROP", "OUT  DROP").replace("\n", "\r\n"),
        }
        for name, text in variants.items():
            with self.subTest(variant=name):
                self.assertNotEqual(text, self.text)
                self.assertEqual(fw.hash_cluster_fw(text), self.model["hash"])

    def test_every_real_change_is_another_hash(self):
        lines = self.text.splitlines()
        first = next(i for i, line in enumerate(lines) if line.startswith("OUT DROP -dest ::/0"))
        swapped = lines[:]
        swapped[first], swapped[first + 1] = swapped[first + 1], swapped[first]
        changes = {
            "two rules swapped": "\n".join(swapped) + "\n",
            "a nomatch removed": self.text.replace("!192.168.0.0/16", "192.168.0.0/16"),
            "a nomatch entry deleted": re.sub(r"!10\.0\.0\.0/8.*\n", "", self.text),
            "a deny rule deleted": re.sub(r"OUT DROP -dest 10\.0\.0\.0/8.*\n", "", self.text),
            "a rule disabled": self.text.replace("OUT DROP -dest 10.0.0.0/8", "|OUT DROP -dest 10.0.0.0/8"),
            "the set unscoped": self.text.replace("+dc/agent-public-v4", "+agent-public-v4"),
            "a log level changed": self.text.replace("OUT DROP -dest ::/0 -log info", "OUT DROP -dest ::/0 -log nolog"),
            "a port changed": self.text.replace("-dport 443", "-dport 8443"),
            "a pin widened": self.text.replace("192.168.2.51/32", "192.168.2.0/24"),
            "a rule added": self.text + "OUT ACCEPT -dest 192.168.0.4/32 -p tcp -dport 8006 -log nolog\n",
            "an ingress rule added": self.text + "IN ACCEPT -p tcp -dport 22\n",
            "an entry added": self.text.replace("128.0.0.0/1 ", "192.168.0.4\n128.0.0.0/1 "),
            "a macro": self.text.replace("OUT ACCEPT -dest 192.168.2.51/32", "OUT HTTPS(ACCEPT) -dest 192.168.2.51/32"),
        }
        for name, text in changes.items():
            with self.subTest(change=name):
                self.assertNotEqual(text, self.text)
                self.assertNotEqual(fw.hash_cluster_fw(text), self.model["hash"])

    def test_unreadable_input_is_an_error_not_a_hash(self):
        group_only = self.text[self.text.index("[group "):]
        set_only = self.text[:self.text.index("[group ")]
        cases = {
            "empty": "",
            "no group": set_only,
            "no set": group_only,
            "the group twice": self.text + group_only,
            "an unknown option": self.text + "OUT DROP -bogus 1\n",
            "an option with no value": self.text + "OUT DROP -dest\n",
            "not a rule": self.text + "GROUP other\n",
            "an unknown action": self.text + "OUT ALLOW -dest 192.0.2.1\n",
            "another group's name": self.text.replace("[group relay-agent-egress]", "[group relay-agent-egres]"),
        }
        for name, text in cases.items():
            with self.subTest(case=name):
                with self.assertRaises(fw.FirewallError):
                    fw.hash_cluster_fw(text)

    def test_hash_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cluster.fw"
            path.write_text(self.text, encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(fw.main(["hash", "--cluster-fw", str(path), "--expect", self.model["hash"]]), 0)
                self.assertEqual(fw.main(["hash", "--cluster-fw", str(path), "--expect", "0" * 64]), 1)
                path.write_text("[OPTIONS]\n", encoding="utf-8")
                self.assertEqual(fw.main(["hash", "--cluster-fw", str(path)]), 1)
            self.assertEqual(out.getvalue().split()[0], self.model["hash"])
            self.assertIn("MISMATCH", err.getvalue())
            self.assertIn("REFUSED", err.getvalue())

    def test_a_hash_that_is_none_is_refused_and_not_left_out(self):
        # The runbook takes it from a file: `--expect "$(cat <the file>)"` is empty when the file is not there.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cluster.fw"
            path.write_text(self.text, encoding="utf-8")
            for given in ("", "  \n", self.model["hash"][:63], self.model["hash"] + "0", "g" * 64):
                out, err = io.StringIO(), io.StringIO()
                with self.subTest(expect=given), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self.assertEqual(fw.main(["hash", "--cluster-fw", str(path), "--expect", given]), 1)
                    self.assertIn("REFUSED: --expect", err.getvalue())
                    self.assertEqual(out.getvalue(), "", "a hash was printed as if it had been compared")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    fw.main(["hash", "--cluster-fw", str(path), "--expect", f" {self.model['hash'].upper()}\n"]), 0)

    def test_the_host_path_needs_the_standard_library_only(self):
        tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
        top = set()
        for node in tree.body:
            if isinstance(node, ast.Import):
                top |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                top.add(node.module.split(".")[0])
        self.assertEqual(top - set(sys.stdlib_module_names) - {"__future__"}, set())
        source = SCRIPT.read_text(encoding="utf-8")
        for word in ("socket", "urllib", "http.client", "subprocess", "requests", "paramiko", "os.environ"):
            self.assertNotIn(word, source)


class Inputs(unittest.TestCase):
    def test_committed_inputs_are_all_unset_or_all_set(self):
        inputs = fw.load_inputs()
        self.assertEqual(set(inputs), set(fw.INPUT_KEYS) | {"version"})
        unset = fw.unset_inputs(inputs)
        generated = [p for p in (fw.TFVARS, fw.FRAGMENT, fw.HASH_FILE) if p.exists()]
        if unset:
            # Before S21a: nothing may be generated, so no hash compiled from incomplete data is committed.
            self.assertEqual(generated, [], "generated/ exists but inputs.yaml is incomplete")
        else:
            self.assertEqual(len(generated), 3, "inputs.yaml is complete: run `render` and commit generated/")

    def test_the_link_networks_come_from_what_the_hosts_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            inputs, facts = Path(tmp) / "inputs.yaml", Path(tmp) / "host-facts.yaml"
            typed = {key: value for key, value in FIXTURE_INPUTS.items() if key not in fw.FACT_KEYS}
            inputs.write_text(yaml.safe_dump(typed), encoding="utf-8")
            facts.write_text(yaml.safe_dump({"corosync_link_networks": ["172.30.1.0/24"], "migration_networks": []}),
                             encoding="utf-8")
            merged = fw.load_inputs(inputs, facts)
            self.assertEqual(merged["corosync_link_networks"], ["172.30.1.0/24"])
            self.assertEqual(fw.unset_inputs(merged), ["migration_networks"], "not reported yet is unset")
            inputs.write_text(yaml.safe_dump(FIXTURE_INPUTS), encoding="utf-8")
            with self.assertRaisesRegex(fw.FirewallError, "is read from host-facts.yaml"):
                fw.load_inputs(inputs, facts)

    def test_a_link_network_of_another_form_is_refused_where_it_is_read(self):
        """Before anything uses it: the reader of the pin table takes the two lists as they are. Only [] is "not reported"."""
        with tempfile.TemporaryDirectory() as tmp:
            inputs, facts = Path(tmp) / "inputs.yaml", Path(tmp) / "host-facts.yaml"
            inputs.write_text(yaml.safe_dump({"version": 1}), encoding="utf-8")

            def load(**reported):
                facts.write_text(yaml.safe_dump({**{key: [] for key in fw.FACT_KEYS}, **reported}), encoding="utf-8")
                return fw.load_inputs(inputs, facts)

            self.assertEqual({key: load()[key] for key in fw.FACT_KEYS}, dict.fromkeys(fw.FACT_KEYS))
            for key in fw.FACT_KEYS:
                for value in ({}, "", None, 0, "172.30.1.0/24", {"cidr": "172.30.1.0/24"}, [{"cidr": "172.30.1.0/24"}],
                              ["nonsense"], ["172.30.1.5/24"], ["172.30.1.0/24", None]):
                    with self.subTest(key=key, value=value):
                        with self.assertRaisesRegex(fw.FirewallError, rf"host-facts\.yaml: {key}\b"):
                            load(**{key: value})
            for text in ("", "version: 1\n", f"version: 1\n{fw.FACT_KEYS[0]}: []\n"):
                with self.subTest(file=text):
                    facts.write_text(text, encoding="utf-8")
                    with self.assertRaisesRegex(fw.FirewallError, r"host-facts\.yaml must be a mapping"):
                        fw.load_inputs(inputs, facts)

    def test_committed_state_passes_check(self):
        code, lines = fw.check(require_complete=False)
        self.assertEqual(code, 0, lines)
        if fw.unset_inputs(fw.load_inputs()):
            code, lines = fw.check(require_complete=True)
            self.assertEqual(code, 1)
            self.assertIn("INCOMPLETE", " ".join(lines))

    def test_fixture_inputs_compile(self):
        errors, warnings = fw.validate_inputs(copy.deepcopy(FIXTURE_INPUTS), NODES, FIXTURE_GATEWAYS)
        self.assertEqual((errors, warnings), ([], []))

    def refused_cases(self):
        def with_(key, value):
            inputs = copy.deepcopy(FIXTURE_INPUTS)
            inputs[key] = value
            return inputs

        return {
            "relay-worker-1 as a VM agent node": with_("vm_agent_node_addresses", ["192.168.0.52"]),
            "a hypervisor as a VM agent node": with_("vm_agent_node_addresses", ["192.168.0.4"]),
            "a network as a VM agent node": with_("vm_agent_node_addresses", ["192.168.0.0/23"]),
            "the nftables backend": with_("firewall_backend", "nftables"),
            "an unset backend": with_("firewall_backend", None),
            "an unset corosync list": with_("corosync_link_networks", None),
            "an empty corosync list": with_("corosync_link_networks", []),
            "a corosync host address": with_("corosync_link_networks", ["172.30.1.5"]),
            "a corosync network with host bits": with_("corosync_link_networks", ["172.30.1.5/24"]),
            "a corosync network over an agent VNet": with_("corosync_link_networks", ["172.31.240.0/20"]),
            "the whole internet as a link": with_("migration_networks", ["0.0.0.0/0"]),
            "a corosync network with a netmask": with_("corosync_link_networks", ["192.168.0.0/255.255.254.0"]),
            "a Kubernetes node as a corosync network": with_("corosync_link_networks", ["192.168.0.41/32"]),
            "a Kubernetes node as a migration network": with_("migration_networks", ["172.30.1.0/24", "192.168.0.52/32"]),
            "an IPv6 link": with_("migration_networks", ["fd00::/64"]),
            "no storage peer": with_("storage_peers", []),
            "a storage peer network": with_("storage_peers", [{"address": "172.30.9.0/24", "what": "x"}]),
            "a storage peer in an agent VNet": with_("storage_peers", [{"address": "172.31.241.9", "what": "x"}]),
            "a Kubernetes node as a storage peer": with_("storage_peers", [{"address": "192.168.0.52", "what": "x"}]),
            "a storage peer with no description": with_("storage_peers", [{"address": "172.30.9.254"}]),
            "a firewalled NIC with no reason": with_("nics_with_firewall",
                                                     [{"node": "ai-node1", "vmid": 1, "nic": "net0", "explained": ""}]),
            "conntrack for two hosts": with_("conntrack", {"ai-node1": {"count": 1, "max": 2}}),
            "conntrack that is not a number": with_("conntrack", {n: {"count": "few", "max": 2} for n in NODES}),
            "a bridge setting that is not 0 or 1": with_("bridge_nf_call_iptables", {n: 2 for n in NODES}),
            "peers that are a string": with_("storage_peers", "nonsense"),
            "a corosync network that is a mapping": with_("corosync_link_networks", [{"cidr": "172.30.1.0/24"}]),
            "a VM agent node that is a mapping": with_("vm_agent_node_addresses", [{"address": "192.168.0.47"}]),
            "an unknown key": with_("extra", 1),
            "a timestamp that is not a string": with_("read_at", 20261225),
            "version 2": with_("version", 2),
        }

    def test_refusals(self):
        for name, inputs in self.refused_cases().items():
            with self.subTest(case=name):
                errors, _ = fw.validate_inputs(inputs, NODES, FIXTURE_GATEWAYS)
                self.assertTrue(errors, f"{name} was accepted")
                with self.assertRaises(fw.FirewallError):
                    fixture_model(inputs=inputs)

    def check_with(self, inputs, require_complete=False):
        """check() of INPUTS with the fixture's hosts, on a tree where nothing is generated."""
        absent = Path("/nonexistent/generated")
        with mock.patch.object(fw, "load_inputs", return_value=inputs), \
                mock.patch.object(fw, "committed_hosts", return_value=(NODES, FIXTURE_GATEWAYS)), \
                mock.patch.object(fw, "TFVARS", absent), mock.patch.object(fw, "FRAGMENT", absent), \
                mock.patch.object(fw, "HASH_FILE", absent):
            return fw.check(require_complete)

    def test_check_refuses_a_wrong_value_while_another_is_not_set(self):
        for name, inputs in self.refused_cases().items():
            wrong = [key for key in inputs if inputs[key] != FIXTURE_INPUTS.get(key)]
            if inputs[wrong[0]] is None:
                continue  # not set is not wrong: the next test
            inputs = {**inputs, ("read_at" if wrong == ["source"] else "source"): None}
            with self.subTest(case=name):
                code, lines = self.check_with(inputs)
                self.assertEqual(code, 1, lines)
                self.assertTrue(all(line.startswith("REFUSED: ") for line in lines), lines)
                self.assertNotIn("source is not set", " ".join(lines), "what is missing is not an error of the value")

    def test_check_passes_what_is_only_not_set_yet(self):
        for unset in (list(fw.INPUT_KEYS), ["source"], ["storage_peers", "corosync_link_networks"]):
            inputs = {**copy.deepcopy(FIXTURE_INPUTS), **{key: None for key in unset}}
            with self.subTest(unset=unset):
                code, lines = self.check_with(inputs)
                self.assertEqual(code, 0, lines)
                self.assertIn("INCOMPLETE", lines[-1])
                for key in unset:
                    self.assertIn(key, lines[-1])
                self.assertEqual(self.check_with(inputs, require_complete=True)[0], 1)

    def test_the_hosts_and_gateways_of_an_incomplete_check_are_the_committed_ones(self):
        nodes, gateways = fw.committed_hosts()
        self.assertEqual(sorted(nodes), NODES)
        vnets = yaml.safe_load((ROOT / "kubernetes/infra/relay-agent-sdn/vnets.yaml").read_text(encoding="utf-8"))
        self.assertEqual(gateways, {node: row["gateway"] for node, row in vnets["hosts"].items() if row["gateway"]})

    def test_warnings(self):
        inputs = copy.deepcopy(FIXTURE_INPUTS)
        inputs["conntrack"]["ai-node3"] = {"count": 200000, "max": 262144}
        inputs["vm_agent_node_addresses"] = []
        inputs["nics_with_firewall"] = [{"node": "ai-node1", "vmid": 4201, "nic": "net0", "explained": "fixture"}]
        errors, warnings = fw.validate_inputs(inputs, NODES, FIXTURE_GATEWAYS)
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 3)

    def test_a_node_with_two_gateways_or_none_is_refused(self):
        allows = fixture_allows()
        allows["ai-node1"] = [a for a in allows["ai-node1"] if a[2] != 53]
        with self.assertRaises(fw.FirewallError):
            fw.build_model(copy.deepcopy(fw.S21B_STAGE), copy.deepcopy(FIXTURE_INPUTS), NODES, allows)
        allows = fixture_allows()
        del allows["ai-node2"]
        with self.assertRaises(fw.FirewallError):
            fw.build_model(copy.deepcopy(fw.S21B_STAGE), copy.deepcopy(FIXTURE_INPUTS), NODES, allows)


class HostSide(unittest.TestCase):
    def setUp(self):
        self.tfvars = fixture_model()["tfvars"]
        self.sets = self.tfvars["ipsets"]

    def test_management_set(self):
        entries = self.sets["management"]["cidrs"]
        match = {e["cidr"] for e in entries if not e["nomatch"]}
        nomatch = {e["cidr"] for e in entries if e["nomatch"]}
        self.assertEqual(match, {"192.168.0.0/23", "192.168.50.0/24", "192.168.99.0/24", "172.30.1.0/24"})
        self.assertEqual(nomatch, {f"{a}/32" for a in fw.KUBERNETES_NODES})
        self.assertIn("192.168.0.52/32", nomatch)

    def test_kubernetes_nodes_are_known_to_the_pin_table(self):
        for address in fw.KUBERNETES_NODES:
            self.assertIn(address, pins.DENIED_ADDRESSES)

    def test_vm_agent_nodes(self):
        self.assertEqual([e["cidr"] for e in self.sets["vm-agent-nodes"]["cidrs"]],
                         ["192.168.0.47/32", "192.168.0.48/32"])
        self.assertNotIn("192.168.0.52/32", json.dumps(self.sets["vm-agent-nodes"]))
        uses = [r for r in self.tfvars["host_rules"] if "vm-agent-nodes" in (r.get("source") or "")]
        self.assertEqual([(r["type"], r["proto"], r["dport"]) for r in uses], [("in", "tcp", "8006")])

    def test_host_rules_are_accepts_for_what_the_plan_lists(self):
        rules = self.tfvars["host_rules"]
        self.assertTrue(all(r["action"] == "ACCEPT" for r in rules))
        self.assertTrue(all(r["type"] in ("in", "out") for r in rules))
        have = {(r["type"], r.get("source") or r.get("dest"), r.get("proto"), r.get("dport")) for r in rules}
        for want in [
            ("in", "+dc/management", "tcp", "8006"),
            ("in", "+dc/management", "tcp", "22"),
            ("in", "+dc/cluster-links", "udp", "5405:5412"),
            ("out", "+dc/cluster-links", "udp", "5405:5412"),
            ("in", "+dc/cluster-links", "tcp", "60000:60050"),
            ("in", "+dc/storage-peers", None, None),
            ("out", "+dc/storage-peers", None, None),
        ]:
            self.assertIn(want, have)
        # Every set a rule names exists, and every rule names a set: no host accept is open to the world.
        for rule in rules:
            peer = rule.get("source") or rule.get("dest")
            self.assertTrue(peer and peer.startswith("+dc/"), rule)
            self.assertIn(peer[len("+dc/"):], self.sets)

    def test_cluster_links_and_storage(self):
        entries = self.sets["cluster-links"]["cidrs"]
        self.assertEqual([e["cidr"] for e in entries if not e["nomatch"]], ["172.30.1.0/24", "172.30.2.0/24"])
        self.assertEqual({e["cidr"] for e in entries if e["nomatch"]}, {f"{a}/32" for a in fw.KUBERNETES_NODES})
        self.assertEqual([e["cidr"] for e in self.sets["storage-peers"]["cidrs"]], ["172.30.9.254/32"])
        self.assertEqual(self.sets["agent-public-v4"]["cidrs"], fixture_model()["entries"])

    def test_whatever_networks_the_hosts_report(self):
        """The corosync rings and the migration may use the LAN (as a /23 or a /24), networks of their own, or both.
        In every mix: Proxmox can write each set, a Kubernetes node reaches the API at most, and the hosts reach
        each other on every reported network."""
        reportable = ["192.168.0.0/23", "192.168.0.0/24", "192.168.99.0/24", "172.30.1.0/24", "172.30.2.0/24"]
        lists = [list(some) for size in (1, 2) for some in itertools.combinations(reportable, size)]
        allows, seen = fixture_allows(), 0
        for corosync, migration in itertools.product(lists, lists):
            inputs = {**FIXTURE_INPUTS, "corosync_link_networks": corosync, "migration_networks": migration}
            sets = fw.build_model(fw.S21B_STAGE, inputs, NODES, allows)["tfvars"]
            rules, sets, seen = sets["host_rules"], sets["ipsets"], seen + 1

            def admitted(address):
                address = ipaddress.ip_address(address)
                return {(r["source"], r.get("proto"), r.get("dport")) for r in rules if r["type"] == "in"
                        and in_public_set(sets[r["source"][len("+dc/"):]]["cidrs"], address)}

            with self.subTest(corosync=corosync, migration=migration):
                for name, value in sets.items():
                    # Proxmox refuses the second one ("already exists"), and the sets after it are not written.
                    cidrs = [entry["cidr"] for entry in value["cidrs"]]
                    self.assertEqual(sorted(cidrs), sorted(set(cidrs)), f"{name} holds a CIDR twice")
                for address, node in fw.KUBERNETES_NODES.items():
                    listed = address in inputs["vm_agent_node_addresses"]
                    self.assertEqual(admitted(address), {("+dc/vm-agent-nodes", "tcp", "8006")} if listed else set(),
                                     f"{node} ({address})")
                for net in map(ipaddress.ip_network, corosync + migration):
                    for host in (net[2], net[3], net[4]):
                        self.assertLessEqual({("+dc/cluster-links", "tcp", "22"),
                                              ("+dc/cluster-links", "udp", "5405:5412"),
                                              ("+dc/cluster-links", "tcp", "60000:60050")}, admitted(host), host)
                for net in map(ipaddress.ip_network, corosync + list(fw.MANAGEMENT_NETWORKS)):
                    self.assertIn(("+dc/management", "tcp", "22"), admitted(net[2]), net)
        self.assertEqual(seen, 225)

    def test_a_set_that_would_hold_a_cidr_twice_is_refused(self):
        # The checks of the inputs leave no way to it today. This is what holds when they miss one: a node's own address
        # as a ring, which is an exclusion of the same set.
        inputs = {**FIXTURE_INPUTS, "corosync_link_networks": ["192.168.0.41/32"]}
        with mock.patch.object(fw, "validate_inputs", return_value=([], [])), \
                self.assertRaisesRegex(fw.FirewallError, r"192\.168\.0\.41/32 twice"):
            fixture_model(inputs=inputs)

    def test_names_fit_proxmox(self):
        self.assertLessEqual(len(fw.GROUP), 18)
        for name in list(self.sets) + [fw.GROUP]:
            self.assertRegex(name, r"^[a-z][a-z0-9-]+$")


class ModuleFiles(unittest.TestCase):
    def setUp(self):
        self.variables = (MODULE / "variables.tf").read_text(encoding="utf-8")
        self.main = (MODULE / "main.tf").read_text(encoding="utf-8")

    def test_variables_are_what_the_compiler_writes(self):
        declared = set(re.findall(r'^variable "([a-z0-9_]+)"', self.variables, re.M))
        credential = {"pve_endpoint", "pve_api_token"}
        self.assertEqual(declared - credential - {"allow_datacenter_enable"}, set(fixture_model()["tfvars"]))
        self.assertLessEqual(credential, declared)

    def test_no_variable_has_a_default(self):
        self.assertNotRegex(self.variables, r"(?m)^\s*default\s*=")

    def test_nothing_in_hcl_turns_the_firewall_on(self):
        # The one literal `enabled = true` is the log rate limit. Every firewall switch is a variable.
        self.assertEqual(re.findall(r"(?m)^(.*\{)\n\s*enabled\s*=\s*true\s*$", self.main), ["  log_ratelimit {"])
        self.assertEqual(len(re.findall(r"(?m)^\s*enabled\s*=\s*true\b", self.main)), 1)
        self.assertIn("enabled        = var.datacenter.enable", self.main)
        self.assertIn("var.datacenter.enable == false || var.allow_datacenter_enable == true", self.main)
        self.assertIn("nftables                   = var.host_options.nftables", self.main)
        self.assertIn("nf_conntrack_allow_invalid = var.host_options.nf_conntrack_allow_invalid", self.main)
        example = (MODULE / "terraform.tfvars.example").read_text(encoding="utf-8")
        assigned = set(re.findall(r"^([a-z_]+)\s*=", example, re.M))
        self.assertEqual(assigned, {"pve_endpoint", "pve_api_token"})

    def test_the_certificate_of_the_api_is_always_verified(self):
        # The switch is a literal: no variable, no example and no compiled value can say anything else. What the
        # environment could say, tofu.sh takes away (TofuWithTheCa).
        found = {}
        for path in sorted(MODULE.glob("*.tf")) + [MODULE / "terraform.tfvars.example"]:
            code = "\n".join(line.split("#", 1)[0] for line in path.read_text(encoding="utf-8").splitlines())
            for line in code.splitlines():
                if "insecure" in line:
                    found.setdefault(path.name, []).append(line.split())
        self.assertEqual(found, {"providers.tf": [["insecure", "=", "false"]]})
        self.assertNotIn("insecure", json.dumps(fixture_model()["tfvars"]))

    def test_the_endpoint_can_only_be_a_proxmox_host_of_the_inventory(self):
        hosts = pins.load_yaml(pins.INVENTORY)["all"]["children"]["pve_nodes"]["hosts"]
        block = re.search(r'(?ms)^variable "pve_endpoint" \{\n(.*?)^\}', self.variables).group(1)
        listed = re.search(r"(?s)condition = contains\(\[(.*?)\], var\.pve_endpoint\)\n", block)
        self.assertIsNotNone(listed, "pve_endpoint has no list of the endpoints it accepts")
        # A host moves with its last number from one of the two networks to the other (docs/network-plan.md). Each is there with both
        # addresses, whichever the inventory has, and with no third.
        self.assertEqual(len(hosts), 3)
        for row in hosts.values():
            self.assertIn(row["ansible_host"].rpartition(".")[0], ("192.168.0", "192.168.2"))
        self.assertEqual(re.findall(r'"([^"]*)"', listed.group(1)),
                         [f"https://{network}.{hosts[name]['ansible_host'].rpartition('.')[2]}:8006/" for name in sorted(hosts)
                          for network in ("192.168.0", "192.168.2")])

    def test_resources(self):
        kinds = re.findall(r'^resource "([a-z_]+)" "([a-z_]+)"', self.main, re.M)
        self.assertEqual(sorted(kinds), [
            ("proxmox_virtual_environment_cluster_firewall", "datacenter"),
            ("proxmox_virtual_environment_cluster_firewall_security_group", "agent_egress"),
            ("proxmox_virtual_environment_firewall_ipset", "cluster"),
            ("proxmox_virtual_environment_firewall_rules", "hosts"),
            ("proxmox_virtual_environment_node_firewall", "host"),
        ])
        # No guest is touched: the rules resource is cluster level.
        self.assertNotRegex(self.main, r"(?m)^\s*(vm_id|container_id)\s*=")

    def test_own_state_and_no_ssh(self):
        self.assertIn('backend "local"', (MODULE / "backend.tf").read_text(encoding="utf-8"))
        provider = (MODULE / "providers.tf").read_text(encoding="utf-8")
        self.assertNotRegex(provider, r"(?m)^\s*ssh\s*\{")
        self.assertIn("bpg/proxmox", (MODULE / "versions.tf").read_text(encoding="utf-8"))


@unittest.skipUnless(sys.platform == "linux" and shutil.which("bash"), "tofu.sh runs on Linux only")
class TofuWithTheCa(unittest.TestCase):
    """tofu.sh, in a scratch tree, with a stand-in `tofu` first on PATH: it records what it was started with."""

    CERTIFICATE = "-----BEGIN CERTIFICATE-----\nQUJD\n-----END CERTIFICATE-----\n"  # the form, not a certificate
    # Of the environment it records the names of the provider's variables and the values of SSL_CERT_FILE and
    # SSL_CERT_DIR, nothing else.
    STAND_IN = """#!/bin/sh
{ printf 'arg %s\\n' "$@"
  env | sed -n -e 's/^\\(P[A-Z]*_VE_[A-Z0-9_]*\\)=.*/env \\1/p' -e 's/^SSL_CERT_DIR=/env &/p' \\
    -e 's/^SSL_CERT_FILE=/env &/p'
  ls "$SSL_CERT_DIR"
  cat "$SSL_CERT_FILE"; } >"$RECORD"
exit 7
"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "tree"
        self.module = self.root / MODULE.relative_to(ROOT)
        self.record = Path(tmp.name) / "record"
        for path in (MODULE / "tofu.sh", ROOT / "scripts/relay_agent_host_facts.py"):
            copy_of = self.root / path.relative_to(ROOT)
            copy_of.parent.mkdir(parents=True, exist_ok=True)
            copy_of.write_bytes(path.read_bytes())
        self.bin = Path(tmp.name) / "bin"
        self.bin.mkdir()
        (self.bin / "tofu").write_text(self.STAND_IN, encoding="utf-8")
        (self.bin / "tofu").chmod(0o755)

    def run_it(self, certificate, *args, **environment):
        facts = _load("host_facts_for_firewall_test", ROOT / "scripts/relay_agent_host_facts.py")
        path = self.root / facts.FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("version: 1\n" if certificate is None else facts.text({
            "captured_at": "", "proxmox_ca_certificate": certificate, "corosync_link_networks": [],
            "migration_networks": [], "image_release_tag": ""}), encoding="utf-8")
        env = {**os.environ, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", "RECORD": str(self.record),
               **environment}
        return subprocess.run(["bash", str(self.module / "tofu.sh"), *args], env=env, capture_output=True, text=True,
                              timeout=60)

    def test_it_trusts_the_reported_ca_and_drops_the_providers_own_variables(self):
        done = self.run_it(self.CERTIFICATE, "plan", "-var=a=b c", PROXMOX_VE_INSECURE="true", PM_VE_INSECURE="1",
                           PROXMOX_VE_ENDPOINT="https://192.0.2.9:8006/", SSL_CERT_DIR="/somewhere/else",
                           SSL_CERT_FILE="/somewhere/else.pem", NOT_OF_THIS_MODULE="a-marker")
        self.assertEqual(done.returncode, 7, done.stderr)  # tofu's own status: `plan -detailed-exitcode` uses it
        record = self.record.read_text(encoding="utf-8")
        # The assertions below print the record when they fail, so it holds no value of the environment but two.
        self.assertFalse("a-marker" in record, "the stand-in records more of the environment than the test needs")
        self.assertEqual(re.findall(r"(?m)^arg (.*)$", record), [f"-chdir={self.module}", "plan", "-var=a=b c"])
        self.assertNotRegex(record, r"(?m)^env (PROXMOX|PM)_VE_")
        # Both places, and nothing in them but the reported CA: with one of the two the machine's own CAs count too.
        self.assertTrue(record.endswith("\npve-root-ca.pem\n" + self.CERTIFICATE), record)
        named = dict(re.findall(r"(?m)^env (SSL_CERT_[A-Z]+)=(.*)$", record))
        self.assertEqual(sorted(named), ["SSL_CERT_DIR", "SSL_CERT_FILE"])
        trust = named["SSL_CERT_DIR"]
        self.assertEqual(named["SSL_CERT_FILE"], f"{trust}/pve-root-ca.pem")
        self.assertNotIn("/somewhere", record)
        self.assertFalse(Path(trust).exists(), "the directory of the run is gone after it")

    def test_without_a_reported_ca_nothing_is_run(self):
        done = self.run_it("", "plan")
        self.assertEqual(done.returncode, 2)
        self.assertIn("proxmox_ca_certificate is not reported yet", done.stderr)
        self.assertFalse(self.record.exists(), "tofu was started")

    def test_a_file_that_is_no_set_of_host_facts_stops_it(self):
        done = self.run_it(None, "plan")
        self.assertEqual(done.returncode, 2)
        self.assertIn("Nothing was run", done.stderr)
        self.assertFalse(self.record.exists(), "tofu was started")


class Runbook(unittest.TestCase):
    def setUp(self):
        self.text = RUNBOOK.read_text(encoding="utf-8")

    def test_every_command_that_calls_the_api_verifies_it(self):
        calls = re.findall(r"(?m)^.*\btofu(?:\.sh)? (?:-\S+ )*(?:plan|apply|destroy)\b.*$", self.text)
        commands = [line for line in calls if "-var-file=" in line or "tfplan" in line]
        self.assertGreaterEqual(len(commands), 4, calls)
        through = re.compile(r"\bbash (\./|kubernetes/infra/relay-agent-firewall/)tofu\.sh (plan|apply|destroy)\b")
        for line in commands:
            with self.subTest(line=line):
                self.assertRegex(line, through)
        preconditions = self.text[self.text.index("\n## Preconditions"):]
        preconditions = preconditions[:preconditions.index("\n## ", 5)]
        self.assertIn("`proxmox_ca_certificate`", preconditions)
        self.assertIn("## The certificate of the API", self.text)
        self.assertNotIn("insecure = true", self.text)

    def test_names_every_input(self):
        for key in fw.INPUT_KEYS:
            self.assertIn(f"`{key}`", self.text)

    def test_carries_the_safety_steps(self):
        for phrase in (
            "## Preconditions", "## Apply", "## Rollback", "disabled/running", "systemd-run", "list-timers",
            "pve-firewall stop", "pvecm status", "etcd", "allow_datacenter_enable=false", "pve-firewall compile",
            "relay_agent_firewall.py hash", "-var-file=generated/firewall.tfvars.json", "What is not proved",
            # The dead-man of step 1: a leftover unit cleared, a failed arm stops the run, the read-back shows
            # the timer active and the command it runs, and a firing leaves a record.
            "systemctl reset-failed relay-agent-fw-deadman.timer relay-agent-fw-deadman.service",
            "|| echo 'NOT ARMED: STOP'", "systemctl is-active relay-agent-fw-deadman.timer",
            "systemctl cat relay-agent-fw-deadman.service | grep ExecStart",
            "/var/lib/relay-agent-fw-deadman.fired",
            # The rollback reads the node firewalls and the kernel on each host, not only cluster.fw.
            "ls /etc/pve/nodes/*/host.fw", "-lockfile=readonly", "tofu providers",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, self.text)


    def test_the_dead_man_command_stops_the_firewall_even_if_the_marker_cannot_be_written(self):
        line = next(l for l in self.text.splitlines() if "exec /usr/sbin/pve-firewall stop" in l and "/bin/sh -c" in l)
        self.assertRegex(line, r"fired; exec /usr/sbin/pve-firewall stop'")
        self.assertNotIn("&&", line)

    def test_the_rollback_reads_back_every_host(self):
        rollback = self.text[self.text.index("\n## Rollback"):]
        rollback = rollback[:rollback.index("\n## ", 5)]
        for phrase in ("on each host", "ls /etc/pve/nodes/*/host.fw", "iptables-save | grep -c PVEFW",
                       "pve-firewall status"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, rollback)


if __name__ == "__main__":
    unittest.main()
