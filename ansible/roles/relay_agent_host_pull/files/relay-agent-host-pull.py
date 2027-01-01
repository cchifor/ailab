#!/usr/bin/python3
"""A Proxmox host converges itself: pull a SIGNED release tag of ailab, verify it, run the host roles locally.

Relay VM-per-agent provider (relay issue 1051), host tier. Installed as /usr/local/sbin/relay-agent-host-pull
and started by relay-agent-host-pull.timer as root. Runbook: docs/runbooks/relay-agent-host-pull.md (ailab).
No root credential for this host exists anywhere else, and nothing reaches in: the host fetches a public,
read-only mirror and trusts nothing in it that the pinned key did not sign.

    relay-agent-host-pull run                 what the timer runs
    relay-agent-host-pull health [--once] [--interfaces-sha256 HEX] [--json]
    relay-agent-host-pull status
    relay-agent-host-pull check-tree DIR      is there a file in this checkout that step 3 refuses by its place?

OWNED BY THE ONE-TIME BOOTSTRAP, read here and never written by this script or by any role:
    /etc/relay-agent-host/release.pub     the public key releases are signed with (PEM, ECDSA P-256)
    /etc/relay-agent-host/source.json     {"mirror_url": "https://...", "tag_pattern": "<regex, one group>"}

`run`, in this order; any step that fails ends the run with nothing applied:
  1. the pinned key and source.json must exist, be root's, and not be writable by anybody else;
  2. fetch the tags and `main` of the mirror into a root-only repository;
  3. candidates are the tags that fully match the pattern. Highest sequence first, for each:
       the sequence must be HIGHER than the last applied one (never a downgrade, never the same tag twice);
       the signature tag `<tag>.sig` must exist and be an annotated tag;
       the manifest is REBUILT here from the tag name, its commit, its tree and its sequence
       (relay_agent_host_release.py) and must equal the manifest the signature tag names;
       `openssl dgst -sha256 -verify release.pub` must accept the signature over the rebuilt bytes;
       release.pub must be the key the repository pins, docs/keys/relay-agent-host-release.pub on the mirror's main;
       the commit must be an ancestor of the mirror's main, and a descendant of the last applied commit;
       it must hold no file that Ansible loads only because of where it lies (`loaded_by_place`);
  4. check the commit out, detached, in the root-only repository. A repository that a power cut or a kill damaged (`damage`)
     is removed in any of the steps 2 to 4, and the next run fetches it again and verifies everything anew;
  5. `ansible-playbook -i inventory/hosts.yml -l <hostname> -c local -e @<run vars> ansible/relay-agent-host.yml`
     with phase `plan`: the playbook changes nothing and writes what this release wants of the host's network;
     every phase runs with `--diff`, so the journal holds what it changes in every file of the host;
  6. no network change: phase `stage` where the release needs it (packages, the outer filter's tool), then phase
     `converge`, then record the tag as applied, on the disk and twice (applied.json and applied-copy.json). A release that
     wants the outer filter is recorded only while its tables are in the kernel, and any release only once its files are
     flushed to the disk: when that fails the run does too, and the next one converges the release again;
  7. a network change (the nftables table, dnsmasq, the SDN guard): other network inputs than those of the applied release,
     or a host that is not as the applied release left it (step 8), whichever release is converged:
       a. raise the notice: write the metric that the Prometheus alert HostNetworkChange (phase `before`) is made of,
          see that this host's own node_exporter serves it, and record the time. NOTHING else happens in this run;
       b. a later timer run goes on, when the notice is old enough: the notice interval (never less than ten
          minutes) after the alert can have been delivered (ALERT_LEAD_S), and while the exporter still serves it;
          the nftables rule set of the host is read and logged before anything is changed;
       c. phase `stage`: everything that comes from outside this host, so that no slow mirror eats the minutes of a timer.
          When it fails the run ends here, with nothing armed and nothing loaded. Then, if the outer table has to be loaded
          or changed, `relay-agent-outer-filter deadman arm`, and only then converge (the role refuses to load unarmed);
       d. the local health check: corosync quorate, the default gateway answers, the storage mounts answer,
          pveproxy answers locally, this host's control-plane VM runs, /etc/network/interfaces is unchanged;
       e. GREEN: cancel the timer, converge again (the unit is enabled at boot, and the deadline stop, which left the
          table's trial alone, is installed and armed), record the tag as applied. Until then no agent VM may start here,
          and state.json carries the mark `unfinished`, for a change that loads no table from its converge on: a run that ends
          in between is finished by the next one, and another release that comes first is announced, whatever it wants;
          RED, or a converge that failed: the timer is NOT cancelled, so it fires and removes the table; the
          applied record stays as it was, and this release is not tried again (a newer tag is needed);
       f. the rule set after the change and its difference are logged, and the metric turns to phase `after` with the
          outcome: applied, failed, or withdrawn when an announced change will not run any more. When a run is cut off
          before that, the next one says it, unless it announces another change: there is one series, so the new notice
          replaces the old one, which ends without a report of its own. The journal has it.
  8. NOTHING NEWER is not always "nothing to do". The play takes two things from the host as it is at that
     moment: whether this host's agent VNet bridge exists (dnsmasq is bound to it, IPv6 is switched off on
     it) and whether the outer table is in the kernel. Both are read again on every run and compared with
     the reading recorded when the release was applied (applied.json, `live`). When they differ (the SDN
     apply created the bridge after the release was applied; the table is gone), the APPLIED release is
     verified again against the pinned key, checked out, planned and converged again: steps 5 to 7, with the
     notice, the timer and the health check whenever the release touches the host's network. No new tag. The same is done for
     the mark `unfinished`: a change that was cut off after its timer was cancelled, or at any place when it loads no table, or
     whose files could not be flushed to the disk, or a state.json that was damaged.
     When it ends red the applied release is blocked like any other: every run says so until there is a newer tag, also
     while the host looks as recorded.

Standard library only. git, openssl, ansible-playbook and the health commands are called by absolute path. It sends
nothing anywhere: the notice is a metric in node_exporter's textfile directory, which Prometheus scrapes.
"""
import argparse
import difflib
import hashlib
import http.client
import importlib.util
import json
import os
import re
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import NamedTuple

PROGRAM = "relay-agent-host-pull"
MIRROR_MAIN = "refs/remotes/mirror/main"
PLAYBOOK = "ansible/relay-agent-host.yml"
INVENTORY = "inventory/hosts.yml"
# What ansible-core takes from a release because of WHERE IT LIES, with no play naming it: a plugin or a module in a
# directory beside the playbook runs as root, a file of variables beside the playbook or the inventory counts for this host,
# and ansible.cfg in the working directory sets anything. Nobody who reads the play sees one. So a release may hold these
# directories beside the playbook and no other, and of the variables of this host the files `loaded_by_place` names.
BESIDE_PLAYBOOK = ("group_vars", "host_vars", "roles", "secrets")
GROUPS = ("all", "pve_nodes")  # the groups of a Proxmox host in the inventory
OUTER_TABLE_IN_CHECKOUT = "ansible/roles/relay_agent_outer_filter/files/generated/relay-agent-outer.nft"
# The tables of that file. The role and the outer filter's tool load and remove them together.
OUTER_TABLES = (("inet", "relay_agent_outer"), ("bridge", "relay_agent_ports"), ("arp", "relay_agent_arp"))
# The release key as the repository pins it. The owner bootstrap pins the same bytes on the host.
KEY_IN_REPOSITORY = "docs/keys/relay-agent-host-release.pub"
# The floor of the notice interval. A release can ask for more, never for less.
MIN_NOTICE_MINUTES = 10
# The notice interval begins when the alert can have been delivered: a scrape of this host (30 s), an evaluation of
# the rule (30 s) and the route's group_wait (30 s), taken twice (kubernetes/apps/infrastructure/monitoring).
ALERT_LEAD_S = 180
DEFAULT_NOTICE_MAX_AGE_MINUTES = 60
# After a change that ended red: when the dead-man timer (ten minutes) has surely fired, the rule set is read again.
UNDONE_AFTER_S = 900
# The settle time and all rounds of the health check together. The ten minutes of that timer also hold the converge.
HEALTH_MAX_S = 300
# What the alert HostNetworkChange is made of (host-network-change-rules.yaml): one series in a file of its own.
# Its value is the earliest start of the change (phase before), or the moment it ended (phase after).
CHANGE_METRIC = "relay_agent_host_network_change_timestamp_seconds"
CHANGE_FILE = "relay_agent_host_network_change.prom"
OUTCOMES = ("applied", "failed", "withdrawn")
ANSIBLE_TIMEOUT_S = 1800
GIT_TIMEOUT_S = 600
READ_TIMEOUT_S = 30
SYNC_TIMEOUT_S = 120
HEX40 = re.compile(r"[0-9a-f]{40}")
HEX64 = re.compile(r"[0-9a-f]{64}")
INTERFACE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,14}")
ABSOLUTE_PATH = re.compile(r"/[A-Za-z0-9/._-]+")
PHASES = ("plan", "stage", "converge")
RESULTS = ("applied", "current", "notice_sent", "waiting", "refused", "refused_no_key", "blocked", "failed",
           "network_red", "locked", "error")

# Absolute on the host. The offline test finds them on PATH instead (Paths.test).
TOOLS = {
    "git": "/usr/bin/git",
    "openssl": "/usr/bin/openssl",
    "ansible-playbook": "/usr/bin/ansible-playbook",
    "nft": "/usr/sbin/nft",
    "pvecm": "/usr/bin/pvecm",
    "qm": "/usr/sbin/qm",
    "ip": "/usr/sbin/ip",
    "ping": "/usr/bin/ping",
    "stat": "/usr/bin/stat",
    "mountpoint": "/usr/bin/mountpoint",
    "lvs": "/usr/sbin/lvs",
    "sync": "/usr/bin/sync",
}


class Result(NamedTuple):
    code: int
    out: str
    err: str = ""


class Paths(NamedTuple):
    """Where things are on the host. The offline test passes a scratch directory as `root`."""

    root: Path = Path("/")
    test: bool = False

    @property
    def public_key(self) -> Path:
        return self.root / "etc/relay-agent-host/release.pub"

    @property
    def source(self) -> Path:
        return self.root / "etc/relay-agent-host/source.json"

    @property
    def health(self) -> Path:
        return self.root / "etc/relay-agent-host/health.json"

    @property
    def store(self) -> Path:
        return self.root / "etc/relay-agent-host/store.json"

    @property
    def guests(self) -> Path:
        return self.root / "etc/pve/nodes"

    @property
    def library(self) -> Path:
        return self.root / "usr/local/lib/relay-agent-host/relay_agent_host_release.py"

    @property
    def state_dir(self) -> Path:
        return self.root / "var/lib/relay-agent-host"

    @property
    def repo(self) -> Path:
        return self.state_dir / "repo"

    @property
    def applied(self) -> Path:
        return self.state_dir / "applied.json"

    @property
    def applied_copy(self) -> Path:
        return self.state_dir / "applied-copy.json"

    @property
    def state(self) -> Path:
        return self.state_dir / "state.json"

    @property
    def run_dir(self) -> Path:
        return self.root / "run/relay-agent-host"

    @property
    def textfile_dir(self) -> Path:
        return self.root / "var/lib/prometheus/node-exporter"

    @property
    def interfaces(self) -> Path:
        return self.root / "etc/network/interfaces"

    @property
    def outer_installed(self) -> Path:
        return self.root / "etc/relay-agent-outer/relay-agent-outer.nft"

    @property
    def sys_net(self) -> Path:
        return self.root / "sys/class/net"

    @property
    def guard_tool(self) -> Path:
        return self.root / "usr/local/sbin/relay-agent-sdn-guard"


class Refused(Exception):
    """A tag is not acceptable. The run goes on to the next candidate."""


class Unread(Refused):
    """Git could not read something of a tag. The tag is like that, or the clone is damaged (`damage`)."""


class Stop(Exception):
    """The run ends here. `result` is one of RESULTS; `code` is the exit status."""

    def __init__(self, result, message, code=1):
        super().__init__(message)
        self.result, self.code = result, code


def run_command(argv, cwd=None, env=None, timeout=READ_TIMEOUT_S, stdin=None, capture=True):
    try:
        feed = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
        done = subprocess.run(argv, cwd=cwd, env=env, timeout=timeout, text=True, check=False, **feed,
                              stdout=subprocess.PIPE if capture else None,
                              stderr=subprocess.PIPE if capture else None)
    except (OSError, subprocess.TimeoutExpired) as error:
        return Result(127, "", f"{argv[0]}: {error}")
    return Result(done.returncode, done.stdout or "", done.stderr or "")


def probe_https_local(port=8006, timeout=5):
    """True when something answers HTTP over TLS on 127.0.0.1:<port>. The certificate is not the question."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as raw:
            with context.wrap_socket(raw) as tls:
                tls.settimeout(timeout)
                tls.sendall(b"GET / HTTP/1.0\r\nHost: localhost\r\n\r\n")
                return tls.recv(16).startswith(b"HTTP/")
    except (OSError, ssl.SSLError):
        return False


def scrape_local(port=9100, timeout=20):
    """What this host's own node_exporter answers a scrape with, as Prometheus would read it. "" when it does not."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request("GET", "/metrics")
        answer = connection.getresponse()
        text = answer.read().decode("utf-8", "replace")
        return text if answer.status == 200 else ""
    except (OSError, http.client.HTTPException):
        return ""
    finally:
        connection.close()


class Context:
    """Everything the run touches outside this file. The offline test replaces the members it needs to."""

    def __init__(self, paths=Paths(), runner=run_command, now=time.time, sleep=time.sleep, hostname=None,
                 health=None, probe=probe_https_local, scrape=scrape_local, out=sys.stderr):
        self.paths, self.runner, self.now, self.sleep = paths, runner, now, sleep
        self.hostname = hostname or socket.gethostname().split(".")[0]
        self.health = health or run_health
        self.probe, self.scrape, self.out = probe, scrape, out

    def log(self, text):
        print(f"{PROGRAM}: {text}", file=self.out, flush=True)

    def tool(self, name):
        if not self.paths.test:
            return TOOLS[name]
        found = shutil.which(name)
        if found is None:
            raise Stop("error", f"{name} is not on PATH (offline test)")
        return found


# ---- files ---------------------------------------------------------------------------------------------------

def read_json(path, default=None):
    if not path.exists():
        if default is not None:
            return default
        raise Stop("error", f"{path} is missing")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise Stop("error", f"{path} cannot be read: {error}") from error
    if not isinstance(document, dict):
        raise Stop("error", f"{path} is not a JSON object")
    return document


def write_json(path, document, mode=0o600):
    """In one step, and on the disk when this returns: a power cut leaves the old file or the new one, never an empty one."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    scratch = path.with_name(path.name + ".tmp")
    with open(os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "w", encoding="utf-8") as handle:
        handle.write(json.dumps(document, sort_keys=True, indent=2) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(scratch, path)
    directory = os.open(path.parent, os.O_RDONLY)  # the new name is the directory's
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def sha256_of(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def require_root_owned(paths, path, what, result):
    """A bootstrap-owned file: a regular file, root's, and nobody else may write it."""
    try:
        info = os.lstat(path)
    except OSError as error:
        raise Stop(result, f"{what} {path} is missing: run the owner bootstrap on this host") from error
    if not stat.S_ISREG(info.st_mode):
        raise Stop(result, f"{what} {path} is not a regular file")
    if info.st_mode & 0o022:
        raise Stop(result, f"{what} {path} is writable by group or others")
    if not paths.test and info.st_uid != 0:
        raise Stop(result, f"{what} {path} is not owned by root")


def load_release_library(paths):
    """relay_agent_host_release.py as an earlier verified release installed it, never the checkout's copy."""
    require_root_owned(paths, paths.library, "the release library", "error")
    bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec = importlib.util.spec_from_file_location("relay_agent_host_release", paths.library)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = bytecode
    return module


def load_source(ctx, release):
    paths = ctx.paths
    require_root_owned(paths, paths.source, "the release source", "error")
    source = read_json(paths.source)
    url, pattern = source.get("mirror_url"), source.get("tag_pattern")
    if not isinstance(url, str) or not (re.fullmatch(r"https://[A-Za-z0-9._~/-]+", url) or (paths.test and url.startswith("/"))):
        raise Stop("error", f"{paths.source}: mirror_url must be a plain https URL")
    try:
        compiled = release.compile_pattern(pattern)
    except release.ReleaseError as error:
        raise Stop("error", f"{paths.source}: {error}") from error
    return url, compiled


def read_applied(path):
    """One of the two copies of the record of the last applied release. Stop when it is none."""
    applied = read_json(path)
    sequence = applied.get("sequence")
    if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
        raise Stop("error", f"{path}: sequence is not a whole number")
    commit = applied.get("commit")
    if commit is not None and not (isinstance(commit, str) and HEX40.fullmatch(commit)):
        raise Stop("error", f"{path}: commit is not an object id")
    return applied


def load_applied(ctx):
    """The record of the last applied release, {"sequence": 0} on a host that never applied one.

    It is what keeps an older release out, so it is kept twice (`record_applied`), and one that is damaged, gone or behind is
    written again from the other. With no good one, and one that is damaged, the run ends: that is never "nothing was
    applied", and nothing here guesses what was."""
    both, good, bad = (ctx.paths.applied, ctx.paths.applied_copy), {}, {}
    for path in both:
        try:
            if os.path.lexists(path):
                good[path] = read_applied(path)
        except Stop as stop:
            bad[path] = str(stop)
    if not good:
        if bad:
            raise Stop("error", f"{'; '.join(bad.values())}. Refusing to guess what was applied")
        return {"sequence": 0}
    applied = max((good[path] for path in both if path in good), key=lambda record: record["sequence"])  # the first of equals
    for path in both:
        if path not in good or good[path]["sequence"] != applied["sequence"]:
            ctx.log(f"DAMAGED: {bad.get(path, f'{path} is gone or behind')}. It is written again from the other copy: "
                    f"{applied.get('tag')}, sequence {applied['sequence']}")
            write_json(path, applied)
    return applied


def load_state(ctx):
    """What the runs before this one left to do.

    A damaged file can have held anything: a notice, a red change, a run that was cut off. So nothing is taken for done: the
    mark `unfinished` makes this host verify the applied release and converge it again, or a newer one, as a change of its
    network where the release touches that. It also forgets that a release ended red: that one is tried once more."""
    try:
        return read_json(ctx.paths.state, default={})
    except Stop as stop:
        ctx.log(f"DAMAGED: {stop}. What it held is not known: the applied release is verified and converged again")
        state = {"unfinished": {"reason": f"{ctx.paths.state.name} was damaged"}}
        write_json(ctx.paths.state, state)
        return state


# ---- git and the signature -----------------------------------------------------------------------------------

def git(ctx, *args, cwd=None, timeout=GIT_TIMEOUT_S):
    protocols = ["-c", "protocol.allow=never", "-c", "protocol.https.allow=always"]
    if ctx.paths.test:
        protocols += ["-c", "protocol.file.allow=always"]
    # Its housekeeping in the foreground: then a run ends with nobody at work in the clone, and a lock there is a leftover.
    argv = [ctx.tool("git"), "-c", "core.hooksPath=/dev/null", "-c", "core.autocrlf=false", "-c", "advice.detachedHead=false",
            "-c", "gc.autoDetach=false", "-c", "maintenance.autoDetach=false", *protocols, *args]
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin") if ctx.paths.test else "/usr/bin:/bin",
           "HOME": str(ctx.paths.state_dir), "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "LC_ALL": "C"}
    return ctx.runner(argv, cwd=str(cwd or ctx.paths.repo), env=env, timeout=timeout)


def git_out(ctx, *args):
    """The one line a git read prints, or Unread."""
    done = git(ctx, *args, timeout=READ_TIMEOUT_S)
    if done.code != 0:
        raise Unread(f"git {' '.join(args)}: exit {done.code}: {done.err.strip()[:200]}")
    return done.out.strip()


def damage(ctx):
    """What is wrong with the clone, or None. Asked after git failed, because the mirror and a release can be the cause as well.

    A power cut leaves an object or a ref with nothing in it, and a git that was killed leaves its lock. Git repairs neither by
    itself. Nobody but this program works in the clone, one run at a time, so a lock that is there now is a leftover."""
    locks = sorted(path.relative_to(ctx.paths.repo).as_posix() for path in (ctx.paths.repo / ".git").rglob("*.lock"))
    if locks:
        return f"it holds {', '.join(locks[:3])} of a git that was cut off"
    whole = git(ctx, "fsck", "--no-dangling", "--no-progress")
    # 127: git did not run or did not end. That says nothing about the clone.
    return None if whole.code in (0, 127) else f"git fsck: exit {whole.code}: {(whole.err or whole.out).strip()[:300]}"


def remove_clone(ctx, why):
    """The clone holds nothing that the mirror does not have. The next run fetches all of it again, and what it then runs is
    verified from the start like any release. The records of this host lie beside it and stay."""
    ctx.log(f"THE CLONE IS DAMAGED: {' '.join(why.split())}. It is removed, and the next run fetches it again from the mirror")
    try:
        shutil.rmtree(ctx.paths.repo)
    except OSError as error:
        raise Stop("error", f"the damaged clone {ctx.paths.repo} cannot be removed: {error}") from error


def end_if_damaged(ctx, reason):
    """After a read or a fetch that failed: with a damaged clone the run ends here, and says nothing about the release."""
    why = damage(ctx)
    if why is not None:
        remove_clone(ctx, why)
        raise Stop("error", f"{reason}, and the clone was damaged")


def fetch(ctx, url):
    paths = ctx.paths
    paths.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(paths.state_dir, 0o700)
    if not (paths.repo / ".git").is_dir():
        made = git(ctx, "init", "--quiet", str(paths.repo), cwd=paths.state_dir)
        if made.code != 0:
            raise Stop("error", f"git init: exit {made.code}: {made.err.strip()}")
    os.chmod(paths.repo, 0o700)
    done = git(ctx, "fetch", "--quiet", "--force", "--prune", "--no-tags", "--no-recurse-submodules", url,
               f"+refs/heads/main:{MIRROR_MAIN}", "+refs/tags/*:refs/tags/*")
    if done.code != 0:
        failed = f"git fetch from the mirror: exit {done.code}: {done.err.strip()[:400]}"
        end_if_damaged(ctx, failed)
        raise Stop("error", failed)


def candidates(ctx, release, pattern):
    """[(sequence, tag)] of the tags that are release tags of the pattern, highest sequence first."""
    listed = git(ctx, "for-each-ref", "--format=%(refname)", "refs/tags", timeout=READ_TIMEOUT_S)
    if listed.code != 0:
        failed = f"git for-each-ref: exit {listed.code}: {listed.err.strip()}"
        end_if_damaged(ctx, failed)
        raise Stop("error", failed)
    found = []
    for line in listed.out.splitlines():
        tag = line.strip().removeprefix("refs/tags/")
        sequence = release.sequence_of(tag, pattern)
        if sequence is not None:
            found.append((sequence, tag))
    return sorted(found, reverse=True)


def verify(ctx, release, tag, sequence, applied, again=False):
    """The verified manifest of a release tag, or Refused. Nothing is checked out and nothing is run here.

    `again` is the re-converge of step 8: the tag must be exactly the applied one (same sequence, same commit),
    and everything else is checked as for a new tag.
    """
    paths = ctx.paths
    if again:
        if sequence != applied["sequence"] or tag != applied.get("tag"):
            raise Refused("only the applied release can be converged again")
    elif sequence <= applied["sequence"]:
        raise Refused(f"sequence {sequence} is not higher than the applied {applied['sequence']} (no downgrade, no re-apply)")
    commit = git_out(ctx, "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}")
    if again and commit != applied.get("commit"):
        raise Refused(f"the tag now names {commit[:12]}, not the applied commit")
    tree = git_out(ctx, "rev-parse", "--verify", "--quiet", f"{commit}^{{tree}}")
    signature_ref = f"refs/tags/{release.signature_tag(tag)}"
    # Every release is without one for some minutes, until the release workflow has signed it: no reason to look at the clone.
    if git(ctx, "rev-parse", "--verify", "--quiet", signature_ref, timeout=READ_TIMEOUT_S).code == 1:
        raise Refused(f"it has no signature tag {release.signature_tag(tag)}")
    if git_out(ctx, "cat-file", "-t", signature_ref) != "tag":
        raise Refused("the signature tag is not an annotated tag")
    body = git(ctx, "cat-file", "tag", signature_ref, timeout=READ_TIMEOUT_S)
    if body.code != 0:
        raise Unread("the signature tag cannot be read")
    if "\n\n" not in body.out:
        raise Refused("the signature tag has no message")
    try:
        claimed, signature = release.decode_signature_message(body.out.split("\n\n", 1)[1])
        rebuilt = release.manifest(tag, commit, tree, sequence)
    except release.ReleaseError as error:
        raise Refused(str(error)) from error
    if claimed != rebuilt:
        differing = sorted(key for key in rebuilt if claimed.get(key) != rebuilt[key])
        raise Refused(f"the signed manifest names another {', '.join(differing)} than the tag has here")

    paths.run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    manifest_file, signature_file = paths.run_dir / "manifest.json", paths.run_dir / "manifest.sig"
    manifest_file.write_bytes(release.canonical(rebuilt))
    signature_file.write_bytes(signature)
    try:
        checked = ctx.runner([ctx.tool("openssl"), "dgst", "-sha256", "-verify", str(paths.public_key),
                              "-signature", str(signature_file), str(manifest_file)], timeout=READ_TIMEOUT_S)
    finally:
        signature_file.unlink(missing_ok=True)
    if checked.code != 0 or "Verified OK" not in checked.out:
        raise Refused("the signature does not verify against the pinned key")
    # The key this host pins is the repository's, as main has it now: a key that a pull request replaced or removed
    # signs nothing here any more. (The mirror can only make this refuse; it cannot make the check above accept.)
    # Unread is Refused as well: whatever git answers but a clear yes, the tag is not taken.
    committed = git(ctx, "show", f"{MIRROR_MAIN}:{KEY_IN_REPOSITORY}", timeout=READ_TIMEOUT_S)
    if committed.code != 0 or committed.out.split() != paths.public_key.read_text(encoding="utf-8").split():
        raise (Unread if committed.code != 0 else Refused)(
            f"the key pinned on this host is not the one main pins at {KEY_IN_REPOSITORY}")

    on_main = git(ctx, "merge-base", "--is-ancestor", commit, MIRROR_MAIN, timeout=READ_TIMEOUT_S).code
    if on_main != 0:
        raise (Refused if on_main == 1 else Unread)("the commit is not on the mirror's main")
    previous = None if again else applied.get("commit")
    descends = git(ctx, "merge-base", "--is-ancestor", previous, commit, timeout=READ_TIMEOUT_S).code if previous else 0
    if descends != 0:
        raise (Refused if descends == 1 else Unread)(f"the commit does not descend from the applied commit {previous[:12]}")
    listed = git(ctx, "ls-tree", "-r", "-z", "--name-only", commit, timeout=READ_TIMEOUT_S)
    if listed.code != 0 or not listed.out:
        raise Unread("the files of the commit cannot be listed")
    strange = loaded_by_place(listed.out.split("\0"), ctx.hostname)
    if strange:
        raise Refused(f"it holds files that Ansible loads because of where they lie: {', '.join(strange)}")
    return rebuilt


def loaded_by_place(names, hostname):
    """Those of the files NAMES of a release that Ansible would load on this host unasked, and that are not known here."""
    known = {INVENTORY, "ansible/group_vars/all.yml", f"ansible/host_vars/{hostname}.yml"}

    def strange(name):
        top, *rest = name.split("/")
        if name in known:
            return False
        if top != "ansible":
            return top in ("inventory", "ansible.cfg")
        if len(rest) < 2:
            return not rest or "." not in rest[0]  # a link in the place of a directory
        if rest[0] in ("group_vars", "host_vars"):
            return rest[1].split(".")[0] in (*GROUPS, hostname)  # whatever its ending is, or a directory
        return rest[0] not in BESIDE_PLAYBOOK

    return sorted(name for name in names if strange(name))


def names_of(tree):
    """The same names as Git gives them, of a checkout without Git. A link is a name, wherever it leads."""
    found = ["ansible.cfg"] if (tree / "ansible.cfg").exists() else []
    for top in ("ansible", "inventory"):
        if (tree / top).is_symlink():
            found.append(top)
        for base, directories, files in os.walk(tree / top):
            links = [name for name in directories if Path(base, name).is_symlink()]
            found += [Path(base, name).relative_to(tree).as_posix() for name in (*files, *links)]
    return found


def checkout(ctx, commit):
    """The files of a verified commit, and nothing else. A command that fails here is the clone's own fault, whatever is
    broken in it: the mirror is not asked and the commit was read."""
    for args in (("checkout", "--quiet", "--force", "--detach", commit), ("clean", "--quiet", "-ffdx")):
        done = git(ctx, *args)
        if done.code != 0:
            failed = f"git {' '.join(args)}: exit {done.code}: {done.err.strip()[:400]}"
            remove_clone(ctx, failed)
            raise Stop("failed", failed)
    head = git(ctx, "rev-parse", "HEAD", timeout=READ_TIMEOUT_S)
    dirty = git(ctx, "status", "--porcelain", timeout=READ_TIMEOUT_S)
    if head.out.strip() != commit or dirty.code != 0 or dirty.out.strip():
        raise Stop("failed", f"the checkout is not exactly {commit}")


# ---- ansible -------------------------------------------------------------------------------------------------

def playbook(ctx, phase, manifest):
    """One run of the host playbook from the verified checkout, with a local connection. The exit status."""
    assert phase in PHASES
    paths = ctx.paths
    paths.run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    vars_file = paths.run_dir / "run-vars.json"
    write_json(vars_file, {
        "relay_agent_host_phase": phase,
        "relay_agent_host_plan_file": str(paths.run_dir / "plan.json"),
        "relay_agent_host_release": {"tag": manifest["tag"], "commit": manifest["commit"],
                                     "sequence": manifest["sequence"]},
    })
    argv = [ctx.tool("ansible-playbook"), "--diff", "-i", INVENTORY, "-l", ctx.hostname, "-c", "local",
            "-e", f"@{vars_file}", PLAYBOOK]
    env = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root",
           "LANG": "C.UTF-8", "ANSIBLE_NOCOLOR": "1", "ANSIBLE_RETRY_FILES_ENABLED": "0",
           "ANSIBLE_ROLES_PATH": str(paths.repo / "ansible/roles"), "PYTHONDONTWRITEBYTECODE": "1",
           "ANSIBLE_LOCAL_TEMP": str(paths.run_dir / "ansible-tmp")}
    if paths.test:
        env["PATH"], env["HOME"] = os.environ["PATH"], str(paths.root)
        env.update({key: value for key, value in os.environ.items() if key.startswith("STUB_")})
    ctx.log(f"ansible-playbook phase {phase} for {manifest['tag']} ({manifest['commit'][:12]})")
    done = ctx.runner(argv, cwd=str(paths.repo), env=env, timeout=ANSIBLE_TIMEOUT_S, capture=False)
    ctx.log(f"ansible-playbook phase {phase}: exit {done.code}{(': ' + done.err) if done.err else ''}")
    return done.code


def read_plan(ctx):
    plan = read_json(ctx.paths.run_dir / "plan.json")
    problems = []
    if not (isinstance(plan.get("network_sha256"), str) and HEX64.fullmatch(plan["network_sha256"])):
        problems.append("network_sha256")
    for name in ("network_idle", "stage"):
        if not isinstance(plan.get(name), bool):
            problems.append(name)
    if plan.get("outer_filter_state") not in ("off", "present", "absent"):
        problems.append("outer_filter_state")
    if not (isinstance(plan.get("outer_filter_tool_path"), str) and ABSOLUTE_PATH.fullmatch(plan["outer_filter_tool_path"])):
        problems.append("outer_filter_tool_path")
    minutes = plan.get("notice_minutes")
    if isinstance(minutes, bool) or not isinstance(minutes, int) or not 1 <= minutes <= 1440:
        problems.append("notice_minutes")
    inputs = plan.get("network_inputs", {})
    vnet = inputs.get("vnet", "") if isinstance(inputs, dict) else None
    if not (isinstance(vnet, str) and (vnet == "" or INTERFACE_NAME.fullmatch(vnet))):
        problems.append("network_inputs.vnet")
    if problems:
        raise Stop("failed", f"the plan the playbook wrote is not usable: {', '.join(problems)}")
    return plan


# ---- the notice ----------------------------------------------------------------------------------------------

def change_id_of(ctx, manifest):
    """One name for one change, before and after it: the host, the release and the minute it was announced."""
    return f"{ctx.hostname}-v{manifest['sequence']}-{time.strftime('%Y%m%dT%H%MZ', time.gmtime(ctx.now()))}"


def announce(ctx, change_id, phase, value, outcome=None):
    """Write the one series the alert HostNetworkChange is made of. It replaces the one before it."""
    assert phase == "before" and outcome is None or phase == "after" and outcome in OUTCOMES
    directory = ctx.paths.textfile_dir
    labels = f'change_id="{change_id}",' + (f'outcome="{outcome}",' if outcome else "") + f'phase="{phase}"'
    scratch = directory / f".{CHANGE_FILE}.tmp"
    scratch.write_text(
        f"# HELP {CHANGE_METRIC} A change of this host's network: the earliest it starts (phase before), when it "
        f"ended (phase after).\n# TYPE {CHANGE_METRIC} gauge\n{CHANGE_METRIC}{{{labels}}} {int(value)}\n",
        encoding="utf-8")
    os.chmod(scratch, 0o644)
    os.replace(scratch, directory / CHANGE_FILE)


def notice_is_served(ctx, change_id):
    """True while this host's node_exporter serves the notice. A file nobody scrapes tells nobody."""
    return any(line.startswith(CHANGE_METRIC + "{") and f'change_id="{change_id}"' in line and 'phase="before"' in line
               for line in ctx.scrape().splitlines())


def raise_notice(ctx, change_id, earliest):
    """Raise the alert HostNetworkChange, phase before. Stop when this host cannot be heard."""
    try:
        announce(ctx, change_id, "before", earliest)
    except OSError as error:
        raise Stop("failed", f"the notice could not be written ({error}); no network change without it") from error
    if not notice_is_served(ctx, change_id):
        (ctx.paths.textfile_dir / CHANGE_FILE).unlink(missing_ok=True)
        raise Stop("failed", "the notice is not served by this host's node_exporter; no network change without it")
    ctx.log(f"NOTICE {change_id}: alert HostNetworkChange, phase before")


def report_change(ctx, change_id, outcome):
    """Raise the alert HostNetworkChange, phase after. It undoes nothing when it cannot: the change is over."""
    try:
        announce(ctx, change_id, "after", ctx.now(), outcome)
        ctx.log(f"REPORT {change_id}: alert HostNetworkChange, phase after, {outcome}")
    except OSError as error:
        ctx.log(f"REPORT {change_id}: {outcome}, but the alert could not be raised: {error}")


def announced_change(ctx):
    """The change id that the metric still announces (phase before), or None."""
    try:
        text = (ctx.paths.textfile_dir / CHANGE_FILE).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    found = re.search(rf'(?m)^{CHANGE_METRIC}\{{change_id="([^"]+)",phase="before"\}}', text)
    return found and found[1]


def end_notice(ctx, state, applied):
    """No announced change will run any more: say how it ended, and let the notice end. The metric is asked, because its alert
    has no end of its own, and a run can have been cut off between the record of what it did and its report."""
    if state.pop("notice", None) is not None:
        write_json(ctx.paths.state, state)
    change = announced_change(ctx)
    if change is not None:
        ended_red = [(state.get(name) or {}).get("change_id") for name in ("blocked", "unfinished")]
        report_change(ctx, change, "applied" if change == applied.get("change_id") else "failed" if change in ended_red else "withdrawn")


def half_made(state):
    """Whether a change of the network was begun on this host and is not in the record (`mark_unfinished`). The mark of a damaged
    state.json names no release: nobody knows of a change then."""
    return bool((state.get("unfinished") or {}).get("tag"))


def mark_unfinished(ctx, state, manifest, change, reason):
    """A change of the network is on the host, or a part of it, and not in the record. A run that ends then must leave that said, also
    of a change that loads no table: else a release with the recorded inputs would take it back without a notice, or leave it there,
    and it would be reported as withdrawn."""
    state["unfinished"] = {**{name: manifest[name] for name in ("tag", "sequence", "commit")}, "change_id": change, "reason": reason}
    write_json(ctx.paths.state, state)


# ---- the rule sets -------------------------------------------------------------------------------------------

def read_rules(ctx):
    """Every nftables rule of this host, without the counters. None when it cannot be read."""
    listed = ctx.runner([ctx.tool("nft"), "--stateless", "list", "ruleset"], timeout=60)
    return listed.out if listed.code == 0 else None


def log_rules(ctx, change, when, rules, whole=True):
    if rules is None:
        ctx.log(f"RULE SET {when} {change}: could not be read")
        return
    lines = rules.splitlines()
    ctx.log(f"RULE SET {when} {change}: {len(lines)} lines, sha256 {hashlib.sha256(rules.encode('utf-8')).hexdigest()}")
    for line in lines if whole else ():
        ctx.log(f"{when}| {line}")


def log_rules_moved(ctx, change, before, after):
    """The difference of the two readings, in the journal. Another program's rules can be in it: pve-firewall writes
    its own at any time."""
    if before is None or after is None:
        ctx.log(f"RULE SET DIFFERENCE {change}: unknown, a reading is missing")
        return
    moved = list(difflib.unified_diff(before.splitlines(), after.splitlines(), "before", "after", lineterm="", n=2))
    ctx.log(f"RULE SET DIFFERENCE {change}: {len(moved) if moved else 'none'}{' lines' if moved else ''}")
    for line in moved:
        ctx.log(f"diff| {line}")


# ---- the health check ----------------------------------------------------------------------------------------

def health_once(ctx, config, interfaces_before=None):
    """[(name, ok, detail)]: one reading of the host's health. Read-only."""
    checks = []

    def add(name, ok, detail=""):
        checks.append((name, bool(ok), detail))

    quorum = ctx.runner([ctx.tool("pvecm"), "status"], timeout=READ_TIMEOUT_S)
    add("corosync_quorate", quorum.code == 0 and re.search(r"^Quorate:\s+Yes\s*$", quorum.out, re.MULTILINE),
        f"pvecm status exit {quorum.code}")

    gateway = None
    routes = ctx.runner([ctx.tool("ip"), "-j", "route", "show", "default"], timeout=READ_TIMEOUT_S)
    try:
        gateway = next((row.get("gateway") for row in json.loads(routes.out or "[]") if row.get("gateway")), None)
    except (ValueError, AttributeError):
        gateway = None
    if gateway is None or not re.fullmatch(r"[0-9a-fA-F.:]+", str(gateway)):
        add("default_gateway", False, "no default route with a gateway")
    else:
        ping = ctx.runner([ctx.tool("ping"), "-c", "2", "-W", "2", "-q", gateway], timeout=READ_TIMEOUT_S)
        add("default_gateway", ping.code == 0, f"ping exit {ping.code}")

    for path in config["storage_paths"]:
        mounted = ctx.runner([ctx.tool("mountpoint"), "-q", "--", path], timeout=10)
        answered = ctx.runner([ctx.tool("stat"), "-f", "--", path], timeout=10)
        add(f"storage:{path}", mounted.code == 0 and answered.code == 0,
            f"mountpoint exit {mounted.code}, stat exit {answered.code}")

    add("pveproxy_local", ctx.probe(), "https on 127.0.0.1:8006")

    vmid = config["control_plane_vmid"]
    status = ctx.runner([ctx.tool("qm"), "status", str(vmid)], timeout=READ_TIMEOUT_S)
    add("control_plane_vm", status.code == 0 and status.out.strip() == "status: running",
        f"qm status {vmid}: {status.out.strip() or 'exit ' + str(status.code)}")

    if interfaces_before is not None:
        now = sha256_of(ctx.paths.interfaces)
        add("interfaces_unchanged", now == interfaces_before, f"/etc/network/interfaces sha256 {now}")
    return checks


def load_health_config(paths):
    """health.json, written by the relay_agent_host_pull role once its inputs are set. None = not usable."""
    if not paths.health.is_file():
        return None
    try:
        config = json.loads(paths.health.read_text(encoding="utf-8"))
        vmid, storage = config["control_plane_vmid"], config["storage_paths"]
        usable = (isinstance(vmid, int) and not isinstance(vmid, bool) and 100 <= vmid <= 999999999
                  and isinstance(storage, list) and len(storage) >= 1
                  and all(isinstance(item, str) and ABSOLUTE_PATH.fullmatch(item) for item in storage))
        numbers = {key: int(config.get(key, default)) for key, default in
                   (("settle_s", 20), ("interval_s", 10), ("green_rounds", 3), ("max_rounds", 12))}
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not usable or not (0 <= numbers["settle_s"] <= 120 and 0 <= numbers["interval_s"] <= 60
                          and 1 <= numbers["green_rounds"] <= numbers["max_rounds"] <= 30
                          and numbers["settle_s"] + numbers["max_rounds"] * numbers["interval_s"] <= HEALTH_MAX_S):
        return None
    return {"control_plane_vmid": vmid, "storage_paths": storage, **numbers}


def run_health(ctx, interfaces_before=None, once=False):
    """(green, checks). Green needs `green_rounds` consecutive good readings within `max_rounds`."""
    config = load_health_config(ctx.paths)
    if config is None:
        return False, [("health_config", False, f"{ctx.paths.health} is missing or not usable")]
    if once:
        checks = health_once(ctx, config, interfaces_before)
        return all(ok for _, ok, _ in checks), checks
    ctx.sleep(config["settle_s"])
    streak, checks = 0, []
    for attempt in range(config["max_rounds"]):
        if attempt:
            ctx.sleep(config["interval_s"])
        checks = health_once(ctx, config, interfaces_before)
        streak = streak + 1 if all(ok for _, ok, _ in checks) else 0
        if streak >= config["green_rounds"]:
            return True, checks
    return False, checks


# ---- the run -------------------------------------------------------------------------------------------------

def outer_loaded(ctx):
    """Whether the outer filter is in the kernel, all tables of it. The outer filter role asks the same, in the same way: for every
    table, also after one that is away. What it cannot read has to end this run here, before a timer is armed."""
    loaded = True
    for family, name in OUTER_TABLES:
        listed = ctx.runner([ctx.tool("nft"), "list", "table", family, name], timeout=READ_TIMEOUT_S)
        if listed.code == 1 and "No such file or directory" in listed.err:  # nft's own words. 127: there was no nft
            loaded = False
        elif listed.code != 0:
            raise Stop("failed", f"whether the table {family} {name} is loaded cannot be read (exit {listed.code}): "
                                 f"{listed.err.strip()[:200]}")
    return loaded


def outer_needs_load(ctx):
    """What the outer filter role decides too: a table is not in the kernel, or the file differs."""
    wanted = sha256_of(ctx.paths.repo / OUTER_TABLE_IN_CHECKOUT)
    return not outer_loaded(ctx) or wanted is None or wanted != sha256_of(ctx.paths.outer_installed)


def choose(ctx, release, pattern, applied):
    """The newest release tag that verifies, as its manifest. Stop when there is none."""
    refused = 0
    for sequence, tag in candidates(ctx, release, pattern):
        try:
            manifest = verify(ctx, release, tag, sequence, applied)
        except Refused as reason:
            if isinstance(reason, Unread):
                end_if_damaged(ctx, f"{tag}: {reason}")
            if sequence > applied["sequence"]:
                refused += 1
                ctx.log(f"REFUSED {tag}: {reason}")
            continue
        return manifest, refused
    if refused:
        raise Stop("refused", f"{refused} newer release tag(s), none acceptable")
    raise Stop("current", f"nothing newer than sequence {applied['sequence']}", code=0)


def live_watch(plan):
    """What of the live host the play of this release reads: {vnet, outer_filter_state}."""
    inputs = plan.get("network_inputs")
    vnet = inputs.get("vnet", "") if isinstance(inputs, dict) else ""
    return {"vnet": vnet or "", "outer_filter_state": plan["outer_filter_state"]}


def live_reading(ctx, watch):
    """The live inputs as they are now. None = this release does not read that input."""
    vnet, outer = watch.get("vnet"), watch.get("outer_filter_state")
    reading = {"vnet_bridge": None, "outer_table_loaded": None}
    if isinstance(vnet, str) and INTERFACE_NAME.fullmatch(vnet):
        reading["vnet_bridge"] = (ctx.paths.sys_net / vnet / "bridge").is_dir()
    if outer == "present":
        reading["outer_table_loaded"] = outer_loaded(ctx)
    return reading


def live_sha256(reading):
    return hashlib.sha256(json.dumps(reading, sort_keys=True).encode("utf-8")).hexdigest()


def names_a_release(applied):
    """Whether the record names a release that can be converged again."""
    return isinstance(applied.get("tag"), str) and bool(applied.get("commit")) and applied["sequence"] >= 1


def live_drift(ctx, applied):
    """The live reading when it differs from the one recorded at the last apply, else None."""
    live = applied.get("live")
    if not isinstance(live, dict) or not isinstance(live.get("watch"), dict) or not names_a_release(applied):
        return None
    reading = live_reading(ctx, live["watch"])
    return None if live_sha256(reading) == live.get("sha256") else reading


def live_after(ctx, plan):
    """The live reading for the record, taken AFTER the converge: what the next run compares with is the host as this converge
    left it. A release that wants the outer filter and leaves a host without it is not applied, whatever the converge said: as
    a record that would be the normal state from then on, and no later run would load the tables again."""
    reading = live_reading(ctx, live_watch(plan))
    if plan["outer_filter_state"] == "present" and not reading["outer_table_loaded"]:
        raise Stop("failed", "the converge ended well, and the tables of the outer filter are not in the kernel; nothing is recorded "
                             "as applied; the next run tries again")
    return reading


def flush_files(ctx):
    """What the converge wrote is on the disk before the marks of an unfinished change go and the record says "applied". Of a
    new file a power cut can leave the bare name, and with that record nothing would write the file again before the next
    release. So a flush that fails ends the run before both. A role that writes to another file system flushes that itself."""
    places = [ctx.paths.root / "etc", ctx.paths.root / "usr/local", ctx.paths.state_dir]
    done = ctx.runner([ctx.tool("sync"), "-f", *map(str, places)], timeout=SYNC_TIMEOUT_S)
    if done.code != 0:
        said = ": ".join([f"exit {done.code}", *done.err.strip()[:200].splitlines()[:1]])
        raise Stop("failed", f"the files of this release could not be flushed to the disk ({said}); nothing is recorded as applied; "
                             "the next run tries again")


def record_applied(ctx, manifest, plan, reading, change=None):
    """`change` is the announced change of the network that this converge was, if it was one."""
    record = {
        "sequence": manifest["sequence"], "tag": manifest["tag"], "commit": manifest["commit"],
        "tree": manifest["tree"], "network_sha256": plan["network_sha256"], "applied_at": int(ctx.now()), "change_id": change,
        "live": {"watch": live_watch(plan), "reading": reading, "sha256": live_sha256(reading)},
    }
    for path in (ctx.paths.applied_copy, ctx.paths.applied):  # one after the other: a power cut can reach only one of them
        write_json(path, record)
    ctx.log(f"APPLIED {manifest['tag']} (sequence {manifest['sequence']}, commit {manifest['commit'][:12]})")


def record_other_rules(ctx, plan):
    """The rules of this host that are not the outer table's, as this good release leaves them. The watch compares with that
    reading. When it cannot be taken the older one stays, and the first test on this host says that something moved."""
    if plan["outer_filter_state"] != "present":
        return
    done = ctx.runner([plan["outer_filter_tool_path"], "record"], timeout=60)
    for line in done.out.splitlines():
        ctx.log(f"other rules| {line}")
    if done.code != 0:
        ctx.log(f"no new reading of the host's other rules (exit {done.code}); the last one stays")


def block(ctx, state, manifest, reason):
    change = state.pop("notice")["change_id"]
    state["blocked"] = {"sequence": manifest["sequence"], "commit": manifest["commit"], "reason": reason,
                        "at": int(ctx.now()), "change_id": change}
    state["network_dirty"] = True
    state.pop("loading", None)
    state.pop("unfinished", None)
    write_json(ctx.paths.state, state)
    ctx.log(f"NETWORK STEP FAILED for {manifest['tag']}: {reason}. The dead-man timer, if armed, is left to "
            "fire. This release is not tried again; a newer release tag is needed.")
    report_change(ctx, change, "failed")


def end_if_blocked(ctx, state, one, applied):
    """A release whose network step ended red does not run again. ONE is a newer release, or the record of the applied one: with
    nothing newer that host is not current, also while it looks as recorded (`live_drift`), for its last converge is not through."""
    blocked = state.get("blocked")
    if not blocked or (blocked.get("sequence"), blocked.get("commit")) != (one["sequence"], one.get("commit")):
        return
    end_notice(ctx, state, applied)
    if not blocked.get("rules_logged") and ctx.now() - blocked.get("at", 0) >= UNDONE_AFTER_S:
        # Once: what the host is left with, after whatever the timer undid.
        log_rules(ctx, one["tag"], "left", read_rules(ctx))
        blocked["rules_logged"] = True
        write_json(ctx.paths.state, state)
    raise Stop("blocked", f"{one['tag']} failed its network step ({blocked.get('reason')}); a newer tag is needed")


def stage(ctx, manifest, plan):
    """What a converge needs from outside this host. Always before a timer is armed, and it loads nothing."""
    if plan["stage"] and playbook(ctx, "stage", manifest) != 0:
        raise Stop("failed", "the stage phase failed (packages, or the outer filter's tool); nothing was armed and nothing was "
                             "loaded; the next run tries again")


def network_change(ctx, manifest, plan, state):
    """Steps 7a to 7f of the module text. Returns the result name."""
    paths = ctx.paths
    minutes = max(MIN_NOTICE_MINUTES, plan["notice_minutes"])
    wait_s = ALERT_LEAD_S + minutes * 60
    # Long enough that a timer run always falls between "old enough" and "too old".
    max_age_s = 60 * max(minutes + 30, int(plan.get("notice_max_age_minutes") or DEFAULT_NOTICE_MAX_AGE_MINUTES))
    key = {"sequence": manifest["sequence"], "commit": manifest["commit"], "network_sha256": plan["network_sha256"],
           "live_sha256": live_sha256(live_reading(ctx, live_watch(plan)))}
    notice = state.get("notice") or {}
    age = ctx.now() - notice.get("at", 0) if all(notice.get(k) == v for k, v in key.items()) else None
    if age is None or age < 0 or age > max_age_s:
        change = change_id_of(ctx, manifest)
        raise_notice(ctx, change, ctx.now() + wait_s)
        state["notice"] = {**key, "at": int(ctx.now()), "change_id": change}
        write_json(paths.state, state)
        ctx.log(f"the network change of {manifest['tag']} runs {wait_s} seconds from now or later")
        return "notice_sent"
    change = notice["change_id"]
    if age < wait_s:
        ctx.log(f"waiting: the notice {change} is {int(age)} s old, {wait_s} s are needed")
        return "waiting"
    if not notice_is_served(ctx, change):
        raise Stop("failed", f"the notice {change} is not served by this host's node_exporter any more; no network "
                             "change without it")

    rules_before = read_rules(ctx)
    if rules_before is None:
        raise Stop("failed", "the rule set before the change cannot be read; nothing was changed")
    log_rules(ctx, change, "before", rules_before)
    interfaces_before = sha256_of(paths.interfaces)
    if interfaces_before is None:
        raise Stop("failed", f"{paths.interfaces} cannot be read, and the health check has to say whether the change moved it; "
                             "nothing was changed")
    stage(ctx, manifest, plan)
    tool = plan["outer_filter_tool_path"]
    armed = plan["outer_filter_state"] == "present" and outer_needs_load(ctx)
    if armed:
        if not Path(tool).is_file():
            raise Stop("failed", f"{tool} is not there after the stage phase; nothing was loaded")
        arm = ctx.runner([tool, "deadman", "arm"], timeout=60)
        if arm.code != 0:
            raise Stop("failed", f"the dead-man timer could not be armed (exit {arm.code}): {arm.out.strip()[-300:]}")
        ctx.log("the outer filter dead-man timer is armed")
        # Until the timer is cancelled. A run that finds this was preceded by one that was killed: see `pull`.
        state["loading"] = {name: manifest[name] for name in ("tag", "sequence", "commit")}
        write_json(paths.state, state)
        ctx.log("THE TABLE IS ON TRIAL: no agent VM may start on this host until the second converge is through")
    else:
        mark_unfinished(ctx, state, manifest, change, "it was cut off before its end")

    converged = playbook(ctx, "converge", manifest) == 0
    rules_after = read_rules(ctx)
    log_rules(ctx, change, "after", rules_after)
    log_rules_moved(ctx, change, rules_before, rules_after)
    if not converged:
        block(ctx, state, manifest, "the converge failed")
        return "network_red"
    if rules_after is None:
        block(ctx, state, manifest, "the rule set after the change cannot be read")
        return "network_red"
    green, checks = ctx.health(ctx, interfaces_before)
    for name, ok, detail in checks:
        ctx.log(f"health {'ok ' if ok else 'RED'} {name}: {detail}")
    if not green:
        block(ctx, state, manifest, "health is red: " + ", ".join(name for name, ok, _ in checks if not ok))
        return "network_red"
    if armed:
        cancel = ctx.runner([tool, "deadman", "cancel"], timeout=60)
        if cancel.code != 0:
            block(ctx, state, manifest, f"the dead-man timer could not be cancelled (exit {cancel.code})")
            return "network_red"
        ctx.log("health is green; the dead-man timer is cancelled")
        # Until the end of this function. Without the mark a later run would find the release that is recorded already, with the
        # table in the kernel as recorded, and would call the host current (step 8).
        state.pop("loading")
        mark_unfinished(ctx, state, manifest, change, "its table is loaded, and the converge after the trial is not through")
        # The announced change is under way: its notice also holds for a later run that ends it, while the host stays as it is now.
        # The tables are not asked for once more. The cancel ended well only because they are loaded, and a reading that fails here
        # would leave the old notice: the host with its table on trial would then wait for a second one.
        bridge = live_reading(ctx, {**live_watch(plan), "outer_filter_state": None})
        state["notice"]["live_sha256"] = live_sha256({**bridge, "outer_table_loaded": True})
        write_json(paths.state, state)
        if playbook(ctx, "converge", manifest) != 0:
            raise Stop("failed", "the second converge failed: the table is loaded and not enabled at boot, and the deadline stop "
                                 "does not watch it. No agent VM may start on this host; the next run tries again")
        ctx.log("the trial is over: the table is loaded at every boot and the deadline stop watches it")
    reading = live_after(ctx, plan)
    mark_unfinished(ctx, state, manifest, change, "its files are not known to be on the disk")
    flush_files(ctx)
    record_other_rules(ctx, plan)
    # The record, the marks, the report: a run that is cut off in between leaves a converge too many or a report that the next
    # run makes (`end_notice`). When that run has another change to announce, its notice replaces this one, which then ends
    # without a report of its own: the journal has how it ended.
    record_applied(ctx, manifest, plan, reading, change)
    for name in ("network_dirty", "notice", "blocked", "unfinished"):
        state.pop(name, None)
    write_json(paths.state, state)
    report_change(ctx, change, "applied")
    return "applied"


def pull(ctx):
    paths = ctx.paths
    require_root_owned(paths, paths.public_key, "the pinned release key", "refused_no_key")
    release = load_release_library(paths)
    url, pattern = load_source(ctx, release)
    applied, state = load_applied(ctx), load_state(ctx)
    if state.get("loading"):
        # The table is in the kernel, and the timer that nobody cancelled removes it: this run must not call that applied.
        block(ctx, state, state["loading"], "the run was cut off before the dead-man timer was cancelled")
        return "network_red"
    fetch(ctx, url)
    again = False
    try:
        manifest, _ = choose(ctx, release, pattern, applied)
    except Stop as stop:
        if stop.result == "error":
            raise  # the clone could not be read, which says nothing about an announced change
        # Step 8: nothing newer. Converge the applied release again when the live inputs moved under it, or when an earlier run
        # left something undone.
        if stop.result == "current":
            end_if_blocked(ctx, state, applied, applied)
        drift = live_drift(ctx, applied) if stop.result == "current" else None
        undone = state.get("unfinished") if stop.result == "current" and names_a_release(applied) else None
        if drift is None and not undone:
            if not (stop.result == "refused" and half_made(state)):
                end_notice(ctx, state, applied)
            raise
        why = (f"LIVE INPUTS CHANGED since {applied['tag']} was applied: now {json.dumps(drift, sort_keys=True)}, "
               f"recorded {json.dumps(applied['live'].get('reading'), sort_keys=True)}" if drift is not None else
               f"NOT FINISHED: {undone.get('tag') or 'an earlier run'}, {undone['reason']}")
        try:
            manifest = verify(ctx, release, applied["tag"], applied["sequence"], applied, again=True)
        except Refused as reason:
            if isinstance(reason, Unread):
                end_if_damaged(ctx, f"{applied['tag']}: {reason}")
            raise Stop("refused", f"{why}, and the applied release {applied['tag']} does not verify any more: {reason}") from reason
        again = True
        ctx.log(f"{why}. Converging {applied['tag']} again.")
    end_if_blocked(ctx, state, manifest, applied)
    ctx.log(f"VERIFIED {manifest['tag']}: sequence {manifest['sequence']}, commit {manifest['commit']}")
    checkout(ctx, manifest["commit"])

    (paths.run_dir / "plan.json").unlink(missing_ok=True)
    if playbook(ctx, "plan", manifest) != 0:
        raise Stop("failed", "the plan phase failed")
    plan = read_plan(ctx)
    first = applied.get("network_sha256") is None and plan["network_idle"]
    changed = bool(state.get("network_dirty")) or not (first or applied.get("network_sha256") == plan["network_sha256"])
    if not changed and (half_made(state) or not plan["network_idle"]):
        # The same inputs, another host under them. That is a change of the network for the applied release (step 8) and for a
        # newer one alike: without a timer the outer filter role loads nothing, and nobody would hear of it or look after it.
        # A release that wants nothing of the network leaves a half made change where it is, so that is looked after too.
        changed = (again or bool(state.get("unfinished")) or live_drift(ctx, applied) is not None
                   or (plan["outer_filter_state"] == "present" and outer_needs_load(ctx)))
        if changed and not again:
            ctx.log(f"{manifest['tag']} has the network inputs of {applied.get('tag')}, and this host is not as that one left it: "
                    "its converge is a change of the network")
    if changed:
        return network_change(ctx, manifest, plan, state)
    end_notice(ctx, state, applied)
    rules_before = read_rules(ctx)
    stage(ctx, manifest, plan)
    converged = playbook(ctx, "converge", manifest) == 0
    rules_after = read_rules(ctx)
    moved = rules_before != rules_after
    log_rules(ctx, manifest["tag"], "before", rules_before, whole=moved)
    log_rules(ctx, manifest["tag"], "after", rules_after, whole=moved)
    log_rules_moved(ctx, manifest["tag"], rules_before, rules_after)
    if not converged:
        raise Stop("failed", "the converge failed; the next run tries again")
    reading = live_after(ctx, plan)
    flush_files(ctx)
    if state.pop("unfinished", None):
        write_json(paths.state, state)
    record_other_rules(ctx, plan)
    record_applied(ctx, manifest, plan, reading)
    return "applied"


def guard_state(ctx):
    """0 the SDN guard is not installed, 1 it reports ready, 2 it does not. Also refreshes its own metric."""
    if not ctx.paths.guard_tool.is_file():
        return 0
    return 1 if ctx.runner([str(ctx.paths.guard_tool), "status", "--write-metric"], timeout=120).code == 0 else 2


def orphan_volumes(ctx):
    """The disks of the agent and test VMs on the agents' store that no guest's file names. IT ONLY READS: a disk may be all that
    is left of somebody's work, so deleting one is a person's act. None = this host has no store; [..] = their names."""
    if not ctx.paths.store.is_file():
        return None
    store = read_json(ctx.paths.store)
    # The disks first: a guest that is destroyed meanwhile takes its disks with it before its file goes.
    result = ctx.runner([ctx.tool("lvs"), "--noheadings", "--options", "lv_name", str(store["vg"])])
    if result.code != 0:
        raise OSError(f"lvs ended with {result.code}")
    if not ctx.paths.guests.is_dir():
        raise OSError("the guests' files are not there")
    named = "\n".join(path.read_text(encoding="utf-8", errors="replace")
                      for path in sorted(ctx.paths.guests.glob("*/qemu-server/*.conf")))
    found = []
    for name in result.out.split():
        match = re.fullmatch(r"(?:vm|base)-([0-9]+)-[A-Za-z0-9_.-]+", name)
        if match and store["lower"] <= int(match[1]) <= store["upper"] and not re.search(
                rf"(?<![A-Za-z0-9_.-]){re.escape(name)}(?![A-Za-z0-9_.-])", named):
            found.append(name)
    return sorted(found)


def orphan_count(ctx):
    """For the metric: their number, -1 when it cannot be read, None on a host without the store."""
    try:
        found = orphan_volumes(ctx)
    except (Stop, OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as error:
        ctx.log(f"the disks of the agents' store could not be compared with the guests: {error}")
        return -1
    if found:
        ctx.log("disks of agent or test VMs that no guest names (nothing is deleted): " + " ".join(found))
    return None if found is None else len(found)


def write_metrics(ctx, result):
    paths = ctx.paths
    if not paths.textfile_dir.is_dir():
        return
    try:
        recorded = os.path.lexists(paths.applied) or os.path.lexists(paths.applied_copy)
        sequence = read_applied(paths.applied)["sequence"] if recorded else 0
    except Stop:
        sequence = None  # not known, which is not 0: the series is left out
    try:
        guard = guard_state(ctx)
    except Stop:
        guard = 2
    lines = [] if sequence is None else [
        "# HELP relay_agent_host_pull_applied_sequence Sequence of the last release tag this host applied.",
        "# TYPE relay_agent_host_pull_applied_sequence gauge",
        f"relay_agent_host_pull_applied_sequence {sequence}",
    ]
    lines += [
        "# HELP relay_agent_host_pull_last_result Result of the last run (1 on the result it had).",
        "# TYPE relay_agent_host_pull_last_result gauge",
        *[f'relay_agent_host_pull_last_result{{result="{name}"}} {int(name == result)}' for name in RESULTS],
        "# HELP relay_agent_host_pull_last_run_timestamp_seconds When the last run ended.",
        "# TYPE relay_agent_host_pull_last_run_timestamp_seconds gauge",
        f"relay_agent_host_pull_last_run_timestamp_seconds {int(ctx.now())}",
        "# HELP relay_agent_host_pull_sdn_guard_state 0 not installed, 1 ready, 2 not ready.",
        "# TYPE relay_agent_host_pull_sdn_guard_state gauge",
        f"relay_agent_host_pull_sdn_guard_state {guard}",
    ]
    orphans = orphan_count(ctx)
    if orphans is not None:
        lines += [
            "# HELP relay_agent_host_pull_orphan_volumes Disks of agent or test VMs that no guest names; -1 not read.",
            "# TYPE relay_agent_host_pull_orphan_volumes gauge",
            f"relay_agent_host_pull_orphan_volumes {orphans}",
        ]
    scratch = paths.textfile_dir / ".relay_agent_host_pull.prom.tmp"
    scratch.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(scratch, 0o644)
    os.replace(scratch, paths.textfile_dir / "relay_agent_host_pull.prom")


def cmd_run(ctx):
    import fcntl

    paths = ctx.paths
    if not paths.test and os.geteuid() != 0:
        ctx.log("run as root on the Proxmox host")
        return 2
    paths.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(paths.state_dir / "lock", "w", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            ctx.log("another run holds the lock; nothing done")
            return 0
        result, code = "error", 1
        try:
            result, code = pull(ctx), 0
            if result == "network_red":
                code = 1
        except Stop as stop:
            result, code = stop.result, stop.code
            ctx.log(f"{result}: {stop}")
        finally:
            try:
                write_metrics(ctx, result)
            except OSError as error:
                ctx.log(f"could not write the metrics: {error}")
        ctx.log(f"result {result}, exit {code}")
        return code


def cmd_health(ctx, args):
    if args.interfaces_sha256 is not None and not HEX64.fullmatch(args.interfaces_sha256):
        ctx.log("bad --interfaces-sha256")
        return 2
    try:
        green, checks = run_health(ctx, args.interfaces_sha256, once=args.once)
    except Stop as stop:
        ctx.log(str(stop))
        return 2
    if args.json:
        print(json.dumps({"green": green, "checks": [{"name": n, "ok": ok, "detail": d} for n, ok, d in checks]}))
    else:
        for name, ok, detail in checks:
            print(f"{'ok ' if ok else 'RED'} {name}: {detail}")
    if checks and checks[0][0] == "health_config":
        return 2
    return 0 if green else 1


def cmd_status(ctx):
    paths = ctx.paths
    for path in (paths.applied, paths.state):
        print(f"{path}: {path.read_text(encoding='utf-8').strip() if path.is_file() else 'absent'}")
    return 0


def main(argv=None, ctx=None):
    parser = argparse.ArgumentParser(prog=PROGRAM, description="Converge this Proxmox host from a signed release tag.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run")
    health = sub.add_parser("health")
    health.add_argument("--once", action="store_true", help="one reading, no settle time")
    health.add_argument("--interfaces-sha256", help="also require /etc/network/interfaces to have this hash")
    health.add_argument("--json", action="store_true")
    sub.add_parser("status")
    sub.add_parser("check-tree").add_argument("tree", type=Path)
    args = parser.parse_args(argv)
    if args.command == "check-tree":
        strange = loaded_by_place(names_of(args.tree), socket.gethostname().split(".")[0])
        if strange:
            print(f"this checkout holds files that Ansible loads because of where they lie: {', '.join(strange)}")
        return 1 if strange else 0
    if ctx is None:
        root = os.environ.get("RELAY_AGENT_HOST_PULL_TEST_ROOT", "")
        ctx = Context(Paths(Path(root), True) if root else Paths())
    if args.command == "run":
        return cmd_run(ctx)
    if args.command == "health":
        return cmd_health(ctx, args)
    return cmd_status(ctx)


if __name__ == "__main__":
    sys.exit(main())
