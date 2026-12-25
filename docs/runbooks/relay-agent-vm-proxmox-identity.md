# Runbook: Proxmox identity for Relay agent VMs

Status: **DRAFT, nothing applied.** No command on this page has been run against the estate. It was
written from the Proxmox VE 9.3.1 API schema and from general knowledge; the estate ran 9.2.x at
discovery. Every step that depends on an unproved fact says so, and
[What is not proved](#what-is-not-proved) lists them together.

This is stage S19 of the VM-per-agent provider plan (relay repository,
`docs/plans/2026-12-25-vm-provider/plan.md`, sections A5 to A7 and D). It gives the Relay VM agent
a Proxmox credential that can create, start, stop and delete agent VMs in one pool on `ai-node3`,
and nothing else. The privilege set is the "Resulting ACL table for S19" in the relay repository's
`packages/vm-provider-proxmox/README.md`. If that table changes, change
`tofu/relay-agent-vm-scope.tf` and this page with it.

Every step here is an operator act. Nothing is run by an agent session.

## What is where

| Thing | Where | Why |
| --- | --- | --- |
| The two pools, the four roles | OpenTofu, `tofu/relay-agent-vm.tf` | No secret; reviewable as a plan |
| The privilege lists and every choice | `tofu/relay-agent-vm-scope.tf` | One reviewed place; needs no provider to validate |
| The users, the tokens, the ACLs | This page, with `pveum` | A token secret must not reach OpenTofu state, argv or scrollback. An ACL names a token that must exist first |
| The storage id, the `next-id` range | This page | Host and datacenter configuration the operator owns |
| The template | `docs/runbooks/relay-agent-vm-template.md` (S18b) | A separate act |
| The agent bridge and VLAN | S20b, `docs/network-plan.md` | Owner decision O1 |

`tofu@pve!tofu` is the credential OpenTofu itself uses. It is never given to the VM agent and no
token is added to the `tofu@pve` user.

## Decisions to record first

Record each one by changing the variable's **default** in `tofu/relay-agent-vm-scope.tf`, in the
pull request. They are not secrets, and `terraform.tfvars` is gitignored, so a value set there is
reviewed by nobody.

| Variable | Decision | Who | Default in the draft |
| --- | --- | --- | --- |
| `relay_agent_vm_enrolment_mode` | O12: `delivered-secret` or `attested-key` | Owner | `delivered-secret` |
| `relay_agent_vm_network_owner` | O13: `template` or `backend` | Owner | `template` |
| `relay_agent_vm_vmid_band` | The production VMID band | Operator | none |
| `relay_agent_vm_test_vmid_band` | The test VMID sub-band, disjoint from production | Operator | none |
| `relay_agent_vm_template_vmid` | The template's VMID, outside both bands | Operator, at S18b | none |
| `relay_agent_vm_bridge`, `relay_agent_vm_vlan_tag` | The agent segment: operator decides (O1), see `docs/network-plan.md` | Owner, then S20b | none |
| `relay_agent_vm_storage_id` | The storage id's name | Operator | `relay-agent` |
| `relay_agent_vm_pool_id`, `relay_agent_vm_test_pool_id` | The pool names | Operator | `relay-agent-vms`, `relay-agent-vms-test` |
| `relay_agent_vm_sdn_zone` | The zone in the bridge's ACL path | Confirmed on the host, step 0 | `localnetwork` |

The module refuses: a band inside 4000-6999 (every guest of ailab and cloudlab is there, see
`CLAUDE.md`, Inventory); overlapping bands; a template VMID inside a band; `local`, `local-lvm` or
`qnap-nfs` as the agent storage; and `SDN.Use` on `vmbr0` with no tag.

The pools and roles can be applied before O1 is decided. The bridge ACL and the template ACL cannot
be set until their values exist; until then a clone is refused, which is the safe side.

## 0. Before anything: read the host

Read-only, on `ai-node3` as root (`python scripts/node-ssh.py 192.168.0.4 "<cmd>"`).

```bash
pveversion
# Every privilege name the host knows. Each name in tofu/relay-agent-vm-scope.tf must be in it.
pvesh get /access/roles/Administrator --output-format json
# The zone that holds the host bridges, and the bridges in it.
pvesh get /nodes/ai-node3/sdn/zones --output-format json
# The current next-id range, if one is set.
pvesh get /cluster/options --output-format json
# Every VMID in use, cluster-wide.
pvesh get /cluster/resources --type vm --output-format json
# What the volume group can still give (for the storage choice below).
vgs --units g pve
lvs --units g -o lv_name,lv_size,data_percent,metadata_percent,zero pve
```

Stop if a privilege name is missing: a role that names an unknown privilege cannot be created. In
particular `VM.GuestAgent.FileWrite` and `VM.GuestAgent.FileRead` are from the 9.3.1 schema and are
unconfirmed on 9.2.x. Take the difference back to the privilege note; do not substitute
`VM.GuestAgent.Unrestricted` or any wider name.

Stop if the zone is not `localnetwork`, and record the real name in `relay_agent_vm_sdn_zone`.

## 1. Pools and roles (OpenTofu)

```bash
just fmt
just plan      # attach the output to the pull request
```

Expected: 6 to add (2 pools, 4 roles), 0 to change, 0 to destroy. Anything else in the plan is
drift in the existing module and is settled before this is applied.

**Where the apply runs is the operator's decision.** The plan says nothing is applied from an
agent's workstation session. This module's state is local (`tofu/terraform.tfstate`, gitignored),
so the apply runs wherever that state file lives. Applying creates objects that bind no principal:
a pool with no member and a role with no ACL give nobody anything.

Unproved: whether the `Tofu` role may create roles. If the apply is refused for the roles, create
them as root with the same lists (`tofu output relay_agent_vm_roles` prints them) and import them:

```bash
pveum role add RelayAgentVmPool --privs "VM.Allocate VM.Audit VM.PowerMgmt VM.Config.Options VM.Config.CPU VM.Config.Memory VM.Config.Disk VM.GuestAgent.FileWrite"
pveum role add RelayAgentVmTemplate --privs "VM.Clone VM.Audit"
pveum role add RelayAgentVmStorage --privs "Datastore.AllocateSpace Datastore.Audit"
pveum role add RelayAgentVmBridge --privs "SDN.Use"
```

Those four lists are the O12 and O13 defaults. Under `attested-key`, `VM.GuestAgent.FileRead`
replaces `VM.GuestAgent.FileWrite`. Under `backend`, `VM.Config.Network` is added to
`RelayAgentVmPool`; that lets the token change a NIC's bridge, tag, firewall flag and MAC, bounded
only by `SDN.Use`.

Read back:

```bash
pveum role list --output-format json     # the four roles, with exactly those privileges
pveum pool list
```

## 2. Storage

Agent disks go on a dedicated storage id that exists only on `ai-node3`. The credential gets
nothing on `local-lvm` or `qnap-nfs`. `ai-node3` is the only node whose thin pool zeroes reused
blocks (`ansible/roles/pve_base/defaults/main.yml`, `pve_thin_pool_zero`).

The operator chooses one of two shapes.

| Shape | What it is | Quota | Cost |
| --- | --- | --- | --- |
| Own thin pool | A new thin pool, and a storage id on it | The pool's size | Needs free extents in the volume group or another device. A thin pool cannot be shrunk, so `pve/data` cannot give space back |
| Alias | A second storage id on the existing `pve/data` | None | The content list of the alias shows every guest volume in `pve/data`, and the token has `Datastore.Audit` on it. Agent VMs compete with `talos-cp3`'s neighbours for the same pool (`docs/runbooks/relay-worker-capacity.md`, "Disk I/O limits") |

Alias form (draft; the id is `relay_agent_vm_storage_id`):

```bash
pvesm add lvmthin relay-agent --vgname pve --thinpool data --content images --nodes ai-node3
```

For an own thin pool, create the pool first, set its zero flag on, and name it in `--thinpool`.

Read back:

```bash
pvesm status --storage relay-agent                    # active, on ai-node3
pvesh get /storage/relay-agent --output-format json   # nodes: ai-node3 only; content: images only
lvs --noheadings --binary -o zero pve/<thin pool>     # 1
```

The template's disks must be on this storage. The client makes linked clones and never sends a
target storage, so a clone lands where the template's disk is. This is a requirement on S18b.

Do not add the storage to either pool. Its ACL is set on `/storage/<id>` directly.

## 3. VMID band and `next-id`

Choose the production band and the test sub-band. Both must be free in the step 0 listing and
outside 4000-6999. Record them as the variable defaults and in the `CLAUDE.md` inventory table.

The datacenter `next-id` range is where the UI and `/cluster/nextid` take a free id from. Set it so
that it does not include either band, so that nobody is handed a band id by accident:

```bash
pvesh set /cluster/options --next-id lower=<LOWER>,upper=<UPPER>
pvesh get /cluster/options --output-format json       # read back
```

The range is one interval, so the bands sit wholly above its upper bound or below its lower one.
The existing modules name their VMIDs explicitly and are not affected.

**The band is not enforced by Proxmox.** `VM.Allocate` on the pool lets the token create a VM with
any free VMID, as long as it goes into the pool. The band is enforced by the client's scope check
and by this reservation. The ACL confines the token to pool members, whatever their id.

## 4. Users and tokens

Two users, one token each, both privilege-separated. Two users rather than two tokens of one user,
because a privilege-separated token holds the intersection of its own ACLs and its user's: with one
user, that user would hold the union of production and test.

| Set | User | Pool | Used by |
| --- | --- | --- | --- |
| Test | `relay-vm-test@pve` | `relay-agent-vms-test` | S22 to S25, from the operator-arranged host; revoked at S37b |
| Production | `relay-vm@pve` | `relay-agent-vms` | The VM agent (S34) |

Mint the test set first. Mint the production token only when S34 has defined where the VM agent
reads it from.

```bash
pveum user add relay-vm-test@pve --comment "Relay agent VM provider, live tests S22-S25"
pveum user add relay-vm@pve --comment "Relay agent VM provider"
```

Neither user has a password, so neither can log in; only a token acts.

### Check the pipe with a throwaway token

The token secret is printed once. This checks that the pipe below works before a real secret goes
through it. The throwaway user has no ACL, so its token can do nothing.

```bash
python scripts/node-ssh.py 192.168.0.4 "pveum user add relay-vm-pipecheck@pve"
python scripts/node-ssh.py 192.168.0.4 \
  "pveum user token add relay-vm-pipecheck@pve check --privsep 1 --output-format json" \
  | python -c 'import json,sys; d=json.load(sys.stdin); sys.stdout.write(d["full-tokenid"]+"="+d["value"])' \
  | wc -c
python scripts/node-ssh.py 192.168.0.4 "pveum user delete relay-vm-pipecheck@pve"
```

Expected: a byte count of the token id plus 37 (`=` and a UUID), and no secret on the screen. If
the JSON field names differ on this version, fix the pipe here, not with a real token.

### Mint and store

The token id carries its period, so that two can overlap during a rotation (`agent-<yyyymm>`). The
lifetime is the owner's choice; the example is 90 days. `<BAO_MOUNT>` and `<BAO_PATH>` are the
operator's: for the production token S34 defines them with the VM agent's read policy. A path under
`af/estate/` is rewritten from its seed every day (`docs/runbooks/openbao-estate-credentials.md`),
so use one only together with its seed.

Run from the workstation, in one pipeline. The OpenBao login is the operator ceremony of
`docs/runbooks/openbao-estate-credentials.md`, "Reading a value": inline, never exported.

```bash
EXPIRE="$(date -u -d '+90 days' +%s)"
python scripts/node-ssh.py 192.168.0.4 \
  "pveum user token add relay-vm-test@pve agent-<yyyymm> --privsep 1 --expire $EXPIRE --comment 'S22-S25' --output-format json" \
  | python -c 'import json,sys; d=json.load(sys.stdin); sys.stdout.write(d["full-tokenid"]+"="+d["value"])' \
  | BAO_TOKEN="$(<operator ceremony>)" bao kv put -mount=<BAO_MOUNT> <BAO_PATH> api_token=-
```

The stored value is one line, `user@realm!tokenid=secret`, which is the format the client's token
file holds. If the last stage of the pipe fails, the secret is gone: remove the token
(`pveum user token remove relay-vm-test@pve agent-<yyyymm>`) and mint again. Never re-run with the
output going to the terminal.

Read back, without the value:

```bash
pveum user token list relay-vm-test@pve --output-format json   # privsep 1, the expiry
bao kv get -mount=<BAO_MOUNT> -field=api_token <BAO_PATH> | wc -c
```

## 5. ACLs

Each row is set twice: once for the user and once for its token. Every one is `--propagate 0`.
`tofu output relay_agent_vm_acl_rows` prints the rows from the recorded decisions; a `null` path is
a decision not yet recorded, and that row waits.

| Path | Role |
| --- | --- |
| `/pool/<pool of the set>` | `RelayAgentVmPool` |
| `/vms/<template VMID>` | `RelayAgentVmTemplate` |
| `/storage/<agent storage>` | `RelayAgentVmStorage` |
| `/sdn/zones/<zone>/<agent bridge>[/<VLAN tag>]` | `RelayAgentVmBridge` |

On a node, as root, for the test set. The token id contains `!`, so it stays in single quotes:

```bash
grant() {   # grant <--users|--tokens> <principal>
  pveum acl modify /pool/relay-agent-vms-test "$1" "$2" --roles RelayAgentVmPool --propagate 0
  pveum acl modify /vms/<TEMPLATE_VMID> "$1" "$2" --roles RelayAgentVmTemplate --propagate 0
  pveum acl modify /storage/relay-agent "$1" "$2" --roles RelayAgentVmStorage --propagate 0
  pveum acl modify '<SDN_PATH>' "$1" "$2" --roles RelayAgentVmBridge --propagate 0
}
grant --users 'relay-vm-test@pve'
grant --tokens 'relay-vm-test@pve!agent-<yyyymm>'
```

The production set is the same with `relay-vm@pve`, its token and `/pool/relay-agent-vms`.

**The bridge path.** A clone copies the template's NIC, so the token needs `SDN.Use` on the agent
bridge even though, under the O13 default, it can never change a NIC.

- Grant it on the narrowest path that is the agent segment: `/sdn/zones/<zone>/<bridge>/<tag>` when
  the segment is a tag, `/sdn/zones/<zone>/<bridge>` when the bridge itself is the segment.
- Never grant it on `/sdn/zones/<zone>/vmbr0`, on the zone, or on `/sdn`. If O1 puts the segment on
  a tag of `vmbr0`, the path is the tag path only.
- The path form is from general knowledge. The schema says only "on any used bridge or vnet".

Never: an ACL on `/`, `/vms`, `/nodes`, `/storage`, `/pool` or `/sdn`; a role other than these
four; the template in a pool; propagation on.

Read back:

```bash
pveum acl list --output-format json
pveum user token permissions relay-vm-test@pve agent-<yyyymm> --output-format json
```

Expected: exactly four paths for the token, each with exactly the privileges of its role, and the
same four for the user. No other path.

## 6. The 403 proof

`scripts/pve-403-proof.sh` sends each call the token must be refused and records the HTTP status.
`scripts/pve-403-proof.sh --list` prints the probes and sends nothing.

The proof therefore needs the template (S18b) and the agent bridge (O1, S20b) to exist. Sections 1
to 5 do not, apart from the two ACL rows that name them.

Preconditions, all operator acts:

1. The template exists, outside both pools, with `protection=1` (S18b). The script reads the flag
   back and does not send the delete probe without it.
2. A stopped scratch VM in the test pool with a VMID in the test sub-band, cloned as root:
   `qm clone <TEMPLATE_VMID> <SCRATCH_VMID> --pool relay-agent-vms-test --name s19-scratch`.
3. The test token in a file on tmpfs on the host for the live runs, one line, mode 0600, written
   there from OpenBao by the operator ceremony.
4. The CA that signs the API certificate, as a file. The script has no insecure mode.

```bash
PVE_ORIGIN=https://<host>:8006 PVE_CA_FILE=<ca.pem> PVE_TOKEN_FILE=/run/<tmpfs>/pve-token \
NODE=ai-node3 OTHER_NODES="ai-node1 ai-node2" POOL=relay-agent-vms-test \
SCRATCH_VMID=<n> TEMPLATE_VMID=<n> FOREIGN_VMID=<a VM outside the pool, on ai-node3> \
STORAGE=relay-agent FOREIGN_STORAGES="local-lvm qnap-nfs" \
FOREIGN_VOLUME="relay-agent:vm-<FOREIGN_VMID>-disk-0" \
AGENT_BRIDGE=<bridge> LAN_BRIDGE=vmbr0 NETWORK_OWNER=template \
  scripts/pve-403-proof.sh > s19-403.md
```

Commit the report as `docs/plans/2026-12-25-vm-provider/results/s19-403.md` in the relay
repository. Then remove the scratch VM as root.

How to read it:

- The three controls must be 200. The second one, a read of the scratch VM, is also the proof that
  an ACL on the pool with `--propagate 0` reaches the pool's members. If it is not 200, the pool
  ACL does not work without propagation; that goes back to the owner, it is not fixed by turning
  propagation on.
- A probe passes on 403 only. 401 means the token is dead. 500 or 200 means Proxmox did not refuse
  on permission; the probes are built so that such a call still changes nothing (a wrong digest, a
  VMID that exists, a protected template), but read the row before anything else is done.
- A row that is not 403 is a finding. Do not widen or narrow an ACL to turn it green without the
  privilege note being changed first.

**Two rows are expected not to be 403.** "Create on ai-node1" and "Create on ai-node2". The plan's
success measure asks for a 403 there, and the ACL model cannot give one: `VM.Allocate` on a pool is
not scoped to a node, so the token may create a VM with no disk and no NIC, in its pool, on any
node. It cannot give that VM a disk (no storage privilege off `ai-node3`) or a NIC (no
`VM.Config.Network`), and it cannot clone there (the template is on `ai-node3`). It can set its
memory and cores and start it. Only the client's scope check keeps the agent off the other nodes.
This is an open issue for the plan owner: accept it and state it in the S27 threat model, or find
another control. The "Clone on" rows are also likely to be 500 rather than 403, because the
permission passes and the template is simply not on that node.

## 7. Capacity measurement on `ai-node3`

A hard precondition of S22: a fresh reading that fits one agent VM of 8 vCPU, 16 GiB of fixed
memory and a 120 GiB root disk, plus its workspace volume and the template. The reading of
2026-11-08 in `docs/runbooks/relay-worker-capacity.md` is stale and does not count.

Read-only, on `ai-node3` as root, at a time when the usual guests are running:

```bash
date -u +%Y-%m-%dT%H:%M:%SZ
nproc
grep -E 'MemTotal|MemAvailable|HugePages_Total' /proc/meminfo
qm list
pct list
vgs --units g pve
lvs --units g -o lv_name,lv_size,data_percent,metadata_percent,zero pve
pvesm status
```

Record in `results/s19-403.md`, under its own heading:

| Reading | Value | Fits when |
| --- | --- | --- |
| `MemAvailable` | | It exceeds 16 GiB by the host reserve the operator names |
| Sum of configured memory of running guests, against `MemTotal` | | Adding 16 GiB keeps the sum under `MemTotal` less that reserve; agent VMs do not balloon |
| Free space in the thin pool behind the agent storage | | It exceeds 120 GiB plus the workspace volume size plus the template, and leaves the pool under the operator's fill limit |
| `metadata_percent` of that pool | | Under the operator's limit |
| `zero` of that pool | | `1` |
| vCPU already allocated to running guests, against `nproc` | | The operator accepts the ratio with 8 more |

The reserve and the limits are the operator's numbers. Write them in the results file beside the
readings, so the judgement can be checked.

## 8. Rotation

Before the expiry, and at once after any suspicion:

1. Mint a second token on the same user with a new id (section 4).
2. Set its four ACLs (section 5) and read them back.
3. Point the consumer at the new value and confirm one read call works.
4. Remove the old token and confirm its ACLs went with it:

   ```bash
   pveum user token remove relay-vm@pve agent-<old>
   pveum acl list --output-format json     # no row names the old token
   ```

5. Run the 403 proof again with the test set after any change to a role.

An expired token is refused with 401; the VM agent then reports `unavailable` and starts nothing.

**Revoking the test set** (S37b, or earlier): remove the token, then the user, then the scratch VMs,
then let OpenTofu remove the empty test pool.

```bash
pveum user token remove relay-vm-test@pve agent-<yyyymm>
pveum user delete relay-vm-test@pve
pveum acl list --output-format json       # no row names the user or the token
```

## 9. Rollback

In this order. Each step is safe to repeat.

1. Remove the tokens, then the users (as above). From here the credential is dead.
2. Delete the stored values in OpenBao.
3. Remove or move every VM in the two pools as root. A pool with members cannot be removed.
4. `pvesm remove <agent storage>` only when `pvesm list <agent storage>` shows no agent volume.
   Removing an alias removes no data; removing an own thin pool is a separate, destructive act.
5. Restore the previous `next-id` range from the step 0 reading.
6. Remove the two `.tf` files and apply: 6 to destroy. Check that the plan destroys nothing else.

## What is not proved

Nothing on this page has run. In particular:

1. The privilege names on the estate's version (step 0).
2. That an ACL on `/pool/<pool>` with `--propagate 0` reaches the pool's members (control 2 of the
   proof).
3. The ACL path of a host bridge and of a VLAN tag on it, and whether an ACL on the bridge path
   with no propagation covers a tagged NIC (the first clone in S22 proves it).
4. Which privilege each configuration option needs. The table assumes `description` and
   `protection` under `VM.Config.Options`, `cores` under `VM.Config.CPU`, `memory` and `balloon`
   under `VM.Config.Memory`, disks under `VM.Config.Disk`.
5. That Proxmox checks the permission before the digest, the VMID and the protection flag, which
   is what makes each probe a clean 403.
6. The `pveum` JSON field names (`full-tokenid`, `value`), the `--next-id` syntax, the
   `pveum user token permissions` output, and that removing a token removes its ACLs.
7. That the `Tofu` role may create roles and pools.
8. That an alias storage on `pve/data` behaves as described, and what its content list shows a
   token that has `Datastore.Audit`.
9. Whether `GET /cluster/resources` lists only what the token may audit.

Known limits of the design, not defects of a step:

- The token is root in every agent VM under `delivered-secret`, because it can write any file
  through the guest agent (plan A5).
- `VM.Config.Options` covers more options than the two the client sends. The client's parameter
  list is the only bound on the rest.
- The VMID band and the node are enforced by the client, not by an ACL (sections 3 and 6).
- With the alias storage there is no quota: the pool's free space is the only limit.
