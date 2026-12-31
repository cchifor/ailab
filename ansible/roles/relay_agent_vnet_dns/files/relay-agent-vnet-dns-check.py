#!/usr/bin/python3
"""Read-only check of DHCP and DNS on a Proxmox host that serves an agent VNet.

Stage S20c of the VM-per-agent provider plan (relay repository,
docs/plans/2026-12-25-vm-provider/plan.md, A5 "DNS"). The plan's measure for the stage is that
ports 53 and 67 are bound only on agent VNet addresses and never on a bridge of the LAN. This script is that
read-back, so that it is the same on every host and at every later converge.

What it checks:

  1. the default unit `dnsmasq.service` is masked and not active (the package `dnsmasq` would start
     it on install, and it listens on every interface);
  2. every listener on port 53 or 67, TCP and UDP, IPv4 and IPv6 (`ss -H -lntup`):
       * it belongs to dnsmasq;
       * it is bound to an address of a named VNet interface, or to that device (`%<vnet>`);
     with no `--vnet` at all, any listener on those ports is a failure (the VNet is not there yet);
  3. with `--vnet`: each VNet has a UDP listener on 53 and one on 67;
  4. with `--interface`: the configuration of the service, /etc/relay-agent-vnet-dns/dnsmasq.conf, has
     its directives, names no interface but this one and widens nothing, so the LAN gets
     neither DHCP nor DNS, also before it runs. It gives addresses to known cards only, and has no
     IPv6 dhcp-range (dnsmasq advertises a router only for a prefix that has one);
  5. with `--interface`: relay-agent-vnet-dns.service is active, before its VNet is there too, and is so
     still a few seconds later; every process that holds a listener on 53 or 67 is in its control group;
     and no `dnsmasq@*.service` is active: Proxmox stops and starts units of that name at every
     network reload;
  6. no SDN zone of the cluster asks Proxmox for DHCP (/etc/pve/sdn/zones.cfg): one that does makes
     the network reload fail on every host without the package `dnsmasq`.

It changes nothing: it runs `ss`, `ip`, `systemctl is-enabled|is-active` and `systemctl list-units`
and reads /proc/<pid>/cgroup and the two files above. Exit status: 0 when every check
passed, 1 when one failed, 2 for bad arguments or a command or file that could not be read.
Standard library only.
"""
import argparse
import ipaddress
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, NamedTuple, Optional

PORTS = (53, 67)
SERVICE = "relay-agent-vnet-dns.service"
CONF = "etc/relay-agent-vnet-dns/dnsmasq.conf"
ZONES = "etc/pve/sdn/zones.cfg"
# What the configuration must hold (plan A5 "DNS", S20c). Some of them carry a value.
REQUIRED_DIRECTIVES = (
    "bind-dynamic",
    "interface",
    "except-interface",
    "stop-dns-rebind",
    "rebind-domain-ok",
    "bogus-priv",
    "domain-needed",
    "dns-forward-max",
    "log-dhcp",
    "user",
    "no-hosts",
    "pid-file",
    "dhcp-range",
    "dhcp-hostsfile",
    "dhcp-leasefile",
    "dhcp-ignore",
    "dhcp-authoritative",
    "no-ping",
    "dhcp-option",
)
# Word for word: who gets an address at all.
KNOWN_ONLY = "dhcp-ignore=tag:!known"
# Never served, whatever else a file says: `except-interface` wins over `interface`.
EXCLUDED_INTERFACES = ("lo", "vmbr0", "vmbr0v2")
# What would make dnsmasq listen or relay somewhere the `interface` line does not say.
WIDENING_DIRECTIVES = ("bind-interfaces", "listen-address", "auth-server", "dhcp-relay", "conf-dir", "conf-file")
IFACE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,14}")
READ_TIMEOUT_S = 30
# A program that ends at once is `active` for the moment it lives (Type=exec), then `activating` until systemd starts it
# again. So the service is asked twice, this far apart: less than the unit's RestartSec.
LIVES_S = 3

Runner = Callable[[list], "Result"]


class Result(NamedTuple):
    code: int
    out: str


class Listener(NamedTuple):
    proto: str
    address: str  # "*" for a wildcard the kernel prints as `*`
    device: Optional[str]
    port: int
    process: str


class Unreadable(Exception):
    """A command gave no usable answer: the check cannot say pass or fail."""


def run(argv: list) -> Result:
    try:
        done = subprocess.run(
            argv, capture_output=True, text=True, timeout=READ_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Unreadable(f"{' '.join(argv)}: {error}") from error
    return Result(done.returncode, done.stdout)


def parse_listeners(text: str) -> list:
    """`ss -H -lntup` lines for the ports of interest. A line this cannot parse is an error."""
    found = []
    for line in text.splitlines():
        fields = line.split()
        if not fields:
            continue
        if len(fields) < 5:
            raise Unreadable(f"ss line with fewer than 5 fields: {line!r}")
        local = fields[4]
        address, sep, port_text = local.rpartition(":")
        if not sep or not port_text.isdigit():
            raise Unreadable(f"ss local address without a numeric port: {line!r}")
        port = int(port_text)
        if port not in PORTS:
            continue
        device = None
        if "%" in address:
            address, device = address.split("%", 1)
        address = address.strip("[]")
        process = " ".join(fields[6:])
        found.append(Listener(fields[0], address, device, port, process))
    return found


def vnet_addresses(runner: Runner, vnet: str) -> set:
    """The addresses on one VNet interface, as ipaddress objects. A missing interface is unreadable."""
    result = runner(["ip", "-j", "addr", "show", "dev", vnet])
    if result.code != 0:
        raise Unreadable(f"ip addr show dev {vnet}: exit {result.code}")
    try:
        links = json.loads(result.out or "[]")
    except ValueError as error:
        raise Unreadable(f"ip -j addr show dev {vnet}: {error}") from error
    addresses = set()
    for link in links:
        for info in link.get("addr_info", []):
            try:
                addresses.add(ipaddress.ip_address(info.get("local", "")))
            except ValueError:
                continue
    return addresses


def owning_vnet(listener: Listener, vnets: dict) -> Optional[str]:
    """The VNet a listener is confined to, or None. A device binding wins over the address."""
    if listener.device is not None:
        return listener.device if listener.device in vnets else None
    try:
        address = ipaddress.ip_address(listener.address)
    except ValueError:
        return None  # `*`
    if address.is_unspecified:
        return None
    for name, addresses in vnets.items():
        if address in addresses:
            return name
    return None


def check_default_unit(runner: Runner) -> list:
    failures = []
    enabled = runner(["systemctl", "is-enabled", "dnsmasq.service"]).out.strip()
    if enabled != "masked":
        failures.append(f"dnsmasq.service is {enabled or 'unknown'!s}, not masked")
    active = runner(["systemctl", "is-active", "dnsmasq.service"]).out.strip()
    if active in ("active", "activating", "reloading"):
        failures.append(f"dnsmasq.service is {active}")
    return failures


def unit_of_pid(proc_root: Path, pid: str) -> str:
    """The systemd unit a process runs in: the last element of its control-group path."""
    path = proc_root / pid / "cgroup"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        raise Unreadable(f"{path}: {error}") from error
    chosen = None
    for line in text.splitlines():
        hierarchy, _, rest = line.partition(":")
        controllers, _, group = rest.partition(":")
        # cgroup v2 is `0::/path`; on a hybrid host systemd's own hierarchy is `N:name=systemd:/path`.
        if (hierarchy == "0" and controllers == "") or controllers == "name=systemd":
            chosen = group
            if controllers == "name=systemd":
                break
    if not chosen:
        raise Unreadable(f"{path}: no systemd control group in {text!r}")
    return chosen.rstrip("/").rsplit("/", 1)[-1]


def check_service(runner: Runner, proc_root: Path, listeners: list, pause: Callable[[float], None]) -> list:
    """Check 5: the listeners belong to this estate's service, and no unit that Proxmox manages runs."""
    failures = []
    for listener in listeners:
        if '"dnsmasq"' not in listener.process:
            continue  # already a failure of check 2
        where = listener.address + (f"%{listener.device}" if listener.device else "")
        label = f"{listener.proto} {where}:{listener.port}"
        pids = sorted(set(re.findall(r"\bpid=(\d+)\b", listener.process)))
        if not pids:
            failures.append(f"{label}: no pid shown for dnsmasq, so its unit cannot be read")
        for pid in pids:
            unit = unit_of_pid(proc_root, pid)
            if unit != SERVICE:
                failures.append(f"{label} is held by pid {pid} of {unit}, not {SERVICE}")
    # Also before the VNet is there: the service then waits for its bridge, and it is `active` while it waits.
    active = runner(["systemctl", "is-active", SERVICE]).out.strip()
    if active != "active":
        failures.append(f"{SERVICE} is {active or 'unknown'}, not active")
    else:
        pause(LIVES_S)
        active = runner(["systemctl", "is-active", SERVICE]).out.strip()
        if active != "active":
            failures.append(f"{SERVICE} is {active or 'unknown'} {LIVES_S} s after it was active: it ends at its start")
    listed = runner(
        ["systemctl", "list-units", "--type=service", "--state=active", "--plain", "--no-legend", "dnsmasq@*.service"]
    )
    if listed.code != 0:
        raise Unreadable(f"systemctl list-units dnsmasq@*.service: exit {listed.code}")
    for line in listed.out.splitlines():
        fields = line.split()
        if fields and fields[0].startswith("dnsmasq@"):
            failures.append(f"{fields[0]} is active: this host serves its VNet with {SERVICE} alone")
    return failures


def check_zones(root: Path) -> list:
    """Check 6. No file: no zone."""
    try:
        text = (root / ZONES).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    except OSError as error:
        raise Unreadable(f"{root / ZONES}: {error}") from error
    failures, zone = [], "?"
    for line in text.splitlines():
        head = re.match(r"^[a-z]+: (\S+)", line)
        zone = head[1] if head else zone
        if re.match(r"^\s+dhcp\s+\S", line):
            failures.append(f"SDN zone {zone} has DHCP by Proxmox: the network reload fails on every host without dnsmasq")
    return failures


def check_listeners(runner: Runner, vnet_names: list) -> tuple:
    """Returns (failures, notes, listeners)."""
    result = runner(["ss", "-H", "-lntup"])
    if result.code != 0:
        raise Unreadable(f"ss -H -lntup: exit {result.code}")
    listeners = parse_listeners(result.out)
    vnets = {name: vnet_addresses(runner, name) for name in vnet_names}
    failures, notes = [], []
    seen = {name: set() for name in vnet_names}
    for listener in listeners:
        where = listener.address + (f"%{listener.device}" if listener.device else "")
        label = f"{listener.proto} {where}:{listener.port}"
        if '"dnsmasq"' not in listener.process:
            failures.append(f"{label} is not dnsmasq: {listener.process or 'no process shown (run as root)'}")
            continue
        owner = owning_vnet(listener, vnets)
        if owner is None:
            failures.append(f"{label} is outside the agent VNets ({', '.join(vnet_names) or 'none named'})")
            continue
        if listener.proto == "udp":
            seen[owner].add(listener.port)
        notes.append(f"{label} is dnsmasq on {owner}")
    for name in vnet_names:
        for port in PORTS:
            if port not in seen[name]:
                failures.append(f"no dnsmasq UDP listener on port {port} for {name}")
    return failures, notes, listeners


def directive_lines(path: Path) -> list:
    lines = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            lines.append(line)
    return lines


def check_configuration(root: Path, interface: str) -> list:
    path = root / CONF
    if not path.is_file():
        return [f"{path} is missing"]
    failures = []
    lines = directive_lines(path)
    names = {line.split("=", 1)[0].strip() for line in lines}
    for directive in REQUIRED_DIRECTIVES:
        if directive not in names:
            failures.append(f"{path} lacks {directive}")
    for line in [f"interface={interface}", *(f"except-interface={name}" for name in EXCLUDED_INTERFACES), KNOWN_ONLY]:
        if line not in lines:
            failures.append(f"{path} lacks {line}")
    for line in lines:
        name, _, value = line.partition("=")
        name = name.strip()
        if name == "interface" and any(part.strip() != interface for part in value.split(",")):
            failures.append(f"{path} serves another interface than {interface}: {line}")
        if name in WIDENING_DIRECTIVES:
            failures.append(f"{path} sets {line}: dnsmasq may listen on {interface} only, and read this file only")
        if name in ("enable-ra", "ra-param"):
            failures.append(f"{path} sets {line}: no router advertisement on an agent VNet")
        if name == "dhcp-range" and "::" in value:
            failures.append(f"{path} sets an IPv6 dhcp-range: {line}")
        if name == "dhcp-range" and "static" not in value.split(","):
            failures.append(f"{path} gives addresses to anybody: {line}")
    return failures


def main(argv: list, runner: Runner = run, root: Path = Path("/"), out=sys.stdout, proc_root: Path = Path("/proc"),
         pause: Callable[[float], None] = time.sleep) -> int:
    parser = argparse.ArgumentParser(description="Read-only check of DHCP and DNS for the agent VNet.")
    parser.add_argument("--interface", help="the one interface the service may serve; checks its configuration")
    parser.add_argument("--vnet", action="append", default=[], help="an agent VNet interface whose bridge exists")
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2
    if args.interface is not None and (not IFACE.fullmatch(args.interface) or args.interface in EXCLUDED_INTERFACES):
        print(f"bad --interface {args.interface!r}", file=out)
        return 2
    for name in args.vnet:
        if not IFACE.fullmatch(name):
            print(f"bad --vnet {name!r}", file=out)
            return 2
    if args.vnet and args.interface is None:
        print("--vnet needs --interface: a listener is right only when the service that holds it is", file=out)
        return 2
    try:
        failures = check_default_unit(runner)
        listener_failures, notes, listeners = check_listeners(runner, args.vnet)
        failures += listener_failures
        failures += check_zones(root)
        if args.interface is not None:
            failures += check_configuration(root, args.interface)
            failures += check_service(runner, proc_root, listeners, pause)
    except Unreadable as error:
        print(f"UNREADABLE: {error}", file=out)
        return 2
    for note in notes:
        print(f"note: {note}", file=out)
    for failure in failures:
        print(f"FAIL: {failure}", file=out)
    state = "no VNet named: nothing may listen on 53 or 67" if not args.vnet else f"VNets: {', '.join(args.vnet)}"
    print(f"relay-agent-vnet-dns-check: {len(failures)} failed ({state})", file=out)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
