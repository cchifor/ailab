"""The one-time owner bootstrap's logic (relay VM-per-agent provider, relay issue 1051).

    python3 -m unittest discover -s scripts/tests -p "test_relay_agent_owner_bootstrap.py" -v

Checks scripts/relay_agent_bootstrap_lib.py: the plan it accepts, the commands it derives for identity, rotate
and teardown, what `verify` reports, the token parser and the OpenBao client. No network, no credential, no
Proxmox, no OpenBao: the host is a dictionary of the JSON answers `pvesh` would give, and OpenBao is an object
that records the request. The last class runs scripts/tests/test-relay-agent-owner-bootstrap.sh, which drives
the shell script itself against stand-in programs.

The plan under test is the real one, resolved by scripts/relay_agent_identity.py: the committed identity.yaml with
test-only bands, storages and lifetimes in place of the estate's, so that no expectation here moves when one of
those is changed by pull request.

This file is also the sample writer of the shell test:

    python3 scripts/tests/test_relay_agent_owner_bootstrap.py --write-sample DIR
"""
import copy
import io
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "edge"))
import agent_pins  # noqa: E402
import relay_agent_bootstrap_lib as lib  # noqa: E402
import relay_agent_identity  # noqa: E402

NOW = 1_800_000_000
PVE_SECRET = "0a1b2c3d-1111-2222-3333-444455556666"   # a made-up canary, the form of a Proxmox token secret
BAO_TOKEN = "hvs.CANARYbootstrapTOKEN0123456789"       # a made-up canary
CLUSTER_TOKEN = "eyJhbGciOiJSUzI1NiJ9." + "CANARYclaims" * 5 + "." + "CANARYsignature" * 5  # a ServiceAccount's, by its form
# A throwaway public key (its private half was deleted when it was made) and its fingerprint by
# `openssl pkey -pubin -outform DER | sha256sum`.
PUBLIC_KEY = """-----BEGIN PUBLIC KEY-----
MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEIubKt8yU7IB6LOYifeqespc+24+4
gCwy+quGdpRiE1J21WK8yz3fR7msbVp+EhJ0sH61WLNzmJqoh57qRnY6lA==
-----END PUBLIC KEY-----
"""
CA_CERTIFICATE = "-----BEGIN CERTIFICATE-----\nQUJD\n-----END CERTIFICATE-----\n"   # the form only
PUBLIC_KEY_FINGERPRINT = "e5850a194e9c895086baf7a5b5d66375f8f54feb843040546a01fa411ea1ce9b"


# ---- the sample ------------------------------------------------------------------------------------------------------

def sample_identity():
    spec = copy.deepcopy(agent_pins.load_yaml(relay_agent_identity.IDENTITY))
    for token in spec["tokens"].values():
        token["expire_days"] = 90
    spec["vmid"] = {"agent_band": {"lower": 9100, "upper": 9199}, "build_band": {"lower": 9200, "upper": 9219},
                    "template": 9300, "next_id": {"lower": 100, "upper": 3999}}
    spec["storage"] = {"vm_disk": "sample-thin", "image": "sample-dir", "dedicated": {
        "source_vg": "samplevg", "source_pool": "samplepool", "size_gib": 200, "image_gib": 10, "vg": "samplestore",
        "pool": "sampledisks"}}
    spec["capacity"] = {"guests": 1, "memory_reserve_mib": 4096, "source_pool_max_percent": 80,
                        "disk_limits": {"read": 400, "write": 200, "iops_read": 20000, "iops_write": 10000}}
    spec["host_pull"]["tag_pattern"] = r"^sample-host-v([1-9][0-9]*)$"
    return spec


def sample_site():
    return {"template": {"cores": 4, "memory_mib": 8192, "root_disk_gb": 40}, "test_vm": {"workspace_disk_gb": 30},
            "release": {"signing_key": "relay-agent-host-release"}}


def sample_vnets():
    vnets = copy.deepcopy(agent_pins.load_yaml(relay_agent_identity.VNETS))
    vnets.setdefault("hosts", {})
    for n in (1, 2, 3):
        vnets["hosts"][f"ai-node{n}"] = {
            "apply": False, "zone": f"agentz{n}", "vnet": f"agentv{n}", "cidr": f"172.31.25{n}.0/24",
            "gateway": f"172.31.25{n}.1", "dhcp_start": f"172.31.25{n}.100", "dhcp_end": f"172.31.25{n}.199"}
    return vnets


def raw_plan(spec=None, vnets=None):
    spec, vnets = spec or sample_identity(), vnets or sample_vnets()
    nodes = agent_pins.pve_nodes(agent_pins.load_yaml(agent_pins.INVENTORY))
    found = relay_agent_identity.validate(spec, nodes, complete=True, vnets=vnets)
    if found:
        raise AssertionError(f"the sample identity is not complete: {found}")
    return relay_agent_identity.plan(spec, vnets, sample_site(), agent_pins.load_yaml(agent_pins.INVENTORY))


def sample_plan():
    return lib.check_plan(raw_plan())


def fresh_answers(plan):
    """What a host that has never seen the bootstrap answers, keyed as lib.reads() names the calls."""
    privileges = sorted(set().union(*[set(r["privileges"]) for r in plan["roles"]]) | {"Sys.Audit", "Permissions.Modify"})
    return {
        "version": {"version": "9.2.2", "release": "9.2"},
        "administrator": {p: 1 for p in privileges},
        "nodes": [{"node": n, "status": "online"} for n in ("ai-node1", "ai-node2", "ai-node3")],
        "storage": [{"storage": s, "type": "dir"} for s in ("local", "local-lvm")],
        "pools": [{"poolid": "existing-pool"}],
        "roles": [{"roleid": "Administrator", "privs": ",".join(privileges), "special": 1}],
        "users": [{"userid": "root@pam", "enable": 1}],
        "acl": [{"path": "/", "type": "user", "ugid": "someone@pve", "roleid": "Administrator", "propagate": 1}],
        "options": {"next-id": {"lower": "100", "upper": "999999"}},
        "resources": [{"vmid": 4001, "type": "qemu", "node": "ai-node3", "pool": "existing-pool", "status": "running",
                       "maxmem": 16 * lib.GIB, "maxcpu": 8}],
        "node_status": {"memory": {"total": 96 * lib.GIB, "used": 60 * lib.GIB, "available": 34 * lib.GIB},
                        "cpuinfo": {"cpus": 32}},
        "thinpools": [{"vg": "samplevg", "lv": "samplepool", "lv_size": 1000 * lib.GIB, "used": 400 * lib.GIB,
                       "metadata_size": 10 * lib.GIB, "metadata_used": 2 * lib.GIB}],
        "corosync": [{"node": f"ai-node{n}", "ring0_addr": f"192.0.2.{n}"} for n in (1, 2, 3)],
        "cluster_status": [{"type": "cluster", "name": "sample"}] + [
            {"type": "node", "name": f"ai-node{n}", "ip": f"192.0.2.{n}"} for n in (1, 2, 3)],
        "sdn_zones": [], "sdn_vnets": [],
        **{f"network.ai-node{n}": [{"iface": "vmbr0", "type": "bridge", "cidr": f"192.0.2.{n}/24"},
                                   {"iface": "nic0", "type": "eth"}] for n in (1, 2, 3)},
        "ip.address": [{"ifname": "vmbr0", "addr_info": [{"family": "inet", "local": "192.0.2.3", "prefixlen": 24}]}],
        "ip.route": [{"dst": "default", "gateway": "192.0.2.254", "dev": "vmbr0"},
                     {"dst": "192.0.2.0/24", "dev": "vmbr0"}, {"type": "local", "dst": "192.0.2.3", "dev": "vmbr0"}],
        "lvs": {"report": [{"lv": [{"vg_name": "samplevg", "lv_name": "samplepool", "lv_size": str(1000 * lib.GIB),
                                    "pool_lv": "", "zero": "zero"}]}]},
        "pvs": {"report": [{"pv": [{"pv_name": "/dev/nvme0n1p3", "vg_name": "samplevg"}]}]},
        "lsblk": {"blockdevices": [{"path": "/dev/nvme0n1p3", "fstype": "LVM2_member", "mountpoint": None}]},
    }


FILE_KEYS = [f"file.{name}" for name in (*lib.STORE_FILES, "enabled", "kernel-config")]


def unmap(answers, store):
    """The store is not mapped any more, as after a boot at which its unit failed: nothing in it is to be seen."""
    lvs, pvs = answers["lvs"]["report"][0]["lv"], answers["pvs"]["report"][0]["pv"]
    devices = answers["lsblk"]["blockdevices"]
    inside = ([lv for lv in lvs if lv["vg_name"] == store["vg"]], [pv for pv in pvs if pv["pv_name"] == lib.STORE_DEVICE],
              [d for d in devices if d["path"].endswith("-image")])
    if lib.STORE_DEVICE in [d["path"] for d in devices]:
        answers["unmapped"] = list(copy.deepcopy(inside))
        for device in answers["unmapped"][2]:
            device["mountpoint"] = None
        for part, gone in zip((lvs, pvs, devices), inside):
            part[:] = [row for row in part if row not in gone and row.get("path") != lib.STORE_DEVICE]


def store_step(answers, plan, args):
    """The stand-in host's part for the store: what lvcreate, vgcreate, mkfs, systemctl and lvremove leave behind."""
    lvs, pvs = answers["lvs"]["report"][0]["lv"], answers["pvs"]["report"][0]["pv"]
    devices, store = answers["lsblk"]["blockdevices"], plan["store"]

    def size(flag):
        return str(int(args[args.index(flag) + 1].rstrip("G")) * lib.GIB)

    if args[:4] == ["lvcreate", "--yes", "--type", "thin"]:
        lvs.append({"vg_name": args[-1], "lv_name": args[args.index("--name") + 1], "lv_size": size("--virtualsize"),
                    "pool_lv": args[args.index("--thinpool") + 1], "zero": "", "data_percent": "0.00"})
    elif args[:4] in (["lvcreate", "--yes", "--type", "thin-pool"], ["lvcreate", "--yes", "--type", "linear"]):
        if store["vg"] not in [pv["vg_name"] for pv in pvs]:
            raise AssertionError(f"{args}: there is no volume group yet")
        name = args[args.index("--name") + 1]
        lvs.append({"vg_name": args[-1], "lv_name": name, "lv_size": size("--size"), "pool_lv": "",
                    "zero": "zero" if "thin-pool" in args and args[args.index("--zero") + 1] == "y" else ""})
        if "linear" in args:
            devices.append({"path": f"/dev/mapper/{args[-1]}-{name}", "fstype": None, "mountpoint": None})
    elif args[0] == "vgcreate":
        device = next((d for d in devices if d["path"] == args[-1]), None)
        if device is None or device["fstype"] or "--yes" in args:
            raise AssertionError(f"{args}: the store is not mapped, or it holds something")
        device["fstype"] = "LVM2_member"
        pvs.append({"pv_name": args[-1], "vg_name": args[-2]})
    elif args[0] == "mkfs.ext4":
        next(d for d in devices if d["path"] == f"/dev/mapper/{store['vg']}-image")["fstype"] = "ext4"
    elif args[:2] == ["systemctl", "reload-or-restart"]:
        if lib.STORE_DEVICE not in [d["path"] for d in devices]:
            devices.append({"path": lib.STORE_DEVICE, "fstype": None, "mountpoint": None})
        if "unmapped" in answers:   # what was inside is there again
            for part in (lvs, pvs, devices):
                part += answers["unmapped"].pop(0)
            answers.pop("unmapped")
        for device in devices:
            if device["path"].endswith("-image") and device["fstype"]:
                device["mountpoint"] = lib.IMAGE_DIR
    elif args[:3] == ["systemctl", "disable", "--now"]:
        unmap(answers, store)
        answers.pop("file.enabled", None)
    elif args[:2] == ["systemctl", "enable"]:
        answers["file.enabled"] = ""
    elif args[0] == "lvremove":
        if lib.STORE_DEVICE in [d["path"] for d in devices]:
            raise AssertionError(f"{args}: the store is still mapped")
        lvs[:] = [lv for lv in lvs if f"{lv['vg_name']}/{lv['lv_name']}" != args[-1]]
        answers.pop("unmapped", None)
    elif args[0] == "systemctl":
        pass
    else:
        return False
    return True


def apply(answers, plan, steps):
    """A stand-in host: carry out derived steps on the answers, the way pveum/pvesm/pvesh would."""
    answers = copy.deepcopy(answers)
    for step in steps:
        kind, args = step[0], list(step[1:])
        if kind == "mint":
            _name, user, token_id, expire, comment = args[:5]
            row = next(u for u in answers["users"] if u["userid"] == user)
            if token_id in [t["tokenid"] for t in row.setdefault("tokens", [])]:
                raise AssertionError(f"{step}: Proxmox refuses a token id that exists")
            row["tokens"].append({"tokenid": token_id, "privsep": 1, "expire": int(expire), "comment": comment})
            for path, role, propagate in zip(args[8::3], args[9::3], args[10::3]):
                answers["acl"].append({"path": path, "type": "token", "ugid": f"{user}!{token_id}", "roleid": role,
                                       "propagate": int(propagate)})
        elif kind in ("save-next-id", "note", "blocked"):
            continue
        elif kind == "reread":
            break   # the script reads the host again here
        elif kind == "empty":
            name = args[0].replace("/dev/", "/dev/mapper/").replace("/image", "-image")
            if [d["fstype"] for d in answers["lsblk"]["blockdevices"] if d["path"] == name] != [None]:
                raise AssertionError(f"{step}: the script stops here, the device holds something")
        elif kind == "install":
            if (args[1], args[2]) != lib.STORE_FILES[args[0]]:
                raise AssertionError(step)
            answers[f"file.{args[0]}"] = lib.store_files(plan)[args[0]]
        elif kind == "uninstall":
            for name, (dest, _mode) in lib.STORE_FILES.items():
                if dest == args[0]:
                    answers.pop(f"file.{name}")
        elif args[0] in ("lvcreate", "vgcreate", "mkfs.ext4", "systemctl", "lvremove") and store_step(answers, plan, args):
            continue
        elif args[:3] == ["pveum", "pool", "add"]:
            answers["pools"].append({"poolid": args[3], "comment": args[5]})
        elif args[:3] == ["pveum", "pool", "delete"]:
            answers["pools"] = [p for p in answers["pools"] if p["poolid"] != args[3]]
        elif args[:3] in (["pveum", "role", "add"], ["pveum", "role", "modify"]):
            answers["roles"] = [r for r in answers["roles"] if r["roleid"] != args[3]]
            answers["roles"].append({"roleid": args[3], "privs": args[5]})
        elif args[:3] == ["pveum", "role", "delete"]:
            answers["roles"] = [r for r in answers["roles"] if r["roleid"] != args[3]]
        elif args[:3] == ["pveum", "user", "add"]:
            answers["users"].append({"userid": args[3], "enable": 1, "comment": args[5], "tokens": []})
        elif args[:3] == ["pveum", "user", "delete"]:
            answers["users"] = [u for u in answers["users"] if u["userid"] != args[3]]
        elif args[:4] == ["pveum", "user", "token", "remove"]:
            row = next(u for u in answers["users"] if u["userid"] == args[4])
            row["tokens"] = [t for t in row["tokens"] if t["tokenid"] != args[5]]
        elif args[:3] == ["pveum", "acl", "modify"]:
            kind_of = "user" if args[4] == "--users" else "token"
            answers["acl"] = [r for r in answers["acl"] if (r["path"], r["type"], r["ugid"], r["roleid"])
                              != (args[3], kind_of, args[5], args[7])]
            answers["acl"].append({"path": args[3], "type": kind_of, "ugid": args[5], "roleid": args[7],
                                   "propagate": int(args[9])})
        elif args[:3] == ["pveum", "acl", "delete"]:
            kind_of = "user" if args[4] == "--users" else "token"
            answers["acl"] = [r for r in answers["acl"] if (r["path"], r["type"], r["ugid"], r["roleid"])
                              != (args[3], kind_of, args[5], args[7])]
        elif args[:3] == ["pvesh", "set", "/cluster/options"] and args[3] == "--next-id":
            lower, upper = (part.split("=")[1] for part in args[4].split(","))
            answers["options"]["next-id"] = {"lower": lower, "upper": upper}
        elif args[:3] == ["pvesh", "set", "/cluster/options"] and args[3:] == ["--delete", "next-id"]:
            answers["options"].pop("next-id", None)
        elif args[:2] == ["pvesm", "add"]:
            flags = dict(zip([a[2:] for a in args[4::2]], args[5::2]))
            answers["storage"].append({"storage": args[3], "type": args[2], **flags})
        elif args[:2] == ["pvesm", "remove"]:
            answers["storage"] = [s for s in answers["storage"] if s["storage"] != args[2]]
        else:
            raise AssertionError(f"the stand-in host does not know {step}")
    return answers


def with_permissions(answers, plan):
    """Add the effective permissions Proxmox would compute for each token from the plan's rows."""
    answers = copy.deepcopy(answers)
    roles = {r["id"]: r["privileges"] for r in plan["roles"]}
    for token in plan["tokens"]:
        perms = {}
        for row in plan["acls"]:
            if row["token"] == token["name"]:
                perms.setdefault(row["path"], {}).update({p: int(row["propagate"]) for p in roles[row["role"]]})
        answers[f"permissions.{token['name']}"] = perms
    return answers


def permissions_of_the_rows(answers, plan):
    """Add the effective permissions Proxmox computes for each token from the rows that are there: on a guest those on its VMID and those
    on its pool together, and of a token's no more than its user has."""
    answers = copy.deepcopy(answers)
    roles = {role["roleid"]: set(role["privs"].split(",")) for role in answers["roles"]}
    guests = {f"/vms/{guest['vmid']}": f"/pool/{guest['pool']}" for guest in answers["resources"]}

    def held(kind, who, path):
        return {privilege for row in answers["acl"] if (row["type"], row["ugid"]) == (kind, who)
                and row["path"] in (path, guests.get(path)) for privilege in roles[row["roleid"]]}

    for token in plan["tokens"]:
        found = {path: held("user", token["user"], path) & held("token", lib.token_full_id(token), path)
                 for path in {row["path"] for row in answers["acl"]} | set(guests)}
        answers[f"permissions.{token['name']}"] = {path: dict.fromkeys(sorted(rights), 1) for path, rights in found.items() if rights}
    return answers


def stub_key(argv):
    """The file name the shell test's stand-in pvesh/pveum looks an answer up by: its arguments, flattened."""
    return "".join(c if c.isalnum() else "_" for c in " ".join(argv))


def write_answers(directory, answers, plan, by_stub_key=False):
    directory = pathlib.Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    calls = dict(lib.reads("verify", plan, True)) | dict(lib.reads("identity", plan, True))
    for key, doc in answers.items():
        if key == "unmapped":
            continue
        if key in FILE_KEYS:
            if not by_stub_key:   # on the shell test's host the files are where the script put them
                (directory / key).write_bytes(doc.encode("utf-8"))
            continue
        name = stub_key(calls[key][1:]) if by_stub_key else key
        (directory / f"{name}.json").write_text(json.dumps(doc), encoding="utf-8", newline="\n")
    return directory


def state_of(answers, plan, saved_next_id=None, pending=None):
    """`pending`: {full token id: end date}, the records of tokens whose delivery was not confirmed."""
    with tempfile.TemporaryDirectory() as tmp:
        write_answers(tmp, answers, plan)
        for token, expire in (pending or {}).items():
            (pathlib.Path(tmp) / f"pending.{token.replace('!', '.')}.json").write_text(json.dumps({"token": token, "expire": expire}))
        if saved_next_id is not None:
            (pathlib.Path(tmp) / "next-id.saved.json").write_text(json.dumps(saved_next_id), encoding="utf-8")
        return lib.load_state(tmp)


def applied_answers(plan, answers=None):
    answers = answers or fresh_answers(plan)
    return with_permissions(apply(answers, plan, lib.identity_steps(plan, state_of(answers, plan), NOW)), plan)


def write_sample(directory):
    """For the shell test: the sample inputs, and two hosts (never bootstrapped; bootstrapped) as stub answers."""
    import yaml

    directory = pathlib.Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    for name, doc in (("identity.yaml", sample_identity()), ("vnets.yaml", sample_vnets()), ("site.yaml", sample_site())):
        (directory / name).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8", newline="\n")
    plan = sample_plan()
    (directory / "plan.json").write_text(json.dumps(plan, indent=1), encoding="utf-8", newline="\n")
    fresh = fresh_answers(plan)
    write_answers(directory / "host-fresh", fresh, plan, by_stub_key=True)
    applied = applied_answers(plan, fresh)
    write_answers(directory / "host-applied", applied, plan, by_stub_key=True)
    unmap(applied, plan["store"])
    write_answers(directory / "host-unmapped", applied, plan, by_stub_key=True)
    (directory / "provisioned.json").write_text(json.dumps(provisioned()), encoding="utf-8", newline="\n")
    (directory / "release.pub").write_text(PUBLIC_KEY, encoding="ascii", newline="\n")
    (directory / "release.pub.fingerprint").write_text(PUBLIC_KEY_FINGERPRINT + "\n", encoding="ascii", newline="\n")


class FakeResponse:
    def __init__(self, status, body):
        self.status, self._body = status, json.dumps(body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


def provisioned():
    """What the provision Job leaves in OpenBao, by API path: what `bao_objects` reads back."""
    out = {}
    for name, (account, namespace, audience) in lib.K8S_AUTH_ROLES.items():
        out[f"auth/kubernetes/role/{name}"] = {
            "bound_service_account_names": [account], "bound_service_account_namespaces": [namespace],
            "bound_service_account_namespace_selector": "", "token_policies": [name], **({"audience": audience} if audience else {})}
    for path in ("af/metadata/relay-agent-iac/state-encryption-sdn", "af/metadata/relay-agent-iac/state-encryption-vm"):
        out[path] = {"current_version": 1, "versions": {"1": {"deletion_time": "", "destroyed": False}}}
    return out


def login_answer(role, **change):
    """What 2.6.6 answers to a login of the role as the provision Job writes it."""
    return {"auth": {"client_token": BAO_TOKEN, "accessor": "a", "policies": [role], "token_policies": [role], "identity_policies": None,
                     "lease_duration": 600, "renewable": True, "token_type": "service", "orphan": True,
                     "num_uses": 1 if role == lib.KEY_READ_ROLE else 0, **change}}


class FakeBao:
    """Stands for OpenBao behind urllib: records every request, answers from `routes`. An exception there is raised."""

    def __init__(self, routes=None, capabilities=("create", "update"), ttl=1500):
        self.requests, self.routes, self.capabilities, self.ttl = [], routes or {}, list(capabilities), ttl

    def open(self, request, timeout=None):
        body = json.loads(request.data) if request.data else None
        path = request.full_url.split("/v1/", 1)[1]
        self.requests.append({"method": request.get_method(), "path": path, "body": body,
                              "token": request.get_header("X-vault-token"), "url": request.full_url})
        if isinstance(self.routes.get(path), Exception):
            raise self.routes[path]
        if path in self.routes:
            status, answer = self.routes[path]
        elif path == "auth/token/lookup-self":
            status, answer = 200, {"data": {"ttl": self.ttl, "policies": ["relay-agent-iac-bootstrap"]}}
        elif path == "auth/kubernetes/login":
            status, answer = 200, login_answer(body["role"])
        elif path == "auth/token/revoke-self":
            status, answer = 204, None
        elif path == "sys/capabilities-self":
            status, answer = 200, {"data": {p: self.capabilities for p in body["paths"]}}
        elif path in provisioned():
            status, answer = 200, {"data": provisioned()[path]}
        elif "/data/" in path:
            status, answer = 200, {"data": {"version": 1}}
        else:
            status, answer = 404, {"errors": []}
        if status >= 400:
            raise urllib.error.HTTPError(request.full_url, status, "error", {}, io.BytesIO(json.dumps(answer).encode()))
        return FakeResponse(status, answer)


def run_main(argv, stdin_text="", opener=None):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = lib.main(argv, stdin=io.StringIO(stdin_text), opener=opener)
    return code, out.getvalue(), err.getvalue()


# ---- the plan --------------------------------------------------------------------------------------------------------

class PlanTest(unittest.TestCase):
    def setUp(self):
        self.raw = raw_plan()

    def refuses(self, needle):
        with self.assertRaises(lib.Refused) as caught:
            lib.check_plan(self.raw)
        self.assertIn(needle, str(caught.exception))

    def test_the_planner_s_output_is_accepted_unchanged(self):
        plan = lib.check_plan(self.raw)
        self.assertEqual([t["name"] for t in plan["tokens"]], ["iac-vm", "iac-sdn", "provider-test", "provider"])
        self.assertEqual(plan["host_pull"]["mirror_url"], "https://github.com/cchifor/ailab.git")
        self.assertEqual(len(plan["acls"]), len(self.raw["acls"]))

    def test_the_committed_files_make_a_plan(self):
        spec, vnets = relay_agent_identity.load(complete=True)
        plan = lib.check_plan(relay_agent_identity.plan(spec, vnets, agent_pins.load_yaml(relay_agent_identity.SITE)))
        self.assertEqual(plan["node"], "ai-node3")
        self.assertEqual(sorted(plan["networks"]), ["ai-node1", "ai-node2", "ai-node3"])

    def test_another_schema_or_an_unknown_key_is_refused(self):
        self.raw["schema"] = "relay-agent-identity-plan/2"
        self.refuses("schema")
        self.raw = raw_plan()
        self.raw["extra"] = 1
        self.refuses("does not know")

    def test_an_unset_value_is_refused_not_defaulted(self):
        for key, mutate in (
            ("expire_days", lambda p: p["tokens"][0].__setitem__("expire_days", None)),
            ("tag_pattern", lambda p: p["host_pull"].__setitem__("tag_pattern", None)),
            ("mirror_url", lambda p: p["host_pull"].__setitem__("mirror_url", None)),
            ("vmid band", lambda p: p["vmid_bands"][0].__setitem__("lower", None)),
            ("next_id", lambda p: p["next_id"].__setitem__("upper", None)),
            ("store.vm_disk_id", lambda p: p["store"].__setitem__("vm_disk_id", None)),
            ("store.size_gib", lambda p: p["store"].__setitem__("size_gib", None)),
            ("capacity.guests", lambda p: p["capacity"].__setitem__("guests", None)),
            ("networks.ai-node3", lambda p: p["networks"]["ai-node3"].__setitem__("cidr", None)),
            ("`node`", lambda p: p.__setitem__("node", None)),
            ("token_id", lambda p: p["tokens"][1].__setitem__("token_id", None)),
            ("openbao.path", lambda p: p["tokens"][1]["openbao"].__setitem__("path", None)),
        ):
            with self.subTest(key):
                self.raw = raw_plan()
                mutate(self.raw)
                self.refuses(key)

    def test_privileges_that_are_never_granted(self):
        for priv in ("Permissions.Modify", "VM.GuestAgent.Unrestricted", "VM.Console", "Datastore.Allocate",
                     "Pool.Allocate", "VM.Migrate", "User.Modify"):
            with self.subTest(priv):
                self.raw = raw_plan()
                self.raw["roles"][0]["privileges"].append(priv)
                self.refuses("never granted")

    def test_acl_paths_that_are_never_granted(self):
        for path in ("/", "/access", "/access/users", "/vms", "/nodes", "/pool", "/storage"):
            with self.subTest(path):
                self.raw = raw_plan()
                self.raw["acls"][0]["path"] = path
                with self.assertRaises(lib.Refused):
                    lib.check_plan(self.raw)

    def test_the_sdn_token_and_the_vm_token_stay_separate(self):
        role = next(r for r in self.raw["roles"] if r["id"] == "RelayIacVmDisk")
        role["privileges"].append("SDN.Allocate")
        self.refuses("separate")

    def test_one_user_per_token_and_only_the_pve_realm(self):
        self.raw["tokens"][1].update(user=self.raw["tokens"][0]["user"], token_id="second")
        self.refuses("one user per token")
        self.raw = raw_plan()
        self.raw["users"][0]["id"] = "relay-iac-vm@pam"
        self.refuses("@pve")

    def test_two_tokens_never_share_an_openbao_path(self):
        self.raw["tokens"][1]["openbao"] = dict(self.raw["tokens"][0]["openbao"])
        self.refuses("same OpenBao path")

    def test_the_tag_pattern_is_anchored_with_one_group(self):
        for pattern in ("sample-host-v([1-9][0-9]*)", "^sample-host-v[0-9]+$", "^(a)-(b)$", "^sample-host-v([0-9]+$"):
            with self.subTest(pattern):
                self.raw = raw_plan()
                self.raw["host_pull"]["tag_pattern"] = pattern
                self.refuses("tag_pattern")

    def test_next_id_must_not_hand_out_a_band_id(self):
        self.raw["next_id"] = {"lower": 100, "upper": 9150}
        self.refuses("next_id overlaps")

    def test_a_store_that_does_not_fit_its_cap_or_sits_on_a_shared_storage_is_refused(self):
        for change, needle in (({"pool_gib": 190}, "do not fit into size_gib"), ({"vg": "samplevg"}, "is cut from"),
                               ({"vm_disk_id": "local-lvm"}, "other guests are on"), ({"image_id": "qnap-nfs"}, "other guests are on"),
                               ({"pool": "image"}, "name of the image volume"), ({"vg": "a/b"}, "store.vg")):
            with self.subTest(change):
                self.raw = raw_plan()
                self.raw["store"].update(change)
                self.refuses(needle)

    def test_a_comment_cannot_smuggle_a_separator_into_a_step(self):
        self.raw["pools"][0]["comment"] = "a\x1fb"
        self.refuses("pool comment")


# ---- the commands ----------------------------------------------------------------------------------------------------

class StepsTest(unittest.TestCase):
    def setUp(self):
        self.plan = sample_plan()
        self.fresh = fresh_answers(self.plan)

    def identity(self, answers=None):
        return lib.identity_steps(self.plan, state_of(answers or self.fresh, self.plan), NOW)

    def test_identity_on_a_new_host_in_order(self):
        steps = self.identity()
        heads = [" ".join(s[1:4]) if s[0] == "run" else s[0] for s in steps]
        order = []
        for head in heads:
            if not order or order[-1] != head:
                order.append(head)
        # pools, roles, users, the next-id record and change, every user's ACL rows, then token by token: the mint, which
        # gives the token its rows and delivers it.
        # the store and its storages are in the middle: before any ACL row names a storage.
        store = [h for h in order if h.split()[0] in ("lvcreate", "install", "systemctl", "vgcreate", "empty", "mkfs.ext4", "pvesm")]
        self.assertEqual(order.index(store[-1]) + 1, order.index("save-next-id"))
        order = [h for h in order if h not in store]
        self.assertEqual(order, ["pveum pool add", "pveum role add", "pveum user add", "save-next-id",
                                 "pvesh set /cluster/options", "pveum acl modify", "mint"])
        self.assertEqual(sum(1 for s in steps if s[0] == "mint"), 4)
        self.assertEqual(sum(1 for s in steps if s[1:4] == ("pveum", "acl", "modify")), len(self.plan["acls"]))
        self.assertEqual(sum(len(s) - 9 for s in steps if s[0] == "mint"), 3 * len(self.plan["acls"]))

    def test_every_acl_row_is_set_for_the_user_and_for_the_token_with_the_plan_s_propagate(self):
        rows = [s for s in self.identity() if s[1:4] == ("pveum", "acl", "modify")]
        for mint in [s for s in self.identity() if s[0] == "mint"]:
            rows += [("run", "pveum", "acl", "modify", path, "--tokens", f"{mint[2]}!{mint[3]}", "--roles", role, "--propagate", flag)
                     for path, role, flag in zip(mint[9::3], mint[10::3], mint[11::3])]
        for row in self.plan["acls"]:
            token = next(t for t in self.plan["tokens"] if t["name"] == row["token"])
            flag = "1" if row["propagate"] else "0"
            self.assertIn(("run", "pveum", "acl", "modify", row["path"], "--users", token["user"],
                           "--roles", row["role"], "--propagate", flag), rows)
            self.assertIn(("run", "pveum", "acl", "modify", row["path"], "--tokens",
                           f"{token['user']}!{token['token_id']}", "--roles", row["role"], "--propagate", flag), rows)
        spreading = {s[4] for s in rows if s[-1] == "1"}
        self.assertEqual(spreading, {r["path"] for r in self.plan["acls"] if r["propagate"]})

    def test_a_mint_names_the_expiry_and_the_openbao_target_and_no_secret(self):
        mint = next(s for s in self.identity() if s[0] == "mint")
        self.assertEqual(mint[:9], ("mint", "iac-vm", "relay-iac-vm@pve", "iac", str(NOW + 90 * 86400),
                                    "relay agent VMs: iac-vm", "af", "relay-agent-iac/pve-vm", "api_token"))

    def test_a_token_whose_delivery_was_not_confirmed_is_replaced_and_only_that_one(self):
        """The run was cut off after `pveum user token add`. That the token exists does not say that OpenBao has it."""
        full_id, answers = "relay-iac-vm@pve!iac", applied_answers(self.plan)
        made = NOW + 90 * 86400   # the end date apply() gave it, which is what the record holds
        for run in (lambda state: lib.identity_steps(self.plan, state, NOW + 7),
                    lambda state: lib.rotate_steps(self.plan, state, "iac-vm", False, NOW + 7)):
            steps = [s for s in run(state_of(answers, self.plan, pending={full_id: made})) if s[0] in ("run", "mint")]
            self.assertEqual(steps[0], ("run", "pveum", "user", "token", "remove", "relay-iac-vm@pve", "iac"))
            self.assertEqual((steps[1][0], len(steps)), ("mint", 2))
            again = apply(answers, self.plan, steps)
            self.assertEqual([s[0] for s in self.identity(with_permissions(again, self.plan))], ["note"] * 4)
            # A token of that name with another end date is not the one the cut-off run made.
            with self.assertRaisesRegex(lib.Refused, "is left alone"):
                run(state_of(answers, self.plan, pending={full_id: made + 1}))
        # Recorded and never made: made now.
        fresh = [s for s in lib.identity_steps(self.plan, state_of(self.fresh, self.plan, pending={full_id: made}), NOW) if s[0] == "mint"]
        self.assertEqual(len(fresh), 4)
        problems = lib.verify(self.plan, state_of(answers, self.plan, pending={full_id: made}), NOW)
        self.assertEqual(problems, [f"token {full_id}: no run confirmed that OpenBao has it (run identity again)"])
        with self.assertRaisesRegex(lib.Refused, "not confirmed"):   # and nothing is retired on the strength of it
            lib.rotate_steps(self.plan, state_of(answers, self.plan, pending={full_id: made}), "iac-vm", True, NOW)

    def test_identity_is_idempotent(self):
        again = self.identity(applied_answers(self.plan))
        self.assertEqual([s[0] for s in again], ["note"] * 4, again)   # "exists, not minted again", four times

    def test_a_drifted_role_is_set_back_and_a_stale_row_is_removed(self):
        answers = applied_answers(self.plan)
        role = next(r for r in answers["roles"] if r["roleid"] == "RelayIacVmDisk")
        role["privs"] += ",VM.Console"
        answers["acl"].append({"path": "/vms/123", "type": "token", "ugid": "relay-vm@pve!agent",
                               "roleid": "RelayAgentVmTemplate", "propagate": 0})
        steps = [s for s in self.identity(answers) if s[0] == "run"]
        self.assertEqual(steps, [
            ("run", "pveum", "role", "modify", "RelayIacVmDisk", "--privs", "Datastore.AllocateSpace,Datastore.Audit",
             "--append", "0"),
            ("run", "pveum", "acl", "delete", "/vms/123", "--tokens", "relay-vm@pve!agent", "--roles",
             "RelayAgentVmTemplate"),
        ])

    def test_the_template_s_rows_move_from_its_vmid_to_its_pool(self):
        """A host as the plan before this one left it, with the template and with the test VM or without: eight changes and no
        moment without a row."""
        before = copy.deepcopy(self.plan)
        before["acls"] = [{**row, "path": "/vms/9300"} if row["role"] == "RelayAgentVmTemplate" else row for row in before["acls"]]
        principals = [("--users", "relay-vm-test@pve"), ("--users", "relay-vm@pve"),
                      ("--tokens", "relay-vm-test@pve!agent"), ("--tokens", "relay-vm@pve!agent")]
        for guests in ((9300,), (9300, 9200)):
            with self.subTest(guests):
                answers = applied_answers(before)
                answers["resources"] += [{"type": "qemu", "vmid": vmid, "node": "ai-node3", "pool": "relay-agent-vms-build"}
                                         for vmid in guests]
                self.assertEqual(lib.preflight(self.plan, state_of(answers, self.plan)), [])
                steps = [step for step in self.identity(answers) if step[0] != "note"]
                self.assertCountEqual(steps, [
                    *(("run", "pveum", "acl", "modify", "/pool/relay-agent-vms-build", kind, who, "--roles",
                       "RelayAgentVmTemplate", "--propagate", "0") for kind, who in principals),
                    *(("run", "pveum", "acl", "delete", "/vms/9300", kind, who, "--roles", "RelayAgentVmTemplate")
                      for kind, who in principals),
                ])
                verbs = [step[3] for step in steps]
                self.assertEqual(verbs, sorted(verbs, reverse=True), "the new rows are there before an old one goes")
                after = with_permissions(apply(answers, self.plan, steps), self.plan)
                self.assertEqual(lib.verify(self.plan, state_of(after, self.plan), NOW), [])

    def test_a_move_that_stopped_is_finished_by_a_repeat_and_after_a_new_image_too(self):
        """The same move with only its first changes made, from none to seven. Each token still has its rights on the template, `verify`
        is not empty, and the next run makes the rest and nothing else. Then a new image: Proxmox deletes the rows on the VMID with the
        VM. A token without both of its rows on the pool has no right on the new one, no token has another right, and the next run sets
        the missing rows and does nothing else."""
        old, new, rights = "/vms/9300", "/pool/relay-agent-vms-build", {"VM.Clone", "VM.Audit"}
        before = copy.deepcopy(self.plan)
        before["acls"] = [{**row, "path": old} if row["role"] == "RelayAgentVmTemplate" else row for row in before["acls"]]
        providers = {"provider-test": "relay-vm-test@pve", "provider": "relay-vm@pve"}

        def left(answers):
            return [step for step in self.identity(answers) if step[0] != "note"]

        def problems(answers):
            return lib.verify(self.plan, state_of(answers, self.plan), NOW)

        for guests in ((9300,), (9300, 9200)):
            host = applied_answers(before)
            host["resources"] += [{"type": "qemu", "vmid": vmid, "node": "ai-node3", "pool": "relay-agent-vms-build"} for vmid in guests]
            steps = left(host)
            self.assertEqual(len(steps), 8)
            for made in range(8):
                with self.subTest(guests=guests, made=made):
                    stopped = permissions_of_the_rows(apply(host, self.plan, steps[:made]), self.plan)
                    for token in providers:
                        self.assertEqual(set(stopped[f"permissions.{token}"].get(old, ())), rights)
                    self.assertEqual(lib.preflight(self.plan, state_of(stopped, self.plan)), [])
                    self.assertNotEqual(problems(stopped), [])
                    self.assertEqual(left(stopped), steps[made:])

                    replaced = {**stopped, "acl": [row for row in stopped["acl"] if row["path"] != old]}
                    replaced = permissions_of_the_rows(replaced, self.plan)
                    missing = [step for step in steps[made:] if step[3] == "modify"]
                    self.assertEqual({step[4] for step in missing}, {new} if made < 4 else set())
                    for token, user in providers.items():
                        lacks = any(step[6] in (user, f"{user}!agent") for step in missing)
                        self.assertEqual(set(replaced[f"permissions.{token}"].get(old, ())), set() if lacks else rights)
                    self.assertEqual(left(replaced), missing)
                    said = problems(replaced)
                    self.assertEqual(bool(said), bool(missing))
                    self.assertCountEqual([text for text in said if ": no ACL " in text], [
                        f"{step[5][2:-1]} {step[6]}: no ACL RelayAgentVmTemplate on {new}" for step in missing])
                    self.assertEqual(problems(permissions_of_the_rows(apply(replaced, self.plan, missing), self.plan)), [])

    def test_a_row_with_the_wrong_propagate_is_set_again(self):
        answers = applied_answers(self.plan)
        row = next(r for r in answers["acl"] if r["path"] == "/pool/relay-agent-vms" and r["type"] == "token")
        row["propagate"] = 1
        steps = [s for s in self.identity(answers) if s[0] == "run"]
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0][-2:], ("--propagate", "0"))

    def test_no_step_ever_names_a_guest_command(self):
        answers = applied_answers(self.plan)
        every = self.identity() + lib.teardown_steps(self.plan, state_of(answers, self.plan, {"value": None}))
        for step in every:
            if step[0] == "run":
                self.assertIn(step[1], ("pveum", "pvesm", "pvesh", "lvcreate", "vgcreate", "mkfs.ext4", "systemctl",
                                        "lvremove"), step)
                self.assertNotIn("qm", step)
                if step[1] == "pvesh":
                    self.assertEqual(step[2:4], ("set", "/cluster/options"), step)

    def test_rotate_needs_a_new_token_id(self):
        applied = state_of(applied_answers(self.plan), self.plan)
        with self.assertRaises(lib.Refused) as caught:
            lib.rotate_steps(self.plan, applied, "iac-vm", False, NOW)
        self.assertIn("NEW token id", str(caught.exception))
        with self.assertRaises(lib.Refused):
            lib.rotate_steps(self.plan, applied, "nobody", False, NOW)

    def test_rotate_mints_the_new_id_and_retire_removes_only_the_old_one(self):
        answers = applied_answers(self.plan)
        raw = raw_plan()
        raw["tokens"][0]["token_id"] = "iac-2"
        plan2 = lib.check_plan(raw)
        steps = lib.rotate_steps(plan2, state_of(answers, plan2), "iac-vm", False, NOW)
        self.assertEqual(steps[0][:4], ("mint", "iac-vm", "relay-iac-vm@pve", "iac-2"))
        own_rows = [r for r in plan2["acls"] if r["token"] == "iac-vm"]
        self.assertEqual((len(steps), len(steps[0])), (1, 9 + 3 * len(own_rows)))
        with self.assertRaises(lib.Refused):   # nothing to retire before the new one exists
            lib.rotate_steps(plan2, state_of(answers, plan2), "iac-vm", True, NOW)
        after = apply(answers, plan2, steps)
        # The first half of a rotation ends well: the token before it is still there, and only there.
        state = state_of(with_permissions(after, plan2), plan2)
        self.assertEqual(lib.verify(plan2, state, NOW, "iac-vm"), [])
        self.assertEqual(len(lib.verify(plan2, state, NOW)), 1)
        self.assertEqual(len(lib.verify(plan2, state, NOW, "iac-sdn")), 1)
        for lacking in ("a row", "time"):   # the new one cannot do the work of the old one: the old one stays
            with self.subTest(lacking), self.assertRaisesRegex(lib.Refused, "has expired or has not all of its rights"):
                weak = copy.deepcopy(after)
                if lacking == "a row":
                    weak["acl"].remove(next(r for r in weak["acl"] if r["ugid"] == "relay-iac-vm@pve!iac-2"))
                lib.rotate_steps(plan2, state_of(weak, plan2), "iac-vm", True, NOW + (0 if lacking == "a row" else 91 * 86400))
        retire = lib.rotate_steps(plan2, state_of(after, plan2), "iac-vm", True, NOW)
        self.assertEqual(retire[-1], ("run", "pveum", "user", "token", "remove", "relay-iac-vm@pve", "iac"))
        self.assertTrue(all("relay-iac-vm@pve!iac" in s for s in retire[:-1]))
        self.assertFalse(any("relay-iac-vm@pve!iac-2" in s for s in retire))
        self.assertEqual(len(retire), 1 + len(own_rows))

    def test_teardown_reverses_identity_and_leaves_nothing_of_the_plan(self):
        answers = applied_answers(self.plan)
        steps = lib.teardown_steps(self.plan, state_of(answers, self.plan, {"value": {"lower": 100, "upper": 999999}}))
        self.assertFalse([s for s in steps if s[0] == "blocked"], steps)
        self.assertEqual(steps[-1], ("run", "pvesh", "set", "/cluster/options", "--next-id", "lower=100,upper=999999"))
        after = apply(answers, self.plan, steps)
        self.assertEqual(after["users"], self.fresh["users"])
        self.assertEqual(after["roles"], self.fresh["roles"])
        self.assertEqual(after["pools"], self.fresh["pools"])
        self.assertEqual(after["acl"], self.fresh["acl"])
        self.assertEqual(lib.teardown_steps(self.plan, state_of(after, self.plan)), [])   # and it is idempotent

    def test_teardown_without_an_earlier_next_id_deletes_the_option(self):
        steps = lib.teardown_steps(self.plan, state_of(applied_answers(self.plan), self.plan, {"value": None}))
        self.assertEqual(steps[-1], ("run", "pvesh", "set", "/cluster/options", "--delete", "next-id"))

    def test_teardown_removes_nothing_while_a_guest_of_this_work_exists(self):
        """In a pool of the plan, or in a VMID band and in no pool. Its tokens are what destroys it."""
        band = self.plan["vmid_bands"][0]["lower"]
        for guest in ({"vmid": 9200, "pool": "relay-agent-vms-build"}, {"vmid": band}):
            with self.subTest(guest):
                answers = applied_answers(self.plan)
                answers["resources"].append({"type": "qemu", "node": "ai-node3", **guest})
                with self.assertRaisesRegex(lib.Refused, str(guest["vmid"])):
                    lib.teardown_steps(self.plan, state_of(answers, self.plan, {"value": None}))

    def test_teardown_leaves_a_role_somebody_else_holds_and_an_unrecorded_next_id(self):
        answers = applied_answers(self.plan)
        answers["acl"].append({"path": "/pool/x", "type": "user", "ugid": "other@pve", "roleid": "RelayIacVmNet",
                               "propagate": 0})
        steps = lib.teardown_steps(self.plan, state_of(answers, self.plan))
        self.assertNotIn(("run", "pveum", "role", "delete", "RelayIacVmNet"), steps)
        blocked = [s[1] for s in steps if s[0] == "blocked"]
        self.assertTrue(any("RelayIacVmNet" in b and "other@pve" in b for b in blocked), blocked)
        self.assertTrue(any("next-id" in b for b in blocked), blocked)

    def test_what_somebody_else_made_under_a_name_of_the_plan_is_neither_changed_nor_removed(self):
        """A user, a token, a pool, a role: before the first change for identity, and left in place by teardown."""
        def user(answers):
            return next(u for u in answers["users"] if u["userid"] == "relay-vm@pve")

        def holds_a_role(answers):
            answers["acl"].append({"path": "/pool/x", "type": "group", "ugid": "ops", "roleid": "RelayAgentVmBridge", "propagate": 0})

        for change, kept, needle in (
                (lambda a: user(a).__setitem__("comment", "somebody's"), "relay-vm@pve", "the user relay-vm@pve"),
                (lambda a: user(a).pop("comment"), "relay-vm@pve", "the user relay-vm@pve"),
                (lambda a: user(a)["tokens"].append({"tokenid": "mine", "privsep": 1, "expire": 0}), "relay-vm@pve", "tokens ['mine']"),
                (lambda a: a["pools"][-1].__setitem__("comment", "x"), "relay-agent-vms-build", "the pool relay-agent-vms-build"),
                (holds_a_role, "RelayAgentVmBridge", "granted to ['ops']")):
            with self.subTest(needle):
                answers = applied_answers(self.plan)
                change(answers)
                state = state_of(answers, self.plan, {"value": None})
                self.assertTrue(any(needle in p for p in lib.preflight(self.plan, state)), lib.preflight(self.plan, state))
                self.assertTrue(any(needle in p for p in lib.verify(self.plan, state, NOW)))
                steps = lib.teardown_steps(self.plan, state)
                self.assertTrue(any(needle in s[1] for s in steps if s[0] == "blocked"), steps)
                self.assertFalse([s for s in steps if s[0] == "run" and "acl" not in s and any(f.split("!")[0] == kept for f in s)], steps)
        # A role with other privileges than the plan's is not known to be ours either. While an account of ours holds it, it
        # is ours, and a changed plan changes it.
        answers = applied_answers(self.plan)
        next(r for r in answers["roles"] if r["roleid"] == "RelayIacSdn")["privs"] = "SDN.Audit"
        steps = lib.teardown_steps(self.plan, state_of(answers, self.plan, {"value": None}))
        self.assertNotIn(("run", "pveum", "role", "delete", "RelayIacSdn"), steps)
        self.assertEqual(lib.preflight(self.plan, state_of(answers, self.plan)), [])
        answers = copy.deepcopy(self.fresh)
        answers["roles"].append({"roleid": "RelayIacSdn", "privs": "SDN.Audit"})
        self.assertEqual(lib.preflight(self.plan, state_of(answers, self.plan)),
                         ["the role RelayIacSdn exists and was not made by this bootstrap: it has other privileges than the plan's, "
                          "and nobody holds it"])

    # ---- the store: a hard cap (owner decision D23) ----

    def store_steps(self, answers=None):
        return lib.store_steps(self.plan, state_of(answers or self.fresh, self.plan))

    def test_the_store_is_one_fixed_volume_and_everything_else_is_inside_it(self):
        self.assertEqual(self.store_steps(), [
            ("run", "lvcreate", "--yes", "--type", "thin", "--virtualsize", "200G", "--thinpool", "samplepool", "--name",
             "relay-agent-store", "samplevg"),
            ("install", "relay-agent-store", "/usr/local/sbin/relay-agent-store", "0755"),
            ("install", "relay-agent-store.service", "/etc/systemd/system/relay-agent-store.service", "0644"),
            ("run", "systemctl", "daemon-reload"),
            ("run", "systemctl", "enable", "relay-agent-store.service"),
            ("run", "systemctl", "reload-or-restart", "relay-agent-store.service"),
            ("run", "vgcreate", "samplestore", "/dev/mapper/relayagentstore"),
            ("run", "lvcreate", "--yes", "--type", "thin-pool", "--size", "186G", "--poolmetadatasize", "1G", "--zero", "y",
             "--name", "sampledisks", "samplestore"),
            ("run", "lvcreate", "--yes", "--type", "linear", "--size", "10G", "--name", "image", "samplestore"),
            ("empty", "/dev/samplestore/image"),
            ("run", "mkfs.ext4", "-q", "-L", "relay-agent-img", "/dev/samplestore/image"),
            ("run", "systemctl", "reload-or-restart", "relay-agent-store.service"),
            ("run", "pvesm", "add", "lvmthin", "sample-thin", "--vgname", "samplestore", "--thinpool", "sampledisks",
             "--content", "images", "--nodes", "ai-node3"),
            ("run", "pvesm", "add", "dir", "sample-dir", "--path", "/var/lib/relay-agent-image", "--content",
             "import,snippets", "--is_mountpoint", "yes", "--nodes", "ai-node3"),
        ])
        # Only the first command touches a volume group that exists, and its size is the cap of identity.yaml.
        self.assertEqual([s for s in self.store_steps() if s[-1] == "samplevg"], self.store_steps()[:1])

    def finish_store(self, answers):
        """As the script does it: the steps, and once more when they end in a second look."""
        first = self.store_steps(answers)
        answers = apply(answers, self.plan, first)
        second = self.store_steps(answers) if first and first[-1][0] == "reread" else []
        self.assertNotIn("reread", [s[0] for s in second])
        return first + second, apply(answers, self.plan, second)

    def test_an_interrupted_store_is_finished_from_where_it_stopped(self):
        whole = self.store_steps()
        for booted in (False, True):   # and after a boot at which the store was not mapped
            for done in range(len(whole) + 1):
                with self.subTest(done=done, booted=booted):
                    answers = apply(self.fresh, self.plan, whole[:done])
                    if booted:
                        unmap(answers, self.plan["store"])
                    rest, finished = self.finish_store(answers)
                    self.assertEqual(self.store_steps(finished), [])
                    self.assertIn("file.enabled", finished, "the store comes up at the next boot")
                    self.assertEqual(finished["storage"], apply(self.fresh, self.plan, whole)["storage"])
                    # Before anything is made in the store, the unit's script has looked at what is mapped.
                    inside = [i for i, s in enumerate(rest) if s[1] in ("vgcreate", "lvcreate", "mkfs.ext4") and s[-1] != "samplevg"]
                    if inside:
                        self.assertIn(("run", "systemctl", "reload-or-restart", "relay-agent-store.service"), rest[:inside[0]])
                    # Nothing that exists is made or formatted a second time.
                    for step in rest:
                        if step[1] in ("lvcreate", "vgcreate", "mkfs.ext4", "pvesm"):
                            self.assertNotIn(step, whole[:done])

    def test_nothing_is_made_in_a_store_that_cannot_be_seen_or_holds_something_else(self):
        answers = applied_answers(self.plan)
        unmap(answers, self.plan["store"])
        self.assertEqual([s[:2] for s in self.store_steps(answers)],
                         [("run", "systemctl"), ("reread", "what is in the store, now that it is mapped")])
        for name, rows, needle in (
                ("lsblk", {"path": lib.STORE_DEVICE, "fstype": "xfs"}, "holds xfs, not the volume group samplestore"),
                ("pvs", {"pv_name": lib.STORE_DEVICE, "vg_name": "other"}, "holds other, not the volume group samplestore")):
            with self.subTest(needle):
                held = apply(self.fresh, self.plan, self.store_steps()[:1])
                (held[name]["blockdevices"] if name == "lsblk" else held[name]["report"][0]["pv"]).append(rows)
                self.assertTrue(any(needle in p for p in lib.preflight(self.plan, state_of(held, self.plan))))

    def test_the_unit_and_the_script_are_rendered_and_a_changed_one_is_replaced(self):
        answers = applied_answers(self.plan)
        answers["file.relay-agent-store.service"] += "# edited by hand\n"
        steps = self.store_steps(answers)
        self.assertEqual([s[:2] for s in steps], [("install", "relay-agent-store.service"), ("run", "systemctl"),
                                                  ("run", "systemctl"), ("run", "systemctl")])
        unit = lib.store_files(self.plan)["relay-agent-store.service"]
        for line in ("Environment=RELAY_AGENT_STORE_LV=samplevg/relay-agent-store", "Environment=RELAY_AGENT_STORE_VG=samplestore",
                     "ExecStart=/usr/local/sbin/relay-agent-store start", "Before=pvedaemon.service pvestatd.service pve-guests.service"):
            self.assertIn(line + "\n", unit)
        # The host boots without it: nothing requires the unit, and it has an end.
        self.assertNotIn("RequiredBy", unit)
        self.assertIn("TimeoutStartSec=", unit)
        self.assertEqual(lib.store_files(self.plan)["relay-agent-store"],
                         (ROOT / "scripts/relay-agent-store.sh").read_text(encoding="utf-8"))

    def test_the_store_goes_only_when_no_guest_and_no_other_volume_is_in_it(self):
        answers = applied_answers(self.plan)
        gone = lib.store_teardown_steps(self.plan, state_of(answers, self.plan))
        self.assertEqual(gone, [
            ("run", "systemctl", "reload-or-restart", "relay-agent-store.service"),   # refuses what is not this volume
            ("run", "pvesm", "remove", "sample-dir"), ("run", "pvesm", "remove", "sample-thin"),
            ("run", "systemctl", "disable", "--now", "relay-agent-store.service"),
            ("run", "lvremove", "--yes", "samplevg/relay-agent-store"),
            ("uninstall", "/usr/local/sbin/relay-agent-store"),
            ("uninstall", "/etc/systemd/system/relay-agent-store.service"),
            ("run", "systemctl", "daemon-reload"),
        ])
        for holder in ("a guest", "a volume"):
            with self.subTest(holder):
                held = copy.deepcopy(answers)
                if holder == "a guest":
                    held["resources"].append({"vmid": 9300, "type": "qemu", "node": "ai-node3", "pool": ""})
                else:
                    held["lvs"]["report"][0]["lv"].append({"vg_name": "samplestore", "lv_name": "vm-9100-disk-0",
                                                           "lv_size": "1", "pool_lv": "sampledisks", "zero": ""})
                kept = lib.store_teardown_steps(self.plan, state_of(held, self.plan))
                self.assertEqual([s[0] for s in kept], ["blocked"], kept)

    def test_a_store_that_is_not_the_plan_s_or_cannot_be_read_is_not_torn_down(self):
        def volume(answers, name):
            return next(lv for lv in answers["lvs"]["report"][0]["lv"] if lv["lv_name"] == name)

        def storage(answers, name):
            return next(s for s in answers["storage"] if s["storage"] == name)

        def no_group(answers):
            answers["pvs"]["report"][0]["pv"].pop()
            answers["lsblk"]["blockdevices"][-2]["fstype"] = None

        for needle, change in (
                ("not a volume of the pool", lambda a: volume(a, "relay-agent-store").__setitem__("pool_lv", "")),
                ("the store is 100 GiB", lambda a: volume(a, "relay-agent-store").__setitem__("lv_size", str(100 * lib.GIB))),
                ("samplestore/image is 11 GiB", lambda a: volume(a, "image").__setitem__("lv_size", str(11 * lib.GIB))),
                ("path '/srv'", lambda a: storage(a, "sample-dir").__setitem__("path", "/srv")),
                ("vgname 'pve'", lambda a: storage(a, "sample-thin").__setitem__("vgname", "pve")),
                ("is not installed", lambda a: a.pop("file.relay-agent-store.service")),
                ("what it holds is not known", no_group)):
            with self.subTest(needle):
                answers = applied_answers(self.plan)
                change(answers)
                kept = lib.store_teardown_steps(self.plan, state_of(answers, self.plan))
                self.assertEqual([s[0] for s in kept], ["blocked"], kept)
                self.assertIn(needle, kept[0][1])
        # Not mapped: it is mapped, and what is in it is read, before anything of it goes. Here a disk without a VM is in it.
        answers = applied_answers(self.plan)
        answers["lvs"]["report"][0]["lv"].append({"vg_name": "samplestore", "lv_name": "vm-9100-disk-0", "lv_size": "1", "pool_lv": "sampledisks"})
        unmap(answers, self.plan["store"])
        first = lib.store_teardown_steps(self.plan, state_of(answers, self.plan))
        self.assertEqual([s[:3] for s in first], [("run", "systemctl", "reload-or-restart"),
                                                  ("reread", "what is in the store, now that it is mapped")])
        then = lib.store_teardown_steps(self.plan, state_of(apply(answers, self.plan, first), self.plan))
        self.assertEqual([s[0] for s in then], ["blocked"])
        self.assertIn("vm-9100-disk-0", then[0][1])

    def test_a_teardown_that_was_cut_off_is_finished(self):
        answers = applied_answers(self.plan)
        whole = lib.teardown_steps(self.plan, state_of(answers, self.plan, {"value": None}))
        for done in range(len(whole) + 1):
            with self.subTest(done):
                rest = apply(answers, self.plan, whole[:done])
                for _look in range(2):
                    rest = apply(rest, self.plan, lib.teardown_steps(self.plan, state_of(rest, self.plan, {"value": None})))
                self.assertEqual([rest[k] for k in ("users", "roles", "pools", "acl", "lvs", "pvs", "storage")],
                                 [self.fresh[k] for k in ("users", "roles", "pools", "acl", "lvs", "pvs", "storage")])

    def test_without_the_node_s_volumes_no_store_step_is_derived(self):
        state = state_of(self.fresh, self.plan)
        state["store"] = None   # as on another host
        for call in (lib.store_steps, lib.store_teardown_steps, lib.store_problems):
            with self.assertRaises(lib.Refused) as caught:
                call(self.plan, state)
            self.assertIn("run this on ai-node3", str(caught.exception))

    def test_a_step_line_keeps_an_empty_field(self):
        code, out, _ = run_main(["plan-check"], json.dumps(raw_plan()))
        self.assertEqual(code, 0)
        out_stream = io.StringIO()
        with redirect_stdout(out_stream):
            lib._emit([("run", "pveum", "pool", "add", "p", "--comment", "")])
        self.assertEqual(out_stream.getvalue(), "run\x1fpveum\x1fpool\x1fadd\x1fp\x1f--comment\x1f\n")
        with self.assertRaises(lib.Refused):
            lib._emit([("note", "a\nb")])


# ---- preflight and verify --------------------------------------------------------------------------------------------

class ReadBackTest(unittest.TestCase):
    def setUp(self):
        self.plan = sample_plan()
        self.applied = applied_answers(self.plan)

    def verify(self, answers=None):
        return lib.verify(self.plan, state_of(answers or self.applied, self.plan), NOW)

    def test_a_bootstrapped_host_verifies_clean(self):
        self.assertEqual(self.verify(), [])

    def test_a_new_host_does_not_verify(self):
        problems = lib.verify(self.plan, state_of(with_permissions(fresh_answers(self.plan), self.plan), self.plan), NOW)
        self.assertTrue(any("pool relay-agent-vms is missing" in p for p in problems))
        self.assertTrue(any("user relay-iac-vm@pve is missing" in p for p in problems))
        to_do = [p.split("`")[1].split()[0] for p in problems if "is still to do" in p]
        self.assertEqual(to_do, ["lvcreate", "relay-agent-store", "relay-agent-store.service", "systemctl", "systemctl", "systemctl",
                                 "vgcreate", "lvcreate", "lvcreate", "mkfs.ext4", "systemctl"])

    def test_each_difference_is_named(self):
        def drop_row(a):
            a["acl"] = [r for r in a["acl"] if not (r["ugid"] == "relay-iac-vm@pve!iac" and r["path"].startswith("/storage/sample-thin"))]

        def token_of(a, user):
            return next(u for u in a["users"] if u["userid"] == user)["tokens"][0]

        cases = (
            ("no ACL RelayIacVmDisk on /storage/sample-thin", drop_row),
            ("is not in the plan", lambda a: a["acl"].append(
                {"path": "/vms/4001", "type": "token", "ugid": "relay-vm@pve!agent", "roleid": "RelayAgentVmPool", "propagate": 0})),
            ("has propagate 1", lambda a: next(r for r in a["acl"] if r["ugid"] == "relay-vm@pve" and r["path"].startswith("/pool/")).__setitem__("propagate", 1)),
            ("NOT privilege-separated", lambda a: token_of(a, "relay-vm@pve").__setitem__("privsep", 0)),
            ("never expires", lambda a: token_of(a, "relay-vm@pve").__setitem__("expire", 0)),
            ("has expired", lambda a: token_of(a, "relay-vm@pve").__setitem__("expire", NOW - 1)),
            ("tokens outside the plan", lambda a: next(u for u in a["users"] if u["userid"] == "relay-vm@pve")["tokens"].append({"tokenid": "old", "privsep": 1, "expire": NOW + 9})),
            ("role RelayIacSdn: extra ['Sys.Audit']", lambda a: next(r for r in a["roles"] if r["roleid"] == "RelayIacSdn").__setitem__("privs", "SDN.Allocate,SDN.Audit,Sys.Audit")),
            ("is in groups", lambda a: next(u for u in a["users"] if u["userid"] == "relay-vm@pve").__setitem__("groups", "admins")),
            ("effective extra ['VM.Console']", lambda a: a["permissions.provider"]["/pool/relay-agent-vms"].__setitem__("VM.Console", 0)),
            ("outside the plan", lambda a: a["permissions.provider"].__setitem__("/", {"Sys.Audit": 1})),
            ("outside the plan", lambda a: a["permissions.provider"].__setitem__("/vms/9100", {"VM.Console": 0})),
            # a pool grant reaches every member of the pool: a guest that is not the plan's and a storage are findings
            ("holds ['VM.Audit'] on /vms/4001", lambda a: a["permissions.provider"].__setitem__("/vms/4001", {"VM.Audit": 0})),
            ("holds ['VM.Audit'] on /storage/local", lambda a: a["permissions.provider"].__setitem__("/storage/local", {"VM.Audit": 0})),
            # ... and so is a right on a guest of the plan that the token has on another pool only
            *((f"holds ['{right}'] on /vms/{vmid}",
               lambda a, right=right, vmid=vmid: a["permissions.provider"].__setitem__(f"/vms/{vmid}", {right: 0}))
              for vmid in (9300, 9200) for right in ("VM.PowerMgmt", "VM.Allocate")),
            ("were not read", lambda a: a.pop("permissions.iac-sdn")),
            ("next-id is", lambda a: a["options"].__setitem__("next-id", "lower=100,upper=999999")),
        )
        for needle, mutate in cases:
            with self.subTest(needle):
                answers = copy.deepcopy(self.applied)
                mutate(answers)
                problems = self.verify(answers)
                self.assertTrue(any(needle in p for p in problems), problems)

    def test_what_a_grant_implies_is_not_a_difference(self):
        answers = copy.deepcopy(self.applied)
        # a member of the pool, and the VNet under the zone the VM token's propagating row names
        answers["permissions.provider"]["/vms/9100"] = {"VM.Audit": 0, "VM.PowerMgmt": 0}
        for vmid in (9300, 9200):
            answers["permissions.provider"][f"/vms/{vmid}"] = {"VM.Audit": 0, "VM.Clone": 0}
        answers["permissions.iac-vm"]["/vms/9200"] = {"VM.Audit": 0, "VM.PowerMgmt": 0}
        answers["permissions.iac-vm"]["/sdn/zones/agentz3/agentv3"] = {"SDN.Use": 1, "SDN.Audit": 1}
        self.assertEqual(self.verify(answers), [])

    def test_what_the_provider_tokens_hold_on_each_guest(self):
        """What a token holds on a guest comes from the rows on the guest's VMID and from those on its pool. Proxmox deletes the
        first together with the guest. The row on the build pool is there while an image is built, when it is a template, and
        for the image after it. It reaches the test VM too, as long as there is one: to clone it and to look, and no more."""
        roles = {role["id"]: set(role["privileges"]) for role in self.plan["roles"]}
        building = {9300: "relay-agent-vms-build"}
        estate = {**building, 9100: "relay-agent-vms", 4001: "existing-pool"}
        with_the_test_vm = {**estate, 9200: "relay-agent-vms-build"}

        def holds(rows, guests):
            found = {vmid: set().union(*(roles[role] for path, role in rows if path in (f"/vms/{vmid}", f"/pool/{pool}")))
                     for vmid, pool in guests.items()}
            return {vmid: rights for vmid, rights in found.items() if rights}

        def after_a_new_image(rows):
            return [(path, role) for path, role in rows if path != "/vms/9300"]

        for name in ("provider-test", "provider"):
            with self.subTest(name):
                rows = [(row["path"], row["role"]) for row in self.plan["acls"] if row["token"] == name]
                look_and_clone, agents = {"VM.Clone", "VM.Audit"}, roles["RelayAgentVmPool"]
                self.assertEqual(holds(rows, building), {9300: look_and_clone})
                self.assertEqual(holds(after_a_new_image(rows), building), {9300: look_and_clone})
                self.assertEqual(holds(rows, estate), {9300: look_and_clone, 9100: agents})
                self.assertEqual(holds(rows, with_the_test_vm), {9300: look_and_clone, 9200: look_and_clone, 9100: agents})
                # A listing names a guest's pool only with Pool.Audit on it: nothing of the build pool counts as an agent VM.
                self.assertEqual([vmid for vmid, rights in holds(rows, with_the_test_vm).items() if "Pool.Audit" in rights], [9100])
                # The row by VMID, which this one replaces: gone with the first new image.
                by_vmid = [("/vms/9300", role) if path == "/pool/relay-agent-vms-build" else (path, role) for path, role in rows]
                self.assertEqual((holds(by_vmid, building), holds(after_a_new_image(by_vmid), building)), ({9300: look_and_clone}, {}))

    def test_preflight_passes_a_sound_host_and_names_what_is_missing(self):
        fresh = fresh_answers(self.plan)
        self.assertEqual(lib.preflight(self.plan, state_of(fresh, self.plan)), [])
        cases = (
            ("does not know ['VM.GuestAgent.FileWrite']", lambda a: a["administrator"].pop("VM.GuestAgent.FileWrite")),
            ("node ai-node2 is not in this cluster", lambda a: a["nodes"].pop(1)),
            ("storage sample-dir exists and is of type nfs", lambda a: a["storage"].append({"storage": "sample-dir", "type": "nfs"})),
            ("storage sample-thin exists with thinpool 'data'", lambda a: a["storage"].append(
                {"storage": "sample-thin", "type": "lvmthin", "vgname": "samplestore", "thinpool": "data", "content": "images",
                 "nodes": "ai-node3"})),
            # memory and thin pool (identity.yaml, capacity)
            ("of memory available", lambda a: a["node_status"]["memory"].__setitem__("available", 12 * lib.GIB - 1)),
            ("full with the store (200 GiB) in use", lambda a: a["thinpools"][0].__setitem__("used", 601 * lib.GIB)),
            ("the metadata of samplevg/samplepool is 90 % full", lambda a: a["thinpools"][0].__setitem__("metadata_used", 9 * lib.GIB)),
            # what is there under the store's names
            ("a volume group samplestore exists", lambda a: a["pvs"]["report"][0]["pv"].append(
                {"pv_name": "/dev/sdz", "vg_name": "samplestore"})),
            ("the store is 100 GiB and the plan says 200", lambda a: a["lvs"]["report"][0]["lv"].append(
                {"vg_name": "samplevg", "lv_name": "relay-agent-store", "lv_size": str(100 * lib.GIB), "pool_lv": "samplepool"})),
            ("is not a volume of the pool", lambda a: a["lvs"]["report"][0]["lv"].append(
                {"vg_name": "samplevg", "lv_name": "relay-agent-store", "lv_size": str(200 * lib.GIB), "pool_lv": ""})),
            ("samplestore/sampledisks is 100 GiB, the plan says 186 GiB", lambda a: a["lvs"]["report"][0]["lv"].append(
                {"vg_name": "samplestore", "lv_name": "sampledisks", "lv_size": str(100 * lib.GIB), "pool_lv": "", "zero": "zero"})),
            ("samplestore/image is 10 GiB in sampledisks", lambda a: a["lvs"]["report"][0]["lv"].append(
                {"vg_name": "samplestore", "lv_name": "image", "lv_size": str(10 * lib.GIB), "pool_lv": "sampledisks"})),
            ("does not zero its blocks", lambda a: a["lvs"]["report"][0]["lv"].append(
                {"vg_name": "samplestore", "lv_name": "sampledisks", "lv_size": "1", "pool_lv": "", "zero": ""})),
            # the agent /24s against the cluster and this host
            ("overlaps 172.31.253.9/32: corosync ring1_addr of ai-node2",
             lambda a: a["corosync"][1].__setitem__("ring1_addr", "172.31.253.9")),
            ("corosync names no ring address for ai-node1", lambda a: a["corosync"][0].pop("ring0_addr")),
            ("is 'no-such-name', not an address", lambda a: (a["corosync"][0].__setitem__("ring0_addr", "no-such-name"),
                                                             a["cluster_status"][1].pop("ip"))),
            ("corosync names no node", lambda a: a["corosync"].clear()),
            ("interface vmbr9 of ai-node1", lambda a: a["network.ai-node1"].append({"iface": "vmbr9", "cidr": "172.31.0.0/16"})),
            ("interface agentv3 that is not an SDN VNet", lambda a: a["network.ai-node3"].append({"iface": "agentv3"})),
            ("an SDN zone agentz3 exists and is not the Simple zone",
             lambda a: a["sdn_zones"].append({"zone": "agentz3", "type": "vlan", "nodes": "ai-node3"})),
            ("an SDN VNet agentv3 exists in zone 'other'", lambda a: a["sdn_vnets"].append({"vnet": "agentv3", "zone": "other"})),
            ("route via wg0 on ai-node3", lambda a: a["ip.route"].append({"dst": "172.31.252.0/22", "dev": "wg0"})),
            ("address of docker0 on ai-node3", lambda a: a["ip.address"].append(
                {"ifname": "docker0", "addr_info": [{"family": "inet", "local": "172.31.251.1", "prefixlen": 24}]})),
            ("VMID 9150 is already used", lambda a: a["resources"].append({"vmid": 9150, "node": "ai-node1", "pool": ""})),
            ("VMID 9300 is already used", lambda a: a["resources"].append({"vmid": 9300, "node": "ai-node1"})),
            # a guest in a pool of the plan has the VMID and the node the plan has it on
            ("VMID 4001 is in the pool relay-agent-vms on ai-node3", lambda a: a["resources"][0].__setitem__("pool", "relay-agent-vms")),
            ("VMID 9300 is in the pool relay-agent-vms on ai-node3", lambda a: a["resources"].append(
                {"vmid": 9300, "node": "ai-node3", "pool": "relay-agent-vms"})),
            ("VMID 9200 is in the pool relay-agent-vms-build on ai-node1", lambda a: a["resources"].append(
                {"vmid": 9200, "node": "ai-node1", "pool": "relay-agent-vms-build"})),
        )
        for needle, mutate in cases:
            with self.subTest(needle):
                answers = copy.deepcopy(fresh)
                mutate(answers)
                problems = lib.preflight(self.plan, state_of(answers, self.plan))
                self.assertTrue(any(needle in p for p in problems), problems)

    def test_a_kernel_that_was_built_without_a_table_of_the_outer_filter_refuses(self):
        fresh = fresh_answers(self.plan)
        both = "CONFIG_NF_TABLES=m\nCONFIG_NF_TABLES_BRIDGE=m\nCONFIG_NF_TABLES_ARP=y\n"
        bridge, arp = lib.KERNEL_OPTIONS
        without_arp = "# CONFIG_NF_TABLES_ARP is not set\n"
        for text, said, refused in (
                (both, {bridge: "m", arp: "y"}, []),
                (both.replace("CONFIG_NF_TABLES_ARP=y\n", without_arp), {bridge: "m", arp: "n"}, ["arp relay_agent_arp"]),
                (both.replace("ARP=y", "ARP=n"), {bridge: "m", arp: "n"}, ["arp relay_agent_arp"]),
                (without_arp + "# CONFIG_NF_TABLES_BRIDGE is not set\n", {bridge: "n", arp: "n"}, ["bridge relay_agent_ports", "arp relay_agent_arp"]),
                # What cannot be read refuses nothing: no file, and a file that does not name the option.
                (None, {bridge: None, arp: None}, []),
                ("CONFIG_NF_TABLES_ARP_OTHER=n\n# CONFIG_NF_TABLES_BRIDGE is not set yet\n", {bridge: None, arp: None}, [])):
            with self.subTest(text):
                answers = {**fresh, "file.kernel-config": text} if text is not None else fresh
                state = state_of(answers, self.plan)
                problems = lib.preflight(self.plan, state)
                self.assertEqual(said, lib.kernel_options(state))
                self.assertEqual(refused, [re.search(r"its table `(.+)`$", problem)[1] for problem in problems])
                readings = "\n".join(lib.readings(self.plan, state))
                for option, table in lib.KERNEL_OPTIONS.items():
                    self.assertIn(f"the kernel option {option} for the table `{table}` of the outer filter: {said[option] or 'not known'}", readings)

    def test_the_tables_that_need_an_option_are_those_of_the_outer_filter(self):
        """Every table that is loaded is here with its option, or of the family inet."""
        rules = (ROOT / "ansible/roles/relay_agent_outer_filter/files/generated/relay-agent-outer.nft").read_text(encoding="utf-8")
        tables = set(re.findall(r"(?m)^table (\w+ \w+) \{", rules))
        self.assertEqual({table for table in tables if not table.startswith("inet ")}, set(lib.KERNEL_OPTIONS.values()))
        for option, table in lib.KERNEL_OPTIONS.items():
            self.assertEqual(f"CONFIG_NF_TABLES_{table.split()[0].upper()}", option)

    def test_the_estate_s_own_vnet_is_not_a_collision_after_the_apply(self):
        # The second run, with the VNet of ai-node3 up: its interface, address and route are the plan's own.
        answers = copy.deepcopy(self.applied)
        answers["sdn_zones"].append({"zone": "agentz3", "type": "simple", "nodes": "ai-node3"})
        answers["sdn_vnets"].append({"vnet": "agentv3", "zone": "agentz3"})
        answers["network.ai-node3"].append({"iface": "agentv3", "cidr": "172.31.253.1/24"})
        answers["ip.address"].append({"ifname": "agentv3", "addr_info": [{"local": "172.31.253.1", "prefixlen": 24}]})
        answers["ip.route"].append({"dst": "172.31.253.0/24", "dev": "agentv3"})
        self.assertEqual(lib.preflight(self.plan, state_of(answers, self.plan)), [])
        # The same address on another interface, or on another host, is one.
        answers["ip.route"][-1]["dev"] = "vmbr0"
        self.assertEqual(len(lib.preflight(self.plan, state_of(answers, self.plan))), 1)

    def test_a_ring_written_as_a_name_is_read_from_the_cluster_status(self):
        answers = fresh_answers(self.plan)
        for row in answers["corosync"]:
            row["ring0_addr"] = row["node"]
        self.assertEqual(lib.preflight(self.plan, state_of(answers, self.plan)), [])
        answers["cluster_status"][3]["ip"] = "172.31.251.7"
        problems = lib.preflight(self.plan, state_of(answers, self.plan))
        self.assertEqual(len(problems), 1, problems)
        # A second ring under a name of its own is on another network than the node's address: it is not known, not guessed.
        answers = fresh_answers(self.plan)
        answers["corosync"][1]["ring1_addr"] = "ai-node2-ring1"
        problems = lib.preflight(self.plan, state_of(answers, self.plan))
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("corosync ring1_addr of ai-node2 is 'ai-node2-ring1', not an address", problems[0])

    def test_a_measurement_the_host_did_not_answer_is_not_a_zero(self):
        for change, needle in (
                (lambda a: a["thinpools"][0].pop("used"), "did not answer `used` of the source thin pool"),
                (lambda a: a["thinpools"][0].pop("metadata_used"), "did not answer `metadata_used`"),
                (lambda a: a["thinpools"][0].__setitem__("used", 1001 * lib.GIB), "that cannot be"),
                (lambda a: (a["node_status"]["memory"].pop("available"), a["node_status"]["memory"].pop("used")),
                 "did not answer `used` of its memory")):
            with self.subTest(needle), self.assertRaisesRegex(lib.Refused, needle):
                answers = fresh_answers(self.plan)
                change(answers)
                lib.preflight(self.plan, state_of(answers, self.plan))
        answers = fresh_answers(self.plan)
        answers["node_status"]["memory"]["available"] = 0   # not "not answered"
        self.assertIn("has 0 MiB of memory available", "".join(lib.preflight(self.plan, state_of(answers, self.plan))))

    def test_the_room_the_store_has_not_taken_yet_counts_in_every_run(self):
        """200 GiB of the store in a pool of 1000: with 10 % of it written, 180 GiB can still come."""
        answers = copy.deepcopy(self.applied)
        next(lv for lv in answers["lvs"]["report"][0]["lv"] if lv["lv_name"] == "relay-agent-store")["data_percent"] = "10.00"
        for used, problems in ((620, 0), (621, 1)):
            answers["thinpools"][0]["used"] = used * lib.GIB
            self.assertEqual(len(lib.preflight(self.plan, state_of(answers, self.plan))), problems, used)

    def test_the_committed_sizes_pass_on_a_pool_that_is_two_thirds_full(self):
        """The one test here that takes the committed sizes: a store that a host with these readings has no room for
        would be refused only on the host. The readings are numbers of a sample: 1754.72 GiB, 67.70 % in use."""
        def preflight(used=67.70, **sizes):
            spec, committed = sample_identity(), agent_pins.load_yaml(relay_agent_identity.IDENTITY)
            spec["storage"], spec["capacity"] = committed["storage"], committed["capacity"]
            store = spec["storage"]["dedicated"]
            store.update(sizes)
            raw = raw_plan(spec)
            raw["guest"] = relay_agent_identity.guest_of(agent_pins.load_yaml(relay_agent_identity.SITE))
            plan = lib.check_plan(raw)
            answers = fresh_answers(plan)
            size, source = int(1754.72 * lib.GIB), {"vg": store["source_vg"], "lv": store["source_pool"]}
            answers["thinpools"] = [{**source, "lv_size": size, "used": int(size * used / 100),
                                     "metadata_size": 10_000, "metadata_used": 251}]
            answers["lvs"]["report"][0]["lv"][0].update(vg_name=source["vg"], lv_name=source["lv"], lv_size=str(size))
            answers["pvs"]["report"][0]["pv"][0]["vg_name"] = source["vg"]
            answers["node_status"]["memory"]["available"] = 25_635 * lib.MIB
            return lib.preflight(plan, state_of(answers, plan))

        self.assertEqual([], preflight())
        self.assertEqual([], preflight(used=69.7))
        for problems, said in ((preflight(used=69.8), "80 % full with the store"),
                               (preflight(size_gib=256, image_gib=16), "82 % full with the store (256 GiB) in use; the limit is 80 %")):
            self.assertEqual(1, len(problems), problems)
            self.assertIn(said, problems[0])

    def test_the_size_of_a_guest_must_be_recorded(self):
        raw = raw_plan()
        raw["guest"]["memory_mib"] = None
        plan = lib.check_plan(raw)
        problems = lib.preflight(plan, state_of(fresh_answers(plan), plan))
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("site.yaml (['memory_mib'])", problems[0])
        raw = raw_plan()
        raw["guest"]["workspace_gib"] = 200
        plan = lib.check_plan(raw)
        self.assertIn("the test VM and 1 more of the test VM's size can grow to 520 GiB",
                      "".join(lib.preflight(plan, state_of(fresh_answers(plan), plan))))

    def test_a_running_guest_of_this_work_is_not_counted_twice(self):
        answers = copy.deepcopy(self.applied)
        answers["node_status"]["memory"]["available"] = 5 * lib.GIB
        self.assertTrue(lib.preflight(self.plan, state_of(answers, self.plan)))
        answers["resources"].append({"vmid": 9200, "node": "ai-node3", "pool": "relay-agent-vms-build", "status": "running",
                                     "maxmem": 8 * lib.GIB, "maxcpu": 4})
        self.assertEqual(lib.preflight(self.plan, state_of(answers, self.plan)), [])

    def test_the_readings_carry_what_the_owner_used_to_read_by_hand(self):
        text = "\n".join(lib.readings(self.plan, state_of(fresh_answers(self.plan), self.plan)))
        for needle in ("memory 34816 MiB available of 98304 MiB", "configured with 16384 MiB and 8 vCPU on 32 threads",
                       "samplevg/samplepool: 400 of 1000 GiB used (40 %), metadata 20 %", "next-id range now: 100-999999",
                       "the plan: 100-3999", "ai-node3 172.31.253.0/24"):
            self.assertIn(needle, text)

    def test_one_host_checks_its_own_addresses_and_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            (tmp / "plan.json").write_text(json.dumps(raw_plan()), encoding="utf-8")
            answers = fresh_answers(self.plan)
            for key in ("ip.address", "ip.route"):
                (tmp / f"{key}.json").write_text(json.dumps(answers[key]), encoding="utf-8")
            argv = ["host-network", "--plan", str(tmp / "plan.json"), "--state", str(tmp), "--node", "ai-node1"]
            self.assertEqual(run_main(argv)[0], 0)
            (tmp / "ip.route.json").write_text(json.dumps([{"dst": "172.31.251.0/24", "dev": "eth9"}]), encoding="utf-8")
            code, out, _ = run_main(argv)
            self.assertEqual(code, 1)
            self.assertIn("route via eth9 on ai-node1", out)
            (tmp / "ip.route.json").unlink()
            self.assertEqual(run_main(argv)[0], 2)

    def test_a_missing_or_broken_answer_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_answers(tmp, self.applied, self.plan)
            (pathlib.Path(tmp) / "acl.json").write_text("not json", encoding="utf-8")
            with self.assertRaises(lib.Refused):
                lib.load_state(tmp)
            (pathlib.Path(tmp) / "acl.json").unlink()
            with self.assertRaises(lib.Refused):
                lib.load_state(tmp)

    def test_the_reads_change_nothing(self):
        for kind in ("identity", "verify", "teardown", "host-network"):
            for _key, argv in lib.reads(kind, self.plan, True):
                self.assertTrue(argv[:2] == ["pvesh", "get"] or argv[:4] == ["pveum", "user", "token", "permissions"]
                                or argv[0] in ("lvs", "pvs", "lsblk") or (argv[0] == "ip" and "show" in argv), argv)
        self.assertFalse([k for k, _ in lib.reads("verify", self.plan) if k in ("lvs", "pvs", "lsblk")])


# ---- what apt would do -----------------------------------------------------------------------------------------------

class AptTest(unittest.TestCase):
    """The answers are those of a real apt 3.0.4 (Debian 13), asked in a container about packages made for it."""
    HEAD = "Reading package lists...\nBuilding dependency tree...\nReading state information...\n"
    NEW = (HEAD + "The following NEW packages will be installed:\n  t-new\n"
           "0 upgraded, 1 newly installed, 0 to remove and 2 not upgraded.\n"
           "Inst t-new (1:2.47.3-0+deb13u1 localhost [amd64])\nConf t-new (1:2.47.3-0+deb13u1 localhost [amd64])\n")
    UPGRADE = (HEAD + "The following additional packages will be installed:\n  t-lib\nThe following NEW packages will be installed:\n  t-needs\n"
               "The following packages will be upgraded:\n  t-lib\n"
               "1 upgraded, 1 newly installed, 0 to remove and 1 not upgraded.\n"
               "Inst t-lib [1.0] (2.0~rc1-1+b2 localhost [amd64])\nInst t-needs (1.0 localhost [amd64])\n"
               "Conf t-lib (2.0~rc1-1+b2 localhost [amd64])\nConf t-needs (1.0 localhost [amd64])\n")
    REMOVAL = (HEAD + "The following packages will be REMOVED:\n  t-other\nThe following NEW packages will be installed:\n  t-against t-new\n"
               "0 upgraded, 2 newly installed, 1 to remove and 2 not upgraded.\nRemv t-other [1.0]\n"
               "Inst t-against (1.0 localhost [amd64])\nInst t-new (1:2.47.3-0+deb13u1 localhost [amd64])\n"
               "Conf t-against (1.0 localhost [amd64])\nConf t-new (1:2.47.3-0+deb13u1 localhost [amd64])\n")
    HALF = NEW.replace("2 not upgraded.\n", "2 not upgraded.\n1 not fully installed or removed.\n") + "Conf t-broken (1.0 localhost [amd64])\n"
    NOTHING = HEAD + "t-new is already the newest version (1.0).\n0 upgraded, 0 newly installed, 0 to remove and 2 not upgraded.\n"

    def test_what_is_new_and_what_would_not_stay_as_it_is(self):
        t_new = ("t-new", "1:2.47.3-0+deb13u1")
        for answer, wanted, new, changes in (
                (self.NEW, ["t-new"], [t_new], []),
                (self.UPGRADE, ["t-needs"], [("t-needs", "1.0")], ["WOULD CHANGE t-lib, which this host has: 1.0 -> 2.0~rc1-1+b2"]),
                (self.REMOVAL, ["t-new", "t-against"], [("t-against", "1.0"), t_new], ["WOULD REMOVE t-other, which this host has: 1.0"]),
                (self.HALF, ["t-new"], [t_new], ["WOULD FINISH the install of t-broken 1.0, which was left half done on this host"]),
                # Not seen, read in apt's source: other words for a change, where a package is from, and what is broken in between.
                (self.UPGRADE.replace("1 upgraded, 1 newly installed,", "0 upgraded, 1 newly installed, 1 downgraded,"), ["t-needs"],
                 [("t-needs", "1.0")], ["WOULD CHANGE t-lib, which this host has: 1.0 -> 2.0~rc1-1+b2"]),
                (self.REMOVAL.replace("Remv ", "Purg "), ["t-new"], [("t-against", "1.0"), t_new], ["WOULD REMOVE t-other, which this host has: 1.0"]),
                (self.NEW.replace("localhost [amd64])\nConf", "Label (new):13.2/stable, Other:13/stable [amd64]) [a:amd64 b ]\nConf"), ["t-new"], [t_new], [])):
            with self.subTest(answer):
                self.assertEqual((new, changes), lib.apt_changes(answer, wanted))
                code, out, err = run_main(["apt-changes", *wanted], answer)
                self.assertEqual((1 if changes else 0, ""), (code, err))
                self.assertEqual([f"apt: would install {name} {version}" for name, version in new] + [f"apt: {line}" for line in changes], out.splitlines())

    def test_an_answer_that_cannot_be_read_is_refused(self):
        inst = "Inst t-new (1:2.47.3-0+deb13u1 localhost [amd64])\n"
        for name, answer, wanted in (
                ("nothing", "", ["t-new"]),
                ("another language", self.NEW.replace("0 upgraded, 1 newly installed, 0 to remove and 2 not upgraded.",
                                                      "0 aktualisiert, 1 neu installiert, 0 zu entfernen und 2 nicht aktualisiert."), ["t-new"]),
                ("two sums", self.NEW + "0 upgraded, 1 newly installed, 0 to remove and 2 not upgraded.\n", ["t-new"]),
                ("a sum without its step", self.NEW.replace("0 upgraded", "1 upgraded"), ["t-new"]),
                ("a removal without its step", self.NEW.replace("0 to remove", "1 to remove"), ["t-new"]),
                ("an upgrade that the sum does not know", self.UPGRADE.replace("1 upgraded", "0 upgraded"), ["t-needs"]),
                ("a step that the sum does not know", self.NEW + inst.replace("t-new", "t-more"), ["t-new"]),
                ("no step at all", self.NEW.replace(inst, ""), ["t-new"]),
                ("a step without a version", self.NEW.replace(inst, "Inst t-new\n"), ["t-new"]),
                ("a removal without a version", self.REMOVAL.replace("Remv t-other [1.0]", "Remv t-other"), ["t-new"]),
                ("a step in another form", self.NEW.replace(inst, inst.replace("Inst t-new", "Inst  t-new")), ["t-new"]),
                ("a package that would break", self.NEW.replace("Conf t-new (1:2.47.3-0+deb13u1 localhost [amd64])", "Conf t-new broken"), ["t-new"]),
                ("a package that was asked for and is not in it", self.NEW, ["t-new", "t-other"]),
                ("a package that is there already", self.NOTHING, ["t-new"]),
                ("an upgrade of the package itself", self.UPGRADE, ["t-lib"])):
            with self.subTest(name):
                code, out, err = run_main(["apt-changes", *wanted], answer)
                self.assertEqual((2, ""), (code, out))
                self.assertTrue(err.startswith("REFUSED: apt's answer "), err)


# ---- secrets and OpenBao ---------------------------------------------------------------------------------------------

class SecretTest(unittest.TestCase):
    MINTED = json.dumps({"full-tokenid": "relay-iac-vm@pve!iac", "info": {"privsep": "1"}, "value": PVE_SECRET})
    GRANTED = "\ngranted\n"   # the script's last line, when the token has its rows

    def test_a_token_is_known_by_its_end_date_and_not_by_its_name(self):
        users = json.dumps([{"userid": "root@pam"}, {"userid": "a@pve", "tokens": [{"tokenid": "t", "expire": NOW}]}])
        for token, expire, code in (("a@pve!t", NOW, 0), ("a@pve!t", NOW + 1, 1), ("a@pve!u", NOW, 1), ("b@pve!t", NOW, 1)):
            self.assertEqual(run_main(["token-made", "--token", token, "--expire", str(expire)], users)[0], code)
        self.assertGreater(run_main(["token-made", "--token", "a@pve!t", "--expire", "1"], "")[0], 1)   # no answer is not a no

    def test_the_minted_token_becomes_the_one_line_credential(self):
        self.assertEqual(lib.parse_minted_token(self.MINTED, "relay-iac-vm@pve!iac"),
                         f"relay-iac-vm@pve!iac={PVE_SECRET}")

    def test_a_wrong_answer_is_refused_without_repeating_it(self):
        for text in ("not json " + PVE_SECRET, json.dumps([PVE_SECRET]), json.dumps({"value": PVE_SECRET}),
                     json.dumps({"full-tokenid": "other@pve!x", "value": PVE_SECRET}),
                     json.dumps({"full-tokenid": "relay-iac-vm@pve!iac", "value": "not-a-uuid-" + PVE_SECRET})):
            with self.subTest(text[:20]):
                with self.assertRaises(lib.Refused) as caught:
                    lib.parse_minted_token(text, "relay-iac-vm@pve!iac")
                self.assertNotIn(PVE_SECRET, lib.scrub(str(caught.exception)))
                self.assertNotIn(PVE_SECRET, str(caught.exception))

    def test_the_address_must_be_https_with_nothing_else(self):
        for addr in ("", "http://bao.example:8200", "https://user:pw@bao.example", "https://bao.example/v1",
                     "https://bao.example?x=1", "bao.example:8200", "https://"):
            with self.subTest(addr):
                with self.assertRaises(lib.Refused):
                    lib.check_addr(addr)
        self.assertEqual(lib.check_addr("https://bao.example:8200/"), "https://bao.example:8200")

    def test_the_ca_file_is_required_and_there_is_no_insecure_switch(self):
        with self.assertRaises(lib.Refused):
            lib.Bao("https://bao.example:8200", "", BAO_TOKEN)
        with self.assertRaises(lib.Refused):
            lib.Bao("https://bao.example:8200", str(ROOT / "no-such-ca.crt"), BAO_TOKEN)
        source = (ROOT / "scripts/relay_agent_bootstrap_lib.py").read_text(encoding="utf-8")
        for word in ("CERT_NONE", "check_hostname = False", "_create_unverified_context", "verify=False"):
            self.assertNotIn(word, source)

    def test_a_redirect_is_never_followed(self):
        self.assertIsNone(lib._NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://elsewhere.example/"))

    def test_kv_put_sends_the_credential_in_the_body_and_the_token_in_the_header_only(self):
        fake = FakeBao()
        bao = lib.Bao("https://bao.example:8200", "", BAO_TOKEN, opener=fake)
        self.assertEqual(bao.kv_put("af", "relay-agent-iac/pve-vm", "api_token", "u@pve!t=" + PVE_SECRET), 1)
        request = fake.requests[0]
        self.assertEqual((request["method"], request["url"]),
                         ("POST", "https://bao.example:8200/v1/af/data/relay-agent-iac/pve-vm"))
        self.assertEqual(request["body"], {"data": {"api_token": "u@pve!t=" + PVE_SECRET}})
        self.assertEqual(request["token"], BAO_TOKEN)
        self.assertNotIn(BAO_TOKEN, request["url"])
        self.assertNotIn(BAO_TOKEN, repr(bao))

    def test_a_refused_write_raises_without_the_token_or_the_secret(self):
        fake = FakeBao(routes={"af/data/relay-agent-iac/pve-vm": (403, {"errors": ["permission denied " + BAO_TOKEN]})})
        bao = lib.Bao("https://bao.example:8200", "", BAO_TOKEN, opener=fake)
        with self.assertRaises(lib.Refused) as caught:
            bao.kv_put("af", "relay-agent-iac/pve-vm", "api_token", "u@pve!t=" + PVE_SECRET)
        self.assertIn("HTTP 403", str(caught.exception))
        self.assertNotIn(BAO_TOKEN, str(caught.exception))
        self.assertNotIn(PVE_SECRET, str(caught.exception))

    def test_a_write_openbao_does_not_confirm_is_a_failure(self):
        fake = FakeBao(routes={"af/data/relay-agent-iac/pve-vm": (200, {"data": {}})})
        with self.assertRaises(lib.Refused):
            lib.Bao("https://bao.example:8200", "", BAO_TOKEN, opener=fake).kv_put("af", "relay-agent-iac/pve-vm", "api_token", "x")

    def test_the_token_check_runs_before_anything_and_names_what_it_cannot_write(self):
        plan = sample_plan()
        paths = lib.delivery_paths(plan)
        good = lib.bao_check(lib.Bao("https://bao.example:8200", "", BAO_TOKEN, opener=FakeBao()), paths)
        self.assertEqual(good["paths"], ["af/data/relay-agent-iac/pve-vm", "af/data/relay-agent-iac/pve-sdn",
                                         "af/data/relay-agent-vm/provider-test", "af/data/relay-agent-vm/provider",
                                         "af/data/relay-agent-iac/host-facts"])
        self.assertEqual(lib.delivery_paths(plan, "host-facts"), ["af/data/relay-agent-iac/host-facts"])
        for fake, needle in ((FakeBao(capabilities=("read",)), "cannot create and update"),
                             (FakeBao(capabilities=("create", "update", "deny")), "cannot create and update"),
                             (FakeBao(ttl=0), "never a root token"), (FakeBao(ttl=30), "s left")):
            with self.subTest(needle):
                with self.assertRaises(lib.Refused) as caught:
                    lib.bao_check(lib.Bao("https://bao.example:8200", "", BAO_TOKEN, opener=fake), paths)
                self.assertIn(needle, str(caught.exception))

    def test_a_token_that_may_not_look_itself_up_is_refused_before_anything_is_made(self):
        # The bootstrap policy grants both self-check paths, so a 403 is a wrong token (or an OpenBao side
        # that was not provisioned): refused here, not found out by the first delivery.
        paths = lib.delivery_paths(sample_plan())
        denied = (403, {"errors": ["permission denied"]})
        for routes in ({"auth/token/lookup-self": denied}, {"sys/capabilities-self": denied}):
            fake = FakeBao(routes=routes)
            with self.assertRaises(lib.Refused) as caught:
                lib.bao_check(lib.Bao("https://bao.example:8200", "", BAO_TOKEN, opener=fake), paths)
            self.assertIn("HTTP 403", str(caught.exception))
            self.assertFalse([r for r in fake.requests if "/data/" in r["path"]], "nothing was written")
        policy = (ROOT / "kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml").read_text(encoding="utf-8")
        for path in ("auth/token/lookup-self", "sys/capabilities-self", "af/data/relay-agent-iac/host-facts"):
            self.assertIn(f'path "{path}"', policy, "the provision Job grants what this check and the facts need")
        with self.assertRaises(lib.Refused):   # any other failure is still a refusal
            lib.bao_check(lib.Bao("https://bao.example:8200", "", BAO_TOKEN,
                                  opener=FakeBao(routes={"auth/token/lookup-self": (500, {"errors": ["sealed"]})})), paths)

    def test_deliver_reads_both_secrets_from_stdin_and_prints_neither(self):
        fake = FakeBao()
        argv = ["deliver", "--addr", "https://bao.example:8200", "--mount", "af", "--path", "relay-agent-iac/pve-vm",
                "--field", "api_token", "--expect", "relay-iac-vm@pve!iac"]
        code, out, err = run_main(argv, BAO_TOKEN + "\n" + self.MINTED + self.GRANTED, opener=fake)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("delivered relay-iac-vm@pve!iac to openbao af/relay-agent-iac/pve-vm", out)
        self.assertNotIn(PVE_SECRET, out)
        self.assertNotIn(BAO_TOKEN, out)
        self.assertEqual(fake.requests[-1]["body"], {"data": {"api_token": f"relay-iac-vm@pve!iac={PVE_SECRET}"}})
        self.assertNotIn(PVE_SECRET, " ".join(argv))

    def test_deliver_fails_closed_and_quiet(self):
        argv = ["deliver", "--addr", "https://bao.example:8200", "--mount", "af", "--path", "relay-agent-iac/pve-vm",
                "--field", "api_token", "--expect", "relay-iac-vm@pve!iac"]
        failing = FakeBao(routes={"af/data/relay-agent-iac/pve-vm": (500, {"errors": ["sealed"]})})
        cases = (
            (argv, BAO_TOKEN + "\n" + self.MINTED + self.GRANTED, failing),        # OpenBao refuses the write
            (argv, BAO_TOKEN + "\n", FakeBao()),                                   # pveum printed nothing
            (argv, BAO_TOKEN + "\n" + self.GRANTED, FakeBao()),
            (argv, BAO_TOKEN + "\n" + self.MINTED + "\n", FakeBao()),              # the token did not get its rows
            (argv, "\n" + self.MINTED + self.GRANTED, FakeBao()),                  # no OpenBao token
            (argv[:1] + ["--addr", "", *argv[3:]], BAO_TOKEN + "\n" + self.MINTED + self.GRANTED, FakeBao()),   # no address
            (argv[:-1] + ["relay-vm@pve!agent"], BAO_TOKEN + "\n" + self.MINTED + self.GRANTED, FakeBao()),     # another token answered
        )
        for case_argv, stdin_text, fake in cases:
            with self.subTest(stdin_text[:8] + case_argv[2]):
                code, out, err = run_main(case_argv, stdin_text, opener=fake)
                self.assertEqual(code, 2)
                self.assertIn("REFUSED", err)
                for secret in (PVE_SECRET, BAO_TOKEN):
                    self.assertNotIn(secret, out + err)
                self.assertFalse([r for r in fake.requests if r["body"] and "data" in r["body"] and fake is not failing])

    def test_the_openbao_side_of_the_applier_and_the_signer_is_read_back(self):
        def objects(**routes):
            fake = FakeBao(routes={path.replace("__", "/"): answer for path, answer in routes.items()})
            lib.bao_objects(lib.Bao("https://bao.example:8200", "", BAO_TOKEN, opener=fake))
            return fake

        fake = objects()
        # Reads only, and never the DATA of a document: not even the bootstrap may learn what is stored.
        self.assertEqual({r["method"] for r in fake.requests}, {"GET"})
        self.assertFalse([r for r in fake.requests if "/data/" in r["path"]])
        self.assertIn("auth/kubernetes/role/relay-agent-host-signer", [r["path"] for r in fake.requests])
        signer = "auth/kubernetes/role/relay-agent-host-signer"
        good = provisioned()
        for path, answer, needle in (
            (signer, (404, {"errors": []}), f"{signer}: HTTP 404"),
            (signer, (403, {"errors": ["permission denied"]}), f"{signer}: HTTP 403"),
            (signer, (200, {"data": good[signer] | {"bound_service_account_namespaces": ["*"]}}),
             "bound_service_account_namespaces is ['*']"),
            ("af/metadata/relay-agent-iac/state-encryption-sdn", (404, {"errors": []}),
             "af/relay-agent-iac/state-encryption-sdn: no state passphrase"),
            ("af/metadata/relay-agent-iac/state-encryption-vm", (404, {"errors": []}),
             "af/relay-agent-iac/state-encryption-vm: no state passphrase"),
            ("auth/kubernetes/role/af-app-relay-vm-agent",
             (200, {"data": {**provisioned()["auth/kubernetes/role/af-app-relay-vm-agent"], "audience": "another"}}),
             "auth/kubernetes/role/af-app-relay-vm-agent: audience is 'another'"),
            ("auth/kubernetes/role/af-app-relay-agent-iac-vm",
             (200, {"data": {**provisioned()["auth/kubernetes/role/af-app-relay-agent-iac-vm"],
                             "bound_service_account_namespace_selector": '{"matchLabels":{"a":"b"}}'}}),
             "auth/kubernetes/role/af-app-relay-agent-iac-vm: bound_service_account_namespace_selector is"),
            ("af/metadata/relay-agent-iac/state-encryption-vm",
             (200, {"data": {"current_version": 2, "versions": {
                 "2": {"deletion_time": "2026-12-25T00:00:00Z", "destroyed": False}}}}),
             "af/relay-agent-iac/state-encryption-vm: no state passphrase"),
            ("af/metadata/relay-agent-iac/state-encryption-vm", (200, {"data": {"current_version": 2, "versions": {}}}),
             "af/relay-agent-iac/state-encryption-vm: no state passphrase"),
        ):
            with self.subTest(needle):
                with self.assertRaises(lib.Refused) as caught:
                    objects(**{path: answer})
                self.assertIn(needle, str(caught.exception))

    def test_the_head_of_the_library_names_every_command_and_no_other(self):
        """What each one takes on stdin is written there, and which one gives a secret back."""
        said = io.StringIO()
        with redirect_stdout(said), self.assertRaises(SystemExit):
            lib.main(["--help"])
        commands = set(re.search(r"\{([a-z,-]+)\}", said.getvalue()).group(1).split(","))
        self.assertIn("bao-login", commands)
        self.assertEqual(set(re.findall(r"(?m)^  ([a-z][a-z-]*)\b", lib.__doc__)), commands)

    LOGIN = ["bao-login", "--addr", "https://bao.example:8200"]

    def test_a_login_with_the_clusters_token_gives_the_role_s_own_and_nothing_more(self):
        fake = FakeBao()
        code, out, err = run_main(self.LOGIN, CLUSTER_TOKEN + "\n", opener=fake)
        self.assertEqual((code, out, err), (0, BAO_TOKEN + "\n", ""), "the script takes it from a pipe")
        self.assertEqual([(r["method"], r["path"], r["body"], r["token"]) for r in fake.requests],
                         [("POST", "auth/kubernetes/login", {"role": lib.BOOTSTRAP_ROLE, "jwt": CLUSTER_TOKEN}, None)])
        role = lib.BOOTSTRAP_ROLE
        for answer, needle in (
            (login_answer(role, policies=[role, "default"]), "holds the policies ['default', 'relay-agent-iac-bootstrap']"),
            (login_answer(role, token_policies=["root"]), "'root'"),
            (login_answer(role, identity_policies=["other"]), "'other'"),
            (login_answer(role, policies=[], token_policies=[]), "holds the policies []"),
            (login_answer(role, policies=["relay-agent-release-key-read"], token_policies=None), "and not relay-agent-iac-bootstrap alone"),
            (login_answer(role, lease_duration=3600), "lives 3600 s"), (login_answer(role, lease_duration=0), "lives 0 s"),
            (login_answer(role, lease_duration=None), "lives None s"),
        ):
            with self.subTest(needle):
                fake = FakeBao(routes={"auth/kubernetes/login": (200, answer)})
                code, out, err = run_main(self.LOGIN, CLUSTER_TOKEN + "\n", opener=fake)
                self.assertEqual((code, out), (2, ""))
                self.assertIn(needle, err)
                self.assertNotIn(BAO_TOKEN, err)
                self.assertEqual([(r["path"], r["token"]) for r in fake.requests[1:]], [("auth/token/revoke-self", BAO_TOKEN)],
                                 "given back at once, and nothing was asked with it")

    def test_a_login_that_openbao_refuses_and_an_input_that_is_none(self):
        for answer in ((400, {"errors": ['invalid role name "relay-agent-iac-bootstrap"', CLUSTER_TOKEN]}), (403, {"errors": ["permission denied"]}),
                       (500, None), (200, {}), (200, {"auth": None}), (200, {"auth": {"policies": ["x"]}})):
            with self.subTest(answer[0]):
                code, out, err = run_main(self.LOGIN, CLUSTER_TOKEN + "\n", opener=FakeBao(routes={"auth/kubernetes/login": answer}))
                self.assertEqual((code, out), (2, ""))
                self.assertIn("bootstrap_login.open_until", err, "it says why a login may be refused")
                self.assertNotIn(CLUSTER_TOKEN, err)
        for command in (self.LOGIN, ["bao-release-fingerprint", *self.LOGIN[1:], "--name", "sample-host-release"]):
            for typed in ("", BAO_TOKEN, "a.b.c", CLUSTER_TOKEN + ".x", "Bearer " + CLUSTER_TOKEN, "a" * 9000 + CLUSTER_TOKEN[1:]):
                with self.subTest(typed[:12]):
                    fake = FakeBao()
                    code, out, err = run_main(command, typed + "\n", opener=fake)
                    self.assertEqual((code, out, fake.requests), (2, "", []), "it goes nowhere")
                    self.assertFalse(typed and typed in err)

    def test_the_release_key_is_read_with_a_login_that_nobody_else_sees(self):
        key = {"type": "ecdsa-p256", "exportable": False, "keys": {"1": {"public_key": PUBLIC_KEY}}}
        command = ["bao-release-fingerprint", *self.LOGIN[1:], "--name", "sample-host-release"]
        fake = FakeBao(routes={"transit/keys/sample-host-release": (200, {"data": key})})
        code, out, err = run_main(command, CLUSTER_TOKEN + "\n", opener=fake)
        self.assertEqual((code, out, err), (0, PUBLIC_KEY_FINGERPRINT + "\n", ""))
        self.assertEqual([(r["path"], r["token"]) for r in fake.requests],
                         [("auth/kubernetes/login", None), ("transit/keys/sample-host-release", BAO_TOKEN)], "it is good for one request")
        self.assertEqual(fake.requests[0]["body"]["role"], "relay-agent-release-key-read")
        for uses in (0, 2, None):  # a role that is no longer the provision Job's
            with self.subTest(uses=uses):
                fake = FakeBao(routes={"auth/kubernetes/login": (200, login_answer(lib.KEY_READ_ROLE, num_uses=uses)),
                                       "transit/keys/sample-host-release": (200, {"data": key})})
                code, out, err = run_main(command, CLUSTER_TOKEN + "\n", opener=fake)
                self.assertEqual((code, out), (2, ""))
                self.assertIn(f"good for {uses} requests, and not for 1", err)
                self.assertEqual([(r["path"], r["token"]) for r in fake.requests[1:]], [("auth/token/revoke-self", BAO_TOKEN)],
                                 "given back at once, and the key was not asked for")

    def test_a_login_whose_one_request_failed_is_given_back(self):
        read, back = "transit/keys/sample-host-release", "auth/token/revoke-self"
        # OpenBao counts a request that it refuses, so a 403 ends the login as well: its policy has nothing but the key.
        for answer in ((204, None), (403, {"errors": ["permission denied"]}), urllib.error.URLError("no route")):
            with self.subTest(answer):
                fake = FakeBao(routes={read: urllib.error.URLError("timed out"), back: answer})
                code, out, err = run_main(["bao-release-fingerprint", *self.LOGIN[1:], "--name", "sample-host-release"],
                                          CLUSTER_TOKEN + "\n", opener=fake)
                self.assertEqual((code, out), (2, ""))
                self.assertRegex(err, rf"^REFUSED: OpenBao GET /v1/{read}: .*timed out.*\n$", "the failure of the read is what is said")
                self.assertEqual([(r["path"], r["token"]) for r in fake.requests],
                                 [("auth/kubernetes/login", None), (read, BAO_TOKEN), (back, BAO_TOKEN)])

    def test_the_provision_job_makes_what_is_read_back_and_lets_it_be_read(self):
        job = (ROOT / "kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml").read_text(encoding="utf-8")
        for name, row in lib.K8S_AUTH_ROLES.items():
            self.assertIn("    write_role " + " ".join((name, *filter(None, row))) + "\n", job)
        self.assertEqual(job.count("\n    write_role "), len(lib.K8S_AUTH_ROLES), "every login is read back before a token is written")
        policy = re.search(r'bao policy write "\$BOOTSTRAP_POLICY" - <<\'EOF\'\n(.*?)\n\s*EOF\n', job, re.S).group(1)
        readable = set(re.findall(r'path "([^"]+)" \{ capabilities = \["read"\] \}', policy))
        self.assertEqual(set(provisioned()) | {"auth/token/lookup-self"}, readable)
        # It still cannot read a value: no data path is readable.
        self.assertFalse([p for p in readable if "/data/" in p])

    def facts(self, change=None, ca_text=None, answers_with=None):
        """read_facts over the sample host, with the TLS look at the API replaced."""
        plan = sample_plan()
        answers = fresh_answers(plan)
        if change:
            change(answers)
        asked = []

        def api(address, pem, connect=None):
            asked.append((address, pem, connect))
            if answers_with:
                raise lib.Refused(answers_with)

        with tempfile.TemporaryDirectory() as tmp:
            write_answers(pathlib.Path(tmp), answers, plan)
            with mock.patch.object(lib, "api_answers", api):
                return plan, asked, lib.read_facts(plan, lib.load_state(tmp), ca_text or CA_CERTIFICATE, 1798156800)

    def test_the_public_facts_are_read_and_nobody_copies_one(self):
        plan, asked, facts = self.facts()
        # The address is the inventory's, where the runners and the Jobs will ask too.
        self.assertEqual(asked, [(plan["api_address"], CA_CERTIFICATE, None)])
        inventory = agent_pins.load_yaml(agent_pins.INVENTORY)
        self.assertEqual(plan["api_address"],
                         inventory["all"]["children"]["pve_nodes"]["hosts"][plan["node"]]["ansible_host"])
        self.assertEqual(facts, {"captured_at": "2026-12-25T00:00:00Z", "proxmox_ca_certificate": CA_CERTIFICATE,
                                 "corosync_link_networks": ["192.0.2.0/24"], "migration_networks": ["192.0.2.0/24"]})

        def two_rings(answers):
            for n, row in enumerate(answers["corosync"], 1):
                row["ring1_addr"] = f"198.51.100.{n}"
                answers[f"network.ai-node{n}"].append(
                    {"iface": "nic1", "address": f"198.51.100.{n}", "netmask": "255.255.255.128"})
            answers["options"]["migration"] = {"type": "secure", "network": "203.0.113.7/28"}

        self.assertEqual(self.facts(two_rings)[2]["corosync_link_networks"], ["192.0.2.0/24", "198.51.100.0/25"])
        self.assertEqual(self.facts(two_rings)[2]["migration_networks"], ["203.0.113.0/28"])

        def as_text(answers):   # datacenter.cfg's own form, and a ring written as a name
            answers["options"]["migration"] = "type=insecure,network=203.0.113.0/28"
            for row in answers["corosync"]:
                row["ring0_addr"] = row["node"]

        facts = self.facts(as_text)[2]
        self.assertEqual((facts["corosync_link_networks"], facts["migration_networks"]),
                         (["192.0.2.0/24"], ["203.0.113.0/28"]))

    def test_a_fact_that_cannot_be_told_is_refused_not_guessed(self):
        def nowhere(answers):
            answers["corosync"][1]["ring1_addr"] = "198.51.100.2"

        def unnamed(answers):
            answers["corosync"][0]["ring0_addr"] = "no-such-name"
            answers["cluster_status"][1].pop("ip")

        def no_ring(answers):
            answers["corosync"] = []

        def bad_migration(answers):
            answers["options"]["migration"] = {"network": "lan"}

        for change, needle in ((nowhere, "no interface of the hosts is in the network of 198.51.100.2"),
                               (unnamed, "not an IPv4 address"), (no_ring, "name no address for the corosync rings"),
                               (bad_migration, "not an IPv4 network")):
            with self.subTest(needle), self.assertRaises(lib.Refused) as caught:
                self.facts(change)
            self.assertIn(needle, str(caught.exception))
        key = CA_CERTIFICATE + "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n"
        for text in (" ", CA_CERTIFICATE * 2, key, PUBLIC_KEY):
            with self.assertRaises(lib.Refused):
                self.facts(ca_text=text)
        with self.assertRaises(lib.Refused):
            self.facts(answers_with="the API answers with another certificate")
        with self.assertRaisesRegex(lib.Refused, "no ansible_host"):
            lib.read_facts(sample_plan() | {"api_address": None}, {}, CA_CERTIFICATE, 0)

    def test_the_facts_go_to_openbao_whole_and_only_as_facts(self):
        facts = self.facts()[2]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = pathlib.Path(tmp.name) / "facts.json"
        argv = ["deliver-facts", "--addr", "https://bao.example:8200", "--facts", str(path)]
        path.write_text(json.dumps(facts), encoding="ascii")
        fake = FakeBao()
        code, out, err = run_main(argv, BAO_TOKEN + "\n", opener=fake)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([(r["method"], r["path"], r["body"]) for r in fake.requests],
                         [("POST", "af/data/relay-agent-iac/host-facts", {"data": facts})])
        self.assertNotIn(BAO_TOKEN, out)
        for bad in (facts | {"token": "x"}, facts | {"migration_networks": []}, {}, facts | {"captured_at": "today"}):
            path.write_text(json.dumps(bad), encoding="ascii")
            fake = FakeBao()
            code, _out, _err = run_main(argv, BAO_TOKEN + "\n", opener=fake)
            self.assertEqual((code, fake.requests), (2, []))

    def test_the_committed_openbao_address_is_used_so_that_nobody_types_it(self):
        defaults = ROOT / "ansible/roles/openbao_agent/defaults/main.yml"
        addr, addresses = lib.openbao_target(defaults.read_text(encoding="utf-8"))
        committed = agent_pins.load_yaml(defaults)
        self.assertEqual(addr, committed["openbao_agent_addr"])
        name = addr.split("//")[1].split(":")[0]
        self.assertEqual([f"{ip} {name}" for ip in addresses], committed["openbao_agent_hosts_entries"])
        self.assertTrue((ROOT / "ansible/roles/openbao_agent/files/ailab-root-ca.crt").is_file())
        with self.assertRaises(lib.Refused):
            lib.openbao_target("openbao_agent_addr: http://x\n")

    def test_openbao_is_reached_without_a_token(self):
        for status, sealed, code in ((200, False, 0), (503, True, 2), (200, True, 2), (404, False, 2)):
            fake = FakeBao(routes={"sys/health": (status, {"sealed": sealed, "initialized": True})})
            got, out, err = run_main(["bao-reach", "--addr", "https://bao.example:8200"], opener=fake)
            self.assertEqual(got, code, (status, sealed, out, err))
            self.assertEqual([(r["method"], r["path"], r["token"]) for r in fake.requests], [("GET", "sys/health", None)])

    def test_without_an_address_nothing_is_read_or_sent(self):
        fake = FakeBao()
        code, _out, err = run_main(["bao-check", "--plan", "unused"], BAO_TOKEN + "\n", opener=fake)
        self.assertEqual(code, 2)
        self.assertIn("RELAY_AGENT_OPENBAO_ADDR", err)
        self.assertEqual(fake.requests, [])

    def test_fingerprint_is_openssl_s(self):
        self.assertEqual(lib.fingerprint(PUBLIC_KEY), PUBLIC_KEY_FINGERPRINT)
        for bad in ("", "-----BEGIN PUBLIC KEY-----\nAAAA\n-----END PUBLIC KEY-----\n", PUBLIC_KEY + PUBLIC_KEY,
                    PUBLIC_KEY.replace("PUBLIC", "PRIVATE")):
            with self.assertRaises(lib.Refused):
                lib.fingerprint(bad)

    def test_the_host_source_is_what_the_pull_wrapper_reads(self):
        self.assertEqual(lib.host_source(sample_plan()),
                         {"mirror_url": "https://github.com/cchifor/ailab.git",
                          "tag_pattern": r"^sample-host-v([1-9][0-9]*)$"})


# ---- the shell script ------------------------------------------------------------------------------------------------

BASH = shutil.which("bash")


@unittest.skipIf(BASH is None, "bash not available")
class ShellScriptTest(unittest.TestCase):
    def test_bash_n(self):
        for name in ("scripts/relay-agent-owner-bootstrap.sh", "scripts/tests/test-relay-agent-owner-bootstrap.sh",
                     "scripts/relay-agent-store.sh", "scripts/tests/test-relay-agent-store.sh"):
            done = subprocess.run([BASH, "-n", name], cwd=ROOT, capture_output=True, text=True, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)

    def test_the_behaviour_test_passes(self):
        done = subprocess.run([BASH, "scripts/tests/test-relay-agent-owner-bootstrap.sh"], cwd=ROOT,
                              capture_output=True, text=True, timeout=900)
        self.assertEqual(done.returncode, 0, (done.stdout + done.stderr)[-6000:])
        self.assertNotIn("FAIL ", done.stdout)
        self.assertRegex(done.stdout, r"all \d+ checks passed")

    def test_the_store_script_s_behaviour_test_passes(self):
        done = subprocess.run([BASH, "scripts/tests/test-relay-agent-store.sh"], cwd=ROOT, capture_output=True, text=True,
                              timeout=300)
        self.assertEqual(done.returncode, 0, (done.stdout + done.stderr)[-6000:])
        self.assertRegex(done.stdout, r"all \d+ checks passed")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--write-sample":
        write_sample(sys.argv[2])
    else:
        unittest.main()
