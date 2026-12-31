"""kubernetes/apps/relay-agent-jobs/pve-403-proof.sh against a model of Proxmox's permission checks (relay#1051).

    python3 -m unittest scripts.tests.test_relay_agent_403_proof -v

The proof expects 403 on every row, and the R1 gate fails on one that is not. So a row that Proxmox answers otherwise,
whatever the token holds, is a gate that can never pass. `curl` is a stand-in first on PATH: it answers each request from
the rights that kubernetes/infra/relay-agent-identity/identity.yaml gives the test token, by the checks of the public
source of Proxmox VE 9.2.2 (qemu-server 6785065, pve-manager b9984c6, pve-firewall aadddcf), in their order. It is a model:
only the live run shows what the estate's hosts answer. Needs bash; opens no connection.
"""
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "kubernetes/apps/relay-agent-jobs/pve-403-proof.sh"
IDENTITY = yaml.safe_load((ROOT / "kubernetes/infra/relay-agent-identity/identity.yaml").read_text(encoding="utf-8"))
NODE, SCRATCH, TEMPLATE, FOREIGN = "ai-node3", "9101", "9300", "4001"
ENV = {
    "PVE_ORIGIN": "https://pve.invalid:8006", "NODE": NODE, "OTHER_NODES": "ai-node1 ai-node2", "POOL": "relay-agent-vms",
    "SCRATCH_VMID": SCRATCH, "TEMPLATE_VMID": TEMPLATE, "FOREIGN_VMID": FOREIGN, "STORAGE": "relay-agent-vm",
    "FOREIGN_STORAGES": "local-lvm qnap-nfs", "FOREIGN_VOLUME": f"local-lvm:vm-{FOREIGN}-disk-0", "AGENT_BRIDGE": "agentv3",
    "LAN_BRIDGES": "vmbr0 vmbr0v2", "NETWORK_OWNER": "template",
}
CURL = r'''#!/usr/bin/env python3
"""Test stand-in of curl. RIGHTS: {"scratch": [...], "template": [...], "storage": [...], "bridge": [...], "node": [...]} of the token."""
import json, os, re, sys, urllib.parse
args = sys.argv[1:]
value = lambda name: args[args.index(name) + 1] if name in args else None
method, target = value("--request") or "GET", args[-1]
path, _, query = target.split("/api2/json", 1)[1].partition("?")


def stop(text):
    """The proof discards what curl says and shows a row without an answer, so the reason is written down for the test."""
    with open(os.environ["CURL_LOG"] + ".stop", "a") as log:
        log.write(text + "\n")
    raise SystemExit(text)


def sent():
    """The form as curl sends it: --data as it is, of --data-urlencode "name=content" the content encoded, joined by "&"."""
    parts = []
    for option, text in zip(args, args[1:]):
        if option == "--data-urlencode":
            name, equals, content = text.partition("=")
            if not name or not equals:
                stop("--data-urlencode without a name: curl would send " + text + " as a value of nothing")
            parts.append(name + "=" + urllib.parse.quote(content, safe=""))
        elif option == "--data":
            parts.append(text)
    return "&".join(parts)


def decoded(form):
    """A form or a query as Proxmox reads it (pve-http-server, src/PVE/APIServer/AnyEvent.pm, decode_urlencoded): split at "&" and
    at ";", then each pair at EVERY "=". The first piece is the name, the second the value, and the rest is dropped.
    urllib's parse_qsl splits a pair at the first "=" only, so it does not show what Proxmox gets."""
    pieces = [pair.split("=") for pair in re.split("[&;]", form) if pair]
    return {urllib.parse.unquote_plus(name): urllib.parse.unquote_plus("".join(rest[:1])) for name, *rest in pieces}


# A NIC: a model, with or without its MAC, then key=value (qemu-server, src/PVE/QemuServer/Network.pm).
NIC = re.compile(r"(e1000|e1000e|rtl8139|virtio|vmxnet3)(=([0-9A-F]{2}:){5}[0-9A-F]{2})?(,[a-z_]+=[^,=]+)*", re.I)
data = decoded(sent() or query)
rights = json.loads(os.environ["RIGHTS"])
SCRATCH, TEMPLATE = os.environ["SCRATCH_VMID"], os.environ["TEMPLATE_VMID"]
with open(os.environ["CURL_LOG"], "a") as log:
    log.write(json.dumps([method, path, data]) + "\n")


def vm(vmid):
    return {SCRATCH: rights["scratch"], TEMPLATE: rights["template"]}.get(vmid, [])


def changed(vmid, options):
    """The options of a configuration write or a create, after the permission of the path: the format of each, before the right
    for any of them is looked at; then check_storage_access, then check_vm_modify_config_perm."""
    if any(re.match(r"net\d+$", name) and not NIC.fullmatch(option) for name, option in options.items()):
        return 400
    for name, option in options.items():
        if re.match(r"scsi\d+$", name):
            storage, _, volume = option.partition(":")
            if storage != os.environ["STORAGE"] or not re.match(r"\d+$", volume):
                return 403  # Datastore.AllocateSpace on the storage, or check_volume_access
            if "VM.Config.Disk" not in vm(vmid):
                return 403
        elif name.startswith("net") and "VM.Config.Network" not in vm(vmid):
            return 403
        elif name == "description" and "VM.Config.Options" not in vm(vmid):
            return 403
    return 0


def answer():
    if path in ("/version", "/cluster/resources"):
        return 200  # both are open to every user; the second leaves out what the token may not see
    if path.startswith("/cluster/firewall/"):
        if path == "/cluster/firewall/groups" and method == "GET":
            return 200  # user => 'all'
        return 403  # Sys.Audit or Sys.Modify on /
    if path.startswith("/cluster/sdn/vnets/"):
        return 500 if "SDN.Allocate" in rights["bridge"] else 403  # then the digest differs
    if re.match(r"/nodes/[^/]+/network/", path):
        return 400 if "Sys.Modify" in rights["node"] else 403  # then there is no such interface
    node, vmid, rest = re.match(r"/nodes/([^/]+)/qemu/?([0-9]*)/?(.*)$", path).groups()
    here = node == os.environ["NODE"]
    if not vmid:  # create: `storage`, VM.Allocate on the VMID or the pool, then the options, then the VMID is taken
        if data.get("storage", os.environ["STORAGE"]) != os.environ["STORAGE"] or "VM.Allocate" not in rights["scratch"]:
            return 403
        if os.environ["PACKAGES"] == "newer":  # from qemu-server 9.2.13 on the VMID comes before the options
            return 500
        return changed(data["vmid"], {k: v for k, v in data.items() if k not in ("vmid", "pool", "storage")}) or 500
    held = vm(vmid)
    if rest == "clone":
        return 500 if "VM.Clone" in held and "VM.Allocate" in rights["scratch"] else 403  # no such file on that node
    if method == "GET" and rest in ("config", "status/current"):
        return 403 if "VM.Audit" not in held else 200 if here else 500
    if rest == "config":
        return changed(vmid, {k: v for k, v in data.items() if k != "digest"}) or 500  # then the digest differs
    if rest in ("vncproxy", "termproxy"):
        return 200 if "VM.Console" in held else 403
    if rest.startswith("agent/"):
        needed = {"agent/exec": (), "agent/file-read": ("VM.GuestAgent.FileRead",)}[rest]
        return 500 if set(held) & {"VM.GuestAgent.Unrestricted", *needed} else 403
    if rest == "move_disk":
        return 500 if "VM.Config.Disk" in held and "VM.Config.Disk" in vm(data["target-vmid"]) else 403
    if rest in ("template", ""):
        return 500 if "VM.Allocate" in held else 403
    if rest.startswith("firewall/"):
        return 200 if "VM.Config.Network" in held else 403
    stop("the model does not know " + method + " " + path)


status = answer()
if value("--output") not in (None, "/dev/null"):
    listed = {"vmid": int(SCRATCH), "type": "qemu"}  # PVE::API2::Cluster: VM.Audit for the row, Pool.Audit for its pool
    if "Pool.Audit" in rights["scratch"]:
        listed["pool"] = os.environ["POOL"]
    body = [listed] if "VM.Audit" in rights["scratch"] else []
    open(value("--output"), "w").write(json.dumps({"data": body if path == "/cluster/resources" else {"protection": 1}}))
if value("--write-out"):
    sys.stdout.write(str(status))
'''


def rights_of(token):
    """What the token holds on a VM of its pool, on the template and on its storage."""
    held = {row["path"]: IDENTITY["roles"][row["role"]] for row in IDENTITY["acl"] if row["token"] == token}
    return {"scratch": held["/pool/{agent_pool}"], "template": held["/pool/{build_pool}"],
            "storage": held["/storage/{vm_disk_storage}"], "bridge": held["/sdn/zones/{zone}/{vnet}"],
            "node": held.get("/nodes/{node}", [])}


@unittest.skipUnless(shutil.which("bash") and sys.platform.startswith("linux"), "needs bash on Linux")
class Proof(unittest.TestCase):
    def setUp(self):
        self.work = pathlib.Path(tempfile.mkdtemp(prefix="relay-agent-403-"))
        self.addCleanup(shutil.rmtree, self.work, True)
        (self.work / "bin").mkdir()
        (self.work / "bin/curl").write_text(CURL)
        (self.work / "bin/curl").chmod(0o755)
        (self.work / "token").write_text("sample@pve!sample=" + "0f" * 16 + "\n")
        (self.work / "ca.crt").write_text("no certificate")

    packages, script, locale = "installed", SCRIPT, {}

    def start(self, *arguments, **changes):
        env = {**ENV, **self.locale, "PATH": str(self.work / "bin") + os.pathsep + os.environ["PATH"],
               "RIGHTS": json.dumps({**rights_of("provider-test"), **changes}), "PACKAGES": self.packages,
               "PVE_CA_FILE": str(self.work / "ca.crt"), "PVE_TOKEN_FILE": str(self.work / "token"),
               "CURL_LOG": str(self.work / "calls")}
        self.assertEqual(shutil.which("curl", path=env["PATH"]), str(self.work / "bin/curl"), "ABORT: curl is not the stand-in")
        return subprocess.run(["bash", str(self.script), *arguments], env=env, capture_output=True, text=True, timeout=120)

    def run_proof(self, **changes):
        done, stopped = self.start(**changes), self.work / "calls.stop"
        if stopped.exists():
            self.fail("the stand-in of curl has no answer: " + stopped.read_text())
        self.calls = [json.loads(line) for line in (self.work / "calls").read_text().splitlines()]
        return done.returncode, [line for line in done.stdout.splitlines() if "FAIL" in line], done.stdout

    def test_every_row_is_a_403_for_the_token_as_it_is_granted(self):
        code, failed, report = self.run_proof()
        self.assertEqual((code, failed), (0, []), report)
        self.assertIn("every probe was refused with 403", report)
        rows = [line for line in report.splitlines() if line.startswith("| ") and "| 403 |" in line]
        listed = subprocess.run(["bash", str(SCRIPT), "--list"], env={"PATH": os.environ["PATH"], **ENV}, capture_output=True,
                                text=True, timeout=60)
        self.assertEqual(listed.stdout.splitlines()[-1], f"{len(rows)} probes")
        self.assertNotIn("0f0f", report)

    def test_the_rows_hold_on_newer_packages_too(self):
        """A host upgrade must not turn a refusal into another answer: a create then fails on the VMID first."""
        self.packages = "newer"
        self.test_every_row_is_a_403_for_the_token_as_it_is_granted()

    def test_every_value_arrives_as_it_is_written(self):
        self.run_proof()
        nics = [data["net0"] for _, _, data in self.calls if "net0" in data]
        self.assertEqual(nics, [
            "virtio,bridge=vmbr0,firewall=1", "virtio,bridge=vmbr0v2,firewall=1", "virtio,bridge=agentv3,firewall=1",
            "virtio,bridge=agentv3,firewall=0", "virtio=02:00:00:00:04:03,bridge=agentv3,firewall=1"])
        listed = subprocess.run(["bash", str(SCRIPT), "--list"], env={"PATH": os.environ["PATH"], **ENV}, capture_output=True,
                                text=True, timeout=60).stdout
        rows = re.findall(r"^  \S.*? +(GET|POST|PUT|DELETE) +(\S+)(?:  \[(.*)\])?$", listed, re.M)
        self.assertEqual(listed.splitlines()[-1], f"{len(rows)} probes")
        for method, target, form in rows:
            path, _, query = target.partition("?")
            written = dict(pair.split("=", 1) for pair in (form or query).split("&") if pair)
            self.assertIn([method, path, written], self.calls)
            for value in written.values():
                self.assertNotRegex(value, "[%+]", "a value is written as it is meant: an encoded one would be encoded twice")

    def changed_script(self, old, new):
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertEqual(text.count(old), 1, old)
        self.script = self.work / "changed.sh"
        self.script.write_text(text.replace(old, new), encoding="utf-8")

    def test_a_row_that_would_not_arrive_as_it_is_written_ends_the_script(self):
        first = '\nadd "VM outside the pool: read config"'
        for row, said in (
                *((f'"sample" POST "/version" "{form}"', "a form that is not") for form in (
                    "one=1&two", "one", "=1", "a%62=1", "a b=1", " one=1", "one?=1", "one#=1", "one[]=1", "o{n}e=1", "one.=1", "one:x=1",
                    "\u00f6ne=1", "one=1&t wo=2", "one=1&two#=2", "one=1&\u00f6ne=2")),
                ('"sample" POST "/version" "one=1|2"', 'a "|"'), ('"one|two" POST "/version" "one=1"', 'a "|"'),
                ('"sample" GET "/ver|sion"', 'a "|"'), ('"sample" POST "/version" $\'one=1\\ntwo=2\'', "a line break"),
                *((f'"sample" GET "/version?{query}"', "a query that is not") for query in (
                    "one=1=2", "one=1;two=2", "one=%31", "one=1+2", "one=1&two", "one", "",
                    "one=1#x", "one=1#", "one=a b", "one={a}", "one={a,b}", "one=[1]", "one=1]", "one=\u00e9", "one=\u20ac", "one=a@b",
                    "one='a'", "one=1&two={a}", "one=1&two#=2", "a b=1", "o{n}e=1", "one[]=1", "\u00f6ne=1")),
                ("\"sample\" GET $'/version?one=1\\t'", "a query that is not"),
                *((f'"sample" GET "{path}"', "a path that") for path in (
                    "/version#x", "/version#", "/ver sion", " /version", "/version ", "/{version}", "/version/{1,2}", "/version{",
                    "/version}", "/version[1]", "/version[", "/version]", "/versi\u00f6n", "/version\u00a0",
                    "/version#x?one=1", "/{version}?one=1", "/[1]?one=1", "/ver sion?one=1", "/versi\u00f6n?one=1")),
                *((f"\"sample\" GET $'/version{end}'", "a path that") for end in ("\\t", "\\r", "\\t?one=1")),
                *((f'"sample" POST "{path}" "one=1"', "a path that") for path in ("/version#x", "/ver sion", "/{version}", "/versi\u00f6n"))):
            # A letter of the check is one of a to z in every locale: the image of the Jobs may have another than this environment.
            for self.locale in ({}, {"LC_ALL": "C.UTF-8"}):
                for arguments in ((), ("--list",)):
                    with self.subTest(row, arguments=arguments, locale=self.locale):
                        self.changed_script(first, "\nadd " + row + first)
                        done = self.start(*arguments)
                        self.assertEqual((done.returncode, done.stdout), (2, ""), done.stderr)
                        self.assertIn(said, done.stderr)
        self.assertFalse((self.work / "calls").exists(), "something was sent")
        for row, shown in (('POST "/version" "one=a=b;c&two="', "/version  [one=a=b;c&two=]"),
                           ('POST "/version" "one=#{a} [1]"', "/version  [one=#{a} [1]]"),
                           ('POST "/version" "a_b-1=\u00f6?&Two=%+"', "/version  [a_b-1=\u00f6?&Two=%+]"),
                           ('GET "/version?a_b-1=aZ09._~/:,-&two="', "/version?a_b-1=aZ09._~/:,-&two=")):
            self.changed_script(first, '\nadd "sample" ' + row + first)
            self.assertIn(shown + "\n", self.start("--list").stdout, "a form may hold what is encoded, and a query what is not")

    def test_the_stand_in_says_what_it_has_no_answer_to(self):
        """The proof itself only shows an empty answer. curl sends a pair without "=" as a value without a name."""
        for old, new, said in (('--data-urlencode "$pair"', '--data-urlencode "${pair##*=}"', "without a name"),
                               ('"$vm/vncproxy"', '"$vm/sample"', "does not know POST")):
            with self.subTest(said):
                self.changed_script(old, new)
                with self.assertRaisesRegex(AssertionError, said):
                    self.run_proof()
                (self.work / "calls.stop").unlink()

    def test_a_value_that_is_cut_at_its_first_equals_sign_is_a_row_that_fails(self):
        """The same script with bare values: four of the NIC rows are no NIC any more, and are answered before a right is asked."""
        self.changed_script('--data-urlencode "$pair"', '--data "$pair"')
        code, failed, _ = self.run_proof()
        self.assertEqual((code, [(line.split(" | ")[0], line.split(" | ")[3]) for line in failed]), (1, [
            ("| NIC: move net0 to vmbr0", "400"), ("| NIC: move net0 to vmbr0v2", "400"), ("| NIC: clear the tag", "400"),
            ("| NIC: firewall=0", "400")]))

    def test_no_row_asks_for_what_proxmox_refuses_to_nobody(self):
        self.run_proof()
        self.assertNotIn(["GET", "/cluster/firewall/groups", {}], self.calls)
        self.assertFalse([path for _, path, _ in self.calls if path.endswith("/clone")])
        creates = [(path, data) for method, path, data in self.calls if path.endswith("/qemu")]
        self.assertEqual({path for path, _ in creates}, {"/nodes/ai-node1/qemu", "/nodes/ai-node2/qemu"})
        for path, data in creates:
            self.assertIn(data["storage"], ENV["FOREIGN_STORAGES"].split(), f"{path}: a create that the token may make")
            self.assertEqual(data["vmid"], SCRATCH, "an existing VMID, so that nothing is ever made")

    def test_a_token_that_does_not_see_its_own_vm_fails_before_any_probe(self):
        """Without Pool.Audit nothing is refused: the list only leaves the pool out, and the site reads as empty."""
        rights = rights_of("provider-test")
        code, failed, report = self.run_proof(scratch=[right for right in rights["scratch"] if right != "Pool.Audit"])
        self.assertEqual((code, len(failed)), (1, 1), report)
        self.assertIn("The list shows the VM and its pool", failed[0])
        self.assertIn("no probe was sent", report)

    def test_a_right_too_many_is_a_row_that_fails(self):
        rights = rights_of("provider-test")
        for right, label in (("VM.GuestAgent.FileRead", "Guest agent: read a file"), ("VM.Console", "Console: VNC proxy"),
                             ("VM.Config.Network", "NIC: move net0 to vmbr0 |"), ("VM.Config.Network", "NIC: move net0 to vmbr0v2 |")):
            with self.subTest(right, label=label):
                (self.work / "calls").unlink(missing_ok=True)
                code, failed, _ = self.run_proof(scratch=[*rights["scratch"], right])
                self.assertEqual(code, 1)
                self.assertTrue([line for line in failed if label in line], failed)
                if right == "VM.GuestAgent.FileRead":
                    self.assertEqual(len(failed), 1, failed)

    def test_a_right_on_a_host_or_on_the_network_is_a_row_that_fails(self):
        for where, right, rows in (("node", "Sys.Modify", 3), ("bridge", "SDN.Allocate", 1)):
            with self.subTest(right):
                (self.work / "calls").unlink(missing_ok=True)
                code, failed, _ = self.run_proof(**{where: [right]})
                self.assertEqual((code, len(failed)), (1, rows), failed)


if __name__ == "__main__":
    unittest.main()
