#!/usr/bin/env python3
"""The in-cluster Jobs of the Relay agent VM provider (relay#1051; docs/runbooks/relay-agent-jobs.md).

    python3 relay_agent_vm_job.py build   --config /config/jobs.json   # build VM -> template -> ConfigMap
    python3 relay_agent_vm_job.py probe   --config /config/jobs.json   # R0: parity and network probe in the test VM
    python3 relay_agent_vm_job.py gate-r1 --config /config/jobs.json   # R1: the six clauses, with the provider's CLI
    python3 relay_agent_vm_job.py notice  --config /config/jobs.json   # 10-minute notice before a network change

Standard library, and relay_agent_host_heat.py beside it. It reaches the build and test VMs through the Proxmox
API and the guest agent, never through SSH and never through a host. Rules it keeps:

  - The Proxmox token is read from a file on a memory-backed file system, again for every request. It is never
    an argument, an environment variable, a log field or a ConfigMap value. No option takes the value.
  - The API certificate is verified against the CA file of the configuration. There is no insecure mode.
  - A VMID outside the set the configuration names is refused before anything is sent.
  - Every unset (null) input refuses the run before the first request: exit 2.
  - One JSON object per line on stdout. A line holds this script's own words, codes, counts and digests; never a
    response body and never a command's output, but the gate's log, which has every line of the provider's CLI.
  - Cluster objects are written with `kubectl replace` on ConfigMaps that already exist (Flux creates them once,
    empty), so the Role needs no `create`. A heat stop is added with `kubectl patch`, so that no other is lost.
  - No VM is started on a host that is hot, whose fans are high, or whose temperatures cannot be read, nor on any host
    but the one the operator set limits for, and none keeps running past those limits (relay_agent_host_heat.py;
    HeatWatch below). A stop is final: every later run refuses until a reviewed commit names it in `heat.acknowledged`.
  - A VM that runs is watched. The run that drives it holds its lease (Lease below); when that run is gone, the next
    scheduled one takes the build VM over, and powers the test VM off. The test VM is also powered off when its run
    ends, whatever the verdict. The gate's VMs have no lease: when its pod dies, the host itself stops them at their
    deadline, and the next run of the gate removes them.
  - A build VM becomes a template only after its guest said, while it was up, that the image is whole. Off without that
    word is not finished. What the build needed and the image must not have, the relay release's disk above all, is
    taken off first and read back.

Exit status: 0 done; 1 the substrate, the guest or a check failed; 2 refused before any request (usage,
configuration, token source, a VMID outside the set).

The build, R0 and the gate R1 have run with it on the estate: the first template on 29 December 2026, R1 passed on the 30th.
What is marked "(verify)" below was read from the public 9.2 schema or from the relay provider's README; nobody has gone
through these marks with the records of those runs yet.
"""
from __future__ import annotations

import argparse
import base64
import calendar
import datetime
import hashlib
import http.client
import ipaddress
import json
import os
import re
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid

import relay_agent_host_heat as host_heat

API_BASE = "/api2/json"
# `agent/file-write` bounds `content` at 61440 characters (relay provider README, "Other findings from the
# schema"): 46080 bytes as base64. One part stays below that. (verify)
MAX_WRITE_BYTES = 40960
MAX_TARGETS = 800
MAX_RESPONSE_BYTES = 24 * 1024 * 1024
# A ConfigMap is bounded at 1 MiB in all; a stored report stays well below.
MAX_STORED_BYTES = 768 * 1024
TOKEN = re.compile(r"^[A-Za-z0-9._-]{1,64}@[A-Za-z0-9._-]{1,32}![A-Za-z0-9._-]{1,64}=[A-Za-z0-9-]{8,128}$")
COMMIT = re.compile(r"^[0-9a-f]{40}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,62}$")
NODE = re.compile(r"^[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$")
POOL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SEED_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# The state of Ubuntu's archives that a build brings the packages to (`image.apt_snapshot` of site.yaml), or that there is none.
NO_SNAPSHOT = "none"
APT_SNAPSHOT = re.compile(r"^(?:none|[0-9]{8}T[0-9]{6}Z)$")
GUEST_PATH = re.compile(r"^/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+$")
RUN_ID = re.compile(r"^[a-z0-9][a-z0-9.-]{0,62}$")
SUMMARY = re.compile(r"^[A-Za-z0-9 .:,_()/-]{1,200}$")
ZERO_FAILED = re.compile(r", 0 failed$")
MEMORY_FILESYSTEMS = ("tmpfs", "ramfs")
UNSET_RUN_ID = "unset"
IMAGE_DIGEST_LINE = "relay-image-digest="
SOURCE_COMMIT_LINE = "relay-image-source-commit="
RELAY_COMMIT_LINE = "relay-image-relay-commit="
# What the host's own timer says of itself (role relay_agent_vm_deadline_stop), and how old its last run may be: the same
# ten minutes after which RelayAgentVmDeadlineStopNotRunning fires (relay-agent-vm-guard-rules.yaml).
DEADLINE_STOP = "relay_agent_vm_deadline_stop_"
DEADLINE_STOP_SECONDS = 600
DEADLINE_STOP_SERIES = ("last_run_timestamp_seconds", "run_ok", "dry_run", "guard_mode")
DEADLINE_STOP_ARMED = 2.0  # of `guard_mode`: off, report, armed
DRILL_LINE = "relay-outer-drill="  # the word relay-agent-outer-filter watch looks for (Outer.drill)
# The network rows with targets that the host's outer table has to drop, and how long such an attempt may wait. A connection
# that nobody answers sends its first packet again after one second (RFC 6298, 2.1), and in the probe's own five seconds five
# times in all: then one target can stand for four that never reached the table. Given up before that, an attempt is ONE
# packet, and `outer.counted` is a number that must come out exactly (Outer.short). The other rows keep the probe's time.
DENIED_ROWS = ("network.hard-deny", "network.dns-gateway", "network.openbao-nodeport-refused")
ONE_PACKET_MS = 500
# How often the network rows are asked for again (Outer.rounds), and the probe's exit code for "no row failed, one did not run".
ASK_AGAIN, ROW_NOT_RUN = 2, 2
BUILD_STATE_LINE = "relay-build-state="
# The host has not applied the release that names this run of the probe yet (Outer.release).
EARLIER_RELEASE = "host_release_not_applied"
# A VM that the applier has not made yet, or not of these inputs yet, and that release.
NOT_THERE_YET = ("vm_not_there", "vm_not_in_pool", "marker_missing", EARLIER_RELEASE)
BUILD_RESULT_KEYS = {
    "version", "state", "step", "source_commit", "relay_commit", "inputs_sha256", "manifest_sha256", "role_rc",
    "image_check_rc", "image_check_summary", "tools_parity_rc", "tools_parity_summary", "cache_disk",
    "started_at", "finished_at", "failed_task", "failed_checks", "apt_snapshot",
}


class Refusal(Exception):
    """Refused before any request: exit 2."""

    def __init__(self, code, **detail):
        super().__init__(code)
        self.code, self.detail = code, detail


class Failure(Exception):
    """The substrate, the guest or a check failed: exit 1."""

    def __init__(self, code, **detail):
        super().__init__(code)
        self.code, self.detail = code, detail


class Terminated(BaseException):
    """The pod is being ended. No Exception: nothing that catches a failure and tries again may swallow it."""

    code = "terminated"


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}, sort_keys=True), flush=True)


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- configuration -----------------------------------------------------------------------------------------


def _nulls(value, path=""):
    """Every path of a null. A null is "not chosen yet": the run refuses and names it."""
    if value is None:
        return [path or "."]
    if isinstance(value, dict):
        return [p for k, v in sorted(value.items()) for p in _nulls(v, f"{path}.{k}" if path else str(k))]
    if isinstance(value, list):
        return [p for i, v in enumerate(value) for p in _nulls(v, f"{path}[{i}]")]
    return []


def load_json(path, code):
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_STORED_BYTES + 1)
    except OSError:
        raise Refusal(f"{code}_unreadable") from None
    if len(raw) > MAX_STORED_BYTES:
        raise Refusal(f"{code}_invalid")
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise Refusal(f"{code}_invalid") from None


def _need(section, key, kind, where, pattern=None):
    value = section.get(key)
    ok = isinstance(value, kind) and not isinstance(value, bool)
    if ok and pattern is not None:
        ok = bool(pattern.match(value))
    if ok and kind in (int, float, (int, float)):
        ok = value > 0
    if not ok:
        raise Refusal("config_invalid", path=f"{where}.{key}")
    return value


def load_config(path, command):
    """The sections one command needs, with no null in them. Other sections may still be unset."""
    config = load_json(path, "config")
    if not isinstance(config, dict) or config.get("version") != 1:
        raise Refusal("config_invalid", path="version")
    sections = {
        "build": ("kubernetes", "terraform", "proxmox", "heat", "build", "outer"),
        "probe": ("kubernetes", "terraform", "proxmox", "heat", "relay", "probe", "outer", "notice"),
        "gate-r1": ("kubernetes", "terraform", "proxmox", "heat", "build", "probe", "gate", "outer", "notice"),
        "notice": ("kubernetes", "notice"),
    }[command]
    missing = [name for name in sections if not isinstance(config.get(name), dict)]
    if missing:
        raise Refusal("config_invalid", path=missing[0])
    unset = [p for name in sections for p in _nulls(config[name], name)]
    if unset:
        raise Refusal("config_incomplete", unset=unset)
    _need(config["kubernetes"], "namespace", str, "kubernetes", NAME)
    if command != "notice":
        _need(config["proxmox"], "ca_file", str, "proxmox")
        _need(config["heat"], "prometheus_url", str, "heat")
        _need(config["heat"], "configmap", str, "heat", NAME)
        _need(config["heat"], "watch_configmap", str, "heat", NAME)
        numbers(config["heat"], "heat", "watch_seconds", "wait_start_seconds", "power_off_seconds", "poll_seconds")
        try:
            host_heat.open_stops({}, config["heat"].get("acknowledged"))
        except ValueError:
            raise Refusal("config_invalid", path="heat.acknowledged") from None
    return config


SITE_VARS = {
    # what the script calls it: (Terraform object, variable of that object's spec.vars)
    "origin": ("template", "pve_endpoint"),
    "node": ("template", "node_name"),
    "pool": ("template", "build_pool_id"),
    "build_vmid": ("template", "template_vmid"),
    "image_url": ("template", "image_url"),
    "image_sha256": ("template", "image_sha256"),
    "source_commit": ("template", "source_commit"),
    "seed_version": ("template", "seed_version"),
    "apt_snapshot": ("template", "apt_snapshot"),
    "protection": ("template", "protection"),
    "test_vmid": ("pool", "test_vm_id"),
}
# What an object says that has no such variable: it is from before there was one. The Jobs and the Terraform objects are applied by two
# units of Flux, so for a while the program can be newer than the object. A variable that is there and empty refuses the run as any other.
SITE_BEFORE = {"apt_snapshot": NO_SNAPSHOT}


NO_OBJECT = "terraform_not_there"


def terraform_object(row, where="terraform"):
    """One Terraform object, or None when there is none of that name. Every other end of the reading is a failure: with
    `--ignore-not-found` kubectl ends 0 and prints nothing for an object that is not there, and for nothing else."""
    if not isinstance(row, dict) or not all(isinstance(row.get(k), str) and NAME.match(row[k])
                                            for k in ("namespace", "name")):
        raise Refusal("config_invalid", path=where)
    code, out = kubectl(["--namespace", row["namespace"], "get", "terraforms.infra.contrib.fluxcd.io",
                         row["name"], "--ignore-not-found", "-o", "json"])
    if code != 0:
        raise Failure("terraform_read_failed", name=row["name"])
    if not out.strip():
        return None
    try:
        document = json.loads(out.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise Failure("terraform_read_failed", name=row["name"]) from None
    if not isinstance(document, dict) or not isinstance(document.get("spec") or {}, dict) \
            or not isinstance(document.get("status") or {}, dict):
        raise Failure("terraform_read_failed", name=row["name"])
    return document


def site_values(config, *wanted):
    """The site's values, read from the Terraform objects the applier applies: one source, no copy here.

    A value that is empty or still the committed placeholder refuses the run before any request to Proxmox. An object that
    is not there is `terraform_not_there`: the unit of the Jobs runs before the one of the VM objects.
    """
    objects, out, unset = {}, {}, []
    for key in wanted:
        which, variable = SITE_VARS[key]
        if which not in objects:
            document = terraform_object(config["terraform"].get(which))
            if document is None:
                raise Failure(NO_OBJECT, name=config["terraform"][which]["name"])
            rows = (document.get("spec") or {}).get("vars")
            objects[which] = {row.get("name"): row.get("value") for row in rows or [] if isinstance(row, dict)}
        value = objects[which].get(variable, SITE_BEFORE.get(key))
        if value is None or isinstance(value, bool) or str(value).strip() in ("", "UNSET"):
            unset.append(f"{config['terraform'][which]['name']}.{variable}")
            continue
        out[key] = str(value).strip()
    if unset:
        raise Refusal("site_unset", unset=unset)
    for key in ("build_vmid", "test_vmid"):
        if key in out:
            if not re.match(r"^[1-9][0-9]{2,8}$", out[key]):
                raise Refusal("site_invalid", variable=SITE_VARS[key][1])
            out[key] = int(out[key])
    for key, pattern in (("node", NODE), ("pool", POOL), ("image_sha256", SHA256), ("source_commit", COMMIT),
                         ("seed_version", SEED_VERSION), ("apt_snapshot", APT_SNAPSHOT),
                         ("protection", re.compile(r"^(?:true|false)$"))):
        if key in out and not pattern.match(out[key]):
            raise Refusal("site_invalid", variable=SITE_VARS[key][1])
    if "node" in out and out["node"] not in host_heat.NODES:
        raise Refusal("node_without_heat_limits", node=out["node"])
    return out


def run_id(config):
    """The run's own id, from site.yaml `runs`. `unset` is what the committed manifests carry."""
    value = os.environ.get("RELAY_AGENT_JOB_RUN_ID", config.get("run_id") or "")
    if value == UNSET_RUN_ID or not RUN_ID.match(value):
        raise Refusal("run_id_unset")
    return value


# --- the token -----------------------------------------------------------------------------------------------


def filesystem_of(path):
    """The file system type a path is on, from /proc/self/mountinfo; None when it cannot be told."""
    try:
        real = os.path.realpath(path)
        with open("/proc/self/mountinfo", encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return None
    best, kind = "", None
    for line in lines:
        left, _, right = line.partition(" - ")
        fields = left.split()
        if len(fields) < 5 or not right:
            continue
        point = fields[4].replace("\\040", " ")
        inside = real == point or real.startswith(point.rstrip("/") + "/")
        if inside and len(point) >= len(best):
            best, kind = point, right.split()[0]
    return kind


def assert_memory_backed(path):
    if not isinstance(path, str) or not os.path.isabs(path) or os.path.normpath(path) != path:
        raise Refusal("token_path_invalid")
    kind = filesystem_of(path)
    if kind is None:
        raise Refusal("token_path_unreadable")
    if kind not in MEMORY_FILESYSTEMS:
        raise Refusal("token_path_not_memory_backed")


def read_token(path):
    """Read for every request, so a rotated file is used by the next one."""
    try:
        with open(path, encoding="ascii") as handle:
            value = handle.read(512)
    except (OSError, UnicodeDecodeError):
        raise Failure("token_unavailable") from None
    value = value[:-1] if value.endswith("\n") else value
    if not TOKEN.match(value):
        raise Failure("token_unavailable")
    return value


# --- the Proxmox API client --------------------------------------------------------------------------------


class ApiStatus(Failure):
    def __init__(self, status):
        code = {401: "unauthorized", 403: "forbidden"}.get(status, "api_status")
        super().__init__(code, status=status)
        self.status = status


class Pve:
    """One fixed origin, one pinned CA, a fresh direct connection per request, no proxy, no redirect."""

    def __init__(self, origin, ca_file, token_file, node, vmids, timeout=60.0):
        try:
            parsed = urllib.parse.urlsplit(origin)
            port = parsed.port
        except ValueError:  # half an IPv6 address, or a port that is none
            raise Refusal("config_invalid", path="proxmox.origin") from None
        if parsed.scheme != "https" or not parsed.hostname or parsed.path not in ("", "/") or parsed.query:
            raise Refusal("config_invalid", path="proxmox.origin")
        if parsed.username or parsed.password or parsed.fragment:
            raise Refusal("config_invalid", path="proxmox.origin")
        self.host, self.port = parsed.hostname, port or 8006
        try:
            self.context = ssl.create_default_context(cafile=ca_file)
        except (OSError, ssl.SSLError):
            raise Refusal("ca_file_invalid") from None
        self.context.check_hostname = True
        self.context.verify_mode = ssl.CERT_REQUIRED
        # Python 3.13 also wants a key usage in the CA certificate and an Authority Key Identifier in the server's,
        # which Proxmox's own CA does not write. The chain, the name and the dates are checked all the same.
        self.context.verify_flags &= ~ssl.VERIFY_X509_STRICT
        assert_memory_backed(token_file)
        self.token_file, self.node, self.vmids, self.timeout = token_file, node, frozenset(vmids), timeout
        self.calls = 0

    def vm(self, vmid, suffix):
        """The path of a VM, refused unless the configuration names the VMID."""
        if isinstance(vmid, bool) or not isinstance(vmid, int) or vmid not in self.vmids:
            raise Refusal("vmid_outside_set")
        return f"/nodes/{self.node}/qemu/{vmid}/{suffix}"

    def request(self, method, path, params=None, timeout=None):
        token = read_token(self.token_file)
        body = None
        target = API_BASE + path
        headers = {"Authorization": "PVEAPIToken=" + token, "Accept": "application/json",
                   "User-Agent": "relay-agent-vm-job/1"}
        if params:
            encoded = urllib.parse.urlencode(params)
            if method in ("GET", "DELETE"):
                target += "?" + encoded
            else:
                body = encoded.encode("ascii")
                headers["Content-Type"] = "application/x-www-form-urlencoded"
        self.calls += 1
        connection = http.client.HTTPSConnection(self.host, self.port, context=self.context,
                                                 timeout=timeout or self.timeout)
        try:
            connection.request(method, target, body=body, headers=headers)
            response = connection.getresponse()
            status = response.status
            raw = response.read(MAX_RESPONSE_BYTES + 1) if 200 <= status < 300 else b""
        except (OSError, http.client.HTTPException):
            # Covers a refused connection, a timeout and a certificate that does not verify.
            raise Failure("transport") from None
        finally:
            connection.close()
        if not 200 <= status < 300:
            raise ApiStatus(status)  # the body of a refusal is the API's text: dropped unread
        if len(raw) > MAX_RESPONSE_BYTES:
            raise Failure("response_invalid")
        try:
            document = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise Failure("response_invalid") from None
        if not isinstance(document, dict) or "data" not in document:
            raise Failure("response_invalid")
        return document["data"]

    def task(self, upid, clock, what, patient=False):
        """Waits for a task the API started. `None` is an endpoint that answered without one. `patient`: an API that does not
        say for a moment how the task stands is asked again."""
        if upid is None:
            return
        if not isinstance(upid, str) or not upid.startswith("UPID:") or len(upid) > 512:
            raise Failure("response_invalid")
        path = f"/nodes/{self.node}/tasks/{urllib.parse.quote(upid, safe='')}/status"

        def ask():
            return self.request("GET", path)

        while True:
            status = patiently(clock, what, ask, busy=True) if patient else ask()
            if isinstance(status, dict) and status.get("status") == "stopped":
                if status.get("exitstatus") != "OK":
                    raise Failure("task_failed", task=what)
                return
            clock.wait(what)


class Clock:
    """One deadline for the whole run."""

    def __init__(self, deadline_seconds, poll_seconds):
        self.end = time.monotonic() + float(deadline_seconds)
        self.poll = float(poll_seconds)
        self.look = None  # HeatWatch.look while a VM runs, or Lease.renew: every wait of the run asks it

    def wait(self, what):
        if self.look is not None:
            self.look()
        if time.monotonic() + self.poll > self.end:
            raise Failure("timeout", waiting_for=what)
        time.sleep(self.poll)


def numbers(section, where, *keys):
    return [_need(section, key, (int, float), where) for key in keys]


# --- guest access --------------------------------------------------------------------------------------------


def pool_members(pve, pool):
    """The VMs of the pool."""
    # PVE 8.1+ lists one pool with `GET /pools?poolid=`; the per-pool path is deprecated. (verify)
    pools = pve.request("GET", "/pools", {"poolid": pool, "type": "qemu"})
    members = []
    if isinstance(pools, list):
        for entry in pools:
            if isinstance(entry, dict) and entry.get("poolid") == pool and isinstance(entry.get("members"), list):
                members.extend(m for m in entry["members"] if isinstance(m, dict) and m.get("type") == "qemu")
    return members


def identify(pve, pool, vmid, marker, emit_as):
    """The VM is the one the configuration means: in the build pool, with its marker. Read first.

    The marker is one word of the description, written by the OpenTofu module that made the VM:
    `relay-image-inputs=<hex>` on the build VM (kubernetes/infra/relay-agent-template) and
    `relay-image-digest=<hex>` on the test VM (kubernetes/infra/relay-agent-pool).
    """
    if not any(m.get("vmid") == vmid and m.get("node") == pve.node for m in pool_members(pve, pool)):
        raise Failure("vm_not_in_pool")
    vm_config = pve.request("GET", pve.vm(vmid, "config"))
    if not isinstance(vm_config, dict):
        raise Failure("response_invalid")
    description = vm_config.get("description")
    words = description.split() if isinstance(description, str) else []
    if words.count(marker) != 1:
        raise Failure("marker_missing")
    emit(emit_as, vmid_role=emit_as, pool_checked=True, marker_checked=True)
    return vm_config


def power_state(pve, vmid):
    status = pve.request("GET", pve.vm(vmid, "status/current"))
    if not isinstance(status, dict) or status.get("status") not in ("running", "stopped"):
        raise Failure("response_invalid")
    return status["status"]


def wait_agent(pve, vmid, clock):
    """`agent/ping` answers once the guest agent is up. A 5xx is "not up yet"; a refusal keeps its code."""
    while True:
        try:
            pve.request("POST", pve.vm(vmid, "agent/ping"))
            return
        except ApiStatus as error:
            if error.status < 500:
                raise
        if power_state(pve, vmid) == "stopped":
            raise Failure("vm_powered_off")
        clock.wait("guest_agent")


def read_guest_json(pve, vmid, path):
    """A JSON file of the guest, or None while it is not there or not whole. Guest-written data."""
    try:
        answer = pve.request("GET", pve.vm(vmid, "agent/file-read"), {"file": path})
    except ApiStatus as error:
        if error.status < 500:
            raise
        return None
    if not isinstance(answer, dict) or not isinstance(answer.get("content"), str) or answer.get("truncated"):
        return None
    try:
        value = json.loads(answer["content"])
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def write_guest(pve, vmid, path, payload):
    if not GUEST_PATH.match(path) or not 0 < len(payload) <= MAX_WRITE_BYTES:
        raise Failure("guest_write_invalid")
    # encode=0: `content` is base64 already and the guest gets the decoded bytes. (verify)
    pve.request("POST", pve.vm(vmid, "agent/file-write"),
                {"file": path, "content": base64.b64encode(payload).decode("ascii"), "encode": 0})


# --- commands, and the end of the pod ------------------------------------------------------------------------


def end_of_pod():
    """Raises it, but not where it is handled already: what ends the VM and gives the lease back is at work there, and is not disturbed."""
    handled = sys.exc_info()[1]
    while handled is not None:
        if isinstance(handled, Terminated):
            return
        handled = handled.__context__
    raise Terminated


class Undisturbed:
    """A block in which the end of the pod is only noted; it is raised behind the block. Python's own code for commands cannot be left at
    every place: right after it has taken its lock for a command, nobody would give that lock back, and the next wait for the command
    would have no end. And a command that is left while it is being made goes on, and nobody knows it."""

    def __init__(self):
        self.depth, self.due = 0, False

    def __enter__(self):
        self.depth += 1

    def __exit__(self, *_):
        self.depth -= 1
        if self.due and not self.depth:
            end_of_pod()

    def pause(self, act):
        """A place inside the block at which the end of the pod is raised, also while `act` runs."""
        depth = self.depth
        try:
            try:
                self.depth = 0
                if self.due:
                    end_of_pod()
                act()
            finally:
                self.depth = depth
        finally:
            # Again, because the end may be raised right before the line above. Here it is handled already and not raised once more.
            self.depth = depth


UNDISTURBED = Undisturbed()
CUT_SECONDS = 5  # how long a command that was killed is waited for


class NotDone(Exception):
    """A command could not be started, or took too long."""


class Command:
    """What runs a command, one at a time. No command outlives the call that made it."""

    def __init__(self):
        self.child, self.cut_at = None, None  # the command that runs, and when one was last cut short

    def cut(self):
        """Ends the command that runs, so that it asks for nothing more. What it asked for already goes on."""
        with UNDISTURBED:
            if self.child is not None and self.child.poll() is None:
                self.child.kill()
                self.cut_at = time.monotonic()

    def finish(self, argv, seconds, look=None, poll=1.0, stdin=subprocess.DEVNULL, env=None):
        """(exit code, output) of a command that may take so long, else NotDone. Every `poll` seconds `look` is asked, whose errors come
        out as they are, and the end of the pod is raised. `stdin` is a file and no pipe: in Python 3.11 a wait that is begun again does
        not go on with what it had to write."""
        end = time.monotonic() + seconds
        with UNDISTURBED:
            try:
                self.child = subprocess.Popen(argv, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
            except OSError:
                raise NotDone from None
            try:
                while True:
                    try:
                        # With no time left it is asked once more all the same: it may have ended while `look` was at work.
                        stdout, _ = self.child.communicate(timeout=min(poll, max(0.1, end - time.monotonic())))
                        return self.child.returncode, stdout
                    except subprocess.TimeoutExpired:
                        if time.monotonic() >= end:
                            raise NotDone from None
                    except OSError:
                        raise NotDone from None
                    UNDISTURBED.pause(look or (lambda: None))
            except BaseException:
                self.cut()
                try:
                    self.child.wait(CUT_SECONDS)
                except subprocess.TimeoutExpired:
                    pass  # it is killed, and the kernel still holds it: the VMs do not wait for that
                raise
            finally:
                self.child.stdout.close()


def memory_file(content):
    """A file in memory that holds it, for a command to read: most of the Jobs can write no file. When the system refuses one, that is no
    fault of the command, and has a code of its own."""
    try:
        handle = open(os.memfd_create("stdin"), "w+b")
        handle.write(content)
        handle.seek(0)
    except (AttributeError, OSError):  # the first: a system without this call
        raise Failure("memory_file_refused") from None
    return handle


def kubectl(args, stdin=None, timeout=120):
    binary = shutil.which("kubectl")
    if binary is None:
        raise Refusal("kubectl_missing")
    try:
        if stdin is None:
            return Command().finish([binary, *args], timeout)
        with memory_file(stdin) as given:
            return Command().finish([binary, *args], timeout, stdin=given)
    except NotDone:
        raise Failure("kubectl_failed", verb=args[0] if args else "") from None


# A Proxmox API token wherever it appears in a text: `user@realm!id=<secret>`, with or without the
# `PVEAPIToken=` of the Authorization header in front.
TOKEN_SHAPED = re.compile(r"[A-Za-z0-9._-]{1,64}@[A-Za-z0-9._-]{1,32}![A-Za-z0-9._-]{1,64}=[A-Za-z0-9-]{8,128}")
# And what else looks like a credential, above all a token of OpenBao. Its own form is `s.`, `b.` or `r.` and 24 letters and
# digits; a batch token (`b.`) is far longer and may have `-` and `_` too. So a host's name after `node-b.` is none. In a text
# from JSON a line break or a tab is written as `\n`, `\r` or `\t`, and a token that follows it begins after that letter.
CREDENTIAL_SHAPED = re.compile(r"(?:\b|\\[nrt])(?:hv[sbr]\.[A-Za-z0-9_-]{20}|[sbr]\.(?:[A-Za-z0-9]{24}|[A-Za-z0-9_-]{64}))"
                               r"|-----BEGIN [A-Z ]*PRIVATE KEY-----|PVEAPIToken")
SECRET_FILE_KEYS = ("token_file",)


def mounted_secrets(config):
    """What a leak would contain: each token file that the configuration names, and of a Proxmox token its secret part."""
    paths, found = set(), set()

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key in SECRET_FILE_KEYS and isinstance(value, str) and value:
                    paths.add(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(config)
    for path in sorted(paths):
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                value = handle.read(4096).strip()
        except OSError:
            continue
        if len(value) >= 8:
            found.add(value)
            if TOKEN.match(value):
                found.add(value.split("=", 1)[1])
    return found


def holds_secret(text, secrets):
    return bool(CREDENTIAL_SHAPED.search(text) or TOKEN_SHAPED.search(text)) or any(secret in text for secret in secrets)


def refuse_secrets(config, name, data):
    """Nothing this Job stores may carry a credential. A probe report is GUEST-WRITTEN text and is stored verbatim, so it is
    searched. The key is named, the value is not echoed."""
    secrets = mounted_secrets(config)
    for key, value in sorted(data.items()):
        text = str(value)
        if holds_secret(text, secrets):
            raise Failure("stored_value_looks_like_a_secret", name=name, key=key)


def store_configmap(config, name, data, namespace=None, part_of="relay-agent-jobs", labels=None):
    """Replaces the data of a ConfigMap that exists, and its labels: LABELS are the only ones it has beside
    part-of. The values are strings; none is a credential, and refuse_secrets holds that for every caller."""
    refuse_secrets(config, name, data)
    namespace = namespace or config["kubernetes"]["namespace"]
    document = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "labels": {"app.kubernetes.io/part-of": part_of, **(labels or {})},
            # Flux made the empty object once and must not write it back (kustomization.yaml).
            "annotations": {"kustomize.toolkit.fluxcd.io/ssa": "IfNotPresent"},
        },
        "data": {key: str(value) for key, value in sorted(data.items())},
    }
    body = json.dumps(document, sort_keys=True).encode("utf-8")
    if len(body) > MAX_STORED_BYTES:
        raise Failure("configmap_too_large", name=name)
    code, _ = kubectl(["--namespace", namespace, "replace", "-f", "-"], stdin=body)
    if code != 0:
        raise Failure("configmap_write_failed", name=name)
    emit("configmap_written", name=name, keys=sorted(document["data"]))


def read_object(config, name, namespace=None):
    """{"metadata", "data"} of a ConfigMap. One that is not there is a failure, never an empty one."""
    namespace = namespace or config["kubernetes"]["namespace"]
    code, out = kubectl(["--namespace", namespace, "get", "configmap", name, "-o", "json"], timeout=30)
    if code != 0:
        raise Failure("configmap_read_failed", name=name)
    try:
        document = json.loads(out.decode("utf-8"))
        found = {key: document.get(key) or {} for key in ("metadata", "data")}
    except (ValueError, UnicodeDecodeError, AttributeError):
        raise Failure("configmap_read_failed", name=name) from None
    if not all(isinstance(value, dict) for value in found.values()):
        raise Failure("configmap_read_failed", name=name)
    return found


def read_configmap(config, name, namespace=None):
    return read_object(config, name, namespace)["data"]


# What the image is, as two labels of its ConfigMap, which kube-state-metrics exports too: the change notice
# puts them into its report, and scripts/relay_agent_plan_review.py knows from there whether another
# release of the hosts has to be proposed, and whether the template's protection stands in the way.
IMAGE_STATE = "relay-agent-jobs/image-state"  # one of IMAGE_STATES; without it no build was started
IMAGE_STATES = BUILDING, FAILED, TEMPLATE = "building", "failed", "template"  # what this program writes, and all that the notice takes
IMAGE_RELEASE = "relay-agent-jobs/image-release"  # the host release (seed_version) that is said of
# How old it is, as four more, for the alerts (relay-agent-image-rules.yaml): two days, and a word on each. The day of the Ubuntu image
# in it is the age of its kernel, which no build upgrades. The day of the snapshot archive's state is the age of its other packages; an
# image without one has the packages of its Ubuntu image, whenever its build was. The days are written once for each template; every
# run that ends well compares them with the two limits of `build` and says the words. While another build is awaited, runs or has
# failed, all four stay those of the last image.
IMAGE_UBUNTU = "relay-agent-jobs/image-ubuntu"  # the day of the Ubuntu image in the template, 2026-12-13, or `unknown`
IMAGE_AGE = "relay-agent-jobs/image-age"  # fresh | old | unknown
IMAGE_PACKAGES = "relay-agent-jobs/image-packages"  # the day of the state its packages were brought to, or `none`
IMAGE_PACKAGES_AGE = "relay-agent-jobs/image-packages-age"  # fresh | old | unknown | none
# day -> (the word on it, the limit of jobs.json that it goes by)
IMAGE_AGES = {IMAGE_UBUNTU: (IMAGE_AGE, "max_age_days"), IMAGE_PACKAGES: (IMAGE_PACKAGES_AGE, "max_packages_age_days")}
UBUNTU_IMAGE = re.compile(r"https://cloud-images\.ubuntu\.com/releases/[a-z]+/release-([0-9]{8})(?:\.[0-9]+)?/[A-Za-z0-9._-]+\.img")


# That R0 passed, and with what, as a label of its record. R1's gate may not read that record; it reads the label from
# Prometheus. Another run, image, table or probe is another value. Only a verdict that passed has the label.
R0_PASSED = "relay-agent-jobs/r0-passed"
R0_SAMPLE_SECONDS = 180  # how old the sample may be that says so


def r0_mark(run, image_digest, table, probe_sha256):
    return hashlib.sha256("\n".join((run, image_digest, str(table), probe_sha256)).encode("utf-8")).hexdigest()[:40]


def exported(label):
    """The name kube-state-metrics gives a label of an object."""
    return "label_" + re.sub(r"[^a-zA-Z0-9_]", "_", label)


def image_labels(state, release, days=None):
    return {IMAGE_STATE: state, IMAGE_RELEASE: release, **(days or {})}


def image_days(site):
    """WHICH DAYS COUNT: the ones from which the age of an image is counted that was built from these values, as the labels that say
    them. The Ubuntu image's is in the name of the dated directory; the packages' is that of the snapshot archive's state, or `none`.
    What is no date is `unknown`."""
    def day(text, form):
        try:
            return time.strftime("%Y-%m-%d", time.strptime(text, form))
        except (TypeError, ValueError):
            return "unknown"

    found, snapshot = UBUNTU_IMAGE.fullmatch(site["image_url"]), site["apt_snapshot"]
    return {IMAGE_UBUNTU: day(found and found[1], "%Y%m%d"),
            IMAGE_PACKAGES: snapshot if snapshot == NO_SNAPSHOT else day(snapshot, STARTED_FORMAT)}


def image_age(day, max_age_days):
    """The word on what is of that DAY. One that is no day or is still to come is `unknown`, never `fresh`. `none` stays `none`: the
    packages are then those of the Ubuntu image, and the word on that one is the word on them."""
    if day == NO_SNAPSHOT:
        return NO_SNAPSHOT
    try:
        since = time.time() - calendar.timegm(time.strptime(day, "%Y-%m-%d"))
    except (TypeError, ValueError):
        return "unknown"
    return "unknown" if since < 0 else "old" if since > max_age_days * 86400 else "fresh"


def say_age(config, name, limits):
    """Writes those words when one changes. Every run that ends well does it, also one that only waits: a new image that main asks for
    and nobody has built yet makes the image that is there no younger. While no run has said a day there is no word on it either, and the
    run ends well: the alert goes by the state then. A run that has a day and cannot say the word on it ends red, because the alert
    counts the runs that ended well. LIMITS: the days of each limit of IMAGE_AGES."""
    try:
        labels = read_object(config, name)["metadata"].get("labels") or {}
        # Without a day: no image yet, or one of which no run has said it; only the second one is `template`, and the alert comes.
        words = {word: image_age(labels[day], limits[limit]) for day, (word, limit) in IMAGE_AGES.items() if day in labels}
        done = (all(labels.get(key) == word for key, word in words.items())
                or patch_configmap(config, name, {"metadata": {"labels": words}}))
    except Failure:
        done = False
    if not done:
        raise Failure("image_age_not_written", name=name)


def say_image(config, name, state, release, days=None):
    """Written when it is news. It is said about a build and never ends one: the next scheduled run says it again."""
    wanted = image_labels(state, release, days)
    try:
        have = read_object(config, name)["metadata"].get("labels") or {}
        done = (all(have.get(key) == value for key, value in wanted.items())
                or patch_configmap(config, name, {"metadata": {"labels": wanted}}))
    except Failure:
        done = False
    if not done:
        emit("image_state_not_written", state=state)


def patch_configmap(config, name, patch, dry_run=False):
    """A merge patch: it changes its own keys and touches no other. True when the API server took it, or, with
    `dry_run`, when it would have. The values are the driver's own words and numbers."""
    code, _ = kubectl(["--namespace", config["kubernetes"]["namespace"], "patch", "configmap", name,
                       *(["--dry-run=server"] if dry_run else []), "--type", "merge",
                       "--patch", json.dumps(patch, sort_keys=True)], timeout=30)
    return code == 0


# --- who watches a VM ----------------------------------------------------------------------------------------


class Lease:
    """Which run watches a VM: one key per VM in ConfigMap `heat.watch_configmap`, with a holder and a time until which
    it counts. The run renews it while it looks at the heat (the runbook, "Who watches a VM")."""

    def __init__(self, config, vm):
        section = config["heat"]
        self.config, self.name, self.vm = config, section["watch_configmap"], vm
        self.seconds = float(section["watch_seconds"])
        self.holder, self.renewed, self.lost = uuid.uuid4().hex, None, False

    def _read(self):
        """(the object's resourceVersion, whether another run holds the lease now)."""
        held = read_object(self.config, self.name)
        try:
            entry = json.loads(held["data"].get(self.vm) or "{}")
            left = float(entry.get("until", 0)) - time.time()
            # A time further ahead than any lease reaches is a clock that is wrong: it must not lock the VM out.
            other = entry.get("holder") not in (None, self.holder) and 0 < left <= 2 * self.seconds
        except (AttributeError, TypeError, ValueError):
            other = False
        return held["metadata"].get("resourceVersion"), other

    def _write(self, version, value):
        """With the version that was read: of two runs that write at the same moment, one is refused."""
        patch = {"data": {self.vm: value}, "metadata": {"resourceVersion": version}}
        return patch_configmap(self.config, self.name, patch)

    def _mine(self):
        return json.dumps({"holder": self.holder, "until": round(time.time() + self.seconds)}, sort_keys=True)

    def take(self):
        """False when another run watches the VM."""
        for _ in range(3):
            version, other = self._read()
            if other:
                return False
            if self._write(version, self._mine()):
                self.renewed = time.monotonic()
                return True
        raise Failure("configmap_write_failed", name=self.name)

    def renew(self):
        """Three times per lease. A renewal that fails is no reason to stop watching: this run may be the only one. But
        when another run holds the lease, the VM is that run's, and this one ends without touching it (`watch_lost`)."""
        if self.lost:
            raise Failure("watch_lost")
        if self.renewed is None or time.monotonic() - self.renewed < self.seconds / 3:
            return
        self.renewed = time.monotonic()
        try:
            version, self.lost = self._read()
            done = self.lost or self._write(version, self._mine())
        except Failure:
            done = False
        if self.lost:
            raise Failure("watch_lost")
        if not done:
            emit("watch_not_renewed", vm=self.vm)

    def drop(self):
        """The next run need not wait for the lease to end."""
        if self.renewed is None:
            return
        self.renewed = None
        try:
            version, other = self._read()
            if not other:
                self._write(version, None)
        except Failure:
            pass  # it ends by itself


# --- the heat of the host ------------------------------------------------------------------------------------

# A refusal for one of these ends when the host is cooler. Any other (nothing could be read, an open stop) does not.
HOT = frozenset(("host_hot", "fans_high", "host_overheated", "fans_full", "nvme_sensor_hot", "nvme_composite_hot"))
RECORD_UNREADABLE = "record-unreadable"
# A stop that is not complete (the VM is up, or its record is not written) is tried again: 20 rounds of three attempts,
# ten seconds apart, are about a quarter of an hour, longer than a restart of the API server or of a host's API.
STOP_ROUNDS = 20


def power_off(pve, vmid, seconds, poll, look=None):
    """A clean shutdown, and a hard one when the guest has not ended after `seconds` or cannot be asked. Read back.
    `look` is called at every wait: Lease.renew."""
    if power_state(pve, vmid) == "stopped":
        return
    clock = Clock(seconds + 120, poll)
    clock.look = look
    try:
        pve.task(pve.request("POST", pve.vm(vmid, "status/shutdown"), {"timeout": int(seconds), "forceStop": 1}), clock,
                 "shutdown")
    except Failure as failure:
        if failure.code == "watch_lost":
            raise
        if power_state(pve, vmid) != "stopped":
            emit("clean_shutdown_failed", code=failure.code)
            clock = Clock(120, poll)
            clock.look = look
            pve.task(pve.request("POST", pve.vm(vmid, "status/stop")), clock, "stop")
    while power_state(pve, vmid) != "stopped":
        clock.wait("shutdown")


# A VM of these Jobs runs at most this long after the last look of the process that watches its heat, also when the whole
# cluster is gone: the host's own timer (relay-agent-vm-deadline-stop) stops a VM whose deadline is past, after its grace.
UNWATCHED_SECONDS, RENEW_SECONDS = 600, 120
DEADLINE_LINE = '{"v":1,"deadline":"'  # the marker of the relay provider, as far as the host reads it


class Deadline:
    """The deadline in the first line of the VM's description, always a few minutes ahead while somebody watches."""

    def __init__(self, pve, vmid, runs=False):
        """`runs`: the VM is up already, with the deadline of the run that started it."""
        self.pve, self.vmid, self.runs, self.renewed = pve, vmid, runs, None

    def renew(self):
        """The first one is written before the VM starts, and without it nothing starts. A later one that Proxmox does not
        take for a moment is tried at the next look: the old one stands until it is past."""
        if self.renewed is not None and time.monotonic() - self.renewed < RENEW_SECONDS:
            return
        end = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + UNWATCHED_SECONDS))
        try:
            describe(self.pve, self.vmid, lambda text: f'{DEADLINE_LINE}{end}"}}\n{without_deadline(text)}')
        except Failure as failure:
            if self.renewed is None and not self.runs or not passing(failure, True):
                raise
            emit("deadline_not_moved", code=failure.code)
            return
        self.renewed = time.monotonic()


def without_deadline(text):
    first, _, rest = text.partition("\n")
    return rest if first.startswith(DEADLINE_LINE) else text


def describe(pve, vmid, change):
    """Writes the VM's description when `change` makes another one of it."""
    vm_config = pve.request("GET", pve.vm(vmid, "config"))
    text = str((vm_config if isinstance(vm_config, dict) else {}).get("description") or "")
    wanted = change(text)
    if wanted.strip() != text.strip():
        pve.request("PUT", pve.vm(vmid, "config"), {"description": wanted})


class HeatWatch:
    """The heat guard around one VM of one run: may it start, may it go on, and what a stop does.

    EVERY START OF THE THREE JOBS PASSES `may_start`, so it also asks whether the host would hold that VM
    (Outer.unguarded): a start that somebody adds later cannot forget it."""

    def __init__(self, config, node, name, run, vm, stop, neighbour, lease=None):
        """`vm` is the marker word of the VM's description; `stop()` powers the VM off and raises when it did not.
        `neighbour` is a ConfigMap that Flux makes together with the record of the stops. With a `lease`, every look
        renews it."""
        section = config["heat"]
        self.config, self.node, self.job, self.run, self.vm, self.stop = config, node, name, run, vm, stop
        self.configmap, self.lease = section["configmap"], lease
        self.wait_start, self.poll = float(section["wait_start_seconds"]), float(section["poll_seconds"])
        self.asked = None
        self.host, self.unguarded_since = Outer(config, node), None
        self.deadline = None  # a Deadline, from just before the start on
        self.stops = self._stops(neighbour)
        try:
            # A record that cannot be read clears nothing: it counts as a stop that nobody acknowledged.
            opened = (RECORD_UNREADABLE,) if self.stops is None else \
                host_heat.open_stops(self.stops, section["acknowledged"])
            self.guard = host_heat.HeatGuard(section["prometheus_url"], node, opened)
        except ValueError:
            raise Refusal("config_invalid", path="heat") from None

    def _stops(self, neighbour):
        """The recorded stops, or None when the record is missing or cannot be read. Flux makes a deleted record again,
        empty: that one brings a stop of its own (relay_agent_host_heat.lost_record)."""
        for tries_left in (2, 1, 0):
            try:
                record, beside = read_object(self.config, self.configmap), read_object(self.config, neighbour)
                lost = host_heat.lost_record(record["metadata"].get("creationTimestamp"),
                                             beside["metadata"].get("creationTimestamp"))
                return {**record["data"], **({lost: json.dumps({"vm": None})} if lost else {})}
            except (Failure, ValueError) as problem:
                emit("heat_record_unreadable", code=getattr(problem, "code", "no_creation_time"), tries_left=tries_left)
                if tries_left:
                    time.sleep(self.poll)
        return None

    def open_stops(self):
        return list(self.guard.stops)

    def stopped_before(self):
        return host_heat.was_stopped(self.stops or {}, self.vm)

    def refuse_open_stop(self):
        if self.guard.stops:
            raise Failure("heat_start_refused", reasons=[host_heat.OPEN_STOP], stops=self.open_stops())

    def guarded(self):
        """Whether the host's own guards hold now. A fault that stays for `outer.read_seconds` is a refusal; before that it is
        waited out, because one run of the host's timer says 0 when a VM was destroyed while it looked."""
        fault = self.host.unguarded()
        if fault is None:
            self.unguarded_since = None
            return True
        if self.unguarded_since is None:
            self.unguarded_since = time.monotonic()
            emit("waiting_for_the_hosts_guards", reason=fault)
        if time.monotonic() - self.unguarded_since >= self.host.seconds:
            raise Failure("host_guards_refused", reason=fault)
        return False

    def may_start(self, wait=False):
        """Returns when the VM may start now. `wait`: a host that is only hot is asked again, for `wait_start_seconds`."""
        self.refuse_open_stop()
        self.unguarded_since = None
        # No VM whose verdict could not be recorded (it is given to kubectl in memory), and none whose stop could not.
        memory_file(b"").close()
        if not patch_configmap(self.config, self.configmap, {"data": {"heat-test": "never stored"}}, dry_run=True):
            raise Failure("heat_record_not_writable", name=self.configmap)
        clock, said = Clock(self.wait_start, self.poll), None
        if self.lease is not None:
            clock.look = self.lease.renew
        while True:
            decision = self.guard.may_start()
            if decision.go:
                if self.guarded():
                    emit("heat_start_allowed", **decision.fields())
                    return
                if self.lease is not None:
                    self.lease.renew()
                time.sleep(self.poll)
                continue  # and the heat is asked again: both hold at the same moment, or nothing starts
            if not wait or not set(decision.reasons) <= HOT:
                raise Failure("heat_start_refused", **decision.fields())
            if decision.reasons != said:
                emit("waiting_for_a_cooler_host", **decision.fields())
                said = decision.reasons
            try:
                clock.wait("cooler_host")
            except Failure as failure:
                if failure.code != "timeout":
                    raise
                raise Failure("heat_start_refused", **decision.fields()) from None

    def record(self, decision):
        key, text = host_heat.stop_record(decision, self.node, self.job, self.run, self.vm)
        refuse_secrets(self.config, self.configmap, {key: text})
        # One key is added; a stop another Job records at the same moment stays. Numbers and this file's own words.
        if not patch_configmap(self.config, self.configmap, {"data": {key: text}}):
            raise Failure("configmap_write_failed", name=self.configmap)
        emit("heat_stop_recorded", stop=key, **decision.fields())

    def look(self):
        """Asked at every wait while the VM runs; it reads twice a minute. On a no: record, power off, end the run. The
        deadline is not moved while a stop is tried again: then the host ends it."""
        if self.deadline is not None:
            self.deadline.renew()
        for rounds_left in range(STOP_ROUNDS - 1, -1, -1):
            if self.lease is not None:
                self.lease.renew()
            try:
                decision = host_heat.enforce(self.guard, lambda _decision: self.stop(), self.record)
                break
            except (Failure, Refusal) as problem:
                emit("heat_stop_incomplete", code=problem.code, rounds_left=rounds_left)
                if not rounds_left or problem.code == "watch_lost":
                    raise
                time.sleep(self.poll)
        if not decision.go:
            raise Failure("heat_stopped", **decision.fields())

    def look_as_before_a_start(self):
        """For a command that starts more than one VM by itself: nobody can ask right before the next start, so what a start
        needs is asked twice a minute until the command has ended."""
        self.look()
        if self.asked is None or time.monotonic() - self.asked >= host_heat.POLL_SECONDS:
            decision = self.guard.may_start()
            if not decision.go:
                self.look()  # a host that is too hot for a VM that runs is a stop, with its record
                raise Failure("heat_start_refused", **decision.fields())
            self.guarded()
            self.asked = time.monotonic()


def standing_refusal(failure):
    """The reasons of a refused start that end by themselves or were reported by the run that caused them: the host is
    hot, or a recorded stop waits for its commit. Or its guards do not hold, which is the host's to report (the alerts
    RelayAgentVmDeadlineStop* and RelayAgentVmGuardConditionBad). A scheduled run then ends quietly and the next one asks
    again. None for a refusal that somebody has to look at."""
    if failure.code == "host_guards_refused":
        return dict(failure.detail)
    if failure.code != "heat_start_refused":
        return None
    reasons = failure.detail.get("reasons", [])
    if reasons == [host_heat.OPEN_STOP]:
        stops = failure.detail.get("stops", [])
        lost = [stop for stop in stops if stop == RECORD_UNREADABLE or stop.endswith("-record-lost")]
        return None if lost else {"reason": host_heat.OPEN_STOP, "stops": stops}
    return {"reason": "heat", "heat": reasons} if set(reasons) <= HOT else None


# --- build ---------------------------------------------------------------------------------------------------

SEALED = "sealed"  # the last step of the guest's result: the image is whole, and the guest powers itself off next
# The disks an image has: the root disk and the optional cache disk (kubernetes/infra/relay-agent-template). Every other
# drive of the build VM is there for the build alone: the cloud-init drive, and scsi3, the pinned relay release.
IMAGE_DISKS = ("scsi0", "scsi2")
RELEASE_DISK = "scsi3"
DRIVE = re.compile(r"^(?:ide|sata|scsi|virtio|unused)[0-9]+$")
# What a template carries to every clone, and the relay provider reads back before each start (relay repository,
# packages/vm-provider-proxmox/firewall.ts and deploy/vm-provider-cli/README.md, "The configuration file"). Each option is
# stated, because one that is absent counts as neither on nor off. Proxmox checks only the form of the group's name; the
# group is the one of scripts/relay_agent_firewall.py. Nothing enforces any of it while the datacenter firewall is off.
FIREWALL_OPTIONS = {"enable": 1, "policy_in": "DROP", "policy_out": "DROP", "macfilter": 1, "ndp": 0, "radv": 0}
FIREWALL_RULE = {"type": "group", "action": "relay-agent-egress", "enable": 1}
RULE_NOISE = ("pos", "digest", "ipversion", "comment", "log")
STARTED_FORMAT = "%Y%m%dT%H%M%SZ"
START_SECONDS = 120  # longer than Proxmox lets the task of a start be at work: the VM's lock, the cloud-init drive, QEMU (verify)
NAMED_CHECKS = 9  # of the failed checks of a build: eight names and "and N more" (scripts/relay-agent-vm-build-guest.sh)
# How a build ends for good. The VM is powered off and says `failed`; new image inputs make another one.
BUILD_ENDS = frozenset(("result_invalid", "build_failed", "source_commit_mismatch", "check_failed", "seal_failed", "digest_mismatch",
                        "vm_powered_off", "timeout", "apt_snapshot_failed", "apt_snapshot_differs", "no_guest_agent"))
SNAPSHOT_STEP = "apt-snapshot"  # the step of the build program that asks the snapshot archive for the state it was given


def where_it_failed(result):
    """What a failed build says of itself, for the log and the record: the step, the role's task, and the checks that failed. NAMES
    only. The build takes them from the files of its commit; here each has to have the shape of one, or it is left out."""
    def name(value):
        return value if isinstance(value, str) and SUMMARY.match(value) and not CREDENTIAL_SHAPED.search(value) else None

    checks = result.get("failed_checks")
    said = {"step": name(result.get("step")), "task": name(result.get("failed_task")),
            "checks": [one for one in map(name, checks[:NAMED_CHECKS]) if one] if isinstance(checks, list) else None}
    return {key: value for key, value in said.items() if value or key == "step"}


def check_build_result(result, expected_commit, snapshot):
    """The guest's verdict, checked field by field. It is guest-written data: nothing is taken on trust. SNAPSHOT is the state of
    Ubuntu's archives that the site asks for. A build program from before there was one says nothing of it, and used none."""
    if set(result) - BUILD_RESULT_KEYS or result.get("version") != 1:
        raise Failure("result_invalid")
    if result.get("state") != "done":
        if result.get("step") == SNAPSHOT_STEP:  # the archive does not answer, or not for this time; the build used no other one instead
            raise Failure("apt_snapshot_failed", apt_snapshot=snapshot)
        raise Failure("build_failed", **where_it_failed(result))
    for key in ("failed_task", "failed_checks"):  # of a build that did not fail
        if key in result:
            raise Failure("result_invalid", field=key)
    if result.get("source_commit") != expected_commit:
        raise Failure("source_commit_mismatch")
    used = result.get("apt_snapshot", NO_SNAPSHOT)
    if used != snapshot:
        raise Failure("apt_snapshot_differs", wanted=snapshot,
                      used=used if isinstance(used, str) and APT_SNAPSHOT.fullmatch(used) else "invalid")
    for key in ("role_rc", "image_check_rc", "tools_parity_rc"):
        if result.get(key) != 0 or isinstance(result.get(key), bool):
            raise Failure("check_failed", check=key)
    for key in ("image_check_summary", "tools_parity_summary"):
        line = result.get(key)
        if not isinstance(line, str) or not SUMMARY.match(line) or not ZERO_FAILED.search(line):
            raise Failure("check_failed", check=key)
    for key, pattern in (("manifest_sha256", SHA256), ("inputs_sha256", SHA256), ("relay_commit", COMMIT)):
        if not isinstance(result.get(key), str) or not pattern.match(result[key]):
            raise Failure("result_invalid", field=key)
    for key in ("step", "cache_disk", "started_at", "finished_at"):
        if key in result and not (isinstance(result[key], str) and SUMMARY.match(result[key])):
            raise Failure("result_invalid", field=key)
    return result


def with_lines(old, *lines):
    """A description: what was there without this script's own lines, and then `lines`."""
    own = (IMAGE_DIGEST_LINE, SOURCE_COMMIT_LINE, RELAY_COMMIT_LINE, BUILD_STATE_LINE, DEADLINE_LINE)
    kept = [line for line in (old or "").split("\n") if line.strip() and not line.strip().startswith(own)]
    text = "\n".join([*kept, *lines])
    if len(text) > 8192:
        raise Failure("description_too_long")
    return text


def described(vm_config, prefix):
    lines = [line.strip() for line in str(vm_config.get("description") or "").split("\n")]
    found = [line[len(prefix):] for line in lines if line.startswith(prefix)]
    return found[0] if len(found) == 1 else None


def build_state(vm_config):
    """What this script last wrote about the build VM, as (word, rest): a VM is only ever built once, and a run that
    finds it off has to know why.

      ("", "")                          no run ever started it
      started <time>                    it was started for its build
      sealed  <digest>:<relay commit>   the guest reported a whole image: it may be off, and may become a template
      failed  <why>                     the build is over and there is no image

    `description` is one of the attributes the OpenTofu module leaves to this Job (`ignore_changes`).
    """
    if BUILD_STATE_LINE not in str(vm_config.get("description") or ""):
        return "", ""
    word, _, rest = (described(vm_config, BUILD_STATE_LINE) or "").partition(":")
    shapes = {"started": r"[0-9]{8}T[0-9]{6}Z", SEALED: r"[0-9a-f]{64}:[0-9a-f]{40}", "failed": r"[a-z0-9_-]{1,64}"}
    try:
        if word not in shapes or not re.fullmatch(shapes[word], rest):
            raise ValueError
        if word == "started":
            time.strptime(rest, STARTED_FORMAT)  # there is such a day
    except ValueError:
        raise Failure("build_state_unclear") from None
    return word, rest


def mark_build(pve, vmid, vm_config, state):
    """Writes the state, or takes it away (None), into what the description says now. The deadline stays."""
    def change(now):
        rest = without_deadline(now)
        vm_config["description"] = with_lines(rest, *([BUILD_STATE_LINE + state] if state else []))
        return now[:len(now) - len(rest)] + vm_config["description"]

    describe(pve, vmid, change)


def passing(failure, busy):
    """Whether it may be over when the same is asked again."""
    return failure.code == "transport" or busy and isinstance(failure, ApiStatus) and failure.status >= 500


def patiently(clock, what, call, busy=False):
    """An API that does not answer for a moment does not end a build of three hours: it is asked again, for as long as
    the clock and the heat let it. With `busy` also after a 5xx, which a guest agent that is gone answers too."""
    while True:
        try:
            return call()
        except Failure as failure:
            if not passing(failure, busy):
                raise
        clock.wait(what)


def image_inputs_marker(image_sha256, source_commit, seed_version, snapshot):
    """`relay-image-inputs=<hex>` as kubernetes/infra/relay-agent-template computes it:
    sha256(jsonencode({apt_snapshot, image_sha256, seed_version, source_commit})), keys in order, no spaces. Without a state of the
    snapshot archive the first key is not there, so the number of a template from before there was one stays."""
    inputs = {"image_sha256": image_sha256, "seed_version": seed_version, "source_commit": source_commit}
    if snapshot != NO_SNAPSHOT:
        inputs["apt_snapshot"] = snapshot
    document = json.dumps(inputs, sort_keys=True, separators=(",", ":"))
    return "relay-image-inputs=" + hashlib.sha256(document.encode("ascii")).hexdigest()


def published_image_marker(section, where, wait_seconds=0.0, poll_seconds=1.0):
    """`relay-image-digest=<hex>` from the ConfigMap the image build published, mounted as a file.

    The kubelet brings a changed ConfigMap into a running pod, so a Job that started before the image was
    built can wait for it. Without a published image nothing is sent to Proxmox.
    """
    path = _need(section, "image_digest_file", str, where)
    end = time.monotonic() + float(wait_seconds)
    while True:
        digest = published(path)
        if SHA256.match(digest):
            return IMAGE_DIGEST_LINE + digest, digest
        if time.monotonic() + float(poll_seconds) > end:
            raise Refusal("image_not_published")
        time.sleep(float(poll_seconds))


def published(path):
    try:
        with open(path, encoding="ascii") as handle:
            return handle.read(128).strip()
    except (OSError, UnicodeDecodeError):
        return ""


def wait_for_vm(pve, pool, vmid, marker, emit_as, seconds, poll):
    """The VM appears once the applier's plan is approved and applied. Until then: wait, change nothing."""
    clock, said = Clock(seconds, poll), None
    while True:
        try:
            return identify(pve, pool, vmid, marker, emit_as)
        except ApiStatus as error:
            if error.status < 500:
                raise
            reason = "vm_not_there"
        except Failure as failure:
            if failure.code not in NOT_THERE_YET:
                raise
            reason = failure.code
        if reason != said:
            emit("waiting_for_vm", reason=reason)
            said = reason
        try:
            clock.wait("vm")
        except Failure:
            raise Failure(reason) from None


def build(config):
    """One run: the build as far as it is, and then how old the image is that is there."""
    names = [limit for _, limit in IMAGE_AGES.values()]
    limits = dict(zip(names, numbers(config["build"], "build", *names)))
    code = build_or_wait(config)
    say_age(config, config["build"]["configmap"], limits)
    return code


def build_or_wait(config):
    section = config["build"]
    for key in ("result_file", "ack_file"):
        _need(section, key, str, "build", GUEST_PATH)
    configmap = _need(section, "configmap", str, "build", NAME)
    prefix = _need(section, "template_name_prefix", str, "build", NAME)
    _, poll, wait_vm = numbers(section, "build", "deadline_seconds", "poll_seconds", "wait_vm_seconds")
    token_file = _need(section, "token_file", str, "build")
    assert_memory_backed(token_file)
    scheduled = section.get("scheduled") is True
    try:
        site = site_values(config, "origin", "node", "pool", "build_vmid", "image_url", "image_sha256", "source_commit",
                           "seed_version", "apt_snapshot", "protection")
    except Failure as failure:
        if scheduled and failure.code == NO_OBJECT:
            emit("build_waiting", reason=failure.code)
            return 0
        raise
    vmid, commit = site["build_vmid"], site["source_commit"]
    marker = image_inputs_marker(site["image_sha256"], commit, site["seed_version"], site["apt_snapshot"])
    # The template's name is the image reference a site pins: it names the inputs it was built from.
    template_name = f"{prefix}-{marker.split('=')[1][:12]}"
    pve = Pve(site["origin"], config["proxmox"]["ca_file"], token_file, site["node"], {vmid})
    emit("build_started", source_commit=commit, template_name=template_name)

    try:
        vm_config = wait_for_vm(pve, site["pool"], vmid, marker, "build_vm", wait_vm, poll)
    except Failure as failure:
        # Run by a CronJob (`"scheduled": true`): a build VM of THESE inputs that is not there yet is not a
        # failure of this run. Nothing was changed; the next scheduled run looks again.
        if scheduled and failure.code in NOT_THERE_YET:
            emit("build_waiting", reason=failure.code)
            return 0
        raise
    if is_template(vm_config):
        # A repeat after the conversion. The template says what it is; nothing is started or changed.
        digest, relay_commit = described(vm_config, IMAGE_DIGEST_LINE), described(vm_config, RELAY_COMMIT_LINE)
        if (described(vm_config, SOURCE_COMMIT_LINE) != commit or not SHA256.match(digest or "")
                or not COMMIT.match(relay_commit or "") or vm_config.get("name") != template_name):
            raise Failure("template_of_another_build")
        refuse_build_drives(vm_config)
        refuse_other_settings(pve, vmid, vm_config)
        wanted = {"template_vmid": str(vmid), "template_name": template_name, "image_digest": digest,
                  "source_commit": commit, "relay_commit": relay_commit}
        stored = read_object(config, configmap)
        known = all(stored["data"].get(key) == value for key, value in wanted.items())
        # The days of this template, once they are written, stay. Where one is missing it follows from the values that the applier
        # applies: this template was built from those very values, because its marker has the hash of them (`marker` above).
        said = (stored["metadata"].get("labels") or {}) if known else {}
        days = {label: said[label] if said.get(label, "unknown") != "unknown" else day for label, day in image_days(site).items()}
        if not known:
            store_configmap(config, configmap, {**wanted, "build_result": json.dumps({"recovered": True})},
                            labels=image_labels(TEMPLATE, site["seed_version"], days))
        say_image(config, configmap, TEMPLATE, site["seed_version"], days)
        emit("build_done", already_template=True, image_digest=digest)
        return 0

    lease = Lease(config, "build")
    if not lease.take():
        emit("build_waiting", reason="watched_by_another_run")
        return 0
    try:
        return build_under_lease(config, section, site, pve, marker, template_name, lease)
    except Failure as failure:
        waiting = standing_refusal(failure) if scheduled else None
        if waiting is None:
            raise
        emit("build_waiting", **waiting)
        return 0
    finally:
        lease.drop()


def build_under_lease(config, section, site, pve, marker, template_name, lease):
    vmid, commit = site["build_vmid"], site["source_commit"]
    off, poll_off = numbers(config["heat"], "heat", "power_off_seconds", "poll_seconds")
    vm_config = identify(pve, site["pool"], vmid, marker, "build_vm")  # again: another run may have ended just now
    if is_template(vm_config):
        emit("build_waiting", reason="another_run_made_the_template")
        return 0

    def stop():
        power_off(pve, vmid, off, poll_off, lease.renew)

    word, rest = build_state(vm_config)
    if word == "failed":
        # Reported by the run that saw it. It has nothing to run for.
        say_image(config, section["configmap"], FAILED, site["seed_version"])
        stop()
        emit("build_closed", why=rest)
        return 0
    heat = HeatWatch(config, site["node"], "build", template_name, marker, stop, section["configmap"], lease)
    up = power_state(pve, vmid) == "running"
    if not up:
        heat.refuse_open_stop()
        if heat.stopped_before():
            # Its build was cut off, and cloud-init does not run twice. Acknowledged or not, it needs a new build VM:
            # the next release tag (docs/runbooks/relay-agent-jobs.md, "After a heat stop").
            mark_build(pve, vmid, vm_config, "failed:stopped_for_heat")
            raise Failure("build_was_stopped_for_heat")
    result = None
    if up or word != SEALED:
        try:
            result = attend_build(config, section, pve, vmid, vm_config, heat, commit, site["apt_snapshot"], word, rest, up,
                                  lambda: say_image(config, section["configmap"], BUILDING, site["seed_version"]))
        except Failure as failure:
            if failure.code in BUILD_ENDS:
                close_build(pve, vmid, vm_config, failure, stop)
                keep_failure(config, section["configmap"], site["seed_version"], failure)
            raise
    word, rest = build_state(vm_config)
    if word != SEALED:
        raise Failure("build_state_unclear")
    digest, relay_commit = rest.split(":")
    finish_build(pve, vmid, template_name, digest, commit, relay_commit, site["protection"] == "true", lease)
    store_configmap(config, section["configmap"], {
        "template_vmid": vmid, "template_name": template_name, "image_digest": digest, "source_commit": commit,
        "relay_commit": relay_commit,
        "build_result": json.dumps(result if result is not None else {"recovered": True}, sort_keys=True),
    }, labels=image_labels(TEMPLATE, site["seed_version"], image_days(site)))
    emit("build_done", image_digest=digest, api_calls=pve.calls)
    return 0


def close_build(pve, vmid, vm_config, failure, stop):
    """The build is over without an image: the VM says so for good, and is off."""
    # One string: the offline check takes the quoted word for a subcommand of that name, which this driver has not.
    words = [failure.code] + [str(failure.detail[key]) for key in "step check field waiting_for".split()
                              if failure.detail.get(key)]
    state = "failed:" + re.sub(r"[^a-z0-9_-]", "-", "-".join(words).lower())[:64]
    for act in (lambda: patiently(Clock(60, 5), "close", lambda: mark_build(pve, vmid, vm_config, state), busy=True), stop):
        try:
            act()
        except Failure as problem:
            # The next scheduled run finds it off after a start, or running and watches it: neither is an image.
            emit("build_vm_not_closed", code=problem.code)


def keep_failure(config, name, release, failure):
    """Why there is no image, in the image's own record: the log goes with its pod, and the VM with its replacement. The next image
    writes the record whole, without this. It is said about a build and never ends one."""
    said = {"build_failure": json.dumps({"release": release, "code": failure.code, **failure.detail}, sort_keys=True)}
    try:
        refuse_secrets(config, name, said)
        kept = patch_configmap(config, name, {"data": said})
    except (Failure, Refusal):
        kept = False
    if not kept:
        emit("build_failure_not_kept")


def start_taken_back(pve, vmid, vm_config, heat, step, failure):
    """After a failure at `step` of a start: takes the word `started` away when the VM never ran, so that the next run may
    start it. -> whether it did.

    Only these say that it never ran, and the VM must be off as well: the word was not written, the API refused the start
    (4xx), or the task of the start failed. An answer that was lost or a 5xx says nothing: a start is a task of Proxmox,
    which goes on without the run that asked for it, and until it has QEMU up the VM reads `stopped`. Then the VM has to
    be off for as long as a start can take. In every other case, and when that could not be read, the word stays: the next
    run takes over a VM that is up. After a stop for heat it is off too, and has run."""
    lost = step == "start" and passing(failure, busy=True)
    if not (step == "word" or lost or step == "start" and isinstance(failure, ApiStatus) or failure.code == "task_failed"):
        return False
    long = START_SECONDS if lost else 0
    clock, end = Clock(long + 60, heat.poll), time.monotonic() + long
    clock.look = heat.look if lost else heat.lease.renew  # after an answer that was lost it may be up
    try:
        while patiently(clock, "start", lambda: power_state(pve, vmid), busy=True) == "stopped":
            if time.monotonic() >= end:
                clock.look = heat.lease.renew
                patiently(clock, "start", lambda: mark_build(pve, vmid, vm_config, None), busy=True)
                return True
            clock.wait("start")
    except Failure as problem:
        if problem.code != "timeout":  # which would close the build for good
            raise
    return False


def attend_build(config, section, pve, vmid, vm_config, heat, commit, snapshot, word, rest, up, say_it_runs):
    """From a build VM that may start, or that runs already, to one that is sealed and off. The result it reported, or
    None when an earlier run read it.

    A VM IS ONLY TAKEN FOR FINISHED WHEN ITS GUEST SAID SO while it was up (state `done`, step `sealed`, the digest that
    was acknowledged). Off without that is a VM that somebody or something else switched off: `vm_powered_off`.
    """
    deadline, poll = numbers(section, "build", "deadline_seconds", "poll_seconds")
    result_file, passed = section["result_file"], 0.0
    if not up:
        if word == "started":
            raise Failure("vm_powered_off")
        heat.may_start()
    if word == "started":
        passed = max(0.0, time.time() - calendar.timegm(time.strptime(rest, STARTED_FORMAT)))
        emit("build_vm_taken_over", minutes_since_its_start=round(passed / 60))
    # The time a build has is the VM's and not the run's: a run that takes over does not begin again.
    clock = Clock(max(0.0, deadline - passed), poll)
    clock.look = heat.look
    heat.deadline = Deadline(pve, vmid, runs=up)
    if not up:
        heat.deadline.renew()
    step = "word"
    try:
        if word == "":
            # Written before the start: whatever happens next, a VM that ran is not started a second time.
            mark_build(pve, vmid, vm_config, "started:" + time.strftime(STARTED_FORMAT, time.gmtime()))
        if not up:
            step = "start"
            upid = pve.request("POST", pve.vm(vmid, "status/start"))
            step = "task"
            pve.task(upid, clock, "start", patient=True)
            emit("build_vm_started")
    except Failure as failure:
        if not up and start_taken_back(pve, vmid, vm_config, heat, step, failure):
            raise Failure("build_vm_not_started", cause=failure.code) from None
        raise
    heat.look()
    say_it_runs()

    if word == SEALED:
        # Its verdict was read before: it is about to power off. One that stays up was started again, and an image that
        # has run is no image any more.
        clock = Clock(600, poll)
        clock.look = heat.look
        wait_powered_off(pve, vmid, clock)
        return None

    try:
        wait_agent(pve, vmid, clock)
    except Failure as failure:
        if failure.code != "vm_powered_off" or up:
            raise  # `up`: the agent may have answered the run that this one took over from, and nothing keeps that
        # cloud-init installs the agent from Ubuntu's archives, in the state that the site names. When they do not answer or refuse that
        # state there is no agent, the build program finds no git and switches the VM off, and nothing in it can say why.
        raise Failure("no_guest_agent", apt_snapshot=snapshot) from None
    emit("guest_agent_up")

    def verdict(wanted, what):
        while True:
            seen = patiently(clock, what, lambda: read_guest_json(pve, vmid, result_file))
            if seen is not None and wanted(seen):
                return seen
            if patiently(clock, what, lambda: power_state(pve, vmid)) == "stopped":
                raise Failure("vm_powered_off")
            clock.wait(what)

    def sealed(seen):
        if seen.get("state") == "failed":
            raise Failure("seal_failed", **where_it_failed(seen))
        return seen.get("state") == "done" and seen.get("step") == SEALED

    result = check_build_result(verdict(lambda seen: seen.get("state") in ("done", "failed"), "build_result"), commit, snapshot)
    digest = result["manifest_sha256"]
    emit("build_result_accepted", image_digest=digest, image_check=result["image_check_summary"],
         tools_parity=result["tools_parity_summary"])
    if result.get("step") != SEALED:  # sealed already: a run before this one acknowledged it
        ack = json.dumps({"version": 1, "ack": True, "source_commit": commit, "manifest_sha256": digest},
                         sort_keys=True) + "\n"
        patiently(clock, "ack", lambda: write_guest(pve, vmid, section["ack_file"], ack.encode("ascii")))
        emit("ack_written")
        result = check_build_result(verdict(sealed, "seal"), commit, snapshot)
        if result["manifest_sha256"] != digest:
            raise Failure("digest_mismatch")
    # Without this word the VM, which goes off in a moment, is no image.
    state = f"{SEALED}:{digest}:{result['relay_commit']}"
    patiently(clock, "seal", lambda: mark_build(pve, vmid, vm_config, state), busy=True)
    emit("build_sealed", image_digest=digest)
    wait_powered_off(pve, vmid, clock)
    return result


def wait_powered_off(pve, vmid, clock):
    while patiently(clock, "power_off", lambda: power_state(pve, vmid)) != "stopped":
        clock.wait("power_off")
    emit("build_vm_stopped")


def is_template(vm_config):
    return vm_config.get("template") in (1, "1", True)


def build_drives(vm_config):
    """What the build VM has and an image must not: every drive but the image's own, and the cloud-init snippet."""
    return sorted(key for key in vm_config if key == "cicustom" or (DRIVE.match(key) and key not in IMAGE_DISKS))


def refuse_build_drives(vm_config):
    left = build_drives(vm_config)
    if left:
        raise Failure("build_drives_still_attached", drives=left)


def nic_fields(vm_config):
    """The one NIC, `net0`, as its fields in their order. None: another NIC, a second one, or one with a VLAN."""
    if [key for key in vm_config if re.match(r"^net[0-9]+$", key)] != ["net0"]:
        return None
    parts = [part.partition("=") for part in str(vm_config["net0"]).split(",")]
    fields = {name: value for name, _, value in parts}
    if len(fields) != len(parts) or not fields.get("bridge") or "tag" in fields or "trunks" in fields:
        return None
    return fields


def refuse_other_settings(pve, vmid, vm_config):
    """Reads back what a clone takes over and the provider starts nothing without. `reboot: 0`: a guest that reboots is
    off, and only a new start by the provider brings it back."""
    said = {key: str(value) for key, value in FIREWALL_RULE.items()}
    options = pve.request("GET", pve.vm(vmid, "firewall/options"))
    rules = pve.request("GET", pve.vm(vmid, "firewall/rules"))
    held = {
        "net0": (nic_fields(vm_config) or {}).get("firewall") == "1",
        "reboot": str(vm_config.get("reboot")) == "0",
        "firewall_options": isinstance(options, dict)
        and all(str(options.get(key)) == str(value) for key, value in FIREWALL_OPTIONS.items()),
        "firewall_rules": isinstance(rules, list) and len(rules) == 1 and isinstance(rules[0], dict)
        and {key: str(value) for key, value in rules[0].items() if key not in RULE_NOISE} == said,
    }
    wrong = sorted(name for name, right in held.items() if not right)
    if wrong:
        raise Failure("template_settings_differ", settings=wrong)


def finish_build(pve, vmid, template_name, digest, commit, relay_commit, protection, lease):
    """The sealed build VM, which is off, becomes the template. Every step may be repeated by a later run."""
    clock = Clock(900, 2)
    clock.look = lease.renew

    def put(what, params):
        pve.task(pve.request("PUT", pve.vm(vmid, "config"), params), clock, what)

    def current():
        found = pve.request("GET", pve.vm(vmid, "config"))
        if not isinstance(found, dict):
            raise Failure("response_invalid")
        return found

    vm_config = current()
    if build_drives(vm_config) and vm_config.get("protection") in (1, "1", True):
        # A protected VM refuses to lose a disk. The module's own value is written back below. (verify)
        put("unprotect", {"protection": 0})
    # A disk that is taken off stays as `unusedN` until that is deleted too, and with it the volume. (verify)
    for _ in range(2):
        drop = [key for key in build_drives(vm_config) if key in ("cicustom", RELEASE_DISK) or key.startswith("unused")
                or "cloudinit" in str(vm_config[key])]
        if not drop:
            break
        put("drop_build_drives", {"delete": ",".join(drop)})
        vm_config = current()
        emit("build_drives_removed", drives=drop)
    refuse_build_drives(vm_config)
    nic = nic_fields(vm_config)
    if nic is None:
        raise Failure("template_settings_differ", settings=["net0"])
    put("describe", {
        "name": template_name, "protection": int(protection), "reboot": 0,
        "net0": ",".join(f"{name}={value}" for name, value in {**nic, "firewall": "1"}.items()),
        # With its word: a run that is cut off from here on leaves a VM that the next one finishes and does not start.
        "description": with_lines(vm_config.get("description"), IMAGE_DIGEST_LINE + digest, SOURCE_COMMIT_LINE + commit,
                                  RELAY_COMMIT_LINE + relay_commit, f"{BUILD_STATE_LINE}{SEALED}:{digest}:{relay_commit}"),
    })
    pve.request("PUT", pve.vm(vmid, "firewall/options"), FIREWALL_OPTIONS)
    if not pve.request("GET", pve.vm(vmid, "firewall/rules")):  # a run before this one may have made it
        pve.request("POST", pve.vm(vmid, "firewall/rules"), FIREWALL_RULE)
    # Read back before the conversion too: a template that is wrong is replaced, and a build VM is only finished again.
    refuse_other_settings(pve, vmid, current())
    pve.task(pve.request("POST", pve.vm(vmid, "template")), clock, "template")
    after = current()
    refuse_build_drives(after)
    if not is_template(after) or described(after, IMAGE_DIGEST_LINE) != digest or after.get("name") != template_name:
        raise Failure("template_not_made")
    refuse_other_settings(pve, vmid, after)
    emit("template_made", image_digest=digest)


# --- probe ---------------------------------------------------------------------------------------------------


def whole_networks(network):
    """The network rows' settings with every `<network>:<port>` of the deny list as one target for each address that a machine
    can have there, without what the allow list names. Only the two ends of the network itself are left out. A host whose own
    interface has a smaller network takes a packet to the end of that one for its own, and another rule counts it than the one
    that drops the LAN: scripts/relay_agent_network_rows.py expects it there (`own_addresses`). The probe knows single targets
    only, and it tries them all at once: MAX_TARGETS is well below the 1024 files a program may have open, since a target
    without a socket would count as one that is refused."""
    deny = []
    for target in network["deny"]:
        net, _, port = target.rpartition(":")
        if "/" in net:
            hosts = (f"{address}:{port}" for address in ipaddress.IPv4Network(net).hosts())
            deny += [one for one in hosts if one not in network["allow"]]
        else:
            deny.append(target)
    deny = list(dict.fromkeys(deny))
    if len(deny) > MAX_TARGETS:
        raise ValueError
    return {**network, "deny": deny}


def probe_pin(config):
    """(the relay commit, the sha256 of its probe). The probe is a file of the relay release in the image, a bundle that is
    not in this repository; scripts/relay_agent_guest_units.py writes the pin from the release. Refused while no release
    is pinned, before anything is asked of the host."""
    relay = config["relay"]
    if not isinstance(relay, dict) or set(relay) != {"probe_commit", "probe_path", "probe_sha256"}:
        raise Refusal("config_invalid", path="relay")
    if not any(relay.values()):
        raise Refusal("probe_not_pinned")
    _need(relay, "probe_path", str, "relay", GUEST_PATH)
    return _need(relay, "probe_commit", str, "relay", COMMIT), _need(relay, "probe_sha256", str, "relay", SHA256)


def probe_inputs(section, where):
    """The probe's configuration with no null in it, its mode and its rows."""
    probe_config = load_json(_need(section, "probe_config_file", str, where), "probe_config")
    if not isinstance(probe_config, dict):
        raise Refusal("probe_config_unset")
    unset = _nulls(probe_config)
    if unset:
        raise Refusal("probe_config_incomplete", unset=unset)
    if "network" in probe_config:
        try:
            probe_config["network"] = whole_networks(probe_config["network"])
        except (AttributeError, KeyError, TypeError, ValueError):
            raise Refusal("probe_config_invalid", path="network") from None
    mode = section.get("mode")
    if mode not in ("agent", "baseline"):
        raise Refusal("config_invalid", path=f"{where}.mode")
    only = section.get("only", [])
    if not isinstance(only, list) or not all(isinstance(r, str) and re.match(r"^[a-z0-9.-]{1,64}$", r) for r in only):
        raise Refusal("config_invalid", path=f"{where}.only")
    return json.dumps(probe_config, sort_keys=True).encode("utf-8"), mode, only


def network_requests(inputs, where):
    """The network rows as the requests to the guest, [(suffix of the run, its inputs)]: first those whose packets the host
    counts, which give up after ONE_PACKET_MS, so that they are counted whatever the others say. Then the rows that must
    reach something, with the probe's own time."""
    probe_config, mode, only = inputs
    denied, rest = ([row for row in only if (row in DENIED_ROWS) is wanted] for wanted in (True, False))
    if not denied:
        raise Refusal("config_invalid", path=f"{where}.only")  # nothing would be counted
    settings = json.loads(probe_config)
    settings["network"] = {**settings.get("network", {}), "timeoutMs": ONE_PACKET_MS}
    counted = ("-deny", (json.dumps(settings, sort_keys=True).encode("utf-8"), mode, denied))
    return [counted, *([("", (probe_config, mode, rest))] if rest else [])]


def one_report(answers):
    """The reports of several requests as one: every row, every note, and the worst exit code. A guest wrote them: what has
    no rows is kept as it came, and passes nowhere (every_row_passed)."""
    reports = [json.loads(report) for _, report in answers]
    try:
        whole = {**reports[0], "rows": [row for report in reports for row in report["rows"]],
                 "exitCode": max(code for code, _ in answers)}
        notes = [note for report in reports for note in report.get("notes", [])]
    except (AttributeError, KeyError, TypeError):
        return json.dumps(reports, sort_keys=True)
    whole.pop("summary", None)  # it is of the first alone
    return json.dumps({**whole, **({"notes": notes} if notes else {})}, sort_keys=True)


def only_vms(pve, pool, vmids):
    """The build pool holds this work's VMs and no other, all on the one node: the build VM or the template, and ONE
    test VM. The pool is the only place where the applier's token may make a VM, so there is no second one anywhere."""
    others = [m for m in pool_members(pve, pool) if m.get("vmid") not in vmids or m.get("node") != pve.node]
    if others:
        raise Failure("unexpected_vm_in_pool", count=len(others))


def watched_probe(config, section, where, pve, pool, vmids, vmid, run, pin, heat_job, lease, steps, count=lambda: None):
    """Waits for the image and its VM, starts the VM with the heat watched from before the start, and gives it to
    `steps(ask, look, image_digest)`. Then, and after every failure, the VM is powered off: it runs only while this process
    watches the heat. `count()` is called when it is about to start.

    `ask(section, where, name, inputs, clock)` is one run of the release's probe with these inputs, through the guest
    agent: (exit code, report). Without a clock of its own it goes by the time of `section`, which begins with the start.

    The guest side is a path unit of the image (not part of this script): it watches `request.json` in the
    request directory, checks both hashes, runs the probe of its own release as the relay user with `--json` and
    writes `<result_dir>/<run id>.json`: {"version": 2, "run_id", "state": "done", "exit_code", "report"}.
    """
    deadline, poll, wait_vm = numbers(section, where, "deadline_seconds", "poll_seconds", "wait_vm_seconds")
    off, poll_off = numbers(config["heat"], "heat", "power_off_seconds", "poll_seconds")
    marker, image_digest = published_image_marker(section, where, wait_vm, poll)
    wait_for_vm(pve, pool, vmid, marker, "test_vm", wait_vm, poll)

    def stop():
        power_off(pve, vmid, off, poll_off, lease.renew)

    try:
        stop()  # nobody else watches it (the lease), and every probe begins with a VM that was just started
        only_vms(pve, pool, vmids)
        heat = HeatWatch(config, pve.node, heat_job, run, marker, stop, section["configmap"], lease)
        heat.may_start()
        count()
        # Made only now: the wait for a cooler host is not the probe's time.
        time_of_all = Clock(deadline, poll)
        time_of_all.look = heat.look
        heat.deadline = Deadline(pve, vmid)
        heat.deadline.renew()
        pve.task(pve.request("POST", pve.vm(vmid, "status/start")), time_of_all, "start")
        heat.look()
        wait_agent(pve, vmid, time_of_all)

        def ask(asked, place, name, inputs, clock=time_of_all):
            return deliver_probe(asked, place, pve, vmid, clock, name, pin, inputs)

        steps(ask, heat.look, image_digest)
    except BaseException as problem:
        if getattr(problem, "code", None) != "watch_lost":
            try:
                stop()
            except Failure as failure:
                emit("test_vm_not_powered_off", code=failure.code)
        raise
    stop()
    emit("test_vm_powered_off")
    describe(pve, vmid, without_deadline)


def send_probe(section, where, pve, vmid, run, pin, inputs):
    """One request to the VM that runs: the probe's configuration, and the file the guest waits for."""
    probe_config, mode, only = inputs
    request_dir = _need(section, "request_dir", str, where, GUEST_PATH)
    write_guest(pve, vmid, f"{request_dir}/config.json", probe_config)
    request = {"version": 2, "run_id": run, "mode": mode, "only": only, "probe_sha256": pin,
               "config_sha256": hashlib.sha256(probe_config).hexdigest()}
    # Written last: it is the file the guest's path unit watches.
    write_guest(pve, vmid, f"{request_dir}/request.json", (json.dumps(request, sort_keys=True) + "\n").encode())
    emit("probe_asked_for", probe_sha256=pin, mode=mode)


def deliver_probe(section, where, pve, vmid, clock, run, pin, inputs):
    """One request to the VM that runs, and its verdict: (exit code, report)."""
    result_dir = _need(section, "result_dir", str, where, GUEST_PATH)
    send_probe(section, where, pve, vmid, run, pin, inputs)
    while True:
        result = read_guest_json(pve, vmid, f"{result_dir}/{run}.json")
        if result is not None and result.get("run_id") == run and result.get("state") in ("done", "failed"):
            break
        if power_state(pve, vmid) == "stopped":
            raise Failure("vm_powered_off")
        clock.wait("probe_result")
    exit_code = result.get("exit_code")
    if result.get("state") != "done" or isinstance(exit_code, bool) or not isinstance(exit_code, int):
        raise Failure("probe_did_not_run")
    report = json.dumps(result.get("report"), sort_keys=True)
    emit("probe_result", exit_code=exit_code, report_sha256=hashlib.sha256(report.encode()).hexdigest())
    return exit_code, report


class Outer:
    """What the outer table of the host did while the probe asked, and the drill that takes the table away.

    It also says whether the host's guards hold (`unguarded`), for every start of a VM.

    NO JOB REACHES THE HOST. Its own watch (relay-agent-outer-filter watch, every half minute) writes numbers for
    Prometheus, and this reads them there: how many packets each rule counted, which table is loaded, one number for all
    other rules of the host, the boot order. A connection that did not come about proves nothing by itself, so a network
    row counts only when the table counted what it asked for (`outer.counted`), and no rule of `outer.quiet` counted
    anything: that is an answer from where no agent VM may reach.

    Unreadable, stale, another table, a counter that went back: each fails, none is taken for a good reading."""

    PREFIX = "relay_agent_outer_filter_"
    SKEW_SECONDS = 5  # between the clock of the host and this one

    def __init__(self, config, node):
        self.config, self.section, self.node = config, config["outer"], node
        self.table = _need(self.section, "table_id", int, "outer")
        self.etcd_members = _need(self.section, "etcd_members_expected", int, "outer")
        self.counted, self.quiet = (_need(self.section, key, list, "outer") for key in ("counted", "quiet"))
        self.seconds, self.drill_limit, self.drill_wait = numbers(self.section, "outer", "read_seconds", "drill_seconds",
                                                                  "drill_wait_seconds")
        self.poll, = numbers(config["heat"], "heat", "poll_seconds")
        self.reachable = True  # whether Prometheus answered the last question
        if not self.counted or not self.quiet or not all(
                isinstance(row, dict) and row.get("rules") and type(row.get("packets")) is int and row["packets"] > 0
                for row in self.counted):
            raise Refusal("config_invalid", path="outer.counted")

    def ask(self, query):
        """The rows of an instant query, or None. The same Prometheus and the same reader as the heat's."""
        url = self.config["heat"]["prometheus_url"].rstrip("/") + "/api/v1/query?" + urllib.parse.urlencode({"query": query})
        try:
            rows = json.loads(host_heat.http_fetch(url))["data"]["result"]
            self.reachable = True
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, RecursionError):
            self.reachable = False
            return None
        return rows if isinstance(rows, list) else None

    def reading(self):
        """One reading of the host, all of it from one file, or None. {"at", "rules": {(chain, rule): packets}, ...}."""
        rows = self.ask(f'{{__name__=~"{self.PREFIX}.+",job="proxmox-node",pve_node="{self.node}"}}')
        found = {"rules": {}, "host_rules": {}, "drills": {}}
        try:
            for row in rows or []:
                labels, value = row["metric"], float(row["value"][1])
                name = labels["__name__"][len(self.PREFIX):]
                if name == "rule_packets":
                    if labels["table"] == "relay_agent_outer":
                        found["rules"][f"{labels['chain']} {labels['rule']}"] = int(value)
                elif name == "host_rules":
                    found["host_rules"][labels["when"]] = int(value)
                elif name in ("drill_seconds", "drill_table_id"):
                    found["drills"].setdefault(labels["run"], {})[name] = value
                else:
                    found[name] = value
            found["at"] = found.pop("read_timestamp_seconds")
        except (KeyError, TypeError, ValueError, IndexError, OverflowError):
            return None
        return found

    def fresh(self, look=lambda: None, since=None):
        """A reading that the host took after now, or after `since`."""
        since = time.time() if since is None else since
        clock = Clock(self.seconds, self.poll)
        clock.look = look
        while True:
            found = self.reading()
            if found is not None and found["at"] >= since + self.SKEW_SECONDS:
                return found
            clock.wait("outer_reading")

    def of_this_host(self, prefix, *names):
        """The series of a program that writes no name of its host: node_uname_info has the name for the same scrape address."""
        return self.ask(f'{{__name__=~"{prefix}({"|".join(names)})",job="proxmox-node"}}'
                        f' and on (instance) node_uname_info{{job="proxmox-node",nodename="{self.node}"}}')

    PULL = "relay_agent_host_pull_"

    def disks(self):
        """(when the host's pull last ran, how many disks of the agents' store no guest names), or None. The pull takes its
        time first and then counts, so a time after a destroy is a count after it. -1: it could not count."""
        rows = self.of_this_host(self.PULL, "last_run_timestamp_seconds", "orphan_volumes")
        try:
            found = {row["metric"]["__name__"][len(self.PULL):]: float(row["value"][1]) for row in rows or []}
            return (found["last_run_timestamp_seconds"], int(found["orphan_volumes"])) if len(rows) == 2 else None
        except (KeyError, TypeError, ValueError, IndexError, OverflowError):
            return None

    def release(self):
        """The number of the last host release that this host has applied, as its pull says it, or 0 when it does not say it. The
        pull writes the number when the converge and the health check are through, and it takes no release with a lower one."""
        rows = self.of_this_host(self.PULL, "applied_sequence")
        try:
            return int(float(rows[0]["value"][1])) if len(rows or []) == 1 else 0
        except (KeyError, TypeError, ValueError, IndexError, OverflowError):
            return 0

    def unguarded(self):
        """THE HOST'S GUARDS HOLD, or why they do not. Asked before any VM starts, whichever Job starts it: the committed table
        is loaded and will be after a reboot, and the timer that stops a VM when nobody watches it any more has run, worked,
        and is armed for the loss of that table. Both are read as the host said them last, and an old word is no word.

        That another rule of the host changed is not asked here. No rule elsewhere lets a packet through that this table
        drops; R0 and R1 prove that this work changed none, and ask it beside this."""
        reading = self.reading()
        if reading is None or time.time() - reading["at"] > self.seconds:
            return "outer_not_read"
        return self.table_fault(reading) or self.deadline_stop_fault()

    def deadline_stop_fault(self):
        """Why the host's timer would not stop a VM at its deadline, or without its filter. None: it would."""
        rows = self.of_this_host(DEADLINE_STOP, *DEADLINE_STOP_SERIES)
        found = {}
        try:
            for row in rows or []:
                name = row["metric"]["__name__"][len(DEADLINE_STOP):]
                if name == "guard_mode" and row["metric"]["condition"] != "outer_table":
                    continue
                if name in found:
                    return "deadline_stop_not_read"  # two hosts of one name: neither is believed
                found[name] = float(row["value"][1])
            last, worked, dry, mode = (found[name] for name in DEADLINE_STOP_SERIES)
        except (KeyError, TypeError, ValueError, IndexError):
            return "deadline_stop_not_read"
        if not time.time() - last < DEADLINE_STOP_SECONDS:
            return "deadline_stop_does_not_run"
        if worked != 1.0:
            return "deadline_stop_fails"
        return None if dry == 0.0 and mode == DEADLINE_STOP_ARMED else "deadline_stop_only_reports"

    def table_fault(self, reading):
        """Why the table that this reading saw is not the committed one, now and after a reboot. None: it is."""
        if reading.get("loaded") != 1.0 or reading.get("table_id") != float(self.table):
            return "outer_table_is_not_the_committed_one"
        return None if reading.get("boot_order") == 1.0 else "outer_table_is_not_loaded_first_at_boot"

    def fault(self, reading):
        """Why this host is not the one the rows are about, or None."""
        if reading is None:
            return "outer_not_read"
        if self.table_fault(reading):
            return self.table_fault(reading)
        rules = reading["host_rules"]
        if "armed" not in rules or rules["armed"] != rules.get("now"):
            return "another_rule_of_the_host_changed"
        return None

    def estate_fault(self):
        """R0, step 5: the control planes' etcd and, on every Proxmox host, quorum, NFS and the packet rules."""
        leaders = self.ask('etcd_server_has_leader{job="kube-etcd"} == 1')
        members = self.ask('up{job="kube-etcd"}')
        expected = _need(self.config["notice"], "guard_hosts_expected", int, "notice")
        if leaders is None or members is None or not len(leaders) == len(members) == self.etcd_members:
            return "etcd_is_not_whole"
        return guard_refusal(guard_count(self.ask(self.config["notice"]["guard_query"])), expected)

    def short(self, before, after):
        """The rules that did not count what they had to, and those that counted what they must not: [] is the proof.

        `packets` is the number of attempts and each attempt is one packet (ONE_PACKET_MS), so it has to come out exactly. Less:
        an attempt never got here. More: somebody sent twice, and then no sum says that everybody sent once."""
        rose = self.rose(before, after)
        if isinstance(rose, str):
            return [rose]
        found = [f"{sum(rose[rule] for rule in row['rules'])} of {row['packets']}: {' + '.join(row['rules'])}"
                 for row in self.counted if sum(rose[rule] for rule in row["rules"]) != row["packets"]]
        return found + [f"an answer came back: {rose[rule]}: {rule}" for rule in self.quiet if rose[rule]]

    def rounds(self, look, ask):
        """The network rows, each time between two readings: (the last two readings, what every round said). `ask(turn)` asks for the
        rows and answers with the probe's exit code. The last round is the one that counts.

        A ROUND THAT PROVES NOTHING IS ASKED FOR AGAIN, ASK_AGAIN times at most (`proves_nothing`). One round has to hold in
        everything, and the record has them all."""
        said, before = [], self.fresh(look)
        while True:
            code = ask(len(said))
            after = self.fresh(look)
            said.append({"exit_code": code, "short": self.short(before, after)})
            if len(said) > ASK_AGAIN or not self.proves_nothing(code, before, after):
                return before, after, said
            emit("network_rows_asked_again", after_round=len(said), **said[-1])
            before = after

    def proves_nothing(self, code, before, after):
        """No row failed and nothing was counted too few, and yet there are too many packets, or a row did not run. So looks a
        VM that stood still for a second: its kernel sends first packets again before the probe gives up, and the table drops and
        counts each of them. More drops than expected are never a hole. A row that failed or one packet too few is an answer."""
        rose = self.rose(before, after)
        if code not in (0, ROW_NOT_RUN) or isinstance(rose, str) or any(rose[rule] for rule in self.quiet):
            return False
        more = [sum(rose[rule] for rule in row["rules"]) - row["packets"] for row in self.counted]
        return min(more, default=0) >= 0 and (code == ROW_NOT_RUN or max(more, default=0) > 0)

    @staticmethod
    def exact_in(rounds):
        """The number of the round that held, or None. Only the last one can: the first that holds ends it."""
        return len(rounds) if rounds[-1] == {"exit_code": 0, "short": []} else None

    def rose(self, before, after):
        """{rule: packets between two readings}, or why the two say nothing."""
        if self.fault(after):
            return self.fault(after)
        rose = {}
        for rule in {rule for row in self.counted for rule in row["rules"]} | set(self.quiet):
            if rule not in before["rules"] or rule not in after["rules"]:
                return f"not counted at all: {rule}"
            rose[rule] = after["rules"][rule] - before["rules"][rule]
        return "the table was loaded again meanwhile" if any(packets < 0 for packets in rose.values()) else rose

    def drilled(self, run, reading):
        """The seconds the guard needed to stop the VM once the table was gone, -1 for never, or None: no drill yet."""
        found = (reading or {}).get("drills", {}).get(run)
        if not found or found.get("drill_table_id") != float(self.table):
            return None
        return found.get("drill_seconds")

    def drill(self, pve, vmid, run, look):
        """R0, step 4. The VM runs. The word in its description asks the host's watch to take the table away; the guard of
        the host (relay-agent-vm-deadline-stop) must then stop the VM. Nothing here stops it."""
        clock = Clock(self.drill_wait, self.poll)
        clock.look = look
        ask_for_drill(pve, vmid, run)
        emit("drill_asked_for", run_id=run)
        while True:
            reading = self.reading()
            seconds = self.drilled(run, reading)
            if seconds is not None:
                break
            clock.wait("drill")
        off = power_state(pve, vmid) == "stopped"  # as Proxmox says it, beside the host's own word
        ask_for_drill(pve, vmid, None)
        emit("drill_done", seconds=seconds, vm_is_off=off)
        return reading, seconds if off else -1


def ask_for_drill(pve, vmid, run):
    """Puts the word for the host's watch into the VM's description, or takes it out (`run` None). The rest of the text is
    the applier's and stays as it is."""
    def change(text):
        kept = re.sub(rf" ?{DRILL_LINE}[^ \n]*", "", text)
        return kept if run is None else f"{kept.rstrip()} {DRILL_LINE}{run}" + text[len(text.rstrip()):]

    describe(pve, vmid, change)


def every_row_passed(report, only):
    """Each row that was asked for by name is in the report once, and passed. The probe's exit code says the same; a row
    it does not know, or one it left out, is seen here."""
    try:
        rows = [(row["id"], row["status"]) for row in json.loads(report)["rows"]]
    except (KeyError, TypeError, ValueError):
        return False
    return all([status for name, status in rows if name == wanted] == ["pass"] for wanted in only)


def row_status(report, wanted):
    """One of the probe's words for this row, for the log: the report is the guest's, and nothing else of it goes there."""
    try:
        found = [row["status"] for row in json.loads(report)["rows"] if row["id"] == wanted]
    except (KeyError, TypeError, ValueError):
        return "no-report"
    return found[0] if len(found) == 1 and found[0] in ("pass", "fail", "not-run", "external") else "not-there"


def recorded(config, configmap, run, namespace=None):
    """A verdict this run already stored, as an exit status, or None. A run is made once."""
    stored = read_configmap(config, configmap, namespace)
    if stored.get("run_id") != run or stored.get("passed") not in ("true", "false"):
        return None
    emit("already_recorded", run_id=run, passed=stored["passed"] == "true")
    return 0 if stored["passed"] == "true" else 1


def sweep_test_vm(config, pve, pool, vmid, look):
    """Under the lease nobody else watches the test VM. If it runs, its run was cut off: it is powered off."""
    if not any(m.get("vmid") == vmid and m.get("node") == pve.node for m in pool_members(pve, pool)):
        return
    vm_config = pve.request("GET", pve.vm(vmid, "config"))
    # Any image: it may be a VM of the image before this one.
    if not isinstance(vm_config, dict) or not SHA256.match(described_word(vm_config, IMAGE_DIGEST_LINE)):
        raise Failure("test_vm_is_not_ours")
    if power_state(pve, vmid) == "running":
        power_off(pve, vmid, *numbers(config["heat"], "heat", "power_off_seconds", "poll_seconds"), look)
        emit("unwatched_test_vm_powered_off")
    ask_for_drill(pve, vmid, None)  # a run that was cut off in its drill
    describe(pve, vmid, without_deadline)
    if vm_config.get("protection") in (1, "1", True):
        # A clone takes over the template's protection, and OpenTofu neither sees nor changes it: the plan that destroys
        # or replaces this VM would be refused by Proxmox.
        pve.request("PUT", pve.vm(vmid, "config"), {"protection": 0})
        emit("test_vm_unprotected")


def described_word(vm_config, prefix):
    words = [w[len(prefix):] for w in str(vm_config.get("description") or "").split() if w.startswith(prefix)]
    return words[0] if len(words) == 1 else ""


def probe(config):
    """Run on a schedule. Each run first makes sure that no test VM runs unwatched; then it probes, if the run
    `runs.probe` of site.yaml names has no verdict yet and everything it needs is there. A host that is too hot, an
    image or a VM that is not there yet: it ends 0, and the next run asks again."""
    section = config["probe"]
    run = run_id(config)
    configmap = _need(section, "configmap", str, "probe", NAME)
    limit = _need(section, "max_attempts", int, "probe")
    named_in = _need(section, "host_release", int, "probe")  # the first host release whose commit names this run
    tools_seconds, poll = numbers(section, "probe", "tools_seconds", "poll_seconds")
    try:
        release, pin = probe_pin(config)
    except Refusal as refusal:
        if refusal.code != "probe_not_pinned":
            raise
        emit("probe_waiting", reason=refusal.code)
        return 0
    release_file = _need(section, "image_relay_commit_file", str, "probe")
    token_file = _need(section, "token_file", str, "probe")
    if not isinstance(section.get("network"), dict):
        raise Refusal("config_invalid", path="probe.network")
    second = {**section, **section["network"]}  # the same VM, a request of its own: what it must not reach
    assert_memory_backed(token_file)
    try:
        site = site_values(config, "origin", "node", "pool", "build_vmid", "test_vmid")
    except Failure as failure:
        if failure.code != NO_OBJECT:
            raise
        emit("probe_waiting", reason=failure.code)
        return 0
    vmid = site["test_vmid"]
    pve = Pve(site["origin"], config["proxmox"]["ca_file"], token_file, site["node"], {vmid})

    def attempts():
        stored = read_configmap(config, configmap)
        used = stored.get("attempts") if stored.get("attempts_of") == run else "0"
        return int(used) if re.fullmatch(r"[0-9]{1,4}", used or "") else limit

    def count():
        if outer.release() < named_in:  # asked below too, but not when Prometheus did not answer then
            raise Failure(EARLIER_RELEASE)
        if not patch_configmap(config, configmap, {"data": {"attempts_of": run, "attempts": str(attempts() + 1)}}):
            raise Failure("configmap_write_failed", name=configmap)

    def steps(ask, look, image_digest):
        """In this order, so that the answer that counts most is there first: what the VM reaches, between two readings of the
        host's counters. Then the tools of the image. The drill last, because it ends with the VM off."""
        answers = []

        def rows(turn):
            again = f"-{turn}" if turn else ""
            answers[:] = [ask(second, "probe.network", f"{run}-net{suffix}{again}", inputs) for suffix, inputs in requests]
            return next((code for code, _ in answers if code not in (0, ROW_NOT_RUN)), max(code for code, _ in answers))

        before, after, rounds = outer.rounds(look, rows)
        network, exit_code, short = one_report(answers), rounds[-1]["exit_code"], rounds[-1]["short"]
        for line in short:
            emit("outer_proof_missing", rule=line)
        for row in second["only"]:  # their words are in the record
            if (status := row_status(network, row)) != "pass":
                emit("probe_row_did_not_pass", row=row, status=status)
        holds = exit_code == 0 and every_row_passed(network, second["only"]) and not short
        last, seconds, estate = after, outer.drilled(run, after), None
        tools = "not-asked", "", ""
        if holds:  # else nothing more is asked of a VM that reaches what it must not, or of a host that did not count it
            tools = the_tools(ask, look)
            # Once for a run: one that was cut off after its drill finds the answer already there.
            if seconds is None:
                last, seconds = outer.drill(pve, vmid, run, look)
            estate = outer.fault(last) or outer.estate_fault()
        shown = {"short": short, "rounds": rounds, "exact_in_round": outer.exact_in(rounds), "drill_seconds": seconds, "after": estate,
                 "table_id": outer.table, "before": before, "last": last, "passed": holds and estate is None and 0 <= seconds <= outer.drill_limit}
        emit("outer_proof", passed=shown["passed"], short=len(short), exact_in_round=shown["exact_in_round"], drill_seconds=seconds, after=estate)
        if len(network) + len(tools[2]) > MAX_STORED_BYTES // 2:
            raise Failure("report_too_large")
        verdict.update(passed=shown["passed"], tools=tools[0])
        store_configmap(config, configmap, {
            "run_id": run, "passed": "true" if verdict["passed"] else "false", "recorded_at": utcnow(),
            "outer": json.dumps(shown, sort_keys=True), "network_exit_code": exit_code, "network_report": network,
            "tools": tools[0], "exit_code": tools[1], "report": tools[2],
            "probe_sha256": pin, "probe_relay_commit": release, "image_digest": image_digest,
        }, labels={R0_PASSED: r0_mark(run, image_digest, outer.table, pin)} if verdict["passed"] else None)

    def the_tools(ask, look):
        """(word, exit code, report). Whether the image's tools work is for the owner to read, and it stops nothing: no answer
        in `tools_seconds` is an answer too. The probe may then go on in the guest, until the drill ends the VM."""
        clock = Clock(tools_seconds, poll)
        clock.look = look
        try:
            code, report = ask(section, "probe", run, probe_inputs(section, "probe"), clock)
            tools = "passed" if code == 0 and every_row_passed(report, section["only"]) else "failed", code, report
        except Failure as failure:
            if failure.code != "probe_did_not_run" and (failure.code, failure.detail.get("waiting_for")) != ("timeout", "probe_result"):
                raise
            tools = "not-finished" if failure.code == "timeout" else "failed", "", ""
        emit("tools_answered", tools=tools[0])
        return tools

    verdict, outer, lease = {}, Outer(config, site["node"]), Lease(config, "test")
    if not lease.take():
        emit("probe_waiting", reason="watched_by_another_run")
        return 0
    try:
        sweep_test_vm(config, pve, site["pool"], vmid, lease.renew)
        if recorded(config, configmap, run) is not None:
            return 0  # the run that made the verdict ended with it
        if attempts() >= limit:
            # Each was cut off before its verdict and said so. Not again and again: a new `runs.probe` is a commit.
            emit("probe_closed", run_id=run, attempts=limit)
            return 0
        # Asked only now, so that a mistake in them does not keep a VM up that nobody watches.
        probe_inputs(section, "probe")
        requests = network_requests(probe_inputs(second, "probe.network"), "probe.network")
        if published(section["image_digest_file"]) and published(release_file) != release:
            # The probe is the pinned release's, and so must the image be: it is rebuilt for a new pin first.
            emit("probe_waiting", reason="image_of_another_release")
            return 0
        reading = outer.reading()
        not_ready = None if not outer.reachable else outer.fault(reading) or outer.estate_fault()
        if not_ready is None and outer.reachable and outer.release() < named_in:
            # The host's watch answers a drill only under the name of the run that its last release has, and it reports the VM
            # and not the name. Before that release this run would wait for a drill that does not come.
            not_ready = EARLIER_RELEASE
        if not_ready is None and reading is not None and outer.drilled(run, reading) is None and reading.get("drill_vmid") != float(vmid):
            not_ready = "drill_not_armed"
        if not_ready:
            # Nothing is started on a host whose table is not the committed one, or beside an estate that is not whole.
            # (A Prometheus that does not answer is no wait: the heat refuses the start then, as a failure.)
            emit("probe_waiting", reason=not_ready)
            return 0
        watched_probe(config, section, "probe", pve, site["pool"], {site["build_vmid"], vmid}, vmid, run, pin, "probe", lease, steps,
                      count)
    except Refusal as refusal:
        if refusal.code != "image_not_published":
            raise
        emit("probe_waiting", reason=refusal.code)
        return 0
    except Failure as failure:
        waiting = {"reason": failure.code} if failure.code in NOT_THERE_YET else standing_refusal(failure)
        if waiting is None:
            raise
        emit("probe_waiting", **waiting)
        return 0
    finally:
        lease.drop()
    emit("probe_done", **verdict)
    return 0 if verdict["passed"] else 1


# --- the R1 gate ---------------------------------------------------------------------------------------------

CLI_FIELDS = ("event", "code", "verb", "phase", "state", "vmid", "error", "outcome", "step", "name", "uid", "deadline")
CLI_WORD = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
CLI_SECONDS = 3600
# What the gate needs of the CLI in its image (relay: deploy/vm-provider-cli/README.md, "The gate steps"), and how that CLI answers a
# command it does not have. It looks at the command before the options, so a command without options does nothing.
CLI_NEEDED = ("create", "status", "start", "stop", "destroy",
              "gate read", "gate keep", "gate guest", "gate reboot", "gate drop", "gate disk")
CLI_UNKNOWN = ("command_unknown", "gate_step_required")
# The versions of Proxmox VE whose public source the 403 proof and the CLI's checks were read against: from this one on, in
# this major version. The next major version is a reviewed change of this line.
PVE_VERSION, OLDEST_PVE = re.compile(r"^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})$"), (9, 2, 2)
# Every step of the gate, with the clause of R1 it answers (relay: docs/plans/2026-12-25-vm-provider/releases.md).
GATE_CLAUSES = {
    "read": None, "create": 1, "forbidden_proof": 4, "start": 1, "stop": 1, "deadline_stop": 2, "destroy": 1,
    "keep": 5, "guest": 4, "network": 5, "reboot": 3, "drop": None, "outer": 5, "disk": 6, "nothing_left": None,
    "volumes": None,
}
REBOOT_WATCH_SECONDS = 180  # how long the VM that rebooted itself must stay stopped
SHORT_WATCH_SECONDS = 20  # how much of it the CLI watches itself; the driver watches from then on, beside the disk step
OUT_OF_TIME, CAME_BACK = "out_of_time", "vm_came_back"
TEMPLATE_RIGHTS = ("VM.Audit", "VM.Clone")  # what identity.yaml gives the token on the template; a test holds the two together
R0_NOT_PASSED, TEMPLATE_NOT_GRANTED, OTHER_VM_SEEN = "r0_not_passed", "template_not_granted", "other_vm_seen"
PROOF_SECONDS = 300  # some forty requests, one after the other
PROBE_EXITS = (0, 1, 2, 3, "failed")  # the probe's own exit codes, and the guest's word when it did not run it


class Cli(Command):
    """The relay operator CLI (scripts/vm-provider-cli.ts), run as a child. Its token is a file path."""

    def __init__(self, argv, config_file, token_file):
        super().__init__()
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
            raise Refusal("config_invalid", path="gate.cli_argv")
        assert_memory_backed(token_file)
        self.argv, self.config_file, self.token_file = argv, config_file, token_file
        self.look, self.poll = None, 1.0  # HeatWatch.look while a VM of the CLI may run

    def require(self, commands):
        """Refuses, before anything is made, an image whose CLI has not every command this gate needs."""
        missing = []
        for command in commands:
            code, events = self._run(command.split())
            said = [event.get("code") for event in events if event["event"] == "refused"]
            if code != 2 or len(said) != 1:
                raise Failure("cli_failed", verb=command)
            if said[0] in CLI_UNKNOWN:
                missing.append(command)
        if missing:
            raise Refusal("gate_image_lacks_command", missing=missing)

    def run(self, verb, *args):
        return self._run([*verb.split(), *args, "--config", self.config_file, "--token-file", self.token_file])

    def _run(self, words):
        events, verb = [], words[0]
        try:
            code, stdout = self.finish([*self.argv, *words], CLI_SECONDS, self.look, self.poll)
        except NotDone:
            raise Failure("cli_failed", verb=verb) from None
        for line in stdout.decode("utf-8", "replace").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                emit("cli_line_not_json", verb=verb)
                continue
            if isinstance(event, dict) and isinstance(event.get("event"), str):
                # The evidence, whole. The driver itself goes by words and numbers only.
                if holds_secret(json.dumps(event, ensure_ascii=False), mounted_secrets({"token_file": self.token_file})):
                    emit("cli_line_withheld", verb=verb)
                    event = {"event": event["event"]}
                else:
                    emit("cli", line=event)
                events.append({k: event[k] for k in CLI_FIELDS if isinstance(event.get(k), int)
                               or isinstance(event.get(k), str) and CLI_WORD.match(event[k])})
                events[-1].setdefault("event", "")
                events[-1]["line"] = event
        return code, events


class Gate:
    """One run of the R1 gate. Its VMs are the ones the CLI makes: in the gate's own part of the agent pool's band, with
    the gate's site id, which no real site has. It removes them all, also those of a run that was cut off."""

    def __init__(self, config, run, site, cli, cli_config, marker, proof, r0):
        self.r0 = r0  # what the label of R0's record must say (r0_mark)
        self.config, self.section, self.cli, self.proof = config, config["gate"], cli, proof
        scope = cli_config["proxmox"]["scope"]
        low, high = scope["vmidBand"]["min"], scope["vmidBand"]["max"]
        self.pool, self.site_id, self.template = scope["pool"], cli_config["siteId"], scope["nodes"][site["node"]]["template"]
        self.slot = f"relay-{self.site_id[:8]}-s01"  # `gate disk` takes the slot number 2 by itself
        self.pve = Pve(site["origin"], config["proxmox"]["ca_file"], cli.token_file, site["node"], range(low, high + 1))
        self.off, self.poll = numbers(config["heat"], "heat", "power_off_seconds", "poll_seconds")
        self.steps = []
        self.outer = Outer(config, site["node"])
        self.seconds, wait_start, self.look_every = numbers(self.section, "gate", "run_seconds", "wait_start_seconds", "poll_seconds")
        self.end = self.began = None  # the run's own time, from `begin` on
        self.looked = 0.0  # when the VM that rebooted itself was last looked at
        self.heat = HeatWatch({**config, "heat": {**config["heat"], "wait_start_seconds": wait_start}}, site["node"], "gate-r1",
                              run, marker, self.stop_all, config["heat"]["watch_configmap"])

    def step(self, name, ok, **detail):
        self.steps.append({"step": name, "ok": bool(ok), "clause": GATE_CLAUSES[name], **detail})
        emit("gate_step", **self.steps[-1])
        return bool(ok)

    # --- its time ---

    def begin(self):
        """The run's time, for its steps. `wait_to_begin`, and the wait for a host that is cool enough for the first VM, come before it."""
        self.began, self.end = time.time(), time.monotonic() + self.seconds

    def on_time(self):
        """Asked at every wait. Past the end no step begins and none goes on: what is there is removed, and the run failed."""
        if self.end is not None and time.monotonic() >= self.end:
            raise Failure(OUT_OF_TIME, seconds=self.seconds)

    def look(self):
        """The same while a VM of the gate runs: the heat too."""
        self.on_time()
        self.heat.look()

    # --- its VMs ---

    def vms(self):
        """(the gate's own VMs, how many others are in its band)."""
        ours, others = [], 0
        for member in pool_members(self.pve, self.pool):
            vmid = member.get("vmid")
            if vmid not in self.pve.vmids:
                continue
            found = self.pve.request("GET", self.pve.vm(vmid, "config")) if member.get("node") == self.pve.node else None
            if isinstance(found, dict) and not found.get("template") and self.site_id in str(found.get("description")):
                ours.append((vmid, found))
            else:
                others += 1
        return ours, others

    def stop_all(self):
        """What a stop for heat does: first the command that may start another VM, then every VM."""
        self.cli.cut()
        for vmid, _ in self.vms()[0]:
            power_off(self.pve, vmid, self.off, self.poll)

    def sweep(self):
        """Removes every VM of the gate, and says how many there were. A VM of its band that is not its own is left alone,
        and the gate does not go on beside it."""
        seconds, settle = numbers(self.section, "gate", "sweep_seconds", "settle_seconds")
        clock, removed = Clock(seconds, self.poll), set()
        while True:
            ours, others = patiently(clock, "the_gates_vms", self.vms, busy=True)
            for vmid, found in ours:
                removed.add(vmid)
                try:
                    self.remove(vmid, found, clock)
                except Failure as failure:  # a VM that is still being made or removed is locked: the next round looks again
                    if failure.code != "task_failed" and not passing(failure, busy=True):
                        raise
            if others:
                raise Failure("unexpected_vm_in_band", count=others)
            # Proxmox finishes a clone whose client is gone, and the pool shows the VM only when it is whole.
            if not ours and (self.cli.cut_at is None or time.monotonic() > self.cli.cut_at + settle):
                return len(removed)
            clock.wait("the_gates_vms")

    def remove(self, vmid, found, clock):
        power_off(self.pve, vmid, self.off, self.poll)
        if str(found.get("protection", 0)) != "0":
            self.pve.request("PUT", self.pve.vm(vmid, "config"), {"protection": 0})
        self.pve.task(self.pve.request("DELETE", self.pve.vm(vmid, "").rstrip("/"),
                                       {"purge": 0, "destroy-unreferenced-disks": 0}), clock, "destroy")

    # --- its steps ---

    def ask(self, step, *args, detail=None):
        ok, detail = self.answer(step, *args, detail=detail)
        return self.step(step, ok, **detail)

    def answer(self, step, *args, detail=None):
        """One step of the CLI. It passed only when the CLI says so twice: in its last line and with its exit code."""
        self.on_time()
        code, events = self.cli.run("gate " + step, *args)
        last = ([event for event in events if event["event"] == "gate"] or [{}])[-1]
        detail = {**(detail or {}), **({"code": last["code"]} if last.get("code") else {})}
        said = {key: value for key, value in last.get("line", {}).items() if key not in ("event", "step", "clause", "outcome")}
        detail.update({"said": said} if said else {})
        # What the step says that it has shown, in its own words: `gate disk` that a late delete was refused, for one.
        phases = [event["phase"] for event in events if event["event"] == step and event.get("phase")]
        detail.update({"phases": phases} if phases else {})
        checks = sorted({e["name"] for e in events if "name" in e and e.get("outcome") != "passed"})
        left = self.left_behind(events)
        return (code == 0 and (last.get("step"), last.get("outcome")) == (step, "passed") and not left, {"exit": code, **detail, **left, **({"checks": checks} if checks else {})})

    def verbs(self):
        """The first VM: create, the 403 proof while it is stopped, start, stop, start, the deadline stop, destroy. Each must
        succeed and read back as expected."""
        deadline_seconds = _need(self.section, "deadline_seconds", int, "gate")
        grace, poll = numbers(self.section, "gate", "deadline_grace_seconds", "poll_seconds")
        # The deadline of the VM runs from its creation: the waiting is done before that.
        self.heat.may_start(wait=True)
        # No VM is made for a host that is not the one the rows are about, or that may still take its table away.
        reading = self.outer.fresh(self.on_time, self.began - self.outer.seconds)
        fault = self.outer.fault(reading) or ("drill_still_armed" if reading.get("drill_vmid") != 0.0 else None)
        if fault:
            return self.step("outer", False, code=fault)
        cli, heat, vmid, uid = self.cli, self.heat, None, None

        def state():
            code, events = cli.run("status", str(vmid))
            found = [e.get("state") for e in events if e["event"] == "instance"]
            return found[-1] if code == 0 and found else None

        def verb(name, *extra, expect):
            self.on_time()
            code, events = cli.run(name, str(vmid), "--uid", uid, "--dispatch", str(uuid.uuid4()), *extra)
            seen, left = state(), self.left_behind(events)
            return self.step(name, code == 0 and seen == expect and not left, exit=code, state=seen, **left)

        self.begin()
        cli.look = self.on_time
        code, events = cli.run("create", "--slot", self.slot, "--ordinal", "1", "--environment", str(uuid.uuid4()),
                               "--dispatch", str(uuid.uuid4()), "--deadline-seconds", str(deadline_seconds))
        vmid, uid = self.made(events, "create"), self.uid_of(events, "created")
        due = self.due(events, deadline_seconds + grace)
        seen = state() if None not in (vmid, uid, due) else None
        if not self.step("create", code == 0 and seen == "stopped", exit=code, state=seen):
            return False
        # The created VM is stopped: it is the scratch VM the 403 proof may aim its refused writes at.
        proof_code = self.proof(vmid)
        self.step("forbidden_proof", proof_code == 0, exit=proof_code)  # a failure of it says nothing of the other steps
        self.on_time()
        heat.may_start()
        cli.look = self.look
        if not verb("start", expect="running") or not verb("stop", "--mode", "graceful", expect="stopped"):
            return False
        cli.look = self.on_time
        heat.may_start()
        cli.look = self.look
        if not verb("start", expect="running"):
            return False
        # The deadline stop: nothing is sent, and the host's own timer must stop the VM once its deadline passed.
        seen = state()
        while seen in ("running", None) and time.monotonic() < due + grace:  # None: one read of the state that did not come
            self.look()
            time.sleep(poll)
            seen = state()
        stopped = self.step("deadline_stop", seen == "stopped" and time.monotonic() >= due - self.outer.SKEW_SECONDS, state=seen)
        if seen == "stopped":
            cli.look = self.on_time
        return verb("destroy", expect="gone") and stopped

    def made(self, events, event):
        """The VMID a command says it made. Nothing is done with one outside the band."""
        said = [e.get("vmid") for e in events if e["event"] == event]
        if said and said[-1] not in self.pve.vmids:
            raise Failure("vmid_outside_band")
        return said[-1] if said else None

    @staticmethod
    def uid_of(events, event):
        """Which VM it is, beside its number: a number is given again, and the CLI acts on no other VM than the one named."""
        return ([e.get("uid") for e in events if e["event"] == event] or [None])[-1]

    @staticmethod
    def due(events, longest):
        """When the deadline of the new VM is over, by this process's clock, or None. The CLI says it, because it may wait before it
        makes a VM: a number that was just given back rests for two minutes."""
        said = ([e.get("deadline") for e in events if e["event"] == "created"] or [None])[-1]
        try:
            left = datetime.datetime.fromisoformat(said.replace("Z", "+00:00")).timestamp() - time.time()
        except (AttributeError, ValueError):
            return None
        return time.monotonic() + left if 0 < left <= longest else None

    @staticmethod
    def left_behind(events):
        """What a person has to look at: what a removal may have left on the disks (the CLI ends well when the VM itself was gone
        before, and says this beside it), and the names of an operation whose end nobody knows."""
        lines = [event["line"] for event in events]
        said = [line["left"] for line in lines if "left" in line]
        # The names of every line, each once. A line that only counts them comes later, and must not take their place.
        named = [entry for left in said if isinstance(left, list) for entry in left]
        found = {
            "left": [entry for number, entry in enumerate(named) if entry not in named[:number]] or said[-1:],
            "leftUnread": [line["leftUnread"] for line in lines if "leftUnread" in line],
            "end_unknown": [line for line in lines if line["event"] == "operation" and line.get("phase") == "unknown"]}
        return {key: value for key, value in found.items() if value}

    def keep(self, ordinal):
        """A VM that runs, watched for heat: the words that name it for the CLI, or None. The CLI names it
        before it starts it; the sweep at the end finds it by its site id in any case."""
        self.on_time()
        deadline, = numbers(self.section, "gate", "vm_deadline_seconds")
        self.heat.may_start(wait=True)
        self.cli.look = self.look
        code, events = self.cli.run("gate keep", "--slot", self.slot, "--ordinal", str(ordinal), "--environment",
                                    str(uuid.uuid4()), "--dispatch", str(uuid.uuid4()), "--deadline-seconds",
                                    str(int(deadline)), *self.waiting())
        vmid, uid = self.made(events, "kept"), self.uid_of(events, "kept")
        last = ([e for e in events if e["event"] == "gate"] or [{}])[-1]
        if not self.step("keep", code == 0 and last.get("outcome") == "passed" and vmid is not None and uid is not None,
                         exit=code, **({"code": last["code"]} if last.get("code") else {})):
            return None
        return str(vmid), "--uid", uid

    def waiting(self):
        return "--wait-seconds", str(int(numbers(self.section, "gate", "guest_wait_seconds")[0]))

    def r0_is_not_over(self):
        """Why R1 may not begin yet, or None. No answer, two, an old one and another value all mean: R0 did not pass."""
        record = _need(self.config["probe"], "configmap", str, "probe", NAME)
        rows = self.outer.ask(f'timestamp(kube_configmap_labels{{namespace="{self.config["kubernetes"]["namespace"]}",'
                              f'configmap="{record}",job="kube-state-metrics"}})')
        try:
            passed = (rows is not None and len(rows) == 1 and rows[0]["metric"].get(exported(R0_PASSED)) == self.r0
                      and abs(time.time() - float(rows[0]["value"][1])) <= R0_SAMPLE_SECONDS)
        except (KeyError, TypeError, ValueError, IndexError, AttributeError):
            passed = False
        if not passed:
            return R0_NOT_PASSED
        reading = self.outer.reading()
        if reading is None:
            return "outer_not_read"
        return "drill_still_armed" if reading.get("drill_vmid") != 0.0 else None

    def proxmox_is_not_ready(self):
        """What `read` or `create` would fail for and what other work ends: (a word, what belongs to it), or (None, {}). The token has not
        its rights on the template yet: a run of `identity` sets them. Or it sees a VM that is neither the gate's nor an agent's nor the
        template, the applier's test VM above all: the pool's plan removes it. An agent's VM stays, so nobody waits for it: `read` ends
        the run.

        Each of the two questions counts for itself: one that Proxmox refuses, or answers in another form, is nothing to wait for, and
        leaves the other one as it is. Beside the test VM `read` fails, whatever became of the question for the rights."""
        def ask(path, params):
            try:
                return self.pve.request("GET", path, params)
            except Failure as failure:
                if passing(failure, busy=True):
                    raise
                return None

        template = f"/vms/{self.template}"
        try:
            held, seen = ask("/access/permissions", {"path": template}), ask("/cluster/resources", {"type": "vm"})
        except Failure:
            return "proxmox_does_not_answer", {}
        if isinstance(held, dict) and isinstance(held.get(template, {}), dict):
            # A token may always ask for itself. A right that comes from the pool has the value 0 here: what counts is its name.
            missing = [right for right in TEMPLATE_RIGHTS if right not in held.get(template, {})]
            if missing:
                return TEMPLATE_NOT_GRANTED, {"missing": missing}
        others = {row["vmid"] for row in (seen if isinstance(seen, list) else []) if isinstance(row, dict)
                  and type(row.get("vmid")) is int and row.get("pool") != self.pool} - {self.template, *self.pve.vmids}
        return (OTHER_VM_SEEN, {"vmids": sorted(others)[:20]}) if others else (None, {})

    def wait_to_begin(self):
        """The pull request of a run may be merged before the last of what it needs is there: R0's verdict in Prometheus, the end of
        the drill on the host, the token's rights on the template, the removal of the test VM. Nothing is started meanwhile.

        ONLY R0'S VERDICT CAN END THE RUN HERE: no later step asks for it. After every other vain wait the run goes on, and the steps
        judge: `read` fails without VM.Audit on the template or beside the test VM, `verbs` looks at the host and its drill, and without
        VM.Clone Proxmox refuses the clone of `create`. So an answer of Proxmox that is taken for something else than it is costs the
        wait and not the run. What it waited for is in the log. While Proxmox is still away `host` ends the run before `read`, with the
        failure's code in the record. A look asks Proxmox only when R0 and the drill are over."""
        seconds, = numbers(self.section, "gate", "r0_wait_seconds")
        clock, said = Clock(seconds, self.poll), None
        while True:
            reason, detail = self.r0_is_not_over(), {}
            if reason is None:
                reason, detail = self.proxmox_is_not_ready()
            if reason is None:
                return
            if (reason, detail) != said:
                emit("gate_waiting", reason=reason, seconds=seconds, **detail)
            said = reason, detail
            try:
                clock.wait(reason)
            except Failure:
                if reason == R0_NOT_PASSED:
                    raise Failure(reason) from None
                return

    def kept(self):
        """The second VM, whose guest answers: what the token may do in it, R0's network rows, the reboot from inside, and the
        disk step beside it. The CLI sees that the VM went off and watches for a moment; that it stays off is watched here,
        while the disk step uses the time with VMs of its own."""
        named = self.keep(2)
        if named is None or not self.ask("guest", *named, "--dispatch", str(uuid.uuid4()), *self.waiting()):
            return False
        vmid = int(named[0])
        # Both readings while this VM is up and nobody else asks, as in R0: the numbers have to come out exactly, and what a
        # guest sends while it boots is none of the rows'.
        rounds = self.outer.rounds(self.look, lambda turn: self.network(vmid))[-1]
        verdict, short = rounds[-1]["exit_code"], rounds[-1]["short"]
        if not self.step("network", verdict == 0, exit=verdict, **({} if verdict == 0 else {"asked": self.asked, "rounds": rounds})):
            return False
        if not self.step("outer", not short, rounds=rounds, exact_in_round=self.outer.exact_in(rounds), **({"short": short} if short else {})):
            return False
        ok, detail = self.answer("reboot", *named, *self.waiting(), "--watch-seconds", str(SHORT_WATCH_SECONDS))
        off_since = time.monotonic()
        if not ok:
            return self.step("reboot", False, **detail)

        def stayed():
            return int(time.monotonic() - off_since)

        try:
            self.disk(vmid)
            while True:
                watched = stayed() >= REBOOT_WATCH_SECONDS
                if self.stays_off(vmid) and watched:
                    break
                self.on_time()
                time.sleep(self.look_every)
        except Failure as failure:
            if failure.code != CAME_BACK:
                raise
            power_off(self.pve, vmid, self.off, self.poll)
            return self.step("reboot", False, **{**detail, "code": CAME_BACK}, stayed_stopped_seconds=stayed())
        self.step("reboot", True, **detail, stayed_stopped_seconds=stayed())
        return self.ask("drop", *named, "--dispatch", str(uuid.uuid4()))

    def stays_off(self, vmid):
        """Whether Proxmox answered that the VM is off. A VM that came back is a failure of its own; an API that does not answer
        for a moment is neither."""
        self.looked = time.monotonic()
        try:
            state = power_state(self.pve, vmid)
        except Failure as failure:
            if not passing(failure, busy=True):
                raise
            return False
        if state != "stopped":
            raise Failure(CAME_BACK)
        return True

    def network(self, vmid):
        """R0's network rows on the VM that the provider made, in the same requests: the probe's exit code (the first that is
        not 0), `failed` when the guest refused to run it, or None when nothing came. `asked`: the rows of the last request.

        The provider's token may write a file in the guest and read none (identity.yaml), so the report stays there. The
        exit code comes out as the NAME of a directory that the guest's runner makes beside its result: the guest agent
        takes a write into a directory that is there and refuses one into a directory that is not. relay's own disk step
        reads its result the same way."""
        section = self.section["network"]
        results = _need(section, "result_dir", str, "gate.network", GUEST_PATH)

        def there(run, code):
            try:
                write_guest(self.pve, vmid, f"{results}/{run}.exit-{code}/seen", b"seen\n")
                return True
            except ApiStatus as error:
                if error.status < 500:
                    raise
                return False

        requests = network_requests(probe_inputs(section, "gate.network"), "gate.network")
        clock = Clock(*numbers(section, "gate.network", "deadline_seconds", "poll_seconds"))  # for both
        clock.look = self.look
        for suffix, inputs in requests:
            run = f"network-{uuid.uuid4().hex[:12]}{suffix}"
            if any(there(run, code) for code in PROBE_EXITS):
                raise Failure("guest_write_proves_nothing")
            send_probe(section, "gate.network", self.pve, vmid, run, probe_pin(self.config)[1], inputs)
            found, self.asked = [], inputs[2]
            while not found:
                found = [code for code in PROBE_EXITS if there(run, code)]
                try:
                    if not found:
                        clock.wait("network_verdict")
                except Failure as failure:
                    if failure.code != "timeout":
                        raise
                    return None
            if found[0] != 0:
                return found[0]
        return 0

    def disk(self, beside):
        """A workspace disk goes from a VM that is destroyed to a new one. The CLI makes and starts both by itself, so what
        a start needs is asked for as long as it runs. `beside`: the VM that must stay off meanwhile."""
        wait, deadline = numbers(self.section, "gate", "guest_wait_seconds", "vm_deadline_seconds")

        def look():
            self.on_time()
            if time.monotonic() - self.looked >= self.look_every:
                self.stays_off(beside)
            self.heat.look_as_before_a_start()

        self.on_time()
        self.heat.may_start(wait=True)
        self.cli.look = look
        # The guest's own probe writes and compares the content, so it is named by its hash like everywhere else.
        self.ask("disk", "--live", "--probe-sha256", probe_pin(self.config)[1], "--deadline-seconds", str(int(deadline)),
                 "--wait-seconds", str(int(wait)))
        self.cli.look = self.on_time

    def host(self):
        """The host's version, read from the host and handed to the CLI, which reads it again. It is in the record: a
        gate that passed on one version says nothing of another."""
        answer = self.pve.request("GET", "/version")
        version = str(answer.get("version")) if isinstance(answer, dict) else ""
        parts = PVE_VERSION.match(version)
        if not parts or not OLDEST_PVE <= tuple(int(part) for part in parts.groups()) < (OLDEST_PVE[0] + 1,):
            return self.step("read", False, code="proxmox_version_not_read_for", **({"version": version} if parts else {}))
        return self.ask("read", "--pve-version", version, detail={"version": version})

    def all(self):
        """Nothing is started after a step that shows that the host, the CLI or the template is not as it must be."""
        self.sweep()
        self.wait_to_begin()
        self.begin()
        self.cli.look, late = self.on_time, {}
        try:
            if self.host() and self.verbs():
                self.kept()
        except Failure as failure:
            if failure.code != OUT_OF_TIME:
                raise
            late = {"code": OUT_OF_TIME, "run_seconds": self.seconds}
        self.cli.look = None
        left = self.sweep()
        gone = time.time()  # after the last destroy
        self.step("nothing_left", left == 0 and not late, removed=left, **late)
        if all(step["ok"] for step in self.steps):  # a run that failed is not kept waiting: the alert speaks of its disks
            self.volumes(gone)

    def volumes(self, gone):
        """No disk is left behind either. A destroy can end well and leave one, and Proxmox's pool does not show it. The host's own
        pull counts them, every five minutes; the run passed only with a count that began after its last destroy, and that is 0.
        This wait has a time of its own: it is no work of the run."""
        seconds, = numbers(self.section, "gate", "volumes_wait_seconds")
        clock, why = Clock(seconds, self.poll), None
        while True:
            said = self.outer.disks()
            if said is None:
                why = "no_count_of_the_host"
            elif said[0] < gone + self.outer.SKEW_SECONDS:
                why = "no_count_since_the_last_destroy"
            elif said[1] < 0:
                why = "disks_not_counted"
            else:
                return self.step("volumes", said[1] == 0, left=said[1])
            try:
                clock.wait("volumes")
            except Failure:
                return self.step("volumes", False, code=why)

    def passed(self):
        return all(step["ok"] for step in self.steps) and {step["step"] for step in self.steps} == set(GATE_CLAUSES)


def proof_command(section):
    """The command of the proof and what its environment has beside the site's values."""
    argv, extra = section.get("proof_argv"), section.get("proof_env")
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
        raise Refusal("config_invalid", path="gate.proof_argv")
    if not isinstance(extra, dict) or not all(
            re.match(r"^[A-Z][A-Z0-9_]{0,63}$", str(k)) and isinstance(v, str) and v for k, v in extra.items()):
        raise Refusal("config_invalid", path="gate.proof_env")
    return argv, extra


def forbidden_proof(section, site, config, vmid):
    """pve-403-proof.sh with the test token: every probe must be refused with exactly 403.

    The script reads the token from the file named in its environment; the value is in neither the arguments
    nor the environment. Its report holds statuses and its own words, never a response body.
    """
    argv, extra = proof_command(section)
    env = {
        "PATH": os.environ.get("PATH", ""), **extra,
        "PVE_ORIGIN": site["origin"].rstrip("/"), "PVE_CA_FILE": config["proxmox"]["ca_file"],
        "PVE_TOKEN_FILE": section["token_file"], "NODE": site["node"], "SCRATCH_VMID": str(vmid),
        "TEMPLATE_VMID": str(site["build_vmid"]),
    }
    try:
        code, stdout = Command().finish(argv, PROOF_SECONDS, env=env)
    except NotDone:
        return 127, ""
    return code, stdout.decode("utf-8", "replace")[:MAX_STORED_BYTES // 4]

def gate_cli_config(config, site, image):
    """The CLI's configuration: what scripts/relay_agent_site.py wrote, with the template the image build published and
    the CA. It must be of the node, the API and the template that the applier applies."""
    committed = load_json(_need(config["gate"], "cli_config_file", str, "gate"), "gate_cli_config")
    template, digest = image.get("template_name", ""), image.get("image_digest", "")
    if not NAME.match(template) or not SHA256.match(digest):
        raise Refusal("image_not_published")
    try:
        proxmox = committed["proxmox"]
        band = proxmox["scope"]["vmidBand"]
        same = (proxmox["origin"], proxmox["scope"]["nodes"]) == (
            site["origin"].rstrip("/"), {site["node"]: {"template": site["build_vmid"]}})
        sound = (type(band["min"]) is type(band["max"]) is int and 100 <= band["min"] <= band["max"] < band["min"] + 1000
                 and not band["min"] <= site["build_vmid"] <= band["max"]
                 and POOL.match(proxmox["scope"]["pool"]) and str(uuid.UUID(committed["siteId"])) == committed["siteId"])
    except (KeyError, TypeError, ValueError, AttributeError):
        raise Refusal("gate_cli_config_invalid") from None
    if not sound:
        raise Refusal("gate_cli_config_invalid")
    if not same:
        raise Refusal("gate_cli_config_of_another_site")
    return {**committed, "image": {"ref": template, "digest": digest},
            "proxmox": {**proxmox, "caFile": config["proxmox"]["ca_file"]}}


def gate_r1(config):
    """With the provider's TEST token and no other. The token of the applier is not in this pod."""
    section = config["gate"]
    run = run_id(config)
    r0_run = os.environ.get("RELAY_AGENT_JOB_R0_RUN_ID", "")
    if r0_run == UNSET_RUN_ID or not RUN_ID.match(r0_run):
        raise Refusal("r0_run_id_unset")
    _, pin = probe_pin(config)
    configmap, namespace = (_need(section, key, str, "gate", NAME) for key in ("configmap", "namespace"))
    token_file = _need(section, "token_file", str, "gate")
    # Every setting that a step reads later is read here: a mistake in one uses up no run id and makes no VM.
    _need(section, "deadline_seconds", int, "gate")
    numbers(section, "gate", "deadline_grace_seconds", "poll_seconds", "vm_deadline_seconds", "guest_wait_seconds", "sweep_seconds",
            "settle_seconds", "r0_wait_seconds", "run_seconds", "wait_start_seconds", "volumes_wait_seconds")
    proof_command(section)
    _need(config["probe"], "configmap", str, "probe", NAME)
    network = section.get("network")
    if not isinstance(network, dict):
        raise Refusal("config_invalid", path="gate.network")
    network_requests(probe_inputs(network, "gate.network"), "gate.network")
    for key in ("request_dir", "result_dir"):
        _need(network, key, str, "gate.network", GUEST_PATH)
    numbers(network, "gate.network", "deadline_seconds", "poll_seconds")
    done = recorded(config, configmap, run, namespace)
    if done is not None:
        return done
    site = site_values(config, "origin", "node", "build_vmid")
    image = read_configmap(config, _need(config["build"], "configmap", str, "build", NAME))
    cli_config = gate_cli_config(config, site, image)
    reports = {}

    def proof(vmid):
        code, reports["proof"] = forbidden_proof(section, site, config, vmid)
        return code

    def record(passed, **more):
        store_configmap(config, configmap, {
            "run_id": run, "passed": "true" if passed else "false", "recorded_at": utcnow(),
            "probe_sha256": pin, "image_digest": image["image_digest"],
            "steps": json.dumps(gate.steps, sort_keys=True), "forbidden_proof_report": reports.get("proof", ""), **more,
        }, namespace)

    with tempfile.TemporaryDirectory(prefix="relay-agent-gate-") as directory:
        cli_file = os.path.join(directory, "cli.json")
        with open(cli_file, "w", encoding="utf-8") as handle:
            json.dump(cli_config, handle)
        cli = Cli(section["cli_argv"], cli_file, token_file)
        cli.require(CLI_NEEDED)
        gate = Gate(config, run, site, cli, cli_config, IMAGE_DIGEST_LINE + image["image_digest"], proof,
                    r0_mark(r0_run, image["image_digest"], _need(config["outer"], "table_id", int, "outer"), pin))
        emit("gate_started", run_id=run)
        try:
            # A run that began has failed until its end says otherwise, also one that is killed.
            record(False, ended_by="not_ended")
            gate.all()
            # In here, so that the record names what ended the run also when that comes while the verdict is written.
            # A `true` is never undeserved: it is written only when every step is good and nothing is left. The later record wins, and
            # when that one does not land, a `true` that stands beside a failed exit is acceptable.
            passed = gate.passed()
            record(passed)
        except BaseException as ended:
            cli.look = None
            try:
                emit("gate_swept", removed=gate.sweep())
            except Failure as failure:
                emit("gate_vm_left", code=failure.code)
            try:
                record(False, ended_by=getattr(ended, "code", "unexpected"))
            except (Failure, Refusal) as failure:
                emit("gate_record_not_written", code=failure.code)
            raise
    emit("gate_done", passed=passed, steps=len(gate.steps))
    return 0 if passed else 1


# --- notice --------------------------------------------------------------------------------------------------


# The notice is the Prometheus alert HostNetworkChange, tier `api`
# (kubernetes/apps/infrastructure/monitoring/host-network-change-rules.yaml). It is made of these two labels of the
# notice's own ConfigMap, which kube-state-metrics exports; the value is the change id. This script knows no address
# to send anything to.
CHANGE_BEFORE = "relay-agent-jobs/change-before"
CHANGE_AFTER = "relay-agent-jobs/change-after"
CHANGE_ALERT = "HostNetworkChange"
DELIVERY_SECONDS = 120  # from "Prometheus says it fires" to a delivered message: group_wait 30 s, with room
UNHEARD_MINUTES = 10  # raised this long and still not firing: the run fails, and says so
AFTER_MINUTES = 30  # how long the report after a change stands
STAMP = "%Y-%m-%dT%H:%M:%SZ"


def http_json(url, timeout=30.0):
    """GET, from a Service of this cluster and nowhere else."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "http" or not (parsed.hostname or "").endswith((".svc", ".svc.cluster.local")):
        raise Refusal("url_invalid")
    connection = http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=timeout)
    target = (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")
    try:
        connection.request("GET", target, headers={"User-Agent": "relay-agent-vm-job/1"})
        response = connection.getresponse()
        return response.status, response.read(1024 * 1024)
    except (OSError, http.client.HTTPException):
        raise Failure("transport") from None
    finally:
        connection.close()


def prometheus(section, query):
    """The samples of an instant query, or None when the reading failed."""
    url = section["prometheus_url"].rstrip("/") + "/api/v1/query?" + urllib.parse.urlencode({"query": query})
    try:
        status, raw = http_json(url)
        result = json.loads(raw.decode("utf-8"))["data"]["result"] if status == 200 else None
    except (Failure, ValueError, KeyError, TypeError, UnicodeDecodeError):
        return None
    return result if isinstance(result, list) else None


def spec_digest(spec):
    """Twelve hex of the object's spec without `approvePlan`, which an approval leaves as it was. Two plans of one pin have
    the same id; this tells them apart."""
    body = {key: value for key, value in (spec or {}).items() if key != "approvePlan"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:12]


SPEC_ANNOTATION = "relay-agent-iac/spec-sha256"  # scripts/relay_agent_site.py writes it, Flux applies it
MAX_PLAN_TEXT = 200 * 1024  # a longer plan is not shown in part: it is not offered for approval


def plan_text(namespace, name, plan):
    """(the readable plan the controller stored, why there is none). ConfigMap `tfplan-default-<name>`, key
    `tfplan`, annotation `savedPlan` = the plan's id: read in the sources of tofu-controller v0.17.0 (api/plan);
    a plan over 1 MB is stored in numbered parts, which are not read. (verify)"""
    code, out = kubectl(["--namespace", namespace, "get", "configmap", f"tfplan-default-{name}", "-o", "json"])
    if code != 0:
        return None, "no_readable_plan"
    try:
        document = json.loads(out.decode("utf-8"))
        saved = (document["metadata"].get("annotations") or {}).get("savedPlan")
        text = (document.get("data") or {}).get("tfplan")
    except (ValueError, KeyError, UnicodeDecodeError, AttributeError):
        return None, "readable_plan_malformed"
    if saved != plan:
        return None, "readable_plan_is_another_plan"
    if not isinstance(text, str) or not text.strip():
        return None, "readable_plan_empty"
    if len(text.encode("utf-8")) > MAX_PLAN_TEXT:
        return None, "readable_plan_too_long"
    # The controller hides what a module marks sensitive. A text that still looks like it holds a credential is withheld
    # whole: it would be published to the LAN and to the forge.
    if CREDENTIAL_SHAPED.search(text) or TOKEN_SHAPED.search(text):
        return None, "readable_plan_holds_a_credential"
    return text, None


def pending_plans(section):
    """(pending, approved_idle): the Terraform objects of the list whose plan waits for approval, and those
    that still carry an approval while no plan waits (the approval has to be cleared by a commit: with a
    pinned source it would approve the next plan of the same pin too). Read, never written.

    AN OBJECT THAT IS NOT THERE HAS NO PLAN YET. The VM objects are made only after the SDN is applied, and the SDN is
    applied only after this Job announced and reported its plan. A teardown removes them first."""
    found, idle = [], []
    for row in section["terraform"]:
        document = terraform_object(row, "notice.terraform")
        if document is None:
            continue
        status, spec = document.get("status") or {}, document.get("spec") or {}
        # tofu-controller: `status.plan.pending` names the plan that waits for `spec.approvePlan`. (verify)
        plan = (status.get("plan") or {}).get("pending") if isinstance(status.get("plan"), dict) else None
        if isinstance(plan, str) and re.match(r"^[A-Za-z0-9._-]{1,128}$", plan):
            meta = document.get("metadata") or {}
            annotated = (meta.get("annotations") or {}).get(SPEC_ANNOTATION)
            # `lastPlannedGeneration` is written with the pending plan: another value means that the object
            # changed after that plan was made, and a new plan is on its way. (verify)
            generation = meta.get("generation")
            found.append({"namespace": row["namespace"], "name": row["name"], "plan": plan,
                          "spec": spec_digest(spec), "network_change": row.get("network_change") is True,
                          "current": generation is not None and status.get("lastPlannedGeneration") == generation,
                          "spec_sha256": annotated if isinstance(annotated, str) else ""})
        elif spec.get("approvePlan") not in (None, "", "disable"):
            idle.append(f"{row['namespace']}/{row['name']}")
    return found, idle


def guard_ready(section):
    """(ready, reporting): how many hosts export the SDN guard metric and how many of them say ready, from the
    in-cluster Prometheus. None when the reading failed."""
    return guard_count(prometheus(section, section["guard_query"]))


def guard_count(result):
    try:
        return None if result is None else (sum(1 for sample in result if float(sample["value"][1]) == 1.0), len(result))
    except (ValueError, KeyError, TypeError, IndexError):
        return None


def image_reading(section, labels):
    """What the review has to know about the image: {"state", "release", "ubuntu", "packages", "applied_sequence"}. The first four are
    LABELS of its ConfigMap, None when that cannot be read. `state` is `none` while no build was started; `ubuntu` and `packages` are
    the two days of the last template (image_days), None while no run has said them. `applied_sequence` is the release that the host
    which writes the build seed has applied, or None: Prometheus says it."""
    said = {key: (labels or {}).get(key) or None for key in (IMAGE_STATE, IMAGE_RELEASE, IMAGE_UBUNTU, IMAGE_PACKAGES)}
    out = {"state": None if labels is None else said[IMAGE_STATE] or "none", "release": said[IMAGE_RELEASE],
           "ubuntu": said[IMAGE_UBUNTU], "packages": said[IMAGE_PACKAGES], "applied_sequence": None}
    rows = prometheus(section, section["applied_query"])
    try:
        if rows is not None and len(rows) == 1 and float(rows[0]["value"][1]) >= 1:
            out["applied_sequence"] = int(float(rows[0]["value"][1]))
    except (ValueError, OverflowError, KeyError, TypeError, IndexError, AttributeError):
        pass
    return out


def guard_refusal(reading, expected):
    """Why no notice may be sent for a network-changing plan, or None. An SDN apply reloads networking on every Proxmox host:
    each must report its guard ready, and one that reports nothing is a refusal too."""
    if reading is None:
        return "guard_reading_failed"
    ready, reporting = reading
    if reporting != expected:
        return "guard_hosts_not_reporting"
    if ready != expected:
        return "guard_not_ready"
    return None


def change_id_of(plan, now):
    """The name of one change: a label value of Kubernetes, at most 63 characters."""
    return f"sdn-{plan[:40].rstrip('-._')}-{now.strftime('%Y%m%dT%H%MZ')}"


def alert_fires(section, change_id):
    """True when Prometheus fires the notice of CHANGE_ID, so that Alertmanager has it. A failed reading is a no."""
    return bool(prometheus(section, f'ALERTS{{alertname="{CHANGE_ALERT}",alertstate="firing",phase="before",tier="api",'
                                    f'change_id="{change_id}"}}'))


def built_image(name, record, prefix):
    """What the image build published about the template that stands: {"template_name", "image_digest", "relay_commit"},
    or None while no build has ended well. Of these scripts/relay_agent_plan_review.py makes a pull request, so each has its form: the
    name is PREFIX and twelve digits, as `build_or_wait` makes it. A build writes the state `template` and the three in one, so neither
    is there without the other. The record as Flux made it has no data and no state. Every other record is a fault, and ends here as
    `image_record_invalid`: the caller takes a Failure and nothing else, and then reports the plans all the same."""
    metadata, data = record["metadata"], record["data"]  # read_object gives both, and {} for the one that the object does not have
    labels = metadata.get("labels") or {}
    if not metadata or not isinstance(labels, dict):
        raise Failure("image_record_invalid", name=name, key="metadata")
    image = {key: data.get(key) for key in ("template_name", "image_digest", "relay_commit")}
    state, nothing = labels.get(IMAGE_STATE), all(value is None for value in image.values())
    if nothing and state in (None, BUILDING, FAILED):
        return None
    if nothing or state not in IMAGE_STATES:
        raise Failure("image_record_invalid", name=name, key=IMAGE_STATE)
    for key, shape in zip(image, (re.compile(re.escape(prefix) + "-[0-9a-f]{12}"), SHA256, COMMIT)):
        if not isinstance(image[key], str) or not shape.fullmatch(image[key]):
            raise Failure("image_record_invalid", name=name, key=key)
    return image


def notice(config):
    section = config["notice"]
    configmap = _need(section, "configmap", str, "notice", NAME)
    minutes = _need(section, "notice_minutes", int, "notice")
    _need(section, "applied_query", str, "notice")
    expected = _need(section, "guard_hosts_expected", int, "notice")
    if minutes < 10 or not 1 <= expected <= 64:
        raise Refusal("config_invalid", path="notice")
    if sum(1 for row in section["terraform"] if isinstance(row, dict) and row.get("network_change") is True) > 1:
        raise Refusal("config_invalid", path="notice.terraform")  # one label, so one announced change at a time
    image_configmap = _need(section, "image_configmap", str, "notice", NAME)
    prefix = _need(config.get("build") or {}, "template_name_prefix", str, "build", NAME)
    report_configmap = _need(section, "report_configmap", str, "notice", NAME)
    report_namespace = _need(section, "report_namespace", str, "notice", NAME)
    pending, approved_idle = pending_plans(section)
    reading = guard_ready(section)
    ready = None if reading is None else f"{reading[0]} of {reading[1]}"
    refusal = guard_refusal(reading, expected)
    emit("notice_scan", pending=len(pending), guard_ready_hosts=ready, guard_hosts_expected=expected,
         network_changes=sum(1 for p in pending if p["network_change"]), approvals_to_clear=approved_idle)
    stored = read_configmap(config, configmap)
    now = datetime.datetime.now(datetime.timezone.utc)

    def stored_map(key):
        try:
            value = json.loads(stored.get(key) or "{}")
        except ValueError:
            value = {}
        return value if isinstance(value, dict) else {}

    def minutes_since(stamp):
        try:
            then = datetime.datetime.strptime(stamp, STAMP).replace(tzinfo=datetime.timezone.utc)
        except (TypeError, ValueError):
            return float("inf")
        return (now - then).total_seconds() / 60

    notices, refusals, ended = stored_map("notices"), stored_map("refusals"), stored_map("ended")
    before = (json.dumps(notices, sort_keys=True), json.dumps(refusals, sort_keys=True),
              stored.get("approvals_to_clear") or "[]", json.dumps(ended, sort_keys=True))
    if ended and minutes_since(ended.get("ended_at")) >= AFTER_MINUTES:
        ended = {}
    live = {f"{p['namespace']}/{p['name']}/{p['plan']}/{p['spec']}" for p in pending}
    for key in [k for k in refusals if k not in live]:
        del refusals[key]
    for key in [k for k in notices if k not in live]:  # the plan was applied or replaced
        change_id = notices.pop(key).get("change_id")
        ended = {"change_id": change_id, "ended_at": now.strftime(STAMP)}
        emit("notice_ended", change_id=change_id)
    refused, unheard, waiting = 0, None, False
    for plan in (p for p in pending if p["network_change"]):
        key = f"{plan['namespace']}/{plan['name']}/{plan['plan']}/{plan['spec']}"
        entry = notices.get(key)
        if entry is not None and entry.get("earliest_apply"):
            continue
        if refusal is not None:
            # No notice, so no `earliest_apply`: the reviewer of an approval commit finds a refusal here. One that was
            # raised already is not completed.
            refusals[key] = {"refused_at": refusals.get(key, {}).get("refused_at") or now.strftime(STAMP),
                             "reason": refusal, "guard_ready_hosts": ready, "guard_hosts_expected": expected}
            refused += 1
            emit("notice_refused", terraform=plan["name"], reason=refusal, guard_ready_hosts=ready,
                 guard_hosts_expected=expected)
            continue
        refusals.pop(key, None)
        if entry is None:
            # This run raises the alert. The ten minutes begin in a later one, which has seen it fire.
            notices[key] = {"change_id": change_id_of(plan["plan"], now), "raised_at": now.strftime(STAMP)}
            emit("notice_raised", terraform=plan["name"], change_id=notices[key]["change_id"])
        elif alert_fires(section, entry["change_id"]):
            earliest = now + datetime.timedelta(minutes=minutes, seconds=DELIVERY_SECONDS)
            entry.update(noticed_at=now.strftime(STAMP), earliest_apply=earliest.strftime(STAMP), guard_ready_hosts=ready)
            emit("notice_fires", terraform=plan["name"], change_id=entry["change_id"], earliest_apply=entry["earliest_apply"])
        else:
            waiting = True  # the labels are written again below, in case they were lost
            emit("notice_not_firing", terraform=plan["name"], change_id=entry["change_id"], raised_at=entry.get("raised_at"))
            if minutes_since(entry.get("raised_at")) >= UNHEARD_MINUTES:
                unheard = entry["change_id"]
    after = (json.dumps(notices, sort_keys=True), json.dumps(refusals, sort_keys=True),
             json.dumps(sorted(approved_idle)), json.dumps(ended, sort_keys=True))
    if after != before or waiting:
        labels = {CHANGE_BEFORE: entry["change_id"] for entry in notices.values()}
        if ended:
            labels[CHANGE_AFTER] = ended["change_id"]
        store_configmap(config, configmap, {"notices": after[0], "refusals": after[1], "approvals_to_clear": after[2],
                                            "ended": after[3], "updated_at": utcnow()}, labels=labels)
    # After the books, so that it promises nothing they do not hold, and also when the notice was refused: what waits,
    # its text, and what the books say about it. scripts/relay_agent_plan_review.py turns it into pull requests.
    rows = []
    for plan in pending:
        key = f"{plan['namespace']}/{plan['name']}/{plan['plan']}/{plan['spec']}"
        text, missing = plan_text(plan["namespace"], plan["name"], plan["plan"])
        rows.append({"namespace": plan["namespace"], "name": plan["name"], "plan": plan["plan"],
                     "spec_sha256": plan["spec_sha256"], "current": plan["current"],
                     "network_change": plan["network_change"], "text": text, "text_missing": missing,
                     "earliest_apply": notices.get(key, {}).get("earliest_apply"),
                     "guard_ready_hosts": notices.get(key, {}).get("guard_ready_hosts"),
                     "refusal": refusals.get(key, {}).get("reason")})
    # ONE read for all that is said of the image. A build writes its name, its digest, its state and its days together, and a build can
    # end at any moment: two reads could give the name of one template with the days of the next.
    # Before the first build the record is there and empty. The unit that runs this has it among its objects (probe-config.yaml), and Flux
    # makes it again when somebody deletes it. So one that is not there is a fault like any other of the reading, and never `none`.
    labels = image = broken = None
    try:
        record = read_object(config, image_configmap)
        labels = record["metadata"].get("labels") or {}
        image = built_image(image_configmap, record, prefix)
    except Failure as failure:
        # The plans are reported all the same. Of the image nothing is: a state beside no name would say that there is none.
        labels, broken = None, failure
    # `guard_refusal` is NOW's reading, also for a plan that was announced earlier: a host that stopped
    # reporting since then holds the approval back.
    report = {"version": 1, "updated_at": utcnow(), "plans": rows, "guard_refusal": refusal,
              "approvals_to_clear": sorted(approved_idle), "image": image_reading(section, labels), "built_image": image}
    store_configmap(config, report_configmap, {"approvals.json": json.dumps(report, sort_keys=True)},
                    namespace=report_namespace, part_of="relay-agent-release")
    emit("notice_done", open_notices=len(notices), refused=refused)
    # The run FAILS: a pending network change that may not be announced, or whose notice nobody can have heard, is a
    # state somebody has to see.
    if refused:
        raise Failure("notice_refused", plans=refused, reason=refusal)
    if unheard:
        raise Failure("notice_unheard", change_id=unheard, minutes=UNHEARD_MINUTES)
    if broken:
        raise broken
    return 0


# --- entry ---------------------------------------------------------------------------------------------------

class QuietParser(argparse.ArgumentParser):
    def error(self, message):
        raise SystemExit(2)


def terminated(_signal, _frame):
    """The test VM is told to power off, and a lease is given back, before this process goes. Python drops an exception that
    is raised while an object is taken away (a connection that nobody closed), a signal's too, and before 3.13 it does not
    always say so. The end of the pod must not get lost: it is raised again every moment until something handles it."""
    signal.setitimer(signal.ITIMER_REAL, 0.05)
    UNDISTURBED.due = True
    if not UNDISTURBED.depth:
        end_of_pod()


def swallowed(lost):
    """What Python has to say of an exception that it dropped. The end of the pod is raised again, so nothing is lost."""
    if lost.exc_type is not Terminated:
        sys.__unraisablehook__(lost)


COMMANDS = {"build": build, "probe": probe, "gate-r1": gate_r1, "notice": notice}


def main(argv=None):
    parser = QuietParser(description=__doc__.split("\n")[0], add_help=False)
    parser.add_argument("command", choices=sorted(COMMANDS))
    parser.add_argument("--config", required=True)
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        # Not echoed: an argument nobody asked for may be a pasted secret.
        emit("refused", code="usage")
        return 2
    signal.signal(signal.SIGTERM, terminated)
    signal.signal(signal.SIGALRM, terminated)
    sys.unraisablehook = swallowed
    try:
        return COMMANDS[args.command](load_config(args.config, args.command))
    # Each block below first ignores the timer's signal: the end of the pod is handled there, also when what came to it is a failure
    # of the clean-up. Behind the block, before the timer is stopped, the signal would raise the end again where nothing takes it.
    except Refusal as refusal:
        signal.signal(signal.SIGALRM, signal.SIG_IGN)
        emit("refused", code=refusal.code, **refusal.detail)
        return 2
    except Failure as failure:
        signal.signal(signal.SIGALRM, signal.SIG_IGN)
        emit("failed", code=failure.code, **failure.detail)
        return 1
    except Terminated as ended:
        signal.signal(signal.SIGALRM, signal.SIG_IGN)
        emit("failed", code=ended.code)
        return 1
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


if __name__ == "__main__":
    sys.exit(main())
