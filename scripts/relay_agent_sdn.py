#!/usr/bin/env python3
"""The agent VNet list of the Relay agent VMs (stage S20b of the relay VM-per-agent provider plan).

Reads kubernetes/infra/relay-agent-sdn/vnets.yaml: one Proxmox SDN Simple zone, one VNet and one /24 per Proxmox
host. The OpenTofu module beside that file creates what it names; this script is what refuses a bad file, in CI
and before a plan. It talks to nothing: no network, no credential, no Proxmox.

    python scripts/relay_agent_sdn.py check               # the committed file; nulls are "not chosen yet"
    python scripts/relay_agent_sdn.py check --complete    # also: no null, and the avoid list is complete
    python scripts/relay_agent_sdn.py subnets --complete  # JSON for the host outer filter (S20e)

The networks a /24 must avoid are not repeated here. They are DENIED_NETWORKS and S21A_LINK_NETWORKS in
scripts/edge/agent_pins.py (plan A5 "Position"; the second is filled from the S21a inventory), so the pin table
and this list can never disagree about them. Each `gateway` must also equal that host's `vnet-gateway` row in
kubernetes/edge/agent-pins.yaml once either is set.

Exit status: 0 good, 1 the file breaks a rule, 2 a file could not be read.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "edge"))
import agent_pins  # noqa: E402

VNETS = ROOT / "kubernetes/infra/relay-agent-sdn/vnets.yaml"

TOP_KEYS = {"version", "hosts"}
ROW_KEYS = {"apply", "zone", "vnet", "cidr", "gateway", "dhcp_start", "dhcp_end"}
VALUE_KEYS = ("zone", "vnet", "cidr", "gateway", "dhcp_start", "dhcp_end")

# Proxmox allows an SDN id of up to 8 characters. The S20c role enforces this same pattern on the zone id.
ID = re.compile(r"^[a-z][a-z0-9]{0,7}$")

# A VNet id becomes a bridge on the host. These prefixes belong to interfaces the host or Proxmox already
# makes; a VNet named like one would be read as that interface by every tool and every person.
RESERVED_PREFIXES = ("vmbr", "fwbr", "fwpr", "fwln", "tap", "veth", "bond", "eth", "en", "lo", "thunderbolt", "tbt")

PREFIX = 24
RFC1918 = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


class VnetError(ValueError):
    """The file breaks a rule. `errors` holds every finding, not only the first."""

    def __init__(self, errors):
        super().__init__("agent VNet list: " + "; ".join(errors))
        self.errors = list(errors)


def _address(value, where, errors):
    """A bare IPv4 address, or None with an error. No prefix, no IPv6, no name."""
    if not isinstance(value, str):
        errors.append(f"{where}: must be a string, got {type(value).__name__}")
        return None
    try:
        return ipaddress.IPv4Address(value)
    except ValueError:
        errors.append(f"{where}: {value!r} is not an IPv4 address (no IPv6 on an agent VNet: plan A5)")
        return None


def _network(value, where, errors):
    if not isinstance(value, str):
        errors.append(f"{where}: must be a string, got {type(value).__name__}")
        return None
    try:
        net = ipaddress.IPv4Network(value, strict=True)
    except ValueError:
        errors.append(f"{where}: {value!r} is not an IPv4 network written as its network address")
        return None
    if net.prefixlen != PREFIX:
        errors.append(f"{where}: {value} is a /{net.prefixlen}; the plan fixes one /{PREFIX} per host")
        return None
    return net


def avoid_networks(link_networks=None) -> dict[str, str]:
    """Every network an agent /24 must not overlap: the plan's list and the S21a link networks."""
    links = agent_pins.S21A_LINK_NETWORKS if link_networks is None else link_networks
    out = dict(agent_pins.DENIED_NETWORKS)
    for cidr, why in links.items():
        out[cidr] = f"S21a link network: {why}"
    return out


def validate(spec, nodes, *, complete=False, link_networks=None, pin_gateways=None) -> list[str]:
    """Every rule the file breaks, as text. Empty means the file is good.

    spec           the parsed vnets.yaml
    nodes          the Proxmox host names (pve_nodes of inventory/hosts.yml)
    complete       also refuse a null on any row, and an empty S21a link-network list
    link_networks  {cidr: name}; default agent_pins.S21A_LINK_NETWORKS (the tests pass their own)
    pin_gateways   {node: address or None} from kubernetes/edge/agent-pins.yaml; None skips the comparison
    """
    errors: list[str] = []
    if not isinstance(spec, dict):
        return ["the file must be a mapping"]
    for key in sorted(set(spec) - TOP_KEYS):
        errors.append(f"unknown key {key!r}")
    for key in sorted(TOP_KEYS - set(spec)):
        errors.append(f"missing key {key!r}")
    if errors:
        return errors
    if spec["version"] != 1:
        errors.append(f"version {spec['version']!r}: this reader knows version 1")

    hosts = spec["hosts"]
    if not isinstance(hosts, dict):
        return errors + ["hosts must be a mapping"]
    for node in sorted(set(hosts) - set(nodes)):
        errors.append(f"hosts.{node}: not a Proxmox host of the inventory")
    for node in sorted(set(nodes) - set(hosts)):
        errors.append(f"hosts.{node}: missing; every Proxmox host has a row")

    links = agent_pins.S21A_LINK_NETWORKS if link_networks is None else link_networks
    if complete and not links:
        errors.append(
            "S21A_LINK_NETWORKS in scripts/edge/agent_pins.py is empty: the corosync and Thunderbolt link "
            "networks of the S21a inventory are not recorded, so no /24 can be accepted yet"
        )
    avoid = {}
    for cidr, why in avoid_networks(links).items():
        try:
            avoid[ipaddress.ip_network(cidr)] = why
        except ValueError:
            errors.append(f"avoid list: {cidr!r} is not a network")

    seen_zone, seen_vnet, seen_net = {}, {}, {}
    for node in sorted(set(hosts) & set(nodes)):
        row, where = hosts[node], f"hosts.{node}"
        if not isinstance(row, dict):
            errors.append(f"{where}: must be a mapping")
            continue
        for key in sorted(set(row) - ROW_KEYS):
            errors.append(f"{where}: unknown key {key!r}")
        for key in sorted(ROW_KEYS - set(row)):
            errors.append(f"{where}: missing key {key!r}")
        if set(row) != ROW_KEYS:
            continue
        if not isinstance(row["apply"], bool):
            errors.append(f"{where}.apply: must be true or false")
        unset = [key for key in VALUE_KEYS if row[key] is None]
        if unset and (complete or row["apply"] is True):
            reason = "--complete" if complete else "apply is true"
            errors.append(f"{where}: {', '.join(unset)} not set ({reason})")

        for key, seen in (("zone", seen_zone), ("vnet", seen_vnet)):
            value = row[key]
            if value is None:
                continue
            if not isinstance(value, str) or not ID.match(value):
                errors.append(f"{where}.{key}: {value!r} is not {ID.pattern}")
                continue
            if value in seen:
                errors.append(
                    f"{where}.{key}: {value!r} is also {seen[value]}'s; every host has its own zone and VNet, "
                    "because a zone's `nodes` is the only thing that keeps a VNet off the other hosts"
                )
            seen[value] = node
        if isinstance(row["vnet"], str) and row["vnet"].startswith(RESERVED_PREFIXES):
            errors.append(f"{where}.vnet: {row['vnet']!r} looks like an interface the host already makes")
        if row["zone"] is not None and row["zone"] == row["vnet"]:
            errors.append(f"{where}: the zone and the VNet have the same id {row['zone']!r}; name them apart")

        net = None if row["cidr"] is None else _network(row["cidr"], f"{where}.cidr", errors)
        if net is not None:
            if not any(net.subnet_of(private) for private in RFC1918):
                errors.append(f"{where}.cidr: {net} is not private (RFC 1918); a public range would shadow the internet")
            for other, why in avoid.items():
                if net.overlaps(other):
                    errors.append(f"{where}.cidr: {net} overlaps {other} ({why})")
            for other, owner in seen_net.items():
                if net.overlaps(other):
                    errors.append(f"{where}.cidr: {net} overlaps {owner}'s {other}")
            seen_net[net] = node

        addresses = {}
        for key in ("gateway", "dhcp_start", "dhcp_end"):
            if row[key] is not None:
                addresses[key] = _address(row[key], f"{where}.{key}", errors)
        if net is not None:
            for key, addr in addresses.items():
                if addr is None:
                    continue
                if addr not in net:
                    errors.append(f"{where}.{key}: {addr} is outside {net}")
                elif addr in (net.network_address, net.broadcast_address):
                    errors.append(f"{where}.{key}: {addr} is the network or broadcast address of {net}")
        start, end, gateway = addresses.get("dhcp_start"), addresses.get("dhcp_end"), addresses.get("gateway")
        if (row["dhcp_start"] is None) != (row["dhcp_end"] is None):
            errors.append(f"{where}: dhcp_start and dhcp_end are set together")
        if start is not None and end is not None:
            if start > end:
                errors.append(f"{where}: dhcp_start {start} is after dhcp_end {end}")
            elif gateway is not None and start <= gateway <= end:
                errors.append(f"{where}: the DHCP range {start}-{end} holds the gateway {gateway}")

        if pin_gateways is not None and node in pin_gateways:
            pinned = pin_gateways[node]
            if pinned is not None and row["gateway"] is not None and pinned != row["gateway"]:
                errors.append(
                    f"{where}.gateway: {row['gateway']} but kubernetes/edge/agent-pins.yaml says {pinned} "
                    f"for vnet-gateway-{node}; set both in the same pull request"
                )
            if complete and row["gateway"] is not None and pinned is None:
                errors.append(f"{where}.gateway: set here, but vnet-gateway-{node} in agent-pins.yaml is still null")
    return errors


def pin_gateways(table) -> dict[str, str | None]:
    """{node: address or None} of the `vnet-gateway` rows of the pin table."""
    return {row["node"]: row["address"] for row in table["pins"] if row.get("kind") == "vnet-gateway"}


def subnets(spec) -> dict:
    """What the host outer filter (S20e) renders from: per host, the VNet bridge, the /24 and the gateway."""
    return {
        node: {key: row[key] for key in ("zone", "vnet", "cidr", "gateway")}
        for node, row in sorted(spec["hosts"].items())
    }


def load(*, complete=False, path=VNETS) -> dict:
    spec = agent_pins.load_yaml(path)
    nodes = agent_pins.pve_nodes(agent_pins.load_yaml(agent_pins.INVENTORY))
    gateways = pin_gateways(agent_pins.load_yaml(agent_pins.TABLE))
    found = validate(spec, nodes, complete=complete, pin_gateways=gateways)
    if found:
        raise VnetError(found)
    return spec


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (("check", "validate vnets.yaml"), ("subnets", "print the subnet list as JSON")):
        cmd = sub.add_parser(name, help=text)
        cmd.add_argument("--complete", action="store_true", help="refuse a null, and an empty S21a network list")
        cmd.add_argument("--file", type=pathlib.Path, default=VNETS)
    args = parser.parse_args(argv)
    try:
        spec = load(complete=args.complete, path=args.file)
    except VnetError as err:
        print("agent VNet list:", file=sys.stderr)
        for line in err.errors:
            print(f"  - {line}", file=sys.stderr)
        return 1
    except (OSError, KeyError, TypeError) as err:
        print(f"cannot read the inputs: {err!r}", file=sys.stderr)
        return 2
    if args.command == "subnets":
        json.dump(subnets(spec), sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
    else:
        state = "complete" if args.complete else "valid (nulls are 'not chosen yet')"
        applied = sorted(node for node, row in spec["hosts"].items() if row["apply"])
        print(f"{args.file.name}: {state}; apply: {applied or 'no host'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
