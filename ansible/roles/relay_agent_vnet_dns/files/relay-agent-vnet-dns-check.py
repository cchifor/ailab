#!/usr/bin/python3
"""Read-only check of dnsmasq on a Proxmox host that serves agent VNets.

Stage S20c of the VM-per-agent provider plan (relay repository,
docs/plans/2026-12-25-vm-provider/plan.md, A5 "DNS"). The plan's measure for the stage is that
ports 53 and 67 are bound only on agent VNet addresses and never on vmbr0. This script is that
read-back, so that it is the same on every host and at every later converge.

What it checks:

  1. the default unit `dnsmasq.service` is masked and not active (the Debian package would start
     it on install, and it listens on every interface);
  2. every listener on port 53 or 67, TCP and UDP, IPv4 and IPv6 (`ss -H -lntup`):
       * it belongs to dnsmasq;
       * it is bound to an address of a named VNet interface, or to that device (`%<vnet>`);
     with no `--vnet` at all, any listener on those ports is a failure (the state before S20b);
  3. with `--vnet`: each VNet has a UDP listener on 53 and one on 67;
  4. with `--zone`: the drop-in is in /etc/dnsmasq.d/<zone>/ with its directives, and no file in
     that directory sets an IPv6 dhcp-range. dnsmasq advertises a router only for a prefix that has
     one, so this is the "no router advertisements" check. An `enable-ra` or `ra-param` line (the
     Proxmox plugin may write them) is printed as a note, not counted as a failure;
  5. with `--zone`: the instance that listens IS the instance of that zone. S20b creates one SDN
     zone per host, so the zone id differs per host; a drop-in written into another zone's
     directory is read by nobody, and the real instance would then run without stop-dns-rebind,
     bogus-priv or the forward cap while check 4 still passed. So:
       * every process that holds a listener on 53 or 67 is in the control group of
         `dnsmasq@<zone>.service` (read from /proc/<pid>/cgroup);
       * with `--vnet`, `dnsmasq@<zone>.service` is active;
       * no other `dnsmasq@*.service` is active on this host;
       * no other directory under /etc/dnsmasq.d holds configuration without the drop-in.
     `--vnet` is refused without `--zone`: a listener cannot be tied to its zone otherwise.

It changes nothing: it runs `ss`, `ip`, `systemctl is-enabled|is-active` and `systemctl list-units`
and reads /proc/<pid>/cgroup and the files under /etc/dnsmasq.d. Exit status: 0 when every check
passed, 1 when one failed, 2 for bad arguments or a command or file that could not be read.
Standard library only.
"""
import argparse
import ipaddress
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable, NamedTuple, Optional

PORTS = (53, 67)
DROP_IN_NAME = "50-relay-agent-vnet.conf"
# What the drop-in must hold (plan A5 "DNS", S20c). rebind-domain-ok and dns-forward-max carry a value.
REQUIRED_DIRECTIVES = (
    "stop-dns-rebind",
    "rebind-domain-ok",
    "bogus-priv",
    "domain-needed",
    "dns-forward-max",
    "log-dhcp",
)
IFACE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,14}")
ZONE = re.compile(r"[a-z][a-z0-9]{0,7}")
READ_TIMEOUT_S = 30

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


def instance_unit(zone: str) -> str:
    return f"dnsmasq@{zone}.service"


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


def check_instance(runner: Runner, proc_root: Path, zone: str, vnet_names: list, listeners: list) -> list:
    """Check 5: the listeners belong to this zone's instance, and it is the only instance."""
    failures = []
    wanted = instance_unit(zone)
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
            if unit != wanted:
                failures.append(
                    f"{label} is held by pid {pid} of {unit}, not {wanted}: "
                    f"the instance that answers does not read /etc/dnsmasq.d/{zone}/"
                )
    if vnet_names:
        active = runner(["systemctl", "is-active", wanted]).out.strip()
        if active != "active":
            failures.append(f"{wanted} is {active or 'unknown'}, not active")
    listed = runner(
        ["systemctl", "list-units", "--type=service", "--state=active", "--plain", "--no-legend", "dnsmasq@*.service"]
    )
    if listed.code != 0:
        raise Unreadable(f"systemctl list-units dnsmasq@*.service: exit {listed.code}")
    for line in listed.out.splitlines():
        fields = line.split()
        if fields and fields[0].startswith("dnsmasq@") and fields[0] != wanted:
            failures.append(f"{fields[0]} is active: this host carries one zone, {zone}, and one instance")
    return failures


def check_other_directories(conf_root: Path, zone: str) -> tuple:
    """Returns (failures, notes): another zone's directory that holds configuration needs the drop-in too."""
    failures, notes = [], []
    if not conf_root.is_dir():
        return failures, notes
    for directory in sorted(conf_root.iterdir()):
        if not directory.is_dir() or directory.name == zone:
            continue
        files = sorted(path.name for path in directory.iterdir() if path.is_file())
        if not files:
            notes.append(f"{directory} is empty and is not this host's zone ({zone})")
        elif DROP_IN_NAME not in files:
            failures.append(
                f"{directory} holds {', '.join(files)} without {DROP_IN_NAME}: an instance started from it "
                f"would run without the drop-in. Is {zone} this host's zone?"
            )
        else:
            notes.append(f"{directory} also carries the drop-in; this host's zone is given as {zone}")
    return failures, notes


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


def check_zone_directory(conf_root: Path, zone: str) -> tuple:
    """Returns (failures, notes)."""
    directory = conf_root / zone
    drop_in = directory / DROP_IN_NAME
    if not drop_in.is_file():
        return [f"{drop_in} is missing"], []
    failures, notes = [], []
    names = {line.split("=", 1)[0].strip() for line in directive_lines(drop_in)}
    for directive in REQUIRED_DIRECTIVES:
        if directive not in names:
            failures.append(f"{drop_in} lacks {directive}")
    for path in sorted(directory.iterdir()):
        if not path.is_file():
            continue
        for line in directive_lines(path):
            name, _, value = line.partition("=")
            name = name.strip()
            if name in ("enable-ra", "ra-param"):
                notes.append(f"{path} sets {line} (no advertisement without an IPv6 dhcp-range)")
            if name == "dhcp-range" and (
                "::" in value or re.search(r"(^|,)\s*(ra-|slaac)", value)
            ):
                failures.append(f"{path} sets an IPv6 dhcp-range: {line}")
    return failures, notes


def main(argv: list, runner: Runner = run, conf_root: Path = Path("/etc/dnsmasq.d"), out=sys.stdout,
         proc_root: Path = Path("/proc")) -> int:
    parser = argparse.ArgumentParser(description="Read-only check of dnsmasq for the agent VNets.")
    parser.add_argument("--zone", help="the SDN zone id; checks the drop-in in /etc/dnsmasq.d/<zone>/")
    parser.add_argument("--vnet", action="append", default=[], help="an agent VNet interface; repeat per VNet")
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2
    if args.zone is not None and not ZONE.fullmatch(args.zone):
        print(f"bad --zone {args.zone!r}", file=out)
        return 2
    for name in args.vnet:
        if not IFACE.fullmatch(name):
            print(f"bad --vnet {name!r}", file=out)
            return 2
    if args.vnet and args.zone is None:
        print("--vnet needs --zone: a listener is tied to this host's zone through its unit", file=out)
        return 2
    try:
        failures = check_default_unit(runner)
        listener_failures, notes, listeners = check_listeners(runner, args.vnet)
        failures += listener_failures
        if args.zone is not None:
            zone_failures, zone_notes = check_zone_directory(conf_root, args.zone)
            failures += zone_failures
            notes += zone_notes
            failures += check_instance(runner, proc_root, args.zone, args.vnet, listeners)
            other_failures, other_notes = check_other_directories(conf_root, args.zone)
            failures += other_failures
            notes += other_notes
    except Unreadable as error:
        print(f"UNREADABLE: {error}", file=out)
        return 2
    for note in notes:
        print(f"note: {note}", file=out)
    for failure in failures:
        print(f"FAIL: {failure}", file=out)
    state = "no VNet named: nothing may listen on 53 or 67" if not args.vnet else f"VNets: {', '.join(args.vnet)}"
    if args.zone is not None:
        state += f"; zone {args.zone}"
    print(f"relay-agent-vnet-dns-check: {len(failures)} failed ({state})", file=out)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
