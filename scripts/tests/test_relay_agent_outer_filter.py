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
import hashlib
import importlib.util
import io
import ipaddress
import re
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "edge"))
import agent_pins  # noqa: E402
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
    "ai-node1": {"zone": "agentz1", "vnet": "agentv1", "cidr": "172.31.251.0/24", "gateway": "172.31.251.1"},
    "ai-node2": {"zone": "agentz2", "vnet": "agentv2", "cidr": "172.31.252.0/24", "gateway": "172.31.252.1"},
    "ai-node3": {"zone": "agentz3", "vnet": "agentv3", "cidr": "172.31.253.0/24", "gateway": "172.31.253.1"},
}
PINS = agent_pins.load_yaml(agent_pins.TABLE)
MODEL = rof.build_model(SUBNETS, PINS)
TEXT = rof.render_nft(MODEL)

# Plan A5 "Hard-deny set", typed from the plan a second time.
PLAN_HARD_DENY = [
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
    "192.0.0.0/24", "192.168.0.0/16", "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4",
]

# The table for the sample, typed by hand. Two spaces here stand for one tab in the file.
GOLDEN_BODY = """\
table inet relay_agent_outer
delete table inet relay_agent_outer

table inet relay_agent_outer {
  set hard_deny {
    type ipv4_addr
    flags interval
    elements = { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.0.0.0/24, 192.168.0.0/16, 198.18.0.0/15, 224.0.0.0/4, 240.0.0.0/4 }
  }

  chain drop_logged {
    limit rate 5/second burst 20 packets log prefix "relay-agent-outer drop: " level info
    counter drop
  }

  chain forward_from_agent {
    meta nfproto ipv6 counter goto drop_logged
    oifname != "vmbr0" counter goto drop_logged
    iifname "agentv1" ip saddr != 172.31.251.0/24 counter goto drop_logged
    iifname "agentv2" ip saddr != 172.31.252.0/24 counter goto drop_logged
    iifname "agentv3" ip saddr != 172.31.253.0/24 counter goto drop_logged
    ip daddr 192.168.0.51 tcp dport 443 ct state new limit rate 20/second burst 100 packets log prefix "relay-agent-outer new: " level info
    ip daddr 192.168.0.51 tcp dport 443 counter accept
    ip daddr @hard_deny counter goto drop_logged
    ct state new limit rate 20/second burst 100 packets log prefix "relay-agent-outer new: " level info
  }

  chain forward_to_agent {
    meta nfproto ipv6 counter goto drop_logged
    oifname "agentv1" ip daddr 172.31.251.0/24 ct state established,related counter accept
    oifname "agentv2" ip daddr 172.31.252.0/24 ct state established,related counter accept
    oifname "agentv3" ip daddr 172.31.253.0/24 ct state established,related counter accept
    counter goto drop_logged
  }

  chain input_from_agent {
    meta nfproto ipv6 counter goto drop_logged
    udp sport 68 udp dport 67 counter accept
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
    iifname "fwbr*" oifname != "fwbr*" counter goto drop_logged
    iifname { "agentv1", "agentv2", "agentv3" } jump forward_from_agent
    oifname { "agentv1", "agentv2", "agentv3" } jump forward_to_agent
  }

  chain input {
    type filter hook input priority 10; policy accept;
    iifname "fwbr*" counter goto drop_logged
    iifname { "agentv1", "agentv2", "agentv3" } jump input_from_agent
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
    """(index, line) of every rule line of the rendered file: inside a chain, not the hook line."""
    out, chain = [], False
    for index, line in enumerate(text.splitlines()):
        stripped = line.strip()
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
        self.assertEqual("192.168.0.51", PINS["edge_vip"])

    def test_it_is_plain_lf_text_that_replaces_the_table_in_one_transaction(self):
        self.assertNotIn("\r", TEXT)
        self.assertTrue(TEXT.endswith("}\n"))
        self.assertTrue(TEXT.startswith("#!/usr/sbin/nft -f\n"))
        statements = [line for line in TEXT.splitlines() if line and not line.startswith(("#", "\t", "}"))]
        self.assertEqual(["table inet relay_agent_outer", "delete table inet relay_agent_outer",
                          "table inet relay_agent_outer {"], statements)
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
        for prefix in (rof.NEW_PREFIX, rof.DROP_PREFIX):
            self.assertLess(len(prefix), 64)
            self.assertTrue(prefix.startswith("relay-agent-outer "))

    def test_an_incomplete_list_cannot_be_rendered(self):
        subnets = {node: dict(row) for node, row in SUBNETS.items()}
        subnets["ai-node2"]["cidr"] = None
        with self.assertRaises(rof.OuterFilterError) as caught:
            rof.build_model(subnets, PINS)
        self.assertIn("hosts.ai-node2", caught.exception.errors[0])

    def test_a_vnet_named_like_the_lan_bridge_or_holding_the_edge_pin_is_refused(self):
        subnets = {node: dict(row) for node, row in SUBNETS.items()}
        subnets["ai-node1"]["vnet"] = "vmbr0"
        with self.assertRaises(rof.OuterFilterError):
            rof.build_model(subnets, PINS)
        subnets = {node: dict(row) for node, row in SUBNETS.items()}
        subnets["ai-node1"].update(cidr="192.168.0.0/24", gateway="192.168.0.1")
        with self.assertRaises(rof.OuterFilterError) as caught:
            rof.build_model(subnets, PINS)
        self.assertIn("inside the agent VNet", " ".join(caught.exception.errors))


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
        self.assertEqual(30, len(rules))
        for index, rule in rules:
            found = rof.verify(without_line(TEXT, index), MODEL)
            self.assertTrue(any("missing rule" in line and rule in line for line in found), (rule, found))

    def test_every_accept_but_dhcp_names_a_destination(self):
        accepts = [(i, rule) for i, rule in rule_lines(TEXT) if rule.endswith(" accept")]
        self.assertEqual(11, len(accepts))
        without_destination = [rule for _, rule in accepts if "ip daddr " not in rule]
        self.assertEqual([rof.DHCP_RULE], without_destination)
        for index, rule in accepts:
            if rule == rof.DHCP_RULE:
                continue
            stripped = re.sub(r"ip daddr \S+ ", "", rule)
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
        base = "ip daddr 192.168.0.51 tcp dport 443 counter accept"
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
                         "jump forward_from_agent", 'iifname "vmbr0" jump forward_from_agent',
                         "meta nfproto ipv6 drop", 'iifname "tap*" counter goto drop_logged',
                         'iifname "fwbr*" counter goto drop_logged', 'iifname "vmbr0" counter goto drop_logged',
                         'oifname "fwbr*" counter goto drop_logged'):
                self.refused(TEXT.replace(guard, f"{guard}\t\t{rule}\n"), "not a jump guarded by the agent VNet names")

    def test_the_firewall_bridge_guard_is_the_first_rule_of_each_base_chain_and_exact(self):
        # A guest NIC with firewall=1 sits behind fwbr<vmid>i<n>, a host device: what the host's IP stack
        # receives on it, or routes from it, never passes a VNet guard. One fixed rule per base chain.
        self.assertEqual({"forward": 'iifname "fwbr*" oifname != "fwbr*" counter goto drop_logged',
                          "input": 'iifname "fwbr*" counter goto drop_logged'}, rof.FWBR_RULES)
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
            for other in ('iifname "fwbr*" counter accept', 'iifname "fwbr*" counter drop',
                          'iifname "fwbr*" limit rate 5/second burst 20 packets counter goto drop_logged',
                          'iifname "fwbr100i0" counter goto drop_logged', 'iifname "fw*" counter goto drop_logged',
                          'iifname "*" counter goto drop_logged', "counter goto drop_logged"):
                if other == rof.FWBR_RULES[name]:
                    continue
                self.refused(TEXT.replace(guard, f"\t\t{other}\n"), "the first rule must be the firewall-bridge guard")
        # The forward guard must leave bridged frames alone: without the oifname test it is the input rule.
        self.assertNotEqual(rof.FWBR_RULES["forward"], rof.FWBR_RULES["input"])
        self.assertIn('oifname != "fwbr*"', rof.FWBR_RULES["forward"])

    def test_no_vnet_can_be_named_like_a_firewall_bridge(self):
        # The guard matches by name prefix; S20b's validator keeps the prefix for Proxmox.
        self.assertIn("fwbr", relay_agent_sdn.RESERVED_PREFIXES)

    def test_a_guard_that_names_another_interface_or_misses_a_vnet_fails(self):
        guard = '{ "agentv1", "agentv2", "agentv3" }'
        self.refused(TEXT.replace(guard, '{ "agentv1", "agentv2", "agentv3", "vmbr0" }'), "guards [")
        self.refused(TEXT.replace(guard, '{ "agentv1", "agentv3" }'), "guards [")

    def test_no_other_hook_and_no_other_statement(self):
        extra = "\n\tchain output {\n\t\ttype filter hook output priority 10; policy accept;\n\t}\n}\n"
        self.refused(TEXT[: TEXT.rindex("}")] + extra.lstrip("\n"), "unexpected chain output")
        hooked = TEXT.replace(f"\tchain {rof.TO_CHAIN} {{\n",
                              f"\tchain {rof.TO_CHAIN} {{\n\t\ttype nat hook postrouting priority 100;\n")
        self.refused(hooked, "has a hook")
        self.refused("flush ruleset\n" + TEXT, "outside the table block")
        self.refused(TEXT + "table ip nat {\n}\n", "outside the table block")

    def test_a_rate_limit_never_shares_a_rule_with_a_verdict(self):
        limited = TEXT.replace("\t\tcounter drop\n", "\t\tlimit rate 5/second burst 20 packets counter drop\n")
        self.refused(limited, "lets the excess through")
        self.refused(TEXT.replace('level info\n\t\tcounter drop', 'level info drop\n\t\tcounter drop'),
                     "lets the excess through")

    def test_a_drop_that_is_not_logged_fails(self):
        self.refused(TEXT.replace("meta nfproto ipv6 counter goto drop_logged", "meta nfproto ipv6 counter drop", 1),
                     "is not logged")

    def test_the_hard_deny_set_is_compared_with_the_plan(self):
        self.refused(TEXT.replace("100.64.0.0/10, ", ""), "set hard_deny differs")
        self.refused(TEXT.replace("192.168.0.0/16", "192.168.0.0/23"), "set hard_deny differs")

    def test_the_order_of_the_rules_is_part_of_the_table(self):
        accept = "\t\tip daddr 192.168.0.51 tcp dport 443 counter accept\n"
        deny = "\t\tip daddr @hard_deny counter goto drop_logged\n"
        self.assertIn(accept, TEXT)
        self.refused(TEXT.replace(accept, "").replace(deny, deny + accept), "out of order")

    def test_a_carriage_return_fails(self):
        self.refused(TEXT.replace("\n", "\r\n"), "carriage return")


class Packet:
    def __init__(self, iif, oif=None, saddr="172.31.253.100", daddr="1.1.1.1", proto="tcp", sport=40000,
                 dport=443, ct="new", family=4):
        self.iif, self.oif, self.family = iif, oif, family
        self.saddr = ipaddress.ip_address(saddr) if family == 4 else saddr
        self.daddr = ipaddress.ip_address(daddr) if family == 4 else daddr
        self.proto, self.sport, self.dport, self.ct = proto, sport, dport, ct


class Reader:
    """Decides one packet with the rendered text. It knows the renderer's grammar and fails on any other word,
    so a new kind of rule cannot be rendered without this reader, and a test, learning it."""

    MATCHERS = [
        (r"meta nfproto ipv6", lambda p, m, r: p.family == 6),
        # A trailing `*` is nft's interface-name prefix match. A packet with no outgoing interface (the input
        # hook) has the name None, which is equal to nothing.
        (r'(iifname|oifname) != "(\w+)\*"', lambda p, m, r: not (getattr(p, m[1][:3]) or "").startswith(m[2])),
        (r'(iifname|oifname) "(\w+)\*"', lambda p, m, r: (getattr(p, m[1][:3]) or "").startswith(m[2])),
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
        (r"limit rate \S+ burst \d+ packets", lambda p, m, r: True),
        (r"counter", lambda p, m, r: True),
    ]

    def __init__(self, text):
        parsed = rof.parse_nft(text)
        assert not parsed.errors, parsed.errors
        self.chains = parsed.chains
        elements = parsed.sets["hard_deny"][2][len("elements = "):].strip("{} ")
        self.hard_deny = [ipaddress.ip_network(item.strip()) for item in elements.split(",")]
        self.logs = []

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
        self.logs = []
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
        probe = Packet("agentv3", "vmbr0")
        for name, chain in self.reader.chains.items():
            for rule in chain["rules"]:
                self.reader.rule(rule, probe)

    def test_the_edge_pin_is_admitted_and_logged_as_a_new_connection(self):
        self.assertEqual(("accept", [rof.NEW_PREFIX]),
                         self.decide("forward", iif="agentv3", oif="vmbr0", daddr="192.168.0.51", dport=443))
        self.assertEqual(("accept", []), self.decide("forward", iif="agentv3", oif="vmbr0", daddr="192.168.0.51",
                                                     dport=443, ct="established"))

    def test_the_edge_address_on_any_other_port_or_protocol_is_dropped(self):
        for proto, dport in (("tcp", 80), ("tcp", 8443), ("tcp", 22), ("udp", 443), ("udp", 53)):
            self.assertEqual(("drop", [rof.DROP_PREFIX]),
                             self.decide("forward", iif="agentv3", oif="vmbr0", daddr="192.168.0.51",
                                         proto=proto, dport=dport))

    def test_the_internet_passes_and_each_new_connection_is_logged_once(self):
        self.assertEqual(("accept", [rof.NEW_PREFIX]), self.decide("forward", iif="agentv3", oif="vmbr0"))
        self.assertEqual(("accept", []), self.decide("forward", iif="agentv3", oif="vmbr0", ct="established"))

    def test_every_hard_denied_network_is_dropped(self):
        samples = ["0.0.0.1", "10.55.0.254", "10.96.0.1", "10.244.1.1", "100.64.0.1", "127.0.0.1",
                   "169.254.169.254", "172.16.0.1", "172.31.252.1", "192.0.0.1", "192.168.0.1", "192.168.0.2",
                   "192.168.0.4", "192.168.0.40", "192.168.0.41", "192.168.1.225", "192.168.2.1", "192.168.50.1",
                   "192.168.99.1", "198.18.0.1", "224.0.0.251", "255.255.255.255"]
        for net in PLAN_HARD_DENY:
            self.assertTrue(any(ipaddress.ip_address(s) in ipaddress.ip_network(net) for s in samples), net)
        for daddr in samples:
            for dport in (22, 443, 2049, 6443, 8006, 30820):
                self.assertEqual(("drop", [rof.DROP_PREFIX]),
                                 self.decide("forward", iif="agentv3", oif="vmbr0", daddr=daddr, dport=dport), daddr)

    def test_nothing_leaves_an_agent_vnet_except_through_the_lan_bridge(self):
        for oif in ("enp99s0", "thunderbolt0", "tbtbr0", "agentv3", "agentv1", "lo"):
            for daddr in ("1.1.1.1", "10.55.1.254", "192.168.0.51"):
                self.assertEqual("drop", self.decide("forward", iif="agentv3", oif=oif, daddr=daddr)[0], (oif, daddr))

    def test_a_source_outside_the_vnets_own_subnet_is_dropped(self):
        for saddr in ("192.168.0.4", "172.31.251.100", "172.31.254.1", "1.1.1.1", "0.0.0.0"):
            self.assertEqual("drop", self.decide("forward", iif="agentv3", oif="vmbr0", saddr=saddr)[0], saddr)
        self.assertEqual("accept", self.decide("forward", iif="agentv1", oif="vmbr0", saddr="172.31.251.100")[0])

    def test_ipv6_is_dropped_in_every_direction(self):
        v6 = {"family": 6, "saddr": "fe80::1", "daddr": "2606:4700::1111"}
        self.assertEqual("drop", self.decide("forward", iif="agentv3", oif="vmbr0", **v6)[0])
        self.assertEqual("drop", self.decide("forward", iif="vmbr0", oif="agentv3", ct="established", **v6)[0])
        self.assertEqual("drop", self.decide("input", iif="agentv3", proto="udp", sport=68, dport=67, **v6)[0])
        self.assertEqual("drop", self.decide("input", iif="agentv3", proto="udp", dport=53, **v6)[0])

    def test_into_an_agent_vnet_only_replies_pass(self):
        back = {"iif": "vmbr0", "oif": "agentv3", "saddr": "1.1.1.1", "daddr": "172.31.253.100", "sport": 443}
        self.assertEqual(("accept", []), self.decide("forward", ct="established", **back))
        self.assertEqual(("accept", []), self.decide("forward", ct="related", **back))
        for state in ("new", "invalid", "untracked"):
            self.assertEqual(("drop", [rof.DROP_PREFIX]), self.decide("forward", ct=state, **back), state)
        self.assertEqual("drop", self.decide("forward", ct="established", **dict(back, daddr="172.31.251.100"))[0])
        self.assertEqual("drop", self.decide("forward", ct="established", **dict(back, daddr="192.168.0.9"))[0])

    def test_the_hosts_own_traffic_is_never_judged(self):
        # The control planes bridged on vmbr0, talos-cp3's storage path through ai-node3 (storage_router),
        # corosync, NFS, the API and SSH: no rule but the three guards sees them, and nothing is logged.
        for packet in (
            {"iif": "vmbr0", "oif": "vmbr0", "saddr": "192.168.0.41", "daddr": "192.168.0.42", "dport": 2380},
            {"iif": "vmbr0", "oif": "enp99s0", "saddr": "192.168.0.43", "daddr": "10.55.1.254", "dport": 2049},
            {"iif": "enp99s0", "oif": "vmbr0", "saddr": "10.55.1.254", "daddr": "192.168.0.43", "ct": "established"},
            {"iif": "vmbr0", "oif": "vmbr0", "family": 6, "saddr": "fe80::1", "daddr": "ff02::1"},
            {"iif": "fwbr100i0", "oif": "fwbr100i0", "saddr": "172.31.253.100", "daddr": "192.168.0.4"},
        ):
            self.assertEqual(("accept", []), self.decide("forward", **packet), packet)
        for packet in (
            {"iif": "vmbr0", "saddr": "192.168.0.3", "daddr": "192.168.0.4", "proto": "udp", "dport": 5405},
            {"iif": "vmbr0", "saddr": "192.168.0.100", "daddr": "192.168.0.4", "dport": 8006},
            {"iif": "vmbr0", "saddr": "192.168.0.100", "daddr": "192.168.0.4", "dport": 22},
            {"iif": "enp99s0", "saddr": "10.55.1.254", "daddr": "10.55.1.9", "sport": 2049, "ct": "established"},
            {"iif": "lo", "saddr": "127.0.0.1", "daddr": "127.0.0.1", "dport": 85},
            {"iif": "vmbr0", "family": 6, "saddr": "fe80::1", "daddr": "fe80::2"},
        ):
            self.assertEqual(("accept", []), self.decide("input", **packet), packet)

    def test_what_the_host_receives_on_a_firewall_bridge_is_dropped_and_logged(self):
        # A guest with firewall=1 on its NIC, frames addressed to its own fwbr's MAC: the host's IP stack sees
        # IN=fwbr900i0. Nothing of it is for the host, whatever the address or the port.
        for daddr in ("192.168.0.4", "172.31.253.1", "10.55.1.9", "127.0.0.1", "255.255.255.255"):
            for proto, dport in (("tcp", 8006), ("tcp", 22), ("udp", 5405), ("udp", 53), ("tcp", 53), ("udp", 111)):
                self.assertEqual(("drop", [rof.DROP_PREFIX]),
                                 self.decide("input", iif="fwbr900i0", daddr=daddr, proto=proto, dport=dport),
                                 (daddr, proto, dport))
        # Not even DHCP or an established flow: the host answers DHCP on the VNet bridge, where the same
        # broadcast also arrives.
        self.assertEqual("drop", self.decide("input", iif="fwbr900i0", saddr="0.0.0.0", daddr="255.255.255.255",
                                             proto="udp", sport=68, dport=67)[0])
        self.assertEqual("drop", self.decide("input", iif="fwbr900i0", daddr="192.168.0.4", dport=8006,
                                             ct="established")[0])
        self.assertEqual("drop", self.decide("input", iif="fwbr900i0", family=6, saddr="fe80::1", daddr="fe80::2")[0])
        # Whoever the bridge belongs to: the name does not say, and no firewall bridge carries a host address.
        self.assertEqual("drop", self.decide("input", iif="fwbr4003i0", saddr="192.168.0.43", daddr="192.168.0.4",
                                             dport=8006)[0])

    def test_nothing_is_routed_from_a_firewall_bridge(self):
        # To the LAN, a storage link, an agent VNet or loopback; the edge pin and the internet included, since
        # the source was never checked against a VNet's /24 on this path.
        for oif in ("vmbr0", "enp99s0", "thunderbolt0", "agentv3", "agentv1", "lo"):
            for daddr in ("192.168.0.1", "192.168.0.51", "10.55.1.254", "1.1.1.1", "172.31.253.100"):
                for state in ("new", "established"):
                    self.assertEqual(("drop", [rof.DROP_PREFIX]),
                                     self.decide("forward", iif="fwbr900i0", oif=oif, daddr=daddr, ct=state),
                                     (oif, daddr, state))
        self.assertEqual("drop", self.decide("forward", iif="fwbr900i0", oif="vmbr0", family=6, saddr="fe80::1",
                                             daddr="2606:4700::1111")[0])

    def test_a_frame_bridged_across_a_firewall_bridge_is_not_judged(self):
        # With bridge-nf-call-iptables on, a bridged frame passes the forward hook with the bridge as both
        # interfaces. An agent's, a control plane's, any guest's: this table leaves it to the VNet rules.
        for packet in (
            {"iif": "fwbr900i0", "oif": "fwbr900i0", "saddr": "172.31.253.100", "daddr": "1.1.1.1"},
            {"iif": "fwbr4003i0", "oif": "fwbr4003i0", "saddr": "192.168.0.43", "daddr": "192.168.0.41", "dport": 2380},
            {"iif": "fwbr4003i0", "oif": "fwbr4003i0", "saddr": "192.168.0.43", "daddr": "10.55.1.254", "dport": 2049},
            {"iif": "fwbr4003i0", "oif": "fwbr4003i0", "family": 6, "saddr": "fe80::1", "daddr": "ff02::1"},
        ):
            self.assertEqual(("accept", []), self.decide("forward", **packet), packet)
        # And what a guest routes through its gateway still arrives on the VNet and takes the VNet rules.
        self.assertEqual(("accept", [rof.NEW_PREFIX]), self.decide("forward", iif="agentv3", oif="vmbr0"))
        self.assertEqual("drop", self.decide("forward", iif="agentv3", oif="vmbr0", daddr="192.168.0.4", dport=8006)[0])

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


class Committed(unittest.TestCase):
    def test_the_committed_state_is_consistent(self):
        code, lines = rof.check()
        self.assertEqual(0, code, lines)

    def test_nothing_is_rendered_while_the_vnet_list_holds_a_null(self):
        spec = agent_pins.load_yaml(relay_agent_sdn.VNETS)
        unset = any(value is None for row in spec["hosts"].values() for value in row.values())
        self.assertEqual(unset or not agent_pins.S21A_LINK_NETWORKS, not rof.GENERATED.exists())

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
            self.assertEqual(3, len(lines), lines)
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
        self.assertEqual((rof.FAMILY, rof.TABLE), (tool.FAMILY, tool.TABLE))
        paths = tool.Paths()
        self.assertEqual(rof.NFT_FILE.name, paths.nft_file.name)
        self.assertEqual(rof.HASH_FILE.name, paths.hash_file.name)
        self.assertEqual(rof.SYSCTL_FILE.name, paths.sysctl_file.name)


LISTING = "table inet relay_agent_outer {\n\tchain forward {\n\t}\n}\n"
MUTATING = ("delete", "add", "flush", "-f", "systemd-run", "stop", "disable", "enable", "start", "restart",
            "reload", "-w", "mask")


class Host:
    """A fake Proxmox host: a scratch directory for the files, and answers for the commands the tool runs."""

    def __init__(self, root, live=LISTING, scratch=LISTING, active="active", enabled="enabled",
                 flusher="disabled", timer=False, run_makes_timer=True, bridges=("agentv3",), ipv6="1"):
        self.paths = tool.Paths(root=Path(root), test=True)
        self.live, self.scratch = live, scratch
        self.active, self.enabled, self.flusher = active, enabled, flusher
        self.timer, self.run_makes_timer = timer, run_makes_timer
        self.calls = []
        self.paths.nft_file.parent.mkdir(parents=True)
        self.paths.nft_file.write_bytes(TEXT.encode("utf-8"))
        self.digest = hashlib.sha256(TEXT.encode("utf-8")).hexdigest()
        self.paths.hash_file.write_text(f"{self.digest}  relay-agent-outer.nft\n", encoding="utf-8")
        self.paths.sysctl_file.parent.mkdir(parents=True)
        self.paths.sysctl_file.write_text(rof.render_sysctl(MODEL), encoding="utf-8")
        for bridge in bridges:
            (self.paths.proc_ipv6 / bridge).mkdir(parents=True)
            (self.paths.proc_ipv6 / bridge / "disable_ipv6").write_text(ipv6 + "\n", encoding="utf-8")
            (self.paths.sys_net / bridge / "brif").mkdir(parents=True)

    def plug(self, bridge, port):
        (self.paths.sys_net / bridge / "brif" / port).write_text("", encoding="utf-8")

    def __call__(self, argv):
        self.calls.append(list(argv))
        timer = f"{tool.DEADMAN}.timer"
        if argv == ["nft", "-s", "list", "table", "inet", "relay_agent_outer"]:
            if self.live is None:
                return tool.Result(1, "", "Error: No such file or directory\nlist table inet relay_agent_outer\n")
            if self.live == "EPERM":
                return tool.Result(1, "", "Error: Could not process rule: Operation not permitted\n")
            return tool.Result(0, self.live)
        if argv[:4] == ["unshare", "--net", "sh", "-c"]:
            assert argv[4] == tool.SCRATCH and argv[5] == "sh", argv
            if self.scratch is None:
                return tool.Result(1, "", f"{argv[6]}:12:3-9: Error: syntax error, unexpected string\n")
            return tool.Result(0, self.scratch)
        if argv == ["nft", "delete", "table", "inet", "relay_agent_outer"]:
            if self.live is None:
                return tool.Result(1, "", "Error: No such file or directory\n")
            self.live = None
            return tool.Result(0, "")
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
        self.assertIn("FAIL: table inet relay_agent_outer is not loaded", out)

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
        for argv in (["check", "--vnet", "vmbr0; reboot"], ["check", "--sha256", "abc"], ["nonsense"], []):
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
        self.assertEqual([["nft", "delete", "table", "inet", "relay_agent_outer"],
                          ["systemctl", "disable", tool.UNIT], ["systemctl", "stop", tool.UNIT]], host.calls)
        self.assertIsNone(host.live)
        self.assertTrue((host.paths.state_dir / "fired").read_text(encoding="utf-8").endswith("Z\n"))
        code, out = host.run("deadman", "status")
        self.assertEqual(3, code)
        self.assertIn("it FIRED at", out)
        code, out = host.run("check")
        self.assertEqual(1, code)
        self.assertIn("note: the dead-man timer FIRED at", out)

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
        self.assertEqual(0, host.run("deadman", "cancel")[0])
        host.run("deadman", "fire")
        code, out = host.run("deadman", "cancel")
        self.assertEqual(1, code)
        self.assertIn("it FIRED at", out)

    def test_arming_again_clears_an_old_firing(self):
        host = self.host()
        host.run("deadman", "fire")
        self.assertEqual(0, host.run("deadman", "arm")[0])
        self.assertFalse((host.paths.state_dir / "fired").exists())

    def test_an_armed_timer_is_a_note_of_the_check(self):
        code, out = self.host(timer=True).run("check")
        self.assertEqual(0, code, out)
        self.assertIn("note: the dead-man timer is ARMED", out)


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
        sources = sorted(t["ansible.builtin.copy"]["src"] for t in self.install if "ansible.builtin.copy" in t)
        self.assertEqual(["generated/90-relay-agent-vnet-ipv6.conf", "generated/relay-agent-outer.nft",
                          "generated/relay-agent-outer.sha256", "relay-agent-outer-filter.py",
                          "relay-agent-outer-filter.service"], sources)

    def test_a_host_with_an_enabled_nftables_service_is_refused(self):
        refuse = self.task(self.install, "Refuse a host whose nftables.service would flush the table")
        self.assertEqual(["not (relay_agent_outer_filter_flusher.stdout | trim).startswith('enabled')"],
                         refuse["ansible.builtin.assert"]["that"])
        self.assertLess(self.index(self.install, refuse["name"]), self.index(self.install, "Install the rendered table"))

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
        self.assertLess(self.index(self.install, disable["name"]),
                        self.index(self.install, "Load the table (the dead-man timer is armed)"))
        enablers = [t for t in self.install if t.get("ansible.builtin.systemd", {}).get("enabled") is True]
        self.assertEqual(1, len(enablers))
        self.assertEqual(["relay_agent_outer_filter_state == 'present'",
                          "not (relay_agent_outer_filter_needs_load | bool)", "not ansible_check_mode"],
                         enablers[0]["when"])
        self.assertNotIn("state", enablers[0]["ansible.builtin.systemd"])
        cancelled = self.task(self.install, "Refuse to enable the unit at boot while the dead-man timer is armed")
        self.assertEqual(["relay_agent_outer_filter_deadman.rc | default(-1) == 3"],
                         cancelled["ansible.builtin.assert"]["that"])
        self.assertLess(self.index(self.install, cancelled["name"]), self.index(self.install, enablers[0]["name"]))

    def test_staging_never_replaces_the_file_under_a_loaded_table(self):
        refuse = self.task(self.install, "Refuse to stage a different file under a loaded table")
        self.assertEqual("relay_agent_outer_filter_state == 'staged'", refuse["when"])
        self.assertLess(self.index(self.install, refuse["name"]), self.index(self.install, "Install the rendered table"))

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
        delete = self.task(self.absent, "Delete the table")
        self.assertEqual(["nft", "delete", "table", "inet", "relay_agent_outer"], delete["ansible.builtin.command"]["argv"])
        self.assertLess(refuse, self.index(self.absent, "Delete the table"))
        self.assertEqual("Read back that the table is gone", self.absent[-1]["name"])

    def test_the_rollback_removes_every_path_the_role_writes(self):
        written = set()
        for task in self.install:
            for module in ("ansible.builtin.copy", "ansible.builtin.file"):
                dest = task.get(module, {}).get("dest") or task.get(module, {}).get("path")
                if dest:
                    written.add(dest)
        self.assertEqual(6, len(written), written)
        removed = self.task(self.absent, "Remove the unit, the files, the tool and the timer's state")["loop"]
        for path in written:
            self.assertIn(path, removed)
        self.assertIn("/" + tool.Paths().state_dir.relative_to(tool.Paths().root).as_posix(), removed)

    def test_the_paths_of_the_role_are_the_paths_of_the_tool(self):
        paths = tool.Paths()
        for path in (paths.nft_file, paths.hash_file, paths.sysctl_file):
            self.assertIn("dest: " + path.as_posix(), self.tasks_text)
        self.assertIn(f"ExecStart=/usr/sbin/nft -f {paths.nft_file.as_posix()}", self.unit)
        self.assertIn(f"/etc/systemd/system/{tool.UNIT}", self.tasks_text)
        self.assertIn(f"[/usr/sbin/nft, list, table, {tool.FAMILY}, {tool.TABLE}]", self.tasks_text)

    def test_the_unit_loads_before_the_network_and_the_guests_and_never_removes_the_table(self):
        lines = [line for line in self.unit.splitlines() if line and not line.startswith("#")]
        self.assertIn("Before=network-pre.target pve-guests.service shutdown.target", lines)
        self.assertIn("DefaultDependencies=no", lines)
        self.assertIn("Type=oneshot", lines)
        self.assertIn("RemainAfterExit=yes", lines)
        self.assertIn("WantedBy=sysinit.target", lines)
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

    def test_site_yml_and_the_justfile_carry_the_role(self):
        plays = yaml.safe_load((ROOT / "ansible/site.yml").read_text(encoding="utf-8"))
        names = [role["role"] for role in plays[0]["roles"]]
        self.assertEqual([{"role": "relay_agent_outer_filter", "tags": ["relay_agent_outer_filter"]}],
                         [role for role in plays[0]["roles"] if role["role"] == "relay_agent_outer_filter"])
        self.assertEqual("pve_nodes", plays[0]["hosts"])
        if "relay_agent_vnet_dns" in names:  # the vnet list's default comes from that role's host_vars
            self.assertLess(names.index("relay_agent_vnet_dns"), names.index("relay_agent_outer_filter"))
        justfile = (ROOT / "justfile").read_text(encoding="utf-8")
        self.assertIn("relay-agent-outer-filter *args:\n"
                      "    cd {{ansible_dir}} && ansible-playbook site.yml --tags relay_agent_outer_filter {{args}}\n",
                      justfile)

    def test_the_runbook_has_the_sections_an_apply_needs(self):
        text = RUNBOOK.read_text(encoding="utf-8")
        for word in ("## Preconditions", "## Apply", "## Read-back", "## Rollback", "## Not proved",
                     "## If the timer fired", "## The lease check", "relay_agent_outer_filter_state",
                     "deadman arm", "deadman cancel", "results/s20e-outer.md", "OA1", "pvecm status",
                     "etcd status", "qnap-nfs", "--check --diff", "nft list table inet relay_agent_outer",
                     "disable_ipv6", "nftables.service", "relay_agent_outer_filter.py render",
                     # The firewall-bridge path: the precondition reads, the proof with a flagged NIC, and
                     # what a count on the guard means for a host's own guests.
                     'iifname "fwbr*"', "net.ipv4.conf.all.arp_ignore", "net.ipv4.conf.all.rp_filter",
                     "firewall=1", "IN=fwbr", "host-local journal"):
            self.assertIn(word, text, word)


if __name__ == "__main__":
    unittest.main()
