#!/usr/bin/python3
"""Independent deadline stop for Relay agent VMs, on the Proxmox host.

Stage S35 of the VM-per-agent provider plan (relay repository,
docs/plans/2026-12-25-vm-provider/plan.md, A3 "Lifetime, three layers"). This is layer 3: it stops
an agent VM that is past the deadline in its marker when the Relay VM agent could not, for example
with the Kubernetes cluster down or the provider token revoked.

What it does, once per run (relay-agent-vm-deadline-stop.timer):

  1. lists the members of the configured Proxmox pools (`pvesh`), keeps the QEMU VMs on this node;
  2. reads each VM's configuration and parses the marker, the first line of its `description`
     (relay repository, packages/vm-provider/marker.ts `encodeMarkerDescription`; the Proxmox
     backend adds a second line, its journal, which this script never reads);
  3. for a VM whose deadline plus the grace has passed, reads its status and, unless it is
     `stopped`, runs `qm stop`, then reads the status back.

What it never does: start, create, delete or reconfigure a VM; touch a VM outside the configured
pools or on another node; act on a VM that has no valid marker (it reports it); open a network
connection; read a credential. It runs as root on the host and uses `pvesh` and `qm` only.

Configured by environment only (the unit sets it; docs/runbooks/relay-agent-vm-deadline-stop.md).
Exit status: 0 when every read and every stop worked, 1 otherwise, 2 for a bad setting.
Standard library only.
"""
import calendar
import json
import os
import re
import socket
import subprocess
import sys
import time
from typing import Callable, NamedTuple, Optional

MARKER_VERSION = 1
# The Proxmox description limit, and the backend's own bound for the two lines together.
DESCRIPTION_MAX_CHARS = 8193
# `IsoTime` in marker.ts: zod's ISO datetime, UTC only, seconds required, at most 40 characters.
ISO_TIME_MAX_CHARS = 40
ISO_TIME = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?Z", re.ASCII
)
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
SLOT = re.compile(r"[a-z0-9-]{1,63}")
POOL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
NODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}")
# Every pattern here is used with fullmatch: `$` would also accept a trailing line feed.

ENV_PREFIX = "RELAY_VM_DEADLINE_STOP_"
METRIC_PREFIX = "relay_agent_vm_deadline_stop_"
TEXTFILE_NAME = "relay_agent_vm_deadline_stop.prom"
READ_TIMEOUT_S = 30
# What `qm stop` gets on top of its own --timeout before this script gives up on it.
STOP_MARGIN_S = 30


class Marker(NamedTuple):
    """The part of the marker this script uses. `label` is for the journal only."""

    deadline: str
    deadline_epoch: float
    label: str


class Config(NamedTuple):
    pools: tuple
    node: str
    grace_s: int
    stop_timeout_s: int
    overrule_shutdown: bool
    dry_run: bool
    textfile_dir: Optional[str]
    pvesh: str
    qm: str


class ConfigError(ValueError):
    pass


# (returncode, stdout, stderr). A command that could not run or timed out returns a non-zero code.
Runner = Callable[[list, int], tuple]


def parse_instant(text: object) -> Optional[float]:
    """Seconds since the epoch for an `IsoTime`, or None.

    The same set the marker schema accepts: `YYYY-MM-DDTHH:MM:SS[.fraction]Z`, a real calendar
    date, no offset, no leap second, no lowercase. Anything else is not a deadline.
    """
    if not isinstance(text, str) or len(text) > ISO_TIME_MAX_CHARS:
        return None
    match = ISO_TIME.fullmatch(text)
    if match is None:
        return None
    year, month, day, hour, minute, second = (int(part) for part in match.groups()[:6])
    if not (1 <= month <= 12 and hour <= 23 and minute <= 59 and second <= 59):
        return None
    if not 1 <= day <= calendar.monthrange(year, month)[1] or year < 1:
        return None
    fraction = float("0." + match.group(7)) if match.group(7) else 0.0
    return calendar.timegm((year, month, day, hour, minute, second)) + fraction


def _label(value: dict) -> str:
    """uid, environment and generation for the journal, each only if well formed."""
    parts = []
    uid = value.get("uid")
    if isinstance(uid, str) and UUID.fullmatch(uid):
        parts.append("uid=" + uid)
    owner = value.get("owner")
    if isinstance(owner, dict):
        environment = owner.get("environmentId")
        if isinstance(environment, str) and UUID.fullmatch(environment):
            parts.append("environment=" + environment)
        generation = owner.get("generation")
        if isinstance(generation, int) and not isinstance(generation, bool) and generation > 0:
            parts.append("generation=%d" % generation)
        slot = owner.get("slot")
        if isinstance(slot, str) and SLOT.fullmatch(slot):
            parts.append("slot=" + slot)
    return " ".join(parts)


def parse_marker(description: object) -> Optional[Marker]:
    """The marker in a VM description, or None when there is none.

    Reads the first line only. Needs a JSON object with `v` equal to 1 and a valid `deadline`.
    It is deliberately looser than the agent's decoder about the other fields: the agent treats a
    damaged marker as "not ours" and never stops that VM, and this script is the backstop for the
    cases the agent misses, so a readable deadline is enough to act on. A description with no
    readable deadline is never acted on.
    """
    if not isinstance(description, str) or len(description) > DESCRIPTION_MAX_CHARS:
        return None
    first = description.split("\n", 1)[0].rstrip("\r")
    try:
        value = json.loads(first)
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    version = value.get("v")
    if isinstance(version, bool) or version != MARKER_VERSION:
        return None
    deadline = value.get("deadline")
    epoch = parse_instant(deadline)
    if epoch is None:
        return None
    return Marker(deadline=deadline, deadline_epoch=epoch, label=_label(value))


def is_expired(marker: Marker, now: float, grace_s: int) -> bool:
    """Past the deadline plus the grace. The agent's own stop fires at the deadline."""
    return now >= marker.deadline_epoch + grace_s


def pool_members(value: object) -> Optional[list]:
    """The member list of one pool from either answer form, or None if the answer has none.

    `pvesh get /pools --poolid X` answers a list with one pool object; the older
    `pvesh get /pools/X` answers the pool object itself.
    """
    if isinstance(value, list):
        if len(value) != 1:
            return None
        value = value[0]
    if not isinstance(value, dict):
        return None
    members = value.get("members")
    if not isinstance(members, list):
        return None
    return members


def local_vmids(members: list, node: str) -> list:
    """VMIDs of the QEMU members on this node, in order, without repeats."""
    vmids = []
    for member in members:
        if not isinstance(member, dict):
            continue
        if member.get("type") != "qemu" or member.get("node") != node:
            continue
        vmid = member.get("vmid")
        if isinstance(vmid, str) and re.fullmatch(r"[1-9][0-9]{2,8}", vmid):
            vmid = int(vmid)
        if isinstance(vmid, bool) or not isinstance(vmid, int):
            continue
        if 100 <= vmid <= 999999999 and vmid not in vmids:
            vmids.append(vmid)
    return vmids


def _flag(env: dict, name: str, default: bool) -> bool:
    raw = env.get(ENV_PREFIX + name, "")
    if raw == "":
        return default
    if raw in ("0", "1"):
        return raw == "1"
    raise ConfigError("%s%s must be 0 or 1" % (ENV_PREFIX, name))


def _seconds(env: dict, name: str, default: int, low: int, high: int) -> int:
    raw = env.get(ENV_PREFIX + name, "")
    if raw == "":
        return default
    if not re.fullmatch(r"0|[1-9][0-9]{0,8}", raw) or not low <= int(raw) <= high:
        raise ConfigError("%s%s must be a whole number from %d to %d" % (ENV_PREFIX, name, low, high))
    return int(raw)


def load_config(env: dict, hostname: str) -> Config:
    pools = tuple(part for part in env.get(ENV_PREFIX + "POOLS", "").split(",") if part)
    if not pools:
        raise ConfigError(ENV_PREFIX + "POOLS names no pool")
    for pool in pools:
        if not POOL_ID.fullmatch(pool):
            raise ConfigError("pool id %r is not a plain Proxmox pool id" % pool)
    if len(set(pools)) != len(pools):
        raise ConfigError(ENV_PREFIX + "POOLS names a pool twice")
    node = env.get(ENV_PREFIX + "NODE", "") or hostname.split(".", 1)[0]
    if not NODE.fullmatch(node):
        raise ConfigError("node name %r is not a host name" % node)
    textfile_dir = env.get(ENV_PREFIX + "TEXTFILE_DIR", "") or None
    if textfile_dir is not None and not textfile_dir.startswith("/"):
        raise ConfigError(ENV_PREFIX + "TEXTFILE_DIR must be an absolute path")
    return Config(
        pools=pools,
        node=node,
        grace_s=_seconds(env, "GRACE_S", 300, 0, 86400),
        stop_timeout_s=_seconds(env, "STOP_TIMEOUT_S", 60, 1, 600),
        overrule_shutdown=_flag(env, "OVERRULE_SHUTDOWN", True),
        dry_run=_flag(env, "DRY_RUN", False),
        textfile_dir=textfile_dir,
        pvesh=env.get(ENV_PREFIX + "PVESH", "") or "/usr/bin/pvesh",
        qm=env.get(ENV_PREFIX + "QM", "") or "/usr/sbin/qm",
    )


def run_command(argv: list, timeout_s: int) -> tuple:
    """No shell, no stdin, a bounded wait. A command that cannot run is a failure, not a crash."""
    try:
        done = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return 124, "", "timed out after %d s" % timeout_s
    except OSError as error:
        return 127, "", str(error)
    return done.returncode, done.stdout, done.stderr


class Sweep:
    """One run. The counters are what the textfile and the last journal line report."""

    def __init__(self, config: Config, runner: Runner, now: float, log: Callable[[str, str], None]):
        self.config = config
        self.runner = runner
        self.now = now
        self.log = log
        self.vms = 0
        self.within = 0
        self.expired = 0
        self.stopped = 0
        self.would_stop = 0
        self.stop_failures = 0
        self.unmarked = 0
        self.unmarked_running = 0
        self.errors = 0

    def _error(self, text: str) -> None:
        self.errors += 1
        self.log("err", text)

    def _get(self, path: str, *options: str) -> object:
        """One read through pvesh. None when it failed or did not answer JSON."""
        argv = [self.config.pvesh, "get", path, *options, "--output-format", "json"]
        code, out, _err = self.runner(argv, READ_TIMEOUT_S)
        if code != 0:
            return None
        try:
            return json.loads(out)
        except ValueError:
            return None

    def _members(self, pool: str) -> Optional[list]:
        members = pool_members(self._get("/pools", "--poolid", pool))
        if members is None:
            members = pool_members(self._get("/pools/" + pool))
        return members

    def _status(self, vmid: int) -> Optional[str]:
        value = self._get("/nodes/%s/qemu/%d/status/current" % (self.config.node, vmid))
        if not isinstance(value, dict) or not isinstance(value.get("status"), str):
            return None
        return value["status"]

    def _stop(self, vmid: int) -> bool:
        base = [self.config.qm, "stop", str(vmid), "--timeout", str(self.config.stop_timeout_s)]
        wait = self.config.stop_timeout_s + STOP_MARGIN_S
        attempts = [base]
        if self.config.overrule_shutdown:
            # Ends a `qm shutdown` that still holds the VM, instead of queueing behind it. If this
            # qm does not know the option the plain form is tried once.
            attempts.insert(0, base + ["--overrule-shutdown", "1"])
        for argv in attempts:
            code, _out, err = self.runner(argv, wait)
            if code == 0:
                return True
            self.log("warning", "vmid %d: `%s` failed (%d): %s" % (
                vmid, " ".join(argv[1:]), code, " ".join(err.split())[:300]))
        return False

    def _vm(self, pool: str, vmid: int) -> None:
        self.vms += 1
        where = "vmid %d (pool %s)" % (vmid, pool)
        config = self._get("/nodes/%s/qemu/%d/config" % (self.config.node, vmid))
        if not isinstance(config, dict):
            self._error("%s: the configuration could not be read; nothing decided" % where)
            return
        if config.get("template") in (1, "1", True):
            return
        marker = parse_marker(config.get("description"))
        if marker is None:
            self.unmarked += 1
            status = self._status(vmid)
            if status != "stopped":
                self.unmarked_running += 1
                self.log("warning", "%s: no valid marker and status %s; NOT stopped, an operator "
                         "must look at it" % (where, status or "unreadable"))
            return
        if not is_expired(marker, self.now, self.config.grace_s):
            self.within += 1
            return
        self.expired += 1
        status = self._status(vmid)
        if status == "stopped":
            return
        late = int(self.now - marker.deadline_epoch)
        what = "%s: deadline %s passed %d s ago (grace %d s), status %s; %s" % (
            where, marker.deadline, late, self.config.grace_s, status or "unreadable", marker.label)
        if self.config.dry_run:
            self.would_stop += 1
            self.log("warning", "DRY RUN, not stopping. " + what)
            return
        self.log("warning", "stopping. " + what)
        if not self._stop(vmid):
            self.stop_failures += 1
            self._error("%s: the stop failed; the next run tries again" % where)
            return
        after = self._status(vmid)
        if after != "stopped":
            self.stop_failures += 1
            self._error("%s: `qm stop` returned 0 but the status is %s" % (where, after or "unreadable"))
            return
        self.stopped += 1
        self.log("warning", "%s: stopped at the deadline by the host" % where)

    def run(self) -> int:
        seen = set()
        for pool in self.config.pools:
            members = self._members(pool)
            if members is None:
                self._error("pool %s: the member list could not be read; none of its VMs was "
                            "checked" % pool)
                continue
            for vmid in local_vmids(members, self.config.node):
                if vmid in seen:
                    continue
                seen.add(vmid)
                self._vm(pool, vmid)
        self.log("info", "checked %d VM(s) on %s: %d within deadline, %d expired, %d stopped now, "
                 "%d would stop (dry run), %d stop failure(s), %d without a marker (%d not stopped), "
                 "%d error(s)" % (self.vms, self.config.node, self.within, self.expired, self.stopped,
                                  self.would_stop, self.stop_failures, self.unmarked,
                                  self.unmarked_running, self.errors))
        return 1 if self.errors else 0

    def metrics(self) -> str:
        rows = [
            ("last_run_timestamp_seconds", "When the last run ended its checks.", int(self.now)),
            ("run_ok", "1 when every read and every stop of the last run worked.",
             0 if self.errors else 1),
            ("dry_run", "1 while the timer only reports.", 1 if self.config.dry_run else 0),
            ("grace_seconds", "Seconds after the deadline before the host stops a VM.",
             self.config.grace_s),
            ("vms", "QEMU VMs of the agent pools on this node.", self.vms),
            ("expired_vms", "VMs past their deadline plus the grace, stopped or not.", self.expired),
            ("stopped_vms", "VMs the last run stopped.", self.stopped),
            ("would_stop_vms", "VMs the last run would have stopped (dry run).", self.would_stop),
            ("stop_failures", "Stops of the last run that failed.", self.stop_failures),
            ("unmarked_vms", "Pool VMs with no valid marker.", self.unmarked),
            ("unmarked_running_vms", "Pool VMs with no valid marker that are not stopped.",
             self.unmarked_running),
            ("errors", "Failed reads and failed stops of the last run.", self.errors),
        ]
        lines = []
        for name, text, value in rows:
            lines.append("# HELP %s%s %s" % (METRIC_PREFIX, name, text))
            lines.append("# TYPE %s%s gauge" % (METRIC_PREFIX, name))
            lines.append("%s%s %d" % (METRIC_PREFIX, name, value))
        return "\n".join(lines) + "\n"


def write_textfile(directory: str, text: str) -> None:
    """One rename, so node_exporter never reads half a file."""
    path = os.path.join(directory, TEXTFILE_NAME)
    temporary = "%s.%d.tmp" % (path, os.getpid())
    with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    os.chmod(temporary, 0o644)
    os.replace(temporary, path)


def journal_log(level: str, text: str) -> None:
    """Plain lines; under systemd the `<n>` prefix sets the journal priority."""
    prefix = {"err": "<3>", "warning": "<4>", "info": "<6>"}[level] if os.environ.get(
        "JOURNAL_STREAM") else ""
    stream = sys.stderr if level == "err" else sys.stdout
    print("%srelay-agent-vm-deadline-stop: %s" % (prefix, text), file=stream, flush=True)


def main(env=None, runner: Runner = run_command, now: Optional[float] = None,
         log: Callable[[str, str], None] = journal_log, hostname: Optional[str] = None) -> int:
    env = os.environ if env is None else env
    try:
        config = load_config(env, hostname if hostname is not None else socket.gethostname())
    except ConfigError as error:
        log("err", "bad setting, nothing checked: %s" % error)
        return 2
    sweep = Sweep(config, runner, time.time() if now is None else now, log)
    code = sweep.run()
    if config.textfile_dir is not None:
        try:
            write_textfile(config.textfile_dir, sweep.metrics())
        except OSError as error:
            log("err", "the metrics file could not be written: %s" % error)
            code = 1
    return code


if __name__ == "__main__":
    sys.exit(main())
