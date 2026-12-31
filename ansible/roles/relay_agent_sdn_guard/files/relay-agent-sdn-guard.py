#!/usr/bin/python3
"""The local guard of an SDN apply on a Proxmox host: nobody has to arm anything by hand.

Relay VM-per-agent provider (relay issue 1051), host tier. Installed by the ailab role relay_agent_sdn_guard as
/usr/local/sbin/relay-agent-sdn-guard. Runbook: docs/runbooks/relay-agent-host-pull.md (ailab), "The SDN guard".

An SDN apply is made by the in-cluster applier through the Proxmox API. It makes Proxmox rewrite
/etc/network/interfaces.d/sdn and reload networking on every host. If that cuts a host off, nobody can reach it
to undo it. scripts/relay-agent-sdn-deadman.sh restores the files and reloads, but an operator had to arm it on
every host before the apply. This guard does the same job with no operator:

    snapshot   while the host is healthy and nothing is staged, keep a copy of the SDN interfaces file and of
               /etc/network/interfaces: the last-known-good. With it a reading of the host's RULES (below).
    watch      started by relay-agent-sdn-guard.path when the SDN file changes, and by relay-agent-sdn-guard.timer for a
               change that no file event told of: one made at boot, or in the moment a watch ended. It ends at once
               when the files are the last-known-good, but for a restore whose reload failed: that one is made again
               while the host is red. For a window of SECONDS it reads the host's
               health, and compares the rules with the reading from before. A reading that hangs is cut off when the window
               ends, because the window is the time a cut-off host stays cut off. Enough consecutive good readings: the new
               files become the last-known-good. Still red when the window ends, or the rules different on as many
               readings: the last-known-good is handed to the dead-man script and its `fire` runs, which puts both
               files back and runs `ifreload -a`. No network, no quorum and no API are needed.
    status     ready or not, and why. `--write-metric` exports relay_agent_sdn_guard_ready, which the
               in-cluster precheck shows before an SDN plan is approved. Exit 0 ready, 3 not ready.

The dead-man script restores copies of its own, and they are written when the last-known-good is saved: a restore must need no
room on the disk. When that could not be, because the disk was full or an operator's dead-man timer was armed, the next `snapshot` or
`status` writes them, and only while the files are the last-known-good, nothing is staged, no watch runs and systemd says that no
such timer is armed. Not ready while they cannot be written, or while systemd does not say it. An armed timer itself is no reason:
it restores what it was armed with.

Not ready while /etc/network/interfaces.new exists: the apply's reload would activate that staged file. Not
ready either, on a host whose row of vnets.yaml is marked `apply` (config `require_outer_table`), while the
outer filter table `inet relay_agent_outer` is not in the kernel: that host is about to get an agent VNet, and
no guest may be attached to a VNet the outer table does not cover. Nor, on that host, while the edge proxy does not know its
address as an agent's (config `edge`): an agent VM leaves the host with the host's address, so what the host itself is
answered is what an agent would get. One name that agents need must be served, and one that they must not have refused with
403. These two requests are the only connections this program opens. The health reading is
`relay-agent-host-pull health --once`, so the guard and the pull wrapper judge the host the same way.

THE RULES. Proxmox's SDN can write packet-filter rules of its own when it brings a VNet up: a translation, and a raw rule
that puts the firewall bridge (`fwbr+`) of EVERY guest of the host into another conntrack zone. Nothing of that is asked for
(kubernetes/infra/relay-agent-sdn keeps `snat = false`), so nothing of it may appear. The reading holds, in order and without
counters:
    - every nftables rule, the outer table's included, and every iptables and ip6tables rule. Conntrack-zone rules are among
      them. Left out are only pve-firewall's own chains and every line that names one, the jumps from the base chains too: its
      service writes and deletes them by itself, with the guests and when the firewall is switched. `nft`, `iptables-save` and
      `ip6tables-save` have to be there: without one of them the host is not ready;
    - every forwarding switch of the host, IPv4 and IPv6, per interface, and the bridge-nf-call switches.
`snapshot` and `status` take it again while the network files are the last-known-good, so it is at most one run of the pull
timer old when an apply comes; `watch` never does before it has judged. After an apply this may differ and nothing else: the
two forwarding switches of this host's own agent VNet (config `vnet`), which the apply may turn on and not off, and an interface
that came or went, the VNet's own or a guest's. ifupdown2 turns both on for every bridge with an address. The IPv6 one is allowed
only while the host as a whole forwards no IPv6, `net.ipv6.conf.all.forwarding` 0 after the apply: the kernel asks that one alone.
Anything beyond that is red. After the files are back, the guard also deletes the two rules Proxmox's SDN writes, when one was
added and outlived the reload, and puts back a switch that moved. It deletes no other rule: a rule it does not know is REPORTED,
in the journal, in `rules-changed.json` beside the last-known-good, and as relay_agent_sdn_guard_rules_changed (alert
RelayAgentSdnRulesChanged), and the host stays not ready until the difference is gone.

Standard library only.
"""
import argparse
import datetime
import difflib
import hashlib
import http.client
import ipaddress
import json
import os
import re
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path
from typing import NamedTuple

PROGRAM = "relay-agent-sdn-guard"
PATH_UNIT = "relay-agent-sdn-guard.path"
DEADMAN_TIMER = "relay-agent-sdn-deadman.timer"
OUTER_TABLE = ("inet", "relay_agent_outer")
TEST_ROOT_ENV = "RELAY_AGENT_SDN_GUARD_TEST_ROOT"
NOT_READY = 3
# What a command may take. In the window of a watch each gets less, when less is left. The unit's TimeoutStartSec has room for all of
# them, one after the other: whoever makes one longer looks there too.
HEALTH_S = 120
RULES_S = 60
# Between the end of the window and the restored files: systemd is asked about an operator's own timer, then `fire` runs. The
# unit's TimeoutStartSec leaves room for both.
ASK_SYSTEMD_S = 30
FIRE_S = 600
KILLED_S = 5
# A change that comes while a watch runs starts no second one. So one run judges again when the files are not the ones it
# has just kept: once, and TimeoutStartSec has room for both windows.
JUDGEMENTS = 2


class Paths(NamedTuple):
    """Where things are on the host. The offline test passes a scratch directory as `root`."""

    root: Path = Path("/")
    test: bool = False

    @property
    def sdn(self) -> Path:
        return self.root / "etc/network/interfaces.d/sdn"

    @property
    def main(self) -> Path:
        return self.root / "etc/network/interfaces"

    @property
    def staged(self) -> Path:
        return self.root / "etc/network/interfaces.new"

    @property
    def config(self) -> Path:
        return self.root / "etc/relay-agent-sdn-guard/config.json"

    @property
    def state(self) -> Path:
        return self.root / "var/lib/relay-agent-sdn-guard"

    @property
    def good(self) -> Path:
        return self.state / "last-known-good"

    @property
    def rules(self) -> Path:
        return self.state / "rules.json"

    @property
    def rules_changed(self) -> Path:
        return self.state / "rules-changed.json"

    @property
    def unfinished(self) -> Path:
        """There from the beginning of a restore until its `fire` has exited 0."""
        return self.state / "restore-unfinished"

    @property
    def proc_net(self) -> Path:
        return self.root / "proc/sys/net"

    @property
    def deadman_state(self) -> Path:
        return self.root / "var/lib/relay-agent-sdn-deadman"

    @property
    def textfile_dir(self) -> Path:
        return self.root / "var/lib/prometheus/node-exporter"


class Unusable(Exception):
    """The guard cannot work as it is installed."""


class Unreadable(Exception):
    """The host's rules could not be read, so nothing can be said about them."""


def log(text):
    print(f"{PROGRAM}: {text}", flush=True)


def now_text():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def tool(paths, absolute):
    """An absolute path on the host; the bare name, found on PATH, in the offline test."""
    return Path(absolute).name if paths.test else absolute


def run(argv, timeout, **options):
    """subprocess.run, but it returns when the time is over. That one waits for the killed child without a limit, and a child
    that waits for a dead mount may not end."""
    child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, **options)
    try:
        out, err = child.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        child.kill()
        try:
            child.wait(KILLED_S)
        except subprocess.TimeoutExpired:
            log(f"{argv[0]} was killed and does not end; going on without it")
        raise
    return subprocess.CompletedProcess(argv, child.returncode, out, err)


def call(argv, env=None, timeout=ASK_SYSTEMD_S, quiet=False):
    try:
        silent = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL} if quiet else {}
        return run(argv, timeout, env=env, **silent).returncode
    except (OSError, subprocess.TimeoutExpired) as error:
        log(f"{argv[0]}: {error}")
        return 127


def read(argv, timeout=RULES_S):
    """The output of a read-only command. A program that is not on this host gives no reading either."""
    try:
        done = run(argv, timeout, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace")
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Unreadable(f"{argv[0]}: {error}") from error
    if done.returncode != 0:
        raise Unreadable(f"{' '.join(argv)}: exit {done.returncode}: {done.stderr.strip()}")
    return done.stdout


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def load_config(paths):
    try:
        config = json.loads(paths.config.read_text(encoding="utf-8"))
        deadman, health = config["deadman"], config["health"]
        numbers = {key: int(config[key]) for key in ("window_s", "interval_s", "settle_s", "green_rounds")}
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise Unusable(f"{paths.config} cannot be used: {error}") from error
    if not (isinstance(deadman, str) and deadman.startswith("/") and deadman.endswith("/relay-agent-sdn-deadman.sh")):
        raise Unusable("config: deadman must be the absolute path of relay-agent-sdn-deadman.sh")
    if not (isinstance(health, str) and health.startswith("/")):
        raise Unusable("config: health must be the absolute path of relay-agent-host-pull")
    vnet = config.get("vnet") or ""
    if not isinstance(vnet, str) or (vnet and not re.fullmatch(r"[a-z][a-z0-9]{0,7}", vnet)):
        raise Unusable("config: vnet is not an SDN VNet id")
    require_outer = config.get("require_outer_table", False)
    if not isinstance(require_outer, bool):
        raise Unusable("config: require_outer_table must be true or false")
    edge = config.get("edge") or None
    if edge is not None:
        try:
            edge = {"address": str(ipaddress.IPv4Address(edge["address"])), "port": int(edge.get("port", 443)),
                    "served": edge["served"], "refused": edge["refused"]}
            names = all(isinstance(edge[key], str) and re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", edge[key])
                        for key in ("served", "refused"))
        except (KeyError, TypeError, ValueError):
            names = False
        if not names or edge["served"] == edge["refused"]:
            raise Unusable("config: edge must hold an address and two host names, one served and one refused")
    floor = 0 if paths.test else 1
    if not (floor <= numbers["interval_s"] <= 60 and 0 <= numbers["settle_s"] <= 120
            and 1 <= numbers["green_rounds"] <= 10 and 30 * floor <= numbers["window_s"] <= 540):
        raise Unusable("config: window, interval, settle or green rounds out of range (the window is at most 540 s)")
    return {"deadman": deadman, "health": health, "vnet": vnet, "require_outer_table": require_outer,
            "edge": edge, **numbers}


# ---- the rules -------------------------------------------------------------------------------------------------------

# The chains pve-firewall writes per guest and per rule set, and its jumps to them.
FIREWALL_CHAIN = re.compile(r"(PVEFW-|GROUP-|\b(tap|veth|fwbr)\d+[ip]\d+-)")
OPEN_CHAIN = re.compile(r"type \w+ hook \w+ (device \S+ )?priority [^;]+; policy accept;|:\S+ ACCEPT")
BRIDGE_SWITCHES = ("bridge-nf-call-iptables", "bridge-nf-call-ip6tables", "bridge-nf-call-arptables")
# What Proxmox's SDN writes for a subnet with SNAT (pve-network, SimplePlugin.pm), as `iptables-save` prints it. These are
# the only rules this guard ever deletes, and only one that was not there before the apply.
SDN_RULES = (
    ("raw", re.compile(r"-A PREROUTING -i fwbr\+ -j CT --zone \d+")),
    ("nat", re.compile(r"-A POSTROUTING -s [0-9a-f.:/]+ -o [A-Za-z0-9._-]+ -j (SNAT --to-source [0-9a-f.:]+|MASQUERADE)")),
)


def nft_groups(text):
    """{where: [line, ...]} of `nft -s list ruleset`; `where` is the table and chain (or set) a line is in."""
    groups, block = {}, []
    for raw in text.splitlines():
        line = re.sub(r" expires \S+", "", raw.strip())  # a set element's remaining time
        if not line or line.startswith("#"):
            continue
        if line.endswith("{"):
            block.append(line[:-1].strip())
            groups.setdefault("nft " + " / ".join(block), [])
        elif line == "}":
            if not block:
                raise Unreadable("nft list ruleset: the braces do not match")
            block.pop()
        else:
            groups.setdefault("nft " + " / ".join(block), []).append(line)
    return groups


def iptables_groups(program, text):
    groups, table = {}, ""
    for raw in text.splitlines():
        line = re.sub(r"\s*\[\d+:\d+\]\s*", " ", raw).strip()  # the packet and byte counts
        if line.startswith("*"):
            table = line[1:]
        elif line.startswith((":", "-")):
            groups.setdefault(f"{program} {table} {line.split()[0 if line[0] == ':' else 1].lstrip(':')}", []).append(line)
    return groups


def no_limit(most):
    return most


def read_rules(paths, limit=no_limit):
    """{groups: {where: [line, ...]}, switches: {name: value}}: the host as the docstring says it is compared.
    `limit(seconds)` is how much of that a command may take."""
    groups = nft_groups(read([tool(paths, "/usr/sbin/nft"), "-s", "list", "ruleset"], limit(RULES_S)))
    for program in ("iptables", "ip6tables"):
        groups.update(iptables_groups(program, read([tool(paths, f"/usr/sbin/{program}-save")], limit(RULES_S))))
    kept = {}
    for where, lines in groups.items():
        left = [line for line in lines if not FIREWALL_CHAIN.search(f"{where} {line}")]
        # A chain with no rule and `accept` as its policy judges nothing, and any `iptables -L` can make one.
        if any(not OPEN_CHAIN.fullmatch(line) for line in left):
            kept[where] = left
    switches = {}
    names = [f"bridge/{name}" for name in BRIDGE_SWITCHES] + ["ipv4/ip_forward"]
    try:
        for family in ("ipv4", "ipv6"):
            conf = paths.proc_net / family / "conf"
            names += [f"{family}/conf/{entry.name}/forwarding" for entry in (sorted(conf.iterdir()) if conf.is_dir() else [])]
        for name in names:
            try:
                switches[name] = (paths.proc_net / name).read_text(encoding="ascii").strip()
            except FileNotFoundError:
                continue  # not on this host, or an interface that went away just now
    except OSError as error:
        raise Unreadable(f"{paths.proc_net}: {error}") from error
    if "ipv4/ip_forward" not in switches:
        raise Unreadable(f"{paths.proc_net}/ipv4/ip_forward cannot be read")
    return {"groups": kept, "switches": switches}


def judge_rules(before, after, vnet):
    """What differs beyond what an SDN apply may change, as {rules: [[where, "+" or "-", line]], switches: {name:
    [before, after]}}. Both empty: only the expected."""
    rules = []
    for where in sorted(set(before["groups"]) | set(after["groups"])):
        old, new = before["groups"].get(where, []), after["groups"].get(where, [])
        rules += [[where, line[0], line[2:]] for line in difflib.ndiff(old, new) if old != new and line[0] in "+-"]
    switches, own, own_ipv6 = {}, f"ipv4/conf/{vnet}/forwarding", f"ipv6/conf/{vnet}/forwarding"
    for name in sorted(set(before["switches"]) | set(after["switches"])):
        old, new = before["switches"].get(name), after["switches"].get(name)
        family, _, rest = name.partition("/conf/")
        interface = rest.rpartition("/")[0]
        if old == new or (name == own and new == "1"):  # the apply turns it on. Without it the agents' VMs have no way out
            continue
        if name == own_ipv6 and new == "1":  # ifupdown2 does that on every bridge with an address; the kernel forwards IPv6 by `all`
            if after["switches"].get("ipv6/conf/all/forwarding") != "0":
                switches[name] = [old, new]
            continue
        if interface not in ("", "all", "default"):
            if new is None:
                continue  # the interface went: whether the host misses it is the health reading's question
            if old is None and name != own and new == after["switches"].get(f"{family}/conf/default/forwarding"):
                continue  # a new interface, as this host makes every new one
        switches[name] = [old, new]
    return {"rules": rules, "switches": switches}


def differs(diff):
    return bool(diff["rules"] or diff["switches"])


def describe(diff):
    return ([f"{sign} {where}: {line}" for where, sign, line in diff["rules"]]
            + [f"{name}: {old} -> {new}" for name, (old, new) in diff["switches"].items()])


def persisting(diff, before, now):
    """The part of a reported difference that is still there: what was added and is, what was removed and is not, and what
    was moved while its chain is not in the old order."""
    rules = []
    for where, sign, line in diff["rules"]:
        old, new = before["groups"].get(where, []), now["groups"].get(where, [])
        more = new.count(line) - old.count(line)
        moved = [where, "-" if sign == "+" else "+", line] in diff["rules"]
        if (old != new) if moved else (more > 0 if sign == "+" else more < 0):
            rules.append([where, sign, line])
    return {"rules": rules, "switches": {name: [old, new] for name, (old, new) in diff["switches"].items()
                                         if now["switches"].get(name) == new}}


def write_json(path, value):
    scratch = path.with_name(f".{path.name}.{os.getpid()}")
    scratch.write_text(json.dumps(value, indent=1) + "\n", encoding="utf-8")
    os.replace(scratch, path)


def load_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise Unreadable(f"{path}: {error}") from error


def keep_rules(paths):
    """Take the reading an apply is compared with. Only for a caller that knows the network files are the
    last-known-good, before and after it. While an undone apply's difference is reported nothing is taken: what it left on
    the host would become part of the "before", and the report would end by itself."""
    if paths.rules_changed.exists():
        log("a difference is reported; the reading from before it stays")
        return
    reading = read_rules(paths)
    if not matches_good(paths):
        raise Unreadable("the network files changed during the reading")
    try:
        old = load_json(paths.rules)
        for line in describe(judge_rules(old, reading, None))[:20] if old else []:
            log(f"since the reading of {old['read_at']}: {line}")
    except (Unreadable, KeyError, TypeError):
        log("the earlier reading of the host's rules was not usable; it is replaced")
    write_json(paths.rules, {"read_at": now_text(), **reading})


def open_change(paths):
    """The difference an undone apply left on the host, or None. The report goes when nothing of it is left."""
    diff = load_json(paths.rules_changed)
    if diff is None:
        return None
    before = load_json(paths.rules)
    if before is None:
        raise Unreadable("the reading from before the undone apply is gone")
    left = persisting(diff, before, read_rules(paths))
    if differs(left):
        return left
    paths.rules_changed.unlink()
    log("nothing of the difference an undone SDN apply left is there any more")
    return None


def compare_rules(paths, config, limit=no_limit):
    """The difference between the reading from before the apply and now."""
    before = load_json(paths.rules)
    if before is None:
        raise Unreadable("there is no reading of the host's rules from before the apply")
    return judge_rules(before, read_rules(paths, limit), config["vnet"])


def report(paths, diff):
    """Write the difference down for whoever reads the host later; with nothing different the report goes. The watch goes on
    without it when it cannot be written: the restore matters more."""
    try:
        if differs(diff):
            write_json(paths.rules_changed, diff)
        else:
            paths.rules_changed.unlink(missing_ok=True)
    except OSError as error:
        log(f"the report of what is different could not be written: {error}")


def undo_rules(paths, config):
    """After the files are back and reloaded: what is still different. Deletes a rule of SDN_RULES that was added, puts
    back a switch that moved, and reports the rest. True when the host is as it was."""
    try:
        before = load_json(paths.rules)
        if before is None:
            raise Unreadable("there is no reading of the host's rules from before the apply")
        now = read_rules(paths)
        diff = judge_rules(before, now, config["vnet"])
        # A rule that only moved is in the difference as "-" and as "+". What was added is there more often than before.
        for where, line in sorted({(where, line) for where, sign, line in diff["rules"] if sign == "+"}):
            program, table = (where.split() + ["", ""])[:2]
            if program in ("iptables", "ip6tables") and any(table == name and form.fullmatch(line) for name, form in SDN_RULES):
                argv = [tool(paths, f"/usr/sbin/{program}"), "-t", table, "-D", *shlex.split(line)[1:]]
                for _ in range(now["groups"][where].count(line) - before["groups"].get(where, []).count(line)):
                    log(f"deleting a rule Proxmox's SDN left behind: {program} {table} {line} (exit {call(argv, quiet=True)})")
        # The host-wide switch first: writing it sets the per-interface ones.
        moved = sorted(diff["switches"].items(), key=lambda item: ("/conf/" in item[0], "/conf/all/" not in item[0], item[0]))
        for name, (old, _new) in moved:
            if old is not None:
                log(f"putting back net/{name} = {old}")
                (paths.proc_net / name).write_text(old + "\n", encoding="ascii")
        if moved:  # writing one switch can move another, so every one that was read is put back where it differs
            for name, value in read_rules(paths)["switches"].items():
                if before["switches"].get(name, value) != value:
                    (paths.proc_net / name).write_text(before["switches"][name] + "\n", encoding="ascii")
        left = judge_rules(before, read_rules(paths), config["vnet"])
    except Exception as error:  # the files are back; what follows here must be heard of, and must not end the run
        log(f"THE HOST'S RULES COULD NOT BE COMPARED after the restore: {type(error).__name__}: {error}")
        return False
    report(paths, left)
    if not differs(left):
        log("the host's rules and forwarding switches are as they were before the apply")
        return True
    for line in describe(left):
        log(f"STILL DIFFERENT from before the apply, and left for a person: {line}")
    return False


def healthy(paths, config, interfaces_sha256=None, limit=no_limit):
    argv = [config["health"], "health", "--once"]
    if interfaces_sha256:
        argv += ["--interfaces-sha256", interfaces_sha256]
    return call(argv, timeout=limit(HEALTH_S)) == 0


def staged_exists(paths):
    return paths.staged.exists() or paths.staged.is_symlink()


def sdn_matches_good(paths):
    """True when the live SDN interfaces file is exactly the last-known-good one (or absent, as it was)."""
    if not (paths.good / "sdn.state").is_file():
        return False
    state = (paths.good / "sdn.state").read_text(encoding="utf-8").strip()
    if state == "absent":
        return not paths.sdn.exists()
    return state == "present" and paths.sdn.is_file() and digest(paths.sdn) == digest(paths.good / "sdn")


def matches_good(paths):
    """True when the two live files are exactly the last-known-good."""
    if not (paths.good / "interfaces").is_file():
        return False
    return digest(paths.main) == digest(paths.good / "interfaces") and sdn_matches_good(paths)


def live(paths):
    """What the two files are now."""
    return digest(paths.sdn), digest(paths.main)


def on_disk(*written):
    for path in written:
        handle = os.open(path, os.O_RDONLY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)


def take_back_old(paths):
    """A `save_good` that a power loss ended between its two renames left no last-known-good, and the one from before beside its
    place. That one goes back. The live files are the new ones then, and `watch` judges them once more. Only for a caller that
    holds the lock alone: a `status` may run between the two renames of a watch."""
    old = paths.state / "last-known-good.old"
    if old.is_dir() and not paths.good.exists():
        os.replace(old, paths.good)
        on_disk(paths.state)
        log("a run ended while it replaced the last-known-good; the one from before is back")


def save_good(paths, judged):
    """Replace the last-known-good with the live files. Built beside it and renamed, so it is never half. Between the two renames
    there is none: `take_back_old` is for a run that ends there. False, and nothing is replaced, when they are not the files that
    were judged any more; `judged` is live() from before the reading."""
    if not paths.main.is_file():
        raise Unusable(f"{paths.main} is missing or is not a regular file")
    paths.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    fresh, old = paths.state / "last-known-good.new", paths.state / "last-known-good.old"
    for leftover in (fresh, old):
        shutil.rmtree(leftover, ignore_errors=True)
    fresh.mkdir(mode=0o700)
    try:
        shutil.copy2(paths.main, fresh / "interfaces")
        if paths.sdn.is_file():
            shutil.copy2(paths.sdn, fresh / "sdn")
    except FileNotFoundError:
        return False
    if (digest(fresh / "sdn"), digest(fresh / "interfaces")) != judged:
        return False
    (fresh / "sdn.state").write_text("present\n" if (fresh / "sdn").is_file() else "absent\n", encoding="utf-8")
    (fresh / "saved-at").write_text(now_text() + "\n", encoding="utf-8")
    # A file that was only written and renamed can be there and be empty after a power loss, and a restore would use it.
    on_disk(*fresh.iterdir(), fresh)
    if paths.good.exists():
        os.replace(paths.good, old)
    os.replace(fresh, paths.good)
    on_disk(paths.state)
    shutil.rmtree(old, ignore_errors=True)
    log(f"last-known-good saved: interfaces {judged[1]}, sdn {judged[0] or 'absent'}")
    left_out = make_up_copies(paths)
    if left_out:
        log(left_out)   # no reason to undo a healthy apply. `status` asks again, and says so
    return True


def operators_timer(paths):
    """systemctl's own exit status: 0 the timer is armed, 3 it is not, 4 there is none. Anything else is no answer."""
    return call([tool(paths, "/usr/bin/systemctl"), "is-active", "--quiet", DEADMAN_TIMER])


def stale_copies(paths):
    """Which of the copies that the dead-man script restores are not the last-known-good: [(its file, the copy)]."""
    return [(source, name) for source, name in (("interfaces", "interfaces.saved"), ("sdn", "sdn.saved"), ("sdn.state", "sdn.state"))
            if digest(paths.good / source) != digest(paths.deadman_state / name)]


def hand_over(paths):
    """The last-known-good as the copies that the dead-man script restores. Only what differs is written: they are made when
    the last-known-good is saved, or by the next `status`, so that a restore needs no room on the disk."""
    target = paths.deadman_state
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    for source, name in stale_copies(paths):
        if not (paths.good / source).is_file():
            (target / name).unlink(missing_ok=True)
            continue
        scratch = target / f".{name}.{os.getpid()}"   # two `status` runs may be here at once
        try:
            shutil.copy2(paths.good / source, scratch)
            os.replace(scratch, target / name)
        finally:
            scratch.unlink(missing_ok=True)   # half a copy on a full disk


def make_up_copies(paths):
    """Hand the last-known-good over where the copies are not it yet, but never while an operator's timer is armed, or while
    systemd does not say that none is: that one restores what it was armed with. Why they are missing, or None."""
    try:
        if not stale_copies(paths):
            return None
        asked = operators_timer(paths)
        if asked in (3, 4):
            hand_over(paths)
        elif asked != 0:
            return "the dead-man script's copies are not current, and systemd does not say whether an operator's timer needs them"
    except OSError as error:
        return f"the dead-man script's copies cannot be written, and a restore needs them: {error}"
    return None


def mark(path, text):
    """A time for the record. Best effort: it is written in the middle of a restore."""
    try:
        path.write_text(text + "\n", encoding="utf-8")
    except OSError as error:
        log(f"{path} could not be written: {error}")


def restore(paths, config):
    """Hand the last-known-good to the dead-man script and run its `fire`. The exit status of `fire`, or None when an
    operator's own timer is armed and will do it."""
    if operators_timer(paths) == 0:   # with no answer from systemd it goes on: nobody else brings this host back
        log("an operator's dead-man timer is armed on this host; leaving the restore to it")
        return None
    target = paths.deadman_state
    hand_over(paths)
    (target / "fired").unlink(missing_ok=True)
    mark(target / "armed-at", f"{now_text()} by {PROGRAM}")
    env = dict(os.environ)
    if paths.test:
        env["RELAY_AGENT_SDN_DEADMAN_TEST_ROOT"] = str(paths.root)
    mark(paths.unfinished, now_text())
    code = call([tool(paths, "/bin/bash"), config["deadman"], "fire"], env=env, timeout=FIRE_S)
    if code == 0:
        paths.unfinished.unlink(missing_ok=True)
    mark(paths.state / "fired", now_text())
    log(f"RESTORED the last-known-good; the dead-man script's fire exited {code}")
    return code


class Edge(http.client.HTTPSConnection):
    """Dials the edge's address and asks for a name, with that name's certificate verified."""

    def __init__(self, address, port, name):
        super().__init__(name, port, timeout=5, context=ssl.create_default_context())
        self.address = address

    def connect(self):
        plain = socket.create_connection((self.address, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(plain, server_hostname=self.host)
        except BaseException:
            plain.close()
            raise


def edge_status(edge, name):
    connection = Edge(edge["address"], edge["port"], name)
    try:
        connection.request("GET", "/", headers={"User-Agent": PROGRAM, "Host": name})
        return connection.getresponse().status
    finally:
        connection.close()


def edge_reasons(edge):
    """Why an agent VM of this host would not get what the edge's agent tier gives, and nothing more."""
    reasons = []
    for name, refused in ((edge["served"], False), (edge["refused"], True)):
        try:
            status = edge_status(edge, name)
        except (OSError, http.client.HTTPException) as error:
            reasons.append(f"the edge could not be asked for {name}: {type(error).__name__}")
            continue
        if refused and status != 403:
            reasons.append(f"the edge answers {status} for {name} and not 403: this host is not in its agent tier, and an "
                           "agent VM would be served what the LAN is")
        if not refused and status in (403, 404, 421):
            reasons.append(f"the edge refuses {name} with {status}: this host's address is not admitted as an agent's")
    return reasons


def reasons_not_ready(paths, config, lock_free=True):
    reasons = []
    if not Path(config["deadman"]).is_file():
        reasons.append(f"{config['deadman']} is not installed")
    if not lock_free:
        reasons.append("a watch is running")
    if staged_exists(paths):
        reasons.append(f"{paths.staged} exists: an SDN apply's reload would activate it")
    if not (paths.good / "interfaces").is_file():
        reasons.append("no last-known-good copy yet")
    elif not matches_good(paths):
        reasons.append("the live interfaces files differ from the last-known-good")
    if call([tool(paths, "/usr/bin/systemctl"), "is-active", "--quiet", PATH_UNIT]) != 0:
        reasons.append(f"{PATH_UNIT} is not active")
    if not healthy(paths, config):
        reasons.append("the host's health check is red")
    if lock_free and not staged_exists(paths) and matches_good(paths):
        left_out = make_up_copies(paths)
        if left_out:
            reasons.append(left_out)
    try:
        left = open_change(paths)
        if left:
            reasons += [f"an undone SDN apply left a difference: {line}" for line in describe(left)[:20]]
        elif lock_free and not staged_exists(paths) and matches_good(paths):
            keep_rules(paths)
    except (Unreadable, OSError) as error:
        reasons.append(f"the host's rules cannot be read, so an apply could not be judged: {error}")
    if not paths.rules.is_file():
        reasons.append("no reading of the host's rules yet")
    if config["require_outer_table"] and call(
            [tool(paths, "/usr/sbin/nft"), "list", "table", *OUTER_TABLE], timeout=30, quiet=True) != 0:
        reasons.append(f"the outer filter table {' '.join(OUTER_TABLE)} is not loaded and this host's VNet is "
                       "marked apply")
    if config["edge"]:
        reasons += edge_reasons(config["edge"])
    return reasons


def write_metric(paths, ready):
    """Best effort, because a restore must not end here. A metric that cannot be written is taken away: the old one may say
    that the host is ready, and a host that does not report is not ready for the one who announces a plan."""
    if not paths.textfile_dir.is_dir():
        return
    exported = paths.textfile_dir / "relay_agent_sdn_guard.prom"
    try:
        export(paths, ready, exported)
    except OSError as error:
        log(f"the metric cannot be written, so there is none: {error}")
        try:
            exported.unlink(missing_ok=True)
        except OSError as worse:
            log(f"and the old one is still there: {worse}")


def export(paths, ready, exported):
    def stamp(path):
        return int(path.stat().st_mtime) if path.is_file() else 0

    try:
        changed = len(describe(load_json(paths.rules_changed) or {"rules": [], "switches": {}}))
    except (Unreadable, KeyError, TypeError, ValueError):
        changed = 1
    lines = [
        "# HELP relay_agent_sdn_guard_ready 1 when this host would undo an SDN apply that cuts it off.",
        "# TYPE relay_agent_sdn_guard_ready gauge",
        f"relay_agent_sdn_guard_ready {int(ready)}",
        "# HELP relay_agent_sdn_guard_last_good_timestamp_seconds When the last-known-good copy was saved.",
        "# TYPE relay_agent_sdn_guard_last_good_timestamp_seconds gauge",
        f"relay_agent_sdn_guard_last_good_timestamp_seconds {stamp(paths.good / 'saved-at')}",
        "# HELP relay_agent_sdn_guard_last_restore_timestamp_seconds When the guard last restored the files (0 never).",
        "# TYPE relay_agent_sdn_guard_last_restore_timestamp_seconds gauge",
        f"relay_agent_sdn_guard_last_restore_timestamp_seconds {stamp(paths.state / 'fired')}",
        "# HELP relay_agent_sdn_guard_rules_changed Rules and switches an undone SDN apply left different (0 none).",
        "# TYPE relay_agent_sdn_guard_rules_changed gauge",
        f"relay_agent_sdn_guard_rules_changed {changed}",
    ]
    scratch = paths.textfile_dir / ".relay_agent_sdn_guard.prom.tmp"
    scratch.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(scratch, 0o644)
    os.replace(scratch, exported)


class Lock:
    """One guard action at a time. `watch` waits for the lock, so a change is never missed because a `status`
    was reading; `snapshot` and `status` do not wait, and `held` is False when a watch runs."""

    def __init__(self, paths, command):
        import fcntl

        paths.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.handle = open(paths.state / "lock", "a", encoding="utf-8")
        mode = {"watch": fcntl.LOCK_EX, "snapshot": fcntl.LOCK_EX | fcntl.LOCK_NB,
                "status": fcntl.LOCK_SH | fcntl.LOCK_NB}[command]
        try:
            fcntl.flock(self.handle, mode)
            self.held = True
        except OSError:
            self.held = False

    def close(self):
        self.handle.close()


def cmd_snapshot(paths, config, lock):
    if not lock.held:
        log("a watch is running; no snapshot")
        return NOT_READY
    take_back_old(paths)
    if staged_exists(paths):
        log(f"{paths.staged} exists; the last-known-good is not replaced while a change is staged")
        return NOT_READY
    if matches_good(paths):
        left_out = make_up_copies(paths)
        if open_change(paths):
            log("an undone SDN apply left a difference; the reading of the rules is not replaced (see `status`)")
            return NOT_READY
        keep_rules(paths)
        log(left_out or "the last-known-good is current")
        return NOT_READY if left_out else 0
    if (paths.good / "interfaces").is_file():
        # The files changed and no watch judged them (the path unit was not active). Not adopted blindly.
        log("the live files differ from the last-known-good; `watch` decides, not `snapshot`")
        return NOT_READY
    judged = live(paths)
    if not healthy(paths, config):
        log("the host's health check is red; no snapshot")
        return NOT_READY
    if not save_good(paths, judged):
        log("the interfaces files changed during the health check; no snapshot")
        return NOT_READY
    keep_rules(paths)
    return 0


class Change:
    """What a watch judges. An SDN apply never changes /etc/network/interfaces itself, except by activating a staged
    interfaces.new: with the SDN file changed, a changed main file is red. A change to the main file ALONE is somebody's own
    network edit: it is judged by health, adopted when green, and never undone here.

    Which of the two it is, is asked before every reading, and again before files are kept or left alone. Proxmox's reload
    renames interfaces.new over the main file FIRST and writes the SDN file after it, so a watch may start between the two.
    Once an SDN change, always one.

    Every apply is seen on every host, one that gets nothing of it too: the first line of the SDN file is `#version:<n>`, and
    each apply raises the number and writes the file everywhere (pve-network 1.6.5, PVE/Network/SDN.pm)."""

    def __init__(self, paths):
        self.paths, self.sdn, self.reference = paths, False, None
        self.look()

    def look(self):
        """True when the SDN file is found changed for the first time."""
        if self.sdn or sdn_matches_good(self.paths):
            return False
        log("the SDN interfaces file changed: this is judged as an SDN apply")
        self.sdn, self.reference = True, digest(self.paths.good / "interfaces")
        return True


def cmd_watch(paths, config, lock, sleep=time.sleep):
    if not lock.held:
        log("a watch is already running")
        return 0
    take_back_old(paths)
    if not (paths.good / "interfaces").is_file():
        log("there is NO last-known-good to go back to, so a change of the interfaces files cannot be judged")
        write_metric(paths, False)
        return 1
    if matches_good(paths):
        # The files are back since the last restore began. The network is, when its reload ended well or the host is healthy.
        if paths.unfinished.exists() and not healthy(paths, config):
            log("the last restore did not end well and the host's health check is red: once more")
            return put_back(paths, config)
        paths.unfinished.unlink(missing_ok=True)
        log("the interfaces files are the last-known-good; nothing to watch")
        return 0
    for _ in range(JUDGEMENTS):
        write_metric(paths, False)
        change = None
        try:
            change = Change(paths)
            kept = judge(paths, config, change, sleep)
        except Exception as error:  # whatever it is: nobody else brings a host back that this apply cut off
            log(f"THE WATCH FAILED: {type(error).__name__}: {error}")
            kept = False
        if not kept:
            return undo(paths, config, change)
        say_ready(paths, config)
        if matches_good(paths):
            return 0
        log("the interfaces files changed again, after the ones that were judged were kept")
    return 1


def judge(paths, config, change, sleep):
    """Reads until the new files can stay, or not. True: they are the last-known-good now. False: the window is over, or the
    rules are different on enough readings."""
    # Seconds on a clock that nobody sets, and not a number of readings: a host with a dead mount answers each one slowly.
    deadline = time.monotonic() + config["settle_s"] + config["window_s"]

    def limit(most):
        return min(most, max(1.0, deadline - time.monotonic()))

    log(f"the interfaces files changed; watching the host's health for up to {config['window_s']} s")
    sleep(config["settle_s"])
    streak, seen, different = 0, None, 0
    while True:
        if seen is not None:
            sleep(min(config["interval_s"], max(0.0, deadline - time.monotonic())))
        if time.monotonic() >= deadline:
            log("THE APPLY CHANGED WHAT IT MAY NOT on this host" if different else "HEALTH STAYED RED for the whole window")
            return False
        if change.look():
            streak = 0
        current = live(paths)
        good = not staged_exists(paths) and healthy(paths, config, change.reference, limit)
        if change.sdn:
            try:
                diff = compare_rules(paths, config, limit)
                found = describe(diff)
                report(paths, diff)  # stays when the restore is cut short, or cannot read them
            except Unreadable as error:
                found = [f"the rules cannot be compared: {error}"]
            different = different + 1 if found else 0
            good = good and not found
            if different == 1:
                for line in found[:40]:
                    log(f"beyond what the apply may change: {line}")
            if different >= config["green_rounds"]:
                log("THE APPLY CHANGED WHAT IT MAY NOT on this host")
                return False  # health can recover by itself; a rule for every guest of the host does not
        if not good:
            streak = 0
        elif streak == 0 or current == seen:
            streak += 1
        else:
            streak = 1  # the files changed again between two readings: count from here
        seen = current
        if streak >= config["green_rounds"]:
            if not change.look() and save_good(paths, current):
                log(f"health stayed green for {streak} readings; the new files are the last-known-good")
                try:
                    keep_rules(paths)
                except (Unreadable, OSError) as error:
                    log(f"there is no new reading of the host's rules: {error}")  # `status` takes it, or says why not
                return True
            streak = 0  # they changed during the last reading


def undo(paths, config, change):
    """After a red window, or a watch that failed: put the last-known-good back, if an SDN apply is what changed the files, or
    if that cannot be said."""
    try:
        only_main = change is not None and not change.sdn and not change.look()
    except Exception as error:
        log(f"the SDN interfaces file cannot be compared: {type(error).__name__}: {error}")
        only_main = False
    if only_main:
        log("only /etc/network/interfaces changed: not an SDN apply, nothing restored")
        return 1
    return put_back(paths, config)


def put_back(paths, config):
    log("restoring the last-known-good")
    try:
        code = restore(paths, config)
    except Exception as error:
        log(f"THE RESTORE FAILED: {type(error).__name__}: {error}")
        return 1
    as_before = code is not None and undo_rules(paths, config)
    if code == 0 and as_before:
        say_ready(paths, config)
    else:
        write_metric(paths, False)  # with the time of the restore, and how much is still different
    return 1


def say_ready(paths, config):
    """The metric after a watch: every condition is asked for, as `status` does. The lock is this watch's own."""
    try:
        cmd_status(paths, config, None, True)
    except Exception as error:
        log(f"NOT READY: it could not be asked: {type(error).__name__}: {error}")
        write_metric(paths, False)


def cmd_status(paths, config, lock, metric):
    reasons = reasons_not_ready(paths, config, lock_free=lock is None or lock.held)
    for reason in reasons:
        log(f"NOT READY: {reason}")
    if not reasons:
        log("ready")
    if metric:
        write_metric(paths, not reasons)
    return NOT_READY if reasons else 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog=PROGRAM, description="The local guard of an SDN apply.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("snapshot")
    sub.add_parser("watch")
    status = sub.add_parser("status")
    status.add_argument("--write-metric", action="store_true")
    args = parser.parse_args(argv)
    root = os.environ.get(TEST_ROOT_ENV, "")
    paths = Paths(Path(root), True) if root else Paths()
    if not paths.test and os.geteuid() != 0:
        log("run as root on the Proxmox host")
        return 2
    try:
        config = load_config(paths)
    except Unusable as error:
        log(f"UNUSABLE: {error}")
        if getattr(args, "write_metric", False):
            write_metric(paths, False)
        return 2
    lock = Lock(paths, args.command)
    try:
        if args.command == "snapshot":
            return cmd_snapshot(paths, config, lock)
        if args.command == "watch":
            return cmd_watch(paths, config, lock)
        return cmd_status(paths, config, lock, args.write_metric)
    except Unusable as error:
        log(f"UNUSABLE: {error}")
        return 2
    except Unreadable as error:
        # `status` says so itself, as a reason. Here a snapshot or an adopted change has no reading beside it.
        log(f"NOT READY: the host's rules cannot be read: {error}")
        write_metric(paths, False)
        return NOT_READY if args.command == "snapshot" else 1
    finally:
        lock.close()


if __name__ == "__main__":
    sys.exit(main())
