# Runbook: Proxmox identity for Relay agent VMs

Status: **DRAFT, nothing applied.** No command on this page has been run against the estate. The
privilege names are those of the Proxmox VE 9.2.2 schema as the relay provider's README records
them; the first draft of this page was written from the 9.3.1 schema and from general knowledge.
Every point that depends on an unproved fact says so, and
[What is not proved](#what-is-not-proved) lists them together.

This is stage S19 of the VM-per-agent provider plan (relay repository,
`docs/plans/2026-12-25-vm-provider/plan.md`, sections A5 to A7 and D). It gives the Relay VM agent
a Proxmox credential that can create, start, stop and delete agent VMs in one pool on `ai-node3`,
and nothing else, and it gives the in-cluster applier the two tokens it works with. The runtime
privilege set is the "Resulting ACL table for S19" in the relay repository's
`packages/vm-provider-proxmox/README.md`. If that table changes, change
`kubernetes/infra/relay-agent-identity/identity.yaml` and this page with it.

**Nothing on this page is done by hand, step by step.** The whole identity is data in one file,
and one committed script creates it: the owner runs `scripts/relay-agent-owner-bootstrap.sh` once,
as `root@pam`. That run is a human act because it is the root of trust: creating a role or an ACL
needs `Permissions.Modify`, which no automation token holds and no module is given. The order, the
complete list of human acts and the secret names are in
[relay-agent-automation.md](relay-agent-automation.md).

## What is where

| Thing | Where | Why |
| --- | --- | --- |
| Pools, users, tokens, roles, ACL rows, VMID bands, the template VMID, storage ids, the `next-id` range | `kubernetes/infra/relay-agent-identity/identity.yaml` | One reviewed file of data. A `null` is "not chosen yet" |
| The validator and the resolved plan | `scripts/relay_agent_identity.py` (`check`, `plan`), `scripts/tests/test_relay_agent_identity.py` | Refuses a row outside the allowed forms, and refuses to print a plan while anything is `null` |
| What creates all of it | `scripts/relay-agent-owner-bootstrap.sh`, logic in `scripts/relay_agent_bootstrap_lib.py` (`docs/runbooks/relay-agent-bootstrap.md`) | Needs `root@pam`; a token secret goes from `pveum` to OpenBao inside one process and is never shown |
| The older OpenTofu draft | `tofu/relay-agent-vm.tf` | A comment that says where its roles and pools went. The file that repeated the pool id and the node (`relay-agent-vm-scope.tf`) is deleted |
| The template and the test VM | `kubernetes/infra/relay-agent-template/`, `kubernetes/infra/relay-agent-pool/` | They consume the token T-vm and read `identity.yaml`; they create no identity object |
| The agent VNet | `kubernetes/infra/relay-agent-sdn/vnets.yaml` (S20b) | The `SDN.Use` paths name its zone and VNet |
| The 403 proof | `kubernetes/apps/relay-agent-jobs/pve-403-proof.sh`, run by `kubernetes/apps/relay-agent-jobs/r1-gate-job.yaml` | The R1 gate |

`tofu@pve!tofu` is the credential the estate's older OpenTofu modules use. It is never given to
the VM agent or to this applier, and no token is added to the `tofu@pve` user.

## The decisions, and where they are

All are in `identity.yaml`, decided, and changed by a pull request only. None is a secret. A value in a
tfvars file is reviewed by nobody, so there is none.

| Key in `identity.yaml` | Decision | Value |
| --- | --- | --- |
| `node` | The one host of the first version | `ai-node3` |
| `vmid.agent_band` | The production VMID band | 9100-9199 |
| `vmid.build_band` | The band of the R0 and R1 test VM, disjoint from production | 9200-9219 |
| `vmid.template` | The build VM's VMID, which becomes the template; outside both bands | 9300 |
| `vmid.next_id` | The datacenter `next-id` range, so that an id taken in the UI never lands in a band | 100-3999 |
| `storage.vm_disk`, `storage.image` | The storage for VM disks, and the directory storage for the cloud image and the build seed (owner decision D23: never `local-lvm`, never `qnap-nfs`) | `relay-agent-vm`, `relay-agent-image` |
| `storage.dedicated` | The store both are on, and its size, which is a hard cap | 180 GiB ([relay-agent-bootstrap.md](relay-agent-bootstrap.md), "The store") |
| `capacity` | What `ai-node3` must still have free, measured by the bootstrap's preflight | one guest, 4 GiB of memory left, the host's pool at most 80 % full with the whole store in use |
| `tokens.*.expire_days` | Each token's lifetime | 365 |
| `host_pull.tag_pattern` | The only release tags a host accepts | `^relay-agent-host-([1-9][0-9]*)$` |
| `pools.agent`, `pools.build` | The pool names | `relay-agent-vms`, `relay-agent-vms-build` |

Two decisions of the first draft are settled by the release plan for the first version and are not
keys: enrolment is the delivered secret (O12), written through the guest agent's file write, and
the template owns the NIC (O13), so no runtime token holds `VM.Config.Network`.

The validator refuses: a band or a `next-id` range that touches 4000-6999 (every guest of ailab and cloudlab
is there, see `CLAUDE.md`, Inventory); bands or the `next-id` range that overlap; a template VMID inside a band;
the template in the agent pool; an ACL path or a privilege outside the forms it lists for that
token; a role on a pool without `VM.Audit`, or without `Pool.Audit` but for the template's rows, by name ([the
runtime ACLs](#the-runtime-acls)); propagation anywhere but `/sdn` for the SDN token and the zone path for the VM
token.

`check --complete` and `plan` also refuse while anything is `null`, the node's row of `vnets.yaml`
included. The guest's size is not in `identity.yaml`: it is `template` and `test_vm` of `site.yaml`,
and the preflight refuses by name while it is not recorded there.

## What the bootstrap does, and what took each hand step

The draft of this page was a hand procedure of ten sections. The table keeps their numbers,
because [What is not proved](#what-is-not-proved) refers to them, and names what now owns each.

| Old section | What it did | Now owned by |
| --- | --- | --- |
| 0. Read the host | Every privilege name the host knows; the zones; the `next-id` range; every VMID in use; what the volume group can give | `scripts/relay-agent-owner-bootstrap.sh` `preflight`. It refuses if the host's Administrator role lacks a privilege name, if a node of the plan is missing, if a name of the plan is taken by something else, or if a band is not free |
| 1. Pools and roles | A plan and an apply of the OpenTofu draft, or the roles created as root | `identity`. The pools and roles are rows of `identity.yaml` |
| 2. Storage | Choosing a storage shape and adding it | `identity`, from `storage` in `identity.yaml`: the capped store and the two storages on it |
| 3. VMID band and `next-id` | Choosing the bands and setting the range | `identity`, from `vmid` in `identity.yaml` |
| 4. Users and tokens | Creating the users; a throwaway token to test the pipe; minting each token and piping it to OpenBao | `identity`. The secret stays in one process, from `pveum`'s output to the OpenBao write |
| 5. ACLs | Each row set for the user and for its token | `identity`, from `acl` in `identity.yaml`; `verify` reads back what the host holds against the plan and exits non-zero on any difference |
| 6. The 403 proof | A scratch VM cloned as root, the test token copied to a host, the proof script | `kubernetes/apps/relay-agent-jobs/r1-gate-job.yaml`, with the test token from OpenBao, on a VM the gate itself has just created with the provider CLI |
| 7. Capacity measurement on `ai-node3` | Reads of memory, the thin pool and vCPU, judged against the operator's limits | The bootstrap's `preflight`, against `capacity` in `identity.yaml`. See [Capacity](#capacity-on-ai-node3) |
| 8. Rotation | A second token, its ACLs, the consumer moved, the old token removed | A pull request that changes the token's `token_id`, then the bootstrap's `rotate` |
| 9. Rollback | Tokens, users, stored values, pools, storage, the range, the roles | The bootstrap's `teardown`, step 6 of the teardown order in [relay-agent-automation.md](relay-agent-automation.md) |

## The tokens

Four users, one token each, all privilege-separated. One user per token, because a
privilege-separated token holds the intersection of its own ACLs and its user's: with a shared
user, that user would hold the union.

| Token | User | Used by | Stored at (OpenBao, mount `af`) |
| --- | --- | --- | --- |
| T-vm | `relay-iac-vm@pve` | The template and pool workspaces; the image, probe and gate Jobs | `relay-agent-iac/pve-vm` |
| T-sdn | `relay-iac-sdn@pve` | The SDN workspace only | `relay-agent-iac/pve-sdn` |
| Provider, test | `relay-vm-test@pve` | The R1 gate Job | `relay-agent-vm/provider-test` |
| Provider | `relay-vm@pve` | The Relay VM agent, at R2 | `relay-agent-vm/provider` |

No user has a password, so none can log in; only a token acts. The stored value is one line,
`user@realm!tokenid=secret`, which is the format the client's token file holds. The two applier
paths are readable only by the applier's Kubernetes-auth roles; the two provider paths are not
readable by them.

The privilege tables of T-vm and T-sdn are in
[relay-agent-automation.md](relay-agent-automation.md), "Token privileges".

## The runtime ACLs

Each of the Relay provider's two tokens has a role on these four paths. Every row is set twice, for the
user and for its token, and none propagates:

| Path | Role | Privileges |
| --- | --- | --- |
| `/pool/<agent pool>` | `RelayAgentVmPool` | `VM.Allocate`, `VM.Audit`, `VM.PowerMgmt`, `VM.Config.Options`, `VM.Config.CPU`, `VM.Config.Memory`, `VM.Config.Disk`, `VM.GuestAgent.Audit`, `VM.GuestAgent.FileWrite`, `Pool.Audit` |
| `/pool/<build pool>` | `RelayAgentVmTemplate` | `VM.Clone`, `VM.Audit` |
| `/storage/<VM disk storage>` | `RelayAgentVmStorage` | `Datastore.AllocateSpace`, `Datastore.Audit` |
| `/sdn/zones/<zone>/<vnet>` | `RelayAgentVmBridge` | `SDN.Use` |

**The bridge path.** A clone copies the template's NIC, so the token needs `SDN.Use` on the agent
VNet even though it can never change a NIC. It is granted on the VNet's own path, never on
`vmbr0`, on the zone, or on `/sdn`. The path form is from general knowledge; the schema says only
"on any used bridge or vnet".

**The template is in the build pool, never the agent pool.** The runtime tokens hold `VM.Allocate`
on the agent pool, which is the right to delete a member.

**The template's rows are on its pool, not on its VMID.** They are four: the user and the token of each of the
two. Proxmox deletes the rights on a VMID when it destroys the VM, and every new image replaces the VM. A row on
the pool stays, so nothing is set again after an image
([relay-agent-jobs.md](relay-agent-jobs.md#the-rights-on-the-template)).

**They reach every VM of that pool.** From the first minute of a build the tokens see the build VM and may clone
it, and the test VM while there is one. Neither holds a credential, and none may be put into them. The tokens can
change neither: `VM.Clone` and `VM.Audit` are all that the validator allows them on this path, so Proxmox refuses
them a start, a stop, a setting or a delete there. The provider asks for none of it. Its client refuses a VMID
outside the agents' band before there is a request, except to read and to clone the template (relay,
`packages/vm-provider-proxmox/client.ts`, `segment`), and its list of VMs, from which the report of orphans and the
stop at the deadline work, takes VMIDs of that band only (`backend.ts`, `listByOwner`).

**These rows have no `Pool.Audit`,** and no other row on a pool may be without it. A token that lacks it on its own
pool reads that pool as empty. The build pool is not the provider's own: the provider asks for the template by its
VMID.

**The band is not enforced by Proxmox.** `VM.Allocate` on the pool lets the token create a VM with
any free VMID, as long as it goes into the pool. The band is enforced by the client's scope check
and by the `next-id` reservation. The ACL confines the token to pool members, whatever their id.

Never: an ACL on `/`, `/vms`, `/nodes`, `/storage`, `/pool` or `/sdn` for a runtime token; a role
other than these four; the template in the agent pool; propagation on.

The template's disks must be on the VM disk storage. The client makes linked clones and never
sends a target storage, so a clone lands where the template's disk is.

## The 403 proof

`kubernetes/apps/relay-agent-jobs/pve-403-proof.sh` sends each call the token must be refused and records the HTTP status.
`kubernetes/apps/relay-agent-jobs/pve-403-proof.sh --list` prints the probes and sends nothing. The R1 gate Job runs it
with the test token; nobody copies a token to a host or clones a scratch VM by hand. The proof
needs the template and the agent VNet to exist, and a stopped VM in the pool for its controls: the
VM the gate has just created with the provider CLI, which it removes at the end whatever failed.
The script has no insecure mode: it needs the CA that signs the API certificate. The verdict of
every step is stored in the ConfigMap `relay-agent-vm-gate-r1`, namespace `relay-agent-gate`.

How to read its report:

- The first three controls must be 200. The second one, a read of the pool's VM, is also the proof that
  an ACL on the pool with no propagation reaches the pool's members. If it is not 200, the pool
  ACL does not work without propagation; that goes back to the owner, it is not fixed by turning
  propagation on.
- The fourth control must show the VM together with its pool. A token without `VM.Audit` or
  `Pool.Audit` is refused nothing there: Proxmox leaves out what it may not see, and relay's provider
  would take a site full of VMs for an empty one. `relay_agent_identity.py check` refuses such a role.
- A probe passes on 403 only. 401 means the token is dead. 400 comes after the permission of the API
  path: that one was passed, then the parameters were refused, and the right that the handler asks for
  was not reached. So the row says nothing about that right. A row `Network of <host>` has no second
  right: there 400 means that the token holds `Sys.Modify` on the host, and that only the interface
  does not exist. 500 or 200 means Proxmox did not refuse on permission; the probes are built so that
  such a call still changes nothing (a wrong digest, a VMID that exists, a protected template), but
  read the row before anything else is done.
- Every row was read against the public source of Proxmox VE 9.2.2, and
  `scripts/tests/test_relay_agent_403_proof.py` holds the script against a model of those checks, with
  the rights of `identity.yaml`. What the hosts answer, only the gate shows.
- A row that is not 403 is a finding. Do not widen or narrow an ACL to turn it green without the
  privilege note being changed first.

**What Proxmox does not refuse, and what is probed instead.** Three rows of the first draft could
never answer 403, so the gate could never pass:

| Not a 403 | Why | The row now |
| --- | --- | --- |
| The list of security groups | Open to every user; it shows names and comments | The rules of one group: `Sys.Audit` on `/` |
| A create on another node | `VM.Allocate` on a pool names no node; the call fails later, on the VMID that exists (500) | The same create with a disk on each foreign storage (`Datastore.AllocateSpace`), named twice, because newer packages look at the VMID before the disk. A NIC needs `VM.Config.Network` on the pool, on every node alike: the NIC rows |
| A clone on another node | The token holds both rights the call asks for; the template is not on that node (500) | None |

**Residual risk: only the storage ties this token to one host, no right of it does.** The token may
create a VM with no disk and no NIC, in its pool, on any node, set its cores and memory, and start it.
It cannot give that VM a disk, because its one storage exists on `ai-node3` only (`--nodes ai-node3`),
nor a NIC, and it cannot clone there. So it can take memory and CPU of another host, a control plane's
included, and reach nothing. Proxmox has no right that would refuse it. What stands against it is the
client's scope check, which knows one node, and that the token is in the gate's pod and later the VM
agent's alone. Adding the storage or a template on another node would widen the token to that node
without any change of a right. The plan owner has to accept this in the threat model (S27).

## Capacity on `ai-node3`

A hard precondition of the first agent VM: a fresh reading that fits the template, the test VM and one
more VM of the test VM's size. An agent VM has a larger workspace, and comes when the test VM is gone
([relay-agent-bootstrap.md](relay-agent-bootstrap.md), "The store"). The reading of 2026-11-08 in
`docs/runbooks/relay-worker-capacity.md` is stale and does not count.

The bootstrap's `preflight` takes it on the host, prints it, and refuses; nobody reads it by hand. The
limits are `capacity` in `identity.yaml`, the VM's size is `template` and `test_vm` in `site.yaml`.

| Reading | Refused when |
| --- | --- |
| Memory available on the node | It is less than `guests` VMs at their fixed size plus `memory_reserve_mib`. A VM of this work that already runs is not counted twice |
| The pool the store is cut from | It would be fuller than `source_pool_max_percent` with the whole store in use, or its metadata is fuller than that |
| The store's own pool | The template, the test VM and `guests` more VMs of its size can grow to more than it holds |
| Zeroing of reused blocks | The agents' pool is made with it on, and `verify` and every later run refuse the pool without it |
| Memory and vCPU configured for the running guests, against what the node has | Never: printed only. Fixed memory of other guests is already gone from "available"; the vCPU ratio is for the owner to read |

It is measured when the bootstrap runs, not again before each clone. A host that fills up later is
the alerts' to report ([relay-agent-bootstrap.md](relay-agent-bootstrap.md), "The store", for the
disks).

## Rotation and revocation

Before the expiry, and at once after any suspicion: a pull request changes the token's `token_id`
in `identity.yaml`, and the owner runs the bootstrap's `rotate`. The outcome it must reach: a new
token with the same ACLs, its value at the same OpenBao path, and the old token gone with its
ACLs. `docs/runbooks/relay-agent-bootstrap.md` has the steps. The 403 proof runs again after any
change to a role.

An expired token is refused with 401; the VM agent then reports `unavailable` and starts nothing.

Revoking the test token, when the R1 gate is no longer run: a pull request removes its rows from
`identity.yaml`. Whether the bootstrap then removes the token and its user by itself is for
`docs/runbooks/relay-agent-bootstrap.md` to say.

## Reference: what the bootstrap script runs

This section is not a procedure. It shows the Proxmox commands behind the bootstrap script's
`identity` step, so that a reviewer can read the script against them. Nobody types them. The
script's own tests are `scripts/tests/test_relay_agent_owner_bootstrap.py`.

```bash
# a role per ACL path form, with exactly the privileges of its row in identity.yaml
pveum role add RelayAgentVmPool --privs "VM.Allocate VM.Audit VM.PowerMgmt VM.Config.Options VM.Config.CPU VM.Config.Memory VM.Config.Disk VM.GuestAgent.Audit VM.GuestAgent.FileWrite Pool.Audit"
pveum role add RelayAgentVmTemplate --privs "VM.Clone VM.Audit"
pveum role add RelayAgentVmStorage --privs "Datastore.AllocateSpace Datastore.Audit"
pveum role add RelayAgentVmBridge --privs "SDN.Use"

# a user with no password, and one privilege-separated token; the JSON goes to the script's stdin, not the screen
pveum user add relay-vm@pve --comment "Relay agent VM provider (the VM agent, R2)"
pveum user token add relay-vm@pve <token id> --privsep 1 --expire <epoch> --output-format json

# each ACL row twice: for the user and for its token. The token id contains `!`
pveum acl modify /pool/<agent pool> --users 'relay-vm@pve' --roles RelayAgentVmPool --propagate 0
pveum acl modify /pool/<agent pool> --tokens 'relay-vm@pve!<token id>' --roles RelayAgentVmPool --propagate 0

# the datacenter next-id range, and the two storages on the store (the store itself: relay-agent-bootstrap.md)
pvesh set /cluster/options --next-id lower=<LOWER>,upper=<UPPER>
pvesm add lvmthin <vm_disk> --vgname <vg> --thinpool <pool> --content images --nodes ai-node3
pvesm add dir <image> --path /var/lib/relay-agent-image --content import,snippets --is_mountpoint yes --nodes ai-node3

# read-back, without a value
pveum user token permissions relay-vm@pve <token id> --output-format json
```

The token's secret is printed by `pveum user token add` once. The script reads that output on
standard input and writes `user@realm!tokenid=secret` to OpenBao from the same process. A secret
whose write failed is gone for good: the token has to be removed and minted again, and
`docs/runbooks/relay-agent-bootstrap.md` says how the script does that.

## Rollback

The bootstrap's `teardown`, in the place the teardown order gives it
([relay-agent-automation.md](relay-agent-automation.md)): the tokens, then the users, the ACLs,
the roles and the empty pools. From the first of those the credential is dead. A pool with members
cannot be removed, so the pool and template objects are destroyed by the controller first. The
stored values in OpenBao are removed by the provision Job's absent mode. The two storages and the store
under them are removed only when no guest and no other volume is on them; that removes their data.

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
   is what makes each probe a clean 403. Read in the public source of 9.2.2, not seen live.
6. The `pveum` JSON field names (`full-tokenid`, `value`), the `--next-id` syntax, the
   `pveum user token permissions` output, and that removing a token removes its ACLs.
7. That the `Tofu` role may create roles and pools. No longer relied on: the bootstrap creates
   them as `root@pam`.
8. That Proxmox works on a thin pool inside the store as it does on one of a disk
   ([relay-agent-bootstrap.md](relay-agent-bootstrap.md), "What is not proved").
9. That `GET /cluster/resources` lists only VMs the token may audit, and names a VM's pool only to a
   token with `Pool.Audit` on it. Read in the public source of pve-manager 9.2.2, not run here. That
   is why the runtime role holds `Pool.Audit`.

Added by the automation:

10. That the bootstrap's `preflight`, `identity`, `verify`, `rotate` and `teardown` do on a real
    host what their offline tests show against stand-ins. The first run on `ai-node3` shows it.
11. That `SDN.Use` on the VNet's own path, `/sdn/zones/<zone>/<vnet>`, is the form 9.2.2 checks
    for a clone, and that `SDN.Use` on the zone path, propagating, reaches the VNet for T-vm. The
    first plan of the template object and the first clone show it.
12. That the test token is enough for the whole gate. It creates, starts and removes the gate's VMs in the
    agent pool, and brings the verdict of the network rows out of a guest whose files it may not read. The first
    gate run shows it; see `docs/runbooks/relay-agent-jobs.md`.

Known limits of the design, not defects of a step:

- The token is root in every agent VM under the delivered secret, because it can write any file
  through the guest agent (plan A5).
- `VM.Config.Options` covers more options than the two the client sends. The client's parameter
  list is the only bound on the rest.
- The VMID band and the node are enforced by the client, not by an ACL.
- The store's size bounds all agent VMs of the host together, not one of them. One agent VM can fill
  it; the others then get write errors too. The provider's own limits bound one VM.
