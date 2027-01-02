"""The in-cluster Jobs' driver, kubernetes/apps/relay-agent-jobs/relay_agent_vm_job.py (relay#1051; docs/runbooks/relay-agent-jobs.md).

    python3 -m unittest scripts.tests.test_relay_agent_vm_job -v

The script runs as a child process against an in-process fake of the Proxmox API on 127.0.0.1, served over TLS
with a throwaway CA made by the `openssl` command for this run. `kubectl` and the relay CLI are stubs; each test
ABORTS unless the stub is the first one on PATH. The heat guard reads a fake Prometheus on 127.0.0.1. The token file is
on /dev/shm, because the script refuses a token that is not on a memory-backed file system.

It talks to nothing else: no Proxmox, no cluster, no estate address. It needs Linux (the mount table) and the
`openssl` command, and is skipped where either is missing.
"""
import ast
import base64
import calendar
import contextlib
import copy
import datetime
import hashlib
import http.server
import importlib.util
import io
import itertools
import json
import os
import pathlib
import re
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.parse
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "kubernetes/apps/relay-agent-jobs/relay_agent_vm_job.py"
sys.path[:0] = [str(ROOT / "scripts"), str(SCRIPT.parent)]
sys.path.insert(0, str(ROOT / "scripts/tests"))
import relay_agent_vm_job as job  # noqa: E402
import test_relay_agent_host_heat as heat_fakes  # noqa: E402  (its fake Prometheus and its series, no test of it)

RUNNABLE = sys.platform.startswith("linux") and os.path.isdir("/dev/shm") and shutil.which("openssl")
NODE = "ai-node3"  # the only node the driver starts a VM on
POOL = "sample-build"
BUILD_VMID = 990001  # sample ids: the estate's band is the owner's decision and is not in this repository
TEST_VMID = 990002
COMMIT = "a" * 40
PROBE_PATH, PROBE_SHA256 = "/opt/relay/guest/fleet-parity-probe.mjs", "5c" * 32
RELAY_COMMIT = "b" * 40
DIGEST = hashlib.sha256(b"manifest").hexdigest()
IMAGE_SHA256 = hashlib.sha256(b"cloud image").hexdigest()
UBUNTU = "https://cloud-images.ubuntu.com/releases/noble/release-{}/ubuntu-24.04-server-cloudimg-amd64.img"
SEED_VERSION = "seed-1"
STATE = "20261224T000000Z"  # a state of Ubuntu's archives that the site may ask for
# What kubernetes/infra/relay-agent-template writes: sha256(jsonencode({image_sha256, seed_version, source_commit})).
MARKER = "relay-image-inputs=" + hashlib.sha256(
    ('{"image_sha256":"%s","seed_version":"%s","source_commit":"%s"}' % (IMAGE_SHA256, SEED_VERSION, COMMIT)).encode()
).hexdigest()
TEMPLATE_NAME = "relay-agent-vm-" + MARKER.split("=")[1][:12]
AGENT_POOL = "sample-agents"
BUILD_DESCRIPTION = "relay-agent-vm build VM, not yet a template. " + MARKER
# The build VM as the applier made it: the image's disks, the cloud-init drive and snippet, and the relay release's disk.
BUILD_CONFIG = {"description": BUILD_DESCRIPTION, "scsi0": "local-lvm:vm-1-disk-0,size=60G", "scsi2": "local-lvm:vm-1-disk-2",
                "scsi3": "local-lvm:vm-1-disk-3,ro=1", "ide2": "local-lvm:vm-1-cloudinit,media=cdrom",
                "cicustom": "user=snippets:snippets/seed.yaml", "protection": 1,
                "net0": "virtio=BC:24:11:00:00:01,bridge=sample0,firewall=1"}
FIREWALL = {"options": {"enable": "1", "policy_in": "DROP", "policy_out": "DROP", "macfilter": "1", "ndp": "0", "radv": "0"},
            "rules": [{"type": "group", "action": "relay-agent-egress", "enable": "1"}]}
TEST_MARKER = "relay-image-digest=" + DIGEST
TEST_DESCRIPTION = "relay-agent-vm R0/R1 test VM. Holds no secret. " + TEST_MARKER
TOKEN = "automation@pve!sample=" + "0f" * 16  # a made-up value of the token's shape
OTHER_VMID = 990077
PUBLISHED = {"template_name": TEMPLATE_NAME, "image_digest": DIGEST}  # what the image build stored
TEST_TOKEN = "test@pve!gate=" + "a5" * 16  # the gate's own, for the agent pool
# Made-up values of the forms that OpenBao gives by itself (service, batch and recovery token), and of the other one it knows.
OPENBAO_TOKENS = ("s." + "aB3" * 8, "b." + "aB3-xY_" * 12, "r." + "aB3" * 8, "hvs." + "A" * 30, "hvb." + "aB3-xY_" * 12)
GATE_NAMESPACE = "relay-agent-gate"
GATE_SITE = "5c000000-0000-4000-8000-000000000001"
GATE_BAND = (990080, 990099)
CREATED, KEPT, DISK = 990083, 990082, 990084  # slot 1 with the ordinals 1 and 2, and what `gate disk` makes first
UPID = "UPID:ai-node3:0001:0002:0003:qmstart:990001:automation@pve!sample:"
RESULT_FILE = "/run/relay-agent-vm-build/result.json"
ACK_FILE = "/run/relay-agent-vm-build/ack"
REQUEST_DIR = "/run/relay-agent-vm-probe/request"
RESULT_DIR = "/run/relay-agent-vm-probe/result"

GOOD_RESULT = {
    "version": 1, "state": "done", "step": "wait-ack", "source_commit": COMMIT, "relay_commit": RELAY_COMMIT,
    "inputs_sha256": hashlib.sha256(b"inputs").hexdigest(), "manifest_sha256": DIGEST, "role_rc": 0,
    "image_check_rc": 0, "image_check_summary": "relay-agent-vm-image-check: 41 checks, 0 failed",
    "tools_parity_rc": 0, "tools_parity_summary": "tools-parity: 23 tools, 0 failed", "cache_disk": "absent",
    "started_at": "2026-12-25T10:00:00Z", "finished_at": "2026-12-25T10:40:00Z", "apt_snapshot": "none",
}
SEALED_RESULT = {**GOOD_RESULT, "step": "sealed"}
NETWORK_SETTINGS = {"workspace": "/workspace", "network": {"allow": ["sample.invalid:443"], "deny": ["other.invalid:22"]}}
# The rows whose packets the host counts are asked for apart, and give up before an attempt sends its first packet again.
DENIED_SETTINGS = {**NETWORK_SETTINGS, "network": {**NETWORK_SETTINGS["network"], "timeoutMs": 500}}


def openssl(*args, cwd):
    subprocess.run(["openssl", *args], cwd=cwd, check=True, capture_output=True)


def make_ca(directory, name):
    """A throwaway CA and a server certificate for 127.0.0.1, valid until two days from now. They began long ago: the
    client refuses one that begins now when the computer's clock is set back by a moment after it was made."""
    ca = f"{name}-ca"
    for one, subject, extensions, signer in (
            (ca, f"/CN=throwaway {name} CA", "basicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign\n"
             "subjectKeyIdentifier=hash\n", ("-selfsign",)),
            (name, "/CN=127.0.0.1", "subjectAltName=IP:127.0.0.1\n", ("-cert", f"{ca}.crt"))):
        openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", f"{one}.key",
                "-out", f"{one}.csr", "-subj", subject, cwd=directory)
        (directory / f"{one}.txt").touch()
        (directory / f"{one}.cnf").write_text(
            f"[ca]\ndefault_ca=d\n[d]\nnew_certs_dir=.\ndatabase={one}.txt\nrand_serial=yes\ndefault_md=sha256\n"
            f"policy=p\nx509_extensions=e\n[p]\ncommonName=supplied\n[e]\n{extensions}")
        openssl("ca", "-batch", "-notext", "-config", f"{one}.cnf", *signer, "-keyfile", f"{ca}.key",
                "-startdate", "20200101000000Z", "-days", "2", "-in", f"{one}.csr", "-out", f"{one}.crt", cwd=directory)


def refused_by_the_probe(settings):
    """The words with which relay's program (scripts/fleet-parity-probe.mjs, validateConfig) refuses this configuration, or
    None: the rules that a setting of the driver can break. TheRealProbe asks the program itself the same."""
    wait, edge = settings.get("network", {}).get("timeoutMs", 5000), settings.get("edge")
    if type(wait) is not int or not 500 <= wait <= 120_000:
        return "bad value for config key: network.timeoutMs"
    roles = ("relay", "git", "router")
    if edge and len({urllib.parse.urlsplit(edge[role]).hostname.rstrip(".") for role in roles}) < len(roles):
        return "edge.relay, edge.git, edge.router must have three different host names"
    return None


class FakeProxmox:
    """The few endpoints the script uses. Every request is recorded before it is answered."""

    def __init__(self):
        self.calls = []  # (method, path below /api2/json)
        self.version = "9.2.2"
        self.bodies = []  # the decoded parameters of each call
        self.token, self.test_token = TOKEN, TEST_TOKEN
        self.forbid_all = False
        self.forbidden_paths = set()
        self.vms = {}
        self.pool_members = []
        self.ping_failures = 1
        self.results = []  # what result.json holds on each successive read; the last one stays
        self.after_ack = []  # the same, from the ack on; when the last one was read, the guest powers itself off
        self.up_after_seal = 1  # how often the VM is still seen running after that
        self.files = {}
        self.writes = []
        self.probe_answers = None  # the exit code of each mode's request; a mode that is not there gets no answer
        self.report = {"exitCode": 0, "rows": []}
        self.rows = {}  # what the probe says of a row that was asked for by name, "pass" by default; None: nothing
        self.on_start = lambda vmid: None
        self.start_works = self.shutdown_works = self.stop_works = True
        self.slow_start = 0  # how often a VM, or the task of its start, is asked for before it is up
        self.starting = None  # the start that is at work: (its vmid, the VM, how often still)
        self.exitstatus = "OK"  # how a task ends; a start that ends otherwise has started nothing
        self.agent_members = []  # more of the agent pool, beside the VMs of the CLI
        self.stuck_drives = ()  # drives that stay whatever is deleted
        self.deaf = ()  # what a write is accepted for and does not change
        self.hiccups = []  # [method, the path's end, what the body says, how often, the status; 0: the connection is cut]
        self.gate_vms = None  # the directory in which the CLI's stub keeps the VMs of the agent pool
        self.gate_exit = 0  # with what the probe ends in a VM of the gate, or None: never
        self.gate_dirs = set()  # what then exists there
        self.gate_blind = False  # a guest that takes a file wherever it goes
        self.of_gate = False  # whether the last call was for a VM of the gate: a task belongs to the call that made it
        # The test token's rights on the template. They come from its pool, so none is handed down: Proxmox says 0 and not 1.
        self.granted = {"VM.Audit": 0, "VM.Clone": 0}
        self.shown = []  # what that token sees beside the template and the agent pool: the applier's test VM, while it is there

    def add_vm(self, vmid, description, **config):
        self.vms[vmid] = {"status": "stopped", "config": {"name": "sample", "description": description, **config}}
        self.pool_members.append({"vmid": vmid, "type": "qemu", "node": NODE})

    def token_for(self, path, params):
        """The provider's test token is for the agent pool, and the applier's for the build pool: neither for the other."""
        of = re.match(r"/nodes/[^/]+/qemu/([0-9]+)", path)
        if "/tasks/" not in path:
            self.of_gate = path in ("/access/permissions", "/cluster/resources") or params.get("poolid") == AGENT_POOL \
                or bool(of) and GATE_BAND[0] <= int(of[1]) <= GATE_BAND[1]
        return self.test_token if self.of_gate else self.token

    def load(self, vmid):
        if vmid in self.vms:
            return self.vms[vmid]
        try:
            return json.loads((self.gate_vms / f"{vmid}.json").read_text())
        except (OSError, ValueError, TypeError):
            return None

    def save(self, vmid, vm):
        path = self.gate_vms / f"{vmid}.json"
        if vmid not in self.vms and path.exists():
            whole = path.with_suffix(".new")
            whole.write_text(json.dumps(vm))
            os.replace(whole, path)

    def changes(self, vmid=None):
        """What was asked that is no read: (method, the path's end, the parameters)."""
        found = [(method, *(path + "/").split("/", 5)[4:], body) for (method, path), body in zip(self.calls, self.bodies)
                 if method != "GET" and path.startswith(f"/nodes/{NODE}/qemu/")]
        return [(method, end.rstrip("/"), body) for method, of, end, body in found if vmid is None or of == str(vmid)]

    def configure(self, config, params):
        """PUT config, with what this work leans on: a protected VM keeps its disks, a disk that is taken off stays as
        `unusedN` until that is deleted too, and a cloud-init drive goes at once."""
        gone = list(filter(None, params.get("delete", "").split(",")))
        if any(job.DRIVE.match(key) for key in gone) and str(config.get("protection", 0)) == "1":
            return 500
        for key in gone:
            volume = config.get(key)
            if volume is None or key in self.stuck_drives:
                continue
            del config[key]
            if job.DRIVE.match(key) and not key.startswith("unused") and "cloudinit" not in volume:
                config[f"unused{sum(name.startswith('unused') for name in config)}"] = volume.split(",")[0]
        config.update({k: v for k, v in params.items() if k != "delete" and k not in self.deaf})
        return 200

    def firewall(self, vm, method, what, params):
        """The VM's own firewall file: only what was set is answered, and a rule is off unless it says `enable`."""
        held = vm.setdefault("firewall", {"options": {}, "rules": []})
        if method == "GET":
            return 200, ({**held["options"], "digest": "d"} if what == "options" else
                         [{**rule, "pos": pos, "digest": "d"} for pos, rule in enumerate(held["rules"])])
        if "firewall/" + what not in self.deaf:
            if what == "options":
                held["options"].update(params)
            else:
                held["rules"].insert(0, {"enable": 0, **params})
        return 200, None

    def handle(self, method, path, params, authorization):
        self.calls.append((method, path))
        self.bodies.append(params)
        # The version is anybody's who has a token.
        if authorization not in ["PVEAPIToken=" + token for token in (
                (self.token, self.test_token) if path == "/version" else (self.token_for(path, params),))]:
            return 401, None
        if self.forbid_all or path in self.forbidden_paths:
            return 403, None
        if path == "/version":
            return 200, {"version": self.version, "release": "9.2"}
        if path == "/pools":
            members = self.pool_members if params.get("poolid") != AGENT_POOL else [
                {"vmid": int(file.stem), "type": "qemu", "node": NODE} for file in sorted(self.gate_vms.glob("*.json"))
                ] + self.agent_members
            return 200, [{"poolid": params.get("poolid"), "members": members}]
        for hiccup in self.hiccups:
            if hiccup[0] == method and path.endswith(hiccup[1]) and hiccup[2] in str(params) and hiccup[3] > 0:
                hiccup[3] -= 1
                return hiccup[4], None
        if path == "/access/permissions":  # for the token itself, so it takes no right
            return 200, {params.get("path"): self.granted if params == {"path": f"/vms/{BUILD_VMID}"} else {}}
        if path == "/cluster/resources":  # without VM.Audit a VM is left out, and without a right on it a pool is not named
            return 200, [
                *([{"vmid": BUILD_VMID, "type": "qemu", "template": 1}] if "VM.Audit" in self.granted else []),
                *({"vmid": vmid, "type": "qemu", "template": 0} for vmid in self.shown),
                *({"vmid": int(file.stem), "type": "qemu", "pool": AGENT_POOL} for file in sorted(self.gate_vms.glob("*.json"))),
                *({**member, "pool": AGENT_POOL} for member in self.agent_members),
                *([] if params == {"type": "vm"} else [{"type": "storage", "storage": "local"}])]
        if path.startswith(f"/nodes/{NODE}/tasks/"):
            return 200, {"status": "running"} if self.at_work() else {"status": "stopped", "exitstatus": self.exitstatus}
        prefix = f"/nodes/{NODE}/qemu/"
        if not path.startswith(prefix):
            return 200, {"reached": path}
        vmid, _, rest = path[len(prefix):].partition("/")
        vm = self.load(int(vmid))
        if vm is None:
            return 500, None
        if method == "DELETE" and not rest:
            if vm["status"] != "stopped" or str(vm["config"].get("protection", 0)) != "0":
                return 500, None
            (self.gate_vms / f"{vmid}.json").unlink()
            return 200, UPID
        answer = self.of_vm(method, int(vmid), vm, rest, params)
        if method != "GET":
            self.save(int(vmid), vm)
        return answer

    def comes_up(self, vmid, vm):
        vm["status"] = "running"
        if vm.pop("sealed", False):  # an image that starts again: what its build wrote was in memory
            self.files, self.results = {}, []
        self.on_start(vmid)

    def at_work(self):
        """Whether a start is still at work. It is over when it was asked for often enough, and then the VM is up."""
        if self.starting is not None:
            vmid, vm, left = self.starting
            self.starting = (vmid, vm, left - 1) if left else None
            if not left:
                self.comes_up(vmid, vm)
        return self.starting is not None

    def of_vm(self, method, vmid, vm, rest, params):
        if rest == "config" and method == "GET":
            return 200, dict(vm["config"])
        if rest == "config" and method == "PUT":
            return self.configure(vm["config"], params), None
        if rest in ("firewall/options", "firewall/rules"):
            return self.firewall(vm, method, rest.split("/")[1], params)
        if rest == "status/current":
            self.at_work()
            if vm.get("sealed") and vm["status"] == "running":
                if self.up_after_seal <= 0:
                    vm["status"] = "stopped"
                self.up_after_seal -= 1
            return 200, {"status": vm["status"]}
        if rest == "status/start":
            if not self.start_works:
                return 500, None
            if self.slow_start:  # the task of the start is at work, and the VM reads `stopped` until it is done
                self.starting = (vmid, vm, self.slow_start)
            elif self.exitstatus == "OK":
                self.comes_up(vmid, vm)
            return 200, UPID
        if rest in ("status/shutdown", "status/stop"):
            if not (self.shutdown_works if rest == "status/shutdown" else self.stop_works):
                return 500, None
            vm["status"] = "stopped"
            return 200, UPID
        if rest == "template":
            vm["config"]["template"] = 1
            return 200, UPID
        if vm["status"] != "running":
            return 500, None  # the guest agent of a stopped VM does not answer
        if rest == "agent/ping":
            self.ping_failures -= 1
            return (500, None) if self.ping_failures >= 0 else (200, {})
        if rest == "agent/file-read":
            name = params["file"]
            if name == RESULT_FILE and self.results:
                if ACK_FILE in self.files and self.after_ack:
                    self.results, self.after_ack = self.after_ack, []
                document = self.results.pop(0) if len(self.results) > 1 else self.results[0]
                vm["sealed"] = document.get("step") == "sealed"
                return 200, {"content": json.dumps(document)}
            if name in self.files:
                return 200, {"content": self.files[name].decode()}
            return 500, None
        if rest == "agent/file-write":
            if params.get("encode") != "0":
                return 400, None
            content = base64.b64decode(params["content"], validate=True)
            if ".exit-" in params["file"] and not self.gate_blind \
                    and params["file"].rsplit("/", 1)[0] not in self.gate_dirs:
                return 500, None
            self.writes.append((params["file"], content))
            self.files[params["file"]] = content
            request = json.loads(content) if params["file"] == REQUEST_DIR + "/request.json" else {}
            settings = json.loads(self.files[REQUEST_DIR + "/config.json"]) if request else {}
            refused = refused_by_the_probe(settings)
            if request.get("mode") == "agent" and not refused:
                self.outer.probed(settings["network"], request["only"])
            if request and vmid not in self.vms:
                self.run_probe(request, 3 if refused else self.gate_exit)
            if refused:  # it prints its words and no report, and the image's runner says so
                self.files[f"{RESULT_DIR}/{request['run_id']}.json"] = json.dumps(
                    {"version": 2, "state": "done", "run_id": request["run_id"], "report": None, "exit_code": 3}).encode()
            elif request.get("mode") in (self.probe_answers or {}):
                rows = [{"id": row, "status": self.rows.get(row, "pass"), **({"detail": f"why {row} is so"} if row in self.rows else {})}
                        for row in request["only"] if self.rows.get(row, "") is not None]
                self.files[f"{RESULT_DIR}/{request['run_id']}.json"] = json.dumps(
                    {"version": 2, "state": "done", "run_id": request["run_id"],
                     "report": {**self.report, "rows": self.report["rows"] + rows},
                     "exit_code": self.probe_answers[request["mode"]]}).encode()
            return 200, None
        return 501, None

    def run_probe(self, request, code):
        """In a VM of the gate: what the image's runner does, as far as the outside can see it."""
        if code is not None:
            self.gate_dirs.add(f"{RESULT_DIR}/{request['run_id']}.exit-{code}")


def decoded(form):
    """A form or a query as Proxmox reads it (pve-http-server, src/PVE/APIServer/AnyEvent.pm, decode_urlencoded): split at "&" and
    at ";", then each pair at EVERY "=", and what follows a second one is dropped. parse_qsl would keep it, and so hide a value
    that was sent without being encoded."""
    pieces = [pair.split("=") for pair in re.split("[&;]", form) if pair]
    return {urllib.parse.unquote_plus(name): urllib.parse.unquote_plus("".join(rest[:1])) for name, *rest in pieces}


def serve(fake, directory, name):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def answer(self):
            split = urllib.parse.urlsplit(self.path)
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
            params = decoded(split.query or raw)
            status, data = fake.handle(self.command, urllib.parse.unquote(split.path)[len("/api2/json"):], params,
                                       self.headers.get("Authorization"))
            if status == 0:
                self.close_connection = True
                return
            body = json.dumps({"data": data}).encode() if status == 200 else b'{"errors":"refused, with a body"}'
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_PUT = do_DELETE = answer

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(directory / f"{name}.crt", directory / f"{name}.key")
    # The handshake is the business of each connection's own thread: a driver that is ended in the middle of one would
    # hold up every later connection, its own to power the VM off too.
    server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()  # as long as shutdown() waits
    return server


HEAT_STOPS = "relay-agent-vm-heat-stops"
WATCH = "relay-agent-vm-watch"
IMAGE_MAP, R0_MAP, R1_MAP = "relay-agent-vm-image", "relay-agent-vm-parity-r0", "relay-agent-vm-gate-r1"
MADE_AT = "2026-12-25T09:00:00Z"
KUBECTL_STUB = """#!/usr/bin/env python3
# Test stub. Records its arguments. A ConfigMap is a file: `get`, `replace` and a merge `patch` do to it what the API
# server does, a wrong resourceVersion and an object that is not there are refused, and a dry run stores nothing.
import json, os, pathlib, signal, sys, time
state, args = pathlib.Path(os.environ["STUB_STATE"]), sys.argv[1:]
with open(state / "kubectl-calls", "a") as calls:
    calls.write(" ".join(args) + "\\n")


def path(name):
    return state / ("configmap-%s.json" % name)


def store(document):
    name = document["metadata"]["name"]
    document["metadata"]["resourceVersion"] = str(int(document["metadata"].get("resourceVersion", 0)) + 1)
    whole = state / ("new-%d" % os.getpid())
    whole.write_text(json.dumps(document))
    os.replace(whole, path(name))


verb, what = args[2], args[3:]
if verb == "get" and what[0] == "terraforms.infra.contrib.fluxcd.io" and not (state / "terraform-fails").exists():
    found = state / ("terraform-%s.json" % what[1])
    if found.exists():
        print(found.read_text())
    elif "--ignore-not-found" not in what:
        sys.exit(1)
elif verb == "get" and what[0] == "configmap" and path(what[1]).exists():
    print(path(what[1]).read_text())
elif verb == "patch" and what[0] == "configmap" and path(what[1]).exists() \\
        and not (state / ("patch-fails-" + what[1])).exists():
    held, patch = json.loads(path(what[1]).read_text()), json.loads(what[-1])
    assert what[2:] == ["--dry-run=server"] * ("--dry-run=server" in what) + ["--type", "merge", "--patch", what[-1]]
    meta = patch.pop("metadata", {})
    if meta.get("resourceVersion") not in (None, held["metadata"]["resourceVersion"]):
        sys.exit(1)
    held["metadata"].setdefault("labels", {}).update(meta.get("labels", {}))
    data = held.setdefault("data", {})
    for key, value in patch.pop("data", {}).items():
        data.pop(key, None)
        if value is not None:
            data[key] = value
    assert not patch
    if "--dry-run=server" not in what:
        store(held)
elif verb == "replace" and not (state / "replace-fails").exists():
    document, at_the_verdict = json.loads(sys.stdin.read()), state / "at-the-verdict"
    if document["data"].get("passed") == "true" and at_the_verdict.exists():
        if at_the_verdict.read_text() == "it is refused":
            sys.exit(1)
        os.kill(os.getppid(), signal.SIGTERM)  # the pod ends while its last word is written
        time.sleep(0.5)
    (state / "replaced.json").write_text(json.dumps(document))
    held = json.loads(path(document["metadata"]["name"]).read_text())["metadata"]
    document["metadata"].update({key: held[key] for key in ("creationTimestamp", "resourceVersion")})
    store(document)
else:
    sys.exit(1)
"""

CLI_STUB = """#!/usr/bin/env python3
# Test stub of the relay operator CLI (relay: deploy/vm-provider-cli/README.md). Its VMs are files, which FakeProxmox serves
# as the VMs of the agent pool. STUB_CLI says what goes wrong, one word per fault.
import datetime, json, os, pathlib, sys, time
state, words = pathlib.Path(os.environ["STUB_STATE"]), sys.argv[1:]
faults = os.environ.get("STUB_CLI", "").split()
with open(state / "cli-calls", "a") as calls:
    calls.write(" ".join(words) + "\\n")
STEPS = ("read", "keep", "guest", "reboot", "drop", "disk")


def say(**line):
    print(json.dumps(line), flush=True)


def refuse(code):
    say(event="refused", code=code)
    sys.exit(2)


verb = words[0]
if verb not in ("create", "status", "start", "stop", "destroy", "gate") or "no-" + verb in faults:
    refuse("command_unknown")
step = words[1] if verb == "gate" else ""
if verb == "gate" and (step not in STEPS or "no-" + step in faults):
    refuse("gate_step_required")
if "--config" not in words:
    refuse("config_path_required")
option = dict(zip(words, words[1:]))
config = json.loads(pathlib.Path(option["--config"]).read_text())
(state / "cli-config.json").write_text(json.dumps(config))
scope = config["proxmox"]["scope"]
if "babbles" in faults:
    print("a plain line")


def file(vmid):
    return state / "gate-vms" / ("%s.json" % vmid)


def store(vmid, status, seconds=60.0):
    marker = {"v": 1, "owner": {"siteId": config["siteId"], "slot": option.get("--slot")}, "uid": "0a0a0a0a-0000-4000-8000-000000000001"}
    whole = state / ("vm-%d" % os.getpid())
    whole.write_text(json.dumps({"status": status, "until": time.time() + seconds,
                                 "config": {"description": json.dumps(marker) + "\\n{}"}}))
    os.replace(whole, file(vmid))


def change(vmid, status):
    vm = json.loads(file(vmid).read_text())
    vm.update(status=status, starts=vm.get("starts", 0) + (status == "running"))
    file(vmid).write_text(json.dumps(vm))


def new():
    return scope["vmidBand"]["min"] + int(option["--slot"][-2:]) * config["proxmox"]["slotWidth"] \\
        + int(option["--ordinal"]) % config["proxmox"]["slotWidth"]


def ends(**more):
    if step + "-fails" in faults:
        say(event="check", name="a-check", outcome="failed")
        say(event="gate", step=step, clause=0, outcome="failed", seconds=1, code="made-up")
        sys.exit(1)
    if step + "-lies" in faults:  # exit 0 without its own word
        sys.exit(0)
    say(event="gate", step=step, clause=0, outcome="passed", seconds=1, **more)


LEFT = {"already": True, "left": [{"placement": "p", "disks": 1}], "note": "a sentence"}
if verb == "create":
    if "create-waits" in faults:  # the number was just given back
        say(event="waiting", seconds=6, **{"for": "id-resting"})
        time.sleep(6)
    vmid = int(os.environ.get("STUB_CLI_VMID") or new())
    store(vmid, "running" if "create-runs" in faults else "stopped", int(option["--deadline-seconds"]))
    say(event="create", vmid=vmid, operationId="ffffffff-0000-4000-8000-00000000000f")
    uid = {} if "create-names-no-uid" in faults else {"uid": "0a0a0a0a-0000-4000-8000-000000000001"}
    ends_at = datetime.datetime.fromtimestamp(time.time() + int(option["--deadline-seconds"]), datetime.timezone.utc)
    ends_at = {"create-names-no-deadline": "", "create-names-an-old-deadline": "2026-12-25T10:00:00.000Z"}.get(
        os.environ.get("STUB_CLI"), ends_at.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z")
    say(event="created", vmid=vmid, **uid, deadline=ends_at, node="n")
elif verb in ("start", "stop", "destroy") and option.get("--uid") != "0a0a0a0a-0000-4000-8000-000000000001":
    say(event="refused", code="option_invalid", option="uid")
    sys.exit(2)
elif verb == "status":
    vm = json.loads(file(words[1]).read_text()) if file(words[1]).exists() else {"status": "gone"}
    # The host's own timer. It comes after the second start was read back, however slow this computer is.
    vm["asked"] = vm.get("asked", 0) + 1 if vm.get("starts", 0) > 1 else 0
    if vm["asked"] > 1 and time.time() > vm["until"] and "no-deadline-stop" not in faults:
        vm["status"] = "stopped"
    if file(words[1]).exists():
        file(words[1]).write_text(json.dumps(vm))
    seen = vm["status"]
    say(event="instance", id=words[1], state=seen)
elif verb in ("start", "stop"):
    change(words[1], "running" if verb == "start" else "stopped")
    say(event="operation", verb=verb + "Instance", phase="succeeded")
elif verb == "destroy":
    if "destroy-fails" in faults:
        sys.exit(1)
    if "destroy-end-unknown" in faults:
        say(event="operation", verb="destroyInstance", id="an-operation", target="p:1", phase="unknown")
        sys.exit(1)
    file(words[1]).unlink()
    say(event="operation", verb="destroyInstance", phase="succeeded")
    say(event="instance", id=words[1], state="gone", **(LEFT if "destroy-may-leave" in faults else {}))
elif step == "keep":
    store(new(), "stopped")
    say(event="kept", vmid=new(), uid="0a0a0a0a-0000-4000-8000-000000000001", deadline="2026-12-25T10:00:00.000Z", node="n")
    change(new(), "running")
    ends()
elif step in ("guest", "reboot", "drop") and (len(words) < 3 or option.get("--uid") != "0a0a0a0a-0000-4000-8000-000000000001"):
    refuse("option_invalid")
elif step == "guest" and "answers" in faults:
    ends(answer={"write": "a sentence, and not a word"})
elif step == "guest" and "leaks" in faults:
    ends(answer=pathlib.Path(option["--token-file"]).read_text())
elif step == "reboot":
    if int(option["--watch-seconds"]) != 20:
        refuse("option_invalid")
    change(words[2], "stopped")
    (state / "rebooted").write_text(words[2])
    ends()
elif step == "drop":
    if "drop-leaves" not in faults:
        file(words[2]).unlink()
    ends(**({"already": True, "leftUnread": "timeout", "note": "a sentence"} if "drop-may-leave" in faults else {}),
         **({"already": True, "left": [{"placement": "p", "disks": []}], "leftUnread": "unavailable", "note": "one; two"}
            if "drop-says-both" in faults else {}))
elif step == "disk":
    say(event="disk", phase="late-delete-refused", instance="i", volume="v")
    if len(option.get("--probe-sha256", "")) != 64:
        refuse("option_invalid")
    if "comes-back" in faults:
        change((state / "rebooted").read_text(), "running")
    first = scope["vmidBand"]["min"] + 2 * config["proxmox"]["slotWidth"]
    for vmid in (first, first + 1):
        store(vmid, "running")
        if "disk-hangs" in faults:
            time.sleep(60)
        file(vmid).unlink()
    if "disk-fails" in faults:  # its own cleanup names what it could not remove, twice, and then counts it
        for disks in (["a"], [], ["a"]):
            say(event="left", kind="volume", id="v", code="operation-unknown", left=[{"placement": "p", "disks": disks}], note="a sentence")
        say(event="disk", phase="not-cleaned-up", left=2)
    ends()
else:
    ends()
"""


PROOF_STUB = """#!/bin/sh
# Test stub of kubernetes/apps/relay-agent-jobs/pve-403-proof.sh: records that it ran and what its environment held.
printf '%s\\n' "proof $*" >> "$STUB_STATE/cli-calls"
env > "$STUB_STATE/proof-env"
echo "| a probe | 403 |"
exit "${STUB_PROOF_RC:-0}"
"""


# The proof by the host's counters, small: the settings, and the host whose watch answers for them.
OUTER = {"table_id": 77, "counted": [{"rules": ["forward_from_agent one"], "packets": 3},
                                     {"rules": ["forward_from_agent two", "input_from_agent three"], "packets": 4}],
         "quiet": ["forward_to_agent answer"], "read_seconds": 0.4, "drill_seconds": 180, "drill_wait_seconds": 0.4,
         "etcd_members_expected": 3}


DEADLINE_STOP_QUERY, DISKS_QUERY, RELEASE_QUERY = (
    f'{{__name__=~"relay_agent_{names}",job="proxmox-node"}}'
    f' and on (instance) node_uname_info{{job="proxmox-node",nodename="{NODE}"}}' for names in (
        "vm_deadline_stop_(last_run_timestamp_seconds|run_ok|dry_run|guard_mode)",
        "host_pull_(last_run_timestamp_seconds|orphan_volumes)",
        "host_pull_(applied_sequence)"))


def disks_rows(at, count):
    """What the pull of the host wrote at `at`; without a count when it is None."""
    return [{"metric": {"__name__": "relay_agent_host_pull_" + name}, "value": [0, str(value)]}
            for name, value in (("last_run_timestamp_seconds", int(at)), ("orphan_volumes", count)) if value is not None]


class OuterHost:
    """What `relay-agent-outer-filter watch` of the test host tells Prometheus, and the drill it makes."""

    def __init__(self, fake):
        self.fake = fake
        self.rules = {"forward_from_agent one": 40, "forward_from_agent two": 7, "input_from_agent three": 0,
                      "forward_to_agent answer": 2, "drop_logged drop": 900}
        self.rise = {"forward_from_agent one": 3, "forward_from_agent two": 1, "input_from_agent three": 3}  # a packet each
        self.values = {"loaded": 1, "table_id": 77, "boot_order": 1, "drill_vmid": TEST_VMID}
        self.host_rules = {"armed": 5, "now": 5}
        self.late = 6.0  # its clock, so that no test waits for a reading that is new enough
        self.guard_works, self.stops_vm, self.drills = True, True, {}
        self.etcd, self.guards, self.silent = [1, 1, 1], ["1", "1", "1"], False
        self.asked_at = []  # the VM's state at each reading
        # What kube-state-metrics exports of R0's record, (mark, age of the sample) of each series.
        self.r0 = [(job.r0_mark("r0-1", DIGEST, 77, PROBE_SHA256), 5)]
        # What relay-agent-vm-deadline-stop writes. The run was that many seconds ago; None: it never wrote.
        self.stop = {"last_run_timestamp_seconds": 20, "run_ok": 1, "dry_run": 0, "guard_mode": 2}
        self.orphans, self.pulls_asked = 0, 0  # what relay-agent-host-pull counts, a few seconds after every question
        self.releases = [5]  # the release it says it has applied, one for each host of that name
        self.stood_still = 0
        self.unanswered = 0  # so many questions of any kind get no answer, then the next ones do

    def probed(self, network, only):
        """The probe tried the denied targets. An attempt that nobody answers sends its first packet again every second.
        `stood_still`: in so many rounds the VM stood still for two seconds meanwhile."""
        if "network.hard-deny" in only:
            still, self.stood_still = self.stood_still > 0, self.stood_still - 1
            for rule, packets in self.rise.items():
                self.rules[rule] += packets * (1 + network.get("timeoutMs", 5000) // 1000 + 2 * still)

    def watch(self):
        """One run of the watch, as far as a drill goes."""
        vm = self.fake.vms[TEST_VMID]
        words = re.findall(r"relay-outer-drill=(\S+)", vm["config"]["description"])
        if words and vm["status"] == "running" and self.values["drill_vmid"] == TEST_VMID and words[0] not in self.drills \
                and self.guard_works:
            self.drills[words[0]] = 95 if self.stops_vm else -1
            if self.stops_vm:
                vm["status"] = "stopped"
            self.rules = dict.fromkeys(self.rules, 0)  # a table that was loaded again

    def answer(self, query):
        def rows(values, **labels):
            return [{"metric": labels, "value": [0, str(value)]} for value in values]

        if query == 'up{job="kube-etcd"}':
            return rows([1, 1, 1][:len(self.etcd)])
        if query == 'etcd_server_has_leader{job="kube-etcd"} == 1':
            return rows([value for value in self.etcd if value == 1])
        if query == f'timestamp(kube_configmap_labels{{namespace="relay-agent-vm",configmap="{R0_MAP}",job="kube-state-metrics"}})':
            return [row for mark, age in self.r0 for row in rows(
                [time.time() - age], configmap=R0_MAP, **({"label_relay_agent_jobs_r0_passed": mark} if mark else {}))]
        if query == "sample_guard_ready":
            return rows(self.guards)
        if query == DEADLINE_STOP_QUERY:
            found = []
            for key, value in self.stop.items():
                value = time.time() - value if key.startswith("last_run") else value
                more = {"condition": "outer_table"} if key == "guard_mode" else {}
                found += rows([value], __name__="relay_agent_vm_deadline_stop_" + key, **more)
            # The guard's other conditions are off on this host, as they are on the real one.
            return found + rows([0], __name__="relay_agent_vm_deadline_stop_guard_mode", condition="vm_firewall")
        if query == DISKS_QUERY:
            self.pulls_asked += 1
            return disks_rows(time.time() + 6, self.orphans)
        if query == RELEASE_QUERY:
            return rows(self.releases, __name__="relay_agent_host_pull_applied_sequence")
        if query != f'{{__name__=~"relay_agent_outer_filter_.+",job="proxmox-node",pve_node="{NODE}"}}':
            return None
        self.watch()
        self.asked_at.append(self.fake.vms[TEST_VMID]["status"])
        if self.silent:
            return []
        name = "relay_agent_outer_filter_"
        found = [row for key, value in {**self.values, "read_timestamp_seconds": time.time() + self.late}.items()
                 for row in rows([value], __name__=name + key)]
        for when, value in self.host_rules.items():
            found += rows([value], __name__=name + "host_rules", when=when)
        for run, seconds in self.drills.items():
            found += rows([seconds], __name__=name + "drill_seconds", run=run)
            found += rows([self.values["table_id"]], __name__=name + "drill_table_id", run=run)
        for rule, packets in self.rules.items():
            chain, _, text = rule.partition(" ")
            found += rows([packets], __name__=name + "rule_packets", table="relay_agent_outer", chain=chain, rule=text)
        # The other table has rules of the same text.
        return found + rows([5], __name__=name + "rule_packets", table="relay_agent_ports", chain="forward_from_agent", rule="one")


def serve_prometheus(fake, outer):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            split = urllib.parse.urlsplit(self.path)
            query = dict(urllib.parse.parse_qsl(split.query))["query"]
            down = fake.down or outer.unanswered > 0
            outer.unanswered -= outer.unanswered > 0
            rows = None if down else outer.answer(query)
            document = {"status": "success", "data": {"resultType": "vector", "result": rows}} if rows is not None else (
                None if down else fake.answer(query))
            body = b"{}" if document is None else json.dumps(document).encode()
            self.send_response(503 if document is None else 200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()  # as long as shutdown() waits
    return server


@unittest.skipUnless(RUNNABLE, "needs Linux with /dev/shm and the openssl command")
class JobCase(unittest.TestCase):
    reboot_watch = 0

    @classmethod
    def setUpClass(cls):
        cls.pki = pathlib.Path(tempfile.mkdtemp(prefix="relay-agent-vm-job-pki-"))
        cls.addClassCleanup(shutil.rmtree, cls.pki, True)
        make_ca(cls.pki, "good")
        make_ca(cls.pki, "other")

    def setUp(self):
        self.work = pathlib.Path(tempfile.mkdtemp(prefix="relay-agent-vm-job-"))
        self.addCleanup(shutil.rmtree, self.work, True)
        self.memory = pathlib.Path(tempfile.mkdtemp(prefix="relay-agent-vm-job-", dir="/dev/shm"))
        self.addCleanup(shutil.rmtree, self.memory, True)
        self.token_file = self.memory / "token"
        self.token_file.write_text(TOKEN + "\n")
        self.test_token_file = self.memory / "provider-test"
        self.test_token_file.write_text(TEST_TOKEN + "\n")
        self.state = self.work / "state"
        self.state.mkdir()
        self.bin = self.work / "bin"
        self.bin.mkdir()
        for name, text in (("kubectl", KUBECTL_STUB), ("relay-vm-provider-cli", CLI_STUB),
                           ("pve-403-proof.sh", PROOF_STUB)):
            # Started thousands of times: straight, and without the site packages, which no stub uses.
            (self.bin / name).write_text(text.replace("#!/usr/bin/env python3", f"#!{sys.executable} -IS", 1))
            (self.bin / name).chmod(0o755)
        for name in (IMAGE_MAP, R0_MAP, R1_MAP, HEAT_STOPS, WATCH):
            self.make_configmap(name)
        self.prometheus = heat_fakes.Prometheus(time)  # the real clock: the driver is another process
        self.host = self.prometheus.hosts[NODE] = heat_fakes.busy_host()
        self.fake = FakeProxmox()
        self.outer = self.fake.outer = OuterHost(self.fake)
        metrics = serve_prometheus(self.prometheus, self.outer)
        self.addCleanup(metrics.server_close)
        self.addCleanup(metrics.shutdown)
        self.prometheus_url = f"http://127.0.0.1:{metrics.server_address[1]}"
        self.fake.gate_vms = self.state / "gate-vms"
        self.fake.gate_vms.mkdir()
        self.fake.add_vm(BUILD_VMID, **BUILD_CONFIG)
        self.fake.add_vm(TEST_VMID, TEST_DESCRIPTION)
        (self.work / "image_digest").write_text(DIGEST)
        (self.work / "image_relay_commit").write_text(RELAY_COMMIT)
        self.fake.results = [{"version": 1, "state": "running", "step": "role"}, dict(GOOD_RESULT)]
        self.fake.after_ack = [dict(GOOD_RESULT), dict(SEALED_RESULT)]
        self.fake.probe_answers = {"baseline": 0, "agent": 0}
        self.server = serve(self.fake, self.pki, "good")
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        (self.work / "probe.json").write_text(json.dumps({"workspace": "/workspace"}))
        (self.work / "network.json").write_text(json.dumps(NETWORK_SETTINGS))
        self.cli_config = {
            "version": 1, "siteId": GATE_SITE, "size": {"profile": "standard"},
            "proxmox": {"origin": f"https://127.0.0.1:{self.server.server_address[1]}", "slotWidth": 2,
                        "scope": {"nodes": {NODE: {"template": BUILD_VMID}}, "pool": AGENT_POOL,
                                  "vmidBand": {"min": GATE_BAND[0], "max": GATE_BAND[1]}}}}
        (self.work / "cli.json").write_text(json.dumps(self.cli_config))

    def config(self, **changes):
        """The Job's settings, and (keys starting with site__) the variables of the two Terraform objects."""
        probe = {
            "image_digest_file": str(self.work / "image_digest"), "token_file": str(self.token_file),
            "probe_config_file": str(self.work / "probe.json"), "mode": "baseline", "only": [],
            "request_dir": REQUEST_DIR, "result_dir": RESULT_DIR, "deadline_seconds": 5, "poll_seconds": 0.01,
            "wait_vm_seconds": 0.05,
        }
        config = {
            "version": 1,
            "kubernetes": {"namespace": "relay-agent-vm"},
            "terraform": {"template": {"namespace": "relay-agent-vm", "name": "relay-agent-template"},
                          "pool": {"namespace": "relay-agent-vm", "name": "relay-agent-pool"}},
            "proxmox": {"ca_file": str(self.pki / "good-ca.crt")},
            "heat": {"prometheus_url": self.prometheus_url, "configmap": HEAT_STOPS, "acknowledged": [],
                     "watch_configmap": WATCH, "watch_seconds": 30, "wait_start_seconds": 0.05, "power_off_seconds": 1,
                     "poll_seconds": 0.02},
            "relay": {"probe_commit": RELAY_COMMIT, "probe_path": PROBE_PATH, "probe_sha256": PROBE_SHA256},
            "outer": json.loads(json.dumps(OUTER)),
            "notice": {"guard_query": "sample_guard_ready", "guard_hosts_expected": 3},
            "build": {"template_name_prefix": "relay-agent-vm", "token_file": str(self.token_file),
                      "result_file": RESULT_FILE, "ack_file": ACK_FILE, "deadline_seconds": 5,
                      "poll_seconds": 0.01, "wait_vm_seconds": 0.05, "max_age_days": 30, "max_packages_age_days": 30,
                      "configmap": IMAGE_MAP},
            "probe": {**probe, "configmap": R0_MAP, "max_attempts": 2, "host_release": 5,
                      "image_relay_commit_file": str(self.work / "image_relay_commit"), "tools_seconds": 5,
                      "network": {"probe_config_file": str(self.work / "network.json"), "mode": "agent",
                                  "only": ["network.internet", "network.hard-deny"]}},
            "gate": {
                "namespace": GATE_NAMESPACE, "configmap": R1_MAP,
                "token_file": str(self.test_token_file), "cli_argv": ["relay-vm-provider-cli"],
                "cli_config_file": str(self.work / "cli.json"),
                "deadline_seconds": 3, "deadline_grace_seconds": 30, "poll_seconds": 0.05, "vm_deadline_seconds": 60,
                "guest_wait_seconds": 30, "sweep_seconds": 10, "settle_seconds": 0.2, "volumes_wait_seconds": 3,
                "r0_wait_seconds": 0.3, "run_seconds": 100, "wait_start_seconds": 0.05,
                "network": {key: value for key, value in {
                    **probe, "probe_config_file": str(self.work / "network.json"), "mode": "agent",
                    "only": ["network.internet", "network.hard-deny"], "deadline_seconds": 3}.items()
                    if key not in ("token_file", "image_digest_file", "wait_vm_seconds")},
                "proof_argv": ["pve-403-proof.sh"],
                "proof_env": {"POOL": AGENT_POOL, "OTHER_NODES": "node-b", "STUB_STATE": str(self.state)},
            },
        }
        site = {
            "template": {"pve_endpoint": f"https://127.0.0.1:{self.server.server_address[1]}/", "node_name": NODE,
                         "build_pool_id": POOL, "template_vmid": str(BUILD_VMID),
                         "image_url": UBUNTU.format("20261213"), "image_sha256": IMAGE_SHA256,
                         "source_commit": COMMIT, "seed_version": SEED_VERSION, "apt_snapshot": "none", "protection": "true"},
            "pool": {"test_vm_id": str(TEST_VMID)},
        }
        for path, value in changes.items():
            *parents, last = path.split("__")
            target = site if parents[0] == "site" else config
            for key in (parents[1:] if parents[0] == "site" else parents):
                target = target[key]
            target[last] = value
        for which, variables in site.items():
            document = {"spec": {"vars": [{"name": k, "value": v} for k, v in variables.items()]}}
            (self.state / f"terraform-relay-agent-{which}.json").write_text(json.dumps(document))
        return config

    def pve(self, *vmids):
        return job.Pve(f"https://127.0.0.1:{self.server.server_address[1]}", str(self.pki / "good-ca.crt"),
                       str(self.token_file), NODE, set(vmids))

    def run_job(self, command, config, run_id="img-1", extra_env=None):
        """Runs the script as a child. Aborts unless every stub is the first of its name on PATH."""
        path = str(self.bin) + os.pathsep + os.environ["PATH"]
        for stub in ("kubectl", "relay-vm-provider-cli", "pve-403-proof.sh"):
            found = shutil.which(stub, path=path)
            if found is None or pathlib.Path(found).parent != self.bin:
                raise AssertionError(f"ABORT: the {stub} stub is not first on PATH ({found})")
        config_file = self.work / "jobs.json"
        config_file.write_text(json.dumps(config))
        argv = [*self.driver(), command, "--config", str(config_file)]
        env = {"PATH": path, "STUB_STATE": str(self.state), "RELAY_AGENT_JOB_RUN_ID": run_id,
               "RELAY_AGENT_JOB_R0_RUN_ID": "r0-1", **(extra_env or {})}
        done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=120)
        self.argv, self.stdout, self.stderr = argv, done.stdout, done.stderr
        events = [json.loads(line) for line in done.stdout.splitlines()]
        return done.returncode, events

    def driver(self):
        """The program, with the two numbers that no setting changes made short: how long a VM that rebooted must stay off, and
        how long one whose start was asked for and not answered."""
        return [sys.executable, "-B", "-c", "import sys; sys.path.insert(0, sys.argv.pop(1)); import relay_agent_vm_job as job; "
                f"job.REBOOT_WATCH_SECONDS, job.START_SECONDS = {self.reboot_watch}, 1; sys.exit(job.main(sys.argv[1:]))",
                str(SCRIPT.parent)]

    def make_configmap(self, name, data=None, made_at=MADE_AT):
        (self.state / f"configmap-{name}.json").write_text(json.dumps({
            "kind": "ConfigMap", "metadata": {"name": name, "creationTimestamp": made_at, "resourceVersion": "1"},
            **({"data": data} if data else {})}))

    def data(self, name):
        return json.loads((self.state / f"configmap-{name}.json").read_text()).get("data", {})

    def lease_ages(self, vm, seconds):
        """So much time passes for the lease: its end, as the run that was cut off wrote it, comes nearer. Nobody waits."""
        held = json.loads(self.data(WATCH)[vm])
        self.make_configmap(WATCH, {vm: json.dumps({**held, "until": held["until"] - seconds})})

    def image_state(self):
        """What the labels of the image's ConfigMap say: (state, the host release it is said of)."""
        labels = json.loads((self.state / f"configmap-{IMAGE_MAP}.json").read_text())["metadata"].get("labels") or {}
        return labels.get(job.IMAGE_STATE), labels.get(job.IMAGE_RELEASE)

    def image_age(self, of=job.IMAGE_UBUNTU):
        """And what they say of its age: (the day of the Ubuntu image in it, the word that the alerts read). The same of its packages."""
        labels = json.loads((self.state / f"configmap-{IMAGE_MAP}.json").read_text())["metadata"].get("labels") or {}
        return labels.get(of), labels.get(job.IMAGE_AGES[of][0])

    def of_ubuntu(self, day, word="fresh", of=job.IMAGE_UBUNTU):
        """The image that is there has an Ubuntu image of that day, and the last run said this word. None: nobody said it yet."""
        path = self.state / f"configmap-{IMAGE_MAP}.json"
        document = json.loads(path.read_text())
        labels = document["metadata"]["labels"]
        for label, value in ((of, day), (job.IMAGE_AGES[of][0], word)):
            labels.pop(label, None)
            if value is not None:
                labels[label] = value
        path.write_text(json.dumps(document))

    def replaced(self):
        """What the driver last wrote whole."""
        return json.loads((self.state / "replaced.json").read_text())

    def in_process(self):
        """The driver's functions in this process, with the stubs first on PATH, no waiting and no output."""
        path = str(self.bin) + os.pathsep + os.environ["PATH"]
        self.assertEqual(shutil.which("kubectl", path=path), str(self.bin / "kubectl"), "ABORT: the stub is not first")
        self.said = []
        for patcher in (mock.patch.dict(os.environ, {"PATH": path, "STUB_STATE": str(self.state)}),
                        mock.patch.object(job.host_heat, "STOP_RETRY_SECONDS", 0),
                        mock.patch.object(job, "emit", lambda event, **fields: self.said.append({"event": event, **fields}))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def spawn(self, command, config, run_id="img-1", **env):
        """The driver as a child that the test ends itself."""
        path = str(self.bin) + os.pathsep + os.environ["PATH"]
        self.assertEqual(shutil.which("kubectl", path=path), str(self.bin / "kubectl"), "ABORT: the stub is not first")
        config_file = self.work / "spawned.json"
        config_file.write_text(json.dumps(config))
        child = subprocess.Popen([*self.driver(), command, "--config", str(config_file)],
                                 env={"PATH": path, "STUB_STATE": str(self.state), "RELAY_AGENT_JOB_RUN_ID": run_id,
                                      "PYTHONFAULTHANDLER": "1", **env},
                                 stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.kill)
        return child

    def ended(self, child, seconds=30):
        """What the driver printed, which is told to end. When it does not end, its stack is written into this test's log."""
        child.terminate()
        try:
            return child.communicate(timeout=seconds)[0]
        except subprocess.TimeoutExpired:
            child.send_signal(signal.SIGABRT)
            child.wait(timeout=30)
            raise

    def until(self, true, what):
        end = time.monotonic() + 30
        while not true():
            self.assertLess(time.monotonic(), end, what)
            time.sleep(0.02)

    def kubectl_calls(self):
        path = self.state / "kubectl-calls"
        return path.read_text().splitlines() if path.exists() else []

    def assert_no_secret(self):
        seen = [" ".join(self.argv), self.stdout, self.stderr, "\n".join(self.kubectl_calls()),
                (self.work / "jobs.json").read_text(), *(p.read_text() for p in self.state.glob("*.json"))]
        for text in seen:
            for token in (TOKEN, TEST_TOKEN):
                self.assertNotIn(token, text)
                self.assertNotIn(token.split("=")[1], text)

    def assert_refused_build(self, code, events, expected_code, exit_status=1):
        self.assertEqual(code, exit_status, self.stdout + self.stderr)
        self.assertEqual(events[-1]["code"], expected_code, events)
        self.assert_no_image()
        self.assert_no_secret()

    def assert_no_image(self):
        self.assertNotIn(("POST", f"/nodes/{NODE}/qemu/{BUILD_VMID}/template"), self.fake.calls)
        self.assertEqual(set(self.data(IMAGE_MAP)) - {"build_failure"}, set())

    def word(self):
        """What the build VM's description says of its build."""
        return job.described(self.fake.vms[BUILD_VMID]["config"], job.BUILD_STATE_LINE)


class Build(JobCase):
    VM = f"/nodes/{NODE}/qemu/{BUILD_VMID}"

    def test_happy_path_changes_exactly_this_in_this_order(self):
        code, events = self.run_job("build", self.config())
        self.assertEqual(code, 0, self.stdout + self.stderr)
        changes = self.fake.changes(BUILD_VMID)
        self.assertEqual([(method, end) for method, end, _ in changes], [
            ("PUT", "config"),  # until when the host lets it run without a watcher
            ("PUT", "config"),  # started, written before the start
            ("POST", "status/start"),
            ("POST", "agent/ping"),  # not up yet
            ("POST", "agent/ping"),
            ("POST", "agent/file-write"),  # the ack
            ("PUT", "config"),  # sealed
            ("PUT", "config"),  # unprotected
            ("PUT", "config"),  # what only the build needed goes
            ("PUT", "config"),  # and its volume
            ("PUT", "config"),  # name and description, the NIC's firewall flag, no reboot, protected again
            ("PUT", "firewall/options"),
            ("POST", "firewall/rules"),
            ("POST", "template"),
        ])
        puts = [body for method, _, body in changes if method == "PUT"]
        first = puts[0].pop("description")
        deadline, _, rest = first.partition("\n")
        self.assertEqual(rest, BUILD_DESCRIPTION)
        self.assertRegex(puts[1].pop("description"), rf"\A{re.escape(first)}\nrelay-build-state=started:\d{{8}}T\d{{6}}Z\Z")
        self.assertEqual(puts, [
            {}, {},
            {"description": f"{deadline}\n{BUILD_DESCRIPTION}\nrelay-build-state=sealed:{DIGEST}:{RELAY_COMMIT}"},
            {"protection": "0"},
            {"delete": "cicustom,ide2,scsi3"},
            {"delete": "unused0"},
            {"name": TEMPLATE_NAME, "protection": "1", "reboot": "0", "net0": BUILD_CONFIG["net0"],
             "description": "\n".join((
                 BUILD_DESCRIPTION, f"relay-image-digest={DIGEST}", f"relay-image-source-commit={COMMIT}",
                 f"relay-image-relay-commit={RELAY_COMMIT}", f"relay-build-state=sealed:{DIGEST}:{RELAY_COMMIT}"))},
            FIREWALL["options"]])
        self.assertEqual(changes[-2][2], FIREWALL["rules"][0])
        self.assertEqual({path for method, path in self.fake.calls if method == "GET"},
                         {"/pools", f"/nodes/{NODE}/tasks/{UPID}/status", f"{self.VM}/config",
                          f"{self.VM}/status/current", f"{self.VM}/agent/file-read",
                          f"{self.VM}/firewall/options", f"{self.VM}/firewall/rules"})
        self.assertEqual(self.fake.calls[-3:], [("GET", f"{self.VM}/{end}") for end in (
            "config", "firewall/options", "firewall/rules")], "the template is read back")
        self.assertEqual(self.fake.bodies[0], {"poolid": POOL, "type": "qemu"})
        final = self.fake.vms[BUILD_VMID]["config"]
        self.assertEqual({key for key in final if job.DRIVE.match(key) or key == "cicustom"}, {"scsi0", "scsi2"})
        self.assertEqual((final["template"], final["protection"]), (1, "1"))
        ((name, ack),) = self.fake.writes
        self.assertEqual(name, ACK_FILE)
        self.assertEqual(json.loads(ack), {"version": 1, "ack": True, "source_commit": COMMIT,
                                           "manifest_sha256": DIGEST})
        self.assertEqual(self.replaced(), {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": IMAGE_MAP, "namespace": "relay-agent-vm",
                "labels": {"app.kubernetes.io/part-of": "relay-agent-jobs", job.IMAGE_STATE: "template",
                           job.IMAGE_RELEASE: SEED_VERSION, job.IMAGE_UBUNTU: "2026-12-13", job.IMAGE_PACKAGES: "none"},
                "annotations": {"kustomize.toolkit.fluxcd.io/ssa": "IfNotPresent"},
            },
            "data": {
                "template_vmid": str(BUILD_VMID), "template_name": TEMPLATE_NAME, "image_digest": DIGEST,
                "source_commit": COMMIT, "relay_commit": RELAY_COMMIT,
                "build_result": json.dumps(SEALED_RESULT, sort_keys=True),
            },
        })
        # The objects it touches: the applier's, its own, the record and the lease.
        self.assertEqual({" ".join(call.split()[2:5]) for call in self.kubectl_calls()}, {
            "get terraforms.infra.contrib.fluxcd.io relay-agent-template", f"get configmap {HEAT_STOPS}",
            f"get configmap {IMAGE_MAP}", f"get configmap {WATCH}", f"patch configmap {HEAT_STOPS}",
            f"patch configmap {IMAGE_MAP}", f"patch configmap {WATCH}", "replace -f -"})
        self.assertEqual((self.data(HEAT_STOPS), self.data(WATCH)), ({}, {}), "no stop, and the lease is given back")
        self.assertEqual(events[-1]["event"], "build_done")
        self.assert_no_secret()

    def test_a_repeat_after_the_conversion_changes_nothing(self):
        self.assertEqual(self.run_job("build", self.config())[0], 0)
        before = len(self.fake.calls)
        code, events = self.run_job("build", self.config())
        self.assertEqual(code, 0, self.stdout)
        self.assertEqual(self.fake.calls[before:], [("GET", "/pools"), *(("GET", f"{self.VM}/{end}") for end in (
            "config", "firewall/options", "firewall/rules"))])
        self.assertTrue(events[-1]["already_template"])
        self.assertEqual(len([c for c in self.kubectl_calls() if "replace" in c]), 1)

    def test_a_lost_result_is_written_again_from_the_template(self):
        self.assertEqual(self.run_job("build", self.config())[0], 0)
        written = self.data(IMAGE_MAP)
        self.make_configmap(IMAGE_MAP)
        self.assertEqual(self.run_job("build", self.config())[0], 0)
        self.assertEqual(self.data(IMAGE_MAP), {**written, "build_result": '{"recovered": true}'})
        self.assertEqual(self.image_state(), ("template", SEED_VERSION))
        self.assertEqual(self.image_age()[0], "2026-12-13", "the template is still of the image that the applier applies")

    @staticmethod
    def day(ago):
        """The day so many days ago, in UTC. The cases keep a day away from their limit, so that no midnight changes them."""
        return time.strftime("%Y-%m-%d", time.gmtime(time.time() - ago * 86400))

    def test_each_scheduled_run_says_how_old_the_image_is(self):
        """The alerts read the word, and the day for their text (relay-agent-image-rules.yaml)."""
        self.assertEqual(self.image_age(), (None, None), "no image, and no word on its age")
        self.assertEqual(self.run_job("build", self.config())[0], 0)
        for day, limit, word in ((self.day(0), 30, "fresh"), (self.day(28), 30, "fresh"), (self.day(31), 30, "old"),
                                 (self.day(3), 1, "old"), (self.day(-2), 30, "unknown"), ("yesterday", 30, "unknown")):
            with self.subTest(day, limit=limit):
                self.of_ubuntu(day, "fresh" if word == "old" else "old")
                replaced = len([call for call in self.kubectl_calls() if "replace" in call])
                code, events = self.run_job("build", self.config(build__max_age_days=limit, build__scheduled=True))
                self.assertEqual((code, events[-1]["event"]), (0, "build_done"), self.stdout)
                self.assertEqual(self.image_age(), (day, word))
                self.assertEqual(self.image_state(), ("template", SEED_VERSION))
                self.assertEqual(len([call for call in self.kubectl_calls() if "replace" in call]), replaced, "labels alone")

    def test_the_day_is_that_of_the_ubuntu_image_that_was_built_and_not_of_the_one_that_main_names(self):
        self.assertEqual(self.run_job("build", self.config())[0], 0)
        old = self.day(31)
        newer = {"site__template__image_url": UBUNTU.format(self.day(1).replace("-", "")), "site__template__image_sha256": "d" * 64}
        # A newer one is named, and the applier has not made its VM yet. The run waits, and the word on the old one is still renewed.
        self.of_ubuntu(old, "fresh")
        code, events = self.run_job("build", self.config(build__scheduled=True, **newer))
        self.assertEqual((code, events[-1]), (0, {"event": "build_waiting", "reason": "marker_missing"}))
        self.assertEqual((self.image_state(), self.image_age()), (("template", SEED_VERSION), (old, "old")))
        # Another address for the same file is not another image: what is written stays.
        self.of_ubuntu(old, "old")
        self.assertEqual(self.run_job("build", self.config(site__template__image_url=newer["site__template__image_url"]))[0], 0)
        self.assertEqual(self.image_age(), (old, "old"))

    def test_a_build_for_another_release_makes_the_ubuntu_image_no_younger(self):
        def build(url, sha256, release):
            self.fresh_vm()
            marker = job.image_inputs_marker(sha256, COMMIT, release, "none")
            self.fake.vms[BUILD_VMID]["config"]["description"] = BUILD_DESCRIPTION.replace(MARKER, marker)
            self.fake.results, self.fake.after_ack = [dict(GOOD_RESULT)], [dict(SEALED_RESULT)]
            code, _ = self.run_job("build", self.config(site__template__image_url=url, site__template__image_sha256=sha256,
                                                        site__template__seed_version=release))
            self.assertEqual((code, self.image_state()), (0, ("template", release)), self.stdout)

        old, new = self.day(31), self.day(1)
        for release in (SEED_VERSION, "relay-agent-host-9"):
            build(UBUNTU.format(old.replace("-", "")), IMAGE_SHA256, release)
            self.assertEqual(self.image_age(), (old, "old"), release)
        build(UBUNTU.format(new.replace("-", "")), "d" * 64, "relay-agent-host-9")
        self.assertEqual(self.image_age(), (new, "fresh"))

    def test_a_template_of_another_record_does_not_keep_its_day(self):
        """The run that made a template was cut off before its record: the labels are still those of the image before."""
        self.assertEqual(self.run_job("build", self.config())[0], 0)
        self.of_ubuntu(self.day(1))
        path = self.state / f"configmap-{IMAGE_MAP}.json"
        document = json.loads(path.read_text())
        document["data"].update(template_name="relay-agent-vm-000000000000", image_digest="0" * 64)
        path.write_text(json.dumps(document))
        self.assertEqual(self.run_job("build", self.config(build__scheduled=True))[0], 0)
        self.assertEqual((self.data(IMAGE_MAP)["image_digest"], self.image_age()[0]), (DIGEST, "2026-12-13"))

    def test_an_image_whose_day_nobody_wrote_gets_it_from_the_address_that_it_was_built_from(self):
        """As the image that was built before there was such a label."""
        self.assertEqual(self.run_job("build", self.config())[0], 0)
        day = self.day(1)
        for address, expected in ((UBUNTU.format("current"), ("unknown", "unknown")),
                                  (UBUNTU.format(day.replace("-", "")), (day, "fresh"))):
            for said in (None, "unknown"):
                self.of_ubuntu(said, said)
                self.assertEqual(self.run_job("build", self.config(site__template__image_url=address))[0], 0, self.stdout)
                self.assertEqual(self.image_age(), expected, address)

    def test_a_day_that_cannot_be_read_is_never_a_fresh_image(self):
        now = calendar.timegm(time.strptime("2027-02-11T00:00:00Z", job.STAMP))
        for seconds, words in ((0, ("fresh", "fresh", "unknown")), (1, ("old", "fresh", "unknown"))):
            with mock.patch.object(job.time, "time", return_value=now + seconds):
                self.assertEqual(tuple(job.image_age(day, 60) for day in ("2026-12-13", "2027-02-11", "2027-02-12")), words)
                for day in (None, "", "unknown", "20261213", "2026-12-13T10:40:00Z", "2026-13-01", 7):
                    self.assertEqual(job.image_age(day, 60), "unknown", day)

    def test_the_day_comes_from_a_dated_directory_of_ubuntu_and_from_nothing_else(self):
        for url, day in ((UBUNTU.format("20261213"), "2026-12-13"), (UBUNTU.format("20261213.1"), "2026-12-13"),
                         (UBUNTU.format("20261301"), "unknown"), (UBUNTU.format("20260230"), "unknown"),
                         (UBUNTU.format("2026121"), "unknown"), (UBUNTU.format("20261213-beta"), "unknown"),
                         ("https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img", "unknown"),
                         ("https://images.example.com/releases/noble/release-20261213/ubuntu.img", "unknown"),
                         ("https://images.example.com/?" + UBUNTU.format("20261213"), "unknown"),
                         (UBUNTU.format("20261213") + "?release-20270101", "unknown"), ("20261213", "unknown"), ("", "unknown")):
            self.assertEqual(job.image_days({"image_url": url, "apt_snapshot": "none"}), {job.IMAGE_UBUNTU: day, job.IMAGE_PACKAGES: "none"}, url)
        for snapshot, day in ((STATE, "2026-12-24"), ("20261224T235959Z", "2026-12-24"), ("20260230T000000Z", "unknown"), ("20261224", "unknown")):
            self.assertEqual(job.image_days({"image_url": UBUNTU.format("20261213"), "apt_snapshot": snapshot}),
                             {job.IMAGE_UBUNTU: "2026-12-13", job.IMAGE_PACKAGES: day}, snapshot)

    def of_state(self, state):
        """The build VM that the applier made for this state of Ubuntu's archives, and the settings of the run."""
        self.fresh_vm()
        marker = job.image_inputs_marker(IMAGE_SHA256, COMMIT, SEED_VERSION, state)
        self.fake.vms[BUILD_VMID]["config"]["description"] = BUILD_DESCRIPTION.replace(MARKER, marker)
        return self.config(site__template__apt_snapshot=state)

    def test_the_marker_names_the_state_of_ubuntus_archives_and_without_one_it_is_the_old_marker(self):
        """As the template workspace computes it: jsonencode sorts the keys and puts no blank between them."""
        self.assertEqual(job.image_inputs_marker(IMAGE_SHA256, COMMIT, SEED_VERSION, "none"), MARKER)
        text = '{"apt_snapshot":"%s","image_sha256":"%s","seed_version":"%s","source_commit":"%s"}' % (STATE, IMAGE_SHA256, SEED_VERSION, COMMIT)
        self.assertEqual(job.image_inputs_marker(IMAGE_SHA256, COMMIT, SEED_VERSION, STATE),
                         "relay-image-inputs=" + hashlib.sha256(text.encode()).hexdigest())

    def test_an_image_with_the_packages_of_a_state_of_ubuntus_archives(self):
        config = self.of_state(STATE)
        self.fake.results, self.fake.after_ack = [{**GOOD_RESULT, "apt_snapshot": STATE}], [{**SEALED_RESULT, "apt_snapshot": STATE}]
        self.assertEqual(self.run_job("build", config)[0], 0, self.stdout + self.stderr)
        self.assertEqual(json.loads(self.data(IMAGE_MAP)["build_result"])["apt_snapshot"], STATE)
        self.assertEqual((self.image_age()[0], self.image_age(job.IMAGE_PACKAGES)[0]), ("2026-12-13", "2026-12-24"))
        self.assertIn(self.image_age(job.IMAGE_PACKAGES)[1], ("fresh", "old"))
        # A lost record gets both days again, from the values that the template's marker has the hash of.
        self.make_configmap(IMAGE_MAP)
        self.assertEqual(self.run_job("build", config)[0], 0, self.stdout)
        self.assertEqual((self.image_age()[0], self.image_age(job.IMAGE_PACKAGES)[0]), ("2026-12-13", "2026-12-24"))
        # Main asks for a later state, which nobody has built: the template is not that one, and its day stays.
        code, events = self.run_job("build", self.config(site__template__apt_snapshot="20261225T000000Z", build__scheduled=True))
        self.assertEqual((code, events[-1]), (0, {"event": "build_waiting", "reason": "marker_missing"}))
        self.assertEqual(self.image_age(job.IMAGE_PACKAGES)[0], "2026-12-24")

    def test_the_two_ages_go_by_two_days_and_two_limits(self):
        self.assertEqual(self.run_job("build", self.config())[0], 0)
        self.assertEqual(self.image_age(job.IMAGE_PACKAGES), ("none", "none"), "the packages are those of the Ubuntu image")
        for ubuntu, packages, words in ((45, 45, ("fresh", "old")), (45, 3, ("fresh", "fresh")), (75, 3, ("old", "fresh")), (75, 45, ("old", "old"))):
            with self.subTest(ubuntu=ubuntu, packages=packages):
                self.of_ubuntu(self.day(ubuntu))
                self.of_ubuntu(self.day(packages), of=job.IMAGE_PACKAGES)
                config = self.config(build__max_age_days=60, build__max_packages_age_days=30, build__scheduled=True)
                self.assertEqual(self.run_job("build", config)[0], 0, self.stdout)
                self.assertEqual((self.image_age()[1], self.image_age(job.IMAGE_PACKAGES)[1]), words)

    def test_a_template_from_before_there_was_a_state_is_no_other_image(self):
        """The Terraform object has no such variable until its unit of Flux was applied, and the template's record no such labels."""
        self.assertEqual(self.run_job("build", self.config())[0], 0)
        self.of_ubuntu(None, None, of=job.IMAGE_PACKAGES)
        config = self.config(build__scheduled=True)
        path = self.state / "terraform-relay-agent-template.json"
        document = json.loads(path.read_text())
        document["spec"]["vars"] = [row for row in document["spec"]["vars"] if row["name"] != "apt_snapshot"]
        path.write_text(json.dumps(document))
        code, events = self.run_job("build", config)
        self.assertEqual((code, events[-1]["event"], events[-1]["already_template"]), (0, "build_done", True), self.stdout)
        self.assertEqual((self.image_age()[0], self.image_age(job.IMAGE_PACKAGES)), ("2026-12-13", ("none", "none")))

    def test_a_state_of_another_form_starts_nothing(self):
        for value in ("20261224", "2026-12-24T00:00:00Z", STATE.lower(), "None", "latest"):
            code, events = self.run_job("build", self.config(site__template__apt_snapshot=value))
            self.assertEqual((code, events[-1]["code"], events[-1]["variable"]), (2, "site_invalid", "apt_snapshot"), value)
        self.assertEqual(self.fake.calls, [])

    def test_an_image_of_another_state_than_the_site_asks_for_is_none(self):
        """The guest says what it used. It is not what was asked for: this closes the build, also when nothing was asked for."""
        for asked, used, said in ((STATE, "20261225T000000Z", "20261225T000000Z"), (STATE, "none", "none"), ("none", STATE, STATE),
                                  (STATE, None, "none"), (STATE, "latest", "invalid"), (STATE, 7, "invalid")):
            with self.subTest(asked=asked, used=used):
                config = self.of_state(asked)
                self.fake.results = [{key: value for key, value in {**GOOD_RESULT, "apt_snapshot": used}.items() if value is not None}]
                code, events = self.run_job("build", config)
                self.assert_refused_build(code, events, "apt_snapshot_differs")
                self.assertEqual((events[-1]["wanted"], events[-1]["used"]), (asked, said))
                self.assertFalse(self.fake.writes, "it is not acknowledged")
                self.assertEqual((self.fake.vms[BUILD_VMID]["status"], self.word()), ("stopped", "failed:apt_snapshot_differs"))
        # A build program from before there was such a word says nothing, and nothing was asked for.
        self.of_state("none")
        self.fake.results, self.fake.after_ack = ([{key: value for key, value in result.items() if key != "apt_snapshot"}]
                                                  for result in (GOOD_RESULT, SEALED_RESULT))
        self.assertEqual(self.run_job("build", self.config())[0], 0, self.stdout)

    def test_an_archive_that_does_not_answer_has_a_code_of_its_own(self):
        """Told by the build program, and when there is no guest agent to tell it, because the agent comes from that archive too."""
        for moment, expected in (("the build program", "apt_snapshot_failed"), ("cloud-init", "no_guest_agent")):
            with self.subTest(moment):
                config = self.of_state(STATE)
                self.fake.results = [{"version": 1, "state": "failed", "step": "apt-snapshot", "apt_snapshot": STATE}]
                self.fake.ping_failures = 1
                if moment == "cloud-init":  # the VM goes off after a while, and its agent never answered
                    self.fake.ping_failures = 10 ** 6
                    child = self.spawn("build", {**config, "build": {**config["build"], "deadline_seconds": 60}})
                    self.until(lambda: self.fake.ping_failures < 10 ** 6 - 2, "the agent was not asked for")
                    self.fake.vms[BUILD_VMID]["status"] = "stopped"
                    self.stdout, _ = child.communicate(timeout=30)
                    code, events = child.returncode, [json.loads(line) for line in self.stdout.splitlines()]
                else:
                    code, events = self.run_job("build", config)
                self.assertEqual((code, events[-1]), (1, {"event": "failed", "code": expected, "apt_snapshot": STATE}))
                self.assertEqual(json.loads(self.data(IMAGE_MAP)["build_failure"]),
                                 {"release": SEED_VERSION, "code": expected, "apt_snapshot": STATE})
                self.assertEqual((self.fake.vms[BUILD_VMID]["status"], self.word()), ("stopped", "failed:" + expected))
                self.assert_no_image()
                self.assertEqual(self.run_job("build", {**config, "build": {**config["build"], "scheduled": True}})[1][-1],
                                 {"event": "build_closed", "why": expected})

    def test_a_run_that_took_over_does_not_say_that_the_agent_never_answered(self):
        """It may have answered the run before, and nothing keeps that. So this one says that the VM went off, and no more."""
        config = self.of_state(STATE)
        vm = self.fake.vms[BUILD_VMID]
        vm["status"] = "running"
        vm["config"]["description"] += "\nrelay-build-state=started:" + time.strftime(job.STARTED_FORMAT, time.gmtime())
        self.fake.ping_failures = 10 ** 6
        child = self.spawn("build", {**config, "build": {**config["build"], "deadline_seconds": 60}})
        self.until(lambda: self.fake.ping_failures < 10 ** 6 - 2, "the agent was not asked for")
        vm["status"] = "stopped"
        self.stdout, _ = child.communicate(timeout=30)
        events = [json.loads(line) for line in self.stdout.splitlines()]
        self.assertIn("build_vm_taken_over", [event["event"] for event in events])
        self.assertEqual((child.returncode, events[-1]), (1, {"event": "failed", "code": "vm_powered_off"}))
        self.assertEqual(self.word(), "failed:vm_powered_off")

    def test_a_run_that_cannot_say_the_age_does_not_end_well(self):
        """Another alert counts the runs that ended well. Without this the last word would stand, and it can be `fresh`."""
        self.assertEqual(self.run_job("build", self.config())[0], 0)
        self.of_ubuntu("2026-11-01")
        (self.state / f"patch-fails-{IMAGE_MAP}").touch()
        code, events = self.run_job("build", self.config(build__scheduled=True))
        self.assertEqual((code, events[-1]["code"]), (1, "image_age_not_written"), self.stdout)
        (self.state / f"patch-fails-{IMAGE_MAP}").unlink()
        self.assertEqual(self.run_job("build", self.config(build__scheduled=True))[0], 0)
        self.assertEqual(self.image_age(), ("2026-11-01", "old"))

    def test_a_new_build_leaves_the_word_on_the_last_image_until_there_is_another(self):
        self.assertEqual(self.run_job("build", self.config())[0], 0)
        self.of_ubuntu("2026-11-01")
        self.assertEqual(self.failing_result(state="failed", step="role")[0], 1)
        self.assertEqual(self.run_job("build", self.config(build__scheduled=True))[0], 0)
        self.assertEqual((self.image_state(), self.image_age()), (("failed", SEED_VERSION), ("2026-11-01", "old")))
        self.fresh_vm()
        self.fake.results = [dict(GOOD_RESULT)]
        self.fake.after_ack = [dict(SEALED_RESULT)]
        self.assertEqual(self.run_job("build", self.config())[0], 0, self.stdout)
        self.assertEqual((self.image_state(), self.image_age()[0]), (("template", SEED_VERSION), "2026-12-13"))

    def test_a_limit_that_is_no_number_of_days_starts_nothing(self):
        for limit in ("max_age_days", "max_packages_age_days"):
            for value in (0, -30, "30", None, True):
                code, events = self.run_job("build", self.config(**{f"build__{limit}": value}))
                self.assertEqual((code, events[-1]["code"]), (2, "config_incomplete" if value is None else "config_invalid"), (limit, value))
        self.assertEqual(self.fake.calls, [])

    def test_the_image_says_what_it_is_from_the_start_of_its_build(self):
        """Labels, which kube-state-metrics exports: the notice may not read this ConfigMap, and has to report it."""
        self.assertEqual(self.image_state(), (None, None), "no build was started")
        child = self.spawn("build", self.config(build__deadline_seconds=60))
        self.fake.results = [{"version": 1, "state": "running", "step": "role"}] * 3000
        self.until(lambda: self.image_state()[0], "no state was written")
        self.assertEqual(self.image_state(), ("building", SEED_VERSION))
        self.ended(child)
        # A label that cannot be written ends no build: the image is made all the same, and the next run says it.
        self.fresh_vm()
        self.make_configmap(IMAGE_MAP)
        self.fake.results = [dict(GOOD_RESULT)]
        (self.state / f"patch-fails-{IMAGE_MAP}").touch()
        code, events = self.run_job("build", self.config())
        # After the build, this run ends red for the word on the age.
        self.assertEqual((code, events[-2]["event"], events[-1]["code"]), (1, "build_done", "image_age_not_written"), self.stdout)
        self.assertIn({"event": "image_state_not_written", "state": "building"}, events)
        self.assertEqual((self.image_state(), self.image_age()), (("template", SEED_VERSION), ("2026-12-13", None)))
        self.assertEqual(self.data(IMAGE_MAP)["image_digest"], DIGEST)
        (self.state / f"patch-fails-{IMAGE_MAP}").unlink()
        self.assertEqual(self.run_job("build", self.config())[0], 0, self.stdout)
        self.assertIn(self.image_age()[1], ("fresh", "old"))

    def test_a_template_that_still_has_a_drive_of_the_build_is_refused(self):
        self.assertEqual(self.run_job("build", self.config())[0], 0)
        self.make_configmap(IMAGE_MAP)
        self.fake.vms[BUILD_VMID]["config"]["scsi3"] = "local-lvm:vm-1-disk-3"
        code, events = self.run_job("build", self.config())
        self.assertEqual((code, events[-1]["code"], events[-1]["drives"]), (1, "build_drives_still_attached", ["scsi3"]))
        self.assertEqual(self.data(IMAGE_MAP), {})

    def test_a_vm_without_the_build_marker_is_refused(self):
        self.fake.vms[BUILD_VMID]["config"]["description"] = "some other VM"
        code, events = self.run_job("build", self.config())
        self.assert_refused_build(code, events, "marker_missing")
        # It waits for the applier, reading only; nothing is started or written.
        self.assertEqual(set(self.fake.calls), {("GET", "/pools"), ("GET", f"{self.VM}/config")})

    def test_a_vm_outside_the_pool_is_refused(self):
        self.fake.pool_members = [m for m in self.fake.pool_members if m["vmid"] != BUILD_VMID]
        code, events = self.run_job("build", self.config())
        self.assert_refused_build(code, events, "vm_not_in_pool")
        self.assertEqual(set(self.fake.calls), {("GET", "/pools")})

    def fresh_vm(self):
        self.fake.vms[BUILD_VMID] = {"status": "stopped", "config": dict(BUILD_CONFIG)}
        self.fake.files.clear()
        self.fake.writes.clear()

    def failing_result(self, **changes):
        self.fresh_vm()
        self.fake.results = [{**GOOD_RESULT, **changes}]
        code, events = self.run_job("build", self.config())
        self.assertFalse(self.fake.writes, "a refused result must not be acknowledged")
        return code, events

    def assert_closed(self, word):
        """The build is over for good: its VM is off and says why, no later run starts it or makes an image of it, and a
        later scheduled run is no second failure."""
        self.assertEqual((self.fake.vms[BUILD_VMID]["status"], self.word()), ("stopped", "failed:" + word))
        before = len(self.fake.changes())
        code, events = self.run_job("build", self.config(build__scheduled=True))
        self.assertEqual((code, events[-1]), (0, {"event": "build_closed", "why": word}))
        self.assertEqual(self.image_state(), ("failed", SEED_VERSION), "so that a replacement is proposed")
        self.assertEqual(self.fake.changes()[before:], [])
        self.assert_no_image()

    def test_a_result_that_is_not_good_closes_the_build(self):
        for changes, code, word in (
                ({"source_commit": "c" * 40}, "source_commit_mismatch", "source_commit_mismatch"),
                ({"role_rc": 2}, "check_failed", "check_failed-role_rc"),
                ({"image_check_summary": "tools-parity: 23 tools, 1 failed"}, "check_failed", "check_failed-image_check_summary"),
                ({"tools_parity_summary": "tools-parity: 23 tools, 1 failed"}, "check_failed", "check_failed-tools_parity_summary"),
                ({"state": "failed", "step": "role"}, "build_failed", "build_failed-role"),
                ({"failed_checks": ["no unit ssh.service"]}, "result_invalid", "result_invalid-failed_checks"),
                ({"output": "command output does not belong here"}, "result_invalid", "result_invalid"),
                ({"relay_commit": "main"}, "result_invalid", "result_invalid-relay_commit")):
            with self.subTest(word):
                self.assert_refused_build(*self.failing_result(**changes), code)
                self.assert_closed(word)

    def test_a_failed_build_says_why_in_its_last_line_and_in_the_record(self):
        why = {"step": "role", "task": "Stop on a failed image check", "checks": ["no user key or credential file", "no user ubuntu"]}
        failed = {"state": "failed", "step": "role", "role_rc": 2, "failed_task": why["task"], "failed_checks": why["checks"]}
        self.assert_refused_build(*self.failing_result(**failed), "build_failed")
        self.assertEqual({"event": "failed", "code": "build_failed", **why}, json.loads(self.stdout.splitlines()[-1]))
        kept = {"release": SEED_VERSION, "code": "build_failed", **why}
        self.assertEqual(kept, json.loads(self.data(IMAGE_MAP)["build_failure"]))
        self.assert_closed("build_failed-role")
        self.assertEqual(kept, json.loads(self.data(IMAGE_MAP)["build_failure"]), "a later run leaves it there")
        # The next image has the record for itself.
        self.fresh_vm()
        self.fake.results = [dict(GOOD_RESULT)]
        self.assertEqual(self.run_job("build", self.config())[0], 0, self.stdout + self.stderr)
        self.assertNotIn("build_failure", self.data(IMAGE_MAP))

    def test_a_failed_build_says_names_and_nothing_else(self):
        """The guest writes them. What has not the shape of a name is left out, and the build has failed all the same."""
        token = "s." + "A1" * 12
        for task, checks, said in (("x" * 201, "no list", {}), ({"a": 1}, [], {}), ("a\nb", [1, None, "", "c\nd", TOKEN, token], {}),
                                   (token, ["no user ubuntu", '"', "tool fd"], {"checks": ["no user ubuntu", "tool fd"]}),
                                   (None, [f"check {n}" for n in range(12)], {"checks": [f"check {n}" for n in range(9)]})):
            with self.subTest(task=task, checks=checks):
                self.assertEqual({"step": "role", **said},
                                 job.where_it_failed({"step": "role", "failed_task": task, "failed_checks": checks}))
        self.assertEqual({"step": None}, job.where_it_failed({"step": "a\nb"}))

    def test_a_record_that_cannot_be_written_changes_nothing_else(self):
        self.in_process()
        failure = job.Failure("build_failed", step="role")
        with mock.patch.object(job, "patch_configmap", side_effect=job.Failure("kubectl_failed")):
            job.keep_failure(self.config(), IMAGE_MAP, SEED_VERSION, failure)
        with mock.patch.object(job, "patch_configmap", return_value=False):
            job.keep_failure(self.config(), IMAGE_MAP, SEED_VERSION, failure)
        self.assertEqual([{"event": "build_failure_not_kept"}] * 2, self.said)

    def test_a_timeout_closes_the_build(self):
        self.fake.results = [{"version": 1, "state": "running", "step": "role"}]
        code, events = self.run_job("build", self.config(build__deadline_seconds=5))
        self.assert_refused_build(code, events, "timeout")
        self.assertEqual(events[-1]["waiting_for"], "build_result")
        self.assert_closed("timeout-build_result")

    def test_a_seal_that_failed_or_is_of_another_image_closes_the_build(self):
        for last, code, word in (({"state": "failed", "step": "sealed-check"}, "seal_failed", "seal_failed-sealed-check"),
                                 ({"manifest_sha256": "0" * 64}, "digest_mismatch", "digest_mismatch")):
            with self.subTest(word):
                self.fresh_vm()
                self.fake.results = [dict(GOOD_RESULT)]
                self.fake.after_ack = [dict(GOOD_RESULT), {**SEALED_RESULT, **last}]
                self.assert_refused_build(*self.run_job("build", self.config()), code)
                self.assert_closed(word)

    def test_a_vm_that_went_off_without_its_own_word_is_no_image(self):
        """Powered off by hand, by the host, by anything: before the verdict, and between the ack and the seal."""
        for moment in ("before the verdict", "after the ack"):
            with self.subTest(moment):
                self.fresh_vm()
                self.fake.results = [{"version": 1, "state": "running", "step": "role"}]
                self.fake.after_ack = []
                if moment == "after the ack":
                    self.fake.results = [dict(GOOD_RESULT)]
                child = self.spawn("build", self.config(build__deadline_seconds=60))
                self.until(lambda: self.fake.writes if moment == "after the ack" else
                           ("GET", f"{self.VM}/agent/file-read") in self.fake.calls, moment)
                self.fake.vms[BUILD_VMID]["status"] = "stopped"
                stdout, _ = child.communicate(timeout=30)
                self.assertEqual((child.returncode, json.loads(stdout.splitlines()[-1])["code"]), (1, "vm_powered_off"))
                self.assert_closed("vm_powered_off")
                self.fake.calls.clear()
                self.fake.bodies.clear()

    def test_a_vm_that_was_started_once_and_is_off_is_not_started_again(self):
        """Nobody watched when it went off. Its result is gone with it, so nobody can say that it is whole."""
        self.fake.vms[BUILD_VMID]["config"]["description"] += "\nrelay-build-state=started:20261225T100000Z"
        self.assert_refused_build(*self.run_job("build", self.config()), "vm_powered_off")
        self.assertFalse([end for _, end, _ in self.fake.changes() if end == "status/start"])
        self.assert_closed("vm_powered_off")

    def test_a_state_that_cannot_be_read_is_refused(self):
        for state in ("sealed", "sealed:" + DIGEST, "done:1", "started:yesterday", "started:20261399T000000Z",
                      "failed:x\nrelay-build-state=sealed:%s:%s" % (DIGEST, RELAY_COMMIT)):
            with self.subTest(state):
                self.fake.vms[BUILD_VMID]["config"]["description"] = BUILD_DESCRIPTION + "\nrelay-build-state=" + state
                self.assert_refused_build(*self.run_job("build", self.config()), "build_state_unclear")
        self.assertEqual(self.fake.changes(), [])

    def test_a_vm_that_could_not_be_started_is_started_by_the_next_run(self):
        self.fake.start_works = False
        self.assert_refused_build(*self.run_job("build", self.config()), "build_vm_not_started")
        self.assertIsNone(self.word())
        self.fake.start_works = True
        self.assertEqual(self.run_job("build", self.config())[0], 0, self.stdout + self.stderr)

    def test_a_401_and_a_403_stop_the_run(self):
        self.fake.token = "automation@pve!sample=" + "1e" * 16
        code, events = self.run_job("build", self.config())
        self.assert_refused_build(code, events, "unauthorized")
        self.assertEqual(self.fake.calls, [("GET", "/pools")])
        self.fake.token, self.fake.forbid_all = TOKEN, True
        code, events = self.run_job("build", self.config())
        self.assert_refused_build(code, events, "forbidden")
        self.assertNotIn("refused, with a body", self.stdout + self.stderr)

    def test_a_certificate_of_another_ca_is_not_accepted(self):
        code, events = self.run_job("build", self.config(proxmox__ca_file=str(self.pki / "other-ca.crt")))
        self.assert_refused_build(code, events, "transport")
        self.assertEqual(self.fake.calls, [])
        empty = self.work / "empty-ca.crt"
        empty.write_text("")
        code, events = self.run_job("build", self.config(proxmox__ca_file=str(empty)))
        self.assert_refused_build(code, events, "ca_file_invalid", exit_status=2)

    def test_a_token_on_a_disk_is_refused_before_any_request(self):
        disk = self.work / "token"
        disk.write_text(TOKEN + "\n")
        if job.filesystem_of(str(disk)) in job.MEMORY_FILESYSTEMS:
            self.skipTest("the temporary directory is itself memory-backed here")
        code, events = self.run_job("build", self.config(build__token_file=str(disk)))
        self.assert_refused_build(code, events, "token_path_not_memory_backed", exit_status=2)
        self.assertEqual(self.fake.calls, [])

    def test_every_unset_site_value_refuses_before_any_request(self):
        for variable in ("pve_endpoint", "node_name", "build_pool_id", "template_vmid", "image_url", "image_sha256",
                         "source_commit", "seed_version", "apt_snapshot", "protection"):
            for placeholder in ("", "UNSET"):
                with self.subTest(variable=variable, placeholder=placeholder):
                    code, events = self.run_job("build", self.config(**{f"site__template__{variable}": placeholder}))
                    self.assert_refused_build(code, events, "site_unset", exit_status=2)
                    self.assertEqual(events[-1]["unset"], [f"relay-agent-template.{variable}"])
                    self.assertEqual(self.fake.calls, [])

    def test_a_null_setting_refuses_before_any_request(self):
        code, events = self.run_job("build", self.config(build__template_name_prefix=None))
        self.assert_refused_build(code, events, "config_incomplete", exit_status=2)
        self.assertEqual(events[-1]["unset"], ["build.template_name_prefix"])
        self.assertEqual(self.kubectl_calls(), [])

    def test_no_vm_runs_on_a_node_without_heat_limits(self):
        for command in ("build", "probe", "gate-r1"):
            for node in ("ai-node1", "ai-node2", "ai-node4"):
                with self.subTest(command=command, node=node):
                    code, events = self.run_job(command, self.config(site__template__node_name=node), run_id="r0-1")
                    self.assertEqual((code, events[-1]["code"], events[-1]["node"]), (2, "node_without_heat_limits", node))
        self.assertEqual(self.fake.calls, [])

    def test_the_build_waits_for_a_vm_that_is_not_there_yet(self):
        del self.fake.vms[BUILD_VMID]
        self.fake.pool_members = []

        def made_after_the_first_look():
            while not self.fake.calls:
                time.sleep(0.05)
            time.sleep(0.2)
            self.fake.add_vm(BUILD_VMID, **BUILD_CONFIG)

        threading.Thread(target=made_after_the_first_look, daemon=True).start()
        code, events = self.run_job("build", self.config(build__wait_vm_seconds=10, build__poll_seconds=0.05))
        self.assertEqual(code, 0, self.stdout + self.stderr)
        self.assertIn({"event": "waiting_for_vm", "reason": "vm_not_in_pool"}, events)

    def test_a_scheduled_build_ends_quietly_while_its_vm_is_not_there_and_changes_nothing(self):
        """The CronJob's mode: "not there yet" is the end of a run. Without it, it stays a failure."""
        del self.fake.vms[BUILD_VMID]
        self.fake.pool_members = []
        code, events = self.run_job("build", self.config(build__scheduled=True, build__wait_vm_seconds=0.2,
                                                         build__poll_seconds=0.05))
        self.assertEqual(code, 0, self.stdout + self.stderr)
        self.assertEqual(events[-1], {"event": "build_waiting", "reason": "vm_not_in_pool"})
        self.assertEqual([call for call in self.fake.calls if call[0] != "GET"], [], "nothing was changed")
        self.assertFalse(any("replace" in call for call in self.kubectl_calls()), "no ConfigMap was written")
        code, events = self.run_job("build", self.config(build__wait_vm_seconds=0.2, build__poll_seconds=0.05))
        self.assertNotEqual(code, 0)
        self.assertNotIn("build_waiting", [event["event"] for event in events])

    def test_a_schedule_that_runs_before_the_applier_made_its_objects_waits(self):
        """The unit of the Jobs runs before the VM unit: the change notice is one of them."""
        config = self.config(build__scheduled=True)
        (self.state / "terraform-relay-agent-template.json").unlink()
        for command, run in (("build", "img-1"), ("probe", "r0-1")):
            code, events = self.run_job(command, config, run_id=run)
            self.assertEqual((code, events[-1]), (0, {"event": f"{command}_waiting", "reason": "terraform_not_there"}),
                             self.stdout + self.stderr)
        self.assertEqual(self.fake.calls, [])
        (self.state / "terraform-fails").touch()
        for command, run in (("build", "img-1"), ("probe", "r0-1")):
            code, events = self.run_job(command, self.config(build__scheduled=True), run_id=run)
            self.assertEqual((code, events[-1]["code"]), (1, "terraform_read_failed"), "every other error is a failure")

    def test_a_scheduled_build_still_fails_on_a_failed_verdict(self):
        self.fake.results = [{**GOOD_RESULT, "state": "failed", "step": "role"}]
        code, events = self.run_job("build", self.config(build__scheduled=True))
        self.assert_refused_build(code, events, "build_failed")
        self.assertNotIn("build_waiting", [event["event"] for event in events])

    def test_an_unknown_argument_is_not_echoed(self):
        done = subprocess.run([sys.executable, "-B", str(SCRIPT), "build", "--token", TOKEN],
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 2)
        self.assertNotIn(TOKEN, done.stdout + done.stderr)


class BuildAndTheApi(JobCase):
    """A Proxmox API that is away for a moment (a restart of its proxy) costs no build of three hours."""

    def test_the_build_outlives_it(self):
        self.fake.vms[BUILD_VMID]["status"] = "running"
        self.fake.vms[BUILD_VMID]["config"]["description"] += "\nrelay-build-state=started:" + time.strftime(
            "%Y%m%dT%H%M%SZ", time.gmtime())
        self.fake.ping_failures = 0
        self.fake.up_after_seal = 0
        # The first one that moves the deadline of the VM that is taken over, and two that say it is sealed.
        self.fake.hiccups = [["GET", "/agent/file-read", "", 2, 0], ["POST", "/agent/file-write", "", 1, 0],
                             ["PUT", "/config", "relay-build-state=started:", 1, 500], ["PUT", "/config", "relay-build-state=sealed:", 2, 500]]
        code, events = self.run_job("build", self.config(build__deadline_seconds=30))
        self.assertEqual(code, 0, self.stdout + self.stderr)
        self.assertEqual([left for *_, left, _ in self.fake.hiccups], [0, 0, 0, 0], "each of them was met")
        self.assertIn({"event": "deadline_not_moved", "code": "api_status"}, events)
        self.assertEqual(self.data(IMAGE_MAP)["image_digest"], DIGEST)

    def test_a_refusal_is_no_hiccup(self):
        self.fake.hiccups = [["GET", "/agent/file-read", "", 1, 403]]
        self.assert_refused_build(*self.run_job("build", self.config()), "forbidden")

    def test_a_vm_without_a_deadline_is_not_started(self):
        self.fake.hiccups = [["PUT", "/config", '"deadline"', 1, 500]]
        self.assert_refused_build(*self.run_job("build", self.config()), "api_status")
        self.assertNotIn("status/start", [end for _, end, _ in self.fake.changes()])


class BuildDrives(JobCase):
    """What only the build needed is off before the VM becomes a template, the relay release's disk (scsi3) above all:
    acceptance point (b) of the guest package. The driver reads the VM's configuration again after it took them off."""

    def test_a_drive_that_does_not_go_away_refuses_the_template(self):
        for drive, left in (("scsi3", ["scsi3"]), ("unused0", ["unused0"]), ("ide2", ["ide2"])):
            with self.subTest(drive):
                self.fake.vms[BUILD_VMID] = {"status": "stopped", "config": dict(BUILD_CONFIG)}
                self.fake.files.clear()
                self.fake.results, self.fake.after_ack = [dict(GOOD_RESULT)], [dict(SEALED_RESULT)]
                self.fake.stuck_drives = (drive,)
                code, events = self.run_job("build", self.config())
                self.assert_refused_build(code, events, "build_drives_still_attached")
                self.assertEqual(events[-1]["drives"], left)
                self.assertEqual(self.word(), f"sealed:{DIGEST}:{RELAY_COMMIT}")
        # The image is whole all the same: a later run finishes it when the drive goes.
        self.fake.stuck_drives = ()
        self.fake.calls.clear()
        self.fake.bodies.clear()
        code, _ = self.run_job("build", self.config())
        self.assertEqual(code, 0, self.stdout + self.stderr)
        self.assertNotIn("status/start", [end for _, end, _ in self.fake.changes()])
        self.assertEqual(self.data(IMAGE_MAP)["build_result"], '{"recovered": true}')

    def test_a_drive_nobody_knows_is_not_deleted_and_refuses_the_template(self):
        for drive in ("scsi1", "scsi4", "virtio0", "sata1"):
            with self.subTest(drive):
                self.fake.vms[BUILD_VMID] = {"status": "stopped", "config": {**BUILD_CONFIG, drive: "local-lvm:vm-1-disk-9"}}
                self.fake.files.clear()
                self.fake.results, self.fake.after_ack = [dict(GOOD_RESULT)], [dict(SEALED_RESULT)]
                code, events = self.run_job("build", self.config())
                self.assert_refused_build(code, events, "build_drives_still_attached")
                self.assertEqual(events[-1]["drives"], [drive])
                self.assertIn(drive, self.fake.vms[BUILD_VMID]["config"])

    def test_the_template_is_protected_as_the_applier_was_told(self):
        for wanted, kept in (("true", "1"), ("false", "0")):
            with self.subTest(wanted):
                self.fake.vms[BUILD_VMID] = {"status": "stopped", "config": {**BUILD_CONFIG, "protection": int(kept)}}
                self.fake.files.clear()
                self.fake.results, self.fake.after_ack = [dict(GOOD_RESULT)], [dict(SEALED_RESULT)]
                self.assertEqual(self.run_job("build", self.config(site__template__protection=wanted))[0], 0, self.stdout)
                self.assertEqual(self.fake.vms[BUILD_VMID]["config"]["protection"], kept)

    def test_a_run_that_was_cut_off_while_it_made_the_template_is_finished_by_the_next(self):
        config = self.fake.vms[BUILD_VMID]["config"]
        config.update(protection=0, unused0=config.pop("scsi3"),
                      description=f"{BUILD_DESCRIPTION}\nrelay-build-state=sealed:{DIGEST}:{RELAY_COMMIT}")
        self.assertEqual(self.run_job("build", self.config())[0], 0, self.stdout + self.stderr)
        self.assertEqual({key for key in config if job.DRIVE.match(key) or key == "cicustom"}, {"scsi0", "scsi2"})
        self.assertEqual((config["template"], config["protection"]), (1, "1"))


class TemplateSettings(JobCase):
    """What every clone takes over from the template: without any one of these the relay provider starts nothing."""

    def build(self, **config):
        vm = self.fake.vms[BUILD_VMID] = {"status": "stopped", "config": {**BUILD_CONFIG, **config}}
        self.fake.files.clear()
        self.fake.results, self.fake.after_ack = [dict(GOOD_RESULT)], [dict(SEALED_RESULT)]
        return vm, *self.run_job("build", self.config())

    def assert_refused(self, settings, code, events):
        self.assert_refused_build(code, events, "template_settings_differ")
        self.assertEqual(events[-1]["settings"], settings)

    def test_the_template_carries_what_the_provider_reads_back(self):
        for nic in ("virtio=BC:24:11:00:00:01,bridge=sample0", "virtio=BC:24:11:00:00:01,bridge=sample0,firewall=0",
                    BUILD_CONFIG["net0"]):
            with self.subTest(nic):
                self.make_configmap(IMAGE_MAP)
                vm, code, _ = self.build(net0=nic)
                self.assertEqual(code, 0, self.stdout + self.stderr)
                self.assertEqual((vm["config"]["net0"], vm["config"]["reboot"]), (BUILD_CONFIG["net0"], "0"))
                self.assertEqual(vm["firewall"], FIREWALL)

    def test_a_setting_that_was_not_taken_makes_no_template(self):
        for deaf, wrong in (("net0", "net0"), ("reboot", "reboot"), ("firewall/options", "firewall_options"),
                            ("firewall/rules", "firewall_rules")):
            with self.subTest(deaf):
                self.fake.deaf = (deaf,)
                _, code, events = self.build(net0="virtio=BC:24:11:00:00:01,bridge=sample0")
                self.assert_refused([wrong], code, events)

    def test_a_nic_or_a_rule_that_is_not_ours_makes_no_template(self):
        nic = BUILD_CONFIG["net0"]
        for change in ({"net1": nic}, {"net0": nic + ",tag=5"}, {"net0": nic + ",trunks=1;2"}, {"net0": "virtio"}):
            with self.subTest(change):
                self.assert_refused(["net0"], *self.build(**change)[1:])
        vm, made = self.build(net1=nic)[0], len(self.fake.changes())
        del vm["config"]["net1"]
        for rules in ([{"type": "in", "action": "ACCEPT", "enable": "1"}], FIREWALL["rules"] * 2,
                      [{**FIREWALL["rules"][0], "enable": "0"}], [{**FIREWALL["rules"][0], "action": "other"}],
                      [{**FIREWALL["rules"][0], "source": "192.0.2.1"}]):
            with self.subTest(rules):
                vm["firewall"] = {"options": {}, "rules": [dict(rule) for rule in rules]}
                self.assert_refused(["firewall_rules"], *self.run_job("build", self.config()))
        # The next run finishes it when the foreign rule is gone, and does not add a second one of its own.
        vm["firewall"]["rules"] = [dict(FIREWALL["rules"][0])]
        self.assertEqual(self.run_job("build", self.config())[0], 0, self.stdout + self.stderr)
        self.assertEqual(vm["firewall"], FIREWALL)
        self.assertNotIn("status/start", [end for _, end, _ in self.fake.changes()[made:]], "an image that ran is none")

    def test_a_template_that_lost_a_setting_is_not_published(self):
        vm, code, _ = self.build()
        self.assertEqual(code, 0, self.stdout + self.stderr)
        for lose, wrong in ((lambda v: v["config"].pop("reboot"), "reboot"),
                            (lambda v: v["config"].update(net0=BUILD_CONFIG["net0"].replace("firewall=1", "firewall=0")), "net0"),
                            (lambda v: v["firewall"]["options"].pop("macfilter"), "firewall_options"),
                            (lambda v: v["firewall"]["rules"].clear(), "firewall_rules")):
            with self.subTest(wrong):
                self.make_configmap(IMAGE_MAP)
                self.fake.vms[BUILD_VMID] = copy.deepcopy(vm)
                lose(self.fake.vms[BUILD_VMID])
                code, events = self.run_job("build", self.config())
                self.assertEqual((code, events[-1]["code"], events[-1]["settings"]), (1, "template_settings_differ", [wrong]))
                self.assertEqual(self.data(IMAGE_MAP), {})

    def test_the_group_is_the_one_of_the_firewall_module(self):
        import relay_agent_firewall
        self.assertEqual(job.FIREWALL_RULE["action"], relay_agent_firewall.GROUP)


class Watched(JobCase):
    """A VM never runs long without a run that watches it: the lease, and what the next scheduled run does."""

    def cut_off(self, command, config, up, run_id="img-1", how="kill"):
        child = self.spawn(command, config, run_id)
        self.until(up, "the VM did not get that far")
        getattr(child, how)()
        child.communicate(timeout=30)
        return child

    def test_the_next_run_takes_over_a_build_whose_pod_was_killed(self):
        running = {"version": 1, "state": "running", "step": "role"}
        self.fake.results = [dict(running)]
        config = self.config(build__scheduled=True, build__deadline_seconds=60, heat__watch_seconds=60)
        self.cut_off("build", config, lambda: ("GET", f"{Build.VM}/agent/file-read") in self.fake.calls)
        # Its lease still counts: another run leaves the VM alone.
        before = len(self.fake.changes())
        code, events = self.run_job("build", config)
        self.assertEqual((code, events[-1]), (0, {"event": "build_waiting", "reason": "watched_by_another_run"}))
        self.assertEqual((self.fake.changes()[before:], self.fake.vms[BUILD_VMID]["status"]), ([], "running"))
        # It ended, and the lease with it.
        self.lease_ages("build", 61)
        self.fake.results = [dict(running), dict(GOOD_RESULT)]
        code, events = self.run_job("build", config)
        self.assertEqual(code, 0, self.stdout + self.stderr)
        self.assertIn("build_vm_taken_over", [event["event"] for event in events])
        self.assertEqual([end for _, end, _ in self.fake.changes()].count("status/start"), 1)
        self.assertEqual(self.data(IMAGE_MAP)["image_digest"], DIGEST)

    def test_a_run_that_takes_over_does_not_give_the_build_more_time(self):
        self.fake.vms[BUILD_VMID]["status"] = "running"
        self.fake.vms[BUILD_VMID]["config"]["description"] += "\nrelay-build-state=started:20261225T100000Z"
        self.fake.results = [{"version": 1, "state": "running", "step": "role"}]
        self.assert_refused_build(*self.run_job("build", self.config(build__deadline_seconds=600)), "timeout")
        self.assertEqual(self.fake.vms[BUILD_VMID]["status"], "stopped")

    def test_a_pod_that_is_ended_leaves_the_build_to_the_next_run_at_once(self):
        self.fake.results = [{"version": 1, "state": "running", "step": "role"}]
        child = self.cut_off("build", self.config(build__deadline_seconds=60),
                             lambda: ("GET", f"{Build.VM}/agent/file-read") in self.fake.calls, how="terminate")
        self.assertEqual((child.returncode, self.data(WATCH), self.fake.vms[BUILD_VMID]["status"]), (1, {}, "running"))
        self.fake.results = [dict(GOOD_RESULT)]
        self.assertEqual(self.run_job("build", self.config(build__deadline_seconds=60))[0], 0, self.stdout + self.stderr)

    def test_a_sealed_vm_that_does_not_go_off_is_no_image(self):
        """It was started again: an image that has run is none."""
        self.fake.vms[BUILD_VMID]["status"] = "running"
        config = self.fake.vms[BUILD_VMID]["config"]
        config["description"] += f"\nrelay-build-state=sealed:{DIGEST}:{RELAY_COMMIT}"
        self.in_process()
        clock = job.Clock
        with mock.patch.object(job, "Clock", lambda seconds, poll: clock(0.2 if seconds == 600 else seconds, poll)):
            with self.assertRaises(job.Failure) as caught:
                job.build(self.config())
        self.assertEqual((caught.exception.code, self.word()), ("timeout", "failed:timeout-power_off"))
        self.assertEqual(self.fake.vms[BUILD_VMID]["status"], "stopped")
        self.assert_no_image()

    def test_the_host_ends_a_vm_that_nobody_watches_any_more(self):
        """What the host's own script reads of the VM, with the job's deadline in it: also when the cluster is gone."""
        path = ROOT / "ansible/roles/relay_agent_vm_deadline_stop/files/relay-agent-vm-deadline-stop.py"
        spec = importlib.util.spec_from_file_location("relay_agent_vm_deadline_stop", path)
        host = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {spec.name: host}):
            spec.loader.exec_module(host)
        self.in_process()
        pve = mock.Mock()
        pve.vm = lambda vmid, rest: rest
        config = {"description": TEST_DESCRIPTION}
        pve.request = lambda method, _path, body=None: config.update(body) if body else dict(config)
        monotonic, wall = [1000.0], [1_800_000_000.0]
        with mock.patch.object(job.time, "monotonic", lambda: monotonic[0]), \
                mock.patch.object(job.time, "time", lambda: wall[0]):
            deadline = job.Deadline(pve, TEST_VMID)
            deadline.renew()
            first = host.parse_marker(config["description"])
            self.assertEqual(first.deadline_epoch, wall[0] + job.UNWATCHED_SECONDS)
            for passed, moved in ((job.RENEW_SECONDS - 1, 0), (1, job.RENEW_SECONDS)):
                monotonic[0] += passed
                wall[0] += passed
                deadline.renew()
                now = host.parse_marker(config["description"])
                self.assertEqual(now.deadline_epoch - first.deadline_epoch, moved)
            self.assertEqual(config["description"].partition("\n")[2], TEST_DESCRIPTION)

            # Proxmox does not answer for a moment: the old deadline stands, and the next look tries again.
            def refuse(*_args):
                raise job.ApiStatus(503)

            answer, pve.request = pve.request, refuse
            monotonic[0] += job.RENEW_SECONDS
            deadline.renew()
            with self.assertRaises(job.Failure):  # but no VM starts without a first one
                job.Deadline(pve, TEST_VMID).renew()
            pve.request = answer
            job.describe(pve, TEST_VMID, job.without_deadline)
            self.assertEqual(config["description"], TEST_DESCRIPTION)

    def test_a_test_vm_whose_pod_was_killed_is_powered_off_by_the_next_run(self):
        self.fake.ping_failures = 0
        self.fake.probe_answers = None  # it waits for the answer to its first request when it is cut off
        config = self.config(probe__deadline_seconds=60, heat__watch_seconds=60)  # the next run begins within it, on a slow computer too
        self.cut_off("probe", config, lambda: any(name.endswith("/request.json") for name, _ in self.fake.writes), "r0-1")
        before = len(self.fake.changes())
        code, events = self.run_job("probe", config, run_id="r0-1")
        self.assertEqual((code, events[-1]), (0, {"event": "probe_waiting", "reason": "watched_by_another_run"}))
        self.assertEqual((self.fake.changes()[before:], self.fake.vms[TEST_VMID]["status"]), ([], "running"))
        self.lease_ages("test", 61)
        # Whatever else is wrong by then: the power-off comes before the settings, the image and the attempts.
        for change in ({"probe__mode": "none"}, {"probe__max_attempts": 1}, {"probe__image_digest_file": "/none"}):
            with self.subTest(change):
                self.fake.vms[TEST_VMID]["status"] = "running"
                _, events = self.run_job("probe", self.config(**change), run_id="r0-1")
                self.assertIn("unwatched_test_vm_powered_off", [event["event"] for event in events])
                self.assertEqual(self.fake.vms[TEST_VMID]["status"], "stopped")

    def lease(self, seconds=30):
        self.in_process()
        return job.Lease(self.config(heat__watch_seconds=seconds), "build")

    def test_one_run_at_a_time_holds_a_lease(self):
        first, second = self.lease(), self.lease()
        self.assertTrue(first.take())
        self.assertFalse(second.take())
        first.drop()
        self.assertTrue(second.take())
        first.drop()  # not the holder any more: it takes nothing away
        self.assertEqual(json.loads(self.data(WATCH)["build"])["holder"], second.holder)

    def test_of_two_runs_that_write_at_the_same_moment_one_is_refused(self):
        first, second = self.lease(), self.lease()
        version, _ = first._read()
        self.assertTrue(second._write(version, second._mine()))
        self.assertFalse(first._write(version, first._mine()))
        self.assertFalse(first.take())

    def test_a_lease_that_ended_or_makes_no_sense_locks_nobody_out(self):
        for value in (json.dumps({"holder": "x", "until": time.time() - 1}), json.dumps({"holder": "x", "until": time.time() + 9e6}),
                      json.dumps({"holder": "x"}), "[]", "no JSON", json.dumps({"holder": "x", "until": "soon"})):
            with self.subTest(value):
                self.make_configmap(WATCH, {"build": value})
                self.assertTrue(self.lease().take())

    def test_a_renewal_that_fails_ends_no_watch_and_one_that_finds_another_holder_does(self):
        lease = self.lease()
        self.assertTrue(lease.take())
        reads = len(self.kubectl_calls())
        lease.renew()
        self.assertEqual(len(self.kubectl_calls()), reads, "not due yet")
        (self.state / f"patch-fails-{WATCH}").touch()
        lease.renewed -= 11
        lease.renew()
        self.assertEqual(self.said, [{"event": "watch_not_renewed", "vm": "build"}])
        (self.state / f"patch-fails-{WATCH}").unlink()
        self.make_configmap(WATCH, {"build": json.dumps({"holder": "another", "until": time.time() + 30})})
        lease.renewed -= 11
        for _ in range(2):
            with self.assertRaises(job.Failure) as caught:
                lease.renew()
            self.assertEqual(caught.exception.code, "watch_lost")

    def test_a_run_that_lost_its_watch_does_not_touch_the_vm(self):
        self.fake.vms[BUILD_VMID]["status"] = "running"
        pve = self.pve(BUILD_VMID)

        def lost():
            raise job.Failure("watch_lost")

        self.in_process()
        with mock.patch.object(job.Pve, "task", lambda self, upid, clock, what: clock.wait(what)), \
                self.assertRaises(job.Failure) as caught:
            job.power_off(pve, BUILD_VMID, 1, 0.01, lost)
        self.assertEqual(caught.exception.code, "watch_lost")
        self.assertNotIn("status/stop", [end for _, end, _ in self.fake.changes()])

    def test_without_the_object_of_the_leases_no_vm_is_started(self):
        (self.state / f"configmap-{WATCH}.json").unlink()
        for command in ("build", "probe"):
            code, events = self.run_job(command, self.config(build__scheduled=True), run_id="r0-1")
            self.assertEqual((code, events[-1]["code"], events[-1]["name"]), (1, "configmap_read_failed", WATCH))
        self.assertEqual(self.fake.changes(), [])


class Client(JobCase):
    def test_a_vmid_outside_the_set_is_refused_before_any_request(self):
        pve = job.Pve(f"https://127.0.0.1:{self.server.server_address[1]}", str(self.pki / "good-ca.crt"),
                      str(self.token_file), NODE, {BUILD_VMID})
        for vmid in (OTHER_VMID, TEST_VMID, str(BUILD_VMID), True, None):
            with self.subTest(vmid=vmid), self.assertRaises(job.Refusal) as caught:
                pve.vm(vmid, "config")
            self.assertEqual(caught.exception.code, "vmid_outside_set")
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(pve.vm(BUILD_VMID, "config"), f"/nodes/{NODE}/qemu/{BUILD_VMID}/config")

    def test_the_token_file_is_read_for_every_request(self):
        pve = job.Pve(f"https://127.0.0.1:{self.server.server_address[1]}", str(self.pki / "good-ca.crt"),
                      str(self.token_file), NODE, {BUILD_VMID})
        pve.request("GET", "/pools", {"poolid": POOL})
        rotated = "automation@pve!sample=" + "2d" * 16
        self.token_file.write_text(rotated + "\n")
        with self.assertRaises(job.Failure) as caught:
            pve.request("GET", "/pools", {"poolid": POOL})
        self.assertEqual(caught.exception.code, "unauthorized")
        self.fake.token = rotated
        pve.request("GET", "/pools", {"poolid": POOL})

    def test_the_form_of_proxmoxs_own_certificates_is_accepted(self):
        """Python 3.13, which the Jobs run, turns on a check that Proxmox's CA and leaf do not pass (no Authority Key
        Identifier). Turned on here for every Python, and the client must have turned it off again and nothing else."""
        original = ssl.create_default_context

        def strict(*args, **kwargs):
            context = original(*args, **kwargs)
            context.verify_flags |= ssl.VERIFY_X509_STRICT
            return context

        with mock.patch.object(ssl, "create_default_context", strict):
            pve = job.Pve(f"https://127.0.0.1:{self.server.server_address[1]}", str(self.pki / "good-ca.crt"),
                          str(self.token_file), NODE, {BUILD_VMID})
        self.assertFalse(pve.context.verify_flags & ssl.VERIFY_X509_STRICT)
        self.assertEqual((pve.context.check_hostname, pve.context.verify_mode), (True, ssl.CERT_REQUIRED))
        self.assertTrue(pve.request("GET", "/pools", {"poolid": POOL}))

    def test_only_https_origins_without_credentials(self):
        for origin in ("http://127.0.0.1:8006", "https://user:pass@127.0.0.1:8006", "https://127.0.0.1/api2",
                       "127.0.0.1:8006"):
            with self.subTest(origin), self.assertRaises(job.Refusal):
                job.Pve(origin, str(self.pki / "good-ca.crt"), str(self.token_file), NODE, {BUILD_VMID})

    def test_an_origin_that_is_no_address_is_refused_by_name(self):
        for origin in ("https://127.0.0.1:port", "https://127.0.0.1:99999", "https://[::1:8006"):
            with self.subTest(origin):
                code, events = self.run_job("build", self.config(site__template__pve_endpoint=origin))
                self.assertEqual((code, events[-1]), (2, {"event": "refused", "code": "config_invalid", "path": "proxmox.origin"}), self.stderr)
        self.assertEqual(self.fake.calls, [])

    def test_the_script_has_no_insecure_switch(self):
        text = SCRIPT.read_text()
        for word in ("CERT_NONE", "_create_unverified_context", "check_hostname = False", "verify=False"):
            self.assertNotIn(word, text)


class Probe(JobCase):
    START, OFF, STOP = (("POST", end, body) for end, body in (
        ("status/start", {}), ("status/shutdown", {"timeout": "1", "forceStop": "1"}), ("status/stop", {})))

    def setUp(self):
        super().setUp()
        self.fake.ping_failures = 0

    def assert_waits(self, reason, *args, **more):
        """The run ends 0 and the test VM was not started: the next scheduled run asks again, without a commit."""
        code, events = self.run_job("probe", *args)
        self.assertEqual((code, events[-1]), (0, {"event": "probe_waiting", "reason": reason, **more}), self.stdout)
        self.assertNotIn(self.START, self.fake.changes(TEST_VMID))
        self.assertFalse(self.fake.writes)
        self.assertEqual(self.data(R0_MAP), {})

    def test_every_request_names_the_pinned_probe_and_every_verdict_is_stored(self):
        code, events = self.run_job("probe", self.config(), run_id="r0-1")
        self.assertEqual(code, 0, self.stdout + self.stderr)
        self.assertEqual([name for name, _ in self.fake.writes], [f"{REQUEST_DIR}/config.json", f"{REQUEST_DIR}/request.json"] * 3)
        for first, run, mode, only, settings in (
                (0, "r0-1-net-deny", "agent", ["network.hard-deny"], DENIED_SETTINGS),
                (2, "r0-1-net", "agent", ["network.internet"], NETWORK_SETTINGS),
                (4, "r0-1", "baseline", [], {"workspace": "/workspace"})):
            settings_sent, request = [content for _, content in self.fake.writes[first:first + 2]]
            self.assertEqual(json.loads(settings_sent), settings)
            self.assertEqual(json.loads(request), {
                "version": 2, "run_id": run, "mode": mode, "only": only, "probe_sha256": PROBE_SHA256,
                "config_sha256": hashlib.sha256(settings_sent).hexdigest()})
        self.assertEqual(self.replaced()["metadata"]["name"], R0_MAP)
        data = self.data(R0_MAP)
        self.assertRegex(data.pop("recorded_at"), r"\A\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\Z")
        self.assertTrue(json.loads(data.pop("outer"))["passed"])
        rows = [{"id": row, "status": "pass"} for row in ("network.hard-deny", "network.internet")]
        self.assertEqual(data, {
            "run_id": "r0-1", "passed": "true", "tools": "passed", "exit_code": "0", "report": '{"exitCode": 0, "rows": []}',
            "network_exit_code": "0",
            "network_report": json.dumps({"exitCode": 0, "rows": rows}), "image_digest": DIGEST,
            "probe_relay_commit": RELAY_COMMIT, "probe_sha256": PROBE_SHA256})
        self.assertFalse(any(f"/qemu/{BUILD_VMID}/" in path for _, path in self.fake.calls))
        self.assertEqual(self.data(WATCH), {}, "the lease is given back")
        self.assert_no_secret()

    def test_the_vm_runs_for_the_probe_and_no_longer(self):
        for answers, passed in (({"baseline": 0, "agent": 0}, True), ({"baseline": 1, "agent": 0}, True),
                                ({"baseline": 0, "agent": 1}, False), ({"baseline": 2, "agent": 2}, False)):
            with self.subTest(answers):
                self.fake.calls.clear()
                self.fake.bodies.clear()
                self.fake.probe_answers = answers
                run = "r0-%(baseline)d%(agent)d" % answers
                code, events = self.run_job("probe", self.config(), run_id=run)
                self.assertEqual(code, 0 if passed else 1, self.stdout + self.stderr)
                self.assertEqual((self.data(R0_MAP)["run_id"], self.data(R0_MAP)["passed"]), (run, str(passed).lower()))
                self.assertEqual(self.replaced()["metadata"]["labels"].get(job.R0_PASSED),
                                 job.r0_mark(run, DIGEST, 77, PROBE_SHA256) if passed else None, "what R1 waits for")
                power = [change for change in self.fake.changes(TEST_VMID) if change[1].startswith("status/")]
                self.assertEqual(power, [self.START] if passed else [self.START, self.OFF],
                                 "the host's guard stops it, in the drill, and without a drill the run does")
                self.assertEqual(self.fake.vms[TEST_VMID]["status"], "stopped")
                names = [event["event"] for event in events]
                self.assertLess(names.index("configmap_written"), names.index("test_vm_powered_off"))

    def test_a_row_that_did_not_pass_fails_the_run_whatever_the_exit_code_says(self):
        """A probe that does not know a row, leaves one out or only warns about it does not count as a pass."""
        for number, status in enumerate((None, "not-run", "external", "fail")):
            with self.subTest(status):
                self.fake.rows = {"network.hard-deny": status}
                code, events = self.run_job("probe", self.config(), run_id=f"r0-{number}")
                self.assertEqual((code, events[-1]), (1, {"event": "probe_done", "passed": False, "tools": "not-asked"}))
                self.assertEqual(self.data(R0_MAP)["passed"], "false")

    def test_a_counted_row_that_was_not_run_fails_the_run_and_the_record_has_its_words(self):
        self.fake.rows, self.fake.probe_answers = {"network.hard-deny": "not-run"}, {"baseline": 0, "agent": 2}
        code, events = self.run_job("probe", self.config(), run_id="r0-1")
        self.assertEqual((code, events[-1]), (1, {"event": "probe_done", "passed": False, "tools": "not-asked"}))
        data = self.data(R0_MAP)
        self.assertEqual((data["passed"], data["network_exit_code"]), ("false", "2"))
        self.assertIn("why network.hard-deny is so", data["network_report"])
        self.assertIn({"event": "probe_row_did_not_pass", "row": "network.hard-deny", "status": "not-run"}, events)

    def test_a_request_that_the_probe_refuses_fails_the_run(self):
        """It ends with 3 and has no report. The driver's own settings are held against the program by TheRealProbe."""
        same = "https://one.sample.invalid/"
        for number, settings in enumerate(({"edge": {"relay": same, "git": same, "router": "https://two.sample.invalid/"}},
                                           {"network": {**NETWORK_SETTINGS["network"], "timeoutMs": 120_001}})):
            with self.subTest(settings):
                (self.work / "network.json").write_text(json.dumps({**NETWORK_SETTINGS, **settings}))
                code, _ = self.run_job("probe", self.config(), run_id=f"r0-{number}")
                data = self.data(R0_MAP)
                self.assertEqual((code, data["passed"], data["network_exit_code"], data["tools"]), (1, "false", "3", "not-asked"))

    def test_nothing_more_is_asked_of_a_vm_whose_network_rows_did_not_hold(self):
        """A row that failed, and a rule that did not count: the VM goes off at once, without tools and without a drill."""
        for number, (rows, rise) in enumerate((({"network.hard-deny": "fail"}, {}), ({}, {"forward_from_agent one": 2}))):
            with self.subTest(rows=rows, rise=rise):
                self.fake.writes.clear()
                self.fake.rows, kept = rows, dict(self.outer.rise)
                self.outer.rise.update(rise)
                self.assertEqual(self.run_job("probe", self.config(), run_id=f"r0-{number}")[0], 1, self.stdout + self.stderr)
                self.outer.rise = kept
                self.assertEqual([json.loads(content)["mode"] for name, content in self.fake.writes if name.endswith("/request.json")],
                                 ["agent", "agent"])
                data = self.data(R0_MAP)
                self.assertEqual([data[key] for key in ("passed", "tools", "exit_code", "report")], ["false", "not-asked", "", ""])
                self.assertEqual((self.outer.drills, json.loads(data["outer"])["drill_seconds"]), ({}, None))
                self.assertEqual(self.fake.vms[TEST_VMID]["status"], "stopped")

    def test_the_tools_are_reported_and_stop_nothing(self):
        """They pass, fail, are not known, never end or are not run: the record says so, and the drill comes all the same."""
        asked = [["toolchain.node"], {"toolchain.node": "fail"}, {"toolchain.node": None}]
        for number, (answer, rows, said, exit_code) in enumerate((
                (0, {}, "passed", "0"), (1, asked[1], "failed", "1"), (0, asked[2], "failed", "0"), (None, {}, "not-finished", ""),
                ("failed", {}, "failed", ""))):
            with self.subTest(said=said, answer=answer):
                self.fake.rows = rows
                self.fake.probe_answers = {"agent": 0, **({} if answer is None else {"baseline": answer})}
                code, events = self.run_job("probe", self.config(probe__only=asked[0], probe__tools_seconds=0.3), run_id=f"r0-{number}")
                self.assertEqual((code, events[-1]), (0, {"event": "probe_done", "passed": True, "tools": said}), self.stdout)
                data = self.data(R0_MAP)
                self.assertEqual((data["tools"], data["exit_code"], bool(data["report"])), (said, exit_code, bool(exit_code)))
                self.assertIn(f"r0-{number}", self.outer.drills)

    def test_the_hosts_counters_are_read_around_the_network_request_and_before_the_tools(self):
        order, answer = [], self.outer.answer

        def noted(query):
            if "relay_agent_outer_filter_" in query:
                order.append("counters")
            return answer(query)

        class Writes(list):
            def append(self, write):
                if write[0].endswith("/request.json"):
                    order.append(json.loads(write[1])["mode"])
                super().append(write)

        self.outer.answer, self.fake.writes = noted, Writes()
        self.assertEqual(self.run_job("probe", self.config())[0], 0, self.stdout + self.stderr)
        # The first ones are asked before the start too: whether the host is as it must be. The last ones are the drill's.
        self.assertEqual([word for word, _ in itertools.groupby(order)], ["counters", "agent", "counters", "baseline", "counters"])

    def test_nothing_is_asked_while_no_release_is_pinned(self):
        empty = {f"relay__{key}": "" for key in ("probe_commit", "probe_path", "probe_sha256")}
        self.assert_waits("probe_not_pinned", self.config(**empty))
        self.assertEqual((self.fake.calls, self.data(WATCH)), ([], {}), "not even the lease")

    def test_a_vm_that_ran_already_is_started_afresh(self):
        self.fake.vms[TEST_VMID]["status"] = "running"
        code, _ = self.run_job("probe", self.config(), run_id="r0-1")
        self.assertEqual(code, 0, self.stdout + self.stderr)
        power = [change for change in self.fake.changes(TEST_VMID) if change[1].startswith("status/")]
        self.assertEqual(power, [self.OFF, self.START])

    def test_the_test_vm_loses_the_protection_it_took_over_from_the_template(self):
        """With it the applier could not destroy the VM, and OpenTofu does not see it on a clone."""
        self.fake.vms[TEST_VMID]["config"]["protection"] = 1
        self.assertEqual(self.run_job("probe", self.config(), run_id="r0-1")[0], 0, self.stdout + self.stderr)
        self.assertEqual(self.fake.vms[TEST_VMID]["config"]["protection"], "0")
        self.assertEqual(self.fake.changes(TEST_VMID)[0], ("PUT", "config", {"protection": "0"}))
        before = len(self.fake.changes())
        self.assertEqual(self.run_job("probe", self.config(), run_id="r0-1")[0], 0)
        self.assertEqual(self.fake.changes()[before:], [], "once")

    def test_a_report_that_carries_a_token_is_never_stored(self):
        other = "someone@pve!other=" + "0f" * 16  # a token-shaped string that is not this Job's
        for leak, where in ((TOKEN, {"rows": [{"detail": f"saw {TOKEN} in the environment"}]}),
                            (TOKEN.split("=")[1], {"rows": [], "note": TOKEN.split("=")[1]}),
                            (other, {"rows": [{"detail": other}]}),
                            *((token, {"rows": [{"detail": "token " + token}]}) for token in OPENBAO_TOKENS),
                            ("a line of its own", {"rows": [{"detail": "token\n" + OPENBAO_TOKENS[0]}]}),
                            ("PVEAPIToken", {"rows": [{"detail": "Authorization: PVEAPIToken=redacted"}]})):
            with self.subTest(leak=leak[:12]):
                self.make_configmap(R0_MAP)
                self.fake.report = {"exitCode": 0, **where}
                code, events = self.run_job("probe", self.config(), run_id="r0-leak")
                self.assertEqual(code, 1, self.stdout + self.stderr)
                self.assertEqual((events[-1]["event"], events[-1]["code"], events[-1]["key"]),
                                 ("failed", "stored_value_looks_like_a_secret", "network_report"))
                self.assertEqual(self.data(R0_MAP), {"attempts": "1", "attempts_of": "r0-leak"}, "nothing of it was written")
                self.assertFalse(any("replace" in call for call in self.kubectl_calls()))
                self.assert_no_secret()
                self.assertNotIn(other, self.stdout + self.stderr)

    def test_a_run_with_a_verdict_is_not_made_again_and_fails_once(self):
        for exit_code in (0, 1):
            with self.subTest(exit_code):
                self.fake.probe_answers = {"baseline": 0, "agent": exit_code}
                run = f"r0-{exit_code}"
                self.assertEqual(self.run_job("probe", self.config(), run_id=run)[0], exit_code)
                before = len(self.fake.changes())
                code, events = self.run_job("probe", self.config(), run_id=run)
                self.assertEqual((code, events[-1]), (0, {"event": "already_recorded", "run_id": run, "passed": not exit_code}))
                self.assertEqual(self.fake.changes()[before:], [])

    def test_the_committed_run_id_refuses(self):
        for value in ("unset", ""):
            with self.subTest(value):
                code, events = self.run_job("probe", self.config(), run_id=value)
                self.assertEqual((code, events[-1]["code"]), (2, "run_id_unset"))
                self.assertEqual(self.fake.calls, [])

    def test_a_pin_that_is_not_whole_or_a_probe_that_is_not_configured_starts_nothing(self):
        (self.work / "unset.json").write_text(json.dumps({"workspace": "/workspace", "compose": None}))
        for change, code in (({"relay__probe_sha256": "sha256:" + "0" * 64}, "config_invalid"),
                             ({"relay__probe_sha256": ""}, "config_invalid"), ({"relay__probe_path": ""}, "config_invalid"),
                             ({"relay__probe_file": "x"}, "config_invalid"),
                             ({"probe__probe_config_file": str(self.work / "unset.json")}, "probe_config_incomplete"),
                             ({"probe__network__probe_config_file": str(self.work / "unset.json")}, "probe_config_incomplete"),
                             ({"probe__network": []}, "config_invalid"), ({"probe__max_attempts": 0}, "config_invalid"),
                             ({"probe__host_release": 0}, "config_invalid"), ({"probe__host_release": "5"}, "config_invalid"),
                             ({"relay__probe_commit": "main"}, "config_invalid")):
            with self.subTest(change):
                status, events = self.run_job("probe", self.config(**change), run_id="r0-1")
                self.assertEqual((status, events[-1]["code"]), (2, code))
        self.assertEqual(self.fake.changes(), [])

    def test_a_vm_built_for_other_inputs_is_refused(self):
        code, events = self.run_job("build", self.config(site__template__seed_version="seed-2"))
        self.assertEqual((code, events[-1]["code"]), (1, "marker_missing"))
        self.assertFalse(self.fake.writes)

    def test_what_is_not_there_yet_is_waited_for_without_a_commit(self):
        self.fake.vms[TEST_VMID]["config"]["description"] = TEST_DESCRIPTION[:-1] + "0"  # the VM of the image before
        self.assert_waits("marker_missing", self.config(), "r0-1")
        members, self.fake.pool_members = self.fake.pool_members, []
        self.assert_waits("vm_not_in_pool", self.config(), "r0-1")
        (self.work / "image_digest").rename(self.work / "image_digest.later")
        self.assert_waits("image_not_published", self.config(), "r0-1")
        (self.work / "image_digest.later").rename(self.work / "image_digest")
        (self.work / "image_relay_commit").write_text("c" * 40)
        self.assert_waits("image_of_another_release", self.config(), "r0-1")
        # And then it is all there.
        (self.work / "image_relay_commit").write_text(RELAY_COMMIT)
        self.fake.pool_members = members
        self.fake.vms[TEST_VMID]["config"]["description"] = TEST_DESCRIPTION
        self.assertEqual(self.run_job("probe", self.config(), run_id="r0-1")[0], 0, self.stdout + self.stderr)

    def test_a_result_of_another_run_is_not_taken(self):
        self.fake.probe_answers = None
        self.fake.files[f"{RESULT_DIR}/r0-old.json"] = json.dumps(
            {"version": 1, "run_id": "r0-old", "state": "done", "exit_code": 0, "report": {}}).encode()
        code, events = self.run_job("probe", self.config(probe__deadline_seconds=0.3), run_id="r0-new")
        self.assertEqual((code, events[-1]["code"]), (1, "timeout"))
        self.assertEqual(self.fake.vms[TEST_VMID]["status"], "stopped", "nothing runs there that nobody watches")

    def test_a_probe_that_never_ends_is_tried_a_few_times_and_not_for_ever(self):
        self.fake.probe_answers = None
        for attempt in ("1", "2"):
            code, events = self.run_job("probe", self.config(probe__deadline_seconds=0.1), run_id="r0-1")
            self.assertEqual((code, events[-1]["code"], self.data(R0_MAP)["attempts"]), (1, "timeout", attempt))
        self.fake.probe_answers = {"baseline": 0, "agent": 0}
        before = len(self.fake.changes())
        code, events = self.run_job("probe", self.config(), run_id="r0-1")
        self.assertEqual((code, events[-1]), (0, {"event": "probe_closed", "run_id": "r0-1", "attempts": 2}))
        self.assertEqual(self.fake.changes()[before:], [("PUT", "config", {"description": TEST_DESCRIPTION})],
                         "only what the run that failed left in the description goes")
        self.assertEqual(self.run_job("probe", self.config(), run_id="r0-2")[0], 0, "a new run is a commit")

    def test_a_clean_shutdown_that_fails_is_followed_by_a_hard_stop(self):
        self.outer.drills["r0-1"] = 95  # made before, so the VM still runs at the end
        self.fake.shutdown_works = False
        code, events = self.run_job("probe", self.config(), run_id="r0-1")
        self.assertEqual(code, 0, self.stdout)
        power = [change for change in self.fake.changes(TEST_VMID) if change[1].startswith("status/")]
        self.assertEqual(power, [self.START, self.OFF, self.STOP])
        self.assertEqual(self.fake.vms[TEST_VMID]["status"], "stopped")

    def test_a_test_vm_that_does_not_power_off_fails_the_job_and_its_verdict_is_kept(self):
        self.outer.drills["r0-1"] = 95
        self.fake.shutdown_works = self.fake.stop_works = False
        code, events = self.run_job("probe", self.config(), run_id="r0-1")
        self.assertEqual((code, events[-1]["code"]), (1, "api_status"))
        self.assertEqual(self.data(R0_MAP)["passed"], "true")
        # The next run has nothing to probe, and powers it off all the same.
        self.fake.shutdown_works = True
        self.assertEqual(self.run_job("probe", self.config(), run_id="r0-1")[0], 0, self.stdout)
        self.assertEqual(self.fake.vms[TEST_VMID]["status"], "stopped")

    def test_a_pod_that_is_ended_powers_the_test_vm_off(self):
        self.fake.probe_answers = None
        child = self.spawn("probe", self.config(probe__deadline_seconds=60), "r0-1")
        self.until(lambda: any(name.endswith("/request.json") for name, _ in self.fake.writes), "no request")
        stdout = self.ended(child)
        self.assertEqual((child.returncode, json.loads(stdout.splitlines()[-1])["code"]), (1, "terminated"), stdout)
        self.assertEqual((self.fake.vms[TEST_VMID]["status"], self.data(WATCH)), ("stopped", {}))


@unittest.skipUnless(RUNNABLE, "needs Linux")
class Ended(unittest.TestCase):
    PROGRAM = """
import io, os, signal, sys, time
sys.path.insert(0, sys.argv[1])
import relay_agent_vm_job as job

def end():
    os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(0.01)

class Object:
    def __del__(self):
        end()

class Connection(io.RawIOBase):  # Python closes it when it is taken away; before 3.13 it says nothing of what that raises
    def close(self):
        if not self.closed:
            end()
        super().close()

def runs(config):
    {body}

job.COMMANDS["probe"], job.load_config = runs, lambda path, command: {{}}
sys.exit(job.main(["probe", "--config", "-"]))
"""

    # The three ways in which the driver runs a command, here each with the words of a shell.
    COMMANDS = """
    import subprocess, threading, types
    job.assert_memory_backed, job.shutil.which = lambda path: None, lambda name: "/bin/sh"
    def cli(words, look=None):
        run = job.Cli(["sh", "-c", words], "none", "none")
        run.look, run.poll = look and (lambda: look(run)), 0.05
        run.run("start")
    def kubectl(words):
        job.kubectl(["-c", words])
    def proof(words):
        job.forbidden_proof({"proof_argv": ["sh", "-c", words], "proof_env": {}, "token_file": "none"},
                            {"origin": "none", "node": "none", "build_vmid": 1}, {"proxmox": {"ca_file": "none"}}, 2)
"""

    def ends(self, body, code=1, seconds=60):
        """The driver with this for its command, which is ended by the signal: what it printed."""
        done = subprocess.run([sys.executable, "-B", "-c", self.PROGRAM.format(body=body), str(SCRIPT.parent)],
                              capture_output=True, text=True, timeout=seconds)
        self.assertEqual((done.returncode, done.stderr), (code, ""), done.stdout)
        return [json.loads(line) for line in done.stdout.splitlines()]

    def test_the_end_of_a_pod_is_not_lost_when_it_arrives_while_an_object_is_taken_away(self):
        for kind in ("Object", "Connection"):
            with self.subTest(kind):
                self.assertEqual(self.ends(f"{kind}(); time.sleep(20)"), [{"event": "failed", "code": "terminated"}])

    def test_the_power_off_after_the_end_of_a_pod_is_not_disturbed(self):
        """Not by the signal that is raised again, not by a second one, and not where the power-off handles a failure itself."""
        self.assertEqual(self.ends("""
    try:
        end()
    except BaseException:
        end()
        try:
            raise OSError
        except OSError:
            time.sleep(0.3)
        time.sleep(0.3)
        job.emit("off")
        raise"""), [{"event": "off"}, {"event": "failed", "code": "terminated"}])

    def test_the_end_that_is_handled_is_not_raised_again_before_the_timer_is_stopped(self):
        """The timer's signal comes exactly there: after the block that handles the end, and before the timer is stopped. The clean-up
        goes well, or it fails, or it is refused."""
        for again, event, code, exits in (("raise", "failed", "terminated", 1), ("raise job.Failure('x')", "failed", "x", 1),
                                          ("raise job.Refusal('x')", "refused", "x", 2)):
            with self.subTest(again):
                self.assertEqual(self.ends(f"""
    set_timer = signal.setitimer
    def late(which, seconds):
        if not seconds:
            os.kill(os.getpid(), signal.SIGALRM)
            time.sleep(0.01)
        set_timer(which, seconds)
    signal.setitimer = late
    try:
        end()
    except job.Terminated:
        {again}""", exits), [{"event": event, "code": code}])

    def test_the_wait_for_a_command_ends_also_when_the_pod_ends_inside_it(self):
        """The signal comes once, right after Python has taken its lock for the command: in the wait for the command's end, and in the
        question whether it still runs, which a stop for heat asks."""
        short = "('exec >&-; sleep 0.3')"  # it closes its output first, so there is something to wait for
        for place, call in (("_wait", "cli" + short), ("_wait", "kubectl" + short), ("_wait", "proof" + short),
                            ("_internal_poll", "cli('exec sleep 30', job.Cli.cut)")):
            with self.subTest(place=place, call=call):
                self.assertEqual(self.ends(self.COMMANDS + f"""
    class Lock:
        def __init__(self):
            self.lock = threading.Lock()
        def acquire(self, *how):
            taken = self.lock.acquire(*how)
            if taken and places and sys._getframe(1).f_code.co_name == places[0]:
                places.pop()
                end()
            return taken
        def release(self):
            self.lock.release()
        def __enter__(self):
            self.lock.acquire()
        def __exit__(self, *_):
            self.lock.release()
    places, subprocess.threading = ["{place}"], types.SimpleNamespace(Lock=Lock)
    {call}
    job.emit("ran", signal_sent=not places)""", seconds=20), [{"event": "failed", "code": "terminated"}])

    def test_a_command_that_is_just_being_made_when_the_pod_ends_is_ended_too(self):
        for call in ("cli('exec sleep 30')", "kubectl('exec sleep 30')", "proof('exec sleep 30')"):
            with self.subTest(call):
                self.assertEqual(self.ends(self.COMMANDS + f"""
    class Made(subprocess.Popen):
        def __init__(self, *args, **settings):
            super().__init__(*args, **settings)
            made.append(self)
            end()
    made, subprocess.Popen = [], Made
    try:
        {call}
    finally:
        job.emit("command", exit=made[0].returncode)""", seconds=20),
                                 [{"event": "command", "exit": -9}, {"event": "failed", "code": "terminated"}])

    def test_a_command_that_runs_on_does_not_hold_the_end_of_the_pod_up(self):
        for call in ("cli('exec sleep 30')", "kubectl('exec sleep 30')", "proof('exec sleep 30')"):
            with self.subTest(call):
                self.assertEqual(self.ends(self.COMMANDS + f"""
    threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGTERM)).start()
    {call}""", seconds=15), [{"event": "failed", "code": "terminated"}])

    def test_a_command_that_is_not_gone_at_once_when_it_is_killed_does_not_hold_the_end_of_the_pod_up(self):
        for call in ("cli('exec sleep 40')", "kubectl('exec sleep 40')", "proof('exec sleep 40')"):
            with self.subTest(call):
                self.assertEqual(self.ends(self.COMMANDS + f"""
    class Held(subprocess.Popen):
        def kill(self):
            job.emit("killed")
    subprocess.Popen = Held
    threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGTERM)).start()
    {call}""", seconds=20), [{"event": "killed"}, {"event": "failed", "code": "terminated"}])

    def test_a_command_gets_its_whole_input_also_when_it_reads_late_and_has_its_time_and_no_more(self):
        with mock.patch.object(job.shutil, "which", return_value="/bin/sh"):
            self.assertEqual(job.kubectl(["-c", "sleep 1.3; wc -c"], stdin=b"x" * 2 ** 20), (0, b"1048576\n"))
            began = time.monotonic()
            with self.assertRaises(job.Failure) as raised:
                job.kubectl(["-c", "exec sleep 30"], timeout=1)
        self.assertEqual(raised.exception.code, "kubectl_failed")
        self.assertLess(time.monotonic() - began, 15)

    def test_the_time_of_a_command_ends_when_it_ends_and_not_with_the_next_look(self):
        cli, began = self.cli("exec sleep 30"), time.monotonic()
        cli.poll = 10
        with mock.patch.object(job, "CLI_SECONDS", 0.3), self.assertRaises(job.Failure) as raised:
            cli.run("start")
        self.assertEqual((raised.exception.code, cli.child.returncode), ("cli_failed", -signal.SIGKILL))
        self.assertLess(time.monotonic() - began, 5)
        cli = self.cli("sleep 0.2")
        cli.poll, cli.look = 0.05, lambda: time.sleep(1)
        with mock.patch.object(job, "CLI_SECONDS", 0.5):
            self.assertEqual(cli.run("start"), (0, []), "it ended while the look went past its time")

    def cli(self, words):
        with mock.patch.object(job, "assert_memory_backed"):
            return job.Cli(["sh", "-c", words], "none", "none")

    def the_three(self, program):
        """What each of the driver's three ways to run a command makes of this one."""
        with mock.patch.object(job, "assert_memory_backed"), mock.patch.object(job.shutil, "which", return_value=program):
            for call in (lambda: job.Cli([program], "none", "none").run("start"), lambda: job.kubectl(["get"]),
                         lambda: job.forbidden_proof({"proof_argv": [program], "proof_env": {}, "token_file": "none"},
                                                     {"origin": "none", "node": "none", "build_vmid": 1},
                                                     {"proxmox": {"ca_file": "none"}}, 2)):
                try:
                    yield call()
                except job.Failure as failure:
                    yield failure.code

    def test_a_command_that_cannot_be_started_or_heard_is_named(self):
        named = ["cli_failed", "kubectl_failed", (127, "")]
        self.assertEqual(list(self.the_three("/none")), named)
        with mock.patch.object(subprocess.Popen, "communicate", side_effect=OSError):
            self.assertEqual(list(self.the_three(shutil.which("true"))), named)

    def test_what_a_look_raises_ends_the_command_and_comes_out_as_itself(self):
        cli = self.cli("exec sleep 30")
        cli.poll = 0.05
        for fault in (ConnectionResetError("x"), subprocess.TimeoutExpired("x", 1), job.Failure("x")):
            with self.subTest(fault=type(fault).__name__):
                cli.look = mock.Mock(side_effect=fault)
                with self.assertRaises(type(fault)) as raised:
                    cli.run("start")
                self.assertIs(raised.exception, fault)
                self.assertEqual(cli.child.returncode, -signal.SIGKILL)

    def test_a_file_in_memory_is_asked_for_only_for_an_input_and_its_refusal_is_named(self):
        for refusal in (PermissionError, AttributeError):  # by the profile of the pod, and by a system that has no such call
            with self.subTest(refusal.__name__), mock.patch.object(job.shutil, "which", return_value="/bin/sh"), \
                    mock.patch.object(job.os, "memfd_create", side_effect=refusal, create=True):
                self.assertEqual(job.kubectl(["-c", "cat; echo read"]), (0, b"read\n"))
                with self.assertRaises(job.Failure) as raised:
                    job.kubectl(["-c", "cat"], stdin=b"x")
                self.assertEqual(raised.exception.code, "memory_file_refused")

    def test_the_end_that_comes_right_before_the_block_is_closed_again_leaves_nothing_open(self):
        class Late(job.Undisturbed):
            late = False

            @property
            def depth(self):
                return self.now

            @depth.setter
            def depth(self, value):
                if self.late and value:
                    self.late, self.due = False, True
                    job.end_of_pod()
                self.now = value

        block, seen = Late(), []
        with self.assertRaises(job.Terminated), block:
            try:
                block.pause(lambda: setattr(block, "late", True))
            finally:
                seen.append(block.depth)
        self.assertEqual((seen, block.depth), ([1], 0))


class OuterProof(JobCase):
    """R0: a refused connection counts when the host's table dropped it, and the guard stops a VM without that table."""

    START, OFF = Probe.START, Probe.OFF

    def setUp(self):
        super().setUp()
        self.fake.ping_failures = 0

    def probe(self, run="r0-1", **changes):
        code, events = self.run_job("probe", self.config(**changes), run_id=run)
        return code, events, json.loads(self.data(R0_MAP).get("outer", "null"))

    def power(self):
        return [change for change in self.fake.changes(TEST_VMID) if change[1].startswith("status/")]

    def test_the_proof_is_what_the_host_counted_while_the_rows_ran(self):
        code, _, outer = self.probe()
        self.assertEqual(code, 0, self.stdout + self.stderr)
        self.assertEqual((outer["passed"], outer["short"], outer["drill_seconds"], outer["after"]), (True, [], 95, None))
        self.assertEqual(outer["before"]["rules"]["forward_from_agent one"], 40)
        self.assertEqual(outer["last"]["host_rules"], {"armed": 5, "now": 5})
        # Nothing but the deadline and the word for the host is written to the VM, and both are taken out again.
        written = [body["description"] for method, end, body in self.fake.changes(TEST_VMID) if end == "config"]
        deadline = written[0].partition("\n")[0] + "\n"
        self.assertEqual(written, [f"{deadline}{TEST_DESCRIPTION}", f"{deadline}{TEST_DESCRIPTION} relay-outer-drill=r0-1",
                                   f"{deadline}{TEST_DESCRIPTION}", TEST_DESCRIPTION])
        self.assert_no_secret()

    def test_a_connection_that_the_table_did_not_count_fails_the_run(self):
        """Every row passed: the target may have been off, or somebody else refused the connection."""
        for number, (rule, packets, said) in enumerate((
                ("forward_from_agent one", 2, "2 of 3: forward_from_agent one"),
                ("forward_from_agent one", 4, "4 of 3: forward_from_agent one"),
                ("input_from_agent three", 2, "3 of 4: forward_from_agent two + input_from_agent three"),
                ("forward_to_agent answer", 1, "an answer came back: 1: forward_to_agent answer"),
                ("forward_from_agent two", -8, "the table was loaded again meanwhile"))):
            with self.subTest(said):
                self.outer.rules.update({"forward_from_agent two": 20})
                rise, self.outer.rise = self.outer.rise, {**self.outer.rise, rule: packets}
                code, events, outer = self.probe(f"r0-{number}")
                self.outer.rise = rise
                self.assertEqual((code, outer["short"], outer["passed"]), (1, [said], False), self.stdout)
                self.assertEqual(self.data(R0_MAP)["passed"], "false")
                self.assertIn({"event": "outer_proof_missing", "rule": said}, events)
                self.assertIsNone(outer["exact_in_round"])
                self.assertEqual([entry["short"] for entry in outer["rounds"]], [[said]] * (3 if said.startswith("4 of 3") else 1))
                again = [event["after_round"] for event in events if event["event"] == "network_rows_asked_again"]
                self.assertEqual(again, [1, 2] if said.startswith("4 of 3") else [], "one too few is not asked for again")

    def test_a_vm_that_stood_still_for_a_moment_is_asked_again_and_one_round_has_to_hold(self):
        """Its kernel sent first packets again: too many, and none too few. A row that failed is never asked for again."""
        many = ["9 of 3: forward_from_agent one", "12 of 4: forward_from_agent two + input_from_agent three"]
        for number, (times, answer, code, short, rounds) in enumerate((
                (1, 0, 0, [], 2), (2, 0, 0, [], 3), (3, 0, 1, many, 3), (1, 1, 1, many, 1), (0, 2, 1, [], 3))):
            with self.subTest(times=times, answer=answer):
                self.fake.writes.clear()
                self.outer.stood_still, self.fake.probe_answers = times, {"agent": answer, "baseline": 0}
                found, events, outer = self.probe(f"r0-{number}")
                self.assertEqual((found, outer["short"], outer["passed"]), (code, short, code == 0), self.stdout + self.stderr)
                asked = [json.loads(content)["only"] for name, content in self.fake.writes if name.endswith("/request.json")]
                self.assertEqual([only for only in asked if only and only[0].startswith("network.")],
                                 [["network.hard-deny"], ["network.internet"]] * rounds)
                self.assertEqual([event["after_round"] for event in events if event["event"] == "network_rows_asked_again"],
                                 list(range(1, rounds)))
                self.assertEqual(outer["rounds"], [{"exit_code": answer, "short": many if turn < times else []} for turn in range(rounds)],
                                 "the bad ones too")
                self.assertEqual(outer["exact_in_round"], None if code else rounds)
                (proof,) = [event for event in events if event["event"] == "outer_proof"]
                self.assertEqual(proof["exact_in_round"], None if code else rounds)
                report = [row["id"] for row in json.loads(self.data(R0_MAP)["network_report"])["rows"]]
                self.assertEqual(report.count("network.hard-deny"), 1, "the record has the last round")

    def test_a_row_that_did_not_run_once_is_asked_for_again(self):
        """The comparison was too slow for so short a wait: the probe says 2, and the next round is quick."""
        answers = [2, 0, 0, 0]
        self.fake.probe_answers = type("Turns", (dict,), {"__getitem__": lambda _, mode: answers.pop(0) if mode == "agent" else 0})(
            agent=0, baseline=0)
        code, events, outer = self.probe()
        self.assertEqual((code, outer["short"], answers), (0, [], []), self.stdout + self.stderr)
        self.assertIn({"event": "network_rows_asked_again", "after_round": 1, "exit_code": 2, "short": []}, events)
        self.assertEqual((outer["rounds"], outer["exact_in_round"]), ([{"exit_code": 2, "short": []}, {"exit_code": 0, "short": []}], 2))

    def test_a_rule_that_the_host_does_not_report_is_no_proof(self):
        del self.outer.rules["forward_to_agent answer"]
        self.assertEqual(self.probe()[2]["short"], ["not counted at all: forward_to_agent answer"])

    def test_nothing_starts_unless_the_host_and_the_estate_are_as_they_must_be(self):
        cases = (
            ("outer_not_read", lambda host: setattr(host, "silent", True)),
            ("outer_table_is_not_the_committed_one", lambda host: host.values.update(table_id=78)),
            ("outer_table_is_not_the_committed_one", lambda host: host.values.update(loaded=0)),
            ("outer_table_is_not_loaded_first_at_boot", lambda host: host.values.update(boot_order=0)),
            ("another_rule_of_the_host_changed", lambda host: host.host_rules.update(now=6)),
            ("another_rule_of_the_host_changed", lambda host: host.host_rules.pop("armed")),
            ("etcd_is_not_whole", lambda host: setattr(host, "etcd", [1, 0, 1])),
            ("etcd_is_not_whole", lambda host: setattr(host, "etcd", [1, 1])),
            ("guard_not_ready", lambda host: setattr(host, "guards", ["1", "0", "1"])),
            ("guard_hosts_not_reporting", lambda host: setattr(host, "guards", ["1", "1"])),
            ("drill_not_armed", lambda host: host.values.update(drill_vmid=0)),
        )
        for reason, change in cases:
            with self.subTest(reason):
                outer = self.outer
                kept = json.loads(json.dumps([outer.values, outer.host_rules, outer.etcd, outer.guards, outer.silent]))
                change(outer)
                code, events, _ = self.probe()
                self.assertEqual((code, events[-1]), (0, {"event": "probe_waiting", "reason": reason}), self.stdout)
                self.assertEqual((self.power(), self.data(R0_MAP)), ([], {}))
                outer.values, outer.host_rules, outer.etcd, outer.guards, outer.silent = kept

    def assert_waits_for_the_release(self, run):
        """The run ends 0. It started no VM, and it has all of its attempts left."""
        code, events, _ = self.probe(run)
        self.assertEqual((code, events[-1]), (0, {"event": "probe_waiting", "reason": "host_release_not_applied"}), self.stdout)
        self.assertEqual((self.power(), self.data(R0_MAP)), ([], {}))

    def test_a_run_waits_for_the_host_release_that_names_it(self):
        """The host is armed for the run before: it reports this very VM, and it would never answer a drill of the new run. The runs
        that wait are more than the attempts (2): a run that was counted would close it."""
        self.assertEqual(self.outer.values["drill_vmid"], TEST_VMID)
        for said in ([4], [4], [4], [], [0], ["NaN"], ["+Inf"], [5, 5]):
            with self.subTest(said):
                self.outer.releases = said
                self.assert_waits_for_the_release("r0-2")
        for number, said in enumerate(([5], [6])):
            self.outer.releases = said
            self.assertEqual(self.probe(f"r0-{number + 2}")[0], 0, self.stdout + self.stderr)

    def test_a_prometheus_that_answers_again_meanwhile_starts_no_run_before_its_release(self):
        """What the host says is asked first, and there a Prometheus that is silent is no wait: the heat refuses then. If it answers the
        heat, the release is asked for again, right before the start."""
        self.outer.releases, self.outer.unanswered = [4], 1
        self.assert_waits_for_the_release("r0-2")
        self.assertEqual(self.outer.unanswered, 0)

    def test_the_members_of_etcd_have_a_number_of_their_own(self):
        """There are as many as Proxmox hosts today. A control plane more or less changes the one number and not the other."""
        code, events, _ = self.probe(outer__etcd_members_expected=2)
        self.assertEqual((code, events[-1]), (0, {"event": "probe_waiting", "reason": "etcd_is_not_whole"}), self.stdout)
        self.outer.etcd = [1, 1]
        code, _, outer = self.probe(outer__etcd_members_expected=2)
        self.assertEqual((code, outer["passed"]), (0, True), self.stdout + self.stderr)

    def test_a_guard_that_does_not_stop_the_vm_fails_the_run_and_the_run_stops_it(self):
        self.outer.stops_vm = False
        code, _, outer = self.probe()
        self.assertEqual((code, outer["passed"], outer["drill_seconds"], outer["short"]), (1, False, -1, []))
        self.assertEqual(self.power(), [self.START, self.OFF])

    def test_a_guard_that_is_too_slow_fails_the_run(self):
        self.assertEqual(self.probe(outer__drill_seconds=94)[2]["passed"], False)

    def test_a_drill_that_never_comes_ends_the_run_and_leaves_no_word_behind(self):
        self.outer.guard_works = False
        code, events, outer = self.probe()
        self.assertEqual((code, outer, events[-1]["code"], events[-1]["waiting_for"]), (1, None, "timeout", "drill"))
        self.assertEqual(self.power(), [self.START, self.OFF])
        # The next run takes the word out, then tries again. That drill is made once: a third run finds its answer.
        self.outer.guard_works = True
        self.assertEqual(self.probe()[0], 0, self.stdout + self.stderr)
        self.assertEqual(self.fake.vms[TEST_VMID]["config"]["description"], TEST_DESCRIPTION)
        self.make_configmap(R0_MAP)
        self.fake.calls.clear()
        self.fake.bodies.clear()
        code, _, outer = self.probe()
        self.assertEqual((code, outer["drill_seconds"], self.power()), (0, 95, [self.START, self.OFF]), self.stdout)
        self.assertFalse([body for _, end, body in self.fake.changes(TEST_VMID) if "relay-outer-drill" in str(body)])

    def test_a_reading_from_before_the_rows_is_waited_out_and_never_used(self):
        self.outer.late = 4.0  # new enough for a start, and not after the moment the rows begin
        code, events, outer = self.probe()
        self.assertEqual((code, outer, events[-1]["code"], events[-1]["waiting_for"]), (1, None, "timeout", "outer_reading"))

    def test_a_change_of_the_host_during_the_drill_fails_the_run(self):
        watch = self.outer.watch

        def changed():
            watch()
            if self.outer.drills:
                self.outer.host_rules["now"] = 6

        self.outer.watch = changed
        code, _, outer = self.probe()
        self.assertEqual((code, outer["after"], outer["short"]), (1, "another_rule_of_the_host_changed", []))

    def test_the_settings_are_generated_ones_or_nothing_runs(self):
        for change, said in (({"outer__counted": []}, "config_invalid"), ({"outer__quiet": []}, "config_invalid"),
                             ({"outer__counted": [{"rules": ["a b"], "packets": 0}]}, "config_invalid"),
                             ({"outer__table_id": None}, "config_incomplete")):
            with self.subTest(change):
                code, events, _ = self.probe(**change)
                self.assertEqual((code, events[-1]["code"]), (2, said), self.stdout)
        self.assertEqual(self.power(), [])


class OnePacketForEachTarget(unittest.TestCase):
    """A sum of packets says that EACH target was refused by the table only when no target can stand in it twice."""

    SETTINGS = {"heat": {"poll_seconds": 1}, "outer": {**OUTER, "counted": [{"rules": ["forward_from_agent one"], "packets": 2}],
                                                       "read_seconds": 1, "drill_wait_seconds": 1}}

    def short(self, packets):
        """What a run lacks in which the two targets of the rule sent these numbers of packets as far as the table."""
        def reading(counted):
            return {"loaded": 1.0, "table_id": 77.0, "boot_order": 1.0, "host_rules": {"armed": 5, "now": 5},
                    "rules": {"forward_from_agent one": counted, "forward_to_agent answer": 0}}

        return job.Outer(self.SETTINGS, NODE).short(reading(40), reading(40 + sum(packets)))

    def test_a_target_with_three_packets_does_not_stand_for_one_that_has_none(self):
        self.assertEqual(self.short([1, 1]), [])
        self.assertEqual(self.short([3, 0]), ["3 of 2: forward_from_agent one"])
        self.assertEqual(self.short([5, 5]), ["10 of 2: forward_from_agent one"])
        self.assertEqual(self.short([1, 0]), ["1 of 2: forward_from_agent one"])

    def test_the_counted_rows_give_up_before_the_first_packet_is_sent_again(self):
        """Linux sends it again after one second (RFC 6298, 2.1). Half of that is left for a busy machine."""
        self.assertLessEqual(job.ONE_PACKET_MS, 500)
        config = json.dumps(NETWORK_SETTINGS).encode()
        rows = ["network.internet", "network.hard-deny", "network.dns-gateway", "network.openbao-nodeport-refused"]
        (first, one), second = job.network_requests((config, "agent", rows), "sample")
        self.assertEqual((first, one[1:], json.loads(one[0])),
                         ("-deny", ("agent", ["network.hard-deny", "network.dns-gateway", "network.openbao-nodeport-refused"]), DENIED_SETTINGS))
        self.assertEqual(second, ("", (config, "agent", ["network.internet"])), "with the probe's own time")
        with self.assertRaises(job.Refusal, msg="rows that count nothing"):
            job.network_requests((config, "agent", ["network.internet"]), "sample")

    def test_the_rows_of_both_requests_are_one_report(self):
        one = json.dumps({"exitCode": 0, "rows": [{"id": "a", "status": "pass"}], "summary": {"pass": 1}, "notes": ["n"]})
        two = json.dumps({"exitCode": 1, "rows": [{"id": "b", "status": "fail"}], "summary": {"fail": 1}})
        self.assertEqual(json.loads(job.one_report([(0, one), (1, two)])),
                         {"exitCode": 1, "rows": [{"id": "a", "status": "pass"}, {"id": "b", "status": "fail"}], "notes": ["n"]})
        for wrong in ("null", "[]", '{"rows": 7}'):
            self.assertFalse(job.every_row_passed(job.one_report([(0, one), (0, wrong)]), ["a"]))


#: Reads {probe, requests: [{settings, only}]}, and says of each what the program would refuse. Nothing is probed. The path comes
#: in the text and not as an argument, because the program runs when it finds itself there.
ASK_THE_PROBE = """
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
const asked = JSON.parse(readFileSync(0, "utf8"));
const { ROWS, validateConfig } = await import(pathToFileURL(asked.probe));
const checked = new Set(ROWS.filter((row) => row.run).map((row) => row.id));
const answers = asked.requests.map(({ settings, only }) => {
  try {
    validateConfig(settings);
  } catch (error) {
    return error.message;
  }
  return only.filter((id) => !checked.has(id)).join(" ") || null;
});
process.stdout.write(JSON.stringify(answers));
"""


@unittest.skipUnless(os.environ.get("RELAY_PARITY_PROBE") and shutil.which("node"),
                     "needs node, and RELAY_PARITY_PROBE with the path of scripts/fleet-parity-probe.mjs of the relay repository")
class TheRealProbe(unittest.TestCase):
    """The driver's requests against relay's own program, and not against the stand-in of these tests. Its repository is not
    here, so CI skips this. Run it when the probe is pinned anew, or when a setting of the requests changes:

        RELAY_PARITY_PROBE=<relay>/scripts/fleet-parity-probe.mjs python3 -m unittest scripts.tests.test_relay_agent_vm_job.TheRealProbe
    """

    def ask(self, *requests):
        text = json.dumps({"probe": os.path.abspath(os.environ["RELAY_PARITY_PROBE"]),
                           "requests": [{"settings": settings, "only": only} for settings, only in requests]})
        done = subprocess.run(["node", "--input-type=module", "-e", ASK_THE_PROBE], input=text, capture_output=True, text=True,
                              timeout=60, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_it_takes_every_request_of_the_committed_configuration(self):
        documents = yaml.safe_load_all((SCRIPT.parent / "probe-config.yaml").read_text(encoding="utf-8"))
        data = next(doc["data"] for doc in documents if doc and "probe-network.json" in (doc.get("data") or {}))
        jobs, requests = json.loads(data["jobs.json"]), []
        with tempfile.TemporaryDirectory() as directory:
            def inputs(section):
                name = pathlib.PurePosixPath(section["probe_config_file"]).name
                (pathlib.Path(directory) / name).write_text(data[name], encoding="utf-8")
                return job.probe_inputs({**section, "probe_config_file": f"{directory}/{name}"}, "sample")

            for section in (jobs["probe"]["network"], jobs["gate"]["network"]):
                requests += [one for _, one in job.network_requests(inputs(section), "sample")]
            requests.append(inputs(jobs["probe"]))
        self.assertEqual(len(requests), 5)
        self.assertEqual(self.ask(*((json.loads(settings), only) for settings, _, only in requests)), [None] * 5)

    def test_the_stand_in_refuses_what_it_refuses_in_the_same_words(self):
        one, two, three = (f"https://{name}.sample.invalid/" for name in ("one", "two", "three"))
        samples = [{"network": {"timeoutMs": wait}} for wait in (0, 499, 500, 999, 1000, 5000, 120_000, 120_001, 700.5, "700", None)]
        samples += [{"edge": dict(zip(("relay", "git", "router"), names))} for names in (
            (one, two, three), (one, one, two), (one, two, one), (two, one, one), (one, two, one.replace("invalid/", "invalid./")))]
        answers = self.ask(*((settings, []) for settings in samples))
        self.assertEqual(answers, [refused_by_the_probe(settings) for settings in samples])
        self.assertEqual((answers.count(None), len(answers)), (6, 16), "some of each")


class OneProbeVm(JobCase):
    """R0 has one test VM, on the one node the operator set limits for. (The applier's side: the pool module makes one, or
    none, test_relay_agent_jobs_manifests.py.)"""

    def test_a_second_vm_in_the_pool_starts_nothing(self):
        for member in ({"vmid": OTHER_VMID, "type": "qemu", "node": NODE},
                       {"vmid": OTHER_VMID, "type": "qemu", "node": "ai-node1"}):
            with self.subTest(member):
                self.fake.pool_members = self.fake.pool_members[:2] + [member]
                code, events = self.run_job("probe", self.config(), run_id="r0-1")
                self.assertEqual((code, events[-1]["code"], events[-1]["count"]), (1, "unexpected_vm_in_pool", 1))
        self.assertEqual(self.fake.changes(), [])

    def test_the_test_vm_of_another_node_is_not_the_test_vm(self):
        self.fake.pool_members[1]["node"] = "ai-node1"
        code, events = self.run_job("probe", self.config(), run_id="r0-1")
        self.assertEqual((code, events[-1]["reason"]), (0, "vm_not_in_pool"))
        self.assertEqual(self.fake.changes(), [])

    def test_a_vm_that_is_not_this_works_is_not_powered_off(self):
        self.fake.vms[TEST_VMID].update(status="running", config={"name": "sample", "description": "somebody's VM"})
        code, events = self.run_job("probe", self.config(), run_id="r0-1")
        self.assertEqual((code, events[-1]["code"]), (1, "test_vm_is_not_ours"))
        self.assertEqual((self.fake.changes(), self.fake.vms[TEST_VMID]["status"]), ([], "running"))


class WholeNetworks(unittest.TestCase):
    """An entry of the deny list that stands for a network."""

    def test_it_is_every_address_of_a_machine_but_what_is_allowed(self):
        told = {"allow": ["192.0.2.1:443", "sample.invalid:443"], "timeoutMs": 7,
                "deny": ["192.0.2.3:443", "192.0.2.0/29:443", "192.0.2.1:22", "[2001:db8::1]:443"]}
        self.assertEqual(job.whole_networks(told), {**told, "deny": [
            "192.0.2.3:443", "192.0.2.2:443", "192.0.2.4:443", "192.0.2.5:443", "192.0.2.6:443", "192.0.2.1:22",
            "[2001:db8::1]:443"]})

    def test_more_than_the_probe_may_open_at_once_is_refused_before_a_request(self):
        with tempfile.TemporaryDirectory() as directory:
            config = pathlib.Path(directory) / "config.json"
            section = {"probe_config_file": str(config), "mode": "agent"}
            for network in ({"allow": [], "deny": ["192.0.2.0/22:443"]}, {"allow": [], "deny": ["192.0.2.1/24:443"]},
                            {"deny": ["192.0.2.0/30:443"]}, {"allow": []}, []):
                with self.subTest(network):
                    config.write_text(json.dumps({"network": network}), encoding="utf-8")
                    with self.assertRaises(job.Refusal) as caught:
                        job.probe_inputs(section, "probe")
                    self.assertEqual(caught.exception.code, "probe_config_invalid")


class WhoStartsTheTestVm(unittest.TestCase):
    """deliver_probe has no eye on the heat but its caller's, so it starts no VM and nothing but watched_probe calls it."""

    def test_only_the_watched_probe_delivers_one(self):
        functions = {node.name: ast.unparse(node) for node in ast.parse(SCRIPT.read_text(encoding="utf-8")).body
                     if isinstance(node, (ast.FunctionDef, ast.ClassDef))}
        callers = {name for name, body in functions.items() if name != "deliver_probe" and "deliver_probe(" in body}
        self.assertEqual(callers, {"watched_probe"})
        self.assertEqual({name for name, body in functions.items() if name != "watched_probe" and "watched_probe(" in body},
                         {"probe"})
        self.assertEqual({name for name, body in functions.items() if "status/start" in body}, {"watched_probe", "attend_build"})
        # The gate's go to a VM that the CLI started, under the same eye: class Gate, `verbs`.
        self.assertEqual({name for name, body in functions.items() if name != "send_probe" and "send_probe(" in body},
                         {"deliver_probe", "Gate"})


class Heat(JobCase):
    """The operator's limits, in the driver: relay_agent_host_heat.py decides (its own tests), these hold what follows."""

    START = ("POST", f"/nodes/{NODE}/qemu/{BUILD_VMID}/status/start")
    OFF = ("POST", f"/nodes/{NODE}/qemu/{BUILD_VMID}/status/shutdown")

    def setUp(self):
        super().setUp()
        self.fake.ping_failures = 0

    def run_job(self, command, *args, **kwargs):
        """The gate runs only when an image is published, and the build and the probe of these tests before there is one."""
        image = self.data(IMAGE_MAP)
        self.outer.values["drill_vmid"] = 0 if command == "gate-r1" else TEST_VMID
        if command == "gate-r1":
            self.make_configmap(IMAGE_MAP, PUBLISHED)
        try:
            return super().run_job(command, *args, **kwargs)
        finally:
            if command == "gate-r1":
                self.make_configmap(IMAGE_MAP, image)

    def heat_up(self, *_):
        self.host[heat_fakes.TCTL] = 95

    def stops(self):
        return self.data(HEAT_STOPS)

    def starts(self):
        return [call for call in self.fake.calls if call[1].endswith("status/start")]

    def stopped(self, command, run):
        """A run whose VM the heat stops right after its start; the host is cool again afterwards."""
        self.fake.on_start = self.heat_up
        code, events = self.run_job(command, self.config(build__scheduled=True), run_id=run)
        self.assertEqual((code, events[-1]["code"]), (1, "heat_stopped"), self.stdout + self.stderr)
        self.fake.on_start = lambda vmid: None
        self.host[heat_fakes.TCTL] = 60
        return events

    def test_no_vm_is_started_on_a_hot_host_and_the_next_run_asks_again(self):
        for series, value, reason in ((heat_fakes.TCTL, 88, "host_hot"), (heat_fakes.EC, 88, "host_hot"),
                                      (heat_fakes.FAN1, 4, "fans_high"), (heat_fakes.CONTROLLER, 90, "nvme_sensor_hot")):
            with self.subTest(series=series):
                before, self.host[series] = self.host[series], value
                for command, run in (("build", "img-1"), ("gate-r1", "r1-1")):
                    code, events = self.run_job(command, self.config(), run_id=run)
                    self.assertEqual((code, events[-1]["code"]), (1, "heat_start_refused"), self.stdout + self.stderr)
                    self.assertEqual(events[-1]["reasons"], [reason])
                self.assertEqual((self.data(R1_MAP)["passed"], self.data(R1_MAP)["ended_by"]), ("false", "heat_start_refused"))
                self.make_configmap(R1_MAP)
                self.make_configmap(IMAGE_MAP)
                # The CronJobs look again in five minutes: a warm host is no failure of theirs, and needs no commit.
                for command, config, run, event in (("build", self.config(build__scheduled=True), "img-1", "build_waiting"),
                                                    ("probe", self.config(), "r0-1", "probe_waiting")):
                    code, events = self.run_job(command, config, run_id=run)
                    self.assertEqual((code, events[-1]), (0, {"event": event, "reason": "heat", "heat": [reason]}))
                self.host[series] = before
        self.assertEqual(self.starts(), [])
        self.assertEqual(self.stops(), {}, "a start that was refused is not a stop")
        self.assertEqual((self.data(R0_MAP), self.word()), ({}, None), "and not an attempt")
        self.assertEqual(self.run_job("probe", self.config(), run_id="r0-1")[0], 0, "the same run, once it is cooler")
        self.assertEqual(self.run_job("build", self.config(build__scheduled=True))[0], 0)

    def test_temperatures_that_cannot_be_read_refuse_and_are_a_failure(self):
        for command, run in (("build", "img-1"), ("probe", "r0-1")):
            with self.subTest(command):
                self.prometheus.down = True
                code, events = self.run_job(command, self.config(build__scheduled=True), run_id=run)
                self.assertEqual((code, events[-1]["code"], events[-1]["reasons"]),
                                 (1, "heat_start_refused", ["metrics_unreachable"]))
                self.prometheus.down = False
                level = self.host.pop(heat_fakes.FAN2)
                code, events = self.run_job(command, self.config(build__scheduled=True), run_id=run)
                self.assertEqual((code, events[-1]["reasons"]), (1, ["metrics_missing:ec_fan_level/2"]))
                self.host[heat_fakes.FAN2] = level
        self.assertEqual(self.starts(), [])

    def test_a_stuck_nvme_sensor_is_no_proof_that_the_drive_is_read(self):
        """Node 3's `temp3` said 76.9 for a whole week. The controller and the composite are what has to be alive."""
        self.host[heat_fakes.SENSOR2] = 76.85
        for sensor, name in ((heat_fakes.COMPOSITE, "temp1"), (heat_fakes.CONTROLLER, "temp2")):
            with self.subTest(name):
                value = self.host.pop(sensor)
                code, events = self.run_job("probe", self.config(), run_id="r0-1")
                self.assertEqual((code, events[-1]["code"]), (1, "heat_start_refused"))
                self.assertIn(name, events[-1]["reasons"][0])
                self.host[sensor] = value
        self.assertEqual(self.starts(), [])

    def test_the_gates_probe_waits_for_a_cooler_host(self):
        self.host[heat_fakes.TCTL] = 90
        self.in_process()
        config = self.config(heat__wait_start_seconds=20)
        watch = job.HeatWatch(config, NODE, "gate-r1", "r1-1", TEST_MARKER, lambda: None, WATCH)
        say = job.emit
        with mock.patch.object(job, "emit", lambda event, **fields: (
                say(event, **fields), self.host.update({heat_fakes.TCTL: 60}) if event == "waiting_for_a_cooler_host" else None)):
            watch.may_start(wait=True)
        self.assertEqual([e["reasons"] for e in self.said if e["event"] == "waiting_for_a_cooler_host"], [["host_hot"]])

    def test_a_heat_stop_powers_the_vm_off_cleanly_and_is_recorded_first(self):
        for command, run, vmid, marker in (("build", "img-1", BUILD_VMID, MARKER), ("probe", "r0-1", TEST_VMID, TEST_MARKER)):
            with self.subTest(command):
                self.make_configmap(HEAT_STOPS)
                self.fake.calls.clear()
                self.fake.bodies.clear()
                events = self.stopped(command, run)
                self.assertEqual(events[-1]["reasons"], ["host_overheated"])
                self.assertEqual([change for change in self.fake.changes(vmid) if change[1].startswith("status/")],
                                 [Probe.START, Probe.OFF], "asked to shut down, and not cut off")
                self.assertEqual(self.fake.vms[vmid]["status"], "stopped")
                ((key, text),) = self.stops().items()
                record = json.loads(text)
                self.assertEqual((record["node"], record["job"], record["run"], record["vm"]),
                                 (NODE, command, TEMPLATE_NAME if command == "build" else run, marker))
                self.assertEqual([e["stop"] for e in events if e["event"] == "heat_stop_recorded"], [key])
                self.assert_no_image()
                self.assert_no_secret()

    def test_after_a_stop_nothing_starts_until_the_commit_that_names_it(self):
        self.stopped("build", "img-1")
        ((key, _),) = self.stops().items()
        self.fake.calls.clear()
        self.fake.bodies.clear()
        waits = {"reason": "heat_stop_open", "stops": [key]}
        for acknowledged in ([], ["heat-20260101t000000z-build"]):
            for _ in range(2):  # however often they come
                code, events = self.run_job("probe", self.config(heat__acknowledged=acknowledged), run_id="r0-1")
                self.assertEqual((code, events[-1]), (0, {"event": "probe_waiting", **waits}))
                code, events = self.run_job("build", self.config(heat__acknowledged=acknowledged, build__scheduled=True))
                self.assertEqual((code, events[-1]), (0, {"event": "build_waiting", **waits}))
            code, events = self.run_job("gate-r1", self.config(heat__acknowledged=acknowledged), run_id="r1-1")
            self.assertEqual((code, events[-1]["code"], events[-1]["stops"]), (1, "heat_start_refused", [key]))
            self.make_configmap(R1_MAP)
        self.assertEqual(self.fake.changes(), [], "nothing was started, and nothing written")
        asked = [line for line in (self.state / "cli-calls").read_text().splitlines() if "--config" in line]
        self.assertEqual({" ".join(line.split()[:2]) for line in asked}, {"gate read"}, "the CLI made nothing")
        config = self.config(heat__acknowledged=[key], build__scheduled=True)
        self.assertEqual(self.run_job("probe", config, run_id="r0-1")[0], 0, self.stdout + self.stderr)
        # The build that was cut off is another matter: cloud-init does not run twice in that VM.
        code, events = self.run_job("build", config)
        self.assertEqual((code, events[-1]["code"]), (1, "build_was_stopped_for_heat"))
        self.assertEqual(self.run_job("build", config)[1][-1], {"event": "build_closed", "why": "stopped_for_heat"})
        self.assertNotIn(self.START, self.fake.calls)
        self.assert_no_image()
        self.assertEqual(list(self.stops()), [key], "the record stays")
        self.assertNotIn("build_failure", self.data(IMAGE_MAP), "and is the only one: the runbook says so")

    def test_the_probe_that_heat_stopped_runs_again_after_the_commit(self):
        self.stopped("probe", "r0-1")
        self.assertNotIn("run_id", self.data(R0_MAP), "a run that was cut off has no verdict")
        code, _ = self.run_job("probe", self.config(heat__acknowledged=list(self.stops())), run_id="r0-1")
        self.assertEqual(code, 0, self.stdout + self.stderr)

    def test_a_sealed_build_that_heat_switched_off_is_no_image(self):
        """The guest said `sealed`, and the heat came before it went off by itself."""
        self.fake.results = [dict(GOOD_RESULT)]
        self.fake.up_after_seal = 10 ** 6
        child = self.spawn("build", self.config(build__deadline_seconds=60, build__scheduled=True))
        self.until(lambda: (self.word() or "").startswith("sealed"), "not sealed")
        self.heat_up()
        child.kill()  # the guard reads twice a minute: the next run looks at once
        child.communicate(timeout=30)
        self.make_configmap(WATCH)
        code, events = self.run_job("build", self.config(build__scheduled=True))
        self.assertEqual((code, events[-1]["code"]), (1, "heat_stopped"))
        self.assertEqual(self.fake.vms[BUILD_VMID]["status"], "stopped")
        self.host[heat_fakes.TCTL] = 60
        code, events = self.run_job("build", self.config(build__scheduled=True, heat__acknowledged=list(self.stops())))
        self.assertEqual((code, events[-1]["code"]), (1, "build_was_stopped_for_heat"))
        self.assert_no_image()

    def test_a_vm_that_runs_in_spite_of_an_open_stop_is_powered_off(self):
        self.make_configmap(HEAT_STOPS, {"heat-20260101t000000z-probe": "{}"})
        self.fake.vms[BUILD_VMID]["status"] = "running"
        code, events = self.run_job("build", self.config())
        self.assertEqual((code, events[-1]["code"], events[-1]["reasons"]), (1, "heat_stopped", ["heat_stop_open"]))
        self.assertIn(self.OFF, self.fake.calls)
        self.assertEqual(len(self.stops()), 1, "no second record")

    def test_a_vm_that_already_runs_is_looked_at_before_anything_else(self):
        self.fake.vms[BUILD_VMID]["status"] = "running"
        self.heat_up()
        code, events = self.run_job("build", self.config())
        self.assertEqual((code, events[-1]["code"]), (1, "heat_stopped"))
        self.assertFalse([call for call in self.fake.calls if "/agent/" in call[1]])

    def test_a_record_that_is_not_there_refuses_instead_of_clearing_the_stops(self):
        (self.state / f"configmap-{HEAT_STOPS}.json").unlink()
        for command, run in (("build", "img-1"), ("probe", "r0-1"), ("gate-r1", "r1-1")):
            with self.subTest(command):
                code, events = self.run_job(command, self.config(build__scheduled=True), run_id=run)
                self.assertEqual((code, events[-1]["code"], events[-1]["stops"]),
                                 (1, "heat_start_refused", ["record-unreadable"]))
        self.assertEqual(self.starts(), [])
        # And a VM that runs is not left running on the word of nobody.
        self.fake.vms[BUILD_VMID]["status"] = "running"
        code, events = self.run_job("build", self.config())
        self.assertEqual((code, events[-1]["code"], self.fake.vms[BUILD_VMID]["status"]), (1, "heat_stopped", "stopped"))

    def test_a_record_that_was_made_again_is_an_open_stop_until_a_commit_names_it(self):
        """Flux makes a deleted record again, empty: it is younger than what Flux made with it."""
        self.make_configmap(HEAT_STOPS, made_at="2026-12-25T21:30:00Z")
        lost = "heat-20261225t213000z-record-lost"
        for command, run in (("build", "img-1"), ("probe", "r0-1"), ("gate-r1", "r1-1")):
            with self.subTest(command):
                code, events = self.run_job(command, self.config(build__scheduled=True), run_id=run)
                self.assertEqual((code, events[-1]["code"], events[-1]["stops"]), (1, "heat_start_refused", [lost]))
        self.assertEqual(self.starts(), [])
        config = self.config(heat__acknowledged=[lost])
        self.assertEqual(self.run_job("probe", config, run_id="r0-1")[0], 0, self.stdout + self.stderr)
        self.assertEqual(self.run_job("build", config)[0], 0, "it is no stop of this VM")

    def test_no_vm_starts_whose_stop_could_not_be_recorded(self):
        (self.state / f"patch-fails-{HEAT_STOPS}").touch()
        for command, run in (("build", "img-1"), ("probe", "r0-1"), ("gate-r1", "r1-1")):
            with self.subTest(command):
                code, events = self.run_job(command, self.config(build__scheduled=True), run_id=run)
                self.assertEqual((code, events[-1]["code"]), (1, "heat_record_not_writable"))
        self.assertEqual(self.starts(), [])

    def test_no_vm_starts_whose_verdict_could_not_be_recorded(self):
        """The verdict is given to kubectl in memory, and the system refuses that. Nothing is used up: no attempt, and no run."""
        python, *flags, program, directory = self.driver()
        driver = [python, *flags, "import os; del os.memfd_create; " + program, directory]
        for command, run in (("build", "img-1"), ("probe", "r0-1"), ("gate-r1", "r1-1")):
            with self.subTest(command), mock.patch.object(self, "driver", return_value=driver):
                code, events = self.run_job(command, self.config(build__scheduled=True), run_id=run)
                self.assertEqual((code, events[-1]["code"]), (1, "memory_file_refused"), self.stdout + self.stderr)
        self.assertEqual((self.starts(), list(self.fake.gate_vms.iterdir())), ([], []))
        self.assertEqual((self.data(R0_MAP), self.data(R1_MAP)), ({}, {}))

    def test_a_record_that_cannot_be_written_does_not_hold_the_power_off_back_and_is_tried_again(self):
        self.fake.vms[BUILD_VMID]["status"] = "running"
        self.heat_up()
        self.in_process()
        broken = self.state / f"patch-fails-{HEAT_STOPS}"
        for heals in (False, True):
            with self.subTest(heals=heals):
                broken.touch()
                self.fake.vms[BUILD_VMID]["status"] = "running"
                watch = job.HeatWatch(self.config(), NODE, "build", "sample", MARKER,
                                      lambda: job.power_off(self.pve(BUILD_VMID), BUILD_VMID, 1, 0.01), IMAGE_MAP)
                if heals:
                    say = job.emit
                    with mock.patch.object(job, "emit", lambda event, **fields: (
                            say(event, **fields), broken.unlink(missing_ok=True) if event == "heat_stop_incomplete" else None)), \
                            self.assertRaises(job.Failure) as caught:
                        watch.look()
                    self.assertEqual((caught.exception.code, len(self.stops())), ("heat_stopped", 1))
                else:
                    with mock.patch.object(job, "STOP_ROUNDS", 2), self.assertRaises(job.Failure) as caught:
                        watch.look()
                    self.assertEqual((caught.exception.code, self.stops()), ("configmap_write_failed", {}))
                self.assertEqual(self.fake.vms[BUILD_VMID]["status"], "stopped")

    def gate_that_gets_hot(self, when, deadline_seconds=60, **more):
        """A gate whose host heats up as soon as `when(the calls of the CLI)` is true."""
        done, calls = threading.Event(), self.state / "cli-calls"

        def wait_for_it():
            while not done.wait(0.01):
                if calls.exists() and when(calls.read_text()):
                    self.heat_up()
                    return
        threading.Thread(target=wait_for_it, daemon=True).start()
        self.addCleanup(done.set)
        code, events = self.run_job("gate-r1", self.config(gate__deadline_seconds=deadline_seconds), run_id="r1-1", **more)
        self.assertEqual(self.gate_vms(), [], "nothing of the gate is left")
        self.assertEqual((self.data(R1_MAP)["passed"], self.data(R1_MAP)["ended_by"]), ("false", "heat_stopped"))
        return code, events

    def gate_vms(self):
        return sorted(path.name for path in self.fake.gate_vms.iterdir())

    def test_the_gates_own_vm_is_stopped_and_removed(self):
        # The host heats up once that VM runs for the deadline step, its second start.
        code, events = self.gate_that_gets_hot(lambda calls: calls.count("\nstart ") >= 2)
        self.assertEqual((code, events[-1]["code"]), (1, "heat_stopped"), self.stdout + self.stderr)
        self.assertEqual([(method, end) for method, end, _ in self.fake.changes(CREATED)], [("POST", "status/shutdown"), ("DELETE", "")])
        self.assertEqual([json.loads(text)["job"] for text in self.stops().values()], ["gate-r1"])

    def test_a_stop_ends_the_command_that_would_start_the_next_vm(self):
        """`gate disk` starts two VMs by itself: a VM that is powered off under it would be followed by another."""
        code, events = self.gate_that_gets_hot(lambda _: (self.fake.gate_vms / f"{DISK}.json").exists(),
                                               deadline_seconds=4, extra_env={"STUB_CLI": "disk-hangs"})
        self.assertEqual((code, events[-1]["code"]), (1, "heat_stopped"), self.stdout + self.stderr)
        self.assertEqual([(method, end) for method, end, _ in self.fake.changes(DISK)], [("POST", "status/shutdown"), ("DELETE", "")])
        self.assertEqual(len(self.stops()), 1)

    def test_a_host_too_warm_for_a_start_ends_the_disk_step_and_is_no_stop(self):
        self.in_process()
        config, kills = self.config(), []
        watch = job.HeatWatch(config, NODE, "gate-r1", "r1-1", TEST_MARKER, lambda: kills.append(1), WATCH)
        watch.may_start()
        watch.look_as_before_a_start()
        self.host[heat_fakes.TCTL] = 90  # warm enough to refuse a start, and not to stop a VM
        watch.look_as_before_a_start()  # asked twice a minute, and not at every look
        watch.asked = None
        with self.assertRaises(job.Failure) as caught:
            watch.look_as_before_a_start()
        self.assertEqual((caught.exception.code, caught.exception.detail["reasons"]), ("heat_start_refused", ["host_hot"]))
        self.assertEqual((self.stops(), kills), ({}, []))
        self.host[heat_fakes.TCTL] = 96
        with self.assertRaises(job.Failure) as caught:
            watch.look_as_before_a_start()
        self.assertEqual((caught.exception.code, len(self.stops()), kills), ("heat_stopped", 1, [1]))

    def test_the_settings_are_checked_before_any_request(self):
        for change in ({"heat__acknowledged": "all"}, {"heat__acknowledged": ["*"]}, {"heat__configmap": None},
                       {"heat__prometheus_url": None}, {"heat__power_off_seconds": 0}, {"heat__watch_configmap": None},
                       {"heat__watch_seconds": 0}):
            with self.subTest(change):
                code, _ = self.run_job("build", self.config(**change))
                self.assertEqual(code, 2, self.stdout)
        self.assertEqual((self.fake.calls, self.kubectl_calls(), self.prometheus.queries), ([], [], []))


class GateCase(JobCase):
    ORDER = ["gate read", "create", "proof", "start", "stop", "start", "destroy", "gate keep", "gate guest", "gate reboot",
             "gate disk", "gate drop"]

    def setUp(self):
        super().setUp()
        self.fake.ping_failures = 0
        self.outer.values["drill_vmid"] = 0
        self.make_configmap(IMAGE_MAP, PUBLISHED)

    def steps(self):
        return {s["step"]: s for s in json.loads(self.data(R1_MAP)["steps"])}

    def cli_calls(self, asked=False):
        """The commands of the CLI, in order, without the reads of a state. `asked`: only the calls without an option."""
        path = self.state / "cli-calls"
        lines = path.read_text().splitlines() if path.exists() else []
        words = [" ".join(line.split()[:2 if line.startswith("gate") else 1]) for line in lines
                 if ("--config" not in line and not line.startswith("proof")) is asked]
        return words if asked else [word for word in words if word != "status"]

    def gate(self, faults="", run_id="r1-1", config=None, **env):
        self.fake.calls.clear()
        self.fake.bodies.clear()
        return self.run_job("gate-r1", config or self.config(), run_id=run_id, extra_env={"STUB_CLI": faults, **env})

    def left(self):
        return sorted(path.stem for path in self.fake.gate_vms.iterdir())


class Gate(GateCase):
    def test_the_gate_passes_when_every_step_does(self):
        code, events = self.gate()
        self.assertEqual(code, 0, self.stdout + self.stderr)
        self.assertEqual(self.cli_calls(), self.ORDER)
        steps = self.steps()
        self.assertEqual({name: step["clause"] for name, step in steps.items()}, job.GATE_CLAUSES)
        self.assertEqual(set(job.GATE_CLAUSES.values()), {None, 1, 2, 3, 4, 5, 6}, "every clause of R1 has a step")
        self.assertTrue(all(step["ok"] for step in steps.values()))
        data = self.data(R1_MAP)
        self.assertEqual((data["passed"], data["run_id"], data["image_digest"]), ("true", "r1-1", DIGEST))
        self.assertEqual([step["step"] for step in json.loads(data["steps"])], [
            "read", "create", "forbidden_proof", "start", "stop", "start", "deadline_stop", "destroy",
            "keep", "guest", "network", "outer", "disk", "reboot", "drop", "nothing_left", "volumes"])
        self.assertEqual((steps["disk"]["phases"], steps["volumes"]["left"], self.outer.pulls_asked), (["late-delete-refused"], 0, 1))
        self.assertIn("| a probe | 403 |", data["forbidden_proof_report"])
        calls = (self.state / "cli-calls").read_text()
        self.assertIn(f"--token-file {self.test_token_file}", calls)
        # The CLI has a value of its own for each of these times, and it is another one: the Job passes them all.
        passed = {}
        for words in (line.split() for line in calls.splitlines() if "--config" in line):
            passed.setdefault(" ".join(words[:2]) if words[0] == "gate" else words[0], dict(zip(words, words[1:])))
        first, whole = "3", "60"  # `deadline_seconds` and `vm_deadline_seconds` of the settings above
        self.assertEqual({name: option["--deadline-seconds"] for name, option in passed.items() if "--deadline-seconds" in option},
                         {"create": first, "gate keep": whole, "gate disk": whole})
        self.assertEqual({name: option["--watch-seconds"] for name, option in passed.items() if "--watch-seconds" in option},
                         {"gate reboot": str(job.SHORT_WATCH_SECONDS)})
        self.assertEqual(self.left(), [])
        self.assert_no_secret()
        self.assertNotIn(TOKEN, calls)

    def test_it_works_with_the_test_token_and_in_its_own_namespace(self):
        # The applier's token is not even in its pod: here it is a file that cannot be read.
        self.token_file.unlink()
        self.assertEqual(self.gate()[0], 0, self.stdout + self.stderr)
        self.assertEqual([call for call in self.fake.calls if f"/qemu/{TEST_VMID}/" in call[1] or f"/qemu/{BUILD_VMID}/" in call[1]], [])
        self.assertEqual({params["poolid"] for (_, path), params in zip(self.fake.calls, self.fake.bodies) if path == "/pools"},
                         {AGENT_POOL})
        namespaces = {}
        for line in self.kubectl_calls():
            _, namespace, verb, *what = line.split()
            namespaces.setdefault(namespace, set()).add((verb, what[1]))
        self.assertEqual(namespaces, {
            GATE_NAMESPACE: {("get", R1_MAP), ("replace", "-")},
            "relay-agent-vm": {("get", IMAGE_MAP), ("get", HEAT_STOPS), ("get", WATCH), ("patch", HEAT_STOPS),
                               ("get", "relay-agent-template")}})
        self.assertEqual(self.replaced()["metadata"]["namespace"], GATE_NAMESPACE)

    def test_an_image_that_lacks_a_step_is_refused_by_name_before_any_vm(self):
        code, events = self.gate("no-disk no-reboot no-destroy")
        self.assertEqual((code, events[-1]), (2, {
            "event": "refused", "code": "gate_image_lacks_command", "missing": ["destroy", "gate reboot", "gate disk"]}))
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.cli_calls(asked=True), list(job.CLI_NEEDED))
        self.assertEqual(self.fake.calls, [], "nothing was asked of Proxmox")
        self.assertEqual(self.data(R1_MAP), {}, "the same run can be made with a better image")

    def test_what_is_asked_for_is_all_that_is_used(self):
        self.gate()
        used = {word for word in self.cli_calls() if word != "proof"} | {"status"}
        self.assertEqual(used, set(job.CLI_NEEDED))

    def test_a_step_passes_only_when_the_cli_says_so_twice(self):
        for fault, step, left in (("guest-lies", "guest", ["nothing_left"]), ("disk-lies", "disk", []),
                                  ("reboot-fails", "reboot", ["nothing_left"])):  # a run that stops leaves its VM to the sweep
            with self.subTest(fault):
                code, _ = self.gate(fault, run_id="r1-" + fault)
                self.assertEqual((code, self.data(R1_MAP)["passed"]), (1, "false"))
                self.assertEqual([name for name, found in self.steps().items() if not found["ok"]], [step, *left])
        self.assertEqual(self.steps()["reboot"], {"step": "reboot", "clause": 3, "ok": False, "exit": 1, "code": "made-up",
                                                  "said": {"code": "made-up", "seconds": 1}, "checks": ["a-check"]})
        self.assertNotIn("disk", self.steps(), "no further VM beside one that may come back")

    def test_the_vm_that_rebooted_itself_is_watched_beside_the_disk_step(self):
        self.reboot_watch = 4
        self.assertEqual(self.gate()[0], 0, self.stdout + self.stderr)
        self.assertGreaterEqual(self.steps()["reboot"]["stayed_stopped_seconds"], 4)
        asked = [index for index, (_, path) in enumerate(self.fake.calls) if path.endswith(f"/qemu/{KEPT}/status/current")]
        self.assertGreater(len(asked), 4, "looked at all the time, and not once at the end")

    def test_a_vm_that_comes_back_ends_the_disk_step_and_fails_the_gate(self):
        code, _ = self.gate("comes-back disk-hangs")
        self.assertEqual((code, self.data(R1_MAP)["passed"]), (1, "false"), self.stdout + self.stderr)
        reboot = self.steps()["reboot"]
        self.assertEqual((reboot["ok"], reboot["code"]), (False, "vm_came_back"))
        self.assertNotIn("disk", self.steps(), "its command was cut")
        self.assertEqual([change for change in self.fake.changes(KEPT) if change[1] != "agent/file-write"][0],
                         ("POST", "status/shutdown", {"timeout": "1", "forceStop": "1"}))
        self.assertEqual(self.left(), [])

    def test_a_vm_that_came_back_is_seen_after_a_short_disk_step_too(self):
        self.assertEqual(self.gate("comes-back")[0], 1)
        self.assertEqual((self.steps()["reboot"]["code"], self.left()), ("vm_came_back", []))

    def test_a_run_out_of_time_begins_no_step_removes_what_is_there_and_failed(self):
        """In the deadline step, and in a command that would go on for a minute."""
        for faults, seconds, deadline, missing in (("", 4, 60, "deadline_stop"), ("disk-hangs", 25, 3, "disk")):
            with self.subTest(missing):
                code, events = self.gate(faults, run_id=f"r1-{missing}".replace("_", "-"), config=self.config(
                    gate__run_seconds=seconds, gate__deadline_seconds=deadline))
                self.assertEqual((code, events[-1]["event"], self.data(R1_MAP)["passed"]), (1, "gate_done", "false"), self.stdout)
                steps = self.steps()
                self.assertEqual({key: steps["nothing_left"][key] for key in ("ok", "code", "run_seconds")},
                                 {"ok": False, "code": "out_of_time", "run_seconds": seconds})
                self.assertNotIn(missing, steps)
                self.assertEqual(self.left(), [])

    def test_a_disk_that_is_left_behind_fails_the_gate(self):
        self.outer.orphans = 1
        self.assertEqual(self.gate()[0], 1)
        steps = self.steps()
        self.assertEqual([name for name, step in steps.items() if not step["ok"]], ["volumes"])
        self.assertEqual((steps["volumes"]["left"], self.data(R1_MAP)["passed"]), (1, "false"))

    def test_the_log_has_every_line_of_the_cli_and_the_record_what_each_step_said(self):
        _, events = self.gate("answers")
        lines = [event["line"] for event in events if event["event"] == "cli"]
        said = {"event": "gate", "step": "guest", "clause": 0, "outcome": "passed", "seconds": 1,
                "answer": {"write": "a sentence, and not a word"}}
        self.assertIn(said, lines)
        self.assertEqual(self.steps()["guest"]["said"], {"seconds": 1, "answer": said["answer"]})
        self.assertIn({"event": "refused", "code": "config_path_required"}, lines, "also of the commands that were only asked for")
        code, events = self.gate("leaks", run_id="r1-2")
        self.assertIn({"event": "cli_line_withheld", "verb": "gate"}, events)
        self.assertNotIn("said", self.steps()["guest"])
        self.assert_no_secret()

    def test_what_the_table_did_not_count_fails_the_gate_and_no_other_vm_is_made(self):
        self.outer.rise["forward_from_agent one"] = 1
        self.assertEqual(self.gate()[0], 1)
        steps = self.steps()
        self.assertEqual(sorted(name for name, step in steps.items() if not step["ok"]), ["nothing_left", "outer"])
        self.assertEqual((steps["nothing_left"]["removed"], "disk" in steps, self.left()), (1, False, []))

    def test_a_host_that_is_not_the_expected_one_gets_no_vm(self):
        code, _ = self.gate("read-fails")
        self.assertEqual((code, self.cli_calls(), set(self.steps())), (1, ["gate read"], {"read", "nothing_left"}))
        self.assertIn("gate read --pve-version 9.2.2 ", (self.state / "cli-calls").read_text())

    def test_the_version_is_the_hosts_and_a_host_upgrade_does_not_break_the_gate(self):
        for version in ("9.2.11", "9.10.0"):
            with self.subTest(version):
                self.fake.version = version
                self.assertEqual(self.gate(run_id="r1-" + version.replace(".", "-"))[0], 0, self.stdout + self.stderr)
                self.assertIn(f"gate read --pve-version {version} ", (self.state / "cli-calls").read_text())
                self.assertEqual(self.steps()["read"]["version"], version, "in the record")

    def test_a_version_nobody_has_read_for_gets_no_vm(self):
        for number, version in enumerate(("10.0.1", "9.2.1", "8.4.14", "9.2", "9.2.2~rc1", None)):
            with self.subTest(version):
                self.fake.version = version
                self.assertEqual(self.gate(run_id=f"r1-{number}")[0], 1)
                self.assertEqual((self.cli_calls(), set(self.steps())), ([], {"read", "nothing_left"}))
                self.assertEqual(self.steps()["read"]["code"], "proxmox_version_not_read_for")

    def test_the_cli_gets_the_published_template_and_the_jobs_own_ca(self):
        self.gate("read-fails")
        given = json.loads((self.state / "cli-config.json").read_text())
        self.assertEqual(given.pop("image"), {"ref": TEMPLATE_NAME, "digest": DIGEST})
        self.assertEqual(given["proxmox"].pop("caFile"), str(self.pki / "good-ca.crt"))
        self.assertEqual(given, self.cli_config, "and else what the generator wrote")

    def test_a_configuration_of_another_site_or_without_a_template_makes_nothing(self):
        proxmox = self.cli_config["proxmox"]
        for change, wanted in (
                ({"proxmox": {**proxmox, "origin": "https://198.51.100.7:8006"}}, "gate_cli_config_of_another_site"),
                ({"proxmox": {**proxmox, "scope": {**proxmox["scope"], "nodes": {NODE: {"template": 990003}}}}},
                 "gate_cli_config_of_another_site"),
                ({"siteId": "x"}, "gate_cli_config_invalid"),
                ({"proxmox": {**proxmox, "scope": {**proxmox["scope"], "vmidBand": {"min": 990000, "max": 990099}}}},
                 "gate_cli_config_invalid")):
            with self.subTest(change):
                (self.work / "cli.json").write_text(json.dumps({**self.cli_config, **change}))
                code, events = self.gate()
                self.assertEqual((code, events[-1]["code"]), (2, wanted))
        (self.work / "cli.json").write_text(json.dumps(self.cli_config))
        self.make_configmap(IMAGE_MAP)
        code, events = self.gate()
        self.assertEqual((code, events[-1]["code"]), (2, "image_not_published"))
        self.assertEqual((self.cli_calls(), self.fake.calls), ([], []))

    def test_the_proof_gets_the_token_as_a_file_and_the_created_vm_as_scratch(self):
        self.gate()
        env = dict(line.split("=", 1) for line in (self.state / "proof-env").read_text().splitlines() if "=" in line)
        self.assertEqual(env["PVE_TOKEN_FILE"], str(self.test_token_file))
        self.assertEqual(env["PVE_CA_FILE"], str(self.pki / "good-ca.crt"))
        self.assertEqual(env["PVE_ORIGIN"], f"https://127.0.0.1:{self.server.server_address[1]}")
        self.assertEqual((env["SCRATCH_VMID"], env["TEMPLATE_VMID"], env["NODE"], env["POOL"]),
                         (str(CREATED), str(BUILD_VMID), NODE, AGENT_POOL))
        self.assertNotIn(TEST_TOKEN, (self.state / "proof-env").read_text())
        self.assertNotIn("RELAY_AGENT_JOB_RUN_ID", env, "the proof gets a fresh environment")

    def test_a_probe_that_is_not_refused_fails_the_gate_and_the_other_clauses_are_still_read(self):
        config = self.config()
        config["gate"]["proof_env"]["STUB_PROOF_RC"] = "1"
        self.assertEqual(self.gate(config=config)[0], 1)
        self.assertEqual([name for name, step in self.steps().items() if not step["ok"]], ["forbidden_proof"])
        self.assertEqual(set(self.steps()), set(job.GATE_CLAUSES) - {"volumes"}, "a run that failed does not wait for the disks")
        self.assertEqual(self.outer.pulls_asked, 0)
        self.assertEqual(self.data(R1_MAP)["passed"], "false")

    def test_a_recorded_gate_is_not_run_again(self):
        """Flux makes the Job of a run again when a merge changes the programs or the image: a Job cannot be changed, and its
        annotation says to replace it. The record stops the new one, whatever the estate looks like by then."""
        self.assertEqual(self.gate()[0], 0)
        before, kept = [len(self.cli_calls(asked)) for asked in (False, True)], self.data(R1_MAP)
        self.outer.r0, self.fake.granted, self.fake.shown = [], {}, [TEST_VMID]
        self.token_file.unlink()
        self.test_token_file.unlink()
        code, events = self.gate(config=self.config(gate__r0_wait_seconds=30, outer__table_id=78))
        self.assertEqual((code, events), (0, [{"event": "already_recorded", "run_id": "r1-1", "passed": True}]))
        self.assertEqual([len(self.cli_calls(asked)) for asked in (False, True)], before)
        self.assertEqual((self.fake.calls, self.data(R1_MAP)), ([], kept), "nothing was asked of Proxmox, and the record is the same")

    def test_a_job_made_anew_for_the_next_r0_run_ends_at_its_record_and_asks_nobody_else(self):
        """The Job carries the name of the R0 run, so a new one makes it anew under the old name of its own. The record is all it reads."""
        for passed, status in (("true", 0), ("false", 1)):
            with self.subTest(passed=passed):
                record = {"run_id": "r1-1", "passed": passed}
                self.make_configmap(R1_MAP, record)
                self.prometheus.queries.clear()
                code, events = self.gate(RELAY_AGENT_JOB_R0_RUN_ID="r0-2")
                self.assertEqual((code, events), (status, [{"event": "already_recorded", "run_id": "r1-1", "passed": passed == "true"}]))
                self.assertEqual((self.fake.calls, self.prometheus.queries, self.cli_calls(), self.cli_calls(asked=True)), ([], [], [], []))
                self.assertEqual(self.data(R1_MAP), record)

    def test_it_ends_there_with_the_committed_settings_too(self):
        """The settings, the network list and the two runs as probe-config.yaml has them. The test's own are where the list lies, and what
        is not set there yet: the runs, and the pin of the relay release."""
        maps = {document["metadata"]["name"]: document["data"] for document in yaml.safe_load_all(
            (SCRIPT.parent / "probe-config.yaml").read_text(encoding="utf-8")) if document and document.get("data")}
        committed, site = maps["relay-agent-jobs-config"], maps["relay-agent-jobs-site"]
        run, r0_run = (site[key].replace(job.UNSET_RUN_ID, unset) for key, unset in (("gate_run", "r1-1"), ("probe_run", "r0-1")))
        config = json.loads(committed["jobs.json"])
        if config["relay"] == {"probe_commit": "", "probe_path": "", "probe_sha256": ""}:  # the gate refuses that: a test of its own, below
            config["relay"] = {"probe_commit": RELAY_COMMIT, "probe_path": PROBE_PATH, "probe_sha256": PROBE_SHA256}
        network = config["gate"]["network"]
        (self.work / "network.json").write_text(committed[pathlib.PurePosixPath(network["probe_config_file"]).name], encoding="utf-8")
        network["probe_config_file"] = str(self.work / "network.json")
        self.make_configmap(config["gate"]["configmap"], {"run_id": run, "passed": "true"})
        code, events = self.gate(run_id=run, config=config, RELAY_AGENT_JOB_R0_RUN_ID=r0_run)
        self.assertEqual((code, events), (0, [{"event": "already_recorded", "run_id": run, "passed": True}]))
        (asked,) = self.kubectl_calls()
        self.assertIn(f"get configmap {config['gate']['configmap']}", asked, "the record is all it reads in the cluster")
        self.assertEqual((self.fake.calls, self.prometheus.queries, self.cli_calls(), self.cli_calls(asked=True)), ([], [], [], []))

    def test_only_a_whole_record_of_the_same_run_ends_it(self):
        """With the record of another run, or with none, the same Job is a run: it asks Proxmox and writes a verdict of its own."""
        for record in ({"run_id": "r1-0", "passed": "true"}, {"run_id": "r1-1"}, {"run_id": "r1-1", "passed": "yes"}, {}):
            with self.subTest(record):
                self.make_configmap(R1_MAP, record)
                code, events = self.gate("read-fails", RELAY_AGENT_JOB_R0_RUN_ID="r0-1")
                self.assertEqual((code, [e["event"] for e in events if e["event"] in ("already_recorded", "gate_started")]), (1, ["gate_started"]))
                self.assertTrue(self.fake.calls)
                self.assertEqual((self.data(R1_MAP)["run_id"], self.data(R1_MAP)["passed"]), ("r1-1", "false"))

    def test_a_missing_deadline_stop_fails_the_gate_and_starts_no_other_vm(self):
        self.assertEqual(self.gate("no-deadline-stop", config=self.config(gate__deadline_grace_seconds=0.5))[0], 1)
        steps = self.steps()
        self.assertFalse(steps["deadline_stop"]["ok"])
        self.assertTrue(steps["destroy"]["ok"])
        self.assertNotIn("keep", steps, "a VM whose deadline nobody holds must not run without the driver")

    def test_a_created_vmid_outside_the_band_stops_the_gate(self):
        code, events = self.gate(STUB_CLI_VMID=str(OTHER_VMID))
        self.assertEqual((code, events[-1]["code"]), (1, "vmid_outside_band"))
        self.assertEqual(self.cli_calls(), ["gate read", "create"])
        self.assertFalse(self.fake.changes(OTHER_VMID), "and is not touched")
        # It did not come to its end and has its verdict: the same run does not begin again, whoever makes its Job anew.
        kept = self.data(R1_MAP)
        self.assertEqual((kept["passed"], kept["run_id"], kept["ended_by"]), ("false", "r1-1", "vmid_outside_band"))
        code, events = self.gate()
        self.assertEqual((code, events[-1]), (1, {"event": "already_recorded", "run_id": "r1-1", "passed": False}))
        self.assertEqual((self.cli_calls(), self.fake.calls), (["gate read", "create"], []))

    def test_a_created_vm_without_a_uid_or_a_deadline_to_come_is_not_started_and_removed(self):
        """The number alone names no VM: it is given again. (That start, stop and destroy name both, the fake CLI asks.)"""
        for fault in ("create-names-no-uid", "create-names-no-deadline", "create-names-an-old-deadline"):
            with self.subTest(fault):
                (self.state / "cli-calls").unlink(missing_ok=True)
                self.assertEqual(self.gate(fault, run_id="r1-" + fault)[0], 1)
                self.assertEqual({name: step["ok"] for name, step in self.steps().items()},
                                 {"read": True, "create": False, "nothing_left": False})
                self.assertEqual((self.cli_calls(), self.left()), (["gate read", "create"], []))

    def test_the_time_that_the_cli_waits_before_it_makes_the_vm_is_not_the_hosts(self):
        """A number that was just given back rests. The deadline begins after that, and so does the time that the host's timer has."""
        code, events = self.gate("create-waits", config=self.config(gate__deadline_grace_seconds=5))
        self.assertEqual(code, 0, self.stdout + self.stderr)
        self.assertIn({"event": "waiting", "for": "id-resting", "seconds": 6}, [e["line"] for e in events if e["event"] == "cli"])

    def test_a_removal_that_may_have_left_a_disk_fails_although_it_ends_well(self):
        for fault, step, said in (("destroy-may-leave", "destroy", {"left": [{"placement": "p", "disks": 1}]}),
                                  ("destroy-end-unknown", "destroy", {"exit": 1, "end_unknown": [{
                                      "event": "operation", "verb": "destroyInstance", "id": "an-operation", "target": "p:1",
                                      "phase": "unknown"}]}),
                                  ("disk-fails", "disk", {"exit": 1, "left": [{"placement": "p", "disks": ["a"]}, {"placement": "p", "disks": []}]}),
                                  ("drop-says-both", "drop", {"exit": 0, "left": [{"placement": "p", "disks": []}], "leftUnread": ["unavailable"]}),
                                  ("drop-may-leave", "drop", {"exit": 0, "leftUnread": ["timeout"]})):
            with self.subTest(step):
                self.assertEqual(self.gate(fault, run_id="r1-" + fault)[0], 1)
                found = self.steps()[step]
                self.assertEqual({"ok": found["ok"], **{key: found[key] for key in said}}, {"ok": False, **said})
        self.assertEqual(self.steps()["drop"]["said"]["leftUnread"], "timeout")

    def test_a_verdict_that_cannot_be_stored_hides_nothing(self):
        handle = self.fake.handle  # Proxmox is asked after the first write
        self.fake.handle = lambda *asked: (self.state / "replace-fails").touch() or handle(*asked)
        code, events = self.gate(STUB_CLI_VMID=str(OTHER_VMID))
        self.assertEqual((code, events[-1]["code"], self.data(R1_MAP)["ended_by"]), (1, "vmid_outside_band", "not_ended"))
        self.assertIn({"event": "gate_record_not_written", "code": "configmap_write_failed"}, events)

    def test_an_unset_setting_is_refused(self):
        for change in ({"gate__proof_env__FOREIGN_VMID": None}, {"gate__cli_argv": None}, {"gate__network__mode": None}):
            with self.subTest(change):
                code, events = self.gate(config=self.config(**change))
                self.assertEqual((code, events[-1]["code"]), (2, "config_incomplete"))
                self.assertEqual(events[-1]["unset"], [next(iter(change)).replace("__", ".")])
        (self.work / "cli.json").write_text("null")
        self.assertEqual(self.gate()[1][-1]["code"], "gate_cli_config_invalid")
        self.assertEqual((self.cli_calls(), self.fake.calls), ([], []))

    def test_a_setting_that_is_wrong_is_refused_before_the_run_is_recorded(self):
        """Whatever step reads it. A run id is good for one run, and the VM of a run that ends in the middle was made for nothing."""
        wrong = {"volumes_wait_seconds": "60", "deadline_seconds": 2.5, "proof_argv": [], "proof_env": {"small": "x"},
                 "network__result_dir": "result", "network__request_dir": "", "network__deadline_seconds": 0,
                 "network__poll_seconds": True, "network__only": ["workspace.write"], "network": [], "r0_wait_seconds": -1}
        for key, value in (*((f"gate__{key}", value) for key, value in wrong.items()), *(("gate__deadline_seconds", value) for value in (0, -5, True)),
                           ("probe__configmap", "No Name")):
            with self.subTest(key, value=value):
                code, events = self.gate(config=self.config(**{key: value}))
                self.assertEqual((code, events[-1]), (2, {"event": "refused", "code": "config_invalid", "path": key.replace("__", ".")}))
                self.assertEqual((self.fake.calls, self.data(R1_MAP)), ([], {}))


class GateNetwork(GateCase):
    """R0's network rows on the VM the provider made, read through a guest that gives no file away."""

    def test_only_a_request_goes_there_and_only_the_exit_code_comes_back(self):
        self.assertEqual(self.gate()[0], 0, self.stdout + self.stderr)
        self.assertEqual({vmid for vmid in (CREATED, KEPT, DISK) if any(
            end == "agent/file-write" for _, end, _ in self.fake.changes(vmid))}, {KEPT})
        self.assertFalse([path for _, path in self.fake.calls if path.endswith("agent/file-read")], "the token may not")
        self.assertEqual({name for name in self.fake.files if name.startswith(REQUEST_DIR)},
                         {f"{REQUEST_DIR}/config.json", f"{REQUEST_DIR}/request.json"})
        request = json.loads(self.fake.files[REQUEST_DIR + "/request.json"])
        self.assertEqual((request["mode"], request["only"], request["probe_sha256"]), ("agent", ["network.internet"], PROBE_SHA256))
        self.assertEqual(json.loads(self.fake.files[REQUEST_DIR + "/config.json"]), NETWORK_SETTINGS)
        asked = [json.loads(content)["only"] for name, content in self.fake.writes if name.endswith("/request.json")]
        self.assertEqual(asked, [["network.hard-deny"], ["network.internet"]])
        self.assertEqual(self.data(R1_MAP)["probe_sha256"], PROBE_SHA256)

    def test_the_rows_count_only_between_two_readings_while_the_one_vm_is_up_and_nobody_else_asks(self):
        answer, seen = self.outer.answer, []

        def noted(query):
            if "relay_agent_outer_filter_" in query:
                seen.append((self.left(), self.cli_calls()[-1:], len(self.fake.writes)))
            return answer(query)

        self.outer.answer = noted
        self.outer.rise["forward_from_agent one"] = 1
        code, _ = self.gate()
        self.assertEqual((code, self.steps()["outer"]["short"]), (1, ["1 of 3: forward_from_agent one"]))
        first, last = [row for row in seen if row[1] == ["gate guest"]][0], seen[-1]
        self.assertEqual(first, ([str(KEPT)], ["gate guest"], 0), "the first: its guest answered, and no row was asked for")
        self.assertEqual(last, ([str(KEPT)], ["gate guest"], len(self.fake.writes)), "the second: after the last answer")
        self.assertNotIn("reboot", self.steps())

    def test_a_vm_that_stood_still_for_a_moment_is_asked_again(self):
        self.outer.stood_still = 1
        self.assertEqual(self.gate()[0], 0, self.stdout + self.stderr)
        asked = [json.loads(content)["only"] for name, content in self.fake.writes if name.endswith("/request.json")]
        self.assertEqual(asked, [["network.hard-deny"], ["network.internet"]] * 2)
        step = self.steps()["outer"]
        self.assertEqual((step["ok"], step["exact_in_round"], len(step["rounds"])), (True, 2, 2))
        self.assertEqual(step["rounds"][0]["short"][0], "9 of 3: forward_from_agent one")

    def test_no_vm_is_made_for_the_rows_on_a_host_whose_rules_changed_or_whose_table_may_be_taken_away(self):
        for number, (change, now, said) in enumerate((({"drill_vmid": 0}, 6, "another_rule_of_the_host_changed"),
                                                      ({"drill_vmid": TEST_VMID}, 5, "drill_still_armed"))):
            with self.subTest(said):
                self.outer.values.update(change)
                self.outer.host_rules["now"] = now
                code, _ = self.gate(run_id=f"r1-{number}")
                self.assertEqual((code, self.steps()["outer"]["code"]), (1, said))
                self.assertNotIn("create", self.steps())

    def test_the_gate_waits_for_the_end_of_r0_and_starts_nothing_meanwhile(self):
        # The Job begins when its pull request is merged. R0's verdict and the end of the drill may still be on their way.
        mark, begun, answer = self.outer.r0, [], self.outer.answer
        self.outer.r0, self.outer.values["drill_vmid"] = [], TEST_VMID

        def later(query):
            if "r0_passed" in query or "kube_configmap_labels" in query:
                begun.append((self.cli_calls(), [call for call in self.fake.calls if call[0] != "GET"]))
                self.outer.r0 = mark if len(begun) > 2 else []
                self.outer.silent = len(begun) == 4  # one reading that did not come is no "off"
                if len(begun) == 6:
                    self.outer.values["drill_vmid"] = 0
            return answer(query)

        self.outer.answer = later
        code, events = self.gate(config=self.config(gate__r0_wait_seconds=30))
        self.assertEqual(code, 0, self.stdout + self.stderr)
        self.assertEqual([event["reason"] for event in events if event["event"] == "gate_waiting"],
                         ["r0_not_passed", "drill_still_armed", "outer_not_read", "drill_still_armed"])
        self.assertEqual(begun, [([], [])] * 6, "nothing is asked of the CLI and nothing changes before R0 is over")

    def test_the_gate_waits_for_its_rights_and_for_the_end_of_the_test_vm(self):
        """Its pull request may be merged before `identity` has run and before the plan that removes the test VM is applied."""
        handle, begun = self.fake.handle, []

        def later(method, path, params, authorization):
            if path == "/access/permissions":
                begun.append((self.cli_calls(), [call for call in self.fake.calls if call[0] != "GET"]))
                self.fake.granted = dict(list({"VM.Audit": 0, "VM.Clone": 0}.items())[:len(begun) - 1])
                self.fake.shown = [TEST_VMID] if len(begun) in (3, 4, 5) else []
            return handle(method, path, params, authorization)

        self.fake.handle = later
        code, events = self.gate(config=self.config(gate__r0_wait_seconds=30))
        self.assertEqual(code, 0, self.stdout + self.stderr)
        self.assertEqual([event for event in events if event["event"] == "gate_waiting"], [
            {"event": "gate_waiting", "reason": reason, "seconds": 30, **detail} for reason, detail in (
                ("template_not_granted", {"missing": ["VM.Audit", "VM.Clone"]}), ("template_not_granted", {"missing": ["VM.Clone"]}),
                ("other_vm_seen", {"vmids": [TEST_VMID]}))])
        self.assertEqual(begun, [([], [])] * 6, "nothing is asked of the CLI and nothing changes before both hold")

    VAIN = (({}, [], "template_not_granted", {"missing": ["VM.Audit", "VM.Clone"]}),
            ({"VM.Audit": 1}, [], "template_not_granted", {"missing": ["VM.Clone"]}),
            ({"VM.Audit": 1, "VM.Clone": 1}, [TEST_VMID], "other_vm_seen", {"vmids": [TEST_VMID]}))

    def test_a_run_that_waited_for_them_in_vain_goes_on_and_read_judges(self):
        """The log has what it waited for, and the record the step that failed. Nothing changes and nothing is made before `read`."""
        for number, (granted, shown, said, detail) in enumerate(self.VAIN):
            with self.subTest(granted=granted, shown=shown):
                (self.state / "cli-calls").unlink(missing_ok=True)
                self.fake.granted, self.fake.shown = granted, shown
                code, events = self.gate("read-fails", run_id=f"r1-{number}")
                waited = [event for event in events if event["event"] == "gate_waiting"]
                self.assertEqual([(event["reason"], {key: event.get(key) for key in detail}) for event in waited], [(said, detail)])
                self.assertEqual((code, events[-1]["event"], self.cli_calls()), (1, "gate_done", ["gate read"]), self.stdout)
                self.assertEqual([call for call in self.fake.calls if call[0] != "GET"], [])
                self.assertEqual((self.data(R1_MAP)["passed"], self.data(R1_MAP).get("ended_by")), ("false", None))
                self.assertEqual({name: step["ok"] for name, step in self.steps().items()}, {"read": False, "nothing_left": True})

    def test_an_answer_that_was_taken_for_something_else_costs_the_wait_and_not_the_run(self):
        """What Proxmox answers a token about itself was only read in its source. Where the program takes it wrongly, `read` finds the
        template readable and no other VM, and the run passes."""
        for granted, shown, said, _ in (self.VAIN[0], self.VAIN[2]):
            with self.subTest(said):
                self.fake.granted, self.fake.shown = granted, shown
                code, events = self.gate(run_id="r1-" + said.replace("_", "-"))
                self.assertEqual([event["reason"] for event in events if event["event"] == "gate_waiting"], [said])
                self.assertEqual((code, self.data(R1_MAP)["passed"]), (0, "true"), self.stdout)

    def test_each_of_the_two_questions_counts_for_itself(self):
        """One that Proxmox refuses leaves the other one as it is: to go on beside the test VM, or without the rights, would fail."""
        handle = self.fake.handle
        for refused, asked, said in (("/access/permissions", "/cluster/resources", "other_vm_seen"),
                                     ("/cluster/resources", "/access/permissions", "template_not_granted")):
            with self.subTest(refused=refused):
                looks = []

                def later(method, path, params, authorization, asked=asked, looks=looks):
                    if path == asked:
                        looks.append(self.cli_calls())
                        over = len(looks) > 3
                        self.fake.granted = {"VM.Audit": 0, "VM.Clone": 0} if over else {}
                        self.fake.shown = [] if over else [TEST_VMID]
                    return handle(method, path, params, authorization)

                (self.state / "cli-calls").unlink(missing_ok=True)
                self.fake.handle, self.fake.forbidden_paths = later, {refused}
                code, events = self.gate("read-fails", run_id="r1-" + said.replace("_", "-"), config=self.config(gate__r0_wait_seconds=30))
                self.assertEqual([event["reason"] for event in events if event["event"] == "gate_waiting"], [said])
                self.assertEqual((looks, code, self.cli_calls()), ([[]] * 4, 1, ["gate read"]), self.stdout)

    def test_what_no_waiting_ends_is_left_to_the_step_read(self):
        """An agent's VM, and a question that Proxmox refuses or answers in another form: the run goes on at once, and `read` judges."""
        handle, agent = self.fake.handle, {"vmid": 990060, "type": "qemu", "node": NODE}
        other_forms = {"/access/permissions": [], "/cluster/resources": {}}
        for number, (name, change) in enumerate({
            "an agent's VM": {"agent_members": [agent]},
            "a refused question for the rights": {"granted": {}, "forbidden_paths": {"/access/permissions"}},
            "a refused question for the VMs": {"shown": [TEST_VMID], "forbidden_paths": {"/cluster/resources"}},
            "answers in another form": {"granted": {}, "handle": lambda method, path, *rest: (
                200, other_forms[path]) if path in other_forms else handle(method, path, *rest)},
        }.items()):
            with self.subTest(name), mock.patch.multiple(self.fake, **change):
                code, events = self.gate("read-fails", run_id=f"r1-{number}", config=self.config(gate__r0_wait_seconds=30))
                self.assertEqual((code, events[-1]["event"], self.cli_calls()[-1:]), (1, "gate_done", ["gate read"]), self.stdout)
                self.assertEqual([event for event in events if event["event"] == "gate_waiting"], [])

    def test_a_proxmox_that_does_not_answer_for_a_moment_is_asked_again(self):
        for path in ("/access/permissions", "/cluster/resources"):
            for status in (0, 500):
                with self.subTest(path, status=status):
                    self.fake.hiccups = [["GET", path, "", 3, status]]
                    code, events = self.gate("read-fails", run_id=f"r1-{path[1:7]}-{status}", config=self.config(gate__r0_wait_seconds=30))
                    self.assertEqual((code, events[-1]["event"], self.fake.hiccups[0][3]), (1, "gate_done", 0), self.stdout)
                    self.assertEqual([event["reason"] for event in events if event["event"] == "gate_waiting"], ["proxmox_does_not_answer"])
        self.fake.hiccups = [["GET", "/access/permissions", "", 10**6, 500]]
        code, events = self.gate("read-fails", run_id="r1-never")
        self.assertEqual((code, events[-1]["event"], self.cli_calls()[-1:]), (1, "gate_done", ["gate read"]), "`read` says what is wrong")

    def test_a_proxmox_that_stays_away_after_the_wait_ends_the_run_with_a_code_and_without_a_step(self):
        """As the runbook says it, in the row of the wait."""
        handle, away = self.fake.handle, []
        for status, said in ((0, "transport"), (500, "api_status")):
            with self.subTest(status=status):
                def gone(method, path, *rest, status=status):
                    if path == "/access/permissions":
                        away.append(path)
                    return (status, None) if away else handle(method, path, *rest)

                away.clear()
                self.fake.handle = gone
                code, events = self.gate(run_id=f"r1-{status}")
                self.assertEqual([event["reason"] for event in events if event["event"] == "gate_waiting"], ["proxmox_does_not_answer"])
                kept = self.data(R1_MAP)
                self.assertEqual((code, events[-1]["code"], kept["passed"], kept["ended_by"]), (1, said, "false", said), self.stdout)
                self.assertEqual((self.steps(), self.cli_calls()), ({}, []))

    def test_with_the_drill_on_or_the_host_not_read_at_the_last_look_proxmox_is_first_asked_by_read(self):
        """As the runbook says it, in the row of the wait. What the rights or the test VM do to `read`, the stand-in of the CLI does here."""
        for number, (reason, drill, silent, fault, steps, ended_by) in enumerate((
                ("drill_still_armed", TEST_VMID, False, "read-fails", {"read": False}, None),
                ("outer_not_read", 0, True, "read-fails", {"read": False}, None),
                ("drill_still_armed", TEST_VMID, False, "", {"read": True, "outer": False}, None),
                ("outer_not_read", 0, True, "", {"read": True}, "host_guards_refused"))):
            with self.subTest(reason, fault=fault):
                (self.state / "cli-calls").unlink(missing_ok=True)
                self.outer.values["drill_vmid"], self.outer.silent, self.fake.granted, self.fake.shown = drill, silent, {}, [TEST_VMID]
                code, events = self.gate(fault, run_id=f"r1-{number}")
                self.assertEqual([event["reason"] for event in events if event["event"] == "gate_waiting"], [reason])
                self.assertFalse({"/access/permissions", "/cluster/resources"} & {path for _, path in self.fake.calls})
                self.assertEqual((code, {name: step["ok"] for name, step in self.steps().items() if name != "nothing_left"}), (1, steps))
                self.assertEqual((self.data(R1_MAP).get("ended_by"), self.cli_calls()), (ended_by, ["gate read"]), self.stdout)

    def test_nothing_but_r0s_own_verdict_for_this_run_image_table_and_probe_lets_the_gate_begin(self):
        good = self.outer.r0[0][0]
        for name, r0 in {
            "no answer": [], "no label": [(None, 5)], "an old sample": [(good, job.R0_SAMPLE_SECONDS + 60)],
            "two series": [(good, 5), (good, 5)], "one of two": [(good, 5), (None, 5)],
            "another run": [(job.r0_mark("r0-2", DIGEST, 77, PROBE_SHA256), 5)],
            "another image": [(job.r0_mark("r0-1", "0" * 64, 77, PROBE_SHA256), 5)],
            "another table": [(job.r0_mark("r0-1", DIGEST, 78, PROBE_SHA256), 5)],
            "another probe": [(job.r0_mark("r0-1", DIGEST, 77, "0" * 64), 5)],
        }.items():
            with self.subTest(name):
                self.outer.r0 = r0
                self.make_configmap(R1_MAP)
                code, events = self.gate()
                self.assertEqual((code, [e["code"] for e in events if e.get("code")][-1]), (1, "r0_not_passed"), self.stdout)
                self.assertEqual((self.cli_calls(), [call for call in self.fake.calls if call[0] != "GET"]), ([], []))
                self.assertEqual((self.data(R1_MAP)["passed"], self.data(R1_MAP)["ended_by"]), ("false", "r0_not_passed"))
        for value in ("unset", ""):
            code, events = self.gate(RELAY_AGENT_JOB_R0_RUN_ID=value)
            self.assertEqual((code, events[-1]["code"]), (2, "r0_run_id_unset"))

    def test_the_gate_refuses_while_no_release_is_pinned(self):
        code, events = self.gate(config=self.config(**{f"relay__{key}": "" for key in ("probe_commit", "probe_path", "probe_sha256")}))
        self.assertEqual((code, events[-1]["code"]), (2, "probe_not_pinned"))
        self.assertEqual((self.cli_calls(), self.fake.calls), ([], []))

    def test_any_other_end_fails_the_gate(self):
        config = self.config(gate__r0_wait_seconds=30)  # a busy computer may need a second look at R0's verdict
        for number, code in enumerate((1, 2, 3, "failed", None)):
            with self.subTest(code):
                self.fake.gate_exit = code
                self.fake.gate_dirs.clear()
                self.make_configmap(R1_MAP)  # or a run that ends early would be judged by the record of the one before it
                self.assertEqual(self.gate(run_id=f"r1-{number}", config=config)[0], 1, self.stdout + self.stderr)
                self.assertIn("steps", self.data(R1_MAP), "no record: " + self.stdout + self.stderr)
                steps = self.steps()
                self.assertIn("network", steps, self.stdout + self.stderr)
                self.assertEqual((steps["network"]["ok"], steps["network"]["exit"]), (False, code), self.stdout + self.stderr)
                self.assertEqual(steps["network"]["asked"], ["network.hard-deny"], "the first request that did not hold")
                self.assertNotIn("outer", steps, "a VM whose network is not as it must be is only removed")

    def test_a_guest_that_takes_every_write_proves_nothing(self):
        self.fake.gate_blind = True
        code, events = self.gate()
        self.assertEqual((code, events[-1]["code"]), (1, "guest_write_proves_nothing"))
        self.assertEqual((self.data(R1_MAP)["passed"], self.data(R1_MAP)["ended_by"], self.left()),
                         ("false", "guest_write_proves_nothing", []))


class HostGuards(JobCase):
    """No Job starts a VM while the host's own guards are not seen to hold: the outer table, which is the only filter of
    this network, and the deadline stop, which is all that stops a VM when nobody watches it any more."""

    JOBS = (("build", "img-1"), ("probe", "r0-1"), ("gate-r1", "r1-1"))
    FAULTS = (  # the first three for every Job, and the others, which are read at the same place, for the build
        ("deadline_stop_does_not_run", lambda host: host.stop.update(last_run_timestamp_seconds=601)),
        ("deadline_stop_fails", lambda host: host.stop.update(run_ok=0)),
        ("outer_table_is_not_the_committed_one", lambda host: host.values.update(table_id=78)),
        ("deadline_stop_only_reports", lambda host: host.stop.update(dry_run=1)),
        ("deadline_stop_only_reports", lambda host: host.stop.update(guard_mode=1)),
        ("deadline_stop_not_read", lambda host: host.stop.pop("last_run_timestamp_seconds")),
        ("deadline_stop_not_read", lambda host: host.stop.clear()),
        ("outer_table_is_not_the_committed_one", lambda host: host.values.update(loaded=0)),
        ("outer_table_is_not_loaded_first_at_boot", lambda host: host.values.update(boot_order=0)),
        ("outer_not_read", lambda host: setattr(host, "silent", True)),
        ("outer_not_read", lambda host: setattr(host, "late", -30.0)),
    )

    def starts(self):
        """Every start of a VM: over the API, and what the gate's CLI made."""
        return [call for call in self.fake.calls if call[1].endswith("status/start")] + list(self.fake.gate_vms.iterdir())

    def setUp(self):
        super().setUp()
        self.fake.ping_failures = 0

    def test_each_job_refuses_to_start_a_vm_that_its_host_would_not_hold(self):
        for number, (said, change) in enumerate(self.FAULTS):
            kept = json.loads(json.dumps([self.outer.values, self.outer.stop, self.outer.silent, self.outer.late]))
            change(self.outer)
            for command, run in self.JOBS[:3 if number < 3 else 1]:
                with self.subTest(said, job=command):
                    self.make_configmap(IMAGE_MAP, PUBLISHED if command == "gate-r1" else None)
                    code, events = self.run_job(command, self.config(build__scheduled=True), run_id=run)
                    last = events[-1]
                    if command == "gate-r1":  # nobody runs it again by itself
                        self.assertEqual((code, last["code"], last["reason"]), (1, "host_guards_refused", said), self.stdout)
                        self.assertEqual((self.data(R1_MAP)["passed"], self.data(R1_MAP)["ended_by"]), ("false", "host_guards_refused"))
                        self.make_configmap(R1_MAP)
                    else:
                        event = "build_waiting" if command == "build" else "probe_waiting"
                        self.assertEqual((code, last), (0, {"event": event, "reason": said}), self.stdout)
            self.make_configmap(IMAGE_MAP)
            self.outer.values, self.outer.stop, self.outer.silent, self.outer.late = kept
        self.assertEqual(self.starts(), [])
        self.assertEqual((self.data(R0_MAP), self.word()), ({}, None), "no verdict and no attempt")
        self.assertEqual(self.run_job("build", self.config(build__scheduled=True))[0], 0, "the same VM, once they hold")

    def test_a_build_that_is_not_scheduled_fails(self):
        self.outer.stop["run_ok"] = 0
        code, events = self.run_job("build", self.config())
        self.assertEqual((code, events[-1]["code"], events[-1]["reason"]), (1, "host_guards_refused", "deadline_stop_fails"))
        self.assertEqual(self.starts(), [])

    def test_one_bad_run_of_the_timer_is_waited_out(self):
        """`run_ok` is 0 for a minute when a VM was destroyed between the timer's listing and its reading."""
        self.in_process()
        self.outer.stop["run_ok"] = 0
        watch = job.HeatWatch(self.config(outer__read_seconds=20), NODE, "gate-r1", "r1-1", TEST_MARKER, lambda: None, WATCH)
        say = job.emit
        with mock.patch.object(job, "emit", lambda event, **fields: (
                say(event, **fields), self.outer.stop.update(run_ok=1) if event == "waiting_for_the_hosts_guards" else None)):
            watch.may_start()
        self.assertEqual(self.said[-1]["event"], "heat_start_allowed")
        self.assertEqual([e for e in self.said if e["event"] == "waiting_for_the_hosts_guards"],
                         [{"event": "waiting_for_the_hosts_guards", "reason": "deadline_stop_fails"}])

    def test_the_step_that_starts_vms_by_itself_ends_when_the_guards_stay_away(self):
        self.in_process()
        watch = job.HeatWatch(self.config(), NODE, "gate-r1", "r1-1", TEST_MARKER, lambda: None, WATCH)
        self.outer.stop["run_ok"] = 0
        watch.look_as_before_a_start()  # one bad run ends nothing
        self.outer.stop["run_ok"] = 1
        watch.asked = None
        time.sleep(0.5)  # longer than read_seconds: the time counts from the reading that was bad again
        watch.look_as_before_a_start()
        self.outer.stop["run_ok"] = 0
        watch.asked = None
        watch.look_as_before_a_start()
        time.sleep(0.5)
        watch.asked = None
        with self.assertRaises(job.Failure) as caught:
            watch.look_as_before_a_start()
        self.assertEqual((caught.exception.code, caught.exception.detail), ("host_guards_refused", {"reason": "deadline_stop_fails"}))


class GateVolumes(unittest.TestCase):
    """The last step waits for the host's next count. Its clock is this test's: ten minutes pass at once."""

    GONE, WAIT, POLL = 1_800_000_000.0, 600, 15

    def volumes(self, *pulls):
        """`pulls`: (seconds after the last destroy, the count) of each run of the pull, in order; a count of None is a file without
        that line, and an entry (seconds, "silent") stands for a Prometheus without the series. -> (the step, seconds it took)."""
        now = [self.GONE]
        gate = job.Gate.__new__(job.Gate)
        gate.section, gate.poll, gate.steps = {"volumes_wait_seconds": self.WAIT}, self.POLL, []
        gate.outer = job.Outer(OnePacketForEachTarget.SETTINGS, NODE)

        def ask(query):
            self.assertEqual(query, DISKS_QUERY)
            seen = [pull for pull in pulls if self.GONE + pull[0] <= now[0]]
            return None if not seen else [] if seen[-1][1] == "silent" else disks_rows(self.GONE + seen[-1][0], seen[-1][1])

        clock = types.SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[0] - self.GONE,
                                      sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
        with mock.patch.object(job, "time", clock), mock.patch.object(gate.outer, "ask", ask), contextlib.redirect_stdout(io.StringIO()):
            ok = gate.volumes(self.GONE)
        self.assertEqual([step["step"] for step in gate.steps], ["volumes"])
        self.assertEqual(ok, gate.steps[0]["ok"])
        return {key: gate.steps[0][key] for key in ("ok", "code", "left") if key in gate.steps[0]}, now[0] - self.GONE

    def test_only_a_zero_that_was_counted_after_the_last_destroy_passes(self):
        whole = self.WAIT
        for name, pulls, said, seconds in (
                ("an old time with 0", [(-200, 0)], {"ok": False, "code": "no_count_since_the_last_destroy"}, whole),
                ("the second of the destroy itself", [(0, 0)], {"ok": False, "code": "no_count_since_the_last_destroy"}, whole),
                ("within what two clocks may differ", [(4, 0)], {"ok": False, "code": "no_count_since_the_last_destroy"}, whole),
                ("a new time with 0", [(-200, 0), (100, 0)], {"ok": True, "left": 0}, 105),
                ("a new time with 1", [(-200, 0), (100, 1), (200, 0)], {"ok": False, "left": 1}, 105),
                ("a new time with -1", [(-200, 0), (100, -1)], {"ok": False, "code": "disks_not_counted"}, whole),
                ("a new time without a count", [(100, None)], {"ok": False, "code": "no_count_of_the_host"}, whole),
                ("no answer", [], {"ok": False, "code": "no_count_of_the_host"}, whole)):
            with self.subTest(name):
                self.assertEqual(self.volumes(*pulls), (said, seconds))

    def test_the_answer_may_come_only_with_the_second_pull(self):
        for name, first in (("the first could not count", (90, -1)), ("the first wrote no count", (90, None)),
                            ("the first began before the destroy", (-1, 3)), ("nothing was there meanwhile", (90, "silent"))):
            with self.subTest(name):
                self.assertEqual(self.volumes(first, (451, 0)), ({"ok": True, "left": 0}, 465))
                self.assertEqual(self.volumes(first, (451, 2)), ({"ok": False, "left": 2}, 465))


class GateSweep(GateCase):
    """Nothing of the gate outlives it, and nothing else is touched."""

    def vm(self, vmid, site=GATE_SITE, status="running", **config):
        (self.fake.gate_vms / f"{vmid}.json").write_text(json.dumps({
            "status": status, "until": time.time() + 60, "config": {"description": json.dumps({"owner": {"siteId": site}}), **config}}))

    def test_what_a_run_that_was_cut_off_left_is_removed_first(self):
        self.vm(990088, protection=1)
        self.vm(990094, status="stopped")
        code, events = self.gate("read-fails")
        self.assertEqual((code, events[-1]["event"], self.left()), (1, "gate_done", []))
        self.assertTrue(self.steps()["nothing_left"]["ok"], "that was not this run's")
        self.assertEqual([(method, end) for method, end, _ in self.fake.changes(990088)],
                         [("POST", "status/shutdown"), ("PUT", "config"), ("DELETE", "")])
        self.assertEqual(self.fake.changes(990088)[-1][2], {"purge": "0", "destroy-unreferenced-disks": "0"})

    def test_what_a_command_leaves_is_removed_and_fails_the_gate(self):
        for faults, failed in (("drop-leaves", ["nothing_left"]), ("destroy-fails", ["destroy", "nothing_left"])):
            with self.subTest(faults):
                self.assertEqual(self.gate(faults, run_id="r1-" + faults)[0], 1)
                self.assertEqual([name for name, step in self.steps().items() if not step["ok"]], failed)
                self.assertEqual(self.left(), [])

    def test_a_vm_that_is_not_the_gates_is_never_touched_and_ends_the_gate(self):
        for vmid, site, config in ((990090, "6d000000-0000-4000-8000-000000000002", {}), (990090, GATE_SITE, {"template": 1})):
            with self.subTest(config=config, site=site):
                self.vm(vmid, site, **config)
                self.make_configmap(R1_MAP)
                code, events = self.gate()
                self.assertEqual((code, events[-1]["code"]), (1, "unexpected_vm_in_band"))
                self.assertEqual((self.fake.changes(), self.left(), self.cli_calls()), ([], [str(vmid)], []))
        self.vm(990090)
        (self.fake.gate_vms / "990090.json").unlink()
        # One of an agent, outside the gate's part of the band, is no business of it.
        self.make_configmap(R1_MAP)
        self.fake.agent_members = [{"vmid": 990060, "type": "qemu", "node": NODE}]
        self.assertEqual(self.gate("read-fails")[1][-1]["event"], "gate_done")
        self.assertFalse([path for _, path in self.fake.calls if "/990060/" in path])

    def test_a_pod_that_is_ended_removes_its_vm_at_once(self):
        config = self.config(gate__deadline_seconds=60)
        child = self.spawn("gate-r1", config, run_id="r1-1", RELAY_AGENT_JOB_R0_RUN_ID="r0-1")
        self.until(lambda: (self.fake.load(CREATED) or {}).get("status") == "running", "the VM does not run")
        said = [json.loads(line) for line in self.ended(child, 60).splitlines()]
        self.assertEqual((child.returncode, said[-1]["code"], self.left()), (1, "terminated", []))
        self.assertEqual((self.data(R1_MAP)["passed"], self.data(R1_MAP)["ended_by"]), ("false", "terminated"), "a cut-off gate is over")

    def test_a_clone_that_ends_after_its_command_was_cut_is_waited_for(self):
        self.in_process()
        config = self.config()
        cli = job.Cli(["relay-vm-provider-cli"], "none", str(self.test_token_file))
        gate = job.Gate(config, "r1-1", {"origin": self.cli_config["proxmox"]["origin"], "node": NODE}, cli, self.cli_config,
                        TEST_MARKER, None, "")
        self.assertEqual(gate.sweep(), 0)
        cli.cut_at = time.monotonic() + 0.3
        threading.Timer(0.2, lambda: self.vm(990086, status="stopped")).start()
        self.assertEqual((gate.sweep(), self.left()), (1, []))

    def test_a_vm_that_is_locked_or_an_api_that_is_away_is_asked_again(self):
        self.vm(990088, status="stopped")
        self.fake.hiccups = [["DELETE", "/990088", "", 2, 500], ["GET", "/config", "", 1, 0]]
        self.gate("read-fails")
        self.assertEqual(self.left(), [])


class Notice(unittest.TestCase):
    """In-process, with the two outward calls replaced: no cluster is reached. The stand-in Prometheus fires the
    alert HostNetworkChange exactly while the notice's ConfigMap carries the label the rule reads."""

    def setUp(self):
        self.stored = {}
        self.labels = {}
        self.firing = True    # False: the alert never gets from the label to Prometheus
        self.queries = []
        self.events = []
        self.reported = None  # the approval report, as last written
        self.plans = {}       # name -> the readable plan ConfigMap the controller stored
        self.unreadable = set()  # the Terraform objects whose reading fails: no right, no API, no such kind
        self.terraform = {"relay-agent-sdn": {"status": {"plan": {"pending": "plan-main-0123abc"}}},
                          "relay-agent-pool": {"status": {"plan": {"pending": "plan-main-0456def"}}},
                          "relay-agent-template": {"status": {}}}
        self.config = {
            "version": 1, "kubernetes": {"namespace": "relay-agent-vm"}, "build": {"template_name_prefix": "relay-agent-vm"},
            "notice": {
                "terraform": [
                    {"namespace": "relay-agent-sdn", "name": "relay-agent-sdn", "network_change": True},
                    {"namespace": "relay-agent-vm", "name": "relay-agent-template", "network_change": False},
                    {"namespace": "relay-agent-vm", "name": "relay-agent-pool", "network_change": False},
                ],
                "prometheus_url": "http://prometheus.monitoring.svc:9090", "guard_query": "sample_guard_ready",
                "applied_query": "sample_applied",
                "notice_minutes": 10, "configmap": "relay-agent-change-notice", "guard_hosts_expected": 3,
                "report_configmap": "relay-agent-approval-report", "report_namespace": "relay-agent-release",
            },
        }
        self.guards = ["1", "1", "1"]  # one sample per Proxmox host
        self.config["notice"]["image_configmap"] = IMAGE_MAP
        self.image, self.published = {}, {}  # what the image build wrote into its ConfigMap: the labels, and the data
        self.next_build = None  # both of a build that ends right after the next read of them
        self.answer = None  # instead of both: what kubectl answers to these arguments when that ConfigMap is read
        self.applied = []  # the host that writes the build seed has applied no release

        def kubectl(args, stdin=None, timeout=120):
            if "replace" in args:
                document = json.loads(stdin)
                self.assertEqual(args[args.index("--namespace") + 1], document["metadata"]["namespace"])
                if document["metadata"]["name"] == "relay-agent-approval-report":
                    self.assertEqual(document["metadata"]["namespace"], "relay-agent-release")
                    self.reported = json.loads(document["data"]["approvals.json"])
                else:
                    self.stored, self.labels = document["data"], dict(document["metadata"]["labels"])
                    self.assertEqual(self.labels.pop("app.kubernetes.io/part-of"), "relay-agent-jobs")
                return 0, b""
            if IMAGE_MAP in args:
                if self.answer:
                    return self.answer(args)
                if self.published is None:
                    return 1, b""
                read = json.dumps({"metadata": {"labels": self.image}, "data": self.published}).encode()
                if self.next_build:
                    (self.image, self.published), self.next_build = self.next_build, None
                return 0, read
            if args[-3].startswith("tfplan-default-"):
                plan = self.plans.get(args[-3][len("tfplan-default-"):])
                return (1, b"") if plan is None else (0, json.dumps(plan).encode())
            if "terraforms.infra.contrib.fluxcd.io" in args:
                name = args[args.index("get") + 2]
                if name in self.unreadable or name not in self.terraform and "--ignore-not-found" not in args:
                    return 1, b""
                return 0, json.dumps(self.terraform[name]).encode() if name in self.terraform else b""
            return 0, json.dumps({"data": self.stored}).encode()

        def http_json(url, timeout=30.0):
            address, _, query = url.partition("?query=")
            self.assertEqual(address, "http://prometheus.monitoring.svc:9090/api/v1/query")
            query = urllib.parse.unquote_plus(query)
            if query == "sample_guard_ready":
                return 200, json.dumps({"data": {"result": [{"value": [0, v]} for v in self.guards]}}).encode()
            if query == "sample_applied":
                return 200, json.dumps({"data": {"result": self.applied}}).encode()
            self.queries.append(query)
            name, _, labels = query.partition("{")
            labels = dict(re.findall(r'(\w+)="([^"]*)"', labels))
            self.assertEqual((name, labels.pop("change_id")),
                             ("ALERTS", [e["change_id"] for e in json.loads(self.stored["notices"]).values()][0]))
            self.assertEqual(labels, {"alertname": "HostNetworkChange", "alertstate": "firing", "phase": "before", "tier": "api"})
            fires = self.firing and job.CHANGE_BEFORE in self.labels
            return 200, json.dumps({"data": {"result": [{"value": [0, "1"]}] if fires else []}}).encode()

        for name, fake in (("kubectl", kubectl), ("http_json", http_json),
                           ("emit", lambda event, **fields: self.events.append((event, fields)))):
            patcher = mock.patch.object(job, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def later(self, minutes):
        """Every moment the books hold, that many minutes earlier."""
        for book in ("notices", "refusals", "ended"):
            def back(match):
                then = datetime.datetime.strptime(match.group(0), job.STAMP) - datetime.timedelta(minutes=minutes)
                return then.strftime(job.STAMP)
            self.stored[book] = re.sub(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", back, self.stored[book])

    def notices(self):
        return list(json.loads(self.stored["notices"]).values())

    def announce(self):
        """The two runs of a notice that is heard: one raises it, the next one sees it fire."""
        self.assertEqual(job.notice(self.config), 0)
        self.assertEqual(job.notice(self.config), 0)
        (entry,) = self.notices()
        return entry

    def test_the_first_run_raises_the_alert_and_the_ten_minutes_begin_when_it_fires(self):
        self.assertEqual(job.notice(self.config), 0)
        (entry,) = self.notices()
        self.assertEqual(list(json.loads(self.stored["notices"])),
                         [f"relay-agent-sdn/relay-agent-sdn/plan-main-0123abc/{job.spec_digest({})}"])
        self.assertEqual(self.labels, {job.CHANGE_BEFORE: entry["change_id"]})
        self.assertEqual(self.queries, [], "it cannot fire yet")
        self.assertNotIn("earliest_apply", entry)
        (sdn,) = [row for row in self.reported["plans"] if row["name"] == "relay-agent-sdn"]
        self.assertIsNone(sdn["earliest_apply"], "so no approval is offered")
        # The next run, five minutes later, sees the alert.
        start = datetime.datetime.now(datetime.timezone.utc)
        self.assertEqual(job.notice(self.config), 0)
        (entry,) = self.notices()
        earliest = datetime.datetime.strptime(entry["earliest_apply"], job.STAMP).replace(tzinfo=datetime.timezone.utc)
        self.assertGreaterEqual(earliest - start, datetime.timedelta(minutes=11, seconds=59))
        self.assertLessEqual(earliest - start, datetime.timedelta(minutes=13))
        self.assertGreaterEqual(job.DELIVERY_SECONDS, 60)
        self.assertEqual(entry["guard_ready_hosts"], "3 of 3")
        self.assertEqual(json.loads(self.stored["refusals"]), {})
        # Announced once: later runs change nothing.
        stored = dict(self.stored)
        self.assertEqual(job.notice(self.config), 0)
        self.assertEqual((self.stored, len(self.queries)), (stored, 1))

    def test_the_report_names_the_built_image_and_a_broken_record_holds_no_plan_back(self):
        self.assertEqual(job.notice(self.config), 0)
        self.assertIsNone(self.reported["built_image"], "nothing is built yet")
        image = {"template_name": TEMPLATE_NAME, "image_digest": "c" * 64, "relay_commit": "b" * 40}  # the name as the build makes it
        good = {**image, "template_vmid": "9000", "source_commit": "a" * 40, "build_result": "{}"}
        release = {job.IMAGE_RELEASE: "sample-host-3"}
        template = {job.IMAGE_STATE: "template", **release}
        for state, record in itertools.product(job.IMAGE_STATES, (good, {})):  # the last image stays there while another one is built
            if state == "template" and not record:
                continue  # a build writes that state and the image in one: below, among the broken ones
            with self.subTest(state=state, record=record):
                self.image, self.published = {**template, job.IMAGE_STATE: state}, record
                self.assertEqual(job.notice(self.config), 0)
                self.assertEqual((self.reported["image"]["state"], self.reported["built_image"]), (state, image if record else None))
        stem, digits = TEMPLATE_NAME[:-12], TEMPLATE_NAME[-12:]
        names = ("a b", "PVEAPIToken", stem[:-1], stem + digits[1:], stem + digits + "0", stem + "ABCDEF012345", "x" + TEMPLATE_NAME,
                 "other-vm-" + digits)
        for record, labels, key in (
                ({**good, "image_digest": "sha256:" + "c" * 64}, template, "image_digest"),
                ({k: v for k, v in good.items() if k != "relay_commit"}, template, "relay_commit"), (None, template, None),
                *(({**good, "template_name": name}, template, "template_name") for name in names),
                *(({**good, key: value + "\n"}, template, key) for key, value in image.items()),
                *((good, {**release, job.IMAGE_STATE: state}, job.IMAGE_STATE) for state in ("bogus", "Template", "none", "")),
                (good, release, job.IMAGE_STATE), (good, {}, job.IMAGE_STATE), ({}, {job.IMAGE_STATE: "bogus"}, job.IMAGE_STATE),
                ({}, template, job.IMAGE_STATE), ({"template_vmid": "9000", "build_result": "{}"}, template, job.IMAGE_STATE)):
            with self.subTest(record=record, labels=labels):
                self.published, self.image, self.reported = record, labels, None
                with self.assertRaises(job.Failure) as caught:
                    job.notice(self.config)
                self.assertEqual((caught.exception.code, caught.exception.detail.get("key")),
                                 ("image_record_invalid" if key else "configmap_read_failed", key))
                self.assertIsNotNone(self.reported, "the plans wait for this report")
                self.assertEqual((self.reported["built_image"], len(self.reported["plans"])), (None, 2))
                self.assertEqual(set(self.reported["image"].values()), {None}, "no state without a name: that is a cluster without an image")

    def test_whatever_the_record_of_the_image_is_the_plans_are_reported(self):
        """The answers of kubectl themselves, as they come and as they never should. Each is either no image yet, or a red run."""
        image = {"template_name": TEMPLATE_NAME, "image_digest": "c" * 64, "relay_commit": "b" * 40}
        made = {"name": IMAGE_MAP, "labels": {"app.kubernetes.io/part-of": "relay-agent-jobs"}}  # by Flux, before the first build
        template = {**made, "labels": {**made["labels"], job.IMAGE_STATE: "template"}}
        for state in (None, "building", "failed"):
            labels = {**made["labels"], **({job.IMAGE_STATE: state} if state else {})}
            for document in ({"metadata": {**made, "labels": labels}}, {"metadata": {**made, "labels": labels}, "data": None}):
                with self.subTest(document=document):
                    self.answer = lambda args, text=json.dumps(document): (0, text.encode())
                    self.assertEqual(job.notice(self.config), 0)
                    self.assertEqual((self.reported["image"]["state"], self.reported["built_image"]), (state or "none", None))
        documents = [({"data": image}, "metadata"), ({"metadata": None, "data": image}, "metadata"), ({}, "metadata"),
                     ({"metadata": {"name": IMAGE_MAP}, "data": image}, job.IMAGE_STATE),
                     ({"metadata": template}, job.IMAGE_STATE), ({"metadata": template, "data": None}, job.IMAGE_STATE),
                     *(({"metadata": {**made, "labels": labels}, "data": image}, "metadata") for labels in ("template", [job.IMAGE_STATE], 7)),
                     *(({"metadata": {**made, "labels": {job.IMAGE_STATE: state}}, "data": image}, job.IMAGE_STATE)
                       for state in (["template"], {"template": "template"}, 7, True)),
                     *(({"metadata": template, "data": {**image, key: value}}, key)
                       for key, value in itertools.product(image, (None, "", 7, True, ["x"], {"x": "y"}))),
                     *((document, None) for document in ([], "x", {"metadata": ["x"], "data": image}, {"metadata": template, "data": ["x"]}))]
        answers = [(json.dumps(document), lambda args, text=json.dumps(document): (0, text.encode()),
                    ("image_record_invalid" if key else "configmap_read_failed", key)) for document, key in documents]

        def cut(args):
            raise job.Failure("kubectl_failed", verb="--namespace")  # as `kubectl` ends after its seconds

        unread = ("configmap_read_failed", None)
        answers += [("no JSON", lambda args: (0, b"{"), unread), ("nothing", lambda args: (0, b""), unread),
                    # kubectl tells an object that is not there from every other error when it is asked to ignore that one, and only then.
                    ("404", lambda args: (0 if "--ignore-not-found" in args else 1, b""), unread), ("403", lambda args: (1, b""), unread),
                    ("cut off", cut, ("kubectl_failed", None))]
        for what, self.answer, wanted in answers:
            with self.subTest(what):
                self.reported = None
                with self.assertRaises(job.Failure) as caught:
                    job.notice(self.config)
                self.assertEqual((caught.exception.code, caught.exception.detail.get("key")), wanted)
                self.assertIsNotNone(self.reported, "the plans wait for this report")
                self.assertEqual((self.reported["built_image"], len(self.reported["plans"]), set(self.reported["image"].values())),
                                 (None, 2, {None}), "the state is not known: `none` would say that there is no image")

    def test_every_state_that_a_build_writes_is_one_that_the_notice_takes(self):
        calls = [(node.func.id, node.args) for node in ast.walk(ast.parse(SCRIPT.read_text(encoding="utf-8")))
                 if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)]
        at = {"image_labels": 0, "say_image": 2}  # where each has the state
        written = {ast.unparse(args[at[name]]) for name, args in calls if name in at} - {"state"}  # which is what `say_image` was given
        self.assertEqual({getattr(job, name, name) for name in written}, set(job.IMAGE_STATES))

    def test_a_build_that_ends_while_the_notice_runs_does_not_mix_two_templates(self):
        """The name of the template that is gone, with the state and the days of the next one, would pass for one that stands."""
        def template(letter, state, day):
            return ({job.IMAGE_STATE: state, job.IMAGE_RELEASE: "sample-host-3", job.IMAGE_UBUNTU: "2026-12-13", job.IMAGE_PACKAGES: day},
                    {"template_name": f"relay-agent-vm-{letter * 12}", "image_digest": letter * 64, "relay_commit": "b" * 40})

        before, after = ("a", "building", "2026-12-20"), ("c", "template", "2026-12-30")
        (self.image, self.published), self.next_build = template(*before), template(*after)
        for letter, state, day in (before, after):
            self.assertEqual(job.notice(self.config), 0)
            self.assertEqual([self.reported["built_image"]["image_digest"], *(self.reported["image"][key] for key in ("state", "packages"))],
                             [letter * 64, state, day])

    def test_an_alert_that_does_not_fire_opens_nothing_and_fails_the_run(self):
        self.firing = False
        self.assertEqual(job.notice(self.config), 0)
        (first,) = self.notices()
        self.labels = {}  # somebody took the label away: it is written again
        self.assertEqual(job.notice(self.config), 0, "not yet: Prometheus needs a minute")
        self.assertEqual(self.labels, {job.CHANGE_BEFORE: first["change_id"]})
        self.later(job.UNHEARD_MINUTES)
        with self.assertRaises(job.Failure) as caught:
            job.notice(self.config)
        self.assertEqual((caught.exception.code, caught.exception.detail["change_id"]), ("notice_unheard", first["change_id"]))
        (entry,) = self.notices()
        self.assertNotIn("earliest_apply", entry)
        self.assertIsNone([r for r in self.reported["plans"] if r["name"] == "relay-agent-sdn"][0]["earliest_apply"])
        # ... and it goes on by itself when the alert arrives.
        self.firing = True
        self.assertEqual(job.notice(self.config), 0)
        self.assertIn("earliest_apply", self.notices()[0])

    def test_the_report_after_the_change_carries_the_same_id_for_half_an_hour(self):
        change_id = self.announce()["change_id"]
        self.terraform["relay-agent-sdn"]["status"] = {}  # approved and applied: no plan waits
        self.assertEqual(job.notice(self.config), 0)
        self.assertEqual(self.labels, {job.CHANGE_AFTER: change_id})
        self.assertEqual(self.notices(), [])
        self.later(job.AFTER_MINUTES - 1)
        self.assertEqual(job.notice(self.config), 0)
        self.assertEqual(self.labels, {job.CHANGE_AFTER: change_id})
        self.later(1)
        self.assertEqual(job.notice(self.config), 0)
        self.assertEqual((self.labels, json.loads(self.stored["ended"])), ({}, {}))

    def test_a_change_id_is_a_label_value_and_names_one_change(self):
        now = datetime.datetime(2026, 12, 26, 1, 0, tzinfo=datetime.timezone.utc)
        self.assertEqual(job.change_id_of("plan-main-0123456789", now), "sdn-plan-main-0123456789-20261226T0100Z")
        for plan in ("p", "plan-main-" + "a" * 118, "a" * 39 + "." * 60, "x" * 40):
            self.assertRegex(job.change_id_of(plan, now), r"^(?=.{1,63}$)[A-Za-z0-9]([-A-Za-z0-9_.]*[A-Za-z0-9])?$")

    def test_two_objects_that_change_the_network_are_refused(self):
        self.config["notice"]["terraform"][1]["network_change"] = True
        with self.assertRaises(job.Refusal):
            job.notice(self.config)

    def test_a_host_that_is_not_ready_or_does_not_report_is_a_refusal_not_a_count(self):
        for guards, reason in ((["1", "1", "0"], "guard_not_ready"), (["1", "1"], "guard_hosts_not_reporting"),
                               ([], "guard_hosts_not_reporting"), (["1", "1", "1", "1"], "guard_hosts_not_reporting")):
            with self.subTest(guards=guards):
                self.guards, self.stored, self.labels = guards, {}, {}
                with self.assertRaises(job.Failure) as caught:
                    job.notice(self.config)
                self.assertEqual((caught.exception.code, caught.exception.detail["reason"]), ("notice_refused", reason))
                self.assertEqual(self.labels, {}, "no notice, so the ten minutes never start")
                self.assertEqual(json.loads(self.stored["notices"]), {})
                (entry,) = json.loads(self.stored["refusals"]).values()
                self.assertEqual((entry["reason"], entry["guard_hosts_expected"]), (reason, 3))
                self.assertNotIn("earliest_apply", entry)
        # ... and once every host reports ready, the same plan is announced and the refusal is gone.
        self.guards = ["1", "1", "1"]
        self.assertEqual(job.notice(self.config), 0)
        self.assertEqual(json.loads(self.stored["refusals"]), {})
        # A host that drops out between the two runs: the notice is not completed, whatever fires.
        self.guards = ["1", "1"]
        with self.assertRaises(job.Failure):
            job.notice(self.config)
        self.assertNotIn("earliest_apply", self.notices()[0])
        self.guards = ["1", "1", "1"]
        self.assertEqual(job.notice(self.config), 0)
        self.assertIn("earliest_apply", self.notices()[0])
        self.assertEqual(json.loads(self.stored["refusals"]), {})

    def test_a_prometheus_that_does_not_answer_is_a_refusal(self):
        def broken(url, timeout=30.0):
            raise job.Failure("transport")

        for answer in (broken, lambda url, timeout=30.0: (503, b""), lambda url, timeout=30.0: (200, b"{}")):
            with mock.patch.object(job, "http_json", answer), self.assertRaises(job.Failure) as caught:
                job.notice(self.config)
            self.assertEqual(caught.exception.detail["reason"], "guard_reading_failed")
            self.assertEqual(self.labels, {})

    def test_a_plan_of_another_spec_at_the_same_pin_is_announced_again(self):
        # With a pinned source the plan id is the same for every plan of one pin.
        self.terraform["relay-agent-sdn"]["spec"] = {"approvePlan": "", "vars": [{"name": "apply_nodes", "value": []}]}
        first = self.announce()
        self.terraform["relay-agent-sdn"]["spec"]["approvePlan"] = "plan-main-0123abc"
        job.notice(self.config)
        self.assertEqual(self.notices(), [first], "the approval itself is not a new plan")
        self.terraform["relay-agent-sdn"]["spec"]["vars"][0]["value"] = ["node-a"]
        job.notice(self.config)
        (entry,) = self.notices()  # the replaced plan's notice is dropped
        self.assertNotIn("earliest_apply", entry, "the new one waits for its own alert")
        self.assertEqual(set(self.labels), {job.CHANGE_BEFORE, job.CHANGE_AFTER})

    def test_an_approval_left_in_place_after_the_apply_is_recorded(self):
        self.terraform["relay-agent-pool"] = {"spec": {"approvePlan": "plan-main-0456def"}, "status": {}}
        self.terraform["relay-agent-sdn"]["status"] = {}
        self.assertEqual(job.notice(self.config), 0)
        self.assertEqual(json.loads(self.stored["approvals_to_clear"]), ["relay-agent-vm/relay-agent-pool"])
        self.terraform["relay-agent-pool"]["spec"]["approvePlan"] = ""
        self.assertEqual(job.notice(self.config), 0)
        self.assertEqual(json.loads(self.stored["approvals_to_clear"]), [])

    def test_the_expected_host_count_is_required(self):
        del self.config["notice"]["guard_hosts_expected"]
        with self.assertRaises(job.Refusal):
            job.notice(self.config)

    def test_a_new_plan_is_announced_again_and_an_applied_one_is_dropped(self):
        first = self.announce()
        self.terraform["relay-agent-sdn"]["status"]["plan"]["pending"] = "plan-main-0789aaa"
        job.notice(self.config)
        (entry,) = self.notices()
        self.assertNotIn("earliest_apply", entry)
        self.assertEqual(self.labels, {job.CHANGE_BEFORE: entry["change_id"], job.CHANGE_AFTER: first["change_id"]})
        self.assertNotEqual(entry["change_id"], first["change_id"])
        self.terraform["relay-agent-sdn"]["status"] = {}
        job.notice(self.config)
        self.assertEqual(json.loads(self.stored["notices"]), {})

    def test_a_plan_that_changes_no_network_sends_nothing(self):
        self.terraform["relay-agent-sdn"]["status"] = {}
        self.assertEqual(job.notice(self.config), 0)
        self.assertEqual((self.stored, self.labels), ({}, {}))

    def test_the_report_carries_every_waiting_plan_with_its_text_and_what_the_books_say(self):
        spec = {"approvePlan": "", "vars": []}
        self.terraform["relay-agent-pool"] = {
            "metadata": {"generation": 4, "annotations": {job.SPEC_ANNOTATION: "a" * 64}}, "spec": spec,
            "status": {"plan": {"pending": "plan-main-0456def"}, "lastPlannedGeneration": 4}}
        self.plans["relay-agent-pool"] = {"metadata": {"annotations": {"savedPlan": "plan-main-0456def"}},
                                          "data": {"tfplan": "one to add"}}
        self.announce()
        rows = {row["name"]: row for row in self.reported["plans"]}
        self.assertEqual(sorted(rows), ["relay-agent-pool", "relay-agent-sdn"])
        self.assertEqual(rows["relay-agent-pool"], {
            "namespace": "relay-agent-vm", "name": "relay-agent-pool", "plan": "plan-main-0456def", "spec_sha256": "a" * 64,
            "current": True, "network_change": False, "text": "one to add", "text_missing": None, "earliest_apply": None,
            "guard_ready_hosts": None, "refusal": None})
        sdn = rows["relay-agent-sdn"]
        self.assertEqual((sdn["text"], sdn["text_missing"], sdn["current"]), (None, "no_readable_plan", False))
        self.assertEqual(sdn["earliest_apply"], list(json.loads(self.stored["notices"]).values())[0]["earliest_apply"])
        self.assertEqual((self.reported["version"], self.reported["guard_refusal"], self.reported["approvals_to_clear"]),
                         (1, None, []))
        # The object changed after the plan was made.
        self.terraform["relay-agent-pool"]["metadata"]["generation"] = 5
        job.notice(self.config)
        self.assertIs({row["name"]: row for row in self.reported["plans"]}["relay-agent-pool"]["current"], False)

    def test_a_text_that_is_not_that_plans_whole_text_is_never_reported(self):
        good = {"metadata": {"annotations": {"savedPlan": "plan-main-0456def"}}, "data": {"tfplan": "one to add"}}
        for change, reason in ((lambda p: p["metadata"]["annotations"].update(savedPlan="plan-main-0000000"),
                                "readable_plan_is_another_plan"),
                               (lambda p: p.update(data={}), "readable_plan_empty"),
                               (lambda p: p["data"].update(tfplan="x" * (job.MAX_PLAN_TEXT + 1)), "readable_plan_too_long")):
            plan = json.loads(json.dumps(good))
            change(plan)
            self.plans["relay-agent-pool"] = plan
            job.notice(self.config)
            row = {row["name"]: row for row in self.reported["plans"]}["relay-agent-pool"]
            self.assertEqual((row["text"], row["text_missing"]), (None, reason))

    def test_the_report_is_written_when_the_notice_is_refused_or_not_heard(self):
        self.guards = ["1", "1", "0"]
        with self.assertRaises(job.Failure):
            job.notice(self.config)
        (sdn,) = [row for row in self.reported["plans"] if row["name"] == "relay-agent-sdn"]
        self.assertEqual((self.reported["guard_refusal"], sdn["refusal"], sdn["earliest_apply"]),
                         ("guard_not_ready", "guard_not_ready", None))
        self.guards, self.firing = ["1", "1", "1"], False
        self.assertEqual(job.notice(self.config), 0)
        self.later(job.UNHEARD_MINUTES)
        self.reported = None
        with self.assertRaises(job.Failure):
            job.notice(self.config)
        self.assertIsNotNone(self.reported)
        # A host that stops reporting after the notice holds the approval back, although the notice stands.
        self.firing = True
        self.assertEqual(job.notice(self.config), 0)
        self.guards = ["1", "1"]
        self.assertEqual(job.notice(self.config), 0)
        self.assertEqual(self.reported["guard_refusal"], "guard_hosts_not_reporting")

    def test_the_report_says_what_the_image_is_and_which_release_the_host_applied(self):
        """The first is what the labels of the image's ConfigMap say. The release comes from Prometheus: this Job reaches no host."""
        keys = ("state", "release", "ubuntu", "packages", "applied_sequence")

        def said():
            job.notice(self.config)
            return tuple(self.reported["image"][key] for key in keys)

        self.assertEqual(said(), ("none", None, None, None, None))
        self.image.update({job.IMAGE_STATE: "failed", job.IMAGE_RELEASE: "sample-host-3"})
        self.applied = [{"metric": {}, "value": [0, "4"]}]
        self.assertEqual(said(), ("failed", "sample-host-3", None, None, 4))
        self.image[job.IMAGE_UBUNTU] = "2026-12-13"
        self.assertEqual(said(), ("failed", "sample-host-3", "2026-12-13", None, 4))
        self.image[job.IMAGE_PACKAGES] = "none"
        self.assertEqual(said(), ("failed", "sample-host-3", "2026-12-13", "none", 4))
        # What cannot be read is said to be unknown, never taken for "nothing is there".
        for applied in ([], self.applied * 2, [{"value": [0, "NaN"]}], None, [{"value": [0, "0"]}]):
            self.applied = applied
            self.assertEqual(said(), ("failed", "sample-host-3", "2026-12-13", "none", None), applied)
        self.published = None
        with self.assertRaises(job.Failure):
            job.notice(self.config)
        self.assertEqual(self.reported["image"], dict.fromkeys(keys))
        self.assertEqual((job.IMAGE_STATE, job.IMAGE_RELEASE, job.IMAGE_UBUNTU, job.IMAGE_PACKAGES),
                         ("relay-agent-jobs/image-state", "relay-agent-jobs/image-release", "relay-agent-jobs/image-ubuntu",
                          "relay-agent-jobs/image-packages"))

    def test_an_object_that_is_not_there_has_no_plan_yet(self):
        """The VM objects are made only after the SDN is applied, and the SDN is applied only after its notice. At a
        teardown they are gone before it."""
        template, pool = self.terraform.pop("relay-agent-template"), self.terraform.pop("relay-agent-pool")
        entry = self.announce()
        self.assertIn("earliest_apply", entry)
        (row,) = self.reported["plans"]
        self.assertEqual((row["name"], row["earliest_apply"]), ("relay-agent-sdn", entry["earliest_apply"]))
        # Two of the three, then none at all: the change that was announced has ended, and the report is still written.
        self.terraform.update({"relay-agent-template": template})
        self.assertEqual(job.notice(self.config), 0)
        self.assertEqual([row["name"] for row in self.reported["plans"]], ["relay-agent-sdn"])
        self.terraform.clear()
        self.reported = None
        self.assertEqual(job.notice(self.config), 0)
        self.assertEqual((self.reported["plans"], self.reported["approvals_to_clear"]), ([], []))
        self.assertEqual(self.labels, {job.CHANGE_AFTER: entry["change_id"]})
        # A destroy plan of the pool while the SDN object is there too, and then without it.
        self.terraform.update({"relay-agent-pool": pool})
        self.assertEqual(job.notice(self.config), 0)
        self.assertEqual([row["name"] for row in self.reported["plans"]], ["relay-agent-pool"])

    def test_a_reading_that_fails_for_another_reason_fails_the_run(self):
        for gone in ([], ["relay-agent-template", "relay-agent-pool"]):
            for name in gone:
                self.terraform.pop(name)
            for name in ("relay-agent-sdn", "relay-agent-template", "relay-agent-pool"):
                self.unreadable = {name}
                with self.subTest(gone=gone, name=name), self.assertRaises(job.Failure) as caught:
                    job.notice(self.config)
                self.assertEqual((caught.exception.code, caught.exception.detail), ("terraform_read_failed", {"name": name}))
                self.assertIsNone(self.reported, "nothing is said about what could not be read")

    def test_a_plan_text_that_holds_a_credential_is_withheld_whole(self):
        for secret in (*OPENBAO_TOKENS, "-----BEGIN EC PRIVATE KEY-----", "a@pve!b=0f8fad5b-d9cb-469f-a165-70867728950e"):
            for before in ("token = ", *self.WRITTEN):
                with self.subTest(secret[:12], before=before):
                    row = self.pool_row(before + secret)
                    self.assertNotIn(secret, json.dumps(self.reported))
                    self.assertEqual(row["text_missing"], "readable_plan_holds_a_credential")

    def test_a_plan_text_with_ordinary_names_is_shown(self):
        """A plan whose text is withheld cannot be approved, so a name that only looks like the beginning of a token is none."""
        for name in ("node-b.relay-agent-control-plane.sample", "/etc/systemd/system/s.relay-agent-vm-deadline-stop.timer",
                     "module.r.proxmox_virtual_environment_vm", "logs.kubernetes.io/collector", "sample-r.x86_64-linux-gnu-2_41",
                     "s.relay-agent-vm-deadline-stop.timer", "controllers.HelmReleaseReconciliationFailed"):
            for before in ("  + name = ", *self.WRITTEN):
                with self.subTest(name, before=before):
                    row = self.pool_row(before + name)
                    self.assertEqual((row["text"], row["text_missing"]), (before + name, None))

    # The beginning of a value in JSON: its line break or tab is two characters, and the letter stands right before the next word.
    WRITTEN = (r'  + value = "one\n', r'  + value = "one\r', r'  + value = "one\t')

    def pool_row(self, text):
        """What the report says of the pool's plan with this text."""
        self.plans["relay-agent-pool"] = {"metadata": {"annotations": {"savedPlan": "plan-main-0456def"}}, "data": {"tfplan": text}}
        job.notice(self.config)
        return {row["name"]: row for row in self.reported["plans"]}["relay-agent-pool"]


class DeadlineStopSeries(unittest.TestCase):
    """The driver, the timer that writes and the alert that a person gets mean the same series and the same ten minutes."""

    def test_the_series_and_the_limit_are_those_of_the_timer_and_the_alert(self):
        rules = yaml.safe_load((ROOT / "kubernetes/apps/infrastructure/monitoring/relay-agent-vm-guard-rules.yaml").read_text(
            encoding="utf-8"))
        alerts = {rule["alert"]: rule for group in rules["spec"]["groups"] for rule in group["rules"]}
        name = re.escape(job.DEADLINE_STOP + "last_run_timestamp_seconds")
        silent = alerts["RelayAgentVmDeadlineStopNotRunning"]  # so many seconds without a run, for so many minutes
        limit = re.search(rf"\(time\(\) - last_over_time\({name}\{{job=\"proxmox-node\"\}}\[5m\]\) < (\d+)\)", silent["expr"])
        self.assertEqual(int(limit[1]) + 60 * int(silent["for"].removesuffix("m")), job.DEADLINE_STOP_SECONDS)
        script = (ROOT / "ansible/roles/relay_agent_vm_deadline_stop/files/relay-agent-vm-deadline-stop.py").read_text(encoding="utf-8")
        self.assertIn(f'METRIC_PREFIX = "{job.DEADLINE_STOP}"', script)
        for series in ("last_run_timestamp_seconds", "run_ok", "dry_run"):
            self.assertIn(f'("{series}", ', script)
        self.assertIn("%sguard_mode{condition=", script)
        self.assertRegex(script, r'GUARD_MODES = \("off", "report", "armed"\)')
        self.assertRegex(script, r'CONDITIONS = \([^)]*"outer_table"')


class HostSeries(unittest.TestCase):
    """What the driver asks about a host, answered out of the text that the host's own programs really write.

    Prometheus adds `job` and `instance` to it (kubernetes/apps/infrastructure/monitoring/proxmox-node.yaml) and no name of a
    host: only the outer filter writes that itself. OuterHost above answers to the driver's own words, so it would answer to a
    label that nobody writes too."""

    INSTANCES = {NODE: "192.0.2.4:9100", "ai-node2": "192.0.2.3:9100"}
    ORPHANS = {NODE: 2, "ai-node2": 5}
    RELEASES = {NODE: 4, "ai-node2": 5}  # each host applies a release at its own time

    def setUp(self):
        self.now, self.series = int(time.time()), []
        for node in self.INSTANCES:
            root = pathlib.Path(tempfile.mkdtemp(prefix="relay-agent-host-series-"))
            self.addCleanup(shutil.rmtree, root, True)
            (root / "var/lib/prometheus/node-exporter").mkdir(parents=True)
            self.scrape(node, f'node_uname_info{{nodename="{node}"}} 1')
            for write in (self.pull, self.outer_filter, self.deadline_stop, self.sdn_guard):
                self.scrape(node, write(node, root))

    def program(self, path):
        spec = importlib.util.spec_from_file_location("of_a_host_" + re.sub(r"\W", "_", path), ROOT / "ansible/roles" / path)
        module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {spec.name: module}), mock.patch.object(sys, "dont_write_bytecode", True):
            spec.loader.exec_module(module)
        return module

    # --- the four programs, each with its own writer ---

    def pull(self, node, root):
        program = self.program("relay_agent_host_pull/files/relay-agent-host-pull.py")
        paths = program.Paths(root, True)
        paths.store.parent.mkdir(parents=True, exist_ok=True)
        paths.store.write_text('{"vg": "agents", "lower": 9100, "upper": 9199}', encoding="utf-8")
        paths.guests.mkdir(parents=True)
        paths.applied.parent.mkdir(parents=True)
        paths.applied.write_text(json.dumps({"sequence": self.RELEASES[node]}), encoding="utf-8")
        disks = " ".join(f"vm-{9100 + number}-disk-0" for number in range(self.ORPHANS[node]))
        program.write_metrics(types.SimpleNamespace(
            paths=paths, now=lambda: self.now, tool=lambda name: name, log=lambda text: None,
            runner=lambda *args, **more: types.SimpleNamespace(code=0, out=disks)), "current")
        return (paths.textfile_dir / "relay_agent_host_pull.prom").read_text(encoding="utf-8")

    def outer_filter(self, node, root):
        program = self.program("relay_agent_outer_filter/files/relay-agent-outer-filter.py")
        paths = program.Paths(root)
        for path, text in ((paths.nft_file, "table"), (paths.before_file, "a rule\n")):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        program.write_drill_state(paths, {"run": "r0-1", "table": 77, "seconds": 95, "at": self.now})
        with mock.patch.multiple(program, live_listing=lambda runner: "", boot_order=lambda runner, paths: True,
                                 other_rules=lambda runner, paths: ["a rule"],
                                 rule_counters=lambda runner: {("relay_agent_outer", "forward_from_agent", "one"): 3}), \
                mock.patch.object(program.socket, "gethostname", lambda: node + ".sample"):
            return program.measurements(None, paths, None, types.SimpleNamespace(time=lambda: self.now))

    def deadline_stop(self, node, root):
        program = self.program("relay_agent_vm_deadline_stop/files/relay-agent-vm-deadline-stop.py")
        config = program.Config(pools=(), node=node, grace_s=120, stop_timeout_s=60, overrule_shutdown=False, dry_run=False,
                                textfile_dir=None, pvesh="", qm="", guard={"outer_table": "armed"})
        return program.Sweep(config, None, lambda: self.now, None).metrics()

    def sdn_guard(self, node, root):
        program = self.program("relay_agent_sdn_guard/files/relay-agent-sdn-guard.py")
        program.export(program.Paths(root, True), True, root / "guard.prom")
        return (root / "guard.prom").read_text(encoding="utf-8")

    # --- Prometheus, as far as these queries go ---

    def scrape(self, node, text):
        for line in filter(None, (line.partition("#")[0] for line in text.splitlines())):
            name, labels, value = re.fullmatch(r"(\w+)(?:\{(.*)\})? (\S+)", line).groups()
            labels = dict(re.findall(r'(\w+)="([^"]*)"', labels or ""))
            self.series.append(({**labels, "__name__": name, "job": "proxmox-node", "instance": self.INSTANCES[node]}, value))

    def answer(self, query):
        """An instant query: a selector, or one that is joined over the scrape address with the series that has the host's name."""
        def chosen(selector):
            name, matchers = re.fullmatch(r"(\w*)\{(.*)\}", selector).groups()
            matchers = re.findall(r'(\w+)(=~?)"([^"]*)"', matchers) + ([("__name__", "=", name)] if name else [])
            return [(labels, value) for labels, value in self.series if all(
                re.fullmatch(text if how == "=~" else re.escape(text), labels.get(label, "")) for label, how, text in matchers)]

        left, *joined = re.split(r" (?:and|\*) on ?\(instance\) (?:group_left\(nodename\) )?", query)
        there = [{labels["instance"] for labels, _ in chosen(selector)} for selector in joined]
        return [{"metric": labels, "value": [self.now, value]} for labels, value in chosen(left)
                if all(labels["instance"] in instances for instances in there)]

    def outer(self):
        outer = job.Outer(OnePacketForEachTarget.SETTINGS, NODE)
        outer.ask = self.answer
        return outer

    def test_what_the_driver_asks_of_this_host_is_what_the_host_says(self):
        outer = self.outer()
        self.assertEqual(outer.disks(), (self.now, 2))
        self.assertEqual(outer.release(), 4)
        self.assertIsNone(outer.deadline_stop_fault())
        reading = outer.reading()
        self.assertEqual({key: reading[key] for key in ("at", "loaded", "boot_order", "drill_vmid", "rules", "drills")}, {
            "at": self.now, "loaded": 1, "boot_order": 1, "drill_vmid": 0, "rules": {"forward_from_agent one": 3},
            "drills": {"r0-1": {"drill_seconds": 95, "drill_table_id": 77}}})
        self.assertEqual(set(reading["host_rules"]), {"armed", "now"})

    def test_what_the_notice_asks_is_what_the_hosts_say(self):
        settings = (SCRIPT.parent / "probe-config.yaml").read_text(encoding="utf-8")
        (config,) = [document["data"]["jobs.json"] for document in yaml.safe_load_all(settings)
                     if document["metadata"]["name"] == "relay-agent-jobs-config"]
        section = json.loads(config)["notice"]
        self.assertEqual(job.guard_count(self.answer(section["guard_query"])), (2, 2), "every host")
        (row,) = self.answer(section["applied_query"])
        self.assertEqual(row["metric"]["instance"], self.INSTANCES[NODE])

    def test_of_two_hosts_with_one_name_neither_is_believed(self):
        self.scrape("ai-node2", f'node_uname_info{{nodename="{NODE}"}} 1')
        self.assertIsNone(self.outer().disks())
        self.assertEqual(self.outer().release(), 0)
        self.assertEqual(self.outer().deadline_stop_fault(), "deadline_stop_not_read")


class StartOfABuild(JobCase):
    """A build VM that never ran is not lost to one request that failed, and none ever runs without a deadline."""

    def setUp(self):
        super().setUp()
        self.lost = []  # what is done and not answered as it was: [(method, the path's end), a word of the body, the status]
        self.later = []  # hiccups that begin with the request for the start
        handle = self.fake.handle

        def answer(method, path, params, authorization):
            if path.endswith("/status/start"):
                self.fake.hiccups += self.later
                self.later.clear()
            said = handle(method, path, params, authorization)
            if self.lost and (method, path.rsplit("/", 1)[1]) == self.lost[0] and self.lost[1] in str(params):
                said = self.lost[2], None
                self.lost.clear()
            return said

        self.fake.handle = answer

    def fresh(self, hiccups=(), later=(), lost=()):
        """A build VM that never ran, and what goes wrong with it."""
        self.make_configmap(IMAGE_MAP)
        self.fake.vms[BUILD_VMID] = {"status": "stopped", "config": dict(BUILD_CONFIG)}
        self.fake.calls, self.fake.bodies, self.fake.files = [], [], {}
        self.fake.results, self.fake.after_ack = [dict(GOOD_RESULT)], [dict(SEALED_RESULT)]
        self.fake.hiccups, self.later[:], self.lost[:], self.fake.starting = list(hiccups), later, lost, None

    def assert_met(self):
        self.assertEqual((self.lost, self.later, [left for *_, left, _ in self.fake.hiccups if left]), ([], [], []), "it was met")

    def test_the_next_run_starts_a_vm_that_never_ran(self):
        begun = []
        self.fake.on_start = lambda vmid: begun.append(self.fake.vms[vmid]["config"]["description"].partition("\n")[0])
        word, start = "relay-build-state=started:", ["POST", "/status/start", ""]
        wrong = (
            ("the deadline was refused", "api_status", [["PUT", "/config", '"deadline"', 1, 500]], [], []),
            ("the word was refused", "build_vm_not_started", [["PUT", "/config", word, 1, 500]], [], []),
            ("the word's answer was lost", "build_vm_not_started", [], [], [("PUT", "config"), word, 0]),
            ("the start was refused", "build_vm_not_started", [[*start, 1, 400]], [], []),
            ("the start did not arrive", "build_vm_not_started", [[*start, 1, 0]], [], []),
            ("the start did not arrive and the API stays away for three requests", "build_vm_not_started",
             [[*start, 1, 0]], [["GET", "/status/current", "", 2, 0]], []),
            ("the start did not arrive and the word stays for a moment", "build_vm_not_started",
             [[*start, 1, 0]], [["PUT", "/config", "", 1, 500]], []),
            ("the start's answer was lost", "transport", [], [], [("POST", "start"), "", 0]))
        for name, code, *what in wrong:
            with self.subTest(name):
                self.fresh(*what)
                self.assert_refused_build(*self.run_job("build", self.config()), code)
                self.assert_met()
                self.assertEqual(self.run_job("build", self.config())[0], 0, self.stdout + self.stderr)
                self.assertEqual(self.data(IMAGE_MAP)["image_digest"], DIGEST)
        self.assertEqual([line.startswith(job.DEADLINE_LINE) for line in begun], [True] * len(wrong))

    def test_a_start_whose_task_failed_is_made_again_by_the_next_run(self):
        self.fake.exitstatus = "start failed"
        self.assert_refused_build(*self.run_job("build", self.config()), "build_vm_not_started")
        self.assertIsNone(self.word())
        self.fake.exitstatus = "OK"
        self.assertEqual(self.run_job("build", self.config())[0], 0, self.stdout + self.stderr)

    def test_a_start_that_is_still_at_work_is_not_taken_for_none(self):
        """The VM reads `stopped` until the task of its start has it up. Whatever the run did not hear of that, the VM is
        started once. One that the host stopped before the next run came was in the middle of its build: it is over."""
        self.fake.slow_start = 1
        answer = [("POST", "start"), ""]
        for name, hiccups, lost, stopped in (
                ("a look at the task was cut", [["GET", "/status", "", 1, 0]], [], False),
                ("two looks at the task got a 5xx", [["GET", "/status", "", 2, 503]], [], False),
                ("the start's answer was lost", [], [*answer, 0], False),
                ("the start got a 5xx", [], [*answer, 596], False),
                ("the start's answer was lost, and the host stopped the VM", [], [*answer, 0], True)):
            with self.subTest(name):
                self.fresh(hiccups, lost=lost)
                code, events = self.run_job("build", self.config())
                self.assert_met()
                if lost:  # this run knows of no start, and the next one looks
                    self.assertEqual(code, 1, self.stdout + self.stderr)
                    self.assertRegex(self.word() or "", r"\Astarted:")
                    self.assertEqual(self.fake.vms[BUILD_VMID]["status"], "running")
                    if stopped:
                        self.fake.vms[BUILD_VMID]["status"] = "stopped"
                    code, events = self.run_job("build", self.config())
                self.assertEqual([end for _, end, _ in self.fake.changes()].count("status/start"), 1)
                if stopped:
                    self.assertEqual((code, events[-1]["code"], self.word()), (1, "vm_powered_off", "failed:vm_powered_off"))
                else:
                    self.assertEqual(code, 0, self.stdout + self.stderr)
                    self.assertEqual(self.data(IMAGE_MAP)["image_digest"], DIGEST)

    def test_a_vm_that_may_be_up_is_watched_for_heat(self):
        self.in_process()
        self.fresh([["POST", "/status/start", "", 1, 0]])
        with mock.patch.object(job.HeatWatch, "look", side_effect=job.Failure("heat_stopped")), \
                self.assertRaises(job.Failure) as caught:
            job.build(self.config())
        self.assertEqual(caught.exception.code, "heat_stopped")
        self.assertRegex(self.word() or "", r"\Astarted:")

    def test_an_api_that_stays_away_after_the_request_for_the_start_closes_no_build(self):
        """Nobody knows then whether the VM is up: the word stays, and the next run looks."""
        self.in_process()
        self.fresh([["POST", "/status/start", "", 1, 0]], later=[["GET", "/status/current", "", 1_000_000, 0]])
        clock = job.Clock
        with mock.patch.object(job, "Clock", lambda seconds, poll: clock(min(seconds, 0.5), poll)), \
                self.assertRaises(job.Failure) as caught:
            job.build(self.config())
        self.assertEqual(caught.exception.code, "transport")
        self.assertRegex(self.word() or "", r"\Astarted:")

    def test_a_vm_that_heat_switched_off_while_it_started_is_not_taken_for_one_that_never_ran(self):
        self.in_process()

        def too_hot(pve, upid, clock, what, patient=False):
            self.fake.vms[BUILD_VMID]["status"] = "stopped"  # as HeatWatch.look leaves it
            raise job.Failure("heat_stopped")

        with mock.patch.object(job.Pve, "task", too_hot), self.assertRaises(job.Failure) as caught:
            job.build(self.config())
        self.assertEqual(caught.exception.code, "heat_stopped")
        self.assertRegex(self.word(), r"\Astarted:")

    def test_what_was_written_into_the_description_meanwhile_stays(self):
        """While the run waited for the host's guards, the applier put another VM in the place of one that never ran."""
        self.in_process()
        other, allowed = BUILD_DESCRIPTION.replace(MARKER, "relay-image-inputs=" + "7" * 64), job.HeatWatch.may_start

        def may_start(watch, wait=False):
            allowed(watch, wait)
            self.fake.vms[BUILD_VMID]["config"]["description"] = other

        with mock.patch.object(job.HeatWatch, "may_start", may_start):
            self.assertEqual(job.build(self.config()), 0)
        written = [body["description"] for _, _, body in self.fake.changes() if "description" in body]
        self.assertEqual([other in text for text in written], [True] * 4, written)


class EndOfABuild(JobCase):
    def test_a_sealed_vm_that_ran_again_is_no_image_although_the_word_was_refused_once(self):
        vm = self.fake.vms[BUILD_VMID]
        vm["status"] = "running"
        vm["config"]["description"] += f"\nrelay-build-state=sealed:{DIGEST}:{RELAY_COMMIT}"
        self.fake.hiccups = [["PUT", "/config", "relay-build-state=failed:", 1, 500]]
        self.in_process()
        clock = job.Clock
        with mock.patch.object(job, "Clock", lambda seconds, poll: clock(0.2 if seconds == 600 else seconds, min(poll, 0.02))):
            with self.assertRaises(job.Failure):
                job.build(self.config())
            self.assertEqual((self.word(), vm["status"]), ("failed:timeout-power_off", "stopped"))
            self.assertEqual(job.build(self.config()), 0)
        self.assertEqual(self.said[-1]["event"], "build_closed")
        self.assert_no_image()

    def test_a_result_that_is_nested_without_end_ends_as_a_timeout(self):
        self.fake.results, self.fake.files[RESULT_FILE] = [], b"[" * 100_000
        self.assert_refused_build(*self.run_job("build", self.config(build__deadline_seconds=1)), "timeout")
        self.assertEqual((self.word(), self.fake.vms[BUILD_VMID]["status"]), ("failed:timeout-build_result", "stopped"))


class WhatTheCliSays(GateCase):
    def test_a_vm_that_runs_when_it_was_made_ends_the_gate_before_the_proof(self):
        code, _ = self.gate("create-runs")
        self.assertEqual((code, self.data(R1_MAP)["passed"]), (1, "false"), self.stdout + self.stderr)
        self.assertEqual(self.steps()["create"], {"step": "create", "clause": 1, "ok": False, "exit": 0, "state": "running"})
        self.assertEqual(self.cli_calls(), ["gate read", "create"], "no proof and no start after it")
        self.assertEqual(self.left(), [])

    def test_a_line_that_is_no_json_is_named_and_not_repeated(self):
        code, events = self.gate("babbles")
        self.assertEqual(code, 0, self.stdout + self.stderr)
        for verb in ("gate", "create"):
            self.assertIn({"event": "cli_line_not_json", "verb": verb}, events)
        self.assertNotIn("a plain line", self.stdout)


class KilledGate(GateCase):
    """A pod that is killed says nothing more: its verdict is there from the start, and its run is not made again."""

    def test_a_pod_that_is_killed_has_its_verdict_and_its_run_is_not_made_again(self):
        config = self.config(gate__deadline_seconds=60)
        child = self.spawn("gate-r1", config, run_id="r1-1", RELAY_AGENT_JOB_R0_RUN_ID="r0-1")
        calls = self.ORDER[:6]  # and then only the state is read, until the host stops the VM
        self.until(lambda: self.cli_calls() == calls, "the VM does not run")
        child.kill()
        child.communicate(timeout=60)
        kept = self.data(R1_MAP)
        self.assertEqual([kept.get(key) for key in ("passed", "run_id", "ended_by")], ["false", "r1-1", "not_ended"])
        code, events = self.gate(config=config)
        self.assertEqual((code, events[-1]), (1, {"event": "already_recorded", "run_id": "r1-1", "passed": False}))
        self.assertEqual((self.cli_calls(), self.fake.calls), (calls, []))

    def test_what_ends_a_run_while_its_verdict_is_written_is_in_the_record(self):
        """Every step passed and no VM is left. The record says why it is no pass, and not that the run never came to its end."""
        for run_id, happens, code in (("r1-1", "the pod ends", "terminated"), ("r1-2", "it is refused", "configmap_write_failed")):
            with self.subTest(happens):
                (self.state / "at-the-verdict").write_text(happens)
                exits, events = self.gate(run_id=run_id)
                kept = self.data(R1_MAP)
                self.assertEqual([kept.get(key) for key in ("passed", "run_id", "ended_by")], ["false", run_id, code])
                self.assertEqual((exits, events[-1]["code"], self.left()), (1, code, []))
                self.assertEqual({name for name, step in self.steps().items() if step["ok"]}, set(job.GATE_CLAUSES))

    def test_a_run_whose_first_verdict_cannot_be_written_makes_no_vm(self):
        (self.state / "replace-fails").touch()
        code, events = self.gate()
        self.assertEqual((code, events[-1]["code"], self.data(R1_MAP)), (1, "configmap_write_failed", {}))
        self.assertEqual((self.cli_calls(), self.left()), ([], []))


class Source(unittest.TestCase):
    def test_the_script_is_standard_library_only(self):
        import ast
        names = set()
        for node in ast.walk(ast.parse(SCRIPT.read_text())):
            if isinstance(node, ast.Import):
                names |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                names.add(node.module.split(".")[0])
        # The one module beside it is mounted from the same ConfigMap (kustomization.yaml).
        self.assertLessEqual(names - {"relay_agent_host_heat"}, set(sys.stdlib_module_names))

    def test_a_url_outside_the_cluster_is_refused(self):
        for url in ("http://sample.invalid/x", "https://sample.invalid/x", "ftp://a.svc/", "a.svc", "http://a.svc.invalid/"):
            with self.subTest(url), self.assertRaises(job.Refusal):
                job.http_json(url)

    def test_the_script_is_text_with_a_shebang(self):
        """Not its mode: every pod runs `python3 /scripts/...` from a ConfigMap, which carries no mode bit."""
        self.assertTrue(SCRIPT.read_text().startswith("#!/usr/bin/env python3\n"))
        self.assertNotIn(b"\r\n", SCRIPT.read_bytes())


if __name__ == "__main__":
    unittest.main()
