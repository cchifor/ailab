#!/usr/bin/python3
"""The host outer filter of the Relay agent VNets: the read-only check and the local dead-man timer.

Stage S20e of the VM-per-agent provider plan (relay repository,
docs/plans/2026-12-25-vm-provider/plan.md, A5 "Outer layer"). Installed by the ailab role
relay_agent_outer_filter as /usr/local/sbin/relay-agent-outer-filter. Runbook:
docs/runbooks/relay-agent-outer-filter.md (ailab).

    relay-agent-outer-filter check [--vnet NAME]... [--require-enabled] [--sha256 HEX]
    relay-agent-outer-filter check-file [PATH]
    relay-agent-outer-filter attached
    relay-agent-outer-filter deadman arm [--minutes N]
    relay-agent-outer-filter deadman status | cancel | fire

check       read-only. Passes when:
              1. the installed table file has the hash that was installed beside it (and `--sha256`,
                 which is how the D14 guard pins the hash it holds);
              2. the file loads, in a scratch network namespace that is thrown away;
              3. the table in the kernel reads exactly as the file does when loaded in that namespace
                 (`nft -s list table`, so counters do not count as a difference);
              4. the unit that loads it at boot is active (and enabled, with `--require-enabled`);
              5. `nftables.service` is not enabled: it runs `flush ruleset`, which would remove this
                 table and every iptables rule on the host;
              6. `disable_ipv6` reads 1 on every agent VNet bridge that exists on this host, and each
                 `--vnet` exists.
            Exit 0 pass, 1 fail, 2 unreadable or bad arguments.
check-file  only step 2, for a file that is not loaded yet. It never touches the host's own rules.
attached    lists what is plugged into the agent VNet bridges. Exit 0 nothing, 1 something.
deadman     a transient systemd timer that removes the table unless it is cancelled. `arm` before
            the table is loaded or changed; `cancel` after the host's health checks pass. It needs no
            network, no quorum and no API, and it does not write to /etc/pve. `arm` refuses while
            anything is plugged into an agent VNet: with the table gone a VNet is unfiltered, so the
            timer may only run while no agent VM is attached. When it fires it also disables the
            unit, so that a reboot does not load the same table again.
            `status` exits 0 while armed and 3 when not.

Standard library only.
"""
import argparse
import datetime
import difflib
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable, NamedTuple

FAMILY = "inet"
TABLE = "relay_agent_outer"
UNIT = "relay-agent-outer-filter.service"
DEADMAN = "relay-agent-outer-filter-deadman"
FLUSHING_UNIT = "nftables.service"
DEFAULT_MINUTES = 10
READ_TIMEOUT_S = 30
IFACE = re.compile(r"[a-z][a-z0-9]{0,7}")
SYSCTL_LINE = re.compile(r"^-?net\.ipv6\.conf\.([a-z][a-z0-9]{0,7})\.disable_ipv6\s*=\s*1$")
SCRATCH = f'nft -f "$1" && nft -s list table {FAMILY} {TABLE}'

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
    def proc_ipv6(self) -> Path:
        return self.root / "proc/sys/net/ipv6/conf"

    @property
    def sys_net(self) -> Path:
        return self.root / "sys/class/net"


class Unreadable(Exception):
    """A command or a file gave no usable answer: the check cannot say pass or fail."""


def run(argv: list) -> Result:
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=READ_TIMEOUT_S, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Unreadable(f"{' '.join(argv)}: {error}") from error
    return Result(done.returncode, done.stdout, done.stderr)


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
    """The table as the kernel holds it, or None when it is not loaded."""
    result = runner(["nft", "-s", "list", "table", FAMILY, TABLE])
    if result.code == 0:
        return result.out
    if "No such file or directory" in result.err:
        return None
    raise Unreadable(f"nft list table: exit {result.code}: {result.err.strip()}")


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


def timer_active(runner: Runner) -> bool:
    return runner(["systemctl", "is-active", "--quiet", f"{DEADMAN}.timer"]).code == 0


def fired_at(paths: Paths):
    marker = paths.state_dir / "fired"
    return marker.read_text(encoding="utf-8").strip() if marker.exists() else None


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
        failures.append(f"table {FAMILY} {TABLE} is not loaded")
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
    flushing = runner(["systemctl", "is-enabled", FLUSHING_UNIT]).out.strip()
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
    fired = fired_at(paths)
    if fired:
        notes.append(f"the dead-man timer FIRED at {fired}")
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


def cmd_deadman(args, runner: Runner, paths: Paths, out) -> int:
    log = lambda text: print(f"{DEADMAN} {text}", file=out)  # noqa: E731

    if args.action == "status":
        if timer_active(runner):
            log("ARMED")
            print(runner(["systemctl", "list-timers", f"{DEADMAN}.timer", "--no-pager"]).out, end="", file=out)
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
        runner(["systemctl", "reset-failed", f"{DEADMAN}.timer", f"{DEADMAN}.service"])
        paths.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        (paths.state_dir / "fired").unlink(missing_ok=True)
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
        log(f"armed for {args.minutes} minutes")
        print(runner(["systemctl", "list-timers", f"{DEADMAN}.timer", "--no-pager"]).out, end="", file=out)
        return 0

    if args.action == "cancel":
        if not timer_active(runner):
            log("the timer is not armed; nothing to cancel")
            if fired_at(paths):
                log(f"ERROR: it FIRED at {fired_at(paths)}. Read the runbook, 'If the timer fired'.")
                return 1
            return 0
        runner(["systemctl", "stop", f"{DEADMAN}.timer"])
        if timer_active(runner):
            log("ERROR: the timer is still active after stop")
            return 1
        log("cancelled")
        return 0

    # fire: what the timer runs. The table first; every later step runs whatever the earlier ones did.
    log("FIRING: nobody cancelled the timer; removing the table and disabling the unit")
    code = 0
    deleted = runner(["nft", "delete", "table", FAMILY, TABLE])
    if deleted.code != 0 and "No such file or directory" not in deleted.err:
        log(f"ERROR: nft delete table: exit {deleted.code}: {deleted.err.strip()}")
        code = 1
    try:
        paths.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        (paths.state_dir / "fired").write_text(now() + "\n", encoding="utf-8")
    except OSError as error:
        log(f"could not write the fired marker: {error}")
    for verb in ("disable", "stop"):
        done = runner(["systemctl", verb, UNIT])
        if done.code != 0:
            log(f"systemctl {verb} {UNIT}: exit {done.code}")
    log("DONE. The agent VNets are now unfiltered: attach nothing. Read the runbook, 'If the timer fired'.")
    return code


def main(argv: list, runner: Runner = run, paths: Paths = Paths(), out=sys.stdout) -> int:
    parser = argparse.ArgumentParser(description="The Relay agent outer filter: check and dead-man timer.")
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
    handler = {"check": cmd_check, "check-file": cmd_check_file, "attached": cmd_attached, "deadman": cmd_deadman}
    try:
        return handler[args.command](args, runner, paths, out)
    except Unreadable as error:
        print(f"UNREADABLE: {error}", file=out)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
