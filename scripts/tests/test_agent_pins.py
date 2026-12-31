"""The estate pin table for Relay agent VMs (stage S20a of the relay VM-per-agent provider plan).

    python3 -m unittest discover -s scripts/tests -p "test_agent_pins.py" -v

Checks kubernetes/infra/relay-agent-identity/agent-pins.yaml through scripts/edge/agent_pins.py, against the committed edge registry
(kubernetes/edge/hostnames.yaml) and inventory (inventory/hosts.yml). No network, no credential, no Proxmox.

The stage's success measure, and where each part is pinned:

  * "fails if any row is a control-plane, node, NAS or hypervisor LAN address, or an address in the S25a negative
    list"   -> DeniedAddresses: every such address, put into every row, is refused; the list is the plan's AND
               whatever the registry and the inventory name today;
  * "and if any row names OpenBao"   -> OpenBao;
  * "The table lists relay, git and router and no other edge host"   -> CommittedTable, EdgeRows.

Each refusal test changes ONE thing in a copy of the committed table and expects the validator to name it, so a
validator that stopped checking would fail here, not pass silently.
"""
import contextlib
import copy
import io
import ipaddress
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "edge"))
import agent_pins  # noqa: E402

REGISTRY = agent_pins.load_yaml(agent_pins.REGISTRY)
INVENTORY = agent_pins.load_yaml(agent_pins.INVENTORY)
NODES = agent_pins.pve_nodes(INVENTORY)
COMMITTED = agent_pins.load_yaml(agent_pins.TABLE)
VNETS = agent_pins.load_yaml(agent_pins.VNETS)

# Test-only gateway addresses, from the documentation ranges' neighbour in RFC 1918 space. They are NOT the
# estate's choice, which is in kubernetes/infra/relay-agent-sdn/vnets.yaml. They let the refusal tests exercise a
# complete table without depending on it.
SAMPLE_GATEWAYS = {"ai-node1": "172.31.251.1", "ai-node2": "172.31.252.1", "ai-node3": "172.31.253.1"}


def table(**gateways):
    t = copy.deepcopy(COMMITTED)
    for row in t["pins"]:
        if row["kind"] == "vnet-gateway" and row["node"] in gateways:
            row["address"] = gateways[row["node"]]
    return t


def complete_table():
    return table(**SAMPLE_GATEWAYS)


def errors(t, *, registry=REGISTRY, nodes=NODES, complete=False, extra_denied=None):
    return agent_pins.validate(t, registry, nodes, complete=complete, extra_denied=extra_denied)


def rows(t, kind):
    return [r for r in t["pins"] if r["kind"] == kind]


def estate_addresses():
    """Addresses the repo itself says are control planes, nodes, hypervisors, the NAS or their links."""
    out = {}
    for cidr in REGISTRY["trusted_sources"]["exclude"]:
        net = ipaddress.ip_network(cidr)
        if net.prefixlen == 32:
            out[str(net.network_address)] = "trusted_sources.exclude (gateway or Kubernetes node)"
    children = INVENTORY["all"]["children"]
    for name, host in children["pve_nodes"]["hosts"].items():
        out[host["ansible_host"]] = f"hypervisor {name}"
        out[host["storage_ip"]] = f"{name} storage link"
        out[host["qnap_peer_ip"]] = "the NAS"
    for name, host in children["qnap"]["hosts"].items():
        out[host["ansible_host"]] = f"the NAS {name}"
    out[INVENTORY["all"]["vars"]["storage_service_ip"]] = "the NAS NFS service address"
    return out


class CommittedTable(unittest.TestCase):
    def test_committed_table_is_valid(self):
        self.assertEqual(errors(COMMITTED, extra_denied=estate_addresses()), [])

    def test_load_reads_the_committed_files_and_fills_the_gateways(self):
        loaded = agent_pins.load()
        want = copy.deepcopy(COMMITTED)
        for row in rows(want, "vnet-gateway"):
            row["address"] = VNETS["hosts"][row["node"]]["gateway"]
        self.assertEqual(loaded, want)
        self.assertEqual(agent_pins.load(complete=True), want)

    def test_edge_hosts_are_relay_git_router_and_no_other(self):
        self.assertEqual(agent_pins.agent_hosts(COMMITTED), ["git", "relay", "router"])
        self.assertEqual({r["host"] for r in rows(COMMITTED, "edge")}, {"relay", "git", "router"})
        self.assertEqual(agent_pins.AGENT_EDGE_HOSTS, {"relay", "git", "router"})

    def test_two_kinds_of_row_and_no_third(self):
        self.assertEqual({r["kind"] for r in COMMITTED["pins"]}, {"vnet-gateway", "edge"})
        self.assertEqual(len(COMMITTED["pins"]), len(NODES) + 3)

    def test_one_gateway_row_per_proxmox_host(self):
        self.assertEqual(NODES, ["ai-node1", "ai-node2", "ai-node3"])
        self.assertEqual(sorted(r["node"] for r in rows(COMMITTED, "vnet-gateway")), NODES)

    def test_every_edge_row_is_the_vip_on_tcp_443(self):
        self.assertEqual(COMMITTED["edge_vip"], "192.168.2.51")
        # The registry's address moves with the LAN's DNS, this one with the hosts' packet table.
        self.assertIn(REGISTRY["vip"], ("192.168.0.51", "192.168.2.51"))
        for row in rows(COMMITTED, "edge"):
            self.assertEqual(row["address"], "192.168.2.51")
            self.assertEqual(row["edge_tier"], "agent")
            self.assertEqual([(s["proto"], s["port"]) for s in row["services"]], [("tcp", 443)])

    def test_a_gateway_address_is_typed_in_the_vnet_list_only(self):
        self.assertEqual([r["address"] for r in rows(COMMITTED, "vnet-gateway")], [None, None, None])
        t = copy.deepcopy(COMMITTED)
        rows(t, "vnet-gateway")[0]["address"] = VNETS["hosts"]["ai-node1"]["gateway"]
        found = agent_pins.fill_gateways(t, VNETS)
        self.assertEqual(len(found), 1, found)
        self.assertIn("typed once", found[0])

    def test_complete_refuses_an_unset_gateway(self):
        found = errors(COMMITTED, complete=True)   # the table alone, before load() fills it
        self.assertEqual(sum("address is not set" in e for e in found), 3)
        with tempfile.TemporaryDirectory() as tmp:
            vnets = copy.deepcopy(VNETS)
            vnets["hosts"]["ai-node2"]["gateway"] = None
            path = pathlib.Path(tmp) / "vnets.yaml"
            path.write_text(yaml.safe_dump(vnets), encoding="utf-8")
            self.assertIsNone(rows(agent_pins.load(vnets_path=path), "vnet-gateway")[1]["address"])
            with self.assertRaises(agent_pins.PinTableError) as caught:
                agent_pins.load(complete=True, vnets_path=path)
        self.assertEqual(len(caught.exception.errors), 1, caught.exception.errors)

    def test_no_committed_address_is_denied(self):
        denied = {**agent_pins.DENIED_ADDRESSES, **estate_addresses()}
        for row in COMMITTED["pins"]:
            self.assertNotIn(row["address"], denied, row["id"])

    def test_sample_gateways_make_a_valid_table(self):
        self.assertEqual(errors(complete_table(), extra_denied=estate_addresses()), [])


class DeniedAddresses(unittest.TestCase):
    """S20a: no row is a control-plane, node, NAS or hypervisor address, or on the S25a negative list."""

    # Plan S25a "Negative", the entries that are addresses (ports and names are covered by the closed schema).
    S25A = [
        "192.168.0.40", "192.168.0.41", "192.168.0.42", "192.168.0.43",  # API VIP and control planes
        "192.168.0.2", "192.168.0.3", "192.168.0.4",  # hypervisors
        "192.168.1.225", "192.168.1.152", "10.55.0.254", "10.55.1.254",  # NAS, Cloud Key, NAS links
        "10.96.0.1", "10.96.0.10", "10.244.0.5",  # API service, cluster DNS, a pod
        "192.168.0.47", "192.168.0.48", "192.168.0.49", "192.168.0.52",  # Kubernetes nodes
        "192.168.0.36", "192.168.2.36", "192.168.0.20", "192.168.0.21", "192.168.0.22",  # registry LXC (both networks), cloudlab hosts
        "192.168.2.10", "192.168.50.10", "192.168.99.10",  # Lab, Trusted, Mgmt
        "192.168.20.10", "192.168.25.10", "192.168.30.10", "192.168.40.10", "192.168.60.10",  # the other VLANs
        "192.168.0.1", "100.64.0.1", "169.254.169.254",
    ]

    def test_the_named_roles_are_in_the_validators_list(self):
        for addr in self.S25A:
            self.assertIsNotNone(agent_pins.denied_reason(ipaddress.ip_address(addr)), addr)

    def test_every_estate_address_the_repo_names_is_denied(self):
        # Control planes and nodes from the edge registry; hypervisors, the NAS and its links from the inventory.
        # No extra_denied here: the validator's own constants must already cover them.
        named = estate_addresses()
        for want in ("192.168.0.41", "192.168.0.47", "192.168.0.52", "192.168.0.2", "192.168.1.225",
                     "10.55.0.254"):
            self.assertIn(want, named)
        for addr, why in named.items():
            self.assertIsNotNone(agent_pins.denied_reason(ipaddress.ip_address(addr)), f"{addr} ({why})")

    def test_a_denied_address_is_refused_in_every_row(self):
        for addr in sorted(set(self.S25A) | set(estate_addresses())):
            for index in range(len(COMMITTED["pins"])):
                t = complete_table()
                t["pins"][index]["address"] = addr
                found = errors(t)
                self.assertTrue(any(addr in e and "refused" in e for e in found),
                                f"{addr} accepted in row {t['pins'][index]['id']}: {found}")

    def test_an_address_the_repo_adds_later_is_refused(self):
        # extra_denied is how the committed-table test passes the registry's and inventory's addresses in.
        t = table(**{**SAMPLE_GATEWAYS, "ai-node2": "172.31.240.9"})
        self.assertEqual(errors(t), [])
        found = errors(t, extra_denied={"172.31.240.9": "a node added later"})
        self.assertTrue(any("a node added later" in e for e in found), found)

    def test_the_edge_vip_itself_may_not_be_a_denied_address(self):
        t = complete_table()
        t["edge_vip"] = "192.168.0.41"
        registry = {**REGISTRY, "vip": "192.168.0.41"}
        self.assertTrue(any("edge_vip 192.168.0.41 is denied" in e for e in errors(t, registry=registry)))

    def test_edge_vip_must_be_the_registrys(self):
        t = complete_table()
        t["edge_vip"] = "192.168.0.53"
        self.assertTrue(any("not the registry's vip" in e for e in errors(t)))

    def test_while_the_edge_moves_edge_vip_is_one_of_its_two_addresses_and_no_third(self):
        def moved(pinned, registered, rowed=None):
            """The errors of a table that pins one address, against a registry with another."""
            t = complete_table()
            t["edge_vip"] = pinned
            for row in rows(t, "edge"):
                row["address"] = rowed or pinned
            return errors(t, registry={**REGISTRY, "vip": registered}, extra_denied=estate_addresses())

        home, infra = both = "192.168.0.51", "192.168.2.51"
        for pinned in both:
            for registered in both:
                self.assertEqual(moved(pinned, registered), [], (pinned, registered))
            for third in ("192.168.0.53", "192.168.2.53", "192.168.1.51", "192.168.3.51", "192.0.2.51", None):
                with self.subTest(pinned, registered=third):
                    self.assertTrue(any("not the registry's vip" in e for e in moved(pinned, third)))
                    if third:
                        self.assertTrue(any("not the registry's vip" in e for e in moved(third, pinned)))
        # One table has one address: a row at the other of the two is refused, whichever the registry has.
        for registered in both:
            self.assertEqual(sum("an edge row is the edge VIP" in e for e in moved(home, registered, rowed=infra)), 3)
            self.assertEqual(sum("an edge row is the edge VIP" in e for e in moved(infra, registered, rowed=home)), 3)
        self.assertEqual(moved("192.0.2.51", "192.0.2.51"), [], "an address of neither network stands alone")

    def test_check_says_that_the_edge_has_moved_and_the_table_has_not(self):
        """It is planned, so the check passes. The line is there as long as the two differ, and names both."""
        def read(path, load_yaml=agent_pins.load_yaml):
            return load_yaml(path) | ({"vip": vip} if path == agent_pins.REGISTRY else {})

        (other,) = set(agent_pins.places(COMMITTED["edge_vip"])) - {COMMITTED["edge_vip"]}
        for vip, lines in ((COMMITTED["edge_vip"], 0), (other, 1)):
            with (self.subTest(vip), contextlib.redirect_stdout(io.StringIO()) as out,
                  mock.patch.object(agent_pins, "load_yaml", side_effect=read) as asked):
                self.assertEqual(agent_pins.main(["check", "--complete"]), 0)
                self.assertEqual(asked.mock_calls.count(mock.call(agent_pins.REGISTRY)), 1, "it speaks of the registry that it checked")
                first, *more = out.getvalue().splitlines()
                self.assertTrue(first.startswith("agent pin table OK: "), first)
                self.assertEqual(len(more), lines, more)
                for line in more:
                    self.assertIn(f"edge_vip is {COMMITTED['edge_vip']}, and the registry's vip is {vip}.", line)
                    self.assertIn("host release", line)

    def test_ipv6_a_prefix_and_a_name_are_refused(self):
        for bad in ("fe80::1", "fd00::51", "192.168.0.51/32", "0.0.0.0/0", "relay.chifor.me", "192.168.000.051", 51):
            for kind in ("edge", "vnet-gateway"):
                t = complete_table()
                rows(t, kind)[0]["address"] = bad
                self.assertNotEqual(errors(t), [], f"{bad!r} accepted in a {kind} row")

    def test_a_gateway_must_be_private_and_outside_the_avoid_list(self):
        for bad, text in (("8.8.8.8", "not RFC 1918"), ("10.244.3.1", "pod CIDR"), ("10.100.0.1", "service CIDR"),
                          ("10.55.1.1", "storage links"), ("10.251.0.1", "Docker pool"),
                          ("192.168.1.1", "Home"), ("192.168.2.1", "Lab"), ("192.168.0.51", "Home"),
                          ("172.31.251.0", "network or broadcast"), ("172.31.251.255", "network or broadcast")):
            t = table(**{**SAMPLE_GATEWAYS, "ai-node1": bad})
            found = errors(t)
            self.assertTrue(any(text in e for e in found), f"{bad}: {found}")

    def test_gateways_are_distinct_and_one_per_24(self):
        t = table(**{**SAMPLE_GATEWAYS, "ai-node2": SAMPLE_GATEWAYS["ai-node1"]})
        self.assertTrue(any("is also the gateway of ai-node1" in e for e in errors(t)))
        t = table(**{**SAMPLE_GATEWAYS, "ai-node2": "172.31.251.2"})
        self.assertTrue(any("share one /24" in e for e in errors(t)))

    def test_the_link_networks_are_what_the_hosts_reported(self):
        saved = agent_pins.HOST_FACTS
        with tempfile.TemporaryDirectory() as tmp:
            agent_pins.HOST_FACTS = pathlib.Path(tmp) / "host-facts.yaml"
            try:
                agent_pins.HOST_FACTS.write_text(
                    'corosync_link_networks: ["198.51.100.0/24"]\nmigration_networks: ["198.51.100.0/24", "203.0.113.0/24"]\n',
                    encoding="utf-8")
                found = agent_pins._reported_links()
                for bad in ('""', "null", '"198.51.100.0/24"', "{}"):
                    agent_pins.HOST_FACTS.write_text(
                        f"corosync_link_networks: {bad}\nmigration_networks: []\n", encoding="utf-8")
                    with self.subTest(value=bad), self.assertRaisesRegex(ValueError, "corosync_link_networks must be a list"):
                        agent_pins._reported_links()
            finally:
                agent_pins.HOST_FACTS = saved
        self.assertEqual(sorted(found), ["198.51.100.0/24", "203.0.113.0/24"])
        self.assertIn("corosync", found["198.51.100.0/24"])

    def test_an_s21a_network_is_honoured_once_recorded(self):
        saved = dict(agent_pins.S21A_LINK_NETWORKS)
        try:
            agent_pins.S21A_LINK_NETWORKS["172.31.251.0/24"] = "corosync link (test)"
            found = errors(complete_table(), complete=True)
            self.assertTrue(any("corosync link (test)" in e for e in found), found)
        finally:
            agent_pins.S21A_LINK_NETWORKS.clear()
            agent_pins.S21A_LINK_NETWORKS.update(saved)


class OpenBao(unittest.TestCase):
    """S20a: the test fails if any row names OpenBao."""

    def test_an_openbao_edge_row_is_refused(self):
        t = complete_table()
        t["pins"].append({"id": "edge-openbao", "kind": "edge", "host": "openbao", "endpoint": "secrets",
                          "address": "192.168.2.51", "edge_tier": "agent",
                          "services": [{"name": "https", "proto": "tcp", "port": 443,
                                        "via": "security-group-rule"}]})
        found = errors(t)
        self.assertTrue(any("names OpenBao" in e for e in found), found)
        self.assertTrue(any("Access-gated" in e for e in found), found)
        self.assertTrue(any("must be exactly" in e for e in found), found)

    def test_the_name_is_refused_in_any_field(self):
        for field, value in (("endpoint", "the hub, and OpenBao for transit"), ("id", "edge-openbao-relay"),
                             ("endpoint", "bao NodePort"), ("endpoint", "the Vault API")):
            t = complete_table()
            rows(t, "edge")[0][field] = value
            self.assertTrue(any("names OpenBao" in e for e in errors(t)), f"{field}={value!r}")

    def test_its_ports_are_refused(self):
        for port in (8200, 30820):
            for kind in ("edge", "vnet-gateway"):
                t = complete_table()
                rows(t, kind)[0]["services"][0]["port"] = port
                self.assertTrue(any(f"port {port} is OpenBao's" in e for e in errors(t)), f"{port} in {kind}")

    def test_the_committed_table_does_not_name_it(self):
        text = agent_pins.TABLE.read_text(encoding="utf-8")
        data_lines = [line.split(" #")[0] for line in text.splitlines() if not line.lstrip().startswith("#")]
        self.assertNotRegex("\n".join(data_lines).lower(), r"openbao|vault|8200|30820")


class EdgeRows(unittest.TestCase):
    def test_another_edge_host_is_refused(self):
        for host in ("proxmox", "qnap", "k8s", "home", "grafana", "sso"):
            self.assertIn(host, REGISTRY["hosts"])
            t = complete_table()
            extra = copy.deepcopy(rows(t, "edge")[0])
            extra.update(id=f"edge-{host}", host=host)
            t["pins"].append(extra)
            self.assertTrue(any("must be exactly" in e for e in errors(t)), host)

    def test_a_missing_or_doubled_edge_host_is_refused(self):
        t = complete_table()
        t["pins"] = [r for r in t["pins"] if r.get("host") != "git"]
        self.assertTrue(any("must be exactly" in e for e in errors(t)))
        t = complete_table()
        twin = copy.deepcopy(rows(t, "edge")[0])
        twin["id"] = "edge-relay-again"
        t["pins"].append(twin)
        self.assertTrue(any("more than one row" in e for e in errors(t)))

    def test_only_tcp_443(self):
        for change in ({"port": 80}, {"port": 22}, {"port": 8006}, {"port": 25}, {"proto": "udp"},
                       {"via": "vm-dhcp-option"}, {"name": "ssh"}, {"port": "443"}, {"port": "1-65535"},
                       {"port": True}, {"port": 0}):
            t = complete_table()
            rows(t, "edge")[0]["services"][0].update(change)
            self.assertNotEqual(errors(t), [], change)
        t = complete_table()
        rows(t, "edge")[0]["services"].append({"name": "ssh", "proto": "tcp", "port": 22,
                                               "via": "security-group-rule"})
        self.assertTrue(any("tcp/443 only" in e for e in errors(t)))

    def test_the_tier_is_agent(self):
        for tier in ("none", "lan", "admin", "cluster", None):
            t = complete_table()
            rows(t, "edge")[0]["edge_tier"] = tier
            self.assertTrue(any("edge_tier" in e for e in errors(t)), tier)

    def test_the_host_must_qualify_in_the_registry(self):
        host = rows(COMMITTED, "edge")[0]["host"]
        for change, text in (({"exposure": "private"}, "not public"), ({"auth": "authelia"}, "needs native"),
                             ({"auth": "none"}, "needs native"), ({"access_gated": True}, "Access-gated"),
                             ({"publish": False}, "publish: false"), ({"lan_dns": False}, "no lan_dns"),
                             ({"restricted_paths": [{"path_regexp": "^/admin", "exposure": "private"}]},
                              "restricted_paths")):
            registry = copy.deepcopy(REGISTRY)
            registry["hosts"][host].update(change)
            found = errors(complete_table(), registry=registry)
            self.assertTrue(any(text in e for e in found), f"{change}: {found}")
        registry = copy.deepcopy(REGISTRY)
        del registry["hosts"][host]
        self.assertTrue(any("not in the edge registry" in e for e in errors(complete_table(), registry=registry)))

    def test_the_three_hosts_qualify_today(self):
        for host in ("relay", "git", "router"):
            entry = REGISTRY["hosts"][host]
            self.assertEqual((entry["exposure"], entry["auth"], entry["access_gated"], entry["lan_dns"]),
                             ("public", "native", False, True), host)

    def test_agent_access_in_the_registry_must_match_the_table(self):
        # S20d adds `agent_access: true`. From then on the flag and the table must name the same hosts.
        registry = copy.deepcopy(REGISTRY)
        for host in ("relay", "git", "router"):
            registry["hosts"][host]["agent_access"] = True
        self.assertEqual(errors(complete_table(), registry=registry), [])
        registry["hosts"]["grafana"]["agent_access"] = True
        self.assertTrue(any("agent_access: true" in e for e in errors(complete_table(), registry=registry)))
        registry = copy.deepcopy(REGISTRY)
        for entry in registry["hosts"].values():  # S20d has landed: the committed registry carries the three flags
            entry.pop("agent_access", None)
        registry["hosts"]["relay"]["agent_access"] = True
        self.assertTrue(any("agent_access: true" in e for e in errors(complete_table(), registry=registry)))

    def test_the_committed_registry_flags_exactly_the_table_hosts(self):
        # S20d: the flag is in the committed registry, on the table's hosts and on no other. The edge's change is a pull request of
        # its own, so a registry without the tier is right too (also after the way back that closes it); addresses without flags are not.
        flagged = sorted(h for h, e in REGISTRY["hosts"].items() if e.get("agent_access") is True)
        if not flagged and not REGISTRY.get("agent_sources"):
            self.skipTest("the edge has no agent tier yet")
        self.assertEqual(flagged, agent_pins.agent_hosts(COMMITTED))
        self.assertEqual(set(flagged), set(agent_pins.AGENT_EDGE_HOSTS))


class GatewayRows(unittest.TestCase):
    def test_dns_and_dhcp_only(self):
        for port in (8006, 22, 111, 3128, 9100, 443, 68):
            t = complete_table()
            rows(t, "vnet-gateway")[0]["services"].append({"name": "x", "proto": "tcp", "port": port,
                                                           "via": "security-group-rule"})
            self.assertTrue(any("DNS (udp and tcp 53) and DHCP (udp 67) only" in e for e in errors(t)), port)
        t = complete_table()
        rows(t, "vnet-gateway")[0]["services"].pop()
        self.assertTrue(any("DNS (udp and tcp 53) and DHCP (udp 67) only" in e for e in errors(t)))

    def test_dhcp_is_the_vm_option_not_a_group_rule(self):
        t = complete_table()
        rows(t, "vnet-gateway")[0]["services"][2]["via"] = "security-group-rule"
        self.assertNotEqual(errors(t), [])

    def test_node_and_tier(self):
        t = complete_table()
        rows(t, "vnet-gateway")[0]["node"] = "ai-node9"
        self.assertTrue(any("is not a Proxmox host" in e for e in errors(t)))
        t = complete_table()
        rows(t, "vnet-gateway")[0]["edge_tier"] = "agent"
        self.assertTrue(any("edge_tier" in e for e in errors(t)))
        t = complete_table()
        t["pins"] = [r for r in t["pins"] if r.get("node") != "ai-node2"]
        self.assertTrue(any("one vnet-gateway row per Proxmox host" in e for e in errors(t)))
        t = complete_table()
        rows(t, "vnet-gateway")[1]["node"] = "ai-node1"
        self.assertTrue(any("more than one vnet-gateway row" in e for e in errors(t)))


class ClosedSchema(unittest.TestCase):
    def test_unknown_keys_and_kinds_are_refused(self):
        t = complete_table()
        t["hard_deny_exceptions"] = ["192.168.0.2"]
        self.assertTrue(any("unknown key" in e for e in errors(t)))
        t = complete_table()
        t["pins"][0]["ports"] = "any"
        self.assertTrue(any("unknown key 'ports'" in e for e in errors(t)))
        t = complete_table()
        t["pins"].append({"id": "nas", "kind": "nas", "address": "192.168.1.225"})
        self.assertTrue(any("kind 'nas'" in e for e in errors(t)))
        t = complete_table()
        rows(t, "edge")[0]["node"] = "ai-node1"
        self.assertTrue(any("unknown key 'node'" in e for e in errors(t)))
        t = complete_table()
        del t["pins"][0]["services"]
        self.assertTrue(any("missing key 'services'" in e for e in errors(t)))
        t = complete_table()
        t["pins"][1]["id"] = t["pins"][0]["id"]
        self.assertTrue(any("duplicate id" in e for e in errors(t)))
        for bad in (None, [], {"version": 1}, {"version": 2, "edge_vip": "192.168.0.51", "pins": COMMITTED["pins"]},
                    {"version": 1, "edge_vip": "192.168.0.51", "pins": []}):
            self.assertNotEqual(errors(bad), [], bad)


class Views(unittest.TestCase):
    def test_group_allows_in_the_order_of_a5(self):
        t = complete_table()
        self.assertEqual(agent_pins.group_allows(t, "ai-node3"), [
            ("192.168.2.51", "tcp", 443),  # policy content 2: the estate pin, once for the three hosts
            ("172.31.253.1", "udp", 53),   # policy content 3: DNS to this host's VNet gateway only
            ("172.31.253.1", "tcp", 53),
        ])

    def test_group_allows_holds_no_dhcp_no_other_node_and_no_wide_allow(self):
        t = complete_table()
        for node in NODES:
            allows = agent_pins.group_allows(t, node)
            self.assertEqual(len(allows), 3)
            self.assertNotIn(67, [port for _, _, port in allows])
            others = {a for n, a in SAMPLE_GATEWAYS.items() if n != node}
            self.assertFalse(others & {addr for addr, _, _ in allows})
            for addr, _, _ in allows:
                ipaddress.ip_address(addr)  # a host address, never a prefix

    def test_group_allows_refuses_an_unset_gateway(self):
        with self.assertRaises(agent_pins.PinTableError):
            agent_pins.group_allows(COMMITTED, "ai-node3")
        with self.assertRaises(agent_pins.PinTableError):
            agent_pins.group_allows(complete_table(), "ai-node9")

    def test_cli(self):
        self.assertEqual(agent_pins.main(["check"]), 0)
        self.assertEqual(agent_pins.main(["show"]), 0)
        self.assertEqual(agent_pins.main(["check", "--complete"]), 0)


class Runbook(unittest.TestCase):
    RUNBOOK = ROOT / "docs/runbooks/relay-agent-vm-pins.md"

    def test_the_runbook_has_the_four_parts_and_the_commands(self):
        text = self.RUNBOOK.read_text(encoding="utf-8")
        for heading in ("## Preconditions", "## Steps", "## Read-back", "## Rollback"):
            self.assertIn(heading, text)
        for needle in ("DRAFT", "python scripts/edge/agent_pins.py check", "check --complete",
                       "kubernetes/infra/relay-agent-identity/agent-pins.yaml", "kubernetes/infra/relay-agent-sdn/vnets.yaml"):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
