#!/usr/bin/env python3
"""Relay agent VM firewall as code: the compiler, its checks, and the hash the host guard pins.

Stage S21b of the VM-per-agent provider plan (relay repository, docs/plans/2026-12-25-vm-provider/plan.md,
sections A5 "Network and egress" and B "S21b"). Runbook: docs/runbooks/relay-agent-vm-firewall.md.
OpenTofu module: kubernetes/infra/relay-agent-firewall/.

    python scripts/relay_agent_firewall.py check                      # what is committed is consistent
    python scripts/relay_agent_firewall.py check --require-complete   # ... and every input is set (before a plan)
    python scripts/relay_agent_firewall.py render                     # write generated/ from the inputs
    python scripts/relay_agent_firewall.py expected                   # print the expected cluster.fw fragment
    python3 relay_agent_firewall.py hash --cluster-fw /etc/pve/firewall/cluster.fw   # on a Proxmox host

It compiles three committed inputs into the variables of the OpenTofu module:

  * kubernetes/infra/relay-agent-identity/agent-pins.yaml, through scripts/edge/agent_pins.py (S20a): the estate allows;
  * kubernetes/infra/relay-agent-firewall/inputs.yaml: what the S21a host inventory and S34 supply;
  * kubernetes/infra/relay-agent-firewall/stage.json: the datacenter and host switches. In this stage the
    datacenter `enable` is 0 and every policy is ACCEPT, and this script refuses anything else.

and writes, under kubernetes/infra/relay-agent-firewall/generated/:

  * firewall.tfvars.json             every non-credential variable of the module;
  * relay-agent-egress.cluster.fw    the group and the IP set as text, for the reviewer;
  * relay-agent-egress.sha256        the hash D14's host guard compares with cluster.fw.

Nothing here opens a connection or reads a credential. `hash` uses the standard library only, so the same file
runs on a Proxmox host with no package installed; `check` and `render` need PyYAML.

The hash is not a hash of bytes. Proxmox writes cluster.fw with its own serializer, and this stage could not
read what it writes on 9.2.2. `hash` parses the `[group relay-agent-egress]` and `[IPSET agent-public-v4]`
sections into a canonical form (rule order kept, option order and comments ignored, `192.0.2.1` equal to
`192.0.2.1/32`, a missing `-log` equal to `nolog`, IP set entries sorted) and hashes that. A reordered rule, a
disabled rule, a changed log level, a missing `nomatch` or an unscoped `+agent-public-v4` all change it.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import ipaddress
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
MODULE = ROOT / "kubernetes/infra/relay-agent-firewall"
STAGE = MODULE / "stage.json"
INPUTS = MODULE / "inputs.yaml"
HOST_FACTS = ROOT / "kubernetes/infra/relay-agent-identity/host-facts.yaml"
GENERATED = MODULE / "generated"
TFVARS = GENERATED / "firewall.tfvars.json"
FRAGMENT = GENERATED / "relay-agent-egress.cluster.fw"
HASH_FILE = GENERATED / "relay-agent-egress.sha256"
AGENT_PINS = ROOT / "scripts/edge/agent_pins.py"

# The names the plan fixes (A5 "Inner layer", "Policy content"). The group name is 18 characters, which is the
# longest a Proxmox security group name may be (general knowledge, not read on 9.2.2; the plan proves it).
GROUP = "relay-agent-egress"
PUBLIC_SET = "agent-public-v4"
MANAGEMENT_SET = "management"
VM_AGENT_SET = "vm-agent-nodes"
CLUSTER_LINKS_SET = "cluster-links"
STORAGE_SET = "storage-peers"

# Plan A5 "Hard-deny set", word for word. No exception in it. scripts/tests/test_relay_agent_firewall.py holds
# a second copy typed from the plan, so a change here alone fails CI.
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

# Owner decision O14, the default: the internet except these ports: mail (25, 465, 587) and DNS over TLS (853). D17
# replaces this with an allowlist if the owner chooses one. The committed EgressPolicy has ports with no protocol, so
# each is dropped on tcp and udp. THE ONE SOURCE of three readers: this group, the host's outer table
# (scripts/relay_agent_outer_filter.py) and `exceptPorts` of what relay is told (scripts/relay_agent_site.py).
EXCEPT_PORTS = (25, 465, 587, 853)

# Port 53 goes to the VNet gateway only (EgressPolicy.resolvers: "Port 53 is allowed only to these").
DNS_PORT = 53

# An IP set of type hash:net cannot hold a /0 (general knowledge of ipset; not tested on the estate). The plan
# words the set as "0.0.0.0/0 with nomatch entries"; these two halves are the same addresses.
PUBLIC_HALVES = ("0.0.0.0/1", "128.0.0.0/1")

# The `management` IP set (plan S21b): the /23, Trusted, Mgmt, and the corosync links from the inventory.
MANAGEMENT_NETWORKS = {
    "192.168.0.0/23": "UniFi network Home, the lab LAN",
    "192.168.50.0/24": "UniFi VLAN Trusted",
    "192.168.99.0/24": "UniFi VLAN Mgmt",
}

# Every Kubernetes node address (plan "Measured on the estate": .41-.43, .47-.49 and .52). They sit inside the
# /23, so each is a `nomatch` entry of `management`, and of `cluster-links`, whose networks may be the LAN too: a node
# is admitted for 8006 only, through `vm-agent-nodes`, and only if inputs.yaml lists it.
KUBERNETES_NODES = {
    "192.168.0.41": "talos-cp1",
    "192.168.0.42": "talos-cp2",
    "192.168.0.43": "talos-cp3",
    "192.168.0.47": "agent-node-1",
    "192.168.0.48": "agent-node-2",
    "192.168.0.49": "agent-node-3",
    "192.168.0.52": "relay-worker-1",
}
# Never a VM agent node (plan S21b, RV): relay-worker-1 runs untrusted gVisor workloads.
VM_AGENT_EXCLUDED = frozenset({"192.168.0.52"})

# The only stage this script compiles. S21c changes `enable` in its own pull request and must extend this
# script on purpose; a stage.json edit alone is refused.
S21B_STAGE = {
    "stage": "S21b",
    "datacenter": {"enable": 0, "policy_in": "ACCEPT", "policy_out": "ACCEPT", "policy_forward": "ACCEPT"},
    "host": {"enable": 1, "nf_conntrack_allow_invalid": 1, "nftables": 0},
}

INPUT_KEYS = (
    "source",
    "read_at",
    "pve_firewall_version",
    "firewall_backend",
    "bridge_nf_call_iptables",
    "conntrack",
    "nics_with_firewall",
    "corosync_link_networks",
    "migration_networks",
    "storage_peers",
    "vm_agent_node_addresses",
)

# These two are in host-facts.yaml, which the hosts report and nobody types; inputs.yaml may not repeat them.
FACT_KEYS = ("corosync_link_networks", "migration_networks")

LOG_LEVELS = ("emerg", "alert", "crit", "err", "warning", "notice", "info", "debug", "nolog")
DROP_LOG = "info"


class FirewallError(Exception):
    """The inputs, the stage or the compiled policy break a rule. `errors` holds every finding."""

    def __init__(self, errors):
        super().__init__("relay agent firewall: " + "; ".join(errors))
        self.errors = list(errors)


# ---- the canonical form and the hash (standard library only; runs on the host) -------------------------------


def _canonical_address(value: str) -> str:
    """One address of a rule or an IP set entry. A bare host and its /32 are the same thing."""
    if value.startswith("+"):
        return value
    try:
        return str(ipaddress.ip_network(value, strict=True))
    except ValueError:
        return value.lower()


def canonical_rule(rule: dict) -> dict:
    out = {
        "type": str(rule["type"]).lower(),
        "action": str(rule["action"]).upper(),
        "enabled": bool(rule.get("enabled", True)),
        "log": str(rule.get("log") or "nolog").lower(),
    }
    for key in ("source", "dest"):
        if rule.get(key):
            out[key] = ",".join(_canonical_address(part.strip()) for part in str(rule[key]).split(","))
    for key in ("proto", "dport", "sport", "iface", "macro", "icmp_type"):
        if rule.get(key) is not None:
            out[key] = str(rule[key]).lower()
    return out


def canonical_entries(entries) -> list[dict]:
    out = [{"cidr": _canonical_address(e["cidr"]), "nomatch": bool(e.get("nomatch", False))} for e in entries]
    return sorted(out, key=lambda e: (e["cidr"], e["nomatch"]))


def fingerprint(rules, entries) -> str:
    """The sha256 D14 pins: the group's rules in order and the IP set's entries, in canonical form."""
    body = {
        "v": 1,
        "group": {"name": GROUP, "rules": [canonical_rule(r) for r in rules]},
        "ipset": {"name": PUBLIC_SET, "entries": canonical_entries(entries)},
    }
    text = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


_SECTION = re.compile(r"^\[\s*(\w+)(?:\s+(\S+?))?\s*\]\s*(?:#.*)?$")
_RULE = re.compile(r"^(\|)?\s*(IN|OUT|FORWARD)\s+(\S+)(.*)$", re.IGNORECASE)
_MACRO = re.compile(r"^([^()\s]+)\(([A-Za-z]+)\)$")
_OPTION = {
    "i": "iface",
    "iface": "iface",
    "source": "source",
    "dest": "dest",
    "p": "proto",
    "proto": "proto",
    "dport": "dport",
    "sport": "sport",
    "log": "log",
    "icmp-type": "icmp_type",
}


def _parse_rule(line: str, where: str) -> dict:
    match = _RULE.match(line)
    if not match:
        raise FirewallError([f"{where}: not a rule line: {line!r}"])
    disabled, direction, action, rest = match.groups()
    rule = {"type": direction.lower(), "enabled": disabled is None}
    macro = _MACRO.match(action)
    if macro:
        rule["macro"], rule["action"] = macro.group(1), macro.group(2).upper()
    else:
        rule["action"] = action.upper()
    if rule["action"] not in ("ACCEPT", "DROP", "REJECT"):
        raise FirewallError([f"{where}: action {action!r} is not ACCEPT, DROP or REJECT"])
    tokens = rest.split("#", 1)[0].split()
    if len(tokens) % 2:
        raise FirewallError([f"{where}: an option has no value: {line!r}"])
    for flag, value in zip(tokens[0::2], tokens[1::2]):
        name = _OPTION.get(flag.lstrip("-")) if flag.startswith("-") else None
        if name is None:
            raise FirewallError([f"{where}: unknown rule option {flag!r}"])
        if name in rule:
            raise FirewallError([f"{where}: option {flag!r} is given twice"])
        rule[name] = value
    return rule


def parse_cluster_fw(text: str) -> tuple[list[dict], list[dict]]:
    """The rules of `[group relay-agent-egress]` and the entries of `[IPSET agent-public-v4]`, from the text of
    a cluster.fw. Raises if either section is missing or present twice, or a line in them cannot be read:
    the caller is a guard, and a guard that cannot read its input must not report a match."""
    rules: list[dict] | None = None
    entries: list[dict] | None = None
    target = None
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        header = _SECTION.match(line)
        if header:
            kind, name = header.group(1).lower(), header.group(2)
            target = None
            if kind == "group" and name is not None and name.lower() == GROUP:
                if rules is not None:
                    raise FirewallError([f"line {number}: [group {GROUP}] appears twice"])
                rules, target = [], "group"
            elif kind == "ipset" and name is not None and name.lower() == PUBLIC_SET:
                if entries is not None:
                    raise FirewallError([f"line {number}: [IPSET {PUBLIC_SET}] appears twice"])
                entries, target = [], "ipset"
            continue
        if target == "group":
            rules.append(_parse_rule(line, f"line {number}"))
        elif target == "ipset":
            body = line.split("#", 1)[0].strip()
            nomatch = body.startswith("!")
            cidr = body.lstrip("!").strip()
            if not cidr or " " in cidr:
                raise FirewallError([f"line {number}: not an IP set entry: {line!r}"])
            entries.append({"cidr": cidr, "nomatch": nomatch})
    missing = [label for label, found in ((f"[group {GROUP}]", rules), (f"[IPSET {PUBLIC_SET}]", entries))
               if found is None]
    if missing:
        raise FirewallError([f"{', '.join(missing)} not found"])
    return rules, entries


def hash_cluster_fw(text: str) -> str:
    rules, entries = parse_cluster_fw(text)
    return fingerprint(rules, entries)


# ---- the compiler ---------------------------------------------------------------------------------------------


def _drop(comment: str, **fields) -> dict:
    return {"type": "out", "action": "DROP", **fields, "log": DROP_LOG, "comment": comment}


def _accept(comment: str, **fields) -> dict:
    return {"type": "out", "action": "ACCEPT", **fields, "log": "nolog", "comment": comment}


def build_group(allows_by_node: dict) -> list[dict]:
    """The rules of `relay-agent-egress`, in the order of plan A5 "Policy content, in order".

    allows_by_node   {node: [(address, proto, port), ...]}: agent_pins.group_allows() for every Proxmox host.
    """
    pins: list[tuple[str, str, int]] = []
    resolvers: list[tuple[str, str, str, int]] = []
    for node in sorted(allows_by_node):
        for address, proto, port in allows_by_node[node]:
            if port == DNS_PORT:
                if (node, address, proto, port) not in resolvers:
                    resolvers.append((node, address, proto, port))
            elif (address, proto, port) not in pins:
                pins.append((address, proto, port))

    rules = [_drop("A5.1 drop all IPv6", dest="::/0")]
    for address, proto, port in pins:
        rules.append(_accept(f"A5.2 estate pin {address} {proto}/{port}",
                             dest=f"{address}/32", proto=proto, dport=str(port)))
    for node, address, proto, port in resolvers:
        rules.append(_accept(f"A5.3 DNS to the VNet gateway of {node}",
                             dest=f"{address}/32", proto=proto, dport=str(port)))
    for proto in ("udp", "tcp"):
        rules.append(_drop(f"A5.3 no other resolver, {proto}", proto=proto, dport=str(DNS_PORT)))
    for cidr in HARD_DENY:
        rules.append(_drop(f"A5.4 hard-deny {cidr}", dest=cidr))
    for port in EXCEPT_PORTS:
        for proto in ("tcp", "udp"):
            rules.append(_drop(f"A5.5 excepted port {port}, {proto}", proto=proto, dport=str(port)))
    rules.append(_accept("A5.5 the internet, IPv4 only, hard-deny set excluded", dest=f"+dc/{PUBLIC_SET}"))
    rules.append(_drop("A5.6 default drop"))
    return rules


def build_public_set() -> list[dict]:
    entries = [{"cidr": cidr, "nomatch": False, "comment": "half of 0.0.0.0/0"} for cidr in PUBLIC_HALVES]
    entries += [{"cidr": cidr, "nomatch": True, "comment": "hard-deny"} for cidr in HARD_DENY]
    return entries


def _network(value, where, errors, *, host=False):
    if not isinstance(value, str):
        errors.append(f"{where}: must be a string, got {type(value).__name__}")
        return None
    try:
        net = ipaddress.ip_network(value, strict=True)
    except ValueError:
        errors.append(f"{where}: {value!r} is not a network in canonical form")
        return None
    if net.version != 4:
        errors.append(f"{where}: {value} is IPv6; the estate's host networks here are IPv4")
        return None
    if host and net.prefixlen != 32:
        errors.append(f"{where}: {value} must be one host address")
        return None
    if not host and "/" not in value:
        errors.append(f"{where}: {value} needs a prefix length")
        return None
    if str(net) != value:
        errors.append(f"{where}: {value!r} is not a network in canonical form ({net})")
        return None
    if net.prefixlen < 8:
        errors.append(f"{where}: {value} is wider than a /8; that is not a link network")
        return None
    return net


def unset_inputs(inputs) -> list[str]:
    """The keys of inputs.yaml that are still null."""
    if not isinstance(inputs, dict):
        return list(INPUT_KEYS)
    return [key for key in INPUT_KEYS if inputs.get(key) is None]


def validate_inputs(inputs, nodes, gateways, *, incomplete=False) -> tuple[list[str], list[str]]:
    """(errors, warnings) for an inputs.yaml. Every value that is set is checked, whatever else is missing.

    nodes        the Proxmox host names
    gateways     {node: VNet gateway address}; the agent /24s are derived from them
    incomplete   a key that is not set is no error here: the caller reports it apart (`unset_inputs`)
    """
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(inputs, dict):
        return ["inputs.yaml must be a mapping"], warnings
    if inputs.get("version") != 1:
        errors.append(f"version {inputs.get('version')!r}: this compiler knows version 1")
    for key in sorted(set(inputs) - set(INPUT_KEYS) - {"version"}):
        errors.append(f"unknown key {key!r}")
    unset = unset_inputs(inputs)
    if not incomplete:
        errors += [f"{key} is not set" for key in unset]

    for key in ("source", "read_at", "pve_firewall_version"):
        if key not in unset and (not isinstance(inputs[key], str) or not inputs[key].strip()):
            errors.append(f"{key} must be a non-empty string")

    if "firewall_backend" not in unset and inputs["firewall_backend"] != "iptables":
        errors.append(f"firewall_backend is {inputs['firewall_backend']!r}: this stage is written for the iptables "
                      "backend and sets nftables: 0 in each host.fw (plan S21b). If a host already runs the "
                      "nftables backend, applying this would switch it. Stop and take it to the owner")

    for key in ("bridge_nf_call_iptables", "conntrack"):
        if key in unset:
            continue
        value = inputs[key]
        if not isinstance(value, dict) or set(value) != set(nodes):
            errors.append(f"{key} must have one entry per Proxmox host ({', '.join(nodes)})")
            continue
        for node in nodes:
            entry = value[node]
            if key == "bridge_nf_call_iptables":
                if entry not in (0, 1):
                    errors.append(f"bridge_nf_call_iptables.{node} must be 0 or 1")
            elif (not isinstance(entry, dict) or set(entry) != {"count", "max"}
                    or not all(isinstance(entry[k], int) and not isinstance(entry[k], bool) for k in entry)):
                errors.append(f"conntrack.{node} must be {{count: N, max: N}}")
            elif entry["count"] * 2 >= entry["max"]:
                warnings.append(f"conntrack on {node} is {entry['count']} of {entry['max']}: at or above half. S21c "
                                "requires it below half before the enable")

    nics = inputs.get("nics_with_firewall")
    if "nics_with_firewall" in unset:
        pass
    elif not isinstance(nics, list):
        errors.append("nics_with_firewall must be a list (empty if no NIC has firewall=1)")
    else:
        for i, nic in enumerate(nics):
            keys = {"node", "vmid", "nic", "explained"}
            if not isinstance(nic, dict) or set(nic) != keys or not str(nic["explained"] or "").strip():
                errors.append(f"nics_with_firewall[{i}] must be {{node, vmid, nic, explained}} with a reason: the "
                              "datacenter enable of S21c starts filtering that NIC")
            else:
                warnings.append(f"NIC {nic['nic']} of VM {nic['vmid']} on {nic['node']} has firewall=1 "
                                f"({nic['explained']}). Nothing changes for it now; S21c filters it")

    agent_nets = [ipaddress.ip_network(f"{address}/24", strict=False) for address in gateways.values()]
    for key in ("corosync_link_networks", "migration_networks"):
        if key in unset:
            continue
        value = inputs[key]
        if not isinstance(value, list) or not value:
            errors.append(f"{key} must be a non-empty list of networks")
            continue
        if len(set(map(str, value))) != len(value):
            errors.append(f"{key} lists a network twice")
        for i, item in enumerate(value):
            net = _network(item, f"{key}[{i}]", errors)
            if net is None:
                continue
            for agent in agent_nets:
                if net.overlaps(agent):
                    errors.append(f"{key}[{i}] {net} overlaps the agent VNet {agent}")
            node = KUBERNETES_NODES.get(str(net.network_address)) if net.prefixlen == 32 else None
            if node:
                errors.append(f"{key}[{i}]: {net} is a Kubernetes node ({node}), not a network of the hosts")

    peers = inputs.get("storage_peers")
    if "storage_peers" in unset:
        pass
    elif not isinstance(peers, list) or not peers:
        errors.append("storage_peers must be a non-empty list: the control-plane disks are on the NAS (ADR 0043)")
    else:
        seen = set()
        for i, peer in enumerate(peers):
            if not isinstance(peer, dict) or set(peer) != {"address", "what"} or not str(peer["what"] or "").strip():
                errors.append(f"storage_peers[{i}] must be {{address, what}}")
                continue
            net = _network(f"{peer['address']}/32" if isinstance(peer["address"], str) else peer["address"],
                           f"storage_peers[{i}].address", errors, host=True)
            if net is None:
                continue
            if peer["address"] in seen:
                errors.append(f"storage_peers[{i}]: {peer['address']} is listed twice")
            seen.add(peer["address"])
            if any(net.subnet_of(agent) for agent in agent_nets):
                errors.append(f"storage_peers[{i}]: {peer['address']} is inside an agent VNet")
            if peer["address"] in KUBERNETES_NODES:
                errors.append(f"storage_peers[{i}]: {peer['address']} is a Kubernetes node "
                              f"({KUBERNETES_NODES[peer['address']]}); a storage peer is admitted on every port")

    agents = inputs.get("vm_agent_node_addresses")
    if "vm_agent_node_addresses" in unset:
        pass
    elif not isinstance(agents, list):
        errors.append("vm_agent_node_addresses must be a list (empty until S34 names the nodes)")
    else:
        if len(set(map(str, agents))) != len(agents):
            errors.append("vm_agent_node_addresses lists an address twice")
        for i, address in enumerate(agents):
            if isinstance(address, str) and address in VM_AGENT_EXCLUDED:
                errors.append(f"vm_agent_node_addresses[{i}]: {address} ({KUBERNETES_NODES[address]}) is never a VM "
                              "agent node (plan S21b)")
            elif not isinstance(address, str) or address not in KUBERNETES_NODES:
                errors.append(f"vm_agent_node_addresses[{i}]: {address!r} is not a Kubernetes node address "
                              f"({', '.join(sorted(KUBERNETES_NODES))})")
        if not agents:
            warnings.append("vm_agent_node_addresses is empty: no Kubernetes node is admitted to 8006 by rule. "
                            "It must be filled before any host input policy becomes DROP (S21d)")
    return errors, warnings


def verify_stage(stage) -> list[str]:
    """Why stage.json is not the S21b stage. Empty means it is."""
    errors = []
    if not isinstance(stage, dict) or set(stage) != set(S21B_STAGE):
        return [f"stage.json must have exactly the keys {sorted(S21B_STAGE)}"]
    if stage["stage"] != "S21b":
        errors.append(f"stage is {stage['stage']!r}: this compiler builds S21b only. S21c extends it in its own "
                      "pull request")
    for section in ("datacenter", "host"):
        want, got = S21B_STAGE[section], stage[section]
        if not isinstance(got, dict) or set(got) != set(want):
            errors.append(f"stage.json {section} must have exactly the keys {sorted(want)}")
            continue
        for key, value in want.items():
            if got[key] != value or isinstance(got[key], bool):
                errors.append(f"stage.json {section}.{key} is {got[key]!r}; S21b requires {value!r}")
    return errors


def _dest_networks(rule):
    """The IPv4 networks a rule's `dest` names, or None if any part is not a literal IPv4 network."""
    out = []
    for part in str(rule.get("dest") or "").split(","):
        try:
            net = ipaddress.ip_network(part.strip(), strict=True)
        except ValueError:
            return None
        if net.version != 4:
            return None
        out.append(net)
    return out or None


def verify_group(rules, entries) -> list[str]:
    """Why the group and the IP set are not the policy of plan A5. Empty means they are."""
    errors = []
    if not rules:
        return ["the group has no rule"]
    first = rules[0]
    if not (first["type"] == "out" and first["action"] == "DROP" and first.get("dest") == "::/0"
            and not first.get("proto") and not first.get("dport")):
        errors.append("the first rule is not the IPv6 drop (OUT DROP -dest ::/0)")
    public = f"+dc/{PUBLIC_SET}"
    public_at = [i for i, r in enumerate(rules) if r["action"] == "ACCEPT" and r.get("dest") == public]
    if len(public_at) != 1:
        errors.append(f"there must be exactly one ACCEPT to {public}, found {len(public_at)}")
    internet = public_at[0] if public_at else len(rules)
    deny_at, literal_accepts = {}, []
    for i, rule in enumerate(rules):
        where = f"rule {i + 1}"
        if rule["type"] != "out":
            errors.append(f"{where}: type {rule['type']!r}; the group holds egress rules only, ingress is deny-all")
        if rule.get("enabled", True) is not True:
            errors.append(f"{where}: disabled")
        if rule.get("source") or rule.get("iface") or rule.get("macro") or rule.get("sport"):
            errors.append(f"{where}: source, sport, iface and macro are not used in this group")
        if rule.get("log") not in LOG_LEVELS:
            errors.append(f"{where}: log {rule.get('log')!r} is not a Proxmox log level")
        if rule["action"] == "ACCEPT":
            if i == internet:
                if rule.get("proto") or rule.get("dport"):
                    errors.append(f"{where}: the internet allow carries no protocol or port")
                continue
            nets = _dest_networks(rule)
            if nets is None:
                errors.append(f"{where}: ACCEPT with no IPv4 destination")
                continue
            if (len(nets) != 1 or nets[0].prefixlen != 32 or rule.get("proto") not in ("tcp", "udp")
                    or not str(rule.get("dport") or "").isdigit()):
                errors.append(f"{where}: an estate allow is one /32, one protocol and one port")
                continue
            literal_accepts.append((i, nets[0], rule["proto"], int(rule["dport"])))
        elif rule["action"] == "DROP":
            if rule.get("log") == "nolog":
                errors.append(f"{where}: a drop with no log (plan S21b: log on NIC-level drops)")
            nets = _dest_networks(rule)
            if nets and not rule.get("proto") and not rule.get("dport"):
                for net in nets:
                    deny_at[str(net)] = i
        else:
            errors.append(f"{where}: action {rule['action']!r}; the group uses ACCEPT and DROP")

    if set(deny_at) != set(HARD_DENY):
        errors.append(f"the hard-deny drops are {sorted(deny_at)}; plan A5 has {sorted(HARD_DENY)}")
    for i, net, _proto, _port in literal_accepts:
        if deny_at and i > min(deny_at.values()):
            errors.append(f"rule {i + 1}: an estate allow after a hard-deny drop")
        if not any(net.subnet_of(ipaddress.ip_network(deny)) for deny in HARD_DENY):
            errors.append(f"rule {i + 1}: {net} is a public address; estate allows are estate addresses")
    if deny_at and max(deny_at.values()) > internet:
        errors.append("a hard-deny drop sits after the internet allow")

    def bare_port_drop(proto, port):
        return [i for i, r in enumerate(rules) if r["action"] == "DROP" and not r.get("dest")
                and r.get("proto") == proto and r.get("dport") == str(port)]

    for proto in ("udp", "tcp"):
        at = bare_port_drop(proto, DNS_PORT)
        resolver_at = [i for i, _n, p, port in literal_accepts if port == DNS_PORT and p == proto]
        if not at or at[0] > internet or any(i > at[0] for i in resolver_at):
            errors.append(f"no drop of {proto}/53 between the resolver allows and the internet allow")
        if not resolver_at:
            errors.append(f"no VNet gateway is allowed on {proto}/53")
        for port in EXCEPT_PORTS:
            at = bare_port_drop(proto, port)
            if not at or at[0] > internet:
                errors.append(f"no drop of {proto}/{port} before the internet allow (O14)")
    last = rules[-1]
    if not (last["action"] == "DROP" and not any(last.get(k) for k in ("dest", "proto", "dport"))):
        errors.append("the last rule is not the default drop")

    matches = [ipaddress.ip_network(e["cidr"]) for e in entries if not e.get("nomatch")]
    nomatch = {e["cidr"] for e in entries if e.get("nomatch")}
    if any(net.version != 4 for net in matches) or any(net.prefixlen == 0 for net in matches):
        errors.append(f"{PUBLIC_SET}: an entry is IPv6 or a /0 (hash:net cannot hold a /0)")
    elif list(ipaddress.collapse_addresses(matches)) != [ipaddress.ip_network("0.0.0.0/0")]:
        errors.append(f"{PUBLIC_SET}: the matching entries do not cover exactly 0.0.0.0/0")
    if nomatch != set(HARD_DENY):
        errors.append(f"{PUBLIC_SET}: the nomatch entries are {sorted(nomatch)}; plan A5 has {sorted(HARD_DENY)}")
    return errors


def repeated_cidrs(ipsets) -> list[str]:
    """Every CIDR that a set holds twice, `nomatch` or not. Proxmox refuses the second one, and the provider writes a
    set entry by entry: the apply would stop with the set half written."""
    errors = []
    for name, value in ipsets.items():
        cidrs = [_canonical_address(entry["cidr"]) for entry in value["cidrs"]]
        repeated = sorted({cidr for cidr in cidrs if cidrs.count(cidr) > 1})
        errors += [f"the set {name} would hold {cidr} twice" for cidr in repeated]
    return errors


def build_model(stage, inputs, nodes, allows_by_node) -> dict:
    """Everything the OpenTofu module is given, plus the hash. Raises FirewallError on any broken rule."""
    errors = verify_stage(stage)
    if set(allows_by_node) != set(nodes):
        errors.append(f"the pin table must give allows for every Proxmox host ({', '.join(nodes)})")
    if errors:
        raise FirewallError(errors)
    gateways = {}
    for node, allows in allows_by_node.items():
        found = {address for address, _proto, port in allows if port == DNS_PORT}
        if len(found) != 1:
            raise FirewallError([f"{node}: expected one VNet gateway on port 53, got {sorted(found)}"])
        gateways[node] = found.pop()
    errors, warnings = validate_inputs(inputs, nodes, gateways)
    if errors:
        raise FirewallError(errors)

    rules = build_group(allows_by_node)
    entries = build_public_set()
    errors = verify_group(rules, entries)
    if errors:
        raise FirewallError(errors)

    corosync = list(inputs["corosync_link_networks"])
    links = corosync + [n for n in inputs["migration_networks"] if n not in corosync]
    # A link network may be the LAN, and then the Kubernetes nodes are inside it. So each set that holds a network of
    # the hosts carries these entries: a node reaches 8006 at most, and through `vm-agent-nodes` only.
    node_exclusions = [{"cidr": f"{address}/32", "nomatch": True, "comment": f"Kubernetes node {name}"}
                       for address, name in KUBERNETES_NODES.items()]
    ipsets = {
        MANAGEMENT_SET: {
            "comment": "Who may reach the hosts' UI, API and SSH. S21b; changed by pull request only",
            "cidrs": (
                [{"cidr": net, "nomatch": False, "comment": why} for net, why in MANAGEMENT_NETWORKS.items()]
                + [{"cidr": net, "nomatch": False, "comment": "corosync link"} for net in corosync
                   if net not in MANAGEMENT_NETWORKS]
                + node_exclusions
            ),
        },
        VM_AGENT_SET: {
            "comment": "Kubernetes nodes that may run the Relay VM agent: 8006 only",
            "cidrs": [{"cidr": f"{address}/32", "nomatch": False, "comment": KUBERNETES_NODES[address]}
                      for address in inputs["vm_agent_node_addresses"]],
        },
        CLUSTER_LINKS_SET: {
            "comment": "Corosync and migration networks between the hosts",
            "cidrs": (
                [{"cidr": net, "nomatch": False,
                  "comment": "corosync link" if net in corosync else "migration network"} for net in links]
                + node_exclusions
            ),
        },
        STORAGE_SET: {
            "comment": "NFS and iSCSI endpoints of the NAS; the control-plane disks are there",
            "cidrs": [{"cidr": f"{peer['address']}/32", "nomatch": False, "comment": str(peer["what"])}
                      for peer in inputs["storage_peers"]],
        },
        PUBLIC_SET: {
            "comment": "Every IPv4 address except the hard-deny set. Hashed with the group (D14)",
            "cidrs": entries,
        },
    }
    errors = repeated_cidrs(ipsets)
    if errors:
        raise FirewallError(errors)

    def host_rule(kind, comment, **fields):
        return {"type": kind, "action": "ACCEPT", **fields, "log": "nolog", "comment": comment}

    host_rules = [
        host_rule("in", "UI and API from management", source=f"+dc/{MANAGEMENT_SET}", proto="tcp", dport="8006"),
        host_rule("in", "API from the VM agent nodes, 8006 only", source=f"+dc/{VM_AGENT_SET}", proto="tcp",
                  dport="8006"),
        host_rule("in", "SSH from management", source=f"+dc/{MANAGEMENT_SET}", proto="tcp", dport="22"),
        host_rule("in", "SSH between hosts (migration)", source=f"+dc/{CLUSTER_LINKS_SET}", proto="tcp",
                  dport="22"),
        host_rule("in", "corosync", source=f"+dc/{CLUSTER_LINKS_SET}", proto="udp", dport="5405:5412"),
        host_rule("out", "corosync", dest=f"+dc/{CLUSTER_LINKS_SET}", proto="udp", dport="5405:5412"),
        host_rule("in", "live migration", source=f"+dc/{CLUSTER_LINKS_SET}", proto="tcp", dport="60000:60050"),
        host_rule("out", "live migration", dest=f"+dc/{CLUSTER_LINKS_SET}", proto="tcp", dport="60000:60050"),
        host_rule("in", "NFS and iSCSI peer", source=f"+dc/{STORAGE_SET}"),
        host_rule("out", "NFS and iSCSI peer", dest=f"+dc/{STORAGE_SET}"),
    ]

    datacenter, host = stage["datacenter"], stage["host"]
    tfvars = {
        "datacenter": {
            "enable": bool(datacenter["enable"]),
            "policy_in": datacenter["policy_in"],
            "policy_out": datacenter["policy_out"],
            "policy_forward": datacenter["policy_forward"],
        },
        "host_options": {
            "enable": bool(host["enable"]),
            "nf_conntrack_allow_invalid": bool(host["nf_conntrack_allow_invalid"]),
            "nftables": bool(host["nftables"]),
        },
        "pve_nodes": list(nodes),
        "ipsets": ipsets,
        "host_rules": host_rules,
        "agent_group": {
            "name": GROUP,
            "comment": "Relay agent VM egress, plan A5. Hashed (D14); changed by pull request only",
            "rules": rules,
        },
        "relay_agent_egress_sha256": fingerprint(rules, entries),
    }
    return {"tfvars": tfvars, "rules": rules, "entries": entries, "hash": tfvars["relay_agent_egress_sha256"],
            "warnings": warnings}


def _rule_text(rule) -> str:
    parts = [("" if rule.get("enabled", True) else "|") + rule["type"].upper(), rule["action"]]
    for flag, key in (("-source", "source"), ("-dest", "dest"), ("-p", "proto"), ("-dport", "dport")):
        if rule.get(key):
            parts += [flag, str(rule[key])]
    parts += ["-log", rule.get("log") or "nolog"]
    return " ".join(parts) + (f" # {rule['comment']}" if rule.get("comment") else "")


def render_fragment(rules, entries) -> str:
    """The group and the IP set as cluster.fw text. Written for the reviewer; Proxmox's own bytes may differ in
    spacing and option order, which the hash ignores."""
    lines = [
        "# GENERATED by scripts/relay_agent_firewall.py render. Do not edit; do not copy to a host.",
        "# What the two hashed sections of /etc/pve/firewall/cluster.fw are expected to say (S21b, D14).",
        "",
        f"[IPSET {PUBLIC_SET}]",
        "",
    ]
    lines += [("!" if e.get("nomatch") else "") + e["cidr"] + (f" # {e['comment']}" if e.get("comment") else "")
              for e in entries]
    lines += ["", f"[group {GROUP}]", ""]
    lines += [_rule_text(rule) for rule in rules]
    return "\n".join(lines) + "\n"


def render_files(model) -> dict:
    """{path: text} of the three generated files."""
    return {
        TFVARS: json.dumps(model["tfvars"], indent=2) + "\n",
        FRAGMENT: render_fragment(model["rules"], model["entries"]),
        HASH_FILE: model["hash"] + "\n",
    }


# ---- the committed files --------------------------------------------------------------------------------------


def _agent_pins():
    spec = importlib.util.spec_from_file_location("agent_pins", AGENT_PINS)
    module = importlib.util.module_from_spec(spec)
    old, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = old
    return module


def load_stage(path=STAGE):
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


def load_inputs(path=INPUTS, facts_path=HOST_FACTS):
    """inputs.yaml, with the cluster's link networks from host-facts.yaml. Not reported yet is [] there and null here.
    Their form is checked here, before the reader of the pin table takes the same two lists."""
    import yaml  # not needed by `hash`, which must run on a host with the standard library only

    inputs = yaml.safe_load(pathlib.Path(path).read_text(encoding="utf-8"))
    if isinstance(inputs, dict):
        repeated = sorted(set(inputs) & set(FACT_KEYS))
        if repeated:
            raise FirewallError([f"inputs.yaml: {key} is read from {pathlib.Path(facts_path).name}" for key in repeated])
        facts, errors = yaml.safe_load(pathlib.Path(facts_path).read_text(encoding="utf-8")), []
        if not isinstance(facts, dict) or not set(FACT_KEYS) <= set(facts):
            raise FirewallError([f"{pathlib.Path(facts_path).name} must be a mapping that holds {', '.join(FACT_KEYS)}"])
        for key in FACT_KEYS:
            where = f"{pathlib.Path(facts_path).name}: {key}"
            if not isinstance(facts[key], list):
                errors.append(f"{where} must be a list of networks, got {type(facts[key]).__name__}")
                continue
            for i, item in enumerate(facts[key]):
                _network(item, f"{where}[{i}]", errors)
        if errors:
            raise FirewallError(errors)
        inputs = {**inputs, **{key: facts[key] or None for key in FACT_KEYS}}
    return inputs


def compile_committed() -> dict:
    """The model from the committed pin table, inputs and stage. The pin table is read in its complete form."""
    inputs = load_inputs()  # first: it refuses a wrong host-facts.yaml, which the reader of the pin table stops at
    pins = _agent_pins()
    try:
        table = pins.load(complete=True)
    except pins.PinTableError as exc:
        raise FirewallError([f"pin table: {line}" for line in exc.errors]) from exc
    nodes = pins.pve_nodes(pins.load_yaml(pins.INVENTORY))
    allows = {node: pins.group_allows(table, node) for node in nodes}
    return build_model(load_stage(), inputs, nodes, allows)


def committed_hosts() -> tuple[list[str], dict]:
    """(the Proxmox host names, {node: VNet gateway address}) of the committed files. A gateway that is not decided is
    left out: this is what the inputs are compared with while they are incomplete."""
    pins = _agent_pins()
    try:
        table = pins.load()
    except pins.PinTableError as exc:
        raise FirewallError([f"pin table: {line}" for line in exc.errors]) from exc
    gateways = {row["node"]: row["address"] for row in table["pins"]
                if row["kind"] == "vnet-gateway" and row["address"] is not None}
    return pins.pve_nodes(pins.load_yaml(pins.INVENTORY)), gateways


def check(require_complete: bool) -> tuple[int, list[str]]:
    """(exit code, lines). Incomplete inputs pass unless require_complete, but then nothing may be generated. A value
    that is set and wrong is refused in both cases."""
    lines: list[str] = []
    errors = verify_stage(load_stage())
    try:
        inputs = load_inputs()
    except FirewallError as exc:
        return 1, [f"REFUSED: {line}" for line in errors + exc.errors]
    if isinstance(inputs, dict):
        errors += [f"inputs.yaml: unknown key {key!r}" for key in sorted(set(inputs) - set(INPUT_KEYS) - {"version"})]
    else:
        errors.append("inputs.yaml must be a mapping")
    if errors:
        return 1, [f"REFUSED: {line}" for line in errors]
    unset = unset_inputs(inputs)
    present = [p for p in (TFVARS, FRAGMENT, HASH_FILE) if p.exists()]
    if unset:
        if present:
            names = ", ".join(p.name for p in present)
            return 1, [f"REFUSED: generated/ holds {names} but inputs.yaml is incomplete ({', '.join(unset)}). "
                       "A hash compiled from incomplete inputs must not be committed"]
        try:
            errors, warnings = validate_inputs(inputs, *committed_hosts(), incomplete=True)
        except FirewallError as exc:
            errors, warnings = exc.errors, []
        if errors:
            return 1, [f"REFUSED: {line}" for line in errors]
        lines += [f"WARNING: {line}" for line in warnings]
        lines.append(f"stage OK (S21b: datacenter enable 0, policies ACCEPT). inputs.yaml is INCOMPLETE: "
                     f"{', '.join(unset)} not set. Nothing is generated and nothing can be planned")
        return (1 if require_complete else 0), lines
    try:
        model = compile_committed()
    except FirewallError as exc:
        return 1, [f"REFUSED: {line}" for line in exc.errors]
    lines += [f"WARNING: {line}" for line in model["warnings"]]
    for path, text in render_files(model).items():
        if not path.exists():
            errors.append(f"{path.relative_to(ROOT).as_posix()} is missing: run `render` and commit it")
        elif path.read_text(encoding="utf-8") != text:
            errors.append(f"{path.relative_to(ROOT).as_posix()} is stale: run `render` and commit it")
    if errors:
        return 1, lines + [f"REFUSED: {line}" for line in errors]
    lines.append(f"relay agent firewall OK: stage S21b, {len(model['rules'])} group rules, hash {model['hash']}")
    return 0, lines


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_check = sub.add_parser("check", help="the committed stage, inputs and generated files are consistent")
    p_check.add_argument("--require-complete", action="store_true",
                         help="also refuse unset inputs (use before `tofu plan`)")
    sub.add_parser("render", help="write generated/ from the committed inputs")
    sub.add_parser("expected", help="print the expected cluster.fw fragment")
    p_hash = sub.add_parser("hash", help="print the hash of the two sections of a cluster.fw")
    p_hash.add_argument("--cluster-fw", required=True, help="path of a cluster.fw, or - for standard input")
    p_hash.add_argument("--expect", help="a hash; exit 1 if the file's differs")
    args = ap.parse_args(argv)

    try:
        if args.cmd == "hash":
            expected = None if args.expect is None else args.expect.strip().lower()
            if expected is not None and not re.fullmatch(r"[0-9a-f]{64}", expected):
                raise FirewallError([f"--expect must be a sha256 of 64 hexadecimal characters, got {expected!r}. An empty "
                                     "one means that the file with the hash is not there; nothing was compared"])
            text = (sys.stdin.read() if args.cluster_fw == "-"
                    else pathlib.Path(args.cluster_fw).read_text(encoding="utf-8"))
            found = hash_cluster_fw(text)
            print(found)
            if expected is not None and found != expected:
                print(f"MISMATCH: expected {expected}", file=sys.stderr)
                return 1
            return 0
        if args.cmd == "check":
            code, lines = check(args.require_complete)
            for line in lines:
                print(line, file=sys.stderr if line.startswith("REFUSED") else sys.stdout)
            return code
        model = compile_committed()
        for line in model["warnings"]:
            print(f"WARNING: {line}", file=sys.stderr)
        if args.cmd == "expected":
            sys.stdout.write(render_fragment(model["rules"], model["entries"]))
            return 0
        GENERATED.mkdir(exist_ok=True)
        for path, text in render_files(model).items():
            with open(path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
            print(f"wrote {path.relative_to(ROOT).as_posix()}")
        print(f"hash {model['hash']}")
        return 0
    except FirewallError as exc:
        for line in exc.errors:
            print(f"REFUSED: {line}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
