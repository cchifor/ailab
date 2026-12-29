"""The addresses of the Relay agent VNets (relay VM-per-agent provider, relay issue 1051).

    python3 -m unittest discover -s scripts/tests -p "test_relay_agent_network.py" -v

docs/network-plan.md is the address registry; kubernetes/infra/relay-agent-sdn/vnets.yaml is what every program
reads. This holds the two together and checks that no agent /24 overlaps a network the estate uses. Every such
network is READ from the file that owns it, so a change there fails here:

    the LAN and the UniFi VLANs            docs/network-plan.md, "Existing networks"; inventory/hosts.yml
    every host's own and storage address   inventory/hosts.yml
    the pod CIDR                           kubernetes/edge/hostnames.yaml, `cluster_sources`
    the service CIDR                       the Gitea release's webhook allow list, and docs/network-plan.md
    a pod or service CIDR of the cluster   kubernetes/infra (Talos machine config), when it ever names one
    the Docker pools                       ansible/roles/relay_agent_vm/defaults/main.yml, and any dev-worker pool

What a repository cannot know (the corosync rings, the live routes) is read on the hosts by the owner bootstrap's
preflight: scripts/tests/test_relay_agent_owner_bootstrap.py. No network, no credential, no Proxmox here.
"""
import ipaddress
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "edge"))
import agent_pins  # noqa: E402
import relay_agent_sdn  # noqa: E402

PLAN = (ROOT / "docs/network-plan.md").read_text(encoding="utf-8")
INVENTORY = agent_pins.load_yaml(agent_pins.INVENTORY)
VNETS = agent_pins.load_yaml(relay_agent_sdn.VNETS)
SECTION = "## Relay agent VNets (Proxmox SDN)"
CIDR = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}/\d{1,2}\b")


def section(heading):
    """The text of one `## ` section of the network plan."""
    parts = re.split(r"(?m)^(?=## )", PLAN)
    found = [p for p in parts if p.startswith(heading)]
    if len(found) != 1:
        raise AssertionError(f"docs/network-plan.md has {len(found)} sections {heading!r}")
    return found[0]


def table_cells(text):
    return [[cell.strip() for cell in line.strip().strip("|").split("|")]
            for line in text.splitlines() if line.startswith("|") and not set(line) <= set("|- :")]


def lan_networks():
    """The LAN and the VLANs, from the first table of the plan. A VLAN is written `.20` in the row of
    `192.168.2.0/24`: the third octet of another /24 of 192.168.0.0/16."""
    out = {}
    for cells in table_cells(section("## Existing networks").split("### ")[0]):
        for token in re.findall(r"`([^`]+)`", cells[0]):
            if CIDR.fullmatch(token):
                out[ipaddress.ip_network(token)] = "docs/network-plan.md, Existing networks"
            elif re.fullmatch(r"\.\d{1,3}", token):
                out[ipaddress.ip_network(f"192.168.{token[1:]}.0/24")] = "docs/network-plan.md, a UniFi VLAN"
    return out


def cluster_networks():
    out = {}
    for heading in ("## Kubernetes cluster networks",):
        for cells in table_cells(section(heading).split("### ")[0]):
            for token in CIDR.findall(cells[0]):
                kind = "pod" if "Pod" in cells[1] else "service" if "Service" in cells[1] else None
                if kind is None:
                    raise AssertionError(f"a cluster network of an unknown kind: {cells}")
                out.setdefault(kind, set()).add(ipaddress.ip_network(token))
    return out


def inventory_networks():
    out = {ipaddress.ip_network(INVENTORY["all"]["vars"]["lan_cidr"]): "inventory lan_cidr"}

    def walk(node):
        for name, host in (node.get("hosts") or {}).items():
            for key in ("ansible_host", "storage_ip", "qnap_peer_ip"):
                value = (host or {}).get(key)
                if isinstance(value, str) and re.fullmatch(r"\d+(\.\d+){3}", value):
                    # a storage link is a /24 on every host that has one (storage_prefix of pve_nodes)
                    net = f"{value}/24" if key != "ansible_host" else f"{value}/32"
                    out[ipaddress.ip_network(net, strict=False)] = f"inventory {name}.{key}"
        for child in (node.get("children") or {}).values():
            walk(child or {})

    walk(INVENTORY["all"])
    out[ipaddress.ip_network(INVENTORY["all"]["vars"]["storage_service_ip"] + "/32")] = "the NAS service address"
    return out


def docker_pools():
    out = {}
    for path in ("ansible/roles/relay_agent_vm/defaults/main.yml", "ansible/roles/dev_worker/defaults/main.yml"):
        doc = agent_pins.load_yaml(ROOT / path)
        for key, value in doc.items():
            if key.endswith("_docker_address_pools"):
                for pool in value or []:
                    out[ipaddress.ip_network(pool["base"])] = f"{path} {key}"
    return out


def agent_networks():
    return {node: ipaddress.ip_network(row["cidr"]) for node, row in VNETS["hosts"].items()}


class TheAllocation(unittest.TestCase):
    def test_every_host_has_one_private_24_and_they_are_disjoint(self):
        nets = agent_networks()
        self.assertEqual(sorted(nets), agent_pins.pve_nodes(INVENTORY))
        for node, net in nets.items():
            self.assertEqual(net.prefixlen, 24, node)
            self.assertTrue(net.is_private, node)
        ordered = sorted(nets.values())
        for one, two in zip(ordered, ordered[1:]):
            self.assertFalse(one.overlaps(two), (one, two))

    def test_the_registry_and_the_list_say_the_same(self):
        rows = {}
        for cells in table_cells(section(SECTION)):
            match = re.fullmatch(r"Relay agent VNet on `(ai-node\d)`", cells[1])
            if match:
                rows[match.group(1)] = [re.findall(r"`([^`]+)`", cell) for cell in cells]
        self.assertEqual(sorted(rows), sorted(VNETS["hosts"]))
        for node, row in VNETS["hosts"].items():
            cells = rows[node]
            self.assertEqual(cells[0], [row["cidr"]], node)
            self.assertEqual(cells[2], [row["zone"], row["vnet"]], node)
            self.assertEqual(cells[3], [row["gateway"]], node)
            self.assertEqual(cells[4], [row["dhcp_start"], row["dhcp_end"]], node)

    def states(self):
        """{node: the State cell of its row in the registry}"""
        out = {}
        for cells in table_cells(section(SECTION)):
            match = re.fullmatch(r"Relay agent VNet on `(ai-node\d)`", cells[1])
            if match:
                out[match.group(1)] = cells[5]
        return out

    def test_node3_is_allocated_the_others_reserved_and_the_check_is_cited(self):
        self.assertEqual("10.66.1.0/24", VNETS["hosts"]["ai-node3"]["cidr"])
        states = self.states()
        self.assertRegex(states["ai-node3"], r"^ALLOCATED 2026-12-25\b")
        for node in ("ai-node1", "ai-node2"):
            self.assertRegex(states[node], r"^reserved\b", node)
        text = section(SECTION)
        for source in ("UniFi, a full controller snapshot of 2026-12-25", "`ailab` (`main`) and `cloudlab`",
                       "All seven Proxmox hosts"):
            self.assertIn(source, text)

    def not_allocated(self, hosts):
        states = self.states()
        return [node for node, row in hosts.items() if row["apply"] and not states[node].startswith("ALLOCATED")]

    def test_only_an_allocated_subnet_may_be_applied(self):
        self.assertEqual([], self.not_allocated(VNETS["hosts"]))
        # ... and the rule finds one: a reserved /24 that somebody switches on.
        switched = {node: {**row, "apply": True} for node, row in VNETS["hosts"].items()}
        self.assertEqual(["ai-node1", "ai-node2"], sorted(self.not_allocated(switched)))

    def test_the_heading_names_every_subnet_and_no_other(self):
        heading = section(SECTION).splitlines()[0]
        self.assertEqual(sorted(CIDR.findall(heading)), sorted(row["cidr"] for row in VNETS["hosts"].values()))

    def test_no_other_section_of_the_registry_uses_one(self):
        rest = PLAN.replace(section(SECTION), "")
        for token in CIDR.findall(rest):
            other = ipaddress.ip_network(token, strict=False)
            if other.prefixlen == 0:
                continue
            for node, net in agent_networks().items():
                self.assertFalse(net.overlaps(other), f"{node}: {net} overlaps {token} elsewhere in the plan")

    def test_the_list_is_complete(self):
        self.assertEqual(relay_agent_sdn.load(complete=True), VNETS)

    def test_the_pin_table_takes_the_gateways_from_the_list(self):
        table = agent_pins.load(complete=True)
        self.assertEqual({row["node"]: row["address"] for row in table["pins"] if row["kind"] == "vnet-gateway"},
                         {node: row["gateway"] for node, row in VNETS["hosts"].items()})


class NoOverlap(unittest.TestCase):
    def refuse_overlap(self, others):
        for node, net in agent_networks().items():
            for other, why in others.items():
                self.assertFalse(net.overlaps(other), f"{node}: {net} overlaps {other} ({why})")

    def test_the_lan_and_the_vlans(self):
        nets = lan_networks()
        # The parser must have read the table, or the check below is empty.
        self.assertIn(ipaddress.ip_network("192.168.0.0/23"), nets)
        self.assertGreaterEqual(len(nets), 9, nets)
        self.refuse_overlap(nets)

    def test_the_inventory(self):
        nets = inventory_networks()
        self.assertIn(ipaddress.ip_network("10.55.0.0/24"), nets)
        self.assertIn(ipaddress.ip_network("10.55.1.0/24"), nets)
        self.refuse_overlap(nets)

    def test_the_list_every_reader_refuses_and_the_docker_pool_in_it(self):
        denied = {ipaddress.ip_network(cidr): why for cidr, why in agent_pins.DENIED_NETWORKS.items()}
        self.assertIn(ipaddress.ip_network("10.251.0.0/16"), denied)
        self.refuse_overlap(denied)

    def test_the_pod_cidr_of_the_edge_registry(self):
        registry = agent_pins.load_yaml(ROOT / "kubernetes/edge/hostnames.yaml")
        pods = {ipaddress.ip_network(value): "hostnames.yaml cluster_sources" for value in registry["cluster_sources"]}
        self.assertEqual(set(pods), cluster_networks()["pod"])
        self.refuse_overlap(pods)

    def test_the_service_cidr_the_cluster_s_releases_use(self):
        text = (ROOT / "kubernetes/apps/apps/gitea/gitea.yaml").read_text(encoding="utf-8")
        allowed = re.search(r'^\s*ALLOWED_HOST_LIST:\s*"([^"]+)"', text, re.M).group(1)
        # The list's LAN entries are webhook receivers: inside Home's /23 or a network of the plan (the
        # reviewers on the Lab VLAN since C1). Every other entry is the service CIDR.
        lans = lan_networks()
        services = {ipaddress.ip_network(part.strip()) for part in allowed.split(",")}
        services = {net: "gitea.yaml ALLOWED_HOST_LIST" for net in services
                    if not any(net.subnet_of(lan) for lan in lans)}
        self.assertEqual(set(services), cluster_networks()["service"])
        self.refuse_overlap(services)

    def test_a_cidr_the_talos_configuration_ever_names(self):
        # Talos defaults apply today: no file under kubernetes/infra names a pod or service subnet. One that does
        # is read here, from the lines that follow the key.
        named = {}
        for path in sorted((ROOT / "kubernetes/infra").rglob("*")):
            if path.suffix not in (".tf", ".tftpl", ".yaml", ".yml") or ".terraform" in path.parts:
                continue
            lines = path.read_text(encoding="utf-8").splitlines()
            for index, line in enumerate(lines):
                if re.search(r"\b(podSubnets|serviceSubnets|clusterPoolIPv4PodCIDRList|ipv4NativeRoutingCIDR)\b", line):
                    for token in CIDR.findall("\n".join(lines[index:index + 6])):
                        named[ipaddress.ip_network(token, strict=False)] = f"{path.name}:{index + 1}"
        self.refuse_overlap(named)

    def test_the_docker_pools(self):
        pools = docker_pools()
        self.assertIn(ipaddress.ip_network("10.251.0.0/16"), pools)
        self.refuse_overlap(pools)

    def test_the_operators_constraint_is_in_the_avoid_list_every_reader_uses(self):
        # The same networks must be refused by scripts/relay_agent_sdn.py, not only by this test.
        denied = [ipaddress.ip_network(cidr) for cidr in agent_pins.DENIED_NETWORKS]
        for net in (*cluster_networks()["pod"], *cluster_networks()["service"], *docker_pools(), *lan_networks()):
            self.assertTrue(any(net.subnet_of(other) for other in denied), f"{net} is not in DENIED_NETWORKS")

    def test_an_overlap_would_be_found(self):
        with self.assertRaises(AssertionError):
            self.refuse_overlap({ipaddress.ip_network("10.66.0.0/16"): "a network somebody adds"})


if __name__ == "__main__":
    unittest.main()
