#!/usr/bin/env python3
"""The host outer filter for the Relay agent VNets: the renderer and its checks.

Stage S20e of the VM-per-agent provider plan (relay repository, docs/plans/2026-12-25-vm-provider/plan.md,
section A5 "Outer layer" and section B "S20e"). Runbook: docs/runbooks/relay-agent-outer-filter.md.
Role: ansible/roles/relay_agent_outer_filter.

    python scripts/relay_agent_outer_filter.py check     # what is committed is consistent
    python scripts/relay_agent_outer_filter.py render    # write the role's files/generated/ from the inputs
    python scripts/relay_agent_outer_filter.py show      # print the table that `render` would write

It renders ONE file with three nftables tables, the same for the three Proxmox hosts: `inet relay_agent_outer`, which
judges what enters and leaves an agent VNet, `bridge relay_agent_ports`, which lets each agent VM send from its own
address only and keeps its firewall bridge from answering as the host (PORTS_TABLE below), and `arp relay_agent_arp`, which
keeps the host from taking ARP from an agent VM's tap device (TAP_RULE below). From committed inputs and nothing else:

  * kubernetes/infra/relay-agent-sdn/vnets.yaml, through scripts/relay_agent_sdn.py (S20b): per host the VNet
    bridge, the /24 and the gateway. The same list the SDN module creates from;
  * kubernetes/infra/relay-agent-identity/agent-pins.yaml, through scripts/edge/agent_pins.py (S20a): the edge pin (the VIP, tcp/443);
  * kubernetes/infra/relay-agent-identity/identity.yaml, through scripts/relay_agent_identity.py: the VMID bands
    and the template. They name the firewall bridges that are an agent's, and so every other guest's is left out;
  * inventory/hosts.yml: each host's LAN address, which its agents' traffic leaves with (SNAT), in a key of its own
    (LAN_ADDRESS below), and in the same key the address of the LAN registry, which no agent may reach (REGISTRY_CHAIN below);
  * scripts/relay_agent_firewall.py: the ports that no agent may ask of the internet (BLOCKED_PORTS below).

and writes, under ansible/roles/relay_agent_outer_filter/files/generated/:

  * relay-agent-outer.nft           the three tables, loaded with `nft -f` by the role's unit;
  * 90-relay-agent-vnet-ipv6.conf   `disable_ipv6` for each agent VNet bridge (sysctl.d);
  * relay-agent-outer.sha256        the hash of the table file, which D14's host guard pins;
  * rule-sets.md                    the packet-filter rules of each host before and after, for the reviewer. BEFORE
                                    is what this repository installs (the role storage_router, with the values of
                                    the inventory) and what the bootstrap records on the host. Never copied to a host.

While one of the inputs still holds a null, nothing can be rendered and `generated/` must not exist:
`check` fails if it does. Once both are complete, `check` fails unless `generated/` equals a fresh render.

Nothing here opens a connection or reads a credential. The syntax of the rendered file is NOT proved here:
`nft` is not on the drafting machine. The role proves it on the host, in a scratch network namespace, before
anything is loaded (the runbook, "Apply", step 2).

What `verify` refuses, whatever the renderer wrote (the S20e success measure, and the one rule that keeps this
table away from the host's own traffic):

  * a base chain of the filter that is not `policy accept`, or that holds anything but a jump guarded by the agent VNet
    interface names, after TWO fixed rules that must stand first in each: the firewall-bridge guard (FWBR_RULES
    below), which names the set of the AGENT VMs' firewall bridges, and SECOND_RULES. The table judges packets that enter or
    leave an agent VNet, and packets the host's IP stack receives on an agent VM's firewall bridge or tap device, and no
    other packet: corosync, NFS, the control planes and their storage path, every other guest and the LAN
    never reach one of its rules;
  * a SNAT rule that is not one agent /24, leaving by the LAN bridge, to that host's own address; a conntrack zone for
    anything but the agent VMs' firewall bridges;
  * an `accept` with no IPv4 destination, except the one DHCP rule (udp source port 68 to port 67);
  * a rate limit on the same rule as a verdict: a limited rule stops matching above its rate, so a limited
    drop would let the excess through. A limit goes on a `log` rule only;
  * a table in which the drop toward the LAN registry is not the first IPv4 rule for what leaves an agent VNet, or in
    which any accept covers the registry's address;
  * a missing, extra, doubled or reordered rule, against the list built from the inputs;
  * a `bridge` table that judges a frame of anything but an agent VM's tap device or firewall bridge, or lets a VM use an
    address that is not its VMID's own. A VMID has three, one in the /24 of each host, since the file is the same on all three;
  * an `arp` table that judges ARP of anything but an agent VM's tap device.

Exit status: 0 good, 1 a rule is broken, 2 a file could not be read.
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import pathlib
import re
import sys
from typing import NamedTuple

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "edge"))
import agent_pins  # noqa: E402
import relay_agent_identity  # noqa: E402
import relay_agent_sdn  # noqa: E402
from relay_agent_firewall import DNS_PORT, EXCEPT_PORTS  # noqa: E402

ROLE = ROOT / "ansible/roles/relay_agent_outer_filter"
GENERATED = ROLE / "files/generated"
NFT_FILE = GENERATED / "relay-agent-outer.nft"
SYSCTL_FILE = GENERATED / "90-relay-agent-vnet-ipv6.conf"
HASH_FILE = GENERATED / "relay-agent-outer.sha256"
RULE_SETS = GENERATED / "rule-sets.md"
# The one role of this repository that installs packet-filter rules on a Proxmox host.
STORAGE_ROUTER = ROOT / "ansible/roles/storage_router"

FAMILY = "inet"
TABLE = "relay_agent_outer"
# The bridge with every host's own address in the network Infra: the only interface agent traffic may leave through (plan A5
# "Outer layer"). The other bridge of the same card carries other guests of the host, and no address of the host.
UPLINK = "vmbr0v2"
LAN_BRIDGES = ("vmbr0", UPLINK)
# The inventory's key for the address that this table has of a machine: of each host, with which its agents leave it, and of the
# LAN registry, which they may not reach. Not `ansible_host`: the hosts compare the table by its hash, so an address in it changes
# only with the host release that brings the new table. A machine of the two groups without the key is an error.
LAN_ADDRESS = "relay_agent_lan_address"
NO_LAN_ADDRESS = f"inventory/hosts.yml names no IPv4 address of this host for its agents to leave with ({LAN_ADDRESS})"
# After the filter chains of iptables and of pve-firewall (priority 0). A drop is final in whichever base chain
# it happens, so the order changes no outcome; it only means this table counts what the inner layer let through.
PRIORITY = 10

# Plan A5 "Hard-deny set", word for word, no exception in it. scripts/tests/test_relay_agent_outer_filter.py
# holds a second copy typed from the plan and compares this one with S21b's (scripts/relay_agent_firewall.py).
HARD_DENY = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.0.0.0/24",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "224.0.0.0/4",
    "240.0.0.0/4",
)

# The log lines go to the kernel log, and from there to the journal. Both are rate-limited for the whole
# table, not per guest: a guest that floods cannot fill the journal, and can hide other guests' lines while it
# does. The counters on every rule are not limited.
NEW_PREFIX = "relay-agent-outer new: "
DROP_PREFIX = "relay-agent-outer drop: "
REGISTRY_PREFIX = "relay-agent-outer registry: "
NEW_LIMIT = "limit rate 20/second burst 100 packets"
DROP_LIMIT = "limit rate 5/second burst 20 packets"

DROP_CHAIN = "drop_logged"
# The LAN registry (group `registry` of inventory/hosts.yml). No guest of a VNet may reach it: an agent VM's images
# come through the edge, and a leaked image must not be one connection away. hard_deny holds its address already; this
# is a drop of its own BEFORE every other IPv4 rule, so that an attempt has its own counter and its own log prefix,
# with a rate limit that other drops cannot use up. The counter is on the rule in FROM_CHAIN.
REGISTRY_CHAIN = "drop_registry"
DROP_CHAINS = {DROP_CHAIN: DROP_PREFIX, REGISTRY_CHAIN: REGISTRY_PREFIX}
# What no guest may ask of the internet: the ports of the EgressPolicy, and DNS anywhere but at its own gateway.
BLOCKED_PORTS = tuple(sorted({DNS_PORT, *EXCEPT_PORTS}))
ANSWERS_FROM_DENIED = (
    "ct direction reply ct original ip daddr @hard_deny",
    f"ct direction reply ct original proto-dst {{ {', '.join(str(port) for port in BLOCKED_PORTS)} }}",
)
FROM_CHAIN = "forward_from_agent"
TO_CHAIN = "forward_to_agent"
INPUT_CHAIN = "input_from_agent"
BASE_CHAINS = {
    "forward": f"type filter hook forward priority {PRIORITY}; policy accept;",
    "input": f"type filter hook input priority {PRIORITY}; policy accept;",
}
# The firewall-bridge guard: the only base-chain rules that are not guarded by an agent VNet name, and the
# first rule of each base chain.
#
# A guest NIC with `firewall=1` (which the inner layer requires of every agent NIC) is not plugged into the
# VNet bridge. Proxmox puts it on a bridge of its own, `fwbr<vmid>i<n>`, joined to the VNet by a veth pair.
# That bridge is a network device of the host. A guest that addresses a frame to the bridge's own MAC has it
# delivered to the host's IP stack with `fwbr...` as the incoming interface, not the VNet, so none of the
# VNet guards would see it: with pve-firewall stopped it would reach 8006 and 22 on the host, and be routed to
# the LAN wherever the host forwards. That is the very case this table exists for. So:
#   input    everything the host receives ON a firewall bridge is dropped. Such a bridge carries no host
#            address; what a guest sends to the host goes through it, to another bridge, and arrives there;
#   forward  everything ROUTED from a firewall bridge is dropped. A frame that is only bridged across one
#            (with bridge-nf-call-iptables on, bridged frames pass this hook) has the same bridge as its
#            outgoing interface and is not matched.
# The bridges are named one by one in a set, `fwbr<vmid>i*` for every VMID of the agent band, the build band and
# the template (identity.yaml). A Talos guest's firewall bridge is not in it: this table must change nothing for
# another guest, not even the drop of a stray broadcast. A VMID outside the bands is nobody's agent.
# INFERRED from Linux bridge behaviour, not tested on a host; the lease check is the proof.
FWBR_SET = "agent_fwbr"
FWBR_RULES = {
    "forward": f"iifname @{FWBR_SET} oifname != @{FWBR_SET} counter goto {DROP_CHAIN}",
    "input": f"iifname @{FWBR_SET} counter goto {DROP_CHAIN}",
}
# WHAT THE HOST TAKES FROM A TAP DEVICE ITSELF. A Linux bridge does not forward a frame to one of the reserved group addresses
# 01:80:c2:00:00:02 to :0f. It hands it to the host, with the TAP as the incoming device, and :0e passes no hook of the
# bridge at all. So from_tap below never sees such a frame, and it comes in by neither a firewall bridge nor a VNet: with
# `rp_filter` 0, Debian's default, a VM reached the host's UDP ports and its ping, from any address (tests/lab). Nothing that
# an agent VM may do comes in this way, so the host takes nothing from an agent VM's tap device: IPv4 and IPv6 by this rule,
# ARP by a table of its own at the end of the file, because the family `inet` sees no ARP. Without that one a VM fills the
# host's one neighbour table with made-up addresses, and the host finds nobody new on its LAN: no storage, no quorum.
TAP_SET = "agent_tap"
TAP_RULE = f"iifname @{TAP_SET} counter goto {DROP_CHAIN}"
ARP_FAMILY, ARP_TABLE = "arp", "relay_agent_arp"
ARP_HOOK = "type filter hook input priority 0; policy accept;"
ARP_RULE = f"iifname @{TAP_SET} counter drop"
# THE HOST HAS ONE CONNECTION TABLE for all its guests (262144 entries is the kernel's default for its memory; not read on the
# hosts), and when it is full nobody gets a new connection: not the control plane's storage, not ssh. So an agent VNet may hold a fixed number of entries, in
# each place where a packet of an agent is tracked and goes on: to the internet or the edge, to the VNet's own DNS, and across
# an agent VM's firewall bridge (tracked there too when bridge-nf-call-iptables is on, and before any rule above can drop it,
# so that number is the sum of the other two). A dropped packet takes no entry. The number is for the VNet and not for one VM:
# the first version runs one VM at a time. A connection counts until its entry ends, two minutes after the last packet of a
# closed one.
CONNECTIONS = 4096


def count_rule(most: int = CONNECTIONS) -> str:
    return f"ct state new ct count over {most} counter goto {DROP_CHAIN}"


FWBR_COUNT_RULE = f"iifname @{FWBR_SET} {count_rule(2 * CONNECTIONS)}"
# The second rule of each base chain, right after the firewall-bridge guard and nowhere else.
SECOND_RULES = {"forward": FWBR_COUNT_RULE, "input": TAP_RULE}
# At most this many VMIDs: the set is for an agent's bands, not for "every guest".
MAX_VMIDS = 1000
# The one accept that names no destination: a DHCP discover is 0.0.0.0:68 to 255.255.255.255:67 (plan A5).
DHCP_RULE = "udp sport 68 udp dport 67 counter accept"

# ADDRESS TRANSLATION AND THE CONNTRACK ZONE ARE THIS TABLE'S, not Proxmox's. With `snat` on a subnet, Proxmox SDN
# writes two iptables rules when it brings the VNet up (pve-network, PVE/Network/SDN/Zones/SimplePlugin.pm):
#   -t nat -A POSTROUTING -s <the /24> -o <uplink> -j SNAT --to-source <host>
#   -t raw -I PREROUTING -i fwbr+ -j CT --zone 1
# The second names the firewall bridge of EVERY guest of the host, the control planes' included, and an SDN apply would
# add it. So kubernetes/infra/relay-agent-sdn keeps `snat = false`, Proxmox writes neither, and the same two things are
# done here, for the agents alone:
#   snat_from_agent   what an agent /24 sends out of UPLINK leaves with that host's own LAN address. Without this table
#                     there is no translation either, so a VNet whose table is gone gets no answer from the LAN side;
#   ct_zone_agent     a packet on an AGENT VM's firewall bridge is tracked in zone 1. With bridge-nf-call-iptables on,
#                     the same packet passes conntrack twice, bridged and then routed; in one zone the first pass would
#                     settle its translation before the second could make it.
# Neither may be named by a word of the nft language (`snat` is one).
CT_CHAIN, SNAT_CHAIN = "ct_zone_agent", "snat_from_agent"
NETWORK_CHAINS = {
    CT_CHAIN: "type filter hook prerouting priority -300; policy accept;",
    SNAT_CHAIN: "type nat hook postrouting priority 100; policy accept;",
}
CT_RULE = f"iifname @{FWBR_SET} counter ct zone set 1"
_SNAT = re.compile(rf'^ip saddr (\S+) oifname "{UPLINK}" counter snat ip to (\S+)$')

# WHICH ADDRESS A VM MAY USE. A guest is root and can set any address, and answer ARP for any. So a second table, in the
# family `bridge`, judges each frame where it enters the host: at the VM's own tap device, before any bridge has learnt from
# it, whatever bridge the tap is on. The n-th VMID has the n-th address from `dhcp_start` on, which is also what the host's
# DHCP service gives it (ansible/roles/relay_agent_vnet_dns/files/relay-agent-vnet-dns.py; a test holds the two together).
# A VMID is one VM of the cluster, so its tap is on one host; the file names its address on each of the three.
#   IPv4 from its own address; a DHCP question from 0.0.0.0; ARP that says nothing but its own address (an ARP probe,
#   from 0.0.0.0, says nothing at all). Everything else is dropped: another address, IPv6, a VLAN tag, any other protocol,
#   and every frame of a second card.
# The IP address is this table's. The MAC address is the inner layer's (`macfilter` of the VM's own firewall).
PORTS_FAMILY, PORTS_TABLE = "bridge", "relay_agent_ports"
PORTS_PREFIX = "relay-agent-outer port: "
ADDRESS_SET = "tap_address"
PORTS_HOOK = "type filter hook prerouting priority -300; policy accept;"
PORTS_BASE = f"iifname @{TAP_SET} jump from_tap"
FROM_TAP = (
    f"ether type ip iifname . ip saddr @{ADDRESS_SET} accept",
    "ether type ip ip saddr 0.0.0.0 udp sport 68 udp dport 67 accept",
    f"ether type arp iifname . arp saddr ip @{ADDRESS_SET} accept",
    "ether type arp arp operation request arp saddr ip 0.0.0.0 accept",
    f'{DROP_LIMIT} log prefix "{PORTS_PREFIX}" level info',
    "counter drop",
)
# WHO ANSWERS FOR THE GATEWAY. A VM's firewall bridge is a network device of the host, and Linux answers ARP for any address of
# the host on any device. So two devices answer a VM that asks for its gateway: the VNet's bridge, and its own firewall
# bridge, which has no way on (FWBR_RULES drop what arrives there). Which answer wins is chance, and a VM that takes the
# wrong one reaches nothing. Seen on a test kernel (docs/runbooks/relay-agent-outer-filter.md, "The firewall bridges").
# `rp_filter` 1 or 2 on that device would stop it, but that is a switch of the host and not of this table. So the host's own
# stack gets no ARP from an agent VM's firewall bridge, and does not answer there. What only crosses the bridge does not
# pass this hook. The counter rises in normal use, with every ARP question, and there is no log line. An IP packet to that
# bridge's own MAC address still goes on to FWBR_RULES, which drop and log it.
STACK_HOOK = "type filter hook input priority -300; policy accept;"
STACK_RULE = f"meta ibrname @{FWBR_SET} ether type arp counter drop"

ID = re.compile(r"^[a-z][a-z0-9]{0,7}$")
_QUOTED = re.compile(r'"[^"]*"')
_VERDICT = re.compile(r"\b(accept|drop|reject|queue|goto|jump|return|continue)\b")
_DADDR = re.compile(r"\bip daddr (\S+)")
_GUARD = re.compile(r'^(iifname|oifname) \{ ((?:"[a-z0-9]+", )*"[a-z0-9]+") \} jump ([a-z_]+)$')


class OuterFilterError(Exception):
    """The inputs or the rendered table break a rule. `errors` holds every finding, not only the first."""

    def __init__(self, errors):
        super().__init__("outer filter: " + "; ".join(errors))
        self.errors = list(errors)


class Vnet(NamedTuple):
    node: str
    name: str  # the VNet id, which is the bridge name on the host
    cidr: str
    gateway: str
    address: str  # the host's own LAN address, which its agents' traffic leaves with
    first: str  # the address of the first VMID


class Model(NamedTuple):
    vnets: tuple  # of Vnet, sorted by node
    edge: tuple  # of (address, proto, port), sorted
    vmids: tuple  # of int, sorted: every VMID an agent, build or template VM may have
    registry: tuple  # of str, sorted: the addresses of the LAN registry


def agent_vmids(identity: dict) -> list:
    """Every VMID of the two bands and the template, from the validated identity file."""
    vmid = identity["vmid"]
    found = {vmid["template"]}
    for band in (vmid["agent_band"], vmid["build_band"]):
        found |= set(range(band["lower"], band["upper"] + 1))
    return sorted(found)


def registry_rule(address: str) -> str:
    return f"ip daddr {address} counter goto {REGISTRY_CHAIN}"


def build_model(subnets: dict, pins: dict, vmids, addresses: dict, registry) -> Model:
    """The model from `relay_agent_sdn.subnets(spec)`, the validated pin table, `agent_vmids(identity)`,
    {node: its LAN address} and the addresses of the LAN registry. Raises on any null."""
    errors = []
    if not vmids or len(vmids) > MAX_VMIDS or not all(type(v) is int and 100 <= v <= 999999999 for v in vmids):
        errors.append(f"the agent VMIDs must be 1 to {MAX_VMIDS} numbers from 100 on")
    vnets = []
    for node, row in sorted(subnets.items()):
        where = f"hosts.{node}"
        if any(row.get(key) is None for key in ("vnet", "cidr", "gateway", "dhcp_start")):
            errors.append(f"{where}: the VNet, its /24, its gateway or its first address is not set")
            continue
        if not ID.match(row["vnet"]):
            errors.append(f"{where}.vnet: {row['vnet']!r} is not {ID.pattern}")
            continue
        if row["vnet"] in LAN_BRIDGES:
            errors.append(f"{where}.vnet: {row['vnet']} is a bridge of the LAN")
            continue
        try:
            net = ipaddress.IPv4Network(row["cidr"], strict=True)
            gateway, first = ipaddress.IPv4Address(row["gateway"]), ipaddress.IPv4Address(row["dhcp_start"])
        except ValueError as err:
            errors.append(f"{where}: {err}")
            continue
        if net.prefixlen != 24 or gateway not in net:
            errors.append(f"{where}: {net} must be a /24 that holds its gateway {gateway}")
            continue
        last = first + len(vmids or ()) - 1
        if first not in net or last not in net or last == net.broadcast_address or first <= gateway <= last:
            errors.append(f"{where}: {net} has no address for each of the {len(vmids or ())} VMIDs from {first} on")
            continue
        try:
            address = str(ipaddress.IPv4Address(addresses.get(node)))
        except ValueError:
            errors.append(f"{where}: {NO_LAN_ADDRESS}")
            continue
        vnets.append(Vnet(node, row["vnet"], str(net), str(gateway), address, str(first)))
    if len({v.name for v in vnets}) != len(vnets):
        errors.append("two hosts share a VNet name")
    if not vnets and not errors:
        errors.append("no agent VNet in the list")

    try:
        registry = sorted({str(ipaddress.IPv4Address(address)) for address in registry})
    except ValueError:
        registry = []
    if not registry:
        errors.append(f"inventory/hosts.yml names no IPv4 address of the LAN registry (group `registry`, {LAN_ADDRESS})")
    for address in registry:
        if any(ipaddress.IPv4Address(address) in ipaddress.IPv4Network(vnet.cidr) for vnet in vnets):
            errors.append(f"the registry {address} is inside an agent VNet")

    edge = set()
    for row in pins["pins"]:
        if row["kind"] != "edge":
            continue
        for svc in row["services"]:
            if svc["via"] == "security-group-rule":
                edge.add((row["address"], svc["proto"], svc["port"]))
    for address, proto, port in sorted(edge):
        if proto != "tcp":
            errors.append(f"edge pin {address} {proto}/{port}: the outer filter admits tcp only (plan A5)")
        if address in registry:
            errors.append(f"edge pin {address} is the LAN registry, which no agent may reach")
        addr = ipaddress.IPv4Address(address)
        for vnet in vnets:
            if addr in ipaddress.IPv4Network(vnet.cidr):
                errors.append(f"edge pin {address} is inside the agent VNet {vnet.cidr}")
    if not edge:
        errors.append("the pin table has no edge pin")
    if errors:
        raise OuterFilterError(errors)
    return Model(tuple(vnets), tuple(sorted(edge)), tuple(sorted(set(vmids))), tuple(registry))


def rule_label(rule: str) -> str:
    """The text by which a rule's counter is named outside this file: the rule without the word `counter`. It is what the
    host's watch makes of the kernel's listing (relay-agent-outer-filter watch), and what the Jobs' settings hold."""
    return rule.replace("counter ", "", 1)


def firewall_bridges(model: Model) -> list:
    """The set's elements: every NIC of each VMID (`i*`), and no other VMID (the `i` ends the number)."""
    return [f'"fwbr{vmid}i*"' for vmid in model.vmids]


def tap_devices(model: Model) -> list:
    """The same for the tap devices: every card of each VMID."""
    return [f'"tap{vmid}i*"' for vmid in model.vmids]


def tap_addresses(model: Model) -> list:
    """(tap device, address) for the first card of every VMID on every host, in the order of the hosts and the VMIDs."""
    return [(f"tap{vmid}i0", str(ipaddress.IPv4Address(vnet.first) + index))
            for vnet in model.vnets for index, vmid in enumerate(model.vmids)]


def render_ports(model: Model) -> str:
    taps = ", ".join(tap_devices(model))
    pairs = ", ".join(f'"{tap}" . {address}' for tap, address in tap_addresses(model))
    lines = [f"table {PORTS_FAMILY} {PORTS_TABLE} {{",
             f"\tset {TAP_SET} {{", "\t\ttype ifname", "\t\tflags interval", f"\t\telements = {{ {taps} }}", "\t}", "",
             f"\tset {ADDRESS_SET} {{", "\t\ttype ifname . ipv4_addr", f"\t\telements = {{ {pairs} }}", "\t}", "",
             f"\tset {FWBR_SET} {{", "\t\ttype ifname", "\t\tflags interval",
             "\t\telements = { " + ", ".join(firewall_bridges(model)) + " }", "\t}", "",
             "\tchain from_tap {", *(f"\t\t{rule}" for rule in FROM_TAP), "\t}", "",
             "\tchain prerouting {", f"\t\t{PORTS_HOOK}", f"\t\t{PORTS_BASE}", "\t}", "",
             "\tchain input {", f"\t\t{STACK_HOOK}", f"\t\t{STACK_RULE}", "\t}", "}"]
    return "\n".join(lines) + "\n"


def render_arp(model: Model) -> str:
    lines = [f"table {ARP_FAMILY} {ARP_TABLE} {{",
             f"\tset {TAP_SET} {{", "\t\ttype ifname", "\t\tflags interval",
             "\t\telements = { " + ", ".join(tap_devices(model)) + " }", "\t}", "",
             "\tchain input {", f"\t\t{ARP_HOOK}", f"\t\t{ARP_RULE}", "\t}", "}"]
    return "\n".join(lines) + "\n"


def _names(model: Model) -> str:
    return "{ " + ", ".join(f'"{v.name}"' for v in model.vnets) + " }"


def build_chains(model: Model) -> dict:
    """{chain: [rule, ...]} in file order. The regular chains come first: the base chains jump to them."""
    new_log = f'ct state new {NEW_LIMIT} log prefix "{NEW_PREFIX}" level info'
    drop = f"counter goto {DROP_CHAIN}"

    from_agent = [
        f"meta nfproto ipv6 {drop}",
        *(registry_rule(address) for address in model.registry),
        f'oifname != "{UPLINK}" {drop}',
    ]
    for v in model.vnets:
        from_agent.append(f'iifname "{v.name}" ip saddr != {v.cidr} {drop}')
    # What conntrack calls invalid is not translated: it would leave the host with the VM's own address. In the other direction
    # it is not "established", and the last rule drops it.
    from_agent += [f"ct state invalid {drop}", count_rule()]
    for address, _proto, port in model.edge:
        from_agent.append(f"ip daddr {address} tcp dport {port} {new_log}")
        from_agent.append(f"ip daddr {address} tcp dport {port} counter accept")
    from_agent.append(f"ip daddr @hard_deny {drop}")
    # Mail and DNS to the internet, a rule and so a counter for each port and protocol: the R0 run reads them
    # (docs/runbooks/relay-agent-jobs.md). DNS to the VNet's own gateway is not forwarded, so it never comes here. DNS over
    # HTTPS on 443 is a web request like any other, and passes.
    from_agent += [f"{proto} dport {port} {drop}" for port in BLOCKED_PORTS for proto in ("tcp", "udp")]
    # What is left goes to the internet through the chain's end and the base chain's policy. The NIC group
    # (S21b) is what narrows it; this line is the record of it, with the source before SNAT.
    from_agent.append(new_log)

    # An answer of what an agent may not reach never comes, because the question was dropped. Should one come all the same,
    # also a reset or an ICMP error, it is dropped here and counted on its own: these two counters stay where they are as long
    # as the chain above does its work, and the R0 run fails when one moves. The edge is the one address of hard_deny whose
    # answers pass.
    to_agent = [f"meta nfproto ipv6 {drop}"]
    for v in model.vnets:
        for address, _proto, port in model.edge:
            to_agent.append(f'oifname "{v.name}" ip daddr {v.cidr} ct original ip daddr {address} ct original proto-dst {port} '
                            "ct state established,related counter accept")
    to_agent += [f"{rule} {drop}" for rule in ANSWERS_FROM_DENIED]
    for v in model.vnets:
        to_agent.append(f'oifname "{v.name}" ip daddr {v.cidr} ct state established,related counter accept')
    to_agent.append(drop)

    from_agent_input = [f"meta nfproto ipv6 {drop}", DHCP_RULE, count_rule()]
    for v in model.vnets:
        for proto in ("udp", "tcp"):
            from_agent_input.append(
                f'iifname "{v.name}" ip saddr {v.cidr} ip daddr {v.gateway} {proto} dport 53 counter accept'
            )
    from_agent_input.append(drop)

    names = _names(model)
    return {
        **{name: [f'{DROP_LIMIT} log prefix "{prefix}" level info', "counter drop"]
           for name, prefix in DROP_CHAINS.items()},
        FROM_CHAIN: from_agent,
        TO_CHAIN: to_agent,
        INPUT_CHAIN: from_agent_input,
        "forward": [FWBR_RULES["forward"], FWBR_COUNT_RULE, f"iifname {names} jump {FROM_CHAIN}", f"oifname {names} jump {TO_CHAIN}"],
        "input": [FWBR_RULES["input"], TAP_RULE, f"iifname {names} jump {INPUT_CHAIN}"],
        CT_CHAIN: [CT_RULE],
        SNAT_CHAIN: [f'ip saddr {v.cidr} oifname "{UPLINK}" counter snat ip to {v.address}' for v in model.vnets],
    }


HEADER = """\
#!/usr/sbin/nft -f
# GENERATED by scripts/relay_agent_outer_filter.py from kubernetes/infra/relay-agent-sdn/vnets.yaml,
# kubernetes/infra/relay-agent-identity/agent-pins.yaml, kubernetes/infra/relay-agent-identity/identity.yaml and inventory/hosts.yml. Do
# not edit: change the inputs and render again.
#
# The host outer filter of the Relay agent VNets (relay VM-per-agent provider plan, A5 "Outer layer", S20e).
# The same file on the three Proxmox hosts. pve-firewall does not own this table and never writes to it.
# Runbook: docs/runbooks/relay-agent-outer-filter.md (ailab).
#
# `forward` and `input` are `policy accept`. Each holds one drop for packets the host's IP stack receives on, or
# routes from, the firewall bridge of an AGENT VM (@agent_fwbr), `input` one more for what it receives on such a VM's tap device
# (@agent_tap), and then nothing but a jump for packets that enter or leave an agent VNet bridge. No other packet of the host
# is judged here. `ct count over` keeps the agents from
# filling the one connection table of the host.
# `snat_from_agent` gives what an agent /24 sends out of vmbr0v2 the host's own address, and `ct_zone_agent` tracks an
# agent VM's firewall bridge in a zone of its own. Proxmox's SDN would do both with rules of its own, one of them for
# every guest of the host; its `snat` is off for that reason.
# `drop_registry` drops what an agent VNet sends toward the LAN registry, before any other IPv4 rule: the counter of the
# rule that jumps to it counts the attempts, and its log prefix is "relay-agent-outer registry: ".
#
# The second table, `bridge relay_agent_ports`, judges a frame where it enters from an agent VM's tap device: IPv4 and ARP
# from the address of that VMID, a DHCP question, and nothing else. Its log prefix is "relay-agent-outer port: ".
# Its chain `input` keeps the ARP questions that arrive on an agent VM's firewall bridge from the host's own stack, so that
# only the VNet's bridge answers for the gateway. That counter rises in normal use.
#
# The third table, `arp relay_agent_arp`, keeps the host from taking ARP from an agent VM's tap device: what a bridge does not
# forward but hands to the host itself (a frame to 01:80:c2:00:00:0e). In normal use that counter and @agent_tap's stay at zero.
#
# The next six lines and the blocks replace the three tables in one transaction: there is no moment without them.
"""


def render_nft(model: Model) -> str:
    chains = build_chains(model)
    lines = [HEADER.rstrip("\n")]
    for vnet in model.vnets:
        lines.append(f"#   {vnet.node}: bridge {vnet.name}, {vnet.cidr}, gateway {vnet.gateway}")
    lines += [
        "",
        f"table {FAMILY} {TABLE}",
        f"delete table {FAMILY} {TABLE}",
        f"table {PORTS_FAMILY} {PORTS_TABLE}",
        f"delete table {PORTS_FAMILY} {PORTS_TABLE}",
        f"table {ARP_FAMILY} {ARP_TABLE}",
        f"delete table {ARP_FAMILY} {ARP_TABLE}",
        "",
        f"table {FAMILY} {TABLE} {{",
        "\tset hard_deny {",
        "\t\ttype ipv4_addr",
        "\t\tflags interval",
        "\t\telements = { " + ", ".join(HARD_DENY) + " }",
        "\t}",
        "",
        f"\tset {FWBR_SET} {{",
        "\t\ttype ifname",
        "\t\tflags interval",
        "\t\telements = { " + ", ".join(firewall_bridges(model)) + " }",
        "\t}",
        "",
        f"\tset {TAP_SET} {{",
        "\t\ttype ifname",
        "\t\tflags interval",
        "\t\telements = { " + ", ".join(tap_devices(model)) + " }",
        "\t}",
    ]
    for name, rules in chains.items():
        lines += ["", f"\tchain {name} {{"]
        if name in {**BASE_CHAINS, **NETWORK_CHAINS}:
            lines.append(f"\t\t{ {**BASE_CHAINS, **NETWORK_CHAINS}[name]}")
        lines += [f"\t\t{rule}" for rule in rules]
        lines.append("\t}")
    lines += ["}", "", render_ports(model), render_arp(model)]
    return "\n".join(lines)


def render_sysctl(model: Model) -> str:
    lines = [
        "# GENERATED by scripts/relay_agent_outer_filter.py. Do not edit.",
        "# No IPv6 on an agent VNet bridge (relay VM-per-agent provider plan, A5 \"IPv6\", S20e). udev applies",
        "# these when the bridge appears. The leading `-` keeps a host that does not carry a VNet quiet.",
    ]
    lines += [f"-net.ipv6.conf.{vnet.name}.disable_ipv6 = 1" for vnet in model.vnets]
    return "\n".join(lines) + "\n"


_IPT = re.compile(r"\$IPT (?:-t (\w+) )?-A (.+?)\s*$")


def host_rules(inventory=None) -> dict:
    """{node: {address, rules, forwarding}}: the packet-filter rules this repository installs on each Proxmox host
    without the agent work. They are read from the role's own script, so a rule added there shows up here."""
    inventory = inventory or agent_pins.load_yaml(agent_pins.INVENTORY)
    group = inventory["all"]["children"]["pve_nodes"]
    defaults = agent_pins.load_yaml(STORAGE_ROUTER / "defaults/main.yml")
    script = (STORAGE_ROUTER / "templates/storage-router.sh.j2").read_text(encoding="utf-8")
    out = {}
    for node, row in sorted(group["hosts"].items()):
        row = row or {}
        try:
            address = str(ipaddress.IPv4Address(row.get(LAN_ADDRESS)))
        except ValueError:
            raise OuterFilterError([f"hosts.{node}: {NO_LAN_ADDRESS}"]) from None
        host_vars = ROOT / f"ansible/host_vars/{node}.yml"
        # Ansible's own order, lowest first: role default, inventory all, inventory group, inventory host, host_vars.
        values = {**defaults, **(inventory["all"].get("vars") or {}), **(group.get("vars") or {}), **row,
                  **((agent_pins.load_yaml(host_vars) or {}) if host_vars.is_file() else {})}
        rules = []
        if values["storage_router_enabled"] is True:
            shell = {name: str(values[var]) for name, var in re.findall(r'^([A-Z]+)="\{\{ (\w+) \}\}"', script, re.M)}
            for line in script.splitlines():
                found = _IPT.search(line)
                if found and not line.lstrip().startswith("#"):
                    rule = re.sub(r'"\$([A-Z]+)"', lambda m: shell[m[1]], found[2])
                    rules.append(f"iptables -t {found[1] or 'filter'} -A {rule}")
            if not rules or any("$" in rule or "{" in rule for rule in rules):
                raise OuterFilterError([f"the rules of {STORAGE_ROUTER.name} cannot be read from its script: {rules}"])
        out[node] = {"address": address, "rules": rules, "forwarding": bool(rules)}
    return out


def _ranges(numbers) -> str:
    """9100-9199, 9300: the runs of a sorted sequence."""
    runs = []
    for number in numbers:
        if runs and number == runs[-1][1] + 1:
            runs[-1][1] = number
        else:
            runs.append([number, number])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in runs)


def render_rule_sets(model: Model, nft: str, hosts: dict) -> str:
    lines = [
        "<!-- GENERATED by scripts/relay_agent_outer_filter.py render. Do not edit: CI renders it again and compares. -->",
        "# Packet-filter rules of the Proxmox hosts, before and after the agent network",
        "",
        "For the reviewer of the pull request. Not copied to a host.",
        "",
        "**Before** has two parts. The rules this repository installs are below, read from",
        "`ansible/roles/storage_router`, `inventory/hosts.yml` and `ansible/host_vars/`. What a host carries besides them",
        "(Proxmox's own rules, anything added by hand) is not in the repository, and nobody types it: the owner bootstrap",
        "records it once, before its first change, in `/var/lib/relay-agent-bootstrap/before/` on the host",
        "(`nft-ruleset.txt`, `iptables-save.txt`, `ip6tables-save.txt`, `forwarding.txt`, `address.json`, `route.json`)",
        "and prints it. `scripts/relay-agent-owner-bootstrap.sh preflight` does that and changes nothing else.",
        "",
        "**After** is Before, every rule unchanged, plus what is listed under each host. Two checks on the host hold",
        "\"unchanged\", one for each of the two changes:",
        "",
        "- **the table's load.** `relay-agent-outer-filter deadman arm` records every other rule and the forwarding switches",
        "  of the whole host, of `vmbr0` and of each network card, and the table is taken out again by the timer unless the",
        "  same reading is equal after the load and no rule of the table has counted a packet;",
        "- **the SDN apply**, which Proxmox makes on every host. `relay-agent-sdn-guard` keeps a reading of the host's full",
        "  nftables and iptables rules, this table and the conntrack-zone rules included, and of every forwarding switch, and",
        "  compares after the apply. The apply may add the VNet's own two forwarding switches and nothing else. Anything more is",
        "  undone by the dead-man script and reported (docs/runbooks/relay-agent-host-pull.md, \"The SDN guard\").",
        "",
        "## What the table can judge",
        "",
        "Its base chains `forward` and `input` are `policy accept` and name these incoming or outgoing interfaces and no",
        "other:",
        "",
    ]
    lines += [f"- `{v.name}`, the VNet bridge of {v.node}" for v in model.vnets]
    lines += [
        f"- the firewall bridges `fwbr<vmid>i*` of the {len(model.vmids)} agent, build and template VMIDs "
        f"({_ranges(model.vmids)}), in the set `{FWBR_SET}`",
        f"- in `input` alone, the tap devices `tap<vmid>i*` of the same VMIDs, in the set `{TAP_SET}`: what a bridge does not",
        "  forward but hands to the host itself",
        "",
        f"`{'`, `'.join(LAN_BRIDGES)}`, the storage links, the bridges of every other guest and the host's own traffic meet none of its rules.",
        f"Its two other chains are as narrow: `{SNAT_CHAIN}` translates packets from an agent /24 that leave through",
        f"`{UPLINK}`, and `{CT_CHAIN}` gives the firewall bridges of the same set a conntrack zone of their own. It has no",
        "`output` chain and sets no forwarding switch.",
        "",
        f"The second table, `{PORTS_FAMILY} {PORTS_TABLE}`, judges the frames that enter the host from the tap devices",
        "`tap<vmid>i*` of the same VMIDs, and the ARP questions that the firewall bridges of the set above would hand to the",
        f"host itself. The third, `{ARP_FAMILY} {ARP_TABLE}`, drops the ARP that the host would take from one of those tap",
        "devices itself. No other device's.",
        "",
        f"What an agent VNet sends toward the LAN registry ({', '.join(model.registry)}) is dropped by a rule of its own, "
        f"before every other",
        f"IPv4 rule, with its own counter and the log prefix `{REGISTRY_PREFIX.strip()}` (chain `{REGISTRY_CHAIN}`).",
    ]
    for v in model.vnets:
        host = hosts[v.node]
        lines += ["", f"## {v.node}", "", "Before, from this repository:", "", "```text"]
        lines += host["rules"] or ["(no packet-filter rule)"]
        lines += [
            f"net.ipv4.ip_forward = {'1 (role storage_router)' if host['forwarding'] else 'not set by this repository'}",
            "```", "", "Added:", "", "```text",
            f"table {FAMILY} {TABLE}              (below; the role relay_agent_outer_filter)",
            f"table {PORTS_FAMILY} {PORTS_TABLE}            (the same)",
            f"table {ARP_FAMILY} {ARP_TABLE}                 (the same)",
            f"net.ipv4.conf.{v.name}.forwarding = 1              (Proxmox, with the VNet; the SDN apply)",
            "```",
            "",
            f"What the table does for `{v.cidr}` on this host, beside the filter: `{UPLINK}` traffic leaves with "
            f"{v.address}.",
        ]
        if not host["forwarding"]:
            lines += ["", f"Nothing in this repository turns forwarding on for `{UPLINK}` of {v.node}, and an answer from the "
                      "LAN needs it to reach", "a guest. It is no part of this change: read it before a VNet is applied on "
                      "this host."]
    lines += [
        "",
        "## Why Proxmox writes no rule of its own",
        "",
        "With `snat` on a subnet, Proxmox SDN adds an iptables SNAT rule and, with it,",
        "`iptables -t raw -I PREROUTING -i fwbr+ -j CT --zone 1`, which names the firewall bridges of EVERY guest of that",
        "host. `kubernetes/infra/relay-agent-sdn` keeps `snat = false`, so Proxmox writes neither (read in its source,",
        "pve-network `SimplePlugin.pm`, not on a host), and the table above does both for the agents alone. If a host adds",
        "such a rule all the same, the SDN guard sees a rule that was not there before the apply, undoes the apply, and",
        "deletes that rule when it outlives the undo.",
        "",
        "## The tables",
        "",
        "```nft",
    ]
    body = [line for line in nft.splitlines() if not line.startswith("#")]
    while body and not body[0]:
        body.pop(0)
    lines += body + ["```"]
    return "\n".join(lines) + "\n"


def render_files(model: Model) -> dict:
    nft = render_nft(model)
    found = verify(nft, model)
    if found:
        raise OuterFilterError(found)
    digest = hashlib.sha256(nft.encode("utf-8")).hexdigest()
    return {
        NFT_FILE: nft,
        SYSCTL_FILE: render_sysctl(model),
        HASH_FILE: f"{digest}  {NFT_FILE.name}\n",
        RULE_SETS: render_rule_sets(model, nft, host_rules()),
    }


class Parsed(NamedTuple):
    top: list  # the statements outside the table block, in order
    sets: dict  # {name: [line, ...]}
    chains: dict  # {name: {"hook": line or None, "rules": [line, ...]}}
    errors: list


def parse_nft(text: str) -> Parsed:
    """The rendered file, read back as text. It knows the shape this renderer writes and refuses any other."""
    top, sets, chains, errors = [], {}, {}, []
    block = None  # None, "table", ("set", name) or ("chain", name)
    if "\r" in text:
        errors.append("the file holds a carriage return: nft files are LF only")
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if block is None:
            if line == f"table {FAMILY} {TABLE} {{":
                block = "table"
                top.append(line)
            else:
                top.append(line)
            continue
        if block == "table":
            opened = re.match(r"^(set|chain) ([a-z_]+) \{$", line)
            if opened:
                kind, name = opened.groups()
                if name in sets or name in chains:
                    errors.append(f"line {number}: {kind} {name} is defined twice")
                if kind == "set":
                    sets[name] = []
                else:
                    chains[name] = {"hook": None, "rules": []}
                block = (kind, name)
            elif line == "}":
                block = None
            else:
                errors.append(f"line {number}: unexpected in the table: {line}")
            continue
        kind, name = block
        if line == "}":
            block = "table"
        elif kind == "set":
            sets[name].append(line)
        elif line.startswith("type "):
            if chains[name]["hook"] is not None or chains[name]["rules"]:
                errors.append(f"line {number}: chain {name} has a misplaced hook line")
            chains[name]["hook"] = line
        else:
            chains[name]["rules"].append(line)
    if block is not None:
        errors.append("the table block is not closed")
    return Parsed(top, sets, chains, errors)


def _bare(rule: str) -> str:
    """The rule without its quoted strings: a log prefix may hold any word."""
    return _QUOTED.sub('""', rule)


def verify_ports(text: str, model: Model) -> list:
    """The second table. By shape first, so that a renderer that learned a wider rule fails here."""
    errors = []
    errors += _wide_taps(text)
    for name in re.findall(r'"([^"]*)"', _section(text, f"set {FWBR_SET} {{")):
        if not re.fullmatch(r"fwbr[1-9][0-9]{2,8}i\*", name):
            errors.append(f"table {PORTS_TABLE}, set {FWBR_SET}: {name} is not the firewall bridge of one VMID")
    pairs = re.findall(r'"tap(\d+)i0" \. ([0-9.]+)', _section(text, f"set {ADDRESS_SET} {{"))
    for vmid, address in pairs:
        if not any(ipaddress.IPv4Address(address) in ipaddress.IPv4Network(v.cidr) for v in model.vnets):
            errors.append(f"set {ADDRESS_SET}: {address} of VMID {vmid} is outside the agent VNets")
    if len({address for _, address in pairs}) != len(pairs):
        errors.append(f"set {ADDRESS_SET}: two VMs have one address")
    for chain, rule, what in (("prerouting", PORTS_BASE, "tap devices"), ("input", STACK_RULE, "firewall bridges")):
        judged = [line for line in _section(text, f"chain {chain} {{").splitlines() if not line.startswith("type ")]
        if judged != [rule]:
            errors.append(f"table {PORTS_TABLE}: the base chain {chain} may only judge the agent VMs' {what}: {judged}")
    if text != render_ports(model):
        errors.append(f"table {PORTS_FAMILY} {PORTS_TABLE} is not the one of the inputs")
    return errors


def verify_arp(text: str, model: Model) -> list:
    """The third table, in the same way."""
    errors = _wide_taps(text)
    judged = _section(text, "chain input {").splitlines()
    if judged != [ARP_HOOK, ARP_RULE]:
        errors.append(f"table {ARP_TABLE}: its one chain may only judge the agent VMs' tap devices: {judged}")
    if text != render_arp(model):
        errors.append(f"table {ARP_FAMILY} {ARP_TABLE} is not the one of the inputs")
    return errors


def _wide_taps(text: str) -> list:
    return [f"set {TAP_SET}: {name} is not the tap devices of one VMID"
            for name in re.findall(r'"([^"]*)"', _section(text, f"set {TAP_SET} {{"))
            if not re.fullmatch(r"tap[1-9][0-9]{2,8}i\*", name)]


def _section(text: str, head: str) -> str:
    """The lines of one set or chain, without their indentation."""
    body = text.partition(f"\t{head}\n")[2].partition("\n\t}")[0]
    return "\n".join(line.strip() for line in body.splitlines())


def verify(text: str, model: Model) -> list:
    """Every rule the rendered table breaks, as text. Empty means the table is good."""
    first, mark, rest = text.partition(f"table {PORTS_FAMILY} {PORTS_TABLE} {{\n")
    ports, arp_mark, arp = rest.partition(f"\ntable {ARP_FAMILY} {ARP_TABLE} {{\n")
    parsed = parse_nft(first)
    errors = list(parsed.errors) + verify_ports(mark + ports, model) + verify_arp(arp_mark[1:] + arp, model)
    names = {v.name for v in model.vnets}

    expected_top = [f"table {FAMILY} {TABLE}", f"delete table {FAMILY} {TABLE}", f"table {PORTS_FAMILY} {PORTS_TABLE}",
                    f"delete table {PORTS_FAMILY} {PORTS_TABLE}", f"table {ARP_FAMILY} {ARP_TABLE}",
                    f"delete table {ARP_FAMILY} {ARP_TABLE}", f"table {FAMILY} {TABLE} {{"]
    if parsed.top != expected_top:
        errors.append(f"outside the table block there must be exactly {expected_top}, found {parsed.top}")

    if set(parsed.sets) != {"hard_deny", FWBR_SET, TAP_SET}:
        errors.append(f"sets: expected hard_deny, {FWBR_SET} and {TAP_SET} only, found {sorted(parsed.sets)}")
    else:
        errors += _wide_taps(first)
        if parsed.sets[TAP_SET] != ["type ifname", "flags interval", "elements = { " + ", ".join(tap_devices(model)) + " }"]:
            errors.append(f"set {TAP_SET} is not exactly the tap devices of the agent VMIDs")
        body = parsed.sets[FWBR_SET]
        found = re.findall(r'"([^"]*)"', body[-1]) if body else []
        # Checked by shape first, so that a renderer that learned a wider name fails here.
        wide = [name for name in found if not re.fullmatch(r"fwbr[1-9][0-9]{2,8}i\*", name)]
        if wide:
            errors.append(f"set {FWBR_SET}: {wide} is not the firewall bridge of one VMID")
        if body != ["type ifname", "flags interval", "elements = { " + ", ".join(firewall_bridges(model)) + " }"]:
            errors.append(f"set {FWBR_SET} is not exactly the firewall bridges of the agent VMIDs")
        body = parsed.sets["hard_deny"]
        elements = [line for line in body if line.startswith("elements = ")]
        if body[:2] != ["type ipv4_addr", "flags interval"] or len(elements) != 1 or len(body) != 3:
            errors.append(f"set hard_deny: unexpected body {body}")
        else:
            inner = elements[0][len("elements = "):].strip("{} ")
            found = {item.strip() for item in inner.split(",")}
            if found != set(HARD_DENY):
                errors.append(
                    f"set hard_deny differs from plan A5: missing {sorted(set(HARD_DENY) - found)}, "
                    f"extra {sorted(found - set(HARD_DENY))}"
                )

    # The base chains: policy accept, and nothing but a jump for packets of an agent VNet. Checked by shape,
    # not against the renderer's own list, so a renderer that learned a wider rule fails here.
    for name, hook in BASE_CHAINS.items():
        chain = parsed.chains.get(name)
        if chain is None:
            errors.append(f"base chain {name} is missing")
            continue
        if chain["hook"] != hook:
            errors.append(f"base chain {name}: hook line is {chain['hook']!r}, expected {hook!r}")
        if not chain["rules"]:
            errors.append(f"base chain {name} holds no rule")
        # The firewall-bridge guard: this exact rule, once, first. With the one of SECOND_RULES, in the second place, it is the only
        # rule a base chain may hold that no agent VNet name guards, so nothing else may be written in its shape.
        if chain["rules"][:1] != [FWBR_RULES[name]]:
            errors.append(f"base chain {name}: the first rule must be the firewall-bridge guard: {FWBR_RULES[name]}")
        for place, rule in enumerate(chain["rules"][1:], 2):
            if place == 2 and rule == SECOND_RULES[name]:
                continue
            guard = _GUARD.match(rule)
            if not guard:
                errors.append(f"base chain {name}: not a jump guarded by the agent VNet names: {rule}")
                continue
            guarded = set(re.findall(r'"([a-z0-9]+)"', guard.group(2)))
            if guarded != names:
                errors.append(f"base chain {name}: guards {sorted(guarded)}, the agent VNets are {sorted(names)}")
            if guard.group(3) in BASE_CHAINS or guard.group(3) not in parsed.chains:
                errors.append(f"base chain {name}: jumps to {guard.group(3)}, which is not a regular chain")
    for name, chain in parsed.chains.items():
        if name not in {**BASE_CHAINS, **NETWORK_CHAINS} and chain["hook"] is not None:
            errors.append(f"chain {name} has a hook; only {', '.join([*BASE_CHAINS, *NETWORK_CHAINS])} may")

    # The two chains that change a packet instead of judging it. By shape, like the base chains: a rule that translates or
    # marks anything but an agent's traffic is refused, whatever the renderer wrote.
    for name, hook in NETWORK_CHAINS.items():
        chain = parsed.chains.get(name)
        if chain is None:
            errors.append(f"chain {name} is missing")
        elif chain["hook"] != hook:
            errors.append(f"chain {name}: hook line is {chain['hook']!r}, expected {hook!r}")
    if parsed.chains.get(CT_CHAIN, {"rules": []})["rules"] not in ([], [CT_RULE]):
        errors.append(f"chain {CT_CHAIN}: only the agent VMs' firewall bridges get a zone: {CT_RULE}")
    leaves = {v.cidr: v.address for v in model.vnets}
    for rule in parsed.chains.get(SNAT_CHAIN, {"rules": []})["rules"]:
        found = _SNAT.match(rule)
        if not found or leaves.get(found[1]) != found[2]:
            errors.append(f"chain {SNAT_CHAIN}: not one agent /24 leaving through {UPLINK} with its host's address: {rule}")

    # The LAN registry: its drop comes before every rule that could let an IPv4 packet of an agent VNet go on.
    head = [registry_rule(address) for address in model.registry]
    if parsed.chains.get(FROM_CHAIN, {"rules": []})["rules"][1:1 + len(head)] != head:
        errors.append(f"chain {FROM_CHAIN}: after the IPv6 drop the first rules must be the LAN registry's: {head}")

    exempt = 0
    for name, chain in parsed.chains.items():
        for rule in chain["rules"]:
            bare = _bare(rule)
            verdicts = _VERDICT.findall(bare)
            if "limit rate" in bare and verdicts:
                errors.append(f"chain {name}: a rate limit on a rule with a verdict lets the excess through: {rule}")
            if "drop" in verdicts and name not in DROP_CHAINS:
                errors.append(f"chain {name}: a drop outside {' and '.join(DROP_CHAINS)} is not logged: {rule}")
            if "accept" not in verdicts:
                continue
            if name in BASE_CHAINS or name in DROP_CHAINS:
                errors.append(f"chain {name}: an accept does not belong here: {rule}")
            if rule == DHCP_RULE and name == INPUT_CHAIN:
                exempt += 1
                continue
            dest = _DADDR.search(bare)
            if not dest:
                errors.append(f"chain {name}: an accept with no destination: {rule}")
                continue
            try:
                net = ipaddress.IPv4Network(dest.group(1), strict=True)
            except ValueError:
                errors.append(f"chain {name}: an accept whose destination is not an IPv4 address or network: {rule}")
                continue
            if net.prefixlen < 24:
                errors.append(f"chain {name}: an accept to {net}, wider than a /24: {rule}")
            for address in model.registry:
                if ipaddress.IPv4Address(address) in net:
                    errors.append(f"chain {name}: an accept to the LAN registry {address}: {rule}")
    if exempt != 1:
        errors.append(f"the DHCP rule ({DHCP_RULE}) must be in {INPUT_CHAIN} exactly once, found {exempt}")

    # Against the list built from the inputs: a rule missing, added or moved.
    expected = build_chains(model)
    for name in sorted(set(parsed.chains) - set(expected)):
        errors.append(f"unexpected chain {name}")
    for name, rules in expected.items():
        if name not in parsed.chains:
            errors.append(f"chain {name} is missing")
            continue
        actual = parsed.chains[name]["rules"]
        for rule in rules:
            if rule not in actual:
                errors.append(f"chain {name}: missing rule: {rule}")
        for rule in actual:
            if rule not in rules:
                errors.append(f"chain {name}: unexpected rule: {rule}")
        if set(actual) == set(rules) and actual != rules:
            errors.append(f"chain {name}: the rules are out of order or doubled")
    return errors


def load_model() -> Model:
    """The model of the committed inputs. Raises OuterFilterError while either still holds a null."""
    try:
        spec = relay_agent_sdn.load(complete=True)
    except relay_agent_sdn.VnetError as err:
        raise OuterFilterError(err.errors) from err
    try:
        pins = agent_pins.load(complete=True)
    except agent_pins.PinTableError as err:
        raise OuterFilterError(err.errors) from err
    try:
        identity, _vnets = relay_agent_identity.load(complete=True)
    except relay_agent_identity.IdentityError as err:
        raise OuterFilterError(err.errors) from err
    groups = agent_pins.load_yaml(agent_pins.INVENTORY)["all"]["children"]
    addresses, registry = ({name: (row or {}).get(LAN_ADDRESS) for name, row in groups[group]["hosts"].items()}
                           for group in ("pve_nodes", "registry"))
    return build_model(relay_agent_sdn.subnets(spec), pins, agent_vmids(identity), addresses, registry.values())


def check(generated=GENERATED, loader=load_model) -> tuple:
    """(exit status, lines). The committed state is one of two: inputs incomplete and nothing rendered, or
    inputs complete and `generated/` equal to a fresh render."""
    files = {NFT_FILE.name, SYSCTL_FILE.name, HASH_FILE.name, RULE_SETS.name}
    present = sorted(p.name for p in generated.iterdir()) if generated.is_dir() else []
    try:
        model = loader()
    except OuterFilterError as err:
        if present:
            return 1, [
                f"{generated} exists ({', '.join(present)}) but the inputs are not complete, so it cannot have "
                "been rendered from them:"
            ] + [f"  - {line}" for line in err.errors]
        return 0, ["the inputs are not complete yet (nulls are 'not chosen yet'); nothing is rendered, as expected"]
    try:
        wanted = {path.name: body for path, body in render_files(model).items()}
    except OuterFilterError as err:
        return 1, ["the rendered table breaks a rule:"] + [f"  - {line}" for line in err.errors]
    problems = []
    for name in sorted(files - set(present)):
        problems.append(f"{generated / name} is missing: run `python scripts/relay_agent_outer_filter.py render`")
    for name in sorted(set(present) - files):
        problems.append(f"{generated / name} is not a file this script writes")
    for name in sorted(files & set(present)):
        if (generated / name).read_bytes() != wanted[name].encode("utf-8"):
            problems.append(f"{generated / name} differs from a fresh render: render again and commit")
    if problems:
        return 1, problems
    digest = wanted[HASH_FILE.name].split()[0]
    return 0, [f"generated/ equals a fresh render for {len(model.vnets)} VNets; table sha256 {digest}"]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="the committed inputs and generated/ agree")
    sub.add_parser("render", help="write generated/ (needs complete inputs)")
    sub.add_parser("show", help="print the table (needs complete inputs)")
    args = parser.parse_args(argv)
    try:
        if args.command == "check":
            code, lines = check()
            for line in lines:
                print(line, file=sys.stderr if code else sys.stdout)
            return code
        model = load_model()
        files = render_files(model)
        if args.command == "show":
            sys.stdout.write(files[NFT_FILE])
            return 0
        GENERATED.mkdir(parents=True, exist_ok=True)
        for path, body in files.items():
            path.write_bytes(body.encode("utf-8"))
            print(f"wrote {path.relative_to(ROOT).as_posix()}")
        return 0
    except OuterFilterError as err:
        print("outer filter:", file=sys.stderr)
        for line in err.errors:
            print(f"  - {line}", file=sys.stderr)
        return 1
    except (OSError, KeyError, TypeError) as err:
        print(f"cannot read the inputs: {err!r}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
