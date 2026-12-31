#!/usr/bin/env python3
"""The estate pin table for Relay agent VMs: loader, validator and the two views its readers need.

Stage S20a of the VM-per-agent provider plan (relay repository, docs/plans/2026-12-25-vm-provider/plan.md,
section A5). The table is kubernetes/infra/relay-agent-identity/agent-pins.yaml; the runbook is docs/runbooks/relay-agent-vm-pins.md.

    python scripts/edge/agent_pins.py check              # the committed table is well formed (nulls allowed); one more line
                                                         # while the edge has moved and the hosts' packet table has not
    python scripts/edge/agent_pins.py check --complete   # ... and every VNet gateway address is set
    python scripts/edge/agent_pins.py show               # the table, one row per line

This script reads four committed files (the table, kubernetes/edge/hostnames.yaml, inventory/hosts.yml and the
VNet list kubernetes/infra/relay-agent-sdn/vnets.yaml) and nothing else. It opens no connection and reads no
credential.

A VNet GATEWAY ADDRESS IS TYPED ONCE, in vnets.yaml. In the table the `address` of a `vnet-gateway` row is null,
and `load()` fills it from that host's `gateway` there; an address typed in the table as well is refused.

Readers must not parse the YAML themselves. They call `load()` (which validates and raises) and then:
  * `agent_hosts(table)`            S20d: the edge host ids that get `agent_access: true`;
  * `group_allows(table, node)`     S21b: the estate allows of the `relay-agent-egress` group for one host, as
                                    (address, proto, port) with no duplicates. DHCP is not among them: the VM-level
                                    `dhcp` option admits it (plan A5, policy content 3).
Both refuse a table with an unset gateway address unless the caller says the reader does not need it.

What the validator refuses (the S20a success measure, and the reason for each constant below):
  * a row that is a control-plane, Kubernetes node, NAS or hypervisor address, or on the S25a negative list;
  * a row that names OpenBao, in any field, or one of its ports;
  * an `edge_vip` that is not the registry's `vip`, nor the same last number in the other network of the edge's move
    (`places`): the hosts' packet table has this address, so it changes only with a host release;
  * an `edge` row whose address is not the edge VIP, whose service is not exactly tcp/443, or whose host is not
    a public, natively authenticated, non-gated, published, lan_dns host of the edge registry;
  * an `edge` host set other than AGENT_EDGE_HOSTS;
  * a `vnet-gateway` row with anything but DNS (udp+tcp 53) and DHCP (udp 67), or with an address inside a
    network the plan tells the operator to avoid;
  * an unknown key, kind, tier or service: the schema is closed.
"""
from __future__ import annotations

import argparse
import ipaddress
import pathlib
import re
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
TABLE = ROOT / "kubernetes/infra/relay-agent-identity/agent-pins.yaml"
REGISTRY = ROOT / "kubernetes/edge/hostnames.yaml"
INVENTORY = ROOT / "inventory/hosts.yml"
VNETS = ROOT / "kubernetes/infra/relay-agent-sdn/vnets.yaml"
HOST_FACTS = ROOT / "kubernetes/infra/relay-agent-identity/host-facts.yaml"


def load_yaml(path: pathlib.Path):
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


# The networks `Home` and `Infra` (docs/network-plan.md). The Proxmox hosts, the nodes of the cluster and the edge go from one to
# the other, one after the other, and each keeps its last number.
HOME, INFRA = "192.168.0", "192.168.2"


def places(address: str) -> list[str]:
    """The address, and the one with the same last number in the other of the two networks. One of neither stands alone."""
    network, _, number = address.rpartition(".")
    return [f"{place}.{number}" for place in (HOME, INFRA)] if network in (HOME, INFRA) else [address]


# The edge hosts of the agent tier (plan A5 "Edge trust under SNAT", S20a success measure: "The table lists
# relay, git and router and no other edge host"). Adding one is an owner decision (OA3; O17 for a forge gateway):
# change this set and the table in the same pull request.
AGENT_EDGE_HOSTS = frozenset({"relay", "git", "router"})

# The exact services of each kind: (name, proto, port, via). Anything else on a row is refused, which is what
# makes "the VIP on every port but 443" and "the gateway on every port but 53 and DHCP" (S25a) unpinnable.
EDGE_SERVICES = frozenset({("https", "tcp", 443, "security-group-rule")})
GATEWAY_SERVICES = frozenset({
    ("dns", "udp", 53, "security-group-rule"),
    ("dns", "tcp", 53, "security-group-rule"),
    ("dhcp", "udp", 67, "vm-dhcp-option"),
})

# Addresses that are never a pin, each with why. Sources: plan S25a "Negative" and S20a's success measure;
# the owners of the addresses are in docs/network-plan.md and inventory/hosts.yml. The test also reads the live
# registry and inventory, so an address added there later is refused without an edit here.
DENIED_ADDRESSES = {
    "192.168.0.1": "the LAN gateway (UXG)",
    "192.168.0.2": "hypervisor ai-node1",
    "192.168.0.3": "hypervisor ai-node2",
    "192.168.0.4": "hypervisor ai-node3",
    "192.168.0.20": "cloudlab host cloud1",
    "192.168.0.21": "cloudlab host cloud2",
    "192.168.0.22": "cloudlab host cloud3",
    "192.168.0.36": "the registry LXC",
    "192.168.2.36": "the registry LXC in the network Infra",
    "192.168.0.40": "the Kubernetes API VIP",
    "192.168.0.41": "control plane talos-cp1",
    "192.168.0.42": "control plane talos-cp2",
    "192.168.0.43": "control plane talos-cp3",
    "192.168.0.47": "Kubernetes node agent-node-1",
    "192.168.0.48": "Kubernetes node agent-node-2",
    "192.168.0.49": "Kubernetes node agent-node-3",
    "192.168.0.52": "Kubernetes node relay-worker-1",
    "192.168.1.225": "the NAS (QNAP ai-storage)",
    "192.168.1.152": "the UniFi Cloud Key",
    "10.55.0.1": "ai-node1 storage link",
    "10.55.0.2": "ai-node2 storage link",
    "10.55.1.9": "ai-node3 storage link",
    "10.55.0.254": "the NAS NFS service address",
    "10.55.1.254": "the NAS, ai-node3 link",
    "10.96.0.1": "the Kubernetes API service address",
    "10.96.0.10": "cluster DNS",
    "100.64.0.1": "CGNAT",
    "169.254.169.254": "the metadata address",
}

# Networks no pin may sit in. For a `vnet-gateway` row this is the plan's avoid list for the three /24s (A5
# "Position") plus the rest of the hard-deny set that is not RFC 1918 anyway. The edge VIP is the single
# exception, and only for an `edge` row.
DENIED_NETWORKS = {
    "192.168.0.0/23": "UniFi network Home (the lab LAN)",
    "192.168.2.0/24": "UniFi VLAN Infra (named Lab until 2026-12-29)",
    "192.168.3.0/24": "UniFi network Lab (VLAN 3): the untrusted guests, from C1 (2026-12-29)",
    "192.168.20.0/24": "UniFi VLAN Smarthome",
    "192.168.25.0/24": "UniFi VLAN Automation",
    "192.168.30.0/24": "UniFi VLAN Appliances",
    "192.168.40.0/24": "UniFi VLAN Cameras",
    "192.168.50.0/24": "UniFi VLAN Trusted",
    "192.168.60.0/24": "UniFi VLAN Guest",
    "192.168.99.0/24": "UniFi VLAN Mgmt",
    "10.244.0.0/16": "the pod CIDR",
    "10.96.0.0/12": "the service CIDR",
    "10.55.0.0/23": "the storage links to the NAS",
    "10.251.0.0/16": "the Docker pool inside agent VMs",
    "0.0.0.0/8": "this network",
    "100.64.0.0/10": "CGNAT",
    "127.0.0.0/8": "loopback",
    "169.254.0.0/16": "link local and metadata",
    "192.0.0.0/24": "IETF protocol assignments",
    "198.18.0.0/15": "benchmarking",
    "224.0.0.0/4": "multicast",
    "240.0.0.0/4": "reserved",
}



def _reported_links() -> dict[str, str]:
    facts = load_yaml(HOST_FACTS)
    out = {}
    for key, name in (("migration_networks", "migration network"), ("corosync_link_networks", "corosync ring")):
        if not isinstance(facts[key], list):  # an empty text would read as "no networks"
            raise ValueError(f"{HOST_FACTS.name}: {key} must be a list of networks")
        out.update({net: f"{name}, reported by the hosts" for net in facts[key]})
    return out


# More networks an agent /24 must avoid, each with its name: the cluster's own links. Nobody copies them here. The
# owner bootstrap reads them on the host and a pull request of the automation commits them to host-facts.yaml
# (docs/runbooks/relay-agent-automation.md, "Host facts"). Until then this is empty, and no /24 is used unchecked: the
# preflight of the same bootstrap compares every ring, address and route of the hosts with the three /24s
# (scripts/relay_agent_bootstrap_lib.py, `network_problems`) BEFORE the first Proxmox token exists, and without that
# token nothing can create a VNet.
S21A_LINK_NETWORKS: dict[str, str] = _reported_links()

RFC1918 = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))

# OpenBao is not a pin (plan A5 "Estate pins"; decisions O6 and O11 removed). Its API port and its LAN NodePort.
OPENBAO_PORTS = frozenset({8200, 30820})
_OPENBAO_WORD = re.compile(r"openbao|\bbao\b|\bvault\b", re.IGNORECASE)

TOP_KEYS = {"version", "edge_vip", "pins"}
COMMON_KEYS = {"id", "kind", "endpoint", "address", "edge_tier", "services"}
KIND_KEYS = {"vnet-gateway": COMMON_KEYS | {"node"}, "edge": COMMON_KEYS | {"host"}}
SERVICE_KEYS = {"name", "proto", "port", "via"}
_ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")


class PinTableError(Exception):
    """The table breaks a rule. `errors` holds every finding, not only the first."""

    def __init__(self, errors):
        super().__init__("agent pin table: " + "; ".join(errors))
        self.errors = list(errors)


def pve_nodes(inventory: dict) -> list[str]:
    """The Proxmox host names, from inventory/hosts.yml (`pve_nodes`)."""
    return sorted(inventory["all"]["children"]["pve_nodes"]["hosts"])


def _ipv4(value, where, errors):
    """A bare IPv4 host address as a string, or None with an error. No CIDR, no IPv6, no name."""
    if not isinstance(value, str):
        errors.append(f"{where}: address must be a string, got {type(value).__name__}")
        return None
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        errors.append(f"{where}: {value!r} is not a host address (no prefix, no name)")
        return None
    if addr.version != 4:
        errors.append(f"{where}: {value} is IPv6; every pin is IPv4 (agents have no IPv6, plan A5)")
        return None
    if str(addr) != value:
        errors.append(f"{where}: {value!r} is not in canonical form ({addr})")
        return None
    return addr


def denied_reason(addr: ipaddress.IPv4Address, *, extra_addresses=None, allow=None) -> str | None:
    """Why `addr` may not be a pin, or None. `allow` is the one address exempt from the network list (the VIP)."""
    named = dict(DENIED_ADDRESSES)
    named.update(extra_addresses or {})
    if str(addr) in named:
        return named[str(addr)]
    if allow is not None and addr == allow:
        return None
    for net, why in {**DENIED_NETWORKS, **S21A_LINK_NETWORKS}.items():
        if addr in ipaddress.ip_network(net):
            return f"inside {net} ({why})"
    return None


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _strings(k)
            yield from _strings(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _strings(v)


def _services(row, where, errors):
    out = []
    services = row.get("services")
    if not isinstance(services, list) or not services:
        errors.append(f"{where}: services must be a non-empty list")
        return None
    for i, svc in enumerate(services):
        if not isinstance(svc, dict) or set(svc) != SERVICE_KEYS:
            errors.append(f"{where}.services[{i}]: keys must be exactly {sorted(SERVICE_KEYS)}")
            return None
        port = svc["port"]
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            errors.append(f"{where}.services[{i}]: port {port!r} is not an integer port (no range, no list)")
            return None
        if port in OPENBAO_PORTS:
            errors.append(f"{where}.services[{i}]: port {port} is OpenBao's; OpenBao is not a pin")
        out.append((svc["name"], svc["proto"], port, svc["via"]))
    if len(set(out)) != len(out):
        errors.append(f"{where}: a service is listed twice")
    return out


def validate(table, registry, nodes, *, complete=False, extra_denied=None) -> list[str]:
    """Every rule the table breaks, as text. Empty means the table is good.

    registry      the parsed kubernetes/edge/hostnames.yaml
    nodes         the Proxmox host names (pve_nodes)
    complete      also refuse an unset VNet gateway address
    extra_denied  {address: why}: more addresses that are never a pin (the test passes the ones it reads
                  from the registry and the inventory)
    """
    errors: list[str] = []
    if not isinstance(table, dict):
        return ["the table must be a mapping"]
    for key in sorted(set(table) - TOP_KEYS):
        errors.append(f"unknown key {key!r}")
    for key in sorted(TOP_KEYS - set(table)):
        errors.append(f"missing key {key!r}")
    if errors:
        return errors
    if table["version"] != 1:
        errors.append(f"version {table['version']!r}: this reader knows version 1")

    vip = _ipv4(table["edge_vip"], "edge_vip", errors)
    reg_vip = registry.get("vip")
    if vip is not None:
        # The registry's address moves with the LAN's DNS. This one is in the packet table of the hosts, which compare it by its hash,
        # so it follows with the host release that brings the new table.
        if str(vip) not in places(str(reg_vip)):
            errors.append(f"edge_vip {vip} is not the registry's vip ({reg_vip}), nor its address in the other network of its move")
        why = denied_reason(vip, extra_addresses=extra_denied, allow=vip)
        if why:
            errors.append(f"edge_vip {vip} is denied: {why}")

    pins = table["pins"]
    if not isinstance(pins, list) or not pins:
        return errors + ["pins must be a non-empty list"]

    for word in _strings(table):
        if _OPENBAO_WORD.search(word):
            errors.append(f"the table names OpenBao ({word!r}); no agent VM reaches OpenBao, so it is not a pin")

    seen_ids, edge_hosts, gateway_nodes, gateway_addrs = set(), [], [], {}
    reg_hosts = registry.get("hosts") or {}
    for i, row in enumerate(pins):
        where = f"pins[{i}]"
        if not isinstance(row, dict):
            errors.append(f"{where}: must be a mapping")
            continue
        kind = row.get("kind")
        if kind not in KIND_KEYS:
            errors.append(f"{where}: kind {kind!r} is not one of {sorted(KIND_KEYS)}")
            continue
        rid = row.get("id")
        where = f"pins[{i}] ({rid})"
        unknown, missing = set(row) - KIND_KEYS[kind], KIND_KEYS[kind] - set(row)
        for key in sorted(unknown):
            errors.append(f"{where}: unknown key {key!r}")
        for key in sorted(missing):
            errors.append(f"{where}: missing key {key!r}")
        if unknown or missing:
            continue
        if not isinstance(rid, str) or not _ID.match(rid):
            errors.append(f"{where}: id must match {_ID.pattern}")
        elif rid in seen_ids:
            errors.append(f"{where}: duplicate id")
        seen_ids.add(rid)
        if not isinstance(row["endpoint"], str) or not row["endpoint"].strip():
            errors.append(f"{where}: endpoint must say what the row is")
        services = _services(row, where, errors)

        if kind == "edge":
            host = row["host"]
            edge_hosts.append(host)
            if row["edge_tier"] != "agent":
                errors.append(f"{where}: an edge row's edge_tier is 'agent', not {row['edge_tier']!r}")
            if services is not None and set(services) != EDGE_SERVICES:
                errors.append(f"{where}: an edge row is tcp/443 only, got {sorted(services)}")
            addr = _ipv4(row["address"], where, errors)
            if addr is not None and vip is not None and addr != vip:
                why = denied_reason(addr, extra_addresses=extra_denied) or "it is not the edge VIP"
                errors.append(f"{where}: address {addr} refused: {why}; an edge row is the edge VIP {vip}")
            entry = reg_hosts.get(host)
            if not isinstance(entry, dict):
                errors.append(f"{where}: host {host!r} is not in the edge registry")
                continue
            if entry.get("exposure") != "public":
                errors.append(f"{where}: host {host} is not public (a private host is admin tier only)")
            if entry.get("auth") != "native":
                errors.append(f"{where}: host {host} has auth {entry.get('auth')!r}; the agent tier needs native")
            if entry.get("access_gated") is not False:
                errors.append(f"{where}: host {host} is Access-gated")
            if entry.get("publish", True) is not True:
                errors.append(f"{where}: host {host} is publish: false")
            if entry.get("restricted_paths"):
                errors.append(f"{where}: host {host} has restricted_paths (admin tier)")
            if entry.get("lan_dns") is not True:
                errors.append(f"{where}: host {host} has no lan_dns record, so the VNet gateway cannot resolve it "
                              "to the VIP")
        else:
            node = row["node"]
            gateway_nodes.append(node)
            if node not in nodes:
                errors.append(f"{where}: node {node!r} is not a Proxmox host ({', '.join(nodes)})")
            if row["edge_tier"] != "none":
                errors.append(f"{where}: a vnet-gateway row's edge_tier is 'none', not {row['edge_tier']!r}")
            if services is not None and set(services) != GATEWAY_SERVICES:
                errors.append(f"{where}: a vnet-gateway row is DNS (udp and tcp 53) and DHCP (udp 67) only, got "
                              f"{sorted(services)}")
            if row["address"] is None:
                if complete:
                    errors.append(f"{where}: address is not set (the gateway of {node} in "
                                  "kubernetes/infra/relay-agent-sdn/vnets.yaml); refused by --complete")
                continue
            addr = _ipv4(row["address"], where, errors)
            if addr is None:
                continue
            why = denied_reason(addr, extra_addresses=extra_denied)
            if why:
                errors.append(f"{where}: address {addr} refused: {why}")
            elif not any(addr in net for net in RFC1918):
                errors.append(f"{where}: address {addr} is not RFC 1918; a VNet gateway is a private address")
            elif addr.packed[3] in (0, 255):
                errors.append(f"{where}: address {addr} is the network or broadcast address of its /24")
            if str(addr) in gateway_addrs:
                errors.append(f"{where}: address {addr} is also the gateway of {gateway_addrs[str(addr)]}; each "
                              "host has its own VNet and /24")
            gateway_addrs[str(addr)] = node
            if vip is not None and addr == vip:
                errors.append(f"{where}: the edge VIP is not a VNet gateway")

    for host in sorted({h for h in edge_hosts if edge_hosts.count(h) > 1}, key=str):
        errors.append(f"edge host {host!r} has more than one row")
    if set(edge_hosts) != AGENT_EDGE_HOSTS:
        errors.append(f"the edge rows must be exactly {sorted(AGENT_EDGE_HOSTS)}, got {sorted(map(str, edge_hosts))}")
    for node in sorted({n for n in gateway_nodes if gateway_nodes.count(n) > 1}, key=str):
        errors.append(f"node {node!r} has more than one vnet-gateway row")
    if set(gateway_nodes) != set(nodes):
        errors.append(f"there must be one vnet-gateway row per Proxmox host ({', '.join(nodes)}), got "
                      f"{sorted(map(str, gateway_nodes))}")
    nets = [ipaddress.ip_network(f"{a}/24", strict=False) for a in gateway_addrs]
    if len(set(nets)) != len(nets):
        errors.append("two VNet gateways share one /24; each host has its own")

    # Once S20d has landed: the hosts the edge admits to the agent tier are the hosts of this table, both ways.
    flagged = {h for h, e in reg_hosts.items() if isinstance(e, dict) and e.get("agent_access") is True}
    if flagged and flagged != set(edge_hosts):
        errors.append(f"hostnames.yaml marks {sorted(flagged)} agent_access: true but the table's edge rows are "
                      f"{sorted(map(str, edge_hosts))}")
    return errors


def fill_gateways(table, vnets) -> list[str]:
    """Write each `vnet-gateway` row's address from that host's `gateway` in vnets.yaml, in place. Returns what
    is wrong: an address typed in the table too would be the same value in two files."""
    errors = []
    hosts = vnets.get("hosts") if isinstance(vnets, dict) else None
    hosts = hosts if isinstance(hosts, dict) else {}
    pins = table.get("pins") if isinstance(table, dict) else None
    for row in pins if isinstance(pins, list) else []:
        if not isinstance(row, dict) or row.get("kind") != "vnet-gateway" or "address" not in row:
            continue
        if row["address"] is not None:
            errors.append(f"{row.get('id')}: the gateway address is typed once, in "
                          "kubernetes/infra/relay-agent-sdn/vnets.yaml; keep null here")
            continue
        host = hosts.get(row.get("node"))
        row["address"] = host.get("gateway") if isinstance(host, dict) else None
    return errors


def load_both(*, complete=False, table_path=TABLE, registry_path=REGISTRY, inventory_path=INVENTORY,
              vnets_path=VNETS) -> tuple[dict, dict]:
    """The validated table, with the gateway addresses of vnets.yaml, and the edge registry that it was validated against. Raises
    PinTableError listing every broken rule."""
    table, registry = load_yaml(table_path), load_yaml(registry_path)
    errors = fill_gateways(table, load_yaml(vnets_path))
    errors += validate(table, registry, pve_nodes(load_yaml(inventory_path)), complete=complete)
    if errors:
        raise PinTableError(errors)
    return table, registry


def load(**where) -> dict:
    """The table alone, which is what every reader needs (`load_both`)."""
    return load_both(**where)[0]


def edge_moves(table, registry) -> str | None:
    """What `check` says while the pinned address of the edge is not the one that the LAN's DNS gives, or None when it is. Both are
    right in that time (`validate`), so it is a line and no error."""
    pinned, vip = table["edge_vip"], registry.get("vip")
    if pinned == vip:
        return None
    return (f"the edge moves: edge_vip is {pinned}, and the registry's vip is {vip}. The packet table of the Proxmox hosts lets agent VMs "
            "through to the first only, and the LAN's DNS gives the second, so none of them reaches the edge. The host release that brings "
            "both to one address ends this. Until then nobody else gets the first (docs/runbooks/relay-agent-vm-pins.md)")


def agent_hosts(table) -> list[str]:
    """S20d: the edge host ids admitted to the agent tier, sorted. Needs no gateway address."""
    return sorted(row["host"] for row in table["pins"] if row["kind"] == "edge")


def group_allows(table, node) -> list[tuple[str, str, int]]:
    """S21b: the estate allows for agent VMs on `node`, as (address, proto, port), in the order of plan A5:
    the edge pin (policy content 2), then DNS to that node's VNet gateway (3). Duplicates removed. DHCP is
    left out: the VM `dhcp` option admits it. Raises if the node's gateway address is not set."""
    out: list[tuple[str, str, int]] = []
    edge = [r for r in table["pins"] if r["kind"] == "edge"]
    gateways = [r for r in table["pins"] if r["kind"] == "vnet-gateway" and r["node"] == node]
    if len(gateways) != 1:
        raise PinTableError([f"node {node!r} has {len(gateways)} vnet-gateway rows, expected 1"])
    if gateways[0]["address"] is None:
        raise PinTableError([f"the VNet gateway address of {node} is not set (vnets.yaml holds it)"])
    for row in edge + gateways:
        for svc in row["services"]:
            if svc["via"] != "security-group-rule":
                continue
            allow = (row["address"], svc["proto"], svc["port"])
            if allow not in out:
                out.append(allow)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    check = sub.add_parser("check", help="validate the committed table")
    check.add_argument("--complete", action="store_true",
                       help="also refuse an unset VNet gateway address (what S21b and D14 need)")
    sub.add_parser("show", help="print the table, one row per line")
    args = ap.parse_args(argv)
    try:
        table, registry = load_both(complete=getattr(args, "complete", False))
    except PinTableError as exc:
        for line in exc.errors:
            print(f"REFUSED: {line}", file=sys.stderr)
        return 1
    if args.cmd == "show":
        for row in table["pins"]:
            who = row.get("host") or row.get("node")
            ports = ",".join(f"{s['proto']}/{s['port']}" for s in row["services"])
            print(f"{row['kind']:<13} {who:<9} {row['address'] or 'UNSET':<15} {ports:<22} tier={row['edge_tier']}")
        return 0
    unset = [r["node"] for r in table["pins"] if r["kind"] == "vnet-gateway" and r["address"] is None]
    print(f"agent pin table OK: {len(table['pins'])} rows; edge hosts {', '.join(agent_hosts(table))}; "
          + (f"VNet gateway address UNSET for {', '.join(unset)} (vnets.yaml holds them)" if unset
             else "every VNet gateway address set"))
    moves = edge_moves(table, registry)
    if moves:
        print(moves)
    return 0


if __name__ == "__main__":
    sys.exit(main())
