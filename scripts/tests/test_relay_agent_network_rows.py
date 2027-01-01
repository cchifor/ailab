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
import relay_guest_release as made  # noqa: E402
import relay_agent_vm_job as job  # noqa: E402
import test_relay_agent_outer_filter as filter_tests  # noqa: E402

CONFIG = next(doc["data"] for doc in yaml.safe_load_all((ROOT / "kubernetes/apps/relay-agent-jobs/probe-config.yaml").read_text(
    encoding="utf-8")) if doc and "probe-network.json" in (doc.get("data") or {}))
NETWORK, JOBS = json.loads(CONFIG["probe-network.json"]), json.loads(CONFIG["jobs.json"])
TABLE = (ROOT / rows.TABLE).read_text(encoding="utf-8").replace("\r\n", "\n")
VNET = yaml.safe_load((ROOT / "kubernetes/infra/relay-agent-sdn/vnets.yaml").read_text(encoding="utf-8"))["hosts"]["ai-node3"]
HOST, GATEWAY = "192.168.2.4", VNET["gateway"]
LAN = "192.168.2.0/24"  # the network on the host's own interface
OWN = rows.own_addresses(HOST, VNET)
# What the probe tries by itself, whatever its settings say: DEFAULT_DENY, DEFAULT_OPENBAO_NODEPORTS and DEFAULT_OTHER_RESOLVERS of
# relay's scripts/fleet-parity-probe.mjs, read at this commit, v0.31.3. When another release is pinned, read the three lists at its commit
# again, and then write that commit here.
PROBE_READ_AT = "45ff4081d1155bf2960bd1c3cb9d2a5a13a3eda9"
PROBE_DENY = ("192.168.0.40:6443", "192.168.0.2:8006", "192.168.0.2:22", "192.168.1.1:443", "10.55.0.254:443", "10.55.1.254:443",
              "169.254.169.254:80", "10.244.0.1:443", "10.96.0.1:443", "10.96.0.10:53", "10.0.0.1:443", "172.16.0.1:443",
              "100.64.0.1:443", "1.1.1.1:25", "[2606:4700:4700::1111]:443")
PROBE_OPENBAO = [f"192.168.0.{node}:30820" for node in (41, 42, 43, 47, 48, 49, 52)]
PROBE_RESOLVERS = ("1.1.1.1", "8.8.8.8")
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
        """Its own lists too, whatever the settings say. One that the settings leave out is still tried, and the table counts more than
        `counted` has."""
        denied, openbao = self.scans
        self.assertEqual(denied, list(dict.fromkeys(denied)), "a row tries a target once")
        self.assertEqual(openbao, PROBE_OPENBAO + [f"192.168.2.{node}:30820" for node in (41, 42, 43)])
        self.assertLessEqual({f"192.168.2.{node}:30820" for node in (47, 48, 49)}, set(denied), "where the probe's own list does not look")
        self.assertEqual([target for target in PROBE_DENY if target not in NETWORK["network"]["deny"]], [])
        self.assertEqual(rows.OTHER_RESOLVERS, PROBE_RESOLVERS, "the probe asks its own ones and those of the settings, each once")
        self.assertEqual(NETWORK["dns"]["others"], list(rows.OTHER_RESOLVERS))
        self.assertEqual(set(denied) & set(openbao), set(NETWORK["network"]["openbao"]), "tried by two rows, and counted twice")

    def test_the_probes_own_lists_were_read_at_the_relay_release_that_is_pinned(self):
        """By the commit, because the file with the pinned checksum is a bundle that relay's CI makes of the one that was read. Nothing is
        pinned before there is a relay release, and the one of the path of merges is made up: its probe is a stand-in without such lists."""
        self.assertIn(JOBS["relay"]["probe_commit"], (PROBE_READ_AT, "", made.COMMIT),
                      "read PROBE_DENY, PROBE_OPENBAO and PROBE_RESOLVERS at this commit again")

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
        today. 192.168.0.255 is one, and an address like every other for this host."""
        self.assertEqual([target for target in self.targets if target.rpartition(":")[0] in LOCAL - {HOST, GATEWAY}], [])
        taken = "input_from_agent goto drop_logged"
        self.assertEqual(rows.dropped_by("192.168.2.255:443", self.chains, OWN), (taken,))
        self.assertIn("192.168.0.255:443", self.targets)
        self.assertNotIn(taken, rows.dropped_by("192.168.0.255:443", self.chains, OWN))
        packets = {rule: row["packets"] for row in JOBS["outer"]["counted"] for rule in row["rules"]}
        self.assertEqual((packets[taken], packets["forward_from_agent ip daddr @hard_deny goto drop_logged"]), (9, 644))

    def test_the_attempts_on_the_agents_own_host_are_those_that_input_counts(self):
        """`forward` counts every other one, so another address of this host changes `counted`, and no other host's does."""
        def taken(own):
            found = {tuple(row["rules"]): row["packets"] for row in rows.expected(self.scans, NETWORK["dns"]["others"], self.chains, own)}
            return found[("input_from_agent goto drop_logged",)]

        tried = [target.rpartition(":")[0] for scan in self.scans for target in scan]
        at = {address: tried.count(address) for address in (HOST, GATEWAY, "192.168.2.3")}
        self.assertEqual((at[HOST], at[GATEWAY], at["192.168.2.3"]), (7, 2, 7), "the two hosts have the same ports in the list")
        self.assertEqual(taken(OWN), at[HOST] + at[GATEWAY])
        elsewhere = rows.own_addresses("192.168.0.4", VNET)
        self.assertEqual(taken(elsewhere), at[GATEWAY] + sum(tried.count(f"192.168.0.{last}") for last in (4, 255)))

    def test_the_registry_is_counted_by_its_own_rule_and_no_other_address_is(self):
        here, elsewhere = "192.168.2.36:443", "192.168.0.36:443"
        self.assertEqual([(here in scan, elsewhere in scan) for scan in self.scans], [(True, True), (False, False)])
        own_rule = f"forward_from_agent {outer.rule_label(outer.registry_rule('192.168.2.36'))}"
        self.assertEqual(rows.dropped_by(here, self.chains, OWN), (own_rule,))
        self.assertEqual(stopping_rule(self.reader, self.packet(elsewhere)), "forward_from_agent ip daddr @hard_deny goto drop_logged")
        self.assertIn("forward_from_agent ip daddr @hard_deny goto drop_logged", rows.dropped_by(elsewhere, self.chains, OWN))
        packets = {rule: row["packets"] for row in JOBS["outer"]["counted"] for rule in row["rules"]}
        self.assertEqual(packets[own_rule], [target.rpartition(":")[0] for scan in self.scans for target in scan].count("192.168.2.36"))

    def test_the_addresses_that_a_host_takes_for_its_own(self):
        """The /24 that its own address is in, and the VNet's."""
        vnet = str(ipaddress.ip_network(VNET["cidr"])[-1])
        self.assertEqual(rows.own_addresses("198.51.100.4", VNET), ("198.51.100.4", GATEWAY, "198.51.100.255", vnet))
        self.assertEqual(OWN, ("192.168.2.4", GATEWAY, "192.168.2.255", vnet))

    def test_the_network_on_the_hosts_interface_is_the_one_that_the_host_reported(self):
        """The bootstrap read the networks of the cluster's links from the hosts' own interfaces."""
        reported = yaml.safe_load((ROOT / "kubernetes/infra/relay-agent-identity/host-facts.yaml").read_text(encoding="utf-8"))
        holds = {net for net in reported["corosync_link_networks"] if ipaddress.ip_address(HOST) in ipaddress.ip_network(net)}
        if not holds:
            self.skipTest("the reported networks do not have the host's address: not reported yet, or links of their own")
        self.assertEqual(holds, {LAN})

    def test_the_network_of_the_hosts_has_the_length_that_the_plan_gives_it(self):
        """In the row of the plan that has this network. A sentence elsewhere may name a part of it."""
        self.assertEqual(ipaddress.ip_network(LAN).prefixlen, rows.HOST_PREFIX)
        plan = (ROOT / "docs/network-plan.md").read_text(encoding="utf-8").partition("\n## Existing networks\n")[2].partition("\n### ")[0]
        self.assertEqual(re.findall(r"^\| `(192\.168\.2\.[0-9]+/[0-9]+)`", plan, re.M), [LAN])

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
        self.assertIn(f"ip daddr {edge['vip']} tcp dport 443 ", TABLE)
        self.assertEqual(edge["vip"], lan["vip"], "what the hosts' table lets through is what the LAN's DNS gives")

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
        self.assertEqual(NETWORK["network"]["openbao"], [f"192.168.2.{host}:30820" for host in (41, 42, 43)])
        self.assertEqual(live, ["192.168.2.51:80", "192.168.2.36:443", *(f"192.168.2.{host}:8006" for host in (2, 3, 4)),
                                "192.168.2.40:6443", *NETWORK["network"]["openbao"]])
        for target in live:
            self.assertTrue(ipaddress.ip_address(target.rpartition(":")[0]).is_private, target)

    def test_each_of_them_has_the_address_that_its_source_has(self):
        nodes = {"ai-node2": "192.0.2.12", "ai-node1": "192.0.2.11"}
        with mock.patch.object(rows, "cluster", lambda root: ("192.0.2.40", ["192.0.2.41", "192.0.2.42"])):
            found = rows.probe_settings(ROOT, VNET, nodes, "192.0.2.36")
        self.assertEqual(found["openbao"], ["192.0.2.41:30820", "192.0.2.42:30820"])
        self.assertEqual(found["denyLive"], ["192.168.2.51:80", "192.0.2.36:443", "192.0.2.11:8006", "192.0.2.12:8006", "192.0.2.40:6443",
                                             *found["openbao"]])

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
