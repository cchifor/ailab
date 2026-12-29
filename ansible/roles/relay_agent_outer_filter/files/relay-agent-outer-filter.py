#!/usr/bin/python3
"""The host outer filter of the Relay agent VNets: the read-only check, the local dead-man timer, and the watch.

Stage S20e of the VM-per-agent provider plan (relay repository,
docs/plans/2026-12-25-vm-provider/plan.md, A5 "Outer layer"). Installed by the ailab role
relay_agent_outer_filter as /usr/local/sbin/relay-agent-outer-filter. Runbook:
docs/runbooks/relay-agent-outer-filter.md (ailab).

    relay-agent-outer-filter check [--vnet NAME]... [--require-enabled] [--sha256 HEX]
    relay-agent-outer-filter check-file [PATH]
    relay-agent-outer-filter attached
    relay-agent-outer-filter deadman arm [--minutes N]
    relay-agent-outer-filter deadman status | cancel | fire
    relay-agent-outer-filter record
    relay-agent-outer-filter watch [--restore]

check       read-only. Passes when:
              1. the installed table file has the hash that was installed beside it (and `--sha256`,
                 which is how the D14 guard pins the hash it holds);
              2. the file loads, in a scratch network namespace that is thrown away;
              3. the table in the kernel reads exactly as the file does when loaded in that namespace
                 (`nft -s list table`, so counters do not count as a difference);
              4. the unit that loads it at boot is active (and, with `--require-enabled`, enabled, with no
                 mark of a dead-man timer that fired: the unit does not load the table while it is there);
              5. `nftables.service` is not enabled: it runs `flush ruleset`, which would remove this
                 table and every iptables rule on the host;
              6. `disable_ipv6` reads 1 on every agent VNet bridge that exists on this host, and each
                 `--vnet` exists;
              7. while the dead-man timer is armed: the table changed nothing else (see `deadman`).
            Exit 0 pass, 1 fail, 2 unreadable or bad arguments.
check-file  only step 2, for a file that is not loaded yet. It never touches the host's own rules.
attached    lists what is plugged into the agent VNet bridges. Exit 0 nothing, 1 something.
deadman     a transient systemd timer that removes the table unless it is cancelled. `arm` before
            the table is loaded or changed; `cancel` after the host's health checks pass. It needs no
            network, no quorum and no API, and it does not write to /etc/pve. `arm` refuses while
            anything is plugged into an agent VNet: with the table gone a VNet is unfiltered, so the
            timer may only run while no agent VM is attached. When it fires it also disables the
            unit and leaves a mark on the disk that the unit's own condition reads, so that neither a
            reboot nor another unit loads the same table again. The next `arm` takes the mark away,
            once the new timer runs, and with it the mark of a drill whose tables could not be loaded
            again: this timer decides about them now, and `watch` loads none. Each step of it is done
            whatever became of the others, and the tables are deleted once more at the end, after the
            longest time a load can take if the unit could not be stopped: such a load does not stay.
            `arm` first records every OTHER rule of the host (nft and iptables, without counters) and
            its forwarding switches: those of the whole host, of vmbr0 and of each network card, not of a device that
            comes with a guest. While the timer is armed, `check` and `cancel` read them again and
            read the table's own counters. A rule that is gone, new or different, a switch that moved, or
            a counter above 0 (nothing is attached to a VNet, so a counted packet is not an agent's) fails
            the check and REFUSES the cancel: the timer then removes the table. So does a table that is
            not loaded: it has counted nothing, and nobody has judged it. The chains pve-firewall
            makes per guest are left out of the comparison, because they come and go with the guests.
            `status` exits 0 while armed, 3 when not, and 2 when systemd does not say. `cancel` exits 1 also when
            the timer has fired, while it was being cancelled or at any time since the last `arm`, and 3 when no
            timer is armed and none has fired: it has judged nothing then.
record      takes the present reading of the other rules as the one to compare with, and prints what moved since the last.
            The pull wrapper runs it at the end of each good release, so that a rule somebody added months ago, for a reason
            of its own, is not held against the next test. Refused while the timer is armed.
watch       every half minute, by a timer of its own (relay-agent-outer-filter-watch). It writes numbers for Prometheus
            (node_exporter's textfile directory), so that the Jobs of the cluster can prove what the tables did without
            any access to this host: how many packets each rule counted, whether the tables are loaded, whether the unit's
            place in the boot order is right, and one number for all OTHER rules of the host, as they were at the last
            reading (`when="armed"`: the last arming, or the end of the last good release) and as they are now.
            THE DRILL (R0, step 4): is it true that a VM is stopped when the tables are gone? Only a host whose
            configuration names a `drill_vmid` and a `drill_run` answers that, and only when a Job of the cluster wrote the
            word `relay-outer-drill=<that run>` into the description of that VM, and that VM is the only thing on an agent
            VNet. The
            watch then deletes the tables, waits up to three minutes for the VM to be stopped by the guard
            (relay-agent-vm-deadline-stop), and loads the tables again, whatever happened. It stops no VM itself. That
            run gets one drill, however it ends, also after a restart of the host. Then the host makes none any more and
            says `drill_vmid` 0. While the tables are away the VM is unfiltered: it holds no secret, and without the table's
            address translation nothing beyond this host answers it.
            `--restore` loads the tables again if a drill was cut off. The unit runs it after every end. A table whose
            dead-man timer fired is not loaded that way either. Exit 1 while they are still away; the numbers say it too.

Standard library only.
"""
import argparse
import datetime
import difflib
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, NamedTuple

# The tables of the file, loaded and removed together.
TABLES = (("inet", "relay_agent_outer"), ("bridge", "relay_agent_ports"), ("arp", "relay_agent_arp"))
UNIT = "relay-agent-outer-filter.service"
DEADMAN = "relay-agent-outer-filter-deadman"
WATCH = "relay-agent-outer-filter-watch"
FLUSHING_UNIT = "nftables.service"
DEFAULT_MINUTES = 10
READ_TIMEOUT_S = 30
LOAD_ENDS_S = 45  # longer than UNIT's start limit and two of its stop limits: by then systemd has ended a load that hangs
IFACE = re.compile(r"[a-z][a-z0-9]{0,7}")
SYSCTL_LINE = re.compile(r"^-?net\.ipv6\.conf\.([a-z][a-z0-9]{0,7})\.disable_ipv6\s*=\s*1$")
# The watch.
TEXTFILE = "relay_agent_outer_filter.prom"
METRIC = "relay_agent_outer_filter_"
COUNTER = re.compile(r"\bcounter packets (\d+) bytes \d+ ?")
RULE_CHAIN = re.compile(r"^chain ([a-z_]+) \{$")
# What the unit's place at boot has to be: before the network and before any guest, and the network waits for that target.
FIRST = ("network-pre.target", "pve-guests.service")
NETWORK_UNIT = "networking.service"
DRILL_SECONDS = 180
DRILL_POLL_SECONDS = 2
DRILL_RUN = r"[a-z0-9][a-z0-9.-]{0,62}"
DRILL_WORD = re.compile(rf"(?<![^ \n#])relay-outer-drill=({DRILL_RUN})(?![^ \n])")
GUEST_PORT = re.compile(r"(?:tap([0-9]+)i|fwpr([0-9]+)p)[0-9]+")
SCRATCH = 'nft -f "$1"' + "".join(f" && nft -s list table {family} {name}" for family, name in TABLES)

Runner = Callable[[list], "Result"]


class Result(NamedTuple):
    code: int
    out: str
    err: str = ""


class Paths(NamedTuple):
    """Where things are on the host. The offline test passes a scratch directory as `root`."""

    root: Path = Path("/")
    test: bool = False

    @property
    def nft_file(self) -> Path:
        return self.root / "etc/relay-agent-outer/relay-agent-outer.nft"

    @property
    def hash_file(self) -> Path:
        return self.root / "etc/relay-agent-outer/relay-agent-outer.sha256"

    @property
    def sysctl_file(self) -> Path:
        return self.root / "etc/sysctl.d/90-relay-agent-vnet-ipv6.conf"

    @property
    def state_dir(self) -> Path:
        return self.root / "var/lib/relay-agent-outer-filter"

    @property
    def watch_file(self) -> Path:
        return self.root / "etc/relay-agent-outer/watch.json"

    @property
    def textfile_dir(self) -> Path:
        return self.root / "var/lib/prometheus/node-exporter"

    @property
    def release_lock(self) -> Path:
        """The pull wrapper's: no release is applied while a drill runs, and no drill starts while one is."""
        return self.root / "var/lib/relay-agent-host/lock"

    @property
    def guest_config(self) -> Path:
        return self.root / "etc/pve/qemu-server"

    @property
    def proc_net(self) -> Path:
        return self.root / "proc/sys/net"

    @property
    def before_file(self) -> Path:
        return self.state_dir / "rules-at-arm.txt"

    @property
    def proc_ipv6(self) -> Path:
        return self.root / "proc/sys/net/ipv6/conf"

    @property
    def sys_net(self) -> Path:
        return self.root / "sys/class/net"


class Unreadable(Exception):
    """A command or a file gave no usable answer: the check cannot say pass or fail."""


class Missing(Unreadable):
    """The program is not on this host."""


def run(argv: list) -> Result:
    try:
        child = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace")
    except FileNotFoundError as error:
        raise Missing(f"{' '.join(argv)}: {error}") from error
    except OSError as error:
        raise Unreadable(f"{' '.join(argv)}: {error}") from error
    try:
        out, err = child.communicate(timeout=READ_TIMEOUT_S)
    except subprocess.TimeoutExpired as error:
        # Killed and not waited for: what hangs in the kernel does not end by a kill, and the next step has to come.
        child.kill()
        raise Unreadable(f"{' '.join(argv)}: {error}") from error
    return Result(child.returncode, out, err)


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as error:
        raise Unreadable(f"{path}: {error}") from error


def vnet_names(paths: Paths) -> list:
    """The agent VNet bridge names, from the installed sysctl file: the same list the table was rendered from."""
    names = []
    for line in read_text(paths.sysctl_file).splitlines():
        match = SYSCTL_LINE.match(line.strip())
        if match:
            names.append(match.group(1))
    if not names:
        raise Unreadable(f"{paths.sysctl_file} names no agent VNet")
    return names


def live_listing(runner: Runner):
    """The tables as the kernel holds them, or None when one of them is not loaded."""
    out = ""
    for table in TABLES:
        result = runner(["nft", "-s", "list", "table", *table])
        if result.code != 0 and "No such file or directory" in result.err:
            return None
        if result.code != 0:
            raise Unreadable(f"nft list table: exit {result.code}: {result.err.strip()}")
        out += result.out
    return out


def scratch_listing(runner: Runner, path: Path):
    """(listing, None) of the file loaded in a network namespace of its own, or (None, why)."""
    result = runner(["unshare", "--net", "sh", "-c", SCRATCH, "sh", str(path)])
    if result.code != 0:
        return None, (result.err.strip() or f"exit {result.code}")
    return result.out, None


def attached_ports(paths: Paths, names: list) -> list:
    """`bridge/port` for everything plugged into an agent VNet bridge on this host."""
    found = []
    for name in names:
        ports = paths.sys_net / name / "brif"
        if ports.is_dir():
            found += [f"{name}/{port.name}" for port in sorted(ports.iterdir())]
    return found


# Read on every host, and besides them the switch of each network card (the storage link is one). Not those of the other
# devices: they come and go with the guests.
FORWARDING = ("ipv4/ip_forward", "ipv4/conf/all/forwarding", "ipv4/conf/vmbr0/forwarding", "ipv6/conf/all/forwarding")
# The chains pve-firewall writes per guest and per rule set, and its jumps to them.
FIREWALL_CHAIN = re.compile(r"(PVEFW-|GROUP-|\b(tap|veth|fwbr)\d+[ip]\d+-)")
COUNTED = re.compile(r"\bcounter packets [1-9]")


def other_rules(runner: Runner, paths: Paths) -> list:
    """Every rule of the host but these tables', one line each with its table and chain, and the forwarding
    switches. Two readings are equal exactly when nothing else was changed in between.

    The lines are sorted by table and chain, and inside a chain they stay as they are: that order is what a packet meets.
    The order of the tables and chains is only when each was made. pve-firewall and Docker make theirs again at any time."""
    listed = runner(["nft", "-s", "list", "ruleset"])
    if listed.code != 0:
        raise Unreadable(f"nft list ruleset: exit {listed.code}: {listed.err.strip()}")
    found, block = [], []  # (program, table, chain) and the line
    for raw in listed.out.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("{"):
            block.append(line[:-1].strip())
        elif line == "}":
            if not block:
                raise Unreadable("nft list ruleset: the braces do not match")
            block.pop()
            continue
        where = " / ".join(block)
        if block[:1] in ([f"table {family} {name}"] for family, name in TABLES) or FIREWALL_CHAIN.search(f"{where} {line}"):
            continue
        found.append((("nft", *(block + ["", ""])[:2]), f"nft: {where}: {line}"))
    # A host whose iptables is the legacy one keeps those rules where nft does not list them.
    for program in ("iptables-save", "ip6tables-save"):
        try:
            saved = runner([program])
        except Missing:
            found.append(((program, "", ""), f"{program}: not on this host"))
            continue
        if saved.code != 0:
            raise Unreadable(f"{program}: exit {saved.code}: {saved.err.strip()}")
        table = ""
        for raw in saved.out.splitlines():
            line = re.sub(r"\s*\[\d+:\d+\]\s*", " ", raw).strip()  # the packet and byte counts
            if line.startswith("*"):
                table = line[1:]
            elif line.startswith((":", "-")) and not FIREWALL_CHAIN.search(line):
                chain = line[1:].split()[0] if line.startswith(":") else line.split()[1]  # `:NAME policy`, `-A NAME ...`
                found.append(((program, table, chain), f"{program}: {table}: {line}"))
    lines = [line for _, line in sorted(found, key=lambda pair: pair[0])]
    cards = [f"ipv4/conf/{card.parent.name}/forwarding" for card in sorted(paths.sys_net.glob("*/device"))]
    for name in (*FORWARDING, *cards):
        switch = paths.proc_net / name
        lines.append(f"{name} = {read_text(switch).strip() if switch.exists() else 'absent'}")
    return lines


def side_effects(runner: Runner, paths: Paths) -> list:
    """What is not as it was when the timer was armed, and what the table counted with no agent attached."""
    before = read_text(paths.before_file).splitlines()
    problems = []
    after = other_rules(runner, paths)
    if after != before:
        problems.append("a rule or a forwarding switch of the host is not as it was when the timer was armed:")
        diff = difflib.unified_diff(before, after, "armed", "now", lineterm="", n=0)
        problems += [f"  {line}" for line in list(diff)[:40]]
    counted = []
    for table in TABLES:
        counters = runner(["nft", "list", "table", *table])
        if counters.code != 0 and "No such file or directory" not in counters.err:
            raise Unreadable(f"nft list table: exit {counters.code}: {counters.err.strip()}")
        counted += [line.strip() for line in counters.out.splitlines() if COUNTED.search(line)]
    if counted:
        problems.append("the table counted packets while nothing is attached to an agent VNet:")
        problems += [f"  {line}" for line in counted[:40]]
    return problems


def timer_active(runner: Runner) -> bool:
    asked = runner(["systemctl", "is-active", "--quiet", f"{DEADMAN}.timer"])
    if asked.code not in (0, 3, 4):  # active, not active, no such unit. Anything else is no answer of systemd's.
        raise Unreadable(f"systemctl is-active {DEADMAN}.timer: exit {asked.code}: {asked.err.strip()}")
    return asked.code == 0


def show_timer(runner: Runner, out) -> None:
    try:
        print(runner(["systemctl", "list-timers", f"{DEADMAN}.timer", "--no-pager"]).out, end="", file=out)
    except Unreadable as error:
        print(f"the timer cannot be shown: {error}", file=out)


def fired_at(paths: Paths):
    """When the timer fired, or None. The mark counts by being there, as in the unit's condition: a full disk or a power loss
    leaves it empty."""
    marker = paths.state_dir / "fired"
    return (marker.read_text(encoding="utf-8").strip() or "an unknown time") if marker.exists() else None


def firing(runner: Runner, paths: Paths):
    """How the timer fired, as words, or None. For a timer that is not armed any more, so that it can start nothing after this
    was asked. Its program takes the tables away before it leaves the mark: a run that is under way, or that ended badly, counts.
    The program is asked before the mark, so that its end in between is not missed."""
    shown = runner(["systemctl", "show", f"{DEADMAN}.service", "--property=ActiveState", "--property=Job"])
    said = dict(line.split("=", 1) for line in shown.out.splitlines() if "=" in line)
    if shown.code != 0 or "ActiveState" not in said:
        raise Unreadable(f"systemctl show {DEADMAN}.service: exit {shown.code}: {shown.err.strip()}")
    if fired_at(paths):
        return f"at {fired_at(paths)}"
    if said["ActiveState"] != "inactive" or said.get("Job") not in (None, "", "0"):
        return f"and its program is {said['ActiveState']}"
    return None


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def cmd_check(args, runner: Runner, paths: Paths, out) -> int:
    failures, notes = [], []
    body = paths.nft_file.read_bytes() if paths.nft_file.is_file() else None
    if body is None:
        failures.append(f"{paths.nft_file} is missing")
    else:
        digest = hashlib.sha256(body).hexdigest()
        recorded = read_text(paths.hash_file).split()[:1] if paths.hash_file.is_file() else []
        if recorded != [digest]:
            failures.append(f"{paths.nft_file} has sha256 {digest}, {paths.hash_file} says {recorded or 'nothing'}")
        if args.sha256 is not None and args.sha256 != digest:
            failures.append(f"{paths.nft_file} has sha256 {digest}, the caller pins {args.sha256}")
        notes.append(f"table file sha256 {digest}")

    live = live_listing(runner)
    if live is None:
        failures.append(f"table {' or '.join(' '.join(table) for table in TABLES)} is not loaded")
    if body is not None:
        wanted, why = scratch_listing(runner, paths.nft_file)
        if wanted is None:
            failures.append(f"{paths.nft_file} does not load: {why}")
        elif live is not None and live != wanted:
            failures.append("the loaded table differs from the file:")
            diff = difflib.unified_diff(wanted.splitlines(), live.splitlines(), "file", "kernel", lineterm="", n=0)
            failures += [f"  {line}" for line in list(diff)[:40]]

    active = runner(["systemctl", "is-active", UNIT]).out.strip()
    if active != "active":
        failures.append(f"{UNIT} is {active or 'unknown'}, not active")
    enabled = runner(["systemctl", "is-enabled", UNIT]).out.strip()
    if enabled != "enabled":
        message = f"{UNIT} is {enabled or 'unknown'} at boot, not enabled"
        (failures if args.require_enabled else notes).append(message)
    fired = fired_at(paths)
    if fired:
        message = f"the dead-man timer FIRED at {fired}: no boot loads the table until it is armed again"
        (failures if args.require_enabled else notes).append(message)
    flushing = runner(["systemctl", "is-enabled", FLUSHING_UNIT]).out.strip()
    if not flushing:
        failures.append(f"whether {FLUSHING_UNIT} is enabled cannot be read")
    if flushing.startswith("enabled"):
        failures.append(f"{FLUSHING_UNIT} is enabled: its `flush ruleset` removes this table")

    names = vnet_names(paths)
    for name in names:
        knob = paths.proc_ipv6 / name / "disable_ipv6"
        if not knob.exists():
            if name in args.vnet:
                failures.append(f"VNet bridge {name} does not exist on this host")
            continue
        value = read_text(knob).strip()
        if value != "1":
            failures.append(f"net.ipv6.conf.{name}.disable_ipv6 is {value}, not 1")
        else:
            notes.append(f"net.ipv6.conf.{name}.disable_ipv6 = 1")
    for name in args.vnet:
        if name not in names:
            failures.append(f"--vnet {name} is not an agent VNet of {paths.sysctl_file}")

    if timer_active(runner):
        notes.append("the dead-man timer is ARMED: cancel it once the health checks pass")
        failures += side_effects(runner, paths)
    for note in notes:
        print(f"note: {note}", file=out)
    for failure in failures:
        print(f"FAIL: {failure}", file=out)
    print(f"relay-agent-outer-filter check: {len(failures)} failed", file=out)
    return 1 if failures else 0


def cmd_check_file(args, runner: Runner, paths: Paths, out) -> int:
    path = Path(args.path) if args.path else paths.nft_file
    if not path.is_file():
        raise Unreadable(f"{path} is missing")
    listing, why = scratch_listing(runner, path)
    if listing is None:
        print(f"FAIL: {path} does not load: {why}", file=out)
        return 1
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    print(f"relay-agent-outer-filter check-file: {path} loads in a scratch namespace; sha256 {digest}", file=out)
    return 0


def cmd_attached(args, runner: Runner, paths: Paths, out) -> int:
    ports = attached_ports(paths, vnet_names(paths))
    for port in ports:
        print(port, file=out)
    print(f"relay-agent-outer-filter attached: {len(ports)} port(s) on the agent VNet bridges", file=out)
    return 1 if ports else 0


def need_root(paths: Paths) -> None:
    if not paths.test and os.geteuid() != 0:
        raise Unreadable("run as root on the Proxmox host")


def write_before(paths: Paths, lines: list) -> None:
    """In one step: the watch reads this file every half minute."""
    paths.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    scratch = paths.before_file.with_suffix(".tmp")
    scratch.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(scratch, paths.before_file)


def cmd_record(args, runner: Runner, paths: Paths, out) -> int:
    need_root(paths)
    if timer_active(runner):
        print("ERROR: the dead-man timer is armed. Its reading is what `deadman cancel` compares with; nothing recorded", file=out)
        return 1
    lines = other_rules(runner, paths)
    before = read_text(paths.before_file).splitlines() if paths.before_file.exists() else []
    if lines == before:
        print(f"the other rules of this host are as they were at the last reading: {len(lines)} lines", file=out)
        return 0
    write_before(paths, lines)
    print(f"RECORDED: {len(lines)} lines of other rules and forwarding switches. What moved since the last reading:", file=out)
    for line in difflib.unified_diff(before, lines, "last reading", "now", lineterm="", n=0):
        print(line, file=out)
    return 0


def cmd_deadman(args, runner: Runner, paths: Paths, out) -> int:
    def log(text) -> None:
        try:
            print(f"{DEADMAN} {text}", file=out, flush=True)
        except OSError:
            pass  # nobody takes the line (a journal that is gone): the steps of `fire` go on

    if args.action == "status":
        if timer_active(runner):
            log("ARMED")
            show_timer(runner, out)
            return 0
        log("NOT ARMED")
        if fired_at(paths):
            log(f"it FIRED at {fired_at(paths)}. Read the runbook, 'If the timer fired'.")
        return 3

    need_root(paths)
    if args.action == "arm":
        if not 2 <= args.minutes <= 30:
            log("ERROR: --minutes must be from 2 to 30 (the plan's other timers use 10)")
            return 2
        if timer_active(runner):
            log("ERROR: the timer is already armed. Cancel it first.")
            return 1
        ports = attached_ports(paths, vnet_names(paths))
        if ports:
            log(f"ERROR: something is attached to an agent VNet: {', '.join(ports)}.")
            log("Firing removes the table, and a VNet with no table is unfiltered. Stop every agent VM first.")
            return 1
        before = other_rules(runner, paths)
        runner(["systemctl", "reset-failed", f"{DEADMAN}.timer", f"{DEADMAN}.service"])
        write_before(paths, before)
        (paths.state_dir / "armed-at").write_text(now() + "\n", encoding="utf-8")
        started = runner([
            "systemd-run", f"--unit={DEADMAN}", f"--on-active={args.minutes}min",
            "--timer-property=AccuracySec=1s",
            "--description=Remove the Relay agent outer filter table unless cancelled",
            args.self_path, "deadman", "fire",
        ])
        if started.code != 0 or not timer_active(runner):
            log(f"ERROR: the timer is not active after systemd-run (exit {started.code}). DO NOT LOAD THE TABLE.")
            return 1
        # The unit may load a table again: this timer watches it. The watch may not, for the file can be a release's by now. So the
        # mark of a drill goes first: without `fired` beside it the watch would load.
        drill_mark(paths).unlink(missing_ok=True)
        (paths.state_dir / "fired").unlink(missing_ok=True)
        log(f"armed for {args.minutes} minutes")
        show_timer(runner, out)
        return 0

    if args.action == "cancel":
        armed, fired = timer_active(runner), None
        if armed:
            problems = side_effects(runner, paths)
            if problems:
                log("ERROR: NOT cancelled. The table is not the only thing that changed on this host:")
                for problem in problems:
                    print(f"FAIL: {problem}", file=out)
                log("the timer stays armed and removes the table when it fires")
                return 1
            if live_listing(runner) is None:
                # Or the timer took them away itself. systemd calls it active until its program is over, so the program is asked.
                fired = firing(runner, paths)
                if not fired:
                    log("ERROR: NOT cancelled. A table of the file is not loaded, so nothing here says that it is harmless.")
                    log("the timer is left as it is: while it is armed it removes the others when it fires")
                    return 1
            else:
                runner(["systemctl", "stop", f"{DEADMAN}.timer"])
                if timer_active(runner):
                    log("ERROR: the timer is still active after stop")
                    return 1
        fired = fired or firing(runner, paths)  # also in the seconds in which this read the rules
        if fired:
            log(f"ERROR: it FIRED {fired}. Read the runbook, 'If the timer fired'.")
            return 1
        log("cancelled" if armed else "the timer is not armed; nothing to cancel")
        return 0 if armed else 3  # 0 says that the tables and the other rules were judged

    # fire: what the timer runs. The table first. Every step runs whatever became of the others: nobody else takes it back.
    log("FIRING: nobody cancelled the timer; removing the table and disabling the unit")
    code = 0

    def wrong(text) -> None:
        nonlocal code
        code = 1
        log(f"ERROR: {text}")

    def step(argv: list) -> bool:
        try:
            done = runner(argv)
        except Unreadable as error:
            wrong(error)
            return False
        if done.code != 0 and not (argv[0] == "nft" and "No such file or directory" in done.err):
            wrong(f"{' '.join(argv)}: exit {done.code}: {done.err.strip()}")
            return False
        return True

    deletes = [["nft", "delete", "table", *table] for table in TABLES]
    for argv in deletes:
        step(argv)
    try:
        paths.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        (paths.state_dir / "fired").write_text(now() + "\n", encoding="utf-8")
    except OSError as error:
        wrong(f"the mark could not be written: {error}")
    # Once more at the end: the unit may have been loading the table in this very second. With the mark there it loads none.
    step(["systemctl", "disable", UNIT])
    if not step(["systemctl", "stop", UNIT]):
        log(f"a load that is under way goes on: its tables are deleted in {LOAD_ENDS_S} s")
        time.sleep(LOAD_ENDS_S)
    for argv in deletes:
        step(argv)
    log("DONE. The agent VNets are now unfiltered: attach nothing. Read the runbook, 'If the timer fired'.")
    return code


# --- the watch -----------------------------------------------------------------------------------------------


def number(lines: list) -> int:
    """48 bits of the hash of these lines: a Prometheus sample holds it exactly. Equal numbers, equal lines."""
    return int(hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()[:12], 16)


def rule_counters(runner: Runner) -> dict:
    """{(table, chain, the rule without its counter): packets} as the kernel counts them now."""
    counted = {}
    for table in TABLES:
        listed = runner(["nft", "list", "table", *table])
        if listed.code != 0:
            raise Unreadable(f"nft list table: exit {listed.code}: {listed.err.strip()}")
        chain = ""
        for raw in listed.out.splitlines():
            line = raw.strip()
            opened = RULE_CHAIN.match(line)
            chain = opened.group(1) if opened else chain
            found = COUNTER.search(line)
            if found:
                key = (table[1], chain, (line[:found.start()] + line[found.end():]).strip())
                counted[key] = counted.get(key, 0) + int(found.group(1))
    return counted


def boot_order(runner: Runner, paths: Paths) -> bool:
    """Read, not tried by a reboot: the tables are loaded at boot before the network comes up and before any guest."""
    if fired_at(paths):
        return False
    shown = {}
    for unit, wanted in ((UNIT, "Before"), (NETWORK_UNIT, "After")):
        result = runner(["systemctl", "show", unit, "--property=UnitFileState", f"--property={wanted}"])
        if result.code != 0:
            raise Unreadable(f"systemctl show {unit}: exit {result.code}: {result.err.strip()}")
        shown[unit] = dict(line.split("=", 1) for line in result.out.splitlines() if "=" in line)
    return (shown[UNIT].get("UnitFileState") == "enabled" and set(FIRST) <= set(shown[UNIT].get("Before", "").split())
            and FIRST[0] in shown[NETWORK_UNIT].get("After", "").split())


def drill_allowed(paths: Paths):
    """(the one VM whose Job may ask for a drill, the one run that may), or None: this host makes none, or that run had its
    drill. So a drill ends itself, and no release has to end it."""
    if not paths.watch_file.is_file():
        return None
    try:
        named = json.loads(read_text(paths.watch_file))
        vmid, run = named["drill_vmid"], named["drill_run"]
    except (KeyError, TypeError, ValueError) as error:
        raise Unreadable(f"{paths.watch_file}: {error}") from error
    if vmid is None:
        return None
    if isinstance(vmid, bool) or not isinstance(vmid, int) or vmid < 100:
        raise Unreadable(f"{paths.watch_file}: drill_vmid is neither null nor a VMID")
    if not isinstance(run, str) or not re.fullmatch(DRILL_RUN, run):
        raise Unreadable(f"{paths.watch_file}: drill_run is no name of a run")
    return None if drill_state(paths).get("run") == run else (vmid, run)


def drill_state(paths: Paths) -> dict:
    """{"run", "table", "seconds", "at"} of the last drill. `seconds` is None when the VM was not stopped in time."""
    file = paths.state_dir / "drill.json"
    try:
        return json.loads(read_text(file)) if file.is_file() else {}
    except ValueError as error:
        raise Unreadable(f"{file}: {error}") from error


def write_drill_state(paths: Paths, state: dict) -> None:
    paths.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    scratch = paths.state_dir / ".drill.json.tmp"
    scratch.write_text(json.dumps(state, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(scratch, paths.state_dir / "drill.json")


def attached_guests(paths: Paths) -> set:
    """The VMIDs on the agent VNet bridges; None for a port that is no guest's."""
    found = set()
    for port in attached_ports(paths, vnet_names(paths)):
        match = GUEST_PORT.fullmatch(port.split("/", 1)[1])
        found.add(int(match.group(1) or match.group(2)) if match else None)
    return found


def drill_asked(paths: Paths, vmid: int):
    """The run whose Job asks, or None. The description is the `#` lines of the VM's own section of its file."""
    file = paths.guest_config / f"{vmid}.conf"
    if attached_guests(paths) != {vmid} or not file.is_file():
        return None
    head = read_text(file).split("\n[", 1)[0]
    words = set(DRILL_WORD.findall("\n".join(line for line in head.splitlines() if line.startswith("#"))))
    return words.pop() if len(words) == 1 else None


def drill_mark(paths: Paths) -> Path:
    """There while a drill has the tables away, and until they are loaded again."""
    return paths.state_dir / "drill-running"


def restore(runner: Runner, paths: Paths, out) -> bool:
    """The tables are loaded, and the mark of a running drill goes. Nothing to do when no drill was running."""
    mark = drill_mark(paths)
    if not mark.exists():
        return True
    if fired_at(paths):
        mark.unlink(missing_ok=True)  # here and below: a timer that is being armed takes it as well
        print(f"{WATCH} the dead-man timer fired after the drill: the tables stay away", file=out)
        return True
    try:
        loaded = runner(["nft", "-f", str(paths.nft_file)])
        missing = loaded.err.strip() if loaded.code != 0 else "no error" if live_listing(runner) is None else None
    except Unreadable as error:
        missing = str(error)
    if missing is not None:
        print(f"{WATCH} ERROR: THE TABLES ARE NOT LOADED after the drill: {missing}", file=out)
        return False
    mark.unlink(missing_ok=True)
    print(f"{WATCH} the tables are loaded again", file=out)
    return True


def drill(runner: Runner, paths: Paths, vmid: int, run_name: str, out, clock=time) -> None:
    """Takes the tables away and measures how long the guard needs to stop the VM."""
    import fcntl

    paths.release_lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(paths.release_lock, "a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print(f"{WATCH} a release is being applied: the drill waits", file=out)
            return
        # A table whose timer fired is there by hand only, and `restore` would not bring it back.
        if timer_active(runner) or fired_at(paths) or live_listing(runner) is None:
            print(f"{WATCH} the tables are being changed, are not loaded or had their timer fire: the drill waits", file=out)
            return
        state = {"run": run_name, "table": table_id(paths), "seconds": None, "at": clock.time()}
        write_drill_state(paths, state)  # before anything is taken away: a run gets one drill, however it ends
        drill_mark(paths).write_text(run_name + "\n", encoding="utf-8")
        print(f"{WATCH} DRILL {run_name}: the tables are taken away; the guard must stop VM {vmid} within {DRILL_SECONDS} s",
              file=out)
        begun = clock.monotonic()
        try:
            for table in TABLES:
                gone = runner(["nft", "delete", "table", *table])
                if gone.code != 0:
                    raise Unreadable(f"nft delete table: exit {gone.code}: {gone.err.strip()}")
            while clock.monotonic() - begun < DRILL_SECONDS:
                if vmid not in attached_guests(paths):
                    state["seconds"] = round(clock.monotonic() - begun, 1)
                    break
                clock.sleep(DRILL_POLL_SECONDS)
        finally:
            restore(runner, paths, out)
        write_drill_state(paths, state)
        print(f"{WATCH} DRILL {run_name}: " + (f"the VM was stopped after {state['seconds']} s" if state["seconds"] is not None
                                               else f"FAILED, the VM still ran after {DRILL_SECONDS} s"), file=out)


def table_id(paths: Paths) -> int:
    return int(hashlib.sha256(paths.nft_file.read_bytes()).hexdigest()[:12], 16)


def measurements(runner: Runner, paths: Paths, vmid, clock=time) -> str:
    """The textfile. Every line comes from this one reading, and the time of it is one of them."""
    node = socket.gethostname().split(".")[0] if not paths.test else "sample"
    lines = []

    def add(name, value, **labels):
        escaped = (value_.replace("\\", "\\\\").replace('"', '\\"') for value_ in labels.values())
        shown = ",".join(f'{key}="{text}"' for key, text in zip(("pve_node", *labels), (node, *escaped)))
        lines.append(f"{METRIC}{name}{{{shown}}} {value}")

    loaded = live_listing(runner) is not None
    add("loaded", int(loaded))
    add("table_id", table_id(paths))
    if loaded:
        for (table, chain, rule), packets in sorted(rule_counters(runner).items()):
            add("rule_packets", packets, table=table, chain=chain, rule=rule)
    add("boot_order", int(boot_order(runner, paths)))
    for when, rules in (("armed", read_text(paths.before_file).splitlines() if paths.before_file.exists() else None),
                        ("now", other_rules(runner, paths))):
        if rules is not None:
            add("host_rules", number(rules), when=when)
            add("host_rule_lines", len(rules), when=when)
    add("drill_vmid", vmid or 0)
    state = drill_state(paths)
    if state:
        add("drill_seconds", -1 if state["seconds"] is None else state["seconds"], run=state["run"])
        add("drill_table_id", state["table"], run=state["run"])
    add("read_timestamp_seconds", int(clock.time()))
    return "\n".join(lines) + "\n"


def cmd_watch(args, runner: Runner, paths: Paths, out, clock=time) -> int:
    need_root(paths)
    restored = restore(runner, paths, out)
    if args.restore:
        return 0 if restored else 1
    allowed = drill_allowed(paths)
    if restored and allowed is not None and drill_asked(paths, allowed[0]) == allowed[1]:
        drill(runner, paths, *allowed, out, clock)
        allowed = drill_allowed(paths)  # over, unless it had to wait
    text = measurements(runner, paths, allowed[0] if allowed else None, clock)
    paths.textfile_dir.mkdir(parents=True, exist_ok=True)
    scratch = paths.textfile_dir / f".{TEXTFILE}.tmp"
    scratch.write_text(text, encoding="utf-8")
    os.chmod(scratch, 0o644)
    os.replace(scratch, paths.textfile_dir / TEXTFILE)
    return 1 if drill_mark(paths).exists() else 0  # the tables are away, and `loaded` says so


def main(argv: list, runner: Runner = run, paths: Paths = Paths(), out=sys.stdout) -> int:
    parser = argparse.ArgumentParser(description="The Relay agent outer filter: check, dead-man timer and watch.")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check")
    check.add_argument("--vnet", action="append", default=[], help="an agent VNet that must exist here; repeat")
    check.add_argument("--require-enabled", action="store_true", help="fail unless the unit is enabled at boot")
    check.add_argument("--sha256", help="the hash of the table file the caller expects")
    check_file = sub.add_parser("check-file")
    check_file.add_argument("path", nargs="?")
    sub.add_parser("attached")
    deadman = sub.add_parser("deadman")
    deadman.add_argument("action", choices=("arm", "status", "cancel", "fire"))
    deadman.add_argument("--minutes", type=int, default=DEFAULT_MINUTES)
    deadman.set_defaults(self_path=os.path.realpath(__file__))
    sub.add_parser("record")
    watch = sub.add_parser("watch")
    watch.add_argument("--restore", action="store_true", help="only load the tables again if a drill was cut off")
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2
    for name in getattr(args, "vnet", []):
        if not IFACE.fullmatch(name):
            print(f"bad --vnet {name!r}", file=out)
            return 2
    if getattr(args, "sha256", None) is not None and not re.fullmatch(r"[0-9a-f]{64}", args.sha256):
        print("bad --sha256", file=out)
        return 2
    handler = {"check": cmd_check, "check-file": cmd_check_file, "attached": cmd_attached, "deadman": cmd_deadman,
               "record": cmd_record, "watch": cmd_watch}
    try:
        return handler[args.command](args, runner, paths, out)
    except Unreadable as error:
        print(f"UNREADABLE: {error}", file=out)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
