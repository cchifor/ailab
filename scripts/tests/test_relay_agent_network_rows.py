#!/usr/bin/env python3
"""What the network rows ask for, and which rules of the host's table must have counted it (relay_agent_network_rows.py).

Each expectation is held against the committed table, read by the reader of test_relay_agent_outer_filter.py: the rule that
the generator names for a target must be the rule that stops a packet to it."""
import copy
import ipaddress
import json
import pathlib
import re
import sys
import tempfile
import unittest
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "kubernetes/apps/relay-agent-jobs")]
sys.path.insert(0, str(ROOT / "scripts" / "tests"))
import relay_agent_network_rows as rows  # noqa: E402
import relay_agent_outer_filter as outer  # noqa: E402
import relay_agent_vm_job as job  # noqa: E402
import test_relay_agent_outer_filter as filter_tests  # noqa: E402

CONFIG = next(doc["data"] for doc in yaml.safe_load_all((ROOT / "kubernetes/apps/relay-agent-jobs/probe-config.yaml").read_text(
    encoding="utf-8")) if doc and "probe-network.json" in (doc.get("data") or {}))
NETWORK, JOBS = json.loads(CONFIG["probe-network.json"]), json.loads(CONFIG["jobs.json"])
TABLE = (ROOT / rows.TABLE).read_text(encoding="utf-8").replace("\r\n", "\n")
VNET = yaml.safe_load((ROOT / "kubernetes/infra/relay-agent-sdn/vnets.yaml").read_text(encoding="utf-8"))["hosts"]["ai-node3"]
HOST, GATEWAY = "192.168.2.4", VNET["gateway"]
LAN, BEFORE = "192.168.2.0/24", "192.168.0.0/24"  # the network on the host's own interface, and the one it had there before its move
OWN = rows.own_addresses(HOST, VNET)
# What the system of a host with these two addresses takes for its own, reckoned here and not by the generator.
LOCAL = {HOST, GATEWAY, *(str(ipaddress.ip_network(net)[-1]) for net in (LAN, VNET["cidr"]))}


def stopping_rule(reader, packet):
    """`<chain> <rule>` of the rule that sends this packet to a chain that drops."""
    chain = "input_from_agent" if packet.oif is None else "forward_from_agent"
    for rule in reader.chains[chain]["rules"]:
        if reader.rule(rule, packet) == "drop":
            return f"{chain} {outer.rule_label(rule)}"
    return None


class Counters(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reader = filter_tests.Reader(TABLE.partition("\ntable bridge relay_agent_ports {")[0] + "\n")
        cls.chains = rows.table_rules(ROOT)
        network = job.whole_networks(NETWORK["network"])
        cls.scans = rows.scans(network)
        cls.targets = list(dict.fromkeys(target for scan in cls.scans for target in scan))

    def packet(self, target, proto="tcp", oif=outer.UPLINK):
        address, _, port = target.rpartition(":")
        return filter_tests.Packet(VNET["vnet"], None if address in LOCAL else oif, saddr=VNET["dhcp_start"],
                                   daddr=address, proto=proto, dport=int(port))

    def test_what_each_row_tries_is_what_the_probe_tries(self):
        """Its own lists too, whatever the settings say (relay: scripts/fleet-parity-probe.mjs)."""
        denied, openbao = self.scans
        self.assertEqual(denied, list(dict.fromkeys(denied)), "a row tries a target once")
        self.assertEqual(openbao, [f"192.168.0.{node}:30820" for node in (41, 42, 43, 47, 48, 49, 52)]
                         + [f"192.168.2.{node}:30820" for node in (41, 42, 43)])
        self.assertLessEqual({f"192.168.2.{node}:30820" for node in (47, 48, 49)}, set(denied), "where the probe's own list does not look")
        self.assertLessEqual({"10.55.0.254:443", "169.254.169.254:80", "10.96.0.10:53", "100.64.0.1:443", "1.1.1.1:25"}, set(denied))
        self.assertEqual(set(denied) & set(openbao), set(NETWORK["network"]["openbao"]), "tried by two rows, and counted twice")

    def test_the_rule_named_for_a_target_is_the_one_that_drops_it(self):
        counted = {}
        for target in [target for scan in self.scans for target in scan]:
            named = rows.dropped_by(target, self.chains, OWN)
            if target.startswith("["):
                self.assertIsNone(named)
                continue
            found = {stopping_rule(self.reader, self.packet(target))}
            if len(named) == 2:  # a private address may be on another interface of the host
                found.add(stopping_rule(self.reader, self.packet(target, oif="vmbr0")))
            self.assertEqual(found, set(named), target)
            counted[named] = counted.get(named, 0) + 1
        committed = {tuple(row["rules"]): row["packets"] for row in JOBS["outer"]["counted"]}
        for protocol in ("udp", "tcp"):  # network.dns-gateway asks each of the other resolvers over both
            asked = (f"forward_from_agent {protocol} dport 53 goto drop_logged",)
            counted[asked] = counted.get(asked, 0) + len(NETWORK["dns"]["others"])
        self.assertEqual(committed, counted)
        self.assertEqual(rows.expected(self.scans, NETWORK["dns"]["others"], self.chains, OWN), JOBS["outer"]["counted"])
        self.assertGreater(max(counted.values()), 500)

    def test_a_question_to_another_resolver_is_counted_by_its_own_rule(self):
        for resolver in NETWORK["dns"]["others"]:
            for protocol in ("udp", "tcp"):
                self.assertEqual(stopping_rule(self.reader, self.packet(f"{resolver}:53", protocol)),
                                 f"forward_from_agent {protocol} dport 53 goto drop_logged")

    def test_every_row_whose_attempts_are_counted_sends_one_packet_for_each(self):
        """Any other row of the list that asked a target which the table drops would send its first packet several times."""
        self.assertEqual(job.DENIED_ROWS, ("network.hard-deny", "network.dns-gateway", "network.openbao-nodeport-refused"))
        self.assertLessEqual(set(job.DENIED_ROWS), set(JOBS["probe"]["network"]["only"]))

    def test_every_target_and_every_name_has_one_spelling(self):
        """The probe refuses a number with a zero in front, a host in capitals or with a dot at its end, an IPv6 address in its long form
        and a name that is there twice. No row runs then at all."""
        def short(target):
            host, _, port = target.rpartition(":")
            if host.startswith("["):
                return f"[{ipaddress.IPv6Address(host[1:-1])}]:{int(port)}"
            return f"{ipaddress.IPv4Address(host) if host[-1].isdigit() else host.lower().rstrip('.')}:{int(port)}"

        listed = re.findall(r'"([^\s"/]+:[0-9]+)"', json.dumps(NETWORK))  # a whole network is written out by the driver
        self.assertGreater(len(listed), 30)
        self.assertEqual([target for target in listed if short(target) != target], [])
        for resolver in (NETWORK["dns"]["gateway"], *NETWORK["dns"]["others"]):
            self.assertEqual(str(ipaddress.IPv4Address(resolver)), resolver)
        names = NETWORK["edge"]["otherNames"]
        self.assertGreater(len(names), 10)
        self.assertEqual(sorted(names), sorted({name.lower() for name in names}))

    def test_a_broadcast_address_of_the_host_is_expected_where_the_host_takes_it(self):
        """The host takes such a packet for its own: input_from_agent counts it, and not the rule that drops the LAN. No target is that
        today: 192.168.0.255 is one, and was the end of the /24 on the host's own interface until the host moved."""
        self.assertEqual([target for target in self.targets if target.rpartition(":")[0] in LOCAL - {HOST, GATEWAY}], [])
        taken = "input_from_agent goto drop_logged"
        self.assertEqual(rows.dropped_by("192.168.2.255:443", self.chains, OWN), (taken,))
        self.assertIn("192.168.0.255:443", self.targets)
        self.assertNotIn(taken, rows.dropped_by("192.168.0.255:443", self.chains, OWN))
        packets = {rule: row["packets"] for row in JOBS["outer"]["counted"] for rule in row["rules"]}
        self.assertEqual((packets[taken], packets["forward_from_agent ip daddr @hard_deny goto drop_logged"]), (9, 675))

    def test_the_move_of_the_agents_own_host_moves_its_addresses_from_one_chain_to_the_other(self):
        """The targets are the same. `input` counts those on the host's own addresses, `forward` those on the ones that it had. Reckoned
        backwards here: `counted` is what the host's new address makes of it."""
        def packets(own):
            return {tuple(row["rules"]): row["packets"] for row in rows.expected(self.scans, NETWORK["dns"]["others"], self.chains, own)}

        tried = [target.rpartition(":")[0] for scan in self.scans for target in scan]
        old, new = (sum(tried.count(f"{network}.{number}") for number in (4, 255)) for network in ("192.168.0", "192.168.2"))
        self.assertTrue(old and new)
        before, after = packets(rows.own_addresses("192.168.0.4", VNET)), packets(OWN)
        self.assertEqual(after, {tuple(row["rules"]): row["packets"] for row in JOBS["outer"]["counted"]})
        taken = ("input_from_agent goto drop_logged",)
        private = next(rules for rules in before if "forward_from_agent ip daddr @hard_deny goto drop_logged" in rules)
        self.assertEqual(after, before | {taken: before[taken] - old + new, private: before[private] + old - new})
        self.assertNotEqual(after, before, "so the generator writes `counted` anew with that move, and with no other host's")

    def test_each_place_of_the_registry_is_tried_and_counted_by_the_rule_that_drops_it(self):
        """The table names one of the two in a rule of its own. The other one is in a private network that it drops as a whole."""
        here, there = "192.168.2.36:443", "192.168.0.36:443"
        own_rule, other = outer.registry_rule("192.168.2.36"), outer.registry_rule("192.168.0.36")
        moved = copy.deepcopy(self.chains)  # as the table was before the registry's address in it changed
        moved["forward_from_agent"][moved["forward_from_agent"].index(own_rule)] = other
        self.assertEqual([(here in scan, there in scan) for scan in self.scans], [(True, True), (False, False)])
        for chains, named, rule, left in ((self.chains, here, own_rule, there), (moved, there, other, here)):
            with self.subTest(named):
                self.assertEqual(rows.dropped_by(named, chains, OWN), (f"forward_from_agent {outer.rule_label(rule)}",))
                self.assertIn("forward_from_agent ip daddr @hard_deny goto drop_logged", rows.dropped_by(left, chains, OWN))
        self.assertEqual(stopping_rule(self.reader, self.packet(there)), "forward_from_agent ip daddr @hard_deny goto drop_logged")
        tried = [target.rpartition(":")[0] for scan in self.scans for target in scan]
        packets = [{rule: row["packets"] for row in rows.expected(self.scans, NETWORK["dns"]["others"], chains, OWN) for rule in row["rules"]}
                   for chains in (self.chains, moved)]
        self.assertEqual([packets[0][f"forward_from_agent {outer.rule_label(own_rule)}"], packets[1][f"forward_from_agent {outer.rule_label(other)}"]],
                         [tried.count("192.168.2.36"), tried.count("192.168.0.36")])
        self.assertEqual(sum(row["packets"] for row in JOBS["outer"]["counted"]),
                         sum(row["packets"] for row in rows.expected(self.scans, NETWORK["dns"]["others"], moved, OWN)))

    def test_the_addresses_that_a_host_takes_for_its_own(self):
        """Before its move and after it: the /24 that its own address is in, and the VNet's."""
        vnet = str(ipaddress.ip_network(VNET["cidr"])[-1])
        self.assertEqual(rows.own_addresses("192.168.0.4", VNET), ("192.168.0.4", GATEWAY, "192.168.0.255", vnet))
        self.assertEqual(OWN, ("192.168.2.4", GATEWAY, "192.168.2.255", vnet))

    def test_the_network_on_the_hosts_interface_is_the_one_that_the_host_reported(self):
        """The bootstrap read the networks of the cluster's links from the hosts' own interfaces."""
        reported = yaml.safe_load((ROOT / "kubernetes/infra/relay-agent-identity/host-facts.yaml").read_text(encoding="utf-8"))
        holds = {net for net in reported["corosync_link_networks"] if ipaddress.ip_address(HOST) in ipaddress.ip_network(net)}
        if not holds:
            self.skipTest("the reported networks do not have the host's address: not reported yet, or links of their own")
        self.assertEqual(holds, {LAN})

    def test_the_network_that_the_hosts_move_to_is_a_24_too(self):
        """HOST_PREFIX is one number for both. The plan names the new network with its length; the old one is what the hosts reported."""
        self.assertEqual({ipaddress.ip_network(network).prefixlen for network in (LAN, BEFORE)}, {rows.HOST_PREFIX})
        plan = (ROOT / "docs/network-plan.md").read_text(encoding="utf-8")
        self.assertEqual(set(re.findall(r"\b192\.168\.2\.0/[0-9]+", plan)), {LAN})

    def test_every_target_is_counted_or_never_leaves_the_vm(self):
        """The one IPv6 target: the VM has no IPv6 address, and the bridge table lets none of it pass."""
        self.assertEqual([target for target in self.targets if rows.dropped_by(target, self.chains, OWN) is None],
                         ["[2606:4700:4700::1111]:443"])

    def test_each_port_that_is_closed_to_the_internet_is_tried_where_another_port_is_open(self):
        closed = {rule.split()[2] for rule in self.chains["forward_from_agent"] if rule.startswith("tcp dport ")}
        self.assertEqual({target.rpartition(":")[2] for target in self.targets if target.startswith("1.1.1.1:")}, closed)
        self.assertIn("1.1.1.1:443", NETWORK["network"]["allow"])

    def test_a_target_the_table_lets_through_or_a_rule_that_is_gone_is_refused(self):
        with self.assertRaisesRegex(rows.Problem, "1.1.1.1:80 is dropped"):
            rows.expected([["1.1.1.1:80"]], ["1.1.1.1"], self.chains, ())
        for gone in ("tcp dport 25 counter goto drop_logged", "udp dport 53 counter goto drop_logged",
                     "tcp dport 53 counter goto drop_logged", "ip daddr @hard_deny counter goto drop_logged"):
            chains = copy.deepcopy(self.chains)
            chains["forward_from_agent"].remove(gone)
            with self.subTest(gone), self.assertRaises(rows.Problem):
                rows.expected(self.scans, ["1.1.1.1"], chains, OWN)

    def test_the_quiet_rules_are_those_that_drop_an_answer(self):
        self.assertEqual(JOBS["outer"]["quiet"], rows.quiet(self.chains))
        self.assertEqual(len(rows.quiet(self.chains)), 2)
        labels = {f"{chain} {outer.rule_label(rule)}" for chain, found in self.chains.items() for rule in found if "counter" in rule}
        named = {rule for row in JOBS["outer"]["counted"] for rule in row["rules"]} | set(JOBS["outer"]["quiet"])
        self.assertLessEqual(named, labels, "each is a rule that the host's watch reports under this name")

    def test_the_table_is_named_by_the_number_the_host_reports_for_it(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = filter_tests.tool.Paths(root=pathlib.Path(directory), test=True)
            paths.nft_file.parent.mkdir(parents=True)
            paths.nft_file.write_bytes(TABLE.encode("utf-8"))
            self.assertEqual(filter_tests.tool.table_id(paths), JOBS["outer"]["table_id"])


class Settings(unittest.TestCase):
    def test_every_other_name_of_the_edge_is_asked_for(self):
        lan = json.loads((ROOT / rows.LAN_HOSTS).read_text(encoding="utf-8"))
        edge = NETWORK["edge"]
        three = {edge[name].removeprefix("https://").removesuffix("/") for name in rows.THREE}
        self.assertEqual(three, {"relay.chifor.me", "git.chifor.me", "router.chifor.me"})
        # A wildcard is one name under it, and edge-canary answers whoever asks.
        self.assertEqual(set(edge["otherNames"]),
                         set(lan["hosts"]) - three - {"edge-canary.chifor.me"})
        self.assertEqual(len(edge["otherNames"]), len(set(edge["otherNames"])))
        # The pinned one, which the hosts' table lets through. While the edge moves, the LAN's DNS has its address in the other network first.
        self.assertIn(f"ip daddr {edge['vip']} tcp dport 443 ", TABLE)
        self.assertIn(edge["vip"], rows.places(lan["vip"]))

    def test_the_names_are_those_the_edge_refuses_to_an_agent_vm(self):
        """By its own table: a private or public name of the LAN's without the agent tier."""
        registry = rows.edge_render.load()
        agents = {rows.edge_render.fqdn(registry, name) for name, host in registry["hosts"].items() if host.get("agent_access")}
        if agents or registry["agent_sources"]:  # not when the tier is closed (docs/runbooks/relay-agent-vm-edge-tier.md)
            self.assertEqual({f"https://{name}/" for name in agents}, {NETWORK["edge"][name] for name in rows.THREE})
        direct = {rows.edge_render.fqdn(registry, name) for name, host in registry["hosts"].items() if host.get("edge") == "direct"}
        self.assertFalse(set(NETWORK["edge"]["otherNames"]) & (direct - agents), "a direct name answers every source")

    def test_what_really_listens_is_among_the_denied(self):
        live = NETWORK["network"]["denyLive"]
        both = ("192.168.0", "192.168.2")  # a host, a node of the cluster and the registry move from one to the other, with their last number
        self.assertEqual(NETWORK["network"]["openbao"], [f"{network}.{host}:30820" for host in (41, 42, 43) for network in both])
        self.assertEqual(live, ["192.168.2.51:80", *(f"{network}.36:443" for network in both),
                                *(f"{network}.{host}:8006" for host in (2, 3, 4) for network in both),
                                *(f"{network}.40:6443" for network in both), *NETWORK["network"]["openbao"]])
        for target in live:
            self.assertTrue(ipaddress.ip_address(target.rpartition(":")[0]).is_private, target)

    def test_a_move_of_a_host_a_node_of_the_cluster_or_the_registry_changes_no_row(self):
        """The sources get the new address of each, one after the other. The rows have both from the start."""
        def settings(moved, vip="192.168.0.40", registry="192.168.0.36"):
            """With the first `moved` hosts and their control planes at the new address."""
            at = ["192.168.2" if number < moved else "192.168.0" for number in range(3)]
            nodes = {f"ai-node{number + 1}": f"{at[number]}.{number + 2}" for number in range(3)}
            with mock.patch.object(rows, "cluster", lambda root: (vip, [f"{at[number]}.{number + 41}" for number in range(3)])):
                found = rows.probe_settings(ROOT, VNET, nodes, registry)
            return {key: found[key] for key in ("denyLive", "openbao")}

        committed = {key: NETWORK["network"][key] for key in ("denyLive", "openbao")}
        for moved in range(4):
            self.assertEqual(settings(moved), committed, moved)
        self.assertEqual(settings(0, registry="192.168.2.36"), committed)
        self.assertEqual(settings(3, vip="192.168.2.40", registry="192.168.2.36"), committed)
        self.assertEqual(rows.places("192.0.2.9"), ["192.0.2.9"], "an address of neither network stands alone")

    def test_the_gateway_is_asked_and_the_two_others_must_be_silent(self):
        self.assertEqual(NETWORK["dns"], {"gateway": GATEWAY, "others": ["1.1.1.1", "8.8.8.8"]})

    def test_a_pin_table_without_one_of_the_three_is_refused(self):
        def text(root, rel):
            found = original(root, rel)
            return found.replace("host: git", "host: grafana") if rel == rows.EDGE_PINS else found

        original = rows._text
        with mock.patch.object(rows, "_text", text), self.assertRaisesRegex(rows.Problem, "relay, git, router"):
            rows.edge(ROOT)


if __name__ == "__main__":
    unittest.main()
