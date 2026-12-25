#!/usr/bin/env python3
"""The host outer filter for the Relay agent VNets: the renderer and its checks.

Stage S20e of the VM-per-agent provider plan (relay repository, docs/plans/2026-12-25-vm-provider/plan.md,
section A5 "Outer layer" and section B "S20e"). Runbook: docs/runbooks/relay-agent-outer-filter.md.
Role: ansible/roles/relay_agent_outer_filter.

    python scripts/relay_agent_outer_filter.py check     # what is committed is consistent
    python scripts/relay_agent_outer_filter.py render    # write the role's files/generated/ from the inputs
    python scripts/relay_agent_outer_filter.py show      # print the table that `render` would write

It renders ONE nftables table, `inet relay_agent_outer`, the same file for the three Proxmox hosts, from two
committed inputs and nothing else:

  * kubernetes/infra/relay-agent-sdn/vnets.yaml, through scripts/relay_agent_sdn.py (S20b): per host the VNet
    bridge, the /24 and the gateway. The same list the SDN module creates from;
  * kubernetes/edge/agent-pins.yaml, through scripts/edge/agent_pins.py (S20a): the edge pin (the VIP, tcp/443).

and writes, under ansible/roles/relay_agent_outer_filter/files/generated/:

  * relay-agent-outer.nft           the table, loaded with `nft -f` by the role's unit;
  * 90-relay-agent-vnet-ipv6.conf   `disable_ipv6` for each agent VNet bridge (sysctl.d);
  * relay-agent-outer.sha256        the hash of the table file, which D14's host guard pins.

While vnets.yaml or the pin table still holds a null, nothing can be rendered and `generated/` must not exist:
`check` fails if it does. Once both are complete, `check` fails unless `generated/` equals a fresh render.

Nothing here opens a connection or reads a credential. The syntax of the rendered file is NOT proved here:
`nft` is not on the drafting machine. The role proves it on the host, in a scratch network namespace, before
anything is loaded (the runbook, "Apply", step 2).

What `verify` refuses, whatever the renderer wrote (the S20e success measure, and the one rule that keeps this
table away from the host's own traffic):

  * a base chain that is not `policy accept`, or that holds anything but a jump guarded by the agent VNet
    interface names, after ONE fixed rule that must be first in each: the firewall-bridge guard (FWBR_RULES
    below). The table judges packets that enter or leave an agent VNet, and packets the host's IP stack
    receives on a per-NIC firewall bridge, and no other packet: corosync, NFS, the control planes' storage
    path and the LAN never reach one of its rules;
  * an `accept` with no IPv4 destination, except the one DHCP rule (udp source port 68 to port 67);
  * a rate limit on the same rule as a verdict: a limited rule stops matching above its rate, so a limited
    drop would let the excess through. A limit goes on a `log` rule only;
  * a missing, extra or reordered rule, against the list built from the inputs.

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
import relay_agent_sdn  # noqa: E402

ROLE = ROOT / "ansible/roles/relay_agent_outer_filter"
GENERATED = ROLE / "files/generated"
NFT_FILE = GENERATED / "relay-agent-outer.nft"
SYSCTL_FILE = GENERATED / "90-relay-agent-vnet-ipv6.conf"
HASH_FILE = GENERATED / "relay-agent-outer.sha256"

FAMILY = "inet"
TABLE = "relay_agent_outer"
# The LAN bridge of every host: the only interface agent traffic may leave through (plan A5 "Outer layer").
UPLINK = "vmbr0"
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
NEW_LIMIT = "limit rate 20/second burst 100 packets"
DROP_LIMIT = "limit rate 5/second burst 20 packets"

DROP_CHAIN = "drop_logged"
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
#            address; what a guest sends to the host goes through it, to the VNet or to vmbr0, and arrives there;
#   forward  everything ROUTED from a firewall bridge is dropped. A frame that is only bridged across one
#            (with bridge-nf-call-iptables on, bridged frames pass this hook) has the same bridge as its
#            outgoing interface and is not matched.
# These hold for every firewall bridge on the host, not only an agent's: the name does not say whose it is.
# INFERRED from Linux bridge behaviour, not tested on a host; the runbook's Apply step 5 and the lease check
# are the proof, and say what to do if a control plane's own traffic is counted here.
FWBR = "fwbr*"
FWBR_RULES = {
    "forward": f'iifname "{FWBR}" oifname != "{FWBR}" counter goto {DROP_CHAIN}',
    "input": f'iifname "{FWBR}" counter goto {DROP_CHAIN}',
}
# The one accept that names no destination: a DHCP discover is 0.0.0.0:68 to 255.255.255.255:67 (plan A5).
DHCP_RULE = "udp sport 68 udp dport 67 counter accept"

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


class Model(NamedTuple):
    vnets: tuple  # of Vnet, sorted by node
    edge: tuple  # of (address, proto, port), sorted


def build_model(subnets: dict, pins: dict) -> Model:
    """The model from `relay_agent_sdn.subnets(spec)` and the validated pin table. Raises on any null."""
    errors = []
    vnets = []
    for node, row in sorted(subnets.items()):
        where = f"hosts.{node}"
        if any(row.get(key) is None for key in ("vnet", "cidr", "gateway")):
            errors.append(f"{where}: the VNet, its /24 or its gateway is not set")
            continue
        if not ID.match(row["vnet"]):
            errors.append(f"{where}.vnet: {row['vnet']!r} is not {ID.pattern}")
            continue
        if row["vnet"] == UPLINK:
            errors.append(f"{where}.vnet: {UPLINK} is the LAN bridge")
            continue
        try:
            net = ipaddress.IPv4Network(row["cidr"], strict=True)
            gateway = ipaddress.IPv4Address(row["gateway"])
        except ValueError as err:
            errors.append(f"{where}: {err}")
            continue
        if net.prefixlen != 24 or gateway not in net:
            errors.append(f"{where}: {net} must be a /24 that holds its gateway {gateway}")
            continue
        vnets.append(Vnet(node, row["vnet"], str(net), str(gateway)))
    if len({v.name for v in vnets}) != len(vnets):
        errors.append("two hosts share a VNet name")
    if not vnets and not errors:
        errors.append("no agent VNet in the list")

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
        addr = ipaddress.IPv4Address(address)
        for vnet in vnets:
            if addr in ipaddress.IPv4Network(vnet.cidr):
                errors.append(f"edge pin {address} is inside the agent VNet {vnet.cidr}")
    if not edge:
        errors.append("the pin table has no edge pin")
    if errors:
        raise OuterFilterError(errors)
    return Model(tuple(vnets), tuple(sorted(edge)))


def _names(model: Model) -> str:
    return "{ " + ", ".join(f'"{v.name}"' for v in model.vnets) + " }"


def build_chains(model: Model) -> dict:
    """{chain: [rule, ...]} in file order. The regular chains come first: the base chains jump to them."""
    new_log = f'ct state new {NEW_LIMIT} log prefix "{NEW_PREFIX}" level info'
    drop = f"counter goto {DROP_CHAIN}"

    from_agent = [
        f"meta nfproto ipv6 {drop}",
        f'oifname != "{UPLINK}" {drop}',
    ]
    for v in model.vnets:
        from_agent.append(f'iifname "{v.name}" ip saddr != {v.cidr} {drop}')
    for address, _proto, port in model.edge:
        from_agent.append(f"ip daddr {address} tcp dport {port} {new_log}")
        from_agent.append(f"ip daddr {address} tcp dport {port} counter accept")
    from_agent.append(f"ip daddr @hard_deny {drop}")
    # What is left goes to the internet through the chain's end and the base chain's policy. The NIC group
    # (S21b) is what narrows it; this line is the record of it, with the source before SNAT.
    from_agent.append(new_log)

    to_agent = [f"meta nfproto ipv6 {drop}"]
    for v in model.vnets:
        to_agent.append(f'oifname "{v.name}" ip daddr {v.cidr} ct state established,related counter accept')
    to_agent.append(drop)

    from_agent_input = [f"meta nfproto ipv6 {drop}", DHCP_RULE]
    for v in model.vnets:
        for proto in ("udp", "tcp"):
            from_agent_input.append(
                f'iifname "{v.name}" ip saddr {v.cidr} ip daddr {v.gateway} {proto} dport 53 counter accept'
            )
    from_agent_input.append(drop)

    names = _names(model)
    return {
        DROP_CHAIN: [f'{DROP_LIMIT} log prefix "{DROP_PREFIX}" level info', "counter drop"],
        FROM_CHAIN: from_agent,
        TO_CHAIN: to_agent,
        INPUT_CHAIN: from_agent_input,
        "forward": [FWBR_RULES["forward"], f"iifname {names} jump {FROM_CHAIN}", f"oifname {names} jump {TO_CHAIN}"],
        "input": [FWBR_RULES["input"], f"iifname {names} jump {INPUT_CHAIN}"],
    }


HEADER = """\
#!/usr/sbin/nft -f
# GENERATED by scripts/relay_agent_outer_filter.py from kubernetes/infra/relay-agent-sdn/vnets.yaml and
# kubernetes/edge/agent-pins.yaml. Do not edit: change the inputs and render again.
#
# The host outer filter of the Relay agent VNets (relay VM-per-agent provider plan, A5 "Outer layer", S20e).
# The same file on the three Proxmox hosts. pve-firewall does not own this table and never writes to it.
# Runbook: docs/runbooks/relay-agent-outer-filter.md (ailab).
#
# Both base chains are `policy accept`. Each holds one drop for packets the host's IP stack receives on, or
# routes from, a per-NIC firewall bridge (fwbr*), and then nothing but a jump for packets that enter or leave
# an agent VNet bridge. No other packet of the host is judged here.
#
# The next two lines and the block replace the table in one transaction: there is no moment without it.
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
        "",
        f"table {FAMILY} {TABLE} {{",
        "\tset hard_deny {",
        "\t\ttype ipv4_addr",
        "\t\tflags interval",
        "\t\telements = { " + ", ".join(HARD_DENY) + " }",
        "\t}",
    ]
    for name, rules in chains.items():
        lines += ["", f"\tchain {name} {{"]
        if name in BASE_CHAINS:
            lines.append(f"\t\t{BASE_CHAINS[name]}")
        lines += [f"\t\t{rule}" for rule in rules]
        lines.append("\t}")
    lines += ["}", ""]
    return "\n".join(lines)


def render_sysctl(model: Model) -> str:
    lines = [
        "# GENERATED by scripts/relay_agent_outer_filter.py. Do not edit.",
        "# No IPv6 on an agent VNet bridge (relay VM-per-agent provider plan, A5 \"IPv6\", S20e). udev applies",
        "# these when the bridge appears. The leading `-` keeps a host that does not carry a VNet quiet.",
    ]
    lines += [f"-net.ipv6.conf.{vnet.name}.disable_ipv6 = 1" for vnet in model.vnets]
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


def verify(text: str, model: Model) -> list:
    """Every rule the rendered table breaks, as text. Empty means the table is good."""
    parsed = parse_nft(text)
    errors = list(parsed.errors)
    names = {v.name for v in model.vnets}

    expected_top = [f"table {FAMILY} {TABLE}", f"delete table {FAMILY} {TABLE}", f"table {FAMILY} {TABLE} {{"]
    if parsed.top != expected_top:
        errors.append(f"outside the table block there must be exactly {expected_top}, found {parsed.top}")

    if set(parsed.sets) != {"hard_deny"}:
        errors.append(f"sets: expected hard_deny only, found {sorted(parsed.sets)}")
    else:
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
        # The firewall-bridge guard: this exact rule, once, first. It is the only rule a base chain may hold
        # that no agent VNet name guards, so nothing else may be written in its shape.
        if chain["rules"][:1] != [FWBR_RULES[name]]:
            errors.append(f"base chain {name}: the first rule must be the firewall-bridge guard: {FWBR_RULES[name]}")
        for rule in chain["rules"][1:]:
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
        if name not in BASE_CHAINS and chain["hook"] is not None:
            errors.append(f"chain {name} has a hook; only forward and input may (no output, no nat)")

    exempt = 0
    for name, chain in parsed.chains.items():
        for rule in chain["rules"]:
            bare = _bare(rule)
            verdicts = _VERDICT.findall(bare)
            if "limit rate" in bare and verdicts:
                errors.append(f"chain {name}: a rate limit on a rule with a verdict lets the excess through: {rule}")
            if "drop" in verdicts and name != DROP_CHAIN:
                errors.append(f"chain {name}: a drop outside {DROP_CHAIN} is not logged: {rule}")
            if "accept" not in verdicts:
                continue
            if name in BASE_CHAINS or name == DROP_CHAIN:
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
        if sorted(actual) == sorted(rules) and actual != rules:
            errors.append(f"chain {name}: the rules are out of order")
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
    return build_model(relay_agent_sdn.subnets(spec), pins)


def check(generated=GENERATED, loader=load_model) -> tuple:
    """(exit status, lines). The committed state is one of two: inputs incomplete and nothing rendered, or
    inputs complete and `generated/` equal to a fresh render."""
    files = {NFT_FILE.name, SYSCTL_FILE.name, HASH_FILE.name}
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
