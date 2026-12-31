#!/usr/bin/env python3
"""The Proxmox identity of the Relay agent VMs (VM-per-agent provider, relay issue 1051).

Reads kubernetes/infra/relay-agent-identity/identity.yaml: the pools, the automation users and their API
tokens, the roles, the ACL rows, the VMID bands, the template VMID, the storage and the next-id range. The
one-time owner bootstrap (scripts/relay-agent-owner-bootstrap.sh) creates what the file names; this script is
what refuses a bad file, in CI and before the bootstrap. It talks to nothing: no network, no credential, no
Proxmox, no OpenBao.

    python3 scripts/relay_agent_identity.py check              # the committed file; nulls are "not chosen yet"
    python3 scripts/relay_agent_identity.py check --complete   # also: no null, and the node's VNet is named
    python3 scripts/relay_agent_identity.py plan               # the resolved JSON the owner bootstrap reads

`plan` implies `--complete`. Its output has the schema `relay-agent-identity-plan/1`, which
scripts/relay_agent_bootstrap_lib.py (`plan-check`) reads: node, nodes, store (the capped volume and the two
storages in it), capacity, guest (from site.yaml, null while not chosen), api_address (the node's
ansible_host of inventory/hosts.yml: where its Proxmox API answers), networks (vnets.yaml), host_pull, pools, roles, users, tokens, acls (concrete paths), vmid_bands, template_vmid, next_id.

The rules are a closed list, not a filter of bad words: for each token, the ACL path forms it may have, and for
each form the privileges a role on it may hold (TOKEN_PATHS). Anything else is refused. The lists repeat the
adopted design of 2026-12-25 and the "Resulting ACL table for S19" of the relay repository's
packages/vm-provider-proxmox/README.md. Change them there first, then here.

Exit status: 0 good, 1 the file breaks a rule, 2 a file could not be read.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "edge"))
import agent_pins  # noqa: E402

IDENTITY = ROOT / "kubernetes/infra/relay-agent-identity/identity.yaml"
VNETS = ROOT / "kubernetes/infra/relay-agent-sdn/vnets.yaml"
SITE = ROOT / "kubernetes/infra/relay-agent-identity/site.yaml"

PLAN_SCHEMA = "relay-agent-identity-plan/1"

TOP_KEYS = {"version", "node", "pools", "template", "users", "tokens", "roles", "acl", "vmid", "storage", "capacity",
            "host_pull"}
POOL_KEYS = {"agent", "build"}
TOKEN_NAMES = ("iac-vm", "iac-sdn", "provider-test", "provider")
TOKEN_KEYS = {"user", "token_id", "expire_days", "openbao"}
OPENBAO_KEYS = {"mount", "path", "field"}
ACL_KEYS = {"token", "path", "role", "propagate"}
VMID_KEYS = {"agent_band", "build_band", "template", "next_id"}
BAND_KEYS = {"lower", "upper"}
STORAGE_KEYS = {"vm_disk", "image", "dedicated"}
DEDICATED_NAMES = ("source_vg", "source_pool", "vg", "pool")
DEDICATED_SIZES = ("size_gib", "image_gib")
CAPACITY_KEYS = {"guests", "memory_reserve_mib", "source_pool_max_percent", "disk_limits"}
DISK_LIMIT_KEYS = {"read", "write", "iops_read", "iops_write"}  # the names of the provider's `speed` block
# The storages other guests of the estate are on. No agent disk and no image of this work goes there.
ESTATE_STORAGES = ("local", "local-lvm", "qnap-nfs")
# Inside the store, next to the disk pool and the image volume: the pool's metadata, LVM's spare copy of it, and
# free extents for the volume group itself.
STORE_METADATA_GIB = 1
STORE_RESERVE_GIB = 2
STORE_POOL_MIN_GIB = 32
HOST_PULL_KEYS = {"mirror_url", "tag_pattern", "other_hosts"}

ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
LVM_NAME = re.compile(r"^[a-z][a-z0-9]{0,30}$")  # no hyphen: device mapper would double it
USER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}@pve$")  # the pve realm, no password: only a token acts
TOKEN_ID = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{0,62}$")
ROLE = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,62}$")
TEXT = re.compile(r"^[\x20-\x7e]{0,200}$")
KV_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
SDN_ID = re.compile(r"^[a-z][a-z0-9]{0,7}$")
MIRROR = re.compile(r"^https://[A-Za-z0-9.-]+(/[A-Za-z0-9._-]+)+$")

VMID_MIN, VMID_MAX = 100, 999999999
# Every existing guest of ailab and cloudlab has a VMID in this range (CLAUDE.md, Inventory).
ESTATE_VMIDS = (4000, 6999)

# Where each token's secret is delivered (KV v2, mount `af`). The two applier tokens are under a prefix only
# the applier's Kubernetes-auth roles read; the provider tokens are under another, which those roles cannot.
OPENBAO_MOUNT = "af"
OPENBAO_FIELD = "api_token"
OPENBAO_PATHS = {
    "iac-vm": "relay-agent-iac/pve-vm",
    "iac-sdn": "relay-agent-iac/pve-sdn",
    "provider-test": "relay-agent-vm/provider-test",
    "provider": "relay-agent-vm/provider",
}

# ---- the privilege lists ---------------------------------------------------------------------------------------

_APPLIER_POOL = frozenset({
    "VM.Allocate", "VM.Clone", "VM.Audit", "VM.PowerMgmt",
    "VM.Config.Options", "VM.Config.CPU", "VM.Config.Memory", "VM.Config.Disk", "VM.Config.Network",
    "VM.Config.CDROM", "VM.Config.Cloudinit", "VM.Config.HWType",
    "VM.GuestAgent.Audit", "VM.GuestAgent.FileWrite", "Pool.Audit",
})
_PROVIDER_PATHS = {
    "/pool/{agent_pool}": (frozenset({
        "VM.Allocate", "VM.Audit", "VM.PowerMgmt", "VM.Config.Options", "VM.Config.CPU", "VM.Config.Memory",
        "VM.Config.Disk", "VM.GuestAgent.Audit", "VM.GuestAgent.FileWrite", "Pool.Audit",
    }), False),
    # The template, by its pool. Not by its VMID: Proxmox deletes the rows of a VM together with the VM, so a row on
    # /vms/<template VMID> ends with every new image.
    "/pool/{build_pool}": (frozenset({"VM.Clone", "VM.Audit"}), False),
    "/storage/{vm_disk_storage}": (frozenset({"Datastore.AllocateSpace", "Datastore.Audit"}), False),
    "/sdn/zones/{zone}/{vnet}": (frozenset({"SDN.Use"}), False),
}
# token -> path form -> (the privileges a role on that path may hold, whether `propagate: true` is allowed).
TOKEN_PATHS = {
    "iac-vm": {
        # No row on the agent pool at all: the applier builds and tests in the build pool, and an agent VM
        # holds a secret. The file read exists on the build pool only.
        "/pool/{build_pool}": (_APPLIER_POOL | {"VM.GuestAgent.FileRead"}, False),
        "/storage/{vm_disk_storage}": (frozenset({"Datastore.AllocateSpace", "Datastore.Audit"}), False),
        "/storage/{image_storage}": (
            frozenset({"Datastore.AllocateTemplate", "Datastore.AllocateSpace", "Datastore.Audit"}), False),
        "/sdn/zones/{zone}": (frozenset({"SDN.Use", "SDN.Audit"}), True),
        "/sdn/zones/{zone}/{vnet}": (frozenset({"SDN.Use", "SDN.Audit"}), False),
        "/nodes/{node}": (frozenset({"Sys.AccessNetwork"}), False),
    },
    "iac-sdn": {
        "/sdn": (frozenset({"SDN.Allocate", "SDN.Audit"}), True),
    },
    "provider-test": _PROVIDER_PATHS,
    "provider": _PROVIDER_PATHS,
}
# Without these on its pool a token is not refused: the listing leaves the VMs out (VM.Audit) or names no pool (Pool.Audit),
# and a site with VMs reads as an empty one.
MUST_SEE = frozenset({"VM.Audit", "Pool.Audit"})
# The rows without Pool.Audit, one for each provider token: (token, path form, role). The build pool is not the provider's own:
# it looks for no VM of a site there, it asks for the template by its VMID. No other row is excepted, and these two may not
# have Pool.Audit at all.
READS_NO_POOL = frozenset({
    ("provider-test", "/pool/{build_pool}", "RelayAgentVmTemplate"),
    ("provider", "/pool/{build_pool}", "RelayAgentVmTemplate"),
})
ALLOWED_PRIVILEGES = frozenset().union(*(privs for forms in TOKEN_PATHS.values() for privs, _ in forms.values()))

PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")
POOL_COMMENTS = {
    "agent": "Relay agent VMs and their holder VMs. The template is never a member.",
    "build": "Relay agent VM build VM, template and R0/R1 test VM. Never an agent VM.",
}


class IdentityError(ValueError):
    """The file breaks a rule. `errors` holds every finding, not only the first."""

    def __init__(self, errors):
        super().__init__("agent VM identity: " + "; ".join(errors))
        self.errors = list(errors)


def _whole(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _keys(value, allowed, where, errors):
    """True when `value` is a mapping with exactly the keys `allowed`."""
    if not isinstance(value, dict):
        errors.append(f"{where}: must be a mapping")
        return False
    for key in sorted(set(value) - allowed, key=str):
        errors.append(f"{where}: unknown key {key!r}")
    for key in sorted(allowed - set(value)):
        errors.append(f"{where}: missing key {key!r}")
    return set(value) == allowed


def _band(value, where, errors, unset):
    """(lower, upper) when both are set, sound and outside the range of the estate's own guests; None otherwise."""
    if not _keys(value, BAND_KEYS, where, errors):
        return None
    lower, upper = value["lower"], value["upper"]
    if lower is None and upper is None:
        unset.append(where)
        return None
    if lower is None or upper is None:
        errors.append(f"{where}: lower and upper are set together")
        return None
    if not (_whole(lower) and _whole(upper)):
        errors.append(f"{where}: lower and upper must be whole numbers")
        return None
    if not VMID_MIN <= lower <= upper <= VMID_MAX:
        errors.append(f"{where}: needs {VMID_MIN} <= lower <= upper <= {VMID_MAX}, got {lower}-{upper}")
        return None
    if not (upper < ESTATE_VMIDS[0] or lower > ESTATE_VMIDS[1]):
        errors.append(
            f"{where}: {lower}-{upper} touches {ESTATE_VMIDS[0]}-{ESTATE_VMIDS[1]}, where every existing guest "
            "of ailab and cloudlab lives"
        )
        return None
    return (lower, upper)


def vnet_of(vnets, node):
    """{zone, vnet} of the node's row of vnets.yaml; a value is None while the row has not chosen it."""
    row = {}
    if isinstance(vnets, dict) and isinstance(vnets.get("hosts"), dict):
        row = vnets["hosts"].get(node) or {}
    out = {}
    for key in ("zone", "vnet"):
        value = row.get(key) if isinstance(row, dict) else None
        out[key] = value if isinstance(value, str) and SDN_ID.match(value) else None
    return out


def values(spec, vnets=None) -> dict:
    """What each path placeholder stands for; None while the choice is not recorded. Assumes a valid shape."""
    net = vnet_of(vnets, spec.get("node"))
    return {
        "agent_pool": spec["pools"]["agent"],
        "build_pool": spec["pools"]["build"],
        "vm_disk_storage": spec["storage"]["vm_disk"],
        "image_storage": spec["storage"]["image"],
        "node": spec["node"],
        "zone": net["zone"],
        "vnet": net["vnet"],
    }


def store_pool_gib(store) -> int:
    """The size of the VM disk pool: the store less the image volume, two copies of the metadata, the reserve."""
    return store["size_gib"] - store["image_gib"] - 2 * STORE_METADATA_GIB - STORE_RESERVE_GIB


def validate(spec, nodes, *, complete=False, vnets=None) -> list[str]:
    """Every rule the file breaks, as text. Empty means the file is good.

    spec      the parsed identity.yaml
    nodes     the Proxmox host names (pve_nodes of inventory/hosts.yml)
    complete  also refuse every null, and a node whose row of vnets.yaml names no zone or VNet
    vnets     the parsed kubernetes/infra/relay-agent-sdn/vnets.yaml; needed by `complete` only
    """
    errors: list[str] = []
    unset: list[str] = []
    if not _keys(spec, TOP_KEYS, "identity.yaml", errors):
        return errors
    if spec["version"] != 1:
        errors.append(f"version {spec['version']!r}: this reader knows version 1")

    node = spec["node"]
    if not isinstance(node, str) or node not in nodes:
        errors.append(f"node: {node!r} is not a Proxmox host of the inventory")

    # ---- pools and the template's pool ----
    pools_ok = _keys(spec["pools"], POOL_KEYS, "pools", errors)
    if pools_ok:
        for key in sorted(POOL_KEYS):
            if not isinstance(spec["pools"][key], str) or not ID.match(spec["pools"][key]):
                errors.append(f"pools.{key}: {spec['pools'][key]!r} is not a flat Proxmox pool id")
                pools_ok = False
        if pools_ok and spec["pools"]["agent"] == spec["pools"]["build"]:
            errors.append("pools: the build pool must not be the agent pool")
    if _keys(spec["template"], {"pool"}, "template", errors) and spec["template"]["pool"] != "build":
        errors.append(
            f"template.pool: {spec['template']['pool']!r}; the template is a member of the build pool and never "
            "of the agent pool, where the provider tokens hold VM.Allocate (the right to delete a member)"
        )

    # ---- users and tokens ----
    users = spec["users"]
    if not isinstance(users, dict) or not users:
        errors.append("users: must be a mapping of user id to comment")
        users = {}
    for user, comment in users.items():
        if not isinstance(user, str) or not USER.match(user):
            errors.append(f"users.{user}: not <name>@pve (a pve-realm user has no password; only its token acts)")
        if not isinstance(comment, str) or not TEXT.match(comment):
            errors.append(f"users.{user}: the comment must be up to 200 printable ASCII characters")

    tokens = spec["tokens"]
    tokens_ok = _keys(tokens, set(TOKEN_NAMES), "tokens", errors)
    seen_user = {}
    if tokens_ok:
        for name in TOKEN_NAMES:
            token, where = tokens[name], f"tokens.{name}"
            if not _keys(token, TOKEN_KEYS, where, errors):
                tokens_ok = False
                continue
            if token["user"] not in users:
                errors.append(f"{where}.user: {token['user']!r} is not under `users`")
            elif token["user"] in seen_user:
                errors.append(
                    f"{where}.user: {token['user']} is also the user of {seen_user[token['user']]}; one token "
                    "per user, because a privilege-separated token is bounded by its user's rights"
                )
            else:
                seen_user[token["user"]] = name
            if not isinstance(token["token_id"], str) or not TOKEN_ID.match(token["token_id"]):
                errors.append(f"{where}.token_id: {token['token_id']!r} is not a Proxmox token id")
            if token["expire_days"] is None:
                unset.append(f"{where}.expire_days")
            elif not (_whole(token["expire_days"]) and 1 <= token["expire_days"] <= 366):
                errors.append(f"{where}.expire_days: must be a whole number from 1 to 366")
            if _keys(token["openbao"], OPENBAO_KEYS, f"{where}.openbao", errors):
                want = {"mount": OPENBAO_MOUNT, "path": OPENBAO_PATHS[name], "field": OPENBAO_FIELD}
                if token["openbao"] != want:
                    errors.append(
                        f"{where}.openbao: must be {want['mount']}/{want['path']} field {want['field']}; the "
                        "applier's Kubernetes-auth roles read relay-agent-iac/ and nothing under relay-agent-vm/"
                    )
        for user in sorted(set(users) - set(seen_user), key=str):
            errors.append(f"users.{user}: has no token")

    # ---- roles ----
    roles = spec["roles"]
    if not isinstance(roles, dict) or not roles:
        errors.append("roles: must be a mapping of role id to privilege list")
        roles = {}
    for role, privs in roles.items():
        where = f"roles.{role}"
        if not isinstance(role, str) or not ROLE.match(role):
            errors.append(f"{where}: not a role id (letters and digits)")
        if not isinstance(privs, list) or not privs or not all(isinstance(p, str) for p in privs):
            errors.append(f"{where}: must be a non-empty list of privilege names")
            continue
        if len(set(privs)) != len(privs):
            errors.append(f"{where}: names a privilege twice")
        for priv in sorted(set(privs) - ALLOWED_PRIVILEGES):
            errors.append(f"{where}: {priv} is outside the allowed list of every token")

    # ---- vmid ----
    bands = {}
    template_vmid = None
    if _keys(spec["vmid"], VMID_KEYS, "vmid", errors):
        vmid = spec["vmid"]
        for key in ("agent_band", "build_band", "next_id"):
            bands[key] = _band(vmid[key], f"vmid.{key}", errors, unset)
        if vmid["template"] is None:
            unset.append("vmid.template")
        elif not _whole(vmid["template"]) or not VMID_MIN <= vmid["template"] <= VMID_MAX:
            errors.append(f"vmid.template: must be a whole number from {VMID_MIN} to {VMID_MAX}")
        elif ESTATE_VMIDS[0] <= vmid["template"] <= ESTATE_VMIDS[1]:
            errors.append(f"vmid.template: {vmid['template']} is inside {ESTATE_VMIDS[0]}-{ESTATE_VMIDS[1]}")
        else:
            template_vmid = vmid["template"]
        named = [(key, band) for key, band in bands.items() if band is not None]
        for index, (key, band) in enumerate(named):
            for other_key, other in named[index + 1:]:
                if not (band[1] < other[0] or other[1] < band[0]):
                    errors.append(
                        f"vmid.{key} {band[0]}-{band[1]} overlaps vmid.{other_key} {other[0]}-{other[1]}; the "
                        "bands and the next-id range are pairwise disjoint"
                    )
            if template_vmid is not None and band[0] <= template_vmid <= band[1]:
                errors.append(f"vmid.template: {template_vmid} is inside vmid.{key} {band[0]}-{band[1]}")

    # ---- storage ----
    storage_ok = _keys(spec["storage"], STORAGE_KEYS, "storage", errors)
    if storage_ok:
        storage = spec["storage"]
        for key in ("vm_disk", "image"):
            if storage[key] is None:
                unset.append(f"storage.{key}")
            elif not isinstance(storage[key], str) or not ID.match(storage[key]):
                errors.append(f"storage.{key}: {storage[key]!r} is not a storage id")
        if storage["vm_disk"] is not None and storage["vm_disk"] == storage["image"]:
            errors.append("storage: vm_disk and image are two storages (a thin pool, and a directory)")
        for key in ("vm_disk", "image"):
            if storage[key] in ESTATE_STORAGES:
                errors.append(f"storage.{key}: {storage[key]} holds other guests of the estate; this work has storages "
                              "of its own, with a size cap (owner decision D23)")
        store = storage["dedicated"]
        if store is None:
            unset.append("storage.dedicated")
        elif _keys(store, {*DEDICATED_NAMES, *DEDICATED_SIZES}, "storage.dedicated", errors):
            for key in DEDICATED_NAMES:
                if not isinstance(store[key], str) or not LVM_NAME.match(store[key]):
                    errors.append(f"storage.dedicated.{key}: {store[key]!r} is not {LVM_NAME.pattern}")
            if store["vg"] == store["source_vg"]:
                errors.append("storage.dedicated: the store has a volume group of its own, not the one it is cut from")
            if not all(_whole(store[key]) and 1 <= store[key] <= 4096 for key in DEDICATED_SIZES):
                errors.append("storage.dedicated: size_gib and image_gib are whole numbers from 1 to 4096")
            elif store_pool_gib(store) < STORE_POOL_MIN_GIB:
                errors.append(f"storage.dedicated: {store_pool_gib(store)} GiB are left for VM disks; a store needs at "
                              f"least {STORE_POOL_MIN_GIB}")

    # ---- capacity ----
    if _keys(spec["capacity"], CAPACITY_KEYS, "capacity", errors):
        for key, low, high in (("guests", 1, 16), ("memory_reserve_mib", 1024, 65536),
                               ("source_pool_max_percent", 10, 84)):
            value = spec["capacity"][key]
            if value is None:
                unset.append(f"capacity.{key}")
            elif not (_whole(value) and low <= value <= high):
                errors.append(f"capacity.{key}: must be a whole number from {low} to {high}")
        limits = spec["capacity"]["disk_limits"]
        if limits is None:
            unset.append("capacity.disk_limits")
        elif _keys(limits, DISK_LIMIT_KEYS, "capacity.disk_limits", errors):
            errors += [f"capacity.disk_limits.{key}: must be a whole number from 10 to 100000 (0 would be no limit)"
                       for key, value in sorted(limits.items()) if not (_whole(value) and 10 <= value <= 100000)]

    # ---- host pull ----
    if _keys(spec["host_pull"], HOST_PULL_KEYS, "host_pull", errors):
        pull = spec["host_pull"]
        if pull["other_hosts"] not in ("guard", "nothing"):
            errors.append("host_pull.other_hosts: must be guard or nothing")
        if pull["mirror_url"] is None:
            unset.append("host_pull.mirror_url")
        elif not isinstance(pull["mirror_url"], str) or not MIRROR.match(pull["mirror_url"]):
            errors.append("host_pull.mirror_url: must be an https:// repository URL with no credential in it")
        if pull["tag_pattern"] is None:
            unset.append("host_pull.tag_pattern")
        elif not isinstance(pull["tag_pattern"], str) or not TEXT.match(pull["tag_pattern"]):
            errors.append("host_pull.tag_pattern: must be up to 200 printable ASCII characters")
        elif not (pull["tag_pattern"].startswith("^") and pull["tag_pattern"].endswith("$")):
            errors.append("host_pull.tag_pattern: must be anchored with ^ and $, so that it matches a whole tag")
        else:
            try:
                groups = re.compile(pull["tag_pattern"]).groups
            except re.error as err:
                errors.append(f"host_pull.tag_pattern: not a regular expression ({err})")
            else:
                if groups != 1:
                    errors.append(
                        "host_pull.tag_pattern: must have exactly one group, the release sequence a host "
                        "compares so that it never applies an older tag"
                    )

    # ---- ACL rows ----
    acl = spec["acl"]
    if not isinstance(acl, list) or not acl:
        errors.append("acl: must be a non-empty list of rows")
        acl = []
    seen_rows, used_roles, tokens_with_rows = set(), set(), set()
    for index, row in enumerate(acl):
        where = f"acl[{index}]"
        if not _keys(row, ACL_KEYS, where, errors):
            continue
        token, path, role, propagate = row["token"], row["path"], row["role"], row["propagate"]
        if token not in TOKEN_PATHS:
            errors.append(f"{where}.token: {token!r} is not one of {', '.join(TOKEN_NAMES)}")
            continue
        where = f"{where} ({token} on {path})"
        if not isinstance(path, str):
            errors.append(f"{where}: path must be a string")
            continue
        if path not in TOKEN_PATHS[token]:
            errors.append(
                f"{where}: not an ACL path of this token. Allowed: {', '.join(sorted(TOKEN_PATHS[token]))}. "
                "There is never a row on /, /vms, /nodes, /pool, /storage or under /access"
            )
            continue
        allowed, may_propagate = TOKEN_PATHS[token][path]
        if not isinstance(propagate, bool):
            errors.append(f"{where}: propagate must be true or false")
        elif propagate and not may_propagate:
            errors.append(f"{where}: propagate must be false on this path")
        if (token, path) in seen_rows:
            errors.append(f"{where}: a second row for the same token and path; one role per path")
        seen_rows.add((token, path))
        tokens_with_rows.add(token)
        if role not in roles:
            errors.append(f"{where}: role {role!r} is not under `roles`")
            continue
        used_roles.add(role)
        privs = roles[role] if isinstance(roles[role], list) else []
        for priv in sorted({p for p in privs if isinstance(p, str)} - allowed):
            errors.append(f"{where}: role {role} holds {priv}, which this token may not have on this path")
        if path.startswith("/pool/"):
            needed = MUST_SEE - {"Pool.Audit"} if (token, path, role) in READS_NO_POOL else MUST_SEE
            for priv in sorted(needed - set(privs)):
                errors.append(f"{where}: role {role} lacks {priv}: without it the pool reads as empty instead of failing")
    for role in sorted(set(roles) - used_roles, key=str):
        errors.append(f"roles.{role}: no ACL row uses it")
    for token in TOKEN_NAMES:
        if acl and token not in tokens_with_rows:
            errors.append(f"tokens.{token}: has no ACL row")

    if complete:
        for where in unset:
            errors.append(f"{where}: not set (--complete)")
        net = vnet_of(vnets, node)
        for key in ("zone", "vnet"):
            if net[key] is None:
                errors.append(
                    f"kubernetes/infra/relay-agent-sdn/vnets.yaml: hosts.{node}.{key} is not set, and an ACL "
                    "path names it (--complete)"
                )
    return errors


def guest_of(site) -> dict:
    """The size of one guest from site.yaml; a value is None while it is not chosen there."""
    def value(section, key):
        rows = site.get(section) if isinstance(site, dict) else None
        found = rows.get(key) if isinstance(rows, dict) else None
        return found if _whole(found) else None

    return {"cores": value("template", "cores"), "memory_mib": value("template", "memory_mib"),
            "root_gib": value("template", "root_disk_gb"), "workspace_gib": value("test_vm", "workspace_disk_gb")}


def api_address_of(inventory, node):
    if inventory is None:
        return None
    return (inventory["all"]["children"]["pve_nodes"]["hosts"][node] or {}).get("ansible_host")


def plan(spec, vnets, site=None, inventory=None) -> dict:
    """The resolved identity, in the schema scripts/relay_agent_bootstrap_lib.py reads. Call after a complete
    `validate`: every placeholder then has a value. `site` is the parsed site.yaml: the size of a guest, each number
    None while it is not chosen (the preflight refuses then, by name). `inventory` is the parsed inventory/hosts.yml,
    for the hosts of the cluster and the address the node's API is asked at."""
    known = values(spec, vnets)

    def resolve(path):
        def one(match):
            value = known.get(match.group(1))
            if value is None:
                raise IdentityError([f"acl path {path}: {{{match.group(1)}}} has no value"])
            return str(value)

        return PLACEHOLDER.sub(one, path)

    acls = [
        {"token": row["token"], "path": resolve(row["path"]), "role": row["role"], "propagate": row["propagate"]}
        for row in spec["acl"]
    ]
    nodes = sorted(agent_pins.pve_nodes(inventory) if inventory else [spec["node"]])  # an SDN apply reaches each host
    storage = spec["storage"]
    store = storage["dedicated"]
    vmid = spec["vmid"]
    networks = {
        node: {key: row.get(key) for key in ("zone", "vnet", "cidr", "gateway")}
        for node, row in sorted(vnets["hosts"].items())
    }
    return {
        "schema": PLAN_SCHEMA,
        "node": spec["node"],
        "nodes": nodes,
        "networks": networks,
        "store": {
            "vm_disk_id": storage["vm_disk"], "image_id": storage["image"],
            **{key: store[key] for key in (*DEDICATED_NAMES, *DEDICATED_SIZES)},
            "pool_gib": store_pool_gib(store), "metadata_gib": STORE_METADATA_GIB,
        },
        "capacity": {key: value for key, value in spec["capacity"].items() if key != "disk_limits"},
        "guest": guest_of(site),
        "api_address": api_address_of(inventory, spec["node"]),
        "host_pull": dict(spec["host_pull"]),
        "pools": [{"id": spec["pools"][key], "comment": POOL_COMMENTS[key]} for key in ("agent", "build")],
        "roles": [{"id": role, "privileges": list(privs)} for role, privs in spec["roles"].items()],
        "users": [{"id": user, "comment": comment} for user, comment in spec["users"].items()],
        "tokens": [
            {
                "name": name,
                "user": spec["tokens"][name]["user"],
                "token_id": spec["tokens"][name]["token_id"],
                "expire_days": spec["tokens"][name]["expire_days"],
                "comment": f"relay agent VMs: {name}",
                "openbao": dict(spec["tokens"][name]["openbao"]),
            }
            for name in TOKEN_NAMES
        ],
        "acls": acls,
        "vmid_bands": [dict(vmid["agent_band"]), dict(vmid["build_band"])],
        "template_vmid": vmid["template"],
        "next_id": dict(vmid["next_id"]),
    }


def load(*, complete=False, path=IDENTITY, vnets_path=VNETS):
    """(identity, vnets), validated. Raises IdentityError with every finding."""
    spec = agent_pins.load_yaml(path)
    vnets = agent_pins.load_yaml(vnets_path)
    nodes = agent_pins.pve_nodes(agent_pins.load_yaml(agent_pins.INVENTORY))
    found = validate(spec, nodes, complete=complete, vnets=vnets)
    if found:
        raise IdentityError(found)
    return spec, vnets


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check", help="validate identity.yaml")
    check.add_argument("--complete", action="store_true", help="refuse a null, and an unnamed zone or VNet")
    plan_cmd = sub.add_parser("plan", help="print the resolved identity as JSON (implies --complete)")
    for cmd in (check, plan_cmd):
        cmd.add_argument("--file", type=pathlib.Path, default=IDENTITY)
        cmd.add_argument("--vnets", type=pathlib.Path, default=VNETS)
    plan_cmd.add_argument("--site", type=pathlib.Path, default=SITE)
    args = parser.parse_args(argv)
    complete = args.command == "plan" or args.complete
    try:
        spec, vnets = load(complete=complete, path=args.file, vnets_path=args.vnets)
        out = plan(spec, vnets, agent_pins.load_yaml(args.site),
                   agent_pins.load_yaml(agent_pins.INVENTORY)) if args.command == "plan" else None
    except IdentityError as err:
        print("agent VM identity:", file=sys.stderr)
        for line in err.errors:
            print(f"  - {line}", file=sys.stderr)
        return 1
    except (OSError, KeyError, TypeError, yaml.YAMLError) as err:
        print(f"cannot read the inputs: {err!r}", file=sys.stderr)
        return 2
    if out is not None:
        json.dump(out, sys.stdout, indent=2)
        sys.stdout.write("\n")
    else:
        state = "complete" if complete else "valid (nulls are 'not chosen yet')"
        print(f"{args.file.name}: {state}; node {spec['node']}; tokens: {', '.join(TOKEN_NAMES)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
