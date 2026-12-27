#!/usr/bin/python3
"""Independent deadline stop for Relay agent VMs, on the Proxmox host.

Stage S35 of the VM-per-agent provider plan (relay repository,
docs/plans/2026-12-25-vm-provider/plan.md, A3 "Lifetime, three layers"). This is layer 3: it stops
an agent VM that is past the deadline in its marker when the Relay VM agent could not, for example
with the Kubernetes cluster down or the provider token revoked.

Delta stage D14 adds a second duty, the filter-layer guard (plan A5; RELAY_VM_DEADLINE_STOP_GUARD).
It knows four conditions, each with a switch of its own: off (not read), report or armed. Each run
takes one reading of those that are not off:

  pve_firewall  `pve-firewall status` is not `enabled/running`;
  vm_firewall   a running VM of the guard pools has a NIC without `firewall=1`, or its VM-level
                firewall is not enabled;
  outer_table   `relay-agent-outer-filter check --require-enabled --sha256 <pinned>` does not pass
                (S20e: the table is missing, or differs from the rendered file);
  cluster_fw    the hash of the `relay-agent-egress` group and the `agent-public-v4` set in
                cluster.fw is not the pinned one (S21b; relay_agent_firewall.py computes it).

A condition that cannot be read counts as bad. When the same armed condition is bad in two
consecutive readings, the guard stops every VM of the guard pools on this node that is not known to
be stopped, whatever its deadline, also one whose configuration cannot be read, and goes on doing so
on every run until a reading is good. One bad reading stops nothing, and neither does a condition
that is only reported. A pool whose member list cannot be read is named at critical priority: a VM
whose membership is not known is never stopped.
The last reading is kept in a small state file; it is the only file this script reads.

What it does, once per run (relay-agent-vm-deadline-stop.timer):

  1. lists the members of the configured Proxmox pools (`pvesh`), keeps the QEMU VMs on this node;
  2. reads each VM's configuration, as it is now, and parses the marker, the first line of its
     `description` (relay repository, packages/vm-provider/marker.ts `encodeMarkerDescription`; the
     Proxmox backend adds a second line, its journal, which this script never reads);
  3. for a VM whose deadline plus the grace has passed, reads its status and, unless it is
     `stopped`, reads the marker again, runs `qm stop` if it is still the marker that was judged,
     then reads the status back;
  4. takes the guard's readings. They come last, so no deadline waits for them.

A read that fails and leaves a VM unjudged or the guard without its last reading is logged at
critical priority, and the next run tries again.

What it never does: start, create, delete or reconfigure a VM; touch a VM outside the configured
pools or on another node; act on a VM that has no valid marker for its deadline (it reports it;
the guard needs no marker); open a network connection; read a credential. It runs as root on the
host. Without the guard it uses `pvesh` and `qm` only; the guard adds one read-only command for each
of the conditions pve_firewall, outer_table and cluster_fw that is on.

Configured by environment only (the unit sets it; docs/runbooks/relay-agent-vm-deadline-stop.md).
Exit status: 0 when every read and every stop worked, 1 otherwise, 2 for a bad setting. A bad guard
reading and a trip are not failures of the run: they are in the journal and in the metrics.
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
# relay-agent-outer-filter check runs about a dozen commands, each with a 30 s bound of its own. A check that needs more
# than this in all has not been read, and that is a bad reading.
CHECK_TIMEOUT_S = 300

GUARD_MODES = ("off", "report", "armed")
# The order the journal and the metrics use.
CONDITIONS = ("pve_firewall", "vm_firewall", "outer_table", "cluster_fw")
SHA256 = re.compile(r"[0-9a-f]{64}")
ABSOLUTE_PATH = re.compile(r"/[A-Za-z0-9/._-]+")
# `(pending changes)`: the daemon has not yet applied an edit; it is still enabled and running.
FIREWALL_STATUS = re.compile(r"Status: enabled/running(?: \(pending changes\))?")
NET_KEY = re.compile(r"net(?:[0-9]|[12][0-9]|3[01])")
STATE_NAME = "guard-state.json"
STATE_VERSION = 1
DETAIL_MAX_CHARS = 300
# What `qm stop` gets on top of its own --timeout before this script gives up on it.
STOP_MARGIN_S = 30


# What `qm` says of an option it does not have.
UNKNOWN_OPTION = "Unknown option"


class Marker(NamedTuple):
    """The part of the marker this script uses. `uid` says whether two markers are of one VM and is
    as it was written, checked by nobody; `label` is for the journal only."""

    deadline: str
    deadline_epoch: float
    uid: object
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
    guard: dict = {}   # condition -> report | armed; a condition that is off is not in it
    guard_pools: tuple = ()
    outer_sha256: str = ""
    egress_sha256: str = ""
    guard_min_gap_s: int = 20
    guard_max_gap_s: int = 300
    state_dir: str = "/var/lib/relay-agent-vm-deadline-stop"
    pve_firewall: str = "/usr/sbin/pve-firewall"
    outer_filter: str = "/usr/local/sbin/relay-agent-outer-filter"
    python: str = "/usr/bin/python3"
    egress_hash: str = "/usr/local/lib/relay-agent-vm-deadline-stop/relay_agent_firewall.py"
    cluster_fw: str = "/etc/pve/firewall/cluster.fw"


class Reading(NamedTuple):
    """One guard reading: when it was taken, what was bad (condition -> one line of detail), and when
    the run that took it was last at work. A run that stops VMs is at work for minutes after it."""

    at: float
    bad: dict
    ended: float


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
    except (ValueError, RecursionError):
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
    return Marker(deadline=deadline, deadline_epoch=epoch, uid=value.get("uid"), label=_label(value))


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


def one_line(text: object) -> str:
    """Command output for the journal: one line, printable ASCII, bounded."""
    flat = " ".join(str(text).split())
    return "".join(ch if " " <= ch <= "~" else "?" for ch in flat)[:DETAIL_MAX_CHARS]


def firewall_reading(code: int, out: str) -> Optional[str]:
    """None when `pve-firewall status` says enabled/running, else what it said."""
    if code != 0:
        return "`pve-firewall status` failed (%d)" % code
    text = " ".join(out.split())
    if FIREWALL_STATUS.fullmatch(text):
        return None
    return "`pve-firewall status` reads '%s'" % one_line(text)[:80]


def nic_names(config: dict) -> list:
    return sorted((key for key in config if isinstance(key, str) and NET_KEY.fullmatch(key)),
                  key=lambda key: int(key[3:]))


def nics_without_firewall(config: dict) -> list:
    """The NICs of a VM configuration that do not carry `firewall=1`."""
    lacking = []
    for key in nic_names(config):
        value = config[key]
        options = [part.strip() for part in value.split(",")] if isinstance(value, str) else []
        if "firewall=1" not in options:
            lacking.append(key)
    return lacking


def vm_firewall_enabled(options: object) -> bool:
    """`enable` of /nodes/<node>/qemu/<vmid>/firewall/options. Absent means 0."""
    if not isinstance(options, dict):
        return False
    value = options.get("enable")
    return (isinstance(value, int) and value == 1) or value == "1"


def guard_verdict(previous: Optional[Reading], bad_now: dict, began: float, now: float,
                  min_gap_s: int, max_gap_s: int) -> tuple:
    """(verdict, conditions): what this reading, taken `now` by a run that `began` before it, means
    next to the one before it.

      clean      nothing is bad;
      first      something is bad and there is no earlier reading to set it against (none stored, or
                 the clock went back);
      too_close  the earlier reading is younger than the minimum gap, so the two are one reading
                 (a run started by hand, a timer restarted by a converge, a run that follows at once on
                 one whose deadline stops took long before it read). This one is dropped;
      stale      nobody looked for longer than the maximum gap: from the end of the run before to the
                 beginning of this one. So the two are not consecutive. Not from reading to reading:
                 stops that hang take minutes, and the guard goes on in the run after them;
      single     something is bad, but nothing that was bad in the earlier reading too;
      trip       `conditions` are bad in both: stop the guard pools' VMs.

    Every verdict but `too_close` makes this reading the stored one.
    """
    if not bad_now:
        return "clean", ()
    if previous is None:
        return "first", ()
    age, idle = now - previous.at, began - previous.ended
    if age < 0 or idle < 0:
        return "first", ()
    if age < min_gap_s:
        return "too_close", ()
    if idle > max_gap_s:
        return "stale", ()
    both = tuple(name for name in CONDITIONS if name in bad_now and name in previous.bad)
    return ("trip", both) if both else ("single", ())


def decode_state(text: str) -> tuple:
    """(reading or None, time of the last trip or 0) from the state file's text. Raises ValueError."""
    value = json.loads(text)
    if not isinstance(value, dict) or isinstance(value.get("v"), bool) or value.get("v") != STATE_VERSION:
        raise ValueError("not a version %d state" % STATE_VERSION)
    at, bad, last_trip = value.get("at"), value.get("bad"), value.get("last_trip", 0)
    ended = value.get("ended", at)
    for number in (at, ended, last_trip):
        if isinstance(number, bool) or not isinstance(number, (int, float)) or not 0 <= number < 1e11:
            raise ValueError("a time is not a number")
    if not isinstance(bad, dict):
        raise ValueError("`bad` is not an object")
    kept = {name: one_line(bad[name]) for name in CONDITIONS if name in bad}
    return Reading(at=float(at), bad=kept, ended=float(ended)), float(last_trip)


def encode_state(reading: Reading, last_trip: float) -> str:
    return json.dumps({"v": STATE_VERSION, "at": reading.at, "bad": reading.bad, "ended": reading.ended,
                       "last_trip": last_trip}, sort_keys=True) + "\n"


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


def _path(env: dict, name: str, default: str) -> str:
    raw = env.get(ENV_PREFIX + name, "") or default
    if not ABSOLUTE_PATH.fullmatch(raw) or "/../" in raw + "/":
        raise ConfigError("%s%s must be a plain absolute path" % (ENV_PREFIX, name))
    return raw


def _guard_config(env: dict, pools: tuple) -> dict:
    """The guard's settings: `<condition>=<mode>` for each condition, comma separated. With every
    condition off none of the others is read, and a pin is read only for a condition that is on."""
    switches = dict(part.partition("=")[::2] for part in env.get(ENV_PREFIX + "GUARD", "").split(",") if part)
    if switches and (set(switches) != set(CONDITIONS) or not set(switches.values()) <= set(GUARD_MODES)):
        raise ConfigError("%sGUARD must name each of %s once, with one of %s" % (
            ENV_PREFIX, ", ".join(CONDITIONS), ", ".join(GUARD_MODES)))
    guard = {name: switches[name] for name in CONDITIONS if switches.get(name, "off") != "off"}
    if not guard:
        return {"guard": guard}
    guard_pools = tuple(part for part in env.get(ENV_PREFIX + "GUARD_POOLS", "").split(",") if part)
    if not guard_pools:
        raise ConfigError(ENV_PREFIX + "GUARD_POOLS names no pool")
    if len(set(guard_pools)) != len(guard_pools):
        raise ConfigError(ENV_PREFIX + "GUARD_POOLS names a pool twice")
    for pool in guard_pools:
        if pool not in pools:
            raise ConfigError("guard pool %r is not one of %sPOOLS" % (pool, ENV_PREFIX))
    pins = {}
    for key, name, condition in (("outer_sha256", "GUARD_OUTER_SHA256", "outer_table"),
                                 ("egress_sha256", "GUARD_EGRESS_SHA256", "cluster_fw")):
        pins[key] = env.get(ENV_PREFIX + name, "")
        if condition in guard and not SHA256.fullmatch(pins[key]):
            raise ConfigError("%s%s must be 64 lower-case hex digits" % (ENV_PREFIX, name))
    min_gap = _seconds(env, "GUARD_MIN_GAP_S", 20, 0, 3600)
    max_gap = _seconds(env, "GUARD_MAX_GAP_S", 300, 1, 3600)
    if min_gap >= max_gap:
        raise ConfigError("%sGUARD_MIN_GAP_S must be below %sGUARD_MAX_GAP_S" % (ENV_PREFIX, ENV_PREFIX))
    return dict(
        pins,
        guard=guard,
        guard_pools=guard_pools,
        guard_min_gap_s=min_gap,
        guard_max_gap_s=max_gap,
        state_dir=_path(env, "GUARD_STATE_DIR", Config._field_defaults["state_dir"]),
        pve_firewall=_path(env, "PVE_FIREWALL", Config._field_defaults["pve_firewall"]),
        outer_filter=_path(env, "OUTER_FILTER", Config._field_defaults["outer_filter"]),
        python=_path(env, "PYTHON", Config._field_defaults["python"]),
        egress_hash=_path(env, "EGRESS_HASH", Config._field_defaults["egress_hash"]),
        cluster_fw=_path(env, "CLUSTER_FW", Config._field_defaults["cluster_fw"]),
    )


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
        grace_s=_seconds(env, "GRACE_S", 120, 0, 86400),
        stop_timeout_s=_seconds(env, "STOP_TIMEOUT_S", 60, 1, 600),
        overrule_shutdown=_flag(env, "OVERRULE_SHUTDOWN", True),
        dry_run=_flag(env, "DRY_RUN", False),
        textfile_dir=textfile_dir,
        pvesh=env.get(ENV_PREFIX + "PVESH", "") or "/usr/bin/pvesh",
        qm=env.get(ENV_PREFIX + "QM", "") or "/usr/sbin/qm",
        **_guard_config(env, pools),
    )


def run_command(argv: list, timeout_s: int) -> tuple:
    """No shell, no stdin, a bounded wait. A command that cannot run is a failure, not a crash."""
    try:
        done = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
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

    def __init__(self, config: Config, runner: Runner, clock: Callable[[], float],
                 log: Callable[[str, str], None]):
        self.config = config
        self.runner = runner
        self.clock = clock
        self.log = log
        self.began = clock()
        self.vms = 0
        self.within = 0
        self.expired = 0
        self.stopped = 0
        self.would_stop = 0
        self.stop_failures = 0
        self.unmarked = 0
        self.unmarked_running = 0
        self.errors = 0
        # The guard (D14). `bad` is this run's reading; `guard_running` the VMs a trip stops, and
        # `guard_unread` the guard pools whose members are not known.
        self.bad = {}
        self.guard_running = []
        self.guard_unread = []
        self.guard_tripped = False
        self.guard_stopped = 0
        self.guard_would_stop = 0
        self.guard_last_trip = 0.0
        self._first_status = {}

    def _error(self, text: str) -> None:
        self.errors += 1
        self.log("err", text)

    def _undecided(self, text: str) -> None:
        """A read that failed, so that this run did nothing where it should have looked."""
        self.errors += 1
        self.log("crit", text)

    @staticmethod
    def _where(pool: str, vmid: int) -> str:
        return "vmid %d (pool %s)" % (vmid, pool)

    def _get(self, path: str, *options: str) -> object:
        """One read through pvesh. None when it failed or did not answer JSON."""
        argv = [self.config.pvesh, "get", path, *options, "--output-format", "json"]
        code, out, _err = self.runner(argv, READ_TIMEOUT_S)
        if code != 0:
            return None
        try:
            return json.loads(out)
        except (ValueError, RecursionError):
            return None

    def _config(self, vmid: int) -> Optional[dict]:
        """The configuration the VM has now. Without --current, Proxmox answers it with the changes
        that wait for the next start: a card would read as filtered while the running one is not."""
        value = self._get("/nodes/%s/qemu/%d/config" % (self.config.node, vmid), "--current", "1")
        return value if isinstance(value, dict) else None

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

    def _status_once(self, vmid: int, where: str) -> Optional[str]:
        """The status as first read in this run: the guard and the deadline check share one read."""
        if vmid not in self._first_status:
            self._first_status[vmid] = status = self._status(vmid)
            if status is None:
                self._error("%s: the status could not be read; it counts as running" % where)
        return self._first_status[vmid]

    def _still_due(self, vmid: int, where: str, judged: Marker) -> bool:
        """Whether the VM under this VMID is still the one that was judged, and still past its deadline.

        `qm stop` acts on a number. Between the reading that judged the VM and the stop, its owner may
        have written a later deadline and started it, or a new VM may have come under the number.
        """
        config = self._config(vmid)
        if config is None:
            self._undecided("%s: the configuration could not be read again before the stop; NOT stopped, the "
                            "next run tries again" % where)
            return False
        marker = parse_marker(config.get("description"))
        if marker is not None and marker.uid == judged.uid and is_expired(marker, self.clock(), self.config.grace_s):
            return True
        self.log("warning", "%s: the marker is not the one that was judged; NOT stopped. Now: %s" % (
            where, "no valid marker" if marker is None else "deadline %s %s" % (marker.deadline, marker.label)))
        return False

    def _stop(self, vmid: int, where: str, judged: Optional[Marker]) -> Optional[bool]:
        """Whether `qm stop` worked, or None when the VM was left alone. `judged` is the marker the VM is
        stopped for; the guard has none, because a trip stops whatever is in its pools."""
        base = [self.config.qm, "stop", str(vmid), "--timeout", str(self.config.stop_timeout_s)]
        wait = self.config.stop_timeout_s + STOP_MARGIN_S
        attempts = [base]
        if self.config.overrule_shutdown:
            # Ends a `qm shutdown` that still holds the VM, instead of queueing behind it.
            attempts.insert(0, base + ["--overrule-shutdown", "1"])
        for argv in attempts:
            if judged is not None and not self._still_due(vmid, where, judged):
                return None
            code, _out, err = self.runner(argv, wait)
            if code == 0:
                return True
            self.log("warning", "vmid %d: `%s` failed (%d): %s" % (
                vmid, " ".join(argv[1:]), code, " ".join(err.split())[:300]))
            if UNKNOWN_OPTION not in err:
                break   # a stop that hangs or finds a lock costs one timeout; the next run is a minute away
        return False

    def _vm(self, pool: str, vmid: int) -> None:
        self.vms += 1
        where = self._where(pool, vmid)
        config = self._config(vmid)
        guarded = self._guards(pool)
        if config is None:
            self._undecided("%s: the configuration could not be read, so its deadline is not known; nothing "
                            "decided on it" % where)
            if guarded:
                self._bad("vm_firewall", "%s: the configuration could not be read" % where)
                self._guard_status(where, vmid)
            return
        if config.get("template") in (1, "1", True):
            return
        if guarded:
            self._guard_vm(where, vmid, config)
        marker = parse_marker(config.get("description"))
        if marker is None:
            self.unmarked += 1
            status = self._status_once(vmid, where)
            if status != "stopped":
                self.unmarked_running += 1
                self.log("warning", "%s: no valid marker and status %s; NOT stopped, an operator "
                         "must look at it" % (where, status or "unreadable"))
            return
        now = self.clock()   # the stop of the VM before this one may have taken minutes
        if not is_expired(marker, now, self.config.grace_s):
            self.within += 1
            return
        self.expired += 1
        status = self._status_once(vmid, where)
        if status == "stopped":
            return
        what = "%s: deadline %s passed %d s ago (grace %d s), status %s; %s" % (
            where, marker.deadline, int(now - marker.deadline_epoch), self.config.grace_s,
            status or "unreadable", marker.label)
        if self.config.dry_run:
            self.would_stop += 1
            self.log("warning", "DRY RUN, not stopping. " + what)
            return
        self.log("warning", "stopping. " + what)
        if self._stop_and_confirm(vmid, where, marker):
            self.stopped += 1
            self.log("warning", "%s: stopped at the deadline by the host" % where)

    def _stop_and_confirm(self, vmid: int, where: str, judged: Optional[Marker] = None) -> bool:
        done = self._stop(vmid, where, judged)
        if done is None:
            return False
        if not done:
            self.stop_failures += 1
            self._error("%s: the stop failed; the next run tries again" % where)
            return False
        after = self._status(vmid)
        if after != "stopped":
            self.stop_failures += 1
            self._error("%s: `qm stop` returned 0 but the status is %s" % (where, after or "unreadable"))
            return False
        return True

    # ---- the filter-layer guard (D14) ---------------------------------------------------------

    def _guards(self, pool: str) -> bool:
        return bool(self.config.guard) and pool in self.config.guard_pools

    def _bad(self, condition: str, detail: str) -> None:
        """Adds to this run's reading. The first findings of a condition are kept, bounded. A
        condition that is off has no reading."""
        if condition not in self.config.guard:
            return
        known = self.bad.get(condition)
        self.bad[condition] = one_line(detail if known is None else known + "; " + detail)

    def _guard_host(self) -> None:
        """The three readings that are about the host, not about one VM. All read-only."""
        for condition, read in (("pve_firewall", self._read_pve_firewall), ("outer_table", self._read_outer_table),
                                ("cluster_fw", self._read_cluster_fw)):
            if condition in self.config.guard:
                try:
                    read(self.config)
                except Exception as error:   # not read, and that is bad
                    self._undecided("guard: the reading of %s ended with %s: %s" % (
                        condition, type(error).__name__, one_line(error)))
                    self._bad(condition, "the reading ended with %s" % type(error).__name__)

    def _read_pve_firewall(self, config: Config) -> None:
        code, out, _err = self.runner([config.pve_firewall, "status"], READ_TIMEOUT_S)
        finding = firewall_reading(code, out)
        if finding is not None:
            self._bad("pve_firewall", finding)

    def _read_outer_table(self, config: Config) -> None:
        # Exit 0 pass, 1 fail, 2 unreadable (relay_agent_outer_filter, S20e). Anything but 0 is bad.
        code, out, _err = self.runner([config.outer_filter, "check", "--require-enabled", "--sha256",
                                       config.outer_sha256], CHECK_TIMEOUT_S)
        if code != 0:
            said = [line for line in out.splitlines() if line.startswith(("FAIL:", "UNREADABLE:"))]
            self._bad("outer_table", "the outer table check %s (exit %d): %s" % (
                "failed" if code == 1 else "could not read", code, " | ".join(said) or "no finding printed"))

    def _read_cluster_fw(self, config: Config) -> None:
        # -I: no environment, no user site, nothing imported from the script's directory.
        code, out, err = self.runner([config.python, "-I", config.egress_hash, "hash", "--cluster-fw",
                                      config.cluster_fw], READ_TIMEOUT_S)
        found = out.strip()
        if code != 0 or not SHA256.fullmatch(found):
            self._bad("cluster_fw", "the group and the IP set in %s could not be hashed (exit %d): %s" % (
                config.cluster_fw, code, err))
        elif found != config.egress_sha256:
            self._bad("cluster_fw", "the group and the IP set in %s hash to %s, pinned %s" % (
                config.cluster_fw, found, config.egress_sha256))

    def _guard_status(self, where: str, vmid: int) -> bool:
        """One VM of a guard pool: a trip stops it unless it is known to be stopped."""
        if self._status_once(vmid, where) == "stopped":
            return False
        self.guard_running.append((vmid, where))
        return True

    def _guard_vm(self, where: str, vmid: int, config: dict) -> None:
        """One VM of a guard pool: is it running, and is its inner layer on?"""
        if not self._guard_status(where, vmid):
            return
        if "vm_firewall" not in self.config.guard or not nic_names(config):
            return   # not read, or nothing to filter: no NIC, no traffic
        lacking = nics_without_firewall(config)
        if lacking:
            self._bad("vm_firewall", "%s: %s without firewall=1" % (where, ",".join(lacking)))
        options = self._get("/nodes/%s/qemu/%d/firewall/options" % (self.config.node, vmid))
        if not isinstance(options, dict):
            self._bad("vm_firewall", "%s: the VM-level firewall options could not be read" % where)
        elif not vm_firewall_enabled(options):
            self._bad("vm_firewall", "%s: the VM-level firewall is not enabled" % where)

    def _state_path(self) -> str:
        return os.path.join(self.config.state_dir, STATE_NAME)

    def _load_state(self) -> Optional[Reading]:
        try:
            with open(self._state_path(), "r", encoding="utf-8") as handle:
                reading, self.guard_last_trip = decode_state(handle.read(65536))
            return reading
        except FileNotFoundError:
            return None
        except OSError as error:
            self._undecided("guard: the last reading could not be read (%s); this one counts as the first"
                            % one_line(error))
        except (ValueError, RecursionError) as error:   # also a byte that is not UTF-8
            # Not an error of the run: this one replaces it.
            self.log("crit", "guard: the last reading is not readable (%s); this one counts as the first"
                     % one_line(error))
        return None

    def _save_state(self, reading: Reading) -> None:
        path = self._state_path()
        temporary = "%s.%d.tmp" % (path, os.getpid())
        try:
            os.makedirs(self.config.state_dir, mode=0o700, exist_ok=True)
            with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(encode_state(reading, self.guard_last_trip))
            os.replace(temporary, path)
        except OSError as error:
            # Loud on purpose: without the stored reading the guard can never see two in a row.
            self._undecided("guard: this reading could not be stored (%s); THE GUARD CANNOT TRIP until it "
                            "can" % one_line(error))

    def _guard_decide(self, now: float) -> None:
        """What this run's readings mean. `now` is when those of the host began; they can take minutes."""
        config = self.config
        previous = self._load_state()
        verdict, conditions = guard_verdict(previous, self.bad, self.began, now, config.guard_min_gap_s,
                                            config.guard_max_gap_s)
        said = "; ".join("%s: %s" % (name, self.bad[name]) for name in CONDITIONS if name in self.bad)
        reading = Reading(at=now, bad=dict(self.bad), ended=self.clock())   # at work until here, and each stop moves it
        if verdict == "too_close":
            self.log("warning", "guard: bad reading %d s after the last one, under the minimum gap of "
                     "%d s; dropped, nothing stopped: %s" % (int(now - previous.at),
                                                           config.guard_min_gap_s, said))
            return
        if verdict == "clean":
            if previous is not None and previous.bad:
                self.log("info", "guard: every reading is good again (the last one had %s bad)"
                         % ", ".join(name for name in CONDITIONS if name in previous.bad))
        elif verdict == "trip":
            self.guard_tripped = True
            self.guard_last_trip = now
            act = any(config.guard[name] == "armed" for name in conditions) and not config.dry_run
            self.log("crit", "GUARD TRIPPED on %s: %s bad on two consecutive readings (%d s apart); "
                     "%s the %d running VM(s) found in pool(s) %s. %s" % (
                         config.node, ", ".join(conditions), int(now - previous.at),
                         "stopping" if act else self._only_says() + ", it would stop",
                         len(self.guard_running), ",".join(config.guard_pools), said))
            # Stored before the first stop: the unit may be ended in the middle of them, and the next run
            # then goes on with them, and knows of the trip.
            self._save_state(reading)
            self._guard_stop_all(act, reading)
        else:
            why = {"first": "no earlier reading", "stale": "the earlier reading is too old to count",
                   "single": "the earlier reading had other findings or none"}[verdict]
            self.log("warning", "guard: bad reading, nothing stopped (%s; the same condition bad on "
                     "the next reading stops the VMs of pool(s) %s): %s" % (
                         why, ",".join(config.guard_pools), said))
        self._save_state(reading._replace(ended=self.clock()))

    def _only_says(self) -> str:
        return "DRY RUN" if self.config.dry_run else "GUARD REPORT ONLY"

    def _guard_stop_all(self, act: bool, reading: Reading) -> None:
        """Every VM of the guard pools that was not known to be stopped, and then what came of it: a line
        that says that they are stopped is written only when they are."""
        left = []
        for vmid, where in self.guard_running:
            try:
                stopped = self._guard_stop(vmid, where, act)
            except Exception as error:
                self._error("%s: the stop ended with %s: %s" % (where, type(error).__name__, one_line(error)))
                stopped = False
            if act:
                if not stopped:
                    left.append("vmid %d not stopped" % vmid)
                self._save_state(reading._replace(ended=self.clock()))
        if self.guard_unread:
            left.append("the members of pool(s) %s could not be read, so none of them was touched"
                        % ",".join(self.guard_unread))
        if left:
            self.log("crit", "guard on %s: NOT COMPLETE: %s. The next run tries again" % (
                self.config.node, "; ".join(left)))
        elif act:
            self.log("warning", "guard: each of the %d VM(s) found running in pool(s) %s is stopped" % (
                len(self.guard_running), ",".join(self.config.guard_pools)))

    def _guard_stop(self, vmid: int, where: str, act: bool) -> bool:
        status = self._status(vmid)   # read again: the deadline check may have stopped it
        if status == "stopped":
            return True
        if not act:
            self.guard_would_stop += 1
            self.log("warning", "%s, not stopping. %s: status %s, the guard would stop it" % (
                self._only_says(), where, status or "unreadable"))
            return False
        self.log("warning", "%s: status %s; stopping for the guard" % (where, status or "unreadable"))
        if not self._stop_and_confirm(vmid, where):
            return False
        self.guard_stopped += 1
        self.log("warning", "%s: stopped by the host guard" % where)
        return True

    def _check(self, pool: str, vmid: int) -> None:
        """One VM, whatever happens: what nobody expected at one VM is no reason to leave the others."""
        try:
            self._vm(pool, vmid)
        except Exception as error:
            where = self._where(pool, vmid)
            self._undecided("%s: the check ended with %s: %s; nothing decided on it" % (
                where, type(error).__name__, one_line(error)))
            if self._guards(pool) and (vmid, where) not in self.guard_running:
                self.guard_running.append((vmid, where))

    def run(self) -> int:
        guard = self.config.guard
        seen = set()
        for pool in self.config.pools:
            members = self._members(pool)
            if members is None:
                self._undecided("pool %s: the member list could not be read; none of its VMs was "
                                "checked" % pool)
                if self._guards(pool):
                    self.guard_unread.append(pool)
                    self._bad("vm_firewall", "pool %s: the member list could not be read" % pool)
                continue
            for vmid in local_vmids(members, self.config.node):
                if vmid in seen:
                    continue
                seen.add(vmid)
                self._check(pool, vmid)
        if guard:
            # After the deadlines: the check of the outer table alone may take minutes on a loaded host.
            read_at = self.clock()
            self._guard_host()
            self._guard_decide(read_at)
            self.log("info", "guard %s on %s: %d running VM(s) in pool(s) %s, %d bad condition(s), "
                     "tripped %s, %d stopped now, %d would stop" % (
                         ",".join("%s=%s" % pair for pair in guard.items()), self.config.node, len(self.guard_running),
                         ",".join(self.config.guard_pools), len(self.bad),
                         "YES" if self.guard_tripped else "no", self.guard_stopped,
                         self.guard_would_stop))
        self.log("info", "checked %d VM(s) on %s: %d within deadline, %d expired, %d stopped now, "
                 "%d would stop (dry run), %d stop failure(s), %d without a marker (%d not stopped), "
                 "%d error(s)" % (self.vms, self.config.node, self.within, self.expired, self.stopped,
                                  self.would_stop, self.stop_failures, self.unmarked,
                                  self.unmarked_running, self.errors))
        return 1 if self.errors else 0

    def metrics(self) -> str:
        """Asked for once, when the run is over."""
        rows = [
            ("last_run_timestamp_seconds", "When the last run ended its checks.", int(self.clock())),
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
            ("guard_running_vms", "VMs of the guard pools that were not stopped when the run began.",
             len(self.guard_running)),
            ("guard_tripped", "1 when the last run saw a condition bad on two consecutive readings.",
             1 if self.guard_tripped else 0),
            ("guard_last_trip_timestamp_seconds", "When the guard last tripped; 0 if it never did.",
             int(self.guard_last_trip)),
            ("guard_stopped_vms", "VMs the guard stopped in the last run.", self.guard_stopped),
            ("guard_would_stop_vms", "VMs the guard would have stopped (report only, or dry run).",
             self.guard_would_stop),
        ]
        lines = []
        for name, text, value in rows:
            lines.append("# HELP %s%s %s" % (METRIC_PREFIX, name, text))
            lines.append("# TYPE %s%s gauge" % (METRIC_PREFIX, name))
            lines.append("%s%s %d" % (METRIC_PREFIX, name, value))
        lines.append("# HELP %sguard_mode The filter-layer guard, by condition: 0 off, 1 report only, 2 armed."
                     % METRIC_PREFIX)
        lines.append("# TYPE %sguard_mode gauge" % METRIC_PREFIX)
        for name in CONDITIONS:
            lines.append('%sguard_mode{condition="%s"} %d' % (
                METRIC_PREFIX, name, GUARD_MODES.index(self.config.guard.get(name, "off"))))
        # A condition that is off is not read, so it has no series here: 0 would say that it is good.
        lines.append("# HELP %sguard_condition_bad 1 when the condition was bad in the last reading."
                     % METRIC_PREFIX)
        lines.append("# TYPE %sguard_condition_bad gauge" % METRIC_PREFIX)
        for name in self.config.guard:
            lines.append('%sguard_condition_bad{condition="%s"} %d' % (
                METRIC_PREFIX, name, 1 if name in self.bad else 0))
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
    prefix = {"crit": "<2>", "err": "<3>", "warning": "<4>", "info": "<6>"}[level] if os.environ.get(
        "JOURNAL_STREAM") else ""
    stream = sys.stderr if level in ("crit", "err") else sys.stdout
    print("%srelay-agent-vm-deadline-stop: %s" % (prefix, text), file=stream, flush=True)


def main(env=None, runner: Runner = run_command, clock: Callable[[], float] = time.time,
         log: Callable[[str, str], None] = journal_log, hostname: Optional[str] = None) -> int:
    env = os.environ if env is None else env
    try:
        config = load_config(env, hostname if hostname is not None else socket.gethostname())
    except ConfigError as error:
        log("err", "bad setting, nothing checked: %s" % error)
        return 2
    sweep = Sweep(config, runner, clock, log)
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
