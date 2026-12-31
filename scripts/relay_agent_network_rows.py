#!/usr/bin/env python3
"""What the network rows of the Relay agent VM's probe ask for, and what the host's outer table has to have counted then.

scripts/relay_agent_site.py writes both into kubernetes/apps/relay-agent-jobs/probe-config.yaml. This module only computes
them, from the files that own the addresses and the names:

  THE PROBE'S SETTINGS (relay: scripts/fleet-parity-probe.mjs, "Config file")
    dns        the gateway of the test VM's host, and the resolvers that must not answer
    edge       the edge, the three names an agent VM is served, and EVERY other name the edge serves to the LAN: each must
               be refused, whatever SNI comes with it. Without edge-canary, which answers everybody by design. A wildcard
               stands for one name under it, the one the edge's own smoke test asks for.
    openbao    the OpenBao NodePort on each control plane
    denyLive   denied destinations on which something really listens. An address on which nothing answers looks denied
               from everywhere. While the hosts, the control planes and the registry move, each stands here with both of its
               addresses (`places`), and something listens on one of the two. The probe does not check that: a row does not run without
               an entry here, and each entry must be blocked like every other target, but none has to answer anybody. So an
               address where nobody lives does no harm in the list. That it was dropped, only `counted` shows.

  THE PROOF (docs/runbooks/relay-agent-outer-filter.md, "The watch")
    counted    a connection that does not come about shows no policy by itself: the target may be off, or somebody else may
               have answered with a reset. So the Jobs read the counters of the outer table before and after the rows, and
               each group of rules here must have counted exactly one packet for each attempt that only it can drop: no
               target can stand for another one (the driver makes an attempt one packet, ONE_PACKET_MS).
    quiet      rules that must have counted nothing: an answer that came back from a destination no agent VM may reach.
    table_id   which table that has to be. The host reports the same number for the one it has loaded.

FAIL CLOSED: a target that the committed table does not drop is a problem here, before anything runs.
"""
import hashlib
import ipaddress
import json
import pathlib
import re
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "edge"))
import relay_agent_outer_filter as outer  # noqa: E402
import render as edge_render  # noqa: E402
from agent_pins import places  # noqa: E402

EDGE_PINS = "kubernetes/infra/relay-agent-identity/agent-pins.yaml"
EDGE_NAMES = "kubernetes/edge/hostnames.yaml"
LAN_HOSTS = "kubernetes/edge/lan-hosts.json"
OPENBAO = "kubernetes/apps/infrastructure/security/openbao/openbao-lan.yaml"
CLUSTER = "kubernetes/infra/variables.tf"
REGISTRY = "ansible/roles/registry_zot/defaults/main.yml"
TABLE = "ansible/roles/relay_agent_outer_filter/files/generated/relay-agent-outer.nft"
SOURCES = (EDGE_NAMES, LAN_HOSTS, OPENBAO, CLUSTER, REGISTRY, TABLE)

THREE = ("relay", "git", "router")  # relay's EDGE_HOSTS: what the edge serves an agent VM
ANSWERS_EVERYBODY = "edge-canary"
OTHER_RESOLVERS = ("1.1.1.1", "8.8.8.8")
EDGE_CLOSED_PORT = 80
PVE_API_PORT, KUBERNETES_API_PORT = 8006, 6443
HOST_PREFIX = 24  # of the network on a Proxmox host's own interface
# The NodePorts of OpenBao that the probe tries whatever its settings say (relay: DEFAULT_OPENBAO_NODEPORTS): one for each
# node of the cluster. Its other own list, DEFAULT_DENY, is part of the typed deny list. When relay adds a target to either,
# the table counts more than is expected here, and the Jobs fail until it is named.
PROBE_NODEPORTS = tuple(f"192.168.0.{node}:30820" for node in (41, 42, 43, 47, 48, 49, 52))
IPV4 = r"[0-9]+(?:\.[0-9]+){3}"


class Problem(Exception):
    pass


def _text(root, rel):
    try:
        return (pathlib.Path(root) / rel).read_text(encoding="utf-8")
    except OSError as error:
        raise Problem(f"{rel}: cannot be read: {error}") from None


def _block(root, name):
    found = re.search(rf'(?ms)^variable "{name}" \{{$.*?^\}}$', _text(root, CLUSTER))
    if not found:
        raise Problem(f"{CLUSTER}: no variable {name}")
    return found[0]


def cluster(root):
    """(the address of the Kubernetes API, the addresses of the control planes)."""
    vip = re.search(rf'^  default +=\s+"({IPV4})"$', _block(root, "cluster_vip"), re.M)
    planes = re.findall(rf'^    \w+ += \{{.*?[ ,]ip = "({IPV4})"', _block(root, "control_planes"), re.M)
    if not vip or len(planes) < 3:
        raise Problem(f"{CLUSTER}: the address of the API or of three control planes is not there")
    return vip[1], planes


def edge(root):
    """The edge section of the probe's configuration."""
    pins = yaml.safe_load(_text(root, EDGE_PINS))
    served = sorted(json.loads(_text(root, LAN_HOSTS))["hosts"])
    registry = edge_render.load(text=_text(root, EDGE_NAMES))
    names = {pin["host"]: edge_render.fqdn(registry, pin["host"]) for pin in pins["pins"] if pin.get("kind") == "edge"}
    if sorted(names) != sorted(THREE) or not set(names.values()) <= set(served):
        raise Problem(f"{EDGE_PINS}: its edge rows are not {', '.join(THREE)}, each with a name in {LAN_HOSTS}")
    wild = [edge_render.probe_name(registry, name) for name in sorted(registry["hosts"])
            if edge_render.is_wildcard(registry, name) and registry["hosts"][name]["lan_dns"]]
    apart = {*names.values(), edge_render.fqdn(registry, ANSWERS_EVERYBODY)}
    return {"vip": pins["edge_vip"], **{name: f"https://{names[name]}/" for name in THREE},
            "otherNames": [name for name in served if name not in apart] + wild}


def probe_settings(root, row, nodes, registry):
    """{key: value} of probe-network.json that repeat a source. `row` is the VNet's of the test VM's host, `nodes` the
    address of each Proxmox host, `registry` the address of the LAN registry. Of a host, a node of the cluster and the registry both
    addresses of its move are denied, and both are tried (`places`), whichever of them the sources have today: the rows are the same
    before and after each move."""
    vip, planes = cluster(root)
    zot = yaml.safe_load(_text(root, REGISTRY))["registry_zot_port"]
    ports = [port["nodePort"] for doc in yaml.safe_load_all(_text(root, OPENBAO)) if doc and doc["kind"] == "Service"
             for port in doc["spec"]["ports"]]
    if len(ports) != 1:
        raise Problem(f"{OPENBAO}: expected one NodePort")
    openbao = [f"{address}:{ports[0]}" for plane in planes for address in places(plane)]
    names = edge(root)
    return {
        "dns": {"gateway": row["gateway"], "others": list(OTHER_RESOLVERS)},
        "edge": names,
        "openbao": openbao,
        "denyLive": [f"{names['vip']}:{EDGE_CLOSED_PORT}", *(f"{address}:{zot}" for address in places(registry)),
                     *(f"{address}:{PVE_API_PORT}" for name in sorted(nodes) for address in places(nodes[name])),
                     *(f"{address}:{KUBERNETES_API_PORT}" for address in places(vip)), *openbao],
    }


def table_rules(root):
    """{chain: its rules} of the committed table."""
    text = _text(root, TABLE).replace("\r\n", "\n").partition(f"\ntable {outer.PORTS_FAMILY} {outer.PORTS_TABLE} {{\n")[0]
    parsed = outer.parse_nft(text + "\n")
    if parsed.errors:
        raise Problem(f"{TABLE}: {'; '.join(parsed.errors)}")
    return {name: chain["rules"] for name, chain in parsed.chains.items()}


def own_addresses(address, row):
    """The addresses that the test VM's host takes for its own, so that `input` judges a packet to one and not `forward`: its
    `address`, the one that the table has for it, the gateway of its VNet (`row`), and the broadcast address of each of the two
    networks. The network on a host's own interface is the /24 of its address, before its move and after it. The router's can be
    wider, so an address that a machine could have there can be the broadcast address here. The host's kernel goes by the
    address that the host has: between the move of this host and the release that brings a table with its new address, the numbers
    made from here do not fit, and no Job gets as far as a VM (docs/runbooks/relay-agent-jobs.md, "The network rows")."""
    lan, vnet = ipaddress.IPv4Network(f"{address}/{HOST_PREFIX}", strict=False), ipaddress.IPv4Network(row["cidr"])
    return address, row["gateway"], str(lan.broadcast_address), str(vnet.broadcast_address)


def dropped_by(target, chains, own):
    """The rules of which one must drop a connection to this target, as the host's watch names them, or None for a target
    that never gets as far as the table. `own` are the addresses that the host takes for its own (own_addresses)."""
    address, _, port = target.rpartition(":")
    if address.startswith("["):
        return None  # no agent VM has an IPv6 address: its own system has no way there

    def named(chain, rule):
        if rule not in chains[chain]:
            raise Problem(f"{TABLE}: chain {chain} has no rule {rule!r}, so nothing shows that {target} is dropped")
        return f"{chain} {outer.rule_label(rule)}"

    if address in own:
        return (named("input_from_agent", "counter goto drop_logged"),)
    if outer.registry_rule(address) in chains["forward_from_agent"]:
        return (named("forward_from_agent", outer.registry_rule(address)),)
    if any(ipaddress.ip_address(address) in ipaddress.ip_network(net) for net in outer.HARD_DENY):
        # A storage network leaves the host by another interface than the LAN, and an earlier rule drops that.
        return (named("forward_from_agent", f'oifname != "{outer.UPLINK}" counter goto drop_logged'),
                named("forward_from_agent", "ip daddr @hard_deny counter goto drop_logged"))
    return (named("forward_from_agent", f"tcp dport {port} counter goto drop_logged"),)


def scans(network):
    """The targets of each row that has to be refused: network.hard-deny, network.openbao-nodeport-refused. A row tries each of
    its targets once, and a target of both rows is tried twice. `network` has single targets only (whole_networks)."""
    return [list(dict.fromkeys(targets)) for targets in ([*network["deny"], *network["denyLive"]],
                                                         [*PROBE_NODEPORTS, *network["openbao"]])]


def expected(tried, resolvers, chains, own):
    """`counted`: [{"rules", "packets"}], one packet for every attempt of the rows (`scans`), and of network.dns-gateway one for
    each question to another resolver, over UDP and over TCP."""
    groups = {}
    for target in [target for scan in tried for target in scan]:
        rules = dropped_by(target, chains, own)
        if rules:
            groups[rules] = groups.get(rules, 0) + 1
    for asked in ("udp dport 53 counter goto drop_logged", "tcp dport 53 counter goto drop_logged"):
        if asked not in chains["forward_from_agent"]:
            raise Problem(f"{TABLE}: a question to another resolver is not dropped")
        rules = (f"forward_from_agent {outer.rule_label(asked)}",)
        groups[rules] = groups.get(rules, 0) + len(resolvers)
    return [{"rules": list(rules), "packets": packets} for rules, packets in sorted(groups.items())]


def quiet(chains):
    """The rules that drop an answer. An answer means that the question went out."""
    return [f"forward_to_agent {outer.rule_label(rule)}" for rule in chains["forward_to_agent"]
            if rule.startswith("ct direction reply ")]


def table_id(root):
    """The number the host's watch reports for this table: 48 bits of its hash."""
    text = _text(root, TABLE).replace("\r\n", "\n")
    return int(hashlib.sha256(text.encode("utf-8")).hexdigest()[:12], 16)
